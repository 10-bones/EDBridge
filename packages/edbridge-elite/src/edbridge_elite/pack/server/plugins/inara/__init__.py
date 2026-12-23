"""Inara plugin (commander profiles, ranks, squadron, ship, community goals)."""

from __future__ import annotations

from typing import Any

import aiohttp

from edbridge.core.interfaces import BridgePlugin
from edbridge.core.manifest import (
    PluginManifest,
    PluginProvides,
    PluginRequires,
    PluginStudioConfig,
    StudioTemplatePreset,
)
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.schema import TypeDescriptor

from .client import DEFAULT_BASE_URL, InaraClient
from .enricher import InaraEnricher
from .poller import InaraPoller

SAMPLE_INARA_PROFILE: dict[str, Any] = {
    "userID": 1001,
    "userName": "Alice",
    "commanderName": "Alice",
    "ranks": {
        "combat": {"value": 7, "title": "Deadly", "progress": 42.0},
        "trade": {"value": 8, "title": "Elite", "progress": 100.0},
        "exploration": {"value": 6, "title": "Ranger", "progress": 18.0},
        "empire": {"value": 12, "title": "Duke", "progress": 25.0},
        "federation": {"value": 10, "title": "Post Commander", "progress": 60.0},
        "exobiologist": {"value": 4, "title": "Cataloguer", "progress": 50.0},
    },
    "squadron": {
        "squadronID": 42,
        "squadronName": "Frontier Hauling Corp",
        "squadronMembersCount": 24,
        "squadronMemberRank": "Squadron Officer",
        "inaraURL": "https://inara.cz/elite/squadron/42/",
    },
    "mainShip": {
        "shipType": "type9",
        "shipName": "Heavy Lifter",
        "shipIdent": "FHC-01",
        "shipRole": "Trader",
    },
    "preferredPowerName": "Felicia Winters",
    "preferredAllegianceName": "Independent",
    "preferredGameRole": "Trader",
    "avatarImageURL": "",
    "inaraURL": "https://inara.cz/elite/cmdr/1001/",
}


