"""Tests for core normalized event and message contracts."""

from datetime import UTC

from edbridge.core.events import (
    DeliveryReceipt,
    ExecutionResult,
    InternalEvent,
    MessageAction,
    MessageField,
    OutboundMessage,
    TriggerMode,
)


def test_internal_event_defaults_are_utc_and_unique() -> None:
    e1 = InternalEvent(event_type="demo.ping", source_id="src1")
    e2 = InternalEvent(event_type="demo.ping", source_id="src1")
    assert e1.event_id != e2.event_id
    assert e1.timestamp.tzinfo == UTC
    assert e1.trigger_mode == TriggerMode.EVENT_DRIVEN
    assert e1.data == {}
    assert e1.context == {}


def test_outbound_message_supports_actions_and_roundtrip() -> None:
    msg = OutboundMessage(
        title="Build Update",
        description="Delivered 720t",
        fields=[MessageField(name="Progress", value="50%", inline=True)],
        post_mode="update_or_create",
        update_key="status:build1",
        actions=[
            MessageAction(
                label="Refresh",
                action="trigger_route",
                ref="live_status_board",
                style="primary",
            )
        ],
    )
    restored = OutboundMessage.model_validate_json(msg.model_dump_json())
    assert restored.title == "Build Update"
    assert restored.actions[0].ref == "live_status_board"
    assert restored.post_mode == "update_or_create"


def test_execution_result_receipts() -> None:
    res = ExecutionResult(
        route_id="r1",
        trigger_mode=TriggerMode.MANUAL,
        status="ok",
        events_in=1,
        messages_out=1,
        receipts=[DeliveryReceipt(destination_id="d1", success=True, external_message_id="42")],
    )
    assert res.receipts[0].external_message_id == "42"
