"""Unit tests for the EDMC companion plugin spool and background sender."""

import json as _json
import sys
import time
from pathlib import Path
from typing import Any

# Allow importing the standalone EDMC plugin modules directly
_EDMC_DIR = str(Path("edmc_plugin/EDBridge").resolve())
if _EDMC_DIR not in sys.path:
    sys.path.insert(0, _EDMC_DIR)

from edbridge_sender import EventSender, SenderConfig  # noqa: E402
from edbridge_spool import EventSpool, make_event_id  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code: int, body: dict[str, Any] | None = None) -> None:
        self.status_code = status_code
        self._body = body or {}

    def json(self) -> dict[str, Any]:
        return self._body


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[tuple[str, str, dict[str, Any] | None, dict[str, str]]] = []

    def post(
        self,
        url: str,
        json: dict[str, Any] | None = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 10,
    ) -> _FakeResponse:
        parsed = json if json is not None else (_json.loads(data.decode("utf-8")) if data else None)
        self.requests.append(("POST", url, parsed, headers or {}))
        return self._responses.pop(0) if self._responses else _FakeResponse(200)

    def get(
        self, url: str, headers: dict[str, str] | None = None, timeout: int = 5
    ) -> _FakeResponse:
        self.requests.append(("GET", url, None, headers or {}))
        return self._responses.pop(0) if self._responses else _FakeResponse(200)


def test_event_spool_fifo_and_stable_hash(tmp_path: Path) -> None:
    id1 = make_event_id("F1", {"event": "Docked", "MarketID": 42})
    id2 = make_event_id("F1", {"MarketID": 42, "event": "Docked"})
    assert id1 == id2

    spool = EventSpool(str(tmp_path / "spool.db"), max_items=2)
    spool.enqueue({"n": 1})
    spool.enqueue({"n": 2})
    spool.enqueue({"n": 3})
    assert spool.count() == 2
    rows = spool.peek(10)
    assert [r[1]["n"] for r in rows] == [2, 3]
    spool.delete([rows[0][0]])
    assert spool.count() == 1
    spool.close()


def test_sender_batches_and_stops_on_401(tmp_path: Path) -> None:
    spool = EventSpool(str(tmp_path / "sender.db"))
    session = _FakeSession([_FakeResponse(200, {"ok": True}), _FakeResponse(401)])
    auth_errors: list[str] = []

    cfg = SenderConfig(
        url="http://127.0.0.1:8765",
        token="tok",
        auto_record=False,
        auto_post=True,
        signed_session=False,
    )
    sender = EventSender(
        spool,
        cfg,
        lambda: session,
        on_auth_error=auth_errors.append,
        batch_size=10,
        batch_wait_seconds=0.02,
    )
    sender.enqueue(
        {
            "cmdr": "Alice",
            "fid": "F1",
            "auto_record": False,
            "auto_post": True,
            "event": {"event_id": "1"},
        }
    )
    sender.enqueue(
        {
            "cmdr": "Alice",
            "fid": "F1",
            "auto_record": False,
            "auto_post": True,
            "event": {"event_id": "2"},
        }
    )
    sender.start()
    try:
        deadline = time.time() + 2.0
        while spool.count() > 0 and time.time() < deadline:
            time.sleep(0.02)
        assert spool.count() == 0
        assert len(session.requests) == 1
        assert len(session.requests[0][2]["events"]) == 2  # type: ignore[index]

        # Next enqueue hits 401 -> stops retrying and records auth error
        sender.enqueue(
            {
                "cmdr": "Alice",
                "fid": "F1",
                "auto_record": True,
                "auto_post": True,
                "event": {"event_id": "3"},
            }
        )
        deadline = time.time() + 2.0
        while not auth_errors and time.time() < deadline:
            time.sleep(0.02)
        assert len(auth_errors) == 1
        assert spool.count() == 1
    finally:
        sender.stop()
        spool.close()


def test_sender_performs_signed_session_handshake(tmp_path: Path) -> None:
    spool = EventSpool(str(tmp_path / "sender_signed.db"))
    session = _FakeSession(
        [
            _FakeResponse(
                200,
                {
                    "ok": True,
                    "session_id": "ing_test123",
                    "session_key": "ab" * 32,
                    "expires_at": int(time.time()) + 3600,
                },
            ),
            _FakeResponse(200, {"ok": True}),
        ]
    )
    cfg = SenderConfig(url="http://127.0.0.1:8765", token="tok", signed_session=True)
    sender = EventSender(spool, cfg, lambda: session, batch_size=10, batch_wait_seconds=0.02)
    sender.enqueue(
        {"cmdr": "Alice", "fid": "F1", "auto_record": False, "auto_post": True, "event": {"id": 1}}
    )
    sender.start()
    try:
        deadline = time.time() + 2.0
        while spool.count() > 0 and time.time() < deadline:
            time.sleep(0.02)
        assert spool.count() == 0
        assert len(session.requests) == 2
        assert session.requests[0][1].endswith("/api/v1/ingest/handshake")
        assert session.requests[1][1].endswith("/api/v1/ingest/events")
        signed_hdrs = session.requests[1][3]
        assert signed_hdrs["X-EDBridge-Session"] == "ing_test123"
        assert signed_hdrs["X-EDBridge-Signature"].startswith("sha256=")
        assert "Authorization" not in signed_hdrs
    finally:
        sender.stop()
        spool.close()


def test_edmc_companion_byte_for_byte_parity() -> None:
    """Single source of truth guard: edmc_plugin/EDBridge and the Elite pack copy must match."""
    repo_root = Path(__file__).resolve().parents[2]
    src_dir = repo_root / "edmc_plugin" / "EDBridge"
    pack_dir = (
        repo_root
        / "packages"
        / "edbridge-elite"
        / "src"
        / "edbridge_elite"
        / "pack"
        / "data"
        / "companions"
        / "edmc"
    )
    assert src_dir.is_dir(), f"Missing {src_dir}"
    assert pack_dir.is_dir(), f"Missing {pack_dir}"

    ignored_names = {"__pycache__", ".DS_Store", "Thumbs.db"}
    ignored_suffixes = {".pyc", ".pyo", ".db", ".db-wal", ".db-shm", ".log"}

    def _collect(root: Path) -> dict[str, bytes]:
        out: dict[str, bytes] = {}
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root)
            if any(part in ignored_names for part in rel.parts):
                continue
            if p.suffix.lower() in ignored_suffixes:
                continue
            out[rel.as_posix()] = p.read_bytes()
        return out

    src_map = _collect(src_dir)
    pack_map = _collect(pack_dir)
    assert src_map, "edmc_plugin/EDBridge should not be empty"
    assert set(src_map) == set(pack_map), (
        f"EDMC file list drift between {src_dir} and {pack_dir}: "
        f"only_in_src={sorted(set(src_map) - set(pack_map))}, "
        f"only_in_pack={sorted(set(pack_map) - set(src_map))}"
    )
    for rel_path, expected_bytes in src_map.items():
        assert pack_map[rel_path] == expected_bytes, (
            f"EDMC companion drift in '{rel_path}': "
            "keep edmc_plugin/EDBridge and "
            "packages/edbridge-elite/src/edbridge_elite/pack/data/companions/edmc in sync."
        )
