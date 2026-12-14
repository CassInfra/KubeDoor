"""vmagent 额外抓取任务（scrape_config_files）的下发。

master 的「系统管理 → 采集任务配置」页保存公共任务 / 每个集群独有的任务，下发时把渲染好的
vmagent-jobs ConfigMap 经 Agent 传到这里：
- 写入 kubedoor/vmagent-jobs（common.yml 公共任务，cluster.yml 这个集群独有的任务）；
- 旧安装的 vmagent-config 里没有 scrape_config_files 时补上，vmagent 才会读 /config/jobs/*.yml；
- 旧安装的 vmagent Deployment 没挂载 vmagent-jobs、没开 -promscrape.configCheckInterval 时补上并重启；
  新安装的模板已经带了这些，之后只更新 ConfigMap，vmagent 每 30 秒自动加载，不用重启。
- 如果已有同名卷 vmagent-jobs 但不是 vmagent-jobs ConfigMap，直接把它的 source 覆盖为
  vmagent-jobs ConfigMap（其它 source 字段清掉），并重启 vmagent。
没有 vmagent Deployment（这个集群选的是不安装 vmagent）时返回 skipped，master 据此显示「已跳过」。
"""

from __future__ import annotations

from datetime import datetime, timezone

import yaml
from aiohttp import web
from kubernetes_asyncio.client.exceptions import ApiException
from loguru import logger

NAMESPACE = 'kubedoor'
CONFIGMAP = 'vmagent-jobs'
VMAGENT_DEPLOYMENT = 'vmagent'
VOLUME = 'vmagent-jobs'
MOUNT_PATH = '/config/jobs'
# 同名卷被别的来源占用时，覆盖为 vmagent-jobs ConfigMap 前需要清掉的其它 volume source
VOLUME_SOURCE_FIELDS = (
    'hostPath', 'emptyDir', 'gcePersistentDisk', 'awsElasticBlockStore', 'gitRepo', 'secret', 'nfs',
    'iscsi', 'glusterfs', 'persistentVolumeClaim', 'rbd', 'flexVolume', 'cinder', 'cephfs',
    'flocker', 'downwardAPI', 'fc', 'azureFile', 'configMap', 'vsphereVolume', 'quobyte',
    'azureDisk', 'photonPersistentDisk', 'projected', 'portworxVolume', 'scaleIO', 'storageos',
    'csi', 'ephemeral', 'image',
)
SCRAPE_FILE = '/config/jobs/*.yml'
CHECK_INTERVAL = '30s'
CHECK_ARG = f'-promscrape.configCheckInterval={CHECK_INTERVAL}'
RESTART_ANNOTATION = 'kubectl.kubernetes.io/restartedAt'
# 和 master vmagent_jobs/config.py 的 MAX_JOBS_BYTES 一致；ConfigMap 单个不超过 1 MiB
MAX_JOBS_BYTES = 256 * 1024
MAX_SCRAPE_BYTES = 1024 * 1024  # 完整 scrape.yml（下发内置任务时）
KEYS = ('common.yml', 'cluster.yml')
# 安装清单 20-vmagent.yaml 里自带的抓取任务；master 也会拦，这里再拦一次
RESERVED_JOBS = frozenset({
    'vmagent', 'k8s-node-exporter', 'k8s-kubelet', 'k8s-cadvisor', 'kube-state-metrics', 'k8s-pods-jvm',
})


class JobsError(Exception):
    """请求或集群里的配置有问题，返回 422；不写任何东西。"""


def _to_dict(value):
    return value.to_dict() if hasattr(value, 'to_dict') else value


