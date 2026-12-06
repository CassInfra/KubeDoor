"""func_manager/top_queries.py:概览统计的 SQL 写成范围条件(能走索引)、直接 await 连接池、按参数缓存 30 秒并合并并发请求。

改写前后结果一致的验证在真实 PG18 上做(8 个时区 × 各种集群 / 可见范围,1200 组全部一致),这里不连库。
"""
import asyncio
import json
import pathlib
import sys
from datetime import date
from decimal import Decimal
from types import MappingProxyType

import pytest
from aiohttp.test_utils import make_mocked_request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from auth.principal import Principal  # noqa: E402
from func_manager import top_queries  # noqa: E402
from func_manager.async_cache import AsyncTTLCache  # noqa: E402

ADMIN = Principal(username='admin', role='admin')
READER = Principal(username='r', role='read', clusters=MappingProxyType({'test': 'none'}))
BUILDERS = [top_queries._build_exception_events_sql, top_queries._build_pod_alerts_sql,
            top_queries._build_alert_daily_sql]


def where_clause(sql):
    """WHERE 到 GROUP BY / ORDER BY 之间(分组、展示仍按 ::date)"""
    return sql.split('WHERE', 1)[1].split('GROUP BY')[0].split('ORDER BY')[0]


@pytest.mark.parametrize('builder', BUILDERS)
def test_time_filters_are_ranges_not_date_casts(builder):
    """列::date = CURRENT_DATE 用不上时间索引;改成 [当天 00:00, 次日 00:00),仍按 PG 会话时区算「今天」"""
    sql, params, _ = builder(None, ADMIN)
    where = where_clause(sql)
    assert '::date' not in where and params == []
    assert '< (CURRENT_DATE + 1)::timestamptz' in where


def test_events_sql():
    sql, params, columns = top_queries._build_exception_events_sql('prod', READER)
    assert 'lasttimestamp >= CURRENT_DATE::timestamptz' in sql
    assert 'lasttimestamp < (CURRENT_DATE + 1)::timestamptz' in sql
    # (eventuid, k8s) 唯一,不再按 eventuid 开窗去重
    assert 'row_number' not in sql and 'PARTITION BY' not in sql
    assert 'AND k8s = $1' in sql and 'AND NOT (k8s = ANY($2::text[]))' in sql
    assert params == ['prod', ['test']]
    assert 'NULLIF(sum(count) OVER (), 0)' in sql
    assert columns[0] == 'env' and columns[-1] == 'ratio_percent'


def test_pod_alerts_sql_checks_both_start_and_end_time():
    """持续多天的告警一直在开始那天的行上更新 end_time:今天开始的、今天还在更新的都要算"""
    sql, params, _ = top_queries._build_pod_alerts_sql('prod', None)
    assert '(end_time >= CURRENT_DATE::timestamptz AND end_time < (CURRENT_DATE + 1)::timestamptz)' in sql
    assert 'OR (start_time >= CURRENT_DATE::timestamptz AND start_time < (CURRENT_DATE + 1)::timestamptz)' in sql
    assert 'AND env = $1' in sql and params == ['prod']


def test_alert_daily_sql_filters_ten_days_and_groups_by_local_date():
    sql, params, _ = top_queries._build_alert_daily_sql('', READER)
    assert 'start_time >= (CURRENT_DATE - 9)::timestamptz' in sql
    assert 'start_time < (CURRENT_DATE + 1)::timestamptz' in sql
    assert 'GROUP BY\n        start_time::date' in sql
    assert params == [['test']] and 'AND NOT (env = ANY($1::text[]))' in sql


class FakeDB:
    def __init__(self, rows=None, error=None, delay=0.0):
        self.calls = []
        self.rows = rows if rows is not None else []
        self.error, self.delay = error, delay

    async def pg_fetch(self, sql, *params):
        self.calls.append((sql, params))
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.rows


@pytest.fixture
def fake_db(monkeypatch):
    db = FakeDB()
    monkeypatch.setattr(top_queries.db, 'pg_fetch', db.pg_fetch)
    clock = [1000.0]
    monkeypatch.setattr(top_queries, '_cache', AsyncTTLCache(ttl=top_queries.CACHE_TTL, clock=lambda: clock[0]))
    db.clock = clock
    return db


def request(path, principal=ADMIN):
    req = make_mocked_request('GET', path)
    req['principal'] = principal
    return req


async def call(handler, path, principal=ADMIN):
    response = await handler(request(path, principal))
    return response.status, json.loads(response.body)


@pytest.mark.asyncio
async def test_handler_awaits_pool_directly_and_serializes(fake_db):
    """直接 await 连接池(以前绕默认线程池 + 同步桥,每次占一个线程)"""
    assert not hasattr(top_queries, 'get_pg_event_client')
    fake_db.rows = [(date(2026, 12, 7), '今天', Decimal('12'))]
    status, body = await call(top_queries.alert_daily_stats_handler, '/api/stats/alert_daily?env=prod')
    assert status == 200
    assert body == {'success': True, 'data': [{'day': '2026-12-07', 'day_label': '今天', 'daily_alert_count': 12.0}]}
    assert fake_db.calls[0][1] == ('prod',)


@pytest.mark.asyncio
async def test_results_cached_for_30_seconds_per_parameters(fake_db):
    handler = top_queries.top10_events_handler
    await call(handler, '/api/stats/top10_events')
    await call(handler, '/api/stats/top10_events')
    assert len(fake_db.calls) == 1
    # 可见范围一样的另一个用户共用;选了集群、可见范围不同、统计项不同都单独查
    await call(handler, '/api/stats/top10_events', Principal(username='other-admin', role='admin'))
    assert len(fake_db.calls) == 1
    await call(handler, '/api/stats/top10_events?env=prod')
    await call(handler, '/api/stats/top10_events', READER)
    await call(top_queries.top10_pod_alerts_handler, '/api/stats/top10_pod_alerts')
    assert len(fake_db.calls) == 4
    fake_db.clock[0] += top_queries.CACHE_TTL + 0.1
    await call(handler, '/api/stats/top10_events')
    assert len(fake_db.calls) == 5


@pytest.mark.asyncio
async def test_concurrent_requests_query_once(fake_db):
    """多个标签页同时刷新:同参数只查一次"""
    fake_db.delay = 0.05
    results = await asyncio.gather(*(call(top_queries.top10_pod_alerts_handler, '/api/stats/top10_pod_alerts')
                                     for _ in range(6)))
    assert len(fake_db.calls) == 1 and all(status == 200 for status, _ in results)


@pytest.mark.asyncio
async def test_failures_return_500_and_are_not_cached(fake_db):
    fake_db.error = RuntimeError('连接池满了')
    status, body = await call(top_queries.top10_events_handler, '/api/stats/top10_events')
    assert status == 500 and body == {'message': '连接池满了'}
    fake_db.error = None
    status, body = await call(top_queries.top10_events_handler, '/api/stats/top10_events')
    assert status == 200 and len(fake_db.calls) == 2
