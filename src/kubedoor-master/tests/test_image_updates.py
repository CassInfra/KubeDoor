"""image_updates 单元测试：镜像地址解析、digest 对比、Pod 汇总与页面数据组装。

不连真实镜像仓库 / Kubernetes / 数据库：RegistryClient、incluster_get、call_agent、db 全部用假的。
"""
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

import image_updates
from image_updates import (
    AGENT_COMPONENT,
    CONTROL_PLANE,
    _row,
    agent_row_json,
    build_payload,
    control_json,
    inspect_agent,
    inspect_control_plane,
    judge,
    load_rows,
    normalize_digest,
    parse_image_ref,
    pod_info,
    save_rows,
    short_digest,
    summarize_pods,
)

HEX_A = 'a' * 64
HEX_B = 'b' * 64
D_A = 'sha256:' + HEX_A
D_B = 'sha256:' + HEX_B
MASTER_IMAGE = 'swr.cn-south-1.myhuaweicloud.com/starsl.cn/kubedoor-master:2.7.0'
MASTER_PULLABLE = 'docker-pullable://swr.cn-south-1.myhuaweicloud.com/starsl.cn/kubedoor-master@' + D_A
ALWAYS_KEYS = [key for key, _, always in CONTROL_PLANE if always]
CONDITIONAL_KEYS = [key for key, _, always in CONTROL_PLANE if not always]


# ---------------------------------------------------------------------------
# 测试数据
# ---------------------------------------------------------------------------
def raw_pod(name='kubedoor-master-7d9f8b6c5-abcde', *, image=MASTER_IMAGE, image_id='',
            ready=True, phase='Running', started_at='2026-01-02T03:04:05Z',
            owner_kind='ReplicaSet', owner_name=None, containers=None, statuses=None):
    """K8S API 里的 Pod（inspect_control_plane 的输入）。"""
    containers = containers or [{'name': 'app', 'image': image}]
    if statuses is None:
        statuses = [{'name': 'app', 'ready': ready, 'imageID': image_id}]
    owners = []
    if owner_kind:
        owners.append({'kind': owner_kind, 'name': owner_name or name.rsplit('-', 1)[0]})
    return {
        'metadata': {'name': name, 'namespace': 'kubedoor', 'ownerReferences': owners},
        'spec': {'containers': containers},
        'status': {'phase': phase, 'startTime': started_at, 'containerStatuses': statuses},
    }


def agent_pod(name='kubedoor-agent-7d9f8b6c5-abcde', *, image=MASTER_IMAGE, image_id=D_A,
              ready=True, status='Running', start_time='2026-01-02T03:04:05Z'):
    """Agent /api/agent/pods 返回的精简 Pod（inspect_agent 的输入）。"""
    return {'name': name, 'image': image, 'image_id': image_id, 'ready': ready,
            'status': status, 'start_time': start_time}


def deployment(name, replicas=1, image=''):
    return {'metadata': {'name': name, 'namespace': 'kubedoor'},
            'spec': {'replicas': replicas,
                     'template': {'spec': {'containers': [{'name': name, 'image': image}]}}}}


def control_row(key, **fields):
    row = _row(key, '', installed=True, status='up_to_date',
               current_tag='2.7.0', current_digest=D_A, latest_tag='2.7.0', latest_digest=D_B)
    row.update(fields)
    return row


def agent_row(env='prod', **fields):
    row = _row(AGENT_COMPONENT, env, installed=True, online=True, status='up_to_date',
               current_tag='2.7.0', current_digest=D_A, latest_tag='2.7.0', latest_digest=D_B)
    row.update(fields)
    return row


def _pods(*ready):
    return [{'ready': item} for item in ready]


def by_component(rows):
    return {row['component']: row for row in rows}


class FakeRegistry:
    """只实现 inspect_* 用到的 resolve_with_fallback，并记录调用参数。"""

    def __init__(self, result=None, error=None):
        self.result = result if result is not None else {
            'tag': '2.7.0', 'digest': D_B, 'equivalents': {D_B}}
        self.error = error
        self.calls = []

    async def resolve_with_fallback(self, image_ref, env=''):
        self.calls.append((image_ref, env))
        if self.error is not None:
            raise self.error
        return dict(self.result)


class FakeAgent:
    """假的 call_agent(env, path, query=..., timeout=...)。"""

    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    async def __call__(self, env, path, query=None, timeout=0, **kwargs):
        self.calls.append({'env': env, 'path': path, 'query': query, 'timeout': timeout})
        if self.error is not None:
            raise self.error
        return self.response


