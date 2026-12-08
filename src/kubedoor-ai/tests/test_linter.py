"""会话轨迹 Linter 的规则测试：每条规则的正例、反例和真实会话回归。"""
import json

import pytest

from kubedoor_ai.linter import lint_session


def _tool(name, arguments=None, result=None, status="success", error=None, source="kubedoor"):
    return {"name": name, "arguments": {} if arguments is None else arguments,
            "result": result, "status": status, "source": source, "error": error}


def _msg(*tools, role="assistant", run_id="run-1"):
    return {"role": role, "content": "", "tools": list(tools),
            "created_at": "2026-11-27T15:16:44+08:00", "run_id": run_id}


def _hits(messages, rule):
    return [finding for finding in lint_session(messages) if finding["id"] == rule]


def test_duplicate_call_flags_same_operation_and_arguments():
    messages = [
        _msg(_tool("ingresses", {"namespace": "wms"}, {"data": [{"name": "a"}]})),
        _msg(_tool("ingresses", {"namespace": "wms"}, {"data": [{"name": "a"}]})),
    ]
    hits = _hits(messages, "duplicate_call")
    assert len(hits) == 1 and hits[0]["severity"] == "P1"
    assert [item["tool_index"] for item in hits[0]["evidence"]] == [1, 2]
    assert all(item["operation"] == "ingresses" for item in hits[0]["evidence"])


def test_duplicate_call_normalizes_argument_order():
    messages = [
        _msg(_tool("ingresses", {"namespace": "wms", "label": "app"}, {"data": [{"name": "a"}]})),
        _msg(_tool("ingresses", {"label": "app", "namespace": "wms"}, {"data": [{"name": "a"}]})),
    ]
    assert len(_hits(messages, "duplicate_call")) == 1


def test_duplicate_call_ignores_different_arguments_or_operations():
    messages = [
        _msg(_tool("ingresses", {"namespace": "wms"}, {"data": [{"name": "a"}]})),
        _msg(_tool("ingresses", {"namespace": "prod"}, {"data": [{"name": "b"}]})),
        _msg(_tool("pods", {"namespace": "wms"}, {"data": [{"name": "c"}]})),
    ]
    assert not _hits(messages, "duplicate_call")


@pytest.mark.parametrize("name,arguments", [
    ("ingresses", {"namespace": "wms"}),
    ("istio_routes", {"host": "*.example.com"}),
    ("service_endpoints", {"namespace": "wms", "service_name": "wms-api"}),
    ("pods", {"namespace": "wms"}),
    ("logs", {"namespace": "wms", "pod": "wms-api-abc"}),
    ("kubectl", {"argv": ["get", "virtualservice", "-n", "wms"]}),
    ("kubectl", {"argv": ["get", "ingress", "-n", "wms"]}),
    ("kubectl", {"argv": ["get", "pods", "-n", "wms"]}),
])
def test_log_sources_first_flags_each_entry_resolution_call(name, arguments):
    messages = [
        _msg(_tool("log_sources", {}, {"data": [{"id": "ingress"}]})),
        _msg(_tool(name, arguments, {"data": [{"name": "a"}]})),
    ]
    hits = _hits(messages, "log_sources_first")
    assert len(hits) == 1 and hits[0]["severity"] == "P1"
    assert [item["tool_index"] for item in hits[0]["evidence"]] == [1, 2]
    assert hits[0]["suggestion"] == "先解析域名到 Service/Pod，再查历史日志"


def test_log_sources_first_window_is_five_following_calls():
    # 第 5 个后续调用（tool_index 6）还在窗口内
    messages = [_msg(_tool("log_sources", {}, {"data": []}))] + [
        _msg(_tool("api", {"path": f"/{index}"}, {"data": [{"ok": index}]})) for index in range(4)
    ] + [_msg(_tool("pods", {"namespace": "wms"}, {"data": [{"name": "p"}]}))]
    hits = _hits(messages, "log_sources_first")
    assert [item["tool_index"] for item in hits[0]["evidence"]] == [1, 6]


