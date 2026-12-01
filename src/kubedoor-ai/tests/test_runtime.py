import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware import AgentMiddleware, ModelRequest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphRecursionError
from langgraph.types import Command

from kubedoor_ai.domain import AIError, CredentialCipher, Identity, Provider
from kubedoor_ai.gateway import Gateway, RunContext
from kubedoor_ai.runtime import (MAX_MODEL_CALLS, MODEL_CALL_NOTICE, MODEL_CALL_WARN, Runtime, SecretStreamRedactor,
                                 SecretRedactionMiddleware, UsageMiddleware, make_model)
from fakes import FakeStore, ScriptedModel, stub_control


def setup(responses):
    store = FakeStore()
    gateway = Gateway(store, CredentialCipher("ab" * 32), "http://master", "internal")
    gateway.execute_action = AsyncMock(return_value={"success": True, "data": {"replicas": 3}})
    stub_control(gateway)
    saver = InMemorySaver()
    model = ScriptedModel(responses=responses)
    runtime = Runtime(store, gateway, saver, model_factory=lambda _: model)
    run = {"id": "run-1", "session_id": "session-1", "scope": {"env": "cluster-a", "namespace": "default", "deployment": None, "pod": None}, "skill_ids": []}
    ctx = RunContext(run, Identity("operator", "rw"), secrets=("provider-private-key",))
    return runtime, ctx, Provider("http://model/v1", "provider-private-key", "test-model")


@pytest.mark.asyncio
async def test_real_deepagent_checkpoint_interrupt_and_precise_resume():
    call = AIMessage(content="准备修改", tool_calls=[{"name": "kubedoor_tool", "args": {"operation": "scale_deployment", "source": "kubedoor", "arguments": {"namespace": "other", "deployment": "app", "replicas": 3}}, "id": "call_1", "type": "tool_call"}])
    runtime, ctx, provider = setup([call, AIMessage(content="已核验，副本数为 3。")])
    await runtime.run_graph(ctx, provider, "扩容所选集群 other 命名空间的 app", None)
    assert runtime.store.statuses[-1] == "waiting_approval"
    runtime.gateway.execute_action.assert_not_awaited()
    action = next(iter(runtime.store.actions.values()))
    assert action["interrupt_id"]
    await runtime.run_graph(ctx, provider, None, {action["interrupt_id"]: {"action_id": action["id"], "decision": "approve"}})
    runtime.gateway.execute_action.assert_awaited_once()
    assert runtime.store.statuses[-1] == "completed"
    assert runtime.store.messages[-1]["tools"][0]["arguments"]["replicas"] == 3
    await runtime.gateway.close()


@pytest.mark.asyncio
async def test_rejection_never_executes_and_is_visible_to_model():
    call = AIMessage(content="", tool_calls=[{"name": "kubedoor_tool", "args": {"operation": "delete_pod", "source": "kubedoor", "arguments": {"namespace": "default", "pod": "p"}}, "id": "call_1", "type": "tool_call"}])
    runtime, ctx, provider = setup([call, AIMessage(content="操作已拒绝。")])
    await runtime.run_graph(ctx, provider, "删除 Pod", None)
    action = next(iter(runtime.store.actions.values()))
    await runtime.run_graph(ctx, provider, None, {action["interrupt_id"]: {"action_id": action["id"], "decision": "reject"}})
    runtime.gateway.execute_action.assert_not_awaited()
    assert runtime.store.actions[action["id"]]["state"] == "rejected"
    assert runtime.store.statuses[-1] == "completed"
    await runtime.gateway.close()


