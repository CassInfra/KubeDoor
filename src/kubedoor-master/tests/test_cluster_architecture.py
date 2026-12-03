"""集群网络架构说明：配置校验、管理接口、AI 内部接口、审计。"""
import json
from datetime import datetime

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import cluster_architecture as ca
from auth.principal import Principal


class FakeStore:
    def __init__(self, value=None):
        self.row = None if value is None else {
            'value': value, 'updated_by': 'admin', 'updated_at': datetime(2026, 12, 1, 10, 0)
        }

    async def get_setting(self, key, default=None):
        assert key == ca.SETTING_KEY
        return self.row['value'] if self.row else default

    async def get_setting_row(self, key):
        assert key == ca.SETTING_KEY
        return self.row

    async def put_setting_row(self, key, value, updated_by):
        assert key == ca.SETTING_KEY
        self.row = {'value': json.loads(json.dumps(value)), 'updated_by': updated_by,
                    'updated_at': datetime(2026, 12, 1, 11, 0)}
        return self.row


def admin():
    return Principal('root', 'admin', user_id=1, via='session')


def internal_admin():
    return Principal('root', 'admin', user_id=1, via='internal')


def make_app(monkeypatch, store, principal=None, clients=None):
    monkeypatch.setattr(ca, 'store', store)
    principal = principal or admin()

    @web.middleware
    async def inject(request, handler):
        request['principal'] = principal
        return await handler(request)

    app = web.Application(middlewares=[inject])
    ca.register_routes(app, clients)
    return app


@pytest.fixture(autouse=True)
def aliases(monkeypatch):
    async def load_aliases():
        return {'prod-a': ['生产A'], 'prod-b': ['生产B'], 'test-a': ['测试A']}

    monkeypatch.setattr(ca.trace_fields, 'load_aliases', load_aliases)


@pytest.fixture
def audits(monkeypatch):
    records = []
    monkeypatch.setattr(ca.audit, 'record_bg',
                        lambda username, action, **kwargs: records.append({'username': username, 'action': action,
                                                                           **kwargs}))
    return records


def group(envs=('prod-a',), architecture='## 入口\n- 公网 CLB → istio-ingressgateway-ext\n- beta-wms 不在本集群'):
    return {'id': 'wms', 'name': 'WMS 生产/测试', 'envs': list(envs), 'summary': '',
            'architecture': architecture}


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def test_shared_group_summary_and_defaults():
    cfg = ca.normalize_config({'groups': [group(('prod-a', 'test-a'))]}, updated_by='admin')
    assert cfg['enabled'] is True
    assert cfg['groups'][0]['envs'] == ['prod-a', 'test-a']
    assert cfg['groups'][0]['summary'] == '入口'  # 正文第一行，去掉 Markdown #
    assert cfg['groups'][0]['architecture_enabled'] is True  # 旧配置默认开启正文
    assert cfg['groups'][0]['updated_by'] == 'admin'
    assert cfg['groups'][0]['updated_at']
    assert ca.group_for(cfg, 'prod-a')['id'] == 'wms'
    assert ca.group_for(cfg, 'test-a')['id'] == 'wms'
    assert ca.summary_for(cfg, 'prod-a') == '入口'
    assert ca.summary_for(cfg, 'test-a') == '入口'
    assert ca.summary_for(cfg, 'other') == ''


def test_architecture_switch_off_only_sends_summary():
    cfg = ca.normalize_config({'groups': [{**group(('prod-a',)), 'architecture_enabled': False,
                                           'summary': 'CLB → 网关'}]})
    assert cfg['groups'][0]['architecture_enabled'] is False
    assert ca.summary_for(cfg, 'prod-a') == 'CLB → 网关'
    assert ca.full_text_enabled(cfg, 'prod-a') is False
    # 总开关关着时正文也不可用
    assert ca.full_text_enabled({**cfg, 'enabled': False}, 'prod-a') is False
    # 开着时正文可用
    assert ca.full_text_enabled(ca.normalize_config({'groups': [group(('prod-a',))]}), 'prod-a') is True


def test_architecture_switch_defaults_and_validation():
    assert ca.merged_group(group(('prod-a',)))['architecture_enabled'] is True
    with pytest.raises(ValueError, match='正文'):
        ca.normalize_config({'groups': [{**group(), 'architecture_enabled': 'yes'}]})


