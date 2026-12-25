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
from edbridge.core.config import BridgeConfig, ConfigError, load_config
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


@click.group()
def cli() -> None:
    """ED-Bridge: abstract, plugin-driven event bridge and scheduler."""


@cli.command()
@click.option("--config", "config_path", default=DEFAULT_CONFIG, show_default=True)
@click.option("--no-http", is_flag=True, help="Disable the HTTP control interface.")
@click.option("--open", "open_browser", is_flag=True, help="Open the Web Studio in your browser.")
@click.option(
    "--core-only",
    is_flag=True,
    help="Load only domain-agnostic Core plugins (use installed Bridge Packs for domain logic).",
)
@click.option(
    "--host",
    "http_host",
    default="",
    envvar="EDBRIDGE_HTTP_HOST",
    help="Override the HTTP bind host (e.g. 0.0.0.0 inside containers).",
)
def run(
    config_path: str, no_http: bool, open_browser: bool, core_only: bool, http_host: str
) -> None:
    """Run the ED-Bridge daemon (creates a starter config.yaml if missing)."""
    try:
        app = _build_app(
            config_path,
            include_http=not no_http,
            auto_bootstrap=True,
            core_only=core_only,
            http_host_override=http_host,
        )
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
            open_host = "127.0.0.1" if h.host in ("0.0.0.0", "::") else h.host
            webbrowser.open(f"http://{open_host}:{h.port}/")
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
@click.option(
    "--official",
    "trust_official",
    is_flag=True,
    help="Pin the bundled official ED-Bridge publisher Ed25519 public key.",
)
def trust_key(
    pub_key_path: str,
    publisher: str,
    config_path: Path,
    list_only: bool,
    revoke_key_id: str,
    trust_official: bool,
) -> None:
    """Pin, list, or revoke trusted Ed25519 publisher public keys."""
    from edbridge.core.security import (
        OFFICIAL_PUBLISHER_KEY_ID,
        OFFICIAL_PUBLISHER_NAME,
        OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM,
        compute_public_key_id,
    )
    from edbridge.core.state import StateStore

    modes_selected = sum(
        bool(flag) for flag in (list_only, bool(revoke_key_id), trust_official, bool(pub_key_path))
    )
    if modes_selected == 0:
        raise click.UsageError(
            "Provide a public key PEM path, --official, --list, or --revoke <key_id>"
        )
    if modes_selected > 1:
        raise click.UsageError(
            "Specify only one of <pub_key_path>, --official, --list, or --revoke"
        )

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
            if trust_official:
                label = publisher.strip() or OFFICIAL_PUBLISHER_NAME
                await store.save_trusted_publisher(
                    key_id=OFFICIAL_PUBLISHER_KEY_ID,
                    publisher=label,
                    public_key_pem=OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM,
                )
                return {
                    "ok": True,
                    "key_id": OFFICIAL_PUBLISHER_KEY_ID,
                    "publisher": label,
                    "official": True,
                }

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
    type=click.Choice(["manifest", "event", "message", "pack", "pack-index"]),
    default="manifest",
    show_default=True,
    help="Which JSON Schema Draft 2020-12 contract to export.",
)
def export_schema(kind: str) -> None:
    """Export JSON Schema Draft 2020-12 contracts for manifests, packs, indexes, or events."""
    from edbridge.core.manifest import export_contract_json_schema

    click.echo(json.dumps(export_contract_json_schema(kind), indent=2))  # type: ignore[arg-type]


