"""集群网络架构说明（给 AI 助手排障用）。

- 配置存 auth_settings（key=cluster_architecture），只有系统管理员能看和改。
- 一套说明可以绑定多个集群：同一个业务的生产 / 测试环境架构一样时共用一份，避免重复维护。
- AI 经 GET /api/ai/internal/cluster-architecture?env= 调用（内部 token + X-User-Name，对该集群只读及以上）。
- 说明是管理员维护的，不是实时探测；AI 用它当地图，再用 istio_routes / ingresses 核对实时路由。

模块里的函数：
  merged / normalize_config / public_config / changed_items / load_config
  group_for / summary_for
  register_routes
"""

import copy
import json
import re
from datetime import datetime, timezone

from aiohttp import web
from loguru import logger

from auth import audit, principal_of
from auth.context import client_ip
from auth.store import store
from func_manager import ext_api
from func_manager.ext_api import ExtApiError
from tracing import fields as trace_fields

SETTING_KEY = 'cluster_architecture'
AUDIT_UPDATE = 'cluster_architecture.update'
NOT_CONFIGURED = ('当前集群还没有网络架构说明；请管理员在「系统管理 → AI助手 → 网络架构」里填写。'
                  '可以用 istio_routes / ingresses 查实时路由。')
DISABLED = '网络架构说明未启用；请管理员在「系统管理 → AI助手 → 网络架构」里开启。'
MAX_SUMMARY_CHARS = 300
MAX_ARCHITECTURE_CHARS = 20000
MAX_GROUPS = 200
MAX_ENVS_PER_GROUP = 100
MAX_CONFIG_CHARS = 1024 * 1024
DEFAULTS = {'enabled': True, 'groups': []}
_ID = re.compile(r'[a-z][a-z0-9_-]{0,31}')
_ENV = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}')
_CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_CONTROL_MULTILINE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')

CLIENTS = web.AppKey('cluster_architecture_clients', dict)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _text(value, label, max_len, multiline=False, required=False):
    if value is None:
        text = ''
    elif not isinstance(value, str):
        raise ValueError(f'{label}要是文字')
    else:
        text = value.replace('\r\n', '\n').replace('\r', '\n').strip()
    if required and not text:
        raise ValueError(f'{label}不能为空')
    if len(text) > max_len:
        raise ValueError(f'{label}最长 {max_len} 个字符')
    pattern = _CONTROL_MULTILINE if multiline else _CONTROL
    if pattern.search(text):
        raise ValueError(f'{label}不能有控制字符')
    if not multiline and ('\n' in text or '\r' in text):
        raise ValueError(f'{label}不能换行')
    return text


def _first_line(text, limit):
    for line in (text or '').splitlines():
        # 摘要是给人看的，不保留 Markdown 标题的 #
        line = line.strip().lstrip('#').strip()
        if line:
            return line[:limit]
    return ''


def merged_group(item):
    item = item if isinstance(item, dict) else {}
    envs = item.get('envs')
    envs = envs if isinstance(envs, list) else []
    return {
        'id': str(item.get('id') or ''),
        'name': str(item.get('name') or ''),
        'envs': [str(env) for env in envs if env],
        'summary': str(item.get('summary') or ''),
        'architecture': str(item.get('architecture') or ''),
        # 正文是否发给 AI：关闭后只发摘要；旧配置没有这个键，按开启处理
        'architecture_enabled': bool(item.get('architecture_enabled', True)),
        'updated_by': str(item.get('updated_by') or ''),
        'updated_at': str(item.get('updated_at') or ''),
    }


def merged(stored):
    """存库的配置补上默认值（深拷贝）"""
    stored = stored if isinstance(stored, dict) else {}
    cfg = copy.deepcopy(DEFAULTS)
    if 'enabled' in stored:
        cfg['enabled'] = bool(stored['enabled'])
    groups = stored.get('groups')
    cfg['groups'] = [merged_group(item) for item in groups if isinstance(item, dict)] if isinstance(groups, list) else []
    return cfg


