"""load_balance/runs.py:节点均衡执行的按集群互斥(纯逻辑,假时钟,不需要数据库和 agent)。"""
import pathlib
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from load_balance import runs  # noqa: E402
from load_balance.runs import RUN_IDLE_TIMEOUT, RunRegistry  # noqa: E402

STARTED = '2026-12-07T14:03:25'
ADMIN_BUSY = 'admin 于 14:03 开始的迁移还在执行,请等它结束后再执行'
BATCH_BUSY = '这个集群正在执行一批迁移,请稍后再试'


class Clock:
    """单调时钟(判断过期)和本地时间(开始时间)一起走"""

    def __init__(self, start=datetime(2026, 12, 7, 14, 3, 25)):
        self.mono = 5000.0
        self.wall = start

    def monotonic(self):
        return self.mono

    def now(self):
        return self.wall

    def advance(self, seconds):
        self.mono += seconds
        self.wall += timedelta(seconds=seconds)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def reg(clock):
    return RunRegistry(monotonic=clock.monotonic, now=clock.now)


def finish_batch(reg, env='prod', run_id='r1', user='admin'):
    """执行完一批:会话建立并保留"""
    assert reg.begin_batch(env, run_id, user) is None
    reg.end_batch(env, run_id)


def test_idle_timeout_is_two_minutes():
    assert RUN_IDLE_TIMEOUT == 120 and RunRegistry().idle_timeout == 120


def test_first_batch_opens_a_run(reg):
    assert reg.current('prod') is None
    assert reg.begin_batch('prod', 'r1', 'admin') is None
    # 不返回 run_id(只有发起执行的页面知道,别人拿不到就结束不了这次执行)
    assert reg.current('prod') == {'user': 'admin', 'started_at': STARTED, 'batch_running': True}


@pytest.mark.parametrize('run_id,user', [('r1', 'admin'), ('r2', 'bob'), ('', 'bob'), (None, 'admin')])
def test_running_batch_rejects_everyone_including_its_own_run(reg, run_id, user):
    reg.begin_batch('prod', 'r1', 'admin')
    busy = reg.begin_batch('prod', run_id, user)
    assert busy is not None and busy.batch_running
    assert (busy.user, busy.started_at) == ('admin', datetime(2026, 12, 7, 14, 3, 25))
    assert busy.message == ADMIN_BUSY
    assert reg.current('prod') == {'user': 'admin', 'started_at': STARTED, 'batch_running': True}


def test_run_holds_cluster_between_batches_and_same_run_continues(reg, clock):
    reg.begin_batch('prod', 'r1', 'admin')
    clock.advance(30)
    reg.end_batch('prod', 'r1')
    # 一批结束后会话还在:前端在等 Pod Ready,别人插不进来
    assert reg.current('prod') == {'user': 'admin', 'started_at': STARTED, 'batch_running': False}
    busy = reg.begin_batch('prod', 'r2', 'bob')
    assert busy.message == ADMIN_BUSY and busy.batch_running is False
    clock.advance(60)
    assert reg.begin_batch('prod', 'r1', 'admin') is None  # 同一次执行的下一批
    assert reg.current('prod') == {'user': 'admin', 'started_at': STARTED, 'batch_running': True}  # 开始时间不变


def test_run_expires_after_idle_timeout_then_others_can_start(reg, clock):
    finish_batch(reg)
    clock.advance(RUN_IDLE_TIMEOUT)
    assert reg.begin_batch('prod', 'r2', 'bob').user == 'admin'  # 刚好 120 秒还算有效
    clock.advance(1)
    assert reg.current('prod') is None  # 过期的视为没有
    assert reg.begin_batch('prod', 'r2', 'bob') is None
    assert reg.current('prod') == {'user': 'bob', 'started_at': '2026-12-07T14:05:26', 'batch_running': True}
    reg.end_batch('prod', 'r2')
    # 原来那次执行回来了(页面卡住后恢复):集群已经由 bob 接手,它的下一批被拒绝
    assert reg.begin_batch('prod', 'r1', 'admin').message == 'bob 于 14:05 开始的迁移还在执行,请等它结束后再执行'


def test_run_does_not_expire_while_its_batch_is_running(reg, clock):
    reg.begin_batch('prod', 'r1', 'admin')
    clock.advance(299)  # 一批最多等 300 秒,比空闲时限长
    busy = reg.begin_batch('prod', 'r2', 'bob')
    assert busy.user == 'admin' and busy.batch_running
    assert reg.current('prod')['user'] == 'admin'
    reg.end_batch('prod', 'r1')
    clock.advance(RUN_IDLE_TIMEOUT)  # 批次结束时刷新了最后活动时间:之后 120 秒内会话仍然有效
    assert reg.begin_batch('prod', 'r2', 'bob').user == 'admin'
    clock.advance(1)
    assert reg.begin_batch('prod', 'r2', 'bob') is None


def test_touch_keeps_run_alive_while_waiting_for_pods(reg, clock):
    finish_batch(reg)
    for _ in range(6):  # 等 Pod Ready 等了 10 分钟,其间一直有 check-pods
        clock.advance(100)
        assert reg.touch('prod', 'r1', 'admin') is True
    assert reg.begin_batch('prod', 'r2', 'bob').user == 'admin'
    # 别的 run_id、同一个 run_id 换了账号、没带 run_id、别的集群:都不刷新
    assert reg.touch('prod', 'r2', 'admin') is False
    assert reg.touch('prod', 'r1', 'bob') is False
    assert reg.touch('prod', None) is False
    assert reg.touch('test', 'r1', 'admin') is False
    clock.advance(RUN_IDLE_TIMEOUT + 1)
    assert reg.touch('prod', 'r1', 'admin') is False  # 已经过期的会话不会因此恢复
    assert reg.current('prod') is None


