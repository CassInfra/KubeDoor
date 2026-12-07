"""res_manager/stateful_daemon_manager.py:StatefulSet / DaemonSet 列表的 requests / limits 求和,以及 Pod 明细

以前内存只认 Ki / Mi / Gi 和纯数字,"1G"、"512M" 这类写法抛异常,整页 500;现在和 agent webhook、AI 网关一样
用 kubedoor_tools.workload 解析 K8S 数量,单位不变(CPU 毫核 "xxxm",内存 MiB "xxxMi"),除不尽时向上取整。

Pod 明细(展开一行时调用):副本为 0 时不再 IndexError(500);指标整个命名空间 list 一次,不再逐个 Pod GET;
整个命名空间的 Pod 用原始 JSON 只找被隔离 Pod 的名字,找到的再单独读;要补异常原因的 Pod 并发查事件。返回格式不变。
"""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from kubernetes_asyncio.client.exceptions import ApiException

from test_workload_cache import FakeResp


def container(requests=None, limits=None, resources=True):
    if not resources:
        return SimpleNamespace(name="app", resources=None)
    return SimpleNamespace(name="app", resources=SimpleNamespace(requests=requests, limits=limits))


def meta(name):
    return SimpleNamespace(name=name, namespace="ops", creation_timestamp=datetime(2026, 10, 5, 12, tzinfo=timezone.utc))


def statefulset(name, containers, replicas=2, ready=1):
    template = SimpleNamespace(spec=SimpleNamespace(containers=containers))
    return SimpleNamespace(metadata=meta(name), spec=SimpleNamespace(replicas=replicas, template=template),
                           status=SimpleNamespace(ready_replicas=ready))


def daemonset(name, containers):
    template = SimpleNamespace(spec=SimpleNamespace(containers=containers))
    status = SimpleNamespace(desired_number_scheduled=3, current_number_scheduled=3, number_ready=2)
    return SimpleNamespace(metadata=meta(name), spec=SimpleNamespace(template=template), status=status)


def request(**query):
    return SimpleNamespace(query=query)


@pytest.mark.parametrize("value,expected", [
    ("512Mi", 512), ("1Gi", 1024), ("1.5Gi", 1536), ("0.5Gi", 512), ("2Ti", 2 * 1024 * 1024),
    ("1048576Ki", 1024), ("1000Ki", 1),  # 不足 1Mi 向上取整
    ("512M", 489), ("1G", 954), ("100M", 96), ("1.5G", 1431), ("2048k", 2),  # 十进制单位,以前抛异常
    ("1073741824", 1024), ("536870912", 512), ("1e9", 954), ("1288490188800m", 1229),  # 字节数 / 科学计数 / 毫字节
])
def test_memory_quantities_sum_to_mib(stateful_daemon_module, value, expected):
    totals = stateful_daemon_module._sum_container_resources([container(requests={"memory": value}, limits={"memory": value})])
    assert totals["memory_requests"] == totals["memory_limits"] == expected


@pytest.mark.parametrize("value,expected", [
    ("500m", 500), ("0.5", 500), ("2", 2000), ("1.25", 1250), ("1500m", 1500), ("100u", 1), ("250000n", 1), ("1k", 1000000),
])
def test_cpu_quantities_sum_to_millicores(stateful_daemon_module, value, expected):
    totals = stateful_daemon_module._sum_container_resources([container(requests={"cpu": value}, limits={"cpu": value})])
    assert totals["cpu_requests"] == totals["cpu_limits"] == expected


def test_sum_skips_missing_and_unparseable_values(stateful_daemon_module):
    containers = [
        container(requests={"cpu": "250m", "memory": "512M"}, limits={"cpu": "1", "memory": "1G"}),
        container(requests={"cpu": "100m"}),  # 只有 CPU requests
        container(limits={"memory": "1Gi"}),  # 只有内存 limits
        container(resources=False),
        container(requests={"cpu": "abc", "memory": "12x"}),  # 解析不了不计入,不再整页报错
    ]
    assert stateful_daemon_module._sum_container_resources(containers) == {
        "cpu_requests": 350, "cpu_limits": 1000, "memory_requests": 489, "memory_limits": 954 + 1024,
    }
    assert stateful_daemon_module._sum_container_resources(None) == {
        "cpu_requests": 0, "cpu_limits": 0, "memory_requests": 0, "memory_limits": 0,
    }


