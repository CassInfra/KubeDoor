"""pod-mgr.py：/api/pod/get_logs、/api/pod/get_previous_logs 的容器 / 时间窗口 / grep / 字节上限。

按路径加载 pod-mgr.py，K8sClientManager 换成假的，请求走真实的 FastAPI 路由（含参数解析）。
"""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from kubernetes_asyncio.client.rest import ApiException

from conftest import AGENT_ROOT, load_module

TOKEN = {"X-Kubedoor-Internal-Token": "test-internal-token"}
QUERY = {"env": "prod", "ns": "default", "pod": "app-1"}


@pytest.fixture
def pod_mgr(monkeypatch):
    """K8sClientManager 换成假的：v1 上两个方法都是 AsyncMock，记录调用参数"""
    v1 = SimpleNamespace(
        read_namespaced_pod=AsyncMock(return_value=object()),
        read_namespaced_pod_log=AsyncMock(return_value=""),
    )

    class FakeK8s:
        async def __aenter__(self):
            return SimpleNamespace(core_v1=v1, core_v1_api=v1)

        async def __aexit__(self, *args):
            return False

    monkeypatch.setenv("KUBEDOOR_INTERNAL_TOKEN", "test-internal-token")
    fake_utils = ModuleType("utils")
    fake_utils.OSS_URL = None
    fake_utils.send_msg = Mock()
    monkeypatch.setitem(sys.modules, "utils", fake_utils)
    internal_auth = load_module("logs_test_internal_auth", AGENT_ROOT / "func_manager" / "internal_auth.py")
    oss_url = load_module("logs_test_oss_url", AGENT_ROOT / "func_manager" / "oss_url.py")
    package = ModuleType("func_manager")
    package.__path__ = [str(AGENT_ROOT / "func_manager")]
    package.internal_auth = internal_auth
    package.oss_url = oss_url
    monkeypatch.setitem(sys.modules, "func_manager", package)
    monkeypatch.setitem(sys.modules, "func_manager.internal_auth", internal_auth)
    monkeypatch.setitem(sys.modules, "func_manager.oss_url", oss_url)
    scheduler = ModuleType("func_manager.k8s_node_scheduler")
    scheduler.K8sNodeScheduler = object
    monkeypatch.setitem(sys.modules, "func_manager.k8s_node_scheduler", scheduler)
    manager = ModuleType("k8s_client_manager")
    manager.K8sClientManager = FakeK8s
    manager.load_incluster_config = lambda: None
    monkeypatch.setitem(sys.modules, "k8s_client_manager", manager)
    module = load_module("logs_test_pod_mgr", AGENT_ROOT / "pod-mgr.py")
    return SimpleNamespace(module=module, v1=v1)


def get(pod_mgr, path, **params):
    """走真实的 FastAPI 路由，返回 (状态码, JSON)"""
    with TestClient(pod_mgr.module.app) as client:
        response = client.get(path, params={**QUERY, **params}, headers=TOKEN)
    return response.status_code, response.json()


def log_kwargs(pod_mgr):
    pod_mgr.v1.read_namespaced_pod_log.assert_awaited_once()
    return pod_mgr.v1.read_namespaced_pod_log.await_args.kwargs


# ---------------------------------------------------------------------- get_logs：传给 K8S 的参数


def test_get_logs_defaults_to_last_100_lines_without_container_or_window(pod_mgr):
    pod_mgr.v1.read_namespaced_pod_log.return_value = "line-1\nline-2\n"
    status, body = get(pod_mgr, "/api/pod/get_logs")
    assert status == 200
    assert body == {"message": "line-1\nline-2", "success": True, "truncated": False}
    assert log_kwargs(pod_mgr) == {
        "name": "app-1", "namespace": "default", "container": None, "tail_lines": 100,
        "previous": None, "since_seconds": None, "_request_timeout": 30,
    }


def test_get_logs_forwards_container_lines_and_since_seconds(pod_mgr):
    pod_mgr.v1.read_namespaced_pod_log.return_value = "x\n"
    status, body = get(pod_mgr, "/api/pod/get_logs", container="sidecar", lines=50, since_seconds=3600)
    assert status == 200 and body["message"] == "x"
    kwargs = log_kwargs(pod_mgr)
    assert (kwargs["container"], kwargs["tail_lines"], kwargs["since_seconds"], kwargs["previous"]) == ("sidecar", 50, 3600, None)


