"""Elite Dangerous plugin (EDMC ingest, local journal fallback, session state, ticks)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import aiohttp

from edbridge.core.interfaces import BridgePlugin
from edbridge.core.manifest import (
    PluginManifest,
    PluginProvides,
    PluginStudioConfig,
    StudioSampleReplaySpec,
    StudioSetupField,
    StudioTargetAction,
    StudioTemplatePreset,
)
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.schema import TypeDescriptor

from .edmc_source import EdmcEventIngestor
from .journal import (
    EVENT_PRESETS,
    JournalPoller,
    JournalWatcher,
)
from .session import EdSessionEnricher, SessionStateTracker
from .status import detect_journal_dir
from .ticks import TickTracker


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
        group="elite_dangerous",
        required_permissions=[
            Permission.EVENT_PUBLISH,
            Permission.STATE_READ,
            Permission.STATE_WRITE,
        ],
        optional_permissions=[Permission.TIMER_SPAWN],
        provides=PluginProvides(
            ingestors=["elite_dangerous.edmc"],
            pollers=["elite_dangerous.journal"],
            providers=["ed_session"],
            types=[
                "ed.journal.ColonisationContribution",
                "ed.session.snapshot",
                "ed.status.changed",
                "ed.cargo.updated",
                "ed.journal.FSDJump",
                "ed.journal.Docked",
                "ed.journal.Scan",
                "ed.journal.MissionCompleted",
                "ed.journal.Bounty",
                "ed.journal.CarrierJump",
                "ed.tick.weekly",
            ],
        ),
        studio=PluginStudioConfig(
            setup_fields=[
                StudioSetupField(
                    key="cmdr_name",
                    label="Commander Name (optional)",
                    placeholder="e.g. Jameson",
                )
            ],
            post_setup_hint=(
                "If you use the EDMC companion plugin, copy this ingest token into "
                "File -> Settings -> EDBridge."
            ),
            target_actions=[
                StudioTargetAction(
                    target_type="elite_dangerous.journal",
                    action="detect_journal_dir",
                    label="Auto-detect ED Journal Folder",
                    apply_field="path",
                    response_key="path",
                    not_found_message=(
                        "Could not find Saved Games\\Frontier Developments\\Elite Dangerous"
                    ),
                )
            ],
            sample_replay=StudioSampleReplaySpec(
                action="replay_recent",
                label="Load Recent 15 Journal Events...",
                default_payload={"limit": 15},
            ),
            template_presets=[
                StudioTemplatePreset(
                    preset_id="ed_delivery_receipt",
                    label="Delivery Receipt",
                    description=(
                        "Compact event-driven receipt showing cargo delivered and total tonnage."
                    ),
                    template={
                        "name": "Delivery Receipt",
                        "severity": "success",
                        "title": "Delivery to {{location.name | default:Station}}",
                        "body": (
                            "**{{actor.name | default:CMDR}}** delivered "
                            "**{{sum(data.Contributions[].Amount) | number}}t** to "
                            "**{{location.parent_name}}**."
                        ),
                        "fields": [
                            {
                                "name": "Cargo",
                                "value": "{{inventory.items | top_list:8}}",
                                "inline": False,
                            }
                        ],
                        "footer": "ED-Bridge • Live Delivery",
                    },
                )
            ],
        ),
    )

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._session: aiohttp.ClientSession | None = None
        self.sessions = SessionStateTracker()
        self.journal: JournalWatcher | None = None
        self.journal_poller: JournalPoller | None = None
        self.session_enricher: EdSessionEnricher | None = None
        self.edmc: EdmcEventIngestor | None = None
        self.ticks: TickTracker | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        self.journal = JournalWatcher(ctx, self.sessions)
        self.journal_poller = JournalPoller(self.journal, self.sessions)
        self.session_enricher = EdSessionEnricher(self.sessions)
        self.edmc = EdmcEventIngestor(ctx, self.sessions)
        self.ticks = TickTracker(ctx, self._session)

    def register(self, registry: PluginRegistry) -> None:
        if self.edmc is not None:
            registry.register_ingestor("elite_dangerous.edmc", self.edmc)
        if self.journal_poller is not None:
            registry.register_poller("elite_dangerous.journal", self.journal_poller)
        if self.session_enricher is not None:
            registry.register_provider("ed_session", self.session_enricher)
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
                type_id="ed.session.snapshot",
                extends="core.record",
                plugin_id=self.plugin_id,
                description="Live local Commander session state (ship, cargo, status, missions).",
                traits=["actor", "location"],
                sample={
                    "event_type": "ed.session.snapshot",
                    "source_id": "elite_dangerous.journal",
                    "traits": {
                        "actor": {"name": "CMDR Example", "kind": "commander"},
                        "location": {"name": "Abraham Lincoln", "parent_name": "Sol"},
                    },
                    "data": {
                        "Commander": "CMDR Example",
                        "SystemName": "Sol",
                        "StationName": "Abraham Lincoln",
                        "Ship": "Type9",
                        "ShipName": "Heavy Lifter",
                        "ShipIdent": "FHC-01",
                        "Credits": 1850000000,
                        "CargoCapacity": 720,
                        "CargoCount": 500,
                        "Cargo": [{"name": "steel", "label": "Steel", "count": 500, "stolen": 0}],
                        "NavDestination": "Alpha Centauri",
                        "NavJumpsRemaining": 2,
                        "Online": True,
                        "Status": {
                            "flags": {"docked": True, "shields_up": True, "supercruise": False},
                            "fuel": {"FuelMain": 32.0, "FuelReservoir": 0.6},
                            "legalState": "Clean",
                        },
                    },
                },
            )
        )
        extra_samples: list[tuple[str, str, str, list[str], dict[str, Any]]] = [
            (
                "ed.status.changed",
                "core.record",
                "Meaningful Status.json flag transition (docked, supercruise, interdicted, etc.).",
                ["actor", "location"],
                {"flags": {"docked": False, "supercruise": True}, "legalState": "Clean"},
            ),
            (
                "ed.cargo.updated",
                "core.record",
                "Updated live cargo hold from Cargo.json.",
                ["actor", "inventory"],
                {"Vessel": "Ship", "Count": 500, "Inventory": [{"Name": "steel", "Count": 500}]},
            ),
            (
                "ed.journal.FSDJump",
                "core.activity",
                "Commander jumped to a new star system.",
                ["actor", "location", "status"],
                {
                    "event": "FSDJump",
                    "StarSystem": "Alpha Centauri",
                    "JumpDist": 4.38,
                    "FuelUsed": 0.42,
                    "StarPos": [3.03, -0.09, 3.15],
                },
            ),
            (
                "ed.journal.Docked",
                "core.activity",
                "Commander docked at a station or Fleet Carrier.",
                ["actor", "location", "status"],
                {
                    "event": "Docked",
                    "StationName": "Hutton Orbital",
                    "StationType": "Outpost",
                    "StarSystem": "Alpha Centauri",
                },
            ),
            (
                "ed.journal.Scan",
                "core.activity",
                "Detailed scan of a star, planet, or moon.",
                ["actor", "location"],
                {
                    "event": "Scan",
                    "BodyName": "Sol 3",
                    "PlanetClass": "Earthlike body",
                    "TerraformState": "",
                    "Landable": False,
                    "WasDiscovered": True,
                },
            ),
            (
                "ed.journal.MissionCompleted",
                "core.activity",
                "Commander completed a mission and collected reward.",
                ["actor", "location"],
                {
                    "event": "MissionCompleted",
                    "Name": "Mission_Delivery",
                    "Faction": "Mother Gaia",
                    "Reward": 4500000,
                },
            ),
            (
                "ed.journal.Bounty",
                "core.activity",
                "Commander earned a bounty voucher for destroying a wanted ship.",
                ["actor", "location"],
                {
                    "event": "Bounty",
                    "Target": "ferdelance",
                    "VictimFaction": "Pirate Syndicate",
                    "TotalReward": 325000,
                },
            ),
            (
                "ed.journal.CarrierJump",
                "core.activity",
                "Fleet Carrier completed a hyperspace jump.",
                ["actor", "location"],
                {
                    "event": "CarrierJump",
                    "StationName": "X1Y-2Z3",
                    "StarSystem": "Colonia",
                    "Docked": True,
                },
            ),
        ]
        for tid, ext, desc, trs, sample_data in extra_samples:
            registry.register_type(
                TypeDescriptor(
                    type_id=tid,
                    extends=ext,
                    plugin_id=self.plugin_id,
                    description=desc,
                    traits=trs,
                    sample={
                        "event_type": tid,
                        "source_id": "elite_dangerous.journal",
                        "traits": {
                            "actor": {"name": "CMDR Example", "kind": "commander"},
                            "location": {"name": "Sol", "parent_name": "Sol"},
                        },
                        "data": sample_data,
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
                sample={
                    "event_type": "ed.tick.weekly",
                    "source_id": "elite_dangerous.ticks",
                    "traits": {
                        "tick": {
                            "kind": "weekly_maintenance",
                            "period": "weekly",
                            "occurred_at": "2026-12-17T07:00:00Z",
                            "next_at": "2026-12-24T07:00:00Z",
                        }
                    },
                    "data": {
                        "kind": "weekly_maintenance",
                        "period": "weekly",
                        "occurred_at": "2026-12-17T07:00:00Z",
                        "next_at": "2026-12-24T07:00:00Z",
                    },
                },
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
                interval = float(target.settings.get("poll_interval_seconds", 0.5))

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
                    "title": "Local ED Journal Folder (Realtime)",
                    "description": (
                        "Watches Journal.*.log and companion files (Status.json, Cargo.json, "
                        "NavRoute.json, Market.json, etc.) directly — no EDDI or EDMC required."
                    ),
                    "required": ["path"],
                    "properties": {
                        "path": {
                            "type": "string",
                            "title": "Saved Games Journal Folder",
                            "default": detect_journal_dir() or "",
                        },
                        "poll_interval_seconds": {
                            "type": "number",
                            "title": "Watch Interval (seconds, default 0.5)",
                            "default": 0.5,
                        },
                        "start_at_end": {
                            "type": "boolean",
                            "title": "Start at End of Latest Log (seed state only)",
                            "default": True,
                        },
                        "watch_companions": {
                            "type": "boolean",
                            "title": "Watch Companion JSON (Status, Cargo, NavRoute, Market)",
                            "default": True,
                        },
                        "emit_all_events": {
                            "type": "boolean",
                            "title": "Emit ALL Journal Events (ignore presets)",
                            "default": False,
                        },
                        "event_presets": {
                            "type": "array",
                            "title": (
                                "Event Presets (colonisation, travel, docking_market, combat, "
                                "exploration, missions, carrier, odyssey, ship_engineering)"
                            ),
                            "items": {"type": "string"},
                            "default": ["colonisation", "travel", "docking_market"],
                        },
                        "events": {
                            "type": "array",
                            "title": "Extra Allowlisted Event Names (optional)",
                            "items": {"type": "string"},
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

    async def handle_action(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == "detect_journal_dir":
            return {"path": detect_journal_dir()}
        if action == "list_event_presets":
            return {"presets": EVENT_PRESETS}
        if action == "replay_recent":
            if self.journal is None:
                raise RuntimeError("Journal watcher not initialized")
            raw_path = str(payload.get("path") or "").strip()
            tid = str(payload.get("target_id") or "").strip()
            if not raw_path and tid and self._ctx and self._ctx.targets:
                t = self._ctx.targets.get(tid)
                if t is not None:
                    raw_path = str(t.settings.get("path") or "").strip()
            if not raw_path:
                raw_path = detect_journal_dir() or ""
            if not raw_path:
                return {"events": [], "error": "No journal folder found"}
            limit = int(payload.get("limit") or 20)
            events = await self.journal.replay_recent(
                Path(raw_path), target_id=tid or "replay", limit=limit
            )
            return {
                "path": raw_path,
                "count": len(events),
                "events": [e.model_dump(mode="json") for e in events],
            }
        raise KeyError(f"Unknown action '{action}'")

    def default_targets(self) -> list[Any]:
        from edbridge.core.targets import Target

        detected = detect_journal_dir()
        if not detected:
            return []
        return [
            Target(
                target_id="auto_ed_journal",
                plugin="elite_dangerous.journal",
                settings={
                    "path": detected,
                    "poll_interval_seconds": 0.5,
                    "start_at_end": True,
                    "watch_companions": True,
                },
                metadata={"auto": True, "label": "Local ED Journal (auto-detected)"},
            )
        ]

    def _format_data_source_status(
        self, snap: dict[str, Any] | None, *, include_local_detection: bool = True
    ) -> dict[str, Any]:
        detected = detect_journal_dir() if include_local_detection else None
        if snap and snap.get("Commander"):
            cmdr = snap["Commander"]
            sys_name = snap.get("SystemName") or "Unknown system"
            ship = snap.get("Ship") or ""
            return {
                "ready": True,
                "status": "active" if snap.get("Online") else "ready",
                "summary": f"CMDR {cmdr} • {sys_name}" + (f" • {ship}" if ship else ""),
                "detail": (
                    f"Watching local journal & companion files (Status, Cargo, NavRoute, Market). "
                    f"Folder: {detected or 'custom'}"
                ),
            }
        if detected:
            return {
                "ready": True,
                "status": "ready",
                "summary": "Journal folder detected",
                "detail": (
                    f"Auto-watching {detected} (Status, Cargo, NavRoute, Market JSON)."
                ),
            }
        return {
            "ready": False,
            "status": "unavailable",
            "summary": "No active session on authorized sources"
            if not include_local_detection
            else "Journal folder not found",
            "detail": (
                "No live Elite Dangerous session has been observed for your authorized sources."
                if not include_local_detection
                else "Add a custom Local ED Journal Folder watch below, or use EDMC remote ingest."
            ),
        }

    def data_source_status(self) -> dict[str, Any]:
        return self._format_data_source_status(
            self.sessions.find_snapshot(), include_local_detection=True
        )

    def data_source_status_for_targets(self, allowed_targets: set[str]) -> dict[str, Any]:
        snap = self.sessions.find_snapshot_for_targets(allowed_targets)
        return self._format_data_source_status(snap, include_local_detection=False)

    def active_context(self) -> dict[str, Any] | None:
        return self.sessions.find_snapshot()

    def active_context_for_targets(self, allowed_targets: set[str]) -> dict[str, Any] | None:
        return self.sessions.find_snapshot_for_targets(allowed_targets)

    def bootstrap_config(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "permissions": [p.value for p in self.default_permissions],
            "settings": {"weekly_tick_cron": "0 7 * * 4", "bgs_tick_poll_seconds": 900},
        }

    def setup_contributions(self, answers: dict[str, Any]) -> dict[str, Any]:
        cmdr = str(answers.get("cmdr_name") or "").strip()
        if not cmdr:
            return {}
        ingest_token = str(answers.get("ingest_token") or "").strip()
        return {
            "env": {
                "ED_CMDR_NAME": cmdr,
                **({"EDBRIDGE_INGEST_TOKEN": ingest_token} if ingest_token else {}),
            },
            "targets": {
                "my_edmc": {
                    "plugin": "elite_dangerous.edmc",
                    "enabled": True,
                    "settings": {
                        "cmdr": "${ED_CMDR_NAME}",
                        "ingest_token": "${EDBRIDGE_INGEST_TOKEN}",
                        "events": [
                            "ColonisationContribution",
                            "ColonisationConstructionDepot",
                            "Docked",
                            "FSDJump",
                        ],
                    },
                }
            },
        }
