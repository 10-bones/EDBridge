"""Studio & Admin REST routes (auth, setup, schemas, config CRUD, templates, preview)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import ipaddress
import json
import logging
import mimetypes
import os
import secrets
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import aiohttp
from aiohttp import web

from edbridge.ai.providers import AiProviderError
from edbridge.core.app import BridgeApp
from edbridge.core.auth import (
    CampaignPermission,
    Role,
    User,
    allowed_destinations_for_user,
    allowed_targets_for_user,
    campaigns_for_route,
    campaigns_for_template,
    can_access_destination,
    can_access_destination_with_permission,
    can_access_target_with_permission,
    generate_token,
    has_campaign_permission,
    parse_role,
    role_at_least,
    visible_campaign_ids,
)
from edbridge.core.backup import build_diagnostics_bundle, create_backup_bytes
from edbridge.core.config import (
    AiConfig,
    CampaignConfig,
    DiscordAppInterfaceConfig,
    OutboundNetworkPolicy,
    RouteEntryConfig,
    expand_env_tree,
)
from edbridge.core.config_manager import MASK_SENTINEL
from edbridge.core.events import InternalEvent, OutboundMessage, TriggerMode
from edbridge.core.net import NetworkPolicyError
from edbridge.core.pipeline import _sanitize_error_text
from edbridge.core.security import (
    OFFICIAL_PUBLISHER_KEY_ID,
    OFFICIAL_PUBLISHER_NAME,
    OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM,
    compute_public_key_id,
    get_official_publisher_key_info,
)
from edbridge.core.state import _run_cleanup_shielded
from edbridge.core.stream import format_sse_frame
from edbridge.core.templates import (
    ReportTemplate,
    TemplateBudgetExceededError,
    preview_template,
)
from edbridge.interfaces.discord_app.interactions import build_slash_commands
from edbridge.interfaces.discord_app.interface import DiscordAppInterface
from edbridge.interfaces.http.auth import check_control_auth

SESSION_COOKIE = "edbridge_session"
logger = logging.getLogger(__name__)


async def resolve_request_user(
    request: web.Request, bridge: BridgeApp, api_token: str
) -> User | None:
    """Resolve the authenticated user via session cookie, Bearer token, or local mode."""
    cookie = request.cookies.get(SESSION_COOKIE, "")
    if cookie:
        user = await bridge.auth.resolve_session(cookie)
        if user is not None:
            return user

    if api_token and check_control_auth(request, api_token):
        return User(user_id="api-token", username="api", role=Role.ADMIN)

    auth_mode = bridge.config.interfaces.http.auth_mode
    if auth_mode == "local" and not api_token:
        return User(user_id="local-admin", username="local", role=Role.ADMIN)

    return None


def register_studio_routes(app: web.Application, bridge: BridgeApp, api_token: str) -> None:
    """Register auth, setup wizard, schema catalog, template, and config CRUD routes."""
    _config_lock = bridge.config_lock
    _setup_lock = asyncio.Lock()
    _LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
    _PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Proto", "X-Real-IP", "Forwarded")

    def _is_loopback_remote(remote_ip: str) -> bool:
        clean = (remote_ip or "").strip()
        if not clean:
            return False
        if clean in _LOOPBACK:
            return True
        import ipaddress

        try:
            addr = ipaddress.ip_address(clean.strip("[]"))
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
            return addr.is_loopback
        except ValueError:
            return False

    def _is_trusted_proxy(remote_ip: str) -> bool:
        clean = (remote_ip or "").strip()
        if not clean:
            return False
        import ipaddress

        try:
            addr = ipaddress.ip_address(clean.strip("[]"))
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
        except ValueError:
            return False
        for entry in bridge.config.interfaces.http.trusted_proxies:
            raw_entry = entry.strip()
            if not raw_entry:
                continue
            try:
                net = ipaddress.ip_network(raw_entry, strict=False)
                if addr.version == net.version and addr in net:
                    return True
            except ValueError:
                continue
        return False

    def _is_secure_request(request: web.Request) -> bool:
        if request.secure:
            return True
        if _is_trusted_proxy((request.remote or "").strip()):
            return request.headers.get("X-Forwarded-Proto", "").strip().lower() == "https"
        return False

    def _effective_token() -> str:
        return bridge.config.interfaces.http.api_token or api_token

    _MAX_SIMULATE_BODY_BYTES = 1_048_576
    _MAX_PERSIST_BODY_BYTES = 524_288
    _MAX_TRIGGER_BODY_BYTES = 65_536

    def _has_env_interpolation_str(val: str) -> bool:
        """Strictly O(N) linear check for `${...}` environment-variable interpolation syntax."""
        idx = val.find("${")
        return idx != -1 and val.find("}", idx + 2) != -1

    def _contains_env_interpolation(obj: Any, _depth: int = 0) -> bool:
        if _depth > 64:
            return True
        if isinstance(obj, str):
            return _has_env_interpolation_str(obj)
        if isinstance(obj, (list, tuple)):
            return any(_contains_env_interpolation(item, _depth + 1) for item in obj)
        if isinstance(obj, dict):
            return any(
                _contains_env_interpolation(k, _depth + 1)
                or _contains_env_interpolation(v, _depth + 1)
                for k, v in obj.items()
            )
        return False

    async def _wait_ready_or_503() -> web.Response | None:
        try:
            await bridge.wait_runtime_ready()
        except RuntimeError:
            return web.json_response({"error": "Service temporarily unavailable"}, status=503)
        return None

    def _parse_strict_bool(
        body: dict[str, Any], key: str, default: bool
    ) -> tuple[bool, web.Response | None]:
        if key not in body:
            return default, None
        val = body[key]
        if not isinstance(val, bool):
            return False, web.json_response(
                {"error": f"'{key}' must be a JSON boolean"}, status=400
            )
        return val, None

    async def _read_bounded_json(
        request: web.Request,
        *,
        max_bytes: int = _MAX_SIMULATE_BODY_BYTES,
        allow_empty: bool = False,
    ) -> tuple[dict[str, Any] | None, web.Response | None]:
        if request.content_length is not None and request.content_length > max_bytes:
            return None, web.json_response(
                {"error": f"Request payload exceeds {max_bytes} byte limit"}, status=413
            )
        buf = bytearray()
        async for chunk in request.content.iter_chunked(65536):
            buf.extend(chunk)
            if len(buf) > max_bytes:
                return None, web.json_response(
                    {"error": f"Request payload exceeds {max_bytes} byte limit"}, status=413
                )
        if allow_empty and not buf.strip():
            return {}, None
        try:
            body = json.loads(buf.decode("utf-8"))
        except Exception:
            return None, web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return None, web.json_response({"error": "JSON object body required"}, status=400)
        return body, None

    async def _read_json(request: web.Request) -> tuple[dict[str, Any] | None, web.Response | None]:
        return await _read_bounded_json(request, max_bytes=_MAX_SIMULATE_BODY_BYTES)

    async def _require(request: web.Request, role: Role = Role.OPERATOR) -> User | web.Response:
        user = await resolve_request_user(request, bridge, _effective_token())
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        if not role_at_least(user.role, role):
            return web.json_response({"error": "Forbidden"}, status=403)
        return user

    async def _save_and_reload(
        mutate: Any,
        *,
        request: web.Request,
        min_role: Role,
        env_updates: dict[str, str] | None = None,
        include_config: bool | None = None,
        authorize: Any | None = None,
        after_reload: Any | None = None,
    ) -> web.Response:
        if bridge.config_manager is None:
            return web.json_response(
                {"error": "Config persistence is unavailable (no config_path)"}, status=501
            )
        async with _config_lock:
            fresh_user = await resolve_request_user(request, bridge, _effective_token())
            if fresh_user is None:
                return web.json_response({"error": "Unauthorized"}, status=401)
            if not role_at_least(fresh_user.role, min_role):
                return web.json_response({"error": "Forbidden"}, status=403)
            if authorize is not None:
                denied = authorize(fresh_user)
                if isinstance(denied, web.Response):
                    return denied
            if not fresh_user.is_admin() and env_updates:
                return web.json_response(
                    {"error": "Only admins may update environment variables"}, status=403
                )
            snap = bridge.config_manager.snapshot()
            prev_cfg = bridge.config
            raw = bridge.config_manager.read_raw()
            saved = False
            bridge._reload_skipped_teardown = False
            try:
                mutate(raw)
                new_cfg = bridge.config_manager.save_raw(raw, env_updates=env_updates)
                saved = True
                bridge._keep_closed_on_reload_error = True
                try:
                    await bridge.reload(new_cfg)
                finally:
                    bridge._keep_closed_on_reload_error = False
            except BaseException as exc:
                rollback_ok = not saved
                try:
                    bridge.config_manager.restore(snap)
                    if saved:
                        if bridge._reload_skipped_teardown:
                            rollback_ok = not bridge._runtime_degraded
                        else:
                            await _run_cleanup_shielded(bridge.reload(prev_cfg))
                            rollback_ok = True
                except BaseException:
                    logger.exception("Rollback failed after config reload error")
                    rollback_ok = False
                finally:
                    if not rollback_ok:
                        bridge._runtime_degraded = True
                        bridge._runtime_ready.set()
                if isinstance(exc, Exception):
                    return web.json_response({"error": str(exc)}, status=400)
                raise
            cleanup_warning: str | None = None
            if after_reload is not None:
                try:
                    await after_reload()
                except Exception as exc:
                    logger.exception("Post-reload cleanup hook failed")
                    cleanup_warning = _sanitize_error_text(str(exc)) or type(exc).__name__
            show_cfg = (
                fresh_user.is_admin()
                if include_config is None
                else include_config
            )
            payload: dict[str, Any] = {"ok": True}
            if cleanup_warning is not None:
                payload["warning"] = f"Post-reload buffer cleanup failed: {cleanup_warning}"
            if show_cfg:
                payload["config"] = bridge.config_manager.read_masked()
            return web.json_response(payload)

    # --- Auth & Setup ---

    async def handle_auth_status(request: web.Request) -> web.Response:
        user = await resolve_request_user(request, bridge, _effective_token())
        needs_setup = await bridge.needs_setup()
        payload: dict[str, Any] = {
            "auth_mode": bridge.config.interfaces.http.auth_mode,
            "needs_setup": needs_setup,
            "has_admin": await bridge.auth.has_any_admin(),
            "authenticated": user is not None,
            "user": user.model_dump(mode="json") if user else None,
        }
        ui_cat = bridge.get_studio_ui_catalog()
        payload["branding"] = ui_cat.get("branding", {})
        payload["vocabulary"] = ui_cat.get("vocabulary", {})
        if needs_setup or user is not None:
            payload["setup_fields"] = ui_cat["setup_fields"]
            payload["post_setup_hints"] = ui_cat["post_setup_hints"]
        if user is not None:
            dismissed = await bridge.is_packs_onboarding_dismissed()
            payload["packs_count"] = len(bridge.packs.packs)
            payload["packs_onboarding_dismissed"] = dismissed
            payload["packs_onboarding_needed"] = bool(
                user.is_admin() and len(bridge.packs.packs) == 0 and not dismissed
            )
        return web.json_response(payload)

    async def handle_setup(request: web.Request) -> web.Response:
        async with _setup_lock:
            if await bridge.auth.has_any_admin():
                return web.json_response({"error": "Admin already configured"}, status=409)
            remote_ip = (request.remote or "").strip()
            has_proxy_headers = any(request.headers.get(h, "").strip() for h in _PROXY_HEADERS)
            # Prevent unauthenticated remote/proxied setup takeover
            if bridge.config.interfaces.http.auth_mode == "local":
                caller = await resolve_request_user(request, bridge, _effective_token())
                if caller is None or not _is_loopback_remote(remote_ip) or has_proxy_headers:
                    return web.json_response(
                        {
                            "error": (
                                "Setup in local mode requires direct loopback access "
                                "(not via a reverse proxy) and valid auth"
                            )
                        },
                        status=403,
                    )
            else:
                # In remote mode before an admin exists, require direct loopback, valid API token,
                # or matching EDBRIDGE_SETUP_TOKEN env var (if configured).
                setup_env_token = os.environ.get("EDBRIDGE_SETUP_TOKEN", "").strip()
                provided_setup_tok = request.headers.get("X-EDBridge-Setup-Token", "").strip()
                has_valid_setup_tok = bool(
                    setup_env_token
                    and provided_setup_tok
                    and secrets.compare_digest(setup_env_token, provided_setup_tok)
                )
                eff_tok = _effective_token()
                has_api_tok = bool(eff_tok and check_control_auth(request, eff_tok))
                direct_loopback = _is_loopback_remote(remote_ip) and not has_proxy_headers
                if not (direct_loopback or has_api_tok or has_valid_setup_tok):
                    return web.json_response(
                        {
                            "error": (
                                "Initial remote setup requires direct loopback access, "
                                "a configured API token, or X-EDBridge-Setup-Token"
                            )
                        },
                        status=403,
                    )
            body, err = await _read_json(request)
            if err is not None or body is None:
                return err or web.json_response({"error": "Invalid JSON body"}, status=400)
            auth_mode = body.get("auth_mode", "local")
            env_updates: dict[str, str] = {}
            user_obj = None
            session_token = None

            if auth_mode == "remote" or (body.get("username") and body.get("password")):
                try:
                    user_obj = await bridge.auth.create_user(
                        str(body["username"]), str(body["password"]), role=Role.ADMIN
                    )
                    session_token = await bridge.auth.create_session(user_obj.user_id)
                except Exception as exc:
                    return web.json_response({"error": str(exc)}, status=400)

            ingest_token = str(body.get("ingest_token") or "").strip() or generate_token()
            if bridge.config_manager is not None:
                async with _config_lock:
                    snap = bridge.config_manager.snapshot()
                    prev_cfg = bridge.config
                    raw = bridge.config_manager.read_raw()
                    raw.setdefault("interfaces", {}).setdefault("http", {})["auth_mode"] = auth_mode
                    answers = {**body, "ingest_token": ingest_token}
                    for plugin in bridge.registry.plugins.values():
                        contrib = plugin.setup_contributions(answers)
                        if not contrib:
                            continue
                        for k, v in (contrib.get("env") or {}).items():
                            env_updates[str(k)] = str(v)
                        for section in ("plugins", "targets", "destinations", "destination_groups"):
                            entries = contrib.get(section)
                            if isinstance(entries, dict):
                                raw.setdefault(section, {}).update(entries)
                    saved = False
                    bridge._reload_skipped_teardown = False
                    try:
                        new_cfg = bridge.config_manager.save_raw(raw, env_updates=env_updates)
                        saved = True
                        await bridge.reload(new_cfg)
                    except BaseException as exc:
                        bridge.config_manager.restore(snap)
                        if saved and not bridge._reload_skipped_teardown:
                            with contextlib.suppress(BaseException):
                                await _run_cleanup_shielded(bridge.reload(prev_cfg))
                        if user_obj is not None:
                            with contextlib.suppress(BaseException):
                                await _run_cleanup_shielded(
                                    bridge.auth.delete_user(user_obj.user_id)
                                )
                        if isinstance(exc, Exception):
                            return web.json_response({"error": str(exc)}, status=400)
                        raise

            resp = web.json_response(
                {
                    "ok": True,
                    "ingest_token": ingest_token,
                    "user": user_obj.model_dump(mode="json") if user_obj else None,
                }
            )
            if session_token:
                resp.set_cookie(
                    SESSION_COOKIE,
                    session_token,
                    httponly=True,
                    secure=_is_secure_request(request),
                    samesite="Lax",
                    path="/",
                )
            return resp

    async def handle_login(request: web.Request) -> web.Response:
        body, err = await _read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        user = await bridge.auth.authenticate(
            str(body.get("username", "")), str(body.get("password", ""))
        )
        if user is None:
            return web.json_response({"error": "Invalid credentials"}, status=401)
        tok = await bridge.auth.create_session(user.user_id)
        resp = web.json_response({"ok": True, "user": user.model_dump(mode="json")})
        resp.set_cookie(
            SESSION_COOKIE,
            tok,
            httponly=True,
            secure=_is_secure_request(request),
            samesite="Lax",
            path="/",
        )
        return resp

    def _session_stream_key(cookie: str) -> str:
        raw = (cookie or "").strip()
        if not raw:
            return ""
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    async def handle_logout(request: web.Request) -> web.Response:
        tok = request.cookies.get(SESSION_COOKIE, "")
        await bridge.auth.revoke_session(tok)
        if tok:
            bridge.stream_hub.close_session(_session_stream_key(tok))
        resp = web.json_response({"ok": True})
        resp.del_cookie(SESSION_COOKIE, path="/")
        return resp

    async def handle_list_users(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        return web.json_response({"users": await bridge.auth.list_users()})

    async def handle_create_user(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body = await request.json()
        try:
            handle = body.get("display_handle")
            if handle is None:
                handle = body.get("cmdr_name")
            user = await bridge.auth.create_user(
                str(body["username"]),
                str(body["password"]),
                role=parse_role(str(body.get("role", "member"))),
                display_handle=str(handle) if handle is not None else None,
                target_id=body.get("target_id"),
            )
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"user": user.model_dump(mode="json")}, status=201)

    async def handle_delete_user(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        uid = request.match_info["user_id"]
        if uid == res.user_id:
            return web.json_response({"error": "Cannot delete your own account"}, status=400)
        target_user = await bridge.state.get_user_by_id(uid)
        if (
            target_user is not None
            and target_user.get("role") == Role.ADMIN.value
            and await bridge.state.count_users(Role.ADMIN.value) <= 1
        ):
            return web.json_response({"error": "Cannot delete the last active admin"}, status=400)
        ok = await bridge.auth.delete_user(uid)
        if ok:
            bridge.stream_hub.close_user(uid)
        return web.json_response({"deleted": ok}, status=200 if ok else 404)

    async def handle_update_user(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        uid = request.match_info["user_id"]
        body, err = await _read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        try:
            role = parse_role(str(body["role"])) if "role" in body else None
            disabled = bool(body["disabled"]) if "disabled" in body else None
            # Guard against locking out the last active admin via demotion or disable
            if role is not None or disabled is True:
                target_user = await bridge.state.get_user_by_id(uid)
                if (
                    target_user is not None
                    and target_user.get("role") == Role.ADMIN.value
                    and not target_user.get("disabled")
                    and (disabled is True or (role is not None and role != Role.ADMIN))
                    and await bridge.state.count_users(Role.ADMIN.value) <= 1
                ):
                    return web.json_response(
                        {"error": "Cannot demote or disable the last active admin"}, status=400
                    )
            handle = (
                str(body["display_handle"])
                if "display_handle" in body
                else (str(body["cmdr_name"]) if "cmdr_name" in body else None)
            )
            ok = await bridge.auth.update_user(
                uid,
                role=role,
                disabled=disabled,
                display_handle=handle,
                password=str(body["password"]) if body.get("password") else None,
            )
            if ok and (role is not None or disabled is True or body.get("password")):
                bridge.stream_hub.close_user(uid)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"updated": ok}, status=200 if ok else 404)

    async def handle_set_membership(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        uid = request.match_info["user_id"]
        cid = request.match_info["campaign_id"]
        body = await request.json()
        perms = body.get("permissions") or []
        raw_t = body.get("allowed_targets")
        raw_d = body.get("allowed_destinations")
        allowed_t = [str(x) for x in raw_t] if isinstance(raw_t, list) else None
        allowed_d = [str(x) for x in raw_d] if isinstance(raw_d, list) else None
        try:
            await bridge.auth.set_campaign_membership(
                uid,
                cid,
                permissions=[str(p) for p in perms],
                allowed_targets=allowed_t,
                allowed_destinations=allowed_d,
            )
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        bridge.stream_hub.close_user(uid)
        return web.json_response({"ok": True})

    async def handle_delete_membership(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        uid = request.match_info["user_id"]
        ok = await bridge.auth.delete_campaign_membership(
            uid, request.match_info["campaign_id"]
        )
        if ok:
            bridge.stream_hub.close_user(uid)
        return web.json_response({"deleted": ok}, status=200 if ok else 404)

    async def handle_set_auth_mode(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body = await request.json()
        mode = str(body.get("auth_mode") or "")
        if mode not in ("local", "remote"):
            return web.json_response({"error": "auth_mode must be 'local' or 'remote'"}, status=400)
        if mode == "remote" and not await bridge.auth.has_any_admin():
            return web.json_response(
                {"error": "Create at least one admin user before enabling remote login mode"},
                status=400,
            )
        return await _save_and_reload(
            lambda raw: raw.setdefault("interfaces", {})
            .setdefault("http", {})
            .__setitem__("auth_mode", mode),
            request=request,
            min_role=Role.ADMIN,
        )

    # --- Schemas, Samples & Entities ---

    def _can_access_group_in_campaign(
        user: User,
        gid: str,
        cid: str,
        cfg: Any,
        permission: CampaignPermission,
    ) -> bool:
        """Return True iff ``user`` has ``permission`` on ``cid``, ``cid`` owns ``gid``,
        and every destination in ``gid`` is authorized within that SAME campaign ``cid``."""
        if user.is_admin():
            return gid in cfg.destination_groups
        camp = cfg.campaigns.get(cid)
        grp = cfg.destination_groups.get(gid)
        if camp is None or grp is None:
            return False
        if gid not in camp.destination_groups:
            return False
        if not has_campaign_permission(user, cid, permission):
            return False
        return all(
            can_access_destination_with_permission(
                user, did, cfg, permission, campaign_ids=[cid]
            )
            for did in grp.destinations
        )

    def _project_campaign_for_user(
        user: User, camp_dict: dict[str, Any], cfg: Any
    ) -> dict[str, Any]:
        """Return an explicit projection of a campaign stripped of inaccessible bindings."""
        if user.is_admin():
            return camp_dict
        cid = str(camp_dict.get("campaign_id") or "")
        vis_targets = [
            tid
            for tid in (camp_dict.get("targets") or [])
            if can_access_target_with_permission(
                user, tid, cfg, CampaignPermission.CAMPAIGN_VIEW, campaign_ids=[cid]
            )
        ]
        vis_dests = [
            did
            for did in (camp_dict.get("destinations") or [])
            if can_access_destination_with_permission(
                user, did, cfg, CampaignPermission.CAMPAIGN_VIEW, campaign_ids=[cid]
            )
        ]
        vis_groups = [
            gid
            for gid in (camp_dict.get("destination_groups") or [])
            if _can_access_group_in_campaign(user, gid, cid, cfg, CampaignPermission.CAMPAIGN_VIEW)
        ]
        vis_routes: list[str] = []
        for rid in camp_dict.get("routes") or []:
            rcfg = cfg.routes.get(rid)
            if rcfg is None:
                continue
            eff_cid, _ = bridge.pipeline._find_campaign(rid, rcfg)
            if eff_cid == cid:
                vis_routes.append(rid)
        vis_templates = [
            tid
            for tid in (camp_dict.get("templates") or [])
            if tid in cfg.templates and cid in campaigns_for_template(cfg, tid)
        ]
        return {
            "campaign_id": cid,
            "name": camp_dict.get("name", ""),
            "description": camp_dict.get("description", ""),
            "domain": camp_dict.get("domain", ""),
            "color": camp_dict.get("color", ""),
            "enabled": bool(camp_dict.get("enabled", True)),
            "tags": list(camp_dict.get("tags") or []),
            "variables": dict(camp_dict.get("variables") or {}),
            "targets": vis_targets,
            "destinations": vis_dests,
            "destination_groups": vis_groups,
            "routes": vis_routes,
            "templates": vis_templates,
            "enrichers": list(camp_dict.get("enrichers") or []),
        }

    def _filter_catalog_for_user(
        user: User, cat: dict[str, Any], *, cfg: Any | None = None
    ) -> dict[str, Any]:
        if user.is_admin():
            return cat
        active_cfg = cfg if cfg is not None else bridge.config
        vis_c = set(visible_campaign_ids(user, active_cfg))
        cat["campaigns"] = [
            _project_campaign_for_user(user, c, active_cfg)
            for c in cat.get("campaigns", [])
            if c["campaign_id"] in vis_c
        ]
        cat["templates"] = {
            tid: tpl
            for tid, tpl in cat.get("templates", {}).items()
            if set(campaigns_for_template(active_cfg, tid)).intersection(vis_c)
        }
        all_tpl_ids = set(bridge.templates.keys()) | set(active_cfg.templates.keys())
        visible_tpl_ids = set(cat["templates"].keys())
        if isinstance(cat.get("formatters"), list):
            cat["formatters"] = [
                f for f in cat["formatters"] if f not in all_tpl_ids or f in visible_tpl_ids
            ]
        allowed_d = allowed_destinations_for_user(user, active_cfg)
        if isinstance(cat.get("destination_instance_formats"), dict):
            cat["destination_instance_formats"] = {
                did: spec
                for did, spec in cat["destination_instance_formats"].items()
                if did in allowed_d
            }
        cat["destination_groups"] = {
            gid: grp
            for gid, grp in cat.get("destination_groups", {}).items()
            if any(
                _can_access_group_in_campaign(
                    user, gid, cid, active_cfg, CampaignPermission.CAMPAIGN_VIEW
                )
                for cid in vis_c
            )
        }
        return cat

    async def handle_schemas(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        unready = await _wait_ready_or_503()
        if unready is not None:
            return unready
        cfg, _pipeline, _scheduler, _targets, _tpl_ids, _fmt_resolver = (
            bridge.get_runtime_snapshot()
        )
        return web.json_response(
            _filter_catalog_for_user(user, bridge.get_schema_catalog(), cfg=cfg)
        )

    async def handle_resources(request: web.Request) -> web.Response:
        """Safe non-secret list of sources, destinations, bundles, and campaigns for the user."""
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        unready = await _wait_ready_or_503()
        if unready is not None:
            return unready
        cfg, pipeline, _scheduler, targets_reg, _tpl_ids, _fmt_resolver = (
            bridge.get_runtime_snapshot()
        )
        schemas = pipeline._registry.config_schemas().get("destinations", {})
        allowed_t = allowed_targets_for_user(user, cfg)
        allowed_d = allowed_destinations_for_user(user, cfg)
        vis_c = set(visible_campaign_ids(user, cfg))
        if user.is_admin():
            targets = [
                {
                    "target_id": t.target_id,
                    "plugin": t.plugin,
                    "enabled": t.enabled,
                    "tags": t.tags,
                    "auto": bool(t.metadata.get("auto", False)),
                    "label": t.metadata.get("label") or t.target_id,
                }
                for t in targets_reg.list_all()
            ]
        else:
            targets = [
                {
                    "target_id": tid,
                    "plugin": t.plugin,
                    "enabled": t.enabled,
                    "tags": list(t.tags),
                    "auto": False,
                    "label": tid,
                }
                for tid, t in cfg.targets.items()
                if tid in allowed_t
            ]
        destinations = [
            {
                "destination_id": did,
                "plugin": d.plugin,
                "enabled": d.enabled,
                "category": d.category or schemas.get(d.plugin, {}).get("x-category", "messaging"),
            }
            for did, d in cfg.destinations.items()
            if did in allowed_d
        ]
        groups = {
            gid: g.model_dump(mode="json")
            for gid, g in cfg.destination_groups.items()
            if user.is_admin()
            or any(
                _can_access_group_in_campaign(
                    user, gid, cid, cfg, CampaignPermission.CAMPAIGN_VIEW
                )
                for cid in vis_c
            )
        }
        campaigns = [
            _project_campaign_for_user(
                user, {"campaign_id": cid, **camp.model_dump(mode="json")}, cfg
            )
            for cid, camp in cfg.campaigns.items()
            if user.is_admin() or cid in vis_c
        ]
        return web.json_response(
            {
                "targets": targets,
                "destinations": destinations,
                "destination_groups": groups,
                "campaigns": campaigns,
            }
        )

    async def handle_sources_overview(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        unready = await _wait_ready_or_503()
        if unready is not None:
            return unready
        cfg, _pipeline, _scheduler, _targets, _tpl_ids, _fmt_resolver = (
            bridge.get_runtime_snapshot()
        )
        allowed_t = None if user.is_admin() else allowed_targets_for_user(user, cfg)
        overview = bridge.get_sources_overview(allowed_targets=allowed_t)
        return web.json_response(overview)

    def _is_event_target_allowed(raw_target: Any, allowed_targets: set[str]) -> bool:
        return isinstance(raw_target, str) and bool(raw_target) and raw_target in allowed_targets

    async def handle_samples(request: web.Request) -> web.Response:
        res = await _require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        ev_type = request.query.get("event_type")
        samples = bridge.get_event_samples(ev_type)
        if not res.is_admin():
            allowed_t = allowed_targets_for_user(res, bridge.config)
            filtered: dict[str, list[dict[str, Any]]] = {}
            for k, items in samples.items():
                kept = [
                    ev
                    for ev in items
                    if isinstance(ev, dict)
                    and _is_event_target_allowed(ev.get("target_id"), allowed_t)
                ]
                if kept:
                    filtered[k] = kept
            samples = filtered
        return web.json_response({"samples": samples})

    async def handle_stream(request: web.Request) -> web.StreamResponse:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        skey = _session_stream_key(request.cookies.get(SESSION_COOKIE, ""))
        try:
            sub = bridge.stream_hub.subscribe(user_id=user.user_id, session_key=skey)
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=503)

        can_view_events = role_at_least(user.role, Role.OPERATOR)
        resp = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        write_timeout = 10.0

        async def _write(payload: bytes) -> None:
            await asyncio.wait_for(resp.write(payload), timeout=write_timeout)

        try:
            await resp.prepare(request)
            await _write(
                format_sse_frame(
                    "connected",
                    {
                        "role": user.role.value,
                        "can_view_events": can_view_events,
                        "server_time": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    },
                )
            )
            loop = asyncio.get_running_loop()
            last_auth_check = loop.time()
            last_write = last_auth_check
            auth_check_interval = min(15.0, max(0.05, bridge.stream_hub.keepalive_seconds))

            original_user_id = user.user_id

            async def _revalidate_user() -> bool:
                nonlocal user, can_view_events, last_auth_check
                fresh = await resolve_request_user(request, bridge, _effective_token())
                last_auth_check = loop.time()
                if (
                    fresh is None
                    or fresh.disabled
                    or fresh.user_id != original_user_id
                    or not role_at_least(fresh.role, Role.MEMBER)
                ):
                    return False
                user = fresh
                can_view_events = role_at_least(user.role, Role.OPERATOR)
                return True

            while not sub.closed:
                now = loop.time()
                if now - last_auth_check >= auth_check_interval:
                    if not await _revalidate_user():
                        break
                    now = loop.time()
                next_keepalive = max(0.05, bridge.stream_hub.keepalive_seconds - (now - last_write))
                next_auth = max(0.05, auth_check_interval - (now - last_auth_check))
                wait_s = min(next_keepalive, next_auth)
                try:
                    msg = await asyncio.wait_for(sub.queue.get(), timeout=wait_s)
                except TimeoutError:
                    if not await _revalidate_user():
                        break
                    now = loop.time()
                    if now - last_write >= bridge.stream_hub.keepalive_seconds:
                        await _write(b": keepalive\n\n")
                        last_write = loop.time()
                    continue
                if msg is None:
                    break
                if (
                    loop.time() - last_auth_check >= auth_check_interval
                    and not await _revalidate_user()
                ):
                    break

                ev_name = str(msg.get("event") or "message")
                ev_data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
                ev_id = str(msg.get("id") or "")
                if ev_name == "event":
                    allow_raw = False
                    if user.is_admin():
                        allow_raw = True
                    elif can_view_events:
                        allowed_t = allowed_targets_for_user(user, bridge.config)
                        allow_raw = _is_event_target_allowed(ev_data.get("target_id"), allowed_t)
                    if not allow_raw:
                        # Redact inaccessible raw event payloads while keeping Dashboard live
                        await _write(
                            format_sse_frame(
                                "refresh",
                                {
                                    "areas": ["status", "history"],
                                    "reason": "event",
                                    "timestamp": ev_data.get("timestamp", ""),
                                },
                                event_id=ev_id or None,
                            )
                        )
                    else:
                        await _write(
                            format_sse_frame(ev_name, ev_data, event_id=ev_id or None)
                        )
                elif ev_name == "refresh" and not user.is_admin():
                    raw_reason = str(ev_data.get("reason") or "")
                    safe_reason = (
                        raw_reason.split(":", 1)[0] if ":" in raw_reason else raw_reason
                    )
                    sanitized = {
                        **ev_data,
                        "reason": safe_reason,
                    }
                    await _write(
                        format_sse_frame("refresh", sanitized, event_id=ev_id or None)
                    )
                else:
                    await _write(
                        format_sse_frame(ev_name, ev_data, event_id=ev_id or None)
                    )
                last_write = loop.time()
        except (
            asyncio.CancelledError,
            ConnectionResetError,
            ConnectionAbortedError,
            BrokenPipeError,
            TimeoutError,
            RuntimeError,
            aiohttp.ClientConnectionError,
        ):
            pass
        finally:
            sub.close()
        return resp

    async def handle_entities(request: web.Request) -> web.Response:
        res = await _require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        etype = request.query.get("entity_type")
        rows = await bridge.state.list_entity_states(etype)
        if not res.is_admin():
            allowed_t = allowed_targets_for_user(res, bridge.config)
            rows = [
                r
                for r in rows
                if isinstance(r, dict)
                and (
                    str(r.get("target_id") or "") in allowed_t
                    or str((r.get("state") or {}).get("target_id") or "") in allowed_t
                )
            ]
        return web.json_response({"entities": rows})

    async def handle_gen_token(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        return web.json_response({"token": generate_token()})

    async def handle_poll_target(request: web.Request) -> web.Response:
        """On-demand poll of a registered target returning its live events (no post)."""
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        tid = request.match_info["target_id"]
        if not user.is_admin() and not can_access_target_with_permission(
            user, tid, bridge.config, CampaignPermission.DATA_POLL
        ):
            return web.json_response(
                {"error": f"Missing 'data.poll' access to target '{tid}'"}, status=403
            )
        target = bridge.targets.get(tid)
        if target is None:
            return web.json_response({"error": f"Unknown target '{tid}'"}, status=404)
        poller = bridge.registry.pollers.get(target.plugin)
        if poller is None:
            return web.json_response(
                {"error": f"Target '{tid}' ({target.plugin}) does not support polling"}, status=400
            )
        events = await poller.poll(target, force=True)
        dumped = [e.model_dump(mode="json") for e in events]
        return web.json_response({"target_id": tid, "count": len(dumped), "events": dumped})

    async def handle_plugin_action(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        pid = request.match_info["plugin_id"]
        action = request.match_info["action"]
        plugin = bridge.registry.plugins.get(pid)
        if plugin is None:
            return web.json_response({"error": f"Unknown plugin '{pid}'"}, status=404)
        # Non-admins may only invoke plugin actions for plugins backing targets they can access
        if not user.is_admin() and not role_at_least(user.role, Role.OPERATOR):
            allowed_t = allowed_targets_for_user(user, bridge.config)
            prefix = f"{pid}."
            has_plugin_target = any(
                tid in allowed_t and tcfg.plugin.startswith(prefix)
                for tid, tcfg in bridge.config.targets.items()
            )
            if not has_plugin_target:
                return web.json_response(
                    {"error": f"Forbidden: no permitted data sources for plugin '{pid}'"},
                    status=403,
                )
        body: dict[str, Any] = {}
        if request.can_read_body:
            parsed_body, err = await _read_json(request)
            if err is not None:
                return err
            body = parsed_body or {}
        try:
            out = await plugin.handle_action(action, body)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(out)

    # --- Config & Entity CRUD ---

    async def handle_get_config(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        if bridge.config_manager is None:
            return web.json_response({"error": "No config_path"}, status=501)
        return web.json_response({"config": bridge.config_manager.read_masked()})

    async def handle_put_config(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body = await request.json()
        new_data = body.get("config", body)
        env_updates = body.get("env") if isinstance(body.get("env"), dict) else None

        def _replace(raw: dict[str, Any]) -> None:
            raw.clear()
            raw.update(new_data)

        return await _save_and_reload(
            _replace,
            request=request,
            min_role=Role.ADMIN,
            env_updates=env_updates,
        )

    # --- Campaigns & Test Destination ---

    async def handle_list_campaigns(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        unready = await _wait_ready_or_503()
        if unready is not None:
            return unready
        cfg, _pipeline, _scheduler, _targets, _tpl_ids, _fmt_resolver = (
            bridge.get_runtime_snapshot()
        )
        vis = set(visible_campaign_ids(user, cfg))
        camps = [
            _project_campaign_for_user(
                user, {"campaign_id": cid, **camp.model_dump(mode="json")}, cfg
            )
            for cid, camp in cfg.campaigns.items()
            if user.is_admin() or cid in vis
        ]
        return web.json_response({"campaigns": camps})

    async def handle_put_campaign(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        cid = request.match_info["campaign_id"].strip().replace(" ", "_")
        if not cid:
            return web.json_response({"error": "campaign_id required"}, status=400)
        body, err = await _read_bounded_json(request, max_bytes=_MAX_PERSIST_BODY_BYTES)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        try:
            camp = CampaignConfig.model_validate(body)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        dumped_camp = camp.model_dump(mode="json")
        merged_camp_payload: dict[str, Any] = dumped_camp
        affected_buffer_routes: list[str] = []
        prev_route_fps: dict[str, str] = {}

        def _authorize_campaign_put(fresh_user: User) -> web.Response | None:
            nonlocal merged_camp_payload, affected_buffer_routes, prev_route_fps
            cfg = bridge.config
            existing_camp = cfg.campaigns.get(cid)
            if fresh_user.is_admin():
                if existing_camp is not None:
                    targets_changed = set(camp.targets) != set(existing_camp.targets)
                    routes_diff = set(existing_camp.routes) ^ set(camp.routes)
                    if targets_changed:
                        affected_buffer_routes = sorted(
                            set(existing_camp.routes) | set(camp.routes)
                        )
                    elif routes_diff:
                        affected_buffer_routes = sorted(routes_diff)
                    prev_route_fps = {
                        rid: bridge.scheduler._binding_fingerprint(rid, cfg.routes[rid])
                        for rid in affected_buffer_routes
                        if rid in cfg.routes
                    }
                merged_camp_payload = dumped_camp
                return None
            if (
                _contains_env_interpolation(cid)
                or _contains_env_interpolation(body)
                or _contains_env_interpolation(dumped_camp)
            ):
                return web.json_response(
                    {
                        "error": (
                            "Environment variable interpolation (${...}) is restricted to admins"
                        )
                    },
                    status=400,
                )
            if existing_camp is None or not has_campaign_permission(
                fresh_user, cid, CampaignPermission.CAMPAIGN_MANAGE
            ):
                return web.json_response({"error": "Forbidden"}, status=403)
            # Non-admins cannot expand a campaign's authorized resource boundary
            # (no attaching targets, destinations, groups, enrichers, routes, or templates
            # that are not already granted to this campaign by an admin).
            if set(camp.targets) - set(existing_camp.targets):
                return web.json_response(
                    {"error": "Only admins may attach new targets to a campaign"}, status=403
                )
            if set(camp.destinations) - set(existing_camp.destinations):
                return web.json_response(
                    {"error": "Only admins may attach new destinations to a campaign"},
                    status=403,
                )
            if set(camp.destination_groups) - set(existing_camp.destination_groups):
                return web.json_response(
                    {"error": "Only admins may attach new destination groups to a campaign"},
                    status=403,
                )
            if set(camp.enrichers) - set(existing_camp.enrichers):
                return web.json_response(
                    {"error": "Only admins may add enrichers to a campaign allowlist"},
                    status=403,
                )
            if set(camp.routes) - set(existing_camp.routes) or set(camp.templates) - set(
                existing_camp.templates
            ):
                return web.json_response(
                    {"error": "Only admins may attach external routes or templates to a campaign"},
                    status=403,
                )
            # Merge against the authoritative campaign to preserve any bindings hidden by
            # projection so saving from a restricted view never deletes inaccessible bindings.
            hidden_targets = [
                tid
                for tid in existing_camp.targets
                if not can_access_target_with_permission(
                    fresh_user, tid, cfg, CampaignPermission.CAMPAIGN_VIEW, campaign_ids=[cid]
                )
            ]
            hidden_dests = [
                did
                for did in existing_camp.destinations
                if not can_access_destination_with_permission(
                    fresh_user, did, cfg, CampaignPermission.CAMPAIGN_VIEW, campaign_ids=[cid]
                )
            ]
            hidden_groups = [
                gid
                for gid in existing_camp.destination_groups
                if not _can_access_group_in_campaign(
                    fresh_user, gid, cid, cfg, CampaignPermission.CAMPAIGN_VIEW
                )
            ]
            hidden_routes = [
                rid
                for rid in existing_camp.routes
                if rid not in cfg.routes
                or bridge.pipeline._find_campaign(rid, cfg.routes[rid])[0] != cid
            ]
            hidden_templates = [
                tid
                for tid in existing_camp.templates
                if tid not in cfg.templates or cid not in campaigns_for_template(cfg, tid)
            ]
            merged = dict(dumped_camp)
            merged["targets"] = list(dict.fromkeys([*camp.targets, *hidden_targets]))
            merged["destinations"] = list(dict.fromkeys([*camp.destinations, *hidden_dests]))
            merged["destination_groups"] = list(
                dict.fromkeys([*camp.destination_groups, *hidden_groups])
            )
            merged["routes"] = list(dict.fromkeys([*camp.routes, *hidden_routes]))
            merged["templates"] = list(dict.fromkeys([*camp.templates, *hidden_templates]))
            merged_camp_payload = merged
            targets_changed = set(merged["targets"]) != set(existing_camp.targets)
            routes_diff = set(existing_camp.routes) ^ set(merged["routes"])
            if targets_changed:
                affected_buffer_routes = sorted(
                    set(existing_camp.routes) | set(merged["routes"])
                )
            elif routes_diff:
                affected_buffer_routes = sorted(routes_diff)
            prev_route_fps = {
                rid: bridge.scheduler._binding_fingerprint(rid, cfg.routes[rid])
                for rid in affected_buffer_routes
                if rid in cfg.routes
            }
            return None

        async def _post_campaign_reload() -> None:
            for rid in affected_buffer_routes:
                new_route = bridge.config.routes.get(rid)
                if new_route is not None:
                    new_fp = bridge.scheduler._binding_fingerprint(rid, new_route)
                    if prev_route_fps.get(rid) == new_fp:
                        continue
                    await bridge.state.clear_buffered_events(rid, exclude_fingerprint=new_fp)
                else:
                    await bridge.state.clear_buffered_events(rid)

        return await _save_and_reload(
            lambda raw: raw.setdefault("campaigns", {}).__setitem__(cid, merged_camp_payload),
            request=request,
            min_role=Role.MEMBER,
            authorize=_authorize_campaign_put,
            after_reload=_post_campaign_reload,
        )

    async def handle_delete_campaign(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        cid = request.match_info["campaign_id"]
        return await _save_and_reload(
            lambda raw: raw.setdefault("campaigns", {}).pop(cid, None),
            request=request,
            min_role=Role.ADMIN,
        )

    async def handle_pause_campaign(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        cid = request.match_info["campaign_id"]
        async with _config_lock:
            try:
                async with bridge.acquire_runtime_generation() as (
                    cfg,
                    pipeline,
                    scheduler,
                    _targets,
                    _tpl_ids,
                    _fmt_resolver,
                ):
                    fresh_user = await resolve_request_user(request, bridge, _effective_token())
                    if fresh_user is None:
                        return web.json_response({"error": "Unauthorized"}, status=401)
                    camp = cfg.campaigns.get(cid)
                    if camp is None:
                        if not fresh_user.is_admin():
                            return web.json_response({"error": "Forbidden"}, status=403)
                        return web.json_response(
                            {"error": f"Unknown campaign '{cid}'"}, status=404
                        )
                    if not fresh_user.is_admin() and not has_campaign_permission(
                        fresh_user, cid, CampaignPermission.CAMPAIGN_MANAGE
                    ):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    paused: list[str] = []
                    for rid in camp.routes:
                        if not fresh_user.is_admin():
                            owners = set(campaigns_for_route(cfg, rid))
                            rcfg = cfg.routes.get(rid)
                            if rcfg is not None:
                                eff_cid, _ = pipeline._find_campaign(rid, rcfg)
                                if eff_cid:
                                    owners.add(eff_cid)
                            if not owners or not all(
                                has_campaign_permission(
                                    fresh_user, oc, CampaignPermission.CAMPAIGN_MANAGE
                                )
                                or has_campaign_permission(
                                    fresh_user, oc, CampaignPermission.ROUTE_MANAGE
                                )
                                for oc in owners
                            ):
                                continue
                        if scheduler.pause_route(rid):
                            paused.append(rid)
            except RuntimeError:
                return web.json_response(
                    {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
                )
        if paused:
            bridge.notify_stream_refresh(["routes"], reason=f"pause_campaign:{cid}")
        return web.json_response({"campaign_id": cid, "paused_routes": paused})

    async def handle_resume_campaign(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        cid = request.match_info["campaign_id"]
        async with _config_lock:
            try:
                async with bridge.acquire_runtime_generation() as (
                    cfg,
                    pipeline,
                    scheduler,
                    _targets,
                    _tpl_ids,
                    _fmt_resolver,
                ):
                    fresh_user = await resolve_request_user(request, bridge, _effective_token())
                    if fresh_user is None:
                        return web.json_response({"error": "Unauthorized"}, status=401)
                    camp = cfg.campaigns.get(cid)
                    if camp is None:
                        if not fresh_user.is_admin():
                            return web.json_response({"error": "Forbidden"}, status=403)
                        return web.json_response(
                            {"error": f"Unknown campaign '{cid}'"}, status=404
                        )
                    if not fresh_user.is_admin() and not has_campaign_permission(
                        fresh_user, cid, CampaignPermission.CAMPAIGN_MANAGE
                    ):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    resumed: list[str] = []
                    for rid in camp.routes:
                        if not fresh_user.is_admin():
                            owners = set(campaigns_for_route(cfg, rid))
                            rcfg = cfg.routes.get(rid)
                            if rcfg is not None:
                                eff_cid, _ = pipeline._find_campaign(rid, rcfg)
                                if eff_cid:
                                    owners.add(eff_cid)
                            if not owners or not all(
                                has_campaign_permission(
                                    fresh_user, oc, CampaignPermission.CAMPAIGN_MANAGE
                                )
                                or has_campaign_permission(
                                    fresh_user, oc, CampaignPermission.ROUTE_MANAGE
                                )
                                for oc in owners
                            ):
                                continue
                        if scheduler.resume_route(rid):
                            resumed.append(rid)
            except RuntimeError:
                return web.json_response(
                    {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
                )
        if resumed:
            bridge.notify_stream_refresh(["routes"], reason=f"resume_campaign:{cid}")
        return web.json_response({"campaign_id": cid, "resumed_routes": resumed})

    async def handle_trigger_campaign(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        # Validate request shape BEFORE campaign lookup so invalid input cannot probe existence.
        body: dict[str, Any] = {}
        if request.can_read_body:
            parsed, err = await _read_bounded_json(
                request, max_bytes=_MAX_TRIGGER_BODY_BYTES, allow_empty=True
            )
            if err is not None or parsed is None:
                return err or web.json_response({"error": "Invalid JSON body"}, status=400)
            body = parsed
        dry_run, bool_err = _parse_strict_bool(body, "dry_run", False)
        if bool_err is not None:
            return bool_err
        force, bool_err = _parse_strict_bool(body, "force", True)
        if bool_err is not None:
            return bool_err

        cid = request.match_info["campaign_id"]
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                pipeline,
                scheduler,
                _targets_reg,
                template_ids,
                _fmt_resolver,
            ):
                user = await _require(request, Role.MEMBER)
                if isinstance(user, web.Response):
                    return user
                camp = cfg.campaigns.get(cid)
                if camp is None:
                    if not user.is_admin():
                        return web.json_response({"error": "Forbidden"}, status=403)
                    return web.json_response({"error": f"Unknown campaign '{cid}'"}, status=404)

                allow_poll_by_route: dict[str, bool] | None = {} if not user.is_admin() else None
                allowed_targets_by_route: dict[str, frozenset[str]] | None = (
                    {} if not user.is_admin() else None
                )
                if not user.is_admin():
                    req = (
                        CampaignPermission.CAMPAIGN_VIEW
                        if dry_run
                        else CampaignPermission.CARD_SEND
                    )
                    if not has_campaign_permission(user, cid, req):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    scoped_cids = [cid]
                    reg_formatters = set(pipeline._registry.formatters.keys())
                    caller_camp_targets = frozenset(
                        tid
                        for tid in camp.targets
                        if can_access_target_with_permission(
                            user, tid, cfg, req, campaign_ids=scoped_cids
                        )
                    )
                    for rid in camp.routes:
                        rcfg = cfg.routes.get(rid)
                        if rcfg is None:
                            continue
                        eff_cid, _eff_camp = pipeline._find_campaign(rid, rcfg)
                        if eff_cid != cid:
                            return web.json_response({"error": "Forbidden"}, status=403)
                        if not _can_access_formatter(
                            user,
                            rcfg.formatter,
                            cfg,
                            template_ids,
                            registered_formatters=reg_formatters,
                            campaign_ids=scoped_cids,
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)
                        if dry_run:
                            buffered_count = (
                                await bridge.state.count_buffered_events(rid)
                                if rcfg.mode == "event_driven"
                                else 0
                            )
                            poll_plan = scheduler.will_trigger_poll(
                                rcfg, buffered_count=buffered_count
                            )
                            uses_live_poll = bool(poll_plan)
                            assert allow_poll_by_route is not None
                            allow_poll_by_route[rid] = uses_live_poll
                            has_live_enr = any(
                                getattr(
                                    pipeline._registry.providers.get(ename), "preview_safe", False
                                )
                                is not True
                                for ename in rcfg.enrichers
                            )
                            if (uses_live_poll or has_live_enr) and not (
                                has_campaign_permission(user, cid, CampaignPermission.DATA_POLL)
                                or has_campaign_permission(
                                    user, cid, CampaignPermission.CARD_SEND
                                )
                            ):
                                return web.json_response({"error": "Forbidden"}, status=403)
                            if has_live_enr:
                                allowed_enr = set(camp.enrichers)
                                if not allowed_enr or any(
                                    getattr(
                                        pipeline._registry.providers.get(ename),
                                        "preview_safe",
                                        False,
                                    )
                                    is not True
                                    and ename not in allowed_enr
                                    for ename in rcfg.enrichers
                                ):
                                    return web.json_response({"error": "Forbidden"}, status=403)
                        for tid in (*rcfg.targets, *rcfg.poll_targets):
                            if not can_access_target_with_permission(
                                user, tid, cfg, req, campaign_ids=scoped_cids
                            ):
                                return web.json_response({"error": "Forbidden"}, status=403)
                        assert allowed_targets_by_route is not None
                        allowed_targets_by_route[rid] = caller_camp_targets
                        if not dry_run:
                            for did in rcfg.destinations:
                                if not can_access_destination_with_permission(
                                    user,
                                    did,
                                    cfg,
                                    CampaignPermission.CARD_SEND,
                                    campaign_ids=scoped_cids,
                                ):
                                    return web.json_response({"error": "Forbidden"}, status=403)
                            if not _authorize_destination_groups(
                                user,
                                list(rcfg.destination_groups),
                                cfg,
                                CampaignPermission.CARD_SEND,
                                campaign_ids=scoped_cids,
                            ):
                                return web.json_response({"error": "Forbidden"}, status=403)
                results = await bridge.trigger_campaign(
                    cid,
                    force=force,
                    dry_run=dry_run,
                    triggered_by=user.username,
                    cfg_override=cfg,
                    scheduler_override=scheduler,
                    allow_poll_by_route=allow_poll_by_route,
                    allowed_targets_by_route=allowed_targets_by_route,
                )
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )
        return web.json_response(
            {"campaign_id": cid, "results": [r.model_dump(mode="json") for r in results]}
        )

    async def handle_test_destination(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        did = request.match_info["destination_id"]
        dcfg = bridge.config.destinations.get(did)
        if dcfg is None:
            return web.json_response({"error": f"Unknown destination '{did}'"}, status=404)
        if not user.is_admin() and not can_access_destination_with_permission(
            user, did, bridge.config, CampaignPermission.CARD_SEND
        ):
            return web.json_response(
                {"error": f"Missing 'card.send' access to destination '{did}'"}, status=403
            )
        sink = bridge.registry.sinks.get(dcfg.plugin)
        if sink is None:
            return web.json_response(
                {"error": f"Sink plugin '{dcfg.plugin}' is not loaded"}, status=400
            )
        body: dict[str, Any] = {}
        if request.can_read_body:
            try:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
            except Exception:
                return web.json_response({"error": "Invalid JSON body"}, status=400)
        if "message" in body and isinstance(body["message"], dict):
            try:
                msg = OutboundMessage.model_validate(body["message"])
            except Exception as exc:
                return web.json_response({"error": f"Invalid message: {exc}"}, status=400)
        else:
            msg = OutboundMessage(
                title="ED-Bridge Test Notification",
                description=(
                    f"Hello from **ED-Bridge**! Destination `{did}` (`{dcfg.plugin}`) "
                    f"was tested by **{user.username}**."
                ),
                severity="info",
                footer="ED-Bridge • Test Delivery",
                tags=["edbridge", "test"],
            )
        receipt = await bridge.pipeline.deliver_single(
            did, msg, route_id="studio:test", max_attempts=1
        )
        return web.json_response(receipt.model_dump(mode="json"))

    async def handle_probe_destination_format(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        did = request.match_info["destination_id"]
        if not user.is_admin() and not can_access_destination(user, did, bridge.config):
            return web.json_response(
                {"error": f"No access to destination '{did}'"}, status=403
            )
        try:
            result = await bridge.probe_destination_format(did)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        return web.json_response(result)

    async def handle_list_templates(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        unready = await _wait_ready_or_503()
        if unready is not None:
            return unready
        cfg, _pipeline, _scheduler, _targets, _tpl_ids, _fmt_resolver = (
            bridge.get_runtime_snapshot()
        )
        tpls = {k: v.model_dump(mode="json") for k, v in bridge.templates.items()}
        if not user.is_admin():
            vis = set(visible_campaign_ids(user, cfg))
            tpls = {
                k: v
                for k, v in tpls.items()
                if set(campaigns_for_template(cfg, k)).intersection(vis)
            }
        return web.json_response({"templates": tpls})

    async def handle_put_template(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        tid = request.match_info["template_id"]
        body, err = await _read_bounded_json(request, max_bytes=_MAX_PERSIST_BODY_BYTES)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        try:
            tpl = ReportTemplate.model_validate({**body, "template_id": tid})
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        dumped_tpl = tpl.model_dump(mode="json")

        def _authorize_template(fresh_user: User) -> web.Response | None:
            # Never allow a template ID to collide with a registered plugin formatter
            if tid in bridge._plugin_formatter_names:
                return web.json_response(
                    {"error": f"Template ID '{tid}' conflicts with a registered plugin formatter"},
                    status=409,
                )
            if fresh_user.is_admin():
                return None
            if (
                _contains_env_interpolation(tid)
                or _contains_env_interpolation(body)
                or _contains_env_interpolation(dumped_tpl)
            ):
                return web.json_response(
                    {
                        "error": (
                            "Environment variable interpolation (${...}) is restricted to admins"
                        )
                    },
                    status=400,
                )
            cfg = bridge.config
            exists = tid in cfg.templates
            req = CampaignPermission.CARD_EDIT if exists else CampaignPermission.CARD_CREATE
            existing_cids = set(campaigns_for_template(cfg, tid))
            # Include any campaign owning a route that already references this formatter ID
            # (prevents hijacking dangling references on creation).
            for rid, rcfg in cfg.routes.items():
                if rcfg.formatter == tid:
                    r_owners = set(campaigns_for_route(cfg, rid))
                    eff_r_cid, _ = bridge.pipeline._find_campaign(rid, rcfg)
                    if eff_r_cid:
                        r_owners.add(eff_r_cid)
                    if not r_owners:
                        return web.json_response(
                            {"error": "Template ID is referenced by a global route"},
                            status=403,
                        )
                    existing_cids.update(r_owners)
            if exists or existing_cids:
                if not existing_cids or not all(
                    has_campaign_permission(fresh_user, c, req) for c in existing_cids
                ):
                    return web.json_response(
                        {"error": f"Missing '{req.value}' permission for existing template"},
                        status=403,
                    )
                if (
                    not tpl.campaign_id
                    or tpl.campaign_id not in cfg.campaigns
                    or not has_campaign_permission(fresh_user, tpl.campaign_id, req)
                ):
                    return web.json_response(
                        {"error": f"Missing '{req.value}' permission for target campaign"},
                        status=403,
                    )
            else:
                if (
                    not tpl.campaign_id
                    or tpl.campaign_id not in cfg.campaigns
                    or not has_campaign_permission(fresh_user, tpl.campaign_id, req)
                ):
                    return web.json_response(
                        {"error": f"Missing '{req.value}' permission for this campaign"},
                        status=403,
                    )
            return None

        def _mutate(raw: dict[str, Any]) -> None:
            raw.setdefault("templates", {})[tid] = dumped_tpl
            for camp_id, camp_obj in raw.get("campaigns", {}).items():
                if not isinstance(camp_obj, dict):
                    continue
                lst = camp_obj.get("templates")
                if camp_id == tpl.campaign_id:
                    lst = camp_obj.setdefault("templates", [])
                    if tid not in lst:
                        lst.append(tid)
                elif isinstance(lst, list) and tid in lst and tpl.campaign_id is not None:
                    lst.remove(tid)

        return await _save_and_reload(
            _mutate,
            request=request,
            min_role=Role.MEMBER,
            authorize=_authorize_template,
        )

    async def handle_delete_template(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        tid = request.match_info["template_id"]

        def _authorize_delete_template(fresh_user: User) -> web.Response | None:
            if fresh_user.is_admin():
                return None
            cfg = bridge.config
            cids = set(campaigns_for_template(cfg, tid))
            for rid, rcfg in cfg.routes.items():
                if rcfg.formatter == tid:
                    r_owners = set(campaigns_for_route(cfg, rid))
                    eff_r_cid, _ = bridge.pipeline._find_campaign(rid, rcfg)
                    if eff_r_cid:
                        r_owners.add(eff_r_cid)
                    if not r_owners:
                        return web.json_response(
                            {"error": "Template is referenced by a global route"}, status=403
                        )
                    cids.update(r_owners)
            if not cids or not all(
                has_campaign_permission(fresh_user, c, CampaignPermission.CARD_DELETE)
                for c in cids
            ):
                return web.json_response({"error": "Missing 'card.delete' permission"}, status=403)
            return None

        def _mutate(raw: dict[str, Any]) -> None:
            raw.setdefault("templates", {}).pop(tid, None)
            for camp in raw.get("campaigns", {}).values():
                if isinstance(camp, dict) and tid in camp.get("templates", []):
                    camp["templates"].remove(tid)

        return await _save_and_reload(
            _mutate,
            request=request,
            min_role=Role.MEMBER,
            authorize=_authorize_delete_template,
        )

    def _can_access_formatter(
        user: User,
        formatter_name: str,
        cfg: Any,
        template_ids: set[str],
        *,
        registered_formatters: set[str] | None = None,
        campaign_ids: list[str] | None = None,
    ) -> bool:
        if user.is_admin():
            return True
        if formatter_name not in template_ids:
            if registered_formatters is not None:
                return formatter_name in registered_formatters
            return True
        tpl_cids = set(campaigns_for_template(cfg, formatter_name))
        if not tpl_cids:
            return False
        if campaign_ids is not None:
            return any(
                c in tpl_cids
                and has_campaign_permission(user, c, CampaignPermission.CAMPAIGN_VIEW)
                for c in campaign_ids
            )
        return any(
            has_campaign_permission(user, c, CampaignPermission.CAMPAIGN_VIEW) for c in tpl_cids
        )

    def _authorize_destination_groups(
        user: User,
        group_ids: list[str],
        cfg: Any,
        permission: CampaignPermission,
        *,
        campaign_ids: list[str] | None = None,
    ) -> bool:
        if user.is_admin():
            return True
        check_cids = campaign_ids if campaign_ids is not None else list(user.memberships.keys())
        for gid in group_ids:
            if not any(
                _can_access_group_in_campaign(user, gid, c, cfg, permission)
                for c in check_cids
            ):
                return False
        return True

    def _check_live_enrichers_allowed(
        user: User,
        eff_cid: str | None,
        eff_camp: Any,
        enricher_names: list[str],
        providers: dict[str, Any],
    ) -> web.Response | None:
        if user.is_admin() or not enricher_names:
            return None
        live_names = [
            ename
            for ename in enricher_names
            if getattr(providers.get(ename), "preview_safe", False) is not True
        ]
        if not live_names:
            return None
        if not eff_cid or eff_camp is None:
            return web.json_response({"error": "Forbidden"}, status=403)
        enrich_perms = (
            CampaignPermission.DATA_POLL,
            CampaignPermission.CARD_EDIT,
            CampaignPermission.CARD_CREATE,
        )
        if not any(has_campaign_permission(user, eff_cid, perm) for perm in enrich_perms):
            return web.json_response(
                {
                    "error": (
                        "Running live enrichers requires data.poll, card.edit, "
                        "or card.create permission on this campaign"
                    )
                },
                status=403,
            )
        # Fail closed: non-admins may only run live enrichers explicitly allowlisted on the campaign
        allowed_enrichers = set(eff_camp.enrichers or [])
        if not allowed_enrichers or any(ename not in allowed_enrichers for ename in live_names):
            return web.json_response({"error": "Forbidden"}, status=403)
        return None

    async def handle_preview_template(request: web.Request) -> web.Response:
        res = await _require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        body, err = await _read_bounded_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        try:
            raw_tpl = body["template"]
            tpl = ReportTemplate.model_validate(
                {**raw_tpl, "template_id": raw_tpl.get("template_id", "preview")}
            )
            raw_events = body.get("events", [])
            if not isinstance(raw_events, list) or len(raw_events) > 50:
                return web.json_response(
                    {"error": "'events' must be a list of at most 50 events"}, status=400
                )
            events = [InternalEvent.model_validate(e) for e in raw_events]
        except Exception as exc:
            return web.json_response({"error": _sanitize_error_text(str(exc))}, status=400)
        dest_key = str(body.get("destination") or tpl.target_destination or "").strip()
        format_spec = None
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                _pipeline,
                _scheduler,
                _targets,
                _tpl_ids,
                fmt_resolver,
            ):
                res = await _require(request, Role.MEMBER)
                if isinstance(res, web.Response):
                    return res
                if dest_key:
                    if res.is_admin() or dest_key not in cfg.destinations:
                        format_spec = (
                            fmt_resolver(dest_key)
                            if res.is_admin()
                            else bridge._destination_formats.get(dest_key)
                        )
                    elif can_access_destination(res, dest_key, cfg):
                        format_spec = fmt_resolver(dest_key)
                return web.json_response(preview_template(tpl, events, format_spec=format_spec))
        except TemplateBudgetExceededError as exc:
            return web.json_response({"error": _sanitize_error_text(str(exc))}, status=400)
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )

    async def handle_enrich_event(request: web.Request) -> web.Response:
        """Run selected registered ContextProviders sequentially on a preview event."""
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        body, err = await _read_bounded_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        try:
            current = InternalEvent.model_validate(body["event"])
        except Exception as exc:
            return web.json_response(
                {"error": f"Invalid event: {_sanitize_error_text(str(exc))}"}, status=400
            )
        enricher_ids = body.get("enrichers") or []
        if not isinstance(enricher_ids, list):
            return web.json_response({"error": "enrichers must be a list"}, status=400)
        deduped_enrichers = list(dict.fromkeys(str(pid) for pid in enricher_ids if str(pid)))
        if len(deduped_enrichers) > 16:
            return web.json_response(
                {"error": "At most 16 enrichers may be executed per request"}, status=400
            )

        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                pipeline,
                _scheduler,
                targets_reg,
                _tpl_ids,
                _fmt_resolver,
            ):
                user = await _require(request, Role.MEMBER)
                if isinstance(user, web.Response):
                    return user
                allowed_targets: set[str] | None = None
                if not user.is_admin():
                    req_cid = str(body.get("campaign_id") or "").strip() or None
                    if req_cid is not None:
                        eff_cid = req_cid if req_cid in cfg.campaigns else None
                    elif current.target_id:
                        matching_cids = [
                            cid
                            for cid, camp in cfg.campaigns.items()
                            if current.target_id in camp.targets
                            and cid in user.memberships
                        ]
                        eff_cid = matching_cids[0] if len(matching_cids) == 1 else None
                    else:
                        user_cids = [c for c in user.memberships if c in cfg.campaigns]
                        eff_cid = user_cids[0] if len(user_cids) == 1 else None
                    eff_camp = cfg.campaigns.get(eff_cid) if eff_cid else None
                    if not eff_cid or eff_camp is None:
                        return web.json_response({"error": "Forbidden"}, status=403)
                    scoped_cids = [eff_cid]
                    enrich_perms = (
                        CampaignPermission.DATA_POLL,
                        CampaignPermission.CARD_EDIT,
                        CampaignPermission.CARD_CREATE,
                    )
                    if not any(has_campaign_permission(user, eff_cid, p) for p in enrich_perms):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    if current.target_id and not can_access_target_with_permission(
                        user,
                        current.target_id,
                        cfg,
                        CampaignPermission.CAMPAIGN_VIEW,
                        campaign_ids=scoped_cids,
                    ):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    live_err = _check_live_enrichers_allowed(
                        user, eff_cid, eff_camp, deduped_enrichers, pipeline._registry.providers
                    )
                    if live_err is not None:
                        return live_err
                    all_target_ids = set(cfg.targets.keys()) | {
                        t.target_id for t in targets_reg.list_all()
                    }
                    allowed_targets = {
                        tid
                        for tid in all_target_ids
                        if can_access_target_with_permission(
                            user,
                            tid,
                            cfg,
                            CampaignPermission.CAMPAIGN_VIEW,
                            campaign_ids=scoped_cids,
                        )
                    }

                results: dict[str, dict[str, Any]] = {}
                deadline = time.monotonic() + 25.0
                for name in deduped_enrichers:
                    provider = pipeline._registry.providers.get(name)
                    if provider is None:
                        results[name] = {"ok": False, "error": f"Unknown enricher '{name}'"}
                        continue
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        results[name] = {"ok": False, "error": "Enrichment time budget exceeded"}
                        continue
                    orig_target_id = current.target_id
                    try:
                        candidate = current.model_copy(deep=True)
                        if allowed_targets is not None:
                            candidate.metadata["_strict_target_scope"] = True
                            candidate.metadata["_allowed_targets"] = set(allowed_targets)
                        step_timeout = min(10.0, remaining)
                        returned = await asyncio.wait_for(
                            provider.enrich(candidate), timeout=step_timeout
                        )
                        if not isinstance(returned, InternalEvent):
                            raise TypeError("Enricher returned invalid event")
                        if allowed_targets is not None:
                            returned.metadata.pop("_strict_target_scope", None)
                            returned.metadata.pop("_allowed_targets", None)
                            if (
                                returned.target_id != orig_target_id
                                and (
                                    not returned.target_id
                                    or returned.target_id not in allowed_targets
                                )
                            ):
                                raise ValueError(
                                    "Enricher changed target_id outside authorized scope"
                                )
                        current = returned
                        results[name] = {"ok": True}
                    except TimeoutError:
                        results[name] = {"ok": False, "error": f"Enricher '{name}' timed out"}
                    except Exception as exc:
                        results[name] = {"ok": False, "error": _sanitize_error_text(str(exc))}

                return web.json_response(
                    {"event": current.model_dump(mode="json"), "results": results}
                )
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )

    async def handle_simulate_route(request: web.Request) -> web.Response:
        """Run a step-by-step dry-run trace of a saved or draft route against events."""
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        body, err = await _read_bounded_json(request, max_bytes=_MAX_SIMULATE_BODY_BYTES)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)

        raw_mode = str(body.get("trigger_mode") or "event_driven").strip()
        try:
            trigger_mode = TriggerMode(raw_mode)
        except ValueError:
            return web.json_response(
                {
                    "error": (
                        f"Invalid trigger_mode '{raw_mode}' "
                        "(expected event_driven, timed, or manual)"
                    )
                },
                status=400,
            )

        apply_filters, bool_err = _parse_strict_bool(body, "apply_filters", True)
        if bool_err is not None:
            return bool_err
        run_enrichers, bool_err = _parse_strict_bool(body, "run_enrichers", False)
        if bool_err is not None:
            return bool_err

        raw_expected_enrichers = body.get("expected_enrichers")
        expected_enrichers: list[str] | None = None
        if raw_expected_enrichers is not None:
            if not isinstance(raw_expected_enrichers, list) or not all(
                isinstance(x, str) for x in raw_expected_enrichers
            ):
                return web.json_response(
                    {"error": "'expected_enrichers' must be a list of strings"}, status=400
                )
            expected_enrichers = list(raw_expected_enrichers)

        raw_events = body.get("events")
        if not isinstance(raw_events, list) or not raw_events:
            return web.json_response(
                {"error": "'events' must be a non-empty list of event objects"},
                status=400,
            )
        if len(raw_events) > 50:
            return web.json_response(
                {"error": "At most 50 events may be simulated in a single request"},
                status=400,
            )
        try:
            events = [InternalEvent.model_validate(ev) for ev in raw_events]
        except Exception as exc:
            return web.json_response(
                {"error": f"Invalid event payload: {_sanitize_error_text(str(exc))}"},
                status=400,
            )

        raw_route = body.get("route")
        route_id = str(body.get("route_id") or "").strip()
        route_override: RouteEntryConfig | None = None

        if raw_route is not None:
            if not isinstance(raw_route, dict):
                return web.json_response({"error": "'route' must be a JSON object"}, status=400)
            cleaned = dict(raw_route)
            for ui_key in ("route_id", "paused", "timer_id", "_env"):
                cleaned.pop(ui_key, None)
            if cleaned.get("campaign_id") == "":
                cleaned["campaign_id"] = None
            if cleaned.get("update_key") == "":
                cleaned["update_key"] = None
            if cleaned.get("mode", "event_driven") != "timed":
                cleaned.pop("cron", None)
                cleaned.pop("interval_seconds", None)
            else:
                if cleaned.get("cron") == "":
                    cleaned["cron"] = None
                if cleaned.get("cron") and cleaned.get("interval_seconds") is not None:
                    cleaned.pop("interval_seconds", None)
            try:
                route_override = RouteEntryConfig.model_validate(cleaned)
            except Exception as exc:
                return web.json_response(
                    {"error": f"Invalid route config: {_sanitize_error_text(str(exc))}"},
                    status=400,
                )
            # Deduplicate enrichers & custom_filters
            dedup_enrichers = list(dict.fromkeys(route_override.enrichers))
            dedup_custom = list(dict.fromkeys(route_override.custom_filters))
            route_override = route_override.model_copy(
                update={"enrichers": dedup_enrichers, "custom_filters": dedup_custom}
            )
        elif not route_id:
            return web.json_response(
                {"error": "Either 'route_id' or 'route' must be provided"},
                status=400,
            )

        # Acquire a leased runtime generation AFTER body parsing so teardown cannot interrupt
        # simulation and authorization + execution share one pinned generation.
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                pipeline,
                _scheduler,
                targets_reg,
                template_ids,
                fmt_resolver,
            ):
                user = await _require(request, Role.MEMBER)
                if isinstance(user, web.Response):
                    return user
                snapshot = (cfg, pipeline, targets_reg, template_ids, fmt_resolver)
                if route_override is not None:
                    route_cfg = route_override
                    effective_route_id = route_id or "draft_route"
                else:
                    saved = cfg.routes.get(route_id)
                    if saved is None:
                        if not user.is_admin():
                            return web.json_response({"error": "Forbidden"}, status=403)
                        return web.json_response(
                            {"error": f"Unknown route '{route_id}'"}, status=404
                        )
                    route_cfg = saved
                    effective_route_id = route_id

                # Resolve effective campaign ONCE against the leased generation
                eff_cid, eff_camp = pipeline._find_campaign(effective_route_id, route_cfg)
                allowed_targets_for_diag: set[str] | None = None

                # Authorize BEFORE collection-limit and consent-drift checks so inaccessible
                # routes return uniform 403 rather than leaking existence.
                if not user.is_admin():
                    if route_override is not None:
                        cid = route_cfg.campaign_id
                        if (
                            not cid
                            or cid not in cfg.campaigns
                            or not has_campaign_permission(
                                user, cid, CampaignPermission.ROUTE_MANAGE
                            )
                            or not has_campaign_permission(
                                user, cid, CampaignPermission.CAMPAIGN_VIEW
                            )
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)
                        eff_cid = cid
                        eff_camp = cfg.campaigns[cid]
                        req_perm = CampaignPermission.ROUTE_MANAGE
                    else:
                        if (
                            not eff_cid
                            or eff_camp is None
                            or not has_campaign_permission(
                                user, eff_cid, CampaignPermission.CAMPAIGN_VIEW
                            )
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)
                        req_perm = CampaignPermission.CAMPAIGN_VIEW

                    scoped_cids = [eff_cid]
                    reg_formatters = set(pipeline._registry.formatters.keys())

                    if not _can_access_formatter(
                        user,
                        route_cfg.formatter,
                        cfg,
                        template_ids,
                        registered_formatters=reg_formatters,
                        campaign_ids=scoped_cids,
                    ):
                        return web.json_response({"error": "Forbidden"}, status=403)

                    for tid in (*route_cfg.targets, *route_cfg.poll_targets):
                        if not can_access_target_with_permission(
                            user, tid, cfg, req_perm, campaign_ids=scoped_cids
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)

                    for ev in events:
                        if ev.target_id and not can_access_target_with_permission(
                            user,
                            ev.target_id,
                            cfg,
                            CampaignPermission.CAMPAIGN_VIEW,
                            campaign_ids=scoped_cids,
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)

                    for did in route_cfg.destinations:
                        if not can_access_destination_with_permission(
                            user, did, cfg, req_perm, campaign_ids=scoped_cids
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)

                    if not _authorize_destination_groups(
                        user,
                        list(route_cfg.destination_groups),
                        cfg,
                        req_perm,
                        campaign_ids=scoped_cids,
                    ):
                        return web.json_response({"error": "Forbidden"}, status=403)

                    if run_enrichers and route_cfg.enrichers:
                        live_err = _check_live_enrichers_allowed(
                            user,
                            eff_cid,
                            eff_camp,
                            list(route_cfg.enrichers),
                            pipeline._registry.providers,
                        )
                        if live_err is not None:
                            return live_err

                    all_target_ids = set(cfg.targets.keys()) | {
                        t.target_id for t in targets_reg.list_all()
                    }
                    allowed_targets_for_diag = {
                        tid
                        for tid in all_target_ids
                        if can_access_target_with_permission(
                            user,
                            tid,
                            cfg,
                            CampaignPermission.CAMPAIGN_VIEW,
                            campaign_ids=scoped_cids,
                        )
                    }

                # Reject stale saved-route enricher consent if server-side enrichers drifted
                if (
                    route_override is None
                    and run_enrichers
                    and expected_enrichers is not None
                    and list(route_cfg.enrichers) != expected_enrichers
                ):
                    return web.json_response(
                        {
                            "error": (
                                "Saved route enrichers changed since consent was granted; "
                                "refresh the route and re-confirm."
                            )
                        },
                        status=409,
                    )

                # Enforce collection bounds across all route lists
                if (
                    len(route_cfg.enrichers) > 16
                    or len(route_cfg.custom_filters) > 16
                    or len(route_cfg.targets) > 64
                    or len(route_cfg.poll_targets) > 64
                    or len(route_cfg.filters.event_types) > 64
                    or len(route_cfg.filters.has_traits) > 64
                    or len(route_cfg.filters.target_tags) > 64
                    or len(route_cfg.destinations) > 32
                    or len(route_cfg.destination_groups) > 16
                ):
                    return web.json_response(
                        {"error": "Route exceeds simulation collection limits"}, status=400
                    )

                result = await bridge.simulate_route(
                    effective_route_id,
                    events,
                    route_override=route_override,
                    trigger_mode=trigger_mode,
                    apply_filters=apply_filters,
                    allowed_targets=allowed_targets_for_diag,
                    effective_campaign=(eff_cid, eff_camp),
                    run_enrichers=run_enrichers,
                    snapshot=snapshot,
                )
                return web.json_response(result)
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )

    async def handle_put_section(request: web.Request) -> web.Response:
        section = request.match_info["section"]
        if section not in (
            "targets",
            "destinations",
            "destination_groups",
            "campaigns",
            "routes",
            "plugins",
        ):
            return web.json_response({"error": "Invalid section"}, status=404)
        min_role = Role.MEMBER if section == "routes" else Role.ADMIN
        user = await _require(request, min_role)
        if isinstance(user, web.Response):
            return user
        item_id = request.match_info["item_id"]
        max_b = (
            _MAX_PERSIST_BODY_BYTES
            if not user.is_admin()
            else _MAX_SIMULATE_BODY_BYTES
        )
        body, err = await _read_bounded_json(request, max_bytes=max_b)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)

        canonical_route_body: dict[str, Any] | None = None
        should_clear_route_buffer = False
        validated_route: RouteEntryConfig | None = None
        if section == "routes":
            cleaned_route = dict(body)
            for ui_key in ("route_id", "paused", "timer_id"):
                cleaned_route.pop(ui_key, None)
            if not user.is_admin():
                if "_env" in body:
                    return web.json_response(
                        {"error": "Only admins may update environment variables"}, status=403
                    )
                if _contains_env_interpolation(item_id) or _contains_env_interpolation(body):
                    return web.json_response(
                        {
                            "error": (
                                "Environment variable interpolation (${...}) is restricted to "
                                "admins"
                            )
                        },
                        status=400,
                    )
            if cleaned_route.get("campaign_id") == "":
                cleaned_route["campaign_id"] = None
            if cleaned_route.get("update_key") == "":
                cleaned_route["update_key"] = None
            if not user.is_admin():
                try:
                    validated_route = RouteEntryConfig.model_validate(cleaned_route)
                except Exception as exc:
                    return web.json_response(
                        {"error": f"Invalid route config: {_sanitize_error_text(str(exc))}"},
                        status=400,
                    )

        def _authorize_section_put(fresh_user: User) -> web.Response | None:
            nonlocal canonical_route_body, should_clear_route_buffer, validated_route
            cfg = bridge.config
            if section == "routes":
                prev_route = cfg.routes.get(item_id)
                if fresh_user.is_admin():
                    if prev_route is not None:
                        try:
                            new_cmp = RouteEntryConfig.model_validate(
                                {
                                    k: v
                                    for k, v in body.items()
                                    if k not in ("route_id", "paused", "timer_id", "_env")
                                }
                            )
                            if (
                                new_cmp.campaign_id != prev_route.campaign_id
                                or new_cmp.targets != prev_route.targets
                                or new_cmp.mode != prev_route.mode
                                or new_cmp.action != prev_route.action
                                or new_cmp.filters != prev_route.filters
                                or new_cmp.custom_filters != prev_route.custom_filters
                            ):
                                should_clear_route_buffer = True
                        except Exception:
                            pass
                    return None
                if "_env" in body or env_updates:
                    return web.json_response(
                        {"error": "Only admins may update environment variables"}, status=403
                    )
                if _contains_env_interpolation(item_id) or _contains_env_interpolation(body):
                    return web.json_response(
                        {
                            "error": (
                                "Environment variable interpolation (${...}) is restricted to "
                                "admins"
                            )
                        },
                        status=400,
                    )
                if validated_route is None:
                    try:
                        validated_route = RouteEntryConfig.model_validate(cleaned_route)
                    except Exception as exc:
                        return web.json_response(
                            {"error": f"Invalid route config: {_sanitize_error_text(str(exc))}"},
                            status=400,
                        )
                exists = item_id in cfg.routes
                existing_cids = set(campaigns_for_route(cfg, item_id))
                existing_eff_cid: str | None = None
                if exists and prev_route is not None:
                    existing_eff_cid, _ = bridge.pipeline._find_campaign(item_id, prev_route)
                    if existing_eff_cid:
                        existing_cids.add(existing_eff_cid)
                # Always authorize pre-existing campaign references even when the route
                # dict entry is absent (prevents hijacking dangling campaign.routes refs).
                if (exists or existing_cids) and (
                    not existing_cids
                    or not all(
                        has_campaign_permission(
                            fresh_user, c, CampaignPermission.ROUTE_MANAGE
                        )
                        for c in existing_cids
                    )
                ):
                    return web.json_response(
                        {"error": "Missing 'route.manage' permission for existing route"},
                        status=403,
                    )
                # Prohibit replacing an existing route when the caller only has partial resource
                # visibility (prevents saving a projected route from silently deleting hidden
                # targets, destinations, or destination groups).
                if prev_route is not None and existing_eff_cid:
                    prev_scope = [existing_eff_cid]
                    for old_tid in (*prev_route.targets, *prev_route.poll_targets):
                        if not can_access_target_with_permission(
                            fresh_user,
                            old_tid,
                            cfg,
                            CampaignPermission.ROUTE_MANAGE,
                            campaign_ids=prev_scope,
                        ):
                            return web.json_response(
                                {
                                    "error": (
                                        "Cannot replace route containing data sources outside "
                                        "your permissions"
                                    )
                                },
                                status=403,
                            )
                    for old_did in prev_route.destinations:
                        if not can_access_destination_with_permission(
                            fresh_user,
                            old_did,
                            cfg,
                            CampaignPermission.ROUTE_MANAGE,
                            campaign_ids=prev_scope,
                        ):
                            return web.json_response(
                                {
                                    "error": (
                                        "Cannot replace route containing destinations outside "
                                        "your permissions"
                                    )
                                },
                                status=403,
                            )
                    if not _authorize_destination_groups(
                        fresh_user,
                        list(prev_route.destination_groups),
                        cfg,
                        CampaignPermission.ROUTE_MANAGE,
                        campaign_ids=prev_scope,
                    ):
                        return web.json_response(
                            {
                                "error": (
                                    "Cannot replace route containing destination groups outside "
                                    "your permissions"
                                )
                            },
                            status=403,
                        )
                target_cid = validated_route.campaign_id or existing_eff_cid
                if (
                    not target_cid
                    or target_cid not in cfg.campaigns
                    or not has_campaign_permission(
                        fresh_user, target_cid, CampaignPermission.ROUTE_MANAGE
                    )
                    or not has_campaign_permission(
                        fresh_user, target_cid, CampaignPermission.CAMPAIGN_VIEW
                    )
                ):
                    return web.json_response(
                        {"error": "Missing 'route.manage' permission for target campaign"},
                        status=403,
                    )
                # Non-admin event-consuming routes (event_driven or timed digest) MUST specify
                # explicit authorized input `targets` (poll_targets does not restrict EventBus).
                consumes_bus_events = validated_route.mode == "event_driven" or (
                    validated_route.mode == "timed" and validated_route.action == "digest"
                )
                if consumes_bus_events and not validated_route.targets:
                    return web.json_response(
                        {
                            "error": (
                                "Non-admin event-consuming routes must specify at least one "
                                "authorized target in 'targets'"
                            )
                        },
                        status=400,
                    )
                scoped_route_cids = [target_cid]
                tpl_ids = set(bridge.templates.keys()) | set(cfg.templates.keys())
                reg_formatters = set(bridge.registry.formatters.keys())
                if not _can_access_formatter(
                    fresh_user,
                    validated_route.formatter,
                    cfg,
                    tpl_ids,
                    registered_formatters=reg_formatters,
                    campaign_ids=scoped_route_cids,
                ):
                    return web.json_response(
                        {"error": f"No access to template/formatter '{validated_route.formatter}'"},
                        status=403,
                    )
                for tid in (*validated_route.targets, *validated_route.poll_targets):
                    if not can_access_target_with_permission(
                        fresh_user,
                        tid,
                        cfg,
                        CampaignPermission.ROUTE_MANAGE,
                        campaign_ids=scoped_route_cids,
                    ):
                        return web.json_response(
                            {"error": f"No access to data source '{tid}'"}, status=403
                        )
                for did in validated_route.destinations:
                    if not can_access_destination_with_permission(
                        fresh_user,
                        did,
                        cfg,
                        CampaignPermission.ROUTE_MANAGE,
                        campaign_ids=scoped_route_cids,
                    ):
                        return web.json_response(
                            {"error": f"No access to destination '{did}'"}, status=403
                        )
                if not _authorize_destination_groups(
                    fresh_user,
                    list(validated_route.destination_groups),
                    cfg,
                    CampaignPermission.ROUTE_MANAGE,
                    campaign_ids=scoped_route_cids,
                ):
                    return web.json_response(
                        {"error": "No access to one or more destination groups"}, status=403
                    )
                if validated_route.enrichers:
                    camp_obj = cfg.campaigns[target_cid]
                    live_names = [
                        ename
                        for ename in validated_route.enrichers
                        if getattr(bridge.registry.providers.get(ename), "preview_safe", False)
                        is not True
                    ]
                    if live_names:
                        allowed_enr = set(camp_obj.enrichers or [])
                        if not allowed_enr or any(e not in allowed_enr for e in live_names):
                            return web.json_response(
                                {"error": "No access to one or more route enrichers"}, status=403
                            )
                final_route = validated_route.model_copy(update={"campaign_id": target_cid})
                dumped = final_route.model_dump(mode="json")
                if _contains_env_interpolation(dumped):
                    return web.json_response(
                        {
                            "error": (
                                "Environment variable interpolation (${...}) is restricted to "
                                "admins"
                            )
                        },
                        status=400,
                    )
                if prev_route is not None and (
                    final_route.campaign_id != prev_route.campaign_id
                    or final_route.targets != prev_route.targets
                    or final_route.mode != prev_route.mode
                    or final_route.action != prev_route.action
                    or final_route.filters != prev_route.filters
                    or final_route.custom_filters != prev_route.custom_filters
                ):
                    should_clear_route_buffer = True
                canonical_route_body = dumped
                return None
            return None

        env_updates = body.pop("_env", None) if user.is_admin() else None

        def _mutate(raw: dict[str, Any]) -> None:
            sec_map = raw.setdefault(section, {})
            effective_body = canonical_route_body if canonical_route_body is not None else body
            if section == "plugins" and isinstance(sec_map.get(item_id), dict):
                # Preserve isolation, spec, command, endpoint, webhook_secret, permissions, etc.
                sec_map[item_id] = {**sec_map[item_id], **effective_body}
            else:
                sec_map[item_id] = effective_body
            if section == "routes":
                new_cid = (
                    str(effective_body["campaign_id"])
                    if effective_body.get("campaign_id")
                    else None
                )
                for camp_id, camp_obj in raw.get("campaigns", {}).items():
                    if not isinstance(camp_obj, dict):
                        continue
                    lst = camp_obj.get("routes")
                    if new_cid and camp_id == new_cid:
                        lst = camp_obj.setdefault("routes", [])
                        if item_id not in lst:
                            lst.append(item_id)
                    elif isinstance(lst, list) and item_id in lst and new_cid is not None:
                        lst.remove(item_id)

        async def _post_route_reload() -> None:
            if section == "routes" and should_clear_route_buffer:
                new_route = bridge.config.routes.get(item_id)
                if new_route is not None:
                    new_fp = bridge.scheduler._binding_fingerprint(item_id, new_route)
                    await bridge.state.clear_buffered_events(item_id, exclude_fingerprint=new_fp)
                else:
                    await bridge.state.clear_buffered_events(item_id)

        return await _save_and_reload(
            _mutate,
            env_updates=env_updates,
            request=request,
            min_role=min_role,
            authorize=_authorize_section_put,
            after_reload=_post_route_reload if section == "routes" else None,
        )

    async def handle_delete_section(request: web.Request) -> web.Response:
        section = request.match_info["section"]
        if section not in ("targets", "destinations", "destination_groups", "campaigns", "routes"):
            return web.json_response({"error": "Invalid section"}, status=404)
        min_role = Role.MEMBER if section == "routes" else Role.ADMIN
        user = await _require(request, min_role)
        if isinstance(user, web.Response):
            return user
        item_id = request.match_info["item_id"]

        def _authorize_delete_section(fresh_user: User) -> web.Response | None:
            if section != "routes" or fresh_user.is_admin():
                return None
            cfg = bridge.config
            cids = set(campaigns_for_route(cfg, item_id))
            rcfg = cfg.routes.get(item_id)
            if rcfg is not None:
                eff_cid, _ = bridge.pipeline._find_campaign(item_id, rcfg)
                if eff_cid:
                    cids.add(eff_cid)
            if not cids or not all(
                has_campaign_permission(fresh_user, c, CampaignPermission.ROUTE_MANAGE)
                for c in cids
            ):
                return web.json_response({"error": "Missing 'route.manage' permission"}, status=403)
            return None

        def _mutate(raw: dict[str, Any]) -> None:
            raw.setdefault(section, {}).pop(item_id, None)
            if section == "routes":
                for camp in raw.get("campaigns", {}).values():
                    if isinstance(camp, dict) and item_id in camp.get("routes", []):
                        camp["routes"].remove(item_id)

        async def _post_delete_reload() -> None:
            if section == "routes":
                await bridge.state.clear_buffered_events(item_id)

        return await _save_and_reload(
            _mutate,
            request=request,
            min_role=min_role,
            authorize=_authorize_delete_section,
            after_reload=_post_delete_reload if section == "routes" else None,
        )

    # --- Extensions & Target API Analyzer ---

    async def handle_list_extensions(request: web.Request) -> web.Response:
        res = await _require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        return web.json_response({"extensions": bridge.list_extensions()})

    async def handle_apply_extension(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        if bridge.config_manager is None:
            return web.json_response(
                {"error": "Config persistence is unavailable (no config_path)"}, status=501
            )
        ext_id = request.match_info["extension_id"]
        if request.can_read_body:
            body, err = await _read_json(request)
            if err is not None:
                return err
            assert body is not None
        else:
            body = {}
        async with _config_lock:
            snap = bridge.config_manager.snapshot()
            prev_cfg = bridge.config
            raw = bridge.config_manager.read_raw()
            saved = False
            try:
                updated, env_updates, summary = bridge.extensions.apply(
                    ext_id,
                    raw,
                    plugin_enabled=body.get("plugins"),
                    inputs=body.get("inputs"),
                    flags=body.get("flags"),
                    include_templates=bool(body.get("include_templates", True)),
                    include_campaigns=bool(body.get("include_campaigns", True)),
                    overwrite_existing=bool(body.get("overwrite_existing", False)),
                    generated_tokens={
                        "EDBRIDGE_INGEST_TOKEN": os.environ.get("EDBRIDGE_INGEST_TOKEN")
                        or generate_token()
                    },
                )
                new_cfg = bridge.config_manager.save_raw(updated, env_updates=env_updates)
                saved = True
                bridge._reload_skipped_teardown = False
                await bridge.reload(new_cfg)
            except BaseException as exc:
                bridge.config_manager.restore(snap)
                if saved and not bridge._reload_skipped_teardown:
                    with contextlib.suppress(BaseException):
                        await _run_cleanup_shielded(bridge.reload(prev_cfg))
                if isinstance(exc, KeyError) and not saved:
                    # Unknown extension: nothing was persisted or reloaded.
                    return web.json_response({"error": str(exc)}, status=404)
                if isinstance(exc, Exception):
                    return web.json_response({"error": str(exc)}, status=400)
                raise
            masked_cfg = bridge.config_manager.read_masked()
        return web.json_response(
            {
                "ok": True,
                "summary": summary,
                "extensions": bridge.list_extensions(),
                "config": masked_cfg,
            }
        )

    async def handle_analyze_target(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        if request.can_read_body:
            body, err = await _read_json(request)
            if err is not None:
                return err
            assert body is not None
        else:
            body = {}
        url = str(body.get("url") or "").strip()
        if not url:
            return web.json_response({"error": "url is required"}, status=400)
        try:
            report = await bridge.analyze_target_url(
                url,
                auth_header=str(body.get("auth_header") or ""),
                token=str(body.get("token") or ""),
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(report)

    # --- Security, Network Policy & Trusted Publisher Keys ---

    async def handle_get_security(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        cfg = bridge.config
        trusted_pubs = await bridge.state.list_trusted_publishers()
        trusted_ids = {str(p.get("key_id") or "") for p in trusted_pubs}
        return web.json_response(
            {
                "auth_mode": cfg.interfaces.http.auth_mode,
                "require_tls_for_remote_ingest": cfg.interfaces.http.require_tls_for_remote_ingest,
                "trusted_proxies": list(cfg.interfaces.http.trusted_proxies),
                "plugin_trust_mode": cfg.app.plugin_trust_mode,
                "require_signed_bus": cfg.app.require_signed_bus,
                "bus_max_concurrency": cfg.app.bus_max_concurrency,
                "bus_handler_timeout_seconds": cfg.app.bus_handler_timeout_seconds,
                "delivery_retry_enabled": cfg.app.delivery_retry_enabled,
                "delivery_retry_max_attempts": cfg.app.delivery_retry_max_attempts,
                "delivery_retry_backoff_seconds": list(cfg.app.delivery_retry_backoff_seconds),
                "pack_catalog_urls": list(cfg.app.pack_catalog_urls),
                "update_check_enabled": cfg.app.update_check_enabled,
                "update_check_interval_hours": cfg.app.update_check_interval_hours,
                "core_release_check_url": cfg.app.core_release_check_url,
                "network": cfg.app.network.model_dump(mode="json"),
                "effective_network": cfg.effective_network_policy().model_dump(mode="json"),
                "trusted_publishers": trusted_pubs,
                "trusted_plugins": await bridge.state.list_trusted_plugins(),
                "official_publisher_key": get_official_publisher_key_info(
                    trusted_key_ids=trusted_ids
                ),
            }
        )

    async def handle_put_security(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body, err = await _read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)

        def _mutate(raw: dict[str, Any]) -> None:
            app_sec = raw.setdefault("app", {})
            http_sec = raw.setdefault("interfaces", {}).setdefault("http", {})

            if "plugin_trust_mode" in body:
                mode = str(body["plugin_trust_mode"]).strip()
                if mode not in ("warn", "strict"):
                    raise ValueError("plugin_trust_mode must be 'warn' or 'strict'")
                app_sec["plugin_trust_mode"] = mode

            if "require_signed_bus" in body:
                app_sec["require_signed_bus"] = bool(body["require_signed_bus"])

            if "bus_max_concurrency" in body:
                val = int(body["bus_max_concurrency"])
                if val < 1 or val > 256:
                    raise ValueError("bus_max_concurrency must be between 1 and 256")
                app_sec["bus_max_concurrency"] = val

            if "bus_handler_timeout_seconds" in body:
                val = float(body["bus_handler_timeout_seconds"])
                if val < 1.0 or val > 600.0:
                    raise ValueError("bus_handler_timeout_seconds must be between 1 and 600")
                app_sec["bus_handler_timeout_seconds"] = val

            if "delivery_retry_enabled" in body:
                app_sec["delivery_retry_enabled"] = bool(body["delivery_retry_enabled"])

            if "delivery_retry_max_attempts" in body:
                val = int(body["delivery_retry_max_attempts"])
                if val < 1 or val > 20:
                    raise ValueError("delivery_retry_max_attempts must be between 1 and 20")
                app_sec["delivery_retry_max_attempts"] = val

            if "delivery_retry_backoff_seconds" in body:
                raw_sched = body["delivery_retry_backoff_seconds"]
                if not isinstance(raw_sched, list) or not raw_sched:
                    raise ValueError("delivery_retry_backoff_seconds must be a non-empty list")
                cleaned = [int(x) for x in raw_sched]
                if any(x < 1 or x > 86400 for x in cleaned):
                    raise ValueError("Backoff delays must be between 1 and 86400 seconds")
                app_sec["delivery_retry_backoff_seconds"] = cleaned

            if "pack_catalog_urls" in body:
                raw_urls = body["pack_catalog_urls"]
                if not isinstance(raw_urls, list):
                    raise ValueError("pack_catalog_urls must be a list of URLs")
                cleaned_urls: list[str] = []
                for entry in raw_urls:
                    if not isinstance(entry, str):
                        raise ValueError("Each pack_catalog_urls entry must be a string")
                    u = entry.strip()
                    if not u:
                        continue
                    parsed = urlparse(u)
                    if parsed.scheme not in ("http", "https") or not parsed.netloc:
                        raise ValueError(
                            f"Invalid pack catalog URL '{u}': "
                            "must be a valid http:// or https:// URL"
                        )
                    if u not in cleaned_urls:
                        cleaned_urls.append(u)
                app_sec["pack_catalog_urls"] = cleaned_urls

            if "update_check_enabled" in body:
                app_sec["update_check_enabled"] = bool(body["update_check_enabled"])

            if "update_check_interval_hours" in body:
                raw_interval = body["update_check_interval_hours"]
                if isinstance(raw_interval, bool):
                    raise ValueError(
                        "update_check_interval_hours must be an integer between 1 and 168"
                    )
                val = int(raw_interval)
                if val < 1 or val > 168:
                    raise ValueError("update_check_interval_hours must be between 1 and 168")
                app_sec["update_check_interval_hours"] = val

            if "core_release_check_url" in body:
                raw_core_url = body["core_release_check_url"]
                if not isinstance(raw_core_url, str):
                    raise ValueError("core_release_check_url must be a string")
                cleaned_core_url = raw_core_url.strip()
                if cleaned_core_url:
                    parsed_core = urlparse(cleaned_core_url)
                    if parsed_core.scheme not in ("http", "https") or not parsed_core.netloc:
                        raise ValueError(
                            f"Invalid core_release_check_url '{cleaned_core_url}': "
                            "must be a valid http:// or https:// URL"
                        )
                app_sec["core_release_check_url"] = cleaned_core_url

            if "network" in body:
                if not isinstance(body["network"], dict):
                    raise ValueError("network must be an object")
                existing_net = app_sec.get("network")
                merged_net = (
                    {**existing_net, **body["network"]}
                    if isinstance(existing_net, dict)
                    else dict(body["network"])
                )
                pol = OutboundNetworkPolicy.model_validate(merged_net)
                if pol.max_redirects < 0 or pol.max_redirects > 20:
                    raise ValueError("network.max_redirects must be between 0 and 20")
                app_sec["network"] = pol.model_dump(mode="json")

            if "trusted_proxies" in body:
                raw_proxies = body["trusted_proxies"]
                if not isinstance(raw_proxies, list):
                    raise ValueError("trusted_proxies must be a list of IP/CIDR strings")
                cleaned_proxies: list[str] = []
                for p in raw_proxies:
                    item = str(p).strip()
                    if not item:
                        continue
                    try:
                        ipaddress.ip_network(item, strict=False)
                    except ValueError as exc:
                        raise ValueError(
                            f"Invalid trusted_proxies IP/CIDR '{item}': {exc}"
                        ) from exc
                    cleaned_proxies.append(item)
                http_sec["trusted_proxies"] = cleaned_proxies

            if "require_tls_for_remote_ingest" in body:
                http_sec["require_tls_for_remote_ingest"] = bool(
                    body["require_tls_for_remote_ingest"]
                )

        return await _save_and_reload(
            _mutate, request=request, min_role=Role.ADMIN, include_config=False
        )

    async def handle_add_trusted_key(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body, err = await _read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        publisher = str(body.get("publisher") or "").strip()
        pem = str(body.get("public_key_pem") or "").strip()
        if not publisher:
            return web.json_response({"error": "publisher name is required"}, status=400)
        if not pem:
            return web.json_response({"error": "public_key_pem is required"}, status=400)
        try:
            key_id = compute_public_key_id(pem)
        except Exception as exc:
            return web.json_response(
                {"error": f"Invalid Ed25519 public key PEM: {exc}"}, status=400
            )
        await bridge.state.save_trusted_publisher(
            key_id=key_id, publisher=publisher, public_key_pem=pem
        )
        await bridge.reload(bridge.config)
        return web.json_response(
            {"ok": True, "key_id": key_id, "publisher": publisher, "reloaded": True},
            status=201,
        )

    async def handle_trust_official_key(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        async with _config_lock:
            existing = await bridge.state.list_trusted_publishers()
            already_trusted = any(
                str(p.get("key_id") or "") == OFFICIAL_PUBLISHER_KEY_ID for p in existing
            )
            if not already_trusted:
                await bridge.state.save_trusted_publisher(
                    key_id=OFFICIAL_PUBLISHER_KEY_ID,
                    publisher=OFFICIAL_PUBLISHER_NAME,
                    public_key_pem=OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM,
                )
                await bridge.reload(bridge.config)
        return web.json_response(
            {
                "ok": True,
                "key_id": OFFICIAL_PUBLISHER_KEY_ID,
                "publisher": OFFICIAL_PUBLISHER_NAME,
                "trusted": True,
                "already_trusted": already_trusted,
                "reloaded": not already_trusted,
            },
            status=200 if already_trusted else 201,
        )

    async def handle_delete_trusted_key(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        key_id = request.match_info["key_id"]
        deleted = await bridge.state.delete_trusted_publisher(key_id)
        if not deleted:
            return web.json_response({"error": f"Unknown key_id '{key_id}'"}, status=404)
        await bridge.reload(bridge.config)
        return web.json_response({"ok": True, "deleted": key_id, "reloaded": True})

    async def handle_diagnostics_bundle(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        bundle = await build_diagnostics_bundle(bridge)
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
        filename = f"edbridge-diagnostics-{stamp}.json"
        return web.Response(
            text=json.dumps(bundle, indent=2) + "\n",
            content_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    async def handle_backup_export(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        try:
            zip_bytes, _manifest = await asyncio.to_thread(
                create_backup_bytes,
                config_path=bridge.config_path,
                db_path=bridge.state.db_path,
                include_env=False,  # HTTP backup exports NEVER include .env secrets
            )
        except (ValueError, FileNotFoundError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
        filename = f"edbridge-backup-{stamp}.zip"
        return web.Response(
            body=zip_bytes,
            content_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
                "X-Backup-Includes-Env": "false",
            },
        )

    # --- Delivery Retry & Dead-Letter Outbox ---

    def _effective_route_campaign(cfg: Any, pipeline: Any, route_id: str) -> str | None:
        rcfg = cfg.routes.get(route_id)
        if rcfg is not None:
            eff_cid, _ = pipeline._find_campaign(route_id, rcfg)
            return eff_cid
        cids = campaigns_for_route(cfg, route_id)
        return cids[0] if len(cids) == 1 else None

    def _effective_delivery_campaign(item: dict[str, Any], cfg: Any, pipeline: Any) -> str | None:
        recorded_cid = item.get("campaign_id")
        if isinstance(recorded_cid, str) and recorded_cid:
            return recorded_cid
        return None

    def _can_access_delivery_targets(
        user: User,
        item: dict[str, Any],
        cfg: Any,
        perm: CampaignPermission,
        eff_cid: str,
    ) -> bool:
        if user.is_admin():
            return True
        ev_targets = {
            str(ev.get("target_id") or "").strip()
            for ev in (item.get("events") or [])
            if isinstance(ev, dict) and str(ev.get("target_id") or "").strip()
        }
        if ev_targets:
            return all(
                can_access_target_with_permission(
                    user, tid, cfg, perm, campaign_ids=[eff_cid]
                )
                for tid in ev_targets
            )
        rcfg = cfg.routes.get(item.get("route_id", ""))
        if rcfg is not None and (rcfg.targets or rcfg.poll_targets):
            return all(
                can_access_target_with_permission(
                    user, tid, cfg, perm, campaign_ids=[eff_cid]
                )
                for tid in (*rcfg.targets, *rcfg.poll_targets)
            )
        return True

    def _can_manage_delivery(user: User, item: dict[str, Any], cfg: Any, pipeline: Any) -> bool:
        if user.is_admin():
            return True
        eff_cid = _effective_delivery_campaign(item, cfg, pipeline)
        if not eff_cid:
            return False
        dest_id = item.get("destination_id", "")
        if not can_access_destination_with_permission(
            user,
            dest_id,
            cfg,
            CampaignPermission.CARD_SEND,
            campaign_ids=[eff_cid],
        ):
            return False
        return _can_access_delivery_targets(
            user, item, cfg, CampaignPermission.CARD_SEND, eff_cid
        )

    async def handle_list_deliveries(request: web.Request) -> web.Response:
        user = await resolve_request_user(request, bridge, _effective_token())
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        raw_status = (request.query.get("status") or "pending,dead_letter,uncertain").strip()
        if raw_status == "all":
            statuses = None
        else:
            statuses = [s.strip() for s in raw_status.split(",") if s.strip()]
        try:
            limit = max(1, min(200, int(request.query.get("limit", "50"))))
        except ValueError:
            limit = 50
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                pipeline,
                _scheduler,
                _targets,
                _tpl_ids,
                _fmt_resolver,
            ):
                user = await resolve_request_user(request, bridge, _effective_token())
                if user is None:
                    return web.json_response({"error": "Unauthorized"}, status=401)
                if user.is_admin():
                    items = await bridge.list_delivery_outbox(statuses=statuses, limit=limit)
                    counts = await bridge.refresh_outbox_counts()
                else:
                    # Fetch a wider slice before RBAC filtering so other campaigns cannot starve
                    raw_items = await bridge.list_delivery_outbox(statuses=statuses, limit=500)
                    vis = set(visible_campaign_ids(user, cfg))
                    filtered: list[dict[str, Any]] = []
                    for it in raw_items:
                        eff_cid = _effective_delivery_campaign(it, cfg, pipeline)
                        if (
                            eff_cid
                            and eff_cid in vis
                            and can_access_destination_with_permission(
                                user,
                                it.get("destination_id", ""),
                                cfg,
                                CampaignPermission.CAMPAIGN_VIEW,
                                campaign_ids=[eff_cid],
                            )
                            and _can_access_delivery_targets(
                                user, it, cfg, CampaignPermission.CAMPAIGN_VIEW, eff_cid
                            )
                        ):
                            filtered.append(it)
                    items = filtered[:limit]
                    counts = {
                        "pending": sum(1 for it in filtered if it.get("status") == "pending"),
                        "dead_letter": sum(
                            1 for it in filtered if it.get("status") == "dead_letter"
                        ),
                        "uncertain": sum(1 for it in filtered if it.get("status") == "uncertain"),
                    }
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )
        return web.json_response({"deliveries": items, "counts": counts})

    async def handle_retry_delivery(request: web.Request) -> web.Response:
        user = await resolve_request_user(request, bridge, _effective_token())
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        delivery_id = request.match_info["delivery_id"]
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                pipeline,
                _scheduler,
                _targets,
                _tpl_ids,
                _fmt_resolver,
            ):
                user = await resolve_request_user(request, bridge, _effective_token())
                if user is None:
                    return web.json_response({"error": "Unauthorized"}, status=401)
                item = await bridge.state.get_delivery_outbox_item(delivery_id)
                if item is None:
                    if not user.is_admin():
                        return web.json_response({"error": "Forbidden"}, status=403)
                    return web.json_response(
                        {"error": f"Unknown delivery '{delivery_id}'"}, status=404
                    )
                if not _can_manage_delivery(user, item, cfg, pipeline):
                    return web.json_response({"error": "Forbidden"}, status=403)
                auth_seq = int(item.get("seq") or 0)
                auth_status = str(item.get("status") or "")
                auth_lease_gen = int(item.get("lease_generation") or 0)
                result = await bridge.retry_delivery_now(
                    delivery_id,
                    expected_seq=auth_seq,
                    expected_status=auth_status,
                    expected_lease_generation=auth_lease_gen,
                )
                if result.get("conflict"):
                    return web.json_response(result, status=409)
                if result.get("non_retryable"):
                    return web.json_response(result, status=400)
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )
        return web.json_response(result)

    async def handle_reconcile_delivery(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        delivery_id = request.match_info["delivery_id"]
        body, err = await _read_json(request)
        if err is not None:
            return err
        assert body is not None
        action = str(body.get("action") or "").strip()
        if action not in ("resend", "mark_delivered"):
            return web.json_response(
                {"error": "action must be 'resend' or 'mark_delivered'"}, status=400
            )
        raw_ext_id = body.get("external_message_id")
        if raw_ext_id is not None and not isinstance(raw_ext_id, str):
            return web.json_response(
                {"error": "external_message_id must be a string"}, status=400
            )
        clean_ext_id = raw_ext_id.strip() if isinstance(raw_ext_id, str) else ""
        if clean_ext_id and action != "mark_delivered":
            return web.json_response(
                {"error": "external_message_id is only valid when action is 'mark_delivered'"},
                status=400,
            )
        try:
            result = await bridge.reconcile_delivery(
                delivery_id,
                action,
                external_message_id=clean_ext_id or None,
            )
        except KeyError:
            return web.json_response({"error": f"Unknown delivery '{delivery_id}'"}, status=404)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if result.get("conflict"):
            return web.json_response(result, status=409)
        return web.json_response(result)

    async def handle_dismiss_delivery(request: web.Request) -> web.Response:
        user = await resolve_request_user(request, bridge, _effective_token())
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        delivery_id = request.match_info["delivery_id"]
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                pipeline,
                _scheduler,
                _targets,
                _tpl_ids,
                _fmt_resolver,
            ):
                user = await resolve_request_user(request, bridge, _effective_token())
                if user is None:
                    return web.json_response({"error": "Unauthorized"}, status=401)
                item = await bridge.state.get_delivery_outbox_item(delivery_id)
                if item is None:
                    if not user.is_admin():
                        return web.json_response({"error": "Forbidden"}, status=403)
                    return web.json_response(
                        {"error": f"Unknown delivery '{delivery_id}'"}, status=404
                    )
                if not _can_manage_delivery(user, item, cfg, pipeline):
                    return web.json_response({"error": "Forbidden"}, status=403)
                auth_seq = int(item.get("seq") or 0)
                auth_status = str(item.get("status") or "")
                auth_lease_gen = int(item.get("lease_generation") or 0)
                ok = await bridge.dismiss_delivery(
                    delivery_id,
                    expected_seq=auth_seq,
                    expected_status=auth_status,
                    expected_lease_generation=auth_lease_gen,
                )
                if not ok:
                    latest = await bridge.state.get_delivery_outbox_item(delivery_id)
                    if (
                        latest is None
                        or int(latest.get("seq") or 0) != auth_seq
                        or str(latest.get("status") or "") != auth_status
                        or int(latest.get("lease_generation") or 0) != auth_lease_gen
                    ):
                        return web.json_response(
                            {
                                "error": (
                                    "Delivery changed concurrently; refresh and retry"
                                )
                            },
                            status=409,
                        )
                    if auth_status == "processing":
                        return web.json_response(
                            {
                                "error": (
                                    f"Delivery '{delivery_id}' is currently in flight (processing) "
                                    "and cannot be dismissed"
                                )
                            },
                            status=409,
                        )
                    return web.json_response(
                        {
                            "error": (
                                f"Delivery '{delivery_id}' is not pending, dead-letter, "
                                "or uncertain"
                            )
                        },
                        status=400,
                    )
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )
        return web.json_response({"ok": True, "dismissed": delivery_id})

    _ALLOWED_EDITOR_ASSET_EXTS = frozenset(
        {
            ".html",
            ".htm",
            ".js",
            ".mjs",
            ".css",
            ".svg",
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".woff",
            ".woff2",
            ".json",
        }
    )
    _MAX_EDITOR_ASSET_BYTES = 2 * 1024 * 1024  # 2 MiB

    async def handle_plugin_editor_asset(request: web.Request) -> web.Response:
        user = await resolve_request_user(request, bridge, _effective_token())
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        plugin_id = request.match_info["plugin_id"]
        asset_path = request.match_info["asset_path"]
        resolved = bridge.resolve_plugin_editor_asset(plugin_id, asset_path)
        if resolved is None:
            return web.json_response({"error": "Editor asset not found"}, status=404)
        if resolved.suffix.lower() not in _ALLOWED_EDITOR_ASSET_EXTS:
            return web.json_response({"error": "Unsupported editor asset file type"}, status=403)
        if resolved.stat().st_size > _MAX_EDITOR_ASSET_BYTES:
            return web.json_response({"error": "Editor asset exceeds size limit"}, status=413)
        raw_bytes = resolved.read_bytes()
        ctype, _ = mimetypes.guess_type(resolved.name)
        resp = web.Response(
            body=raw_bytes,
            content_type=ctype or "application/octet-stream",
        )
        # Strict sandbox CSP: forces opaque null origin even if navigated to directly in a tab,
        # blocks network/object/nested-frame access, and restricts framing to the Studio shell.
        resp.headers["Content-Security-Policy"] = (
            "sandbox allow-scripts; "
            "default-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "connect-src 'none'; "
            "object-src 'none'; "
            "frame-src 'none'; "
            "form-action 'none'; "
            "base-uri 'none'; "
            "frame-ancestors 'self';"
        )
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    app.router.add_get("/api/v1/auth/status", handle_auth_status)
    app.router.add_post("/api/v1/auth/setup", handle_setup)
    app.router.add_post("/api/v1/auth/login", handle_login)
    app.router.add_post("/api/v1/auth/logout", handle_logout)
    app.router.add_patch("/api/v1/auth/mode", handle_set_auth_mode)
    app.router.add_get("/api/v1/users", handle_list_users)
    app.router.add_post("/api/v1/users", handle_create_user)
    app.router.add_patch("/api/v1/users/{user_id}", handle_update_user)
    app.router.add_delete("/api/v1/users/{user_id}", handle_delete_user)
    app.router.add_put("/api/v1/users/{user_id}/campaigns/{campaign_id}", handle_set_membership)
    app.router.add_delete(
        "/api/v1/users/{user_id}/campaigns/{campaign_id}", handle_delete_membership
    )
    app.router.add_get("/api/v1/schemas", handle_schemas)
    app.router.add_get("/api/v1/resources", handle_resources)
    app.router.add_get("/api/v1/sources/overview", handle_sources_overview)
    app.router.add_get("/api/v1/campaigns", handle_list_campaigns)
    app.router.add_put("/api/v1/campaigns/{campaign_id}", handle_put_campaign)
    app.router.add_delete("/api/v1/campaigns/{campaign_id}", handle_delete_campaign)
    app.router.add_post("/api/v1/campaigns/{campaign_id}/pause", handle_pause_campaign)
    app.router.add_post("/api/v1/campaigns/{campaign_id}/resume", handle_resume_campaign)
    app.router.add_post("/api/v1/campaigns/{campaign_id}/trigger", handle_trigger_campaign)
    app.router.add_post("/api/v1/destinations/{destination_id}/test", handle_test_destination)
    app.router.add_post(
        "/api/v1/destinations/{destination_id}/probe-format", handle_probe_destination_format
    )
    app.router.add_get("/api/v1/samples", handle_samples)
    app.router.add_get("/api/v1/stream", handle_stream)
    app.router.add_get("/api/v1/entities", handle_entities)

    async def _close_sse_on_shutdown(_app: web.Application) -> None:
        bridge.stream_hub.close_all()

    app.on_shutdown.append(_close_sse_on_shutdown)
    app.router.add_post("/api/v1/tokens/generate", handle_gen_token)
    app.router.add_post("/api/v1/targets/{target_id}/poll", handle_poll_target)
    app.router.add_post("/api/v1/plugins/{plugin_id}/actions/{action}", handle_plugin_action)
    app.router.add_get("/api/v1/config", handle_get_config)
    app.router.add_put("/api/v1/config", handle_put_config)
    app.router.add_get("/api/v1/templates", handle_list_templates)
    app.router.add_put("/api/v1/templates/{template_id}", handle_put_template)
    app.router.add_delete("/api/v1/templates/{template_id}", handle_delete_template)
    app.router.add_post("/api/v1/templates/preview", handle_preview_template)
    app.router.add_post("/api/v1/events/enrich", handle_enrich_event)
    app.router.add_post("/api/v1/routes/simulate", handle_simulate_route)
    app.router.add_put("/api/v1/config/{section}/{item_id}", handle_put_section)
    app.router.add_delete("/api/v1/config/{section}/{item_id}", handle_delete_section)
    app.router.add_get("/api/v1/extensions", handle_list_extensions)
    app.router.add_post("/api/v1/extensions/{extension_id}/apply", handle_apply_extension)
    app.router.add_post("/api/v1/targets/analyze", handle_analyze_target)
    app.router.add_get("/api/v1/security", handle_get_security)
    app.router.add_put("/api/v1/security", handle_put_security)
    app.router.add_post("/api/v1/security/trusted-keys", handle_add_trusted_key)
    app.router.add_post("/api/v1/security/trust-official-key", handle_trust_official_key)
    app.router.add_delete("/api/v1/security/trusted-keys/{key_id}", handle_delete_trusted_key)
    app.router.add_get("/api/v1/diagnostics/bundle", handle_diagnostics_bundle)
    app.router.add_post("/api/v1/backup/export", handle_backup_export)
    app.router.add_get("/api/v1/deliveries", handle_list_deliveries)
    app.router.add_post("/api/v1/deliveries/{delivery_id}/retry", handle_retry_delivery)
    app.router.add_post("/api/v1/deliveries/{delivery_id}/reconcile", handle_reconcile_delivery)
    app.router.add_delete("/api/v1/deliveries/{delivery_id}", handle_dismiss_delivery)
    async def handle_list_packs(request: web.Request) -> web.Response:
        user = await resolve_request_user(request, bridge, _effective_token())
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        trusted_pubs = await bridge.state.list_trusted_publishers()
        trusted_ids = {str(p.get("key_id") or "") for p in trusted_pubs}
        official_info = get_official_publisher_key_info(trusted_key_ids=trusted_ids)
        dismissed = await bridge.is_packs_onboarding_dismissed()
        return web.json_response(
            {
                "packs": bridge.serialize_packs_catalog(),
                "suggested_allowed_hosts": bridge.packs.suggested_allowed_hosts(),
                "pack_catalog_urls": list(bridge.config.app.pack_catalog_urls),
                "packs_onboarding_dismissed": dismissed,
                "packs_onboarding_needed": bool(
                    user.is_admin() and len(bridge.packs.packs) == 0 and not dismissed
                ),
                "official_publisher_key": {
                    "publisher": official_info["publisher"],
                    "key_id": official_info["key_id"],
                    "trusted": official_info["trusted"],
                },
            }
        )

    async def handle_pack_studio_asset(request: web.Request) -> web.Response:
        user = await resolve_request_user(request, bridge, _effective_token())
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        pack_id = request.match_info["pack_id"]
        asset_path = request.match_info["asset_path"]
        resolved = bridge.resolve_pack_studio_asset(pack_id, asset_path)
        if resolved is None:
            return web.json_response({"error": "Pack studio asset not found"}, status=404)
        if resolved.suffix.lower() not in _ALLOWED_EDITOR_ASSET_EXTS:
            return web.json_response({"error": "Unsupported studio asset file type"}, status=403)
        if resolved.stat().st_size > _MAX_EDITOR_ASSET_BYTES:
            return web.json_response({"error": "Studio asset exceeds size limit"}, status=413)
        raw_bytes = resolved.read_bytes()
        ctype, _ = mimetypes.guess_type(resolved.name)
        resp = web.Response(
            body=raw_bytes,
            content_type=ctype or "application/octet-stream",
        )
        resp.headers["Content-Security-Policy"] = (
            "sandbox allow-scripts; "
            "default-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "connect-src 'none'; "
            "object-src 'none'; "
            "frame-src 'none'; "
            "form-action 'none'; "
            "base-uri 'none'; "
            "frame-ancestors 'self';"
        )
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    async def handle_pack_companion_download(request: web.Request) -> web.Response:
        user = await resolve_request_user(request, bridge, _effective_token())
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        pack_id = request.match_info["pack_id"]
        companion_id = request.match_info["companion_id"]
        try:
            built = bridge.build_pack_companion_download(pack_id, companion_id)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if built is None:
            return web.json_response({"error": "Pack companion not found"}, status=404)
        raw_bytes, filename, comp_sha, pack_sha = built
        ctype = "application/zip" if filename.endswith(".zip") else "application/octet-stream"
        resp = web.Response(body=raw_bytes, content_type=ctype)
        resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        resp.headers["X-EDBridge-Companion-SHA256"] = comp_sha
        resp.headers["X-EDBridge-Pack-SHA256"] = pack_sha
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    async def handle_pack_companion_config(request: web.Request) -> web.Response:
        user = await resolve_request_user(request, bridge, _effective_token())
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        pack_id = request.match_info["pack_id"]
        companion_id = request.match_info["companion_id"]
        body: dict[str, Any] = {}
        if request.can_read_body:
            try:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
            except Exception:
                body = {}
        loaded = bridge.packs.get(pack_id)
        if loaded is None:
            return web.json_response({"error": f"Unknown pack '{pack_id}'"}, status=404)
        comp = next(
            (c for c in loaded.manifest.data.companions if c.companion_id == companion_id),
            None,
        )
        if comp is None:
            return web.json_response({"error": f"Unknown companion '{companion_id}'"}, status=404)

        default_base = f"{request.scheme}://{request.host}"
        bridge_url = str(body.get("bridge_url") or default_base).rstrip("/")
        source = str(body.get("source") or comp.ingestor_target_type)
        # Resolve ingest token from override or configured target (admin/route-manager only)
        ingest_token = str(body.get("ingest_token") or "").strip()
        if not ingest_token and source:
            for tid, tcfg in bridge.config.targets.items():
                if tcfg.plugin == source and (
                    user.is_admin()
                    or can_access_target_with_permission(
                        user, tid, bridge.config, CampaignPermission.ROUTE_MANAGE
                    )
                ):
                    tok = str(tcfg.settings.get("ingest_token") or "").strip()
                    if tok:
                        ingest_token = tok
                        break
        variables = {
            "bridge_url": bridge_url,
            "source": source,
            "ingest_token": ingest_token,
            "member_handle": str(
                body.get("member_handle") or user.display_handle or user.username
            ),
            "username": user.username,
        }
        try:
            rendered = bridge.render_pack_companion_config(pack_id, companion_id, variables)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if rendered is None:
            return web.json_response({"error": "Pack companion not found"}, status=404)
        filename, content = rendered
        return web.json_response(
            {
                "ok": True,
                "filename": filename,
                "content": content,
                "bridge_url": bridge_url,
                "source": source,
                "has_token": bool(ingest_token),
            }
        )

    async def _read_ebpack_upload(
        request: web.Request,
    ) -> tuple[bytes | None, dict[str, Any], web.Response | None]:
        """Accept raw .ebpack bytes, multipart/form-data file, or base64 JSON payload."""
        ctype = (request.content_type or "").lower()
        opts: dict[str, Any] = {}
        if ctype.startswith("multipart/"):
            reader = await request.multipart()
            file_bytes: bytes | None = None
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name == "file":
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        chunk = await part.read_chunk(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > 25 * 1024 * 1024:
                            return (
                                None,
                                opts,
                                web.json_response(
                                    {"error": "Archive exceeds 25 MB limit"}, status=413
                                ),
                            )
                        chunks.append(chunk)
                    file_bytes = b"".join(chunks)
                elif part.name == "overwrite":
                    raw_flag = await part.read_chunk(1024)
                    val = raw_flag.decode("utf-8", errors="ignore").strip().lower()
                    opts["overwrite"] = val in ("1", "true", "yes")
            if not file_bytes:
                return (
                    None,
                    opts,
                    web.json_response({"error": "Missing 'file' upload"}, status=400),
                )
            return file_bytes, opts, None
        if "json" in ctype:
            body, err = await _read_json(request)
            if err is not None or body is None:
                return (
                    None,
                    opts,
                    err or web.json_response({"error": "Invalid JSON"}, status=400),
                )
            b64 = str(body.get("archive_base64") or "").strip()
            if not b64:
                return (
                    None,
                    opts,
                    web.json_response({"error": "'archive_base64' is required"}, status=400),
                )
            try:
                raw_bytes = base64.b64decode(b64, validate=True)
            except Exception:
                return (
                    None,
                    opts,
                    web.json_response({"error": "Invalid base64 payload"}, status=400),
                )
            opts["overwrite"] = bool(body.get("overwrite", True))
            return raw_bytes, opts, None
        raw_bytes = await request.read()
        if not raw_bytes:
            return None, opts, web.json_response({"error": "Empty upload body"}, status=400)
        opts["overwrite"] = request.query.get("overwrite", "true").lower() in ("1", "true", "yes")
        return raw_bytes, opts, None

    async def handle_pack_inspect(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        raw_bytes, _opts, err = await _read_ebpack_upload(request)
        if err is not None or raw_bytes is None:
            return err or web.json_response({"error": "Invalid archive"}, status=400)
        try:
            report = await bridge.inspect_ebpack(raw_bytes)
            return web.json_response(report)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_pack_install(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        raw_bytes, opts, err = await _read_ebpack_upload(request)
        if err is not None or raw_bytes is None:
            return err or web.json_response({"error": "Invalid archive"}, status=400)
        try:
            result = await bridge.install_ebpack(
                raw_bytes, overwrite=bool(opts.get("overwrite", True))
            )
            return web.json_response(result)
        except FileExistsError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_catalog_fetch(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        url = str((body if isinstance(body, dict) else {}).get("url") or "").strip()
        if not url:
            return web.json_response({"error": "Catalog 'url' is required"}, status=400)
        try:
            catalog = await bridge.fetch_pack_catalog(url)
            return web.json_response(catalog)
        except NetworkPolicyError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_inspect_url(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON object expected"}, status=400)
        url = str(body.get("url") or "").strip()
        sha256 = str(body.get("sha256") or "").strip()
        if not url:
            return web.json_response({"error": "Pack 'url' is required"}, status=400)
        try:
            report = await bridge.inspect_ebpack_url(url, expected_sha256=sha256)
            return web.json_response(report)
        except NetworkPolicyError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=403)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_pack_install_url(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON object expected"}, status=400)
        url = str(body.get("url") or "").strip()
        sha256 = str(body.get("sha256") or "").strip()
        overwrite = bool(body.get("overwrite", True))
        if not url:
            return web.json_response({"error": "Pack 'url' is required"}, status=400)
        try:
            result = await bridge.install_ebpack_url(
                url, expected_sha256=sha256, overwrite=overwrite
            )
            return web.json_response(result)
        except NetworkPolicyError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except FileExistsError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_install_batch(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body, err = await _read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        raw_items = body.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            return web.json_response(
                {"error": "'items' must be a non-empty list of pack download descriptors"},
                status=400,
            )
        if len(raw_items) > 20:
            return web.json_response(
                {"error": "Batch install is limited to at most 20 packs per request"},
                status=400,
            )
        normalized_items: list[dict[str, str]] = []
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                return web.json_response(
                    {"error": f"items[{idx}] must be a JSON object"}, status=400
                )
            url = str(item.get("url") or "").strip()
            if not url:
                return web.json_response(
                    {"error": f"items[{idx}].url is required"}, status=400
                )
            normalized_items.append(
                {
                    "url": url,
                    "sha256": str(item.get("sha256") or "").strip(),
                    "pack_id": str(item.get("pack_id") or "").strip(),
                }
            )

        trust_official = bool(body.get("trust_official_key", False))
        overwrite = bool(body.get("overwrite", True))
        trusted_official_now = False
        if trust_official:
            async with _config_lock:
                existing = await bridge.state.list_trusted_publishers()
                already = any(
                    str(p.get("key_id") or "") == OFFICIAL_PUBLISHER_KEY_ID for p in existing
                )
                if not already:
                    await bridge.state.save_trusted_publisher(
                        key_id=OFFICIAL_PUBLISHER_KEY_ID,
                        publisher=OFFICIAL_PUBLISHER_NAME,
                        public_key_pem=OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM,
                    )
                    trusted_official_now = True

        results: list[dict[str, Any]] = []
        installed_count = 0
        failed_count = 0
        for item in normalized_items:
            try:
                inst = await bridge.install_ebpack_url(
                    item["url"],
                    expected_sha256=item["sha256"],
                    expected_pack_id=item["pack_id"],
                    overwrite=overwrite,
                )
                installed_count += 1
                results.append(
                    {
                        "ok": True,
                        "pack_id": inst.get("pack_id") or item["pack_id"],
                        "version": inst.get("version", ""),
                        "signature_status": inst.get("signature_status", ""),
                        "source_url": item["url"],
                    }
                )
            except Exception as exc:
                failed_count += 1
                results.append(
                    {
                        "ok": False,
                        "pack_id": item["pack_id"],
                        "source_url": item["url"],
                        "error": str(exc),
                    }
                )

        dismissed = await bridge.is_packs_onboarding_dismissed()
        return web.json_response(
            {
                "ok": failed_count == 0,
                "installed_count": installed_count,
                "failed_count": failed_count,
                "trusted_official_key": trust_official,
                "trusted_official_key_added": trusted_official_now,
                "results": results,
                "packs": bridge.serialize_packs_catalog(),
                "packs_onboarding_dismissed": dismissed,
                "packs_onboarding_needed": bool(
                    len(bridge.packs.packs) == 0 and not dismissed
                ),
            }
        )

    async def handle_pack_onboarding_dismiss(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        dismissed = True
        if request.can_read_body:
            try:
                raw_body = await request.json()
                if isinstance(raw_body, dict) and "dismissed" in raw_body:
                    dismissed = bool(raw_body["dismissed"])
            except Exception:
                dismissed = True
        await bridge.set_packs_onboarding_dismissed(dismissed)
        return web.json_response(
            {
                "ok": True,
                "packs_onboarding_dismissed": dismissed,
                "packs_onboarding_needed": await bridge.packs_onboarding_needed(),
            }
        )

    async def handle_updates_status(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        return web.json_response(await bridge.get_update_status())

    async def handle_updates_check(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        catalog_urls: list[str] | None = None
        core_url: str | None = None
        if request.can_read_body:
            try:
                raw_body = await request.json()
                if isinstance(raw_body, dict):
                    if "catalog_urls" in raw_body:
                        raw_urls = raw_body["catalog_urls"]
                        if not isinstance(raw_urls, list) or not all(
                            isinstance(u, str) for u in raw_urls
                        ):
                            return web.json_response(
                                {"error": "'catalog_urls' must be a list of strings"},
                                status=400,
                            )
                        catalog_urls = raw_urls
                    if "core_url" in raw_body:
                        if not isinstance(raw_body["core_url"], str):
                            return web.json_response(
                                {"error": "'core_url' must be a string"},
                                status=400,
                            )
                        core_url = raw_body["core_url"]
            except Exception:
                catalog_urls = None
                core_url = None
        try:
            report = await bridge.check_all_updates(
                catalog_urls=catalog_urls,
                core_url=core_url,
                source="manual",
            )
            return web.json_response(report)
        except NetworkPolicyError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_check_updates(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        catalog_urls: list[str] | None = None
        if request.can_read_body:
            try:
                raw_body = await request.json()
                if isinstance(raw_body, dict) and "catalog_urls" in raw_body:
                    raw_urls = raw_body["catalog_urls"]
                    if not isinstance(raw_urls, list) or not all(
                        isinstance(u, str) for u in raw_urls
                    ):
                        return web.json_response(
                            {"error": "'catalog_urls' must be a list of strings"}, status=400
                        )
                    catalog_urls = raw_urls
            except Exception:
                catalog_urls = None
        try:
            report = await bridge.check_pack_updates(catalog_urls=catalog_urls)
            return web.json_response(report)
        except NetworkPolicyError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_rollback(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        pack_id = request.match_info["pack_id"]
        try:
            result = await bridge.rollback_pack(pack_id)
            return web.json_response(result)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except FileNotFoundError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_uninstall(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        pack_id = request.match_info["pack_id"]
        try:
            result = await bridge.uninstall_pack(pack_id)
            return web.json_response(result)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_get_recipe(request: web.Request) -> web.Response:
        res = await _require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        pack_id = request.match_info["pack_id"]
        recipe_id = request.match_info["recipe_id"]
        try:
            recipe = bridge.get_pack_recipe(pack_id, recipe_id)
            return web.json_response({"recipe": recipe})
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_apply_recipe(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        pack_id = request.match_info["pack_id"]
        recipe_id = request.match_info["recipe_id"]
        body: dict[str, Any] = {}
        try:
            if request.can_read_body:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:
            body = {}
        overwrite = bool(body.get("overwrite", False))
        dest_id = str(body.get("destination_id") or "").strip() or None
        try:
            result = await bridge.apply_pack_recipe(
                pack_id, recipe_id, overwrite=overwrite, destination_id=dest_id
            )
            return web.json_response(result)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=501)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_setup_pack_context(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        raw_ids = request.query.get("pack_ids", "").strip()
        pack_ids = [p.strip() for p in raw_ids.split(",") if p.strip()] if raw_ids else None
        return web.json_response(bridge.get_pack_setup_context(pack_ids=pack_ids))

    async def handle_setup_apply(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body, err = await _read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)

        answers = body.get("answers", {})
        if not isinstance(answers, dict):
            return web.json_response({"error": "'answers' must be a JSON object"}, status=400)

        pack_ids = body.get("pack_ids")
        if pack_ids is not None and (
            not isinstance(pack_ids, list) or not all(isinstance(p, str) for p in pack_ids)
        ):
            return web.json_response(
                {"error": "'pack_ids' must be a list of strings"}, status=400
            )

        recipes = body.get("recipes", [])
        if not isinstance(recipes, list):
            return web.json_response({"error": "'recipes' must be a list"}, status=400)

        dest_id = str(body.get("destination_id") or "").strip() or None
        try:
            result = await bridge.apply_pack_setup(
                answers=answers,
                pack_ids=pack_ids,
                recipes=recipes,
                destination_id=dest_id,
            )
            return web.json_response(result)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=501)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    # --- Optional AI Assistant & Orchestrator ---

    def _resolve_draft_ai_config(body: dict[str, Any] | None) -> AiConfig:
        base = bridge.config.ai.model_dump(mode="json")
        if not body:
            return bridge.config.ai
        merged = {**base}
        for field_name in (
            "enabled",
            "provider",
            "model",
            "base_url",
            "api_key",
            "mode",
            "allowed_actions",
            "system_prompt",
            "temperature",
            "max_tokens",
            "timeout_seconds",
            "max_tool_rounds",
            "max_auto_skills",
            "skill_trust_mode",
            "disabled_skills",
            "allow_local_endpoint",
            "extra_headers",
        ):
            if field_name in body:
                val = body[field_name]
                if field_name == "api_key" and val == MASK_SENTINEL:
                    continue
                merged[field_name] = val
        expanded = expand_env_tree(merged)
        return AiConfig.model_validate(expanded)

    async def handle_ai_status(request: web.Request) -> web.Response:
        res = await _require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        status = bridge.ai.get_status()
        if not res.is_admin():
            status = dict(status)
            status.pop("system_prompt", None)
            status.pop("configured_base_url", None)
            status.pop("base_url", None)
        return web.json_response(status)

    async def handle_put_ai_config(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body, err = await _read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)

        env_updates_raw = body.get("env_updates")
        env_updates: dict[str, str] | None = None
        if isinstance(env_updates_raw, dict):
            env_updates = {
                str(k): str(v) for k, v in env_updates_raw.items() if str(k).strip()
            }

        def _mutate(raw: dict[str, Any]) -> None:
            existing_ai = raw.get("ai") if isinstance(raw.get("ai"), dict) else {}
            merged = dict(existing_ai)
            for field_name in (
                "enabled",
                "provider",
                "model",
                "base_url",
                "api_key",
                "mode",
                "allowed_actions",
                "system_prompt",
                "temperature",
                "max_tokens",
                "timeout_seconds",
                "max_tool_rounds",
                "max_auto_skills",
                "skill_trust_mode",
                "disabled_skills",
                "allow_local_endpoint",
                "extra_headers",
            ):
                if field_name in body:
                    val = body[field_name]
                    if field_name == "api_key" and val == MASK_SENTINEL:
                        continue
                    merged[field_name] = val
            # Validate with expanded env (merged with any incoming env_updates)
            test_env = dict(os.environ)
            if env_updates:
                test_env.update(env_updates)
            AiConfig.model_validate(expand_env_tree(merged, env=test_env))
            raw["ai"] = merged

        resp = await _save_and_reload(
            _mutate,
            request=request,
            min_role=Role.ADMIN,
            env_updates=env_updates,
            include_config=False,
        )
        if resp.status == 200:
            return web.json_response({"ok": True, "ai": bridge.ai.get_status()})
        return resp

    async def handle_ai_check(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body: dict[str, Any] = {}
        try:
            if request.can_read_body:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:
            body = {}
        try:
            draft = _resolve_draft_ai_config(body)
            result = await bridge.ai.check_connection(draft)
            return web.json_response(result)
        except (AiProviderError, Exception) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_ai_models(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body: dict[str, Any] = {}
        try:
            if request.can_read_body:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:
            body = {}
        try:
            draft = _resolve_draft_ai_config(body)
            models = await bridge.ai.list_models(draft)
            return web.json_response(
                {"ok": True, "provider": draft.provider, "models": models}
            )
        except (AiProviderError, Exception) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_ai_chat(request: web.Request) -> web.Response:
        res = await _require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        user = res
        body, err = await _read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return web.json_response({"error": "'prompt' is required"}, status=400)
        history = body.get("history")
        if history is not None and not isinstance(history, list):
            return web.json_response({"error": "'history' must be a list"}, status=400)
        try:
            turn = await bridge.ai.chat(
                prompt,
                history=history,
                user_role=user.role,
                username=user.username,
                user=user,
            )
            return web.json_response({"ok": True, **turn.to_dict()})
        except AiProviderError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def handle_ai_list_proposals(request: web.Request) -> web.Response:
        res = await _require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        user = res
        status_filter = request.query.get("status")
        return web.json_response(
            {"proposals": bridge.ai.list_proposals(status=status_filter, user=user)}
        )

    async def handle_ai_approve_proposal(request: web.Request) -> web.Response:
        res = await _require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        user = res
        proposal_id = request.match_info["proposal_id"]
        try:
            prop = await bridge.ai.approve_proposal(
                proposal_id,
                approver_role=user.role,
                approver_name=user.username,
                approver=user,
            )
            return web.json_response({"ok": prop.status == "executed", "proposal": prop.to_dict()})
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_ai_reject_proposal(request: web.Request) -> web.Response:
        res = await _require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        user = res
        proposal_id = request.match_info["proposal_id"]
        try:
            prop = bridge.ai.reject_proposal(proposal_id, user=user)
            return web.json_response({"ok": True, "proposal": prop.to_dict()})
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_ai_list_skills(request: web.Request) -> web.Response:
        res = await _require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        user = res
        is_admin = user.is_admin()
        data = bridge.ai.list_skills(
            user_role=user.role,
            include_disabled=is_admin,
            include_rejected=is_admin,
        )
        return web.json_response(data)

    async def handle_ai_get_skill(request: web.Request) -> web.Response:
        res = await _require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        user = res
        skill_id = request.match_info["skill_id"]
        detail = bridge.ai.get_skill_detail(
            skill_id, user_role=user.role, allow_disabled=user.is_admin()
        )
        if detail is None:
            return web.json_response({"error": f"Skill '{skill_id}' not found"}, status=404)
        return web.json_response({"skill": detail})

    async def handle_ai_toggle_skill(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        skill_id = request.match_info["skill_id"]
        if bridge.ai.skills.get_skill(skill_id, allow_disabled=True) is None:
            return web.json_response({"error": f"Unknown skill '{skill_id}'"}, status=404)
        body, err = await _read_json(request)
        if err is not None or body is None or "enabled" not in body:
            return err or web.json_response({"error": "'enabled' boolean is required"}, status=400)
        want_enabled = bool(body["enabled"])

        def _mutate(raw: dict[str, Any]) -> None:
            ai_sec = raw.setdefault("ai", {})
            disabled = list(ai_sec.get("disabled_skills") or [])
            if want_enabled:
                disabled = [s for s in disabled if s != skill_id]
            elif skill_id not in disabled:
                disabled.append(skill_id)
            ai_sec["disabled_skills"] = disabled

        resp = await _save_and_reload(
            _mutate, request=request, min_role=Role.ADMIN, include_config=False
        )
        if resp.status == 200:
            return web.json_response(
                {"ok": True, "skill_id": skill_id, "enabled": want_enabled}
            )
        return resp

    app.router.add_get(
        "/api/v1/plugins/{plugin_id}/editor-assets/{asset_path:.+}",
        handle_plugin_editor_asset,
    )
    app.router.add_get("/api/v1/updates/status", handle_updates_status)
    app.router.add_post("/api/v1/updates/check", handle_updates_check)
    app.router.add_get("/api/v1/packs", handle_list_packs)
    app.router.add_post("/api/v1/packs/catalog", handle_pack_catalog_fetch)
    app.router.add_post("/api/v1/packs/check-updates", handle_pack_check_updates)
    app.router.add_post("/api/v1/packs/onboarding/dismiss", handle_pack_onboarding_dismiss)
    app.router.add_post("/api/v1/packs/inspect", handle_pack_inspect)
    app.router.add_post("/api/v1/packs/inspect-url", handle_pack_inspect_url)
    app.router.add_post("/api/v1/packs/install", handle_pack_install)
    app.router.add_post("/api/v1/packs/install-url", handle_pack_install_url)
    app.router.add_post("/api/v1/packs/install-batch", handle_pack_install_batch)
    app.router.add_post("/api/v1/packs/{pack_id}/rollback", handle_pack_rollback)
    app.router.add_delete("/api/v1/packs/{pack_id}", handle_pack_uninstall)
    app.router.add_get(
        "/api/v1/packs/{pack_id}/recipes/{recipe_id}",
        handle_pack_get_recipe,
    )
    app.router.add_post(
        "/api/v1/packs/{pack_id}/recipes/{recipe_id}/apply",
        handle_pack_apply_recipe,
    )
    app.router.add_get("/api/v1/setup/pack-context", handle_setup_pack_context)
    app.router.add_post("/api/v1/setup/apply", handle_setup_apply)
    app.router.add_get(
        "/api/v1/packs/{pack_id}/studio-assets/{asset_path:.+}",
        handle_pack_studio_asset,
    )
    app.router.add_get(
        "/api/v1/packs/{pack_id}/companions/{companion_id}/download",
        handle_pack_companion_download,
    )
    app.router.add_post(
        "/api/v1/packs/{pack_id}/companions/{companion_id}/config",
        handle_pack_companion_config,
    )
    # --- Discord App / Bot Interface ---

    def _discord_app_status_payload() -> dict[str, Any]:
        dcfg = bridge.config.interfaces.discord_app
        cfg_dict = dcfg.model_dump(mode="json")
        raw_masked: dict[str, Any] = {}
        if bridge.config_manager is not None:
            try:
                raw_masked = (
                    bridge.config_manager.read_masked()
                    .get("interfaces", {})
                    .get("discord_app", {})
                )
            except Exception:
                raw_masked = {}
        if isinstance(raw_masked, dict) and "bot_token" in raw_masked:
            cfg_dict["bot_token"] = raw_masked["bot_token"]
        elif dcfg.bot_token.strip():
            cfg_dict["bot_token"] = MASK_SENTINEL
        return {
            "config": cfg_dict,
            "has_bot_token": bool(dcfg.bot_token.strip()),
            "interactions_path": "/discord/interactions",
            "routes": sorted(bridge.config.routes.keys()),
            "slash_commands": build_slash_commands(dcfg.command_name),
        }

    async def handle_get_discord_app(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        return web.json_response(_discord_app_status_payload())

    async def handle_put_discord_app(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body, err = await _read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)

        env_updates_raw = body.get("env_updates")
        env_updates: dict[str, str] | None = None
        if isinstance(env_updates_raw, dict):
            env_updates = {
                str(k): str(v) for k, v in env_updates_raw.items() if str(k).strip()
            }

        def _mutate(raw: dict[str, Any]) -> None:
            ifaces = raw.setdefault("interfaces", {})
            existing = ifaces.get("discord_app")
            merged = dict(existing) if isinstance(existing, dict) else {}
            for field_name in (
                "enabled",
                "mode",
                "application_id",
                "public_key",
                "bot_token",
                "api_base_url",
                "guild_ids",
                "admin_role_ids",
                "role_routes",
                "allow_all_routes_for_roles",
                "register_commands_on_start",
                "command_name",
            ):
                if field_name not in body:
                    continue
                val = body[field_name]
                if field_name == "bot_token" and val == MASK_SENTINEL:
                    continue
                if field_name in ("guild_ids", "admin_role_ids"):
                    if not isinstance(val, list):
                        raise ValueError(f"'{field_name}' must be a list of IDs")
                    val = [str(item).strip() for item in val if str(item).strip()]
                elif field_name == "role_routes":
                    if not isinstance(val, dict):
                        raise ValueError("'role_routes' must be a mapping of role ID to route IDs")
                    cleaned_rr: dict[str, list[str]] = {}
                    for rid, rlist in val.items():
                        rid_clean = str(rid).strip()
                        if not rid_clean:
                            continue
                        if not isinstance(rlist, list):
                            raise ValueError(
                                f"role_routes['{rid_clean}'] must be a list of route IDs"
                            )
                        cleaned_rr[rid_clean] = [
                            str(x).strip() for x in rlist if str(x).strip()
                        ]
                    val = cleaned_rr
                elif field_name == "command_name":
                    cmd = str(val).strip().lower()
                    if not cmd:
                        cmd = "edbridge"
                    if len(cmd) > 32 or not all(c.isalnum() or c in ("-", "_") for c in cmd):
                        raise ValueError(
                            "command_name must be 1-32 lowercase letters, digits, '-' or '_'"
                        )
                    val = cmd
                elif field_name in ("application_id", "public_key", "api_base_url"):
                    val = str(val).strip()
                merged[field_name] = val

            test_env = dict(os.environ)
            if env_updates:
                test_env.update(env_updates)
            validated = DiscordAppInterfaceConfig.model_validate(
                expand_env_tree(merged, env=test_env)
            )
            pub = validated.public_key.strip()
            if pub:
                try:
                    if len(bytes.fromhex(pub)) != 32:
                        raise ValueError
                except ValueError as exc:
                    raise ValueError(
                        "public_key must be a 64-character hex Ed25519 public key"
                    ) from exc
            if validated.enabled and validated.mode == "http" and not pub:
                raise ValueError(
                    "public_key is required when Discord App interface is enabled in 'http' mode"
                )
            ifaces["discord_app"] = merged

        resp = await _save_and_reload(
            _mutate,
            request=request,
            min_role=Role.ADMIN,
            env_updates=env_updates,
            include_config=False,
        )
        if resp.status == 200:
            return web.json_response({"ok": True, **_discord_app_status_payload()})
        return resp

    async def handle_register_discord_commands(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        dcfg = bridge.config.interfaces.discord_app
        if not dcfg.application_id.strip() or not dcfg.bot_token.strip():
            return web.json_response(
                {
                    "ok": False,
                    "error": (
                        "application_id and bot_token must be configured before registering "
                        "slash commands"
                    ),
                },
                status=400,
            )
        iface = DiscordAppInterface(dcfg)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            ok, errors = await iface.register_commands_detailed(
                session=session,
                network_policy=bridge.config.effective_network_policy(),
            )
        payload: dict[str, Any] = {
            "ok": ok,
            "command_name": dcfg.command_name,
            "guild_ids": list(dcfg.guild_ids),
            "scope": "guild" if dcfg.guild_ids else "global",
        }
        if not ok:
            payload["errors"] = errors
            payload["error"] = (
                f"Discord slash command registration failed: {'; '.join(errors)}"
                if errors
                else (
                    "Discord rejected slash command registration; check application_id, "
                    "bot_token, and guild_ids"
                )
            )
            return web.json_response(payload, status=502)
        return web.json_response(payload)

    app.router.add_get("/api/v1/ai/status", handle_ai_status)
    app.router.add_put("/api/v1/ai/config", handle_put_ai_config)
    app.router.add_post("/api/v1/ai/check", handle_ai_check)
    app.router.add_post("/api/v1/ai/models", handle_ai_models)
    app.router.add_post("/api/v1/ai/chat", handle_ai_chat)
    app.router.add_get("/api/v1/ai/proposals", handle_ai_list_proposals)
    app.router.add_post("/api/v1/ai/proposals/{proposal_id}/approve", handle_ai_approve_proposal)
    app.router.add_get("/api/v1/ai/skills", handle_ai_list_skills)
    app.router.add_get("/api/v1/ai/skills/{skill_id:.+}", handle_ai_get_skill)
    app.router.add_put("/api/v1/ai/skills/{skill_id:.+}", handle_ai_toggle_skill)
    app.router.add_post("/api/v1/ai/proposals/{proposal_id}/reject", handle_ai_reject_proposal)
    app.router.add_get("/api/v1/interfaces/discord-app", handle_get_discord_app)
    app.router.add_put("/api/v1/interfaces/discord-app", handle_put_discord_app)
    app.router.add_post(
        "/api/v1/interfaces/discord-app/register-commands",
        handle_register_discord_commands,
    )