def test_log_sources_first_ignores_other_orders_or_unrelated_calls():
    # log_sources 不是第一个调用
    messages = [
        _msg(_tool("ingresses", {}, {"data": [{"name": "a"}]})),
        _msg(_tool("log_sources", {}, {"data": [{"id": "ingress"}]})),
    ]
    assert not _hits(messages, "log_sources_first")
    # 解析调用排在 5 个之后
    messages = [_msg(_tool("log_sources", {}, {"data": []}))] + [
        _msg(_tool("api", {"path": f"/{index}"}, {"data": [{"ok": index}]})) for index in range(5)
    ] + [_msg(_tool("ingresses", {}, {"data": [{"name": "a"}]}))]
    assert not _hits(messages, "log_sources_first")
    # 随后都是无关调用：kubectl 查 configmaps、链路、架构说明、历史日志本身
    messages = [
        _msg(_tool("log_sources", {}, {"data": [{"id": "ingress"}]})),
        _msg(_tool("kubectl", {"argv": ["get", "configmaps"]}, {"data": []})),
        _msg(_tool("trace_search", {"service": "a"}, {"data": []})),
        _msg(_tool("cluster_architecture", {}, {"architecture": ""})),
        _msg(_tool("log_search", {"source": "ingress"}, {"data": [{"line": "x"}]})),
    ]
    assert not _hits(messages, "log_sources_first")


def test_duplicate_pod_logs_flags_same_pod_even_with_different_arguments():
    messages = [
        _msg(_tool("logs", {"namespace": "wms", "pod": "wms-api-abc", "lines": 200}, {"data": ["a"]})),
        _msg(_tool("pods", {"namespace": "wms"}, {"data": [{"name": "wms-api-abc"}]})),
        _msg(_tool("logs", {"namespace": "wms", "pod": "wms-api-abc", "lines": 500}, {"data": ["b"]})),
        _msg(_tool("logs", {"namespace": "wms", "pod": "wms-api-abc", "lines": 500}, {"data": ["c"]})),
    ]
    hits = _hits(messages, "duplicate_pod_logs")
    assert len(hits) == 1 and hits[0]["severity"] == "P2"
    assert [item["tool_index"] for item in hits[0]["evidence"]] == [1, 3, 4]
    assert hits[0]["suggestion"] == "复用第一次结果或缩小条件"


def test_duplicate_pod_logs_ignores_other_pods_missing_target_or_other_operations():
    messages = [
        _msg(_tool("logs", {"namespace": "wms", "pod": "wms-api-abc"}, {"data": ["a"]})),
        _msg(_tool("logs", {"namespace": "wms", "pod": "wms-api-def"}, {"data": ["b"]})),
        _msg(_tool("logs", {"namespace": "prod", "pod": "wms-api-abc"}, {"data": ["c"]})),
        _msg(_tool("logs", {"namespace": "wms"}, {"data": ["d"]})),
        _msg(_tool("logs", {"pod": "wms-api-abc"}, {"data": ["e"]})),
        _msg(_tool("previous_logs", {"namespace": "wms", "pod": "wms-api-abc"}, {"data": ["f"]})),
        _msg(_tool("previous_logs", {"namespace": "wms", "pod": "wms-api-abc"}, {"data": ["g"]})),
    ]
    assert not _hits(messages, "duplicate_pod_logs")


def test_subset_query_ingresses_then_namespace():
    messages = [
        _msg(_tool("ingresses", {}, {"data": [], "count": 0})),
        _msg(_tool("ingresses", {"namespace": "wms"}, {"data": [], "count": 0})),
    ]
    hits = _hits(messages, "subset_query")
    assert len(hits) == 1 and hits[0]["severity"] == "P1"
    assert [item["tool_index"] for item in hits[0]["evidence"]] == [1, 2]


def test_subset_query_pod_list_then_namespaces():
    messages = [
        _msg(_tool("pod_list", {}, {"data": [{"name": "p1"}]})),
        _msg(_tool("pod_list", {"namespaces": ["wms"]}, {"data": [{"name": "p2"}]})),
    ]
    hits = _hits(messages, "subset_query")
    assert len(hits) == 1
    assert [item["tool_index"] for item in hits[0]["evidence"]] == [1, 2]


