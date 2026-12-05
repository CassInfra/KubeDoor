"""权限与审批：按 master「人员和AI权限与审批」页面的操作权限表判定 AI 工具调用（网页 AI、企微 AI 用这张表；
外部 MCP 用 mcp_evaluate 和 master 的「MCP权限与审批」，两张表互不影响）。

- 先算出调用涉及的操作类型（ops）：目录工具查 TOOL_OPS，通用工具（api/kubectl/istioctl/diagnostic/pod_exec）
  由 kubedoor-tools 按命令清单分类、识别 CoreDNS / Istio 目标；数据查询（mysql/redis/elasticsearch）同样由 kubedoor-tools
  分类，通过只读检查的是查询，操作类型 data.query。
- 纯查询（ops 为空）不进表、永不审批；有 ops 时按账号在该集群的有效权限查表，任一不允许就拒绝（403，不建动作）。
- 都允许时，任一 op 的审批列为真、或是高危命令（固定审批），就要提问人批准，否则直接执行。
- 策略从 master 的 /api/ai/internal/permission-policy 获取，缓存 5 秒；取不到时有 ops 的调用一律拒绝，查询不受影响。
"""
from __future__ import annotations

import asyncio
import logging
import time

LOGGER = logging.getLogger(__name__)

POLICY_TTL = 5.0
# 只读查询业务的 MySQL / Redis / Elasticsearch（kubedoor-tools 的 run_data_query），经 agent 或从 kubedoor-ai 发起
DATA_OPERATIONS = frozenset({"mysql", "redis", "elasticsearch"})
GENERIC_OPERATIONS = frozenset({"api", "kubectl", "istioctl", "diagnostic", "script", "pod_exec", *DATA_OPERATIONS})
PERMISSIONS = ("read", "rw", "admin")
PERMISSION_LABELS = {"none": "无", "read": "只读", "rw": "读写", "admin": "管理员"}

# 高危命令固定要批准，权限表里取消也不行
FIXED_APPROVAL = frozenset({"pod.exec.danger"})
# 审批列为「—」的行（不是 AI 操作，或是查看）：一律不审批
NO_APPROVAL = frozenset({"pod.shell", "node.shell", "resource.secret", "network.tcp", "alert.operate", "alert.silence"})

# 拒绝时告诉用户不能执行什么；名称同 master auth/permissions.py 的 OPERATIONS
OP_NAMES = {
    "pod.shell": "网页 Pod 终端",
    "node.shell": "网页节点终端",
    "pod.exec.view": "AI 在 Pod 内执行查看命令",
    "pod.exec.other": "AI 在 Pod 内执行其他命令",
    "pod.exec.danger": "AI 在 Pod 内执行高危命令",
    "workload.restart": "重启",
    "workload.scale": "扩缩容",
    "workload.schedule": "定时 / 周期重启、扩缩容",
    "workload.image": "更新镜像",
    "pod.delete": "删除 Pod",
    "pod.isolate": "隔离 Pod",
    "pod.jvm": "JVM 诊断",
    "resource.apply": "新建 / 编辑资源 YAML",
    "resource.delete": "删除资源",
    "resource.secret": "查看 Secret 内容",
    "ai.k8s_write": "AI 通用修改",
    "ai.script": "AI 运行脚本",
    "ai.diagnostic": "AI 诊断工具",
    "config.view": "查看运行配置",
    "data.query": "AI 查询数据库 / Redis / ES",
    "tencentcloud.read": "tccli查询",
    "tencentcloud.write": "tccli变更",
    "node.cordon": "禁止 / 允许调度",
    "balance.run": "节点均衡",
    "control.edit": "资源管控",
    "network.coredns": "CoreDNS 修改",
    "network.tcp": "端口测试",
    "network.istio": "Istio 修改",
    "alert.operate": "告警处理状态",
    "alert.silence": "告警屏蔽",
}

