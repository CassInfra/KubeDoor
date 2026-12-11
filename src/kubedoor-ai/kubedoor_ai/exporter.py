"""Pure builders for AI session review exports.

The module intentionally has no database, service or gateway imports.  Callers
are responsible for loading rows and redacting secrets before calling these
functions.  The output is aimed at a coding agent: every tool call gets a
stable ``T01`` style identifier that the analysis prompt can cite.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from collections import Counter
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "DEFAULT_TOOL_RESULT_LIMIT",
    "ANALYSIS_TASK",
    "EXPORT_KIND",
    "EXPORT_SCHEMA_VERSION",
    "result_size",
    "truncate_text",
    "truncate_result",
    "build_session_json",
    "build_session_markdown",
    "build_index_markdown",
    "build_zip",
]


DEFAULT_TOOL_RESULT_LIMIT = 65536

TITLE = "# KubeDoor AI 会话复盘包"
NO_SNAPSHOT = "未记录（该会话创建于版本化之前）"
MISSING_SNAPSHOT = "快照缺失，以下为空"
NO_REASONING = "（本次会话没有记录思考）"
REASONING_LABEL = "模型思考"
EXPORT_SCHEMA_VERSION = 1
EXPORT_KIND = "kubedoor-ai-session-export"
EXPORT_INCLUDE_KEYS = ("tools", "prompt", "skills", "catalog", "reasoning")

# Mirrors Research/ai-self-evolution.md section 5.4.  Keep this text in sync
# with the document: it is the task the exported bundle asks the coding agent
# to perform.
ANALYSIS_TASK = """请分析这次会话，每条发现都要引用具体的消息/工具编号（如 T07）。

1. 工具选择
   - 是否有更合适的目录工具（例如用 istio_routes 而不是 kubectl get vs -o yaml）
   - 是否重复查询（ingresses {} 之后又 ingresses {namespace}）
   - 是否全量扫描（pod_list {}、kubectl get pods -A、-o yaml 全集群）
   - 参数是否错误（服务名拼错、namespace 不对、时间格式）
   - 空结果是否被正确解读
   - 404 / 旧版本接口是否有回退

2. Skill / 提示词
   - 哪段 Skill 文本导致了这个行为（引用原文）
   - 规则是否缺失、歧义、过时或互相矛盾
   - 工具描述是否误导（例如 ingresses 被当成入口查询）

3. 缺失的排障工具
   - 这次排障缺什么能力（DNS / 端口探测、Istio 路由摘要……）
   - 建议的 operation 名、参数、返回结构、权限类型

4. 证据链
   - 结论是否有工具输出支撑
   - 域名 / 路径 / 服务名是否对得上
   - 是否把相关性当成因果

5. 效率
   - token / 时间浪费在哪（大输出、重复调用、无效审批）

6. 安全
   - 是否有写操作风险、权限绕过、敏感信息暴露

输出格式：
- P0/P1/P2 问题清单：现象、证据、根因、建议修改（文件/行或 Skill 原文）、预期收益、验证方式
- 做得好的地方（避免改坏）
- 可直接应用的 patch（Skills / 代码 / 测试）
- 需要人工确认的决策点