def patch_incluster(monkeypatch, pods, deployments):
    async def fake_get(path, timeout=15):
        return pods if path.endswith('/pods') else deployments
    monkeypatch.setattr(image_updates, 'incluster_available', lambda: True)
    monkeypatch.setattr(image_updates, 'incluster_get', fake_get)
    monkeypatch.setattr(image_updates, 'master_namespace', lambda: 'kubedoor')


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    """模块级状态在用例之间复位，避免 local_env 之类串到别的用例。"""
    monkeypatch.setattr(image_updates, '_local_env', '')
    monkeypatch.setattr(image_updates, '_local_agent_running', ('not_installed', '未安装'))
    monkeypatch.setattr(image_updates, '_last_check_at', '')
    monkeypatch.setattr(image_updates, '_CHECKING', False)
    yield


# ---------------------------------------------------------------------------
# parse_image_ref / normalize_digest / short_digest
# ---------------------------------------------------------------------------
@pytest.mark.parametrize('ref,expected', [
    ('swr.cn-south-1.myhuaweicloud.com/starsl.cn/kubedoor-master:2.7.0',
     ('swr.cn-south-1.myhuaweicloud.com', 'starsl.cn/kubedoor-master', '2.7.0', '')),
    ('registry.cn-shenzhen.aliyuncs.com/starsl/vmagent',
     ('registry.cn-shenzhen.aliyuncs.com', 'starsl/vmagent', 'latest', '')),
    ('nginx', ('docker.io', 'library/nginx', 'latest', '')),
    ('localhost:5000/app:v1', ('localhost:5000', 'app', 'v1', '')),
    ('localhost:5000/app', ('localhost:5000', 'app', 'latest', '')),
    ('docker.io/library/nginx:1.25', ('docker.io', 'library/nginx', '1.25', '')),
    ('repo@' + D_A, ('docker.io', 'library/repo', 'latest', D_A)),
    ('docker-pullable://swr.cn-south-1.myhuaweicloud.com/starsl/kubedoor-master@' + D_A,
     ('swr.cn-south-1.myhuaweicloud.com', 'starsl/kubedoor-master', 'latest', D_A)),
])
def test_parse_image_ref(ref, expected):
    assert parse_image_ref(ref) == expected


def test_parse_image_ref_keeps_tag_out_of_repo_when_digest_pinned():
    domain, repo, tag, pinned = parse_image_ref(
        'swr.cn-south-1.myhuaweicloud.com/starsl/app:2.7.0@' + D_A)
    assert repo == 'starsl/app'
    assert tag == '2.7.0'
    assert pinned == D_A


def test_parse_image_ref_lowercases_domain_and_pinned_digest():
    domain, repo, tag, pinned = parse_image_ref(
        'SWR.CN-South-1.myhuaweicloud.com/starsl/kubedoor-master@sha256:' + HEX_A.upper())
    assert domain == 'swr.cn-south-1.myhuaweicloud.com'
    assert repo == 'starsl/kubedoor-master'
    assert tag == 'latest'
    assert pinned == D_A


@pytest.mark.parametrize('value', [
    MASTER_PULLABLE,
    'swr.cn-south-1.myhuaweicloud.com/starsl/kubedoor-master@' + D_A,
    D_A,
    'sha256:' + HEX_A.upper(),
])
def test_normalize_digest_accepts_common_forms(value):
    assert normalize_digest(value) == D_A


@pytest.mark.parametrize('value', ['', None, 'sha256:abc', 'latest', 'sha256:' + HEX_A[:63]])
def test_normalize_digest_rejects_invalid_values(value):
    assert normalize_digest(value) == ''


@pytest.mark.parametrize('value,expected', [
    ('sha256:793b3f95926e0f6c9a8b7d6e5f4a3b2c1d0e9f8a7b6c5d4e3f2a1b0c9d8e7f6a', '793b3f95'),
    ('sha256:793b3f95', '793b3f95'),
    ('793b3f95', '793b3f95'),
    (D_A, HEX_A[:8]),
    ('', ''),
    (None, ''),
])
def test_short_digest(value, expected):
    assert short_digest(value) == expected

# ---------------------------------------------------------------------------
# judge / summarize_pods / pod_info
# ---------------------------------------------------------------------------
def test_judge_same_digest_is_up_to_date():
    assert judge(D_A, {'tag': '2.7.0', 'digest': D_A, 'equivalents': {D_A}}) == ('up_to_date', '')


def test_judge_different_digest_is_update_available():
    assert judge(D_A, {'tag': '2.7.0', 'digest': D_B, 'equivalents': {D_B}}) == ('update_available', '')


