"""Discord Interactions handler (Ed25519 verification, slash commands, buttons, and role RBAC)."""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING, Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from edbridge.core.config import DiscordAppInterfaceConfig

if TYPE_CHECKING:
    from edbridge.core.app import BridgeApp

logger = logging.getLogger(__name__)

# Discord Interaction Types
INTERACTION_PING = 1
INTERACTION_APPLICATION_COMMAND = 2
INTERACTION_MESSAGE_COMPONENT = 3

# Discord Interaction Callback Types
CALLBACK_PONG = 1
CALLBACK_CHANNEL_MESSAGE = 4
CALLBACK_DEFERRED_CHANNEL_MESSAGE = 5

# Discord Message Flags
FLAG_EPHEMERAL = 1 << 6  # 64


_MAX_INTERACTION_SKEW_SECONDS = 300.0


def verify_discord_signature(
    public_key_hex: str,
    timestamp: str,
    raw_body: bytes,
    signature_hex: str,
    *,
    max_skew_seconds: float | None = _MAX_INTERACTION_SKEW_SECONDS,
    now: float | None = None,
) -> bool:
    """Verify Discord's Ed25519 HTTP interaction signature and timestamp freshness (fail-closed)."""
    pub_clean = (public_key_hex or "").strip()
    sig_clean = (signature_hex or "").strip()
    ts_clean = (timestamp or "").strip()
    if not pub_clean or not sig_clean or not ts_clean:
        return False
    if not re.fullmatch(r"\d{1,12}", ts_clean):
        return False
    if max_skew_seconds is not None:
        try:
            ts_val = int(ts_clean)
        except ValueError:
            return False
        cur_now = time.time() if now is None else float(now)
        if abs(cur_now - ts_val) > max_skew_seconds:
            return False
    try:
        pub_bytes = bytes.fromhex(pub_clean)
        sig_bytes = bytes.fromhex(sig_clean)
        if len(pub_bytes) != 32 or len(sig_bytes) != 64:
            return False
        pub_key = Ed25519PublicKey.from_public_bytes(pub_bytes)
        pub_key.verify(sig_bytes, ts_clean.encode("utf-8") + raw_body)
        return True
    except (ValueError, InvalidSignature):
        return False
    except Exception:
        return False


def build_slash_commands(command_name: str = "edbridge") -> list[dict[str, Any]]:
    """Build the Discord Application Command definitions for ED-Bridge."""
    clean_name = (command_name or "edbridge").strip().lower() or "edbridge"
    return [
        {
            "name": clean_name,
            "type": 1,
            "description": "Inspect status and trigger authorized bridge routes",
            "options": [
                {
                    "type": 1,
                    "name": "status",
                    "description": "Show runtime health, routes, and delivery queue status",
                },
                {
                    "type": 1,
                    "name": "routes",
                    "description": "List configured routes you are authorized to run",
                },
                {
                    "type": 1,
                    "name": "trigger",
                    "description": "Trigger a configured route immediately",
                    "options": [
                        {
                            "type": 3,
                            "name": "route_id",
                            "description": "ID of the route to trigger",
                            "required": True,
                        },
                        {
                            "type": 5,
                            "name": "dry_run",
                            "description": "Preview without sending to external destinations",
                            "required": False,
                        },
                    ],
                },
                {
                    "type": 1,
                    "name": "timers",
                    "description": "List active scheduled timers or fire one by ID",
                    "options": [
                        {
                            "type": 3,
                            "name": "fire_timer_id",
                            "description": "Optional timer ID to fire immediately (admin only)",
                            "required": False,
                        }
                    ],
                },
            ],
        }
    ]


