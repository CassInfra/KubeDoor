import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from kubernetes_asyncio.client.rest import ApiException

from test_workload_cache import FakeResp, make_deployment
from test_workload_status import make_pod


def request(**query):
    return SimpleNamespace(query=query)


def body(resp):
    return json.loads(resp.body)


@pytest.fixture
def service(mcp_module, workload_modules):
    core_v1, apps_v1, custom_api = Mock(), Mock(), Mock()
    cache = workload_modules.cache.WorkloadCache(core_v1, apps_v1)
    cache._synced = {"pods": True, "deployments": True}
    svc = mcp_module.MCPService(core_v1, custom_api, apps_v1, cache)
    return svc, cache, mcp_module


@pytest.mark.asyncio
async def test_missing_params(service):
    svc, _, _ = service
    resp = await svc.get_deployment_pods(request(namespace="ns"))
    assert resp.status == 400


@pytest.mark.asyncio
async def test_unknown_deployment(service):
    svc, _, _ = service
    resp = await svc.get_deployment_pods(request(namespace="ns", deployment="web"))
    assert resp.status == 404
    assert body(resp) == {"message": 'deployments.apps "web" not found', "success": False}


@pytest.mark.asyncio
async def test_scaled_to_zero_returns_empty_list(service):
    svc, cache, _ = service
    cache._apply("deployments", "ADDED", make_deployment(replicas=0, ready=0))
    resp = await svc.get_deployment_pods(request(namespace="ns", deployment="web"))
    assert body(resp) == {"success": True, "pods": []}


@pytest.mark.asyncio
async def test_reads_cache_with_isolated_pod_and_metrics(service):
    svc, cache, mcp_module = service
    mcp_module._list_pod_metrics = AsyncMock(return_value={"ns/web-7d9f8c6b5-aaaaa": {"cpu_m": 250, "memory_mb": 300}})
    cache._apply("deployments", "ADDED", make_deployment())
    cache._apply("pods", "ADDED", make_pod(name="web-7d9f8c6b5-aaaaa"))
    cache._apply("pods", "ADDED", make_pod(name="web-7d9f8c6b5-bbbbb", owner=None, labels={"app": "web-ALERT"}))
    cache._apply("pods", "ADDED", make_pod(name="web-api-5c4d3b2a1-ccccc", owner="web-api-5c4d3b2a1", pod_hash="5c4d3b2a1"))

    pods = body(await svc.get_deployment_pods(request(namespace="ns", deployment="web")))["pods"]
    assert [(p["name"], p["isolated"], p["cpu"], p["memory"]) for p in pods] == [
        ("web-7d9f8c6b5-aaaaa", False, "250m", "300MB"),
        ("web-7d9f8c6b5-bbbbb", True, "-", "-"),
    ]
    # 旧接口的字段都还在
    assert {"name", "status", "ready", "pod_ip", "cpu", "memory", "created_at", "app_label", "image", "node_name",
            "restart_count", "restart_reason", "container_started_at", "container_age_seconds",
            "last_terminated_at", "last_terminated_age_seconds", "last_exit_code", "last_reason",
            "exception_reason", "containers"} <= set(pods[0])
    # 指标按 namespace 缓存,第二次不再查 metrics-server
    await svc.get_deployment_pods(request(namespace="ns", deployment="web"))
    assert mcp_module._list_pod_metrics.await_count == 1


@pytest.mark.asyncio
async def test_event_reason_filled_for_unexplained_pending_pod(service):
    svc, cache, _ = service
    cache._apply("deployments", "ADDED", make_deployment())
    cache._apply("pods", "ADDED", make_pod(phase="Pending", statuses=[], conditions=[]))
    svc._get_pod_events = AsyncMock(return_value=("FailedMount", "volume not found"))
    [pod] = body(await svc.get_deployment_pods(request(namespace="ns", deployment="web")))["pods"]
    assert pod["exception_reason"] == "FailedMount: volume not found"


@pytest.mark.asyncio
async def test_falls_back_to_api_when_cache_not_synced(service):
    svc, cache, _ = service
    cache._synced["pods"] = False
    svc.apps_v1.read_namespaced_deployment = AsyncMock()
    svc.core_v1.list_namespaced_pod = AsyncMock(
        return_value=FakeResp(
            body={
                "items": [
                    make_pod(name="web-7d9f8c6b5-aaaaa"),
                    make_pod(name="web-7d9f8c6b5-bbbbb", owner=None),
                    make_pod(name="other-1a2b3c4d5-ccccc", owner="other-1a2b3c4d5", pod_hash="1a2b3c4d5"),
                ]
            }
        )
    )
    pods = body(await svc.get_deployment_pods(request(namespace="ns", deployment="web")))["pods"]
    assert [p["name"] for p in pods] == ["web-7d9f8c6b5-aaaaa", "web-7d9f8c6b5-bbbbb"]
    svc.apps_v1.read_namespaced_deployment.assert_awaited_once_with("web", "ns")


def raw_event(name, namespace="ns", source=True):
    event = {
        "metadata": {"name": name, "namespace": namespace},
        "involvedObject": {"kind": "Pod", "name": "web-1", "namespace": namespace},
        "type": "Warning", "reason": "BackOff", "message": "Back-off restarting", "count": 3,
        "firstTimestamp": "2026-10-05T12:00:00Z", "lastTimestamp": None,
    }
    if source:
        event["source"] = {"component": "kubelet", "host": "node-1"}
    return event


