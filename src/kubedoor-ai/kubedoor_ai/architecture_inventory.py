"""网络架构说明「AI 生成明细」：只读读取集群资源，整理成给模型看的紧凑文本（流程在 architecture_draft.py）。

- ClusterReader：只读 GET 集群资源。每次调用先走排在前面的通道 —— Agent（在线且支持 AI 工具时，经 master 的
  /api/ai/internal/agent-execute 调通用 api 工具）或该集群保存的 AI Kubeconfig 直连，两条路都是 Gateway.k8s_call
  （网关自己读 Deployment 也走它）。通道本身出问题（Agent 离线、超时、版本不支持、kubeconfig 失效）时换另一个通道
  重试，并把出问题的通道排到后面；K8S 回的 403 / 404 / 410 两边一样，不换通道。
- collect()：按 KINDS 的固定清单分页读取，每类发一条进度；Istio、Gateway API 先查 API 组版本，没装就跳过。
  不读 Secret，ConfigMap 只读 kube-system/coredns。
- 整理：每个资源压成一两行，关系先在这里对上 —— Istio Gateway → 入口网关的工作负载和 Service（LB 地址），
  VirtualService / Ingress / HTTPRoute 的目标 → Service → 工作负载（selector 匹配）。整理后超过预算时按 LEVELS
  逐级减少细节（先减不在路由上的服务和工作负载，最后才减路由规则），减了什么写进说明。
- DeepTools：深度分析给模型的两个只读工具。k8s_list 用同一套整理函数按类型 / 命名空间 / 名称过滤；k8s_get 给单个
  资源的 YAML（工作负载只给和网络有关的字段，环境变量、启动参数里密码类的值打码）。
- 执行器返回的对象已经按 kubedoor_tools.redact_export 打过码（名字像密码的环境变量值、文本里的 password=… 等）。
"""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Awaitable, Callable

import yaml

from .domain import AIError, BEIJING_TZ
from .gateway import RunContext

READ_TIMEOUT = 60            # 每次读取最长等多少秒（经 Agent 时 master 再多等 10 秒）
MAX_ITEMS = 5000             # 每类资源最多读多少个
COREDNS_CHARS = 4000         # Corefile 最多给模型多少字
MAX_LIST_OBJECTS = 300       # k8s_list 一次最多列多少个资源
MAX_GET_CHARS = 20000        # k8s_get 的 YAML 最多多少字
CHANNEL_LABELS = {"agent": "Agent", "direct": "AI Kubeconfig"}
UNREACHABLE = "集群 {env} 的 Agent 不在线（或版本不支持 AI 工具），也没有配置 AI Kubeconfig，无法读取集群"
_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")   # K8S 资源名、命名空间名


class ReadError(Exception):
    """读不到资源。code：not_found / forbidden / expired / too_large / bad_request / invalid_response / cluster_unreachable"""

    def __init__(self, message: str, code: str = "read_failed", status: int | None = None):
        super().__init__(message)
        self.code, self.status = code, status


@dataclass(frozen=True)
class Kind:
    key: str
    label: str
    group: str           # "" = core
    version: str | None  # None = 先查 API 组的版本（CRD）
    plural: str
    namespaced: bool
    page: int            # 分页大小：工作负载对象大，页小一些（经 Agent 时单个结果不能超过 8 MiB）
    collect: bool = True  # 快速分析是否采集；False 的只给深度分析的工具现查


KINDS = (
    Kind("namespace", "命名空间", "", "v1", "namespaces", False, 500),
    Kind("istio_gateway", "Istio Gateway", "networking.istio.io", None, "gateways", True, 200),
    Kind("virtualservice", "VirtualService", "networking.istio.io", None, "virtualservices", True, 100),
    Kind("destinationrule", "DestinationRule", "networking.istio.io", None, "destinationrules", True, 200),
    Kind("serviceentry", "ServiceEntry", "networking.istio.io", None, "serviceentries", True, 200),
    Kind("sidecar", "Sidecar", "networking.istio.io", None, "sidecars", True, 200),
    Kind("envoyfilter", "EnvoyFilter", "networking.istio.io", None, "envoyfilters", True, 50),
    Kind("peerauthentication", "PeerAuthentication", "security.istio.io", None, "peerauthentications", True, 200),
    Kind("authorizationpolicy", "AuthorizationPolicy", "security.istio.io", None, "authorizationpolicies", True, 200),
    Kind("k8s_gateway", "Gateway（Gateway API）", "gateway.networking.k8s.io", None, "gateways", True, 200),
    Kind("httproute", "HTTPRoute", "gateway.networking.k8s.io", None, "httproutes", True, 200),
    Kind("ingressclass", "IngressClass", "networking.k8s.io", "v1", "ingressclasses", False, 200),
    Kind("ingress", "Ingress", "networking.k8s.io", "v1", "ingresses", True, 200),
    Kind("service", "Service", "", "v1", "services", True, 200),
    Kind("deployment", "Deployment", "apps", "v1", "deployments", True, 50),
    Kind("statefulset", "StatefulSet", "apps", "v1", "statefulsets", True, 50),
    Kind("daemonset", "DaemonSet", "apps", "v1", "daemonsets", True, 50),
    Kind("networkpolicy", "NetworkPolicy", "networking.k8s.io", "v1", "networkpolicies", True, 200),
    Kind("endpoints", "Endpoints", "", "v1", "endpoints", True, 200, collect=False),
    Kind("node", "Node", "", "v1", "nodes", False, 200, collect=False),
)
KIND_BY_KEY = {kind.key: kind for kind in KINDS}
CRD_GROUPS = ("networking.istio.io", "security.istio.io", "gateway.networking.k8s.io")
WORKLOAD_KINDS = {"deployment": "deploy", "statefulset": "sts", "daemonset": "ds"}
ISTIO_KINDS = ("istio_gateway", "virtualservice", "destinationrule", "serviceentry", "sidecar", "envoyfilter",
               "peerauthentication", "authorizationpolicy")
POLICY_KINDS = ("destinationrule", "serviceentry", "sidecar", "envoyfilter", "peerauthentication",
                "authorizationpolicy", "networkpolicy")


def kind_path(kind: Kind, version: str, namespace: str | None = None, name: str | None = None) -> str:
    parts = ["/api/v1" if not kind.group else f"/apis/{kind.group}/{version}"]
    if namespace and kind.namespaced:
        parts += ["namespaces", namespace]
    parts.append(kind.plural)
    if name:
        parts.append(name)
    return "/".join(parts)


def valid_name(value) -> bool:
    return isinstance(value, str) and bool(_NAME.fullmatch(value))


def _slim(obj: dict) -> dict:
    """列表里的对象去掉 managedFields 和 last-applied 注解：整理和 k8s_get 都不用，往往占对象一半以上，
    大集群同时有几个生成任务时能省下不少内存"""
    meta = obj.get("metadata")
    if isinstance(meta, dict):
        meta.pop("managedFields", None)
        annotations = meta.get("annotations")
        if isinstance(annotations, dict):
            annotations.pop("kubectl.kubernetes.io/last-applied-configuration", None)
    return obj


def _check_cancelled():
    """任务已被取消（浏览器停止）就不再往下读。kubeconfig 直连的执行器会接住 CancelledError、返回 CANCELLED 结果，
    不检查的话会被当成通道故障换另一个通道接着读"""
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError()


# ---------------------------------------------------------------------------
# 读集群
# ---------------------------------------------------------------------------

