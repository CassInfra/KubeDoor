"""网关里的 tccli：固定本地执行、只读直跑、变更走审批、密码类参数打码。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from kubedoor_ai.domain import AIError, CredentialCipher, Identity
from kubedoor_ai.gateway import Gateway, PendingAction, RunContext
from kubedoor_ai.service import Service
from kubedoor_tools import executor as tools_executor
from fakes import FakeStore, stub_control


def context(permission="rw"):
    return RunContext({"id": "run-1", "session_id": "session-1",
                       "scope": {"env": "cluster-a", "namespace": "default", "deployment": None, "pod": None}},
                      Identity("user", permission))


@pytest.fixture(autouse=True)
def credentials():
    tools_executor.TENCENTCLOUD_ENV.clear()
    tools_executor.TENCENTCLOUD_ENV.update({"TENCENTCLOUD_SECRET_ID": "AKIDtest", "TENCENTCLOUD_SECRET_KEY": "secret"})
    yield
    tools_executor.TENCENTCLOUD_ENV.clear()


@pytest.fixture
def gateway():
    store = FakeStore()
    gateway = Gateway(store, CredentialCipher("ab" * 32), "http://fixed-master", "service-secret")
    gateway.local_executor = SimpleNamespace(
        execute=AsyncMock(return_value={"success": True, "data": {"RequestId": "req-1"}}),
        cancel=AsyncMock(), close=AsyncMock())
    return stub_control(gateway)


@pytest.mark.asyncio
async def test_read_only_tccli_runs_locally_without_kubeconfig(gateway, monkeypatch):
    gateway.store.connection = AsyncMock(return_value=None)
    gateway.choose_source = AsyncMock(return_value="agent")
    result = await gateway.invoke(context(), "diagnostic",
                                  {"program": "tccli", "argv": ["cdb", "DescribeDBInstances", "--region", "ap-guangzhou"]},
                                  call_id="tc-read")
    assert result["success"] is True
    gateway.choose_source.assert_not_awaited()
    gateway.store.connection.assert_not_awaited()
    action = next(iter(gateway.store.actions.values()))
    assert action["source"] == "direct" and action["read_only"] is True
    assert action["preview"]["command"] == "tccli cdb DescribeDBInstances --region ap-guangzhou"
    gateway.local_executor.execute.assert_awaited_once()
    assert gateway.local_executor.execute.await_args.kwargs["call_id"] == "tc-read"
    await gateway.close()


@pytest.mark.asyncio
async def test_write_tccli_requires_approval_and_masks_password(gateway, permission_policy):
    permission_policy.policy["ops"]["tencentcloud.write"]["approval"] = True
    arguments = {"program": "tccli", "argv": ["cdb", "CreateDBInstances", "--region", "ap-guangzhou",
                                              "--Password", "Secret123", "--InstanceName", "demo"]}
    with pytest.raises(PendingAction) as pending:
        await gateway.invoke(context("admin"), "diagnostic", arguments, call_id="tc-write", mcp=True)
    shown = pending.value.action
    assert "Secret123" not in shown["preview"]["command"]
    assert "--Password [redacted]" in shown["preview"]["command"]
    # 审批卡片外层的 arguments 也要打码（会话恢复时还会从 kubedoor_ai_actions 再读一次）
    assert "Secret123" not in str(shown["arguments"])
    assert "--Password" in str(shown["arguments"]) and "[redacted]" in str(shown["arguments"])
    action = gateway.store.actions[shown["action_id"]]
    assert action["read_only"] is False
    # 冻结的执行参数仍是真实值
    assert action["arguments"]["argv"][5] == "Secret123"
    gateway.local_executor.execute.assert_not_awaited()
    await gateway.dispatch(context("admin"), action)
    gateway.local_executor.execute.assert_awaited_once()
    starts = [event for event in gateway.store.events if event["type"] == "tool_start"]
    assert starts and "Secret123" not in str(starts[0]["data"]["arguments"])
    assert "[redacted]" in str(starts[0]["data"]["arguments"])
    await gateway.close()


@pytest.mark.asyncio
async def test_tccli_masks_password_inside_a_json_parameter(gateway, permission_policy):
    permission_policy.policy["ops"]["tencentcloud.write"]["approval"] = True
    arguments = {"program": "tccli", "argv": ["dbs", "CreateConnectTestJob", "--region", "ap-guangzhou",
                                              "--Endpoint", '{"Password":"Secret123","UserName":"dba"}']}
    with pytest.raises(PendingAction) as pending:
        await gateway.invoke(context("admin"), "diagnostic", arguments, call_id="tc-json", mcp=True)
    shown = pending.value.action
    assert "Secret123" not in shown["preview"]["command"]
    assert "[redacted]" in shown["preview"]["command"]
    assert "Secret123" not in str(shown["arguments"])
    await gateway.close()


@pytest.mark.asyncio
async def test_read_only_user_can_query_but_cannot_change_tencent_cloud(gateway):
    # tccli 查询默认连只读都能用；变更默认只有管理员
    result = await gateway.invoke(context("read"), "diagnostic",
                                  {"program": "tccli", "argv": ["cdb", "DescribeDBInstances"]},
                                  call_id="tc-read-only")
    assert result["success"] is True
    with pytest.raises(AIError) as error:
        await gateway.invoke(context("read"), "diagnostic",
                             {"program": "tccli", "argv": ["cdb", "CreateDBInstance"]},
                             call_id="tc-write-read-only")
    assert error.value.code == "permission_denied"
    await gateway.close()


@pytest.mark.asyncio
async def test_tccli_without_credentials_is_rejected_before_creating_an_action(gateway):
    tools_executor.TENCENTCLOUD_ENV.clear()
    with pytest.raises(AIError) as error:
        await gateway.invoke(context(), "diagnostic", {"program": "tccli", "argv": ["cdb", "DescribeDBInstances"]})
    assert error.value.code == "credentials_missing"
    assert gateway.store.actions == {}
    gateway.local_executor.execute.assert_not_awaited()
    await gateway.close()


@pytest.mark.asyncio
async def test_tccli_cannot_be_dispatched_to_agent(gateway):
    with pytest.raises(AIError) as error:
        await gateway.invoke(context(), "diagnostic", {"program": "tccli", "argv": ["cdb", "DescribeDBInstances"]},
                             source="agent")
    assert error.value.code == "invalid_source"
    await gateway.close()


class RunStore(FakeStore):
    def __init__(self):
        super().__init__()
        self.run_row = {"id": "run-1", "session_id": "session-1", "username": "user", "status": "waiting_approval",
                        "cancel_requested": False, "origin": "chat",
                        "scope": {"env": "cluster-a", "namespace": "default"}}

    async def run(self, rid, identity):
        if rid != self.run_row["id"] or identity.username != self.run_row["username"]:
            raise AIError("任务不存在", 404, "not_found")
        return dict(self.run_row)


@pytest.mark.parametrize("operation,arguments", [
    ("diagnostic", {"program": "tccli", "argv": ["cdb", "CreateDBInstances", "--region", "ap-guangzhou"]}),
    ("script", {"language": "python", "code": "print('ok')"}),
])
@pytest.mark.asyncio
async def test_decision_approves_local_direct_without_checking_kubeconfig(gateway, permission_policy, operation, arguments):
    permission_policy.policy["ops"]["tencentcloud.write"]["approval"] = True
    permission_policy.policy["ops"]["ai.script"]["approval"] = True
    store = RunStore()
    gateway.store = store
    with pytest.raises(PendingAction) as pending:
        await gateway.invoke(context("admin"), operation, arguments, call_id=f"{operation}-approve", mcp=True)
    action = store.actions[pending.value.action["action_id"]]
    assert action["source"] == "direct" and action["connection_revision"] is None
    action["interrupt_id"] = "interrupt-1"
    # tccli 和脚本固定在 kubedoor-ai 本地执行，批准时不应再查集群 kubeconfig
    store.connection = AsyncMock(side_effect=AssertionError("本地操作批准不应读取 kubeconfig"))
    runtime = SimpleNamespace(tasks={}, contexts={}, start=Mock())
    service = Service(store, gateway, runtime)
    service.ensure_env = AsyncMock(return_value={"env": "cluster-a", "online": True, "ai_tools": True})
    body = {"action_id": action["id"], "decision": "approve",
            "provider": {"base_url": "http://model/v1", "api_key": "k", "model": "m"}}
    assert (await service.decision(Identity("user", "admin"), "run-1", body))["status"] == "running"
    runtime.start.assert_called_once()
    store.connection.assert_not_awaited()
    await gateway.close()