def _ephemeral_text(content: str, *, embed: dict[str, Any] | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {"content": content, "flags": FLAG_EPHEMERAL}
    if embed is not None:
        data["embeds"] = [embed]
    return {"type": CALLBACK_CHANNEL_MESSAGE, "data": data}


def _extract_actor(payload: dict[str, Any]) -> tuple[str, list[str]]:
    """Return (actor_label, discord_role_ids) from a Discord interaction payload."""
    member = payload.get("member")
    roles: list[str] = []
    user_obj: dict[str, Any] = {}
    if isinstance(member, dict):
        raw_roles = member.get("roles")
        if isinstance(raw_roles, list):
            roles = [str(r) for r in raw_roles if str(r).strip()]
        if isinstance(member.get("user"), dict):
            user_obj = member["user"]
    if not user_obj and isinstance(payload.get("user"), dict):
        user_obj = payload["user"]
    username = str(
        user_obj.get("global_name")
        or user_obj.get("username")
        or user_obj.get("id")
        or "unknown"
    )
    user_id = str(user_obj.get("id") or "")
    actor = f"discord:{username}" if not user_id else f"discord:{username}({user_id})"
    return actor, roles


def _extract_subcommand(data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    options = data.get("options")
    if not isinstance(options, list) or not options:
        return "status", {}
    first = options[0]
    if not isinstance(first, dict):
        return "status", {}
    if first.get("type") == 1:
        sub = str(first.get("name") or "status")
        sub_opts = first.get("options") or []
        parsed: dict[str, Any] = {}
        if isinstance(sub_opts, list):
            for opt in sub_opts:
                if isinstance(opt, dict) and "name" in opt:
                    parsed[str(opt["name"])] = opt.get("value")
        return sub, parsed
    parsed = {
        str(opt["name"]): opt.get("value")
        for opt in options
        if isinstance(opt, dict) and "name" in opt
    }
    return str(data.get("name") or "status"), parsed


class DiscordInteractionHandler:
    """Routes Discord slash commands and button clicks into BridgeApp with role-based RBAC."""

    def __init__(
        self, bridge: BridgeApp, config: DiscordAppInterfaceConfig | None = None
    ) -> None:
        self._bridge = bridge
        self._config_override = config
        self._seen_interactions: dict[str, float] = {}

    @property
    def _config(self) -> DiscordAppInterfaceConfig:
        if self._config_override is not None:
            return self._config_override
        return self._bridge.config.interfaces.discord_app

    def is_admin(self, role_ids: list[str]) -> bool:
        admin_set = {str(r) for r in self._config.admin_role_ids if str(r).strip()}
        return bool(admin_set.intersection(role_ids))

    def has_mapped_role(self, role_ids: list[str]) -> bool:
        mapped_set = {str(r) for r in self._config.role_routes if str(r).strip()}
        return bool(mapped_set.intersection(role_ids))

    def is_route_allowed(self, role_ids: list[str], route_id: str) -> bool:
        if self.is_admin(role_ids):
            return True
        if self._config.allow_all_routes_for_roles and self.has_mapped_role(role_ids):
            return True
        for rid in role_ids:
            allowed = self._config.role_routes.get(rid) or []
            if "*" in allowed or route_id in allowed:
                return True
        return False

    def allowed_routes(self, role_ids: list[str]) -> list[str]:
        all_ids = sorted(self._bridge.config.routes.keys())
        if self.is_admin(role_ids) or (
            self._config.allow_all_routes_for_roles and self.has_mapped_role(role_ids)
        ):
            return all_ids
        out: list[str] = []
        for route_id in all_ids:
            if self.is_route_allowed(role_ids, route_id):
                out.append(route_id)
        return out

    def needs_defer(self, payload: dict[str, Any]) -> bool:
        """Return True when an interaction may run slow I/O (>3s Discord ACK window)."""
        itype = int(payload.get("type") or 0)
        if itype == INTERACTION_MESSAGE_COMPONENT:
            return True
        if itype == INTERACTION_APPLICATION_COMMAND:
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            sub, opts = _extract_subcommand(data)
            if sub == "trigger":
                return True
            if sub == "timers" and str(opts.get("fire_timer_id") or "").strip():
                return True
        return False

    def _record_interaction_id(self, interaction_id: str) -> bool:
        """Return False if ``interaction_id`` was already processed within the replay window."""
        if not interaction_id:
            return True
        now = time.time()
        while self._seen_interactions:
            oldest = next(iter(self._seen_interactions))
            if self._seen_interactions[oldest] < now:
                self._seen_interactions.pop(oldest, None)
            else:
                break
        if interaction_id in self._seen_interactions:
            return False
        if len(self._seen_interactions) >= 10_000:
            self._seen_interactions.pop(next(iter(self._seen_interactions)), None)
        self._seen_interactions[interaction_id] = now + (_MAX_INTERACTION_SKEW_SECONDS * 2.0)
        return True

    def _is_guild_allowed(self, payload: dict[str, Any]) -> bool:
        allowed_guilds = {str(g).strip() for g in self._config.guild_ids if str(g).strip()}
        if not allowed_guilds:
            return True
        guild_id = str(payload.get("guild_id") or "").strip()
        return bool(guild_id and guild_id in allowed_guilds)

    def claim_interaction_id(self, payload: dict[str, Any]) -> bool:
        """Atomically record ``payload['id']``; returns False if replayed."""
        interaction_id = str(payload.get("id") or "").strip()
        if not interaction_id:
            return True
        return self._record_interaction_id(interaction_id)

    async def handle(
        self, payload: dict[str, Any], *, already_recorded: bool = False
    ) -> dict[str, Any]:
        """Handle a Discord Interaction object and return the callback JSON payload."""
        itype = int(payload.get("type") or 0)
        if itype == INTERACTION_PING:
            return {"type": CALLBACK_PONG}

        if not already_recorded and not self.claim_interaction_id(payload):
            return _ephemeral_text("Duplicate or replayed Discord interaction ignored.")

        if not self._is_guild_allowed(payload):
            logger.warning(
                "Discord interaction rejected: guild_id '%s' not in configured guild_ids",
                payload.get("guild_id"),
            )
            return _ephemeral_text("Access denied: this Discord server is not authorized.")

        actor, roles = _extract_actor(payload)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}

        if itype == INTERACTION_APPLICATION_COMMAND:
            return await self._handle_command(data, actor, roles)
        if itype == INTERACTION_MESSAGE_COMPONENT:
            return await self._handle_component(data, actor, roles)

        return _ephemeral_text(f"Unsupported interaction type: {itype}")

    async def _handle_command(
        self, data: dict[str, Any], actor: str, roles: list[str]
    ) -> dict[str, Any]:
        sub, opts = _extract_subcommand(data)

        if sub == "status":
            has_rbac = bool(self._config.admin_role_ids or self._config.role_routes)
            if has_rbac and not (self.is_admin(roles) or self.has_mapped_role(roles)):
                return _ephemeral_text(
                    "Access denied: your Discord roles are not authorized to view bridge status."
                )
            st = self._bridge.get_status()
            embed = {
                "title": f"{st.get('name', 'ED-Bridge')} Status",
                "color": 0x3FB950 if st.get("running") else 0xD29922,
                "fields": [
                    {"name": "Version", "value": str(st.get("version", "")), "inline": True},
                    {"name": "Plugins", "value": str(st.get("plugins", 0)), "inline": True},
                    {"name": "Routes", "value": str(st.get("routes", 0)), "inline": True},
                    {"name": "Targets", "value": str(st.get("targets", 0)), "inline": True},
                    {
                        "name": "Pending Retries",
                        "value": str(st.get("pending_retries", 0)),
                        "inline": True,
                    },
                    {
                        "name": "Dead Letters",
                        "value": str(st.get("dead_letters", 0)),
                        "inline": True,
                    },
                ],
            }
            return _ephemeral_text("Bridge runtime status:", embed=embed)

        if sub == "routes":
            permitted = self.allowed_routes(roles)
            if not permitted:
                return _ephemeral_text(
                    "You have no authorized routes configured for your Discord roles."
                )
            lines = [f"- `{rid}` ({self._bridge.config.routes[rid].mode})" for rid in permitted]
            return _ephemeral_text("**Authorized Routes:**\n" + "\n".join(lines[:25]))

        if sub == "trigger":
            route_id = str(opts.get("route_id") or "").strip()
            dry_run = bool(opts.get("dry_run", False))
            if not route_id:
                return _ephemeral_text("Missing required option `route_id`.")
            return await self._execute_trigger(route_id, actor, roles, dry_run=dry_run)

        if sub == "timers":
            fire_id = str(opts.get("fire_timer_id") or "").strip()
            if fire_id:
                return await self._execute_fire_timer(fire_id, actor, roles)
            if not self.is_admin(roles):
                return _ephemeral_text("Listing timers requires an authorized admin Discord role.")
            timers = self._bridge.list_timers()
            if not timers:
                return _ephemeral_text("No active timers are currently registered.")
            lines = [
                f"- `{t.get('timer_id')}` ({t.get('owner_id')}.{t.get('name')})"
                for t in timers[:20]
            ]
            return _ephemeral_text("**Active Timers:**\n" + "\n".join(lines))

        return _ephemeral_text(f"Unknown subcommand `{sub}`.")

    async def _handle_component(
        self, data: dict[str, Any], actor: str, roles: list[str]
    ) -> dict[str, Any]:
        custom_id = str(data.get("custom_id") or "").strip()
        if custom_id.startswith("edb:trigger:"):
            raw_ref = custom_id[len("edb:trigger:") :].strip()
            route_id = (
                raw_ref
                if raw_ref in self._bridge.config.routes
                else re.sub(r"#\d+$", "", raw_ref)
            )
            return await self._execute_trigger(route_id, actor, roles, dry_run=False)
        if custom_id.startswith("edb:timer:"):
            raw_ref = custom_id[len("edb:timer:") :].strip()
            known_timers = {str(t.get("timer_id") or "") for t in self._bridge.list_timers()}
            timer_id = raw_ref if raw_ref in known_timers else re.sub(r"#\d+$", "", raw_ref)
            return await self._execute_fire_timer(timer_id, actor, roles)
        return _ephemeral_text(f"Unrecognized action button `{custom_id}`.")

    async def _execute_trigger(
        self, route_id: str, actor: str, roles: list[str], *, dry_run: bool
    ) -> dict[str, Any]:
        if not self.is_route_allowed(roles, route_id):
            logger.warning(
                "Discord RBAC denied trigger for route '%s' by %s (roles=%s)",
                route_id,
                actor,
                roles,
            )
            return _ephemeral_text(
                f"Access denied: your Discord roles are not authorized to trigger `{route_id}`."
            )
        if route_id not in self._bridge.config.routes:
            return _ephemeral_text(f"Unknown route `{route_id}`.")
        try:
            result = await self._bridge.trigger_route(
                route_id, force=True, dry_run=dry_run, triggered_by=actor
            )
        except Exception as exc:
            return _ephemeral_text(f"Failed triggering route `{route_id}`: {exc}")

        status_color = 0x3FB950 if result.status in ("ok", "dry_run") else 0xD29922
        if result.status == "error":
            status_color = 0xF85149
        summary = (
            f"Route `{route_id}` finished with status **{result.status}** "
            f"({result.messages_out} message(s), {result.duration_ms:.0f} ms)."
        )
        if result.error:
            summary += f"\nError: {result.error}"
        embed = {
            "title": f"Route Triggered: {route_id}" + (" (Dry Run)" if dry_run else ""),
            "description": summary,
            "color": status_color,
        }
        return _ephemeral_text("", embed=embed)

    async def _execute_fire_timer(
        self, timer_id: str, actor: str, roles: list[str]
    ) -> dict[str, Any]:
        if not self.is_admin(roles):
            logger.warning(
                "Discord RBAC denied timer fire for '%s' by %s (roles=%s)",
                timer_id,
                actor,
                roles,
            )
            return _ephemeral_text(
                "Access denied: firing timers requires an authorized admin Discord role."
            )
        fired = await self._bridge.fire_timer(timer_id)
        if not fired:
            return _ephemeral_text(f"Timer `{timer_id}` not found or already inactive.")
        return _ephemeral_text(f"Fired timer `{timer_id}` (requested by {actor}).")
