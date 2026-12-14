"""Agent 管理页「清理重复组件」：dedupe.py 的规则（纯函数）+ 用假集群跑检查 / 执行（两种范围、各项保护、
uid 前置条件、ConfigMap 备份、改抓 kube-state-metrics、更新安装选项）。

复用 test_agent_repair 的夹具：已接入的集群 production，AI Kubeconfig 由本地 aiohttp 服务模拟。
"""

import copy
from datetime import timedelta

import pytest
import yaml
from aiohttp import web
from aiohttp.test_utils import TestServer

from agent_install import dedupe
from agent_install.kubernetes import InstallError
from test_agent_installations import environment, module, settings  # noqa: F401
from test_agent_repair import ENV, FakeAI, RepairCluster, repairing  # noqa: F401

KINDS = {'deployments': 'Deployment', 'daemonsets': 'DaemonSet', 'statefulsets': 'StatefulSet', 'services': 'Service',
         'configmaps': 'ConfigMap', 'serviceaccounts': 'ServiceAccount', 'pods': 'Pod', 'cronjobs': 'CronJob',
         'nodes': 'Node'}
VERSIONS = {'Deployment': 'apps/v1', 'DaemonSet': 'apps/v1', 'StatefulSet': 'apps/v1', 'CronJob': 'batch/v1'}
INSTALLER = {'app.kubernetes.io/managed-by': 'kubedoor-installer'}


# ---------------------------------------------------------------- 造对象

def workload(kind, namespace, name, labels=None, ready=True, spec=None, metadata=None):
    labels = labels or {'app': name}
    pod = {'containers': [{'name': name, 'image': f'{name}:latest'}], **(spec or {})}
    body = {'apiVersion': 'apps/v1', 'kind': kind,
            'metadata': {'name': name, 'namespace': namespace, 'uid': f'uid-{namespace}-{kind}-{name}', **(metadata or {})},
            'spec': {'selector': {'matchLabels': labels}, 'template': {'metadata': {'labels': dict(labels)}, 'spec': pod}}}
    if kind == 'DaemonSet':
        body['status'] = {'desiredNumberScheduled': 2, 'numberReady': 2 if ready else 0}
    else:
        body['spec']['replicas'] = 1
        body['status'] = {'readyReplicas': 1 if ready else 0}
    return body


def config_volume(*names):
    return {'volumes': [{'name': name, 'configMap': {'name': name}} for name in names]}


def node_exporter_spec():
    return {'hostNetwork': True, 'containers': [{'name': 'node-exporter', 'ports': [{'containerPort': 9100}]}]}


def make_service(namespace, name, selector, labels=None, port=8080):
    return {'apiVersion': 'v1', 'kind': 'Service',
            'metadata': {'name': name, 'namespace': namespace, 'uid': f'uid-{namespace}-svc-{name}', 'labels': labels or {}},
            'spec': {'selector': selector, 'ports': [{'port': port}]}}


def found_of(*workloads):
    return dedupe.locate(copy.deepcopy(list(workloads)))


# ---------------------------------------------------------------- 纯函数

def test_component_of_recognizes_workload_names():
    assert dedupe.component_of('kubedoor-agent') == 'kubedoor-agent'
    assert dedupe.component_of('vmagent-vmagent') == 'vmagent'
    assert dedupe.component_of('prometheus-node-exporter') == 'node-exporter'
    assert dedupe.component_of('prometheus-kube-state-metrics') == 'kube-state-metrics'
    assert dedupe.component_of('prometheus-k8s') == 'prometheus'
    assert dedupe.component_of('prometheus-operator') is None and dedupe.component_of('nginx') is None


def test_ready_and_managed_by():
    assert dedupe.ready(workload('Deployment', 'a', 'x'))
    assert not dedupe.ready(workload('Deployment', 'a', 'x', ready=False))
    zero = workload('Deployment', 'a', 'x')
    zero['spec']['replicas'] = 0
    assert not dedupe.ready(zero)
    assert dedupe.ready(workload('DaemonSet', 'a', 'x')) and not dedupe.ready(workload('DaemonSet', 'a', 'x', ready=False))
    plain = workload('Deployment', 'a', 'x')
    assert dedupe.managed_by(plain) == (None, '')
    owned = workload('Deployment', 'a', 'x', metadata={'ownerReferences': [{'kind': 'VMAgent', 'name': 'main'}]})
    assert dedupe.managed_by(owned) == ('operator', 'VMAgent/main')
    argo = workload('Deployment', 'a', 'x', metadata={'annotations': {'argocd.argoproj.io/tracking-id': 'mon:apps/Deployment:a/x'}})
    assert dedupe.managed_by(argo)[0] == 'argocd'
    flux = workload('Deployment', 'a', 'x', metadata={'labels': {'kustomize.toolkit.fluxcd.io/name': 'mon'}})
    assert dedupe.managed_by(flux) == ('flux', 'mon')
    helm = workload('Deployment', 'a', 'x', metadata={'annotations': {'meta.helm.sh/release-name': 'kps'}})
    assert dedupe.managed_by(helm) == ('helm', 'kps')
    addon = workload('DaemonSet', 'kube-system', 'node-exporter', metadata={'labels': {'addonmanager.kubernetes.io/mode': 'Reconcile'}})
    assert dedupe.managed_by(addon)[0] == 'addon'


