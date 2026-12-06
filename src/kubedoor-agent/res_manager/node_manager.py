import asyncio
import json
from collections import Counter
from datetime import datetime
from functools import partial
from typing import List, Dict, Any

from aiohttp import web, ClientSession, ClientTimeout
from kubernetes_asyncio import client
from kubernetes_asyncio.client.exceptions import ApiException
from loguru import logger

from k8s_client_manager import isoformat_k8s_time, list_all_raw
from utils import parse_cpu, parse_memory, parse_storage_to_gib, bytes_to_gib, parse_pods

APISERVER_URL = "https://kubernetes.default.svc"
TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
# 磁盘用量要经 apiserver 代理逐个节点取 kubelet 的 stats/summary:同时最多请求这么多个节点,
# 单个节点最多等 STATS_TIMEOUT 秒,整个列表最多等 STATS_DEADLINE 秒,超过的节点不带磁盘用量。
# 关机 / 网络不通的节点代理要等几十秒才失败,而节点管理页的请求 10 秒超时:限时让整页照常返回,只是少了这些节点的磁盘用量
STATS_CONCURRENCY = 20
STATS_TIMEOUT = 5
STATS_DEADLINE = 8
# 节点上的 Pod 数不算已结束的(和原来按节点 list 时的条件一致)
ACTIVE_POD_SELECTOR = "status.phase!=Failed,status.phase!=Succeeded"
NO_USAGE = {"current_cpu_m": 0, "current_memory_gi": 0.0}


def _read_token():
    try:
        with open(TOKEN_PATH, "r") as f:
            return f.read()
    except OSError:
        logger.error(f"Service account token not found at {TOKEN_PATH}")
        return None


def _disk_usage_from_summary(body):
    """kubelet stats/summary 的原始响应 → 节点磁盘用量

    stats/summary 是整个节点的统计(每个 Pod、容器、卷都有),Pod 多的节点有几 MB,只取其中 4 个数;
    调用方放到线程里执行,不在事件循环上解析
    """
    node = json.loads(body).get("node") or {}
    fs = node.get("fs") or {}
    image_fs = (node.get("runtime") or {}).get("imageFs") or {}
    return {
        "nodefs_capacity_gib": bytes_to_gib(fs.get("capacityBytes", 0)),
        "nodefs_used_gib": bytes_to_gib(fs.get("usedBytes", 0)),
        "imagefs_capacity_gib": bytes_to_gib(image_fs.get("capacityBytes", 0)),
        "imagefs_used_gib": bytes_to_gib(image_fs.get("usedBytes", 0)),
    }


async def get_node_disk_usage(session: ClientSession, node_name: str, headers: dict, timeout: float) -> dict:
    """经 apiserver 代理取一个节点 kubelet 的 /stats/summary,算磁盘用量;失败返回 {}"""
    url = f"{APISERVER_URL}/api/v1/nodes/{node_name}/proxy/stats/summary"
    try:
        async with session.get(url, headers=headers, ssl=False, timeout=ClientTimeout(total=timeout)) as response:
            response.raise_for_status()
            body = await response.read()
        return await asyncio.to_thread(_disk_usage_from_summary, body)
    except Exception as e:
        logger.error(f"Failed to get disk usage for node {node_name}: {type(e).__name__}: {e}")
        return {}


async def _disk_usage_by_node(names: List[str], deadline: float) -> Dict[str, dict]:
    """各节点的磁盘用量 {节点名: {...}},取不到的节点是 {}(行里不带磁盘字段,和原来一样)

    原来每个节点一个请求、不限并发,节点多时几百个请求同时打到 apiserver;现在同时最多 STATS_CONCURRENCY 个。
    deadline 是事件循环时间:到点后不再请求剩下的节点,进行中的请求也在这之前超时
    """
    if not names:
        return {}
    token = _read_token()
    if token is None:
        return {}
    headers = {"Authorization": f"Bearer {token}"}
    loop = asyncio.get_running_loop()
    semaphore = asyncio.Semaphore(STATS_CONCURRENCY)
    skipped = []

    async def fetch(session, name):
        async with semaphore:
            remaining = deadline - loop.time()
            if remaining <= 0:
                skipped.append(name)
                return {}
            return await get_node_disk_usage(session, name, headers, min(STATS_TIMEOUT, remaining))

    async with ClientSession() as session:
        usages = await asyncio.gather(*(fetch(session, name) for name in names))
    if skipped:
        logger.warning(
            f"节点列表已用满 {STATS_DEADLINE} 秒,{len(skipped)} 个节点没有取磁盘用量: {', '.join(skipped[:10])}"
        )
    return dict(zip(names, usages))