class ClusterReader:
    """只读 GET。available 是可用通道的顺序（Agent 在前），通道出问题时排到后面"""

    def __init__(self, gateway, identity, env: str, capabilities: dict | None):
        capabilities = capabilities or {}
        agent = capabilities.get("agent") or {}
        direct = capabilities.get("direct") or {}
        self.gateway, self.env = gateway, env
        self.ctx = RunContext({"id": f"arch-{uuid.uuid4().hex}", "scope": {"env": env, "namespace": None, "deployment": None,
                                                                          "pod": None},
                               "capabilities": capabilities}, identity)
        self.available = [source for source, ok in (("agent", bool(agent.get("online") and agent.get("ai_tools"))),
                                                    ("direct", bool(direct.get("configured")))) if ok]
        self.counts = {"agent": 0, "direct": 0}
        self.failures: dict[str, str] = {}
        self.calls = 0

    @property
    def preferred(self) -> str | None:
        return self.available[0] if self.available else None

    def _demote(self, source: str, message: str) -> str:
        self.failures[source] = message[:200]
        if len(self.available) > 1 and self.available[0] == source:
            self.available = self.available[1:] + [source]
        return f"{CHANNEL_LABELS[source]}：{message[:200]}"

    async def get(self, path: str, query: dict | None = None, timeout: float = READ_TIMEOUT):
        if not self.available:
            raise ReadError(UNREACHABLE.format(env=self.env), "cluster_unreachable")
        problems = []
        order = list(self.available)
        for position, source in enumerate(order):
            _check_cancelled()
            self.calls += 1
            call_id = f"{self.ctx.run['id']}:{self.calls}"
            try:
                result = await self.gateway.k8s_call(self.ctx, source, {"method": "GET", "path": path, "query": query or {}},
                                                     call_id, timeout=timeout)
            except AIError as exc:
                problems.append(self._demote(source, str(exc)))
                continue
            except Exception as exc:   # 网络层的异常：只记类型，不回显可能带地址或凭据的原文
                problems.append(self._demote(source, type(exc).__name__))
                continue
            _check_cancelled()
            if not isinstance(result, dict):
                problems.append(self._demote(source, "返回格式不对"))
                continue
            if result.get("success") is not False:
                data = result.get("data")
                if result.get("truncated") and isinstance(data, dict) and data.get("omitted"):
                    # Agent 的单个结果超过 8 MiB：这一页换直连（上限 64 MiB），通道本身没问题不往后排；
                    # 没有别的通道时让调用方减小分页
                    if position == len(order) - 1:
                        raise ReadError("结果太大", "too_large")
                    continue
                self.counts[source] += 1
                return data
            error = result.get("error")
            error = error if isinstance(error, dict) else {"message": str(error or result.get("message") or "")}
            status = error.get("status")
            message = str(error.get("message") or error.get("code") or "读取失败")[:300]
            # 只认 K8S（或 master）回的 HTTP 状态：这些结论换通道也一样。没有状态码的（Agent 超时、拒绝执行等）算通道的问题
            k8s_code = {404: "not_found", 403: "forbidden", 410: "expired", 400: "bad_request", 422: "bad_request"}.get(status)
            if k8s_code:
                self.counts[source] += 1
                raise ReadError(message, k8s_code, status)
            problems.append(self._demote(source, message))
        raise ReadError("读取集群失败：" + "；".join(problems), "cluster_unreachable")

    async def list(self, path: str, page: int, *, on_page: Callable[[int], Awaitable[None]] | None = None,
                   max_items: int | None = None) -> tuple[list, bool]:
        """分页读一类资源。返回 (对象列表, 是否因为超过 max_items（默认 MAX_ITEMS）没读完)"""
        max_items = MAX_ITEMS if max_items is None else max_items
        items, cont, limit, restarted = [], "", page, False
        while True:
            query = {"limit": limit}
            if cont:
                query["continue"] = cont
            try:
                data = await self.get(path, query)
            except ReadError as exc:
                if exc.code == "too_large" and limit > 5:
                    limit = max(5, limit // 2)
                    continue
                if exc.code == "expired" and cont and not restarted:
                    # 翻页令牌过期（410）：从头再读一次
                    items, cont, restarted = [], "", True
                    continue
                raise
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise ReadError("返回的不是资源列表", "invalid_response")
            items.extend(_slim(item) for item in data["items"] if isinstance(item, dict))
            if on_page:
                await on_page(len(items))
            cont = str((data.get("metadata") or {}).get("continue") or "")
            if len(items) > max_items or (cont and len(items) >= max_items):
                return items[:max_items], True
            if not cont:
                return items, False


async def discover(reader: ClusterReader, group: str) -> str | None:
    """API 组的首选版本；没装（404）返回 None"""
    try:
        data = await reader.get(f"/apis/{group}")
    except ReadError as exc:
        if exc.code == "not_found":
            return None
        raise
    data = data if isinstance(data, dict) else {}
    version = (data.get("preferredVersion") or {}).get("version")
    if not version:
        versions = [item.get("version") for item in data.get("versions") or [] if isinstance(item, dict)]
        version = next((item for item in versions if item), None)
    return version if isinstance(version, str) and re.fullmatch(r"v[0-9a-z]{1,20}", version) else None


@dataclass
class Inventory:
    env: str
    items: dict = field(default_factory=dict)      # kind key → 对象列表
    versions: dict = field(default_factory=dict)   # API 组 → 版本；None = 没装
    missing: dict = field(default_factory=dict)    # kind key → 没读到的原因
    capped: set = field(default_factory=set)       # 超过 MAX_ITEMS、只读了一部分的 kind
    coredns: str | None = None                     # kube-system/coredns 的 Corefile（截断）
    coredns_files: list = field(default_factory=list)  # coredns ConfigMap 里其他文件名
    coredns_missing: str = ""
    notes: list = field(default_factory=list)
    observed_at: str = ""


_REASONS = {"forbidden": "无权限", "not_found": "未安装", "expired": "读取失败（翻页令牌过期）",
            "too_large": "读取失败（结果太大）"}


def _reason(exc: ReadError) -> str:
    return _REASONS.get(exc.code) or f"读取失败：{str(exc)[:120]}"


async def collect(reader: ClusterReader, progress: Callable[[str], Awaitable[None]], deadline: float | None = None) -> Inventory:
    """按固定清单读集群。第一次读（命名空间）就连不上时抛 ReadError(cluster_unreachable)；中途连不上时停下，已读到的照用"""
    inv = Inventory(reader.env, observed_at=datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M"))
    kinds = [kind for kind in KINDS if kind.collect]
    total = len(kinds) + 1
    stopped = ""
    group_missing = {}   # API 组查不到版本的原因（未安装 / 无权限 / 读取失败），同组的资源都用它
    for index, kind in enumerate(kinds, 1):
        if stopped:
            inv.missing[kind.key] = stopped
            continue
        if kind.group in CRD_GROUPS and kind.group not in inv.versions:
            try:
                inv.versions[kind.group] = await discover(reader, kind.group)
            except ReadError as exc:
                if exc.code == "cluster_unreachable":
                    stopped = "集群连不上了，没有读取"
                    inv.notes.append(f"读取 {kind.label} 时集群连不上了，后面的资源没有读取：{str(exc)[:200]}")
                    inv.missing[kind.key] = stopped
                    continue
                inv.versions[kind.group] = None
                group_missing[kind.group] = _reason(exc)
        version = kind.version or inv.versions.get(kind.group)
        if not version:
            inv.missing[kind.key] = group_missing.get(kind.group, "未安装")
            continue
        if deadline is not None and time.monotonic() > deadline:
            inv.missing[kind.key] = "超时没有读取"
            continue
        label = f"{kind.label}（{index}/{total}）"
        await progress(f"正在读取 {label}…")

        async def page(count, label=label, size=kind.page):
            if count > size:
                await progress(f"正在读取 {label}… 已读 {count} 个")
        try:
            items, capped = await reader.list(kind_path(kind, version), kind.page, on_page=page)
        except ReadError as exc:
            if exc.code == "cluster_unreachable":
                if not inv.items:
                    raise
                stopped = "集群连不上了，没有读取"
                inv.notes.append(f"读取 {kind.label} 时集群连不上了，后面的资源没有读取：{str(exc)[:200]}")
                inv.missing[kind.key] = stopped
                continue
            inv.missing[kind.key] = _reason(exc)
            continue
        inv.items[kind.key] = items
        if capped:
            inv.capped.add(kind.key)
            inv.notes.append(f"{kind.label} 超过 {MAX_ITEMS} 个，只读了前 {MAX_ITEMS} 个")
    if stopped:
        inv.coredns_missing = stopped
        return inv
    await progress(f"正在读取 CoreDNS 配置（{total}/{total}）…")
    try:
        data = await reader.get("/api/v1/namespaces/kube-system/configmaps/coredns")
        files = (data or {}).get("data") if isinstance(data, dict) else None
        files = files if isinstance(files, dict) else {}
        corefile = files.get("Corefile")
        if isinstance(corefile, str):
            inv.coredns = corefile if len(corefile) <= COREDNS_CHARS else corefile[:COREDNS_CHARS] + "\n…（已截断）"
        inv.coredns_files = sorted(name for name in files if name != "Corefile")[:20]
    except ReadError as exc:
        inv.coredns_missing = "没有 kube-system/coredns" if exc.code == "not_found" else _reason(exc)
    return inv


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _meta(obj) -> dict:
    return _dict(_dict(obj).get("metadata"))


def _spec(obj) -> dict:
    return _dict(_dict(obj).get("spec"))


def _name(obj) -> str:
    return str(_meta(obj).get("name") or "?")


def _ns(obj) -> str:
    return str(_meta(obj).get("namespace") or "")


def _ref(obj) -> str:
    namespace = _ns(obj)
    return f"{namespace}/{_name(obj)}" if namespace else _name(obj)


def _clip(value, limit: int) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:max(1, limit - 1)] + "…"


def _kv(mapping, limit: int = 6) -> str:
    items = [(str(key), str(value)) for key, value in _dict(mapping).items()]
    text = ",".join(f"{key}={_clip(value, 60)}" for key, value in items[:limit])
    return text + (f",…共{len(items)}项" if len(items) > limit else "")


def _join(values, limit: int = 10) -> str:
    values = [str(value) for value in values if value not in (None, "")]
    text = ", ".join(values[:limit])
    return text + (f" 等 {len(values)} 个" if len(values) > limit else "")


def _sorted(objs) -> list:
    return sorted((obj for obj in objs if isinstance(obj, dict)), key=lambda obj: (_ns(obj), _name(obj)))


def _matches(selector: dict, labels: dict) -> bool:
    return bool(selector) and all(labels.get(key) == value for key, value in selector.items())


def _string_match(value) -> str:
    value = _dict(value)
    if "exact" in value:
        return f"={value['exact']}"
    if "prefix" in value:
        return f"^{value['prefix']}"
    if "regex" in value:
        return f"~{value['regex']}"
    return "?"


def _image(image) -> str:
    name = str(image or "?").rsplit("/", 1)[-1]
    return _clip(name, 60)


def _host_match(pattern: str, host: str) -> bool:
    pattern, host = pattern.lower(), host.lower()
    if pattern.startswith("*."):
        return host.endswith(pattern[1:])
    return pattern == "*" or pattern == host


# ---------------------------------------------------------------------------
# 关系
# ---------------------------------------------------------------------------

@dataclass
class Workload:
    kind: str     # deploy / sts / ds
    namespace: str
    name: str
    labels: dict
    obj: dict

    @property
    def ready(self) -> str:
        spec, status = _spec(self.obj), _dict(self.obj.get("status"))
        if self.kind == "ds":
            return f"{status.get('numberReady') or 0}/{status.get('desiredNumberScheduled') or 0}"
        replicas = spec.get("replicas")
        return f"{status.get('readyReplicas') or 0}/{1 if replicas is None else replicas}"

    def short(self, with_namespace=False) -> str:
        if with_namespace:
            return f"{self.kind} {self.namespace}/{self.name}（{self.ready}）"
        return f"{self.kind}/{self.name}（{self.ready}）"

    def containers(self) -> list:
        pod = _spec(_dict(_spec(self.obj).get("template")))
        return [item for item in _list(pod.get("containers")) if isinstance(item, dict)]


class Index:
    """Service ↔ 工作负载（selector）、路由目标 → Service、Istio Gateway → 入口网关"""

    def __init__(self, inv: Inventory):
        self.inv = inv
        self.istio = inv.versions.get("networking.istio.io") is not None or any(inv.items.get(key) for key in ISTIO_KINDS)
        self.namespaces = {_name(obj): _dict(_meta(obj).get("labels")) for obj in inv.items.get("namespace", [])}
        self.services = {(_ns(obj), _name(obj)): obj for obj in inv.items.get("service", []) if isinstance(obj, dict)}
        self.workloads: list[Workload] = []
        for key, short in WORKLOAD_KINDS.items():
            for obj in inv.items.get(key, []):
                if isinstance(obj, dict):
                    labels = _dict(_meta(_dict(_spec(obj).get("template"))).get("labels"))
                    self.workloads.append(Workload(short, _ns(obj), _name(obj), labels, obj))
        by_namespace = defaultdict(list)
        for workload in self.workloads:
            by_namespace[workload.namespace].append(workload)
        self.by_obj = {id(workload.obj): workload for workload in self.workloads}
        self.backends: dict[tuple, list[Workload]] = {}
        self.selected: set[int] = set()
        self._service_keys: dict[int, list[tuple]] = defaultdict(list)   # id(工作负载) → 选中它的 Service
        for key, svc in self.services.items():
            selector = _dict(_spec(svc).get("selector"))
            if selector:
                matched = [workload for workload in by_namespace[key[0]] if _matches(selector, workload.labels)]
                self.backends[key] = matched
                for workload in matched:
                    self.selected.add(id(workload))
                    self._service_keys[id(workload)].append(key)
        self.service_entries = []
        for obj in inv.items.get("serviceentry", []):
            for host in _list(_spec(obj).get("hosts")):
                if isinstance(host, str):
                    self.service_entries.append((host, _ref(obj)))
        self.routed: set[tuple] = set()
        self._collect_routed()

    def _collect_routed(self):
        for obj in self.inv.items.get("virtualservice", []):
            spec = _spec(obj)
            for section in ("http", "tcp", "tls"):
                for rule in _list(spec.get(section)):
                    for dest in _list(_dict(rule).get("route")):
                        key = self.service_for_host(_dict(_dict(dest).get("destination")).get("host"), _ns(obj))
                        if key:
                            self.routed.add(key)
                    mirror = _dict(_dict(rule).get("mirror"))
                    key = self.service_for_host(mirror.get("host"), _ns(obj))
                    if key:
                        self.routed.add(key)
        for obj in self.inv.items.get("ingress", []):
            for _, _, backend in _ingress_paths(obj):
                name = _dict(_dict(backend).get("service")).get("name")
                if (_ns(obj), name) in self.services:
                    self.routed.add((_ns(obj), name))
        for obj in self.inv.items.get("httproute", []):
            for rule in _list(_spec(obj).get("rules")):
                for ref in _list(_dict(rule).get("backendRefs")):
                    ref = _dict(ref)
                    key = (ref.get("namespace") or _ns(obj), ref.get("name"))
                    if (ref.get("kind") or "Service") == "Service" and key in self.services:
                        self.routed.add(key)
        for obj in self.inv.items.get("istio_gateway", []):
            for workload in self.gateway_workloads(obj):
                self.routed.update(self.services_of(workload))

    def service_for_host(self, host, namespace: str) -> tuple | None:
        if not isinstance(host, str):
            return None
        host = host.strip().lower().rstrip(".")
        if not host or "*" in host:
            return None
        parts = host.split(".")
        if len(parts) == 1:
            key = (namespace, parts[0])
        elif len(parts) == 2 or parts[2] == "svc":
            key = (parts[1], parts[0])
        else:
            return None
        return key if key in self.services else None

    def service_entry_for(self, host) -> str | None:
        if not isinstance(host, str):
            return None
        return next((ref for pattern, ref in self.service_entries if _host_match(pattern, host)), None)

    def describe_host(self, host, namespace: str) -> str:
        """路由目标后面括号里的说明：落到哪个工作负载，或者是 ServiceEntry、外部域名、集群里没有"""
        key = self.service_for_host(host, namespace)
        if key:
            return self.describe_backends(key)
        entry = self.service_entry_for(host)
        if entry:
            return f"ServiceEntry {entry}"
        text = str(host or "").lower().rstrip(".")
        if "*" in text:
            return ""
        parts = text.split(".")
        if len(parts) == 1 or text.endswith(".svc") or ".svc.cluster" in text or (len(parts) == 2 and parts[1] in self.namespaces):
            return "集群里没有这个 Service"
        return "外部域名"

    def describe_backends(self, key: tuple, limit: int = 3) -> str:
        svc = self.services.get(key)
        if svc is None:
            return "集群里没有这个 Service"
        spec = _spec(svc)
        if spec.get("type") == "ExternalName":
            return f"ExternalName → {spec.get('externalName')}"
        if not _dict(spec.get("selector")):
            return "Service 没有 selector（手动 Endpoints）"
        backends = self.backends.get(key) or []
        if not backends:
            return "没有匹配的工作负载"
        text = ", ".join(item.short() for item in backends[:limit])
        return text + (f" 等 {len(backends)} 个" if len(backends) > limit else "")

    def gateway_workloads(self, gateway) -> list[Workload]:
        """Istio Gateway 的 selector 选中的入口网关工作负载：先找同命名空间的，没有再找全部命名空间"""
        selector = _dict(_spec(gateway).get("selector"))
        if not selector:
            return []
        same = [item for item in self.workloads if item.namespace == _ns(gateway) and _matches(selector, item.labels)]
        return same or [item for item in self.workloads if _matches(selector, item.labels)]

    def services_of(self, workload: Workload) -> list[tuple]:
        return list(self._service_keys.get(id(workload), ()))

    def sidecar(self, workload: Workload) -> str:
        """是否注入 Istio sidecar：Pod 模板的注解 / 标签优先，其次命名空间的注入标签"""
        if not self.istio:
            return ""
        template = _meta(_dict(_spec(workload.obj).get("template")))
        for source in (_dict(template.get("annotations")), _dict(template.get("labels"))):
            value = str(source.get("sidecar.istio.io/inject", "")).lower()
            if value in ("true", "false"):
                return "sidecar" if value == "true" else "不注入 sidecar"
        names = [container.get("name") for container in workload.containers()]
        if names and all(name == "istio-proxy" for name in names):
            return ""   # 只有 istio-proxy：它本身就是网关代理（入口 / 出口网关），不是 sidecar
        if "istio-proxy" in names:
            return "sidecar"
        labels = self.namespaces.get(workload.namespace) or {}
        if labels.get("istio-injection") == "enabled" or labels.get("istio.io/rev"):
            return "sidecar"
        return ""


# ---------------------------------------------------------------------------
# 每类资源怎么写
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Detail:
    backends: bool = True          # Service 下面列工作负载的镜像、端口
    other_services: str = "full"   # 不在入口 / 路由上的 Service：full / names / counts
    orphans: str = "full"          # 没有 Service 选中的工作负载：full / names / counts
    rules: int | None = None       # 每个路由资源最多列几条规则；None 不限
    matches: bool = True           # 列出路由的匹配条件
    policies: str = "full"         # DR / SE / Sidecar / EnvoyFilter / 认证授权 / NetworkPolicy：full / brief / counts


FULL = Detail()
LEVELS = (
    (FULL, ""),
    (Detail(backends=False), "Service 下面没有列工作负载的镜像和端口"),
    (Detail(backends=False, orphans="names"), "Service 下面没有列工作负载的镜像和端口；没有 Service 选中的工作负载只列了名字"),
    (Detail(backends=False, orphans="counts", other_services="names"),
     "Service 下面没有列工作负载的镜像和端口；不在入口和路由上的 Service 只列了名字；没有 Service 选中的工作负载只给了数量"),
    (Detail(backends=False, orphans="counts", other_services="names", rules=8, policies="brief"),
     "不在入口和路由上的 Service 只列了名字；每个路由资源最多列 8 条规则；流量策略只给了概要"),
    (Detail(backends=False, orphans="counts", other_services="counts", rules=3, policies="counts"),
     "不在入口和路由上的 Service 只给了数量；每个路由资源最多列 3 条规则；流量策略只给了数量"),
    (Detail(backends=False, orphans="counts", other_services="counts", rules=3, matches=False, policies="counts"),
     "不在入口和路由上的 Service 只给了数量；每个路由资源最多列 3 条规则，没有列匹配条件；流量策略只给了数量"),
)


def _workload_text(workload: Workload, index: Index, detail: bool, with_namespace=False) -> str:
    text = workload.short(with_namespace)
    if not detail:
        return text
    containers = [item for item in workload.containers() if item.get("name") != "istio-proxy"]
    images = "+".join(_image(item.get("image")) for item in containers[:3])
    ports = []
    for container in containers:
        for port in _list(container.get("ports")):
            port = _dict(port)
            if port.get("containerPort"):
                name = f"/{port['name']}" if port.get("name") else ""
                proto = f"({port['protocol']})" if port.get("protocol") not in (None, "TCP") else ""
                ports.append(f"{port['containerPort']}{name}{proto}")
    parts = [text, f"镜像 {images}" if images else "", f"端口 {_join(ports, 8)}" if ports else "", index.sidecar(workload)]
    pod = _spec(_dict(_spec(workload.obj).get("template")))
    if pod.get("hostNetwork"):
        parts.append("hostNetwork")
    return " ".join(part for part in parts if part)


def _svc_port(port) -> str:
    port = _dict(port)
    text = str(port.get("port"))
    if port.get("name"):
        text += f"/{port['name']}"
    if port.get("protocol") not in (None, "TCP"):
        text += f"({port['protocol']})"
    target = port.get("targetPort")
    if target not in (None, "") and str(target) != str(port.get("port")):
        text += f"→{target}"
    if port.get("nodePort"):
        text += f"（节点端口 {port['nodePort']}）"
    return text


def _svc_address(svc) -> str:
    spec, status = _spec(svc), _dict(_dict(svc.get("status")).get("loadBalancer"))
    addresses = [item.get("ip") or item.get("hostname") for item in _list(status.get("ingress")) if isinstance(item, dict)]
    if not any(addresses) and spec.get("loadBalancerIP"):
        addresses = [spec["loadBalancerIP"]]
    addresses += [f"externalIP {ip}" for ip in _list(spec.get("externalIPs"))]
    return _join([item for item in addresses if item], 4)


_LB_ANNOTATION = re.compile(r"load-?balancer|elb[.-]|\belb\b|clb|slb|qcloud|tencent|alibaba|aliyun|huawei|"
                            r"aws-load|azure-load|networking\.gke|cloud\.google|\bnlb\b|\balb\b", re.I)


def _service_text(svc, index: Index, detail: Detail, backends: bool = True) -> list[str]:
    spec = _spec(svc)
    kind = spec.get("type") or "ClusterIP"
    if spec.get("clusterIP") == "None":
        kind += "（headless）"
    parts = [f"- {_ref(svc)} {kind}"]
    address = _svc_address(svc)
    if address:
        parts.append(f"地址 {address}")
    if spec.get("type") == "ExternalName":
        parts.append(f"→ {spec.get('externalName')}")
    ports = [_svc_port(port) for port in _list(spec.get("ports"))]
    if ports:
        parts.append(f"端口 {_join(ports, 8)}")
    selector = _dict(spec.get("selector"))
    if selector:
        parts.append(f"selector{{{_kv(selector, 4)}}}")
    elif spec.get("type") != "ExternalName":
        parts.append("无 selector")
    if kind.startswith(("LoadBalancer", "NodePort")):
        notes = {key: value for key, value in _dict(_meta(svc).get("annotations")).items() if _LB_ANNOTATION.search(str(key))}
        if notes:
            parts.append(f"注解{{{_kv(notes, 6)}}}")
    lines = [" ".join(parts)]
    if backends and selector:
        key = (_ns(svc), _name(svc))
        workloads = index.backends.get(key) or []
        if workloads:
            texts = [_workload_text(item, index, detail.backends) for item in workloads[:4]]
            more = f" 等 {len(workloads)} 个" if len(workloads) > 4 else ""
            lines.append("  → " + "；".join(texts) + more)
        else:
            lines.append("  → 没有匹配的工作负载")
    return lines


def _istio_gateway_lines(obj, index: Index, detail: Detail) -> list[str]:
    spec = _spec(obj)
    head = f"- {_ref(obj)} selector{{{_kv(spec.get('selector'), 4)}}}"
    workloads = index.gateway_workloads(obj)
    if workloads:
        targets = []
        for workload in workloads[:3]:
            services = [index.services[key] for key in index.services_of(workload)]
            entry = [svc for svc in services if (_spec(svc).get("type") or "ClusterIP") in ("LoadBalancer", "NodePort")] or services
            svc_text = "；".join(f"Service {_ref(svc)} {_spec(svc).get('type') or 'ClusterIP'}"
                                 + (f" 地址 {_svc_address(svc)}" if _svc_address(svc) else "")
                                 + f" 端口 {_join([_svc_port(port) for port in _list(_spec(svc).get('ports'))], 6)}"
                                 for svc in entry[:2])
            targets.append(workload.short(True) + (f"，{svc_text}" if svc_text else "，没有 Service 选中"))
        head += " → 入口网关 " + "；".join(targets)
    elif _dict(spec.get("selector")):
        head += " → 没找到 selector 选中的入口网关工作负载"
    lines = [head]
    for server in _list(spec.get("servers")):
        server = _dict(server)
        port = _dict(server.get("port"))
        tls = _dict(server.get("tls"))
        text = f"  {port.get('number')}/{port.get('protocol') or '?'} hosts[{_join(server.get('hosts') or [], 8)}]"
        if tls.get("mode"):
            text += f" TLS {tls['mode']}" + (f" 证书 {tls['credentialName']}" if tls.get("credentialName") else "")
        if tls.get("httpsRedirect"):
            text += " 跳转 HTTPS"
        lines.append(text)
    return lines


def _destination(dest, namespace: str, index: Index) -> str:
    dest = _dict(dest)
    target = _dict(dest.get("destination"))
    host = str(target.get("host") or "?")
    port = _dict(target.get("port")).get("number")
    text = host + (f":{port}" if port else "") + (f"#{target['subset']}" if target.get("subset") else "")
    weight = dest.get("weight")
    if weight is not None and weight != 100:
        text += f" {weight}%"
    where = index.describe_host(host, namespace)
    return text + (f"（{where}）" if where else "")


def _http_match(match) -> str:
    match = _dict(match)
    parts = []
    for key in ("uri", "authority", "scheme", "method"):
        if isinstance(match.get(key), dict):
            parts.append(key + _string_match(match[key]))
    for name, value in _dict(match.get("headers")).items():
        parts.append(f"header[{name}]{_string_match(value)}")
    for name, value in _dict(match.get("queryParams")).items():
        parts.append(f"query[{name}]{_string_match(value)}")
    for name, value in _dict(match.get("withoutHeaders")).items():
        parts.append(f"没有header[{name}]{_string_match(value)}")
    if match.get("port"):
        parts.append(f"port={match['port']}")
    if match.get("sourceLabels"):
        parts.append(f"来源{{{_kv(match['sourceLabels'], 3)}}}")
    if match.get("gateways"):
        parts.append(f"网关[{_join(match['gateways'], 4)}]")
    return " 且 ".join(parts) or "全部"


def _http_extras(rule) -> list[str]:
    rule = _dict(rule)
    extras = []
    rewrite = _dict(rule.get("rewrite"))
    if rewrite:
        extras.append("改写 " + ",".join(f"{key}={value}" for key, value in rewrite.items() if not isinstance(value, dict))
                      + (" uriRegexRewrite" if rewrite.get("uriRegexRewrite") else ""))
    redirect = _dict(rule.get("redirect"))
    if redirect:
        extras.append("重定向 " + ",".join(f"{key}={value}" for key, value in redirect.items()))
    if rule.get("directResponse"):
        extras.append(f"直接返回 {_dict(rule['directResponse']).get('status')}")
    if rule.get("timeout"):
        extras.append(f"超时 {rule['timeout']}")
    retries = _dict(rule.get("retries"))
    if retries:
        extras.append(f"重试 {retries.get('attempts', '?')} 次" + (f"（{retries['retryOn']}）" if retries.get("retryOn") else ""))
    if rule.get("fault"):
        extras.append("故障注入")
    mirror = _dict(rule.get("mirror"))
    if mirror:
        extras.append(f"镜像流量到 {mirror.get('host')}")
    if rule.get("corsPolicy"):
        extras.append("CORS")
    if rule.get("headers"):
        extras.append("改请求 / 响应头")
    return extras


def _virtualservice_lines(obj, index: Index, detail: Detail) -> list[str]:
    spec = _spec(obj)
    gateways = _list(spec.get("gateways")) or ["mesh"]
    lines = [f"- {_ref(obj)} hosts[{_join(spec.get('hosts') or [], 8)}] gateways[{_join(gateways, 6)}]"
             + (f" exportTo[{_join(spec.get('exportTo'), 4)}]" if spec.get("exportTo") else "")]
    rules = []
    for section in ("http", "tcp", "tls"):
        for number, rule in enumerate(_list(spec.get(section)), 1):
            rule = _dict(rule)
            name = f" {rule['name']}" if rule.get("name") else ""
            if section == "http":
                condition = " 或 ".join(_http_match(match) for match in _list(rule.get("match"))) or "全部"
            else:
                conditions = []
                for match in _list(rule.get("match")):
                    match = _dict(match)
                    bits = ([f"port={match['port']}"] if match.get("port") else []) + (
                        [f"sni[{_join(match['sniHosts'], 4)}]"] if match.get("sniHosts") else [])
                    conditions.append(" 且 ".join(bits) or "全部")
                condition = " 或 ".join(conditions) or "全部"
            targets = "，".join(_destination(dest, _ns(obj), index) for dest in _list(rule.get("route")))
            text = f"  {section}#{number}{name}："
            if detail.matches:
                text += f"匹配 {condition} "
            text += f"→ {targets or '（没有 route）'}"
            if section == "http":
                extras = _http_extras(rule)
                if extras:
                    text += "；" + "；".join(extras)
            rules.append(text)
    limit = detail.rules
    if limit is not None and len(rules) > limit:
        lines += rules[:limit] + [f"  … 还有 {len(rules) - limit} 条规则"]
    else:
        lines += rules
    return lines


def _ingress_class(obj) -> str:
    return str(_spec(obj).get("ingressClassName") or _dict(_meta(obj).get("annotations")).get("kubernetes.io/ingress.class") or "默认")


def _ingress_paths(obj):
    """(host, path 描述, backend)；默认后端的 host 为空"""
    spec = _spec(obj)
    if spec.get("defaultBackend"):
        yield "", "默认后端", spec["defaultBackend"]
    for rule in _list(spec.get("rules")):
        rule = _dict(rule)
        for path in _list(_dict(rule.get("http")).get("paths")):
            path = _dict(path)
            yield rule.get("host") or "*", f"{path.get('path') or '/'}({path.get('pathType') or '?'})", path.get("backend")


_INGRESS_ANNOTATION = re.compile(r"ingress|traefik|kong|haproxy|alb\.|nginx\.org", re.I)


def _ingress_lines(obj, index: Index, detail: Detail) -> list[str]:
    spec = _spec(obj)
    head = f"- {_ref(obj)} class={_ingress_class(obj)}"
    tls = [f"{_join(_dict(item).get('hosts') or [], 3)}（证书 {_dict(item).get('secretName') or '默认'}）"
           for item in _list(spec.get("tls"))]
    if tls:
        head += f" TLS[{_join(tls, 4)}]"
    notes = {key: value for key, value in _dict(_meta(obj).get("annotations")).items()
             if _INGRESS_ANNOTATION.search(str(key)) and key != "kubernetes.io/ingress.class"}
    if notes and detail.matches:
        head += f" 注解{{{_kv(notes, 8)}}}"
    lines, rules = [head], []
    for host, path, backend in _ingress_paths(obj):
        backend = _dict(backend)
        service = _dict(backend.get("service"))
        port = _dict(service.get("port"))
        if service:
            target = f"{service.get('name')}:{port.get('number') or port.get('name') or '?'}"
            where = index.describe_backends((_ns(obj), service.get("name")))
            target += f"（{where}）"
        elif backend.get("resource"):
            target = f"{_dict(backend['resource']).get('kind')}/{_dict(backend['resource']).get('name')}"
        else:
            target = "?"
        rules.append(f"  {host}{path if detail.matches or not host else ''} → {target}" if host else f"  {path} → {target}")
    limit = detail.rules
    if limit is not None and len(rules) > limit:
        rules = rules[:limit] + [f"  … 还有 {len(rules) - limit} 条规则"]
    return lines + rules


def _ingressclass_lines(obj, index: Index, detail: Detail) -> list[str]:
    default = str(_dict(_meta(obj).get("annotations")).get("ingressclass.kubernetes.io/is-default-class", "")).lower() == "true"
    return [f"- {_name(obj)} controller={_spec(obj).get('controller')}" + (" 默认" if default else "")]


def _k8s_gateway_lines(obj, index: Index, detail: Detail) -> list[str]:
    spec, status = _spec(obj), _dict(obj.get("status"))
    listeners = []
    for item in _list(spec.get("listeners")):
        item = _dict(item)
        text = f"{item.get('name')} {item.get('port')}/{item.get('protocol')}"
        if item.get("hostname"):
            text += f" host={item['hostname']}"
        if _dict(item.get("tls")).get("mode"):
            text += f" TLS {_dict(item['tls'])['mode']}"
        listeners.append(text)
    addresses = [_dict(item).get("value") for item in _list(status.get("addresses"))]
    return [f"- {_ref(obj)} class={spec.get('gatewayClassName')} listeners[{_join(listeners, 6)}]"
            + (f" 地址[{_join(addresses, 4)}]" if any(addresses) else "")]


def _httproute_lines(obj, index: Index, detail: Detail) -> list[str]:
    spec = _spec(obj)
    parents = [f"{_dict(ref).get('namespace') or _ns(obj)}/{_dict(ref).get('name')}"
               + (f"#{_dict(ref)['sectionName']}" if _dict(ref).get("sectionName") else "") for ref in _list(spec.get("parentRefs"))]
    lines = [f"- {_ref(obj)} 挂在[{_join(parents, 4)}] hostnames[{_join(spec.get('hostnames') or [], 8)}]"]
    rules = []
    for number, rule in enumerate(_list(spec.get("rules")), 1):
        rule = _dict(rule)
        conditions = []
        for match in _list(rule.get("matches")):
            match = _dict(match)
            path = _dict(match.get("path"))
            bits = [f"path{'^' if path.get('type', 'PathPrefix') == 'PathPrefix' else '=' if path.get('type') == 'Exact' else '~'}"
                    f"{path.get('value', '/')}"] if path else []
            bits += [f"header[{_dict(item).get('name')}]={_dict(item).get('value')}" for item in _list(match.get("headers"))]
            if match.get("method"):
                bits.append(f"method={match['method']}")
            conditions.append(" 且 ".join(bits) or "全部")
        targets = []
        for ref in _list(rule.get("backendRefs")):
            ref = _dict(ref)
            namespace = ref.get("namespace") or _ns(obj)
            text = f"{ref.get('name')}:{ref.get('port')}" + (f" 权重 {ref['weight']}" if ref.get("weight") not in (None, 1) else "")
            if (ref.get("kind") or "Service") == "Service":
                text += f"（{index.describe_backends((namespace, ref.get('name')))}）"
            targets.append(text)
        filters = [_dict(item).get("type") for item in _list(rule.get("filters"))]
        text = f"  rule#{number}："
        if detail.matches:
            text += f"匹配 {' 或 '.join(conditions) or '全部'} "
        text += f"→ {'，'.join(targets) or '?'}" + (f"；过滤器 {_join(filters, 4)}" if filters else "")
        rules.append(text)
    limit = detail.rules
    if limit is not None and len(rules) > limit:
        rules = rules[:limit] + [f"  … 还有 {len(rules) - limit} 条规则"]
    return lines + rules


def _destinationrule_lines(obj, index: Index, detail: Detail) -> list[str]:
    spec = _spec(obj)
    subsets = _list(spec.get("subsets"))
    if detail.policies == "brief":
        return [f"- {_ref(obj)} host={spec.get('host')} 子集[{_join([_dict(item).get('name') for item in subsets], 6)}]"]
    policy = _dict(spec.get("trafficPolicy"))
    parts = [f"- {_ref(obj)} host={spec.get('host')}"]
    if subsets:
        parts.append("子集[" + ", ".join(f"{_dict(item).get('name')}{{{_kv(_dict(item).get('labels'), 3)}}}" for item in subsets[:6]) + "]")
    tls = _dict(policy.get("tls")).get("mode")
    if tls:
        parts.append(f"TLS {tls}")
    lb = _dict(policy.get("loadBalancer"))
    if lb:
        parts.append("负载均衡 " + str(lb.get("simple") or ("一致性哈希" if lb.get("consistentHash") else _join(list(lb), 3))))
    if policy.get("outlierDetection"):
        parts.append("熔断（outlierDetection）")
    if policy.get("connectionPool"):
        parts.append("连接池限制")
    if spec.get("exportTo"):
        parts.append(f"exportTo[{_join(spec['exportTo'], 4)}]")
    return [" ".join(parts)]


def _serviceentry_lines(obj, index: Index, detail: Detail) -> list[str]:
    spec = _spec(obj)
    if detail.policies == "brief":
        return [f"- {_ref(obj)} hosts[{_join(spec.get('hosts') or [], 6)}]"]
    ports = [f"{_dict(item).get('number')}/{_dict(item).get('protocol')}" for item in _list(spec.get("ports"))]
    endpoints = [str(_dict(item).get("address")) for item in _list(spec.get("endpoints"))]
    parts = [f"- {_ref(obj)} hosts[{_join(spec.get('hosts') or [], 6)}] {spec.get('location') or 'MESH_EXTERNAL'}",
             f"解析 {spec.get('resolution') or 'NONE'}"]
    if ports:
        parts.append(f"端口[{_join(ports, 6)}]")
    if spec.get("addresses"):
        parts.append(f"地址[{_join(spec['addresses'], 4)}]")
    if endpoints:
        parts.append(f"endpoints[{_join(endpoints, 4)}]")
    if spec.get("exportTo"):
        parts.append(f"exportTo[{_join(spec['exportTo'], 4)}]")
    return [" ".join(parts)]


def _sidecar_lines(obj, index: Index, detail: Detail) -> list[str]:
    spec = _spec(obj)
    if detail.policies == "brief":
        return [f"- {_ref(obj)}"]
    hosts = [host for item in _list(spec.get("egress")) for host in _list(_dict(item).get("hosts"))]
    policy = _dict(spec.get("outboundTrafficPolicy")).get("mode")
    return [f"- {_ref(obj)} selector{{{_kv(_dict(spec.get('workloadSelector')).get('labels'), 3)}}} egress[{_join(hosts, 6)}]"
            + (f" 出站策略 {policy}" if policy else "")]


def _envoyfilter_lines(obj, index: Index, detail: Detail) -> list[str]:
    spec = _spec(obj)
    if detail.policies == "brief":
        return [f"- {_ref(obj)}"]
    patches = [_dict(item).get("applyTo") for item in _list(spec.get("configPatches"))]
    return [f"- {_ref(obj)} selector{{{_kv(_dict(spec.get('workloadSelector')).get('labels'), 3)}}} "
            f"补丁 {len(patches)} 个（{_join(sorted(set(str(item) for item in patches if item)), 4)}）"]


def _peerauthentication_lines(obj, index: Index, detail: Detail) -> list[str]:
    spec = _spec(obj)
    ports = {str(port): _dict(value).get("mode") for port, value in _dict(spec.get("portLevelMtls")).items()}
    return [f"- {_ref(obj)} selector{{{_kv(_dict(spec.get('selector')).get('matchLabels'), 3)}}} "
            f"mTLS {_dict(spec.get('mtls')).get('mode') or '继承'}" + (f" 端口级{{{_kv(ports, 4)}}}" if ports else "")]


def _authorizationpolicy_lines(obj, index: Index, detail: Detail) -> list[str]:
    spec = _spec(obj)
    rules = _list(spec.get("rules"))
    head = (f"- {_ref(obj)} {spec.get('action') or 'ALLOW'} selector{{{_kv(_dict(spec.get('selector')).get('matchLabels'), 3)}}}"
            f" 规则 {len(rules)} 条")
    if detail.policies == "brief":
        return [head]
    texts = []
    for rule in rules[:3]:
        rule = _dict(rule)
        sources = [f"{key}[{_join(value, 3)}]" for item in _list(rule.get("from"))
                   for key, value in _dict(_dict(item).get("source")).items() if isinstance(value, list)]
        targets = [f"{key}[{_join(value, 3)}]" for item in _list(rule.get("to"))
                   for key, value in _dict(_dict(item).get("operation")).items() if isinstance(value, list)]
        texts.append(f"来自 {' '.join(sources) or '任意'} → {' '.join(targets) or '任意'}")
    return [head + ("：" + "；".join(texts) if texts else "")]


def _node_lines(obj, index: Index, detail: Detail) -> list[str]:
    labels = _dict(_meta(obj).get("labels"))
    addresses = [f"{_dict(item).get('type')}={_dict(item).get('address')}" for item in _list(_dict(obj.get("status")).get("addresses"))]
    zone = labels.get("topology.kubernetes.io/zone") or labels.get("failure-domain.beta.kubernetes.io/zone")
    roles = [key.rsplit("/", 1)[-1] for key in labels if key.startswith("node-role.kubernetes.io/")]
    return [f"- {_name(obj)} {_join(addresses, 3)}" + (f" 可用区 {zone}" if zone else "") + (f" 角色 {_join(roles, 3)}" if roles else "")]


def _endpoints_lines(obj, index: Index, detail: Detail) -> list[str]:
    parts = []
    for subset in _list(obj.get("subsets")):
        subset = _dict(subset)
        addresses = [f"{_dict(item).get('ip')}" + (f"({_dict(_dict(item).get('targetRef')).get('name')})"
                                                   if _dict(item).get("targetRef") else "") for item in _list(subset.get("addresses"))]
        ports = [f"{_dict(item).get('port')}/{_dict(item).get('name') or _dict(item).get('protocol')}" for item in _list(subset.get("ports"))]
        not_ready = len(_list(subset.get("notReadyAddresses")))
        parts.append(f"[{_join(addresses, 6)}] 端口[{_join(ports, 4)}]" + (f" 未就绪 {not_ready} 个" if not_ready else ""))
    return [f"- {_ref(obj)} " + ("；".join(parts) or "没有地址")]


def _namespace_lines(obj, index: Index, detail: Detail) -> list[str]:
    labels = _dict(_meta(obj).get("labels"))
    inject = "自动注入 sidecar" if labels.get("istio-injection") == "enabled" or labels.get("istio.io/rev") else ""
    return [f"- {_name(obj)}" + (f" {inject}" if inject else "")]


def _workload_lines(obj, index: Index, detail: Detail) -> list[str]:
    workload = index.by_obj.get(id(obj))
    if workload is None:   # 深度分析现查到的对象（不在清单里）
        short = {"Deployment": "deploy", "StatefulSet": "sts", "DaemonSet": "ds"}.get(str(obj.get("kind")), "deploy")
        labels = _dict(_meta(_dict(_spec(obj).get("template"))).get("labels"))
        workload = Workload(short, _ns(obj), _name(obj), labels, obj)
    services = [f"{key[0]}/{key[1]}" for key in index.services_of(workload)]
    return [f"- {_workload_text(workload, index, True, True)}" + (f" ← Service {_join(services, 4)}" if services else " （没有 Service 选中）")]


def _networkpolicy_lines(obj, index: Index, detail: Detail) -> list[str]:
    spec = _spec(obj)
    selector = _dict(_dict(spec.get("podSelector")).get("matchLabels"))
    return [f"- {_ref(obj)} 选中{{{_kv(selector, 3) or '全部 Pod'}}} 类型[{_join(spec.get('policyTypes') or [], 2)}] "
            f"入站规则 {len(_list(spec.get('ingress')))} 条 出站规则 {len(_list(spec.get('egress')))} 条"]


def _service_lines(obj, index: Index, detail: Detail) -> list[str]:
    return _service_text(obj, index, detail)


RENDERERS = {
    "namespace": _namespace_lines, "istio_gateway": _istio_gateway_lines, "virtualservice": _virtualservice_lines,
    "destinationrule": _destinationrule_lines, "serviceentry": _serviceentry_lines, "sidecar": _sidecar_lines,
    "envoyfilter": _envoyfilter_lines, "peerauthentication": _peerauthentication_lines,
    "authorizationpolicy": _authorizationpolicy_lines, "k8s_gateway": _k8s_gateway_lines, "httproute": _httproute_lines,
    "ingressclass": _ingressclass_lines, "ingress": _ingress_lines, "service": _service_lines,
    "deployment": _workload_lines, "statefulset": _workload_lines, "daemonset": _workload_lines,
    "networkpolicy": _networkpolicy_lines, "endpoints": _endpoints_lines, "node": _node_lines,
}


# ---------------------------------------------------------------------------
# 整份清单（快速分析、深度分析撰写时用）
# ---------------------------------------------------------------------------

def _count_text(inv: Inventory, keys) -> str:
    parts = []
    for key in keys:
        kind = KIND_BY_KEY[key]
        if key in inv.items:
            parts.append(f"{kind.label} {len(inv.items[key])}" + ("+" if key in inv.capped else ""))
        elif inv.missing.get(key) not in (None, "未安装"):
            parts.append(f"{kind.label}（{inv.missing[key]}）")
    return "、".join(parts)


def _overview_lines(inv: Inventory, index: Index) -> list[str]:
    names = [_name(obj) for obj in _sorted(inv.items.get("namespace", []))]
    injected = [name for name, labels in index.namespaces.items()
                if labels.get("istio-injection") == "enabled" or labels.get("istio.io/rev")]
    lines = [f"## 概况（{inv.observed_at} 北京时间采集）",
             f"- 命名空间 {len(names)} 个：{_join(names, 60)}" + (f"；自动注入 sidecar 的：{_join(sorted(injected), 30)}" if injected else "")]
    istio = inv.versions.get("networking.istio.io")
    if istio:
        lines.append(f"- Istio：已安装（networking.istio.io/{istio}）；" + _count_text(inv, ISTIO_KINDS))
    elif inv.missing.get("virtualservice") not in (None, "未安装"):
        lines.append(f"- Istio：{inv.missing['virtualservice']}")
    else:
        lines.append("- Istio：未安装")
    if inv.versions.get("gateway.networking.k8s.io"):
        lines.append("- Gateway API：已安装；" + _count_text(inv, ("k8s_gateway", "httproute")))
    classes = [f"{_name(obj)}({_spec(obj).get('controller')})" for obj in inv.items.get("ingressclass", [])]
    lines.append(f"- Ingress {len(inv.items.get('ingress', []))} 个" + (f"；IngressClass：{_join(classes, 6)}" if classes else ""))
    types = defaultdict(int)
    for svc in inv.items.get("service", []):
        spec = _spec(svc)
        types["headless" if spec.get("clusterIP") == "None" else spec.get("type") or "ClusterIP"] += 1
    lines.append(f"- Service {len(inv.items.get('service', []))} 个（" + "、".join(f"{key} {value}" for key, value in sorted(types.items())) + "）；"
                 + _count_text(inv, ("deployment", "statefulset", "daemonset")))
    lines.append(f"- NetworkPolicy {len(inv.items.get('networkpolicy', []))} 个")
    problems = [f"{KIND_BY_KEY[key].label}（{reason}）" for key, reason in inv.missing.items() if reason != "未安装"]
    if inv.coredns_missing:
        problems.append(f"CoreDNS 配置（{inv.coredns_missing}）")
    if problems:
        lines.append(f"- 没读到：{_join(problems, 20)}")
    return lines


def _section(title: str, lines: list[str]) -> list[str]:
    return [f"## {title}", *lines] if lines else []


def _entrance_keys(index: Index) -> set:
    return {key for key, svc in index.services.items()
            if (_spec(svc).get("type") or "ClusterIP") in ("LoadBalancer", "NodePort") or _list(_spec(svc).get("externalIPs"))}


def _render_kind(inv: Inventory, index: Index, key: str, detail: Detail) -> list[str]:
    lines = []
    for obj in _sorted(inv.items.get(key, [])):
        lines += RENDERERS[key](obj, index, detail)
    return lines


def _grouped_names(objs, label: str, mode: str) -> list[str]:
    """[(命名空间, 名称)] 按命名空间归纳：names 列名字，counts 只给数量"""
    by_namespace = defaultdict(list)
    for obj in objs:
        by_namespace[obj[0]].append(obj[1])
    lines = []
    for namespace in sorted(by_namespace):
        names = sorted(by_namespace[namespace])
        lines.append(f"- {namespace}：{len(names)} 个 {label}" if mode == "counts" else f"- {namespace}：{_join(names, 40)}")
    return lines


def render_inventory(inv: Inventory, index: Index, detail: Detail) -> str:
    lines = _overview_lines(inv, index)
    entrance = _entrance_keys(index)
    entrance_lines = []
    for key in sorted(entrance):
        entrance_lines += _service_text(index.services[key], index, detail)
    entrance_lines += _render_kind(inv, index, "istio_gateway", detail)
    entrance_lines += _render_kind(inv, index, "ingressclass", detail)
    entrance_lines += _render_kind(inv, index, "k8s_gateway", detail)
    lines += _section("入口（LoadBalancer / NodePort Service、Istio Gateway、IngressClass、Gateway API）", entrance_lines)
    routes = _render_kind(inv, index, "virtualservice", detail) + _render_kind(inv, index, "ingress", detail) \
        + _render_kind(inv, index, "httproute", detail)
    if routes:
        lines += _section("路由（匹配写法：= 精确，^ 前缀，~ 正则；括号里是目标落到的工作负载）", routes)
    policies = []
    for key in POLICY_KINDS:
        if detail.policies == "counts":
            count = len(inv.items.get(key, []))
            if count:
                by_namespace = defaultdict(int)
                for obj in inv.items[key]:
                    by_namespace[_ns(obj) or "-"] += 1
                policies.append(f"- {KIND_BY_KEY[key].label} {count} 个（" + "、".join(f"{ns} {value}" for ns, value in sorted(by_namespace.items())[:20]) + "）")
        else:
            policies += _render_kind(inv, index, key, detail)
    lines += _section("流量策略与外部服务（DestinationRule、ServiceEntry、Sidecar、EnvoyFilter、认证授权、NetworkPolicy）", policies)
    if inv.coredns:
        files = f"（ConfigMap 里另有文件：{_join(inv.coredns_files, 10)}）" if inv.coredns_files else ""
        lines += ["## CoreDNS（kube-system/coredns 的 Corefile）" + files, "```", inv.coredns.rstrip(), "```"]
    routed = sorted(key for key in index.routed if key not in entrance)
    services = []
    for key in routed:
        services += _service_text(index.services[key], index, detail)
    others = sorted(key for key in index.services if key not in entrance and key not in index.routed)
    if detail.other_services == "full":
        for key in others:
            services += _service_text(index.services[key], index, detail)
    elif others:
        services.append("- 其余 Service（不在入口和路由上）：")
        services += ["  " + line for line in _grouped_names(others, "Service", detail.other_services)]
    lines += _section("服务（先列入口和路由用到的；→ 后面是 selector 选中的工作负载）", services)
    orphans = [item for item in index.workloads if id(item) not in index.selected]
    orphan_lines = []
    if detail.orphans == "full":
        orphan_lines = [f"- {_workload_text(item, index, True, True)}" for item in
                        sorted(orphans, key=lambda item: (item.namespace, item.kind, item.name))]
    elif orphans:
        orphan_lines = _grouped_names([(item.namespace, f"{item.kind}/{item.name}") for item in orphans], "工作负载", detail.orphans)
    lines += _section("没有 Service 选中的工作负载", orphan_lines)
    return "\n".join(lines)


def render_digest(inv: Inventory, budget: int) -> tuple[str, list[str]]:
    """整份清单；超过 budget 字时按 LEVELS 逐级减少细节，还不够就截断。返回 (文本, 说明)"""
    index = Index(inv)
    text = ""
    for detail, note in LEVELS:
        text = render_inventory(inv, index, detail)
        if len(text) <= budget:
            return text, ([f"集群资源较多（整理后超过 {budget} 字），为控制发给模型的内容：{note}"] if note else [])
    return text[:budget] + "\n…（已截断）", [f"集群资源太多，压缩后仍超过 {budget} 字，清单后面的部分被截断了"]


def render_overview(inv: Inventory, budget: int) -> tuple[str, list[str]]:
    """深度分析开始时给模型的概览：概况 + 入口 + 域名一览（每个域名由哪些路由资源处理）+ CoreDNS"""
    index = Index(inv)
    lines = _overview_lines(inv, index)
    entrance = []
    for key in sorted(_entrance_keys(index)):
        entrance += _service_text(index.services[key], index, FULL, backends=False)
    entrance += _render_kind(inv, index, "istio_gateway", FULL)
    entrance += _render_kind(inv, index, "ingressclass", FULL)
    entrance += _render_kind(inv, index, "k8s_gateway", FULL)
    lines += _section("入口", entrance)
    hosts = defaultdict(list)
    for obj in inv.items.get("virtualservice", []):
        gateways = _list(_spec(obj).get("gateways")) or ["mesh"]
        for host in _list(_spec(obj).get("hosts")):
            hosts[str(host)].append(f"VirtualService {_ref(obj)}（gateways {_join(gateways, 3)}）")
    for obj in inv.items.get("ingress", []):
        for host in sorted({host for host, _, _ in _ingress_paths(obj) if host}):
            hosts[host].append(f"Ingress {_ref(obj)}（class {_ingress_class(obj)}）")
    for obj in inv.items.get("httproute", []):
        for host in _list(_spec(obj).get("hostnames")) or ["*"]:
            hosts[str(host)].append(f"HTTPRoute {_ref(obj)}")
    domain_lines = [f"- {host} → {'；'.join(refs[:4])}" + (f" 等 {len(refs)} 个" if len(refs) > 4 else "")
                    for host, refs in sorted(hosts.items())]
    namespace_lines = []
    services = defaultdict(int)
    workloads = defaultdict(int)
    for key in index.services:
        services[key[0]] += 1
    for item in index.workloads:
        workloads[item.namespace] += 1
    for namespace in sorted(set(services) | set(workloads)):
        namespace_lines.append(f"- {namespace}：Service {services[namespace]} 个、工作负载 {workloads[namespace]} 个")
    head = "\n".join(lines)
    tail_lines = _section("各命名空间的规模", namespace_lines)
    if inv.coredns:
        tail_lines += ["## CoreDNS（kube-system/coredns 的 Corefile）", "```", inv.coredns.rstrip(), "```"]
    tail = "\n".join(tail_lines)
    notes = []
    room = budget - len(head) - len(tail) - 200
    shown, used = [], 0
    for line in domain_lines:
        if used + len(line) + 1 > room:
            break
        shown.append(line)
        used += len(line) + 1
    if len(shown) < len(domain_lines):
        shown.append(f"- … 还有 {len(domain_lines) - len(shown)} 个域名没列出，用 k8s_list 查看")
        notes.append(f"域名太多，概览里只列了 {len(shown) - 1} 个")
    text = "\n".join([head, *_section("域名一览（域名 → 处理它的路由资源）", shown), tail])
    if len(text) > budget:
        text = text[:budget] + "\n…（已截断）"
    return text, notes


# ---------------------------------------------------------------------------
# 深度分析的工具
# ---------------------------------------------------------------------------

LIST_KINDS = tuple(kind.key for kind in KINDS)
GET_KINDS = LIST_KINDS + ("coredns",)
TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "k8s_list",
        "description": "列出一类资源的摘要：每个资源一两行，包括路由规则、端口、selector、对应的工作负载、入口地址等。"
                       "不带 namespace 时列全部命名空间（endpoints 必须带 namespace）。一次最多列 300 个，多了用 namespace / name_contains 缩小范围。",
        "parameters": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": list(LIST_KINDS), "description": "资源类型：istio_gateway 是 Istio Gateway，k8s_gateway 是 Gateway API 的 Gateway"},
            "namespace": {"type": "string", "description": "只列这个命名空间"},
            "name_contains": {"type": "string", "description": "名称包含的文字，不区分大小写"}},
            "required": ["kind"]}}},
    {"type": "function", "function": {
        "name": "k8s_get",
        "description": "查看单个资源的详细配置（YAML，去掉了 managedFields 和大部分状态）。工作负载给容器的镜像、端口、环境变量、启动参数、探针和挂载的配置名，"
                       "密码类的值已打码，可以从环境变量、启动参数里的服务地址推断服务之间怎么调用。kind=coredns 看 CoreDNS 的 Corefile，不需要 namespace 和 name。",
        "parameters": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": list(GET_KINDS)},
            "namespace": {"type": "string", "description": "命名空间（集群级资源 namespace、ingressclass、node 不用填）"},
            "name": {"type": "string", "description": "资源名称"}},
            "required": ["kind"]}}},
]


