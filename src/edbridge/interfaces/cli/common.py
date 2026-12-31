"""Shared CLI configuration, BridgeApp builder, and daemon HTTP helpers."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import aiohttp
import click

from edbridge.core.app import BridgeApp
from edbridge.core.config import ConfigError, load_config
from edbridge.core.config_manager import ensure_default_config
from edbridge.extensions import get_builtin_extensions
from edbridge.interfaces.discord_app import DiscordAppInterface
from edbridge.interfaces.http.server import HttpControlInterface
from edbridge.plugins import get_builtin_plugins, get_core_plugins

DEFAULT_CONFIG = "config.yaml"
DEFAULT_REMOTE = "http://127.0.0.1:8765"


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def _build_app(
    config_path: str,
    *,
    include_http: bool = False,
    auto_bootstrap: bool = False,
    core_only: bool = False,
    http_host_override: str = "",
) -> BridgeApp:
    path = Path(config_path)
    builtin_plugins = get_core_plugins() if core_only else get_builtin_plugins()
    if auto_bootstrap:
        created = ensure_default_config(path, plugins=builtin_plugins)
        if created:
            click.echo(f"Created default configuration at {path}")
    cfg = load_config(path)
    if http_host_override.strip():
        cfg.interfaces.http.host = http_host_override.strip()
    _configure_logging(cfg.app.log_level)
    interfaces = []
    if include_http and cfg.interfaces.http.enabled:
        hcfg = cfg.interfaces.http
        interfaces.append(
            HttpControlInterface(
                host=hcfg.host,
                port=hcfg.port,
                api_token=hcfg.api_token,
                ui_enabled=hcfg.ui_enabled,
            )
        )
    if include_http and cfg.interfaces.discord_app.enabled:
        interfaces.append(DiscordAppInterface(cfg.interfaces.discord_app))
    return BridgeApp(
        cfg,
        plugins=builtin_plugins,
        extensions=get_builtin_extensions(),
        interfaces=interfaces,
        discover_entrypoints=not core_only,
        discover_directory_packs=True,
        config_path=path,
    )


async def _remote_request(
    method: str, base_url: str, path: str, *, token: str = "", payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    url = base_url.rstrip("/") + path
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with (
        aiohttp.ClientSession() as session,
        session.request(method, url, json=payload, headers=headers) as resp,
    ):
        text = await resp.text()
        try:
            data = json.loads(text)
        except Exception:
            data = {"raw": text}
        if resp.status >= 400:
            raise click.ClickException(f"HTTP {resp.status}: {data.get('error', text)}")
        return data



def _resolve_db_path(config_path: Path) -> Path:
    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    db_path = Path(cfg.app.database_path)
    if not db_path.is_absolute():
        db_path = config_path.parent / db_path
    return db_path