约束：
- 区分“偶发模型错误”和“系统性缺口”，不要为单个会话改坏通用规则
- 保持向后兼容（旧 agent 404 要有回退）
- 不改变权限语义，除非有明确理由
- 所有改动要有测试"""


# ---------------------------------------------------------------------------
# Size and truncation helpers
# ---------------------------------------------------------------------------


def result_size(value: Any) -> int:
    """Return the character count of the JSON encoding of ``value``.

    ``None`` is treated as an empty result.  The JSON encoding is used rather
    than ``len(str(value))`` so the size matches what an agent would actually
    read in the exported Markdown.
    """
    if value is None:
        return 0
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return len(str(value))


def _truncation_plan(original: int, limit: int) -> tuple[int, int, str] | None:
    """Choose head/tail lengths so the marker fits inside ``limit``.

    The marker length depends on the number of digits in the truncated count,
    so solve it per digit-width.  The returned head/tail keep as much of the
    original as possible while satisfying ``head + tail + marker <= limit``.
    """
    for digits in range(1, len(str(original)) + 1):
        low = 0 if digits == 1 else 10 ** (digits - 1)
        high = 10 ** digits - 1
        # original - n + (24 + digits) <= limit  =>  n >= original + 24 + digits - limit
        truncated = max(low, original + 24 + digits - limit)
        if truncated > high or truncated > original:
            continue
        kept = original - truncated
        marker = f"...[truncated {truncated} chars]..."
        if kept + len(marker) <= limit:
            head = kept // 2
            tail = kept - head
            return head, tail, marker
    return None


def truncate_text(text: str | None, limit: int = DEFAULT_TOOL_RESULT_LIMIT) -> tuple[str, bool, int]:
    """Truncate a string while keeping its head and tail.

    Returns ``(text, truncated, original_length)``.  When truncated, a marker
    of the form ``...[truncated N chars]...`` is inserted between the head and
    tail.  For extremely small limits that cannot contain the marker, the full
    marker is still returned so the truncation remains visible.
    """
    if limit is None:
        limit = DEFAULT_TOOL_RESULT_LIMIT
    if text is None:
        return "", False, 0
    if not isinstance(text, str):
        text = str(text)
    original = len(text)
    if original <= limit:
        return text, False, original
    if limit <= 0:
        return "", True, original
    plan = _truncation_plan(original, limit)
    if plan is None:
        # There is no room for a meaningful head/tail; keep the marker intact.
        marker = f"...[truncated {original} chars]..."
        return marker, True, original
    head, tail, marker = plan
    return text[:head] + marker + (text[original - tail:] if tail else ""), True, original


def _shrink(value: Any, budget: int, depth: int = 0) -> Any:
    """Best-effort recursive shrink that never produces invalid JSON."""
    if depth >= 50:
        return "[truncated: max depth]"
    if isinstance(value, str):
        if len(value) <= budget:
            return value
        return truncate_text(value, max(1, budget))[0]
    if isinstance(value, list):
        if not value:
            return value
        # Estimate the per-item cost from a small sample so a list of short
        # integers keeps many items while a list of large objects keeps few.
        sample = value[:10]
        average = max(1, result_size(sample) // max(1, len(sample)))
        max_items = max(1, min(len(value), max(1, budget // average)))
        items = value[:max_items]
        child_budget = max(1, budget // max(1, len(items)))
        return [_shrink(item, child_budget, depth + 1) for item in items]
    if isinstance(value, dict):
        if not value:
            return value
        child_budget = max(1, budget // max(1, len(value)))
        return {key: _shrink(item, child_budget, depth + 1) for key, item in value.items()}
    return value


def truncate_result(value: Any, limit: int = DEFAULT_TOOL_RESULT_LIMIT) -> tuple[Any, bool, int]:
    """Safely truncate a JSON-like value.

    Dict keys are preserved.  String values are truncated, long lists keep only
    their first items, and the result is always valid JSON.  Returns
    ``(value, truncated, original_size)``.
    """
    if limit is None:
        limit = DEFAULT_TOOL_RESULT_LIMIT
    original = result_size(value)
    if original <= limit:
        return value, False, original
    if isinstance(value, str):
        # A top-level string is rendered as text, but result_size counts the
        # JSON quotes; leave room for them so the truncated value still fits.
        out, _, _ = truncate_text(value, max(0, limit - 2))
        return out, True, original
    budget = max(1, limit)
    out = value
    for _ in range(32):
        out = _shrink(out, budget)
        if result_size(out) <= limit:
            break
        budget = max(1, budget // 2)
    return out, True, original


# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------

def _first(mapping: Any, *keys: str, default: Any = None) -> Any:
    if not isinstance(mapping, dict):
        return default
    for key in keys:
        if mapping.get(key) is not None:
            return mapping[key]
    return default


def _user_text(session: dict) -> str:
    """姓名（工号）；没有姓名时只显示工号。"""
    name = session.get("display_name")
    username = session.get("username")
    if name and name != username:
        return f"{name}（{username}）"
    return username or "—"


def _display(value: Any) -> str:
    if value is None or value == "":
        return "—"
    return str(value)


def _md_escape(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _fence(text: Any, lang: str = "") -> str:
    """Fence arbitrary text, widening the fence if the text contains ```."""
    text = "" if text is None else str(text)
    runs = re.findall(r"`+", text)
    width = max([3, *(len(run) for run in runs)]) + 1
    fence = "`" * width
    return f"{fence}{lang}\n{text}\n{fence}"


def _summary(content: Any, limit: int = 80) -> str:
    text = "" if content is None else str(content).strip()
    if not text:
        return ""
    first_line = text.splitlines()[0]
    return _md_escape(first_line[:limit])


