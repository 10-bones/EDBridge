"""Authentication, first-run setup, user, and campaign membership REST routes."""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role, User, generate_token, parse_role
from edbridge.core.state import _run_cleanup_shielded
from edbridge.interfaces.http.auth import check_control_auth

ResolveUserFn = Callable[[web.Request], Awaitable[User | None]]
RequireRoleFn = Callable[[web.Request, Role], Awaitable[User | web.Response]]
ReadJsonFn = Callable[[web.Request], Awaitable[tuple[dict[str, Any] | None, web.Response | None]]]
SaveAndReloadFn = Callable[..., Awaitable[web.Response]]


def register_auth_routes(
    app: web.Application,
    bridge: BridgeApp,
    *,
    session_cookie: str,
    setup_lock: asyncio.Lock,
    config_lock: asyncio.Lock,
    proxy_headers: tuple[str, ...],
    resolve_user: ResolveUserFn,
    require: RequireRoleFn,
    read_json: ReadJsonFn,
    save_and_reload: SaveAndReloadFn,
    is_secure_request: Callable[[web.Request], bool],
    is_loopback_remote: Callable[[str], bool],
    session_stream_key: Callable[[str], str],
    effective_token: Callable[[], str],
) -> None:
    """Register auth status, first-run setup, login/logout, users, and RBAC routes."""
    _ = session_cookie

    async def handle_auth_status(request: web.Request) -> web.Response:
        from edbridge.interfaces.http.studio_routes import resolve_request_user_with_source

        user, auth_source = await resolve_request_user_with_source(
            request, bridge, effective_token()
        )
        needs_setup = await bridge.needs_setup()
        payload: dict[str, Any] = {
            "auth_mode": bridge.config.interfaces.http.auth_mode,
            "auth_source": auth_source,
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
        async with setup_lock:
            if await bridge.auth.has_any_admin():
                return web.json_response({"error": "Admin already configured"}, status=409)
            remote_ip = (request.remote or "").strip()
            has_proxy_headers = any(request.headers.get(h, "").strip() for h in proxy_headers)
            # Prevent unauthenticated remote/proxied setup takeover
            if bridge.config.interfaces.http.auth_mode == "local":
                caller = await resolve_user(request)
                if caller is None or not is_loopback_remote(remote_ip) or has_proxy_headers:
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
                eff_tok = effective_token()
                has_api_tok = bool(eff_tok and check_control_auth(request, eff_tok))
                direct_loopback = is_loopback_remote(remote_ip) and not has_proxy_headers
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
            body, err = await read_json(request)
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
                async with config_lock:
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
                    session_cookie,
                    session_token,
                    httponly=True,
                    secure=is_secure_request(request),
                    samesite="Lax",
                    path="/",
                )
            return resp

    async def handle_login(request: web.Request) -> web.Response:
        body, err = await read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        from edbridge.interfaces.http.studio_routes import resolve_client_ip

        client_ip = resolve_client_ip(request, bridge.config.interfaces.http.trusted_proxies)
        attempted_user = str(body.get("username", "")).strip()
        user = await bridge.auth.authenticate(attempted_user, str(body.get("password", "")))
        if user is None:
            bridge.audit.record(
                "auth.login_failed",
                outcome="failure",
                actor=attempted_user,
                remote_ip=client_ip,
            )
            return web.json_response({"error": "Invalid credentials"}, status=401)
        tok = await bridge.auth.create_session(user.user_id)
        bridge.audit.record(
            "auth.login_success",
            actor=user.username,
            role=user.role.value,
            remote_ip=client_ip,
        )
        resp = web.json_response({"ok": True, "user": user.model_dump(mode="json")})
        resp.set_cookie(
            session_cookie,
            tok,
            httponly=True,
            secure=is_secure_request(request),
            samesite="Lax",
            path="/",
        )
        return resp

    async def handle_logout(request: web.Request) -> web.Response:
        tok = request.cookies.get(session_cookie, "")
        caller = await bridge.auth.resolve_session(tok) if tok else None
        await bridge.auth.revoke_session(tok)
        if tok:
            bridge.stream_hub.close_session(session_stream_key(tok))
        if caller is not None:
            from edbridge.interfaces.http.studio_routes import resolve_client_ip

            bridge.audit.record(
                "auth.logout",
                actor=caller.username,
                role=caller.role.value,
                remote_ip=resolve_client_ip(
                    request, bridge.config.interfaces.http.trusted_proxies
                ),
            )
        resp = web.json_response({"ok": True})
        resp.del_cookie(session_cookie, path="/")
        return resp

    async def handle_list_users(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        return web.json_response({"users": await bridge.auth.list_users()})

    async def handle_create_user(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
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
        from edbridge.interfaces.http.studio_routes import resolve_client_ip

        bridge.audit.record(
            "user.created",
            actor=res.username,
            role=res.role.value,
            remote_ip=resolve_client_ip(request, bridge.config.interfaces.http.trusted_proxies),
            target=user.username,
            detail={"created_role": user.role.value},
        )
        return web.json_response({"user": user.model_dump(mode="json")}, status=201)

    async def handle_delete_user(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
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
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        uid = request.match_info["user_id"]
        body, err = await read_json(request)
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
        res = await require(request, Role.ADMIN)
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
        res = await require(request, Role.ADMIN)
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
        res = await require(request, Role.ADMIN)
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
        return await save_and_reload(
            lambda raw: raw.setdefault("interfaces", {})
            .setdefault("http", {})
            .__setitem__("auth_mode", mode),
            request=request,
            min_role=Role.ADMIN,
        )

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