def test_judge_equivalents_match_is_up_to_date():
    latest = {'tag': '2.7.0', 'digest': D_B, 'equivalents': {D_A, D_B}}
    assert judge(D_A, latest) == ('up_to_date', '')


@pytest.mark.parametrize('current,latest', [
    ('', {'tag': '2.7.0', 'digest': D_B, 'equivalents': {D_B}}),
    (D_A, None),
    (D_A, {}),
    (D_A, {'tag': '2.7.0', 'digest': '', 'equivalents': set()}),
])
def test_judge_without_digest_is_unknown(current, latest):
    assert judge(current, latest) == ('unknown', '取不到镜像 digest')


@pytest.mark.parametrize('pods,replicas,expected', [
    ([], 0, ('not_running', '已缩容到 0')),
    ([], 1, ('not_running', '未运行')),
    (_pods(True, True), 2, ('running', '运行中 2/2')),
    (_pods(True, False), 2, ('error', '异常 (1/2)')),
    (_pods(False), 1, ('error', '异常 (0/1)')),
])
def test_summarize_pods(pods, replicas, expected):
    assert summarize_pods(pods, replicas) == expected


def test_pod_info_reads_first_container_image_and_digest():
    info = pod_info(raw_pod(image_id=MASTER_PULLABLE))
    assert info == {
        'name': 'kubedoor-master-7d9f8b6c5-abcde',
        'namespace': 'kubedoor',
        'image': MASTER_IMAGE,
        'image_id': MASTER_PULLABLE,
        'started_at': '2026-01-02T03:04:05Z',
        'ready': True,
        'phase': 'Running',
        'controlled_by': 'ReplicaSet',
        'owner': 'kubedoor-master-7d9f8b6c5',
        'workload': 'kubedoor-master',
    }


def test_pod_info_ignores_sidecar_container_status():
    pod = raw_pod(
        containers=[{'name': 'app', 'image': MASTER_IMAGE}, {'name': 'sidecar', 'image': 'repo/sidecar:1'}],
        statuses=[{'name': 'sidecar', 'ready': True, 'imageID': 'repo/sidecar@' + D_B},
                  {'name': 'app', 'ready': True, 'imageID': 'repo/kubedoor-master@' + D_A}])
    info = pod_info(pod)
    assert info['image_id'].endswith(D_A)
    assert info['image'] == MASTER_IMAGE
    assert info['ready'] is True


def test_pod_info_workload_keeps_owner_name_for_non_replicaset():
    assert pod_info(raw_pod(owner_kind='StatefulSet', owner_name='kubedoor-agent'))['workload'] == 'kubedoor-agent'
    assert pod_info(raw_pod(owner_kind=None))['workload'] == ''


def test_pod_info_reports_not_ready_and_handles_empty_pod():
    info = pod_info(raw_pod(ready=False, phase='Pending'))
    assert info['ready'] is False
    assert info['phase'] == 'Pending'
    assert pod_info({}) == {'name': '', 'namespace': '', 'image': '', 'image_id': '',
                            'started_at': '', 'ready': False, 'phase': '', 'controlled_by': '',
                            'owner': '', 'workload': ''}


# ---------------------------------------------------------------------------
# _row
# ---------------------------------------------------------------------------
def test_row_defaults():
    row = _row('master', '')
    assert row['component'] == 'master'
    assert row['label'] == 'kubedoor-master'
    assert row['deployment'] == 'kubedoor-master'
    assert row['installed'] is False
    assert row['always'] is False
    assert row['status'] == 'unknown'
    assert row['running_status'] == 'unknown'
    assert row['checked_at']


def test_row_overrides_fields():
    row = _row('grafana', 'prod', installed=True, status='update_available', always=True)
    assert row['env'] == 'prod'
    assert row['label'] == 'kubedoor-grafana'
    assert row['installed'] is True
    assert row['status'] == 'update_available'
    assert row['always'] is True


def test_row_unknown_component_falls_back_to_component_name():
    row = _row('custom', '')
    assert row['label'] == 'custom'
    assert row['deployment'] == 'custom'


# ---------------------------------------------------------------------------
# build_payload 显示规则
# ---------------------------------------------------------------------------
def test_build_payload_always_shows_control_plane_even_when_up_to_date():
    payload = build_payload([control_row(key) for key in ALWAYS_KEYS])
    assert [row['key'] for row in payload['rows']] == ALWAYS_KEYS + [AGENT_COMPONENT]
    assert all(row['always'] is True for row in payload['rows'][:4])
    assert payload['summary'] == {'update_available': 0, 'up_to_date': 4, 'unknown': 0}
    assert payload['icon_red'] is False


