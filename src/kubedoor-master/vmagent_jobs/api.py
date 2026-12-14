"""「系统管理 → 采集任务配置」的接口：vmagent 额外抓取任务（公共 + 每个集群独立）的保存与下发。

- GET /api/admin/vmagent-jobs：公共任务、每个集群的独立任务、各集群最近一次下发是否和当前配置一致
- PUT /api/admin/vmagent-jobs/common：{"yaml": "..."} 保存公共任务
- PUT /api/admin/vmagent-jobs/clusters/{env}：{"yaml": "..."} 保存这个集群的独立任务
- DELETE /api/admin/vmagent-jobs/clusters/{env}：删掉这个集群的独立任务
- POST /api/admin/vmagent-jobs/push：{"scope": "common", "envs": [...]} 下发公共任务到多个集群，
  或 {"scope": "cluster", "env": "..."} 下发公共任务 + 这个集群的独立任务

保存只写控制端；下发经 Agent 写到 kubedoor/vmagent-jobs ConfigMap，vmagent 每 30 秒自动加载。
公共任务下发到某个集群时，会把该集群自己的独立任务一起写进去（两个文件在同一个 ConfigMap 里）。
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime

from aiohttp import web
from loguru import logger

import general_settings
from agent_install import bundle
from agent_install.repository import Repository
from auth import audit, principal_of
from auth.context import client_ip

from . import config
from .store import Store

KEY = web.AppKey('vmagent_jobs', object)
ENV_RE = re.compile(r'[A-Za-z0-9_-]{1,100}')
PUSH_CONCURRENCY = 8
AGENT_PATH = '/api/agent/vmagent/jobs'
AGENT_TIMEOUT = 60  # 下发要写 ConfigMap、可能重启 vmagent，给长一点


def _fail(status, message, code='bad_request'):
    return web.json_response({'success': False, 'code': code, 'message': message, 'error': message}, status=status)


def _iso(value):
    return value.isoformat() if isinstance(value, datetime) else value


def validate_env(value):
    if not isinstance(value, str) or not ENV_RE.fullmatch(value):
        raise ValueError('集群标识需要 1 至 100 个字母、数字、下划线或中划线')
    return value


class Service:
    def __init__(self, clients, call_agent=None, repo=None, store=None):
        self.clients = clients if clients is not None else {}
        self.call_agent = call_agent
        self.repo = repo or Repository()
        self.store = store or Store()
        self.push_semaphore = asyncio.Semaphore(PUSH_CONCURRENCY)

    async def clusters(self, current=None):
        """控制端认识的集群：在线状态来自 clients；vmagent 是否由安装记录判断；独立任务配置里
        有、但已经不认识的集群也列出来（方便删除 / 重新下发）。"""
        rows = {}
        for env, data in self.clients.items():
            if not isinstance(env, str) or not env:
                continue
            rows[env] = {'env': env, 'online': bool((data or {}).get('online')), 'vmagent': 'unknown'}
        try:
            records = await self.repo.list()
        except Exception as exc:
            logger.warning(f'读取 Agent 安装记录失败，vmagent 安装状态按未知处理: {type(exc).__name__}: {exc}')
            records = []
        seen = set()
        for task in records:
            env = (task or {}).get('env')
            if not isinstance(env, str) or not env or env in seen:
                continue
            # 只认装成功（或只差指标验证）的记录；失败 / 草稿不算这个集群装了 vmagent
            if task.get('status') not in ('succeeded', 'partial'):
                continue
            seen.add(env)
            row = rows.setdefault(env, {'env': env, 'online': False, 'vmagent': 'unknown'})
            payload = task.get('payload') or {}
            options = payload.get('options') if isinstance(payload, dict) else None
            if isinstance(options, dict) and options and row['vmagent'] == 'unknown':
                row['vmagent'] = 'install' if bundle.installs_vmagent(options) else 'reuse'
        for env in (current or {}).get('clusters', {}):
            if isinstance(env, str) and env:
                rows.setdefault(env, {'env': env, 'online': False, 'vmagent': 'unknown'})
        return sorted(rows.values(), key=lambda row: (not row['online'], row['env']))

    async def view(self):
        row = await self.store.read()
        current = config.state(row)
        clusters = await self.clusters(current)
        tag_key = general_settings.value('prom_k8s_tag_key')
        for item in clusters:
            env = item['env']
            entry = current['pushed'].get(env)
            # 只在真的下发过内置任务时才按当前模板重新渲染比较，省掉没下发过的集群的渲染
            builtin_digest = None
            if entry and entry.get('builtin'):
                try:
                    builtin_digest = config.digest_text(
                        bundle.render_builtin_scrape(env, tag_key))
                except Exception as exc:
                    logger.warning(f'渲染集群 {env} 的内置任务失败: {type(exc).__name__}: {exc}')
            item.update(config.cluster_status(current, env, builtin_digest))
            item['yaml'] = current['clusters'].get(env, '')
            item['has_config'] = env in current['clusters']
        return {
            'common': current['common'],
            'builtin': config.builtin_yaml(),
            'clusters': clusters,
            'updated_by': row.get('updated_by') if row else None,
            'updated_at': _iso(row.get('updated_at')) if row else None,
        }

    async def save_common(self, text, username):
        normalized = config.normalize(text, '公共任务')

        def change(raw):
            current = config.state({'value': raw})
            if current['common'] == normalized:
                return None
            current['common'] = normalized
            for env, cluster in current['clusters'].items():
                config.validate_combined(current['common'], cluster, f'集群 {env}')
            return current

        return await self.store.update(change, username)

    async def save_cluster(self, env, text, username):
        env = validate_env(env)
        normalized = None if text is None else config.normalize(text, f'集群 {env} 的独立任务')

        def change(raw):
            current = config.state({'value': raw})
            if normalized is None:
                if env not in current['clusters']:
                    return None
                current['clusters'].pop(env, None)
            else:
                if current['clusters'].get(env) == normalized:
                    return None
                config.validate_combined(current['common'], normalized, f'集群 {env}')
                current['clusters'][env] = normalized
            return current

        return await self.store.update(change, username)

    async def push(self, scope, envs, env, username):
        row = await self.store.read()
        current = config.state(row)
        rows = await self.clusters(current)
        if scope == 'cluster':
            if env:
                targets = [validate_env(env)]
            elif isinstance(envs, list):
                targets = [validate_env(item) for item in envs]
                targets = list(dict.fromkeys(targets))
            else:
                raise ValueError('请选择要下发的集群')
        elif scope in ('common', 'builtin'):
            if envs is None:
                # 默认所有集群，但明确「不安装 vmagent」的集群跳过（未知 / 脚本安装的仍然尝试，Agent 会判断）
                targets = [item['env'] for item in rows if item['vmagent'] != 'reuse']
            else:
                if not isinstance(envs, list):
                    raise ValueError('envs 必须是集群数组')
                targets = [validate_env(item) for item in envs]
                targets = list(dict.fromkeys(targets))
        else:
            raise ValueError('scope 必须是 builtin / common / cluster')
        if not targets:
            raise ValueError('没有可下发的集群')

        common = current['common']
        clusters = {env: current['clusters'].get(env, '') for env in targets}
        for env in targets:
            config.validate_combined(common, clusters[env], f'集群 {env}')

        scrapes = {}
        if scope == 'builtin':
            tag_key = general_settings.value('prom_k8s_tag_key')
            for env in targets:
                scrapes[env] = bundle.render_builtin_scrape(env, tag_key)

        results = list(await asyncio.gather(*(
            self._push_one(env, common, clusters[env], scrapes.get(env)) for env in targets)))
        successes = [item for item in results if item['status'] == 'success']
        if successes:
            now = datetime.now().astimezone().isoformat()

            def change(raw):
                state = config.state({'value': raw})
                for item in successes:
                    env = item['env']
                    entry = dict(state['pushed'].get(env) or {})
                    entry.update({
                        'common': config.digest(common),
                        'cluster': config.digest(clusters[env]),
                        'at': now, 'by': username,
                    })
                    if scope == 'builtin':
                        entry.update({
                            'builtin': config.digest_text(scrapes[env]),
                            'builtin_at': now, 'builtin_by': username,
                        })
                    state['pushed'][env] = entry
                return state

            await self.store.update(change, username)
        return {
            'results': results,
            'ok': len(successes),
            'skipped': sum(1 for item in results if item['status'] == 'skipped'),
            'failed': sum(1 for item in results if item['status'] == 'error'),
        }

    async def _push_one(self, env, common, cluster, scrape_yml=None):
        async with self.push_semaphore:
            if not (self.clients.get(env) or {}).get('online'):
                return {'env': env, 'status': 'error', 'message': 'Agent 离线，无法下发'}
            if self.call_agent is None:
                return {'env': env, 'status': 'error', 'message': '控制端没有提供 Agent 调用'}
            try:
                configmap = config.render_configmap(common, cluster)
                body = {'configmap': configmap}
                if scrape_yml is not None:
                    body['scrape_yml'] = scrape_yml
                response = await self.call_agent(env, AGENT_PATH, method='POST',
                                                 body=body, timeout=AGENT_TIMEOUT)
            except Exception as exc:
                return {'env': env, 'status': 'error', 'message': str(exc) or type(exc).__name__}
            if not isinstance(response, dict):
                return {'env': env, 'status': 'error', 'message': 'Agent 返回格式不正确'}
            if response.get('status') == 404:
                return {'env': env, 'status': 'error',
                        'message': 'Agent 版本太旧，不支持采集任务下发，请先升级 Agent'}
            if response.get('success') is False:
                return {'env': env, 'status': 'error',
                        'message': response.get('error') or response.get('message') or '下发失败'}
            data = response.get('data') if isinstance(response.get('data'), dict) else {}
            if data.get('status') == 'skipped':
                return {'env': env, 'status': 'skipped', 'message': data.get('message') or 'vmagent 未安装'}
            return {'env': env, 'status': 'success', 'message': data.get('message') or '已写入集群'}


def _admin(request):
    principal = principal_of(request)
    if not principal.is_admin:
        raise web.HTTPForbidden(text='{"success": false, "code": "forbidden", "message": "仅限系统管理员",'
                                     ' "error": "仅限系统管理员"}', content_type='application/json')
    return principal


async def _body(request):
    try:
        body = await request.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def _text(body):
    value = body.get('yaml')
    if not isinstance(value, str):
        raise ValueError('请求体里的 yaml 必须是字符串')
    return value


async def get_jobs(request):
    principal = _admin(request)
    try:
        data = await request.app[KEY].view()
    except Exception as exc:
        logger.error(f'读取 vmagent 抓取任务失败({principal.username}): {type(exc).__name__}: {exc}')
        return _fail(503, '读取 vmagent 抓取任务失败，请稍后重试', 'db_unavailable')
    return web.json_response({'success': True, 'data': data})


async def put_common(request):
    principal = _admin(request)
    body = await _body(request)
    if body is None:
        return _fail(400, '请求体必须是 JSON 对象')
    service = request.app[KEY]
    try:
        await service.save_common(_text(body), principal.username)
        data = await service.view()
    except ValueError as exc:
        return _fail(422, str(exc), 'invalid_config')
    except Exception as exc:
        logger.error(f'保存 vmagent 公共任务失败({principal.username}): {type(exc).__name__}: {exc}')
        return _fail(503, '保存 vmagent 公共任务失败，请稍后重试', 'db_unavailable')
    audit.record_bg(principal.username, 'vmagent_jobs.update', ip=client_ip(request),
                    detail={'scope': 'common'})
    return web.json_response({'success': True, 'data': data})


async def put_cluster(request):
    principal = _admin(request)
    env = request.match_info.get('env', '')
    body = await _body(request)
    if body is None:
        return _fail(400, '请求体必须是 JSON 对象')
    service = request.app[KEY]
    try:
        env = validate_env(env)
        await service.save_cluster(env, _text(body), principal.username)
        data = await service.view()
    except ValueError as exc:
        return _fail(422, str(exc), 'invalid_config')
    except Exception as exc:
        logger.error(f'保存 vmagent 独立任务失败({principal.username}, {env}): {type(exc).__name__}: {exc}')
        return _fail(503, '保存 vmagent 独立任务失败，请稍后重试', 'db_unavailable')
    audit.record_bg(principal.username, 'vmagent_jobs.update', ip=client_ip(request), env=env,
                    detail={'scope': 'cluster'})
    return web.json_response({'success': True, 'data': data})


async def delete_cluster(request):
    principal = _admin(request)
    env = request.match_info.get('env', '')
    service = request.app[KEY]
    try:
        env = validate_env(env)
        await service.save_cluster(env, None, principal.username)
        data = await service.view()
    except ValueError as exc:
        return _fail(422, str(exc), 'invalid_config')
    except Exception as exc:
        logger.error(f'删除 vmagent 独立任务失败({principal.username}, {env}): {type(exc).__name__}: {exc}')
        return _fail(503, '删除 vmagent 独立任务失败，请稍后重试', 'db_unavailable')
    audit.record_bg(principal.username, 'vmagent_jobs.delete', ip=client_ip(request), env=env,
                    detail={'scope': 'cluster'})
    return web.json_response({'success': True, 'data': data})


async def push_jobs(request):
    principal = _admin(request)
    body = await _body(request)
    if body is None:
        return _fail(400, '请求体必须是 JSON 对象')
    service = request.app[KEY]
    scope = body.get('scope')
    envs = body.get('envs')
    env = body.get('env')
    try:
        data = await service.push(scope, envs, env, principal.username)
    except ValueError as exc:
        return _fail(422, str(exc), 'invalid_config')
    except Exception as exc:
        logger.error(f'下发 vmagent 抓取任务失败({principal.username}): {type(exc).__name__}: {exc}')
        return _fail(503, '下发 vmagent 抓取任务失败，请稍后重试', 'db_unavailable')
    audit.record_bg(principal.username, 'vmagent_jobs.push', ip=client_ip(request),
                    detail={'scope': scope, 'envs': [item['env'] for item in data['results']],
                            'ok': data['ok'], 'skipped': data['skipped'], 'failed': data['failed']})
    return web.json_response({'success': True, 'data': data})


def register_routes(app, clients, call_agent=None, service=None):
    app[KEY] = service or Service(clients, call_agent)
    prefix = '/api/admin/vmagent-jobs'
    app.router.add_get(prefix, get_jobs)
    app.router.add_put(prefix + '/common', put_common)
    app.router.add_put(prefix + '/clusters/{env}', put_cluster)
    app.router.add_delete(prefix + '/clusters/{env}', delete_cluster)
    app.router.add_post(prefix + '/push', push_jobs)
