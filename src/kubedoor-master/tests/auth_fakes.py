"""认证相关测试共用的内存版用户库(替代 auth.store.AuthStore 里访问数据库的部分)。"""

import itertools
import secrets
from datetime import datetime, timezone

from auth import store as store_module
from auth.principal import make_principal
from auth.store import AuthStore, token_hash


class FakeStore(AuthStore):
    def __init__(self):
        super().__init__()
        self.users = {}
        self.grants = {}
        self.agent_bindings = {}
        self.sessions = {}
        self.settings = {}
        self.mcp_tokens = {}
        self.setting_meta = {}
        self._ids = itertools.count(1)

    # ---- 用户 ----
    async def get_user(self, user_id):
        user = self.users.get(user_id)
        return (dict(user), dict(self.grants.get(user_id, {}))) if user else (None, {})

    async def get_user_by_name(self, username):
        for user in self.users.values():
            if user['username'].lower() == username.lower():
                return dict(user)
        return None

    async def get_clusters(self, user_id):
        return dict(self.grants.get(user_id, {}))

    async def agent_env(self, user_id):
        return self.agent_bindings.get(user_id)

    async def bind_agent(self, user_id, env):
        user = self.users.get(user_id)
        if user is None or user['role'] != 'agent' or self.agent_bindings.get(user_id, env) != env:
            raise ValueError('账号不是 Agent 账号,或已经绑定其它集群')
        self.agent_bindings[user_id] = env
        self.invalidate_user(user_id)

    async def principal_for(self, user_id, via, session_hash=None, must_change=None):
        user, clusters = await self.get_user(user_id)
        if user is None or not user['enabled']:
            return None
        return make_principal(user, clusters, via=via, session_hash=session_hash, must_change=must_change)

    async def list_users(self):
        result = []
        for user in self.users.values():
            item = dict(user)
            item['clusters'] = dict(self.grants.get(user['id'], {}))
            item['session_count'] = sum(1 for s in self.sessions.values() if s['user_id'] == user['id'])
            result.append(item)
        return result

    async def create_user(self, username, source, role, password_hash=None, display_name='', email='',
                          enabled=True, comment='', builtin=False, must_change=False, password_default=False):
        if await self.get_user_by_name(username):
            return None
        user_id = next(self._ids)
        self.users[user_id] = {
            'id': user_id, 'username': username, 'source': source, 'role': role, 'password_hash': password_hash,
            'display_name': display_name, 'email': email, 'enabled': enabled, 'builtin': builtin,
            'must_change_password': must_change, 'password_default': password_default,
            'last_login_at': None, 'last_login_ip': '', 'comment': comment,
            'created_at': datetime.now(timezone.utc), 'updated_at': datetime.now(timezone.utc),
        }
        return dict(self.users[user_id])

    async def update_user(self, user_id, **fields):
        self.users[user_id].update(fields)
        if fields.get('role') in ('admin', 'agent'):
            self.grants.pop(user_id, None)
        self.invalidate_user(user_id)

    async def delete_user(self, user_id):
        if not self.users[user_id]['builtin']:
            self.users.pop(user_id)
            self.grants.pop(user_id, None)
            self.agent_bindings.pop(user_id, None)
            for key in [k for k, s in self.sessions.items() if s['user_id'] == user_id]:
                self.sessions.pop(key)

    async def set_password(self, user_id, password_hash, must_change=False, default=False):
        self.users[user_id].update(password_hash=password_hash, must_change_password=must_change,
                                   password_default=default)
        self.invalidate_user(user_id)

    async def update_profile(self, user_id, display_name=None, email=None):
        if display_name is not None:
            self.users[user_id]['display_name'] = display_name
        if email is not None:
            self.users[user_id]['email'] = email

    async def set_clusters(self, user_id, grants, updated_by):
        self.grants[user_id] = dict(grants)
        self.invalidate_user(user_id)

    async def record_login(self, user_id, ip):
        self.users[user_id]['last_login_ip'] = ip

    # ---- 会话 ----
    async def create_session(self, user_id, remember, ip, user_agent):
        token = secrets.token_urlsafe(32)
        lifetime = store_module.session_lifetime(remember)
        now = datetime.now(timezone.utc)
        self.sessions[token_hash(token)] = {
            'token_hash': token_hash(token), 'user_id': user_id, 'created_at': now, 'last_seen_at': now,
            'expires_at': now + lifetime, 'remember': remember,
        }
        return token, lifetime

    async def resolve_session(self, token):
        session = self.sessions.get(token_hash(token or ''))
        if session is None or session['expires_at'] <= datetime.now(timezone.utc):
            return None
        return dict(session)

    async def delete_session(self, key):
        self.sessions.pop(key, None)

    async def delete_user_sessions(self, user_id, keep=None):
        for key in [k for k, s in self.sessions.items() if s['user_id'] == user_id and k != keep]:
            self.sessions.pop(key)

    # ---- MCP Token ----
    async def mcp_token_status(self, user_id):
        row = self.mcp_tokens.get(user_id)
        return dict(row) if row else None

    async def get_user_by_mcp_token(self, token_hash_value):
        for user_id, row in self.mcp_tokens.items():
            if row['token_hash'] == token_hash_value:
                return await self.get_user(user_id)
        return None, {}

    async def set_mcp_token(self, user_id, token_hash_value, username):
        now = datetime.now(timezone.utc)
        row = self.mcp_tokens.get(user_id)
        created = row['created_at'] if row else now
        self.mcp_tokens[user_id] = {
            'user_id': user_id, 'token_hash': token_hash_value, 'created_at': created,
            'last_used_at': None, 'created_by': username,
        }
        for key, (_, uid) in list(self._mcp_tokens.items()):
            if uid == user_id:
                self._mcp_tokens.pop(key, None)
        return dict(self.mcp_tokens[user_id])

    async def delete_mcp_token(self, user_id):
        for key, (_, uid) in list(self._mcp_tokens.items()):
            if uid == user_id:
                self._mcp_tokens.pop(key, None)
        return self.mcp_tokens.pop(user_id, None) is not None

    async def touch_mcp_token(self, user_id):
        row = self.mcp_tokens.get(user_id)
        if row is not None:
            row['last_used_at'] = datetime.now(timezone.utc)

    # ---- 设置 ----
    async def get_setting(self, key, default=None):
        return self.settings.get(key, default)

    async def put_setting(self, key, value, updated_by):
        self.settings[key] = value

    async def get_setting_row(self, key):
        if key not in self.settings:
            return None
        return {'value': self.settings[key], **self.setting_meta.get(key, {'updated_by': '', 'updated_at': None})}

    async def put_setting_row(self, key, value, updated_by):
        self.settings[key] = value
        self.setting_meta[key] = {'updated_by': updated_by, 'updated_at': datetime.now(timezone.utc)}
        return await self.get_setting_row(key)


def install(monkeypatch, fake):
    """把各模块里引用的 store 单例换成内存版。"""
    from auth import admin_api, authn, handlers, middleware, seed

    for module in (store_module, admin_api, authn, handlers, middleware, seed):
        monkeypatch.setattr(module, 'store', fake)
    return fake
