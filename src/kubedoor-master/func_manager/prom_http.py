"""时序库(Prometheus / VictoriaMetrics)瞬时查询的共享 HTTP 会话:复用连接、统一超时、并发上限。

以前 /api/prom_query 在线程里用 requests 串行查 10 条,/api/prom_overview 每次新建 ClientSession、不设超时。
"""

import asyncio

import aiohttp
from loguru import logger

import utils

# 对应原来 requests 的 (5, 120):建 TCP 连接 5 秒,一条查询最多 120 秒。
# 不用 connect(它含等连接池的时间,并发查询排队时会被误判超时)
QUERY_TIMEOUT = aiohttp.ClientTimeout(total=120, sock_connect=5)
# 同时打到时序库的连接上限:概览 21 条、Deployment 页 10 条,多人同时打开时排队,不把时序库打满
MAX_CONNECTIONS = 50

_session = None
_session_loop = None


def session():
    """当前 event loop 上的共享会话(测试里每个用例一个 loop,换了 loop 就新建)"""
    global _session, _session_loop
    loop = asyncio.get_running_loop()
    if _session is None or _session.closed or _session_loop is not loop:
        _session = aiohttp.ClientSession(
            timeout=QUERY_TIMEOUT, connector=aiohttp.TCPConnector(limit=MAX_CONNECTIONS))
        _session_loop = loop
    return _session


async def close():
    """master 关闭时调用"""
    global _session, _session_loop
    if _session is not None and not _session.closed and _session_loop is asyncio.get_running_loop():
        await _session.close()
    _session = _session_loop = None


async def instant_query(promql, name=''):
    """瞬时查询,返回 data.result 列表;失败返回 None(调用方按空结果处理,并且不缓存)。

    查询地址每次从通用配置取(改了马上生效);地址可能带账号密码,报错写日志前先脱敏。
    """
    url = utils.get_prom_url()
    logger.debug('时序库查询【{}】: {}', name, promql)
    try:
        async with session().get(url, params={'query': promql}) as resp:
            resp.raise_for_status()
            data = await resp.json(content_type=None)
            return data['data']['result']
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # 失败要留痕:重复采集导致的 422 会被当成空数据,页面显示一片 0
        logger.warning('时序库查询失败【{}】: {}; promql={}', name, utils.redact_credentials(exc), promql)
        return None
