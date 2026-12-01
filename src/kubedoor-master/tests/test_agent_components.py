"""Agent 管理页「组件」列：组件套数、就绪数、重复安装检测。"""
import sys
import pathlib

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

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