def test_subset_query_ignores_scoped_or_reversed_order():
    messages = [
        _msg(_tool("pod_list", {"namespace": "wms"}, {"data": [{"name": "a"}]})),
        _msg(_tool("pod_list", {"namespace": "prod"}, {"data": [{"name": "b"}]})),
        _msg(_tool("pod_list", {}, {"data": [{"name": "c"}]})),
        _msg(_tool("ingresses", {"namespace": "wms"}, {"data": [{"name": "d"}]})),
        _msg(_tool("ingresses", {}, {"data": [{"name": "e"}]})),
    ]
    assert not _hits(messages, "subset_query")


@pytest.mark.parametrize("name,arguments", [
    ("pod_list", {}),
    ("kubectl", {"argv": ["get", "pods", "-A"]}),
    ("kubectl", {"argv": ["get", "svc", "-A"]}),
    ("kubectl", {"argv": ["get", "virtualservice", "-A", "-o", "yaml"]}),
    ("kubectl", {"argv": ["get", "deployments", "--all-namespaces", "--output=json"]}),
    ("istioctl", {"argv": ["proxy-config", "clusters", "-A", "-o", "json"]}),
])
def test_full_scan_flags(name, arguments):
    hits = _hits([_msg(_tool(name, arguments, {"data": []}))], "full_scan")
    assert len(hits) == 1 and hits[0]["severity"] == "P1"


@pytest.mark.parametrize("name,arguments", [
    ("pod_list", {"namespace": "wms"}),
    ("pod_list", {"namespaces": ["wms"]}),
    ("pod_list", {"node_name": "node-1"}),
    ("kubectl", {"argv": ["get", "pods", "-n", "wms", "-o", "yaml"]}),
    ("kubectl", {"argv": ["get", "configmaps", "-A"]}),
    ("kubectl", {"argv": ["describe", "pods", "-A"]}),
    ("istioctl", {"argv": ["proxy-config", "clusters", "pod", "-o", "json"]}),
])
def test_full_scan_ignores_scoped_or_unrelated(name, arguments):
    assert not _hits([_msg(_tool(name, arguments, {"data": []}))], "full_scan")


def test_huge_output_over_100kb():
    big = {"data": "x" * (100 * 1024)}
    hits = _hits([_msg(_tool("api", {"path": "/x"}, big))], "huge_output")
    assert len(hits) == 1 and hits[0]["severity"] == "P2"
    assert hits[0]["evidence"][0]["result_size"] > 100 * 1024
    assert "加过滤条件或分页" in hits[0]["suggestion"]


def test_huge_output_over_1mb_is_p1():
    big = {"data": "x" * (1024 * 1024)}
    hits = _hits([_msg(_tool("api", {"path": "/x"}, big))], "huge_output")
    assert len(hits) == 1 and hits[0]["severity"] == "P1"
    assert hits[0]["evidence"][0]["result_size"] > 1024 * 1024
    assert "加过滤条件或分页" in hits[0]["suggestion"]


def test_huge_output_exactly_1mb_stays_p2():
    # 序列化后恰好 1MB：没有「超过」，仍是 P2
    big = {"data": "x" * (1024 * 1024 - len('{"data": ""}'))}
    hits = _hits([_msg(_tool("api", {}, big))], "huge_output")
    assert len(hits) == 1 and hits[0]["severity"] == "P2"
    assert hits[0]["evidence"][0]["result_size"] == 1024 * 1024


def test_huge_output_ignores_small_result():
    assert not _hits([_msg(_tool("api", {}, {"data": "small"}))], "huge_output")


@pytest.mark.parametrize("result", [{"data": []}, {"count": 0}, {"total": 0}])
def test_empty_result(result):
    hits = _hits([_msg(_tool("api", {}, result))], "empty_result")
    assert len(hits) == 1 and hits[0]["severity"] == "P2"


@pytest.mark.parametrize("result", [
    {"data": [{"name": "a"}]}, {"count": 1}, {"total": 5}, {"data": None},
    None, "ok", {"success": True},
])
def test_empty_result_ignores_non_empty(result):
    assert not _hits([_msg(_tool("api", {}, result))], "empty_result")