class ToolArgumentError(Exception):
    pass


_SENSITIVE_NAME = re.compile(r"pass|pwd|secret|token|credential|private|cookie|signature|"
                             r"(?:^|[_.-])(?:api|access|secret|sign|app|private)?[_.-]?key(?:$|[_.-])", re.I)
_URL_PASSWORD = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/\s:@]*:)[^@\s/]+@")
MASK = "[已打码]"


def _mask_text(value) -> str:
    text = _URL_PASSWORD.sub(r"\1***@", str(value))
    return text if len(text) <= 300 else text[:299] + "…"


def mask_env(env) -> list:
    """环境变量：名字像密码的值打码，引用 Secret / ConfigMap 的只写引用，URL 里的密码打码"""
    result = []
    for item in _list(env):
        item = _dict(item)
        name = str(item.get("name") or "")
        if item.get("valueFrom"):
            ref = _dict(item["valueFrom"])
            source = next(((key, _dict(value)) for key, value in ref.items() if isinstance(value, dict)), ("", {}))
            result.append({"name": name, "valueFrom": f"{source[0]} {source[1].get('name') or source[1].get('fieldPath') or ''}"
                                                       + (f"/{source[1]['key']}" if source[1].get("key") else "")})
        elif _SENSITIVE_NAME.search(name):
            result.append({"name": name, "value": MASK})
        else:
            result.append({"name": name, "value": _mask_text(item.get("value", ""))})
    return result


