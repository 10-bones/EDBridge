"""Build verifiable ED-Bridge release assets (.ebpack archives + SHA256SUMS.txt).

Stages each official Bridge Pack in an isolated temporary directory (so signing
never mutates the git working tree), validates EDMC companion parity, optionally
signs each pack with RFC 8032 Ed25519 (via ``--signing-key`` or the
``EDBRIDGE_PACK_SIGNING_KEY`` environment variable), builds deterministic
``.ebpack`` archives, stages optional extra artifacts (such as
``EDBridge-win64.zip`` and ``EDBridge.zip``), and writes ``SHA256SUMS.txt``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from edbridge.core.pack_catalog import (
    PackIndexDocument,
    PackIndexEntry,
    sign_pack_index,
    verify_pack_index_signature,
)
from edbridge.core.packs import (
    PACK_SIGNATURE_FILENAME,
    build_pack_archive,
    inspect_ebpack_bytes,
    load_pack_manifest,
    sign_pack_directory,
    verify_pack_directory,
)
from edbridge.core.security import compute_public_key_id

ROOT = Path(__file__).resolve().parent.parent

OFFICIAL_PACKS: tuple[tuple[str, Path], ...] = (
    ("edbridge-elite", Path("packages/edbridge-elite/src/edbridge_elite/pack")),
    ("edbridge-devops", Path("packages/edbridge-devops/src/edbridge_devops/pack")),
    ("edbridge-matrix", Path("packages/edbridge-matrix/src/edbridge_matrix/pack")),
)

EDMC_SOURCE_REL = Path("edmc_plugin/EDBridge")
EDMC_PACK_REL = Path("packages/edbridge-elite/src/edbridge_elite/pack/data/companions/edmc")

_IGNORED_NAMES = {"__pycache__", ".DS_Store", "Thumbs.db"}
_IGNORED_SUFFIXES = {".pyc", ".pyo", ".db", ".db-wal", ".db-shm", ".log"}


def _iter_clean_files(root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    if not root.is_dir():
        return files
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if any(part in _IGNORED_NAMES for part in rel_parts):
            continue
        if path.suffix.lower() in _IGNORED_SUFFIXES:
            continue
        files[path.relative_to(root).as_posix()] = path
    return files


def check_edmc_parity(repo_root: Path = ROOT) -> list[str]:
    """Verify edmc_plugin/EDBridge and the Elite pack's EDMC companion match byte-for-byte."""
    src_dir = repo_root / EDMC_SOURCE_REL
    pack_dir = repo_root / EDMC_PACK_REL
    errors: list[str] = []
    if not src_dir.is_dir():
        return [f"Missing EDMC source directory: {src_dir}"]
    if not pack_dir.is_dir():
        return [f"Missing Elite pack EDMC companion directory: {pack_dir}"]

    src_files = _iter_clean_files(src_dir)
    pack_files = _iter_clean_files(pack_dir)

    only_src = sorted(set(src_files) - set(pack_files))
    only_pack = sorted(set(pack_files) - set(src_files))
    for rel in only_src:
        errors.append(f"Only in {EDMC_SOURCE_REL.as_posix()}: {rel}")
    for rel in only_pack:
        errors.append(f"Only in {EDMC_PACK_REL.as_posix()}: {rel}")

    for rel in sorted(set(src_files) & set(pack_files)):
        a = src_files[rel].read_bytes()
        b = pack_files[rel].read_bytes()
        if a != b:
            errors.append(
                f"Content mismatch for '{rel}' "
                f"({EDMC_SOURCE_REL.as_posix()}={len(a)}B vs "
                f"{EDMC_PACK_REL.as_posix()}={len(b)}B)"
            )
    return errors


def _normalize_pem(raw_pem: str) -> str:
    cleaned = raw_pem.strip()
    if cleaned and "\\n" in cleaned and "\n" not in cleaned:
        cleaned = cleaned.replace("\\n", "\n")
    return cleaned + ("\n" if cleaned and not cleaned.endswith("\n") else "")


def derive_public_key_pem(private_key_pem: str | bytes) -> tuple[str, str]:
    """Return ``(public_key_pem, key_id)`` for an RFC 8032 Ed25519 private key PEM."""
    raw = (
        _normalize_pem(private_key_pem).encode("utf-8")
        if isinstance(private_key_pem, str)
        else bytes(private_key_pem)
    )
    priv = serialization.load_pem_private_key(raw, password=None)
    if not isinstance(priv, Ed25519PrivateKey):
        raise ValueError("Signing key must be an Ed25519 private key (RFC 8032)")
    pub_pem = (
        priv.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )
    return pub_pem, compute_public_key_id(pub_pem)