@cli.command("new-pack")
@click.argument("name")
@click.option(
    "--out",
    "out_dir",
    type=click.Path(path_type=Path),
    default=Path("packs"),
    show_default=True,
    help="Parent directory where the new Bridge Pack folder will be created.",
)
@click.option("--author", default="Community Contributor", show_default=True)
def new_pack(name: str, out_dir: Path, author: str) -> None:
    """Scaffold a new Bridge Pack (server plugin + data companion + schemas + recipe)."""
    import re
    import textwrap

    slug = re.sub(r"[^a-z0-9_]+", "_", name.strip().lower()).strip("_")
    if not slug or not slug[0].isalpha():
        raise click.ClickException("Pack name must start with a letter (e.g. 'my_domain')")
    title = " ".join(part.capitalize() for part in slug.split("_"))
    cls_name = "".join(part.capitalize() for part in slug.split("_")) + "Plugin"
    pack_dir = (out_dir / slug).resolve()
    if pack_dir.exists():
        raise click.ClickException(f"Target directory already exists: {pack_dir}")

    (pack_dir / "server" / "plugins" / slug).mkdir(parents=True)
    (pack_dir / "server" / "studio" / "overview").mkdir(parents=True)
    (pack_dir / "data" / "companions" / f"{slug}_client").mkdir(parents=True)
    (pack_dir / "data" / "provisioning").mkdir(parents=True)
    (pack_dir / "data" / "schemas").mkdir(parents=True)
    (pack_dir / "recipes").mkdir(parents=True)

    manifest_yaml = textwrap.dedent(
        f"""
        # yaml-language-server: $schema=https://edbridge.dev/schemas/bridge-pack/v1.0.json
        api_version: "1.0"

        pack:
          pack_id: {slug}
          name: "{title} Pack"
          version: "0.1.0"
          min_core_version: "0.1.0"
          description: "Server plugins, Studio assets, and client companion for {title}."
          author: "{author}"
          license: "MIT"
          tags: ["{slug}"]

        overrides:
          priority: 50
          branding:
            app_title: "{title} Bridge"
            subtitle: "{title} Operations"
          vocabulary:
            group: "Workspace"
            groups: "Workspaces"
            member: "Member"
            members: "Members"

        server:
          plugins:
            - plugin_id: {slug}
              isolation: in_process
              spec: "server/plugins/{slug}/plugin.py:{cls_name}"
              enabled_by_default: true
          studio_tabs:
            - tab_id: "{slug}.overview"
              label: "{title}"
              icon: "box"
              entry_asset: "server/studio/overview/index.html"
              required_plugin: "{slug}"

        data:
          companions:
            - companion_id: {slug}_client
              name: "{title} Client Companion"
              description: "Reference data-side relay sending CloudEvents to {slug}.ingest."
              target_host: "Python 3.11+"
              platforms: ["windows", "linux", "macos"]
              source_dir: "data/companions/{slug}_client"
              archive_root_name: "{slug}_client"
              package_format: "zip"
              ingestor_target_type: "{slug}.ingest"
              provisioning:
                config_filename: "{slug}_config.json"
                template: "data/provisioning/client_config.json.tmpl"
              install_steps:
                - "Extract {slug}_client.zip to a local folder."
                - "Save the generated {slug}_config.json alongside relay.py."
                - "Run: python relay.py"
          artifacts:
            - artifact_id: {slug}_api
              kind: http_api
              name: "{title} External API"
              allowed_hosts: ["api.example.test"]
              consumed_by_plugin: "{slug}"
          event_schemas:
            "{slug}.status": "data/schemas/{slug}.status.json"

        recipes:
          - recipe_id: starter_alert
            name: "{title} Starter Alert"
            description: "Starter report template for {slug}.status events."
            file: "recipes/starter.yaml"
        """
    ).strip() + "\n"
    (pack_dir / "bridge-pack.yaml").write_text(manifest_yaml, encoding="utf-8")

    plugin_py = textwrap.dedent(
        f'''
        """Server-side plugin bundled inside the {title} Bridge Pack."""

        from __future__ import annotations

        from edbridge.sdk import (
            InternalEvent,
            Permission,
            PluginManifest,
            PluginProvides,
            SimplePlugin,
            Target,
            poller,
        )


        class {cls_name}(SimplePlugin):
            plugin_id = "{slug}"
            version = "0.1.0"
            default_permissions = (Permission.EVENT_PUBLISH,)
            manifest = PluginManifest(
                plugin_id="{slug}",
                name="{title}",
                version="0.1.0",
                description="Server-side plugin from the {title} Bridge Pack.",
                required_permissions=[Permission.EVENT_PUBLISH],
                provides=PluginProvides(pollers=["{slug}.feed"]),
            )

            @poller("{slug}.feed")
            async def poll_target(self, target: Target) -> list[InternalEvent]:
                return [
                    InternalEvent(
                        event_type="{slug}.status",
                        source_id=self.plugin_id,
                        target_id=target.target_id,
                        data={{"status": "ok", "endpoint": target.settings.get("endpoint", "")}},
                    )
                ]
        '''
    ).strip() + "\n"
    (pack_dir / "server" / "plugins" / slug / "plugin.py").write_text(plugin_py, encoding="utf-8")

    tab_html = textwrap.dedent(
        f"""
        <!doctype html>
        <html lang="en">
        <head><meta charset="utf-8"><title>{title}</title></head>
        <body style="font-family:system-ui,sans-serif;background:#0d1117;
                     color:#e6edf3;padding:1rem;">
          <h2>{title} Pack Overview</h2>
          <p>Sandboxed Studio tab served from <code>server/studio/overview/index.html</code>.</p>
        </body>
        </html>
        """
    ).strip() + "\n"
    (pack_dir / "server" / "studio" / "overview" / "index.html").write_text(
        tab_html, encoding="utf-8"
    )

    relay_py = textwrap.dedent(
        f'''
        """Reference data-side companion bundled in the {title} Bridge Pack."""

        import json
        from pathlib import Path

        if __name__ == "__main__":
            cfg = json.loads(Path("{slug}_config.json").read_text(encoding="utf-8"))
            print("Loaded config for bridge:", cfg.get("bridge_url"))
        '''
    ).strip() + "\n"
    (pack_dir / "data" / "companions" / f"{slug}_client" / "relay.py").write_text(
        relay_py, encoding="utf-8"
    )

    tmpl_json = (
        '{\n'
        '  "bridge_url": "{{ bridge_url }}",\n'
        '  "source": "{{ source }}",\n'
        '  "ingest_token": "{{ ingest_token }}",\n'
        '  "member_handle": "{{ member_handle }}"\n'
        '}\n'
    )
    (pack_dir / "data" / "provisioning" / "client_config.json.tmpl").write_text(
        tmpl_json, encoding="utf-8"
    )

    schema_json = json.dumps(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": f"{title} Status Event",
            "type": "object",
            "required": ["status"],
            "properties": {"status": {"type": "string"}, "endpoint": {"type": "string"}},
        },
        indent=2,
    ) + "\n"
    (pack_dir / "data" / "schemas" / f"{slug}.status.json").write_text(
        schema_json, encoding="utf-8"
    )

    recipe_yaml = textwrap.dedent(
        f"""
        template:
          name: "{title} Status"
          title: "{title}: {{{{ data.status }}}}"
          body: "Endpoint: {{{{ data.endpoint }}}}"
        """
    ).strip() + "\n"
    (pack_dir / "recipes" / "starter.yaml").write_text(recipe_yaml, encoding="utf-8")

    pyproject_toml = textwrap.dedent(
        f"""
        [build-system]
        requires = ["setuptools>=77.0.3", "wheel"]
        build-backend = "setuptools.build_meta"

        [project]
        name = "edbridge-pack-{slug.replace('_', '-')}"
        version = "0.1.0"
        description = "{title} Bridge Pack"
        requires-python = ">=3.11"
        dependencies = ["edbridge>=0.1.0"]

        [project.entry-points."edbridge.packs"]
        {slug} = "edbridge_pack_{slug}:get_pack_dir"
        """
    ).strip() + "\n"
    (pack_dir / "pyproject.toml").write_text(pyproject_toml, encoding="utf-8")

    click.echo(json.dumps({"ok": True, "pack_id": slug, "dir": str(pack_dir)}, indent=2))