@pytest.mark.asyncio
async def test_statefulset_list_with_decimal_units_no_longer_fails(stateful_daemon_module):
    apps_v1 = SimpleNamespace(list_stateful_set_for_all_namespaces=AsyncMock(return_value=SimpleNamespace(items=[
        statefulset("redis", [container(requests={"cpu": "500m", "memory": "512M"}, limits={"cpu": "1", "memory": "1G"}),
                              container(requests={"cpu": "100m", "memory": "64Mi"}, limits={"memory": "128Mi"})]),
        statefulset("empty", [container(resources=False)], replicas=None, ready=None),
    ])))

    resp = await stateful_daemon_module.get_statefulset_list(apps_v1, request(env="prod"))

    assert resp.status == 200
    body = json.loads(resp.text)
    assert body["total"] == 2
    redis, empty = body["data"]
    assert redis == {
        "env": "prod", "namespace": "ops", "name": "redis", "desired_pods": 2, "ready_pods": 1,
        "cpu_requests": "600m", "cpu_limits": "1000m", "memory_requests": "553Mi", "memory_limits": "1082Mi",
        "creation_timestamp": "2026-10-05T12:00:00+00:00",
    }
    # 字段顺序和原来一样
    assert list(redis) == ["env", "namespace", "name", "desired_pods", "ready_pods", "cpu_requests", "cpu_limits",
                           "memory_requests", "memory_limits", "creation_timestamp"]
    assert (empty["desired_pods"], empty["cpu_requests"], empty["memory_limits"]) == (0, "0m", "0Mi")


@pytest.mark.asyncio
async def test_daemonset_list_with_decimal_units_no_longer_fails(stateful_daemon_module):
    apps_v1 = SimpleNamespace(list_namespaced_daemon_set=AsyncMock(return_value=SimpleNamespace(items=[
        daemonset("node-exporter", [container(requests={"cpu": "0.1", "memory": "100M"}, limits={"cpu": "250m", "memory": "1.5Gi"})]),
    ])))

    resp = await stateful_daemon_module.get_daemonset_list(apps_v1, request(env="prod", namespace="ops"))

    assert resp.status == 200
    apps_v1.list_namespaced_daemon_set.assert_awaited_once_with(namespace="ops")
    [row] = json.loads(resp.text)["data"]
    assert row == {
        "env": "prod", "namespace": "ops", "name": "node-exporter", "desired_pods": 3, "current_pods": 3, "ready_pods": 2,
        "cpu_requests": "100m", "cpu_limits": "250m", "memory_requests": "96Mi", "memory_limits": "1536Mi",
        "creation_timestamp": "2026-10-05T12:00:00+00:00",
    }


# ---------------------------------------------------------------- Pod 明细(展开一行时调用)

POD_KEYS = ["name", "status", "ready", "pod_ip", "cpu", "memory", "created_at", "app_label", "image", "node_name",
            "restart_count", "restart_reason", "exception_reason"]


def model_pod(name, phase="Running", labels=None, statuses=None):
    """模型对象的 Pod(按 selector list / 单独 read 得到的)"""
    if statuses is None:
        statuses = [] if phase != "Running" else [SimpleNamespace(
            ready=True, restart_count=0, state=SimpleNamespace(waiting=None, terminated=None), last_state=None)]
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, labels={"app": "redis"} if labels is None else labels,
                                 creation_timestamp=datetime(2026, 10, 5, 4, tzinfo=timezone.utc)),
        status=SimpleNamespace(phase=phase, conditions=None, reason=None, container_statuses=statuses, pod_ip="10.0.0.1"),
        spec=SimpleNamespace(containers=[SimpleNamespace(image="registry.example/redis:7")], node_name="node-1"),
    )


def raw_pod(name, owner=True):
    """整个命名空间 list 出来的原始 JSON(只用到名字和 ownerReferences)"""
    meta = {"name": name, "namespace": "ops", "labels": {"app": "x"}}
    if owner:
        meta["ownerReferences"] = [{"kind": "StatefulSet", "name": name.rsplit("-", 1)[0]}]
    return {"metadata": meta, "spec": {"containers": [{"name": "app"}]}, "status": {"phase": "Running"}}


