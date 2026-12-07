"""节点均衡「一次执行」的按集群互斥:同一集群同一时间只允许一个迁移在执行。

为什么要互斥:迁移由前端逐批调用 POST /api/load-balance/execute 推进(一批转发给 agent,最多等 300 秒),
批次之间前端每 5 秒调 POST /api/load-balance/check-pods 等新 Pod Ready。agent 在一批开始时把全部节点设为
不可调度,逐个放开目标节点迁移,最后恢复。两批在 agent 上重叠时,后开始的那批读到的「原本可调度的节点」
已经是被前一批设成不可调度之后的状态,结束时不会恢复,节点一直不可调度;两个执行循环(两个用户、两个标签页)
交替执行一批一批地穿插,同样会互相打乱。agent 那边另有进程内的锁和节点标记,这里是主要防线。

按集群记两样东西:
  - 执行会话 {run_id, user, started_at, last_seen}:前端点一次「执行」生成一个 run_id,这次执行的各批和批次之间的
    check-pods 都带上它。会话有效期间,别的 run_id(别的用户、别的标签页)开始执行一律拒绝;最后活动超过
    RUN_IDLE_TIMEOUT 秒视为已结束(页面崩溃、断网时不会一直占着集群),前端结束时调 /api/load-balance/end 立即释放。
    会话绑定开始它的账号:同一个 run_id 换了账号也不算同一个会话。
  - 批次进行中:一批正在 agent 上执行时,任何人(包括同一个会话)都不能再开始一批;不带 run_id 的旧用法
    (直接调接口)同样受它和会话的约束,只是不建立会话。

所有方法都是同步的,只在 event loop 线程里调用:handler 里「检查 + 占用」在 begin_batch 里一次完成,中间没有 await,
两个请求同时到达也只有一个能占用,不需要锁。状态只在本进程内存里:agent 只连一个 master,执行请求都经它转发。
时间可注入(monotonic 判断过期、now 记开始时间),方便单测。
"""

import time
from dataclasses import dataclass
from datetime import datetime

from loguru import logger

# 会话最后一次活动(执行一批、批次结束、check-pods)之后这么多秒没有新的活动,视为这次执行已经结束。
# 前端批次之间每 5 秒调一次 check-pods,正常执行时远不会到;一批正在 agent 上执行时会话不会过期(见 _state)
RUN_IDLE_TIMEOUT = 120
# run_id 由前端随机生成(24 位十六进制);只是标识,过长的截断,不报错
MAX_RUN_ID = 128


def _norm_run_id(value):
    """只认非空字符串(去掉首尾空白),其他(没带、null、数字)都当作没带"""
    if not isinstance(value, str):
        return ''
    return value.strip()[:MAX_RUN_ID]


@dataclass
class _Run:
    run_id: str
    user: str
    started_at: datetime  # 本地时间,给页面显示「几点开始的」
    last_seen: float  # 单调时钟,判断过期用


@dataclass
class _EnvState:
    run: _Run | None = None
    batch_running: bool = False


@dataclass(frozen=True)
class Busy:
    """begin_batch 被拒绝:这个集群上别的迁移还在执行"""
    user: str | None  # 正在执行的那次迁移是谁开始的;只有一批在执行、没有会话(旧用法 / 已结束会话)时为 None
    started_at: datetime | None
    batch_running: bool  # 是否有一批正在 agent 上执行
    message: str  # 给页面显示的中文说明


def _owns(run, run_id, user):
    """run_id(和账号)是不是这个会话的;user 为 None 时不比账号"""
    return bool(run_id) and run.run_id == run_id and (user is None or run.user == user)


