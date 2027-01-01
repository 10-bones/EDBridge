"""Tests for the standalone edbridge-matrix Bridge Pack (`matrix.room` live-edit sink)."""

from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from aiohttp import web
from aiohttp.test_utils import TestServer

from edbridge.core.app import BridgeApp
from edbridge.core.config import load_config
from edbridge.core.events import MessageField, MessageMedia, OutboundMessage
from edbridge.core.packs import (
    PACK_SIGNATURE_FILENAME,
    build_pack_archive,
    sign_pack_directory,
    verify_pack_directory,
)
from edbridge.core.security import generate_publisher_keypair
from edbridge.core.state import validate_external_message_id
from edbridge.plugins import get_core_plugins

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MATRIX_PACK_DIR = (
    _REPO_ROOT / "packages" / "edbridge-matrix" / "src" / "edbridge_matrix" / "pack"
)
_PLUGIN_FILE = (
    _MATRIX_PACK_DIR / "server" / "plugins" / "matrix_sink" / "plugin.py"
)


def _load_matrix_module() -> Any:
    spec = importlib.util.spec_from_file_location("edbridge_matrix_plugin_test", _PLUGIN_FILE)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_matrix_is_module_not_in_pure_core() -> None:
    core_ids = {p.plugin_id for p in get_core_plugins()}
    assert "matrix" not in core_ids
    assert "matrix_sink" not in core_ids


def test_matrix_payload_html_escaping_links_and_replace() -> None:
    mod = _load_matrix_module()
    msg = OutboundMessage(
        title="Alert <script>xss()</script>",
        description="Delivered **1,200t** — <img src=x onerror=alert(1)>",
        severity="warning",
        url="javascript:alert(1)",
        fields=[
            MessageField(name="Progress", value="80% **complete**"),
            MessageField(name="Owner", value="CMDR <Test>"),
        ],
        media=[
            MessageMedia(kind="image", url="javascript:bad()", alt_text="bad"),
            MessageMedia(kind="image", url="https://example.org/chart.png", alt_text="Chart"),
        ],
        tags=["ops", "colonization"],
        footer="ED-Bridge <Footer>",
    )

    content = mod.build_matrix_content(msg)
    assert content["msgtype"] == "m.notice"
    assert content["format"] == "org.matrix.custom.html"
    assert "<script>" not in content["formatted_body"]
    assert "&lt;script&gt;" in content["formatted_body"]
    assert "javascript:" not in content["formatted_body"]
    assert "javascript:" not in content["body"]
    assert "https://example.org/chart.png" in content["formatted_body"]
    assert "<strong>1,200t</strong>" in content["formatted_body"]
    assert "<code>WARN</code>" in content["formatted_body"]
    assert "[WARN] Alert <script>xss()</script>" in content["body"]

    # Valid http(s) title URL becomes a clickable anchor
    linked = mod.build_matrix_content(
        OutboundMessage(title="Status", url="https://status.example.org/live"),
        msgtype="m.text",
    )
    assert linked["msgtype"] == "m.text"
    assert 'href="https://status.example.org/live"' in linked["formatted_body"]

    # m.replace wraps m.new_content and points at original event_id
    rep = mod.build_matrix_replace_payload(msg, replaces_event_id="$orig_evt_1")
    assert rep["m.relates_to"] == {"rel_type": "m.replace", "event_id": "$orig_evt_1"}
    assert rep["m.new_content"] == content
    assert rep["body"].startswith("* ")
    assert rep["formatted_body"].startswith("* ")


def test_validate_external_message_id_accepts_matrix_event_ids() -> None:
    assert validate_external_message_id("$Rqnc-F-dvnEYJTyHq_iKxU2bZ1CI92-kuZq3a5lr5lg") == (
        "$Rqnc-F-dvnEYJTyHq_iKxU2bZ1CI92-kuZq3a5lr5lg"
    )
    assert validate_external_message_id("$143273582443PhrSn:example.org") == (
        "$143273582443PhrSn:example.org"
    )
    for bad in ("$", "$$abc", "$bad/path", "$bad?q=1", "$..", "$:", "$..."):
        with pytest.raises(ValueError, match="external_message_id"):
            validate_external_message_id(bad)