class InaraPlugin(BridgePlugin):
    """Integrates Inara API v1 for commander profiles, ranks, squadrons, and community goals."""

    plugin_id = "inara"
    version = "0.1.0"
    description = "Inara API integration (CMDR profiles, ranks, squadron, ship, community goals)"
    default_permissions = (Permission.STATE_READ, Permission.STATE_WRITE)
    manifest = PluginManifest(
        plugin_id="inara",
        name="Inara",
        version="0.1.0",
        description=(
            "Fetches and enriches events with Inara commander data "
            "(ranks, squadron, main ship, pledged power) and recent community goals."
        ),
        author="ED-Bridge Contributors",
        license="MIT",
        homepage="https://inara.cz/elite/inara-api/",
        tags=["source", "enricher", "elite-dangerous", "commander"],
        group="elite_dangerous",
        optional_permissions=[Permission.STATE_READ, Permission.STATE_WRITE],
        provides=PluginProvides(
            pollers=["inara.cmdr", "inara.community_goals"],
            providers=["inara"],
            types=["inara.commander.profile", "inara.community_goals.snapshot"],
        ),
        requires=PluginRequires(traits=["actor"]),
        studio=PluginStudioConfig(
            template_presets=[
                StudioTemplatePreset(
                    preset_id="inara_commander_dossier",
                    label="Commander Dossier (Inara + EDSM)",
                    description=(
                        "Combines Inara ranks/squadron/ship with EDSM system population, "
                        "allegiance, and traffic."
                    ),
                    template={
                        "name": "Commander Dossier",
                        "severity": "success",
                        "title": "CMDR {{context.inara.commanderName | default:Unknown}}",
                        "body": "\n".join(
                            [
                                "**Squadron:** {{context.inara.squadron.squadronName | "
                                "default:Independent}}",
                                "**Ship:** {{context.inara.mainShip.shipName | default:Unknown}} "
                                "(`{{context.inara.mainShip.shipType}}`)",
                                "**Power:** {{context.inara.preferredPowerName | "
                                "default:Unpledged}}",
                            ]
                        ),
                        "fields": [
                            {
                                "name": "Ranks",
                                "value": "\n".join(
                                    [
                                        "Combat: **{{context.inara.ranks.combat.title}}**",
                                        "Trade: **{{context.inara.ranks.trade.title}}**",
                                        "Explore: **{{context.inara.ranks.exploration.title}}**",
                                    ]
                                ),
                                "inline": True,
                            },
                            {
                                "name": "Current System (EDSM)",
                                "value": "\n".join(
                                    [
                                        "**{{context.edsm.name | default:Unknown}}** "
                                        "({{context.edsm.information.allegiance}})",
                                        "Pop: **{{context.edsm.information.population | "
                                        "compact}}**",
                                        "Traffic (24h): **{{context.edsm.traffic.day | number}}**",
                                    ]
                                ),
                                "inline": True,
                            },
                        ],
                        "footer": "ED-Bridge • Inara + EDSM",
                    },
                )
            ]
        ),
    )

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._session: aiohttp.ClientSession | None = None
        self.client: InaraClient | None = None
        self.poller: InaraPoller | None = None
        self.enricher: InaraEnricher | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        timeout = aiohttp.ClientTimeout(total=20)
        self._session = aiohttp.ClientSession(timeout=timeout)
        self.client = InaraClient(
            self._session,
            base_url=str(ctx.settings.get("base_url", DEFAULT_BASE_URL)),
            api_key=str(ctx.settings.get("api_key", "")),
            app_name=str(ctx.settings.get("app_name", "EDBridge")),
            app_version=self.version,
            commander_name=str(ctx.settings.get("commander_name", "")),
            cache_ttl_seconds=float(ctx.settings.get("cache_ttl_seconds", 300)),
        )
        self.poller = InaraPoller(ctx, self.client)
        self.enricher = InaraEnricher(self.client)

    def register(self, registry: PluginRegistry) -> None:
        if self.poller is not None:
            registry.register_poller("inara.cmdr", self.poller)
            registry.register_poller("inara.community_goals", self.poller)
        if self.enricher is not None:
            registry.register_provider("inara", self.enricher)
        registry.register_type(
            TypeDescriptor(
                type_id="inara.commander.profile",
                extends="core.record",
                plugin_id=self.plugin_id,
                description="Inara commander profile (ranks, squadron, ship, powerplay).",
                traits=["actor"],
                sample={
                    "event_type": "inara.commander.profile",
                    "source_id": "inara",
                    "traits": {"actor": {"id": "1001", "name": "Alice", "kind": "commander"}},
                    "data": SAMPLE_INARA_PROFILE,
                },
            )
        )
        registry.register_type(
            TypeDescriptor(
                type_id="inara.community_goals.snapshot",
                extends="core.record",
                plugin_id=self.plugin_id,
                description="Recent Elite Dangerous community goals from Inara.",
                traits=[],
                sample={
                    "event_type": "inara.community_goals.snapshot",
                    "source_id": "inara",
                    "traits": {},
                    "data": {
                        "count": 1,
                        "activeCount": 1,
                        "goals": [
                            {
                                "communitygoalGameID": 800,
                                "communitygoalName": "Support Colonisation Effort",
                                "starsystemName": "Sol",
                                "stationName": "Abraham Lincoln",
                                "tierReached": 3,
                                "tierMax": 8,
                                "contributorsNum": 1850,
                                "contributionsTotal": 4200000,
                                "isCompleted": False,
                            }
                        ],
                    },
                },
            )
        )

    async def stop(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def health_check(self) -> dict[str, Any]:
        if self.client is None:
            return {"ok": False, "error": "Not initialized"}
        if not self.client.api_key:
            return {"ok": True, "authenticated": False, "note": "No api_key configured"}
        try:
            prof = await self.client.get_commander_profile(self.client.commander_name)
            if prof is not None:
                return {"ok": True, "authenticated": True, "cmdr": prof.get("commanderName")}
            return {"ok": True, "authenticated": True, "note": "API key set (profile not found)"}
        except Exception as exc:
            return {"ok": False, "authenticated": False, "error": str(exc)}

    def config_schemas(self) -> dict[str, Any]:
        return {
            "plugin": {
                "type": "object",
                "properties": {
                    "api_key": {
                        "type": "string",
                        "title": "Inara API Key",
                        "format": "password",
                        "description": "Get your key from inara.cz/elite/cmdr-settings-api/",
                    },
                    "commander_name": {
                        "type": "string",
                        "title": "Default Commander Name",
                        "description": "Owner CMDR name (default when enriching or polling)",
                    },
                    "app_name": {
                        "type": "string",
                        "title": "App Name Header",
                        "default": "EDBridge",
                    },
                    "base_url": {
                        "type": "string",
                        "title": "API URL",
                        "default": DEFAULT_BASE_URL,
                    },
                    "cache_ttl_seconds": {
                        "type": "number",
                        "title": "Cache TTL (seconds)",
                        "default": 300,
                    },
                },
            },
            "targets": {
                "inara.cmdr": {
                    "type": "object",
                    "properties": {
                        "cmdr": {
                            "type": "string",
                            "title": "Commander Name (blank = default)",
                        }
                    },
                },
                "inara.community_goals": {
                    "type": "object",
                    "properties": {},
                },
            },
            "destinations": {},
        }

    async def handle_action(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.client is None:
            raise RuntimeError("Inara plugin not initialized")
        if action == "get_commander":
            cmdr = str(payload.get("cmdr") or payload.get("commanderName") or "").strip()
            prof = await self.client.get_commander_profile(cmdr, force=bool(payload.get("force")))
            return {"profile": prof}
        if action == "get_community_goals":
            goals = await self.client.get_community_goals(force=bool(payload.get("force")))
            return {"goals": goals}
        raise KeyError(f"Unknown action '{action}'")

    def default_targets(self) -> list[Any]:
        from edbridge.core.targets import Target

        if not (self.client and self.client.api_key):
            return []
        cmdr = self.client.commander_name
        return [
            Target(
                target_id="auto_inara_cmdr",
                plugin="inara.cmdr",
                settings={"cmdr": cmdr},
                metadata={"auto": True, "label": f"Inara Profile ({cmdr or 'API key owner'})"},
            ),
            Target(
                target_id="auto_inara_cg",
                plugin="inara.community_goals",
                settings={},
                metadata={"auto": True, "label": "Inara Community Goals"},
            ),
        ]

    def data_source_status(self) -> dict[str, Any]:
        if self.client and self.client.api_key:
            who = self.client.commander_name or "API key owner"
            return {
                "ready": True,
                "status": "ready",
                "summary": f"Connected ({who})",
                "detail": (
                    "Commander ranks, squadron, ship, power, and community goals (cached 5m)."
                ),
            }
        return {
            "ready": False,
            "status": "needs_config",
            "summary": "Needs API key",
            "detail": "Open Plugins → Inara to add your Inara API key.",
        }

    def bootstrap_config(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "permissions": [p.value for p in self.default_permissions],
            "settings": {
                "api_key": "${INARA_API_KEY:-}",
                "commander_name": "${ED_CMDR_NAME:-}",
                "cache_ttl_seconds": 300,
            },
        }

    def setup_contributions(self, answers: dict[str, Any]) -> dict[str, Any]:
        key = str(answers.get("inara_api_key") or "").strip()
        return {"env": {"INARA_API_KEY": key}} if key else {}

    def match_analyzed_target(self, probe: dict[str, Any]) -> dict[str, Any] | None:
        host = str(probe.get("host") or "").lower()
        if "inara.cz" not in host:
            return None
        return {
            "kind": "target",
            "type": "inara.cmdr",
            "label": "Inara Commander Profile",
            "confidence": "high",
            "reason": "Recognized Inara host (inara.cz). Configure your Inara API key in Plugins.",
            "suggested_id": "inara_cmdr",
            "suggested_settings": {"cmdr": "${ED_CMDR_NAME}"},
        }