class RunRegistry:
    def __init__(self, idle_timeout=RUN_IDLE_TIMEOUT, monotonic=time.monotonic, now=datetime.now):
        self.idle_timeout = idle_timeout
        self._monotonic = monotonic
        self._now = now
        self._envs: dict[str, _EnvState] = {}

    def _state(self, env):
        """这个集群的状态,过期的会话顺手清掉;什么都没有时返回 None(不留空记录)。

        批次进行中时会话一定有效:这时的会话只可能是发起这一批的那个(begin_batch 只在没有别的有效会话时放行,
        旧用法放行时没有会话),而一批最多等 300 秒,可能超过空闲时限,不能在执行中途让给别人。"""
        state = self._envs.get(env)
        if state is None:
            return None
        run = state.run
        if run is not None and not state.batch_running and self._monotonic() - run.last_seen > self.idle_timeout:
            logger.info(f'节点均衡:集群 {env} 上 {run.user} 的迁移已经 {self.idle_timeout} 秒没有活动,视为已结束')
            state.run = None
        if state.run is None and not state.batch_running:
            del self._envs[env]
            return None
        return state

    def _busy(self, run, batch_running):
        if run is None:
            return Busy(None, None, batch_running, '这个集群正在执行一批迁移,请稍后再试')
        started = run.started_at
        # 跨天(例如凌晨还在执行前一天开始的迁移)带上日期,免得看成今天的
        clock = started.strftime('%H:%M') if started.date() == self._now().date() else started.strftime('%m-%d %H:%M')
        user = run.user or '其他用户'
        return Busy(run.user, started, batch_running, f'{user} 于 {clock} 开始的迁移还在执行,请等它结束后再执行')

    def begin_batch(self, env, run_id, user):
        """开始执行一批:能执行返回 None(已占用),不能执行返回 Busy。

        - 这个集群有一批正在执行:拒绝(同一个会话也不行)
        - 有别的有效会话(run_id 不同,或者 run_id 相同但不是同一个账号):拒绝,带上对方的账号和开始时间
        - 否则占用 / 续用会话(新会话记开始时间),标记批次进行中,刷新最后活动时间。
          run_id 为空(直接调接口的旧用法):同样做上面两项检查,通过后只标记批次进行中,不建立会话
        成功后调用方必须在 finally 里调 end_batch。"""
        run_id = _norm_run_id(run_id)
        state = self._state(env)
        if state is None:
            state = self._envs[env] = _EnvState()
        elif state.batch_running:
            return self._busy(state.run, True)
        elif state.run is not None and not _owns(state.run, run_id, user):
            return self._busy(state.run, False)
        now = self._monotonic()
        if run_id:
            if state.run is None:
                state.run = _Run(run_id, user, self._now(), now)
                logger.info(f'节点均衡:{user} 在集群 {env} 开始执行迁移(run_id={run_id})')
            state.run.last_seen = now
        state.batch_running = True
        return None

    def end_batch(self, env, run_id):
        """一批结束(成功、失败、超时、agent 断开都要调):清除批次进行中标志;是当前会话的就刷新最后活动时间,
        批次完成后 RUN_IDLE_TIMEOUT 秒内会话仍然有效,前端随后的 check-pods 会继续刷新。"""
        state = self._envs.get(env)
        if state is None:
            return
        state.batch_running = False
        if state.run is not None and _owns(state.run, _norm_run_id(run_id), None):
            state.run.last_seen = self._monotonic()
        self._state(env)

    def touch(self, env, run_id, user=None):
        """批次之间的请求(check-pods):是这个集群当前的会话就刷新最后活动时间。已过期的会话不会因此恢复。
        返回是否刷新了。"""
        state = self._state(env)
        if state is None or state.run is None or not _owns(state.run, _norm_run_id(run_id), user):
            return False
        state.run.last_seen = self._monotonic()
        return True

    def end_run(self, env, run_id, user=None):
        """前端结束这次执行(完成、停止、离开页面):是当前会话就释放,别人马上可以开始。返回是否释放了。

        一批还在执行时只释放会话,批次进行中的标志要等那一批真正结束(end_batch)才清除。"""
        state = self._state(env)
        if state is None or state.run is None or not _owns(state.run, _norm_run_id(run_id), user):
            return False
        logger.info(f'节点均衡:{state.run.user} 在集群 {env} 的迁移已结束(run_id={state.run.run_id})')
        state.run = None
        self._state(env)
        return True

    def current(self, env):
        """这个集群正在进行的迁移:{user, started_at, batch_running}(不返回 run_id),没有返回 None。
        只有一批在执行、没有会话时 user / started_at 为 None。"""
        state = self._state(env)
        if state is None:
            return None
        run = state.run
        return {
            'user': run.user if run else None,
            'started_at': run.started_at.isoformat(timespec='seconds') if run else None,
            'batch_running': state.batch_running,
        }


# master 进程里唯一的一份(kubedoor-master.py 的节点均衡接口用)
registry = RunRegistry()
