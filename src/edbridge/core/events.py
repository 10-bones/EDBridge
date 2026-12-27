"""Normalized core data contracts shared across plugins and interfaces."""

from __future__ import annotations

import base64
import json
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
        """Serialize this event to a strict CNCF CloudEvents 1.0 JSON envelope.

        Per CNCF CloudEvents 1.0, extension attributes MUST hold primitive values
        (strings/numbers/booleans), so structured ``traits`` are compact JSON strings.
        """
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
            envelope["edbridgetraits"] = json.dumps(
                self.traits, separators=(",", ":"), sort_keys=True
            )
        return envelope

    def to_cloudevent_headers(self) -> tuple[dict[str, str], bytes]:
        """Serialize this event to CNCF CloudEvents 1.0 Binary Content Mode headers + body."""
        ts = self.timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z")
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "ce-specversion": "1.0",
            "ce-id": self.event_id,
            "ce-source": self.source_id,
            "ce-type": self.event_type,
            "ce-time": ts,
            "ce-edbridgetriggermode": self.trigger_mode.value,
        }
        if self.target_id:
            headers["ce-subject"] = self.target_id
        if self.extends:
            headers["ce-edbridgeextends"] = self.extends
        if self.traits:
            headers["ce-edbridgetraits"] = json.dumps(
                self.traits, separators=(",", ":"), sort_keys=True
            )
        body = json.dumps(self.data, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return headers, body

    @classmethod
    def from_cloudevent(cls, envelope: dict[str, Any]) -> InternalEvent:
        """Parse a CNCF CloudEvents 1.0 JSON envelope (including ``data_base64``) into an event."""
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
        ctype = str(envelope.get("datacontenttype") or "").lower()
        if "data" in envelope and envelope["data"] is not None:
            raw_data = envelope["data"]
            data = raw_data if isinstance(raw_data, dict) else {"value": raw_data}
        elif "data_base64" in envelope and envelope["data_base64"] is not None:
            b64_raw = str(envelope["data_base64"])
            try:
                decoded = base64.b64decode(b64_raw, validate=True)
            except Exception as exc:
                raise ValueError("CloudEvent 'data_base64' is not valid base64") from exc
            parsed_b64: Any = None
            if not ctype or "json" in ctype:
                try:
                    parsed_b64 = json.loads(decoded.decode("utf-8"))
                except Exception:
                    parsed_b64 = None
            if isinstance(parsed_b64, dict):
                data = parsed_b64
            elif parsed_b64 is not None:
                data = {"value": parsed_b64}
            else:
                data = {
                    "data_base64": b64_raw,
                    "text": decoded.decode("utf-8", errors="replace"),
                }
        else:
            data = {}

        mode_raw = str(envelope.get("edbridgetriggermode") or TriggerMode.EVENT_DRIVEN.value)
        try:
            mode = TriggerMode(mode_raw)
        except ValueError:
            mode = TriggerMode.EVENT_DRIVEN

        raw_traits = envelope.get("edbridgetraits")
        traits: dict[str, Any] = {}
        if isinstance(raw_traits, dict):
            traits = raw_traits
        elif isinstance(raw_traits, str) and raw_traits.strip():
            try:
                parsed_traits = json.loads(raw_traits)
                if isinstance(parsed_traits, dict):
                    traits = parsed_traits
            except Exception:
                traits = {}

        known_attrs = {
            "specversion",
            "id",
            "source",
            "type",
            "time",
            "subject",
            "datacontenttype",
            "dataschema",
            "data",
            "data_base64",
            "edbridgetriggermode",
            "edbridgeextends",
            "edbridgetraits",
        }
        ce_extensions = {
            k: v
            for k, v in envelope.items()
            if k not in known_attrs and isinstance(v, (str, int, float, bool))
        }
        metadata: dict[str, Any] = {"cloudevents_specversion": "1.0"}
        if envelope.get("dataschema"):
            metadata["cloudevents_dataschema"] = str(envelope["dataschema"])
        if ce_extensions:
            metadata["cloudevents_extensions"] = ce_extensions

        return cls(
            event_id=event_id,
            event_type=event_type,
            extends=envelope.get("edbridgeextends"),
            timestamp=ts,
            source_id=source,
            target_id=envelope.get("subject"),
            trigger_mode=mode,
            traits=traits,
            data=data,
            metadata=metadata,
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


DeliveryDisposition = Literal[
    "accepted",
    "retry_queued",
    "dead_lettered",
    "unresolved",
    "uncertain",
]


class DeliveryReceipt(BaseModel):
    """Outcome of delivering a single OutboundMessage to one destination."""

    destination_id: str
    success: bool
    external_message_id: str | None = None
    updated: bool = False
    error: str | None = None
    triggered_by: str | None = None
    disposition: DeliveryDisposition | None = None
    retry_after_seconds: float | None = None
    delivery_id: str | None = None
    superseded: bool = False
    operation: Literal["create", "edit"] | None = None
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
    # True once every delivery intent of this run is durably recorded in the outbox (and any
    # buffered inputs passed via ``consume_buffer`` were consumed in the same transaction).
    outbox_recorded: bool = False
    # True when a buffered flush detected that another flush already consumed the same inputs.
    buffer_already_consumed: bool = False
    # True when template rendering exceeded its strict batch/output budget (bisectable).
    budget_exceeded: bool = False
    timestamp: datetime = Field(default_factory=utc_now)
