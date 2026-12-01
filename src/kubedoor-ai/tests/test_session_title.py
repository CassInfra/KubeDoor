from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

from fakes import ScriptedModel
from kubedoor_ai.domain import AIError, Identity
from kubedoor_ai.service import Service


class TitleStore:
    def __init__(self, title="新会话"):
        self.title = title
        self.updated = []

    async def session(self, session_id, identity):
        assert session_id == "session-1"
        return {"id": session_id, "title": self.title, "username": identity.username}

    async def one(self, sql, *args):
        assert sql.startswith("UPDATE kubedoor_ai_sessions")
        _, title, username = args
        if self.title != "新会话" or username != "alice":
            return None
        self.title = title
        self.updated.append(title)
        return {"id": "session-1", "title": title, "updated_at": "now"}


@pytest.mark.asyncio
async def test_title_generation_is_tool_free_and_updates_only_default_title():
    model = ScriptedModel(responses=[AIMessage(content="  检查日志。\n")])
    store = TitleStore()
    service = Service.__new__(Service)
    service.store = store
    service.runtime = SimpleNamespace(model_factory=lambda _: model)

    result = await service.generate_session_title(
        Identity("alice", "rw"),
        "session-1",
        "请检查 checkout 服务的异常日志",
        {"base_url": "https://model.example/v1", "api_key": "test", "model": "mock"},
    )

    assert result["generated"] is True
    assert result["title"] == "检查日志"
    assert store.updated == ["检查日志"]
    assert len(model.responses) == 1


@pytest.mark.asyncio
async def test_title_generation_failure_is_best_effort_and_manual_title_is_preserved():
    model = ScriptedModel(responses=[AIMessage(content="新标题")])
    store = TitleStore(title="用户自定义")
    service = Service.__new__(Service)
    service.store = store
    service.runtime = SimpleNamespace(model_factory=lambda _: model)

    result = await service.generate_session_title(
        Identity("alice", "rw"),
        "session-1",
        "第一条消息",
        {"base_url": "https://model.example/v1", "api_key": "test", "model": "mock"},
    )

    assert result == {"id": "session-1", "title": "用户自定义", "generated": False}
    assert store.updated == []


class RegenerateTitleStore:
    def __init__(self, title="旧标题", first="请检查 checkout 服务的异常日志"):
        self.title = title
        self.first_message = first
        self.updated = []

    async def session(self, session_id, identity, **kwargs):
        assert session_id == "session-1"
        return {"id": session_id, "title": self.title, "username": identity.username}

    async def one(self, sql, *args):
        if sql.startswith("SELECT content FROM kubedoor_ai_messages"):
            return {"content": self.first_message} if self.first_message else None
        assert sql.startswith("UPDATE kubedoor_ai_sessions")
        if len(args) == 2:
            _, title = args
        else:
            _, title, username = args
            assert username == "alice"
        self.title = title
        self.updated.append(title)
        return {"id": "session-1", "title": title, "updated_at": "now"}


@pytest.mark.asyncio
async def test_regenerate_title_uses_first_user_message_and_overwrites_current_title():
    model = ScriptedModel(responses=[AIMessage(content="  检查日志。\n")])
    store = RegenerateTitleStore()
    service = Service.__new__(Service)
    service.store = store
    service.runtime = SimpleNamespace(model_factory=lambda _: model)

    result = await service.regenerate_session_title(
        Identity("alice", "rw"),
        "session-1",
        {"base_url": "https://model.example/v1", "api_key": "test", "model": "mock"},
    )

    assert result["generated"] is True
    assert result["title"] == "检查日志"
    assert store.updated == ["检查日志"]
    assert len(model.responses) == 1


@pytest.mark.asyncio
async def test_admin_can_regenerate_another_users_title_in_all_view():
    model = ScriptedModel(responses=[AIMessage(content="  检查日志。\n")])
    store = RegenerateTitleStore()
    service = Service.__new__(Service)
    service.store = store
    service.runtime = SimpleNamespace(model_factory=lambda _: model)

    result = await service.regenerate_session_title(
        Identity("admin", "admin"),
        "session-1",
        {"base_url": "https://model.example/v1", "api_key": "test", "model": "mock"},
        all=True,
    )

    assert result["generated"] is True
    assert result["title"] == "检查日志"
    assert store.title == "检查日志"


@pytest.mark.asyncio
async def test_regenerate_title_requires_a_user_message():
    store = RegenerateTitleStore(first=None)
    service = Service.__new__(Service)
    service.store = store
    service.runtime = SimpleNamespace(model_factory=lambda _: None)

    with pytest.raises(AIError) as error:
        await service.regenerate_session_title(
            Identity("alice", "rw"),
            "session-1",
            {"base_url": "https://model.example/v1", "api_key": "test", "model": "mock"},
        )

    assert error.value.code == "invalid_title_request"
    assert store.updated == []


@pytest.mark.asyncio
async def test_ops_tip_returns_a_friendly_short_tip():
    model = ScriptedModel(responses=[AIMessage(content="记得看看 Pod 日志哦")])
    service = Service.__new__(Service)
    service.store = None
    service.runtime = SimpleNamespace(model_factory=lambda _: model)

    result = await service.ops_tip(
        {"base_url": "https://model.example/v1", "api_key": "test", "model": "mock"}
    )

    assert result["tip"] == "记得看看 Pod 日志哦"
    assert len(result["tip"]) <= 30


@pytest.mark.asyncio
async def test_ops_tip_falls_back_when_model_is_unavailable():
    service = Service.__new__(Service)
    service.store = None
    service.runtime = SimpleNamespace(model_factory=lambda _: None)

    result = await service.ops_tip({})

    assert result["tip"]
    assert len(result["tip"]) <= 30
