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


def test_turn_context_defaults_to_current_time_when_the_user_gives_no_time():
    context = build_turn_context(
        {"scope": {}, "origin": "chat", "skill_ids": []},
        "订单发货提示参数不合法，看看是什么问题"
    )
    assert "没有说任何时间" in context
    assert "默认问题窗口" in context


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


def test_turn_context_full_text_disabled_only_summary():
    context = build_turn_context(
        {"scope": {"env": "prod"}, "origin": "chat", "skill_ids": [],
         "_architecture_summary": "公网 CLB → 网关", "_architecture_full_text": False},
        "https://beta-wms.casstime.com 打不开"
    )
    assert "网络架构摘要：公网 CLB → 网关" in context
    assert "全文用 cluster_architecture 查看" not in context
    assert "先调用 cluster_architecture" not in context
    assert "正文已关闭" in context
    assert "istio_routes" in context


def test_turn_context_no_architecture_does_not_claim_disabled():
    context = build_turn_context(
        {"scope": {"env": "prod"}, "origin": "chat", "skill_ids": [],
         "_architecture_full_text": False},
        "https://beta-wms.casstime.com 打不开"
    )
    assert "网络架构：当前集群未配置说明" in context
    assert "当前集群没有网络架构说明" in context
    assert "正文已关闭" not in context


def test_turn_context_without_architecture_summary():
    context = build_turn_context(
        {"scope": {"env": "prod"}, "origin": "chat", "skill_ids": []},
        "这个服务有几个副本？"
    )
    assert "网络架构：当前集群未配置说明" in context


def test_turn_context_lists_every_available_skill_by_default():
    # new_run 省略 skill_ids 时默认全选：可用 Skill 的路径都在本轮上下文里（腾讯云未开启时不在 available 里）
    from kubedoor_ai.runtime import SKILLS, effective_skill_ids
    selected = [item["id"] for item in SKILLS if item["id"] != "tencentcloud-database"]
    context = build_turn_context({"scope": {}, "origin": "chat", "skill_ids": selected,
                                  "_effective_skill_ids": effective_skill_ids(selected)}, "你好")
    for skill in ["kubedoor-visual", *selected]:
        assert f"/skills/{skill}/SKILL.md" in context
    assert "/skills/tencentcloud-database/SKILL.md" not in context


def test_turn_context_with_one_selected_skill_lists_only_visual_and_it():
    context = build_turn_context({"scope": {}, "origin": "chat", "skill_ids": ["kubedoor-k8s"]}, "你好")
    assert "/skills/kubedoor-visual/SKILL.md" in context and "/skills/kubedoor-k8s/SKILL.md" in context
    assert "kubedoor-logs" not in context and "kubedoor-trace" not in context


def test_turn_context_prefers_the_effective_list_written_by_new_run():
    context = build_turn_context({"scope": {}, "origin": "chat", "skill_ids": ["kubedoor-k8s"],
                                  "_effective_skill_ids": ["kubedoor-visual", "kubedoor-logs"]}, "你好")
    assert "/skills/kubedoor-logs/SKILL.md" in context and "kubedoor-k8s" not in context


def test_turn_context_network_hint_for_a_domain_forwarded_by_an_external_gateway():
    context = build_turn_context(
        {"scope": {"env": "prod"}, "origin": "chat", "skill_ids": []},
        "https://wms.example.com 打不开"
    )
    assert "外部 nginx" in context and "内部域名" in context
    assert "DNS/IP 显示域名不属于当前集群" not in context   # 旧的写法会把外部转发误判成不在这个集群


def test_prompt_snapshot_only_contains_effective_skills():
    digest, snapshot = build_prompt_snapshot(["kubedoor-k8s"], "chat")
    assert set(snapshot["skills"]) == {"kubedoor-visual", "kubedoor-k8s"}
    assert snapshot["skill_ids"] == ["kubedoor-k8s"] and len(digest) == 64
    empty_digest, empty = build_prompt_snapshot([], "chat")
    assert set(empty["skills"]) == {"kubedoor-visual"} and empty_digest != digest
