"""Opt-in structured JSONL security audit logger & in-memory security telemetry counters.

Designed for direct ingestion by open-source security & observability tooling:
Fail2ban, Grafana Loki / Promtail, Wazuh, Vector, Fluent Bit, Graylog, and Prometheus.

Disk writes run on a bounded background daemon thread using atomic ``O_NOFOLLOW`` +
``0o600`` creation so HTTP handlers never block the asyncio event loop and symlink
targets can never be followed.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import threading
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from edbridge.core.pipeline_helpers import _sanitize_error_text

logger = logging.getLogger(__name__)

_ALLOWED_HTTP_AUDIT_SUFFIXES = frozenset({".jsonl", ".log"})
_DEFAULT_QUEUE_MAXSIZE = 2048


def validate_http_audit_log_path(raw_path: str, base_dir: Path) -> str:
    """Validate an audit log path submitted over HTTP so it stays confined beneath base_dir."""
    cleaned = raw_path.strip()
    if not cleaned:
        return ""
    if any(ch in cleaned for ch in ("\x00", "\n", "\r")):
        raise ValueError("security_audit_log_path contains invalid control characters")
    if "${" in cleaned:
        raise ValueError("security_audit_log_path cannot contain variable interpolation")
    p = Path(cleaned)
    if p.is_absolute() or p.drive:
        raise ValueError(
            "security_audit_log_path set via Web Studio/API must be a relative path "
            "(e.g. 'data/security-audit.jsonl')"
        )
    if ".." in p.parts:
        raise ValueError("security_audit_log_path cannot contain '..' path traversal")
    if p.suffix.lower() not in _ALLOWED_HTTP_AUDIT_SUFFIXES:
        raise ValueError("security_audit_log_path must end with '.jsonl' or '.log'")

    root = base_dir.resolve()
    candidate = root / p
    # Reject symlinks along existing path components or on the target itself
    cur = root
    for part in p.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError("security_audit_log_path cannot traverse or target symlinks")
    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(root):
        raise ValueError("security_audit_log_path must stay inside the ED-Bridge data directory")
    return cleaned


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
    """Thread-safe, non-blocking opt-in JSONL audit writer + Prometheus counter accumulator."""

    def __init__(self, log_path: Path | str | None = None) -> None:
        self._lock = threading.Lock()
        self._log_path: Path | None = None
        self._security_events: Counter[tuple[str, str]] = Counter()
        self._delivery_outcomes: Counter[str] = Counter()
        self._write_errors: int = 0
        self._dropped_events: int = 0
        self._queue: queue.Queue[tuple[Path, str] | None] = queue.Queue(
            maxsize=_DEFAULT_QUEUE_MAXSIZE
        )
        self._writer_thread: threading.Thread | None = None
        self.configure(log_path)

    @property
    def log_path(self) -> Path | None:
        with self._lock:
            return self._log_path

    def _ensure_writer_started_locked(self) -> None:
        if self._writer_thread is not None and self._writer_thread.is_alive():
            return
        t = threading.Thread(
            target=self._writer_loop,
            name="edbridge-audit-writer",
            daemon=True,
        )
        t.start()
        self._writer_thread = t

    def configure(self, log_path: Path | str | None) -> None:
        """Update the destination JSONL path (empty/None disables file output)."""
        cleaned = str(log_path or "").strip()
        resolved = Path(cleaned) if cleaned else None
        with self._lock:
            self._log_path = resolved
            if resolved is not None:
                self._ensure_writer_started_locked()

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
        """Record a security event in memory counters and enqueue non-blocking JSONL write."""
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
                self._ensure_writer_started_locked()
                line = json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n"
                try:
                    self._queue.put_nowait((path, line))
                except queue.Full:
                    self._dropped_events += 1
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
                "write_errors": self._write_errors,
                "dropped_events": self._dropped_events,
            }

    def flush(self, timeout: float = 2.0) -> None:
        """Wait briefly for queued audit lines to finish flushing to disk."""
        deadline = threading.Event()
        with self._lock:
            t = self._writer_thread
        if t is None or not t.is_alive():
            return
        # Queue.join() has no timeout in stdlib, so poll queue.unfinished_tasks briefly
        import time

        end = time.monotonic() + max(0.05, float(timeout))
        while self._queue.unfinished_tasks > 0 and time.monotonic() < end:
            deadline.wait(0.01)

    def close(self) -> None:
        """Flush queued records and stop the background writer thread cleanly."""
        self.flush(timeout=2.0)
        with self._lock:
            t = self._writer_thread
            self._writer_thread = None
        if t is not None and t.is_alive():
            with contextlib.suppress(queue.Full):
                self._queue.put_nowait(None)
            t.join(timeout=2.0)

    def _writer_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                path, line = item
                self._append_atomic_jsonl(path, line)
            finally:
                self._queue.task_done()

    @staticmethod
    def _reject_any_symlink_component(path: Path) -> None:
        cur = Path(path.anchor) if path.anchor else Path(".")
        start_idx = 1 if path.anchor else 0
        for part in path.parts[start_idx:]:
            cur = cur / part
            if cur.is_symlink():
                raise OSError(f"Refusing to traverse or write audit log symlink '{cur}'")

    def _append_atomic_jsonl(self, path: Path, line: str) -> None:
        try:
            self._reject_any_symlink_component(path)
            data = line.encode("utf-8")
            dir_flags = (
                getattr(os, "O_RDONLY", 0)
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            file_flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)

            # On POSIX with O_DIRECTORY + dir_fd support, walk/create parents step-by-step
            # with O_NOFOLLOW so parent directories cannot be swapped via symlink TOCTOU.
            if (
                os.name != "nt"
                and hasattr(os, "O_DIRECTORY")
                and hasattr(os, "O_NOFOLLOW")
                and os.open in os.supports_dir_fd
            ):
                anchor = path.anchor or "."
                parent_parts = path.parent.parts[1 if path.anchor else 0 :]
                dir_fd = os.open(anchor, dir_flags)
                try:
                    for part in parent_parts:
                        if part in ("", "."):
                            continue
                        try:
                            next_fd = os.open(part, dir_flags, dir_fd=dir_fd)
                        except FileNotFoundError:
                            with contextlib.suppress(FileExistsError):
                                os.mkdir(part, 0o700, dir_fd=dir_fd)
                            next_fd = os.open(part, dir_flags, dir_fd=dir_fd)
                        os.close(dir_fd)
                        dir_fd = next_fd
                    fd = os.open(path.name, file_flags, 0o600, dir_fd=dir_fd)
                    try:
                        os.write(fd, data)
                    finally:
                        os.close(fd)
                finally:
                    os.close(dir_fd)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                self._reject_any_symlink_component(path)
                fd = os.open(str(path), file_flags, 0o600)
                try:
                    os.write(fd, data)
                finally:
                    os.close(fd)
        except Exception:
            with self._lock:
                self._write_errors += 1
            logger.warning("Failed writing security audit event to '%s'", path, exc_info=True)