def _jobs(text, label):
    """ConfigMap 里的一个文件 → 抓取任务列表；只接受 YAML 数组（master 渲染的就是数组）"""
    if not isinstance(text, str):
        raise JobsError(f'{label} 必须是字符串')
    if len(text.encode()) > MAX_JOBS_BYTES:
        raise JobsError(f'{label} 不能超过 {MAX_JOBS_BYTES // 1024} KB')
    if not text.strip():
        return []
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise JobsError(f'{label} 不是合法的 YAML：{exc}') from None
    if data is None:
        return []
    if not isinstance(data, list):
        raise JobsError(f'{label} 必须是抓取任务列表（YAML 数组）')
    jobs, names = [], set()
    for index, item in enumerate(data, 1):
        if not isinstance(item, dict):
            raise JobsError(f'{label} 第 {index} 项必须是对象')
        name = item.get('job_name')
        if not isinstance(name, str) or not name.strip():
            raise JobsError(f'{label} 第 {index} 项缺少 job_name')
        name = name.strip()
        if name != item.get('job_name') or len(name) > 200 or any(ord(c) < 32 or c.isspace() for c in name):
            raise JobsError(f'{label} 第 {index} 项的 job_name 无效')
        if name in RESERVED_JOBS:
            raise JobsError(f'job_name={name} 是安装清单里的内置任务，不能在这里配置')
        if name in names:
            raise JobsError(f'{label} 里有重复的 job_name={name}')
        names.add(name)
        jobs.append(item)
    return jobs


def _scrape_yml(value):
    """下发内置任务时带来的完整 scrape.yml：必须是对象，并补上 scrape_config_files。"""
    if not isinstance(value, str) or not value.strip():
        raise JobsError('scrape_yml 必须是非空字符串')
    if len(value.encode()) > MAX_SCRAPE_BYTES:
        raise JobsError(f'scrape_yml 不能超过 {MAX_SCRAPE_BYTES // 1024} KB')
    try:
        scrape = yaml.safe_load(value)
    except yaml.YAMLError as exc:
        raise JobsError(f'scrape_yml 不是合法的 YAML：{exc}') from None
    if not isinstance(scrape, dict):
        raise JobsError('scrape_yml 必须是对象')
    files = scrape.get('scrape_config_files')
    if files is None:
        files = []
    elif not isinstance(files, list):
        raise JobsError('scrape_yml 的 scrape_config_files 必须是列表')
    if SCRAPE_FILE not in files:
        scrape['scrape_config_files'] = [*files, SCRAPE_FILE]
        return yaml.safe_dump(scrape, allow_unicode=True, sort_keys=False)
    return value


def _validate_body(body):
    """请求体 → (namespace, ConfigMap 对象, 可选的 scrape.yml)。

    只认 kubedoor/vmagent-jobs，数据键固定两个；scrape_yml 只在「下发内置任务」时带，用来整体替换
    vmagent-config 的 scrape.yml（global + 内置任务 + scrape_config_files）。
    """
    if not isinstance(body, dict) or not isinstance(body.get('configmap'), dict):
        raise JobsError('请求体必须是 {"configmap": {...}}')
    cm = body['configmap']
    meta = cm.get('metadata') or {}
    if cm.get('apiVersion') != 'v1' or cm.get('kind') != 'ConfigMap':
        raise JobsError('只支持下发 v1/ConfigMap')
    if meta.get('name') != CONFIGMAP or meta.get('namespace') != NAMESPACE:
        raise JobsError(f'只允许下发 {NAMESPACE}/{CONFIGMAP}')
    data = cm.get('data')
    if not isinstance(data, dict) or set(data) != set(KEYS):
        raise JobsError(f'vmagent-jobs 必须且只能包含 {", ".join(KEYS)}')
    jobs = {key: _jobs(data[key], key) for key in KEYS}
    names = [job['job_name'] for job in jobs['common.yml']]
    names += [job['job_name'] for job in jobs['cluster.yml']]
    if len(names) != len(set(names)):
        raise JobsError('公共任务和这个集群的独立任务里有重复的 job_name')
    scrape_yml = _scrape_yml(body['scrape_yml']) if body.get('scrape_yml') is not None else None
    return NAMESPACE, cm, scrape_yml


def _scrape_patch(configmap):
    """vmagent-config 的 scrape.yml 没有 scrape_config_files 时，返回 merge patch；有则 None。"""
    data = (configmap or {}).get('data') or {}
    text = data.get('scrape.yml')
    if not isinstance(text, str):
        raise JobsError('vmagent-config 里没有 scrape.yml，无法启用额外抓取任务')
    try:
        scrape = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise JobsError(f'vmagent-config 的 scrape.yml 不是合法的 YAML：{exc}') from None
    if not isinstance(scrape, dict):
        raise JobsError('vmagent-config 的 scrape.yml 必须是对象')
    files = scrape.get('scrape_config_files')
    if files is None:
        files = []
    elif not isinstance(files, list):
        raise JobsError('vmagent-config 的 scrape_config_files 必须是列表')
    if SCRAPE_FILE in files:
        return None
    scrape['scrape_config_files'] = [*files, SCRAPE_FILE]
    return {'data': {'scrape.yml': yaml.safe_dump(scrape, allow_unicode=True, sort_keys=False)}}