def _node_usage(metrics: Dict[str, Any]) -> Dict[str, Any]:
    """一个节点的 NodeMetrics → 实时用量,换算和原来逐个节点查时一样"""
    if "usage" not in metrics:
        return {"current_cpu_m": 0, "current_memory_gi": 0}
    usage = metrics["usage"] or {}
    # CPU:如 "100m"、"1234567n" 转为毫核;内存:如 "1024Mi" 转为 MB 再转为 GiB
    return {
        "current_cpu_m": parse_cpu(str(usage.get("cpu", "0"))),
        "current_memory_gi": parse_memory(str(usage.get("memory", "0"))) / 1024,
    }


async def _usage_by_node(custom_api) -> Dict[str, Dict[str, Any]]:
    """一次 list 全部节点的实时用量 {节点名: {...}}(原来每个节点单独 GET 一次);metrics-server 没装 / 没权限时返回 {}"""
    if not custom_api:
        return {}
    try:
        metrics = await custom_api.list_cluster_custom_object(group="metrics.k8s.io", version="v1beta1", plural="nodes")
    except Exception as e:
        logger.warning(f"无法获取节点的实时指标: {e}")
        return {}
    result = {}
    for item in (metrics or {}).get("items") or []:
        name = (item.get("metadata") or {}).get("name")
        if not name:
            continue
        try:
            result[name] = _node_usage(item)
        except Exception as e:
            logger.warning(f"无法解析节点 {name} 的实时指标: {e}")
    return result


def _pod_node_name(pod: Dict[str, Any]):
    return (pod.get("spec") or {}).get("nodeName")


async def _pods_per_node(core_v1, workload_cache=None) -> Counter:
    """各节点上的 Pod 数 {节点名: 个数}(不含 Failed / Succeeded)

    WorkloadCache 已同步时直接数缓存,不调 apiserver;否则全集群 list 一次(原始 JSON,只留 nodeName)。
    原来是每个节点按 spec.nodeName 各 list 一次。查不到时各节点都是 0(和原来一样)
    """
    if workload_cache is not None and workload_cache.synced:
        return workload_cache.pods_per_node()
    try:
        names = await list_all_raw(
            core_v1.list_pod_for_all_namespaces, transform=_pod_node_name, field_selector=ACTIVE_POD_SELECTOR
        )
    except Exception as e:
        logger.warning(f"无法获取节点上的Pod数量: {e}")
        return Counter()
    return Counter(name for name in names if name)


def _node_name(node: Dict[str, Any]):
    return (node.get("metadata") or {}).get("name")


def _node_info(env, node: Dict[str, Any]):
    """原始 JSON 的 Node → (节点名, 基本信息, 是否可调度, 创建时间)

    在 list 的解析线程里执行,只留页面要的字段(status.images 这类大字段解析完就丢掉)。
    字段和换算与原来用模型对象时一致;可调度、创建时间单独返回,拼行时放在最后,保持原来的字段顺序
    """
    meta = node.get("metadata") or {}
    spec = node.get("spec") or {}
    status = node.get("status") or {}
    system = status.get("nodeInfo")
    info = {
        "env": env,
        "name": meta.get("name"),
        "os_image": system.get("osImage") if system else "Unknown",
        "kernel_version": system.get("kernelVersion") if system else "Unknown",
        "container_runtime": system.get("containerRuntimeVersion") if system else "Unknown",
        "kubelet_version": system.get("kubeletVersion") if system else "Unknown",
        # 节点状态条件 - 只保留 status 为 True 的条件
        "conditions": [c.get("type") for c in status.get("conditions") or [] if c.get("status") == "True"],
    }

    # 可分配资源
    allocatable = status.get("allocatable") or {}
    info["allocatable_cpu_m"] = parse_cpu(allocatable.get('cpu', '0'))
    info["allocatable_memory_gi"] = parse_memory(allocatable.get('memory', '0')) / 1024  # 转换为GiB
    info["allocatable_ephemeral_storage_gi"] = parse_storage_to_gib(allocatable.get('ephemeral-storage', '0'))
    info["allocatable_pods"] = parse_pods(allocatable.get('pods', '0'))

    # 容量
    capacity = status.get("capacity") or {}
    info["capacity_cpu_m"] = parse_cpu(capacity.get('cpu', '0'))
    info["capacity_memory_gi"] = parse_memory(capacity.get('memory', '0')) / 1024  # 转换为GiB
    info["capacity_ephemeral_storage_gi"] = parse_storage_to_gib(capacity.get('ephemeral-storage', '0'))
    info["capacity_pods"] = parse_pods(capacity.get('pods', '0'))

    return info["name"], info, not spec.get("unschedulable"), isoformat_k8s_time(meta.get("creationTimestamp"))


