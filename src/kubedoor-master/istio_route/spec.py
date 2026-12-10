"""Istio VirtualService 规格的纯逻辑(不访问数据库、不依赖 aiohttp,便于单测)。

- parse_spec:集群里的 VS spec → 组标准各部分(gateways、http 规则、默认路由)+ hosts + 规则里的域名。
  没建模的字段原样放进 extra / df_extra / extra_spec,渲染时原样带回,采集 → 下发不丢配置。
- 域名条件(match 里的 authority / headers.host)和 hosts 一样按集群保存:组标准规则的 match 是模板,
  域名条件的位置标成 {"$domains": true},各集群在每个域名块里要匹配的域名单独存,下发时按该集群的域名展开。
- render_spec:组标准 + 某个集群的 hosts 和域名 → 下发到该集群的 spec。
- clean_headers / split_extra / merge_extra:规则的 headers(请求头 / 响应头的 set / add / remove)不单独建列,
  和其他未建模字段一起存在 extra 里;接口单独给出、规则弹框可以修改,渲染时随 extra 原样带上。
- 集群变量:Header 修改的值里写 ${名称},渲染到某个集群时代入该集群在组里设置的值(组标准还是一份,
  各集群不一样的值放在变量里);没设置的集群状态「缺少变量」。从集群现状同步到组标准时,值正好等于代入后的值的
  保留 ${名称}(keep_variables);算各集群的规则版本时,只是变量值不同的算同一个版本(templated_vars)。
- spec_hash / shared_hash / rule_digest:归一化后的哈希。spec_hash 判断「集群现状 = 组标准」;
  shared_hash 不含 hosts;rule_digest 再不算域名的值,判断各集群的规则是否一致(版本 A / B)。
- diff_specs:两份 spec 的结构化差异,http 规则按匹配条件对齐(名称跟着重写走,不是规则的标识),
  只是域名不同的规则单独标出。
- lint_http / lint_domains:规范检查 —— 用了重写就要有名称,没用重写就不要名称(名称用于访问日志展示);
  域名条件里的域名要在本集群的 hosts 里。
- hosts_index / domain_issues / apply_domain_issues:同一个集群里的域名不能冲突 —— 绑定同一个 gateway 的多个 VS
  的 hosts 不能重复;同一个 VS 里的规则不能被前面的规则挡住、对某个域名永远不会生效(shadowed_rules)。
- VSScope / find_conflicts:组的 VS 范围(包含 / 忽略规则 + 单个 VS 的手动忽略 / 单独纳入),
  以及同一个 VS 是否也在共用集群的其他组里(同一个 VS 只能属于一个组)。
- build_matrix:组矩阵,每行一个 VS,每列一个集群;search_lines 把规则内容展平成「字段路径: 值」供页面全文搜索。
"""

import copy
import difflib
import hashlib
import json
import re
from collections import Counter
from typing import Dict, Iterable, List, Optional, Tuple

API_VERSION = 'networking.istio.io/v1beta1'
ENV_TYPES = ('test', 'prod')
FORWARD_TYPES = ('route', 'delegate')

# VS 名称 / 命名空间:K8S 的 DNS-1123 规则(名称可以带点,如 b2c.courier-int)
NAME_RE = re.compile(r'^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$')
NAMESPACE_RE = re.compile(r'^[a-z0-9]([-a-z0-9]*[a-z0-9])?$')
# 超时是 Go duration,必须带单位(10s、1m、500ms、1.5s),纯数字会被 Istio 拒绝
DURATION_RE = re.compile(r'^\d+(\.\d+)?(ns|us|µs|ms|s|m|h)$')

# 组标准规则 match 模板里的标记:这个条目的域名条件按集群设置
DOMAIN_KEY = '$domains'
# 域名条件的两种写法:authority,或 headers.host(记作 host);都按域名条件处理,原样保留
DOMAIN_FIELDS = ('authority', 'host')
STRING_OPS = ('exact', 'prefix', 'regex')
# 不按某个集群展开时(组标准本身、该集群还没设置)域名条件显示成这个值
DOMAIN_PLACEHOLDER = '<按集群>'

# 组的 VS 范围:包含 / 忽略规则的写法,单个 VS 的手动决定,以及判断结果的原因
PATTERN_TYPES = ('glob', 'regex')        # 通配符(* 任意多个字符,? 一个字符)/ 正则(全匹配)
OVERRIDE_IGNORE = 'ignore'               # 手动忽略
OVERRIDE_INCLUDE = 'include'             # 单独纳入:组规则排除的,在「查看忽略」里取消忽略
OVERRIDE_ACTIONS = (OVERRIDE_IGNORE, OVERRIDE_INCLUDE)
SCOPE_RULE = 'rule'                      # 组规则纳入
SCOPE_INCLUDED = 'include'               # 单独纳入
SCOPE_MANUAL = 'manual'                  # 手动忽略
SCOPE_IGNORE_RULE = 'ignore_rule'        # 匹配了忽略规则
SCOPE_NOT_INCLUDED = 'not_included'      # 一条包含规则都没匹配上

# 集群格子的状态
SYNCED = 'synced'        # 集群现状 = 组标准 + 该集群 hosts
PENDING = 'pending'      # 不一致,但集群里仍是上次下发(或纳管时)的内容:花折这边改了还没下发
DIFF = 'diff'            # 集群里不是上次下发的内容:有人直接改过集群、回退过,或纳管后从未下发且不同
MISSING = 'missing'      # 纳入了该集群,但集群里没有这个 VS
INCOMPLETE = 'incomplete'  # 有规则的域名条件还没设置该集群的域名,设置后才能下发
NOVARS = 'novars'        # Header 修改的值里用了该集群还没设置的变量,设置后才能下发
UNKNOWN = 'unknown'      # 该集群还没采集过现状
UNBOUND = 'unbound'      # 组标准没纳入该集群,但集群里有同名 VS
UNMANAGED = 'unmanaged'  # 还没有组标准(未纳管),集群里有
NONE = 'none'            # 都没有


# ---------------------------------------------------------------------------
# 归一化与哈希
# ---------------------------------------------------------------------------
def _clean(value):
    """去掉值为 None / 空列表 / 空字典的键(列表保持顺序),省略和空值视为相同。"""
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            item = _clean(item)
            if item is None or item == [] or item == {}:
                continue
            cleaned[key] = item
        return cleaned
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return value


