import asyncio
import base64
import copy
import errno
import json
import re
import ssl
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from yarl import URL
from unittest.mock import AsyncMock
from urllib.parse import quote

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import kubedoor_setup.runner as module
from kubedoor_setup.config import default_private, ensure_secrets
from kubedoor_setup.errors import SetupError
from kubedoor_setup.kubernetes import OWNER, resource_path
from kubedoor_setup.repository import new_state
from kubedoor_setup.runner import InstallRunner, SERVICES, ServiceCheckError, pod_summary, probe_write

ID = '5e4eaf75-3c7c-47ba-a181-cff711e73594'


def deployment(name):
    return {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': name, 'namespace': 'kubedoor', 'annotations': {OWNER: ID}},
            'spec': {'replicas': 1, 'selector': {'matchLabels': {'app': name}},
                     'template': {'metadata': {'annotations': {'checksum/config': 'new-config', OWNER: ID}},
                                  'spec': {'containers': [{'name': name, 'image': 'example/image:version'}]}}}}


def ready(obj):
    obj = copy.deepcopy(obj)
    obj['metadata'].update(resourceVersion='5', generation=2)
    obj['status'] = {'observedGeneration': 2, 'replicas': 1, 'updatedReplicas': 1, 'readyReplicas': 1, 'availableReplicas': 1}
    return obj


class MemoryRepo:
    def __init__(self, components=None):
        self.lock = asyncio.Lock()
        self.state = new_state(ID, 'kubedoor')
        self.state['phase'] = 'running'
        self.history = []
        self.private = ensure_secrets(default_private())
        self.private['config']['public_url'] = 'https://kd.example.com'
        if components:
            self.private['config']['components'].update(components)

    async def load(self):
        return copy.deepcopy(self.state)

    async def save(self, state):
        self.state = copy.deepcopy(state)
        self.history.append(copy.deepcopy(state))
        return state

    async def load_private(self, state=None):
        return copy.deepcopy(self.private)


class FakeKubernetes:
    namespace = 'kubedoor'

    def __init__(self, existing=()):
        self.objects = {resource_path(obj): ready(obj) if obj['kind'] == 'Deployment' else copy.deepcopy(obj) for obj in existing}
        self.created = []
        self.replaced = []

    async def get(self, obj):
        return copy.deepcopy(self.objects.get(resource_path(obj)))

    async def request(self, method, path, **kwargs):
        if path == '/version':
            return {'minor': '30'}
        assert kwargs.get('params') == {'dryRun': 'All'}
        return copy.deepcopy(kwargs['body'])

    async def create(self, obj):
        self.created.append(copy.deepcopy(obj))
        self.objects[resource_path(obj)] = ready(obj) if obj['kind'] == 'Deployment' else copy.deepcopy(obj)
        return obj

    async def replace(self, obj):
        self.replaced.append(copy.deepcopy(obj))
        self.objects[resource_path(obj)] = ready(obj) if obj['kind'] == 'Deployment' else copy.deepcopy(obj)
        return obj

    async def list(self, path, params=None):
        return []


class ObservedRunner(InstallRunner):
    def __init__(self, repo, k8s, bad_service=None):
        super().__init__(repo, k8s)
        self.bad_service = bad_service
        self.health_timeout = 0
        self.timeout = .1
        self.poll_interval = 0
        self.finalized = False
        self.verified = False
        # 写通用配置的次数（控制服务就绪后、健康检查之前）
        self.settings_saved = 0

    async def save_general_settings(self):
        self.settings_saved += 1

    async def service_health(self, sid):
        if sid == self.bad_service:
            raise SetupError('Service health failed', 502)

    async def verify_endpoints(self):
        self.verified = True

    async def start_finalizer(self):
        self.finalized = True
        await self.update(phase='finalizing')


def setup_probes(monkeypatch):
    for name in ('check_postgres', 'reserve_database', 'check_metrics'):
        monkeypatch.setattr(module, name, AsyncMock())
    monkeypatch.setattr(module, 'render_master', lambda *_: [deployment(name) for _, _, name in SERVICES])


@pytest.mark.asyncio
async def test_all_selected_services_required_before_finalizer(monkeypatch):
    setup_probes(monkeypatch)
    repo, k8s = MemoryRepo(), FakeKubernetes()
    runner = ObservedRunner(repo, k8s)
    await runner.run()
    assert runner.finalized and runner.verified
    assert repo.state['phase'] == 'finalizing'
    # 只有控制服务就绪时写一次通用配置；发布默认值（含 Agent 镜像）已加载
    assert runner.settings_saved == 1 and runner.defaults['IMAGE_REPO']
    assert len(repo.state['services']) == 7
    assert all(row['status'] == 'ready' for row in repo.state['services'])
    assert all(state['phase'] != 'succeeded' for state in repo.history)


@pytest.mark.asyncio
@pytest.mark.parametrize('bad_service', ['master', 'grafana', 'alarm', 'web', 'alertmanager', 'ai', 'vmalert'])
async def test_any_selected_service_failure_prevents_finalization(monkeypatch, bad_service):
    setup_probes(monkeypatch)
    repo = MemoryRepo()
    runner = ObservedRunner(repo, FakeKubernetes(), bad_service)
    await runner.run()
    assert not runner.finalized
    assert repo.state['phase'] == 'failed'
    assert runner.row(repo.state, bad_service)['status'] == 'failed'
    assert all(state['phase'] != 'succeeded' for state in repo.history)


@pytest.mark.asyncio
async def test_services_deploy_together_and_web_switches_last(monkeypatch):
    setup_probes(monkeypatch)
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    started, others = [], asyncio.Event()
    original = runner.deploy

    async def deploy(sid):
        started.append(sid)
        if sid == 'master':
            # master 还没部署完，其他服务已经开始部署：不再先等控制服务就绪
            await asyncio.wait_for(others.wait(), 1)
        elif sid != 'web':
            others.set()
        await original(sid)

    runner.deploy = deploy
    await runner.run()
    assert runner.finalized
    assert started[-1] == 'web' and set(started[:-1]) == {sid for sid, _, _ in SERVICES if sid != 'web'}


@pytest.mark.asyncio
async def test_master_failure_is_reported_while_other_services_still_get_ready(monkeypatch):
    setup_probes(monkeypatch)
    repo = MemoryRepo()
    runner = ObservedRunner(repo, FakeKubernetes(), 'master')
    await runner.run()
    assert repo.state['phase'] == 'failed' and repo.state['error'] == '控制服务未就绪，请修复后重试'
    rows = {row['id']: row['status'] for row in repo.state['services']}
    assert rows['master'] == 'failed' and rows['web'] == 'waiting'
    # 其他服务照常部署就绪，修好 master 重试时不用再等它们
    assert all(rows[sid] == 'ready' for sid in ('ai', 'alarm', 'grafana', 'vmalert', 'alertmanager'))


@pytest.mark.asyncio
async def test_unselected_services_are_skipped_without_blocking(monkeypatch):
    setup_probes(monkeypatch)
    repo = MemoryRepo({'alerting': False})
    runner = ObservedRunner(repo, FakeKubernetes())
    await runner.run()
    assert runner.finalized
    # 告警组件一起不装；Grafana 看板必装
    assert {row['id'] for row in repo.state['services'] if row['status'] == 'skipped'} == {'alarm', 'vmalert', 'alertmanager'}
    assert repo.state['selected_services'] == ['web', 'master', 'ai', 'grafana']


@pytest.mark.asyncio
async def test_older_saved_selection_still_installs_grafana(monkeypatch):
    setup_probes(monkeypatch)
    repo = MemoryRepo()
    repo.private['config']['components'] = {'grafana': False, 'vmalert': True, 'alertmanager': True}
    runner = ObservedRunner(repo, FakeKubernetes())
    await runner.run()
    assert runner.finalized
    assert all(row['status'] == 'ready' for row in repo.state['services'])


