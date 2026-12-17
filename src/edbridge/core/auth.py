"""Stdlib-only password hashing (scrypt), signed sessions, and RBAC roles.

Zero third-party native dependencies so PyInstaller Windows bundles stay clean.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from enum import StrEnum
from typing import Any

from pydantic import BaseModel

from edbridge.core.state import StateStore


class Role(StrEnum):
    ADMIN = "admin"
    OPERATOR = "operator"
    COMMANDER = "commander"


_ROLE_RANK = {Role.COMMANDER: 1, Role.OPERATOR: 2, Role.ADMIN: 3}


def role_at_least(actual: Role, required: Role) -> bool:
    return _ROLE_RANK[actual] >= _ROLE_RANK[required]


class User(BaseModel):
    user_id: str
    username: str
    role: Role
    cmdr_name: str | None = None
    target_id: str | None = None
    disabled: bool = False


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
        role: Role = Role.COMMANDER,
        *,
        cmdr_name: str | None = None,
        target_id: str | None = None,
    ) -> User:
        if len(password) < 6:
            raise ValueError("Password must be at least 6 characters")
        uname = username.strip()
        if not uname:
            raise ValueError("Username is required")
        pw_hash = hash_password(password)
        row = await self._state.create_user(
            username=uname,
            password_hash=pw_hash,
            role=role.value,
            cmdr_name=cmdr_name,
            target_id=target_id,
        )
        return User.model_validate(row)

    async def authenticate(self, username: str, password: str) -> User | None:
        row = await self._state.get_user_by_username(username.strip())
        if row is None or row.get("disabled"):
            return None
        if not verify_password(password, str(row["password_hash"])):
            return None
        row_clean = {k: v for k, v in row.items() if k != "password_hash"}
        return User.model_validate(row_clean)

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
        return User.model_validate(row)

    async def revoke_session(self, raw_token: str) -> None:
        if raw_token:
            await self._state.delete_session(hash_session_token(raw_token))

    async def list_users(self) -> list[dict[str, Any]]:
        return await self._state.list_users()

    async def delete_user(self, user_id: str) -> bool:
        return await self._state.delete_user(user_id)
