"""Background batching sender thread for the EDMC companion plugin.

Never touches tkinter widgets directly; instead invokes the registered
``on_status`` callback (which signals the main thread via event_generate).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import random
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from edbridge_spool import EventSpool


@dataclass
class SenderConfig:
    url: str = "http://127.0.0.1:8765"
    token: str = ""
    enabled: bool = True
    auto_record: bool = False
    auto_post: bool = True
    plugin_version: str = "0.1.0"
    edmc_version: str = "5.x"
    user_agent: str = "EDMarketConnector EDBridge/0.1.0"
    debug_url: str = ""
    signed_session: bool = True


@dataclass
class StatusSnapshot:
    state: str = "Idle"
    detail: str = ""
    queued: int = 0
    is_error: bool = False
    last_sent_at: float = 0.0


class EventSender:
    """Daemon worker thread that drains EventSpool in batches and POSTs to ED-Bridge."""

    def __init__(
        self,
        spool: EventSpool,
        cfg: SenderConfig,
        session_factory: Callable[[], Any],
        *,
        logger: logging.Logger | None = None,
        on_status: Callable[[StatusSnapshot], None] | None = None,
        on_auth_error: Callable[[str], None] | None = None,
        batch_size: int = 25,
        batch_wait_seconds: float = 1.0,
        max_backoff_seconds: float = 60.0,
    ) -> None:
        self._spool = spool
        self._cfg = cfg
        self._cfg_lock = threading.Lock()
        self._session_factory = session_factory
        self._logger = logger or logging.getLogger(__name__)
        self._on_status = on_status
        self._on_auth_error = on_auth_error
        self._batch_size = batch_size
        self._batch_wait = batch_wait_seconds
        self._max_backoff = max_backoff_seconds

        self._wake = threading.Event()
        self._stop_event = threading.Event()
        self._auth_failed = False
        self._session_id: str = ""
        self._session_key: str = ""
        self._session_expires_at: float = 0.0
        self._handshake_supported: bool = True
        self._status = StatusSnapshot(queued=spool.count())
        self._thread: threading.Thread | None = None

    @property
    def status(self) -> StatusSnapshot:
        return self._status

    def get_config(self) -> SenderConfig:
        with self._cfg_lock:
            return SenderConfig(**self._cfg.__dict__)

    def update_config(self, cfg: SenderConfig) -> None:
        with self._cfg_lock:
            self._cfg = cfg
            self._auth_failed = False
            self._session_id = ""
            self._session_key = ""
            self._session_expires_at = 0.0
            self._handshake_supported = True
        self._wake.set()
        self._emit_status("Ready" if cfg.enabled else "Paused")

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="EDBridgeSender", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        self._wake.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

    def enqueue(self, item: dict[str, Any]) -> None:
        self._spool.enqueue(item)
        self._wake.set()
        self._emit_status(self._status.state, self._status.detail, self._status.is_error)

    def _headers(self, cfg: SenderConfig, token_override: str = "") -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": cfg.user_agent,
        }
        tok = token_override or cfg.token
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        return headers

    def _ingest_url(self, cfg: SenderConfig) -> str:
        if cfg.debug_url:
            return cfg.debug_url
        return cfg.url.rstrip("/") + "/api/v1/ingest/events"

    def _handshake_url(self, cfg: SenderConfig) -> str:
        return cfg.url.rstrip("/") + "/api/v1/ingest/handshake"

    def _clear_session(self) -> None:
        self._session_id = ""
        self._session_key = ""
        self._session_expires_at = 0.0

    def _ensure_session(self, session: Any, cfg: SenderConfig) -> bool:
        """Obtain or reuse a short-lived HMAC-SHA256 ingest session key."""
        if (
            not cfg.signed_session
            or cfg.debug_url
            or not self._handshake_supported
            or not cfg.token
        ):
            return False
        if self._session_id and self._session_key and time.time() < (self._session_expires_at - 60):
            return True
        try:
            resp = session.post(
                self._handshake_url(cfg),
                json={"source": "elite_dangerous.edmc"},
                headers=self._headers(cfg),
                timeout=10,
            )
        except Exception as exc:
            self._logger.debug("ED-Bridge handshake error: %s", exc)
            return False
        if resp.status_code == 404:
            # Older server without signed session handshake support
            self._handshake_supported = False
            self._clear_session()
            return False
        if resp.status_code == 200:
            data = resp.json()
            sid = str(data.get("session_id") or "")
            skey = str(data.get("session_key") or "")
            exp = float(data.get("expires_at") or (time.time() + 3000))
            if sid and skey:
                self._session_id = sid
                self._session_key = skey
                self._session_expires_at = exp
                return True
        return False

    def _signed_headers(self, cfg: SenderConfig, raw_body: bytes) -> dict[str, str]:
        ts = str(int(time.time()))
        nonce = secrets.token_hex(16)
        mac = hmac.new(bytes.fromhex(self._session_key), digestmod=hashlib.sha256)
        mac.update(f"{ts}.{nonce}.".encode())
        mac.update(raw_body)
        return {
            "Content-Type": "application/json",
            "User-Agent": cfg.user_agent,
            "X-EDBridge-Session": self._session_id,
            "X-EDBridge-Timestamp": ts,
            "X-EDBridge-Nonce": nonce,
            "X-EDBridge-Signature": f"sha256={mac.hexdigest()}",
        }

    def ping(self) -> tuple[bool, str]:
        cfg = self.get_config()
        if not cfg.url:
            return False, "No ED-Bridge URL configured"
        url = cfg.url.rstrip("/") + "/api/v1/ingest/ping"
        try:
            session = self._session_factory()
            resp = session.get(url, headers=self._headers(cfg), timeout=5)
            if resp.status_code == 200:
                data = resp.json()
                ver = data.get("version", "?")
                tid = data.get("target_id", "?")
                return True, f"Connected (v{ver}, target={tid})"
            if resp.status_code in (401, 403):
                return False, "Unauthorized (check ingest token)"
            return False, f"HTTP {resp.status_code}"
        except Exception as exc:
            return False, str(exc)

    def trigger_route(self, route_id: str, api_token: str = "") -> tuple[bool, str]:
        cfg = self.get_config()
        url = cfg.url.rstrip("/") + f"/api/v1/routes/{route_id}/trigger"
        try:
            session = self._session_factory()
            resp = session.post(
                url,
                json={"force": True, "dry_run": False},
                headers=self._headers(cfg, token_override=api_token),
                timeout=10,
            )
            if 200 <= resp.status_code < 300:
                return True, "Triggered"
            return False, f"HTTP {resp.status_code}"
        except Exception as exc:
            return False, str(exc)

    def _emit_status(self, state: str, detail: str = "", is_error: bool = False) -> None:
        self._status = StatusSnapshot(
            state=state,
            detail=detail,
            queued=self._spool.count(),
            is_error=is_error,
            last_sent_at=self._status.last_sent_at,
        )
        if self._on_status is not None:
            try:
                self._on_status(self._status)
            except Exception:
                self._logger.debug("Status callback error", exc_info=True)

    def _run(self) -> None:
        session = self._session_factory()
        backoff = 1.0
        while not self._stop_event.is_set():
            cfg = self.get_config()
            if not cfg.enabled or self._auth_failed:
                self._wake.wait(timeout=1.0)
                self._wake.clear()
                continue

            rows = self._spool.peek(self._batch_size)
            if not rows:
                self._wake.wait(timeout=1.0)
                self._wake.clear()
                continue

            # Brief coalesce window if batch is smaller than batch_size
            if len(rows) < self._batch_size and self._batch_wait > 0:
                self._stop_event.wait(timeout=self._batch_wait)
                if self._stop_event.is_set():
                    break
                rows = self._spool.peek(self._batch_size)

            ok = self._send_rows(session, cfg, rows)
            if ok:
                backoff = 1.0
            elif self._auth_failed:
                continue
            else:
                delay = min(self._max_backoff, backoff) * (0.8 + 0.4 * random.random())
                self._stop_event.wait(timeout=delay)
                backoff = min(self._max_backoff, backoff * 2.0)

    def _send_rows(
        self, session: Any, cfg: SenderConfig, rows: list[tuple[int, dict[str, Any]]]
    ) -> bool:
        # Discard any corrupt empty rows
        bad_ids = [rid for rid, item in rows if not item]
        if bad_ids:
            self._spool.delete(bad_ids)
        valid = [(rid, item) for rid, item in rows if item]
        if not valid:
            return True

        # Group contiguous items sharing the same (cmdr, fid, auto_record, auto_post)
        first = valid[0][1]
        group_key = (
            first.get("cmdr", ""),
            first.get("fid", ""),
            bool(first.get("auto_record", cfg.auto_record)),
            bool(first.get("auto_post", cfg.auto_post)),
        )
        batch_ids: list[int] = []
        batch_events: list[dict[str, Any]] = []
        for rid, item in valid:
            key = (
                item.get("cmdr", ""),
                item.get("fid", ""),
                bool(item.get("auto_record", cfg.auto_record)),
                bool(item.get("auto_post", cfg.auto_post)),
            )
            if key != group_key:
                break
            batch_ids.append(rid)
            batch_events.append(item["event"])

        payload = {
            "protocol_version": 1,
            "source": "elite_dangerous.edmc",
            "client": {
                "plugin_version": cfg.plugin_version,
                "edmc_version": cfg.edmc_version,
            },
            "commander": {"name": group_key[0], "fid": group_key[1]},
            "options": {"auto_record": group_key[2], "auto_post": group_key[3]},
            "events": batch_events,
        }

        raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        use_signed = self._ensure_session(session, cfg)

        for attempt in range(2):
            headers = self._signed_headers(cfg, raw_body) if use_signed else self._headers(cfg)
            try:
                if use_signed:
                    resp = session.post(
                        self._ingest_url(cfg),
                        data=raw_body,
                        headers=headers,
                        timeout=10,
                    )
                else:
                    resp = session.post(
                        self._ingest_url(cfg),
                        json=payload,
                        headers=headers,
                        timeout=10,
                    )
            except Exception as exc:
                self._logger.warning("ED-Bridge send failed: %s", exc)
                self._emit_status("Offline", "Retrying...", is_error=True)
                return False

            if resp.status_code == 401 and use_signed and attempt == 0:
                # Server may have restarted and rotated ephemeral session keys; re-handshake once
                self._clear_session()
                use_signed = self._ensure_session(session, cfg)
                continue
            break

        if 200 <= resp.status_code < 300:
            self._spool.delete(batch_ids)
            self._status.last_sent_at = time.time()
            self._emit_status("Connected", "", is_error=False)
            return True

        if resp.status_code in (401, 403):
            self._auth_failed = True
            msg = "EDBridge: Unauthorized (check ingest token)"
            self._logger.error(msg)
            self._emit_status("Auth error", "Check token", is_error=True)
            if self._on_auth_error is not None:
                self._on_auth_error(msg)
            return False

        self._logger.warning("ED-Bridge returned HTTP %s", resp.status_code)
        self._emit_status("Error", f"HTTP {resp.status_code}", is_error=True)
        return False
