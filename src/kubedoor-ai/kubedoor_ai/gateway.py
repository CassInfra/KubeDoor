from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime
from urllib.parse import unquote

import httpx
from langgraph.types import interrupt

from .domain import AIError, CredentialCipher, Identity, beijing_now, redact, redact_tool_arguments, utc_now
from .exporter import result_size, truncate_result
from .catalogue import (CODE_LOCAL, EXTRA_CATALOG, EXTRA_SCHEMAS, LOG_OPERATIONS, SERVICE_TARGET, TRACE_OPERATIONS, build_request,
                        validate_arguments)
from .code import CodeCache, CodeError
from .control import (OUTSIDE_ADMISSION, PLANNED, STEP_NAMES, build_plan, changed_fields, check_target, control_drift,
                      deployment_edits, deployment_path, main_step, rejection, snapshot, verify)
from .user_mcp import McpServers, frozen_fingerprint, needs_approval
from . import permissions, runtime_config

LOGGER = logging.getLogger(__name__)

# Logical operations are a closed catalogue: the model cannot choose URLs or
# forward credentials. The shared Istio template/import routes are excluded.
CATALOG = {
    "resource_inventory": ("GET", "/api/db/res/list", "stored", True),
    "resource_history": ("GET", "/api/db/res/collection", "historical", True),
    "deployment_metrics": ("GET", "/api/prom_query", "metrics", True),
    "namespaces": ("GET", "/api/agent/namespaces", "live", True),
    "pods": ("GET", "/api/get_dpm_pods", "live", True),
    "events": ("GET", "/api/events", "live", True),
    "nodes": ("GET", "/api/nodes", "live", True),
    "services": ("GET", "/api/agent/services", "live", True),
    "configmaps": ("GET", "/api/agent/configmaps", "live", True),
    "ingresses": ("GET", "/api/agent/ingresses", "live", True),
    "statefulsets": ("GET", "/api/agent/statefulsets", "live", True),
    "daemonsets": ("GET", "/api/agent/daemonsets", "live", True),
    "jvm_configs": ("GET", "/api/agent/jvm/configs", "live", True),
    "metrics": ("POST", "/api/ai/internal/metrics", "metrics", True),
    "restart_deployment": ("POST", "/api/restart", "live", False),
    "scale_deployment": ("POST", "/api/scale", "live", False),
    "schedule_deployment_restart": ("POST", "/api/cron", "live", False),
    "cron_deployment_restart": ("POST", "/api/cron", "live", False),
    "schedule_deployment_scale": ("POST", "/api/cron", "live", False),
    "cron_deployment_scale": ("POST", "/api/cron", "live", False),
    "update_deployment_image": ("POST", "/api/update-image", "live", False),
    "delete_pod": ("GET", "/api/pod/delete_pod", "live", False),
    "isolate_pod": ("POST", "/api/pod/modify_pod", "live", False),
    "jvm_mem": ("GET", "/api/pod/auto_jvm_mem", "live", False),
    "jvm_dump": ("GET", "/api/pod/auto_dump", "live", False),
    "jvm_jstack": ("GET", "/api/pod/auto_jstack", "live", False),
    "jvm_jfr": ("GET", "/api/pod/auto_jfr", "live", False),
    **EXTRA_CATALOG,
}

DEPLOYMENT_SCHEDULES = {
    "schedule_deployment_restart": ("restart", "once"),
    "cron_deployment_restart": ("restart", "cron"),
    "schedule_deployment_scale": ("scale", "once"),
    "cron_deployment_scale": ("scale", "cron"),
}
DEPLOYMENT_CHANGES = {"restart_deployment", "scale_deployment", *DEPLOYMENT_SCHEDULES}
# 取「权限与审批」配置的超时（秒）：master 卡住时不能一直挂着工具调用
POLICY_FETCH_TIMEOUT = 10
# 取通用配置（GET /api/internal/settings）的超时（秒）
SETTINGS_FETCH_TIMEOUT = 10
# 源码缓存的定时清理间隔（秒）；每次下载完也会清理一次
CODE_CLEANUP_INTERVAL = 3600
# 数据查询从 kubedoor-ai 本地发起（source=direct）时的整体超时（秒）；参数里的 timeout 是连接、读写各自的
DATA_QUERY_TIMEOUT = 120
DIRECT_DATA_HINT = ("这次查询从 KubeDoor 控制端发起（source=direct）。业务库通常只有业务集群里能连上；连不上时请升级该集群的 "
                    "agent，再用 source=agent 查询。")
# direct 查询连不上、超时（kubedoor-tools 的错误码）时加上面的提示；参数、语法错误不加，免得误导
DIRECT_NETWORK_ERRORS = frozenset({"connect_failed", "timeout"})
# 占位符换出来的原文至少这么长才追加进 ctx.secrets。dispatch 按子串把结果里出现的原文全部打码，太短的（密码是 root
# 时结果里所有的 root）会把结果打得没法看；取舍是：短密码出现在结果里普通的列、字段里不打码，名字像密码的列和
# 字段 kubedoor-tools 照样打码
MIN_RESULT_SECRET_LENGTH = 6
# 只读工具结果进入模型前的硬上限；超过后结构化裁剪，避免 5000 行日志 / 全集群 Pod 列表挤爆上下文
MAX_RESULT_CHARS = 128 * 1024
RESULT_TOO_LARGE_HINT = "结果过大，已截断；请加过滤条件（namespace、pod、since、grep）或缩小返回字段"
_CAP_OVERHEAD = 256
SECRET_HOST_MISMATCH = ("连接地址 {host} 没有出现在服务 {service} 的运行配置里，配置里的密码只能用来连接这个服务自己配置的"
                        "地址。请把 host / url 按运行配置里写的原样填（IP 和域名不能互换）；Redis 集群的其他节点、哨兵模式的"
                        "主节点由工具自动跳转，不用手动换地址。")


def validate_deployment_change(operation: str, args: dict):
    if operation not in DEPLOYMENT_CHANGES:
        return
    if any(args.get(key) for key in ("pod", "statefulset", "daemonset")) or str(args.get("resource_type", "deployment")).lower() != "deployment":
        raise AIError("此接口仅操作 Deployment；不能用于 Pod、StatefulSet 或 DaemonSet")
    if not all(isinstance(args.get(key), str) and args[key].strip() for key in ("namespace", "deployment")):
        raise AIError("Deployment 操作需要 namespace 和 deployment")
    if operation == "scale_deployment" or DEPLOYMENT_SCHEDULES.get(operation, (None,))[0] == "scale":
        if type(args.get("replicas")) is not int or args["replicas"] < 0:
            raise AIError("replicas 必须为非负整数")
        if args.get("mode", "persistent") not in ("persistent", "temporary"):
            raise AIError("mode 必须为 persistent（永久）或 temporary（临时）")
    if "scheduler" in args and type(args["scheduler"]) is not bool:
        raise AIError("scheduler 必须为布尔值")
    nodes = args.get("node_scheduler", [])
    if not isinstance(nodes, list) or any(not isinstance(node, str) or not node.strip() for node in nodes):
        raise AIError("node_scheduler 必须为节点名称数组")
    if nodes and not args.get("scheduler"):
        raise AIError("指定 node_scheduler 时必须启用 scheduler")
    if operation not in DEPLOYMENT_SCHEDULES:
        return
    _, trigger = DEPLOYMENT_SCHEDULES[operation]
    if trigger == "once":
        raw = args.get("run_at")
        if not isinstance(raw, str):
            raise AIError("定时执行需要 run_at（YYYY-MM-DDTHH:mm，北京时间）")
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            raise AIError("run_at 必须为有效的日期时间 YYYY-MM-DDTHH:mm") from None
        if parsed.tzinfo is not None or parsed.second or parsed.microsecond or not re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::00)?", raw):
            raise AIError("定时任务按北京时间（Asia/Shanghai）执行，run_at 精确到分钟；不支持时区偏移或秒数")
        # /api/cron puts month/day/hour/minute into a CronJob whose
        # spec.timeZone is Asia/Shanghai, then deletes it after the first run.
        # Its year field is not enforced, so only accept the year of the next
        # occurrence in Beijing time; do not silently turn a requested
        # far-future date into this year's job.
        now = beijing_now().replace(tzinfo=None)
        next_year = None
        for year in range(now.year, now.year + 5):
            try:
                occurrence = parsed.replace(year=year)
            except ValueError:
                continue
            if occurrence > now:
                next_year = year
                break
        if parsed.year != next_year:
            raise AIError("现有单次定时接口只在该月日时分（北京时间）的下一次到达执行，不能指定已过去或更远年份的日期；请调整日期或使用支持该需求的通用 K8S 工具")
        if args.get("cron"):
            raise AIError("定时执行使用 run_at；周期执行请使用 cron_deployment_restart/scale")
    else:
        cron = args.get("cron")
        macros = {"@yearly", "@annually", "@monthly", "@weekly", "@daily", "@midnight", "@hourly"}
        if not isinstance(cron, str) or not (cron in macros or len(cron.split()) == 5 and re.fullmatch(r"[\w\s*,/?\-]+", cron, re.ASCII)):
            raise AIError("cron 必须为五段 Cron 表达式，例如 0 2 * * *，或 @daily 等标准宏")
        if args.get("run_at"):
            raise AIError("周期执行使用 cron；单次定时请使用 schedule_deployment_restart/scale")


def deployment_request(operation: str, args: dict, env: str):
    validate_deployment_change(operation, args)
    query = {"env": env}
    if args.get("scheduler"):
        query["scheduler"] = "true"
    item = {"namespace": args["namespace"], "deployment_name": args["deployment"]}
    scheduled = operation in DEPLOYMENT_SCHEDULES
    action_type = DEPLOYMENT_SCHEDULES[operation][0] if scheduled else "scale" if operation == "scale_deployment" else "restart"
    if action_type == "scale":
        item["num"] = args["replicas"]
    service = {"deployment_list": [item], "node_scheduler": copy.deepcopy(args.get("node_scheduler", []))}
    if not scheduled:
        return query, service
    _, trigger = DEPLOYMENT_SCHEDULES[operation]
    when = datetime.fromisoformat(args["run_at"]) if trigger == "once" else None
    body = {"type": action_type, "service": service,
            "time": [when.year, when.month, when.day, when.hour, when.minute] if when else "",
            "cron": args["cron"].strip() if trigger == "cron" else ""}
    return query, body