def mask_args(args) -> list:
    """启动参数：--password xxx、--secret-key=xxx、-Dxxx.password=xxx 这类的值打码"""
    result, hide = [], False
    for item in _list(args):
        text = str(item)
        if hide:
            result.append(MASK)
            hide = False
            continue
        flag, equal, value = text.partition("=")
        if equal and _SENSITIVE_NAME.search(flag):
            result.append(f"{flag}={MASK}")
        elif text.startswith("-") and not equal and _SENSITIVE_NAME.search(text):
            result.append(text)
            hide = True
        else:
            result.append(_mask_text(text))
    return result


def _probe(probe) -> dict | None:
    probe = _dict(probe)
    for key in ("httpGet", "tcpSocket", "grpc"):
        if probe.get(key):
            return {key: probe[key]}
    if probe.get("exec"):
        return {"exec": mask_args(_dict(probe["exec"]).get("command"))}
    return None


def _container_view(container) -> dict:
    container = _dict(container)
    view = {"name": container.get("name"), "image": container.get("image")}
    for key in ("ports",):
        if container.get(key):
            view[key] = container[key]
    if container.get("command"):
        view["command"] = mask_args(container["command"])
    if container.get("args"):
        view["args"] = mask_args(container["args"])
    if container.get("env"):
        view["env"] = mask_env(container["env"])
    if container.get("envFrom"):
        view["envFrom"] = [{key: _dict(value).get("name")} for item in _list(container["envFrom"])
                           for key, value in _dict(item).items() if isinstance(value, dict)]
    for key in ("readinessProbe", "livenessProbe", "startupProbe"):
        probe = _probe(container.get(key))
        if probe:
            view[key] = probe
    return view


