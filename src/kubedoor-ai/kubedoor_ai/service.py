from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import uuid
from contextlib import AsyncExitStack
from secrets import token_urlsafe
from urllib.parse import quote, quote_plus, urlsplit, urlunsplit

import asyncpg
import httpx
import openai
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from .domain import AIError, CredentialCipher, Provider, beijing_now, normalize_scope, redact, redact_tool_arguments, redact_tool_rows
from .gateway import Gateway, PendingAction, RunContext, action_env, is_local_direct
from .memories import MemoryLibrary
from .models import without_thinking
from .permissions import DATA_OPERATIONS
from .prompting import build_prompt_snapshot
from .public_share import (
    CONFIG_AAD, CloudflareShare, PublicShareConfig, build_public_snapshot, public_share_url, render_public_share,
)
from .runtime import Runtime, SKILLS, effective_skill_ids, make_model
from .storage import STEER_ACTIVE, UNASSIGNED_ACTIONS, Store, pg_dsn


LOGGER = logging.getLogger(__name__)
PROBE_TOOL = {"name": "kubedoor_connection_probe", "description": "验证模型的工具调用能力", "parameters": {"type": "object", "properties": {}, "required": []}}
# 网页「模型设置」选公共默认模型（含企微兼容别名）时，请求里的模型参数是 {"source": "shared"} 或 {"source": "wecom"}：服务端换成公共默认模型配置，API Key 不经过浏览器
SHARED_MODEL_SOURCE = "wecom"
SHARED_MODEL_SOURCES = frozenset({"wecom", "shared"})
SHARED_MODEL_MISSING = "管理员还没有配置公共默认模型（或企微专用模型），请在「模型设置」里改用自定义模型"
SHARED_MODEL_LIMITS = ("max_input_tokens", "max_output_tokens", "compression_ratio", "reasoning_effort")
# 会话分享码：token_urlsafe(16)，128 位随机数编码成 22 个字符
SHARE_CODE = re.compile(r"[A-Za-z0-9_-]{22}")
SHARE_NOT_FOUND = "分享链接无效或已关闭"
# AI 自进化：故障类型标签（固定分类，避免同义词泛滥）
SESSION_TAGS = ("dns", "network", "database", "cache", "istio", "ingress", "pod", "jvm", "config",
                "certificate", "performance", "deployment", "log", "tracing", "other")
# 👎 的原因
FEEDBACK_REASONS = ("wrong_answer", "wrong_tool", "too_slow", "not_useful", "missing_tool", "other")
# 对话框打开时异步生成的小技巧；模型失败时随机回退一条（都控制在 30 个字以内）
OPS_TIPS = (
    "改配置前先备份一下，心里踏实哦",
    "看日志先定时间范围，别被旧日志带偏啦",
    "Pod 重启先看事件和上次退出码呀",
    "脚本里加个 set -e，出错能早点发现哦",
    "发布前确认副本数和资源限制，稳一点呀",
    "接口变慢先看连接池和慢查询哦",
    "合并代码前跑一遍单测，省得返工啦",
    "容器时区记得设对，日志时间才准哦",
    "排查网络问题先确认 DNS 解析呀",
    "改动前留好回滚方案，心里更有底哦",
    "日志里搜关键字，比翻半天快多啦",
    "给依赖固定版本，构建更稳一点呀",
    "定时任务记得配超时和重试哦",
    "代码提交写清楚原因，以后好查呀",
    "监控阈值别拍脑袋，先看历史曲线哦",
    "用完的临时文件记得清理啦",
    "批量操作先在测试环境试一下呀",
    "看指标先对比同期，异常更明显哦",
    "配置项改动后记得检查生效情况呀",
    "遇到偶发问题，先把现场信息留下来哦",
)
# 工具 → 建议标签（只做建议，用户确认后才进指标）
TAG_RULES = {
    "net_resolve": {"dns"}, "net_tcp": {"network"},
    "istio_routes": {"istio"}, "ingresses": {"ingress"}, "ingress_rules": {"ingress"},
    "trace_services": {"tracing"}, "trace_operations": {"tracing"}, "trace_search": {"tracing"},
    "trace_stats": {"tracing"}, "trace_get": {"tracing"}, "trace_spans": {"tracing"}, "trace_fields": {"tracing"},
    "runtime_config": {"config"}, "mysql": {"database"}, "redis": {"cache"}, "elasticsearch": {"config"},
    "jvm_configs": {"jvm"}, "jvm_mem": {"jvm"}, "jvm_dump": {"jvm"}, "jvm_jstack": {"jvm"}, "jvm_jfr": {"jvm"},
    "events": {"pod"}, "event_history": {"pod"}, "pods": {"pod"}, "pod_list": {"pod"},
    "deployment_metrics": {"performance"}, "metrics": {"performance"},
    "log_sources": {"log"}, "log_search": {"log"}, "log_stats": {"log"}, "log_patterns": {"log"},
    "log_context": {"log"}, "log_correlate": {"log"}, "log_query": {"log"},
    "virtualservice": {"istio"}, "ingress": {"ingress"},
}


def _status_of(exc):
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


def _upstream_fields(exc):
    body = getattr(exc, "body", None)
    if not isinstance(body, dict):
        return {}
    error = body.get("error", body)
    if isinstance(error, str):
        return {"message": error}
    return {k: error[k] for k in ("message", "code", "param") if isinstance(error, dict) and isinstance(error.get(k), str)}


def _tool_parameter_error(exc):
    if _status_of(exc) not in (400, 422):
        return None
    fields = _upstream_fields(exc)
    param, message, code = fields.get("param", "").lower(), fields.get("message", "").lower(), fields.get("code", "").lower()
    if param == "tool_choice":
        return "tool_choice"
    unsupported = any(word in message or word in code for word in ("unsupported", "not support", "doesn't support", "not allowed", "not implemented"))
    if unsupported and "tool_choice" in message:
        return "tool_choice"
    if unsupported and (param in ("tools", "functions", "function_call") or any(word in message for word in ("tools", "function calling", "function_call"))):
        return "tools"
    return None


def _safe_provider_text(value, provider, limit=400):
    # Never expose credentials or query strings echoed inside upstream messages.
    value = "".join(c if ord(c) >= 32 else " " for c in value)

    def without_query(match):
        try:
            parsed = urlsplit(match.group())
            host = parsed.hostname or ""
            if ":" in host:
                host = f"[{host}]"
            if parsed.port is not None:
                host += f":{parsed.port}"
            return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
        except ValueError:
            return "[URL]"

    value = re.sub(r"https?://[^\s<>\"']+", without_query, value)
    key = provider.api_key if provider else ""
    secrets = (key, quote(key, safe=""), quote_plus(key)) if key else ()
    return redact(value, secrets)[:limit]


def _provider_failure(exc, provider=None, stage="request"):
    status, fields = _status_of(exc), _upstream_fields(exc)
    if isinstance(exc, AIError):
        code, message, response_status = exc.code, str(exc), exc.status
    else:
        response_status = 422
        if isinstance(exc, (openai.APITimeoutError, httpx.TimeoutException, TimeoutError)):
            code, message = "provider_timeout", "连接模型服务超时，请检查 AI 服务到模型地址的网络连通性及服务响应时间。"
        elif isinstance(exc, (openai.APIConnectionError, httpx.NetworkError, OSError)):
            code, message = "provider_connection_failed", "AI 服务无法连接模型地址，请检查 DNS、TLS、代理和网络连通性。"
        elif status in (401, 403):
            code, message = "provider_auth_failed", f"模型服务鉴权失败（HTTP {status}），请检查 API key 和模型访问权限。"
        elif status == 404:
            code, message = "provider_not_found", "模型服务返回 HTTP 404，可能是模型名或 API 地址不匹配；请核对模型 ID 和 Chat Completions API 基址。"
        elif status == 405:
            code, message = "provider_address_invalid", "模型服务返回 HTTP 405，请确认 Base URL 对应 Chat Completions API 基址。"
        elif status == 429:
            code, message = "provider_rate_limited", "模型服务限流或额度不足（HTTP 429），请检查额度后重试。"
        elif status is not None and status >= 500:
            code, message = "provider_unavailable", f"模型服务暂不可用（HTTP {status}），请检查供应商或网关服务。"
        elif _tool_parameter_error(exc):
            code, message = "provider_tool_calling_unsupported", "模型服务拒绝工具调用参数，请确认该模型及网关支持 OpenAI-compatible 工具调用。"
        elif status in (400, 422):
            code, message = "provider_request_rejected", f"模型服务拒绝测试请求（HTTP {status}），请核对服务要求、模型名及参数兼容性。"
        elif stage == "initialize":
            code, message = "provider_configuration_invalid", "模型客户端初始化失败，请检查地址、API key 和模型配置。"
        elif isinstance(exc, (json.JSONDecodeError, ValueError)):
            code, message = "provider_response_invalid", "模型服务返回内容无法按 Chat Completions 协议解析，请检查 API 地址及兼容性。"
        else:
            code, message = "provider_test_failed", "模型测试失败，请使用诊断 ID 查看 AI 服务日志。"
    diagnostic_id = uuid.uuid4().hex
    details = {"diagnostic_id": diagnostic_id}
    if status is not None:
        details["upstream_status"] = status
    for field in ("code", "param", "message"):
        if fields.get(field):
            details[f"upstream_{field}"] = _safe_provider_text(fields[field], provider)
    if details.get("upstream_message"):
        message += " 服务提示：" + details["upstream_message"]
    message += f"（诊断 ID：{diagnostic_id}）"
    log = {"diagnostic_id": diagnostic_id, "code": code, "stage": stage, "exception": type(exc).__name__, "upstream_status": status}
    if provider:
        parsed = urlsplit(provider.base_url)
        log.update(host=_safe_provider_text(parsed.hostname or "", provider, 200), path=_safe_provider_text(parsed.path, provider, 200), model=_safe_provider_text(provider.model, provider, 256))
    for field in ("upstream_code", "upstream_param"):
        if details.get(field):
            log[field] = details[field]
    # Do not log exc/traceback, request body, query, headers or upstream message.
    LOGGER.warning("模型连接测试失败 %s", json.dumps(log, ensure_ascii=False))
    return AIError(message, response_status, code, details)


def search_snippet(content, text, radius=40):
    """命中关键字前后各 radius 个字，换行压成空格"""
    if not isinstance(content, str) or not content:
        return ""
    flat = " ".join(content.split())
    index = flat.lower().find(text.lower())
    if index < 0:
        return flat[:radius * 2] + ("…" if len(flat) > radius * 2 else "")
    start, end = max(0, index - radius), min(len(flat), index + len(text) + radius)
    return ("…" if start else "") + flat[start:end] + ("…" if end < len(flat) else "")


def with_effective_skills(run: dict) -> dict:
    """补上 run["_effective_skill_ids"]（内置 visual + 选中的）。

    new_run 写入；批准恢复、幂等返回等从库里读回的 run 没有这个字段，按 skill_ids 重新补一次，
    和提问那一轮 system prompt 里的 Skills 列表一致。
    """
    if not run.get("_effective_skill_ids"):
        run["_effective_skill_ids"] = effective_skill_ids(run.get("skill_ids"))
    return run


