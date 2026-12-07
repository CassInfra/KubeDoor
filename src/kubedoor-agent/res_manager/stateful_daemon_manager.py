import asyncio
from datetime import datetime, timezone, timedelta
from functools import partial
import json
from aiohttp import web
from kubernetes_asyncio import client
from kubernetes_asyncio.client.exceptions import ApiException
from kubernetes_asyncio.client import AppsV1Api
from loguru import logger

from k8s_client_manager import list_all_raw
from kubedoor_tools.workload import parse_cpu_millicores, parse_memory_mib

# Pod 明细里状态异常、又看不出原因的 Pod 要查最近一条事件:同时最多查几个
EVENT_LOOKUP_CONCURRENCY = 8
NO_USAGE = {"cpu": 0, "memory": 0}


def _sum_container_resources(containers):
    """各容器 requests / limits 之和:CPU 毫核,内存 MiB(单位和原来一样)

    数量的写法和 K8S 一样多("500m"、"0.5"、"100u"、"1Gi"、"512M"、"1G"、"1e9"、字节数……),
    解析和 agent webhook、AI 网关共用 kubedoor_tools.workload:以前只认 m / Ki / Mi / Gi 和纯数字,
    "1G"、"512M" 这类写法直接抛异常,整页返回 500。除不尽时向上取整;解析不了的值不计入
    """
    totals = {"cpu_requests": 0, "cpu_limits": 0, "memory_requests": 0, "memory_limits": 0}
    for container in containers or []:
        resources = container.resources
        if not resources:
            continue
        for kind, values in (("requests", resources.requests), ("limits", resources.limits)):
            values = values or {}
            totals[f"cpu_{kind}"] += parse_cpu_millicores(values.get("cpu")) or 0
            totals[f"memory_{kind}"] += parse_memory_mib(values.get("memory")) or 0
    return totals


def _resource_fields(containers):
    """列表行里的 cpu_requests / cpu_limits / memory_requests / memory_limits(如 "500m"、"1024Mi")"""
    totals = _sum_container_resources(containers)
    return {
        "cpu_requests": f"{totals['cpu_requests']}m",
        "cpu_limits": f"{totals['cpu_limits']}m",
        "memory_requests": f"{totals['memory_requests']}Mi",
        "memory_limits": f"{totals['memory_limits']}Mi",
    }


async def get_statefulset_list(apps_v1, request):
    """
    GET接口：查询StatefulSet列表
    参数：
    - env: 集群名称
    - namespace: 命名空间（可选，如果不提供则查询所有命名空间）
    - apps_v1: Kubernetes AppsV1Api客户端
    返回：集群名、命名空间、StatefulSet名称、Pod数、CPU/Memory的requests和limits
    """
    try:
        env = request.query.get('env')
        namespace = request.query.get('namespace')

        if not env:
            return web.json_response({"error": "缺少必要参数: env"}, status=400)

        # 查询StatefulSet列表
        if namespace:
            statefulset_list = await apps_v1.list_namespaced_stateful_set(namespace=namespace)
        else:
            statefulset_list = await apps_v1.list_stateful_set_for_all_namespaces()

        result = []
        for sts in statefulset_list.items:
            # 获取Pod数量
            desired_replicas = sts.spec.replicas or 0
            ready_replicas = sts.status.ready_replicas or 0

            result.append(
                {
                    "env": env,
                    "namespace": sts.metadata.namespace if hasattr(sts.metadata, 'namespace') else namespace,
                    "name": sts.metadata.name,
                    "desired_pods": desired_replicas,
                    "ready_pods": ready_replicas,
                    # 资源请求和限制(所有容器之和)
                    **_resource_fields(sts.spec.template.spec.containers),
                    "creation_timestamp": (
                        sts.metadata.creation_timestamp.isoformat() if sts.metadata.creation_timestamp else None
                    ),
                }
            )

        return web.json_response({"success": True, "data": result, "total": len(result)})

    except ApiException as e:
        logger.error(f"查询StatefulSet列表失败: {e}")
        return web.json_response({"error": f"Kubernetes API错误: {e.reason}"}, status=e.status or 500)
    except Exception as e:
        logger.error(f"查询StatefulSet列表异常: {e}")
        return web.json_response({"error": f"服务器内部错误: {str(e)}"}, status=500)


