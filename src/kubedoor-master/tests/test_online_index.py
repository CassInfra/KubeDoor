"""func_manager/online_index.py:master 启动后在后台 CREATE INDEX CONCURRENTLY。

用假连接覆盖各个分支;真实 PG18 上的行为(db.sql 里不能 CONCURRENTLY、事务里普通建索引会挡写、建索引期间写入
不被阻塞、INVALID 重建、advisory lock 只让一个副本建)在 .cache-ai-tests/perf-backend-pg/scripts/index_check.py 验证过。
"""
import asyncio
import pathlib
import sys

import pytest
from loguru import logger

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from func_manager import online_index  # noqa: E402

NAME = 'idx_pod_alert_end_time'
NAMES = [name for name, _ in online_index.INDEXES]
DDLS = [ddl for _, ddl in online_index.INDEXES]


class FakeConn:
    def __init__(self, state=None, lock=True, building=False, create_error=None, create_delay=0.0):
        self.states = {name: state for name in NAMES}  # 每个索引:None 不存在 / True 有效 / False INVALID
        self.lock, self.building = lock, building
        self.create_error, self.create_delay = create_error, create_delay
        self.executed = []
        self.closed = False

    async def fetchval(self, sql, *params):
        if 'pg_try_advisory_lock' in sql:
            assert params == (online_index.LOCK_KEY,)
            return self.lock
        if 'pg_stat_progress_create_index' in sql:
            return 1 if self.building else None
        raise AssertionError(sql)

    async def fetchrow(self, sql, *params):
        assert 'pg_index' in sql and len(params) == 1 and params[0] in self.states
        state = self.states[params[0]]
        return None if state is None else {'indisvalid': state}

    async def execute(self, sql):
        self.executed.append(sql)
        if sql.startswith('DROP INDEX CONCURRENTLY'):
            self.states[sql.rsplit(' ', 1)[-1]] = None
        elif sql.startswith('CREATE INDEX CONCURRENTLY'):
            name = sql.split()[6]  # CREATE INDEX CONCURRENTLY IF NOT EXISTS <名字> ON ...
            await asyncio.sleep(self.create_delay)
            if self.create_error:
                self.states[name] = False  # 失败会留下 INVALID 索引
                raise self.create_error
            self.states[name] = True

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True

    def terminate(self):
        self.closed = True


@pytest.fixture(autouse=True)
def no_ready_cache(monkeypatch):
    """index_ready 的缓存是进程内的:每个用例从空缓存开始;没有专门 mock 时不许查库"""
    async def no_db(*args, **kwargs):
        raise AssertionError('不应该查库')

    online_index._ready.clear()
    monkeypatch.setattr(online_index.db, 'pg_fetchval', no_db)
    yield
    online_index._ready.clear()


@pytest.fixture
def logs():
    lines = []
    handler_id = logger.add(lambda message: lines.append((message.record['level'].name, message.record['message'])),
                            level='INFO')
    yield lines
    logger.remove(handler_id)


def use(monkeypatch, conn):
    async def connect():
        if isinstance(conn, Exception):
            raise conn
        return conn
    monkeypatch.setattr(online_index.db, 'connect_single', connect)


def creates(conn):
    return [sql for sql in conn.executed if sql.startswith('CREATE INDEX')]


def test_registered_indexes():
    """名字会拼进 SQL,只能写死;告警名下拉框的递归写法要用 (alert_name, env)"""
    assert online_index.INDEXES == (
        ('idx_pod_alert_end_time',
         'CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_pod_alert_end_time ON k8s_pod_alert_days (end_time)'),
        ('idx_pod_alert_name_env',
         'CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_pod_alert_name_env ON k8s_pod_alert_days (alert_name, env)'),
    )