async def _get_node_metrics(custom_api, node_name: str) -> Dict[str, Any]:
    """
    获取单个节点的实时资源使用情况(get_all_nodes_info 用;节点列表接口用 _usage_by_node 一次取全部)
    """
    try:
        metrics = await custom_api.get_cluster_custom_object(
            group="metrics.k8s.io", version="v1beta1", plural="nodes", name=node_name
        )
        return _node_usage(metrics) if metrics else {"current_cpu_m": 0, "current_memory_gi": 0}
    except Exception as e:
        logger.warning(f"无法获取节点 {node_name} 的实时指标: {e}")
        return dict(NO_USAGE)


async def _get_node_pod_count(core_v1, node_name: str) -> int:
    """
    获取单个节点上当前运行的Pod数量(get_all_nodes_info 用;只数个数,用原始 JSON,不反序列化成模型对象)
    """
    try:
        pods = await list_all_raw(
            core_v1.list_pod_for_all_namespaces,
            field_selector=f"spec.nodeName={node_name},{ACTIVE_POD_SELECTOR}",
        )
        return len(pods)
    except Exception as e:
        logger.warning(f"无法获取节点 {node_name} 的Pod数量: {e}")
        return 0


async def get_nodes_list(core_v1, custom_api, request, workload_cache=None):
    """
    GET接口：获取所有节点的详细信息
    参数：
    - env: 集群名称
    - core_v1: Kubernetes CoreV1Api客户端
    - custom_api: Kubernetes CustomObjectsApi客户端
    - simple: 可选，设置为 true 时只返回节点名称列表
    - workload_cache: 可选，Deployment/Pod 缓存，已同步时 Pod 数直接从缓存数
    返回：节点详细信息列表或节点名称列表

    节点用原始 JSON 分页 list;Pod 数、实时用量各一次批量查询(Pod 数优先读缓存),
    磁盘用量逐个节点取但限并发。原来每个节点 3 个请求且不限并发
    """
    try:
        env = request.query.get('env')
        simple = request.query.get('simple', '').lower() == 'true'

        if not env:
            return web.json_response({"success": False, "data": {"error": "缺少必要参数: env"}}, status=400)

        # 简单模式：只返回节点名称列表(只取名字,不把 status.images 这些都解析成模型对象)
        if simple:
            node_names = await list_all_raw(core_v1.list_node, transform=_node_name)
            return web.json_response({"success": True, "data": node_names})

        # 磁盘用量的总时限从收到请求算起(list 节点的时间也算在内)
        deadline = asyncio.get_running_loop().time() + STATS_DEADLINE
        nodes = await list_all_raw(core_v1.list_node, transform=partial(_node_info, env))
        names = [name for name, *_ in nodes]
        pods_per_node, usage, disks = await asyncio.gather(
            _pods_per_node(core_v1, workload_cache),
            _usage_by_node(custom_api),
            _disk_usage_by_node(names, deadline),
        )

        result = []
        for name, node_info, schedulable, created in nodes:
            node_info.update(disks.get(name) or {})
            node_info.update(usage.get(name, NO_USAGE))
            node_info["current_pods"] = pods_per_node.get(name, 0)
            # 调度状态
            node_info["schedulable"] = schedulable
            # 创建时间
            node_info["creation_timestamp"] = created
            result.append(node_info)

        return web.json_response({"success": True, "data": {"nodes": result, "total": len(result)}})

    except ApiException as e:
        logger.error(f"获取节点信息失败: {e}")
        return web.json_response(
            {"success": False, "data": {"error": f"Kubernetes API错误: {e.reason}"}}, status=e.status
        )
    except Exception as e:
        logger.error(f"获取节点信息异常: {e}")
        return web.json_response({"success": False, "data": {"error": f"服务器内部错误: {str(e)}"}}, status=500)