@cli.command("verify-pack")
@click.argument("pack_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--strict", is_flag=True, help="Require a valid pinned Ed25519 pack signature.")
@click.option(
    "--pub-key",
    "pub_key_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Optional Ed25519 publisher public key PEM to verify bridge-pack.sig.json against.",
)
@click.option(
    "--ignore-core-version",
    is_flag=True,
    default=False,
    help="Skip checking pack min_core_version against the currently running ED-Bridge Core.",
)
def verify_pack(
    pack_dir: Path,
    strict: bool,
    pub_key_path: Path | None,
    ignore_core_version: bool,
) -> None:
    """Validate a Bridge Pack manifest, server plugins, companions, schemas, and signature."""
    from edbridge import __version__
    from edbridge.core.packs import verify_pack_directory
    from edbridge.core.security import compute_public_key_id

    trusted: dict[str, str] = {}
    if pub_key_path is not None:
        pem = pub_key_path.read_text(encoding="utf-8")
        trusted[compute_public_key_id(pem)] = pem

    report = verify_pack_directory(
        pack_dir,
        trusted_keys=trusted,
        strict=strict,
        core_version=None if ignore_core_version else __version__,
    )
    click.echo(report.model_dump_json(indent=2))
    if not report.ok:
        sys.exit(1)


