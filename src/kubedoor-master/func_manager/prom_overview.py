import asyncio

import utils
from func_manager import prom_http
from func_manager.async_cache import AsyncTTLCache

# 概览页每 30 秒刷新一次,开几个标签页就查几遍(每遍 21 条 PromQL):按查询条件缓存 20 秒,
# 同时到达的同条件请求只查一次。有查询失败时不缓存,时序库恢复后下一次请求就能拿到完整数据
CACHE_TTL = 20
_cache = AsyncTTLCache(ttl=CACHE_TTL, max_items=128)


_REGEX_META = set('\\.^$|?*+()[]{}')


def _promql_regex(values):
    """把集群名拼成 PromQL 正则字符串字面量:先转义正则元字符,再转义字符串里的反斜杠和引号。"""
    pattern = '|'.join(''.join('\\' + c if c in _REGEX_META else c for c in value) for value in values)
    return pattern.replace('\\', '\\\\').replace('"', '\\"')


def scope_key_filter(principal):
    """不指定集群时,按当前用户能看到的集群拼标签过滤;全部可见返回 None(用默认的 key!="")。"""
    key = utils.tag_key()
    mode, envs = principal.env_scope()
    if mode == 'all':
        return None
    if mode == 'deny':
        return f'{key}!="",{key}!~"{_promql_regex(envs)}"'
    if not envs:
        return f'{key}="__kubedoor_no_cluster__"'
    return f'{key}=~"{_promql_regex(envs)}"'


def build_queries(env=None, key_filter=None, key=None):
    """key 是集群标签 key,不传就取通用配置的当前值"""
    key = key or utils.tag_key()
    if key_filter is None:
        key_filter = f'{key}="{env}"' if env else f'{key}!=""'
    return {
        "clusters": f'count(group by({key}) (kube_node_info{{{key_filter},node!~"bursting-node|virtual-kubelet"}}))',
        "nodes": f'count(kube_node_info{{{key_filter},node!~"bursting-node|virtual-kubelet"}})',
        "workloads": f'count(group by({key}, namespace, owner_name)(kube_pod_owner{{owner_is_controller="true", {key_filter}}}))',
        "pods": f'count(group by({key}, namespace, pod)(kube_pod_owner{{owner_is_controller="true", {key_filter}}}))',
        "pvcs": f'count(group(kubelet_volume_stats_capacity_bytes{{{key_filter}}}) by ({key}, namespace, persistentvolumeclaim))',
        "total_cpu_cores": f'sum(kube_node_status_allocatable{{{key_filter},resource="cpu",unit="core",node!~"bursting-node|virtual-kubelet"}})',
        "total_mem_bytes": f'sum(kube_node_status_allocatable{{{key_filter},resource="memory",unit="byte",node!~"bursting-node|virtual-kubelet"}})',
        "used_cpu_cores": f'sum(irate(container_cpu_usage_seconds_total{{{key_filter},container!="",container!="POD",instance!~"bursting-node|virtual-kubelet"}}[3m]))',
        "used_mem_bytes": f'sum(container_memory_working_set_bytes{{{key_filter},container!="",container!="POD", instance!~"bursting-node|virtual-kubelet"}})',
        "net_in_bytes_per_sec": f'sum(irate(container_network_receive_bytes_total{{{key_filter},container="POD", instance!~"bursting-node|virtual-kubelet"}}[3m]))',
        "net_out_bytes_per_sec": f'sum(irate(container_network_transmit_bytes_total{{{key_filter},container="POD", instance!~"bursting-node|virtual-kubelet"}}[3m]))',
        "nodes_pod_gt_90": f'''count((
            count by (node) (
              kube_pod_info{{{key_filter}, created_by_kind!~"<none>|Job",node!~"bursting-node|virtual-kubelet"}}
            )
            /
            sum by (node) (
              kube_node_status_allocatable{{{key_filter}, resource="pods",node!~"bursting-node|virtual-kubelet"}}
            )
          ) > 0.9)''',
        "nodes_cpu_gt_70": f'''count((
            sum by (instance) (
              irate(container_cpu_usage_seconds_total{{{key_filter},container!="",container!="POD",instance!~"bursting-node|virtual-kubelet"}}[3m])
            )
            /
            sum by (instance) (
              label_replace(
                kube_node_status_allocatable{{{key_filter},resource="cpu",unit="core",node!~"bursting-node|virtual-kubelet"}},
                "instance","$1","node","(.*)"
              )
            ) * 100
          ) > 70)''',
        "nodes_mem_gt_80": f'''count((
            sum by (instance) (
              container_memory_working_set_bytes{{{key_filter},container!="",container!="POD", instance!~"bursting-node|virtual-kubelet"}}
            )
            /
            sum by (instance) (
              label_replace(
                kube_node_status_allocatable{{{key_filter},resource="memory",unit="byte",node!~"bursting-node|virtual-kubelet"}},
                "instance","$1","node","(.*)"
              )
            ) * 100
          ) > 80)''',
        "pvcs_usage_gt_80": f'''count((
            sum(kubelet_volume_stats_used_bytes{{{key_filter}}}) by ({key}, namespace, persistentvolumeclaim)
            /
            sum(kubelet_volume_stats_capacity_bytes{{{key_filter}}}) by ({key}, namespace, persistentvolumeclaim)
            * 100
          ) > 80)''',
        "max_pvc_usage_percent": f'''topk(1, (
            sum(kubelet_volume_stats_used_bytes{{{key_filter}}}) by ({key}, namespace, persistentvolumeclaim)
            /
            sum(kubelet_volume_stats_capacity_bytes{{{key_filter}}}) by ({key}, namespace, persistentvolumeclaim)
            * 100
          ))''',
        "max_cpu_request_percent": f'topk(1, (sum by ({key},node) (kube_pod_container_resource_requests{{{key_filter},resource="cpu",unit="core",node!~"bursting-node|virtual-kubelet"}}) / sum by ({key},node) (kube_node_status_allocatable{{{key_filter},resource="cpu",unit="core",node!~"bursting-node|virtual-kubelet"}}))) * 100',
        "max_mem_request_percent": f'topk(1, (sum by ({key},node) (kube_pod_container_resource_requests{{{key_filter},resource="memory",unit="byte",node!~"bursting-node|virtual-kubelet"}}) / sum by ({key},node) (kube_node_status_allocatable{{{key_filter},resource="memory",unit="byte",node!~"bursting-node|virtual-kubelet"}}))) * 100',
        "max_cpu_usage_percent": f'''topk(1, (
            sum(irate(container_cpu_usage_seconds_total{{{key_filter},container!="",container!="POD",instance!~"bursting-node|virtual-kubelet"}}[3m])) by ({key}, instance)
            /
            sum(label_replace(kube_node_status_allocatable{{{key_filter},resource="cpu",unit="core",node!~"bursting-node|virtual-kubelet"}}, "instance", "$1", "node", "(.*)")) by ({key}, instance)
            * 100
          ))''',
        "max_mem_usage_percent": f'''topk(1, (
            sum(container_memory_working_set_bytes{{{key_filter},container!="",container!="POD",instance!~"bursting-node|virtual-kubelet"}}) by ({key}, instance)
            /
            sum(label_replace(kube_node_status_allocatable{{{key_filter},resource="memory",unit="byte",node!~"bursting-node|virtual-kubelet"}}, "instance", "$1", "node", "(.*)")) by ({key}, instance)
            * 100
          ))''',
        "max_pod_usage_percent": f'''topk(1, (
            count by ({key}, node) (
              kube_pod_info{{{key}!="", {key_filter}, created_by_kind!~"<none>|Job",node!~"bursting-node|virtual-kubelet"}}
            )
            /
            sum by ({key}, node) (
              kube_node_status_allocatable{{{key}!="", {key_filter}, resource="pods",node!~"bursting-node|virtual-kubelet"}}
            )
            * 100
          ))''',
    }


