"""kube_pod_owner / kube_replicaset_owner / kube_pod_info 可能被多套 vmagent 重复采集,
作为 group_left 右表或直接计数前都要先去重,否则 422 或计数翻倍。"""
import pathlib
import re
import sys

MASTER_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MASTER_DIR))

from promql import (  # noqa: E402
    deployment_image,
    deployment_image_min,
    deployment_node,
    node_rank_query,
    query_dict,
)


def _all_queries():
    return {
        **query_dict,
        'deployment_image': deployment_image['promql'],
        'deployment_image_min': deployment_image_min['promql'],
        'deployment_node': deployment_node['promql'],
        'node_rank_pod': node_rank_query['pod'],
    }


def test_every_join_right_table_is_deduplicated():
    checked = 0
    for name, query in _all_queries().items():
        for metric in ('kube_pod_owner{', 'kube_replicaset_owner{'):
            for match in re.finditer(re.escape(metric), query):
                prefix = query[max(0, match.start() - 120):match.start()]
                assert 'max by' in prefix, f'{name}: {metric} 未按 join key 去重'
                checked += 1
    assert checked >= 10


def test_kube_pod_info_is_deduplicated_before_counting():
    for name in ('deployments_by_node', 'node_rank_pod', 'deployment_node'):
        query = _all_queries()[name]
        for match in re.finditer(r'kube_pod_info\{', query):
            prefix = query[max(0, match.start() - 120):match.start()]
            assert 'max by' in prefix or 'group by' in prefix, f'{name}: kube_pod_info 未去重'
