"""WAL-safe SQLite backup/restore archives and secret-scrubbed diagnostics bundles."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from edbridge import __version__
from edbridge.core.config_manager import MASK_SENTINEL, mask_secrets

if TYPE_CHECKING:
    from edbridge.core.app import BridgeApp

BACKUP_FORMAT_VERSION = "1.0"
BACKUP_MANIFEST_FILENAME = "backup-manifest.json"
MAX_BACKUP_ARCHIVE_BYTES = 256 * 1024 * 1024  # 256 MiB total decompressed cap
_ALLOWED_BACKUP_MEMBERS = frozenset(
    {BACKUP_MANIFEST_FILENAME, "edbridge.db", "config.yaml", ".env"}
)
_SYMLINK_MODE = 0o120000
_FILE_TYPE_MASK = 0o170000

_SCRUB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Discord webhooks (with or without canary/ptb subdomains)
    (
        re.compile(
            r"https?://(?:[a-z0-9-]+\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/[^\s\"'<>]+",
            re.IGNORECASE,
        ),
        "https://discord.com/api/webhooks/[REDACTED]",
    ),
    # Slack incoming webhooks
    (
        re.compile(r"https?://hooks\.slack\.com/services/[^\s\"'<>]+", re.IGNORECASE),
        "https://hooks.slack.com/services/[REDACTED]",
    ),
    # Telegram Bot API URLs containing bot token
    (
        re.compile(r"(https?://api\.telegram\.org/bot)[^\s/\"'<>]+", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
    # HTTP Authorization headers or inline Bearer / Bot / Basic credentials
    (
        re.compile(r"\b(Bearer|Bot|Basic)\s+[A-Za-z0-9._~+/=-]{8,}\b", re.IGNORECASE),
        r"\1 [REDACTED]",
    ),
    # URL userinfo credentials (https://user:pass@host)
    (
        re.compile(r"(https?://)([^/@\s]+)@"),
        rf"\1{MASK_SENTINEL}@",
    ),
    # Sensitive query string parameters
    (
        re.compile(
            r"([?&](?:api_?key|token|access_token|secret|key|password|auth|sig|signature)=)[^&\s\"'<>]+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # Sensitive inline key=value or key: value assignments in error traces
    (
        re.compile(
            r"\b((?:api_?key|api_?token|bot_?token|ingest_?token|metrics_?token|webhook_?secret|"
            r"signing_?secret|client_?secret|access_?token|auth_?token|password|"
            r"smtp_?password|app_?password|private_?key)\s*[:=]\s*)['\"]?[^\s,'\"}\]]+['\"]?",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
)


def scrub_diagnostics_text(value: str) -> str:
    """Redact credentials, tokens, and webhook URLs from arbitrary diagnostic strings."""
    out = value
    for pattern, repl in _SCRUB_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def scrub_diagnostics_tree(obj: Any) -> Any:
    """Recursively mask structured secret fields and scrub embedded URL/token strings."""
    masked = mask_secrets(obj)
    return _scrub_strings_recursive(masked)


def _scrub_strings_recursive(obj: Any) -> Any:
    if isinstance(obj, str):
        return scrub_diagnostics_text(obj)
    if isinstance(obj, dict):
        return {k: _scrub_strings_recursive(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_strings_recursive(item) for item in obj]
    return obj


def _sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _check_sqlite_integrity(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        row = conn.execute("PRAGMA integrity_check;").fetchone()
        result = str(row[0]) if row else ""
        if result.lower() != "ok":
            raise ValueError(f"SQLite integrity check failed for {db_path.name}: {result}")
    finally:
        conn.close()


def snapshot_sqlite_db(src_db: Path, dst_db: Path) -> None:
    """Take a WAL-safe online snapshot of ``src_db`` into ``dst_db`` via SQLite's backup API."""
    if not src_db.is_file():
        raise FileNotFoundError(f"SQLite database not found: {src_db}")
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    if dst_db.exists():
        dst_db.unlink()

    # Open read-only URI when possible so active WAL writers are never blocked or modified.
    resolved = src_db.resolve()
    uri_path = quote(resolved.as_posix(), safe="/:")
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        try:
            src_conn = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=15.0)
        except sqlite3.OperationalError:
            src_conn = sqlite3.connect(str(resolved), timeout=15.0)
        dst_conn = sqlite3.connect(str(dst_db), timeout=15.0)
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    _check_sqlite_integrity(dst_db)