def canonical(value) -> str:
    return json.dumps(_clean(value), ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def spec_hash(spec: Optional[dict]) -> str:
    return hashlib.sha256(canonical(spec or {}).encode('utf-8')).hexdigest()


def shared_part(spec: Optional[dict]) -> dict:
    """组内共用的部分:spec 去掉 hosts。"""
    return {key: value for key, value in (spec or {}).items() if key != 'hosts'}


def shared_hash(spec: Optional[dict]) -> str:
    return spec_hash(shared_part(spec))


def rule_digest(spec: Optional[dict]) -> str:
    """各集群的规则是否一致:不含 hosts,规则里域名条件的值也不算(和 hosts 一样按集群各自维护)。"""
    shared = shared_part(spec)
    if isinstance(shared.get('http'), list):
        shared['http'] = [templated(entry) for entry in shared['http']]
    return spec_hash(shared)


# ---------------------------------------------------------------------------
# 域名条件(按集群)
# ---------------------------------------------------------------------------
def domain_condition(entry) -> Optional[Tuple[dict, dict]]:
    """match 条目 → (域名条件 {field, op, value}, 其余条件)。

    没有域名条件、同时写了 authority 和 headers.host、或不是单个字符串匹配的,返回 None(整条当普通条件原样保留)。"""
    if not isinstance(entry, dict):
        return None
    rest = dict(entry)
    found = []
    if 'authority' in rest:
        found.append(('authority', rest.pop('authority')))
    headers = rest.get('headers')
    if isinstance(headers, dict) and 'host' in headers:
        headers = dict(headers)
        found.append(('host', headers.pop('host')))
        if headers:
            rest['headers'] = headers
        else:
            rest.pop('headers')
    if len(found) != 1:
        return None
    field, cond = found[0]
    if not isinstance(cond, dict) or len(cond) != 1:
        return None
    op, value = next(iter(cond.items()))
    if op not in STRING_OPS or not isinstance(value, str) or not value:
        return None
    return {'field': field, 'op': op, 'value': value}, copy.deepcopy(rest)


def is_domain_block(block) -> bool:
    return isinstance(block, dict) and bool(block.get(DOMAIN_KEY))


def _block_rest(block: dict) -> dict:
    return {key: value for key, value in block.items() if key != DOMAIN_KEY}


def domain_block_count(template) -> int:
    return sum(1 for block in template if is_domain_block(block)) if isinstance(template, list) else 0


def split_match(match) -> Tuple[object, List[List[dict]]]:
    """规则的 match → (模板, 各域名块的域名)。

    相邻、除域名外条件相同的条目合成一个域名块(模板里一项 {...其余条件, "$domains": true});
    没有域名条件的条目原样留在模板里。"""
    if not isinstance(match, list):
        return copy.deepcopy(match), []
    template, lists = [], []
    for entry in match:
        parsed = domain_condition(entry)
        if parsed is None:
            template.append(copy.deepcopy(entry))
            continue
        item, rest = parsed
        if template and is_domain_block(template[-1]) and canonical(_block_rest(template[-1])) == canonical(rest):
            lists[-1].append(item)
        else:
            template.append({**rest, DOMAIN_KEY: True})
            lists.append([item])
    return template, lists


def domain_entry(rest: dict, item: dict) -> dict:
    entry = copy.deepcopy(rest)
    cond = {item['op']: item['value']}
    if item['field'] == 'host':
        entry['headers'] = {**(entry.get('headers') or {}), 'host': cond}
    else:
        entry['authority'] = cond
    return entry


def render_match(template, lists: Optional[List[List[dict]]]):
    """模板 + 某个集群各域名块的域名 → match,每个域名展开成一个条目(多个条目之间是「或」)。

    lists 为 None(组标准本身,或该集群还没设置)时每个域名块显示一个占位条目。"""
    if not isinstance(template, list):
        return copy.deepcopy(template)
    result, index = [], 0
    for block in template:
        if not is_domain_block(block):
            result.append(copy.deepcopy(block))
            continue
        if lists is None:
            items = [{'field': 'authority', 'op': 'exact', 'value': DOMAIN_PLACEHOLDER}]
        else:
            items = lists[index] if index < len(lists) else []
        index += 1
        rest = _block_rest(block)
        result += [domain_entry(rest, item) for item in items]
    return result


def merge_domain_blocks(template, domains: Dict[str, List[List[dict]]]):
    """相邻、除域名外条件相同的域名块合成一块(和 split_match 拆出来的一致),各集群的域名跟着合并。"""
    if not isinstance(template, list):
        return template, domains
    merged, groups, index = [], [], 0
    for block in template:
        if not is_domain_block(block):
            merged.append(copy.deepcopy(block))
            continue
        previous = merged[-1] if merged else None
        if is_domain_block(previous) and canonical(_block_rest(previous)) == canonical(_block_rest(block)):
            groups[-1].append(index)
        else:
            merged.append(copy.deepcopy(block))
            groups.append([index])
        index += 1
    result = {}
    for k8s_name, lists in domains.items():
        result[k8s_name] = [[item for i in group for item in (lists[i] if i < len(lists) else [])]
                            for group in groups]
    return merged, result


def templated(entry):
    """规则去掉域名的值(match 换成模板),用来判断「只是域名不同」。"""
    if not isinstance(entry, dict) or not entry.get('match'):
        return entry
    return {**entry, 'match': split_match(entry['match'])[0]}


# ---------------------------------------------------------------------------
# 解析:集群 spec → 组标准各部分
# ---------------------------------------------------------------------------
def _pop_forward(entry: dict) -> Tuple[Optional[str], object]:
    for kind in FORWARD_TYPES:
        if kind in entry:
            return kind, entry.pop(kind)
    return None, None


# 规则里有自己字段的部分(其余放进 extra);没有 route / delegate 时可以用 extra 里的这些转发
ROUTE_KEYS = ('name', 'match', 'rewrite', *FORWARD_TYPES, 'timeout', 'headers')
OTHER_FORWARDS = ('redirect', 'directResponse')


def is_default_entry(entry) -> bool:
    """没有匹配条件的规则(match 省略或为空)匹配所有请求,放在最后就是默认路由。"""
    return isinstance(entry, dict) and not entry.get('match')


def split_http(http) -> Tuple[List[dict], Optional[dict]]:
    """http 列表 → (普通规则, 默认路由)。只有最后一条没有 match 的才算默认路由,中间的原样当普通规则。"""
    entries = [entry for entry in (http or []) if isinstance(entry, dict)]
    if entries and is_default_entry(entries[-1]):
        return entries[:-1], entries[-1]
    return entries, None


def parse_route(entry: dict, priority: int) -> dict:
    """规则 → 组标准的规则。match 存模板,这个集群在各域名块里的域名放在 domain_lists(组标准按集群保存)。"""
    entry = copy.deepcopy(entry)
    name = entry.pop('name', None)
    template, domain_lists = split_match(entry.pop('match', None))
    rewrite = entry.pop('rewrite', None)
    forward_type, forward_detail = _pop_forward(entry)
    timeout = entry.pop('timeout', None)
    return {
        'priority': priority,
        'name': name or None,
        'match_rules': template or None,
        'domain_lists': domain_lists,
        'rewrite_rules': rewrite or None,
        'forward_type': forward_type,
        'forward_detail': forward_detail,
        'timeout': timeout or None,
        'extra': entry or None,
    }


def parse_default(entry: Optional[dict]) -> dict:
    result = {'df_forward_type': None, 'df_forward_detail': None, 'df_forward_timeout': None, 'df_extra': None}
    if entry is None:
        return result
    entry = copy.deepcopy(entry)
    entry.pop('match', None)
    forward_type, forward_detail = _pop_forward(entry)
    timeout = entry.pop('timeout', None)
    result.update(
        df_forward_type=forward_type,
        df_forward_detail=forward_detail,
        df_forward_timeout=timeout or None,
        df_extra=entry or None,
    )
    return result


def parse_spec(spec: Optional[dict]) -> dict:
    """返回 {'hosts': [...], 'vs': {gateways, df_*, extra_spec}, 'routes': [...]};routes 带这个集群的 domain_lists。"""
    spec = copy.deepcopy(spec) if isinstance(spec, dict) else {}
    hosts = list(spec.pop('hosts', None) or [])
    gateways = list(spec.pop('gateways', None) or [])
    entries, default = split_http(spec.pop('http', None))
    vs = {'gateways': gateways, 'extra_spec': spec or None, **parse_default(default)}
    routes = [parse_route(entry, (index + 1) * 10) for index, entry in enumerate(entries)]
    return {'hosts': hosts, 'vs': vs, 'routes': routes}


# ---------------------------------------------------------------------------
# 渲染:组标准 + 集群 hosts → spec
# ---------------------------------------------------------------------------
def sort_routes(routes: Iterable[dict]) -> List[dict]:
    return sorted(routes, key=lambda route: (route.get('priority') or 0, route.get('id') or 0))


def route_domains(route: dict, k8s_name: Optional[str]) -> Optional[List[List[dict]]]:
    """规则在某个集群的域名;没指定集群或该集群还没设置时返回 None。"""
    if k8s_name is None:
        return None
    return (route.get('domains') or {}).get(k8s_name)


def render_route(route: dict, k8s_name: Optional[str] = None) -> dict:
    entry = {}
    if route.get('name'):
        entry['name'] = route['name']
    if route.get('match_rules'):
        entry['match'] = render_match(route['match_rules'], route_domains(route, k8s_name))
    if route.get('rewrite_rules'):
        entry['rewrite'] = copy.deepcopy(route['rewrite_rules'])
    if route.get('forward_type') in FORWARD_TYPES and route.get('forward_detail'):
        entry[route['forward_type']] = copy.deepcopy(route['forward_detail'])
    if route.get('timeout'):
        entry['timeout'] = route['timeout']
    for key, value in (route.get('extra') or {}).items():
        entry.setdefault(key, copy.deepcopy(value))
    return entry


def render_default(vs: dict) -> Optional[dict]:
    entry = {}
    if vs.get('df_forward_type') in FORWARD_TYPES and vs.get('df_forward_detail'):
        entry[vs['df_forward_type']] = copy.deepcopy(vs['df_forward_detail'])
    if not entry and not vs.get('df_extra'):
        return None
    if vs.get('df_forward_timeout'):
        entry['timeout'] = vs['df_forward_timeout']
    for key, value in (vs.get('df_extra') or {}).items():
        entry.setdefault(key, copy.deepcopy(value))
    return entry


def render_spec(vs: dict, routes: Iterable[dict], hosts: Optional[Iterable[str]],
                k8s_name: Optional[str] = None) -> dict:
    """组标准 + hosts → spec;给了集群时规则里的域名条件用该集群的域名、Header 修改的值代入该集群的变量
    (vs['variables'],组里各集群的变量),否则显示占位和 ${名称}。"""
    spec = {'hosts': list(hosts or [])}
    if vs.get('gateways'):
        spec['gateways'] = list(vs['gateways'])
    http = [render_route(route, k8s_name) for route in sort_routes(routes)]
    default = render_default(vs)
    if default:
        http.append(default)
    values = cluster_vars(vs, k8s_name)
    if values is not None:
        for entry in http:  # 上面渲染出来的都是新的对象,直接改
            _substitute_entry(entry, values)
    if http:
        spec['http'] = http
    for key, value in (vs.get('extra_spec') or {}).items():
        spec.setdefault(key, copy.deepcopy(value))
    return spec


def manifest(namespace: str, name: str, spec: dict) -> dict:
    return {
        'apiVersion': API_VERSION,
        'kind': 'VirtualService',
        'metadata': {'name': name, 'namespace': namespace},
        'spec': spec,
    }


# kubectl apply 记下的上次配置:整个对象的 JSON 串,很长,内容和 spec 重复
LAST_APPLIED_ANNOTATION = 'kubectl.kubernetes.io/last-applied-configuration'


def clean_live(obj: dict) -> dict:
    """查看集群现状用:原样保留,只去掉 metadata.managedFields 和 last-applied 注解(注解删空了就整个去掉)。"""
    obj = copy.deepcopy(obj)
    metadata = obj.get('metadata')
    if isinstance(metadata, dict):
        metadata.pop('managedFields', None)
        annotations = metadata.get('annotations')
        if isinstance(annotations, dict):
            annotations.pop(LAST_APPLIED_ANNOTATION, None)
            if not annotations:
                metadata.pop('annotations')
    return obj


# ---------------------------------------------------------------------------
# 规则的 headers:请求头 / 响应头的 set / add / remove(存在 extra 里)
# ---------------------------------------------------------------------------
HEADERS_KEY = 'headers'
HEADER_SIDES = {'request': '请求头', 'response': '响应头'}
# HTTP 头名的 token 字符(RFC 7230),和 Istio 校验头名用的一样
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
# 集群变量:名称只能用字母、数字、下划线,不能以数字开头;Header 修改的值里写 ${名称}
VAR_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
_VAR_REF_RE = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]{0,63})\}')


