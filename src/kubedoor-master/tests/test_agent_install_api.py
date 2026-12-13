"""Agent 安装 HTTP 接口经过真实鉴权中间件，不连接目标 K8S 或数据库。"""

import copy
import json
import pathlib
import sys
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import auth
import general_settings

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / 'kubedoor-tools'))

from agent_install import api
from agent_install.kubernetes import InstallError
from agent_install.service import Service
from test_auth_flow import add_user, basic, fake, login  # noqa: F401

# 通用配置（测试里替换 general_settings.value / masked）
SETTINGS = {
    'kubedoor_exturl': 'https://kubedoor.example.com', 'prom_k8s_tag_key': 'origin_prometheus',
    'metrics_write_url': 'http://monit:write-secret@vm.example.com:8428/api/v1/write',
    'oss_url': 'https://oss:oss-secret@objects.example.com/upload',
    'image_repo': 'registry.example.com/kd', 'image_vmagent': 'registry.example.com/vmagent:v1',
    'image_kube_state_metrics': 'registry.example.com/ksm:v2', 'image_node_exporter': 'registry.example.com/ne:v3',
}


class MemoryRepository:
    def __init__(self):
        self.rows = {}

    async def create(self, task):
        self.rows[task['id']] = copy.deepcopy(task)

    async def get(self, task_id):
        return copy.deepcopy(self.rows.get(task_id))

    async def list(self):
        return copy.deepcopy(list(self.rows.values()))

    async def installed(self, env):
        return None

    async def delete(self, task_id):
        row = self.rows.get(task_id)
        if not row:
            raise InstallError('安装记录不存在', 404)
        if row['status'] == 'running':
            raise InstallError('安装任务正在执行，不能删除安装记录', 409)
        del self.rows[task_id]
        return copy.deepcopy(row)

    async def delete_env(self, env):
        running = [copy.deepcopy(row) for row in self.rows.values() if row['env'] == env and row['status'] == 'running']
        deleted = [copy.deepcopy(row) for row in self.rows.values() if row['env'] == env and row['status'] != 'running']
        for row in deleted:
            del self.rows[row['id']]
        return deleted, running


def kubeconfig():
    return json.dumps({
        'apiVersion': 'v1', 'kind': 'Config', 'current-context': 'production',
        'clusters': [{'name': 'cluster', 'cluster': {'server': 'https://10.0.0.1:6443'}}],
        'contexts': [{'name': 'production', 'context': {'cluster': 'cluster', 'user': 'installer'}}],
        'users': [{'name': 'installer', 'user': {'token': 'private-install-token-do-not-export'}}],
    })


async def make_api(fake, monkeypatch, clients=None, call_agent=None):
    monkeypatch.setenv('AI_ENCRYPTION_KEY', 'a' * 64)
    # 安装用到的几项换成测试值，别的项（登录会话时长等）照常
    original = general_settings.value
    monkeypatch.setattr(general_settings, 'value', lambda name: SETTINGS[name] if name in SETTINGS else original(name))
    monkeypatch.setattr(general_settings, 'masked', lambda url: url.replace('write-secret', '******').replace('oss-secret', '******'))
    from auth.seed import seed_builtin_accounts

    await seed_builtin_accounts()
    app = web.Application()
    auth.setup(app, {})
    api.register_routes(app, {})
    repository = MemoryRepository()
    app[api.KEY] = Service(clients or {}, repository=repository, call_agent=call_agent)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client, repository


