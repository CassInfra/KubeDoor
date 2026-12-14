import asyncio, utils, json, sys, base64, os, re
from functools import partial
from urllib.parse import urlencode
import aiohttp
from aiohttp import ClientSession, WSMsgType, web
from kubernetes_asyncio import client
from kubernetes_asyncio.client.rest import ApiException
from datetime import datetime
from loguru import logger
from res_manager import configmap_manager
from res_manager import coredns_manager
from res_manager import service_manager
from res_manager import ingress_manager
from res_manager import pod_manager
from res_manager import istio_manager
from res_manager import vmagent_manager
from res_manager import stateful_daemon_manager
from res_manager.node_manager import get_nodes_list, cordon_nodes, uncordon_nodes

from func_manager import k8s_resource_handler
from func_manager import net_probe
from func_manager.upimage_monitor import DeploymentMonitor, update_image
from func_manager.restart_service import RebootService
from func_manager.k8s_event_monitor import K8sEventMonitor
from func_manager.event_monitor_config import *
from func_manager.admis_service import AdmisService
from func_manager.jvm_config import get_jvm_configs
from scaler.balance_node_pod_service import BalanceNodeService
from func_manager.mcp_service import MCPService
from func_manager.workload_cache import WorkloadCache
from func_manager.workload_streamer import WorkloadStreamer
from func_manager.ai_tools import AiToolHandler
from func_manager.pod_exec import PodExecManager
from func_manager.pod_log_stream import PodLogStreamer, MAX_STREAMS as MAX_LOG_STREAMS
from func_manager.ws_lifecycle import run_connection_tasks, MasterConnection, ws_compress_wbits
from func_manager import internal_auth
from func_manager import notifier
from func_manager import oss_url
from func_manager import tls_certs
from k8s_client_manager import OffloadApiClient, load_incluster_config
from scaler.scale_service import ScaleService
from scaler.cci_scaler import get_schedule_profile_info
from load_balance import (
    MigrationBatchBusy, analyze_and_plan, execute_plan, get_isolated_pods, cleanup_pods, restore_cordoned_nodes,
)


# 配置日志
logger.remove()
logger.add(
    sys.stderr,
    format='<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> [<level>{level}</level>] <level>{message}</level>',
    level='INFO',
)

VERSION = utils.get_version()
# 全局变量
ws_conn = None
http_session = None  # 全局 HTTP session，用于转发请求
v1 = None  # AppsV1Api
batch_v1 = None  # BatchV1Api
core_v1 = None  # CoreV1Api
log_core_v1 = None  # 只给 Pod 日志 follow 用的 CoreV1Api(独立连接池,长连接不能占普通调用的连接池)
networking_v1 = None  # NetworkingV1Api
admission_api = None  # AdmissionregistrationV1Api
custom_api = None  # CustomObjectsApi（用于访问Metrics API）
deployment_monitor = None  # DeploymentMonitor实例
event_monitor = None  # K8sEventMonitor实例
# 用于存储 WebSocket 请求的 Future
request_futures = {}
admis_service = None
scale_service = None
balance_node_service = None
mcp_service = None
update_image_handler = None
reboot_service = None
workload_cache = None  # Deployment/Pod 的 list+watch 内存缓存
workload_streamer = None  # 把缓存变化推给 master 的订阅者
ai_tool_handler = None
pod_exec_manager = None  # Pod 终端(web shell)会话
pod_log_streamer = None  # Pod 实时日志流
# create_task 的结果要留引用(事件循环只持有弱引用),顺便取走异常,免得 "Task exception was never retrieved"
_background_tasks = set()


def _spawn(coro):
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_task_done)
    return task


def _background_task_done(task):
    _background_tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        exc = task.exception()
        logger.warning(f"后台任务异常: {type(exc).__name__}: {exc}")


