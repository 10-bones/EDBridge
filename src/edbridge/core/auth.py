"""Stdlib-only password hashing (scrypt), signed sessions, and RBAC roles.

Zero third-party native dependencies so PyInstaller Windows bundles stay clean.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, model_validator

from edbridge.core.config import BridgeConfig
from edbridge.core.state import StateStore


class Role(StrEnum):
    ADMIN = "admin"
    OPERATOR = "operator"
    MEMBER = "member"
    # Deprecated backward-compatible alias for legacy databases/configs
    COMMANDER = "commander"


class CampaignPermission(StrEnum):
    """Granular per-campaign capabilities assignable to user accounts."""

    CAMPAIGN_VIEW = "campaign.view"
    CAMPAIGN_MANAGE = "campaign.manage"
    CARD_CREATE = "card.create"
    CARD_EDIT = "card.edit"
    CARD_DELETE = "card.delete"
    CARD_SEND = "card.send"
    ROUTE_MANAGE = "route.manage"
    DATA_POLL = "data.poll"


ALL_CAMPAIGN_PERMISSIONS: list[str] = [p.value for p in CampaignPermission]

PERMISSION_PRESETS: dict[str, list[str]] = {
    "viewer": [CampaignPermission.CAMPAIGN_VIEW.value],
    "author": [
        CampaignPermission.CAMPAIGN_VIEW.value,
        CampaignPermission.CARD_CREATE.value,
        CampaignPermission.CARD_EDIT.value,
        CampaignPermission.DATA_POLL.value,
    ],
    "publisher": [
        CampaignPermission.CAMPAIGN_VIEW.value,
        CampaignPermission.CARD_SEND.value,
    ],
    "editor": [
        CampaignPermission.CAMPAIGN_VIEW.value,
        CampaignPermission.CARD_CREATE.value,
        CampaignPermission.CARD_EDIT.value,
        CampaignPermission.CARD_DELETE.value,
        CampaignPermission.CARD_SEND.value,
        CampaignPermission.ROUTE_MANAGE.value,
        CampaignPermission.DATA_POLL.value,
    ],
    "manager": list(ALL_CAMPAIGN_PERMISSIONS),
}


_ROLE_RANK = {Role.MEMBER: 1, Role.COMMANDER: 1, Role.OPERATOR: 2, Role.ADMIN: 3}


def parse_role(value: str | Role) -> Role:
    """Parse a role string, accepting both neutral ``member`` and legacy aliases."""
    if isinstance(value, Role):
        return value
    cleaned = str(value or "member").strip().lower()
    return Role(cleaned)


def role_at_least(actual: Role, required: Role) -> bool:
    return _ROLE_RANK[actual] >= _ROLE_RANK[required]


class CampaignMembership(BaseModel):
    campaign_id: str
    permissions: list[str] = Field(default_factory=list)
    allowed_targets: list[str] | None = None
    allowed_destinations: list[str] | None = None


class User(BaseModel):
    user_id: str
    username: str
    role: Role
    display_handle: str | None = None
    cmdr_name: str | None = None
    target_id: str | None = None
    disabled: bool = False
    memberships: dict[str, CampaignMembership] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _sync_handle(self) -> User:
        if self.display_handle and not self.cmdr_name:
            self.cmdr_name = self.display_handle
        elif self.cmdr_name and not self.display_handle:
            self.display_handle = self.cmdr_name
        return self

    def is_admin(self) -> bool:
        return self.role == Role.ADMIN


def visible_campaign_ids(user: User, config: BridgeConfig) -> list[str]:
    if user.is_admin():
        return sorted(config.campaigns.keys())
    return sorted(
        cid
        for cid, m in user.memberships.items()
        if cid in config.campaigns and CampaignPermission.CAMPAIGN_VIEW.value in m.permissions
    )


def has_campaign_permission(
    user: User,
    campaign_id: str | None,
    permission: str | CampaignPermission,
) -> bool:
    if user.is_admin():
        return True
    perm = permission.value if isinstance(permission, CampaignPermission) else permission
    if campaign_id is None:
        return False
    m = user.memberships.get(campaign_id)
    return m is not None and perm in m.permissions


def has_any_campaign_permission(user: User, permission: str | CampaignPermission) -> bool:
    if user.is_admin():
        return True
    perm = permission.value if isinstance(permission, CampaignPermission) else permission
    return any(perm in m.permissions for m in user.memberships.values())


def campaigns_for_template(config: BridgeConfig, template_id: str) -> list[str]:
    raw = config.templates.get(template_id)
    found: set[str] = set()
    if isinstance(raw, dict) and raw.get("campaign_id"):
        cid = str(raw["campaign_id"])
        if cid in config.campaigns:
            found.add(cid)
    for cid, camp in config.campaigns.items():
        if template_id in camp.templates:
            found.add(cid)
    return sorted(found)


def campaigns_for_route(config: BridgeConfig, route_id: str) -> list[str]:
    route = config.routes.get(route_id)
    found: set[str] = set()
    if route is not None and route.campaign_id and route.campaign_id in config.campaigns:
        found.add(route.campaign_id)
    for cid, camp in config.campaigns.items():
        if route_id in camp.routes:
            found.add(cid)
    return sorted(found)


def can_access_target_with_permission(
    user: User,
    target_id: str,
    config: BridgeConfig,
    permission: CampaignPermission | str,
    *,
    campaign_ids: list[str] | None = None,
) -> bool:
    """Return True iff one campaign membership grants ``permission`` and covers ``target_id``."""
    if user.is_admin():
        return True
    perm = permission.value if isinstance(permission, CampaignPermission) else permission
    allowed_cids = set(campaign_ids) if campaign_ids is not None else None
    for cid, m in user.memberships.items():
        if allowed_cids is not None and cid not in allowed_cids:
            continue
        camp = config.campaigns.get(cid)
        if camp is None or perm not in m.permissions:
            continue
        if m.allowed_targets is None:
            if target_id in camp.targets:
                return True
        elif target_id in m.allowed_targets and target_id in camp.targets:
            return True
    return False


def can_access_target(user: User, target_id: str, config: BridgeConfig) -> bool:
    return can_access_target_with_permission(
        user, target_id, config, CampaignPermission.CAMPAIGN_VIEW
    )


def can_access_destination_with_permission(
    user: User,
    dest_id: str,
    config: BridgeConfig,
    permission: CampaignPermission | str,
    *,
    campaign_ids: list[str] | None = None,
) -> bool:
    """Return True iff the SAME campaign membership grants ``permission`` and covers ``dest_id``."""
    if user.is_admin():
        return True
    perm = permission.value if isinstance(permission, CampaignPermission) else permission
    allowed_cids = set(campaign_ids) if campaign_ids is not None else None
    for cid, m in user.memberships.items():
        if allowed_cids is not None and cid not in allowed_cids:
            continue
        camp = config.campaigns.get(cid)
        if camp is None or perm not in m.permissions:
            continue
        camp_dests = set(config.resolve_destinations(camp.destinations, camp.destination_groups))
        if m.allowed_destinations is None:
            if dest_id in camp_dests:
                return True
        else:
            # Allow either explicit destination IDs or destination group IDs within the campaign
            expanded = config.resolve_destinations(
                [d for d in m.allowed_destinations if d in config.destinations],
                [g for g in m.allowed_destinations if g in config.destination_groups],
            )
            if (dest_id in expanded or dest_id in m.allowed_destinations) and dest_id in camp_dests:
                return True
    return False


def can_access_destination(user: User, dest_id: str, config: BridgeConfig) -> bool:
    return can_access_destination_with_permission(
        user, dest_id, config, CampaignPermission.CAMPAIGN_VIEW
    )


def allowed_targets_for_user(user: User, config: BridgeConfig) -> set[str]:
    if user.is_admin():
        return set(config.targets.keys())
    return {tid for tid in config.targets if can_access_target(user, tid, config)}


def allowed_destinations_for_user(user: User, config: BridgeConfig) -> set[str]:
    if user.is_admin():
        return set(config.destinations.keys())
    return {did for did in config.destinations if can_access_destination(user, did, config)}


def hash_password(password: str) -> str:
    """Hash a password with random salt using hashlib.scrypt."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash."""
    try:
        scheme, n_s, r_s, p_s, salt_b64, dk_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def generate_token(nbytes: int = 24) -> str:
    """Generate a URL-safe random secret token."""
    return secrets.token_urlsafe(nbytes)


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# Precomputed dummy scrypt hash used to equalize authentication latency for missing/disabled users.
_DUMMY_SCRYPT_HASH = hash_password("edbridge-dummy-timing-guard")