def test_call_without_run_id_only_marks_the_batch(reg):
    """直接调接口的旧用法:不建立会话,这一批结束后马上可以由别人执行"""
    assert reg.begin_batch('prod', None, 'admin') is None
    assert reg.current('prod') == {'user': None, 'started_at': None, 'batch_running': True}
    busy = reg.begin_batch('prod', 'r1', 'bob')
    assert (busy.user, busy.started_at, busy.batch_running) == (None, None, True)
    assert busy.message == BATCH_BUSY
    assert reg.begin_batch('prod', '', 'bob').message == BATCH_BUSY
    reg.end_batch('prod', None)
    assert reg.current('prod') is None
    assert reg.begin_batch('prod', 'r1', 'bob') is None


def test_call_without_run_id_is_rejected_while_a_run_is_active(reg):
    finish_batch(reg)
    busy = reg.begin_batch('prod', '', 'admin')  # 发起执行的账号自己直接调接口也不行
    assert busy.message == ADMIN_BUSY and busy.batch_running is False
    assert reg.current('prod') == {'user': 'admin', 'started_at': STARTED, 'batch_running': False}


def test_end_run_releases_only_its_own_run(reg):
    finish_batch(reg)
    assert reg.end_run('prod', 'r2', 'admin') is False
    assert reg.end_run('prod', 'r1', 'bob') is False  # 同一个 run_id 换了账号不算
    assert reg.end_run('prod', None, 'admin') is False
    assert reg.end_run('test', 'r1', 'admin') is False
    assert reg.current('prod')['user'] == 'admin'
    assert reg.end_run('prod', 'r1', 'admin') is True
    assert reg.current('prod') is None
    assert reg.begin_batch('prod', 'r2', 'bob') is None  # 结束后别人马上可以开始
    assert reg.end_run('prod', 'r1', 'admin') is False  # 已经结束的再结束一次:不影响别人
    assert reg.current('prod')['user'] == 'bob'


def test_end_run_during_a_batch_keeps_cluster_busy_until_the_batch_ends(reg):
    reg.begin_batch('prod', 'r1', 'admin')
    assert reg.end_run('prod', 'r1', 'admin') is True  # 点了停止,但这一批还在 agent 上执行
    assert reg.current('prod') == {'user': None, 'started_at': None, 'batch_running': True}
    assert reg.begin_batch('prod', 'r2', 'bob').message == BATCH_BUSY
    assert reg.begin_batch('prod', 'r1', 'admin').message == BATCH_BUSY
    reg.end_batch('prod', 'r1')
    assert reg.current('prod') is None  # 会话已经释放,批次结束时不会再建出来
    assert reg.begin_batch('prod', 'r2', 'bob') is None


def test_same_run_id_from_another_account_is_another_run(reg):
    finish_batch(reg)
    busy = reg.begin_batch('prod', 'r1', 'bob')
    assert busy is not None and busy.user == 'admin' and busy.message == ADMIN_BUSY


def test_clusters_are_independent(reg):
    reg.begin_batch('prod', 'r1', 'admin')
    assert reg.begin_batch('test', 'r1', 'bob') is None
    assert reg.current('prod')['user'] == 'admin' and reg.current('test')['user'] == 'bob'
    reg.end_batch('test', 'r1')
    assert reg.current('prod')['batch_running'] is True and reg.current('test')['batch_running'] is False


def test_end_batch_of_unknown_cluster_is_harmless(reg):
    reg.end_batch('prod', 'r1')
    assert reg.current('prod') is None


def test_message_shows_date_when_run_started_on_another_day():
    clock = Clock(datetime(2026, 12, 6, 23, 58, 0))
    reg = RunRegistry(monotonic=clock.monotonic, now=clock.now)
    reg.begin_batch('prod', 'r1', 'admin')
    clock.advance(180)  # 这一批执行时过了零点
    assert reg.begin_batch('prod', 'r2', 'bob').message == 'admin 于 12-06 23:58 开始的迁移还在执行,请等它结束后再执行'
    assert reg.current('prod')['started_at'] == '2026-12-06T23:58:00'


@pytest.mark.parametrize('value,expected', [
    ('abc', 'abc'), ('  abc \n', 'abc'), ('', ''), ('   ', ''), (None, ''), (123, ''), (['abc'], ''),
    ('x' * 300, 'x' * runs.MAX_RUN_ID),
])
def test_run_id_normalization(value, expected):
    assert runs._norm_run_id(value) == expected


def test_run_id_with_whitespace_is_the_same_run(reg):
    finish_batch(reg, run_id='  r1 ')
    assert reg.touch('prod', 'r1', 'admin') is True
    assert reg.begin_batch('prod', 'r1', 'admin') is None


def test_nothing_left_behind_after_runs_end(reg, clock):
    finish_batch(reg)
    reg.end_run('prod', 'r1', 'admin')
    reg.begin_batch('test', None, 'admin')
    reg.end_batch('test', None)
    finish_batch(reg, env='dev')
    clock.advance(RUN_IDLE_TIMEOUT + 1)
    assert reg.current('dev') is None
    assert reg._envs == {}