def test_configmap_refs_cover_volumes_projected_and_env():
    spec = {
        'volumes': [{'name': 'a', 'configMap': {'name': 'cm-volume'}},
                    {'name': 'b', 'projected': {'sources': [{'configMap': {'name': 'cm-projected'}},
                                                            {'configMap': {'name': 'kube-root-ca.crt'}}]}}],
        'containers': [{'name': 'c', 'envFrom': [{'configMapRef': {'name': 'cm-envfrom'}}],
                        'env': [{'name': 'X', 'valueFrom': {'configMapKeyRef': {'name': 'cm-env', 'key': 'x'}}}]}],
        'initContainers': [{'name': 'i', 'envFrom': [{'configMapRef': {'name': 'cm-init'}}]}],
    }
    assert dedupe.configmap_refs(spec) == {'cm-volume', 'cm-projected', 'cm-envfrom', 'cm-env', 'cm-init'}


def test_choose_others_deletes_the_other_namespace_and_keeps_kubedoor():
    found = found_of(
        workload('Deployment', 'kubedoor', 'vmagent'), workload('Deployment', 'kubedoor', 'kube-state-metrics'),
        workload('DaemonSet', 'kubedoor', 'node-exporter', ready=False, spec=node_exporter_spec()),
        workload('Deployment', 'ops-monit', 'vmagent'), workload('Deployment', 'ops-monit', 'kube-state-metrics'),
        workload('DaemonSet', 'ops-monit', 'prometheus-node-exporter', spec=node_exporter_spec()),
        workload('StatefulSet', 'monitoring', 'prometheus-k8s'),
        workload('Deployment', 'old', 'kubedoor-agent'), workload('Deployment', 'kubedoor', 'kubedoor-agent'))
    ksm = [make_service('kubedoor', 'kube-state-metrics', {'app': 'kube-state-metrics'},
                   {'app.kubernetes.io/name': 'kube-state-metrics'})]
    deletions, skipped, warnings = dedupe.choose('others', found, ksm_services=ksm, tag='origin_prometheus="production"')
    assert {(component, dedupe.where(item)) for component, item in deletions} == {
        ('vmagent', 'ops-monit/vmagent'), ('kube-state-metrics', 'ops-monit/kube-state-metrics'),
        ('node-exporter', 'ops-monit/prometheus-node-exporter')}
    reasons = {item['component']: item['reason'] for item in skipped}
    assert 'Prometheus 服务端不自动清理' in reasons['prometheus'] and '手动处理' in reasons['kubedoor-agent']
    # kubedoor 里的 node-exporter 因为端口被占没就绪：照样删另一套，提示会自动恢复
    assert any('9100 端口被另一套占着' in text for text in warnings)


def test_choose_kubedoor_deletes_kubedoors_own_and_warns_about_metrics():
    found = found_of(
        workload('Deployment', 'kubedoor', 'vmagent'), workload('Deployment', 'kubedoor', 'kube-state-metrics'),
        workload('Deployment', 'ops-monit', 'vmagent'), workload('Deployment', 'ops-monit', 'kube-state-metrics'))
    deletions, skipped, warnings = dedupe.choose('kubedoor', found, tag='origin_prometheus="production"')
    assert {dedupe.where(item) for _, item in deletions} == {'kubedoor/vmagent', 'kubedoor/kube-state-metrics'}
    assert not skipped
    # 删了 KubeDoor 的 vmagent：醒目提示指标只靠另一套；vmagent 不在了就不要求 ksm 有它能抓的 Service
    assert any('只靠 ops-monit/vmagent 采集' in text and 'origin_prometheus="production"' in text for text in warnings)


def test_choose_never_deletes_when_the_kept_copy_is_not_usable():
    # 删 kubedoor 里的：另一套没就绪
    found = found_of(workload('Deployment', 'kubedoor', 'vmagent'), workload('Deployment', 'ops', 'vmagent', ready=False))
    deletions, skipped, _ = dedupe.choose('kubedoor', found)
    assert not deletions and '没有全部就绪' in skipped[0]['reason']
    # 删其他命名空间的：kubedoor 里的没就绪
    found = found_of(workload('Deployment', 'kubedoor', 'vmagent', ready=False), workload('Deployment', 'ops', 'vmagent'))
    deletions, skipped, _ = dedupe.choose('others', found)
    assert not deletions and '先修好它' in skipped[0]['reason']
    # KubeDoor 的 vmagent 留着：另一套 ksm 没有它能抓的 Service（没有标签）就不删 kubedoor 里的
    found = found_of(workload('Deployment', 'kubedoor', 'vmagent'), workload('Deployment', 'kubedoor', 'kube-state-metrics'),
                     workload('Deployment', 'ops', 'kube-state-metrics'))
    unlabeled = [make_service('ops', 'kube-state-metrics', {'app': 'kube-state-metrics'})]
    deletions, skipped, _ = dedupe.choose('kubedoor', found, ksm_services=unlabeled)
    assert not deletions and 'vmagent 能抓的 Service' in skipped[0]['reason']


