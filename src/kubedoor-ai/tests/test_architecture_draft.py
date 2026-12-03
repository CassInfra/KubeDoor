"""网络架构说明的「AI 优化」摘要和「AI 生成明细」：architecture_inventory.py、architecture_draft.py 和两个 HTTP 接口。

用假的网关（k8s_call 按路径返回准备好的对象）和假模型，不连真实集群和模型服务。
"""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field
from starlette.testclient import TestClient

from fakes import RecordingDeepSeek
from kubedoor_ai import architecture_draft as draft
from kubedoor_ai import architecture_inventory as inventory
from kubedoor_ai.architecture_inventory import ClusterReader, DeepTools, Inventory, ReadError, ToolArgumentError
from kubedoor_ai.domain import AIError, Identity
from kubedoor_ai.http import create_app
from kubedoor_ai.runtime import build_turn_context
from kubedoor_ai.service import Service

SHARED = {"base_url": "https://shared.example/v1", "api_key": "shared-model-key", "model": "deepseek-chat"}
ADMIN = {"X-Kubedoor-Token": "internal", "X-User-Name": "root", "X-User-Permission": "admin"}
ROOT = Identity("root", "admin")
BOTH = {"agent": {"online": True, "ai_tools": True}, "direct": {"configured": True}}
CLUSTER = {"env": "prod-a", "online": True, "ai_tools": True, "configured": True, "aliases": ["生产A"]}
COREFILE = ".:53 {\n    hosts {\n      10.0.0.8 legacy.example.com\n      fallthrough\n    }\n    forward . /etc/resolv.conf\n}"


def meta(name, namespace=None, **extra):
    return {"name": name, **({"namespace": namespace} if namespace else {}), **extra}


def deployment(name, namespace, labels, image, ports=(), replicas=2, ready=None, env=None, args=None, containers=None):
    container = {"name": name, "image": image, "ports": [{"containerPort": port, "name": "http"} for port in ports]}
    if env is not None:
        container["env"] = env
    if args is not None:
        container["args"] = args
    return {"kind": "Deployment", "metadata": meta(name, namespace, managedFields=[{"manager": "kubectl"}],
                                                   annotations={"kubectl.kubernetes.io/last-applied-configuration": "{...}"}),
            "spec": {"replicas": replicas, "selector": {"matchLabels": labels},
                     "template": {"metadata": {"labels": labels}, "spec": {"containers": containers or [container]}}},
            "status": {"readyReplicas": replicas if ready is None else ready}}


def service(name, namespace, selector=None, ports=((80, None),), kind=None, lb=None, **spec):
    body = {"selector": selector, "ports": [{"port": port, **({"targetPort": target} if target else {})} for port, target in ports],
            **spec}
    if kind:
        body["type"] = kind
    obj = {"kind": "Service", "metadata": meta(name, namespace), "spec": {key: value for key, value in body.items() if value is not None}}
    if lb:
        obj["status"] = {"loadBalancer": {"ingress": [{"ip": lb}]}}
    return obj


def cluster_objects():
    """一个小集群：Istio 入口网关 → shop.example.com 的 VirtualService → api / web；另有一个旧 Ingress、一个 ServiceEntry"""
    return {
        "/api/v1/namespaces": [{"metadata": meta("istio-system")}, {"metadata": meta("shop", labels={"istio-injection": "enabled"})},
                               {"metadata": meta("kube-system")}, {"metadata": meta("legacy")}],
        "/apis/networking.istio.io": {"kind": "APIGroup", "preferredVersion": {"groupVersion": "networking.istio.io/v1", "version": "v1"}},
        "/apis/security.istio.io": {"kind": "APIGroup", "versions": [{"version": "v1"}]},
        "/apis/networking.istio.io/v1/gateways": [
            {"metadata": meta("ext-gw", "istio-system"),
             "spec": {"selector": {"istio": "ingressgateway"},
                      "servers": [{"port": {"number": 443, "protocol": "HTTPS"}, "hosts": ["shop.example.com"],
                                   "tls": {"mode": "SIMPLE", "credentialName": "shop-cert"}}]}}],
        "/apis/networking.istio.io/v1/virtualservices": [
            {"metadata": meta("shop", "shop"),
             "spec": {"hosts": ["shop.example.com"], "gateways": ["istio-system/ext-gw"],
                      "http": [{"name": "api", "match": [{"uri": {"prefix": "/api/"}}, {"headers": {"x-env": {"exact": "gray"}}}],
                                "rewrite": {"uri": "/"}, "timeout": "30s", "retries": {"attempts": 3},
                                "route": [{"destination": {"host": "api", "port": {"number": 8080}}, "weight": 90},
                                          {"destination": {"host": "api-canary.shop.svc.cluster.local", "port": {"number": 8080}}, "weight": 10}]},
                               {"route": [{"destination": {"host": "web.shop.svc.cluster.local"}}]}]}},
            {"metadata": meta("pay", "shop"),
             "spec": {"hosts": ["api.pay.example.com"], "http": [{"route": [{"destination": {"host": "api.pay.example.com"}}]}]}}],
        "/apis/networking.istio.io/v1/destinationrules": [
            {"metadata": meta("api", "shop"), "spec": {"host": "api", "subsets": [{"name": "v1", "labels": {"version": "v1"}}],
                                                       "trafficPolicy": {"tls": {"mode": "ISTIO_MUTUAL"}, "outlierDetection": {"consecutive5xxErrors": 5}}}}],
        "/apis/networking.istio.io/v1/serviceentries": [
            {"metadata": meta("pay", "shop"), "spec": {"hosts": ["api.pay.example.com"], "location": "MESH_EXTERNAL", "resolution": "DNS",
                                                       "ports": [{"number": 443, "protocol": "TLS"}]}}],
        "/apis/networking.istio.io/v1/sidecars": [],
        "/apis/networking.istio.io/v1/envoyfilters": [],
        "/apis/security.istio.io/v1/peerauthentications": [{"metadata": meta("default", "istio-system"), "spec": {"mtls": {"mode": "STRICT"}}}],
        "/apis/security.istio.io/v1/authorizationpolicies": {"__result__": {"success": False, "error": {"code": "FORBIDDEN", "status": 403,
                                                                                                      "message": "forbidden"}}},
        "/apis/networking.k8s.io/v1/ingressclasses": [{"metadata": meta("nginx", annotations={"ingressclass.kubernetes.io/is-default-class": "true"}),
                                                       "spec": {"controller": "k8s.io/ingress-nginx"}}],
        "/apis/networking.k8s.io/v1/ingresses": [
            {"metadata": meta("old", "legacy", annotations={"nginx.ingress.kubernetes.io/rewrite-target": "/$2"}),
             "spec": {"ingressClassName": "nginx", "tls": [{"hosts": ["old.example.com"], "secretName": "old-tls"}],
                      "rules": [{"host": "old.example.com", "http": {"paths": [
                          {"path": "/", "pathType": "Prefix", "backend": {"service": {"name": "old-web", "port": {"number": 80}}}}]}}]}}],
        "/api/v1/services": [
            service("istio-ingressgateway", "istio-system", {"istio": "ingressgateway"}, ((443, 8443),), "LoadBalancer", "1.2.3.4"),
            service("api", "shop", {"app": "api"}, ((8080, None),)),
            service("web", "shop", {"app": "web"}, ((80, 3000),)),
            service("redis", "shop", {"app": "redis"}, ((6379, None),), clusterIP="None"),
            service("db", "shop", None, ((3306, None),), "ExternalName", externalName="db.internal.example.com"),
            service("old-web", "legacy", {"app": "old-web"}),
            service("kube-dns", "kube-system", {"k8s-app": "kube-dns"}, ((53, None),)),
        ],
        "/apis/apps/v1/deployments": [
            deployment("istio-ingressgateway", "istio-system", {"istio": "ingressgateway"}, "docker.io/istio/proxyv2:1.22.1",
                       containers=[{"name": "istio-proxy", "image": "docker.io/istio/proxyv2:1.22.1"}]),
            deployment("api", "shop", {"app": "api", "version": "v1"}, "registry.example.com/shop/api:1.4.2", (8080,), 3,
                       env=[{"name": "ORDER_URL", "value": "http://order.shop:8080"}, {"name": "DB_PASSWORD", "value": "[REDACTED]"},
                            {"name": "MYSQL_PWD", "value": "hunter2"}, {"name": "JDBC_URL", "value": "jdbc:mysql://root:s3cret@db:3306/shop"},
                            {"name": "TOKEN_REF", "valueFrom": {"secretKeyRef": {"name": "api-secret", "key": "token"}}}],
                       args=["--db-password", "abc", "--port=8080", "--api-key=xyz", "-Dspring.datasource.password=p1"]),
            deployment("web", "shop", {"app": "web"}, "registry.example.com/shop/web:2.0", (3000,), 2, ready=1),
            deployment("worker", "shop", {"app": "worker"}, "registry.example.com/shop/worker:7", replicas=1),
            deployment("old-web", "legacy", {"app": "old-web"}, "nginx:1.25", (80,)),
            deployment("coredns", "kube-system", {"k8s-app": "kube-dns"}, "coredns/coredns:1.11", (53,)),
        ],
        "/apis/apps/v1/statefulsets": [],
        "/apis/apps/v1/daemonsets": [],
        "/apis/networking.k8s.io/v1/networkpolicies": [],
        "/api/v1/namespaces/kube-system/configmaps/coredns": {"data": {"Corefile": COREFILE, "custom.hosts": "x"}},
        "/api/v1/namespaces/shop/endpoints": [{"metadata": meta("api", "shop"), "subsets": [
            {"addresses": [{"ip": "10.1.0.5", "targetRef": {"name": "api-7d9-abc"}}], "ports": [{"port": 8080, "name": "http"}]}]}],
    }


