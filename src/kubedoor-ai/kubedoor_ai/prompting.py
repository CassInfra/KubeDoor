"""提示词版本：系统提示词 + 工具目录 + Skills 一起哈希，导出复盘包时按 hash 找回当时的版本。"""
from __future__ import annotations

import hashlib
import json


def build_prompt_snapshot(skill_ids, channel):
    """返回 (sha256, snapshot)。snapshot 只含影响模型行为的静态部分，不含每轮的时间/范围。"""
    from .gateway import tool_catalog
    from .runtime import SKILLS_ROOT, effective_skill_ids, static_system_prompt

    # 只放本轮模型真正能看到的 Skill 正文：内置 visual + 选中的，和当轮 system prompt 里的列表一致
    skills = {skill_id: (SKILLS_ROOT / skill_id / "SKILL.md").read_text(encoding="utf-8")
              for skill_id in effective_skill_ids(skill_ids)}
    snapshot = {
        "system_prompt": static_system_prompt(),
        "tool_catalog": tool_catalog(),
        "skills": skills,
        "skill_ids": sorted(skill_ids or []),
        "channel": channel,
    }
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    return digest, snapshot