@pytest.mark.asyncio
async def test_retry_preserves_matching_workload_and_rechecks_health(monkeypatch):
    setup_probes(monkeypatch)
    repo, k8s = MemoryRepo(), FakeKubernetes([deployment(name) for _, _, name in SERVICES])
    runner = ObservedRunner(repo, k8s)
    runner.service_health = AsyncMock()
    await runner.run()
    assert runner.finalized
    assert not k8s.created and not k8s.replaced
    # 重试时工作负载没变也重新写一遍通用配置（幂等），第 3、4 步改过的地址在这时生效
    assert runner.settings_saved == 1
    for sid, _, _ in SERVICES:
        assert sum(call.args == (sid,) for call in runner.service_health.call_args_list) >= 2


@pytest.mark.asyncio
async def test_retry_restores_drifted_image_even_when_checksum_is_unchanged():
    expected = deployment('kubedoor-master')
    current = copy.deepcopy(expected)
    current['spec']['template']['spec']['containers'][0]['image'] = 'unexpected/image:old'
    repo, k8s = MemoryRepo(), FakeKubernetes([current])
    repo.state['services'] = [{'id': 'master', 'status': 'pending'}]
    runner = ObservedRunner(repo, k8s)
    runner.installation_id = ID
    runner.objects = [expected]
    await runner.deploy('master')
    assert len(k8s.replaced) == 1
    assert runner.row(repo.state, 'master')['status'] == 'ready'


@pytest.mark.asyncio
async def test_unrelated_workload_is_never_adopted():
    expected = deployment('kubedoor-master')
    old = copy.deepcopy(expected)
    old['metadata']['annotations'][OWNER] = 'another-install'
    repo, k8s = MemoryRepo(), FakeKubernetes([old])
    runner = ObservedRunner(repo, k8s)
    runner.installation_id = ID
    runner.objects = [expected]
    with pytest.raises(SetupError) as error:
        await runner.preflight()
    assert error.value.status == 409
    assert not k8s.created and not k8s.replaced


def test_service_replacement_preserves_cluster_assigned_addresses_and_nodeport():
    obj = {'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': 'web', 'namespace': 'kubedoor'},
           'spec': {'type': 'NodePort', 'ports': [{'name': 'http', 'port': 80}]}}
    old = copy.deepcopy(obj)
    old['metadata']['resourceVersion'] = '6'
    old['spec'].update(clusterIP='10.96.1.2', clusterIPs=['10.96.1.2'], ipFamilies=['IPv4'])
    old['spec']['ports'][0]['nodePort'] = 31000
    replaced = InstallRunner.for_replace(obj, old)
    assert replaced['spec']['ports'][0]['nodePort'] == 31000
    assert replaced['spec']['clusterIP'] == '10.96.1.2'
    assert replaced['metadata']['resourceVersion'] == '6'


def read_varint(raw, offset=0):
    result, shift = 0, 0
    while True:
        value = raw[offset]
        offset += 1
        result |= (value & 127) << shift
        if value < 128:
            return result, offset
        shift += 7


def message_fields(raw):
    offset, result = 0, []
    while offset < len(raw):
        tag, offset = read_varint(raw, offset)
        number, wire = tag >> 3, tag & 7
        if wire == 2:
            length, offset = read_varint(raw, offset)
            value, offset = raw[offset:offset + length], offset + length
        elif wire == 1:
            value, offset = struct.unpack('<d', raw[offset:offset + 8])[0], offset + 8
        elif wire == 0:
            value, offset = read_varint(raw, offset)
        else:
            raise AssertionError(wire)
        result.append((number, value))
    return result


def test_metrics_probe_is_snappy_prometheus_write_request_with_unique_sample():
    timestamp = 1_799_999_999_123
    compressed = probe_write(ID, timestamp)
    length, offset = read_varint(compressed)
    tag = compressed[offset]
    offset += 1
    assert tag & 3 == 0  # standard Snappy literal block
    literal = tag >> 2
    if literal >= 60:
        width = literal - 59
        literal = int.from_bytes(compressed[offset:offset + width], 'little')
        offset += width
    body = compressed[offset:]
    assert len(body) == literal + 1 == length
    request = message_fields(body)
    assert len(request) == 1 and request[0][0] == 1
    fields = message_fields(request[0][1])
    labels = {dict(message_fields(value))[1].decode(): dict(message_fields(value))[2].decode()
              for number, value in fields if number == 1}
    assert labels == {'__name__': 'kubedoor_install_probe', 'installation_id': ID}
    sample = dict(message_fields(next(value for number, value in fields if number == 2)))
    assert sample == {1: float(timestamp), 2: timestamp}


def probe_timestamp(raw):
    """从 probe_write 的请求体（Snappy 字面量块 + WriteRequest）里取出样本时间戳。"""
    _, offset = read_varint(raw)
    literal = raw[offset] >> 2
    offset += 1 + (literal - 59 if literal >= 60 else 0)
    series = message_fields(message_fields(raw[offset:])[0][1])
    return dict(message_fields(next(value for number, value in series if number == 2)))[2]


class FakeTimeSeries:
    """假的 VictoriaMetrics：记录远程写请求，查询时按需返回刚写入的检测样本。

    clock_offset：服务器时间比本机快多少秒（vector(time()) 按它返回）；
    stored：按检测样本自己的时间（带 time 参数）查询时能不能查到，模拟「数据在库里、只是按现在查不到」。
    """

    def __init__(self, write_status=204, visible_after=1, clock_offset=0, stored=False):
        self.write_status, self.visible_after = write_status, visible_after
        self.clock_offset, self.stored = clock_offset, stored
        self.writes, self.queries, self.params = [], [], []

    def app(self):
        app = web.Application()
        app.router.add_post('/api/v1/write', self.write)
        app.router.add_get('/api/v1/query', self.query)
        return app

    async def write(self, request):
        body = await request.read()
        self.writes.append({'authorization': request.headers.get('Authorization'), 'cookie': request.headers.get('Cookie'),
                            'encoding': request.headers.get('Content-Encoding'), 'timestamp': probe_timestamp(body)})
        return web.Response(status=self.write_status)

    async def query(self, request):
        self.queries.append(request.query['query'])
        self.params.append(dict(request.query))
        if request.query['query'] == 'vector(time())':
            now = time.time() + self.clock_offset
            return web.json_response({'status': 'success', 'data': {'resultType': 'vector', 'result': [{'metric': {}, 'value': [now, str(now)]}]}})
        rows = []
        found = ('time' in request.query and self.stored) or len(self.queries) >= self.visible_after
        if self.writes and found:
            rows = [{'metric': {'installation_id': ID}, 'value': [1, str(self.writes[-1]['timestamp'])]}]
        return web.json_response({'status': 'success', 'data': {'resultType': 'vector', 'result': rows}})


def metrics_runner(server, password='p@ss:w/rd'):
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    runner.config, runner.installation_id = runner.repo.private['config'], ID
    origin = f"http://monit:{quote(password, safe='')}@{server.host}:{server.port}"
    runner.config['metrics'].update(user='monit', password=password, read_url=origin, write_url=origin + '/api/v1/write')
    runner.health_timeout = 5
    return runner


def check_row(repo, name):
    return next(row for row in repo.state['checks'] if row['name'] == name)


@pytest.mark.asyncio
async def test_metrics_write_goes_straight_to_time_series_and_is_queried_back():
    tsdb = FakeTimeSeries(visible_after=2)
    async with TestServer(tsdb.app()) as server:
        runner = metrics_runner(server)
        await runner.verify_metrics()
    # 直连时序库：带第 3 步写地址里的账号密码，不带 KubeDoor 的登录 Cookie，也不经过指标网关
    assert len(tsdb.writes) == 1
    assert tsdb.writes[0]['authorization'] == aiohttp.BasicAuth('monit', 'p@ss:w/rd').encode()
    assert tsdb.writes[0]['cookie'] is None and tsdb.writes[0]['encoding'] == 'snappy'
    assert tsdb.queries == ['kubedoor_install_probe{installation_id="' + ID + '"}'] * 2
    # nocache=1：不等 VictoriaMetrics 默认隐藏的最近 30 秒
    assert all(params.get('nocache') == '1' for params in tsdb.params)
    row = check_row(runner.repo, 'write')
    assert (row['status'], row['message']) == ('success', '时序库写入及查询验证通过')
    assert any(check['name'] == 'write' and check['status'] == 'running'
               for state in runner.repo.history for check in state['checks'])