def header_name_issue(side: str, op: str, name: str) -> Optional[str]:
    """头名的问题,和 Istio 的校验一致:Host / :authority 只能在请求头的 set / add 里(改写域名),
    其他冒号开头的伪头部都不能改;其余只能用 token 字符。"""
    if name.lower() in ('host', ':authority'):
        return None if side == 'request' and op in ('set', 'add') else '只能在请求头的 set / add 里修改(改写域名)'
    if name.startswith(':'):
        return '是冒号开头的伪头部,不能修改'
    if not _HEADER_NAME_RE.match(name):
        return '只能用字母、数字和 - _ . 等符号,不能有空格'
    return None


def header_value_issue(value: str) -> Optional[str]:
    """头的值的问题,和 Istio 的校验一致:不能有换行等控制字符;Envoy 把 %XXX% 当变量,% 本身要写成 %%。
    另外 ${ 只能用来引用集群变量(${名称})。"""
    if any((ord(ch) < 32 and ch != '\t') or ord(ch) == 127 for ch in value):
        return '不能有换行等控制字符'
    if '${' in _VAR_REF_RE.sub('', value):
        return '里的变量要写成 ${名称},名称只能用字母、数字和下划线,不能以数字开头'
    index = 0
    while index < len(value):
        if value[index] != '%':
            index += 1
        elif value[index + 1:index + 2] == '%':
            index += 2
        else:
            end = value.find('%', index + 1)
            if end < 0:
                return '里有单独的 %:Envoy 把 %XXX% 当变量,% 本身要写成 %%'
            index = end + 1
    return None


def _clean_header_ops(side: str, ops: dict) -> dict:
    label = HEADER_SIDES[side]
    result = {}
    for op, spec in ops.items():
        if spec is None:
            continue
        if op not in ('set', 'add', 'remove'):
            result[op] = copy.deepcopy(spec)  # 表单不认识的字段原样保留
            continue
        if op == 'remove':
            if not isinstance(spec, list) or not all(isinstance(name, str) for name in spec):
                raise ValueError(f'{label} remove 必须是头名的列表')
            items = [(name.strip(), None) for name in spec]
        else:
            if not isinstance(spec, dict):
                raise ValueError(f'{label} {op} 必须是「头名: 值」')
            items = [(str(name).strip(), value) for name, value in spec.items()]
        seen, cleaned = set(), []
        for name, value in items:
            if not name:
                raise ValueError(f'{label} {op} 里有空的头名')
            issue = header_name_issue(side, op, name)
            if issue:
                raise ValueError(f'{label} {op} 的 {name} {issue}')
            if op != 'remove':
                if not isinstance(value, str):
                    raise ValueError(f'{label} {op} 的 {name} 的值必须是字符串')
                issue = header_value_issue(value)
                if issue:
                    raise ValueError(f'{label} {op} 的 {name} 的值{issue}')
            if name.lower() in seen:
                if op == 'remove':
                    continue  # 删两次和删一次一样
                raise ValueError(f'{label} {op} 里 {name} 重复了(头名不区分大小写)')
            seen.add(name.lower())
            cleaned.append((name, value))
        if cleaned:
            result[op] = [name for name, _ in cleaned] if op == 'remove' else dict(cleaned)
    return result


def clean_headers(value) -> Optional[dict]:
    """校验并整理规则的 headers(Istio 的 Headers:request / response 各有 set、add、remove),不合法抛 ValueError。
    去掉空的部分,全空返回 None;表单不认识的键(request / response 以外的、两侧 set / add / remove 以外的)原样保留。"""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError('headers 必须是对象:{request: {set, add, remove}, response: {...}}')
    result = {}
    for side, ops in value.items():
        if side not in HEADER_SIDES:
            if ops is not None:
                result[side] = copy.deepcopy(ops)
            continue
        if ops is None:
            continue
        if not isinstance(ops, dict):
            raise ValueError(f'{HEADER_SIDES[side]}必须是对象:{{set, add, remove}}')
        cleaned = _clean_header_ops(side, ops)
        if cleaned:
            result[side] = cleaned
    return result or None


def split_extra(extra) -> Tuple[Optional[dict], Optional[dict]]:
    """规则的 extra → (headers, 其余未建模字段);没有的为 None。"""
    if not isinstance(extra, dict):
        return None, None
    rest = {key: value for key, value in extra.items() if key != HEADERS_KEY}
    return extra.get(HEADERS_KEY) or None, rest or None


def merge_extra(extra, headers: Optional[dict]) -> Optional[dict]:
    """把规则的 headers 写回 extra(为空就去掉),其余未建模字段不变;什么都没有时为 None。"""
    _, rest = split_extra(extra)
    result = dict(rest or {})
    if headers:
        result[HEADERS_KEY] = copy.deepcopy(headers)
    return result or None


# ---------------------------------------------------------------------------
# 集群变量:Header 修改的值里写 ${名称},渲染到某个集群时代入该集群在组里设置的值。
# 组标准还是一份,各集群不一样的值(如 CSP 里允许嵌入的域名)放在变量里,和 hosts、域名一样按集群维护
# ---------------------------------------------------------------------------
VAR_COUNT_MAX = 100   # 每个集群最多几个变量
VAR_VALUE_MAX = 4000  # 一个值最多几个字符


def var_refs(text) -> List[str]:
    """值里引用的变量名(按出现顺序,去重)。"""
    return list(dict.fromkeys(_VAR_REF_RE.findall(text))) if isinstance(text, str) else []


def substitute(text: str, values: Dict[str, str]) -> str:
    """${名称} 换成该集群的值;没设置的原样留着(状态「缺少变量」,不能下发)。"""
    return _VAR_REF_RE.sub(lambda m: values.get(m.group(1), m.group(0)), text)


def cluster_vars(standard: dict, k8s_name: Optional[str]) -> Optional[Dict[str, str]]:
    """组标准所在的组里,某个集群的变量;没给集群时为 None(不代入,显示 ${名称})。"""
    if k8s_name is None:
        return None
    return dict((standard.get('variables') or {}).get(k8s_name) or {})


def clean_variables(value, k8s_name: str = '') -> Dict[str, str]:
    """一个集群的变量 {名称: 值}:名称只能用字母、数字、下划线(不能以数字开头);值去掉首尾空白,空的去掉(算没设置)。
    值会代入 Header,按 Header 值的规则检查,也不能再引用变量。不合法抛 ValueError。"""
    where = f'集群 {k8s_name} 的' if k8s_name else ''
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f'{where}变量必须是「名称: 值」')
    result = {}
    for name, text in value.items():
        name = str(name).strip()
        if not VAR_NAME_RE.match(name):
            raise ValueError(f'{where}变量名 {name or "(空)"} 只能用字母、数字和下划线,不能以数字开头,最多 64 个字符')
        if not isinstance(text, str):
            raise ValueError(f'{where}变量 {name} 的值必须是字符串')
        text = text.strip()
        if not text:
            continue
        if len(text) > VAR_VALUE_MAX:
            raise ValueError(f'{where}变量 {name} 的值太长,最多 {VAR_VALUE_MAX} 个字符')
        if '${' in text:
            raise ValueError(f'{where}变量 {name} 的值里不能再引用变量')
        issue = header_value_issue(text)
        if issue:
            raise ValueError(f'{where}变量 {name} 的值{issue}')
        result[name] = text
    if len(result) > VAR_COUNT_MAX:
        raise ValueError(f'{where}变量太多,最多 {VAR_COUNT_MAX} 个')
    return result


def _value_maps(headers) -> List[Tuple[str, str, dict]]:
    """Header 修改里放值的地方:[(side, op, {头名: 值})],request / response 的 set、add。"""
    result = []
    if isinstance(headers, dict):
        for side in HEADER_SIDES:
            ops = headers.get(side)
            if isinstance(ops, dict):
                result += [(side, op, ops[op]) for op in ('set', 'add') if isinstance(ops.get(op), dict)]
    return result


def _entry_headers(entry) -> List[dict]:
    """一条 http 规则里的 Header 修改:规则上的,以及各转发目标上的。"""
    if not isinstance(entry, dict):
        return []
    targets = entry.get('route') if isinstance(entry.get('route'), list) else []
    found = [entry.get('headers'), *(target.get('headers') for target in targets if isinstance(target, dict))]
    return [headers for headers in found if isinstance(headers, dict)]


def spec_var_refs(spec: Optional[dict]) -> List[str]:
    """spec 的 http 规则(含默认路由)里,Header 修改的值引用了哪些变量。"""
    names = []
    for entry in (spec or {}).get('http') or []:
        for headers in _entry_headers(entry):
            for _, _, items in _value_maps(headers):
                for value in items.values():
                    names += var_refs(value)
    return list(dict.fromkeys(names))


def _substitute_entry(entry: dict, values: Dict[str, str]) -> None:
    """一条 http 规则代入变量(原地修改,传进来的要是渲染出来的新对象)。"""
    for headers in _entry_headers(entry):
        for _, _, items in _value_maps(headers):
            for name, value in items.items():
                if isinstance(value, str):
                    items[name] = substitute(value, values)


def _restore_headers(headers, template, values: Dict[str, str]) -> None:
    wanted = {(side, op): items for side, op, items in _value_maps(template)}
    for side, op, items in _value_maps(headers):
        for name, value in items.items():
            template_value = (wanted.get((side, op)) or {}).get(name)
            if var_refs(template_value) and substitute(template_value, values) == value:
                items[name] = template_value


