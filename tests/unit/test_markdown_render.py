from __future__ import annotations

from app.markdown_render import render_markdown, render_markdown_highlighted


def test_renders_headings_lists_and_emphasis():
    html = str(render_markdown("## 小结\n\n**加粗**\n\n- 第一条\n- 第二条"))
    assert "<h2>小结</h2>" in html
    assert "<strong>加粗</strong>" in html
    assert "<ul>" in html and "<li>第一条</li>" in html


def test_renders_fenced_code_and_tables():
    html = str(
        render_markdown(
            "```python\nprint('hi')\n```\n\n| 列 | 说明 |\n| --- | --- |\n| a | b |"
        )
    )
    assert "<pre><code" in html
    assert "print(&#x27;hi&#x27;)" in html or "print('hi')" in html
    assert "<table>" in html and "<th>列</th>" in html


def test_single_newlines_become_line_breaks():
    html = str(render_markdown("第一行\n第二行"))
    assert "<br" in html


def test_raw_html_is_escaped_not_executed():
    html = str(render_markdown('<script>alert("x")</script>\n\n<b>粗</b>'))
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "<b>粗</b>" not in html


def test_javascript_links_are_not_emitted():
    html = str(render_markdown("[点我](javascript:alert(1))"))
    # markdown-it 拒绝该协议：不会生成 <a>，只把原文当普通文本
    assert "<a " not in html
    assert 'href="javascript:' not in html.lower()


def test_external_links_open_safely():
    html = str(render_markdown("[文档](https://example.com/a?b=1)"))
    assert 'href="https://example.com/a?b=1"' in html
    assert 'target="_blank"' in html
    assert "noopener" in html and "noreferrer" in html


def test_empty_content_renders_nothing():
    assert str(render_markdown(None)) == ""
    assert str(render_markdown("   \n  ")) == ""


def test_highlight_only_touches_text_nodes():
    keyword = "隔离级别"
    html = str(
        render_markdown_highlighted(
            "**隔离级别** 共四种，见 `隔离级别` 表。",
            keyword,
        )
    )
    assert "<mark>隔离级别</mark>" in html
    # 标签本身不能被插入 mark
    assert "<mark>" in html
    assert "&lt;mark" not in html
    # 属性/标签名没有被破坏
    assert "<strong>" in html and "<code>" in html


def test_highlight_escapes_keyword_before_matching():
    html = str(render_markdown_highlighted("使用 a < b 比较", "<"))
    assert "&lt;" in html
    assert "<mark>&lt;</mark>" in html


def test_renders_imported_latex_inline_and_aligned_display():
    text = (
        "补码 " + r"\(\overline B\)" + "\n"
        + "\\[\n" + r"\begin{aligned} B+\overline B &= 1 \\ B\overline B &= 0 \end{aligned}"
        + "\n\\]\n" + "结论"
    )
    html = str(render_markdown_highlighted(text, "B"))
    assert 'display="inline"' in html and "<mover" in html
    assert 'display="block"' in html and html.count("<mtr") == 2
    assert "<mi><mark>" not in html and "<mi>B</mi>" in html
    assert "<p>结论</p>" in html


def test_latex_in_code_stays_literal():
    html = str(render_markdown(r"代码：`\(\overline B\)`"))
    assert "<math" not in html and r"\(\overline B\)" in html


def test_invalid_latex_remains_readable():
    html = str(render_markdown(r"错误 \(\frac\) 后续正文"))
    assert r"\(\frac\)" in html and "后续正文" in html


def test_latex_text_cannot_insert_html():
    html = str(render_markdown(r"\(\text{<img src=x onerror=alert(1)>}\)"))
    assert "<img" not in html
    assert "&lt;img" in html
