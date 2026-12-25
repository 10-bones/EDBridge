"""Published Bridge Pack format (v1.0): manifest, registry, companions, and Ed25519 signing.

A Bridge Pack bundles related **server-side** resources (plugins, sandboxed Studio UI tabs
and editors, starter recipes), **data-side** resources (downloadable client companions,
external artifact/API descriptors, shared event payload schemas, per-member provisioning
templates), and **domain overrides** (branding, vocabulary, member profile schema) into a
single versioned, JSON-Schema-validated, cryptographically signable package.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib
import importlib.metadata
import io
import json
import logging
import re
import shutil
import tempfile
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import BaseModel, Field, field_validator

from edbridge.core.manifest import (
    StudioEditorSpec,
    parse_api_version,
    parse_semver,
)
from edbridge.core.security import compute_public_key_id

logger = logging.getLogger(__name__)

PACK_API_VERSION = "1.0"
SUPPORTED_PACK_API_MAJORS = {1}
PACK_MANIFEST_FILENAME = "bridge-pack.yaml"
PACK_SIGNATURE_FILENAME = "bridge-pack.sig.json"
PACK_ENTRYPOINT_GROUP = "edbridge.packs"

_SLUG_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
_EXCLUDED_DIR_NAMES = frozenset({"__pycache__", ".git", ".pytest_cache", ".mypy_cache", ".venv"})
_EXCLUDED_SUFFIXES = frozenset({".pyc", ".pyo"})
_ZIP_FIXED_TIME = (2025, 1, 1, 0, 0, 0)
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
MAX_EBPACK_BYTES = 25 * 1024 * 1024
MAX_EBPACK_FILES = 1000
MAX_EBPACK_FILE_BYTES = 10 * 1024 * 1024
MAX_EBPACK_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
_EXTRACT_CHUNK_BYTES = 64 * 1024


def _canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def _safe_rel_path(base_dir: Path, rel: str) -> Path | None:
    """Resolve ``rel`` inside ``base_dir``, rejecting traversal, ADS, and Windows device names."""
    raw = (rel or "").strip()
    if not raw or "\x00" in raw or any(ord(ch) < 32 for ch in raw):
        return None
    if raw.startswith(("/", "\\")):
        return None
    clean = raw.replace("\\", "/")
    parts = [p for p in clean.split("/") if p != ""]
    if not parts:
        return None
    for part in parts:
        if part in {".", ".."}:
            return None
        # Reject NTFS Alternate Data Streams / drive-letter prefixes and trailing dots/spaces
        if ":" in part or part.endswith((".", " ")):
            return None
        stem = part.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED_NAMES:
            return None
    base_resolved = base_dir.resolve()
    joined = base_resolved.joinpath(*parts)
    # Reject symlinks anywhere along the existing path components
    cur = base_resolved
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            return None
    candidate = joined.resolve()
    if not candidate.is_relative_to(base_resolved):
        return None
    return candidate


# --- Published Pack Manifest Schema Models (v1.0) ---


class PackMetadata(BaseModel):
    """Identity, compatibility, and discovery metadata for a Bridge Pack."""

    pack_id: str
    name: str
    version: str = "0.1.0"
    min_core_version: str = "0.1.0"
    description: str = ""
    author: str = ""
    license: str = "MIT"
    homepage: str = ""
    repository: str = ""
    tags: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)

    @field_validator("pack_id")
    @classmethod
    def _check_pack_id(cls, value: str) -> str:
        if not _SLUG_RE.match(value):
            raise ValueError(
                f"pack_id '{value}' must start with a lowercase letter and contain only "
                "a-z, 0-9, '_', '.', or '-'"
            )
        return value

    @field_validator("version", "min_core_version")
    @classmethod
    def _check_semver(cls, value: str) -> str:
        parse_semver(value)
        return value


class PackBrandingSpec(BaseModel):
    """Optional Studio shell branding override contributed by a domain pack."""

    app_title: str = ""
    subtitle: str = ""
    accent_color: str = ""
    logo_asset: str = ""


class PackOverridesSpec(BaseModel):
    """Domain-layer overrides layered on top of neutral Core defaults."""

    priority: int = 50
    branding: PackBrandingSpec = Field(default_factory=PackBrandingSpec)
    vocabulary: dict[str, str] = Field(default_factory=dict)
    member_profile_schema: dict[str, Any] = Field(default_factory=dict)
    assistant_context: str = ""


class PackPluginRef(BaseModel):
    """Reference to a discrete BridgePlugin bundled inside ``server/plugins/``."""

    plugin_id: str
    isolation: Literal["in_process", "subprocess", "remote"] = "in_process"
    spec: str = ""
    command: list[str] = Field(default_factory=list)
    default_endpoint: str = ""
    enabled_by_default: bool = True

    @field_validator("plugin_id")
    @classmethod
    def _check_plugin_id(cls, value: str) -> str:
        if not _SLUG_RE.match(value):
            raise ValueError(f"Invalid plugin_id '{value}'")
        return value


class PackStudioTabSpec(BaseModel):
    """Sandboxed Studio UI tab contributed by a Bridge Pack."""

    tab_id: str
    label: str
    icon: str = "box"
    entry_asset: str = ""
    description: str = ""
    required_plugin: str = ""
    required_permission: str = ""


class PackSkillSpec(BaseModel):
    """AI skill (SKILL.md) bundled inside ``server/skills/`` of a Bridge Pack."""

    skill_id: str
    file: str
    required_plugin: str = ""
    description: str = ""


class PackServerResources(BaseModel):
    """Server-side resources hosted or executed by Bridge Core."""

    plugins: list[PackPluginRef] = Field(default_factory=list)
    studio_tabs: list[PackStudioTabSpec] = Field(default_factory=list)
    studio_editors: list[StudioEditorSpec] = Field(default_factory=list)
    skills: list[PackSkillSpec] = Field(default_factory=list)


class CompanionProvisioningSpec(BaseModel):
    """Template for generating a separate per-member configuration file alongside a companion."""

    config_filename: str = "bridge_client_config.json"
    template: str = ""
    description: str = ""


class PackCompanionSpec(BaseModel):
    """Downloadable data-side / client-side companion plugin or agent."""

    companion_id: str
    name: str
    description: str = ""
    target_host: str = ""
    target_host_versions: str = ""
    platforms: list[str] = Field(default_factory=lambda: ["windows", "linux", "macos"])
    source_dir: str
    archive_root_name: str = ""
    package_format: Literal["zip", "single_file"] = "zip"
    ingestor_target_type: str = ""
    protocol: str = "cloudevents+standard-webhooks"
    provisioning: CompanionProvisioningSpec | None = None
    install_steps: list[str] = Field(default_factory=list)

    @field_validator("companion_id")
    @classmethod
    def _check_companion_id(cls, value: str) -> str:
        if not _SLUG_RE.match(value):
            raise ValueError(f"Invalid companion_id '{value}'")
        return value


class PackArtifactSpec(BaseModel):
    """Declarative specification of an external file, local directory, or HTTP API artifact."""

    artifact_id: str
    kind: Literal["local_directory", "http_api", "host_plugin_api", "file_glob"]
    name: str
    description: str = ""
    default_paths: dict[str, str] = Field(default_factory=dict)
    allowed_hosts: list[str] = Field(default_factory=list)
    consumed_by_plugin: str = ""

    @field_validator("artifact_id")
    @classmethod
    def _check_artifact_id(cls, value: str) -> str:
        if not _SLUG_RE.match(value):
            raise ValueError(f"Invalid artifact_id '{value}'")
        return value


class PackDataResources(BaseModel):
    """Data-side / client-side companions, external artifact descriptors, and event schemas."""

    companions: list[PackCompanionSpec] = Field(default_factory=list)
    artifacts: list[PackArtifactSpec] = Field(default_factory=list)
    event_schemas: dict[str, str] = Field(default_factory=dict)


class PackRecipeSpec(BaseModel):
    """Composable starter route/template blueprint bundled with a pack."""

    recipe_id: str
    name: str
    description: str = ""
    file: str

    @field_validator("recipe_id")
    @classmethod
    def _check_recipe_id(cls, value: str) -> str:
        if not _SLUG_RE.match(value):
            raise ValueError(f"Invalid recipe_id '{value}'")
        return value


class PackManifest(BaseModel):
    """Published top-level manifest schema for ``bridge-pack.yaml`` (v1.0)."""

    api_version: str = PACK_API_VERSION
    pack: PackMetadata
    overrides: PackOverridesSpec = Field(default_factory=PackOverridesSpec)
    server: PackServerResources = Field(default_factory=PackServerResources)
    data: PackDataResources = Field(default_factory=PackDataResources)
    recipes: list[PackRecipeSpec] = Field(default_factory=list)

    @field_validator("api_version")
    @classmethod
    def _check_api_version(cls, value: str) -> str:
        major, _minor = parse_api_version(value)
        if major not in SUPPORTED_PACK_API_MAJORS:
            raise ValueError(
                f"Unsupported pack api_version '{value}' "
                f"(supported majors: {sorted(SUPPORTED_PACK_API_MAJORS)})"
            )
        return value


class PackSignatureBundle(BaseModel):
    """Detached RFC 8032 Ed25519 signature envelope (``bridge-pack.sig.json``)."""

    specversion: str = "1.0"
    algorithm: str = "Ed25519"
    key_id: str
    publisher: str
    pack_id: str
    version: str
    api_version: str
    tree_sha256: str
    manifest_sha256: str
    signed_at: str
    signature: str


# --- Hashing, Signing & Archive Packaging ---


def iter_pack_files(pack_dir: Path) -> list[Path]:
    """Return deterministic content files inside ``pack_dir`` (sorted by POSIX path)."""
    root = pack_dir.resolve()
    files: list[Path] = []
    for p in root.rglob("*"):
        if p.is_symlink():
            continue
        if not p.is_file():
            continue
        if not p.resolve().is_relative_to(root):
            continue
        rel_parts = p.relative_to(root).parts
        if any(part in _EXCLUDED_DIR_NAMES for part in rel_parts):
            continue
        if p.suffix.lower() in _EXCLUDED_SUFFIXES:
            continue
        if p.name in {PACK_SIGNATURE_FILENAME, ".DS_Store"}:
            continue
        files.append(p)
    files.sort(key=lambda f: f.relative_to(root).as_posix())
    return files


def hash_pack_directory(pack_dir: Path) -> str:
    """Compute a deterministic SHA-256 tree digest covering manifest, server, data, and recipes."""
    root = pack_dir.resolve()
    hasher = hashlib.sha256()
    for f in iter_pack_files(root):
        rel = f.relative_to(root).as_posix()
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(f.read_bytes())
        hasher.update(b"\x00")
    return hasher.hexdigest()


def hash_pack_manifest(manifest: PackManifest) -> str:
    """Compute a deterministic SHA-256 digest of a canonical PackManifest."""
    return hashlib.sha256(_canonical_json(manifest.model_dump(mode="json"))).hexdigest()


def load_pack_manifest(pack_dir: Path) -> PackManifest:
    """Parse and validate ``bridge-pack.yaml`` inside ``pack_dir``."""
    manifest_path = pack_dir.resolve() / PACK_MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing {PACK_MANIFEST_FILENAME} in {pack_dir}")
    raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{PACK_MANIFEST_FILENAME} must contain a YAML mapping")
    return PackManifest.model_validate(raw)


def _pack_statement(
    *,
    key_id: str,
    publisher: str,
    pack_id: str,
    version: str,
    api_version: str,
    tree_sha256: str,
    manifest_sha256: str,
    signed_at: str,
) -> bytes:
    return (
        f"edbridge-pack-sig-v1|{key_id}|{publisher}|{pack_id}|{version}|"
        f"{api_version}|{tree_sha256}|{manifest_sha256}|{signed_at}"
    ).encode()


def sign_pack_directory(
    pack_dir: Path,
    private_key_pem: str | bytes,
    *,
    publisher: str,
) -> PackSignatureBundle:
    """Create a detached RFC 8032 Ed25519 signature over an entire Bridge Pack tree."""
    raw_pem = (
        private_key_pem.encode("utf-8")
        if isinstance(private_key_pem, str)
        else bytes(private_key_pem)
    )
    priv = serialization.load_pem_private_key(raw_pem, password=None)
    if not isinstance(priv, Ed25519PrivateKey):
        raise ValueError("Private key must be an Ed25519 key (RFC 8032)")
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    key_id = compute_public_key_id(pub_pem)
    manifest = load_pack_manifest(pack_dir)
    tree_hash = hash_pack_directory(pack_dir)
    manifest_hash = hash_pack_manifest(manifest)
    signed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    statement = _pack_statement(
        key_id=key_id,
        publisher=publisher,
        pack_id=manifest.pack.pack_id,
        version=manifest.pack.version,
        api_version=manifest.api_version,
        tree_sha256=tree_hash,
        manifest_sha256=manifest_hash,
        signed_at=signed_at,
    )
    sig_b64 = base64.urlsafe_b64encode(priv.sign(statement)).decode("ascii")
    return PackSignatureBundle(
        key_id=key_id,
        publisher=publisher,
        pack_id=manifest.pack.pack_id,
        version=manifest.pack.version,
        api_version=manifest.api_version,
        tree_sha256=tree_hash,
        manifest_sha256=manifest_hash,
        signed_at=signed_at,
        signature=sig_b64,
    )


def verify_pack_signature(
    bundle: PackSignatureBundle,
    pack_dir: Path,
    public_key_pem: str | bytes,
) -> tuple[bool, str]:
    """Verify an Ed25519 ``PackSignatureBundle`` against a pinned public key and live pack files."""
    if bundle.algorithm != "Ed25519":
        return False, f"Unsupported pack signature algorithm '{bundle.algorithm}'"
    try:
        expected_key_id = compute_public_key_id(public_key_pem)
    except Exception as exc:
        return False, f"Invalid publisher public key: {exc}"
    if not hmac.compare_digest(expected_key_id, bundle.key_id):
        return False, f"Key ID mismatch: bundle={bundle.key_id}, trusted={expected_key_id}"

    raw_pem = (
        public_key_pem.encode("utf-8") if isinstance(public_key_pem, str) else bytes(public_key_pem)
    )
    pub = serialization.load_pem_public_key(raw_pem)
    if not isinstance(pub, Ed25519PublicKey):
        return False, "Public key must be an Ed25519 key (RFC 8032)"

    statement = _pack_statement(
        key_id=bundle.key_id,
        publisher=bundle.publisher,
        pack_id=bundle.pack_id,
        version=bundle.version,
        api_version=bundle.api_version,
        tree_sha256=bundle.tree_sha256,
        manifest_sha256=bundle.manifest_sha256,
        signed_at=bundle.signed_at,
    )
    try:
        sig_bytes = base64.urlsafe_b64decode(bundle.signature.encode("ascii"))
        pub.verify(sig_bytes, statement)
    except (InvalidSignature, ValueError):
        return False, "Ed25519 pack signature verification failed (possible forgery)"

    manifest = load_pack_manifest(pack_dir)
    if manifest.pack.pack_id != bundle.pack_id:
        return (
            False,
            f"Pack ID mismatch: expected '{bundle.pack_id}', got '{manifest.pack.pack_id}'",
        )
    # Reject stray Python bytecode or symlinks inside a signed pack directory
    root_resolved = pack_dir.resolve()
    for p in root_resolved.rglob("*"):
        if p.is_symlink():
            return (
                False,
                f"Signed pack '{bundle.pack_id}' contains forbidden symlink '{p.name}'",
            )
        rel_parts = p.relative_to(root_resolved).parts
        if "__pycache__" in rel_parts or p.suffix.lower() in _EXCLUDED_SUFFIXES:
            rel_bc = p.relative_to(root_resolved).as_posix()
            return (
                False,
                f"Signed pack '{bundle.pack_id}' contains unsigned Python bytecode '{rel_bc}'",
            )
    if not hmac.compare_digest(hash_pack_directory(pack_dir), bundle.tree_sha256):
        return (
            False,
            f"Pack '{bundle.pack_id}' file tree digest does not match Ed25519 signature",
        )
    if not hmac.compare_digest(hash_pack_manifest(manifest), bundle.manifest_sha256):
        return (
            False,
            f"Pack '{bundle.pack_id}' manifest digest does not match Ed25519 signature",
        )
    return True, f"verified by publisher '{bundle.publisher}' ({bundle.key_id})"


def build_companion_archive(
    pack_dir: Path,
    companion: PackCompanionSpec,
) -> tuple[bytes, str, str]:
    """Build a deterministic, immutable archive for a pack's client companion.

    Returns ``(archive_bytes, download_filename, sha256_hex)``.
    """
    src = _safe_rel_path(pack_dir, companion.source_dir)
    if src is None or not src.exists():
        raise FileNotFoundError(
            f"Companion '{companion.companion_id}' source_dir '{companion.source_dir}' not found"
        )

    if companion.package_format == "single_file":
        if not src.is_file():
            raise ValueError(
                f"Companion '{companion.companion_id}' has package_format='single_file' "
                "but source_dir is not a file"
            )
        raw = src.read_bytes()
        return raw, src.name, hashlib.sha256(raw).hexdigest()

    if not src.is_dir():
        raise ValueError(
            f"Companion '{companion.companion_id}' source_dir '{companion.source_dir}' "
            "must be a directory for package_format='zip'"
        )

    root_prefix = (companion.archive_root_name or companion.companion_id).strip().strip("/")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        src_resolved = src.resolve()
        files = [
            f
            for f in src_resolved.rglob("*")
            if not f.is_symlink()
            and f.is_file()
            and f.resolve().is_relative_to(src_resolved)
            and not any(part in _EXCLUDED_DIR_NAMES for part in f.relative_to(src_resolved).parts)
            and f.suffix.lower() not in _EXCLUDED_SUFFIXES
            and f.name != ".DS_Store"
        ]
        files.sort(key=lambda f: f.relative_to(src_resolved).as_posix())
        for f in files:
            rel = f.relative_to(src_resolved).as_posix()
            arcname = f"{root_prefix}/{rel}" if root_prefix else rel
            info = zipfile.ZipInfo(filename=arcname, date_time=_ZIP_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, f.read_bytes())

    raw = buf.getvalue()
    filename = f"{root_prefix}.zip"
    return raw, filename, hashlib.sha256(raw).hexdigest()


def render_companion_config(
    pack_dir: Path,
    companion: PackCompanionSpec,
    variables: dict[str, Any],
) -> tuple[str, str]:
    """Render the separate per-member client config snippet for ``companion``.

    Keeping the generated configuration separate from the companion ZIP preserves
    immutable byte-level SHA-256 and Ed25519 verification on the downloaded archive.
    Returns ``(filename, content)``.
    """
    prov = companion.provisioning
    if prov is None:
        default_doc = {
            "bridge_url": str(variables.get("bridge_url", "")),
            "source": str(variables.get("source", companion.ingestor_target_type)),
            "ingest_token": str(variables.get("ingest_token", "")),
            "protocol": companion.protocol,
        }
        return "bridge_client_config.json", json.dumps(default_doc, indent=2) + "\n"

    filename = Path(prov.config_filename).name or "bridge_client_config.json"
    if not prov.template:
        default_doc = {
            "bridge_url": str(variables.get("bridge_url", "")),
            "source": str(variables.get("source", companion.ingestor_target_type)),
            "ingest_token": str(variables.get("ingest_token", "")),
        }
        return filename, json.dumps(default_doc, indent=2) + "\n"

    tmpl_path = _safe_rel_path(pack_dir, prov.template)
    if tmpl_path is None or not tmpl_path.is_file():
        raise FileNotFoundError(
            f"Provisioning template '{prov.template}' not found in pack '{pack_dir.name}'"
        )
    raw_text = tmpl_path.read_text(encoding="utf-8")

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1)
        val = variables.get(key, "")
        # JSON-escape if the target file is JSON so special characters cannot corrupt syntax
        if filename.endswith(".json"):
            return json.dumps(str(val))[1:-1]
        return str(val)

    return filename, _PLACEHOLDER_RE.sub(_sub, raw_text)


def build_pack_archive(pack_dir: Path, out_path: Path) -> tuple[Path, str]:
    """Package a Bridge Pack directory into a portable, deterministic ``.ebpack`` ZIP archive."""
    root = pack_dir.resolve()
    manifest = load_pack_manifest(root)
    out = out_path.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    sig_file = root / PACK_SIGNATURE_FILENAME

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        files = iter_pack_files(root)
        if sig_file.is_file():
            files.append(sig_file)
            files.sort(key=lambda f: f.relative_to(root).as_posix())
        for f in files:
            rel = f.relative_to(root).as_posix()
            info = zipfile.ZipInfo(filename=rel, date_time=_ZIP_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, f.read_bytes())

    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    logger.info(
        "Built pack archive '%s' (%s v%s, sha256=%s)",
        out.name,
        manifest.pack.pack_id,
        manifest.pack.version,
        digest[:12],
    )
    return out, digest


# --- Verification & Discovery ---


class PackVerificationResult(BaseModel):
    """Structured report from validating a Bridge Pack directory."""

    ok: bool = True
    pack_id: str = ""
    version: str = ""
    min_core_version: str = "0.1.0"
    core_version: str = ""
    core_compatible: bool | None = None
    api_version: str = ""
    tree_sha256: str = ""
    signature_status: str = "unsigned"
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    plugins_checked: list[str] = Field(default_factory=list)
    skills_checked: list[str] = Field(default_factory=list)
    companions_checked: list[dict[str, Any]] = Field(default_factory=list)
    artifacts_declared: list[str] = Field(default_factory=list)

    def add_error(self, msg: str) -> None:
        self.errors.append(msg)
        self.ok = False

    def add_warning(self, msg: str) -> None:
        self.warnings.append(msg)


def verify_pack_directory(
    pack_dir: Path,
    *,
    trusted_keys: dict[str, str] | None = None,
    strict: bool = False,
    core_version: str | None = None,
) -> PackVerificationResult:
    """Validate a Bridge Pack's manifest, referenced paths, schemas, companions, and signature."""
    report = PackVerificationResult()
    root = pack_dir.resolve()
    try:
        manifest = load_pack_manifest(root)
    except Exception as exc:
        report.add_error(f"Invalid {PACK_MANIFEST_FILENAME}: {exc}")
        return report

    report.pack_id = manifest.pack.pack_id
    report.version = manifest.pack.version
    report.min_core_version = manifest.pack.min_core_version
    report.api_version = manifest.api_version
    report.tree_sha256 = hash_pack_directory(root)

    if core_version:
        from edbridge.core.pack_catalog import is_core_version_compatible

        report.core_version = core_version
        compat = is_core_version_compatible(manifest.pack.min_core_version, core_version)
        report.core_compatible = compat
        if not compat:
            report.add_error(
                f"Pack '{manifest.pack.pack_id}' requires Core >= "
                f"{manifest.pack.min_core_version} (running {core_version})"
            )

    # 1. Server plugins
    for pref in manifest.server.plugins:
        report.plugins_checked.append(pref.plugin_id)
        if pref.isolation == "in_process" and pref.spec:
            spec_part = pref.spec.split(":", 1)[0]
            if "/" in spec_part or spec_part.endswith(".py"):
                resolved = _safe_rel_path(root, spec_part)
                if resolved is None or not resolved.is_file():
                    report.add_error(
                        f"Plugin '{pref.plugin_id}' spec file '{spec_part}' not found in pack"
                    )
        elif pref.isolation == "subprocess" and not pref.command and not pref.spec:
            report.add_error(
                f"Subprocess plugin '{pref.plugin_id}' must specify 'spec' or 'command'"
            )
        elif pref.isolation == "remote" and not pref.default_endpoint:
            report.add_warning(
                f"Remote plugin '{pref.plugin_id}' has no default_endpoint; operators must set one"
            )

    # 2. Studio tabs & editors
    for tab in manifest.server.studio_tabs:
        if tab.entry_asset:
            resolved = _safe_rel_path(root, tab.entry_asset)
            if resolved is None or not resolved.is_file():
                report.add_error(
                    f"Studio tab '{tab.tab_id}' entry_asset '{tab.entry_asset}' not found in pack"
                )
    for ed in manifest.server.studio_editors:
        if ed.entry_asset:
            resolved = _safe_rel_path(root, ed.entry_asset)
            if resolved is None or not resolved.is_file():
                report.add_error(
                    f"Studio editor '{ed.editor_id}' entry_asset '{ed.entry_asset}' not found"
                )
    from edbridge.ai.skills import parse_skill_markdown

    for sk in manifest.server.skills:
        spath = _safe_rel_path(root, sk.file)
        skills_root = (root / "server" / "skills").resolve()
        if spath is None or not spath.is_file():
            report.add_error(f"AI skill '{sk.skill_id}' file '{sk.file}' not found in pack")
            continue
        try:
            spath.relative_to(skills_root)
        except ValueError:
            report.add_error(
                f"AI skill '{sk.skill_id}' file '{sk.file}' must reside under 'server/skills/'"
            )
            continue
        try:
            parse_skill_markdown(
                spath.read_text(encoding="utf-8"),
                fallback_id=sk.skill_id,
                fallback_description=sk.description,
            )
            report.skills_checked.append(sk.skill_id)
        except Exception as exc:
            report.add_error(f"AI skill '{sk.skill_id}' ({sk.file}) is invalid: {exc}")

    # 3. Data-side companions & provisioning templates
    for comp in manifest.data.companions:
        try:
            _raw, fname, sha = build_companion_archive(root, comp)
            report.companions_checked.append(
                {"companion_id": comp.companion_id, "filename": fname, "sha256": sha}
            )
        except Exception as exc:
            report.add_error(f"Companion '{comp.companion_id}' failed packaging: {exc}")
        if comp.provisioning and comp.provisioning.template:
            tpath = _safe_rel_path(root, comp.provisioning.template)
            if tpath is None or not tpath.is_file():
                report.add_error(
                    f"Companion '{comp.companion_id}' provisioning template "
                    f"'{comp.provisioning.template}' not found"
                )

    # 4. Data-side artifacts & event schemas
    for art in manifest.data.artifacts:
        report.artifacts_declared.append(art.artifact_id)
    for ev_pattern, schema_rel in manifest.data.event_schemas.items():
        spath = _safe_rel_path(root, schema_rel)
        if spath is None or not spath.is_file():
            report.add_error(f"Event schema '{ev_pattern}' -> '{schema_rel}' not found")
        else:
            try:
                parsed = json.loads(spath.read_text(encoding="utf-8"))
                if not isinstance(parsed, dict):
                    report.add_error(f"Event schema '{schema_rel}' must be a JSON object")
            except Exception as exc:
                report.add_error(f"Event schema '{schema_rel}' is invalid JSON: {exc}")

    # 5. Recipes
    for rec in manifest.recipes:
        rpath = _safe_rel_path(root, rec.file)
        if rpath is None or not rpath.is_file():
            report.add_error(f"Recipe '{rec.recipe_id}' file '{rec.file}' not found")
        else:
            try:
                parsed = yaml.safe_load(rpath.read_text(encoding="utf-8"))
                if not isinstance(parsed, dict):
                    report.add_error(f"Recipe '{rec.file}' must contain a YAML/JSON mapping")
            except Exception as exc:
                report.add_error(f"Recipe '{rec.file}' failed to parse: {exc}")

    # 6. Signature verification
    sig_path = root / PACK_SIGNATURE_FILENAME
    if sig_path.is_file():
        try:
            bundle = PackSignatureBundle.model_validate_json(sig_path.read_text(encoding="utf-8"))
            keys = trusted_keys or {}
            pub_pem = keys.get(bundle.key_id)
            if pub_pem:
                ok_sig, detail = verify_pack_signature(bundle, root, pub_pem)
                if ok_sig:
                    report.signature_status = "publisher_signed"
                else:
                    report.signature_status = "tampered"
                    report.add_error(detail)
            else:
                report.signature_status = "untrusted_key"
                msg = (
                    f"Pack signed by unpinned publisher key '{bundle.key_id}' "
                    f"({bundle.publisher})"
                )
                if strict:
                    report.add_error(msg)
                else:
                    report.add_warning(msg)
        except Exception as exc:
            report.signature_status = "tampered"
            report.add_error(f"Invalid {PACK_SIGNATURE_FILENAME}: {exc}")
    else:
        report.signature_status = "unsigned"
        if strict:
            report.add_error(
                f"Pack '{manifest.pack.pack_id}' is unsigned ({PACK_SIGNATURE_FILENAME})"
            )

    return report


