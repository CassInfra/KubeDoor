"""在线给已有大表补索引(CREATE INDEX CONCURRENTLY)。

为什么不写进 db.sql:master 启动时把 db.sql 整份交给一次 conn.execute,多条语句在同一个隐式事务里——
  - 不能用 CREATE INDEX CONCURRENTLY(不能在事务块里执行)
  - 普通 CREATE INDEX 拿 SHARE 锁,建索引期间表不能写(kubedoor-alarm 入库被卡住);同一个事务前面的
    ALTER TABLE 已经拿到 k8s_res_control 等表的 ACCESS EXCLUSIVE 锁,也会一直占着(准入 webhook 查管控表被卡住)
  - 大表建索引超过 command_timeout(60 秒)整份 db.sql 回滚,master 启动失败、反复重启
所以这类索引由 master 启动后在后台用一条单独的连接 CONCURRENTLY 创建:不阻塞读写,也不拖慢启动和健康检查。
  - 已存在且有效:跳过;上次被打断留下的 INVALID 索引:先 DROP INDEX CONCURRENTLY 再重建
  - 多个 master 副本:pg_try_advisory_lock 抢到的那个建,其他副本跳过(锁是会话级的,连接关掉就释放)
  - 失败只记日志,下次启动再试;没有索引时查询结果照样正确,只是走全表扫描
  - master 关闭时任务被取消,PG 那边的建索引跟着取消,可能留下 INVALID 索引,下次启动清理重建
有的查询写法离开索引反而更慢(例如递归 CTE 跳着取不同值:没有索引时每一步都是一次全表扫描),这类查询先
await index_ready(索引名) 确认索引已经可用再用,否则退回普通写法(见 func_manager/db_api.py 的 alert_names)。
"""

import asyncio
import time

from loguru import logger

import db

# 会话级 advisory lock 的 key:'kdoor_ix' 的 ASCII
LOCK_KEY = 0x6B646F6F725F6978
# 启动后先等一会儿,不和建表、加载配置、agent 重连抢资源
START_DELAY = 30
# 只放宽这一条连接:CONCURRENTLY 要先等表上已有的事务结束,再扫两遍表,表大时要几分钟
STATEMENT_TIMEOUT = '2h'

# (索引名, 建索引语句)。名字会拼进 SQL,只能写死在这里
INDEXES = (
    # 概览页「Pod 告警 TOP10」按「end_time 是今天」过滤(func_manager/top_queries.py):
    # 持续多天的告警一直在开始那天的行上更新 end_time,不能用 start_time 的索引代替
    ('idx_pod_alert_end_time',
     'CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_pod_alert_end_time ON k8s_pod_alert_days (end_time)'),
    # 告警明细页的告警名下拉框(func_manager/db_api.py 的 alert_names):沿它逐个跳到下一个告警名(递归 CTE),
    # 带上 env 列,「当前用户看得到的集群里有没有这个告警名」也只读索引。没建好时 alert_names 用原来的 SELECT DISTINCT
    ('idx_pod_alert_name_env',
     'CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_pod_alert_name_env ON k8s_pod_alert_days (alert_name, env)'),
)

# index_ready 的缓存:{索引名: (是否可用, 记下的时间)}。本副本 ensure_indexes 建好 / 确认有效后直接记为可用(马上生效);
# 其他情况(别的副本抢到锁建好的、还在建、建失败、被手动删掉)最多每 READY_TTL 秒查一次 pg_index,不是每次请求都查
READY_TTL = 60
_ready = {}
_clock = time.monotonic


def _mark_ready(name, ready):
    _ready[name] = (ready, _clock())


