"""认证中间件 + 登录 / 改密 / 管理接口的端到端测试(内存用户库,不需要数据库)。"""
import asyncio
import base64
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import auth  # noqa: E402
import utils  # noqa: E402
from auth import ldap_auth, passwords  # noqa: E402
from auth.context import principal_of  # noqa: E402
from auth.ratelimit import LoginLimiter  # noqa: E402
from auth.store import token_hash  # noqa: E402
from auth_fakes import FakeStore, install  # noqa: E402

TOKEN = 'internal-test-token'


def basic(username, password):
    return 'Basic ' + base64.b64encode(f'{username}:{password}'.encode()).decode()


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(passwords, 'SCRYPT_N', 2 ** 8)
    monkeypatch.setattr(passwords, 'SCRYPT_P', 1)
    monkeypatch.setenv('AI_INTERNAL_TOKEN', TOKEN)
    monkeypatch.setattr(utils, 'get_k8s_names', AsyncMock(return_value=['prod', 'staging']))
    from auth import admin_api, authn, handlers

    limiter = LoginLimiter(max_failures=3, user_max_failures=10)
    for module in (authn, handlers, admin_api):
        monkeypatch.setattr(module, 'limiter', limiter)
    return install(monkeypatch, FakeStore())


async def add_user(fake, username, role, password='Str0ng-pass!', source='local', **extra):
    password_hash = passwords.hash_password(password) if source == 'local' else None
    return await fake.create_user(username, source, role, password_hash, **extra)


async def make_client(fake):
    from auth.seed import seed_builtin_accounts

    await seed_builtin_accounts()
    app = web.Application()
    auth.setup(app, {'prod': {'online': True}})

    async def whoami(request):
        principal = principal_of(request)
        return web.json_response({'user': principal.username, 'via': principal.via})

    app.router.add_get('/api/agent/pods', whoami)
    app.router.add_get('/ws', whoami)
    app.router.add_route('*', '/api/{tail:.*}', whoami)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


async def login(client, username, password, **extra):
    return await client.post('/api/auth/login', json={'username': username, 'password': password, **extra})