def discover_entrypoint_packs() -> list[Path]:
    """Discover installed Python packages exposing ``[project.entry-points."edbridge.packs"]``."""
    found: list[Path] = []
    seen: set[Path] = set()
    try:
        eps = importlib.metadata.entry_points(group=PACK_ENTRYPOINT_GROUP)
    except Exception:
        return found
    for ep in eps:
        try:
            obj = ep.load()
            target = obj() if callable(obj) else obj
            p = Path(target).resolve()
            if p.is_dir() and (p / PACK_MANIFEST_FILENAME).is_file() and p not in seen:
                seen.add(p)
                found.append(p)
        except Exception:
            logger.exception("Failed to load pack entry point '%s'", ep.name)
    return found


def discover_directory_pack_sources(packs_dir: Path) -> list[tuple[Path, Path | None]]:
    """Discover directory Bridge Packs and return ``(pack_root_dir, source_archive_path)``."""
    found: list[tuple[Path, Path | None]] = []
    if not packs_dir.is_dir():
        return found
    seen: set[Path] = set()
    for child in sorted(packs_dir.iterdir()):
        if child.name.startswith("."):
            continue
        if child.is_symlink():
            logger.warning("Skipping symlinked Bridge Pack entry '%s' in %s", child.name, packs_dir)
            continue
        if child.is_dir() and (child / PACK_MANIFEST_FILENAME).is_file():
            resolved = child.resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append((resolved, None))
        elif child.is_file() and child.suffix.lower() == ".ebpack":
            extract_dir = (packs_dir / ".extracted" / child.stem).resolve()
            try:
                _extract_ebpack_safely(child, extract_dir)
                if (extract_dir / PACK_MANIFEST_FILENAME).is_file() and extract_dir not in seen:
                    seen.add(extract_dir)
                    found.append((extract_dir, child))
            except Exception:
                logger.exception("Failed to extract .ebpack archive '%s'", child.name)
    return found