async def get_daemonset_list(apps_v1, request):
    """
    GET接口：查询DaemonSet列表
    参数：
    - env: 集群名称
    - namespace: 命名空间（可选，如果不提供则查询所有命名空间）
    - apps_v1: Kubernetes AppsV1Api客户端
    返回：集群名、命名空间、DaemonSet名称、Pod数、CPU/Memory的requests和limits
    """
    try:
        env = request.query.get('env')
        namespace = request.query.get('namespace')

        if not env:
            return web.json_response({"error": "缺少必要参数: env"}, status=400)

        # 查询DaemonSet列表
        if namespace:
            daemonset_list = await apps_v1.list_namespaced_daemon_set(namespace=namespace)
        else:
            daemonset_list = await apps_v1.list_daemon_set_for_all_namespaces()

        result = []
        for ds in daemonset_list.items:
            # 获取Pod数量
            desired_number_scheduled = ds.status.desired_number_scheduled or 0
            current_number_scheduled = ds.status.current_number_scheduled or 0
            number_ready = ds.status.number_ready or 0

            result.append(
                {
                    "env": env,
                    "namespace": ds.metadata.namespace if hasattr(ds.metadata, 'namespace') else namespace,
                    "name": ds.metadata.name,
                    "desired_pods": desired_number_scheduled,
                    "current_pods": current_number_scheduled,
                    "ready_pods": number_ready,
                    # 资源请求和限制(所有容器之和)
                    **_resource_fields(ds.spec.template.spec.containers),
                    "creation_timestamp": (
                        ds.metadata.creation_timestamp.isoformat() if ds.metadata.creation_timestamp else None
                    ),
                }
            )

        return web.json_response({"success": True, "data": result, "total": len(result)})

    except ApiException as e:
        logger.error(f"查询DaemonSet列表失败: {e}")
        return web.json_response({"error": f"Kubernetes API错误: {e.reason}"}, status=e.status or 500)
    except Exception as e:
        logger.error(f"查询DaemonSet列表异常: {e}")
        return web.json_response({"error": f"服务器内部错误: {str(e)}"}, status=500)


def _pod_usage(metrics):
    """一个 Pod 的指标(metrics.k8s.io 的 PodMetrics 原始 JSON)→ {"cpu": 毫核, "memory": MB},各容器之和

    换算和原来逐个 Pod 取指标时一样:CPU 的 n / u 截断到毫核,内存 Ki 截断到 MB、Gi 乘 1024、纯数字按字节;
    其他写法会抛异常,调用方按 0 处理(原来这个 Pod 取指标失败时也是 0)
    """
    cpu_usage = 0
    memory_usage = 0

    if 'containers' in metrics:
        for container in metrics['containers']:
            if 'usage' in container:
                usage = container['usage']
                if 'cpu' in usage:
                    cpu = usage['cpu']
                    if cpu.endswith('n'):
                        cpu_usage += int(cpu[:-1]) // 1000000  # 纳秒转毫秒
                    elif cpu.endswith('u'):
                        cpu_usage += int(cpu[:-1]) // 1000  # 微秒转毫秒
                    elif cpu.endswith('m'):
                        cpu_usage += int(cpu[:-1])  # 毫秒
                    else:
                        cpu_usage += int(cpu) * 1000  # 秒转毫秒

                if 'memory' in usage:
                    memory = usage['memory']
                    if memory.endswith('Ki'):
                        memory_usage += int(memory[:-2]) // 1024  # KiB转MB
                    elif memory.endswith('Mi'):
                        memory_usage += int(memory[:-2])  # MiB
                    elif memory.endswith('Gi'):
                        memory_usage += int(memory[:-2]) * 1024  # GiB转MB
                    else:
                        memory_usage += int(memory) // 1024 // 1024  # bytes转MB

    return {"cpu": cpu_usage, "memory": memory_usage}


