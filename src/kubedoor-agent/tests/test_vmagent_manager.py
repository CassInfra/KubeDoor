"""vmagent_manager：下发 vmagent-jobs ConfigMap，补挂载 / 自动加载参数，缺 vmagent 时跳过。"""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from kubernetes_asyncio.client.exceptions import ApiException

AGENT_ROOT = Path(__file__).resolve().parents[1]


def load():
    spec = importlib.util.spec_from_file_location('agent_test_vmagent_manager',
                                                  AGENT_ROOT / 'res_manager' / 'vmagent_manager.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


vm = load()


class FakeRequest:
    def __init__(self, body):
        self._body = body

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def body(resp):
    import json
    return json.loads(resp.body)


def configmap(common='- job_name: extra\n', cluster='- job_name: only\n'):
    return {'apiVersion': 'v1', 'kind': 'ConfigMap',
            'metadata': {'name': 'vmagent-jobs', 'namespace': 'kubedoor'},
            'data': {'common.yml': common, 'cluster.yml': cluster}}


def deployment(*, volume=False, mount=False, check_arg=False, container='vmagent'):
    volumes = [{'name': 'config', 'configMap': {'name': 'vmagent-config'}}]
    if volume:
        volumes.append({'name': 'vmagent-jobs', 'configMap': {'name': 'vmagent-jobs'}})
    mounts = [{'name': 'config', 'mountPath': '/config'}]
    if mount:
        mounts.append({'name': 'vmagent-jobs', 'mountPath': '/config/jobs', 'readOnly': True})
    args = ['-promscrape.config=/config/scrape.yml']
    if check_arg:
        args.append('-promscrape.configCheckInterval=30s')
    return {'apiVersion': 'apps/v1', 'kind': 'Deployment',
            'metadata': {'name': 'vmagent', 'namespace': 'kubedoor'},
            'spec': {'template': {'metadata': {}, 'spec': {
                'volumes': volumes,
                'containers': [{'name': container, 'args': args, 'volumeMounts': mounts}]}}}}


def apis(*, deploy=None, missing_deploy=False, config=None, missing_config=False, existing_jobs=None):
    v1 = SimpleNamespace()
    core = SimpleNamespace()
    if missing_deploy:
        v1.read_namespaced_deployment = AsyncMock(side_effect=ApiException(status=404, reason='Not Found'))
    else:
        v1.read_namespaced_deployment = AsyncMock(return_value=deploy if deploy is not None else deployment())
    v1.patch_namespaced_deployment = AsyncMock(return_value={})

    async def read_configmap(name, namespace):
        if name == 'vmagent-jobs':
            if existing_jobs is not None:
                return existing_jobs
            raise ApiException(status=404, reason='Not Found')
        if missing_config:
            raise ApiException(status=404, reason='Not Found')
        return config if config is not None else {
            'data': {'scrape.yml': 'global:\n  scrape_interval: 30s\nscrape_configs:\n- job_name: vmagent\n'}}

    core.read_namespaced_config_map = AsyncMock(side_effect=read_configmap)
    core.create_namespaced_config_map = AsyncMock(return_value={})
    core.patch_namespaced_config_map = AsyncMock(return_value={})
    return v1, core


def test_deployment_patch_adds_volume_mount_and_arg():
    patch = vm._deployment_patch(deployment())
    spec = patch['spec']['template']['spec']
    assert spec['volumes'] == [{'name': 'vmagent-jobs', 'configMap': {'name': 'vmagent-jobs'}}]
    container = spec['containers'][0]
    assert container['name'] == 'vmagent'
    assert container['volumeMounts'] == [{'name': 'vmagent-jobs', 'mountPath': '/config/jobs', 'readOnly': True}]
    assert container['args'] == ['-promscrape.config=/config/scrape.yml', '-promscrape.configCheckInterval=30s']


def test_deployment_patch_adds_config_arg_when_missing():
    deploy = deployment()
    deploy['spec']['template']['spec']['containers'][0]['args'] = []
    patch = vm._deployment_patch(deploy)
    assert patch['spec']['template']['spec']['containers'][0]['args'] == [
        '-promscrape.config=/config/scrape.yml', '-promscrape.configCheckInterval=30s']


def test_deployment_patch_is_none_when_already_configured():
    assert vm._deployment_patch(deployment(volume=True, mount=True, check_arg=True)) is None


def test_deployment_patch_overwrites_same_name_volume_with_other_source():
    deploy = deployment()
    deploy['spec']['template']['spec']['volumes'].append(
        {'name': 'vmagent-jobs', 'emptyDir': {}})
    patch = vm._deployment_patch(deploy)
    spec = patch['spec']['template']['spec']
    volume = spec['volumes'][0]
    assert volume['name'] == 'vmagent-jobs'
    assert volume['configMap'] == {'name': 'vmagent-jobs', 'items': None, 'defaultMode': None,
                                   'optional': None}
    assert volume['emptyDir'] is None and volume['secret'] is None
    assert spec['containers'][0]['volumeMounts'] == [
        {'name': 'vmagent-jobs', 'mountPath': '/config/jobs', 'readOnly': True}]


def test_deployment_patch_overwrites_conflicting_volume_and_clears_subpath():
    deploy = deployment(mount=True)
    deploy['spec']['template']['spec']['volumes'].append(
        {'name': 'vmagent-jobs', 'emptyDir': {}})
    deploy['spec']['template']['spec']['containers'][0]['volumeMounts'][-1]['subPath'] = 'jobs'
    patch = vm._deployment_patch(deploy)
    mount = patch['spec']['template']['spec']['containers'][0]['volumeMounts'][0]
    assert mount == {'name': 'vmagent-jobs', 'mountPath': '/config/jobs', 'readOnly': True,
                     'subPath': None}


def test_deployment_patch_replaces_mount_at_same_path():
    deploy = deployment()
    deploy['spec']['template']['spec']['containers'][0]['volumeMounts'].append(
        {'name': 'other', 'mountPath': '/config/jobs'})
    patch = vm._deployment_patch(deploy)
    assert patch['spec']['template']['spec']['containers'][0]['volumeMounts'] == [
        {'name': 'vmagent-jobs', 'mountPath': '/config/jobs', 'readOnly': True}]


def test_scrape_patch_adds_config_files_and_keeps_existing():
    patch = vm._scrape_patch({'data': {'scrape.yml': 'global:\n  scrape_interval: 30s\nscrape_configs: []\n'}})
    import yaml
    scrape = yaml.safe_load(patch['data']['scrape.yml'])
    assert scrape['scrape_config_files'] == ['/config/jobs/*.yml']
    assert scrape['scrape_configs'] == []


def test_scrape_patch_is_none_when_already_there():
    assert vm._scrape_patch({'data': {'scrape.yml': 'scrape_config_files:\n- /config/jobs/*.yml\n'}}) is None


def test_scrape_patch_rejects_broken_yaml():
    with pytest.raises(vm.JobsError, match='不是合法的 YAML'):
        vm._scrape_patch({'data': {'scrape.yml': 'global: [\n'}})


@pytest.mark.asyncio
async def test_skips_when_vmagent_not_installed():
    v1, core = apis(missing_deploy=True)
    response = await vm.apply_jobs(v1, core, FakeRequest({'configmap': configmap()}))
    assert response.status == 200
    data = body(response)
    assert data['success'] is True and data['data']['status'] == 'skipped'
    core.create_namespaced_config_map.assert_not_awaited()
    core.patch_namespaced_config_map.assert_not_awaited()
    v1.patch_namespaced_deployment.assert_not_awaited()


@pytest.mark.asyncio
async def test_old_install_is_upgraded_and_restarted():
    v1, core = apis(deploy=deployment())
    response = await vm.apply_jobs(v1, core, FakeRequest({'configmap': configmap()}))
    assert response.status == 200, body(response)
    data = body(response)
    assert data['data'] == {'status': 'applied', 'namespace': 'kubedoor', 'configmap': 'created',
                            'scrape_updated': True, 'restarted': True,
                            'message': '已写入集群并重启 vmagent'}
    core.create_namespaced_config_map.assert_awaited_once()
    # 补上 scrape_config_files，再补挂载 / 参数并重启
    assert core.patch_namespaced_config_map.await_count == 1
    patch = core.patch_namespaced_config_map.await_args.kwargs['body']
    assert '/config/jobs/*.yml' in patch['data']['scrape.yml']
    deploy_patch = v1.patch_namespaced_deployment.await_args.kwargs['body']
    assert deploy_patch['spec']['template']['metadata']['annotations']['kubectl.kubernetes.io/restartedAt']
    assert deploy_patch['spec']['template']['spec']['volumes'][0]['name'] == 'vmagent-jobs'


@pytest.mark.asyncio
async def test_conflicting_volume_is_auto_fixed_and_restarted():
    deploy = deployment()
    deploy['spec']['template']['spec']['volumes'].append(
        {'name': 'vmagent-jobs', 'emptyDir': {}})
    v1, core = apis(deploy=deploy)
    response = await vm.apply_jobs(v1, core, FakeRequest({'configmap': configmap()}))
    assert response.status == 200, body(response)
    data = body(response)['data']
    assert data['restarted'] is True and '已覆盖同名卷 vmagent-jobs' in data['message']
    patch = v1.patch_namespaced_deployment.await_args.kwargs['body']
    volume = patch['spec']['template']['spec']['volumes'][0]
    assert volume['name'] == 'vmagent-jobs' and volume['configMap']['name'] == 'vmagent-jobs'
    assert volume['emptyDir'] is None
    mount = patch['spec']['template']['spec']['containers'][0]['volumeMounts'][0]
    assert mount['name'] == 'vmagent-jobs' and mount['mountPath'] == '/config/jobs'


@pytest.mark.asyncio
async def test_new_install_only_updates_configmap_without_restart():
    v1, core = apis(deploy=deployment(volume=True, mount=True, check_arg=True), config={
        'data': {'scrape.yml': 'scrape_config_files:\n- /config/jobs/*.yml\nscrape_configs: []\n'}},
        existing_jobs={'data': {'common.yml': '[]\n', 'cluster.yml': '[]\n'}})
    response = await vm.apply_jobs(v1, core, FakeRequest({'configmap': configmap()}))
    assert response.status == 200, body(response)
    data = body(response)
    assert data['data']['restarted'] is False and data['data']['configmap'] == 'updated'
    core.create_namespaced_config_map.assert_not_awaited()
    core.patch_namespaced_config_map.assert_awaited_once()  # 只更新 vmagent-jobs
    v1.patch_namespaced_deployment.assert_not_awaited()


@pytest.mark.asyncio
async def test_updating_configmap_removes_stale_keys():
    v1, core = apis(existing_jobs={
        'data': {'common.yml': '[]\n', 'cluster.yml': '[]\n', 'stale.yml': '- job_name: old\n'}})
    response = await vm.apply_jobs(v1, core, FakeRequest({'configmap': configmap()}))
    assert response.status == 200, body(response)
    patches = [call.kwargs['body'] for call in core.patch_namespaced_config_map.await_args_list
               if call.kwargs['name'] == 'vmagent-jobs']
    assert len(patches) == 1
    assert patches[0]['data']['stale.yml'] is None
    assert patches[0]['data']['common.yml'] == '- job_name: extra\n'


@pytest.mark.asyncio
async def test_scrape_yml_replaces_vmagent_config_and_adds_config_files():
    v1, core = apis(deploy=deployment(volume=True, mount=True, check_arg=True), config={
        'data': {'scrape.yml': 'global:\n  scrape_interval: 30s\n', 'relabel.yml': '[]\n'}})
    response = await vm.apply_jobs(v1, core, FakeRequest({
        'configmap': configmap(),
        'scrape_yml': 'global:\n  scrape_interval: 30s\nscrape_configs:\n- job_name: vmagent\n'}))
    assert response.status == 200, body(response)
    assert body(response)['data']['scrape_updated'] is True
    patches = [call.kwargs['body'] for call in core.patch_namespaced_config_map.await_args_list
               if call.kwargs['name'] == 'vmagent-config']
    assert len(patches) == 1
    scrape = yaml.safe_load(patches[0]['data']['scrape.yml'])
    assert scrape['scrape_config_files'] == ['/config/jobs/*.yml']
    assert scrape['scrape_configs'][0]['job_name'] == 'vmagent'
    # 只改 scrape.yml，relabel.yml 等其它键不动
    assert set(patches[0]['data']) == {'scrape.yml'}


@pytest.mark.asyncio
async def test_invalid_scrape_yml_is_rejected():
    v1, core = apis()
    response = await vm.apply_jobs(v1, core, FakeRequest({
        'configmap': configmap(), 'scrape_yml': '- not an object\n'}))
    assert response.status == 422
    assert 'scrape_yml 必须是对象' in body(response)['error']


@pytest.mark.asyncio
async def test_invalid_body_is_rejected_without_writing():
    v1, core = apis()
    response = await vm.apply_jobs(v1, core, FakeRequest({'configmap': {'kind': 'Secret'}}))
    assert response.status == 422
    core.create_namespaced_config_map.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_job_name_across_files_is_rejected():
    v1, core = apis()
    response = await vm.apply_jobs(v1, core, FakeRequest({
        'configmap': configmap(common='- job_name: same\n', cluster='- job_name: same\n')}))
    assert response.status == 422
    assert '重复的 job_name' in body(response)['error']


@pytest.mark.asyncio
async def test_missing_vmagent_config_returns_409():
    v1, core = apis(missing_config=True)
    response = await vm.apply_jobs(v1, core, FakeRequest({'configmap': configmap()}))
    assert response.status == 409
    assert 'vmagent-config' in body(response)['error']