# 目录工具里的修改 → 操作类型；查询类工具不在这里（没有操作类型）。
# 测试保证 gateway.CATALOG（含 catalogue.EXTRA_CATALOG）里每个非只读工具都有映射
TOOL_OPS = {
    "restart_deployment": ("workload.restart",),
    "restart_statefulset": ("workload.restart",),
    "restart_daemonset": ("workload.restart",),
    "scale_deployment": ("workload.scale",),
    "scale_statefulset": ("workload.scale",),
    "resource_pod_count": ("workload.scale",),
    "schedule_deployment_restart": ("workload.schedule",),
    "cron_deployment_restart": ("workload.schedule",),
    "schedule_deployment_scale": ("workload.schedule",),
    "cron_deployment_scale": ("workload.schedule",),
    "update_deployment_image": ("workload.image",),
    "delete_pod": ("pod.delete",),
    "delete_pods": ("pod.delete",),
    "isolate_pod": ("pod.isolate",),
    "jvm_mem": ("pod.jvm",),
    "jvm_dump": ("pod.jvm",),
    "jvm_jstack": ("pod.jvm",),
    "jvm_jfr": ("pod.jvm",),
    "cordon_nodes": ("node.cordon",),
    "uncordon_nodes": ("node.cordon",),
    "resource_apply": ("resource.apply",),
    "resource_delete": ("resource.delete",),
    "load_balance_analyze": ("balance.run",),
    "load_balance_execute": ("balance.run",),
    "load_balance_cleanup": ("balance.run",),
    "resource_config_update": ("control.edit",),
    "resource_control_add": ("control.edit",),
    "update_deployment_resources": ("control.edit",),
    "update_deployment_jvm": ("control.edit",),
}
# 这两个再按目标追加 network.coredns / network.istio
TARGETED_TOOLS = frozenset({"resource_apply", "resource_delete"})
# 通用工具的分类没给出 ops（参数异常等）时，修改按这一类处理，不能因此绕过权限表
FALLBACK_OPS = {"api": "ai.k8s_write", "kubectl": "ai.k8s_write", "istioctl": "ai.k8s_write",
                "diagnostic": "ai.diagnostic", "script": "ai.script", "pod_exec": "pod.exec.danger",
                **dict.fromkeys(DATA_OPERATIONS, "data.query")}
TARGET_OPS = (("coredns", "network.coredns"), ("istio", "network.istio"))
UNREGISTERED = "unregistered"


def normalize_policy(raw) -> dict | None:
    """校验 master 返回的策略，再强制一次固定的审批值；格式不对返回 None（按获取失败处理）"""
    if not isinstance(raw, dict) or not isinstance(raw.get("ops"), dict) or not isinstance(raw.get("commands"), dict):
        return None
    ops = {}
    for key, rule in raw["ops"].items():
        if not isinstance(key, str) or not isinstance(rule, dict):
            return None
        item = {perm: rule.get(perm) is True for perm in PERMISSIONS}
        item["approval"] = key not in NO_APPROVAL and (key in FIXED_APPROVAL or rule.get("approval") is True)
        ops[key] = item
    commands = {}
    for kind in ("view", "danger"):
        items = raw["commands"].get(kind)
        if not isinstance(items, list) or any(not isinstance(item, str) for item in items):
            return None
        commands[kind] = list(items)
    version = raw.get("version")
    return {"version": "" if version is None else str(version), "ops": ops, "commands": commands}


class PolicyCache:
    """master 权限策略的进程内缓存：5 秒内复用；获取失败不缓存，返回 None"""

    def __init__(self, ttl: float = POLICY_TTL, clock=time.monotonic):
        self.ttl, self.clock = ttl, clock
        self._policy, self._at = None, 0.0
        self._lock = asyncio.Lock()

    def _fresh(self):
        return self._policy is not None and self.clock() - self._at < self.ttl

    async def get(self, fetch):
        """fetch 是无参的协程函数，返回 master 的原始响应"""
        if self._fresh():
            return self._policy
        async with self._lock:
            if self._fresh():   # 等锁期间别的调用已经取到了
                return self._policy
            try:
                policy = normalize_policy(await fetch())
            except Exception as exc:
                LOGGER.warning("获取权限策略失败: %s", type(exc).__name__)
                return None
            if policy is None:
                LOGGER.warning("master 返回的权限策略格式无效")
                return None
            self._policy, self._at = policy, self.clock()
            return policy

    def invalidate(self):
        self._policy = None


