"""Tests for SQLite StateStore."""

from pathlib import Path

from edbridge.core.state import StateStore


async def test_state_store_buffers_messages_history_and_dedupe(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    await store.initialize()
    try:
        # Event buffer
        await store.buffer_event("r1", '{"n": 1}')
        await store.buffer_event("r1", '{"n": 2}')
        await store.buffer_event("r2", '{"n": 3}')
        assert await store.count_buffered_events("r1") == 2
        drained = await store.drain_buffered_events("r1")
        assert drained == ['{"n": 1}', '{"n": 2}']
        assert await store.count_buffered_events("r1") == 0
        assert await store.count_buffered_events("r2") == 1

        # Posted messages
        assert await store.get_posted_message("disc", "status:1") is None
        await store.set_posted_message("disc", "status:1", "msg-100")
        assert await store.get_posted_message("disc", "status:1") == "msg-100"
        await store.set_posted_message("disc", "status:1", "msg-200")
        assert await store.get_posted_message("disc", "status:1") == "msg-200"
        await store.delete_posted_message("disc", "status:1")
        assert await store.get_posted_message("disc", "status:1") is None

        # Run history
        await store.record_run(
            run_id="run-1",
            route_id="r1",
            trigger_mode="manual",
            status="ok",
            events_in=2,
            messages_out=1,
            duration_ms=12.5,
        )
        hist = await store.get_run_history(limit=10, route_id="r1")
        assert len(hist) == 1
        assert hist[0]["run_id"] == "run-1"

        # Deduplication
        assert not await store.is_event_seen("edmc", "evt-1")
        await store.mark_event_seen("edmc", "evt-1")
        assert await store.is_event_seen("edmc", "evt-1")
        assert not await store.is_event_seen("other", "evt-1")
    finally:
        await store.close()