@pytest.mark.asyncio
@pytest.mark.parametrize('status, expected', [(401, '时序库拒绝写入（HTTP 401）'), (500, '时序库写入验证失败（HTTP 500）')])
async def test_metrics_write_failure_marks_write_check(status, expected):
    tsdb = FakeTimeSeries(write_status=status)
    async with TestServer(tsdb.app()) as server:
        runner = metrics_runner(server)
        with pytest.raises(SetupError, match=expected):
            await runner.verify_metrics()
    assert tsdb.queries == []
    row = check_row(runner.repo, 'write')
    assert row['status'] == 'error' and row['message'].startswith(expected)


@pytest.mark.asyncio
async def test_invisible_probe_times_out_with_clear_reason():
    tsdb = FakeTimeSeries(visible_after=10 ** 6)
    async with TestServer(tsdb.app()) as server:
        runner = metrics_runner(server)
        runner.health_timeout = 0
        with pytest.raises(SetupError, match='远程写地址和远程读地址是否指向同一个时序库'):
            await runner.verify_metrics()
    assert check_row(runner.repo, 'write')['status'] == 'error'


@pytest.mark.asyncio
@pytest.mark.parametrize('offset, word', [(180, '快'), (-180, '慢')])
async def test_invisible_probe_reports_clock_skew(offset, word):
    """时序库服务器和本集群时间差得多：写进去的数据按时序库的「现在」查不到，直接说是时间没同步"""
    tsdb = FakeTimeSeries(visible_after=10 ** 6, clock_offset=offset)
    async with TestServer(tsdb.app()) as server:
        runner = metrics_runner(server)
        runner.health_timeout = 0
        with pytest.raises(SetupError) as caught:
            await runner.verify_metrics()
    assert f'时序库服务器的时间比本集群{word}约 180 秒' in caught.value.message and 'NTP' in caught.value.message
    assert {'query': 'vector(time())', 'nocache': '1'} in tsdb.params


@pytest.mark.asyncio
async def test_probe_stored_but_not_visible_now_points_at_query_latency():
    tsdb = FakeTimeSeries(visible_after=10 ** 6, stored=True)
    async with TestServer(tsdb.app()) as server:
        runner = metrics_runner(server)
        runner.health_timeout = 0
        with pytest.raises(SetupError) as caught:
            await runner.verify_metrics()
    assert caught.value.message.startswith('检测指标已经写进时序库，但按当前时间一直查不到')
    # 按检测样本自己的时间查过一次（带 nocache）
    [at] = [params for params in tsdb.params if 'time' in params]
    assert float(at['time']) * 1000 == pytest.approx(tsdb.writes[0]['timestamp'], abs=1) and at['nocache'] == '1'


@pytest.mark.asyncio
async def test_non_latin1_metrics_password_uses_utf8_basic_auth_like_master():
    tsdb = FakeTimeSeries()
    async with TestServer(tsdb.app()) as server:
        runner = metrics_runner(server, password='时序库密码pw')
        await runner.verify_metrics()
    expected = 'Basic ' + base64.b64encode('monit:时序库密码pw'.encode('utf-8')).decode()
    assert tsdb.writes[0]['authorization'] == expected


class FakeConsole:
    """假的 KubeDoor 对外入口：安装标记、登录、会话、Grafana 数据源健康检查、退出登录"""

    def __init__(self, login=(200, None), me=200, grafana=(200, {'status': 'OK'}), logout=200):
        self.login_reply, self.me_status, self.grafana_reply, self.logout_status = login, me, grafana, logout
        self.calls = []

    def app(self):
        app = web.Application()
        app.router.add_get('/setup-status.json', lambda request: web.json_response({'installation_id': ID}))
        app.router.add_post('/api/auth/login', self.login)
        app.router.add_get('/api/auth/me', self.me)
        app.router.add_get('/grafana/api/datasources/uid/{uid}/health', self.grafana)
        app.router.add_post('/api/auth/logout', self.logout)
        return app

    async def login(self, request):
        self.calls.append('login')
        status, body = self.login_reply
        if status != 200:
            return web.json_response(body, status=status)
        response = web.json_response({'success': True})
        response.set_cookie('kubedoor_session', 'token', path='/', httponly=True)
        return response

    async def me(self, request):
        self.calls.append('me')
        if self.me_status != 200 or 'kubedoor_session' not in request.cookies:
            return web.json_response({'success': False, 'error': 'unauthorized', 'message': '请先登录'}, status=401)
        return web.json_response({'success': True})

    async def grafana(self, request):
        self.calls.append('grafana:' + request.match_info['uid'])
        status, body = self.grafana_reply
        return web.json_response(body, status=status)

    async def logout(self, request):
        self.calls.append('logout')
        return web.json_response({'success': self.logout_status == 200}, status=self.logout_status)


async def check_endpoints_against(console):
    async with TestServer(console.app()) as server:
        runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
        runner.config, runner.installation_id = runner.repo.private['config'], ID
        runner.config['public_url'] = f'http://{server.host}:{server.port}'
        runner.config['admin'] = {'username': 'kubedoor', 'password': 'Admin@2026!x'}
        runner.config['metrics'].update(user='monit', password='vm-secret-pw',
                                        read_url=f"http://monit:vm-secret-pw@{server.host}:8428")
        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
            runner.http = session
            try:
                await InstallRunner.verify_endpoints(runner)
            except SetupError as error:
                return error.message
    return ''


@pytest.mark.asyncio
async def test_admin_login_rejected_says_which_step_and_master_reason():
    console = FakeConsole(login=(401, {'success': False, 'error': 'invalid_credentials', 'message': '用户名或口令错误'}))
    message = await check_endpoints_against(console)
    assert message.startswith('管理员登录失败（HTTP 401：用户名或口令错误）')
    assert '以前装过 KubeDoor' in message and 'Admin@2026!x' not in message
    assert console.calls == ['login']


@pytest.mark.asyncio
async def test_locked_admin_says_wait():
    console = FakeConsole(login=(429, {'success': False, 'error': 'locked', 'message': '失败次数过多,账号已临时锁定,请 15 分钟后再试'}))
    assert '已被临时锁定' in await check_endpoints_against(console)


@pytest.mark.asyncio
async def test_lost_session_cookie_is_explained_and_logout_failure_does_not_hide_it():
    console = FakeConsole(me=401, logout=401)
    message = await check_endpoints_against(console)
    assert message.startswith('管理员登录成功，但随后访问 /api/auth/me 时登录状态没有带上（HTTP 401）')
    assert 'Set-Cookie' in message and console.calls[-1] == 'logout'


@pytest.mark.asyncio
async def test_grafana_datasource_failure_shows_grafana_reason_without_passwords():
    reason = 'Post "http://monit:vm-secret-pw@vm:8428/api/v1/query": 401 Unauthorized'
    console = FakeConsole(grafana=(400, {'status': 'ERROR', 'message': reason}))
    message = await check_endpoints_against(console)
    assert message.startswith('Grafana 数据源 KubeDoor-Postgres 连接验证失败（HTTP 400：Post')
    assert '401 Unauthorized' in message and 'vm-secret-pw' not in message and '***' in message


