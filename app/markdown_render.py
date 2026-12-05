"""AI 生成内容与会话正文的 Markdown 渲染。

导入的聊天记录和模型输出都是 Markdown 片段。这里统一渲染成 HTML，
并保持两条硬性约束：

1. 不执行原始 HTML：``html=False``，正文里的 ``<script>`` 只会以文本显示；
2. 链接不逃逸：``javascript:`` 等协议被 markdown-it 拦截，外链统一
   ``target="_blank" rel="noopener noreferrer nofollow"``。
"""

from __future__ import annotations

import re
from functools import lru_cache
from html import unescape
from typing import Any
from xml.etree.ElementTree import tostring

from latex2mathml.converter import convert_to_element
from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_inline import StateInline
from markupsafe import Markup, escape

_md = MarkdownIt("commonmark", {"html": False, "breaks": True})
_md.enable(["table", "strikethrough"])


def _render_link_open(self, tokens, idx, options, env):
    tokens[idx].attrSet("target", "_blank")
    tokens[idx].attrSet("rel", "noopener noreferrer nofollow")
    return self.renderToken(tokens, idx, options, env)


_md.add_render_rule("link_open", _render_link_open)

_MAX_MATH_LENGTH = 4000
_INLINE_MATH = re.compile(r"\\\(((?:[^\\\n]|\\[^\n])*?)\\\)")
_DISPLAY_MATH = re.compile(r"\\\[((?:[^\\]|\\[\s\S])*?)\\\]")
_MACRO_DEFINITION = re.compile(r"\\(?:def|newcommand|newenvironment|DeclareMathOperator)\b")
_MATH_TAGS = {
    "math", "mrow", "mi", "mn", "mo", "mtext", "mspace", "mstyle", "mfrac", "msqrt",
    "mroot", "msub", "msup", "msubsup", "mover", "munder", "munderover", "mtable",
    "mtr", "mtd", "mpadded", "mphantom", "menclose", "mmultiscripts", "mprescripts", "none",
}
_MATH_ATTRIBUTES = {
    "xmlns", "display", "displaystyle", "scriptlevel", "mathvariant", "mathsize",
    "mathcolor", "mathbackground", "accent", "accentunder", "stretchy", "symmetric",
    "fence", "separator", "largeop", "movablelimits", "lspace", "rspace", "minsize",
    "maxsize", "linethickness", "width", "height", "depth", "voffset", "columnalign",
    "rowalign", "columnspacing", "rowspacing", "columnlines", "rowlines", "columnspan",
    "rowspan", "frame", "notation",
}
_TAG_SPLIT = re.compile(r"(<math\b[^>]*>.*?</math>|<[^>]*>)", re.DOTALL)


def _math_inline(state: StateInline, silent: bool) -> bool:
    if not state.src.startswith((r"\(", r"\["), state.pos):
        return False
    display = state.src[state.pos + 1] == "["
    pattern = _DISPLAY_MATH if display else _INLINE_MATH
    match = pattern.match(state.src, state.pos, min(state.posMax, state.pos + _MAX_MATH_LENGTH + 4))
    if match is None or not match[1].strip():
        return False
    if not silent:
        token = state.push("math_inline", "", 0)
        token.content = match[1]
        token.markup = match[0][:2]
    state.pos = match.end()
    return True


def _math_block(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    pos = state.bMarks[start] + state.tShift[start]
    if state.is_code_block(start) or state.src[pos:state.eMarks[start]].strip() != r"\[":
        return False
    for line in range(start + 1, end):
        if state.eMarks[line] - pos > _MAX_MATH_LENGTH + 4:
            return False
        if not state.isEmpty(line) and state.sCount[line] < state.blkIndent:
            return False
        marker = state.src[state.bMarks[line] + state.tShift[line]:state.eMarks[line]].strip()
        if marker == r"\[":
            return False
        if marker == r"\]":
            content = state.getLines(start + 1, line, state.blkIndent, False)
            if not content.strip():
                return False
            if not silent:
                token = state.push("math_block", "", 0)
                token.content = content
                token.markup = r"\["
                token.map = [start, line + 1]
                state.line = line + 1
            return True
    return False


def _render_math(self, tokens, idx, options, env) -> str:
    token = tokens[idx]
    display = token.markup == r"\["
    closing = r"\]" if display else r"\)"
    fallback = f'<code>{escape(token.markup + token.content + closing)}</code>'
    if _MACRO_DEFINITION.search(token.content):
        return fallback
    try:
        # The converter recognizes split (also unnumbered) for aligned rows.
        latex = token.content.replace(r"\begin{aligned}", r"\begin{split}")
        latex = latex.replace(r"\end{aligned}", r"\end{split}")
        math = convert_to_element(latex, display="block" if display else "inline")
        for node in math.iter():
            if node.tag not in _MATH_TAGS:
                return fallback
            for attribute in tuple(node.attrib):
                if attribute not in _MATH_ATTRIBUTES or (attribute == "xmlns" and node is not math):
                    del node.attrib[attribute]
            # The converter stores some symbols as numeric references. Decode the
            # text nodes only, then let the XML serializer escape markup again.
            if node.text:
                node.text = unescape(node.text)
        rendered = tostring(math, encoding="unicode")
    except Exception:
        # Invalid imported formulas must not hide the rest of the message.
        return fallback
    return f'<span class="math-display">{rendered}</span>' if display else rendered


_md.inline.ruler.before("escape", "math_inline", _math_inline)
_md.block.ruler.before("paragraph", "math_block", _math_block, {"alt": ["paragraph"]})
_md.add_render_rule("math_inline", _render_math)
_md.add_render_rule("math_block", _render_math)


@lru_cache(maxsize=1024)
def _render(text: str) -> str:
    return _md.render(text)


def render_markdown(text: Any) -> Markup:
    """把 Markdown 渲染成安全的 HTML；空内容返回空片段。"""
    if text is None:
        return Markup("")
    value = str(text)
    if not value.strip():
        return Markup("")
    return Markup(_render(value))


def _highlight_text(text: str, needle: str) -> str:
    lowered = text.lower()
    target = needle.lower()
    if not target or target not in lowered:
        return text
    out: list[str] = []
    start = 0
    while True:
        pos = lowered.find(target, start)
        if pos < 0:
            out.append(text[start:])
            break
        out.append(text[start:pos])
        out.append(f"<mark>{text[pos : pos + len(needle)]}</mark>")
        start = pos + len(needle)
    return "".join(out)


def render_markdown_highlighted(text: Any, keyword: str | None = None) -> Markup:
    """渲染 Markdown，并在文本节点内高亮关键词（不触碰标签与属性）。"""
    html = str(render_markdown(text))
    if not keyword or not keyword.strip():
        return Markup(html)
    needle = str(escape(keyword.strip()))
    parts = _TAG_SPLIT.split(html)
    for index, part in enumerate(parts):
        if part.startswith("<") and part.endswith(">"):
            continue
        parts[index] = _highlight_text(part, needle)
    return Markup("".join(parts))
