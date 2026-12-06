"""res_manager/stateful_daemon_manager.py:StatefulSet / DaemonSet 列表的 requests / limits 求和

以前内存只认 Ki / Mi / Gi 和纯数字,"1G"、"512M" 这类写法抛异常,整页 500;现在和 agent webhook、AI 网关一样
用 kubedoor_tools.workload 解析 K8S 数量,单位不变(CPU 毫核 "xxxm",内存 MiB "xxxMi"),除不尽时向上取整。
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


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