@cli.command("sign-pack")
@click.argument("pack_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option(
    "--key",
    "key_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Path to the publisher Ed25519 private key PEM.",
)
@click.option("--publisher", required=True, help="Human-readable publisher name.")
def sign_pack(pack_dir: Path, key_path: Path, publisher: str) -> None:
    """Sign an entire Bridge Pack tree (server + data companions) with RFC 8032 Ed25519."""
    from edbridge.core.packs import (
        PACK_SIGNATURE_FILENAME,
        sign_pack_directory,
        verify_pack_directory,
    )

    check = verify_pack_directory(pack_dir, strict=False)
    if not check.ok:
        raise click.ClickException(
            f"Pack failed verification and was NOT signed: {'; '.join(check.errors)}"
        )
    try:
        bundle = sign_pack_directory(
            pack_dir, key_path.read_text(encoding="utf-8"), publisher=publisher
        )
        sig_path = pack_dir.resolve() / PACK_SIGNATURE_FILENAME
        sig_path.write_text(bundle.model_dump_json(indent=2) + "\n", encoding="utf-8")
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(
        json.dumps(
            {"ok": True, "signature_file": str(sig_path), "bundle": bundle.model_dump(mode="json")},
            indent=2,
        )
    )


@cli.command("build-pack")
@click.argument("pack_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option(
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Output .ebpack archive path (defaults to dist/<pack_id>-<version>.ebpack).",
)
def build_pack(pack_dir: Path, out_path: Path | None) -> None:
    """Build a portable, deterministic .ebpack archive from a Bridge Pack directory."""
    from edbridge.core.packs import (
        build_pack_archive,
        load_pack_manifest,
        verify_pack_directory,
    )

    check = verify_pack_directory(pack_dir, strict=False)
    if not check.ok:
        raise click.ClickException(
            f"Pack failed verification and was NOT built: {'; '.join(check.errors)}"
        )
    manifest = load_pack_manifest(pack_dir)
    dest = out_path or (
        Path("dist") / f"{manifest.pack.pack_id}-{manifest.pack.version}.ebpack"
    )
    archive_path, sha = build_pack_archive(pack_dir, dest)
    click.echo(
        json.dumps(
            {
                "ok": True,
                "pack_id": manifest.pack.pack_id,
                "version": manifest.pack.version,
                "archive": str(archive_path),
                "sha256": sha,
            },
            indent=2,
        )
    )


@cli.command("packs")
@click.option("--config", "config_path", default=DEFAULT_CONFIG, show_default=True)
def list_packs_cmd(config_path: str) -> None:
    """List discovered Bridge Packs (entry points and packs directory)."""
    from edbridge.core.packs import (
        discover_directory_packs,
        discover_entrypoint_packs,
        load_pack_manifest,
    )

    packs_dir = Path("packs")
    p_cfg = Path(config_path)
    if p_cfg.is_file():
        with contextlib.suppress(Exception):
            cfg = load_config(p_cfg)
            packs_dir = Path(cfg.app.packs_dir)
            if not packs_dir.is_absolute():
                packs_dir = p_cfg.parent / packs_dir

    rows = []
    seen: set[Path] = set()
    for src, dirs in (
        ("entrypoint", discover_entrypoint_packs()),
        ("directory", discover_directory_packs(packs_dir)),
    ):
        for d in dirs:
            if d in seen:
                continue
            seen.add(d)
            try:
                m = load_pack_manifest(d)
                rows.append(
                    {
                        "pack_id": m.pack.pack_id,
                        "name": m.pack.name,
                        "version": m.pack.version,
                        "source": src,
                        "plugins": [p.plugin_id for p in m.server.plugins],
                        "companions": [c.companion_id for c in m.data.companions],
                        "dir": str(d),
                    }
                )
            except Exception as exc:
                rows.append({"dir": str(d), "source": src, "error": str(exc)})
    click.echo(json.dumps(rows, indent=2))