def _unique(ops) -> list[str]:
    return list(dict.fromkeys(ops))


def target_ops(operation: str, args: dict) -> list[str]:
    """resource_apply / resource_delete 涉及 kube-system/coredns 或 Istio 资源时追加的操作类型，判断不了按涉及处理"""
    from kubedoor_tools.policy import identify_targets
    try:
        if operation == "resource_apply":
            targets = identify_targets(yaml_content=str(args.get("yaml_content") or ""))
        else:
            targets = identify_targets(resource_type=str(args.get("resource_type") or "").lower(),
                                       name=args.get("resource_name"), namespace=args.get("namespace"))
    except Exception:
        targets = {"coredns", "istio"}
    return [op for target, op in TARGET_OPS if target in targets]


def catalog_ops(operation: str, args: dict) -> tuple[list[str], bool]:
    """目录工具：返回 (ops, read_only)。没登记操作类型的修改返回 UNREGISTERED，查表时一律拒绝"""
    if operation in TOOL_OPS:
        ops = list(TOOL_OPS[operation])
        if operation in TARGETED_TOOLS:
            ops += target_ops(operation, args)
        return _unique(ops), False
    if operation == "resource_content" and str(args.get("resource_type") or "").lower() in ("secret", "secrets"):
        return ["resource.secret"], True
    if operation == "runtime_config":   # 运行配置里有明文密码（给模型的是占位符），同读 Secret：查询，但要查表
        return ["config.view"], True
    from .gateway import CATALOG   # 目录定义在 gateway 里，运行时再取，避免循环导入
    entry = CATALOG.get(operation)
    if entry is not None and entry[3]:
        return [], True
    return [UNREGISTERED], False


def operation_ops(operation: str, args: dict, commands: dict | None = None) -> tuple[list[str], bool]:
    """返回 (ops, read_only)。read_only 是操作本身不改东西（决定去重、结果未知、能否重新生成、是否 prepare）"""
    if operation not in GENERIC_OPERATIONS:
        return catalog_ops(operation, args)
    from kubedoor_tools import classify_operation
    classified = classify_operation(operation, args, commands)
    read_only = bool(classified.get("read_only"))
    ops = _unique(op for op in classified.get("ops") or [] if isinstance(op, str))
    if not read_only and not ops:
        ops = [FALLBACK_OPS[operation]]
    return ops, read_only


def needs_policy(operation: str, args: dict) -> bool:
    """查询类目录工具不查表，不必等 master；通用工具的命令分类要用策略里的命令清单"""
    return operation in GENERIC_OPERATIONS or bool(catalog_ops(operation, args)[0])


def check(identity, env: str, ops, policy: dict | None) -> str | None:
    """ops 是否全部允许；不允许时返回说明（直接告诉模型和用户），允许返回 None"""
    perm = identity.permission_for(env)
    if perm not in PERMISSIONS:
        return f"当前账号没有集群 {env} 的访问权限"
    if not ops:
        return None
    if policy is None:
        return "暂时无法从 KubeDoor 获取「权限与审批」配置，不能执行修改或 Pod 内命令（查询不受影响），请稍后重试"
    for op in ops:
        rule = policy["ops"].get(op)
        name = OP_NAMES.get(op) or ("未登记操作类型的修改" if op == UNREGISTERED else op)
        if rule is None:
            return f"操作类型「{name}」不在「权限与审批」的权限表里，不能执行；请确认 KubeDoor 各组件已升级到同一版本"
        if not rule.get(perm):
            if not any(rule.get(level) for level in PERMISSIONS):
                return f"「{name}」已被管理员在「权限与审批」里关闭，任何账号都不能执行"
            return f"当前账号在集群 {env} 是「{PERMISSION_LABELS[perm]}」权限，不能执行「{name}」"
    return None


