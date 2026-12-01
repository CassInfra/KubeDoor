"""会话列表要带标签，供导出对话框按标签展示。"""
import pytest

from kubedoor_ai.domain import Identity
from kubedoor_ai.service import Service


class ListStore:
    async def fetch(self, sql, *args):
        if "FROM kubedoor_ai_sessions s" in sql:
            return [
                {"id": "s-1", "title": "登录失败", "username": "alice"},
                {"id": "s-2", "title": "发布回滚", "username": "bob"},
            ]
        if "FROM kubedoor_ai_session_tags" in sql:
            return [
                {"session_id": "s-1", "tag": "dns", "source": "user", "confidence": None},
                {"session_id": "s-1", "tag": "network", "source": "rule", "confidence": 0.6},
            ]
        raise AssertionError(sql)


@pytest.mark.asyncio
async def test_list_sessions_attaches_tags_for_export_dialog():
    service = Service.__new__(Service)
    service.store = ListStore()

    rows = await service.list_sessions(Identity("admin", "admin"), all=True)

    assert [row["id"] for row in rows] == ["s-1", "s-2"]
    assert [tag["tag"] for tag in rows[0]["tags"]] == ["dns", "network"]
    assert rows[1]["tags"] == []
