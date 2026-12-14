"""vmagent 抓取任务：配置校验、渲染、保存、下发状态和接口（vmagent_jobs/）。"""

import copy
from datetime import datetime, timezone

import pytest
import yaml
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from auth.principal import Principal
from vmagent_jobs import api as jobs_api
from vmagent_jobs import config
from vmagent_jobs.api import Service

ADMIN = Principal('kubedoor', 'admin', user_id=1)
READER = Principal('viewer', 'read', user_id=2)
URL = '/api/admin/vmagent-jobs'
UPDATED_AT = datetime(2026, 11, 15, 2, 0, tzinfo=timezone.utc)


class FakeStore:
    def __init__(self, value=None, updated_by='kubedoor'):
        self.row = None if value is None else {
            'value': copy.deepcopy(value), 'updated_by': updated_by, 'updated_at': UPDATED_AT}
        self.error = None
        self.writes = []  # [(value, updated_by)]

    def current_row(self):
        return None if self.row is None else {**self.row, 'value': copy.deepcopy(self.row['value'])}

    async def read(self):
        if self.error is not None:
            raise self.error
        return self.current_row()

    async def update(self, change, updated_by):
        if self.error is not None:
            raise self.error
        value = change(copy.deepcopy(self.row['value']) if self.row else {})
        if value is None:
            return self.current_row(), False
        self.writes.append((copy.deepcopy(value), updated_by))
        self.row = {'value': copy.deepcopy(value), 'updated_by': updated_by, 'updated_at': UPDATED_AT}
        return self.current_row(), True


class FakeRepo:
    def __init__(self, records=None):
        self.records = records or []

    async def list(self):
        return copy.deepcopy(self.records)


class FakeCallAgent:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    async def __call__(self, env, path, method='GET', body=None, timeout=30):
        self.calls.append({'env': env, 'path': path, 'method': method, 'body': copy.deepcopy(body),
                           'timeout': timeout})
        response = self.responses.get(env, {'success': True, 'data': {'status': 'applied', 'message': 'ok'}})
        if isinstance(response, Exception):
            raise response
        return copy.deepcopy(response)


CLIENTS = {'prod': {'online': True}, 'beta': {'online': False}}


def make_service(store=None, repo=None, clients=None, call_agent=None):
    return Service(clients if clients is not None else CLIENTS, call_agent=call_agent,
                   repo=repo or FakeRepo(), store=store or FakeStore())


def make_app(service=None, principal=ADMIN):
    who = {'principal': principal}

    @web.middleware
    async def inject(request, handler):
        request['principal'] = who['principal']
        return await handler(request)

    app = web.Application(middlewares=[inject])
    jobs_api.register_routes(app, CLIENTS, call_agent=None, service=service or make_service())
    return app, who


async def call(app, method, path, **kwargs):
    async with TestClient(TestServer(app)) as client:
        resp = await client.request(method, path, **kwargs)
        return resp, await resp.json()


# ---------------------------------------------------------------------------
# 配置校验 / 规范化
# ---------------------------------------------------------------------------
def test_normalize_dedents_uniform_indent_and_keeps_comments():
    text = ('  # 备注\n'
            '  - job_name: demo\n'
            '    static_configs:\n'
            '    - targets: ["a:1"]\n')
    normalized = config.normalize(text)
    assert normalized.startswith('# 备注\n- job_name: demo\n')
    assert '  static_configs:' in normalized
    assert config.parse_jobs(normalized)[0]['job_name'] == 'demo'


def test_normalize_keeps_flat_list_and_converts_mapping():
    text = '# 备注\n- job_name: demo\n  static_configs:\n  - targets: ["a:1"]\n'
    assert config.normalize(text) == text
    mapping = 'scrape_configs:\n- job_name: demo\n  static_configs:\n  - targets: ["a:1"]\n'
    normalized = config.normalize(mapping)
    assert normalized.startswith('- job_name: demo\n')
    assert config.parse_jobs(normalized)[0]['job_name'] == 'demo'


def test_canonical_dedents_old_stored_text():
    text = '  - job_name: old\n    static_configs:\n    - targets: ["a:1"]\n'
    assert config.canonical(text).startswith('- job_name: old\n')


def test_normalize_empty_returns_empty_string():
    assert config.normalize('') == ''
    assert config.normalize('   \n') == ''
    assert config.normalize('[]') == ''
    assert config.canonical('') == '[]\n'
    assert config.canonical('   ') == '[]\n'


