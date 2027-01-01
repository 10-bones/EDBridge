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
from edbridge.core.manifest import DestinationFormatSpec, evaluate_message_against_format
from edbridge.core.markup import render_discord, render_html, render_plain
from edbridge.core.schema import ReportDataset

_EXPR_RE = re.compile(r"\{\{\s*(.+?)\s*\}\}")
_FUNC_RE = re.compile(r"^(sum|count|avg|min|max|join|first|last)\((.+)\)$")
_TAG_RE = re.compile(r"\{\{\s*(#each\s+.+?|#if\s+.+?|else|/each|/if)\s*\}\}")
_CMP_RE = re.compile(r"^(.+?)\s*(==|!=|>=|<=|>|<)\s*(.+)$")
_MAX_BLOCK_DEPTH = 8
_MAX_EACH_ITEMS = 200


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
    target_destination: str = ""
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


def _apply_filter(value: Any, raw_filter: str, *, strict: bool = False) -> Any:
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
        places = max(0, min(int(arg), 10)) if arg.isdigit() else 1
        try:
            return f"{float(value):.{places}f}"
        except (TypeError, ValueError):
            return str(value)
    if name == "round":
        places = max(0, min(int(arg), 10)) if arg.isdigit() else 0
        try:
            num = round(float(value), places)
            return str(int(num)) if places == 0 else f"{num:.{places}f}"
        except (TypeError, ValueError):
            return str(value)
    if name == "compact":
        try:
            num = float(value)
        except (TypeError, ValueError):
            return str(value)
        sign = "-" if num < 0 else ""
        a = abs(num)
        for threshold, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "k")):
            if a >= threshold:
                scaled = a / threshold
                txt = f"{scaled:.1f}".rstrip("0").rstrip(".")
                return f"{sign}{txt}{suffix}"
        return f"{sign}{int(a)}" if a.is_integer() else f"{sign}{a:.1f}"
    if name == "pad":
        width = int(arg) if arg.isdigit() else 12
        return str(value).ljust(max(1, min(width, 60)))
    if name == "pad_left":
        width = int(arg) if arg.isdigit() else 8
        return str(value).rjust(max(1, min(width, 60)))
    if name == "truncate":
        limit = int(arg) if arg.isdigit() else 20
        s = str(value)
        if len(s) <= limit:
            return s
        return (s[: max(1, limit - 1)] + "…") if limit > 1 else s[:limit]
    if name == "entries":
        if isinstance(value, dict):
            return [{"key": k, "value": v} for k, v in value.items()]
        return value
    if name == "where":
        field, _, expected = arg.partition(":")
        field = field.strip()
        expected = expected.strip().strip("\"'").lower()
        if isinstance(value, list) and field:
            out_list = []
            for item in value:
                v = _resolve_path(item, field) if isinstance(item, dict) else item
                if str(v).lower() == expected:
                    out_list.append(item)
            return out_list
        return value
    if name == "where_ne":
        field, _, expected = arg.partition(":")
        field = field.strip()
        expected = expected.strip().strip("\"'").lower()
        if isinstance(value, list) and field:
            return [
                item
                for item in value
                if str(_resolve_path(item, field) if isinstance(item, dict) else item).lower()
                != expected
            ]
        return value
    if name == "sort_by":
        field, _, direction = arg.partition(":")
        field = field.strip()
        reverse = direction.strip().lower() != "asc"
        items: list[Any]
        if isinstance(value, dict):
            items = [{"key": k, "value": v} for k, v in value.items()]
        elif isinstance(value, list):
            items = list(value)
        else:
            return value

        def _sort_key(item: Any) -> tuple[int, Any]:
            raw = _resolve_path(item, field) if (field and isinstance(item, dict)) else item
            if raw is None:
                return (0, 0.0)
            if isinstance(raw, (int, float)):
                return (1, float(raw))
            try:
                return (1, float(raw))
            except (TypeError, ValueError):
                return (1, str(raw).lower())

        try:
            items.sort(key=_sort_key, reverse=reverse)
        except TypeError:
            items.sort(key=lambda x: str(x).lower(), reverse=reverse)
        return items
    if name == "limit":
        n = int(arg) if arg.isdigit() else 10
        n = max(0, min(n, _MAX_EACH_ITEMS))
        if isinstance(value, list):
            return value[:n]
        if isinstance(value, dict):
            return dict(list(value.items())[:n])
        return value
    if name == "percent":
        places = max(0, min(int(arg), 10)) if arg.isdigit() else 1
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
        sep = ((arg.strip("\"'") if arg else ", ").replace("\\n", "\n"))[:64]
        if isinstance(value, list):
            if strict and len(value) > _MAX_EXPR_ITEMS:
                raise TemplateBudgetExceededError(
                    "Template join exceeded maximum item budget"
                )
            parts: list[str] = []
            used = 0
            for item in value[:_MAX_EXPR_ITEMS]:
                piece = str(item)
                if parts:
                    used += len(sep)
                if used + len(piece) > _MAX_EXPR_RESULT_CHARS:
                    if strict:
                        raise TemplateBudgetExceededError(
                            "Template join exceeded maximum character budget"
                        )
                    rem = max(0, _MAX_EXPR_RESULT_CHARS - used)
                    if rem > 0:
                        parts.append(piece[:rem])
                    break
                parts.append(piece)
                used += len(piece)
            return sep.join(parts)
        sval = str(value)
        if strict and len(sval) > _MAX_EXPR_RESULT_CHARS:
            raise TemplateBudgetExceededError("Template join exceeded maximum character budget")
        return sval[:_MAX_EXPR_RESULT_CHARS]
    if name == "top_list":
        limit = min(int(arg) if arg.isdigit() else 6, 100)
        if isinstance(value, dict):
            if strict and len(value) > _MAX_EXPR_ITEMS:
                raise TemplateBudgetExceededError(
                    "Template top_list exceeded maximum item budget"
                )
            pairs = sorted(
                (
                    (str(k), float(v))
                    for k, v in list(value.items())[:_MAX_EXPR_ITEMS]
                    if float(v) > 0
                ),
                key=lambda kv: kv[1],
                reverse=True,
            )[:limit]
            lines = []
            for raw_k, v in pairs:
                if strict and len(raw_k) > 200:
                    raise TemplateBudgetExceededError(
                        "Template top_list label or unit exceeded maximum length"
                    )
                k = raw_k[:200]
                lines.append(
                    f"- `{k}`: **{int(v):,}**" if v.is_integer() else f"- `{k}`: **{v:,.2f}**"
                )
            out_s = "\n".join(lines)
            if strict and len(out_s) > _MAX_EXPR_RESULT_CHARS:
                raise TemplateBudgetExceededError(
                    "Template top_list exceeded maximum character budget"
                )
            return out_s[:_MAX_EXPR_RESULT_CHARS]
        if isinstance(value, list):
            if strict and len(value) > _MAX_EXPR_ITEMS:
                raise TemplateBudgetExceededError(
                    "Template top_list exceeded maximum item budget"
                )
            items = [
                i
                for i in value[:_MAX_EXPR_ITEMS]
                if isinstance(i, dict) and float(i.get("value", 0)) > 0
            ]
            items.sort(key=lambda i: float(i.get("value", 0)), reverse=True)
            lines = []
            for item in items[:limit]:
                raw_lbl = str(item.get("label") or item.get("key") or "item")
                raw_unit = str(item.get("unit", ""))
                if strict and (len(raw_lbl) > 200 or len(raw_unit) > 32):
                    raise TemplateBudgetExceededError(
                        "Template top_list label or unit exceeded maximum length"
                    )
                lbl = raw_lbl[:200]
                val = float(item.get("value", 0))
                unit = raw_unit[:32]
                val_s = f"{int(val):,}" if val.is_integer() else f"{val:,.2f}"
                lines.append(f"- `{lbl}`: **{val_s}{unit}**")
            out_s = "\n".join(lines)
            if strict and len(out_s) > _MAX_EXPR_RESULT_CHARS:
                raise TemplateBudgetExceededError(
                    "Template top_list exceeded maximum character budget"
                )
            return out_s[:_MAX_EXPR_RESULT_CHARS]
        sval = str(value)
        if strict and len(sval) > _MAX_EXPR_RESULT_CHARS:
            raise TemplateBudgetExceededError(
                "Template top_list exceeded maximum character budget"
            )
        return sval[:_MAX_EXPR_RESULT_CHARS]
    return value