def _restore_entry(entry: dict, template: dict, values: Dict[str, str]) -> None:
    """规则(原地修改)里的值正好等于模板代入变量后的值的,换回模板;转发目标按位置对,目标不同的不换。"""
    _restore_headers(entry.get('headers'), template.get('headers'), values)
    targets, wanted = entry.get('route'), template.get('route')
    if isinstance(targets, list) and isinstance(wanted, list):
        for target, want in zip(targets, wanted):
            if (isinstance(target, dict) and isinstance(want, dict)
                    and canonical(target.get('destination')) == canonical(want.get('destination'))):
                _restore_headers(target.get('headers'), want.get('headers'), values)


def keep_variables(standard: dict, k8s_name: str, live: Optional[dict]) -> dict:
    """集群现状 → 更新组标准用的内容(以集群现状更新组标准、同步到组标准):和组标准对得上的规则(含默认路由)里,
    值正好等于组标准代入该集群变量后的值的,换回组标准里 ${名称} 的写法 —— 否则同步一次,其他集群下发的
    也都成了这个集群的值。返回新的 spec,不改传入的。"""
    live = copy.deepcopy(live) if isinstance(live, dict) else {}
    templates = [render_route(route, k8s_name) for route in sort_routes(standard.get('routes') or [])]
    template_default = render_default(standard)
    if not spec_var_refs({'http': [*templates, *([template_default] if template_default else [])]}):
        return live
    values = cluster_vars(standard, k8s_name) or {}
    entries, default = split_http(live.get('http'))  # 和 live['http'] 里是同一批对象
    for row in align_rules(templates, entries):
        if row['left_index'] is not None and row['right_index'] is not None:
            _restore_entry(entries[row['right_index']], templates[row['left_index']], values)
    if default is not None and template_default is not None:
        _restore_entry(default, template_default, values)
    return live


def var_templates(shared: dict, values: Dict[str, str]) -> Dict[tuple, str]:
    """组标准(共用部分)里带变量的值代入某个集群的变量后是什么:{(side, op, 头名小写, 代入后的值): 模板值}。"""
    found = {}
    for entry in shared.get('http') or []:
        for headers in _entry_headers(entry):
            for side, op, items in _value_maps(headers):
                for name, value in items.items():
                    if var_refs(value):
                        found.setdefault((side, op, str(name).lower(), substitute(value, values)), value)
    return found


def templated_vars(spec: Optional[dict], templates: Dict[tuple, str]) -> Optional[dict]:
    """集群现状里正好等于「模板代入该集群变量」的值换回模板。算各集群的规则版本时用:只是变量值不同的
    算同一个版本(和域名一样)。返回新的 spec。"""
    if not templates or not isinstance(spec, dict):
        return spec
    spec = copy.deepcopy(spec)
    for entry in spec.get('http') or []:
        for headers in _entry_headers(entry):
            for side, op, items in _value_maps(headers):
                for name, value in items.items():
                    template_value = templates.get((side, op, str(name).lower(), value)) if isinstance(value, str) else None
                    if template_value is not None:
                        items[name] = template_value
    return spec


# ---------------------------------------------------------------------------
# 规则描述、规范检查
# ---------------------------------------------------------------------------
def _conditions(field, spec):
    if not isinstance(spec, dict):
        return []
    return ['域名按集群' if value == DOMAIN_PLACEHOLDER else f'{field} {op} {value}' for op, value in spec.items()]


def describe_match(match) -> str:
    """规则的简短描述,如 `uri prefix /a/ & header x-env exact gray`。"""
    if not match:
        return '无匹配条件'
    parts = []
    for cond in match if isinstance(match, list) else [match]:
        if not isinstance(cond, dict):
            continue
        items = _conditions('uri', cond.get('uri')) + _conditions('authority', cond.get('authority'))
        for key, spec in (cond.get('headers') or {}).items():
            items += _conditions(f'header {key}', spec)
        if cond.get(DOMAIN_KEY):
            items.append('域名按集群')
        items += [key for key in cond if key not in ('uri', 'authority', 'headers', DOMAIN_KEY)]
        parts.append(' & '.join(items) or '空条件')
    return ' | '.join(parts)


def route_label(entry: dict) -> str:
    return entry.get('name') or describe_match(entry.get('match'))


def forward_label(entry: dict) -> str:
    """转发目标的简短描述:第一个目标的服务(去掉 .svc.cluster.local),委托写下级 VS。"""
    delegate = entry.get('delegate')
    if isinstance(delegate, dict):
        return f"委托 {delegate.get('namespace', '')}/{delegate.get('name', '')}"
    targets = entry.get('route')
    if isinstance(targets, list) and targets and isinstance(targets[0], dict):
        return str((targets[0].get('destination') or {}).get('host') or '').replace('.svc.cluster.local', '')
    return ''


def route_issue(name, rewrite) -> Optional[str]:
    """规则名称跟着重写走:用了重写就要有名称(访问日志里看原始前缀),没用重写就不要名称。"""
    if rewrite and not name:
        return '用了重写但没有名称'
    if name and not rewrite:
        return '没用重写却设置了名称'
    return None


def lint_http(http) -> List[str]:
    issues = []
    for index, entry in enumerate(entry for entry in (http or []) if isinstance(entry, dict)):
        issue = route_issue(entry.get('name'), entry.get('rewrite'))
        if issue:
            issues.append(f'第 {index + 1} 条规则({route_label(entry)}){issue}')
    return issues


def _host_covers(pattern: str, value: str) -> bool:
    value = re.sub(r':\d+$', '', value)
    if pattern in (value, '*'):
        return True
    return pattern.startswith('*.') and value.endswith(pattern[1:])


def lint_domains(spec: Optional[dict], where: str = '') -> List[str]:
    """域名条件里精确匹配的域名要在这个 VS 的 hosts 里,不在的话请求根本到不了这条规则。"""
    spec = spec or {}
    hosts = [h for h in spec.get('hosts') or [] if isinstance(h, str)]
    issues = []
    for index, entry in enumerate(entry for entry in (spec.get('http') or []) if isinstance(entry, dict)):
        match = entry.get('match')
        values = []
        for cond in match if isinstance(match, list) else []:
            parsed = domain_condition(cond)
            if parsed and parsed[0]['op'] == 'exact' and parsed[0]['value'] != DOMAIN_PLACEHOLDER:
                values.append(parsed[0]['value'])
        outside = [v for v in dict.fromkeys(values) if not any(_host_covers(h, v) for h in hosts)]
        if outside:
            issues.append(f"{where}第 {index + 1} 条规则({route_label(entry)})的域名 {'、'.join(outside)} "
                          '不在 hosts 里')
    return issues


# ---------------------------------------------------------------------------
# 域名冲突:同一个集群里,绑定同一个 gateway 的多个 VS 的 hosts 不能重复;
# 同一个 VS 里的规则不能被前面的规则挡住、对某个域名永远不会生效
# ---------------------------------------------------------------------------
# {集群: {host(小写): {(命名空间, 名称): 绑定的 gateway}}}
HostsIndex = Dict[str, Dict[str, Dict[Tuple[str, str], frozenset]]]
# match 条目里不是匹配条件的字段
_NOT_CONDITIONS = ('name', 'statPrefix')
# 按键匹配的条件:前面的条目要求的键,后面的条目也要求、而且一样,前面的才更宽
_MAP_CONDITIONS = ('headers', 'queryParams', 'withoutHeaders', 'sourceLabels')


def _gateway_set(gateways, namespace: str) -> frozenset:
    """VS 绑定的 gateway,补全命名空间;没写 gateways 的是网格内部(mesh)。"""
    values = [g for g in gateways or [] if isinstance(g, str) and g]
    return frozenset(g if g == 'mesh' or '/' in g else f'{namespace}/{g}' for g in values) or frozenset(['mesh'])


def planned_hosts(standards: Iterable[dict]) -> Dict[tuple, dict]:
    """组标准部署到各集群后的 hosts 和 gateways(下发后就是它):{(集群, 命名空间, 名称): {hosts, gateways}}"""
    return {(k8s_name, s['namespace'], s['name']): {'hosts': binding.get('hosts') or [],
                                                     'gateways': s.get('gateways') or []}
            for s in standards for k8s_name, binding in (s.get('bindings') or {}).items()}


def hosts_index(live: Dict[tuple, dict], planned: Optional[Dict[tuple, dict]] = None) -> HostsIndex:
    """各集群里每个 host 被哪些 VS 用。live 是集群现状,planned 是要下发的(只看 hosts 和 gateways),
    同一个 VS 以 planned 为准;键都是 (集群, 命名空间, 名称)。"""
    planned = planned or {}
    index: HostsIndex = {}
    for key, spec in [*((k, v) for k, v in live.items() if k not in planned), *planned.items()]:
        k8s_name, namespace, name = key
        gateways = _gateway_set((spec or {}).get('gateways'), namespace)
        for host in (spec or {}).get('hosts') or []:
            if isinstance(host, str) and host:
                index.setdefault(k8s_name, {}).setdefault(host.lower(), {})[(namespace, name)] = gateways
    return index


