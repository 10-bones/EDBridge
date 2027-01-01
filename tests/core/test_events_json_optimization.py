"""Regression tests for O(N) events_json isolation and per-batch encoding cache."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from edbridge.core.config import DestinationEntryConfig, RouteEntryConfig
from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage, TriggerMode
from edbridge.core.interfaces import EventSink
from edbridge.core.pipeline import Pipeline
from edbridge.core.registry import PluginRegistry
from edbridge.core.state import StateStore
from edbridge.core.targets import Target, TargetRegistry
from edbridge.core.templates import ReportTemplate, TemplateFormatter, template_uses_batch_context


class _NoopSink(EventSink):
    def __init__(self) -> None:
        self.calls: list[OutboundMessage] = []

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        self.calls.append(message)
        return DeliveryReceipt(destination_id=destination_id, success=True)


def test_template_uses_batch_context_is_conservative() -> None:
    plain = ReportTemplate(
        template_id="fleet-events",
        name="Recent events summary",
        description="Shows dataset and aggregates prose without template vars",
        batch_mode="per_event",
        title="Recent events",
        body="Recent events: {{data.msg}}",
    )
    assert template_uses_batch_context(plain) is False

    for body in ("{{dataset.count}}", "{{aggregates.sum}}", "{{#each events}}x{{/each}}"):
        tpl = ReportTemplate(
            template_id="t2", name="T2", batch_mode="per_event", title="T", body=body
        )
        assert template_uses_batch_context(tpl) is True


@pytest.mark.asyncio
async def test_per_event_outbox_isolates_events_and_fails_closed_for_batch_context(
    tmp_path: Path,
) -> None:
    state = StateStore(tmp_path / "opt.db")
    await state.initialize()
    try:
        reg = PluginRegistry()
        sink = _NoopSink()
        reg.register_sink("mock.sink", sink)
        reg.register_formatter(
            "tpl_plain",
            TemplateFormatter(
                ReportTemplate(
                    template_id="tpl_plain",
                    name="Plain",
                    batch_mode="per_event",
                    title="{{data.label}}",
                    body="{{data.msg}}",
                )
            ),
        )
        reg.register_formatter(
            "tpl_ds",
            TemplateFormatter(
                ReportTemplate(
                    template_id="tpl_ds",
                    name="UsesDataset",
                    batch_mode="per_event",
                    title="{{data.label}} ({{dataset.count}})",
                    body="{{data.msg}}",
                )
            ),
        )
        targets = TargetRegistry()
        targets.register(Target(target_id="t1", plugin="mock.src"))
        targets.register(Target(target_id="t2", plugin="mock.src"))
        dests = {"d1": DestinationEntryConfig(plugin="mock.sink", enabled=True)}
        pipe = Pipeline(reg, targets, dests, state)

        batch = [
            InternalEvent(
                event_type="x.ev",
                source_id="mock.src",
                target_id="t1",
                data={"label": "e1", "msg": "one"},
                metadata={"_provenance_targets": ["t1"]},
            ),
            InternalEvent(
                event_type="x.ev",
                source_id="mock.src",
                target_id="t2",
                data={"label": "e2", "msg": "two"},
                metadata={"_provenance_targets": ["t2"]},
            ),
        ]

        # 1. Plain per_event template -> each outbox row stores ONLY its own event
        r_plain = RouteEntryConfig(
            formatter="tpl_plain", targets=["t1", "t2"], destinations=["d1"]
        )
        res_plain = await pipe.execute("r_plain", r_plain, batch, trigger_mode=TriggerMode.MANUAL)
        assert res_plain.status == "ok" and len(res_plain.receipts) == 2
        items_plain = [
            await state.get_delivery_outbox_item(r.delivery_id or "") for r in res_plain.receipts
        ]
        assert [len(it["events"]) for it in items_plain if it] == [1, 1]
        assert {it["events"][0]["target_id"] for it in items_plain if it} == {"t1", "t2"}

        # 2. per_event template using dataset -> keeps FULL batch provenance on every row
        r_ds = RouteEntryConfig(formatter="tpl_ds", targets=["t1", "t2"], destinations=["d1"])
        res_ds = await pipe.execute("r_ds", r_ds, batch, trigger_mode=TriggerMode.MANUAL)
        assert res_ds.status == "ok" and len(res_ds.receipts) == 2
        items_ds = [
            await state.get_delivery_outbox_item(r.delivery_id or "") for r in res_ds.receipts
        ]
        assert [len(it["events"]) for it in items_ds if it] == [2, 2]

        # 3. Route-level update_key -> keeps FULL batch provenance on every row
        r_uk = RouteEntryConfig(
            formatter="tpl_plain",
            targets=["t1", "t2"],
            destinations=["d1"],
            update_key="{label}",
        )
        res_uk = await pipe.execute("r_uk", r_uk, batch, trigger_mode=TriggerMode.MANUAL)
        assert res_uk.status == "ok" and len(res_uk.receipts) == 2
        items_uk = [
            await state.get_delivery_outbox_item(r.delivery_id or "") for r in res_uk.receipts
        ]
        assert [len(it["events"]) for it in items_uk if it] == [2, 2]

        # 4. Shared events list encoded only ONCE per enqueue_outbound batch
        shared_events = [e.model_dump(mode="json") for e in batch]
        entries = [
            {
                "route_id": "r_cache",
                "destination_id": "d1",
                "message": {"title": f"m{i}"},
                "events": shared_events,
            }
            for i in range(5)
        ]
        real_dumps = json.dumps
        event_dump_calls = 0

        def _counting_dumps(obj: Any, *args: Any, **kwargs: Any) -> str:
            nonlocal event_dump_calls
            if obj is shared_events:
                event_dump_calls += 1
            return real_dumps(obj, *args, **kwargs)

        with patch("edbridge.core.state.json.dumps", side_effect=_counting_dumps):
            enq = await state.enqueue_outbound(entries)
        assert len(enq) == 5
        assert event_dump_calls == 1
        for did, _ in enq:
            it = await state.get_delivery_outbox_item(did or "")
            assert it is not None and len(it["events"]) == 2
    finally:
        await state.close()
