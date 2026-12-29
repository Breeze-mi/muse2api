# Adapted from www222fff/muse2api (MIT), drivers/browser/html_markdown.py.
# MIT License
#
# Copyright (c) 2026 www222fff
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Convert a muse.ai agent bubble's innerHTML to markdown.

The page renders the assistant's markdown to HTML, so reading the bubble's
``innerText`` (the old behaviour) returns the *rendered* text: headings lose
their ``#`` markers, list items lose their ``-``/``1.`` markers, code fences
and tables flatten, and zero-width characters the renderer inserts leak into
the reply. The raw markdown is not exposed anywhere else the driver can reach
without a live protocol discovery (no network interception or copy-action
plumbing exists), so the bubble HTML is converted back to markdown here.

The converter is deterministic and stdlib-only: it builds a small element
tree with ``html.parser`` and renders it with fixed rules for headings,
lists, code, tables, links and emphasis. Zero-width characters
(U+200B/U+FEFF) are removed from ordinary text. Meaningful joiners and code
contents are preserved.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\ufeff"), None)
_WS_RUN = re.compile(r"\s+")
_LANGUAGE = re.compile(r"language-([\w+-]+)")
_VOID = {"br", "hr", "img", "input", "meta", "link", "wbr", "source"}
_DROPPED = {"script", "style", "svg", "button"}
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_BLOCK_CONTAINERS = {"div", "section", "article", "main", "figure", "figcaption",
                     "details", "summary", "header", "footer"}


class _Node:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag: str, attrs: dict[str, str]) -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list[_Node | str] = []


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root", {})
        self._stack = [self.root]
        self._dropped = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        hidden = "hidden" in values or bool(re.search(r"display\s*:\s*none", values.get("style") or "", re.I))
        # Muse's lazy Markdown loader includes flattened, invisible text for
        # sizing its skeleton. It is replaced by the formatted message later;
        # converting it would lose fences, line breaks and code indentation.
        loading_message = values.get("data-hatch-loading-state") == "chat_message"
        if self._dropped or tag in _DROPPED or hidden or loading_message:
            # Void tags never get an end tag, so counting them would keep the
            # dropped subtree open forever and swallow the rest of the reply.
            if tag not in _VOID:
                self._dropped += 1
            return
        node = _Node(tag, {k: v or "" for k, v in attrs})
        self._stack[-1].children.append(node)
        if tag not in _VOID:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self._dropped and tag not in _DROPPED:
            self._stack[-1].children.append(_Node(tag, {k: v or "" for k, v in attrs}))

    def handle_endtag(self, tag: str) -> None:
        if self._dropped:
            if tag not in _VOID:
                self._dropped -= 1
            return
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                return

    def handle_data(self, data: str) -> None:
        if not self._dropped:
            self._stack[-1].children.append(data)


def _plain_text(node: _Node) -> str:
    if node.tag == "br":
        return "\n"
    parts: list[str] = []
    for child in node.children:
        parts.append(child if isinstance(child, str) else _plain_text(child))
    return "".join(parts)


def _inline(children: list[_Node | str]) -> str:
    """Inline rendering WITHOUT edge stripping: a space at an element's edge
    is a word separator in the flow, and the final bubble often carries it
    inside the inline element (``<strong> displayed </strong>``). Stripping
    it here joined words ("neverdisplayed"); block-level callers strip the
    edges of the whole block instead, and _inline_node moves an element's
    own edge spaces outside its markdown markers."""
    parts: list[str] = []
    for child in children:
        if isinstance(child, str):
            text = _WS_RUN.sub(" ", child.translate(_ZERO_WIDTH))
            text = re.sub(r"([\\`*_\[\]<>])", r"\\\1", text)
            text = re.sub(r"^(#{1,6}|[-+])(?=\s)", r"\\\1", text)
            text = re.sub(r"^(\d+)([.)])(?=\s)", r"\1\\\2", text)
            parts.append(text)
        else:
            parts.append(_inline_node(child))
    text = ""
    for part in parts:
        # A boundary space may sit on both sides of an element junction
        # (trailing the previous text and leading the element); keep one.
        if text.endswith(" ") and part.startswith(" "):
            part = part[1:]
        text += part
    return re.sub(r"\n[ \t]+", "\n", text)


def _edge_ws(text: str) -> tuple[str, str, str]:
    """(leading spaces, core, trailing spaces) of an inline element's text."""
    core = text.strip(" ")
    if not core:
        return text, "", ""
    lead = text[: len(text) - len(text.lstrip(" "))]
    trail = text[len(text.rstrip(" ")):]
    return lead, core, trail


