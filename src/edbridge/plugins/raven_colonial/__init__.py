"""Raven Colonial plugin (poller, context enricher, formatters, opt-in recorder)."""

from __future__ import annotations

from typing import Any

import aiohttp

from edbridge.core.interfaces import BridgePlugin
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.plugins.raven_colonial.client import DEFAULT_BASE_URL, RavenColonialClient
from edbridge.plugins.raven_colonial.enricher import RavenColonialEnricher
from edbridge.plugins.raven_colonial.formatters import (
    DeliveryFormatter,
    DigestFormatter,
    PassthroughFormatter,
    StatusFormatter,
)
from edbridge.plugins.raven_colonial.poller import RavenColonialPoller
from edbridge.plugins.raven_colonial.recorder import RavenColonialRecorderSink


class RavenColonialPlugin(BridgePlugin):
    """Integrates Raven Colonial as a batch poller, enricher, formatter, and optional recorder."""

    plugin_id = "raven_colonial"
    version = "0.1.0"
    description = "Raven Colonial API integration (projects, systems, cmdrs, chains, carriers)"
    default_permissions = (
        Permission.TIMER_SPAWN,
        Permission.EVENT_PUBLISH,
        Permission.STATE_READ,
        Permission.STATE_WRITE,
    )

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._session: aiohttp.ClientSession | None = None
        self.client: RavenColonialClient | None = None
        self.poller: RavenColonialPoller | None = None
        self.enricher: RavenColonialEnricher | None = None
        self.recorder: RavenColonialRecorderSink | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        timeout = aiohttp.ClientTimeout(total=20)
        self._session = aiohttp.ClientSession(timeout=timeout)
        self.client = RavenColonialClient(
            self._session,
            base_url=str(ctx.settings.get("base_url", DEFAULT_BASE_URL)),
            api_key=str(ctx.settings.get("api_key", "")),
            api_key_header=str(ctx.settings.get("api_key_header", "rcc-key")),
        )
        self.poller = RavenColonialPoller(ctx, self.client)
        self.enricher = RavenColonialEnricher(self.client)
        self.recorder = RavenColonialRecorderSink(self.client)

    def register(self, registry: PluginRegistry) -> None:
        if self.poller is not None:
            for ttype in (
                "raven_colonial.project",
                "raven_colonial.system",
                "raven_colonial.cmdr",
                "raven_colonial.chain",
                "raven_colonial.fc",
            ):
                registry.register_poller(ttype, self.poller)
        if self.enricher is not None:
            registry.register_provider("raven_colonial", self.enricher)
        registry.register_formatter("raven_colonial.delivery", DeliveryFormatter())  # type: ignore[arg-type]
        registry.register_formatter("raven_colonial.status", StatusFormatter())  # type: ignore[arg-type]
        registry.register_formatter("raven_colonial.digest", DigestFormatter())  # type: ignore[arg-type]
        registry.register_formatter("raven_colonial.raw", PassthroughFormatter())  # type: ignore[arg-type]
        if self.recorder is not None:
            registry.register_sink("raven_colonial.recorder", self.recorder)

    async def start(self) -> None:
        if self._ctx is None or self.poller is None:
            return
        interval = float(self._ctx.settings.get("poll_interval_seconds", 60))
        if interval > 0 and self._ctx.guard.has(Permission.TIMER_SPAWN):
            self._ctx.timers.spawn_interval(
                "raven_colonial_poll",
                interval,
                self.poller.poll_all_registered,
                metadata={"plugin": self.plugin_id},
            )

    async def stop(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def health_check(self) -> dict[str, Any]:
        if self.client is None:
            return {"ok": False, "error": "Not initialized"}
        if self.client.api_key:
            settings = await self.client.get_cmdr_settings()
            if settings is not None:
                return {"ok": True, "authenticated": True, "cmdr": settings.cmdr}
            return {"ok": False, "authenticated": False, "error": "Invalid rcc-key or unreachable"}
        return {"ok": True, "authenticated": False, "note": "No api_key configured (public only)"}
