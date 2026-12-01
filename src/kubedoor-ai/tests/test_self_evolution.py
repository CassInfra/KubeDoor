"""AI 自进化：复盘包导出、Linter 接入、管理员彻底删除的权限边界。"""
import io
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kubedoor_ai.domain import AIError, Identity
from kubedoor_ai.service import Service
from kubedoor_ai.storage import Store


class FakePool:
    def __init__(self):
        self.session_row = {
            "id": "s-1", "username": "viewer", "title": "登录认证失败", "channel": "web",
            "created_at": "2026-11-27T15:16:44+08:00", "updated_at": "2026-11-27T15:30:00+08:00",
            "share_code": None, "public_share_code": None, "deleted_at": None, "deleted_by": None,
        }
        self.messages = [
            {"id": "m-1", "role": "user", "content": "POST /api/web/token 401",
             "scope": {"env": "cassmall-beta-kunlun"}, "tools": None,
             "created_at": "2026-11-27T15:16:44+08:00"},
            {"id": "m-2", "role": "assistant", "content": "已定位，是 account-service 挂了。",
             "scope": {"env": "cassmall-beta-kunlun"},
             "tools": [
                 {"name": "ingresses", "arguments": {}, "result": {"data": [], "success": True}, "source": "kubedoor"},
                 {"name": "kubectl", "arguments": {"argv": ["get", "virtualservice", "-A", "-o", "yaml"]},
                  "result": {"stdout": "x" * 200000}, "source": "agent"},
             ],
             "created_at": "2026-11-27T15:19:03+08:00", "feedback": None},
        ]
        self.runs = [{"id": "r-1", "status": "completed", "scope": {"env": "cassmall-beta-kunlun"},
                      "skill_ids": ["kubedoor-k8s"], "usage": {"input_tokens": 10},
                      "prompt_hash": "abc123", "created_at": "2026-11-27T15:16:44+08:00"}]

    async def fetch(self, sql, *args):
        if "FROM kubedoor_ai_messages" in sql:
            return self.messages
        if "FROM kubedoor_ai_runs" in sql:
            return self.runs
        if "FROM kubedoor_ai_session_tags" in sql:
            return []
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        if "FROM kubedoor_ai_sessions" in sql:
            return self.session_row
        if "FROM kubedoor_ai_prompt_snapshots" in sql:
            return None
        if "FROM kubedoor_ai_runs" in sql:
            return self.runs[-1]
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        return None


def service(user_names=None):
    gateway = SimpleNamespace(master=AsyncMock(return_value={"success": True, "data": user_names or {}}))
    return Service(Store(FakePool()), gateway, None)


@pytest.mark.asyncio
async def test_export_session_renders_markdown_with_tools_prompt_and_linter():
    exported = await service().export_session(
        Identity("viewer", "read"), "s-1",
        {"range": "all", "include": "tools,prompt,skills,catalog"})
    assert exported["filename"].startswith("kubedoor-ai-") and exported["filename"].endswith(".md")
    text = exported["content"]
    for heading in ("## 0.", "## 1.", "## 2.", "## 3.", "## 4.", "## 5.", "## 6.", "## 7.", "## 8."):
        assert heading in text, heading
    assert "T01" in text and "T02" in text
    assert "登录认证失败" in text
    assert "full_scan" in text or "huge_output" in text


@pytest.mark.asyncio
async def test_export_sessions_builds_a_zip():
    exported = await service().export_sessions(
        Identity("admin", "admin"), {"session_ids": ["s-1"]})
    assert exported["filename"].endswith(".zip")
    assert exported["content"][:2] == b"PK"


@pytest.mark.asyncio
async def test_export_sessions_rejects_more_than_50():
    with pytest.raises(AIError) as error:
        await service().export_sessions(
            Identity("admin", "admin"),
            {"session_ids": [f"s-{index}" for index in range(51)]},
        )
    assert "50" in str(error.value)


@pytest.mark.asyncio
async def test_export_includes_display_name():
    exported = await service({"viewer": "张三"}).export_session(
        Identity("viewer", "read"), "s-1", {"range": "all"})
    assert "张三（viewer）" in exported["content"]
    bulk = await service({"viewer": "张三"}).export_sessions(
        Identity("admin", "admin"), {"session_ids": ["s-1"]})
    with zipfile.ZipFile(io.BytesIO(bulk["content"])) as archive:
        assert "张三（viewer）" in archive.read("index.md").decode("utf-8")


@pytest.mark.asyncio
async def test_purge_requires_system_admin():
    with pytest.raises(AIError) as denied:
        await service().purge_session(Identity("viewer", "read"), "s-1")
    assert denied.value.status == 403
