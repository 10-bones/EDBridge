"""Safe, declarative ReportTemplate engine (no eval/exec/Jinja SSTI).

Supports ``{{path | filter1 | filter2}}`` placeholders over BridgeEvent and
ReportDataset dicts, plus ``sum(path)`` and ``count(path)`` helpers.
"""

from __future__ import annotations

import contextlib
import re
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from edbridge.core.events import (
    InternalEvent,
    MessageAction,
    MessageField,
    MessageMedia,
    OutboundMessage,
)
from edbridge.core.interfaces import MessageFormatter
from edbridge.core.markup import render_discord, render_html, render_plain
from edbridge.core.schema import ReportDataset

_EXPR_RE = re.compile(r"\{\{\s*(.+?)\s*\}\}")
_FUNC_RE = re.compile(r"^(sum|count|avg|min|max|join|first|last)\((.+)\)$")


class TemplateField(BaseModel):
    name: str
    value: str
    inline: bool = False


class ReportTemplate(BaseModel):
    """Declarative, user-editable card/post template stored in config."""

    template_id: str
    name: str = ""
    description: str = ""
    target_type: str = ""
    title: str
    body: str = ""
    fields: list[TemplateField] = Field(default_factory=list)
    media: list[MessageMedia] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    campaign_id: str | None = None
    footer: str = ""
    url: str = ""
    severity: Literal["info", "success", "warning", "error"] = "info"
    color: int | None = None
    post_mode: Literal["create", "update_or_create"] = "create"
    update_key: str = ""
    batch_mode: Literal["per_event", "latest", "summary_list"] = "latest"
    item_template: str = ""
    actions: list[MessageAction] = Field(default_factory=list)


def _progress_bar(value: Any, width: int = 12) -> str:
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return ""
    clamped = max(0.0, min(100.0, pct))
    filled = round((clamped / 100.0) * width)
    return "█" * filled + "░" * (width - filled)


def _resolve_path(data: Any, path: str) -> Any:
    """Safely traverse a dotted path with optional ``[]`` or ``[0]`` indexing."""
    normalized = re.sub(r"\[(\d+)\]", r".\1", path.strip())
    current = data
    for part in normalized.split("."):
        if current is None or not part or part.startswith("__"):
            return None
        if part.endswith("[]"):
            key = part[:-2]
            if isinstance(current, dict):
                current = current.get(key)
            else:
                return None
            if not isinstance(current, list):
                return []
            continue
        if isinstance(current, list):
            if part.isdigit():
                idx = int(part)
                current = current[idx] if 0 <= idx < len(current) else None
            else:
                # Project attribute over each dict element in list
                current = [
                    item.get(part) for item in current if isinstance(item, dict) and part in item
                ]
        elif isinstance(current, dict):
            current = current.get(part)
        else:
            return None
    return current


def _apply_filter(value: Any, raw_filter: str) -> Any:
    name, _, arg = raw_filter.strip().partition(":")
    name = name.strip().lower()
    arg = arg.strip()

    if name == "default":
        return arg if (value is None or value == "" or value == []) else value
    if value is None:
        return ""
    if name == "number":
        try:
            num = float(value)
            return f"{int(num):,}" if num.is_integer() else f"{num:,.2f}"
        except (TypeError, ValueError):
            return str(value)
    if name == "int":
        try:
            return str(int(float(value)))
        except (TypeError, ValueError):
            return str(value)
    if name == "float":
        places = int(arg) if arg.isdigit() else 1
        try:
            return f"{float(value):.{places}f}"
        except (TypeError, ValueError):
            return str(value)
    if name == "percent":
        places = int(arg) if arg.isdigit() else 1
        try:
            return f"{float(value):.{places}f}%"
        except (TypeError, ValueError):
            return str(value)
    if name == "progress_bar":
        width = int(arg) if arg.isdigit() else 12
        return _progress_bar(value, width=max(4, min(width, 30)))
    if name == "upper":
        return str(value).upper()
    if name == "lower":
        return str(value).lower()
    if name == "title":
        return str(value).title()
    if name == "relative":
        style = arg if arg in ("t", "T", "d", "D", "f", "F", "R") else "R"
        return f"[[ts:{value}:{style}]]" if value else ""
    if name == "datetime":
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(UTC)
            return dt.strftime("%Y-%m-%d %H:%M UTC")
        except ValueError:
            return str(value)
    if name == "join":
        sep = (arg.strip("\"'") if arg else ", ").replace("\\n", "\n")
        if isinstance(value, list):
            return sep.join(str(v) for v in value)
        return str(value)
    if name == "top_list":
        limit = int(arg) if arg.isdigit() else 6
        if isinstance(value, dict):
            pairs = sorted(
                ((str(k), float(v)) for k, v in value.items() if float(v) > 0),
                key=lambda kv: kv[1],
                reverse=True,
            )[:limit]
            return "\n".join(
                f"- `{k}`: **{int(v):,}**" if v.is_integer() else f"- `{k}`: **{v:,.2f}**"
                for k, v in pairs
            )
        if isinstance(value, list):
            items = [i for i in value if isinstance(i, dict) and float(i.get("value", 0)) > 0]
            items.sort(key=lambda i: float(i.get("value", 0)), reverse=True)
            lines = []
            for item in items[:limit]:
                lbl = item.get("label") or item.get("key") or "item"
                val = float(item.get("value", 0))
                unit = item.get("unit", "")
                val_s = f"{int(val):,}" if val.is_integer() else f"{val:,.2f}"
                lines.append(f"- `{lbl}`: **{val_s}{unit}**")
            return "\n".join(lines)
        return str(value)
    return value


