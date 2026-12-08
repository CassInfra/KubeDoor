"""提示词版本快照：同一份提示词/目录/Skills 的 hash 必须稳定，内容变化要能反映出来。"""
from kubedoor_ai.prompting import build_prompt_snapshot


def test_same_snapshot_has_the_same_hash_and_contains_all_parts():
    first_hash, first = build_prompt_snapshot(["kubedoor-k8s"], "web")
    second_hash, second = build_prompt_snapshot(["kubedoor-k8s"], "web")
    assert first_hash == second_hash and first == second
    assert first["system_prompt"] and first["tool_catalog"]
    assert set(first["skills"]) == {"kubedoor-visual", "kubedoor-k8s"}
    assert "kubedoor-trace" not in first["skills"]
    assert first["skill_ids"] == ["kubedoor-k8s"] and first["channel"] == "web"


def test_hash_changes_with_skills_and_channel():
    base, _ = build_prompt_snapshot(["kubedoor-k8s"], "web")
    other_skills, _ = build_prompt_snapshot(["kubedoor-trace"], "web")
    other_channel, _ = build_prompt_snapshot(["kubedoor-k8s"], "wecom")
    assert other_skills != base and other_channel != base


def test_system_prompt_requires_temporal_alignment_before_root_cause():
    from kubedoor_ai.runtime import static_system_prompt

    prompt = static_system_prompt()
    assert "时间对齐" in prompt
    assert "没有说任何时间" in prompt
    assert "previous_logs" in prompt and "不能直接当作当前根因" in prompt
    assert "当前容器" in prompt and "当前是否仍在复现" in prompt
