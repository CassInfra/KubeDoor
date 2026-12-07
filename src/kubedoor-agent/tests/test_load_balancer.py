"""load_balance/load_balancer.py:节点均衡执行一批迁移时的互斥、节点标记与启动恢复

- 同一个 agent 里同时只能执行一批:已有一批在执行时新的一批直接拒绝(MigrationBatchBusy → HTTP 409),
  不排队、不碰任何节点(两批交叠时后一批读到的"原本可调度"是前一批改过的,结束时不恢复,节点一直不可调度)
- 设成不可调度时给原本可调度、结束时要恢复的节点打注解 kubedoor.io/load-balance-cordon,恢复时删掉;
  agent 中途退出时 finally 不执行,下次启动由 restore_cordoned_nodes 按注解恢复。放开目标节点只改 spec,
  设回时重写一次注解(值不变),注解被别的 agent 的启动恢复删掉后,设回不可调度的节点仍然带着注解
- 排除节点(exclude_nodes)的行为不变:设成不可调度、不放开、结束时不恢复、不打注解

K8S 客户端换成内存里的假节点(list_node 给原始 JSON,patch_node 按 strategic merge patch 应用并记下 body),
_do_migration 换成假的;另有一个用例走真实的 kubernetes_asyncio 客户端 + 本地假 apiserver,确认发出去的是
strategic merge patch、注解删除写成 null。
"""

import asyncio
import copy
import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp import web
from kubernetes_asyncio import client
from kubernetes_asyncio.client.rest import ApiException
from loguru import logger

from conftest import AGENT_ROOT, load_module
from test_workload_cache import FakeResp

ANN = "kubedoor.io/load-balance-cordon"
OLD_MARK = "2020-01-01T00:00:00Z"
RESTORE = {"metadata": {"annotations": {ANN: None}}, "spec": {"unschedulable": False}}
CORDON = {"spec": {"unschedulable": True}}
UNCORDON = {"spec": {"unschedulable": False}}


def patch_kind(body):
    if body["spec"]["unschedulable"]:
        return "cordon"
    return "restore" if "metadata" in body else "uncordon"


class FakeCore:
    """内存里的节点。list_node 走 list_all_raw(原始 JSON);patch_node 按 strategic merge patch 应用:
    spec.unschedulable 覆盖,annotations 里值为 None 的键删除。记下每次 patch 的 body"""

    def __init__(self, nodes):
        self.nodes = {
            name: {"unschedulable": state.get("unschedulable", False), "annotations": dict(state.get("annotations") or {})}
            for name, state in nodes.items()
        }
        self.patches = []
        self.list_calls = 0
        self.failures = {}  # (节点, patch_kind) → 依次抛出的异常

    async def list_node(self, **kwargs):
        assert kwargs.get("_preload_content") is False  # 原始 JSON,不反序列化 Node 模型对象
        self.list_calls += 1
        await asyncio.sleep(0)
        items = [
            {"metadata": {"name": name, "annotations": dict(state["annotations"])},
             "spec": {"unschedulable": True} if state["unschedulable"] else {}}
            for name, state in self.nodes.items()
        ]
        return FakeResp(body={"items": items, "metadata": {}})

    async def patch_node(self, name, body):
        self.patches.append((name, copy.deepcopy(body)))
        await asyncio.sleep(0)
        errors = self.failures.get((name, patch_kind(body)))
        if errors:
            raise errors.pop(0)
        node = self.nodes.get(name)
        if node is None:
            raise ApiException(status=404, reason="Not Found")
        node["unschedulable"] = bool(body["spec"]["unschedulable"])
        for key, value in ((body.get("metadata") or {}).get("annotations") or {}).items():
            if value is None:
                node["annotations"].pop(key, None)
            else:
                node["annotations"][key] = value
        return SimpleNamespace(metadata=SimpleNamespace(name=name))

    def schedulable(self):
        return sorted(name for name, state in self.nodes.items() if not state["unschedulable"])

    def unschedulable(self):
        return sorted(name for name, state in self.nodes.items() if state["unschedulable"])

    def marked(self):
        return sorted(name for name, state in self.nodes.items() if ANN in state["annotations"])

    def patched(self, name):
        return [body for node, body in self.patches if node == name]