def _copy_clean_tree(src: Path, dst: Path) -> None:
    def _ignore(_dir: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        for name in names:
            if (
                name in _IGNORED_NAMES
                or name == PACK_SIGNATURE_FILENAME
                or Path(name).suffix.lower() in _IGNORED_SUFFIXES
            ):
                ignored.add(name)
        return ignored

    shutil.copytree(src, dst, ignore=_ignore)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_release_assets(
    *,
    out_dir: Path,
    repo_root: Path = ROOT,
    packs: tuple[tuple[str, Path], ...] = OFFICIAL_PACKS,
    extra_files: list[Path] | None = None,
    signing_key_pem: str | None = None,
    publisher: str = "ED-Bridge Official",
    public_key_filename: str = "edbridge-official.pub",
    index_base_url: str = "",
    catalog_name: str = "ED-Bridge Official Pack Catalog",
    skip_parity_check: bool = False,
    require_signed: bool = False,
) -> dict[str, Any]:
    """Build official ``.ebpack`` archives, optional extra artifacts, and ``SHA256SUMS.txt``."""
    if not skip_parity_check:
        drift = check_edmc_parity(repo_root)
        if drift:
            raise ValueError(
                "EDMC companion parity check failed:\n  - " + "\n  - ".join(drift)
            )

    out = out_dir.resolve()
    out.mkdir(parents=True, exist_ok=True)

    normalized_key = _normalize_pem(signing_key_pem or "")
    if require_signed and not normalized_key:
        raise ValueError(
            "Release signing key is required (--require-signed), but none was provided "
            "via --signing-key or EDBRIDGE_PACK_SIGNING_KEY."
        )
    pub_pem = ""
    key_id = ""
    if normalized_key:
        pub_pem, key_id = derive_public_key_pem(normalized_key)

    built_assets: list[Path] = []
    pack_reports: list[dict[str, Any]] = []
    index_entries: list[PackIndexEntry] = []

    with tempfile.TemporaryDirectory(prefix="edbridge_release_") as td:
        staging_root = Path(td)
        for asset_stem, rel_pack_dir in packs:
            src_pack = (repo_root / rel_pack_dir).resolve()
            if not src_pack.is_dir():
                raise FileNotFoundError(f"Pack directory not found: {src_pack}")

            staged_dir = staging_root / asset_stem
            _copy_clean_tree(src_pack, staged_dir)

            pre_check = verify_pack_directory(staged_dir, strict=False)
            if not pre_check.ok:
                raise RuntimeError(
                    f"Pack '{asset_stem}' failed verification: {'; '.join(pre_check.errors)}"
                )
            manifest = load_pack_manifest(staged_dir)

            if normalized_key:
                bundle = sign_pack_directory(staged_dir, normalized_key, publisher=publisher)
                (staged_dir / PACK_SIGNATURE_FILENAME).write_text(
                    bundle.model_dump_json(indent=2) + "\n",
                    encoding="utf-8",
                )
                post_check = verify_pack_directory(
                    staged_dir,
                    trusted_keys={key_id: pub_pem},
                    strict=True,
                )
                if not post_check.ok:
                    raise RuntimeError(
                        f"Signed pack '{asset_stem}' failed strict verification: "
                        f"{'; '.join(post_check.errors)}"
                    )

            archive_path, sha = build_pack_archive(staged_dir, out / f"{asset_stem}.ebpack")
            if normalized_key:
                archive_check = inspect_ebpack_bytes(
                    archive_path.read_bytes(),
                    trusted_keys={key_id: pub_pem},
                    strict=True,
                )
                if not archive_check.get("ok"):
                    raise RuntimeError(
                        f"Built archive '{archive_path.name}' failed strict verification: "
                        f"{archive_check.get('errors')}"
                    )
            built_assets.append(archive_path)
            pack_reports.append(
                {
                    "asset": archive_path.name,
                    "pack_id": pre_check.pack_id,
                    "version": pre_check.version,
                    "sha256": sha,
                    "signed": bool(normalized_key),
                    "key_id": key_id or None,
                }
            )
            base = index_base_url.strip().rstrip("/")
            dl_url = f"{base}/{archive_path.name}" if base else archive_path.name
            index_entries.append(
                PackIndexEntry(
                    pack_id=manifest.pack.pack_id,
                    name=manifest.pack.name,
                    version=manifest.pack.version,
                    description=manifest.pack.description,
                    author=manifest.pack.author,
                    license=manifest.pack.license,
                    min_core_version=manifest.pack.min_core_version,
                    homepage=manifest.pack.homepage,
                    tags=list(manifest.pack.tags),
                    download_url=dl_url,
                    sha256=sha,
                    publisher=publisher if normalized_key else manifest.pack.author,
                    key_id=key_id,
                    plugins=[p.plugin_id for p in manifest.server.plugins],
                    companions=[c.companion_id for c in manifest.data.companions],
                )
            )

    if normalized_key and pub_pem:
        pub_path = out / public_key_filename
        pub_path.write_text(pub_pem, encoding="utf-8")
        built_assets.append(pub_path)

    index_path: Path | None = None
    if index_base_url.strip():
        base = index_base_url.strip().rstrip("/")
        doc = PackIndexDocument(
            catalog_name=catalog_name,
            description="Official signed ED-Bridge Bridge Pack release catalog.",
            maintainer=publisher,
            updated_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            public_key_url=f"{base}/{public_key_filename}" if normalized_key else "",
            packs=index_entries,
        )
        if normalized_key:
            doc = sign_pack_index(doc, normalized_key, publisher=publisher)
            idx_status, idx_detail = verify_pack_index_signature(
                doc, trusted_keys={key_id: pub_pem}
            )
            if idx_status != "publisher_signed":
                raise RuntimeError(
                    f"Signed pack-index.json failed verification ({idx_status}): {idx_detail}"
                )
        index_path = out / "pack-index.json"
        index_path.write_text(doc.model_dump_json(indent=2) + "\n", encoding="utf-8")
        built_assets.append(index_path)

    for extra in extra_files or []:
        src = extra if extra.is_absolute() else (repo_root / extra)
        src = src.resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Extra release file not found: {src}")
        dest = out / src.name
        if src != dest:
            shutil.copy2(src, dest)
        if dest not in built_assets:
            built_assets.append(dest)

    # Write deterministic SHA256SUMS.txt covering all staged release assets
    unique_assets = sorted(
        {p.resolve() for p in built_assets if p.name != "SHA256SUMS.txt"},
        key=lambda p: p.name,
    )
    checksums: dict[str, str] = {}
    lines: list[str] = []
    for asset in unique_assets:
        digest = _sha256_file(asset)
        checksums[asset.name] = digest
        lines.append(f"{digest}  {asset.name}\n")

    sums_path = out / "SHA256SUMS.txt"
    sums_path.write_text("".join(lines), encoding="utf-8")

    return {
        "ok": True,
        "out_dir": str(out),
        "signed": bool(normalized_key),
        "key_id": key_id or None,
        "publisher": publisher if normalized_key else None,
        "packs": pack_reports,
        "pack_index": str(index_path) if index_path is not None else None,
        "checksums": checksums,
        "sha256sums": str(sums_path),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build official ED-Bridge .ebpack release archives and SHA256SUMS.txt"
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=ROOT / "dist" / "release",
        help="Destination directory for release assets (default: dist/release).",
    )
    parser.add_argument(
        "--signing-key",
        type=Path,
        default=None,
        help=(
            "Optional path to Ed25519 private key PEM. Falls back to "
            "EDBRIDGE_PACK_SIGNING_KEY environment variable when omitted."
        ),
    )
    parser.add_argument(
        "--publisher",
        default=os.environ.get("EDBRIDGE_PACK_PUBLISHER", "ED-Bridge Official"),
        help="Publisher name embedded in bridge-pack.sig.json when signing.",
    )
    parser.add_argument(
        "--extra-file",
        action="append",
        default=[],
        type=Path,
        help="Additional release file to stage into --out-dir and include in SHA256SUMS.txt.",
    )
    parser.add_argument(
        "--index-base-url",
        default="",
        help=(
            "Optional base download URL (e.g. GitHub Release download URL) used to "
            "emit a static pack-index.json catalog alongside the built .ebpack archives."
        ),
    )
    parser.add_argument(
        "--skip-parity-check",
        action="store_true",
        help="Skip EDMC companion byte-for-byte parity verification.",
    )
    parser.add_argument(
        "--require-signed",
        action="store_true",
        help="Fail the build if no Ed25519 signing key is provided or strict verification fails.",
    )
    args = parser.parse_args(argv)

    key_pem: str | None = None
    if args.signing_key is not None:
        key_pem = args.signing_key.read_text(encoding="utf-8")
    elif os.environ.get("EDBRIDGE_PACK_SIGNING_KEY", "").strip():
        key_pem = os.environ["EDBRIDGE_PACK_SIGNING_KEY"]

    try:
        result = build_release_assets(
            out_dir=args.out_dir,
            extra_files=args.extra_file,
            signing_key_pem=key_pem,
            publisher=args.publisher,
            index_base_url=args.index_base_url,
            skip_parity_check=args.skip_parity_check,
            require_signed=args.require_signed,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