def _eval_expr(expr: str, ctx: dict[str, Any], *, strict: bool = False) -> Any:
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
            sep = (sep_part.strip().strip("\"'") or ", ")[:64]
            if isinstance(vals, list):
                if strict and len(vals) > _MAX_EXPR_ITEMS:
                    raise TemplateBudgetExceededError(
                        "Template join() exceeded maximum item budget"
                    )
                parts: list[str] = []
                used = 0
                for v in vals[:_MAX_EXPR_ITEMS]:
                    piece = str(v)
                    if parts:
                        used += len(sep)
                    if used + len(piece) > _MAX_EXPR_RESULT_CHARS:
                        if strict:
                            raise TemplateBudgetExceededError(
                                "Template join() exceeded maximum character budget"
                            )
                        rem = max(0, _MAX_EXPR_RESULT_CHARS - used)
                        if rem > 0:
                            parts.append(piece[:rem])
                        break
                    parts.append(piece)
                    used += len(piece)
                value = sep.join(parts)
            else:
                sval = str(vals or "")
                if strict and len(sval) > _MAX_EXPR_RESULT_CHARS:
                    raise TemplateBudgetExceededError(
                        "Template join() exceeded maximum character budget"
                    )
                value = sval[:_MAX_EXPR_RESULT_CHARS]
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
        value = _apply_filter(value, flt, strict=strict)
    return value


