"""res_manager/node_manager.py:/api/nodes/list

节点用原始 JSON 分页 list;Pod 数一次全集群 list(或读已同步的 WorkloadCache)、实时用量一次 list;
磁盘用量逐个节点取 kubelet 的 stats/summary(本地假 apiserver),限并发、单节点超时、整体限时,解析在线程里。
返回结构和原来一样。
"""

import asyncio
import json
import threading
import time
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from aiohttp import web

from test_workload_cache import FakeResp

GIB = 2 ** 30
SUMMARY = {
    "node": {
        "fs": {"capacityBytes": 100 * GIB, "usedBytes": 25 * GIB},
        "runtime": {"imageFs": {"capacityBytes": 200 * GIB, "usedBytes": 50 * GIB}},
    },
    # 真实的 stats/summary 还有每个 Pod / 容器 / 卷的统计,Pod 多的节点有几 MB
    "pods": [{"podRef": {"name": f"p{i}"}, "containers": [{"name": "app"}]} for i in range(50)],
}
ROW_KEYS = [
    "env", "name", "os_image", "kernel_version", "container_runtime", "kubelet_version", "conditions",
    "allocatable_cpu_m", "allocatable_memory_gi", "allocatable_ephemeral_storage_gi", "allocatable_pods",
    "capacity_cpu_m", "capacity_memory_gi", "capacity_ephemeral_storage_gi", "capacity_pods",
    "nodefs_capacity_gib", "nodefs_used_gib", "imagefs_capacity_gib", "imagefs_used_gib",
    "current_cpu_m", "current_memory_gi", "current_pods", "schedulable", "creation_timestamp",
]
DISK_KEYS = {"nodefs_capacity_gib", "nodefs_used_gib", "imagefs_capacity_gib", "imagefs_used_gib"}
ACTIVE = "status.phase!=Failed,status.phase!=Succeeded"


def request(**query):
    return SimpleNamespace(query=query)


def page(items, cont=None):
    meta = {"resourceVersion": "1"}
    if cont:
        meta["continue"] = cont
    return FakeResp(body={"items": items, "metadata": meta})


def raw_node(name, unschedulable=False):
    return {
        "metadata": {"name": name, "creationTimestamp": "2026-10-05T12:00:00Z"},
        "spec": {"unschedulable": True} if unschedulable else {},
        "status": {
            "nodeInfo": {"osImage": "Ubuntu 22.04", "kernelVersion": "5.15.0", "containerRuntimeVersion": "containerd://1.7.2",
                         "kubeletVersion": "v1.31.4"},
            "conditions": [{"type": "MemoryPressure", "status": "False"}, {"type": "Ready", "status": "True"}],
            "allocatable": {"cpu": "3920m", "memory": "14967552Ki", "ephemeral-storage": "95551679124", "pods": "110"},
            "capacity": {"cpu": "4", "memory": "16Gi", "ephemeral-storage": "100Gi", "pods": "110"},
            # 大字段:页面不用,解析完就丢
            "images": [{"names": [f"repo/app-{i}:v1"], "sizeBytes": 123456789} for i in range(30)],
        },
    }


def raw_pod(name, node, phase="Running"):
    spec = {"nodeName": node} if node else {}
    return {"metadata": {"name": name, "namespace": "ns"}, "spec": spec, "status": {"phase": phase}}


def node_metrics(name, cpu="250m", memory="2Gi"):
    return {"metadata": {"name": name}, "usage": {"cpu": cpu, "memory": memory}}


