"""res_manager/pod_manager.py：Pod 列表每行带 image / image_id / start_time，simple 和完整输出都要有，给镜像更新检查用。"""

import json

import pytest

IMAGE = "registry.example.com/team/web:2026.12.1"
IMAGE_ID = "registry.example.com/team/web@sha256:" + "a1" * 32
START_TIME = "2026-12-01T08:30:00Z"
IMAGE_FIELDS = ("image", "image_id", "start_time")
EXPECTED = {"image": IMAGE, "image_id": IMAGE_ID, "start_time": START_TIME}


def container(name, image=IMAGE):
    return {"name": name, "image": image}


def status(name, image_id=IMAGE_ID, image=IMAGE):
    return {"name": name, "ready": True, "restartCount": 0, "image": image, "imageID": image_id,
            "state": {"running": {"startedAt": START_TIME}}}


def raw_pod(name, containers, statuses, init_statuses=(), ns="ns", start_time=START_TIME):
    return {
        "metadata": {"name": name, "namespace": ns, "creationTimestamp": "2026-11-30T03:04:05Z",
                     "ownerReferences": [{"kind": "ReplicaSet", "name": "rs", "controller": True}]},
        "spec": {"nodeName": "node-1", "containers": containers},
        "status": {"phase": "Running", "podIP": "10.0.0.1", "startTime": start_time,
                   "containerStatuses": list(statuses), "initContainerStatuses": list(init_statuses)},
    }


def render(pod_manager_module, pods, simple):
    return json.loads(pod_manager_module._render_pod_list(pods, {}, None, simple=simple))["data"]


def image_fields(row):
    return {key: row[key] for key in IMAGE_FIELDS}


@pytest.mark.parametrize("simple", [True, False])
def test_row_carries_image_image_id_and_start_time(pod_manager_module, simple):
    pod = raw_pod("web-1", [container("app")], [status("app")])
    [row] = render(pod_manager_module, [pod], simple)
    # image 取 spec.containers[0].image，image_id 取同名容器状态的 imageID，start_time 取 status.startTime
    assert image_fields(row) == EXPECTED


def test_full_output_with_default_arguments_also_carries_the_fields(pod_manager_module):
    pod = raw_pod("web-1", [container("app")], [status("app")])
    metrics = {"ns/web-1": {"cpu_m": 250.0, "memory_mb": 512.0}}
    [row] = json.loads(pod_manager_module._render_pod_list([pod], metrics, None))["data"]
    assert image_fields(row) == EXPECTED
    # 镜像字段是加在原来完整行上的：容器状态、指标这些字段不受影响
    assert row["containers"][0]["name"] == "app" and row["status"] == "Running"
    assert row["current_cpu_cores"] == 0.25 and row["current_memory_mb"] == 512


@pytest.mark.parametrize("simple", [True, False])
def test_image_id_is_empty_when_no_container_status_matches_the_first_container(pod_manager_module, simple):
    # containerStatuses 里只有 sidecar；init 容器的状态在 initContainerStatuses，都不能当成第一个容器 app 的 imageID
    pod = raw_pod(
        "web-1",
        [container("app"), container("sidecar", "proxy:2.0")],
        [status("sidecar", "proxy@sha256:" + "b" * 64, image="proxy:2.0")],
        init_statuses=[status("init", "init@sha256:" + "c" * 64, image="init:1.0")],
    )
    [row] = render(pod_manager_module, [pod], simple)
    assert image_fields(row) == {**EXPECTED, "image_id": ""}


@pytest.mark.parametrize("simple", [True, False])
def test_multi_container_pod_takes_the_first_containers_image_id(pod_manager_module, simple):
    # containerStatuses 的顺序和 spec.containers 不一致（sidecar 在前），仍按容器名取第一个容器 app 的 imageID
    pod = raw_pod(
        "web-1",
        [container("app", "web:1.0"), container("sidecar", "proxy:2.0")],
        [status("sidecar", "proxy@sha256:" + "b" * 64, image="proxy:2.0"),
         status("app", "web@sha256:" + "d" * 64, image="web:1.0")],
    )
    [row] = render(pod_manager_module, [pod], simple)
    assert image_fields(row) == {"image": "web:1.0", "image_id": "web@sha256:" + "d" * 64, "start_time": START_TIME}


@pytest.mark.parametrize("image_id", [
    "docker-pullable://registry.example.com/team/web@sha256:" + "a1" * 32,  # docker
    "registry.example.com/team/web@sha256:" + "a1" * 32,  # containerd: repo@sha256
    "sha256:" + "a1" * 32,  # containerd: 裸 sha256
])
def test_image_id_is_passed_through_exactly_as_reported(pod_manager_module, image_id):
    # agent 不做归一化，docker-pullable:// 前缀、repo@sha256、裸 sha256 原样交给 master 处理
    pod = raw_pod("web-1", [container("app")], [status("app", image_id)])
    [row] = render(pod_manager_module, [pod], simple=True)
    assert image_fields(row) == {**EXPECTED, "image_id": image_id}


def test_pod_without_status_gives_empty_image_id_and_start_time(pod_manager_module):
    # 刚创建还没调度/启动的 Pod：status 可能还没有，image 仍从 spec 拿到
    pod = raw_pod("web-1", [container("app")], [status("app")])
    pod["status"] = None
    [row] = render(pod_manager_module, [pod], simple=True)
    assert image_fields(row) == {**EXPECTED, "image_id": "", "start_time": ""}
    assert row["status"] == "Unknown"

    pod["spec"] = None
    [row] = render(pod_manager_module, [pod], simple=True)
    assert image_fields(row) == {"image": "", "image_id": "", "start_time": ""}


def test_each_row_reports_its_own_pod(pod_manager_module):
    rows = render(pod_manager_module, [
        raw_pod("web-1", [container("app")], [status("app")]),
        raw_pod("web-2", [container("app", "nginx:1.27")],
                [status("app", "nginx@sha256:" + "e" * 64, image="nginx:1.27")],
                ns="other", start_time="2026-12-02T01:02:03Z"),
    ], simple=True)
    assert [(row["namespace"], row["name"]) for row in rows] == [("ns", "web-1"), ("other", "web-2")]
    assert [image_fields(row) for row in rows] == [
        EXPECTED,
        {"image": "nginx:1.27", "image_id": "nginx@sha256:" + "e" * 64, "start_time": "2026-12-02T01:02:03Z"},
    ]