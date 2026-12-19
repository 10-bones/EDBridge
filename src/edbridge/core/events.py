"""Normalized core data contracts shared across plugins and interfaces."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def new_id() -> str:
    """Return a new UUID4 string."""
    return str(uuid4())


class TriggerMode(StrEnum):
    """How a pipeline run or event was initiated."""

    EVENT_DRIVEN = "event_driven"
    TIMED = "timed"
    MANUAL = "manual"


class DestinationCategory(StrEnum):
    """Logical grouping for destination sinks in the UI and bundles."""

    MESSAGING = "messaging"
    EMAIL = "email"
    SMS = "sms"
    PERSONAL_DEVICE = "personal_device"
    SOCIAL_MEDIA = "social_media"
    AUTOMATION = "automation"


class InternalEvent(BaseModel):
    """Canonical event envelope flowing through the EventBus and Pipeline."""

    event_id: str = Field(default_factory=new_id)
    schema_version: int = 1
    event_type: str
    extends: str | None = None
    timestamp: datetime = Field(default_factory=utc_now)
    source_id: str
    target_id: str | None = None
    trigger_mode: TriggerMode = TriggerMode.EVENT_DRIVEN
    traits: dict[str, Any] = Field(default_factory=dict)
    data: dict[str, Any] = Field(default_factory=dict)
    context: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    raw: dict[str, Any] | None = None

    def to_cloudevent(self) -> dict[str, Any]:
        """Serialize this event to a CNCF CloudEvents 1.0 JSON envelope."""
        ts = self.timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z")
        envelope: dict[str, Any] = {
            "specversion": "1.0",
            "id": self.event_id,
            "source": self.source_id,
            "type": self.event_type,
            "time": ts,
            "datacontenttype": "application/json",
            "data": self.data,
            "edbridgetriggermode": self.trigger_mode.value,
        }
        if self.target_id:
            envelope["subject"] = self.target_id
        if self.extends:
            envelope["edbridgeextends"] = self.extends
        if self.traits:
            envelope["edbridgetraits"] = self.traits
        return envelope

    @classmethod
    def from_cloudevent(cls, envelope: dict[str, Any]) -> InternalEvent:
        """Parse a CNCF CloudEvents 1.0 JSON envelope into an ``InternalEvent``."""
        if str(envelope.get("specversion", "")) != "1.0":
            raise ValueError("CloudEvent must declare specversion '1.0'")
        event_id = str(envelope.get("id") or "").strip()
        source = str(envelope.get("source") or "").strip()
        event_type = str(envelope.get("type") or "").strip()
        if not event_id or not source or not event_type:
            raise ValueError("CloudEvent requires non-empty 'id', 'source', and 'type'")
        raw_time = envelope.get("time")
        ts = (
            datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
            if raw_time
            else utc_now()
        )
        raw_data = envelope.get("data")
        data = raw_data if isinstance(raw_data, dict) else {"value": raw_data}
        mode_raw = str(envelope.get("edbridgetriggermode") or TriggerMode.EVENT_DRIVEN.value)
        try:
            mode = TriggerMode(mode_raw)
        except ValueError:
            mode = TriggerMode.EVENT_DRIVEN
        traits = envelope.get("edbridgetraits")
        return cls(
            event_id=event_id,
            event_type=event_type,
            extends=envelope.get("edbridgeextends"),
            timestamp=ts,
            source_id=source,
            target_id=envelope.get("subject"),
            trigger_mode=mode,
            traits=traits if isinstance(traits, dict) else {},
            data=data,
            metadata={"cloudevents_specversion": "1.0"},
        )


BridgeEvent = InternalEvent


class MessageField(BaseModel):
    """Structured key/value field on an outbound message."""

    name: str
    value: str
    inline: bool = False


class MessageAction(BaseModel):
    """Destination-agnostic interactive action (e.g., button).

    Sinks that cannot render interactive controls (such as plain webhooks)
    simply ignore these.
    """

    label: str
    action: Literal["trigger_route", "fire_timer", "link"]
    ref: str
    style: Literal["primary", "secondary", "success", "danger", "link"] = "secondary"


class MessageMedia(BaseModel):
    """Optional media attachment (e.g., image URL for Discord, Email, Instagram)."""

    url: str
    alt_text: str = ""
    kind: Literal["image", "video", "file"] = "image"


class OutboundMessage(BaseModel):
    """Destination-agnostic formatted message handed to EventSinks."""

    title: str
    description: str = ""
    fields: list[MessageField] = Field(default_factory=list)
    media: list[MessageMedia] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    severity: Literal["info", "success", "warning", "error"] = "info"
    color: int | None = None
    url: str | None = None
    footer: str | None = None
    timestamp: datetime = Field(default_factory=utc_now)
    post_mode: Literal["create", "update_or_create"] = "create"
    update_key: str | None = None
    idempotency_key: str | None = None
    extensions: dict[str, Any] = Field(default_factory=dict)
    actions: list[MessageAction] = Field(default_factory=list)


class DeliveryReceipt(BaseModel):
    """Outcome of delivering a single OutboundMessage to one destination."""

    destination_id: str
    success: bool
    external_message_id: str | None = None
    updated: bool = False
    error: str | None = None
    triggered_by: str | None = None
    timestamp: datetime = Field(default_factory=utc_now)


class ExecutionResult(BaseModel):
    """Summary of executing a single route run."""

    run_id: str = Field(default_factory=new_id)
    route_id: str
    trigger_mode: TriggerMode
    status: Literal["ok", "partial", "skipped", "error", "dry_run"]
    events_in: int = 0
    events_filtered: int = 0
    messages_out: int = 0
    duration_ms: float = 0.0
    receipts: list[DeliveryReceipt] = Field(default_factory=list)
    preview: list[OutboundMessage] = Field(default_factory=list)
    error: str | None = None
    triggered_by: str | None = None
    timestamp: datetime = Field(default_factory=utc_now)
