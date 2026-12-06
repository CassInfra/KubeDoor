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


class FakeConn:
    def __init__(self, state=None, lock=True, building=False, create_error=None, create_delay=0.0):
        self.state = state  # None 不存在 / True 有效 / False INVALID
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
        assert 'pg_index' in sql and params == (NAME,)
        return None if self.state is None else {'indisvalid': self.state}

    async def execute(self, sql):
        self.executed.append(sql)
        if sql.startswith('DROP INDEX CONCURRENTLY'):
            self.state = None
        elif sql.startswith('CREATE INDEX CONCURRENTLY'):
            await asyncio.sleep(self.create_delay)
            if self.create_error:
                self.state = False  # 失败会留下 INVALID 索引
                raise self.create_error
            self.state = True

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True

    def terminate(self):
        self.closed = True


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


@pytest.mark.asyncio
async def test_creates_missing_index_on_its_own_connection(monkeypatch, logs):
    conn = FakeConn()
    use(monkeypatch, conn)
    await online_index.ensure_indexes(start_delay=0)
    assert conn.executed[:2] == ["SET statement_timeout = '2h'", 'SET lock_timeout = 0']  # 只放宽这一条连接
    assert creates(conn) == ['CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_pod_alert_end_time '
                             'ON k8s_pod_alert_days (end_time)']
    assert conn.state is True and conn.closed  # 关连接 = 释放 advisory lock
    messages = [message for _, message in logs]
    assert any('开始创建' in m for m in messages) and any('创建完成,用时' in m for m in messages)


@pytest.mark.asyncio
async def test_valid_index_is_skipped(monkeypatch, logs):
    conn = FakeConn(state=True)
    use(monkeypatch, conn)
    await online_index.ensure_indexes(start_delay=0)
    assert creates(conn) == [] and conn.closed
    assert any('已存在且有效,跳过' in message for _, message in logs)


@pytest.mark.asyncio
async def test_invalid_index_is_dropped_and_rebuilt(monkeypatch, logs):
    conn = FakeConn(state=False)
    use(monkeypatch, conn)
    await online_index.ensure_indexes(start_delay=0)
    drop = conn.executed.index(f'DROP INDEX CONCURRENTLY IF EXISTS {NAME}')
    assert drop < conn.executed.index(creates(conn)[0]) and conn.state is True
    assert ('WARNING', f'在线建索引:{NAME} 上次没有建完(INVALID),先删掉再重建') in logs


@pytest.mark.asyncio
async def test_index_being_built_elsewhere_is_left_alone(monkeypatch):
    conn = FakeConn(state=False, building=True)
    use(monkeypatch, conn)
    await online_index.ensure_indexes(start_delay=0)
    assert not any(sql.startswith(('DROP', 'CREATE')) for sql in conn.executed)


@pytest.mark.asyncio
async def test_other_replica_holds_the_lock(monkeypatch, logs):
    conn = FakeConn(lock=False)
    use(monkeypatch, conn)
    await online_index.ensure_indexes(start_delay=0)
    assert conn.executed == [] and conn.closed
    assert any('其他 master 副本正在处理' in message for _, message in logs)


@pytest.mark.asyncio
async def test_failure_cleans_up_invalid_index_and_does_not_raise(monkeypatch, logs):
    conn = FakeConn(create_error=RuntimeError('canceling statement due to statement timeout'))
    use(monkeypatch, conn)
    await online_index.ensure_indexes(start_delay=0)
    assert conn.executed[-1] == f'DROP INDEX CONCURRENTLY IF EXISTS {NAME}' and conn.state is None
    assert any(level == 'WARNING' and '创建失败' in message and '下次启动再试' in message for level, message in logs)
    assert conn.closed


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