def pod_metrics(name, *usages):
    return {"metadata": {"name": name, "namespace": "ops"},
            "containers": [{"name": f"c{i}", "usage": usage} for i, usage in enumerate(usages)]}


def workload(match_labels):
    return SimpleNamespace(spec=SimpleNamespace(selector=SimpleNamespace(match_labels=match_labels)))


def apps(sts=None, ds=None):
    return SimpleNamespace(read_namespaced_stateful_set=AsyncMock(return_value=sts),
                           read_namespaced_daemon_set=AsyncMock(return_value=ds))


def metrics_api(items=(), error=None):
    api = SimpleNamespace(get_namespaced_custom_object=AsyncMock(), list_namespaced_custom_object=AsyncMock())
    if error is not None:
        api.list_namespaced_custom_object.side_effect = error
    else:
        api.list_namespaced_custom_object.return_value = {"kind": "PodMetricsList", "items": list(items)}
    return api


class FakeCore:
    """按 selector 的 list 回模型对象,整个命名空间的 list(_preload_content=False,即 list_all_raw)回原始 JSON;
    read_namespaced_pod 只认 readable 里的;查事件时记下同时在查的最大个数"""

    def __init__(self, label_pods=(), namespace_pods=(), readable=None, events=None):
        self.label_pods = list(label_pods)
        self.namespace_pods = list(namespace_pods)
        self.readable = readable or {}
        self.events = events or {}  # Pod 名 → (reason, message)
        self.list_calls, self.reads, self.event_calls = [], [], []
        self.active_events = self.max_active_events = 0

    async def list_namespaced_pod(self, namespace, **kwargs):
        self.list_calls.append(dict(kwargs, namespace=namespace))
        if kwargs.get("_preload_content") is False:
            return FakeResp(body={"items": self.namespace_pods, "metadata": {}})
        return SimpleNamespace(items=list(self.label_pods))

    async def read_namespaced_pod(self, name, namespace):
        self.reads.append(name)
        if name not in self.readable:
            raise ApiException(status=404, reason="Not Found")
        return self.readable[name]

    async def list_namespaced_event(self, namespace, field_selector):
        pod_name = field_selector.split("=", 1)[1]
        self.event_calls.append(pod_name)
        self.active_events += 1
        self.max_active_events = max(self.max_active_events, self.active_events)
        try:
            await asyncio.sleep(0.01)
        finally:
            self.active_events -= 1
        if pod_name not in self.events:
            return SimpleNamespace(items=[])
        reason, message = self.events[pod_name]
        meta = SimpleNamespace(creation_timestamp=datetime(2026, 10, 5, 4, tzinfo=timezone.utc))
        return SimpleNamespace(items=[SimpleNamespace(reason=reason, message=message, metadata=meta)])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["statefulset", "daemonset"])
async def test_zero_replicas_returns_empty_list(stateful_daemon_module, kind):
    # 以前按 selector 查不到 Pod 时 items[0] IndexError,接口 500
    core = FakeCore(namespace_pods=[raw_pod("other-0", owner=False), raw_pod("redis-sentinel-abcde", owner=False)])
    handler = getattr(stateful_daemon_module, f"get_{kind}_pods")
    selector = workload({"app": "redis"})

    resp = await handler(request(namespace="ops", **{kind: "redis"}), core, metrics_api(), apps(selector, selector))

    assert resp.status == 200
    assert json.loads(resp.text) == {"success": True, "pods": []}
    assert core.reads == []


@pytest.mark.asyncio
async def test_zero_replicas_still_lists_isolated_pod(stateful_daemon_module):
    # 副本为 0 时按 <name>-<序号> 推算名字里 "-" 的个数,被隔离的 Pod 照样找得到
    core = FakeCore(namespace_pods=[raw_pod("redis-0", owner=False), raw_pod("redis-sentinel-0", owner=False)],
                    readable={"redis-0": model_pod("redis-0", labels={"app": "redis-ISOLATED"})})

    resp = await stateful_daemon_module.get_statefulset_pods(
        request(namespace="ops", statefulset="redis"), core, metrics_api(), apps(sts=workload({"app": "redis"})))

    [pod] = json.loads(resp.text)["pods"]
    assert (pod["name"], pod["app_label"]) == ("redis-0", "redis-ISOLATED")
    assert core.reads == ["redis-0"]


