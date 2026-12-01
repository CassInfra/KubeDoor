"""排障类工具结果的配图提醒：只在异常时触发、每轮一次、不落库。"""
from types import SimpleNamespace

from kubedoor_ai.runtime import build_turn_context
from kubedoor_ai.visual import attach_visual_hint, looks_anomalous


def ctx():
    return SimpleNamespace(visual_hinted=False)


def test_normal_result_does_not_ask_for_a_diagram():
    assert looks_anomalous({"success": True, "data": {"results": [{"address": "10.0.0.1", "success": True}]}}) is False
    assert looks_anomalous({"success": True, "data": [{"name": "pod-1", "status": "Running"}]}) is False


def test_failed_probe_exit_code_and_error_markers_are_anomalous():
    assert looks_anomalous({"success": False, "error": {"code": "x"}}) is True
    assert looks_anomalous({"success": True, "data": {"exit_code": 1, "stdout": ""}}) is True
    assert looks_anomalous({"success": True, "data": {"results": [{"address": "10.0.0.1", "success": False}]}}) is True
    assert looks_anomalous({"success": True, "data": {"stdout": "java.lang.RuntimeException: boom"}}) is True


def test_hint_is_added_once_for_anomalous_troubleshooting_tools():
    context = ctx()
    failed = {"success": True, "data": {"results": [{"address": "10.112.0.88", "success": False}]}}
    first = attach_visual_hint("net_tcp", {}, failed, context)
    assert "_visual_hint" in first and "kubedoor-visual" in first["_visual_hint"]
    # 同一轮第二次不再加
    second = attach_visual_hint("net_tcp", {}, failed, context)
    assert "_visual_hint" not in second
    assert context.visual_hinted is True


def test_hint_is_not_added_when_result_is_normal():
    context = ctx()
    result = attach_visual_hint("net_tcp", {}, {"success": True, "data": {"results": [{"success": True}]}}, context)
    assert "_visual_hint" not in result
    assert context.visual_hinted is False


def test_hint_only_covers_troubleshooting_operations():
    context = ctx()
    failed = {"success": False}
    assert "_visual_hint" not in attach_visual_hint("restart_deployment", {}, failed, context)
    assert "_visual_hint" not in attach_visual_hint("diagnostic", {"program": "jq"}, failed, context)
    assert "_visual_hint" in attach_visual_hint("diagnostic", {"program": "tccli"}, failed, context)
    assert "_visual_hint" in attach_visual_hint("trace_search", {}, failed, ctx())


def test_turn_context_marks_troubleshooting_questions_only():
    troubleshooting = build_turn_context({"scope": {}, "origin": "chat", "skill_ids": []}, "为什么 10.114 连不上这个库？")
    assert "排障" in troubleshooting and "配一张图" in troubleshooting
    normal = build_turn_context({"scope": {}, "origin": "chat", "skill_ids": []}, "这个服务现在有几个副本？")
    assert "配一张图" not in normal
