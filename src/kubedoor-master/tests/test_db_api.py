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