@pytest.mark.asyncio
async def test_builtin_admin_must_change_factory_password_first(fake):
    client = await make_client(fake)
    try:
        response = await login(client, 'kubedoor', 'kubedoor')
        assert response.status == 200
        cookie = response.cookies['kubedoor_session']
        assert cookie['httponly'] and cookie['samesite'] == 'Strict'
        assert (await response.json())['data']['must_change_password'] is True
        blocked = await client.get('/api/agent/pods', params={'env': 'prod'})
        assert blocked.status == 403 and (await blocked.json())['code'] == 'password_change_required'

        weak = await client.post('/api/auth/password', json={'old_password': 'kubedoor', 'new_password': '12345678'})
        assert weak.status == 400
        wrong_old = await client.post('/api/auth/password', json={'old_password': 'nope', 'new_password': 'N3w-strong-pass'})
        assert wrong_old.status == 400
        ok = await client.post('/api/auth/password', json={'old_password': 'kubedoor', 'new_password': 'N3w-strong-pass'})
        assert ok.status == 200
        assert (await client.get('/api/agent/pods', params={'env': 'prod'})).status == 200
        me = await (await client.get('/api/auth/me')).json()
        # 系统管理员对所有集群都是「管理员」权限
        assert me['data']['role'] == 'admin' and me['data']['cluster_permissions'] == {'prod': 'admin', 'staging': 'admin'}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_login_failures_lock_account_and_generic_message(fake):
    client = await make_client(fake)
    try:
        await add_user(fake, 'alice', 'read', 'Alice-pass-1')
        for _ in range(3):
            response = await login(client, 'alice', 'wrong-pass')
            assert response.status == 401 and (await response.json())['message'] == '用户名或口令错误'
        locked = await login(client, 'alice', 'Alice-pass-1')
        assert locked.status == 429 and locked.headers['Retry-After']
        # 不存在的用户与口令错误返回同样的提示
        response = await login(client, 'nobody', 'whatever-1')
        assert response.status == 401 and (await response.json())['message'] == '用户名或口令错误'
        assert (await login(client, "bad'name", 'x')).status == 401
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_agent_account_cannot_use_web_but_can_register_agent(fake):
    client = await make_client(fake)
    try:
        response = await login(client, 'Up4biLko1dNh', 'qCa22jDkfc9y')
        assert response.status == 403
        assert (await client.get('/ws')).status == 401
        ok = await client.get('/ws', headers={'Authorization': basic('Up4biLko1dNh', 'qCa22jDkfc9y')})
        assert ok.status == 200 and (await ok.json())['user'] == 'Up4biLko1dNh'
        await add_user(fake, 'alice', 'rw', 'Alice-pass-1')
        human = await client.get('/ws', headers={'Authorization': basic('alice', 'Alice-pass-1')})
        assert human.status == 403
        api = await client.get('/api/agent/pods', params={'env': 'prod'},
                               headers={'Authorization': basic('Up4biLko1dNh', 'qCa22jDkfc9y')})
        assert api.status == 403
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_installed_agent_is_bound_to_exact_cluster(fake):
    client = await make_client(fake)
    try:
        agent = await add_user(fake, 'agent-prod', 'agent', 'Agent-pass-1')
        await fake.bind_agent(agent['id'], 'prod')
        await fake.bind_agent(agent['id'], 'prod')  # 安装任务的幂等重试
        with pytest.raises(ValueError):
            await fake.bind_agent(agent['id'], 'staging')
        headers = {'Authorization': basic('agent-prod', 'Agent-pass-1')}
        assert (await client.get('/ws?env=prod', headers=headers)).status == 200
        for path in ('/ws?env=staging', '/ws', '/ws?env=PROD'):
            blocked = await client.get(path, headers=headers)
            assert blocked.status == 403
            assert (await blocked.json())['code'] == 'agent_cluster_mismatch'
        # 原来的共用账号仍可用于原有脚本安装。
        legacy = {'Authorization': basic('Up4biLko1dNh', 'qCa22jDkfc9y')}
        assert (await client.get('/ws?env=staging', headers=legacy)).status == 200
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_metrics_gateway_purpose_is_gone(fake):
    # 指标网关已删除，vmagent 直连时序库：for=metrics 和其它未知用途一样拒绝
    client = await make_client(fake)
    try:
        agent = await add_user(fake, 'agent-prod', 'agent', 'Agent-pass-1')
        await fake.bind_agent(agent['id'], 'prod')
        headers = {'Authorization': basic('agent-prod', 'Agent-pass-1')}
        result = await client.get('/api/auth/verify?for=metrics', headers=headers)
        assert result.status == 403
        assert 'X-Kubedoor-Agent-Env' not in result.headers
        assert (await client.get('/api/auth/verify?for=unknown')).status == 403
        # Agent 账号仍可投递自定义告警
        assert (await client.get('/api/auth/verify?for=alert', headers=headers)).status == 204
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_bound_agent_disable_and_password_change_revoke_access(fake):
    client = await make_client(fake)
    try:
        agent = await add_user(fake, 'agent-prod', 'agent', 'Agent-pass-1')
        await fake.bind_agent(agent['id'], 'prod')
        headers = {'Authorization': basic('agent-prod', 'Agent-pass-1')}
        assert (await client.get('/ws?env=prod', headers=headers)).status == 200
        assert (await client.get('/api/auth/verify?for=alert', headers=headers)).status == 204
        await fake.update_user(agent['id'], enabled=False)
        assert (await client.get('/ws?env=prod', headers=headers)).status == 403
        assert (await client.get('/api/auth/verify?for=alert', headers=headers)).status == 401
        await fake.update_user(agent['id'], enabled=True)
        await fake.set_password(agent['id'], passwords.hash_password('Agent-pass-2'))
        assert (await client.get('/ws?env=prod', headers=headers)).status == 401
        current = {'Authorization': basic('agent-prod', 'Agent-pass-2')}
        assert (await client.get('/ws?env=prod', headers=current)).status == 200
        assert (await client.get('/ws?env=staging', headers=current)).status == 403
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_cluster_permissions_enforced_on_requests(fake):
    client = await make_client(fake)
    try:
        carol = await add_user(fake, 'carol', 'none', 'Carol-pass-1')
        await fake.set_clusters(carol['id'], {'prod': 'rw'}, 'test')
        assert (await login(client, 'carol', 'Carol-pass-1')).status == 200
        assert (await client.get('/api/agent/pods', params={'env': 'prod'})).status == 200
        assert (await client.get('/api/agent/pods', params={'env': 'staging'})).status == 403
        assert (await client.post('/api/scale', params={'env': 'prod'})).status == 200
        assert (await client.post('/api/scale', params={'env': 'staging'})).status == 403
        me = await (await client.get('/api/auth/me')).json()
        assert me['data']['cluster_permissions'] == {'prod': 'rw', 'staging': 'none'}
        # 操作权限表:{操作: 允许的集群权限级别}(默认 CoreDNS / Istio 修改只有管理员)
        operations = me['data']['operations']
        assert operations['workload.scale'] == ['rw', 'admin'] and operations['network.coredns'] == ['admin']
        # 改授权立即生效
        await fake.set_clusters(carol['id'], {'prod': 'read'}, 'test')
        denied = await client.post('/api/scale', params={'env': 'prod'})
        body = await denied.json()
        assert denied.status == 403 and body['code'] == 'operation_forbidden'
        assert body['message'] == '当前账号在集群 prod 是「只读」权限,不能执行「扩缩容」'
        # 集群「管理员」权限能改 CoreDNS,读写不能
        await fake.set_clusters(carol['id'], {'prod': 'admin', 'staging': 'rw'}, 'test')
        assert (await client.post('/api/agent/coredns/save', params={'env': 'prod'})).status == 200
        assert (await client.post('/api/agent/coredns/save', params={'env': 'staging'})).status == 403
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_anonymous_cross_site_and_browser_basic_are_rejected(fake):
    client = await make_client(fake)
    try:
        await add_user(fake, 'alice', 'read', 'Alice-pass-1')
        assert (await client.get('/api/agent/pods', params={'env': 'prod'})).status == 401
        # 脚本 / MCP 客户端可以用 Basic 认证
        scripted = await client.get('/api/agent/pods', params={'env': 'prod'},
                                    headers={'Authorization': basic('alice', 'Alice-pass-1')})
        assert scripted.status == 200 and (await scripted.json())['via'] == 'basic'
        # 浏览器缓存的 Basic 凭据不认(防跨站利用),必须走登录
        browser = await client.get('/api/agent/pods', params={'env': 'prod'},
                                   headers={'Authorization': basic('alice', 'Alice-pass-1'), 'Sec-Fetch-Mode': 'cors',
                                            'Sec-Fetch-Site': 'same-origin'})
        assert browser.status == 401
        assert (await login(client, 'alice', 'Alice-pass-1')).status == 200
        cross = await client.get('/api/agent/pods', params={'env': 'prod'}, headers={'Sec-Fetch-Site': 'cross-site'})
        assert cross.status == 403
        same = await client.get('/api/agent/pods', params={'env': 'prod'}, headers={'Sec-Fetch-Site': 'same-origin'})
        assert same.status == 200
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_internal_token_acts_as_named_user(fake):
    client = await make_client(fake)
    try:
        await add_user(fake, 'alice', 'read', 'Alice-pass-1')
        headers = {'X-Kubedoor-Token': TOKEN, 'X-User-Name': 'alice', 'X-User-Permission': 'rw'}
        assert (await client.get('/api/agent/pods', params={'env': 'prod'}, headers=headers)).status == 200
        assert (await client.post('/api/scale', params={'env': 'prod'}, headers=headers)).status == 403
        assert (await client.get('/api/agent/pods', params={'env': 'prod'},
                                 headers={'X-Kubedoor-Token': 'bad', 'X-User-Name': 'alice'})).status == 401
        # 只有 token 没有用户 = 系统调用(CronJob)
        system = await client.get('/api/cron_peak_data', headers={'X-Kubedoor-Token': TOKEN})
        assert system.status == 200
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_initial_password_only_blocks_password_entry_points(fake):
    client = await make_client(fake)
    try:
        guest = await add_user(fake, 'wecom-guest', 'read', 'Guest-pass-1', must_change=True)
        internal = {'X-Kubedoor-Token': TOKEN, 'X-User-Name': 'wecom-guest'}
        # AI 服务代表账号调用(企微机器人):不用这个账号的口令,不要求先改初始口令,权限照常按库里计算
        allowed = await client.get('/api/agent/pods', params={'env': 'prod'}, headers=internal)
        assert allowed.status == 200 and (await allowed.json())['via'] == 'internal'
        assert (await client.post('/api/scale', params={'env': 'prod'}, headers=internal)).status == 403
        # 用口令进来的照旧要先改:Basic(脚本)、nginx 的 verify、Web 登录后的会话
        password = {'Authorization': basic('wecom-guest', 'Guest-pass-1')}
        blocked = await client.get('/api/agent/pods', params={'env': 'prod'}, headers=password)
        assert blocked.status == 403 and (await blocked.json())['code'] == 'password_change_required'
        # MCP 只认独立 Token:用账号口令直接 401;还没改初始口令也不能生成 Token(见下一个用例)
        assert (await client.get('/api/auth/verify?for=mcp', headers=password)).status == 401
        assert (await login(client, 'wecom-guest', 'Guest-pass-1')).status == 200
        assert (await client.get('/api/auth/verify?for=session')).status == 403
        # 停用的账号内部调用也拒绝
        await fake.update_user(guest['id'], enabled=False)
        assert (await client.get('/api/agent/pods', params={'env': 'prod'}, headers=internal)).status == 403
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_verify_endpoint_for_nginx_auth_request(fake):
    client = await make_client(fake)
    try:
        await add_user(fake, 'alice', 'read', 'Alice-pass-1')
        assert (await client.get('/api/auth/verify?for=session')).status == 401
        alert = await client.get('/api/auth/verify?for=alert',
                                 headers={'Authorization': basic('Up4biLko1dNh', 'qCa22jDkfc9y')})
        assert alert.status == 204
        reader_alert = await client.get('/api/auth/verify?for=alert',
                                        headers={'Authorization': basic('alice', 'Alice-pass-1')})
        assert reader_alert.status == 403
        alice = await fake.get_user_by_name('alice')
        mcp_token = 'kd_mcp_' + 'a' * 40
        await fake.set_mcp_token(alice['id'], token_hash(mcp_token), 'alice')
        mcp = await client.get('/api/auth/verify?for=mcp',
                               headers={'Authorization': f'Bearer {mcp_token}'})
        assert mcp.status == 204 and mcp.headers['X-Kubedoor-User'] == 'alice'
        # MCP 不接受账号口令或会话 Cookie,只认独立 Token
        assert (await client.get('/api/auth/verify?for=mcp',
                                 headers={'Authorization': basic('alice', 'Alice-pass-1')})).status == 401
        assert (await client.get('/api/auth/verify?for=mcp')).status == 401
        assert (await client.get('/api/auth/verify?for=grafana',
                                 headers={'Authorization': basic('alice', 'Alice-pass-1')})).status == 401
        await login(client, 'alice', 'Alice-pass-1')
        grafana = await client.get('/api/auth/verify?for=grafana')
        assert grafana.status == 204 and grafana.headers['X-Kubedoor-Grafana-Role'] == 'Viewer'
        assert grafana.headers['X-Kubedoor-Role'] == 'read' and grafana.headers['X-Kubedoor-Clusters'] == '{}'
        cross = await client.get('/api/auth/verify?for=grafana', headers={'Sec-Fetch-Site': 'cross-site'})
        assert cross.status == 401
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_logout_and_password_change_revoke_sessions(fake):
    client = await make_client(fake)
    other = None
    try:
        await add_user(fake, 'alice', 'read', 'Alice-pass-1')
        assert (await login(client, 'alice', 'Alice-pass-1')).status == 200
        other = TestClient(client.server)
        await other.start_server()
        assert (await login(other, 'alice', 'Alice-pass-1')).status == 200
        changed = await client.post('/api/auth/password', json={'old_password': 'Alice-pass-1', 'new_password': 'Alice-pass-2'})
        assert changed.status == 200
        assert (await client.get('/api/auth/me')).status == 200  # 当前会话保留
        assert (await other.get('/api/auth/me')).status == 401  # 其它终端下线
        assert (await client.post('/api/auth/logout')).status == 200
        assert (await client.get('/api/auth/me')).status == 401
    finally:
        if other:
            await other.close()
        await client.close()


