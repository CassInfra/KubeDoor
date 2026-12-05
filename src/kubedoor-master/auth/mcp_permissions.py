"""MCP 权限与审批(Web「MCP权限与审批」页)。

  - 行 = MCP 工具类别(查询 / 变更 / 通用 / 定时 下的小类),列 = 集群有效权限 只读 / 读写 / 管理员,外加「审批」列
    (MCP 调用这类工具前要不要在浏览器里批准)。配置和具体集群无关。
  - 判定:账号在该集群的有效权限那一列是否勾选。没有集群权限的账号,MCP 连集群都看不到,更不能调用工具。
  - 技能(skills)单独一张表,按账号的全局角色查表(技能不绑定集群)。
  - 与「人员和AI权限与审批」相互独立:网页 AI / 企微 AI 用那张表,MCP 只用这张表。

存储在 auth_settings(key = mcp_permission_policy),value 格式:
  {"tools": {key: {"read": bool, "rw": bool, "admin": bool, "approval": bool}},
   "skills": {key: {"read": bool, "rw": bool, "admin": bool}}}
读取时和代码里的默认值合并:新增的行用默认值,已删除的 key 忽略。
"""

import copy
import json
import time

from loguru import logger

SETTING_KEY = 'mcp_permission_policy'
CACHE_TTL = 10  # 秒
RETRY_SECONDS = 2
LEVELS = ('read', 'rw', 'admin')
LEVEL_LABELS = {'read': '只读', 'rw': '读写', 'admin': '管理员'}


class PolicyError(ValueError):
    """保存的配置不合法(返回给前端的提示)。"""


# ---------------------------------------------------------------------------
# 行定义:大类 → 小类
# ---------------------------------------------------------------------------
CATEGORIES = (
    {'key': 'query', 'name': '查询',
     'desc': '只读查询:资源、日志、事件、指标、源码、链路、历史日志。'},
    {'key': 'change', 'name': '变更',
     'desc': '会改变集群状态的操作:重启、扩缩容、镜像、Pod、JVM、资源 YAML、节点。'},
    {'key': 'generic', 'name': '通用',
     'desc': '通用 K8S API / kubectl / istioctl / 诊断 / 脚本 / 数据查询。'},
    {'key': 'schedule', 'name': '定时',
     'desc': '指定时间或按 Cron 周期执行的 Deployment 重启、扩缩容。'},
)


def _tool(key, category, name, desc, read=False, approval=True):
    """查询类默认只读及以上都能用、不审批;变更/通用/定时默认读写及以上、要审批。"""
    return {
        'key': key, 'category': category, 'name': name, 'desc': desc,
        'defaults': {'read': read, 'rw': True, 'admin': True},
        'approval': approval,
    }


TOOLS = (
    # ---- 查询 ----
    _tool('resources', 'query', '资源与工作负载',
          '命名空间、Deployment / StatefulSet / DaemonSet、Pod、节点、Service、ConfigMap、Ingress、资源指标。',
          read=True, approval=False),
    _tool('logs_events', 'query', '日志与事件',
          'Pod 日志(含上一次)、K8S 事件、历史事件。', read=True, approval=False),
    _tool('metrics_alerts', 'query', '指标与告警',
          'Prometheus / VictoriaMetrics 指标、告警统计与明细。', read=True, approval=False),
    _tool('code_config', 'query', '源码与运行配置',
          '代码信息、源码下载/搜索/阅读、服务实际运行的配置(密码是占位符)。', read=True, approval=False),
    _tool('trace_logs', 'query', '链路追踪与历史日志',
          'Jaeger 链路、ClickHouse / Elasticsearch 历史日志。', read=True, approval=False),
    _tool('cluster', 'query', '集群架构与网络',
          '集群架构说明、Service 端点、DNS / 端口测试、Ingress / Istio 路由、负载均衡查询。',
          read=True, approval=False),
    # ---- 变更 ----
    _tool('workload', 'change', '工作负载',
          '重启、扩缩容、更新镜像,以及 StatefulSet / DaemonSet 的重启和扩缩容。'),
    _tool('pod', 'change', 'Pod',
          '删除单个 / 批量 Pod、隔离 Pod(改标签脱离 Service)。'),
    _tool('jvm', 'change', 'JVM 诊断',
          'JVM 内存、heap dump、jstack、JFR。'),
    _tool('resource', 'change', '资源 YAML 与管控',
          '应用 / 删除资源 YAML、资源管控、副本数、requests/limits、JVM 参数。'),
    _tool('node', 'change', '节点与均衡',
          'cordon / uncordon、节点均衡的分析 / 执行 / 清理。'),
    # ---- 通用 ----
    _tool('k8s_api', 'generic', 'K8S API / kubectl / istioctl',
          '通用 K8S API、kubectl、istioctl;能执行修改,按这一行的权限和审批判定。'),
    _tool('diagnostic', 'generic', '诊断与 Pod 内命令',
          'diagnostic 诊断工具、pod_exec 在 Pod 内执行命令。'),
    _tool('script', 'generic', '脚本',
          '在 kubedoor-ai 容器里运行 Python / Bash 脚本。'),
    _tool('data', 'generic', '数据库 / Redis / ES',
          '只读查询 MySQL、Redis、Elasticsearch(密码由服务端填入)。'),
    # ---- 定时 ----
    _tool('schedule', 'schedule', '定时 / 周期任务',
          '指定时间或按 Cron 周期执行的 Deployment 重启、扩缩容。'),
)