@pytest.mark.asyncio
async def test_unreachable_time_series_is_reported():
    async with TestServer(web.Application()) as server:
        runner = metrics_runner(server)
    with pytest.raises(SetupError) as caught:
        await runner.verify_metrics()
    # 说清是什么原因连不上（连接超时 / 连接被拒绝，按平台而不同）；地址里的账号密码不能出现在报错里
    message = caught.value.message
    assert re.match(r'无法连接时序库远程(写|读)地址（.+），请检查集群到时序库的网络和证书$', message)
    assert 'p@ss:w/rd' not in message and quote('p@ss:w/rd', safe='') not in message


@pytest.mark.asyncio
async def test_final_checks_run_endpoints_and_metrics_together_without_probe_account():
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    runner.config, runner.installation_id = runner.repo.private['config'], ID
    runner.config['metrics']['write_url'] = 'http://vm.example.invalid:8428/api/v1/write'
    calls = []
    metrics_started = asyncio.Event()

    async def request(method, url, **kwargs):
        calls.append((method, url.removeprefix(runner.config['public_url'])))
        if url.endswith('/setup-status.json'):
            # 写入验证在对外入口验证结束前就开始了：两项是一起跑的
            await asyncio.wait_for(metrics_started.wait(), 1)
            return {'installation_id': ID}
        return {'success': True, 'status': 'ok'}

    async def verify_metrics():
        metrics_started.set()
        calls.append(('verify_metrics', ''))

    runner.request = request
    runner.verify_metrics = verify_metrics
    # ObservedRunner 把 verify_endpoints 换成了桩，这里要测真实的入口验证
    runner.verify_endpoints = lambda: InstallRunner.verify_endpoints(runner)
    assert await InstallRunner.final_checks(runner) == ''
    assert ('verify_metrics', '') in calls and ('POST', '/api/auth/logout') in calls
    assert not any('/api/admin/users' in url or 'metrics/write' in url for _, url in calls)
    assert check_row(runner.repo, 'endpoints')['status'] == 'success'


@pytest.mark.asyncio
async def test_one_final_check_failing_does_not_hide_the_other_result():
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    runner.config, runner.installation_id = runner.repo.private['config'], ID
    runner.config['metrics']['write_url'] = 'http://vm.example.invalid:8428/api/v1/write'
    runner.request = AsyncMock(side_effect=lambda method, url, **kwargs:
                               {'installation_id': ID} if url.endswith('/setup-status.json') else {'success': True, 'status': 'ok'})
    runner.verify_metrics = AsyncMock(side_effect=SetupError('时序库拒绝写入（HTTP 401）', 502))
    assert await InstallRunner.final_checks(runner) == '时序库拒绝写入（HTTP 401）'
    assert check_row(runner.repo, 'endpoints')['status'] == 'success'


@pytest.mark.asyncio
async def test_query_only_metrics_skip_write_check():
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    runner.config, runner.installation_id = runner.repo.private['config'], ID
    runner.request = AsyncMock(side_effect=lambda method, url, **kwargs:
                               {'installation_id': ID} if url.endswith('/setup-status.json') else {'success': True, 'status': 'ok'})
    runner.verify_metrics = AsyncMock()
    assert await InstallRunner.final_checks(runner) == ''
    runner.verify_metrics.assert_not_awaited()
    assert check_row(runner.repo, 'write')['status'] == 'skipped'
    assert check_row(runner.repo, 'endpoints')['status'] == 'success'


@pytest.mark.asyncio
async def test_service_rechecks_all_finish_before_an_unexpected_error_is_raised(monkeypatch):
    setup_probes(monkeypatch)
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    rechecked = []

    async def recheck(sid):
        if sid == 'master':
            raise RuntimeError('boom')
        await asyncio.sleep(.05)
        rechecked.append(sid)
        return ''

    runner.recheck = recheck
    with pytest.raises(RuntimeError, match='boom'):
        await runner.run()
    # 其他服务的复查都已结束，没有留在后台继续改安装状态
    assert set(rechecked) == {sid for sid, _, _ in SERVICES if runner.selected[sid]} - {'master'}
    assert not runner.finalized


@pytest.mark.asyncio
async def test_health_http_reads_complete_chunked_json():
    async def health(request):
        response = web.StreamResponse(headers={'Content-Type': 'application/json'})
        await response.prepare(request)
        await response.write(b'{"ok":')
        await asyncio.sleep(.02)
        await response.write(b'true,"installation_id":"' + ID.encode() + b'"}')
        await response.write_eof()
        return response
    app = web.Application()
    app.router.add_get('/health', health)
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        runner.http = session
        result = await runner.request('GET', str(server.make_url('/health')))
    assert result == {'ok': True, 'installation_id': ID}


@pytest.mark.asyncio
async def test_external_url_ownership_checked_before_credentials_sent():
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    runner.config = runner.repo.private['config']
    runner.installation_id = ID
    runner.request = AsyncMock(return_value={'installation_id': 'another-instance'})
    with pytest.raises(SetupError):
        await InstallRunner.verify_endpoints(runner)
    assert runner.request.await_count == 1
    assert runner.request.call_args.args[0] == 'GET'
    assert 'json' not in runner.request.call_args.kwargs


# ---------- 对外入口连不上：说清是哪一步、哪个地址、什么原因，并带上处理办法 ----------

BASE = 'https://kd.example.com'
CERT_DIR = Path(__file__).parent / 'fixtures' / 'tls'


def unreachable(*, cause='连接超时：8 秒内没有连上', hints=('地址、端口写错了',), path='/setup-status.json'):
    """模拟 request() 连不上：和真实代码一样带 cause / hints，probe 记下是哪一步。"""
    async def failing(method, url, **kwargs):
        if url.endswith(path):
            raise ServiceCheckError(f'{cause}，请检查网络与服务状态', probe=f'{method} {url} → {cause}',
                                    cause=cause, hints=list(hints))
        return {'installation_id': ID} if url.endswith('/setup-status.json') else {'success': True, 'status': 'ok'}
    return failing


def connector_error(code, *, ssl=False, os_error=None):
    """带指定 errno 的 aiohttp.ClientConnectorError。连接键只给异常对象会读的几个属性，不依赖 aiohttp 内部结构。"""
    key = SimpleNamespace(host='kd.example.com', port=443, ssl=ssl)
    return aiohttp.ClientConnectorError(key, os_error if os_error is not None else OSError(code, 'os error'))


@pytest.mark.asyncio
async def test_connect_failures_are_told_apart():
    """用真实抛出来的异常逐类对：原因说得具体，办法照着原因给。"""

    stalled = []
    release = asyncio.Event()

    async def stall(request):
        # 连上了但一直不回，直到用例放行（TestServer 关闭时会取消 handler，不会拖住用例）
        stalled.append(request.transport)
        await release.wait()
        return web.Response()

    app = web.Application()
    app.router.add_get('/ok', lambda request: web.Response())
    app.router.add_get('/stall', stall)

    async def fails(session, url):
        with pytest.raises((aiohttp.ClientError, asyncio.TimeoutError)) as caught:
            async with session.get(url) as response:
                await response.read()
        return module.connect_failure(caught.value, connect_timeout=2, total_timeout=6)

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6, connect=2)) as session:
        # 自签证书的 HTTPS：证书验证失败
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(CERT_DIR / 'cert.pem', CERT_DIR / 'key.pem')
        tls = await asyncio.start_server(lambda reader, writer: writer.close(), '127.0.0.1', 0, ssl=context)
        port = tls.sockets[0].getsockname()[1]
        try:
            cause, hints = await fails(session, f'https://127.0.0.1:{port}/ok')
        finally:
            tls.close()
            await tls.wait_closed()
        assert cause.startswith('证书验证失败：') and 'certificate verify failed' in cause
        assert 'http:// 地址完成安装' in hints[0]

        # 连上了但对方不回：响应超时，秒数用会话实际设的
        async with TestServer(app) as server:
            cause, hints = await fails(session, f'http://{server.host}:{server.port}/stall')
            assert stalled, '对方应该已经收到连接'
        assert cause == '响应超时：6 秒内没有返回' and '稍后重试' in hints[0]

    # 对方是明文 HTTP、地址却写成了 https://：TLS 握手失败
    # （抛的是普通 ClientConnectorError，不是 ClientSSLError，所以不能只认 SSL 异常类）
    async with TestServer(app) as plain, aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6, connect=2)) as session:
        cause, hints = await fails(session, f'https://{plain.host}:{plain.port}/ok')
    assert cause == 'TLS 握手失败：对方不支持 HTTPS' and hints == module.TLS_HINTS