class AuthService:
    """Manages users, scrypt authentication, and opaque hashed browser sessions."""

    def __init__(self, state: StateStore) -> None:
        self._state = state

    async def has_any_admin(self) -> bool:
        return await self._state.count_users(role=Role.ADMIN.value) > 0

    async def create_user(
        self,
        username: str,
        password: str,
        role: Role = Role.MEMBER,
        *,
        display_handle: str | None = None,
        cmdr_name: str | None = None,
        target_id: str | None = None,
    ) -> User:
        if len(password) < 6:
            raise ValueError("Password must be at least 6 characters")
        uname = username.strip()
        if not uname:
            raise ValueError("Username is required")
        pw_hash = await asyncio.to_thread(hash_password, password)
        handle = display_handle if display_handle is not None else cmdr_name
        row = await self._state.create_user(
            username=uname,
            password_hash=pw_hash,
            role=role.value,
            cmdr_name=handle,
            target_id=target_id,
        )
        return User.model_validate(row)

    async def _attach_memberships(self, user: User) -> User:
        rows = await self._state.get_user_memberships(user.user_id)
        user.memberships = {
            r["campaign_id"]: CampaignMembership.model_validate(r) for r in rows
        }
        return user

    async def get_user_by_username(self, username: str) -> User | None:
        user, _disabled = await self.lookup_user_for_sso(username)
        return user

    async def lookup_user_for_sso(self, username: str) -> tuple[User | None, bool]:
        """Case-insensitive lookup returning ``(user, is_disabled)`` for reverse-proxy SSO."""
        clean = username.strip()
        if not clean:
            return None, False
        row = await self._state.get_user_by_username_ci(clean)
        if row is None:
            return None, False
        if row.get("disabled"):
            return None, True
        row_clean = {k: v for k, v in row.items() if k != "password_hash"}
        return await self._attach_memberships(User.model_validate(row_clean)), False

    async def authenticate(self, username: str, password: str) -> User | None:
        row = await self._state.get_user_by_username(username.strip())
        if row is None or row.get("disabled"):
            await asyncio.to_thread(verify_password, password, _DUMMY_SCRYPT_HASH)
            return None
        if not await asyncio.to_thread(verify_password, password, str(row["password_hash"])):
            return None
        row_clean = {k: v for k, v in row.items() if k != "password_hash"}
        return await self._attach_memberships(User.model_validate(row_clean))

    async def create_session(self, user_id: str, ttl_seconds: int = 7 * 86400) -> str:
        raw_token = generate_token(32)
        await self._state.create_session(hash_session_token(raw_token), user_id, ttl_seconds)
        return raw_token

    async def resolve_session(self, raw_token: str) -> User | None:
        if not raw_token:
            return None
        row = await self._state.get_user_by_session(hash_session_token(raw_token))
        if row is None or row.get("disabled"):
            return None
        return await self._attach_memberships(User.model_validate(row))

    async def revoke_session(self, raw_token: str) -> None:
        if raw_token:
            await self._state.delete_session(hash_session_token(raw_token))

    async def list_users(self) -> list[dict[str, Any]]:
        users = await self._state.list_users()
        all_m = await self._state.list_all_memberships()
        by_user: dict[str, dict[str, Any]] = {}
        for m in all_m:
            by_user.setdefault(m["user_id"], {})[m["campaign_id"]] = {
                "campaign_id": m["campaign_id"],
                "permissions": m["permissions"],
                "allowed_targets": m["allowed_targets"],
                "allowed_destinations": m["allowed_destinations"],
            }
        for u in users:
            u["memberships"] = by_user.get(u["user_id"], {})
            if u.get("cmdr_name") and not u.get("display_handle"):
                u["display_handle"] = u["cmdr_name"]
        return users

    async def update_user(
        self,
        user_id: str,
        *,
        role: Role | None = None,
        disabled: bool | None = None,
        display_handle: str | None = None,
        cmdr_name: str | None = None,
        password: str | None = None,
    ) -> bool:
        pw_hash = None
        if password is not None:
            if len(password) < 6:
                raise ValueError("Password must be at least 6 characters")
            pw_hash = await asyncio.to_thread(hash_password, password)
        handle = display_handle if display_handle is not None else cmdr_name
        updated = await self._state.update_user(
            user_id,
            role=role.value if role is not None else None,
            disabled=disabled,
            cmdr_name=handle,
            password_hash=pw_hash,
        )
        if updated and (password is not None or role is not None or disabled is True):
            await self._state.delete_user_sessions(user_id)
        return updated

    async def set_campaign_membership(
        self,
        user_id: str,
        campaign_id: str,
        *,
        permissions: list[str],
        allowed_targets: list[str] | None = None,
        allowed_destinations: list[str] | None = None,
    ) -> None:
        invalid = [p for p in permissions if p not in ALL_CAMPAIGN_PERMISSIONS]
        if invalid:
            raise ValueError(f"Unknown permissions: {', '.join(invalid)}")
        await self._state.set_campaign_membership(
            user_id,
            campaign_id,
            permissions=permissions,
            allowed_targets=allowed_targets,
            allowed_destinations=allowed_destinations,
        )

    async def delete_campaign_membership(self, user_id: str, campaign_id: str) -> bool:
        return await self._state.delete_campaign_membership(user_id, campaign_id)

    async def delete_user(self, user_id: str) -> bool:
        return await self._state.delete_user(user_id)


