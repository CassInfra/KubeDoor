"""镜像更新检查：仓库里当前 tag 的 digest 对比运行中 Pod 的 imageID。

只以镜像为准：不看 GitHub 提交，不用推送时间。同一个 tag 重新构建并推送后 digest 变了，
这里就报「有更新」；重启 Pod 时 imagePullPolicy: Always 会拉到新镜像。

检查范围：
  控制端 kubedoor-master / kubedoor-ai / kubedoor-alarm / kubedoor-web 永远显示；
  setup / grafana / vmalert / alertmanager 已是最新时不显示；
  kubedoor-agent 每个集群一行，页面上聚合成一行，更新按钮打开多选对话框。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import ssl
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import aiohttp
from aiohttp import web
from loguru import logger

import db
import image_settings
from auth import audit, permissions
from auth import principal_of

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
CHECK_INTERVAL = 4 * 3600
INITIAL_DELAY = 30
NAMESPACE = 'kubedoor'
AGENT_COMPONENT = 'kubedoor-agent'

# key, Deployment 名, 是否永远显示
CONTROL_PLANE = (
    ('master', 'kubedoor-master', True),
    ('ai', 'kubedoor-ai', True),
    ('alarm', 'kubedoor-alarm', True),
    ('web', 'kubedoor-web', True),
    ('setup', 'kubedoor-setup', False),
    ('grafana', 'kubedoor-grafana', False),
    ('vmalert', 'vmalert', False),
    ('alertmanager', 'alertmanager', False),
)
LABELS = {key: deployment for key, deployment, _ in CONTROL_PLANE}

ACCEPT_MANIFESTS = ', '.join((
    'application/vnd.docker.distribution.manifest.v2+json',
    'application/vnd.docker.distribution.manifest.list.v2+json',
    'application/vnd.oci.image.index.v1+json',
    'application/vnd.oci.image.manifest.v1+json',
))
SA_DIR = Path('/var/run/secrets/kubernetes.io/serviceaccount')
_DIGEST_RE = re.compile(r'sha256:[0-9a-fA-F]{64}')

_CHECK_LOCK = asyncio.Lock()
_CHECKING = False
_clients = {}
_call_agent = None
_local_env = ''
_local_agent_running = ('not_installed', '未安装')
_last_check_at = ''


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def short_digest(digest):
    """页面上只显示 digest 的前 8 位（sha256: 后面的十六进制）。"""
    return str(digest or '').split(':', 1)[-1][:8]


def normalize_digest(value):
    """docker-pullable://repo@sha256:... / repo@sha256:... / sha256:... → sha256:..."""
    match = _DIGEST_RE.search(str(value or ''))
    return match.group(0).lower() if match else ''


def parse_image_ref(ref):
    """镜像地址 → (域名, 仓库, tag, 固定 digest)。没有 tag 时按 latest。"""
    text = str(ref or '').strip()
    if '://' in text:
        text = text.split('://', 1)[1]
    pinned = ''
    if '@' in text:
        text, pinned = text.split('@', 1)
        pinned = normalize_digest(pinned)
    tag = 'latest'
    colon, slash = text.rfind(':'), text.rfind('/')
    if colon > slash:
        tag = text[colon + 1:] or 'latest'
        text = text[:colon]
    if '/' in text:
        domain, repo = text.split('/', 1)
        if '.' not in domain and ':' not in domain and domain != 'localhost':
            domain, repo = 'docker.io', f'{domain}/{repo}'
    else:
        domain, repo = 'docker.io', f'library/{text}'
    return domain.lower(), repo, tag, pinned


def version_key(tag):
    numbers = re.findall(r'\d+', str(tag or ''))
    return tuple(int(number) for number in numbers) if numbers else ()