def _inline_node(node: _Node) -> str:
    tag = node.tag
    if tag in ("strong", "b"):
        lead, core, trail = _edge_ws(_inline(node.children))
        return f"{lead}**{core}**{trail}" if core else lead
    if tag in ("em", "i"):
        lead, core, trail = _edge_ws(_inline(node.children))
        return f"{lead}*{core}*{trail}" if core else lead
    if tag in ("s", "del", "strike"):
        lead, core, trail = _edge_ws(_inline(node.children))
        return f"{lead}~~{core}~~{trail}" if core else lead
    if tag == "code":
        inner = re.sub(r"\r?\n", " ", _plain_text(node))
        if not inner:
            return ""
        longest = max((len(run) for run in re.findall(r"`+", inner)), default=0)
        fence = "`" * (longest + 1)
        padding = " " if "`" in inner or inner.startswith(" ") or inner.endswith(" ") else ""
        return f"{fence}{padding}{inner}{padding}{fence}"
    if tag == "a":
        lead, core, trail = _edge_ws(_inline(node.children))
        href = node.attrs.get("href", "").strip()
        if not href or href.lower().startswith(("#", "javascript:", "vbscript:")) or core == href:
            return lead + core + trail
        destination = f"<{href}>" if any(c in href for c in " ()") else href
        return f"{lead}[{core}]({destination}){trail}" if core else lead + href + trail
    if tag == "img":
        src = node.attrs.get("src", "").strip()
        return f"![{node.attrs.get('alt', '')}]({src})" if src else ""
    if tag == "br":
        return "  \n"
    if tag == "input" and node.attrs.get("type", "").lower() == "checkbox":
        return "[x] " if "checked" in node.attrs else "[ ] "
    return _inline(node.children)


