"""Bridge Pack authoring, verification, signing, install, and update CLI commands."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path
from typing import Any

import click

from edbridge.core.app import BridgeApp
from edbridge.core.config import BridgeConfig, load_config
from edbridge.interfaces.cli.common import (
    DEFAULT_CONFIG,
)
from edbridge.plugins import get_builtin_plugins


@click.command("new-pack")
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


@click.command("verify-pack")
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


@click.command("sign-pack")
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


@click.command("build-pack")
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


@click.command("packs")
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


@click.command("install-pack")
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


@click.command("update-packs")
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


@click.command("rollback-pack")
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


@click.command("apply-recipe")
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


def register_pack_commands(cli: click.Group) -> None:
    """Attach Bridge Pack lifecycle commands to the root CLI group."""
    for cmd in (
        new_pack,
        verify_pack,
        sign_pack,
        build_pack,
        list_packs_cmd,
        install_pack_cmd,
        update_packs_cmd,
        rollback_pack_cmd,
        apply_recipe_cmd,
    ):
        cli.add_command(cmd)
