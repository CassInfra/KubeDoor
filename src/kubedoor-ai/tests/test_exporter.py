"""Tests for the pure AI session review exporter."""

import io
import json
import zipfile

import pytest

from kubedoor_ai.exporter import (
    ANALYSIS_TASK,
    DEFAULT_TOOL_RESULT_LIMIT,
    MISSING_SNAPSHOT,
    NO_REASONING,
    NO_SNAPSHOT,
    build_index_markdown,
    build_session_json,
    build_session_markdown,
    build_zip,
    result_size,
    truncate_result,
    truncate_text,
)


def session(**overrides):
    value = {
        "id": "session-1",
        "title": "登录认证失败",
        "username": "viewer",
        "channel": "web",
        "created_at": "2026-11-27T07:16:44+00:00",
        "updated_at": "2026-11-27T07:30:00+00:00",
        "deleted_at": None,
        "scope": {
            "env": "prod",
            "namespace": "wms",
            "deployment": {"namespace": "wms", "name": "deploy-wms-api-gateway"},
            "pod": None,
        },
        "skill_ids": ["kubedoor-k8s"],
        "prompt_hash": "hash-1",
        "usage": {
            "model_calls": 3,
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_tokens": 20,
            "reasoning_tokens": 5,
            "model": "deepseek-v3",
        },
    }
    value.update(overrides)
    return value


def messages():
    return [
        {
            "id": "m1",
            "run_id": "r1",
            "role": "user",
            "content": "登录认证失败，帮我看下",
            "created_at": "2026-11-27T07:16:44+00:00",
        },
        {
            "id": "m2",
            "run_id": "r1",
            "role": "assistant",
            "content": "我先查入口和 Pod。",
            "created_at": "2026-11-27T07:16:50+00:00",
            "tools": [
                {"id": "a1", "name": "ingresses", "source": "kubedoor", "state": "completed", "arguments": {}, "result": {"data": []}},
                {"id": "a2", "name": "ingresses", "source": "kubedoor", "state": "completed", "arguments": {"namespace": "wms"}, "result": {"data": []}},
            ],
            "feedback": {"rating": -1, "reason": "wrong_tool"},
        },
        {
            "id": "m3",
            "run_id": "r1",
            "role": "user",
            "content": "继续看日志",
            "created_at": "2026-11-27T07:17:00+00:00",
        },
        {
            "id": "m4",
            "run_id": "r1",
            "role": "assistant",
            "content": "日志里是 401。",
            "created_at": "2026-11-27T07:17:10+00:00",
            "tools": [
                {"id": "a3", "name": "logs", "source": "kubedoor", "state": "completed", "arguments": {"namespace": "wms", "pod": "gw-1"}, "result": "line1\nline2"},
            ],
        },
    ]


def runs():
    return [{
        "id": "r1",
        "status": "completed",
        "scope": {"env": "prod", "namespace": "wms"},
        "skill_ids": ["kubedoor-k8s"],
        "usage": {"input_tokens": 100, "output_tokens": 50, "model": "deepseek-v3"},
        "prompt_hash": "hash-1",
        "model": "deepseek-v3",
    }]


