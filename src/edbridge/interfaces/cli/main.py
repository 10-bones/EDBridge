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


def _resolve_db_path(config_path: Path) -> Path:
    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    db_path = Path(cfg.app.database_path)
    if not db_path.is_absolute():
        db_path = config_path.parent / db_path
    return db_path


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

    db_path = _resolve_db_path(config_path)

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


@cli.command("keygen")
@click.option(
    "--out",
    "priv_path",
    type=click.Path(path_type=Path),
    default=Path("publisher.key"),
    show_default=True,
    help="Output path for the Ed25519 PKCS#8 private key PEM.",
)
@click.option(
    "--pub",
    "pub_path",
    type=click.Path(path_type=Path),
    default=Path("publisher.pub"),
    show_default=True,
    help="Output path for the Ed25519 SPKI public key PEM.",
)
@click.option("--force", is_flag=True, help="Overwrite existing key files.")
def keygen(priv_path: Path, pub_path: Path, force: bool) -> None:
    """Generate an OpenSSL-compatible RFC 8032 Ed25519 publisher signing keypair."""
    from edbridge.core.security import generate_publisher_keypair

    if not force and (priv_path.exists() or pub_path.exists()):
        raise click.ClickException("Key file already exists (pass --force to overwrite)")

    priv_pem, pub_pem, key_id = generate_publisher_keypair()
    priv_path.parent.mkdir(parents=True, exist_ok=True)
    pub_path.parent.mkdir(parents=True, exist_ok=True)
    priv_path.write_text(priv_pem, encoding="utf-8")
    pub_path.write_text(pub_pem, encoding="utf-8")
    click.echo(
        json.dumps(
            {
                "ok": True,
                "algorithm": "Ed25519",
                "key_id": key_id,
                "private_key": str(priv_path),
                "public_key": str(pub_path),
            },
            indent=2,
        )
    )


@cli.command("sign-plugin")
@click.argument("spec")
@click.option(
    "--key",
    "key_path",
    required=True,
    type=click.Path(exists=True, path_type=Path),
    help="Path to the publisher Ed25519 private key PEM.",
)
@click.option("--publisher", required=True, help="Publisher name or GitHub org/handle.")
@click.option(
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Where to write plugin.sig.json (defaults to alongside plugin.py).",
)
@click.option("--strict", is_flag=True, help="Fail if verify-plugin produces any warnings.")
def sign_plugin(
    spec: str, key_path: Path, publisher: str, out_path: Path | None, strict: bool
) -> None:
    """Create a detached RFC 8032 Ed25519 signature (plugin.sig.json) for a plugin release."""
    import inspect

    from edbridge.core.security import SIGNATURE_FILENAME, sign_plugin_as_publisher
    from edbridge.sdk.testing import load_plugin_from_spec, verify_plugin_contract

    async def _verify_and_sign() -> dict[str, Any]:
        cls = load_plugin_from_spec(spec)
        check = await verify_plugin_contract(cls, require_manifest=True, allow_warnings=not strict)
        if not check.ok:
            raise click.ClickException(
                f"Plugin failed contract verification and was NOT signed: {'; '.join(check.errors)}"
            )
        bundle = sign_plugin_as_publisher(
            cls, key_path.read_text(encoding="utf-8"), publisher=publisher
        )
        dest = out_path
        if dest is None:
            src_file = inspect.getsourcefile(cls)
            if not src_file:
                raise click.ClickException("Specify --out when signing a dynamic module")
            dest = Path(src_file).resolve().parent / SIGNATURE_FILENAME
        dest.write_text(bundle.model_dump_json(indent=2) + "\n", encoding="utf-8")
        return {"ok": True, "signature_file": str(dest), "bundle": bundle.model_dump(mode="json")}

    try:
        output = asyncio.run(_verify_and_sign())
    except click.ClickException:
        raise
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(json.dumps(output, indent=2))