def _is_truthy(val: Any) -> bool:
    if val is None or val is False or val == 0 or val == "" or val == [] or val == {}:
        return False
    return str(val).lower() != "false"


def _eval_condition(cond: str, ctx: dict[str, Any], *, strict: bool = False) -> bool:
    expr = cond.strip()
    if expr.startswith("not "):
        return not _eval_condition(expr[4:], ctx, strict=strict)
    m = _CMP_RE.match(expr)
    if m:
        left_raw, op, right_raw = m.group(1).strip(), m.group(2), m.group(3).strip()
        left = _eval_expr(left_raw, ctx, strict=strict)
        if right_raw.startswith(("'", '"')) and right_raw.endswith(("'", '"')):
            right: Any = right_raw[1:-1]
        elif right_raw.lower() == "true":
            right = True
        elif right_raw.lower() == "false":
            right = False
        elif right_raw.lower() in ("null", "none"):
            right = None
        else:
            try:
                right = float(right_raw)
            except ValueError:
                right = _eval_expr(right_raw, ctx, strict=strict)
        if op in (">", ">=", "<", "<="):
            try:
                lf = float(left)
                rf = float(right)
            except (TypeError, ValueError):
                return False
            if op == ">":
                return lf > rf
            if op == ">=":
                return lf >= rf
            if op == "<":
                return lf < rf
            return lf <= rf
        if left is None and right is None:
            eq = True
        elif (
            isinstance(left, (int, float))
            and not isinstance(left, bool)
            and isinstance(right, (int, float))
            and not isinstance(right, bool)
        ):
            eq = float(left) == float(right)
        else:
            eq = str(left).lower() == str(right).lower()
        return eq if op == "==" else not eq
    return _is_truthy(_eval_expr(expr, ctx, strict=strict))


def _trim_block_newlines(body: str) -> str:
    if body.startswith("\n"):
        body = body[1:]
    if body.endswith("\n"):
        body = body[:-1]
    return body


