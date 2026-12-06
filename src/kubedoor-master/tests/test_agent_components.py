"""Agent 管理页「组件」列：组件套数、就绪数、重复安装检测。"""
import sys
import pathlib

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from types import MappingProxyType  # noqa: E402

from agent_install import health  # noqa: E402


def pod(name, namespace, ready=True, kind='ReplicaSet'):
    return {'name': name, 'namespace': namespace, 'status': 'Running' if ready else 'Running',
            'ready': ready, 'controlled_by': kind, 'restart_count': 0}


def pods():
    return [
        pod('vmagent-aaa', 'ops-monit'),
        pod('vmagent-bbb', 'kubedoor'),
        pod('kube-state-metrics-ccc', 'kube-system'),
        pod('node-exporter-ddd', 'ops-monit', kind='DaemonSet'),
        pod('kubedoor-agent-eee', 'kubedoor'),
    ]


def test_inventory_flags_duplicate_vmagent():
    found = health.locate(pods())
    row = health.component_inventory('vmagent', found, 'kubedoor')
    assert row['workloads'] == 2 and row['duplicate'] is True
    assert row['status'] == 'warning'
    assert '2 套' in row['message'] and '重复' in row['message']


def test_inventory_treats_prometheus_as_the_collector_when_vmagent_is_absent():
    found = {'prometheus': {('ops-monit', 'prometheus'): [pod('prometheus-0', 'ops-monit')]}}
    row = health.component_inventory('vmagent', found, 'kubedoor')
    assert row['workloads'] == 1 and row['duplicate'] is False
    assert row['status'] == 'success' and 'Prometheus' in row['message']


def test_inventory_flags_vmagent_and_prometheus_together():
    found = {
        'vmagent': {('kubedoor', 'vmagent'): [pod('vmagent-1', 'kubedoor')]},
        'prometheus': {('ops-monit', 'prometheus'): [pod('prometheus-0', 'ops-monit')]},
    }
    row = health.component_inventory('vmagent', found, 'kubedoor')
    assert row['workloads'] == 2 and row['duplicate'] is True
    assert 'vmagent 和 Prometheus' in row['message']


def test_inventory_missing_component_is_a_problem():
    row = health.component_inventory('node-exporter', {}, 'kubedoor')
    assert row['workloads'] == 0 and row['status'] in ('warning', 'error')


@pytest.mark.asyncio
async def test_summary_reports_duplicate_components():
    async def call_agent(env, path, query=None, timeout=None):
        assert env == 'prod' and path == '/api/agent/pods'
        assert query['simple'] == 'true'
        return {'success': True, 'data': pods()}

    summary = await health.component_summary('prod', {'prod': {'online': True}}, call_agent)
    assert summary['status'] == 'warning'
    assert 'vmagent ×2' in summary['summary']
    names = [row['name'] for row in summary['components']]
    assert names == list(health.COMPONENTS)
    vmagent = next(row for row in summary['components'] if row['name'] == 'vmagent')
    assert vmagent['workloads'] == 2 and vmagent['duplicate'] is True


@pytest.mark.asyncio
async def test_summary_skips_offline_agent():
    summary = await health.component_summary('prod', {'prod': {'online': False}}, None)
    assert summary['status'] == 'skipped'
    assert summary['summary'] == 'Agent 离线，未检查'
    assert summary['components'] == []


@pytest.mark.asyncio
async def test_summary_reports_agent_call_failure():
    async def call_agent(env, path, query=None, timeout=None):
        raise RuntimeError('boom')

    summary = await health.component_summary('prod', {'prod': {'online': True}}, call_agent)
    assert summary['status'] == 'error'
    assert '检查失败' in summary['summary']


# ---- /api/agent_components:按集群缓存 60 秒,refresh=1 重新检查 ----
import json  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import make_mocked_request  # noqa: E402

from agent_install import api  # noqa: E402
from auth.principal import Principal  # noqa: E402
from func_manager.async_cache import AsyncTTLCache  # noqa: E402