@cli.command("trust-key")
@click.argument("pub_key_path", required=False, default="")
@click.option("--publisher", default="", help="Human-readable publisher label.")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=DEFAULT_CONFIG,
    show_default=True,
)
@click.option("--list", "list_only", is_flag=True, help="List all trusted Ed25519 publisher keys.")
@click.option("--revoke", "revoke_key_id", default="", help="Revoke a publisher key_id.")
def trust_key(
    pub_key_path: str,
    publisher: str,
    config_path: Path,
    list_only: bool,
    revoke_key_id: str,
) -> None:
    """Pin, list, or revoke trusted Ed25519 publisher public keys."""
    from edbridge.core.security import compute_public_key_id
    from edbridge.core.state import StateStore

    if not list_only and not revoke_key_id and not pub_key_path:
        raise click.UsageError("Provide a public key PEM path, --list, or --revoke <key_id>")

    db_path = _resolve_db_path(config_path)

    async def _run() -> dict[str, Any]:
        store = StateStore(db_path)
        await store.initialize()
        try:
            if list_only:
                return {"trusted_publishers": await store.list_trusted_publishers()}
            if revoke_key_id:
                removed = await store.delete_trusted_publisher(revoke_key_id)
                return {"revoked": revoke_key_id, "found": removed}

            p = Path(pub_key_path)
            if not p.is_file():
                raise click.ClickException(f"Public key file not found: {p}")
            pem = p.read_text(encoding="utf-8")
            key_id = compute_public_key_id(pem)
            label = publisher.strip() or p.stem
            await store.save_trusted_publisher(
                key_id=key_id, publisher=label, public_key_pem=pem
            )
            return {"ok": True, "key_id": key_id, "publisher": label}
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
@click.option(
    "--kind",
    type=click.Choice(["manifest", "event", "message"]),
    default="manifest",
    show_default=True,
    help="Which JSON Schema Draft 2020-12 contract to export.",
)
def export_schema(kind: str) -> None:
    """Export JSON Schema Draft 2020-12 contracts for manifests, events, or outbound messages."""
    from edbridge.core.manifest import export_contract_json_schema

    click.echo(json.dumps(export_contract_json_schema(kind), indent=2))  # type: ignore[arg-type]


@cli.command("serve-plugin")
@click.argument("spec")
@click.option("--host", default="127.0.0.1", show_default=True, help="Bind host.")
@click.option(
    "--port",
    default=8770,
    show_default=True,
    type=click.IntRange(1, 65535),
    help="Bind port.",
)
@click.option(
    "--secret",
    default="",
    envvar="EDBRIDGE_REMOTE_PLUGIN_SECRET",
    show_envvar=True,
    help="Standard Webhooks secret (whsec_...) or HMAC key for mutual RPC signing.",
)
@click.option(
    "--log-level",
    default="INFO",
    show_default=True,
    type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"], case_sensitive=False),
    help="Logging verbosity.",
)
def serve_plugin(spec: str, host: str, port: int, secret: str, log_level: str) -> None:
    """Host any ED-Bridge plugin as a standalone JSON-RPC 2.0 HTTP microservice."""
    from aiohttp import web

    from edbridge.core.security import decode_standard_webhook_secret
    from edbridge.sdk.remote_server import create_remote_plugin_app
    from edbridge.sdk.testing import load_plugin_from_spec

    _configure_logging(log_level)
    cleaned_secret = secret.strip()
    if cleaned_secret:
        try:
            decode_standard_webhook_secret(cleaned_secret)
        except Exception as exc:
            raise click.ClickException(f"Invalid --secret value: {exc}") from exc

    if not cleaned_secret and host not in ("127.0.0.1", "localhost", "::1"):
        click.echo(
            "WARNING: Serving an unsigned remote plugin on a non-loopback address "
            f"({host}:{port}). Set --secret or EDBRIDGE_REMOTE_PLUGIN_SECRET.",
            err=True,
        )

    try:
        cls = load_plugin_from_spec(spec)
        plugin = cls()
        web_app = create_remote_plugin_app(plugin, webhook_secret=cleaned_secret)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(
        f"Serving remote plugin '{plugin.plugin_id}' on http://{host}:{port}/rpc "
        f"({'Standard Webhooks HMAC signed' if cleaned_secret else 'unsigned'})"
    )
    web.run_app(web_app, host=host, port=port)


if __name__ == "__main__":
    cli()
