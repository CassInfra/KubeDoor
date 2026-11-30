"""复盘包导出：Markdown / JSON 两种格式、审计记录和 include 开关。"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kubedoor_ai.domain import AIError, Identity
from kubedoor_ai.service import Service
from kubedoor_ai.storage import Store

USER = Identity("viewer", "read")


class ExportPool:
    """一个属于 viewer 的会话：助手消息带一段思考和一个工具调用。"""

    def __init__(self):
        self.session_row = {
            "id": "s-1", "username": "viewer", "title": "安全组排查", "channel": "web",
            "created_at": "2026-11-30T09:00:00+08:00", "updated_at": "2026-11-30T09:10:00+08:00",
            "deleted_at": None,
        }
        self.messages = [
            {"id": "m-1", "role": "user", "content": "10.114 为什么不通", "scope": {"env": "prod"},
             "tools": None, "memories": [], "reasoning": [],
             "created_at": "2026-11-30T09:00:00+08:00"},
            {"id": "m-2", "role": "assistant", "content": "安全组里只有一条 /32。",
             "scope": {"env": "prod"},
             "tools": [{"id": "a-1", "name": "security_groups", "arguments": {}, "result": {"data": []},
                        "source": "direct", "state": "completed"}],
             "memories": [],
             "reasoning": [{"text": "先查安全组。", "call_ids": ["call_1"]}],
             "created_at": "2026-11-30T09:01:00+08:00"},
        ]
        self.runs = [{"id": "r-1", "status": "completed", "scope": {"env": "prod"},
                      "skill_ids": [], "usage": {}, "prompt_hash": None,
                      "created_at": "2026-11-30T09:00:00+08:00"}]

    async def fetch(self, sql, *args):
        if "FROM kubedoor_ai_messages" in sql:
            assert "reasoning" in sql
            return self.messages
        if "FROM kubedoor_ai_runs" in sql:
            return self.runs
        if "FROM kubedoor_ai_session_tags" in sql:
            return []
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        if "FROM kubedoor_ai_sessions" in sql:
            return self.session_row
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        return None


def service():
    gateway = SimpleNamespace(master=AsyncMock(return_value={"success": True, "data": {}}))
    return Service(Store(ExportPool()), gateway, None)


@pytest.mark.asyncio
async def test_export_session_defaults_to_markdown_with_reasoning():
    exported = await service().export_session(USER, "s-1")
    assert exported["media_type"].startswith("text/markdown")
    assert exported["filename"].endswith(".md")
    # 落库的工具行只有动作 UUID，按输出顺序对上 call_ids=["call_1"] 的那段思考
    assert "> **模型思考**：先查安全组。" in exported["content"]


@pytest.mark.asyncio
async def test_export_session_json_builds_the_documented_schema():
    exported = await service().export_session(USER, "s-1", {"format": "json"})
    assert exported["media_type"] == "application/json; charset=utf-8"
    assert exported["filename"].startswith("kubedoor-ai-") and exported["filename"].endswith(".json")
    payload = json.loads(exported["content"])
    assert payload["kind"] == "kubedoor-ai-session-export"
    assert list(payload) == ["schema_version", "kind", "exported_at", "options", "session",
                             "runs", "messages", "prompt", "lints"]
    assert payload["messages"][1]["reasoning"] == [{"text": "先查安全组。", "call_ids": ["call_1"]}]
    assert payload["options"]["include"]["reasoning"] is True


@pytest.mark.asyncio
async def test_export_session_records_the_format_in_the_audit_log():
    svc = service()
    await svc.export_session(USER, "s-1", {"format": "json"})
    audit = svc.gateway.master.await_args_list[-1]
    assert audit.args[1:3] == ("POST", "/api/ai/internal/audit")
    assert audit.kwargs["body"] == {
        "action": "ai.export", "target": "安全组排查",
        "detail": {"session_id": "s-1", "format": "json"},
    }


@pytest.mark.asyncio
async def test_export_session_rejects_unknown_formats():
    with pytest.raises(AIError) as error:
        await service().export_session(USER, "s-1", {"format": "xml"})
    assert (error.value.status, error.value.code) == (400, "invalid_request")


@pytest.mark.asyncio
async def test_export_session_include_can_drop_reasoning():
    exported = await service().export_session(
        USER, "s-1", {"include": "tools,prompt,skills,catalog"})
    assert "模型思考" not in exported["content"]
    assert "（本次会话没有记录思考）" not in exported["content"]