def test_zero_then_retry_flags_changed_arguments():
    messages = [
        _msg(_tool("ingresses", {}, {"data": []})),
        _msg(_tool("ingresses", {"namespace": "wms"}, {"data": [{"name": "a"}]})),
    ]
    hits = _hits(messages, "zero_then_retry")
    assert len(hits) == 1 and hits[0]["severity"] == "P2"
    assert [item["tool_index"] for item in hits[0]["evidence"]] == [1, 2]


def test_zero_then_retry_ignores_same_arguments_other_operation_or_non_empty():
    messages = [
        _msg(_tool("ingresses", {}, {"data": []})),
        _msg(_tool("ingresses", {}, {"data": []})),
        _msg(_tool("pods", {"namespace": "wms"}, {"data": [{"name": "a"}]})),
        _msg(_tool("api", {"path": "/a"}, {"data": [{"name": "a"}]})),
        _msg(_tool("api", {"path": "/b"}, {"data": [{"name": "b"}]})),
    ]
    assert not _hits(messages, "zero_then_retry")


def test_wrong_service_name_uses_trace_services_result():
    messages = [
        _msg(_tool("trace_services", {}, {"data": [
            "deploy-wms-api-gateway", "deploy-wms-account-service"]})),
        _msg(_tool("trace_search", {"service": "wms-api-gateway"}, {"data": [], "count": 0})),
    ]
    hits = _hits(messages, "wrong_service_name")
    assert len(hits) == 1 and hits[0]["severity"] == "P1"
    assert [item["tool_index"] for item in hits[0]["evidence"]] == [1, 2]


def test_wrong_service_name_accepts_object_items_and_matches():
    messages = [
        _msg(_tool("trace_services", {}, {"data": [{"name": "deploy-wms-api-gateway"}]})),
        _msg(_tool("trace_search", {"service": "deploy-wms-api-gateway"}, {"data": [{"trace": "x"}]})),
    ]
    assert not _hits(messages, "wrong_service_name")


def test_wrong_service_name_ignores_missing_list_or_service_argument():
    messages = [
        _msg(_tool("trace_search", {"service": "wms-api-gateway"}, {"data": []})),
        _msg(_tool("trace_services", {}, {"data": {"items": []}})),
        _msg(_tool("trace_search", {"service": "anything"}, {"data": []})),
        _msg(_tool("trace_search", {"path": "/api"}, {"data": []})),
    ]
    assert not _hits(messages, "wrong_service_name")


def test_wrong_service_name_treats_empty_trace_services_as_empty_list():
    messages = [
        _msg(_tool("trace_services", {}, {"data": []})),
        _msg(_tool("trace_search", {"service": "wms-api-gateway"}, {"data": []})),
    ]
    assert len(_hits(messages, "wrong_service_name")) == 1


def test_wrong_service_name_ignores_unexpected_item_shape():
    messages = [
        _msg(_tool("trace_services", {}, {"data": [{"service_name": "x"}]})),
        _msg(_tool("trace_search", {"service": "wms-api-gateway"}, {"data": []})),
    ]
    assert not _hits(messages, "wrong_service_name")


def test_missing_fallback_when_not_found_is_last():
    messages = [_msg(_tool("deployment", {"namespace": "wms", "name": "missing"},
                         {"success": False}, status="failed", error={"code": "NOT_FOUND"}))]
    hits = _hits(messages, "missing_fallback")
    assert len(hits) == 1 and hits[0]["severity"] == "P1"


def test_missing_fallback_accepts_http_404_status():
    messages = [_msg(_tool("api", {"path": "/x"}, {"success": False}, status=404,
                         error={"code": "API_ERROR"}))]
    assert len(_hits(messages, "missing_fallback")) == 1


def test_missing_fallback_ignores_other_errors_and_when_fallback_exists():
    messages = [
        _msg(_tool("api", {"path": "/x"}, {"success": False}, status=500,
             error={"code": "INTERNAL"})),
        _msg(_tool("deployment", {"name": "missing"}, {"success": False}, status=404,
             error={"code": "NOT_FOUND"})),
        _msg(_tool("pods", {"namespace": "wms"}, {"data": [{"name": "a"}]})),
    ]
    assert not _hits(messages, "missing_fallback")


