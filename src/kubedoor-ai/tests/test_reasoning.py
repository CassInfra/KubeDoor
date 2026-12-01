"""模型思考（reasoning_content）的收集与内置 Skill 注册。"""
from langchain_core.messages import AIMessage

from kubedoor_ai.prompting import build_prompt_snapshot
from kubedoor_ai.runtime import BUILTIN_SKILLS, build_turn_context, reasoning_blocks


def test_reasoning_blocks_collects_in_order_and_maps_call_ids():
    first = AIMessage(content="", additional_kwargs={"reasoning_content": "先查实例"},
                      tool_calls=[{"id": "c1", "name": "kubedoor_tool", "args": {}}])
    second = AIMessage(content="", additional_kwargs={"reasoning_content": "VPC 是 /14，10.114 在同一 VPC"},
                       tool_calls=[{"id": "c2", "name": "kubedoor_tool", "args": {}}])
    final = AIMessage(content="结论", additional_kwargs={"reasoning_content": "证据齐了"})
    assert reasoning_blocks([first, second, final]) == [
        {"text": "先查实例", "call_ids": ["c1"]},
        {"text": "VPC 是 /14，10.114 在同一 VPC", "call_ids": ["c2"]},
        {"text": "证据齐了", "call_ids": []},
    ]


def test_reasoning_blocks_skips_messages_without_reasoning():
    assert reasoning_blocks([]) == []
    assert reasoning_blocks([AIMessage(content="完成")]) == []
    assert reasoning_blocks([AIMessage(content="", additional_kwargs={"reasoning_content": "   "})]) == []


def test_reasoning_blocks_redacts_secrets():
    message = AIMessage(content="", additional_kwargs={"reasoning_content": "密钥是 abcdef123456"})
    assert reasoning_blocks([message], ("abcdef123456",)) == [{"text": "密钥是 [redacted]", "call_ids": []}]


def test_builtin_skill_is_listed_without_user_opt_in():
    context = build_turn_context({"scope": {}, "origin": "chat", "skill_ids": []})
    assert "/skills/kubedoor-visual/SKILL.md" in context
    assert "内置 Skill 不需要用户启用" in context


def test_builtin_skill_is_not_a_user_selectable_skill():
    # available_skills() 来自 runtime.SKILLS；内置 Skill 只在 BUILTIN_SKILLS 里，不出现在界面的勾选列表
    from kubedoor_ai.runtime import SKILLS
    assert "kubedoor-visual" not in {item["id"] for item in SKILLS}
    assert {item["id"] for item in BUILTIN_SKILLS} == {"kubedoor-visual"}


def test_prompt_snapshot_contains_builtin_skill():
    digest, snapshot = build_prompt_snapshot([], "chat")
    assert len(digest) == 64
    assert "kubedoor-visual" in snapshot["skills"]


def test_turn_context_includes_cluster_architecture_summary():
    context = build_turn_context(
        {"scope": {"env": "prod"}, "origin": "chat", "skill_ids": [],
         "_architecture_summary": "公网 CLB → 网关"},
        "这个服务有几个副本？"
    )
    assert "网络架构摘要：公网 CLB → 网关" in context
    assert "cluster_architecture" in context


def test_turn_context_network_hint_for_domain():
    context = build_turn_context(
        {"scope": {"env": "prod"}, "origin": "chat", "skill_ids": []},
        "https://beta-wms.casstime.com 打不开"
    )
    assert "先调用 cluster_architecture" in context
    assert "istio_routes" in context
    assert "logs" in context


def test_turn_context_without_architecture_summary():
    context = build_turn_context(
        {"scope": {"env": "prod"}, "origin": "chat", "skill_ids": []},
        "这个服务有几个副本？"
    )
    assert "网络架构：当前集群未配置说明" in context