def _find_matching_block(
    template: str, start_pos: int, kind: str
) -> tuple[str, str, int] | None:
    """Locate matching ``{{else}}`` (optional) and ``{{/kind}}`` starting after the open tag."""
    depth = 1
    else_pos: int | None = None
    else_end: int | None = None
    for m in _TAG_RE.finditer(template, start_pos):
        tag = m.group(1).strip()
        if tag.startswith(("#each ", "#if ")):
            depth += 1
        elif tag in ("/each", "/if"):
            depth -= 1
            if depth == 0:
                if tag != f"/{kind}":
                    return None
                if else_pos is not None and else_end is not None:
                    return template[start_pos:else_pos], template[else_end : m.start()], m.end()
                return template[start_pos : m.start()], "", m.end()
        elif tag == "else" and depth == 1 and else_pos is None:
            else_pos = m.start()
            else_end = m.end()
    return None


_MAX_TOTAL_ITERATIONS = 5000
_MAX_TEMPLATE_OUTPUT_CHARS = 262_144
_MAX_AGGREGATE_TEMPLATE_CHARS = 524_288
_MAX_EXPR_RESULT_CHARS = 65_536
_MAX_EXPR_ITEMS = 500
MAX_TEMPLATE_BATCH_MESSAGES = 500
_MAX_TEMPLATE_BATCH_MESSAGES = MAX_TEMPLATE_BATCH_MESSAGES


class TemplateBudgetExceededError(ValueError):
    """Raised when a template batch exceeds its aggregate output or iteration budget."""


def _append_bounded(
    out: list[str],
    chunk: str,
    char_budget: list[int],
    *,
    strict: bool = False,
) -> bool:
    """Append ``chunk`` to ``out`` within ``char_budget[0]``. Returns False when exhausted."""
    if not chunk:
        return True
    rem = char_budget[0]
    if rem <= 0 or (strict and len(chunk) > rem):
        if strict:
            raise TemplateBudgetExceededError(
                "Template rendering exceeded maximum output character budget"
            )
        return False
    if len(chunk) > rem:
        out.append(chunk[:rem])
        char_budget[0] = 0
        return False
    out.append(chunk)
    char_budget[0] = rem - len(chunk)
    return True


def _account_text(text: str, char_budget: list[int], *, strict: bool = False) -> str:
    """Charge ``text`` (including literal fallbacks) against the shared output char budget."""
    if not text:
        return ""
    rem = char_budget[0]
    if len(text) > rem:
        if strict:
            raise TemplateBudgetExceededError(
                "Template rendering exceeded maximum output character budget"
            )
        if rem <= 0:
            return ""
        char_budget[0] = 0
        return text[:rem]
    char_budget[0] = rem - len(text)
    return text