def _jobs_configmap_volume(volume):
    """这个卷是不是 KubeDoor 的 vmagent-jobs ConfigMap。"""
    return (isinstance(volume, dict) and set(volume) - {'name'} == {'configMap'}
            and (volume.get('configMap') or {}).get('name') == CONFIGMAP)


def _jobs_volume_patch():
    """把同名卷覆盖成 vmagent-jobs ConfigMap；其它 source 置 null 由 strategic merge 删除。"""
    volume = {'name': VOLUME, 'configMap': {'name': CONFIGMAP, 'items': None, 'defaultMode': None,
                                            'optional': None}}
    for key in VOLUME_SOURCE_FIELDS:
        if key != 'configMap':
            volume[key] = None
    return volume


def _deployment_patch(deployment):
    """vmagent Deployment 缺挂载 / 自动加载参数时返回 strategic merge patch；不缺返回 None。"""
    spec = (((deployment or {}).get('spec') or {}).get('template') or {}).get('spec') or {}
    volumes = spec.get('volumes') or []
    containers = spec.get('containers') or []
    container = next((item for item in containers if item.get('name') == VMAGENT_DEPLOYMENT), None)
    if container is None:
        raise JobsError(f'vmagent Deployment 里没有名为 {VMAGENT_DEPLOYMENT} 的容器')
    volume = next((item for item in volumes if item.get('name') == VOLUME), None)
    if volume is None:
        volume_patch = {'name': VOLUME, 'configMap': {'name': CONFIGMAP}}
    elif _jobs_configmap_volume(volume):
        volume_patch = None
    else:
        # 用户要求直接覆盖同名卷：把其它 source 清掉，改成 vmagent-jobs ConfigMap
        volume_patch = _jobs_volume_patch()

    mounts = container.get('volumeMounts') or []
    mount = next((item for item in mounts if item.get('mountPath') == MOUNT_PATH), None)
    mount_patch = None
    if mount is None:
        mount_patch = {'name': VOLUME, 'mountPath': MOUNT_PATH, 'readOnly': True}
    elif mount.get('name') != VOLUME or 'subPath' in mount or 'subPathExpr' in mount:
        mount_patch = {'name': VOLUME, 'mountPath': MOUNT_PATH, 'readOnly': True}
        if 'subPath' in mount:
            mount_patch['subPath'] = None
        if 'subPathExpr' in mount:
            mount_patch['subPathExpr'] = None

    args = list(container.get('args') or [])
    args_changed = False
    if not any(str(arg).startswith('-promscrape.config=') for arg in args):
        args.insert(0, '-promscrape.config=/config/scrape.yml')
        args_changed = True
    if not any(str(arg).startswith('-promscrape.configCheckInterval=') for arg in args):
        args.append(CHECK_ARG)
        args_changed = True
    args_patch = args if args_changed else None

    container_patch = {'name': VMAGENT_DEPLOYMENT}
    if mount_patch is not None:
        container_patch['volumeMounts'] = [mount_patch]
    if args_patch is not None:
        container_patch['args'] = args_patch
    spec_patch = {}
    if volume_patch is not None:
        spec_patch['volumes'] = [volume_patch]
    if len(container_patch) > 1:
        spec_patch['containers'] = [container_patch]
    if not spec_patch:
        return None
    return {'spec': {'template': {'spec': spec_patch}}}


async def _apply_configmap(core_v1, namespace, cm):
    """创建或更新 vmagent-jobs；返回 created / updated。更新时顺带删掉旧版本留下的其它键。"""
    name = cm['metadata']['name']
    try:
        existing = _to_dict(await core_v1.read_namespaced_config_map(name=name, namespace=namespace))
    except ApiException as exc:
        if exc.status != 404:
            raise
        await core_v1.create_namespaced_config_map(namespace=namespace, body=cm)
        return 'created'
    data = {key: None for key in (existing.get('data') or {}) if key not in cm['data']}
    data.update(cm['data'])
    await core_v1.patch_namespaced_config_map(
        name=name, namespace=namespace,
        body={'data': data, 'metadata': {'labels': (cm.get('metadata') or {}).get('labels') or {}}})
    return 'updated'


