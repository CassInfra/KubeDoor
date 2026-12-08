"""会话轨迹 Linter：用确定性规则标出一次会话里的工具调用问题。

输入是 kubedoor_ai_messages / 分享视图里的消息列表：每条消息的 tools 是工具调用列表，单项包含
name、arguments、result、status、source、error。lint_session 只读这些字段，按消息顺序给工具编号
（tool_index 从 1 开始，会话内全局递增），返回 finding 列表，供 V1 单会话导出、V1.5 多会话聚合和指标
共用。

规则（严重度）：

- duplicate_call（P1）：同一 operation + 规范化参数出现多次
- duplicate_pod_logs（P2）：同一 namespace+pod 的 logs 调用了多次（参数不同也算）
- log_sources_first（P1）：log_sources 是第一个工具调用，随后 5 个调用内才去解析入口 / 路由 / Pod
- subset_query（P1）：ingresses {} 之后又按 namespace 查；pod_list {} 之后又按 namespace/namespaces 查
- full_scan（P1）：pod_list 无 namespace/namespaces/node_name；kubectl get -A 查
  pods/svc/services/virtualservice(s)/deployments；kubectl/istioctl -o yaml/json 且 -A
- huge_output：单个结果 JSON 序列化后超过 1MB 为 P1，100KB–1MB 为 P2
- empty_result（P2）：result.data == [] 或 count/total == 0
- stale_log_result（P1/P2）：logs / previous_logs 返回的最新日志比观察时间早 1 小时以上，是历史日志
- previous_logs_without_current_check（P1）：查了 previous_logs，但整轮没有用 logs 查同一 Pod 的当前容器
- zero_then_retry（P2）：空结果后同一 operation 换参数再调用
- wrong_service_name（P1）：trace_search 的 service 不在 trace_services 返回的服务名里
- missing_fallback（P1）：404/NOT_FOUND 后没有改用不同 operation 验证
- long_session（P2）：工具调用总数超过 30
- repeated_tool_error（P1）：同一 operation 连续两次返回非空 error

不实现 approval_friction：工具项里没有稳定的只读/审批字段，按状态推断容易误报。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

HUGE_OUTPUT_CHARS = 100 * 1024
CRITICAL_OUTPUT_CHARS = 1024 * 1024
LONG_SESSION_CALLS = 30
LOG_SOURCES_WINDOW = 5  # log_sources 之后再看几个调用
STALE_LOG_SECONDS = 3600  # 最新日志比观察时间早这么多，就是历史日志
BEIJING_TZ = timezone(timedelta(hours=8))
_LOG_TIME_RE = re.compile(
    r"(?<!\d)(20\d{2}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,6})?(?:Z|[+-]\d{2}:?\d{2})?)(?!\d)"
)
ENTRY_RESOLUTION_CALLS = frozenset({"ingresses", "istio_routes", "service_endpoints", "pods", "logs"})
KUBECTL_ENTRY_RESOURCES = ("virtualservice", "ingress", "pods")
FULL_SCAN_RESOURCES = frozenset({
    "pods", "pod", "po", "svc", "services", "service",
    "virtualservice", "virtualservices", "vs", "deployments", "deployment", "deploy",
})


def lint_session(messages: list[dict]) -> list[dict]:
    """检查一次会话，返回 finding 列表，按第一条证据的工具序号排序。"""
    calls = _collect_calls(messages)
    findings = []
    for rule in (
        _duplicate_calls, _log_sources_first, _duplicate_pod_logs,
        _subset_queries, _full_scans, _huge_outputs, _empty_results,
        _stale_log_results, _previous_logs_without_current_check,
        _zero_then_retries, _wrong_service_names, _missing_fallbacks,
        _long_sessions, _repeated_tool_errors,
    ):
        findings.extend(rule(calls))
    return sorted(findings, key=lambda finding: (
        min((item["tool_index"] for item in finding["evidence"]), default=0),
        finding["id"],
    ))


def _collect_calls(messages):
    calls = []
    if not isinstance(messages, list):
        return calls
    for message in messages:
        tools = message.get("tools") if isinstance(message, dict) else None
        if not isinstance(tools, list):
            continue
        for tool in tools:
            if isinstance(tool, dict):
                calls.append(_make_call(len(calls) + 1, tool))
    return calls


def _make_call(index, tool):
    arguments = tool.get("arguments")
    if not isinstance(arguments, dict):
        arguments = {}
    status = tool.get("status")
    if status is None:
        status = tool.get("state")
    error = _error(tool)
    return {
        "index": index,
        "name": str(tool.get("name") or tool.get("operation") or ""),
        "arguments": arguments,
        "key": json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str),
        "result": tool.get("result"),
        "size": _result_size(tool.get("result")),
        "status": status,
        "error": error,
    }


def _result_size(result):
    if result is None:
        return 0
    try:
        return len(json.dumps(result, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return len(str(result))


def _error(tool):
    error = tool.get("error")
    if error:
        return error
    result = tool.get("result")
    if isinstance(result, dict):
        return result.get("error")
    return None


def _error_code(error):
    if isinstance(error, dict):
        return str(error.get("code", "")).strip().lower()
    if isinstance(error, str):
        return error.strip().lower()
    return ""


def _error_status(error):
    return error.get("status") if isinstance(error, dict) else None


def _is_empty_result(result):
    if not isinstance(result, dict):
        return False
    return result.get("data") == [] or result.get("count") == 0 or result.get("total") == 0


def _is_not_found(call):
    if _error_code(call["error"]) == "not_found":
        return True
    return str(call["status"]) == "404" or str(_error_status(call["error"])) == "404"


def _service_names(result):
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        return None
    names = set()
    for item in result["data"]:
        if isinstance(item, str) and item:
            names.add(item)
        elif isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]:
            names.add(item["name"])
    if not result["data"]:
        return set()          # 合法的空列表：后面的 service 一定不在其中
    return names or None      # 列表结构不对（没有 name）时不做判断，避免误报


def _argv(call):
    argv = call["arguments"].get("argv")
    return [str(token) for token in argv] if isinstance(argv, list) else []


def _flag_value(argv, short, long):
    for index, token in enumerate(argv):
        if token in (short, long) and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith(short + "="):
            return token.split("=", 1)[1]
        if token.startswith(long + "="):
            return token.split("=", 1)[1]
    return None


def _has_all_namespaces(argv):
    return any(token in ("-A", "--all-namespaces") or token.startswith("--all-namespaces=")
               for token in argv)


def _scoped_pod_list(arguments):
    return any(arguments.get(key) for key in ("namespace", "namespaces", "node_name"))


def _unscoped_pod_list(arguments):
    return not arguments.get("namespace") and not arguments.get("namespaces")


def _full_scan_reason(call):
    name = call["name"]
    if name == "pod_list" and not _scoped_pod_list(call["arguments"]):
        return "pod_list"
    if name not in ("kubectl", "istioctl"):
        return None
    argv = _argv(call)
    if not _has_all_namespaces(argv):
        return None
    if name == "kubectl" and "get" in argv and any(token in FULL_SCAN_RESOURCES for token in argv):
        return "cli_get"
    if _flag_value(argv, "-o", "--output") in ("yaml", "json"):
        return "cli_yaml"
    return None


def _evidence(call):
    return {
        "tool_index": call["index"],
        "operation": call["name"],
        "arguments": dict(call["arguments"]),
        "result_size": call["size"],
    }


def _finding(rule, severity, message, evidence, suggestion):
    return {"id": rule, "severity": severity, "message": message,
            "evidence": evidence, "suggestion": suggestion}


def _duplicate_calls(calls):
    groups = {}
    for call in calls:
        if call["name"]:
            groups.setdefault((call["name"], call["key"]), []).append(call)
    findings = []
    for (name, _key), group in groups.items():
        if len(group) < 2:
            continue
        findings.append(_finding(
            "duplicate_call", "P1",
            f"{name} 使用相同参数重复调用了 {len(group)} 次",
            [_evidence(call) for call in group],
            "复用第一次的结果，或确认缓存里已经有需要的数据",
        ))
    return findings


def _resolves_entry(call):
    """入口 / 路由 / Pod 解析类调用：结构化工具，或 kubectl 查 virtualservice/ingress/pods"""
    if call["name"] in ENTRY_RESOLUTION_CALLS:
        return True
    if call["name"] != "kubectl":
        return False
    return any(kind in token.lower() for token in _argv(call) for kind in KUBECTL_ENTRY_RESOURCES)


def _log_sources_first(calls):
    """先查了历史日志源，随后才解析域名对应的 Service/Pod：应该反过来"""
    if not calls or calls[0]["name"] != "log_sources":
        return []
    first = calls[0]
    later = next((call for call in calls[1:LOG_SOURCES_WINDOW + 1] if _resolves_entry(call)), None)
    if later is None:
        return []
    return [_finding(
        "log_sources_first", "P1",
        f"log_sources 是第一个工具调用，随后又用 {later['name']} 解析入口/路由/Pod，顺序反了",
        [_evidence(first), _evidence(later)],
        "先解析域名到 Service/Pod，再查历史日志",
    )]


def _duplicate_pod_logs(calls):
    groups = {}
    for call in calls:
        if call["name"] != "logs":
            continue
        namespace, pod = call["arguments"].get("namespace"), call["arguments"].get("pod")
        if not namespace or not pod:
            continue
        groups.setdefault((str(namespace), str(pod)), []).append(call)
    findings = []
    for (namespace, pod), group in groups.items():
        if len(group) < 2:
            continue
        findings.append(_finding(
            "duplicate_pod_logs", "P2",
            f"logs 对 {namespace}/{pod} 调用了 {len(group)} 次（参数不同也算重复）",
            [_evidence(call) for call in group],
            "复用第一次结果或缩小条件",
        ))
    return findings


def _subset_queries(calls):
    findings = []
    unscoped = None
    for call in calls:
        if call["name"] != "ingresses":
            continue
        if not call["arguments"]:
            unscoped = unscoped or call
        elif unscoped and call["arguments"].get("namespace"):
            findings.append(_finding(
                "subset_query", "P1",
                "先 ingresses 全量查询，随后又按 namespace 查询，前一次结果已经覆盖后一次",
                [_evidence(unscoped), _evidence(call)],
                "先确定 namespace 再查；全量 ingresses 为空时不要再按 namespace 重复查",
            ))
            unscoped = None

    unscoped = None
    for call in calls:
        if call["name"] != "pod_list":
            continue
        if _unscoped_pod_list(call["arguments"]):
            unscoped = unscoped or call
        elif unscoped and (call["arguments"].get("namespace") or call["arguments"].get("namespaces")):
            findings.append(_finding(
                "subset_query", "P1",
                "先 pod_list 全量查询，随后又按 namespace/namespaces 查询，前一次结果已经覆盖后一次",
                [_evidence(unscoped), _evidence(call)],
                "先用 namespaces 或已知服务名缩小范围，避免全量 pod_list",
            ))
            unscoped = None
    return findings


def _full_scans(calls):
    findings = []
    for call in calls:
        reason = _full_scan_reason(call)
        if not reason:
            continue
        if reason == "pod_list":
            message = f"pod_list 未指定 namespace/namespaces/node_name，返回 {call['size']} 字符"
            suggestion = "先用 namespaces 或已知服务名缩小范围"
        elif reason == "cli_get":
            message = f"{call['name']} 全量扫描：{' '.join(_argv(call))}"
            suggestion = "优先用结构化目录工具，或加 namespace/label 缩小范围"
        else:
            message = f"{call['name']} 全量输出 YAML/JSON：{' '.join(_argv(call))}"
            suggestion = "用 -o json 配合过滤，或改用结构化工具，避免全量 -o yaml"
        findings.append(_finding("full_scan", "P1", message, [_evidence(call)], suggestion))
    return findings


def _huge_outputs(calls):
    findings = []
    for call in calls:
        if call["size"] > CRITICAL_OUTPUT_CHARS:      # 超过 1MB：几乎肯定把全量结果拉进来了
            severity, limit = "P1", CRITICAL_OUTPUT_CHARS
        elif call["size"] > HUGE_OUTPUT_CHARS:
            severity, limit = "P2", HUGE_OUTPUT_CHARS
        else:
            continue
        findings.append(_finding(
            "huge_output", severity,
            f"单个工具结果 {call['size']} 字符，超过 {limit} 字符",
            [_evidence(call)],
            "加过滤条件或分页，避免把全量结果塞进上下文",
        ))
    return findings


def _empty_results(calls):
    findings = []
    for call in calls:
        if _is_empty_result(call["result"]):
            findings.append(_finding(
                "empty_result", "P2",
                f"{call['name']} 返回空结果（data/count/total 为 0）",
                [_evidence(call)],
                "确认过滤条件是否正确，或换用其他工具交叉验证",
            ))
    return findings


def _parse_log_datetime(value):
    """日志里的时间字符串 -> aware datetime;没有时区按北京时间,解析不了返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("T", " ").replace(",", ".")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=BEIJING_TZ)


