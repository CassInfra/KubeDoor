import asyncio
import json
import pathlib
import sys
import time

_TOOLS_DIR = pathlib.Path(__file__).resolve().parent.parent / 'kubedoor-tools'
if _TOOLS_DIR.is_dir() and str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))
import base64
import re
import uuid
import aiohttp
from datetime import datetime, timedelta
from aiohttp import web, WSMsgType
from loguru import logger
import utils, prom_real_time_data
import db
import general_settings
import auth
from auth import principal_of
from agent_install import api as agent_install_api
import vmagent_jobs
import jvm_config
from multidict import MultiDict
from istio_route import handlers as istio_handlers
from func_manager import namespace_cache
from func_manager import online_index
from func_manager import prom_http
from func_manager import prom_overview
from func_manager import top_queries
from func_manager import db_api
from func_manager import silence_api
from func_manager import data_retention
from func_manager import ai_api
from func_manager import code_info
from func_manager import runtime_config
from tracing import api as tracing_api
from logsearch import api as logsearch_api
import cluster_architecture as cluster_architecture_api
from func_manager.workload_relay import WorkloadRelay
from func_manager.pod_exec_relay import PodExecRelay
from func_manager.pod_log_relay import PodLogRelay
from notify import api as notify_api
from notify import notify
import image_tags_fetcher
import image_settings
import image_updates
import installation_health
from k8s_event import process_k8s_event_async, init_pg_tables_async
from k8s_event import rules_api as event_rules_api
from k8s_event.event_query_api import query_k8s_events_handler, get_k8s_events_menu_options
from promql import deployment_node
from load_balance import get_service as get_lb_service
from load_balance.runs import registry as lb_runs  # 节点均衡执行的按集群互斥(同一集群同一时间只允许一个迁移)

logger.remove()


# 自定义格式化函数，将WARNING显示为WARN
def custom_formatter(record):
    level_name = record["level"].name
    if level_name == "WARNING":
        level_name = "WARN"

    # 替换原始的level为自定义的level_name
    custom_record = record.copy()
    custom_record["level"] = type('Level', (), {'name': level_name, 'no': record["level"].no})()

    return (
        '<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> [<level>' + level_name + '</level>] <level>{message}</level>\n{exception}'
    )


logger.add(
    sys.stderr,
    format=custom_formatter,
    level='INFO',
    colorize=True,  # 启用颜色输出
)


async def init_db_and_schema(app):
    """aiohttp on_startup:初始化 PG 连接池并建表。失败则退出。"""
    try:
        await db.init_pool()
        await init_pg_tables_async()
        logger.info("PostgreSQL 连接池与表结构初始化成功")
    except Exception as exc:
        logger.error(f"PostgreSQL 初始化失败: {exc}")
        sys.exit(1)


async def close_db(app):
    """aiohttp on_cleanup:关闭 PG 连接池。"""
    await db.close_pool()


async def get_authorization_header(username, password):
    credentials = f'{username}:{password}'
    encoded_credentials = base64.b64encode(credentials.encode('utf-8')).decode('utf-8')
    return f'Basic {encoded_credentials}'


clients = {}
# Pod 实时日志(浏览器 /ws/pod-logs ⇄ agent)
pod_log_relay = PodLogRelay(clients)
# Deployment/Pod 实时状态推送(浏览器 /ws/workload-status ⇄ agent)
workload_relay = WorkloadRelay(clients)
# Pod 终端(浏览器 /ws/pod-exec ⇄ agent 上的 K8S exec)
pod_exec_relay = PodExecRelay(clients)

# agent 每 5 秒发一次心跳。判离线的超时要留足余量:以前和心跳间隔一样是 5 秒,
# 网络稍有抖动或两边事件循环稍忙就被误判离线,期间请求直接返回「目标客户端不在线」
AGENT_HEARTBEAT_TIMEOUT = 15
# 协议层 ping:agent 这么久没有任何消息就 ping,半个间隔内没有 pong 就断开(清理已经断掉的半开连接)
AGENT_WS_HEARTBEAT = 30
# 每收到一次心跳回一个 ack:agent 回过 ack 之后长时间收不到,就知道 master 没在处理这条连接,会主动重连
HEARTBEAT_ACK = '{"type": "heartbeat_ack"}'


def fail_pending_requests(env):
    """agent 断开时,还在等这个 agent 回包的请求立即失败(否则要白等到各自的超时,最长 300 秒)"""
    client = clients.get(env)
    events = (client or {}).get("response_events") or {}
    if not events:
        return
    queue = client.setdefault("response_queue", {})
    ai_ids = client.get("ai_request_ids") or set()
    for request_id, event in list(events.items()):
        if request_id in ai_ids:
            queue[request_id] = {"success": False, "error": {
                "code": "AGENT_DISCONNECTED", "message": "与 agent 的连接已断开,操作结果未知,请先查询实际状态"}}
        else:
            queue[request_id] = {"success": False, "error": "与 agent 的连接已断开,请求未完成"}
        event.set()
    logger.warning(f"客户端 env={env} 已断开,{len(events)} 个等待回包的请求直接返回失败")


async def handle_admis_request(ws, env, data):
    """处理 admis 请求的独立协程，避免阻塞 WebSocket 消息循环"""
    request_id = data["request_id"]
    namespace = data["namespace"]
    deployment = data["deployment"]
    try:
        logger.info(f"==========客户端 env={env} {request_id} {namespace} {deployment}")
        deploy_res = await utils.get_deploy_admis_async(
            env, namespace, deployment, include_jvm=data.get('jvm_config') is True
        )
        await ws.send_json({"type": "admis", "request_id": request_id, "deploy_res": deploy_res})
    except Exception as e:
        logger.error(f"处理 admis 请求失败: env={env}, request_id={request_id}, error={e}")
        # 必须回发响应，否则 agent 端 future 收不到结果会干等满 30s 导致 webhook 超时
        try:
            await ws.send_json(
                {"type": "admis", "request_id": request_id, "deploy_res": [503, "master 处理 admis 请求异常"]}
            )
        except Exception as send_err:
            logger.error(f"回发 admis 异常响应失败: request_id={request_id}, error={send_err}")