def _render_single_pass(
    template: str,
    ctx: dict[str, Any],
    depth: int,
    budget: list[int],
    char_budget: list[int],
    *,
    strict_budget: bool = False,
) -> str:
    """Single-pass recursive-descent renderer preventing double evaluation of substituted data."""
    if not template:
        return ""
    if char_budget[0] <= 0:
        if strict_budget:
            raise TemplateBudgetExceededError(
                "Template rendering exceeded maximum output character budget"
            )
        return ""
    if "{{" not in template:
        out_plain: list[str] = []
        _append_bounded(out_plain, template, char_budget, strict=strict_budget)
        return "".join(out_plain)
    out: list[str] = []
    pos = 0
    while pos < len(template):
        if char_budget[0] <= 0:
            if strict_budget:
                raise TemplateBudgetExceededError(
                    "Template rendering exceeded maximum output character budget"
                )
            break
        m = _EXPR_RE.search(template, pos)
        if m is None:
            _append_bounded(out, template[pos:], char_budget, strict=strict_budget)
            break
        if not _append_bounded(out, template[pos : m.start()], char_budget, strict=strict_budget):
            break
        tag = m.group(1).strip()
        if tag.startswith(("#each ", "#if ")) and depth < _MAX_BLOCK_DEPTH:
            kind = "each" if tag.startswith("#each ") else "if"
            expr = tag[len(kind) + 1 :].strip()
            matched = _find_matching_block(template, m.end(), kind)
            if matched is None:
                # Unclosed tag: emit literally so user sees the syntax in preview
                _append_bounded(
                    out, template[m.start() : m.end()], char_budget, strict=strict_budget
                )
                pos = m.end()
                continue
            body_raw, else_raw, end_pos = matched
            body_tpl = _trim_block_newlines(body_raw)
            else_tpl = _trim_block_newlines(else_raw)
            if kind == "if":
                branch = (
                    body_tpl if _eval_condition(expr, ctx, strict=strict_budget) else else_tpl
                )
                out.append(
                    _render_single_pass(
                        branch, ctx, depth + 1, budget, char_budget, strict_budget=strict_budget
                    )
                )
            else:
                val = _eval_expr(expr, ctx, strict=strict_budget)
                items: list[Any]
                if isinstance(val, dict):
                    items = [{"key": k, "value": v} for k, v in val.items()]
                elif isinstance(val, list):
                    items = val
                else:
                    items = []
                if strict_budget and len(items) > _MAX_EACH_ITEMS:
                    raise TemplateBudgetExceededError(
                        "Template #each exceeded maximum item budget"
                    )
                items = items[:_MAX_EACH_ITEMS]
                if not items:
                    out.append(
                        _render_single_pass(
                            else_tpl,
                            ctx,
                            depth + 1,
                            budget,
                            char_budget,
                            strict_budget=strict_budget,
                        )
                    )
                else:
                    total = len(items)
                    sep = "\n" if "\n" in body_raw else ""
                    for i, item in enumerate(items):
                        if budget[0] <= 0:
                            if strict_budget:
                                raise TemplateBudgetExceededError(
                                    "Template rendering exceeded maximum iteration budget"
                                )
                            break
                        if char_budget[0] <= 0:
                            if strict_budget:
                                raise TemplateBudgetExceededError(
                                    "Template exceeded max output character budget"
                                )
                            break
                        budget[0] -= 1
                        child: dict[str, Any] = {
                            **ctx,
                            "this": item,
                            "index": i,
                            "index1": i + 1,
                            "first": i == 0,
                            "last": i == total - 1,
                        }
                        if isinstance(item, dict):
                            child.update(item)
                        if i > 0 and sep:
                            _append_bounded(out, sep, char_budget, strict=strict_budget)
                            if char_budget[0] <= 0:
                                if strict_budget:
                                    raise TemplateBudgetExceededError(
                                        "Template exceeded max output character budget"
                                    )
                                break
                        row_txt = _render_single_pass(
                            body_tpl,
                            child,
                            depth + 1,
                            budget,
                            char_budget,
                            strict_budget=strict_budget,
                        )
                        out.append(row_txt)
            pos = end_pos
            continue
        if tag.startswith(("#", "/")) or tag == "else":
            _append_bounded(out, m.group(0), char_budget, strict=strict_budget)
        else:
            val = _eval_expr(tag, ctx, strict=strict_budget)
            _append_bounded(out, "" if val is None else str(val), char_budget, strict=strict_budget)
        pos = m.end()
    return "".join(out)


def render_template_str(
    template: str,
    ctx: dict[str, Any],
    *,
    _depth: int = 0,
    _budget: list[int] | None = None,
    _char_budget: list[int] | None = None,
    strict_budget: bool = False,
) -> str:
    """Replace all ``{{#each}}``, ``{{#if}}``, and ``{{...}}`` expressions safely in one pass."""
    if not template:
        return ""
    budget = _budget if _budget is not None else [_MAX_TOTAL_ITERATIONS]
    char_budget = _char_budget if _char_budget is not None else [_MAX_TEMPLATE_OUTPUT_CHARS]
    return _render_single_pass(
        template, ctx, _depth, budget, char_budget, strict_budget=strict_budget
    )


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