@pytest.mark.asyncio
async def test_secret_echo_is_removed_before_checkpoint_not_just_in_ui():
    runtime, ctx, provider = setup([AIMessage(content="upstream echo provider-private-key", id="echo-provider-private-key", name="provider-private-key")])
    await runtime.run_graph(ctx, provider, "user echo provider-private-key", None)
    assert runtime.store.statuses[-1] == "completed"
    checkpoint = await runtime.checkpointer.aget_tuple({"configurable": {"thread_id": "session-1"}})
    assert "provider-private-key" not in str(checkpoint)
    checkpoints = [str(item) async for item in runtime.checkpointer.alist({"configurable": {"thread_id": "session-1"}})]
    assert "provider-private-key" not in "\n".join(checkpoints)
    state = await runtime.graph(ctx, provider).aget_state({"configurable": {"thread_id": "session-1"}})
    assert "[redacted]" in str(state.values["messages"])
    assert "provider-private-key" not in str(state.values["messages"])
    assert "provider-private-key" not in str(written_messages(runtime.checkpointer))
    assert "provider-private-key" not in str(runtime.store.events)
    assert "provider-private-key" not in str(runtime.store.messages)
    await runtime.gateway.close()


def written_messages(saver):
    """Messages stored as writes of the delta-encoded messages channel."""
    written = []
    for writes in saver.writes.values():
        for _, channel, value, _ in writes.values():
            if channel == "messages":
                loaded = saver.serde.loads_typed(value)
                written.extend(loaded if isinstance(loaded, list) else [loaded])
    return written


@pytest.mark.asyncio
async def test_checkpoint_writes_only_new_messages_each_turn():
    runtime, ctx, provider = setup([AIMessage(content="答" * 2000)])
    for index in range(12):
        turn = RunContext({**ctx.run, "id": f"run-{index}"}, ctx.identity, secrets=ctx.secrets)
        await runtime.run_graph(turn, provider, f"第 {index} 轮问题：" + "问" * 2000, None)
        assert runtime.store.statuses[-1] == "completed"
        # 每轮只新增一条用户消息和一条回答；中间件不能把整段历史再写一遍
        assert len(written_messages(runtime.checkpointer)) == 2 * (index + 1)
    state = await runtime.graph(ctx, provider).aget_state({"configurable": {"thread_id": "session-1"}})
    assert len(state.values["messages"]) == 24
    await runtime.gateway.close()


@pytest.mark.asyncio
async def test_tool_results_are_scrubbed_once_when_created_and_history_is_never_rescanned():
    middleware = SecretRedactionMiddleware(("provider-private-key",))
    leaked = ToolMessage(content="tool echo provider-private-key", tool_call_id="call-x", id="tool-x")
    assert await middleware.awrap_tool_call(None, AsyncMock(return_value=leaked)) is leaked
    assert leaked.content == "tool echo [redacted]"
    # DeepAgents 的文件、子 Agent 工具把 ToolMessage 放在 Command 的状态更新里返回
    nested = ToolMessage(content="password=hunter2 provider-private-key", tool_call_id="call-y")
    command = Command(update={"messages": [nested], "files": {}})
    assert await middleware.awrap_tool_call(None, AsyncMock(return_value=command)) is command
    assert "hunter2" not in nested.content and "provider-private-key" not in nested.content
    # 每次模型调用前后重扫全部历史的开销随对话增长；只在消息产生时处理
    assert SecretRedactionMiddleware.before_model is AgentMiddleware.before_model
    assert SecretRedactionMiddleware.after_model is AgentMiddleware.after_model


@pytest.mark.asyncio
async def test_parallel_interrupt_decisions_restore_only_selected_action():
    calls = [{"name": "kubedoor_tool", "args": {"operation": "delete_pod", "source": "kubedoor", "arguments": {"namespace": "default", "pod": pod}}, "id": f"call_{pod}", "type": "tool_call"} for pod in ("p1", "p2")]
    runtime, ctx, provider = setup([AIMessage(content="", tool_calls=calls), AIMessage(content="两项决定已处理。")])
    await runtime.run_graph(ctx, provider, "删除两个 Pod", None)
    actions = list(runtime.store.actions.values())
    assert len(actions) == 2
    assert len({a["interrupt_id"] for a in actions}) == 2
    first = actions[0]
    await runtime.run_graph(ctx, provider, None, {first["interrupt_id"]: {"action_id": first["id"], "decision": "approve"}})
    assert runtime.store.statuses[-1] == "waiting_approval"
    runtime.gateway.execute_action.assert_awaited_once()
    second = runtime.store.actions[actions[1]["id"]]
    await runtime.run_graph(ctx, provider, None, {second["interrupt_id"]: {"action_id": second["id"], "decision": "reject"}})
    runtime.gateway.execute_action.assert_awaited_once()
    assert runtime.store.statuses[-1] == "completed"
    await runtime.gateway.close()