async def admin_client(fake):
    client = await make_client(fake)
    kubedoor = await fake.get_user_by_name('kubedoor')
    await fake.set_password(kubedoor['id'], passwords.hash_password('Admin-pass-1'))
    assert (await login(client, 'kubedoor', 'Admin-pass-1')).status == 200
    return client, kubedoor


@pytest.mark.asyncio
async def test_super_admin_cannot_be_managed_by_anyone(fake):
    client, kubedoor = await admin_client(fake)
    second = None
    try:
        uid = kubedoor['id']
        assert (await client.put(f'/api/admin/users/{uid}', json={'role': 'read'})).status == 403
        assert (await client.put(f'/api/admin/users/{uid}', json={'enabled': False})).status == 403
        assert (await client.delete(f'/api/admin/users/{uid}')).status == 403
        assert (await client.put(f'/api/admin/users/{uid}/password', json={'password': 'Other-pass-1'})).status == 403
        assert (await client.put(f'/api/admin/users/{uid}/clusters', json={'clusters': []})).status == 403
        assert (await client.post(f'/api/admin/users/{uid}/logout')).status == 403
        # 另一个管理员同样不能动 kubedoor
        await add_user(fake, 'ops-admin', 'admin', 'Ops-admin-1')
        second = TestClient(client.server)
        await second.start_server()
        assert (await login(second, 'ops-admin', 'Ops-admin-1')).status == 200
        assert (await second.put(f'/api/admin/users/{uid}/password', json={'password': 'Other-pass-1'})).status == 403
        assert (await second.delete(f'/api/admin/users/{uid}')).status == 403
    finally:
        if second:
            await second.close()
        await client.close()