def _ts(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None


def _iso(value):
    if not value:
        return ''
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


# ---------------------------------------------------------------------------
# 镜像仓库
# ---------------------------------------------------------------------------
class RegistryError(Exception):
    pass


def _parse_www_authenticate(value):
    text = str(value or '').strip()
    if not text.lower().startswith('bearer '):
        return {}
    return {key: val for key, val in re.findall(r'(\w+)="([^"]*)"', text)}


class RegistryClient:
    """Docker Registry v2：匿名 → 镜像管理里的凭据 → 云厂商 SDK / Harbor API 兜底。"""

    def __init__(self, credentials=None):
        self.credentials = credentials or {}
        self.session = None
        self.tokens = {}

    async def __aenter__(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        return self

    async def __aexit__(self, *exc):
        if self.session is not None:
            await self.session.close()
            self.session = None

    def _basic(self, domain, env):
        domain_map = self.credentials.get(domain) or {}
        creds = domain_map.get(env) or domain_map.get('default') or {}
        ak, sk = creds.get('ak'), creds.get('sk')
        if not ak or not sk:
            return ''
        return 'Basic ' + base64.b64encode(f'{ak}:{sk}'.encode()).decode()

    async def _token(self, domain, repo, env):
        key = (domain, repo, env)
        if key in self.tokens:
            return self.tokens[key]
        try:
            async with self.session.get(f'https://{domain}/v2/', allow_redirects=False) as response:
                status = response.status
                challenge = response.headers.get('WWW-Authenticate', '')
        except aiohttp.ClientError as exc:
            raise RegistryError(f'连接镜像仓库失败：{type(exc).__name__}') from None
        if status != 401:
            self.tokens[key] = ''
            return ''
        params = _parse_www_authenticate(challenge)
        if not params.get('realm'):
            auth = self._basic(domain, env)
            self.tokens[key] = auth
            return auth
        query = {}
        if params.get('service'):
            query['service'] = params['service']
        # challenge 里的 scope 可能是 repository:/:pull（SWR 就是这样），要换成具体仓库
        query['scope'] = f'repository:{repo}:pull'
        headers = {}
        basic = self._basic(domain, env)
        if basic:
            headers['Authorization'] = basic
        try:
            async with self.session.get(params['realm'], params=query, headers=headers, allow_redirects=False) as response:
                if response.status != 200:
                    raise RegistryError(f'镜像仓库认证失败（HTTP {response.status}），请检查「系统管理 → 镜像管理」里的仓库凭据')
                data = await response.json(content_type=None)
        except aiohttp.ClientError as exc:
            raise RegistryError(f'连接镜像仓库认证服务失败：{type(exc).__name__}') from None
        token = (data.get('token') or data.get('access_token')) if isinstance(data, dict) else ''
        if not token:
            raise RegistryError('镜像仓库没有返回令牌')
        auth = f'Bearer {token}'
        self.tokens[key] = auth
        return auth

    async def _child_manifest(self, domain, repo, digest, headers):
        url = f'https://{domain}/v2/{quote(repo, safe="/")}/manifests/{quote(digest, safe="")}'
        try:
            async with self.session.get(url, headers=headers, allow_redirects=False) as response:
                if response.status != 200:
                    return None
                return await response.json(content_type=None)
        except (aiohttp.ClientError, ValueError):
            return None

    async def resolve(self, image_ref, env=''):
        domain, repo, tag, pinned = parse_image_ref(image_ref)
        if not domain or not repo:
            raise RegistryError(f'镜像地址无法解析：{image_ref}')
        if pinned:
            return {'tag': '@' + short_digest(pinned), 'digest': pinned, 'equivalents': {pinned}}
        tag = tag or 'latest'
        auth = await self._token(domain, repo, env)
        headers = {'Accept': ACCEPT_MANIFESTS}
        if auth:
            headers['Authorization'] = auth
        url = f'https://{domain}/v2/{quote(repo, safe="/")}/manifests/{quote(tag, safe="")}'
        try:
            async with self.session.get(url, headers=headers, allow_redirects=False) as response:
                if response.status == 401:
                    raise RegistryError('镜像仓库拒绝访问（HTTP 401），请检查「系统管理 → 镜像管理」里的仓库凭据')
                if response.status == 404:
                    raise RegistryError(f'镜像仓库里没有 {repo}:{tag}')
                if response.status != 200:
                    raise RegistryError(f'镜像仓库返回 HTTP {response.status}')
                top = response.headers.get('Docker-Content-Digest', '')
                raw = await response.read()
        except aiohttp.ClientError as exc:
            raise RegistryError(f'读取镜像 manifest 失败：{type(exc).__name__}') from None
        try:
            body = json.loads(raw)
        except ValueError:
            raise RegistryError('镜像仓库返回的 manifest 不是 JSON') from None
        equivalents = set()
        if top:
            equivalents.add(top)
        if isinstance(body, dict):
            config = body.get('config') or {}
            if config.get('digest'):
                equivalents.add(config['digest'])
            manifests = body.get('manifests')
            if isinstance(manifests, list):
                for item in manifests[:32]:
                    digest = item.get('digest') if isinstance(item, dict) else ''
                    if not digest:
                        continue
                    equivalents.add(digest)
                    child = await self._child_manifest(domain, repo, digest, headers)
                    child_config = (child.get('config') or {}).get('digest') if isinstance(child, dict) else ''
                    if child_config:
                        equivalents.add(child_config)
        if not equivalents:
            raise RegistryError('镜像仓库没有返回 digest')
        return {'tag': tag, 'digest': top or next(iter(equivalents)), 'equivalents': equivalents}

    async def resolve_with_fallback(self, image_ref, env=''):
        try:
            return await self.resolve(image_ref, env)
        except Exception as exc:
            # 私有仓库（尤其 SWR）可能不支持匿名 Registry v2：再用云厂商 SDK / Harbor API 试一次
            try:
                import utils
                import image_tags_fetcher
                fetcher = image_tags_fetcher.ImageTagsFetcher(self.credentials)
                digest = await utils.run_blocking(fetcher.get_tag_digest, env or 'default', image_ref,
                                                  parse_image_ref(image_ref)[2] or 'latest')
            except Exception:
                raise exc from None
            if not digest:
                raise exc from None
            return {'tag': parse_image_ref(image_ref)[2] or 'latest', 'digest': digest, 'equivalents': {digest}}


# ---------------------------------------------------------------------------
# 控制端集群内只读（master 的 ServiceAccount）
# ---------------------------------------------------------------------------
def incluster_available():
    return ((SA_DIR / 'token').is_file() and (SA_DIR / 'ca.crt').is_file()
            and bool(os.environ.get('KUBERNETES_SERVICE_HOST')))


def master_namespace():
    """控制端所在命名空间（install.sh --namespace 可改；默认 kubedoor）。"""
    try:
        return (SA_DIR / 'namespace').read_text(encoding='utf-8').strip() or NAMESPACE
    except OSError:
        return NAMESPACE


async def incluster_get(path, timeout=15):
    token = (SA_DIR / 'token').read_text(encoding='utf-8').strip()
    host = os.environ['KUBERNETES_SERVICE_HOST']
    port = os.environ.get('KUBERNETES_SERVICE_PORT', '443')
    context = ssl.create_default_context(cafile=str(SA_DIR / 'ca.crt'))
    url = f'https://{host}:{port}{path}'
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
        async with session.get(url, headers={'Authorization': f'Bearer {token}'}, ssl=context) as response:
            if response.status != 200:
                raise RuntimeError(f'K8S API HTTP {response.status}')
            return await response.json(content_type=None)


# ---------------------------------------------------------------------------
# Pod → 组件
# ---------------------------------------------------------------------------
def pod_info(pod):
    meta = pod.get('metadata') or {}
    spec = pod.get('spec') or {}
    status = pod.get('status') or {}
    containers = spec.get('containers') or []
    owners = meta.get('ownerReferences') or []
    owner = owners[0] if owners else {}
    image_id = ''
    for container_status in status.get('containerStatuses') or []:
        if containers and container_status.get('name') != containers[0].get('name'):
            continue
        image_id = container_status.get('imageID') or ''
        break
    ready = (status.get('phase') == 'Running' and bool(status.get('containerStatuses'))
             and all(cs.get('ready') for cs in status.get('containerStatuses') or []))
    return {
        'name': meta.get('name') or '',
        'namespace': meta.get('namespace') or '',
        'image': containers[0].get('image', '') if containers else '',
        'image_id': image_id,
        'started_at': status.get('startTime') or '',
        'ready': bool(ready),
        'phase': status.get('phase') or '',
        'controlled_by': owner.get('kind') or '',
        'owner': owner.get('name') or '',
        'workload': ((owner.get('name') or '').rsplit('-', 1)[0]
                     if owner.get('kind') == 'ReplicaSet' else (owner.get('name') or '')),
    }


def summarize_pods(pods, replicas=1):
    if not pods:
        return ('not_running', '已缩容到 0') if not replicas else ('not_running', '未运行')
    ready = sum(1 for pod in pods if pod['ready'])
    if ready == len(pods):
        return 'running', f'运行中 {ready}/{len(pods)}'
    return 'error', f'异常 ({ready}/{len(pods)})'


def judge(current_digest, latest):
    if not current_digest or not latest or not latest.get('digest'):
        return 'unknown', '取不到镜像 digest'
    if current_digest in (latest.get('equivalents') or set()) or current_digest == latest.get('digest'):
        return 'up_to_date', ''
    return 'update_available', ''


def _row(component, env, **fields):
    row = {
        'component': component, 'env': env, 'label': LABELS.get(component, component),
        'image': '', 'current_tag': '', 'current_digest': '', 'started_at': '',
        'running_status': 'unknown', 'running_detail': '', 'latest_tag': '', 'latest_digest': '',
        'status': 'unknown', 'message': '', 'checked_at': now_iso(),
        'installed': False, 'always': False, 'pod_name': '', 'online': True,
        'deployment': LABELS.get(component, component),
    }
    row.update(fields)
    return row


# ---------------------------------------------------------------------------
# 检查
# ---------------------------------------------------------------------------
async def inspect_control_plane(registry):
    """读控制端 kubedoor 命名空间的 Pod / Deployment。返回 (行, 本集群 kubedoor-agent Pod)。"""
    rows, local_agent_pod = [], None
    if not incluster_available():
        for key, deployment, always in CONTROL_PLANE:
            rows.append(_row(key, '', always=always, installed=always,
                             running_status='unknown' if always else 'not_installed',
                             running_detail='未知（控制端没有集群内只读权限）' if always else '未安装',
                             status='unknown', message='控制端没有集群内只读权限'))
        return rows, None
    namespace = master_namespace()
    try:
        pods = await incluster_get(f'/api/v1/namespaces/{quote(namespace, safe="")}/pods')
        deployments = await incluster_get(f'/apis/apps/v1/namespaces/{quote(namespace, safe="")}/deployments')
    except Exception as exc:
        logger.warning(f'读取控制端 Pod / Deployment 失败：{type(exc).__name__}: {exc}')
        for key, deployment, always in CONTROL_PLANE:
            rows.append(_row(key, '', always=always, installed=always,
                             running_status='unknown' if always else 'not_installed',
                             running_detail='未知' if always else '未安装',
                             status='unknown', message=f'读取控制端资源失败：{type(exc).__name__}'))
        return rows, None

    pod_rows = [pod_info(item) for item in (pods.get('items') or [])]
    deployment_map = {item.get('metadata', {}).get('name'): item for item in (deployments.get('items') or [])}
    pending = []
    for key, deployment, always in CONTROL_PLANE:
        obj = deployment_map.get(deployment)
        if obj is None:
            rows.append(_row(key, '', always=always, installed=False,
                             running_status='not_installed', running_detail='未安装',
                             status='unknown', message='未安装'))
            continue
        replicas = int((obj.get('spec') or {}).get('replicas') or 0)
        own_pods = [pod for pod in pod_rows if pod['name'].startswith(deployment + '-')]
        running_status, running_detail = summarize_pods(own_pods, replicas)
        running_pods = [pod for pod in own_pods if pod['ready']]
        sample = running_pods[0] if running_pods else (own_pods[0] if own_pods else None)
        image = sample['image'] if sample else ''
        if not image:
            containers = (((obj.get('spec') or {}).get('template') or {}).get('spec') or {}).get('containers') or []
            image = containers[0].get('image', '') if containers else ''
        current_digest = normalize_digest(sample['image_id']) if sample else ''
        current_tag = parse_image_ref(image)[2] if image else ''
        digests = {normalize_digest(pod['image_id']) for pod in own_pods if pod['ready']}
        digests.discard('')
        row = _row(key, '', always=always, installed=True, image=image,
                   current_tag=current_tag, current_digest=current_digest,
                   started_at=sample['started_at'] if sample else '',
                   running_status=running_status, running_detail=running_detail)
        if len(digests) > 1:
            row.update(status='unknown', message='Pod 镜像不一致，可能在滚动更新')
            rows.append(row)
        elif not image:
            row.update(status='unknown', message='取不到镜像地址')
            rows.append(row)
        else:
            pending.append((row, image))

    async def resolve_one(row, image):
        try:
            latest = await asyncio.wait_for(registry.resolve_with_fallback(image, ''), timeout=25)
        except Exception as exc:
            row.update(latest_tag=row.get('current_tag') or '', status='unknown', message=str(exc))
            return
        status, message = judge(row.get('current_digest'), latest)
        row.update(latest_tag=latest['tag'], latest_digest=latest['digest'],
                   status=status, message=message)

    if pending:
        await asyncio.gather(*(resolve_one(row, image) for row, image in pending))
        rows.extend(row for row, _ in pending)
    for pod in pod_rows:
        if pod['name'].startswith(AGENT_COMPONENT + '-'):
            local_agent_pod = pod
            break
    if local_agent_pod is None and namespace != NAMESPACE:
        # install.sh --namespace 改过控制端命名空间时，本集群 Agent 仍在 kubedoor；只读 Role 覆盖不到就跳过
        try:
            agent_pods = await incluster_get(f'/api/v1/namespaces/{NAMESPACE}/pods')
            for item in agent_pods.get('items') or []:
                pod = pod_info(item)
                if pod['name'].startswith(AGENT_COMPONENT + '-'):
                    local_agent_pod = pod
                    break
        except Exception:
            pass
    return rows, local_agent_pod


async def inspect_agent(registry, env, call_agent):
    row = _row(AGENT_COMPONENT, env, checked_at=now_iso(), installed=True, online=False)
    if call_agent is None:
        row.update(running_status='offline', running_detail='未知', status='unknown', message='Agent 调用不可用')
        return row
    try:
        response = await call_agent(env, '/api/agent/pods',
                                    query={'namespaces': NAMESPACE, 'simple': 'true'}, timeout=20)
    except Exception as exc:
        row.update(running_status='offline', running_detail='离线', status='unknown',
                   message=f'Agent 离线：{type(exc).__name__}')
        return row
    data = response.get('data') if isinstance(response, dict) else None
    if not isinstance(data, list):
        message = ((response.get('error') or response.get('message')) if isinstance(response, dict) else '') or 'Agent 返回格式不对'
        row.update(running_status='unknown', running_detail='未知', status='unknown', message=message)
        return row
    agent_pods = [pod for pod in data if str(pod.get('name') or '').startswith(AGENT_COMPONENT + '-')]
    if not agent_pods:
        row.update(running_status='not_installed', running_detail='未找到 kubedoor-agent Pod',
                   status='unknown', message='集群里没有找到 kubedoor-agent Pod')
        return row
    ready_pods = [item for item in agent_pods if item.get('ready')]
    pod = sorted(ready_pods or agent_pods, key=lambda item: str(item.get('start_time') or ''))[-1]
    ready = bool(pod.get('ready')) and str(pod.get('status')) == 'Running'
    image = str(pod.get('image') or '')
    current_digest = normalize_digest(pod.get('image_id'))
    current_tag = parse_image_ref(image)[2] if image else ''
    row.update(online=True, image=image, current_tag=current_tag, current_digest=current_digest,
               started_at=pod.get('start_time') or '',
               running_status='running' if ready else 'error',
               running_detail='运行中 1/1' if ready else f'异常（{pod.get("status") or "Unknown"}）',
               pod_name=str(pod.get('name') or ''))
    try:
        latest = await registry.resolve_with_fallback(image, env)
    except Exception as exc:
        row.update(latest_tag=current_tag, status='unknown', message=str(exc))
        return row
    status, message = judge(current_digest, latest)
    row.update(latest_tag=latest['tag'], latest_digest=latest['digest'], status=status, message=message)
    return row


def _set_local(local_agent_pod, agent_rows):
    global _local_env, _local_agent_running
    if not local_agent_pod:
        _local_env = ''
        _local_agent_running = ('not_installed', '未安装')
        return
    _local_agent_running = (('running', '运行中 1/1') if local_agent_pod['ready']
                            else ('error', '异常'))
    _local_env = next((row['env'] for row in agent_rows if row.get('pod_name') == local_agent_pod['name']), '')


async def _check_all():
    global _last_check_at
    try:
        credentials = await image_settings.registry_credentials()
    except Exception as exc:
        logger.warning(f'读取镜像仓库凭据失败：{type(exc).__name__}: {exc}')
        credentials = {}
    envs = []
    try:
        rows = await db.pg_fetch('SELECT env FROM k8s_agent_status ORDER BY env')
        envs = [row['env'] for row in rows]
    except Exception as exc:
        logger.warning(f'读取集群列表失败：{type(exc).__name__}: {exc}')
    for env in _clients:
        if env not in envs:
            envs.append(env)
    async with RegistryClient(credentials) as registry:
        control_rows, local_agent_pod = await inspect_control_plane(registry)
        results = await asyncio.gather(*(inspect_agent(registry, env, _call_agent) for env in envs),
                                       return_exceptions=True)
    agent_rows = []
    for env, result in zip(envs, results):
        if isinstance(result, BaseException):
            agent_rows.append(_row(AGENT_COMPONENT, env, installed=True, online=False,
                                   running_status='offline', running_detail='离线',
                                   status='unknown', message=f'检查失败：{type(result).__name__}'))
        else:
            agent_rows.append(result)
    _set_local(local_agent_pod, agent_rows)
    meta = _row('__meta__', '', installed=False, always=False, online=True,
                running_status=_local_agent_running[0], running_detail=_local_agent_running[1],
                pod_name=_local_env, status='unknown', message='')
    rows = control_rows + agent_rows + [meta]
    await save_rows(rows)
    _last_check_at = now_iso()
    return build_payload(rows)


async def check_all():
    if _CHECK_LOCK.locked():
        raise RuntimeError('正在检查中，请稍后刷新')
    async with _CHECK_LOCK:
        global _CHECKING
        _CHECKING = True
        try:
            return await _check_all()
        finally:
            _CHECKING = False


async def check_loop():
    await asyncio.sleep(INITIAL_DELAY)
    while True:
        try:
            await check_all()
        except Exception as exc:
            logger.warning(f'镜像更新检查失败：{type(exc).__name__}: {exc}')
        await asyncio.sleep(CHECK_INTERVAL)


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------
async def save_rows(rows):
    if not rows:
        return
    insert = ('INSERT INTO image_update_status (component, env, image, current_tag, current_digest, started_at, '
              'running_status, running_detail, latest_tag, latest_digest, status, message, installed, always, '
              'online, pod_name, checked_at) '
              'VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17)')
    statements = [('DELETE FROM image_update_status', ())]
    for row in rows:
        statements.append((insert, (
            row.get('component'), row.get('env') or '', row.get('image') or '',
            row.get('current_tag') or '', row.get('current_digest') or '', _ts(row.get('started_at')),
            row.get('running_status') or 'unknown', row.get('running_detail') or '',
            row.get('latest_tag') or '', row.get('latest_digest') or '',
            row.get('status') or 'unknown', row.get('message') or '',
            bool(row.get('installed')), bool(row.get('always')), bool(row.get('online', True)),
            row.get('pod_name') or '', _ts(row.get('checked_at')) or datetime.now(timezone.utc),
        )))
    await db.pg_execute_transaction(statements)


async def load_rows():
    try:
        rows = await db.pg_fetch('SELECT * FROM image_update_status')
    except Exception as exc:
        logger.warning(f'读取镜像更新结果失败：{type(exc).__name__}: {exc}')
        return []
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# 组装给页面的数据
# ---------------------------------------------------------------------------
def control_json(row, always):
    return {
        'key': row['component'],
        'component': row['component'],
        'label': LABELS.get(row['component'], row['component']),
        'group': 'control-plane',
        'always': bool(always),
        'installed': bool(row.get('installed')),
        'running_status': row.get('running_status') or 'unknown',
        'running_text': row.get('running_detail') or '未知',
        'current': {
            'tag': row.get('current_tag') or '',
            'digest': short_digest(row.get('current_digest')),
            'full': row.get('current_digest') or '',
            'started_at': _iso(row.get('started_at')),
        },
        'latest': {
            'tag': row.get('latest_tag') or '',
            'digest': short_digest(row.get('latest_digest')),
            'full': row.get('latest_digest') or '',
        },
        'status': row.get('status') or 'unknown',
        'message': row.get('message') or '',
        'can_update': bool(row.get('installed') and row.get('status') == 'update_available' and _local_env),
        'workload': {'kind': 'Deployment', 'namespace': master_namespace(),
                     'name': LABELS.get(row['component'], row['component'])},
    }


def agent_row_json(agents):
    clusters = []
    for row in agents:
        clusters.append({
            'env': row['env'],
            'online': bool(row.get('online')),
            'status': row.get('status') or 'unknown',
            'current': {
                'tag': row.get('current_tag') or '',
                'digest': short_digest(row.get('current_digest')),
                'full': row.get('current_digest') or '',
                'started_at': _iso(row.get('started_at')),
            },
            'latest': {
                'tag': row.get('latest_tag') or '',
                'digest': short_digest(row.get('latest_digest')),
                'full': row.get('latest_digest') or '',
            },
            'message': row.get('message') or '',
        })
    update_count = sum(1 for item in clusters if item['status'] == 'update_available')
    up_to_date = sum(1 for item in clusters if item['status'] == 'up_to_date')
    offline = sum(1 for item in clusters if not item['online'])
    tags = [item['current']['tag'] for item in clusters if item['current']['tag']]
    latest_tag = max(tags, key=version_key) if tags else ''
    latest_digest = next((item['latest']['full'] for item in clusters
                          if item['current']['tag'] == latest_tag and item['latest']['full']), '')
    if update_count:
        status, current_text = 'update_available', f'可更新 ({update_count})'
    elif up_to_date:
        # 全部最新时把最新 agent 的数量带出来，管理员一眼能看出覆盖了多少集群
        status, current_text = 'up_to_date', f'最新（{up_to_date}个）'
    else:
        status, current_text = 'unknown', '未知'
    running_status, running_text = _local_agent_running
    return {
        'key': AGENT_COMPONENT,
        'component': AGENT_COMPONENT,
        'label': AGENT_COMPONENT,
        'group': 'agent',
        'always': True,
        'installed': bool(clusters),
        'running_status': running_status,
        'running_text': running_text,
        'current': {'text': current_text},
        'latest': {'tag': latest_tag, 'digest': short_digest(latest_digest), 'full': latest_digest},
        'status': status,
        'message': '',
        'can_update': update_count > 0,
        'agent_summary': {
            'total': len(clusters),
            'update_available': update_count,
            'up_to_date': up_to_date,
            'offline': offline,
            'unknown': sum(1 for item in clusters if item['status'] == 'unknown'),
            'clusters': clusters,
        },
    }


def build_payload(rows):
    global _local_env, _local_agent_running
    meta = next((row for row in rows if row.get('component') == '__meta__'), None)
    if meta is not None:
        # master 重启后内存里的值没了，从上次检查的 meta 行恢复
        if not _local_env and meta.get('pod_name'):
            _local_env = meta['pod_name']
        if _local_agent_running == ('not_installed', '未安装') and meta.get('running_status'):
            _local_agent_running = (meta.get('running_status') or 'unknown',
                                    meta.get('running_detail') or '未知')
    by_key = {(row['component'], row['env']): row for row in rows}
    visible = []
    for key, deployment, always in CONTROL_PLANE:
        row = by_key.get((key, ''))
        if row is None:
            row = _row(key, '', always=always)
        if not (always or (row.get('installed') and row.get('status') != 'up_to_date')):
            continue
        visible.append(control_json(row, always))
    visible.append(agent_row_json([row for row in rows if row['component'] == AGENT_COMPONENT]))
    installed = [row for row in visible if row.get('installed')]
    summary = {
        'update_available': sum(1 for row in installed if row['status'] == 'update_available'),
        'up_to_date': sum(1 for row in installed if row['status'] == 'up_to_date'),
        'unknown': sum(1 for row in installed if row['status'] == 'unknown'),
    }
    checked_at = max((_iso(row.get('checked_at')) for row in rows), default='')
    return {
        'checked_at': checked_at or _last_check_at,
        'checking': _CHECKING,
        'next_check_at': '',
        'local_env': _local_env,
        'summary': summary,
        'icon_red': summary['update_available'] > 0,
        'rows': visible,
    }


async def payload():
    return build_payload(await load_rows())


# ---------------------------------------------------------------------------
# 接口
# ---------------------------------------------------------------------------
async def get_updates(request):
    return web.json_response({'success': True, 'data': await payload()})


async def check_now(request):
    try:
        data = await check_all()
    except RuntimeError as exc:
        return web.json_response({'success': False, 'error': str(exc)}, status=409)
    return web.json_response({'success': True, 'data': data})


async def apply_component(request):
    principal = principal_of(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    component = str((body or {}).get('component') or '').strip()
    deployment = LABELS.get(component)
    if not deployment:
        return web.json_response({'success': False, 'error': '未知的组件'}, status=400)
    rows = await load_rows()
    row = next((item for item in rows if item['component'] == component and item['env'] == ''), None)
    if not row or not row.get('installed') or row.get('status') != 'update_available':
        return web.json_response({'success': False, 'error': '该组件当前没有可更新的镜像'}, status=409)
    if not _local_env or _call_agent is None:
        return web.json_response({'success': False, 'error': '本集群未安装 Agent，无法从网页更新控制端组件'}, status=409)
    change_tag = (row.get('latest_tag') or '') != (row.get('current_tag') or '')
    op = 'workload.image' if change_tag else 'workload.restart'
    if not principal.can(op, _local_env):
        return web.json_response({'success': False,
                                  'error': f'当前账号在集群 {_local_env} 没有「{permissions.op_name(op)}」权限'},
                                 status=403)
    try:
        if change_tag:
            result = await _call_agent(_local_env, '/api/update-image', method='POST', body={
                'image_tag': row['latest_tag'], 'deployment': deployment,
                'namespace': master_namespace()}, timeout=60)
        else:
            result = await _call_agent(_local_env, '/api/restart', method='POST', body={
                'deployment_list': [{'namespace': master_namespace(), 'deployment_name': deployment}],
                'node_scheduler': []}, timeout=60)
    except Exception as exc:
        return web.json_response({'success': False, 'error': f'更新失败：{exc}'}, status=502)
    await audit.record(principal.username, 'image_update.apply', env=_local_env, target=deployment,
                       detail={'component': component, 'from': row.get('current_digest'),
                               'to': row.get('latest_digest'), 'tag': row.get('latest_tag')},
                       ip=request.remote or '')
    return web.json_response({'success': True, 'data': result})


async def apply_agents(request):
    principal = principal_of(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    envs = [str(item).strip() for item in (body or {}).get('envs') or [] if str(item).strip()]
    if not envs:
        return web.json_response({'success': False, 'error': '请选择要更新的集群'}, status=400)
    if _call_agent is None:
        return web.json_response({'success': False, 'error': 'Agent 调用不可用'}, status=503)
    rows = await load_rows()
    by_env = {row['env']: row for row in rows if row['component'] == AGENT_COMPONENT}
    semaphore = asyncio.Semaphore(3)

    async def one(env):
        row = by_env.get(env)
        if not row or not row.get('installed') or row.get('status') != 'update_available':
            return {'env': env, 'success': False, 'error': '该集群当前没有可更新的镜像'}
        change_tag = (row.get('latest_tag') or '') != (row.get('current_tag') or '')
        op = 'workload.image' if change_tag else 'workload.restart'
        if not principal.can(op, env):
            return {'env': env, 'success': False, 'error': f'没有「{permissions.op_name(op)}」权限'}
        async with semaphore:
            try:
                if change_tag:
                    result = await _call_agent(env, '/api/update-image', method='POST', body={
                        'image_tag': row['latest_tag'], 'deployment': AGENT_COMPONENT,
                        'namespace': NAMESPACE}, timeout=60)
                else:
                    result = await _call_agent(env, '/api/restart', method='POST', body={
                        'deployment_list': [{'namespace': NAMESPACE, 'deployment_name': AGENT_COMPONENT}],
                        'node_scheduler': []}, timeout=60)
            except Exception as exc:
                return {'env': env, 'success': False, 'error': f'更新失败：{exc}'}
        await audit.record(principal.username, 'image_update.apply', env=env, target=AGENT_COMPONENT,
                           detail={'from': row.get('current_digest'), 'to': row.get('latest_digest'),
                                   'tag': row.get('latest_tag')}, ip=request.remote or '')
        return {'env': env, 'success': True, 'message': (result or {}).get('message') or '已提交更新'}

    results = await asyncio.gather(*(one(env) for env in envs))
    return web.json_response({'success': True, 'data': list(results)})


def register_routes(app, clients, call_agent):
    global _clients, _call_agent
    _clients = clients or {}
    _call_agent = call_agent
    app.router.add_get('/api/admin/image-updates', get_updates)
    app.router.add_post('/api/admin/image-updates/check', check_now)
    app.router.add_post('/api/admin/image-updates/apply', apply_component)
    app.router.add_post('/api/admin/image-updates/apply-agents', apply_agents)