async def websocket_handler(request):
    env = request.query.get("env")
    ver = request.query.get("ver", "unknown")
    if not env:
        return web.json_response({"error": "缺少 env 参数"}, status=400)
    if env in clients and clients[env]["online"]:
        return web.json_response({"error": "目标客户端已在线"}, status=409)

    ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024, heartbeat=AGENT_WS_HEARTBEAT)
    await ws.prepare(request)

    logger.info(f"客户端连接成功，env={env} ver={ver} 账号={principal_of(request).username}")
    if env not in clients:
        # 如果是新客户端，初始化状态
        clients[env] = {"ws": ws, "ver": ver, "last_heartbeat": time.time(), "online": True}
        await utils.init_agent_status(env)
    else:
        # 如果是重连客户端，更新 WebSocket 和状态
        clients[env]["ws"] = ws
        clients[env]["ver"] = ver
        clients[env]["last_heartbeat"] = time.time()
        clients[env]["online"] = True
    clients[env]["ai_tools"] = request.query.get("ai_tools") == "1"
    # 安装任务必须确认本次生成的专用账号真正连接成功。
    clients[env]["agent_user_id"] = principal_of(request).user_id
    clients[env]["heartbeat_received"] = False
    # 新版 agent 带 data_tools=1:AI 能经它只读查询 MySQL / Redis / ES(ai_api 的 agent-execute 据此判断)
    clients[env]["data_tools"] = request.query.get("data_tools") == "1"
    # 新版 agent 带 notify=1:运维操作通知经这条连接发给 master,由 master 按集群选群机器人发送(只用于排查)
    clients[env]["notify"] = request.query.get("notify") == "1"
    asyncio.create_task(workload_relay.on_agent_connected(env))

    try:
        # 这是 agent 的接收循环:里面不能 await 浏览器或其它慢操作,否则心跳、回包、事件全部被堵住
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                # 首先尝试解析为JSON
                try:
                    data = json.loads(msg.data)
                    # 处理JSON格式的消息
                    if data.get("type") == "heartbeat":
                        # 只认当前连接的心跳:已经被新连接替换掉的旧连接,不能把 env 重新标成在线
                        if clients[env]["ws"] is ws:
                            clients[env]["last_heartbeat"] = time.time()
                            clients[env]["heartbeat_received"] = True
                            if not clients[env]["online"]:
                                clients[env]["online"] = True
                                logger.info(f"客户端 env={env} 心跳恢复，重新标记为在线")
                        try:
                            await asyncio.wait_for(ws.send_str(HEARTBEAT_ACK), 1)
                        except Exception as e:
                            logger.debug(f"回复心跳 ack 失败 env={env}: {e}")
                    elif data.get("type") == "admis":
                        # 使用 create_task 处理 admis 请求，避免阻塞消息循环
                        asyncio.create_task(handle_admis_request(ws, env, data))

                    elif data.get("type") == "response":
                        # 收到客户端的响应，存储到客户端的响应队列中
                        request_id = data["request_id"]
                        response = data["response"]
                        # 只收有人在等的回包:超时后才到的不再存,免得 response_queue 越积越多
                        response_event = clients[env].get("response_events", {}).get(request_id)
                        if response_event is not None:
                            clients[env].setdefault("response_queue", {})[request_id] = response
                            response_event.set()
                        if data.get("ai") is True or request_id in clients[env].get("ai_request_ids", set()):
                            logger.info(f"[AI响应]客户端 env={env}: request_id={request_id}")
                        else:
                            # 只截原始文本的前 500 个字符:str(response) 会先把整个大响应转成字符串
                            logger.info(f"[响应]客户端 env={env}: request_id={request_id}：{msg.data[:500]}")

                    elif data.get("type") == "pod_logs":
                        # Pod 日志:只入队不等待,按 connection_id 转给对应的浏览器
                        pod_log_relay.dispatch(env, data, msg.data)
                    elif data.get("type") in ("workload_snapshot", "workload_update"):
                        # Deployment/Pod 实时状态:只入队不等待,原样转给对应的浏览器
                        workload_relay.dispatch(env, data, msg.data)
                    elif data.get("type") == "pod_exec":
                        # Pod 终端的输出 / 状态:只入队不等待,转给对应的浏览器
                        pod_exec_relay.dispatch(env, data)
                    elif data.get("type") == "notify":
                        # agent 的运维操作通知:按这条连接的集群选群机器人,只放进发送队列(按机器人限速),不等待
                        content = data.get("content")
                        if isinstance(content, str):
                            notify(content[:20000], env=env)
                        else:
                            logger.warning(f"客户端 env={env} 发来的通知没有文本内容,已忽略")
                    elif data.get("type") == "k8s_event":
                        # 处理来自agent的K8S事件消息（单条）
                        # 使用 create_task 发射后不管，避免阻塞WebSocket消息循环
                        # 惰性格式化:INFO 级别下不会把整条事件转成字符串
                        logger.debug("💯[K8S事件]客户端 env={}: {}", env, data)
                        asyncio.create_task(process_k8s_event_async(data))
                    elif data.get("type") == "k8s_event_batch":
                        # 处理来自agent的K8S事件批量消息
                        # 使用 create_task 发射后不管，避免阻塞WebSocket消息循环
                        events = data.get("data", [])
                        logger.debug("💯[K8S事件批量]客户端 env={}: 收到 {} 个事件", env, len(events))
                        for event_data in events:
                            single_event = {"type": "k8s_event", "data": event_data}
                            asyncio.create_task(process_k8s_event_async(single_event))
                    else:
                        logger.info(f"收到客户端消息：{msg.data}")

                except json.JSONDecodeError:
                    # 兜底：非JSON的纯文本消息。正常日志已由agent以 type==pod_logs 的JSON
                    # 按 connection_id 精确转发（见上），此分支仅作旧版本/异常兜底，
                    # 按 env 广播给该环境下所有日志连接(同样只入队不等待)。
                    log_message = msg.data.strip()
                    if log_message:
                        pod_log_relay.dispatch_text(env, log_message)

            elif msg.type == WSMsgType.ERROR:
                logger.error(f"客户端连接出错，env={env}")
    except Exception as e:
        logger.error(f"客户端连接异常断开，env={env}，错误：{e}")
    finally:
        # 标记客户端为离线。只处理自己这条连接:agent 重连后,旧连接迟到的收尾不能把新连接标成离线
        if env in clients and clients[env]["ws"] is ws:
            clients[env]["online"] = False
            logger.info(f"客户端连接关闭，标记为离线，env={env}")
            workload_relay.on_agent_disconnected(env, ws)
            pod_exec_relay.on_agent_disconnected(env, ws)
            pod_log_relay.on_agent_disconnected(env, ws)
            fail_pending_requests(env)

    return ws


