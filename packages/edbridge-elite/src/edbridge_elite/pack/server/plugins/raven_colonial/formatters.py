"""Destination-agnostic OutboundMessage formatters for Raven Colonial data."""

from __future__ import annotations

from edbridge.core.events import InternalEvent, MessageAction, MessageField, OutboundMessage
from edbridge.core.interfaces import MessageFormatter

from .models import ProjectView, SupplyStatsSummary, progress_bar


def _top_commodities(commodities: dict[str, int], limit: int = 6) -> str:
    remaining = [(k, v) for k, v in commodities.items() if v > 0]
    if not remaining:
        return "None remaining!"
    remaining.sort(key=lambda kv: kv[1], reverse=True)
    return "\n".join(f"• `{name}`: **{amt:,}t**" for name, amt in remaining[:limit])


def _top_haulers(stats: SupplyStatsSummary | None, limit: int = 5) -> str:
    if not stats or not stats.cmdrs:
        return "No recorded haulers yet"
    ranked = sorted(stats.cmdrs.items(), key=lambda kv: kv[1], reverse=True)
    return "\n".join(
        f"{i}. **{cmdr}** — {amt:,}t" for i, (cmdr, amt) in enumerate(ranked[:limit], 1)
    )


def _extract_project(event: InternalEvent) -> tuple[ProjectView | None, SupplyStatsSummary | None]:
    rc = event.context.get("raven_colonial") or event.data
    proj_raw = rc.get("project") if isinstance(rc, dict) else None
    stats_raw = rc.get("stats") if isinstance(rc, dict) else None
    project = ProjectView.model_validate(proj_raw) if isinstance(proj_raw, dict) else None
    stats = SupplyStatsSummary.model_validate(stats_raw) if isinstance(stats_raw, dict) else None
    return project, stats


def _delivery_summary(events: list[InternalEvent]) -> tuple[str, int, str]:
    totals: dict[str, int] = {}
    cmdrs: set[str] = set()
    for ev in events:
        cmdr = ev.context.get("session", {}).get("Commander") or ev.data.get("Commander")
        if cmdr:
            cmdrs.add(str(cmdr))
        for item in ev.data.get("Contributions", []):
            name = str(item.get("Name_Localised") or item.get("Name") or "cargo")
            amt = int(item.get("Amount", 0))
            if amt > 0:
                totals[name] = totals.get(name, 0) + amt
    total_tons = sum(totals.values())
    who = ", ".join(sorted(cmdrs)) or "Unknown CMDR"
    lines = "\n".join(
        f"• {name}: **{amt:,}t**" for name, amt in sorted(totals.items(), key=lambda x: -x[1])[:8]
    )
    return who, total_tons, lines or "Cargo delivered"


class DeliveryFormatter(MessageFormatter):
    """Formats single or debounced ED colonisation delivery events."""

    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        return self.format_batch([event])

    def format_batch(self, events: list[InternalEvent]) -> list[OutboundMessage]:
        who, total_tons, cargo_lines = _delivery_summary(events)
        project, _ = _extract_project(events[-1])
        title = (
            f"Delivery to {project.buildName}"
            if project
            else f"Colonisation Delivery ({total_tons:,}t)"
        )
        fields = [
            MessageField(name="Commander", value=who, inline=True),
            MessageField(name="Delivered", value=f"{total_tons:,}t", inline=True),
            MessageField(name="Cargo", value=cargo_lines, inline=False),
        ]
        if project:
            pct = project.percent_complete
            fields.append(
                MessageField(
                    name="Project Progress",
                    value=(
                        f"`{progress_bar(pct)}` **{pct:.1f}%**\n"
                        f"{project.delivered:,}t / {project.maxNeed:,}t "
                        f"({project.sumNeed:,}t remaining)"
                    ),
                    inline=False,
                )
            )
            fields.append(
                MessageField(
                    name="Top Remaining Needs",
                    value=_top_commodities(project.commodities, limit=5),
                    inline=False,
                )
            )
        return [
            OutboundMessage(
                title=title,
                description=f"System: **{project.systemName}**" if project else "",
                fields=fields,
                severity="success" if (project and project.complete) else "info",
                footer=f"Raven Colonial • {len(events)} contribution(s)",
            )
        ]


class StatusFormatter(MessageFormatter):
    """Formats live project status boards (ideal for update_or_create embeds)."""

    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        project, stats = _extract_project(event)
        if project is None:
            return []
        pct = project.percent_complete
        status_label = "COMPLETE" if project.complete else f"{pct:.1f}%"
        fields = [
            MessageField(name="System", value=project.systemName or "Unknown", inline=True),
            MessageField(name="Type", value=project.buildType or "Construction", inline=True),
            MessageField(name="Remaining", value=f"{project.sumNeed:,}t", inline=True),
            MessageField(
                name="Progress",
                value=f"`{progress_bar(pct)}` **{status_label}** "
                f"({project.delivered:,}t / {project.maxNeed:,}t)",
                inline=False,
            ),
            MessageField(
                name="Top Needed Commodities",
                value=_top_commodities(project.commodities, limit=8),
                inline=False,
            ),
            MessageField(
                name="Top Haulers",
                value=_top_haulers(stats, limit=5),
                inline=False,
            ),
        ]
        if project.linkedFC:
            fc_list = ", ".join(fc.displayName or fc.name for fc in project.linkedFC[:6])
            fields.append(MessageField(name="Linked Fleet Carriers", value=fc_list, inline=False))

        return [
            OutboundMessage(
                title=f"{project.buildName} — {status_label}",
                description=project.notes or "",
                fields=fields,
                severity="success" if project.complete else "info",
                update_key=f"rc:status:{project.buildId}",
                footer=f"Build ID: {project.buildId}",
                actions=[
                    MessageAction(
                        label="Refresh",
                        action="trigger_route",
                        ref="live_status_board",
                        style="primary",
                    )
                ],
            )
        ]

    def format_batch(self, events: list[InternalEvent]) -> list[OutboundMessage]:
        msgs: list[OutboundMessage] = []
        for ev in events:
            msgs.extend(self.format_event(ev))
        return msgs


class DigestFormatter(MessageFormatter):
    """Formats a multi-project / periodic digest summary."""

    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        return self.format_batch([event])

    def format_batch(self, events: list[InternalEvent]) -> list[OutboundMessage]:
        projects: list[tuple[ProjectView, int]] = []
        for ev in events:
            proj, _ = _extract_project(ev)
            if proj is not None:
                projects.append((proj, int(ev.data.get("deltaDelivered", 0))))
        if not projects:
            return []
        fields: list[MessageField] = []
        for proj, delta in projects[:15]:
            pct = proj.percent_complete
            delta_str = f" (+{delta:,}t)" if delta > 0 else ""
            fields.append(
                MessageField(
                    name=f"{proj.buildName} ({proj.systemName})",
                    value=(
                        f"`{progress_bar(pct, 10)}` **{pct:.1f}%**{delta_str} — "
                        f"{proj.sumNeed:,}t left"
                    ),
                    inline=False,
                )
            )
        return [
            OutboundMessage(
                title=f"Colonisation Progress Digest ({len(projects)} project(s))",
                fields=fields,
                severity="info",
                footer="Raven Colonial Digest",
            )
        ]


class PassthroughFormatter(MessageFormatter):
    """Emits a minimal stub OutboundMessage for recorder-only routes."""

    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        return [OutboundMessage(title=event.event_type)]

    def format_batch(self, events: list[InternalEvent]) -> list[OutboundMessage]:
        return [OutboundMessage(title=f"batch:{len(events)}")]