@pytest.mark.parametrize('text, message', [
    ('global:\n  scrape_interval: 10s\n', '只能填 scrape_configs'),
    ('- job_name: a\n- job_name: a\n', '重复的 job_name'),
    ('- static_configs: []\n', '缺少 job_name'),
    ('- job_name: vmagent\n', '内置任务'),
    ('- job_name: "has space"\n', '无效'),
    ('- job_name: " padded "\n', '首尾不能有空格'),
    ('not a list\n', '必须是抓取任务列表'),
])
def test_normalize_rejects_bad_jobs(text, message):
    with pytest.raises(ValueError, match=message):
        config.normalize(text)


def test_normalize_rejects_non_string_and_oversize():
    with pytest.raises(ValueError, match='必须是字符串'):
        config.normalize(None)
    with pytest.raises(ValueError, match='不能超过'):
        config.normalize('- job_name: ' + 'x' * (config.MAX_JOBS_BYTES + 1))


def test_normalize_rejects_bad_yaml():
    with pytest.raises(ValueError, match='不是合法的 YAML'):
        config.normalize('- job_name: [\n')


def test_normalize_rejects_too_many_jobs():
    text = ''.join(f'- job_name: job{index}\n' for index in range(config.MAX_JOBS + 1))
    with pytest.raises(ValueError, match='不能超过'):
        config.normalize(text)


def test_validate_combined_rejects_duplicate_between_common_and_cluster():
    with pytest.raises(ValueError, match='同时出现在公共任务和集群 prod 的独立任务里'):
        config.validate_combined('- job_name: same\n', '- job_name: same\n', '集群 prod')
    config.validate_combined('- job_name: a\n', '- job_name: b\n', '集群 prod')


def test_render_configmap_and_digest():
    cm = config.render_configmap('', '- job_name: x\n')
    assert cm['kind'] == 'ConfigMap'
    assert cm['metadata'] == {'name': 'vmagent-jobs', 'namespace': 'kubedoor',
                              'labels': {'app': 'vmagent',
                                         'app.kubernetes.io/managed-by': 'kubedoor-installer',
                                         'kubedoor.io/managed-by': 'web-installer'}}
    assert cm['data'] == {'common.yml': '[]\n', 'cluster.yml': '- job_name: x\n'}
    assert config.digest('') == config.digest('   ')
    assert config.digest('- job_name: x\n') != config.digest('- job_name: y\n')


def test_state_ignores_bad_values_and_status():
    current = config.state({'value': {
        'common': '- job_name: x\n',
        'clusters': {'prod': '- job_name: p\n', 12: 'bad', 'bad': 3},
        'pushed': {'prod': {'common': config.digest('- job_name: x\n'),
                            'cluster': config.digest('- job_name: p\n'), 'at': 't', 'by': 'u'},
                   'bad': 'nope'},
    }})
    assert current['clusters'] == {'prod': '- job_name: p\n'}
    assert set(current['pushed']) == {'prod'}
    status = config.cluster_status(current, 'prod')
    assert status == {'common_synced': True, 'cluster_synced': True, 'builtin_synced': False,
                      'pushed_at': 't', 'pushed_by': 'u',
                      'builtin_pushed_at': None, 'builtin_pushed_by': None}
    assert config.cluster_status(current, 'beta')['common_synced'] is False
    # 传了内置任务的摘要，且和最近一次下发的一致
    current['pushed']['prod']['builtin'] = 'builtin-digest'
    assert config.cluster_status(current, 'prod', 'builtin-digest')['builtin_synced'] is True
    assert config.cluster_status(current, 'prod', 'other')['builtin_synced'] is False


# ---------------------------------------------------------------------------
# 保存 / 查看
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_save_common_and_view_lists_clusters_with_status():
    store = FakeStore()
    service = make_service(store=store, repo=FakeRepo([{
        'env': 'prod', 'status': 'succeeded',
        'payload': {'options': {'mode': 'full', 'vmagent': 'install'}}}]))
    await service.save_common('- job_name: shared\n', 'admin')
    await service.save_cluster('prod', '- job_name: only-prod\n', 'admin')
    data = await service.view()
    assert data['common'] == '- job_name: shared\n'
    assert data['updated_by'] == 'admin'
    rows = {item['env']: item for item in data['clusters']}
    assert rows['prod']['vmagent'] == 'install' and rows['prod']['online'] is True
    assert rows['prod']['yaml'] == '- job_name: only-prod\n' and rows['prod']['has_config'] is True
    assert rows['beta']['vmagent'] == 'unknown' and rows['beta']['online'] is False
    assert rows['prod']['common_synced'] is False and rows['prod']['cluster_synced'] is False
    assert len(store.writes) == 2