@pytest.mark.asyncio
async def test_creates_missing_index_on_its_own_connection(monkeypatch, logs):
    conn = FakeConn()
    use(monkeypatch, conn)
    await online_index.ensure_indexes(start_delay=0)
    assert conn.executed[:2] == ["SET statement_timeout = '2h'", 'SET lock_timeout = 0']  # 只放宽这一条连接
    assert creates(conn) == DDLS  # 按登记的顺序逐个建
    assert all(state is True for state in conn.states.values()) and conn.closed  # 关连接 = 释放 advisory lock
    messages = [message for _, message in logs]
    assert any('开始创建' in m for m in messages) and any('创建完成,用时' in m for m in messages)
    # 建好就记为可用,马上生效(不查库)
    for name in NAMES:
        assert await online_index.index_ready(name) is True


@pytest.mark.asyncio
async def test_valid_index_is_skipped(monkeypatch, logs):
    conn = FakeConn(state=True)
    use(monkeypatch, conn)
    await online_index.ensure_indexes(start_delay=0)
    assert creates(conn) == [] and conn.closed
    assert any('已存在且有效,跳过' in message for _, message in logs)
    for name in NAMES:
        assert await online_index.index_ready(name) is True


@pytest.mark.asyncio
async def test_invalid_index_is_dropped_and_rebuilt(monkeypatch, logs):
    conn = FakeConn(state=False)
    use(monkeypatch, conn)
    await online_index.ensure_indexes(start_delay=0)
    for name, ddl in online_index.INDEXES:
        assert conn.executed.index(f'DROP INDEX CONCURRENTLY IF EXISTS {name}') < conn.executed.index(ddl)
    assert all(state is True for state in conn.states.values())
    assert ('WARNING', f'在线建索引:{NAME} 上次没有建完(INVALID),先删掉再重建') in logs


@pytest.mark.asyncio
async def test_index_being_built_elsewhere_is_left_alone(monkeypatch):
    conn = FakeConn(state=False, building=True)
    use(monkeypatch, conn)
    await online_index.ensure_indexes(start_delay=0)
    assert not any(sql.startswith(('DROP', 'CREATE')) for sql in conn.executed)
    for name in NAMES:  # 还没建好:不能用(过一会儿再查库)
        assert await online_index.index_ready(name) is False


@pytest.mark.asyncio
async def test_other_replica_holds_the_lock(monkeypatch, logs):
    conn = FakeConn(lock=False)
    use(monkeypatch, conn)
    await online_index.ensure_indexes(start_delay=0)
    assert conn.executed == [] and conn.closed
    assert any('其他 master 副本正在处理' in message for _, message in logs)
    assert online_index._ready == {}  # 不知道别的副本建没建好:index_ready 自己查库


@pytest.mark.asyncio
async def test_failure_cleans_up_invalid_index_and_does_not_raise(monkeypatch, logs):
    conn = FakeConn(create_error=RuntimeError('canceling statement due to statement timeout'))
    use(monkeypatch, conn)
    await online_index.ensure_indexes(start_delay=0)
    assert creates(conn) == DDLS  # 一个失败不影响后面的
    for name, ddl in online_index.INDEXES:
        assert conn.executed.index(ddl) < conn.executed.index(f'DROP INDEX CONCURRENTLY IF EXISTS {name}')
    assert conn.executed[-1] == f'DROP INDEX CONCURRENTLY IF EXISTS {NAMES[-1]}'
    assert all(state is None for state in conn.states.values())
    assert any(level == 'WARNING' and '创建失败' in message and '下次启动再试' in message for level, message in logs)
    assert conn.closed
    for name in NAMES:
        assert await online_index.index_ready(name) is False


@pytest.mark.asyncio
async def test_connection_failure_is_only_logged(monkeypatch, logs):
    use(monkeypatch, OSError('connection refused'))
    await online_index.ensure_indexes(start_delay=0)
    assert any(level == 'WARNING' and '连接数据库失败' in message for level, message in logs)