@pytest.mark.asyncio
async def test_install_api_requires_system_admin(fake, monkeypatch):
    client, _ = await make_api(fake, monkeypatch)
    try:
        endpoint = '/api/admin/agent-installations'
        assert (await client.get(endpoint)).status == 401
        await add_user(fake, 'reader', 'read', 'Reader-pass-1')
        read = {'Authorization': basic('reader', 'Reader-pass-1')}
        assert (await client.get(endpoint, headers=read)).status == 403
        assert (await client.post(endpoint + '/inspect', headers=read, json={'kubeconfig': kubeconfig()})).status == 403
        agent = {'Authorization': basic('Up4biLko1dNh', 'qCa22jDkfc9y')}
        assert (await client.get(endpoint, headers=agent)).status == 403
        await add_user(fake, 'installer', 'admin', 'Installer-pass-1')
        assert (await login(client, 'installer', 'Installer-pass-1')).status == 200
        assert (await client.get(endpoint + '/defaults')).status == 200
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_authenticated_upload_does_not_export_kubeconfig(fake, monkeypatch):
    client, repository = await make_api(fake, monkeypatch)
    try:
        await add_user(fake, 'installer', 'admin', 'Installer-pass-1')
        assert (await login(client, 'installer', 'Installer-pass-1')).status == 200
        response = await client.post('/api/admin/agent-installations/inspect', json={'kubeconfig': kubeconfig()})
        assert response.status == 200, await response.text()
        text = await response.text()
        data = (await response.json())['data']
        assert data['status'] == 'draft' and data['context'] == 'production'
        assert data['options']['env'] == 'production'
        assert 'private-install-token' not in text
        assert 'kubeconfig' not in data and 'encrypted' not in data
        stored = repository.rows[data['id']]
        assert stored['encrypted'] and 'private-install-token' not in stored['encrypted']
        fetched = await client.get('/api/admin/agent-installations/' + data['id'])
        assert fetched.status == 200 and 'private-install-token' not in await fetched.text()
        listing = await client.get('/api/admin/agent-installations')
        assert listing.status == 200 and 'private-install-token' not in await listing.text()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_defaults_show_general_settings_in_use_without_passwords(fake, monkeypatch):
    client, _ = await make_api(fake, monkeypatch)
    try:
        await add_user(fake, 'installer', 'admin', 'Installer-pass-1')
        response = await client.get('/api/admin/agent-installations/defaults',
                                    headers={'Authorization': basic('installer', 'Installer-pass-1')})
        assert response.status == 200, await response.text()
        text = await response.text()
        data = (await response.json())['data']
        assert data['settings'] == {
            'metrics_write_url': 'http://monit:******@vm.example.com:8428/api/v1/write',
            'oss_url': 'https://oss:******@objects.example.com/upload',
            'image_repo': 'registry.example.com/kd', 'kubedoor_exturl': 'https://kubedoor.example.com',
            'prom_k8s_tag_key': 'origin_prometheus',
        }
        assert data['master_url'] == 'https://kubedoor.example.com' and data['metrics_available'] is True
        assert {'namespace', 'mode', 'agent_tag', 'vmagent', 'ksm', 'node_exporter', 'env'} <= set(data)
        # 这几项不再是页面参数，也不在顶层返回；密码一律不出现
        for key in ('oss_url', 'remote_write_url', 'image_repo', 'metrics_write_url'):
            assert key not in data
        assert 'write-secret' not in text and 'oss-secret' not in text
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_install_upload_size_and_invalid_body(fake, monkeypatch):
    client, repository = await make_api(fake, monkeypatch)
    try:
        await add_user(fake, 'installer', 'admin', 'Installer-pass-1')
        headers = {'Authorization': basic('installer', 'Installer-pass-1')}
        endpoint = '/api/admin/agent-installations/inspect'
        for value in ({'kubeconfig': 'x' * (1024 * 1024 + 1)}, [], {'kubeconfig': 42}):
            response = await client.post(endpoint, headers=headers, json=value)
            assert response.status in (400, 413), await response.text()
        invalid = await client.post(endpoint, headers={**headers, 'Content-Type': 'application/json'}, data='{')
        assert invalid.status == 400
        assert not repository.rows
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_repair_and_health_endpoints_are_admin_only_and_need_a_connected_cluster(fake, monkeypatch):
    """修复 Agent：只给系统管理员；集群要接入过；没有能用的 AI Kubeconfig 时返回 task: null 让页面改为上传"""
    from agent_install import health

    client, repository = await make_api(fake, monkeypatch)
    try:
        service = client.server.app[api.KEY]
        service.clients['prod'] = {'online': False, 'ver': '2.5.0', 'last_heartbeat': 0}
        monkeypatch.setattr(health.db, 'pg_fetchval', AsyncMock(return_value=None))
        await add_user(fake, 'reader', 'read', 'Reader-pass-1')
        read = {'Authorization': basic('reader', 'Reader-pass-1')}
        assert (await client.post('/api/admin/agent-installations/repair', headers=read, json={'env': 'prod'})).status == 403
        assert (await client.get('/api/admin/agent-health', headers=read, params={'env': 'prod'})).status == 403
        await add_user(fake, 'installer', 'admin', 'Installer-pass-1')
        admin = {'Authorization': basic('installer', 'Installer-pass-1')}

        missing = await client.post('/api/admin/agent-installations/repair', headers=admin, json={'env': 'nowhere'})
        assert missing.status == 404 and (await missing.json())['success'] is False
        bad = await client.post('/api/admin/agent-installations/repair', headers=admin, json={'env': '../x'})
        assert bad.status == 400

        monkeypatch.delenv('AI_INTERNAL_TOKEN', raising=False)
        none = await client.post('/api/admin/agent-installations/repair', headers=admin, json={'env': 'prod'})
        assert none.status == 200
        data = (await none.json())['data']
        assert data['task'] is None and 'AI_INTERNAL_TOKEN' in data['message']

        # 上传 kubeconfig 修复：集群标识固定，任务带 repair；没接入过的集群不行
        unknown = await client.post('/api/admin/agent-installations/inspect', headers=admin,
                                    json={'kubeconfig': kubeconfig(), 'repair_env': 'nowhere'})
        assert unknown.status == 404 and not repository.rows
        uploaded = await client.post('/api/admin/agent-installations/inspect', headers=admin,
                                     json={'kubeconfig': kubeconfig(), 'repair_env': 'prod'})
        assert uploaded.status == 200, await uploaded.text()
        task = (await uploaded.json())['data']
        assert task['repair'] == {'env': 'prod', 'source': 'upload'} and task['options']['env'] == 'prod'
        assert 'private-install-token' not in await uploaded.text()

        # 检查：没有提供 Agent 调用时说明原因；提供了就返回各项结果
        assert (await client.get('/api/admin/agent-health', headers=admin, params={'env': 'prod'})).status == 503
        service.call_agent = AsyncMock(side_effect=RuntimeError('目标客户端 prod 不在线'))
        monkeypatch.setattr(health.HealthCheck, 'connection', AsyncMock(return_value=None))
        monkeypatch.setattr(health.db, 'pg_fetchrow', AsyncMock(return_value=None))
        checked = await client.get('/api/admin/agent-health', headers=admin, params={'env': 'prod'})
        assert checked.status == 200, await checked.text()
        result = (await checked.json())['data']
        assert result['env'] == 'prod' and result['online'] is False and result['namespace'] == 'kubedoor'
        assert result['checks'][0]['key'] == 'connection' and result['kubeconfig'] == {'configured': False}
        assert (await client.get('/api/admin/agent-health', headers=admin, params={'env': 'nowhere'})).status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_agent_components_endpoint_returns_duplicate_vmagent(fake, monkeypatch):
    async def call_agent(env, path, query=None, timeout=None):
        assert env == 'prod' and path == '/api/agent/pods'
        assert query['simple'] == 'true'
        return {'success': True, 'data': [
            {'name': 'vmagent-a', 'namespace': 'kubedoor', 'status': 'Running', 'ready': True,
             'controlled_by': 'ReplicaSet', 'restart_count': 0},
            {'name': 'vmagent-b', 'namespace': 'ops-monit', 'status': 'Running', 'ready': True,
             'controlled_by': 'ReplicaSet', 'restart_count': 0},
        ]}

    clients = {'prod': {'online': True}, 'other': {'online': False}}
    client, _ = await make_api(fake, monkeypatch, clients=clients, call_agent=call_agent)
    try:
        await add_user(fake, 'reader', 'read', 'Reader-pass-1')
        read = {'Authorization': basic('reader', 'Reader-pass-1')}
        response = await client.get('/api/agent_components', params={'envs': 'prod,other'}, headers=read)
        assert response.status == 200, await response.text()
        data = (await response.json())['data']
        assert data['prod']['status'] == 'warning'
        assert 'vmagent ×2' in data['prod']['summary']
        assert data['other']['status'] == 'skipped'
    finally:
        await client.close()