def test_get_logs_empty_container_means_the_default_container(pod_mgr):
    pod_mgr.v1.read_namespaced_pod_log.return_value = "x\n"
    status, _ = get(pod_mgr, "/api/pod/get_logs", container="")
    assert status == 200 and log_kwargs(pod_mgr)["container"] is None


def test_get_logs_previous_reads_the_last_terminated_container(pod_mgr):
    pod_mgr.v1.read_namespaced_pod_log.return_value = "crash\n"
    status, body = get(pod_mgr, "/api/pod/get_logs", previous="true")
    assert status == 200 and body["message"] == "crash"
    assert log_kwargs(pod_mgr)["previous"] is True


# ---------------------------------------------------------------------- get_logs：grep / limit_bytes


def test_get_logs_grep_keeps_only_matching_lines_case_sensitively(pod_mgr):
    pod_mgr.v1.read_namespaced_pod_log.return_value = "INFO ok\nWARN slow\ninfo again\n"
    status, body = get(pod_mgr, "/api/pod/get_logs", grep="INFO")
    assert status == 200
    assert body == {"message": "INFO ok", "success": True, "truncated": False}
    status, body = get(pod_mgr, "/api/pod/get_logs", grep="nothing-here")
    assert status == 200
    assert body == {"message": "", "success": True, "truncated": False}


def test_get_logs_limit_bytes_stops_at_a_line_boundary_and_explains(pod_mgr):
    # 每行 100 字节：第一行 100，之后每行多 1 个换行 = 101；1024 放得下 10 行(1009)，第 11 行放不下
    pod_mgr.v1.read_namespaced_pod_log.return_value = "".join(f"line-{i:03d} ".ljust(100, "x") + "\n" for i in range(20))
    status, body = get(pod_mgr, "/api/pod/get_logs", limit_bytes=1024)
    assert status == 200
    assert body["success"] is True and body["truncated"] is True
    assert len(body["message"].split("\n")) == 10
    assert len(body["message"].encode("utf-8")) == 1009
    assert "1024" in body["hint"] and "省略 10 行" in body["hint"]


def test_get_logs_limit_bytes_counts_utf8_bytes_not_characters(pod_mgr):
    # 每行 50 个汉字 = 150 字节：1024 放得下 6 行(150 + 5×151 = 905)；按字数算能放 20 行
    pod_mgr.v1.read_namespaced_pod_log.return_value = ("中" * 50 + "\n") * 200
    status, body = get(pod_mgr, "/api/pod/get_logs", limit_bytes=1024)
    assert status == 200 and body["truncated"] is True
    assert len(body["message"].split("\n")) == 6


def test_get_logs_grep_runs_before_the_byte_limit(pod_mgr):
    pod_mgr.v1.read_namespaced_pod_log.return_value = "".join(f"noise {i}\n" for i in range(50)) + "ERROR boom\n"
    status, body = get(pod_mgr, "/api/pod/get_logs", grep="ERROR", limit_bytes=1024)
    assert status == 200 and body == {"message": "ERROR boom", "success": True, "truncated": False}


def test_filter_logs_keeps_blank_lines_and_drops_only_the_trailing_newline(pod_mgr):
    module = pod_mgr.module
    assert module._filter_logs("a\n\nb\n", None, module.LOG_LIMIT_BYTES_DEFAULT) == ("a\n\nb", False, None)
    assert module._filter_logs("", None, module.LOG_LIMIT_BYTES_DEFAULT) == ("", False, None)
    assert module._filter_logs("a\nb", None, module.LOG_LIMIT_BYTES_DEFAULT) == ("a\nb", False, None)


# ---------------------------------------------------------------------- 参数校验


@pytest.mark.parametrize("params, name", [
    ({"lines": 0}, "lines"),
    ({"lines": 5001}, "lines"),
    ({"since_seconds": 0}, "since_seconds"),
    ({"since_seconds": 604801}, "since_seconds"),
    ({"limit_bytes": 1023}, "limit_bytes"),
    ({"limit_bytes": 1048577}, "limit_bytes"),
    ({"grep": "x" * 201}, "grep"),
    ({"grep": "bad\npattern"}, "grep"),
    ({"grep": "bad\x00pattern"}, "grep"),
    ({"grep": "bad\x7fpattern"}, "grep"),
])
def test_get_logs_rejects_out_of_range_params_without_calling_kubernetes(pod_mgr, params, name):
    status, body = get(pod_mgr, "/api/pod/get_logs", **params)
    assert status == 400
    assert body["success"] is False and name in body["message"]
    pod_mgr.v1.read_namespaced_pod_log.assert_not_awaited()


