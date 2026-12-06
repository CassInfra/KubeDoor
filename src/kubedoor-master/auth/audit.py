"""操作审计:登录、账号与权限变更、所有写操作。写库失败只打日志,不影响业务。"""

import asyncio
import json
from datetime import datetime

from loguru import logger

import db
from func_manager.async_cache import AsyncTTLCache

_tasks = set()

# 不带任何条件查询时,表估算超过这么多行就不再 count(*) 全表(保留 180 天,大部署有几百万行),
# 总数改用估算值;小于它照旧精确计数(index-only 扫描,几十毫秒以内)
ESTIMATE_MIN_ROWS = 200_000
# 「操作类型」下拉:最近 90 天出现过的操作,缓存 5 分钟
ACTIONS_TTL = 300
_actions_cache = AsyncTTLCache(ttl=ACTIONS_TTL, max_items=4)

# 查询参数里这些键不入审计(可能带凭据)
_SECRET_KEYS = ('password', 'token', 'secret', 'authorization', 'kubeconfig', 'api_key')


def safe_params(params, limit=20):
    data = {}
    for key, value in list(params.items())[:limit]:
        lowered = key.lower()
        data[key] = '***' if any(word in lowered for word in _SECRET_KEYS) else str(value)[:200]
    return data


async def record(username, action, *, env='', target='', detail=None, ip='', success=True):
    try:
        await db.pg_execute(
            'INSERT INTO audit_logs (username, action, env, target, detail, ip, success) '
            'VALUES ($1,$2,$3,$4,$5::jsonb,$6,$7)',
            username or '', action, env or '', (target or '')[:500],
            json.dumps(detail, ensure_ascii=False, default=str) if detail is not None else None,
            (ip or '')[:64], bool(success),
        )
    except Exception as exc:
        logger.warning(f'写审计日志失败: {action} {target}: {exc}')


def record_bg(username, action, **kwargs):
    """在后台写审计,不阻塞请求。"""
    try:
        task = asyncio.get_running_loop().create_task(record(username, action, **kwargs))
    except RuntimeError:
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def query(username='', action='', env='', keyword='', start=None, end=None, success=None, page=1, page_size=20):
    where, params = [], []

    def add(sql, value):
        params.append(value)
        where.append(sql.replace('?', f'${len(params)}'))

    if username:
        add('lower(username) = lower(?)', username)
    if action:
        add('action = ?', action)
    if env:
        add('env = ?', env)
    if keyword:
        params.append(f'%{keyword}%')
        placeholder = f'${len(params)}'
        where.append(f'(target ILIKE {placeholder} OR detail::text ILIKE {placeholder})')
    if start:
        add('ts >= ?', datetime.fromisoformat(start).astimezone())
    if end:
        add('ts < ?', datetime.fromisoformat(end).astimezone())
    if success is not None:
        add('success = ?', bool(success))
    clause = ('WHERE ' + ' AND '.join(where)) if where else ''
    filter_params = list(params)
    offset = (page - 1) * page_size
    # 多取一行:知道后面还有没有下一页
    params.extend([page_size + 1, offset])
    rows = await db.pg_fetch(
        f'SELECT id, ts, username, action, env, target, detail, ip, success FROM audit_logs {clause} '
        f'ORDER BY ts DESC, id DESC LIMIT ${len(params) - 1} OFFSET ${len(params)}',
        *params,
    )
    has_more = len(rows) > page_size
    rows = rows[:page_size]
    if not has_more and (rows or offset == 0):
        total = offset + len(rows)  # 已经是最后一页:总数就是准确的,不用再数
    elif where:
        # 带条件:和以前一样精确计数(时间、用户条件走索引)
        total = await db.pg_fetchval(f'SELECT count(*) FROM audit_logs {clause}', *filter_params)
    else:
        total = await _unfiltered_total(offset, len(rows), has_more)
    return rows, total


async def _estimated_rows():
    """规划器对整表行数的估算(按当前表大小和上次 ANALYZE 的行密度推算,和 EXPLAIN 显示的一样)"""
    plan = await db.pg_fetchval('EXPLAIN (FORMAT JSON) SELECT 1 FROM audit_logs')
    if isinstance(plan, str):
        plan = json.loads(plan)
    return int(plan[0]['Plan']['Plan Rows'])


async def _unfiltered_total(offset, count, has_more):
    """不带条件、又不是最后一页时的总数:页面的分页组件(显示「共 N 条」、按总数算页数)只要求它合理,
    不要求逐条精确。

    - 表不大:照旧 count(*)
    - 表很大:用估算值,至少比已经看到的多一条(保证「下一页」能点)
    - 翻过了头(估算偏大、或刚清理过过期数据,这一页没有数据):精确计数一次,分页组件会退回真正的最后一页
    """
    if count and has_more:
        try:
            estimate = await _estimated_rows()
        except Exception as exc:
            logger.warning(f'估算审计日志行数失败,改为精确计数: {exc}')
            estimate = 0
        if estimate >= ESTIMATE_MIN_ROWS:
            return max(estimate, offset + count + 1)  # 走到这里一定还有下一页
    return await db.pg_fetchval('SELECT count(*) FROM audit_logs')


async def _load_actions():
    rows = await db.pg_fetch(
        "SELECT DISTINCT action FROM audit_logs WHERE ts >= now() - INTERVAL '90 days' ORDER BY action LIMIT 500")
    return [row['action'] for row in rows]


async def actions():
    """「操作类型」下拉的选项。新出现的操作最多晚 5 分钟出现(页面另外会补上它认识的所有操作)"""
    return await _actions_cache.get('actions', _load_actions)