class FakeGateway:
    """k8s_call 按路径返回准备好的对象（列表按 limit / continue 分页）；master 记下审计和日志源请求"""

    def __init__(self, objects=None):
        self.objects = cluster_objects() if objects is None else objects
        self.calls = []
        self.master_calls = []
        self.agent_down = False
        self.direct_down = False
        self.closed = 0
        self.log_sources = [{"id": "ingress", "name": "入口网关访问日志", "kind": "access", "target": "logs.ingress",
                             "description": "Istio 入口网关的访问日志", "binding_note": ""}]

    async def k8s_call(self, ctx, source, arguments, call_id, phase="execute", approved=False, timeout=60, expected=None, ops=None):
        assert arguments["method"] == "GET" and phase == "execute" and not approved and ops is None
        assert call_id.startswith(ctx.run["id"]) and ctx.run["scope"]["env"] == "prod-a"
        path, query = arguments["path"], dict(arguments.get("query") or {})
        self.calls.append((source, path, query))
        if (source == "agent" and self.agent_down) or (source == "direct" and self.direct_down):
            raise AIError("KubeDoor 接口暂不可用", 502, "upstream_error")
        value = self.objects.get(path)
        if value is None:
            return {"success": False, "error": {"code": "NOT_FOUND", "status": 404, "message": f"{path} not found"}}
        if callable(value):
            return value(source, query)
        if isinstance(value, dict) and "__result__" in value:
            return copy.deepcopy(value["__result__"])
        if isinstance(value, list):
            start, limit = int(query.get("continue") or 0), int(query.get("limit") or len(value) or 1)
            rest = start + limit < len(value)
            return {"success": True, "data": {"items": copy.deepcopy(value[start:start + limit]),
                                               "metadata": {"continue": str(start + limit) if rest else ""}}}
        return {"success": True, "data": copy.deepcopy(value)}

    async def master(self, identity, method, path, params=None, body=None, allow_failure=False):
        self.master_calls.append((method, path, params, copy.deepcopy(body)))
        if path == "/api/ai/internal/logs/sources":
            return {"success": True, "data": {"env": params["env"], "sources": copy.deepcopy(self.log_sources)}}
        return {"success": True}

    async def close_context(self, ctx):
        self.closed += 1


class StreamModel(BaseChatModel):
    """按顺序回答：字符串列表 = 分几段流式输出；AIMessage = 整条回答（可带工具调用）；Exception = 抛出（列表里也可以放）"""
    script: list = Field(default_factory=list)
    requests: list = Field(default_factory=list)
    bound: list = Field(default_factory=list)
    delay: float = 0

    @property
    def _llm_type(self):
        return "architecture-test-model"

    def bind_tools(self, tools, **kwargs):
        self.bound.append(tools)
        return self

    def _next(self, messages):
        self.requests.append(messages)
        assert self.script, "预设回答已用完"
        return self.script.pop(0)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        reply = self._next(messages)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, list):
            reply = AIMessage(content="".join(reply))
        return ChatResult(generations=[ChatGeneration(message=reply)])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        if self.delay:
            await asyncio.sleep(self.delay)
        return self._generate(messages, stop, run_manager, **kwargs)

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        reply = self._next(messages)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, AIMessage):
            yield ChatGenerationChunk(message=AIMessageChunk(
                content=reply.content, tool_call_chunks=[{"name": call["name"], "args": json.dumps(call["args"]), "id": call["id"],
                                                          "index": index, "type": "tool_call_chunk"} for index, call in enumerate(reply.tool_calls)]))
            return
        for part in reply:
            if isinstance(part, Exception):
                raise part
            if self.delay:
                await asyncio.sleep(self.delay)
            yield ChatGenerationChunk(message=AIMessageChunk(content=part))


