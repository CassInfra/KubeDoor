"""浏览器仅提交配置与安装指令，任务在 master 后台执行。"""

import asyncio
import functools
from datetime import datetime, timezone
from aiohttp import web
from auth import principal_of
from func_manager.async_cache import AsyncTTLCache

from .kubernetes import InstallError
from . import health
from .service import Service, public_defaults, repair_target

KEY = web.AppKey('agent_install', Service)

# Agent 管理页「组件」列:为找 4 个组件要让 Agent 列出全集群的 Pod。按集群缓存 60 秒,多个标签页 / 多个人
# 同时打开只查一次;refresh=1(页面上的「刷新」「检查组件」、清理之后)跳过缓存重新查。
# 只缓存真正查到组件的结果:Agent 离线、检查失败或超时都不缓存,恢复后马上能查到
COMPONENTS_TTL = 60
_components_cache = AsyncTTLCache(ttl=COMPONENTS_TTL, max_items=512)
COMPONENTS_TIMEOUT = 20


def _has_components(summary):
    return bool(isinstance(summary, dict) and summary.get('components'))


def invalidate_components(env):
    """集群里的组件被改动后(清理、去重)丢掉这个集群的缓存"""
    if isinstance(env, str) and env:
        _components_cache.invalidate(env)


def endpoint(function):
    @functools.wraps(function)
    async def wrapped(request):
        if not principal_of(request).is_admin:
            raise web.HTTPForbidden()
        try:
            result = await function(request)
            return web.json_response({'success': True, 'data': result})
        except InstallError as exc:
            return web.json_response({'success': False, 'error': str(exc), 'message': str(exc)}, status=exc.status)
        except (ValueError, TypeError, KeyError):
            return web.json_response({'success': False, 'error': '安装参数格式不正确'}, status=400)
    return wrapped


async def body(request):
    try:
        payload = await request.json()
    except (ValueError, UnicodeError):
        raise InstallError('请求必须为 JSON 对象') from None
    if not isinstance(payload, dict):
        raise InstallError('请求必须为 JSON 对象')
    return payload


@endpoint
async def get_defaults(request):
    # 安装参数默认值 + 正在使用的通用配置（settings：远程写地址、对象存储地址脱敏，镜像仓库、KubeDoor 访问地址）
    return public_defaults()


@endpoint
async def inspect(request):
    service = request.app[KEY]
    payload = await body(request)
    username = principal_of(request).username
    # repair_env：修复已接入的集群（覆盖安装），集群标识固定为它
    if payload.get('repair_env') is not None:
        env = repair_target(payload['repair_env'])
        if not await health.registered(env, service.clients):
            raise InstallError(f'集群 {env} 还没有接入 KubeDoor，请用「安装 Agent」', 404)
        repair = {'env': env, 'source': 'upload'}
        return service.public(await service.inspect(payload.get('kubeconfig'), username, repair=repair))
    return service.public(await service.inspect(payload.get('kubeconfig'), username))


@endpoint
async def repair(request):
    """修复 Agent：用「AI Kubeconfig」列保存的 kubeconfig 建修复任务；没有能用的返回 task: null 和原因（页面改为上传）"""
    service = request.app[KEY]
    payload = await body(request)
    result = await service.repair(payload.get('env'), principal_of(request).username)
    return {'task': service.public(result['task']) if result['task'] else None, 'message': result['message']}


@endpoint
async def agent_health(request):
    """修复弹框里的检查：GET /api/admin/agent-health?env="""
    service = request.app[KEY]
    env = repair_target(request.query.get('env'))
    if not await health.registered(env, service.clients):
        raise InstallError(f'集群 {env} 还没有接入 KubeDoor', 404)
    if service.call_agent is None:
        raise InstallError('控制端没有提供 Agent 调用', 503)
    previous = await service.repo.installed(env)
    namespace = ((previous or {}).get('payload', {}).get('options') or {}).get('namespace') or health.DEFAULT_NAMESPACE
    return await health.check(env, service.clients, service.call_agent, namespace, principal_of(request).username)


async def agent_components(request):
    """Agent 管理页「组件」列：批量查各集群组件是否正常、有没有重复安装。

    不走 @endpoint（那个要求管理员）：只读用户也能看自己有权限的集群。envs 是逗号分隔的集群名，
    不传时只查当前在线的集群；每个集群都按 principal.can_read 过滤。
    结果按集群缓存 COMPONENTS_TTL 秒（checked_at 是实际检查的时间），refresh=1 时重新检查。
    """
    service = request.app[KEY]
    principal = principal_of(request)
    refresh = request.query.get('refresh') in ('1', 'true')
    requested = [value.strip() for value in (request.query.get('envs') or '').split(',') if value.strip()]
    if not requested:
        requested = [env for env, data in service.clients.items() if data.get('online')]
    envs = []
    for env in dict.fromkeys(requested):
        try:
            env = repair_target(env)
        except InstallError:
            continue
        if principal.can_read(env):
            envs.append(env)
    if not envs:
        return web.json_response({'success': True, 'data': {}})
    semaphore = asyncio.Semaphore(5)

    async def check(env):
        async with semaphore:
            try:
                return await asyncio.wait_for(
                    health.component_summary(env, service.clients, service.call_agent), COMPONENTS_TIMEOUT)
            except Exception as exc:
                return {'env': env, 'status': 'error', 'summary': f'检查失败：{str(exc) or type(exc).__name__}',
                        'components': [], 'checked_at': datetime.now(timezone.utc).isoformat()}

    async def one(env):
        if not (service.clients.get(env) or {}).get('online'):
            return env, await check(env)  # 离线马上显示「未检查」，不拿缓存里离线前的结果
        summary = await _components_cache.get(env, lambda: check(env), refresh=refresh, cacheable=_has_components)
        return env, summary

    data = dict(await asyncio.gather(*(one(env) for env in envs)))
    return web.json_response({'success': True, 'data': data})