def test_architecture_switch_preserved_when_client_omits_it():
    old = ca.normalize_config({'groups': [{**group(('prod-a',)), 'architecture_enabled': False}]})
    new = ca.normalize_config({'groups': [group(('prod-a',))]}, old)
    assert new['groups'][0]['architecture_enabled'] is False
    assert ca.changed_items(old, new) == []


def test_env_belongs_to_one_group_only():
    with pytest.raises(ValueError, match='已经绑定'):
        ca.normalize_config({'groups': [group(('prod-a',)), {**group(('prod-a',)), 'id': 'other'}]})


def test_summary_can_span_lines():
    """摘要可以分行（入口链路一行、例外一行），首尾空白和 \\r\\n 规范化；控制字符和长度仍然校验"""
    multi = {**group(), 'summary': '  公网 CLB → istio-ingressgateway-ext → 各服务\r\nbeta-wms 不在本集群\n'}
    cfg = ca.normalize_config({'groups': [multi]})
    assert cfg['groups'][0]['summary'] == '公网 CLB → istio-ingressgateway-ext → 各服务\nbeta-wms 不在本集群'
    assert ca.summary_for(cfg, 'prod-a') == cfg['groups'][0]['summary']
    with pytest.raises(ValueError, match='摘要不能有控制字符'):
        ca.normalize_config({'groups': [{**group(), 'summary': 'a\x07b'}]})
    with pytest.raises(ValueError, match='摘要最长 300'):
        ca.normalize_config({'groups': [{**group(), 'summary': '行\n' * 151}]})
    # 名称仍然是单行
    with pytest.raises(ValueError, match='名称不能换行'):
        ca.normalize_config({'groups': [{**group(), 'name': 'a\nb'}]})


@pytest.mark.parametrize('body, message', [
    ('x', '配置格式不正确'),
    ({'enabled': 'yes'}, '「启用」要是 true 或 false'),
    ({'groups': 'x'}, '网络架构说明要是列表'),
    ({'groups': [{'id': 'BAD', 'envs': ['prod-a']}]}, 'ID 只能是小写字母开头'),
    ({'groups': [{'id': 'a', 'envs': []}]}, '至少选择一个集群'),
    ({'groups': [{'id': 'a', 'envs': ['bad env']}]}, '集群名不合法'),
    ({'groups': [{'id': 'a', 'envs': ['prod-a'], 'architecture': 'x' * 20001}]}, '正文最长 20000'),
    ({'groups': [{'id': 'a', 'envs': ['prod-a'], 'architecture': 'a\x00b'}]}, '不能有控制字符'),
])
def test_invalid_config(body, message):
    with pytest.raises(ValueError, match=message):
        ca.normalize_config(body)


def test_changed_items_ignores_timestamp_only():
    first = ca.normalize_config({'groups': [group()]}, updated_by='admin')
    same = ca.normalize_config({'groups': [group()]}, first, updated_by='other')
    assert same['groups'][0]['updated_by'] == 'admin'  # 内容没变，保留原修改人
    assert ca.changed_items(first, same) == []
    changed = ca.normalize_config({'groups': [{**group(), 'architecture': '## 新入口\n- x'}]}, first,
                                  updated_by='other')
    assert ca.changed_items(first, changed) == ['groups.wms']
    enabled = ca.normalize_config({'enabled': False, 'groups': [group()]}, first)
    assert ca.changed_items(first, enabled) == ['enabled']