@pytest.mark.asyncio
async def test_cancel_on_shutdown_closes_connection(monkeypatch, logs):
    conn = FakeConn(create_delay=10)
    use(monkeypatch, conn)
    task = asyncio.create_task(online_index.ensure_indexes(start_delay=0))
    for _ in range(20):
        await asyncio.sleep(0)
    assert creates(conn)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert conn.closed and any('master 正在关闭' in message for _, message in logs)


@pytest.mark.asyncio
async def test_waits_before_starting(monkeypatch):
    """启动后先等一会儿,不和建表、加载配置、agent 重连抢资源"""
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    conn = FakeConn(state=True)
    use(monkeypatch, conn)
    monkeypatch.setattr(online_index.asyncio, 'sleep', fake_sleep)
    await online_index.ensure_indexes()
    assert slept == [online_index.START_DELAY]


# ---- index_ready:查询写法离开某个索引反而更慢时,先确认它可用(带缓存,不是每次请求都查库) ----
class FakeDB:
    def __init__(self):
        self.value = True
        self.calls = []

    async def pg_fetchval(self, sql, *params):
        self.calls.append((sql, params))
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


@pytest.fixture
def fake_db(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(online_index.db, 'pg_fetchval', fake.pg_fetchval)
    return fake


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(online_index, '_clock', lambda: now[0])
    return now


@pytest.mark.asyncio
@pytest.mark.parametrize('indisvalid,ready', [(True, True), (False, False), (None, False)])
async def test_index_ready_checks_pg_index(fake_db, clock, indisvalid, ready):
    """有效才能用:正在 CONCURRENTLY 创建 / 上次没建完(INVALID)、不存在(查不到行)都不能用"""
    fake_db.value = indisvalid
    assert await online_index.index_ready('idx_pod_alert_name_env') is ready
    assert fake_db.calls == [('SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass($1)',
                              ('idx_pod_alert_name_env',))]


@pytest.mark.asyncio
async def test_index_ready_is_cached_for_ttl(fake_db, clock):
    fake_db.value = False  # 还在建
    assert await online_index.index_ready(NAME) is False
    clock[0] += online_index.READY_TTL - 1
    fake_db.value = True  # 建好了(例如别的副本建的)
    assert await online_index.index_ready(NAME) is False and len(fake_db.calls) == 1  # 缓存期内不查库
    clock[0] += 1
    assert await online_index.index_ready(NAME) is True and len(fake_db.calls) == 2
    clock[0] += online_index.READY_TTL - 1
    fake_db.value = None  # 被手动删掉:下一次查库时才知道
    assert await online_index.index_ready(NAME) is True and len(fake_db.calls) == 2
    clock[0] += 1
    assert await online_index.index_ready(NAME) is False and len(fake_db.calls) == 3
    fake_db.value = True
    assert await online_index.index_ready('idx_pod_alert_name_env') is True  # 各个索引分开缓存
    assert len(fake_db.calls) == 4


@pytest.mark.asyncio
async def test_index_ready_error_counts_as_not_ready_and_is_not_cached(fake_db, clock, logs):
    fake_db.value = OSError('connection refused')
    assert await online_index.index_ready(NAME) is False
    assert any(level == 'WARNING' and '本次按不可用处理' in message for level, message in logs)
    fake_db.value = True
    assert await online_index.index_ready(NAME) is True  # 失败不缓存:下次请求马上再查
    assert len(fake_db.calls) == 2


@pytest.mark.asyncio
async def test_index_is_not_ready_while_this_replica_builds_it(monkeypatch, fake_db, clock):
    conn = FakeConn(create_delay=10)
    use(monkeypatch, conn)
    task = asyncio.create_task(online_index.ensure_indexes(start_delay=0))
    for _ in range(20):
        await asyncio.sleep(0)
    assert creates(conn) == DDLS[:1]
    assert await online_index.index_ready(NAME) is False and fake_db.calls == []  # 正在建:直接不可用,不查库
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