def is_loopback_bind_host(host: str) -> bool:
    """Return True if *host* refers exclusively to a loopback interface."""
    clean = (host or "").strip().lower().strip("[]")
    if clean in {"127.0.0.1", "::1", "localhost"}:
        return True
    try:
        addr = ipaddress.ip_address(clean)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return addr.is_loopback
    except ValueError:
        return False


def validate_http_deployment_security(
    *,
    host: str,
    auth_mode: str,
    api_token: str = "",
    has_admin: bool = False,
    setup_token_configured: bool = False,
    proxy_sso_admin_configured: bool = False,
) -> None:
    """Fail closed when HTTP bind address, auth mode, and bootstrap credentials are inconsistent."""
    if is_loopback_bind_host(host):
        return
    eff_token = (api_token or "").strip()
    if auth_mode == "local" and not eff_token:
        raise RuntimeError(
            f"Refusing to bind unauthenticated 'local' auth_mode on non-loopback host '{host}'. "
            "Bind to '127.0.0.1', configure a non-empty EDBRIDGE_API_TOKEN / api_token, "
            "or set interfaces.http.auth_mode to 'remote'."
        )
    if (
        auth_mode == "remote"
        and not has_admin
        and not eff_token
        and not setup_token_configured
        and not proxy_sso_admin_configured
    ):
        raise RuntimeError(
            f"Refusing to start uninitialized 'remote' auth_mode on non-loopback host '{host}' "
            "without bootstrap credentials. Set EDBRIDGE_SETUP_TOKEN (or EDBRIDGE_API_TOKEN) "
            "in your environment/.env for initial admin onboarding."
        )


