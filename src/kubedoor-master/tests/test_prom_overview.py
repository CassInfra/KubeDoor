"""func_manager/prom_overview.py:21 条 PromQL 并发查、按查询条件缓存 20 秒、合并同条件的并发请求、有失败不缓存、
每条查询不再打 INFO 日志全文。"""
import asyncio
import pathlib
import sys

import pytest
from loguru import logger

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import general_settings  # noqa: E402
from func_manager import prom_http, prom_overview  # noqa: E402
from func_manager.async_cache import AsyncTTLCache  # noqa: E402


@pytest.fixture
def settings(monkeypatch):
    values = {'prom_k8s_tag_key': 'k8s', 'prom_url': 'http://vm.example.com:8428'}
    monkeypatch.setattr(general_settings, 'value', lambda name: values[name])
    return values


class FakeQueries:
    """替换 prom_http.instant_query:记下每轮查询;failing 里的查询名返回 None(失败)"""

    def __init__(self, delay=0.0):
        self.calls = []
        self.failing = set()
        self.delay = delay

    async def __call__(self, promql, name=''):
        self.calls.append((name, promql))
        await asyncio.sleep(self.delay)
        if name in self.failing:
            return None
        if name in prom_overview.MAX_METRICS:
            return [{'metric': {'k8s': 'prod', 'node': 'n1'}, 'value': [0, '87.5']}]
        return [{'metric': {}, 'value': [0, '2']}, {'metric': {}, 'value': [0, '3']}]

    def rounds(self):
        return len(self.calls) // len(prom_overview.build_queries(key='k8s'))


@pytest.fixture
def queries(monkeypatch, settings):
    fake = FakeQueries()
    monkeypatch.setattr(prom_http, 'instant_query', fake)
    clock = [1000.0]
    monkeypatch.setattr(prom_overview, '_cache', AsyncTTLCache(ttl=prom_overview.CACHE_TTL, clock=lambda: clock[0]))
    fake.clock = clock
    return fake


@pytest.mark.asyncio
async def test_results_and_cache(queries):
    data = await prom_overview.get_overview_counts_async('prod')
    assert len(queries.calls) == 21 and queries.rounds() == 1
    assert data['nodes'] == 5.0 and data['max_cpu_usage_percent'] == ['prod：n1', 87.5]
    assert all('k8s="prod"' in promql for _, promql in queries.calls)

    again = await prom_overview.get_overview_counts_async('prod')
    assert again == data and queries.rounds() == 1
    queries.clock[0] += prom_overview.CACHE_TTL + 0.1
    await prom_overview.get_overview_counts_async('prod')
    assert queries.rounds() == 2


@pytest.mark.asyncio
async def test_cache_key_follows_scope_and_settings(queries, settings):
    """不同集群、不同可见范围(key_filter)、改了查询地址或集群标签 key,都是另一份缓存"""
    await prom_overview.get_overview_counts_async('prod')
    await prom_overview.get_overview_counts_async(None, key_filter='k8s!="",k8s!~"test"')
    await prom_overview.get_overview_counts_async(None, key_filter=None)
    await prom_overview.get_overview_counts_async('', key_filter=None)  # 和上一次是同一个条件
    assert queries.rounds() == 3
    settings['prom_url'] = 'http://vm-new:8428'
    await prom_overview.get_overview_counts_async('prod')
    settings['prom_k8s_tag_key'] = 'cluster'
    await prom_overview.get_overview_counts_async('prod')
    assert queries.rounds() == 5
    assert 'cluster="prod"' in queries.calls[-1][1]


@pytest.mark.asyncio
async def test_concurrent_requests_share_one_round(queries):
    queries.delay = 0.05
    results = await asyncio.gather(*(prom_overview.get_overview_counts_async('prod') for _ in range(5)))
    assert queries.rounds() == 1 and all(result == results[0] for result in results)


@pytest.mark.asyncio
async def test_failed_queries_count_as_zero_and_are_not_cached(queries):
    queries.failing = {'nodes', 'max_pvc_usage_percent'}
    data = await prom_overview.get_overview_counts_async('prod')
    assert data['nodes'] == 0.0 and data['max_pvc_usage_percent'] == ['', 0.0] and data['pods'] == 5.0
    queries.failing = set()
    data = await prom_overview.get_overview_counts_async('prod')  # 时序库恢复:马上重新查,不等缓存过期
    assert queries.rounds() == 2 and data['nodes'] == 5.0


@pytest.mark.asyncio
async def test_queries_are_not_logged_at_info(monkeypatch, settings):
    """以前每条查询都打一条 INFO 日志全文(21 条 × 每次刷新);现在只有 DEBUG,失败时 WARNING 带上查询"""
    lines = []
    handler_id = logger.add(lambda message: lines.append(message.record), level='INFO')
    monkeypatch.setattr(prom_overview, '_cache', AsyncTTLCache(ttl=prom_overview.CACHE_TTL))
    settings['prom_url'] = 'http://user:S3cret@127.0.0.1:9'  # 连不上:每条都失败
    try:
        await prom_overview.get_overview_counts_async('prod')
    finally:
        await prom_http.close()
        logger.remove(handler_id)
    assert lines and all(record['level'].name == 'WARNING' for record in lines)
    text = '\n'.join(record['message'] for record in lines)
    assert 'S3cret' not in text and 'promql=' in text
