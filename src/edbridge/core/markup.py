"""Canonical CommonMark formatting markup (aligned with CommonMark.dtd).

Templates store portable CommonMark + small semantic tokens:
- ``[[ts:<ISO-8601>:<style>]]`` (relative/short timestamp, style default ``R``)
- ``[[mention:role:<id>]]`` or ``[[mention:user:<id>]]``
- ``||spoiler||``

Each destination renders the exact same markup natively without leaking
Discord-specific syntax or raw HTML into Core.
"""

from __future__ import annotations

import html
import re
import secrets
import xml.etree.ElementTree as ET
from datetime import UTC, datetime

from markdown_it import MarkdownIt

_MD = MarkdownIt("commonmark", {"html": False, "breaks": True}).enable("strikethrough")

_TS_RE = re.compile(r"\[\[ts:([^\]]+?)(?::([tTdDfFR]))?\]\]")
_MENTION_RE = re.compile(r"\[\[mention:(role|user):([A-Za-z0-9_]+)\]\]")
_SPOILER_RE = re.compile(r"\|\|(.+?)\|\|")
_UNDERLINE_RE = re.compile(r"(?<!\\)__(?!_)(.+?)(?<!_)__")
_CODE_SPAN_OR_FENCE_RE = re.compile(r"(```[\s\S]*?```|`[^`\n]+`)")
_EXTRA_BLANK_LINES_RE = re.compile(r"\n{3,}")


def _iso_to_epoch(iso_str: str) -> int | None:
    try:
        cleaned = iso_str.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.timestamp())
    except ValueError:
        return None


def _iso_human(iso_str: str) -> str:
    try:
        cleaned = iso_str.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned).astimezone(UTC)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return iso_str


def render_discord(text: str) -> str:
    """Render portable CommonMark + semantic tokens for Discord embeds."""
    if not text:
        return ""

    def _ts(m: re.Match[str]) -> str:
        epoch = _iso_to_epoch(m.group(1))
        style = m.group(2) or "R"
        return f"<t:{epoch}:{style}>" if epoch is not None else _iso_human(m.group(1))

    def _mention(m: re.Match[str]) -> str:
        return f"<@&{m.group(2)}>" if m.group(1) == "role" else f"<@{m.group(2)}>"

    out = _TS_RE.sub(_ts, text)
    out = _MENTION_RE.sub(_mention, out)
    return out


def render_slack(text: str) -> str:
    """Render portable CommonMark + semantic tokens for Slack mrkdwn."""
    if not text:
        return ""
    out = re.sub(r"\*\*(.+?)\*\*", lambda m: f"\x00B{m.group(1)}\x00B", text)
    out = re.sub(r"\*(.+?)\*", r"_\1_", out)
    out = out.replace("\x00B", "*")
    out = re.sub(r"~~(.+?)~~", r"~\1~", out)
    out = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"<\2|\1>", out)
    out = _SPOILER_RE.sub(r"\1", out)

    def _ts(m: re.Match[str]) -> str:
        epoch = _iso_to_epoch(m.group(1))
        fallback = _iso_human(m.group(1))
        return f"<!date^{epoch}^{{date_short_pretty}} {{time}}|{fallback}>" if epoch else fallback

    out = _TS_RE.sub(_ts, out)
    out = _MENTION_RE.sub(r"@\2", out)
    return out


def render_html(text: str) -> str:
    """Render portable CommonMark to safe HTML (no raw HTML passthrough)."""
    if not text:
        return ""
    # Replace semantic tokens with per-render random placeholders before CommonMark parsing
    nonce = secrets.token_hex(6)
    placeholders: dict[str, tuple[str, str]] = {}

    def _store(snippet: str, raw: str = "") -> str:
        key = f"EDBTOK{nonce}_{len(placeholders)}X"
        placeholders[key] = (snippet, html.escape(raw, quote=True))
        return key

    def _ts(m: re.Match[str]) -> str:
        iso_val = html.escape(m.group(1), quote=True)
        human = html.escape(_iso_human(m.group(1)))
        return _store(
            f'<time class="edb-ts" datetime="{iso_val}" title="{iso_val}">{human}</time>',
            m.group(0),
        )

    def _mention(m: re.Match[str]) -> str:
        prefix = "@&" if m.group(1) == "role" else "@"
        return _store(
            f'<span class="edb-mention">{prefix}{html.escape(m.group(2))}</span>',
            m.group(0),
        )

    def _spoiler(m: re.Match[str]) -> str:
        return _store(f'<span class="edb-spoiler">{html.escape(m.group(1))}</span>', m.group(0))

    def _underline(m: re.Match[str]) -> str:
        return _store(f"<u>{html.escape(m.group(1))}</u>", m.group(0))

    def _extra_blanks(m: re.Match[str]) -> str:
        # Preserve extra blank lines beyond a normal paragraph break (like Discord)
        extra = len(m.group(0)) - 2
        blanks = "\n\n".join(
            _store('<span class="edb-blank">&nbsp;</span>', "") for _ in range(extra)
        )
        return f"\n\n{blanks}\n\n"

    # Protect fenced and inline code spans before transforming custom tokens & extra newlines
    code_stash: dict[str, str] = {}

    def _stash_code(m: re.Match[str]) -> str:
        key = f"EDBCODE{nonce}_{len(code_stash)}X"
        code_stash[key] = m.group(0)
        return key

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    staged = _CODE_SPAN_OR_FENCE_RE.sub(_stash_code, normalized)
    staged = _TS_RE.sub(_ts, staged)
    staged = _MENTION_RE.sub(_mention, staged)
    staged = _SPOILER_RE.sub(_spoiler, staged)
    staged = _UNDERLINE_RE.sub(_underline, staged)
    staged = _EXTRA_BLANK_LINES_RE.sub(_extra_blanks, staged)

    # Convert Discord-style subtext lines ("-# text") outside code blocks
    lines_out: list[str] = []
    for line in staged.split("\n"):
        if line.startswith("-# "):
            inner = _MD.renderInline(line[3:].strip())
            lines_out.append(_store(f'<div class="edb-subtext">{inner}</div>', line))
        else:
            lines_out.append(line)
    staged = "\n".join(lines_out)

    for key, raw_code in code_stash.items():
        staged = staged.replace(key, raw_code)

    rendered = _MD.render(staged)
    # Substitute HTML snippets ONLY in text nodes (outside `<...>` tags) so tokens inside
    # markdown link URLs/titles or image attributes can never break out of attributes;
    # inside `<...>` tags restore the safely HTML-escaped original literal text instead.
    tok_items = list(reversed(list(placeholders.items())))
    if tok_items:
        parts = re.split(r"(<[^>]*>)", rendered)
        for idx, part in enumerate(parts):
            if part.startswith("<") and part.endswith(">"):
                for key, (_snippet, raw_escaped) in tok_items:
                    part = part.replace(key, raw_escaped)
                # Ensure rendered external links open safely without opener access
                if part.startswith("<a ") and "rel=" not in part.lower():
                    part = part[:-1] + ' target="_blank" rel="noopener noreferrer">'
                parts[idx] = part
                continue
            for key, (snippet, _raw_escaped) in tok_items:
                part = part.replace(key, snippet)
            parts[idx] = part
        rendered = "".join(parts)
    else:
        rendered = re.sub(
            r"<a\s+(?![^>]*\brel=)([^>]*)>",
            r'<a \1 target="_blank" rel="noopener noreferrer">',
            rendered,
        )
    return rendered.strip()


