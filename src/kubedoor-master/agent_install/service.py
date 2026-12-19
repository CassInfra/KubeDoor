"""安装草稿、预检、异步安装及重启后的任务恢复。"""

import asyncio
import base64
import copy
import hashlib
import json
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import aiohttp
import db
import general_settings
from auth import audit
from auth.crypto import decrypt_secret, encrypt_secret
from auth.store import hash_password, store as auth_store, verify_local
from general_settings import probe
from kubedoor_tools.config import parse_kubeconfig
from loguru import logger
from notify import api as notify_api
from notify import channels

from . import dedupe, health
from .backup import backup_existing
from .bundle import (
    AGENT_NAMESPACE,
    WRITE_KEY,
    defaults,
    ensure_webhook_tls_secret_manifest,
    installs_vmagent,
    normalize_options,
    public_options,
    render_agent,
)
from .kubernetes import InstallError, Kubernetes, resource_path
from .repository import Repository

OWNER = 'kubedoor.io/installation'
MANAGED = 'kubedoor.io/managed-by'
WEBHOOK_TLS_SECRET = 'kubedoor-agent-webhook-tls'
MAX_CONFIG = 1024 * 1024
# 同时执行的安装 / 修复 / 重新验证指标的任务数（从应用资源到指标验证全程占一个名额，多出的排队）
INSTALL_CONCURRENCY = 5
STEP_NAMES = ['验证安装计划', '创建命名空间和凭据', '应用安装资源', '等待工作负载就绪', '等待 Agent 上线', '验证指标采集']
METRICS_STEP = len(STEP_NAMES) - 1
# 安装了 vmagent 时要验证的抓取任务：vmagent 自采集、对象状态、节点、容器，都要有 Agent 上线后的成功样本
METRICS_JOBS = ('vmagent', 'kube-state-metrics', 'k8s-node-exporter', 'k8s-cadvisor')
# 时序库服务器和控制端的时间相差超过这么多秒就判定为没同步：刚采到的指标按时序库的「现在」查不到
CLOCK_SKEW_LIMIT = 30
# 安装向导在本集群安装 Agent 时生成的 kubeconfig 的 context 名（kubedoor_setup.agent.CONTEXT）
SETUP_CONTEXT = 'in-cluster'
# Agent 清单里 Agent 服务账号的长期令牌（manifests/10-agent.yaml 的 Secret，权限与 Agent 相同）
AGENT_TOKEN_SECRET = 'kubedoor-agent'
# 自动配置的 AI Kubeconfig 里的 context / user 名，「AI Kubeconfig」列显示它
AI_CONTEXT = 'kubedoor-agent'
AI_URL = 'http://kubedoor-ai:8000'
AI_MANUAL_HINT = 'AI 仍可经 Agent 执行，需要时可在 Agent 管理的「AI Kubeconfig」列手动上传'
NOTIFY_MANUAL_HINT = '可以在系统管理 → 消息通知手动配置'
NO_WRITE_URL = '安装 vmagent 要用通用配置里的时序库远程写地址，现在还没有：请在系统管理 → 通用配置填写，或选择不安装 vmagent'
COLLECTOR_CHECK = '采集组件'
METRICS_LABEL_CHECK = '时序库里的集群指标'
# 预检说明里列出的时序库已有集群名个数
SHOWN_CLUSTERS = 5
# node-exporter 只在部分节点上有时，预检报错里最多列出的「没有的」节点名个数
MISSING_NODES_SHOWN = 5
# 修复：目标集群里现有 Agent 的配置（集群名在 PROM_K8S_TAG_VALUE），按它找 Agent 装在哪个命名空间
AGENT_CONFIG = 'kubedoor-agent-config'
REPAIR_CHECK = '现有 Agent'
# 修复任务从哪来：用 AI Kubeconfig 列保存的 / 页面上传的
REPAIR_SOURCES = ('ai-connection', 'upload')
# 修复时沿用上次网页安装的这几个参数（Agent 版本用推荐版本，集群标识固定，命名空间固定 kubedoor）
REPAIR_KEEP = ('vmagent', 'master_url')
# 修复时目标集群里没有找到这个集群的 Agent：放进强制覆盖清单的一项（kind），确认后才继续
MISSING_AGENT = 'Agent'
# 控制端里旧的安装记录：旧 Agent 已离线时放进强制覆盖清单，确认后删除记录再安装
RECORD = 'InstallationRecord'
RECORD_STATUS = {'ready': '可以安装', 'succeeded': 'Agent 已上线', 'partial': 'Agent 已连接，指标采集异常',
                 'failed': '安装失败', 'interrupted': '安装中断'}
# 清理 KubeDoor 自己命名空间里的采集组件：只删安装器装的那几个固定名字的资源，不碰其他命名空间里的
# Prometheus / vmagent / kube-state-metrics；vmagent-config 先备份再删（和安装 / 修复同一套备份）
CLEANUP_RESOURCES = {
    'vmagent': (('apps/v1', 'Deployment', 'vmagent'), ('v1', 'Service', 'vmagent'),
                ('v1', 'ServiceAccount', 'vmagent'), ('v1', 'ConfigMap', 'vmagent-config'),
                ('v1', 'ConfigMap', 'vmagent-jobs')),
    'kube-state-metrics': (('apps/v1', 'Deployment', 'kube-state-metrics'), ('v1', 'Service', 'kube-state-metrics'),
                           ('v1', 'ServiceAccount', 'kube-state-metrics')),
}


def utcnow():
    return datetime.now(timezone.utc)


def install_defaults():
    """网页安装的默认参数：控制端设置都从通用配置取（每次用的时候取，改了通用配置下一次检测就用新的）"""
    return defaults({
        'master_url': general_settings.value('kubedoor_exturl'),
        'prom_k8s_tag_key': general_settings.value('prom_k8s_tag_key'),
        'image_repo': general_settings.value('image_repo'),
        'image_vmagent': general_settings.value('image_vmagent'),
        'image_kube_state_metrics': general_settings.value('image_kube_state_metrics'),
        'image_node_exporter': general_settings.value('image_node_exporter'),
        WRITE_KEY: general_settings.value('metrics_write_url'),
    })


def public_defaults():
    """GET defaults 的返回：安装参数的默认值，加上正在使用的通用配置（地址里的密码换成 ******，没配置为空串）"""
    result = public_options(install_defaults())
    result['settings'] = {
        'metrics_write_url': general_settings.masked(general_settings.value('metrics_write_url')),
        'oss_url': general_settings.masked(general_settings.value('oss_url')),
        'image_repo': general_settings.value('image_repo'),
        'kubedoor_exturl': general_settings.value('kubedoor_exturl'),
        # 集群指标标签 key：对话框据此说明 external_labels 里要有的「key: 集群唯一标识」
        'prom_k8s_tag_key': general_settings.value('prom_k8s_tag_key'),
    }
    return result


