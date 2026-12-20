"""Generic HTTP JSON Endpoint source plugin for player/custom API additions."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import aiohttp

from edbridge.core.events import InternalEvent, TriggerMode
from edbridge.core.interfaces import BridgePlugin, TargetPoller
from edbridge.core.manifest import PluginManifest, PluginProvides
from edbridge.core.net import safe_request
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.targets import Target


def _extract_path(payload: Any, dotted: str) -> Any:
    if not dotted.strip():
        return payload
    cur = payload
    for part in dotted.split("."):
        part = part.strip()
        if not part:
            continue
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return payload
    return cur


class HttpJsonPoller(TargetPoller):
    """Polls any user-configured HTTP/HTTPS JSON endpoint and emits InternalEvents."""

    def __init__(self, ctx: PluginContext, session: aiohttp.ClientSession) -> None:
        self._ctx = ctx
        self._session = session

    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        url = str(target.settings.get("url") or "").strip()
        if not url:
            return []
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "EDBridge-HttpJson/0.1",
        }
        token = str(target.settings.get("token") or "").strip()
        auth_header = str(target.settings.get("auth_header") or "Authorization").strip()
        if token:
            headers[auth_header] = (
                f"Bearer {token}"
                if auth_header.lower() == "authorization" and " " not in token
                else token
            )
        async with safe_request(
            self._session,
            "GET",
            url,
            policy=self._ctx.network_policy,
            headers=headers,
        ) as resp:
            resp.raise_for_status()
            payload = await resp.json(content_type=None)

        json_path = str(target.settings.get("json_path") or "").strip()
        extracted = _extract_path(payload, json_path)
        data = extracted if isinstance(extracted, dict) else {"items": extracted}
        sig = hashlib.sha256(
            json.dumps(data, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        state_key = f"http_json:{target.target_id}"
        prev = await self._ctx.state.get(state_key)
        await self._ctx.state.set(state_key, sig)
        if not force and prev == sig:
            return []

        ev_type = str(target.settings.get("event_type") or "custom.http.snapshot").strip()
        return [
            InternalEvent(
                event_type=ev_type,
                source_id="http_json.endpoint",
                target_id=target.target_id,
                trigger_mode=TriggerMode.TIMED,
                data=data,
                raw=payload if isinstance(payload, dict) else {"payload": payload},
                metadata={"url": url},
            )
        ]


class HttpJsonPlugin(BridgePlugin):
    """Provides the generic ``http_json.endpoint`` poller for custom REST JSON APIs."""

    plugin_id = "http_json"
    version = "0.1.0"
    description = "Generic HTTP JSON API source for player-added & custom endpoints"
    default_permissions = (
        Permission.TIMER_SPAWN,
        Permission.EVENT_PUBLISH,
        Permission.STATE_READ,
        Permission.STATE_WRITE,
    )
    manifest = PluginManifest(
        plugin_id="http_json",
        name="Custom HTTP JSON API",
        version="0.1.0",
        description=(
            "Polls any custom HTTP/HTTPS JSON endpoint (discovered via the Target API Analyzer "
            "or entered manually) and exposes all JSON fields to the Report Builder."
        ),
        author="ED-Bridge Contributors",
        license="MIT",
        tags=["source", "custom", "http", "json", "api"],
        group="custom_sources",
        optional_permissions=[
            Permission.TIMER_SPAWN,
            Permission.EVENT_PUBLISH,
            Permission.STATE_READ,
            Permission.STATE_WRITE,
        ],
        provides=PluginProvides(pollers=["http_json.endpoint"]),
    )

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._session: aiohttp.ClientSession | None = None
        self.poller: HttpJsonPoller | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        self.poller = HttpJsonPoller(ctx, self._session)

    def register(self, registry: PluginRegistry) -> None:
        if self.poller is not None:
            registry.register_poller("http_json.endpoint", self.poller)

    async def stop(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def config_schemas(self) -> dict[str, Any]:
        return {
            "targets": {
                "http_json.endpoint": {
                    "type": "object",
                    "title": "Custom HTTP JSON Endpoint",
                    "required": ["url"],
                    "properties": {
                        "url": {"type": "string", "title": "Endpoint URL"},
                        "event_type": {
                            "type": "string",
                            "title": "Event Type Name",
                            "default": "custom.http.snapshot",
                        },
                        "json_path": {
                            "type": "string",
                            "title": "Optional JSON Path (e.g. data.items)",
                        },
                        "auth_header": {
                            "type": "string",
                            "title": "Auth Header Name",
                            "default": "Authorization",
                        },
                        "token": {
                            "type": "string",
                            "title": "API Key / Bearer Token (optional)",
                            "format": "password",
                        },
                        "poll_interval_seconds": {
                            "type": "number",
                            "title": "Poll Interval (seconds, 0 = on-demand)",
                            "default": 300,
                        },
                    },
                }
            }
        }

    def bootstrap_config(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "permissions": [p.value for p in self.default_permissions],
            "settings": {},
        }
