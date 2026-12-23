"""EDSM plugin (galactic system data, factions, stations, traffic, optional CMDR stats)."""

from __future__ import annotations

from typing import Any

import aiohttp

from edbridge.core.interfaces import BridgePlugin
from edbridge.core.manifest import PluginManifest, PluginProvides, PluginRequires
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.schema import TypeDescriptor

from .client import DEFAULT_BASE_URL, EdsmClient
from .enricher import EdsmEnricher
from .poller import EdsmPoller

SAMPLE_EDSM_SYSTEM: dict[str, Any] = {
    "id": 27,
    "id64": 10477373803,
    "name": "Sol",
    "coords": {"x": 0.0, "y": 0.0, "z": 0.0},
    "coordsLocked": True,
    "requirePermit": True,
    "permitName": "Sol",
    "information": {
        "allegiance": "Federation",
        "government": "Democracy",
        "faction": "Mother Gaia",
        "factionState": "Boom",
        "population": 22780871769,
        "security": "High",
        "economy": "Service",
        "secondEconomy": "Refinery",
        "reserve": "Depleted",
    },
    "primaryStar": {
        "type": "G (White-Yellow) Star",
        "name": "Sol",
        "isScoopable": True,
    },
    "controllingFaction": {"id": 1, "name": "Mother Gaia", "allegiance": "Federation"},
    "factionCount": 7,
    "factions": [
        {
            "name": "Mother Gaia",
            "allegiance": "Federation",
            "government": "Democracy",
            "influence": 0.62,
            "state": "Boom",
        }
    ],
    "stationCount": 14,
    "stations": [
        {
            "name": "Abraham Lincoln",
            "type": "Orbis Starport",
            "distanceToArrival": 499.0,
            "economy": "Service",
            "haveMarket": True,
            "haveShipyard": True,
            "haveOutfitting": True,
        }
    ],
    "traffic": {"total": 4820, "week": 940, "day": 145},
    "deaths": {"total": 112, "week": 18, "day": 3},
    "url": "https://www.edsm.net/en/system/id/27/name/Sol",
}