def _fenced(node: _Node, language_hint: str = "") -> str:
    language = ""
    code = node
    for child in node.children:
        if isinstance(child, _Node) and child.tag == "code":
            code = child
            match = _LANGUAGE.search(child.attrs.get("class", ""))
            language = match.group(1) if match else ""
            language = language or child.attrs.get("data-language", "") or node.attrs.get("data-language", "")
            break
    language = re.sub(r"[^A-Za-z0-9_+.#-]", "", language or language_hint)[:64]
    body = _plain_text(code).rstrip("\n")
    # The fence must outrun any backtick run inside the body, or a code block
    # that itself contains a fenced block would terminate the outer fence.
    longest = max((len(run) for run in re.findall(r"`+", body)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{body}\n{fence}"


def _hatch_code_block(node: _Node) -> str:
    """Muse keeps the language in an outer data-lang wrapper and toolbar."""
    nodes = [node]
    pre = None
    language = ""
    while nodes:
        current = nodes.pop()
        if current.tag == "pre" and pre is None:
            pre = current
        language = language or current.attrs.get("data-lang", "")
        nodes.extend(child for child in reversed(current.children) if isinstance(child, _Node))
    return _fenced(pre, language) if pre is not None else ""


_RENDERER_BULLET = re.compile("^[-\\u2022*]\\u200b\\s*")


def _strip_renderer_bullet(node: _Node) -> bool:
    """Remove a renderer bullet glyph from the first text node below ``node``.

    The page's list rendering can leave a literal "-\\u200b" text node inside
    an <li>; converted naively it would duplicate the marker we generate
    ("- -item"). Only the exact artifact shape — a bullet char immediately
    followed by U+200B — is stripped, so a legitimate leading dash survives.
    Returns True once a text node has been processed.
    """
    for i, child in enumerate(node.children):
        if isinstance(child, str):
            if child:
                node.children[i] = _RENDERER_BULLET.sub("", child, count=1)
                return True
            continue
        if _is_block(child):
            return False
        if _strip_renderer_bullet(child):
            return True
    return False


def _list_item_lines(item: _Node, marker: str, depth: int) -> list[str]:
    _strip_renderer_bullet(item)
    indent = "  " * depth
    content_indent = indent + " " * len(marker)
    # Segments: ("text", [line]) for inline runs and paragraphs, ("list",
    # lines) for a nested list, ("block", lines) for any other block child.
    # Each block child keeps its own rendering instead of being flattened
    # into the item's inline text.
    segments: list[tuple[str, list[str]]] = []
    run: list[_Node | str] = []

    def flush_run() -> None:
        text = _inline(run).strip()
        run.clear()
        if text:
            segments.append(("text", [text]))

    for part in item.children:
        if isinstance(part, _Node) and part.tag in ("ul", "ol"):
            flush_run()
            segments.append(("list", _list_lines(part, depth + max(1, (len(marker) + 1) // 2))))
        elif isinstance(part, _Node) and part.tag == "p":
            flush_run()
            text = _inline(part.children).strip()
            if text:
                segments.append(("text", [text]))
        elif isinstance(part, _Node) and _is_block(part):
            flush_run()
            rendered = _block(part)
            if rendered:
                segments.append(("block", rendered.split("\n")))
        else:
            run.append(part)
    flush_run()

    if not segments:
        return [indent + marker.rstrip()]

    def indented(seg_lines: list[str]) -> list[str]:
        return [content_indent + line if line else line for line in seg_lines]

    kind, seg_lines = segments[0]
    if kind == "text":
        lines = [indent + marker + seg_lines[0]]
    elif kind == "list":
        lines = [indent + marker.rstrip(), *seg_lines]
    else:
        lines = [indent + marker.rstrip(), *indented(seg_lines)]
    for i, (kind, seg_lines) in enumerate(segments[1:], start=1):
        if kind == "list":
            # Nested-list lines already carry the depth + 1 indent, which is
            # exactly this item's content column.
            lines.extend(seg_lines)
        elif kind == "text":
            if segments[i - 1][0] in ("text", "block"):
                lines.append("")
            lines.append(content_indent + seg_lines[0])
        else:
            lines.extend(indented(seg_lines))
    return lines


def _list_lines(node: _Node, depth: int) -> list[str]:
    ordered = node.tag == "ol"
    try:
        index = int(node.attrs.get("start", "1")) if ordered else 0
    except ValueError:
        index = 1
    lines: list[str] = []
    for child in node.children:
        if not (isinstance(child, _Node) and child.tag == "li"):
            continue
        marker = f"{index}. " if ordered else "- "
        index += 1
        lines.extend(_list_item_lines(child, marker, depth))
    return lines


def _table(node: _Node) -> str:
    rows: list[list[str]] = []
    alignments: list[str] = []

    def collect(parent: _Node) -> None:
        for child in parent.children:
            if not isinstance(child, _Node):
                continue
            if child.tag == "tr":
                cells = [cell for cell in child.children if isinstance(cell, _Node) and cell.tag in ("th", "td")]
                if not rows:
                    for cell in cells:
                        alignment = cell.attrs.get("align", "").lower()
                        match = re.search(r"text-align\s*:\s*(left|center|right)", cell.attrs.get("style", ""), re.I)
                        if match:
                            alignment = match.group(1).lower()
                        alignments.append({"left": ":---", "center": ":---:", "right": "---:"}.get(alignment, "---"))
                rows.append([re.sub(r"[ \t]*\n", "<br>", "\n".join(_blocks(cell.children)).strip()).replace("|", "\\|")
                             for cell in child.children
                             if isinstance(cell, _Node) and cell.tag in ("th", "td")])
            elif child.tag in ("thead", "tbody", "tfoot"):
                collect(child)

    collect(node)
    rows = [row for row in rows if row]
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    lines = ["| " + " | ".join(rows[0] + [""] * (width - len(rows[0]))) + " |",
             "| " + " | ".join(alignments + ["---"] * (width - len(alignments))) + " |"]
    for row in rows[1:]:
        lines.append("| " + " | ".join(row + [""] * (width - len(row))) + " |")
    return "\n".join(lines)


def _block(node: _Node) -> str:
    tag = node.tag
    if tag in _HEADINGS:
        return ("#" * int(tag[1]) + " " + _inline(node.children).strip()).rstrip()
    if tag == "p":
        return _inline(node.children).strip()
    if tag == "pre":
        return _fenced(node)
    if tag in ("ul", "ol"):
        return "\n".join(_list_lines(node, 0))
    if tag == "table":
        return _table(node)
    if tag == "blockquote":
        inner = "\n\n".join(_blocks(node.children))
        return "\n".join("> " + line if line else ">" for line in inner.split("\n"))
    if tag == "hr":
        return "---"
    return "\n\n".join(_blocks(node.children))


def _is_block(node: _Node) -> bool:
    return node.tag in _HEADINGS or node.tag in _BLOCK_CONTAINERS or node.tag in (
        "p", "pre", "ul", "ol", "table", "blockquote", "hr", "li")


def _blocks(children: list[_Node | str]) -> list[str]:
    blocks: list[str] = []
    inline_run: list[_Node | str] = []

    def flush() -> None:
        text = _inline(inline_run).strip()
        inline_run.clear()
        if text:
            blocks.append(text)

    for child in children:
        if isinstance(child, _Node) and child.attrs.get("data-hatch-code-block") == "true":
            flush()
            rendered = _hatch_code_block(child)
            if rendered:
                blocks.append(rendered)
        elif isinstance(child, _Node) and child.tag in _BLOCK_CONTAINERS:
            flush()
            blocks.extend(_blocks(child.children))
        elif isinstance(child, _Node) and _is_block(child):
            flush()
            rendered = _block(child)
            if rendered:
                blocks.append(rendered)
        else:
            inline_run.append(child)
    flush()
    return blocks


def html_to_markdown(html: str, *, partial: bool = False) -> str:
    """Render a muse.ai agent bubble's innerHTML as markdown (see module docstring)."""
    if not html:
        return ""
    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    blocks = _blocks(builder.root.children)
    if partial:
        # The last block can still change shape (e.g. paragraph -> table/code).
        return "\n\n".join(blocks[:-1]) + ("\n\n" if len(blocks) > 1 else "")
    return "\n\n".join(blocks).strip()