def duplicate_hosts(index: HostsIndex, k8s_name: str, key: Tuple[str, str], hosts) -> Dict[str, List[tuple]]:
    """这个 VS 的 hosts 里,同一个集群里绑定了同一个 gateway 的别的 VS 也有的:{host: [别的 VS]}。
    gateway 不同的不算:各走各的入口,互不影响。"""
    owners_by_host = index.get(k8s_name) or {}
    result = {}
    for host in dict.fromkeys(h.lower() for h in hosts or [] if isinstance(h, str) and h):
        owners = owners_by_host.get(host) or {}
        mine = owners.get(key, frozenset())
        others = sorted(other for other, gateways in owners.items() if other != key and gateways & mine)
        if others:
            result[host] = others
    return result


def _match_entries(entry: dict) -> List[Tuple[Optional[dict], dict]]:
    """一条规则的 match 条目:[(域名条件 {field, op, value}, 其余条件)]。域名条件为 None 是不按域名区分
    (对 hosts 里的域名都生效),没有 match 的规则算一个没有条件的条目;域名条件拿不准的
    (按集群的占位、同时写了 authority 和 headers.host 等)跳过。"""
    match = entry.get('match')
    if not match:
        return [(None, {})]
    result = []
    for cond in match if isinstance(match, list) else []:
        if not isinstance(cond, dict):
            continue
        parsed = domain_condition(cond)
        headers = cond.get('headers')
        if parsed:
            if parsed[0]['value'] != DOMAIN_PLACEHOLDER:
                result.append(parsed)
        elif 'authority' not in cond and not (isinstance(headers, dict) and 'host' in headers):
            result.append((None, cond))
    return result


def _domain_covers(a: Optional[dict], b: dict) -> bool:
    """域名条件 a 能不能接住 b 的全部请求(authority 和 headers.host 是同一个东西,a 为 None 是不按域名区分):
    一样,或者 a 是更短的前缀。"""
    if a is None:
        return True
    if a['op'] == 'prefix':
        return b['op'] in ('exact', 'prefix') and b['value'].startswith(a['value'])
    return a['op'] == b['op'] and a['value'] == b['value']


def _uri_covers(a, b, a_nocase: bool, b_nocase: bool) -> bool:
    """uri 条件 a 能不能接住 b:一样,或者 a 是更短的前缀;ignoreUriCase 只对 exact / prefix 有效。"""
    if not (isinstance(a, dict) and isinstance(b, dict) and len(a) == len(b) == 1):
        return False
    (op_a, value_a), (op_b, value_b) = next(iter(a.items())), next(iter(b.items()))
    if not (isinstance(value_a, str) and isinstance(value_b, str)):
        return False
    if 'regex' in (op_a, op_b):
        return op_a == op_b and value_a == value_b
    if op_a not in ('exact', 'prefix') or op_b not in ('exact', 'prefix') or (b_nocase and not a_nocase):
        return False
    if a_nocase:
        value_a, value_b = value_a.lower(), value_b.lower()
    return value_b.startswith(value_a) if op_a == 'prefix' else op_b == 'exact' and value_a == value_b


def _rest_covers(a: dict, b: dict) -> bool:
    """match 条目里域名以外的条件 a 能不能接住 b 的全部请求:a 要求的 b 也要求、而且一样(a 的条件更少、更宽),
    uri 可以是更短的前缀(前面 /api、后面 /api/v1)。拿不准的(正则、头部的前缀匹配等)一律算接不住,宁可漏报。"""
    def conditions(entry):
        return {k: v for k, v in entry.items() if k not in _NOT_CONDITIONS and v not in (None, [], {}, False)}

    a, b = conditions(a), conditions(b)
    for key, value in a.items():
        other = b.get(key)
        if key == 'ignoreUriCase':
            continue  # 只会让 a 更宽,在 uri 里一起看
        if key == 'uri':
            ok = _uri_covers(value, other, bool(a.get('ignoreUriCase')), bool(b.get('ignoreUriCase')))
        elif key in _MAP_CONDITIONS:
            ok = isinstance(value, dict) and isinstance(other, dict) and all(
                name in other and canonical(other[name]) == canonical(cond) for name, cond in value.items())
        elif key == 'gateways':
            ok = isinstance(value, list) and isinstance(other, list) and all(g in value for g in other)
        else:
            ok = canonical(value) == canonical(other)
        if not ok:
            return False
    return True


def shadowed_rules(spec: Optional[dict]) -> Tuple[List[dict], List[dict]]:
    """同一个 VS 里被前面的规则挡住、对某个域名永远不会生效的规则(默认路由不算):
    (普通规则, [{rule: 下标, domain: 域名, by: [挡住它的规则下标]}])。

    一条规则匹配这个域名的每个条目,前面都有条目能接住它才算 —— 域名一样(前面不按域名区分、域名前缀更短也行),
    其余条件也接得住:前面没有别的条件(兜底写在了前面)、别的条件一样,或者更宽(uri 前缀更短、条件更少)。
    by 是每个条目最先被哪条规则接住;同一条规则里的条目之间不算。"""
    entries, _ = split_http((spec or {}).get('http'))
    parsed = [_match_entries(entry) for entry in entries]
    result = []
    for j, items in enumerate(parsed):
        by_domain: Dict[str, List[Tuple[dict, dict]]] = {}
        for cond, rest in items:
            if cond is not None:
                by_domain.setdefault(cond['value'], []).append((cond, rest))
        for value, conds in by_domain.items():
            blockers = []
            for cond, rest in conds:
                first = next((i for i in range(j) for cond_i, rest_i in parsed[i]
                              if _domain_covers(cond_i, cond) and _rest_covers(rest_i, rest)), None)
                if first is None:
                    break
                blockers.append(first)
            else:
                result.append({'rule': j, 'domain': value, 'by': sorted(set(blockers))})
    return entries, result


def _rule_tag(entry: dict) -> str:
    """规则的简短标识:有名称用名称,否则用转发目标。"""
    if entry.get('name'):
        return entry['name']
    target = forward_label(entry)
    return f'→ {target}' if target else describe_match(entry.get('match'))


def _hosts_text(host: str, others: List[tuple]) -> str:
    return f"host {host} 也在 {'、'.join(f'{ns}/{name}' for ns, name in others)} 里"


def _shadow_text(entries: List[dict], item: dict) -> str:
    rule = item['rule']
    by = '、'.join(f'第 {i + 1} 条({_rule_tag(entries[i])})' for i in item['by'])
    return f"域名 {item['domain']}:第 {rule + 1} 条({_rule_tag(entries[rule])})被{by}挡住,不会生效"


def domain_issues(spec: Optional[dict], index: HostsIndex, k8s_name: str, key: Tuple[str, str]) -> List[str]:
    """这个 VS(spec 是它在该集群的内容)在该集群的域名冲突:hosts 和集群里绑定同一个 gateway 的别的 VS 重复,
    规则被前面的规则挡住、对某个域名不会生效。"""
    spec = spec or {}
    issues = [_hosts_text(host, others) for host, others in duplicate_hosts(index, k8s_name, key, spec.get('hosts')).items()]
    entries, shadowed = shadowed_rules(spec)
    return issues + [_shadow_text(entries, item) for item in shadowed]


def by_cluster(pairs: Iterable[Tuple[str, str]]) -> List[str]:
    """[(集群, 提示)] → 「集群1、集群2:提示」:各集群一样的提示合成一条(规则是共用的,域名常常也一样),保持先后顺序。"""
    grouped: Dict[str, List[str]] = {}
    for k8s_name, text in pairs:
        names = grouped.setdefault(text, [])
        if k8s_name not in names:
            names.append(k8s_name)
    return [f"{'、'.join(names)}:{text}" for text, names in grouped.items()]


def apply_domain_issues(spec: dict, current: Optional[dict], after: HostsIndex, before: HostsIndex,
                        k8s_name: str, key: Tuple[str, str]) -> List[dict]:
    """下发预览和下发前的检查:下发后这个 VS 的域名冲突 [{text, new}]。after / before 是这批下发之后 / 之前集群里的
    hosts,current 是集群里这个 VS 现在的内容(没有为 None)。new = 集群里原来没有、是这次下发带来的,这样的不能下发;
    原来就有的只提示(拦了的话,这个 VS 别的改动也下发不了)。被挡住的规则按「域名 + 规则的匹配条件」认是不是原来就有。"""
    issues = []
    previous = duplicate_hosts(before, k8s_name, key, current.get('hosts')) if current is not None else {}
    for host, others in duplicate_hosts(after, k8s_name, key, spec.get('hosts')).items():
        issues.append({'text': _hosts_text(host, others),
                       'new': any(other not in previous.get(host, []) for other in others)})
    existing = set()
    if current is not None:
        old_entries, old = shadowed_rules(current)
        existing = {(item['domain'], canonical(old_entries[item['rule']].get('match'))) for item in old}
    entries, shadowed = shadowed_rules(spec)
    for item in shadowed:
        identity = (item['domain'], canonical(entries[item['rule']].get('match')))
        issues.append({'text': _shadow_text(entries, item), 'new': identity not in existing})
    return issues


# ---------------------------------------------------------------------------
# 对比
# ---------------------------------------------------------------------------
def route_key(entry: dict) -> str:
    """规则对齐用的标识:匹配条件。"""
    return canonical(entry.get('match') or [])


def rule_key(entry: dict) -> str:
    """不算域名值的匹配条件:两条规则这个一样,一条的域名才能套到另一条上。"""
    return canonical(split_match(entry.get('match') or [])[0])


def forward_key(entry: dict) -> str:
    """转发目标:各目标的 destination(不算权重、不分先后),或委托的下级 VS、重定向等其他写法。"""
    targets = entry.get('route')
    if isinstance(targets, list):
        return canonical(sorted({canonical(t.get('destination')) for t in targets if isinstance(t, dict)}))
    return canonical({key: entry[key] for key in ('delegate', 'redirect', 'directResponse') if key in entry})