def fake_migration(core, log, gate=None, started=None, error=None):
    """代替 _do_migration:记下新 Pod 被调度那一刻哪些节点可调度、哪些带注解;gate 没放行前停在这里"""

    async def _do_migration(self, migration):
        log.append((migration["pod_name"], migration["target_node"], core.schedulable(), core.marked()))
        if started is not None:
            started.set()
        if gate is not None:
            await gate.wait()
        if error is not None:
            raise error
        return {"success": True, "status": "scheduled", "old_pod": migration["pod_name"],
                "new_pod": migration["pod_name"] + "-new", "namespace": migration["namespace"],
                "target_node": migration["target_node"]}

    return _do_migration


def mig(pod, target):
    return {"pod_name": pod, "namespace": "vip", "deployment": "web", "source_node": "n1", "target_node": target}


@pytest.fixture
def lb(load_balancer_module, monkeypatch):
    for name in ("CORDON_SETTLE_SECONDS", "UNCORDON_SETTLE_SECONDS", "RESTORE_RETRY_SECONDS"):
        monkeypatch.setattr(load_balancer_module, name, 0)
    return load_balancer_module


@pytest.fixture
def logs():
    messages = []
    handler_id = logger.add(lambda message: messages.append(message.record["message"]), level="INFO")
    yield messages
    logger.remove(handler_id)