def _workload_view(obj) -> dict:
    spec = _spec(obj)
    template = _dict(spec.get("template"))
    pod = _spec(template)
    view = {"replicas": spec.get("replicas"), "selector": _dict(spec.get("selector")).get("matchLabels"),
            "template": {key: value for key, value in (("labels", _meta(template).get("labels")),
                                                       ("annotations", _meta(template).get("annotations"))) if value}}
    for key in ("hostNetwork", "serviceAccountName", "dnsPolicy", "dnsConfig", "hostAliases"):
        if pod.get(key):
            view[key] = pod[key]
    view["containers"] = [_container_view(item) for item in _list(pod.get("containers"))]
    if pod.get("initContainers"):
        view["initContainers"] = [{"name": _dict(item).get("name"), "image": _dict(item).get("image")} for item in pod["initContainers"]]
    volumes = []
    for item in _list(pod.get("volumes")):
        item = _dict(item)
        source = next(((key, value) for key, value in item.items() if key != "name"), (None, None))
        reference = _dict(source[1]).get("name") or _dict(source[1]).get("secretName") or _dict(source[1]).get("claimName") or ""
        volumes.append(f"{item.get('name')}: {source[0]} {reference}".strip())
    if volumes:
        view["volumes"] = volumes
    return {key: value for key, value in view.items() if value not in (None, {}, [])}