def compact_json_response(data, status=200):
    """转发 agent 回包用:紧凑分隔、中文不转成 \\uXXXX(Pod 列表这类几 MB 的响应能小一截)。
    Content-Type 带 charset=utf-8,浏览器和 nginx(只转发字节、gzip)都按 UTF-8 处理;
    遇到 UTF-8 编不出来的字符(孤立的代理项)退回默认的 \\u 转义写法。"""
    try:
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except UnicodeEncodeError:
        body = json.dumps(data, separators=(",", ":")).encode("ascii")
    return web.Response(body=body, status=status, content_type="application/json", charset="utf-8")


async def http_handler(request):
    path = request.path
    method = request.method
    query_params = dict(request.query)
    env = query_params.get("env", None)
    try:
        body = await request.json()
    except:
        body = False
    if not env:
        return web.json_response({"error": "缺少 K8S 集群名称参数"}, status=400)
    # 集群里的 VirtualService 只能经 /api/istio/* 读写:下发内容必须由 master 按组标准生成
    if path.startswith("/api/agent/istio/"):
        return web.json_response({"error": "请在 Istio 管理页面操作 VirtualService"}, status=403)

    if env not in clients or not clients[env]["online"]:
        return web.json_response({"error": "目标客户端不在线"}, status=404)

    logger.info(path)
    if path == "/api/update-image":
        principal = principal_of(request)
        username = principal.username.lower()
        direct = request.get("update_image_direct", principal.can_write(env))
        logger.info(f"🚧username={username}, permission={principal.permission(env)}: {body}")
        # 已有更新镜像权限直接放行；只读用户按数据库中的集群、时段与用户规则放行
        if direct:
            pass
        else:
            allowed, reason = await image_settings.check_update_allowed(env, username)
            if not allowed:
                return web.json_response({"error": reason}, status=403)

    elif path == "/api/agent/namespaces" and query_params.get("flush") != 'true':
        cached_namespaces = namespace_cache.get_namespaces_from_cache(env)
        if cached_namespaces is not None:
            return web.json_response({"success": True, "data": cached_namespaces})
    # 扩缩容接口要查询节点cpu使用率并传给agent
    elif path in ["/api/scale", "/api/pod/modify_pod"] and query_params.get("add_label") == 'true':
        res_type = query_params.get("type", "cpu")
        node_cpu_list = await utils.get_node_res_rank(query_params.get("env"), res_type)
        if path == "/api/scale":
            body[0]['node_cpu_list'] = node_cpu_list
        elif path == "/api/pod/modify_pod":
            body = node_cpu_list

    # 固定节点均衡模式，增加节点微调能力
    elif path == "/api/balance_node":
        source = body.get('source')
        target = body.get('target')
        num = body.get('num')
        type = body.get('type')
        logger.info(body)

        # 查询源节点所有deployment列表
        source_deployment_list = await utils.run_blocking(utils.get_node_deployments, source, env)
        target_deployment_list = await utils.run_blocking(utils.get_node_deployments, target, env)
        deployment_list = []
        for i in source_deployment_list:
            flag = True
            for j in target_deployment_list:
                if i.get('namespace') == j.get('namespace') and i.get('created_by_name') == j.get('created_by_name'):
                    flag = False
                    break
            if flag:
                deployment_list.append(i)
        logger.info(f'deployment_list去重前：{source_deployment_list}')
        logger.info(f'deployment_list去重后：{deployment_list}')
        top_deployments = await utils.get_deployment_from_control_data(deployment_list, num, type, env)
        body['top_deployments'] = top_deployments

    # 向目标客户端发送消息
    request_id = uuid.uuid4().hex  # 时间戳在并发时会撞,用 uuid
    message = {
        "type": "request",
        "request_id": request_id,
        "method": method,
        "path": path,
        "query": query_params,
        "body": body,
    }
    if path.startswith("/api/pod/"):
        # 对象存储上传地址(通用配置,没配置为空串)随每次请求带给 agent,新版 agent 转给 pod-mgr 用,
        # 改了配置所有集群马上生效;旧版 agent 不认识这个字段,继续用安装时写入的地址
        message["oss_url"] = general_settings.value("oss_url")
    response_queue = clients[env].setdefault("response_queue", {})
    response_events = clients[env].setdefault("response_events", {})
    # 先注册等待再发送:agent 的快速响应不能早于等待器创建(否则回包会被丢掉)
    response_event = asyncio.Event()
    response_events[request_id] = response_event

    try:
        await clients[env]["ws"].send_json(message)  # 使用 send_json 发送 JSON 数据
        # 对象存储地址可能带账号密码,日志里换成 ***
        logged = {**message, "oss_url": "***"} if message.get("oss_url") else message
        logger.info(f"[请求]客户端 env={env}: {logged}")
        # 使用 Event 等待响应，超时300秒（支持大文件下载）
        await asyncio.wait_for(response_event.wait(), timeout=300)

        if request_id in response_queue:
            response = response_queue.pop(request_id)

            # 处理二进制响应（如 gzip 文件下载）
            if response.get("binary"):
                binary_data = base64.b64decode(response["data"])
                return web.Response(
                    body=binary_data,
                    content_type=response.get("content_type", "application/octet-stream"),
                    headers={"Content-Disposition": response.get("content_disposition", "")}
                )

            # 只缓存成功拿到的命名空间列表:失败时 data 是错误信息(或没有),缓存下来会被当成成功返回一小时
            if (path == '/api/agent/namespaces' and isinstance(response, dict)
                    and response.get('success') is not False and isinstance(response.get('data'), list)):
                namespace_cache.update_namespace_cache(env, response['data'])
            # 根据 agent 返回的真实结果标记 success，避免把失败响应伪装成成功
            # agent 明确返回 success 字段时以其为准；否则含 error 字段即视为失败
            if isinstance(response, dict):
                success = response.get("success", "error" not in response)
                return compact_json_response({**response, "success": success})
            return compact_json_response({"success": True, "data": response})
    except asyncio.TimeoutError:
        logger.warning(f"等待客户端响应超时，env={env}, request_id={request_id}")
    except Exception as e:
        logger.error(f"等待客户端响应时发生错误，env={env}, 错误：{e}")
    finally:
        # 清理事件和超时后才到的回包
        response_events.pop(request_id, None)
        response_queue.pop(request_id, None)

    return web.json_response({"error": "客户端未响应"}, status=504)