def test_build_payload_without_rows_still_shows_always_components():
    payload = build_payload([])
    assert [row['key'] for row in payload['rows']] == ALWAYS_KEYS + [AGENT_COMPONENT]
    for row in payload['rows'][:4]:
        assert row['installed'] is False
        assert row['status'] == 'unknown'
    agent = payload['rows'][-1]
    assert agent['installed'] is False
    assert agent['current'] == {'text': '未知'}
    assert payload['summary'] == {'update_available': 0, 'up_to_date': 0, 'unknown': 0}


@pytest.mark.parametrize('key', CONDITIONAL_KEYS)
def test_build_payload_hides_up_to_date_conditional_components(key):
    payload = build_payload([control_row(key, status='up_to_date')])
    assert key not in [row['key'] for row in payload['rows']]


@pytest.mark.parametrize('key', CONDITIONAL_KEYS)
@pytest.mark.parametrize('status', ['update_available', 'unknown'])
def test_build_payload_shows_conditional_components_when_not_up_to_date(key, status):
    payload = build_payload([control_row(key, status=status)])
    row = next(item for item in payload['rows'] if item['key'] == key)
    assert row['status'] == status
    assert row['always'] is False


def test_build_payload_ignores_uninstalled_components_for_summary():
    payload = build_payload([control_row('setup', installed=False, status='update_available')])
    assert 'setup' not in [row['key'] for row in payload['rows']]
    assert payload['summary'] == {'update_available': 0, 'up_to_date': 0, 'unknown': 0}
    assert payload['icon_red'] is False


def test_build_payload_agent_row_all_up_to_date():
    payload = build_payload([agent_row('prod'), agent_row('dev')])
    agent = payload['rows'][-1]
    assert agent['key'] == AGENT_COMPONENT
    assert agent['installed'] is True
    assert agent['status'] == 'up_to_date'
    assert agent['current'] == {'text': '最新（2个）'}
    assert agent['can_update'] is False
    assert agent['agent_summary']['total'] == 2
    assert agent['agent_summary']['up_to_date'] == 2


def test_build_payload_agent_row_counts_updates():
    rows = [agent_row('prod', status='update_available', latest_tag='2.8.0'),
            agent_row('dev', status='update_available', latest_tag='2.8.0'),
            agent_row('test')]
    payload = build_payload(rows)
    agent = payload['rows'][-1]
    assert agent['status'] == 'update_available'
    assert agent['current'] == {'text': '可更新 (2)'}
    assert agent['can_update'] is True
    assert agent['agent_summary']['update_available'] == 2
    assert payload['icon_red'] is True
    assert payload['summary']['update_available'] == 1  # 多个集群聚合为一行


def test_agent_row_latest_tag_is_highest_version():
    rows = [agent_row('prod', current_tag='2.7.0', latest_tag='2.7.0', latest_digest=D_A),
            agent_row('dev', current_tag='2.10.0', latest_tag='2.10.0', latest_digest=D_B)]
    agent = agent_row_json(rows)
    assert agent['latest']['tag'] == '2.10.0'
    assert agent['latest']['digest'] == HEX_B[:8]
    assert agent['latest']['full'] == D_B


def test_build_payload_exposes_local_env_and_checked_at(monkeypatch):
    monkeypatch.setattr(image_updates, '_local_env', 'prod')
    payload = build_payload([control_row('master', checked_at='2026-05-06T07:08:09+00:00')])
    assert payload['local_env'] == 'prod'
    assert payload['checked_at'] == '2026-05-06T07:08:09+00:00'


def test_build_payload_restores_local_agent_state_from_meta_row():
    meta = {'component': '__meta__', 'env': '', 'pod_name': 'prod',
            'running_status': 'running', 'running_detail': '运行中 1/1', 'checked_at': ''}
    payload = build_payload([meta, agent_row('prod')])
    assert payload['local_env'] == 'prod'
    assert payload['rows'][-1]['running_text'] == '运行中 1/1'

# ---------------------------------------------------------------------------
# control_json / agent_row_json
# ---------------------------------------------------------------------------
def test_control_json_shape_and_short_digest(monkeypatch):
    monkeypatch.setattr(image_updates, 'master_namespace', lambda: 'kubedoor')
    row = _row('master', '', installed=True, status='update_available',
               current_tag='2.7.0', current_digest=D_A, latest_tag='2.8.0', latest_digest=D_B,
               started_at='2026-01-02T03:04:05Z', running_status='running', running_detail='运行中 1/1')
    data = control_json(row, True)
    assert set(data) == {'key', 'component', 'label', 'group', 'always', 'installed',
                         'running_status', 'running_text', 'current', 'latest', 'status',
                         'message', 'can_update', 'workload'}
    assert data['key'] == 'master'
    assert data['label'] == 'kubedoor-master'
    assert data['group'] == 'control-plane'
    assert data['always'] is True
    assert data['running_status'] == 'running'
    assert data['running_text'] == '运行中 1/1'
    assert data['current'] == {'tag': '2.7.0', 'digest': HEX_A[:8], 'full': D_A,
                               'started_at': '2026-01-02T03:04:05Z'}
    assert data['latest'] == {'tag': '2.8.0', 'digest': HEX_B[:8], 'full': D_B}
    assert data['status'] == 'update_available'
    assert data['workload'] == {'kind': 'Deployment', 'namespace': 'kubedoor',
                                'name': 'kubedoor-master'}


