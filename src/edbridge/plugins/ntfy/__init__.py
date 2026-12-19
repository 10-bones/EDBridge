"""ntfy push notification plugin (free, open-source personal device push)."""

from __future__ import annotations

from typing import Any

import aiohttp

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import BridgePlugin, EventSink
from edbridge.core.manifest import PluginManifest, PluginProvides
from edbridge.core.markup import render_plain
from edbridge.core.permissions import PluginContext
from edbridge.core.registry import PluginRegistry

_SEV_PRIORITY = {"info": "3", "success": "3", "warning": "4", "error": "5"}


def _format_body(message: OutboundMessage) -> str:
    parts: list[str] = []
    if message.description:
        parts.append(render_plain(message.description))
    for fld in message.fields:
        val = render_plain(fld.value)
        if fld.name.strip("\u200b ") or val.strip("\u200b "):
            parts.append(f"{fld.name}: {val}" if fld.name.strip("\u200b ") else val)
    if message.footer:
        parts.append(f"— {message.footer}")
    return "\n\n".join(parts) or message.title


class NtfySink(EventSink):
    """Publishes notifications to an ntfy server/topic (e.g. https://ntfy.sh)."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        server = str(settings.get("server_url") or "https://ntfy.sh").rstrip("/")
        topic = str(settings.get("topic") or "").strip().lstrip("/")
        if not topic:
            return DeliveryReceipt(
                destination_id=destination_id, success=False, error="ntfy topic is required"
            )
        headers: dict[str, str] = {
            "Title": message.title[:250],
            "Priority": str(settings.get("priority") or _SEV_PRIORITY.get(message.severity, "3")),
        }
        token = str(settings.get("token") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if message.url:
            headers["Click"] = message.url
        tags = list(message.tags)
        extra_tags = str(settings.get("tags") or "").strip()
        if extra_tags:
            tags.extend(t.strip() for t in extra_tags.split(",") if t.strip())
        if tags:
            headers["Tags"] = ",".join(tags)
        if message.media:
            headers["Attach"] = message.media[0].url
            if message.media[0].alt_text:
                headers["Filename"] = message.media[0].alt_text[:100]

        body = _format_body(message)
        try:
            async with self._session.post(
                f"{server}/{topic}", data=body.encode("utf-8"), headers=headers
            ) as resp:
                if resp.status >= 400:
                    text = await resp.text()
                    return DeliveryReceipt(
                        destination_id=destination_id,
                        success=False,
                        error=f"ntfy HTTP {resp.status}: {text[:200]}",
                    )
                data = await resp.json(content_type=None)
                ext_id = str(data.get("id")) if isinstance(data, dict) and data.get("id") else None
                return DeliveryReceipt(
                    destination_id=destination_id, success=True, external_message_id=ext_id
                )
        except Exception as exc:
            return DeliveryReceipt(destination_id=destination_id, success=False, error=str(exc))


class NtfyPlugin(BridgePlugin):
    """Provides the ``ntfy.push`` personal-device push notification destination."""

    plugin_id = "ntfy"
    version = "0.1.0"
    description = "ntfy push notifications (Android, iOS, desktop; zero-signup via ntfy.sh)"
    manifest = PluginManifest(
        plugin_id="ntfy",
        name="ntfy Push",
        version="0.1.0",
        description=(
            "Send instant push notifications to Android, iOS, and desktop via ntfy.sh "
            "or a self-hosted ntfy server. Great for immediate personal-device testing."
        ),
        author="ED-Bridge Contributors",
        license="MIT",
        homepage="https://ntfy.sh",
        tags=["destination", "personal_device", "push", "mobile"],
        group="servers_personal",
        provides=PluginProvides(sinks=["ntfy.push"]),
    )

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._sink: NtfySink | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        self._sink = NtfySink(self._session)

    def register(self, registry: PluginRegistry) -> None:
        if self._sink is not None:
            registry.register_sink("ntfy.push", self._sink)

    async def stop(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def match_analyzed_target(self, probe: dict[str, Any]) -> dict[str, Any] | None:
        host = str(probe.get("host") or "").lower()
        path = str(probe.get("path") or "").strip("/")
        origin = str(probe.get("origin") or "https://ntfy.sh")
        if "ntfy.sh" not in host:
            return None
        topic = path.split("/")[0] if path else "edbridge-alerts"
        return {
            "kind": "destination",
            "type": "ntfy.push",
            "label": f"ntfy Push Topic ({topic})",
            "confidence": "high",
            "reason": "Recognized ntfy push notification topic URL.",
            "suggested_id": f"ntfy_{topic[:16]}",
            "suggested_settings": {"server_url": origin, "topic": topic},
        }

    def config_schemas(self) -> dict[str, Any]:
        return {
            "destinations": {
                "ntfy.push": {
                    "type": "object",
                    "x-category": "personal_device",
                    "title": "ntfy Push (Phone / Desktop)",
                    "description": (
                        "Open https://ntfy.sh/<your-secret-topic> in the ntfy app or browser "
                        "to test immediately — no account required."
                    ),
                    "required": ["topic"],
                    "properties": {
                        "topic": {
                            "type": "string",
                            "title": "Topic Name (use a hard-to-guess name on ntfy.sh)",
                        },
                        "server_url": {
                            "type": "string",
                            "title": "Server URL",
                            "default": "https://ntfy.sh",
                        },
                        "token": {
                            "type": "string",
                            "title": "Access Token (optional, for private topics)",
                            "format": "password",
                        },
                        "priority": {
                            "type": "string",
                            "title": "Priority (1=min, 3=default, 5=urgent)",
                            "default": "",
                        },
                        "tags": {
                            "type": "string",
                            "title": "Default Emoji Tags (comma-separated, e.g. rocket,bell)",
                        },
                    },
                }
            }
        }