@cli.command("install-pack")
@click.argument("source")
@click.option("--config", "config_path", default=DEFAULT_CONFIG, show_default=True)
@click.option("--no-overwrite", is_flag=True, help="Fail if the pack is already installed.")
@click.option(
    "--sha256",
    "expected_sha256",
    default="",
    help="Optional expected 64-hex SHA-256 checksum (recommended when installing from a URL).",
)
@click.option(
    "--catalog-url",
    "catalog_urls",
    multiple=True,
    help="Override/specify pack-index.json catalog URL(s) when installing by pack_id.",
)
@click.option(
    "--trust-official-key",
    is_flag=True,
    default=False,
    help="Explicitly pin the official ED-Bridge Ed25519 publisher key before verifying.",
)
def install_pack_cmd(
    source: str,
    config_path: str,
    no_overwrite: bool,
    expected_sha256: str,
    catalog_urls: tuple[str, ...],
    trust_official_key: bool,
) -> None:
    """Verify and install a Bridge Pack from a pack_id (catalog), local .ebpack, or http(s) URL."""
    from edbridge.core.pack_catalog import is_valid_pack_id
    from edbridge.core.security import (
        OFFICIAL_PUBLISHER_KEY_ID,
        OFFICIAL_PUBLISHER_NAME,
        OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM,
    )

    cleaned = source.strip()
    is_url = cleaned.lower().startswith(("http://", "https://"))
    archive_path = Path(cleaned)
    is_file = (not is_url) and archive_path.is_file()
    looks_like_path = cleaned.lower().endswith(".ebpack") or "/" in cleaned or "\\" in cleaned
    is_pack_id = (
        (not is_url) and (not is_file) and (not looks_like_path) and is_valid_pack_id(cleaned)
    )
    if not (is_url or is_file or is_pack_id):
        raise click.ClickException(
            f"Pack archive not found and '{source}' is not a valid pack_id or URL"
        )

    p_cfg = Path(config_path)
    cfg = load_config(p_cfg) if p_cfg.is_file() else BridgeConfig()
    app = BridgeApp(
        cfg,
        config_path=p_cfg if p_cfg.is_file() else None,
        plugins=get_builtin_plugins(),
        discover_entrypoints=True,
        discover_directory_packs=True,
    )

    async def _run() -> dict[str, Any]:
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            if trust_official_key:
                await app.state.save_trusted_publisher(
                    key_id=OFFICIAL_PUBLISHER_KEY_ID,
                    publisher=OFFICIAL_PUBLISHER_NAME,
                    public_key_pem=OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM,
                )
            if is_url:
                return await app.install_ebpack_url(
                    cleaned,
                    expected_sha256=expected_sha256,
                    overwrite=not no_overwrite,
                )
            if is_pack_id:
                urls = list(catalog_urls) if catalog_urls else None
                return await app.install_pack_by_id(
                    cleaned,
                    catalog_urls=urls,
                    overwrite=not no_overwrite,
                )
            raw = archive_path.read_bytes()
            if expected_sha256.strip():
                import hashlib
                import hmac

                actual = hashlib.sha256(raw).hexdigest()
                if not hmac.compare_digest(actual, expected_sha256.strip().lower()):
                    raise ValueError(
                        f"SHA-256 mismatch (expected {expected_sha256.strip().lower()[:12]}..., "
                        f"got {actual[:12]}...)"
                    )
            return await app.install_ebpack(raw, overwrite=not no_overwrite)
        finally:
            await app.shutdown()

    try:
        res = asyncio.run(_run())
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(res, indent=2))