def make_service(gateway, model, *, settings=SHARED, cluster=CLUSTER):
    svc = Service.__new__(Service)
    svc.shared_settings = lambda: None if settings is None else dict(settings)
    svc.gateway = gateway
    used = []
    svc.runtime = SimpleNamespace(model_factory=lambda provider: used.append(provider) or model)

    async def ensure_env(identity, env):
        if cluster is None or env != cluster["env"]:
            raise AIError("集群未登记或无法确认集群身份", 404, "cluster_not_found")
        return dict(cluster)
    svc.ensure_env = ensure_env
    return svc, used


def sse(text):
    """把 SSE 文本拆成 [(事件, 数据)]；心跳注释跳过"""
    result = []
    for block in text.split("\n\n"):
        lines = [line for line in block.split("\n") if line and not line.startswith(":")]
        if lines:
            kind = next(line[len("event: "):] for line in lines if line.startswith("event: "))
            result.append((kind, json.loads(next(line[len("data: "):] for line in lines if line.startswith("data: ")))))
    return result


def document(events):
    return "".join(data["text"] for kind, data in events if kind == "delta")


@pytest.fixture(autouse=True)
def reset_active():
    draft._active.clear()
    yield
    draft._active.clear()


async def collected(objects=None):
    gateway = FakeGateway(objects)
    reader = ClusterReader(gateway, ROOT, "prod-a", BOTH)
    progress = []

    async def report(text):
        progress.append(text)
    inv = await inventory.collect(reader, report)
    return inv, gateway, reader, progress


# ---------------------------------------------------------------------------
# 读集群
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reader_prefers_agent_and_falls_back_to_kubeconfig_for_later_calls():
    gateway = FakeGateway()
    reader = ClusterReader(gateway, ROOT, "prod-a", BOTH)
    assert reader.available == ["agent", "direct"] and reader.preferred == "agent"
    items, capped = await reader.list("/api/v1/namespaces", 2)
    assert [item["metadata"]["name"] for item in items] == ["istio-system", "shop", "kube-system", "legacy"] and not capped
    assert [(call[0], call[2]) for call in gateway.calls] == [("agent", {"limit": 2}), ("agent", {"limit": 2, "continue": "2"})]
    # Agent 掉线：这一次换 AI Kubeconfig，之后都先走它
    gateway.agent_down = True
    await reader.get("/apis/networking.istio.io")
    await reader.get("/apis/security.istio.io")
    assert [call[0] for call in gateway.calls[2:]] == ["agent", "direct", "direct"]
    assert reader.available == ["direct", "agent"] and reader.counts == {"agent": 2, "direct": 2}
    assert "KubeDoor 接口暂不可用" in reader.failures["agent"]


@pytest.mark.asyncio
async def test_reader_does_not_switch_channels_for_kubernetes_answers():
    gateway = FakeGateway()
    reader = ClusterReader(gateway, ROOT, "prod-a", BOTH)
    with pytest.raises(ReadError) as missing:
        await reader.get("/apis/gateway.networking.k8s.io")
    with pytest.raises(ReadError) as forbidden:
        await reader.list("/apis/security.istio.io/v1/authorizationpolicies", 100)
    assert (missing.value.code, forbidden.value.code) == ("not_found", "forbidden")
    assert [call[0] for call in gateway.calls] == ["agent", "agent"] and reader.available == ["agent", "direct"]


@pytest.mark.asyncio
async def test_reader_reports_both_channels_when_neither_works():
    gateway = FakeGateway()
    gateway.agent_down = gateway.direct_down = True
    reader = ClusterReader(gateway, ROOT, "prod-a", BOTH)
    with pytest.raises(ReadError) as failure:
        await reader.get("/api/v1/namespaces")
    assert failure.value.code == "cluster_unreachable"
    assert "Agent：" in str(failure.value) and "AI Kubeconfig：" in str(failure.value)
    # 没有可用通道（Agent 离线或旧版本、没配 kubeconfig）
    offline = ClusterReader(gateway, ROOT, "prod-a", {"agent": {"online": True, "ai_tools": False}, "direct": {"configured": False}})
    assert offline.available == []
    with pytest.raises(ReadError, match="Agent 不在线") as unreachable:
        await offline.get("/api/v1/namespaces")
    assert unreachable.value.code == "cluster_unreachable"


@pytest.mark.asyncio
async def test_reader_errors_without_status_count_as_channel_problems():
    """Agent 超时、拒绝执行这类没有 HTTP 状态码的失败算通道的问题：换另一个通道"""
    objects = cluster_objects()
    objects["/api/v1/services"] = lambda source, query: ({"success": False, "error": {"code": "TIMEOUT", "message": "Operation timed out"}}
                                                         if source == "agent" else
                                                         {"success": True, "data": {"items": [], "metadata": {}}})
    gateway = FakeGateway(objects)
    reader = ClusterReader(gateway, ROOT, "prod-a", BOTH)
    assert await reader.list("/api/v1/services", 200) == ([], False)
    assert [call[0] for call in gateway.calls] == ["agent", "direct"] and reader.failures == {"agent": "Operation timed out"}


@pytest.mark.asyncio
async def test_reader_shrinks_pages_when_the_agent_result_is_too_large():
    seen = []

    def services(source, query):
        seen.append((source, query["limit"]))
        if query["limit"] > 50:
            # 和 Agent 的 _encode_response 一样：成功的大结果保留 success，只把 data 换成 omitted
            return {"success": True, "truncated": True, "data": {"omitted": True, "reason": "工具结果超过 8 MiB"}, "error": None}
        return {"success": True, "data": {"items": [{"metadata": meta("a", "x")}], "metadata": {}}}
    objects = cluster_objects()
    objects["/api/v1/services"] = services
    # 只有 Agent：同一页减半重试
    reader = ClusterReader(FakeGateway(objects), ROOT, "prod-a", {"agent": {"online": True, "ai_tools": True}})
    items, _ = await reader.list("/api/v1/services", 200)
    assert len(items) == 1 and seen == [("agent", 200), ("agent", 100), ("agent", 50)]
    # 有直连时这一页直接换直连，Agent 不往后排
    seen.clear()

    def big_on_agent(source, query):
        seen.append(source)
        if source == "agent":
            return {"success": True, "truncated": True, "data": {"omitted": True}, "error": None}
        return {"success": True, "data": {"items": [], "metadata": {}}}
    objects["/api/v1/services"] = big_on_agent
    reader = ClusterReader(FakeGateway(objects), ROOT, "prod-a", BOTH)
    await reader.list("/api/v1/services", 200)
    assert seen == ["agent", "direct"] and reader.available == ["agent", "direct"]


