"""Elite Dangerous plugin (EDMC ingest, local journal fallback, session state, ticks)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import aiohttp

from edbridge.core.interfaces import BridgePlugin
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.plugins.elite_dangerous.edmc_source import EdmcEventIngestor
from edbridge.plugins.elite_dangerous.journal import JournalWatcher
from edbridge.plugins.elite_dangerous.session import SessionStateTracker
from edbridge.plugins.elite_dangerous.ticks import TickTracker


class EliteDangerousPlugin(BridgePlugin):
    """Provides EDMC realtime ingest, local journal tailing, and galaxy tick tracking."""

    plugin_id = "elite_dangerous"
    version = "0.1.0"
    description = "Elite Dangerous EDMC ingestor, journal watcher, session state, and tick tracker"
    default_permissions = (
        Permission.TIMER_SPAWN,
        Permission.EVENT_PUBLISH,
        Permission.STATE_READ,
        Permission.STATE_WRITE,
    )

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._session: aiohttp.ClientSession | None = None
        self.sessions = SessionStateTracker()
        self.journal: JournalWatcher | None = None
        self.edmc: EdmcEventIngestor | None = None
        self.ticks: TickTracker | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        self.journal = JournalWatcher(ctx, self.sessions)
        self.edmc = EdmcEventIngestor(ctx, self.sessions)
        self.ticks = TickTracker(ctx, self._session)

    def register(self, registry: PluginRegistry) -> None:
        if self.edmc is not None:
            registry.register_ingestor("elite_dangerous.edmc", self.edmc)

    async def start(self) -> None:
        if self._ctx is None or self._ctx.targets is None:
            return
        if not self._ctx.guard.has(Permission.TIMER_SPAWN):
            return

        # Local journal watchers
        if self.journal is not None:
            for target in self._ctx.targets.find_by_plugin(
                "elite_dangerous.journal", enabled_only=True
            ):
                interval = float(target.settings.get("poll_interval_seconds", 2.0))

                async def _poll_j(t: Any = target) -> None:
                    assert self.journal is not None
                    await self.journal.poll_target(t)

                self._ctx.timers.spawn_interval(
                    f"journal:{target.target_id}",
                    interval,
                    _poll_j,
                    run_immediately=True,
                    metadata={"target_id": target.target_id},
                )

        # Galaxy tick trackers
        if self.ticks is not None:
            weekly_cron = str(self._ctx.settings.get("weekly_tick_cron", "0 7 * * 4"))
            bgs_interval = float(self._ctx.settings.get("bgs_tick_poll_seconds", 900))
            for target in self._ctx.targets.find_by_plugin(
                "elite_dangerous.ticks", enabled_only=True
            ):
                if target.settings.get("track_weekly", True):

                    async def _weekly(t: Any = target) -> None:
                        assert self.ticks is not None
                        await self.ticks.emit_weekly_tick(t)

                    self._ctx.timers.spawn_cron(
                        f"ed_weekly_tick:{target.target_id}",
                        weekly_cron,
                        _weekly,
                        tz_name="UTC",
                        metadata={"target_id": target.target_id, "tick": "weekly"},
                    )
                if target.settings.get("track_bgs", True) and bgs_interval > 0:

                    async def _bgs(t: Any = target) -> None:
                        assert self.ticks is not None
                        await self.ticks.check_bgs_tick(t)

                    self._ctx.timers.spawn_interval(
                        f"ed_bgs_tick:{target.target_id}",
                        bgs_interval,
                        _bgs,
                        run_immediately=False,
                        metadata={"target_id": target.target_id, "tick": "bgs"},
                    )

    async def stop(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def health_check(self) -> dict[str, Any]:
        if self._ctx is None or self._ctx.targets is None:
            return {"ok": False, "error": "Not initialized"}
        issues: list[str] = []
        for target in self._ctx.targets.find_by_plugin(
            "elite_dangerous.journal", enabled_only=True
        ):
            p = str(target.settings.get("path", "")).strip()
            if not p or not Path(p).is_dir():
                issues.append(f"Journal path missing for '{target.target_id}': {p}")
        return {"ok": len(issues) == 0, "issues": issues}
