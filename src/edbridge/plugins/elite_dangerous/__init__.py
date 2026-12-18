"""Elite Dangerous plugin (EDMC ingest, local journal fallback, session state, ticks)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import aiohttp

from edbridge.core.interfaces import BridgePlugin
from edbridge.core.manifest import PluginManifest, PluginProvides
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.schema import TypeDescriptor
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
    manifest = PluginManifest(
        plugin_id="elite_dangerous",
        name="Elite Dangerous",
        version="0.1.0",
        description="Realtime EDMC ingest, local journal tailing, session state, and galaxy ticks.",
        author="ED-Bridge Contributors",
        license="MIT",
        tags=["game", "source", "elite-dangerous", "edmc"],
        required_permissions=[
            Permission.EVENT_PUBLISH,
            Permission.STATE_READ,
            Permission.STATE_WRITE,
        ],
        optional_permissions=[Permission.TIMER_SPAWN],
        provides=PluginProvides(
            ingestors=["elite_dangerous.edmc"],
            types=["ed.journal.ColonisationContribution", "ed.tick.weekly"],
        ),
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
        registry.register_type(
            TypeDescriptor(
                type_id="ed.journal.ColonisationContribution",
                extends="core.activity",
                plugin_id=self.plugin_id,
                description="Commander delivered commodities to a colonisation construction site.",
                traits=["actor", "location", "inventory"],
                sample={
                    "event_type": "ed.journal.ColonisationContribution",
                    "source_id": "elite_dangerous.edmc",
                    "traits": {
                        "actor": {"id": "F123456", "name": "CMDR Example", "kind": "commander"},
                        "location": {"name": "Starport Alpha", "parent_name": "Sol"},
                        "inventory": {
                            "total": 720,
                            "unit": "t",
                            "items": [
                                {"key": "steel", "label": "Steel", "value": 720, "unit": "t"}
                            ],
                        },
                        "progress": {
                            "label": "Starport Alpha",
                            "current": 5000,
                            "target": 10000,
                            "remaining": 5000,
                            "percent": 50.0,
                            "completed": False,
                            "unit": "t",
                        },
                    },
                    "data": {
                        "timestamp": "2026-12-17T20:00:00Z",
                        "event": "ColonisationContribution",
                        "MarketID": 3950001,
                        "SystemAddress": 10477373803,
                        "Contributions": [
                            {"Name": "$steel_name;", "Name_Localised": "Steel", "Amount": 720},
                            {
                                "Name": "$titanium_name;",
                                "Name_Localised": "Titanium",
                                "Amount": 120,
                            },
                        ],
                    },
                    "context": {
                        "session": {
                            "Commander": "CMDR Example",
                            "FID": "F123456",
                            "SystemName": "Sol",
                            "SystemAddress": 10477373803,
                            "StationName": "Starport Alpha",
                            "MarketID": 3950001,
                            "Ship": "Type9",
                            "Online": True,
                        },
                        "raven_colonial": {
                            "project": {
                                "buildId": "demo-build-1",
                                "buildType": "coriolis",
                                "buildName": "Starport Alpha",
                                "systemName": "Sol",
                                "sumNeed": 5000,
                                "maxNeed": 10000,
                                "complete": False,
                                "commodities": {"steel": 3000, "titanium": 2000},
                                "architectName": "CMDR Example",
                                "timeDue": "2026-12-24T07:00:00Z",
                            },
                            "stats": {
                                "totalCargo": 5000,
                                "totalDeliveries": 8,
                                "cmdrs": {"alice": 3200, "bob": 1800},
                            },
                        },
                    },
                    "metadata": {"auto_record": False, "auto_post": True, "edmc_kind": "journal"},
                    "raw": {
                        "timestamp": "2026-12-17T20:00:00Z",
                        "event": "ColonisationContribution",
                        "MarketID": 3950001,
                        "Contributions": [
                            {"Name": "$steel_name;", "Name_Localised": "Steel", "Amount": 720}
                        ],
                    },
                },
            )
        )
        registry.register_type(
            TypeDescriptor(
                type_id="ed.tick.weekly",
                extends="core.tick",
                plugin_id=self.plugin_id,
                description="Weekly Elite Dangerous maintenance / colonisation / powerplay tick.",
                traits=["tick"],
            )
        )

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

    def config_schemas(self) -> dict[str, Any]:
        return {
            "plugin": {
                "type": "object",
                "properties": {
                    "weekly_tick_cron": {
                        "type": "string",
                        "title": "Weekly Tick Cron (UTC)",
                        "default": "0 7 * * 4",
                    },
                    "bgs_tick_poll_seconds": {
                        "type": "number",
                        "title": "BGS Tick Poll (s)",
                        "default": 900,
                    },
                },
            },
            "targets": {
                "elite_dangerous.edmc": {
                    "type": "object",
                    "required": ["ingest_token"],
                    "properties": {
                        "cmdr": {"type": "string", "title": "Commander Name"},
                        "ingest_token": {
                            "type": "string",
                            "title": "Ingest Token",
                            "format": "password",
                        },
                        "events": {
                            "type": "array",
                            "title": "Allowlisted Events",
                            "items": {"type": "string"},
                        },
                    },
                },
                "elite_dangerous.journal": {
                    "type": "object",
                    "required": ["path"],
                    "properties": {
                        "path": {"type": "string", "title": "Saved Games Journal Folder"},
                        "poll_interval_seconds": {
                            "type": "number",
                            "title": "Poll Interval (s)",
                            "default": 2,
                        },
                        "start_at_end": {
                            "type": "boolean",
                            "title": "Start at End of Latest Log",
                            "default": True,
                        },
                    },
                },
                "elite_dangerous.ticks": {
                    "type": "object",
                    "properties": {
                        "track_weekly": {
                            "type": "boolean",
                            "title": "Track Weekly Tick",
                            "default": True,
                        },
                        "track_bgs": {
                            "type": "boolean",
                            "title": "Track Daily BGS Tick",
                            "default": True,
                        },
                    },
                },
            },
        }
