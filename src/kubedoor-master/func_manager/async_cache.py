"""进程内的异步结果缓存:按 key 缓存 ttl 秒,同 key 同时到达的请求合并成一次加载。

master 只有一个 event loop,这里不加线程锁,只能在主 loop 里用。
"""

import asyncio
import time
from collections import OrderedDict


class AsyncTTLCache:
    """按 key 缓存协程的结果;同 key 正在加载时,后来的请求等这一次的结果,不再重复查询。

    - 加载抛异常时不缓存,同时在等的请求都收到这个异常
    - cacheable(value) 返回 False 的结果不缓存(例如有查询失败、结果不完整)
    - refresh=True:不读缓存、也不合并到之前开始的加载,重新加载一次再写回缓存
      (操作之后的「刷新」不能拿到操作之前就开始的那次结果)
    - 某个请求被取消(浏览器断开)不会取消共享的加载,其他请求照样拿到结果
    - invalidate / clear 之后,之前开始、还没结束的加载结果不再写进缓存
    """

    def __init__(self, ttl, max_items=256, clock=None):
        self.ttl = ttl
        self.max_items = max_items
        self._clock = clock or time.monotonic
        self._data = OrderedDict()  # key -> (过期时间, 代数, 值)
        self._inflight = {}  # key -> (代数, Task)
        self._generation = 0  # 每次开始加载 +1,用来判断结果新旧
        self._floor = {}  # key -> 失效时的代数:不大于它的加载结果不再写缓存
        self._floor_all = 0

    def __len__(self):
        return len(self._data)

    async def get(self, key, loader, *, refresh=False, cacheable=None):
        """取 key 的值:有没过期的缓存直接返回,否则调用 loader()(无参协程函数)加载"""
        if not refresh:
            item = self._data.get(key)
            if item is not None:
                if item[0] > self._clock():
                    self._data.move_to_end(key)
                    return item[2]
                del self._data[key]
            pending = self._inflight.get(key)
            if pending is not None:
                return await asyncio.shield(pending[1])
        self._generation += 1
        generation = self._generation
        task = asyncio.ensure_future(loader())
        self._inflight[key] = (generation, task)
        task.add_done_callback(lambda done: self._settle(key, generation, done, cacheable))
        return await asyncio.shield(task)

    def _settle(self, key, generation, task, cacheable):
        pending = self._inflight.get(key)
        if pending is not None and pending[0] == generation:
            del self._inflight[key]
        if task.cancelled() or task.exception() is not None:  # 取一次异常,没人等时也不报「异常没被取走」
            return
        if generation <= max(self._floor_all, self._floor.get(key, 0)):
            return
        value = task.result()
        if cacheable is not None and not cacheable(value):
            return
        current = self._data.get(key)
        if current is not None and current[1] > generation:
            return  # 后开始的加载已经先写进去了
        self._data[key] = (self._clock() + self.ttl, generation, value)
        self._data.move_to_end(key)
        while len(self._data) > self.max_items:
            self._data.popitem(last=False)

    def invalidate(self, key):
        """丢掉 key 的缓存;正在进行的加载照常返回给在等的请求,但结果不再写进缓存,之后的请求重新加载"""
        self._data.pop(key, None)
        self._inflight.pop(key, None)
        self._floor[key] = self._generation

    def clear(self):
        self._data.clear()
        self._inflight.clear()
        self._floor.clear()
        self._floor_all = self._generation