@pytest_asyncio.fixture
async def kubelet_stats(node_manager_module, monkeypatch, tmp_path):
    """假的 apiserver 节点代理 /api/v1/nodes/{name}/proxy/stats/summary:记下请求和同时进行的最大数量"""
    state = SimpleNamespace(names=[], auth=set(), inflight=0, peak=0, delay=0.01, fail=set(), hang=set())

    async def summary(req):
        name = req.match_info["name"]
        state.names.append(name)
        state.auth.add(req.headers.get("Authorization"))
        state.inflight += 1
        state.peak = max(state.peak, state.inflight)
        try:
            await asyncio.sleep(10 if name in state.hang else state.delay)
        finally:
            state.inflight -= 1
        if name in state.fail:
            return web.Response(status=503, text="no route to host")
        return web.json_response(SUMMARY)

    app = web.Application()
    app.router.add_get("/api/v1/nodes/{name}/proxy/stats/summary", summary)
    # 客户端超时断开时取消 handler,不用等它睡完
    runner = web.AppRunner(app, handler_cancellation=True)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    token = tmp_path / "token"
    token.write_text("sa-token")
    monkeypatch.setattr(node_manager_module, "APISERVER_URL", f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}")
    monkeypatch.setattr(node_manager_module, "TOKEN_PATH", str(token))
    yield state
    await runner.cleanup()


@pytest.fixture
def apis():
    core_v1 = Mock()
    core_v1.list_node = AsyncMock(side_effect=lambda **kwargs: page([]))
    core_v1.list_pod_for_all_namespaces = AsyncMock(side_effect=lambda **kwargs: page([]))
    custom_api = Mock()
    custom_api.list_cluster_custom_object = AsyncMock(return_value={"items": []})
    custom_api.get_cluster_custom_object = AsyncMock(side_effect=AssertionError("节点列表不该逐个节点查指标"))
    return core_v1, custom_api


def body(resp):
    return json.loads(resp.text)


@pytest.mark.asyncio
async def test_full_list_batches_requests_and_keeps_the_row_structure(node_manager_module, apis, kubelet_stats):
    core_v1, custom_api = apis
    nodes = [raw_node("node-1"), raw_node("node-2", unschedulable=True), raw_node("node-3")]
    core_v1.list_node.side_effect = [page(nodes[:2], cont="tok"), page(nodes[2:])]
    core_v1.list_pod_for_all_namespaces.side_effect = [page([
        raw_pod("a", "node-1"), raw_pod("b", "node-1"), raw_pod("c", "node-2"),
    ])]
    custom_api.list_cluster_custom_object.return_value = {"items": [node_metrics("node-1"), node_metrics("node-2", "1500m", "512Mi")]}

    resp = await node_manager_module.get_nodes_list(core_v1, custom_api, request(env="prod"))
    data = body(resp)["data"]

    # 节点:原始 JSON 分页,不反序列化成模型对象
    assert core_v1.list_node.await_count == 2
    first, second = (c.kwargs for c in core_v1.list_node.await_args_list)
    assert first["_preload_content"] is False and first["limit"] == 500 and second["_continue"] == "tok"
    # Pod 数:一次全集群 list(条件和原来按节点 list 时一样,只是不再带 spec.nodeName)
    core_v1.list_pod_for_all_namespaces.assert_awaited_once()
    assert core_v1.list_pod_for_all_namespaces.await_args.kwargs["field_selector"] == ACTIVE
    # 实时用量:一次 list,不逐个节点 GET
    custom_api.list_cluster_custom_object.assert_awaited_once_with(group="metrics.k8s.io", version="v1beta1", plural="nodes")
    custom_api.get_cluster_custom_object.assert_not_awaited()
    # 磁盘用量:每个节点一次 stats/summary,带 ServiceAccount token
    assert sorted(kubelet_stats.names) == ["node-1", "node-2", "node-3"] and kubelet_stats.auth == {"Bearer sa-token"}

    assert data["total"] == 3 and [n["name"] for n in data["nodes"]] == ["node-1", "node-2", "node-3"]
    row = data["nodes"][0]
    assert list(row) == ROW_KEYS
    assert row == {
        "env": "prod", "name": "node-1", "os_image": "Ubuntu 22.04", "kernel_version": "5.15.0",
        "container_runtime": "containerd://1.7.2", "kubelet_version": "v1.31.4", "conditions": ["Ready"],
        "allocatable_cpu_m": 3920.0, "allocatable_memory_gi": 14616.75 / 1024, "allocatable_ephemeral_storage_gi": 88.99,
        "allocatable_pods": 110, "capacity_cpu_m": 4000.0, "capacity_memory_gi": 16.0, "capacity_ephemeral_storage_gi": 100.0,
        "capacity_pods": 110, "nodefs_capacity_gib": 100.0, "nodefs_used_gib": 25.0, "imagefs_capacity_gib": 200.0,
        "imagefs_used_gib": 50.0, "current_cpu_m": 250.0, "current_memory_gi": 2.0, "current_pods": 2, "schedulable": True,
        "creation_timestamp": "2026-10-05T12:00:00+00:00",
    }
    node2, node3 = data["nodes"][1:]
    assert (node2["schedulable"], node2["current_pods"], node2["current_cpu_m"], node2["current_memory_gi"]) == (False, 1, 1500.0, 0.5)
    # 没有指标、没有 Pod 的节点:和原来一样是 0
    assert (node3["current_cpu_m"], node3["current_memory_gi"], node3["current_pods"]) == (0, 0.0, 0)


