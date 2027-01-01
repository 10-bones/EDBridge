"""AI orchestrator, backup/restore, and diagnostics CLI commands."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import click

from edbridge.core.app import BridgeApp
from edbridge.core.config import load_config
from edbridge.interfaces.cli.common import _resolve_db_path
from edbridge.plugins import get_builtin_plugins


@click.group("ai")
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


@click.command("backup")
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


@click.command("restore")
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


@click.command("diagnostics")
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


@click.group("security-profile")
def security_profile_group() -> None:
    """Inspect or apply tiered security presets (personal, shared, hardened)."""


@security_profile_group.command("show")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=Path("config.yaml"),
    show_default=True,
)
def security_profile_show(config_path: Path) -> None:
    """Show the currently detected security profile and available tiers."""
    from edbridge.core.security_profiles import list_security_profiles

    try:
        cfg = load_config(config_path)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(list_security_profiles(cfg), indent=2))


@security_profile_group.command("apply")
@click.argument(
    "profile",
    type=click.Choice(["personal", "shared", "hardened"], case_sensitive=False),
)
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=Path("config.yaml"),
    show_default=True,
)
@click.option(
    "--keep-auth-mode",
    is_flag=True,
    default=False,
    help="Apply all profile hardening without changing interfaces.http.auth_mode.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Allow switching to remote auth before an admin or bootstrap token exists.",
)
def security_profile_apply(
    profile: str, config_path: Path, keep_auth_mode: bool, force: bool
) -> None:
    """Apply a tiered security preset atomically to config.yaml."""
    import os

    from edbridge.core.auth import validate_http_deployment_security
    from edbridge.core.config import BridgeConfig, expand_env_tree
    from edbridge.core.config_manager import ConfigManager
    from edbridge.core.security_profiles import (
        apply_security_profile_to_raw,
        detect_security_profile,
    )
    from edbridge.core.state import StateStore

    if not config_path.is_file():
        raise click.ClickException(f"Configuration file not found: {config_path}")

    try:
        mgr = ConfigManager(config_path)
        raw = mgr.read_raw()
        prev_cfg = load_config(config_path)
        spec = apply_security_profile_to_raw(raw, profile, keep_auth_mode=keep_auth_mode)
        candidate_cfg = BridgeConfig.model_validate(expand_env_tree(raw))

        async def _has_admin() -> bool:
            raw_db = candidate_cfg.app.database_path
            if raw_db == ":memory:":
                return False
            db_path = Path(raw_db)
            if not db_path.is_absolute():
                db_path = config_path.parent / db_path
            if not db_path.exists():
                return False
            st = StateStore(db_path)
            await st.initialize()
            try:
                return await st.has_any_admin()
            finally:
                await st.close()

        has_admin = asyncio.run(_has_admin())
        setup_tok = bool(os.environ.get("EDBRIDGE_SETUP_TOKEN", "").strip())
        eff_tok = (candidate_cfg.interfaces.http.api_token or "").strip()
        proxy_admin = candidate_cfg.has_configured_proxy_sso_admin()

        if not force:
            if (
                not keep_auth_mode
                and candidate_cfg.interfaces.http.auth_mode == "remote"
                and prev_cfg.interfaces.http.auth_mode != "remote"
                and not has_admin
                and not eff_tok
                and not setup_tok
                and not proxy_admin
            ):
                raise ValueError(
                    f"Refusing to switch to '{spec.profile_id}' (remote auth) without an "
                    "existing admin user, EDBRIDGE_SETUP_TOKEN, or api_token "
                    "(pass --keep-auth-mode or --force to override)."
                )
            validate_http_deployment_security(
                host=candidate_cfg.interfaces.http.host,
                auth_mode=candidate_cfg.interfaces.http.auth_mode,
                api_token=eff_tok,
                has_admin=has_admin,
                setup_token_configured=setup_tok,
                proxy_sso_admin_configured=proxy_admin,
            )

        new_cfg = mgr.save_raw(raw)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(
        json.dumps(
            {
                "ok": True,
                "applied_profile": spec.profile_id,
                "active_profile": detect_security_profile(new_cfg),
                "config": str(config_path),
            },
            indent=2,
        )
    )


def register_ops_commands(cli: click.Group) -> None:
    """Attach AI, backup/restore, diagnostics, and security-profile commands to the CLI."""
    for cmd in (ai_group, backup_cmd, restore_cmd, diagnostics_cmd, security_profile_group):
        cli.add_command(cmd)
