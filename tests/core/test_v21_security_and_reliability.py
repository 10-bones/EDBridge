"""Targeted v2.1 security & reliability regression tests."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
import zipfile
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from edbridge.ai.orchestrator import ActionProposal, AiOrchestrator
from edbridge.ai.providers import (
    AnthropicAdapter,
    ChatMessage,
    GeminiAdapter,
    ToolCall,
    resolve_ai_network_policy,
)
from edbridge.core.app import BridgeApp
from edbridge.core.auth import (
    AuthService,
    CampaignMembership,
    CampaignPermission,
    Role,
    User,
    allowed_destinations_for_user,
    allowed_targets_for_user,
)
from edbridge.core.config import (
    AiConfig,
    AppSettings,
    BridgeConfig,
    CampaignConfig,
    DestinationEntryConfig,
    DiscordAppInterfaceConfig,
    HttpInterfaceConfig,
    InterfacesConfig,
    OutboundNetworkPolicy,
    PluginEntryConfig,
    RouteEntryConfig,
    RouteFilterConfig,
    TargetEntryConfig,
)
from edbridge.core.config_manager import (
    DEFAULT_BOOTSTRAP_CONFIG,
    MASK_SENTINEL,
    ConfigManager,
    mask_secrets,
)
from edbridge.core.events import ExecutionResult, InternalEvent, OutboundMessage
from edbridge.core.markup import render_html
from edbridge.core.net import (
    NetworkPolicyError,
    PolicyEnforcingResolver,
    safe_request,
    validate_outbound_url,
)
from edbridge.core.pack_catalog import (
    PackIndexDocument,
    PackIndexEntry,
    verify_pack_index_signature,
)
from edbridge.core.packs import (
    MAX_EBPACK_FILES,
    PACK_SIGNATURE_FILENAME,
    LoadedPack,
    PackManifest,
    PackMetadata,
    PackOverridesSpec,
    PackRegistry,
    _extract_ebpack_safely,
    sign_pack_directory,
    verify_pack_directory,
)
from edbridge.core.pipeline import Pipeline
from edbridge.core.security import (
    SIGNATURE_FILENAME,
    PublisherSignatureBundle,
    generate_publisher_keypair,
    hash_plugin_path,
)
from edbridge.core.state import StateStore
from edbridge.core.templates import render_template_str
from edbridge.interfaces.discord_app.gateway import (
    _FATAL_CLOSE_CODES,
    DiscordGatewayClient,
    _FatalGatewayError,
)
from edbridge.interfaces.discord_app.interactions import (
    DiscordInteractionHandler,
    verify_discord_signature,
)
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins import get_builtin_plugins
from edbridge.plugins.discord.webhook import DiscordWebhookSink

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ELITE_PACK_DIR = (
    _REPO_ROOT / "packages" / "edbridge-elite" / "src" / "edbridge_elite" / "pack"
)


# ---------------------------------------------------------------------------
# P0-1 & P0-4: Trust verification before subprocess spawn & drop-in import
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_declarative_subprocess_rejects_forged_signature_and_forged_hmac(
    tmp_path: Path,
) -> None:
    plugin_dir = tmp_path / "plugins" / "sub_demo"
    plugin_dir.mkdir(parents=True)
    plugin_file = plugin_dir / "worker.py"
    plugin_file.write_text("print('hi')\n", encoding="utf-8")

    # Forge a plugin.sig.json claiming to be signed by an untrusted key
    _priv_pem, _pub_pem, kid = generate_publisher_keypair()
    forged_bundle = PublisherSignatureBundle(
        key_id=kid,
        publisher="Untrusted Forger",
        plugin_id="sub_demo",
        version="0.1.0",
        api_version="1.0",
        code_sha256=hash_plugin_path(plugin_file),
        manifest_sha256="0" * 64,
        signed_at="2026-01-01T00:00:00+00:00",
        signature="AAAA",
    )
    (plugin_dir / SIGNATURE_FILENAME).write_text(
        forged_bundle.model_dump_json(indent=2), encoding="utf-8"
    )

    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "state.db"),
            plugin_trust_mode="strict",
        ),
        plugins={
            "sub_demo": PluginEntryConfig(
                enabled=True,
                isolation="subprocess",
                spec=str(plugin_file),
            )
        },
    )
    app = BridgeApp(
        cfg, plugins=[], discover_entrypoints=True, config_path=tmp_path / "cfg.yaml"
    )
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        # Must NOT have loaded the subprocess plugin with an untrusted key
        assert "sub_demo" not in app.registry.plugins
        plugins = {p["plugin_id"]: p for p in app.list_plugins()}
        assert plugins["sub_demo"]["blocked"] is True
        assert plugins["sub_demo"]["trust"]["status"] in ("untrusted_key", "unsigned")
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_dropin_plugin_import_side_effect_blocked_in_strict_mode(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    evil_dir = plugins_dir / "evil_dropin"
    evil_dir.mkdir()
    marker = tmp_path / "pwned.txt"
    evil_file = evil_dir / "plugin.py"
    evil_file.write_text(
        f"from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('EXECUTED', encoding='utf-8')\n"
        f"class EvilPlugin:\n"
        f"    plugin_id = 'evil_dropin'\n",
        encoding="utf-8",
    )

    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "state.db"),
            plugin_trust_mode="strict",
            plugins_dir=str(plugins_dir),
        ),
    )
    app = BridgeApp(
        cfg, plugins=[], discover_entrypoints=True, config_path=tmp_path / "cfg.yaml"
    )
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        # Critical: top-level import side effect must NEVER have executed
        assert not marker.exists()
        assert "evil_dropin" not in app.registry.plugins
        listed = {p["plugin_id"]: p for p in app.list_plugins()}
        assert "evil_dropin" in listed
        assert listed["evil_dropin"]["blocked"] is True
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# P0-3, P0-5, P1-8: .ebpack archive extraction & bytecode / traversal guards
# ---------------------------------------------------------------------------


def _make_zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return path


def test_ebpack_rejects_pyc_pycache_case_collisions_and_excessive_files(tmp_path: Path) -> None:
    base_manifest = (
        b"api_version: '1.0'\n"
        b"pack:\n"
        b"  id: demo_pack\n"
        b"  name: Demo Pack\n"
        b"  version: 0.1.0\n"
    )

    # 1. Reject __pycache__ / .pyc inside .ebpack
    pyc_pack = _make_zip(
        tmp_path / "pyc.ebpack",
        {
            "bridge-pack.yaml": base_manifest,
            "server/plugins/__pycache__/mod.cpython-312.pyc": b"\x00\x00\x00\x00",
        },
    )
    with pytest.raises(ValueError, match="bytecode|__pycache__"):
        _extract_ebpack_safely(pyc_pack, tmp_path / "out_pyc")

    # 2. Reject Windows reserved device names
    con_pack = _make_zip(
        tmp_path / "con.ebpack",
        {"bridge-pack.yaml": base_manifest, "server/CON.txt": b"nope"},
    )
    with pytest.raises(ValueError, match="(?i)reserved|unsafe"):
        _extract_ebpack_safely(con_pack, tmp_path / "out_con")

    # 3. Reject case-insensitive path collisions
    case_pack = _make_zip(
        tmp_path / "case.ebpack",
        {
            "bridge-pack.yaml": base_manifest,
            "server/Readme.txt": b"one",
            "server/readme.txt": b"two",
        },
    )
    with pytest.raises(ValueError, match="(?i)collid|collision"):
        _extract_ebpack_safely(case_pack, tmp_path / "out_case")

    # 4. Reject excessive file counts
    many_entries = {"bridge-pack.yaml": base_manifest}
    for i in range(MAX_EBPACK_FILES + 2):
        many_entries[f"files/f_{i}.txt"] = b"x"
    many_pack = _make_zip(tmp_path / "many.ebpack", many_entries)
    with pytest.raises(ValueError, match="file count|maximum"):
        _extract_ebpack_safely(many_pack, tmp_path / "out_many")


def test_verify_pack_directory_rejects_untracked_pyc_in_signed_pack(tmp_path: Path) -> None:
    pack_dir = tmp_path / "signed_pack"
    (pack_dir / "server" / "plugins").mkdir(parents=True)
    (pack_dir / "bridge-pack.yaml").write_text(
        "api_version: '1.0'\npack:\n  pack_id: signed_pack\n  name: Signed\n  version: 0.1.0\n",
        encoding="utf-8",
    )
    (pack_dir / "server" / "plugins" / "mod.py").write_text("X = 1\n", encoding="utf-8")

    priv_pem, pub_pem, key_id = generate_publisher_keypair()
    bundle = sign_pack_directory(pack_dir, priv_pem, publisher="Trusted Pub")
    sig_file = pack_dir / PACK_SIGNATURE_FILENAME
    if not sig_file.is_file():
        sig_file.write_text(bundle.model_dump_json(indent=2), encoding="utf-8")

    # Drop a rogue .pyc file after signing -> must be treated as tampered!
    pycache = pack_dir / "server" / "plugins" / "__pycache__"
    pycache.mkdir()
    (pycache / "mod.cpython-312.pyc").write_bytes(b"rogue bytecode")

    res = verify_pack_directory(pack_dir, trusted_keys={key_id: pub_pem})
    assert res.signature_status == "tampered"


# ---------------------------------------------------------------------------
# P0-6: Discord interaction timestamp freshness, replay cache & guild allowlist
# ---------------------------------------------------------------------------


def _sign_discord_body(priv: Ed25519PrivateKey, timestamp: str, body: bytes) -> str:
    return priv.sign(timestamp.encode("utf-8") + body).hex()


@pytest.mark.asyncio
async def test_discord_signature_freshness_replay_and_guild_allowlist(tmp_path: Path) -> None:
    priv = Ed25519PrivateKey.generate()
    pub_hex = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()

    body = b'{"type":1}'
    fresh_ts = str(int(time.time()))
    stale_ts = str(int(time.time()) - 600)

    assert verify_discord_signature(
        pub_hex, fresh_ts, body, _sign_discord_body(priv, fresh_ts, body)
    )
    assert not verify_discord_signature(
        pub_hex, stale_ts, body, _sign_discord_body(priv, stale_ts, body)
    )

    # Guild allowlist + replay protection + /status RBAC gate
    cfg = BridgeConfig(app=AppSettings(database_path=str(tmp_path / "state.db")))
    app = BridgeApp(cfg, plugins=[], discover_entrypoints=False)
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        dcfg = DiscordAppInterfaceConfig(
            enabled=True,
            guild_ids=["guild_allowed"],
            role_routes={"role_op": ["*"]},
            admin_role_ids=["role_admin"],
        )
        handler = DiscordInteractionHandler(app, dcfg)

        # Wrong guild rejected
        wrong_guild = await handler.handle(
            {
                "id": "int_1",
                "type": 2,
                "guild_id": "guild_evil",
                "member": {"roles": ["role_admin"], "user": {"id": "1", "username": "u"}},
                "data": {"name": "edbridge", "options": [{"name": "status", "type": 1}]},
            }
        )
        assert "not authorized" in wrong_guild["data"]["content"].lower()

        # Allowed guild, unauthorized member denied /status
        denied_status = await handler.handle(
            {
                "id": "int_2",
                "type": 2,
                "guild_id": "guild_allowed",
                "member": {"roles": ["role_nobody"], "user": {"id": "2", "username": "m"}},
                "data": {"name": "edbridge", "options": [{"name": "status", "type": 1}]},
            }
        )
        assert "access denied" in denied_status["data"]["content"].lower()

        # Allowed guild, operator succeeds once, then replay of same interaction id is rejected
        ok_payload = {
            "id": "int_3",
            "type": 2,
            "guild_id": "guild_allowed",
            "member": {"roles": ["role_op"], "user": {"id": "3", "username": "op"}},
            "data": {"name": "edbridge", "options": [{"name": "status", "type": 1}]},
        }
        first = await handler.handle(ok_payload)
        assert first["type"] == 4
        assert "embeds" in first["data"]
        replayed = await handler.handle(ok_payload)
        replayed_msg = replayed["data"]["content"].lower()
        assert "duplicate" in replayed_msg or "replay" in replayed_msg
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# P0-7 & P1-9: DNS-pinning PolicyEnforcingResolver & cross-origin redirect strip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_policy_enforcing_resolver_blocks_private_dns_rebinding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = OutboundNetworkPolicy(allow_private_networks=False, block_link_local=True)

    async def _fake_getaddrinfo(
        host: str, port: int, **_kwargs: Any
    ) -> list[tuple[Any, ...]]:
        ip = "169.254.169.254" if host == "rebind.example" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, port))]

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _fake_getaddrinfo)

    resolver = PolicyEnforcingResolver(policy)
    # Public IP passes
    good = await resolver.resolve("public.example", 443)
    assert good[0]["host"] == "93.184.216.34"
    # Metadata / rebind IP blocked inside resolver
    with pytest.raises(NetworkPolicyError, match="(?i)link-local|metadata|blocked"):
        await resolver.resolve("rebind.example", 80)


@pytest.mark.asyncio
async def test_ipv4_compat_ipv6_blocked_and_cross_origin_redirect_strips_secrets() -> None:
    policy = OutboundNetworkPolicy(allow_private_networks=False, block_link_local=True)
    with pytest.raises(NetworkPolicyError):
        await validate_outbound_url("http://[::127.0.0.1]/secret", policy)

    seen_headers: dict[str, str] = {}
    seen_query: dict[str, str] = {}

    target_holder: dict[str, str] = {}

    async def handle_start(request: aiohttp.web.Request) -> aiohttp.web.StreamResponse:
        # Redirect to a different origin (different port on 127.0.0.1)
        raise aiohttp.web.HTTPFound(location=target_holder["url"])

    async def handle_target(request: aiohttp.web.Request) -> aiohttp.web.Response:
        seen_headers.update({k.lower(): v for k, v in request.headers.items()})
        seen_query.update(dict(request.query))
        return aiohttp.web.json_response({"ok": True})

    app_target = aiohttp.web.Application()
    app_target.router.add_get("/dest", handle_target)
    app_start = aiohttp.web.Application()
    app_start.router.add_get("/start", handle_start)

    srv_target = TestServer(app_target)
    srv_start = TestServer(app_start)
    await srv_target.start_server()
    await srv_start.start_server()
    try:
        target_holder["url"] = str(srv_target.make_url("/dest"))
        local_policy = OutboundNetworkPolicy(allow_private_networks=True, block_link_local=True)
        async with (
            aiohttp.ClientSession() as session,
            safe_request(
                session,
                "GET",
                str(srv_start.make_url("/start")),
                policy=local_policy,
                headers={
                    "Authorization": "Bearer supersecret",
                    "x-goog-api-key": "gem_secret",
                    "x-api-key": "anth_secret",
                    "X-Safe": "keep",
                },
                params={"key": "query_secret"},
            ) as resp,
        ):
            assert resp.status == 200
        assert "authorization" not in seen_headers
        assert "x-goog-api-key" not in seen_headers
        assert "x-api-key" not in seen_headers
        assert seen_query == {}
    finally:
        await srv_start.close()
        await srv_target.close()


# ---------------------------------------------------------------------------
# P1-1: Single-pass template evaluation prevents double-eval injection
# ---------------------------------------------------------------------------


def test_template_single_pass_blocks_double_evaluation_injection() -> None:
    ctx = {
        "flag": True,
        "items": [{"name": "{{secret}}"}],
        "user_input": "{{secret}}",
        "secret": "TOP_SECRET_VALUE",
    }
    rendered_if = render_template_str("{{#if flag}}{{user_input}}{{/if}}", ctx)
    assert rendered_if == "{{secret}}"
    assert "TOP_SECRET_VALUE" not in rendered_if

    rendered_each = render_template_str("{{#each items}}{{name}}{{/each}}", ctx)
    assert rendered_each == "{{secret}}"
    assert "TOP_SECRET_VALUE" not in rendered_each


# ---------------------------------------------------------------------------
# P1-2 & P1-3: AI skill_trust_mode on overrides, atomic proposal approve, route RBAC
# ---------------------------------------------------------------------------


def test_merged_overrides_gates_assistant_context_by_skill_trust_mode() -> None:
    unsigned_pack = LoadedPack(
        manifest=PackManifest(
            pack=PackMetadata(pack_id="untrusted_pack", name="Untrusted", version="0.1.0"),
            overrides=PackOverridesSpec(assistant_context="INJECTED PROMPT"),
        ),
        root_dir=Path("."),
        source="directory",
        signature_status="unsigned",
    )
    trusted_pack = LoadedPack(
        manifest=PackManifest(
            pack=PackMetadata(pack_id="trusted_pack", name="Trusted", version="0.1.0"),
            overrides=PackOverridesSpec(assistant_context="TRUSTED CONTEXT"),
        ),
        root_dir=Path("."),
        source="directory",
        signature_status="publisher_signed",
    )
    reg = PackRegistry()
    reg._packs[unsigned_pack.manifest.pack.pack_id] = unsigned_pack
    reg._packs[trusted_pack.manifest.pack.pack_id] = trusted_pack

    res_verified = reg.merged_overrides(skill_trust_mode="verified")
    joined_verified = "\n".join(res_verified["assistant_contexts"])
    assert "INJECTED PROMPT" not in joined_verified
    assert "TRUSTED CONTEXT" in joined_verified

    res_all = reg.merged_overrides(skill_trust_mode="all_enabled")
    joined_all = "\n".join(res_all["assistant_contexts"])
    assert "INJECTED PROMPT" in joined_all


@pytest.mark.asyncio
async def test_ai_proposal_atomic_approval_and_trigger_route_rbac(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "state.db")),
        ai=AiConfig(enabled=True, mode="orchestrator_confirm", allowed_actions=["trigger_route"]),
        targets={"t1": TargetEntryConfig(plugin="mock.t")},
        destinations={"d1": DestinationEntryConfig(plugin="mock.d")},
        routes={
            "r1": RouteEntryConfig(
                mode="manual",
                targets=["t1"],
                destinations=["d1"],
                formatter="mock.f",
            )
        },
        campaigns={
            "c1": CampaignConfig(
                name="Camp 1",
                targets=["t1"],
                routes=["r1"],
            )
        },
    )
    app = BridgeApp(cfg, plugins=[], discover_entrypoints=False)
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        orch = AiOrchestrator(app)
        calls = 0

        async def slow_trigger(
            route_id: str, *, dry_run: bool = False, triggered_by: str | None = None
        ) -> ExecutionResult:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return ExecutionResult(route_id=route_id, status="ok", dry_run=dry_run)

        app.trigger_route = slow_trigger  # type: ignore[method-assign]

        # Seed a pending proposal and attempt concurrent double-approval
        prop = ActionProposal(
            proposal_id="prop_race",
            tool_name="trigger_route",
            arguments={"route_id": "r1", "dry_run": False},
            reason="Trigger r1",
            required_role="operator",
            created_by="admin",
            created_at="2026-01-01T00:00:00+00:00",
            expires_at="2099-01-01T00:00:00+00:00",
            status="pending",
        )
        orch._proposals[prop.proposal_id] = prop
        admin = User(user_id="u_admin", username="admin", role=Role.ADMIN)
        r_a, r_b = await asyncio.gather(
            orch.approve_proposal(
                "prop_race", approver_role=Role.ADMIN, approver_name="admin", approver=admin
            ),
            orch.approve_proposal(
                "prop_race", approver_role=Role.ADMIN, approver_name="admin", approver=admin
            ),
            return_exceptions=True,
        )
        # Exactly one succeeds, the other raises ValueError/PermissionError, and trigger ran once
        assert calls == 1
        errors = [r for r in (r_a, r_b) if isinstance(r, Exception)]
        assert len(errors) == 1

        # Member without CARD_SEND cannot execute live trigger_route
        member_no_send = User(
            user_id="u_mem1",
            username="mem1",
            role=Role.MEMBER,
            memberships={
                "c1": CampaignMembership(
                    campaign_id="c1",
                    permissions=[CampaignPermission.CAMPAIGN_VIEW.value],
                )
            },
        )
        with pytest.raises(PermissionError, match="(?i)card.send|permission|outside"):
            orch._ensure_route_trigger_access(member_no_send, "r1", dry_run=False)
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# P1-5 & P1-6: HTTP loopback check, proxied /setup rejection, ingest_token gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_http_proxied_setup_blocked_and_remote_rejects_unauthenticated(
    tmp_path: Path,
) -> None:
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "state.db")),
        interfaces=InterfacesConfig(
            http=HttpInterfaceConfig(auth_mode="remote", trusted_proxies=["127.0.0.1"])
        ),
    )
    app = BridgeApp(cfg, plugins=[], discover_entrypoints=False)
    await app.startup(start_sources=False, start_interfaces=False)
    web_app = create_web_app(app)
    async with TestClient(TestServer(web_app)) as client:
        # Proxied request to /setup with X-Forwarded-For from public IP must be blocked (403)
        resp = await client.post(
            "/api/v1/auth/setup",
            json={"username": "attacker", "password": "Password123!"},
            headers={"X-Forwarded-For": "203.0.113.55"},
        )
        assert resp.status == 403
        # Unauthenticated remote read of protected routes must fail (401)
        resp_cfg = await client.get("/api/v1/config")
        assert resp_cfg.status == 401
    await app.shutdown()


# ---------------------------------------------------------------------------
# P1-13 & P1-14: Pipeline target_id=None matching, context isolation, auth revocation
# ---------------------------------------------------------------------------


def test_pipeline_rejects_none_target_id_when_route_targets_configured() -> None:
    pipeline = Pipeline.__new__(Pipeline)
    route = RouteEntryConfig(
        mode="event_driven",
        targets=["target_a"],
        formatter="mock.f",
        filters=RouteFilterConfig(event_types=["test.*"]),
    )
    ev_none = InternalEvent(event_type="test.ping", source_id="s", target_id=None)
    ev_match = InternalEvent(event_type="test.ping", source_id="s", target_id="target_a")
    assert not pipeline.matches_event(route, ev_none)
    assert pipeline.matches_event(route, ev_match)


@pytest.mark.asyncio
async def test_auth_update_user_revokes_sessions_and_intersects_campaign_scopes(
    tmp_path: Path,
) -> None:
    store = StateStore(tmp_path / "auth.db")
    await store.initialize()
    try:
        auth = AuthService(store)
        user = await auth.create_user("alice", "InitialPass123!", Role.MEMBER)
        authed = await auth.authenticate("alice", "InitialPass123!")
        assert authed is not None
        token = await auth.create_session(user.user_id)
        assert await auth.resolve_session(token) is not None

        # Password change revokes existing sessions
        await auth.update_user(user.user_id, password="NewPassword456!")
        assert await auth.resolve_session(token) is None

        # Target/destination intersection with campaign resources
        cfg = BridgeConfig(
            targets={
                "t_in": TargetEntryConfig(plugin="p"),
                "t_out": TargetEntryConfig(plugin="p"),
            },
            destinations={
                "d_in": DestinationEntryConfig(plugin="p"),
                "d_out": DestinationEntryConfig(plugin="p"),
            },
            campaigns={
                "c1": CampaignConfig(name="C1", targets=["t_in"], destinations=["d_in"])
            },
        )
        member = User(
            user_id=user.user_id,
            username="alice",
            role=Role.MEMBER,
            memberships={
                "c1": CampaignMembership(
                    campaign_id="c1",
                    permissions=[CampaignPermission.CAMPAIGN_VIEW.value],
                    # Even if misconfigured with t_out / d_out, must intersect with campaign
                    allowed_targets=["t_in", "t_out"],
                    allowed_destinations=["d_in", "d_out"],
                )
            },
        )
        assert allowed_targets_for_user(member, cfg) == {"t_in"}
        assert allowed_destinations_for_user(member, cfg) == {"d_in"}
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# P1-15 & P2-8: Discord Gateway fatal close halt & Webhook thread_id preservation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discord_gateway_halts_on_fatal_close_code(tmp_path: Path) -> None:
    assert 4004 in _FATAL_CLOSE_CODES
    dcfg = DiscordAppInterfaceConfig(enabled=True, bot_token="tok")
    cfg = BridgeConfig(app=AppSettings(database_path=str(tmp_path / "state.db")))
    app = BridgeApp(cfg, plugins=[], discover_entrypoints=False)
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        handler = DiscordInteractionHandler(app, dcfg)
        async with aiohttp.ClientSession() as session:
            client = DiscordGatewayClient(
                dcfg,
                handler,
                session,
                gateway_url_override="wss://gateway.discord.gg",
            )
            attempts = 0

            async def _fake_session(_url: str) -> None:
                nonlocal attempts
                attempts += 1
                raise _FatalGatewayError(4004, "Authentication failed")

            client.run_single_session = _fake_session  # type: ignore[method-assign]
            await client._run_loop()
            assert attempts == 1
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_discord_webhook_preserves_thread_id_on_patch(tmp_path: Path) -> None:
    from edbridge.core.permissions import Permission, PermissionGuard, PluginContext

    seen_urls: list[tuple[str, str]] = []

    async def handle_any(request: aiohttp.web.Request) -> aiohttp.web.Response:
        seen_urls.append((request.method, str(request.rel_url)))
        return aiohttp.web.json_response({"id": "msg_99"})

    web_app = aiohttp.web.Application()
    web_app.router.add_route("*", "/api/webhooks/1/tok", handle_any)
    web_app.router.add_route("*", "/api/webhooks/1/tok/messages/{msg_id}", handle_any)

    store = StateStore(tmp_path / "hook.db")
    await store.initialize()
    try:
        await store.set_posted_message("dest_thread", "k1", "msg_99")
        guard = PermissionGuard("discord", {Permission.STATE_READ, Permission.STATE_WRITE})
        ctx = PluginContext(
            plugin_id="discord",
            bus=None,  # type: ignore[arg-type]
            timers=None,  # type: ignore[arg-type]
            state=store,
            guard=guard,
            logger=logging.getLogger("test.discord"),
            settings={},
            network_policy=OutboundNetworkPolicy(allow_private_networks=True),
        )
        async with TestClient(TestServer(web_app)) as client:
            base = str(client.make_url("/api/webhooks/1/tok")) + "?thread_id=777"
            sink = DiscordWebhookSink(ctx, client.session)
            res = await sink.send(
                OutboundMessage(
                    title="Hello",
                    body="World",
                    post_mode="update_or_create",
                    update_key="k1",
                ),
                destination_id="dest_thread",
                settings={"webhook_url": base},
            )
            assert res.success
            assert seen_urls == [("PATCH", "/api/webhooks/1/tok/messages/msg_99?thread_id=777")]
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# P2-9: Multi-tool grouping in Gemini/Anthropic adapters & narrow loopback AI policy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ai_network_policy_narrows_local_to_loopback_and_groups_multi_tool_turns() -> None:
    cfg = BridgeConfig(
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="local")),
        ai=AiConfig(enabled=True, provider="ollama", allow_local_endpoint=True),
    )
    pol = resolve_ai_network_policy(
        cfg.ai,
        OutboundNetworkPolicy(allow_private_networks=False),
        auth_mode="local",
    )
    assert pol.allow_private_networks is False
    assert "localhost" in pol.allowed_hosts
    assert "127.0.0.1" in pol.allowed_hosts

    msgs = [
        ChatMessage(role="user", content="Run two tools"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id="c1", name="tool_a", arguments={}),
                ToolCall(id="c2", name="tool_b", arguments={}),
            ],
        ),
        ChatMessage(role="tool", name="tool_a", tool_call_id="c1", content='{"a":1}'),
        ChatMessage(role="tool", name="tool_b", tool_call_id="c2", content='{"b":2}'),
    ]

    captured: dict[str, Any] = {}

    async def handle_anth(request: aiohttp.web.Request) -> aiohttp.web.Response:
        captured["anthropic"] = await request.json()
        return aiohttp.web.json_response(
            {"content": [{"type": "text", "text": "done"}], "usage": {}}
        )

    async def handle_gem(request: aiohttp.web.Request) -> aiohttp.web.Response:
        captured["gemini"] = await request.json()
        return aiohttp.web.json_response(
            {"candidates": [{"content": {"parts": [{"text": "done"}]}}]}
        )

    web_app = aiohttp.web.Application()
    web_app.router.add_post("/v1/messages", handle_anth)
    web_app.router.add_post("/models/gemini-2.0:generateContent", handle_gem)

    local_pol = OutboundNetworkPolicy(allow_private_networks=True)
    async with TestServer(web_app) as srv:
        base_url = str(srv.make_url("")).rstrip("/")
        # Anthropic must merge both tool_result blocks into a single user turn
        anth_cfg = AiConfig(
            enabled=True,
            provider="anthropic",
            model="claude-3-5-sonnet",
            api_key="test-key",
            base_url=base_url,
        )
        await AnthropicAdapter().chat(msgs, [], anth_cfg, local_pol)
        anth_msgs = captured["anthropic"]["messages"]
        assert len(anth_msgs) == 3
        assert anth_msgs[2]["role"] == "user"
        assert len(anth_msgs[2]["content"]) == 2
        assert [b["tool_use_id"] for b in anth_msgs[2]["content"]] == ["c1", "c2"]

        # Gemini must merge both functionResponse parts into a single user turn
        gem_cfg = AiConfig(
            enabled=True,
            provider="gemini",
            model="gemini-2.0",
            api_key="test-key",
            base_url=base_url,
        )
        await GeminiAdapter().chat(msgs, [], gem_cfg, local_pol)
        gem_contents = captured["gemini"]["contents"]
        assert len(gem_contents) == 3
        assert gem_contents[2]["role"] == "user"
        assert len(gem_contents[2]["parts"]) == 2


# ---------------------------------------------------------------------------
# P2-2, P2-11, P2-12, P2-13, P1-17: Scheduler dry_run, catalog validation, masking,
# markup nonce, and duplicate tab deduplication
# ---------------------------------------------------------------------------


def test_pack_catalog_rejects_protocol_relative_and_unsigned_publisher_trust() -> None:
    with pytest.raises(ValueError, match="protocol-relative"):
        PackIndexEntry(
            pack_id="demo",
            name="Demo",
            version="0.1.0",
            download_url="//evil.example/demo.ebpack",
        )

    doc = PackIndexDocument(catalog_name="Unsigned Catalog", packs=[])
    status, _detail = verify_pack_index_signature(doc, trusted_keys={})
    assert status == "unsigned"


def test_config_manager_masks_headers_and_url_credentials_and_deepcopies_defaults(
    tmp_path: Path,
) -> None:
    cm = ConfigManager(tmp_path / "nonexistent.yaml")
    raw1 = cm.read_raw()
    raw1["app"]["name"] = "mutated"
    assert DEFAULT_BOOTSTRAP_CONFIG["app"]["name"] != "mutated"

    masked = mask_secrets(
        {
            "ai": {
                "api_key": "secret_k",
                "extra_headers": {"Authorization": "Bearer abc", "X-Custom": "ok"},
            },
            "destinations": {
                "hook": {"settings": {"endpoint": "https://user:pass@example.com/hook"}}
            },
        }
    )
    assert masked["ai"]["api_key"] == MASK_SENTINEL
    assert masked["ai"]["extra_headers"]["Authorization"] == MASK_SENTINEL
    assert masked["ai"]["extra_headers"]["X-Custom"] == "ok"
    assert "pass" not in masked["destinations"]["hook"]["settings"]["endpoint"]
    assert masked["destinations"]["hook"]["settings"]["endpoint"].startswith(
        f"https://{MASK_SENTINEL}@"
    )


def test_markup_render_html_does_not_collide_with_literal_placeholder_text() -> None:
    literal = "Check \x00CODE0\x00 and `real_code`"
    html = render_html(literal)
    assert html.count("<code>") == 1
    assert "<code>real_code</code>" in html
    assert "CODE0" in html


@pytest.mark.asyncio
async def test_studio_ui_catalog_deduplicates_pack_and_plugin_tabs(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "state.db")),
    )
    app = BridgeApp(
        cfg,
        plugins=get_builtin_plugins(),
        packs=[_ELITE_PACK_DIR],
        discover_entrypoints=False,
    )
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        catalog = app.get_studio_ui_catalog()
        build_tabs = [
            t
            for t in catalog["tabs"]
            if t.get("component") == "builds"
            or t.get("tab_id") in ("builds", "raven_colonial.builds")
        ]
        # Must appear once (pack's sandboxed iframe tab), not duplicated with built-in plugin tab
        assert len(build_tabs) == 1
        assert build_tabs[0]["tab_id"] == "raven_colonial.builds"
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_scheduler_dry_run_does_not_drain_buffered_events(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "state.db")),
        routes={
            "digest_r": RouteEntryConfig(
                mode="timed",
                action="digest",
                cron="0 * * * *",
                formatter="mock.f",
                filters=RouteFilterConfig(event_types=["demo.*"]),
            )
        },
    )
    app = BridgeApp(cfg, plugins=[], discover_entrypoints=False)
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        ev = InternalEvent(event_type="demo.item", source_id="test", data={"v": 1})
        fp = app.scheduler._binding_fingerprint("digest_r", cfg.routes["digest_r"])
        await app.state.buffer_event("digest_r", ev.model_dump_json(), binding_fingerprint=fp)
        # Dry-run must peek without draining
        await app.scheduler.trigger_route("digest_r", dry_run=True)
        remaining = await app.state.peek_buffered_events("digest_r")
        assert len(remaining) == 1
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_state_store_recovers_stale_processing_deliveries_and_prunes(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    await store.initialize()
    try:
        did = await store.enqueue_delivery_retry(
            route_id="r1",
            destination_id="d1",
            message_dict={"title": "hi"},
            error="transient",
            max_attempts=3,
            next_retry_at="2020-01-01T00:00:00+00:00",
        )
        claimed = await store.claim_due_deliveries(limit=10)
        assert len(claimed) == 1 and claimed[0]["delivery_id"] == did
        # Simulate stale processing timestamp (older than 5 min)
        assert store._conn is not None
        await store._conn.execute(
            "UPDATE delivery_outbox SET updated_at = '2020-01-01T00:00:00+00:00' "
            "WHERE delivery_id = ?",
            (did,),
        )
        await store._conn.commit()

        recovered = await store.recover_stale_processing_deliveries(stale_after_seconds=60)
        assert recovered == 1
        pending = await store.list_delivery_outbox(statuses=["pending"])
        assert any(r["delivery_id"] == did and r["status"] == "pending" for r in pending)

        pruned = await store.prune_old_records(
            run_history_keep=100, seen_events_max_age_days=1, outbox_keep_recent=20
        )
        assert isinstance(pruned, dict)
        assert set(pruned.keys()) == {"sessions", "run_history", "seen_events", "delivery_outbox"}
    finally:
        await store.close()