@endpoint
async def components_cleanup(request):
    """清理 kubedoor 命名空间里安装器自己装的 vmagent / kube-state-metrics。

    dry_run（默认）只列要删的资源；页面确认后传 dry_run=false 才真删。vmagent-config 先备份再删。
    """
    service = request.app[KEY]
    payload = await body(request)
    dry_run = payload.get('dry_run') is not False
    try:
        return await service.cleanup_components(payload.get('env'), principal_of(request).username,
                                                payload.get('components'), dry_run=dry_run)
    finally:
        if not dry_run:  # 失败时也可能已经删了一部分
            invalidate_components(payload.get('env'))


@endpoint
async def components_dedupe(request):
    """清理组件（Agent 管理页批量操作）：scope 为 kubedoor（删 kubedoor 命名空间里的）、
    others（删其他命名空间里的重复组件）或 foreign（删所有非 kubedoor 命名空间里的采集组件）。

    dry_run（默认）只列计划；页面确认后传 dry_run=false 和 confirm（检查结果里要删的资源 uid）才真删。
    """
    service = request.app[KEY]
    payload = await body(request)
    dry_run = payload.get('dry_run') is not False
    try:
        return await service.dedupe_components(payload.get('env'), principal_of(request).username,
                                               payload.get('scope'), dry_run=dry_run, confirm=payload.get('confirm'))
    finally:
        if not dry_run:  # 失败时也可能已经删了一部分
            invalidate_components(payload.get('env'))


@endpoint
async def preflight(request):
    service = request.app[KEY]
    payload = await body(request)
    # force：确认接管目标集群里已有的 Agent 资源（强制覆盖安装）
    return service.public(await service.preflight(request.match_info['id'], payload.get('context'), payload.get('options', {}),
                                                  force=payload.get('force') is True))


@endpoint
async def start(request):
    service = request.app[KEY]
    payload = await body(request)
    return service.public(await service.start(request.match_info['id'], payload.get('revision')))


@endpoint
async def retry(request):
    service = request.app[KEY]
    return service.public(await service.start(request.match_info['id'], None, retry=True))


@endpoint
async def get(request):
    service = request.app[KEY]
    return service.public(await service.get(request.match_info['id']))


@endpoint
async def listing(request):
    service = request.app[KEY]
    return [service.public(task) for task in await service.repo.list()]


@endpoint
async def delete_env(request):
    """删除这个集群标识的全部非 running 安装记录（Agent 管理页「删除安装记录」）"""
    service = request.app[KEY]
    return await service.delete_env(request.query.get('env'), principal_of(request).username)


@endpoint
async def delete_record(request):
    """删除一条安装记录（只允许非 running）：只删控制端历史，不碰集群里正在运行的 Agent"""
    service = request.app[KEY]
    return await service.delete_record(request.match_info['id'], principal_of(request).username)


def register_routes(app, clients, call_agent=None):
    """call_agent：master 内部调 Agent 的函数（kubedoor-master.py 的 call_agent_api），修复弹框的检查要用"""
    app[KEY] = Service(clients, call_agent=call_agent)
    prefix = '/api/admin/agent-installations'
    app.router.add_get(prefix + '/defaults', get_defaults)
    app.router.add_get(prefix, listing)
    app.router.add_delete(prefix, delete_env)
    app.router.add_delete(prefix + '/{id}', delete_record)
    app.router.add_post(prefix + '/components/cleanup', components_cleanup)
    app.router.add_post(prefix + '/components/dedupe', components_dedupe)
    app.router.add_post(prefix + '/inspect', inspect)
    app.router.add_post(prefix + '/repair', repair)
    app.router.add_get(prefix + '/{id}', get)
    app.router.add_post(prefix + '/{id}/preflight', preflight)
    app.router.add_post(prefix + '/{id}/start', start)
    app.router.add_post(prefix + '/{id}/retry', retry)
    app.router.add_get('/api/admin/agent-health', agent_health)
    app.router.add_get('/api/agent_components', agent_components)


async def on_startup(app):
    await app[KEY].open()


async def on_cleanup(app):
    await app[KEY].close()