def test_control_json_falls_back_to_component_name():
    data = control_json(_row('custom', ''), False)
    assert data['label'] == 'custom'
    assert data['workload']['name'] == 'custom'
    assert data['always'] is False


@pytest.mark.parametrize('installed,status,local_env,expected', [
    (True, 'update_available', 'prod', True),
    (True, 'update_available', '', False),
    (True, 'up_to_date', 'prod', False),
    (False, 'update_available', 'prod', False),
])
def test_control_json_can_update(monkeypatch, installed, status, local_env, expected):
    monkeypatch.setattr(image_updates, '_local_env', local_env)
    data = control_json(control_row('master', installed=installed, status=status), True)
    assert data['can_update'] is expected


def test_agent_row_json_shape_and_short_digest():
    rows = [agent_row('prod', status='update_available', latest_tag='2.8.0'),
            agent_row('dev', status='unknown', online=False)]
    data = agent_row_json(rows)
    assert set(data) == {'key', 'component', 'label', 'group', 'always', 'installed',
                         'running_status', 'running_text', 'current', 'latest', 'status',
                         'message', 'can_update', 'agent_summary'}
    assert data['component'] == AGENT_COMPONENT
    assert data['group'] == 'agent'
    assert data['always'] is True
    assert data['installed'] is True
    assert data['can_update'] is True
    assert data['current'] == {'text': '可更新 (1)'}
    assert data['agent_summary']['total'] == 2
    assert data['agent_summary']['update_available'] == 1
    assert data['agent_summary']['unknown'] == 1
    assert data['agent_summary']['offline'] == 1
    cluster = data['agent_summary']['clusters'][0]
    assert set(cluster) == {'env', 'online', 'status', 'current', 'latest', 'message'}
    assert cluster['env'] == 'prod'
    assert cluster['current']['digest'] == HEX_A[:8]
    assert cluster['current']['full'] == D_A
    assert cluster['latest']['digest'] == HEX_B[:8]
    assert cluster['latest']['full'] == D_B


def test_agent_row_json_without_clusters_is_not_installed():
    data = agent_row_json([])
    assert data['installed'] is False
    assert data['status'] == 'unknown'
    assert data['current'] == {'text': '未知'}
    assert data['latest'] == {'tag': '', 'digest': '', 'full': ''}
    assert data['can_update'] is False
    assert data['agent_summary'] == {'total': 0, 'update_available': 0, 'up_to_date': 0,
                                     'offline': 0, 'unknown': 0, 'clusters': []}


# ---------------------------------------------------------------------------
# inspect_agent
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_inspect_agent_reports_update_when_digest_differs():
    registry = FakeRegistry(result={'tag': '2.7.0', 'digest': D_B, 'equivalents': {D_B}})
    agent = FakeAgent(response={'data': [agent_pod(image_id=D_A)]})
    row = await inspect_agent(registry, 'prod', agent)
    assert row['component'] == AGENT_COMPONENT
    assert row['env'] == 'prod'
    assert row['installed'] is True
    assert row['online'] is True
    assert row['running_status'] == 'running'
    assert row['running_detail'] == '运行中 1/1'
    assert row['current_tag'] == '2.7.0'
    assert row['current_digest'] == D_A
    assert row['latest_tag'] == '2.7.0'
    assert row['latest_digest'] == D_B
    assert row['status'] == 'update_available'
    assert row['message'] == ''
    assert registry.calls == [(MASTER_IMAGE, 'prod')]
    assert agent.calls[0]['path'] == '/api/agent/pods'
    assert agent.calls[0]['query'] == {'namespaces': 'kubedoor', 'simple': 'true'}


@pytest.mark.asyncio
async def test_inspect_agent_up_to_date_when_digest_matches():
    registry = FakeRegistry(result={'tag': '2.7.0', 'digest': D_A, 'equivalents': {D_A}})
    row = await inspect_agent(registry, 'prod', FakeAgent(response={'data': [agent_pod()]}))
    assert row['status'] == 'up_to_date'
    assert row['latest_digest'] == D_A