@pytest.mark.asyncio
async def test_multi_cluster_repeat_resumes_each_approval_without_redispatch():
    call = AIMessage(content="", tool_calls=[{
        "name": "kubedoor_tool", "id": "repeat", "type": "tool_call", "args": {
            "operation": "repeat_on_clusters", "arguments": {
                "operation": "delete_pod", "arguments": {"namespace": "default", "pod": "test-pod"},
            },
        },
    }])
    runtime, ctx, provider = setup([call, AIMessage(content="各集群已处理。")])
    ctx.identity = Identity("admin", "admin")
    ctx.run["scope"].update(envs=["cluster-a", "cluster-b", "cluster-c"], namespace=None)

    await runtime.run_graph(ctx, provider, "在所选集群处理同一个测试 Pod", None)
    for env, decision in (("cluster-a", "approve"), ("cluster-b", "reject"), ("cluster-c", "approve")):
        assert runtime.store.statuses[-1] == "waiting_approval"
        pending = [action for action in runtime.store.actions.values() if action["state"] == "pending"]
        assert len(pending) == 1 and pending[0]["preview"]["env"] == env
        action = pending[0]
        await runtime.run_graph(ctx, provider, None, {
            action["interrupt_id"]: {"action_id": action["id"], "decision": decision},
        })

    assert runtime.store.statuses[-1] == "completed"
    assert [call.args[0].run["scope"]["env"] for call in runtime.gateway.execute_action.await_args_list] == ["cluster-a", "cluster-c"]
    assert ctx.run["scope"]["envs"] == ["cluster-a", "cluster-b", "cluster-c"]
    assert [event["data"]["env"] for event in runtime.store.events if event["type"] == "approval"] == ctx.run["scope"]["envs"]
    await runtime.gateway.close()


@pytest.mark.asyncio
async def test_multi_cluster_tool_rejects_unselected_targets_before_any_dispatch():
    runtime, ctx, _ = setup([])
    ctx.identity = Identity("admin", "admin")
    ctx.run["scope"].update(envs=["cluster-a", "cluster-b"], namespace=None)
    with pytest.raises(AIError) as denied:
        await runtime.gateway.invoke(ctx, "repeat_on_clusters", {
            "operation": "events", "envs": ["cluster-a", "outside"],
        })
    assert denied.value.code == "scope_violation"
    with pytest.raises(AIError, match="明确指定"):
        await runtime.gateway.invoke(ctx, "events", {})
    runtime.gateway.execute_action.assert_not_awaited()
    result = await runtime.gateway.invoke(ctx, "repeat_on_clusters", {"operation": "events"})
    assert [row["env"] for row in result["clusters"]] == ["cluster-a", "cluster-b"]
    assert runtime.gateway.execute_action.await_count == 2
    await runtime.gateway.close()


@pytest.mark.asyncio
async def test_subagent_mutation_uses_same_approval_gateway():
    delegation = AIMessage(content="", tool_calls=[{"name": "task", "args": {"description": "删除目标 Pod", "subagent_type": "general-purpose"}, "id": "delegate", "type": "tool_call"}])
    mutation = AIMessage(content="", tool_calls=[{"name": "kubedoor_tool", "args": {"operation": "delete_pod", "source": "kubedoor", "arguments": {"namespace": "default", "pod": "p"}}, "id": "child-call", "type": "tool_call"}])
    runtime, ctx, provider = setup([delegation, mutation, AIMessage(content="子任务已完成。"), AIMessage(content="完成。")])
    await runtime.run_graph(ctx, provider, "委派删除 Pod", None)
    assert runtime.store.statuses[-1] == "waiting_approval"
    action = next(iter(runtime.store.actions.values()))
    runtime.gateway.execute_action.assert_not_awaited()
    await runtime.run_graph(ctx, provider, None, {action["interrupt_id"]: {"action_id": action["id"], "decision": "reject"}})
    runtime.gateway.execute_action.assert_not_awaited()
    assert runtime.store.statuses[-1] == "completed"
    await runtime.gateway.close()


