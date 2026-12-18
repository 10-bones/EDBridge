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