def tool_catalog() -> list[dict]:
    schemas = {
        "resource_inventory": ([], {"namespace": "string", "deployment": "string"}, "已入库 CPU/内存 requests/limits 与四个 JVM 字节参数；null 表示未采集，update 为采集时间"),
        "resource_history": (["date"], {"date": "YYYY-MM-DD"}, "指定日期的集群每日高峰历史快照"),
        "deployment_metrics": ([], {"namespace": "string"}, "Prometheus/VictoriaMetrics 工作负载资源指标"),
        "pods": (["namespace", "deployment"], {"namespace": "string", "deployment": "string"}, "Deployment 的 Pod 明细（含 container_started_at、container_age_seconds、last_terminated_at、last_terminated_age_seconds、last_exit_code、restart_count）；restart_count 是累计次数，不等于正在重启，判断当前是否异常要看 container_age_seconds / last_terminated_age_seconds 和 ready；全部或多命名空间 Pod 使用 pod_list"),
        "events": ([], {"namespace": "string"}, "K8S 事件，空命名空间为全部"),
        "metrics": (["query"], {"query": "MetricsQL/PromQL string", "start": "RFC3339 or UNIX seconds", "end": "RFC3339 or UNIX seconds", "step": "positive seconds"}, "即时查询；start/end 同时传为范围查询；服务器强制集群标签过滤"),
        "ingresses": ([], {"namespace": "string"}, "K8S Ingress 列表摘要（名称、IngressClass、TLS Secret、hosts）；不含 Istio VirtualService，集群用 Istio 时不能靠它判断入口"),
        "scale_deployment": (["namespace", "deployment", "replicas"], {"namespace": "string", "deployment": "string", "replicas": "nonnegative integer", "mode": "persistent（默认，永久）/temporary（临时）", "scheduler": "boolean optional", "node_scheduler": "string[] optional; requires scheduler=true"}, "Deployment 立即扩缩容。网关按花折资源管控状态执行：受管控时 persistent 同时写入管控副本数（以后每次发布都按它），temporary 只临时扩缩（下次发布或重启恢复管控值）；不受管控时直接改副本数。定时一次用 schedule_deployment_scale，周期执行用 cron_deployment_scale"),
        "restart_deployment": (["namespace", "deployment"], {"namespace": "string", "deployment": "string", "scheduler": "boolean optional", "node_scheduler": "string[] optional"}, "立即滚动重启 Deployment；指定日期执行用 schedule_deployment_restart，每日等重复执行用 cron_deployment_restart"),
        "update_deployment_image": (["namespace", "deployment", "image_tag"], {"namespace": "string", "deployment": "string", "image_tag": "string"}, "更新镜像标签，按权限与审批策略执行"),
        "script": (["language", "code"], {"language": "python|bash", "code": "string 1..65536", "files": "map basename:text, <=100 个、合计 <=10MiB", "stdin": "string <=10MiB", "timeout": "seconds 1..600, 默认 120", "output_limit": "bytes 1024..4194304, 默认 262144", "filter": "jq expression <=2048", "save_as": "basename <=128"}, "在 KubeDoor 自己的容器里运行 Python / Bash 脚本：files 写进本次会话的工作区，save_as 落盘原始 stdout，filter 用 jq 裁剪；固定 source=direct，退出码非 0 是结果的一部分"),
    }
    schemas.update(EXTRA_SCHEMAS)
    for name, (action_type, trigger) in DEPLOYMENT_SCHEDULES.items():
        required = ["namespace", "deployment", "run_at" if trigger == "once" else "cron"]
        arguments = {"namespace": "string", "deployment": "string (Deployment name only)",
                     "run_at" if trigger == "once" else "cron": "YYYY-MM-DDTHH:mm，北京时间（Asia/Shanghai），分钟精度、无时区偏移；仅该月日时分的下一次到达执行，原接口不强制年份" if trigger == "once" else "5-field Cron，按北京时间, e.g. 0 2 * * * = 每天北京时间 02:00；或 @daily 等标准宏"}
        if action_type == "scale":
            required.append("replicas")
            arguments["replicas"] = "nonnegative integer"
            arguments["mode"] = "可省略；受花折资源管控时到点只能临时扩缩（不写管控表，下次发布恢复管控值），不能传 persistent"
        arguments.update(scheduler="boolean optional", node_scheduler="string[] optional; requires scheduler=true")
        schemas[name] = (required, arguments, f"{'指定日期时间执行一次' if trigger == 'once' else '按 Cron 重复执行'}的 Deployment {'重启' if action_type == 'restart' else '扩缩容'}；复用页面 /api/cron 注册任务，禁止用于 Pod/StatefulSet/DaemonSet，无需另写实现 YAML；创建不等于已执行；按北京时间执行（CronJob spec.timeZone=Asia/Shanghai）")
    result = []
    for name, item in CATALOG.items():
        required, arguments, description = schemas.get(name, ([], {"namespace": "string"}, "查询实际 K8S 资源"))
        if name in ("delete_pod", "isolate_pod", "jvm_mem", "jvm_dump", "jvm_jstack", "jvm_jfr"):
            required, arguments, description = ["namespace", "pod"], {"namespace": "string", "pod": "string"}, "Pod 操作或 JVM exec，可能生成及上传文件"
        result.append({"name": name, "description": description, "read_only": item[3], "freshness": item[2], "required": required, "arguments": arguments})
    # script 是本地执行的操作，不在 CATALOG 里（CATALOG 的每一项都是 master 的 HTTP 接口），单独列给模型
    required, arguments, description = schemas["script"]
    result.append({"name": "script", "description": description, "read_only": False, "freshness": "live",
                   "required": required, "arguments": arguments})
    return result


