"""Atomic config.yaml persistence, secret masking, .env updates, and bootstrap."""

from __future__ import annotations

import copy
import os
import re
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from edbridge.core.config import BridgeConfig, expand_env_tree

if TYPE_CHECKING:
    from edbridge.core.interfaces import BridgePlugin

SECRET_FIELD_NAMES = frozenset(
    {
        "api_key",
        "api_token",
        "ingest_token",
        "metrics_token",
        "webhook_url",
        "webhook_secret",
        "signing_secret",
        "client_secret",
        "private_key",
        "token",
        "bot_token",
        "password",
        "secret",
        "auth_token",
        "smtp_password",
        "app_token",
        "user_key",
        "access_token",
        "app_password",
    }
)
MASK_SENTINEL = "••••••••"
_PURE_ENV_PLACEHOLDER_RE = re.compile(
    r"^\$\{(?:[A-Za-z_][A-Za-z0-9_]*|file:(?:(?!:-|\}).)+)(?::-)?\}$"
)
_URL_USERINFO_RE = re.compile(r"(https?://)([^/@\s]+)@")
_SENSITIVE_HEADER_MARKERS = (
    "authorization",
    "api-key",
    "apikey",
    "token",
    "secret",
    "cookie",
    "password",
    "auth",
    "rcc-key",
    "gotify-key",
)


def is_secret_key(key: str) -> bool:
    return key.lower() in SECRET_FIELD_NAMES


def _is_sensitive_header_name(name: str) -> bool:
    lower = name.strip().lower()
    return any(marker in lower for marker in _SENSITIVE_HEADER_MARKERS)


def _mask_url_credentials(value: str) -> str:
    if "://" in value and "@" in value:
        return _URL_USERINFO_RE.sub(rf"\1{MASK_SENTINEL}@", value)
    return value


def mask_secrets(obj: Any) -> Any:
    """Return a deep copy of a config dict with secret values masked."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if is_secret_key(k) and isinstance(v, str) and v:
                if _PURE_ENV_PLACEHOLDER_RE.fullmatch(v.strip()):
                    out[k] = v  # Keep pure env-var placeholder visible (no inline default secret)
                else:
                    out[k] = MASK_SENTINEL
            elif k.lower() in ("extra_headers", "headers") and isinstance(v, dict):
                masked_hdrs: dict[str, Any] = {}
                for hk, hv in v.items():
                    if _is_sensitive_header_name(str(hk)) and isinstance(hv, str) and hv:
                        if _PURE_ENV_PLACEHOLDER_RE.fullmatch(hv.strip()):
                            masked_hdrs[hk] = hv
                        else:
                            masked_hdrs[hk] = MASK_SENTINEL
                    else:
                        masked_hdrs[hk] = mask_secrets(hv)
                out[k] = masked_hdrs
            elif isinstance(v, str):
                out[k] = _mask_url_credentials(v)
            else:
                out[k] = mask_secrets(v)
        return out
    if isinstance(obj, list):
        return [mask_secrets(i) for i in obj]
    if isinstance(obj, str):
        return _mask_url_credentials(obj)
    return obj


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_env_updates(updates: dict[str, str]) -> dict[str, str]:
    clean: dict[str, str] = {}
    for k, v in updates.items():
        if not isinstance(k, str) or not _ENV_KEY_RE.fullmatch(k.strip()):
            raise ValueError(f"Invalid environment variable name: {k!r}")
        if not isinstance(v, str):
            v = str(v)
        if "\n" in v or "\r" in v:
            raise ValueError(f"Environment variable '{k}' cannot contain newline characters")
        clean[k.strip()] = v
    return clean


def _merge_preserving_masked(incoming: Any, existing: Any) -> Any:
    """Replace MASK_SENTINEL values in incoming data with the existing value."""
    if isinstance(incoming, dict) and isinstance(existing, dict):
        merged: dict[str, Any] = {}
        for k, v in incoming.items():
            if is_secret_key(k) and v == MASK_SENTINEL:
                if k in existing:
                    merged[k] = existing[k]
                else:
                    merged[k] = ""
            elif k.lower() in ("extra_headers", "headers") and isinstance(v, dict):
                prev_hdrs = existing.get(k) if isinstance(existing.get(k), dict) else {}
                hdr_out: dict[str, Any] = {}
                for hk, hv in v.items():
                    if _is_sensitive_header_name(str(hk)) and hv == MASK_SENTINEL:
                        hdr_out[hk] = prev_hdrs.get(hk, "")
                    else:
                        hdr_out[hk] = hv
                merged[k] = hdr_out
            else:
                merged[k] = _merge_preserving_masked(v, existing.get(k))
        return merged
    if isinstance(incoming, list) and isinstance(existing, list):
        return [
            _merge_preserving_masked(item, existing[idx] if idx < len(existing) else None)
            for idx, item in enumerate(incoming)
        ]
    return incoming


def update_env_file(env_path: Path, updates: dict[str, str]) -> None:
    """Update or append KEY=VALUE lines in a .env file atomically, then update os.environ."""
    clean_updates = _validate_env_updates(updates)
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    remaining = dict(clean_updates)
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        key, _, _ = line.partition("=")
        k_clean = key.strip()
        if k_clean in remaining:
            val = remaining.pop(k_clean)
            new_lines.append(f"{k_clean}={val}")
        else:
            new_lines.append(line)

    for k, val in remaining.items():
        new_lines.append(f"{k}={val}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = env_path.with_suffix(".env.tmp")
    tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    tmp.replace(env_path)

    # Mutate process environment ONLY after the .env file replacement succeeded
    for k, val in clean_updates.items():
        os.environ[k] = val


DEFAULT_BOOTSTRAP_CONFIG: dict[str, Any] = {
    "app": {
        "name": "ed-bridge",
        "database_path": "data/edbridge.db",
        "log_level": "INFO",
        "plugins_dir": "plugins",
    },
    "interfaces": {
        "http": {
            "enabled": True,
            "host": "127.0.0.1",
            "port": 8765,
            "ui_enabled": True,
            "api_token": "${EDBRIDGE_API_TOKEN:-}",
            "auth_mode": "${EDBRIDGE_AUTH_MODE:-local}",
        }
    },
    # Plugin entries are contributed by each plugin's ``bootstrap_config()`` hook.
    "plugins": {},
    "targets": {},
    "destinations": {},
    "destination_groups": {},
    "campaigns": {},
    "templates": {},
    "routes": {},
}


def build_bootstrap_config(plugins: Sequence[BridgePlugin] | None = None) -> dict[str, Any]:
    """Assemble a fresh starter config by querying each plugin's ``bootstrap_config()``."""
    cfg = copy.deepcopy(DEFAULT_BOOTSTRAP_CONFIG)
    if plugins:
        for plugin in plugins:
            entry = plugin.bootstrap_config()
            if entry is not None:
                cfg["plugins"][plugin.plugin_id] = copy.deepcopy(entry)
    return cfg