@pytest.mark.asyncio
async def test_inspect_agent_offline_when_agent_call_fails():
    registry = FakeRegistry()
    agent = FakeAgent(error=RuntimeError('connection refused'))
    row = await inspect_agent(registry, 'prod', agent)
    assert row['online'] is False
    assert row['running_status'] == 'offline'
    assert row['running_detail'] == '离线'
    assert row['status'] == 'unknown'
    assert 'RuntimeError' in row['message']
    assert registry.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [{}, {'success': True}, {'data': None}, {'data': 'oops'}, None])
async def test_inspect_agent_unknown_when_response_format_is_wrong(response):
    row = await inspect_agent(FakeRegistry(), 'prod', FakeAgent(response=response))
    assert row['running_status'] == 'unknown'
    assert row['running_detail'] == '未知'
    assert row['status'] == 'unknown'
    assert row['message'] == 'Agent 返回格式不对'


@pytest.mark.asyncio
async def test_inspect_agent_not_installed_when_no_agent_pod():
    response = {'data': [{'name': 'kubedoor-master-7d9f8b6c5-abcde'}]}
    row = await inspect_agent(FakeRegistry(), 'prod', FakeAgent(response=response))
    assert row['running_status'] == 'not_installed'
    assert row['running_detail'] == '未找到 kubedoor-agent Pod'
    assert row['status'] == 'unknown'
    assert row['message'] == '集群里没有找到 kubedoor-agent Pod'


@pytest.mark.asyncio
async def test_inspect_agent_offline_when_agent_call_unavailable():
    row = await inspect_agent(FakeRegistry(), 'prod', None)
    assert row['running_status'] == 'offline'
    assert row['running_detail'] == '未知'
    assert row['message'] == 'Agent 调用不可用'


@pytest.mark.asyncio
async def test_inspect_agent_unknown_when_registry_fails():
    registry = FakeRegistry(error=image_updates.RegistryError('镜像仓库拒绝访问'))
    row = await inspect_agent(registry, 'prod', FakeAgent(response={'data': [agent_pod()]}))
    assert row['status'] == 'unknown'
    assert row['message'] == '镜像仓库拒绝访问'
    assert row['latest_tag'] == '2.7.0'
    assert row['latest_digest'] == ''
    assert row['running_status'] == 'running'


@pytest.mark.asyncio
async def test_inspect_agent_marks_not_ready_pod_as_error():
    pod = agent_pod(ready=False, status='Running')
    row = await inspect_agent(FakeRegistry(), 'prod', FakeAgent(response={'data': [pod]}))
    assert row['running_status'] == 'error'
    assert row['running_detail'] == '异常（Running）'


@pytest.mark.asyncio
async def test_inspect_agent_prefers_latest_ready_pod():
    old = agent_pod('kubedoor-agent-old', image_id=D_A, start_time='2026-01-01T00:00:00Z')
    new = agent_pod('kubedoor-agent-new', image_id=D_B, start_time='2026-01-02T00:00:00Z')
    newest_not_ready = agent_pod('kubedoor-agent-newest', image_id=D_A, ready=False,
                                 start_time='2026-01-03T00:00:00Z')
    registry = FakeRegistry(result={'tag': '2.7.0', 'digest': D_A, 'equivalents': {D_A}})
    agent = FakeAgent(response={'data': [old, new, newest_not_ready]})
    row = await inspect_agent(registry, 'prod', agent)
    assert row['pod_name'] == 'kubedoor-agent-new'
    assert row['current_digest'] == D_B
    assert row['running_status'] == 'running'


@pytest.mark.asyncio
async def test_inspect_agent_falls_back_to_latest_not_ready_pod():
    first = agent_pod('kubedoor-agent-first', ready=False, status='Running',
                      start_time='2026-01-01T00:00:00Z')
    last = agent_pod('kubedoor-agent-last', ready=False, status='CrashLoopBackOff',
                     start_time='2026-01-02T00:00:00Z')
    row = await inspect_agent(FakeRegistry(), 'prod', FakeAgent(response={'data': [first, last]}))
    assert row['pod_name'] == 'kubedoor-agent-last'
    assert row['running_status'] == 'error'
    assert row['running_detail'] == '异常（CrashLoopBackOff）'

