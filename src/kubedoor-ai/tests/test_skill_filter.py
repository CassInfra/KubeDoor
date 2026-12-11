"""Skill 选择语义：本轮只把生效的 Skill（内置 visual + 用户选的）放进 system prompt，其余不列、不 pin。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Overwrite

from fakes import FakeStore, RecordingDeepSeek, stub_control
from kubedoor_ai import runtime as runtime_module
from kubedoor_ai.domain import AIError, CredentialCipher, Identity, Provider
from kubedoor_ai.gateway import Gateway, RunContext
from kubedoor_ai.runtime import SKILLS, Runtime, SkillFilterMiddleware, effective_skill_ids
from kubedoor_ai.service import Service, with_effective_skills

PROVIDER = Provider("https://api.deepseek.com", "test-only-key", "deepseek-flash")
SCOPE = {"env": "cluster-a", "namespace": None, "deployment": None, "pod": None}
ALL_SKILLS = [item["id"] for item in SKILLS] + ["kubedoor-visual"]
METADATA = [{"name": name, "description": f"{name} 的说明", "path": f"/skills/{name}/SKILL.md"} for name in ALL_SKILLS]


def context(skill_ids, **extra):
    return RunContext({"id": "run-1", "session_id": "session-1", "scope": dict(SCOPE), "origin": "chat", "skill_ids": list(skill_ids), **extra},
                      Identity("operator", "rw"), secrets=(PROVIDER.api_key,))


# ---------------------------------------------------------------- effective 列表

def test_effective_skill_ids_starts_with_builtin_visual_and_dedups():
    assert effective_skill_ids([]) == ["kubedoor-visual"]
    assert effective_skill_ids(None) == ["kubedoor-visual"]
    assert effective_skill_ids(["kubedoor-logs", "kubedoor-k8s"]) == ["kubedoor-visual", "kubedoor-logs", "kubedoor-k8s"]
    assert effective_skill_ids(["kubedoor-visual", "kubedoor-visual"]) == ["kubedoor-visual"]


def test_with_effective_skills_backfills_runs_loaded_from_the_store():
    resumed = {"skill_ids": ["kubedoor-k8s"]}
    assert with_effective_skills(resumed)["_effective_skill_ids"] == ["kubedoor-visual", "kubedoor-k8s"]
    assert with_effective_skills({"skill_ids": None})["_effective_skill_ids"] == ["kubedoor-visual"]
    fresh = {"skill_ids": ["kubedoor-k8s"], "_effective_skill_ids": ["kubedoor-visual", "kubedoor-logs"]}
    assert with_effective_skills(fresh)["_effective_skill_ids"] == ["kubedoor-visual", "kubedoor-logs"]


# ---------------------------------------------------------------- SkillFilterMiddleware

def test_before_model_keeps_only_effective_skills_and_drops_unknown_pins():
    middleware = SkillFilterMiddleware(context(["kubedoor-k8s"], _effective_skill_ids=["kubedoor-visual", "kubedoor-k8s"]))
    update = middleware.before_model({"skills_metadata": METADATA, "pinned_skills": ["kubedoor-k8s", "kubedoor-logs", "not-loaded"]}, None)
    assert [item["name"] for item in update["skills_metadata"]] == ["kubedoor-k8s", "kubedoor-visual"]
    # pinned_skills 的 reducer 是追加，替换整份列表要经过 Overwrite
    assert isinstance(update["pinned_skills"], Overwrite) and update["pinned_skills"].value == ["kubedoor-k8s"]


def test_before_model_falls_back_to_skill_ids_when_the_run_has_no_effective_list():
    update = SkillFilterMiddleware(context(["kubedoor-logs"])).before_model({"skills_metadata": METADATA, "pinned_skills": []}, None)
    assert [item["name"] for item in update["skills_metadata"]] == ["kubedoor-logs", "kubedoor-visual"]
    assert "pinned_skills" not in update   # pinned 没变就不写


def test_before_model_returns_none_when_nothing_changes_or_metadata_is_not_a_list():
    middleware = SkillFilterMiddleware(context(["kubedoor-k8s"], _effective_skill_ids=["kubedoor-visual", "kubedoor-k8s"]))
    kept = [item for item in METADATA if item["name"] in ("kubedoor-visual", "kubedoor-k8s")]
    assert middleware.before_model({"skills_metadata": kept, "pinned_skills": ["kubedoor-k8s"]}, None) is None
    assert middleware.before_model({"skills_metadata": kept}, None) is None
    # 重载请求（None）、还没加载（缺 key）都不是 list：不动，交给 SkillsMiddleware
    assert middleware.before_model({"skills_metadata": None, "pinned_skills": ["kubedoor-logs"]}, None) is None
    assert middleware.before_model({}, None) is None
    assert asyncio.run(middleware.abefore_model({"skills_metadata": None}, None)) is None


def test_before_agent_requests_a_reload_when_a_newly_enabled_skill_is_missing():
    middleware = SkillFilterMiddleware(context(["kubedoor-k8s", "kubedoor-logs"], _effective_skill_ids=["kubedoor-visual", "kubedoor-k8s", "kubedoor-logs"]))
    stale = [item for item in METADATA if item["name"] in ("kubedoor-visual", "kubedoor-k8s")]   # 上一轮筛过后留在检查点里的
    assert middleware.before_agent({"skills_metadata": stale}, None) == {"skills_metadata": None}
    assert asyncio.run(middleware.abefore_agent({"skills_metadata": stale}, None)) == {"skills_metadata": None}
    assert middleware.before_agent({"skills_metadata": METADATA}, None) is None
    assert middleware.before_agent({"skills_metadata": None}, None) is None


# ---------------------------------------------------------------- 真实 agent：system prompt 里只有生效的 Skill

def text(content):
    return content if isinstance(content, str) else "".join(block.get("text", "") for block in content if isinstance(block, dict))


def harness(script):
    store = FakeStore()
    gateway = Gateway(store, CredentialCipher("ab" * 32), "http://master", "internal")
    gateway.execute_action = AsyncMock(return_value={"success": True, "data": {}})
    stub_control(gateway)
    model = RecordingDeepSeek(model=PROVIDER.model, api_key=PROVIDER.api_key, base_url=PROVIDER.base_url,
                              streaming=True, max_retries=0, script=list(script))
    return SimpleNamespace(store=store, gateway=gateway, model=model,
                           runtime=Runtime(store, gateway, InMemorySaver(), model_factory=lambda _: model))


@pytest.mark.asyncio
async def test_real_agent_lists_only_effective_skills_and_reloads_when_the_selection_grows(monkeypatch):
    h = harness([AIMessage(content="好的"), AIMessage(content="再看日志。")])
    captured = {}
    real = runtime_module.create_deep_agent

    def spy(**kwargs):
        captured.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(runtime_module, "create_deep_agent", spy)
    try:
        first = context(["kubedoor-k8s"], id="run-1", _effective_skill_ids=["kubedoor-visual", "kubedoor-k8s"])
        graph = h.runtime.graph(first, PROVIDER)
        # 主 Agent 和子 Agent 的中间件列表里都有过滤器；图里的顺序：Skills 加载 → 过滤 →（运行中补充）→ pin → 模型
        assert sum(isinstance(m, SkillFilterMiddleware) for m in captured["middleware"]) == 1
        assert sum(isinstance(m, SkillFilterMiddleware) for m in captured["subagents"][0]["middleware"]) == 1
        edges = set(graph.builder.edges)
        assert ("SkillFilterMiddleware.before_agent", "SkillsMiddleware.before_agent") in edges
        assert ("SkillsMiddleware.before_agent", "SkillFilterMiddleware.before_model") in edges
        # 补充只挂主 Agent，夹在过滤和 pin 之间，不改变「先过滤再渲染」的顺序
        assert ("SkillFilterMiddleware.before_model", "SteeringMiddleware.before_model") in edges
        assert ("SteeringMiddleware.before_model", "SkillsMiddleware.before_model") in edges
        assert ("SkillsMiddleware.before_model", "model") in edges
        assert not any(type(m).__name__ == "SteeringMiddleware" for m in captured["subagents"][0]["middleware"])

        await h.runtime.run_graph(first, PROVIDER, "你好", None)
        system = text(h.model.payloads[0]["messages"][0]["content"])
        assert "- **kubedoor-visual**" in system and "- **kubedoor-k8s**" in system
        for other in [name for name in ALL_SKILLS if name not in ("kubedoor-visual", "kubedoor-k8s")]:
            assert f"- **{other}**" not in system and f"/skills/{other}/SKILL.md" not in system
        user = [m["content"] for m in h.model.payloads[0]["messages"] if m["role"] == "user"][-1]
        assert "Skills：/skills/kubedoor-visual/SKILL.md, /skills/kubedoor-k8s/SKILL.md" in user

        # 同一会话第二轮多勾了 kubedoor-logs：检查点里是上一轮筛过的列表，before_agent 让 SkillsMiddleware 重新加载
        second = context(["kubedoor-k8s", "kubedoor-logs"], id="run-2", _effective_skill_ids=["kubedoor-visual", "kubedoor-k8s", "kubedoor-logs"])
        await h.runtime.run_graph(second, PROVIDER, "继续", None)
        assert h.store.statuses[-1] == "completed"
        system = text(h.model.payloads[-1]["messages"][0]["content"])
        assert "- **kubedoor-logs**" in system and "- **kubedoor-trace**" not in system
        user = [m["content"] for m in h.model.payloads[-1]["messages"] if m["role"] == "user"][-1]
        assert "/skills/kubedoor-logs/SKILL.md" in user and "/skills/kubedoor-trace/SKILL.md" not in user
        state = await graph.aget_state({"configurable": {"thread_id": "session-1"}})
        assert sorted(item["name"] for item in state.values["skills_metadata"]) == ["kubedoor-k8s", "kubedoor-logs", "kubedoor-visual"]
    finally:
        await h.gateway.close()


# ---------------------------------------------------------------- Service.new_run 的 skill_ids 语义

@pytest.mark.asyncio
async def test_new_run_skill_ids_default_to_all_available_empty_keeps_only_visual_and_unknown_is_rejected():
    inserted = []

    async def insert(sql, *args):
        if not sql.startswith("INSERT INTO kubedoor_ai_runs"):
            return None
        inserted.append({"id": args[0], "skill_ids": args[6], "scope": args[4], "status": "running"})
        return dict(inserted[-1])

    store = SimpleNamespace(session=AsyncMock(return_value={"id": "session-1"}), one=AsyncMock(side_effect=insert), execute=AsyncMock())
    gateway = SimpleNamespace(mcp=SimpleNamespace(catalogue=AsyncMock(return_value=[])))
    service = Service(store, gateway, None)
    service.ensure_env = AsyncMock(return_value={"env": "cluster-a", "online": True, "ai_tools": True})
    service.tencentcloud = SimpleNamespace(enabled=lambda: False)
    identity, scope = Identity("operator", "read"), {"env": "cluster-a"}
    available = [item["id"] for item in SKILLS if item["id"] != "tencentcloud-database"]

    # 省略 / None：默认全选；腾讯云凭证没开启，不在 available 里
    for kwargs in ({}, {"skill_ids": None}):
        run, created = await service.new_run(identity, "session-1", scope, **kwargs)
        assert created and run["skill_ids"] == available
        assert run["_effective_skill_ids"] == ["kubedoor-visual", *available]
    # []：一个都不选，只剩内置 visual
    run, _ = await service.new_run(identity, "session-1", scope, skill_ids=[])
    assert run["skill_ids"] == [] and run["_effective_skill_ids"] == ["kubedoor-visual"]
    # 非空：按原顺序保留，前面补上 visual
    run, _ = await service.new_run(identity, "session-1", scope, skill_ids=["kubedoor-logs", "kubedoor-k8s"])
    assert run["skill_ids"] == ["kubedoor-logs", "kubedoor-k8s"]
    assert run["_effective_skill_ids"] == ["kubedoor-visual", "kubedoor-logs", "kubedoor-k8s"]
    # 未知、未启用（腾讯云）、内置的（不可勾选）、非列表：都拒绝
    for bad in (["nope"], ["tencentcloud-database"], ["kubedoor-visual"], "kubedoor-k8s"):
        with pytest.raises(AIError):
            await service.new_run(identity, "session-1", scope, skill_ids=bad)
    assert len(inserted) == 4


@pytest.mark.asyncio
async def test_approval_resume_backfills_effective_skills_for_a_run_loaded_from_the_store():
    store = FakeStore()

    async def run_row(rid, identity):
        return {"id": "run-1", "session_id": "session-1", "username": "operator", "status": "waiting_approval", "cancel_requested": False,
                "origin": "wecom", "scope": {"env": "cluster-a", "namespace": "demo"}, "skill_ids": ["kubedoor-k8s"]}

    store.run = run_row
    store.actions["a-1"] = {"id": "a-1", "run_id": "run-1", "call_id": "run-1:c", "operation": "delete_pod", "source": "kubedoor",
                            "arguments": {"namespace": "demo", "pod": "p"}, "preview": {}, "read_only": False, "connection_revision": None,
                            "state": "pending", "interrupt_id": "interrupt-1", "result": None, "expires_at": "2099-01-01T00:00:00+00:00",
                            "ops": ["pod.delete"], "approval_fixed": False}
    gateway = Gateway(store, CredentialCipher("ab" * 32), "http://master", "internal")
    runtime = SimpleNamespace(tasks={}, contexts={}, start=Mock())
    service = Service(store, gateway, runtime)
    service.ensure_env = AsyncMock(return_value={"env": "cluster-a", "online": True, "ai_tools": True})
    body = {"action_id": "a-1", "decision": "reject", "provider": {"base_url": "http://model/v1", "api_key": "k", "model": "m"}}
    try:
        assert (await service.decision(Identity("operator", "rw"), "run-1", body))["status"] == "running"
        resumed = runtime.start.call_args.args[0]
        assert resumed["_effective_skill_ids"] == ["kubedoor-visual", "kubedoor-k8s"]
    finally:
        await gateway.close()