def test_choose_requires_node_coverage_before_deleting_kubedoors_node_exporter():
    found = found_of(workload('Deployment', 'kubedoor', 'vmagent'),
                     workload('DaemonSet', 'kubedoor', 'node-exporter', spec=node_exporter_spec()),
                     workload('DaemonSet', 'ops', 'prometheus-node-exporter', spec=node_exporter_spec()))

    def pod(node):
        return {'metadata': {'name': f'pne-{node}', 'namespace': 'ops',
                             'ownerReferences': [{'kind': 'DaemonSet', 'name': 'prometheus-node-exporter'}]},
                'spec': {'nodeName': node, **node_exporter_spec()}, 'status': {'phase': 'Running'}}

    deletions, skipped, _ = dedupe.choose('kubedoor', found, node_pods=[pod('n1')], linux_nodes={'n1', 'n2'})
    assert not deletions and '缺 n2' in skipped[0]['reason']
    deletions, skipped, _ = dedupe.choose('kubedoor', found, node_pods=[pod('n1'), pod('n2')], linux_nodes={'n1', 'n2'})
    assert [dedupe.where(item) for _, item in deletions] == ['kubedoor/node-exporter'] and not skipped


def test_choose_skips_operator_and_gitops_but_deletes_helm():
    found = found_of(
        workload('Deployment', 'kubedoor', 'vmagent'),
        workload('Deployment', 'vm', 'vmagent-main', metadata={'ownerReferences': [{'kind': 'VMAgent', 'name': 'main'}]}),
        workload('Deployment', 'argo', 'vmagent', metadata={'annotations': {'argocd.argoproj.io/tracking-id': 'x'}}),
        workload('Deployment', 'helm', 'vmagent', metadata={'annotations': {'meta.helm.sh/release-name': 'kps'}}))
    deletions, skipped, warnings = dedupe.choose('others', found)
    assert [dedupe.where(item) for _, item in deletions] == ['helm/vmagent']
    assert {item['namespace']: item['reason'][:8] for item in skipped} == {'vm': '由 VMAgen', 'argo': '由 Argo C'}
    assert any('Helm release「kps」' in text and 'helm uninstall' in text for text in warnings)


def test_choose_leaves_single_sided_duplicates_to_the_user():
    found = found_of(workload('Deployment', 'a', 'vmagent'), workload('Deployment', 'b', 'vmagent'))
    deletions, skipped, _ = dedupe.choose('others', found)
    assert not deletions and len(skipped) == 2 and '其他命名空间有 2 套' in skipped[0]['reason']
    found = found_of(workload('Deployment', 'kubedoor', 'vmagent'), workload('Deployment', 'kubedoor', 'vmagent-old'))
    deletions, skipped, _ = dedupe.choose('kubedoor', found)
    assert not deletions and 'kubedoor 命名空间里有 2 套' in skipped[0]['reason']


def test_foreign_deletes_all_collectors_outside_kubedoor():
    found = found_of(
        workload('Deployment', 'kubedoor', 'vmagent'),
        workload('StatefulSet', 'monitoring', 'prometheus-k8s'),
        workload('Deployment', 'ops-monit', 'vmagent'),
        workload('DaemonSet', 'ops-monit', 'prometheus-node-exporter', spec=node_exporter_spec()),
        workload('Deployment', 'ops-monit', 'kube-state-metrics'),
        workload('Deployment', 'old', 'kubedoor-agent'),
        workload('Deployment', 'argo', 'vmagent',
                 metadata={'annotations': {'argocd.argoproj.io/tracking-id': 'x'}}),
        workload('Deployment', 'helm', 'kube-state-metrics',
                 metadata={'annotations': {'meta.helm.sh/release-name': 'monit'}}))
    deletions, skipped, warnings = dedupe.foreign(found)
    assert {(component, dedupe.where(item)) for component, item in deletions} == {
        ('prometheus', 'monitoring/prometheus-k8s'),
        ('vmagent', 'ops-monit/vmagent'),
        ('node-exporter', 'ops-monit/prometheus-node-exporter'),
        ('kube-state-metrics', 'ops-monit/kube-state-metrics'),
        ('kube-state-metrics', 'helm/kube-state-metrics')}
    assert {item['namespace'] for item in skipped} == {'argo'}
    assert any('Helm release「monit」' in text for text in warnings)
    # kubedoor 里的、kubedoor-agent 都不删
    assert not any(component == 'kubedoor-agent' for component, _ in deletions)
    assert not any(component == 'vmagent' and dedupe.where(item) == 'kubedoor/vmagent'
                   for component, item in deletions)


def namespace_state(workloads, services=(), pods=(), cronjobs=(), configmaps=None, serviceaccounts=None):
    return {'workloads': list(workloads), 'services': list(services), 'pods': list(pods), 'cronjobs': cronjobs,
            'configmaps': configmaps or {}, 'serviceaccounts': serviceaccounts or {}}


def configmap(namespace, name, **metadata):
    return {'apiVersion': 'v1', 'kind': 'ConfigMap',
            'metadata': {'name': name, 'namespace': namespace, 'uid': f'uid-{namespace}-cm-{name}', **metadata}, 'data': {}}