def init_kubernetes():
    """在程序启动时加载 Kubernetes 配置并初始化客户端"""
    global v1, batch_v1, core_v1, log_core_v1, networking_v1, admission_api, custom_api, deployment_monitor, event_monitor, scale_service, admis_service, balance_node_service, mcp_service, update_image_handler, reboot_service, workload_cache, workload_streamer, ai_tool_handler, pod_exec_manager, pod_log_streamer
    try:
        # 设成默认配置,下面不传配置的 OffloadApiClient()、get_default_copy() 和终端的 WsApiClient() 都从它复制
        load_incluster_config()
        ai_tool_handler = AiToolHandler()
        # 大响应的反序列化放到线程里做,list 全集群对象时不卡事件循环(探活 / 心跳 / watch 都在这个循环上)
        v1 = client.AppsV1Api(OffloadApiClient())
        batch_v1 = client.BatchV1Api(OffloadApiClient())
        core_v1 = client.CoreV1Api(OffloadApiClient())
        # Pod 日志 follow 是长连接,单独一个连接池,大小和日志流上限一致。
        # 以前和 core_v1 共用一个池(上限 100),日志流开多了池子被占满,所有 core_v1 调用都永远等不到连接
        log_configuration = client.Configuration.get_default_copy()
        log_configuration.connection_pool_maxsize = MAX_LOG_STREAMS
        log_core_v1 = client.CoreV1Api(OffloadApiClient(log_configuration))
        networking_v1 = client.NetworkingV1Api(OffloadApiClient())
        admission_api = client.AdmissionregistrationV1Api(OffloadApiClient())
        custom_api = client.CustomObjectsApi(OffloadApiClient())
        deployment_monitor = DeploymentMonitor(v1, core_v1)
        event_monitor = K8sEventMonitor(core_v1)
        scale_service = ScaleService(v1, core_v1, custom_api, delete_cronjob_or_not)
        balance_node_service = BalanceNodeService(core_v1, v1)
        workload_cache = WorkloadCache(core_v1, v1)
        workload_streamer = WorkloadStreamer(workload_cache)
        mcp_service = MCPService(core_v1, custom_api, v1, workload_cache)
        reboot_service = RebootService(v1, delete_cronjob_or_not)
        update_image_handler = partial(update_image, apps_v1=v1, deployment_monitor=deployment_monitor)
        admis_service = AdmisService(v1, core_v1, admission_api, request_futures)
        pod_exec_manager = PodExecManager(core_v1)
        pod_log_streamer = PodLogStreamer(log_core_v1)
        logger.info("Kubernetes 配置加载成功")
    except Exception as e:
        logger.error(f"加载 Kubernetes 配置失败: {e}")
        raise


_JSON_CONTENT_TYPE = re.compile(r"^application/(?:[\w.+-]+?\+)?json")  # 和 aiohttp resp.json() 的判断一致
_BINARY_CONTENT_TYPES = ('application/gzip', 'application/octet-stream')


def _message_size(message):
    # json.dumps 默认 ensure_ascii,绝大多数回包是纯 ASCII,isascii() 是 O(1),不用为了算大小再编码一遍
    return len(message) if message.isascii() else len(message.encode())


def _body_for_log(path, body):
    """转发请求日志里的请求体：vmagent 抓取任务可能带 basic_auth 口令，不记原文；其它请求体太长时截断。"""
    if path == '/api/agent/vmagent/jobs':
        return '<vmagent 抓取任务 ConfigMap>'
    try:
        text = json.dumps(body)
    except Exception:
        return '<无法序列化>'
    return text if len(text) <= 2048 else text[:2048] + '…'


async def handle_http_request(
    ws: MasterConnection, request_id: str, method: str, query: dict, body: dict, path: str, headers: dict = None
):
    """把 master 转来的请求发给本机 HTTPS 服务,结果回给 master(使用全局 session 复用连接)

    JSON 响应体原样拼进回包:以前先 resp.json() 再 send_json,大响应要在事件循环里多做一遍解析和序列化。
    回包超过单条消息上限时改回错误:否则 master 收到超限消息会断开整条连接,其它在途请求全部失败。
    headers:转给 pod-mgr 时带的对象存储地址(func_manager/oss_url.py),可能有账号密码,不写进日志。
    """
    message = None
    try:
        logger.info(f"转发请求: {method} {path}?{urlencode(query)}【{_body_for_log(path, body)}】")
        if method not in ("GET", "POST", "DELETE"):
            response_data = {"success": False, "error": f"agent收到master发来的不支持的请求方法: {method}"}
            logger.error(response_data["error"])
        else:
            merged_headers = dict(headers or {})
            merged_headers.update(internal_auth.auth_headers())
            options = {"params": query, "ssl": False}
            if merged_headers:
                options["headers"] = merged_headers
            if method == "GET":
                options["timeout"] = aiohttp.ClientTimeout(total=300)
            else:
                options["json"] = body
            async with http_session.request(method, path, **options) as resp:
                content_type = resp.content_type
                if method == "GET" and content_type in _BINARY_CONTENT_TYPES:
                    # 处理二进制响应（如 gzip 文件下载）
                    response_data = {
                        "binary": True,
                        "content_type": content_type,
                        "content_disposition": resp.headers.get('Content-Disposition', ''),
                        "data": base64.b64encode(await resp.read()).decode('utf-8'),
                    }
                elif _JSON_CONTENT_TYPE.match(content_type) and (method == "GET" or resp.status < 400):
                    text = (await resp.text()).strip()
                    if text[:1] in ("{", "[") and text[-1:] in ("}", "]"):
                        message = f'{{"type": "response", "request_id": {json.dumps(request_id)}, "response": {text}}}'
                    else:
                        response_data = json.loads(text) if text else None  # 空响应体和 resp.json() 一样当 None
                else:
                    response_data = await resp.json()
                    if resp.status >= 400:
                        logger.error(f"请求返回错误状态码 {resp.status}: {method} {path} -> {response_data}")
                        response_data = {"success": False, "status": resp.status, **response_data}
    except asyncio.TimeoutError:
        response_data = {"success": False, "error": "agent 本地处理请求超时"}
        logger.error(f"转发请求超时: {method} {path}")
    except Exception as e:
        response_data = {"success": False, "error": str(e) or type(e).__name__}
        logger.error(f"转发请求失败: {method} {path}: {type(e).__name__}: {e}")

    if message is None:
        message = json.dumps({"type": "response", "request_id": request_id, "response": response_data})
    size = _message_size(message)
    if size > WS_MAX_MSG_SIZE:
        error = (f"响应过大({size / 1048576:.1f} MB),超过 agent 与 master 之间单条消息 "
                 f"{WS_MAX_MSG_SIZE // 1048576} MB 的上限,请缩小查询范围(例如按命名空间查询)")
        logger.error(f"回包过大,改回错误: {method} {path} {size / 1048576:.1f} MB")
        message = json.dumps({"type": "response", "request_id": request_id, "response": {"success": False, "error": error}})
    try:
        await ws.send_str(message)
    except Exception as e:
        logger.warning(f"回包发送失败: {method} {path}: {e}")


