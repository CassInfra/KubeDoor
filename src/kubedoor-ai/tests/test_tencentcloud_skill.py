"""腾讯云数据库排障 Skill 的注册、frontmatter 和启用开关。"""
from types import SimpleNamespace

from deepagents.middleware.skills import MAX_SKILL_DESCRIPTION_LENGTH, _parse_skill_metadata

from kubedoor_ai.domain import redact
from kubedoor_ai.runtime import SKILLS, SKILLS_ROOT
from kubedoor_ai.service import Service

SKILL_ID = "tencentcloud-database"
SKILL = SKILLS_ROOT / SKILL_ID / "SKILL.md"


def test_skill_is_registered_with_valid_frontmatter():
    entry = next(item for item in SKILLS if item["id"] == SKILL_ID)
    assert entry["name"] == "腾讯云数据库排障"
    text = SKILL.read_text(encoding="utf-8")
    meta = _parse_skill_metadata(text, f"/skills/{SKILL_ID}/SKILL.md", SKILL_ID)
    assert meta is not None and meta["name"] == SKILL_ID
    assert meta["description"] and len(meta["description"]) <= MAX_SKILL_DESCRIPTION_LENGTH
    # 工具结果会脱敏：Skill 正文不能有会被打掉的写法
    assert redact(text) == text
    # 不再保留 OAuth / 临时凭证 / base64 验证码 / 安装脚本这些路径
    for word in ("OAuth", "base64", "check_env", "tccli-oauth-helper", "pip install"):
        assert word not in text
    assert '"program": "tccli"' in text
    assert "TENCENTCLOUD_SECRET_ID" in text


def test_skill_references_exist():
    references = SKILLS_ROOT / SKILL_ID / "references"
    for name in ("relational-db.md", "nosql-cache-db.md", "domestic-distributed-db.md",
                 "db-migration-toolkit.md", "tccli-docs.md", "refs.md"):
        assert (references / name).is_file(), name


def test_service_hides_tencentcloud_skill_until_enabled():
    svc = Service.__new__(Service)
    svc.tencentcloud = SimpleNamespace(enabled=lambda: False)
    assert SKILL_ID not in {item["id"] for item in svc.available_skills()}
    svc.tencentcloud = SimpleNamespace(enabled=lambda: True)
    assert SKILL_ID in {item["id"] for item in svc.available_skills()}