def _group(item, index):
    if not isinstance(item, dict):
        raise ValueError(f'第 {index + 1} 套网络架构说明格式不正确')
    gid = _text(item.get('id'), f'第 {index + 1} 套说明的 ID', 32)
    if not _ID.fullmatch(gid):
        raise ValueError(f'第 {index + 1} 套说明的 ID 只能是小写字母开头的字母、数字、_ 或 -，最长 32 个字符')
    envs = item.get('envs')
    if isinstance(envs, str):
        envs = [envs]
    if not isinstance(envs, list) or not envs:
        raise ValueError(f'第 {index + 1} 套说明至少选择一个集群')
    if len(envs) > MAX_ENVS_PER_GROUP:
        raise ValueError(f'第 {index + 1} 套说明最多绑定 {MAX_ENVS_PER_GROUP} 个集群')
    clean_envs = []
    for env in envs:
        if not isinstance(env, str) or not _ENV.fullmatch(env):
            raise ValueError(f'第 {index + 1} 套说明的集群名不合法：{str(env)[:80] or "空"}')
        if env not in clean_envs:
            clean_envs.append(env)
    name = _text(item.get('name'), f'第 {index + 1} 套说明的名称', 50)
    architecture = _text(item.get('architecture'), f'第 {index + 1} 套说明的正文', MAX_ARCHITECTURE_CHARS,
                         multiline=True)
    # 摘要可以分行（入口链路一行、例外一行）；AI 每轮上下文里按行缩进展示（kubedoor-ai runtime.build_turn_context）
    summary = _text(item.get('summary'), f'第 {index + 1} 套说明的摘要', MAX_SUMMARY_CHARS, multiline=True)
    if not summary:
        summary = _first_line(architecture, MAX_SUMMARY_CHARS)
    architecture_enabled = item.get('architecture_enabled', True)
    if not isinstance(architecture_enabled, bool):
        raise ValueError(f'第 {index + 1} 套说明的「正文」开关要是 true 或 false')
    return {'id': gid, 'name': name, 'envs': clean_envs, 'summary': summary, 'architecture': architecture,
            'architecture_enabled': architecture_enabled}


def normalize_config(raw, existing=None, updated_by=''):
    """校验并规范化页面提交的配置；没传的顶层键沿用原值。

    同一个集群只能出现在一套说明里；内容没变的说明保留 updated_by / updated_at，变了的重新记。
    """
    if not isinstance(raw, dict):
        raise ValueError('配置格式不正确')
    old = merged(existing)
    enabled = raw.get('enabled', old['enabled'])
    if not isinstance(enabled, bool):
        raise ValueError('「启用」要是 true 或 false')
    raw_groups = raw.get('groups', old['groups'])
    if not isinstance(raw_groups, list):
        raise ValueError('网络架构说明要是列表')
    if len(raw_groups) > MAX_GROUPS:
        raise ValueError(f'网络架构说明最多 {MAX_GROUPS} 套')
    old_by_id = {item['id']: item for item in old['groups']}
    groups, seen_ids, seen_envs = [], set(), {}
    for index, item in enumerate(raw_groups):
        # 老客户端 / 旧页面提交时没带正文开关：沿用这套说明原来的值，不要悄悄把正文打开
        if isinstance(item, dict) and 'architecture_enabled' not in item:
            previous = old_by_id.get(str(item.get('id') or ''))
            if previous is not None:
                item = {**item, 'architecture_enabled': previous.get('architecture_enabled', True)}
        group = _group(item, index)
        if group['id'] in seen_ids:
            raise ValueError(f'网络架构说明 {group["id"]} 重复了')
        seen_ids.add(group['id'])
        for env in group['envs']:
            if env in seen_envs:
                raise ValueError(f'集群 {env} 已经绑定在说明 {seen_envs[env]} 里；一个集群只能属于一套说明')
            seen_envs[env] = group['id']
        old_group = old_by_id.get(group['id'])
        content = ('name', 'envs', 'summary', 'architecture', 'architecture_enabled')
        if old_group and all(group[key] == old_group.get(key) for key in content):
            group['updated_by'] = old_group.get('updated_by') or ''
            group['updated_at'] = old_group.get('updated_at') or ''
        else:
            group['updated_by'] = updated_by
            group['updated_at'] = _now()
        groups.append(group)
    cfg = {'enabled': enabled, 'groups': groups}
    if len(json.dumps(cfg, ensure_ascii=False)) > MAX_CONFIG_CHARS:
        raise ValueError('配置太大（序列化后最多 1MB），请精简说明')
    return cfg


def public_config(stored):
    """页面看的配置；这里没有密码，原样返回（补默认值）"""
    return merged(stored)