@pytest.mark.asyncio
async def test_admin_user_management_rules(fake):
    client, _ = await admin_client(fake)
    try:
        created = await client.post('/api/admin/users', json={
            'username': 'bob', 'source': 'local', 'role': 'read', 'password': 'Bob-pass-12'})
        assert created.status == 200
        bob = (await created.json())['data']
        assert bob['must_change_password'] is True and 'password_hash' not in bob
        duplicate = await client.post('/api/admin/users', json={
            'username': 'BOB', 'source': 'local', 'role': 'read', 'password': 'Bob-pass-12'})
        assert duplicate.status == 409
        assert (await client.post('/api/admin/users', json={'username': 'x', 'source': 'ldap', 'role': 'agent'})).status == 400

        grant = await client.put(f"/api/admin/users/{bob['id']}/clusters",
                                 json={'clusters': [{'env': 'prod', 'permission': 'rw'}, {'env': 'staging', 'permission': 'none'}]})
        assert grant.status == 200
        bad = await client.put(f"/api/admin/users/{bob['id']}/clusters", json={'clusters': [{'env': 'prod', 'permission': 'owner'}]})
        assert bad.status == 400
        # 集群权限可以是「管理员」;全局角色可以是「集群管理员」(集群授权保留)
        admin_grant = await client.put(f"/api/admin/users/{bob['id']}/clusters",
                                       json={'clusters': [{'env': 'prod', 'permission': 'admin'}]})
        assert admin_grant.status == 200 and fake.grants[bob['id']] == {'prod': 'admin'}
        assert (await client.put(f"/api/admin/users/{bob['id']}", json={'role': 'cluster_admin'})).status == 200
        assert fake.grants[bob['id']] == {'prod': 'admin'} and fake.users[bob['id']]['role'] == 'cluster_admin'
        assert (await client.put(f"/api/admin/users/{bob['id']}", json={'role': 'owner'})).status == 400
        # 设为管理员后集群授权清空,且不能再指定
        assert (await client.put(f"/api/admin/users/{bob['id']}", json={'role': 'admin'})).status == 200
        assert fake.grants.get(bob['id']) is None
        refused = await client.put(f"/api/admin/users/{bob['id']}/clusters", json={'clusters': [{'env': 'prod', 'permission': 'read'}]})
        assert refused.status == 400

        agent = await fake.get_user_by_name('Up4biLko1dNh')
        assert (await client.delete(f"/api/admin/users/{agent['id']}")).status == 400  # 内置账号不能删
        reset = await client.put(f"/api/admin/users/{agent['id']}/password", json={'password': 'New-agent-pass-1'})
        assert reset.status == 200
        assert (await fake.get_user(agent['id']))[0]['must_change_password'] is False  # Agent 账号不需要改密

        me = await fake.get_user_by_name('kubedoor')
        assert (await client.put(f"/api/admin/users/{bob['id']}", json={'enabled': False})).status == 200
        assert (await client.delete(f"/api/admin/users/{bob['id']}")).status == 200
        assert me['builtin']
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_disabled_user_and_reset_password_kick_sessions(fake):
    client, _ = await admin_client(fake)
    user_client = TestClient(client.server)
    await user_client.start_server()
    try:
        alice = await add_user(fake, 'alice', 'read', 'Alice-pass-1')
        assert (await login(user_client, 'alice', 'Alice-pass-1')).status == 200
        assert (await client.put(f"/api/admin/users/{alice['id']}/password", json={'password': 'Reset-pass-1'})).status == 200
        assert (await user_client.get('/api/auth/me')).status == 401
        response = await login(user_client, 'alice', 'Reset-pass-1')
        assert (await response.json())['data']['must_change_password'] is True
        assert (await client.put(f"/api/admin/users/{alice['id']}", json={'enabled': False})).status == 200
        assert (await user_client.get('/api/auth/me')).status == 401
        assert (await login(user_client, 'alice', 'Reset-pass-1')).status == 403
    finally:
        await user_client.close()
        await client.close()


