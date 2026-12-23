"""Opt-in Raven Colonial write-back recorder sink (disabled by default in config)."""

from __future__ import annotations

import logging
from typing import Any

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import EventSink, MutationSink
from edbridge.core.schema import SyncMutation

from .client import RavenColonialClient
from .models import normalize_commodity

logger = logging.getLogger(__name__)


class RavenColonialRecorderSink(EventSink, MutationSink):
    """Records ED colonisation journal events back to Raven Colonial.

    Safeguard: never uses ``/supply/`` alongside depot updates (avoiding double
    reduction), and honors ``event.metadata['auto_record']`` so players running
    SrvSurvey or EDMC-Ravencolonial cannot accidentally double-credit deliveries.
    """

    def __init__(self, client: RavenColonialClient) -> None:
        self._client = client

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        if not events:
            return DeliveryReceipt(destination_id=destination_id, success=True)

        recorded = 0
        errors: list[str] = []
        for ev in events:
            # Explicit opt-in required whenever an EDMC client sends auto_record metadata
            if ev.source_id.endswith(".edmc") and not bool(ev.metadata.get("auto_record", False)):
                continue
            if ev.metadata.get("auto_record") is False:
                continue

            session = ev.context.get("session", {})
            sys_addr = ev.data.get("SystemAddress") or session.get("SystemAddress")
            market_id = ev.data.get("MarketID") or session.get("MarketID")
            cmdr = str(session.get("Commander") or ev.data.get("Commander") or "Unknown")

            if ev.event_type == "ed.journal.ColonisationContribution":
                if not sys_addr or not market_id:
                    continue
                cargo: dict[str, int] = {}
                for item in ev.data.get("Contributions", []):
                    name = normalize_commodity(str(item.get("Name", "")))
                    amt = int(item.get("Amount", 0))
                    if name and amt > 0:
                        cargo[name] = cargo.get(name, 0) + amt
                ok = await self._client.contribute_by_market(
                    int(sys_addr), int(market_id), cmdr, cargo
                )
                if ok:
                    recorded += 1
                else:
                    errors.append(f"contribute failed for {ev.event_id}")

            elif ev.event_type == "ed.journal.ColonisationConstructionDepot":
                if not sys_addr or not market_id:
                    continue
                project = await self._client.get_project_by_market(int(sys_addr), int(market_id))
                if project is None:
                    continue
                remaining: dict[str, int] = {}
                for res in ev.data.get("ResourcesRequired", []):
                    name = normalize_commodity(str(res.get("Name", "")))
                    req = int(res.get("RequiredAmount", 0))
                    prov = int(res.get("ProvidedAmount", 0))
                    if name:
                        remaining[name] = max(0, req - prov)
                ok = await self._client.patch_project(project.buildId, {"commodities": remaining})
                if ok and bool(ev.data.get("ConstructionComplete", False)):
                    await self._client.complete_project(project.buildId)
                if ok:
                    recorded += 1
                else:
                    errors.append(f"depot patch failed for {project.buildId}")

        return DeliveryReceipt(
            destination_id=destination_id,
            success=len(errors) == 0,
            external_message_id=f"recorded:{recorded}",
            error="; ".join(errors) if errors else None,
        )

    async def apply_mutations(
        self,
        mutations: list[SyncMutation],
        *,
        destination_id: str,
        settings: dict[str, Any],
    ) -> DeliveryReceipt:
        applied = 0
        errors: list[str] = []
        for mut in mutations:
            ref = mut.target_ref
            if mut.operation == "contribute":
                ok = await self._client.contribute_by_market(
                    int(ref["system_address"]),
                    int(ref["market_id"]),
                    str(ref.get("cmdr", "Unknown")),
                    mut.payload,
                )
            elif mut.operation == "patch":
                ok = await self._client.patch_project(str(ref["build_id"]), mut.payload)
            elif mut.operation == "complete":
                ok = await self._client.complete_project(str(ref["build_id"]))
            else:
                continue
            if ok:
                applied += 1
            else:
                errors.append(f"{mut.operation} failed")
        return DeliveryReceipt(
            destination_id=destination_id,
            success=len(errors) == 0,
            external_message_id=f"mutations:{applied}",
            error="; ".join(errors) if errors else None,
        )
