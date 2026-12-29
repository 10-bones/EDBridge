"""Discord App / Bot Interface configuration and slash-command REST routes."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
from aiohttp import web

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role, User
from edbridge.core.config import DiscordAppInterfaceConfig, expand_env_tree
from edbridge.core.config_manager import MASK_SENTINEL
from edbridge.interfaces.discord_app.interactions import build_slash_commands
from edbridge.interfaces.discord_app.interface import DiscordAppInterface

RequireRoleFn = Callable[[web.Request, Role], Awaitable[User | web.Response]]
ReadJsonFn = Callable[[web.Request], Awaitable[tuple[dict[str, Any] | None, web.Response | None]]]
SaveAndReloadFn = Callable[..., Awaitable[web.Response]]

_DISCORD_APP_FIELDS = (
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
)


def register_discord_app_routes(
    app: web.Application,
    bridge: BridgeApp,
    *,
    require: RequireRoleFn,
    read_json: ReadJsonFn,
    save_and_reload: SaveAndReloadFn,
) -> None:
    """Register Discord App interface status, config, and slash-command registration routes."""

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
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        return web.json_response(_discord_app_status_payload())

    async def handle_put_discord_app(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body, err = await read_json(request)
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
            for field_name in _DISCORD_APP_FIELDS:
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

        resp = await save_and_reload(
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
        res = await require(request, Role.ADMIN)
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

    app.router.add_get("/api/v1/interfaces/discord-app", handle_get_discord_app)
    app.router.add_put("/api/v1/interfaces/discord-app", handle_put_discord_app)
    app.router.add_post(
        "/api/v1/interfaces/discord-app/register-commands",
        handle_register_discord_commands,
    )