def check_notification(raw, previous=None):
    """页面提交的通知配置 → 加密的安装材料里保存的 {type, token（明文）, at}；没填（没有这个键或为 null）返回 None。

    和消息通知页一样用 notify/channels.py 校验；机器人地址留空时沿用上次检测保存的（IM 类型不能变）。
    不合法抛 InstallError，说明是哪一项（不带机器人地址本身）。
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise InstallError('通知配置的格式不正确')
    kind = raw.get('type')
    if kind not in channels.TYPES:
        raise InstallError(f'通知配置：请选择 IM 类型（{"、".join(channels.TYPE_LABELS.values())}）')
    try:
        at = channels.normalize_at(raw.get('at'))
    except ValueError as exc:
        raise InstallError(f'通知配置：{exc}') from None
    token = raw.get('token')
    blank = token is None or (isinstance(token, str) and not token.strip())
    if blank and isinstance(previous, dict) and previous.get('token'):
        if previous.get('type') != kind:
            raise InstallError('通知配置：换了 IM 类型，请重新填写机器人地址')
        return {'type': kind, 'token': previous['token'], 'at': at}
    try:
        return {'type': kind, 'token': channels.normalize_token(kind, token), 'at': at}
    except ValueError as exc:
        raise InstallError(f'通知配置：{exc}') from None


def conflict(kind, name, namespace, reason):
    """目标集群里已有、需要强制覆盖才能接管的资源"""
    return {'kind': kind, 'name': name, 'namespace': namespace or '', 'reason': reason}


def record_summary(record):
    """安装记录的公开摘要（删除安装记录接口的返回）"""
    created = record.get('created_at')
    return {'id': str(record['id']), 'status': record['status'], 'env': record['env'],
            'target_uid': record.get('target_uid', ''),
            'created_at': created.isoformat() if isinstance(created, datetime) else created}


def collector_summary(options, coverage=None):
    """预检「采集组件」的说明：KSM 跟随 vmagent；node-exporter 自动检测已换成安装或复用。

    coverage：node_exporter_coverage 的结果，复用时用来说明每个节点都认出来了、是按什么认的。
    """
    vmagent = installs_vmagent(options)
    node_text = '安装'
    if options['node_exporter'] == 'reuse':
        coverage = coverage or {}
        node_text = f'复用集群里已有的（{coverage.get("nodes", 0)} 个 Linux 节点上都发现了'
        if coverage.get('undeclared'):
            node_text += f'，其中 {coverage["undeclared"]} 个是按名字认的、没有声明端口'
        node_text += '）'
    parts = [f'kube-state-metrics：{"安装" if vmagent else "不安装（跟随 vmagent）"}',
             f'node-exporter：{node_text}',
             'vmagent：' + ('安装，写入通用配置里的远程写地址' if vmagent else '不安装，用已有的 Prometheus / vmagent 采集')]
    return '；'.join(parts) + ('；抓取结果在安装后验证' if vmagent else '')


NODE_EXPORTER_PORT = 9100
# node-exporter 的容器名、Pod 名、镜像名里都有这个词（kube-state-metrics / vmagent 等别的组件没有）
NODE_EXPORTER_NAME = re.compile(r'node[-_]?exporter', re.I)
# --web.listen-address=:9100 / [::]:9100 / 0.0.0.0:9100；不带 = 的写法（--web.listen-address :9100）由下一个参数给端口
LISTEN_ADDRESS = re.compile(r'--web\.listen-address(?:=|\s+)(?:\[[^\]]*\]|[^:\s]+)?:' + str(NODE_EXPORTER_PORT) + r'(?:\s|$)')


def _node_exporter_named(pod):
    """Pod 名、容器名、镜像名里带 node-exporter（只用来认「没声明端口」的 Pod，所以要和端口规则分开）"""
    meta = pod.get('metadata') or {}
    if NODE_EXPORTER_NAME.search(meta.get('name') or ''):
        return True
    for container in (pod.get('spec') or {}).get('containers') or []:
        if NODE_EXPORTER_NAME.search(container.get('name') or ''):
            return True
        # 镜像 registry/repo/node-exporter:v1.2.3，只看路径最后一段
        image = container.get('image') or ''
        if NODE_EXPORTER_NAME.search(image.rsplit('/', 1)[-1].split('@')[0]):
            return True
    return False


def node_exporter_kind(spec, named):
    """这个 Pod 算不算「节点上已有的 node-exporter」，按什么认的；不是返回空串。

    KubeDoor 的 vmagent 按「节点 IP:9100」抓 node-exporter，所以要看的是它有没有用主机网络监听 9100：
      declared        声明了 containerPort 9100，或参数里 --web.listen-address 指向 9100（最可靠）
      undeclared      什么端口都没声明，但容器 / Pod / 镜像名叫 node-exporter。hostNetwork 下不写 ports
                      照样能监听，prometheus-community 的 chart 默认就不暴露 containerPort：以前这种认不出来，
                      装上去和已有的抢 9100，两个都起不来
    只写了别的端口（9101 等）、或不是主机网络的，都不算：vmagent 按 9100 抓不到它。
    named：调用方判断好的「是不是叫 node-exporter」（见 _node_exporter_named）
    """
    if not spec.get('hostNetwork'):
        return ''
    containers = spec.get('containers') or []
    ports = [port.get('containerPort') for container in containers for port in container.get('ports') or []]
    if NODE_EXPORTER_PORT in ports:
        return 'declared'
    args = [str(arg) for container in containers for arg in (container.get('args') or [])]
    command = [str(arg) for container in containers for arg in (container.get('command') or [])]
    if any(LISTEN_ADDRESS.search(arg) for arg in args + command):
        return 'declared'
    if not ports and named:
        return 'undeclared'
    return ''


def node_exporter_coverage(nodes, pods):
    """按 Pod 的 spec 判断每个 Linux 节点上是不是已经有 node-exporter。

    返回 {'nodes': Linux 节点数, 'covered': 已有的节点数, 'undeclared': 按名字认出的节点数,
          'missing': [没有的节点名, ...], 'partial': [部分节点已有时的提示, ...]}。
    只读 Pod 的 spec 和 phase：预检是 master 经 API Server 做的，到不了节点的网络，
    没法直接探 9100 有没有人监听；节点上直接跑的进程（不是 Pod）这里看不到，装上去会端口冲突。
    """
    linux = sorted(n['metadata']['name'] for n in nodes
                   if (n['metadata'].get('labels') or {}).get('kubernetes.io/os', 'linux') == 'linux')
    found = {}      # 节点名 -> 'declared' / 'undeclared'
    for pod in pods:
        if (pod.get('status') or {}).get('phase') != 'Running':
            continue
        spec = pod.get('spec') or {}
        node = spec.get('nodeName')
        if node not in linux:
            continue
        kind = node_exporter_kind(spec, _node_exporter_named(pod))
        # 同一个节点上既有声明了端口的、又有没声明的，按声明了的算
        if kind == 'declared' or (kind and node not in found):
            found[node] = kind
    missing = [node for node in linux if node not in found]
    undeclared = sum(1 for kind in found.values() if kind == 'undeclared')
    return {'nodes': len(linux), 'covered': len(found), 'undeclared': undeclared, 'missing': missing}


async def metrics_label_check(options):
    """不装 vmagent（用已有的 Prometheus / vmagent 采集）时的预检：时序库最近一天要有
    <集群指标标签 key>="<集群唯一标识>" 的数据。没有或查不了都只提醒（warning），不挡安装：
    Agent 本身不依赖指标，也可以装好后再去改已有的采集配置"""
    key, env = options['prom_k8s_tag_key'], options['env']
    url = general_settings.value('prom_url')
    if not url:
        return {'name': METRICS_LABEL_CHECK, 'status': 'warning',
                'message': '通用配置里还没有时序库查询地址，没法检查已有的 Prometheus / vmagent 有没有写入这个集群的指标'}
    try:
        found, others = await probe.find_cluster(url, key, env)
    except probe.ProbeError as exc:
        return {'name': METRICS_LABEL_CHECK, 'status': 'warning', 'message': f'没能检查时序库里这个集群的指标：{exc}'}
    if found:
        return {'name': METRICS_LABEL_CHECK, 'status': 'success', 'message': f'时序库里已有 {key}="{env}" 的指标'}
    fix = (f'已有的 Prometheus / vmagent 要在 external_labels 下配置 {key}: {env}，并把指标远程写入这个时序库，'
           '否则这个集群的监控没有数据')
    if not others:
        return {'name': METRICS_LABEL_CHECK, 'status': 'warning', 'message': f'时序库最近一天没有带 {key} 标签的指标。{fix}'}
    shown = '、'.join(''.join(ch for ch in value[:63] if ch.isprintable()) for value in others[:SHOWN_CLUSTERS])
    more = f' 等 {len(others)} 个' if len(others) > SHOWN_CLUSTERS else ''
    return {'name': METRICS_LABEL_CHECK, 'status': 'warning',
            'message': f'时序库最近一天没有 {key}="{env}" 的指标（{key} 现有的值：{shown}{more}）。{fix}'}


def merge_conflicts(*groups):
    """同一个资源只列一次，原因合并"""
    merged = {}
    for item in (item for group in groups for item in group):
        key = (item['kind'], item['namespace'], item['name'], item.get('id', ''))
        if key not in merged:
            merged[key] = dict(item)
        elif item['reason'] not in merged[key]['reason']:
            merged[key]['reason'] += '；' + item['reason']
    return list(merged.values())


class TakeoverRequired(InstallError):
    """目标集群里已有 Agent 资源（修复时还可能是找不到这个集群的 Agent），或控制端有旧安装记录：
    管理员确认后可以强制覆盖安装（页面据 forceable 显示按钮）"""

    def __init__(self, items):
        resources = [item for item in items if item['kind'] not in (MISSING_AGENT, RECORD)]
        records = [item for item in items if item['kind'] == RECORD]
        parts = [item['reason'] for item in items if item['kind'] == MISSING_AGENT]
        if resources:
            listed = '、'.join(f'{item["kind"]}/{item["name"]}（{item["reason"]}）' for item in resources[:6])
            more = f' 等 {len(resources)} 个资源' if len(resources) > 6 else ''
            parts.append(f'目标集群已有 Agent 资源，不会直接覆盖：{listed}{more}')
        if records:
            listed = '、'.join(f'{item["name"]}（{item["reason"]}）' for item in records[:6])
            more = f' 等 {len(records)} 条' if len(records) > 6 else ''
            parts.append(f'控制端有旧的安装记录：{listed}{more}')
        if records and resources:
            what = '删除旧安装记录并接管这些资源'
        elif records:
            what = '删除旧安装记录'
        elif resources:
            what = '接管这些资源'
        else:
            what = '没有问题'
        super().__init__(f'{"。".join(parts)}。确认{what}后，选择「强制覆盖安装」', 409)
        self.items = items


def ai_kubeconfig(parsed, token):
    """自动配置的 AI Kubeconfig：集群段（API Server 地址、CA、tls-server-name）沿用这次安装用的 kubeconfig，
    凭据换成 Agent 服务账号的令牌。上传的 kubeconfig 本身仍然用完即删，不长期保存。"""
    cluster = copy.deepcopy(parsed['config']['clusters'][0]['cluster'])
    return {'apiVersion': 'v1', 'kind': 'Config', 'current-context': AI_CONTEXT,
            'clusters': [{'name': AI_CONTEXT, 'cluster': cluster}],
            'users': [{'name': AI_CONTEXT, 'user': {'token': token}}],
            'contexts': [{'name': AI_CONTEXT, 'context': {'cluster': AI_CONTEXT, 'user': AI_CONTEXT, 'namespace': 'default'}}]}


def metrics_query(label, env, installation):
    """每个抓取任务最近一次成功抓取（up == 1）的样本时间。

    timestamp() 要直接作用在原始序列上：VictoriaMetrics 对比较运算的结果取 timestamp()，得到的是按 5 分钟对齐的
    计算点，不是样本时间，「上线后有新样本」要等到下一个 5 分钟整点才成立，验证常常超时。
    """
    selector = 'up{' + label + '=' + json.dumps(env) + ',kubedoor_installation=' + json.dumps(installation) + '}'
    return f'max by (job) (timestamp({selector}) and ({selector} == 1))'


def auth_hint(task, exc):
    """连接目标集群返回 401 时，说明是哪份凭据失效、该怎么处理；其它错误原样返回。"""
    if getattr(exc, 'http_status', None) != 401:
        return exc
    if task['payload'].get('context') == SETUP_CONTEXT:
        return InstallError('这条安装记录来自安装向导：在本集群安装 Agent 用的是安装向导签发的临时令牌，安装完成后已撤销，'
                            '不能再用它连接集群（已安装的 Agent 不受影响）。需要重新安装或调整配置时，请点「安装新集群」上传 kubeconfig',
                            409, 401)
    return InstallError('kubeconfig 认证失败（HTTP 401）：凭据无效或已过期，请重新上传 kubeconfig', 409, 401)


def seal(value):
    if not re.fullmatch(r'[0-9a-fA-F]{64}', os.environ.get('AI_ENCRYPTION_KEY', '')):
        raise InstallError('控制端尚未配置有效的加密密钥，请重新应用新版 master 安装配置', 503)
    return encrypt_secret(json.dumps(value, ensure_ascii=False))


def unseal(task):
    if not task.get('encrypted') or task['expires_at'] <= utcnow():
        raise InstallError('临时安装凭据已过期，请重新上传 kubeconfig', 409)
    try:
        return json.loads(decrypt_secret(task['encrypted']))
    except ValueError:
        raise InstallError('安装凭据无法解密，请重新上传 kubeconfig', 409) from None


def parse(raw, context=None):
    try:
        return parse_kubeconfig(raw, context)
    except (ValueError, TypeError, KeyError):
        raise InstallError('kubeconfig 无效或依赖本地文件/登录插件，请使用内嵌 CA、token 或客户端证书的配置，并选择有效 context') from None


def summary(resource):
    return {key: resource['metadata'].get(key, '') for key in ('name', 'namespace')} | {'kind': resource['kind']}


def fingerprint(resources):
    return hashlib.sha256(json.dumps(resources, sort_keys=True).encode()).hexdigest()


def metrics_auth(url):
    """地址里的账号密码做成 Basic 认证请求头：和通用配置的「测试」一样先按 latin-1 编码，编不了（例如中文密码）再用 UTF-8"""
    parsed = urlsplit(url)
    if not parsed.username:
        return None
    return probe.basic_auth_header(unquote(parsed.username), unquote(parsed.password or ''))


def address_without_auth(value):
    parsed = urlsplit(value)
    return urlunsplit((parsed.scheme, parsed.netloc.rsplit('@', 1)[-1], parsed.path.rstrip('/'), '', ''))


def error_message(exc):
    if isinstance(exc, TimeoutError):
        return '安装预检超时，请检查 master 到目标 API Server 的网络后重试'
    return str(exc) if isinstance(exc, InstallError) else f'安装服务执行失败（{type(exc).__name__}），请查看对应步骤后重试'


def normalize(raw, default):
    """校验页面提交的安装参数；default 是 install_defaults()（通用配置里的控制端设置都在它里面）"""
    try:
        return normalize_options(raw, default)
    except ValueError as exc:
        raise InstallError(str(exc)) from None


def render(options, **credential):
    """渲染安装资源；参数问题（例如安装 vmagent 却没有远程写地址）按安装错误返回给页面。"""
    try:
        return render_agent(options, **credential)
    except ValueError as exc:
        raise InstallError(str(exc)) from None


def repair_target(value):
    """要修复的集群标识（和安装参数的集群标识同样的规则）"""
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', value):
        raise InstallError('要修复的集群标识无效')
    return value


def agent_cluster_name(config):
    """现有 Agent 配置里的集群名"""
    return str(((config or {}).get('data') or {}).get('PROM_K8S_TAG_VALUE') or '')


class Service:
    def __init__(self, clients, repository=None, kubernetes=Kubernetes, call_agent=None):
        self.clients = clients
        self.repo = repository or Repository()
        self.kubernetes = kubernetes
        # master 内部调 Agent 的函数（修复弹框的检查用，见 health.py）
        self.call_agent = call_agent
        self.tasks = {}
        self.locks = {}
        self.slots = asyncio.Semaphore(INSTALL_CONCURRENCY)
        self.cleanup_task = None
        self.poll_interval = 3
        self.ready_timeout = 300
        self.online_timeout = 120
        self.metrics_timeout = 120
        # 指标验证期间最近一次查询的结果（各任务里已有新样本的抓取任务 / 查询失败的原因），验证失败时用来说明原因
        self.metrics_seen = {}
        self.metrics_errors = {}

    async def open(self):
        await self.repo.expire()
        for task in await self.repo.unfinished():
            if task['status'] == 'running':
                task['status'] = 'interrupted'
                task['payload']['error'] = 'master 已重启，任务暂停；点击重试将核对目标资源后继续'
                for step in task['payload'].get('steps', []):
                    if step['status'] == 'running':
                        step.update(status='error', message='master 重启中断')
                await self.repo.save(task)
        self.cleanup_task = asyncio.create_task(self.cleanup())

    async def cleanup(self):
        while True:
            await asyncio.sleep(60)
            try:
                await self.repo.expire()
            except Exception as exc:
                logger.warning(f'清理安装凭据失败：{type(exc).__name__}')

    async def close(self):
        pending = list(self.tasks.values())
        if self.cleanup_task:
            pending.append(self.cleanup_task)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    def public(self, task):
        payload = copy.deepcopy(task['payload'])
        payload.update({key: task[key] for key in ('id', 'status', 'revision')})
        for key in ('created_at', 'updated_at', 'expires_at'):
            value = task.get(key)
            payload[key] = value.isoformat() if isinstance(value, datetime) else value
        # 部分成功（只差指标验证）的重试只重新查询指标，不需要安装凭据；其余重试要用还没过期的凭据重新连接集群
        payload['retryable'] = task['status'] == 'partial' or bool(
            task.get('encrypted') and task['expires_at'] > utcnow() and task['status'] in ('failed', 'interrupted'))
        payload['target_locked'] = bool(payload.get('applied') or payload.get('target_reserved'))
        return payload

    async def get(self, task_id):
        try:
            uuid.UUID(task_id)
        except (ValueError, TypeError):
            raise InstallError('安装任务不存在', 404) from None
        task = await self.repo.get(task_id)
        if not task:
            raise InstallError('安装任务不存在', 404)
        return task

    async def inspect(self, raw, username, repair=None, context=None):
        """上传 kubeconfig，建安装任务（草稿）。

        repair：修复任务（覆盖安装已接入的集群）{'env', 'source'（REPAIR_SOURCES）, 'origin'（AI Kubeconfig 的来源）}，
        集群标识固定为 env，其余参数按上次网页安装预填；context：要用的 context（AI Kubeconfig 保存时选定的）
        """
        if not isinstance(raw, str) or not raw.strip() or len(raw.encode()) > MAX_CONFIG:
            raise InstallError('请上传不超过 1 MiB 的 kubeconfig YAML / JSON 文件')
        parsed = await asyncio.to_thread(parse, raw, context)
        selected = parsed['context'] or parsed['contexts'][0]['name']
        base = install_defaults()
        if repair:
            options = await self.repair_options(repair['env'], base)
        else:
            env = re.sub(r'[^A-Za-z0-9_-]', '-', selected).strip('-')[:63] or 'cluster'
            options = normalize({'env': env, 'mode': 'full' if base['metrics_available'] else 'agent'}, base)
        now = utcnow()
        task = {'id': str(uuid.uuid4()), 'status': 'draft', 'revision': 0, 'env': '', 'target_uid': '',
                'encrypted': seal({'kubeconfig': raw, 'options': options}),
                'expires_at': now + timedelta(minutes=30), 'created_at': now, 'updated_at': now,
                'payload': {'created_by': username, 'context': selected, 'contexts': parsed['contexts'],
                            'options': public_options(options), 'checks': [], 'steps': [], 'resources': []}}
        if repair:
            task['payload']['repair'] = dict(repair)
        await self.repo.create(task)
        if repair:
            audit.record_bg(username, 'agent.repair.start', env=repair['env'], target=task['id'],
                            detail={'source': repair['source']})
        else:
            audit.record_bg(username, 'agent.install.upload', target=task['id'])
        return task

    async def repair_options(self, env, base):
        """修复的预填参数：集群标识固定为 env；vmagent 和 KubeDoor 地址沿用这个集群上次网页安装的
        （脚本装的没有记录，用默认值）；KSM 跟随 vmagent，node-exporter 自动检测；Agent 版本用推荐版本。"""
        default = {'env': env, 'vmagent': 'install' if base['metrics_available'] else 'reuse'}
        picked = dict(default)
        previous = await self.repo.installed(env)
        previous_options = ((previous or {}).get('payload', {}).get('options') or {})
        for key in REPAIR_KEEP:
            value = previous_options.get(key)
            if isinstance(value, str) and value:
                picked[key] = value
        # 本次改动前的安装记录没有 vmagent 这一项：按当时的 mode 还原，避免旧「仅安装 Agent」被修复成安装 vmagent
        if not previous_options.get('vmagent') and previous_options.get('mode') in ('full', 'agent'):
            picked['vmagent'] = 'install' if previous_options['mode'] == 'full' else 'reuse'
        if not base['metrics_available']:
            # 通用配置里已经没有远程写地址，装不了 vmagent：不装采集组件（集群里已有的不动）
            picked['vmagent'] = 'reuse'
        try:
            return normalize_options(picked, base)
        except ValueError:
            return normalize(default, base)  # 以前记录里的值现在不合规：用默认值

    async def repair(self, env, username):
        """修复 Agent：用这个集群在「AI Kubeconfig」列保存的 kubeconfig 建修复任务（覆盖安装）。

        返回 {'task', 'message'}：这个集群正在安装 / 修复时直接返回那个任务；没有能用的 kubeconfig 时 task 为
        None，message 说明原因（页面改为上传）。集群没接入过 KubeDoor 抛 404。
        """
        env = repair_target(env)
        if not await health.registered(env, self.clients):
            raise InstallError(f'集群 {env} 还没有接入 KubeDoor，请用「安装 Agent」', 404)
        for task in await self.repo.list():
            if task['env'] == env and task['status'] == 'running':
                return {'task': task, 'message': '这个集群正在安装或修复，下面是当前进度'}
        saved = await self.saved_kubeconfig(env, username)
        if 'error' in saved:
            return {'task': None, 'message': saved['error']}
        try:
            task = await self.inspect(saved['content'], username, context=saved['context'],
                                      repair={'env': env, 'source': 'ai-connection', 'origin': saved['origin']})
        except InstallError as exc:
            if exc.status == 503:
                raise
            return {'task': None, 'message': f'保存的 AI Kubeconfig 不能用来安装（{exc}）'}
        return {'task': task, 'message': ''}

    async def saved_kubeconfig(self, env, username):
        """从 kubedoor-ai 取这个集群保存的 AI Kubeconfig（内部接口，明文只在 master 和 kubedoor-ai 之间传，
        随后和上传的一样只放进加密的安装材料）。返回 {'content', 'context', 'origin'}，取不到返回 {'error': 原因}"""
        internal = os.environ.get('AI_INTERNAL_TOKEN', '')
        if not internal:
            return {'error': '控制端没有配置 AI 内部令牌（AI_INTERNAL_TOKEN），取不到保存的 AI Kubeconfig'}
        headers = {'X-Kubedoor-Token': internal, 'X-User-Name': username or 'kubedoor', 'X-User-Permission': 'admin'}
        url = f'{AI_URL}/api/ai/internal/connections/{quote(env, safe="")}/kubeconfig'
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20, connect=5)) as session:
                async with session.get(url, headers=headers, allow_redirects=False) as response:
                    status, text = response.status, await response.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning(f'修复 Agent 时连不上 kubedoor-ai：{type(exc).__name__}')
            return {'error': '连不上 kubedoor-ai，取不到保存的 AI Kubeconfig'}
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if status == 200 and isinstance(data, dict) and isinstance(data.get('content'), str) and data.get('context'):
            return {'content': data['content'], 'context': data['context'],
                    'origin': 'agent-install' if data.get('origin') == 'agent-install' else 'upload'}
        error = data.get('error') if isinstance(data, dict) else None
        code = error.get('code') if isinstance(error, dict) else None
        if status == 404 and code == 'connection_missing':
            return {'error': '这个集群还没有保存 AI Kubeconfig'}
        if status == 404:
            return {'error': 'kubedoor-ai 版本较旧，不支持取回 AI Kubeconfig（要和控制端一起升级）'}
        reason = error.get('message') if isinstance(error, dict) else None
        reason = ' '.join(str(reason or f'HTTP {status}').split())[:200]
        return {'error': f'取不到保存的 AI Kubeconfig（{reason}）'}

    async def preflight(self, task_id, context, raw_options, force=False):
        """force：管理员已确认可以接管目标集群里已有的 Agent 资源（强制覆盖安装）"""
        async with self.locks.setdefault(task_id, asyncio.Lock()):
            task = await self.get(task_id)
            if task['status'] not in ('draft', 'ready', 'failed', 'partial', 'interrupted'):
                raise InstallError('当前任务不能修改安装计划，请创建新的安装任务', 409)
            material = unseal(task)
            options = normalize(raw_options, install_defaults())
            previous = material['options']
            repair = task['payload'].get('repair')
            if repair and options.get('env') != repair['env']:
                raise InstallError(f'修复时集群唯一标识不能修改，要和现在的一样：{repair["env"]}', 409)
            if (task['payload'].get('applied') or task['payload'].get('target_reserved')) and (
                    context != task['payload']['context'] or options['env'] != previous['env']):
                raise InstallError('任务已开始安装，不能更换目标 context 或集群标识；请新建安装任务', 409)
            if not options.get('env') or not options.get('master_url'):
                raise InstallError('请填写集群唯一标识和目标集群可访问的 KubeDoor 地址')
            if installs_vmagent(options) and not options.get(WRITE_KEY):
                raise InstallError(NO_WRITE_URL)
            # 机器人地址只放进加密的安装材料：页面只看到 IM 类型、@ 人和「已填写」，留空表示沿用上次检测填的
            options['notification'] = check_notification(options.get('notification'), previous.get('notification'))
            options['installation_id'] = task['id']
            # 页面上显示用户选的（例如「自动检测」）；检测出的安装还是复用只进加密的计划，写在「采集组件」的说明里
            requested = public_options(options)
            checks = []
            task['status'] = 'draft'
            task['payload'].update(context=context, options=requested, checks=checks, error='', takeover=[], force=False)
            try:
                parsed = await asyncio.to_thread(parse, material['kubeconfig'], context)
                async with asyncio.timeout(100), self.kubernetes(parsed) as kube:
                    version = await kube.request('GET', '/version')
                    identity = await kube.request('GET', '/api/v1/namespaces/kube-system')
                    target_uid = identity['metadata']['uid']
                    checks.append({'name': '集群连接', 'status': 'success', 'message': version.get('gitVersion', '已连接')})
                    task['env'], task['target_uid'] = options['env'], target_uid
                    existing = await self.check_identity(task, options, kube, checks)
                    await self.components(options, kube, checks)
                    if not installs_vmagent(options):
                        checks.append(await metrics_label_check(options))
                    resources = render(options, username='preflight', password='preflight')
                    task['payload']['resources'] = [summary(item) for item in resources]
                    takeover = merge_conflicts(existing, await self.resource_conflicts(task, kube, resources))
                    task['payload']['takeover'] = takeover
                    if takeover and not force:
                        raise TakeoverRequired(takeover)
                    # 修复任务本身就是覆盖安装：目标资源可能由其它字段管理器（kubectl、旧安装器）
                    # 创建，资源归属检查看不出来，服务端 apply 会报 409；修复时始终接管字段。
                    apply_force = bool(takeover) or bool(repair)
                    task['payload']['force'] = apply_force
                    await self.check_resources(kube, resources, force=apply_force)
                    checks.append({'name': '安装权限与资源', 'status': 'success', 'message': '权限、资源归属与可用的服务端预检通过'})
                    records = [item for item in takeover if item['kind'] == RECORD]
                    taken = [item for item in takeover if item['kind'] not in (MISSING_AGENT, RECORD)]
                    if records:
                        checks.append({'name': '强制覆盖', 'status': 'warning',
                                       'message': f'将删除 {len(records)} 条旧的安装记录（旧 Agent 已离线）后重装'})
                    if taken:
                        checks.append({'name': '强制覆盖', 'status': 'warning',
                                       'message': f'将接管目标集群里已有的 {len(taken)} 个 Agent 资源，原来的 Agent 会改连当前控制端'})
                    if any(item['kind'] == MISSING_AGENT for item in takeover):
                        checks.append({'name': '强制覆盖', 'status': 'warning',
                                       'message': f'目标集群里没有找到集群 {options["env"]} 的 Agent，已确认用这个 kubeconfig 覆盖安装'})
                    checks.append({'name': '返回控制端的网络', 'status': 'warning',
                                   'message': '安装后将从 Agent 实际连接确认，请确保目标集群可访问所填 KubeDoor 地址'})
                    task['payload']['plan_digest'] = fingerprint(resources)
                    task['status'] = 'ready'
            except Exception as exc:
                checks.append({'name': '安装预检', 'status': 'error', 'message': error_message(auth_hint(task, exc)),
                               **({'forceable': True} if isinstance(exc, TakeoverRequired) else {})})
            material['options'] = options
            task['encrypted'] = seal(material)
            task['expires_at'] = utcnow() + timedelta(minutes=30)
            # 修复时命名空间以目标集群里现有 Agent 所在的为准（check_identity 可能改了它）
            requested['namespace'] = options['namespace']
            task['payload']['options'] = requested
            await self.repo.save(task)
            return task

    async def check_identity(self, task, options, kube, checks=None):
        """核对集群标识和目标命名空间里已有的 Agent。控制端自己记录里的冲突：
        旧记录的 Agent 已离线时放进强制覆盖清单（确认后删除旧记录再安装）；
        Agent 在线、或安装任务正在执行时仍然直接报错。目标集群里已有、不属于这次安装的 Agent
        返回成「需要强制覆盖才能接管」的清单。

        修复任务（payload.repair）见 repair_identity。checks：预检时传入，修复任务在里面写一行「现有 Agent」
        """
        records = []
        for other in await self.repo.same_cluster(options['env'], task['target_uid'], task['id']):
            if other['status'] == 'running':
                raise InstallError('目标集群已有安装任务正在执行', 409)
            if other['env'] != options['env'] or other['target_uid'] != task['target_uid']:
                if self.agent_online(other['env']):
                    raise InstallError('集群标识已被其它集群使用，或目标集群已使用另一标识接入', 409)
                created = other.get('created_at')
                created_text = created.strftime('%Y-%m-%d %H:%M') if isinstance(created, datetime) else ''
                status = RECORD_STATUS.get(other['status'], other['status'])
                records.append({
                    'kind': RECORD, 'id': other['id'], 'name': other['env'] or '（空）', 'namespace': '',
                    'target_uid': other['target_uid'],
                    'reason': f'上次状态：{status}{"，" + created_text if created_text else ""}；现在 Agent 已离线，可删除后重装',
                })
        repair = task['payload'].get('repair')
        found = await self.repair_identity(task, options, kube, checks) if repair else None
        if options.get('image_pull_secret'):
            secret_name = options['image_pull_secret']
            existing_secret = await kube.request(
                'GET', f'/api/v1/namespaces/{options["namespace"]}/secrets/{secret_name}', missing_ok=True)
            if not existing_secret:
                # 安装向导可能把控制端装在别的命名空间：镜像拉取 Secret 在那里，Agent 固定装到 kubedoor，
                # 这里复制一份过去；kubeconfig 的 context 命名空间就是控制端命名空间。
                source_namespace = kube.context_namespace
                if source_namespace != options['namespace']:
                    source_secret = await kube.request(
                        'GET', f'/api/v1/namespaces/{source_namespace}/secrets/{secret_name}', missing_ok=True)
                    if source_secret:
                        copied = copy.deepcopy(source_secret)
                        copied['metadata'] = {
                            'name': secret_name, 'namespace': options['namespace'],
                            'labels': copy.deepcopy((source_secret.get('metadata') or {}).get('labels') or {}),
                        }
                        await kube.request('POST', f'/api/v1/namespaces/{options["namespace"]}/secrets', body=copied)
                        existing_secret = copied
            if not existing_secret:
                raise InstallError('指定的镜像拉取 Secret 不存在，请先在 kubedoor 命名空间创建它或使用可公开拉取的镜像')
        if repair:
            return records + (found or [])
        cfg = await kube.request('GET', f'/api/v1/namespaces/{options["namespace"]}/configmaps/{AGENT_CONFIG}', missing_ok=True)
        if cfg:
            reasons = []
            name = agent_cluster_name(cfg)
            if name != options['env']:
                reasons.append(f'现有 Agent 的集群名称是 {name[:64] or "（空）"}')
            if cfg['metadata'].get('labels', {}).get(MANAGED) != 'web-installer':
                reasons.append('脚本安装的 Agent')
            return records + ([conflict('ConfigMap', AGENT_CONFIG, options['namespace'], '；'.join(reasons))] if reasons else [])
        if self.agent_online(options['env']):
            raise InstallError('这个集群标识已有 Agent 登记，请选择其它标识或核对目标集群', 409)
        return records

    def agent_online(self, env):
        """这个集群标识的 Agent 当前是否在线（内存里的连接；离线但连过的还在 clients 里）"""
        return bool((self.clients.get(env) or {}).get('online'))

    async def remove_install_records(self, items):
        """强制覆盖确认后删除控制端里旧的安装记录（takeover 里 kind 为 InstallationRecord 的项）"""
        removed = set()
        for item in items:
            record_id = item.get('id')
            if item['kind'] != RECORD or not record_id or record_id in removed:
                continue
            try:
                await self.repo.delete(record_id)
            except InstallError as exc:
                if exc.status != 404:
                    raise
            removed.add(record_id)

    async def delete_record(self, task_id, username):
        """删除一条安装记录（只允许非 running）；删的是控制端历史，不影响集群里正在运行的 Agent"""
        try:
            uuid.UUID(task_id)
        except (ValueError, TypeError, AttributeError):
            raise InstallError('安装记录 id 格式不正确', 400) from None
        record = await self.repo.delete(task_id)
        audit.record_bg(username, 'agent.install.delete', env=record.get('env'), target=task_id,
                        detail={'status': record.get('status')})
        return {'deleted': [record_summary(record)], 'running': []}

    async def delete_env(self, env, username):
        """删除一个集群标识的全部非 running 安装记录（Agent 管理页「删除安装记录」）"""
        if not isinstance(env, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', env):
            raise InstallError('集群标识无效', 400)
        deleted, running = await self.repo.delete_env(env)
        if deleted:
            audit.record_bg(username, 'agent.install.delete', env=env,
                            target='、'.join(str(record['id']) for record in deleted),
                            detail={'deleted': [record_summary(record) for record in deleted],
                                    'running': [record_summary(record) for record in running]})
        return {'deleted': [record_summary(record) for record in deleted],
                'running': [record_summary(record) for record in running]}

    async def repair_identity(self, task, options, kube, checks):
        """修复任务核对目标集群：这个集群标识本来就登记过，不按「已有 Agent 登记」拒绝，改为在目标集群里找集群名
        为它的 Agent（全集群找 ConfigMap kubedoor-agent-config）：

        - 找到：命名空间以它所在的为准（预检时改掉页面上的；安装时和检测时不一样就停下），脚本装的要强制覆盖确认；
        - 没找到：命名空间里放着别的集群的 Agent 不能拿来修复；以前在这个集群网页安装过（集群 UID 已由
          check_identity 核对）就按记录重装，否则要强制覆盖确认 kubeconfig 连的确实是这个集群。
        """
        env = options['env']
        configs = await kube.list('/api/v1/configmaps', {'fieldSelector': f'metadata.name={AGENT_CONFIG}'})
        mine = sorted((c for c in configs if agent_cluster_name(c) == env), key=lambda c: c['metadata'].get('namespace') or '')
        if len(mine) > 1:
            spaces = '、'.join(c['metadata'].get('namespace') or '' for c in mine)
            raise InstallError(f'目标集群里有 {len(mine)} 套集群名为 {env} 的 Agent（命名空间 {spaces}），请先删掉多余的再修复', 409)
        if mine:
            namespace = mine[0]['metadata'].get('namespace') or options['namespace']
            if namespace != AGENT_NAMESPACE:
                raise InstallError(
                    f'Agent 只能安装在 kubedoor 命名空间；目标集群里集群 {env} 的 Agent 在命名空间 {namespace}，'
                    '请先把它迁移到 kubedoor 或卸载后重新安装', 409)
            script = mine[0]['metadata'].get('labels', {}).get(MANAGED) != 'web-installer'
            if checks is not None:
                checks.append({'name': REPAIR_CHECK, 'status': 'success',
                               'message': f'命名空间 kubedoor 里有集群 {env} 的 Agent（{"脚本" if script else "网页"}安装），修复会覆盖安装它'})
            return [conflict('ConfigMap', AGENT_CONFIG, AGENT_NAMESPACE, '脚本安装的 Agent')] if script else []
        other = await kube.request('GET', f'/api/v1/namespaces/{options["namespace"]}/configmaps/{AGENT_CONFIG}', missing_ok=True)
        if other:
            raise InstallError(f'命名空间 {options["namespace"]} 里是集群 {agent_cluster_name(other)[:64] or "（空）"} 的 Agent，'
                               f'不是 {env}，不能拿来修复；请确认 kubeconfig 连的是集群 {env}', 409)
        if await self.repo.installed(env):
            if checks is not None:
                checks.append({'name': REPAIR_CHECK, 'status': 'warning',
                               'message': f'目标集群里没有找到集群 {env} 的 Agent（可能被删掉了），'
                                          f'按上次的安装记录重新安装到命名空间 {options["namespace"]}'})
            return []
        if checks is not None:
            checks.append({'name': REPAIR_CHECK, 'status': 'warning',
                           'message': f'目标集群里没有找到集群 {env} 的 Agent，也没有这个集群的网页安装记录'})
        return [conflict(MISSING_AGENT, env, '', f'目标集群里没有找到集群 {env} 的 Agent，请确认 kubeconfig 连的是集群 {env}')]

    async def components(self, options, kube, checks):
        """采集组件：KSM 跟随 vmagent（装 vmagent 就装 KSM，不装就不装）；node-exporter 永远自动检测：
        所有 Linux 节点都已经有 node-exporter 就复用，否则安装（怎么算「已有」见 node_exporter_kind）。"""
        vmagent = installs_vmagent(options)
        options['ksm'] = 'install' if vmagent else 'reuse'
        nodes = await kube.list('/api/v1/nodes')
        pods = await kube.list('/api/v1/pods', {'fieldSelector': 'status.phase=Running'})
        coverage = node_exporter_coverage(nodes, pods)
        # 没有 Linux 节点时按「没有」处理，和以前一样
        existing = bool(coverage['nodes']) and not coverage['missing']
        if coverage['covered'] and not existing:
            # 装上去会和这些节点上已有的抢 9100，两个都起不来：说清是哪几个节点没有，让用户先把采集配置统一
            shown = '、'.join(coverage['missing'][:MISSING_NODES_SHOWN])
            if len(coverage['missing']) > MISSING_NODES_SHOWN:
                # 「w2、w3、w4 等 7 个节点上没有发现」：后面是数量短语，不再加空格
                shown = f'{shown} 等 {len(coverage["missing"])} 个节点上没有发现'
            else:
                shown = f'{shown} 节点上没有发现'
            raise InstallError(f'只有部分节点上有 node-exporter（{coverage["covered"]}/{coverage["nodes"]} 个 Linux 节点），'
                               f'{shown}，自动安装会和已有的抢 9100 端口；'
                               '请先把原有的 node-exporter 装到所有节点（或在所有节点上去掉）后重新检测')
        options['node_exporter'] = 'reuse' if existing else 'install'
        checks.append({'name': COLLECTOR_CHECK, 'status': 'success',
                       'message': collector_summary(options, coverage)})

    async def cleanup_components(self, env, username, components, dry_run=True):
        """清理 kubedoor 命名空间里安装器自己装的 vmagent / kube-state-metrics（Agent 管理页「组件」弹层里的清理）。

        用这个集群保存的 AI Kubeconfig 连接（和修复一样）；先核对 kubedoor/kubedoor-agent-config 里的集群名
        就是 env，连错集群什么都不删。只删 CLEANUP_RESOURCES 里列出的固定名字；vmagent-config 先备份再删。
        dry_run（默认）只返回要删的清单，页面确认后传 dry_run=false 才真删。
        """
        env = repair_target(env)
        if not await health.registered(env, self.clients):
            raise InstallError(f'集群 {env} 还没有接入 KubeDoor', 404)
        names = []
        for name in components if isinstance(components, list) else []:
            if name in CLEANUP_RESOURCES and name not in names:
                names.append(name)
        if not names:
            raise InstallError('请选择要清理的组件：vmagent / kube-state-metrics')
        if any(task['env'] == env and task['status'] == 'running' for task in await self.repo.list()):
            raise InstallError('这个集群正在安装或修复，等它结束再清理', 409)
        saved = await self.saved_kubeconfig(env, username)
        if 'error' in saved:
            raise InstallError(saved['error'], 409)
        parsed = await asyncio.to_thread(parse, saved['content'], saved['context'])
        async with self.kubernetes(parsed) as kube:
            await self.confirm_cluster(kube, env)
            plan = []
            for component in names:
                for version, kind, resource_name in CLEANUP_RESOURCES[component]:
                    resource = {'apiVersion': version, 'kind': kind,
                                'metadata': {'name': resource_name, 'namespace': AGENT_NAMESPACE}}
                    if not await kube.get(resource):
                        continue
                    if not await kube.allowed(resource, 'delete'):
                        raise InstallError(f'缺少删除 {kind}/{resource_name} 的权限，没有删除任何资源', 403)
                    plan.append((component, resource))
            items = [{'component': component, 'kind': resource['kind'], 'name': resource['metadata']['name'],
                      'namespace': AGENT_NAMESPACE, 'state': 'planned'} for component, resource in plan]
            result = {'env': env, 'namespace': AGENT_NAMESPACE, 'dry_run': bool(dry_run), 'backups': [], 'items': items}
            if dry_run or not plan:
                result['summary'] = (f'命名空间 {AGENT_NAMESPACE} 里没有 {"、".join(names)} 的资源，不需要清理。' if not plan
                                     else f'将删除 {len(plan)} 个资源（ConfigMap 会先备份）。')
                return result
            configs = [resource for _, resource in plan if resource['kind'] in ('ConfigMap', 'Secret')]
            if configs:
                result['backups'] = await backup_existing(kube, configs, f'cleanup-{uuid.uuid4().hex}')
            for item, (_, resource) in zip(items, plan):
                try:
                    await kube.request('DELETE', resource_path(resource))
                    item['state'] = 'deleted'
                except InstallError as exc:
                    item.update(state='failed', error=str(exc))
            failed = [item for item in items if item['state'] == 'failed']
            result['summary'] = (f'已删除 {len(items) - len(failed)} 个资源'
                                 + (f'，备份 {len(result["backups"])} 个配置' if result['backups'] else '')
                                 + (f'，{len(failed)} 个失败' if failed else '') + '。')
            audit.record_bg(username, 'agent.components.cleanup', env=env, target='、'.join(names), success=not failed,
                            detail={'namespace': AGENT_NAMESPACE,
                                    'deleted': [f'{item["kind"]}/{item["name"]}' for item in items if item['state'] == 'deleted'],
                                    'failed': [f'{item["kind"]}/{item["name"]}' for item in failed]})
            return result

    async def confirm_cluster(self, kube, env):
        """清理类操作的前提：kubedoor/kubedoor-agent-config 里的集群名就是 env，连错集群什么都不删"""
        config = await kube.request('GET', f'/api/v1/namespaces/{AGENT_NAMESPACE}/configmaps/{AGENT_CONFIG}', missing_ok=True)
        name = agent_cluster_name(config)
        if name != env:
            where = f'属于集群 {name[:64]}' if name else '不存在'
            raise InstallError(f'无法确认这个 kubeconfig 连的是集群 {env}：命名空间 {AGENT_NAMESPACE} 里的 Agent 配置{where}，'
                               f'没有删除任何资源', 409)

    async def dedupe_components(self, env, username, scope, dry_run=True, confirm=None):
        """Agent 管理页「清理重复组件」：同一个采集组件在 kubedoor 命名空间和其他命名空间各有一套时删掉一边（规则见 dedupe.py）。

        和组件弹层里的清理一样用这个集群保存的 AI Kubeconfig 连接，先核对集群身份。dry_run（默认）只返回计划；
        页面确认后传 dry_run=false 和 confirm（检查结果里要删的资源 uid），重新检查后只删 uid 在 confirm 里的，
        删除请求带 uid 前置条件。ConfigMap 先备份，备份失败什么都不删。
        """
        env = repair_target(env)
        if scope not in dedupe.SCOPES:
            raise InstallError('清理范围只能是 kubedoor（kubedoor 命名空间里的）、others（其他命名空间里的重复组件）'
                              '或 foreign（所有非 kubedoor 命名空间里的采集组件）')
        if not dry_run and (not isinstance(confirm, list) or not confirm
                            or not all(isinstance(uid, str) and uid for uid in confirm)):
            raise InstallError('请先检查，并确认要删除的资源')
        if not await health.registered(env, self.clients):
            raise InstallError(f'集群 {env} 还没有接入 KubeDoor', 404)
        if any(task['env'] == env and task['status'] == 'running' for task in await self.repo.list()):
            raise InstallError('这个集群正在安装或修复，等它结束再清理', 409)
        lock = self.locks.setdefault(('cleanup', env), asyncio.Lock())
        if not dry_run and lock.locked():
            raise InstallError('这个集群正在清理，等它结束再试', 409)
        saved = await self.saved_kubeconfig(env, username)
        if 'error' in saved:
            raise InstallError(saved['error'], 409)
        parsed = await asyncio.to_thread(parse, saved['content'], saved['context'])
        async with self.kubernetes(parsed) as kube:
            await self.confirm_cluster(kube, env)
            if dry_run:
                return dedupe.result(env, scope, True, await self.dedupe_plan(kube, env, scope))
            if lock.locked():
                raise InstallError('这个集群正在清理，等它结束再试', 409)
            async with lock:
                plan = await self.dedupe_plan(kube, env, scope)
                return await self.dedupe_execute(kube, env, username, scope, plan, confirm)

    async def dedupe_plan(self, kube, env, scope):
        """连着目标集群算出清理计划：{'items', 'skipped', 'warnings', 'actions', 'follow'}（follow 是删除之后要做的事）"""
        if scope == 'foreign':
            return await self.foreign_plan(kube, env)
        workloads = []
        for version, kind, plural in dedupe.WORKLOADS:
            for obj in await kube.list(f'/apis/{version}/{plural}'):
                obj.update(apiVersion=version, kind=kind)
                workloads.append(obj)
        found = dedupe.locate(workloads)
        ksm_services, node_pods, linux_nodes = [], [], set()
        if dedupe.has_both(found, 'kube-state-metrics'):
            ksm_services = await kube.list('/api/v1/services', {'labelSelector': f'{dedupe.KSM_LABEL}=kube-state-metrics'})
        if scope == 'kubedoor' and dedupe.has_both(found, 'node-exporter'):
            # 删 kubedoor 里的 node-exporter 前，确认留下的在所有 Linux 节点上都用主机网络监听 9100
            linux_nodes = {node['metadata']['name'] for node in await kube.list('/api/v1/nodes')
                           if (node['metadata'].get('labels') or {}).get('kubernetes.io/os', 'linux') == 'linux'}
            for namespace in sorted({item['metadata']['namespace'] for item in dedupe.sides(found, 'node-exporter')[1]}):
                node_pods += await kube.list(f'/api/v1/namespaces/{quote(namespace, safe="")}/pods')
        tag = f'{general_settings.value("prom_k8s_tag_key")}="{env}"'
        deletions, skipped, warnings = dedupe.choose(scope, found, ksm_services=ksm_services, node_pods=node_pods,
                                                     linux_nodes=linux_nodes, tag=tag)
        namespaces = {}
        for namespace in sorted({workload['metadata']['namespace'] for _, workload in deletions}):
            deleting = [workload for _, workload in deletions if workload['metadata']['namespace'] == namespace]
            namespaces[namespace] = await self.namespace_state(kube, namespace, deleting, workloads, scope)
        items, notes = dedupe.resources(scope, deletions, namespaces)
        pin = saved = None
        if dedupe.sides(found, 'vmagent')[0] and any(component == 'kube-state-metrics' for component, _ in deletions):
            pin = dedupe.current_pin(await kube.get(dedupe.VMAGENT_CONFIG))
        if scope == 'kubedoor' and any(workload['metadata']['namespace'] == AGENT_NAMESPACE for _, workload in deletions):
            previous = await self.repo.installed(env)
            if previous:
                saved = (previous.get('payload') or {}).get('options') or {}
            elif any(component == 'vmagent' for component, _ in deletions):
                warnings.append('这个集群没有网页安装记录，以后「修复」会按默认重新安装 vmagent：'
                                '修复时请把采集组件里的 vmagent 改成不安装')
        actions, follow = dedupe.follow_up(scope, deletions, found, ksm_services, pin, saved)
        return {'items': items, 'skipped': skipped, 'warnings': warnings + notes, 'actions': actions, 'follow': follow}

    async def foreign_plan(self, kube, env):
        """清理非 kubedoor 命名空间里的采集组件：Prometheus、vmagent、kube-state-metrics、node-exporter。

        不要求 kubedoor 里有对应组件，也不做「不删最后一套」的保护（用户明确要清理集群里原有的监控栈）。
        和 dedupe_plan 一样只删工作负载和只有它在用的 Service、ConfigMap；ConfigMap 先备份。
        清理后 kubedoor 里没有采集时只提醒，不阻止。
        """
        workloads = []
        for version, kind, plural in dedupe.WORKLOADS:
            for obj in await kube.list(f'/apis/{version}/{plural}'):
                obj.update(apiVersion=version, kind=kind)
                workloads.append(obj)
        found = dedupe.locate(workloads)
        deletions, skipped, warnings = dedupe.foreign(found)
        namespaces = {}
        for namespace in sorted({workload['metadata']['namespace'] for _, workload in deletions}):
            deleting = [workload for _, workload in deletions if workload['metadata']['namespace'] == namespace]
            namespaces[namespace] = await self.namespace_state(kube, namespace, deleting, workloads, 'others')
        items, notes = dedupe.resources('others', deletions, namespaces)
        if not dedupe.sides(found, 'vmagent')[0] and not dedupe.sides(found, 'prometheus')[0]:
            warnings.append('kubedoor 命名空间里没有 vmagent / Prometheus：清理后这个集群不再有 KubeDoor 的采集，'
                            '监控页面会没有数据；要恢复请用「修复」安装 vmagent')
        if any(component == 'kube-state-metrics' for component, _ in deletions):
            config = await kube.get(dedupe.VMAGENT_CONFIG)
            pin = dedupe.current_pin(config) if config else None
            deleted = {dedupe.meta(workload).get('namespace') for component, workload in deletions
                       if component == 'kube-state-metrics'}
            if pin and set(pin['namespaces']) & deleted:
                namespaces = '、'.join(sorted(set(pin['namespaces']) & deleted))
                warnings.append(f'KubeDoor 的 vmagent 还指向 {namespaces} 的 kube-state-metrics；'
                                '清理后请用「修复」同步 vmagent 的抓取配置，否则采不到对象指标')
        return {'items': items, 'skipped': skipped, 'warnings': warnings + notes, 'actions': [],
                'follow': {'repin': None, 'options': {}}}

    async def namespace_state(self, kube, namespace, deleting, workloads, scope):
        """判断「只有它在用」要看的东西：同命名空间的其他工作负载、Service、Pod、CronJob，
        以及要删的工作负载引用的 ConfigMap、ServiceAccount（只有清理 kubedoor 里的才删 ServiceAccount）"""
        path = quote(namespace, safe='')
        services = await kube.list(f'/api/v1/namespaces/{path}/services')
        for service in services:
            service.update(apiVersion='v1', kind='Service')
        state = {'workloads': [item for item in workloads if item['metadata'].get('namespace') == namespace],
                 'services': services, 'pods': await kube.list(f'/api/v1/namespaces/{path}/pods'),
                 'cronjobs': await self.cronjobs(kube, path), 'configmaps': {}, 'serviceaccounts': {}}
        for workload in deleting:
            spec = dedupe.pod_spec(workload)
            for name in sorted(dedupe.configmap_refs(spec)):
                if name not in state['configmaps']:
                    state['configmaps'][name] = await self.get_object(kube, 'ConfigMap', name, namespace)
            account = dedupe.service_account(spec)
            if scope == 'kubedoor' and account != 'default' and account not in state['serviceaccounts']:
                state['serviceaccounts'][account] = await self.get_object(kube, 'ServiceAccount', account, namespace)
        return state

    @staticmethod
    async def get_object(kube, kind, name, namespace):
        obj = await kube.get({'apiVersion': 'v1', 'kind': kind, 'metadata': {'name': name, 'namespace': namespace}})
        if obj:
            obj.update(apiVersion='v1', kind=kind)
        return obj

    @staticmethod
    async def cronjobs(kube, namespace):
        """命名空间里的 CronJob；没有 batch/v1（1.21 以前的集群）时用 v1beta1，都列不出来返回 None（ConfigMap 就不删）"""
        for version in ('batch/v1', 'batch/v1beta1'):
            try:
                return await kube.list(f'/apis/{version}/namespaces/{namespace}/cronjobs')
            except InstallError:
                continue
        return None

    async def dedupe_execute(self, kube, env, username, scope, plan, confirm):
        """按重新检查的计划执行：只删 uid 在 confirm 里的；先查权限、备份 ConfigMap，再按工作负载 → Service →
        ConfigMap → ServiceAccount 的顺序删（带 uid 前置条件），最后做改抓 kube-state-metrics、更新安装选项"""
        confirmed = set(confirm)
        run = [entry for entry in plan['items'] if entry['uid'] in confirmed]
        for entry in plan['items']:
            if entry['uid'] not in confirmed:
                entry.update(state='skipped', error='检查时没有这一项（检查之后集群有变化），没有删除；需要时重新检查')
        stale = sorted(confirmed - {entry['uid'] for entry in plan['items']})
        follow = plan['follow']
        ksm_run = any(entry['component'] == 'kube-state-metrics' and entry['kind'] in dedupe.WORKLOAD_KINDS for entry in run)
        repin = follow['repin'] if ksm_run else None
        for entry in run:
            if not await kube.allowed(entry['_resource'], 'delete'):
                raise InstallError(f'缺少删除 {entry["namespace"]}/{entry["kind"]}/{entry["name"]} 的权限，没有删除任何资源', 403)
        if repin:
            for resource in (dedupe.VMAGENT_CONFIG, dedupe.VMAGENT_DEPLOYMENT):
                if not await kube.allowed(resource, 'patch'):
                    raise InstallError(f'缺少修改 {AGENT_NAMESPACE}/{resource["kind"]}/{resource["metadata"]["name"]} 的权限，'
                                       '没有删除任何资源', 403)
        tag = f'dedupe-{uuid.uuid4().hex}'
        configs = [entry['_resource'] for entry in run if entry['kind'] == 'ConfigMap']
        backups = await backup_existing(kube, configs, tag) if configs else []
        named = {(backup['namespace'], backup['name']): backup['backup'] for backup in backups}
        for entry in run:
            if entry['kind'] == 'ConfigMap':
                entry['backup_name'] = named.get((entry['namespace'], entry['name']), '')
        gone = set()   # 已经删掉（或本来就不在了）的工作负载：(命名空间, 'Kind/名称')
        for entry in sorted(run, key=lambda item: dedupe.DELETE_ORDER.get(item['kind'], len(dedupe.DELETE_ORDER))):
            workload = entry['kind'] in dedupe.WORKLOAD_KINDS
            if not workload and (entry['namespace'], entry['workload']) not in gone:
                # 工作负载没删掉（失败、或检查之后被重建没确认）：它还在用这些 Service / ConfigMap，不能删
                entry.update(state='skipped', error=f'{entry["workload"]} 没有删除，它用的资源也不删')
                continue
            options = {'apiVersion': 'v1', 'kind': 'DeleteOptions', 'propagationPolicy': 'Background',
                       'preconditions': {'uid': entry['uid']}}
            try:
                response = await kube.request('DELETE', resource_path(entry['_resource']), body=options, missing_ok=True)
            except InstallError as exc:
                entry.update(state='failed', error='检查之后被删掉重建过（uid 变了），没有删除' if exc.http_status == 409 else str(exc))
                continue
            if response is None:
                entry.update(state='skipped', error='已经不存在')
            else:
                entry['state'] = 'deleted'
            if workload:
                gone.add((entry['namespace'], entry['workload']))
        done = {(entry['namespace'] == AGENT_NAMESPACE, entry['component']) for entry in run
                if entry['kind'] in dedupe.WORKLOAD_KINDS and entry['state'] == 'deleted'}
        actions = []
        if repin and any(component == 'kube-state-metrics' for _, component in done):
            action = next(action for action in plan['actions'] if action['key'] == 'repin_ksm')
            try:
                backups += await self.repin_ksm(kube, repin, tag)
                action['state'] = 'done'
            except (InstallError, ValueError) as exc:
                action.update(state='failed', error=f'{exc}；KubeDoor 的 vmagent 可能采不到 kube-state-metrics，请「修复」这个集群')
            actions.append(action)
        changes, texts = {}, []
        for component, (key, value, text) in dedupe.OPTION_CHANGES.items():
            if (True, component) in done and key in follow['options']:
                changes[key] = value
                texts.append(text)
        if changes:
            action = {'key': 'options', 'state': 'done', 'message': '以后修复这个集群时' + '、'.join(texts) + '（更新上次安装的采集选项）'}
            try:
                await self.update_install_options(env, changes, username)
            except Exception as exc:
                action.update(state='failed', error=f'更新安装选项失败（{error_message(exc)}），以后修复时请手动改采集组件')
            actions.append(action)
        plan['actions'] = actions
        failed = [entry for entry in run if entry['state'] == 'failed']
        audit.record_bg(username, 'agent.components.foreign' if scope == 'foreign' else 'agent.components.dedupe',
                        env=env, target=scope,
                        success=not failed and all(action['state'] == 'done' for action in actions),
                        detail={'scope': scope,
                                'deleted': [f'{e["namespace"]}/{e["kind"]}/{e["name"]}' for e in run if e['state'] == 'deleted'],
                                'failed': [f'{e["namespace"]}/{e["kind"]}/{e["name"]}' for e in failed],
                                'backups': [backup['backup'] for backup in backups],
                                'actions': [{'key': action['key'], 'state': action['state']} for action in actions]})
        return dedupe.result(env, scope, False, plan, backups, stale)

    async def repin_ksm(self, kube, target, tag):
        """KubeDoor 的 vmagent 改抓 target 的 kube-state-metrics：备份 vmagent-config → 改抓取任务 → 重启 vmagent。

        ConfigMap 用安装器同一个字段管理器做服务端 apply（带上现有的全部 data 和 labels），以后安装 / 修复不会字段冲突；
        重启用单独的字段管理器改 Pod 模板注解（和 kubectl rollout restart 一样）。返回 vmagent-config 的备份。
        """
        config = await kube.get(dedupe.VMAGENT_CONFIG)
        if not config:
            raise InstallError(f'找不到 {AGENT_NAMESPACE}/vmagent-config')
        data = dict(config.get('data') or {})
        data['scrape.yml'] = dedupe.repin(data.get('scrape.yml') or '', target)
        backups = await backup_existing(kube, [dedupe.VMAGENT_CONFIG], tag)
        labels = (config.get('metadata') or {}).get('labels') or {}
        await kube.apply({'apiVersion': 'v1', 'kind': 'ConfigMap',
                          'metadata': {**copy.deepcopy(dedupe.VMAGENT_CONFIG['metadata']), **({'labels': labels} if labels else {})},
                          'data': data}, force=True)
        restarted = {'spec': {'template': {'metadata': {'annotations': {'kubectl.kubernetes.io/restartedAt': utcnow().isoformat()}}}}}
        await kube.request('PATCH', resource_path(dedupe.VMAGENT_DEPLOYMENT), body=restarted,
                           params={'fieldManager': 'kubedoor-dedupe'}, content_type='application/merge-patch+json')
        return backups

    async def update_install_options(self, env, changes, username):
        """清理了 kubedoor 里的采集组件后，改这个集群「上次安装」记录的采集选项（修复时沿用它，见 repair_options）"""
        previous = await self.repo.installed(env)
        if not previous:
            raise InstallError('没有这个集群的网页安装记录')
        payload = previous['payload']
        payload['options'] = {**(payload.get('options') or {}), **changes}
        payload.setdefault('collector_changes', []).append(
            {'by': username, 'at': utcnow().isoformat(), 'source': 'dedupe', 'changes': changes})
        await self.repo.save(previous)

    async def preserve_vmagent_jobs(self, kube, resource):
        """修复 / 重装时保留控制端「采集任务配置」页下发过的 vmagent-jobs。

        安装模板里的 vmagent-jobs 是空的；集群里已有的 common.yml / cluster.yml 是管理员在页面上
        配置并下发过的，不能被空内容覆盖。没有或读不到时按模板里的空内容安装。
        """
        if resource.get('kind') != 'ConfigMap' or resource.get('metadata', {}).get('name') != 'vmagent-jobs':
            return
        existing = await kube.get(resource)
        data = (existing or {}).get('data') or {}
        for key in ('common.yml', 'cluster.yml'):
            if isinstance(data.get(key), str):
                resource.setdefault('data', {})[key] = data[key]

    async def resource_conflicts(self, task, kube, resources):
        """目标集群里已有、但不属于这次安装的资源：没有确认强制覆盖时不能接管"""
        found = []
        for resource in resources:
            if resource['kind'] == 'Namespace':
                continue
            current = await kube.get(resource)
            if not current:
                continue
            labels = current['metadata'].get('labels', {})
            if labels.get(MANAGED) != 'web-installer':
                reason = '不是网页安装创建的：脚本安装或其他工具装的'
            else:
                owner = labels.get(OWNER)
                if not owner or owner == task['id']:
                    continue
                previous = await self.repo.get(owner)
                if previous and previous['target_uid'] == task['target_uid'] and previous['env'] == task['env']:
                    continue    # 当前控制端以前给同一个集群装的：重装就是更新它
                reason = '属于另一项安装：安装记录不在当前控制端，或集群名称不同'
            found.append(conflict(resource['kind'], resource['metadata']['name'], resource['metadata'].get('namespace', ''), reason))
        return found

    async def check_resources(self, kube, resources, force=False):
        """权限与服务端 dry-run；force 时服务端应用强制接管其他字段管理器的字段（已确认强制覆盖）"""
        namespace = next(r for r in resources if r['kind'] == 'Namespace')
        namespace_exists = await kube.get(namespace)
        permissions = set()
        for resource in resources:
            for verb in ('get', 'patch', 'create'):
                key = (resource['apiVersion'], resource['kind'], resource['metadata'].get('namespace'), verb)
                if key not in permissions:
                    if not await kube.allowed(resource, verb):
                        raise InstallError(f'缺少 {verb} {resource["kind"]} 权限')
                    permissions.add(key)
            if resource['kind'] == 'Namespace':
                if not namespace_exists:
                    await kube.apply(resource, dry_run=True)
            elif 'namespace' not in resource['metadata'] or namespace_exists:
                await kube.apply(resource, dry_run=True, force=force)

    async def takeover_check(self, task, options, kube, resources, force):
        """汇总需要强制覆盖的已有资源；没有确认强制覆盖就拒绝（列出全部资源），确认了就带着清单继续"""
        found = merge_conflicts(await self.check_identity(task, options, kube),
                                await self.resource_conflicts(task, kube, resources))
        if found and not force:
            raise TakeoverRequired(found)
        return found

    async def start(self, task_id, revision, retry=False):
        async with self.locks.setdefault(task_id, asyncio.Lock()):
            task = await self.get(task_id)
            if task['status'] == 'running':
                return task
            allowed = ('failed', 'partial', 'interrupted') if retry else ('ready',)
            if task['status'] not in allowed or (not retry and revision != task['revision']):
                raise InstallError('安装计划已变化或尚未通过预检，请重新检测', 409)
            if retry and task['status'] == 'partial':
                return await self.start_reverify(task)
            unseal(task)
            task['status'] = 'running'
            task['payload']['error'] = ''
            task['payload']['steps'] = [{'name': name, 'status': 'pending', 'message': ''} for name in STEP_NAMES]
            task['expires_at'] = utcnow() + timedelta(hours=24)
            await self.repo.save(task)
            job = asyncio.create_task(self.run(task))
            self.tasks[task_id] = job
            job.add_done_callback(lambda _: self.tasks.pop(task_id, None))
            audit.record_bg(task['payload']['created_by'], 'agent.install.start', env=task['env'], target=task_id)
            return task

    async def step(self, task, index, status, message=''):
        task['payload']['steps'][index].update(status=status, message=message)
        await self.repo.save(task)

    async def wait_for(self, predicate, timeout, message):
        end = time.monotonic() + timeout
        while True:
            if await predicate():
                return
            if time.monotonic() >= end:
                raise InstallError(message)
            await asyncio.sleep(self.poll_interval)

    async def run(self, task):
        index = 0
        try:
            async with self.slots:
                material = unseal(task)
                options = material['options']
                await self.step(task, 0, 'running')
                if WRITE_KEY not in options:
                    # 旧版本做的安装计划（当时 vmagent 写 KubeDoor 指标网关，网关已删除），模板已变，要重新检测
                    raise InstallError('安装计划由旧版本创建，请重新检测后再安装')
                parsed = await asyncio.to_thread(parse, material['kubeconfig'], task['payload']['context'])
                async with self.kubernetes(parsed) as kube:
                    try:
                        identity = await kube.request('GET', '/api/v1/namespaces/kube-system')
                    except InstallError as exc:
                        raise auth_hint(task, exc) from None
                    if identity['metadata']['uid'] != task['target_uid']:
                        raise InstallError('目标集群身份与预检不一致，安装已停止')
                    preview = render(options, username='preflight', password='preflight')
                    if fingerprint(preview) != task['payload']['plan_digest']:
                        raise InstallError('安装模板已更新，请重新创建安装计划')
                    # 预检之后集群里可能又多了别人的资源：再核对一次；预检时确认过强制覆盖才接管
                    force = bool(task['payload'].get('force'))
                    takeover = await self.takeover_check(task, options, kube, preview, force)
                    await self.check_resources(kube, preview, force=force)
                    await self.remove_install_records(takeover)
                    await self.step(task, 0, 'success')
                    index = 1
                    await self.step(task, index, 'running')
                    if 'credential' not in material:
                        credential = {'username': 'agent-' + task['id'].replace('-', ''), 'password': secrets.token_urlsafe(36)}
                        material['credential'] = credential
                        task['payload']['target_reserved'] = True
                        task['encrypted'] = seal(material)
                        await self.repo.save(task)
                    credential = material['credential']
                    user = await auth_store.get_user_by_name(credential['username'])
                    if not user:
                        user = await auth_store.create_user(credential['username'], 'local', 'agent',
                                                            password_hash=await hash_password(credential['password']),
                                                            comment='网页安装 Agent：' + task['env'])
                    elif (user['role'] != 'agent' or not user.get('enabled', True)
                          or not await verify_local(user, credential['password'])):
                        raise InstallError('安装专用账号已被修改，请创建新的安装任务')
                    await auth_store.bind_agent(user['id'], task['env'])
                    task['payload']['agent_user_id'] = user['id']
                    resources = render(options, **credential)
                    for resource in resources:
                        resource['metadata'].setdefault('labels', {}).update({OWNER: task['id'], MANAGED: 'web-installer'})
                    namespace = next(r for r in resources if r['kind'] == 'Namespace')
                    if not await kube.get(namespace):
                        await kube.apply(namespace)
                    # Namespace 预检不落盘；现在补齐 namespaced 资源的 dry-run。
                    for resource in resources:
                        if resource['kind'] != 'Namespace':
                            await kube.apply(resource, dry_run=True, force=force)
                    await self.step(task, index, 'success')
                    index = 2
                    await self.step(task, index, 'running')
                    task['payload']['started_at'] = time.time()
                    await self.repo.save(task)
                    ns = options['namespace']
                    existing_tls = await kube.request(
                        'GET',
                        f'/api/v1/namespaces/{quote(ns, safe="")}/secrets/{WEBHOOK_TLS_SECRET}',
                        missing_ok=True,
                    )
                    tls_data = (existing_tls or {}).get('data') or {}
                    webhook_tls_secret = None
                    if not all(tls_data.get(key) for key in ('tls.crt', 'tls.key', 'ca.crt')):
                        webhook_tls_secret = ensure_webhook_tls_secret_manifest(ns)
                        webhook_tls_secret['metadata'].setdefault('labels', {}).update({
                            OWNER: task['id'],
                            MANAGED: 'web-installer',
                        })
                    # 覆盖前把所有会被覆盖的现有 ConfigMap / Secret（含 TLS Secret）一次备份完；
                    # 备份失败就停，不能出现 TLS 已覆盖、其它配置备份失败的情况
                    to_backup = list(resources)
                    if webhook_tls_secret is not None:
                        to_backup.append(webhook_tls_secret)
                    backups = await backup_existing(kube, to_backup, task['id'])
                    if backups:
                        task['payload']['backups'] = backups
                        task['payload']['backup_message'] = (
                            f'已备份 {len(backups)} 个现有配置：'
                            + '、'.join(f'{item["kind"]}/{item["name"]} → {item["backup"]}' for item in backups[:6])
                            + (' 等' if len(backups) > 6 else '')
                        )
                        await self.repo.save(task)
                    if webhook_tls_secret is not None:
                        await kube.apply(webhook_tls_secret, force=force or bool(existing_tls))
                        task['payload'].setdefault('applied', []).append(summary(webhook_tls_secret))
                        await self.repo.save(task)
                    for resource in resources:
                        if resource['kind'] == 'Namespace':
                            continue
                        await self.preserve_vmagent_jobs(kube, resource)
                        await kube.apply(resource, force=force)
                        task['payload'].setdefault('applied', []).append(summary(resource))
                        await self.repo.save(task)
                    await self.step(task, index, 'success')
                    index = 3
                    await self.step(task, index, 'running')
                    workloads = [r for r in resources if r['kind'] in ('Deployment', 'DaemonSet')]

                    async def ready():
                        return all(await asyncio.gather(*(kube.ready(r) for r in workloads)))

                    try:
                        await self.wait_for(ready, self.ready_timeout, '等待工作负载就绪超时')
                    except InstallError:
                        raise InstallError(await kube.workload_diagnosis(options['namespace'])) from None
                    await self.step(task, index, 'success')
                    index = 4
                    await self.step(task, index, 'running')

                    async def online():
                        client = self.clients.get(task['env'], {})
                        return (client.get('online') and client.get('heartbeat_received')
                                and client.get('agent_user_id') == user['id']
                                and client.get('last_heartbeat', 0) >= task['payload']['started_at'])

                    await self.wait_for(online, self.online_timeout, 'Agent 未连接控制端，请检查目标集群访问 KubeDoor 地址的网络、DNS和认证')
                    await self.step(task, index, 'success')
                    # 只有安装参数里带了别名才写（安装向导第 6 步可填）；网页「安装 Agent」不填别名，
                    # 重装时保留在 Agent 列表里编辑过的别名
                    if options.get('aliases'):
                        await db.pg_execute('UPDATE k8s_agent_status SET aliases=$2 WHERE env=$1', task['env'], options['aliases'])
                    # 安装时填了通知配置：写进「消息通知 → 按集群单独配置」；失败只记结果，不影响安装
                    if options.get('notification'):
                        task['payload']['notification_result'] = await self.save_notification(task, options['notification'])
                        await self.repo.save(task)
                    # 顺带配置该集群的 AI Kubeconfig（Agent 服务账号令牌）；失败只记结果，不影响安装
                    task['payload']['ai_connection'] = await self.configure_ai_connection(task, options, parsed, kube)
                    await self.repo.save(task)
                    task['payload']['metrics_started_at'] = time.time()
                    index = 5
                    if installs_vmagent(options):
                        await self.step(task, index, 'running')
                        try:
                            await self.wait_for(lambda: self.metrics_received(task, options), self.metrics_timeout, '')
                        except InstallError:
                            raise InstallError(await self.metrics_diagnosis(task, options, kube)) from None
                        await self.step(task, index, 'success')
                    else:
                        await self.step(task, index, 'skipped', '没有安装 vmagent，指标由已有的 Prometheus / vmagent 采集')
                    await self.finish_success(task)
        except asyncio.CancelledError:
            task['status'] = 'interrupted'
            task['payload']['error'] = '控制端退出，点击重试将核对已有资源后继续'
            try:
                await self.step(task, index, 'error', task['payload']['error'])
            except Exception:
                pass
            raise
        except Exception as exc:
            task['status'] = 'partial' if index == METRICS_STEP else 'failed'
            task['payload']['error'] = error_message(auth_hint(task, exc))
            try:
                await self.step(task, index, 'error', task['payload']['error'])
            except Exception as save_exc:
                logger.error(f'保存安装失败状态异常：{type(save_exc).__name__}')
            logger.warning(f'Agent 安装 {task["id"]} 步骤 {index + 1} 失败：{type(exc).__name__}')
        finally:
            audit.record_bg(task['payload']['created_by'], 'agent.install.finish', env=task['env'],
                            target=task['id'], success=task['status'] == 'succeeded', detail={'status': task['status']})

    async def configure_ai_connection(self, task, options, parsed, kube):
        """Agent 上线后自动配置该集群的 AI Kubeconfig，返回 {status: saved / skipped / failed, message}。

        凭据用 Agent 服务账号的长期令牌（集群里本来就有的 Secret kubedoor-agent），集群地址和 CA 沿用这次安装的
        kubeconfig：安装向导第 6 步用的临时令牌收尾时会撤销，也不长期保存用户上传的个人凭据。
        交给 kubedoor-ai 的保存接口（先测试连通再保存，不覆盖管理员手动上传的）；任何失败只记结果，不影响安装。
        """
        try:
            token = await self.agent_token(kube, options['namespace'])
        except Exception as exc:
            logger.warning(f'读取 Agent 服务账号令牌失败：{type(exc).__name__}')
            return {'status': 'failed', 'message': f'读取 Agent 服务账号令牌失败（{error_message(exc)}）。{AI_MANUAL_HINT}'}
        if not token:
            return {'status': 'failed', 'message': f'Agent 服务账号的令牌还没有生成（Secret {AGENT_TOKEN_SECRET}）。{AI_MANUAL_HINT}'}
        return await self.save_ai_connection(task, ai_kubeconfig(parsed, token))

    async def agent_token(self, kube, namespace):
        """Agent 服务账号的令牌：Secret 由 K8S 的令牌控制器异步填入，工作负载就绪后一般早就有了，没有就稍等几次"""
        path = f'/api/v1/namespaces/{quote(namespace, safe="")}/secrets/{AGENT_TOKEN_SECRET}'
        for attempt in range(10):
            secret = await kube.request('GET', path, missing_ok=True) or {}
            token = (secret.get('data') or {}).get('token')
            if token:
                return base64.b64decode(token).decode()
            if attempt < 9:
                await asyncio.sleep(self.poll_interval)
        return ''

    async def save_ai_connection(self, task, config):
        internal = os.environ.get('AI_INTERNAL_TOKEN', '')
        if not internal:
            return {'status': 'failed', 'message': f'控制端没有配置 AI 内部令牌（AI_INTERNAL_TOKEN）。{AI_MANUAL_HINT}'}
        headers = {'X-Kubedoor-Token': internal, 'X-User-Name': task['payload'].get('created_by') or 'kubedoor',
                   'X-User-Permission': 'admin'}
        body = {'content': json.dumps(config), 'context': AI_CONTEXT, 'origin': 'agent-install'}
        try:
            # kubedoor-ai 保存前会测试连通（多个 API 调用，每个最多 15 秒）
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=150, connect=10)) as session:
                async with session.put(f"{AI_URL}/api/ai/connections/{quote(task['env'], safe='')}", json=body,
                                       headers=headers, allow_redirects=False) as response:
                    status = response.status
                    data = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            logger.warning(f'自动配置 AI Kubeconfig 时连不上 kubedoor-ai：{type(exc).__name__}')
            return {'status': 'failed', 'message': f'连不上 kubedoor-ai，没有自动配置 AI Kubeconfig。{AI_MANUAL_HINT}'}
        if status == 200 and isinstance(data, dict) and data.get('skipped'):
            return {'status': 'skipped', 'message': '该集群已有手动上传的 AI Kubeconfig，保留不变'}
        if status == 200:
            return {'status': 'saved', 'message': '已用 Agent 服务账号自动配置 AI Kubeconfig'}
        error = data.get('error') if isinstance(data, dict) else None
        reason = ' '.join(str((error.get('message') if isinstance(error, dict) else error) or f'HTTP {status}').split())[:200]
        if status == 422:
            reason = f'kubedoor-ai 用它连接集群的测试没有通过：{reason}'
        return {'status': 'failed', 'message': f'没有自动配置 AI Kubeconfig（{reason}）。{AI_MANUAL_HINT}'}

    async def save_notification(self, task, entry):
        """Agent 上线后把安装时填的通知配置写进消息通知的 clusters[集群]（已有该集群的单独配置就覆盖，
        全局配置和其他集群不动），返回 {status: saved / failed, message}。失败只记结果，不影响安装。"""
        label = channels.TYPE_LABELS.get(entry.get('type'), 'IM')
        try:
            await notify_api.save_cluster_channel(task['env'], entry, task['payload'].get('created_by') or 'kubedoor')
        except ValueError as exc:  # 校验不过（说明里没有机器人地址）
            return {'status': 'failed', 'message': f'没有写入消息通知配置（{exc}），{NOTIFY_MANUAL_HINT}'}
        except Exception as exc:
            # 只记异常类型：数据库报错里可能带着要保存的内容
            logger.warning(f'安装 Agent 后保存集群 {task["env"]} 的消息通知配置失败：{type(exc).__name__}')
            return {'status': 'failed', 'message': f'没有写入消息通知配置（保存失败：{type(exc).__name__}），{NOTIFY_MANUAL_HINT}'}
        return {'status': 'saved', 'message': f'已在消息通知里为集群 {task["env"]} 单独配置{label}机器人'}

    async def finish_success(self, task):
        """安装成功：停用这个集群以前安装留下的 Agent 账号，销毁安装凭据。"""
        task['status'] = 'succeeded'
        user_id = task['payload'].get('agent_user_id')
        for previous in await self.repo.same_cluster(task['env'], task['target_uid'], task['id']):
            old_user = previous['payload'].get('agent_user_id')
            if old_user and old_user != user_id:
                await auth_store.update_user(old_user, enabled=False)
        task['encrypted'] = ''
        await self.repo.save(task)

    async def start_reverify(self, task):
        """部分成功（Agent 已上线，只差指标验证）的重试：只重新验证指标采集，不再连接目标集群。

        前几步都已完成，不需要安装凭据。安装向导在本集群安装时用的是临时令牌，收尾时就撤销了，再连接只会 401。
        调用方持有该任务的锁。
        """
        steps = task['payload'].get('steps') or []
        if len(steps) != len(STEP_NAMES) or not task.get('env'):
            raise InstallError('安装记录不完整，请重新安装', 409)
        task['status'] = 'running'
        task['payload']['error'] = ''
        steps[METRICS_STEP].update(status='pending', message='')
        await self.repo.save(task)
        job = asyncio.create_task(self.reverify(task))
        self.tasks[task['id']] = job
        job.add_done_callback(lambda _: self.tasks.pop(task['id'], None))
        audit.record_bg(task['payload']['created_by'], 'agent.install.start', env=task['env'], target=task['id'])
        return task

    async def reverify(self, task):
        options = {'prom_k8s_tag_key': general_settings.value('prom_k8s_tag_key'), 'env': task['env']}
        try:
            async with self.slots:
                await self.step(task, METRICS_STEP, 'running')
                try:
                    await self.wait_for(lambda: self.metrics_received(task, options), self.metrics_timeout, '')
                except InstallError:
                    raise InstallError(await self.metrics_diagnosis(task, options)) from None
                await self.step(task, METRICS_STEP, 'success')
                await self.finish_success(task)
        except asyncio.CancelledError:
            task['status'] = 'partial'
            task['payload']['error'] = '控制端退出，可以重新验证指标采集'
            try:
                await self.step(task, METRICS_STEP, 'error', task['payload']['error'])
            except Exception:
                pass
            raise
        except Exception as exc:
            task['status'] = 'partial'
            task['payload']['error'] = error_message(exc)
            try:
                await self.step(task, METRICS_STEP, 'error', task['payload']['error'])
            except Exception as save_exc:
                logger.error(f'保存指标验证结果异常：{type(save_exc).__name__}')
        finally:
            audit.record_bg(task['payload']['created_by'], 'agent.install.finish', env=task['env'],
                            target=task['id'], success=task['status'] == 'succeeded', detail={'status': task['status']})

    async def metrics_fresh(self, task, options):
        """Agent 上线后已有成功样本的抓取任务集合；查询不了时返回 (None, 原因)。

        带 nocache=1：VictoriaMetrics 默认隐藏最近 30 秒的数据（-search.latencyOffset），也不读结果缓存；
        Prometheus 会忽略这个参数。
        """
        base = general_settings.value('prom_url')
        if not base:
            return None, '通用配置里还没有时序库查询地址'
        url = address_without_auth(base) + '/api/v1/query'
        query = metrics_query(options['prom_k8s_tag_key'], options['env'], task['id'])
        since = task['payload'].get('metrics_started_at', task['payload'].get('started_at', 0))
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.get(url, headers=metrics_auth(base), params={'query': query, 'nocache': '1'},
                                       allow_redirects=False) as response:
                    if response.status != 200:
                        return None, f'查询时序库返回 HTTP {response.status}'
                    body = await response.json()
            rows = body.get('data', {}).get('result', [])
            return {row.get('metric', {}).get('job') for row in rows if float(row['value'][1]) >= since}, ''
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None, '连不上时序库查询地址'
        except (ValueError, KeyError, TypeError, IndexError):
            return None, '时序库返回的查询结果格式不对'

    async def metrics_received(self, task, options):
        fresh, error = await self.metrics_fresh(task, options)
        if fresh is None:
            self.metrics_errors[task['id']] = error
            return False
        self.metrics_errors.pop(task['id'], None)
        self.metrics_seen[task['id']] = fresh
        return set(METRICS_JOBS) <= fresh

    async def metrics_diagnosis(self, task, options, kube=None):
        """指标验证超时：说明哪些抓取任务没采到新指标；还能连接目标集群时，带上 vmagent 抓取目标的报错。
        时序库服务器的时间和控制端差得多时，先说时间没同步（这时抓取、写入都正常，只是按时序库的现在查不到）。"""
        fresh = self.metrics_seen.pop(task['id'], None)
        error = self.metrics_errors.pop(task['id'], '')
        if fresh is None:
            return f'Agent 已上线，但没能验证指标采集：{error or "查询时序库失败"}。可登录后在控制台查看监控，或稍后点「重新验证指标采集」'
        skew = await self.clock_skew()
        if skew is not None and abs(skew) > CLOCK_SKEW_LIMIT:
            return (f'Agent 已上线，但时序库服务器的时间比控制端{"快" if skew > 0 else "慢"}约 {abs(skew):.0f} 秒，'
                    '刚采到的指标按时序库的当前时间查不到。请先同步时序库服务器和各 K8S 节点的时间（NTP），'
                    '再点「重新验证指标采集」')
        missing = [job for job in METRICS_JOBS if job not in fresh]
        reasons = await self.target_errors(kube, options.get('namespace') or 'kubedoor', missing) if kube else {}
        items = '、'.join(f'{job}（{reasons[job]}）' if reasons.get(job) else job for job in missing)
        message = f'Agent 已上线，但这些抓取任务在验证时间内没有采到新指标：{items}'
        normal = [job for job in METRICS_JOBS if job in fresh]
        if normal:
            message += '；已正常：' + '、'.join(normal)
        return message + '。可登录后在控制台查看监控，或稍后点「重新验证指标采集」'

    async def clock_skew(self):
        """时序库服务器的时间比控制端快多少秒（vector(time())，带 nocache=1 不让 VictoriaMetrics 往前挪 30 秒）；查不了返回 None"""
        base = general_settings.value('prom_url')
        if not base:
            return None
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.get(address_without_auth(base) + '/api/v1/query', headers=metrics_auth(base),
                                       params={'query': 'vector(time())', 'nocache': '1'}, allow_redirects=False) as response:
                    if response.status != 200:
                        return None
                    body = await response.json()
            return float(body['data']['result'][0]['value'][1]) - time.time()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, IndexError):
            return None

    async def target_errors(self, kube, namespace, jobs):
        """经 apiserver 读 vmagent 的 /api/v1/targets，给没采到的抓取任务带上原因；读不到就不带。"""
        if not jobs:
            return {}
        ns = quote(namespace, safe='')
        try:
            pods = await kube.list(f'/api/v1/namespaces/{ns}/pods', {'labelSelector': 'app=vmagent'})
            pod = next((p for p in pods if p.get('status', {}).get('phase') == 'Running'), None)
            if pod is None:
                return {job: 'vmagent 没有运行中的 Pod' for job in jobs}
            name = quote(pod['metadata']['name'], safe='')
            data = await kube.request('GET', f'/api/v1/namespaces/{ns}/pods/{name}:8429/proxy/api/v1/targets')
            targets = data['data']['activeTargets']
        except Exception:
            return {}
        reasons = {}
        for job in jobs:
            mine = [t for t in targets if (t.get('labels') or {}).get('job') == job]
            healthy = sum(1 for t in mine if t.get('health') == 'up')
            if not mine:
                reasons[job] = '没有发现抓取目标'
            elif healthy:
                reasons[job] = f'{healthy}/{len(mine)} 个目标抓取正常，数据可能还没写进时序库，请检查远程写地址'
            else:
                last = next((str(t['lastError']) for t in mine if t.get('lastError')), '')
                reasons[job] = f'{len(mine)} 个目标都抓取失败' + (f'：{" ".join(last.split())[:200]}' if last else '')
        return reasons