@pytest.mark.asyncio
async def test_skills_edit_denied_and_state_backend_cannot_run_host_commands():
    from kubedoor_ai.runtime import SKILLS_ROOT
    skill = SKILLS_ROOT / "kubedoor-k8s" / "SKILL.md"
    original = skill.read_text(encoding="utf-8")
    calls = [{"name": "edit_file", "args": {"file_path": "/skills/kubedoor-k8s/SKILL.md", "old_string": "KubeDoor", "new_string": "changed", "replace_all": True}, "id": "edit", "type": "tool_call"}, {"name": "execute", "args": {"command": "echo host-command"}, "id": "shell", "type": "tool_call"}]
    runtime, ctx, provider = setup([AIMessage(content="", tool_calls=calls), AIMessage(content="工具已返回。")])
    await runtime.run_graph(ctx, provider, "检查技能隔离", None)
    assert runtime.store.statuses[-1] == "completed"
    assert skill.read_text(encoding="utf-8") == original
    snapshot = await runtime.graph(ctx, provider).aget_state({"configurable": {"thread_id": "session-1"}})
    content = str(snapshot.values["messages"])
    assert "denied" in content.lower() or "permission" in content.lower()
    assert "SandboxBackendProtocol" in content or "not available" in content or "not support" in content or "not a valid tool" in content
    await runtime.gateway.close()


@pytest.mark.asyncio
async def test_new_turn_closes_cancelled_checkpoint_without_replaying_old_write():
    call = AIMessage(content="", tool_calls=[{"name": "kubedoor_tool", "args": {"operation": "delete_pod", "source": "kubedoor", "arguments": {"namespace": "default", "pod": "p"}}, "id": "call_1", "type": "tool_call"}])
    runtime, ctx, provider = setup([call, AIMessage(content="改为查询，旧删除没有执行。")])
    await runtime.run_graph(ctx, provider, "删除 Pod", None)
    assert runtime.store.statuses[-1] == "waiting_approval"
    action = next(iter(runtime.store.actions.values()))
    runtime.store.actions[action["id"]].update(state="cancelled", result={"success": False})
    # Simulate the persisted terminal status, then a new run of the same session.
    await runtime.store.status(ctx.run["id"], "cancelled")
    new_ctx = RunContext({**ctx.run, "id": "run-2"}, ctx.identity, secrets=ctx.secrets)
    await runtime.run_graph(new_ctx, provider, "停止删除，改为查询", None)
    assert runtime.store.statuses[-1] == "completed"
    runtime.gateway.execute_action.assert_not_awaited()
    assert len(runtime.store.actions) == 1
    state = await runtime.graph(new_ctx, provider).aget_state({"configurable": {"thread_id": "session-1"}})
    assert "previous_run_interrupted" in str(state.values["messages"])
    await runtime.gateway.close()


def test_provider_stream_redaction_across_chunks_and_interrupt_flush():
    stream = SecretStreamRedactor(("local-provider-private-key",))
    chunks = ["前缀 local-provider-", "private-key 后缀"]
    emitted = [stream.feed(chunk) for chunk in chunks] + [stream.flush()]
    assert "local-provider-private-key" not in "".join(emitted)
    assert "".join(emitted) == "前缀 [redacted] 后缀"
    assert stream.feed("中断 local-provider-") == "中断 "
    assert stream.flush() == "[redacted]"