@pytest.mark.asyncio
async def test_batch_marks_cordoned_nodes_and_restores_them(lb, monkeypatch):
    core = FakeCore({name: {} for name in ("n1", "n2", "n3", "n4")})
    log = []
    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", fake_migration(core, log))

    result = await lb.execute_plan(core, None, None, [mig("a", "n2"), mig("b", "n3")])

    assert (result["total"], result["success"], result["failed"]) == (2, 2, 0)
    assert result["originally_schedulable"] == ["n1", "n2", "n3", "n4"]
    assert [r["new_pod"] for r in result["results"]] == ["a-new", "b-new"]
    # 迁移时只有目标节点可调度,注解一直都在
    all_nodes = ["n1", "n2", "n3", "n4"]
    assert log == [("a", "n2", ["n2"], all_nodes), ("b", "n3", ["n3"], all_nodes)]
    # 结束后全部恢复为可调度、注解删除
    assert core.unschedulable() == [] and core.marked() == []
    assert core.list_calls == 1  # 节点列表和原始调度状态只 list 一次

    # 设成不可调度时同一个 patch 里打注解,值是设置时的 UTC 时间
    marked_at = core.patches[0][1]["metadata"]["annotations"][ANN]
    cordon_marked = {"spec": {"unschedulable": True}, "metadata": {"annotations": {ANN: marked_at}}}
    assert core.patches[:4] == [(name, cordon_marked) for name in all_nodes]
    stamp = datetime.strptime(marked_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert abs(datetime.now(timezone.utc) - stamp) < timedelta(minutes=1)
    # 放开目标节点只改 spec,注解不动;设回时同一个 patch 里再写一次注解(值不变)
    assert core.patches[4:8] == [("n2", UNCORDON), ("n2", cordon_marked), ("n3", UNCORDON), ("n3", cordon_marked)]
    # 结束时设回可调度并删除注解(注解设 None)
    assert core.patches[8:] == [(name, RESTORE) for name in all_nodes]


@pytest.mark.asyncio
async def test_originally_unschedulable_node_is_left_alone(lb, monkeypatch, logs):
    core = FakeCore({"n1": {}, "n2": {}, "n3": {"unschedulable": True, "annotations": {"team": "ops"}}})
    log = []
    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", fake_migration(core, log))

    result = await lb.execute_plan(core, None, None, [mig("a", "n2")])

    # 人工 cordon 的节点:一个 patch 都不发,不打注解,结束时仍不可调度
    assert core.patched("n3") == []
    assert core.nodes["n3"] == {"unschedulable": True, "annotations": {"team": "ops"}}
    assert result["originally_schedulable"] == ["n1", "n2"]
    assert log == [("a", "n2", ["n2"], ["n1", "n2"])]
    assert core.unschedulable() == ["n3"] and core.marked() == []
    assert "  ⏭️ 原本不可调度的节点保持不动: n3" in logs


@pytest.mark.asyncio
async def test_leftover_marked_node_counts_as_originally_schedulable(lb, monkeypatch, logs):
    # n3:之前某一批设成不可调度后 agent 退出、没恢复;n4:人工 cordon 的
    core = FakeCore({"n1": {}, "n2": {}, "n3": {"unschedulable": True, "annotations": {ANN: OLD_MARK}},
                     "n4": {"unschedulable": True}})
    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", fake_migration(core, []))

    result = await lb.execute_plan(core, None, None, [mig("a", "n2")])

    assert result["originally_schedulable"] == ["n1", "n2", "n3"]
    # 重新打上这一批的时间,结束时恢复并删除注解
    cordon, restore = core.patched("n3")
    assert cordon["spec"] == {"unschedulable": True} and cordon["metadata"]["annotations"][ANN] != OLD_MARK
    assert restore == RESTORE
    assert core.nodes["n3"] == {"unschedulable": False, "annotations": {}}
    assert core.patched("n4") == [] and core.unschedulable() == ["n4"]
    assert any("n3 是之前的节点均衡设成不可调度后没恢复的" in message for message in logs)


@pytest.mark.asyncio
async def test_second_batch_rejected_while_first_running(lb, monkeypatch):
    core = FakeCore({name: {} for name in ("n1", "n2", "n3", "n4")})
    gate, started, log = asyncio.Event(), asyncio.Event(), []
    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", fake_migration(core, log, gate=gate, started=started))

    first = asyncio.create_task(lb.execute_plan(core, None, None, [mig("a", "n2")]))
    await asyncio.wait_for(started.wait(), 5)  # 第一批正在迁移:只放开了 n2
    patches, lists = len(core.patches), core.list_calls

    # 超时兜底:互斥失效时第二批会停在假迁移的 gate 上,让用例失败而不是挂住
    with pytest.raises(lb.MigrationBatchBusy) as exc:
        await asyncio.wait_for(lb.execute_plan(core, None, None, [mig("b", "n3")]), 2)
    assert str(exc.value) == "另一批迁移正在执行,请稍后再试"
    # 被拒绝的一批没有碰任何节点,连节点列表都没读
    assert (len(core.patches), core.list_calls) == (patches, lists)
    assert core.schedulable() == ["n2"]

    gate.set()
    result = await asyncio.wait_for(first, 5)
    assert result["success"] == 1
    assert core.unschedulable() == [] and core.marked() == []
    # 第一批结束后可以再执行
    result = await lb.execute_plan(core, None, None, [mig("b", "n3")])
    assert result["success"] == 1 and log[-1][:3] == ("b", "n3", ["n3"])
    assert core.unschedulable() == [] and core.marked() == []


@pytest.mark.asyncio
async def test_failure_midway_still_restores_nodes(lb, monkeypatch):
    core = FakeCore({"n1": {}, "n2": {}, "n3": {}, "n4": {"unschedulable": True}})
    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", fake_migration(core, [], error=RuntimeError("boom")))

    with pytest.raises(RuntimeError, match="boom"):
        await lb.execute_plan(core, None, None, [mig("a", "n2"), mig("b", "n3")])

    assert core.schedulable() == ["n1", "n2", "n3"] and core.marked() == []
    assert core.nodes["n4"] == {"unschedulable": True, "annotations": {}}
    # 目标节点先设回不可调度,再随其他节点统一恢复;第二个迁移没开始
    cordon_marked = core.patched("n2")[0]
    assert core.patched("n2")[1:] == [UNCORDON, cordon_marked, RESTORE]
    assert core.patched("n3")[1:] == [RESTORE]
    # 互斥标志已释放
    assert not lb._batch_running
    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", fake_migration(core, []))
    assert (await lb.execute_plan(core, None, None, [mig("c", "n3")]))["success"] == 1


@pytest.mark.asyncio
async def test_target_cordoned_back_with_mark_even_if_mark_was_removed(lb, monkeypatch):
    """升级时新旧 agent 会重叠(maxSurge=1),新起的 agent 做启动恢复会删掉注解:旧 agent 把目标节点设回不可调度时
    重新带上注解,之后它被杀掉(finally 不执行)也还能被恢复,不会留下不可调度又没有注解的节点"""
    core = FakeCore({name: {} for name in ("n1", "n2", "n3")})
    seen = []

    async def do_migration(self, migration):
        if migration["pod_name"] == "a":
            for state in core.nodes.values():  # 另一个 agent 的启动恢复:全部放开、删掉注解
                state["unschedulable"] = False
                state["annotations"].pop(ANN, None)
        else:
            seen.append(copy.deepcopy(core.nodes["n2"]))  # 第二个迁移开始时,第一个目标节点已经设回
        return {"success": True}

    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", do_migration)
    await lb.execute_plan(core, None, None, [mig("a", "n2"), mig("b", "n3")])

    assert seen[0]["unschedulable"] is True and ANN in seen[0]["annotations"]
    assert core.unschedulable() == [] and core.marked() == []


@pytest.mark.asyncio
async def test_originally_unschedulable_target_is_cordoned_back_without_mark(lb, monkeypatch):
    # 生成计划之后目标节点被人工 cordon 了:照旧临时放开它迁移(原有行为),设回后不打注解,结束时不恢复
    core = FakeCore({"n1": {}, "n2": {"unschedulable": True}})
    log = []
    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", fake_migration(core, log))

    await lb.execute_plan(core, None, None, [mig("a", "n2")])

    assert log == [("a", "n2", ["n2"], ["n1"])]
    assert core.patched("n2") == [UNCORDON, CORDON]
    assert core.nodes["n2"] == {"unschedulable": True, "annotations": {}}
    assert core.schedulable() == ["n1"] and core.marked() == []


@pytest.mark.asyncio
async def test_patch_errors_do_not_stop_batch_and_restore_retries(lb, monkeypatch):
    core = FakeCore({"n1": {}, "n2": {}, "n3": {}})
    core.failures = {
        ("n1", "cordon"): [asyncio.TimeoutError()],  # 不是 ApiException 也不中断这一批
        ("n3", "restore"): [ApiException(status=500, reason="etcd timeout")],  # 恢复失败隔一会儿再试
    }
    log = []
    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", fake_migration(core, log))

    result = await lb.execute_plan(core, None, None, [mig("a", "n2")])

    assert result["success"] == 1
    assert log == [("a", "n2", ["n1", "n2"], ["n2", "n3"])]  # n1 没设成不可调度(和原来一样只记警告)
    # cordon 失败的 n1 也发一次恢复(请求超时但 apiserver 已经改了的情况)
    cordon, restore = core.patched("n1")
    assert patch_kind(cordon) == "cordon" and ANN in cordon["metadata"]["annotations"] and restore == RESTORE
    assert core.patched("n3")[1:] == [RESTORE, RESTORE]
    assert core.unschedulable() == [] and core.marked() == []


@pytest.mark.asyncio
async def test_restore_gives_up_after_attempts_and_logs(lb, monkeypatch, logs):
    core = FakeCore({"n1": {}, "n2": {}})
    core.failures = {("n1", "restore"): [ApiException(status=503, reason="Unavailable") for _ in range(5)]}
    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", fake_migration(core, []))

    await lb.execute_plan(core, None, None, [mig("a", "n2")])

    assert core.patched("n1")[1:] == [RESTORE] * lb.RESTORE_ATTEMPTS
    assert core.nodes["n1"]["unschedulable"] and core.marked() == ["n1"]  # 留着注解,重启时由启动恢复处理
    assert any("n1 没能恢复为可调度" in message for message in logs)


@pytest.mark.asyncio
async def test_exclude_nodes_behavior_unchanged(lb, monkeypatch):
    # n3 原本可调度、n4 原本不可调度,都在排除列表里
    core = FakeCore({"n1": {}, "n2": {}, "n3": {}, "n4": {"unschedulable": True}})
    log = []
    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", fake_migration(core, log))

    result = await lb.execute_plan(core, None, None, [mig("a", "n2"), mig("b", "n3")], exclude_nodes=["n3", "n4"])

    assert result["success"] == 2 and result["originally_schedulable"] == ["n1", "n2", "n3"]
    # 排除节点设成不可调度、不打注解;是目标节点也不放开;结束时不恢复
    assert core.patched("n3") == [CORDON]
    assert core.nodes["n3"] == {"unschedulable": True, "annotations": {}}
    assert log[1] == ("b", "n3", [], ["n1", "n2"])
    assert core.patched("n4") == []
    assert core.schedulable() == ["n1", "n2"] and core.marked() == []


@pytest.mark.asyncio
async def test_unreadable_node_state_aborts_before_touching_nodes(lb, monkeypatch):
    core = FakeCore({"n1": {}, "n2": {}})
    calls = []

    async def denied(**kwargs):
        calls.append(kwargs)
        return FakeResp(status=403, body={"kind": "Status", "message": "nodes is forbidden"})

    core.list_node = denied
    with pytest.raises(ApiException) as exc:
        await lb.execute_plan(core, None, None, [mig("a", "n2")])
    assert exc.value.status == 403
    # 不知道哪些节点原本可调度,就一个节点都不改(以前照样全部 cordon,结束时一个都不恢复)
    assert core.patches == [] and len(calls) == 1
    # 互斥标志已释放
    del core.list_node
    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", fake_migration(core, []))
    assert (await lb.execute_plan(core, None, None, [mig("a", "n2")]))["success"] == 1


@pytest.mark.asyncio
async def test_restore_only_touches_marked_nodes(lb, logs):
    core = FakeCore({
        "a": {},  # 正常节点
        "b": {"unschedulable": True, "annotations": {ANN: OLD_MARK}},  # 中途退出时被设成不可调度
        "c": {"unschedulable": True},  # 人工 cordon 的
        "d": {"annotations": {ANN: OLD_MARK}},  # 中途退出时正被放开的目标节点
        "e": {"unschedulable": True, "annotations": {"team": "ops", ANN: OLD_MARK}},
    })

    restored = await lb.restore_cordoned_nodes(core)

    assert restored == ["b", "d", "e"]
    assert core.patches == [("b", RESTORE), ("d", RESTORE), ("e", RESTORE)]
    assert core.nodes["b"] == {"unschedulable": False, "annotations": {}}
    assert core.nodes["c"] == {"unschedulable": True, "annotations": {}}
    assert core.nodes["d"] == {"unschedulable": False, "annotations": {}}
    assert core.nodes["e"] == {"unschedulable": False, "annotations": {"team": "ops"}}
    assert "🔓 上次节点均衡中途退出，已恢复节点 b, e 为可调度" in logs
    assert any("d 已是可调度状态" in message for message in logs)
    # 没有带注解的节点时什么都不做
    core.patches.clear()
    assert await lb.restore_cordoned_nodes(core) == [] and core.patches == []


@pytest.mark.asyncio
async def test_restore_never_raises(lb, logs):
    core = FakeCore({"n1": {"unschedulable": True, "annotations": {ANN: OLD_MARK}}})

    async def broken(**kwargs):
        raise ConnectionError("apiserver unreachable")

    core.list_node = broken
    assert await lb.restore_cordoned_nodes(core) == []
    assert any("恢复上次节点均衡留下的不可调度节点失败" in message for message in logs)
    assert not lb._batch_running


@pytest.mark.asyncio
async def test_restore_logs_nodes_it_could_not_restore(lb, logs):
    # n1 一直恢复不了(一共试 RESTORE_ATTEMPTS 次);n2 在 list 之后被删掉了(404,不算失败)
    core = FakeCore({name: {"unschedulable": True, "annotations": {ANN: OLD_MARK}} for name in ("n1", "n2")})
    core.failures = {
        ("n1", "restore"): [ApiException(status=500, reason="boom") for _ in range(5)],
        ("n2", "restore"): [ApiException(status=404, reason="Not Found")],
    }

    assert await lb.restore_cordoned_nodes(core) == ["n2"]
    assert core.patched("n1") == [RESTORE] * lb.RESTORE_ATTEMPTS and core.patched("n2") == [RESTORE]
    assert any("节点 n1 恢复失败、仍不可调度" in message for message in logs)


@pytest.mark.asyncio
async def test_restore_skipped_while_batch_running(lb, monkeypatch, logs):
    core = FakeCore({"n1": {}, "n2": {}, "n3": {"unschedulable": True, "annotations": {ANN: OLD_MARK}}})
    gate, started = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", fake_migration(core, [], gate=gate, started=started))

    batch = asyncio.create_task(lb.execute_plan(core, None, None, [mig("a", "n2")]))
    await asyncio.wait_for(started.wait(), 5)
    patches = len(core.patches)
    # 一批正在执行时(全部节点都带着这一批的注解)不能恢复,否则会把这一批设成不可调度的节点全放开
    assert await lb.restore_cordoned_nodes(core) == []
    assert len(core.patches) == patches
    assert any("跳过启动恢复" in message for message in logs)

    gate.set()
    await asyncio.wait_for(batch, 5)
    assert core.unschedulable() == [] and core.marked() == []


# ---------------------------------------------------------------- 真实 kubernetes_asyncio 客户端 + 本地假 apiserver


@pytest_asyncio.fixture
async def apiserver():
    """GET /api/v1/nodes(分页)和 PATCH /api/v1/nodes/{name}(按 strategic merge patch 改 spec 和注解,值为 null 的注解删除);
    记下每个 PATCH 的 Content-Type 和原始请求体"""
    nodes = {
        "n1": {"unschedulable": False, "annotations": {}},
        "n2": {"unschedulable": False, "annotations": {}},
        "n3": {"unschedulable": True, "annotations": {ANN: OLD_MARK, "team": "ops"}},
        "n4": {"unschedulable": True, "annotations": {}},
    }
    patches = []

    def node_json(name):
        state = nodes[name]
        return {"apiVersion": "v1", "kind": "Node", "metadata": {"name": name, "annotations": dict(state["annotations"])},
                "spec": {"unschedulable": True} if state["unschedulable"] else {}}

    async def list_nodes(request):
        names = sorted(nodes)
        start = int(request.query.get("continue") or 0)
        limit = int(request.query.get("limit") or len(names))
        meta = {"resourceVersion": "7"}
        if start + limit < len(names):
            meta["continue"] = str(start + limit)
        return web.json_response({"apiVersion": "v1", "kind": "NodeList", "metadata": meta,
                                  "items": [node_json(name) for name in names[start:start + limit]]})

    async def patch_node(request):
        name = request.match_info["name"]
        text = await request.text()
        patches.append((name, request.headers.get("Content-Type"), text))
        body = json.loads(text)
        nodes[name]["unschedulable"] = bool(body["spec"]["unschedulable"])
        for key, value in ((body.get("metadata") or {}).get("annotations") or {}).items():
            if value is None:
                nodes[name]["annotations"].pop(key, None)
            else:
                nodes[name]["annotations"][key] = value
        return web.json_response(node_json(name))

    app = web.Application()
    app.router.add_get("/api/v1/nodes", list_nodes)
    app.router.add_patch("/api/v1/nodes/{name}", patch_node)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    yield SimpleNamespace(url=f"http://127.0.0.1:{port}", nodes=nodes, patches=patches)
    await runner.cleanup()


@pytest.mark.asyncio
async def test_real_client_sends_strategic_merge_patch(lb, apiserver, client_manager_module, monkeypatch):
    monkeypatch.setattr(client_manager_module, "LIST_PAGE_SIZE", 3)  # 节点列表也要跟着 continue 翻页
    configuration = client.Configuration()
    configuration.host = apiserver.url
    api_client = client_manager_module.OffloadApiClient(configuration)
    core = client.CoreV1Api(api_client)
    log = []

    async def do_migration(self, migration):
        log.append(sorted(name for name, state in apiserver.nodes.items() if not state["unschedulable"]))
        return {"success": True, "status": "scheduled", "old_pod": migration["pod_name"], "new_pod": "a-new"}

    monkeypatch.setattr(lb.LoadBalancer, "_do_migration", do_migration)
    try:
        restored = await lb.restore_cordoned_nodes(core)
        assert restored == ["n3"]
        [(name, content_type, text)] = apiserver.patches
        # dict body 发出去是 strategic merge patch,注解值 None 序列化成 null(删除这个注解)
        assert (name, content_type) == ("n3", "application/strategic-merge-patch+json")
        assert json.loads(text) == RESTORE and f'"{ANN}": null' in text
        assert apiserver.nodes["n3"] == {"unschedulable": False, "annotations": {"team": "ops"}}

        apiserver.patches.clear()
        result = await lb.execute_plan(core, None, None, [mig("a", "n2")])
    finally:
        await api_client.close()

    assert result["success"] == 1 and log == [["n2"]]
    assert {content_type for _, content_type, _ in apiserver.patches} == {"application/strategic-merge-patch+json"}
    cordon = json.loads(apiserver.patches[0][2])
    assert cordon["spec"] == {"unschedulable": True} and set(cordon["metadata"]["annotations"]) == {ANN}
    assert [name for name, _, _ in apiserver.patches] == ["n1", "n2", "n3", "n2", "n2", "n1", "n2", "n3"]
    assert json.loads(apiserver.patches[3][2]) == UNCORDON and json.loads(apiserver.patches[4][2]) == cordon
    assert all(json.loads(text) == RESTORE for _, _, text in apiserver.patches[-3:])
    assert {name: state["unschedulable"] for name, state in apiserver.nodes.items()} == {
        "n1": False, "n2": False, "n3": False, "n4": True}
    assert all(ANN not in state["annotations"] for state in apiserver.nodes.values())


# ---------------------------------------------------------------- kubedoor-agent.py 的 HTTP 接口


@pytest.fixture
def agent_module(monkeypatch):
    """完整加载 kubedoor-agent.py(同 test_phase1_security 的 isolated_agent),只调 handler,不启动服务"""
    monkeypatch.syspath_prepend(str(AGENT_ROOT.parent / "kubedoor-tools"))
    monkeypatch.syspath_prepend(str(AGENT_ROOT))
    saved_modules = dict(sys.modules)
    try:
        for name in list(sys.modules):
            if name == "utils" or name.startswith(("func_manager", "res_manager", "scaler", "load_balance", "k8s_client_manager")):
                sys.modules.pop(name, None)
        yield load_module("lb_test_kubedoor_agent", AGENT_ROOT / "kubedoor-agent.py")
    finally:
        for name in list(sys.modules):
            if name not in saved_modules:
                sys.modules.pop(name, None)
        sys.modules.update(saved_modules)


def execute_request(migrations):
    async def read_json():
        return {"migrations": migrations, "exclude_nodes": []}

    return SimpleNamespace(json=read_json)


@pytest.mark.asyncio
async def test_execute_handler_returns_409_when_another_batch_runs(agent_module, monkeypatch):
    lb_module = sys.modules[agent_module.execute_plan.__module__]
    for name in ("CORDON_SETTLE_SECONDS", "UNCORDON_SETTLE_SECONDS", "RESTORE_RETRY_SECONDS"):
        monkeypatch.setattr(lb_module, name, 0)
    core = FakeCore({name: {} for name in ("n1", "n2", "n3")})
    gate, started = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(lb_module.LoadBalancer, "_do_migration", fake_migration(core, [], gate=gate, started=started))
    monkeypatch.setattr(agent_module, "core_v1", core)

    first = asyncio.create_task(agent_module.handle_load_balance_execute(execute_request([mig("a", "n2")])))
    await asyncio.wait_for(started.wait(), 5)
    patches = len(core.patches)

    busy = await asyncio.wait_for(agent_module.handle_load_balance_execute(execute_request([mig("b", "n3")])), 2)
    assert busy.status == 409
    assert json.loads(busy.text) == {"success": False, "error": "另一批迁移正在执行,请稍后再试"}
    assert len(core.patches) == patches

    gate.set()
    done = await asyncio.wait_for(first, 5)
    assert done.status == 200 and json.loads(done.text)["data"]["success"] == 1
    assert core.unschedulable() == [] and core.marked() == []

    # 其他错误照旧 500
    monkeypatch.setattr(agent_module, "execute_plan", _raise(RuntimeError("apiserver down")))
    failed = await agent_module.handle_load_balance_execute(execute_request([mig("c", "n3")]))
    assert failed.status == 500 and json.loads(failed.text) == {"success": False, "error": "apiserver down"}


def _raise(exc):
    async def execute_plan(*args, **kwargs):
        raise exc

    return execute_plan