def _latest_log_time(result):
    if not isinstance(result, dict):
        return None
    message = result.get("message")
    if not isinstance(message, str):
        return None
    latest = None
    for match in _LOG_TIME_RE.finditer(message):
        parsed = _parse_log_datetime(match.group(1))
        if parsed is not None and (latest is None or parsed > latest):
            latest = parsed
    return latest


def _observed_time(result):
    if not isinstance(result, dict):
        return None
    return _parse_log_datetime(result.get("observed_at"))


def _format_log_time(value):
    return value.astimezone(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _stale_log_results(calls):
    findings = []
    for call in calls:
        if call["name"] not in ("logs", "previous_logs"):
            continue
        latest = _latest_log_time(call["result"])
        observed = _observed_time(call["result"])
        if latest is None or observed is None:
            continue
        age = (observed - latest).total_seconds()
        if age < STALE_LOG_SECONDS:
            continue
        severity = "P1" if call["name"] == "previous_logs" else "P2"
        findings.append(_finding(
            "stale_log_result", severity,
            f"{call['name']} 返回的最新日志时间是 {_format_log_time(latest)}，"
            f"距观察时间 {_format_log_time(observed)} 已 {age / 3600:.1f} 小时",
            [_evidence(call)],
            "历史日志只能说明当时发生过什么；先用 pods 看当前容器启动时间和最近退出时间，"
            "再用 logs 查当前时间窗，确认是否仍在复现，不能直接当作当前根因",
        ))
    return findings


def _previous_logs_without_current_check(calls):
    findings = []
    for call in calls:
        if call["name"] != "previous_logs":
            continue
        namespace = call["arguments"].get("namespace")
        pod = call["arguments"].get("pod")
        checked = any(
            candidate["name"] == "logs"
            and candidate["arguments"].get("namespace") == namespace
            and candidate["arguments"].get("pod") == pod
            and candidate["arguments"].get("previous") not in (True, "true", "1")
            for candidate in calls
        )
        if checked:
            continue
        findings.append(_finding(
            "previous_logs_without_current_check", "P1",
            f"previous_logs 查了 {namespace}/{pod}，但整轮没有用 logs 查这个 Pod 的当前容器日志",
            [_evidence(call)],
            "previous_logs 只说明上次重启原因；对当前问题下结论前，用 logs 查同一 Pod 当前容器"
            "（since 覆盖问题时间窗），确认当前是否复现",
        ))
    return findings


def _zero_then_retries(calls):
    findings = []
    for index, call in enumerate(calls):
        if not call["name"] or not _is_empty_result(call["result"]):
            continue
        retry = next((candidate for candidate in calls[index + 1:]
                      if candidate["name"] == call["name"] and candidate["key"] != call["key"]), None)
        if retry is not None:
            findings.append(_finding(
                "zero_then_retry", "P2",
                f"{call['name']} 空结果后又换参数重试",
                [_evidence(call), _evidence(retry)],
                "先确认参数和权限，避免盲目重试",
            ))
    return findings


def _wrong_service_names(calls):
    findings = []
    latest = None
    for call in calls:
        if call["name"] == "trace_services":
            names = _service_names(call["result"])
            if names is not None:
                latest = (names, call)
            continue
        if call["name"] != "trace_search" or latest is None:
            continue
        service = call["arguments"].get("service")
        if isinstance(service, str) and service not in latest[0]:
            findings.append(_finding(
                "wrong_service_name", "P1",
                f"trace_search 的 service \"{service}\" 不在 trace_services 返回的 {len(latest[0])} 个服务中",
                [_evidence(latest[1]), _evidence(call)],
                "先看 trace_services 的原始返回，确认服务名是否带 deploy-/service- 前缀",
            ))
    return findings


def _missing_fallbacks(calls):
    findings = []
    for index, call in enumerate(calls):
        if not _is_not_found(call):
            continue
        if any(later["name"] != call["name"] for later in calls[index + 1:]):
            continue
        findings.append(_finding(
            "missing_fallback", "P1",
            f"{call['name']} 返回 404/NOT_FOUND 后没有改用不同 operation 验证",
            [_evidence(call)],
            "换用列表、详情或日志等不同操作确认资源是否存在",
        ))
    return findings


def _long_sessions(calls):
    if len(calls) <= LONG_SESSION_CALLS:
        return []
    return [_finding(
        "long_session", "P2",
        f"工具调用总数 {len(calls)}，超过 {LONG_SESSION_CALLS}",
        [_evidence(calls[0]), _evidence(calls[-1])],
        "拆分任务、缩小范围，或先做链路定位再查资源",
    )]


def _repeated_tool_errors(calls):
    findings = []
    run = []
    for call in calls:
        if call["error"] and (not run or run[-1]["name"] == call["name"]):
            run.append(call)
            continue
        if len(run) >= 2:
            findings.append(_run_finding(run))
        run = [call] if call["error"] else []
    if len(run) >= 2:
        findings.append(_run_finding(run))
    return findings


def _run_finding(run):
    return _finding(
        "repeated_tool_error", "P1",
        f"{run[0]['name']} 连续 {len(run)} 次返回错误",
        [_evidence(call) for call in run],
        "停止重试，先检查参数、权限和目标状态",
    )