# ---------------------------------------------------------------------------
# 管理接口
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_admin_round_trip_and_audit(monkeypatch, audits):
    store = FakeStore()
    clients = {'prod-a': {'online': True}, 'offline': {'online': False}}
    async with TestClient(TestServer(make_app(monkeypatch, store, clients=clients))) as client:
        empty = await (await client.get('/api/admin/cluster-architecture')).json()
        saved = await client.put('/api/admin/cluster-architecture', json={
            'enabled': True, 'groups': [group(('prod-a', 'test-a'))]
        })
        saved_body = await saved.json()
        await client.put('/api/admin/cluster-architecture', json={'enabled': False})
        bad = await client.put('/api/admin/cluster-architecture', json={
            'groups': [group(('prod-a',)), {**group(('prod-a',)), 'id': 'other'}]
        })
        bad_body = await bad.json()
        one = await client.put('/api/admin/cluster-architecture/extra', json={
            'id': 'extra', 'name': '另一套', 'envs': ['offline'], 'architecture': '## 入口\n- 另一套'
        })
        one_body = await one.json()
        deleted = await client.delete('/api/admin/cluster-architecture/extra')
        deleted_body = await deleted.json()
        missing = await client.delete('/api/admin/cluster-architecture/nope')
        missing_body = await missing.json()
        reloaded = await (await client.get('/api/admin/cluster-architecture')).json()
    assert empty['data']['enabled'] is True and empty['data']['groups'] == []
    assert [(item['env'], item['online']) for item in empty['data']['clusters_known']] == [
        ('offline', False), ('prod-a', True), ('prod-b', False), ('test-a', False)]
    assert saved.status == 200 and saved_body['data']['updated_by'] == 'root'
    assert saved_body['data']['groups'][0]['envs'] == ['prod-a', 'test-a']
    assert reloaded['data']['enabled'] is False and len(reloaded['data']['groups']) == 1
    assert bad.status == 400 and '已经绑定' in bad_body['message']
    assert one.status == 200 and one_body['data']['groups'][-1]['id'] == 'extra'
    assert deleted.status == 200 and deleted_body['success'] is True
    assert missing.status == 404 and missing_body['code'] == 'not_found'
    assert [record['action'] for record in audits] == ['cluster_architecture.update'] * 4
    assert audits[0]['detail']['changed'] == ['groups.wms']
    assert audits[1]['detail'] == {'changed': ['enabled']}
    assert audits[2]['detail'] == {'changed': ['groups.extra']}


@pytest.mark.asyncio
async def test_ai_internal_read_and_errors(monkeypatch):
    store = FakeStore(ca.normalize_config({'enabled': True, 'groups': [group(('prod-a',))]}, updated_by='admin'))
    app = make_app(monkeypatch, store, principal=internal_admin(), clients={'prod-a': {'online': True}})
    async with TestClient(TestServer(app)) as client:
        no_env = await client.get('/api/ai/internal/cluster-architecture')
        no_env_body = await no_env.json()
        other = await client.get('/api/ai/internal/cluster-architecture', params={'env': 'prod-b'})
        other_body = await other.json()
        ok = await client.get('/api/ai/internal/cluster-architecture', params={'env': 'prod-a'})
        ok_body = await ok.json()
    assert no_env.status == 400 and no_env_body['code'] == 'invalid_request'
    assert other.status == 400 and other_body['code'] == 'not_configured'
    assert ok.status == 200
    assert ok_body['data']['env'] == 'prod-a' and ok_body['data']['group_id'] == 'wms'
    assert ok_body['data']['summary'] == '入口'
    assert ok_body['data']['architecture'].startswith('## 入口')
    assert ok_body['data']['architecture_enabled'] is True
    assert ok_body['data']['updated_by'] == 'admin'


@pytest.mark.asyncio
async def test_ai_internal_architecture_switch_off_returns_summary_only(monkeypatch):
    cfg = ca.normalize_config({'enabled': True, 'groups': [
        {**group(('prod-a',)), 'architecture_enabled': False, 'summary': 'CLB → 网关'}]}, updated_by='admin')
    app = make_app(monkeypatch, FakeStore(cfg), principal=internal_admin(), clients={'prod-a': {'online': True}})
    async with TestClient(TestServer(app)) as client:
        ok = await client.get('/api/ai/internal/cluster-architecture', params={'env': 'prod-a'})
        ok_body = await ok.json()
    assert ok.status == 200
    assert ok_body['data']['summary'] == 'CLB → 网关'
    assert ok_body['data']['architecture'] == ''
    assert ok_body['data']['architecture_enabled'] is False


@pytest.mark.asyncio
async def test_ai_internal_permission_and_disabled(monkeypatch):
    limited = Principal('viewer', 'read', user_id=2, via='internal',
                        clusters={'prod-a': 'none'})
    store = FakeStore({'enabled': True, 'groups': [group(('prod-a',))]})
    app = make_app(monkeypatch, store, principal=limited)
    async with TestClient(TestServer(app)) as client:
        denied = await client.get('/api/ai/internal/cluster-architecture', params={'env': 'prod-a'})
        denied_body = await denied.json()
    assert denied.status == 403 and denied_body['code'] == 'permission_denied'

    store = FakeStore({'enabled': False, 'groups': [group(('prod-a',))]})
    app = make_app(monkeypatch, store, principal=internal_admin())
    async with TestClient(TestServer(app)) as client:
        disabled = await client.get('/api/ai/internal/cluster-architecture', params={'env': 'prod-a'})
        disabled_body = await disabled.json()
    assert disabled.status == 400 and disabled_body['code'] == 'not_configured'
    assert '未启用' in disabled_body['message']
