"""Click CLI entrypoint (`edbridge`) acting as an Access Interface over BridgeApp."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import signal
import sys
import webbrowser
from pathlib import Path
from typing import Any

import aiohttp
import click

from edbridge.core.app import BridgeApp
from edbridge.core.config import ConfigError, load_config
from edbridge.core.config_manager import ensure_default_config
from edbridge.extensions import get_builtin_extensions
from edbridge.interfaces.http.server import HttpControlInterface
from edbridge.plugins import get_builtin_plugins

DEFAULT_CONFIG = "config.yaml"
DEFAULT_REMOTE = "http://127.0.0.1:8765"


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def _build_app(
    config_path: str, *, include_http: bool = False, auto_bootstrap: bool = False
) -> BridgeApp:
    path = Path(config_path)
    builtin_plugins = get_builtin_plugins()
    if auto_bootstrap:
        created = ensure_default_config(path, plugins=builtin_plugins)
        if created:
            click.echo(f"Created default configuration at {path}")
    cfg = load_config(path)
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
    return BridgeApp(
        cfg,
        plugins=builtin_plugins,
        extensions=get_builtin_extensions(),
        interfaces=interfaces,
        discover_entrypoints=True,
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


@click.group()
def cli() -> None:
    """ED-Bridge: abstract, plugin-driven event bridge and scheduler."""


@cli.command()
@click.option("--config", "config_path", default=DEFAULT_CONFIG, show_default=True)
@click.option("--no-http", is_flag=True, help="Disable the HTTP control interface.")
@click.option("--open", "open_browser", is_flag=True, help="Open the Web Studio in your browser.")
def run(config_path: str, no_http: bool, open_browser: bool) -> None:
    """Run the ED-Bridge daemon (creates a starter config.yaml if missing)."""
    try:
        app = _build_app(config_path, include_http=not no_http, auto_bootstrap=True)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc

    async def _serve() -> None:
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, stop_event.set)
        await app.startup()
        if open_browser and not no_http and app.config.interfaces.http.enabled:
            h = app.config.interfaces.http
            webbrowser.open(f"http://{h.host}:{h.port}/")
        try:
            await stop_event.wait()
        finally:
            await app.shutdown()

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_serve())


@cli.command()
@click.option("--config", "config_path", default=DEFAULT_CONFIG, show_default=True)
def validate(config_path: str) -> None:
    """Validate configuration syntax, environment variables, and schemas."""
    try:
        cfg = load_config(Path(config_path))
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(
        f"OK: {cfg.app.name} | plugins={len(cfg.plugins)} targets={len(cfg.targets)} "
        f"destinations={len(cfg.destinations)} routes={len(cfg.routes)}"
    )


@cli.command()
@click.option("--config", "config_path", default=DEFAULT_CONFIG, show_default=True)
def plugins(config_path: str) -> None:
    """List discovered plugins and their default permissions."""
    try:
        app = _build_app(config_path, include_http=False)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc

    async def _list() -> list[dict[str, Any]]:
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            return app.list_plugins()
        finally:
            await app.shutdown()

    items = asyncio.run(_list())
    click.echo(json.dumps(items, indent=2))


@cli.command()
@click.option("--config", "config_path", default=DEFAULT_CONFIG, show_default=True)
def check(config_path: str) -> None:
    """Run health & connectivity checks on all enabled plugins."""
    try:
        app = _build_app(config_path, include_http=False)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc

    async def _check() -> dict[str, Any]:
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            return await app.check_health()
        finally:
            await app.shutdown()

    result = asyncio.run(_check())
    click.echo(json.dumps(result, indent=2))
    if not result.get("ok", False):
        sys.exit(1)


@cli.command()
@click.argument("route_id")
@click.option("--config", "config_path", default=DEFAULT_CONFIG, show_default=True)
@click.option("--dry-run", is_flag=True, help="Format without posting to destinations.")
@click.option("--no-force", is_flag=True, help="Respect only_if_changed on poll routes.")
@click.option("--remote", default="", help="Trigger a running daemon (e.g. http://127.0.0.1:8765).")
@click.option("--token", default="", envvar="EDBRIDGE_API_TOKEN", help="HTTP API Bearer token.")
def trigger(
    route_id: str, config_path: str, dry_run: bool, no_force: bool, remote: str, token: str
) -> None:
    """Manually trigger a route now (one-shot or via running daemon)."""
    force = not no_force
    if remote:
        data = asyncio.run(
            _remote_request(
                "POST",
                remote,
                f"/api/v1/routes/{route_id}/trigger",
                token=token,
                payload={"force": force, "dry_run": dry_run},
            )
        )
        click.echo(json.dumps(data, indent=2))
        return

    try:
        app = _build_app(config_path, include_http=False)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc

    async def _run() -> dict[str, Any]:
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            res = await app.trigger_route(route_id, force=force, dry_run=dry_run)
            return res.model_dump(mode="json")
        finally:
            await app.shutdown()

    try:
        click.echo(json.dumps(asyncio.run(_run()), indent=2))
    except KeyError as exc:
        raise click.ClickException(str(exc)) from exc


@cli.command()
@click.option("--remote", default=DEFAULT_REMOTE, show_default=True)
@click.option("--token", default="", envvar="EDBRIDGE_API_TOKEN")
def status(remote: str, token: str) -> None:
    """Query status of a running ED-Bridge daemon."""
    data = asyncio.run(_remote_request("GET", remote, "/api/v1/status", token=token))
    click.echo(json.dumps(data, indent=2))


@cli.command()
@click.option("--remote", default=DEFAULT_REMOTE, show_default=True)
@click.option("--token", default="", envvar="EDBRIDGE_API_TOKEN")
def timers(remote: str, token: str) -> None:
    """List active timers on a running ED-Bridge daemon."""
    data = asyncio.run(_remote_request("GET", remote, "/api/v1/timers", token=token))
    click.echo(json.dumps(data, indent=2))


@cli.command()
@click.option("--limit", default=20, show_default=True)
@click.option("--route", "route_id", default="")
@click.option("--remote", default=DEFAULT_REMOTE, show_default=True)
@click.option("--token", default="", envvar="EDBRIDGE_API_TOKEN")
def history(limit: int, route_id: str, remote: str, token: str) -> None:
    """Show recent route run history from a running ED-Bridge daemon."""
    qs = f"?limit={limit}" + (f"&route_id={route_id}" if route_id else "")
    click.echo(
        json.dumps(
            asyncio.run(_remote_request("GET", remote, f"/api/v1/history{qs}", token=token)),
            indent=2,
        )
    )


@cli.command("verify-plugin")
@click.argument("spec", required=False, default="")
@click.option(
    "--all-builtins",
    is_flag=True,
    help="Verify all built-in plugins against the public BridgePlugin Interface.",
)
@click.option("--strict", is_flag=True, help="Treat warnings as failures.")
def verify_plugin(spec: str, all_builtins: bool, strict: bool) -> None:
    """Verify a plugin (module:Class or path/to/plugin.py) against the public Plugin SDK."""
    from edbridge.sdk.testing import load_plugin_from_spec, verify_plugin_contract

    if not spec and not all_builtins:
        raise click.UsageError(
            "Provide a plugin spec (module:Class or file path) or --all-builtins"
        )

    async def _run() -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if all_builtins:
            for p in get_builtin_plugins():
                res = await verify_plugin_contract(p, allow_warnings=not strict)
                results.append(res.model_dump(mode="json"))
        else:
            cls = load_plugin_from_spec(spec)
            res = await verify_plugin_contract(cls, allow_warnings=not strict)
            results.append(res.model_dump(mode="json"))
        return results

    try:
        reports = asyncio.run(_run())
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(json.dumps(reports[0] if len(reports) == 1 else reports, indent=2))
    if any(not r["ok"] for r in reports):
        sys.exit(1)


@cli.command("new-plugin")
@click.argument("slug")
@click.option(
    "--kind",
    type=click.Choice(["source", "sink", "enricher", "full"]),
    default="source",
    show_default=True,
    help="Starter capability template to scaffold.",
)
@click.option(
    "--out",
    "out_dir",
    type=click.Path(path_type=Path),
    default=Path("plugins"),
    show_default=True,
    help="Parent directory where <slug>/ will be created.",
)
@click.option("--author", default="Community", show_default=True)
@click.option("--description", default="")
@click.option("--license", "license_id", default="MIT", show_default=True, help="SPDX license ID.")
def new_plugin(
    slug: str,
    kind: str,
    out_dir: Path,
    author: str,
    description: str,
    license_id: str,
) -> None:
    """Scaffold a new SimplePlugin + PEP 621 package that passes verify-plugin --strict."""
    from edbridge.sdk.scaffold import scaffold_plugin

    try:
        files = scaffold_plugin(
            slug,
            kind=kind,  # type: ignore[arg-type]
            out_dir=out_dir,
            author=author,
            description=description,
            license_id=license_id,
        )
    except (ValueError, FileExistsError) as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(json.dumps({k: str(v) for k, v in files.items()}, indent=2))


@cli.command("trust-plugin")
@click.argument("spec", required=False, default="")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=DEFAULT_CONFIG,
    show_default=True,
)
@click.option("--list", "list_only", is_flag=True, help="List all signed trusted plugins.")
@click.option("--revoke", "revoke_id", default="", help="Revoke trust for a plugin_id.")
@click.option("--signed-by", default="local", show_default=True)
@click.option("--strict", is_flag=True, help="Fail if verify-plugin produces any warnings.")
def trust_plugin(
    spec: str,
    config_path: Path,
    list_only: bool,
    revoke_id: str,
    signed_by: str,
    strict: bool,
) -> None:
    """Sign and pin a verified plugin into the local HMAC-SHA256 trust registry."""
    from edbridge.core.security import resolve_registry_signer
    from edbridge.core.state import StateStore
    from edbridge.sdk.testing import load_plugin_from_spec, verify_plugin_contract

    if not list_only and not revoke_id and not spec:
        raise click.UsageError("Provide a plugin spec, --list, or --revoke <plugin_id>")

    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc

    db_path = Path(cfg.app.database_path)
    if not db_path.is_absolute():
        db_path = config_path.parent / db_path

    async def _run() -> dict[str, Any]:
        store = StateStore(db_path)
        await store.initialize()
        try:
            if list_only:
                return {"trusted_plugins": await store.list_trusted_plugins()}
            if revoke_id:
                removed = await store.delete_trusted_plugin(revoke_id)
                return {"revoked": revoke_id, "found": removed}

            cls = load_plugin_from_spec(spec)
            check = await verify_plugin_contract(
                cls, require_manifest=True, allow_warnings=not strict
            )
            if not check.ok:
                raise click.ClickException(
                    f"Plugin failed contract verification and was NOT signed: "
                    f"{'; '.join(check.errors)}"
                )
            signer = await resolve_registry_signer(store)
            record = signer.sign_plugin(cls, signed_by=signed_by)
            await store.save_trusted_plugin(record.model_dump(mode="json"))
            return {"ok": True, "trusted": record.model_dump(mode="json")}
        finally:
            await store.close()

    try:
        output = asyncio.run(_run())
    except click.ClickException:
        raise
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(json.dumps(output, indent=2))


@cli.command("export-schema")
def export_schema() -> None:
    """Export the PluginManifest JSON Schema (Draft 2020-12) to stdout."""
    from edbridge.core.manifest import export_manifest_json_schema

    click.echo(json.dumps(export_manifest_json_schema(), indent=2))
