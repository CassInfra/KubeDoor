"""运行中补充的接口（收补充、撤回、立即发送、补充开的新一轮）、会话来源过滤、进行中任务、任务详情：
Service 的校验和 HTTP 路由分派。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.testclient import TestClient

from kubedoor_ai.domain import AIError, Identity, Provider
from kubedoor_ai.gateway import RunContext
from kubedoor_ai.http import create_app
from kubedoor_ai.service import Service


RID = "11111111-2222-4333-8444-555555555555"
NEW_RID = "22222222-2222-4333-8444-555555555555"
MID = "6f9619ff-8b86-4d01-b42d-00c04fc964ff"
SCOPE = {"env": "cluster-a", "namespace": None, "deployment": None, "pod": None}
RUN = {"id": RID, "session_id": "aaaaaaaa-2222-4333-8444-555555555555", "username": "operator", "status": "running",
       "origin": "chat", "scope": SCOPE, "event_seq": 9, "cancel_requested": False}
OPERATOR = Identity("operator", "rw")
PROVIDER = {"base_url": "https://api.deepseek.com", "api_key": "provider-key", "model": "deepseek-flash"}


def steer_service(run=RUN, channel="web", added=None, created=True, ctx=None):
    row = added or {"id": MID, "run_id": RID, "role": "user", "content": "只看 demo", "kind": "steer", "steer_state": "queued"}
    store = SimpleNamespace(run=AsyncMock(return_value=dict(run)), one=AsyncMock(return_value={"channel": channel}),
                            add_steer=AsyncMock(return_value=(row, created)), event=AsyncMock(),
                            withdraw_steer=AsyncMock(return_value={"id": MID}), pending=AsyncMock(return_value=[{"action_id": "a-1"}]),
                            fetch=AsyncMock(return_value=[]))
    service = Service(store, None, SimpleNamespace(contexts={RID: ctx} if ctx else {}))
    return service, store


# ---------------------------------------------------------------- 收补充

@pytest.mark.asyncio
async def test_add_steer_queues_the_message_wakes_the_running_turn_and_tells_other_tabs():
    ctx = RunContext(dict(RUN), OPERATOR, secrets=("provider-key",))
    service, store = steer_service(ctx=ctx)
    result = await service.add_steer(OPERATOR, RID, {"id": MID.upper(), "message": "  只看 demo，别泄露 provider-key  "})
    assert result["message"]["id"] == MID
    run, mid, content = store.add_steer.await_args.args
    assert run["id"] == RID and mid == MID and content == "只看 demo，别泄露 [redacted]"
    assert ctx.steer_pending is True
    store.event.assert_awaited_once_with(RID, "steer_queued", {"message": result["message"]})


@pytest.mark.asyncio
async def test_repeated_steer_id_returns_the_same_message_without_a_second_event():
    ctx = RunContext(dict(RUN), OPERATOR)
    service, store = steer_service(created=False, ctx=ctx)
    await service.add_steer(OPERATOR, RID, {"id": MID, "message": "只看 demo"})
    store.event.assert_not_awaited()
    assert ctx.steer_pending is False


@pytest.mark.asyncio
@pytest.mark.parametrize("change, body, status, code", [
    ({"run": {**RUN, "origin": "mcp"}}, {"id": MID, "message": "x"}, 400, "steer_unsupported"),
    ({"run": {**RUN, "origin": "wecom"}}, {"id": MID, "message": "x"}, 400, "steer_unsupported"),
    ({"channel": "wecom"}, {"id": MID, "message": "x"}, 400, "steer_unsupported"),
    ({}, {"id": "not-a-uuid", "message": "x"}, 400, "invalid_request"),
    ({}, {"message": "x"}, 400, "invalid_request"),
    ({}, {"id": MID, "message": "   "}, 400, "invalid_request"),
    ({}, {"id": MID, "message": "字" * 100001}, 400, "invalid_request"),
    ({}, {"id": MID, "message": ["x"]}, 400, "invalid_request"),
])
async def test_add_steer_rejects_other_channels_and_bad_bodies_before_writing(change, body, status, code):
    service, store = steer_service(**change)
    with pytest.raises(AIError) as denied:
        await service.add_steer(OPERATOR, RID, body)
    assert (denied.value.status, denied.value.code) == (status, code)
    store.add_steer.assert_not_awaited()
    store.event.assert_not_awaited()


@pytest.mark.asyncio
async def test_malformed_run_id_is_not_found_without_touching_the_database():
    service, store = steer_service()
    for call in (service.add_steer(OPERATOR, "run-1", {"id": MID, "message": "x"}),
                 service.withdraw_steer(OPERATOR, "run-1", MID), service.run_detail(OPERATOR, "status")):
        with pytest.raises(AIError) as denied:
            await call
        assert (denied.value.status, denied.value.code) == (404, "not_found")
    store.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_store_rejections_pass_through_unchanged():
    service, store = steer_service()
    for error in (AIError("这一轮已经结束", 409, "run_finished"), AIError("太多", 409, "too_many_queued")):
        store.add_steer.side_effect = error
        with pytest.raises(AIError) as denied:
            await service.add_steer(OPERATOR, RID, {"id": MID, "message": "x"})
        assert denied.value is error
    store.event.assert_not_awaited()


# ---------------------------------------------------------------- 立即发送

NEW_RUN = {"id": NEW_RID, "session_id": RUN["session_id"], "status": "running", "origin": "chat", "scope": SCOPE, "skill_ids": []}
QUESTION = {"id": MID, "run_id": NEW_RID, "role": "user", "content": "只看 demo\n\n还有日志", "kind": None, "steer_state": None,
            "queued_at": None}


def steer_now_service(run=RUN, channel="web", queued=True, promoted=None):
    calls = []
    store = SimpleNamespace(run=AsyncMock(return_value=dict(run)), one=AsyncMock(return_value={"channel": channel}),
                            queued_steers=AsyncMock(return_value=[{"id": MID}] if queued else []),
                            promote_steers=AsyncMock(side_effect=lambda r: calls.append("promote") or promoted),
                            event=AsyncMock())
    runtime = SimpleNamespace(contexts={}, tasks={}, start=MagicMock(),
                              cancel=AsyncMock(side_effect=lambda *a, **k: calls.append("cancel")))
    service = Service(store, None, runtime)
    service.start_followup = AsyncMock(side_effect=lambda *a: calls.append("followup") or "running")
    return service, store, runtime, calls


@pytest.mark.asyncio
async def test_steer_now_stops_the_turn_keeping_its_steers_then_starts_them_as_a_new_turn():
    service, store, runtime, calls = steer_now_service(promoted={"run": dict(NEW_RUN), "message": dict(QUESTION)})
    result = await service.steer_now(OPERATOR, RID.upper(), {"provider": PROVIDER})
    assert result == {"run_id": NEW_RID, "status": "running", "message": QUESTION}
    assert calls == ["cancel", "promote", "followup"]
    run, identity = runtime.cancel.await_args.args
    assert run["id"] == RID and identity is OPERATOR and runtime.cancel.await_args.kwargs == {"keep_steers": True}
    new_run, identity, provider, message = service.start_followup.await_args.args
    assert new_run == NEW_RUN and identity is OPERATOR and message == QUESTION
    assert isinstance(provider, Provider) and provider.model == "deepseek-flash"
    store.run.assert_awaited_once_with(RID, OPERATOR)
    # 旧任务的 done(cancelled) 由停止发出，这里不另发事件
    store.event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change, rid, body, status, code", [
    ({}, "run-1", {"provider": PROVIDER}, 404, "not_found"),
    ({"run": {**RUN, "origin": "mcp"}}, RID, {"provider": PROVIDER}, 400, "steer_unsupported"),
    ({"run": {**RUN, "origin": "wecom"}}, RID, {"provider": PROVIDER}, 400, "steer_unsupported"),
    ({"channel": "wecom"}, RID, {"provider": PROVIDER}, 400, "steer_unsupported"),
    ({"run": {**RUN, "status": "completed"}}, RID, {"provider": PROVIDER}, 409, "run_finished"),
    ({"run": {**RUN, "status": "cancelled"}}, RID, {"provider": PROVIDER}, 409, "run_finished"),
    ({"run": {**RUN, "cancel_requested": True}}, RID, {"provider": PROVIDER}, 409, "run_finished"),
    ({"queued": False}, RID, {"provider": PROVIDER}, 409, "nothing_queued"),
    # 模型配置有问题先报错：不能停了旧任务却开不了新的
    ({}, RID, {"provider": {"source": "wecom"}}, 409, "shared_model_unavailable"),
    ({}, RID, {}, 400, "invalid_request"),
])
async def test_steer_now_rejects_before_stopping_anything(change, rid, body, status, code):
    service, store, runtime, calls = steer_now_service(**change)
    with pytest.raises(AIError) as denied:
        await service.steer_now(OPERATOR, rid, body)
    assert (denied.value.status, denied.value.code) == (status, code)
    assert calls == [] and store.event.await_count == 0


@pytest.mark.asyncio
async def test_steer_now_waiting_for_approval_is_allowed():
    service, _, runtime, calls = steer_now_service(run={**RUN, "status": "waiting_approval"},
                                                   promoted={"run": dict(NEW_RUN), "message": dict(QUESTION)})
    assert (await service.steer_now(OPERATOR, RID, {"provider": PROVIDER}))["run_id"] == NEW_RID
    assert calls == ["cancel", "promote", "followup"]


@pytest.mark.asyncio
async def test_steer_now_after_the_steers_were_withdrawn_reports_nothing_queued_but_the_turn_is_stopped():
    service, store, runtime, calls = steer_now_service(promoted=None)
    with pytest.raises(AIError) as empty:
        await service.steer_now(OPERATOR, RID, {"provider": PROVIDER})
    assert (empty.value.status, empty.value.code) == (409, "nothing_queued")
    assert calls == ["cancel", "promote"] and store.event.await_count == 0


@pytest.mark.asyncio
async def test_steer_now_into_a_session_that_already_has_another_live_run_drops_the_steers():
    service, store, runtime, calls = steer_now_service(promoted={"dropped": [MID]})
    with pytest.raises(AIError) as busy:
        await service.steer_now(OPERATOR, RID, {"provider": PROVIDER})
    assert (busy.value.status, busy.value.code) == (409, "run_active")
    assert calls == ["cancel", "promote"]
    store.event.assert_awaited_once_with(RID, "steer_dropped", {"ids": [MID]})


# ---------------------------------------------------------------- 补充开的新一轮怎么启动

def followup_service(state=None, prepare=None):
    store = SimpleNamespace(one=AsyncMock(return_value=state or {"status": "running", "cancel_requested": False}),
                            message=AsyncMock(side_effect=lambda run, role, content, *a, **k: {"id": "m-1", "role": role, "content": content}),
                            event=AsyncMock(), status=AsyncMock())
    gateway = SimpleNamespace(mcp=SimpleNamespace(catalogue=AsyncMock(return_value=[{"name": "tickets", "tools": []}])))
    runtime = SimpleNamespace(contexts={}, tasks={}, start=MagicMock())
    service = Service(store, gateway, runtime)
    service.scope_context = AsyncMock(**(prepare or {"return_value": {"capabilities": {"agent": {"online": True}},
                                                                      "_architecture_summary": "入口 → 网关"}}))
    return service, store, runtime


def test_service_hands_its_followup_starter_to_the_runtime():
    runtime = SimpleNamespace(contexts={})
    service = Service(SimpleNamespace(), None, runtime)
    assert runtime.followup == service.start_followup
    Service(SimpleNamespace(), None, None)   # 没有 runtime 的测试替身照样能建


@pytest.mark.asyncio
async def test_followup_prepares_the_turn_like_a_new_question_and_starts_it():
    service, store, runtime = followup_service()
    run = {**NEW_RUN, "skill_ids": ["kubedoor-k8s"]}
    provider = Provider.parse(PROVIDER)
    assert await service.start_followup(run, OPERATOR, provider, dict(QUESTION)) == "running"
    service.scope_context.assert_awaited_once_with(OPERATOR, SCOPE)
    service.gateway.mcp.catalogue.assert_awaited_once_with(OPERATOR)
    started, identity, used, message = runtime.start.call_args.args
    assert started is run and identity is OPERATOR and used is provider and message == "只看 demo\n\n还有日志"
    assert run["capabilities"] == {"agent": {"online": True}} and run["_architecture_summary"] == "入口 → 网关"
    assert run["_mcp"] == [{"name": "tickets", "tools": []}]
    assert run["_effective_skill_ids"] == ["kubedoor-visual", "kubedoor-k8s"]
    store.status.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error, reason, code", [
    (AIError("集群未登记或无法确认集群身份", 404, "cluster_not_found"), "集群未登记或无法确认集群身份", "cluster_not_found"),
    (RuntimeError("master 10.0.0.1 拒绝连接"), "准备新一轮失败（RuntimeError），请稍后重新发送", "followup_failed"),
])
async def test_followup_that_cannot_be_prepared_fails_the_new_turn_with_a_reason_instead_of_raising(error, reason, code):
    service, store, runtime = followup_service(prepare={"side_effect": error})
    run = dict(NEW_RUN)
    assert await service.start_followup(run, OPERATOR, Provider.parse(PROVIDER), dict(QUESTION)) == "failed"
    runtime.start.assert_not_called()
    text = "没能开始处理补充的消息：" + reason
    assert store.message.await_args.args[:3] == (run, "assistant", text)
    store.status.assert_awaited_once_with(NEW_RID, "failed", text)
    events = [(call.args[1], call.args[2]) for call in store.event.await_args_list]
    assert [kind for kind, _ in events] == ["message", "error", "done"]
    assert events[1][1] == {"message": text, "code": code} and events[2][1] == {"status": "failed"}


@pytest.mark.asyncio
@pytest.mark.parametrize("prepare", [None, {"side_effect": AIError("集群未登记", 404, "cluster_not_found")}])
async def test_followup_stopped_while_being_prepared_is_not_started_or_failed(prepare):
    service, store, runtime = followup_service(state={"status": "cancelled", "cancel_requested": True}, prepare=prepare)
    assert await service.start_followup(dict(NEW_RUN), OPERATOR, Provider.parse(PROVIDER), dict(QUESTION)) == "cancelled"
    runtime.start.assert_not_called()
    store.message.assert_not_awaited()
    store.status.assert_not_awaited()
    store.event.assert_not_awaited()


# ---------------------------------------------------------------- 撤回

@pytest.mark.asyncio
async def test_withdraw_only_while_still_queued():
    service, store = steer_service()
    assert await service.withdraw_steer(OPERATOR, RID, MID) == {"id": MID, "withdrawn": True}
    store.event.assert_awaited_once_with(RID, "steer_withdrawn", {"id": MID})

    store.event.reset_mock()
    store.withdraw_steer.return_value = None
    store.one.return_value = {"id": MID}            # 还在，但已经不是排队中
    with pytest.raises(AIError) as delivered:
        await service.withdraw_steer(OPERATOR, RID, MID)
    assert (delivered.value.status, delivered.value.code) == (409, "steer_delivered")
    store.one.return_value = None
    with pytest.raises(AIError) as missing:
        await service.withdraw_steer(OPERATOR, RID, MID)
    assert (missing.value.status, missing.value.code) == (404, "not_found")
    store.event.assert_not_awaited()


# ---------------------------------------------------------------- 任务详情 / 进行中的任务

@pytest.mark.asyncio
async def test_run_detail_returns_pending_actions_only_while_waiting():
    service, store = steer_service(run={**RUN, "status": "waiting_approval"})
    detail = await service.run_detail(OPERATOR, RID)
    assert detail == {"id": RID, "session_id": RUN["session_id"], "status": "waiting_approval", "origin": "chat",
                      "scope": SCOPE, "event_seq": 9, "pending_actions": [{"action_id": "a-1"}]}
    store.run.assert_awaited_once_with(RID, OPERATOR)
    service, store = steer_service()
    assert (await service.run_detail(OPERATOR, RID))["pending_actions"] == []
    store.pending.assert_not_awaited()


@pytest.mark.asyncio
async def test_active_runs_only_lists_the_callers_live_web_sessions():
    service, store = steer_service()
    store.fetch.return_value = [{"session_id": "s-1", "run_id": RID, "status": "waiting_approval", "origin": "mcp", "title": "t"}]
    assert (await service.active_runs(OPERATOR))[0]["run_id"] == RID
    sql, *args = store.fetch.await_args.args
    assert args == ["operator"]
    for clause in ("r.username=$1", "s.username=$1", "s.channel='web'", "s.deleted_at IS NULL",
                   "r.status IN ('running','waiting_approval')"):
        assert clause in sql


# ---------------------------------------------------------------- 会话来源过滤

class CapturingStore:
    def __init__(self):
        self.calls = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        if sql.startswith("SELECT session_id,tag"):   # _attach_session_tags
            return []
        return [{"id": "s-1", "title": "MCP · pods", "origin": "mcp", "active_status": "waiting_approval",
                 "active_run_id": RID, "matched": "pods"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs, args, where", [
    ({}, ("chat", "operator"), "s.origin=$1 AND s.username=$2"),
    ({"origin": "mcp"}, ("mcp", "operator"), "s.origin=$1 AND s.username=$2"),
    ({"origin": None}, ("chat", "operator"), "s.origin=$1"),
    ({"origin": "mcp", "tag": "dns"}, ("mcp", "operator", "dns"), "t.tag=$3"),
])
async def test_list_filters_by_origin_in_the_database_and_carries_the_live_run(kwargs, args, where):
    store = CapturingStore()
    rows = await Service(store, None, None).list_sessions(OPERATOR, **kwargs)
    sql, actual = store.calls[0]
    assert actual == args and where in sql
    assert "LEFT JOIN LATERAL" in sql and "a.status AS active_status" in sql and "s.origin" in sql
    assert rows[0]["active_status"] == "waiting_approval" and rows[0]["origin"] == "mcp"


@pytest.mark.asyncio
async def test_admin_list_and_both_searches_use_the_origin_too():
    store = CapturingStore()
    service = Service(store, None, None)
    await service.list_sessions(Identity("admin", "admin"), all=True, origin="mcp")
    assert store.calls[-2][1] == ("mcp",) and "s.username=$" not in store.calls[-2][0]
    rows = await service.search_sessions(OPERATOR, "pods", origin="mcp")
    sql, args = store.calls[-2]
    assert args == ("operator", "%pods%", "mcp") and "s.origin=$3" in sql and "LEFT JOIN LATERAL" in sql
    assert rows[0]["snippet"] == "pods" and rows[0]["active_run_id"] == RID
    await service.search_sessions(Identity("admin", "admin"), "pods", all=True)
    sql, args = store.calls[-2]
    assert args == ("%pods%", "chat") and "s.origin=$2" in sql


@pytest.mark.asyncio
async def test_unknown_origin_is_rejected_before_querying():
    store = CapturingStore()
    for call in (Service(store, None, None).list_sessions(OPERATOR, origin="wecom"),
                 Service(store, None, None).search_sessions(OPERATOR, "x", origin="all")):
        with pytest.raises(AIError) as denied:
            await call
        assert (denied.value.status, denied.value.code) == (400, "invalid_origin")
    assert store.calls == []


# ---------------------------------------------------------------- HTTP 路由

HEADERS = {"X-Kubedoor-Token": "test-token", "X-User-Name": "operator", "X-User-Permission": "rw"}


def http_service():
    service = Service.__new__(Service)
    service.list_sessions = AsyncMock(return_value=[])
    service.search_sessions = AsyncMock(return_value=[])
    service.active_runs = AsyncMock(return_value=[{"run_id": RID}])
    service.run_detail = AsyncMock(return_value={"id": RID, "status": "running"})
    service.add_steer = AsyncMock(return_value={"message": {"id": MID}})
    service.withdraw_steer = AsyncMock(return_value={"id": MID, "withdrawn": True})
    service.steer_now = AsyncMock(return_value={"run_id": NEW_RID, "status": "running", "message": {"id": MID}})
    return service


def test_http_steer_now_route_passes_the_body_and_maps_errors():
    service = http_service()
    with TestClient(create_app(service, token="test-token")) as client:
        started = client.post(f"/api/ai/runs/{RID}/steer-now", headers=HEADERS, json={"provider": {"source": "wecom"}})
        service.steer_now = AsyncMock(side_effect=AIError("没有待发送的补充", 409, "nothing_queued"))
        empty = client.post(f"/api/ai/runs/{RID}/steer-now", headers=HEADERS, json={"provider": {"source": "wecom"}})
        wrong_method = client.get(f"/api/ai/runs/{RID}/steer-now", headers=HEADERS)
    assert started.status_code == 200 and started.json() == {"run_id": NEW_RID, "status": "running", "message": {"id": MID}}
    assert empty.status_code == 409 and empty.json()["error"] == {"code": "nothing_queued", "message": "没有待发送的补充"}
    assert wrong_method.status_code == 405


def test_http_routes_reach_the_new_endpoints():
    service = http_service()
    with TestClient(create_app(service, token="test-token")) as client:
        assert client.get("/api/ai/sessions?origin=mcp&all=1&tag=dns", headers=HEADERS).status_code == 200
        assert client.get("/api/ai/sessions?q=pods&origin=mcp", headers=HEADERS).status_code == 200
        active = client.get("/api/ai/sessions/active", headers=HEADERS)
        detail = client.get(f"/api/ai/runs/{RID}", headers=HEADERS)
        added = client.post(f"/api/ai/runs/{RID}/messages", headers=HEADERS, json={"id": MID, "message": "只看 demo"})
        withdrawn = client.delete(f"/api/ai/runs/{RID}/messages/{MID}", headers=HEADERS)
    assert service.list_sessions.await_args.kwargs == {"all": True, "tag": "dns", "origin": "mcp"}
    assert service.search_sessions.await_args.kwargs == {"all": False, "origin": "mcp"}
    assert active.json() == {"runs": [{"run_id": RID}]} and detail.json()["id"] == RID
    assert added.json() == {"message": {"id": MID}} and withdrawn.json()["withdrawn"] is True
    assert service.run_detail.await_args.args[1] == RID
    assert service.add_steer.await_args.args[1:] == (RID, {"id": MID, "message": "只看 demo"})
    assert service.withdraw_steer.await_args.args[1:] == (RID, MID)


def test_http_maps_errors_and_keeps_old_routes():
    service = http_service()
    service.list_sessions = AsyncMock(side_effect=AIError("origin 只能是 chat 或 mcp", 400, "invalid_origin"))
    service.add_steer = AsyncMock(side_effect=AIError("这一轮已经结束", 409, "run_finished"))
    with TestClient(create_app(service, token="test-token")) as client:
        bad = client.get("/api/ai/sessions?origin=x", headers=HEADERS)
        finished = client.post(f"/api/ai/runs/{RID}/messages", headers=HEADERS, json={"id": MID, "message": "x"})
        # 旧的批量状态接口仍是 POST；GET /runs/status 落到任务详情，按不存在处理
        wrong_method = client.post(f"/api/ai/runs/{RID}", headers=HEADERS, json={})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_origin"
    assert finished.status_code == 409 and finished.json()["error"]["code"] == "run_finished"
    assert wrong_method.status_code == 405