@pytest.mark.asyncio
async def test_save_common_rejects_conflict_with_existing_cluster():
    store = FakeStore({'common': '- job_name: old\n', 'clusters': {'prod': '- job_name: prod\n'}})
    service = make_service(store=store)
    with pytest.raises(ValueError, match='同时出现在公共任务和集群 prod'):
        await service.save_common('- job_name: prod\n', 'admin')
    assert not store.writes


@pytest.mark.asyncio
async def test_save_cluster_rejects_conflict_with_common():
    store = FakeStore({'common': '- job_name: shared\n', 'clusters': {}})
    service = make_service(store=store)
    with pytest.raises(ValueError, match='同时出现在公共任务和集群 prod'):
        await service.save_cluster('prod', '- job_name: shared\n', 'admin')
    assert not store.writes


@pytest.mark.asyncio
async def test_delete_cluster_removes_only_that_cluster():
    store = FakeStore({'common': '', 'clusters': {'prod': '- job_name: p\n', 'beta': '- job_name: b\n'}})
    service = make_service(store=store)
    await service.save_cluster('prod', None, 'admin')
    assert store.row['value']['clusters'] == {'beta': '- job_name: b\n'}


# ---------------------------------------------------------------------------
# 下发
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_push_common_targets_all_clusters_and_records_status():
    store = FakeStore({'common': '- job_name: shared\n', 'clusters': {'prod': '- job_name: p\n'}})
    agent = FakeCallAgent({'beta': {'success': True, 'data': {'status': 'skipped', 'message': 'vmagent 未安装'}}})
    service = make_service(store=store, call_agent=agent)
    result = await service.push('common', None, None, 'admin')
    assert [(item['env'], item['status']) for item in result['results']] == [('prod', 'success'), ('beta', 'error')]
    assert result == {'results': result['results'], 'ok': 1, 'skipped': 0, 'failed': 1}
    # 只有成功的集群记录下发摘要
    assert set(store.row['value']['pushed']) == {'prod'}
    assert store.row['value']['pushed']['prod']['common'] == config.digest('- job_name: shared\n')
    assert store.row['value']['pushed']['prod']['cluster'] == config.digest('- job_name: p\n')
    # prod 收到的 ConfigMap 带上公共任务和它自己的独立任务
    assert 'scrape_yml' not in agent.calls[0]['body']
    body = agent.calls[0]['body']['configmap']
    assert body['metadata']['name'] == 'vmagent-jobs'
    assert body['data'] == {'common.yml': '- job_name: shared\n', 'cluster.yml': '- job_name: p\n'}
    data = await service.view()
    rows = {item['env']: item for item in data['clusters']}
    assert rows['prod']['common_synced'] is True and rows['prod']['cluster_synced'] is True


@pytest.mark.asyncio
async def test_push_common_default_skips_clusters_that_reuse_vmagent():
    clients = {'prod': {'online': True}, 'legacy': {'online': True}}
    repo = FakeRepo([
        {'env': 'prod', 'status': 'succeeded',
         'payload': {'options': {'mode': 'full', 'vmagent': 'install'}}},
        {'env': 'legacy', 'status': 'succeeded',
         'payload': {'options': {'mode': 'agent', 'vmagent': 'reuse'}}},
    ])
    agent = FakeCallAgent()
    service = Service(clients, call_agent=agent, repo=repo, store=FakeStore())
    result = await service.push('common', None, None, 'admin')
    assert [item['env'] for item in result['results']] == ['prod']
    assert len(agent.calls) == 1 and agent.calls[0]['env'] == 'prod'


@pytest.mark.asyncio
async def test_push_common_accepts_selected_envs_and_dedupes():
    store = FakeStore()
    agent = FakeCallAgent()
    service = make_service(store=store, call_agent=agent)
    result = await service.push('common', ['prod', 'prod', 'beta'], None, 'admin')
    assert [item['env'] for item in result['results']] == ['prod', 'beta']
    assert result['failed'] == 1  # beta 离线
    assert len(agent.calls) == 1 and agent.calls[0]['env'] == 'prod'


@pytest.mark.asyncio
async def test_push_cluster_sends_common_and_cluster_config():
    store = FakeStore({'common': '- job_name: shared\n', 'clusters': {'prod': '- job_name: p\n'}})
    agent = FakeCallAgent()
    service = make_service(store=store, call_agent=agent)
    result = await service.push('cluster', None, 'prod', 'admin')
    assert result['ok'] == 1 and result['results'][0]['status'] == 'success'
    assert agent.calls[0]['body']['configmap']['data']['cluster.yml'] == '- job_name: p\n'
    assert agent.calls[0]['timeout'] == jobs_api.AGENT_TIMEOUT