async def _namespace_pod_metrics(namespace, custom_api):
    """一次 list 整个命名空间的 Pod 指标 → {Pod 名: PodMetrics 原始 JSON}(原来每个 Pod 单独 GET 一次)

    不带 selector:被隔离的 Pod 标签改过了,也要有指标。metrics-server 没装 / 没权限时返回 {},
    各 Pod 按 0(和原来单个 Pod 取不到指标时一样)
    """
    try:
        metrics = await custom_api.list_namespaced_custom_object(
            group="metrics.k8s.io", version="v1beta1", namespace=namespace, plural="pods"
        )
    except Exception as e:
        logger.warning(f"无法获取命名空间 {namespace} 的Pod指标: {e}")
        return {}
    by_pod = {}
    for item in (metrics or {}).get("items") or []:
        pod_name = (item.get("metadata") or {}).get("name")
        if pod_name:
            by_pod[pod_name] = item
    return by_pod


def _usage_of(metrics_by_pod, pod_name):
    """一个 Pod 的用量 {"cpu", "memory"};没有指标(还没起来、metrics-server 还没采到)或解析不了时按 0"""
    metrics = metrics_by_pod.get(pod_name)
    if metrics is None:
        return dict(NO_USAGE)
    try:
        return _pod_usage(metrics)
    except Exception as e:
        logger.warning(f"无法获取Pod {pod_name} 的指标: {e}")
        return dict(NO_USAGE)


def _detached_pod_name(prefix, pod):
    """原始 JSON 的 Pod → 没有 ownerReferences、名字以 prefix 开头时返回名字,否则 None。在 list 的解析线程里执行

    被隔离的 Pod(改了标签、脱离了控制器)按 selector 查不到,只能从整个命名空间里按名字找
    """
    meta = pod.get("metadata") or {}
    pod_name = meta.get("name") or ""
    if meta.get("ownerReferences") or not pod_name.startswith(prefix):
        return None
    return pod_name


async def _read_pod(core_v1, namespace, pod_name):
    """单独读一个被隔离的 Pod(模型对象);list 之后已经被删掉(404)或读不到时返回 None"""
    try:
        return await core_v1.read_namespaced_pod(pod_name, namespace)
    except ApiException as e:
        if e.status != 404:
            logger.warning(f"无法读取Pod {namespace}/{pod_name}: {e.status} {e.reason}")
        return None


async def get_pod_events(namespace, pod_name, core_v1):
    """获取Pod相关事件"""
    try:
        events = await core_v1.list_namespaced_event(
            namespace=namespace, field_selector=f"involvedObject.name={pod_name}"
        )

        # 获取最新的事件
        if events.items:
            latest_event = max(events.items, key=lambda e: e.metadata.creation_timestamp)
            return latest_event.reason or "", latest_event.message or ""
        return "", ""
    except Exception as e:
        logger.warning(f"无法获取Pod {pod_name} 的事件: {e}")
        return "", ""


