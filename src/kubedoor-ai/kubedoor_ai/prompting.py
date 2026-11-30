"""提示词版本：系统提示词 + 工具目录 + Skills 一起哈希，导出复盘包时按 hash 找回当时的版本。"""
from __future__ import annotations

import hashlib
import json


def build_prompt_snapshot(skill_ids, channel):
    """返回 (sha256, snapshot)。snapshot 只含影响模型行为的静态部分，不含每轮的时间/范围。"""
    from .gateway import tool_catalog
    from .runtime import BUILTIN_SKILLS, SKILLS, SKILLS_ROOT, static_system_prompt

    skills = {item["id"]: (SKILLS_ROOT / item["id"] / "SKILL.md").read_text(encoding="utf-8")
              for item in [*SKILLS, *BUILTIN_SKILLS]}
    snapshot = {
        "system_prompt": static_system_prompt(),
        "tool_catalog": tool_catalog(),
        "skills": skills,
        "skill_ids": sorted(skill_ids or []),
        "channel": channel,
    }
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    return digest, snapshot