def test_get_logs_accepts_the_range_boundaries(pod_mgr):
    pod_mgr.v1.read_namespaced_pod_log.return_value = "ok\n"
    for params in ({"lines": 1}, {"lines": 5000}, {"since_seconds": 1}, {"since_seconds": 604800},
                   {"limit_bytes": 1024}, {"limit_bytes": 1048576}):
        status, body = get(pod_mgr, "/api/pod/get_logs", **params)
        assert status == 200 and body["message"] == "ok", params

    pod_mgr.v1.read_namespaced_pod_log.return_value = "x" * 200 + "\n"
    status, body = get(pod_mgr, "/api/pod/get_logs", grep="x" * 200)
    assert status == 200 and body["message"] == "x" * 200


# ---------------------------------------------------------------------- 错误码


@pytest.mark.parametrize("api_status", [400, 404])
def test_get_logs_previous_without_a_previous_container_is_a_clear_404(pod_mgr, api_status):
    pod_mgr.v1.read_namespaced_pod_log.side_effect = ApiException(status=api_status, reason="Bad Request")
    status, body = get(pod_mgr, "/api/pod/get_logs", previous="true")
    assert status == 404
    assert body == {"message": "Pod [app-1] 没有重启前的日志记录，可能该pod从未重启过", "success": False}
    assert log_kwargs(pod_mgr)["previous"] is True


def test_get_logs_api_error_for_the_current_container_is_not_a_missing_previous_container(pod_mgr):
    pod_mgr.v1.read_namespaced_pod_log.side_effect = ApiException(status=400, reason="Bad Request")
    status, body = get(pod_mgr, "/api/pod/get_logs")
    assert status == 500 and body["message"] == "获取Pod日志失败: " + str(ApiException(status=400, reason="Bad Request"))


def test_get_logs_server_error_stays_500(pod_mgr):
    pod_mgr.v1.read_namespaced_pod_log.side_effect = ApiException(status=500, reason="Internal Server Error")
    status, body = get(pod_mgr, "/api/pod/get_logs")
    assert status == 500 and body["message"].startswith("获取Pod日志失败")


def test_get_logs_when_the_pod_is_missing_does_not_read_logs(pod_mgr):
    pod_mgr.v1.read_namespaced_pod.side_effect = Exception("not found")
    status, body = get(pod_mgr, "/api/pod/get_logs")
    assert status == 500 and body["message"] == "在命名空间 [default] 中未找到pod [app-1]"
    pod_mgr.v1.read_namespaced_pod_log.assert_not_awaited()


# ---------------------------------------------------------------------- get_previous_logs


def test_previous_logs_fixes_previous_true_and_shares_the_filters(pod_mgr):
    pod_mgr.v1.read_namespaced_pod_log.return_value = "INFO a\nERROR b\nERROR c\n"
    status, body = get(pod_mgr, "/api/pod/get_previous_logs", container="app", lines=20, since_seconds=60, grep="ERROR")
    assert status == 200
    assert body["message"] == "ERROR b\nERROR c"
    assert body["success"] is True and body["truncated"] is False
    assert body["pod_context"]["previous"] is True and body["pod_context"]["historical"] is True
    assert "不能直接当作当前故障的根因" in body["warning"]
    kwargs = log_kwargs(pod_mgr)
    assert (kwargs["previous"], kwargs["container"], kwargs["tail_lines"], kwargs["since_seconds"]) == (True, "app", 20, 60)


