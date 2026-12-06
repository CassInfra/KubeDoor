"""kubedoor-master.py 的 /api/{tail} 兜底转发(http_handler):/api/pod/* 带上通用配置里的对象存储上传地址。

直接从源码里取出 http_handler 执行(不加载整个 kubedoor-master.py,本地没装云镜像 SDK 也能跑)。
"""

import ast
import asyncio
import base64
import json
import pathlib
import types
import uuid

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from loguru import logger

MASTER_PATH = pathlib.Path(__file__).resolve().parent.parent / 'kubedoor-master.py'
OSS_URL = 'https://uploader:S3cret-PW-9527@oss.example.com/kubedoor'


class AgentSocket:
    """假 agent:记下 master 发来的包,立即回 reply(默认成功)。"""

    def __init__(self, client):
        self.client = client
        self.sent = []
        self.reply = {'success': True, 'data': 'ok'}

    async def send_json(self, message):
        self.sent.append(message)
        self.client['response_queue'][message['request_id']] = self.reply
        self.client['response_events'][message['request_id']].set()


@pytest.fixture
def master():
    """返回 (handler 所在的命名空间, 通用配置的当前值, agent 收到的包)"""
    parsed = ast.parse(MASTER_PATH.read_text(encoding='utf-8'))
    body = [node for node in parsed.body if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
            and node.name in ('http_handler', 'compact_json_response')]
    settings = {'oss_url': OSS_URL}
    client = {'online': True}
    client['ws'] = AgentSocket(client)
    namespace = {
        'asyncio': asyncio, 'base64': base64, 'json': json, 'uuid': uuid, 'web': web, 'logger': logger,
        'clients': {'prod': client},
        'general_settings': types.SimpleNamespace(value=lambda name: settings[name]),
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), str(MASTER_PATH), 'exec'), namespace)
    return namespace, settings, client['ws'].sent


@pytest.fixture
def logs():
    lines = []
    handler_id = logger.add(lambda message: lines.append(str(message)), level='INFO')
    yield lines
    logger.remove(handler_id)


async def forward(namespace, method, path, **kwargs):
    app = web.Application()
    app.router.add_route('*', '/api/{tail:.*}', namespace['http_handler'])
    async with TestClient(TestServer(app)) as client:
        response = await client.request(method, path, **kwargs)
        assert response.status == 200, await response.text()
        return await response.json()


@pytest.mark.asyncio
async def test_pod_requests_carry_oss_url_and_logs_hide_it(master, logs):
    namespace, settings, sent = master
    data = await forward(namespace, 'GET', '/api/pod/auto_dump', params={'env': 'prod', 'namespace': 'ns', 'pod_name': 'web-1'})
    assert data == {'success': True, 'data': 'ok'}
    assert sent[-1]['path'] == '/api/pod/auto_dump'
    assert sent[-1]['oss_url'] == OSS_URL  # 带账号密码的完整地址只发给 agent
    text = '\n'.join(logs)
    assert '[请求]客户端 env=prod' in text and "'oss_url': '***'" in text
    assert 'S3cret-PW-9527' not in text and 'oss.example.com' not in text

    # 每次请求都取通用配置的当前值:页面上改了,下一次请求马上用新地址
    settings['oss_url'] = 'http://oss-new.example.com/upload'
    await forward(namespace, 'POST', '/api/pod/modify_pod', params={'env': 'prod'}, json=[{'pod': 'web-1'}])
    assert sent[-1]['oss_url'] == 'http://oss-new.example.com/upload'


@pytest.mark.asyncio
async def test_unconfigured_oss_url_is_sent_as_empty_string(master, logs):
    namespace, settings, sent = master
    settings['oss_url'] = ''
    await forward(namespace, 'GET', '/api/pod/auto_jstack', params={'env': 'prod'})
    # 键一定要有:新版 agent 据此知道是新 master(空串 = 控制端没配置),没有这个键才退回 agent 自己的 OSS_URL
    assert 'oss_url' in sent[-1] and sent[-1]['oss_url'] == ''
    assert "'oss_url': ''" in '\n'.join(logs)


@pytest.mark.asyncio
async def test_other_requests_do_not_carry_oss_url(master):
    namespace, _, sent = master
    for path in ('/api/agent/pods', '/api/scale', '/api/podlist'):
        await forward(namespace, 'GET', path, params={'env': 'prod'})
        assert sent[-1]['path'] == path and 'oss_url' not in sent[-1]


async def forward_raw(namespace, path, **kwargs):
    app = web.Application()
    app.router.add_route('*', '/api/{tail:.*}', namespace['http_handler'])
    async with TestClient(TestServer(app)) as client:
        response = await client.get(path, **kwargs)
        return response.status, response.headers['Content-Type'], await response.read()


@pytest.mark.asyncio
async def test_forwarded_json_is_compact_and_keeps_chinese(master):
    """agent 回包原样转给浏览器:紧凑分隔、中文直接输出 UTF-8 不转义(Pod 列表这类几 MB 的响应小一截),声明 charset=utf-8"""
    namespace, _, _ = master
    agent = namespace['clients']['prod']['ws']
    agent.reply = {'data': [{'name': '订单-web', 'ready': True, 'restarts': 0}], 'note': 'a b'}
    status, content_type, raw = await forward_raw(namespace, '/api/agent/pods', params={'env': 'prod'})
    assert status == 200 and content_type == 'application/json; charset=utf-8'
    assert raw == '{"data":[{"name":"订单-web","ready":true,"restarts":0}],"note":"a b","success":true}'.encode()
    assert json.loads(raw) == {**agent.reply, 'success': True}

    # agent 明确的失败照旧标成失败
    agent.reply = {'error': '没有权限'}
    _, _, raw = await forward_raw(namespace, '/api/agent/list', params={'env': 'prod'})
    assert json.loads(raw) == {'error': '没有权限', 'success': False}


@pytest.mark.asyncio
async def test_forwarded_json_falls_back_to_ascii_escapes(master):
    """UTF-8 编不出来的字符(孤立的代理项:agent 回包里转义写的 D800 解析后就是它)退回默认的转义写法,不能 500"""
    namespace, _, _ = master
    value = '坏' + chr(0xD800) + '字'
    namespace['clients']['prod']['ws'].reply = {'data': value}
    status, content_type, raw = await forward_raw(namespace, '/api/agent/pods', params={'env': 'prod'})
    assert status == 200 and content_type == 'application/json; charset=utf-8'
    assert raw == json.dumps({'data': value, 'success': True}, separators=(',', ':')).encode('ascii')
    assert json.loads(raw)['data'] == value