@pytest.mark.asyncio
@pytest.mark.parametrize('error, cause, hint', [
    # 连不上端口：Linux 报 ECONNREFUSED，Windows 报 WSAECONNREFUSED（同一个系统调用名）
    (connector_error(errno.ECONNREFUSED), '连接被拒绝：kd.example.com:443 没有接受连接', '核对端口号'),
    (connector_error(errno.ECONNREFUSED, os_error=ConnectionRefusedError(errno.ECONNREFUSED, 'refused')),
     '连接被拒绝：kd.example.com:443 没有接受连接', '核对端口号'),
    (connector_error(None, ssl=True, os_error=ConnectionResetError()), 'TLS 握手失败：对方不支持 HTTPS', 'http://'),
    (connector_error(errno.EINVAL, ssl=True, os_error=ConnectionResetError(errno.EINVAL, 'reset')), 'TLS 握手失败：对方不支持 HTTPS', 'http://'),
    # SSL 连接上的其他错误不是「对方不支持 HTTPS」，不能硬套
    (connector_error(errno.EINVAL, ssl=True, os_error=OSError(errno.EINVAL, 'Invalid argument')),
     '连接异常中断（Invalid argument）', '网络不稳定'),
    (connector_error(errno.ECONNABORTED, ssl=True), '连接被重置：连 kd.example.com:443 时被断开', '防火墙'),
    (connector_error(errno.EINVAL, ssl=False, os_error=ConnectionResetError(errno.ECONNRESET, 'reset')),
     '连接被重置：连 kd.example.com:443 时被断开', '防火墙'),
    (connector_error(errno.EHOSTUNREACH), '网络不可达：连不上 kd.example.com:443', '安全组'),
    (connector_error(errno.ENETUNREACH), '网络不可达：连不上 kd.example.com:443', '安全组'),
    (aiohttp.ClientSSLError(SimpleNamespace(host='kd.example.com', port=443, ssl=True), OSError('SSL handshake failed')),
     'TLS 握手失败：SSL handshake failed', 'http://'),
    # 对方是明文 Web 服务、地址填成了 https://：OpenSSL 报对方回的不是 TLS 报文
    (aiohttp.ClientSSLError(SimpleNamespace(host='kd.example.com', port=443, ssl=True),
                            ssl.SSLError(1, '[SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:1028)')),
     'TLS 握手失败：对方不支持 HTTPS', 'https://'),
    (aiohttp.ClientSSLError(SimpleNamespace(host='kd.example.com', port=443, ssl=True),
                            ssl.SSLError(1, '[SSL: UNSUPPORTED_PROTOCOL] unsupported protocol')),
     'TLS 握手失败：对方不支持 HTTPS', 'https://'),
    (aiohttp.ConnectionTimeoutError(SimpleNamespace(host='kd.example.com', port=443, ssl=True), OSError('timed out')),
     '连接超时：8 秒内没有连上', 'NodePort'),
    (aiohttp.ClientConnectorDNSError(SimpleNamespace(host='kd.example.com', port=443, ssl=True), OSError('dns')),
     '域名解析失败：集群里解析不了 kd.example.com', '换成 IP 地址'),
    (aiohttp.ServerTimeoutError('Timeout'), '响应超时：20 秒内没有返回', '稍后重试'),
    (asyncio.TimeoutError(), '响应超时：20 秒内没有返回', '稍后重试'),
    (aiohttp.ServerDisconnectedError('Server disconnected'), '连接被对方断开：对方在响应前关闭了连接', '代理或负载均衡'),
    (aiohttp.ClientPayloadError('Response payload is not completed'), '对方在返回响应内容时中断了连接', '稍后重试'),
    # 对方的响应不是合法的 HTTP：aiohttp 在 message 里附一小段原始内容，要压成一行
    (aiohttp.ClientResponseError(SimpleNamespace(real_url='http://x/'), (), status=400,
                                 message="Expected HTTP/:\n\n  b'NOT-HTTP'\n    ^", headers=None),
     "对方的响应不是合法的 HTTP（Expected HTTP/: b'NOT-HTTP' ^）", '代理 / 负载均衡'),
    (aiohttp.ClientProxyConnectionError(SimpleNamespace(host='p', port=1, ssl=False), OSError('x')), '连接代理失败', '代理'),
    # 其他连接错误：给人话的原因短语，没有短语时给系统调用名，不给裸的 errno 数字
    (aiohttp.ClientOSError(errno.ECONNABORTED, 'Software caused connection abort'),
     '连接异常中断（Software caused connection abort）', '网络不稳定'),
    (aiohttp.ClientOSError(errno.ECONNABORTED, None), f'连接异常中断（{errno.errorcode[errno.ECONNABORTED]}）', '网络不稳定'),
    (aiohttp.ClientOSError(None, None), '连接异常中断（网络错误）', '网络不稳定'),
    (aiohttp.ClientConnectionError('boom'), '连接失败（ClientConnectionError）', None),
])
async def test_connect_failure_causes_and_hints(error, cause, hint):
    got_cause, hints = module.connect_failure(error)
    assert got_cause == cause
    # 认识的原因给得出处理办法；不认识的只说原因
    assert bool(hints) == (hint is not None)
    if hint:
        assert any(hint in text for text in hints)


def endpoint_runner(request):
    """对外入口验证用的执行器：request 换成给定的桩，verify_endpoints 用真实的（ObservedRunner 把它换成了桩）。"""
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    runner.config, runner.installation_id = runner.repo.private['config'], ID
    runner.config['public_url'] = BASE
    runner.config['admin'] = {'username': 'kubedoor', 'password': 'Admin@2026!x'}
    runner.request = request
    runner.verify_endpoints = lambda: InstallRunner.verify_endpoints(runner)
    return runner


@pytest.mark.asyncio
async def test_unreachable_access_address_names_the_address_and_says_how_to_change_it():
    runner = endpoint_runner(unreachable())
    with pytest.raises(SetupError) as caught:
        await InstallRunner.check_endpoints(runner)
    error = caught.value
    assert error.message == ('安装服务在集群里访问不到 KubeDoor 访问地址 https://kd.example.com（连接超时：8 秒内没有连上）。'
                             '可以点「修改连接设置」换一个集群里能访问的地址后重试，不用重装')
    assert error.status == 502
    details = error.details
    # 第一行是到底哪一步没通，后面按「N. 」编号：按原因给的办法排最前，然后是在集群里确认、换地址、地址怎么选、兜底
    assert details[0] == '失败的那一步：GET https://kd.example.com/setup-status.json → 连接超时：8 秒内没有连上'
    assert details[1] == '1. 地址、端口写错了'
    assert details[2].startswith('2. 这一步是安装服务（集群里的 Pod）去访问 KubeDoor 访问地址')
    assert details[2].endswith('报错就是集群里访问不到：\n    kubectl -n <命名空间> run kd-probe --rm -it --restart=Never '
                               '--image=curlimages/curl -- curl -sS -m 5 https://kd.example.com/setup-status.json')
    assert '「修改连接设置」' in details[3] and '不用重装' in details[3]
    assert 'http://<节点IP>:<NodePort>' in details[4] and 'kubedoor-web' in details[4]
    assert 'kubedoor-web.<命名空间>.svc:80' in details[5] and '通用配置' in details[5]
    assert len(details) == 6 and 'Admin@2026!x' not in json.dumps(details, ensure_ascii=False)
    # 处理办法随失败原因一起记进检查行，页面展开显示
    row = check_row(runner.repo, 'endpoints')
    assert row['status'] == 'error' and row['message'] == error.message and row['details'] == details


