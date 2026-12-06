"""res_manager/pod_manager.py：/api/agent/pods 的 simple=true —— 不查 metrics，每行只给基础字段。"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from test_workload_cache import FakeResp


def request(**query):
    return SimpleNamespace(query=query)


def page(items, cont=None):
    meta = {"resourceVersion": "1"}
    if cont:
        meta["continue"] = cont
    return FakeResp(body={"items": items, "metadata": meta})


def raw_pod(name, ns="ns", node="node-1", phase="Running", statuses=(), init_statuses=(), **status_extra):
    return {
        "metadata": {"name": name, "namespace": ns, "creationTimestamp": "2026-10-01T03:04:05Z",
                     "ownerReferences": [{"kind": "ReplicaSet", "name": "rs", "controller": True}]},
        "spec": {"nodeName": node, "containers": [{"name": "app"}]},
        "status": {"phase": phase, "podIP": "10.0.0.1", "containerStatuses": list(statuses),
                   "initContainerStatuses": list(init_statuses), **status_extra},
    }


def data(resp):
    return json.loads(resp.text)


SIMPLE_FIELDS = {"namespace", "name", "status", "ready", "node_name", "restart_count", "controlled_by",
                  "image", "image_id", "start_time"}
FULL_ONLY_FIELDS = {"containers", "pod_ip", "creation_timestamp", "status_reason", "status_message",
                    "current_cpu_cores", "current_memory_mb"}
FULL_FIELDS = (SIMPLE_FIELDS - {"ready"}) | FULL_ONLY_FIELDS


@pytest.fixture
def apis():
    core_v1 = Mock()
    core_v1.list_pod_for_all_namespaces = AsyncMock(side_effect=lambda **kwargs: page([]))
    core_v1.list_namespaced_pod = AsyncMock(side_effect=lambda **kwargs: page([]))
    custom_api = Mock()
    custom_api.list_cluster_custom_object = AsyncMock(return_value={"items": []})
    custom_api.list_namespaced_custom_object = AsyncMock(return_value={"items": []})
    return core_v1, custom_api


@pytest.mark.asyncio
async def test_simple_skips_metrics_and_returns_only_basic_fields(pod_manager_module, apis):
    core_v1, custom_api = apis
    running = raw_pod("web-1", statuses=[{"name": "app", "ready": True, "restartCount": 0, "state": {"running": {}}}])
    crashloop = raw_pod(
        "web-2",
        statuses=[{"name": "app", "restartCount": 7, "state": {"waiting": {"reason": "CrashLoopBackOff"}}}],
        init_statuses=[{"name": "init", "restartCount": 2}],
    )
    evicted = raw_pod("web-3", phase="Failed", reason="Evicted", message="low on memory")
    core_v1.list_pod_for_all_namespaces.side_effect = [page([running, crashloop, evicted])]

    body = data(await pod_manager_module.get_pod_list(core_v1, custom_api, request(simple="true")))

    custom_api.list_cluster_custom_object.assert_not_awaited()
    custom_api.list_namespaced_custom_object.assert_not_awaited()
    assert body["success"] is True and body["total"] == 3
    assert body["data"] == [
        {"namespace": "ns", "name": "web-1", "status": "Running", "ready": True, "node_name": "node-1", "restart_count": 0, "controlled_by": "ReplicaSet", "image": "", "image_id": "", "start_time": ""},
        {"namespace": "ns", "name": "web-2", "status": "Running", "ready": False, "node_name": "node-1", "restart_count": 9, "controlled_by": "ReplicaSet", "image": "", "image_id": "", "start_time": ""},
        {"namespace": "ns", "name": "web-3", "status": "Evicted", "ready": False, "node_name": "node-1", "restart_count": 0, "controlled_by": "ReplicaSet", "image": "", "image_id": "", "start_time": ""},
    ]
    assert all(set(row) == SIMPLE_FIELDS for row in body["data"])
    assert not any(FULL_ONLY_FIELDS & set(row) for row in body["data"])


@pytest.mark.asyncio
async def test_simple_is_recognized_in_common_spellings_and_off_by_default(pod_manager_module, apis):
    core_v1, custom_api = apis
    for value in ("true", "True", "1", "yes", "on"):
        await pod_manager_module.get_pod_list(core_v1, custom_api, request(simple=value))
    custom_api.list_cluster_custom_object.assert_not_awaited()

    for value in ("false", "0", "", "off"):
        await pod_manager_module.get_pod_list(core_v1, custom_api, request(simple=value))
    assert custom_api.list_cluster_custom_object.await_count == 4

    await pod_manager_module.get_pod_list(core_v1, custom_api, request())
    assert custom_api.list_cluster_custom_object.await_count == 5


@pytest.mark.asyncio
async def test_simple_skips_metrics_for_namespaced_queries_too(pod_manager_module, apis):
    core_v1, custom_api = apis
    # a,b 查两个命名空间各一页，再查单个命名空间 a 一页
    core_v1.list_namespaced_pod.side_effect = [page([raw_pod("web-1", ns="a")]), page([raw_pod("web-2", ns="b")]), page([raw_pod("web-1", ns="a")])]
    body = data(await pod_manager_module.get_pod_list(core_v1, custom_api, request(namespaces="a,b", simple="true")))
    assert [row["name"] for row in body["data"]] == ["web-1", "web-2"]
    body = data(await pod_manager_module.get_pod_list(core_v1, custom_api, request(namespaces="a", simple="true")))
    assert [row["name"] for row in body["data"]] == ["web-1"]
    custom_api.list_cluster_custom_object.assert_not_awaited()
    custom_api.list_namespaced_custom_object.assert_not_awaited()


@pytest.mark.asyncio
async def test_simple_never_builds_a_metrics_client(pod_manager_module, apis, monkeypatch):
    core_v1, _ = apis
    monkeypatch.setattr(
        pod_manager_module.client, "CustomObjectsApi", Mock(side_effect=AssertionError("simple 模式不该创建 CustomObjectsApi"))
    )
    body = data(await pod_manager_module.get_pod_list(core_v1, None, request(simple="true")))
    assert body == {"success": True, "data": [], "total": 0}


@pytest.mark.asyncio
async def test_simple_still_filters_by_node(pod_manager_module, apis):
    core_v1, custom_api = apis
    core_v1.list_pod_for_all_namespaces.side_effect = [
        page([raw_pod("web-1", node="node-1"), raw_pod("web-2", node="node-2")])
    ]
    body = data(await pod_manager_module.get_pod_list(core_v1, custom_api, request(node_name="node-1", simple="true")))
    assert [row["name"] for row in body["data"]] == ["web-1"] and body["total"] == 1


@pytest.mark.asyncio
async def test_without_simple_keeps_metrics_and_full_rows(pod_manager_module, apis):
    core_v1, custom_api = apis
    core_v1.list_pod_for_all_namespaces.side_effect = [
        page([raw_pod("web-1", statuses=[{"name": "app", "restartCount": 1, "state": {"running": {}}}])])
    ]
    custom_api.list_cluster_custom_object.return_value = {
        "items": [{"metadata": {"name": "web-1", "namespace": "ns"},
                   "containers": [{"usage": {"cpu": "250m", "memory": "512Mi"}}]}]
    }
    body = data(await pod_manager_module.get_pod_list(core_v1, custom_api, request(simple="false")))
    custom_api.list_cluster_custom_object.assert_awaited_once()
    [row] = body["data"]
    assert set(row) == FULL_FIELDS
    assert row["current_cpu_cores"] == 0.25 and row["current_memory_mb"] == 512
    assert row["restart_count"] == 1 and row["pod_ip"] == "10.0.0.1"


def test_render_simple_ignores_metrics_and_handles_a_pod_without_status(pod_manager_module):
    metrics = {"ns/web-1": {"cpu_m": 250.0, "memory_mb": 512.0}}
    pod = raw_pod("web-1", statuses=[{"name": "app", "restartCount": 3, "state": {"running": {}}}])
    body = json.loads(pod_manager_module._render_pod_list([pod], metrics, None, simple=True))
    assert body == {"success": True, "total": 1, "data": [
        {"namespace": "ns", "name": "web-1", "status": "Running", "ready": False, "node_name": "node-1", "restart_count": 3, "controlled_by": "ReplicaSet", "image": "", "image_id": "", "start_time": ""}
    ]}

    pod["status"] = None
    body = json.loads(pod_manager_module._render_pod_list([pod], {}, None, simple=True))
    assert body["data"] == [
        {"namespace": "ns", "name": "web-1", "status": "Unknown", "ready": False, "node_name": "node-1", "restart_count": 0, "controlled_by": "ReplicaSet", "image": "", "image_id": "", "start_time": ""}
    ]

    # 不传 simple 时 _render_pod_list 仍是原来的完整输出
    full = json.loads(pod_manager_module._render_pod_list([raw_pod("web-1")], metrics, None))
    assert set(full["data"][0]) == FULL_FIELDS

# ---------------------------------------------------------------------- slim=1(Pod 页):去掉页面不用的字段,紧凑 JSON

SLIM_DROPPED = {"image", "image_id", "start_time"}


def imaged_pod(name):
    pod = raw_pod(name, statuses=[{"name": "app", "ready": True, "restartCount": 0, "imageID": "repo/web@sha256:" + "a" * 64,
                                   "state": {"running": {"startedAt": "2026-10-01T03:04:05Z"}}}])
    pod["spec"]["containers"][0]["image"] = "repo/web:1.0"
    pod["status"]["startTime"] = "2026-10-01T03:04:05Z"
    return pod


@pytest.mark.asyncio
@pytest.mark.parametrize("simple", ["", "true"])
async def test_slim_drops_unused_fields_and_uses_compact_json(pod_manager_module, apis, simple):
    core_v1, custom_api = apis
    pods = [imaged_pod("web-1"), imaged_pod("web-2")]
    core_v1.list_pod_for_all_namespaces.side_effect = [page(pods), page(pods)]

    full = await pod_manager_module.get_pod_list(core_v1, custom_api, request(simple=simple))
    slim = await pod_manager_module.get_pod_list(core_v1, custom_api, request(simple=simple, slim="1"))

    full_rows, slim_rows = data(full)["data"], data(slim)["data"]
    expected_full = SIMPLE_FIELDS if simple else FULL_FIELDS
    assert all(set(row) == expected_full for row in full_rows)
    assert all(set(row) == expected_full - SLIM_DROPPED for row in slim_rows)
    # 除了去掉的字段,其余字段(含容器状态、指标)和顺序都不变
    assert slim_rows == [{k: v for k, v in row.items() if k not in SLIM_DROPPED} for row in full_rows]
    assert [list(row) for row in slim_rows] == [[k for k in row if k not in SLIM_DROPPED] for row in full_rows]
    # 紧凑分隔符;不带 slim 时仍是原来的格式
    assert slim.text.startswith('{"success":true,"data":[{') and ", " not in slim.text and '": ' not in slim.text
    assert full.text.startswith('{"success": true, "data": [{')
    assert data(slim)["total"] == 2


@pytest.mark.asyncio
async def test_slim_is_recognized_in_common_spellings_and_off_by_default(pod_manager_module, apis):
    core_v1, custom_api = apis
    core_v1.list_pod_for_all_namespaces.side_effect = lambda **kwargs: page([imaged_pod("web-1")])
    for value in ("1", "true", "True", "yes", "on"):
        [row] = data(await pod_manager_module.get_pod_list(core_v1, custom_api, request(slim=value)))["data"]
        assert not SLIM_DROPPED & set(row), value
    for query in ({}, {"slim": "0"}, {"slim": "false"}, {"slim": ""}):
        [row] = data(await pod_manager_module.get_pod_list(core_v1, custom_api, request(**query)))["data"]
        assert {k: row[k] for k in SLIM_DROPPED} == {
            "image": "repo/web:1.0", "image_id": "repo/web@sha256:" + "a" * 64, "start_time": "2026-10-01T03:04:05Z",
        }, query


def test_render_without_slim_is_byte_for_byte_the_old_format(pod_manager_module):
    pods = [imaged_pod("web-1"), raw_pod("web-2", phase="Failed", reason="Evicted", message="low on memory")]
    metrics = {"ns/web-1": {"cpu_m": 250.0, "memory_mb": 512.0}}
    for simple in (False, True):
        text = pod_manager_module._render_pod_list(pods, metrics, None, simple)
        assert text == json.dumps(json.loads(text))  # 默认分隔符
        assert [list(row)[-3:] for row in json.loads(text)["data"]] == [["image", "image_id", "start_time"]] * 2