def _eval_expr(expr: str, ctx: dict[str, Any]) -> Any:
    parts = expr.split("|")
    head = parts[0].strip()
    filters = parts[1:]

    m = _FUNC_RE.match(head)
    if m:
        fn = m.group(1)
        arg_str = m.group(2).strip()
        if fn == "sum":
            vals = _resolve_path(ctx, arg_str)
            if isinstance(vals, list):
                total = 0.0
                for v in vals:
                    with contextlib.suppress(TypeError, ValueError):
                        total += float(v)
                value: Any = int(total) if total.is_integer() else total
            else:
                value = 0
        elif fn == "count":
            vals = _resolve_path(ctx, arg_str)
            value = len(vals) if isinstance(vals, (list, dict, str)) else (1 if vals else 0)
        elif fn in ("avg", "min", "max"):
            vals = _resolve_path(ctx, arg_str)
            nums: list[float] = []
            if isinstance(vals, list):
                for v in vals:
                    with contextlib.suppress(TypeError, ValueError):
                        nums.append(float(v))
            if not nums:
                value = 0
            elif fn == "avg":
                avg_v = sum(nums) / len(nums)
                value = int(avg_v) if avg_v.is_integer() else round(avg_v, 4)
            elif fn == "min":
                min_v = min(nums)
                value = int(min_v) if min_v.is_integer() else min_v
            else:
                max_v = max(nums)
                value = int(max_v) if max_v.is_integer() else max_v
        elif fn == "join":
            path_part, _, sep_part = arg_str.partition(",")
            vals = _resolve_path(ctx, path_part.strip())
            sep = sep_part.strip().strip("\"'") or ", "
            value = sep.join(str(v) for v in vals) if isinstance(vals, list) else str(vals or "")
        elif fn == "first":
            vals = _resolve_path(ctx, arg_str)
            value = vals[0] if isinstance(vals, list) and vals else None
        elif fn == "last":
            vals = _resolve_path(ctx, arg_str)
            value = vals[-1] if isinstance(vals, list) and vals else None
        else:
            value = None
    else:
        value = _resolve_path(ctx, head)

    for flt in filters:
        value = _apply_filter(value, flt)
    return value


def render_template_str(template: str, ctx: dict[str, Any]) -> str:
    """Replace all ``{{...}}`` expressions in ``template`` safely."""
    if not template:
        return ""

    def _sub(match: re.Match[str]) -> str:
        val = _eval_expr(match.group(1), ctx)
        return "" if val is None else str(val)

    return _EXPR_RE.sub(_sub, template)


def _event_context(event: InternalEvent, dataset: ReportDataset | None = None) -> dict[str, Any]:
    dumped = event.model_dump(mode="json")
    ctx: dict[str, Any] = {
        **dumped,
        "event": dumped,
        # Shorthand trait access so {{progress.percent}} works alongside {{traits.progress.percent}}
        **(dumped.get("traits") or {}),
    }
    if dataset is not None:
        ctx["dataset"] = dataset.model_dump(mode="json")
        ctx["aggregates"] = dataset.aggregates
        ctx["events"] = dataset.events
    ev_ctx = dumped.get("context") or {}
    if isinstance(ev_ctx.get("sources"), dict):
        ctx["sources"] = ev_ctx["sources"]
    if isinstance(ev_ctx.get("campaign"), dict):
        ctx["campaign"] = ev_ctx["campaign"]
    return ctx