@pytest.mark.asyncio
async def test_non_admin_cannot_use_admin_api(fake):
    client = await make_client(fake)
    try:
        await add_user(fake, 'bob', 'rw', 'Bob-pass-12')
        await login(client, 'bob', 'Bob-pass-12')
        assert (await client.get('/api/admin/users')).status == 403
        assert (await client.post('/api/db/agent/collect', json={'env': 'prod'})).status == 403  # Agent 管理
        assert (await client.post('/api/scale', params={'env': 'prod'})).status == 200
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_ldap_login_auto_creates_user_with_default_role(fake, monkeypatch):
    client = await make_client(fake)
    try:
        calls = []

        def fake_authenticate(cfg, username, password):
            calls.append(username)
            return {'dn': f'uid={username},dc=x', 'username': username, 'display_name': 'Dave D', 'email': 'd@x'} \
                if password == 'Ldap-pass-1' else None

        monkeypatch.setattr(ldap_auth, 'authenticate', fake_authenticate)
        # LDAP 未启用:不存在的用户直接失败
        assert (await login(client, 'dave', 'Ldap-pass-1')).status == 401
        fake.settings['ldap'] = {**ldap_auth.DEFAULTS, 'enabled': True, 'default_role': 'none'}
        assert (await login(client, 'dave', 'bad-pass-1')).status == 401
        response = await login(client, 'dave', 'Ldap-pass-1')
        assert response.status == 200
        data = (await response.json())['data']
        assert data['source'] == 'ldap' and data['role'] == 'none' and data['display_name'] == 'Dave D'
        assert data['can_change_password'] is False
        # LDAP 用户不能在 KubeDoor 改密;本地同名账号优先于 LDAP
        assert (await client.post('/api/auth/password', json={'old_password': 'x', 'new_password': 'y'})).status == 400
        await add_user(fake, 'erin', 'read', 'Erin-local-1')
        assert (await login(client, 'erin', 'Ldap-pass-1')).status == 401
        assert 'erin' not in calls
        fake.settings['ldap']['auto_create'] = False
        assert (await login(client, 'frank', 'Ldap-pass-1')).status == 403
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_grafana_only_for_users_who_can_see_every_cluster(fake):
    client = await make_client(fake)
    try:
        dave = await add_user(fake, 'dave', 'read', 'Dave-pass-12')
        await fake.set_clusters(dave['id'], {'staging': 'none'}, 'test')
        response = await login(client, 'dave', 'Dave-pass-12')
        assert (await response.json())['data']['all_clusters'] is False
        # Grafana 的看板和 SQL 数据源做不到按集群隔离,有「无」权限集群的人不能用
        assert (await client.get('/api/auth/verify?for=grafana')).status == 403
        assert (await client.get('/api/auth/verify?for=session')).status == 204
        await fake.set_clusters(dave['id'], {}, 'test')
        assert (await client.get('/api/auth/verify?for=grafana')).status == 204
        assert (await (await client.get('/api/auth/me')).json())['data']['all_clusters'] is True
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_permission_policy_admin_api(fake, monkeypatch):
    from auth import admin_api

    audits = []
    monkeypatch.setattr(admin_api.audit, 'record_bg', lambda username, action, **kw: audits.append((username, action, kw)))
    client, _ = await admin_client(fake)
    user_client = TestClient(client.server)
    await user_client.start_server()
    try:
        await add_user(fake, 'bob', 'rw', 'Bob-pass-12')
        assert (await login(user_client, 'bob', 'Bob-pass-12')).status == 200
        assert (await user_client.get('/api/admin/permission-policy')).status == 403  # 只有系统管理员
        assert (await user_client.post('/api/scale', params={'env': 'prod'})).status == 200

        data = (await (await client.get('/api/admin/permission-policy')).json())['data']
        assert [d['key'] for d in data['definitions']][:3] == ['pod.shell', 'node.shell', 'pod.exec.view']
        assert data['policy'] == data['defaults'] and data['updated_at'] is None and data['version'] == 0
        assert 'find -delete' in data['policy']['commands']['danger'] and 'curl' in data['builtin_checks']

        ops, commands = data['policy']['ops'], data['policy']['commands']
        bad = await client.put('/api/admin/permission-policy', json={
            'ops': {**ops, 'workload.scale': {'read': True, 'rw': False, 'admin': True, 'approval': True}},
            'commands': commands})
        assert bad.status == 400 and '只读 ⊆ 读写 ⊆ 管理员' in (await bad.json())['message']
        bad = await client.put('/api/admin/permission-policy', json={'ops': ops, 'commands': {
            'view': commands['view'], 'danger': [*commands['danger'], 'rm -rf; reboot']}})
        assert bad.status == 400 and 'shell 元字符' in (await bad.json())['message']

        # 去掉读写列的扩缩容、加一个查看命令:立即生效,审计记差异
        ops['workload.scale']['rw'] = False
        saved = await client.put('/api/admin/permission-policy', json={
            'ops': ops, 'commands': {'view': [*commands['view'], 'jcmd'], 'danger': commands['danger']}})
        assert saved.status == 200
        saved_data = (await saved.json())['data']
        assert saved_data['policy']['ops']['workload.scale']['rw'] is False and saved_data['updated_at']
        assert saved_data['version'] > 0
        denied = await user_client.post('/api/scale', params={'env': 'prod'})
        assert denied.status == 403 and (await denied.json())['code'] == 'operation_forbidden'
        me = (await (await user_client.get('/api/auth/me')).json())['data']
        assert me['operations']['workload.scale'] == ['admin']
        policy_audits = [kw for _, action, kw in audits if action == 'permission.policy']
        assert len(policy_audits) == 1  # 校验失败的不记
        assert policy_audits[0]['detail'] == {
            'ops': {'workload.scale': {'name': '扩缩容', 'rw': {'from': True, 'to': False}}},
            'commands': {'view': ['+jcmd']}}
        again = (await (await client.get('/api/admin/permission-policy')).json())['data']
        assert again['policy']['commands']['view'][-1] == 'jcmd' and again['updated_by'] == 'kubedoor'
    finally:
        await user_client.close()
        await client.close()