@pytest.mark.asyncio
@pytest.mark.parametrize('step, method, path', [
    ('管理员登录', 'POST', '/api/auth/login'),
    ('确认登录状态', 'GET', '/api/auth/me'),
    ('检查 Grafana 数据源', 'GET', '/grafana/api/datasources/uid/KubeDoor-Prometheus/health'),
])
async def test_losing_the_entry_later_does_not_blame_the_address(step, method, path):
    # 确认访问地址那一步已经通过：说明集群里访问得到这个地址，不能再说「访问不到」
    runner = endpoint_runner(unreachable(path=path, cause='连接被对方断开', hints=('查看代理日志',)))
    with pytest.raises(SetupError) as caught:
        await InstallRunner.verify_endpoints(runner)
    error = caught.value
    assert error.message == (f'{step}时连不上对外入口 {BASE}（连接被对方断开）。这个地址前面的检查刚刚通过，'
                             '请检查入口前面的代理 / 负载均衡后重试；也可以点「修改连接设置」换一个地址，不用重装')
    details = error.details
    assert details[0] == f'失败的那一步：{method} {BASE}{path} → 连接被对方断开'
    assert details[1] == '1. 查看代理日志'
    assert details[2].startswith('2. 这个地址前面的检查刚刚通过')
    # 地址是通的，不再让用户去集群里确认地址
    assert not any('run kd-probe' in text for text in details)
    assert '「修改连接设置」' in details[3] and len(details) == 6


@pytest.mark.asyncio
async def test_losing_the_entry_while_saving_notification_is_reported():
    runner = endpoint_runner(unreachable(path='/api/admin/notification', cause='响应超时：20 秒内没有返回'))
    runner.config['notification'] = {'type': 'wecom', 'token': 'secret-webhook-token', 'at': ''}
    with pytest.raises(SetupError) as caught:
        await InstallRunner.verify_endpoints(runner)
    error = caught.value
    assert error.message.startswith(f'保存告警通知配置时连不上对外入口 {BASE}（响应超时：20 秒内没有返回）')
    assert error.details[0] == f'失败的那一步：PUT {BASE}/api/admin/notification → 响应超时：20 秒内没有返回'
    dumped = json.dumps(error.details, ensure_ascii=False)
    assert 'secret-webhook-token' not in dumped and 'Admin@2026!x' not in dumped


@pytest.mark.asyncio
async def test_access_address_pointing_elsewhere_tells_how_to_change_it():
    runner = endpoint_runner(AsyncMock(return_value={'installation_id': 'another-installation'}))
    with pytest.raises(SetupError) as caught:
        await InstallRunner.verify_endpoints(runner)
    error = caught.value
    assert error.status == 409
    assert error.message == f'填写的 KubeDoor 访问地址 {BASE} 没有指向本次安装，请换一个地址后重试，不用重装'
    # 地址连得上但不是本次安装：不用去集群里确认地址，只说清为什么不对、怎么换
    assert error.details[0].startswith(f'访问 {BASE}/setup-status.json 返回的安装标识不是本次安装的')
    assert error.details[1].startswith('1. 换一个地址重试')
    assert error.details[3].startswith('3. 兜底用 http://kubedoor-web.<命名空间>.svc:80')
    assert not any('run kd-probe' in text for text in error.details)
    # 没确认归属就不发管理员密码
    assert runner.request.await_count == 1 and 'json' not in runner.request.call_args.kwargs


@pytest.mark.asyncio
async def test_service_health_connection_failure_explains_the_cause():
    # 各服务的健康检查连不上时走同一个 request()：原因说具体，不再是一句「连接失败或超时」；
    # 用真实的 request() 配一个一调用就抛错的会话
    class FailingSession:
        timeout = aiohttp.ClientTimeout(total=20, connect=8)

        def request(self, method, url, **options):
            # 连接键按实际请求的地址，报错里才有正确的 host:port
            target = URL(url)
            raise aiohttp.ClientConnectorError(SimpleNamespace(host=target.host, port=target.port, ssl=False),
                                               ConnectionRefusedError(errno.ECONNREFUSED, 'refused'))

    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    runner.secrets, runner.installation_id, runner.http = runner.repo.private['secrets'], ID, FailingSession()
    # ObservedRunner 把 service_health 换成了桩，这里要调真实的
    with pytest.raises(ServiceCheckError) as caught:
        await InstallRunner.service_health(runner, 'alarm')
    error = caught.value
    assert error.http_status is None
    assert error.cause == '连接被拒绝：kubedoor-alarm.kubedoor:80 没有接受连接'
    assert error.probe == ('GET http://kubedoor-alarm.kubedoor:80/internal/setup-health → '
                           '连接被拒绝：kubedoor-alarm.kubedoor:80 没有接受连接')
    assert error.message == ('无法连接 kubedoor-alarm（连接被拒绝：kubedoor-alarm.kubedoor:80 没有接受连接），'
                             '请检查 Service、网络策略和 kubedoor-alarm 日志')
    assert any('核对端口号' in text for text in error.hints)


@pytest.mark.asyncio
async def test_passed_endpoint_check_clears_the_previous_how_to():
    # 上次失败留下的处理办法不能带过到这次：重试通过后检查行不再有 details
    runner = endpoint_runner(unreachable(path='/never-requested'))
    runner.repo.state['checks'] = [{'id': 'endpoints', 'name': 'endpoints', 'status': 'error', 'message': '旧的原因',
                                    'details': ['失败的那一步：GET …'], 'updated_at': '2026-12-19T00:00:00Z'}]
    await InstallRunner.check_endpoints(runner)
    row = check_row(runner.repo, 'endpoints')
    assert row['status'] == 'success' and row['message'] == '对外入口、管理员登录和 Grafana 数据源验证通过'
    assert 'details' not in row


@pytest.mark.asyncio
@pytest.mark.parametrize('sid', ['master', 'ai', 'alarm'])
async def test_internal_health_requires_current_installation_identity(sid):
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    runner.secrets = runner.repo.private['secrets']
    runner.installation_id = ID
    runner.request = AsyncMock(return_value={'ok': True, 'installation_id': 'old-installation'})
    with pytest.raises(SetupError):
        await InstallRunner.service_health(runner, sid)


@pytest.mark.asyncio
async def test_ai_internal_health_sends_complete_trusted_identity():
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    runner.secrets = runner.repo.private['secrets']
    runner.installation_id = ID
    runner.request = AsyncMock(return_value={'ok': True, 'installation_id': ID})
    await InstallRunner.service_health(runner, 'ai')
    headers = runner.request.call_args.kwargs['headers']
    assert headers == {'X-Kubedoor-Token': runner.secrets['internal_token'], 'X-User-Name': 'kubedoor', 'X-User-Permission': 'admin'}
    assert runner.request.call_args.args[1].endswith(':8000/api/ai/internal/setup-health')


@pytest.mark.asyncio
@pytest.mark.parametrize('rule', [{'health': 'unknown'}, {}, {'health': 'err'}, {'health': 'ok', 'lastError': 'query failed'}])
async def test_vmalert_must_have_successful_rule_evaluation(rule):
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    runner.secrets = runner.repo.private['secrets']
    runner.request = AsyncMock(side_effect=[{}, {'status': 'success', 'data': {'groups': [{'rules': [rule]}]}}])
    with pytest.raises(SetupError):
        await InstallRunner.service_health(runner, 'vmalert')


OLD_ALARM_IMAGE = 'registry.example.invalid/starsl.cn/kubedoor-alarm:2.1.0'


def alarm_deployment(image=OLD_ALARM_IMAGE):
    obj = deployment('kubedoor-alarm')
    obj['spec']['template']['spec']['containers'][0]['image'] = image
    return obj