@cli.command("update-packs")
@click.option("--config", "config_path", default=DEFAULT_CONFIG, show_default=True)
@click.option(
    "--check",
    "check_only",
    is_flag=True,
    default=False,
    help="Only check configured catalogs for newer pack versions without installing.",
)
@click.option(
    "--pack",
    "pack_ids",
    multiple=True,
    help="Limit update check/install to specific pack_id(s) (repeatable).",
)
@click.option(
    "--catalog-url",
    "catalog_urls",
    multiple=True,
    help="Override configured pack_catalog_urls for this run (repeatable).",
)
def update_packs_cmd(
    config_path: str,
    check_only: bool,
    pack_ids: tuple[str, ...],
    catalog_urls: tuple[str, ...],
) -> None:
    """Check configured signed catalogs for newer Bridge Pack versions and apply updates."""
    p_cfg = Path(config_path)
    cfg = load_config(p_cfg) if p_cfg.is_file() else BridgeConfig()
    app = BridgeApp(
        cfg,
        config_path=p_cfg if p_cfg.is_file() else None,
        plugins=get_builtin_plugins(),
        discover_entrypoints=True,
        discover_directory_packs=True,
    )
    filter_ids = {p.strip() for p in pack_ids if p.strip()}

    async def _run() -> dict[str, Any]:
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            report = await app.check_pack_updates(
                catalog_urls=list(catalog_urls) if catalog_urls else None
            )
            updates = report["updates"]
            if filter_ids:
                updates = [u for u in updates if u["pack_id"] in filter_ids]
                report["updates"] = updates
                report["updates_available"] = sum(1 for u in updates if u["update_available"])
            if check_only:
                report["applied"] = []
                return report

            applied: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []
            for item in updates:
                if not item["update_available"]:
                    continue
                if not item["can_auto_update"]:
                    if not item.get("core_compatible", True):
                        reason = (
                            f"Pack v{item['latest_version']} requires Core >= "
                            f"{item.get('min_core_version', '?')}; upgrade Core first"
                        )
                    else:
                        reason = (
                            f"Pack is loaded from '{item['source']}'; "
                            "update it with pip rather than overwriting packs_dir"
                        )
                    errors.append({"pack_id": item["pack_id"], "error": reason})
                    continue
                try:
                    inst = await app.install_ebpack_url(
                        item["download_url"],
                        expected_sha256=item.get("sha256") or "",
                        expected_pack_id=item["pack_id"],
                        overwrite=True,
                    )
                    applied.append(
                        {
                            "pack_id": item["pack_id"],
                            "from_version": item["installed_version"],
                            "to_version": inst.get("version", item["latest_version"]),
                            "signature_status": inst.get("signature_status", ""),
                        }
                    )
                except Exception as exc:
                    errors.append({"pack_id": item["pack_id"], "error": str(exc)})
            report["applied"] = applied
            report["errors"] = errors
            report["ok"] = len(errors) == 0
            return report
        finally:
            await app.shutdown()

    try:
        res = asyncio.run(_run())
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(res, indent=2))
    if not res.get("ok", True):
        raise SystemExit(1)


@cli.command("rollback-pack")
@click.argument("pack_id")
@click.option("--config", "config_path", default=DEFAULT_CONFIG, show_default=True)
def rollback_pack_cmd(pack_id: str, config_path: str) -> None:
    """Restore an upgraded directory Bridge Pack to its previous saved .ebpack snapshot."""
    p_cfg = Path(config_path)
    cfg = load_config(p_cfg) if p_cfg.is_file() else BridgeConfig()
    app = BridgeApp(
        cfg,
        config_path=p_cfg if p_cfg.is_file() else None,
        plugins=get_builtin_plugins(),
        discover_entrypoints=True,
        discover_directory_packs=True,
    )

    async def _run() -> dict[str, Any]:
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            return await app.rollback_pack(pack_id.strip())
        finally:
            await app.shutdown()

    try:
        res = asyncio.run(_run())
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(res, indent=2))


