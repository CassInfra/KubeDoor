"""res_manager/configmap_manager.py:/api/agent/configmaps 用原始 JSON 分页 list,只留 key 名,返回结构不变"""

import json
import threading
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


def raw_cm(name, ns="ops", data=None, binary=None):
    cm = {"metadata": {"name": name, "namespace": ns, "creationTimestamp": "2026-10-05T12:00:00Z", "resourceVersion": "9"}}
    if data is not None:
        cm["data"] = data
    if binary is not None:
        cm["binaryData"] = binary
    return cm


@pytest.fixture
def core_v1():
    api = Mock()
    api.list_config_map_for_all_namespaces = AsyncMock(side_effect=lambda **kwargs: page([]))
    api.list_namespaced_config_map = AsyncMock(side_effect=lambda **kwargs: page([]))
    return api


@pytest.mark.asyncio
async def test_lists_raw_pages_and_keeps_only_key_names(configmap_module, core_v1):
    big = "x" * 200_000  # 值很大也只留 key 名
    core_v1.list_config_map_for_all_namespaces.side_effect = [
        page([raw_cm("app", data={"application.yaml": big, "logback.xml": "<x/>"}, binary={"cert.p12": "AAAA"})], cont="tok"),
        page([raw_cm("empty", ns="kube-system"), raw_cm("bin-only", binary={"a.bin": "AA"})]),
    ]

    resp = await configmap_module.get_configmap_list(core_v1, request(env="prod"))
    body = json.loads(resp.text)

    assert body == {"success": True, "total": 3, "data": [
        {"env": "prod", "namespace": "ops", "name": "app", "data_keys": ["application.yaml", "logback.xml", "cert.p12"],
         "creation_timestamp": "2026-10-05T12:00:00+00:00"},
        {"env": "prod", "namespace": "kube-system", "name": "empty", "data_keys": [], "creation_timestamp": "2026-10-05T12:00:00+00:00"},
        {"env": "prod", "namespace": "ops", "name": "bin-only", "data_keys": ["a.bin"], "creation_timestamp": "2026-10-05T12:00:00+00:00"},
    ]}
    # 字段顺序和原来一样
    assert list(body["data"][0]) == ["env", "namespace", "name", "data_keys", "creation_timestamp"]
    first, second = (c.kwargs for c in core_v1.list_config_map_for_all_namespaces.await_args_list)
    assert first["_preload_content"] is False and first["limit"] == 500 and second["_continue"] == "tok"
    assert big not in resp.text


@pytest.mark.asyncio
async def test_namespace_query_uses_the_namespaced_list(configmap_module, core_v1):
    core_v1.list_namespaced_config_map.side_effect = [page([raw_cm("app", data={"k": "v"})])]
    body = json.loads((await configmap_module.get_configmap_list(core_v1, request(env="prod", namespace="ops"))).text)
    assert core_v1.list_namespaced_config_map.await_args.kwargs["namespace"] == "ops"
    core_v1.list_config_map_for_all_namespaces.assert_not_awaited()
    assert [row["data_keys"] for row in body["data"]] == [["k"]]


@pytest.mark.asyncio
async def test_rows_are_built_off_the_event_loop(configmap_module, core_v1, monkeypatch):
    core_v1.list_config_map_for_all_namespaces.side_effect = [page([raw_cm("a"), raw_cm("b")])]
    threads = []
    build = configmap_module._configmap_row

    def recording_build(env, cm):
        threads.append(threading.get_ident())
        return build(env, cm)

    monkeypatch.setattr(configmap_module, "_configmap_row", recording_build)
    await configmap_module.get_configmap_list(core_v1, request(env="prod"))
    assert len(threads) == 2 and threading.get_ident() not in threads


@pytest.mark.asyncio
async def test_missing_creation_timestamp_is_null(configmap_module, core_v1):
    cm = raw_cm("a")
    del cm["metadata"]["creationTimestamp"]
    core_v1.list_config_map_for_all_namespaces.side_effect = [page([cm])]
    body = json.loads((await configmap_module.get_configmap_list(core_v1, request(env="prod"))).text)
    assert body["data"][0]["creation_timestamp"] is None


@pytest.mark.asyncio
async def test_errors_keep_the_original_responses(configmap_module, core_v1):
    core_v1.list_config_map_for_all_namespaces.side_effect = [FakeResp(status=403, body={"message": "forbidden"})]
    resp = await configmap_module.get_configmap_list(core_v1, request(env="prod"))
    assert resp.status == 403 and json.loads(resp.text) == {"error": "Kubernetes API错误: Forbidden"}

    resp = await configmap_module.get_configmap_list(core_v1, request())
    assert resp.status == 400 and json.loads(resp.text) == {"error": "缺少必要参数: env"}
