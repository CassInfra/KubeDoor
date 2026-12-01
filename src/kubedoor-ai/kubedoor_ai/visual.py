"""排障类工具返回后提醒模型配图。

提示只加在「返回给模型的那份 JSON」上：动作表里存的是原结果，所以复盘包、Linter、
分享页都看不到这段提示；模型看到的是 ToolMessage 里的那一份。

只在结果确实异常时提醒：一切正常的查询不需要图，强行配图反而是噪音。
"""
from __future__ import annotations

import json
import re

# 这些操作的结果天然可能需要配图：网络路径、请求链路、资源状态
VISUAL_HINT_OPERATIONS = frozenset({
    # 网络（diagnostic 只看网络类程序，见下面 _VISUAL_DIAGNOSTIC_PROGRAMS）
    "net_tcp", "net_resolve",
    # 请求 / 日志 / 链路
    "logs", "previous_logs", "events",
    "log_search", "log_stats", "log_patterns", "log_context", "log_correlate", "log_query",
    # 资源状态
    "pods", "statefulset_pods", "services", "ingresses", "nodes",
    # 指标
    "metrics", "deployment_metrics",
    # 数据
    "mysql", "redis", "elasticsearch",
})

# diagnostic 里只有这些程序和「通不通 / 走哪条路」有关
_VISUAL_DIAGNOSTIC_PROGRAMS = frozenset({"tccli", "nc", "dig", "traceroute", "mtr", "nmap", "curl"})

# 用户问题看起来是排障：连接失败、超时、报错、链路……
TROUBLESHOOT_HINT = re.compile(
    r"连不上|连接不上|连接失败|无法连接|连不通|超时|timeout|报错|异常|不通|被拒|拒绝|"
    r"排查|定位|为什么|怎么回事|50[0234]|5\d\d|慢|卡住|挂了|链路|调用链|trace|追踪|"
    r"不生效|没生效|访问不了|打不开"
)

# 结果正文里出现这些，说明确实有东西要解释
_ERROR_MARKERS = re.compile(
    r"error|exception|traceback|failed|failure|timeout|refused|unreachable|denied|"
    r"reset|unhealthy|crashloop|5\d\d",
    re.I,
)

VISUAL_HINT_TEXT = (
    "平台提示（不是数据，不要复述给用户）：这次结果有异常，如果画一张图能让用户更快看清"
    "「哪里断了 / 谁挡住了 / 谁影响谁」，就配一张——网络路径用 ```kubedoor-visual，"
    "调用链 / 拓扑 / 时序用 ```svg；VPC / 集群这类容器写 scope，不要当成一跳。"
    "如果一句话就能说清根因，就不要画。"
)


def is_visual_operation(operation: str, arguments: dict | None) -> bool:
    if operation in VISUAL_HINT_OPERATIONS or operation.startswith("trace_"):
        return True
    if operation == "diagnostic":
        program = (arguments or {}).get("program")
        return program in _VISUAL_DIAGNOSTIC_PROGRAMS
    return False


def looks_anomalous(result: dict) -> bool:
    """结果里有没有需要解释的异常。一切正常的查询不算。"""
    if result.get("success") is False:
        return True
    data = result.get("data")
    if isinstance(data, dict):
        code = data.get("exit_code")
        if isinstance(code, int) and code != 0:
            return True
        if data.get("connected") is False or data.get("error"):
            return True
        for key in ("results", "addresses", "targets"):
            items = data.get(key)
            if isinstance(items, list) and any(isinstance(item, dict) and item.get("success") is False for item in items):
                return True
    try:
        text = json.dumps(data, ensure_ascii=False, default=str)[:20000]
    except (TypeError, ValueError):
        return False
    return bool(text and _ERROR_MARKERS.search(text))


def attach_visual_hint(operation: str, arguments: dict | None, result, ctx):
    """异常结果才提醒；每轮最多一次；提示只进模型上下文，不落库。"""
    if not isinstance(result, dict):
        return result
    if getattr(ctx, "visual_hinted", False):
        return result
    if not is_visual_operation(operation, arguments if isinstance(arguments, dict) else {}):
        return result
    if not looks_anomalous(result):
        return result
    ctx.visual_hinted = True
    return {**result, "_visual_hint": VISUAL_HINT_TEXT}
