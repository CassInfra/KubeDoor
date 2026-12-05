"""Authenticated, cluster-bound bridges used by the AI service.

The browser never reaches these endpoints: nginx rejects /api/ai/internal/.
Tool execution travels over the existing authenticated agent WebSocket, rather
than exposing an additional privileged HTTP listener in each managed cluster.

The auth middleware verifies the internal token and loads the acting user named
by X-User-Name from the database. Cluster permissions are always evaluated here
from that user record; the X-User-Permission header sent by the AI service is
ignored.
"""

import asyncio
import json
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit, urlunsplit

import aiohttp
from aiohttp import web

import db

from auth import audit, mcp_permissions, permissions
from auth.context import client_ip
from func_manager.deployment_control import deployment_control as control_status, valid_target
from general_settings.probe import basic_auth_header
import cluster_architecture as cluster_arch_config

# AI 只读查询 MySQL / Redis / ES(kubedoor-tools 的 data.py);参数里有服务端填入的明文密码,请求体不能写进日志
DATA_OPERATIONS = ("mysql", "redis", "elasticsearch")
DATA_OP = "data.query"
GENERIC_OPERATIONS = ("api", "kubectl", "istioctl", "diagnostic", "pod_exec", *DATA_OPERATIONS)
DATA_TOOLS_UNSUPPORTED = "此 Agent 版本不支持数据库 / Redis / ES 查询，请升级 Agent"
# AI 服务经 /api/ai/internal/audit 写的操作审计:开启 / 关闭网页 AI 会话分享,发布 / 取消公网分享、修改 Cloudflare 配置,
# 以及网络架构说明的「AI 生成明细」(读取集群资源交给模型,target 是集群)
AI_AUDIT_ACTIONS = (
    "ai.share", "ai.unshare",
    "ai.public_share.publish", "ai.public_share.unpublish", "ai.public_share_config.update",
    "cluster_architecture.generate",
)


def authorize(request):
    """Return the acting user resolved by the auth middleware (internal token + X-User-Name)."""
    principal = request.get("principal")
    if principal is None or principal.via != "internal" or not principal.is_human:
        raise web.HTTPForbidden(text="缺少可信用户身份")
    return principal


def require_cluster(principal, env):
    if not principal.can_read(env):
        raise web.HTTPForbidden(text=f"没有集群 {env} 的访问权限")


def declared_ops(body):
    """AI 网关判定的操作类型(body.ops);没有这个键返回 None(升级前建的动作),格式不对 400。"""
    if "ops" not in body:
        return None
    ops = body["ops"]
    if not isinstance(ops, list) or not all(isinstance(op, str) and op for op in ops) or len(ops) > 50:
        raise web.HTTPBadRequest(text="ops 必须是操作类型数组")
    return list(dict.fromkeys(ops))


def check_approved_ops(principal, env, ops):
    """批准执行(approved=true)时按当前身份复核:声明的每个操作都要允许。审批期间被降权也会在这里拦下。"""
    if not ops:
        raise web.HTTPForbidden(text="缺少操作类型,不能执行集群修改")
    denied = [op for op in ops if not principal.can(op, env)]
    if denied:
        names = "、".join(permissions.op_name(op) for op in denied)
        perm = principal.permission(env)
        raise web.HTTPForbidden(text=f"当前账号在集群 {env} 是「{permissions.LEVEL_LABELS.get(perm, perm)}」权限,"
                                     f"不能执行「{names}」")


def _timestamp(value):
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("时间必须携带时区")
        return parsed.timestamp()