def detail_view(kind_key: str, obj) -> dict:
    meta = _meta(obj)
    annotations = {key: _clip(value, 300) for key, value in _dict(meta.get("annotations")).items()
                   if key != "kubectl.kubernetes.io/last-applied-configuration"}
    view = {"kind": obj.get("kind") or KIND_BY_KEY[kind_key].label,
            "metadata": {key: value for key, value in (("name", meta.get("name")), ("namespace", meta.get("namespace")),
                                                       ("labels", meta.get("labels")), ("annotations", annotations or None))
                         if value}}
    if kind_key in WORKLOAD_KINDS:
        view["spec"] = _workload_view(obj)
        status = _dict(obj.get("status"))
        view["status"] = {key: status[key] for key in ("readyReplicas", "replicas", "numberReady", "desiredNumberScheduled") if key in status}
    elif kind_key == "endpoints":
        view["subsets"] = obj.get("subsets") or []
    elif kind_key == "node":
        status = _dict(obj.get("status"))
        view["spec"] = {key: _spec(obj)[key] for key in ("podCIDR", "taints", "unschedulable") if key in _spec(obj)}
        view["status"] = {"addresses": status.get("addresses"), "nodeInfo": {key: _dict(status.get("nodeInfo")).get(key)
                                                                          for key in ("kubeletVersion", "osImage", "containerRuntimeVersion")}}
    else:
        view["spec"] = obj.get("spec") or {}
        status = _dict(obj.get("status"))
        if kind_key == "service" and status.get("loadBalancer"):
            view["status"] = {"loadBalancer": status["loadBalancer"]}
        elif kind_key == "k8s_gateway" and status.get("addresses"):
            view["status"] = {"addresses": status["addresses"]}
    return view