@pytest.mark.asyncio
async def test_statefulset_pods_list_metrics_once_and_find_isolated_pod(stateful_daemon_module):
    core = FakeCore(
        label_pods=[model_pod("redis-0"), model_pod("redis-1")],
        namespace_pods=[
            raw_pod("redis-0"), raw_pod("redis-1"),
            raw_pod("redis-2", owner=False),  # 被隔离:脱离控制器(没有 ownerReferences),标签改过,按 selector 查不到
            raw_pod("redis-sentinel-0", owner=False),  # 名字里 "-" 的个数不同,不是这个 StatefulSet 的
            raw_pod("redis-9"),  # 有 ownerReferences 又不在 selector 结果里:不算
            raw_pod("other-0", owner=False),
        ],
        readable={"redis-2": model_pod("redis-2", labels={"app": "redis-ISOLATED"})},
    )
    custom_api = metrics_api([
        pod_metrics("redis-0", {"cpu": "250000000n", "memory": "262144Ki"}, {"cpu": "1500u", "memory": "64Mi"}),
        pod_metrics("redis-2", {"cpu": "2", "memory": "1Gi"}),
        pod_metrics("other-0", {"cpu": "100m", "memory": "100Mi"}),
    ])

    resp = await stateful_daemon_module.get_statefulset_pods(
        request(namespace="ops", statefulset="redis"), core, custom_api, apps(sts=workload({"app": "redis"})))

    assert resp.status == 200
    pods = json.loads(resp.text)["pods"]
    # selector 查到的在前、被隔离的在后;CPU 毫核、内存 MB 的换算和原来一样,没有指标的按 0
    assert [(p["name"], p["cpu"], p["memory"], p["app_label"]) for p in pods] == [
        ("redis-0", "251m", "320MB", "redis"),
        ("redis-1", "0m", "0MB", "redis"),
        ("redis-2", "2000m", "1024MB", "redis-ISOLATED"),
    ]
    assert list(pods[0]) == POD_KEYS
    assert pods[0] == {
        "name": "redis-0", "status": "Running", "ready": True, "pod_ip": "10.0.0.1", "cpu": "251m", "memory": "320MB",
        "created_at": "2026-10-05 12:00:00", "app_label": "redis", "image": "registry.example/redis:7",
        "node_name": "node-1", "restart_count": 0, "restart_reason": "", "exception_reason": "",
    }
    # 指标:整个命名空间 list 一次(不带 selector),不再逐个 Pod GET
    custom_api.list_namespaced_custom_object.assert_awaited_once_with(
        group="metrics.k8s.io", version="v1beta1", namespace="ops", plural="pods")
    custom_api.get_namespaced_custom_object.assert_not_awaited()
    # 整个命名空间的 Pod 只用原始 JSON 分页 list 一次,只单独读了被隔离的那一个
    raw_calls = [call for call in core.list_calls if call.get("_preload_content") is False]
    selector_calls = [call for call in core.list_calls if call.get("_preload_content") is not False]
    assert selector_calls == [{"namespace": "ops", "label_selector": "app=redis"}]
    assert len(raw_calls) == 1 and raw_calls[0]["namespace"] == "ops" and "label_selector" not in raw_calls[0]
    assert core.reads == ["redis-2"]


@pytest.mark.asyncio
async def test_isolated_pod_gone_before_read_is_skipped(stateful_daemon_module):
    core = FakeCore(label_pods=[model_pod("redis-0")], namespace_pods=[raw_pod("redis-0"), raw_pod("redis-1", owner=False)])

    resp = await stateful_daemon_module.get_statefulset_pods(
        request(namespace="ops", statefulset="redis"), core, metrics_api(), apps(sts=workload({"app": "redis"})))

    assert resp.status == 200
    assert [p["name"] for p in json.loads(resp.text)["pods"]] == ["redis-0"]
    assert core.reads == ["redis-1"]


