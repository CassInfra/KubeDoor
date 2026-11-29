"""腾讯云凭证：管理员保存 SecretId / SecretKey，开启后注入 kubedoor-ai 的 tccli 子进程。

凭证只存在数据库（AES-GCM 加密）里，运行时通过 kubedoor_tools.executor.TENCENTCLOUD_ENV
传给 tccli 子进程；不写日志、不回显，也不进入模型上下文或工具参数。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
from typing import Any

from .domain import AIError

LOGGER = logging.getLogger(__name__)
TENCENTCLOUD_AAD = "tencentcloud"
DEFAULT_REGION = "ap-guangzhou"
_REGION = re.compile(r"[a-z]{2}(?:-[a-z0-9]+)+")
# 只用于测试连接：STS 的 GetCallerIdentity 只验证密钥本身，不需要任何业务权限
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _clean_secret(value: Any, name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise AIError(f"{name} 格式无效")
    value = value.strip()
    if len(value) > 256 or any(ord(char) < 32 for char in value):
        raise AIError(f"{name} 格式无效")
    return value


def _last_line(text: str) -> str:
    lines = [line.strip() for line in _ANSI.sub("", text or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


class TencentCloudManager:
    """管理 kubedoor_ai_tencentcloud（单例）：读取、保存、测试，并把密钥注入 tccli 子进程。"""

    def __init__(self, service: Any) -> None:
        self.service = service
        self.config: dict[str, Any] = {}
        self.updated_by: str | None = None
        self.updated_at: Any = None
        service.tencentcloud = self

    def enabled(self) -> bool:
        cfg = self.config or {}
        return bool(cfg.get("enabled") and cfg.get("secret_id") and cfg.get("secret_key"))

    def apply(self) -> None:
        """把当前凭证和默认地域放进 kubedoor-tools 的进程内字典；关闭时清空，tccli 会报 CREDENTIALS_MISSING。"""
        from kubedoor_tools import executor as tools_executor
        tools_executor.TENCENTCLOUD_ENV.clear()
        if self.enabled():
            tools_executor.TENCENTCLOUD_ENV["TENCENTCLOUD_SECRET_ID"] = self.config["secret_id"]
            tools_executor.TENCENTCLOUD_ENV["TENCENTCLOUD_SECRET_KEY"] = self.config["secret_key"]
            if self.config.get("region"):
                tools_executor.TENCENTCLOUD_ENV["TENCENTCLOUD_REGION"] = self.config["region"]

    async def load(self) -> dict[str, Any]:
        store = getattr(self.service, "store", None)
        gateway = getattr(self.service, "gateway", None)
        if not store or not gateway or not getattr(gateway, "cipher", None):
            return self.config
        try:
            row = await store.one(
                "SELECT enabled,encrypted_config,updated_by,updated_at FROM kubedoor_ai_tencentcloud WHERE singleton=true"
            )
            if row:
                saved = gateway.cipher.decrypt(TENCENTCLOUD_AAD, bytes(row["encrypted_config"]))
                self.config = {**saved, "enabled": bool(row["enabled"]),
                               "region": saved.get("region") or DEFAULT_REGION}
                self.updated_by, self.updated_at = row.get("updated_by"), row.get("updated_at")
        except Exception as exc:
            LOGGER.warning("腾讯云凭证读取失败: %s", type(exc).__name__)
        self.apply()
        return self.config

    async def get_config(self) -> dict[str, Any]:
        """给管理页看的脱敏视图：只返回「是否已保存」，不返回 SecretId / SecretKey。"""
        store = getattr(self.service, "store", None)
        gateway = getattr(self.service, "gateway", None)
        if store and gateway and getattr(gateway, "cipher", None):
            try:
                row = await store.one(
                    "SELECT enabled,encrypted_config,updated_by,updated_at FROM kubedoor_ai_tencentcloud WHERE singleton=true"
                )
                if row:
                    saved = gateway.cipher.decrypt(TENCENTCLOUD_AAD, bytes(row["encrypted_config"]))
                    self.config = {**saved, "enabled": bool(row["enabled"]),
                                   "region": saved.get("region") or DEFAULT_REGION}
                    self.updated_by, self.updated_at = row.get("updated_by"), row.get("updated_at")
                    self.apply()
            except Exception as exc:
                LOGGER.warning("腾讯云凭证读取失败: %s", type(exc).__name__)
        cfg = self.config or {}
        return {"enabled": bool(cfg.get("enabled")),
                "configured": bool(cfg.get("secret_id") and cfg.get("secret_key")),
                "secret_id_set": bool(cfg.get("secret_id")), "secret_key_set": bool(cfg.get("secret_key")),
                "region": cfg.get("region") or DEFAULT_REGION,
                "updated_by": self.updated_by, "updated_at": self.updated_at}

    def _merge(self, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise AIError("配置格式无效")
        current = self.config or {}
        secret_id = _clean_secret(raw.get("secret_id") or current.get("secret_id"), "SecretId")
        secret_key = _clean_secret(raw.get("secret_key") or current.get("secret_key"), "SecretKey")
        region = raw.get("region")
        if region is None or not str(region).strip():
            region = current.get("region") or DEFAULT_REGION
        region = str(region).strip()
        if not _REGION.fullmatch(region):
            raise AIError("默认地域格式无效，请填 ap-guangzhou、ap-shanghai 这类腾讯云地域 ID")
        enabled = raw["enabled"] is True if "enabled" in raw else bool(current.get("enabled"))
        return {"enabled": enabled, "secret_id": secret_id, "secret_key": secret_key, "region": region}

    async def save_config(self, identity, raw: Any) -> dict[str, Any]:
        cfg = self._merge(raw)
        if cfg["enabled"] and not (cfg["secret_id"] and cfg["secret_key"]):
            raise AIError("开启腾讯云数据库 Skill 需要 SecretId 和 SecretKey")
        store = getattr(self.service, "store", None)
        gateway = getattr(self.service, "gateway", None)
        if not store or not gateway or not getattr(gateway, "cipher", None):
            raise AIError("数据库尚未就绪", 503, "store_unavailable")
        encrypted = gateway.cipher.encrypt(TENCENTCLOUD_AAD,
                                           {"secret_id": cfg["secret_id"], "secret_key": cfg["secret_key"],
                                            "region": cfg["region"]})
        row = await store.one(
            "INSERT INTO kubedoor_ai_tencentcloud(singleton,enabled,encrypted_config,updated_by) "
            "VALUES(true,$1,$2,$3) ON CONFLICT(singleton) DO UPDATE SET "
            "enabled=EXCLUDED.enabled,encrypted_config=EXCLUDED.encrypted_config,"
            "updated_by=EXCLUDED.updated_by,updated_at=now() "
            "RETURNING enabled,encrypted_config,updated_by,updated_at",
            cfg["enabled"], encrypted, identity.username,
        )
        self.config = {**gateway.cipher.decrypt(TENCENTCLOUD_AAD, bytes(row["encrypted_config"])),
                       "enabled": bool(row["enabled"])}
        self.updated_by, self.updated_at = row.get("updated_by"), row.get("updated_at")
        self.apply()
        return await self.get_config()

    async def _run(self, argv: list[str], env: dict[str, str], timeout: float = 30) -> tuple[int, str, str]:
        executable = shutil.which("tccli")
        if not executable:
            raise AIError("当前镜像没有安装 tccli，请升级 kubedoor-ai 镜像", 503, "tccli_missing")
        process = await asyncio.create_subprocess_exec(
            executable, *argv, env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise AIError("tccli 执行超时，请稍后重试", 504, "tccli_timeout") from None
        return process.returncode or 0, stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")

    def _safe_error(self, text: str, cfg: dict[str, Any]) -> str:
        message = _last_line(text) or "tccli 调用失败"
        for key in ("secret_id", "secret_key"):
            value = cfg.get(key) or ""
            if value:
                message = message.replace(value, "***")
        return message[:500]

    async def test_config(self, raw: Any) -> dict[str, Any]:
        """用当前表单（或已保存）的密钥调用 STS GetCallerIdentity，只验证密钥，不需要业务权限。"""
        cfg = self._merge(raw)
        if not cfg["secret_id"] or not cfg["secret_key"]:
            raise AIError("请先填写 SecretId 和 SecretKey")
        with tempfile.TemporaryDirectory(prefix="kubedoor-tccli-") as home:
            env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                   "TENCENTCLOUD_SECRET_ID": cfg["secret_id"], "TENCENTCLOUD_SECRET_KEY": cfg["secret_key"],
                   "TENCENTCLOUD_REGION": cfg["region"]}
            code, stdout, stderr = await self._run(["sts", "GetCallerIdentity", "--region", cfg["region"]], env)
        if code != 0:
            raise AIError(self._safe_error(stderr or stdout, cfg), 400, "tencentcloud_test_failed")
        try:
            payload = json.loads(stdout)
        except ValueError:
            payload = {}
        response = payload.get("Response", payload) if isinstance(payload, dict) else {}
        response = response if isinstance(response, dict) else {}
        return {"success": True, "message": "连接成功",
                "account_id": str(response.get("AccountId") or ""),
                "user_id": str(response.get("UserId") or ""),
                "arn": str(response.get("Arn") or "")}