@pytest.mark.asyncio
async def test_mcp_permission_policy_admin_api(fake, monkeypatch):
    from auth import admin_api

    audits = []
    monkeypatch.setattr(admin_api.audit, 'record_bg', lambda username, action, **kw: audits.append((username, action, kw)))
    client, _ = await admin_client(fake)
    user_client = TestClient(client.server)
    await user_client.start_server()
    try:
        await add_user(fake, 'bob', 'rw', 'Bob-pass-12')
        assert (await login(user_client, 'bob', 'Bob-pass-12')).status == 200
        assert (await user_client.get('/api/admin/mcp-permission-policy')).status == 403  # 只有系统管理员

        data = (await (await client.get('/api/admin/mcp-permission-policy')).json())['data']
        assert [d['key'] for d in data['definitions']['categories']] == ['query', 'change', 'generic', 'schedule']
        assert data['policy'] == data['defaults'] and data['updated_at'] is None and data['version'] == 0
        tools, skills = data['policy']['tools'], data['policy']['skills']

        bad = await client.put('/api/admin/mcp-permission-policy', json={
            'tools': {**tools, 'workload': {'read': True, 'rw': False, 'admin': True, 'approval': True}},
            'skills': skills})
        assert bad.status == 400 and '只读 ⊆ 读写 ⊆ 管理员' in (await bad.json())['message']
        bad = await client.put('/api/admin/mcp-permission-policy', json={'tools': tools, 'skills': {
            **skills, 'nope': {'read': True, 'rw': True, 'admin': True}}})
        assert bad.status == 400 and '未知的技能' in (await bad.json())['message']

        tools['workload']['rw'] = False
        saved = await client.put('/api/admin/mcp-permission-policy', json={'tools': tools, 'skills': skills})
        assert saved.status == 200
        saved_data = (await saved.json())['data']
        assert saved_data['policy']['tools']['workload']['rw'] is False and saved_data['version'] > 0
        audits_mcp = [kw for _, action, kw in audits if action == 'permission.mcp_policy']
        assert len(audits_mcp) == 1  # 校验失败的不记
        assert audits_mcp[0]['detail']['tools']['workload']['rw'] == {'from': True, 'to': False}
        again = (await (await client.get('/api/admin/mcp-permission-policy')).json())['data']
        assert again['policy']['tools']['workload']['rw'] is False and again['updated_by'] == 'kubedoor'
    finally:
        await user_client.close()
        await client.close()


