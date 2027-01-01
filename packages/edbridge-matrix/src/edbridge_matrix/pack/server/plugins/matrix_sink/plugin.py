"""Matrix room destination sink (`matrix.room`) with HTML formatting & m.replace live edits."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import logging
import math
from typing import Any
from urllib.parse import quote, urlparse
from uuid import uuid4

import aiohttp

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import BridgePlugin, EventSink
from edbridge.core.manifest import DestinationFormatSpec, PluginManifest, PluginProvides
from edbridge.core.markup import render_html, render_plain
from edbridge.core.net import NetworkPolicyError, create_safe_session, safe_request
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry

logger = logging.getLogger(__name__)

_MAX_BODY_CHARS = 32_000
_MAX_HTML_CHARS = 48_000
_MAX_INLINE_RETRY_AFTER = 5.0
_MAX_RETRY_AFTER_SECONDS = 86_400.0
_VALID_MSGTYPES = frozenset({"m.notice", "m.text"})

_SEVERITY_BADGE = {
    "info": "INFO",
    "success": "OK",
    "warning": "WARN",
    "error": "ERROR",
}


def _safe_http_url(raw: str | None) -> str | None:
    """Return *raw* stripped when it is a valid ``http`` or ``https`` URL, else ``None``."""
    val = str(raw or "").strip()
    if not val or any(ch in val for ch in (" ", "\r", "\n", "\t")):
        return None
    try:
        parsed = urlparse(val)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return val


def _safe_base_url(raw: str | None) -> str | None:
    """Return a validated base http(s) URL without query, fragment, or embedded userinfo."""
    val = _safe_http_url(raw)
    if val is None:
        return None
    parsed = urlparse(val)
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        return None
    return val.rstrip("/")


def _validate_room_id(raw: Any) -> str | None:
    """Return a validated Matrix room ID (``!localpart:server`` or ``!opaque``) or ``None``."""
    val = str(raw or "").strip()
    if not val.startswith("!") or len(val) < 2:
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in val):
        return None
    return val


def _extract_event_id(body: Any, fallback: str | None = None) -> str | None:
    """Extract a scalar Matrix ``event_id`` from a JSON response body."""
    if not isinstance(body, dict):
        return fallback
    raw = body.get("event_id")
    if isinstance(raw, bool) or not isinstance(raw, str):
        return fallback
    clean = raw.strip()
    return clean or fallback


def _parse_retry_after(body: Any, headers: Any) -> float | None:
    """Parse Matrix ``retry_after_ms`` JSON field or HTTP ``Retry-After`` header in seconds."""
    if isinstance(body, dict) and "retry_after_ms" in body:
        try:
            ms = float(body["retry_after_ms"])
            if math.isfinite(ms) and ms >= 0:
                return min(max(0.1, ms / 1000.0), _MAX_RETRY_AFTER_SECONDS)
        except (TypeError, ValueError):
            pass
    if headers and "Retry-After" in headers:
        try:
            sec = float(headers["Retry-After"])
            if math.isfinite(sec) and sec >= 0:
                return min(max(0.1, sec), _MAX_RETRY_AFTER_SECONDS)
        except (TypeError, ValueError):
            pass
    return None


def _is_event_not_found(status: int, body: Any) -> bool:
    """Return True only when Matrix explicitly confirms an ``M_NOT_FOUND`` event error.

    Avoids wiping ``posted_messages`` on reverse-proxy HTML 404s or missing-room errors.
    """
    if status != 404 or not isinstance(body, dict):
        return False
    if str(body.get("errcode") or "") != "M_NOT_FOUND":
        return False
    err_msg = str(body.get("error") or "").lower()
    return not ("room" in err_msg and "event" not in err_msg)


def _build_plain_body(message: OutboundMessage) -> str:
    parts: list[str] = []
    title = message.title.strip()
    if title:
        badge = _SEVERITY_BADGE.get(message.severity)
        parts.append(f"[{badge}] {title}" if badge and message.severity != "info" else title)
    safe_url = _safe_http_url(message.url)
    if safe_url:
        parts.append(safe_url)
    if message.description and message.description.strip():
        parts.append(render_plain(message.description.strip()))
    for fld in message.fields:
        name = fld.name.strip("\u200b ").strip()
        val = render_plain(fld.value.strip())
        if name and val:
            parts.append(f"{name}: {val}")
        elif val:
            parts.append(val)
    for media in message.media:
        media_url = _safe_http_url(media.url)
        if media_url:
            label = (media.alt_text or media.kind or "Attachment").strip()
            parts.append(f"{label}: {media_url}")
    if message.tags:
        tag_line = " ".join(f"#{t.strip()}" for t in message.tags if t.strip())
        if tag_line:
            parts.append(tag_line)
    if message.footer and message.footer.strip():
        parts.append(f"— {message.footer.strip()}")
    return ("\n\n".join(parts) or "ED-Bridge notification")[:_MAX_BODY_CHARS]


def _build_html_body(message: OutboundMessage) -> str:
    parts: list[str] = []
    title = message.title.strip()
    safe_url = _safe_http_url(message.url)
    if title:
        escaped_title = html.escape(title)
        if safe_url:
            title_html = (
                f'<a href="{html.escape(safe_url, quote=True)}">{escaped_title}</a>'
            )
        else:
            title_html = escaped_title
        badge = _SEVERITY_BADGE.get(message.severity)
        prefix = f"<code>{badge}</code> " if badge and message.severity != "info" else ""
        parts.append(f"<h4>{prefix}{title_html}</h4>")
    elif safe_url:
        esc_url = html.escape(safe_url, quote=True)
        parts.append(f'<p><a href="{esc_url}">{esc_url}</a></p>')

    if message.description and message.description.strip():
        desc_html = render_html(message.description.strip()).strip()
        if desc_html:
            parts.append(desc_html)

    if message.fields:
        rows: list[str] = []
        for fld in message.fields:
            name = fld.name.strip("\u200b ").strip()
            val_html = render_html(fld.value.strip()).strip()
            if name or val_html:
                rows.append(
                    f"<tr><td><strong>{html.escape(name)}</strong></td>"
                    f"<td>{val_html}</td></tr>"
                )
        if rows:
            parts.append(f"<table><tbody>{''.join(rows)}</tbody></table>")

    for media in message.media:
        media_url = _safe_http_url(media.url)
        if media_url:
            label = html.escape((media.alt_text or media.kind or "Attachment").strip())
            esc_url = html.escape(media_url, quote=True)
            parts.append(f'<p><a href="{esc_url}">{label}</a></p>')

    if message.tags:
        tags_html = " ".join(
            f"<code>#{html.escape(t.strip())}</code>" for t in message.tags if t.strip()
        )
        if tags_html:
            parts.append(f"<p>{tags_html}</p>")

    if message.footer and message.footer.strip():
        parts.append(f"<p><em>{html.escape(message.footer.strip())}</em></p>")

    joined = "\n".join(parts) or "<p>ED-Bridge notification</p>"
    return joined[:_MAX_HTML_CHARS]


def build_matrix_content(
    message: OutboundMessage,
    *,
    msgtype: str = "m.notice",
) -> dict[str, Any]:
    """Build a Matrix ``m.room.message`` event content object."""
    resolved_type = msgtype if msgtype in _VALID_MSGTYPES else "m.notice"
    return {
        "msgtype": resolved_type,
        "body": _build_plain_body(message),
        "format": "org.matrix.custom.html",
        "formatted_body": _build_html_body(message),
    }


def build_matrix_replace_payload(
    message: OutboundMessage,
    *,
    replaces_event_id: str,
    msgtype: str = "m.notice",
) -> dict[str, Any]:
    """Build a Matrix ``m.replace`` live-edit event targeting ``replaces_event_id``."""
    content = build_matrix_content(message, msgtype=msgtype)
    return {
        "msgtype": content["msgtype"],
        "body": f"* {content['body']}"[:_MAX_BODY_CHARS],
        "format": "org.matrix.custom.html",
        "formatted_body": f"* {content['formatted_body']}"[:_MAX_HTML_CHARS],
        "m.new_content": content,
        "m.relates_to": {
            "rel_type": "m.replace",
            "event_id": replaces_event_id,
        },
    }


class MatrixRoomSink(EventSink):
    """Posts and live-edits messages in a Matrix room via the Client-Server API."""

    def __init__(self, ctx: PluginContext, session: aiohttp.ClientSession) -> None:
        self._ctx = ctx
        self._session = session

    def _resolve_homeserver(self, settings: dict[str, Any]) -> str:
        raw = str(
            settings.get("homeserver_url")
            or self._ctx.settings.get("homeserver_url")
            or ""
        ).strip()
        return raw.rstrip("/")

    def _resolve_token(self, settings: dict[str, Any]) -> str:
        tok = str(settings.get("access_token") or "").strip()
        if not tok:
            tok = str(self._ctx.settings.get("access_token") or "").strip()
        return tok

    def _resolve_msgtype(self, settings: dict[str, Any]) -> str:
        raw = str(
            settings.get("msgtype")
            or self._ctx.settings.get("msgtype")
            or "m.notice"
        ).strip()
        return raw if raw in _VALID_MSGTYPES else "m.notice"

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        _ = events
        homeserver = _safe_base_url(self._resolve_homeserver(settings))
        if homeserver is None:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="Matrix homeserver_url must be a valid http(s) base URL",
                operation="create",
            )
        room_id = _validate_room_id(settings.get("room_id"))
        if room_id is None:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="Matrix room_id is required and must start with '!'",
                operation="create",
            )
        access_token = self._resolve_token(settings)
        if not access_token:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="Matrix access_token is required (set on destination or matrix_sink plugin)",
                operation="create",
            )

        msgtype = self._resolve_msgtype(settings)
        raw_retries = settings.get("max_retries", 2)
        try:
            parsed_retries = int(str(raw_retries).strip()) if raw_retries not in (None, "") else 2
        except (TypeError, ValueError):
            parsed_retries = 2
        max_retries = max(1, min(5, parsed_retries))
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }
        encoded_room = quote(room_id, safe="")

        existing_id: str | None = None
        if message.post_mode == "update_or_create" and message.update_key:
            existing_id = await self._ctx.state.get_posted_message(
                destination_id, message.update_key
            )

        if existing_id:
            edit_payload = build_matrix_replace_payload(
                message, replaces_event_id=existing_id, msgtype=msgtype
            )
            edit_txn = uuid4().hex
            edit_url = (
                f"{homeserver}/_matrix/client/v3/rooms/{encoded_room}"
                f"/send/m.room.message/{edit_txn}"
            )
            status, body, retry_after = await self._put_event(
                edit_url, edit_payload, headers, max_retries
            )
            if 200 <= status < 300:
                # Per Matrix spec, subsequent m.replace events MUST keep referencing
                # the original event_id, not the replacement event's ID.
                return DeliveryReceipt(
                    destination_id=destination_id,
                    success=True,
                    external_message_id=existing_id,
                    updated=True,
                    disposition="accepted",
                    operation="edit",
                )
            if _is_event_not_found(status, body) and message.update_key:
                # Original event or room reference is gone; clear the cached mapping
                # durably BEFORE falling back to create.
                try:
                    await self._ctx.state.delete_posted_message(
                        destination_id, message.update_key
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed deleting stale Matrix posted_message entry before fallback "
                        "create (destination=%s, update_key=%s)",
                        destination_id,
                        message.update_key,
                        exc_info=True,
                    )
                    return DeliveryReceipt(
                        destination_id=destination_id,
                        success=False,
                        error=(
                            "Matrix m.replace returned not found and clearing stale event ID "
                            f"failed: {exc}"
                        ),
                        operation="edit",
                    )
            else:
                return DeliveryReceipt(
                    destination_id=destination_id,
                    success=False,
                    error=f"Matrix m.replace failed (HTTP {status}): {body}",
                    retry_after_seconds=retry_after,
                    operation="edit",
                )

        create_payload = build_matrix_content(message, msgtype=msgtype)
        idem = str(message.idempotency_key or "").strip()
        if idem:
            create_txn = hashlib.sha256(f"{destination_id}:{idem}".encode()).hexdigest()[:32]
        else:
            create_txn = uuid4().hex
        create_url = (
            f"{homeserver}/_matrix/client/v3/rooms/{encoded_room}"
            f"/send/m.room.message/{create_txn}"
        )
        status, body, retry_after = await self._put_event(
            create_url, create_payload, headers, max_retries
        )
        if 200 <= status < 300:
            event_id = _extract_event_id(body)
            if event_id and message.post_mode == "update_or_create" and message.update_key:
                try:
                    await self._ctx.state.set_posted_message(
                        destination_id, message.update_key, event_id
                    )
                except Exception:
                    logger.warning(
                        "Matrix create accepted (event_id=%s) but local event-ID "
                        "persistence failed (destination=%s, update_key=%s)",
                        event_id,
                        destination_id,
                        message.update_key,
                        exc_info=True,
                    )
            return DeliveryReceipt(
                destination_id=destination_id,
                success=True,
                external_message_id=event_id,
                updated=False,
                disposition="accepted",
                operation="create",
            )
        if status == 0 and isinstance(body, dict) and body.get("_ambiguous"):
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=f"Matrix send outcome unknown (connection interrupted): {body}",
                disposition="uncertain",
                operation="create",
            )
        return DeliveryReceipt(
            destination_id=destination_id,
            success=False,
            error=f"Matrix send failed (HTTP {status}): {body}",
            retry_after_seconds=retry_after,
            operation="create",
        )

    async def _put_event(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        max_retries: int,
    ) -> tuple[int, Any, float | None]:
        """Send an idempotent Matrix ``PUT .../send/m.room.message/{txnId}`` request."""
        last_status = 0
        last_body: Any = None
        last_retry_after: float | None = None
        inline_slept = 0.0
        for attempt in range(max_retries):
            try:
                async with safe_request(
                    self._session,
                    "PUT",
                    url,
                    policy=self._ctx.network_policy,
                    allow_redirects=False,
                    json=payload,
                    headers=headers,
                ) as resp:
                    last_status = resp.status
                    if 200 <= resp.status < 300:
                        try:
                            last_body = await resp.json(content_type=None)
                        except Exception:
                            last_body = {}
                        return resp.status, last_body, None
                    try:
                        last_body = await resp.json(content_type=None)
                    except Exception:
                        try:
                            text = await resp.text()
                            last_body = text[:300]
                        except Exception:
                            last_body = ""
                    if resp.status == 429:
                        wait = _parse_retry_after(last_body, resp.headers) or 1.0
                        last_retry_after = wait
                        if (
                            inline_slept + wait <= _MAX_INLINE_RETRY_AFTER
                            and attempt < max_retries - 1
                        ):
                            await asyncio.sleep(wait)
                            inline_slept += wait
                            continue
                        return resp.status, last_body, wait
                    if resp.status >= 500 and attempt < max_retries - 1:
                        backoff = min(2.0 ** attempt, 4.0)
                        if inline_slept + backoff <= _MAX_INLINE_RETRY_AFTER:
                            await asyncio.sleep(backoff)
                            inline_slept += backoff
                            continue
                    return resp.status, last_body, None
            except (NetworkPolicyError, aiohttp.ClientConnectorError) as exc:
                return 0, str(exc), None
            except (TimeoutError, aiohttp.ClientError) as exc:
                if attempt < max_retries - 1:
                    backoff = min(1.0 * (attempt + 1), 3.0)
                    if inline_slept + backoff <= _MAX_INLINE_RETRY_AFTER:
                        await asyncio.sleep(backoff)
                        inline_slept += backoff
                        continue
                return 0, {"_ambiguous": True, "error": str(exc)}, None
            except Exception as exc:
                return 0, str(exc), None
        return last_status, last_body, last_retry_after

    async def query_format_spec(
        self, settings: dict[str, Any] | None = None
    ) -> DestinationFormatSpec | None:
        """Probe Matrix ``/_matrix/client/versions`` (and ``whoami`` if tokenized)."""
        cfg = settings or {}
        homeserver = _safe_base_url(self._resolve_homeserver(cfg))
        if homeserver is None:
            return None
        try:
            async with safe_request(
                self._session,
                "GET",
                f"{homeserver}/_matrix/client/versions",
                policy=self._ctx.network_policy,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status != 200:
                    return None
                versions_data = await resp.json(content_type=None)
        except Exception:
            return None
        if not isinstance(versions_data, dict) or not isinstance(
            versions_data.get("versions"), list
        ):
            return None

        user_id = ""
        token = self._resolve_token(cfg)
        if token:
            with contextlib.suppress(Exception):
                async with safe_request(
                    self._session,
                    "GET",
                    f"{homeserver}/_matrix/client/v3/account/whoami",
                    policy=self._ctx.network_policy,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    if resp.status == 200:
                        who = await resp.json(content_type=None)
                        if isinstance(who, dict):
                            user_id = str(who.get("user_id") or "").strip()

        label = f"Matrix Room ({user_id})" if user_id else "Matrix Room"
        versions = [str(v) for v in versions_data["versions"][-3:]]
        return DestinationFormatSpec(
            display_name=label,
            markup="commonmark",
            preview_style="embed",
            max_title_chars=256,
            max_body_chars=_MAX_BODY_CHARS,
            max_total_chars=_MAX_BODY_CHARS,
            recommended_body_chars=4000,
            max_fields=25,
            max_field_name_chars=256,
            max_field_value_chars=1024,
            max_footer_chars=512,
            supports_color=False,
            supports_inline_fields=False,
            supports_links=True,
            supports_media=True,
            max_media_items=5,
            supports_update=True,
            supports_tags=True,
            notes=(
                f"Verified Matrix homeserver ({homeserver}, API {', '.join(versions)}). "
                "Supports safe HTML formatting and in-place live edits via m.replace."
            ),
            source="queried",
        )


class MatrixPlugin(BridgePlugin):
    """Provides the ``matrix.room`` self-hosted Matrix destination sink."""

    plugin_id = "matrix_sink"
    version = "0.1.0"
    description = "Matrix room destination sink with HTML cards and m.replace live-edit updates"
    default_permissions = (Permission.STATE_READ, Permission.STATE_WRITE)
    manifest = PluginManifest(
        plugin_id="matrix_sink",
        name="Matrix Room Connector",
        version="0.1.0",
        description=(
            "Post formatted HTML + plain-text cards to any self-hosted or federated Matrix "
            "room (Conduit, Synapse, etc.) with in-place live edits via m.replace."
        ),
        author="ED-Bridge Contributors",
        license="MIT",
        homepage="https://matrix.org",
        tags=["destination", "chat", "matrix", "self_hosted", "live_edit"],
        group="chat_platforms",
        required_permissions=[Permission.STATE_READ, Permission.STATE_WRITE],
        provides=PluginProvides(sinks=["matrix.room"]),
        destination_formats={
            "matrix.room": DestinationFormatSpec(
                display_name="Matrix Room Message",
                markup="commonmark",
                preview_style="embed",
                max_title_chars=256,
                max_body_chars=_MAX_BODY_CHARS,
                max_total_chars=_MAX_BODY_CHARS,
                recommended_body_chars=4000,
                max_fields=25,
                max_field_name_chars=256,
                max_field_value_chars=1024,
                max_footer_chars=512,
                supports_color=False,
                supports_inline_fields=False,
                supports_links=True,
                supports_media=True,
                max_media_items=5,
                supports_update=True,
                supports_tags=True,
                notes=(
                    "Matrix Client-Server API sink supporting org.matrix.custom.html rich cards, "
                    "plain-text fallback, and live in-place updates via m.replace when update_key "
                    "is set."
                ),
            )
        },
    )

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._sink: MatrixRoomSink | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._session = create_safe_session(
            ctx.network_policy, timeout=aiohttp.ClientTimeout(total=15)
        )
        self._sink = MatrixRoomSink(ctx, self._session)

    def register(self, registry: PluginRegistry) -> None:
        if self._sink is not None:
            registry.register_sink("matrix.room", self._sink)

    async def stop(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def match_analyzed_target(self, probe: dict[str, Any]) -> dict[str, Any] | None:
        host = str(probe.get("host") or "").lower()
        origin = str(probe.get("origin") or "")
        body = str(probe.get("body_preview") or "").lower()
        if "matrix" not in host and "_matrix" not in body and "m_unrecognized" not in body:
            return None
        return {
            "kind": "destination",
            "type": "matrix.room",
            "label": "Matrix Homeserver Room",
            "confidence": "high" if "matrix" in host else "medium",
            "reason": "Detected Matrix homeserver endpoint.",
            "suggested_id": "matrix_room",
            "suggested_settings": {"homeserver_url": origin or "http://127.0.0.1:6167"},
        }

    def config_schemas(self) -> dict[str, Any]:
        return {
            "destinations": {
                "matrix.room": {
                    "type": "object",
                    "x-category": "chat",
                    "title": "Matrix Room (Self-Hosted / Federated)",
                    "description": (
                        "Send and live-edit (m.replace) rich HTML cards in a Matrix room. "
                        "Works with local Conduit/Synapse servers or federated homeservers."
                    ),
                    "required": ["homeserver_url", "room_id", "access_token"],
                    "properties": {
                        "homeserver_url": {
                            "type": "string",
                            "title": "Homeserver URL",
                            "default": "http://127.0.0.1:6167",
                        },
                        "room_id": {
                            "type": "string",
                            "title": "Room ID (e.g. !roomid:localhost)",
                        },
                        "access_token": {
                            "type": "string",
                            "title": "Access Token (Bearer)",
                            "format": "password",
                        },
                        "msgtype": {
                            "type": "string",
                            "title": "Matrix Message Type",
                            "enum": ["m.notice", "m.text"],
                            "default": "m.notice",
                        },
                        "max_retries": {
                            "type": "integer",
                            "title": "Inline Retry Attempts (1-5)",
                            "default": 2,
                        },
                    },
                }
            }
        }