class TemplateFormatter(MessageFormatter):
    """Adapts a declarative ReportTemplate into a standard MessageFormatter."""

    def __init__(self, template: ReportTemplate) -> None:
        self.template = template

    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        return self.format_batch([event])

    def format_batch(self, events: list[InternalEvent]) -> list[OutboundMessage]:
        if not events:
            return []
        tpl = self.template
        dataset = ReportDataset.from_events(tpl.template_id, events)

        if tpl.batch_mode == "per_event":
            return [self._render_one(_event_context(ev, dataset)) for ev in events]

        if tpl.batch_mode == "summary_list":
            ctx = _event_context(events[-1], dataset)
            if tpl.item_template:
                rendered_items = [
                    render_template_str(tpl.item_template, _event_context(ev, dataset))
                    for ev in events
                ]
                ctx["items_rendered"] = "\n".join(rendered_items)
            return [self._render_one(ctx)]

        # Default: "latest" (with full dataset aggregates available)
        return [self._render_one(_event_context(events[-1], dataset))]

    def _render_one(self, ctx: dict[str, Any]) -> OutboundMessage:
        tpl = self.template
        fields = [
            MessageField(
                name=render_template_str(f.name, ctx) or "\u200b",
                value=render_template_str(f.value, ctx) or "\u200b",
                inline=f.inline,
            )
            for f in tpl.fields
        ]
        body = render_template_str(tpl.body, ctx)
        if not body and "items_rendered" in ctx:
            body = str(ctx["items_rendered"])
        media = [
            MessageMedia(
                url=render_template_str(m.url, ctx).strip(),
                alt_text=render_template_str(m.alt_text, ctx),
                kind=m.kind,
            )
            for m in tpl.media
            if render_template_str(m.url, ctx).strip()
        ]
        tags = [render_template_str(t, ctx).strip().lstrip("#") for t in tpl.tags]
        tags = [t for t in tags if t]
        return OutboundMessage(
            title=render_template_str(tpl.title, ctx) or tpl.name or tpl.template_id,
            description=body,
            fields=fields,
            media=media,
            tags=tags,
            severity=tpl.severity,
            color=tpl.color,
            url=render_template_str(tpl.url, ctx) or None,
            footer=render_template_str(tpl.footer, ctx) or None,
            post_mode=tpl.post_mode,
            update_key=render_template_str(tpl.update_key, ctx) or None,
            actions=list(tpl.actions),
        )


def preview_template(template: ReportTemplate, events: list[InternalEvent]) -> dict[str, Any]:
    """Render a template and return abstract messages plus HTML/Discord/plain previews."""
    fmt = TemplateFormatter(template)
    messages = fmt.format_batch(events)
    previews = []
    for msg in messages:
        plain_parts = [msg.title]
        if msg.description:
            plain_parts.append(render_plain(msg.description))
        for f in msg.fields:
            plain_parts.append(f"{f.name}: {render_plain(f.value)}")
        if msg.footer:
            plain_parts.append(f"-- {msg.footer}")
        discord_obj: dict[str, Any] = {
            "title": msg.title,
            "description": render_discord(msg.description),
            "fields": [
                {"name": f.name, "value": render_discord(f.value), "inline": f.inline}
                for f in msg.fields
            ],
        }
        if msg.url:
            discord_obj["url"] = msg.url
        if msg.color is not None:
            discord_obj["color"] = msg.color
        if msg.footer:
            discord_obj["footer"] = {"text": msg.footer}
        previews.append(
            {
                "message": msg.model_dump(mode="json"),
                "html": {
                    "title": msg.title,
                    "url": msg.url or "",
                    "description": render_html(msg.description),
                    "fields": [
                        {
                            "name": f.name,
                            "value_html": render_html(f.value),
                            "inline": f.inline,
                        }
                        for f in msg.fields
                    ],
                    "footer": msg.footer or "",
                },
                "discord": discord_obj,
                "plain": "\n\n".join(p for p in plain_parts if p),
            }
        )
    return {"count": len(messages), "previews": previews}