class EdsmPlugin(BridgePlugin):
    """Integrates EDSM API v1 for galactic system data and optional authenticated CMDR stats."""

    plugin_id = "edsm"
    version = "0.1.0"
    description = "EDSM API integration (star systems, factions, stations, traffic, CMDR position)"
    default_permissions = (Permission.STATE_READ, Permission.STATE_WRITE)
    manifest = PluginManifest(
        plugin_id="edsm",
        name="EDSM",
        version="0.1.0",
        description=(
            "Fetches and enriches events with Elite Dangerous Star Map galactic data "
            "(coords, population, economy, factions, stations, traffic) and optional CMDR stats."
        ),
        author="ED-Bridge Contributors",
        license="MIT",
        homepage="https://www.edsm.net/en/api-v1",
        tags=["source", "enricher", "elite-dangerous", "galaxy"],
        group="elite_dangerous",
        optional_permissions=[Permission.STATE_READ, Permission.STATE_WRITE],
        provides=PluginProvides(
            pollers=["edsm.system", "edsm.cmdr"],
            providers=["edsm"],
            types=["edsm.system.snapshot", "edsm.commander.snapshot"],
        ),
        requires=PluginRequires(traits=["location"]),
    )

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._session: aiohttp.ClientSession | None = None
        self.client: EdsmClient | None = None
        self.poller: EdsmPoller | None = None
        self.enricher: EdsmEnricher | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        timeout = aiohttp.ClientTimeout(total=20)
        self._session = aiohttp.ClientSession(timeout=timeout)
        self.client = EdsmClient(
            self._session,
            base_url=str(ctx.settings.get("base_url", DEFAULT_BASE_URL)),
            api_key=str(ctx.settings.get("api_key", "")),
            commander_name=str(ctx.settings.get("commander_name", "")),
            cache_ttl_seconds=float(ctx.settings.get("cache_ttl_seconds", 300)),
        )
        self.poller = EdsmPoller(ctx, self.client)
        self.enricher = EdsmEnricher(self.client, ctx.settings)

    def register(self, registry: PluginRegistry) -> None:
        if self.poller is not None:
            registry.register_poller("edsm.system", self.poller)
            registry.register_poller("edsm.cmdr", self.poller)
        if self.enricher is not None:
            registry.register_provider("edsm", self.enricher)
        registry.register_type(
            TypeDescriptor(
                type_id="edsm.system.snapshot",
                extends="core.record",
                plugin_id=self.plugin_id,
                description="EDSM system snapshot (coords, info, factions, stations, traffic).",
                traits=["location"],
                sample={
                    "event_type": "edsm.system.snapshot",
                    "source_id": "edsm",
                    "traits": {
                        "location": {
                            "id": "10477373803",
                            "name": "Sol",
                            "parent_name": "Sol",
                            "coordinates": [0.0, 0.0, 0.0],
                        }
                    },
                    "data": SAMPLE_EDSM_SYSTEM,
                },
            )
        )
        registry.register_type(
            TypeDescriptor(
                type_id="edsm.commander.snapshot",
                extends="core.record",
                plugin_id=self.plugin_id,
                description="EDSM commander snapshot (position, ranks, credits).",
                traits=["actor", "location"],
                sample={
                    "event_type": "edsm.commander.snapshot",
                    "source_id": "edsm",
                    "traits": {
                        "actor": {"name": "Alice", "kind": "commander"},
                        "location": {"name": "Abraham Lincoln", "parent_name": "Sol"},
                    },
                    "data": {
                        "commanderName": "Alice",
                        "position": {
                            "system": "Sol",
                            "station": "Abraham Lincoln",
                            "isDocked": True,
                            "shipType": "Type-9 Heavy",
                        },
                        "ranksVerbose": {
                            "Combat": "Deadly",
                            "Trade": "Elite",
                            "Explore": "Ranger",
                        },
                        "balance": 2450000000,
                        "loan": 0,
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
        try:
            if self.client.api_key and self.client.commander_name:
                pos = await self.client.get_commander_position(self.client.commander_name)
                if pos is not None:
                    return {
                        "ok": True,
                        "authenticated": True,
                        "cmdr": self.client.commander_name,
                        "system": pos.get("system"),
                    }
                return {
                    "ok": False,
                    "authenticated": False,
                    "error": "Could not fetch CMDR position (check API key / commander name)",
                }
            status = await self.client.get_server_status()
            return {
                "ok": status is not None,
                "authenticated": False,
                "server": (status or {}).get("message", "OK"),
                "note": "No api_key configured (public galactic data only)",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def config_schemas(self) -> dict[str, Any]:
        return {
            "plugin": {
                "type": "object",
                "properties": {
                    "api_key": {
                        "type": "string",
                        "title": "EDSM API Key (optional for public systems)",
                        "format": "password",
                        "description": "Get your key from edsm.net/en/settings/api",
                    },
                    "commander_name": {
                        "type": "string",
                        "title": "Default Commander Name",
                        "description": "Needed with API key for private CMDR position/credits",
                    },
                    "base_url": {
                        "type": "string",
                        "title": "API Base URL",
                        "default": DEFAULT_BASE_URL,
                    },
                    "include_factions": {
                        "type": "boolean",
                        "title": "Include Minor Factions",
                        "default": True,
                    },
                    "include_stations": {
                        "type": "boolean",
                        "title": "Include Stations Summary",
                        "default": True,
                    },
                    "include_bodies": {
                        "type": "boolean",
                        "title": "Include Celestial Bodies (larger payload)",
                        "default": False,
                    },
                    "include_traffic": {
                        "type": "boolean",
                        "title": "Include Traffic & Deaths",
                        "default": True,
                    },
                    "cache_ttl_seconds": {
                        "type": "number",
                        "title": "Cache TTL (seconds)",
                        "default": 300,
                    },
                },
            },
            "targets": {
                "edsm.system": {
                    "type": "object",
                    "required": ["system_name"],
                    "properties": {"system_name": {"type": "string", "title": "Star System Name"}},
                },
                "edsm.cmdr": {
                    "type": "object",
                    "properties": {
                        "cmdr": {
                            "type": "string",
                            "title": "Commander Name (blank = default)",
                        }
                    },
                },
            },
            "destinations": {},
        }

    async def handle_action(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.client is None:
            raise RuntimeError("EDSM plugin not initialized")
        if action == "get_system":
            name = str(payload.get("system_name") or payload.get("systemName") or "").strip()
            if not name:
                raise ValueError("system_name is required")
            bundle = await self.client.get_system_bundle(
                name,
                include_factions=bool(payload.get("include_factions", True)),
                include_stations=bool(payload.get("include_stations", True)),
                include_bodies=bool(payload.get("include_bodies", False)),
                include_traffic=bool(payload.get("include_traffic", True)),
                force=bool(payload.get("force")),
            )
            return {"system": bundle}
        if action == "get_commander":
            cmdr = str(payload.get("cmdr") or payload.get("commanderName") or "").strip()
            bundle = await self.client.get_commander_bundle(cmdr, force=bool(payload.get("force")))
            return {"commander": bundle}
        raise KeyError(f"Unknown action '{action}'")

    def default_targets(self) -> list[Any]:
        from edbridge.core.targets import Target

        if not (self.client and self.client.api_key and self.client.commander_name):
            return []
        cmdr = self.client.commander_name
        return [
            Target(
                target_id="auto_edsm_cmdr",
                plugin="edsm.cmdr",
                settings={"cmdr": cmdr},
                metadata={"auto": True, "label": f"EDSM Commander ({cmdr})"},
            )
        ]

    def data_source_status(self) -> dict[str, Any]:
        if self.client and self.client.api_key and self.client.commander_name:
            return {
                "ready": True,
                "status": "ready",
                "summary": f"Public galaxy + CMDR {self.client.commander_name}",
                "detail": (
                    "System data (coords, population, factions, traffic) & private CMDR stats."
                ),
            }
        return {
            "ready": True,
            "status": "ready",
            "summary": "Public galaxy ready",
            "detail": (
                "System data enriches events automatically. Add an API key for private CMDR stats."
            ),
        }

    def bootstrap_config(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "permissions": [p.value for p in self.default_permissions],
            "settings": {
                "api_key": "${EDSM_API_KEY:-}",
                "commander_name": "${ED_CMDR_NAME:-}",
                "include_factions": True,
                "include_stations": True,
                "include_bodies": False,
                "include_traffic": True,
                "cache_ttl_seconds": 300,
            },
        }

    def setup_contributions(self, answers: dict[str, Any]) -> dict[str, Any]:
        key = str(answers.get("edsm_api_key") or "").strip()
        return {"env": {"EDSM_API_KEY": key}} if key else {}

    def match_analyzed_target(self, probe: dict[str, Any]) -> dict[str, Any] | None:
        host = str(probe.get("host") or "").lower()
        if "edsm.net" not in host:
            return None
        return {
            "kind": "target",
            "type": "edsm.system",
            "label": "EDSM Star System Lookup",
            "confidence": "high",
            "reason": "Recognized EDSM API host (edsm.net).",
            "suggested_id": "edsm_system",
            "suggested_settings": {"system_name": "Sol"},
        }