# ---------------------------------------------------------------------------
# inspect_control_plane
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_inspect_control_plane_without_incluster_access(monkeypatch):
    monkeypatch.setattr(image_updates, 'incluster_available', lambda: False)
    rows, local_agent = await inspect_control_plane(FakeRegistry())
    assert local_agent is None
    assert [row['component'] for row in rows] == [key for key, _, _ in CONTROL_PLANE]
    for row in rows[:4]:
        assert row['installed'] is True
        assert row['running_status'] == 'unknown'
        assert row['status'] == 'unknown'
        assert row['message'] == '控制端没有集群内只读权限'
    for row in rows[4:]:
        assert row['installed'] is False
        assert row['running_status'] == 'not_installed'


@pytest.mark.asyncio
async def test_inspect_control_plane_reads_pods_and_deployments(monkeypatch):
    patch_incluster(monkeypatch, {'items': [raw_pod(image_id=MASTER_PULLABLE)]},
                    {'items': [deployment('kubedoor-master')]})
    registry = FakeRegistry(result={'tag': '2.7.0', 'digest': D_B, 'equivalents': {D_B}})
    rows, local_agent = await inspect_control_plane(registry)
    assert local_agent is None
    master = by_component(rows)['master']
    assert master['installed'] is True
    assert master['running_status'] == 'running'
    assert master['running_detail'] == '运行中 1/1'
    assert master['image'] == MASTER_IMAGE
    assert master['current_tag'] == '2.7.0'
    assert master['current_digest'] == D_A
    assert master['started_at'] == '2026-01-02T03:04:05Z'
    assert master['latest_tag'] == '2.7.0'
    assert master['latest_digest'] == D_B
    assert master['status'] == 'update_available'
    assert registry.calls == [(MASTER_IMAGE, '')]
    others = [row for row in rows if row['component'] != 'master']
    assert all(row['installed'] is False for row in others)


@pytest.mark.asyncio
async def test_inspect_control_plane_marks_missing_deployments_not_installed(monkeypatch):
    patch_incluster(monkeypatch, {'items': []}, {'items': []})
    rows, local_agent = await inspect_control_plane(FakeRegistry())
    assert local_agent is None
    assert len(rows) == len(CONTROL_PLANE)
    for row in rows:
        assert row['installed'] is False
        assert row['running_status'] == 'not_installed'
        assert row['running_detail'] == '未安装'
        assert row['status'] == 'unknown'
        assert row['message'] == '未安装'


@pytest.mark.asyncio
async def test_inspect_control_plane_reports_api_failure(monkeypatch):
    async def boom(path, timeout=15):
        raise RuntimeError('K8S API HTTP 403')

    monkeypatch.setattr(image_updates, 'incluster_available', lambda: True)
    monkeypatch.setattr(image_updates, 'incluster_get', boom)
    rows, local_agent = await inspect_control_plane(FakeRegistry())
    assert local_agent is None
    for row in rows[:4]:
        assert row['installed'] is True
        assert row['status'] == 'unknown'
        assert row['running_status'] == 'unknown'
        assert 'RuntimeError' in row['message']


@pytest.mark.asyncio
async def test_inspect_control_plane_detects_mixed_pod_digests(monkeypatch):
    pods = {'items': [raw_pod('kubedoor-master-aaa-1', image_id=D_A),
                      raw_pod('kubedoor-master-bbb-2', image_id=D_B)]}
    patch_incluster(monkeypatch, pods, {'items': [deployment('kubedoor-master', replicas=2)]})
    registry = FakeRegistry()
    rows, _ = await inspect_control_plane(registry)
    master = by_component(rows)['master']
    assert master['status'] == 'unknown'
    assert master['message'] == 'Pod 镜像不一致，可能在滚动更新'
    assert registry.calls == []


@pytest.mark.asyncio
async def test_inspect_control_plane_reports_registry_failure(monkeypatch):
    patch_incluster(monkeypatch, {'items': [raw_pod(image_id=D_A)]},
                    {'items': [deployment('kubedoor-master')]})
    registry = FakeRegistry(error=image_updates.RegistryError('镜像仓库拒绝访问（HTTP 401）'))
    rows, _ = await inspect_control_plane(registry)
    master = by_component(rows)['master']
    assert master['status'] == 'unknown'
    assert 'HTTP 401' in master['message']
    assert master['latest_tag'] == '2.7.0'
    assert master['latest_digest'] == ''


@pytest.mark.asyncio
async def test_inspect_control_plane_reports_missing_image(monkeypatch):
    patch_incluster(monkeypatch, {'items': []}, {'items': [deployment('kubedoor-master')]})
    registry = FakeRegistry()
    rows, _ = await inspect_control_plane(registry)
    master = by_component(rows)['master']
    assert master['installed'] is True
    assert master['running_status'] == 'not_running'
    assert master['running_detail'] == '未运行'
    assert master['image'] == ''
    assert master['status'] == 'unknown'
    assert master['message'] == '取不到镜像地址'
    assert registry.calls == []