# ---------------------------------------------------------------------------
# 登录与安全(「系统管理 → 通用配置」):每次用时取,页面上改了不用重启 master
# ---------------------------------------------------------------------------
@pytest.fixture
def settings(monkeypatch):
    """覆盖通用配置的生效值;没覆盖的 key 用 general_settings 自己的值(快照没加载时是默认值)"""
    import general_settings

    values = {}
    real = general_settings.value
    monkeypatch.setattr(general_settings, 'value', lambda name: values[name] if name in values else real(name))
    return values


@pytest.mark.asyncio
async def test_agent_auth_required_follows_general_settings(fake, settings):
    client = await make_client(fake)
    try:
        settings['agent_auth_required'] = True
        assert (await client.get('/ws', params={'env': 'prod'})).status == 401
        # 升级过渡期在页面上关掉「Agent 连接必须带账号」:马上生效,不带账号的旧 agent 也能连
        settings['agent_auth_required'] = False
        anonymous = await client.get('/ws', params={'env': 'prod'})
        assert anonymous.status == 200 and (await anonymous.json())['user'] == 'anonymous-agent'
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_cookie_secure_and_session_lifetime_follow_general_settings(fake, settings):
    client = await make_client(fake)
    try:
        await add_user(fake, 'alice', 'read', 'Alice-pass-1')
        settings.update(auth_cookie_secure='true', auth_remember_days=2)
        response = await login(client, 'alice', 'Alice-pass-1', remember=True)
        assert response.status == 200
        cookie = response.cookies['kubedoor_session']
        assert cookie['secure'] and cookie['max-age'] == str(2 * 86400)

        settings.update(auth_cookie_secure='false', auth_session_hours=1.5)
        response = await login(client, 'alice', 'Alice-pass-1')
        cookie = response.cookies['kubedoor_session']
        assert not cookie['secure'] and not cookie['max-age']  # 没勾「记住我」是会话 Cookie
        lifetimes = {s['expires_at'] - s['created_at'] for s in fake.sessions.values()}
        assert lifetimes == {timedelta(days=2), timedelta(hours=1.5)}

        # auto:按这次请求是不是 HTTPS(经 nginx 时看 X-Forwarded-Proto)
        settings['auth_cookie_secure'] = 'auto'
        assert not (await login(client, 'alice', 'Alice-pass-1')).cookies['kubedoor_session']['secure']
        https = await client.post('/api/auth/login', json={'username': 'alice', 'password': 'Alice-pass-1'},
                                  headers={'X-Forwarded-Proto': 'https'})
        assert https.status == 200 and https.cookies['kubedoor_session']['secure']
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_store_session_lifetime_and_idle_timeout_follow_general_settings(monkeypatch, settings):
    from auth import store as store_module

    monkeypatch.setattr(store_module.db, 'pg_execute', AsyncMock(return_value='DELETE 0'))
    real_store = store_module.AuthStore()
    settings.update(auth_session_hours=1.5, auth_remember_days=2)
    assert (await real_store.create_session(1, False, '10.0.0.1', 'ua'))[1] == timedelta(hours=1.5)
    assert (await real_store.create_session(1, True, '10.0.0.1', 'ua'))[1] == timedelta(days=2)

    now = datetime.now(timezone.utc)
    row = {'token_hash': 'h', 'user_id': 1, 'created_at': now - timedelta(hours=3),
           'last_seen_at': now - timedelta(hours=2), 'expires_at': now + timedelta(hours=5), 'remember': False}
    monkeypatch.setattr(store_module.db, 'pg_fetchrow', AsyncMock(return_value=row))
    settings['auth_idle_hours'] = 3
    assert await real_store.resolve_session('token') is not None
    real_store._sessions.clear()
    # 调小空闲超时:已有会话下一次校验就按新值失效
    settings['auth_idle_hours'] = 1
    assert await real_store.resolve_session('token') is None
    # 不大于 0 表示不限
    settings['auth_idle_hours'] = 0
    assert await real_store.resolve_session('token') is not None
    await asyncio.gather(*real_store._tasks)  # 等回写 last_seen_at 的后台任务做完,下面只看清理语句
    await real_store.cleanup_sessions()
    assert store_module.db.pg_execute.await_args.args[-1] == timedelta(days=36500)
    settings['auth_idle_hours'] = 4
    await real_store.cleanup_sessions()
    assert store_module.db.pg_execute.await_args.args[-1] == timedelta(hours=4)