@cli.command("apply-recipe")
@click.argument("pack_id")
@click.argument("recipe_id")
@click.option("--config", "config_path", default=DEFAULT_CONFIG, show_default=True)
@click.option("--overwrite", is_flag=True, help="Overwrite existing templates/routes with same ID.")
@click.option(
    "--destination",
    "destination_id",
    default=None,
    help="Optional destination ID to bind to imported routes with no destination set.",
)
def apply_recipe_cmd(
    pack_id: str,
    recipe_id: str,
    config_path: str,
    overwrite: bool,
    destination_id: str | None,
) -> None:
    """Import a Bridge Pack's starter recipe (templates/routes) into config.yaml."""
    p_cfg = Path(config_path)
    if not p_cfg.is_file():
        raise click.ClickException(f"Config file '{p_cfg}' not found")
    cfg = load_config(p_cfg)
    app = BridgeApp(
        cfg,
        config_path=p_cfg,
        plugins=get_builtin_plugins(),
        discover_entrypoints=True,
    )

    async def _run() -> dict[str, Any]:
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            return await app.apply_pack_recipe(
                pack_id,
                recipe_id,
                overwrite=overwrite,
                destination_id=destination_id,
            )
        finally:
            await app.shutdown()

    try:
        res = asyncio.run(_run())
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(res, indent=2))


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


@cli.group("ai")
def ai_group() -> None:
    """Inspect, verify, or prompt an attached local or account-based AI orchestrator."""


@ai_group.command("status")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=Path("config.yaml"),
    show_default=True,
)
def ai_status(config_path: Path) -> None:
    """Show the configured AI model provider, mode, and available framework tools."""
    cfg = load_config(config_path)
    app = BridgeApp(cfg, config_path=config_path, plugins=[])
    click.echo(json.dumps(app.ai.get_status(), indent=2))


@ai_group.command("check")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=Path("config.yaml"),
    show_default=True,
)
def ai_check(config_path: Path) -> None:
    """Verify connectivity and credentials for the attached AI model provider."""
    cfg = load_config(config_path)
    app = BridgeApp(cfg, config_path=config_path, plugins=[])

    async def _run() -> dict[str, Any]:
        return await app.ai.check_connection()

    try:
        res = asyncio.run(_run())
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(res, indent=2))


@ai_group.command("models")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=Path("config.yaml"),
    show_default=True,
)
def ai_models(config_path: Path) -> None:
    """List models available from the configured local or account AI provider."""
    cfg = load_config(config_path)
    app = BridgeApp(cfg, config_path=config_path, plugins=[])

    async def _run() -> list[str]:
        return await app.ai.list_models()

    try:
        models = asyncio.run(_run())
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps({"provider": cfg.ai.provider, "models": models}, indent=2))


@ai_group.command("skills")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=Path("config.yaml"),
    show_default=True,
)
def ai_skills(config_path: Path) -> None:
    """List internal and authorized plugin/pack skills loaded into the AI Skills Library."""
    cfg = load_config(config_path)
    app = BridgeApp(
        cfg,
        config_path=config_path,
        plugins=get_builtin_plugins(),
        discover_entrypoints=True,
    )

    async def _run() -> dict[str, Any]:
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            return app.ai.list_skills(include_disabled=True, include_rejected=True)
        finally:
            await app.shutdown()

    try:
        res = asyncio.run(_run())
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(res, indent=2))


@ai_group.command("ask")
@click.argument("prompt")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=Path("config.yaml"),
    show_default=True,
)
@click.option(
    "--role",
    type=click.Choice(["member", "operator", "admin"], case_sensitive=False),
    default="admin",
    show_default=True,
    help="RBAC role context for the AI orchestrator session.",
)
@click.option("--json-out", is_flag=True, help="Print full JSON result including tool trace.")
def ai_ask(prompt: str, config_path: Path, role: str, json_out: bool) -> None:
    """Run a one-shot prompt through the attached AI Assistant / Orchestrator."""
    cfg = load_config(config_path)
    app = BridgeApp(
        cfg,
        config_path=config_path,
        plugins=get_builtin_plugins(),
        discover_entrypoints=True,
    )

    async def _run() -> dict[str, Any]:
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            turn = await app.ai.chat(prompt, user_role=role, username="cli")
            return turn.to_dict()
        finally:
            await app.shutdown()

    try:
        result = asyncio.run(_run())
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    if json_out:
        click.echo(json.dumps(result, indent=2))
    else:
        click.echo(result.get("reply", ""))
        proposals = result.get("proposals") or []
        if proposals:
            click.echo("\nPending Proposals (approve in Web Studio -> Assistant):")
            for p in proposals:
                click.echo(
                    f"  - [{p['proposal_id']}] {p['tool_name']}({json.dumps(p['arguments'])}) "
                    f"— {p['reason']}"
                )


