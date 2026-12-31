"""Plugin SDK, signing, key trust, schema export, and remote RPC CLI commands."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import click

from edbridge.interfaces.cli.common import (
    DEFAULT_CONFIG,
    _configure_logging,
    _resolve_db_path,
)
from edbridge.plugins import get_builtin_plugins


@click.command("verify-plugin")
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


@click.command("new-plugin")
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



@click.command("trust-plugin")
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


@click.command("keygen")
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


@click.command("sign-plugin")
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


@click.command("trust-key")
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


@click.command("export-schema")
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



@click.command("serve-plugin")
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


def register_plugin_commands(cli: click.Group) -> None:
    """Attach plugin management and signing commands to the root CLI group."""
    for cmd in (
        verify_plugin,
        new_plugin,
        trust_plugin,
        keygen,
        sign_plugin,
        trust_key,
        export_schema,
        serve_plugin,
    ):
        cli.add_command(cmd)