async def call_agent_api(env, path, query=None, method="GET", body=None, timeout=30):
    """master 内部调用 agent 只读接口的辅助函数（精简版转发）。

    复用 http_handler 的 WS send + Event 等待机制，供 prom_services 等 handler
    在内部向 agent 取 K8S 数据时使用。成功返回 agent 响应 dict，失败抛异常。
    与 http_handler 不同：不处理二进制/namespace 特判，只返回解析后的 dict。
    """
    if env not in clients or not clients[env]["online"]:
        raise Exception(f"目标客户端 {env} 不在线")

    client = clients[env]
    request_id = uuid.uuid4().hex
    message = {
        "type": "request",
        "request_id": request_id,
        "method": method,
        "path": path,
        "query": query or {},
        "body": body if body is not None else False,
    }
    response_queue = client.setdefault("response_queue", {})
    response_events = client.setdefault("response_events", {})
    response_event = asyncio.Event()
    # 在 send 前注册，agent 的快速响应不能早于等待器创建。
    response_events[request_id] = response_event
    try:
        await client["ws"].send_json(message)
        await asyncio.wait_for(response_event.wait(), timeout=timeout)
        if request_id in response_queue:
            return response_queue.pop(request_id)
        raise Exception(f"未收到 {env} 对 {path} 的响应")
    except asyncio.TimeoutError:
        raise Exception(f"等待 {env} 对 {path} 的响应超时")
    finally:
        response_events.pop(request_id, None)
        response_queue.pop(request_id, None)


async def status_handler(request):
    principal = principal_of(request)
    agent_info = await utils.agent_info()
    agents_status = {
        env: {
            "online": data["online"],
            "last_heartbeat": datetime.fromtimestamp(data["last_heartbeat"]).strftime("%Y-%m-%d %H:%M:%S"),
            "ver": data["ver"],
        }
        for env, data in clients.items()
    }
    agents = utils.merge_dicts(agents_status, agent_info)
    agents = {env: data for env, data in agents.items() if principal.can_read(env)}
    return web.json_response({'success': True, 'data': agents})


async def prom_query_handler(request):
    env_value = request.query.get('env')
    namespace_value = request.query.get('ns')
    # 10 条 PromQL 并发查(共享连接、带超时);拼数据是纯 Python 计算,服务多时放线程里,不长时间占住主 loop
    metrics_data = await prom_real_time_data.get_metrics_data(env_value, namespace_value)
    final_data = await utils.run_blocking(prom_real_time_data.process_metrics_data, metrics_data)
    return web.json_response({'success': True, 'data': final_data})


async def prom_ns_handler(request):
    env_value = request.query.get('env')
    if not env_value:
        return web.json_response({'message': 'env query parameter is required'}, status=400)
    try:
        namespaces = await utils.run_blocking(utils.fetch_prom_namespaces, env_value)
        return web.json_response({'success': True, 'data': namespaces})
    except Exception as e:
        return web.json_response({'message': utils.redact_credentials(e)}, status=500)


async def prom_services_handler(request):
    env_value = request.query.get('env')
    namespace = request.query.get('namespace')
    if not env_value or not namespace:
        return web.json_response({'message': 'env and namespace query parameters are required'}, status=400)
    try:
        # 改为经 agent 直取 K8S（原查 Prometheus kube_service_info）。
        # agent /api/agent/services 返回对象数组，拍平成 service 名字数组，
        # 保持前端 response.data 仍是字符串数组，无需改动前端。
        resp = await call_agent_api(env_value, '/api/agent/services', query={'namespace': namespace})
        if isinstance(resp, dict) and resp.get('error'):
            return web.json_response({'message': resp['error']}, status=500)
        items = resp.get('data', []) if isinstance(resp, dict) else []
        services = sorted({item.get('name') for item in items if item.get('name')})
        return web.json_response({'success': True, 'data': services})
    except Exception as e:
        return web.json_response({'message': str(e)}, status=500)


async def prom_env_handler(request):
    principal = principal_of(request)
    username = principal.username
    permission = principal.role
    try:
        # 环境(集群)列表即已连接的 agent 列表，直接取自内存 clients，
        # 无需查 Prometheus，避免依赖监控系统且实时反映在线状态。只返回当前用户能看到的集群
        envs = [env for env, data in clients.items() if data.get("online") and principal.can_read(env)]
        envs.sort()
        return web.json_response({'success': True, 'data': envs, 'username': username, 'permission': permission})
    except Exception as e:
        return web.json_response({'message': str(e), 'username': username, 'permission': permission}, status=500)


async def prom_node_rank_handler(request):
    env_value = request.query.get('env')
    res_type = request.query.get('type', 'cpu')
    namespace = request.query.get('namespace')
    deployment = request.query.get('deployment')

    if not env_value:
        return web.json_response({'message': 'env query parameter is required'}, status=400)

    try:

        deployment_node_dict = await utils.get_deployment_node(deployment_node, env_value, namespace, deployment)
        node_rank_data = await utils.get_node_res_rank(env_value, res_type)

        # 为node_rank_data的每个元素添加cpod_num字段
        for node_data in node_rank_data:
            node_name = node_data.get("name")
            # 从deployment_node_dict中获取对应节点的cpod_num值，如果不存在则设为0
            cpod_num_str = deployment_node_dict.get(node_name, "0")
            # 将字符串转换为数字
            try:
                cpod_num = int(cpod_num_str)
            except (ValueError, TypeError):
                cpod_num = 0
            node_data["cpod_num"] = cpod_num

        return web.json_response({'success': True, 'data': node_rank_data})
    except Exception as e:
        return web.json_response({'message': utils.redact_credentials(e)}, status=500)


async def prom_overview_handler(request):
    try:
        env = request.query.get('env')
        # 不选集群时统计当前用户能看到的全部集群
        key_filter = None if env else prom_overview.scope_key_filter(principal_of(request))
        data = await prom_overview.get_overview_counts_async(env, key_filter=key_filter)
        return web.json_response({'success': True, 'data': data})
    except Exception as e:
        return web.json_response({'message': utils.redact_credentials(e)}, status=500)


async def agent_names(request):
    try:
        k8s_names = principal_of(request).filter_envs(await utils.get_k8s_names())
        return web.json_response({'success': True, 'data': k8s_names})
    except Exception as e:
        return web.json_response({'message': str(e)}, status=500)


async def heartbeat_check():
    """定期检查客户端的心跳状态"""
    while True:
        for env, data in clients.items():
            if data["online"] and time.time() - data["last_heartbeat"] > AGENT_HEARTBEAT_TIMEOUT:
                # 标记超时客户端为离线
                data["online"] = False
                logger.warning(f"客户端 env={env} 超时，标记为离线(超过 {AGENT_HEARTBEAT_TIMEOUT} 秒没有心跳)")
        await asyncio.sleep(3)