@pytest.fixture
def components(monkeypatch):
    """假 Agent:记下每个集群被列 Pod 的次数;failing 里的集群调用失败"""
    calls = []
    failing = set()

    async def call_agent(env, path, query=None, timeout=None):
        calls.append(env)
        if env in failing:
            raise RuntimeError('agent 超时')
        return {'success': True, 'data': pods()}

    clock = [1000.0]
    monkeypatch.setattr(api, '_components_cache', AsyncTTLCache(ttl=api.COMPONENTS_TTL, clock=lambda: clock[0]))
    app = web.Application()
    cleaned = []

    async def cleanup_components(env, username, names, dry_run=True):
        cleaned.append((env, dry_run))
        return {'items': []}

    app[api.KEY] = SimpleNamespace(
        clients={'prod': {'online': True}, 'test': {'online': True}, 'down': {'online': False}},
        call_agent=call_agent, cleanup_components=cleanup_components)
    return SimpleNamespace(app=app, calls=calls, failing=failing, clock=clock, cleaned=cleaned)


async def fetch(ctx, query, principal=Principal(username='admin', role='admin')):
    request = make_mocked_request('GET', f'/api/agent_components?{query}', app=ctx.app)
    request['principal'] = principal
    response = await api.agent_components(request)
    return json.loads(response.body)['data']


@pytest.mark.asyncio
async def test_components_are_cached_per_cluster(components):
    first = await fetch(components, 'envs=prod,test')
    assert sorted(components.calls) == ['prod', 'test']
    second = await fetch(components, 'envs=prod')
    assert sorted(components.calls) == ['prod', 'test']
    assert second['prod'] == first['prod']  # checked_at 是实际检查的时间
    components.clock[0] += api.COMPONENTS_TTL + 0.1
    await fetch(components, 'envs=prod')
    assert sorted(components.calls) == ['prod', 'prod', 'test']


@pytest.mark.asyncio
async def test_refresh_rechecks(components):
    """页面上的「刷新」「检查组件」带 refresh=1(以前后端不读这个参数)"""
    await fetch(components, 'envs=prod')
    await fetch(components, 'envs=prod&refresh=1')
    await fetch(components, 'envs=prod')  # 刷新的结果写回了缓存
    assert components.calls == ['prod', 'prod']


@pytest.mark.asyncio
async def test_offline_and_failed_checks_are_not_cached(components):
    data = await fetch(components, 'envs=down')
    assert data['down']['status'] == 'skipped' and components.calls == []
    components.failing.add('prod')
    data = await fetch(components, 'envs=prod')
    assert data['prod']['status'] == 'error' and data['prod']['components'] == []
    failed_calls = len(components.calls)  # 全集群列不出来时还会退回只列 Agent 的命名空间,不止一次
    components.failing.clear()
    data = await fetch(components, 'envs=prod')  # 恢复后马上能查到,不用等缓存过期
    assert data['prod']['components'] and len(components.calls) == failed_calls + 1


@pytest.mark.asyncio
async def test_cached_result_not_used_after_agent_goes_offline(components):
    await fetch(components, 'envs=prod')
    components.app[api.KEY].clients['prod']['online'] = False
    data = await fetch(components, 'envs=prod')
    assert data['prod']['status'] == 'skipped'


@pytest.mark.asyncio
async def test_only_readable_clusters(components):
    reader = Principal(username='r', role='read', clusters=MappingProxyType({'test': 'none'}))
    data = await fetch(components, 'envs=prod,test', principal=reader)
    assert set(data) == {'prod'} and components.calls == ['prod']


@pytest.mark.asyncio
async def test_cleanup_invalidates_cluster_cache(components):
    await fetch(components, 'envs=prod,test')
    for dry_run in (True, False):
        request = make_mocked_request('POST', '/api/admin/agent-installations/components/cleanup', app=components.app)
        request['principal'] = Principal(username='admin', role='admin')

        async def body():
            return {'env': 'prod', 'components': ['vmagent'], 'dry_run': dry_run}

        request.json = body
        await api.components_cleanup(request)
    assert components.cleaned == [('prod', True), ('prod', False)]
    await fetch(components, 'envs=prod,test')
    # 只有真删过的 prod 重新检查;只做了预检(dry_run)时不失效
    assert sorted(components.calls) == ['prod', 'prod', 'test']
