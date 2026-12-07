"""Load agent modules in isolation from similarly named master modules."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest


AGENT_ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def jvm_module():
    return load_module("agent_test_jvm_config", AGENT_ROOT / "func_manager" / "jvm_config.py")


@pytest.fixture
def admission_module(monkeypatch, jvm_module):
    fake_utils = ModuleType("utils")
    fake_utils.PROM_K8S_TAG_VALUE = "test-cluster"
    fake_utils.send_msg = Mock()
    monkeypatch.setitem(sys.modules, "utils", fake_utils)
    package = ModuleType("func_manager")
    package.__path__ = [str(AGENT_ROOT / "func_manager")]
    monkeypatch.setitem(sys.modules, "func_manager", package)
    monkeypatch.setitem(sys.modules, "func_manager.jvm_config", jvm_module)
    return load_module("agent_test_admission", AGENT_ROOT / "func_manager" / "admis_service.py")


@pytest.fixture
def workload_modules(monkeypatch):
    """workload_status / workload_cache / workload_streamer,挂在假的 func_manager 包下加载"""
    from types import SimpleNamespace

    package = ModuleType("func_manager")
    package.__path__ = [str(AGENT_ROOT / "func_manager")]
    monkeypatch.setitem(sys.modules, "func_manager", package)
    status = load_module("func_manager.workload_status", AGENT_ROOT / "func_manager" / "workload_status.py")
    monkeypatch.setitem(sys.modules, "func_manager.workload_status", status)
    cache = load_module("agent_test_workload_cache", AGENT_ROOT / "func_manager" / "workload_cache.py")
    streamer = load_module("agent_test_workload_streamer", AGENT_ROOT / "func_manager" / "workload_streamer.py")
    return SimpleNamespace(status=status, cache=cache, streamer=streamer)


@pytest.fixture
def mcp_module(monkeypatch, workload_modules, client_manager_module):
    from unittest.mock import AsyncMock

    monkeypatch.setitem(sys.modules, "k8s_client_manager", client_manager_module)
    fake_utils = ModuleType("utils")
    fake_utils.parse_cpu = Mock(return_value=0)
    fake_utils.parse_memory = Mock(return_value=0)
    monkeypatch.setitem(sys.modules, "utils", fake_utils)
    res_package = ModuleType("res_manager")
    res_package.__path__ = []
    pod_manager = ModuleType("res_manager.pod_manager")
    pod_manager._list_pod_metrics = AsyncMock(return_value={})
    monkeypatch.setitem(sys.modules, "res_manager", res_package)
    monkeypatch.setitem(sys.modules, "res_manager.pod_manager", pod_manager)
    return load_module("agent_test_mcp_service", AGENT_ROOT / "func_manager" / "mcp_service.py")


@pytest.fixture
def client_manager_module():
    return load_module("agent_test_k8s_client_manager", AGENT_ROOT / "k8s_client_manager.py")


@pytest.fixture
def pod_exec_module():
    return load_module("agent_test_pod_exec", AGENT_ROOT / "func_manager" / "pod_exec.py")


@pytest.fixture
def pod_log_stream_module():
    return load_module("agent_test_pod_log_stream", AGENT_ROOT / "func_manager" / "pod_log_stream.py")


@pytest.fixture
def coredns_module():
    return load_module("agent_test_coredns_manager", AGENT_ROOT / "res_manager" / "coredns_manager.py")


@pytest.fixture
def net_probe_module():
    return load_module("agent_test_net_probe", AGENT_ROOT / "func_manager" / "net_probe.py")


@pytest.fixture
def ai_tools_module():
    """func_manager/ai_tools.py(要能 import kubedoor_tools:PYTHONPATH=../kubedoor-tools)"""
    return load_module("agent_test_ai_tools", AGENT_ROOT / "func_manager" / "ai_tools.py")


@pytest.fixture
def event_monitor_module(monkeypatch):
    # 只给 PROM_K8S_TAG_VALUE:事件数据不再带通知 token,模块要是还从 utils 取 MSG_TOKEN,这里导入就会失败
    fake_utils = ModuleType("utils")
    fake_utils.PROM_K8S_TAG_VALUE = "test-cluster"
    monkeypatch.setitem(sys.modules, "utils", fake_utils)
    package = ModuleType("func_manager")
    package.__path__ = [str(AGENT_ROOT / "func_manager")]
    monkeypatch.setitem(sys.modules, "func_manager", package)
    return load_module("agent_test_k8s_event_monitor", AGENT_ROOT / "func_manager" / "k8s_event_monitor.py")


@pytest.fixture
def notifier_module():
    """func_manager/notifier.py:每个用例单独加载一份,模块级的队列 / 发送线程互不影响"""
    return load_module("agent_test_notifier", AGENT_ROOT / "func_manager" / "notifier.py")


@pytest.fixture
def utils_module(monkeypatch, notifier_module):
    """agent 的 utils.py:它 import func_manager.notifier,挂在假的 func_manager 包下加载,不依赖从哪个目录跑测试"""
    package = ModuleType("func_manager")
    package.__path__ = [str(AGENT_ROOT / "func_manager")]
    package.notifier = notifier_module
    monkeypatch.setitem(sys.modules, "func_manager", package)
    monkeypatch.setitem(sys.modules, "func_manager.notifier", notifier_module)
    return load_module("agent_test_utils", AGENT_ROOT / "utils.py")


@pytest.fixture
def pod_manager_module(monkeypatch, client_manager_module):
    monkeypatch.setitem(sys.modules, "k8s_client_manager", client_manager_module)
    fake_utils = ModuleType("utils")
    fake_utils.parse_cpu = Mock(return_value=250.0)
    fake_utils.parse_memory = Mock(return_value=512.0)
    monkeypatch.setitem(sys.modules, "utils", fake_utils)
    return load_module("agent_test_pod_manager", AGENT_ROOT / "res_manager" / "pod_manager.py")


@pytest.fixture
def node_manager_module(monkeypatch, client_manager_module, utils_module):
    """res_manager/node_manager.py,用真实的 utils(数值换算要和线上一致)"""
    monkeypatch.setitem(sys.modules, "k8s_client_manager", client_manager_module)
    monkeypatch.setitem(sys.modules, "utils", utils_module)
    return load_module("agent_test_node_manager", AGENT_ROOT / "res_manager" / "node_manager.py")


@pytest.fixture
def configmap_module(monkeypatch, client_manager_module):
    monkeypatch.setitem(sys.modules, "k8s_client_manager", client_manager_module)
    return load_module("agent_test_configmap_manager", AGENT_ROOT / "res_manager" / "configmap_manager.py")


@pytest.fixture
def stateful_daemon_module(monkeypatch, client_manager_module):
    """res_manager/stateful_daemon_manager.py(数量解析用 kubedoor_tools:PYTHONPATH=../kubedoor-tools)"""
    monkeypatch.setitem(sys.modules, "k8s_client_manager", client_manager_module)
    return load_module("agent_test_stateful_daemon_manager", AGENT_ROOT / "res_manager" / "stateful_daemon_manager.py")


@pytest.fixture
def load_balancer_module(monkeypatch, client_manager_module):
    """load_balance/load_balancer.py:每个用例单独加载一份,模块级的"正在执行一批"标志互不影响"""
    monkeypatch.setitem(sys.modules, "k8s_client_manager", client_manager_module)
    return load_module("agent_test_load_balancer", AGENT_ROOT / "load_balance" / "load_balancer.py")