def index_sessions():
    return [
        {
            "id": "s1", "title": "登录认证失败", "username": "viewer",
            "created_at": "2026-11-27T07:16:44+00:00", "updated_at": "2026-11-27T07:30:00+00:00",
            "deleted_at": None, "cluster": "prod", "tags": ["istio", "dns"], "rating": -1,
            "turns": 2, "tool_calls": 5, "prompt_hash": "h1",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
        {
            "id": "s2", "title": "数据库连接超时", "username": "killer",
            "created_at": "2026-11-28T00:00:00+00:00", "updated_at": "2026-11-28T00:10:00+00:00",
            "deleted_at": "2026-11-29T00:00:00+00:00", "cluster": "beta", "tags": ["istio"], "rating": 1,
            "turns": 3, "tool_calls": 7, "prompt_hash": "h1",
        },
        {
            "id": "s3", "title": "Pod 重启", "username": "viewer",
            "created_at": "2026-11-29T00:00:00+00:00", "updated_at": "2026-11-29T00:05:00+00:00",
            "deleted_at": None, "cluster": "prod", "tags": [], "rating": None,
            "turns": 1, "tool_calls": 2, "prompt_hash": "h2",
        },
    ]

# ---------------------------------------------------------------------------
# Session Markdown structure
# ---------------------------------------------------------------------------


def test_session_markdown_has_all_required_sections_in_order():
    markdown = build_session_markdown(
        session(), messages(), runs(), options={"exported_at": "2026-11-30T00:00:00+00:00"}
    )
    headings = [
        "# KubeDoor AI 会话复盘包",
        "## 0. 给编码 Agent 的任务说明",
        "## 1. 会话概览",
        "## 2. 时间线",
        "## 3. 逐轮记录",
        "## 4. 当时的系统提示词",
        "## 5. 当时的 Skills",
        "## 6. 当时的工具目录",
        "## 7. 自动发现的问题（Linter）",
        "## 8. 分析清单与输出要求",
    ]
    positions = [markdown.index(heading) for heading in headings]
    assert positions == sorted(positions)

    assert markdown.startswith("# KubeDoor AI 会话复盘包\n")
    assert "导出时间：2026-11-30T00:00:00+00:00" in markdown
    assert "会话标题：登录认证失败" in markdown
    assert "注意：包含工具输出，可能含敏感信息（已脱敏），请妥善保管。" in markdown
    assert ANALYSIS_TASK in markdown
    assert "- 用户：viewer" in markdown
    assert "- 渠道：web" in markdown
    assert "- 轮数：2" in markdown
    assert "- 工具调用数：3" in markdown
    assert "- 提示词版本：hash-1" in markdown
    assert "- 模型：deepseek-v3" in markdown


def test_tool_numbers_start_at_t01_and_increase_across_turns():
    markdown = build_session_markdown(session(), messages(), runs())
    assert "##### T01 `ingresses`" in markdown
    assert "##### T02 `ingresses`" in markdown
    assert "##### T03 `logs`" in markdown
    assert "##### T04" not in markdown
    assert markdown.index("##### T01") < markdown.index("##### T02") < markdown.index("##### T03")


def test_tool_calls_fall_back_to_run_rows_when_message_tools_are_absent():
    single = [{"id": "m1", "run_id": "r1", "role": "assistant", "content": "查到了", "created_at": "2026-11-27T07:16:50+00:00"}]
    run_rows = [{"id": "r1", "tool_calls": [{"operation": "pods", "arguments": {"namespace": "wms"}, "result": []}]}]
    markdown = build_session_markdown(session(), single, run_rows)
    assert "##### T01 `pods`" in markdown
    assert '"namespace": "wms"' in markdown


def test_timeline_lists_each_message_and_tool_size():
    markdown = build_session_markdown(session(), messages(), runs())
    assert "| 1 | 2026-11-27T07:16:44+00:00 | user |" in markdown
    assert "ingresses, ingresses" in markdown
    assert "24 字符" in markdown


# ---------------------------------------------------------------------------
# Truncation
# ---------------------------------------------------------------------------


def test_truncate_text_keeps_head_and_tail_and_marks_truncation():
    text = "a" * 100 + "TAIL"
    out, truncated, original = truncate_text(text, 50)
    assert truncated is True
    assert original == 104
    assert out.startswith("a")
    assert "TAIL" in out
    assert "...[truncated " in out and " chars]..." in out
    assert len(out) <= 50


def test_truncate_text_returns_original_when_it_fits():
    out, truncated, original = truncate_text("short", 10)
    assert (out, truncated, original) == ("short", False, 5)
    assert truncate_text(None) == ("", False, 0)
    assert truncate_text("abc", 0) == ("", True, 3)


def test_truncate_text_tiny_limit_still_shows_marker():
    out, truncated, original = truncate_text("x" * 100, 10)
    assert truncated is True
    assert original == 100
    assert out.startswith("...[truncated")


def test_result_size_uses_json_and_treats_none_as_zero():
    assert result_size(None) == 0
    assert result_size("abc") == 5
    assert result_size({"a": 1}) == len(json.dumps({"a": 1}))


def test_truncate_result_is_json_safe_and_marks_truncation():
    value = {"items": ["x" * 1000, "y" * 1000], "meta": {"count": 2}}
    out, truncated, original = truncate_result(value, 200)
    assert truncated is True
    assert original == result_size(value)
    json.dumps(out)
    assert result_size(out) <= 200


def test_truncate_result_keeps_list_prefix_and_small_values():
    out, truncated, original = truncate_result(list(range(1000)), 100)
    assert truncated is True
    assert original == result_size(list(range(1000)))
    assert len(out) < 1000
    assert out == list(range(len(out)))

    small = {"a": 1, "b": ["x"]}
    assert truncate_result(small, 100) == (small, False, result_size(small))


def test_tool_result_is_truncated_with_options_limit():
    big = {"data": ["x" * 10000]}
    single = [
        {"id": "m1", "role": "user", "content": "q"},
        {"id": "m2", "role": "assistant", "content": "a", "tools": [{"name": "logs", "arguments": {}, "result": big}]},
    ]
    markdown = build_session_markdown(session(), single, [], options={"max_tool_result": 100})
    assert "已截断" in markdown
    assert "...[truncated" in markdown

# ---------------------------------------------------------------------------
# Deleted session, prompt snapshot and linter
# ---------------------------------------------------------------------------


def test_deleted_session_is_marked():
    markdown = build_session_markdown(
        session(deleted_at="2026-11-28T00:00:00+00:00"), messages(), runs()
    )
    assert "已删除" in markdown
    assert "2026-11-28T00:00:00+00:00" in markdown


def test_prompt_hash_without_snapshot_is_explicitly_marked():
    markdown = build_session_markdown(session(), messages(), runs())
    assert markdown.count(MISSING_SNAPSHOT) == 3
    assert "快照缺失，以下为空" in markdown


def test_session_without_prompt_hash_says_pre_version():
    run_rows = runs()
    run_rows[0]["prompt_hash"] = None
    markdown = build_session_markdown(session(prompt_hash=None), messages(), run_rows)
    assert NO_SNAPSHOT in markdown
    assert MISSING_SNAPSHOT not in markdown


def test_prompt_snapshot_is_embedded_as_is():
    snapshot = {
        "system_prompt": "SYSTEM PROMPT",
        "skills": {"k8s": "SKILL BODY"},
        "tool_catalog": [{"name": "ingresses"}],
    }
    markdown = build_session_markdown(session(), messages(), runs(), prompt_snapshot=snapshot)
    assert "SYSTEM PROMPT" in markdown
    assert "SKILL BODY" in markdown
    assert '"name": "ingresses"' in markdown
    assert "### /skills/k8s/SKILL.md" in markdown
    assert MISSING_SNAPSHOT not in markdown


def test_include_options_can_omit_prompt_sections():
    snapshot = {"system_prompt": "SYSTEM PROMPT", "skills": {"k8s": "SKILL BODY"}, "tool_catalog": [{"name": "x"}]}
    markdown = build_session_markdown(
        session(), messages(), runs(), prompt_snapshot=snapshot,
        options={"include": {"prompt": False, "skills": False, "catalog": False}},
    )
    assert markdown.count("> 已按导出选项省略") == 3


def test_linter_table_and_feedback_are_rendered():
    lints = [{
        "id": "subset_query",
        "severity": "P1",
        "message": "重复查询 ingresses",
        "evidence": [{
            "tool_index": 2,
            "operation": "ingresses",
            "arguments": {"namespace": "wms"},
            "result_size": 10,
        }],
    }]
    markdown = build_session_markdown(session(), messages(), runs(), lints=lints)
    assert "## 7. 自动发现的问题（Linter）" in markdown
    assert "| `subset_query` | P1 | 重复查询 ingresses | T02 `ingresses` {\"namespace\":\"wms\"} 10 字符 |" in markdown
    assert "👎" in markdown


def test_no_lints_is_reported():
    markdown = build_session_markdown(session(), messages(), runs())
    assert "未发现自动问题。" in markdown


def test_empty_session_still_renders_all_sections():
    markdown = build_session_markdown({}, [], [])
    assert "# KubeDoor AI 会话复盘包" in markdown
    assert NO_SNAPSHOT in markdown
    assert "未发现自动问题。" in markdown
    assert "## 8. 分析清单与输出要求" in markdown


# ---------------------------------------------------------------------------
# ZIP
# ---------------------------------------------------------------------------


def test_build_zip_preserves_order_and_utf8_names():
    data = build_zip({
        "index.md": "# 索引",
        "README.md": "说明",
        "会话/复盘.md": "内容",
        "linter.json": b'{"a":1}',
    })
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.namelist() == ["index.md", "README.md", "会话/复盘.md", "linter.json"]
        assert archive.read("README.md").decode("utf-8") == "说明"
        assert archive.read("会话/复盘.md").decode("utf-8") == "内容"
        assert archive.read("linter.json") == b'{"a":1}'


def test_build_zip_empty_and_invalid_content():
    with zipfile.ZipFile(io.BytesIO(build_zip({}))) as archive:
        assert archive.namelist() == []
    with pytest.raises(TypeError):
        build_zip({"bad.md": 123})


# ---------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------


def test_session_and_index_show_display_name_with_username():
    row = {**session(), "display_name": "张三"}
    markdown = build_session_markdown(row, messages(), runs())
    assert "- 用户：张三（viewer）" in markdown
    index = build_index_markdown([{**row, "id": "s1"}])
    assert "张三（viewer）" in index


def test_index_table_and_aggregate_counts():
    lints = {
        "s1": [{"id": "subset_query", "severity": "P1", "message": "重复查询"}],
        "s2": [{"id": "full_scan", "severity": "P1", "message": "全量扫描"}],
    }
    index = build_index_markdown(index_sessions(), lints)

    assert "会话数：3" in index
    assert "轮数：6" in index
    assert "工具调用：14" in index
    assert "Linter 问题：2" in index
    assert "| `subset_query` | 1 |" in index
    assert "| `full_scan` | 1 |" in index
    assert "| `h1` | 2 | 2 |" in index
    assert "| `h2` | 1 | 0 |" in index
    assert "| istio | 2 | 2 |" in index
    assert "| dns | 1 | 1 |" in index
    assert "| （无标签） | 1 | 0 |" in index
    assert "[登录认证失败](sessions/s1.md)" in index
    assert "已删除" in index
    assert "👎" in index
    assert "👍" in index


def test_index_accepts_list_lints_with_session_id():
    lints = [
        {"session_id": "s1", "id": "duplicate_call", "severity": "P1"},
        {"session_id": "s2", "id": "full_scan", "severity": "P1"},
    ]
    index = build_index_markdown(index_sessions(), lints)
    assert "Linter 问题：2" in index
    assert "| `duplicate_call` | 1 |" in index


def test_index_empty_sessions():
    index = build_index_markdown([])
    assert "会话数：0" in index
    assert "轮数：0" in index
    assert "工具调用：0" in index
    assert "Linter 问题：0" in index

def test_truncate_result_top_level_string_keeps_head_and_tail():
    out, truncated, original = truncate_result("x" * 1000, 50)
    assert truncated is True
    assert original == 1002
    assert out.startswith("x")
    assert out.endswith("x")
    assert "...[truncated" in out
    assert result_size(out) <= 50


def test_message_tool_calls_alias_and_run_mapping():
    single = [{
        "id": "m1", "role": "assistant", "content": "查到了",
        "tool_calls": [{"name": "pods", "arguments": {"namespace": "wms"}, "result": []}],
    }]
    markdown = build_session_markdown(session(), single, {"r1": {"id": "r1", "prompt_hash": "hash-1"}})
    assert "##### T01 `pods`" in markdown
    assert '"namespace": "wms"' in markdown


# ---------------------------------------------------------------------------
# Reasoning and JSON export
# ---------------------------------------------------------------------------


def reasoning_messages():
    return [
        {"id": "m1", "run_id": "r1", "role": "user", "content": "10.114 为什么不通", "created_at": "t1"},
        {
            "id": "m2", "run_id": "r1", "role": "assistant",
            "content": "安全组里只有一条 /32。", "created_at": "t2",
            "tools": [
                {"id": "call_01", "name": "security_groups", "arguments": {}, "result": {"data": []}},
                {"id": "call_02", "name": "address_templates", "arguments": {}, "result": {"data": []}},
            ],
            "reasoning": [
                {"text": "先确认实例存在，再取安全组。", "call_ids": ["call_01"]},
                {"text": "地址模板里可能藏着 10.114 段，展开看一下。", "call_ids": ["call_02"]},
                {"text": "证据齐了，可以下结论。", "call_ids": []},
            ],
        },
    ]


def test_session_markdown_interleaves_reasoning_before_tool_calls():
    markdown = build_session_markdown(session(), reasoning_messages(), runs())
    first = markdown.index("> **模型思考**：先确认实例存在，再取安全组。")
    t01 = markdown.index("##### T01 `security_groups`")
    second = markdown.index("> **模型思考**：地址模板里可能藏着 10.114 段，展开看一下。")
    t02 = markdown.index("##### T02 `address_templates`")
    assert t01 < first < markdown.index("- 参数：", t01)
    assert t02 < second < markdown.index("- 参数：", t02)
    assert "> **模型思考**：证据齐了，可以下结论。" in markdown
    assert markdown.index("#### 助手思考") < markdown.index("#### 助手\n")
    assert "- 模型思考：3 段" in markdown
    assert NO_REASONING not in markdown


def test_session_markdown_keeps_reasoning_line_breaks():
    message = reasoning_messages()[1]
    message["reasoning"] = [{"text": "第一行\n第二行\n\n第四行", "call_ids": []}]
    markdown = build_session_markdown(session(), reasoning_messages()[:1] + [message], runs())
    assert "> **模型思考**：第一行\n> 第二行\n>\n> 第四行" in markdown


def test_session_markdown_can_exclude_reasoning():
    markdown = build_session_markdown(
        session(), reasoning_messages(), runs(),
        options={"include": {"tools": True, "prompt": True, "skills": True,
                             "catalog": True, "reasoning": False}})
    assert "模型思考" not in markdown
    assert "助手思考" not in markdown


def test_old_sessions_report_missing_reasoning_once():
    markdown = build_session_markdown(session(), messages(), runs())
    assert markdown.count(NO_REASONING) == 1


def test_reasoning_falls_back_to_call_order_for_action_ids():
    data = reasoning_messages()
    data[1]["tools"] = [
        {"id": "6f1c0a12-0000-0000-0000-000000000001", "name": "security_groups", "arguments": {}, "result": {}},
        {"id": "6f1c0a12-0000-0000-0000-000000000002", "name": "address_templates", "arguments": {}, "result": {}},
    ]
    markdown = build_session_markdown(session(), data, runs())
    t01 = markdown.index("##### T01 `security_groups`")
    t02 = markdown.index("##### T02 `address_templates`")
    assert t01 < markdown.index("> **模型思考**：先确认实例存在") < markdown.index("- 参数：", t01)
    assert t02 < markdown.index("> **模型思考**：地址模板里可能藏着") < markdown.index("- 参数：", t02)


def test_session_json_has_stable_schema_and_field_order():
    text = build_session_json(
        session(), reasoning_messages(), runs(),
        prompt_snapshot={"system_prompt": "你是花折",
                         "tool_catalog": [{"name": "security_groups"}],
                         "skills": {"kubedoor-k8s": "---\nname: x"}},
        lints=[{"id": "subset_query", "severity": "P1", "message": "重复查询"}],
        options={"exported_at": "2026-11-30T14:10:37+08:00", "range": "recent", "rounds": 3,
                 "include": "tools,prompt,skills,catalog,reasoning", "max_tool_result": 100})
    payload = json.loads(text)
    assert list(payload) == ["schema_version", "kind", "exported_at", "options", "session",
                             "runs", "messages", "prompt", "lints"]
    assert payload["schema_version"] == 1
    assert payload["kind"] == "kubedoor-ai-session-export"
    assert payload["exported_at"] == "2026-11-30T14:10:37+08:00"
    assert list(payload["options"]) == ["range", "include", "max_tool_result"]
    assert payload["options"] == {
        "range": "recent",
        "include": {"tools": True, "prompt": True, "skills": True, "catalog": True, "reasoning": True},
        "max_tool_result": 100,
    }
    assert list(payload["session"]) == ["id", "title", "username", "created_at", "updated_at", "deleted_at"]
    assert payload["session"]["title"] == "登录认证失败"
    assert list(payload["runs"][0]) == ["id", "status", "scope", "skill_ids", "usage", "prompt_hash", "created_at"]
    assert list(payload["messages"][1]) == ["id", "role", "created_at", "content", "scope", "reasoning", "tools"]
    assert payload["messages"][1]["reasoning"] == [
        {"text": "先确认实例存在，再取安全组。", "call_ids": ["call_01"]},
        {"text": "地址模板里可能藏着 10.114 段，展开看一下。", "call_ids": ["call_02"]},
        {"text": "证据齐了，可以下结论。", "call_ids": []},
    ]
    assert list(payload["messages"][1]["tools"][0]) == [
        "id", "operation", "arguments", "source", "status", "result", "error"]
    assert list(payload["prompt"]) == ["hash", "system_prompt", "tool_catalog", "skills"]
    assert payload["prompt"]["hash"] == "hash-1"
    assert payload["prompt"]["system_prompt"] == "你是花折"
    assert payload["lints"] == [{"id": "subset_query", "severity": "P1", "message": "重复查询"}]
    # indent=2 + ensure_ascii=False：中文原样输出
    assert text.startswith('{\n  "schema_version": 1,\n  "kind": "kubedoor-ai-session-export",')
    assert "先确认实例存在" in text


def test_session_json_respects_include_options():
    text = build_session_json(
        session(), reasoning_messages(), runs(),
        prompt_snapshot={"system_prompt": "sys", "tool_catalog": [1], "skills": {"a": "b"}},
        options={"include": {"tools": False, "prompt": False, "skills": False,
                             "catalog": False, "reasoning": False}})
    payload = json.loads(text)
    assert payload["options"]["include"] == {
        "tools": False, "prompt": False, "skills": False, "catalog": False, "reasoning": False}
    assert all(message["reasoning"] == [] and message["tools"] == [] for message in payload["messages"])
    assert payload["prompt"] == {"hash": "hash-1", "system_prompt": None,
                                 "tool_catalog": None, "skills": None}


def test_session_json_truncates_tool_results():
    data = reasoning_messages()
    data[1]["tools"] = [{"id": "call_01", "name": "logs", "arguments": {}, "result": "x" * 5000}]
    payload = json.loads(build_session_json(session(), data, runs(), options={"max_tool_result": 120}))
    result = payload["messages"][1]["tools"][0]["result"]
    assert len(result) <= 120
    assert "truncated" in result


def test_session_json_of_empty_session_is_valid():
    payload = json.loads(build_session_json({}, [], []))
    assert payload["messages"] == [] and payload["runs"] == []
    assert payload["session"] == {"id": None, "title": None, "username": None,
                                  "created_at": None, "updated_at": None, "deleted_at": None}


def test_enabled_skills_line_lists_selected_or_marks_builtin_only():
    options = {"exported_at": "2026-11-30T00:00:00+00:00"}
    assert "- 启用的 Skills：/skills/kubedoor-k8s/SKILL.md" in build_session_markdown(session(), messages(), runs(), options=options)
    assert ("- 启用的 Skills：/skills/kubedoor-k8s/SKILL.md, /skills/kubedoor-logs/SKILL.md"
            in build_session_markdown(session(skill_ids=["kubedoor-k8s", "kubedoor-logs"]), messages(), runs(), options=options))
    # 一个都没勾：只剩内置的 visual，不再写「无」
    nothing = build_session_markdown(session(skill_ids=[]), messages(), [{**runs()[0], "skill_ids": []}], options=options)
    assert "- 启用的 Skills：无（仅内置 kubedoor-visual）" in nothing


def steered_messages():
    """一轮里执行中补充过：工具卡片随补充前那一段保存，补充之后的回答只带后来的工具；最后一条补充没送达。"""
    return [
        {"id": "m1", "run_id": "r1", "role": "user", "content": "查一下资源", "created_at": "2026-12-11T02:00:00+00:00"},
        {"id": "m2", "run_id": "r1", "role": "assistant", "content": "", "created_at": "2026-12-11T02:00:10+00:00",
         "tools": [{"action_id": "a1", "name": "resource_inventory", "source": "kubedoor", "state": "succeeded", "arguments": {}, "result": {"data": []}}]},
        {"id": "m3", "run_id": "r1", "role": "user", "content": "只看 demo", "kind": "steer", "steer_state": "delivered",
         "queued_at": "2026-12-11T02:00:05+00:00", "created_at": "2026-12-11T02:00:10.000001+00:00"},
        {"id": "m4", "run_id": "r1", "role": "assistant", "content": "demo 正常", "created_at": "2026-12-11T02:00:20+00:00",
         "tools": [{"action_id": "a2", "name": "pods", "source": "kubedoor", "state": "succeeded", "arguments": {"namespace": "demo"}, "result": {"data": []}}]},
        {"id": "m5", "run_id": "r1", "role": "user", "content": "顺便看日志", "kind": "steer", "steer_state": "dropped",
         "queued_at": "2026-12-11T02:00:15+00:00", "created_at": "2026-12-11T02:00:15+00:00"},
    ]


def test_followups_stay_in_their_turn_and_undelivered_ones_are_marked():
    markdown = build_session_markdown(session(), steered_messages(), runs(), options={"exported_at": "2026-12-11T00:00:00+00:00"})
    assert "- 轮数：1" in markdown and "### 第 2 轮" not in markdown
    assert "#### 执行中补充" in markdown
    assert "（补充）：只看 demo" in markdown and "（补充（未送达，AI 没有看到））：顺便看日志" in markdown
    assert "| user（补充） |" in markdown and "| user（补充（未送达，AI 没有看到）） |" in markdown
    # 每段的工具只出现一次
    assert "##### T01 `resource_inventory`" in markdown and "##### T02 `pods`" in markdown and "##### T03" not in markdown
    payload = json.loads(build_session_json(session(), steered_messages(), runs()))
    by_id = {message["id"]: message for message in payload["messages"]}
    assert (by_id["m3"]["kind"], by_id["m3"]["steer_state"], by_id["m3"]["queued_at"]) == ("steer", "delivered", "2026-12-11T02:00:05+00:00")
    assert by_id["m5"]["steer_state"] == "dropped"
    assert "kind" not in by_id["m1"] and "kind" not in by_id["m2"]
