"""Config CRUD, extensions, target analyzer, destination test, and plugin action routes."""

from __future__ import annotations

import asyncio
import contextlib
import mimetypes
import os
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from edbridge.core.app import BridgeApp
from edbridge.core.auth import (
    CampaignPermission,
    Role,
    User,
    allowed_targets_for_user,
    campaigns_for_route,
    can_access_destination,
    can_access_destination_with_permission,
    can_access_target_with_permission,
    generate_token,
    has_campaign_permission,
    role_at_least,
)
from edbridge.core.config import RouteEntryConfig
from edbridge.core.events import OutboundMessage
from edbridge.core.pipeline import _sanitize_error_text
from edbridge.core.state import _run_cleanup_shielded


def register_config_routes(
    app: web.Application,
    bridge: BridgeApp,
    *,
    config_lock: asyncio.Lock,
    max_persist_body_bytes: int,
    max_simulate_body_bytes: int,
    allowed_asset_exts: frozenset[str],
    max_asset_bytes: int,
    resolve_user: Callable[[web.Request], Awaitable[User | None]],
    require: Callable[[web.Request, Role], Awaitable[User | web.Response]],
    read_json: Callable[
        [web.Request], Awaitable[tuple[dict[str, Any] | None, web.Response | None]]
    ],
    read_bounded_json: Callable[..., Awaitable[tuple[dict[str, Any] | None, web.Response | None]]],
    save_and_reload: Callable[..., Awaitable[web.Response]],
    contains_env_interpolation: Callable[..., bool],
    can_access_formatter: Callable[..., bool],
    authorize_destination_groups: Callable[..., bool],
) -> None:
    """Register config CRUD, destination probe/test, extensions, and plugin action routes."""

    async def handle_gen_token(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        return web.json_response({"token": generate_token()})

    async def handle_poll_target(request: web.Request) -> web.Response:
        """On-demand poll of a registered target returning its live events (no post)."""
        user = await require(request, Role.MEMBER)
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
        user = await require(request, Role.MEMBER)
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
            parsed_body, err = await read_json(request)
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
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        if bridge.config_manager is None:
            return web.json_response({"error": "No config_path"}, status=501)
        return web.json_response({"config": bridge.config_manager.read_masked()})

    async def handle_put_config(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body = await request.json()
        new_data = body.get("config", body)
        env_updates = body.get("env") if isinstance(body.get("env"), dict) else None

        def _replace(raw: dict[str, Any]) -> None:
            from pathlib import Path

            from edbridge.core.audit import validate_http_audit_log_path

            new_app = new_data.get("app") if isinstance(new_data, dict) else None
            if isinstance(new_app, dict) and "security_audit_log_path" in new_app:
                raw_audit = new_app.get("security_audit_log_path")
                if raw_audit is not None and not isinstance(raw_audit, str):
                    raise ValueError("security_audit_log_path must be a string")
                next_audit = str(raw_audit or "").strip()
                if next_audit:
                    base_dir = (
                        bridge.config_path.parent
                        if bridge.config_path is not None
                        else Path.cwd()
                    )
                    new_app["security_audit_log_path"] = validate_http_audit_log_path(
                        next_audit, base_dir
                    )
            raw.clear()
            raw.update(new_data)

        return await save_and_reload(
            _replace,
            request=request,
            min_role=Role.ADMIN,
            env_updates=env_updates,
        )

    async def handle_test_destination(request: web.Request) -> web.Response:
        user = await require(request, Role.MEMBER)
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
        user = await require(request, Role.MEMBER)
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
        user = await require(request, min_role)
        if isinstance(user, web.Response):
            return user
        item_id = request.match_info["item_id"]
        max_b = (
            max_persist_body_bytes
            if not user.is_admin()
            else max_simulate_body_bytes
        )
        body, err = await read_bounded_json(request, max_bytes=max_b)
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
                if contains_env_interpolation(item_id) or contains_env_interpolation(body):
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
                if contains_env_interpolation(item_id) or contains_env_interpolation(body):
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
                    if not authorize_destination_groups(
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
                if not can_access_formatter(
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
                if not authorize_destination_groups(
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
                if contains_env_interpolation(dumped):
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

        return await save_and_reload(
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
        user = await require(request, min_role)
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

        return await save_and_reload(
            _mutate,
            request=request,
            min_role=min_role,
            authorize=_authorize_delete_section,
            after_reload=_post_delete_reload if section == "routes" else None,
        )

    # --- Extensions & Target API Analyzer ---

    async def handle_list_extensions(request: web.Request) -> web.Response:
        res = await require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        return web.json_response({"extensions": bridge.list_extensions()})

    async def handle_apply_extension(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        if bridge.config_manager is None:
            return web.json_response(
                {"error": "Config persistence is unavailable (no config_path)"}, status=501
            )
        ext_id = request.match_info["extension_id"]
        if request.can_read_body:
            body, err = await read_json(request)
            if err is not None:
                return err
            assert body is not None
        else:
            body = {}
        async with config_lock:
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
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        if request.can_read_body:
            body, err = await read_json(request)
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

    async def handle_plugin_editor_asset(request: web.Request) -> web.Response:
        user = await resolve_user(request)
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        plugin_id = request.match_info["plugin_id"]
        asset_path = request.match_info["asset_path"]
        resolved = bridge.resolve_plugin_editor_asset(plugin_id, asset_path)
        if resolved is None:
            return web.json_response({"error": "Editor asset not found"}, status=404)
        if resolved.suffix.lower() not in allowed_asset_exts:
            return web.json_response({"error": "Unsupported editor asset file type"}, status=403)
        if resolved.stat().st_size > max_asset_bytes:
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

    app.router.add_post("/api/v1/tokens/generate", handle_gen_token)
    app.router.add_post("/api/v1/targets/{target_id}/poll", handle_poll_target)
    app.router.add_post("/api/v1/plugins/{plugin_id}/actions/{action}", handle_plugin_action)
    app.router.add_get("/api/v1/config", handle_get_config)
    app.router.add_put("/api/v1/config", handle_put_config)
    app.router.add_post("/api/v1/destinations/{destination_id}/test", handle_test_destination)
    app.router.add_post(
        "/api/v1/destinations/{destination_id}/probe-format", handle_probe_destination_format
    )
    app.router.add_put("/api/v1/config/{section}/{item_id}", handle_put_section)
    app.router.add_delete("/api/v1/config/{section}/{item_id}", handle_delete_section)
    app.router.add_get("/api/v1/extensions", handle_list_extensions)
    app.router.add_post("/api/v1/extensions/{extension_id}/apply", handle_apply_extension)
    app.router.add_post("/api/v1/targets/analyze", handle_analyze_target)
    app.router.add_get(
        "/api/v1/plugins/{plugin_id}/editor-assets/{asset_path:.+}",
        handle_plugin_editor_asset,
    )