async def process_request(ws: MasterConnection):
    """处理服务端发送的请求(接收循环里只做分发,不 await 耗时操作)"""
    async for msg in ws:
        if msg.type == WSMsgType.TEXT:
            try:
                data = json.loads(msg.data)
            except json.JSONDecodeError:
                # 不打印原文:ai_tool 消息的参数里可能有数据库密码
                logger.error(f"收到无法解析的消息(长度 {len(msg.data)}),已忽略")
                continue
            if data.get("type") == "heartbeat_ack":
                ws.on_ack()
            elif data.get("type") == "admis":
                request_id = data.get("request_id")
                deploy_res = data.get("deploy_res")
                logger.info(f"收到 admis 消息：{request_id} {deploy_res}")
                if request_id in request_futures:
                    request_futures[request_id].set_result(deploy_res)
                    del request_futures[request_id]
            elif data.get("type") == "ai_tool":
                _spawn(ai_tool_handler.handle(ws, data))
            elif data.get("type") == "request":
                request_id = data["request_id"]
                method = data["method"]
                query = data["query"]
                body = data["body"]
                # /api/pod/* 交给本机 pod-mgr(新 master 带来的对象存储地址放进请求头),其余交给本进程的 HTTPS 服务
                path, headers = oss_url.local_request(data)
                _spawn(handle_http_request(ws, request_id, method, query, body, path, headers))
            elif data.get("type") == "start_pod_logs":
                # 开始Pod日志流(同步建任务,不等待)
                pod_log_streamer.start(ws, data)
            elif data.get("type") == "stop_pod_logs":
                # 停止Pod日志流
                pod_log_streamer.stop(data.get("connection_id"))
            elif data.get("type") == "workload_sub":
                # 页面订阅 Deployment/Pod 实时状态(master 每次都发全量期望状态)
                workload_streamer.subscribe(ws, data)
            elif data.get("type") == "workload_unsub":
                workload_streamer.unsubscribe(data.get("sub_id"))
            elif data.get("type") == "pod_exec":
                # Pod 终端:start / stdin / resize / ack / stop,同步入队不等待
                pod_exec_manager.handle(ws, data)
        elif msg.type == WSMsgType.ERROR:
            logger.error(f"WebSocket 错误：{msg.data}")


async def heartbeat(ws: MasterConnection):
    """定期发送心跳;发送失败 / 超时、master 不再回应心跳时退出,由上层断开重连"""
    while True:
        try:
            ws.check_alive()
            await ws.send_json({"type": "heartbeat"})
            logger.debug("成功发送心跳")
            await asyncio.sleep(HEARTBEAT_INTERVAL)
        except Exception as e:
            logger.error(f"心跳发送失败：{e}")
            break