def _pod_row(pod, usage):
    """模型对象的 Pod → (返回的一行, 是否还要查事件补 exception_reason)。字段和取值和原来逐个 Pod 组装时一样"""
    # 处理created_at为北京时间并格式化
    created_at = None
    if pod.metadata.creation_timestamp:
        utc_time = pod.metadata.creation_timestamp.replace(tzinfo=timezone.utc)
        beijing_time = utc_time.astimezone(timezone(timedelta(hours=8)))
        created_at = beijing_time.strftime("%Y-%m-%d %H:%M:%S")

    # 处理CPU和内存为整数
    cpu = round(usage["cpu"])
    memory = round(usage["memory"])

    # 获取Pod详细状态原因
    pod_status_reason = ""
    needs_event = False

    # 对非Running状态的Pod获取更详细的原因
    if pod.status.phase != "Running":
        # 1. 从Pod状态本身获取原因
        if pod.status.conditions:
            for cond in pod.status.conditions:
                if cond.type == "PodScheduled" and cond.status != "True":
                    pod_status_reason = cond.message or cond.reason or ""
                    break
        if not pod_status_reason and pod.status.reason:
            pod_status_reason = pod.status.reason

        # 2. 对于所有非Running的Pod，从容器状态获取原因
        if not pod_status_reason and pod.status.container_statuses:
            for cs in pod.status.container_statuses:
                if cs.state and (cs.state.waiting or cs.state.terminated):
                    if cs.state.waiting:
                        container_reason = cs.state.waiting.reason or ""
                        container_message = cs.state.waiting.message or ""
                        pod_status_reason = (
                            f"{container_reason}: {container_message}"
                            if container_message
                            else container_reason
                        )
                    elif cs.state.terminated:
                        container_reason = cs.state.terminated.reason or ""
                        container_message = cs.state.terminated.message or ""
                        exit_code = cs.state.terminated.exit_code
                        pod_status_reason = (
                            f"{container_reason} (exit: {exit_code}): {container_message}"
                            if container_message
                            else f"{container_reason} (exit: {exit_code})"
                        )
                    break

        # 3. 如果以上方法都没有获取到原因，从最新事件获取(调用方统一并发查)
        needs_event = not pod_status_reason

    # 获取Last Status，只在Pod有重启时才获取
    last_status = ""
    restart_count = (
        sum(container_status.restart_count for container_status in pod.status.container_statuses)
        if pod.status.container_statuses
        else 0
    )
    if restart_count > 0 and pod.status.container_statuses:
        for cs in pod.status.container_statuses:
            if cs.last_state and (cs.last_state.terminated or cs.last_state.waiting):
                if cs.last_state.terminated:
                    last_status = f"Terminated: {cs.last_state.terminated.reason or ''} ({cs.last_state.terminated.exit_code})"
                elif cs.last_state.waiting:
                    last_status = f"Waiting: {cs.last_state.waiting.reason or ''}"
                break

    # 获取主容器镜像信息
    main_container_image = ""
    if pod.spec.containers and len(pod.spec.containers) > 0:
        main_container_image = pod.spec.containers[0].image

    pod_info = {
        "name": pod.metadata.name,
        "status": pod.status.phase,
        "ready": (
            all(container_status.ready for container_status in pod.status.container_statuses)
            if pod.status.container_statuses
            else False
        ),
        "pod_ip": pod.status.pod_ip,
        "cpu": f"{cpu}m",
        "memory": f"{memory}MB",
        "created_at": created_at,
        "app_label": pod.metadata.labels.get("app", "无"),
        "image": main_container_image,
        "node_name": pod.spec.node_name,
        "restart_count": restart_count,
        "restart_reason": last_status,
        "exception_reason": pod_status_reason,  # 显示所有非Running状态的原因
    }
    return pod_info, needs_event


async def _fill_event_reasons(namespace, rows, core_v1):
    """状态异常、从 Pod 状态里看不出原因的行,用最近一条事件补 exception_reason

    并发查,同时最多 EVENT_LOOKUP_CONCURRENCY 个(原来逐个串行查,Pod 多时要等好几秒)
    """
    if not rows:
        return
    semaphore = asyncio.Semaphore(EVENT_LOOKUP_CONCURRENCY)

    async def fill(row):
        async with semaphore:
            event_reason, event_message = await get_pod_events(namespace, row["name"], core_v1)
        if event_message:
            row["exception_reason"] = f"{event_reason}: {event_message}" if event_reason else event_message

    await asyncio.gather(*(fill(row) for row in rows))