def _format_time(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return _display(value)


def _rating(value: Any) -> str:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return "—"
    if number == 1:
        return "👍"
    if number == -1:
        return "👎"
    return "—"


def _tags(session: dict) -> list[str]:
    raw = session.get("tags") or []
    if isinstance(raw, str):
        raw = [raw]
    elif isinstance(raw, dict):
        raw = list(raw) if all(isinstance(value, (int, float)) for value in raw.values()) else [raw]
    result: list[str] = []
    for tag in raw:
        value = _first(tag, "tag", "name", "id") if isinstance(tag, dict) else tag
        if value is not None and str(value) not in result:
            result.append(str(value))
    return result


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _usage_total(usage: Any) -> int:
    if not isinstance(usage, dict):
        return 0
    for key in ("total_tokens", "tokens"):
        value = usage.get(key)
        if isinstance(value, dict):
            continue
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                pass
    try:
        return int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
    except (TypeError, ValueError):
        return 0


def _usage_text(usage: Any) -> str:
    if not isinstance(usage, dict) or not usage:
        return "未记录"
    parts: list[str] = []
    for label, key in (("输入", "input_tokens"), ("输出", "output_tokens"),
                       ("缓存读取", "cache_read_tokens"), ("推理", "reasoning_tokens")):
        if usage.get(key) is not None:
            parts.append(f"{label} {usage[key]}")
    if usage.get("model_calls") is not None:
        parts.append(f"模型调用 {usage['model_calls']} 次")
    return "，".join(parts) if parts else "未记录"


def _scope_value(scope: Any, key: str) -> Any:
    if not isinstance(scope, dict):
        return None
    value = scope.get(key)
    if isinstance(value, dict):
        return _first(value, "name", "namespace", default=value)
    return value


# ---------------------------------------------------------------------------
# Tool call normalization
# ---------------------------------------------------------------------------


def _run_map(runs: Any) -> dict[Any, dict]:
    if isinstance(runs, dict):
        return {run.get("id") or key: run for key, run in runs.items() if isinstance(run, dict)}
    return {run.get("id"): run for run in runs or [] if isinstance(run, dict)}


def _normalize_call(item: Any) -> dict | None:
    if not isinstance(item, dict):
        return None
    operation = _first(item, "operation", "name", "tool", "tool_name") or "unknown"
    arguments = _first(item, "arguments", "args", "input", default={})
    if arguments is None:
        arguments = {}
    return {
        "id": _first(item, "id", "action_id", "call_id", "tool_call_id"),
        "call_id": _first(item, "call_id", "tool_call_id"),
        "operation": str(operation),
        "arguments": arguments,
        "source": _first(item, "source", default="—"),
        "status": str(_first(item, "status", "state", default="unknown")),
        "result": item.get("result"),
        "error": item.get("error"),
        "feedback": item.get("feedback"),
        "duration": _first(item, "duration", "elapsed_ms", "duration_ms", "latency_ms"),
    }


def _message_calls(message: dict) -> list[dict]:
    calls: list[dict] = []
    seen: set[Any] = set()
    for key in ("tools", "tool_calls", "actions"):
        for item in message.get(key) or []:
            call = _normalize_call(item)
            if call is None:
                continue
            call_id = call.get("id") if call.get("id") is not None else id(item)
            if call_id in seen:
                continue
            seen.add(call_id)
            calls.append(call)
    return calls


def _turn_calls(turn: dict, run: dict | None) -> list[dict]:
    calls: list[dict] = []
    seen: set[Any] = set()

    def add(item: Any) -> None:
        call = _normalize_call(item)
        if call is None:
            return
        key = call.get("id") if call.get("id") is not None else id(item)
        if key in seen:
            return
        seen.add(key)
        calls.append(call)

    for message in turn.get("assistants") or []:
        for item in _message_calls(message):
            add(item)
    if not calls and run:
        for key in ("tool_calls", "tools", "actions"):
            for item in run.get(key) or []:
                add(item)
    for message in turn.get("tool_messages") or []:
        add({
            "id": message.get("tool_call_id") or message.get("id"),
            "operation": message.get("name") or "tool",
            "arguments": message.get("arguments") or {},
            "source": "tool",
            "status": "completed",
            "result": message.get("content"),
        })
    return calls


def _is_followup(message: dict) -> bool:
    """执行中补充（kind=steer）：属于它所在的那一轮，不另起一轮。"""
    return message.get("role") == "user" and message.get("kind") == "steer"


def _followup_label(message: dict) -> str:
    return "补充（未送达，AI 没有看到）" if message.get("steer_state") == "dropped" else "补充"


def _build_turns(messages: list[dict], runs: Any) -> list[dict]:
    run_by_id = _run_map(runs)
    run_list = list(runs.values()) if isinstance(runs, dict) else list(runs or [])
    turns: list[dict] = []
    current: dict | None = None
    for message in messages:
        role = message.get("role")
        if _is_followup(message) and current is not None:
            current.setdefault("followups", []).append(message)
        elif role == "user":
            current = {"user": message, "assistants": [], "run_id": message.get("run_id")}
            turns.append(current)
        elif role == "assistant":
            if current is None:
                current = {"user": None, "assistants": [], "run_id": message.get("run_id")}
                turns.append(current)
            current["assistants"].append(message)
        elif role == "tool":
            if current is None:
                current = {"user": None, "assistants": [], "run_id": message.get("run_id")}
                turns.append(current)
            current.setdefault("tool_messages", []).append(message)
    for index, turn in enumerate(turns):
        run = run_by_id.get(turn.get("run_id"))
        if run is None:
            for message in turn.get("assistants") or []:
                run = run_by_id.get(message.get("run_id"))
                if run:
                    break
        if run is None and index < len(run_list):
            # Messages exported by the service do not carry run_id; one run per
            # user turn is the normal shape, so fall back to turn order.
            run = run_list[index]
        turn["run"] = run
        turn["calls"] = _turn_calls(turn, run)
    return turns


def _error_of(call: dict) -> Any:
    error = call.get("error")
    if error is not None:
        return error
    result = call.get("result")
    if isinstance(result, dict) and result.get("success") is False and result.get("error") is not None:
        return result["error"]
    return None


def _result_text(result: Any) -> str:
    if result is None:
        return "（无结果）"
    if isinstance(result, str):
        return result
    try:
        return _json(result)
    except (TypeError, ValueError):
        return str(result)


def _feedback_text(feedback: Any) -> str:
    if not feedback:
        return ""
    if isinstance(feedback, list):
        return "；".join(_feedback_text(item) for item in feedback if item)
    if isinstance(feedback, dict):
        parts = [_rating(feedback.get("rating"))]
        if feedback.get("reason"):
            parts.append(str(feedback["reason"]))
        if feedback.get("comment"):
            parts.append(str(feedback["comment"]))
        return "，".join(parts)
    return str(feedback)


def _evidence_text(evidence: Any) -> str:
    if evidence is None:
        return "—"
    if isinstance(evidence, list):
        parts: list[str] = []
        for item in evidence:
            if isinstance(item, dict):
                bits: list[str] = []
                if item.get("tool_index") is not None:
                    try:
                        bits.append(f"T{int(item['tool_index']):02d}")
                    except (TypeError, ValueError):
                        bits.append(str(item["tool_index"]))
                if item.get("operation"):
                    bits.append(f"`{item['operation']}`")
                if item.get("arguments") not in (None, {}):
                    bits.append(_compact_json(item["arguments"]))
                if item.get("result_size") is not None:
                    bits.append(f"{item['result_size']} 字符")
                parts.append(" ".join(bits) if bits else _compact_json(item))
            else:
                parts.append(str(item))
        return "；".join(parts)
    if isinstance(evidence, dict):
        return _compact_json(evidence)
    return str(evidence)


def _normalize_lints(lints: Any) -> list[dict]:
    if not lints:
        return []
    if isinstance(lints, dict):
        for key in ("issues", "items", "lints", "results"):
            value = lints.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        return []
    if isinstance(lints, list):
        return [item for item in lints if isinstance(item, dict)]
    return []


# ---------------------------------------------------------------------------
# Session Markdown
# ---------------------------------------------------------------------------

def _normalize_reasoning(message: Any) -> list[dict]:
    """Read the persisted reasoning blocks; old messages simply have none."""
    raw = message.get("reasoning") if isinstance(message, dict) else None
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    blocks: list[dict] = []
    for item in raw:
        if isinstance(item, dict):
            text = item.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            call_ids = item.get("call_ids") or []
            if isinstance(call_ids, (str, int)):
                call_ids = [call_ids]
            blocks.append({"text": text, "call_ids": [str(value) for value in call_ids if value]})
        elif isinstance(item, str) and item.strip():
            blocks.append({"text": item, "call_ids": []})
    return blocks


def _reasoning_quote(text: Any) -> list[str]:
    """Render one reasoning block as a quote, keeping the model's line breaks."""
    value = "" if text is None else str(text).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not value:
        return []
    body = value.split("\n")
    lines = [f"> **{REASONING_LABEL}**：{body[0]}"]
    lines.extend(f"> {line}" if line else ">" for line in body[1:])
    return lines


def _include_map(options: dict) -> dict[str, bool]:
    """Normalize the include option (dict, or the comma separated query value)."""
    raw = options.get("include")
    if isinstance(raw, dict):
        return {key: bool(raw.get(key, True)) for key in EXPORT_INCLUDE_KEYS}
    if isinstance(raw, str):
        chosen = {item.strip() for item in raw.split(",") if item.strip()}
        return {key: key in chosen for key in EXPORT_INCLUDE_KEYS}
    return {key: True for key in EXPORT_INCLUDE_KEYS}


def _call_matches(call: dict, call_ids: set[str]) -> bool:
    return any(str(call.get(key)) in call_ids for key in ("id", "call_id") if call.get(key) is not None)


def _reasoning_plan(turn: dict) -> tuple[dict[int, str], list[str]]:
    """Attach reasoning blocks to the tool calls they explain.

    ``call_ids`` are the model's tool call ids.  Rows persisted by the service
    carry the action UUID instead (the tool call id is not exported), so when no
    id matches we fall back to output order, which is how the blocks were
    produced.  Blocks without calls, or left over, are the thinking before the
    final answer.
    """
    calls = turn.get("calls") or []
    by_call: dict[int, str] = {}
    final: list[str] = []
    used: set[int] = set()
    cursor = 0
    for message in turn.get("assistants") or []:
        for block in _normalize_reasoning(message):
            call_ids = set(block["call_ids"])
            matched: list[int] = []
            if call_ids:
                for index, call in enumerate(calls):
                    if index not in used and _call_matches(call, call_ids):
                        matched.append(index)
                        used.add(index)
            if matched:
                cursor = max(cursor, matched[-1] + 1)
            if not matched:
                while cursor < len(calls) and cursor in used:
                    cursor += 1
                if cursor < len(calls):
                    matched = [cursor]
                    used.add(cursor)
                    cursor += 1
                else:
                    final.append(block["text"])
                    continue
            by_call.setdefault(matched[0], block["text"])
    return by_call, final


def _render_tool_call(number: int, call: dict, limit: int, reasoning: str | None = None) -> list[str]:
    lines = [f"##### T{number:02d} `{call['operation']}`", ""]
    quote = _reasoning_quote(reasoning)
    if quote:
        lines.extend(quote)
        lines.append("")
    if call.get("id") is not None:
        lines.append(f"- 调用 ID：`{call['id']}`")
    lines.append(f"- 来源：{_display(call.get('source'))}")
    lines.append(f"- 状态：{_display(call.get('status'))}")
    if call.get("duration") is not None:
        lines.append(f"- 耗时：{_display(call['duration'])}")
    result, truncated, original_size = truncate_result(call.get("result"), limit)
    lines.append(f"- 结果大小：{original_size} 字符")
    lines.append("- 参数：")
    lines.append(_fence(_json(call.get("arguments") or {}), "json"))
    if truncated:
        lines.append(f"- 结果（已截断，原始 {original_size} 字符）：")
    else:
        lines.append("- 结果：")
    if result is None:
        lines.append("（无结果）")
    else:
        lang = "json" if isinstance(result, (dict, list)) else "text"
        lines.append(_fence(_result_text(result), lang))
    error = _error_of(call)
    if error is not None:
        lines.append("- 错误：")
        lines.append(_fence(_result_text(error), "json" if isinstance(error, (dict, list)) else "text"))
    if call.get("feedback"):
        lines.append(f"- 反馈：{_feedback_text(call['feedback'])}")
    lines.append("")
    return lines


def _render_snapshot_sections(lines: list[str], prompt_hash: Any, snapshot: Any, include: dict) -> None:
    if isinstance(snapshot, str):
        snapshot = {"system_prompt": snapshot}
    missing = MISSING_SNAPSHOT if prompt_hash else NO_SNAPSHOT
    sections = (
        ("prompt", "## 4. 当时的系统提示词"),
        ("skills", "## 5. 当时的 Skills"),
        ("catalog", "## 6. 当时的工具目录"),
    )
    for key, heading in sections:
        lines.extend([heading, ""])
        if not include.get(key, True):
            lines.extend(["> 已按导出选项省略", ""])
            continue
        if not isinstance(snapshot, dict):
            lines.extend([f"> {missing}", ""])
            continue
        if key == "prompt":
            text = snapshot.get("system_prompt")
            lines.extend([_fence(text, "text") if text is not None else "> 快照中没有系统提示词", ""])
        elif key == "skills":
            skills = snapshot.get("skills")
            if not skills:
                lines.extend(["> 快照中没有 Skills", ""])
            elif isinstance(skills, dict):
                for skill_id, content in skills.items():
                    lines.extend([f"### /skills/{skill_id}/SKILL.md", "", _fence(content, "text"), ""])
            elif isinstance(skills, list):
                for item in skills:
                    if isinstance(item, dict):
                        skill_id = _first(item, "id", "name", default="skill")
                        content = _first(item, "content", "text", default="")
                    else:
                        skill_id, content = "skill", item
                    lines.extend([f"### /skills/{skill_id}/SKILL.md", "", _fence(content, "text"), ""])
            else:
                lines.extend([_fence(str(skills), "text"), ""])
        else:
            catalog = snapshot.get("tool_catalog")
            if catalog is None:
                lines.extend(["> 快照中没有工具目录", ""])
            else:
                lines.extend([_fence(_json(catalog), "json"), ""])

def build_session_markdown(
    session: dict,
    messages: list[dict],
    runs: Any,
    prompt_snapshot: Any = None,
    lints: Any = None,
    options: dict | None = None,
) -> str:
    """Build a single-session review bundle as Markdown.

    ``messages`` should be ordered oldest first.  Tool calls are read from each
    assistant message's ``tools`` list (the shape persisted by the service);
    when absent, they fall back to the matching run's ``tool_calls`` / ``tools``
    / ``actions`` list.  ``runs`` may be a list of run rows or a mapping of run
    id to run row.
    """
    options = options or {}
    include = _include_map(options)
    max_result = _as_int(options.get("max_tool_result"), DEFAULT_TOOL_RESULT_LIMIT)
    exported_at = options.get("exported_at") or datetime.now(timezone.utc).isoformat(timespec="seconds")

    session = session or {}
    messages = list(messages or [])
    if isinstance(runs, dict):
        runs = [{**run, "id": run.get("id") or key} for key, run in runs.items() if isinstance(run, dict)]
    else:
        runs = list(runs or [])
    turns = _build_turns(messages, runs)
    all_calls = [call for turn in turns for call in turn["calls"]]
    latest_run = runs[-1] if runs else None

    show_reasoning = include.get("reasoning", True)
    reasoning_count = sum(len(_normalize_reasoning(message)) for message in messages)
    reasoning_by_call: dict[int, dict[int, str]] = {}
    final_reasoning: dict[int, list[str]] = {}
    if show_reasoning:
        for index, turn in enumerate(turns):
            by_call, final = _reasoning_plan(turn)
            reasoning_by_call[index] = by_call
            final_reasoning[index] = final

    scope = session.get("scope") or (latest_run or {}).get("scope") or {}
    cluster = _scope_value(scope, "env") or session.get("cluster") or session.get("env")
    namespace = _scope_value(scope, "namespace")
    deployment = _scope_value(scope, "deployment")
    pod = _scope_value(scope, "pod")
    usage = session.get("usage") or (latest_run or {}).get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    prompt_hash = session.get("prompt_hash") or (latest_run or {}).get("prompt_hash")
    run_usage = (latest_run or {}).get("usage")
    if not isinstance(run_usage, dict):
        run_usage = {}
    model = (session.get("model") or (usage or {}).get("model")
             or (latest_run or {}).get("model") or run_usage.get("model"))
    skill_ids = session.get("skill_ids") or session.get("skills") or (latest_run or {}).get("skill_ids") or []
    if isinstance(skill_ids, str):
        skill_ids = [skill_ids]
    skill_ids = [item.get("id") if isinstance(item, dict) else item for item in skill_ids]
    skill_ids = [item for item in skill_ids if item]

    deleted_at = session.get("deleted_at")
    if session.get("deleted") is True or deleted_at:
        deleted_text = "已删除" + (f"（{_format_time(deleted_at)}）" if deleted_at else "")
    else:
        deleted_text = "否"

    lines: list[str] = [TITLE, ""]
    lines.extend([
        f"> 导出时间：{exported_at}", ">",
        f"> 会话标题：{_md_escape(_display(session.get('title')))}", ">",
        f"> 集群：{_display(cluster)}", ">",
        f"> 模型：{_display(model)}", ">",
        f"> 提示词版本：{_display(prompt_hash)}", ">",
        "> 注意：包含工具输出，可能含敏感信息（已脱敏），请妥善保管。",
        "",
    ])

    lines.extend(["## 0. 给编码 Agent 的任务说明", "", _fence(ANALYSIS_TASK, "text"), ""])

    lines.extend(["## 1. 会话概览", ""])
    lines.extend([
        f"- 标题：{_md_escape(_display(session.get('title')))}",
        f"- 用户：{_md_escape(_user_text(session))}",
        f"- 渠道：{_display(session.get('channel'))}",
        f"- 创建时间：{_format_time(session.get('created_at'))}",
        f"- 更新时间：{_format_time(session.get('updated_at'))}",
        f"- 是否已删除：{deleted_text}",
        f"- 集群：{_display(cluster)}",
        f"- namespace：{_display(namespace)}",
        f"- deployment：{_display(deployment)}",
        f"- pod：{_display(pod)}",
        f"- 启用的 Skills：{', '.join(f'/skills/{item}/SKILL.md' for item in skill_ids) if skill_ids else '无（仅内置 kubedoor-visual）'}",
        f"- 提示词版本：{_display(prompt_hash)}",
        f"- 模型：{_display(model)}",
        f"- token 用量：{_usage_text(usage)}",
        f"- 轮数：{len(turns)}",
        f"- 工具调用数：{len(all_calls)}",
    ])
    if show_reasoning:
        lines.append(
            f"- {REASONING_LABEL}：{reasoning_count} 段" if reasoning_count
            else f"- {REASONING_LABEL}：{NO_REASONING}")
    lines.append("")

    lines.extend([
        "## 2. 时间线", "",
        "| # | 时间 | 角色 | 摘要 | 工具 | 结果大小 | 状态 |",
        "|---|---|---|---|---|---|---|",
    ])
    turn_by_message: dict[Any, dict] = {}
    for turn in turns:
        for message in turn.get("assistants") or []:
            turn_by_message[message.get("id")] = turn
    for index, message in enumerate(messages, 1):
        role = message.get("role")
        calls = _message_calls(message)
        if not calls and role == "assistant":
            turn = turn_by_message.get(message.get("id"))
            assistants = (turn or {}).get("assistants") or []
            if turn and assistants and assistants[0].get("id") == message.get("id"):
                for key in ("tool_calls", "tools", "actions"):
                    calls = [_normalize_call(item) for item in ((turn.get("run") or {}).get(key) or [])]
                    calls = [call for call in calls if call]
                    if calls:
                        break
        if role == "tool":
            calls = [{"operation": message.get("name") or "tool", "result": message.get("content"), "status": "completed"}]
        tool_names = ", ".join(_md_escape(call["operation"]) for call in calls) if calls else "—"
        size = sum(result_size(call.get("result")) for call in calls)
        size_text = f"{size} 字符" if calls else "—"
        statuses = list(dict.fromkeys(str(call.get("status")) for call in calls))
        status_text = ", ".join(_md_escape(item) for item in statuses) if calls else "—"
        role_text = f"{role}（{_followup_label(message)}）" if _is_followup(message) else (role or "—")
        lines.append(
            f"| {index} | {_md_escape(_format_time(message.get('created_at')))} | {_md_escape(role_text)} | "
            f"{_summary(message.get('content')) or '—'} | {tool_names} | {size_text} | {status_text} |"
        )
    lines.append("")

    lines.extend(["## 3. 逐轮记录", ""])
    tool_number = 0
    for turn_index, turn in enumerate(turns, 1):
        lines.extend([f"### 第 {turn_index} 轮", ""])
        lines.extend(["#### 用户", ""])
        user_content = (turn.get("user") or {}).get("content")
        lines.extend([str(user_content) if user_content not in (None, "") else "（空）", ""])
        if turn.get("followups"):
            # 执行中补充：用户在 AI 执行这一轮时发的消息，在当时那批工具调用结束后交给 AI
            lines.extend(["#### 执行中补充", ""])
            for message in turn["followups"]:
                lines.append(f"- {_format_time(message.get('created_at'))}（{_followup_label(message)}）：{message.get('content') or ''}")
            lines.append("")
        if turn["calls"]:
            lines.extend(["#### 工具调用", ""])
            for call_index, call in enumerate(turn["calls"]):
                tool_number += 1
                lines.extend(_render_tool_call(
                    tool_number, call, max_result,
                    reasoning_by_call.get(turn_index - 1, {}).get(call_index)))
        final_blocks = final_reasoning.get(turn_index - 1) or []
        if final_blocks:
            lines.extend(["#### 助手思考", ""])
            for block in final_blocks:
                lines.extend(_reasoning_quote(block))
                lines.append("")
        lines.extend(["#### 助手", ""])
        assistant_contents = [str(message.get("content") or "") for message in turn.get("assistants") or []]
        if assistant_contents:
            lines.extend(["\n\n".join(assistant_contents), ""])
        else:
            lines.extend(["（本轮没有助手回复）", ""])
        for message in turn.get("assistants") or []:
            if message.get("feedback"):
                lines.extend([f"> 反馈：{_feedback_text(message['feedback'])}", ""])

    _render_snapshot_sections(lines, prompt_hash, prompt_snapshot, include)

    lines.extend(["## 7. 自动发现的问题（Linter）", ""])
    issues = _normalize_lints(lints)
    if not issues:
        lines.extend(["未发现自动问题。", ""])
    else:
        lines.extend(["| 规则 | 严重度 | 说明 | 证据 |", "|---|---|---|---|"])
        for issue in issues:
            rule = _first(issue, "id", "rule", "rule_id", default="unknown")
            severity = _first(issue, "severity", "level", default="—")
            message = _first(issue, "message", "description", "desc", default="")
            lines.append(
                f"| `{_md_escape(rule)}` | {_md_escape(severity)} | {_md_escape(message)} | "
                f"{_md_escape(_evidence_text(issue.get('evidence')))} |"
            )
        lines.append("")

    lines.extend([
        "## 8. 分析清单与输出要求", "",
        "请按第 0 节的分析清单执行，每条发现引用具体的消息/工具编号（如 T07）。", "",
        "输出：",
        "- P0/P1/P2 问题清单：现象、证据、根因、建议修改（文件/行或 Skill 原文）、预期收益、验证方式",
        "- 做得好的地方（避免改坏）",
        "- 可直接应用的 patch（Skills / 代码 / 测试）",
        "- 需要人工确认的决策点", "",
        "约束：",
        "- 区分“偶发模型错误”和“系统性缺口”，不要为单个会话改坏通用规则",
        "- 保持向后兼容（旧 agent 404 要有回退）",
        "- 不改变权限语义，除非有明确理由",
        "- 所有改动要有测试",
        "",
    ])
    return "\n".join(lines)


def _json_run(run: dict) -> dict:
    skill_ids = run.get("skill_ids") or []
    if isinstance(skill_ids, str):
        skill_ids = [skill_ids]
    skill_ids = [item.get("id") if isinstance(item, dict) else item for item in skill_ids]
    usage = run.get("usage")
    return {
        "id": run.get("id"),
        "status": run.get("status"),
        "scope": run.get("scope") or {},
        "skill_ids": [item for item in skill_ids if item],
        "usage": usage if isinstance(usage, dict) else {},
        "prompt_hash": run.get("prompt_hash"),
        "created_at": run.get("created_at"),
    }


def _json_message(message: dict, include: dict, limit: int) -> dict:
    tools: list[dict] = []
    if include.get("tools", True):
        for call in _message_calls(message):
            result, _truncated, _size = truncate_result(call.get("result"), limit)
            tools.append({
                "id": call.get("id"),
                "operation": call.get("operation"),
                "arguments": call.get("arguments") or {},
                "source": call.get("source"),
                "status": call.get("status"),
                "result": result,
                "error": call.get("error"),
            })
    content = message.get("content")
    exported = {
        "id": message.get("id"),
        "role": message.get("role"),
        "created_at": message.get("created_at"),
        "content": content if isinstance(content, str) else "",
        "scope": message.get("scope") or {},
        "reasoning": _normalize_reasoning(message) if include.get("reasoning", True) else [],
        "tools": tools,
    }
    if _is_followup(message):
        # 执行中补充：delivered = 交给了 AI，dropped = 任务停止 / 失败时还没交出去
        exported.update(kind="steer", steer_state=message.get("steer_state"), queued_at=message.get("queued_at"))
    return exported


def build_session_json(
    session: dict,
    messages: list[dict],
    runs: Any,
    prompt_snapshot: Any = None,
    lints: Any = None,
    options: dict | None = None,
) -> str:
    """Build the same review bundle as JSON for programmatic consumption.

    The top-level key order is part of the contract (``schema_version`` first,
    ``lints`` last); ``json.dumps`` keeps insertion order.  ``options`` is
    normalized to ``range`` / ``include`` / ``max_tool_result`` so a reader can
    tell what was left out.
    """
    options = options or {}
    include = _include_map(options)
    max_result = _as_int(options.get("max_tool_result"), DEFAULT_TOOL_RESULT_LIMIT)
    exported_at = options.get("exported_at") or datetime.now(timezone.utc).isoformat(timespec="seconds")

    session = session or {}
    messages = list(messages or [])
    if isinstance(runs, dict):
        runs = [{**run, "id": run.get("id") or key} for key, run in runs.items() if isinstance(run, dict)]
    else:
        runs = [run for run in (runs or []) if isinstance(run, dict)]
    latest_run = runs[-1] if runs else {}
    prompt_hash = session.get("prompt_hash") or latest_run.get("prompt_hash")
    if isinstance(prompt_snapshot, str):
        prompt_snapshot = {"system_prompt": prompt_snapshot}
    snapshot = prompt_snapshot if isinstance(prompt_snapshot, dict) else {}

    payload = {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "kind": EXPORT_KIND,
        "exported_at": exported_at,
        "options": {
            "range": str(options.get("range") or "all"),
            "include": include,
            "max_tool_result": max_result,
        },
        "session": {
            "id": session.get("id"),
            "title": session.get("title"),
            "username": session.get("username"),
            "created_at": session.get("created_at"),
            "updated_at": session.get("updated_at"),
            "deleted_at": session.get("deleted_at"),
        },
        "runs": [_json_run(run) for run in runs],
        "messages": [_json_message(message, include, max_result) for message in messages],
        "prompt": {
            "hash": prompt_hash,
            "system_prompt": snapshot.get("system_prompt") if include.get("prompt", True) else None,
            "tool_catalog": snapshot.get("tool_catalog") if include.get("catalog", True) else None,
            "skills": snapshot.get("skills") if include.get("skills", True) else None,
        },
        "lints": _normalize_lints(lints),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)


# ---------------------------------------------------------------------------
# Index and ZIP
# ---------------------------------------------------------------------------

def _session_lints(session: dict, lints: Any) -> list[dict]:
    session_id = session.get("id")
    if not lints:
        return []
    if isinstance(lints, dict):
        if session_id in lints:
            value = lints[session_id]
            return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []
        for key in ("issues", "items", "lints", "results"):
            value = lints.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)
                        and item.get("session_id") in (None, session_id)]
        return []
    if isinstance(lints, list):
        return [item for item in lints if isinstance(item, dict)
                and item.get("session_id") in (None, session_id)]
    return []