async def cron_peak_data(request):
    param_combinations = await utils.agent_collect_info()

    # 使用 streaming response 给客户端逐个返回响应
    async def stream_responses():
        for env, peak_hours in param_combinations:
            query_params = MultiDict([("env", env), ("peak_hours", peak_hours)])
            fake_request = request.clone()
            fake_request._rel_url = fake_request._rel_url.update_query(query_params)
            response = await init_peak_data(fake_request)
            # 解析 JSON 响应并确保中文字符不被转义
            response_json = json.loads(response.body.decode('utf-8'))
            json_str = json.dumps(response_json, ensure_ascii=False)
            # 将 JSON 字符串转换为字节对象再返回
            yield (json_str + '\n').encode('utf-8')

    # 返回流式响应
    return web.Response(
        content_type='application/json',  # 设置正确的 content-type
        charset='utf-8',  # 单独设置字符集
        body=stream_responses(),  # 使用 stream_responses 来逐个返回数据
    )


async def init_peak_data(request):
    """初始化/更新原始资源表k8s_resources，初始化/更新资源管控表k8s_res_control

    同一个集群同时只跑一轮：两轮一起跑会把同一天的数据写两遍，管控表初始化时同一个服务出现两次，写入失败
    """
    env_value = request.query.get("env")
    lock = utils.peak_collect_lock(env_value)
    if lock.locked():
        return web.json_response({"message": f"{env_value}: 正在采集高峰期数据，请等这一轮结束再试"}, status=409)
    async with lock:
        return await collect_peak_data(request)


async def collect_peak_data(request):
    try:
        env_key = utils.tag_key()  # 集群标签 key(通用配置)，每轮采集取一次
        env_value = request.query.get("env")
        days = int(request.query.get("days", 2))  # 不传则采集昨天+今天
        peak_hours = request.query.get("peak_hours", "10:00:00-11:30:00")
        logger.info(f"🐛开始获取{env_value}，{days}天，每日【{peak_hours}】高峰期数据")
        duration_str, start_time_part, end_time_part = utils.calculate_peak_duration_and_end_time(peak_hours)

        for i in range(0, days):
            # 计算结束时间字符串
            current_date = datetime.now().date()
            start_time_full = datetime.combine(current_date, start_time_part) - timedelta(days=i)
            end_time_full = datetime.combine(current_date, end_time_part) - timedelta(days=i)
            if datetime.now() < end_time_full:
                logger.info(f"今天的高峰期还未结束，跳过{current_date}的数据采集")
                continue
            await utils.check_and_delete_day_data(end_time_full, env_value)
            logger.info(f"🚀获取{end_time_full}的数据======")
            k8s_metrics_list = await utils.run_blocking(
                utils.merged_dict, env_key, env_value, duration_str, end_time_full
            )
            await utils.metrics_to_pg(k8s_metrics_list)
        logger.info(f"🚀{env_value}: 高峰期数据采集流程结束,开始取最近10天cpu使用最高的一天pod数据, 写入管控表")

        # 采集完成后，取最近10天cpu数据最高的一天pod，数据写入管控表
        resources = await utils.get_list_from_resources(env_value)
        if await utils.is_init_or_update(env_value):
            # 初始化
            logger.info(f"🌊{env_value}: 初始化管控表======")
            flag = await utils.init_control_data(resources)
            logger.info(f"✨{env_value}: 更新完成")
        else:
            # 更新
            logger.info(f"🌊{env_value}: 更新管控表======")
            flag = await utils.update_control_data(resources)
            logger.info(f"✨{env_value}: 更新完成")

        if not flag:
            return web.json_response(
                {"message": f"{env_value}: 写入管控表执行失败，详情见kubedoor-master日志"},
                status=500,
            )
        # 只补采当前管控配置，不把实时 args 写入上面的历史 days 资源数据。
        jvm_result = await jvm_config.collect_current_configs(
            env_value, call_agent_api, utils.invalidate_admis_cache
        )
        result = {"success": True, "message": f"{env_value}: 执行完成", "jvm": jvm_result}
        if jvm_result.get('warning'):
            result['warnings'] = [jvm_result['warning']]
        return web.json_response(result)
    except Exception as e:
        logger.error(f"Error in table: {e}")
        return web.json_response({"message": str(e)}, status=500)


async def start_background_tasks(app):
    """启动后台任务"""
    app["heartbeat_task"] = asyncio.create_task(heartbeat_check())
    app["retention_task"] = asyncio.create_task(data_retention.retention_loop())  # 每天清理过期数据
    app["image_update_task"] = asyncio.create_task(image_updates.check_loop())  # 每 4 小时检查镜像更新
    # 给已有大表在线补索引(CREATE INDEX CONCURRENTLY,单独连接、不阻塞读写和启动;db.sql 里做不了,见模块说明)
    app["online_index_task"] = asyncio.create_task(online_index.ensure_indexes())


async def cleanup_background_tasks(app):
    """清理后台任务。逐个取消并等待,某个任务抛出 CancelledError 不影响后面的清理"""
    for name in ("heartbeat_task", "retention_task", "image_update_task", "load_balance_task", "online_index_task"):
        task = app.get(name)
        if task is None:
            continue
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    await prom_http.close()  # 时序库查询的共享连接


# ==================== 负载均衡接口 ====================

async def lb_get_config_handler(request):
    """获取负载均衡配置"""
    lb_service = get_lb_service()
    return web.json_response({"success": True, "data": lb_service.get_config()})