async def apply_jobs(v1, core_v1, request: web.Request) -> web.Response:
    """POST /api/agent/vmagent/jobs，body={"configmap": {...}}（master 内部经 WS 转发）。"""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({'success': False, 'error': '请求体必须是 JSON 对象'}, status=400)
    try:
        namespace, cm, scrape_yml = _validate_body(body)
    except JobsError as exc:
        return web.json_response({'success': False, 'error': str(exc)}, status=422)

    try:
        deployment = await v1.read_namespaced_deployment(name=VMAGENT_DEPLOYMENT, namespace=namespace)
    except ApiException as exc:
        if exc.status == 404:
            return web.json_response({'success': True, 'data': {
                'status': 'skipped', 'message': f'{namespace} 里没有 vmagent，已跳过'}})
        return web.json_response({'success': False,
                                  'error': f'读取 vmagent Deployment 失败（HTTP {exc.status}）'}, status=502)
    deployment = _to_dict(deployment)
    deployment_spec = (((deployment or {}).get('spec') or {}).get('template') or {}).get('spec') or {}
    jobs_volume = next((item for item in deployment_spec.get('volumes') or []
                        if isinstance(item, dict) and item.get('name') == VOLUME), None)
    volume_overwritten = bool(jobs_volume and not _jobs_configmap_volume(jobs_volume))

    try:
        config = await core_v1.read_namespaced_config_map(name='vmagent-config', namespace=namespace)
    except ApiException as exc:
        if exc.status == 404:
            return web.json_response({'success': False,
                                      'error': 'vmagent 已安装但缺少 vmagent-config，请先修复 Agent'}, status=409)
        return web.json_response({'success': False,
                                  'error': f'读取 vmagent-config 失败（HTTP {exc.status}）'}, status=502)

    try:
        scrape_patch = None if scrape_yml is not None else _scrape_patch(_to_dict(config))
        deploy_patch = _deployment_patch(deployment)
        configmap = await _apply_configmap(core_v1, namespace, cm)
        scrape_updated = False
        if scrape_yml is not None:
            await core_v1.patch_namespaced_config_map(
                name='vmagent-config', namespace=namespace, body={'data': {'scrape.yml': scrape_yml}})
            scrape_updated = True
        elif scrape_patch is not None:
            await core_v1.patch_namespaced_config_map(name='vmagent-config', namespace=namespace, body=scrape_patch)
            scrape_updated = True
        restarted = False
        if deploy_patch is not None:
            now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            annotations = deploy_patch.setdefault('spec', {}).setdefault('template', {}).setdefault(
                'metadata', {}).setdefault('annotations', {})
            annotations[RESTART_ANNOTATION] = now
            await v1.patch_namespaced_deployment(name=VMAGENT_DEPLOYMENT, namespace=namespace, body=deploy_patch)
            restarted = True
    except JobsError as exc:
        return web.json_response({'success': False, 'error': str(exc)}, status=422)
    except ApiException as exc:
        logger.error(f'下发 vmagent 抓取任务失败: HTTP {exc.status} {exc.reason}')
        return web.json_response({'success': False,
                                  'error': f'写入 vmagent 配置失败（HTTP {exc.status}）'}, status=502)
    except Exception as exc:
        logger.error(f'下发 vmagent 抓取任务失败: {type(exc).__name__}: {exc}')
        return web.json_response({'success': False, 'error': f'写入 vmagent 配置失败：{type(exc).__name__}'},
                                 status=502)

    message = '已写入集群，vmagent 会在约 1 分钟内自动加载' if not restarted else '已写入集群并重启 vmagent'
    if volume_overwritten:
        message += '（已覆盖同名卷 vmagent-jobs 的来源为 ConfigMap vmagent-jobs）'
    logger.info(f'vmagent 抓取任务已下发: {namespace}/{CONFIGMAP} {configmap}'
                + ('，已更新 scrape.yml' if scrape_updated else '')
                + ('，已重启 vmagent' if restarted else ''))
    return web.json_response({'success': True, 'data': {
        'status': 'applied', 'namespace': namespace, 'configmap': configmap,
        'scrape_updated': scrape_updated, 'restarted': restarted, 'message': message}})