_BATCH_CONTEXT_KEY_RE = re.compile(r"\b(?:dataset|aggregates|events)\b")
_TEMPLATE_EXPR_SPAN_RE = re.compile(r"\{\{([\s\S]*?)\}\}")


def template_uses_batch_context(template: ReportTemplate) -> bool:
    """Return True if any ``{{ ... }}`` expression in *template* may reference batch context.

    Scans only template expressions across renderable fields so static prose or metadata
    (e.g. ``template_id="fleet-events"``) does not defeat per-event optimization.
    """
    texts: list[str] = [
        template.title,
        template.body,
        template.footer,
        template.url,
        template.update_key,
        template.item_template,
        *template.tags,
    ]
    for fld in template.fields:
        texts.append(fld.name)
        texts.append(fld.value)
    for media in template.media:
        texts.append(media.url)
        texts.append(media.alt_text)
    for act in template.actions:
        texts.append(act.label)
        texts.append(act.ref)
    for text in texts:
        if not text or "{{" not in text:
            continue
        for m in _TEMPLATE_EXPR_SPAN_RE.finditer(text):
            if _BATCH_CONTEXT_KEY_RE.search(m.group(1)):
                return True
    return False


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
        batch_budget = [_MAX_TOTAL_ITERATIONS]
        batch_char_budget = [_MAX_AGGREGATE_TEMPLATE_CHARS]

        if tpl.batch_mode == "per_event":
            if len(events) > _MAX_TEMPLATE_BATCH_MESSAGES:
                raise TemplateBudgetExceededError(
                    "Template per_event batch exceeded maximum of "
                    f"{_MAX_TEMPLATE_BATCH_MESSAGES} events"
                )
            bounded_events = events
            dataset = (
                ReportDataset.from_events(tpl.template_id, bounded_events)
                if template_uses_batch_context(tpl)
                else None
            )
            return [
                self._render_one(
                    _event_context(ev, dataset),
                    budget=batch_budget,
                    char_budget=batch_char_budget,
                    strict_budget=True,
                )
                for ev in bounded_events
            ]

        bounded_events = events[-_MAX_TEMPLATE_BATCH_MESSAGES:]
        dataset = ReportDataset.from_events(tpl.template_id, bounded_events)

        if tpl.batch_mode == "summary_list":
            ctx = _event_context(bounded_events[-1], dataset)
            summary_items_rendered: str | None = None
            if tpl.item_template:
                rendered_items: list[str] = []
                for idx_it, ev in enumerate(bounded_events):
                    if idx_it > 0:
                        _account_text("\n", batch_char_budget, strict=True)
                    rendered_items.append(
                        render_template_str(
                            tpl.item_template,
                            _event_context(ev, dataset),
                            _budget=batch_budget,
                            _char_budget=batch_char_budget,
                            strict_budget=True,
                        )
                    )
                summary_items_rendered = "\n".join(rendered_items)
                ctx["items_rendered"] = summary_items_rendered
            return [
                self._render_one(
                    ctx,
                    budget=batch_budget,
                    char_budget=batch_char_budget,
                    strict_budget=True,
                    summary_items_rendered=summary_items_rendered,
                )
            ]

        # Default: "latest" (with bounded dataset aggregates available)
        return [
            self._render_one(
                _event_context(bounded_events[-1], dataset),
                budget=batch_budget,
                char_budget=batch_char_budget,
                strict_budget=True,
            )
        ]

    def _render_one(
        self,
        ctx: dict[str, Any],
        *,
        budget: list[int] | None = None,
        char_budget: list[int] | None = None,
        strict_budget: bool = True,
        summary_items_rendered: str | None = None,
    ) -> OutboundMessage:
        tpl = self.template
        shared_budget = budget if budget is not None else [_MAX_TOTAL_ITERATIONS]
        shared_chars = char_budget if char_budget is not None else [_MAX_AGGREGATE_TEMPLATE_CHARS]

        def _r(t: str) -> str:
            return render_template_str(
                t,
                ctx,
                _budget=shared_budget,
                _char_budget=shared_chars,
                strict_budget=strict_budget,
            )

        fields: list[MessageField] = []
        for f in tpl.fields:
            fname = _r(f.name) or _account_text("\u200b", shared_chars, strict=strict_budget)
            fval = _r(f.value) or _account_text("\u200b", shared_chars, strict=strict_budget)
            fields.append(MessageField(name=fname, value=fval, inline=f.inline))
        body = _r(tpl.body)
        if not body and summary_items_rendered is not None:
            body = summary_items_rendered
        media: list[MessageMedia] = []
        for m in tpl.media:
            m_url = _r(m.url).strip()
            if m_url:
                media.append(
                    MessageMedia(
                        url=m_url,
                        alt_text=_r(m.alt_text),
                        kind=m.kind,
                    )
                )
        tags = [_r(t).strip().lstrip("#") for t in tpl.tags]
        tags = [t for t in tags if t]
        actions: list[MessageAction] = []
        for a in tpl.actions:
            rendered_ref = _r(a.ref).strip()
            if not rendered_ref:
                continue
            raw_label = _r(a.label).strip()
            if raw_label:
                rendered_label = raw_label
            else:
                fallback_lbl = a.label or rendered_ref
                rendered_label = _account_text(fallback_lbl, shared_chars, strict=strict_budget)
            actions.append(
                MessageAction(
                    label=rendered_label,
                    action=a.action,
                    ref=rendered_ref,
                    style=a.style,
                )
            )
        rendered_title = _r(tpl.title)
        if not rendered_title:
            rendered_title = _account_text(
                tpl.name or tpl.template_id, shared_chars, strict=strict_budget
            )
        return OutboundMessage(
            title=rendered_title,
            description=body,
            fields=fields,
            media=media,
            tags=tags,
            severity=tpl.severity,
            color=tpl.color,
            url=_r(tpl.url) or None,
            footer=_r(tpl.footer) or None,
            post_mode=tpl.post_mode,
            update_key=_r(tpl.update_key) or None,
            actions=actions,
        )