SKILLS = (
    {'key': 'kubedoor-k8s', 'name': 'Kubernetes 运维', 'desc': '集群资源、Pod、日志、事件、指标、入口路由排障。'},
    {'key': 'kubedoor-code', 'name': '服务源码分析', 'desc': '查镜像对应的代码、下载源码、按异常搜索阅读。'},
    {'key': 'kubedoor-config', 'name': '运行配置与数据查询', 'desc': '服务实际运行配置,以及 MySQL / Redis / ES 只读查询。'},
    {'key': 'kubedoor-trace', 'name': '链路追踪排查', 'desc': 'Jaeger 链路查询、分析。'},
    {'key': 'kubedoor-logs', 'name': '历史日志查询', 'desc': 'ClickHouse / Elasticsearch 历史日志。'},
    {'key': 'tencentcloud-database', 'name': '腾讯云数据库排障', 'desc': '用 tccli 排查腾讯云数据库(需要管理员配置凭证)。'},
)

TOOLS_BY_KEY = {item['key']: item for item in TOOLS}
SKILLS_BY_KEY = {item['key']: item for item in SKILLS}
CATEGORY_BY_KEY = {item['key']: item for item in CATEGORIES}


def definitions():
    """给「MCP权限与审批」页的行定义(有序):大类、小类、技能。"""
    return {
        'categories': [copy.deepcopy(item) for item in CATEGORIES],
        'tools': [copy.deepcopy(item) for item in TOOLS],
        'skills': [copy.deepcopy(item) for item in SKILLS],
    }


def tool_name(key):
    return TOOLS_BY_KEY.get(key, {}).get('name', key)


# ---------------------------------------------------------------------------
# 默认值
# ---------------------------------------------------------------------------
def default_policy():
    return {
        'tools': {item['key']: {**item['defaults'], 'approval': item['approval']} for item in TOOLS},
        'skills': {item['key']: {'read': True, 'rw': True, 'admin': True} for item in SKILLS},
    }


# ---------------------------------------------------------------------------
# 校验(保存时,严格)
# ---------------------------------------------------------------------------
def _check_levels(name, given, defaults):
    values = {}
    for field, default in defaults.items():
        value = given.get(field, default)
        if not isinstance(value, bool):
            raise PolicyError(f'「{name}」的 {field} 必须是 true 或 false')
        values[field] = value
    if values['read'] and not values['rw']:
        raise PolicyError(f'「{name}」:勾选了只读就必须勾选读写(只读 ⊆ 读写 ⊆ 管理员)')
    if values['rw'] and not values['admin']:
        raise PolicyError(f'「{name}」:勾选了读写就必须勾选管理员(只读 ⊆ 读写 ⊆ 管理员)')
    return values


def _check_tools(tools):
    if not isinstance(tools, dict):
        raise PolicyError('tools 必须是对象')
    unknown = sorted(key for key in tools if key not in TOOLS_BY_KEY)
    if unknown:
        raise PolicyError(f"未知的工具类别:{', '.join(unknown[:5])}")
    result = {}
    for item in TOOLS:
        key, name = item['key'], item['name']
        given = tools.get(key)
        if given is None:
            given = {}
        elif not isinstance(given, dict):
            raise PolicyError(f'「{name}」的取值必须是对象')
        values = _check_levels(name, given, item['defaults'])
        approval = given.get('approval', item['approval'])
        if not isinstance(approval, bool):
            raise PolicyError(f'「{name}」的 approval 必须是 true 或 false')
        values['approval'] = approval
        result[key] = values
    return result


def _check_skills(skills):
    if not isinstance(skills, dict):
        raise PolicyError('skills 必须是对象')
    unknown = sorted(key for key in skills if key not in SKILLS_BY_KEY)
    if unknown:
        raise PolicyError(f"未知的技能:{', '.join(unknown[:5])}")
    result = {}
    for item in SKILLS:
        key, name = item['key'], item['name']
        given = skills.get(key)
        if given is None:
            given = {}
        elif not isinstance(given, dict):
            raise PolicyError(f'「{name}」的取值必须是对象')
        result[key] = _check_levels(name, given, {'read': True, 'rw': True, 'admin': True})
    return result


def validate_policy(tools, skills):
    """校验并规整页面提交的配置,返回 {'tools', 'skills'};不合法抛 PolicyError。"""
    return {'tools': _check_tools(tools), 'skills': _check_skills(skills)}


# ---------------------------------------------------------------------------
# 读取(合并默认值,宽松)
# ---------------------------------------------------------------------------
def _merge_tools(stored):
    stored = stored if isinstance(stored, dict) else {}
    result = {}
    for item in TOOLS:
        given = stored.get(item['key'])
        given = given if isinstance(given, dict) else {}
        values = {}
        for field, default in item['defaults'].items():
            value = given.get(field, default)
            values[field] = value if isinstance(value, bool) else default
        values['approval'] = given.get('approval', item['approval'])
        if not isinstance(values['approval'], bool):
            values['approval'] = item['approval']
        values['rw'] = values['rw'] and values['admin']
        values['read'] = values['read'] and values['rw']
        result[item['key']] = values
    return result


