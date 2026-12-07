"""kubedoor-master.py 的节点均衡接口:执行的按集群互斥(execute / check-pods / end / status)。

和 test_http_forward.py 一样直接从源码里取出这几个 handler 执行(不加载整个 kubedoor-master.py,本地没装云镜像 SDK
也能跑);执行会话用真实的 load_balance/runs.py(假时钟),agent 是记下消息、按需回包的假连接。
"""

import ast
import asyncio
import json
import pathlib
import sys
import time
import types
import uuid
from datetime import datetime, timedelta
from types import MappingProxyType

import pytest
from aiohttp import web
from loguru import logger

MASTER_ROOT = pathlib.Path(__file__).resolve().parent.parent
MASTER_PATH = MASTER_ROOT / 'kubedoor-master.py'
sys.path.insert(0, str(MASTER_ROOT))

from auth.context import principal_of  # noqa: E402
from auth.principal import Principal  # noqa: E402
from load_balance.runs import RUN_IDLE_TIMEOUT, RunRegistry  # noqa: E402

HANDLERS = ('lb_get_status_handler', 'lb_execute_handler', 'lb_check_pods_handler', 'lb_end_handler')
ADMIN_BUSY = 'admin 于 14:03 开始的迁移还在执行,请等它结束后再执行'
DONE = {'success': 1, 'failed': 0, 'total': 1}


class Clock:
    def __init__(self):
        self.mono = 5000.0
        self.wall = datetime(2026, 12, 7, 14, 3, 25)

    def monotonic(self):
        return self.mono

    def now(self):
        return self.wall

    def advance(self, seconds):
        self.mono += seconds
        self.wall += timedelta(seconds=seconds)


class FakeService:
    """LoadBalanceService 里 handler 用到的部分,记下调用"""

    def __init__(self):
        self.config = {'exclude_nodes': ['node-x']}
        self.calls = []

    def get_status(self):
        return {'status': 'idle', 'enabled': False, 'last_check_time': None,
                'has_pending_plan': False, 'pending_migrations_count': 0}

    def log_execute_start(self, count):
        self.calls.append(('start', count))

    def log_execute_done(self, result):
        self.calls.append(('done', result))

    def clear_pending_plan(self):
        self.calls.append(('clear',))


class Agent:
    """假 agent:记下 master 发来的包。auto 时在下一轮事件循环回包(和真实的网络往返一样晚于 send 返回),
    否则等测试调 respond"""

    def __init__(self, client):
        self.client = client
        self.sent = []
        self.auto = True
        self.send_error = None
        self.replies = {'/api/load-balance/execute': {'success': True, 'data': DONE},
                        '/api/load-balance/check-pods': {'success': True, 'data': [{'pod_name': 'a-new', 'ready': True}]}}

    async def send_json(self, message):
        if self.send_error:
            raise self.send_error
        self.sent.append(message)
        if self.auto:
            asyncio.get_running_loop().call_soon(self.respond, message['request_id'], self.replies[message['path']])

    def respond(self, request_id, reply):
        self.client['response_queue'][request_id] = reply
        self.client['response_events'][request_id].set()


class Request(dict):
    """handler 用到的最小请求对象:principal 放在 dict 里(principal_of 按 Mapping 取),query、json()"""

    def __init__(self, query=None, body=None, raw=None, user='admin', role='admin', clusters=None):
        super().__init__(principal=Principal(user, role, user_id=1, clusters=MappingProxyType(clusters or {})))
        self.query = query or {}
        self._body, self._raw = body, raw

    async def json(self):
        return json.loads(self._raw) if self._raw is not None else self._body


@pytest.fixture
def master():
    parsed = ast.parse(MASTER_PATH.read_text(encoding='utf-8'))
    body = [node for node in parsed.body if isinstance(node, ast.AsyncFunctionDef) and node.name in HANDLERS]
    assert sorted(node.name for node in body) == sorted(HANDLERS)
    clock = Clock()
    client = {'online': True}
    client['ws'] = Agent(client)
    service = FakeService()
    namespace = {
        'asyncio': asyncio, 'time': time, 'uuid': uuid, 'web': web, 'logger': logger,
        'clients': {'prod': client}, 'get_lb_service': lambda: service, 'principal_of': principal_of,
        'lb_runs': RunRegistry(monotonic=clock.monotonic, now=clock.now),
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), str(MASTER_PATH), 'exec'), namespace)
    return types.SimpleNamespace(ns=namespace, clock=clock, client=client, agent=client['ws'], service=service,
                                 runs=namespace['lb_runs'])


