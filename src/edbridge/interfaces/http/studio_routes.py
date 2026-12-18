"""Studio & Admin REST routes (auth, setup, schemas, config CRUD, templates, preview)."""

from __future__ import annotations

from typing import Any

from aiohttp import web

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role, User, generate_token, role_at_least
from edbridge.core.events import InternalEvent
from edbridge.core.templates import ReportTemplate, preview_template
from edbridge.interfaces.http.auth import check_control_auth

SESSION_COOKIE = "edbridge_session"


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

    async def _require(request: web.Request, role: Role = Role.OPERATOR) -> User | web.Response:
        user = await resolve_request_user(request, bridge, api_token)
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        if not role_at_least(user.role, role):
            return web.json_response({"error": "Forbidden"}, status=403)
        return user

    async def _save_and_reload(
        mutate: Any, *, env_updates: dict[str, str] | None = None
    ) -> web.Response:
        if bridge.config_manager is None:
            return web.json_response(
                {"error": "Config persistence is unavailable (no config_path)"}, status=501
            )
        raw = bridge.config_manager.read_raw()
        try:
            mutate(raw)
            new_cfg = bridge.config_manager.save_raw(raw, env_updates=env_updates)
            await bridge.reload(new_cfg)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": True, "config": bridge.config_manager.read_masked()})

    # --- Auth & Setup ---

    async def handle_auth_status(request: web.Request) -> web.Response:
        user = await resolve_request_user(request, bridge, api_token)
        return web.json_response(
            {
                "auth_mode": bridge.config.interfaces.http.auth_mode,
                "needs_setup": await bridge.needs_setup(),
                "has_admin": await bridge.auth.has_any_admin(),
                "authenticated": user is not None,
                "user": user.model_dump(mode="json") if user else None,
            }
        )

    async def handle_setup(request: web.Request) -> web.Response:
        if await bridge.auth.has_any_admin():
            return web.json_response({"error": "Admin already configured"}, status=409)
        body = await request.json()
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
            raw = bridge.config_manager.read_raw()
            raw.setdefault("interfaces", {}).setdefault("http", {})["auth_mode"] = auth_mode
            if body.get("rc_api_key"):
                env_updates["RAVEN_COLONIAL_API_KEY"] = str(body["rc_api_key"]).strip()
            if body.get("discord_webhook"):
                env_updates["DISCORD_WEBHOOK_URL"] = str(body["discord_webhook"]).strip()
                raw.setdefault("destinations", {})["discord_main"] = {
                    "plugin": "discord.webhook",
                    "enabled": True,
                    "settings": {"webhook_url": "${DISCORD_WEBHOOK_URL}", "username": "ED-Bridge"},
                }
            if body.get("cmdr_name"):
                env_updates["ED_CMDR_NAME"] = str(body["cmdr_name"]).strip()
                env_updates["EDBRIDGE_INGEST_TOKEN"] = ingest_token
                raw.setdefault("targets", {})["my_edmc"] = {
                    "plugin": "elite_dangerous.edmc",
                    "enabled": True,
                    "settings": {
                        "cmdr": "${ED_CMDR_NAME}",
                        "ingest_token": "${EDBRIDGE_INGEST_TOKEN}",
                        "events": [
                            "ColonisationContribution",
                            "ColonisationConstructionDepot",
                            "Docked",
                            "FSDJump",
                        ],
                    },
                }
                raw.setdefault("targets", {})["my_builds"] = {
                    "plugin": "raven_colonial.cmdr",
                    "enabled": True,
                    "settings": {"cmdr": "${ED_CMDR_NAME}"},
                }
            try:
                new_cfg = bridge.config_manager.save_raw(raw, env_updates=env_updates)
                await bridge.reload(new_cfg)
            except Exception as exc:
                return web.json_response({"error": str(exc)}, status=400)

        resp = web.json_response(
            {
                "ok": True,
                "ingest_token": ingest_token,
                "user": user_obj.model_dump(mode="json") if user_obj else None,
            }
        )
        if session_token:
            resp.set_cookie(SESSION_COOKIE, session_token, httponly=True, samesite="Lax", path="/")
        return resp

    async def handle_login(request: web.Request) -> web.Response:
        body = await request.json()
        user = await bridge.auth.authenticate(
            str(body.get("username", "")), str(body.get("password", ""))
        )
        if user is None:
            return web.json_response({"error": "Invalid credentials"}, status=401)
        tok = await bridge.auth.create_session(user.user_id)
        resp = web.json_response({"ok": True, "user": user.model_dump(mode="json")})
        resp.set_cookie(SESSION_COOKIE, tok, httponly=True, samesite="Lax", path="/")
        return resp

    async def handle_logout(request: web.Request) -> web.Response:
        tok = request.cookies.get(SESSION_COOKIE, "")
        await bridge.auth.revoke_session(tok)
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
            user = await bridge.auth.create_user(
                str(body["username"]),
                str(body["password"]),
                role=Role(str(body.get("role", "commander"))),
                cmdr_name=body.get("cmdr_name"),
                target_id=body.get("target_id"),
            )
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"user": user.model_dump(mode="json")}, status=201)

    async def handle_delete_user(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        ok = await bridge.auth.delete_user(request.match_info["user_id"])
        return web.json_response({"deleted": ok}, status=200 if ok else 404)

    # --- Schemas, Samples & Entities ---

    async def handle_schemas(request: web.Request) -> web.Response:
        res = await _require(request, Role.COMMANDER)
        if isinstance(res, web.Response):
            return res
        return web.json_response(bridge.get_schema_catalog())

    async def handle_samples(request: web.Request) -> web.Response:
        res = await _require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        ev_type = request.query.get("event_type")
        return web.json_response({"samples": bridge.get_event_samples(ev_type)})

    async def handle_entities(request: web.Request) -> web.Response:
        res = await _require(request, Role.COMMANDER)
        if isinstance(res, web.Response):
            return res
        etype = request.query.get("entity_type")
        return web.json_response({"entities": await bridge.state.list_entity_states(etype)})

    async def handle_gen_token(request: web.Request) -> web.Response:
        res = await _require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        return web.json_response({"token": generate_token()})

    async def handle_poll_target(request: web.Request) -> web.Response:
        """On-demand poll of a registered target returning its live events (no Discord post)."""
        res = await _require(request, Role.COMMANDER)
        if isinstance(res, web.Response):
            return res
        tid = request.match_info["target_id"]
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
        res = await _require(request, Role.COMMANDER)
        if isinstance(res, web.Response):
            return res
        pid = request.match_info["plugin_id"]
        action = request.match_info["action"]
        plugin = bridge.registry.plugins.get(pid)
        if plugin is None:
            return web.json_response({"error": f"Unknown plugin '{pid}'"}, status=404)
        body = await request.json() if request.can_read_body else {}
        try:
            out = await plugin.handle_action(action, body if isinstance(body, dict) else {})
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

        return await _save_and_reload(_replace, env_updates=env_updates)

    async def handle_list_templates(request: web.Request) -> web.Response:
        res = await _require(request, Role.COMMANDER)
        if isinstance(res, web.Response):
            return res
        return web.json_response(
            {"templates": {k: v.model_dump(mode="json") for k, v in bridge.templates.items()}}
        )

    async def handle_put_template(request: web.Request) -> web.Response:
        res = await _require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        tid = request.match_info["template_id"]
        body = await request.json()
        try:
            tpl = ReportTemplate.model_validate({**body, "template_id": tid})
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return await _save_and_reload(
            lambda raw: raw.setdefault("templates", {}).__setitem__(
                tid, tpl.model_dump(mode="json")
            )
        )

    async def handle_delete_template(request: web.Request) -> web.Response:
        res = await _require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        tid = request.match_info["template_id"]
        return await _save_and_reload(lambda raw: raw.setdefault("templates", {}).pop(tid, None))

    async def handle_preview_template(request: web.Request) -> web.Response:
        res = await _require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        body = await request.json()
        try:
            tpl = ReportTemplate.model_validate(
                {**body["template"], "template_id": body["template"].get("template_id", "preview")}
            )
            raw_events = body.get("events", [])
            events = [InternalEvent.model_validate(e) for e in raw_events]
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(preview_template(tpl, events))

    async def handle_enrich_event(request: web.Request) -> web.Response:
        """Run selected registered ContextProviders sequentially on a preview event."""
        res = await _require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        body = await request.json()
        try:
            current = InternalEvent.model_validate(body["event"])
        except Exception as exc:
            return web.json_response({"error": f"Invalid event: {exc}"}, status=400)
        enricher_ids = body.get("enrichers") or []
        if not isinstance(enricher_ids, list):
            return web.json_response({"error": "enrichers must be a list"}, status=400)

        results: dict[str, dict[str, Any]] = {}
        for pid in enricher_ids:
            name = str(pid)
            provider = bridge.registry.providers.get(name)
            if provider is None:
                results[name] = {"ok": False, "error": f"Unknown enricher '{name}'"}
                continue
            try:
                current = await provider.enrich(current)
                results[name] = {"ok": True}
            except Exception as exc:
                results[name] = {"ok": False, "error": str(exc)}

        return web.json_response({"event": current.model_dump(mode="json"), "results": results})

    async def handle_put_section(request: web.Request) -> web.Response:
        section = request.match_info["section"]
        if section not in ("targets", "destinations", "routes", "plugins"):
            return web.json_response({"error": "Invalid section"}, status=404)
        min_role = Role.OPERATOR if section == "routes" else Role.ADMIN
        res = await _require(request, min_role)
        if isinstance(res, web.Response):
            return res
        item_id = request.match_info["item_id"]
        body = await request.json()
        env_updates = body.pop("_env", None) if isinstance(body, dict) else None
        return await _save_and_reload(
            lambda raw: raw.setdefault(section, {}).__setitem__(item_id, body),
            env_updates=env_updates,
        )

    async def handle_delete_section(request: web.Request) -> web.Response:
        section = request.match_info["section"]
        if section not in ("targets", "destinations", "routes"):
            return web.json_response({"error": "Invalid section"}, status=404)
        min_role = Role.OPERATOR if section == "routes" else Role.ADMIN
        res = await _require(request, min_role)
        if isinstance(res, web.Response):
            return res
        item_id = request.match_info["item_id"]
        return await _save_and_reload(lambda raw: raw.setdefault(section, {}).pop(item_id, None))

    app.router.add_get("/api/v1/auth/status", handle_auth_status)
    app.router.add_post("/api/v1/auth/setup", handle_setup)
    app.router.add_post("/api/v1/auth/login", handle_login)
    app.router.add_post("/api/v1/auth/logout", handle_logout)
    app.router.add_get("/api/v1/users", handle_list_users)
    app.router.add_post("/api/v1/users", handle_create_user)
    app.router.add_delete("/api/v1/users/{user_id}", handle_delete_user)
    app.router.add_get("/api/v1/schemas", handle_schemas)
    app.router.add_get("/api/v1/samples", handle_samples)
    app.router.add_get("/api/v1/entities", handle_entities)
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
    app.router.add_put("/api/v1/config/{section}/{item_id}", handle_put_section)
    app.router.add_delete("/api/v1/config/{section}/{item_id}", handle_delete_section)