# 会话来源（kubedoor_ai_sessions.origin）：chat = 网页对话（含批量执行），mcp = 外部 MCP 客户端调用
SESSION_ORIGINS = ("chat", "mcp")
# 会话列表 / 搜索每项带上进行中的任务（走部分唯一索引 kubedoor_ai_one_active_run）
ACTIVE_RUN_JOIN = (" LEFT JOIN LATERAL (SELECT r.id,r.status FROM kubedoor_ai_runs r WHERE r.session_id=s.id "
                   "AND r.status IN ('running','waiting_approval') LIMIT 1) a ON true ")
SESSION_LIST_COLUMNS = ("s.id,s.title,s.created_at,s.updated_at,s.share_code IS NOT NULL AS shared,"
                        "s.public_share_code IS NOT NULL AS public_shared,s.username,s.deleted_at,s.deleted_by,s.origin,"
                        "a.status AS active_status,a.id AS active_run_id")
# 会话详情、导出里的消息：排队中的补充不在对话流里（会话详情放在 active_run.queued）
MESSAGE_FIELDS = "id,role,content,scope,tools,memories,reasoning,created_at,run_id,kind,steer_state,queued_at"
# 会话详情多带任务的耗时；其它导出 / 校验用的查询不带
MESSAGE_FIELDS_WITH_ELAPSED = (
    "m.id,m.role,m.content,m.scope,m.tools,m.memories,m.reasoning,m.created_at,"
    "m.run_id,m.kind,m.steer_state,m.queued_at,r.elapsed_ms"
)
NOT_QUEUED = "steer_state IS DISTINCT FROM 'queued'"


def session_origin(value) -> str:
    """列表 / 搜索的 origin 参数：缺省是网页对话；只认 chat、mcp。"""
    if value in (None, ""):
        return "chat"
    if value not in SESSION_ORIGINS:
        raise AIError("origin 只能是 chat 或 mcp", 400, "invalid_origin")
    return value


def path_uuid(value, what="任务"):
    """路径里的 id 必须是 uuid，不是就按不存在处理（不能把格式错误的 id 送进 ::uuid 变成 500）。"""
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise AIError(f"{what}不存在", 404, "not_found") from None


def mcp_result_text(result) -> str:
    """MCP 调用结果的一句话说明，工具卡片里有完整参数和结果。"""
    if isinstance(result, dict) and result.get("success") is False:
        error = result.get("error")
        message = error.get("message") if isinstance(error, dict) else error
        return f"调用失败：{message}" if message else "调用失败"
    return "调用成功"