async def call(master, handler, **kwargs):
    # 测试自己的保险:handler 卡住时直接失败,不要等满 300 秒
    response = await asyncio.wait_for(master.ns[handler](Request(**kwargs)), 10)
    return response.status, json.loads(response.body)


async def execute(master, run_id='r1', user='admin', migrations=None, env='prod'):
    body = {'migrations': [{'pod_name': 'a', 'namespace': 'ns'}] if migrations is None else migrations}
    if run_id is not None:
        body['run_id'] = run_id
    return await call(master, 'lb_execute_handler', query={'env': env}, body=body, user=user)


async def until(predicate, timeout=2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError('等待超时')
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_second_execution_is_rejected_while_a_batch_runs(master):
    master.agent.auto = False
    first = asyncio.create_task(execute(master, 'r1', 'admin'))
    await until(lambda: master.agent.sent)

    status, body = await execute(master, 'r2', 'bob', migrations=[{'pod_name': 'b'}])
    assert (status, body) == (409, {'success': False, 'error': ADMIN_BUSY})
    status, body = await execute(master, 'r1', 'admin')  # 同一次执行重复提交(双击)也不行:这一批还在执行
    assert status == 409
    assert len(master.agent.sent) == 1  # 被拒绝的没有转发给 agent
    assert master.service.calls == [('start', 1)]  # 也没有改执行状态、写操作日志

    message = master.agent.sent[0]
    assert message['path'] == '/api/load-balance/execute'
    assert message['body'] == {'migrations': [{'pod_name': 'a', 'namespace': 'ns'}], 'exclude_nodes': ['node-x']}
    master.agent.respond(message['request_id'], {'success': True, 'data': DONE})
    assert await first == (200, {'success': True, 'data': DONE})
    assert master.service.calls == [('start', 1), ('done', DONE), ('clear',)]
    assert master.client['response_events'] == {} and master.client['response_queue'] == {}
    # 这一批结束了,会话还在(前端接着等 Pod Ready)
    assert master.runs.current('prod') == {'user': 'admin', 'started_at': '2026-12-07T14:03:25', 'batch_running': False}


@pytest.mark.asyncio
async def test_concurrent_requests_only_one_takes_the_cluster(master):
    """两个请求同时到达(两个标签页同时点执行):检查和占用之间没有 await,只有一个能转发给 agent"""
    master.agent.auto = False
    results = asyncio.gather(execute(master, 'r1', 'admin'), execute(master, 'r2', 'bob'))
    await until(lambda: master.agent.sent)
    await asyncio.sleep(0.05)
    assert len(master.agent.sent) == 1
    master.agent.respond(master.agent.sent[0]['request_id'], {'success': True, 'data': DONE})
    statuses = sorted(status for status, _ in await results)
    assert statuses == [200, 409]


@pytest.mark.asyncio
async def test_batches_of_one_run_continue_and_others_wait_for_end(master):
    assert (await execute(master, 'r1', 'admin'))[0] == 200
    status, body = await execute(master, 'r2', 'bob')
    assert (status, body['error']) == (409, ADMIN_BUSY)  # 批次之间别人插不进来
    assert (await execute(master, 'r1', 'admin'))[0] == 200  # 同一次执行的下一批

    status, body = await call(master, 'lb_end_handler', query={'env': 'prod'}, body={'run_id': 'r1'})
    assert (status, body) == (200, {'success': True})
    assert master.runs.current('prod') is None
    assert (await execute(master, 'r2', 'bob'))[0] == 200


def timeout_asyncio():
    async def wait_for(awaitable, timeout):
        assert timeout == 300
        awaitable.close()
        raise asyncio.TimeoutError
    return types.SimpleNamespace(Event=asyncio.Event, wait_for=wait_for, TimeoutError=asyncio.TimeoutError)


@pytest.mark.asyncio
@pytest.mark.parametrize('case,expected', [
    ('agent_failed', (500, {'success': False, 'error': 'drain 失败'})),
    # agent 进程内的互斥拒绝(没有碰节点):原样回 409,页面按「这一批没有执行」处理
    ('agent_busy', (409, {'success': False, 'status': 409, 'error': '另一批迁移正在执行,请稍后再试'})),
    ('send_error', (500, {'success': False, 'error': 'Cannot write to closing transport'})),
    ('timeout', (504, {'error': 'Agent响应超时'})),
    ('disconnect', (500, {'success': False, 'error': '与 agent 的连接已断开,请求未完成'})),
])
async def test_failed_batch_releases_the_cluster(master, case, expected):
    if case == 'agent_failed':
        master.agent.replies['/api/load-balance/execute'] = {'success': False, 'error': 'drain 失败'}
        result = await execute(master)
    elif case == 'agent_busy':
        master.agent.replies['/api/load-balance/execute'] = {
            'success': False, 'status': 409, 'error': '另一批迁移正在执行,请稍后再试'}
        result = await execute(master)
    elif case == 'send_error':
        master.agent.send_error = ConnectionResetError('Cannot write to closing transport')
        result = await execute(master)
    elif case == 'timeout':
        master.ns['asyncio'] = timeout_asyncio()
        result = await execute(master)
    else:
        # agent 断线:fail_pending_requests 给等待中的请求放一个失败回包并唤醒(先注册再发送,才找得到它)
        master.agent.auto = False
        task = asyncio.create_task(execute(master))
        await until(lambda: master.agent.sent)
        request_id = master.agent.sent[0]['request_id']
        assert request_id in master.client['response_events']
        master.agent.respond(request_id, {'success': False, 'error': '与 agent 的连接已断开,请求未完成'})
        result = await task
    assert result == expected
    assert master.client['response_events'] == {} and master.client['response_queue'] == {}
    # 批次标志已经清除;会话保留,同一次执行可以重试下一批,别人仍要等
    assert master.runs.current('prod') == {'user': 'admin', 'started_at': '2026-12-07T14:03:25', 'batch_running': False}
    master.ns['asyncio'] = asyncio
    master.agent.auto = True
    master.agent.send_error = None
    master.agent.replies['/api/load-balance/execute'] = {'success': True, 'data': DONE}
    assert (await execute(master, 'r2', 'bob'))[0] == 409
    assert (await execute(master, 'r1', 'admin'))[0] == 200


@pytest.mark.asyncio
async def test_request_id_is_registered_before_sending(master):
    """agent 回包可能早于 send 返回:先注册等待再发送,回包不会被丢掉(以前要白等 300 秒)"""
    async def send_and_reply_immediately(message):
        master.agent.sent.append(message)
        master.agent.respond(message['request_id'], {'success': True, 'data': DONE})

    master.agent.send_json = send_and_reply_immediately
    assert await execute(master) == (200, {'success': True, 'data': DONE})
    assert uuid.UUID(master.agent.sent[0]['request_id']).version == 4


@pytest.mark.asyncio
async def test_execution_without_run_id_only_holds_its_own_batch(master):
    master.agent.auto = False
    task = asyncio.create_task(execute(master, run_id=None, user='admin'))
    await until(lambda: master.agent.sent)
    status, body = await execute(master, 'r2', 'bob')
    assert (status, body) == (409, {'success': False, 'error': '这个集群正在执行一批迁移,请稍后再试'})
    master.agent.respond(master.agent.sent[0]['request_id'], {'success': True, 'data': DONE})
    assert (await task)[0] == 200
    assert master.runs.current('prod') is None  # 旧用法不建立会话
    master.agent.auto = True
    assert (await execute(master, 'r2', 'bob'))[0] == 200


@pytest.mark.asyncio
async def test_rejected_before_taking_the_cluster(master):
    status, body = await execute(master, migrations=[])
    assert (status, body) == (400, {'error': '迁移列表为空'})
    status, _ = await execute(master, env='offline')
    assert status == 404
    status, body = await call(master, 'lb_execute_handler', query={'env': 'prod'}, raw='not json')
    assert status == 500 and body['success'] is False
    assert master.runs.current('prod') is None and master.agent.sent == []


@pytest.mark.asyncio
async def test_check_pods_keeps_the_run_alive(master):
    assert (await execute(master, 'r1', 'admin'))[0] == 200
    pods = [{'namespace': 'ns', 'pod_name': 'a-new'}]
    for _ in range(3):  # 第一批结束后等了 300 秒 Pod Ready
        master.clock.advance(100)
        status, body = await call(master, 'lb_check_pods_handler', query={'env': 'prod'},
                                  body={'pods': pods, 'run_id': 'r1'}, user='admin')
        assert status == 200 and body['success'] is True
    assert master.agent.sent[-1]['body'] == {'pods': pods}  # 转发给 agent 的内容不变,不带 run_id
    assert (await execute(master, 'r2', 'bob'))[0] == 409

    # 不带 run_id、别人的账号带同一个 run_id:都不算这次执行的活动
    master.clock.advance(100)
    await call(master, 'lb_check_pods_handler', query={'env': 'prod'}, body={'pods': pods})
    await call(master, 'lb_check_pods_handler', query={'env': 'prod'}, body={'pods': pods, 'run_id': 'r1'},
               user='bob', role='rw')
    master.clock.advance(RUN_IDLE_TIMEOUT - 100 + 1)
    assert (await execute(master, 'r2', 'bob'))[0] == 200


@pytest.mark.asyncio
async def test_end_always_succeeds_and_releases_only_own_run(master):
    assert (await execute(master, 'r1', 'admin'))[0] == 200
    status, body = await call(master, 'lb_end_handler', query={})
    assert (status, body) == (400, {'error': '缺少 env 参数'})
    for kwargs in ({'body': {'run_id': 'other'}}, {'body': {'run_id': 'r1'}, 'user': 'bob', 'role': 'rw'},
                   {'raw': ''}, {'raw': '[1]'}, {'body': {'run_id': 7}}):
        status, body = await call(master, 'lb_end_handler', query={'env': 'prod'}, **kwargs)
        assert (status, body) == (200, {'success': True})  # 对不上也不报错
        assert master.runs.current('prod')['user'] == 'admin'  # 但不影响这次执行
    status, body = await call(master, 'lb_end_handler', query={'env': 'prod'}, body={'run_id': 'r1'})
    assert (status, body) == (200, {'success': True})
    assert master.runs.current('prod') is None


@pytest.mark.asyncio
async def test_end_during_a_batch_waits_for_that_batch(master):
    """点了停止 / 离开页面时这一批还在执行:会话释放,但这一批结束前别人仍然不能开始"""
    master.agent.auto = False
    task = asyncio.create_task(execute(master, 'r1', 'admin'))
    await until(lambda: master.agent.sent)
    await call(master, 'lb_end_handler', query={'env': 'prod'}, body={'run_id': 'r1'})
    status, body = await execute(master, 'r2', 'bob')
    assert (status, body['error']) == (409, '这个集群正在执行一批迁移,请稍后再试')
    master.agent.respond(master.agent.sent[0]['request_id'], {'success': True, 'data': DONE})
    assert (await task)[0] == 200
    master.agent.auto = True
    assert (await execute(master, 'r2', 'bob'))[0] == 200


@pytest.mark.asyncio
async def test_status_reports_the_run_only_when_env_given(master):
    status, body = await call(master, 'lb_get_status_handler')
    assert status == 200 and body == {'success': True, 'data': master.service.get_status()}  # 不带 env:格式不变
    status, body = await call(master, 'lb_get_status_handler', query={'env': 'prod'})
    assert body['data'] == {**master.service.get_status(), 'run': None}

    master.agent.auto = False
    task = asyncio.create_task(execute(master, 'r1', 'admin'))
    await until(lambda: master.agent.sent)
    run = {'user': 'admin', 'started_at': '2026-12-07T14:03:25', 'batch_running': True}
    status, body = await call(master, 'lb_get_status_handler', query={'env': 'prod'}, user='bob', role='read')
    assert body['data']['run'] == run and 'run_id' not in body['data']['run']
    # 这个接口只要求全局只读:对这个集群没有读权限的看不到谁在迁移
    status, body = await call(master, 'lb_get_status_handler', query={'env': 'prod'},
                              user='eve', role='read', clusters={'prod': 'none'})
    assert status == 200 and body['data']['run'] is None

    master.agent.respond(master.agent.sent[0]['request_id'], {'success': True, 'data': DONE})
    await task
    status, body = await call(master, 'lb_get_status_handler', query={'env': 'prod'})
    assert body['data']['run'] == {**run, 'batch_running': False}