class HealthRunner(ObservedRunner):
    """用真实的健康检查，服务地址指向本地测试服务器。"""
    service_health = InstallRunner.service_health

    def __init__(self, repo, k8s, base):
        super().__init__(repo, k8s)
        self.base = base
        self.secrets = repo.private['secrets']
        self.installation_id = ID

    def url(self, name, port=80):
        return self.base


class PodsKubernetes(FakeKubernetes):
    def __init__(self, existing=(), pods=()):
        super().__init__(existing)
        self.pods = list(pods)

    async def list(self, path, params=None):
        return copy.deepcopy(self.pods)


RUNNING_POD = {'metadata': {'name': 'kubedoor-alarm-7d9c5-x2k4p'},
               'status': {'phase': 'Running', 'containerStatuses': [
                   {'name': 'kubedoor-alarm', 'ready': True, 'restartCount': 0, 'image': OLD_ALARM_IMAGE}]}}


@pytest.mark.asyncio
async def test_health_404_names_the_image_without_setup_health_endpoint():
    # 旧版 kubedoor-alarm 镜像没有 /internal/setup-health：Pod 正常运行，但健康接口 404
    app = web.Application()
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        runner = HealthRunner(MemoryRepo(), FakeKubernetes(), str(server.make_url('')).rstrip('/'))
        runner.http, runner.objects = session, [alarm_deployment()]
        with pytest.raises(ServiceCheckError) as caught:
            await runner.service_health('alarm')
    error = caught.value
    assert error.http_status == 404
    assert error.message == (f'kubedoor-alarm 镜像 {OLD_ALARM_IMAGE} 没有安装向导健康接口（/internal/setup-health 返回 HTTP 404），'
                             '镜像版本过旧；请换用包含安装向导的新版镜像后重试')
    assert error.probe.startswith('GET http://') and error.probe.endswith('/internal/setup-health → HTTP 404')


@pytest.mark.asyncio
@pytest.mark.parametrize('sid, status, expected', [
    ('alarm', 403, 'kubedoor-alarm 健康接口拒绝了安装服务的内部令牌（HTTP 403）'),
    ('master', 503, 'kubedoor-master 已启动，但数据库或时序库连接检查失败（健康接口返回 HTTP 503）'),
    ('ai', 503, 'kubedoor-ai 已启动，但数据库连接检查失败（健康接口返回 HTTP 503）'),
    ('ai', 500, 'kubedoor-ai 健康检查未通过（GET http://kubedoor-ai.kubedoor:8000/api/ai/internal/setup-health → HTTP 500）'),
    ('vmalert', 404, 'vmalert 健康检查未通过（GET http://vmalert.kubedoor:8080/health → HTTP 404）'),
    # 连不上：只说原因，不再重复整条请求
    ('alarm', None, '无法连接 kubedoor-alarm（连接超时：8 秒内没有连上），请检查 Service、网络策略和 kubedoor-alarm 日志'),
])
async def test_health_failures_explain_service_and_cause(sid, status, expected):
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    runner.secrets, runner.installation_id = runner.repo.private['secrets'], ID

    async def failing(method, url, **kwargs):
        if status is None:
            raise ServiceCheckError('连接超时：8 秒内没有连上，请检查网络与服务状态', probe=f'{method} {url} → 连接超时：8 秒内没有连上',
                                    cause='连接超时：8 秒内没有连上', hints=['核对端口号'])
        raise ServiceCheckError(f'服务连接或健康验证失败（HTTP {status}）', http_status=status, probe=f'{method} {url} → HTTP {status}')
    runner.request = failing
    with pytest.raises(ServiceCheckError) as caught:
        await InstallRunner.service_health(runner, sid)
    assert caught.value.message.startswith(expected)
    assert caught.value.http_status == status


@pytest.mark.asyncio
async def test_identity_mismatch_names_the_running_image():
    runner = ObservedRunner(MemoryRepo(), FakeKubernetes())
    runner.secrets, runner.installation_id, runner.objects = runner.repo.private['secrets'], ID, [alarm_deployment()]
    runner.request = AsyncMock(return_value={'ok': True, 'installation_id': 'old-installation'})
    with pytest.raises(SetupError, match='安装标识不一致') as caught:
        await InstallRunner.service_health(runner, 'alarm')
    assert OLD_ALARM_IMAGE in caught.value.message


@pytest.mark.asyncio
async def test_health_retry_shows_last_reason_and_failure_keeps_image_and_pod_details():
    app = web.Application()
    repo = MemoryRepo()
    k8s = PodsKubernetes([alarm_deployment()], [RUNNING_POD])
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        runner = HealthRunner(repo, k8s, str(server.make_url('')).rstrip('/'))
        runner.http, runner.objects = session, [alarm_deployment()]
        runner.health_timeout, runner.poll_interval = .2, .05
        await runner.deploy('alarm')
    retrying = [row for state in repo.history for row in state.get('services', [])
                if row['id'] == 'alarm' and row['status'] == 'checking']
    assert retrying[0]['message'] == '副本已就绪，正在验证服务接口和依赖连接'
    assert any('上次未通过：kubedoor-alarm 镜像' in row['message'] for row in retrying[1:])
    row = runner.row(repo.state, 'alarm')
    assert row['status'] == 'failed'
    assert row['message'].startswith(f'kubedoor-alarm 镜像 {OLD_ALARM_IMAGE} 没有安装向导健康接口')
    details = row['details']
    assert details[:2] == ['Deployment：kubedoor/kubedoor-alarm', f'期望镜像：{OLD_ALARM_IMAGE}']
    assert details[2].startswith('健康检查：GET http://') and details[2].endswith('/internal/setup-health → HTTP 404')
    assert details[3] == f'Pod kubedoor-alarm-7d9c5-x2k4p：Running，就绪 1/1，重启 0 次，运行镜像 {OLD_ALARM_IMAGE}'


@pytest.mark.asyncio
async def test_new_status_clears_previous_failure_details():
    repo = MemoryRepo()
    runner = ObservedRunner(repo, FakeKubernetes())
    await runner.update(service='alarm', status='failed', message='健康检查未通过', details=['期望镜像：example'])
    assert runner.row(repo.state, 'alarm')['details'] == ['期望镜像：example']
    await runner.update(service='alarm', status='deploying', message='创建或核对部署资源')
    assert 'details' not in runner.row(repo.state, 'alarm')


@pytest.mark.asyncio
async def test_failure_details_survive_pod_listing_errors():
    class BrokenPods(FakeKubernetes):
        async def list(self, path, params=None):
            raise SetupError('安装权限不足或准入策略拒绝（HTTP 403）', 403)
    runner = ObservedRunner(MemoryRepo(), BrokenPods())
    runner.objects = [alarm_deployment()]
    assert await runner.failure_details('alarm') == [
        'Deployment：kubedoor/kubedoor-alarm', f'期望镜像：{OLD_ALARM_IMAGE}', 'Pod：读取 Pod 状态失败']
    assert await ObservedRunner(MemoryRepo(), FakeKubernetes()).failure_details('alarm') == []


def test_pod_summary_reports_waiting_reason_restarts_and_deletion():
    pod = {'metadata': {'name': 'kubedoor-ai-1', 'deletionTimestamp': '2026-11-07T00:00:00Z'},
           'status': {'phase': 'Running', 'containerStatuses': [
               {'ready': False, 'restartCount': 3, 'image': 'example/kubedoor-ai:2.5.0',
                'state': {'waiting': {'reason': 'CrashLoopBackOff'}}}]}}
    assert pod_summary(pod) == ('Pod kubedoor-ai-1：删除中，就绪 0/1，重启 3 次，等待原因 CrashLoopBackOff，'
                                '运行镜像 example/kubedoor-ai:2.5.0')
    assert pod_summary({}) == 'Pod ：状态未知，就绪 0/0，重启 0 次'