def _merge_skills(stored):
    stored = stored if isinstance(stored, dict) else {}
    result = {}
    for item in SKILLS:
        given = stored.get(item['key'])
        given = given if isinstance(given, dict) else {}
        values = {}
        for field in ('read', 'rw', 'admin'):
            value = given.get(field, True)
            values[field] = value if isinstance(value, bool) else True
        values['rw'] = values['rw'] and values['admin']
        values['read'] = values['read'] and values['rw']
        result[item['key']] = values
    return result


def merge_stored(value):
    """库里的 value(可能是旧版本保存的 JSON 字符串)→ 完整的 {'tools', 'skills'}。"""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    value = value if isinstance(value, dict) else {}
    return {'tools': _merge_tools(value.get('tools')), 'skills': _merge_skills(value.get('skills'))}


def _from_row(row):
    if row is None:
        return {**default_policy(), 'updated_by': '', 'updated_at': None}
    return {**merge_stored(row.get('value')), 'updated_by': row.get('updated_by') or '',
            'updated_at': row.get('updated_at')}


# ---------------------------------------------------------------------------
# 缓存与读写
# ---------------------------------------------------------------------------
_cache = {'policy': None, 'expires': 0.0}


def invalidate_cache():
    _cache.update(policy=None, expires=0.0)


def current_policy():
    return _cache['policy'] or _from_row(None)


async def load_policy(force=False):
    """读取配置(合并默认值),缓存 CACHE_TTL 秒;读库失败时有旧缓存就沿用。"""
    now = time.monotonic()
    cached = _cache['policy']
    if cached is not None and not force and now < _cache['expires']:
        return cached
    from .store import store

    try:
        row = await store.get_setting_row(SETTING_KEY)
    except Exception as exc:
        if cached is None:
            raise
        logger.warning(f'读取 MCP 权限与审批配置失败,继续使用缓存: {exc}')
        _cache['expires'] = now + RETRY_SECONDS
        return cached
    policy = _from_row(row)
    _cache.update(policy=policy, expires=now + CACHE_TTL)
    return policy


async def save_policy(tools, skills, username):
    """校验后保存,立即更新缓存;返回保存后的配置。不合法抛 PolicyError。"""
    normalized = validate_policy(tools, skills)
    from .store import store

    row = await store.put_setting_row(SETTING_KEY, normalized, username)
    policy = {**normalized, 'updated_by': row.get('updated_by') or username, 'updated_at': row.get('updated_at')}
    _cache.update(policy=policy, expires=time.monotonic() + CACHE_TTL)
    return policy


def version_of(policy):
    updated_at = policy.get('updated_at')
    return int(updated_at.timestamp() * 1000) if updated_at else 0


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------
def allowed(tool, level, policy=None):
    """权限表里 tool 这一行、level(read / rw / admin)这一列是否勾选。未知类别、none 一律 False。"""
    if level not in LEVELS:
        return False
    row = (policy or current_policy())['tools'].get(tool)
    return bool(row and row.get(level))


def needs_approval(tool, policy=None):
    row = (policy or current_policy())['tools'].get(tool)
    return bool(row and row.get('approval'))


def skill_allowed(skill, level, policy=None):
    if level not in LEVELS:
        return False
    row = (policy or current_policy())['skills'].get(skill)
    return bool(row and row.get(level))


# ---------------------------------------------------------------------------
# 页面 / 审计用
# ---------------------------------------------------------------------------
def admin_payload(policy):
    updated_at = policy.get('updated_at')
    return {
        'definitions': definitions(),
        'policy': {'tools': copy.deepcopy(policy['tools']), 'skills': copy.deepcopy(policy['skills'])},
        'defaults': default_policy(),
        'updated_by': policy.get('updated_by') or '',
        'updated_at': updated_at.isoformat() if updated_at else None,
        'version': version_of(policy),
    }


def policy_diff(before, after):
    """保存前后的差异(审计 permission.mcp_policy 的 detail)。"""
    changes = {}
    tools = {}
    for item in TOOLS:
        key, name = item['key'], item['name']
        old, new = before['tools'].get(key, {}), after['tools'].get(key, {})
        fields = {field: {'from': old.get(field), 'to': new.get(field)}
                  for field in (*LEVELS, 'approval') if old.get(field) != new.get(field)}
        if fields:
            tools[key] = {'name': name, **fields}
    if tools:
        changes['tools'] = tools
    skills = {}
    for item in SKILLS:
        key, name = item['key'], item['name']
        old, new = before['skills'].get(key, {}), after['skills'].get(key, {})
        fields = {field: {'from': old.get(field), 'to': new.get(field)}
                  for field in LEVELS if old.get(field) != new.get(field)}
        if fields:
            skills[key] = {'name': name, **fields}
    if skills:
        changes['skills'] = skills
    return changes