def evaluate(identity, env: str, operation: str, args: dict, policy: dict | None) -> dict:
    """权限先于审批。返回 ops、read_only、approval（要提问人批准）、approval_fixed（高危，固定审批）、
    denied（没有权限，不建动作）和 message（拒绝原因）"""
    ops, read_only = operation_ops(operation, args, policy["commands"] if policy else None)
    message = check(identity, env, ops, policy)
    result = {"ops": ops, "read_only": read_only, "approval": False, "approval_fixed": False,
              "denied": message is not None, "message": message}
    if message is None and ops:
        rules = policy["ops"]
        result["approval_fixed"] = any(op in FIXED_APPROVAL for op in ops)
        result["approval"] = result["approval_fixed"] or any(rules[op]["approval"] and op not in NO_APPROVAL for op in ops)
    return result


# ---------------------------------------------------------------------------
# MCP 权限与审批（与上面的 AI 策略相互独立）
# ---------------------------------------------------------------------------
# 操作 → MCP 工具类别（小类）；大类和小类定义在 master auth/mcp_permissions.py，
# 两边必须一致（tests/test_permissions.py 会检查工具目录里的每个操作都有归类）
_MCP_GROUPS = {
    "resources": (
        "resource_inventory", "resource_history", "deployment_metrics", "namespaces", "pods", "nodes",
        "services", "configmaps", "ingresses", "statefulsets", "daemonsets", "jvm_configs", "pod_list",
        "node_list", "resource_content", "statefulset_pods", "daemonset_pods", "image_tags",
        "node_resource_rank", "cci_schedule_profile", "stored_namespaces", "stored_deployments",
        "resource_max_day", "deployment_control",
    ),
    "logs_events": ("logs", "previous_logs", "events", "event_history"),
    "metrics_alerts": ("metrics", "alert_total", "alert_detail", "alert_detail_total"),
    "code_config": ("code_info", "code_fetch", "code_search", "code_read", "code_symbols", "runtime_config"),
    "trace_logs": ("trace_services", "trace_operations", "trace_search", "trace_stats", "trace_get",
                   "trace_spans", "trace_fields", "log_sources", "log_search", "log_stats", "log_patterns",
                   "log_context", "log_correlate", "log_query"),
    "cluster": ("cluster_architecture", "service_endpoints", "service_first_port", "net_resolve",
                "net_tcp", "ingress_rules", "istio_routes", "load_balance_isolated",
                "load_balance_node_cpu", "load_balance_check_pods"),
    "workload": ("restart_deployment", "scale_deployment", "update_deployment_image",
                 "restart_statefulset", "scale_statefulset", "restart_daemonset"),
    "pod": ("delete_pod", "delete_pods", "isolate_pod"),
    "jvm": ("jvm_mem", "jvm_dump", "jvm_jstack", "jvm_jfr"),
    "resource": ("resource_apply", "resource_delete", "resource_config_update", "resource_pod_count",
                 "resource_control_add", "update_deployment_resources", "update_deployment_jvm"),
    "node": ("cordon_nodes", "uncordon_nodes", "load_balance_analyze", "load_balance_execute",
             "load_balance_cleanup"),
    "k8s_api": ("api", "kubectl", "istioctl"),
    "diagnostic": ("diagnostic", "pod_exec"),
    "script": ("script",),
    "data": ("mysql", "redis", "elasticsearch"),
    "schedule": ("schedule_deployment_restart", "cron_deployment_restart",
                 "schedule_deployment_scale", "cron_deployment_scale"),
}
MCP_OPERATION_GROUP = {op: group for group, ops in _MCP_GROUPS.items() for op in ops}
MCP_GROUP_NAMES = {
    "resources": "资源与工作负载", "logs_events": "日志与事件", "metrics_alerts": "指标与告警",
    "code_config": "源码与运行配置", "trace_logs": "链路追踪与历史日志", "cluster": "集群架构与网络",
    "workload": "工作负载", "pod": "Pod", "jvm": "JVM 诊断", "resource": "资源 YAML 与管控",
    "node": "节点与均衡", "k8s_api": "K8S API / kubectl / istioctl", "diagnostic": "诊断与 Pod 内命令",
    "script": "脚本", "data": "数据库 / Redis / ES", "schedule": "定时 / 周期任务",
}
MCP_SKILLS = ("kubedoor-k8s", "kubedoor-code", "kubedoor-config", "kubedoor-trace",
              "kubedoor-logs", "tencentcloud-database")