@pytest.mark.asyncio
async def test_matrix_pack_signed_install_create_live_edit_404_429_and_reconcile(
    tmp_path: Path,
) -> None:
    assert _MATRIX_PACK_DIR.is_dir()
    report = verify_pack_directory(_MATRIX_PACK_DIR, strict=False)
    assert report.ok is True, report.errors
    assert report.pack_id == "matrix"
    assert report.plugins_checked == ["matrix_sink"]

    # Mock Matrix homeserver
    received: list[dict[str, Any]] = []
    mode: dict[str, Any] = {"force_status": None, "drop": False}
    counter = {"n": 0}

    async def handle_put(request: web.Request) -> web.StreamResponse:
        assert request.headers.get("Authorization") == "Bearer mx_secret_token"
        room_id = request.match_info["room_id"]
        txn_id = request.match_info["txn_id"]
        payload = await request.json()
        received.append({"room_id": room_id, "txn_id": txn_id, "payload": payload})

        if mode["drop"]:
            assert request.transport is not None
            request.transport.close()
            raise ConnectionResetError("simulated drop")

        forced = mode["force_status"]
        if forced is not None:
            mode["force_status"] = None
            status_code, body = forced
            return web.json_response(body, status=status_code)

        counter["n"] += 1
        return web.json_response({"event_id": f"$evt_{counter['n']}:localhost"})

    async def handle_versions(_request: web.Request) -> web.Response:
        return web.json_response({"versions": ["r0.6.1", "v1.1", "v1.11"]})

    async def handle_whoami(request: web.Request) -> web.Response:
        assert request.headers.get("Authorization") == "Bearer mx_secret_token"
        return web.json_response({"user_id": "@edbridge:localhost"})

    mx_app = web.Application()
    mx_app.router.add_put(
        "/_matrix/client/v3/rooms/{room_id}/send/m.room.message/{txn_id}",
        handle_put,
    )
    mx_app.router.add_get("/_matrix/client/versions", handle_versions)
    mx_app.router.add_get("/_matrix/client/v3/account/whoami", handle_whoami)

    # Sign & archive edbridge-matrix as .ebpack
    staged = tmp_path / "matrix_src"
    shutil.copytree(_MATRIX_PACK_DIR, staged)
    priv_pem, pub_pem, key_id = generate_publisher_keypair()
    sig_bundle = sign_pack_directory(staged, priv_pem, publisher="ED-Bridge Contributors")
    (staged / PACK_SIGNATURE_FILENAME).write_text(
        sig_bundle.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    arc_path = tmp_path / "matrix.ebpack"
    build_pack_archive(staged, arc_path)

    async with TestServer(mx_app) as server:
        hs_url = str(server.make_url("")).rstrip("/")
        packs_dir = tmp_path / "packs"
        cfg_file = tmp_path / "config.yaml"
        cfg_file.write_text(
            yaml.safe_dump(
                {
                    "app": {
                        "database_path": str(tmp_path / "matrix.db"),
                        "packs_dir": str(packs_dir),
                        "plugin_trust_mode": "strict",
                        "network": {"allow_private_networks": True},
                    },
                    "interfaces": {"http": {"auth_mode": "local"}},
                    "destinations": {
                        "ops_matrix": {
                            "plugin": "matrix.room",
                            "settings": {
                                "homeserver_url": hs_url,
                                "room_id": "!opsroom:localhost",
                                "access_token": "mx_secret_token",
                                "max_retries": 1,
                            },
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        app = BridgeApp(
            load_config(cfg_file),
            config_path=cfg_file,
            plugins=get_core_plugins(),
            discover_entrypoints=False,
        )
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            await app.state.save_trusted_publisher(
                key_id=key_id, publisher="ED-Bridge Contributors", public_key_pem=pub_pem
            )
            install_res = await app.install_ebpack(arc_path.read_bytes())
            assert install_res["pack_id"] == "matrix"
            assert "matrix.room" in app.registry.sinks

            # Connector pack must NOT override neutral Studio branding/vocabulary
            ui = app.get_studio_ui_catalog()
            assert ui["branding"]["app_title"] == "Bridge Studio"
            assert ui["vocabulary"]["group"] == "Workspace"

            # Destination format spec declared & live-probeable
            fmt = app.get_destination_format("ops_matrix")
            assert fmt is not None
            assert fmt.supports_update is True
            probed = await app.probe_destination_format("ops_matrix")
            assert probed["format"]["source"] == "queried"
            assert "@edbridge:localhost" in probed["format"]["display_name"]

            # 1) Create initial live-updating card
            r1 = await app.pipeline.deliver_single(
                "ops_matrix",
                OutboundMessage(
                    title="Haul Progress",
                    description="Step **1**",
                    post_mode="update_or_create",
                    update_key="haul-card",
                ),
            )
            assert r1.success is True
            assert r1.updated is False
            assert r1.operation == "create"
            assert r1.external_message_id == "$evt_1:localhost"
            assert received[-1]["room_id"] == "!opsroom:localhost"
            assert "m.relates_to" not in received[-1]["payload"]

            # 2) Second delivery edits $evt_1:localhost in place via m.replace
            r2 = await app.pipeline.deliver_single(
                "ops_matrix",
                OutboundMessage(
                    title="Haul Progress",
                    description="Step **2**",
                    post_mode="update_or_create",
                    update_key="haul-card",
                ),
            )
            assert r2.success is True
            assert r2.updated is True
            assert r2.operation == "edit"
            assert r2.external_message_id == "$evt_1:localhost"
            assert received[-1]["payload"]["m.relates_to"] == {
                "rel_type": "m.replace",
                "event_id": "$evt_1:localhost",
            }
            assert "Step <strong>2</strong>" in (
                received[-1]["payload"]["m.new_content"]["formatted_body"]
            )

            # 3) Third edit STILL references original $evt_1:localhost per Matrix spec
            r3 = await app.pipeline.deliver_single(
                "ops_matrix",
                OutboundMessage(
                    title="Haul Progress",
                    description="Step **3**",
                    post_mode="update_or_create",
                    update_key="haul-card",
                ),
            )
            assert r3.success is True and r3.updated is True
            assert received[-1]["payload"]["m.relates_to"]["event_id"] == "$evt_1:localhost"

            # 4) Stale 404 M_NOT_FOUND on edit clears posted_messages and falls back to create
            mode["force_status"] = (
                404,
                {"errcode": "M_NOT_FOUND", "error": "Event not found"},
            )
            r4 = await app.pipeline.deliver_single(
                "ops_matrix",
                OutboundMessage(
                    title="Haul Progress",
                    description="Recreated",
                    post_mode="update_or_create",
                    update_key="haul-card",
                ),
            )
            assert r4.success is True
            assert r4.updated is False
            assert r4.operation == "create"
            assert r4.external_message_id == "$evt_4:localhost"
            assert (
                await app.state.get_posted_message("ops_matrix", "haul-card")
                == "$evt_4:localhost"
            )

            # 5) 429 M_LIMIT_EXCEEDED parses retry_after_ms into seconds
            mode["force_status"] = (
                429,
                {"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": 12500},
            )
            r5 = await app.pipeline.deliver_single(
                "ops_matrix",
                OutboundMessage(title="Rate limited"),
            )
            assert r5.success is False
            assert r5.retry_after_seconds == pytest.approx(12.5)

            # 6) Ambiguous connection drop on create -> uncertain, reconcilable with $event_id
            mode["drop"] = True
            try:
                r6 = await app.pipeline.deliver_single(
                    "ops_matrix",
                    OutboundMessage(
                        title="Ambiguous Card",
                        post_mode="update_or_create",
                        update_key="ambig-card",
                    ),
                )
            finally:
                mode["drop"] = False
            assert r6.success is False
            assert r6.disposition == "uncertain"
            assert r6.delivery_id is not None
            reconciled = await app.reconcile_delivery(
                r6.delivery_id,
                "mark_delivered",
                external_message_id="$evt_reconciled:localhost",
            )
            assert reconciled["ok"] is True
            assert reconciled["outcome"] == "delivered"
            assert reconciled["external_message_id_bound"] is True
            assert (
                await app.state.get_posted_message("ops_matrix", "ambig-card")
                == "$evt_reconciled:localhost"
            )
        finally:
            await app.shutdown()


@pytest.mark.asyncio
async def test_matrix_sink_validation_and_private_network_guard(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "app": {
                    "database_path": str(tmp_path / "guard.db"),
                    "network": {"allow_private_networks": False},
                },
                "interfaces": {"http": {"auth_mode": "local"}},
            }
        ),
        encoding="utf-8",
    )
    app = BridgeApp(
        load_config(cfg_file),
        config_path=cfg_file,
        plugins=get_core_plugins(),
        packs=[_MATRIX_PACK_DIR],
        discover_entrypoints=False,
    )
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        sink = app.registry.sinks["matrix.room"]
        msg = OutboundMessage(title="Test")

        # Invalid URL
        r_url = await sink.send(
            msg,
            destination_id="mx",
            settings={"homeserver_url": "ftp://bad", "room_id": "!a:b", "access_token": "tok"},
        )
        assert r_url.success is False and "homeserver_url" in (r_url.error or "")

        # Invalid room_id (missing leading '!')
        r_room = await sink.send(
            msg,
            destination_id="mx",
            settings={
                "homeserver_url": "https://matrix.example.org",
                "room_id": "general",
                "access_token": "tok",
            },
        )
        assert r_room.success is False and "room_id" in (r_room.error or "")

        # Missing access_token
        r_tok = await sink.send(
            msg,
            destination_id="mx",
            settings={
                "homeserver_url": "https://matrix.example.org",
                "room_id": "!room:example.org",
            },
        )
        assert r_tok.success is False and "access_token" in (r_tok.error or "")

        # Private/localhost blocked when allow_private_networks=False
        r_ssrf = await sink.send(
            msg,
            destination_id="mx",
            settings={
                "homeserver_url": "http://127.0.0.1:6167",
                "room_id": "!room:localhost",
                "access_token": "tok",
            },
        )
        assert r_ssrf.success is False
        assert "private" in (r_ssrf.error or "").lower() or "blocked" in (
            r_ssrf.error or ""
        ).lower()

        # Query, fragment, and userinfo rejected on homeserver_url
        for bad_hs in (
            "https://matrix.example.org?a=1",
            "https://matrix.example.org#frag",
            "https://u:p@matrix.example.org",
        ):
            r_bad_hs = await sink.send(
                msg,
                destination_id="mx",
                settings={
                    "homeserver_url": bad_hs,
                    "room_id": "!room:example.org",
                    "access_token": "tok",
                },
            )
            assert r_bad_hs.success is False and "homeserver_url" in (r_bad_hs.error or "")
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_matrix_proxy_404_preserves_state_deterministic_txn_and_retry_after_clamp(
    tmp_path: Path,
) -> None:
    from unittest.mock import patch

    import aiohttp

    received_txns: list[str] = []
    mode: dict[str, Any] = {"kind": "ok"}

    async def handle_put(request: web.Request) -> web.Response:
        received_txns.append(request.match_info["txn_id"])
        kind = mode["kind"]
        if kind == "proxy_404":
            return web.Response(status=404, text="<html>Not Found</html>", content_type="text/html")
        if kind == "room_404":
            return web.json_response(
                {"errcode": "M_NOT_FOUND", "error": "Room not found"}, status=404
            )
        if kind == "huge_429":
            return web.json_response(
                {"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": 1e20}, status=429
            )
        return web.json_response({"event_id": "$evt_keep:localhost"})

    mx_app = web.Application()
    mx_app.router.add_put(
        "/_matrix/client/v3/rooms/{room_id}/send/m.room.message/{txn_id}",
        handle_put,
    )

    async with TestServer(mx_app) as server:
        hs_url = str(server.make_url("")).rstrip("/")
        cfg_file = tmp_path / "config.yaml"
        cfg_file.write_text(
            yaml.safe_dump(
                {
                    "app": {
                        "database_path": str(tmp_path / "m2.db"),
                        "network": {"allow_private_networks": True},
                    },
                    "interfaces": {"http": {"auth_mode": "local"}},
                    "destinations": {
                        "mx": {
                            "plugin": "matrix.room",
                            "settings": {
                                "homeserver_url": hs_url,
                                "room_id": "!r:localhost",
                                "access_token": "tok",
                                "max_retries": 0,
                            },
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        app = BridgeApp(
            load_config(cfg_file),
            config_path=cfg_file,
            plugins=get_core_plugins(),
            packs=[_MATRIX_PACK_DIR],
            discover_entrypoints=False,
        )
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            # 1) Create card with idempotency_key -> deterministic create_txn
            r1 = await app.pipeline.deliver_single(
                "mx",
                OutboundMessage(
                    title="Card",
                    post_mode="update_or_create",
                    update_key="k1",
                    idempotency_key="idem-fixed-123",
                ),
            )
            assert r1.success is True
            assert await app.state.get_posted_message("mx", "k1") == "$evt_keep:localhost"

            sink = app.registry.sinks["matrix.room"]
            # Calling send directly twice with same idempotency_key produces the same txnId
            await sink.send(
                OutboundMessage(title="Idem", idempotency_key="idem-fixed-123"),
                destination_id="mx",
                settings={
                    "homeserver_url": hs_url,
                    "room_id": "!r:localhost",
                    "access_token": "tok",
                    "max_retries": 0,
                },
            )
            assert received_txns[-1] == received_txns[0]

            # 2) Proxy HTML 404 on edit MUST NOT wipe posted_messages
            mode["kind"] = "proxy_404"
            r_proxy = await app.pipeline.deliver_single(
                "mx",
                OutboundMessage(title="Card", post_mode="update_or_create", update_key="k1"),
            )
            assert r_proxy.success is False
            assert await app.state.get_posted_message("mx", "k1") == "$evt_keep:localhost"

            # 3) Missing-room 404 M_NOT_FOUND MUST NOT wipe posted_messages
            mode["kind"] = "room_404"
            r_room = await app.pipeline.deliver_single(
                "mx",
                OutboundMessage(title="Card", post_mode="update_or_create", update_key="k1"),
            )
            assert r_room.success is False
            assert await app.state.get_posted_message("mx", "k1") == "$evt_keep:localhost"

            # 4) Huge retry_after_ms is clamped and never crashes Pipeline._record_failure()
            mode["kind"] = "huge_429"
            r_rl = await app.pipeline.deliver_single("mx", OutboundMessage(title="Huge 429"))
            assert r_rl.success is False
            assert r_rl.retry_after_seconds == 86_400.0

            # 5) ClientOSError is classified as uncertain (not safe retry)
            with patch.object(
                aiohttp.ClientSession, "request", side_effect=aiohttp.ClientOSError("reset")
            ):
                r_os = await sink.send(
                    OutboundMessage(title="Drop"),
                    destination_id="mx",
                    settings={
                        "homeserver_url": hs_url,
                        "room_id": "!r:localhost",
                        "access_token": "tok",
                        "max_retries": 0,
                    },
                )
            assert r_os.success is False
            assert r_os.disposition == "uncertain"
        finally:
            await app.shutdown()