async def monitor_health_check():
    """定期健康检查，监控事件传输状态"""
    last_check_time = datetime.now()
    while True:
        try:
            await asyncio.sleep(HEALTH_CHECK_INTERVAL)  # 健康检查间隔

            current_time = datetime.now()

            # 检查WebSocket连接健康状态
            if not event_monitor.is_websocket_healthy():
                logger.warning("⚠️ 健康检查: WebSocket连接不健康")
                raise Exception("WebSocket连接不健康")

            # 检查事件监控状态
            if not event_monitor.is_running:
                logger.warning("⚠️ 健康检查: 事件监控未运行")
                raise Exception("事件监控未运行")

            # 检查K8s事件 watch 是否长时间没有活动(集群安静时可以很久没有事件,但 watch 每几分钟会重连一次)
            if event_monitor.last_alive_time:
                idle_seconds = (current_time - event_monitor.last_alive_time).total_seconds()
                if idle_seconds > EVENT_TIMEOUT_THRESHOLD:
                    logger.warning(f"⚠️ 健康检查: K8s事件 watch 已有 {idle_seconds:.0f} 秒没有活动")

            # 定期输出统计信息
            time_since_last_check = current_time - last_check_time
            if time_since_last_check.total_seconds() > STATS_REPORT_INTERVAL:
                logger.debug(
                    f"📊 事件监控状态: 已处理 {event_monitor.event_count} 个事件, WebSocket健康: {event_monitor.is_websocket_healthy()}"
                )
                last_check_time = current_time

        except Exception as e:
            logger.error(f"健康检查失败：{e}")
            break


async def connect_to_server():
    """连接到 WebSocket 服务端，并处理连接断开的情况"""
    # ai_tools=1:支持通用 AI 工具;data_tools=1:支持 AI 只读查询数据库 / Redis / ES(master 按这两个标记判断 agent 版本)
    # notify=1:运维通知经这条连接发给 master({"type": "notify"}),由 master 发到 IM
    uri = f"{utils.KUBEDOOR_MASTER}/ws?env={utils.PROM_K8S_TAG_VALUE}&ver={VERSION}&ai_tools=1&data_tools=1&notify=1"
    while True:
        try:
            async with ClientSession() as session:
                # heartbeat:协议层 ping/pong。链路断了或 master 不再响应时 aiohttp 会主动断开,
                # 以前没开,连接"假死"时 agent 一直以为连着,只能重启
                # compress:请求 permessage-deflate 压缩,大的 JSON 回包压缩后小很多;master 不接受时自动不压缩
                async with session.ws_connect(
                    uri, ssl=False, max_msg_size=WS_MAX_MSG_SIZE, heartbeat=WS_PING_INTERVAL,
                    compress=ws_compress_wbits(),
                ) as raw_ws:
                    logger.info(f"成功连接到服务端(消息压缩: {'已启用' if raw_ws.compress else '未启用'})")
                    # 各模块都通过 MasterConnection 发送:每次发送带超时,master 不再回应心跳时判定连接失效
                    ws = MasterConnection(raw_ws, WS_SEND_TIMEOUT, HEARTBEAT_ACK_TIMEOUT)
                    global ws_conn
                    ws_conn = ws
                    if admis_service:
                        admis_service.set_ws_conn(ws)

                    # 设置事件监听器的WebSocket连接
                    event_monitor.set_websocket_connection(ws)
                    # 实时状态推送改用新连接,旧连接上的订阅作废(master 会重新下发)
                    workload_streamer.attach(ws)
                    # 运维通知改走新连接,断线期间暂存的马上补发
                    notifier.attach(ws)

                    try:
                        await run_connection_tasks(ws, event_monitor, process_request, heartbeat, monitor_health_check)
                    finally:
                        notifier.detach(ws)
                        event_monitor.set_websocket_connection(None)
                        workload_streamer.detach()
                        pod_exec_manager.close_all()
                        # 浏览器那头的日志连接跟着旧连接一起没了,日志流全部停掉(否则一直占着连接池)
                        pod_log_streamer.close_all()
                        ws_conn = None
                        if admis_service:
                            admis_service.set_ws_conn(None)
                        await ws.close(WS_CLOSE_TIMEOUT)

        except Exception as e:
            logger.error(f"连接到服务端失败：{e}")
            # 确保清理资源
            notifier.detach()
            if event_monitor:
                await event_monitor.stop_monitoring()
                event_monitor.set_websocket_connection(None)
            if workload_streamer:
                workload_streamer.detach()
            ws_conn = None
            if admis_service:
                admis_service.set_ws_conn(None)
        logger.info(f"等待 {WEBSOCKET_RECONNECT_DELAY} 秒后重新连接...")
        await asyncio.sleep(WEBSOCKET_RECONNECT_DELAY)


async def health_check(request):
    return web.json_response({"ver": VERSION, "status": "healthy"})


async def get_cci_schedule_profile(custom_api, apps_v1_api, request):
    """获取ScheduleProfile信息"""
    namespace = request.query.get("namespace")
    deployment_name = request.query.get("deployment")
    if not namespace or not deployment_name:
        return web.json_response({"error": "缺少namespace或deployment参数"}, status=400)
    try:
        result = await get_schedule_profile_info(custom_api, apps_v1_api, namespace, deployment_name)
        return web.json_response(result)
    except Exception as e:
        logger.error(f"获取ScheduleProfile失败: {e}")
        return web.json_response({"error": str(e)}, status=500)