async def cordon_nodes(core_v1, request):
    """
    POST接口：批量禁止节点调度
    参数：
    - env: 集群名称（query参数）
    - node_names: 节点名称列表（请求体）
    - core_v1: Kubernetes CoreV1Api客户端
    """
    try:
        import json

        env = request.query.get('env')

        # 从请求体中获取node_names
        try:
            body = await request.json()
            node_names = body.get('node_names', [])
        except Exception as e:
            return web.json_response({"success": False, "data": {"error": f"请求体解析失败: {str(e)}"}}, status=400)

        if not env:
            return web.json_response({"success": False, "data": {"error": "缺少必要参数: env"}}, status=400)

        if not node_names or not isinstance(node_names, list):
            return web.json_response(
                {"success": False, "data": {"error": "node_names 必须是非空的节点名称列表"}}, status=400
            )

        success_nodes = []
        failed_nodes = []

        for node_name in node_names:
            try:
                # 获取节点
                node = await core_v1.read_node(name=node_name)

                # 设置不可调度
                if not node.spec:
                    node.spec = client.V1NodeSpec()
                node.spec.unschedulable = True

                # 更新节点
                await core_v1.patch_node(name=node_name, body=node)
                success_nodes.append(node_name)
                logger.info(f"节点 '{node_name}' 已设置为不可调度")

            except ApiException as e:
                error_msg = f"节点 '{node_name}' 设置失败: {e.reason}"
                failed_nodes.append({"node": node_name, "error": error_msg})
                logger.error(error_msg)
            except Exception as e:
                error_msg = f"节点 '{node_name}' 设置异常: {str(e)}"
                failed_nodes.append({"node": node_name, "error": error_msg})
                logger.error(error_msg)

        result = {
            "success": len(failed_nodes) == 0,
            "data": {
                "message": f"批量禁止调度完成，成功: {len(success_nodes)}，失败: {len(failed_nodes)}",
                "env": env,
                "success_nodes": success_nodes,
                "failed_nodes": failed_nodes,
                "timestamp": datetime.now().isoformat(),
            },
        }

        return web.json_response(result)

    except Exception as e:
        logger.error(f"批量禁止节点调度异常: {e}")
        return web.json_response({"success": False, "data": {"error": f"服务器内部错误: {str(e)}"}}, status=500)


async def uncordon_nodes(core_v1, request):
    """
    POST接口：批量解除节点调度禁止
    参数：
    - env: 集群名称（query参数）
    - node_names: 节点名称列表（请求体）
    - core_v1: Kubernetes CoreV1Api客户端
    """
    try:
        import json

        env = request.query.get('env')

        # 从请求体中获取node_names
        try:
            body = await request.json()
            node_names = body.get('node_names', [])
        except Exception as e:
            return web.json_response({"success": False, "data": {"error": f"请求体解析失败: {str(e)}"}}, status=400)

        if not env:
            return web.json_response({"success": False, "data": {"error": "缺少必要参数: env"}}, status=400)

        if not node_names or not isinstance(node_names, list):
            return web.json_response(
                {"success": False, "data": {"error": "node_names 必须是非空的节点名称列表"}}, status=400
            )

        success_nodes = []
        failed_nodes = []

        for node_name in node_names:
            try:
                # 获取节点
                node = await core_v1.read_node(name=node_name)

                # 设置可调度
                if not node.spec:
                    node.spec = client.V1NodeSpec()
                node.spec.unschedulable = False

                # 更新节点
                await core_v1.patch_node(name=node_name, body=node)
                success_nodes.append(node_name)
                logger.info(f"节点 '{node_name}' 已设置为可调度")

            except ApiException as e:
                error_msg = f"节点 '{node_name}' 设置失败: {e.reason}"
                failed_nodes.append({"node": node_name, "error": error_msg})
                logger.error(error_msg)
            except Exception as e:
                error_msg = f"节点 '{node_name}' 设置异常: {str(e)}"
                failed_nodes.append({"node": node_name, "error": error_msg})
                logger.error(error_msg)

        result = {
            "success": len(failed_nodes) == 0,
            "data": {
                "message": f"批量解除调度禁止完成，成功: {len(success_nodes)}，失败: {len(failed_nodes)}",
                "env": env,
                "success_nodes": success_nodes,
                "failed_nodes": failed_nodes,
                "timestamp": datetime.now().isoformat(),
            },
        }

        return web.json_response(result)

    except Exception as e:
        logger.error(f"批量解除节点调度禁止异常: {e}")
        return web.json_response({"success": False, "data": {"error": f"服务器内部错误: {str(e)}"}}, status=500)