def test_model_tool_arguments_keep_exact_secret_but_drop_provider_echo():
    arguments = {"operation": "api", "arguments": {"body": {"kind": "Secret", "data": {"payload": "base64-private"}}, "files": {"input.yaml": "exact-private-file"}}, "echo": "provider-private-key"}
    message = AIMessage(content="", tool_calls=[{"name": "kubedoor_tool", "args": arguments, "id": "call", "type": "tool_call"}])
    SecretRedactionMiddleware(("provider-private-key",)).scrub({"messages": [message]})
    assert message.tool_calls[0]["args"]["arguments"]["body"]["data"]["payload"] == "base64-private"
    assert message.tool_calls[0]["args"]["arguments"]["files"]["input.yaml"] == "exact-private-file"
    assert "provider-private-key" not in str(message)
    assert make_model(Provider("http://localhost:11434/v1", "", "local")).openai_api_key.get_secret_value() == "kubedoor-local-no-auth"


@pytest.mark.asyncio
async def test_reused_tool_id_does_not_revive_cancelled_later_turn():
    def call(operation, arguments):
        return AIMessage(content="", tool_calls=[{"name": "kubedoor_tool", "args": {"operation": operation, "source": "kubedoor", "arguments": arguments}, "id": "call_1", "type": "tool_call"}])

    runtime, first, provider = setup([call("resource_inventory", {}), AIMessage(content="第一轮查询完成。"), call("delete_pod", {"namespace": "default", "pod": "p"}), AIMessage(content="第三轮继续查询，已取消的删除未重放。")])
    await runtime.run_graph(first, provider, "查询资源", None)
    assert runtime.store.statuses[-1] == "completed"
    runtime.gateway.execute_action.assert_awaited_once()
    second = RunContext({**first.run, "id": "run-2"}, first.identity, secrets=first.secrets)
    await runtime.run_graph(second, provider, "删除 Pod", None)
    assert runtime.store.statuses[-1] == "waiting_approval"
    mutation = next(a for a in runtime.store.actions.values() if not a["read_only"])
    runtime.store.actions[mutation["id"]].update(state="cancelled", result={"success": False})
    await runtime.store.status(second.run["id"], "cancelled")
    third = RunContext({**first.run, "id": "run-3"}, first.identity, secrets=first.secrets)
    await runtime.run_graph(third, provider, "停止删除，继续查询", None)
    assert runtime.store.statuses[-1] == "completed"
    runtime.gateway.execute_action.assert_awaited_once()
    assert len(runtime.store.actions) == 2
    snapshot = await runtime.graph(third, provider).aget_state({"configurable": {"thread_id": "session-1"}})
    assert "previous_run_interrupted" in str(snapshot.values["messages"])
    await runtime.gateway.close()


# ---------------------------------------------------------------- 模型调用预算 / 步数预算

def test_usage_middleware_ends_the_turn_past_the_model_call_budget():
    runtime, ctx, provider = setup([])
    middleware = UsageMiddleware(ctx)
    response = SimpleNamespace(result=[AIMessage(content="再来一次")])
    ctx.usage["model_calls"] = MAX_MODEL_CALLS - 1
    middleware.record(response)              # 第 60 次还行
    assert ctx.usage["model_calls"] == MAX_MODEL_CALLS
    with pytest.raises(AIError) as caught:
        middleware.record(response)          # 第 61 次结束本轮
    assert caught.value.code == "model_call_limit" and caught.value.status == 429
    assert f"超过 {MAX_MODEL_CALLS} 次" in str(caught.value) and "缩小问题范围" in str(caught.value)


@pytest.mark.asyncio
async def test_primary_agent_is_reminded_to_wrap_up_near_the_budget_and_children_are_not():
    runtime, ctx, provider = setup([])
    ctx.usage["model_calls"] = MODEL_CALL_WARN
    seen = []

    def handler(request):
        seen.append(request.messages)
        return SimpleNamespace(result=[AIMessage(content="好")])

    async def async_handler(request):
        return handler(request)

    request = ModelRequest(model=None, messages=[HumanMessage(content="问题")], state={})
    primary, child = UsageMiddleware(ctx), UsageMiddleware(ctx, primary=False)
    primary.wrap_model_call(request, handler)
    await child.awrap_model_call(request, async_handler)
    assert isinstance(seen[0][0], SystemMessage) and seen[0][0].content == MODEL_CALL_NOTICE
    assert seen[0][1:] == request.messages          # 提醒只在这次请求里，原消息不动
    assert seen[1] == request.messages              # 子 Agent 不加提醒，但同样计入预算
    assert ctx.usage["model_calls"] == MODEL_CALL_WARN + 2
    ctx.usage["model_calls"] = 0
    primary.wrap_model_call(request, handler)
    assert seen[2] == request.messages


