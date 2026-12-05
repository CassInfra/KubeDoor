from __future__ import annotations

import json

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers

from .domain import AIError, authenticate, normalize_scope

# 通用操作不在 gateway.CATALOG 里（由网关按命令分类执行），外部 MCP 的工具目录里单独列出
GENERIC_OPERATIONS = (
    {"name": "api", "description": "通用 K8S API（GET/POST/PUT/PATCH/DELETE）", "read_only": False,
     "required": ["method", "path"], "arguments": {}},
    {"name": "kubectl", "description": "kubectl 命令", "read_only": False,
     "required": ["command"], "arguments": {}},
    {"name": "istioctl", "description": "istioctl 命令", "read_only": False,
     "required": ["command"], "arguments": {}},
    {"name": "diagnostic", "description": "诊断工具（dig / nc / curl 等）", "read_only": False,
     "required": ["command"], "arguments": {}},
    {"name": "pod_exec", "description": "在 Pod 内执行命令", "read_only": False,
     "required": ["namespace", "pod", "command"], "arguments": {}},
    {"name": "mysql", "description": "只读查询 MySQL", "read_only": True,
     "required": ["query"], "arguments": {}},
    {"name": "redis", "description": "只读查询 Redis", "read_only": True,
     "required": ["query"], "arguments": {}},
    {"name": "elasticsearch", "description": "只读查询 Elasticsearch", "read_only": True,
     "required": ["query"], "arguments": {}},
)


def create_mcp(service, token):
    server = FastMCP("KubeDoor-AI", mask_error_details=True)

    def identity():
        return authenticate(get_http_headers(), token)

    async def allow_skill(skill_id):
        """MCP Skill 按「MCP权限与审批」的技能表判定（按全局角色）"""
        if not await service().gateway.mcp_skill_allowed(identity(), skill_id):
            raise AIError(f"当前账号的 MCP 权限不包含 Skill「{skill_id}」", 403, "mcp_skill_forbidden")

    @server.tool(
        description=(
            "统一工具网关。operation=clusters 时 arguments 传 {}，列出当前账号可访问的 K8S 集群（不需要 k8s）；"
            "其余 operation 按工具目录执行，k8s 为目标集群，source 可选 kubedoor/direct/agent/auto。"
            "修改先冻结参数，需要批准时返回 pending 和浏览器链接。"
        )
    )
    async def kubedoor_tool(operation: str, arguments: dict, k8s: str = "", source: str = "auto",
                             namespace: str | None = None) -> dict:
        if operation == "clusters":
            data = await service().bootstrap(identity())
            return {"success": True, "data": {row["env"]: row for row in data["clusters"]}}
        return await service().mcp_call(identity(), operation, arguments,
                                         normalize_scope({"env": k8s, "namespace": namespace}), source)

    @server.resource("kubedoor://tools", description="KubeDoor 工具目录：kubedoor_tool 可用的 operation、必填参数和说明")
    async def kubedoor_tools() -> str:
        from .gateway import tool_catalog
        identity()
        clusters = {"name": "clusters", "description": "列出当前账号可访问的 K8S 集群（不需要 k8s）",
                    "read_only": True, "required": [], "arguments": {}}
        return json.dumps({"operations": [clusters, *tool_catalog(), *GENERIC_OPERATIONS]},
                          ensure_ascii=False)

    @server.resource("skills://kubedoor-k8s", description="KubeDoor Kubernetes 运维 Skill")
    async def kubedoor_skill() -> str:
        from .runtime import SKILLS_ROOT
        await allow_skill("kubedoor-k8s")
        return (SKILLS_ROOT / "kubedoor-k8s" / "SKILL.md").read_text(encoding="utf-8")

    @server.resource("skills://kubedoor-code", description="KubeDoor 服务源码分析 Skill")
    async def kubedoor_code_skill() -> str:
        from .runtime import SKILLS_ROOT
        await allow_skill("kubedoor-code")
        return (SKILLS_ROOT / "kubedoor-code" / "SKILL.md").read_text(encoding="utf-8")

    @server.resource("skills://kubedoor-config", description="KubeDoor 运行配置与数据查询 Skill")
    async def kubedoor_config_skill() -> str:
        from .runtime import SKILLS_ROOT
        await allow_skill("kubedoor-config")
        return (SKILLS_ROOT / "kubedoor-config" / "SKILL.md").read_text(encoding="utf-8")

    @server.resource("skills://kubedoor-trace", description="KubeDoor 链路追踪排查 Skill")
    async def kubedoor_trace_skill() -> str:
        from .runtime import SKILLS_ROOT
        await allow_skill("kubedoor-trace")
        return (SKILLS_ROOT / "kubedoor-trace" / "SKILL.md").read_text(encoding="utf-8")

    @server.resource("skills://kubedoor-logs", description="KubeDoor 历史日志查询 Skill")
    async def kubedoor_logs_skill() -> str:
        from .runtime import SKILLS_ROOT
        await allow_skill("kubedoor-logs")
        return (SKILLS_ROOT / "kubedoor-logs" / "SKILL.md").read_text(encoding="utf-8")

    @server.resource("skills://tencentcloud-database", description="KubeDoor 腾讯云数据库排障 Skill")
    async def tencentcloud_skill() -> str:
        from .runtime import SKILLS_ROOT
        await allow_skill("tencentcloud-database")
        svc = service()
        available = svc.available_skills() if hasattr(svc, "available_skills") else None
        if available is not None and "tencentcloud-database" not in {item["id"] for item in available}:
            raise AIError("腾讯云凭证未启用", 404, "skill_disabled")
        return (SKILLS_ROOT / "tencentcloud-database" / "SKILL.md").read_text(encoding="utf-8")

    return server