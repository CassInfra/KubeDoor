"""prom_real_time_data 的单元测试:指标整合,以及查询地址 / 集群标签 key 按通用配置的当前值取。"""
import asyncio
import base64
import pathlib
import sys
import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import general_settings  # noqa: E402
import prom_real_time_data as prt  # noqa: E402
from func_manager import prom_http  # noqa: E402


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    """通用配置的生效值:测试里改这个 dict 就相当于在页面上改了配置"""
    values = {'prom_k8s_tag_key': 'k8s', 'prom_url': 'http://vm.example.com:8428'}
    monkeypatch.setattr(general_settings, 'value', lambda name: values[name])
    return values


class FakeProm:
    """假的时序库:记下收到的查询;delay 模拟慢查询,fail 里的查询名返回 422"""

    def __init__(self, delay=0.0, results=None, fail=()):
        self.delay, self.results, self.fail = delay, results or {}, fail
        self.calls = []
        self.active = self.peak = 0
        self.server = None

    async def handle(self, request):
        query = request.query['query']
        self.calls.append((request.path, query, request.headers.get('Authorization')))
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.active -= 1
        name = next((key for key in self.results if key in query), None)
        if any(marker in query for marker in self.fail):
            return web.json_response({'status': 'error', 'error': 'duplicate time series'}, status=422)
        return web.json_response({'status': 'success', 'data': {'resultType': 'vector',
                                                                 'result': self.results.get(name, [])}})

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get('/{tail:.*}', self.handle)
        self.server = TestServer(app)
        await self.server.start_server()
        return self

    async def __aexit__(self, *exc):
        await prom_http.close()
        await self.server.close()

    def url(self, prefix='', auth=''):
        return f'http://{auth}127.0.0.1:{self.server.port}{prefix}'


def series(dep, value, env='prod', ns='ns1', **labels):
    return {'metric': {'k8s': env, 'namespace': ns, 'deployment': dep, **labels}, 'value': [0, str(value)]}


def empty_metrics():
    return {name: [] for name in ['pod_count', *prt.VALUE_METRICS, 'ms_image']}


def test_rows_join_all_metrics_by_deployment():
    data = empty_metrics()
    data['pod_count'] = [series('a', 2), series('b', 1)]
    # 同一个 deployment 多条取最后一条;pod_count 里没有的 deployment 不出现在结果里
    data['avg_cpu_usage'] = [series('a', 10.4), series('a', 12.6), series('c', 99)]
    data['mem_limit'] = [series('b', 'NaN')]
    data['ms_image'] = [
        series('a', 1, image='repo/a:2'),
        series('a', 1, image_spec='repo/a:1', image='ignored'),
        series('b', 1, image=''),
    ]

    rows = {tuple(r[:3]): r for r in prt.process_metrics_data(data)}

    assert set(rows) == {('prod', 'ns1', 'a'), ('prod', 'ns1', 'b')}
    assert rows[('prod', 'ns1', 'a')] == ['prod', 'ns1', 'a', 2, 13, 0, 0, 0, 0, 0, 0, 0, 'repo/a:1,repo/a:2']
    assert rows[('prod', 'ns1', 'b')] == ['prod', 'ns1', 'b', 1, 0, 0, 0, 0, 0, 0, 0, 0, '']


def test_same_deployment_name_in_other_namespace_is_separate():
    data = empty_metrics()
    data['pod_count'] = [series('a', 1, ns='ns1'), series('a', 5, ns='ns2')]
    data['cpu_limit'] = [series('a', 500, ns='ns2')]

    rows = {tuple(r[:3]): r for r in prt.process_metrics_data(data)}

    assert rows[('prod', 'ns1', 'a')][7] == 0
    assert rows[('prod', 'ns2', 'a')][3:8] == [5, 0, 0, 0, 500]


@pytest.mark.asyncio
async def test_queries_use_current_general_settings(settings):
    """查询地址和集群标签 key 每次查询时取(以前 import 时拷贝一份,改了配置要重启 master)"""
    async with FakeProm() as prom:
        settings['prom_url'] = prom.url()
        data = await prt.get_metrics_data('prod', 'ns1')
        assert set(data) == set(prt.process_promql_queries('k8s', 'prod', 'ns1'))
        assert len(prom.calls) == len(data)
        assert {path for path, _, _ in prom.calls} == {'/api/v1/query'}
        assert all('k8s="prod"' in query and 'namespace="ns1"' in query for _, query, _ in prom.calls)

        # 地址带账号密码和路径前缀(VictoriaMetrics 集群版):换成 Basic 认证头,路径拼在前缀后面
        settings.update(prom_url=prom.url('/select/0/prometheus', auth='monit:pw@'), prom_k8s_tag_key='cluster')
        prom.calls.clear()
        await prt.get_metrics_data('prod', '')
        token = 'Basic ' + base64.b64encode(b'monit:pw').decode()
        assert {(path, auth) for path, _, auth in prom.calls} == {('/select/0/prometheus/api/v1/query', token)}
        assert all('cluster="prod"' in query and 'k8s=' not in query for _, query, _ in prom.calls)

    # 整合结果时也按新的 key 取集群名
    data = empty_metrics()
    data['pod_count'] = [{'metric': {'cluster': 'prod', 'namespace': 'ns1', 'deployment': 'a'}, 'value': [0, '2']}]
    assert prt.process_metrics_data(data) == [['prod', 'ns1', 'a', 2, 0, 0, 0, 0, 0, 0, 0, 0, '']]