def install_record(record_id, status='succeeded', env='prod'):
    return {'id': record_id, 'status': status, 'revision': 1, 'env': env, 'target_uid': 'uid-1',
            'payload': {'options': {'env': env}}, 'encrypted': '', 'expires_at': None,
            'created_at': None, 'updated_at': None}


@pytest.mark.asyncio
async def test_delete_install_records_is_admin_only_and_skips_running(fake, monkeypatch):
    client, repository = await make_api(fake, monkeypatch)
    try:
        from agent_install import service as service_module
        monkeypatch.setattr(service_module.audit, 'record_bg', lambda *a, **kw: None)
        old_id = '22222222-2222-4222-8222-222222222222'
        running_id = '33333333-3333-4333-8333-333333333333'
        repository.rows[old_id] = install_record(old_id)
        repository.rows[running_id] = install_record(running_id, status='running')
        await add_user(fake, 'reader', 'read', 'Reader-pass-1')
        read = {'Authorization': basic('reader', 'Reader-pass-1')}
        assert (await client.delete('/api/admin/agent-installations', headers=read,
                                    params={'env': 'prod'})).status == 403
        assert (await client.delete(f'/api/admin/agent-installations/{old_id}', headers=read)).status == 403
        await add_user(fake, 'installer', 'admin', 'Installer-pass-1')
        admin = {'Authorization': basic('installer', 'Installer-pass-1')}
        response = await client.delete('/api/admin/agent-installations', headers=admin, params={'env': 'prod'})
        assert response.status == 200, await response.text()
        data = (await response.json())['data']
        assert [row['id'] for row in data['deleted']] == [old_id]
        assert [row['id'] for row in data['running']] == [running_id]
        assert old_id not in repository.rows and running_id in repository.rows
        # 正在执行的单条记录不能删；不存在的记录 404；非法集群标识 400
        response = await client.delete(f'/api/admin/agent-installations/{running_id}', headers=admin)
        assert response.status == 409 and (await response.json())['success'] is False
        assert (await client.delete(f'/api/admin/agent-installations/{old_id}', headers=admin)).status == 404
        assert (await client.delete('/api/admin/agent-installations', headers=admin,
                                    params={'env': '../x'})).status == 400
        assert (await client.delete('/api/admin/agent-installations/not-a-uuid',
                                    headers=admin)).status == 400
    finally:
        await client.close()
