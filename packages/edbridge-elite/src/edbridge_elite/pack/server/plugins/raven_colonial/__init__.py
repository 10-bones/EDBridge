"""Raven Colonial plugin (poller, context enricher, formatters, opt-in recorder)."""

from __future__ import annotations

from typing import Any

import aiohttp

from edbridge.core.interfaces import BridgePlugin
from edbridge.core.manifest import (
    DestinationFormatSpec,
    PluginManifest,
    PluginProvides,
    PluginRequires,
    PluginStudioConfig,
    StudioSetupField,
    StudioTabSpec,
    StudioTemplatePreset,
)
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.schema import TypeDescriptor

from .client import DEFAULT_BASE_URL, RavenColonialClient
from .enricher import RavenColonialEnricher
from .formatters import (
    DeliveryFormatter,
    DigestFormatter,
    PassthroughFormatter,
    StatusFormatter,
)
from .models import FindMarketsOptions
from .poller import RavenColonialPoller, build_shopping_list
from .recorder import RavenColonialRecorderSink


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
    manifest = PluginManifest(
        plugin_id="raven_colonial",
        name="Raven Colonial",
        version="0.1.0",
        description=(
            "Batch-polls colonisation projects, enriches ED deliveries, and formats reports."
        ),
        author="ED-Bridge Contributors",
        license="MIT",
        tags=["source", "enricher", "formatter", "elite-dangerous", "colonisation"],
        group="elite_dangerous",
        required_permissions=[Permission.STATE_READ, Permission.STATE_WRITE],
        optional_permissions=[Permission.TIMER_SPAWN, Permission.EVENT_PUBLISH],
        provides=PluginProvides(
            pollers=[
                "raven_colonial.project",
                "raven_colonial.system",
                "raven_colonial.cmdr",
                "raven_colonial.chain",
                "raven_colonial.fc",
            ],
            providers=["raven_colonial"],
            formatters=[
                "raven_colonial.delivery",
                "raven_colonial.status",
                "raven_colonial.digest",
                "raven_colonial.raw",
            ],
            sinks=["raven_colonial.recorder"],
            mutation_sinks=["raven_colonial.recorder"],
            types=[
                "ravencolonial.project.updated",
                "ravencolonial.project.completed",
                "ravencolonial.project.snapshot",
            ],
        ),
        requires=PluginRequires(traits=["location", "progress", "inventory"]),
        destination_formats={
            "raven_colonial.recorder": DestinationFormatSpec(
                display_name="Raven Colonial API Recorder",
                markup="json",
                preview_style="json",
                max_fields=0,
                supports_links=False,
                notes=(
                    "Structured machine-to-machine API write-back recorder "
                    "(not a human post channel)."
                ),
            )
        },
        studio=PluginStudioConfig(
            tabs=[
                StudioTabSpec(
                    tab_id="builds",
                    label="Builds & Markets",
                    icon="shopping-cart",
                    component="raven_colonial.builds",
                    description=(
                        "Live Raven Colonial progress, remaining materials, "
                        "Fleet Carrier stock, and closest selling markets."
                    ),
                )
            ],
            setup_fields=[
                StudioSetupField(
                    key="rc_api_key",
                    label="Raven Colonial API Key / rcc-key (optional)",
                    secret=True,
                    placeholder="From ravencolonial.com/user",
                )
            ],
            template_presets=[
                StudioTemplatePreset(
                    preset_id="rc_colonisation_build",
                    label="Colonisation Build + Shopping List",
                    description=(
                        "Progress bar, needed materials with closest market & stock badge, "
                        "top haulers, optional notes."
                    ),
                    template={
                        "name": "Colonisation Build Report",
                        "severity": "info",
                        "title": (
                            "{{data.project.buildName | default:Build}} — "
                            "{{data.project.systemName}}"
                        ),
                        "body": "\n".join(
                            [
                                "`{{progress.percent | progress_bar:16}}` "
                                "**{{progress.percent | percent}}**",
                                "Delivered **{{progress.current | number}}t** / "
                                "**{{progress.target | number}}t** "
                                "({{progress.remaining | number}}t left)",
                                "{{#if data.project.notes}}",
                                "",
                                "> {{data.project.notes}}",
                                "{{/if}}",
                            ]
                        ),
                        "fields": [
                            {
                                "name": "Top Needed Materials & Closest Markets",
                                "value": "\n".join(
                                    [
                                        "{{#each data.shoppingList | where:ready:false | "
                                        "sort_by:netNeeded:desc | limit:8}}",
                                        "- **{{commodity}}**: {{netNeeded | number}}t — "
                                        "{{closestMarket.stationName | default:No market}} "
                                        "({{closestMarket.distance | float:1}} LY) "
                                        "{{#if closestMarket.hasEnough}}✅{{else}}⚠️{{/if}}",
                                        "{{else}}",
                                        "All required materials are ready! 🎉",
                                        "{{/each}}",
                                    ]
                                ),
                                "inline": False,
                            },
                            {
                                "name": "Top Haulers",
                                "value": "\n".join(
                                    [
                                        "{{#each data.stats.cmdrs | sort_by:value:desc | limit:5}}",
                                        "{{index1}}. **{{key}}** — {{value | number}}t",
                                        "{{else}}",
                                        "No deliveries yet.",
                                        "{{/each}}",
                                    ]
                                ),
                                "inline": True,
                            },
                            {
                                "name": "Deliveries",
                                "value": (
                                    "**{{data.stats.totalDeliveries | number}}** trips\n"
                                    "Type: `{{data.project.buildType}}`"
                                ),
                                "inline": True,
                            },
                        ],
                        "footer": "ED-Bridge • Raven Colonial",
                    },
                )
            ],
        ),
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
        registry.register_formatter("raven_colonial.delivery", DeliveryFormatter())
        registry.register_formatter("raven_colonial.status", StatusFormatter())
        registry.register_formatter("raven_colonial.digest", DigestFormatter())
        registry.register_formatter("raven_colonial.raw", PassthroughFormatter())
        if self.recorder is not None:
            registry.register_sink("raven_colonial.recorder", self.recorder)
            registry.register_mutation_sink("raven_colonial.recorder", self.recorder)
        sample_project = {
            "event_type": "ravencolonial.project.updated",
            "source_id": "raven_colonial",
            "traits": {
                "location": {"name": "Starport Alpha", "parent_name": "Sol"},
                "progress": {
                    "label": "Starport Alpha",
                    "current": 7500,
                    "target": 10000,
                    "remaining": 2500,
                    "percent": 75.0,
                    "completed": False,
                    "unit": "t",
                },
                "inventory": {
                    "total": 2500,
                    "unit": "t",
                    "items": [
                        {"key": "steel", "label": "steel", "value": 1500, "unit": "t"},
                        {"key": "titanium", "label": "titanium", "value": 1000, "unit": "t"},
                    ],
                },
                "status": {"state": "active"},
            },
            "data": {
                "buildId": "demo-build-1",
                "deltaDelivered": 720,
                "project": {
                    "buildId": "demo-build-1",
                    "buildType": "coriolis",
                    "buildName": "Starport Alpha",
                    "systemName": "Sol",
                    "systemAddress": 10477373803,
                    "marketId": 3950001,
                    "sumNeed": 2500,
                    "maxNeed": 10000,
                    "complete": False,
                    "commodities": {"steel": 1500, "titanium": 1000, "liquidoxygen": 0},
                    "ready": ["liquidoxygen"],
                    "linkedFC": [{"name": "X1Y-2Z3", "displayName": "FC Hauler One"}],
                    "architectName": "CMDR Example",
                    "timeDue": "2026-12-24T07:00:00Z",
                    "notes": "Priority Coriolis build",
                },
                "stats": {
                    "buildId": "demo-build-1",
                    "totalCargo": 7500,
                    "totalDeliveries": 14,
                    "cmdrs": {"alice": 4200, "bob": 3300},
                },
                "shoppingList": [
                    {
                        "commodity": "steel",
                        "needed": 1500,
                        "inFC": 500,
                        "netNeeded": 1000,
                        "ready": False,
                        "closestMarket": {
                            "stationName": "Galileo",
                            "systemName": "Sol",
                            "distance": 0.0,
                            "distanceToArrival": 507.0,
                            "padSize": "large",
                            "surface": False,
                            "stock": 480356,
                            "hasEnough": True,
                        },
                    }
                ],
            },
        }
        for tid, desc in (
            ("ravencolonial.project.updated", "A Raven Colonial build changed."),
            ("ravencolonial.project.completed", "A Raven Colonial build was completed."),
            ("ravencolonial.project.snapshot", "On-demand snapshot of a Raven Colonial build."),
        ):
            registry.register_type(
                TypeDescriptor(
                    type_id=tid,
                    extends="core.progress",
                    plugin_id=self.plugin_id,
                    description=desc,
                    traits=["location", "progress", "inventory", "status"],
                    sample={**sample_project, "event_type": tid},
                )
            )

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

    def config_schemas(self) -> dict[str, Any]:
        return {
            "plugin": {
                "type": "object",
                "properties": {
                    "base_url": {
                        "type": "string",
                        "title": "API Base URL",
                        "default": DEFAULT_BASE_URL,
                    },
                    "api_key": {
                        "type": "string",
                        "title": "API Key (rcc-key)",
                        "format": "password",
                    },
                    "commander_name": {
                        "type": "string",
                        "title": "Default Commander Name (optional if API key set)",
                    },
                    "poll_interval_seconds": {
                        "type": "number",
                        "title": "Poll Interval (s)",
                        "default": 60,
                    },
                    "include_markets": {
                        "type": "boolean",
                        "title": "Fetch Closest Markets on Snapshot",
                        "default": True,
                    },
                    "market_ship_size": {
                        "type": "string",
                        "title": "Market Ship Size (large/medium/small)",
                        "default": "large",
                    },
                    "market_max_distance": {
                        "type": "integer",
                        "title": "Market Max Distance (LY)",
                        "default": 50,
                    },
                    "market_no_surface": {
                        "type": "boolean",
                        "title": "Exclude Surface Ports",
                        "default": False,
                    },
                    "market_no_fc": {
                        "type": "boolean",
                        "title": "Exclude Fleet Carriers",
                        "default": True,
                    },
                },
            },
            "targets": {
                "raven_colonial.project": {
                    "type": "object",
                    "required": ["build_id"],
                    "properties": {"build_id": {"type": "string", "title": "Build ID (GUID)"}},
                },
                "raven_colonial.system": {
                    "type": "object",
                    "properties": {
                        "system_name": {"type": "string", "title": "System Name"},
                        "system_address": {"type": "integer", "title": "System Address (ID64)"},
                    },
                },
                "raven_colonial.cmdr": {
                    "type": "object",
                    "required": ["cmdr"],
                    "properties": {"cmdr": {"type": "string", "title": "Commander Name"}},
                },
                "raven_colonial.chain": {
                    "type": "object",
                    "required": ["chain_id"],
                    "properties": {"chain_id": {"type": "string", "title": "Chain ID"}},
                },
                "raven_colonial.fc": {
                    "type": "object",
                    "required": ["market_id"],
                    "properties": {
                        "market_id": {"type": "integer", "title": "Fleet Carrier Market ID"}
                    },
                },
            },
            "destinations": {
                "raven_colonial.recorder": {
                    "type": "object",
                    "x-category": "automation",
                    "title": "Raven Colonial Recorder",
                    "description": "Leave disabled if using SrvSurvey or EDMC-Ravencolonial.",
                    "properties": {},
                }
            },
        }

    async def handle_action(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.client is None:
            raise RuntimeError("Raven Colonial plugin not initialized")
        if action == "find_markets":
            build_id = str(payload.get("buildId") or payload.get("build_id") or "").strip()
            opts = FindMarketsOptions.model_validate(payload.get("options", payload))
            if build_id:
                project = await self.client.get_project(build_id)
                found = await self.client.find_project_markets(build_id, opts)
                fc_cargo = await self.client.get_project_fc_cargo(build_id)
                shopping = build_shopping_list(project, found, fc_cargo) if project else []
                return {
                    "markets": found.model_dump(mode="json") if found else None,
                    "fcCargo": fc_cargo,
                    "shoppingList": shopping,
                }
            found = await self.client.find_markets(opts)
            return {"markets": found.model_dump(mode="json") if found else None}
        raise KeyError(f"Unknown action '{action}'")

    def default_targets(self) -> list[Any]:
        import os

        from edbridge.core.targets import Target

        cmdr = str(
            (self._ctx.settings if self._ctx else {}).get("commander_name")
            or os.environ.get("ED_CMDR_NAME", "")
        ).strip()
        has_key = bool(self.client and self.client.api_key)
        if not (has_key or cmdr):
            return []
        return [
            Target(
                target_id="auto_rc_builds",
                plugin="raven_colonial.cmdr",
                settings={"cmdr": cmdr},
                metadata={"auto": True, "label": f"My Builds ({cmdr or 'API key owner'})"},
            )
        ]

    def data_source_status(self) -> dict[str, Any]:
        import os

        cmdr = str(
            (self._ctx.settings if self._ctx else {}).get("commander_name")
            or os.environ.get("ED_CMDR_NAME", "")
        ).strip()
        has_key = bool(self.client and self.client.api_key)
        if has_key:
            return {
                "ready": True,
                "status": "ready",
                "summary": f"Connected ({cmdr or 'API key owner'})",
                "detail": (
                    "Active builds, Fleet Carrier cargo, and closest markets are ready."
                ),
            }
        if cmdr:
            return {
                "ready": True,
                "status": "ready",
                "summary": f"Public mode (CMDR {cmdr})",
                "detail": (
                    "Public builds available; add an rcc-key in Plugins for private builds."
                ),
            }
        return {
            "ready": False,
            "status": "needs_config",
            "summary": "Needs API key or CMDR name",
            "detail": "Open Plugins → Raven Colonial to add your rcc-key or Commander Name.",
        }

    def bootstrap_config(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "permissions": [p.value for p in self.default_permissions],
            "settings": {
                "base_url": DEFAULT_BASE_URL,
                "api_key": "${RAVEN_COLONIAL_API_KEY:-}",
                "poll_interval_seconds": 60,
            },
        }

    def setup_contributions(self, answers: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        rc_key = str(answers.get("rc_api_key") or "").strip()
        if rc_key:
            out.setdefault("env", {})["RAVEN_COLONIAL_API_KEY"] = rc_key
        cmdr = str(answers.get("cmdr_name") or "").strip()
        if cmdr:
            out["targets"] = {
                "my_builds": {
                    "plugin": "raven_colonial.cmdr",
                    "enabled": True,
                    "settings": {"cmdr": "${ED_CMDR_NAME}"},
                }
            }
        return out

    def match_analyzed_target(self, probe: dict[str, Any]) -> dict[str, Any] | None:
        host = str(probe.get("host") or "").lower()
        path = str(probe.get("path") or "")
        payload = probe.get("json")
        is_rc_host = "ravencolonial" in host
        is_rc_json = isinstance(payload, dict) and "buildId" in payload and "sumNeed" in payload
        if not (is_rc_host or is_rc_json):
            return None
        build_id = ""
        if isinstance(payload, dict) and payload.get("buildId"):
            build_id = str(payload["buildId"])
        else:
            parts = [p for p in path.split("/") if p]
            if len(parts) >= 2 and parts[-2].lower() in ("project", "build"):
                build_id = parts[-1]
        if build_id:
            return {
                "kind": "target",
                "type": "raven_colonial.project",
                "label": f"Raven Colonial Project ({build_id})",
                "confidence": "high",
                "reason": "Matched Raven Colonial project API endpoint / schema.",
                "suggested_id": f"rc_{build_id[:16]}",
                "suggested_settings": {"build_id": build_id},
            }
        return {
            "kind": "target",
            "type": "raven_colonial.cmdr",
            "label": "Raven Colonial CMDR Builds",
            "confidence": "high",
            "reason": "Matched Raven Colonial host; configure Commander Name or Build ID.",
            "suggested_id": "rc_builds",
            "suggested_settings": {"cmdr": "${ED_CMDR_NAME}"},
        }