def can_view_run_history_row(
    user: User, row: dict[str, Any], config: BridgeConfig
) -> bool:
    """Return True if *user* is permitted to view *row* from ``run_history``."""
    if user.is_admin():
        return True
    recorded_cid = row.get("campaign_id")
    if not isinstance(recorded_cid, str) or not recorded_cid:
        return False
    if recorded_cid not in set(visible_campaign_ids(user, config)):
        return False
    raw_targets = row.get("targets_json")
    if not isinstance(raw_targets, str):
        return False
    try:
        parsed_targets = json.loads(raw_targets)
    except Exception:
        return False
    if not isinstance(parsed_targets, list) or not all(
        isinstance(t, str) for t in parsed_targets
    ):
        return False
    row_targets = [t for t in parsed_targets if t]
    if row_targets:
        return all(
            can_access_target_with_permission(
                user,
                tid,
                config,
                CampaignPermission.CAMPAIGN_VIEW,
                campaign_ids=[recorded_cid],
            )
            for tid in row_targets
        )
    membership = user.memberships.get(recorded_cid)
    if membership is not None and membership.allowed_targets is not None:
        rcfg = config.routes.get(str(row.get("route_id") or ""))
        if rcfg is None:
            return False
        if rcfg.targets or rcfg.poll_targets:
            return all(
                can_access_target_with_permission(
                    user,
                    tid,
                    config,
                    CampaignPermission.CAMPAIGN_VIEW,
                    campaign_ids=[recorded_cid],
                )
                for tid in (*rcfg.targets, *rcfg.poll_targets)
            )
    return True