def ensure_default_config(
    config_path: Path, plugins: Sequence[BridgePlugin] | None = None
) -> bool:
    """Create a starter config.yaml if missing. Returns True if created."""
    if config_path.exists():
        return False
    config_path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(build_bootstrap_config(plugins), sort_keys=False)
    config_path.write_text(text, encoding="utf-8")
    return True


class ConfigManager:
    """Reads, masks, validates, and atomically writes config.yaml + .env secrets."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.env_path = config_path.parent / ".env"

    def read_raw(self) -> dict[str, Any]:
        if not self.config_path.exists():
            return copy.deepcopy(DEFAULT_BOOTSTRAP_CONFIG)
        raw = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}

    def read_masked(self) -> dict[str, Any]:
        return mask_secrets(self.read_raw())

    def save_raw(
        self, new_data: dict[str, Any], *, env_updates: dict[str, str] | None = None
    ) -> BridgeConfig:
        """Merge masked secrets, validate proposed env, then write YAML & .env."""
        existing = self.read_raw()
        merged = _merge_preserving_masked(new_data, existing)

        clean_env = _validate_env_updates(env_updates) if env_updates else {}
        preview_env = {**os.environ, **clean_env} if clean_env else None

        # Validate BEFORE mutating YAML, .env, or os.environ so failed saves leave no side effects
        dumped = yaml.safe_dump(merged, sort_keys=False)
        expanded = expand_env_tree(merged, env=preview_env)
        validated = BridgeConfig.model_validate(expanded)

        # Capture prior state before mutating disk so a failed .env write rolls back YAML too
        prev_cfg_bytes = self.config_path.read_bytes() if self.config_path.exists() else None
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        if self.config_path.exists():
            shutil.copy2(self.config_path, self.config_path.with_suffix(".yaml.bak"))
        tmp = self.config_path.with_suffix(".yaml.tmp")
        tmp.write_text(dumped, encoding="utf-8")
        tmp.replace(self.config_path)

        if clean_env:
            try:
                update_env_file(self.env_path, clean_env)
            except Exception:
                # Roll back config.yaml if .env replacement failed so YAML & .env stay consistent
                if prev_cfg_bytes is not None:
                    rollback_tmp = self.config_path.with_suffix(".yaml.tmp")
                    rollback_tmp.write_bytes(prev_cfg_bytes)
                    rollback_tmp.replace(self.config_path)
                elif self.config_path.exists():
                    self.config_path.unlink(missing_ok=True)
                raise
        return validated

    def snapshot(self) -> tuple[bytes | None, bytes | None, dict[str, str]]:
        """Capture config.yaml, .env bytes, and process environment for full rollback."""
        cfg_bytes = self.config_path.read_bytes() if self.config_path.exists() else None
        env_bytes = self.env_path.read_bytes() if self.env_path.exists() else None
        return cfg_bytes, env_bytes, dict(os.environ)

    def restore(
        self,
        snap: tuple[bytes | None, bytes | None]
        | tuple[bytes | None, bytes | None, dict[str, str]],
    ) -> None:
        """Restore previously snapshotted config.yaml, .env bytes, and process environment."""
        cfg_bytes = snap[0]
        env_bytes = snap[1]
        env_snapshot: dict[str, str] | None = snap[2] if len(snap) >= 3 else None

        if cfg_bytes is not None:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".yaml.tmp")
            tmp.write_bytes(cfg_bytes)
            tmp.replace(self.config_path)
        elif self.config_path.exists():
            self.config_path.unlink(missing_ok=True)

        if env_bytes is not None:
            self.env_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_env = self.env_path.with_suffix(".env.tmp")
            tmp_env.write_bytes(env_bytes)
            tmp_env.replace(self.env_path)
        elif self.env_path.exists():
            self.env_path.unlink(missing_ok=True)

        if env_snapshot is not None:
            # Remove keys added since snapshot and restore modified or removed keys
            for k in list(os.environ.keys()):
                if k not in env_snapshot:
                    os.environ.pop(k, None)
            for k, v in env_snapshot.items():
                if os.environ.get(k) != v:
                    os.environ[k] = v
