"""Gotify self-hosted push notification plugin (ideal for local dev & homelab)."""

from __future__ import annotations

import math
from typing import Any
from urllib.parse import urlparse

import aiohttp

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import BridgePlugin, EventSink
from edbridge.core.manifest import DestinationFormatSpec, PluginManifest, PluginProvides
from edbridge.core.markup import render_plain
from edbridge.core.net import NetworkPolicyError, create_safe_session, safe_request
from edbridge.core.permissions import PluginContext
from edbridge.core.registry import PluginRegistry

_MAX_TITLE_CHARS = 256
_MAX_MESSAGE_CHARS = 16_000
_MAX_RETRY_AFTER_SECONDS = 86_400.0

_SEVERITY_PRIORITY = {
    "info": 4,
    "success": 4,
    "warning": 7,
    "error": 9,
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


def _parse_retry_after(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0:
        return None
    return min(val, _MAX_RETRY_AFTER_SECONDS)


def _format_plain_body(message: OutboundMessage) -> str:
    parts: list[str] = []
    if message.description and message.description.strip():
        parts.append(render_plain(message.description.strip()))
    for fld in message.fields:
        name = fld.name.strip("\u200b ").strip()
        val = render_plain(fld.value.strip())
        if name and val:
            parts.append(f"{name}: {val}")
        elif val:
            parts.append(val)
        elif name:
            parts.append(name)
    if message.tags:
        tag_str = " ".join(f"#{t.strip()}" for t in message.tags if t.strip())
        if tag_str:
            parts.append(tag_str)
    if message.footer and message.footer.strip():
        parts.append(f"— {message.footer.strip()}")
    return ("\n\n".join(parts) or message.title.strip() or "ED-Bridge notification")[
        :_MAX_MESSAGE_CHARS
    ]


def _resolve_priority(message: OutboundMessage, settings: dict[str, Any]) -> int:
    raw = settings.get("priority")
    if raw is not None and str(raw).strip() != "":
        try:
            return max(0, min(10, int(str(raw).strip())))
        except ValueError:
            pass
    return _SEVERITY_PRIORITY.get(message.severity, 4)


def _format_markdown_body(message: OutboundMessage) -> str:
    parts: list[str] = []
    if message.description and message.description.strip():
        parts.append(message.description.strip())
    for fld in message.fields:
        name = fld.name.strip("\u200b ").strip()
        val = fld.value.strip()
        if name or val:
            parts.append(f"**{name}:** {val}" if name else val)
    if message.tags:
        tag_str = " ".join(f"`{t.strip()}`" for t in message.tags if t.strip())
        if tag_str:
            parts.append(tag_str)
    if message.footer and message.footer.strip():
        parts.append(f"— {message.footer.strip()}")
    return ("\n\n".join(parts) or message.title.strip() or "ED-Bridge notification")[
        :_MAX_MESSAGE_CHARS
    ]


def build_gotify_payload(
    message: OutboundMessage,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert an ``OutboundMessage`` into a Gotify ``POST /message`` JSON payload."""
    cfg = settings or {}
    content_type = str(cfg.get("content_type") or "text/markdown").strip()
    if content_type not in ("text/markdown", "text/plain"):
        content_type = "text/markdown"

    title = (message.title.strip() or "ED-Bridge")[:_MAX_TITLE_CHARS]
    body = (
        _format_plain_body(message)
        if content_type == "text/plain"
        else _format_markdown_body(message)
    )
    extras: dict[str, Any] = {
        "client::display": {"contentType": content_type},
    }
    safe_url = _safe_http_url(message.url)
    if safe_url:
        extras["client::notification"] = {"click": {"url": safe_url}}
    for media in message.media:
        if media.kind == "image":
            img_url = _safe_http_url(media.url)
            if img_url:
                extras.setdefault("client::notification", {})["bigImageUrl"] = img_url
                break

    return {
        "title": title,
        "message": body,
        "priority": _resolve_priority(message, cfg),
        "extras": extras,
    }


class GotifySink(EventSink):
    """Publishes notifications to a Gotify server (localhost or self-hosted)."""

    def __init__(
        self, session: aiohttp.ClientSession, network_policy: Any = None
    ) -> None:
        self._session = session
        self._network_policy = network_policy

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        _ = events
        server = _safe_base_url(
            str(settings.get("server_url") or "http://127.0.0.1:8080")
        )
        if server is None:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="Gotify server_url must be a valid http(s) base URL",
                operation="create",
            )
        token = str(settings.get("app_token") or settings.get("token") or "").strip()
        if not token:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="Gotify app_token is required",
                operation="create",
            )

        payload = build_gotify_payload(message, settings)
        headers = {
            "Content-Type": "application/json",
            "X-Gotify-Key": token,
        }
        try:
            async with safe_request(
                self._session,
                "POST",
                f"{server}/message",
                policy=self._network_policy,
                allow_redirects=False,
                json=payload,
                headers=headers,
            ) as resp:
                if resp.status == 429:
                    retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                    text = await resp.text()
                    return DeliveryReceipt(
                        destination_id=destination_id,
                        success=False,
                        error=f"Gotify HTTP 429 rate limited: {text[:200]}",
                        retry_after_seconds=retry_after,
                        disposition="retry_queued",
                        operation="create",
                    )
                if resp.status >= 400:
                    text = await resp.text()
                    return DeliveryReceipt(
                        destination_id=destination_id,
                        success=False,
                        error=f"Gotify HTTP {resp.status}: {text[:200]}",
                        operation="create",
                    )
                ext_id: str | None = None
                try:
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict) and data.get("id") is not None:
                        ext_id = str(data["id"])
                except Exception:
                    ext_id = None
                return DeliveryReceipt(
                    destination_id=destination_id,
                    success=True,
                    external_message_id=ext_id,
                    disposition="accepted",
                    operation="create",
                )
        except (NetworkPolicyError, aiohttp.ClientConnectorError) as exc:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=str(exc),
                operation="create",
            )
        except (TimeoutError, aiohttp.ClientError) as exc:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=f"Gotify POST outcome unknown (connection interrupted): {exc}",
                disposition="uncertain",
                operation="create",
            )
        except Exception as exc:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=str(exc),
                operation="create",
            )

    async def query_format_spec(
        self, settings: dict[str, Any] | None = None
    ) -> DestinationFormatSpec | None:
        """Probe Gotify ``GET /version`` to confirm a reachable local/self-hosted server."""
        server = _safe_base_url(
            str((settings or {}).get("server_url") or "http://127.0.0.1:8080")
        )
        if server is None:
            return None
        try:
            async with safe_request(
                self._session,
                "GET",
                f"{server}/version",
                policy=self._network_policy,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
        except Exception:
            return None
        if not isinstance(data, dict) or "version" not in data:
            return None
        ver = str(data.get("version") or "").strip()
        return DestinationFormatSpec(
            display_name=f"Gotify Push v{ver}" if ver else "Gotify Push",
            markup="commonmark",
            preview_style="push",
            max_title_chars=_MAX_TITLE_CHARS,
            max_body_chars=_MAX_MESSAGE_CHARS,
            max_total_chars=_MAX_MESSAGE_CHARS,
            recommended_body_chars=600,
            max_fields=0,
            supports_color=False,
            supports_inline_fields=False,
            supports_links=True,
            supports_media=True,
            max_media_items=1,
            supports_update=False,
            supports_tags=True,
            notes=(
                f"Queried Gotify server ({server}): Markdown push notifications with "
                "click URLs, big images, and priority mapping (0–10)."
            ),
            source="queried",
        )


class GotifyPlugin(BridgePlugin):
    """Provides the ``gotify.push`` self-hosted/localhost push notification sink."""

    plugin_id = "gotify"
    version = "0.1.0"
    description = "Gotify self-hosted/localhost push notifications (zero cloud accounts)"
    manifest = PluginManifest(
        plugin_id="gotify",
        name="Gotify Push (Self-Hosted)",
        version="0.1.0",
        description=(
            "Send instant Markdown push notifications to a local or self-hosted Gotify server "
            "(web UI + Android app, zero external accounts). Great for local development."
        ),
        author="ED-Bridge Contributors",
        license="MIT",
        homepage="https://gotify.net",
        tags=["destination", "personal_device", "push", "self_hosted", "local"],
        group="servers_personal",
        provides=PluginProvides(sinks=["gotify.push"]),
        destination_formats={
            "gotify.push": DestinationFormatSpec(
                display_name="Gotify Push Notification",
                markup="commonmark",
                preview_style="push",
                max_title_chars=_MAX_TITLE_CHARS,
                max_body_chars=_MAX_MESSAGE_CHARS,
                max_total_chars=_MAX_MESSAGE_CHARS,
                recommended_body_chars=600,
                max_fields=0,
                supports_color=False,
                supports_inline_fields=False,
                supports_links=True,
                supports_media=True,
                max_media_items=1,
                supports_update=False,
                supports_tags=True,
                notes=(
                    "Self-hosted push server supporting Markdown, click URLs, bigImageUrl, "
                    "and priority 0–10 (mapped automatically from message severity when unset). "
                    "Card fields flatten into the notification body."
                ),
            )
        },
    )

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._sink: GotifySink | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._session = create_safe_session(
            ctx.network_policy, timeout=aiohttp.ClientTimeout(total=15)
        )
        self._sink = GotifySink(self._session, network_policy=ctx.network_policy)

    def register(self, registry: PluginRegistry) -> None:
        if self._sink is not None:
            registry.register_sink("gotify.push", self._sink)

    async def stop(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def match_analyzed_target(self, probe: dict[str, Any]) -> dict[str, Any] | None:
        host = str(probe.get("host") or "").lower()
        origin = str(probe.get("origin") or "http://127.0.0.1:8080")
        body = str(probe.get("body_preview") or "").lower()
        if "gotify" not in host and "gotify" not in body:
            return None
        return {
            "kind": "destination",
            "type": "gotify.push",
            "label": "Gotify Push Server",
            "confidence": "medium" if "gotify" not in host else "high",
            "reason": "Detected Gotify self-hosted push server.",
            "suggested_id": "gotify_local",
            "suggested_settings": {"server_url": origin},
        }

    def config_schemas(self) -> dict[str, Any]:
        return {
            "destinations": {
                "gotify.push": {
                    "type": "object",
                    "x-category": "personal_device",
                    "title": "Gotify Push (Local / Self-Hosted)",
                    "description": (
                        "Run locally with: docker run -p 127.0.0.1:8080:80 gotify/server "
                        "— then create an Application in the Gotify web UI and paste its token."
                    ),
                    "required": ["app_token"],
                    "properties": {
                        "server_url": {
                            "type": "string",
                            "title": "Server URL",
                            "default": "http://127.0.0.1:8080",
                        },
                        "app_token": {
                            "type": "string",
                            "title": "Application Token (X-Gotify-Key)",
                            "format": "password",
                        },
                        "priority": {
                            "type": "string",
                            "title": "Priority Override (0-10; blank = auto from severity)",
                            "default": "",
                        },
                        "content_type": {
                            "type": "string",
                            "title": "Content Type",
                            "enum": ["text/markdown", "text/plain"],
                            "default": "text/markdown",
                        },
                    },
                }
            }
        }
