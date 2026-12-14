"""vmagent 额外抓取任务的配置：校验、规范化、渲染 ConfigMap、下发状态。

只管理 scrape_configs（抓取任务），不管 global、remote_write 等其它 vmagent 配置。
公共任务（common）对所有集群一样；独立任务（clusters[env]）只对那个集群生效。
两个文件都由 vmagent 的 scrape_config_files 加载，所以同一个集群里公共任务和独立任务的 job_name
不能重复，也不能和安装清单里的内置任务重名（vmagent 会因为重名加载失败）。
"""

from __future__ import annotations

import hashlib

import yaml

from agent_install import bundle

NAMESPACE = 'kubedoor'
CONFIGMAP = 'vmagent-jobs'
COMMON_KEY = 'common.yml'
CLUSTER_KEY = 'cluster.yml'
# 安装清单 20-vmagent.yaml 里自带的抓取任务：这些仍由安装 / 修复维护，不能在这里覆盖。
# 从模板里取，模板以后加 / 改内置任务时这里自动跟着变。
RESERVED_JOBS = frozenset(job['job_name'] for job in bundle.builtin_scrape_configs())
MAX_JOBS_BYTES = 256 * 1024  # 单个文件 256 KiB，两个文件加起来不超过 ConfigMap 的 1 MiB 上限
MAX_JOBS = 200
EMPTY = '[]\n'


def _load(text, label):
    if not isinstance(text, str):
        raise ValueError(f'{label}必须是字符串')
    if len(text.encode()) > MAX_JOBS_BYTES:
        raise ValueError(f'{label}不能超过 {MAX_JOBS_BYTES // 1024} KB')
    if not text.strip():
        return None, []
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f'{label}不是合法的 YAML：{exc}') from None
    if data is None:
        return data, []
    if isinstance(data, dict):
        extra = sorted(set(data) - {'scrape_configs'})
        if extra:
            raise ValueError(f'{label}只能填 scrape_configs（抓取任务），不能包含 {", ".join(extra)}')
        data = data.get('scrape_configs')
    if data is None:
        return None, []
    if not isinstance(data, list):
        raise ValueError(f'{label}必须是抓取任务列表（YAML 数组），或带 scrape_configs 的对象')
    return data, _validate(data, label)


def _validate(data, label):
    jobs, names = [], set()
    for index, item in enumerate(data, 1):
        if not isinstance(item, dict):
            raise ValueError(f'{label}第 {index} 项必须是对象')
        name = item.get('job_name')
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f'{label}第 {index} 项缺少 job_name')
        if name != name.strip():
            raise ValueError(f'{label}第 {index} 项的 job_name 首尾不能有空格')
        if len(name) > 200 or any(ord(char) < 32 or char.isspace() for char in name):
            raise ValueError(f'{label}第 {index} 项的 job_name 无效')
        if name in RESERVED_JOBS:
            raise ValueError(f'job_name={name} 是安装清单里的内置任务，不能在这里配置')
        if name in names:
            raise ValueError(f'{label}里有重复的 job_name={name}')
        names.add(name)
        jobs.append(item)
    if len(jobs) > MAX_JOBS:
        raise ValueError(f'{label}不能超过 {MAX_JOBS} 个任务')
    return jobs


def parse_jobs(text, label='抓取任务'):
    """YAML 文本 → 抓取任务列表；空文本返回 []。不合法抛 ValueError。"""
    return _load(text, label)[1]


def _dedent(text):
    """去掉整份 YAML 统一多出来的缩进，保留注释、文档标记和相对缩进。

    例如从别处复制来的任务每行前面都多两个空格：根节点整体缩进在 YAML 里通常仍然合法，
    但写进 vmagent 的 job 文件时看起来和内置任务不一致。这里按非空、非注释、非 ---/... 的行
    计算最小公共缩进，整份左移；行内相对缩进不变。
    """
    if not isinstance(text, str) or not text.strip():
        return text
    lines = text.splitlines()
    candidates = [line for line in lines
                  if line.strip() and line.strip() not in ('---', '...')
                  and not line.lstrip().startswith('#')]
    if not candidates:
        return text
    common = min(len(line) - len(line.lstrip(' ')) for line in candidates)
    if common <= 0:
        return text
    dedented = [line[common:] if line.startswith(' ' * common) else line for line in lines]
    result = '\n'.join(dedented)
    return result + ('\n' if text.endswith('\n') else '')