def changed_items(existing, stored):
    """改了哪些项（审计用，只有名称，不含正文）"""
    old, new = merged(existing), merged(stored)
    changed = []
    if old['enabled'] != new['enabled']:
        changed.append('enabled')
    old_by_id = {item['id']: item for item in old['groups']}
    new_by_id = {item['id']: item for item in new['groups']}
    content = ('name', 'envs', 'summary', 'architecture', 'architecture_enabled')
    for gid in [*new_by_id, *[item for item in old_by_id if item not in new_by_id]]:
        a, b = old_by_id.get(gid), new_by_id.get(gid)
        if a is None or b is None or any(a.get(key) != b.get(key) for key in content):
            changed.append(f'groups.{gid}')
    return changed


async def load_config():
    """读配置（补上默认值）；读库失败抛 ExtApiError 503"""
    try:
        stored = await store.get_setting(SETTING_KEY, {}) or {}
    except Exception as exc:
        logger.error(f'读取网络架构说明失败: {type(exc).__name__}')
        raise ExtApiError(503, '读取网络架构说明失败，请稍后重试', 'config_unavailable') from exc
    return merged(stored)


def group_for(cfg, env):
    """当前集群绑定的那套说明；没有返回 None"""
    for group in (cfg or {}).get('groups') or []:
        if env in (group.get('envs') or []):
            return group
    return None


def summary_for(cfg, env):
    """每轮上下文里只放摘要，不放全文；总开关关着时不给"""
    if not (cfg or {}).get('enabled', True):
        return ''
    group = group_for(cfg, env)
    if not group:
        return ''
    summary = (group.get('summary') or '').strip()
    if summary:
        return summary[:MAX_SUMMARY_CHARS]
    return _first_line(group.get('architecture') or '', MAX_SUMMARY_CHARS)


def full_text_enabled(cfg, env):
    """正文能不能给 AI：总开关开着、这套说明的正文开关开着、正文不为空。

    关着时每轮仍然给摘要（summary_for），只是 cluster_architecture 不返回正文，
    上下文里也不再提示「全文用 cluster_architecture 查看」。
    """
    if not (cfg or {}).get('enabled', True):
        return False
    group = group_for(cfg, env)
    return bool(group and group.get('architecture_enabled', True)
                and (group.get('architecture') or '').strip())


async def clusters_known(request):
    """KubeDoor 已登记的集群（k8s_agent_status）和在线状态，按 env 排序"""
    aliases = await trace_fields.load_aliases()
    clients = request.app.get(CLIENTS) or {}
    envs = sorted(set(aliases) | set(clients))
    return [{'env': env, 'aliases': list(aliases.get(env) or []),
             'online': bool((clients.get(env) or {}).get('online'))} for env in envs]


async def _read_body(request):
    if not request.body_exists:
        return {}
    try:
        body = await request.json()
    except Exception:
        raise ExtApiError(400, '请求体要是 JSON 对象', 'invalid_request') from None
    if not isinstance(body, dict):
        raise ExtApiError(400, '请求体要是 JSON 对象', 'invalid_request')
    return body


def _fail(exc):
    return ext_api.fail(exc.status, exc.message, exc.code, getattr(exc, 'data', None))


async def _payload(request, row):
    data = public_config(row['value'] if row else {})
    data.update({
        'clusters_known': await clusters_known(request),
        'updated_by': row['updated_by'] if row else None,
        'updated_at': ext_api.iso(row['updated_at']) if row else None,
    })
    return data


async def get_config(request):
    row = await store.get_setting_row(SETTING_KEY)
    return web.json_response({'success': True, 'data': await _payload(request, row)})


async def put_config(request):
    """保存整份配置；审计只记改了哪些项"""
    principal = principal_of(request)
    try:
        body = await _read_body(request)
        existing = await store.get_setting(SETTING_KEY, {}) or {}
        cfg = normalize_config(body, existing, updated_by=principal.username)
        row = await store.put_setting_row(SETTING_KEY, cfg, principal.username)
        audit.record_bg(principal.username, AUDIT_UPDATE, ip=client_ip(request),
                        detail={'changed': changed_items(existing, cfg)})
        return web.json_response({'success': True, 'data': await _payload(request, row)})
    except (ValueError, ExtApiError) as exc:
        return _fail(exc) if isinstance(exc, ExtApiError) else ext_api.fail(400, str(exc), 'invalid_request')


