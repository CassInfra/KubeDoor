"""Agent 管理页的「清理重复组件」：同一个采集组件在 kubedoor 命名空间和其他命名空间各有一套时，删掉其中一边。

范围（scope）：
- kubedoor：删 kubedoor 命名空间里的那套（KubeDoor 安装器装的），留其他命名空间里已有的；
- others：删其他命名空间里的，留 kubedoor 里的（只处理两边都有的重复组件）；
- foreign：删所有非 kubedoor 命名空间里的采集组件（Prometheus、vmagent、kube-state-metrics、node-exporter），
  不管 kubedoor 里有没有对应的；用于一键清理集群里原有的监控栈。

kubedoor / others 只处理 vmagent、kube-state-metrics、node-exporter，而且两边都有才算重复，永远不删最后一套；
kubedoor-agent 的重复、Prometheus 服务端只提示不处理。foreign 处理 Prometheus 服务端和三个采集组件。
删一套 = 工作负载 + 只有它在用的 Service、ConfigMap（ConfigMap 先备份）；kubedoor 里安装器建的 ServiceAccount
一起删，其他命名空间的 ServiceAccount、RBAC、Secret、PVC 都不动。operator（ownerReferences）、集群插件管理器、
Argo CD、Flux 管理的跳过（删了会被重建或同步回来）；Helm 装的照删，提示下次 helm upgrade 会装回来。

这里只放纯函数（输入是从集群列出来的对象）；连接集群、执行删除在 service.Service.dedupe_components。
"""

import yaml

from . import health
from .bundle import AGENT_NAMESPACE, KSM_PORT, pin_ksm_job

SCOPES = ('kubedoor', 'others', 'foreign')
COMPONENTS = ('vmagent', 'kube-state-metrics', 'node-exporter')
# foreign 范围处理的采集组件：多一个 Prometheus 服务端（按名字认，exporter / operator / alertmanager 之类不算）
FOREIGN_COMPONENTS = ('prometheus',) + COMPONENTS
# 列工作负载：(apiVersion, kind, 复数)
WORKLOADS = (('apps/v1', 'Deployment', 'deployments'), ('apps/v1', 'DaemonSet', 'daemonsets'),
             ('apps/v1', 'StatefulSet', 'statefulsets'))