def _step_seconds(value):
    if isinstance(value, (int, float)):
        return float(value)
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", str(value))
    if not match:
        raise ValueError("step 必须为秒数或 15s、5m 等时长")
    return float(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def metrics_parameters(body, label_key, max_days=30):
    env, query = body.get("env"), body.get("query")
    if not isinstance(env, str) or not env or not isinstance(query, str) or not query.strip():
        raise ValueError("env 和 query 不能为空")
    if len(query) > 16384 or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", label_key):
        raise ValueError("查询过长或集群标签配置无效")
    # VM applies this filter to every series selector, including selectors
    # nested inside aggregations. Caller-supplied extra_label is never accepted.
    params = {"query": query, "extra_label": f"{label_key}={env}"}
    ranged = body.get("start") is not None or body.get("end") is not None
    if ranged:
        end = _timestamp(body.get("end", time.time()))
        start = _timestamp(body.get("start", end - 3600))
        if not 0 < end - start <= max_days * 86400:
            raise ValueError(f"时间区间必须大于 0 且不超过 {max_days} 天")
        step = _step_seconds(body.get("step", max(15, (end - start) / 11000)))
        if step <= 0 or (end - start) / step > 11000:
            raise ValueError("单个时间序列超过 11000 点，请增大 step")
        params.update(start=start, end=end, step=step)
    elif body.get("time") is not None:
        params["time"] = _timestamp(body["time"])
    return "query_range" if ranged else "query", params


async def agent_rpc(clients, env, payload, timeout=130):
    connection = clients.get(env)
    if not connection or not connection.get("online"):
        raise web.HTTPServiceUnavailable(text="Agent 不在线，请使用已配置的 kubeconfig")
    request_id = uuid.uuid4().hex
    events = connection.setdefault("response_events", {})
    queue = connection.setdefault("response_queue", {})
    ai_ids = connection.setdefault("ai_request_ids", set())
    event = asyncio.Event()
    events[request_id] = event
    ai_ids.add(request_id)
    try:
        async with asyncio.timeout(timeout):
            await connection["ws"].send_json({"type": "ai_tool", "request_id": request_id, **payload})
            await event.wait()
        return queue.pop(request_id)
    except asyncio.TimeoutError:
        # Do not resend: a timed-out Kubernetes write may have completed.
        raise web.HTTPGatewayTimeout(text="Agent 执行超时，操作结果可能未知，请先查询实际状态")
    finally:
        events.pop(request_id, None)
        queue.pop(request_id, None)
        ai_ids.discard(request_id)


def register_routes(app, clients, utils):
    async def bootstrap(request):
        principal = authorize(request)
        # 集群别名在 Web 的 Agent 管理页维护,AI 助手按别名识别用户说的是哪个集群;库里还没有的集群给空列表
        aliases = await utils.get_k8s_aliases()
        envs = sorted(set(aliases) | set(clients))
        # 每轮只给模型一个短摘要；全文由 cluster_architecture 工具按需取。读失败不影响集群列表
        try:
            arch_cfg = await cluster_arch_config.load_config()
        except Exception:
            arch_cfg = cluster_arch_config.merged({})
        return web.json_response({
            "enabled": True,
            "username": principal.username, "permission": principal.role, "role": principal.role,
            "default_permission": principal.default_permission,
            "cluster_permissions": dict(principal.clusters),
            # "none" clusters are invisible to this user everywhere, including the AI assistant.
            "clusters": [{"env": env, "online": bool(clients.get(env, {}).get("online")),
                          "ai_tools": bool(clients.get(env, {}).get("ai_tools")),
                          # 新版 agent 能执行 MySQL / Redis / ES 只读查询(kubedoor-ai 据此选 agent 还是自己发起)
                          "data_tools": bool(clients.get(env, {}).get("data_tools")),
                          "ver": clients.get(env, {}).get("ver", ""),
                          "permission": principal.permission(env),
                          "aliases": aliases.get(env, []),
                          "architecture_summary": cluster_arch_config.summary_for(arch_cfg, env),
                          # 正文开关关着时 AI 只有摘要：上下文里不再提示用 cluster_architecture 看全文
                          "architecture_full_text": cluster_arch_config.full_text_enabled(arch_cfg, env)}
                         for env in envs if principal.can_read(env)],
            # 时序库类型和集群标签 key 取通用配置的当前值
            "prom_type": utils.prom_type(), "prom_label_key": utils.tag_key(),
        })

    async def identity(request):
        # The trusted internal-auth middleware has already resolved X-User-Name
        # to a live, enabled human principal. Never accept role/cluster claims
        # from the AI service itself.
        principal = authorize(request)
        return web.json_response({
            "username": principal.username,
            "permission": principal.role,
            "clusters": dict(principal.clusters),
            "default_permission": principal.default_permission,
        })

    async def user_names(request):
        """AI 导出复盘包时把用户名换成姓名；普通用户只能查自己，管理员可以查全部。"""
        principal = authorize(request)
        raw = request.query.get("usernames", "")
        usernames = [item.strip() for item in raw.split(",") if item.strip()]
        if len(usernames) > 100:
            raise web.HTTPBadRequest(text="一次最多查询 100 个用户名")
        if not principal.is_admin:
            usernames = [name for name in usernames if name.lower() == principal.username.lower()]
        if not usernames:
            return web.json_response({"success": True, "data": {}})
        rows = await db.pg_fetch(
            "SELECT username, display_name FROM auth_users WHERE lower(username) = ANY($1::text[])",
            [name.lower() for name in usernames])
        return web.json_response({"success": True, "data": {
            row["username"]: row["display_name"] or row["username"] for row in rows}})

    async def audit_event(request):
        # AI 服务里的操作审计(目前是网页 AI 助手的会话分享开关):用户取自内部令牌 + X-User-Name,动作只认白名单。
        # nginx 不把浏览器 IP 转给 AI 服务,这里不记 IP(能拿到的只是 AI 服务自己的地址)
        principal = authorize(request)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text="请求必须为 JSON 对象")
        if not isinstance(body, dict) or body.get("action") not in AI_AUDIT_ACTIONS:
            raise web.HTTPBadRequest(text="不支持的审计动作")
        target, detail = body.get("target", ""), body.get("detail")
        if not isinstance(target, str) or (detail is not None and not isinstance(detail, dict)):
            raise web.HTTPBadRequest(text="target 必须是字符串,detail 必须是对象")
        if detail is not None and len(json.dumps(detail, ensure_ascii=False, default=str)) > 2000:
            raise web.HTTPBadRequest(text="detail 过大")
        audit.record_bg(principal.username, body["action"], target=target[:200], detail=detail)
        return web.json_response({"success": True})

    async def execute(request):
        # 请求体里可能有服务端填入的明文密码(数据查询的 arguments):只转给 agent,不写日志,审计只记 call_id 和 ops
        principal = authorize(request)
        env = request.query.get("env", "")
        require_cluster(principal, env)
        body = await request.json()
        if not isinstance(body, dict) or body.get("phase", "execute") not in ("prepare", "execute"):
            raise web.HTTPBadRequest(text="无效执行阶段")
        if body.get("operation") not in GENERIC_OPERATIONS:
            raise web.HTTPBadRequest(text="未知工具类型")
        if not isinstance(body.get("arguments", {}), dict):
            raise web.HTTPBadRequest(text="arguments 必须为对象")
        connection = clients.get(env, {})
        data_query = body["operation"] in DATA_OPERATIONS
        if data_query and connection.get("online") and not connection.get("data_tools"):
            # JSON(kubedoor-ai 原样告诉模型);agent 不在线时照旧由 agent_rpc 返回 503
            return web.json_response({"success": False, "code": "agent_unsupported",
                                      "message": DATA_TOOLS_UNSUPPORTED, "error": DATA_TOOLS_UNSUPPORTED}, status=409)
        if connection.get("online") and not connection.get("ai_tools"):
            raise web.HTTPNotImplemented(text="此 Agent 版本不支持通用 AI 工具，请升级 Agent 或上传 kubeconfig；现有数据接口仍可查询")
        try:
            timeout = min(max(float(body.get("timeout", 120)), 1), 300)
        except (TypeError, ValueError):
            timeout = math.nan
        if not math.isfinite(timeout):
            raise web.HTTPBadRequest(text="timeout 必须是秒数")
        approved = body.get("approved") is True
        ops = declared_ops(body)
        if data_query:
            # 数据查询固定归到「AI 查询数据库 / Redis / ES」:不管 AI 声明了什么都按它复核,agent 也会再查一次
            ops = list(dict.fromkeys([*(ops or []), DATA_OP]))
        policy = await permissions.load_policy()  # 鉴权中间件已刷新过,没过期不查库
        if ops is None:
            # 升级前建的动作(没有 ops):沿用原来的集群读写检查。Pod 内执行的命令 master 判断不了类别,
            # 新版 AI 一定带 ops,没带的按修改处理,只读用户不能执行
            if not principal.can_write(env):
                if approved:
                    raise web.HTTPForbidden(text=f"当前账号对集群 {env} 只有只读权限，不能批准集群修改")
                if body["operation"] == "pod_exec":
                    raise web.HTTPForbidden(text=f"当前账号对集群 {env} 只有只读权限，不能在 Pod 内执行命令")
            ops_ok = False
        else:
            if approved:
                check_approved_ops(principal, env, ops)
            ops_ok = bool(ops) and all(principal.can(op, env, policy) for op in ops)
        approved_write = approved and body.get("phase", "execute") == "execute"
        packet = {
            "phase": body.get("phase", "execute"), "operation": body["operation"],
            "arguments": body.get("arguments", {}), "call_id": body.get("call_id", ""),
            "approved": approved, "timeout": timeout, "username": principal.username, "env": env,
            # 旧 agent 只认 read / rw:声明的操作都允许时给 rw,否则按集群读写权限
            "permission": "rw" if ops_ok or principal.can_write(env) else "read",
            "commands": policy["commands"],
        }
        if ops is not None:
            # 新 agent 带 allowed_ops 时按清单重新分类并二次校验;没有 ops 的旧动作不带,让新 agent 走旧逻辑
            packet.update(ops=ops, allowed_ops=principal.allowed_ops(env, policy))
        result = await agent_rpc(clients, env, packet, timeout=timeout + 10)
        if approved_write:
            audit.record_bg(principal.username, "ai.agent_execute", env=env, target=str(body["operation"]),
                            ip=client_ip(request), success=bool(isinstance(result, dict) and result.get("success", True)),
                            detail={"call_id": str(body.get("call_id", ""))[:160], "ops": ops})
        return web.json_response(result)

    async def permission_policy(request):
        # 权限与审批配置(和用户无关);AI 服务缓存 5 秒,取不到时修改类操作一律拒绝
        authorize(request)
        policy = await permissions.load_policy()
        return web.json_response({"version": permissions.version_of(policy), "ops": policy["ops"],
                                  "commands": policy["commands"]})

    async def mcp_permission_policy(request):
        # MCP 权限与审批配置(和用户无关);AI 服务缓存 5 秒,取不到时 MCP 工具调用一律拒绝
        authorize(request)
        policy = await mcp_permissions.load_policy()
        return web.json_response({"version": mcp_permissions.version_of(policy),
                                  "tools": policy["tools"], "skills": policy["skills"]})

    async def cancel(request):
        principal = authorize(request)
        env = request.query.get("env", "")
        require_cluster(principal, env)
        body = await request.json()
        result = await agent_rpc(clients, env, {
            "phase": "cancel", "call_id": body.get("call_id", ""),
            "username": principal.username, "permission": "rw" if principal.can_write(env) else "read",
        }, timeout=10)
        return web.json_response(result)

    async def metrics(request):
        principal = authorize(request)
        body = await request.json()
        envs = set(await utils.get_k8s_names()) | set(clients)
        if body.get("env") not in envs:
            raise web.HTTPBadRequest(text="未知 K8S 集群")
        require_cluster(principal, body["env"])
        # 时序库配置(通用配置)每次请求取一次,改了马上生效
        prom_type, prom_url = utils.prom_type(), utils.prom_url()
        if "victoria" not in (prom_type or "").lower():
            raise web.HTTPNotImplemented(text="自由指标查询需要 VictoriaMetrics；现有 Prometheus 指标接口仍可使用")
        if not prom_url:
            raise web.HTTPServiceUnavailable(text="未配置 VictoriaMetrics 查询地址")
        try:
            suffix, params = metrics_parameters(body, utils.tag_key(), int(os.environ.get("AI_METRICS_MAX_RANGE_DAYS", "30")))
        except (ValueError, TypeError) as exc:
            raise web.HTTPBadRequest(text=str(exc))
        upstream = urlsplit(prom_url)
        # 和通用配置的「测试」一样：先按 latin-1 编码，编不了（例如中文密码）再用 UTF-8
        headers = basic_auth_header(unquote(upstream.username), unquote(upstream.password or "")) if upstream.username else None
        host = upstream.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if upstream.port:
            host += f":{upstream.port}"
        base = urlunsplit((upstream.scheme, host, upstream.path.rstrip("/"), "", ""))
        limit = int(os.environ.get("AI_METRICS_MAX_BYTES", "2097152"))
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                async with session.get(f"{base}/api/v1/{suffix}", params=params, headers=headers, allow_redirects=False) as response:
                    if response.status != 200:
                        raise web.HTTPBadGateway(text=f"指标服务返回 HTTP {response.status}")
                    raw = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        raw.extend(chunk)
                        if len(raw) > limit:
                            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(raw))
                    data = json.loads(raw)
                    if data.get("status") != "success":
                        raise web.HTTPBadGateway(text="指标查询失败，请检查 MetricsQL 表达式")
        except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError):
            raise web.HTTPBadGateway(text="指标服务无法访问或返回格式错误")
        return web.json_response({"success": True, "data": data["data"], "source": "victoriametrics",
                                  "observed_at": datetime.now(timezone.utc).isoformat(),
                                  "query": params["query"], "cluster": body["env"],
                                  "start": params.get("start"), "end": params.get("end"), "truncated": False})

    async def deployment_control(request):
        # AI 改副本数、资源、JVM 前先问这里:受花折资源管控时只能经管控表生效,直接改会被准入控制改回
        principal = authorize(request)
        env = request.query.get("env", "")
        namespace, deployment = request.query.get("namespace", ""), request.query.get("deployment", "")
        require_cluster(principal, env)
        if not valid_target(namespace, deployment):
            raise web.HTTPBadRequest(text="namespace 和 deployment 必须是合法的 K8S 名称")
        data = await control_status(clients, agent_rpc, utils.pg_fetchrow, env, namespace, deployment, principal.username)
        return web.json_response({"success": True, "data": data})

    app.router.add_get("/api/ai/internal/bootstrap", bootstrap)
    app.router.add_get("/api/ai/internal/identity", identity)
    app.router.add_get("/api/ai/internal/user-names", user_names)
    app.router.add_post("/api/ai/internal/audit", audit_event)
    app.router.add_get("/api/ai/internal/permission-policy", permission_policy)
    app.router.add_get("/api/ai/internal/mcp-permission-policy", mcp_permission_policy)
    app.router.add_post("/api/ai/internal/agent-execute", execute)
    app.router.add_post("/api/ai/internal/agent-cancel", cancel)
    app.router.add_post("/api/ai/internal/metrics", metrics)
    app.router.add_get("/api/ai/internal/deployment-control", deployment_control)