def can_access_delivery_item(
    user: User,
    item: dict[str, Any],
    config: BridgeConfig,
    permission: CampaignPermission,
) -> bool:
    """Return True if *user* is permitted *permission* on *item* from ``delivery_outbox``."""
    if user.is_admin():
        return True
    recorded_cid = item.get("campaign_id")
    if not isinstance(recorded_cid, str) or not recorded_cid:
        return False
    if recorded_cid not in set(visible_campaign_ids(user, config)):
        return False
    dest_id = str(item.get("destination_id") or "")
    if not can_access_destination_with_permission(
        user, dest_id, config, permission, campaign_ids=[recorded_cid]
    ):
        return False
    ev_targets: set[str] = set()
    for ev in item.get("events") or []:
        if not isinstance(ev, dict):
            continue
        tid = ev.get("target_id")
        if isinstance(tid, str) and tid:
            ev_targets.add(tid)
        ctx = ev.get("context")
        if isinstance(ctx, dict):
            srcs = ctx.get("sources")
            if isinstance(srcs, dict):
                for sk in srcs:
                    if isinstance(sk, str) and sk:
                        ev_targets.add(sk)
        meta = ev.get("metadata")
        if isinstance(meta, dict):
            prov = meta.get("_provenance_targets")
            if isinstance(prov, list):
                for pt in prov:
                    if isinstance(pt, str) and pt:
                        ev_targets.add(pt)
    if ev_targets:
        return all(
            can_access_target_with_permission(
                user, tid, config, permission, campaign_ids=[recorded_cid]
            )
            for tid in ev_targets
        )
    rcfg = config.routes.get(str(item.get("route_id") or ""))
    if rcfg is not None and (rcfg.targets or rcfg.poll_targets):
        return all(
            can_access_target_with_permission(
                user, tid, config, permission, campaign_ids=[recorded_cid]
            )
            for tid in (*rcfg.targets, *rcfg.poll_targets)
        )
    if rcfg is None:
        membership = user.memberships.get(recorded_cid)
        if membership is not None and membership.allowed_targets is not None:
            return False
    return True