def test_resources_only_takes_services_and_configmaps_nobody_else_uses():
    vm = workload('Deployment', 'ops', 'vmagent', spec=config_volume('vmagent-config', 'common', 'job-config'))
    app = workload('Deployment', 'ops', 'app', spec=config_volume('common'))
    shared = make_service('ops', 'shared', {'tier': 'mon'})
    vm['spec']['template']['metadata']['labels']['tier'] = 'mon'
    app['spec']['template']['metadata']['labels']['tier'] = 'mon'
    cron = {'metadata': {'name': 'c', 'namespace': 'ops'},
            'spec': {'jobTemplate': {'spec': {'template': {'spec': config_volume('job-config')}}}}}
    state = namespace_state([vm, app], services=[make_service('ops', 'vmagent', {'app': 'vmagent'}), shared], cronjobs=[cron],
                            configmaps={name: configmap('ops', name) for name in ('vmagent-config', 'common', 'job-config')})
    items, notes = dedupe.resources('others', [('vmagent', vm)], {'ops': state})
    assert [(item['kind'], item['name'], item['backup']) for item in items] == [
        ('Deployment', 'vmagent', False), ('Service', 'vmagent', False), ('ConfigMap', 'vmagent-config', True)]
    assert all(item['workload'] == 'Deployment/vmagent' and item['state'] == 'planned' for item in items)
    assert not notes
    # 列不出 CronJob：不知道 ConfigMap 有没有别人用，一个都不删
    state['cronjobs'] = None
    items, notes = dedupe.resources('others', [('vmagent', vm)], {'ops': state})
    assert 'ConfigMap' not in {item['kind'] for item in items} and '列不出命名空间 ops 的 CronJob' in notes[0]


def test_resources_take_the_installers_service_account_only_in_kubedoor_scope():
    vm = workload('Deployment', 'kubedoor', 'vmagent', spec={'serviceAccountName': 'vmagent', **config_volume('vmagent-config')})
    sa = {'apiVersion': 'v1', 'kind': 'ServiceAccount',
          'metadata': {'name': 'vmagent', 'namespace': 'kubedoor', 'uid': 'uid-sa', 'labels': dict(INSTALLER)}}
    state = namespace_state([vm], configmaps={'vmagent-config': configmap('kubedoor', 'vmagent-config')},
                            serviceaccounts={'vmagent': sa})
    items, _ = dedupe.resources('kubedoor', [('vmagent', vm)], {'kubedoor': state})
    assert ('ServiceAccount', 'vmagent') in {(item['kind'], item['name']) for item in items}
    sa['metadata']['labels'] = {}
    items, _ = dedupe.resources('kubedoor', [('vmagent', vm)], {'kubedoor': state})
    assert 'ServiceAccount' not in {item['kind'] for item in items}


def rendered_vmagent_config(ksm='install', ksm_target=None):
    options = {**module.defaults(), 'env': ENV, 'master_url': 'https://kubedoor.example.test', 'mode': 'full',
               'vmagent': 'install', 'ksm': ksm, 'node_exporter': 'install', 'installation_id': 'task-1',
               'remote_write_url': 'http://vm.example.test/api/v1/write'}
    if ksm_target:
        options['ksm_target'] = ksm_target
    resources = module.render_agent(options, username='agent', password='secret')
    return next(r for r in resources if r['kind'] == 'ConfigMap' and r['metadata']['name'] == 'vmagent-config')


def test_repin_moves_the_ksm_job_without_stacking_rules():
    config = rendered_vmagent_config()
    assert dedupe.current_pin(config) == {'namespaces': ['kubedoor'], 'name': 'kube-state-metrics'}
    text = dedupe.repin(config['data']['scrape.yml'], {'namespace': 'ops-monit', 'name': 'ksm', 'pin_name': False})
    moved = {**config, 'data': {**config['data'], 'scrape.yml': text}}
    assert dedupe.current_pin(moved) == {'namespaces': ['ops-monit'], 'name': None}
    job = next(job for job in yaml.safe_load(text)['scrape_configs'] if job['job_name'] == 'kube-state-metrics')
    keeps = [rule for rule in job['relabel_configs'] if rule.get('action') == 'keep']
    # 模板自带的「按 app.kubernetes.io/name 标签」+ 一条端口规则；不会叠加多条
    assert [rule['source_labels'] for rule in keeps] == [['__meta_kubernetes_service_label_app_kubernetes_io_name'],
                                                         ['__address__']]
    # 别的抓取任务、远程写重标记规则原样保留
    assert {job['job_name'] for job in yaml.safe_load(text)['scrape_configs']} == {
        job['job_name'] for job in yaml.safe_load(config['data']['scrape.yml'])['scrape_configs']}


def test_follow_up_repins_when_the_pinned_ksm_goes_and_updates_options():
    kubedoor_ksm = workload('Deployment', 'kubedoor', 'kube-state-metrics', labels={'app.kubernetes.io/name': 'kube-state-metrics'})
    other_ksm = workload('Deployment', 'ops', 'kube-state-metrics', labels={'app.kubernetes.io/name': 'kube-state-metrics'})
    found = found_of(workload('Deployment', 'kubedoor', 'vmagent'), kubedoor_ksm, other_ksm)
    ksm = [make_service('ops', 'ksm', {'app.kubernetes.io/name': 'kube-state-metrics'}, {'app.kubernetes.io/name': 'kube-state-metrics'}),
           make_service('kubedoor', 'kube-state-metrics', {'app.kubernetes.io/name': 'kube-state-metrics'},
                   {'app.kubernetes.io/name': 'kube-state-metrics'})]
    pin = {'namespaces': ['kubedoor'], 'name': 'kube-state-metrics'}
    saved = {'vmagent': 'install', 'ksm': 'install', 'node_exporter': 'auto'}
    actions, follow = dedupe.follow_up('kubedoor', [('kube-state-metrics', kubedoor_ksm)], found, ksm, pin, saved)
    assert follow == {'repin': {'namespace': 'ops', 'name': 'ksm', 'pin_name': False}, 'options': {'ksm': 'reuse'}}
    assert [action['key'] for action in actions] == ['repin_ksm', 'options']
    # 删的是别的命名空间里的、vmagent 锁的是 kubedoor：不用改抓，也不改安装选项
    actions, follow = dedupe.follow_up('others', [('kube-state-metrics', other_ksm)], found, ksm, pin, saved)
    assert actions == [] and follow == {'repin': None, 'options': {}}


