"""Security policy, trusted publisher keys, diagnostics, and backup REST routes."""

from __future__ import annotations

import asyncio
import ipaddress
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aiohttp import web

from edbridge.core.app import BridgeApp
from edbridge.core.audit import validate_http_audit_log_path
from edbridge.core.auth import Role, User
from edbridge.core.backup import build_diagnostics_bundle, create_backup_bytes
from edbridge.core.config import OutboundNetworkPolicy
from edbridge.core.config_manager import MASK_SENTINEL
from edbridge.core.security import (
    OFFICIAL_PUBLISHER_KEY_ID,
    OFFICIAL_PUBLISHER_NAME,
    OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM,
    compute_public_key_id,
    get_official_publisher_key_info,
)
from edbridge.core.security_profiles import (
    apply_security_profile_to_raw,
    detect_security_profile,
    get_security_profile,
    list_security_profiles,
)

RequireRoleFn = Callable[[web.Request, Role], Awaitable[User | web.Response]]
ReadJsonFn = Callable[[web.Request], Awaitable[tuple[dict[str, Any] | None, web.Response | None]]]
SaveAndReloadFn = Callable[..., Awaitable[web.Response]]


def register_security_routes(
    app: web.Application,
    bridge: BridgeApp,
    *,
    config_lock: asyncio.Lock,
    require: RequireRoleFn,
    read_json: ReadJsonFn,
    save_and_reload: SaveAndReloadFn,
) -> None:
    """Register security settings, publisher key pinning, diagnostics, and backup routes."""

    async def handle_get_security(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        cfg = bridge.config
        trusted_pubs = await bridge.state.list_trusted_publishers()
        trusted_ids = {str(p.get("key_id") or "") for p in trusted_pubs}
        profile_info = list_security_profiles(cfg)
        return web.json_response(
            {
                "auth_mode": cfg.interfaces.http.auth_mode,
                "require_tls_for_remote_ingest": cfg.interfaces.http.require_tls_for_remote_ingest,
                "trusted_proxies": list(cfg.interfaces.http.trusted_proxies),
                "plugin_trust_mode": cfg.app.plugin_trust_mode,
                "require_signed_bus": cfg.app.require_signed_bus,
                "security_audit_log_path": cfg.app.security_audit_log_path,
                "metrics_enabled": cfg.interfaces.http.metrics_enabled,
                "metrics_token_configured": bool(
                    (cfg.interfaces.http.metrics_token or "").strip()
                ),
                "trusted_proxy_auth_enabled": cfg.interfaces.http.trusted_proxy_auth_enabled,
                "trusted_proxy_user_header": cfg.interfaces.http.trusted_proxy_user_header,
                "trusted_proxy_groups_header": cfg.interfaces.http.trusted_proxy_groups_header,
                "trusted_proxy_admin_groups": list(
                    cfg.interfaces.http.trusted_proxy_admin_groups
                ),
                "trusted_proxy_operator_groups": list(
                    cfg.interfaces.http.trusted_proxy_operator_groups
                ),
                "trusted_proxy_default_role": cfg.interfaces.http.trusted_proxy_default_role,
                "security_profile": profile_info,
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
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body, err = await read_json(request)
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
                if not isinstance(body["require_signed_bus"], bool):
                    raise ValueError("require_signed_bus must be a JSON boolean")
                app_sec["require_signed_bus"] = body["require_signed_bus"]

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
                if not isinstance(body["delivery_retry_enabled"], bool):
                    raise ValueError("delivery_retry_enabled must be a JSON boolean")
                app_sec["delivery_retry_enabled"] = body["delivery_retry_enabled"]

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
                if not isinstance(body["update_check_enabled"], bool):
                    raise ValueError("update_check_enabled must be a JSON boolean")
                app_sec["update_check_enabled"] = body["update_check_enabled"]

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
                if not isinstance(body["require_tls_for_remote_ingest"], bool):
                    raise ValueError("require_tls_for_remote_ingest must be a JSON boolean")
                http_sec["require_tls_for_remote_ingest"] = body["require_tls_for_remote_ingest"]

            if "security_audit_log_path" in body:
                raw_audit = body["security_audit_log_path"]
                if not isinstance(raw_audit, str):
                    raise ValueError("security_audit_log_path must be a string")
                base_dir = (
                    bridge.config_path.parent
                    if bridge.config_path is not None
                    else Path.cwd()
                )
                app_sec["security_audit_log_path"] = validate_http_audit_log_path(
                    raw_audit, base_dir
                )

            if "metrics_enabled" in body:
                if not isinstance(body["metrics_enabled"], bool):
                    raise ValueError("metrics_enabled must be a JSON boolean")
                http_sec["metrics_enabled"] = body["metrics_enabled"]

            clear_mtok = body.get("clear_metrics_token", False)
            if not isinstance(clear_mtok, bool):
                raise ValueError("clear_metrics_token must be a JSON boolean")
            if clear_mtok:
                http_sec["metrics_token"] = ""
            elif "metrics_token" in body:
                raw_mtok = body["metrics_token"]
                if not isinstance(raw_mtok, str):
                    raise ValueError("metrics_token must be a string")
                cleaned_mtok = raw_mtok.strip()
                if cleaned_mtok and cleaned_mtok != MASK_SENTINEL:
                    http_sec["metrics_token"] = cleaned_mtok

            if "trusted_proxy_auth_enabled" in body:
                if not isinstance(body["trusted_proxy_auth_enabled"], bool):
                    raise ValueError("trusted_proxy_auth_enabled must be a JSON boolean")
                http_sec["trusted_proxy_auth_enabled"] = body["trusted_proxy_auth_enabled"]

            for hdr_field in ("trusted_proxy_user_header", "trusted_proxy_groups_header"):
                if hdr_field in body:
                    raw_hdr = body[hdr_field]
                    if not isinstance(raw_hdr, str) or not raw_hdr.strip():
                        raise ValueError(f"{hdr_field} must be a non-empty HTTP header name")
                    http_sec[hdr_field] = raw_hdr.strip()

            for grp_field in ("trusted_proxy_admin_groups", "trusted_proxy_operator_groups"):
                if grp_field in body:
                    raw_grps = body[grp_field]
                    if not isinstance(raw_grps, list):
                        raise ValueError(f"{grp_field} must be a list of group names")
                    http_sec[grp_field] = [str(g).strip() for g in raw_grps if str(g).strip()]

            if "trusted_proxy_default_role" in body:
                role_val = str(body["trusted_proxy_default_role"]).strip().lower()
                if role_val not in ("none", "member", "operator"):
                    raise ValueError(
                        "trusted_proxy_default_role must be one of: none, member, operator"
                    )
                http_sec["trusted_proxy_default_role"] = role_val

        resp = await save_and_reload(
            _mutate, request=request, min_role=Role.ADMIN, include_config=False
        )
        if resp.status < 400:
            from edbridge.interfaces.http.studio_routes import resolve_client_ip

            bridge.audit.record(
                "security.policy_updated",
                actor=res.username,
                role=res.role.value,
                remote_ip=resolve_client_ip(
                    request, bridge.config.interfaces.http.trusted_proxies
                ),
                detail={"keys": sorted(str(k) for k in body)},
            )
        return resp

    async def handle_apply_security_profile(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body, err = await read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        profile_id = str(body.get("profile") or "").strip().lower()
        raw_keep = body.get("keep_auth_mode", False)
        if not isinstance(raw_keep, bool):
            return web.json_response(
                {"error": "'keep_auth_mode' must be a JSON boolean"}, status=400
            )
        keep_auth_mode = raw_keep
        try:
            spec = get_security_profile(profile_id)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        if (
            not keep_auth_mode
            and spec.auth_mode == "remote"
            and bridge.config.interfaces.http.auth_mode != "remote"
            and not bridge.config.has_configured_proxy_sso_admin()
            and not await bridge.auth.has_any_admin()
        ):
            return web.json_response(
                {
                    "error": (
                        f"Cannot switch to '{spec.profile_id}' (remote auth) before creating "
                        "an admin user. Create an admin account first or enable "
                        "'Keep current auth mode'."
                    )
                },
                status=400,
            )

        def _mutate_profile(raw: dict[str, Any]) -> None:
            apply_security_profile_to_raw(raw, spec.profile_id, keep_auth_mode=keep_auth_mode)
            final_audit = str((raw.get("app") or {}).get("security_audit_log_path") or "").strip()
            if final_audit:
                base_dir = (
                    bridge.config_path.parent
                    if bridge.config_path is not None
                    else Path.cwd()
                )
                raw.setdefault("app", {})["security_audit_log_path"] = (
                    validate_http_audit_log_path(final_audit, base_dir)
                )

        resp = await save_and_reload(
            _mutate_profile, request=request, min_role=Role.ADMIN, include_config=False
        )
        if resp.status >= 400:
            return resp
        from edbridge.interfaces.http.studio_routes import resolve_client_ip

        bridge.audit.record(
            "security.profile_applied",
            actor=res.username,
            role=res.role.value,
            remote_ip=resolve_client_ip(request, bridge.config.interfaces.http.trusted_proxies),
            target=spec.profile_id,
            detail={"keep_auth_mode": keep_auth_mode},
        )
        return web.json_response(
            {
                "ok": True,
                "applied_profile": spec.profile_id,
                "active_profile": detect_security_profile(bridge.config),
                "reloaded": True,
            }
        )

    async def handle_add_trusted_key(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body, err = await read_json(request)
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
        from edbridge.interfaces.http.studio_routes import resolve_client_ip

        bridge.audit.record(
            "security.key_trusted",
            actor=res.username,
            role=res.role.value,
            remote_ip=resolve_client_ip(request, bridge.config.interfaces.http.trusted_proxies),
            target=key_id,
            detail={"publisher": publisher},
        )
        return web.json_response(
            {"ok": True, "key_id": key_id, "publisher": publisher, "reloaded": True},
            status=201,
        )

    async def handle_trust_official_key(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        async with config_lock:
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
                from edbridge.interfaces.http.studio_routes import resolve_client_ip

                bridge.audit.record(
                    "security.key_trusted",
                    actor=res.username,
                    role=res.role.value,
                    remote_ip=resolve_client_ip(
                        request, bridge.config.interfaces.http.trusted_proxies
                    ),
                    target=OFFICIAL_PUBLISHER_KEY_ID,
                    detail={"publisher": OFFICIAL_PUBLISHER_NAME, "official": True},
                )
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
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        key_id = request.match_info["key_id"]
        deleted = await bridge.state.delete_trusted_publisher(key_id)
        if not deleted:
            return web.json_response({"error": f"Unknown key_id '{key_id}'"}, status=404)
        await bridge.reload(bridge.config)
        from edbridge.interfaces.http.studio_routes import resolve_client_ip

        bridge.audit.record(
            "security.key_revoked",
            actor=res.username,
            role=res.role.value,
            remote_ip=resolve_client_ip(request, bridge.config.interfaces.http.trusted_proxies),
            target=key_id,
        )
        return web.json_response({"ok": True, "deleted": key_id, "reloaded": True})

    async def handle_diagnostics_bundle(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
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
        res = await require(request, Role.ADMIN)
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

    app.router.add_get("/api/v1/security", handle_get_security)
    app.router.add_put("/api/v1/security", handle_put_security)
    app.router.add_post("/api/v1/security/profile", handle_apply_security_profile)
    app.router.add_post("/api/v1/security/trusted-keys", handle_add_trusted_key)
    app.router.add_post("/api/v1/security/trust-official-key", handle_trust_official_key)
    app.router.add_delete("/api/v1/security/trusted-keys/{key_id}", handle_delete_trusted_key)
    app.router.add_get("/api/v1/diagnostics/bundle", handle_diagnostics_bundle)
    app.router.add_post("/api/v1/backup/export", handle_backup_export)