async def _workload_pods(core_v1, custom_api, namespace, name, read_workload):
    """StatefulSet / DaemonSet 下的所有 Pod 信息(包括被隔离的 Pod),两者只有读控制器对象的方法不一样

    selector 查到的 Pod(模型对象)、整个命名空间的 Pod(原始 JSON,只找被隔离 Pod 的名字)、整个命名空间的
    Pod 指标三个请求并发;找到的被隔离 Pod(通常 0~几个)再单独读模型对象;要补异常原因的 Pod 并发查事件。
    原来整个命名空间的 Pod 都反序列化成模型对象,指标和事件逐个 Pod 串行查,DaemonSet 的 Pod 多时要等好几秒
    """
    try:
        # 获取控制器的标签选择器
        workload = await read_workload(name, namespace)
        selector = workload.spec.selector.match_labels
        selector_str = ",".join([f"{k}={v}" for k, v in selector.items()])
        prefix = name + "-"
        pods_by_label, detached_names, metrics_by_pod = await asyncio.gather(
            # 1. 通过标签选择器查询相关的Pod
            core_v1.list_namespaced_pod(namespace=namespace, label_selector=selector_str),
            # 2. 被隔离的 Pod 改了标签,按 selector 查不到:在整个命名空间里找没有 ownerReferences、名字以 <name>- 开头的。
            #    原始 JSON、只留名字,不把整个命名空间(kube-system 这类有几百个 Pod)反序列化成模型对象
            list_all_raw(core_v1.list_namespaced_pod, transform=partial(_detached_pod_name, prefix), namespace=namespace),
            # 3. 整个命名空间的 Pod 指标一次取完
            _namespace_pod_metrics(namespace, custom_api),
        )
        # Pod 名里 "-" 的个数:按 selector 查到 Pod 时以第一个为准(原逻辑);一个都没有(副本为 0)时按
        # <name>-<序号>(StatefulSet)/ <name>-<5 位随机串>(DaemonSet)推算。以前这里 IndexError,接口 500
        if pods_by_label.items:
            dash_count = pods_by_label.items[0].metadata.name.count("-")
        else:
            dash_count = name.count("-") + 1

        # 合并 pod，去重:selector 查到的在前,被隔离的在后
        all_related_pods = {
            pod.metadata.name: pod
            for pod in pods_by_label.items
            if pod.metadata.name.startswith(prefix) and pod.metadata.name.count("-") == dash_count
        }
        detached = [
            pod_name for pod_name in detached_names
            if pod_name and pod_name.count("-") == dash_count and pod_name not in all_related_pods
        ]
        for pod in await asyncio.gather(*(_read_pod(core_v1, namespace, pod_name) for pod_name in detached)):
            if pod is not None:
                all_related_pods[pod.metadata.name] = pod

        # 构建Pod信息列表
        pod_list = []
        need_events = []
        for pod in all_related_pods.values():
            row, needs_event = _pod_row(pod, _usage_of(metrics_by_pod, pod.metadata.name))
            pod_list.append(row)
            if needs_event:
                need_events.append(row)
        await _fill_event_reasons(namespace, need_events, core_v1)

        return web.json_response(
            {
                "success": True,
                "pods": pod_list,
            }
        )
    except ApiException as e:
        error_message = (
            json.loads(e.body).get("message") if hasattr(e, 'body') and e.body else f"获取Pod信息失败: {str(e)}"
        )
        logger.error(error_message)
        return web.json_response({"message": error_message, "success": False}, status=500)
    except Exception as e:
        error_message = f"获取Pod信息时发生未知错误: {str(e)}"
        logger.exception(error_message)
        return web.json_response({"message": error_message, "success": False}, status=500)


async def get_statefulset_pods(request, core_v1, custom_api, apps_v1):
    """获取指定命名空间和StatefulSet下的所有Pod信息（包括被隔离的Pod）"""
    return await _workload_pods(
        core_v1, custom_api, request.query.get("namespace"), request.query.get("statefulset"),
        lambda name, namespace: apps_v1.read_namespaced_stateful_set(name, namespace),
    )


async def get_daemonset_pods(request, core_v1, custom_api, apps_v1):
    """获取指定命名空间和DaemonSet下的所有Pod信息（包括被隔离的Pod）"""
    return await _workload_pods(
        core_v1, custom_api, request.query.get("namespace"), request.query.get("daemonset"),
        lambda name, namespace: apps_v1.read_namespaced_daemon_set(name, namespace),
    )