# ---------- 控制服务就绪后写通用配置 ----------

SETTINGS_READ = 'http://monit:vm%40secret@vm.example.com:8481/select/0/prometheus'
SETTINGS_WRITE = 'http://monit:vm%40secret@vm.example.com:8480/insert/0/prometheus'
SETTINGS_OSS = 'https://ak:oss-secret-key@oss.example.com/bucket'


class SettingsMaster:
    """假 master：通用配置接口 + 安装健康接口，按顺序记下收到的请求。

    responses 是通用配置接口依次返回的 (HTTP 状态, JSON)，用完后返回保存成功；put=False 表示旧镜像没有这个接口。
    """

    def __init__(self, responses=(), put=True):
        self.calls, self.responses, self.put_enabled = [], list(responses), put

    def app(self):
        app = web.Application()
        if self.put_enabled:
            app.router.add_put('/api/admin/general-settings', self.put)
        app.router.add_get('/api/internal/setup-health', self.health)
        return app

    async def put(self, request):
        self.calls.append(('PUT', dict(request.headers), await request.json()))
        status, body = self.responses.pop(0) if self.responses else (200, {'success': True, 'data': {}})
        return web.json_response(body, status=status)

    async def health(self, request):
        self.calls.append(('GET', dict(request.headers), None))
        return web.json_response({'ok': True, 'installation_id': ID})


class SettingsRunner(HealthRunner):
    """真实的写通用配置和健康检查，地址指向假 master。"""
    save_general_settings = InstallRunner.save_general_settings

    def __init__(self, repo, k8s, base):
        super().__init__(repo, k8s, base)
        self.config = repo.private['config']
        self.defaults = {'IMAGE_REPO': 'registry.example.com/kd', 'IMAGE_VMAGENT': 'registry.example.com/vmagent:v1',
                         'IMAGE_KUBE_STATE_METRICS': '', 'IMAGE_NODE_EXPORTER': 'registry.example.com/node-exporter',
                         'ALERTMANAGER_EXTURL': ''}


def settings_repo(oss_url=SETTINGS_OSS):
    repo = MemoryRepo()
    config = repo.private['config']
    config['metrics'].update(type='Victoria-Metrics-Cluster', user='monit', password='vm@secret',
                             read_url=SETTINGS_READ, write_url=SETTINGS_WRITE, tag_key='cluster')
    config['oss_url'] = oss_url
    return repo


async def deploy_master(repo, master, **timing):
    async with TestServer(master.app()) as server, aiohttp.ClientSession() as session:
        base = str(server.make_url('')).rstrip('/')
        runner = SettingsRunner(repo, FakeKubernetes([deployment('kubedoor-master')]), base)
        runner.http, runner.objects = session, [deployment('kubedoor-master')]
        for key, value in timing.items():
            setattr(runner, key, value)
        await runner.deploy('master')
    return runner, base


def master_messages(repo, status='checking'):
    return [row['message'] for state in repo.history for row in state.get('services', [])
            if row['id'] == 'master' and row['status'] == status]


@pytest.mark.asyncio
async def test_master_general_settings_are_written_before_health_check():
    repo = settings_repo()
    master = SettingsMaster()
    runner, _ = await deploy_master(repo, master)
    assert runner.row(repo.state, 'master')['status'] == 'ready'
    # 先写通用配置，再调安装健康接口（健康检查要用到时序库地址）
    assert [method for method, _, _ in master.calls] == ['PUT', 'GET']
    _, headers, body = master.calls[0]
    assert headers['X-Kubedoor-Token'] == repo.private['secrets']['internal_token']
    assert headers['X-User-Name'] == 'kubedoor' and 'X-User-Permission' not in headers
    assert body == {'values': {
        'prom_type': 'Victoria-Metrics-Cluster', 'prom_url': SETTINGS_READ, 'metrics_write_url': SETTINGS_WRITE,
        'prom_k8s_tag_key': 'cluster', 'kubedoor_exturl': 'https://kd.example.com', 'alertmanager_exturl': None,
        'oss_url': SETTINGS_OSS, 'image_repo': 'registry.example.com/kd', 'image_vmagent': 'registry.example.com/vmagent:v1',
        'image_kube_state_metrics': None, 'image_node_exporter': 'registry.example.com/node-exporter'}}
    assert master_messages(repo)[0] == '副本已就绪，正在写入通用配置并验证服务接口和依赖连接'


@pytest.mark.asyncio
async def test_rejected_general_settings_fail_at_once_without_leaking_addresses():
    # master 的校验说明本不带地址；即使带了，写进安装状态（公开可读）前也要去掉
    reason = f'时序库查询地址无效：{SETTINGS_READ}（密码 vm@secret）'
    master = SettingsMaster([(422, {'success': False, 'code': 'invalid_config', 'message': reason})])
    repo = settings_repo()
    runner, base = await deploy_master(repo, master, health_timeout=30)
    row = runner.row(repo.state, 'master')
    assert row['status'] == 'failed'
    assert row['message'] == ('kubedoor-master 没有接受通用配置（HTTP 422）：时序库查询地址无效：***（密码 ***）；'
                              '请回到第 3、4 步检查时序库和对象存储地址后重试')
    # 配置被拒绝不再重试，也不做健康检查
    assert [method for method, _, _ in master.calls] == ['PUT']
    assert row['details'][2] == f'写入通用配置：PUT {base}/api/admin/general-settings → HTTP 422'
    history = json.dumps(repo.history, ensure_ascii=False)
    for secret in ('vm@secret', 'vm%40secret', 'oss-secret-key', repo.private['secrets']['internal_token']):
        assert secret not in history


@pytest.mark.asyncio
async def test_unavailable_master_is_retried_and_rewrites_settings():
    master = SettingsMaster([(503, {'success': False, 'code': 'db_unavailable', 'message': '数据库暂时不可用'})])
    repo = settings_repo(oss_url='')
    runner, _ = await deploy_master(repo, master, health_timeout=5, poll_interval=0)
    assert runner.row(repo.state, 'master')['status'] == 'ready'
    assert [method for method, _, _ in master.calls] == ['PUT', 'PUT', 'GET']
    assert master.calls[1][2]['values']['oss_url'] is None
    assert any(message.endswith('；上次未通过：kubedoor-master 暂时无法保存通用配置（HTTP 503）：数据库暂时不可用')
               for message in master_messages(repo))


@pytest.mark.asyncio
async def test_master_image_without_general_settings_api_is_named():
    repo = settings_repo()
    runner, base = await deploy_master(repo, SettingsMaster(put=False), health_timeout=0)
    row = runner.row(repo.state, 'master')
    assert row['status'] == 'failed'
    assert row['message'] == ('kubedoor-master 镜像 example/image:version 没有通用配置接口（/api/admin/general-settings 返回 HTTP 404），'
                              '镜像版本过旧；请换用新版镜像后重试')
    assert row['details'][:3] == ['Deployment：kubedoor/kubedoor-master', '期望镜像：example/image:version',
                                  f'写入通用配置：PUT {base}/api/admin/general-settings → HTTP 404']


@pytest.mark.asyncio
async def test_unreachable_master_settings_reason_has_no_credentials():
    repo = settings_repo()
    runner = SettingsRunner(repo, FakeKubernetes(), 'http://127.0.0.1:9')
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as session:
        runner.http, runner.objects = session, [deployment('kubedoor-master')]
        with pytest.raises(ServiceCheckError) as caught:
            await runner.save_general_settings()
    # 原因说具体，秒数是这个会话实际设的（上面建会话时 total=2）
    assert caught.value.message == ('无法连接 kubedoor-master 写入通用配置（响应超时：2 秒内没有返回），'
                                   '请检查服务状态和 kubedoor-master 日志')
    assert caught.value.probe == 'PUT http://127.0.0.1:9/api/admin/general-settings → 响应超时：2 秒内没有返回'
