"""Atomic config.yaml persistence, secret masking, .env updates, and bootstrap."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import yaml

from edbridge.core.config import BridgeConfig, expand_env_tree

SECRET_FIELD_NAMES = frozenset(
    {
        "api_key",
        "api_token",
        "ingest_token",
        "webhook_url",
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


def is_secret_key(key: str) -> bool:
    return key.lower() in SECRET_FIELD_NAMES


def mask_secrets(obj: Any) -> Any:
    """Return a deep copy of a config dict with secret values masked."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if is_secret_key(k) and isinstance(v, str) and v:
                if v.startswith("${") and v.endswith("}"):
                    out[k] = v  # Keep env-var placeholder visible (not a secret value)
                else:
                    out[k] = MASK_SENTINEL
            else:
                out[k] = mask_secrets(v)
        return out
    if isinstance(obj, list):
        return [mask_secrets(i) for i in obj]
    return obj


def _merge_preserving_masked(incoming: Any, existing: Any) -> Any:
    """Replace MASK_SENTINEL values in incoming data with the existing value."""
    if isinstance(incoming, dict) and isinstance(existing, dict):
        merged: dict[str, Any] = {}
        for k, v in incoming.items():
            if is_secret_key(k) and v == MASK_SENTINEL and k in existing:
                merged[k] = existing[k]
            else:
                merged[k] = _merge_preserving_masked(v, existing.get(k))
        return merged
    return incoming


def update_env_file(env_path: Path, updates: dict[str, str]) -> None:
    """Update or append KEY=VALUE lines in a .env file and os.environ."""
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    remaining = dict(updates)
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
            os.environ[k_clean] = val
        else:
            new_lines.append(line)

    for k, val in remaining.items():
        new_lines.append(f"{k}={val}")
        os.environ[k] = val

    env_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = env_path.with_suffix(".env.tmp")
    tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    tmp.replace(env_path)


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
            "auth_mode": "local",
        }
    },
    "plugins": {
        "elite_dangerous": {
            "enabled": True,
            "permissions": ["timer.spawn", "event.publish", "state.read", "state.write"],
            "settings": {"weekly_tick_cron": "0 7 * * 4", "bgs_tick_poll_seconds": 900},
        },
        "raven_colonial": {
            "enabled": True,
            "permissions": ["timer.spawn", "event.publish", "state.read", "state.write"],
            "settings": {
                "base_url": "https://ravencolonial100-awcbdvabgze4c5cq.canadacentral-01.azurewebsites.net",
                "api_key": "${RAVEN_COLONIAL_API_KEY:-}",
                "poll_interval_seconds": 60,
            },
        },
        "discord": {
            "enabled": True,
            "permissions": ["state.read", "state.write"],
            "settings": {},
        },
        "inara": {
            "enabled": True,
            "permissions": ["state.read", "state.write"],
            "settings": {
                "api_key": "${INARA_API_KEY:-}",
                "commander_name": "${ED_CMDR_NAME:-}",
                "cache_ttl_seconds": 300,
            },
        },
        "edsm": {
            "enabled": True,
            "permissions": ["state.read", "state.write"],
            "settings": {
                "api_key": "${EDSM_API_KEY:-}",
                "commander_name": "${ED_CMDR_NAME:-}",
                "include_factions": True,
                "include_stations": True,
                "include_bodies": False,
                "include_traffic": True,
                "cache_ttl_seconds": 300,
            },
        },
    },
    "targets": {},
    "destinations": {},
    "destination_groups": {},
    "campaigns": {},
    "templates": {},
    "routes": {},
}


def ensure_default_config(config_path: Path) -> bool:
    """Create a starter config.yaml if missing. Returns True if created."""
    if config_path.exists():
        return False
    config_path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(DEFAULT_BOOTSTRAP_CONFIG, sort_keys=False)
    config_path.write_text(text, encoding="utf-8")
    return True


class ConfigManager:
    """Reads, masks, validates, and atomically writes config.yaml + .env secrets."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.env_path = config_path.parent / ".env"

    def read_raw(self) -> dict[str, Any]:
        if not self.config_path.exists():
            return dict(DEFAULT_BOOTSTRAP_CONFIG)
        raw = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}

    def read_masked(self) -> dict[str, Any]:
        return mask_secrets(self.read_raw())

    def save_raw(
        self, new_data: dict[str, Any], *, env_updates: dict[str, str] | None = None
    ) -> BridgeConfig:
        """Merge masked secrets, apply env updates, validate, and write atomically."""
        existing = self.read_raw()
        merged = _merge_preserving_masked(new_data, existing)

        if env_updates:
            update_env_file(self.env_path, env_updates)

        # Validate after expanding env vars on parsed tree (preserves empty strings)
        dumped = yaml.safe_dump(merged, sort_keys=False)
        expanded = expand_env_tree(merged)
        validated = BridgeConfig.model_validate(expanded)

        # Atomic write with .bak backup
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        if self.config_path.exists():
            shutil.copy2(self.config_path, self.config_path.with_suffix(".yaml.bak"))
        tmp = self.config_path.with_suffix(".yaml.tmp")
        tmp.write_text(dumped, encoding="utf-8")
        tmp.replace(self.config_path)
        return validated