def domain_rule_key(entry: dict) -> str:
    """各集群只是域名不同的同一条规则:不算域名值的匹配条件一样,转发目标也一样。

    只看匹配条件不够:只有域名条件的几条规则去掉域名后一模一样,只能按位置对,
    某个集群少一条这样的规则时,后面规则的域名就对到别的规则上了。"""
    return canonical([rule_key(entry), forward_key(entry)])


def _merge_moved(rows: List[dict], left_keys: List[str], right_keys: List[str]) -> List[dict]:
    """没对齐上、但两边都有的同一条规则:合并成一行,标记顺序不同。"""
    pending = {}
    for row in rows:
        if row['right_index'] is None:
            pending.setdefault(left_keys[row['left_index']], []).append(row)
    merged = []
    for row in rows:
        if row['left_index'] is None:
            candidates = pending.get(right_keys[row['right_index']])
            if candidates:
                partner = candidates.pop(0)
                partner['right_index'] = row['right_index']
                partner['moved'] = True
                continue
        merged.append(row)
    return merged


def _align_raw(left: List[dict], right: List[dict]) -> Tuple[List[dict], tuple, tuple]:
    """对齐的第一步:先按匹配条件对齐,对不上的一段里再按 domain_rule_key 对齐;还没有合并顺序不同的规则。"""
    keys = [route_key(e) for e in left], [route_key(e) for e in right]
    domain_keys = [domain_rule_key(e) for e in left], [domain_rule_key(e) for e in right]
    rows = []
    matcher = difflib.SequenceMatcher(a=keys[0], b=keys[1], autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal':
            rows += [{'left_index': i, 'right_index': j} for i, j in zip(range(i1, i2), range(j1, j2))]
            continue
        inner = difflib.SequenceMatcher(a=domain_keys[0][i1:i2], b=domain_keys[1][j1:j2], autojunk=False)
        for tag2, a1, a2, b1, b2 in inner.get_opcodes():
            if tag2 == 'equal':
                rows += [{'left_index': i1 + a, 'right_index': j1 + b} for a, b in zip(range(a1, a2), range(b1, b2))]
            else:
                rows += [{'left_index': i1 + a, 'right_index': None} for a in range(a1, a2)]
                rows += [{'left_index': None, 'right_index': j1 + b} for b in range(b1, b2)]
    return rows, keys, domain_keys


def align_rules(left: List[dict], right: List[dict]) -> List[dict]:
    """两组规则对齐,返回 [{left_index, right_index, moved?}]。

    先按匹配条件对齐;对不上的一段里再按 domain_rule_key 对齐(各集群只是域名不同的同一条规则);
    最后两边都有、但位置对不上的合并成一行,标记 moved。"""
    rows, keys, domain_keys = _align_raw(left, right)
    rows = _merge_moved(rows, *keys)
    return _merge_moved(rows, *domain_keys)


def sync_plan(standard: List[dict], live: List[dict], picks: Iterable[tuple]) -> Tuple[List[tuple], dict]:
    """从集群现状整条同步规则到组标准:新的规则顺序 [('keep', 组标准里的序号) | ('take', 现状里的序号)] 和统计。

    picks 是要同步的对齐行 [(组标准序号 | None, 现状序号 | None)],必须是 align_rules(standard, live) 给出的行:
    两边都有的用现状替换(顺序不同的放到现状里的位置),只有现状有的按现状里的位置加入,只有组标准有的删除。
    没选的规则保持组标准原来的顺序。对不上(对比之后两边变了)抛 ValueError。"""
    raw, keys, domain_keys = _align_raw(standard, live)
    merged = _merge_moved(_merge_moved([dict(row) for row in raw], *keys), *domain_keys)
    rows = {(row['left_index'], row['right_index']): row for row in merged}
    in_place, dropped, taken = {}, set(), set()
    counts = {'added': 0, 'replaced': 0, 'deleted': 0, 'moved': 0}
    for pick in picks:
        row = rows.get(tuple(pick))
        if row is None:
            raise ValueError('要同步的规则和对齐结果对不上')
        i, j = row['left_index'], row['right_index']
        if i is None or j is None:
            counts['added' if i is None else 'deleted'] += 1
        elif canonical(standard[i]) != canonical(live[j]):
            counts['replaced'] += 1
        if i is not None and j is not None and not row.get('moved'):
            if canonical(standard[i]) != canonical(live[j]):
                in_place[i] = j
            continue
        # 顺序不同的规则在第一步里是分开的两行:从组标准原来的位置拿掉,放到现状里的位置
        if i is not None and j is not None:
            counts['moved'] += 1
        if i is not None:
            dropped.add(i)
        if j is not None:
            taken.add(j)
    plan = []
    for row in raw:
        i, j = row['left_index'], row['right_index']
        if i is not None and j is not None:
            plan.append(('take', in_place[i]) if i in in_place else ('keep', i))
        elif i is not None:
            if i not in dropped:
                plan.append(('keep', i))
        elif j in taken:
            plan.append(('take', j))
    return plan, counts


def diff_http(left: List[dict], right: List[dict]) -> List[dict]:
    """两组规则按匹配条件对齐。op:same / domains(只是域名不同)/ changed / left_only / right_only;
    同一条规则两边都有但位置对不上的标 moved(规则顺序不同,命中结果可能不同)。"""
    result = []
    for row in align_rules(left, right):
        i, j = row['left_index'], row['right_index']
        entry_left = left[i] if i is not None else None
        entry_right = right[j] if j is not None else None
        if entry_left is None:
            op = 'right_only'
        elif entry_right is None:
            op = 'left_only'
        elif canonical(entry_left) == canonical(entry_right):
            op = 'same'
        elif canonical(templated(entry_left)) == canonical(templated(entry_right)):
            op = 'domains'
        else:
            op = 'changed'
        result.append({
            'op': op,
            'moved': bool(row.get('moved')),
            'label': route_label(entry_left or entry_right),
            # 转发目标:只有域名条件的规则描述都一样,靠它区分;两边不同时都列出
            'target': ' / '.join(dict.fromkeys(filter(None, (forward_label(e) for e in (entry_left, entry_right)
                                                             if e is not None)))),
            'left_index': i,
            'right_index': j,
            'left': entry_left,
            'right': entry_right,
        })
    return result


def diff_specs(left: Optional[dict], right: Optional[dict]) -> dict:
    left, right = left or {}, right or {}
    left_routes, left_default = split_http(left.get('http'))
    right_routes, right_default = split_http(right.get('http'))
    left_hosts, right_hosts = list(left.get('hosts') or []), list(right.get('hosts') or [])
    left_extra = {k: v for k, v in left.items() if k not in ('hosts', 'gateways', 'http')}
    right_extra = {k: v for k, v in right.items() if k not in ('hosts', 'gateways', 'http')}
    routes = diff_http(left_routes, right_routes)
    return {
        'same': spec_hash(left) == spec_hash(right),
        'shared_same': shared_hash(left) == shared_hash(right),
        # 规则一致:只有 hosts 和规则里的域名不同(这两样都按集群各自维护)
        'rules_same': rule_digest(left) == rule_digest(right),
        'hosts': {
            'same': left_hosts == right_hosts,
            'left_only': [h for h in left_hosts if h not in right_hosts],
            'right_only': [h for h in right_hosts if h not in left_hosts],
        },
        'gateways': {
            'same': canonical(left.get('gateways') or []) == canonical(right.get('gateways') or []),
            'left': left.get('gateways') or [],
            'right': right.get('gateways') or [],
        },
        'default': {
            'same': canonical(left_default) == canonical(right_default),
            'left': left_default,
            'right': right_default,
        },
        'extra': {
            'same': canonical(left_extra) == canonical(right_extra),
            'left': left_extra,
            'right': right_extra,
        },
        'routes': routes,
        'summary': {
            'left_only': sum(1 for r in routes if r['op'] == 'left_only'),
            'right_only': sum(1 for r in routes if r['op'] == 'right_only'),
            'changed': sum(1 for r in routes if r['op'] == 'changed'),
            'domains': sum(1 for r in routes if r['op'] == 'domains'),
            'moved': sum(1 for r in routes if r['moved']),
        },
    }


# ---------------------------------------------------------------------------
# 组的 VS 范围:包含 / 忽略规则 + 单个 VS 的手动忽略 / 单独纳入;跨组冲突
# ---------------------------------------------------------------------------
def compile_pattern(item: dict):
    """{'type': 'glob' | 'regex', 'pattern': ...} → 全匹配用的正则;正则写错抛 re.error。"""
    pattern = item['pattern']
    if item.get('type') == 'regex':
        return re.compile(pattern)
    return re.compile(''.join('.*' if ch == '*' else '.' if ch == '?' else re.escape(ch) for ch in pattern))


def pattern_matches(item: dict, compiled, namespace: str, name: str) -> bool:
    """规则里有 / 时匹配「命名空间/名称」,否则只匹配名称。"""
    target = f'{namespace}/{name}' if '/' in item['pattern'] else name
    return compiled.fullmatch(target) is not None


class VSScope:
    """组的 VS 范围。先看单个 VS 的手动决定,再看组规则:匹配忽略规则的排除,
    包含规则为空表示全部,否则至少匹配一条包含规则。"""

    def __init__(self, include=(), ignore=(), overrides: Optional[Dict[tuple, str]] = None):
        self.include = [(item, compile_pattern(item)) for item in include or ()]
        self.ignore = [(item, compile_pattern(item)) for item in ignore or ()]
        self.overrides = overrides or {}  # {(namespace, name): 'ignore' | 'include'}

    def rule(self, namespace: str, name: str) -> dict:
        """只按组规则判断:{'visible', 'reason', 'pattern'}。"""
        for item, compiled in self.ignore:
            if pattern_matches(item, compiled, namespace, name):
                return {'visible': False, 'reason': SCOPE_IGNORE_RULE, 'pattern': item['pattern']}
        if not self.include:
            return {'visible': True, 'reason': SCOPE_RULE, 'pattern': None}
        for item, compiled in self.include:
            if pattern_matches(item, compiled, namespace, name):
                return {'visible': True, 'reason': SCOPE_RULE, 'pattern': item['pattern']}
        return {'visible': False, 'reason': SCOPE_NOT_INCLUDED, 'pattern': None}

    def classify(self, namespace: str, name: str) -> dict:
        action = self.overrides.get((namespace, name))
        if action == OVERRIDE_IGNORE:
            return {'visible': False, 'reason': SCOPE_MANUAL, 'pattern': None}
        if action == OVERRIDE_INCLUDE:
            return {'visible': True, 'reason': SCOPE_INCLUDED, 'pattern': None}
        return self.rule(namespace, name)

    def visible(self, namespace: str, name: str) -> bool:
        return self.classify(namespace, name)['visible']


def find_conflicts(group_id: Optional[int], clusters: List[str], keys: Iterable[tuple], others: List[dict],
                   present_by_cluster: Dict[str, set]) -> Dict[tuple, List[dict]]:
    """同一个 VS 只能属于一个组:keys(本组的 VS)里,也在和本组共用集群的其他组里的。

    其他组「有」一个 VS = 它的组标准或它任一集群的现状里有,且没被它的规则 / 手动忽略排除。
    others:[{'id', 'name', 'clusters': [k8s_name], 'scope': VSScope, 'standards': {(namespace, name)}}];
    返回 {(namespace, name): [{'group_id', 'group', 'clusters': 共用的集群}]}。"""
    keys = list(keys)
    result: Dict[tuple, List[dict]] = {}
    for other in others:
        if other['id'] == group_id:
            continue
        theirs = set(other['clusters'])
        shared = [c for c in clusters if c in theirs]
        if not shared:
            continue
        present = set(other.get('standards') or ())
        for k8s_name in other['clusters']:
            present |= present_by_cluster.get(k8s_name, set())
        for key in keys:
            if key in present and other['scope'].visible(*key):
                result.setdefault(key, []).append({'group_id': other['id'], 'group': other['name'], 'clusters': shared})
    return result


# ---------------------------------------------------------------------------
# 状态、版本、组矩阵
# ---------------------------------------------------------------------------
def binding_status(rendered: dict, applied_hash: Optional[str], live: Optional[dict], collected: bool) -> str:
    if live is None:
        return MISSING if collected else UNKNOWN
    live_hash = spec_hash(live)
    if live_hash == spec_hash(rendered):
        return SYNCED
    if applied_hash and live_hash == applied_hash:
        return PENDING
    return DIFF


def _letter(index: int) -> str:
    return chr(ord('A') + index) if index < 26 else f'V{index + 1}'


def version_labels(specs: Dict[str, dict], order: List[str]) -> Tuple[Dict[str, str], List[dict]]:
    """按规则(不含 hosts,不算规则里域名的值)把各集群的 spec 分成版本 A / B / C...,集群多的版本排前面。"""
    groups: Dict[str, List[str]] = {}
    for k8s_name in order:
        if k8s_name in specs:
            groups.setdefault(rule_digest(specs[k8s_name]), []).append(k8s_name)
    ranked = sorted(groups.items(), key=lambda item: (-len(item[1]), order.index(item[1][0])))
    labels, versions = {}, []
    for index, (digest, names) in enumerate(ranked):
        label = _letter(index)
        versions.append({'label': label, 'hash': digest, 'clusters': names})
        labels.update({name: label for name in names})
    return labels, versions


def standard_spec(standard: dict, hosts: Optional[Iterable[str]] = None, k8s_name: Optional[str] = None) -> dict:
    """组标准 → spec;给了集群时用该集群的域名(hosts 由调用方给),否则规则里的域名条件显示占位。"""
    return render_spec(standard, standard.get('routes') or [], hosts, k8s_name)


def missing_domains(standard: dict, k8s_name: str) -> List[str]:
    """该集群还没设置域名、或一个域名都没选的规则,按「第 N 条规则(描述)」列出;有的话不能下发。"""
    missing = []
    for index, route in enumerate(sort_routes(standard.get('routes') or [])):
        template = route.get('match_rules')
        count = domain_block_count(template)
        if not count:
            continue
        lists = route_domains(route, k8s_name)
        if lists is None or len(lists) != count or not render_match(template, lists):
            entry = render_route(route)
            target = forward_label(entry)
            missing.append(f"第 {index + 1} 条规则({route_label(entry)}{' → ' + target if target else ''})")
    return missing


def missing_vars(standard: dict, k8s_name: str) -> List[str]:
    """Header 修改的值里用到了、该集群还没设置的变量;有的话不能下发。
    变量的值里不能再引用变量,所以代入之后还剩下的 ${名称} 就是没设置的。"""
    return spec_var_refs(standard_spec(standard, None, k8s_name))


def cluster_status(standard: dict, binding: dict, k8s_name: str, live: Optional[dict],
                   collected: bool) -> Tuple[str, dict]:
    """组标准纳入的某个集群:(状态, 要下发的 spec)。规则的域名没设置全时状态是 INCOMPLETE,
    用到的变量没设置全时是 NOVARS。"""
    rendered = standard_spec(standard, binding.get('hosts'), k8s_name)
    if missing_domains(standard, k8s_name):
        return INCOMPLETE, rendered
    if spec_var_refs(rendered):
        return NOVARS, rendered
    return binding_status(rendered, binding.get('applied_hash'), live, collected), rendered


def aligned_domains(entries: List[dict], live: Optional[dict]) -> Dict[int, List[List[dict]]]:
    """一组规则(不含默认路由)和集群现状对齐,取现状里对应规则的域名:{规则下标: 各域名块的域名}。

    只取不算域名值时匹配条件一样的;对不上的规则、现状里没有域名条件的不返回。"""
    if not isinstance(live, dict):
        return {}
    live_entries, _ = split_http(live.get('http'))
    result = {}
    for row in align_rules(entries, live_entries):
        i, j = row['left_index'], row['right_index']
        if i is None or j is None or rule_key(entries[i]) != rule_key(live_entries[j]):
            continue
        lists = split_match(live_entries[j].get('match') or [])[1]
        if lists and not any(item['value'] == DOMAIN_PLACEHOLDER for items in lists for item in items):
            result[i] = lists
    return result


def live_domains(standard: dict, k8s_name: str, live: Optional[dict]) -> Dict[int, List[List[dict]]]:
    """组标准各规则在集群现状里对应那条的域名:{规则 id: 各域名块的域名}。对齐方式同纳管,对不上的规则不给。
    部署到 / 纳入该集群、补设置域名时用作该集群的域名。"""
    routes = sort_routes(standard.get('routes') or [])
    found = aligned_domains([render_route(route, k8s_name) for route in routes], live)
    return {routes[index]['id']: lists for index, lists in found.items()
            if domain_block_count(routes[index]['match_rules'])}


def bind_live(standard: dict, k8s_name: str, live: dict) -> Tuple[dict, Dict[int, List[List[dict]]], str]:
    """纳入集群里已有的同名 VS(组标准部署到该集群):hosts 取现状,规则里的域名取现状里对应规则的(对不上的不给,
    状态「缺少域名」);集群当时的内容记为「上次下发」(同纳管),和组标准不同、集群没被动过的显示「待下发」。
    返回 (部署关系 {hosts, applied_hash}, {规则 id: 各域名块的域名}, 纳入后的状态)。"""
    domains = live_domains(standard, k8s_name, live)
    binding = {'hosts': list(live.get('hosts') or []), 'applied_hash': spec_hash(live)}
    routes = [{**route, 'domains': {**(route.get('domains') or {}), k8s_name: domains[route['id']]}}
              if route.get('id') in domains else route for route in standard.get('routes') or []]
    status, _ = cluster_status({**standard, 'routes': routes}, binding, k8s_name, live, True)
    return binding, domains, status


_ROUTE_FIELDS = ('name', 'match_rules', 'rewrite_rules', 'forward_type', 'forward_detail', 'timeout', 'extra')
_DEFAULT_FIELDS = ('df_forward_type', 'df_forward_detail', 'df_forward_timeout', 'df_extra')


def sync_standard(standard: dict, render_k8s: Optional[str], k8s_name: str, live: dict,
                  snapshots: Dict[str, Optional[dict]], picks: Iterable[tuple], gateways: bool = False,
                  default: bool = False, extra: bool = False) -> Tuple[dict, List[dict], dict]:
    """从集群 k8s_name 的现状挑整条规则(以及 gateways / 默认路由 / 其他字段)同步到组标准,返回
    (vs 字段, 新的规则, 统计)。规则按对比时组标准一侧的显示对齐:render_k8s 是那一侧用了哪个集群的域名。

    没动的规则原样保留(各集群的域名不变);同步来的规则里的域名:k8s_name 用现状里的,其他已纳入的集群
    先找组标准里原来对应的规则(匹配条件不算域名、转发目标都一样),找不到再取该集群的现状(snapshots),
    都没有就留空(状态「缺少域名」)。同步来的 Header 修改的值正好等于组标准代入 k8s_name 变量后的值的,
    保留组标准里 ${名称} 的写法(keep_variables)。"""
    standard_entries, _ = split_http(standard_spec(standard, None, render_k8s).get('http'))
    routes = sort_routes(standard.get('routes') or [])
    if len(standard_entries) != len(routes):
        raise ValueError('组标准最后一条规则没有匹配条件,和默认路由分不开,请先在详情页调整规则')
    live_entries, _ = split_http(live.get('http'))
    # 同步来的规则:值正好等于组标准代入该集群变量后的值的,保留 ${名称}(对齐、比较仍用现状原样)
    parsed = parse_spec(keep_variables(standard, k8s_name, live))
    plan, counts = sync_plan(standard_entries, live_entries, picks)

    bound = list(standard.get('bindings') or {})
    new_routes = []
    for kind, index in plan:
        source = routes[index] if kind == 'keep' else parsed['routes'][index]
        route = {key: copy.deepcopy(source.get(key)) for key in _ROUTE_FIELDS}
        route['domains'] = ({c: copy.deepcopy(lists) for c, lists in (source.get('domains') or {}).items() if c in bound}
                            if kind == 'keep' else {})
        route['priority'] = (len(new_routes) + 1) * 10
        new_routes.append(route)
    taken = [n for n, (kind, index) in enumerate(plan) if kind == 'take' and parsed['routes'][index]['domain_lists']]
    for cluster in bound:
        if not taken:
            break
        if cluster == k8s_name:
            for n in taken:
                new_routes[n]['domains'][cluster] = copy.deepcopy(parsed['routes'][plan[n][1]]['domain_lists'])
            continue
        entries = [render_route(routes[index], cluster) if kind == 'keep' else live_entries[index] for kind, index in plan]
        kept = aligned_domains(entries, {'http': [render_route(route, cluster) for route in routes]})
        current = aligned_domains(entries, snapshots.get(cluster))
        for n in taken:
            lists = kept.get(n) or current.get(n)
            if lists:
                new_routes[n]['domains'][cluster] = lists

    vs = {key: copy.deepcopy(standard.get(key)) for key in ('gateways', *_DEFAULT_FIELDS, 'extra_spec')}
    if gateways:
        vs['gateways'] = parsed['vs']['gateways']
    if default:
        vs.update({key: parsed['vs'][key] for key in _DEFAULT_FIELDS})
    if extra:
        vs['extra_spec'] = parsed['vs']['extra_spec']
    lint = []
    for n, (kind, index) in enumerate(plan):
        issue = route_issue(new_routes[n]['name'], new_routes[n]['rewrite_rules']) if kind == 'take' else None
        if issue:
            lint.append(f'第 {n + 1} 条规则({route_label(live_entries[index])}){issue}')
    return vs, new_routes, {**counts, 'gateways': gateways, 'default': default, 'extra': extra, 'lint': lint}


# ---------------------------------------------------------------------------
# 矩阵搜索:规则内容展平成「字段路径: 值」
# ---------------------------------------------------------------------------
SEARCH_VALUE_MAX = 300  # 单个值最多保留的字符数(directResponse 的 body 这类长文本)


def _flatten_for_search(value, path: str, out: Dict[str, None]):
    if isinstance(value, dict):
        for key, item in value.items():
            _flatten_for_search(item, f'{path}.{key}' if path else str(key), out)
    elif isinstance(value, list):
        for item in value:
            _flatten_for_search(item, path, out)
    elif value is not None and value != DOMAIN_PLACEHOLDER:
        text = json.dumps(value) if isinstance(value, bool) else ' '.join(str(value).split())
        if len(text) > SEARCH_VALUE_MAX:
            text = text[:SEARCH_VALUE_MAX] + '…'
        out[f'{path}: {text}'] = None


def search_lines(specs: Iterable[Optional[dict]]) -> List[str]:
    """矩阵全文搜索用:几份 spec 除 hosts 外的内容展平成「字段路径: 值」,去重、保持先后顺序。

    http 规则从规则里的字段写起(match.uri.prefix: /api、route.destination.port.number: 8080、timeout: 30s),
    其余字段带上字段名(gateways: ...、tcp.route.destination.host: ...);数组不带下标。
    hosts 按集群显示在矩阵的格子里,页面直接搜;组标准里没按集群展开的域名占位不算。"""
    out: Dict[str, None] = {}
    for spec in specs:
        for key, value in (spec or {}).items():
            if key != 'hosts':
                _flatten_for_search(value, '' if key == 'http' else str(key), out)
    return list(out)


def build_matrix(clusters: List[dict], standards: List[dict], snapshots: Dict[tuple, dict],
                 hosts: Optional[HostsIndex] = None) -> List[dict]:
    """组矩阵。

    clusters:当前用户能看到的组内集群(按显示顺序),含 k8s_name / env_type / collected_at;
    standards:组标准,含 routes(带各集群的 domains)和 bindings({k8s_name: {hosts, applied_hash, ...}});
    snapshots:{(k8s_name, namespace, name): spec};
    hosts:这些集群里每个 host 被哪些 VS 用(hosts_index,含不在本组的),查重复的 host。
    每行的 search_lines 是组标准(按这些集群展开域名)和这些集群现状的规则内容,页面全文搜索用;
    domain_issues 是域名冲突(重复的 host、被挡住不会生效的规则):部署了的按组标准要下发的内容查,未纳管的按集群现状查;
    var_refs 是组标准的 Header 修改里用到的集群变量(组标准里带着组里各集群的变量 variables)。
    """
    hosts = hosts or {}
    names = [c['k8s_name'] for c in clusters]
    collected = {c['k8s_name']: bool(c.get('collected_at')) for c in clusters}
    env_types = {c['k8s_name']: c.get('env_type') for c in clusters}
    by_key = {(s['namespace'], s['name']): s for s in standards}
    keys = set(by_key) | {(ns, name) for (k8s_name, ns, name) in snapshots if k8s_name in collected}

    rows = []
    for namespace, name in sorted(keys):
        standard = by_key.get((namespace, name))
        live = {k: snapshots[(k, namespace, name)] for k in names if (k, namespace, name) in snapshots}
        shared = standard_spec(standard) if standard else None
        refs = spec_var_refs(shared)
        # 只是变量值不同的集群算同一个版本:现状里等于「组标准代入该集群变量」的值换回 ${名称} 再分版本
        by_version = ({k: templated_vars(spec, var_templates(shared, cluster_vars(standard, k) or {}))
                       for k, spec in live.items()} if refs else live)
        labels, versions = version_labels(by_version, names)
        row = {'namespace': namespace, 'name': name, 'vs_id': None, 'versions': versions, 'cells': {},
               'var_refs': refs}
        issues = []  # 域名冲突:[(集群, 提示)]
        searched = []  # 搜索的内容:组标准(共用部分和各集群展开后的),再加各集群现状
        if standard:
            searched.append(shared)
            digest = rule_digest(shared)
            row.update(
                vs_id=standard['id'],
                standard_version=next((v['label'] for v in versions if v['hash'] == digest), None),
                gateways=list(standard.get('gateways') or []),
                route_count=len(standard.get('routes') or []),
                has_default=render_default(standard) is not None,
                lint=lint_http(shared.get('http')),
                updated_at=standard.get('updated_at'),
                updated_by=standard.get('updated_by') or '',
            )
        else:
            base = live[versions[0]['clusters'][0]] if versions else {}
            entries, default = split_http(base.get('http'))
            row.update(
                standard_version=None,
                gateways=list(base.get('gateways') or []),
                route_count=len(entries),
                has_default=default is not None,
                lint=lint_http(base.get('http')),
                updated_at=None,
                updated_by='',
            )

        bindings = (standard or {}).get('bindings') or {}
        for k8s_name in names:
            spec = live.get(k8s_name)
            binding = bindings.get(k8s_name)
            cell = {'in_cluster': spec is not None, 'version': labels.get(k8s_name), 'bound': binding is not None}
            if binding is not None:
                status, rendered = cluster_status(standard, binding, k8s_name, spec, collected[k8s_name])
                searched.append(rendered)
                if status != INCOMPLETE:
                    row['lint'] += lint_domains(rendered, f'{k8s_name}:')
                issues += [(k8s_name, text) for text in domain_issues(rendered, hosts, k8s_name, (namespace, name))]
                cell.update(
                    hosts=list(binding.get('hosts') or []),
                    status=status,
                    applied_at=binding.get('applied_at'),
                    applied_by=binding.get('applied_by') or '',
                )
            elif spec is not None:
                if not standard:
                    row['lint'] += lint_domains(spec, f'{k8s_name}:')
                    issues += [(k8s_name, text) for text in domain_issues(spec, hosts, k8s_name, (namespace, name))]
                cell.update(hosts=list(spec.get('hosts') or []), status=UNBOUND if standard else UNMANAGED)
            else:
                cell.update(hosts=[], status=NONE)
            row['cells'][k8s_name] = cell

        # 覆盖检查:只在测试集群有、生产集群都没有(或反过来)
        present = [k for k in names if row['cells'][k]['bound'] or row['cells'][k]['in_cluster']]
        has_test = any(env_types.get(k) == 'test' for k in present)
        has_prod = any(env_types.get(k) == 'prod' for k in present)
        row['coverage'] = 'test_only' if has_test and not has_prod else 'prod_only' if has_prod and not has_test else ''
        row['status_count'] = dict(Counter(cell['status'] for cell in row['cells'].values()))
        row['domain_issues'] = by_cluster(issues)
        row['search_lines'] = search_lines([*searched, *live.values()])
        rows.append(row)
    return rows
