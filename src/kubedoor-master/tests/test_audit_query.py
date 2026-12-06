"""auth/audit.py:不带条件时总数不再 count(*) 全表(大表用估算 + 多取一行判断下一页),「操作类型」缓存 5 分钟。

页面(views/system/audit/index.vue)的分页组件用 total 显示「共 N 条」、算页数,所以 total 一直给:
最后一页、翻过头时给精确值,其余时候大表给估算值(至少比已经看到的多一条,保证「下一页」能点)。
"""
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from auth import audit  # noqa: E402
from func_manager.async_cache import AsyncTTLCache  # noqa: E402


class FakeAuditDB:
    """rows 行审计记录;estimate 是规划器的估算"""

    def __init__(self, rows, estimate=None, matching=None):
        self.rows = rows
        self.estimate = rows if estimate is None else estimate
        self.matching = matching  # 带条件时 count(*) 的结果
        self.calls = []
        self.explain_error = None

    async def pg_fetch(self, sql, *params):
        self.calls.append(('fetch', sql, params))
        if 'DISTINCT action' in sql:
            return [{'action': 'login'}, {'action': 'user.update'}]
        limit, offset = params[-2], params[-1]
        return [{'id': i} for i in range(offset, min(offset + limit, self.rows))]

    async def pg_fetchval(self, sql, *params):
        self.calls.append(('fetchval', sql, params))
        if sql.startswith('EXPLAIN'):
            if self.explain_error:
                raise self.explain_error
            return json.dumps([{'Plan': {'Node Type': 'Seq Scan', 'Plan Rows': self.estimate}}])
        assert sql.startswith('SELECT count(*) FROM audit_logs')
        return self.matching if params else self.rows

    def counted(self):
        return [call for call in self.calls if 'count(*)' in call[1]]

    def explained(self):
        return [call for call in self.calls if call[1].startswith('EXPLAIN')]


@pytest.fixture
def fake(monkeypatch):
    def install(*args, **kwargs):
        db = FakeAuditDB(*args, **kwargs)
        monkeypatch.setattr(audit.db, 'pg_fetch', db.pg_fetch)
        monkeypatch.setattr(audit.db, 'pg_fetchval', db.pg_fetchval)
        return db
    return install


@pytest.mark.asyncio
async def test_big_table_without_filters_uses_estimate(fake):
    db = fake(1_000_000, estimate=980_000)
    rows, total = await audit.query(page=1, page_size=20)
    assert len(rows) == 20 and total == 980_000
    assert db.counted() == []
    fetch = db.calls[0]
    assert fetch[2][-2:] == (21, 0)  # 多取一行看有没有下一页


@pytest.mark.asyncio
async def test_estimate_never_below_what_was_seen(fake):
    db = fake(1_000_000, estimate=300_000)
    rows, total = await audit.query(page=20_000, page_size=20)  # 估算偏小,已经翻到 40 万行
    assert len(rows) == 20 and total == 400_001  # 前面 399980 + 本页 20 + 至少再一条:「下一页」能点
    assert db.counted() == []


@pytest.mark.asyncio
async def test_last_page_total_is_exact_without_counting(fake):
    db = fake(1_000_005, estimate=980_000)
    rows, total = await audit.query(page=50_001, page_size=20)
    assert len(rows) == 5 and total == 1_000_005
    assert db.counted() == [] and db.explained() == []


@pytest.mark.asyncio
async def test_past_the_end_counts_exactly(fake):
    """估算偏大 / 刚清理过:翻到空页时精确计数一次,分页组件退回真正的最后一页"""
    db = fake(500_000, estimate=600_000)
    rows, total = await audit.query(page=29_000, page_size=20)
    assert rows == [] and total == 500_000 and len(db.counted()) == 1


@pytest.mark.asyncio
async def test_small_table_counts_exactly(fake):
    db = fake(150_000)
    rows, total = await audit.query(page=1, page_size=20)
    assert total == 150_000 and len(db.counted()) == 1
    db = fake(7)
    rows, total = await audit.query(page=1, page_size=20)
    assert len(rows) == 7 and total == 7 and db.counted() == [] and db.explained() == []


@pytest.mark.asyncio
async def test_explain_failure_falls_back_to_count(fake):
    db = fake(1_000_000)
    db.explain_error = RuntimeError('permission denied')
    _, total = await audit.query(page=1, page_size=20)
    assert total == 1_000_000 and len(db.counted()) == 1


@pytest.mark.asyncio
async def test_filters_keep_exact_count(fake):
    db = fake(1_000_000, matching=4321)
    rows, total = await audit.query(username='alice', action='login', page=2, page_size=50)
    assert total == 4321 and db.explained() == []
    (_, sql, params), = db.counted()
    assert 'WHERE lower(username) = lower($1) AND action = $2' in sql and params == ('alice', 'login')
    fetch = db.calls[0]
    assert fetch[2] == ('alice', 'login', 51, 50) and len(rows) == 50


@pytest.mark.asyncio
async def test_filtered_single_page_needs_no_count(fake):
    """按用户 / 操作搜索,结果只有一页(最常见):本页行数就是总数,不用再数一遍"""
    db = fake(13, matching=13)
    rows, total = await audit.query(username='alice', page=1, page_size=20)
    assert len(rows) == 13 and total == 13 and db.counted() == []


@pytest.mark.asyncio
async def test_actions_are_cached(fake, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(audit, '_actions_cache', AsyncTTLCache(ttl=audit.ACTIONS_TTL, clock=lambda: clock[0]))
    db = fake(10)
    assert await audit.actions() == ['login', 'user.update']
    await audit.actions()
    assert len(db.calls) == 1
    clock[0] += audit.ACTIONS_TTL + 1
    await audit.actions()
    assert len(db.calls) == 2