WORKLOAD_KINDS = {kind for _, kind, _ in WORKLOADS}
KSM_LABEL = 'app.kubernetes.io/name'
INSTALLER_LABEL = ('app.kubernetes.io/managed-by', 'kubedoor-installer')
NODE_EXPORTER_PORT = 9100
# 每个 Pod 都会自动挂的 CA，不算哪套组件自己的配置
SHARED_CONFIGMAPS = frozenset({'kube-root-ca.crt'})
VMAGENT_CONFIG = {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': 'vmagent-config', 'namespace': AGENT_NAMESPACE}}
VMAGENT_DEPLOYMENT = {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': 'vmagent', 'namespace': AGENT_NAMESPACE}}
# 删除顺序：先停工作负载，再删它的 Service、ConfigMap、ServiceAccount
DELETE_ORDER = {'Deployment': 0, 'DaemonSet': 0, 'StatefulSet': 0, 'Service': 1, 'ConfigMap': 2, 'ServiceAccount': 3}
# 这些来源管理的工作负载删了会被重建 / 同步回来：跳过并说明
SKIP_MANAGERS = {
    'operator': '由 {} 管理（operator），删除后会被重建，请在它的来源处卸载',
    'addon': '由集群插件管理器维护（{}），删除后会被重建，请在集群插件里卸载',
    'argocd': '由 Argo CD 管理（{}），删除后会被同步回来，请在 Argo CD 里删除',
    'flux': '由 Flux 管理（{}），删除后会被同步回来，请在 Flux 里删除',
}
# 删了 kubedoor 里的组件后，这个集群「上次安装」的采集选项改成什么（免得以后修复又装回来）
OPTION_CHANGES = {'vmagent': ('vmagent', 'reuse', '不再安装 vmagent'),
                  'kube-state-metrics': ('ksm', 'reuse', 'kube-state-metrics 跟随 vmagent，不再安装'),
                  'node-exporter': ('node_exporter', 'auto', 'node-exporter 改为自动检测')}


def component_of(name):
    """工作负载属于哪个组件（按名字认，和组件检查按 Pod 名认的规则一致）：COMPONENTS、'kubedoor-agent'、
    'prometheus'（Prometheus 服务端），都不是返回 None"""
    name = str(name or '').lower()
    if name == 'kubedoor-agent' or name.startswith('kubedoor-agent-'):
        return 'kubedoor-agent'
    return health.component_of(name)


def meta(obj):
    return obj.get('metadata') or {}


def ref(workload):
    return f"{workload['kind']}/{meta(workload).get('name', '')}"


def where(workload):
    return f"{meta(workload).get('namespace', '')}/{meta(workload).get('name', '')}"


def ready(workload):
    """工作负载的 Pod 是否全部就绪（DaemonSet 看各节点，其余看副本数；0 个副本不算能用）"""
    status = workload.get('status') or {}
    if workload['kind'] == 'DaemonSet':
        desired = status.get('desiredNumberScheduled') or 0
        return desired > 0 and (status.get('numberReady') or 0) >= desired
    desired = (workload.get('spec') or {}).get('replicas')
    desired = 1 if desired is None else desired
    return desired > 0 and (status.get('readyReplicas') or 0) >= desired


def managed_by(workload):
    """谁在管这套工作负载：(来源, 说明)；kubectl 之类直接装的返回 (None, '')"""
    labels, annotations = meta(workload).get('labels') or {}, meta(workload).get('annotations') or {}
    owners = meta(workload).get('ownerReferences') or []
    if owners:
        return 'operator', f"{owners[0].get('kind')}/{owners[0].get('name')}"
    if labels.get('addonmanager.kubernetes.io/mode') == 'Reconcile':
        # kube-addon-manager / 云厂商的集群插件：会按插件定义把删掉的资源装回来
        return 'addon', 'addonmanager.kubernetes.io/mode=Reconcile'
    argo = annotations.get('argocd.argoproj.io/tracking-id') or labels.get('argocd.argoproj.io/instance')
    if argo:
        return 'argocd', argo
    for key in ('kustomize.toolkit.fluxcd.io/name', 'helm.toolkit.fluxcd.io/name'):
        if labels.get(key):
            return 'flux', labels[key]
    release = annotations.get('meta.helm.sh/release-name')
    if release:
        return 'helm', release
    return None, ''


def pod_spec(workload):
    return ((workload.get('spec') or {}).get('template') or {}).get('spec') or {}


def template_labels(workload):
    return meta((workload.get('spec') or {}).get('template') or {}).get('labels') or {}


def configmap_refs(spec):
    """Pod spec 里引用的 ConfigMap：卷、投射卷、envFrom、env"""
    names = set()
    for volume in spec.get('volumes') or []:
        if (volume.get('configMap') or {}).get('name'):
            names.add(volume['configMap']['name'])
        for source in (volume.get('projected') or {}).get('sources') or []:
            if (source.get('configMap') or {}).get('name'):
                names.add(source['configMap']['name'])
    for container in (spec.get('containers') or []) + (spec.get('initContainers') or []):
        for source in container.get('envFrom') or []:
            if (source.get('configMapRef') or {}).get('name'):
                names.add(source['configMapRef']['name'])
        for env in container.get('env') or []:
            key = (env.get('valueFrom') or {}).get('configMapKeyRef') or {}
            if key.get('name'):
                names.add(key['name'])
    return names - SHARED_CONFIGMAPS


def service_account(spec):
    return spec.get('serviceAccountName') or spec.get('serviceAccount') or 'default'


def selects(selector, labels):
    """Service 的 selector 选不选得中这些标签（空 selector 什么都不选）"""
    return bool(selector) and all(labels.get(key) == value for key, value in selector.items())


def pod_workload(pod):
    """Pod 属于哪个工作负载：(kind, 名称)；Deployment 的 Pod 由 ReplicaSet 管，去掉 pod-template-hash；没有返回 None"""
    owners = meta(pod).get('ownerReferences') or []
    if not owners:
        return None
    kind, name = owners[0].get('kind'), owners[0].get('name') or ''
    if kind == 'ReplicaSet':
        return 'Deployment', name.rsplit('-', 1)[0]
    return kind, name


def listens_node_port(spec):
    """用主机网络监听 9100（KubeDoor 的 vmagent 按「节点 IP:9100」抓 node-exporter）"""
    return bool(spec.get('hostNetwork')) and any(
        port.get('containerPort') == NODE_EXPORTER_PORT
        for container in spec.get('containers') or [] for port in container.get('ports') or [])


def locate(workloads):
    """{组件: {'own': [kubedoor 里的], 'other': [其他命名空间的]}}；组件含 kubedoor-agent、prometheus"""
    found = {}
    for workload in workloads:
        component = component_of(meta(workload).get('name'))
        if component:
            side = 'own' if meta(workload).get('namespace') == AGENT_NAMESPACE else 'other'
            found.setdefault(component, {'own': [], 'other': []})[side].append(workload)
    return found


def sides(found, component):
    groups = found.get(component) or {}
    return list(groups.get('own') or []), list(groups.get('other') or [])


def has_both(found, component):
    own, other = sides(found, component)
    return bool(own) and bool(other)


def ksm_scrapable(services, workloads):
    """vmagent 能抓的 kube-state-metrics Service（带 app.kubernetes.io/name 标签、有 8080 端口），而且选中的是这些工作负载"""
    return [service for service in services
            if (meta(service).get('labels') or {}).get(KSM_LABEL) == 'kube-state-metrics'
            and any(port.get('port') == KSM_PORT for port in (service.get('spec') or {}).get('ports') or [])
            and any(meta(service).get('namespace') == meta(workload).get('namespace')
                    and selects((service.get('spec') or {}).get('selector') or {}, template_labels(workload))
                    for workload in workloads)]


def uncovered(daemonsets, pods, linux_nodes):
    """这几套 node-exporter 没覆盖到的 Linux 节点（要有运行中的、用主机网络监听 9100 的 Pod）"""
    owners = {(meta(item).get('namespace'), 'DaemonSet', meta(item).get('name')) for item in daemonsets}
    covered = {(pod.get('spec') or {}).get('nodeName') for pod in pods
               if (pod.get('status') or {}).get('phase') == 'Running' and listens_node_port(pod.get('spec') or {})
               and (meta(pod).get('namespace'), *(pod_workload(pod) or ('', ''))) in owners}
    return sorted(set(linux_nodes) - covered)


def names_of(workloads):
    return '、'.join(where(workload) for workload in workloads)


def foreign(found):
    """非 kubedoor 命名空间里的采集组件（Prometheus / vmagent / kube-state-metrics / node-exporter）。

    返回 (deletions, skipped, warnings)：operator / 集群插件 / Argo CD / Flux 管理的跳过并说明；
    Helm 装的照删并提醒下次 helm upgrade 会装回来。kubedoor-agent 不在处理范围内。
    """
    deletions, skipped, warnings = [], [], []
    helm_noted = set()
    for component in FOREIGN_COMPONENTS:
        for workload in sides(found, component)[1]:
            manager, detail = managed_by(workload)
            if manager in SKIP_MANAGERS:
                skipped.append({'component': component, 'namespace': meta(workload).get('namespace', ''),
                                'workload': ref(workload), 'reason': SKIP_MANAGERS[manager].format(detail)})
                continue
            deletions.append((component, workload))
            if manager == 'helm' and (meta(workload).get('namespace'), detail) not in helm_noted:
                helm_noted.add((meta(workload).get('namespace'), detail))
                warnings.append(f'{where(workload)} 是 Helm release「{detail}」装的：下次 helm upgrade 会装回来，'
                                f'建议用 helm uninstall 卸载')
    return deletions, skipped, warnings


def choose(scope, found, *, ksm_services=(), node_pods=(), linux_nodes=(), tag=''):
    """第一步：每个组件删哪几套工作负载。返回 (deletions [(组件, 工作负载)], skipped, warnings)。

    ksm_services：集群里带 app.kubernetes.io/name=kube-state-metrics 标签的 Service；node_pods：要留下的 node-exporter
    所在命名空间的 Pod；linux_nodes：所有 Linux 节点名（两者只在删 kubedoor 里的 node-exporter 时用）；
    tag：提示里写的「集群标签="集群名"」
    """
    deletions, skipped, warnings = [], [], []

    def skip(component, workloads, reason):
        skipped.extend({'component': component, 'namespace': meta(item).get('namespace', ''), 'workload': ref(item),
                        'reason': reason} for item in workloads)

    agents_own, agents_other = sides(found, 'kubedoor-agent')
    if agents_other:
        skip('kubedoor-agent', agents_other, 'kubedoor-agent 的重复不自动清理：它可能连着别的控制端，删掉后遗留的准入 webhook '
                                             '配置还可能拦住全集群的 Deployment 变更，请手动处理')
    prometheus = [item for side in sides(found, 'prometheus') for item in side]
    vmagent_kept = bool(sides(found, 'vmagent')[0])   # KubeDoor 的 vmagent 清理后还在不在
    helm_noted = set()
    for component in COMPONENTS:
        own, other = sides(found, component)
        outside = other + prometheus if component == 'vmagent' else other
        if not own and not outside:
            continue
        if not own:
            if len(other) > 1:
                skip(component, other, f'kubedoor 命名空间里没有 {component}，其他命名空间有 {len(other)} 套，需要手动处理')
            continue
        if not outside:
            if len(own) > 1:
                skip(component, own, f'kubedoor 命名空间里有 {len(own)} 套 {component}，需要手动处理')
            continue
        if scope == 'kubedoor':
            delete, keep = own, outside
        else:
            delete, keep = other, own
            if component == 'vmagent' and prometheus:
                skip('prometheus', prometheus, 'Prometheus 服务端不自动清理（和 KubeDoor 的 vmagent 重复采集），需要手动处理')
        candidates = []
        for workload in delete:
            manager, detail = managed_by(workload)
            if manager in SKIP_MANAGERS:
                skip(component, [workload], SKIP_MANAGERS[manager].format(detail))
            else:
                candidates.append(workload)
        if not candidates:
            continue
        reason = guard(component, scope, keep, vmagent_kept, ksm_services, node_pods, linux_nodes)
        if reason:
            skip(component, candidates, reason)
            continue
        deletions.extend((component, workload) for workload in candidates)
        for workload in candidates:
            manager, release = managed_by(workload)
            if manager == 'helm' and (meta(workload).get('namespace'), release) not in helm_noted:
                helm_noted.add((meta(workload).get('namespace'), release))
                warnings.append(f'{where(workload)} 是 Helm release「{release}」装的：下次 helm upgrade 会装回来，'
                                f'建议用 helm uninstall 卸载')
        if component == 'vmagent' and scope == 'kubedoor':
            vmagent_kept = False
            warnings.append(f'删掉 KubeDoor 的 vmagent 后，这个集群的指标只靠 {names_of(keep)} 采集：它没把指标写进 '
                            f'KubeDoor 的时序库（带 {tag}）时，KubeDoor 的监控页面会没有数据')
        if component == 'node-exporter' and scope == 'others' and not any(ready(item) for item in keep):
            warnings.append('kubedoor 里的 node-exporter 现在没有全部就绪（多半是 9100 端口被另一套占着），'
                            '删掉另一套后会自动恢复，最长约 5 分钟')
    return deletions, skipped, warnings


def guard(component, scope, keep, vmagent_kept, ksm_services, node_pods, linux_nodes):
    """留下的那套能不能用；不能用时返回不删的原因"""
    usable = [item for item in keep if ready(item)]
    if scope == 'kubedoor' and not usable:
        return f'要留下的 {names_of(keep)} 没有全部就绪，删了 kubedoor 里的就没有能用的 {component} 了'
    if scope == 'others' and component != 'node-exporter' and not usable:
        # node-exporter 例外：两套都用主机的 9100 端口时 kubedoor 那套多半因为端口被占起不来，删掉另一套就好了
        return f'kubedoor 里的 {names_of(keep)} 没有全部就绪，先修好它再清理其他命名空间的'
    if component == 'kube-state-metrics' and vmagent_kept and not ksm_scrapable(ksm_services, usable):
        return ('留下的 kube-state-metrics 没有 vmagent 能抓的 Service（带 app.kubernetes.io/name=kube-state-metrics '
                f'标签、{KSM_PORT} 端口），删了 KubeDoor 就采不到 K8S 对象的指标')
    if component == 'node-exporter' and vmagent_kept:
        if scope == 'kubedoor':
            missing = uncovered(keep, node_pods, linux_nodes)
            if missing:
                shown = '、'.join(missing[:5]) + (f' 等 {len(missing)} 个' if len(missing) > 5 else '')
                return (f'留下的 node-exporter 没有在所有节点上用主机网络监听 {NODE_EXPORTER_PORT}（缺 {shown}），'
                        'KubeDoor 的 vmagent 会少这些节点的指标')
        elif not any(listens_node_port(pod_spec(item)) for item in keep):
            return f'kubedoor 里的 node-exporter 没有用主机网络监听 {NODE_EXPORTER_PORT}，KubeDoor 的 vmagent 抓不到它'
    return ''


def item(component, resource, workload, backup=False):
    """要删的一个资源（返回给页面的字段 + 内部用的 _resource）"""
    info = meta(resource)
    result = {'component': component, 'namespace': info.get('namespace', ''), 'kind': resource['kind'],
              'name': info.get('name', ''), 'uid': info.get('uid', ''), 'workload': ref(workload),
              'backup': backup, 'state': 'planned'}
    release = (info.get('annotations') or {}).get('meta.helm.sh/release-name')
    if release:
        result['helm'] = release
    result['_resource'] = {'apiVersion': resource['apiVersion'], 'kind': resource['kind'],
                           'metadata': {'name': info.get('name', ''), 'namespace': info.get('namespace', '')}}
    return result


def cronjob_spec(cronjob):
    return pod_spec(((cronjob.get('spec') or {}).get('jobTemplate') or {}))


def resources(scope, deletions, namespaces):
    """第二步：每套要删的工作负载连带删哪些资源。返回 (items, notes)。

    namespaces：{命名空间: {'workloads': 该命名空间的全部工作负载, 'services': [...], 'pods': [...],
    'cronjobs': [...]（列不出来为 None）, 'configmaps': {名称: 对象或 None}, 'serviceaccounts': {名称: 对象或 None}}}。
    Service 只删选中的全是要删的这几套的；ConfigMap 只删同命名空间里没有别的工作负载 / CronJob / Pod 在用的；
    kubedoor 里安装器建的 ServiceAccount 没有别人用时一起删。有 ownerReferences 的 Service / ConfigMap 不删。
    """
    items, notes, seen = [], [], set()
    deleting = {(meta(workload).get('namespace'), workload['kind'], meta(workload).get('name')) for _, workload in deletions}

    def add(entry):
        key = (entry['namespace'], entry['kind'], entry['name'])
        if key not in seen:
            seen.add(key)
            items.append(entry)

    for component, workload in deletions:
        namespace = meta(workload).get('namespace')
        state = namespaces[namespace]
        add(item(component, workload, workload))
        others = [other for other in state['workloads']
                  if (namespace, other['kind'], meta(other).get('name')) not in deleting]
        pods = [pod for pod in state['pods'] if (namespace, *(pod_workload(pod) or ('', ''))) not in deleting]
        labels = template_labels(workload)
        for service in state['services']:
            selector = (service.get('spec') or {}).get('selector') or {}
            if not selects(selector, labels) or meta(service).get('ownerReferences'):
                continue
            if any(selects(selector, template_labels(other)) for other in others) or any(
                    selects(selector, meta(pod).get('labels') or {}) for pod in pods):
                continue
            add(item(component, service, workload))
        refs = configmap_refs(pod_spec(workload))
        if refs and state['cronjobs'] is None:
            notes.append(f'列不出命名空间 {namespace} 的 CronJob，不知道 {"、".join(sorted(refs))} 还有没有别人在用，'
                         f'这些 ConfigMap 没有删')
            refs = set()
        used = set()
        for spec in ([pod_spec(other) for other in others] + [pod.get('spec') or {} for pod in pods]
                     + [cronjob_spec(cronjob) for cronjob in state['cronjobs'] or []]):
            used |= configmap_refs(spec)
        for name in sorted(refs - used):
            config = state['configmaps'].get(name)
            if config and not meta(config).get('ownerReferences'):
                add(item(component, config, workload, backup=True))
        if scope == 'kubedoor':
            account = service_account(pod_spec(workload))
            users = {service_account(pod_spec(other)) for other in others} | {
                service_account(pod.get('spec') or {}) for pod in pods}
            obj = state['serviceaccounts'].get(account)
            if account != 'default' and account not in users and obj and (
                    (meta(obj).get('labels') or {}).get(INSTALLER_LABEL[0]) == INSTALLER_LABEL[1]):
                add(item(component, obj, workload))
    return items, notes


def current_pin(configmap):
    """vmagent-config 里 kube-state-metrics 抓取任务锁定的 {'namespaces', 'name'}；没锁定（全集群找）返回 None"""
    try:
        scrape = yaml.safe_load(((configmap or {}).get('data') or {}).get('scrape.yml') or '') or {}
    except yaml.YAMLError:
        return None
    job = next((job for job in scrape.get('scrape_configs') or [] if job.get('job_name') == 'kube-state-metrics'), None)
    if not isinstance(job, dict):
        return None
    sd = (job.get('kubernetes_sd_configs') or [{}])[0] or {}
    namespaces = (sd.get('namespaces') or {}).get('names') or []
    if not namespaces:
        return None
    name = next((rule.get('regex') for rule in job.get('relabel_configs') or []
                 if rule.get('action') == 'keep' and rule.get('source_labels') == ['__meta_kubernetes_service_name']), None)
    return {'namespaces': list(namespaces), 'name': name}


def pin_rule(rule):
    """bundle.pin_ksm_job 加的两条规则：按地址端口、按 Service 名 keep"""
    return rule.get('action') == 'keep' and rule.get('source_labels') in (['__address__'], ['__meta_kubernetes_service_name'])


def repin(scrape_text, target):
    """把 vmagent 的 kube-state-metrics 抓取任务改锁到 target（{'namespace', 'name', 'pin_name'}），返回新的 scrape.yml"""
    scrape = yaml.safe_load(scrape_text) or {}
    job = next((job for job in scrape.get('scrape_configs') or [] if job.get('job_name') == 'kube-state-metrics'), None)
    if not isinstance(job, dict):
        raise ValueError('vmagent-config 里没有 kube-state-metrics 抓取任务')
    job['relabel_configs'] = [rule for rule in job.get('relabel_configs') or [] if not pin_rule(rule)]
    pin_ksm_job(scrape, target['namespace'], target.get('name') if target.get('pin_name') else None)
    return yaml.safe_dump(scrape, allow_unicode=True, sort_keys=False)


def follow_up(scope, deletions, found, ksm_services, pin, saved_options):
    """删除之外要做的事。返回 (actions, follow)：follow = {'repin': 目标或 None, 'options': {选项: 值}}。

    - KubeDoor 的 vmagent 留着、而它锁定抓的那套 kube-state-metrics 要删：改抓留下的（优先 kubedoor 里的）；
    - 删了 kubedoor 里的组件：改这个集群「上次安装」的采集选项（saved_options 为 None 表示没有网页安装记录）。
    """
    actions, follow = [], {'repin': None, 'options': {}}
    deleted = {(meta(workload).get('namespace'), workload['kind'], meta(workload).get('name')) for _, workload in deletions}
    own_deleted = {component for component, workload in deletions if meta(workload).get('namespace') == AGENT_NAMESPACE}
    vmagent_kept = bool(sides(found, 'vmagent')[0]) and 'vmagent' not in own_deleted
    if vmagent_kept and pin and any(component == 'kube-state-metrics' for component, _ in deletions):
        kept = [workload for side in sides(found, 'kube-state-metrics') for workload in side
                if (meta(workload).get('namespace'), workload['kind'], meta(workload).get('name')) not in deleted]
        remaining = ksm_scrapable(ksm_services, kept)
        still = [service for service in remaining if meta(service).get('namespace') in pin['namespaces']
                 and (not pin['name'] or meta(service).get('name') == pin['name'])]
        if remaining and not still:
            service = sorted(remaining, key=lambda s: (meta(s).get('namespace') != AGENT_NAMESPACE,
                                                       meta(s).get('namespace'), meta(s).get('name')))[0]
            namespace = meta(service).get('namespace')
            follow['repin'] = {'namespace': namespace, 'name': meta(service).get('name'),
                               'pin_name': sum(1 for s in remaining if meta(s).get('namespace') == namespace) > 1}
            actions.append({'key': 'repin_ksm', 'state': 'planned',
                            'message': f'KubeDoor 的 vmagent 改抓 {namespace}/{meta(service).get("name")} 的 kube-state-metrics '
                                       f'并重启（vmagent-config 先备份）'})
    if scope == 'kubedoor' and own_deleted and saved_options is not None:
        changes, texts = {}, []
        for component in COMPONENTS:
            key, value, text = OPTION_CHANGES[component]
            if component in own_deleted and saved_options.get(key) not in (value, 'reuse'):
                changes[key] = value
                texts.append(text)
        if changes:
            follow['options'] = changes
            actions.append({'key': 'options', 'state': 'planned',
                            'message': '以后修复这个集群时' + '、'.join(texts) + '（更新上次安装的采集选项）'})
    return actions, follow


def result(env, scope, dry_run, plan, backups=(), stale=()):
    """返回给页面的结果：去掉内部字段，加上汇总"""
    items = [{key: value for key, value in entry.items() if not key.startswith('_')} for entry in plan['items']]
    if dry_run:
        configs = sum(1 for entry in items if entry['backup'])
        summary = (f'将删除 {len(items)} 个资源' + (f'（其中 {configs} 个 ConfigMap 先备份）' if configs else '') + '。'
                   if items else ('没有需要清理的非 kubedoor 组件。' if scope == 'foreign'
                                  else '没有需要清理的重复组件。'))
    else:
        count = {state: sum(1 for entry in items if entry['state'] == state) for state in ('deleted', 'failed', 'skipped')}
        summary = (f'已删除 {count["deleted"]} 个资源' + (f'，备份 {len(backups)} 个 ConfigMap' if backups else '')
                   + (f'，{count["failed"]} 个失败' if count['failed'] else '')
                   + (f'，{count["skipped"]} 个跳过' if count['skipped'] else '')
                   + (f'，{len(stale)} 项检查之后集群有变化没有处理' if stale else '') + '。')
        failed_actions = [action for action in plan['actions'] if action['state'] == 'failed']
        if failed_actions:
            summary += f'{len(failed_actions)} 个后续操作失败，见下方说明。'
    if plan['skipped']:
        summary += f'有 {len(plan["skipped"])} 项需要手动处理。'
    return {'env': env, 'scope': scope, 'dry_run': dry_run, 'items': items, 'skipped': plan['skipped'],
            'warnings': plan['warnings'], 'actions': plan['actions'], 'backups': list(backups), 'stale': list(stale),
            'summary': summary}