def test_missing_fallback_still_flags_when_only_same_operation_follows():
    messages = [
        _msg(_tool("deployment", {"name": "missing"}, {"success": False}, status=404,
             error={"code": "NOT_FOUND"})),
        _msg(_tool("deployment", {"name": "missing"}, {"success": False}, status=404,
             error={"code": "NOT_FOUND"})),
    ]
    hits = _hits(messages, "missing_fallback")
    # 两次 404 都没有不同 operation 兜底，各自报一条
    assert [item["tool_index"] for hit in hits for item in hit["evidence"]] == [1, 2]


def test_long_session_over_30_calls():
    tools = [_tool("pods", {"namespace": "wms", "offset": index},
                   {"data": [{"name": f"p{index}"}]}) for index in range(31)]
    hits = _hits([_msg(*tools)], "long_session")
    assert len(hits) == 1 and hits[0]["severity"] == "P2"


def test_long_session_ignores_30_calls():
    tools = [_tool("pods", {"namespace": "wms", "offset": index},
                   {"data": [{"name": f"p{index}"}]}) for index in range(30)]
    assert not _hits([_msg(*tools)], "long_session")


def test_repeated_tool_error_flags_consecutive_failures():
    messages = [
        _msg(_tool("kubectl", {"argv": ["get", "pods"]}, {"success": False}, status="failed",
             error={"code": "TIMEOUT"})),
        _msg(_tool("kubectl", {"argv": ["get", "pods"]}, {"success": False}, status="failed",
             error={"code": "TIMEOUT"})),
    ]
    hits = _hits(messages, "repeated_tool_error")
    assert len(hits) == 1 and hits[0]["severity"] == "P1"
    assert [item["tool_index"] for item in hits[0]["evidence"]] == [1, 2]


def test_repeated_tool_error_ignores_other_patterns():
    messages = [
        _msg(_tool("kubectl", {"argv": ["get", "pods"]}, {"success": False}, error={"code": "TIMEOUT"})),
        _msg(_tool("api", {"path": "/x"}, {"success": False}, error={"code": "TIMEOUT"})),
        _msg(_tool("kubectl", {"argv": ["get", "pods"]}, {"success": False}, error={"code": "TIMEOUT"})),
        _msg(_tool("kubectl", {"argv": ["get", "pods"]}, {"success": False}, error={})),
        _msg(_tool("kubectl", {"argv": ["get", "pods"]}, {"success": False}, error={})),
    ]
    assert not _hits(messages, "repeated_tool_error")


def test_stale_log_result_flags_previous_logs_older_than_an_hour():
    messages = [
        _msg(_tool("previous_logs", {"namespace": "wms", "pod": "api-1"}, {
            "message": "2026-12-07 23:20:46,628 ERROR redis read-only",
            "success": True,
            "observed_at": "2026-12-08T07:26:37+00:00",
        }))
    ]
    hits = _hits(messages, "stale_log_result")
    assert len(hits) == 1 and hits[0]["severity"] == "P1"
    assert "2026-12-07 23:20:46" in hits[0]["message"]
    assert "历史日志" in hits[0]["suggestion"]


def test_stale_log_result_flags_current_logs_as_p2_when_old():
    messages = [
        _msg(_tool("logs", {"namespace": "wms", "pod": "api-1"}, {
            "message": "2026-12-07 23:20:46 ERROR old",
            "success": True,
            "observed_at": "2026-12-08T07:26:37+00:00",
        }))
    ]
    hits = _hits(messages, "stale_log_result")
    assert len(hits) == 1 and hits[0]["severity"] == "P2"


def test_stale_log_result_ignores_logs_inside_the_current_window():
    messages = [
        _msg(_tool("logs", {"namespace": "wms", "pod": "api-1"}, {
            "message": "2026-12-08 15:25:44 ERROR current",
            "success": True,
            "observed_at": "2026-12-08T07:26:18+00:00",
        }))
    ]
    assert not _hits(messages, "stale_log_result")


