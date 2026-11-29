"""腾讯云凭证管理：加密保存、脱敏返回、测试连接和 tccli 环境变量注入。"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from kubedoor_ai.domain import AIError, CredentialCipher, Identity
from kubedoor_ai.tencentcloud import TencentCloudManager
from kubedoor_tools import executor as tools_executor

TEST_KEY = "0123456789abcdef" * 4
ADMIN = Identity("admin", "admin")


class FakeStore:
    def __init__(self):
        self.row = None
        self.executed = []

    async def one(self, sql, *args):
        if "FROM kubedoor_ai_tencentcloud" in sql:
            return dict(self.row) if self.row else None
        if "INSERT INTO kubedoor_ai_tencentcloud" in sql:
            self.row = {"singleton": True, "enabled": args[0], "encrypted_config": args[1],
                        "updated_by": args[2], "updated_at": datetime.now(timezone.utc)}
            return dict(self.row)
        return None

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        return "OK"


def manager(row=None):
    store = FakeStore()
    store.row = row
    gateway = SimpleNamespace(cipher=CredentialCipher(TEST_KEY))
    service = SimpleNamespace(store=store, gateway=gateway)
    return TencentCloudManager(service), store, service


@pytest.fixture(autouse=True)
def clean_env():
    tools_executor.TENCENTCLOUD_ENV.clear()
    yield
    tools_executor.TENCENTCLOUD_ENV.clear()


@pytest.mark.asyncio
async def test_save_redacts_credentials_and_injects_tccli_env():
    manager_, store, _ = manager()
    result = await manager_.save_config(ADMIN, {"enabled": True, "secret_id": "AKIDtest", "secret_key": "secret-key"})
    assert result["enabled"] is True and result["configured"] is True
    assert result["secret_id_set"] is True and result["secret_key_set"] is True
    assert "AKIDtest" not in str(result) and "secret-key" not in str(result)
    assert result["region"] == "ap-guangzhou"
    assert tools_executor.TENCENTCLOUD_ENV == {"TENCENTCLOUD_SECRET_ID": "AKIDtest", "TENCENTCLOUD_SECRET_KEY": "secret-key",
                                               "TENCENTCLOUD_REGION": "ap-guangzhou"}
    # 数据库里是密文，不是明文
    assert b"AKIDtest" not in bytes(store.row["encrypted_config"])


@pytest.mark.asyncio
async def test_blank_fields_keep_saved_credentials():
    manager_, _, _ = manager()
    await manager_.save_config(ADMIN, {"enabled": True, "secret_id": "AKIDtest", "secret_key": "secret-key"})
    result = await manager_.save_config(ADMIN, {"enabled": True, "secret_id": "", "secret_key": ""})
    assert result["configured"] is True
    assert tools_executor.TENCENTCLOUD_ENV["TENCENTCLOUD_SECRET_ID"] == "AKIDtest"
    # 关闭后保留密钥但清空 tccli 环境
    result = await manager_.save_config(ADMIN, {"enabled": False})
    assert result["enabled"] is False and result["configured"] is True
    assert tools_executor.TENCENTCLOUD_ENV == {}


@pytest.mark.asyncio
async def test_enabling_without_credentials_is_rejected():
    manager_, _, _ = manager()
    with pytest.raises(AIError) as error:
        await manager_.save_config(ADMIN, {"enabled": True})
    assert "SecretId" in str(error.value)


@pytest.mark.asyncio
async def test_load_reads_encrypted_row_and_applies_env():
    gateway = SimpleNamespace(cipher=CredentialCipher(TEST_KEY))
    encrypted = gateway.cipher.encrypt("tencentcloud", {"secret_id": "AKIDsaved", "secret_key": "saved-key"})
    manager_, _, _ = manager({"singleton": True, "enabled": True, "encrypted_config": encrypted,
                              "updated_by": "ops", "updated_at": "2026-01-01T00:00:00+00:00"})
    await manager_.load()
    assert manager_.enabled() is True
    assert tools_executor.TENCENTCLOUD_ENV["TENCENTCLOUD_SECRET_ID"] == "AKIDsaved"
    # 旧记录没有 region，也补默认地域
    assert tools_executor.TENCENTCLOUD_ENV["TENCENTCLOUD_REGION"] == "ap-guangzhou"
    public = await manager_.get_config()
    assert public == {"enabled": True, "configured": True, "secret_id_set": True, "secret_key_set": True,
                      "region": "ap-guangzhou", "updated_by": "ops", "updated_at": "2026-01-01T00:00:00+00:00"}


@pytest.mark.asyncio
async def test_test_config_uses_saved_credentials_and_reports_identity(monkeypatch):
    manager_, _, _ = manager()
    await manager_.save_config(ADMIN, {"enabled": True, "secret_id": "AKIDtest", "secret_key": "secret-key"})
    seen = {}

    async def fake_run(argv, env, timeout=30):
        seen["argv"], seen["env"] = argv, env
        return 0, '{"Response": {"AccountId": "10001", "UserId": "u-1", "Arn": "qcs::sts:10001"}}', ""

    monkeypatch.setattr(manager_, "_run", fake_run)
    result = await manager_.test_config({"enabled": True})
    assert result == {"success": True, "message": "连接成功", "account_id": "10001", "user_id": "u-1",
                      "arn": "qcs::sts:10001"}
    assert seen["env"]["TENCENTCLOUD_SECRET_ID"] == "AKIDtest"
    assert seen["env"]["TENCENTCLOUD_REGION"] == "ap-guangzhou"
    assert seen["argv"] == ["sts", "GetCallerIdentity", "--region", "ap-guangzhou"]


@pytest.mark.asyncio
async def test_test_config_failure_does_not_leak_secret(monkeypatch):
    manager_, _, _ = manager()
    await manager_.save_config(ADMIN, {"enabled": True, "secret_id": "AKIDtest", "secret_key": "secret-key"})

    async def fake_run(argv, env, timeout=30):
        return 1, "", "[TencentCloudSDKException] code:AuthFailure message:secret-key is invalid"

    monkeypatch.setattr(manager_, "_run", fake_run)
    with pytest.raises(AIError) as error:
        await manager_.test_config({"enabled": True})
    assert error.value.code == "tencentcloud_test_failed"
    assert "secret-key" not in str(error.value)
    assert "AuthFailure" in str(error.value)


def test_redact_tool_arguments_masks_password_and_json():
    from kubedoor_ai.domain import redact_tool_arguments, redact_tool_rows
    arguments = {"program": "tccli", "argv": ["dbs", "CreateConnectTestJob", "--Password", "p@ss",
                                              "--Endpoint", '{"Password":"json-pass","UserName":"dba"}']}
    masked = redact_tool_arguments("diagnostic", arguments)
    assert masked["argv"][3] == "[redacted]"
    assert "json-pass" not in masked["argv"][5]
    assert "[redacted]" in masked["argv"][5]
    rows = redact_tool_rows([{"operation": "diagnostic", "arguments": arguments, "preview": {"credential_fingerprint": "x"}}])
    assert "json-pass" not in str(rows) and "p@ss" not in str(rows)
    assert "credential_fingerprint" not in rows[0]["preview"]


@pytest.mark.asyncio
async def test_default_region_is_configurable_and_injected():
    manager_, _, _ = manager()
    result = await manager_.save_config(ADMIN, {"enabled": True, "secret_id": "AKIDtest", "secret_key": "secret-key",
                                                "region": "ap-shanghai"})
    assert result["region"] == "ap-shanghai"
    assert tools_executor.TENCENTCLOUD_ENV["TENCENTCLOUD_REGION"] == "ap-shanghai"


@pytest.mark.asyncio
async def test_invalid_region_is_rejected():
    manager_, _, _ = manager()
    with pytest.raises(AIError) as error:
        await manager_.save_config(ADMIN, {"enabled": True, "secret_id": "AKIDtest", "secret_key": "secret-key",
                                           "region": "not a region"})
    assert "默认地域" in str(error.value)
