"""func_manager/async_cache.py:按 key 缓存、过期、同时到达的请求合并、异常和不完整结果不缓存、refresh、失效。"""
import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from func_manager.async_cache import AsyncTTLCache  # noqa: E402


async def settle():
    """让已经创建的任务都跑到下一个等待点(加载协程在单独的任务里,要多让几轮)"""
    for _ in range(5):
        await asyncio.sleep(0)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Loader:
    """记下调用次数;gate 没放行前加载一直挂着,用来制造「同时到达」"""

    def __init__(self, value='v', error=None):
        self.calls = 0
        self.value, self.error = value, error
        self.gate = asyncio.Event()
        self.gate.set()

    async def __call__(self):
        self.calls += 1
        call = self.calls
        await self.gate.wait()
        if self.error:
            raise self.error
        return f'{self.value}{call}'


@pytest.mark.asyncio
async def test_hit_until_ttl_expires():
    clock = Clock()
    cache = AsyncTTLCache(ttl=30, clock=clock)
    load = Loader()
    assert await cache.get('k', load) == 'v1'
    clock.now += 29.9
    assert await cache.get('k', load) == 'v1' and load.calls == 1
    clock.now += 0.2
    assert await cache.get('k', load) == 'v2' and load.calls == 2
    assert await cache.get('other', load) == 'v3'  # 不同 key 各自缓存


@pytest.mark.asyncio
async def test_concurrent_requests_share_one_load():
    cache = AsyncTTLCache(ttl=30)
    load = Loader()
    load.gate.clear()
    waiters = [asyncio.create_task(cache.get('k', load)) for _ in range(5)]
    await settle()
    assert load.calls == 1
    load.gate.set()
    assert await asyncio.gather(*waiters) == ['v1'] * 5
    assert await cache.get('k', load) == 'v1' and load.calls == 1


@pytest.mark.asyncio
async def test_errors_reach_every_waiter_and_are_not_cached():
    cache = AsyncTTLCache(ttl=30)
    load = Loader(error=RuntimeError('数据库挂了'))
    load.gate.clear()
    waiters = [asyncio.create_task(cache.get('k', load)) for _ in range(3)]
    await settle()
    load.gate.set()
    results = await asyncio.gather(*waiters, return_exceptions=True)
    assert all(isinstance(r, RuntimeError) for r in results) and load.calls == 1
    load.error = None
    assert await cache.get('k', load) == 'v2'  # 下一次重新加载


@pytest.mark.asyncio
async def test_uncacheable_result_is_returned_but_not_kept():
    cache = AsyncTTLCache(ttl=30)
    load = Loader()
    assert await cache.get('k', load, cacheable=lambda value: False) == 'v1'
    assert await cache.get('k', load) == 'v2' and load.calls == 2
    assert await cache.get('k', load) == 'v2'


@pytest.mark.asyncio
async def test_refresh_skips_cache_and_earlier_inflight_load():
    """操作之后的刷新不能拿到操作之前就开始的结果;刷新的结果写回缓存,旧的那次后完成也不覆盖"""
    cache = AsyncTTLCache(ttl=30)
    slow, fresh = Loader('old'), Loader('new')
    slow.gate.clear()
    earlier = asyncio.create_task(cache.get('k', slow))
    await settle()
    assert await cache.get('k', fresh, refresh=True) == 'new1'
    slow.gate.set()
    assert await earlier == 'old1'
    assert await cache.get('k', Loader('x')) == 'new1'


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_cancel_shared_load():
    """浏览器断开(handler 被取消)不影响同时在等的其他请求"""
    cache = AsyncTTLCache(ttl=30)
    load = Loader()
    load.gate.clear()
    first = asyncio.create_task(cache.get('k', load))
    second = asyncio.create_task(cache.get('k', load))
    await settle()
    first.cancel()
    await settle()
    load.gate.set()
    assert await second == 'v1'
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await cache.get('k', load) == 'v1' and load.calls == 1


@pytest.mark.asyncio
async def test_invalidate_drops_value_and_ignores_inflight_result():
    cache = AsyncTTLCache(ttl=30)
    load = Loader()
    assert await cache.get('k', load) == 'v1'
    cache.invalidate('k')
    load.gate.clear()
    inflight = asyncio.create_task(cache.get('k', load))  # v2:失效之后开始,结果照常缓存
    await settle()
    cache.invalidate('k')  # 又被改了:v2 不能再写进缓存,之后的请求重新加载
    later = asyncio.create_task(cache.get('k', load))
    await settle()
    load.gate.set()
    assert await inflight == 'v2' and await later == 'v3'
    assert await cache.get('k', load) == 'v3' and load.calls == 3


@pytest.mark.asyncio
async def test_clear_and_size_limit():
    cache = AsyncTTLCache(ttl=30, max_items=2)
    load = Loader()
    for key in ('a', 'b', 'c'):
        await cache.get(key, load)
    assert len(cache) == 2
    assert await cache.get('a', load) == 'v4'  # 最早的被挤掉了
    cache.clear()
    assert len(cache) == 0
    assert await cache.get('b', load) == 'v5'