def normalize(text, label='抓取任务'):
    """YAML 文本 → 存库文本：空返回 ''；去掉整段统一多出来的缩进（保留注释），带 scrape_configs 的对象转成数组。"""
    text = _dedent(text)
    jobs = parse_jobs(text, label)
    if not jobs:
        return ''
    data = yaml.safe_load(text)
    if isinstance(data, dict):
        return yaml.safe_dump(jobs, allow_unicode=True, sort_keys=False, default_flow_style=False)
    return text if text.endswith('\n') else text + '\n'


def canonical(text):
    """存库文本 → 写进 ConfigMap 的文本；去掉整段统一多出来的缩进，空任务是 []。也是计算下发摘要的依据。"""
    if not isinstance(text, str) or not text.strip():
        return EMPTY
    text = _dedent(text)
    return text if text.endswith('\n') else text + '\n'


def validate_combined(common, cluster, label='这个集群'):
    """同一个集群的公共任务 + 独立任务不能有重名（两个文件由 vmagent 一起加载）。"""
    common_names = {job['job_name'] for job in parse_jobs(common, '公共任务')}
    for job in parse_jobs(cluster, f'{label} 的独立任务'):
        if job['job_name'] in common_names:
            raise ValueError(f'job_name={job["job_name"]} 同时出现在公共任务和{label} 的独立任务里，'
                             f'vmagent 会加载失败')


def digest(text):
    return hashlib.sha256(canonical(text).encode('utf-8')).hexdigest()[:16]


def digest_text(text):
    """任意文本（例如完整的 scrape.yml）的摘要，用于判断内置任务是否和最近一次下发一致。"""
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]


def render_configmap(common, cluster, namespace=NAMESPACE):
    """master 下发给 Agent 的 ConfigMap；Agent 只负责写进集群和确保 vmagent 能加载。"""
    return {
        'apiVersion': 'v1',
        'kind': 'ConfigMap',
        'metadata': {
            'name': CONFIGMAP,
            'namespace': namespace,
            'labels': {
                'app': 'vmagent',
                'app.kubernetes.io/managed-by': 'kubedoor-installer',
                # 和安装器创建的资源同一个归属标记：修复 Agent 时预检不会把它当成别人的资源
                'kubedoor.io/managed-by': 'web-installer',
            },
        },
        'data': {COMMON_KEY: canonical(common), CLUSTER_KEY: canonical(cluster)},
    }


def builtin_yaml():
    """安装模板里的内置任务，给页面只读展示。"""
    return yaml.safe_dump(bundle.builtin_scrape_configs(), allow_unicode=True, sort_keys=False)


def state(row):
    """库里的行（或 None）→ {'common', 'clusters', 'pushed'}；忽略格式不对的旧值。"""
    raw = row.get('value') if isinstance(row, dict) and isinstance(row.get('value'), dict) else {}
    common = raw.get('common')
    clusters = raw.get('clusters') if isinstance(raw.get('clusters'), dict) else {}
    pushed = raw.get('pushed') if isinstance(raw.get('pushed'), dict) else {}
    return {
        'common': common if isinstance(common, str) else '',
        'clusters': {str(env): text for env, text in clusters.items()
                     if isinstance(env, str) and env and isinstance(text, str)},
        'pushed': {str(env): entry for env, entry in pushed.items()
                   if isinstance(env, str) and env and isinstance(entry, dict)
                   and isinstance(entry.get('common'), str) and isinstance(entry.get('cluster'), str)},
    }


def cluster_status(current, env, builtin_digest=None):
    """某个集群最近一次下发的内容和当前配置是否一致。

    builtin_digest 是当前 master 按这个集群的安装参数渲染出的内置 scrape.yml 摘要；没有传（或这个集群
    从来没下发过内置任务）时 builtin_synced 为 False。
    """
    entry = current['pushed'].get(env)
    return {
        'common_synced': bool(entry and entry.get('common') == digest(current['common'])),
        'cluster_synced': bool(entry and entry.get('cluster') == digest(current['clusters'].get(env, ''))),
        'builtin_synced': bool(entry and builtin_digest and entry.get('builtin') == builtin_digest),
        'pushed_at': entry.get('at') if entry else None,
        'pushed_by': entry.get('by') if entry else None,
        'builtin_pushed_at': entry.get('builtin_at') if entry else None,
        'builtin_pushed_by': entry.get('builtin_by') if entry else None,
    }