async def lb_update_config_handler(request):
    """更新负载均衡配置"""
    try:
        body = await request.json()
        lb_service = get_lb_service()
        config = lb_service.update_config(body)
        return web.json_response({"success": True, "data": config})
    except Exception as e:
        logger.error(f"❌ 更新负载均衡配置失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def lb_get_status_handler(request):
    """获取负载均衡状态。带 env 时 data 里多一个 run:这个集群正在进行的迁移
    {user, started_at, batch_running}(只有一批在执行、没有会话时 user / started_at 为 null),没有为 null"""
    lb_service = get_lb_service()
    data = lb_service.get_status()
    env = request.query.get("env")
    if env:
        # 这个接口只要求全局只读:对这个集群没有读权限的,不告诉他谁在迁移
        data["run"] = lb_runs.current(env) if principal_of(request).can_read(env) else None
    return web.json_response({"success": True, "data": data})


async def lb_get_plan_handler(request):
    """获取待确认的迁移清单"""
    lb_service = get_lb_service()
    plan = lb_service.get_pending_plan()
    return web.json_response({"success": True, "data": plan})


async def lb_get_logs_handler(request):
    """获取操作日志"""
    limit = int(request.query.get("limit", 50))
    lb_service = get_lb_service()
    logs = lb_service.get_logs(limit)
    return web.json_response({"success": True, "data": logs})


async def lb_analyze_handler(request):
    """触发负载分析，转发到Agent"""
    env = request.query.get("env")
    if not env:
        return web.json_response({"error": "缺少 env 参数"}, status=400)
    if env not in clients or not clients[env]["online"]:
        return web.json_response({"error": "目标客户端不在线"}, status=404)

    lb_service = get_lb_service()
    lb_service.log_analyze_start()

    try:
        # 转发请求到Agent
        request_id = str(time.time())
        message = {
            "type": "request",
            "request_id": request_id,
            "method": "POST",
            "path": "/api/load-balance/analyze",
            "query": {},
            "body": {"config": lb_service.get_config()},
        }
        await clients[env]["ws"].send_json(message)

        # 等待响应
        if "response_queue" not in clients[env]:
            clients[env]["response_queue"] = {}
        if "response_events" not in clients[env]:
            clients[env]["response_events"] = {}

        response_event = asyncio.Event()
        clients[env]["response_events"][request_id] = response_event

        try:
            await asyncio.wait_for(response_event.wait(), timeout=120)
            if request_id in clients[env]["response_queue"]:
                response = clients[env]["response_queue"].pop(request_id)
                if response.get("success"):
                    plan = response.get("data", {})
                    lb_service.log_analyze_done(plan)
                    if plan.get("migrations"):
                        lb_service.set_pending_plan(plan)
                    return web.json_response({"success": True, "data": plan})
                else:
                    return web.json_response(response, status=500)
        except asyncio.TimeoutError:
            return web.json_response({"error": "Agent响应超时"}, status=504)
        finally:
            clients[env]["response_events"].pop(request_id, None)

    except Exception as e:
        logger.error(f"❌ 负载分析失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)

    return web.json_response({"error": "未知错误"}, status=500)


async def lb_execute_handler(request):
    """执行一批迁移，转发到Agent。

    同一集群同一时间只允许一个迁移在执行(load_balance/runs.py):body 可带 run_id(前端一次「执行」的标识,各批相同,
    不带是旧用法,不建立会话);这个集群上别的迁移还在执行、或者有一批正在执行时回 409 {"success": false, "error": 原因}"""
    env = request.query.get("env")
    if not env:
        return web.json_response({"error": "缺少 env 参数"}, status=400)
    if env not in clients or not clients[env]["online"]:
        return web.json_response({"error": "目标客户端不在线"}, status=404)

    try:
        body = await request.json()
        migrations = body.get("migrations", [])
    except Exception as e:
        logger.error(f"❌ 执行迁移失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)
    if not migrations:
        return web.json_response({"error": "迁移列表为空"}, status=400)

    run_id = body.get("run_id")
    username = principal_of(request).username
    # 检查和占用在 begin_batch 里一次完成(同步,中间没有 await):两个请求同时到达也只有一个能占用
    busy = lb_runs.begin_batch(env, run_id, username)
    if busy:
        logger.warning(f"节点均衡:{username} 在集群 {env} 执行迁移被拒绝: {busy.message}")
        return web.json_response({"success": False, "error": busy.message}, status=409)

    try:
        lb_service = get_lb_service()
        lb_service.log_execute_start(len(migrations))

        # 获取排除节点配置
        exclude_nodes = lb_service.config.get("exclude_nodes", [])

        # 转发请求到Agent
        request_id = uuid.uuid4().hex  # 时间戳在并发时会撞,用 uuid
        message = {
            "type": "request",
            "request_id": request_id,
            "method": "POST",
            "path": "/api/load-balance/execute",
            "query": {},
            "body": {"migrations": migrations, "exclude_nodes": exclude_nodes},
        }
        response_queue = clients[env].setdefault("response_queue", {})
        response_events = clients[env].setdefault("response_events", {})
        # 先注册等待再发送:agent 的快速响应不能早于等待器创建;agent 断开时 fail_pending_requests 也要能找到它
        response_event = asyncio.Event()
        response_events[request_id] = response_event

        try:
            await clients[env]["ws"].send_json(message)
            await asyncio.wait_for(response_event.wait(), timeout=300)  # 执行可能需要更长时间
            if request_id in response_queue:
                response = response_queue.pop(request_id)
                if response.get("success"):
                    result = response.get("data", {})
                    lb_service.log_execute_done(result)
                    lb_service.clear_pending_plan()
                    return web.json_response({"success": True, "data": result})
                else:
                    # agent 那边还有一批没执行完时(它进程内的互斥;例如 master 重启丢了执行记录、上一批在 master
                    # 这边已经超时),agent 回 409、没有碰任何节点:原样回 409,页面按「这一批没有执行」处理
                    status = 409 if response.get("status") == 409 else 500
                    return web.json_response(response, status=status)
        except asyncio.TimeoutError:
            return web.json_response({"error": "Agent响应超时"}, status=504)
        finally:
            response_events.pop(request_id, None)
            response_queue.pop(request_id, None)

    except Exception as e:
        logger.error(f"❌ 执行迁移失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)
    finally:
        # 成功、失败、超时、agent 断开都要清除「批次进行中」,否则这个集群再也不能执行;
        # 会话保留(刷新最后活动时间),前端接着等 Pod Ready、执行下一批
        lb_runs.end_batch(env, run_id)

    return web.json_response({"error": "未知错误"}, status=500)


async def lb_isolated_handler(request):
    """获取隔离Pod列表，转发到Agent"""
    env = request.query.get("env")
    if not env:
        return web.json_response({"error": "缺少 env 参数"}, status=400)
    if env not in clients or not clients[env]["online"]:
        return web.json_response({"error": "目标客户端不在线"}, status=404)

    try:
        # 转发请求到Agent
        request_id = str(time.time())
        message = {
            "type": "request",
            "request_id": request_id,
            "method": "GET",
            "path": "/api/load-balance/isolated",
            "query": dict(request.query),
            "body": {},
        }
        await clients[env]["ws"].send_json(message)

        # 等待响应
        if "response_queue" not in clients[env]:
            clients[env]["response_queue"] = {}
        if "response_events" not in clients[env]:
            clients[env]["response_events"] = {}

        response_event = asyncio.Event()
        clients[env]["response_events"][request_id] = response_event

        try:
            await asyncio.wait_for(response_event.wait(), timeout=60)
            if request_id in clients[env]["response_queue"]:
                response = clients[env]["response_queue"].pop(request_id)
                return web.json_response(response)
        except asyncio.TimeoutError:
            return web.json_response({"error": "Agent响应超时"}, status=504)
        finally:
            clients[env]["response_events"].pop(request_id, None)

    except Exception as e:
        logger.error(f"❌ 获取隔离Pod列表失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)

    return web.json_response({"error": "未知错误"}, status=500)


async def lb_cleanup_handler(request):
    """清理隔离Pod，转发到Agent"""
    env = request.query.get("env")
    if not env:
        return web.json_response({"error": "缺少 env 参数"}, status=400)
    if env not in clients or not clients[env]["online"]:
        return web.json_response({"error": "目标客户端不在线"}, status=404)

    try:
        body = await request.json()
        pods = body.get("pods", [])
        if not pods:
            return web.json_response({"error": "Pod列表为空"}, status=400)

        # 转发请求到Agent
        request_id = str(time.time())
        message = {
            "type": "request",
            "request_id": request_id,
            "method": "POST",
            "path": "/api/load-balance/cleanup",
            "query": {},
            "body": {"pods": pods},
        }
        await clients[env]["ws"].send_json(message)

        # 等待响应
        if "response_queue" not in clients[env]:
            clients[env]["response_queue"] = {}
        if "response_events" not in clients[env]:
            clients[env]["response_events"] = {}

        response_event = asyncio.Event()
        clients[env]["response_events"][request_id] = response_event

        try:
            await asyncio.wait_for(response_event.wait(), timeout=120)
            if request_id in clients[env]["response_queue"]:
                response = clients[env]["response_queue"].pop(request_id)
                if response.get("success"):
                    lb_service = get_lb_service()
                    lb_service.log_cleanup(response.get("data", {}))
                return web.json_response(response)
        except asyncio.TimeoutError:
            return web.json_response({"error": "Agent响应超时"}, status=504)
        finally:
            clients[env]["response_events"].pop(request_id, None)

    except Exception as e:
        logger.error(f"❌ 清理隔离Pod失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)

    return web.json_response({"error": "未知错误"}, status=500)


async def lb_nodes_cpu_handler(request):
    """获取节点CPU使用率，转发到Agent"""
    env = request.query.get("env")
    if not env:
        return web.json_response({"error": "缺少 env 参数"}, status=400)
    if env not in clients or not clients[env]["online"]:
        return web.json_response({"error": "目标客户端不在线"}, status=404)

    try:
        # 转发请求到Agent
        request_id = str(time.time())
        message = {
            "type": "request",
            "request_id": request_id,
            "method": "GET",
            "path": "/api/load-balance/nodes-cpu",
            "query": {},
            "body": {},
        }
        await clients[env]["ws"].send_json(message)

        # 等待响应
        if "response_queue" not in clients[env]:
            clients[env]["response_queue"] = {}
        if "response_events" not in clients[env]:
            clients[env]["response_events"] = {}

        response_event = asyncio.Event()
        clients[env]["response_events"][request_id] = response_event

        try:
            await asyncio.wait_for(response_event.wait(), timeout=60)
            if request_id in clients[env]["response_queue"]:
                response = clients[env]["response_queue"].pop(request_id)
                return web.json_response(response)
        except asyncio.TimeoutError:
            return web.json_response({"error": "Agent响应超时"}, status=504)
        finally:
            clients[env]["response_events"].pop(request_id, None)

    except Exception as e:
        logger.error(f"❌ 获取节点CPU失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)

    return web.json_response({"error": "未知错误"}, status=500)


async def lb_check_pods_handler(request):
    """检查Pod Ready状态，转发到Agent"""
    env = request.query.get("env")
    if not env:
        return web.json_response({"error": "缺少 env 参数"}, status=400)
    if env not in clients or not clients[env]["online"]:
        return web.json_response({"error": "目标客户端不在线"}, status=404)

    try:
        body = await request.json()
        pods = body.get("pods", [])
        # 带了这次执行的 run_id:批次之间等 Pod Ready 也算这次执行还在进行,刷新它的最后活动时间
        lb_runs.touch(env, body.get("run_id"), principal_of(request).username)

        # 转发请求到Agent
        request_id = str(time.time())
        message = {
            "type": "request",
            "request_id": request_id,
            "method": "POST",
            "path": "/api/load-balance/check-pods",
            "query": {},
            "body": {"pods": pods},
        }
        await clients[env]["ws"].send_json(message)

        # 等待响应
        if "response_queue" not in clients[env]:
            clients[env]["response_queue"] = {}
        if "response_events" not in clients[env]:
            clients[env]["response_events"] = {}

        response_event = asyncio.Event()
        clients[env]["response_events"][request_id] = response_event

        try:
            await asyncio.wait_for(response_event.wait(), timeout=30)
            if request_id in clients[env]["response_queue"]:
                response = clients[env]["response_queue"].pop(request_id)
                return web.json_response(response)
        except asyncio.TimeoutError:
            return web.json_response({"error": "Agent响应超时"}, status=504)
        finally:
            clients[env]["response_events"].pop(request_id, None)

    except Exception as e:
        logger.error(f"❌ 检查Pod状态失败: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)

    return web.json_response({"error": "未知错误"}, status=500)


async def lb_end_handler(request):
    """结束一次执行(前端执行完成 / 停止 / 离开页面时调用,body {"run_id": "..."}):释放这个集群的执行会话,
    别人马上可以开始。run_id 对不上(已过期、已被别人接替、不是自己的)也返回成功;agent 不在线也能调。
    一批还在 agent 上执行时只释放会话,那一批结束前别人仍然不能开始。"""
    env = request.query.get("env")
    if not env:
        return web.json_response({"error": "缺少 env 参数"}, status=400)
    try:
        body = await request.json()
    except Exception:
        body = None
    run_id = body.get("run_id") if isinstance(body, dict) else None
    lb_runs.end_run(env, run_id, principal_of(request).username)
    return web.json_response({"success": True})


app = web.Application(client_max_size=2 * 1024 * 1024)
# 认证鉴权中间件 + /api/auth/*、/api/admin/* 接口,必须在下面的 /api/{tail} 兜底转发之前注册
auth.setup(app, clients)
# 通用配置(系统管理 → 通用配置 /api/admin/general-settings;kubedoor-alarm / kubedoor-ai 取配置 /api/internal/settings)
general_settings.register_routes(app)
image_settings.register_routes(app)
app.router.add_get('/api/internal/setup-health', installation_health.check)
app.router.add_get("/ws", websocket_handler)
pod_log_relay.register_routes(app)  # Pod 实时日志(/ws/pod-logs)
workload_relay.register_routes(app)  # Deployment/Pod 实时状态推送(/ws/workload-status)
pod_exec_relay.register_routes(app)  # Pod 终端(/ws/pod-exec)
db_api.register_routes(app)  # 参数化数据库 REST 接口(/api/db/*)
silence_api.register_routes(app)  # 告警屏蔽规则(/api/db/silence/*)
app.router.add_get("/api/prom_ns", prom_ns_handler)
app.router.add_get("/api/prom_env", prom_env_handler)
app.router.add_get("/api/prom_services", prom_services_handler)
app.router.add_get("/api/prom_query", prom_query_handler)
app.router.add_get("/api/prom_node_rank", prom_node_rank_handler)
app.router.add_get("/api/prom_overview", prom_overview_handler)
app.router.add_get("/api/stats/top10_events", top_queries.top10_events_handler)
app.router.add_get("/api/stats/top10_pod_alerts", top_queries.top10_pod_alerts_handler)
app.router.add_get("/api/stats/alert_daily", top_queries.alert_daily_stats_handler)
app.router.add_post("/api/image/tags", image_tags_fetcher.get_image_tags_handler)  # 8

# 查询K8S事件相关接口
app.router.add_post("/api/events/query", query_k8s_events_handler)  # 查询K8S事件
app.router.add_get("/api/events/menu", get_k8s_events_menu_options)  # 获取K8S事件查询菜单选项

# 各接口需要的权限统一登记在 auth/policy.py
app.router.add_get("/api/agent_status", status_handler)  # 获取agent状态
app.router.add_get("/api/agent_names", agent_names)  # istio管理获取K8S列表
app.router.add_get("/api/init_peak_data", init_peak_data)
app.router.add_get("/api/cron_peak_data", cron_peak_data)


# ==================== Istio VirtualService 管理(/api/istio/*,设计见 istio_route/README.md) ====================
istio_handlers.register_routes(app, call_agent_api)

# ==================== 获取代码(Deployment 页;配置在 /api/admin/code-info,见 func_manager/code_info.py) ====================
code_info.register_routes(app, call_agent_api)

# ==================== 获取运行配置(Deployment / Pod 页;配置在 /api/admin/runtime-config,见 func_manager/runtime_config.py) ====================
runtime_config.register_routes(app)

# ==================== 链路追踪(AI 助手查链路;配置在 /api/admin/tracing,AI 走 /api/ai/internal/tracing/*,见 tracing/) ====================
tracing_api.register_routes(app)
# ==================== 历史日志(AI 助手查 ClickHouse / ES 日志;配置在 /api/admin/log-sources,AI 走 /api/ai/internal/logs/*,见 logsearch/) ====================
logsearch_api.register_routes(app, clients)
# ==================== 集群网络架构说明(AI 助手排障;配置在 /api/admin/cluster-architecture,AI 走 /api/ai/internal/cluster-architecture) ====================
cluster_architecture_api.register_routes(app, clients)
# 网页安装 / 修复 Agent(/api/admin/agent-installations/*,修复弹框的检查 /api/admin/agent-health)
agent_install_api.register_routes(app, clients, call_agent_api)
vmagent_jobs.register_routes(app, clients, call_agent_api)  # 采集任务配置（vmagent 额外抓取任务）
# 镜像更新检查(系统管理员；顶部通知图标 + 组件列表 + 手动检查 / 批量更新)
image_updates.register_routes(app, clients, call_agent_api)

# ==================== 消息通知(系统管理 → 消息通知 /api/admin/notification;kubedoor-alarm 取通道 /api/internal/notification) ====================
notify_api.register_routes(app)

# ==================== K8S 事件告警规则(系统管理 → 事件告警规则 /api/admin/event-alert-rules,保存后马上生效) ====================
event_rules_api.register_routes(app)


# ==================== 负载均衡路由注册 ====================
app.router.add_get("/api/load-balance/config", lb_get_config_handler)
app.router.add_put("/api/load-balance/config", lb_update_config_handler)
app.router.add_get("/api/load-balance/status", lb_get_status_handler)
app.router.add_get("/api/load-balance/plan", lb_get_plan_handler)
app.router.add_get("/api/load-balance/logs", lb_get_logs_handler)
app.router.add_post("/api/load-balance/analyze", lb_analyze_handler)
app.router.add_post("/api/load-balance/execute", lb_execute_handler)
app.router.add_get("/api/load-balance/isolated", lb_isolated_handler)
app.router.add_post("/api/load-balance/cleanup", lb_cleanup_handler)
app.router.add_get("/api/load-balance/nodes-cpu", lb_nodes_cpu_handler)
app.router.add_post("/api/load-balance/check-pods", lb_check_pods_handler)
app.router.add_post("/api/load-balance/end", lb_end_handler)  # 结束一次执行,释放这个集群的执行会话


# ==================== 其它接口转发到各个agent ====================
ai_api.register_routes(app, clients, utils)
app.router.add_route('*', "/api/{tail:.*}", http_handler)

# 数据库初始化必须最先执行(建池 + 建表);接着加载通用配置(其他模块都从它取值)和事件告警规则
# (启动时先导入旧环境变量 / 旧规则文件),再建内置账号、启动依赖 DB 的后台任务
app.on_startup.append(init_db_and_schema)
app.on_startup.append(general_settings.on_startup)  # 导入旧配置 + 加载快照,启动每 10 秒的后台刷新
app.on_startup.append(event_rules_api.on_startup)  # 导入旧规则文件 + 加载规则快照,启动每 10 秒的后台刷新
app.on_startup.append(auth.on_startup)
app.on_startup.append(notify_api.on_startup)  # 加载消息通知配置,启动每 10 秒的后台刷新
app.on_startup.append(image_settings.on_startup)
app.on_startup.append(agent_install_api.on_startup)
app.on_startup.append(start_background_tasks)
app.on_cleanup.append(cleanup_background_tasks)
app.on_cleanup.append(notify_api.on_cleanup)
app.on_cleanup.append(agent_install_api.on_cleanup)
app.on_cleanup.append(event_rules_api.on_cleanup)
app.on_cleanup.append(general_settings.on_cleanup)
app.on_cleanup.append(close_db)

if __name__ == '__main__':
    logger.info("🌻kubedoor-master is starting on port 80🚀...")
    web.run_app(app, host='0.0.0.0', port=80)