@pytest.mark.asyncio
async def test_push_cluster_accepts_batch_envs():
    store = FakeStore({'common': '- job_name: shared\n', 'clusters': {'prod': '- job_name: p\n'}})
    agent = FakeCallAgent()
    service = make_service(store=store, call_agent=agent)
    result = await service.push('cluster', ['prod'], None, 'admin')
    assert result['ok'] == 1
    assert agent.calls[0]['body']['configmap']['data']['cluster.yml'] == '- job_name: p\n'
    assert 'scrape_yml' not in agent.calls[0]['body']


@pytest.mark.asyncio
async def test_view_includes_builtin_jobs_read_only():
    service = make_service()
    data = await service.view()
    jobs = yaml.safe_load(data['builtin'])
    assert [job['job_name'] for job in jobs] == [
        'vmagent', 'k8s-node-exporter', 'k8s-kubelet', 'k8s-cadvisor', 'kube-state-metrics', 'k8s-pods-jvm']


@pytest.mark.asyncio
async def test_builtin_push_renders_scrape_and_records_status():
    store = FakeStore({'common': '- job_name: shared\n', 'clusters': {'prod': '- job_name: p\n'}})
    agent = FakeCallAgent()
    service = make_service(store=store, call_agent=agent)
    result = await service.push('builtin', ['prod'], None, 'admin')
    assert result['ok'] == 1
    body = agent.calls[0]['body']
    scrape = yaml.safe_load(body['scrape_yml'])
    assert scrape['global']['external_labels'] == {'origin_prometheus': 'prod'}
    assert scrape['scrape_config_files'] == ['/config/jobs/*.yml']
    assert {job['job_name'] for job in scrape['scrape_configs']} == {
        'vmagent', 'k8s-node-exporter', 'k8s-kubelet', 'k8s-cadvisor', 'kube-state-metrics', 'k8s-pods-jvm'}
    ksm = next(job for job in scrape['scrape_configs'] if job['job_name'] == 'kube-state-metrics')
    assert ksm['kubernetes_sd_configs'] == [
        {'role': 'service', 'namespaces': {'names': ['kubedoor']}}]
    # 同时写入当前保存的公共 / 独立任务
    assert body['configmap']['data'] == {'common.yml': '- job_name: shared\n', 'cluster.yml': '- job_name: p\n'}
    entry = store.row['value']['pushed']['prod']
    assert entry['builtin'] == config.digest_text(body['scrape_yml'])
    assert entry['builtin_by'] == 'admin' and entry['builtin_at']
    data = await service.view()
    rows = {item['env']: item for item in data['clusters']}
    assert rows['prod']['builtin_synced'] is True
    assert rows['prod']['builtin_pushed_by'] == 'admin'


@pytest.mark.asyncio
async def test_common_push_preserves_builtin_status():
    store = FakeStore({'common': '- job_name: shared\n', 'clusters': {'prod': '- job_name: p\n'}})
    agent = FakeCallAgent()
    service = make_service(store=store, call_agent=agent)
    await service.push('builtin', ['prod'], None, 'admin')
    builtin = store.row['value']['pushed']['prod']['builtin']
    await service.push('common', ['prod'], None, 'other')
    entry = store.row['value']['pushed']['prod']
    assert entry['builtin'] == builtin and entry['builtin_by'] == 'admin'
    assert entry['by'] == 'other'


@pytest.mark.asyncio
async def test_push_reports_agent_errors_and_skips():
    store = FakeStore()
    agent = FakeCallAgent({
        'prod': {'success': False, 'error': '写入失败'},
        'beta': {'success': True, 'data': {'status': 'skipped', 'message': 'vmagent 未安装'}},
    })
    # beta 在 clients 里是离线的，先把状态改成在线才能走到 Agent
    clients = {'prod': {'online': True}, 'beta': {'online': True}}
    service = Service(clients, call_agent=agent, repo=FakeRepo(), store=store)
    result = await service.push('common', ['prod', 'beta'], None, 'admin')
    assert [(item['env'], item['status'], item['message']) for item in result['results']] == [
        ('prod', 'error', '写入失败'), ('beta', 'skipped', 'vmagent 未安装')]
    assert result['ok'] == 0 and result['skipped'] == 1 and result['failed'] == 1
    assert store.row is None  # 没有成功的，不写下发状态