@pytest.mark.asyncio
async def test_daemonset_pod_event_reasons_looked_up_concurrently(stateful_daemon_module, monkeypatch):
    monkeypatch.setattr(stateful_daemon_module, "EVENT_LOOKUP_CONCURRENCY", 3)
    names = [f"node-exporter-{i:05d}" for i in range(6)]
    waiting = SimpleNamespace(ready=False, restart_count=0, last_state=None, state=SimpleNamespace(
        waiting=SimpleNamespace(reason="ImagePullBackOff", message="pull failed"), terminated=None))
    core = FakeCore(
        label_pods=[model_pod(name, phase="Pending", labels={"app": "node-exporter"}) for name in names]
        + [model_pod("node-exporter-zzzzz", phase="Pending", labels={"app": "node-exporter"}, statuses=[waiting])],
        events={names[0]: ("FailedScheduling", "0/3 nodes are available"), names[1]: ("", "only message")},
    )

    resp = await stateful_daemon_module.get_daemonset_pods(
        request(namespace="ops", daemonset="node-exporter"), core, metrics_api(), apps(ds=workload({"app": "node-exporter"})))

    pods = json.loads(resp.text)["pods"]
    assert [p["name"] for p in pods] == names + ["node-exporter-zzzzz"]
    reasons = {p["name"]: p["exception_reason"] for p in pods}
    assert reasons[names[0]] == "FailedScheduling: 0/3 nodes are available"
    assert reasons[names[1]] == "only message"
    assert all(reasons[name] == "" for name in names[2:])
    assert reasons["node-exporter-zzzzz"] == "ImagePullBackOff: pull failed"
    # 只给看不出原因的 Pod 查事件;并发查,同时不超过上限
    assert sorted(core.event_calls) == names
    assert core.max_active_events == 3


@pytest.mark.asyncio
async def test_metrics_unavailable_counts_as_zero(stateful_daemon_module):
    # 没装 metrics-server:整体取不到时各 Pod 按 0,和原来单个 Pod 取不到时一样
    core = FakeCore(label_pods=[model_pod("redis-0")])
    custom_api = metrics_api(error=ApiException(status=404, reason="Not Found"))

    resp = await stateful_daemon_module.get_statefulset_pods(
        request(namespace="ops", statefulset="redis"), core, custom_api, apps(sts=workload({"app": "redis"})))

    assert resp.status == 200
    [pod] = json.loads(resp.text)["pods"]
    assert (pod["cpu"], pod["memory"]) == ("0m", "0MB")


@pytest.mark.asyncio
async def test_namespace_pod_list_error_still_returns_500(stateful_daemon_module):
    core = FakeCore(label_pods=[model_pod("redis-0")])

    async def denied(namespace, **kwargs):
        if kwargs.get("_preload_content") is False:
            return FakeResp(status=403, body={"kind": "Status", "message": "pods is forbidden"})
        return SimpleNamespace(items=[model_pod("redis-0")])

    core.list_namespaced_pod = denied
    resp = await stateful_daemon_module.get_statefulset_pods(
        request(namespace="ops", statefulset="redis"), core, metrics_api(), apps(sts=workload({"app": "redis"})))

    assert resp.status == 500
    assert json.loads(resp.text) == {"message": "pods is forbidden", "success": False}


@pytest.mark.parametrize("usage,expected", [
    ({"cpu": "123456789n", "memory": "2048Ki"}, {"cpu": 123, "memory": 2}),
    ({"cpu": "2500u", "memory": "300Mi"}, {"cpu": 2, "memory": 300}),
    ({"cpu": "750m", "memory": "2Gi"}, {"cpu": 750, "memory": 2048}),
    ({"cpu": "1", "memory": "1073741824"}, {"cpu": 1000, "memory": 1024}),
    ({}, {"cpu": 0, "memory": 0}),
])
def test_pod_usage_conversion_unchanged(stateful_daemon_module, usage, expected):
    assert stateful_daemon_module._pod_usage(pod_metrics("p", usage)) == expected


def test_unparseable_or_missing_pod_metrics_count_as_zero(stateful_daemon_module):
    by_pod = {"p": pod_metrics("p", {"cpu": "0.5", "memory": "1Gi"})}
    assert stateful_daemon_module._usage_of(by_pod, "p") == {"cpu": 0, "memory": 0}
    assert stateful_daemon_module._usage_of(by_pod, "missing") == {"cpu": 0, "memory": 0}