def discover_directory_packs(packs_dir: Path) -> list[Path]:
    """Discover unpacked Bridge Packs under ``packs_dir`` (and extract ``.ebpack`` archives)."""
    return [root for root, _arc in discover_directory_pack_sources(packs_dir)]


def _extract_ebpack_safely(archive_path: Path, dest_dir: Path) -> None:
    """Safely extract a ``.ebpack`` ZIP archive with traversal, bytecode, and zip-bomb limits."""
    if archive_path.stat().st_size > MAX_EBPACK_BYTES:
        raise ValueError(
            f".ebpack archive '{archive_path.name}' exceeds maximum compressed size "
            f"({MAX_EBPACK_BYTES // (1024 * 1024)} MB)"
        )
    dest_resolved = dest_dir.resolve()
    dest_resolved.parent.mkdir(parents=True, exist_ok=True)
    staging = dest_resolved.parent / f".staging_{dest_resolved.name}_{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True, exist_ok=True)
    try:
        file_count = 0
        total_bytes = 0
        seen_lower: set[str] = set()
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                # Reject POSIX symlinks inside archives
                if (member.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError(
                        f"Symlink entry '{member.filename}' is not permitted in {archive_path.name}"
                    )
                target = _safe_rel_path(staging, member.filename)
                if target is None:
                    raise ValueError(f"Unsafe path '{member.filename}' in {archive_path.name}")
                rel_parts = target.relative_to(staging).parts
                if "__pycache__" in rel_parts or target.suffix.lower() in _EXCLUDED_SUFFIXES:
                    raise ValueError(
                        f"Unsigned Python bytecode entry '{member.filename}' is not permitted "
                        f"in {archive_path.name}"
                    )
                norm_lower = "/".join(rel_parts).lower()
                if norm_lower in seen_lower:
                    raise ValueError(
                        f"Case-colliding archive entry '{member.filename}' in {archive_path.name}"
                    )
                seen_lower.add(norm_lower)
                file_count += 1
                if file_count > MAX_EBPACK_FILES:
                    raise ValueError(
                        f".ebpack archive '{archive_path.name}' exceeds maximum file count "
                        f"({MAX_EBPACK_FILES})"
                    )
                target.parent.mkdir(parents=True, exist_ok=True)
                file_bytes = 0
                with zf.open(member, "r") as src_stream, target.open("wb") as dst_stream:
                    while True:
                        chunk = src_stream.read(_EXTRACT_CHUNK_BYTES)
                        if not chunk:
                            break
                        file_bytes += len(chunk)
                        total_bytes += len(chunk)
                        if file_bytes > MAX_EBPACK_FILE_BYTES:
                            raise ValueError(
                                f"Entry '{member.filename}' exceeds maximum unpacked file size "
                                f"({MAX_EBPACK_FILE_BYTES // (1024 * 1024)} MB)"
                            )
                        if total_bytes > MAX_EBPACK_UNCOMPRESSED_BYTES:
                            raise ValueError(
                                f".ebpack archive '{archive_path.name}' exceeds maximum unpacked "
                                f"size ({MAX_EBPACK_UNCOMPRESSED_BYTES // (1024 * 1024)} MB)"
                            )
                        dst_stream.write(chunk)
        if dest_resolved.exists():
            shutil.rmtree(dest_resolved)
        renamed = False
        for attempt in range(5):
            try:
                staging.rename(dest_resolved)
                renamed = True
                break
            except PermissionError:
                if attempt < 4:
                    time.sleep(0.05 * (attempt + 1))
        if not renamed:
            shutil.copytree(staging, dest_resolved, dirs_exist_ok=True)
            shutil.rmtree(staging, ignore_errors=True)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def inspect_ebpack_bytes(
    archive_bytes: bytes,
    *,
    trusted_keys: dict[str, str] | None = None,
    strict: bool = False,
    core_version: str | None = None,
) -> dict[str, Any]:
    """Validate an uploaded ``.ebpack`` archive in an isolated temp dir without installing it."""
    if not archive_bytes:
        raise ValueError("Empty .ebpack archive")
    if len(archive_bytes) > MAX_EBPACK_BYTES:
        raise ValueError(
            f".ebpack archive exceeds maximum size ({MAX_EBPACK_BYTES // (1024 * 1024)} MB)"
        )
    with tempfile.TemporaryDirectory(prefix="edbridge_pack_inspect_") as td:
        td_path = Path(td)
        arc_path = td_path / "upload.ebpack"
        extract_dir = td_path / "extracted"
        arc_path.write_bytes(archive_bytes)
        try:
            _extract_ebpack_safely(arc_path, extract_dir)
        except zipfile.BadZipFile as exc:
            raise ValueError("Uploaded file is not a valid .ebpack ZIP archive") from exc
        report = verify_pack_directory(
            extract_dir,
            trusted_keys=trusted_keys,
            strict=strict,
            core_version=core_version,
        )
        meta: dict[str, Any] = {}
        try:
            manifest = load_pack_manifest(extract_dir)
            meta = {
                "name": manifest.pack.name,
                "description": manifest.pack.description,
                "author": manifest.pack.author,
                "license": manifest.pack.license,
                "recipes": [r.model_dump(mode="json") for r in manifest.recipes],
                "studio_tabs": [t.model_dump(mode="json") for t in manifest.server.studio_tabs],
            }
        except Exception:
            pass
        return {**report.model_dump(mode="json"), **meta}


def load_pack_recipe(pack_dir: Path, recipe: PackRecipeSpec, *, pack_id: str) -> dict[str, Any]:
    """Load and normalize a Bridge Pack recipe into templates, routes, and targets dicts."""
    rpath = _safe_rel_path(pack_dir, recipe.file)
    if rpath is None or not rpath.is_file():
        raise FileNotFoundError(
            f"Recipe '{recipe.recipe_id}' file '{recipe.file}' not found in pack '{pack_id}'"
        )
    raw = yaml.safe_load(rpath.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Recipe '{recipe.file}' must contain a YAML/JSON mapping")

    templates: dict[str, dict[str, Any]] = {}
    routes: dict[str, dict[str, Any]] = {}
    targets: dict[str, dict[str, Any]] = {}

    default_slug = f"{pack_id}_{recipe.recipe_id}"
    single_tid: str | None = None

    if isinstance(raw.get("template"), dict):
        single_tid = str(raw.get("template_id") or default_slug).strip()
        templates[single_tid] = dict(raw["template"])
    if isinstance(raw.get("templates"), dict):
        for tid, tval in raw["templates"].items():
            if isinstance(tval, dict) and str(tid).strip():
                templates[str(tid).strip()] = dict(tval)

    if isinstance(raw.get("route"), dict):
        rid = str(raw.get("route_id") or default_slug).strip()
        rcopy = dict(raw["route"])
        if single_tid and not rcopy.get("formatter"):
            rcopy["formatter"] = single_tid
        routes[rid] = rcopy
    if isinstance(raw.get("routes"), dict):
        for rid, rval in raw["routes"].items():
            if isinstance(rval, dict) and str(rid).strip():
                routes[str(rid).strip()] = dict(rval)

    if isinstance(raw.get("targets"), dict):
        for tid, tval in raw["targets"].items():
            if isinstance(tval, dict) and str(tid).strip():
                targets[str(tid).strip()] = dict(tval)

    return {
        "pack_id": pack_id,
        "recipe_id": recipe.recipe_id,
        "name": recipe.name,
        "description": recipe.description,
        "file": recipe.file,
        "templates": templates,
        "routes": routes,
        "targets": targets,
    }


@dataclass
class LoadedPack:
    """In-memory representation of a discovered and verified Bridge Pack."""

    manifest: PackManifest
    root_dir: Path
    source: Literal["entrypoint", "directory", "explicit"] = "directory"
    archive_path: Path | None = None
    tree_sha256: str = ""
    signature_status: str = "unsigned"
    signature_detail: str = ""
    companion_digests: dict[str, dict[str, str]] = field(default_factory=dict)


class PackRegistry:
    """Registry of loaded Bridge Packs, aggregating overrides, tabs, companions, and artifacts."""

    def __init__(self) -> None:
        self._packs: dict[str, LoadedPack] = {}

    @property
    def packs(self) -> dict[str, LoadedPack]:
        return self._packs

    def clear(self) -> None:
        self._packs.clear()

    def register(self, loaded: LoadedPack) -> None:
        pid = loaded.manifest.pack.pack_id
        self._packs[pid] = loaded

    def get(self, pack_id: str) -> LoadedPack | None:
        return self._packs.get(pack_id)

    def resolve_studio_asset(self, pack_id: str, rel_path: str) -> Path | None:
        """Resolve a Studio asset file strictly inside ``<pack_root>/server/studio/``."""
        loaded = self._packs.get(pack_id)
        if loaded is None:
            return None
        studio_root = (loaded.root_dir / "server" / "studio").resolve()
        if not studio_root.is_dir():
            return None
        clean = (rel_path or "").replace("\\", "/").lstrip("/")
        if clean.startswith("server/studio/"):
            clean = clean[len("server/studio/") :]
        candidate = _safe_rel_path(studio_root, clean)
        if candidate is None or not candidate.is_file():
            return None
        return candidate

    def merged_overrides(
        self,
        *,
        enabled_plugin_ids: set[str] | None = None,
        admin_branding: dict[str, str] | None = None,
        admin_vocabulary: dict[str, str] | None = None,
        skill_trust_mode: str = "all",
    ) -> dict[str, Any]:
        """Compute effective branding, vocabulary, and member profile schema.

        Precedence: Core defaults < Enabled Packs (by priority, pack_id) < Admin config.yaml.
        """
        branding: dict[str, str] = {
            "app_title": "Bridge Studio",
            "subtitle": "Event Bridge & Automation",
            "accent_color": "",
            "logo_asset": "",
        }
        vocabulary: dict[str, str] = {
            "group": "Workspace",
            "groups": "Workspaces",
            "member": "Member",
            "members": "Members",
            "member_handle": "Display Handle",
            "member_handle_placeholder": "e.g. alice",
            "ingest_client": "Client",
            "internal_host_example": "hooks.internal.local",
            "publisher_example": "MyOrg Official",
        }
        profile_props: dict[str, Any] = {}
        assistant_contexts: list[str] = []

        ordered = sorted(
            self._packs.values(),
            key=lambda lp: (lp.manifest.overrides.priority, lp.manifest.pack.pack_id),
        )
        for lp in ordered:
            # Apply pack overrides if the pack has no server plugins or at least one is enabled
            pack_pids = {p.plugin_id for p in lp.manifest.server.plugins}
            if (
                enabled_plugin_ids is not None
                and pack_pids
                and not (pack_pids & enabled_plugin_ids)
            ):
                continue
            ov = lp.manifest.overrides
            for k, v in ov.branding.model_dump(mode="json").items():
                if v:
                    branding[k] = str(v)
            for k, v in ov.vocabulary.items():
                if v:
                    vocabulary[k] = str(v)
            schema = ov.member_profile_schema
            if isinstance(schema, dict) and isinstance(schema.get("properties"), dict):
                profile_props.update(schema["properties"])
            if ov.assistant_context.strip():
                trust_ok = False
                if lp.signature_status != "tampered":
                    if skill_trust_mode in ("all", "all_enabled"):
                        trust_ok = True
                    elif skill_trust_mode == "verified":
                        trust_ok = (
                            lp.signature_status == "publisher_signed"
                            or lp.source in ("entrypoint", "explicit")
                        )
                if trust_ok:
                    assistant_contexts.append(
                        f"[{lp.manifest.pack.name}]: {ov.assistant_context.strip()}"
                    )

        for k, v in (admin_branding or {}).items():
            if v:
                branding[k] = str(v)
        for k, v in (admin_vocabulary or {}).items():
            if v:
                vocabulary[k] = str(v)

        return {
            "branding": branding,
            "vocabulary": vocabulary,
            "member_profile_schema": {
                "type": "object",
                "properties": profile_props,
            },
            "assistant_contexts": assistant_contexts,
        }

    def collect_studio_tabs(
        self, *, enabled_plugin_ids: set[str] | None = None
    ) -> list[dict[str, Any]]:
        """Return sandboxed Studio tabs contributed by loaded packs."""
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for lp in sorted(self._packs.values(), key=lambda x: x.manifest.pack.pack_id):
            pid = lp.manifest.pack.pack_id
            for tab in lp.manifest.server.studio_tabs:
                if (
                    tab.required_plugin
                    and enabled_plugin_ids is not None
                    and tab.required_plugin not in enabled_plugin_ids
                ):
                    continue
                if tab.tab_id in seen:
                    continue
                seen.add(tab.tab_id)
                clean_entry = tab.entry_asset.replace("\\", "/").lstrip("/")
                if clean_entry.startswith("server/studio/"):
                    clean_entry = clean_entry[len("server/studio/") :]
                out.append(
                    {
                        "pack_id": pid,
                        "plugin_id": tab.required_plugin or pid,
                        "tab_id": tab.tab_id,
                        "label": tab.label,
                        "icon": tab.icon,
                        "description": tab.description,
                        "component": "",
                        "entry_asset": tab.entry_asset,
                        "entry_url": (
                            f"/api/v1/packs/{pid}/studio-assets/{clean_entry}"
                            if clean_entry
                            else ""
                        ),
                        "required_permission": tab.required_permission,
                    }
                )
        return out

    def suggested_allowed_hosts(self) -> dict[str, list[str]]:
        """Map pack_id -> declared outbound HTTP API hostnames from ``data.artifacts``."""
        out: dict[str, list[str]] = {}
        for pid, lp in sorted(self._packs.items()):
            hosts: list[str] = []
            for art in lp.manifest.data.artifacts:
                for h in art.allowed_hosts:
                    if h and h not in hosts:
                        hosts.append(h)
            if hosts:
                out[pid] = hosts
        return out

    def serialize_catalog(self) -> list[dict[str, Any]]:
        """Return JSON-serializable summary of all loaded packs for Studio & CLI."""
        items: list[dict[str, Any]] = []
        for pid, lp in sorted(self._packs.items()):
            m = lp.manifest
            companions_out = []
            for comp in m.data.companions:
                digest_info = lp.companion_digests.get(comp.companion_id, {})
                companions_out.append(
                    {
                        **comp.model_dump(mode="json"),
                        "download_url": (
                            f"/api/v1/packs/{pid}/companions/{comp.companion_id}/download"
                        ),
                        "config_url": (
                            f"/api/v1/packs/{pid}/companions/{comp.companion_id}/config"
                        ),
                        "filename": digest_info.get("filename", ""),
                        "sha256": digest_info.get("sha256", ""),
                    }
                )
            items.append(
                {
                    "pack_id": pid,
                    "name": m.pack.name,
                    "version": m.pack.version,
                    "min_core_version": m.pack.min_core_version,
                    "api_version": m.api_version,
                    "description": m.pack.description,
                    "author": m.pack.author,
                    "license": m.pack.license,
                    "homepage": m.pack.homepage,
                    "tags": list(m.pack.tags),
                    "source": lp.source,
                    "tree_sha256": lp.tree_sha256,
                    "signature_status": lp.signature_status,
                    "signature_detail": lp.signature_detail,
                    "plugins": [p.model_dump(mode="json") for p in m.server.plugins],
                    "studio_tabs": [t.model_dump(mode="json") for t in m.server.studio_tabs],
                    "studio_editors": [e.model_dump(mode="json") for e in m.server.studio_editors],
                    "skills": [s.model_dump(mode="json") for s in m.server.skills],
                    "companions": companions_out,
                    "artifacts": [a.model_dump(mode="json") for a in m.data.artifacts],
                    "event_schemas": dict(m.data.event_schemas),
                    "recipes": [r.model_dump(mode="json") for r in m.recipes],
                    "overrides": m.overrides.model_dump(mode="json"),
                }
            )
        return items


def load_pack_plugin_classes(loaded: LoadedPack) -> list[type[Any]]:
    """Load in-process ``BridgePlugin`` classes declared in ``loaded.manifest.server.plugins``."""
    from edbridge.core.interfaces import BridgePlugin
    from edbridge.core.registry import load_plugin_classes_from_file

    classes: list[type[Any]] = []
    for pref in loaded.manifest.server.plugins:
        if pref.isolation != "in_process" or not pref.spec:
            continue
        spec = pref.spec.strip()
        try:
            if ":" in spec and not (len(spec) >= 2 and spec[1] == ":" and spec[0].isalpha()):
                mod_or_path, cls_name = spec.rsplit(":", 1)
                if "/" in mod_or_path or mod_or_path.endswith(".py"):
                    fpath = _safe_rel_path(loaded.root_dir, mod_or_path)
                    if fpath is None or not fpath.is_file():
                        logger.warning(
                            "Pack '%s' plugin spec '%s' not found",
                            loaded.manifest.pack.pack_id,
                            spec,
                        )
                        continue
                    cands = load_plugin_classes_from_file(
                        fpath, module_prefix=f"edbridge_pack_{loaded.manifest.pack.pack_id}"
                    )
                    matched = [c for c in cands if c.__name__ == cls_name]
                    classes.extend(matched or cands)
                else:
                    mod = importlib.import_module(mod_or_path)
                    cls = getattr(mod, cls_name)
                    if isinstance(cls, type) and issubclass(cls, BridgePlugin):
                        classes.append(cls)
            else:
                fpath = _safe_rel_path(loaded.root_dir, spec)
                if fpath is not None and fpath.is_file():
                    classes.extend(
                        load_plugin_classes_from_file(
                            fpath, module_prefix=f"edbridge_pack_{loaded.manifest.pack.pack_id}"
                        )
                    )
        except Exception:
            logger.exception(
                "Failed loading plugin '%s' from pack '%s'",
                pref.plugin_id,
                loaded.manifest.pack.pack_id,
            )
    return classes


def export_pack_json_schema() -> dict[str, Any]:
    """Export the published Bridge Pack v1.0 specification as JSON Schema Draft 2020-12."""
    schema = PackManifest.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["$id"] = "https://edbridge.dev/schemas/bridge-pack/v1.0.json"
    schema["title"] = "ED-Bridge Pack Manifest (v1.0)"
    return schema