def mcp_normalize_policy(raw) -> dict | None:
    """校验 master 返回的 MCP 策略；格式不对返回 None（按获取失败处理）"""
    if not isinstance(raw, dict) or not isinstance(raw.get("tools"), dict) or not isinstance(raw.get("skills"), dict):
        return None
    tools = {}
    for key, rule in raw["tools"].items():
        if not isinstance(key, str) or not isinstance(rule, dict):
            return None
        item = {perm: rule.get(perm) is True for perm in PERMISSIONS}
        item["approval"] = rule.get("approval") is True
        tools[key] = item
    skills = {}
    for key, rule in raw["skills"].items():
        if not isinstance(key, str) or not isinstance(rule, dict):
            return None
        skills[key] = {perm: rule.get(perm) is True for perm in PERMISSIONS}
    version = raw.get("version")
    return {"version": "" if version is None else str(version), "tools": tools, "skills": skills}


def mcp_global_level(identity) -> str:
    """技能不绑定集群：按账号的全局角色查表（集群管理员按管理员列）"""
    perm = identity.permission
    if perm in ("admin", "cluster_admin"):
        return "admin"
    return perm if perm in PERMISSIONS else "none"


def mcp_check(identity, env: str, operation: str, policy: dict | None) -> str | None:
    """MCP 工具权限：先看该集群的有效权限，再看「MCP权限与审批」里对应类别的勾选；不允许返回说明"""
    perm = identity.permission_for(env)
    if perm not in PERMISSIONS:
        return f"当前账号没有集群 {env} 的访问权限"
    group = MCP_OPERATION_GROUP.get(operation)
    if group is None:
        return f"操作「{operation}」不在 MCP 权限表里，不能执行；请确认 KubeDoor 各组件已升级到同一版本"
    if policy is None:
        return "暂时无法从 KubeDoor 获取「MCP权限与审批」配置，不能执行 MCP 工具调用，请稍后重试"
    rule = policy["tools"].get(group)
    name = MCP_GROUP_NAMES.get(group, group)
    if rule is None:
        return f"操作「{operation}」不在「MCP权限与审批」的权限表里，不能执行"
    if not rule.get(perm):
        if not any(rule.get(level) for level in PERMISSIONS):
            return f"「{name}」已被管理员在「MCP权限与审批」里关闭，任何账号都不能执行"
        return f"当前账号在集群 {env} 是「{PERMISSION_LABELS[perm]}」权限，不能执行「{name}」"
    return None


def mcp_evaluate(identity, env: str, operation: str, policy: dict | None) -> dict:
    """MCP 工具调用的判定：没有权限直接拒绝；有权限时审批只看「MCP权限与审批」的审批列"""
    message = mcp_check(identity, env, operation, policy)
    group = MCP_OPERATION_GROUP.get(operation)
    approval = bool(policy and group and policy["tools"].get(group, {}).get("approval"))
    return {"ops": [], "read_only": False, "approval": approval, "approval_fixed": False,
            "denied": message is not None, "message": message}


def mcp_skill_problem(identity, skill_id: str, policy: dict | None) -> str | None:
    """MCP Skill 是否可读：按全局角色查「MCP权限与审批」的技能表；不允许返回说明"""
    level = mcp_global_level(identity)
    if level == "none":
        return "当前账号没有全局角色，不能读取 MCP Skill"
    if policy is None:
        return "暂时无法从 KubeDoor 获取「MCP权限与审批」配置，不能读取 MCP Skill"
    rule = policy["skills"].get(skill_id)
    if rule is None:
        return f"Skill「{skill_id}」不在「MCP权限与审批」的技能表里"
    if not rule.get(level):
        if not any(rule.get(item) for item in PERMISSIONS):
            return f"Skill「{skill_id}」已被管理员在「MCP权限与审批」里关闭"
        return f"当前账号的全局角色是「{PERMISSION_LABELS[level]}」，不能读取 Skill「{skill_id}」"
    return None
