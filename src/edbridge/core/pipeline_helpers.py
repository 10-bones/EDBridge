"""Redaction, provenance, update-key, and retry-backoff helpers for Pipeline."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from edbridge.core.config_manager import SECRET_FIELD_NAMES
from edbridge.core.events import (
    InternalEvent,
)

_UPDATE_KEY_TOKEN_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")
_URL_CREDS_RE = re.compile(r"(https?://)[^/@\s]+@")
_URL_QUERY_RE = re.compile(r"(https?://[^\s?#]+)\?[^\s#]+")
_WEBHOOK_TOKEN_RE = re.compile(r"(/webhooks/[^/\s]+/)[^\s/?#]+")
_SLACK_WEBHOOK_TOKEN_RE = re.compile(r"(/services/[A-Za-z0-9]+/[A-Za-z0-9]+/)[^\s/?#]+")
_WS_OPT_NL = r"(?:[ \t]*\r?\n[ \t]*|[ \t]*)"
_WS_REQ_OPT_NL = r"(?:[ \t]*\r?\n[ \t]*|[ \t]+)"
_QUOTED_OR_UNCLOSED = (
    r'\\{1,4}"(?:[^"\\\n]|\\(?!"))*(?:\\{1,4}"|(?=\r?\n|$))'
    r"|\\{1,4}'(?:[^'\\\n]|\\(?!'))*(?:\\{1,4}'|(?=\r?\n|$))"
    r'|"(?:\\.|[^"\\\n])*(?:"|(?=\r?\n|$))'
    r"|'(?:\\.|[^'\\\n])*(?:'|(?=\r?\n|$))"
)
_SIMPLE_CRED_ATOM = r"(?:" + _QUOTED_OR_UNCLOSED + r"|[^\s,'\";}\]]+)"
_SECRET_KEY_PATTERNS = sorted(
    {
        *(re.escape(k).replace("_", "[_-]?") for k in SECRET_FIELD_NAMES),
        r"[A-Za-z0-9_-]{0,32}(?:secret|token|password|passwd|webhook[_-]?url)",
        r"[A-Za-z0-9_-]{0,32}(?:api|access|private|signing|secret|user)[_-]?key",
        r"authorization",
        r"cookie",
        r"rcc[_-]?key",
        r"x[_-]?api[_-]?key",
        r"x[_-]?gotify[_-]?key",
    },
    key=len,
    reverse=True,
)
_SECRET_KEY_UNION = "|".join(_SECRET_KEY_PATTERNS)
_SECRET_KEY_NAME_RE = re.compile(
    r"(?i)^(?:" + _SECRET_KEY_UNION + r")$"
)
_SECRET_KEY_HEAD = (
    r"(?:\\{0,4}['\"])?\b(?:" + _SECRET_KEY_UNION + r")\b(?:\\{0,4}['\"])?"
)
_NEXT_KV_ASSIGN = (
    r"(?:"
    + _SECRET_KEY_HEAD + _WS_OPT_NL + r"[=:]" + _WS_OPT_NL + r"\S"
    + r"|(?:\\{0,4}['\"])?[A-Za-z0-9_.-]+(?:\\{0,4}['\"])?"
    + r"(?:" + _WS_OPT_NL + r":" + _WS_OPT_NL + r"\S"
    + r"|[ \t]+=" + _WS_OPT_NL + r"\S"
    + r"|=[^=\s]))"
)
_UNAMBIGUOUS_NEXT_SECRET_KV = (
    r"(?!"
    + _SECRET_KEY_HEAD
    + r"(?:[ \t]*:" + _WS_OPT_NL + r"\S"
    + r"|[ \t]+=(?!=)" + _WS_OPT_NL + r"\S"
    + r"|=[^=\s]))"
)
_AMBIGUOUS_EQ_CRED = (
    _SECRET_KEY_HEAD
    + r"=(?!=)"
    + _WS_REQ_OPT_NL
    + r"(?!"
    + _NEXT_KV_ASSIGN
    + r"|\b(?:Bearer|Basic|Token)\b"
    + _WS_REQ_OPT_NL
    + r"\S)"
    + _SIMPLE_CRED_ATOM
)
_GUARDED_SIMPLE_ATOM = (
    r"(?:" + _AMBIGUOUS_EQ_CRED
    + r"|" + _UNAMBIGUOUS_NEXT_SECRET_KV + _SIMPLE_CRED_ATOM
    + r")"
)
_TOKEN_QUOTED_KEY = (
    r'(?:\\{1,4}"[A-Za-z0-9_.-]+\\{1,4}"'
    r"|\\{1,4}'[A-Za-z0-9_.-]+\\{1,4}'"
    r'|"[A-Za-z0-9_.-]+"'
    r"|'[A-Za-z0-9_.-]+')"
)
_TOKEN_CRED_ATOM = (
    r"(?:"
    + _TOKEN_QUOTED_KEY
    + r"[ \t]*[=:][ \t]*"
    + _GUARDED_SIMPLE_ATOM
    + r"|[A-Za-z0-9_.-]+(?:[ \t]*:[ \t]*|[ \t]+=[ \t]*|=(?![=\s]))"
    + _GUARDED_SIMPLE_ATOM
    + r"|" + _GUARDED_SIMPLE_ATOM + r")"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(Bearer|Basic)" + _WS_REQ_OPT_NL + _GUARDED_SIMPLE_ATOM
)
_TOKEN_SCHEME_RE = re.compile(
    r"(?i)\b(Token)" + _WS_REQ_OPT_NL + r"(?![=:])" + _TOKEN_CRED_ATOM
)
_KV_SECRET_SCHEME_RE = re.compile(
    r"(?i)(?:\\{0,4}['\"])?\b("
    + _SECRET_KEY_UNION
    + r")\b(?:\\{0,4}['\"])?" + _WS_OPT_NL + r"([=:])" + _WS_OPT_NL
    + r"(?:(?:Bearer|Basic)" + _WS_REQ_OPT_NL + _GUARDED_SIMPLE_ATOM
    + r"|Token" + _WS_REQ_OPT_NL + _TOKEN_CRED_ATOM + r")"
)
_KV_SECRET_RE = re.compile(
    r"(?i)(?:\\{0,4}['\"])?\b("
    + _SECRET_KEY_UNION
    + r")\b(?:\\{0,4}['\"])?" + _WS_OPT_NL + r"([=:])" + _WS_OPT_NL
    + _SIMPLE_CRED_ATOM
)
_AUTH_HEADER_SCHEME_RE = re.compile(
    r"(?i)(?:\\{0,4}['\"])?\b(authorization)\b(?:\\{0,4}['\"])?"
    + _WS_OPT_NL + r"([=:])" + _WS_OPT_NL
    + r"(?:(Bearer|Basic)" + _WS_REQ_OPT_NL + _GUARDED_SIMPLE_ATOM
    + r"|(Token)" + _WS_REQ_OPT_NL + _TOKEN_CRED_ATOM + r")"
)
_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:ghp_[A-Za-z0-9]{16,}|gho_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{12,}|AIza[0-9A-Za-z_-]{20,}|"
    r"[A-Za-z0-9_-]{24}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,})\b"
)
_MAX_PUBLIC_ERROR_LEN = 300
_MAX_UPDATE_KEY_LEN = 512
_MAX_UPDATE_KEY_INPUT_BYTES = 1_048_576
_MAX_SIMULATE_PREVIEW_MESSAGES = 200
_MAX_SIMULATE_FIT_EVAL = 500
_MAX_SIMULATE_DIAG_WARNINGS = 50


def redact_structured_data(obj: Any, *, _depth: int = 0) -> Any:
    """Recursively redact sensitive keys/values in structured error payloads."""
    if _depth > 20:
        return "<redacted>"
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _SECRET_KEY_NAME_RE.match(ks):
                out[ks] = "<redacted>"
            else:
                out[ks] = redact_structured_data(v, _depth=_depth + 1)
        return out
    if isinstance(obj, list):
        return [redact_structured_data(item, _depth=_depth + 1) for item in obj]
    if isinstance(obj, str):
        return _sanitize_error_string_raw(obj)
    return obj


def _sanitize_error_string_raw(error: str) -> str:
    cleaned = _URL_CREDS_RE.sub(r"\1<redacted>@", error)
    cleaned = _WEBHOOK_TOKEN_RE.sub(r"\1<redacted>", cleaned)
    cleaned = _SLACK_WEBHOOK_TOKEN_RE.sub(r"\1<redacted>", cleaned)
    cleaned = _URL_QUERY_RE.sub(r"\1?<redacted>", cleaned)
    cleaned = _AUTH_HEADER_SCHEME_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{m.group(3) or m.group(4)} <redacted>",
        cleaned,
    )
    cleaned = _KV_SECRET_SCHEME_RE.sub(r"\1\2<redacted>", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1\2<redacted>", cleaned)
    cleaned = _AUTH_HEADER_RE.sub(r"\1 <redacted>", cleaned)
    cleaned = _TOKEN_SCHEME_RE.sub(r"\1 <redacted>", cleaned)
    cleaned = _KNOWN_TOKEN_RE.sub("<redacted>", cleaned)
    return cleaned


def _event_provenance_targets(ev: InternalEvent) -> list[str]:
    """Return deduplicated contributing target IDs recorded on an event."""
    out: list[str] = []

    def _add(val: Any) -> None:
        if isinstance(val, str) and val and val not in out:
            out.append(val)

    _add(ev.target_id)
    meta = ev.metadata if isinstance(ev.metadata, dict) else {}
    prov = meta.get("_provenance_targets")
    if isinstance(prov, list):
        for pt in prov:
            _add(pt)
    ctx = ev.context if isinstance(ev.context, dict) else {}
    srcs = ctx.get("sources")
    if isinstance(srcs, dict):
        for sk in srcs:
            _add(sk)
    return out


def _sanitize_error_text(error: str) -> str:
    """Redact credentials, tokens, query strings, and webhook tokens from error strings."""
    stripped = error.strip()
    if stripped.startswith(("{", "[")) and len(stripped) <= 65_536:
        try:
            parsed = json.loads(stripped)
        except Exception:
            parsed = None
        if isinstance(parsed, (dict, list)):
            error = json.dumps(redact_structured_data(parsed), separators=(",", ":"))
    cleaned = _sanitize_error_string_raw(error)
    cleaned = " ".join(cleaned.splitlines()).strip()
    if len(cleaned) > _MAX_PUBLIC_ERROR_LEN:
        cleaned = cleaned[: _MAX_PUBLIC_ERROR_LEN - 3] + "..."
    return cleaned


class _UpdateKeyStream:
    """Unified streaming normalizer preserving full SHA-256 identity with O(1) memory."""

    def __init__(self) -> None:
        self._started = False
        self._pending_ws: list[str] = []
        self._prefix_parts: list[str] = []
        self._prefix_len = 0
        self._total_len = 0
        self._total_bytes = 0
        self._input_bytes = 0
        self._hasher = hashlib.sha256()

    def _emit_raw(self, text: str) -> None:
        if not text:
            return
        encoded = text.encode("utf-8", errors="replace")
        self._total_bytes += len(encoded)
        if self._total_bytes > _MAX_UPDATE_KEY_INPUT_BYTES:
            raise ValueError("Rendered update_key exceeds maximum allowed size")
        self._total_len += len(text)
        if self._prefix_len < _MAX_UPDATE_KEY_LEN:
            take = text[: _MAX_UPDATE_KEY_LEN - self._prefix_len]
            self._prefix_parts.append(take)
            self._prefix_len += len(take)
        self._hasher.update(encoded)

    def feed(self, piece: str) -> None:
        if not piece:
            return
        self._input_bytes += len(piece.encode("utf-8", errors="replace"))
        if self._input_bytes > _MAX_UPDATE_KEY_INPUT_BYTES:
            raise ValueError("Rendered update_key exceeds maximum allowed size")
        if not self._started:
            piece = piece.lstrip()
            if not piece:
                return
            self._started = True
        rstripped = piece.rstrip()
        if not rstripped:
            self._pending_ws.append(piece)
            return
        if self._pending_ws:
            self._emit_raw("".join(self._pending_ws))
            self._pending_ws.clear()
        self._emit_raw(rstripped)
        if len(rstripped) < len(piece):
            self._pending_ws.append(piece[len(rstripped) :])

    def finalize(self) -> str | None:
        if self._total_len == 0:
            return None
        prefix = "".join(self._prefix_parts)
        if self._total_len <= _MAX_UPDATE_KEY_LEN:
            return prefix
        digest = self._hasher.hexdigest()[:24]
        return f"{prefix[: _MAX_UPDATE_KEY_LEN - 25]}#{digest}"


def normalize_update_key(raw: str | None) -> str | None:
    """Return a bounded, collision-resistant update key preserving full logical identity."""
    if not raw:
        return None
    stream = _UpdateKeyStream()
    stream.feed(str(raw))
    return stream.finalize()


def _render_update_key(template: str | None, *, route_id: str, event: InternalEvent) -> str | None:
    """Render an update_key template incrementally with full SHA-256 identity preservation."""
    if not template:
        return None
    mapping: dict[str, Any] = {
        "route_id": route_id,
        "target_id": event.target_id or "none",
        "event_type": event.event_type,
        "source_id": event.source_id,
    }
    for key, value in event.data.items():
        if isinstance(value, (str, int, float)):
            mapping.setdefault(key, value)

    stream = _UpdateKeyStream()
    pos = 0
    for m in _UPDATE_KEY_TOKEN_RE.finditer(template):
        if m.start() > pos:
            stream.feed(template[pos : m.start()])
        k = m.group(1)
        stream.feed(str(mapping[k]) if k in mapping else m.group(0))
        pos = m.end()
    if pos < len(template):
        stream.feed(template[pos:])
    return stream.finalize()


def compute_retry_delay(attempt_count: int, backoff_schedule: list[int] | None) -> int:
    """Return exponential backoff seconds for the given failed attempt number (1-indexed)."""
    schedule = [int(s) for s in (backoff_schedule or [30, 120, 600]) if int(s) > 0]
    if not schedule:
        return 30
    idx = min(max(0, int(attempt_count) - 1), len(schedule) - 1)
    return schedule[idx]