# ---------------------------------------------------------------- 假集群端到端

class DedupeCluster(RepairCluster):
    """按 (命名空间, 类型, 名称) 存对象；列表 / 读取 / 带 uid 前置条件的删除 / 服务端 apply / merge patch"""

    def __init__(self):
        super().__init__()
        self.objects, self.deleted, self.patches, self.denied = {}, [], [], set()

    def put(self, obj):
        obj = copy.deepcopy(obj)
        meta = obj['metadata']
        meta.setdefault('uid', f'uid-{meta.get("namespace", "")}-{obj["kind"]}-{meta["name"]}')
        self.objects[meta.get('namespace', ''), obj['kind'], meta['name']] = obj
        return obj

    async def list(self, path, params=None):
        parts = path.strip('/').split('/')
        namespace = parts[parts.index('namespaces') + 1] if 'namespaces' in parts else None
        kind = KINDS[parts[-1]]
        items = [copy.deepcopy(obj) for (ns, k, _), obj in self.objects.items()
                 if k == kind and (namespace is None or ns == namespace)]
        if params and params.get('labelSelector'):
            key, value = params['labelSelector'].split('=', 1)
            items = [obj for obj in items if (obj['metadata'].get('labels') or {}).get(key) == value]
        for obj in items:  # 和 K8S 一样，列表里的对象不带 kind / apiVersion
            obj.pop('kind', None)
            obj.pop('apiVersion', None)
        return items

    async def get(self, resource):
        if resource['kind'] == 'ConfigMap' and resource['metadata']['name'] == 'kubedoor-agent-config':
            return await super().get(resource)
        meta = resource['metadata']
        return copy.deepcopy(self.objects.get((meta.get('namespace', ''), resource['kind'], meta['name'])))

    @staticmethod
    def key_of(path):
        parts = path.strip('/').split('/')
        return parts[parts.index('namespaces') + 1], KINDS[parts[-2]], parts[-1]

    async def request(self, method, path, **kwargs):
        if method == 'DELETE':
            key = self.key_of(path)
            current = self.objects.get(key)
            if current is None:
                if kwargs.get('missing_ok'):
                    return None
                raise InstallError('不存在', http_status=404)
            expected = ((kwargs.get('body') or {}).get('preconditions') or {}).get('uid')
            if expected and expected != current['metadata']['uid']:
                raise InstallError(f'Kubernetes DELETE {path}：资源字段由其它管理器拥有（HTTP 409）', http_status=409)
            self.deleted.append(key)
            del self.objects[key]
            return {'kind': 'Status', 'status': 'Success'}
        if method == 'PATCH':
            self.patches.append((self.key_of(path), kwargs.get('content_type'), kwargs.get('params'), kwargs.get('body')))
            return {}
        return await super().request(method, path, **kwargs)

    async def apply(self, resource, dry_run=False, force=False):
        meta = resource['metadata']
        if (meta.get('namespace'), resource['kind'], 'apply') in self.denied:
            raise InstallError('备份写不进去')
        key = (meta.get('namespace', ''), resource['kind'], meta['name'])
        uid = (self.objects.get(key) or {}).get('metadata', {}).get('uid')
        stored = self.put(resource)
        if uid:
            stored['metadata']['uid'] = uid
        self.applied.append(copy.deepcopy(resource))

    async def allowed(self, resource, verb):
        return (resource['kind'], verb) not in self.denied


async def run_dedupe(service, monkeypatch, scope, dry_run=True, confirm=None):
    app = web.Application()
    app.router.add_get('/api/ai/internal/connections/{env}/kubeconfig', FakeAI().handle)
    async with TestServer(app) as server:
        monkeypatch.setattr(module, 'AI_URL', f'http://{server.host}:{server.port}')
        return await service.dedupe_components(ENV, 'admin', scope, dry_run=dry_run, confirm=confirm)


def ksm_workload(namespace, name='kube-state-metrics', **kw):
    return workload('Deployment', namespace, name, labels={'app.kubernetes.io/name': 'kube-state-metrics'}, **kw)


def ksm_service(namespace, name='kube-state-metrics'):
    return make_service(namespace, name, {'app.kubernetes.io/name': 'kube-state-metrics'},
                   {'app.kubernetes.io/name': 'kube-state-metrics'})


