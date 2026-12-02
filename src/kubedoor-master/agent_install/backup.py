"""覆盖安装 / 修复 Agent 前备份现有的 ConfigMap、Secret。

安装器会用新渲染的配置覆盖同名资源。用户可能在 ConfigMap 里加过自己的抓取任务、改过参数，
直接覆盖就找不回来了。这里在应用前把现有对象另存一份到同一命名空间：

    kubedoor-backup-<kind>-<name>-<YYYYMMDD-HHMMSS>

ConfigMap 备份成 ConfigMap，Secret 备份成 Secret（Secret 的数据保持 base64，不落明文）。
原对象的 labels / annotations 存在备份的 annotation 里，方便恢复时一并还原。
服务账号令牌（Secret kubedoor-agent）不备份，见 SKIP_SECRET_TYPES。
"""

import copy
import json
import re
from datetime import datetime, timezone

from loguru import logger

from .kubernetes import InstallError

BACKUP_OF = 'kubedoor.io/backup-of'
BACKUP_AT = 'kubedoor.io/backup-at'
BACKUP_INSTALLATION = 'kubedoor.io/installation'
MANAGED_BY = 'kubedoor.io/managed-by'
BACKUP_INSTALLER = 'kubedoor-installer'
BACKUP_KEEP = 20
# K8S 令牌控制器生成的服务账号令牌（清单里的 Secret kubedoor-agent）不备份：安装器的清单不带 data，
# 覆盖安装不会动已有的令牌；令牌绑定原 Secret 的名字，另存一份也用不上。照抄成同类型的 Secret 时
# 备份没有 kubernetes.io/service-account.name 注解，apiserver 会回 422，整个安装 / 修复就停了
SKIP_SECRET_TYPES = frozenset({'kubernetes.io/service-account-token'})


def backup_of(kind, name):
    """label 值最长 63 字符；资源名很长时截断，prune 用同一个值匹配"""
    return f'{kind}.{name}'[:63]


def _clean_metadata(obj):
    """恢复时要用的 metadata：labels、annotations、name/namespace；去掉 apiserver 维护的字段"""
    meta = copy.deepcopy(obj.get('metadata') or {})
    return {key: meta[key] for key in ('name', 'namespace', 'labels', 'annotations') if key in meta}


def backup_name(kind, name, now):
    stamp = now.strftime('%Y%m%d-%H%M%S')
    safe = re.sub(r'[^a-z0-9.-]+', '-', f'{kind}-{name}'.lower()).strip('-.') or 'resource'
    # Kubernetes 对象名最长 253；前缀和时间戳固定，给原名留 160 个字符
    return f'kubedoor-backup-{safe[:160]}-{stamp}'[:253].rstrip('-')


def _backup_object(current, installation, now):
    kind = current['kind']
    name = backup_name(kind, current['metadata']['name'], now)
    metadata = {
        'name': name,
        'namespace': current['metadata'].get('namespace') or '',
        'labels': {
            # label 值不能含 / : +，用 kind.name 和紧凑时间戳；完整时间放 annotation
            BACKUP_OF: backup_of(kind, current['metadata']['name']),
            BACKUP_AT: now.strftime('%Y%m%dT%H%M%SZ'),
            BACKUP_INSTALLATION: installation,
            MANAGED_BY: BACKUP_INSTALLER,
        },
        'annotations': {
            'kubedoor.io/backup-at': now.isoformat(),
            'kubedoor.io/backup-source-uid': str(current['metadata'].get('uid') or ''),
            'kubedoor.io/backup-source-resource-version': str(current['metadata'].get('resourceVersion') or ''),
            'kubedoor.io/backup-original-metadata': json.dumps(_clean_metadata(current), ensure_ascii=False),
        },
    }
    if kind == 'Secret':
        return {
            'apiVersion': 'v1', 'kind': 'Secret', 'metadata': metadata,
            'type': current.get('type') or 'Opaque', 'data': copy.deepcopy(current.get('data') or {}),
        }
    obj = {
        'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': metadata,
        'data': copy.deepcopy(current.get('data') or {}),
    }
    if current.get('binaryData'):
        obj['binaryData'] = copy.deepcopy(current['binaryData'])
    if current.get('immutable') is not None:
        obj['immutable'] = current['immutable']
    return obj


async def prune_backups(kube, namespace, kind, name, keep=BACKUP_KEEP):
    """同一个资源只保留最近 keep 份备份；删旧备份失败不影响安装"""
    if keep <= 0:
        return
    plural = 'secrets' if kind == 'Secret' else 'configmaps'
    try:
        items = await kube.list(f'/api/v1/namespaces/{namespace}/{plural}',
                                {'labelSelector': f'{BACKUP_OF}={backup_of(kind, name)}'})
        dated = sorted(items, key=lambda item: (item.get('metadata', {}).get('labels') or {}).get(BACKUP_AT, ''))
        for item in dated[:-keep] if len(dated) > keep else []:
            backup = item['metadata']['name']
            try:
                await kube.request('DELETE', f'/api/v1/namespaces/{namespace}/{plural}/{backup}')
            except Exception as exc:
                logger.warning(f'清理旧备份 {namespace}/{backup} 失败：{type(exc).__name__}')
    except Exception as exc:
        logger.warning(f'列出 {namespace}/{kind}/{name} 的旧备份失败：{type(exc).__name__}')


async def backup_existing(kube, resources, installation, keep=BACKUP_KEEP):
    """备份 resources 里即将被覆盖的现有 ConfigMap / Secret；返回备份摘要列表。

    只备份已经存在的对象；新安装没有旧对象，不会产生备份。备份失败直接抛 InstallError，
    让安装 / 修复停下来，避免把用户配置覆盖掉。
    """
    now = datetime.now(timezone.utc)
    backups = []
    for resource in resources:
        if resource['kind'] not in ('ConfigMap', 'Secret'):
            continue
        kind, name = resource['kind'], resource['metadata']['name']
        namespace = resource['metadata'].get('namespace') or ''
        try:
            current = await kube.get(resource)
            if not current or (kind == 'Secret' and current.get('type') in SKIP_SECRET_TYPES):
                continue
            # 测试 / 某些 API 返回里可能没有 kind、apiVersion、namespace，按要应用的资源补齐
            current.setdefault('kind', kind)
            current.setdefault('apiVersion', resource['apiVersion'])
            meta = current.setdefault('metadata', {})
            meta.setdefault('name', name)
            meta.setdefault('namespace', namespace)
            backup = _backup_object(current, installation, now)
            await kube.apply(backup)
            backups.append({
                'kind': kind, 'name': name, 'namespace': namespace,
                'backup': backup['metadata']['name'], 'backup_at': now.isoformat(),
            })
            await prune_backups(kube, namespace, kind, name, keep)
        except Exception as exc:
            detail = str(exc) if isinstance(exc, InstallError) else type(exc).__name__
            raise InstallError(f'备份现有 {kind}/{name} 失败：{detail}，已停止安装 / 修复') from None
    return backups