async def restart_statefulset(request, apps_v1):
    """重启StatefulSet"""
    try:
        data = await request.json()
        namespace = data.get('namespace')
        statefulset_name = data.get('statefulset')

        if not namespace or not statefulset_name:
            return web.json_response({"error": "缺少必要参数: namespace 和 statefulset"}, status=400)

        # 获取当前的StatefulSet
        statefulset = await apps_v1.read_namespaced_stateful_set(statefulset_name, namespace)
        if not statefulset:
            return web.json_response({"error": f"未找到StatefulSet {namespace}/{statefulset_name}"}, status=404)

        # 创建重启补丁
        patch = {
            "spec": {
                "template": {
                    "metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": datetime.now().isoformat()}}
                }
            }
        }

        # 应用补丁重启StatefulSet
        await apps_v1.patch_namespaced_stateful_set(statefulset_name, namespace, patch)

        logger.info(f"重启StatefulSet【{namespace}/{statefulset_name}】")
        return web.json_response(
            {"success": True, "message": f"StatefulSet {namespace}/{statefulset_name} restarted successfully"}
        )

    except ApiException as e:
        error_message = f"重启StatefulSet失败: {e}"
        logger.error(error_message)
        return web.json_response({"message": error_message, "success": False}, status=e.status or 500)
    except Exception as e:
        error_message = f"重启StatefulSet时发生未知错误: {str(e)}"
        logger.exception(error_message)
        return web.json_response({"message": error_message, "success": False}, status=500)


async def scale_statefulset(request, apps_v1):
    """扩缩容StatefulSet"""
    try:
        data = await request.json()
        namespace = data.get('namespace')
        statefulset_name = data.get('statefulset')
        replicas = data.get('replicas')

        if not namespace or not statefulset_name or replicas is None:
            return web.json_response({"error": "缺少必要参数: namespace, statefulset 和 replicas"}, status=400)

        if not isinstance(replicas, int) or replicas < 0:
            return web.json_response({"error": "replicas必须是非负整数"}, status=400)

        # 获取当前的StatefulSet
        statefulset = await apps_v1.read_namespaced_stateful_set(statefulset_name, namespace)
        if not statefulset:
            return web.json_response({"error": f"未找到StatefulSet {namespace}/{statefulset_name}"}, status=404)

        # 更新副本数
        statefulset.spec.replicas = replicas

        # 应用更新
        await apps_v1.patch_namespaced_stateful_set_scale(statefulset_name, namespace, statefulset)

        logger.info(f"StatefulSet【{namespace}/{statefulset_name}】副本数更改为 {replicas}")
        return web.json_response(
            {"success": True, "message": f"StatefulSet {namespace}/{statefulset_name} scaled to {replicas} replicas"}
        )

    except ApiException as e:
        error_message = f"扩缩容StatefulSet失败: {e}"
        logger.error(error_message)
        return web.json_response({"message": error_message, "success": False}, status=e.status or 500)
    except Exception as e:
        error_message = f"扩缩容StatefulSet时发生未知错误: {str(e)}"
        logger.exception(error_message)
        return web.json_response({"message": error_message, "success": False}, status=500)


async def restart_daemonset(request, apps_v1):
    """重启DaemonSet"""
    try:
        data = await request.json()
        namespace = data.get('namespace')
        daemonset_name = data.get('daemonset')

        if not namespace or not daemonset_name:
            return web.json_response({"error": "缺少必要参数: namespace 和 daemonset"}, status=400)

        # 获取当前的DaemonSet
        daemonset = await apps_v1.read_namespaced_daemon_set(daemonset_name, namespace)
        if not daemonset:
            return web.json_response({"error": f"未找到DaemonSet {namespace}/{daemonset_name}"}, status=404)

        # 创建重启补丁
        patch = {
            "spec": {
                "template": {
                    "metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": datetime.now().isoformat()}}
                }
            }
        }

        # 应用补丁重启DaemonSet
        await apps_v1.patch_namespaced_daemon_set(daemonset_name, namespace, patch)

        logger.info(f"重启DaemonSet【{namespace}/{daemonset_name}】")
        return web.json_response(
            {"success": True, "message": f"DaemonSet {namespace}/{daemonset_name} restarted successfully"}
        )

    except ApiException as e:
        error_message = f"重启DaemonSet失败: {e}"
        logger.error(error_message)
        return web.json_response({"message": error_message, "success": False}, status=e.status or 500)
    except Exception as e:
        error_message = f"重启DaemonSet时发生未知错误: {str(e)}"
        logger.exception(error_message)
        return web.json_response({"message": error_message, "success": False}, status=500)