@pytest.mark.asyncio
async def test_queries_run_concurrently(settings):
    """10 条 PromQL 同时查(以前在线程里串行,一条慢全都等)"""
    async with FakeProm(delay=0.3) as prom:
        settings['prom_url'] = prom.url()
        started = time.monotonic()
        data = await prt.get_metrics_data('prod', 'ns1')
        elapsed = time.monotonic() - started
    assert len(data) == 10 and prom.peak == 10
    assert elapsed < 0.3 * 4, elapsed  # 串行要 3 秒


@pytest.mark.asyncio
async def test_failed_query_is_empty_and_others_still_returned(settings):
    """某条查询失败(例如重复采集导致的 422)只有那一项为空,其他照常;以前非 JSON / 缺字段会整个接口 500"""
    pods = [{'metric': {'k8s': 'prod', 'namespace': 'ns1', 'deployment': 'a'}, 'value': [0, '3']}]
    async with FakeProm(results={'kube_deployment_spec_replicas': pods}, fail=('rate(container_cpu',)) as prom:
        settings['prom_url'] = prom.url()
        data = await prt.get_metrics_data('prod', 'ns1')
    assert data['pod_count'] == pods
    assert data['avg_cpu_usage'] == [] and data['max_cpu_usage'] == []
    assert prt.process_metrics_data(data) == [['prod', 'ns1', 'a', 3, 0, 0, 0, 0, 0, 0, 0, 0, '']]


@pytest.mark.asyncio
async def test_unreachable_prometheus_returns_empty(settings):
    settings['prom_url'] = 'http://127.0.0.1:9'  # 没人监听
    try:
        data = await prt.get_metrics_data('prod', '')
    finally:
        await prom_http.close()
    assert data and all(value == [] for value in data.values())


def test_avg_memory_is_a_real_average():
    """「平均内存」以前和「最大内存」逐字相同(都是 max by deployment);现在和平均 CPU 一样:
    先按 pod 取最大的容器(sidecar 不摊薄),再按 deployment 平均"""
    queries = prt.process_promql_queries('k8s', 'prod', 'ns1')
    avg_mem, max_mem = queries['avg_memory_wss'], queries['max_memory_wss']
    assert avg_mem != max_mem
    assert avg_mem.startswith('avg by(k8s,namespace,deployment) (max by(k8s,namespace,pod) (container_memory_working_set_bytes{')
    assert max_mem.startswith('max by(k8s,namespace,deployment) (container_memory_working_set_bytes{')
    # 和平均 CPU 的写法对齐:只有指标和单位不同
    avg_cpu = queries['avg_cpu_usage']
    assert avg_cpu.startswith('avg by(k8s,namespace,deployment) (max by(k8s,namespace,pod) (rate(container_cpu_usage_seconds_total{')
    assert avg_mem.endswith('/1024/1024') and avg_cpu.endswith('*1000')
    assert avg_mem.count('group_left(deployment)') == avg_cpu.count('group_left(deployment)') == 1


def test_queries_dedupe_kube_pod_owner():
    """同一集群被旧监控栈 + KubeDoor Agent 重复采集时,kube_pod_owner 每个 pod 有两条 series。

    它作为 group_left 的右表必须先按 join key 去重,否则 Prometheus 报 422 duplicate time series,
    整条查询返回空,页面上 CPU/MEM 全是 0(pod_count 不 join,所以还能显示副本数)。
    """
    queries = prt.process_promql_queries('k8s', 'prod', '')
    for name, query in queries.items():
        if name == 'pod_count':
            assert 'kube_pod_owner' not in query
            continue
        assert 'max by(k8s,namespace,pod,owner_name) (kube_pod_owner{' in query, name
        assert 'group_left(deployment) label_replace(kube_pod_owner{' not in query, name

    namespaced = prt.process_promql_queries('k8s', 'prod', 'ns1')
    assert all('namespace="ns1"' in query for query in namespaced.values())