def test_previous_logs_without_current_check_flags_missing_current_logs():
    messages = [
        _msg(_tool("previous_logs", {"namespace": "wms", "pod": "api-1"}, {
            "message": "2026-12-07 23:20:46 ERROR old",
            "success": True,
            "observed_at": "2026-12-08T07:26:37+00:00",
        }))
    ]
    hits = _hits(messages, "previous_logs_without_current_check")
    assert len(hits) == 1 and hits[0]["severity"] == "P1"


def test_previous_logs_with_current_logs_is_not_flagged():
    messages = [
        _msg(_tool("previous_logs", {"namespace": "wms", "pod": "api-1"}, {
            "message": "2026-12-07 23:20:46 ERROR old",
            "success": True,
            "observed_at": "2026-12-08T07:26:37+00:00",
        })),
        _msg(_tool("logs", {"namespace": "wms", "pod": "api-1"}, {
            "message": "2026-12-08 15:25:44 ERROR current",
            "success": True,
            "observed_at": "2026-12-08T07:26:40+00:00",
        })),
    ]
    assert not _hits(messages, "previous_logs_without_current_check")


def test_finding_shape_and_tool_index_are_global_across_messages():
    messages = [
        _msg(_tool("namespaces", {}, {"data": [{"name": "wms"}]}), run_id="run-1"),
        _msg(_tool("ingresses", {}, {"data": []}),
             _tool("ingresses", {"namespace": "wms"}, {"data": []}), run_id="run-2"),
    ]
    findings = lint_session(messages)
    assert findings
    assert all(set(finding) == {"id", "severity", "message", "evidence", "suggestion"}
               for finding in findings)
    assert all(set(item) == {"tool_index", "operation", "arguments", "result_size"}
               for finding in findings for item in finding["evidence"])
    subset = next(finding for finding in findings if finding["id"] == "subset_query")
    assert [item["tool_index"] for item in subset["evidence"]] == [2, 3]


def test_lint_session_skips_malformed_input_and_does_not_mutate():
    messages = [
        {"role": "assistant", "tools": "not-a-list"},
        {"role": "assistant", "tools": [None, "x", {"name": "pods"}]},
        _msg(_tool("pods", {"namespace": "wms"}, {"data": [{"name": "a"}]})),
    ]
    snapshot = json.dumps(messages, ensure_ascii=False, sort_keys=True)
    findings = lint_session(messages)
    assert json.dumps(messages, ensure_ascii=False, sort_keys=True) == snapshot
    assert not _hits(messages, "long_session")
    assert findings == []


def test_real_session_regression():
    messages = [
        _msg(_tool("namespaces", {}, {"data": [{"name": "wms"}]})),
        _msg(_tool("ingresses", {}, {"data": [], "count": 0})),
        _msg(_tool("ingresses", {"namespace": "wms"}, {"data": [], "count": 0})),
        _msg(_tool("pod_list", {}, {"data": [{"name": "pod-1"}]})),
        _msg(_tool("kubectl", {"argv": ["get", "svc", "-A"]}, {"data": []})),
        _msg(_tool("kubectl", {"argv": ["get", "virtualservice", "-A", "-o", "yaml"]}, {"data": []})),
        _msg(_tool("pods", {"namespace": "wms"}, {"data": [{"name": "deploy-wms-api-gateway-abc"}]})),
        _msg(_tool("trace_services", {}, {"data": ["deploy-wms-api-gateway"]})),
        _msg(_tool("trace_search", {"service": "wms-api-gateway"}, {"data": [], "count": 0})),
    ]
    findings = lint_session(messages)
    ids = {finding["id"] for finding in findings}
    assert {"subset_query", "full_scan", "wrong_service_name"} <= ids
    assert not any(item["operation"] in ("namespaces", "pods")
                   for finding in findings for item in finding["evidence"])
    wrong = next(finding for finding in findings if finding["id"] == "wrong_service_name")
    assert [item["tool_index"] for item in wrong["evidence"]] == [8, 9]