async def index_ready(name, ttl=READY_TTL):
    """索引能不能用:存在且有效(pg_index.indisvalid)才算。CONCURRENTLY 正在创建、上次没建完(INVALID)、
    不存在都算不能用。查询出错按不能用处理,不缓存(下次请求再查)。"""
    cached = _ready.get(name)
    if cached is not None and _clock() - cached[1] < ttl:
        return cached[0]
    try:
        valid = await db.pg_fetchval('SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass($1)', name)
    except Exception as exc:
        logger.warning(f'查询索引 {name} 是否可用失败,本次按不可用处理: {exc}')
        return False
    _mark_ready(name, bool(valid))
    return bool(valid)


async def index_state(conn, name):
    """None:不存在;True:有效;False:INVALID(没建完,或者正在建)"""
    row = await conn.fetchrow('SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass($1)', name)
    return None if row is None else bool(row['indisvalid'])


async def _building_elsewhere(conn, name):
    """别的会话正在建这个索引(例如手动执行的);看不到别的账号的会话时当作没有"""
    try:
        return bool(await conn.fetchval(
            'SELECT 1 FROM pg_stat_progress_create_index WHERE index_relid = to_regclass($1) '
            'AND pid <> pg_backend_pid() LIMIT 1', name))
    except Exception:
        return False


async def _drop_invalid(conn, name):
    await conn.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {name}')


async def ensure_index(conn, name, ddl):
    """返回 skipped / created / failed。顺带把结果记进 index_ready 的缓存"""
    state = await index_state(conn, name)
    if state:
        logger.info(f'在线建索引:{name} 已存在且有效,跳过')
        _mark_ready(name, True)
        return 'skipped'
    _mark_ready(name, False)
    if state is False:
        if await _building_elsewhere(conn, name):
            logger.info(f'在线建索引:{name} 正由其他会话创建,跳过')
            return 'skipped'
        logger.warning(f'在线建索引:{name} 上次没有建完(INVALID),先删掉再重建')
        await _drop_invalid(conn, name)
    logger.info(f'在线建索引:开始创建 {name}(CREATE INDEX CONCURRENTLY,不阻塞读写;表大时要几分钟)')
    started = time.monotonic()
    try:
        await conn.execute(ddl)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(f'在线建索引:{name} 创建失败(用时 {time.monotonic() - started:.1f} 秒,下次启动再试): {exc}')
        # 失败会留下 INVALID 索引,之后每次写表还要维护它:能删就删掉
        try:
            if await index_state(conn, name) is False:
                await _drop_invalid(conn, name)
        except Exception as cleanup_exc:
            logger.warning(f'在线建索引:清理没建完的 {name} 失败(下次启动再清理): {cleanup_exc}')
        return 'failed'
    logger.info(f'在线建索引:{name} 创建完成,用时 {time.monotonic() - started:.1f} 秒')
    _mark_ready(name, True)
    return 'created'


async def ensure_indexes(start_delay=START_DELAY, indexes=INDEXES):
    """master 启动后的后台任务(kubedoor-master.py 的 start_background_tasks)"""
    if start_delay:
        await asyncio.sleep(start_delay)
    try:
        conn = await db.connect_single()
    except Exception as exc:
        logger.warning(f'在线建索引:连接数据库失败,下次启动再试: {exc}')
        return
    try:
        if not await conn.fetchval('SELECT pg_try_advisory_lock($1)', LOCK_KEY):
            logger.info('在线建索引:其他 master 副本正在处理,本副本跳过')
            return
        await conn.execute(f"SET statement_timeout = '{STATEMENT_TIMEOUT}'")
        await conn.execute('SET lock_timeout = 0')
        for name, ddl in indexes:
            await ensure_index(conn, name, ddl)
    except asyncio.CancelledError:
        logger.info('在线建索引:master 正在关闭,已中断(没建完的索引下次启动时清理重建)')
        raise
    except Exception as exc:
        logger.warning(f'在线建索引失败,下次启动再试: {exc}')
    finally:
        # advisory lock 跟着连接走,关掉连接就释放
        if not conn.is_closed():
            try:
                await asyncio.wait_for(conn.close(), 5)
            except Exception:
                conn.terminate()