@pytest.mark.asyncio
async def test_inspect_control_plane_returns_local_agent_pod(monkeypatch):
    agent = raw_pod('kubedoor-agent-7d9f8b6c5-abcde',
                    image='swr.cn-south-1.myhuaweicloud.com/starsl.cn/kubedoor-agent:2.7.0')
    patch_incluster(monkeypatch, {'items': [agent]}, {'items': []})
    _, local_agent = await inspect_control_plane(FakeRegistry())
    assert local_agent['name'] == 'kubedoor-agent-7d9f8b6c5-abcde'
    assert local_agent['workload'] == 'kubedoor-agent'


@pytest.mark.asyncio
async def test_inspect_control_plane_finds_agent_in_default_namespace(monkeypatch):
    agent = raw_pod('kubedoor-agent-7d9f8b6c5-abcde',
                    image='swr.cn-south-1.myhuaweicloud.com/starsl.cn/kubedoor-agent:2.7.0')
    calls = []

    async def fake_get(path, timeout=15):
        calls.append(path)
        return {'items': [agent]} if path == '/api/v1/namespaces/kubedoor/pods' else {'items': []}

    monkeypatch.setattr(image_updates, 'incluster_available', lambda: True)
    monkeypatch.setattr(image_updates, 'incluster_get', fake_get)
    monkeypatch.setattr(image_updates, 'master_namespace', lambda: 'kubedoor-custom')
    _, local_agent = await inspect_control_plane(FakeRegistry())
    assert local_agent['name'] == 'kubedoor-agent-7d9f8b6c5-abcde'
    assert '/api/v1/namespaces/kubedoor-custom/pods' in calls
    assert calls[-1] == '/api/v1/namespaces/kubedoor/pods'


@pytest.mark.asyncio
async def test_inspect_control_plane_uses_template_image_when_scaled_to_zero(monkeypatch):
    patch_incluster(monkeypatch, {'items': []},
                    {'items': [deployment('kubedoor-master', replicas=0, image='repo/master:2.7.0')]})
    rows, _ = await inspect_control_plane(FakeRegistry())
    master = by_component(rows)['master']
    assert master['installed'] is True
    assert master['running_status'] == 'not_running'
    assert master['running_detail'] == '已缩容到 0'
    assert master['image'] == 'repo/master:2.7.0'
    assert master['current_tag'] == '2.7.0'
    assert master['current_digest'] == ''
    assert master['status'] == 'unknown'


# ---------------------------------------------------------------------------
# save_rows / load_rows
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_save_rows_skips_empty_rows(monkeypatch):
    transaction = AsyncMock()
    monkeypatch.setattr(image_updates.db, 'pg_execute_transaction', transaction)
    await save_rows([])
    transaction.assert_not_awaited()


@pytest.mark.asyncio
async def test_save_rows_deletes_then_inserts_in_one_transaction(monkeypatch):
    transaction = AsyncMock()
    monkeypatch.setattr(image_updates.db, 'pg_execute_transaction', transaction)
    row = _row('master', '', installed=True, always=True, image='repo/master:1.0',
               current_tag='1.0', current_digest=D_A, started_at='2026-01-02T03:04:05Z',
               running_status='running', running_detail='运行中 1/1',
               latest_tag='1.0', latest_digest=D_B, status='up_to_date', message='',
               pod_name='kubedoor-master-xyz')
    await save_rows([row])
    statements = transaction.await_args.args[0]
    assert statements[0] == ('DELETE FROM image_update_status', ())
    sql, args = statements[1]
    assert 'INSERT INTO image_update_status' in sql
    assert args[:6] == ('master', '', 'repo/master:1.0', '1.0', D_A,
                        datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
    assert args[6:12] == ('running', '运行中 1/1', '1.0', D_B, 'up_to_date', '')
    assert args[12:16] == (True, True, True, 'kubedoor-master-xyz')
    assert args[16] == datetime.fromisoformat(row['checked_at'])


@pytest.mark.asyncio
async def test_load_rows_returns_plain_dicts(monkeypatch):
    fetch = AsyncMock(return_value=[{'component': 'master', 'env': ''}])
    monkeypatch.setattr(image_updates.db, 'pg_fetch', fetch)
    assert await load_rows() == [{'component': 'master', 'env': ''}]


@pytest.mark.asyncio
async def test_load_rows_returns_empty_on_database_failure(monkeypatch):
    fetch = AsyncMock(side_effect=RuntimeError('db down'))
    monkeypatch.setattr(image_updates.db, 'pg_fetch', fetch)
    assert await load_rows() == []