# 便捷函数，用于直接调用而不通过HTTP接口
async def get_all_nodes_info(core_v1, custom_api=None, env: str = "default") -> List[Dict[str, Any]]:
    """
    直接获取所有节点信息的便捷函数
    """
    try:
        nodes = await core_v1.list_node()
        result = []

        for node in nodes.items:
            node_info = {
                "env": env,
                "name": node.metadata.name,
                "os_image": node.status.node_info.os_image if node.status.node_info else "Unknown",
                "kernel_version": node.status.node_info.kernel_version if node.status.node_info else "Unknown",
                "container_runtime": (
                    node.status.node_info.container_runtime_version if node.status.node_info else "Unknown"
                ),
                "kubelet_version": node.status.node_info.kubelet_version if node.status.node_info else "Unknown",
            }

            # 节点状态条件 - 只保留 status 为 True 的条件
            conditions = []
            if node.status.conditions:
                for condition in node.status.conditions:
                    # 只保留状态为 True 的条件
                    if condition.status == "True":
                        conditions.append(condition.type)
            node_info["conditions"] = conditions

            # 可分配资源
            allocatable = node.status.allocatable or {}
            node_info["allocatable_cpu_m"] = parse_cpu(allocatable.get('cpu', '0'))
            memory_mb = parse_memory(allocatable.get('memory', '0'))
            node_info["allocatable_memory_gi"] = memory_mb / 1024  # 转换为GiB
            node_info["allocatable_pods"] = int(allocatable.get('pods', '0'))

            # 获取实时资源使用情况
            if custom_api:
                metrics = await _get_node_metrics(custom_api, node.metadata.name)
                node_info.update(metrics)
            else:
                node_info["current_cpu_m"] = 0
                node_info["current_memory_gi"] = 0.0

            # 获取当前Pod数量
            node_info["current_pods"] = await _get_node_pod_count(core_v1, node.metadata.name)

            # 调度状态
            node_info["schedulable"] = not (node.spec.unschedulable if node.spec.unschedulable else False)

            # 创建时间
            node_info["creation_timestamp"] = (
                node.metadata.creation_timestamp.isoformat() if node.metadata.creation_timestamp else None
            )

            result.append(node_info)

        return result

    except Exception as e:
        logger.error(f"获取节点信息失败: {e}")
        raise


async def batch_cordon_nodes(core_v1, node_names: List[str]) -> Dict[str, Any]:
    """
    批量禁止节点调度的便捷函数
    """
    success_nodes = []
    failed_nodes = []

    for node_name in node_names:
        try:
            node = await core_v1.read_node(name=node_name)

            if not node.spec:
                node.spec = client.V1NodeSpec()
            node.spec.unschedulable = True

            await core_v1.patch_node(name=node_name, body=node)
            success_nodes.append(node_name)
            logger.info(f"节点 '{node_name}' 已设置为不可调度")

        except Exception as e:
            error_msg = f"节点 '{node_name}' 设置失败: {str(e)}"
            failed_nodes.append({"node": node_name, "error": error_msg})
            logger.error(error_msg)

    return {
        "success": len(failed_nodes) == 0,
        "success_nodes": success_nodes,
        "failed_nodes": failed_nodes,
        "timestamp": datetime.now().isoformat(),
    }


async def batch_uncordon_nodes(core_v1, node_names: List[str]) -> Dict[str, Any]:
    """
    批量解除节点调度禁止的便捷函数
    """
    success_nodes = []
    failed_nodes = []

    for node_name in node_names:
        try:
            node = await core_v1.read_node(name=node_name)

            if not node.spec:
                node.spec = client.V1NodeSpec()
            node.spec.unschedulable = False

            await core_v1.patch_node(name=node_name, body=node)
            success_nodes.append(node_name)
            logger.info(f"节点 '{node_name}' 已设置为可调度")

        except Exception as e:
            error_msg = f"节点 '{node_name}' 设置失败: {str(e)}"
            failed_nodes.append({"node": node_name, "error": error_msg})
            logger.error(error_msg)

    return {
        "success": len(failed_nodes) == 0,
        "success_nodes": success_nodes,
        "failed_nodes": failed_nodes,
        "timestamp": datetime.now().isoformat(),
    }