async def put_group(request):
    """新增或替换一套说明（按 id）；其他说明不动"""
    principal = principal_of(request)
    gid = (request.match_info.get('group_id') or '').strip()
    try:
        body = await _read_body(request)
        body['id'] = gid
        existing = await store.get_setting(SETTING_KEY, {}) or {}
        old = merged(existing)
        groups = [item for item in old['groups'] if item['id'] != gid] + [body]
        cfg = normalize_config({**old, 'groups': groups}, existing, updated_by=principal.username)
        row = await store.put_setting_row(SETTING_KEY, cfg, principal.username)
        audit.record_bg(principal.username, AUDIT_UPDATE, ip=client_ip(request),
                        detail={'changed': [f'groups.{gid}']})
        return web.json_response({'success': True, 'data': await _payload(request, row)})
    except (ValueError, ExtApiError) as exc:
        return _fail(exc) if isinstance(exc, ExtApiError) else ext_api.fail(400, str(exc), 'invalid_request')


async def delete_group(request):
    principal = principal_of(request)
    gid = (request.match_info.get('group_id') or '').strip()
    existing = await store.get_setting(SETTING_KEY, {}) or {}
    old = merged(existing)
    groups = [item for item in old['groups'] if item['id'] != gid]
    if len(groups) == len(old['groups']):
        return ext_api.fail(404, '没有这套网络架构说明', 'not_found')
    try:
        cfg = normalize_config({**old, 'groups': groups}, existing, updated_by=principal.username)
        row = await store.put_setting_row(SETTING_KEY, cfg, principal.username)
        audit.record_bg(principal.username, AUDIT_UPDATE, ip=client_ip(request),
                        detail={'changed': [f'groups.{gid}']})
        return web.json_response({'success': True, 'data': await _payload(request, row)})
    except (ValueError, ExtApiError) as exc:
        return _fail(exc) if isinstance(exc, ExtApiError) else ext_api.fail(400, str(exc), 'invalid_request')


async def ai_get(request):
    """AI 内部接口：按当前集群返回一套说明；没有 / 没启用返回 not_configured"""
    env = (request.query.get('env') or '').strip()
    try:
        principal = ext_api.trusted_principal(request)
        if not env:
            raise ExtApiError(400, '缺少集群参数 env', 'invalid_request')
        if not principal.can_read(env):
            raise ExtApiError(403, f'没有集群 {env} 的访问权限', 'permission_denied')
        cfg = await load_config()
        if not cfg['enabled']:
            raise ExtApiError(400, DISABLED, 'not_configured')
        group = group_for(cfg, env)
        if not group:
            raise ExtApiError(400, NOT_CONFIGURED, 'not_configured')
        summary = summary_for(cfg, env)
        # 正文开关关着：只返回摘要，正文不发给模型；摘要也没有时按未配置处理
        if not group.get('architecture_enabled', True):
            if not summary:
                raise ExtApiError(400, NOT_CONFIGURED, 'not_configured')
            data = {
                'env': env,
                'group_id': group['id'],
                'name': group.get('name') or '',
                'summary': summary,
                'architecture': '',
                'architecture_enabled': False,
                'updated_by': group.get('updated_by') or '',
                'updated_at': group.get('updated_at') or '',
            }
            return await ext_api.json_response({'success': True, 'data': data}, large=True)
        if not (group.get('architecture') or '').strip():
            raise ExtApiError(400, NOT_CONFIGURED, 'not_configured')
        data = {
            'env': env,
            'group_id': group['id'],
            'name': group.get('name') or '',
            'summary': summary,
            'architecture': group['architecture'],
            'architecture_enabled': True,
            'updated_by': group.get('updated_by') or '',
            'updated_at': group.get('updated_at') or '',
        }
        return await ext_api.json_response({'success': True, 'data': data}, large=True)
    except ExtApiError as exc:
        return _fail(exc)
    except Exception as exc:
        logger.error(f'读取网络架构说明失败: {type(exc).__name__}')
        return ext_api.fail(500, '读取网络架构说明失败，请联系管理员看 master 日志', 'internal_error')


def register_routes(app, clients=None):
    """clients：master 的 agent 连接表（kubedoor-master.py 的 clients），用来给页面标集群在线状态"""
    app[CLIENTS] = clients if clients is not None else {}
    app.router.add_get('/api/admin/cluster-architecture', get_config)
    app.router.add_put('/api/admin/cluster-architecture', put_config)
    app.router.add_put('/api/admin/cluster-architecture/{group_id}', put_group)
    app.router.add_delete('/api/admin/cluster-architecture/{group_id}', delete_group)
    app.router.add_get('/api/ai/internal/cluster-architecture', ai_get)