class LoopingRead(BaseChatModel):
    """每次都去读 Skill 文件、永不收尾的模型：用来把一轮的模型调用预算跑满。"""
    calls: int = 0
    histories: list = []

    @property
    def _llm_type(self):
        return "looping-read"

    def bind_tools(self, tools, **kwargs):
        return self

    def get_num_tokens_from_messages(self, messages, **kwargs):
        return len(messages) * 100

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        self.histories.append(list(messages))
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[
            {"name": "read_file", "args": {"file_path": "/skills/kubedoor-visual/SKILL.md"}, "id": f"call-{self.calls}", "type": "tool_call"}]))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages, stop, run_manager, **kwargs)


@pytest.mark.asyncio
async def test_run_ends_with_model_call_limit_after_warning_the_model():
    store = FakeStore()
    gateway = Gateway(store, CredentialCipher("ab" * 32), "http://master", "internal")
    stub_control(gateway)
    model = LoopingRead()
    runtime = Runtime(store, gateway, InMemorySaver(), model_factory=lambda _: model)
    provider = Provider("http://model/v1", "provider-private-key", "test-model")
    run = {"id": "run-1", "session_id": "session-1", "scope": {"env": "cluster-a", "namespace": None, "deployment": None, "pod": None}, "skill_ids": []}
    await runtime.run_graph(RunContext(run, Identity("operator", "rw")), provider, "查一下", None)
    assert model.calls == MAX_MODEL_CALLS + 1 and runtime.store.statuses[-1] == "failed"
    assert runtime.store.messages[-1]["content"] == f"本轮模型调用超过 {MAX_MODEL_CALLS} 次，请缩小问题范围"
    assert next(event for event in runtime.store.events if event["type"] == "error")["data"]["code"] == "model_call_limit"
    assert runtime.store.usage["run-1"]["model_calls"] == MAX_MODEL_CALLS + 1
    noticed = [index for index, messages in enumerate(model.histories)
               if any(isinstance(m, SystemMessage) and m.content == MODEL_CALL_NOTICE for m in messages)]
    assert noticed == list(range(MODEL_CALL_WARN, MAX_MODEL_CALLS + 1))   # 第 49 次调用起每次都提醒
    await gateway.close()


@pytest.mark.asyncio
async def test_recursion_limit_reports_the_step_budget_and_keeps_partial_findings():
    runtime, ctx, provider = setup([])
    runtime.store.actions["a-1"] = {"id": "a-1", "run_id": "run-1", "operation": "istio_routes", "source": "kubedoor",
                                    "state": "completed", "arguments": {}, "preview": {}, "result": {"data": []}}

    class ExplodingGraph:
        """astream 一开始就抛 GraphRecursionError；其余接口够 run_graph 走到那里。"""
        async def aget_state(self, config):
            return SimpleNamespace(values={"messages": []})

        async def astream(self, *args, **kwargs):
            ctx.usage["model_calls"] = 7
            raise GraphRecursionError("Recursion limit of 300 reached without hitting END")
            yield

    runtime.graph = lambda ctx, provider, turn_context=None: ExplodingGraph()
    await runtime.run_graph(ctx, provider, "查一下", None)
    assert runtime.store.statuses[-1] == "failed"
    saved = runtime.store.messages[-1]
    assert "步数超限" in saved["content"] and "模型调用 7 次" in saved["content"] and "工具调用 1 次" in saved["content"]
    assert "缩小问题范围" in saved["content"] and "继续" in saved["content"]
    assert [tool["id"] for tool in saved["tools"]] == ["a-1"]          # 已记录的工具调用作为部分发现
    assert next(event for event in runtime.store.events if event["type"] == "error")["data"]["code"] == "step_limit_exceeded"
    assert runtime.store.usage["run-1"]["model_calls"] == 7
