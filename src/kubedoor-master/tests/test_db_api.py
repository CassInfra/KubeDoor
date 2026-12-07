"""func_manager/db_api.py 的单元测试:时间参数与时间展示。不需要真实 PG。"""
import pathlib
import sys
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from func_manager import db_api  # noqa: E402


def test_alert_filters_pass_start_time_as_datetime():
    params = []
    where = db_api._alert_filters({'env': ['prod'], 'startTime': '2026-10-04 00:00:00'}, params)
    assert where == ['env IN ($1)', 'start_time >= $2']
    assert params == ['prod', datetime(2026, 10, 4)]


def test_cell_renders_timestamptz_in_local_time():
    utc = datetime(2026, 10, 4, 3, 33, 34, tzinfo=timezone.utc)
    expected = datetime.fromtimestamp(utc.timestamp()).strftime('%Y-%m-%d %H:%M:%S')
    assert db_api._cell(utc) == expected


def test_cell_keeps_naive_datetime_as_is():
    assert db_api._cell(datetime(2026, 10, 4, 11, 33, 34)) == '2026-10-04 11:33:34'


# ---- /api/db/alert/envs:沿 (env, start_time) 索引跳着取集群名,可见集群的条件放在最外层 ----
import json  # noqa: E402
from types import MappingProxyType  # noqa: E402

import pytest  # noqa: E402
from aiohttp.test_utils import make_mocked_request  # noqa: E402

from auth.principal import Principal  # noqa: E402


async def alert_envs(monkeypatch, principal, rows):
    calls = []

    async def fake_fetch(sql, *params):
        calls.append((sql, params))
        return rows

    monkeypatch.setattr(db_api, 'pg_fetch', fake_fetch)
    request = make_mocked_request('GET', '/api/db/alert/envs')
    request['principal'] = principal
    body = json.loads((await db_api.alert_envs(request)).body)
    return calls, body


@pytest.mark.asyncio
async def test_alert_envs_uses_loose_index_scan(monkeypatch):
    calls, body = await alert_envs(monkeypatch, Principal(username='a', role='admin'), [('',), ('gone',), ('prod',)])
    (sql, params), = calls
    assert 'SELECT DISTINCT' not in sql and 'WITH RECURSIVE envs' in sql
    assert '(SELECT env FROM k8s_pod_alert_days ORDER BY env LIMIT 1)' in sql
    assert 'WHERE a.env > envs.env ORDER BY a.env LIMIT 1' in sql
    assert sql.endswith('SELECT env FROM envs WHERE env IS NOT NULL ORDER BY env') and params == ()
    # 已删除集群的历史告警、集群名为空的告警照旧返回(和以前的 SELECT DISTINCT env 一样)
    assert body['data'] == [[''], ['gone'], ['prod']] and body['meta'] == [{'name': 'env'}]


@pytest.mark.asyncio
async def test_alert_envs_visibility_filter_is_outside_recursion(monkeypatch):
    reader = Principal(username='r', role='read', clusters=MappingProxyType({'test': 'none'}))
    (sql, params), = (await alert_envs(monkeypatch, reader, []))[0]
    recursion, outer = sql.split(') SELECT env FROM envs', 1)
    assert 'ANY' not in recursion
    assert outer == ' WHERE env IS NOT NULL AND NOT (env = ANY($1::text[])) ORDER BY env' and params == (['test'],)


# ---- /api/db/alert/names:(alert_name, env) 索引可用时沿索引跳着取告警名,可见集群用最外层的 EXISTS 判断;
#      索引还没在后台建好时退回原来的 SELECT DISTINCT(递归每一步都是一次全表扫描,更慢) ----
ADMIN = Principal(username='a', role='admin')
READER_WITHOUT_TEST = Principal(username='r', role='read', clusters=MappingProxyType({'test': 'none'}))
ONLY_GRANTED = Principal(username='n', role='none', clusters=MappingProxyType({'prod': 'read', 'dev': 'rw', 'x': 'none'}))