@pytest.mark.asyncio
async def test_push_reports_old_agent_without_the_endpoint():
    agent = FakeCallAgent({'prod': {'success': False, 'status': 404, 'message': 'Not Found'}})
    service = make_service(store=FakeStore(), call_agent=agent)
    result = await service.push('common', ['prod'], None, 'admin')
    assert result['results'][0]['status'] == 'error'
    assert result['results'][0]['message'] == 'Agent 版本太旧，不支持采集任务下发，请先升级 Agent'


@pytest.mark.asyncio
async def test_push_rejects_bad_scope_env_and_empty_targets():
    service = make_service()
    with pytest.raises(ValueError, match='scope'):
        await service.push('all', None, None, 'admin')
    with pytest.raises(ValueError, match='请选择'):
        await service.push('cluster', None, '', 'admin')
    with pytest.raises(ValueError, match='集群标识'):
        await service.push('cluster', None, 'bad env!', 'admin')
    with pytest.raises(ValueError, match='没有可下发'):
        await service.push('common', [], None, 'admin')
    with pytest.raises(ValueError, match='没有可下发'):
        await service.push('builtin', [], None, 'admin')


@pytest.mark.asyncio
async def test_push_validates_combined_config_before_calling_agent():
    store = FakeStore({'common': '- job_name: same\n', 'clusters': {'prod': '- job_name: same\n'}})
    agent = FakeCallAgent()
    service = make_service(store=store, call_agent=agent)
    with pytest.raises(ValueError, match='同时出现在公共任务和集群 prod'):
        await service.push('common', ['prod'], None, 'admin')
    assert not agent.calls


# ---------------------------------------------------------------------------
# 接口
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_api_get_put_delete_and_push(monkeypatch):
    records = []
    monkeypatch.setattr(jobs_api.audit, 'record_bg',
                        lambda username, action, **kwargs: records.append({'username': username, 'action': action,
                                                                           **kwargs}))
    store = FakeStore()
    agent = FakeCallAgent()
    service = make_service(store=store, call_agent=agent)
    app, _ = make_app(service=service)
    resp, data = await call(app, 'GET', URL)
    assert resp.status == 200 and data['success'] is True
    assert data['data']['common'] == '' and data['data']['updated_by'] is None

    resp, data = await call(app, 'PUT', URL + '/common', json={'yaml': '- job_name: shared\n'})
    assert resp.status == 200 and data['data']['common'] == '- job_name: shared\n'
    resp, data = await call(app, 'PUT', URL + '/clusters/prod', json={'yaml': '- job_name: p\n'})
    assert resp.status == 200
    assert {item['env']: item['yaml'] for item in data['data']['clusters']}['prod'] == '- job_name: p\n'

    resp, data = await call(app, 'POST', URL + '/push', json={'scope': 'cluster', 'env': 'prod'})
    assert resp.status == 200 and data['data']['ok'] == 1
    assert agent.calls[0]['body']['configmap']['data']['cluster.yml'] == '- job_name: p\n'

    resp, data = await call(app, 'DELETE', URL + '/clusters/prod')
    assert resp.status == 200
    assert all(item['env'] != 'prod' or not item['has_config'] for item in data['data']['clusters'])
    assert records[-1]['action'] == 'vmagent_jobs.delete' and records[-1]['env'] == 'prod'


@pytest.mark.asyncio
async def test_api_rejects_invalid_yaml_and_non_admin():
    service = make_service()
    app, _ = make_app(service=service)
    resp, data = await call(app, 'PUT', URL + '/common', json={'yaml': '- job_name: vmagent\n'})
    assert resp.status == 422 and data['code'] == 'invalid_config'
    assert '内置任务' in data['message']

    app, _ = make_app(service=service, principal=READER)
    resp, data = await call(app, 'GET', URL)
    assert resp.status == 403 and data['success'] is False


@pytest.mark.asyncio
async def test_api_reports_database_error_as_503():
    store = FakeStore()
    store.error = RuntimeError('db down')
    app, _ = make_app(service=make_service(store=store))
    resp, data = await call(app, 'GET', URL)
    assert resp.status == 503 and data['code'] == 'db_unavailable'


@pytest.mark.asyncio
async def test_api_rejects_bad_body():
    app, _ = make_app()
    resp, data = await call(app, 'PUT', URL + '/common', json={'yaml': 12})
    assert resp.status == 422 and 'yaml' in data['message']
    resp, data = await call(app, 'POST', URL + '/push', json={'scope': 'cluster'})
    assert resp.status == 422 and '请选择' in data['message']