def render_plain(text: str) -> str:
    """Strip markup to clean plain text for CLI output or logs."""
    if not text:
        return ""
    out = text.replace("\r\n", "\n").replace("\r", "\n")
    out = _TS_RE.sub(lambda m: _iso_human(m.group(1)), out)
    out = _MENTION_RE.sub(r"@\2", out)
    out = _SPOILER_RE.sub(r"[\1]", out)
    out = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", out)
    out = re.sub(r"```[\s\S]*?```", lambda m: m.group(0).strip("`"), out)
    out = re.sub(r"(?m)^(?:#{1,3}|-#|>)\s+", "", out)
    out = re.sub(r"(\*\*|__|\*|~~|`)", "", out)
    return out.strip()


def to_commonmark_xml(text: str) -> str:
    """Export CommonMark text to XML matching the official CommonMark.dtd elements."""
    root = ET.Element("document", xmlns="http://commonmark.org/xml/1.0")
    tokens = _MD.parse(text or "")
    stack: list[ET.Element] = [root]

    tag_map = {
        "paragraph_open": "paragraph",
        "heading_open": "heading",
        "blockquote_open": "block_quote",
        "bullet_list_open": "list",
        "ordered_list_open": "list",
        "list_item_open": "item",
        "strong_open": "strong",
        "em_open": "emph",
        "s_open": "custom_inline",
        "link_open": "link",
    }

    def _emit_inline(children: list) -> None:
        for ch in children:
            if ch.type in tag_map:
                attrs: dict[str, str] = {}
                if ch.type == "link_open":
                    href = ch.attrGet("href")
                    if href:
                        attrs["destination"] = str(href)
                elif ch.type == "s_open":
                    attrs["on_enter"] = "~~"
                    attrs["on_exit"] = "~~"
                elem = ET.SubElement(stack[-1], tag_map[ch.type], attrs)
                stack.append(elem)
            elif ch.type.endswith("_close") and len(stack) > 1:
                stack.pop()
            elif ch.type == "text":
                elem = ET.SubElement(stack[-1], "text")
                elem.text = ch.content
            elif ch.type == "code_inline":
                elem = ET.SubElement(stack[-1], "code")
                elem.text = ch.content
            elif ch.type == "softbreak":
                ET.SubElement(stack[-1], "softbreak")
            elif ch.type == "hardbreak":
                ET.SubElement(stack[-1], "linebreak")

    for tok in tokens:
        if tok.type in tag_map:
            attrs = {}
            if tok.type == "heading_open" and tok.tag.startswith("h"):
                attrs["level"] = tok.tag[1:]
            elif tok.type == "bullet_list_open":
                attrs["type"] = "bullet"
            elif tok.type == "ordered_list_open":
                attrs["type"] = "ordered"
            elem = ET.SubElement(stack[-1], tag_map[tok.type], attrs)
            stack.append(elem)
        elif tok.type.endswith("_close") and len(stack) > 1:
            stack.pop()
        elif tok.type == "inline" and tok.children:
            _emit_inline(tok.children)
        elif tok.type in ("fence", "code_block"):
            attrs = {"info": tok.info.strip()} if tok.info else {}
            elem = ET.SubElement(stack[-1], "code_block", attrs)
            elem.text = tok.content
        elif tok.type == "hr":
            ET.SubElement(stack[-1], "thematic_break")

    return ET.tostring(root, encoding="unicode")