@cli.command("backup")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=Path("config.yaml"),
    show_default=True,
)
@click.option(
    "-o",
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Output .zip path (default: edbridge-backup-YYYYMMDD-HHMMSSZ.zip).",
)
@click.option(
    "--include-env",
    is_flag=True,
    default=False,
    help="Also include the sibling .env secret file in the archive (excluded by default).",
)
def backup_cmd(config_path: Path, out_path: Path | None, include_env: bool) -> None:
    """Create a WAL-safe SQLite + config.yaml backup archive (.zip)."""
    from datetime import UTC, datetime

    from edbridge.core.backup import create_backup_archive

    db_path = _resolve_db_path(config_path)
    if out_path is None:
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
        out_path = Path(f"edbridge-backup-{stamp}.zip")
    try:
        manifest = create_backup_archive(
            config_path=config_path if config_path.is_file() else None,
            db_path=db_path,
            out_path=out_path,
            include_env=include_env,
        )
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps({"ok": True, "archive": str(out_path), "manifest": manifest}, indent=2))


@cli.command("restore")
@click.argument("archive_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=Path("config.yaml"),
    show_default=True,
    help="Target config.yaml path.",
)
@click.option(
    "--db-path",
    "db_path_opt",
    type=click.Path(path_type=Path),
    default=None,
    help="Override target SQLite database path (defaults to database_path from config.yaml).",
)
@click.option(
    "--restore-env",
    is_flag=True,
    default=False,
    help="Restore .env if present in the archive (skipped by default).",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Allow overwriting existing config.yaml / edbridge.db files.",
)
@click.option(
    "--inspect-only",
    is_flag=True,
    default=False,
    help="Validate archive checksums and manifest without writing files.",
)
def restore_cmd(
    archive_path: Path,
    config_path: Path,
    db_path_opt: Path | None,
    restore_env: bool,
    force: bool,
    inspect_only: bool,
) -> None:
    """Validate and atomically restore an ED-Bridge backup archive (.zip)."""
    from edbridge.core.backup import (
        inspect_backup_archive,
        resolve_restore_db_path,
        restore_backup_archive,
    )

    try:
        if inspect_only:
            manifest = inspect_backup_archive(archive_path)
            click.echo(json.dumps({"ok": True, "manifest": manifest}, indent=2))
            return

        db_target = resolve_restore_db_path(
            archive_path, config_path=config_path, db_path_opt=db_path_opt
        )
        result = restore_backup_archive(
            archive_path,
            config_path=config_path,
            db_path=db_target,
            restore_env=restore_env,
            force=force,
        )
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(result, indent=2))


@cli.command("diagnostics")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=Path("config.yaml"),
    show_default=True,
)
@click.option(
    "-o",
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Write scrubbed diagnostics JSON to a file instead of stdout.",
)
def diagnostics_cmd(config_path: Path, out_path: Path | None) -> None:
    """Export a secret-scrubbed diagnostics JSON bundle for troubleshooting."""
    from edbridge.core.backup import build_diagnostics_bundle

    cfg = load_config(config_path)
    app = BridgeApp(
        cfg,
        config_path=config_path if config_path.is_file() else None,
        plugins=get_builtin_plugins(),
        discover_entrypoints=True,
    )

    async def _run() -> dict[str, Any]:
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            return await build_diagnostics_bundle(app)
        finally:
            await app.shutdown()

    try:
        bundle = asyncio.run(_run())
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    rendered = json.dumps(bundle, indent=2)
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
        click.echo(json.dumps({"ok": True, "output": str(out_path)}, indent=2))
    else:
        click.echo(rendered)


if __name__ == "__main__":
    cli()