def _cap_result(result):
    """Cap read-only tool output at MAX_RESULT_CHARS.

    Error results are returned untouched so the model never loses the reason a call
    failed. Existing, more specific ``truncated`` / ``hint`` values are preserved.
    """
    if isinstance(result, dict):
        if result.get("success") is False and result.get("error"):
            return result
        if result_size(result) <= MAX_RESULT_CHARS:
            return result
        capped, _, _ = truncate_result(result, MAX_RESULT_CHARS - _CAP_OVERHEAD)
        if not isinstance(capped, dict):
            capped = {"data": capped}
        if capped.get("truncated") is not True:
            capped["truncated"] = True
        if not capped.get("hint"):
            capped["hint"] = RESULT_TOO_LARGE_HINT
        return capped
    if result_size(result) <= MAX_RESULT_CHARS:
        return result
    budget = MAX_RESULT_CHARS - _CAP_OVERHEAD
    for _ in range(8):
        data, _, _ = truncate_result(result, budget)
        capped = {"data": data, "truncated": True, "hint": RESULT_TOO_LARGE_HINT}
        if result_size(capped) <= MAX_RESULT_CHARS:
            return capped
        budget = max(1024, budget // 2)
    return {"data": "", "truncated": True, "hint": RESULT_TOO_LARGE_HINT}


def table_rows(result: dict) -> dict:
    if isinstance(result.get("meta"), list) and isinstance(result.get("data"), list):
        names = [x["name"] for x in result["meta"]]
        result = {**result, "data": [dict(zip(names, row)) for row in result["data"]]}
    return result


def guard_scope(scope: dict, operation: str, arguments: dict, read_only: bool):
    """Only the cluster is a hard boundary; other selectors are context."""
    for key in ("env", "k8s"):
        if arguments.get(key) not in (None, scope["env"]):
            raise AIError("工具试图操作其他集群", 403, "scope_violation")
    # Namespace/deployment/Pod are defaults, never authorization boundaries.
    # CLI kubeconfig/context/server override flags are checked by the executor.


def action_env(scope, action):
    if not scope.get("envs") or action["source"] == "mcp":
        return scope["env"]
    env = (action.get("preview") or {}).get("env")
    if env not in scope["envs"]:
        raise AIError("动作目标不在本轮所选集群范围内", 403, "scope_violation")
    return env


def _is_tccli(operation: str, arguments: dict) -> bool:
    """tccli 走 diagnostic 工具，但和集群无关：固定在 kubedoor-ai 本地执行，不需要 kubeconfig。"""
    return operation == "diagnostic" and isinstance(arguments, dict) and arguments.get("program") == "tccli"


def is_local_direct(operation: str, arguments: dict) -> bool:
    """tccli 和脚本固定在 kubedoor-ai 本地执行，不使用集群 kubeconfig。"""
    return _is_tccli(operation, arguments) or operation == "script"


# 写请求已经发出、但无法证明是否生效的错误：不能当作已知失败去重试
UNKNOWN_ERRORS = frozenset({"timeout", "cancelled", "canceled", "execution_timeout", "connection_error", "transport_error",
                            "execution_error", "command_failed", "output_limit", "tool_error"})


def write_outcome_unknown(error):
    if not isinstance(error, dict):
        return False
    code, status = str(error.get("code", "")).lower(), error.get("status")
    # Transport status=0 and HTTP 5xx cannot prove a mutation was rejected.
    # Validation/auth 4xx responses remain a known failure that can be fixed.
    return code in UNKNOWN_ERRORS or (code == "api_error" and (not isinstance(status, int) or not 400 <= status < 500))


@dataclass
class RunContext:
    run: dict
    identity: Identity
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    executors: dict = field(default_factory=dict)
    executor_bindings: dict = field(default_factory=dict)
    executor_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_calls: dict = field(default_factory=dict)
    secrets: tuple[str, ...] = ()
    usage: dict = field(default_factory=dict)   # 本轮模型用量，见 runtime.UsageMiddleware
    switch_env: str | None = None   # 企微提问里 AI 请求切换到的集群；本轮随后只让模型说一句正在切换
    visual_hinted: bool = False   # 本轮已经提醒过配图（见 visual.attach_visual_hint），避免重复刷屏
    # 运行中补充（只有网页对话收，见 runtime.SteeringMiddleware）：steer_pending 为 True 时下一次调模型前查一次库；
    # 收到补充的接口会把它置 True。steer_outbox 是中间件领取到、还没发给浏览器的事件，run_graph 按顺序发出
    steer_pending: bool = False
    steer_outbox: list = field(default_factory=list)
    # 「立即发送」停止这一轮时排队的补充不标 dropped（Runtime.cancel(keep_steers=True)），停下后转成新一轮
    keep_steers: bool = False
    # run_graph 已经在收尾（轮末，或停止 / 失败的处理中）：Runtime.cancel 不再打断它，等它写完；
    # 轮末收尾前已请求停止的，由 Store.finish_turn 锁住任务行时发现、按停止处理
    finalizing: bool = False


# IM 机器人对话没有固定集群选择框：AI 判断用户问的是另一个集群时调用它，由 IM 引擎在那个集群上重新处理
# 这个问题。每一轮仍只在一个集群上执行，这个操作只校验和记录目标，不访问任何集群。
# 请求之后本轮不再调用工具，模型用一句话收尾，本轮正常结束（检查点完整，下一轮只追加）。
SWITCH_CLUSTER = "switch_cluster"
REPEAT_ON_CLUSTERS = "repeat_on_clusters"
IM_ORIGINS = frozenset({"wecom", "im", "feishu", "dingtalk", "slack"})


def request_cluster_switch(ctx: RunContext, arguments: dict) -> dict:
    run = ctx.run
    clusters = run.get("_clusters") or []
    if run.get("origin") not in IM_ORIGINS or not clusters:
        raise AIError("只有企微或 IM 对话里的提问可以切换集群，请让用户自己切换", 400, "switch_unsupported")
    if run.get("_switched") or ctx.switch_env:
        raise AIError("本轮已经切换过一次集群，不能再切换，请在当前集群上回答", 409, "switch_repeated")
    env = arguments.get("env")
    if not isinstance(env, str) or env not in {item["env"] for item in clusters}:
        raise AIError(f"集群「{env}」不在用户可访问的集群里，请用「可切换的集群」里的全名", 404, "cluster_not_found")
    if env == run["scope"]["env"]:
        raise AIError("已经在这个集群上，直接回答即可", 400, "switch_same")
    ctx.switch_env = env
    return {"success": True, "env": env,
            "message": f"已请求切换到集群 {env}。不要再调用工具，也不要回答用户的问题，只用一句话告诉用户正在切换到 {env} 查询；"
                       "平台会在该集群上重新处理这个问题。"}

@dataclass(frozen=True)
class ExecutorBinding:
    executor: object
    fingerprint: str
    revision: int


class PendingAction(Exception):
    def __init__(self, action):
        self.action = action


class Gateway:
    def __init__(self, store, cipher: CredentialCipher, master_url: str, token: str, http=None, mcp=None, code=None):
        self.store, self.cipher = store, cipher
        self.master_url, self.token = master_url.rstrip("/"), token
        self.http = http or httpx.AsyncClient(timeout=httpx.Timeout(330, connect=10), follow_redirects=False)
        # 用户自己接入的外部 MCP（网页 AI 助手的「MCP 管理」）
        self.mcp = mcp or McpServers(store, cipher)
        # 源码分析下载的代码（code_fetch / code_search / code_read）
        self.code = code or CodeCache()
        # master「权限与审批」的配置（操作权限表 + 命令清单），5 秒缓存
        self.policy_cache = permissions.PolicyCache()
        # master「MCP权限与审批」的配置（工具类别 + 技能），5 秒缓存；外部 MCP 调用只看这一份
        self.mcp_policy_cache = permissions.PolicyCache()
        # tccli 不绑定集群，复用同一个本地 KubernetesExecutor（它只跑 diagnostic，不初始化 K8S 客户端）
        self.local_executor = None

    def _local_executor(self):
        if getattr(self, "local_executor", None) is None:
            from kubedoor_tools import KubernetesExecutor
            self.local_executor = KubernetesExecutor()
        return self.local_executor

    async def master(self, identity, method, path, params=None, body=None, allow_failure=False):
        # master 按 X-User-Name 从库里重新计算该用户的集群权限,不采信这里带的权限
        headers = {"X-Kubedoor-Token": self.token, "X-User-Name": identity.username, "X-User-Permission": identity.permission}
        try:
            response = await self.http.request(method, self.master_url + path, params=params, json=body, headers=headers)
            if allow_failure:
                result = response.json()
                if isinstance(result, dict):
                    if not response.is_success:
                        detail = result.get("error") or result.get("message") or f"HTTP {response.status_code}"
                        return {**result, "success": False, "error": {"code": "API_ERROR", "status": response.status_code, "message": str(redact(detail))}}
                    return result
            response.raise_for_status()
            result = response.json()
        except httpx.HTTPStatusError as exc:
            # Do not log the URL: metrics addresses may contain upstream auth.
            raise AIError(f"KubeDoor 接口返回 HTTP {exc.response.status_code}", exc.response.status_code, "upstream_error") from None
        except (httpx.HTTPError, ValueError):
            raise AIError("KubeDoor 接口暂不可用", 502, "upstream_error") from None
        if isinstance(result, dict) and (result.get("success") is False or result.get("error")):
            raise AIError(str(redact(result.get("error") or result.get("message") or "操作失败")), 502, "operation_failed")
        return result

    async def master_settings(self):
        """master 的通用配置（GET /api/internal/settings），返回 data。以系统身份调用：只带内部令牌、
        不带 X-User-Name（master 只对系统身份开放这个接口）。取不到或格式不对抛 AIError"""
        try:
            response = await self.http.get(self.master_url + "/api/internal/settings",
                                           headers={"X-Kubedoor-Token": self.token}, timeout=SETTINGS_FETCH_TIMEOUT)
            response.raise_for_status()
            result = response.json()
        except httpx.HTTPStatusError as exc:
            raise AIError(f"KubeDoor 接口返回 HTTP {exc.response.status_code}", exc.response.status_code, "upstream_error") from None
        except (httpx.HTTPError, ValueError):
            raise AIError("KubeDoor 接口暂不可用", 502, "upstream_error") from None
        if not isinstance(result, dict) or result.get("success") is not True or not isinstance(result.get("data"), dict):
            raise AIError("KubeDoor 通用配置的格式无效", 502, "upstream_error")
        return result["data"]

    async def executor_binding(self, ctx, source, expected_fingerprint=None, expected_revision=None):
        from kubedoor_tools import KubernetesExecutor
        # Parallel investigators share a context. A binding is immutable and
        # remains alive until all calls finish, even if the saved config changes.
        async with ctx.executor_lock:
            row = await self.store.connection(ctx.run["scope"]["env"])
            if not row:
                raise AIError("当前集群没有配置 kubeconfig，可使用 agent 来源", 409, "connection_missing")
            fingerprint = self.connection_fingerprint(row)
            if (expected_fingerprint is not None and fingerprint != expected_fingerprint
                    or expected_revision is not None and row["revision"] != expected_revision):
                raise AIError("批准对应的 kubeconfig 已变更，请重新生成操作", 409, "connection_changed")
            key = (source, fingerprint, row["revision"])
            binding = ctx.executor_bindings.get(key)
            if binding is None:
                configuration = self.cipher.decrypt(row["env"], bytes(row["encrypted_config"]))
                binding = ExecutorBinding(KubernetesExecutor(configuration, row["context"]), fingerprint, row["revision"])
                ctx.executor_bindings[key] = binding
            ctx.executors[source] = binding.executor
            return binding

    async def executor(self, ctx, source, expected_fingerprint=None, expected_revision=None):
        return (await self.executor_binding(ctx, source, expected_fingerprint, expected_revision)).executor

    @staticmethod
    def connection_fingerprint(row):
        return hashlib.sha256(bytes(row["encrypted_config"]) + row["context"].encode()).hexdigest()

    async def choose_source(self, ctx, operation, source):
        if source == "auto":
            if operation in CATALOG:
                return "kubedoor"
            if operation in permissions.DATA_OPERATIONS:
                # 数据查询：agent 在线且支持时从业务集群里发起，否则从 kubedoor-ai 发起（不需要 kubeconfig）
                return "agent" if self.agent_data_tools(ctx) else "direct"
            return await self.k8s_source(ctx)
        if source not in ("kubedoor", "direct", "agent"):
            raise AIError("source 必须为 auto/kubedoor/direct/agent")
        if source == "kubedoor" and operation not in CATALOG:
            raise AIError("没有这个 KubeDoor 目录工具；请选择 direct 或 agent")
        if source != "kubedoor" and operation not in permissions.GENERIC_OPERATIONS:
            raise AIError("通用执行器 operation 为 api/kubectl/istioctl/diagnostic/pod_exec/mysql/redis/elasticsearch")
        return source

    @staticmethod
    def agent_data_tools(ctx):
        """提问时的来源能力：agent 在线，而且是支持数据库 / Redis / ES 查询的新版本"""
        agent = (ctx.run.get("capabilities") or {}).get("agent") or {}
        return bool(agent.get("online") and agent.get("data_tools"))

    @staticmethod
    def agent_ai_tools(ctx):
        """提问时的来源能力：agent 在线，而且支持通用 AI 工具；不知道（没有来源能力）时返回 None"""
        capabilities = ctx.run.get("capabilities")
        if not capabilities:
            return None
        agent = capabilities.get("agent") or {}
        return bool(agent.get("online") and agent.get("ai_tools"))

    def validate_data_query(self, ctx, source, operation, args):
        """数据查询建动作之前的检查，不合格直接报错、不进审批：占位符只能填在凭证参数里（填进 SQL、命令、path 等
        地方，结果会带出真实值或它的变形）；kubedoor-tools 的参数和只读检查；指定 agent 时要在线且支持"""
        misplaced = runtime_config.misplaced_placeholders(operation, args)
        if misplaced:
            fields = "、".join(runtime_config.SECRET_FIELDS[operation])
            raise AIError(f"<secret:…> 占位符只能原样填在 {fields} 参数里，不能出现在 {'、'.join(misplaced)} 里", 400, "invalid_query")
        try:
            from kubedoor_tools import check_data_query   # kubedoor-tools 的数据查询，延迟导入
            reason = check_data_query(operation, args)
        except ImportError:
            raise AIError("当前 kubedoor-tools 版本不支持数据库 / Redis / ES 查询，请升级 kubedoor-ai", 501, "unsupported") from None
        except Exception as exc:
            raise AIError(f"查询参数无效（{type(exc).__name__}）", 400, "invalid_query") from None
        if reason:
            raise AIError(str(reason), 400, "invalid_query")
        if source == "agent" and not self.agent_data_tools(ctx):
            raise AIError("当前集群的 agent 不在线或版本不支持数据库 / Redis / ES 查询：可以用 source=direct 从 KubeDoor 发起"
                          "（业务库不一定连得通），或者升级 agent", 409, "agent_unsupported")

    def read_only(self, operation, arguments):
        if operation in CATALOG:
            return CATALOG[operation][3]
        from kubedoor_tools import classify_operation
        return bool(classify_operation(operation, arguments).get("read_only"))

    async def permission_policy(self, identity):
        """master「权限与审批」的配置（5 秒缓存）；取不到返回 None，有 ops 的调用一律拒绝，查询不受影响"""
        async def fetch():
            async with asyncio.timeout(POLICY_FETCH_TIMEOUT):
                return await self.master(identity, "GET", "/api/ai/internal/permission-policy")
        return await self.policy_cache.get(fetch)

    async def mcp_policy(self, identity):
        """master「MCP权限与审批」的配置（5 秒缓存）；取不到返回 None，MCP 工具调用一律拒绝"""
        async def fetch():
            async with asyncio.timeout(POLICY_FETCH_TIMEOUT):
                return await self.master(identity, "GET", "/api/ai/internal/mcp-permission-policy")
        return await self.mcp_policy_cache.get(fetch)

    async def mcp_skill_allowed(self, identity, skill_id):
        """MCP Skill 是否可读：按全局角色查「MCP权限与审批」的技能表"""
        problem = permissions.mcp_skill_problem(identity, skill_id, await self.mcp_policy(identity))
        return problem is None

    async def authorize(self, ctx, operation, args):
        """权限先于审批：没有权限直接 403、不建动作；有权限时返回涉及的 ops 和是否要批准。
        外部 MCP 建的运行(origin=mcp)只看「MCP权限与审批」，不看「人员和AI权限与审批」；
        网页 / 企微 AI 用后者。mcp 参数只决定待批准时是抛异常还是中断，不决定查哪张表。"""
        if ctx.run.get("origin") == "mcp":
            policy = await self.mcp_policy(ctx.identity)
            decision = permissions.mcp_evaluate(ctx.identity, ctx.run["scope"]["env"], operation, policy)
            decision["read_only"] = self.read_only(operation, args)
        else:
            policy = await self.permission_policy(ctx.identity) if permissions.needs_policy(operation, args) else None
            decision = permissions.evaluate(ctx.identity, ctx.run["scope"]["env"], operation, args, policy)
        if decision["denied"]:
            raise AIError(decision["message"], 403, "permission_denied")
        return decision

    async def recheck(self, identity, env, action, origin="chat"):
        """批准和执行前按动作记下的 ops 用当前身份再查一次：审批期间被降权、权限表被改都会拦下"""
        if action["source"] == "mcp":
            return   # 用户自己接入的 MCP 和集群权限无关
        if origin == "mcp":
            # 外部 MCP：只按「MCP权限与审批」复核，不看「人员和AI权限与审批」
            problem = permissions.mcp_check(identity, env, action["operation"], await self.mcp_policy(identity))
            if problem:
                raise AIError(problem, 403, "permission_denied")
            return
        ops = action.get("ops")
        if ops is None:
            # 升级前建的动作没有记 ops：沿用原来的读写权限检查
            if not action["read_only"]:
                identity.require_write(env)
            return
        if ops:
            problem = permissions.check(identity, env, ops, await self.permission_policy(identity))
            if problem:
                raise AIError(problem, 403, "permission_denied")

    async def check_cancel(self, ctx):
        if ctx.cancelled.is_set():
            raise asyncio.CancelledError()
        row = await self.store.one("SELECT cancel_requested FROM kubedoor_ai_runs WHERE id=$1::uuid", ctx.run["id"])
        if not row or row["cancel_requested"]:
            ctx.cancelled.set()
            raise asyncio.CancelledError()

    async def prepare(self, ctx, source, operation, arguments, call_id, ops=None):
        """修改先准备：校验参数、生成预览 / 执行计划、冻结 kubeconfig 指纹。ops 是判定出的操作类型，
        经 agent 准备时 master / agent 按它校验权限"""
        env = ctx.run["scope"]["env"]
        if source == "kubedoor" and operation in PLANNED:
            plan = await self.prepare_plan(ctx, operation, arguments, call_id, ops)
            return {"success": True, "arguments": copy.deepcopy(arguments), "preview": {"operation": operation, "env": env, "arguments": arguments, "plan": plan}, "read_only": False}
        if source == "kubedoor":
            query, body = self.catalog_request(operation, arguments, env)
            return {"success": True, "arguments": copy.deepcopy(arguments), "preview": {"operation": operation, "env": env, "arguments": arguments, "method": CATALOG[operation][0], "path": CATALOG[operation][1], "query": query, "body": body}, "read_only": self.read_only(operation, arguments)}
        if source == "agent":
            body = {"operation": operation, "arguments": arguments, "call_id": call_id, "phase": "prepare"}
            if ops:
                body["ops"] = list(ops)
            return await self.master(ctx.identity, "POST", "/api/ai/internal/agent-execute", {"env": env}, body, allow_failure=True)
        binding = await self.executor_binding(ctx, source)
        prepared = await binding.executor.prepare(operation, arguments)
        prepared["credential_fingerprint"] = binding.fingerprint
        prepared["connection_revision"] = binding.revision
        return prepared

    @staticmethod
    def _prepare_tccli(arguments: dict) -> dict:
        """tccli 写操作在建立审批动作前先校验参数；预览里把密码类参数的值打码。"""
        try:
            from kubedoor_tools.executor import validate_diagnostic
            program, argv = validate_diagnostic(arguments)
        except Exception as exc:
            from kubedoor_tools.executor import ToolError
            code = exc.code.lower() if isinstance(exc, ToolError) else "invalid_tool_arguments"
            raise AIError(str(exc), 400, code) from None
        masked_args = redact_tool_arguments("diagnostic", arguments)
        masked = masked_args.get("argv") if isinstance(masked_args, dict) else arguments.get("argv")
        return {"success": True, "arguments": copy.deepcopy(arguments),
                "preview": {"operation": "diagnostic", "program": program,
                            "command": "tccli " + " ".join(masked or []),
                            "arguments": {"program": program, "argv": masked}}}

    @staticmethod
    def _prepare_script(arguments: dict) -> dict:
        """脚本执行在建立审批动作前先校验参数；预览给语言、代码长度和工作区文件名，完整代码在 arguments 里。"""
        try:
            from kubedoor_tools.executor import validate_script
            spec = validate_script(arguments)
        except Exception as exc:
            from kubedoor_tools.executor import ToolError
            code = exc.code.lower() if isinstance(exc, ToolError) else "invalid_tool_arguments"
            raise AIError(str(exc), 400, code) from None
        files = ", ".join(spec["files"])
        return {"success": True, "arguments": copy.deepcopy(arguments),
                "preview": {"operation": "script", "language": spec["language"],
                            "command": f"{spec['language']} 脚本（{len(spec['code'])} 字符"
                                       + (f"，工作区文件：{files}" if files else "") + "）",
                            "arguments": {"language": spec["language"], "workspace": list(spec["files"]),
                                          "timeout": spec["timeout"], "filter": spec["filter"],
                                          "save_as": spec["save_as"]}}}

    async def repeat_on_clusters(self, ctx, args, source, call_id):
        selected = ctx.run["scope"].get("envs")
        if not selected:
            raise AIError("请先选择多个集群并使用单一会话模式")
        ctx.identity.require_admin()
        operation, arguments = args.get("operation"), args.get("arguments", {})
        if (not isinstance(operation, str) or not operation or not isinstance(arguments, dict)
                or operation in (SWITCH_CLUSTER, REPEAT_ON_CLUSTERS) or is_local_direct(operation, arguments)):
            raise AIError("请选择要复用的集群工具和对应参数；本地脚本和全局工具单独调用")
        if any(key in arguments for key in ("env", "k8s")):
            raise AIError("批量工具的目标请通过外层 envs 指定")
        envs = args.get("envs", selected)
        if not isinstance(envs, list) or not envs or any(not isinstance(env, str) or env not in selected for env in envs):
            raise AIError("工具试图操作未选中的集群", 403, "scope_violation")
        envs = list(dict.fromkeys(envs))
        call_id = call_id or f"{ctx.run['id']}:{uuid.uuid4().hex}"
        # 每个目标有自己的动作记录和调用 ID，审批恢复时按原顺序复用记录。
        results = []
        budget = max(256, min(8192, 48000 // len(envs)))
        for index, env in enumerate(envs):
            try:
                result = await self.invoke(ctx, operation, {**arguments, "env": env}, source,
                                           call_id=f"{call_id}:cluster:{index}", replay_approval=True)
            except AIError as exc:
                result = {"success": False, "error": {"code": exc.code, "message": str(exc)}}
            # 完整结果已记录在各目标的工具卡片，控制一次批处理进入模型的输出量。
            summary, truncated, _ = truncate_result(result, budget)
            item = {"env": env, "success": result.get("success", True), "result": summary}
            if truncated:
                item["truncated"] = True
            results.append(item)
        return {"success": all(item["success"] for item in results), "clusters": results}

    async def invoke(self, ctx: RunContext, operation: str, arguments: dict, source="auto", call_id="", mcp=False,
                     *, replay_approval=False):
        if not isinstance(arguments, dict):
            raise AIError("工具 arguments 必须为对象")
        await self.check_cancel(ctx)
        if operation == SWITCH_CLUSTER:
            return request_cluster_switch(ctx, arguments)
        if ctx.switch_env:
            # 已经请求切换集群：本轮剩下的只是告诉用户正在切换，不再访问当前集群（子 Agent 同样）
            raise AIError(f"已请求切换到集群 {ctx.switch_env}，本轮不能再调用工具，请用一句话告诉用户正在切换过去", 409, "switch_pending")
        if operation == REPEAT_ON_CLUSTERS and not mcp:
            return await self.repeat_on_clusters(ctx, arguments, source, call_id)
        call_id = call_id or f"{ctx.run['id']}:{uuid.uuid4().hex}"
        args = copy.deepcopy(arguments)
        multi_scope = ctx.run["scope"].get("envs")
        if multi_scope:
            ctx.identity.require_admin()
            local = is_local_direct(operation, args)
            env = args.pop("env", None)
            legacy_env = args.pop("k8s", None)
            if env is None:
                env = legacy_env
            if local and env is None:
                env = multi_scope[0]
            if not isinstance(env, str) or env not in multi_scope or legacy_env not in (None, env):
                raise AIError("多集群工具请明确指定本轮所选的 env", 403, "scope_violation")
            scope = {key: value for key, value in ctx.run["scope"].items() if key != "envs"}
            ctx = replace(ctx, run={**ctx.run, "scope": {**scope, "env": env},
                                    "capabilities": (ctx.run.get("_cluster_capabilities") or {}).get(env, {})})
            action = await self.store.one("SELECT * FROM kubedoor_ai_actions WHERE call_id=$1", call_id)
            if action:
                # 审批恢复时沿用原集群和执行计划。
                if action.get("preview", {}).get("env") != env or action["operation"] != operation:
                    raise AIError("工具调用与已记录的集群或操作不一致", 403, "scope_violation")
                return await self.settle(ctx, action, mcp, replay_approval=replay_approval)
        if is_local_direct(operation, args):
            if source not in ("auto", "direct"):
                raise AIError("tccli 和脚本只能由 kubedoor-ai 本地执行", 400, "invalid_source")
            source = "direct"
        else:
            source = await self.choose_source(ctx, operation, source)
        read_only = self.read_only(operation, args)
        scope = ctx.run["scope"]
        ns = scope["namespace"] or (scope.get("deployment") or scope.get("pod") or {}).get("namespace")
        # 链路追踪、历史日志按 K8S 过滤用 k8s_namespace 等参数，页面选中的命名空间不是它们的条件：不填，动作记录里也就不会出现
        if source == "kubedoor" and ns and operation not in TRACE_OPERATIONS and operation not in LOG_OPERATIONS:
            args.setdefault("namespace", ns)
        if source == "kubedoor":
            selected_dep, selected_pod = scope.get("deployment"), scope.get("pod")
            if selected_dep and (operation in DEPLOYMENT_CHANGES or operation in ("pods", "update_deployment_image", "resource_inventory", "resource_config_update", "resource_pod_count", "image_tags", "node_resource_rank", "cci_schedule_profile", "deployment_control", "update_deployment_resources", "update_deployment_jvm", "resource_control_add")):
                args.setdefault("deployment", selected_dep["name"])
                args.setdefault("namespace", selected_dep["namespace"])
            if selected_pod and operation in ("logs", "previous_logs", "delete_pod", "isolate_pod", "jvm_mem", "jvm_dump", "jvm_jstack", "jvm_jfr"):
                args.setdefault("pod", selected_pod["name"])
                args.setdefault("namespace", selected_pod["namespace"])
            if operation in SERVICE_TARGET and not args.get("deployment") and not args.get("pod"):
                # 没指定服务时用页面选中的，Pod 优先（按它实际运行的镜像 / 配置）
                if selected_pod:
                    args.update(pod=selected_pod["name"], namespace=selected_pod["namespace"])
                elif selected_dep:
                    args.update(deployment=selected_dep["name"], namespace=selected_dep["namespace"])
            if operation in ("pods", "update_deployment_image") and (not args.get("namespace") or not args.get("deployment")):
                raise AIError("该工具需要 namespace 和 deployment")
            if operation in ("logs", "previous_logs", "delete_pod", "isolate_pod", "jvm_mem", "jvm_dump", "jvm_jstack", "jvm_jfr") and (not args.get("namespace") or not args.get("pod")):
                raise AIError("该工具需要 namespace 和 pod")
            validate_deployment_change(operation, args)
            if operation in EXTRA_CATALOG:
                validate_arguments(operation, args)
            if operation == "update_deployment_image" and (not isinstance(args.get("image_tag"), str) or not args["image_tag"]):
                raise AIError("image_tag 不能为空")
        guard_scope(scope, operation, args, read_only)
        action = None if multi_scope else await self.store.one("SELECT * FROM kubedoor_ai_actions WHERE call_id=$1", call_id)
        if action:
            read_only = action["read_only"]
        else:
            if operation in permissions.DATA_OPERATIONS:
                self.validate_data_query(ctx, source, operation, args)
            # 权限先于审批：只在建动作前按「权限与审批」判定一次，结果记在动作上；批准和执行前按记下的 ops 复核
            decision = await self.authorize(ctx, operation, args)
            read_only = decision["read_only"]
            if operation in permissions.DATA_OPERATIONS and not read_only:
                # 和上面的只读检查是同一套规则，不会走到这里；万一不一致也不当成修改去准备
                raise AIError("查询没有通过只读检查，不能执行", 400, "invalid_query")
        if not read_only:
            # 用户自己的 MCP 结果未知和集群无关，不拦集群上的修改
            await self.guard_unknown_write(ctx)
        if not action:
            # 不需要批准的修改也照样准备：参数校验、预览、执行计划、冻结 kubeconfig 指纹
            if not read_only:
                await self.guard_direct_edits(ctx, source, operation, args)
            if _is_tccli(operation, args):
                prepared = self._prepare_tccli(args)
            elif operation == "script":
                prepared = self._prepare_script(args)
            else:
                prepared = await self.prepare(ctx, source, operation, args, call_id, decision["ops"]) if not read_only else {"arguments": args, "preview": {"operation": operation, "arguments": args}, "read_only": True}
            if prepared.get("success") is False:
                return prepared
            args = prepared.get("arguments", args)
            guard_scope(scope, operation, args, read_only)
            binding = None
            if (source == "direct" and operation not in permissions.DATA_OPERATIONS
                    and not is_local_direct(operation, args)):   # 数据查询、tccli、脚本从这里发起，不用 kubeconfig
                binding = await self.executor_binding(ctx, source, prepared.get("credential_fingerprint"), prepared.get("connection_revision"))
            preview = redact(prepared.get("preview", {}), ctx.secrets)
            if multi_scope:
                preview["env"] = scope["env"]
            if binding:
                preview["credential_fingerprint"] = binding.fingerprint
            action = await self.store.one("INSERT INTO kubedoor_ai_actions(id,run_id,call_id,operation,source,arguments,preview,read_only,connection_revision,ops,approval_fixed,state) VALUES($1::uuid,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) ON CONFLICT(call_id) DO UPDATE SET call_id=EXCLUDED.call_id RETURNING *", str(uuid.uuid4()), ctx.run["id"], call_id, operation, source, args, preview, read_only, binding.revision if binding else None, decision["ops"], decision["approval_fixed"], "pending" if decision["approval"] else "ready")
        return await self.settle(ctx, action, mcp, replay_approval=replay_approval)

    async def settle(self, ctx, action, mcp=False, *, replay_approval=False):
        """已记账的动作：已有结果的直接返回，待批准的先中断等用户决定，然后派发"""
        if action["state"] in ("succeeded", "failed", "unknown", "rejected", "cancelled"):
            if replay_approval and action.get("interrupt_id"):
                # LangGraph 按调用顺序消费同一个工具节点里的审批决策。
                # 恢复后先消费前面已完成的决策，实际动作直接返回旧结果。
                interrupt({"kind": "approval", **self.action_preview(action, ctx.run["scope"])})
            return action["result"] or {"success": False, "error": {"code": action["state"], "message": "该操作不会重复执行"}}
        if action["state"] == "pending":
            preview = self.action_preview(action, ctx.run["scope"])
            if mcp:
                raise PendingAction(preview)
            decision = interrupt({"kind": "approval", **preview})
            if not isinstance(decision, dict) or decision.get("action_id") != action["id"] or decision.get("decision") != "approve":
                result = {"success": False, "error": {"code": "rejected", "message": "用户拒绝了该操作"}}
                await self.store.execute("UPDATE kubedoor_ai_actions SET state='rejected',result=$2,updated_at=now() WHERE id=$1::uuid", action["id"], result)
                return result
        return await self.dispatch(ctx, action)

    async def invoke_mcp(self, ctx: RunContext, server: str, tool: str = "", arguments=None, describe=False, call_id=""):
        """调用用户在「MCP 管理」里接入的外部 MCP（user_mcp.py）。

        和集群工具共用动作记录、审批与审计，但与集群权限无关：是否要批准按该 MCP 的审批方式和工具是否声明只读。
        可用的服务来自提问时加载的目录（run["_mcp"]）；审批恢复的那一轮没有，用到时再读。
        """
        await self.check_cancel(ctx)
        if ctx.switch_env:
            raise AIError(f"已请求切换到集群 {ctx.switch_env}，本轮不能再调用工具，请用一句话告诉用户正在切换过去", 409, "switch_pending")
        call_id = call_id or f"{ctx.run['id']}:{uuid.uuid4().hex}"
        if not describe:
            # 已经记账的调用（审批恢复）不再查目录：拒绝照常记下；停用、删除、改了配置在执行前拦下
            action = await self.store.one("SELECT * FROM kubedoor_ai_actions WHERE call_id=$1", call_id)
            if action:
                return await self.settle(ctx, action)
        servers = ctx.run.get("_mcp")
        if servers is None:
            servers = await self.mcp.catalogue(ctx.identity) if ctx.run.get("origin", "chat") == "chat" else []
            ctx.run["_mcp"] = servers
        entry = next((item for item in servers if item["name"] == server), None)
        if entry is None:
            names = "、".join(item["name"] for item in servers)
            raise AIError(f"没有启用名为 {server} 的 MCP；" + (f"本轮可用：{names}" if names else "本轮没有可用的 MCP"), 404, "mcp_not_found")
        if describe:
            return self.mcp.describe(entry, tool or "")
        if not isinstance(tool, str) or not tool:
            raise AIError("请用 tool 指定要调用的 MCP 工具名")
        if not entry["tools"]:
            raise AIError(f"MCP {entry['name']} 暂时连不上，没有工具列表：{entry.get('error') or '请稍后再试'}", 409, "mcp_unavailable")
        spec = next((item for item in entry["tools"] if item["name"] == tool), None)
        if spec is None:
            raise AIError(f"MCP {entry['name']} 没有工具 {tool}，可用工具：{', '.join(item['name'] for item in entry['tools'][:50])}", 404, "mcp_tool_not_found")
        arguments = {} if arguments is None else arguments
        if not isinstance(arguments, dict):
            raise AIError("MCP 工具的 arguments 必须为对象")
        read_only = spec.get("read_only") is True
        # 冻结连接配置的版本：审批期间改了配置、停用或删除，批准就失效
        preview = {"server": entry["name"], "tool": tool, "title": spec.get("title"), "read_only": read_only,
                   "approval": entry["approval"], "server_id": entry["id"],
                   "credential_fingerprint": frozen_fingerprint(entry["id"], entry["revision"])}
        state = "pending" if needs_approval(entry["approval"], read_only) else "ready"
        action = await self.store.one("INSERT INTO kubedoor_ai_actions(id,run_id,call_id,operation,source,arguments,preview,read_only,connection_revision,state) VALUES($1::uuid,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT(call_id) DO UPDATE SET call_id=EXCLUDED.call_id RETURNING *", str(uuid.uuid4()), ctx.run["id"], call_id, f"{entry['name']}/{tool}", "mcp", copy.deepcopy(arguments), preview, read_only, None, state)
        return await self.settle(ctx, action)

    @staticmethod
    def action_preview(action, scope):
        preview = redact({k: v for k, v in action["preview"].items() if k != "credential_fingerprint"})
        # approval_fixed：高危命令固定要批准；ops：涉及的操作类型（升级前的动作为空）
        return redact({"action_id": action["id"], "name": action["operation"], "tool": action["operation"], "env": scope["env"], "source": action["source"], "arguments": redact_tool_arguments(action["operation"], action["arguments"]), "preview": preview, "diff": preview.get("diff"), "command": preview.get("command"), "expires_at": action.get("expires_at"),
                       "approval_fixed": bool(action.get("approval_fixed")), "ops": action.get("ops") or []})

    async def guard_unknown_write(self, ctx):
        unknown = await self.store.one("SELECT id FROM kubedoor_ai_actions WHERE run_id=$1::uuid AND state='unknown' AND read_only=false AND source<>'mcp' LIMIT 1", ctx.run["id"])
        if unknown:
            raise AIError("本轮已有写入结果未知，请查询实际状态并在新一轮重新提出操作，不能切换来源盲目重试", 409, "outcome_unknown")

    async def dispatch(self, ctx, action):
        await self.check_cancel(ctx)
        try:
            if not action["read_only"] and action["source"] != "mcp" and "_cluster_capabilities" in ctx.run:
                # 多集群待审批时，其他动作可能已变成未知状态。
                await self.guard_unknown_write(ctx)
            await self.recheck(ctx.identity, ctx.run["scope"]["env"], action, origin=ctx.run.get("origin", "chat"))
        except AIError as exc:
            # 还没执行：记成已知失败，重放这个调用直接返回同样的结果
            result = {"success": False, "error": {"code": exc.code, "message": str(exc)}}
            await self.store.execute("UPDATE kubedoor_ai_actions SET state=$2,result=$3,updated_at=now() WHERE id=$1::uuid AND state IN ('ready','pending','approved')", action["id"], "failed", result)
            return result
        if not action["read_only"]:
            valid = await self.store.one("SELECT id FROM kubedoor_ai_actions WHERE id=$1::uuid AND expires_at>now()", action["id"])
            if not valid:
                raise AIError("批准已过期，请重新生成操作", 409, "approval_expired")
        if (action["source"] == "direct" and action["operation"] not in permissions.DATA_OPERATIONS
                and not is_local_direct(action["operation"], action["arguments"])):
            await self.executor_binding(ctx, "direct", action["preview"].get("credential_fingerprint"), action["connection_revision"])
        # The compare-and-set is the durable dispatch ledger, including MCP.
        dispatched = await self.store.one("UPDATE kubedoor_ai_actions SET state='dispatching',updated_at=now() WHERE id=$1::uuid AND state IN ('ready','pending','approved') RETURNING id", action["id"])
        if not dispatched:
            current = await self.store.one("SELECT * FROM kubedoor_ai_actions WHERE id=$1::uuid", action["id"])
            return current["result"] or {"success": False, "error": {"code": "outcome_unknown", "message": "请求已经提交，不会重复执行；请查询实际状态"}}
        display_args = redact_tool_arguments(action["operation"], action["arguments"])
        event = {"action_id": action["id"], "name": action["operation"], "tool": action["operation"], "source": action["source"], "arguments": redact(display_args, ctx.secrets), "env": ctx.run["scope"]["env"]}
        start = event
        if not action["read_only"]:
            # 不需要批准的修改没有审批卡片：实时卡片要能看到改了什么
            preview = redact({k: v for k, v in (action.get("preview") or {}).items() if k != "credential_fingerprint"}, ctx.secrets)
            start = {**event, "preview": preview, "command": preview.get("command"), "diff": preview.get("diff")}
        await self.store.event(ctx.run["id"], "tool_start", start)
        ctx.active_calls[action["call_id"]] = action
        try:
            await self.check_cancel(ctx)
            result = await self.execute_action(ctx, action)
        except asyncio.CancelledError:
            result = {"success": False, "error": {"code": "cancelled" if action["read_only"] else "outcome_unknown", "message": "任务已停止；已提交的修改需要查询实际状态"}}
            await self.store.execute("UPDATE kubedoor_ai_actions SET state=$2,result=$3,updated_at=now() WHERE id=$1::uuid", action["id"], "cancelled" if action["read_only"] else "unknown", result)
            await self.store.event(ctx.run["id"], "tool_result", {**event, "result": result})
            raise
        except Exception as exc:
            before_dispatch = isinstance(exc, AIError) and action["source"] == "direct" and exc.code in {"connection_changed", "connection_missing"}
            code = exc.code if before_dispatch else "tool_failed" if action["read_only"] else "outcome_unknown"
            result = {"success": False, "error": {"code": code, "message": str(exc) if isinstance(exc, AIError) else "工具执行失败，请检查连接及实际资源状态"}}
        finally:
            ctx.active_calls.pop(action["call_id"], None)
        result = redact(result, ctx.secrets)
        if action["read_only"]:
            result = _cap_result(result)
        error = result.get("error")
        if isinstance(error, str):
            result["error"] = error = {"code": "tool_failed", "message": error}
        if not action["read_only"] and write_outcome_unknown(error):
            result["error"] = {"code": "outcome_unknown", "upstream_code": error.get("code"), "upstream_error": error, "message": "写请求已经提交但结果未知或部分执行，请查询实际状态；不会自动重放。"}
        result.setdefault("source", action["source"])
        result.setdefault("observed_at", utc_now())
        result.setdefault("truncated", False)
        state = "succeeded" if result.get("success", True) else "unknown" if result.get("error", {}).get("code") == "outcome_unknown" else "failed"
        await self.store.execute("UPDATE kubedoor_ai_actions SET state=$2,result=$3,updated_at=now() WHERE id=$1::uuid", action["id"], state, result)
        await self.store.event(ctx.run["id"], "tool_result", {**event, "result": result})
        return result

    @staticmethod
    def catalog_request(operation, args, env):
        if operation in EXTRA_CATALOG:
            return build_request(operation, args, env)
        if operation in DEPLOYMENT_CHANGES:
            return deployment_request(operation, args, env)
        query, body = {"env": env}, None
        ns, dep, pod = args.get("namespace", args.get("ns")), args.get("deployment"), args.get("pod")
        if operation == "metrics":
            body = {**args, "env": env}
        elif operation in ("resource_inventory", "resource_history"):
            query.update({k: v for k, v in args.items() if k in ("namespace", "deployment", "date")})
            if operation == "resource_history" and not args.get("date"):
                raise AIError("resource_history 需要 date（YYYY-MM-DD），对应每日高峰期快照")
        elif operation == "deployment_metrics":
            query.update({"ns": ns or ""})
        elif operation == "pods":
            if not ns or not dep:
                raise AIError("pods 目录工具需要 namespace 和 deployment；全部 Pod 请使用 pod_list")
            query.update({"namespace": ns, "deployment": dep})
        elif operation in ("delete_pod", "isolate_pod", "jvm_mem", "jvm_dump", "jvm_jstack", "jvm_jfr"):
            query.update({"ns": ns, "pod_name": pod})
        elif operation == "update_deployment_image":
            body = {"namespace": ns, "deployment": dep, "image_tag": args["image_tag"]}
        elif operation not in ("nodes", "namespaces") and ns:
            query["namespace"] = ns
        return query, body

    async def execute_action(self, ctx, action):
        source, operation, args = action["source"], action["operation"], action["arguments"]
        env = ctx.run["scope"]["env"]
        if source == "mcp":
            return await self.mcp.execute(ctx.identity, action)
        if source == "kubedoor" and (action.get("preview") or {}).get("plan"):
            return await self.execute_plan(ctx, action)
        if source == "kubedoor" and operation in CODE_LOCAL:
            return await self.execute_code(ctx, operation, args)
        if source == "kubedoor" and operation == "runtime_config":
            return await self.execute_runtime_config(ctx, args)
        if source == "kubedoor" and not CATALOG[operation][1]:
            raise AIError("该操作要先按管控状态生成执行计划，请重新提出", 409, "plan_missing")
        if operation in permissions.DATA_OPERATIONS:
            return await self.execute_data_query(ctx, action)
        if source == "direct" and _is_tccli(operation, args):
            return await self._local_executor().execute("diagnostic", args, call_id=action["call_id"], timeout=120,
                                                        session_id=ctx.run.get("session_id") or "")
        if source == "direct" and operation == "script":
            # 脚本固定在 kubedoor-ai 本地执行，不绑定集群，也不需要 kubeconfig
            return await self._local_executor().execute("script", args, call_id=action["call_id"], timeout=120,
                                                        session_id=ctx.run.get("session_id") or "")
        if source == "direct":
            return await (await self.executor(ctx, source, action.get("preview", {}).get("credential_fingerprint"), action.get("connection_revision"))).execute(operation, args, call_id=action["call_id"], timeout=120, session_id=ctx.run.get("session_id") or "")
        if source == "agent":
            return await self.agent_execute(ctx, action, args)
        method, path, freshness, _ = CATALOG[operation]
        query, body = self.catalog_request(operation, args, env)
        result = await self.master(ctx.identity, method, path, query, body, allow_failure=True)
        if not isinstance(result, dict):
            result = {"data": result}
        if operation == "resource_content" and isinstance(result.get("data"), str):
            result["data"] = redact({"yaml_content": result["data"]}, ctx.secrets)["yaml_content"]
        if result.get("error_list"):
            result = {**result, "success": False, "error": {"code": "partial_failure", "message": "KubeDoor 操作返回失败项目，请核验实际状态，不应重复提交整批操作。"}}
        elif result.get("error"):
            result["success"] = False
        if operation in DEPLOYMENT_SCHEDULES and result.get("success", True) and not result.get("error"):
            action_type, trigger = DEPLOYMENT_SCHEDULES[operation]
            result["schedule"] = {"resource_type": "Deployment", "namespace": args["namespace"], "deployment": args["deployment"],
                                  "task_namespace": "kubedoor", "task_name": f"{action_type}-{trigger}-{args['deployment']}",
                                  "kind": trigger, "run_at": args.get("run_at"), "cron": args.get("cron"),
                                  "time_zone": "Asia/Shanghai", "registered": True, "executed": False}
        result = table_rows(result)
        return {**result, "success": result.get("success", True), "freshness": freshness, "observed_at": utc_now(), "source": "kubedoor", "truncated": False}

    async def agent_execute(self, ctx, action, arguments):
        """经 master 交给 agent 执行。通过了网关检查的 Pod 内命令、数据查询和所有修改都是 approved（master 据此记
        ai.agent_execute 审计），纯查询不是；ops 给 master / agent 复核。纯查询和升级前建的动作不带 ops，master 按原来的
        读写权限处理"""
        ops = action.get("ops")
        body = {"operation": action["operation"], "arguments": arguments, "call_id": action["call_id"], "phase": "execute",
                "approved": not action["read_only"] or bool(ops), "timeout": 120}
        if ops:
            body["ops"] = list(ops)
        return await self.master(ctx.identity, "POST", "/api/ai/internal/agent-execute", {"env": ctx.run["scope"]["env"]}, body, allow_failure=True)

    # ---- 获取运行配置与数据查询：配置在这里打码，查询前把占位符换回原文（runtime_config.py）----

    async def runtime_config_of(self, ctx, target, purpose, keys=None, detail=False, refresh=False):
        """向 master 取服务的运行配置（原样，含明文；只在内部网络里传）。master 校验「查看运行配置」权限和「允许 AI
        获取运行配置」开关。返回 (配置对象, None) 或 (None, 给模型的失败结果，原因和代码原样)"""
        query = {"env": ctx.run["scope"]["env"], **runtime_config.target_query(target), "purpose": purpose}
        if keys:
            query["keys"] = keys
        if detail:
            query["detail"] = "1"
        if refresh:
            query["refresh"] = "1"
        result = await self.master(ctx.identity, "GET", "/api/ai/internal/runtime-config", query, allow_failure=True)
        if not isinstance(result, dict):
            return None, {"success": False, "error": {"code": "invalid_response", "message": "获取运行配置接口的返回格式不对"}}
        data = result.get("data") if result.get("success") is True else None
        if data is None:
            return None, self.master_failure(result, "获取运行配置接口暂不可用")
        if not isinstance(data, dict) or not isinstance(data.get("config"), dict):
            return None, {"success": False, "error": {"code": "invalid_config", "message": "获取运行配置接口返回的不是 JSON 对象"}}
        return data["config"], None

    async def execute_runtime_config(self, ctx, args):
        """获取运行配置：明文只到这里为止，密码、密钥换成占位符再交给模型"""
        target = runtime_config.make_target(args)
        config, failure = await self.runtime_config_of(ctx, target, "view", args.get("keys"), args.get("detail") is True,
                                                       args.get("refresh") is True)
        if failure:
            return failure
        # 几 MB 的配置逐行找密码：放线程里，不阻塞 event loop
        view = await asyncio.to_thread(runtime_config.redact_config, config, target)
        return {"success": True, "data": view, "freshness": CATALOG["runtime_config"][2], "observed_at": utc_now(),
                "source": "kubedoor", "truncated": view["truncated"]}

    async def resolve_secrets(self, ctx, operation, arguments):
        """把参数里的 <secret:…> 换成原文：按服务分组，每个服务向 master 重新取一次全部配置（purpose=resolve，不按 keys
        过滤：核对连接地址要用全部配置），先核对连接的主机出现在这份配置里（agent、direct 两种来源都在这里核对），再重新
        打码得到 {占位符: 原文}。只在执行时做：冻结的动作参数、审批卡片、检查点里永远只有占位符。替换出来的原文（够长的，
        见 MIN_RESULT_SECRET_LENGTH）追加进 ctx.secrets，dispatch 会把结果里出现的打码。
        返回 (替换后的参数, None) 或 (None, 给模型的失败结果)"""
        found = runtime_config.find_placeholders(arguments)
        if not found:
            return arguments, None
        groups = {}
        for text in found:
            parsed = runtime_config.parse_placeholder(text)
            if parsed is None:
                return None, {"success": False, "error": {"code": "secret_invalid", "message": f"占位符格式不对：{text}，请从 runtime_config 的结果里原样复制"}}
            target, ref = parsed
            groups.setdefault(json.dumps(target, sort_keys=True), (target, []))[1].append(text)
        host = runtime_config.connection_host(operation, arguments)
        mapping = {}
        for target, texts in groups.values():
            config, failure = await self.runtime_config_of(ctx, target, "resolve")
            if failure:
                return None, failure
            # 几 MB 的配置逐个字符串找主机、逐行找密码：放线程里，不阻塞 event loop
            if not await asyncio.to_thread(runtime_config.host_in_config, host, config):
                service = "/".join(str(target[key]) for key in ("namespace", "kind", "name", "container") if target.get(key))
                return None, {"success": False, "error": {"code": "secret_host_mismatch",
                                                          "message": SECRET_HOST_MISMATCH.format(host=host or "（空）", service=service)}}
            values = await asyncio.to_thread(runtime_config.secret_values, config, target)
            missing = [text for text in texts if text not in values]
            if missing:
                return None, {"success": False, "error": {"code": "secret_not_found", "message": "占位符对应的配置找不到（配置可能已变化），"
                                                          "请重新用 runtime_config 获取：" + "、".join(missing)}}
            mapping.update((text, values[text]) for text in texts)
        longer = (value for value in mapping.values() if len(value) >= MIN_RESULT_SECRET_LENGTH)
        ctx.secrets = tuple(dict.fromkeys((*ctx.secrets, *longer)))
        return runtime_config.substitute(arguments, mapping), None

    async def execute_data_query(self, ctx, action):
        """只读查询 MySQL / Redis / ES：先把占位符换成原文；agent 来源经 master 交给业务集群里的 agent，direct 在
        kubedoor-ai 本地执行（kubedoor_tools.run_data_query，不需要 kubeconfig）"""
        arguments, failure = await self.resolve_secrets(ctx, action["operation"], action["arguments"])
        if failure:
            return failure
        if action["source"] == "agent":
            return await self.agent_execute(ctx, action, arguments)
        from kubedoor_tools import run_data_query   # kubedoor-tools 的数据查询，延迟导入
        result = await run_data_query(action["operation"], arguments, timeout=DATA_QUERY_TIMEOUT)
        error = result.get("error") if isinstance(result, dict) and result.get("success") is False else None
        if isinstance(error, dict) and str(error.get("code", "")).lower() in DIRECT_NETWORK_ERRORS:
            result = {**result, "hint": DIRECT_DATA_HINT}
        return result

    # ---- 源码分析：下载、搜索、读取在 kubedoor-ai 本地执行（code.py）----

    @staticmethod
    def master_failure(result, fallback="获取代码接口暂不可用"):
        """master 拒绝或出错（没开启 AI 下载 / 获取配置、没有权限、接口出错等）：原因和代码原样交给模型"""
        error = result.get("error")
        message = error.get("message") if isinstance(error, dict) else error
        code = result.get("code") if isinstance(result.get("code"), str) else "API_ERROR"
        return {"success": False, "error": {"code": code, "message": str(message or result.get("message") or fallback)}}

    async def execute_code(self, ctx, operation, args):
        """下载地址由 master 按管理员配置的获取代码接口取，模型拿不到也传不进 URL；master 同时校验集群读权限和
        「允许 AI 下载并分析源码」。搜索、读取前同样问 master：关掉开关后已下载的源码也不能再用"""
        env = ctx.run["scope"]["env"]
        try:
            if operation == "code_fetch":
                query = {"env": env, "namespace": args.get("namespace"), "purpose": "fetch",
                         **{key: args[key] for key in ("deployment", "pod") if args.get(key)}}
                info = await self.master(ctx.identity, "GET", "/api/ai/internal/code-info", query, allow_failure=True)
                data = info.get("data") if info.get("success") is True else None
                url = ((data or {}).get("links") or {}).get("download_url")
                if not isinstance(data, dict) or not url:
                    return self.master_failure(info) if data is None else {"success": False, "error": {"code": "no_download_url", "message": "获取代码接口没有返回下载链接，不能下载源码"}}
                service = {key: data["request"][key] for key in ("namespace", "deployment", "image")}
                summary = await self.code.fetch(env=env, **service, download_url=url, tls_verify=data.get("tls_verify") is not False)
                links = {key: data["links"][key] for key in ("web_url", "commits_url") if data["links"].get(key)}
                result = {**summary, "service": service, **({"pod": data["pod"]} if data.get("pod") else {}), "links": links}
            else:
                meta = self.code.meta(args["code_id"])
                if meta is None:
                    return {"success": False, "error": {"code": "code_not_found", "message": "没有这份源码（code_id 不对，或者太久没用已经清理），请先用 code_fetch 下载"}}
                if meta["env"] != env:
                    return {"success": False, "error": {"code": "scope_violation", "message": f"这份源码属于集群 {meta['env']}，不能在当前集群 {env} 使用"}}
                access = await self.master(ctx.identity, "GET", "/api/ai/internal/code-access", {"env": env}, allow_failure=True)
                if access.get("success") is not True:
                    return self.master_failure(access)
                if operation == "code_search":
                    options = {key: args[key] for key in ("pattern", "glob", "fixed_strings", "ignore_case", "context", "max_results") if key in args}
                    result = await self.code.search(args["code_id"], **options)
                elif operation == "code_symbols":
                    options = {key: args[key] for key in ("name", "path", "kind", "max_results") if key in args}
                    result = await self.code.symbols(args["code_id"], **options)
                else:
                    options = {key: args[key] for key in ("start_line", "lines") if key in args}
                    result = await self.code.read(args["code_id"], args["path"], **options)
        except CodeError as exc:
            return {"success": False, "error": {"code": exc.code, "message": str(exc)}}
        return {"success": True, "data": result, "freshness": CATALOG[operation][2], "observed_at": utc_now(),
                "source": "kubedoor", "truncated": bool(result.get("truncated"))}

    async def code_cleanup_loop(self):
        """定时清理源码缓存：太久没用的、超出总量的（Service.open 启动）"""
        while True:
            await asyncio.sleep(CODE_CLEANUP_INTERVAL)
            try:
                await self.code.cleanup()
            except Exception as exc:
                LOGGER.warning("清理源码缓存失败: %s", type(exc).__name__)

    # ---- 花折资源管控：按管控状态生成计划、拦截直接修改、执行后回读（规则在 control.py）----

    async def deployment_control(self, ctx, namespace, name):
        try:
            result = await self.master(ctx.identity, "GET", "/api/ai/internal/deployment-control",
                                       {"env": ctx.run["scope"]["env"], "namespace": namespace, "deployment": name})
        except AIError as exc:
            raise AIError(f"无法确认花折资源管控状态：{exc}", exc.status, "control_unavailable") from None
        return result["data"]

    async def k8s_source(self, ctx):
        """auto 的通用操作和网关自己发起的 K8S 调用走哪条路：Agent 优先。
        agent 在线且支持时经 agent（master 复核、agent 二次校验，命令在业务集群里执行）；agent 不可用时有 kubeconfig
        才由 kubedoor-ai 直连。不知道 agent 状态时沿用旧规则：有 kubeconfig 就直连"""
        if self.agent_ai_tools(ctx):
            return "agent"
        return "direct" if await self.store.connection(ctx.run["scope"]["env"]) else "agent"

    async def k8s_call(self, ctx, source, arguments, call_id, phase="execute", approved=False, timeout=60, expected=None, ops=None):
        """网关自己发起的 K8S API 调用（读 Deployment、管控计划里的直接修改），通道和通用 api 工具一致。
        ops 是所属动作的操作类型，经 agent 时给 master / agent 复核权限"""
        if source == "direct":
            executor = await self.executor(ctx, "direct", *(expected or (None, None)))
            if phase == "prepare":
                return await executor.prepare("api", arguments, timeout=timeout)
            return await executor.execute("api", arguments, call_id=call_id, timeout=timeout)
        body = {"operation": "api", "arguments": arguments, "call_id": call_id, "phase": phase,
                "approved": approved, "timeout": timeout}
        if ops:
            body["ops"] = list(ops)
        return await self.master(ctx.identity, "POST", "/api/ai/internal/agent-execute", {"env": ctx.run["scope"]["env"]},
                                 body, allow_failure=True)

    async def read_deployment(self, ctx, namespace, name):
        """只读读取在线 Deployment：返回对象；不存在返回 {}；读不到（没有可用通道等）返回 None"""
        try:
            source = await self.k8s_source(ctx)
            result = await self.k8s_call(ctx, source, {"method": "GET", "path": deployment_path(namespace, name)},
                                         f"{ctx.run['id']}:read:{uuid.uuid4().hex}", timeout=30)
        except AIError:
            return None
        if not isinstance(result, dict):
            return None
        if result.get("success") and isinstance(result.get("data"), dict):
            return result["data"]
        error = result.get("error") or {}
        return {} if isinstance(error, dict) and (error.get("code") == "NOT_FOUND" or error.get("status") == 404) else None

    async def prepare_plan(self, ctx, operation, args, call_id, ops=None):
        env = ctx.run["scope"]["env"]
        namespace, name = args.get("namespace"), args.get("deployment")
        check_target(namespace, name)
        control = await self.deployment_control(ctx, namespace, name)
        live = None
        if operation not in ("resource_config_update", "resource_pod_count", "resource_control_add"):
            raw = await self.read_deployment(ctx, namespace, name)
            if raw == {}:
                raise AIError(f"Deployment {namespace}/{name} 不存在", 404, "deployment_not_found")
            live = snapshot(raw) if raw else None
        step = None
        if operation in STEP_NAMES:
            query, body = self.catalog_request(operation, args, env)
            step = main_step(operation, *CATALOG[operation][:2], query, body)
        plan = build_plan(operation, args, env, control, live, step)
        for index, item in enumerate(plan["steps"]):
            if item["kind"] == "k8s":
                plan["steps"][index] = await self.prepare_k8s_step(ctx, item, f"{call_id}:k8s{index}", ops)
        return plan

    async def prepare_k8s_step(self, ctx, step, call_id, ops=None):
        """直接修改 Deployment 的步骤先做 server dry-run：冻结 resourceVersion，审批卡片上给出 diff"""
        source = await self.k8s_source(ctx)
        try:
            prepared = await self.k8s_call(ctx, source, step["arguments"], call_id, phase="prepare", ops=ops)
        except AIError as exc:
            raise AIError(f"不受管控时要直接修改 Deployment，需要在线且已升级的 Agent 或已配置的 kubeconfig：{exc}", exc.status, "k8s_unavailable") from None
        if not isinstance(prepared, dict) or prepared.get("success") is False:
            error = (prepared or {}).get("error") if isinstance(prepared, dict) else None
            message = error.get("message") if isinstance(error, dict) else error
            raise AIError(f"修改 Deployment 的预检没有通过：{message or '未知错误'}", 409, "k8s_prepare_failed")
        step = {**step, "source": source, "call_id": call_id, "arguments": prepared.get("arguments", step["arguments"]),
                "diff": (prepared.get("preview") or {}).get("diff")}
        if source == "direct":
            binding = await self.executor_binding(ctx, "direct")
            step.update(credential_fingerprint=binding.fingerprint, connection_revision=binding.revision)
        return step

    async def run_step(self, ctx, step, ops=None):
        try:
            if step["kind"] == "master":
                return await self.master(ctx.identity, step["method"], step["path"], step["query"], step["body"], allow_failure=True)
            expected = (step.get("credential_fingerprint"), step.get("connection_revision")) if step["source"] == "direct" else None
            return await self.k8s_call(ctx, step["source"], step["arguments"], step["call_id"], approved=True, timeout=120, expected=expected, ops=ops)
        except AIError as exc:
            return {"success": False, "error": {"code": "API_ERROR", "status": exc.status, "message": str(exc)}}

    async def execute_plan(self, ctx, action):
        plan, args = action["preview"]["plan"], action["arguments"]
        current = await self.deployment_control(ctx, args["namespace"], args["deployment"])
        drift = control_drift(plan["control"], current)
        if drift:
            return {"success": False, "source": "kubedoor",
                    "error": {"code": "control_changed", "message": f"{drift}，没有执行任何修改；请重新查询后再提出操作"}}
        done = []
        for step in plan["steps"]:
            result = await self.run_step(ctx, step, action.get("ops"))
            ok = isinstance(result, dict) and result.get("success", True) and not result.get("error") and not result.get("error_list")
            if ok:
                done.append(step["name"])
                continue
            error = result.get("error") if isinstance(result, dict) else None
            if isinstance(error, dict):
                detail = error.get("message")
            elif error:
                detail = str(error)
            else:
                detail = result.get("message") if isinstance(result, dict) else None
            finished = f"已完成：{'、'.join(done)}" if done else "此前没有已完成的步骤"
            failure = {"success": False, "source": "kubedoor", "steps": done}
            if isinstance(result, dict) and result.get("error_list"):
                failure["error_list"] = result["error_list"]
                failure["error"] = {"code": "partial_failure", "message": f"「{step['name']}」返回失败项目，请核验实际状态，不应重复提交整批操作；{finished}"}
            elif write_outcome_unknown(error):
                failure["error"] = {"code": "outcome_unknown", "upstream_code": error.get("code"), "upstream_error": error,
                                    "message": f"「{step['name']}」已提交但结果未知：{detail or '未知错误'}；{finished}。请先查询实际状态，不会自动重放"}
            elif done:
                failure["error"] = {"code": "partial_failure", "upstream_error": error,
                                    "message": f"「{step['name']}」失败：{detail or '未知错误'}；{finished}。请先查询实际状态，不要直接重试"}
            else:
                # 第一步就是已知失败（如 4xx 校验）：保留上游错误码和状态，修正参数后可以重新提出
                failure["error"] = {**(error if isinstance(error, dict) else {"code": "step_failed"}),
                                    "message": f"「{step['name']}」失败：{detail or '未知错误'}；{finished}"}
            return failure
        result = {"success": True, "source": "kubedoor", "steps": done, "control": plan["control"]["state"],
                  "observed_at": utc_now(), "truncated": False}
        if action["operation"] in DEPLOYMENT_SCHEDULES:
            action_type, trigger = DEPLOYMENT_SCHEDULES[action["operation"]]
            result["schedule"] = {"resource_type": "Deployment", "namespace": args["namespace"], "deployment": args["deployment"],
                                  "task_namespace": "kubedoor", "task_name": f"{action_type}-{trigger}-{args['deployment']}",
                                  "kind": trigger, "run_at": args.get("run_at"), "cron": args.get("cron"),
                                  "time_zone": "Asia/Shanghai", "registered": True, "executed": False}
        if plan.get("expect"):
            raw = await self.read_deployment(ctx, args["namespace"], args["deployment"])
            result["verification"] = verify(plan, raw or None)
        return result

    async def guard_direct_edits(self, ctx, source, operation, args):
        """直接改受管控 Deployment 的副本数、资源、JVM 会被准入控制改回：拒绝，提示改用管控感知的操作"""
        for edit in deployment_edits(source, operation, args):
            name = edit.get("name")
            # 按标签或 --all 批量修改时，用一个不存在的名字只判断命名空间是否在准入控制管辖内
            probe = name or "kubedoor-selector-probe"
            try:
                check_target(edit["namespace"], probe)
            except AIError:
                continue   # 名称不合法时 K8S 自己会拒绝
            control = await self.deployment_control(ctx, edit["namespace"], probe)
            if name is None:
                if control["state"] not in OUTSIDE_ADMISSION and edit.get("fields"):
                    raise rejection(edit, edit["fields"], control, operation)
                continue
            if not control["controlled"]:
                continue
            raw = await self.read_deployment(ctx, edit["namespace"], name)
            if raw == {}:
                continue   # 还不存在：是新建，按管控值创建本来就是预期
            fields = changed_fields(edit, raw or None)
            if fields:
                raise rejection(edit, fields, control, operation)

    async def cancel(self, ctx):
        ctx.cancelled.set()
        tasks = []
        for call_id, action in list(ctx.active_calls.items()):
            if action["source"] == "agent":
                tasks.append(self.master(ctx.identity, "POST", "/api/ai/internal/agent-cancel", {"env": action_env(ctx.run["scope"], action)}, {"call_id": call_id}))
            elif action["source"] == "direct" and is_local_direct(action["operation"], action["arguments"]):
                tasks.append(self._local_executor().cancel(call_id))
            elif action["source"] == "direct":
                key = ("direct", action.get("preview", {}).get("credential_fingerprint"), action.get("connection_revision"))
                binding = ctx.executor_bindings.get(key)
                executor = binding.executor if binding else ctx.executors.get("direct")
                if executor:
                    tasks.append(executor.cancel(call_id))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close_context(self, ctx):
        executors = {id(binding.executor): binding.executor for binding in ctx.executor_bindings.values()}
        executors.update({id(executor): executor for executor in ctx.executors.values()})
        await asyncio.gather(*(e.close() for e in executors.values()), return_exceptions=True)
        ctx.executors.clear()
        ctx.executor_bindings.clear()

    async def close(self):
        await self.mcp.close()
        if getattr(self, "local_executor", None) is not None:
            await self.local_executor.close()
        await self.http.aclose()
