import asyncio

import utils
from func_manager import prom_http


def _pod_owner_query(env_key, env_value, namespace_part):
    """按 join key 去重后的 kube_pod_owner 表达式。

    同一个集群可能被多套 vmagent 重复采集 kube-state-metrics(旧监控栈 + KubeDoor Agent),
    kube_pod_owner 每个 pod 会写出两条 series。直接拿它做 group_left 的右表,VictoriaMetrics /
    Prometheus 会报 422 duplicate time series,整条查询返回空,页面上的 CPU/MEM 就全是 0。
    先按 env/namespace/pod/owner_name 聚合一次;owner_name 留着给 label_replace 截 deployment。
    """
    return (
        f'max by({env_key},namespace,pod,owner_name) '
        f'(kube_pod_owner{{owner_kind="ReplicaSet", {namespace_part} {env_key}="{env_value}"}})'
    )


# 定义PromQL查询
def process_promql_queries(env_key, env_value, namespace_value):
    if namespace_value:
        namespace_part = f'namespace="{namespace_value}",'
    else:
        namespace_part = ""

    owner_deployment = (
        f'label_replace({_pod_owner_query(env_key, env_value, namespace_part)},'
        f'"deployment","$1","owner_name","(.*)-[a-z0-9]+")'
    )
    promql_queries = {
        "pod_count": f'max by({env_key},namespace,deployment)(kube_deployment_spec_replicas{{{namespace_part} {env_key}="{env_value}"}})',
        # 先按 pod 取最大的容器再平均,避免 sandbox / sidecar 的 series 把平均值摊薄
        "avg_cpu_usage": f'avg by({env_key},namespace,deployment) (max by({env_key},namespace,pod) (rate(container_cpu_usage_seconds_total{{{namespace_part} {env_key}="{env_value}",container!="",container!="POD"}}[2m])) * on ({env_key},namespace,pod) group_left(deployment) {owner_deployment})*1000',
        "max_cpu_usage": f'max by({env_key},namespace,deployment) (rate(container_cpu_usage_seconds_total{{{namespace_part} {env_key}="{env_value}",container!="",container!="POD"}}[2m]) * on ({env_key},namespace,pod) group_left(deployment) {owner_deployment})*1000',
        "cpu_requests": f'avg by({env_key},namespace,deployment) (kube_pod_container_resource_requests{{resource="cpu", {namespace_part} {env_key}="{env_value}"}} * on ({env_key},namespace,pod) group_left(deployment) {owner_deployment})*1000',
        "cpu_limit": f'avg by({env_key},namespace,deployment) (kube_pod_container_resource_limits{{resource="cpu", {namespace_part} {env_key}="{env_value}"}} * on ({env_key},namespace,pod) group_left(deployment) {owner_deployment})*1000',
        # 和 avg_cpu_usage 一样先按 pod 取最大的容器再按 deployment 平均(以前和 max_memory_wss 逐字相同,「平均内存」显示的其实是最大值)
        "avg_memory_wss": f'avg by({env_key},namespace,deployment) (max by({env_key},namespace,pod) (container_memory_working_set_bytes{{{namespace_part} {env_key}="{env_value}",container!="",container!="POD"}}) * on ({env_key},namespace,pod) group_left(deployment) {owner_deployment})/1024/1024',
        "max_memory_wss": f'max by({env_key},namespace,deployment) (container_memory_working_set_bytes{{{namespace_part} {env_key}="{env_value}",container!="",container!="POD"}} * on ({env_key},namespace,pod) group_left(deployment) {owner_deployment})/1024/1024',
        "mem_requests": f'avg by({env_key},namespace,deployment) (kube_pod_container_resource_requests{{resource="memory", {namespace_part} {env_key}="{env_value}"}} * on ({env_key},namespace,pod) group_left(deployment) {owner_deployment})/1024/1024',
        "mem_limit": f'avg by({env_key},namespace,deployment) (kube_pod_container_resource_limits{{resource="memory", {namespace_part} {env_key}="{env_value}"}} * on ({env_key},namespace,pod) group_left(deployment) {owner_deployment})/1024/1024',
        "ms_image": f'group by({env_key},namespace,deployment,image_spec,image) (kube_pod_container_info{{{namespace_part} {env_key}="{env_value}",container!="",container!="POD",image!=""}} * on ({env_key},namespace,pod) group_left(deployment) {owner_deployment})',
    }
    return promql_queries


# 获取所有指标的数据:10 条 PromQL 并发查(共享连接、带超时,见 func_manager/prom_http.py);
# 查询地址和集群标签 key 每次从通用配置取。失败的那条按空结果算(prom_http 里记了 warning)
async def get_metrics_data(env_value, namespace_value):
    query_dict = process_promql_queries(utils.tag_key(), env_value, namespace_value)
    names = list(query_dict)
    results = await asyncio.gather(*(prom_http.instant_query(query_dict[name], name) for name in names))
    return {name: result or [] for name, result in zip(names, results)}


# 四舍五入到整数
def round_to_int(value):
    try:
        return round(float(value))
    except (ValueError, OverflowError):  # NaN / ±Inf
        return 0


# 处理并整合指标数据
# 结果行:[env, namespace, deployment, pod_count, <VALUE_METRICS 各一列>, ms_image]
VALUE_METRICS = [
    'avg_cpu_usage',
    'max_cpu_usage',
    'cpu_requests',
    'cpu_limit',
    'avg_memory_wss',
    'max_memory_wss',
    'mem_requests',
    'mem_limit',
]


def process_metrics_data(metrics_data):
    # 先把每个指标按 (env, namespace, deployment) 建好索引再拼行。原来是每个 deployment
    # 都把所有指标的结果从头扫一遍(O(n²)),服务一多光拼数据就要很久
    key_label = utils.tag_key()

    def series_key(metric):
        return (metric.get(key_label), metric.get('namespace'), metric.get('deployment'))

    def index_values(metric_name):
        # 同一个 key 有多条时取最后一条,和原逻辑一致
        return {series_key(item['metric']): round_to_int(item['value'][1]) for item in metrics_data[metric_name]}

    pod_counts = index_values('pod_count')
    value_indexes = [index_values(name) for name in VALUE_METRICS]

    images = {}
    for item in metrics_data.get('ms_image', []):
        metric = item.get('metric', {})
        image = metric.get('image_spec') or metric.get('image')
        if image:
            images.setdefault(series_key(metric), set()).add(image)

    # 最终的结果列表,deployment 以 pod_count 里出现的为准
    final_data = []
    for key, pod_count in pod_counts.items():
        row = [*key, pod_count]
        row += [index.get(key, 0) for index in value_indexes]
        row.append(",".join(sorted(images.get(key, ()))))
        final_data.append(row)

    return final_data