def create_backup_archive(
    *,
    config_path: Path | None,
    db_path: Path | str,
    out_path: Path,
    include_env: bool = False,
) -> dict[str, Any]:
    """Create a WAL-safe, SHA-256-verified backup ZIP archive.

    Includes ``edbridge.db`` (online SQLite snapshot) and ``config.yaml`` (when present).
    ``.env`` is excluded by default and included ONLY when ``include_env=True``.
    """
    db_str = str(db_path)
    if db_str == ":memory:":
        raise ValueError("Cannot back up an in-memory SQLite database")

    src_db = Path(db_str)
    if not src_db.is_file():
        raise FileNotFoundError(f"SQLite database not found: {src_db}")

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="edbridge-backup-") as tmpdir:
        stage = Path(tmpdir)
        staged_files: dict[str, Path] = {}

        # 1. Online WAL-safe SQLite snapshot
        staged_db = stage / "edbridge.db"
        snapshot_sqlite_db(src_db, staged_db)
        staged_files["edbridge.db"] = staged_db

        # 2. config.yaml (with ${ENV_VAR} placeholders intact)
        if config_path is not None and Path(config_path).is_file():
            staged_cfg = stage / "config.yaml"
            shutil.copy2(Path(config_path), staged_cfg)
            staged_files["config.yaml"] = staged_cfg

        # 3. Optional .env (strictly opt-in via CLI --include-env)
        env_included = False
        if include_env and config_path is not None:
            env_src = Path(config_path).parent / ".env"
            if env_src.is_file():
                staged_env = stage / ".env"
                shutil.copy2(env_src, staged_env)
                staged_files[".env"] = staged_env
                env_included = True

        # 4. Build SHA-256 manifest
        files_meta: dict[str, dict[str, Any]] = {}
        for name, fpath in sorted(staged_files.items()):
            digest, size = _sha256_file(fpath)
            files_meta[name] = {"sha256": digest, "size": size}

        manifest: dict[str, Any] = {
            "format_version": BACKUP_FORMAT_VERSION,
            "edbridge_version": __version__,
            "created_at": datetime.now(UTC).isoformat(),
            "includes_env": env_included,
            "files": files_meta,
        }
        manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")

        # 5. Write ZIP atomically
        tmp_zip = out_path.with_name(f".{out_path.name}.tmp")
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(BACKUP_MANIFEST_FILENAME, manifest_bytes)
                for name, fpath in sorted(staged_files.items()):
                    zf.write(fpath, arcname=name)
            os.replace(tmp_zip, out_path)
        except BaseException:
            tmp_zip.unlink(missing_ok=True)
            raise

    return manifest


