"""外部 MCP 调用的会话：标成 origin=mcp，不管结果如何都写一条返回（以前只有成功才写，网页上只看得到请求）。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fakes import FakeStore
from kubedoor_ai.domain import AIError, Identity
from kubedoor_ai.gateway import PendingAction, RunContext
from kubedoor_ai.runtime import Runtime
from kubedoor_ai.service import Service


SCOPE = {"env": "cluster-a", "namespace": "demo", "deployment": None, "pod": None}
RUN = {"id": "run-mcp", "session_id": "session-mcp", "scope": SCOPE, "origin": "mcp", "status": "running"}
OPERATOR = Identity("operator", "rw")


class McpStore(FakeStore):
    def __init__(self):
        super().__init__()
        self.sessions = []
        self.errors = []

    async def one(self, sql, *args):
        if sql.startswith("INSERT INTO kubedoor_ai_sessions"):
            self.sessions.append(args)
            return {"id": RUN["session_id"], "title": args[2], "origin": args[4]}
        return await super().one(sql, *args)

    async def status(self, rid, status, error=None):
        self.errors.append(error)
        await super().status(rid, status, error)


def mcp_service(invoke=None, new_run=None):
    store = McpStore()
    gateway = SimpleNamespace(invoke=AsyncMock(**(invoke or {"return_value": {"success": True, "data": {"items": [1]}}})),
                              close_context=AsyncMock(), dispatch=AsyncMock(return_value={"success": True, "data": "ok"}))
    service = Service(store, gateway, SimpleNamespace(contexts={}, tasks={}))
    service.new_run = AsyncMock(**(new_run or {"return_value": (dict(RUN), True)}))
    return service, store


@pytest.mark.asyncio
async def test_successful_call_is_an_mcp_session_with_a_short_reply_and_a_tool_card():
    service, store = mcp_service()
    result = await service.mcp_call(OPERATOR, "pods", {"namespace": "demo"}, SCOPE, "agent")
    assert result == {"success": True, "data": {"items": [1]}}
    assert store.sessions[0][2:] == ("MCP · pods", None, "mcp")
    request, reply = store.messages
    assert request["role"] == "user" and '"operation": "pods"' in request["content"]
    assert reply["content"] == "调用成功"
    # 没有动作记录（预览阶段就返回等）时合成一张卡片，参数和结果都在里面
    assert reply["tools"] == [{"action_id": "mcp:run-mcp", "name": "pods", "source": "agent", "state": "succeeded",
                               "arguments": {"namespace": "demo"}, "result": result}]
    assert store.statuses == ["completed"] and [e["type"] for e in store.events] == ["message", "status", "done"]


@pytest.mark.asyncio
async def test_recorded_actions_become_the_tool_cards():
    async def invoke(ctx, operation, arguments, source, mcp):
        store.actions["a-1"] = {"id": "a-1", "run_id": RUN["id"], "operation": "restart_deployment", "source": "kubedoor",
                                "state": "succeeded", "arguments": {"deployment": "app"}, "preview": {}, "result": {"success": True}}
        return {"success": True}

    service, store = mcp_service(invoke={"side_effect": invoke})
    await service.mcp_call(OPERATOR, "restart_deployment", {"deployment": "app"}, SCOPE)
    assert [tool["id"] for tool in store.messages[-1]["tools"]] == ["a-1"]


@pytest.mark.asyncio
async def test_a_failed_result_is_reported_as_a_failure_in_the_reply():
    failed = {"success": False, "error": {"code": "invalid_arguments", "message": "缺少 namespace"}}
    service, store = mcp_service(invoke={"return_value": failed})
    assert await service.mcp_call(OPERATOR, "pods", {}, SCOPE) == failed
    assert store.messages[-1]["content"] == "调用失败：缺少 namespace"
    assert store.messages[-1]["tools"][0]["state"] == "failed" and store.statuses == ["completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error, reason, code", [
    (AIError("当前账号没有这个集群的读写权限", 403, "permission_denied"), "当前账号没有这个集群的读写权限", "permission_denied"),
    (RuntimeError("socket closed"), "工具执行失败，请核验实际状态", "tool_failed"),
])
async def test_tool_errors_are_kept_in_the_session_and_still_raised_to_the_client(error, reason, code):
    service, store = mcp_service(invoke={"side_effect": error})
    with pytest.raises(type(error)):
        await service.mcp_call(OPERATOR, "delete_pod", {"pod": "p"}, SCOPE)
    request, reply = store.messages
    assert reply["content"] == f"调用失败：{reason}"
    assert reply["tools"][0]["state"] == "failed"
    assert reply["tools"][0]["result"] == {"success": False, "error": {"code": code, "message": reason}}
    # 失败原因也记到任务上（会话详情的 last_run.error）
    assert store.statuses == ["failed"] and store.errors == [reason]
    assert "socket closed" not in str(store.messages)


@pytest.mark.asyncio
async def test_failure_before_the_run_exists_still_leaves_the_request_and_the_reason():
    service, store = mcp_service(new_run={"side_effect": AIError("集群未登记或无法确认集群身份", 404, "cluster_not_found")})
    with pytest.raises(AIError):
        await service.mcp_call(OPERATOR, "pods", {}, SCOPE)
    assert [m["role"] for m in store.messages] == ["user", "assistant"]
    assert store.messages[1]["content"] == "调用失败：集群未登记或无法确认集群身份"
    service.gateway.invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_call_only_records_the_request_until_someone_decides():
    preview = {"action_id": "a-1", "name": "delete_pod"}
    service, store = mcp_service(invoke={"side_effect": PendingAction(preview)})
    result = await service.mcp_call(OPERATOR, "delete_pod", {"pod": "p"}, SCOPE)
    assert result["pending"] is True and result["browserlink"].endswith("ai_session=session-mcp&ai_run=run-mcp")
    assert [m["role"] for m in store.messages] == ["user"]
    assert store.statuses == ["waiting_approval"]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision, dispatch, expected", [
    ("approve", {"return_value": {"success": True}}, "已批准并执行：调用成功"),
    ("approve", {"return_value": {"success": False, "error": {"message": "Pod 不存在"}}}, "已批准并执行：调用失败：Pod 不存在"),
    ("reject", {"return_value": None}, "已拒绝，操作没有执行。"),
])
async def test_decision_writes_a_one_line_reply_with_the_action_card(decision, dispatch, expected):
    service, store = mcp_service()
    service.gateway.dispatch = AsyncMock(**dispatch)
    store.actions["a-1"] = {"id": "a-1", "run_id": RUN["id"], "operation": "delete_pod", "source": "kubedoor",
                            "state": "pending", "arguments": {"pod": "p"}, "preview": {}, "result": None}
    await service.finish_mcp(RunContext(dict(RUN), OPERATOR), {"id": "a-1"}, decision)
    assert store.messages[-1]["content"] == expected
    assert [tool["id"] for tool in store.messages[-1]["tools"]] == ["a-1"]
    assert store.statuses[-1] == "completed"


@pytest.mark.asyncio
async def test_stopping_a_pending_mcp_call_writes_why_nothing_ran():
    store = FakeStore()
    store.actions["a-1"] = {"id": "a-1", "run_id": RUN["id"], "operation": "delete_pod", "source": "kubedoor",
                            "state": "pending", "arguments": {"pod": "p"}, "preview": {}, "result": None}
    store.drop_steers = AsyncMock(side_effect=AssertionError("MCP 任务没有补充"))
    await Runtime(store, None, None).cancel({**RUN, "status": "waiting_approval"}, OPERATOR)
    assert store.messages[-1]["content"] == "已停止，操作没有执行。"
    assert [tool["id"] for tool in store.messages[-1]["tools"]] == ["a-1"]
    assert store.statuses == ["cancelled"] and [e["type"] for e in store.events][-3:] == ["message", "status", "done"]
    store.drop_steers.assert_not_awaited()