def test_login_limiter_reads_general_settings_when_not_fixed(settings):
    now = [1000.0]
    limiter = LoginLimiter(clock=lambda: now[0])
    settings.update(auth_login_max_failures=2, auth_lock_minutes=1)
    limiter.failure('alice', '10.0.0.1')
    assert limiter.retry_after('alice', '10.0.0.1') == 0
    limiter.failure('alice', '10.0.0.1')
    assert limiter.retry_after('alice', '10.0.0.1') == 61  # 锁 1 分钟
    now[0] += 61
    assert limiter.retry_after('alice', '10.0.0.1') == 0
    # 改成 5 次:马上按新值,第 5 次失败才锁
    settings['auth_login_max_failures'] = 5
    for _ in range(4):
        limiter.failure('bob', '10.0.0.2')
    assert limiter.retry_after('bob', '10.0.0.2') == 0
    limiter.failure('bob', '10.0.0.2')
    assert limiter.retry_after('bob', '10.0.0.2') == 61


@pytest.mark.asyncio
async def test_mcp_token_is_the_only_way_to_access_mcp(fake):
    client = await make_client(fake)
    try:
        await add_user(fake, 'alice', 'rw', 'Alice-pass-1')
        assert (await login(client, 'alice', 'Alice-pass-1')).status == 200

        status = (await (await client.get('/api/auth/mcp-token')).json())['data']
        assert status['exists'] is False and status['created_at'] is None

        created = await client.post('/api/auth/mcp-token')
        assert created.status == 200
        token = (await created.json())['data']['token']
        assert token.startswith('kd_mcp_')
        status = (await (await client.get('/api/auth/mcp-token')).json())['data']
        assert status['exists'] is True and status['created_at']

        # Bearer Token 可以过 MCP 的 auth_request
        ok = await client.get('/api/auth/verify', params={'for': 'mcp'},
                              headers={'Authorization': f'Bearer {token}'})
        assert ok.status == 204 and ok.headers['X-Kubedoor-User'] == 'alice'
        status = (await (await client.get('/api/auth/mcp-token')).json())['data']
        assert status['last_used_at']

        # 账号口令、会话 Cookie、错误 Token 都不行
        basic_auth = await client.get('/api/auth/verify', params={'for': 'mcp'},
                                      headers={'Authorization': basic('alice', 'Alice-pass-1')})
        assert basic_auth.status == 401
        cookie = await client.get('/api/auth/verify', params={'for': 'mcp'})
        assert cookie.status == 401
        wrong = await client.get('/api/auth/verify', params={'for': 'mcp'},
                                 headers={'Authorization': 'Bearer kd_mcp_' + 'x' * 40})
        assert wrong.status == 401

        # 重新生成后旧 Token 立刻失效
        rotated = (await (await client.post('/api/auth/mcp-token')).json())['data']['token']
        assert rotated != token
        assert (await client.get('/api/auth/verify', params={'for': 'mcp'},
                                 headers={'Authorization': f'Bearer {token}'})).status == 401
        assert (await client.get('/api/auth/verify', params={'for': 'mcp'},
                                 headers={'Authorization': f'Bearer {rotated}'})).status == 204

        # Token 不能用来登录 Web 或调其它接口(用没有 Cookie 的新客户端验证)
        token_client = TestClient(TestServer(client.server.app))
        await token_client.start_server()
        try:
            me = await token_client.get('/api/auth/me', headers={'Authorization': f'Bearer {rotated}'})
            assert me.status == 401
        finally:
            await token_client.close()

        # 撤销后立即失效
        assert (await client.delete('/api/auth/mcp-token')).status == 200
        assert (await client.get('/api/auth/verify', params={'for': 'mcp'},
                                 headers={'Authorization': f'Bearer {rotated}'})).status == 401
        assert (await (await client.get('/api/auth/mcp-token')).json())['data']['exists'] is False

        # Basic 认证不能管理 Token
        basic_client = TestClient(TestServer(client.server.app))
        await basic_client.start_server()
        try:
            denied = await basic_client.get('/api/auth/mcp-token',
                                            headers={'Authorization': basic('alice', 'Alice-pass-1')})
            assert denied.status == 403 and (await denied.json())['code'] == 'session_required'
        finally:
            await basic_client.close()

        # 还没改初始口令的账号不能生成 Token
        await add_user(fake, 'newbie', 'read', 'Newbie-pass-1', must_change=True)
        newbie = TestClient(TestServer(client.server.app))
        await newbie.start_server()
        try:
            assert (await login(newbie, 'newbie', 'Newbie-pass-1')).status == 200
            blocked = await newbie.post('/api/auth/mcp-token')
            assert blocked.status == 403 and (await blocked.json())['code'] == 'password_change_required'
        finally:
            await newbie.close()
    finally:
        await client.close()