RECURSIVE_NAMES = (
    'WITH RECURSIVE names AS ('
    ' (SELECT alert_name FROM k8s_pod_alert_days ORDER BY alert_name LIMIT 1)'
    ' UNION ALL'
    ' SELECT (SELECT a.alert_name FROM k8s_pod_alert_days a'
    ' WHERE a.alert_name > names.alert_name ORDER BY a.alert_name LIMIT 1)'
    ' FROM names WHERE names.alert_name IS NOT NULL'
    ') SELECT alert_name FROM names WHERE alert_name IS NOT NULL'
)


async def alert_names(monkeypatch, principal, rows, index_ready):
    calls, checked = [], []

    async def fake_fetch(sql, *params):
        calls.append((sql, params))
        return rows

    async def fake_index_ready(name):
        checked.append(name)
        return index_ready

    monkeypatch.setattr(db_api, 'pg_fetch', fake_fetch)
    monkeypatch.setattr(db_api.online_index, 'index_ready', fake_index_ready)
    request = make_mocked_request('GET', '/api/db/alert/names')
    request['principal'] = principal
    body = json.loads((await db_api.alert_names(request)).body)
    assert checked == ['idx_pod_alert_name_env']
    return calls, body


def test_alert_name_index_is_built_online():
    from func_manager import online_index

    assert (db_api.ALERT_NAME_INDEX,
            'CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_pod_alert_name_env ON k8s_pod_alert_days (alert_name, env)'
            ) in online_index.INDEXES


@pytest.mark.asyncio
async def test_alert_names_uses_loose_index_scan_when_index_ready(monkeypatch):
    calls, body = await alert_names(monkeypatch, ADMIN, [('',), ('CPU高',), ('内存高',)], True)
    assert calls == [(RECURSIVE_NAMES + ' ORDER BY alert_name', ())]
    # 空字符串告警名照旧返回(和以前的 SELECT DISTINCT alert_name 一样)
    assert body['data'] == [[''], ['CPU高'], ['内存高']] and body['meta'] == [{'name': 'alert_name'}]


@pytest.mark.asyncio
@pytest.mark.parametrize('principal,condition,param', [
    (READER_WITHOUT_TEST, 'NOT (b.env = ANY($1::text[]))', ['test']),  # 单独排除了集群
    (ONLY_GRANTED, 'b.env = ANY($1::text[])', ['dev', 'prod']),  # 只能看单独授权的集群
])
async def test_alert_names_visibility_filter_is_outside_recursion(monkeypatch, principal, condition, param):
    (sql, params), = (await alert_names(monkeypatch, principal, [], True))[0]
    recursion, outer = sql.split(') SELECT alert_name FROM names', 1)
    assert 'ANY' not in recursion  # 放进递归里,看不到的集群有多少行就要逐行跳过多少行
    assert sql == (RECURSIVE_NAMES + ' AND EXISTS (SELECT 1 FROM k8s_pod_alert_days b'
                   f' WHERE b.alert_name = names.alert_name AND {condition}) ORDER BY alert_name')
    assert params == (param,)


@pytest.mark.asyncio
@pytest.mark.parametrize('principal,sql,params', [
    (ADMIN, 'SELECT DISTINCT alert_name FROM k8s_pod_alert_days ORDER BY alert_name', ()),
    (READER_WITHOUT_TEST,
     'SELECT DISTINCT alert_name FROM k8s_pod_alert_days WHERE NOT (env = ANY($1::text[])) ORDER BY alert_name',
     (['test'],)),
    (ONLY_GRANTED,
     'SELECT DISTINCT alert_name FROM k8s_pod_alert_days WHERE env = ANY($1::text[]) ORDER BY alert_name',
     (['dev', 'prod'],)),
])
async def test_alert_names_falls_back_to_distinct_until_index_ready(monkeypatch, principal, sql, params):
    calls, body = await alert_names(monkeypatch, principal, [('',), ('CPU高',)], False)
    assert calls == [(sql, params)]
    assert body['data'] == [[''], ['CPU高']]