@pytest.mark.asyncio
async def test_pod_counts_come_from_the_synced_workload_cache(node_manager_module, apis, kubelet_stats):
    core_v1, custom_api = apis
    core_v1.list_node.side_effect = [page([raw_node("node-1"), raw_node("node-2")])]
    cache = SimpleNamespace(synced=True, pods_per_node=Mock(return_value=Counter({"node-1": 7})))

    data = body(await node_manager_module.get_nodes_list(core_v1, custom_api, request(env="prod"), cache))["data"]

    core_v1.list_pod_for_all_namespaces.assert_not_awaited()
    assert [n["current_pods"] for n in data["nodes"]] == [7, 0]


@pytest.mark.asyncio
async def test_unsynced_cache_falls_back_to_one_cluster_wide_list(node_manager_module, apis, kubelet_stats):
    core_v1, custom_api = apis
    core_v1.list_node.side_effect = [page([raw_node("node-1")])]
    core_v1.list_pod_for_all_namespaces.side_effect = [
        page([raw_pod("a", "node-1"), raw_pod("pending", None, "Pending")], cont="tok"), page([raw_pod("b", "node-1")]),
    ]
    cache = SimpleNamespace(synced=False, pods_per_node=Mock(side_effect=AssertionError("缓存没同步时不能用")))

    data = body(await node_manager_module.get_nodes_list(core_v1, custom_api, request(env="prod"), cache))["data"]

    assert core_v1.list_pod_for_all_namespaces.await_count == 2  # 一次 list(两页)
    assert data["nodes"][0]["current_pods"] == 2


@pytest.mark.asyncio
async def test_stats_summary_concurrency_is_capped(node_manager_module, apis, kubelet_stats):
    core_v1, custom_api = apis
    names = [f"node-{i}" for i in range(45)]
    core_v1.list_node.side_effect = [page([raw_node(name) for name in names])]
    kubelet_stats.delay = 0.15  # 每批请求都重叠足够久,峰值稳定达到上限

    data = body(await node_manager_module.get_nodes_list(core_v1, custom_api, request(env="prod")))["data"]

    assert sorted(kubelet_stats.names) == sorted(names)
    assert kubelet_stats.peak == node_manager_module.STATS_CONCURRENCY == 20
    assert all(DISK_KEYS <= set(row) for row in data["nodes"])


@pytest.mark.asyncio
async def test_stats_summary_is_parsed_off_the_event_loop(node_manager_module, apis, kubelet_stats, monkeypatch):
    core_v1, custom_api = apis
    core_v1.list_node.side_effect = [page([raw_node("node-1"), raw_node("node-2")])]
    threads = []
    parse = node_manager_module._disk_usage_from_summary

    def recording_parse(raw):
        threads.append(threading.get_ident())
        return parse(raw)

    monkeypatch.setattr(node_manager_module, "_disk_usage_from_summary", recording_parse)
    data = body(await node_manager_module.get_nodes_list(core_v1, custom_api, request(env="prod")))["data"]

    assert len(threads) == 2 and threading.get_ident() not in threads
    assert data["nodes"][0]["nodefs_used_gib"] == 25.0