def create_backup_bytes(
    *,
    config_path: Path | None,
    db_path: Path | str,
    include_env: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Create a WAL-safe backup ZIP archive and return ``(zip_bytes, manifest)``."""
    with tempfile.TemporaryDirectory(prefix="edbridge-backup-bytes-") as tmpdir:
        archive_path = Path(tmpdir) / "backup.zip"
        manifest = create_backup_archive(
            config_path=config_path,
            db_path=db_path,
            out_path=archive_path,
            include_env=include_env,
        )
        return archive_path.read_bytes(), manifest


def _validate_member_name(name: str) -> str:
    if not name or "\\" in name or name.startswith("/") or ":" in name:
        raise ValueError(f"Unsafe backup archive entry path: {name!r}")
    parts = Path(name).parts
    if any(p in ("..", "", "/") for p in parts) or len(parts) != 1:
        raise ValueError(f"Unsafe backup archive entry path: {name!r}")
    if name not in _ALLOWED_BACKUP_MEMBERS:
        raise ValueError(f"Unexpected entry in backup archive: {name!r}")
    return name


def _read_bounded_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo, remaining: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as fh:
        while block := fh.read(65536):
            total += len(block)
            if total > remaining:
                raise ValueError(
                    f"Backup archive exceeds maximum uncompressed size "
                    f"({MAX_BACKUP_ARCHIVE_BYTES} bytes)"
                )
            chunks.append(block)
    return b"".join(chunks)


def inspect_backup_archive(archive_path: Path) -> dict[str, Any]:
    """Validate backup archive safety, manifest schema, and SHA-256 checksums."""
    archive_path = Path(archive_path)
    if not archive_path.is_file():
        raise FileNotFoundError(f"Backup archive not found: {archive_path}")

    with zipfile.ZipFile(archive_path, "r") as zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError("Backup archive is empty")

        seen: set[str] = set()
        remaining = MAX_BACKUP_ARCHIVE_BYTES
        payloads: dict[str, bytes] = {}
        for info in infos:
            if info.is_dir():
                raise ValueError(f"Unexpected directory in backup archive: {info.filename!r}")
            mode = (info.external_attr >> 16) & _FILE_TYPE_MASK
            if mode == _SYMLINK_MODE:
                raise ValueError(f"Symlink entry forbidden in backup archive: {info.filename!r}")
            name = _validate_member_name(info.filename)
            if name in seen:
                raise ValueError(f"Duplicate entry in backup archive: {name!r}")
            seen.add(name)
            data = _read_bounded_member(zf, info, remaining)
            remaining -= len(data)
            payloads[name] = data

    if BACKUP_MANIFEST_FILENAME not in payloads:
        raise ValueError(f"Backup archive is missing {BACKUP_MANIFEST_FILENAME}")

    try:
        manifest = json.loads(payloads[BACKUP_MANIFEST_FILENAME].decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid {BACKUP_MANIFEST_FILENAME}: {exc}") from exc

    if not isinstance(manifest, dict):
        raise ValueError("Backup manifest must be a JSON object")
    if str(manifest.get("format_version") or "") != BACKUP_FORMAT_VERSION:
        raise ValueError(
            f"Unsupported backup format_version: {manifest.get('format_version')!r}"
        )

    files_meta = manifest.get("files")
    if not isinstance(files_meta, dict) or not files_meta:
        raise ValueError("Backup manifest 'files' must be a non-empty object")

    expected_names = set(files_meta.keys())
    actual_payload_names = set(payloads.keys()) - {BACKUP_MANIFEST_FILENAME}
    if expected_names != actual_payload_names:
        missing = sorted(expected_names - actual_payload_names)
        extra = sorted(actual_payload_names - expected_names)
        raise ValueError(
            f"Backup archive entries mismatch manifest (missing={missing}, extra={extra})"
        )

    for name, meta in files_meta.items():
        if not isinstance(meta, dict):
            raise ValueError(f"Invalid manifest metadata for {name!r}")
        expected_sha = str(meta.get("sha256") or "").strip().lower()
        expected_size = int(meta.get("size", -1))
        raw = payloads[name]
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != expected_sha or len(raw) != expected_size:
            raise ValueError(
                f"Checksum or size mismatch for {name!r}: expected {expected_sha} "
                f"({expected_size} bytes), got {actual_sha} ({len(raw)} bytes)"
            )

    return manifest


def _atomic_install(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.restore.tmp")
    shutil.copy2(src, tmp)
    try:
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def resolve_restore_db_path(
    archive_path: Path,
    *,
    config_path: Path,
    db_path_opt: Path | None = None,
) -> Path:
    """Resolve target SQLite DB path for restore (works on fresh hosts without config.yaml)."""
    if db_path_opt is not None:
        if str(db_path_opt) == ":memory:":
            raise ValueError("Cannot restore a backup into an in-memory SQLite database")
        return db_path_opt

    import yaml

    raw_db: str | None = None
    if config_path.is_file():
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if isinstance(data, dict):
            app_sec = data.get("app")
            if isinstance(app_sec, dict) and app_sec.get("database_path"):
                raw_db = str(app_sec["database_path"])
    else:
        manifest = inspect_backup_archive(archive_path)
        if "config.yaml" in manifest.get("files", {}):
            with zipfile.ZipFile(archive_path, "r") as zf:
                cfg_bytes = _read_bounded_member(
                    zf, zf.getinfo("config.yaml"), MAX_BACKUP_ARCHIVE_BYTES
                )
            data = yaml.safe_load(cfg_bytes.decode("utf-8")) or {}
            if isinstance(data, dict):
                app_sec = data.get("app")
                if isinstance(app_sec, dict) and app_sec.get("database_path"):
                    raw_db = str(app_sec["database_path"])

    if not raw_db:
        raw_db = "data/edbridge.db"
    if raw_db == ":memory:":
        raise ValueError("Cannot restore a backup into an in-memory SQLite database")
    candidate = Path(raw_db)
    return candidate if candidate.is_absolute() else (config_path.parent / candidate)


def restore_backup_archive(
    archive_path: Path,
    *,
    config_path: Path | None,
    db_path: Path,
    restore_env: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Validate and atomically restore an ED-Bridge backup archive.

    Verifies SHA-256 digests and SQLite ``PRAGMA integrity_check`` in a staging directory
    before replacing any destination files. Refuses to overwrite existing files unless
    ``force=True``. Cleans stale ``-wal`` / ``-shm`` sidecar files after replacing SQLite.
    """
    manifest = inspect_backup_archive(archive_path)
    files_meta: dict[str, Any] = manifest["files"]

    # Determine restore plan
    plan: list[tuple[str, Path]] = []
    skipped: list[str] = []

    if "edbridge.db" in files_meta:
        plan.append(("edbridge.db", Path(db_path)))
    if "config.yaml" in files_meta:
        if config_path is not None:
            plan.append(("config.yaml", Path(config_path)))
        else:
            skipped.append("config.yaml")
    if ".env" in files_meta:
        if restore_env and config_path is not None:
            plan.append((".env", Path(config_path).parent / ".env"))
        else:
            skipped.append(".env")

    if not force:
        collisions = [str(dst) for _name, dst in plan if dst.exists()]
        if collisions:
            raise FileExistsError(
                "Refusing to overwrite existing file(s) without --force: "
                + ", ".join(collisions)
            )

    with tempfile.TemporaryDirectory(prefix="edbridge-restore-") as tmpdir:
        stage = Path(tmpdir)
        with zipfile.ZipFile(archive_path, "r") as zf:
            for name, _dst in plan:
                info = zf.getinfo(name)
                raw = _read_bounded_member(zf, info, MAX_BACKUP_ARCHIVE_BYTES)
                (stage / name).write_bytes(raw)

        # Verify SQLite integrity before touching live files
        staged_db = stage / "edbridge.db"
        if staged_db.is_file():
            _check_sqlite_integrity(staged_db)

        restored: dict[str, str] = {}
        for name, dst in plan:
            _atomic_install(stage / name, dst)
            restored[name] = str(dst)
            if name == "edbridge.db":
                # Remove stale WAL/SHM sidecars so SQLite never replays old WAL frames
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(f"{dst}{suffix}")
                    sidecar.unlink(missing_ok=True)

    return {
        "ok": True,
        "restored_files": restored,
        "skipped_files": skipped,
        "manifest": manifest,
    }


async def build_diagnostics_bundle(bridge: BridgeApp) -> dict[str, Any]:
    """Build a secret-scrubbed JSON diagnostics report suitable for bug reports."""
    status = bridge.get_status()
    db_path_str = bridge.state.db_path
    is_memory = db_path_str == ":memory:"
    db_info: dict[str, Any] = {
        "is_memory": is_memory,
        "filename": ":memory:" if is_memory else Path(db_path_str).name,
        "size_bytes": 0,
        "wal_size_bytes": 0,
    }
    if not is_memory:
        p = Path(db_path_str)
        if p.is_file():
            db_info["size_bytes"] = p.stat().st_size
        wal_p = Path(f"{db_path_str}-wal")
        if wal_p.is_file():
            db_info["wal_size_bytes"] = wal_p.stat().st_size

    # Outbox counts & scrubbed recent failures
    outbox_counts = await bridge.refresh_outbox_counts()
    recent_failed_outbox = await bridge.list_delivery_outbox(
        statuses=["pending", "dead_letter", "uncertain"], limit=25
    )
    sanitized_outbox = [
        {
            "delivery_id": item.get("delivery_id"),
            "route_id": item.get("route_id"),
            "destination_id": item.get("destination_id"),
            "status": item.get("status"),
            "attempts": item.get("attempts"),
            "max_attempts": item.get("max_attempts"),
            "next_retry_at": item.get("next_retry_at"),
            "last_error": scrub_diagnostics_text(str(item.get("last_error") or "")),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        }
        for item in recent_failed_outbox
    ]

    # Recent run history (scrubbed)
    recent_runs_raw = await bridge.state.get_run_history(limit=25)
    sanitized_runs = [
        {
            "run_id": r.get("run_id"),
            "route_id": r.get("route_id"),
            "trigger_mode": r.get("trigger_mode"),
            "status": r.get("status"),
            "events_in": r.get("events_in"),
            "messages_out": r.get("messages_out"),
            "duration_ms": r.get("duration_ms"),
            "error": scrub_diagnostics_text(str(r.get("error") or "")) if r.get("error") else None,
            "created_at": r.get("created_at"),
        }
        for r in recent_runs_raw
    ]

    # Trusted publisher key fingerprints (public metadata only — never PEM/private keys)
    trusted_pubs_raw = await bridge.state.list_trusted_publishers()
    trusted_pubs = [
        {
            "key_id": p.get("key_id"),
            "publisher": p.get("publisher"),
            "added_at": p.get("added_at"),
        }
        for p in trusted_pubs_raw
    ]

    # Plugins & alignment
    plugins_summary = [
        {
            "plugin_id": p.get("plugin_id"),
            "version": p.get("version"),
            "enabled": p.get("enabled"),
            "isolation": p.get("isolation"),
            "trust": p.get("trust"),
        }
        for p in bridge.list_plugins()
    ]

    packs_summary = [
        {
            "pack_id": pk.get("pack_id"),
            "name": pk.get("name"),
            "version": pk.get("version"),
            "source": pk.get("source"),
            "signature_status": pk.get("signature_status"),
            "tree_sha256": pk.get("tree_sha256"),
        }
        for pk in bridge.packs.serialize_catalog()
    ]

    # Masked config snapshot (prefer raw YAML with ${ENV_VAR} placeholders when available)
    if bridge.config_manager is not None and bridge.config_path and bridge.config_path.is_file():
        cfg_masked = bridge.config_manager.read_masked()
    else:
        cfg_masked = mask_secrets(bridge.config.model_dump(mode="json"))

    bundle: dict[str, Any] = {
        "format_version": BACKUP_FORMAT_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "edbridge_version": __version__,
        "runtime": {
            "python_version": platform.python_version(),
            "platform": platform.system(),
            "platform_release": platform.release(),
            "machine": platform.machine(),
        },
        "status": status,
        "database": db_info,
        "security": {
            "auth_mode": bridge.config.interfaces.http.auth_mode,
            "plugin_trust_mode": bridge.config.app.plugin_trust_mode,
            "require_signed_bus": bridge.config.app.require_signed_bus,
            "pack_catalog_urls": list(bridge.config.app.pack_catalog_urls),
            "network": bridge.config.app.network.model_dump(mode="json"),
            "effective_network": bridge.config.effective_network_policy().model_dump(mode="json"),
            "trusted_publishers": trusted_pubs,
        },
        "plugins": plugins_summary,
        "packs": packs_summary,
        "outbox": {
            "counts": outbox_counts,
            "recent_non_succeeded": sanitized_outbox,
        },
        "recent_runs": sanitized_runs,
        "config_masked": cfg_masked,
    }
    return scrub_diagnostics_tree(bundle)