@pytest.fixture
def deduping(repairing, monkeypatch):
    """集群 production：kubedoor 里是 KubeDoor 安装器装的三个采集组件，ops-monit 里有旧监控栈的同名组件"""
    service, _, repo = repairing
    cluster = DedupeCluster()
    cluster.clients = service.clients
    service.kubernetes = cluster
    cluster.add_agent('kubedoor')
    records = []
    monkeypatch.setattr(module.audit, 'record_bg', lambda *args, **kwargs: records.append((args, kwargs)))
    for namespace in ('kubedoor', 'ops-monit'):
        cluster.resources['Namespace', namespace] = {'kind': 'Namespace', 'metadata': {'name': namespace}}
    vmagent_config = rendered_vmagent_config()
    for obj in (
            workload('Deployment', 'kubedoor', 'vmagent', metadata={'labels': dict(INSTALLER)},
                     spec={'serviceAccountName': 'vmagent', **config_volume('vmagent-config')}),
            make_service('kubedoor', 'vmagent', {'app': 'vmagent'}, dict(INSTALLER), port=8429),
            {'apiVersion': 'v1', 'kind': 'ServiceAccount', 'metadata': {'name': 'vmagent', 'namespace': 'kubedoor',
                                                                        'labels': dict(INSTALLER)}},
            {**vmagent_config, 'metadata': {**vmagent_config['metadata'], 'labels': dict(INSTALLER)}},
            ksm_workload('kubedoor', metadata={'labels': dict(INSTALLER)}), ksm_service('kubedoor'),
            workload('DaemonSet', 'kubedoor', 'node-exporter', spec=node_exporter_spec(), ready=False),
            workload('Deployment', 'ops-monit', 'vmagent', spec=config_volume('vmagent-config', 'common')),
            make_service('ops-monit', 'vmagent', {'app': 'vmagent'}, port=8429),
            configmap('ops-monit', 'vmagent-config'), configmap('ops-monit', 'common'),
            workload('Deployment', 'ops-monit', 'app', spec=config_volume('common')),
            ksm_workload('ops-monit', metadata={'annotations': {'meta.helm.sh/release-name': 'monit'}}),
            ksm_service('ops-monit'),
            workload('DaemonSet', 'ops-monit', 'prometheus-node-exporter', spec=node_exporter_spec())):
        cluster.put(obj)
    return service, cluster, repo, records


@pytest.mark.asyncio
async def test_dedupe_others_checks_then_deletes_only_what_was_confirmed(deduping, monkeypatch):
    service, cluster, _, records = deduping
    plan = await run_dedupe(service, monkeypatch, 'others')
    assert plan['dry_run'] and cluster.deleted == []
    assert [(item['namespace'], item['kind'], item['name']) for item in plan['items']] == [
        ('ops-monit', 'Deployment', 'vmagent'), ('ops-monit', 'Service', 'vmagent'), ('ops-monit', 'ConfigMap', 'vmagent-config'),
        ('ops-monit', 'Deployment', 'kube-state-metrics'), ('ops-monit', 'Service', 'kube-state-metrics'),
        ('ops-monit', 'DaemonSet', 'prometheus-node-exporter')]
    assert all('_resource' not in item for item in plan['items'])
    helm = next(item for item in plan['items'] if item['kind'] == 'Deployment' and item['name'] == 'kube-state-metrics')
    assert helm['helm'] == 'monit' and any('helm uninstall' in text for text in plan['warnings'])
    assert plan['actions'] == [] and '将删除 6 个资源（其中 1 个 ConfigMap 先备份）' in plan['summary']

    # 检查之后 ops-monit 的 vmagent Service 被删掉重建（uid 变了）：没确认过的不删，原来的 uid 记为 stale
    recreated = copy.deepcopy(cluster.objects['ops-monit', 'Service', 'vmagent'])
    recreated['metadata']['uid'] = 'uid-recreated'
    cluster.objects['ops-monit', 'Service', 'vmagent'] = recreated
    done = await run_dedupe(service, monkeypatch, 'others', dry_run=False, confirm=[item['uid'] for item in plan['items']])
    states = {(item['kind'], item['name']): item['state'] for item in done['items']}
    assert states.pop(('Service', 'vmagent')) == 'skipped' and set(states.values()) == {'deleted'}
    assert done['stale'] == ['uid-ops-monit-svc-vmagent']
    assert ('ops-monit', 'Service', 'vmagent') in cluster.objects
    assert ('ops-monit', 'ConfigMap', 'common') in cluster.objects and ('ops-monit', 'Deployment', 'app') in cluster.objects
    # kubedoor 里的一个都没动；工作负载先删，ConfigMap 后删并且先备份
    assert all(key[0] == 'ops-monit' for key in cluster.deleted)
    assert cluster.deleted.index(('ops-monit', 'Deployment', 'vmagent')) < cluster.deleted.index(
        ('ops-monit', 'ConfigMap', 'vmagent-config'))
    [backup] = done['backups']
    assert backup['namespace'] == 'ops-monit' and backup['name'] == 'vmagent-config'
    assert ('ops-monit', 'ConfigMap', backup['backup']) in cluster.objects
    config_item = next(item for item in done['items'] if item['kind'] == 'ConfigMap')
    assert config_item['backup_name'] == backup['backup']
    [(args, kwargs)] = [record for record in records if record[0][1] == 'agent.components.dedupe']
    assert kwargs['target'] == 'others' and 'ops-monit/Deployment/vmagent' in kwargs['detail']['deleted']