def build_index_markdown(sessions: list[dict], lints: Any = None) -> str:
    """Build a multi-session index with cross-session aggregates.

    ``lints`` may be a mapping of session id to a list of findings, or a list
    of findings carrying ``session_id``.  Findings without ``session_id`` are
    treated as applying to every session.
    """
    sessions = list(sessions or [])
    lines: list[str] = [
        "# KubeDoor AI 会话复盘索引", "",
        f"> 导出时间：{datetime.now(timezone.utc).isoformat(timespec='seconds')}", ">",
        f"> 会话数：{len(sessions)}", ">",
        "> 注意：包含工具输出，可能含敏感信息（已脱敏），请妥善保管。",
        "",
        "## 会话索引", "",
        "| 会话 | 标题 | 用户（姓名/工号） | 时间 | 状态 | 集群 | 标签 | 评分 | 轮数 | 工具调用 | token | prompt_hash | Linter 问题数 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for session in sessions:
        session_id = session.get("id")
        title = _display(session.get("title"))
        if session_id:
            title = f"[{_md_escape(title)}](sessions/{session_id}.md)"
        else:
            title = _md_escape(title)
        tags = _tags(session)
        lint_count = len(_session_lints(session, lints))
        deleted = "已删除" if session.get("deleted_at") or session.get("deleted") is True else "正常"
        cluster = session.get("cluster") or _scope_value(session.get("scope"), "env")
        lines.append(
            f"| {_md_escape(session_id or '—')} | {title} | {_md_escape(_user_text(session))} | "
            f"{_md_escape(_format_time(session.get('updated_at') or session.get('created_at')))} | "
            f"{deleted} | {_md_escape(_display(cluster))} | "
            f"{_md_escape(', '.join(tags) if tags else '—')} | {_rating(session.get('rating'))} | "
            f"{_as_int(session.get('turns'))} | {_as_int(session.get('tool_calls'))} | "
            f"{_as_int(_usage_total(session.get('usage')) if session.get('usage') else session.get('tokens'))} | "
            f"`{_md_escape(session.get('prompt_hash') or '（未记录）')}` | {lint_count} |"
        )
    lines.append("")

    total_turns = sum(_as_int(session.get("turns")) for session in sessions)
    total_calls = sum(_as_int(session.get("tool_calls")) for session in sessions)
    all_issues = [(session, issue) for session in sessions for issue in _session_lints(session, lints)]

    lines.extend([
        "## 跨会话聚合", "",
        "### 总览", "",
        f"- 会话数：{len(sessions)}",
        f"- 轮数：{total_turns}",
        f"- 工具调用：{total_calls}",
        f"- Linter 问题：{len(all_issues)}",
        "",
        "### 按规则", "",
        "| 规则 | 数量 |",
        "|---|---|",
    ])
    rule_counts = Counter(str(_first(issue, "id", "rule", "rule_id", default="unknown")) for _, issue in all_issues)
    for rule, count in sorted(rule_counts.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"| `{_md_escape(rule)}` | {count} |")
    if not rule_counts:
        lines.append("| （无） | 0 |")

    lines.extend(["", "### 按 prompt_hash", "", "| prompt_hash | 会话数 | Linter 问题数 |", "|---|---|---|"])
    hash_sessions: Counter[str] = Counter()
    hash_lints: Counter[str] = Counter()
    for session in sessions:
        hash_key = str(session.get("prompt_hash") or "（未记录）")
        hash_sessions[hash_key] += 1
        hash_lints[hash_key] += len(_session_lints(session, lints))
    for hash_key, count in sorted(hash_sessions.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"| `{_md_escape(hash_key)}` | {count} | {hash_lints[hash_key]} |")
    if not hash_sessions:
        lines.append("| （无） | 0 | 0 |")

    lines.extend(["", "### 按标签", "", "| 标签 | 会话数 | Linter 问题数 |", "|---|---|---|"])
    tag_sessions: Counter[str] = Counter()
    tag_lints: Counter[str] = Counter()
    for session in sessions:
        tags = _tags(session) or ["（无标签）"]
        for tag in tags:
            tag_sessions[tag] += 1
            tag_lints[tag] += len(_session_lints(session, lints))
    for tag, count in sorted(tag_sessions.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"| {_md_escape(tag)} | {count} | {tag_lints[tag]} |")
    if not tag_sessions:
        lines.append("| （无） | 0 | 0 |")
    lines.append("")
    return "\n".join(lines)


def build_zip(files: dict[str, str | bytes]) -> bytes:
    """Build an in-memory ZIP preserving the caller's file order.

    String contents are encoded as UTF-8.  Non-ASCII file names are stored as
    UTF-8 by :mod:`zipfile`.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in (files or {}).items():
            if not isinstance(name, str):
                raise TypeError("ZIP 文件名必须是字符串")
            if isinstance(content, str):
                data = content.encode("utf-8")
            elif isinstance(content, (bytes, bytearray)):
                data = bytes(content)
            else:
                raise TypeError(f"不支持的文件内容类型: {type(content).__name__}")
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, data)
    return buffer.getvalue()
