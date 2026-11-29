"""AI 助手「腾讯云凭证」HTTP 接口和 Skill 开关。"""
from datetime import datetime, timezone
from types import SimpleNamespace

from starlette.testclient import TestClient

from kubedoor_ai.domain import CredentialCipher
from kubedoor_ai.http import create_app
from kubedoor_ai.runtime import SKILLS

TEST_KEY = "0123456789abcdef" * 4
ADMIN = {"X-Kubedoor-Token": "internal", "X-User-Name": "admin", "X-User-Permission": "admin"}
READER = {"X-Kubedoor-Token": "internal", "X-User-Name": "reader", "X-User-Permission": "read"}


class FakeStore:
    def __init__(self):
        self.row = None

    async def one(self, sql, *args):
        if "FROM kubedoor_ai_tencentcloud" in sql:
            return dict(self.row) if self.row else None
        if "INSERT INTO kubedoor_ai_tencentcloud" in sql:
            self.row = {"singleton": True, "enabled": args[0], "encrypted_config": args[1],
                        "updated_by": args[2], "updated_at": datetime.now(timezone.utc)}
            return dict(self.row)
        return None


def service(available=None):
    fake = SimpleNamespace(store=FakeStore(), gateway=SimpleNamespace(cipher=CredentialCipher(TEST_KEY)))
    if available is not None:
        fake.available_skills = available
    return fake


def test_tencentcloud_config_requires_admin():
    app = create_app(service(), token="internal")
    with TestClient(app) as client:
        assert client.get("/api/ai/tencentcloud", headers=READER).status_code == 403
        assert client.put("/api/ai/tencentcloud", headers=READER, json={"enabled": True}).status_code == 403
        assert client.post("/api/ai/tencentcloud/test", headers=READER, json={}).status_code == 403


def test_tencentcloud_config_save_and_test():
    app = create_app(service(), token="internal")
    seen = {}

    async def fake_run(argv, env, timeout=30):
        seen["env"] = env
        return 0, '{"Response": {"AccountId": "10001", "UserId": "u-1", "Arn": "qcs::sts:10001"}}', ""

    app.state.tencentcloud._run = fake_run
    with TestClient(app) as client:
        empty = client.get("/api/ai/tencentcloud", headers=ADMIN).json()
        assert empty["enabled"] is False and empty["configured"] is False
        assert empty["region"] == "ap-guangzhou"
        assert "secret" not in str(empty).lower() or "secret_id_set" in str(empty)
        saved = client.put("/api/ai/tencentcloud", headers=ADMIN,
                           json={"enabled": True, "secret_id": "AKIDtest", "secret_key": "secret-key",
                                 "region": "ap-shanghai"})
        assert saved.status_code == 200
        body = saved.json()
        assert body["enabled"] is True and body["secret_id_set"] is True
        assert body["region"] == "ap-shanghai"
        assert "AKIDtest" not in str(body) and "secret-key" not in str(body)
        tested = client.post("/api/ai/tencentcloud/test", headers=ADMIN, json={"enabled": True})
        assert tested.status_code == 200
        assert tested.json()["account_id"] == "10001"
        assert seen["env"]["TENCENTCLOUD_SECRET_ID"] == "AKIDtest"


def test_tencentcloud_skill_is_hidden_until_enabled():
    def available():
        return [item for item in SKILLS if item["id"] != "tencentcloud-database"]

    app = create_app(service(available), token="internal")
    with TestClient(app) as client:
        listed = client.get("/api/ai/skills", headers=ADMIN).json()["skills"]
        assert "tencentcloud-database" not in {item["id"] for item in listed}
        assert client.get("/api/ai/skills/tencentcloud-database", headers=ADMIN).status_code == 404

    app = create_app(service(lambda: SKILLS), token="internal")
    with TestClient(app) as client:
        listed = client.get("/api/ai/skills", headers=ADMIN).json()["skills"]
        assert "tencentcloud-database" in {item["id"] for item in listed}
        assert client.get("/api/ai/skills/tencentcloud-database", headers=ADMIN).status_code == 200