async def delete_cronjob_or_not(cronjob_name, job_type):
    """判断是否是一次性 job，是的话删除"""
    if job_type == "once":
        namespace = os.environ.get("POD_NAMESPACE") or "kubedoor"
        try:
            await batch_v1.delete_namespaced_cron_job(
                name=cronjob_name, namespace=namespace, body=client.V1DeleteOptions()
            )
            logger.info(f"CronJob '{cronjob_name}' deleted successfully.")
        except ApiException as e:
            logger.exception(f"删除 CronJob '{cronjob_name}' 时出错: {e}")
            utils.send_msg(f"Error when deleting CronJob '【{utils.PROM_K8S_TAG_VALUE}】{cronjob_name}'!")


async def scale(request):
    if scale_service is None:
        logger.error("ScaleService 尚未初始化")
        return web.json_response({"message": "Scale service 未初始化", "success": False}, status=500)
    return await scale_service.handle_scale(request)


# ==================== 负载均衡接口 ====================

async def handle_load_balance_analyze(request):
    """🔄 分析负载并生成迁移计划"""
    try:
        body = await request.json()
        config = body.get("config", {})
        result = await analyze_and_plan(core_v1, v1, custom_api, config)
        return web.json_response({"success": True, "data": result})
    except Exception as e:
        logger.error(f"❌ 负载均衡分析失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def handle_load_balance_execute(request):
    """🚀 执行迁移计划"""
    try:
        body = await request.json()
        migrations = body.get("migrations", [])
        exclude_nodes = body.get("exclude_nodes", [])
        if not migrations:
            return web.json_response({"success": False, "error": "迁移列表为空"}, status=400)
        result = await execute_plan(core_v1, v1, custom_api, migrations, exclude_nodes)
        return web.json_response({"success": True, "data": result})
    except MigrationBatchBusy as e:
        # 已有一批在执行:直接拒绝,不排队,没有碰任何节点
        logger.warning(f"⛔ 拒绝执行迁移计划: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=409)
    except Exception as e:
        logger.error(f"❌ 负载均衡执行失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def handle_load_balance_isolated(request):
    """🔍 获取隔离Pod列表"""
    try:
        config = {
            "exclude_namespaces": request.query.get("exclude_namespaces", "kube-system,kube-public,istio-system").split(",")
        }
        result = await get_isolated_pods(core_v1, v1, custom_api, config)
        return web.json_response({"success": True, "data": result})
    except Exception as e:
        logger.error(f"❌ 获取隔离Pod列表失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def handle_load_balance_cleanup(request):
    """🧹 清理隔离Pod"""
    try:
        body = await request.json()
        pods = body.get("pods", [])
        if not pods:
            return web.json_response({"success": False, "error": "Pod列表为空"}, status=400)
        result = await cleanup_pods(core_v1, v1, custom_api, pods)
        return web.json_response({"success": True, "data": result})
    except Exception as e:
        logger.error(f"❌ 清理隔离Pod失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def handle_load_balance_nodes_cpu(request):
    """🖥️ 获取节点CPU使用率"""
    try:
        from load_balance.load_balancer import LoadBalancer
        lb = LoadBalancer(core_v1, v1, custom_api)
        nodes_cpu = await lb.get_all_nodes_cpu()
        return web.json_response({"success": True, "data": nodes_cpu})
    except Exception as e:
        logger.error(f"❌ 获取节点CPU失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def handle_load_balance_namespaces(request):
    """📋 获取所有namespace列表"""
    try:
        from load_balance.load_balancer import LoadBalancer
        lb = LoadBalancer(core_v1, v1, custom_api)
        namespaces = await lb.get_all_namespaces()
        return web.json_response({"success": True, "data": namespaces})
    except Exception as e:
        logger.error(f"❌ 获取namespace列表失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def handle_load_balance_check_pods(request):
    """🔍 检查Pod Ready状态"""
    try:
        data = await request.json()
        pods = data.get("pods", [])
        from load_balance.load_balancer import check_pods_status
        result = await check_pods_status(core_v1, pods)
        return web.json_response({"success": True, "data": result})
    except Exception as e:
        logger.error(f"❌ 检查Pod状态失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def ensure_internal_token_secret():
    """把当前内部令牌写入 kubedoor-agent-credentials Secret，供 CronJob 回调使用。"""
    token = internal_auth.load_internal_token()
    if not token or core_v1 is None:
        return False
    namespace = os.environ.get("POD_NAMESPACE") or "kubedoor"
    name = "kubedoor-agent-credentials"
    data = {"KUBEDOOR_INTERNAL_TOKEN": base64.b64encode(token.encode("utf-8")).decode("ascii")}
    try:
        try:
            await core_v1.read_namespaced_secret(name=name, namespace=namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise
            await core_v1.create_namespaced_secret(
                namespace=namespace,
                body=client.V1Secret(
                    metadata=client.V1ObjectMeta(name=name, namespace=namespace),
                    data=data,
                ),
            )
            return True
        await core_v1.patch_namespaced_secret(name=name, namespace=namespace, body={"data": data})
        return True
    except Exception as exc:
        logger.warning(f"同步内部令牌到 Secret {name} 失败: {type(exc).__name__}: {exc}")
        return False


async def cron(request):
    """创建定时任务，执行扩缩容或重启"""
    if not internal_auth.load_internal_token():
        return web.json_response(
            {
                "success": False,
                "message": "缺少内部令牌，无法创建定时任务；请修复 Agent 或重新应用安装清单",
            },
            status=500,
        )
    if not await ensure_internal_token_secret():
        return web.json_response(
            {
                "success": False,
                "message": "内部令牌写入 Secret 失败，无法创建定时任务；请检查 Agent RBAC",
            },
            status=500,
        )

    request_info = await request.json()
    cron_expr = request_info.get("cron")
    time_expr = request_info.get("time")
    type_expr = request_info.get("type")
    service = request_info.get("service")
    deployment_name = service['deployment_list'][0].get("deployment_name")
    name_pre = f"{type_expr}-{'once' if time_expr else 'cron'}-{deployment_name}"
    job_type = "once" if time_expr else "cron"
    cron_new = f"{time_expr[4]} {time_expr[3]} {time_expr[2]} {time_expr[1]} *" if time_expr else cron_expr
    service['deployment_list'][0]["job_name"] = name_pre
    service['deployment_list'][0]["job_type"] = job_type
    namespace = os.environ.get("POD_NAMESPACE") or "kubedoor"
    url = utils.cron_callback_url(type_expr, request.query, namespace=namespace)
    cronjob = client.V1CronJob(
        metadata=client.V1ObjectMeta(name=name_pre),
        spec=client.V1CronJobSpec(
            schedule=cron_new,
            time_zone="Asia/Shanghai",
            job_template=client.V1JobTemplateSpec(
                spec=client.V1JobSpec(
                    template=client.V1PodTemplateSpec(
                        metadata=client.V1ObjectMeta(labels={"app": name_pre}),
                        spec=client.V1PodSpec(
                            restart_policy="Never",
                            containers=[
                                client.V1Container(
                                    name=name_pre,
                                    image="registry.cn-shenzhen.aliyuncs.com/starsl/busybox-curl",
                                    command=[
                                        "sh",
                                        "-c",
                                        'exec curl -sS -k -X POST -H "Content-Type: application/json" -H "X-Kubedoor-Internal-Token: ${KUBEDOOR_INTERNAL_TOKEN}" -d "${CRON_PAYLOAD}" "${CRON_URL}"',
                                    ],
                                    env=[
                                        client.V1EnvVar(name="CRONJOB_TYPE", value=job_type),
                                        client.V1EnvVar(name="CRON_PAYLOAD", value=json.dumps(service)),
                                        client.V1EnvVar(name="CRON_URL", value=url),
                                        client.V1EnvVar(
                                            name="KUBEDOOR_INTERNAL_TOKEN",
                                            value_from=client.V1EnvVarSource(
                                                secret_key_ref=client.V1SecretKeySelector(
                                                    name="kubedoor-agent-credentials",
                                                    key="KUBEDOOR_INTERNAL_TOKEN",
                                                )
                                            ),
                                        ),
                                    ],
                                )
                            ],
                        ),
                    )
                )
            ),
        ),
    )

    try:
        await batch_v1.create_namespaced_cron_job(namespace=namespace, body=cronjob)
        content = f"CronJob '{name_pre}' created successfully."
        logger.info(content)
        utils.send_msg(f'【{utils.PROM_K8S_TAG_VALUE}】{content}')
        return web.json_response({"message": "ok"})
    except Exception as e:
        error_message = json.loads(e.body).get("message") if hasattr(e, 'body') and e.body else "执行失败"
        logger.error(error_message)
        return web.json_response({"message": error_message}, status=500)


async def setup_routes(app):
    app.router.add_get('/api/health', health_check)
    app.router.add_post('/api/scale', scale)
    app.router.add_post('/api/cron', cron)
    if update_image_handler is None:
        raise RuntimeError("UpdateImage handler 未初始化")
    app.router.add_post('/api/update-image', update_image_handler)
    if reboot_service is None:
        raise RuntimeError("RebootService 未初始化")
    app.router.add_post('/api/restart', reboot_service.reboot)
    if admis_service is None:
        raise RuntimeError("AdmisService 未初始化")
    app.router.add_get('/api/admis_switch', admis_service.admis_switch)
    app.router.add_post('/api/admis', admis_service.admis_mutate)

    if mcp_service is None:
        raise RuntimeError("MCPService 未初始化")
    app.router.add_get('/api/get_dpm_pods', mcp_service.get_deployment_pods)
    app.router.add_get('/api/events', mcp_service.get_namespace_events)
    app.router.add_get('/api/nodes', mcp_service.get_nodes_info)
    if balance_node_service is None:
        raise RuntimeError("BalanceNodeService 未初始化")
    app.router.add_post('/api/balance_node', balance_node_service.balance_node)  # 未使用的接口
    # CCI扩容接口
    app.router.add_get('/api/cci/schedule-profile', lambda request: get_cci_schedule_profile(custom_api, v1, request))
    # node管理接口
    app.router.add_get('/api/nodes/list', lambda request: get_nodes_list(core_v1, custom_api, request, workload_cache))
    app.router.add_post('/api/nodes/cordon', lambda request: cordon_nodes(core_v1, request))
    app.router.add_post('/api/nodes/uncordon', lambda request: uncordon_nodes(core_v1, request))
    # ConfigMap管理接口
    app.router.add_get('/api/agent/configmaps', lambda request: configmap_manager.get_configmap_list(core_v1, request))
    app.router.add_get('/api/agent/namespaces', lambda request: configmap_manager.get_namespace_list(core_v1, request))
    # vmagent 额外抓取任务：master「采集任务配置」页下发 vmagent-jobs ConfigMap
    app.router.add_post('/api/agent/vmagent/jobs',
                        lambda request: vmagent_manager.apply_jobs(v1, core_v1, request))
    # CoreDNS管理接口(kube-system/coredns 的 hosts 自定义解析)
    app.router.add_get('/api/agent/coredns', lambda request: coredns_manager.get_coredns(core_v1, request))
    app.router.add_post('/api/agent/coredns/save', lambda request: coredns_manager.save_coredns(core_v1, request))
    # 网络测试:从 agent 所在 Pod 解析域名(和业务 Pod 里 ping 一样)、测 TCP 端口(相当于 nc -zv)
    app.router.add_get('/api/agent/net/resolve', net_probe.handle_resolve)
    app.router.add_get('/api/agent/net/tcp', net_probe.handle_tcp)
    # Service管理接口
    app.router.add_get('/api/agent/services', lambda request: service_manager.get_service_list(core_v1, request))
    app.router.add_get(
        '/api/agent/service/endpoints', lambda request: service_manager.get_service_endpoints(core_v1, request)
    )
    app.router.add_get(
        '/api/agent/service/first-port', lambda request: service_manager.get_service_first_port(core_v1, request)
    )
    # Ingress管理接口
    app.router.add_get('/api/agent/ingresses', lambda request: ingress_manager.get_ingress_list(networking_v1, request))
    app.router.add_get(
        '/api/agent/ingress/rules',
        lambda request: ingress_manager.get_ingress_rules(custom_api, request),
    )
    # Pod管理接口
    app.router.add_get('/api/agent/pods', lambda request: pod_manager.get_pod_list(core_v1, custom_api, request))
    # VirtualService管理接口
    app.router.add_get('/api/agent/istio/vs', lambda request: istio_manager.get_virtualservice(custom_api, request))
    app.router.add_get(
        '/api/agent/istio/vs/detail', lambda request: istio_manager.get_virtualservice_detail(custom_api, request)
    )
    # 路由摘要:AI 排障用,按 host / namespace / name 过滤,只返回 gateways、hosts、match 和 destination
    app.router.add_get(
        '/api/agent/istio-routes', lambda request: istio_manager.get_virtualservice_routes(custom_api, request)
    )
    app.router.add_post(
        '/api/agent/istio/vs/apply', lambda request: istio_manager.apply_virtualservice(custom_api, request)
    )
    app.router.add_delete(
        '/api/agent/istio/vs/delete', lambda request: istio_manager.delete_virtualservice(custom_api, request)
    )

    # K8S资源管理接口
    app.router.add_get('/api/agent/jvm/configs', lambda request: get_jvm_configs(v1, request))
    app.router.add_post('/api/agent/res/ops', k8s_resource_handler.handle_k8s_operation)
    app.router.add_get('/api/agent/res/content', k8s_resource_handler.handle_get_resource_content)
    app.router.add_delete('/api/agent/res/delete', k8s_resource_handler.handle_delete_resource)

    # StatefulSet管理接口
    app.router.add_get(
        '/api/agent/statefulsets', lambda request: stateful_daemon_manager.get_statefulset_list(v1, request)
    )
    app.router.add_get(
        '/api/agent/statefulset/pods',
        lambda request: stateful_daemon_manager.get_statefulset_pods(request, core_v1, custom_api, v1),
    )
    app.router.add_post(
        '/api/agent/statefulset/restart', lambda request: stateful_daemon_manager.restart_statefulset(request, v1)
    )
    app.router.add_post(
        '/api/agent/statefulset/scale', lambda request: stateful_daemon_manager.scale_statefulset(request, v1)
    )

    # DaemonSet管理接口
    app.router.add_get('/api/agent/daemonsets', lambda request: stateful_daemon_manager.get_daemonset_list(v1, request))
    app.router.add_get(
        '/api/agent/daemonset/pods',
        lambda request: stateful_daemon_manager.get_daemonset_pods(request, core_v1, custom_api, v1),
    )
    app.router.add_post(
        '/api/agent/daemonset/restart', lambda request: stateful_daemon_manager.restart_daemonset(request, v1)
    )

    # 负载均衡接口
    app.router.add_post('/api/load-balance/analyze', handle_load_balance_analyze)
    app.router.add_post('/api/load-balance/execute', handle_load_balance_execute)
    app.router.add_get('/api/load-balance/isolated', handle_load_balance_isolated)
    app.router.add_post('/api/load-balance/cleanup', handle_load_balance_cleanup)
    app.router.add_get('/api/load-balance/nodes-cpu', handle_load_balance_nodes_cpu)
    app.router.add_get('/api/load-balance/namespaces', handle_load_balance_namespaces)
    app.router.add_post('/api/load-balance/check-pods', handle_load_balance_check_pods)


_INTERNAL_AUTH_EXEMPT = frozenset({("GET", "/api/health"), ("POST", "/api/admis")})


@web.middleware
async def internal_auth_middleware(request, handler):
    if (request.method, request.path) in _INTERNAL_AUTH_EXEMPT:
        return await handler(request)
    if not internal_auth.verify_internal_token(request.headers.get(internal_auth.HEADER, "")):
        return web.json_response({"success": False, "error": "forbidden"}, status=403)
    return await handler(request)


async def create_https_app():
    # 下发 vmagent 抓取任务时 master 会把 ConfigMap（两个 YAML 文件）整体发过来，默认的 1 MiB 可能不够
    app = web.Application(middlewares=[internal_auth_middleware], client_max_size=4 * 1024 * 1024)
    await setup_routes(app)
    return app


async def start_https_server():
    """启动 HTTPS 服务器"""
    app = await create_https_app()
    import ssl

    cert_file, key_file, _ca_file = tls_certs.ensure_webhook_certs()
    ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ssl_context.load_cert_chain(cert_file, key_file)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', 443, ssl_context=ssl_context)
    await site.start()
    logger.info("HTTPS 服务器已启动，监听端口 443")
    if not await ensure_internal_token_secret():
        logger.warning("内部令牌未能写入 Secret，新建定时任务可能失败")
    if admis_service:
        try:
            await admis_service.ensure_webhook_ca_bundle()
        except Exception as exc:
            logger.warning(f"启动同步 MutatingWebhookConfiguration caBundle 失败: {exc}")
    while True:
        await asyncio.sleep(3600)


async def cleanup():
    """清理资源"""
    global http_session
    # 关掉运维通知的 Unix socket 和发送任务
    await notifier.stop()
    if ai_tool_handler:
        await ai_tool_handler.close()
    # 停止 Deployment/Pod 缓存和实时推送
    if workload_streamer:
        await workload_streamer.stop()
    if workload_cache:
        await workload_cache.stop()
    # 关闭 HTTP session
    if http_session:
        await http_session.close()
        logger.info("HTTP session 已关闭")
    # 关闭 K8S 客户端
    for api_client in [v1, batch_v1, core_v1, log_core_v1, networking_v1, admission_api, custom_api]:
        if api_client and hasattr(api_client, 'api_client'):
            try:
                await api_client.api_client.close()
            except Exception as e:
                logger.warning(f"关闭 K8S 客户端失败: {e}")
    logger.info("K8S 客户端已关闭")


async def main():
    """主函数"""
    global http_session
    # 运维通知最先启动:之后 utils.send_msg 入队(经 master 发送,断线时暂存),并开 Unix socket 接收 pod-mgr 的通知
    await notifier.start()
    init_kubernetes()  # 初始化 Kubernetes 配置
    # Deployment/Pod 缓存跟进程走,只启动一次,不随 master 连接重建
    workload_cache.start()
    workload_streamer.start()
    # 清理上次残留的节点终端临时 pod(agent 崩溃重启时可能有孤儿)
    asyncio.create_task(pod_exec_manager.cleanup_orphans())
    # 上次节点均衡执行到一半 agent 退出(升级、OOM、被杀)时留下的不可调度节点,按注解恢复;失败只记日志
    _spawn(restore_cordoned_nodes(core_v1))
    # 初始化全局 HTTP session
    timeout = aiohttp.ClientTimeout(total=120)
    http_session = ClientSession(timeout=timeout)
    logger.info("HTTP session 已初始化")
    try:
        await asyncio.gather(connect_to_server(), start_https_server())
    finally:
        await cleanup()


if __name__ == "__main__":
    asyncio.run(main())