def _aggregate(items):
    total = 0.0
    for item in items:
        v = item.get("value", [None, "0"])
        try:
            total += float(v[1])
        except (TypeError, ValueError):
            pass
    return total


def _format_max_metric(items, key):
    if not items:
        return ["", 0.0]
    item = items[0]
    labels = item.get("metric", {})
    key_value = labels.pop(key, "")
    other_values = [str(v) for v in labels.values()]
    label_str = "：".join([key_value] + other_values) if key_value else "：".join(other_values)
    value = item.get("value", [None, "0"])[1]
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = 0.0
    return [label_str, value]


MAX_METRICS = {
    "max_pvc_usage_percent",
    "max_cpu_request_percent",
    "max_mem_request_percent",
    "max_cpu_usage_percent",
    "max_mem_usage_percent",
    "max_pod_usage_percent",
}


async def _load_overview(env, key_filter, key):
    """查 21 条 PromQL 并整理结果;返回 (结果, 是否全部查询成功)"""
    queries = build_queries(env, key_filter, key)
    results = await asyncio.gather(*(prom_http.instant_query(q, name) for name, q in queries.items()))
    final = {}
    for (name, _), result in zip(queries.items(), results):
        items = result or []  # 查询失败(None)按空结果算,和以前一样显示 0
        if name in MAX_METRICS:
            final[name] = _format_max_metric(items, key)
        else:
            final[name] = _aggregate(items)
    return final, all(result is not None for result in results)


async def get_overview_counts_async(env=None, key_filter=None):
    key = utils.tag_key()  # 一次请求只取一次,各条查询和结果解析用同一个标签 key
    # 查询地址、标签 key 改了(通用配置)就是另一份缓存
    cache_key = (utils.get_prom_url(), key, env or "", key_filter)
    final, _ = await _cache.get(cache_key, lambda: _load_overview(env, key_filter, key),
                                cacheable=lambda loaded: loaded[1])
    return final
