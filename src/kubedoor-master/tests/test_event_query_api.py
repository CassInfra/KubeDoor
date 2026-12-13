"""k8s_event/event_query_api.py:筛选菜单合成一条 SQL、查询直接 await、limit 上限、来源参数两种写法都认。

菜单改写前后结果一致的验证在真实 PG18 上做(3 个集群 × 3 个时间范围 × 7 种命名空间参数 × 6 个字段,378 组全部一致)。
"""
import asyncio
import json
import pathlib
import sys
from datetime import datetime, timezone

import pytest
from aiohttp.test_utils import make_mocked_request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from k8s_event import event_query_api as api  # noqa: E402
from k8s_event import pg_event_client  # noqa: E402


class FakeDB:
    def __init__(self):
        self.calls = []
        self.row = None
        self.rows = []
        self.error = None

    async def pg_fetchrow(self, sql, *params):
        self.calls.append((sql, params))
        if self.error:
            raise self.error
        return self.row

    async def pg_fetch(self, sql, *params):
        self.calls.append((sql, params))
        if self.error:
            raise self.error
        return self.rows


@pytest.fixture
def fake_db(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(db, 'pg_fetchrow', fake.pg_fetchrow)
    monkeypatch.setattr(db, 'pg_fetch', fake.pg_fetch)

    def no_threads(*args, **kwargs):
        raise AssertionError('不应再经线程 / 同步桥查询')

    monkeypatch.setattr(asyncio, 'to_thread', no_threads)
    return fake


async def menu(query):
    response = await api.get_k8s_events_menu_options(make_mocked_request('GET', f'/api/events/menu?{query}'))
    return json.loads(response.body)


async def search(body):
    request = make_mocked_request('POST', '/api/events/query')

    async def read_json():
        return body

    request.json = read_json
    response = await api.query_k8s_events_handler(request)
    return json.loads(response.body)


def test_menu_sql_is_one_scan_with_namespace_filter_only_on_other_fields():
    sql, params = pg_event_client.build_menu_query('prod', 's', 'e', 'ns-a')
    assert params == ['prod', 's', 'e', 'ns-a']
    assert sql.count('FROM k8s_events') == 1
    assert '(array_agg(DISTINCT namespace ORDER BY namespace))[1:1000] AS namespace' in sql
    for field in ('kind', 'name', 'reason', 'reportingcomponent', 'reportinginstance'):
        assert (f'(array_agg(DISTINCT {field} ORDER BY {field}) FILTER (WHERE namespace = $4))[1:1000] AS {field}'
                in sql)
    assert 'WHERE k8s = $1 AND lasttimestamp >= $2 AND lasttimestamp < $3' in sql

    for namespace in (None, '', '[全部]'):
        sql, params = pg_event_client.build_menu_query('prod', 's', 'e', namespace)
        assert 'FILTER' not in sql and params == ['prod', 's', 'e']
    sql, params = pg_event_client.build_menu_query('prod', 's', 'e', '[空值]')
    assert "FILTER (WHERE (namespace IS NULL OR namespace = ''))" in sql and params == ['prod', 's', 'e']


def test_menu_options_keep_order_and_merge_empty_values():
    assert api.menu_options(None) == ['[全部]']
    assert api.menu_options(['', 'a', None, 'b']) == ['[全部]', '[空值]', 'a', 'b']


@pytest.mark.asyncio
async def test_menu_runs_one_query(fake_db):
    fake_db.row = {'namespace': ['', 'ns-a'], 'kind': ['Pod'], 'name': None, 'reason': ['BackOff'],
                   'reportingcomponent': ['', 'kubelet'], 'reportinginstance': ['node-1']}
    body = await menu('k8s=prod&start_time=2026-12-01&end_time=2026-12-07&namespace=ns-a')
    assert len(fake_db.calls) == 1
    _, params = fake_db.calls[0]
    assert params[0] == 'prod' and params[1:3] == (datetime(2026, 12, 1), datetime(2026, 12, 8))
    assert body == {'success': True, 'data': {
        'namespace': ['[全部]', '[空值]', 'ns-a'], 'kind': ['[全部]', 'Pod'], 'name': ['[全部]'],
        'reason': ['[全部]', 'BackOff'], 'reportingComponent': ['[全部]', '[空值]', 'kubelet'],
        'reportingInstance': ['[全部]', 'node-1']}}


@pytest.mark.asyncio
async def test_menu_errors(fake_db):
    assert (await menu('k8s=prod'))['code'] == 400
    assert (await menu('k8s=prod&start_time=x&end_time=y'))['code'] == 400
    fake_db.error = RuntimeError('timeout')
    body = await menu('k8s=prod&start_time=2026-12-01&end_time=2026-12-01')
    assert body['code'] == 500 and 'timeout' in body['message']


BASE = {'k8s': 'prod', 'start_time': '2026-12-07', 'end_time': '2026-12-07', 'limit': 100}


@pytest.mark.asyncio
@pytest.mark.parametrize('names', [('reporting_component', 'reporting_instance'),
                                   ('reportingComponent', 'reportingInstance')])
async def test_query_accepts_both_spellings_of_source_filters(fake_db, names):
    """事件页传 reporting_component / reporting_instance(以前后端只认驼峰,「来源」「来源IP」筛选一直没生效),
    AI 的 event_history 传驼峰,两种都认"""
    await search({**BASE, names[0]: 'kubelet', names[1]: 'node-1'})
    sql, params = fake_db.calls[0]
    assert 'reportingcomponent = $4' in sql and 'reportinginstance = $5' in sql
    assert params[3:] == ('kubelet', 'node-1', 100)


@pytest.mark.asyncio
async def test_query_source_filter_special_values(fake_db):
    await search({**BASE, 'reporting_component': '[空值]', 'reporting_instance': '[全部]'})
    sql, params = fake_db.calls[0]
    assert "(reportingcomponent IS NULL OR reportingcomponent = '')" in sql and 'reportinginstance' not in sql.split(
        'WHERE')[1]
    assert params == ('prod', datetime(2026, 12, 7), datetime(2026, 12, 8), 100)


@pytest.mark.asyncio
@pytest.mark.parametrize('value, expected', [
    (['ADDED'], ['ADDED']),
    (['ADDED', 'MODIFIED'], ['ADDED', 'MODIFIED']),
    ('ADDED,DELETED', ['ADDED', 'DELETED']),
    (['[全部]', 'ADDED'], ['ADDED']),
    (['[全部]'], None),
    ([], None),
])
async def test_query_filters_by_event_status(fake_db, value, expected):
    """状态多选筛选:页面传数组(也兼容逗号分隔字符串);[全部] 和空值不过滤"""
    await search({**BASE, 'eventstatus': value})
    sql, params = fake_db.calls[0]
    if expected is None:
        assert 'eventstatus' not in sql.split('WHERE')[1]
        assert params == ('prod', datetime(2026, 12, 7), datetime(2026, 12, 8), 100)
    else:
        placeholders = ', '.join(f'${4 + index}' for index in range(len(expected)))
        assert f'eventstatus IN ({placeholders})' in sql
        assert params[3:-1] == tuple(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize('limit, expected', [(1000, 1000), (5000, 5000), (99999, 5000), ('300', 300), (0, 1)])
async def test_query_limit_is_capped(fake_db, limit, expected):
    await search({**BASE, 'limit': limit})
    assert fake_db.calls[0][1][-1] == expected


@pytest.mark.asyncio
async def test_query_rejects_bad_limit_and_serializes_rows(fake_db):
    body = await search({**BASE, 'limit': 'many'})
    assert body['code'] == 400 and fake_db.calls == []
    when = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
    fake_db.rows = [('ADDED', 'Warning', 3, 'Pod', 'prod', 'ns', 'web-1', 'BackOff', 'msg', when, when, 'kubelet', 'n1')]
    body = await search(BASE)
    local = when.astimezone().strftime('%Y-%m-%d %H:%M:%S')
    assert body['success'] is True and body['total'] == 1
    assert body['data'][0][9] == local and body['data'][0][:3] == ['ADDED', 'Warning', 3]