@pytest.mark.asyncio
async def test_reader_restarts_the_list_once_when_the_continue_token_expired():
    pages = {"": {"items": [{"metadata": meta("a")}], "metadata": {"continue": "t1"}}}
    expired = []

    def namespaces(source, query):
        token = query.get("continue", "")
        if token == "t1" and not expired:
            expired.append(token)
            return {"success": False, "error": {"code": "API_ERROR", "status": 410, "message": "Expired"}}
        if token == "t1":
            return {"success": True, "data": {"items": [{"metadata": meta("b")}], "metadata": {}}}
        return {"success": True, "data": pages[""]}
    objects = {"/api/v1/namespaces": namespaces}
    reader = ClusterReader(FakeGateway(objects), ROOT, "prod-a", BOTH)
    items, _ = await reader.list("/api/v1/namespaces", 1)
    assert [item["metadata"]["name"] for item in items] == ["a", "b"]


@pytest.mark.asyncio
async def test_reader_stops_when_the_task_was_cancelled():
    """kubeconfig 直连的执行器会接住 CancelledError 返回 CANCELLED：读取器自己检查任务有没有被取消，不换通道接着读"""
    gateway = FakeGateway()
    started = asyncio.Event()

    async def slow_call(ctx, source, arguments, call_id, **kwargs):
        gateway.calls.append((source, arguments["path"], {}))
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            return {"success": False, "error": {"code": "CANCELLED", "message": "Operation cancelled"}}
        return {"success": True, "data": {}}
    gateway.k8s_call = slow_call
    reader = ClusterReader(gateway, ROOT, "prod-a", {"direct": {"configured": True}, "agent": {"online": True, "ai_tools": True}})
    task = asyncio.create_task(reader.get("/api/v1/namespaces"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(gateway.calls) == 1


@pytest.mark.asyncio
async def test_collect_reads_the_fixed_list_and_records_what_is_missing():
    inv, gateway, reader, progress = await collected()
    assert inv.versions == {"networking.istio.io": "v1", "security.istio.io": "v1", "gateway.networking.k8s.io": None}
    assert len(inv.items["virtualservice"]) == 2 and len(inv.items["deployment"]) == 6
    assert inv.missing == {"authorizationpolicy": "无权限", "k8s_gateway": "未安装", "httproute": "未安装"}
    assert inv.coredns == COREFILE and inv.coredns_files == ["custom.hosts"]
    # 读到就去掉 managedFields 和 last-applied 注解（省内存）
    assert all("managedFields" not in obj["metadata"] and "kubectl.kubernetes.io/last-applied-configuration" not in
               obj["metadata"].get("annotations", {}) for obj in inv.items["deployment"])
    assert progress[0] == "正在读取 命名空间（1/19）…" and progress[-1] == "正在读取 CoreDNS 配置（19/19）…"
    # 不读 Secret，ConfigMap 只读 kube-system/coredns；Endpoints、Node 只给深度分析现查
    paths = [call[1] for call in gateway.calls]
    assert not any("/secrets" in path for path in paths)
    assert [path for path in paths if "configmaps" in path] == ["/api/v1/namespaces/kube-system/configmaps/coredns"]
    assert not any(path.endswith(("/endpoints", "/nodes")) for path in paths)
    assert {call[0] for call in gateway.calls} == {"agent"}


@pytest.mark.asyncio
async def test_collect_raises_when_the_cluster_cannot_be_reached_at_all():
    gateway = FakeGateway()
    gateway.agent_down = gateway.direct_down = True
    reader = ClusterReader(gateway, ROOT, "prod-a", BOTH)
    with pytest.raises(ReadError) as failure:
        await inventory.collect(reader, lambda text: asyncio.sleep(0))
    assert failure.value.code == "cluster_unreachable"


@pytest.mark.asyncio
async def test_collect_keeps_what_it_read_when_the_cluster_goes_away_midway():
    objects = cluster_objects()
    gateway = FakeGateway(objects)
    original = gateway.k8s_call

    async def flaky(ctx, source, arguments, call_id, **kwargs):
        if arguments["path"].startswith("/apis/networking.k8s.io"):
            gateway.agent_down = gateway.direct_down = True
        return await original(ctx, source, arguments, call_id, **kwargs)
    gateway.k8s_call = flaky
    reader = ClusterReader(gateway, ROOT, "prod-a", BOTH)
    inv = await inventory.collect(reader, lambda text: asyncio.sleep(0))
    assert inv.items["virtualservice"] and "service" not in inv.items
    assert inv.missing["service"] == "集群连不上了，没有读取" and inv.coredns is None
    assert any("集群连不上了" in note for note in inv.notes)


@pytest.mark.asyncio
async def test_collect_caps_huge_lists(monkeypatch):
    monkeypatch.setattr(inventory, "MAX_ITEMS", 3)
    objects = cluster_objects()
    objects["/api/v1/services"] = [service(f"s{i}", "big") for i in range(10)]
    inv, *_ = await collected(objects)
    assert len(inv.items["service"]) == 3 and "service" in inv.capped
    assert any("Service 超过 3 个" in note for note in inv.notes)


# ---------------------------------------------------------------------------
# 整理
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_digest_links_entrances_routes_services_and_workloads():
    inv, *_ = await collected()
    text, notes = inventory.render_digest(inv, 120000)
    assert notes == []
    lines = text.splitlines()
    # 入口：LB 地址、端口；Istio Gateway 对上入口网关的工作负载和 Service
    assert any(line.startswith("- istio-system/istio-ingressgateway LoadBalancer 地址 1.2.3.4 端口 443→8443") for line in lines)
    assert ("- istio-system/ext-gw selector{istio=ingressgateway} → 入口网关 deploy istio-system/istio-ingressgateway（2/2），"
            "Service istio-system/istio-ingressgateway LoadBalancer 地址 1.2.3.4 端口 443→8443") in text
    assert "  443/HTTPS hosts[shop.example.com] TLS SIMPLE 证书 shop-cert" in lines
    # 路由：匹配条件、权重、目标落到的工作负载；集群里没有的 Service、ServiceEntry 标出来
    assert ("  http#1 api：匹配 uri^/api/ 或 header[x-env]=gray → api:8080 90%（deploy/api（3/3）），"
            "api-canary.shop.svc.cluster.local:8080 10%（集群里没有这个 Service）；改写 uri=/；超时 30s；重试 3 次") in lines
    assert "  http#2：匹配 全部 → web.shop.svc.cluster.local（deploy/web（1/2））" in lines
    assert "  http#1：匹配 全部 → api.pay.example.com（ServiceEntry shop/pay）" in lines
    assert "  old.example.com/(Prefix) → old-web:80（deploy/old-web（2/2））" in lines
    assert "- nginx controller=k8s.io/ingress-nginx 默认" in lines
    # 策略、CoreDNS
    assert "- shop/api host=api 子集[v1{version=v1}] TLS ISTIO_MUTUAL 熔断（outlierDetection）" in lines
    assert any(line.startswith("- shop/pay hosts[api.pay.example.com] MESH_EXTERNAL 解析 DNS 端口[443/TLS]") for line in lines)
    assert "- istio-system/default selector{} mTLS STRICT" in lines
    assert "10.0.0.8 legacy.example.com" in text
    # 服务：路由用到的在前，工作负载的镜像、端口、sidecar；ExternalName；headless；没选中工作负载的
    services = text[text.index("## 服务"):]
    assert services.index("shop/api ClusterIP") < services.index("shop/redis ClusterIP（headless）")
    assert "  → deploy/api（3/3） 镜像 api:1.4.2 端口 8080/http sidecar" in lines
    assert "- shop/db ExternalName → db.internal.example.com 端口 3306" in lines
    assert "- deploy shop/worker（2/1） 镜像 worker:7 sidecar" not in lines   # worker 只有 1 个副本
    assert "- deploy shop/worker（1/1） 镜像 worker:7 sidecar" in lines
    # 入口网关自己就是代理，不标 sidecar；概况里写出没读到的
    assert "  → deploy/istio-ingressgateway（2/2）" in lines
    assert "- 没读到：AuthorizationPolicy（无权限）" in lines
    # 环境变量和启动参数不进清单
    assert "ORDER_URL" not in text and "hunter2" not in text and "--db-password" not in text


def big_inventory(services=400, rules=30):
    inv = Inventory("prod-a", observed_at="2026-12-03 10:00")
    inv.versions = {"networking.istio.io": "v1"}
    inv.items = {
        "namespace": [{"metadata": meta(f"ns{i}")} for i in range(20)],
        "service": [service(f"svc-{i}", f"ns{i % 20}", {"app": f"app-{i}"}, ((8080, 8080),)) for i in range(services)],
        "deployment": [deployment(f"app-{i}", f"ns{i % 20}", {"app": f"app-{i}"}, f"registry.example.com/team/app-{i}:v{i}", (8080,))
                       for i in range(services)],
        "virtualservice": [{"metadata": meta("big", "ns0"), "spec": {
            "hosts": ["big.example.com"], "gateways": ["istio-system/ext-gw"],
            "http": [{"match": [{"uri": {"prefix": f"/p{i}/"}}], "route": [{"destination": {"host": f"svc-{i}.ns{i % 20}.svc.cluster.local"}}]}
                     for i in range(rules)]}}],
    }
    return inv


def test_digest_drops_detail_level_by_level_to_fit_the_budget():
    inv = big_inventory()
    full, notes = inventory.render_digest(inv, 10 ** 7)
    assert notes == [] and "镜像 app-399:v399" in full
    budget = len(full) // 2
    text, notes = inventory.render_digest(inv, budget)
    assert len(text) <= budget and len(notes) == 1 and "为控制发给模型的内容" in notes[0]
    # 路由规则留得最久
    assert "/p29/" in text
    tight, notes = inventory.render_digest(inv, 1500)
    assert len(tight) <= 1500 + len("\n…（已截断）") and tight.endswith("…（已截断）") and "后面的部分被截断了" in notes[0]


def test_levels_shrink_in_order():
    inv = big_inventory()
    index = inventory.Index(inv)
    sizes = [len(inventory.render_inventory(inv, index, detail)) for detail, _ in inventory.LEVELS]
    assert sizes == sorted(sizes, reverse=True) and sizes[-1] < sizes[0] // 3
    smallest = inventory.render_inventory(inv, index, inventory.LEVELS[-1][0])
    assert "… 还有 27 条规则" in smallest and "匹配 " not in smallest
    # 路由用到的 svc-0 ~ svc-29 照常列出，其余按命名空间给数量（ns0 的 20 个里 svc-0、svc-20 在路由上）
    assert "  - ns0：18 个 Service" in smallest and "- ns0/svc-20 ClusterIP" in smallest


def test_overview_lists_domains_and_truncates_when_there_are_too_many():
    inv = big_inventory(services=10, rules=1)
    inv.items["virtualservice"] = [{"metadata": meta(f"vs{i}", "ns0"), "spec": {"hosts": [f"h{i}.example.com"]}} for i in range(300)]
    text, notes = inventory.render_overview(inv, 30000)
    assert "- h0.example.com → VirtualService ns0/vs0（gateways mesh）" in text and notes == []
    text, notes = inventory.render_overview(inv, 6000)
    assert "个域名没列出，用 k8s_list 查看" in text and len(text) <= 6000 + 20 and "域名太多" in notes[0]


def test_masking_of_environment_variables_and_arguments():
    env = inventory.mask_env([
        {"name": "ORDER_URL", "value": "http://order.shop:8080"}, {"name": "MYSQL_PWD", "value": "hunter2"},
        {"name": "APP_KEY", "value": "k1"}, {"name": "KEYCLOAK_URL", "value": "https://sso.example.com"},
        {"name": "JDBC_URL", "value": "jdbc:mysql://root:s3cret@db:3306/shop"},
        {"name": "TOKEN_REF", "valueFrom": {"secretKeyRef": {"name": "api-secret", "key": "token"}}}])
    assert env == [{"name": "ORDER_URL", "value": "http://order.shop:8080"}, {"name": "MYSQL_PWD", "value": "[已打码]"},
                   {"name": "APP_KEY", "value": "[已打码]"}, {"name": "KEYCLOAK_URL", "value": "https://sso.example.com"},
                   {"name": "JDBC_URL", "value": "jdbc:mysql://root:***@db:3306/shop"},
                   {"name": "TOKEN_REF", "valueFrom": "secretKeyRef api-secret/token"}]
    assert inventory.mask_args(["--db-password", "abc", "--port=8080", "--api-key=xyz", "-Dspring.datasource.password=p1", "run"]) == [
        "--db-password", "[已打码]", "--port=8080", "--api-key=[已打码]", "-Dspring.datasource.password=[已打码]", "run"]


# ---------------------------------------------------------------------------
# 深度分析的工具
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_deep_tools_list_and_get_from_what_was_read():
    inv, gateway, reader, _ = await collected()
    tools = DeepTools(inv, reader)
    before = len(gateway.calls)
    listed = await tools.run("k8s_list", {"kind": "service", "namespace": "shop", "name_contains": "A"})
    assert listed.splitlines()[0] == "Service 1 个" and "- shop/api ClusterIP" in listed
    vs = await tools.run("k8s_list", {"kind": "virtualservice"})
    assert vs.startswith("VirtualService 2 个（匹配写法") and "api-canary" in vs
    detail = await tools.run("k8s_get", {"kind": "deployment", "namespace": "shop", "name": "api"})
    assert "ORDER_URL" in detail and "http://order.shop:8080" in detail
    assert "hunter2" not in detail and "s3cret" not in detail and "abc" not in detail and "p1" not in detail
    assert "managedFields" not in detail and "last-applied-configuration" not in detail
    assert await tools.run("k8s_get", {"kind": "coredns"}) == COREFILE
    assert await tools.run("k8s_list", {"kind": "authorizationpolicy"}) == "AuthorizationPolicy：无权限"
    assert await tools.run("k8s_list", {"kind": "httproute"}) == "HTTPRoute：未安装"
    assert len(gateway.calls) == before   # 都用读到的对象，没有再访问集群


@pytest.mark.asyncio
async def test_deep_tools_read_live_for_endpoints_and_missing_objects():
    inv, gateway, reader, _ = await collected()
    tools = DeepTools(inv, reader)
    endpoints = await tools.run("k8s_list", {"kind": "endpoints", "namespace": "shop"})
    assert "- shop/api [10.1.0.5(api-7d9-abc)] 端口[8080/http]" in endpoints
    assert gateway.calls[-1][1] == "/api/v1/namespaces/shop/endpoints"
    missing = await tools.run("k8s_get", {"kind": "virtualservice", "namespace": "shop", "name": "nope"})
    assert missing == "没有找到 VirtualService shop/nope"
    assert gateway.calls[-1][1] == "/apis/networking.istio.io/v1/namespaces/shop/virtualservices/nope"
    for name, args, message in [
        ("k8s_list", {"kind": "endpoints"}, "要带 namespace"),
        ("k8s_list", {"kind": "pods"}, "kind 只能是"),
        ("k8s_get", {"kind": "service", "namespace": "shop", "name": "../secrets/x"}, "合法的 name"),
        ("k8s_get", {"kind": "service", "namespace": "Shop!", "name": "api"}, "namespace 不合法"),
        ("k8s_exec", {}, "只有 k8s_list 和 k8s_get"),
    ]:
        with pytest.raises(ToolArgumentError, match=message):
            await tools.run(name, args)
    assert DeepTools.describe("k8s_get", {"kind": "virtualservice", "namespace": "shop", "name": "shop"}) == "VirtualService shop/shop"
    assert DeepTools.describe("k8s_list", {"kind": "service", "namespace": "shop"}) == "Service 列表（命名空间 shop）"


# ---------------------------------------------------------------------------
# 生成明细（HTTP + SSE）
# ---------------------------------------------------------------------------

def post_draft(client, body=None, headers=ADMIN):
    return client.post("/api/ai/cluster-architecture/draft", headers=headers,
                       json={"env": "prod-a", "mode": "quick", "summary": "公网 CLB → ext-gw → 各服务\nbeta 不在本集群",
                             "architecture": "## 入口\n- 外部 WAF 在集群外（人工补充）", "name": "商城", **(body or {})})


def test_quick_draft_streams_the_document_and_reports_progress():
    gateway = FakeGateway()
    model = StreamModel(script=[["```markdown\n", "## 概览\n- 入口：", "公网 CLB → ext-gw\n", "## 入口\n- WAF 在集群外\n", "```"]])
    svc, used = make_service(gateway, model)
    with TestClient(create_app(svc, token="internal")) as client:
        response = post_draft(client)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream") and response.headers["x-accel-buffering"] == "no"
    events = sse(response.text)
    kinds = [kind for kind, _ in events]
    assert kinds[0] == "start" and kinds[-1] == "done" and "error" not in kinds
    assert events[0][1] == {"env": "prod-a", "mode": "quick", "source": "agent", "model": "deepseek-chat"}
    statuses = [data["text"] for kind, data in events if kind == "status"]
    assert "正在读取 VirtualService（3/19）…" in statuses and "正在整理集群资源…" in statuses and "AI 正在撰写…" in statuses
    # 去掉了包住全文的代码块
    assert document(events) == "## 概览\n- 入口：公网 CLB → ext-gw\n## 入口\n- WAF 在集群外\n"
    done = events[-1][1]
    assert done["chars"] == len(document(events)) and done["truncated"] is False and done["mode"] == "quick"
    assert done["sources"]["agent"] > 10 and done["sources"]["direct"] == 0 and done["tool_calls"] == 0
    # 模型的输入：摘要、原有说明、日志源、整理好的清单；撰写关思考（非 DeepSeek 模型原样）
    system, human = model.requests[0]
    assert "网络架构文档助手" in system.content and "## 待确认" in system.content
    prompt = human.content
    assert "集群：prod-a（别名：生产A）" in prompt and "说明名称：商城" in prompt
    assert "公网 CLB → ext-gw → 各服务\nbeta 不在本集群" in prompt and "外部 WAF 在集群外（人工补充）" in prompt
    assert "- ingress（入口网关访问日志，access）→ logs.ingress：Istio 入口网关的访问日志" in prompt
    assert "## 路由" in prompt and "api-canary.shop.svc.cluster.local:8080 10%（集群里没有这个 Service）" in prompt
    assert "经 Agent" in prompt and "hunter2" not in prompt
    assert [provider.api_key for provider in used] == ["shared-model-key"]
    # 审计只记集群和分析方式；结束后关闭执行器
    audits = [call for call in gateway.master_calls if call[1] == "/api/ai/internal/audit"]
    assert audits == [("POST", "/api/ai/internal/audit", None, {"action": "cluster_architecture.generate", "target": "prod-a",
                                                                  "detail": {"mode": "quick"}})]
    assert gateway.closed == 1 and draft._active == {}
    assert "shared-model-key" not in response.text


def test_deep_draft_lets_the_model_investigate_then_writes_with_a_fresh_request():
    gateway = FakeGateway()
    model = RecordingDeepSeek(model="deepseek-chat", api_key="shared-model-key", base_url="https://shared.example/v1",
                              streaming=True, max_retries=0, script=[
                                  AIMessage(content="先看商城的 VirtualService 和 api 的环境变量", tool_calls=[
                                      {"name": "k8s_get", "args": {"kind": "virtualservice", "namespace": "shop", "name": "shop"}, "id": "call-1"},
                                      {"name": "k8s_get", "args": {"kind": "deployment", "namespace": "shop", "name": "api"}, "id": "call-2"}]),
                                  AIMessage(content="", tool_calls=[{"name": "k8s_list", "args": {"kind": "pods"}, "id": "call-3"}]),
                                  AIMessage(content="调查完成"),
                                  AIMessage(content="## 概览\n- api 调用 order（推断）\n")])
    svc, _ = make_service(gateway, model)
    with TestClient(create_app(svc, token="internal")) as client:
        response = post_draft(client, {"mode": "deep"})
    events = sse(response.text)
    assert [kind for kind, _ in events][-1] == "done", events
    statuses = [data["text"] for kind, data in events if kind == "status"]
    assert "AI 正在分析（第 1 轮）…" in statuses
    assert "AI 正在查看 VirtualService shop/shop…（第 1 次调用）" in statuses
    assert "AI 正在查看 Deployment shop/api…（第 2 次调用）" in statuses
    assert document(events) == "## 概览\n- api 调用 order（推断）\n"
    done = events[-1][1]
    assert done["tool_calls"] == 3 and done["mode"] == "deep"
    investigate, second, third, write = model.payloads
    # 调查：带两个只读工具；输入是概览（域名一览），不是整份清单
    assert [tool["function"]["name"] for tool in investigate["tools"]] == ["k8s_list", "k8s_get"]
    assert "域名一览" in investigate["messages"][1]["content"] and "## 路由" not in investigate["messages"][1]["content"]
    # 工具调用和结果成对写进历史；参数不对的调用把原因告诉模型
    tool_messages = [message for message in third["messages"] if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in tool_messages] == ["call-1", "call-2", "call-3"]
    assert "kind 只能是" in tool_messages[2]["content"] and "ORDER_URL" in tool_messages[1]["content"]
    assert "hunter2" not in json.dumps(model.payloads, ensure_ascii=False)
    # 撰写：新开一次调用，不带工具、关思考，输入里有整份清单和调查记录、调查笔记
    assert "tools" not in write and write["extra_body"] == {"thinking": {"type": "disabled"}}
    assert [message["role"] for message in write["messages"]] == ["system", "user"]
    prompt = write["messages"][1]["content"]
    assert "## 路由" in prompt and "### 2. Deployment shop/api" in prompt and "http://order.shop:8080" in prompt
    assert "- 先看商城的 VirtualService 和 api 的环境变量" in prompt


def test_deep_draft_stops_investigating_at_the_call_budget(monkeypatch):
    monkeypatch.setattr(draft, "MAX_TOOL_CALLS", 2)
    calls = [{"name": "k8s_list", "args": {"kind": "service"}, "id": f"c{i}"} for i in range(3)]
    model = StreamModel(script=[AIMessage(content="", tool_calls=calls), ["## 概览\n- x\n"]])
    svc, _ = make_service(FakeGateway(), model)
    with TestClient(create_app(svc, token="internal")) as client:
        events = sse(post_draft(client, {"mode": "deep"}).text)
    done = events[-1][1]
    assert done["tool_calls"] == 2 and any("深度调查到了上限（2 次调用" in note for note in done["notes"])
    assert len(model.requests) == 2   # 到上限后不再问模型，直接撰写


@pytest.mark.parametrize("permission", ["cluster_admin", "rw", "read"])
def test_draft_is_only_for_system_administrators(permission):
    model = StreamModel(script=[["x"]])
    svc, _ = make_service(FakeGateway(), model)
    with TestClient(create_app(svc, token="internal")) as client:
        response = post_draft(client, headers={**ADMIN, "X-User-Permission": permission})
    assert response.status_code == 403 and response.json()["error"]["code"] == "permission_denied" and model.requests == []


def test_draft_checks_before_streaming():
    cases = [
        ({"env": ""}, {}, 400, "invalid_request"),
        ({"mode": "fast"}, {}, 400, "invalid_request"),
        ({"summary": "长" * 301}, {}, 400, "invalid_request"),
        ({"name": "a\nb"}, {}, 400, "invalid_request"),
        ({"env": "prod-b"}, {}, 404, "cluster_not_found"),
        ({}, {"settings": None}, 409, "shared_model_unavailable"),
        ({}, {"cluster": {**CLUSTER, "online": False, "configured": False}}, 409, "cluster_unreachable"),
    ]
    for body, options, status, code in cases:
        svc, _ = make_service(FakeGateway(), StreamModel(), **options)
        with TestClient(create_app(svc, token="internal")) as client:
            response = post_draft(client, body)
        assert (response.status_code, response.json()["error"]["code"]) == (status, code), (body, response.text)
    svc, _ = make_service(FakeGateway(), StreamModel())
    with TestClient(create_app(svc, token="internal")) as client:
        assert client.post("/api/ai/cluster-architecture/draft", headers=ADMIN, content=b"not json").status_code == 400
        assert client.get("/api/ai/cluster-architecture/draft", headers=ADMIN).status_code == 405
    # 公共默认模型没配置：提示去「机器人与模型」配置（不是对话框里那句「改用自定义模型」）
    svc, _ = make_service(FakeGateway(), StreamModel(), settings=None)
    with TestClient(create_app(svc, token="internal")) as client:
        message = post_draft(client).json()["error"]["message"]
    assert "机器人与模型" in message and "自定义模型" not in message


def test_draft_uses_the_kubeconfig_when_the_agent_is_offline():
    gateway = FakeGateway()
    svc, _ = make_service(gateway, StreamModel(script=[["## 概览\n"]]), cluster={**CLUSTER, "online": False})
    with TestClient(create_app(svc, token="internal")) as client:
        events = sse(post_draft(client).text)
    assert events[0][1]["source"] == "direct" and {call[0] for call in gateway.calls} == {"direct"}
    assert events[-1][1]["sources"]["agent"] == 0


def test_draft_reports_an_unreachable_cluster_as_an_error_event():
    gateway = FakeGateway()
    gateway.agent_down = gateway.direct_down = True
    model = StreamModel()
    svc, _ = make_service(gateway, model)
    with TestClient(create_app(svc, token="internal")) as client:
        events = sse(post_draft(client).text)
    assert [kind for kind, _ in events] == ["start", "status", "error"]
    assert events[-1][1]["code"] == "cluster_unreachable" and model.requests == []
    assert gateway.closed == 1 and draft._active == {}


def test_draft_refuses_a_second_job_for_the_same_account_and_too_many_overall():
    draft._active["root"] = 1
    svc, _ = make_service(FakeGateway(), StreamModel())
    with TestClient(create_app(svc, token="internal")) as client:
        events = sse(post_draft(client).text)
        assert events == [("error", {"code": "too_many_requests", "message": "你已经有一个生成任务在进行，等它完成或停止后再试"})]
        draft._active.clear()
        draft._active.update({"a": 1, "b": 1, "c": 1})
        events = sse(post_draft(client).text)
    assert events[0][1]["message"] == "同时在生成的任务太多，请稍后再试"
    assert draft._active == {"a": 1, "b": 1, "c": 1}


def test_draft_keeps_partial_output_when_the_model_breaks_midway():
    model = StreamModel(script=[["## 概览\n", "- 入口", RuntimeError("connection reset")]])
    svc, _ = make_service(FakeGateway(), model)
    with TestClient(create_app(svc, token="internal")) as client:
        events = sse(post_draft(client).text)
    assert events[-1] == ("error", {"code": "generate_failed",
                                    "message": "模型输出中断，已生成的内容保留在输入框里，可以修改后保存或重新生成"})
    assert document(events) == "## 概览\n- 入口"
    assert draft._active == {}


def test_draft_reports_model_failures_before_any_output():
    model = StreamModel(script=[RuntimeError("boom")])
    svc, _ = make_service(FakeGateway(), model)
    with TestClient(create_app(svc, token="internal")) as client:
        events = sse(post_draft(client).text)
    kind, data = events[-1]
    assert kind == "error" and data["code"] == "provider_test_failed" and "诊断 ID" in data["message"]
    assert document(events) == ""


def test_draft_truncates_long_documents(monkeypatch):
    monkeypatch.setattr(draft, "MAX_DOC_CHARS", 10)
    model = StreamModel(script=[["## 概览\n", "abcdefgh", "never"]])
    svc, _ = make_service(FakeGateway(), model)
    with TestClient(create_app(svc, token="internal")) as client:
        events = sse(post_draft(client).text)
    assert document(events) == "## 概览\nabcd"   # 正好 10 个字
    done = events[-1][1]
    assert done["truncated"] is True and done["chars"] == 10 and any("超过 10 字" in note for note in done["notes"])


def test_doc_stream_cleanup():
    def run(parts):
        cleaner = draft.DocStream()
        return "".join(cleaner.feed(part) for part in parts) + cleaner.finish()
    assert run(["\n\n", "## a\n", "b"]) == "## a\nb"
    assert run(["`", "``md\n## a\n", "b\n`", "``"]) == "## a\nb\n"
    assert run(["<think>想一想", "</think>\n", "## a"]) == "## a"
    assert run(["<", "!-- x -->"]) == "<!-- x -->"
    assert run(["无"]) == "无"
    assert run(["```\n## a\n```\n多余"]) == "## a\n```\n多余"   # 代码块后面还有内容：不是包住全文的围栏，结尾不去


def test_stream_stops_the_job_when_the_browser_disconnects():
    """浏览器断开（生成器关闭）：后台任务被取消、计数归零、执行器关闭"""
    async def scenario():
        gateway = FakeGateway()
        model = StreamModel(script=[["## a\n"] * 1000], delay=0.01)
        svc, _ = make_service(gateway, model)
        job = await draft.open_draft(svc, ROOT, {"env": "prod-a", "mode": "quick"})
        stream = draft.draft_stream(job)
        seen = []
        async for frame in stream:
            seen.append(frame)
            if frame.startswith("event: delta"):
                break
        assert draft._active == {"root": 1}
        await stream.aclose()
        assert draft._active == {}
        await asyncio.gather(*draft._cleanups)
        assert gateway.closed == 1
        return len(model.requests)
    assert asyncio.run(scenario()) == 1


# ---------------------------------------------------------------------------
# 优化摘要
# ---------------------------------------------------------------------------

def post_summary(client, body=None, headers=ADMIN):
    return client.post("/api/ai/cluster-architecture/summary", headers=headers,
                       json={"summary": "公网clb到网关 然后到各服务  beta不在这", "architecture": "## 入口\n- CLB 1.2.3.4",
                             "name": "商城", "envs": ["prod-a", "test-a"], **(body or {})})


def test_optimize_summary_cleans_up_the_model_answer():
    model = StreamModel(script=[["```\n优化后的摘要：**公网 CLB 1.2.3.4** → ext-gw → 各服务\n\n# 例外\nbeta 不在本集群\n```"]])
    svc, used = make_service(FakeGateway(), model)
    with TestClient(create_app(svc, token="internal")) as client:
        response = post_summary(client)
    assert response.status_code == 200, response.text
    assert response.json() == {"summary": "公网 CLB 1.2.3.4 → ext-gw → 各服务\n例外\nbeta 不在本集群", "model": "deepseek-chat"}
    system, human = model.requests[0]
    assert "最多 300 个字" in system.content
    assert "适用集群：prod-a、test-a" in human.content and "公网clb到网关" in human.content and "CLB 1.2.3.4" in human.content
    assert [provider.model for provider in used] == ["deepseek-chat"]


def test_clean_summary_cuts_long_answers_at_a_line_or_sentence():
    lines = "\n".join(f"第{i}行：" + "字" * 40 for i in range(10))
    cut = draft.clean_summary(lines)
    assert len(cut) <= 300 and cut.endswith("字") and cut.count("\n") == 5   # 每行 45 字（含换行）：在第 6 行末尾截断
    sentence = "；".join("句子" + "长" * 30 for _ in range(12))
    assert draft.clean_summary(sentence).endswith("；") and len(draft.clean_summary(sentence)) <= 300
    assert len(draft.clean_summary("长" * 500)) == 300


def test_optimize_summary_errors():
    cases = [
        (StreamModel(), {"summary": "", "architecture": " "}, {}, 400, "invalid_request"),
        (StreamModel(), {"envs": "prod-a"}, {}, 400, "invalid_request"),
        (StreamModel(), {}, {"settings": None}, 409, "shared_model_unavailable"),
        (StreamModel(script=[RuntimeError("x")]), {}, {}, 422, "optimize_failed"),
        (StreamModel(script=[["  \n "]]), {}, {}, 422, "optimize_failed"),
    ]
    for model, body, options, status, code in cases:
        svc, _ = make_service(FakeGateway(), model, **options)
        with TestClient(create_app(svc, token="internal")) as client:
            response = post_summary(client, body)
        assert (response.status_code, response.json()["error"]["code"]) == (status, code), (body, response.text)
    svc, _ = make_service(FakeGateway(), StreamModel(script=[["x"]]))
    with TestClient(create_app(svc, token="internal")) as client:
        assert post_summary(client, headers={**ADMIN, "X-User-Permission": "cluster_admin"}).status_code == 403


def test_optimize_summary_timeout(monkeypatch):
    monkeypatch.setattr(draft, "OPTIMIZE_TIMEOUT", 0.01)
    svc, _ = make_service(FakeGateway(), StreamModel(script=[["x"]], delay=1))
    with TestClient(create_app(svc, token="internal")) as client:
        response = post_summary(client)
    assert (response.status_code, response.json()["error"]["code"]) == (504, "optimize_timeout")


# ---------------------------------------------------------------------------
# 每轮上下文里的多行摘要
# ---------------------------------------------------------------------------

def test_turn_context_indents_a_multi_line_summary():
    run = {"scope": {"env": "prod"}, "origin": "chat", "skill_ids": [],
           "_architecture_summary": "公网 CLB → ext-gw → 各服务\n\nbeta-wms 不在本集群"}
    context = build_turn_context(run, "这个服务有几个副本？")
    assert "网络架构摘要（全文用 cluster_architecture 查看）：\n  公网 CLB → ext-gw → 各服务\n  beta-wms 不在本集群" in context
    single = build_turn_context({**run, "_architecture_summary": "公网 CLB → 网关"}, "这个服务有几个副本？")
    assert "网络架构摘要：公网 CLB → 网关（全文用 cluster_architecture 查看）" in single
    # 正文关闭：只保留摘要，不再提示全文
    off = build_turn_context({**run, "_architecture_full_text": False}, "这个服务有几个副本？")
    assert "网络架构摘要：\n  公网 CLB → ext-gw → 各服务\n  beta-wms 不在本集群" in off
    assert "全文用 cluster_architecture 查看" not in off