@pytest.mark.asyncio
async def test_slow_or_failing_nodes_only_lose_their_disk_usage(node_manager_module, apis, kubelet_stats, monkeypatch):
    core_v1, custom_api = apis
    core_v1.list_node.side_effect = [page([raw_node("ok"), raw_node("down"), raw_node("stuck")])]
    kubelet_stats.fail, kubelet_stats.hang = {"down"}, {"stuck"}
    monkeypatch.setattr(node_manager_module, "STATS_TIMEOUT", 0.3)

    started = time.monotonic()
    data = body(await node_manager_module.get_nodes_list(core_v1, custom_api, request(env="prod")))["data"]

    assert time.monotonic() - started < 3
    rows = {row["name"]: row for row in data["nodes"]}
    assert DISK_KEYS <= set(rows["ok"])
    assert not DISK_KEYS & set(rows["down"]) and not DISK_KEYS & set(rows["stuck"])
    assert list(rows["stuck"]) == [key for key in ROW_KEYS if key not in DISK_KEYS]


@pytest.mark.asyncio
async def test_overall_deadline_stops_requesting_more_nodes(node_manager_module, apis, kubelet_stats, monkeypatch):
    core_v1, custom_api = apis
    core_v1.list_node.side_effect = [page([raw_node(f"node-{i}") for i in range(5)])]
    kubelet_stats.hang = {"node-0"}
    monkeypatch.setattr(node_manager_module, "STATS_CONCURRENCY", 1)
    monkeypatch.setattr(node_manager_module, "STATS_DEADLINE", 0.3)

    started = time.monotonic()
    data = body(await node_manager_module.get_nodes_list(core_v1, custom_api, request(env="prod")))["data"]

    # 第一个节点卡住,用完整体时限后剩下的节点不再请求;列表照样返回,只是不带磁盘用量
    assert time.monotonic() - started < 3
    assert kubelet_stats.names == ["node-0"]
    assert data["total"] == 5 and not any(DISK_KEYS & set(row) for row in data["nodes"])


@pytest.mark.asyncio
async def test_deadline_counts_from_the_request_start(node_manager_module, apis, kubelet_stats, monkeypatch):
    """list 节点本身就用掉了时限(大集群 / apiserver 慢)时不再取磁盘用量,整页仍在时限内返回"""
    core_v1, custom_api = apis

    async def slow_list_node(**kwargs):
        await asyncio.sleep(0.35)
        return page([raw_node("node-1"), raw_node("node-2")])

    core_v1.list_node.side_effect = slow_list_node
    monkeypatch.setattr(node_manager_module, "STATS_DEADLINE", 0.3)

    data = body(await node_manager_module.get_nodes_list(core_v1, custom_api, request(env="prod")))["data"]

    assert kubelet_stats.names == [] and data["total"] == 2
    assert not any(DISK_KEYS & set(row) for row in data["nodes"])


@pytest.mark.asyncio
async def test_missing_token_skips_disk_usage(node_manager_module, apis, kubelet_stats, monkeypatch, tmp_path):
    core_v1, custom_api = apis
    core_v1.list_node.side_effect = [page([raw_node("node-1")])]
    monkeypatch.setattr(node_manager_module, "TOKEN_PATH", str(tmp_path / "missing"))

    data = body(await node_manager_module.get_nodes_list(core_v1, custom_api, request(env="prod")))["data"]

    assert kubelet_stats.names == [] and not DISK_KEYS & set(data["nodes"][0])