def dump_yaml(value) -> str:
    try:
        text = yaml.safe_dump(value, allow_unicode=True, sort_keys=False, width=160, default_flow_style=False)
    except yaml.YAMLError:
        text = str(value)
    return text if len(text) <= MAX_GET_CHARS else text[:MAX_GET_CHARS] + "\n…（太长，已截断）"


class DeepTools:
    """深度分析的 k8s_list / k8s_get：已经读到的类型用读到的对象（几秒前的状态），其余的现查"""

    def __init__(self, inv: Inventory, reader: ClusterReader):
        self.inv, self.reader = inv, reader
        self.index = Index(inv)

    @staticmethod
    def describe(name: str, args) -> str:
        """给状态行看的一句话"""
        args = _dict(args)
        kind = KIND_BY_KEY.get(str(args.get("kind")))
        label = kind.label if kind else ("CoreDNS 配置" if args.get("kind") == "coredns" else str(args.get("kind") or "资源"))
        if name == "k8s_get":
            target = "/".join(str(args[key]) for key in ("namespace", "name") if args.get(key))
            return f"{label} {target}".strip()
        scope = [f"命名空间 {args['namespace']}" if args.get("namespace") else "", f"名称含 {args['name_contains']}" if args.get("name_contains") else ""]
        scope = "，".join(part for part in scope if part)
        return f"{label} 列表" + (f"（{scope}）" if scope else "")

    async def run(self, name: str, args) -> str:
        if not isinstance(args, dict):
            raise ToolArgumentError("参数要是对象")
        if name == "k8s_list":
            return await self.list(args)
        if name == "k8s_get":
            return await self.get(args)
        raise ToolArgumentError("只有 k8s_list 和 k8s_get 两个工具")

    @staticmethod
    def _namespace(args, required=False) -> str | None:
        namespace = args.get("namespace")
        if namespace in (None, ""):
            if required:
                raise ToolArgumentError("要带 namespace")
            return None
        if not valid_name(namespace):
            raise ToolArgumentError("namespace 不合法")
        return namespace

    async def _objects(self, kind: Kind, namespace: str | None) -> list | str:
        if kind.key in self.inv.items:
            return [obj for obj in self.inv.items[kind.key] if namespace is None or _ns(obj) == namespace]
        if kind.collect:
            return f"{kind.label}：{self.inv.missing.get(kind.key, '没有读取')}"
        version = kind.version
        try:
            items, capped = await self.reader.list(kind_path(kind, version, namespace), kind.page, max_items=MAX_LIST_OBJECTS + 1)
        except ReadError as exc:
            return f"{kind.label}：{_reason(exc)}"
        return items

    async def list(self, args) -> str:
        kind = KIND_BY_KEY.get(args.get("kind"))
        if kind is None:
            raise ToolArgumentError(f"kind 只能是 {', '.join(LIST_KINDS)}")
        namespace = self._namespace(args, required=kind.key == "endpoints")
        if namespace and not kind.namespaced:
            namespace = None
        contains = args.get("name_contains")
        if contains is not None and (not isinstance(contains, str) or len(contains) > 100):
            raise ToolArgumentError("name_contains 要是 100 字以内的文字")
        objs = await self._objects(kind, namespace)
        if isinstance(objs, str):
            return objs
        if contains:
            objs = [obj for obj in objs if contains.lower() in _name(obj).lower()]
        objs = _sorted(objs)
        if not objs:
            return f"没有符合条件的 {kind.label}"
        lines = []
        for obj in objs[:MAX_LIST_OBJECTS]:
            lines += RENDERERS[kind.key](obj, self.index, FULL)
        if len(objs) > MAX_LIST_OBJECTS:
            lines.append(f"… 还有 {len(objs) - MAX_LIST_OBJECTS} 个没有列出，用 namespace / name_contains 缩小范围")
        header = f"{kind.label} {len(objs)} 个" + ("（匹配写法：= 精确，^ 前缀，~ 正则）" if kind.key in ("virtualservice", "httproute") else "")
        return "\n".join([header, *lines])

    async def get(self, args) -> str:
        key = args.get("kind")
        if key == "coredns":
            if self.inv.coredns is None:
                return f"没有读到 CoreDNS 配置：{self.inv.coredns_missing or '没有 Corefile'}"
            return self.inv.coredns
        kind = KIND_BY_KEY.get(key)
        if kind is None:
            raise ToolArgumentError(f"kind 只能是 {', '.join(GET_KINDS)}")
        name = args.get("name")
        if not valid_name(name):
            raise ToolArgumentError("要带合法的 name")
        namespace = self._namespace(args, required=kind.namespaced)
        found = None
        if kind.key in self.inv.items:
            found = next((obj for obj in self.inv.items[kind.key] if _name(obj) == name and (not kind.namespaced or _ns(obj) == namespace)), None)
        if found is None:
            version = kind.version or self.inv.versions.get(kind.group)
            if not version:
                return f"{kind.label}：{self.inv.missing.get(kind.key, '未安装')}"
            try:
                found = await self.reader.get(kind_path(kind, version, namespace, name))
            except ReadError as exc:
                return f"没有找到 {kind.label} {namespace + '/' if namespace else ''}{name}" if exc.code == "not_found" else f"{kind.label}：{_reason(exc)}"
            if not isinstance(found, dict):
                return f"{kind.label} 返回格式不对"
        return dump_yaml(detail_view(kind.key, found))
