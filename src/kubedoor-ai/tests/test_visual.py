"""可视化围栏块：IM 降级、网络路径模板。"""
from kubedoor_ai.im.engine import _strip_visual_fences
from kubedoor_ai.public_share import _render_network_path_svg


def test_im_strips_svg_html_and_visual_fences():
    content = (
        "问题已定位。\n\n"
        "```svg\n<svg><title>访问链路</title></svg>\n```\n\n"
        "中间结论。\n\n"
        "```html\n<div><h2>调用链</h2></div>\n```\n\n"
        '```kubedoor-visual\n{"type":"network-path","title":"安全组路径"}\n```\n\n'
        "最终结论。"
    )
    result = _strip_visual_fences(content)
    assert "```" not in result
    assert "<svg" not in result
    assert "<div>" not in result
    assert "（图示：访问链路，请在网页端查看）" in result
    assert "（图示：调用链，请在网页端查看）" in result
    assert "（图示：安全组路径，请在网页端查看）" in result
    assert "问题已定位。" in result and "最终结论。" in result


def test_im_strips_unclosed_visual_fence():
    result = _strip_visual_fences("```svg\n<svg><title>半截</title>")
    assert result == "（图示：半截，请在网页端查看）"


def test_im_visual_fallbacks_and_non_visual_fences():
    assert _strip_visual_fences('```kubedoor-visual\n{bad json\n```') == (
        "（图示：结构化图表，请在网页端查看）"
    )
    assert _strip_visual_fences('```svg\n<svg viewBox="0 0 680 100"><rect/></svg>\n```') == (
        "（图示：SVG 图，请在网页端查看）"
    )
    assert _strip_visual_fences("```yaml\nx: 1\n```") == "```yaml\nx: 1\n```"


def test_network_path_template_escapes_labels_and_marks_blocked():
    spec = {
        "type": "network-path",
        "title": '<script>alert(1)</script>',
        "summary": "同 VPC 可达，阻断在安全组",
        "source": {"label": "测试子网", "sub": "12 个子网", "tone": "neutral"},
        "hops": [
            {"label": "跳板机", "sub": "已放通", "tone": "ok", "verdict": "pass"},
            {"label": "安全组", "sub": "仅 3306", "tone": "danger", "verdict": "blocked"},
        ],
        "target": {"label": "数据库", "sub": "只读实例", "tone": "ok"},
        "verdict": {"state": "blocked", "text": "唯一阻断点在安全组"},
    }
    svg = _render_network_path_svg(spec)
    assert 'viewBox="0 0 680 274"' in svg
    assert "阻断" in svg and "唯一阻断点在安全组" in svg
    assert "stroke-dasharray" in svg
    assert "<script>alert" not in svg
    assert "&lt;script&gt;" in svg