def build_message_previews(
    messages: list[OutboundMessage],
    *,
    format_spec: DestinationFormatSpec | None = None,
) -> list[dict[str, Any]]:
    """Build multi-format previews (HTML, Discord, plain, optional fit check) for messages."""
    previews: list[dict[str, Any]] = []
    for msg in messages:
        plain_parts = [msg.title]
        if msg.description:
            plain_parts.append(render_plain(msg.description))
        for f in msg.fields:
            plain_parts.append(f"{f.name}: {render_plain(f.value)}")
        if msg.footer:
            plain_parts.append(f"-- {msg.footer}")
        plain_text = "\n\n".join(p for p in plain_parts if p)
        discord_body = render_discord(msg.description)
        discord_obj: dict[str, Any] = {
            "title": msg.title,
            "description": discord_body,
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
        if msg.actions:
            discord_obj["actions"] = [a.model_dump(mode="json") for a in msg.actions]
        entry: dict[str, Any] = {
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
                "media": [m.model_dump(mode="json") for m in msg.media],
                "tags": list(msg.tags),
                "footer": msg.footer or "",
            },
            "discord": discord_obj,
            "plain": plain_text,
        }
        if format_spec is not None:
            rendered_body = (
                discord_body if format_spec.markup == "discord_markdown" else msg.description
            )
            entry["format_check"] = evaluate_message_against_format(
                msg,
                format_spec,
                rendered_body=rendered_body,
                rendered_plain=plain_text,
            )
        previews.append(entry)
    return previews


def preview_template(
    template: ReportTemplate,
    events: list[InternalEvent],
    *,
    format_spec: DestinationFormatSpec | None = None,
) -> dict[str, Any]:
    """Render a template and return abstract messages, multi-format previews, and fit checks."""
    fmt = TemplateFormatter(template)
    messages = fmt.format_batch(events)
    previews = build_message_previews(messages, format_spec=format_spec)
    return {"count": len(messages), "previews": previews}