@pytest.mark.asyncio
async def test_foreign_checks_and_deletes_all_outside_kubedoor(deduping, monkeypatch):
    service, cluster, _, _ = deduping
    cluster.put(workload('StatefulSet', 'monitoring', 'prometheus-k8s'))
    cluster.put(make_service('monitoring', 'prometheus-k8s', {'app': 'prometheus-k8s'}))
    # 现有 vmagent 还抓着要删的 ops-monit 里的 KSM：检查结果要提醒修复
    config = cluster.objects['kubedoor', 'ConfigMap', 'vmagent-config']
    config['data']['scrape.yml'] = dedupe.repin(
        config['data']['scrape.yml'], {'namespace': 'ops-monit', 'name': None, 'pin_name': False})
    plan = await run_dedupe(service, monkeypatch, 'foreign')
    assert plan['dry_run'] and cluster.deleted == []
    assert {(item['namespace'], item['kind'], item['name']) for item in plan['items']} == {
        ('monitoring', 'StatefulSet', 'prometheus-k8s'),
        ('monitoring', 'Service', 'prometheus-k8s'),
        ('ops-monit', 'Deployment', 'vmagent'), ('ops-monit', 'Service', 'vmagent'),
        ('ops-monit', 'ConfigMap', 'vmagent-config'),
        ('ops-monit', 'Deployment', 'kube-state-metrics'), ('ops-monit', 'Service', 'kube-state-metrics'),
        ('ops-monit', 'DaemonSet', 'prometheus-node-exporter')}
    assert plan['actions'] == []
    # kubedoor 里的 vmagent 还在：不提示「清理后没有采集」，但要提醒它还抓着 ops-monit 的 KSM
    assert not any('不再有 KubeDoor 的采集' in text for text in plan['warnings'])
    assert any('还指向 ops-monit 的 kube-state-metrics' in text for text in plan['warnings'])
    done = await run_dedupe(service, monkeypatch, 'foreign', dry_run=False,
                            confirm=[item['uid'] for item in plan['items']])
    assert all(item['state'] == 'deleted' for item in done['items'])
    assert ('kubedoor', 'Deployment', 'vmagent') in cluster.objects
    assert ('monitoring', 'StatefulSet', 'prometheus-k8s') not in cluster.objects


@pytest.mark.asyncio
async def test_foreign_with_no_outside_components_returns_empty(deduping, monkeypatch):
    service, cluster, _, _ = deduping
    for key in [key for key in cluster.objects if key[0] != 'kubedoor']:
        cluster.objects.pop(key)
    plan = await run_dedupe(service, monkeypatch, 'foreign')
    assert plan['items'] == [] and '没有需要清理的非 kubedoor 组件' in plan['summary']


@pytest.mark.asyncio
async def test_dedupe_kubedoor_removes_kubedoors_own_and_stops_future_repairs_reinstalling(deduping, monkeypatch):
    service, cluster, repo, _ = deduping
    now = module.utcnow()
    repo.data['last'] = {'id': 'last', 'status': 'succeeded', 'revision': 0, 'env': ENV, 'target_uid': 'cluster-uid',
                         'payload': {'options': {'mode': 'full', 'vmagent': 'install', 'ksm': 'install',
                                                 'node_exporter': 'install'}},
                         'encrypted': '', 'expires_at': now + timedelta(minutes=30), 'created_at': now, 'updated_at': now}
    # 留下的 node-exporter 要在所有节点上用主机网络监听 9100
    cluster.put({'apiVersion': 'v1', 'kind': 'Node', 'metadata': {'name': 'n1', 'namespace': ''}})
    cluster.put({'apiVersion': 'v1', 'kind': 'Pod', 'metadata': {'name': 'pne-n1', 'namespace': 'ops-monit', 'ownerReferences': [
        {'kind': 'DaemonSet', 'name': 'prometheus-node-exporter'}]}, 'spec': {'nodeName': 'n1', **node_exporter_spec()},
        'status': {'phase': 'Running'}})
    plan = await run_dedupe(service, monkeypatch, 'kubedoor')
    planned = {(item['kind'], item['name']) for item in plan['items']}
    assert planned == {('Deployment', 'vmagent'), ('Service', 'vmagent'), ('ConfigMap', 'vmagent-config'),
                       ('ServiceAccount', 'vmagent'), ('Deployment', 'kube-state-metrics'),
                       ('Service', 'kube-state-metrics'), ('DaemonSet', 'node-exporter')}
    assert {item['namespace'] for item in plan['items']} == {'kubedoor'}
    assert any('只靠 ops-monit/vmagent 采集' in text for text in plan['warnings'])
    # vmagent 也删了：不用改抓 ksm；以后修复不再装 vmagent，ksm / node-exporter 改自动检测
    assert [action['key'] for action in plan['actions']] == ['options']

    done = await run_dedupe(service, monkeypatch, 'kubedoor', dry_run=False, confirm=[item['uid'] for item in plan['items']])
    assert {item['state'] for item in done['items']} == {'deleted'} and done['actions'][0]['state'] == 'done'
    assert repo.data['last']['payload']['options'] == {'mode': 'full', 'vmagent': 'reuse', 'ksm': 'reuse', 'node_exporter': 'auto'}
    assert repo.data['last']['payload']['collector_changes'][0]['by'] == 'admin'
    assert ('ops-monit', 'Deployment', 'vmagent') in cluster.objects
    picked = await service.repair_options(ENV, module.install_defaults())
    assert (picked['vmagent'], picked['ksm'], picked['node_exporter']) == ('reuse', 'reuse', 'auto')


