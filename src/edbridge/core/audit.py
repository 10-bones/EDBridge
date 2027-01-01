"""Opt-in structured JSONL security audit logger & in-memory security telemetry counters.

Designed for direct ingestion by open-source security & observability tooling:
Fail2ban, Grafana Loki / Promtail, Wazuh, Vector, Fluent Bit, Graylog, and Prometheus.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from edbridge.core.pipeline_helpers import _sanitize_error_text

logger = logging.getLogger(__name__)


def _scrub_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 6:
        return "<truncated>"
    if isinstance(value, str):
        return _sanitize_error_text(value)[:512]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        return [_scrub_value(v, depth=depth + 1) for v in value[:32]]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in list(value.items())[:32]:
            key_str = str(k)[:64]
            lower = key_str.lower()
            if any(
                tok in lower
                for tok in ("password", "secret", "token", "api_key", "apikey", "authorization")
            ):
                out[key_str] = "<redacted>"
            else:
                out[key_str] = _scrub_value(v, depth=depth + 1)
        return out
    return _sanitize_error_text(str(value))[:256]


class SecurityAuditLogger:
    """Thread-safe opt-in JSONL audit writer + Prometheus counter accumulator."""

    def __init__(self, log_path: Path | str | None = None) -> None:
        self._lock = threading.Lock()
        self._log_path: Path | None = None
        self._security_events: Counter[tuple[str, str]] = Counter()
        self._delivery_outcomes: Counter[str] = Counter()
        self.configure(log_path)

    @property
    def log_path(self) -> Path | None:
        with self._lock:
            return self._log_path

    def configure(self, log_path: Path | str | None) -> None:
        """Update the destination JSONL path (empty/None disables file output)."""
        cleaned = str(log_path or "").strip()
        resolved = Path(cleaned) if cleaned else None
        with self._lock:
            self._log_path = resolved

    def record(
        self,
        event: str,
        *,
        outcome: str = "success",
        actor: str = "",
        role: str = "",
        remote_ip: str = "",
        target: str = "",
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a security event in memory counters and (if enabled) append JSONL."""
        ev_name = str(event or "unknown").strip()[:80]
        ev_outcome = str(outcome or "success").strip()[:32]
        entry: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "event": ev_name,
            "outcome": ev_outcome,
            "actor": _sanitize_error_text(str(actor or ""))[:128],
            "role": str(role or "")[:32],
            "remote_ip": str(remote_ip or "")[:64],
            "target": _sanitize_error_text(str(target or ""))[:160],
        }
        if detail:
            entry["detail"] = _scrub_value(detail)

        with self._lock:
            self._security_events[(ev_name, ev_outcome)] += 1
            path = self._log_path
            if path is not None:
                self._append_jsonl_locked(path, entry)
        return entry

    def record_delivery_outcome(self, outcome: str) -> None:
        """Increment delivery outcome telemetry counter ('delivered', 'failed', 'uncertain')."""
        key = str(outcome or "failed").strip().lower()
        if key not in ("delivered", "failed", "uncertain"):
            key = "failed"
        with self._lock:
            self._delivery_outcomes[key] += 1

    def snapshot_counters(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of in-memory Prometheus counters."""
        with self._lock:
            return {
                "security_events": dict(self._security_events),
                "delivery_outcomes": dict(self._delivery_outcomes),
            }

    def _append_jsonl_locked(self, path: Path, entry: dict[str, Any]) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n"
            existed = path.exists()
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
            if not existed and os.name != "nt":
                os.chmod(path, 0o600)
        except Exception:
            logger.warning("Failed writing security audit event to '%s'", path, exc_info=True)