@pytest.mark.asyncio
async def test_metrics_and_pod_failures_degrade_to_zero(node_manager_module, apis, kubelet_stats):
    core_v1, custom_api = apis
    core_v1.list_node.side_effect = [page([raw_node("node-1")])]
    core_v1.list_pod_for_all_namespaces.side_effect = [FakeResp(status=403, body={"message": "forbidden"})]
    custom_api.list_cluster_custom_object.side_effect = RuntimeError("metrics-server 没装")

    resp = await node_manager_module.get_nodes_list(core_v1, custom_api, request(env="prod"))

    assert resp.status == 200
    row = body(resp)["data"]["nodes"][0]
    assert (row["current_cpu_m"], row["current_memory_gi"], row["current_pods"]) == (0, 0.0, 0)
    assert row["nodefs_used_gib"] == 25.0


@pytest.mark.asyncio
async def test_simple_mode_only_lists_node_names(node_manager_module, apis, kubelet_stats):
    core_v1, custom_api = apis
    core_v1.list_node.side_effect = [page([raw_node("node-1")], cont="tok"), page([raw_node("node-2")])]

    resp = await node_manager_module.get_nodes_list(core_v1, custom_api, request(env="prod", simple="true"))

    assert body(resp) == {"success": True, "data": ["node-1", "node-2"]}
    assert all(c.kwargs["_preload_content"] is False for c in core_v1.list_node.await_args_list)
    core_v1.list_pod_for_all_namespaces.assert_not_awaited()
    custom_api.list_cluster_custom_object.assert_not_awaited()
    assert kubelet_stats.names == []


@pytest.mark.asyncio
async def test_node_api_error_and_missing_env(node_manager_module, apis):
    core_v1, custom_api = apis
    core_v1.list_node.side_effect = [FakeResp(status=403, body={"message": "nodes is forbidden"})]
    resp = await node_manager_module.get_nodes_list(core_v1, custom_api, request(env="prod"))
    assert resp.status == 403
    assert body(resp) == {"success": False, "data": {"error": "Kubernetes API错误: Forbidden"}}

    resp = await node_manager_module.get_nodes_list(core_v1, custom_api, request())
    assert resp.status == 400


def test_disk_usage_from_summary_only_reads_node_totals(node_manager_module):
    assert node_manager_module._disk_usage_from_summary(json.dumps(SUMMARY).encode()) == {
        "nodefs_capacity_gib": 100.0, "nodefs_used_gib": 25.0, "imagefs_capacity_gib": 200.0, "imagefs_used_gib": 50.0,
    }
    # 没有 imageFs(部分运行时不报)时是 0,和原来一样
    no_runtime = {"node": {"fs": {"capacityBytes": GIB, "usedBytes": 0}}}
    assert node_manager_module._disk_usage_from_summary(json.dumps(no_runtime).encode())["imagefs_capacity_gib"] == 0.0


@pytest.mark.asyncio
async def test_node_pod_count_uses_raw_json(node_manager_module):
    core_v1 = Mock()
    core_v1.list_pod_for_all_namespaces = AsyncMock(side_effect=[
        FakeResp(body={"items": [{"metadata": {"name": "a"}}] * 2, "metadata": {"continue": "tok"}}),
        FakeResp(body={"items": [{"metadata": {"name": "c"}}], "metadata": {}}),
    ])
    assert await node_manager_module._get_node_pod_count(core_v1, "node-1") == 3
    first = core_v1.list_pod_for_all_namespaces.await_args_list[0].kwargs
    assert first["field_selector"] == "spec.nodeName=node-1,status.phase!=Failed,status.phase!=Succeeded"
    assert first["_preload_content"] is False


@pytest.mark.asyncio
async def test_node_pod_count_returns_zero_on_api_error(node_manager_module):
    core_v1 = Mock()
    core_v1.list_pod_for_all_namespaces = AsyncMock(side_effect=[FakeResp(status=403, body={})])
    assert await node_manager_module._get_node_pod_count(core_v1, "node-1") == 0