def test_previous_logs_marks_historical_and_explains_container_times(pod_mgr):
    pod_mgr.v1.read_namespaced_pod.return_value = SimpleNamespace(
        status=SimpleNamespace(
            container_statuses=[
                SimpleNamespace(
                    name="app",
                    ready=True,
                    restart_count=4,
                    state=SimpleNamespace(running=SimpleNamespace(started_at="2026-12-07T15:22:19Z")),
                    last_state=SimpleNamespace(
                        terminated=SimpleNamespace(
                            reason="Error",
                            exit_code=1,
                            started_at="2026-12-07T15:15:56Z",
                            finished_at="2026-12-07T15:20:46Z",
                        )
                    ),
                )
            ]
        )
    )
    pod_mgr.v1.read_namespaced_pod_log.return_value = "2026-12-07 23:20:46,628 ERROR redis read-only\n"
    status, body = get(pod_mgr, "/api/pod/get_previous_logs")
    assert status == 200
    context = body["pod_context"]
    assert context["previous"] is True and context["historical"] is True
    assert context["container_started_at"] == "2026-12-07 23:22:19"
    assert context["last_terminated_at"] == "2026-12-07 23:20:46"
    assert context["restart_count"] == 4
    assert context["log_time_range"] == {"first": "2026-12-07 23:20:46", "last": "2026-12-07 23:20:46"}
    assert "不能直接当作当前故障的根因" in body["warning"]


def test_current_logs_report_their_time_range_and_container_start(pod_mgr):
    pod_mgr.v1.read_namespaced_pod.return_value = SimpleNamespace(
        status=SimpleNamespace(
            container_statuses=[
                SimpleNamespace(
                    name="app",
                    ready=True,
                    restart_count=0,
                    state=SimpleNamespace(running=SimpleNamespace(started_at="2026-12-08T07:00:00Z")),
                    last_state=None,
                )
            ]
        )
    )
    pod_mgr.v1.read_namespaced_pod_log.return_value = "2026-12-08 15:25:44 ERROR boom\n"
    status, body = get(pod_mgr, "/api/pod/get_logs")
    assert status == 200
    context = body["pod_context"]
    assert context["previous"] is False and context["historical"] is False
    assert context["container_started_at"] == "2026-12-08 15:00:00"
    assert context["log_time_range"] == {"first": "2026-12-08 15:25:44", "last": "2026-12-08 15:25:44"}


def test_current_logs_older_than_the_container_start_are_historical(pod_mgr):
    pod_mgr.v1.read_namespaced_pod.return_value = SimpleNamespace(
        status=SimpleNamespace(
            container_statuses=[
                SimpleNamespace(
                    name="app",
                    ready=True,
                    restart_count=1,
                    state=SimpleNamespace(running=SimpleNamespace(started_at="2026-12-08T07:00:00Z")),
                    last_state=None,
                )
            ]
        )
    )
    pod_mgr.v1.read_namespaced_pod_log.return_value = "2026-12-07 23:20:46 ERROR old\n"
    status, body = get(pod_mgr, "/api/pod/get_logs")
    assert status == 200
    assert body["pod_context"]["historical"] is True


def test_previous_logs_limit_bytes_truncates_like_get_logs(pod_mgr):
    pod_mgr.v1.read_namespaced_pod_log.return_value = ("y" * 100 + "\n") * 20
    status, body = get(pod_mgr, "/api/pod/get_previous_logs", limit_bytes=1024)
    assert status == 200 and body["truncated"] is True and body["hint"]
    assert len(body["message"].split("\n")) == 10


@pytest.mark.parametrize("api_status", [400, 404])
def test_previous_logs_without_a_previous_container_is_a_clear_404(pod_mgr, api_status):
    pod_mgr.v1.read_namespaced_pod_log.side_effect = ApiException(status=api_status, reason="Bad Request")
    status, body = get(pod_mgr, "/api/pod/get_previous_logs")
    assert status == 404
    assert body == {"message": "Pod [app-1] 没有重启前的日志记录，可能该pod从未重启过", "success": False}
    assert log_kwargs(pod_mgr)["previous"] is True


def test_previous_logs_server_error_is_not_reported_as_missing(pod_mgr):
    pod_mgr.v1.read_namespaced_pod_log.side_effect = ApiException(status=500, reason="Internal Server Error")
    status, body = get(pod_mgr, "/api/pod/get_previous_logs")
    assert status == 500 and body["message"].startswith("获取Pod重启前日志失败")


def test_previous_logs_rejects_bad_params_the_same_way(pod_mgr):
    status, body = get(pod_mgr, "/api/pod/get_previous_logs", grep="x" * 201)
    assert status == 400 and "grep" in body["message"]
    pod_mgr.v1.read_namespaced_pod_log.assert_not_awaited()