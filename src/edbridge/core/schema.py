"""Core Traits, five-layer stage envelopes, and plugin TypeRegistry."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from edbridge.core.events import InternalEvent, TriggerMode, new_id, utc_now

# ---------------------------------------------------------------------------
# Composable Core Traits
# ---------------------------------------------------------------------------


class ActorTrait(BaseModel):
    """An entity performing or owning an action (member, user, organization, device)."""

    model_config = ConfigDict(extra="ignore")

    id: str = ""
    name: str
    kind: str = "user"
    external_ids: dict[str, Any] = Field(default_factory=dict)


class LocationTrait(BaseModel):
    """Where something occurred or resides (station inside system, server, etc.)."""

    model_config = ConfigDict(extra="ignore")

    id: str = ""
    name: str = ""
    parent_id: str | None = None
    parent_name: str | None = None
    coordinates: list[float] | None = None
    external_ids: dict[str, Any] = Field(default_factory=dict)


class QuantityTrait(BaseModel):
    """A measured value with optional unit and delta (e.g., steel: 720 t)."""

    model_config = ConfigDict(extra="ignore")

    key: str
    label: str = ""
    value: int | float
    unit: str = ""
    delta: int | float | None = None


class InventoryTrait(BaseModel):
    """A collection of quantities (cargo hold, deliveries, remaining needs)."""

    model_config = ConfigDict(extra="ignore")

    items: list[QuantityTrait] = Field(default_factory=list)
    total: int | float | None = None
    unit: str = ""

    @model_validator(mode="after")
    def _compute_total(self) -> InventoryTrait:
        if self.total is None and self.items:
            self.total = sum(item.value for item in self.items)
        return self


class ProgressTrait(BaseModel):
    """Progress toward a measurable goal (construction build, milestone, sprint)."""

    model_config = ConfigDict(extra="ignore")

    label: str = ""
    current: int | float = 0
    target: int | float = 0
    remaining: int | float = 0
    percent: float = 0.0
    completed: bool = False
    unit: str = ""
    due_at: str | None = None


class StatusTrait(BaseModel):
    """Lifecycle or operational state (online/offline, docked/undocked, active)."""

    model_config = ConfigDict(extra="ignore")

    state: str
    previous_state: str | None = None
    message: str = ""


class TickTrait(BaseModel):
    """Scheduled cadence marker (weekly maintenance, BGS tick, daily reset)."""

    model_config = ConfigDict(extra="ignore")

    kind: str
    period: str = ""
    occurred_at: str | None = None
    next_at: str | None = None


CORE_TRAIT_MODELS: dict[str, type[BaseModel]] = {
    "actor": ActorTrait,
    "location": LocationTrait,
    "quantity": QuantityTrait,
    "inventory": InventoryTrait,
    "progress": ProgressTrait,
    "status": StatusTrait,
    "tick": TickTrait,
}


class TraitSet(BaseModel):
    """Container holding any combination of Core Traits on a record."""

    model_config = ConfigDict(extra="ignore")

    actor: ActorTrait | None = None
    location: LocationTrait | None = None
    quantity: QuantityTrait | None = None
    inventory: InventoryTrait | None = None
    progress: ProgressTrait | None = None
    status: StatusTrait | None = None
    tick: TickTrait | None = None
    metrics: list[QuantityTrait] = Field(default_factory=list)

    def present_traits(self) -> list[str]:
        names = [k for k in CORE_TRAIT_MODELS if getattr(self, k) is not None]
        if self.metrics:
            names.append("metrics")
        return names

    def merge(self, other: TraitSet) -> TraitSet:
        """Return a new TraitSet where non-None traits from ``other`` enrich ``self``."""
        merged = self.model_dump()
        for key in CORE_TRAIT_MODELS:
            val = getattr(other, key)
            if val is not None:
                merged[key] = val.model_dump()
        if other.metrics:
            merged["metrics"] = [
                *merged.get("metrics", []),
                *[m.model_dump() for m in other.metrics],
            ]
        return TraitSet.model_validate(merged)

    def to_dict(self) -> dict[str, Any]:
        out = self.model_dump(exclude_none=True, mode="json")
        if not out.get("metrics"):
            out.pop("metrics", None)
        return out


# ---------------------------------------------------------------------------
# Stage Envelopes (Ingress, Usage, Write-Back)
# ---------------------------------------------------------------------------


class SourceRecord(BaseModel):
    """Layer 1 (Ingress): source-shaped record emitted before enrichment."""

    record_id: str = Field(default_factory=new_id)
    type_id: str
    source_type: str
    source_id: str
    target_id: str | None = None
    observed_at: datetime = Field(default_factory=utc_now)
    received_at: datetime = Field(default_factory=utc_now)
    traits: TraitSet = Field(default_factory=TraitSet)
    data: dict[str, Any] = Field(default_factory=dict)
    raw: dict[str, Any] | None = None
    ingest_options: dict[str, Any] = Field(default_factory=dict)

    def to_event(
        self,
        *,
        trigger_mode: TriggerMode = TriggerMode.EVENT_DRIVEN,
        extends: str | None = None,
        context: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> InternalEvent:
        meta = dict(self.ingest_options)
        if metadata:
            meta.update(metadata)
        meta.setdefault("source_type", self.source_type)
        return InternalEvent(
            event_id=self.record_id,
            event_type=self.type_id,
            extends=extends,
            timestamp=self.observed_at,
            source_id=self.source_id,
            target_id=self.target_id,
            trigger_mode=trigger_mode,
            traits=self.traits.to_dict(),
            data=self.data,
            context=dict(context or {}),
            metadata=meta,
            raw=self.raw,
        )


class EntityState(BaseModel):
    """Layer 3a (Usage): latest snapshot of a tracked entity for dashboards/diffing."""

    entity_id: str
    entity_type: str
    source_id: str
    target_id: str | None = None
    updated_at: datetime = Field(default_factory=utc_now)
    traits: TraitSet = Field(default_factory=TraitSet)
    data: dict[str, Any] = Field(default_factory=dict)


class ReportDataset(BaseModel):
    """Layer 3b (Usage): 1..N events shaped with precomputed aggregates for reports."""

    route_id: str
    count: int = 0
    window_start: datetime | None = None
    window_end: datetime | None = None
    events: list[dict[str, Any]] = Field(default_factory=list)
    aggregates: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_events(cls, route_id: str, events: list[InternalEvent]) -> ReportDataset:
        if not events:
            return cls(route_id=route_id, count=0)
        dumped = [e.model_dump(mode="json") for e in events]
        timestamps = [e.timestamp for e in events]
        inv_totals: dict[str, float] = {}
        actors: set[str] = set()
        for ev in events:
            actor = ev.traits.get("actor") if isinstance(ev.traits, dict) else None
            if isinstance(actor, dict) and actor.get("name"):
                actors.add(str(actor["name"]))
            inv = ev.traits.get("inventory") if isinstance(ev.traits, dict) else None
            if isinstance(inv, dict):
                for item in inv.get("items", []):
                    key = str(item.get("label") or item.get("key") or "item")
                    val = float(item.get("value", 0))
                    inv_totals[key] = inv_totals.get(key, 0.0) + val
        aggregates: dict[str, Any] = {
            "count": len(events),
            "actors": sorted(actors),
            "inventory_totals": inv_totals,
            "inventory_sum": sum(inv_totals.values()),
        }
        return cls(
            route_id=route_id,
            count=len(events),
            window_start=min(timestamps),
            window_end=max(timestamps),
            events=dumped,
            aggregates=aggregates,
        )


class SyncMutation(BaseModel):
    """Layer 4 (Write-back): typed machine-to-machine mutation for recorder sinks."""

    operation: Literal["contribute", "patch", "complete", "upsert", "delete"]
    target_ref: dict[str, Any] = Field(default_factory=dict)
    payload: dict[str, Any] = Field(default_factory=dict)
    traits: TraitSet = Field(default_factory=TraitSet)
    idempotency_key: str = Field(default_factory=new_id)
    source_event_ids: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Plugin Subtype Registry
# ---------------------------------------------------------------------------


class TypeDescriptor(BaseModel):
    """Metadata and JSON Schema describing a registered core or plugin subtype."""

    type_id: str
    extends: str | None = None
    plugin_id: str = "core"
    description: str = ""
    traits: list[str] = Field(default_factory=list)
    data_schema: dict[str, Any] = Field(default_factory=dict)
    sample: dict[str, Any] | None = None


class TypeRegistry:
    """Tracks registered core & plugin subtypes, inheritance, and trait schemas."""

    def __init__(self) -> None:
        self._types: dict[str, TypeDescriptor] = {}
        self.register(
            TypeDescriptor(
                type_id="core.record",
                plugin_id="core",
                description="Base envelope for all ED-Bridge records.",
            )
        )
        self.register(
            TypeDescriptor(
                type_id="core.activity",
                extends="core.record",
                plugin_id="core",
                description="An action performed by an actor (optionally at a location).",
                traits=["actor", "location"],
            )
        )
        self.register(
            TypeDescriptor(
                type_id="core.progress",
                extends="core.record",
                plugin_id="core",
                description="Progress snapshot or update toward a goal.",
                traits=["progress"],
            )
        )
        self.register(
            TypeDescriptor(
                type_id="core.tick",
                extends="core.record",
                plugin_id="core",
                description="Scheduled cadence or reset marker.",
                traits=["tick"],
            )
        )

    def register(self, descriptor: TypeDescriptor) -> None:
        self._types[descriptor.type_id] = descriptor

    def get(self, type_id: str) -> TypeDescriptor | None:
        return self._types.get(type_id)

    def is_subtype(self, type_id: str, ancestor_id: str) -> bool:
        current = type_id
        visited: set[str] = set()
        while current and current not in visited:
            if current == ancestor_id:
                return True
            visited.add(current)
            desc = self._types.get(current)
            if desc is None or not desc.extends:
                break
            current = desc.extends
        return False

    def list_all(self) -> list[TypeDescriptor]:
        return list(self._types.values())

    def list_by_trait(self, trait_name: str) -> list[TypeDescriptor]:
        return [d for d in self._types.values() if trait_name in d.traits]

    def export_catalog(self) -> dict[str, Any]:
        """Export Core Trait JSON Schemas and registered subtypes for the Web Studio."""
        return {
            "traits": {
                name: model.model_json_schema() for name, model in CORE_TRAIT_MODELS.items()
            },
            "types": [d.model_dump(mode="json") for d in self._types.values()],
        }