@pytest.mark.asyncio
async def test_dedupe_repins_vmagent_when_its_ksm_is_removed(deduping, monkeypatch):
    """ops-monit 没有 vmagent：KubeDoor 的 vmagent 留着，删 kubedoor 里的 ksm 后改抓 ops-monit 的，并重启 vmagent"""
    service, cluster, _, _ = deduping
    for kind, name in (('Deployment', 'vmagent'), ('Service', 'vmagent'), ('ConfigMap', 'vmagent-config'),
                       ('DaemonSet', 'prometheus-node-exporter')):
        cluster.objects.pop(('ops-monit', kind, name))
    plan = await run_dedupe(service, monkeypatch, 'kubedoor')
    assert {(item['kind'], item['name']) for item in plan['items']} == {
        ('Deployment', 'kube-state-metrics'), ('Service', 'kube-state-metrics')}
    assert [action['key'] for action in plan['actions']] == ['repin_ksm']
    assert 'ops-monit/kube-state-metrics' in plan['actions'][0]['message']

    done = await run_dedupe(service, monkeypatch, 'kubedoor', dry_run=False, confirm=[item['uid'] for item in plan['items']])
    assert done['actions'][0]['state'] == 'done'
    config = cluster.objects['kubedoor', 'ConfigMap', 'vmagent-config']
    assert dedupe.current_pin(config) == {'namespaces': ['ops-monit'], 'name': None}
    assert config['metadata']['labels'] == INSTALLER and 'relabel.yml' in config['data']
    # 改之前先备份了 vmagent-config；vmagent 按 rollout restart 的方式重启
    assert any(backup['name'] == 'vmagent-config' and backup['namespace'] == 'kubedoor' for backup in done['backups'])
    [(key, content_type, params, body)] = cluster.patches
    assert key == ('kubedoor', 'Deployment', 'vmagent') and content_type == 'application/merge-patch+json'
    assert params == {'fieldManager': 'kubedoor-dedupe'}
    assert 'kubectl.kubernetes.io/restartedAt' in body['spec']['template']['metadata']['annotations']


@pytest.mark.asyncio
async def test_dedupe_keeps_what_a_surviving_workload_still_uses(deduping, monkeypatch):
    """检查之后 ops-monit 的 vmagent 被重建（uid 变了、没确认过）：它的 Service、ConfigMap 也不能删，不然它起不来"""
    service, cluster, _, _ = deduping
    plan = await run_dedupe(service, monkeypatch, 'others')
    recreated = copy.deepcopy(cluster.objects['ops-monit', 'Deployment', 'vmagent'])
    recreated['metadata']['uid'] = 'uid-recreated'
    cluster.objects['ops-monit', 'Deployment', 'vmagent'] = recreated
    done = await run_dedupe(service, monkeypatch, 'others', dry_run=False, confirm=[item['uid'] for item in plan['items']])
    states = {(item['kind'], item['name']): (item['state'], item.get('error', '')) for item in done['items']}
    assert states[('Deployment', 'vmagent')][0] == 'skipped'
    assert states[('Service', 'vmagent')] == ('skipped', 'Deployment/vmagent 没有删除，它用的资源也不删')
    assert states[('ConfigMap', 'vmagent-config')][0] == 'skipped'
    assert ('ops-monit', 'ConfigMap', 'vmagent-config') in cluster.objects and ('ops-monit', 'Service', 'vmagent') in cluster.objects
    # 别的组件照常删
    assert states[('Deployment', 'kube-state-metrics')][0] == 'deleted'
    assert states[('DaemonSet', 'prometheus-node-exporter')][0] == 'deleted'


@pytest.mark.asyncio
async def test_dedupe_refuses_to_start_without_a_confirmed_plan_or_permission(deduping, monkeypatch):
    service, cluster, _, _ = deduping
    with pytest.raises(InstallError, match='清理范围'):
        await run_dedupe(service, monkeypatch, 'all')
    with pytest.raises(InstallError, match='请先检查'):
        await run_dedupe(service, monkeypatch, 'others', dry_run=False, confirm=[])
    plan = await run_dedupe(service, monkeypatch, 'others')
    confirm = [item['uid'] for item in plan['items']]
    cluster.denied.add(('DaemonSet', 'delete'))
    with pytest.raises(InstallError, match='缺少删除') as error:
        await run_dedupe(service, monkeypatch, 'others', dry_run=False, confirm=confirm)
    assert error.value.status == 403 and cluster.deleted == []
    # 备份失败：什么都不删
    cluster.denied = {('ops-monit', 'ConfigMap', 'apply')}
    with pytest.raises(InstallError, match='备份现有 ConfigMap/vmagent-config 失败'):
        await run_dedupe(service, monkeypatch, 'others', dry_run=False, confirm=confirm)
    assert cluster.deleted == []


@pytest.mark.asyncio
async def test_dedupe_refuses_when_the_cluster_cannot_be_confirmed(deduping, monkeypatch):
    service, cluster, _, _ = deduping
    cluster.configs['kubedoor']['data']['PROM_K8S_TAG_VALUE'] = 'another-cluster'
    with pytest.raises(InstallError, match='属于集群 another-cluster') as error:
        await run_dedupe(service, monkeypatch, 'others')
    assert error.value.status == 409 and cluster.deleted == []


def test_dedupe_route_is_admin_only():
    from auth import policy
    rule = policy.match('POST', '/api/admin/agent-installations/components/dedupe')
    assert rule is not policy.RULES[-1] and rule.kind == 'admin'