@pytest.mark.asyncio
async def test_events_are_rendered_from_raw_json(service):
    svc, _, _ = service
    svc.core_v1.list_event_for_all_namespaces = AsyncMock(
        side_effect=[FakeResp(body={"items": [raw_event("a.1"), raw_event("b.2", source=False)], "metadata": {}})]
    )
    resp = await svc.get_namespace_events(request(namespace="ns"))
    data = json.loads(resp.text)
    assert data["success"] and len(data["events"]) == 2
    assert data["events"][0] == {
        "name": "a.1", "namespace": "ns", "type": "Warning", "reason": "BackOff", "message": "Back-off restarting",
        "involved_object": {"kind": "Pod", "name": "web-1", "namespace": "ns"}, "count": 3,
        "first_timestamp": "2026-10-05T12:00:00+00:00", "last_timestamp": None,
        "source": {"component": "kubelet", "host": "node-1"},
    }
    assert data["events"][1]["source"] is None
    kwargs = svc.core_v1.list_event_for_all_namespaces.await_args.kwargs
    assert kwargs["field_selector"] == "involvedObject.namespace=ns" and kwargs["_preload_content"] is False


def node_obj(name):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        status=SimpleNamespace(
            addresses=[SimpleNamespace(type="InternalIP", address="10.0.0.1")],
            node_info=SimpleNamespace(container_runtime_version="containerd://2.0", os_image="Ubuntu",
                                      kernel_version="6.8", kubelet_version="v1.34.0"),
            conditions=[SimpleNamespace(type="Ready", status="True")],
            allocatable={"cpu": "4", "memory": "8Gi", "pods": "110"},
        ),
    )


NODE_KEYS = ["name", "ip", "os_image", "container_runtime", "kubelet_version", "conditions", "allocatable_cpu",
             "current_cpu", "allocatable_memory", "current_memory", "max_pods", "current_pods"]


@pytest.mark.asyncio
async def test_nodes_info_counts_pods_from_raw_json(service, utils_module, monkeypatch):
    svc, _, mcp_module = service
    monkeypatch.setattr(mcp_module, "utils", utils_module)  # 数值换算用真实的 utils.parse_cpu / parse_memory
    svc.core_v1.list_node = AsyncMock(return_value=SimpleNamespace(items=[node_obj("node-1"), node_obj("node-2")]))
    pods = [{"spec": {"nodeName": "node-1"}}, {"spec": {"nodeName": "node-1"}}, {"spec": {"nodeName": "node-2"}}, {"spec": {}}]
    svc.core_v1.list_pod_for_all_namespaces = AsyncMock(side_effect=[FakeResp(body={"items": pods, "metadata": {}})])
    svc.custom_api.get_cluster_custom_object = AsyncMock()
    svc.custom_api.list_cluster_custom_object = AsyncMock(return_value={"items": [
        {"metadata": {"name": "node-1"}, "usage": {"cpu": "1500m", "memory": "2Gi"}},
        {"metadata": {"name": "node-9"}, "usage": {"cpu": "1", "memory": "1Gi"}},  # 已经不在节点列表里
    ]})

    data = body(await svc.get_nodes_info(request()))

    assert [(n["name"], n["current_pods"], n["max_pods"], n["current_cpu"], n["current_memory"]) for n in data["nodes"]] == [
        ("node-1", 2, 110, 1500, 2048),
        ("node-2", 1, 110, 0, 0),  # 没有指标的节点按 0
    ]
    assert list(data["nodes"][0]) == NODE_KEYS
    assert (data["nodes"][0]["allocatable_cpu"], data["nodes"][0]["allocatable_memory"]) == (4000, 8192)
    # 全部节点的实时用量一次 list,不再逐个节点 GET
    svc.custom_api.list_cluster_custom_object.assert_awaited_once_with(group="metrics.k8s.io", version="v1beta1", plural="nodes")
    svc.custom_api.get_cluster_custom_object.assert_not_awaited()
    assert svc.core_v1.list_pod_for_all_namespaces.await_args.kwargs["_preload_content"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("metrics", [
    AsyncMock(side_effect=ApiException(status=404, reason="Not Found")),  # 没装 metrics-server
    AsyncMock(return_value={"items": [{"metadata": {"name": "node-1"}, "usage": None}]}),  # 解析不了
])
async def test_nodes_info_without_usable_metrics_reports_zero(service, utils_module, monkeypatch, metrics):
    svc, _, mcp_module = service
    monkeypatch.setattr(mcp_module, "utils", utils_module)
    svc.core_v1.list_node = AsyncMock(return_value=SimpleNamespace(items=[node_obj("node-1")]))
    svc.core_v1.list_pod_for_all_namespaces = AsyncMock(side_effect=[FakeResp(body={"items": [], "metadata": {}})])
    svc.custom_api.list_cluster_custom_object = metrics

    resp = await svc.get_nodes_info(request())

    assert resp.status == 200
    [n] = body(resp)["nodes"]
    assert (n["current_cpu"], n["current_memory"], n["current_pods"], n["allocatable_cpu"]) == (0, 0, 0, 4000)