class Service:
    # 企微专用模型的配置（PROVIDER_KEYS 各项，含 API Key）：WeComIntegration 创建时换成它的 shared_settings；None = 没有企微集成
    shared_settings = None

    def __init__(self, store, gateway, runtime, stack=None):
        self.store, self.gateway, self.runtime, self.stack = store, gateway, runtime, stack
        self.tasks = []   # 后台任务（源码缓存的定时清理），close 时取消
        # 用户名 → 姓名的缓存（导出复盘包用；master 不可用时回退用户名）
        self._user_names_cache = {}
        self._user_names_at = 0.0
        self.memory_library = MemoryLibrary(store, model_factory=lambda provider: self.runtime.model_factory(provider),
                                            provider_parser=self.provider)
        # 轮末把还没交给 AI 的补充转成新的一轮后，由 start_followup 准备并启动（runtime 是测试替身时也设上）
        if runtime is not None:
            runtime.followup = self.start_followup

    def available_skills(self):
        """当前可用的 Skills：腾讯云数据库排障要管理员在「AI助手 → 腾讯云凭证」里开启才给。"""
        manager = getattr(self, "tencentcloud", None)
        if manager is None or manager.enabled():
            return SKILLS
        return [item for item in SKILLS if item["id"] != "tencentcloud-database"]

    def available_skill_ids(self):
        return [item["id"] for item in self.available_skills()]

    @classmethod
    async def open(cls, master_url, internal_token, encryption_key):
        if not internal_token:
            raise RuntimeError("AI_INTERNAL_TOKEN 不能为空")
        cipher = CredentialCipher(encryption_key)
        store = await Store.open()
        stack = AsyncExitStack()
        try:
            saver = await stack.enter_async_context(AsyncPostgresSaver.from_conn_string(pg_dsn()))
            await saver.setup()
            gateway = Gateway(store, cipher, master_url, internal_token)
            service = cls(store, gateway, Runtime(store, gateway, saver), stack)
            await store.recover()
            service.tasks.append(asyncio.create_task(gateway.code_cleanup_loop(), name="code-cleanup"))
            return service
        except BaseException:
            await stack.aclose()
            await store.close()
            raise

    async def bootstrap(self, identity):
        summaries = {r["env"]: r for r in await self.store.summaries()}
        try:
            upstream = await self.gateway.master(identity, "GET", "/api/ai/internal/bootstrap")
            clusters = upstream.get("clusters", [])
        except AIError:
            clusters = []
        merged = {row["env"]: {**row, **summaries.get(row["env"], {}), "configured": row["env"] in summaries} for row in clusters}
        for env, summary in summaries.items():
            merged.setdefault(env, {**summary, "online": False, "ai_tools": False})
        # 对当前用户为「无」权限的集群完全不可见;permission 是该集群的有效权限(read / rw / admin),
        # 能不能执行、要不要批准由网关按「权限与审批」判定
        visible = [{**row, "permission": identity.permission_for(row["env"])}
                   for row in merged.values() if identity.can_read(row["env"])]
        return {"enabled": True, "username": identity.username, "permission": identity.permission,
                "role": identity.permission, "is_admin": identity.is_admin,
                "clusters": sorted(visible, key=lambda r: r["env"]), "skills": self.available_skills()}

    async def ensure_env(self, identity, env):
        cluster = next((r for r in (await self.bootstrap(identity))["clusters"] if r["env"] == env), None)
        if cluster is None:
            raise AIError("集群未登记或无法确认集群身份", 404, "cluster_not_found")
        return cluster

    @staticmethod
    def capabilities(cluster):
        online, upgraded = bool(cluster.get("online")), bool(cluster.get("ai_tools"))
        # data_tools：agent 能只读查询业务的 MySQL / Redis / ES（新版 agent 连 master 时声明）
        return {"kubedoor": {"stored": True, "historical": True, "master": True, "metrics": True, "live": online},
                "agent": {"available": online and upgraded, "online": online, "ai_tools": upgraded, "data_tools": bool(cluster.get("data_tools"))},
                "direct": {"configured": bool(cluster.get("configured")), "context": cluster.get("context"), "test_status": cluster.get("test_status")}}

    async def scope_context(self, identity, scope):
        if not scope.get("envs"):
            cluster = await self.ensure_env(identity, scope["env"])
            return {"capabilities": self.capabilities(cluster),
                    "_architecture_summary": cluster.get("architecture_summary") or "",
                    # 旧 master 没有这个字段时按正文可用处理
                    "_architecture_full_text": cluster.get("architecture_full_text", True)}
        identity.require_admin()
        clusters = {row["env"]: row for row in (await self.bootstrap(identity))["clusters"]}
        for env in scope["envs"]:
            if env not in clusters:
                raise AIError(f"集群 {env} 未登记或无法确认集群身份", 404, "cluster_not_found")
        return {"_cluster_capabilities": {env: self.capabilities(clusters[env]) for env in scope["envs"]}}

    def provider(self, raw):
        """解析请求里的模型参数。{"source": "shared"} 或 {"source": "wecom"} 用公共默认模型（机器人停用也能用，没配置好 409），
        其余按浏览器里的自定义模型解析。发送、审批后继续、会话标题、总结记忆、测试连接都经过这里"""
        if isinstance(raw, dict) and raw.get("source") in SHARED_MODEL_SOURCES:
            settings = self.shared_settings() if self.shared_settings else None
            try:
                return Provider.parse(settings)
            except AIError:
                raise AIError(SHARED_MODEL_MISSING, 409, "shared_model_unavailable") from None
        return Provider.parse(raw)

    def shared_model(self):
        """网页「模型设置」只读显示的企微专用模型：不返回 API Key，只说有没有配置（字段名不能叫 has_api_key，会被出口打码）"""
        settings = (self.shared_settings() if self.shared_settings else None) or {}
        try:
            Provider.parse(settings)
            available = True
        except AIError:
            available = False
        return {"available": available, "base_url": settings.get("base_url") or "", "model": settings.get("model") or "",
                **{key: settings.get(key) for key in SHARED_MODEL_LIMITS}, "api_key_set": bool(settings.get("api_key"))}

    async def test_provider(self, raw):
        provider, stage = None, "validate"
        try:
            provider = self.provider(raw)
            stage = "initialize"
            model = make_model(provider)
            prompt = [HumanMessage(content="请调用 kubedoor_connection_probe 工具进行连接验证。")]
            stage = "request"
            # Match runtime behavior: compatible providers need not implement
            # forced/auto tool_choice. Verify the actual named call instead.
            async with asyncio.timeout(50):
                response = await model.bind_tools([PROBE_TOOL]).ainvoke(prompt, config={"callbacks": []})
            called = any(isinstance(call, dict) and call.get("name") == PROBE_TOOL["name"] and isinstance(call.get("args"), dict) for call in (getattr(response, "tool_calls", None) or []))
            # 没有用量时压缩只能靠近似计数（不含推理内容），用量统计也是 0；少数网关不支持 stream_options
            usage_reported = bool((getattr(response, "usage_metadata", None) or {}).get("input_tokens"))
            result = {"success": True, "tool_calling": called, "usage_reported": usage_reported, "model": provider.model, "base_url": provider.base_url}
            problems = []
            if not called:
                problems.append("未返回有效工具调用，请确认所选模型及网关支持 function/tool calling")
            if not usage_reported:
                problems.append("没有返回 token 用量（可能不支持 stream_options），上下文压缩只能按估算触发，用量统计会缺失")
            if problems:
                result["warning"] = "连接成功，但" + "；".join(problems) + "。"
            return redact(result, (provider.api_key,))
        except Exception as exc:
            raise _provider_failure(exc, provider, stage) from None

    async def new_session(self, identity, title="新会话", key=None, origin="chat"):
        title = str(title).strip()[:200] or "新会话"
        return await self.store.one("INSERT INTO kubedoor_ai_sessions(id,username,title,idempotency_key,origin) VALUES($1::uuid,$2,$3,$4,$5) ON CONFLICT(username,idempotency_key) DO UPDATE SET username=EXCLUDED.username RETURNING *", str(uuid.uuid4()), identity.username, title, key, origin)

    async def _title_from_message(self, message, provider_raw):
        """用一条消息生成 4~5 个字的标题；模型失败返回 None。"""
        provider = self.provider(provider_raw)
        prompt = (
            "使用四到五个字直接返回这句话的简要主题，不要解释、不要标点、"
            "不要语气词、不要多余文本，不要加粗，如果没有主题，请直接返回“闲聊”"
        )
        try:
            model = without_thinking(self.runtime.model_factory(provider))
            response = await asyncio.wait_for(
                model.ainvoke([
                    SystemMessage(content=prompt),
                    HumanMessage(content=message.strip()),
                ], config={"callbacks": []}),
                timeout=20,
            )
        except Exception:
            return None
        value = getattr(response, "content", "")
        if isinstance(value, list):
            value = "".join(
                item.get("text", "") for item in value
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            )
        if not isinstance(value, str):
            return None
        # Keep the model's requested plain-text shape even when a provider adds
        # quotes, Markdown fences, punctuation, or a short explanation.
        title = value.replace("```", "").strip().splitlines()[0].strip()
        title = re.sub(r"^(?:主题|标题)\s*[:：]\s*", "", title)
        title = title.strip("\"'“”‘’* ")
        title = re.sub(r"[\s，。！？；：:,.!?;、]+", "", title)
        if not title:
            title = "闲聊"
        return title[:20]

    async def ops_tip(self, provider_raw):
        """对话框打开时异步生成一条运维 / 开发小技巧，30 个字以内，口吻轻松。

        这个请求不阻塞任何界面内容；模型失败、超时或没配置模型时随机回退一条固定技巧。
        """
        try:
            provider = self.provider(provider_raw)
        except AIError:
            try:
                provider = self.provider({"source": "shared"})
            except AIError:
                return {"tip": random.choice(OPS_TIPS)}
        prompt = (
            "你是 KubeDoor 的运维与开发助手。请随机给用户一条实用的运维或开发小技巧，"
            "主题可以是 Kubernetes、故障排查、脚本、代码、效率工具、监控、发布等。"
            "要求：30 个字以内，用轻松友善的口吻，像同事随口提醒，可以带“哦、呀、啦、吧”等语气词；"
            "直接返回技巧本身，不要解释、不要序号、不要加粗、不要换行，也不要说“小提示”。"
        )
        try:
            model = without_thinking(self.runtime.model_factory(provider))
            response = await asyncio.wait_for(
                model.ainvoke([HumanMessage(content=prompt)], config={"callbacks": []}),
                timeout=12,
            )
        except Exception:
            return {"tip": random.choice(OPS_TIPS)}
        value = getattr(response, "content", "")
        if isinstance(value, list):
            value = "".join(
                item.get("text", "") for item in value
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            )
        if not isinstance(value, str):
            return {"tip": random.choice(OPS_TIPS)}
        tip = value.replace("```", "").strip()
        tip = re.sub(r"^(?:运维|开发)?\s*(?:小技巧|小贴士|tips?)\s*[:：]\s*", "", tip, flags=re.I)
        tip = re.sub(r"\s+", " ", tip).strip("“”\"'`")
        tip = tip[:30].rstrip("，。！？；：,.!?;、")
        return {"tip": tip or random.choice(OPS_TIPS)}

    async def generate_session_title(self, identity, session_id, message, provider_raw):
        """Generate a short title independently of the active conversation run.

        This endpoint is deliberately best-effort: the chat request has already
        been accepted before this method is called, and a title failure must not
        affect the run or its stream. The conditional update also preserves a
        title that the user renamed while the model was responding.
        """
        if not isinstance(message, str) or not message.strip() or len(message) > 100000:
            raise AIError("首条消息不能为空", 400, "invalid_title_request")
        session = await self.store.session(session_id, identity)
        title = await self._title_from_message(message, provider_raw)
        if title is None:
            return {"id": session_id, "title": session["title"], "generated": False}
        row = await self.store.one(
            "UPDATE kubedoor_ai_sessions SET title=$2,updated_at=now() "
            "WHERE id=$1::uuid AND username=$3 AND title='新会话' "
            "RETURNING id,title,updated_at",
            session_id, title, identity.username,
        )
        if not row:
            current = await self.store.session(session_id, identity)
            return {"id": session_id, "title": current["title"], "generated": False}
        return {**row, "generated": True}

    async def regenerate_session_title(self, identity, session_id, provider_raw, all=False):
        """按会话里第一条用户提问重新生成标题，覆盖当前标题。

        all=True 且是系统管理员时，可以给全量视图里其他用户的会话改名；普通用户仍然只能改自己的。
        """
        admin = bool(all and identity.is_admin)
        await self.store.session(session_id, identity, include_deleted=admin, admin=admin)
        row = await self.store.one(
            "SELECT content FROM kubedoor_ai_messages WHERE session_id=$1::uuid AND role='user' "
            "AND replaced_at IS NULL ORDER BY created_at,id LIMIT 1", session_id)
        message = (row or {}).get("content")
        if not isinstance(message, str) or not message.strip():
            raise AIError("会话还没有用户提问，无法生成标题", 400, "invalid_title_request")
        title = await self._title_from_message(message, provider_raw)
        if title is None:
            raise AIError("标题生成失败，请稍后重试", 502, "title_generation_failed")
        if admin:
            updated = await self.store.one(
                "UPDATE kubedoor_ai_sessions SET title=$2,updated_at=now() "
                "WHERE id=$1::uuid AND channel='web' RETURNING id,title,updated_at",
                session_id, title)
        else:
            updated = await self.store.one(
                "UPDATE kubedoor_ai_sessions SET title=$2,updated_at=now() "
                "WHERE id=$1::uuid AND username=$3 RETURNING id,title,updated_at",
                session_id, title, identity.username)
        if not updated:
            raise AIError("会话不存在", 404, "not_found")
        return {**updated, "generated": True}

    async def new_run(self, identity, session_id, scope, origin="chat", skill_ids=None, key=None, memory_ids=None, channel="web"):
        if channel == "web":
            await self.store.session(session_id, identity)
        else:
            await self.store.session(session_id, identity, channel=channel)
        scope = normalize_scope(scope, allow_multiple=channel == "web" and origin == "chat" and identity.is_admin)
        scope_context = await self.scope_context(identity, scope)
        # 省略 / None：默认全选当前可用的 Skill（腾讯云未开启时不在里面）；[]：一个都不选，只剩内置 visual；
        # 非空：每一项都必须可用
        available = self.available_skill_ids()
        if skill_ids is None:
            selected = list(available)
        else:
            if not isinstance(skill_ids, list) or any(s not in set(available) for s in skill_ids):
                raise AIError("包含未知或未启用的 Skill")
            selected = list(skill_ids)
        if key:
            existing = await self.store.one("SELECT * FROM kubedoor_ai_runs WHERE session_id=$1::uuid AND idempotency_key=$2", session_id, key)
            if existing:
                return with_effective_skills(existing), False
        # Capture only explicitly selected memories before registering a run.
        # Their contents belong to the user message/checkpoint, not a global
        # system prompt or a separate run-level memory snapshot.
        memories = await self.memory_library.resolve([] if memory_ids is None else memory_ids)
        # 用户在「MCP 管理」里启用的外部 MCP，只在网页提问里用；读的是缓存，过期的在后台刷新，不拖慢提问
        servers = await self.gateway.mcp.catalogue(identity) if origin == "chat" and channel == "web" else None
        prompt_hash, prompt_snapshot = build_prompt_snapshot(selected, channel)
        try:
            run = await self.store.one("INSERT INTO kubedoor_ai_runs(id,session_id,username,permission,status,scope,origin,skill_ids,idempotency_key,rewindable,prompt_hash) VALUES($1::uuid,$2::uuid,$3,$4,'running',$5,$6,$7,$8,true,$9) RETURNING *", str(uuid.uuid4()), session_id, identity.username, identity.permission_for(scope["env"]), scope, origin, selected, key, prompt_hash)
        except asyncpg.UniqueViolationError:
            if key:
                existing = await self.store.one("SELECT * FROM kubedoor_ai_runs WHERE session_id=$1::uuid AND idempotency_key=$2", session_id, key)
                if existing:
                    return with_effective_skills(existing), False
            raise AIError("该会话有正在运行或等待批准的任务", 409, "run_active") from None
        try:
            await self.store.execute(
                "INSERT INTO kubedoor_ai_prompt_snapshots(hash,system_prompt,tool_catalog,skills) VALUES($1,$2,$3,$4) "
                "ON CONFLICT (hash) DO NOTHING", prompt_hash, prompt_snapshot["system_prompt"],
                prompt_snapshot["tool_catalog"], prompt_snapshot["skills"])
        except Exception as exc:
            LOGGER.warning("保存提示词快照失败: %s", type(exc).__name__)
        run.update(scope_context)
        if memories:
            run["_memories"] = memories
        if servers is not None:
            run["_mcp"] = servers
        # 本轮模型能看到的 Skill：内置 visual + 选中的；SkillFilterMiddleware 和 build_turn_context 都读它
        return with_effective_skills(run), True

    async def search_sessions(self, identity, text, all=False, origin="chat"):
        """按标题和消息内容搜索网页会话，附上最近一条命中消息的片段；all=True 时管理员搜全部（含已删除）。
        origin 区分网页对话和外部 MCP 调用（左下角「查看 MCP 请求」），在库里过滤，不让前端拿全量再筛"""
        if all:
            identity.require_admin()
        origin = session_origin(origin)
        pattern = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        if all:
            sql = (f"SELECT {SESSION_LIST_COLUMNS},"
                   "(SELECT m.content FROM kubedoor_ai_messages m WHERE m.session_id=s.id AND m.replaced_at IS NULL AND m.content ILIKE $1 "
                   "ORDER BY m.created_at DESC LIMIT 1) AS matched "
                   f"FROM kubedoor_ai_sessions s{ACTIVE_RUN_JOIN}WHERE s.channel='web' AND s.origin=$2 AND (s.title ILIKE $1 OR EXISTS "
                   "(SELECT 1 FROM kubedoor_ai_messages m WHERE m.session_id=s.id AND m.replaced_at IS NULL AND m.content ILIKE $1)) "
                   "ORDER BY s.updated_at DESC LIMIT 50")
            params = [pattern, origin]
        else:
            sql = (f"SELECT {SESSION_LIST_COLUMNS},"
                   "(SELECT m.content FROM kubedoor_ai_messages m WHERE m.session_id=s.id AND m.replaced_at IS NULL AND m.content ILIKE $2 "
                   "ORDER BY m.created_at DESC LIMIT 1) AS matched "
                   f"FROM kubedoor_ai_sessions s{ACTIVE_RUN_JOIN}WHERE s.username=$1 AND s.channel='web' AND s.origin=$3 AND s.deleted_at IS NULL AND (s.title ILIKE $2 OR EXISTS "
                   "(SELECT 1 FROM kubedoor_ai_messages m WHERE m.session_id=s.id AND m.replaced_at IS NULL AND m.content ILIKE $2)) "
                   "ORDER BY s.updated_at DESC LIMIT 50")
            params = [identity.username, pattern, origin]
        rows = await self.store.fetch(sql, *params)
        for row in rows:
            row["snippet"] = search_snippet(row.pop("matched", None), text)
        return await self._attach_session_tags(rows)

    async def _attach_session_tags(self, rows):
        """给会话列表补上 tags，供导出对话框按标签展示（列表 SQL 本身不查标签）。"""
        ids = [row["id"] for row in rows if row.get("id")]
        if not ids:
            for row in rows:
                row["tags"] = []
            return rows
        tags = await self.store.fetch(
            "SELECT session_id,tag,source,confidence FROM kubedoor_ai_session_tags "
            "WHERE session_id = ANY($1::uuid[]) ORDER BY created_at,tag", ids)
        grouped = {}
        for item in tags:
            grouped.setdefault(str(item["session_id"]), []).append(
                {"tag": item["tag"], "source": item["source"], "confidence": item["confidence"]}
            )
        for row in rows:
            row["tags"] = grouped.get(str(row["id"]), [])
        return rows

    async def list_sessions(self, identity, all=False, tag=None, origin="chat"):
        """会话列表；all=True 时管理员看全部用户（含已删除）。origin 默认只要网页对话，mcp 只要外部 MCP 调用；
        每项带上进行中的任务（active_status / active_run_id），前端标「执行中」「待批准」"""
        if all:
            identity.require_admin()
        params = [session_origin(origin)]
        sql = (f"SELECT {SESSION_LIST_COLUMNS} FROM kubedoor_ai_sessions s{ACTIVE_RUN_JOIN}"
               "WHERE s.channel='web' AND s.origin=$1 " + ("" if all else "AND s.username=$2 AND s.deleted_at IS NULL "))
        if not all:
            params.append(identity.username)
        if tag:
            sql += f"AND EXISTS (SELECT 1 FROM kubedoor_ai_session_tags t WHERE t.session_id=s.id AND t.tag=${len(params) + 1}) "
            params.append(tag)
        sql += "ORDER BY s.updated_at DESC"
        return await self._attach_session_tags(await self.store.fetch(sql, *params))

    async def active_runs(self, identity):
        """本人网页会话里进行中的任务（含外部 MCP 发起的）。前端在有会话切到后台时每 3 秒查一次：
        跑完或等待批准时提示，勾了「自动批准执行」的后台批准（外部 MCP 发起的不自动批准）"""
        return await self.store.fetch(
            "SELECT r.session_id,r.id AS run_id,r.status,r.origin,s.title,r.updated_at FROM kubedoor_ai_runs r "
            "JOIN kubedoor_ai_sessions s ON s.id=r.session_id WHERE r.username=$1 AND s.username=$1 AND s.channel='web' "
            "AND s.deleted_at IS NULL AND r.status IN ('running','waiting_approval') ORDER BY r.updated_at DESC",
            identity.username)

    async def run_detail(self, identity, rid):
        """任务状态和待批准的操作（后台自动批准用）；只限本人"""
        run = await self.store.run(path_uuid(rid), identity)
        pending = await self.store.pending(run["id"]) if run["status"] == "waiting_approval" else []
        return {**{key: run.get(key) for key in ("id", "session_id", "status", "origin", "scope", "event_seq")},
                "pending_actions": pending}

    async def _require_steerable(self, run):
        """运行中补充、立即发送只给网页对话：任务 origin 是 chat，会话 channel 是 web（企微、MCP 不收）"""
        if run.get("origin") != "chat":
            raise AIError("只有网页对话能在执行中补充消息", 400, "steer_unsupported")
        session = await self.store.one("SELECT channel FROM kubedoor_ai_sessions WHERE id=$1::uuid", run["session_id"])
        if not session or session.get("channel") != "web":
            raise AIError("只有网页对话能在执行中补充消息", 400, "steer_unsupported")

    async def add_steer(self, identity, rid, body):
        """运行中补充：网页对话执行中（或等待批准时）用户发的消息，主 Agent 下一次调模型前交给 AI
        （runtime.SteeringMiddleware）；这一轮结束时还没交出去的，由服务端用它们开新的一轮（Store.finish_turn），
        用户也可以「立即发送」（steer_now）。只收本人的网页对话任务"""
        run = await self.store.run(path_uuid(rid), identity)
        await self._require_steerable(run)
        data = body if isinstance(body, dict) else {}
        try:
            mid = str(uuid.UUID(str(data.get("id"))))
        except (ValueError, TypeError, AttributeError):
            raise AIError("补充消息需要一个 uuid 作为 id") from None
        message = data.get("message")
        if not isinstance(message, str) or not message.strip() or len(message) > 100000:
            raise AIError("消息不能为空，最多 100000 字符")
        ctx = self.runtime.contexts.get(run["id"]) if self.runtime else None
        content = redact(message.strip(), ctx.secrets if ctx else ())
        row, created = await self.store.add_steer(run, mid, content)
        if created:
            if ctx:
                ctx.steer_pending = True
            await self.store.event(run["id"], "steer_queued", {"message": row})
        return {"message": row}

    async def withdraw_steer(self, identity, rid, mid):
        """撤回还没交给 AI 的补充；已经送达（或已标成未送达）的不能撤回"""
        run = await self.store.run(path_uuid(rid), identity)
        mid = path_uuid(mid, "补充消息")
        if await self.store.withdraw_steer(run, mid):
            await self.store.event(run["id"], "steer_withdrawn", {"id": mid})
            return {"id": mid, "withdrawn": True}
        if await self.store.one("SELECT id FROM kubedoor_ai_messages WHERE id=$1::uuid AND run_id=$2::uuid AND kind='steer'", mid, run["id"]):
            raise AIError("这条补充已经交给 AI，不能撤回", 409, "steer_delivered")
        raise AIError("补充消息不存在", 404, "not_found")

    async def steer_now(self, identity, rid, body):
        """「立即发送」：打断当前这一轮，马上用排队的补充开新的一轮。停止旧任务时排队的补充不标成未送达
        （Runtime.cancel(keep_steers=True)），停下之后锁住旧任务行把它们转成新任务的提问（Store.promote_steers），
        再和轮末一样准备并启动新任务（start_followup）。旧任务的 done(cancelled) 由停止发出，这里不另发事件"""
        run = await self.store.run(path_uuid(rid), identity)
        await self._require_steerable(run)
        if run["status"] not in STEER_ACTIVE or run.get("cancel_requested"):
            raise AIError("这一轮已经结束，请作为新的问题发送", 409, "run_finished")
        data = body if isinstance(body, dict) else {}
        # 模型配置有问题（例如公共默认模型没配好）先报错：不能停了旧任务却开不了新的
        provider = self.provider(data.get("provider"))
        if not await self.store.queued_steers(run):
            raise AIError("没有待发送的补充", 409, "nothing_queued")
        await self.runtime.cancel(run, identity, keep_steers=True)
        promoted = await self.store.promote_steers(run)
        if promoted and promoted.get("dropped"):
            # 会话里已经有别的进行中任务（例如另一个标签页刚发了新问题）：补充没处可去，标成未送达
            await self.store.event(run["id"], "steer_dropped", {"ids": promoted["dropped"]})
            raise AIError("会话里已经有进行中的任务，排队的补充没有发出", 409, "run_active")
        if not promoted:
            # 停止期间被撤回了，或者这一轮刚好自己结束、补充已经被带进轮末开的新一轮：旧任务已经停了，前端刷新即可
            raise AIError("没有待发送的补充", 409, "nothing_queued")
        status = await self.start_followup(promoted["run"], identity, provider, promoted["message"])
        return {"run_id": promoted["run"]["id"], "status": status, "message": promoted["message"]}

    async def start_followup(self, run, identity, provider, message):
        """启动排队的补充转成的新一轮（轮末由 Runtime.followup 调用，立即发送由 steer_now 调用）。

        和 new_run 一样准备本轮上下文：来源能力和网络架构摘要（scope_context）、用户接入的 MCP 目录、生效的 Skills，
        再 runtime.start（另起协程）；本轮上下文块和检查点里的用户消息 id 由 run_graph 按新任务生成。准备失败
        （对集群没有权限了、master 不可用等）给新任务写一条说明、改成 failed，不抛出。返回新任务的状态
        """
        rid = run["id"]

        async def stopped_meanwhile():
            """准备期间新任务已经被停止（前端拿到 next_run_id 就接上了，停止由 Runtime.cancel 写说明）：返回它现在的状态"""
            state = await self.store.one("SELECT status,cancel_requested FROM kubedoor_ai_runs WHERE id=$1::uuid", rid)
            if not state or state.get("cancel_requested") or state.get("status") != "running":
                return (state or {}).get("status") or "cancelled"
            return None

        try:
            run.update(await self.scope_context(identity, run["scope"]))
            run["_mcp"] = await self.gateway.mcp.catalogue(identity)
            with_effective_skills(run)
        except Exception as exc:
            LOGGER.warning("补充开的新一轮准备失败 run=%s: %s", rid, type(exc).__name__)
            stopped = await stopped_meanwhile()
            if stopped:
                return stopped
            reason = str(exc) if isinstance(exc, AIError) else f"准备新一轮失败（{type(exc).__name__}），请稍后重新发送"
            text = f"没能开始处理补充的消息：{reason}"
            saved = await self.store.message(run, "assistant", text)
            await self.store.event(rid, "message", saved)
            await self.store.status(rid, "failed", text)
            await self.store.event(rid, "error", {"message": text, "code": exc.code if isinstance(exc, AIError) else "followup_failed"})
            await self.store.event(rid, "done", {"status": "failed"})
            return "failed"
        # 查完到 start 之间没有 await：之后再停止的由 Runtime.cancel 找到这个协程
        stopped = await stopped_meanwhile()
        if stopped:
            return stopped
        self.runtime.start(run, identity, provider, message["content"])
        return "running"

    async def replaceable_turn(self, identity, sid):
        """重新生成 / 编辑后重发前的检查，返回被替换那一轮的 run id。

        只能替换最后一轮，而且这一轮不能已经改过集群（AI 会忘掉这次修改、可能再做一遍），
        也不能触发过上下文压缩（摘要事件指向的位置会错开），也不能有执行中交给 AI 的补充（重做会丢掉它们）。
        """
        await self.store.session(sid, identity)
        if await self.store.one("SELECT id FROM kubedoor_ai_runs WHERE session_id=$1::uuid AND status IN ('running','waiting_approval') LIMIT 1", sid):
            raise AIError("会话里还有进行中或等待批准的任务，先停止或等它结束", 409, "run_active")
        # 补充也是 role=user，最后一轮从最后一条正常提问算起
        last = await self.store.one(
            "SELECT m.run_id,r.usage,r.rewindable FROM kubedoor_ai_messages m JOIN kubedoor_ai_runs r ON r.id=m.run_id "
            "WHERE m.session_id=$1::uuid AND m.role='user' AND m.kind IS NULL AND m.replaced_at IS NULL ORDER BY m.created_at DESC,m.id DESC LIMIT 1", sid)
        if not last:
            raise AIError("没有可以重新生成的消息", 409, "nothing_to_replace")
        if not last["rewindable"]:
            raise AIError("这条消息来自升级前的版本，不能重新生成，请直接继续提问", 409, "turn_not_rewindable")
        if await self.store.one(
                "SELECT id FROM kubedoor_ai_messages WHERE session_id=$1::uuid AND run_id=$2::uuid AND kind='steer' "
                "AND steer_state='delivered' AND replaced_at IS NULL LIMIT 1", sid, last["run_id"]):
            raise AIError("这一轮有执行中补充的消息，重新生成会丢掉这些补充，请直接继续提问", 409, "turn_has_followups")
        if await self.store.one(
                "SELECT id FROM kubedoor_ai_actions WHERE run_id=$1::uuid AND read_only=false AND "
                "(state NOT IN ('rejected','failed','pending') OR result->'error'->>'code' IN ('partial_failure','outcome_unknown')) LIMIT 1",
                last["run_id"]):
            raise AIError("这一轮已经执行过修改操作，重新生成会让 AI 忘掉这次修改、可能重复执行；请直接继续提问", 409, "turn_has_writes")
        if ((last["usage"] or {}).get("summary_calls") or 0) > 0:
            raise AIError("这一轮触发了上下文压缩，不能重新生成，请直接继续提问", 409, "turn_compacted")
        return last["run_id"]

    async def session_detail(self, identity, sid, all=False, include_meta=False):
        """会话详情。all=True 且是系统管理员时可以看任意会话（含已删除），他人/已删除的会话只读。"""
        admin = bool(all and identity.is_admin)
        session = await self.store.session(sid, identity, include_deleted=admin, admin=admin)
        session["read_only"] = bool(admin and (session.get("username") != identity.username or session.get("deleted_at")))

        async def active_run():
            active = await self.store.one("SELECT id,status,scope,origin,event_seq FROM kubedoor_ai_runs WHERE session_id=$1::uuid AND status IN ('running','waiting_approval') ORDER BY created_at DESC LIMIT 1", sid)
            if active:
                active["pending_actions"] = await self.store.pending(active["id"])
                # 运行中补充（只有网页对话有）：排队中的给前端放回排队区；resume_seq 之前的输出已经落成消息，
                # 前端恢复时从它之后重放事件，不重复显示
                steering = active.get("origin", "chat") == "chat"
                active["queued"] = await self.store.queued_steers({"id": active["id"], "session_id": sid}) if steering else []
                active["resume_seq"] = await self.store.steer_resume_seq(active["id"]) if steering else 0
            return active

        # Ownership must be established before starting either data query.
        # History can load while the independent active-run/approval chain runs.
        messages_task = asyncio.create_task(self.store.fetch(
            f"SELECT {MESSAGE_FIELDS_WITH_ELAPSED} FROM kubedoor_ai_messages m "
            f"LEFT JOIN kubedoor_ai_runs r ON r.id=m.run_id "
            f"WHERE m.session_id=$1::uuid AND m.replaced_at IS NULL AND m.{NOT_QUEUED} "
            f"ORDER BY m.created_at,m.id", sid))
        active_task = asyncio.create_task(active_run())
        # 最近一轮的用量、提示词版本和启用的 Skills；状态和错误给 MCP 请求记录显示「为什么没有返回」
        latest_task = asyncio.create_task(self.store.one("SELECT usage,prompt_hash,skill_ids,id,status,error,origin FROM kubedoor_ai_runs WHERE session_id=$1::uuid ORDER BY created_at DESC LIMIT 1", sid))
        try:
            messages, active, latest = await asyncio.gather(messages_task, active_task, latest_task)
        except BaseException:
            for task in (messages_task, active_task, latest_task):
                task.cancel()
            await asyncio.gather(messages_task, active_task, latest_task, return_exceptions=True)
            raise
        # 回复耗时只挂在每轮最后一段回答上：执行中补充会把一轮切成几段，它们共用同一个 run
        last_reply = {}
        for message in messages:
            if message["role"] == "assistant" and message.get("run_id"):
                last_reply[message["run_id"]] = message["id"]
        for message in messages:
            if (message.get("elapsed_ms") is not None
                    and last_reply.get(message.get("run_id")) != message["id"]):
                message.pop("elapsed_ms", None)
        session["messages"] = messages
        session["active_run"] = active
        session["usage"] = (latest or {}).get("usage")
        session["prompt_hash"] = (latest or {}).get("prompt_hash")
        session["skill_ids"] = (latest or {}).get("skill_ids") or []
        session["last_run"] = {key: latest.get(key) for key in ("id", "status", "error", "origin")} if latest else None
        session["tags"] = []
        session["tag_suggestions"] = []
        for message in messages:
            message["feedback"] = None
        if include_meta:
            session["tags"] = await self.session_tags(sid)
            session["tag_suggestions"] = [] if session["read_only"] else await self.suggest_tags(sid)
            if not session["read_only"]:
                feedback = await self.store.fetch(
                    "SELECT message_id,rating,reason,comment,updated_at FROM kubedoor_ai_feedback "
                    "WHERE session_id=$1::uuid AND username=$2", sid, identity.username)
                by_message = {row["message_id"]: row for row in feedback}
                for message in messages:
                    message["feedback"] = by_message.get(message["id"])
        return session

    async def audit(self, identity, action, target, detail=None):
        """记 master 的操作审计（/api/ai/internal/audit）。尽力而为：master 不可用时只记日志，不影响操作本身"""
        try:
            await asyncio.wait_for(self.gateway.master(identity, "POST", "/api/ai/internal/audit",
                                                       body={"action": action, "target": target, "detail": detail}), 10)
        except Exception as exc:
            LOGGER.warning("写操作审计失败 %s: %s", action, type(exc).__name__)

    async def set_share(self, identity, sid, enabled):
        """开关会话分享，只有会话本人能改。

        开启生成分享码，已经在分享就返回原来的（重复点击、并发请求拿到同一个链接）；关闭清空分享码，旧链接立即失效，
        再开启是新码。不改 updated_at，不打乱会话列表的顺序；状态真的变了才记审计 ai.share / ai.unshare。
        """
        if not isinstance(enabled, bool):
            raise AIError("enabled 必须是 true 或 false")
        session = await self.store.session(sid, identity)
        if enabled:
            row = await self.store.one(
                "UPDATE kubedoor_ai_sessions SET share_code=$3,shared_at=now() WHERE id=$1::uuid AND username=$2 AND channel='web' "
                "AND share_code IS NULL RETURNING id,share_code,shared_at", sid, identity.username, token_urlsafe(16))
            if row:
                await self.audit(identity, "ai.share", session["title"], {"session_id": row["id"]})
            else:
                row = await self.store.one(
                    "SELECT id,share_code,shared_at FROM kubedoor_ai_sessions WHERE id=$1::uuid AND username=$2 AND channel='web' "
                    "AND share_code IS NOT NULL", sid, identity.username)
                if not row:
                    raise AIError("分享状态刚被修改，请刷新后重试", 409, "share_conflict")
        else:
            if await self.store.one(
                    "UPDATE kubedoor_ai_sessions SET share_code=NULL,shared_at=NULL WHERE id=$1::uuid AND username=$2 AND channel='web' "
                    "AND share_code IS NOT NULL RETURNING id", sid, identity.username):
                await self.audit(identity, "ai.unshare", session["title"], {"session_id": session["id"]})
            row = {"id": session["id"], "share_code": None, "shared_at": None}
        return {"id": row["id"], "shared": row["share_code"] is not None, "share_code": row["share_code"], "shared_at": row["shared_at"]}

    async def shared_session(self, identity, code):
        """分享页：任何登录用户凭分享码只读查看。匿名：不返回会话 id 和账号。

        问答正文都能看；工具调用的参数和结果只给对该消息所在集群至少只读的人，没有权限的清空并标 tools_hidden。
        MCP 调用建的会话，正文本身就是工具的参数和结果，一起清空。分享期间的新消息也能看到（实时，不是快照）。
        """
        if not isinstance(code, str) or not SHARE_CODE.fullmatch(code):
            raise AIError(SHARE_NOT_FOUND, 404, "share_not_found")
        session = await self.store.one(
            "SELECT id,title,shared_at,updated_at FROM kubedoor_ai_sessions WHERE share_code=$1 AND channel='web'", code)
        if not session:
            raise AIError(SHARE_NOT_FOUND, 404, "share_not_found")
        rows = await self.store.fetch(
            "SELECT m.id,m.role,m.content,m.scope,m.tools,m.memories,m.created_at,m.kind,r.origin FROM kubedoor_ai_messages m "
            "LEFT JOIN kubedoor_ai_runs r ON r.id=m.run_id WHERE m.session_id=$1::uuid AND m.replaced_at IS NULL "
            # 没交给 AI 的补充（排队中、未送达）不给看分享的人
            "AND (m.steer_state IS NULL OR m.steer_state='delivered') ORDER BY m.created_at,m.id", session["id"])
        active = await self.store.one(
            "SELECT status FROM kubedoor_ai_runs WHERE session_id=$1::uuid AND status IN ('running','waiting_approval') "
            "ORDER BY created_at DESC LIMIT 1", session["id"])
        messages = []
        for row in rows:
            origin = row.pop("origin", None)
            scope = row.get("scope")
            envs = (scope.get("envs") or [scope.get("env")]) if isinstance(scope, dict) else []
            readable = bool(envs) and all(isinstance(env, str) and env and identity.can_read(env) for env in envs)
            if not readable and (row.get("tools") or origin == "mcp"):
                row.update(tools=[], tools_hidden=True)
                if origin == "mcp":
                    row["content"] = ""
            messages.append(row)
        return {"title": session["title"], "shared_at": session["shared_at"], "updated_at": session["updated_at"],
                "active_run": {"status": active["status"]} if active else None, "messages": messages}

    # ---- 公网分享（Cloudflare Workers）：发布时的脱敏静态快照，和上面的站内实时分享是两套独立的链接 ----

    async def _public_share_config(self):
        row = await self.store.one("SELECT encrypted_config FROM kubedoor_ai_public_share_config WHERE singleton=true")
        if not row:
            return None
        raw = self.gateway.cipher.decrypt(CONFIG_AAD, bytes(row["encrypted_config"]))
        return PublicShareConfig.parse(raw)

    async def public_share_configured(self):
        """bootstrap 给所有登录用户带的开关：只说明能不能开启公网分享，不返回配置内容。"""
        try:
            return await self._public_share_config() is not None
        except Exception:
            # 配置损坏时不能拖垮 bootstrap；真正发布公网分享时仍会报出具体错误
            return False

    def _share_publisher(self, config):
        return CloudflareShare(config)

    async def _delete_public_value(self, config, code):
        publisher = self._share_publisher(config)
        try:
            await publisher.delete_value(code)
        finally:
            await publisher.close()

    async def public_share_config(self):
        """管理页的 Cloudflare 配置：不返回 API Token，只返回是否已设置。"""
        row = await self.store.one(
            "SELECT encrypted_config,updated_by,updated_at FROM kubedoor_ai_public_share_config WHERE singleton=true")
        if not row:
            return {"configured": False, **PublicShareConfig().public(), "updated_by": None, "updated_at": None}
        config = PublicShareConfig.parse(self.gateway.cipher.decrypt(CONFIG_AAD, bytes(row["encrypted_config"])))
        return {"configured": True, **config.public(), "updated_by": row["updated_by"], "updated_at": row["updated_at"]}

    async def save_public_share_config(self, identity, raw):
        """保存 Cloudflare 配置并部署 Worker；KV Namespace 留空时自动创建。"""
        identity.require_admin()
        current = await self._public_share_config()
        config = PublicShareConfig.parse(raw, current)
        publisher = self._share_publisher(config)
        warning = None
        try:
            config.kv_namespace_id = await publisher.ensure_namespace()
            await publisher.deploy()
            warning = await publisher.check_public_url()
        finally:
            await publisher.close()
        encrypted = self.gateway.cipher.encrypt(CONFIG_AAD, config.encrypted())
        await self.store.execute(
            "INSERT INTO kubedoor_ai_public_share_config(singleton,encrypted_config,updated_by) VALUES(true,$1,$2) "
            "ON CONFLICT(singleton) DO UPDATE SET encrypted_config=EXCLUDED.encrypted_config,"
            "updated_by=EXCLUDED.updated_by,updated_at=now()", encrypted, identity.username)
        await self.audit(identity, "ai.public_share_config.update", "AI 公网分享",
                         {"worker_name": config.worker_name, "public_base_url": config.public_base_url})
        result = await self.public_share_config()
        result["warning"] = warning
        return result

    async def test_public_share_config(self, identity, raw):
        identity.require_admin()
        config = PublicShareConfig.parse(raw, await self._public_share_config())
        publisher = self._share_publisher(config)
        try:
            return await publisher.verify()
        finally:
            await publisher.close()

    async def publish_public_share(self, identity, sid):
        """把当前会话发布成公网快照：本人操作；再次发布换新码，旧码从 Cloudflare 删除。"""
        session = await self.store.session(sid, identity)
        config = await self._public_share_config()
        if not config:
            raise AIError("管理员还没有配置 Cloudflare 公网分享（系统管理 → AI 公网分享）", 409, "public_share_unconfigured")
        rows = await self.store.fetch(
            "SELECT m.id,m.role,m.content,m.tools,m.created_at,m.kind,r.origin FROM kubedoor_ai_messages m "
            "LEFT JOIN kubedoor_ai_runs r ON r.id=m.run_id WHERE m.session_id=$1::uuid AND m.replaced_at IS NULL "
            "AND (m.steer_state IS NULL OR m.steer_state='delivered') ORDER BY m.created_at,m.id", sid)
        active = await self.store.one(
            "SELECT status FROM kubedoor_ai_runs WHERE session_id=$1::uuid AND status IN ('running','waiting_approval') "
            "ORDER BY created_at DESC LIMIT 1", sid)
        snapshot = build_public_snapshot(session, rows, active["status"] if active else None)
        page = render_public_share(snapshot)
        code = token_urlsafe(16)
        publisher = self._share_publisher(config)
        try:
            # 先删旧快照再写新快照：删不掉就报错并保留原链接，避免留下无法管理的旧链接
            previous = session.get("public_share_code")
            if previous:
                await publisher.delete_value(previous)
            await publisher.put_value(code, page)
        finally:
            await publisher.close()
        url = public_share_url(config.public_base_url, code)
        try:
            row = await self.store.one(
                "UPDATE kubedoor_ai_sessions SET public_share_code=$2,public_shared_at=now(),public_share_url=$3 "
                "WHERE id=$1::uuid AND username=$4 AND channel='web' RETURNING id,public_shared_at",
                sid, code, url, identity.username)
        except Exception:
            # 数据库没记上就收回刚写出去的快照，避免留下无法取消的公网链接
            try:
                await self._delete_public_value(config, code)
            except Exception:
                LOGGER.warning("收回公网分享快照失败 %s", code[:4], exc_info=True)
            raise
        if not row:
            try:
                await self._delete_public_value(config, code)
            except Exception:
                LOGGER.warning("收回公网分享快照失败 %s", code[:4], exc_info=True)
            raise AIError("会话不存在", 404, "not_found")
        await self.audit(identity, "ai.public_share.publish", session["title"],
                         {"session_id": sid, "message_count": snapshot["message_count"]})
        return {"id": sid, "public_shared": True, "public_share_code": code,
                "public_shared_at": row["public_shared_at"], "public_url": url,
                "message_count": snapshot["message_count"]}

    async def unpublish_public_share(self, identity, sid):
        """取消公网分享：先删 Cloudflare 上的快照，再清本地状态；删不掉就保留本地状态并报错。"""
        session = await self.store.session(sid, identity)
        code = session.get("public_share_code")
        if not code:
            return {"id": sid, "public_shared": False, "public_share_code": None,
                    "public_shared_at": None, "public_url": None}
        config = await self._public_share_config()
        if config:
            try:
                await self._delete_public_value(config, code)
            except AIError as exc:
                raise AIError(f"取消公网分享失败：{exc}", 502, "public_share_unpublish_failed") from None
        else:
            LOGGER.warning("公网分享配置已不存在，无法删除 Cloudflare 上的快照 %s", code[:4])
        if await self.store.one(
                "UPDATE kubedoor_ai_sessions SET public_share_code=NULL,public_shared_at=NULL,public_share_url=NULL "
                "WHERE id=$1::uuid AND username=$2 AND channel='web' RETURNING id", sid, identity.username):
            await self.audit(identity, "ai.public_share.unpublish", session["title"], {"session_id": sid})
        return {"id": sid, "public_shared": False, "public_share_code": None,
                "public_shared_at": None, "public_url": None}

    async def discard_public_share(self, identity, sid, session=None):
        """删除会话前清掉它在 Cloudflare 上的公网快照；清理失败就阻止删除，避免留下无法管理的公网链接。

        http 删除会话时已经读过会话详情，把那一行传进来，避免再查一次归属（test_session_performance 守着只查一次）。
        """
        session = session or await self.store.session(sid, identity)
        code = session.get("public_share_code")
        if not code:
            return
        config = await self._public_share_config()
        if not config:
            LOGGER.warning("公网分享配置已不存在，删除会话时无法清理快照 %s", code[:4])
            return
        try:
            await self._delete_public_value(config, code)
        except AIError:
            raise AIError("删除会话前清理公网分享失败，请先取消公网分享或稍后重试",
                          502, "public_share_cleanup_failed") from None

    async def soft_delete_session(self, identity, sid):
        """普通用户删除：只从自己的列表隐藏，分享立即失效，数据库保留；管理员全量视图仍可看到。"""
        session = await self.store.session(sid, identity)
        active = await self.store.one(
            "SELECT id FROM kubedoor_ai_runs WHERE session_id=$1::uuid AND status IN ('running','waiting_approval') "
            "ORDER BY created_at DESC LIMIT 1", sid)
        if active:
            await self.runtime.cancel(await self.store.run(active["id"], identity), identity)
        await self.discard_public_share(identity, sid, session)
        row = await self.store.one(
            "UPDATE kubedoor_ai_sessions SET deleted_at=now(),deleted_by=$2,share_code=NULL,shared_at=NULL,"
            "public_share_code=NULL,public_shared_at=NULL,public_share_url=NULL,updated_at=now() "
            "WHERE id=$1::uuid AND username=$2 AND deleted_at IS NULL RETURNING id,title", sid, identity.username)
        if not row:
            raise AIError("会话不存在", 404, "not_found")
        await self.audit(identity, "ai.session.hide", row["title"], {"session_id": sid})
        return {"id": sid, "deleted": True}

    async def purge_session(self, identity, sid):
        """系统管理员彻底删除：真实删除数据库行（级联消息/run/action/event）和 LangGraph thread。"""
        identity.require_admin()
        session = await self.store.session(sid, identity, include_deleted=True, admin=True)
        active = await self.store.one(
            "SELECT id FROM kubedoor_ai_runs WHERE session_id=$1::uuid AND status IN ('running','waiting_approval') "
            "ORDER BY created_at DESC LIMIT 1", sid)
        if active:
            run = await self.store.one("SELECT * FROM kubedoor_ai_runs WHERE id=$1::uuid", active["id"])
            await self.runtime.cancel(run, identity)
        await self.discard_public_share(identity, sid, session)
        await self.store.execute("DELETE FROM kubedoor_ai_sessions WHERE id=$1::uuid", sid)
        if hasattr(self.runtime.checkpointer, "adelete_thread"):
            await self.runtime.checkpointer.adelete_thread(sid)
        await self.audit(identity, "ai.session.purge", session["title"],
                         {"session_id": sid, "username": session["username"]})
        return {"success": True}

    async def session_tags(self, sid):
        return await self.store.fetch(
            "SELECT tag,source,confidence,created_at FROM kubedoor_ai_session_tags "
            "WHERE session_id=$1::uuid ORDER BY tag", sid)

    async def suggest_tags(self, sid):
        """按这次会话用过的工具给建议标签（source=rule），用户确认后才进指标。"""
        rows = await self.store.fetch(
            "SELECT tools FROM kubedoor_ai_messages WHERE session_id=$1::uuid AND replaced_at IS NULL AND tools IS NOT NULL", sid)
        names = set()
        for row in rows:
            for tool in row["tools"] or []:
                name = tool.get("name")
                if name:
                    names.add(name)
                argv = (tool.get("arguments") or {}).get("argv") or []
                text = " ".join(map(str, argv)).lower()
                if "virtualservice" in text:
                    names.add("virtualservice")
                if "ingress" in text:
                    names.add("ingress")
        suggested = set()
        for name in names:
            suggested |= TAG_RULES.get(name, set())
        suggested &= set(SESSION_TAGS)
        for tag in sorted(suggested):
            await self.store.execute(
                "INSERT INTO kubedoor_ai_session_tags(session_id,tag,source,confidence) VALUES($1::uuid,$2,'rule',0.6) "
                "ON CONFLICT (session_id,tag) DO NOTHING", sid, tag)
        return [row for row in await self.session_tags(sid) if row["source"] != "user"]

    async def set_tags(self, identity, sid, tags):
        await self.store.session(sid, identity)
        if not isinstance(tags, list) or any(not isinstance(tag, str) or tag not in SESSION_TAGS for tag in tags):
            raise AIError("tags 必须是允许的标签数组")
        tags = list(dict.fromkeys(tags))
        async with self.store.transaction() as tx:
            await tx.execute("DELETE FROM kubedoor_ai_session_tags WHERE session_id=$1::uuid AND source='user'", sid)
            for tag in tags:
                await tx.execute(
                    "INSERT INTO kubedoor_ai_session_tags(session_id,tag,source) VALUES($1::uuid,$2,'user') "
                    "ON CONFLICT (session_id,tag) DO UPDATE SET source='user'", sid, tag)
        return {"tags": await self.session_tags(sid)}

    async def set_feedback(self, identity, mid, rating, reason=None, comment=None):
        if type(rating) is not int or rating not in (1, -1):
            raise AIError("rating 必须是 1 或 -1")
        reason = (reason or "").strip() or None
        comment = (comment or "").strip() or None
        if reason is not None and reason not in FEEDBACK_REASONS:
            raise AIError("反馈原因无效")
        if comment is not None and len(comment) > 2000:
            raise AIError("备注最多 2000 个字符")
        message = await self.store.one(
            "SELECT m.id,m.session_id,m.role,s.username FROM kubedoor_ai_messages m "
            "JOIN kubedoor_ai_sessions s ON s.id=m.session_id WHERE m.id=$1::uuid AND s.deleted_at IS NULL", mid)
        if not message or message["username"] != identity.username or message["role"] != "assistant":
            raise AIError("消息不存在", 404, "not_found")
        return await self.store.one(
            "INSERT INTO kubedoor_ai_feedback(id,session_id,message_id,username,rating,reason,comment) "
            "VALUES($1::uuid,$2::uuid,$3::uuid,$4,$5,$6,$7) "
            "ON CONFLICT (message_id,username) DO UPDATE SET rating=EXCLUDED.rating,reason=EXCLUDED.reason,"
            "comment=EXCLUDED.comment,updated_at=now() RETURNING *",
            str(uuid.uuid4()), message["session_id"], mid, identity.username, rating, reason, comment)

    async def clear_feedback(self, identity, mid):
        message = await self.store.one(
            "SELECT m.id,m.session_id,s.username FROM kubedoor_ai_messages m "
            "JOIN kubedoor_ai_sessions s ON s.id=m.session_id WHERE m.id=$1::uuid AND s.deleted_at IS NULL", mid)
        if not message or message["username"] != identity.username:
            raise AIError("消息不存在", 404, "not_found")
        await self.store.execute(
            "DELETE FROM kubedoor_ai_feedback WHERE message_id=$1::uuid AND username=$2", mid, identity.username)
        return {"success": True}

    async def user_names(self, identity, usernames):
        """把用户名换成姓名（导出复盘包用）；master 不可用或旧版本时回退用户名。"""
        names = sorted({name for name in usernames if isinstance(name, str) and name})
        if not names:
            return {}
        now = time.monotonic()
        if now - self._user_names_at < 300 and all(name.lower() in self._user_names_cache for name in names):
            return {name: self._user_names_cache[name.lower()] for name in names}
        try:
            result = await self.gateway.master(
                identity, "GET", "/api/ai/internal/user-names",
                params={"usernames": ",".join(names)}, allow_failure=True)
        except Exception:
            result = None
        data = result.get("data") if isinstance(result, dict) else None
        if isinstance(data, dict):
            self._user_names_cache.update({str(key).lower(): str(value) for key, value in data.items()})
            self._user_names_at = now
        return {name: self._user_names_cache.get(name.lower(), name) for name in names}

    async def export_session(self, identity, sid, options=None):
        """单会话复盘包：会话 + 工具输出 + 模型思考 + 当时的提示词/Skills/工具目录 + Linter。本人或管理员可用。"""
        from .exporter import build_session_json, build_session_markdown
        from .linter import lint_session
        admin = bool(identity.is_admin)
        session = await self.store.session(sid, identity, include_deleted=admin, admin=admin)
        names = await self.user_names(identity, [session.get("username")])
        session = {**session, "display_name": names.get(session.get("username")) or session.get("username")}
        messages = await self.store.fetch(
            f"SELECT {MESSAGE_FIELDS} FROM kubedoor_ai_messages "
            f"WHERE session_id=$1::uuid AND replaced_at IS NULL AND {NOT_QUEUED} ORDER BY created_at,id", sid)
        runs = await self.store.fetch(
            "SELECT id,status,scope,skill_ids,usage,prompt_hash,created_at FROM kubedoor_ai_runs "
            "WHERE session_id=$1::uuid ORDER BY created_at", sid)
        prompt_hash = next((run["prompt_hash"] for run in reversed(runs) if run.get("prompt_hash")), None)
        snapshot = await self.store.one(
            "SELECT system_prompt,tool_catalog,skills FROM kubedoor_ai_prompt_snapshots WHERE hash=$1", prompt_hash
        ) if prompt_hash else None
        opts = dict(options or {})
        fmt = str(opts.get("format") or "md").lower()
        if fmt not in ("md", "json"):
            raise AIError("format 只支持 md 或 json", 400, "invalid_request")
        opts.setdefault("exported_at", beijing_now().isoformat())
        if str(opts.get("range") or "all") == "recent":
            try:
                rounds = max(1, min(50, int(opts.get("rounds") or 5)))
            except (TypeError, ValueError):
                rounds = 5
            # 执行中补充属于它所在的那一轮，不单独算一轮
            user_indexes = [index for index, message in enumerate(messages)
                            if message.get("role") == "user" and message.get("kind") != "steer"]
            if user_indexes:
                messages = messages[user_indexes[-rounds] if len(user_indexes) >= rounds else 0:]
        lints = lint_session(messages)
        if opts.get("include"):
            include = str(opts.get("include")).split(",")
            opts["include"] = {key: key in include for key in ("tools", "prompt", "skills", "catalog", "reasoning")}
        else:
            opts.pop("include", None)
        exported = (redact(session), redact(messages), redact(runs))
        if fmt == "json":
            content = build_session_json(*exported, prompt_snapshot=snapshot, lints=redact(lints), options=opts)
            media_type = "application/json; charset=utf-8"
        else:
            content = build_session_markdown(*exported, prompt_snapshot=snapshot, lints=redact(lints), options=opts)
            media_type = "text/markdown; charset=utf-8"
        # Content-Disposition 头只能放 Latin-1/ASCII，文件名用 ASCII；中文标题在正文里
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", session.get("title") or "").strip("-")[:60] or "session"
        await self.audit(identity, "ai.export", session["title"], {"session_id": sid, "format": fmt})
        return {"filename": f"kubedoor-ai-{safe}-{beijing_now():%Y%m%d}.{fmt}",
                "content": content, "media_type": media_type}

    async def export_sessions(self, identity, body):
        """多会话复盘包（ZIP）：索引 + 每个会话一份 Markdown + Linter。"""
        from .exporter import build_index_markdown, build_session_markdown, build_zip
        from .linter import lint_session
        data = body if isinstance(body, dict) else {}
        ids = data.get("session_ids") or []
        filters = data.get("filters") if isinstance(data.get("filters"), dict) else {}
        admin = bool(identity.is_admin)
        if ids:
            if not isinstance(ids, list) or not 1 <= len(ids) <= 50:
                raise AIError("一次最多导出 50 个会话")
            rows = []
            for sid in ids:
                rows.append(await self.store.session(sid, identity, include_deleted=admin, admin=admin))
        else:
            rows = await self.list_sessions(identity, all=admin, tag=filters.get("tag") or None,
                                            origin=filters.get("origin") or "chat")
            rows = rows[:50]
        if not rows:
            raise AIError("没有可导出的会话", 404, "not_found")
        names = await self.user_names(identity, [row.get("username") for row in rows])
        files, index_rows, lints_by_session = {}, [], {}
        for session in rows:
            session = {**session, "display_name": names.get(session.get("username")) or session.get("username")}
            messages = await self.store.fetch(
                f"SELECT {MESSAGE_FIELDS} FROM kubedoor_ai_messages "
                f"WHERE session_id=$1::uuid AND replaced_at IS NULL AND {NOT_QUEUED} ORDER BY created_at,id", session["id"])
            runs = await self.store.fetch(
                "SELECT id,status,scope,skill_ids,usage,prompt_hash,created_at FROM kubedoor_ai_runs "
                "WHERE session_id=$1::uuid ORDER BY created_at", session["id"])
            prompt_hash = next((run["prompt_hash"] for run in reversed(runs) if run.get("prompt_hash")), None)
            snapshot = await self.store.one(
                "SELECT system_prompt,tool_catalog,skills FROM kubedoor_ai_prompt_snapshots WHERE hash=$1",
                prompt_hash) if prompt_hash else None
            lints = lint_session(messages)
            lints_by_session[session["id"]] = lints
            files[f"sessions/{session['id']}.md"] = build_session_markdown(
                redact(session), redact(messages), redact(runs), prompt_snapshot=snapshot,
                lints=redact(lints), options={"include": {"tools": True, "prompt": True, "skills": True,
                                                          "catalog": True, "reasoning": True}})
            latest_scope = next((run.get("scope") or {} for run in reversed(runs) if run.get("scope")), {})
            index_rows.append({**session, "cluster": "、".join(latest_scope.get("envs") or []) or latest_scope.get("env"),
                               "tags": await self.session_tags(session["id"]),
                               "turns": sum(1 for message in messages if message["role"] == "user" and message.get("kind") != "steer"),
                               "tool_calls": sum(len(message.get("tools") or []) for message in messages),
                               "prompt_hash": prompt_hash})
        files["index.md"] = build_index_markdown(index_rows, lints_by_session)
        files["README.md"] = (
            "# KubeDoor AI 多会话复盘包\n\n"
            "先读 `index.md` 看会话清单和聚合问题，再按需打开 `sessions/<id>.md`。"
            "每个会话文件的第 0 节是给编码 Agent 的分析任务说明。\n")
        content = build_zip(files)
        await self.audit(identity, "ai.export_bulk", f"{len(rows)} 个会话", {"count": len(rows)})
        return {"filename": f"kubedoor-ai-sessions-{beijing_now():%Y%m%d}.zip", "content": content}

    async def run_statuses(self, identity, run_ids):
        identity.require_admin()
        if not isinstance(run_ids, list) or not 1 <= len(run_ids) <= 10:
            raise AIError("每次可查询 1 至 10 个任务的状态")
        try:
            ids = [uuid.UUID(item) for item in run_ids if isinstance(item, str)]
        except ValueError:
            raise AIError("任务 ID 无效") from None
        if len(ids) != len(run_ids):
            raise AIError("任务 ID 无效")
        return await self.store.fetch("""
            SELECT r.id AS run_id, r.status, left(r.error, 300) AS error, reply.snippet
            FROM kubedoor_ai_runs r
            JOIN kubedoor_ai_sessions s ON s.id=r.session_id AND s.channel='web'
            LEFT JOIN LATERAL (
                SELECT left(m.content, 160) AS snippet FROM kubedoor_ai_messages m
                WHERE m.session_id=r.session_id AND m.run_id=r.id
                    AND m.role='assistant' AND m.replaced_at IS NULL
                ORDER BY m.created_at DESC LIMIT 1
            ) reply ON r.status IN ('completed','failed','cancelled')
            WHERE r.id=ANY($1::uuid[]) AND r.username=$2
        """, ids, identity.username)

    async def decision(self, identity, rid, body):
        run = await self.store.run(rid, identity)
        decision, action_id = body.get("decision"), body.get("action_id")
        if decision not in ("approve", "reject") or not action_id:
            raise AIError("请提供 action_id 和 approve/reject")
        action = await self.store.one("SELECT * FROM kubedoor_ai_actions WHERE id=$1::uuid AND run_id=$2::uuid", action_id, rid)
        if not action:
            raise AIError("批准操作不存在", 404, "not_found")
        # 批准：按动作记下的 ops 用当前身份复核权限（网页、企微一样；用户自己接入的 MCP 和集群权限无关）。
        # 拒绝只要求是提问人本人，store.run 已经按用户名匹配
        env = action_env(run["scope"], action)
        if decision == "approve":
            if run["scope"].get("envs"):
                identity.require_admin()
            await self.gateway.recheck(identity, env, action, origin=run["origin"])
        if action["state"] != "pending":
            return {"run_id": rid, "status": run["status"], "action_status": action["state"]}
        if run["status"] != "waiting_approval" or run["cancel_requested"]:
            raise AIError("任务没有等待批准或已经停止", 409, "not_pending")
        valid = await self.store.one("SELECT id FROM kubedoor_ai_actions WHERE id=$1::uuid AND expires_at>now()", action_id)
        if not valid:
            raise AIError("批准已过期，请停止本轮后重新生成操作", 409, "approval_expired")
        # 数据查询、tccli、脚本的 direct 不用 kubeconfig；其余 direct 操作批准前确认 kubeconfig 没变
        if (action["source"] == "direct" and action["operation"] not in DATA_OPERATIONS
                and not is_local_direct(action["operation"], action["arguments"])):
            connection = await self.store.connection(env)
            if not connection or connection["revision"] != action["connection_revision"] or self.gateway.connection_fingerprint(connection) != action["preview"].get("credential_fingerprint"):
                raise AIError("kubeconfig 已变更，请重新生成操作", 409, "connection_changed")
        if action["source"] == "mcp" and decision == "approve":
            problem = await self.gateway.mcp.frozen_problem(identity, action["preview"])
            if problem:
                raise AIError(problem + "；可以拒绝或停止本轮", 409, "mcp_changed")
        if run["origin"] == "mcp":
            if decision == "approve":
                # 执行后的回读核验等网关自己发起的 K8S 调用按来源能力选通道（Agent 优先），和网页对话恢复时一样先取一次
                run["capabilities"] = self.capabilities(await self.ensure_env(identity, run["scope"]["env"]))
            changed = await self.store.one("UPDATE kubedoor_ai_actions SET state=$2 WHERE id=$1::uuid AND state='pending' RETURNING id", action_id, "approved" if decision == "approve" else "rejected")
            if not changed:
                return {"run_id": rid, "status": run["status"]}
            await self.store.status(rid, "running")
            ctx = RunContext(run, identity)
            self.runtime.contexts[rid] = ctx
            task = asyncio.create_task(self.finish_mcp(ctx, action, decision))
            self.runtime.tasks[rid] = task
            task.add_done_callback(lambda _: self.runtime.tasks.pop(rid, None))
        else:
            provider = self.provider(body.get("provider"))
            if not action.get("interrupt_id"):
                raise AIError("批准点尚未写入，请稍后重试", 409, "checkpoint_pending")
            if rid in self.runtime.tasks:
                raise AIError("任务正在恢复，请稍后重试", 409, "run_active")
            run.update(await self.scope_context(identity, run["scope"]))
            # 从库里读回的 run 没有 _effective_skill_ids：按 skill_ids 补上，恢复的这一轮和提问时看到同一份 Skills
            with_effective_skills(run)
            self.runtime.start(run, identity, provider, resume={action["interrupt_id"]: {"decision": decision, "action_id": action_id}})
        return {"run_id": rid, "status": "running"}

    async def finish_mcp(self, ctx, action, decision):
        run, status = ctx.run, "completed"
        try:
            if decision == "approve":
                result = await self.gateway.dispatch(ctx, action)
            else:
                result = {"success": False, "error": {"code": "rejected", "message": "用户拒绝了该操作"}}
                await self.store.execute("UPDATE kubedoor_ai_actions SET result=$2 WHERE id=$1::uuid", action["id"], result)
        except asyncio.CancelledError:
            status = "cancelled"
            result = {"success": False, "error": {"code": "cancelled", "message": "任务已停止，已提交的修改请查询实际状态"}}
        except Exception as exc:
            status = "failed"
            result = {"success": False, "error": {"code": getattr(exc, "code", "tool_failed"), "message": str(exc) if isinstance(exc, AIError) else "工具执行失败，请核验实际状态"}}
        finally:
            await self.gateway.close_context(ctx)
            self.runtime.contexts.pop(run["id"], None)
        tools = redact_tool_rows(await self.store.fetch(UNASSIGNED_ACTIONS, run["id"]))
        # 正文一句话，参数和结果在工具卡片里
        if decision != "approve":
            content = "已拒绝，操作没有执行。"
        elif status == "cancelled":
            content = "已停止。已经提交的修改请查询实际状态。"
        else:
            content = "已批准并执行：" + mcp_result_text(result)
        saved = await self.store.message(run, "assistant", content, tools)
        await self.store.event(run["id"], "message", saved)
        await self.store.status(run["id"], status)
        await self.store.event(run["id"], "done", {"status": status})

    async def parse_connection(self, content, context=None):
        from kubedoor_tools import parse_kubeconfig
        if not isinstance(content, str) or not content or len(content.encode()) > 2 * 1024 * 1024:
            raise AIError("kubeconfig 不能为空，最大 2 MiB")
        try:
            return parse_kubeconfig(content, context)
        except Exception as exc:
            raise AIError(f"kubeconfig 无效：{type(exc).__name__}") from None

    async def test_connection(self, identity, env, body):
        from kubedoor_tools import KubernetesExecutor
        identity.require_admin()
        await self.ensure_env(identity, env)
        if body.get("content") is not None:
            parsed = await self.parse_connection(body["content"], body.get("context"))
            config, context = parsed.get("config"), parsed.get("context")
            if not config or not context:
                raise AIError("请选择 kubeconfig context")
        else:
            row = await self.store.connection(env)
            if not row:
                raise AIError("尚未配置 kubeconfig", 404, "connection_missing")
            config = self.gateway.cipher.decrypt(env, bytes(row["encrypted_config"]))
            context = body.get("context") or row["context"]
        executor = KubernetesExecutor(config, context)
        try:
            result = await executor.test_connection()
            return result, config, context
        finally:
            await executor.close()

    async def resources(self, identity, query):
        env, kind = query.get("env"), query.get("kind")
        if not env or kind not in ("namespaces", "deployments", "pods"):
            raise AIError("资源查询需要 env 与 namespaces/deployments/pods 类型")
        ns = query.get("namespace") or None
        deployment_name = query.get("deployment") or None
        if kind == "deployments" and not ns:
            raise AIError("Deployment 菜单需要先选择具体命名空间")
        if kind == "pods" and (not ns or not deployment_name):
            raise AIError("Pod 菜单需要先选择具体命名空间和 Deployment")
        scope = normalize_scope({"env": env, "namespace": ns,
                                 "deployment": {"namespace": query.get("deployment_namespace") or ns, "name": deployment_name} if kind == "pods" else None})
        cluster = await self.ensure_env(identity, env)
        ctx = RunContext({"scope": scope}, identity)
        try:
            # 和工具调用一样 Agent 优先；配置了 kubeconfig 时另一条做备用：主通道失败就换它再试，后面的查询也直接用它
            agent_ready = bool(cluster.get("online") and cluster.get("ai_tools"))
            configured = bool(await self.store.connection(env))
            sources = (["agent", "direct"] if agent_ready else ["direct", "agent"]) if configured else ["agent"]

            async def read(path, params=None):
                nonlocal sources
                action = {"source": sources[0], "operation": "api", "arguments": {"method": "GET", "path": path, "query": params or {}}, "call_id": "resources:" + uuid.uuid4().hex, "read_only": True}
                while True:
                    action["source"] = sources[0]
                    fallback = len(sources) > 1
                    try:
                        result = await self.gateway.execute_action(ctx, action)
                    except Exception:
                        if not fallback:
                            raise
                        result = None
                    if fallback and (not isinstance(result, dict) or result.get("success") is False):
                        sources = sources[1:]
                        continue
                    break
                if not isinstance(result, dict):
                    raise AIError("资源查询返回了无效的执行器结果", 502, "resource_response_invalid")
                if result.get("success") is False:
                    raise AIError("资源查询失败，请检查所选连接", 502, "resource_query_failed")
                data = result.get("data", result)
                if not isinstance(data, dict):
                    raise AIError("资源查询返回了无效的 Kubernetes 对象结构", 502, "resource_response_invalid")
                if data.get("omitted"):
                    raise AIError("资源响应超出大小限制，请缩小查询范围后重试", 502, "resource_list_truncated")
                return data

            params = {"limit": "100"}
            if kind == "namespaces":
                path = "/api/v1/namespaces"
            elif kind == "deployments":
                path = f"/apis/apps/v1/namespaces/{quote(ns, safe='')}/deployments"
            else:
                deployment = await read(f"/apis/apps/v1/namespaces/{quote(ns, safe='')}/deployments/{quote(deployment_name, safe='')}")
                selector = deployment.get("spec", {}).get("selector", {})
                labels = [f"{k}={v}" for k, v in selector.get("matchLabels", {}).items()]
                for expression in selector.get("matchExpressions", []):
                    key, op, values = expression["key"], expression["operator"], expression.get("values", [])
                    labels.append(f"{key} {op.lower()} ({','.join(values)})" if op in ("In", "NotIn") else key if op == "Exists" else f"!{key}")
                if not labels:
                    raise AIError("Deployment 返回了空资源选择器，不能确定其 Pod", 502, "resource_response_invalid")
                params["labelSelector"] = ",".join(labels)
                path = f"/api/v1/namespaces/{quote(ns, safe='')}/pods"
            items, truncated = [], False
            while True:
                data = await read(path, params)
                if not isinstance(data.get("items"), list):
                    raise AIError("Kubernetes 列表响应缺少 items，请检查执行器返回结果", 502, "resource_response_invalid")
                for resource in data.get("items", []):
                    metadata = resource.get("metadata", {})
                    item = {"name": metadata.get("name", "")}
                    if metadata.get("namespace"):
                        item["namespace"] = metadata["namespace"]
                    items.append(item)
                continuation = data.get("metadata", {}).get("continue")
                if not continuation:
                    break
                if len(items) >= 50000:
                    truncated = True
                    break
                params["continue"] = continuation
            return {"items": sorted(items, key=lambda r: (r.get("namespace", ""), r["name"])), "truncated": truncated, "source": sources[0]}
        finally:
            await self.gateway.close_context(ctx)

    @staticmethod
    def _mcp_failure_reason(exc):
        return str(exc) if isinstance(exc, AIError) else "工具执行失败，请核验实际状态"

    async def _mcp_reply(self, run, operation, source, arguments, result, status, error=None):
        """MCP 调用的返回消息：正文一句话，工具卡片是本任务的动作记录（参数、结果可展开）；
        没有动作记录时（例如参数没通过、预览阶段就返回）合成一张。写完改任务状态。"""
        tools = await self.store.fetch(UNASSIGNED_ACTIONS, run["id"])
        if not tools:
            failed = status != "completed" or (isinstance(result, dict) and result.get("success") is False)
            tools = [{"action_id": f"mcp:{run['id']}", "name": operation, "source": source,
                      "state": "failed" if failed else "succeeded",
                      "arguments": redact(redact_tool_arguments(operation, arguments)), "result": result}]
        saved = await self.store.message(run, "assistant", mcp_result_text(result), tools)
        await self.store.event(run["id"], "message", saved)
        await self.store.status(run["id"], status, error)
        await self.store.event(run["id"], "done", {"status": status})

    async def mcp_call(self, identity, operation, arguments, scope, source="auto"):
        """外部 MCP 客户端调用 kubedoor_tool：每次调用建一个 MCP 会话（sessions.origin=mcp，网页默认不列出，
        勾选「查看 MCP 请求」才看）。不管结果如何都写一条返回：成功、失败原因；要批准的由批准 / 拒绝
        （finish_mcp）或停止（Runtime.cancel）补写。以前只有成功写结果，其余情况网页上只看得到请求。"""
        session = await self.new_session(identity, f"MCP · {operation}", origin="mcp")
        request = json.dumps({"operation": operation, "source": source, "arguments": redact(redact_tool_arguments(operation, arguments))}, ensure_ascii=False)
        try:
            run, _ = await self.new_run(identity, session["id"], scope, origin="mcp")
        except Exception as exc:
            # 建任务前就失败（对集群没有权限、集群未登记等）：照样留下请求和失败原因，不留空会话
            orphan = {"session_id": session["id"], "id": None, "scope": scope}
            await self.store.message(orphan, "user", request)
            await self.store.message(orphan, "assistant", f"调用失败：{self._mcp_failure_reason(exc)}")
            raise
        await self.store.message(run, "user", request)
        ctx = RunContext(run, identity)
        try:
            result = await self.gateway.invoke(ctx, operation, arguments, source, mcp=True)
            await self._mcp_reply(run, operation, source, arguments, result, "completed")
            return result
        except PendingAction as pending:
            await self.store.event(run["id"], "approval", pending.action)
            await self.store.status(run["id"], "waiting_approval")
            return {"success": False, "pending": True, "action_id": pending.action["action_id"], "run_id": run["id"], "session_id": session["id"], "preview": pending.action,
                    "browserlink": f"/#/monit/overview?ai_session={session['id']}&ai_run={run['id']}"}
        except Exception as exc:
            reason = self._mcp_failure_reason(exc)
            failed = {"success": False, "error": {"code": getattr(exc, "code", "tool_failed"), "message": reason}}
            await self._mcp_reply(run, operation, source, arguments, failed, "failed", reason)
            raise
        finally:
            await self.gateway.close_context(ctx)

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.runtime.close()
        await self.gateway.close()
        if self.stack:
            await self.stack.aclose()
        await self.store.close()
