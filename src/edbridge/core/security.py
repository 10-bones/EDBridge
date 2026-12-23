"""Signed plugin registry and anti-hijack session key security.

Combines Python standard-library primitives (HMAC-SHA256, SHA-256, CSPRNG ``secrets``)
with Ed25519 asymmetric publisher signatures (via ``cryptography``).

Two complementary defenses are provided using open cryptographic standards
(RFC 5869 HKDF-SHA256, RFC 2104 HMAC-SHA256, RFC 8032 Ed25519, SHA-256, RFC 3339):
1. **Signed Plugin Registry** (``RegistrySigner``): pins SHA-256 fingerprints of a
   plugin's source code and canonical ``PluginManifest`` under an installation-bound
   HMAC-SHA256 signature. Tampered files or forged trust entries are detected before
   ``plugin.start()`` ever executes.
2. **Ephemeral Session Keys** (``SessionKeyManager``):
   - *In-process EventBus*: every plugin receives an ephemeral 256-bit session key
     bound to its ``ScopedEventBus``. Each published ``InternalEvent`` carries a
     monotonic sequence number, timestamp, and HMAC-SHA256 tag verified by ``EventBus``
     to prevent signal spoofing, payload tampering, or replay.
   - *Wire / HTTP Ingest*: remote clients authenticate once with their ingest token
     at ``POST /api/v1/ingest/handshake`` to obtain a short-lived session key, then
     sign every batch request with ``X-EDBridge-Session``, ``X-EDBridge-Timestamp``,
     ``X-EDBridge-Nonce``, and ``X-EDBridge-Signature`` (HMAC-SHA256 over raw body).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import json
import math
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import BaseModel

from edbridge.core.events import InternalEvent
from edbridge.core.interfaces import BridgePlugin
from edbridge.core.manifest import PluginManifest

if TYPE_CHECKING:
    from edbridge.core.state import StateStore

SIG_METADATA_KEY = "_sig"
REGISTRY_SECRET_ENV = "EDBRIDGE_REGISTRY_SECRET"
SIGNATURE_FILENAME = "plugin.sig.json"

HEADER_SESSION = "X-EDBridge-Session"
HEADER_TIMESTAMP = "X-EDBridge-Timestamp"
HEADER_NONCE = "X-EDBridge-Nonce"
HEADER_SIGNATURE = "X-EDBridge-Signature"

# Standard Webhooks (https://www.standardwebhooks.com/) header names
HEADER_WEBHOOK_ID = "webhook-id"
HEADER_WEBHOOK_TIMESTAMP = "webhook-timestamp"
HEADER_WEBHOOK_SIGNATURE = "webhook-signature"


class SignalSecurityError(PermissionError):
    """Raised when a signal or request fails signature, session, or replay checks."""


def hkdf_sha256(
    ikm: bytes,
    length: int = 32,
    *,
    salt: bytes = b"",
    info: bytes = b"",
) -> bytes:
    """RFC 5869 HKDF-Extract and HKDF-Expand using SHA-256 for domain-separated keys."""
    hash_len = hashlib.sha256().digest_size
    if length <= 0 or length > 255 * hash_len:
        raise ValueError("Invalid HKDF output length")
    actual_salt = salt if salt else (b"\x00" * hash_len)
    prk = hmac.new(actual_salt, ikm, hashlib.sha256).digest()
    okm = bytearray()
    previous = b""
    counter = 1
    while len(okm) < length:
        previous = hmac.new(prk, previous + info + bytes([counter]), hashlib.sha256).digest()
        okm.extend(previous)
        counter += 1
    return bytes(okm[:length])


def _canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def _resolve_plugin_class_and_manifest(
    plugin_or_cls: BridgePlugin | type[BridgePlugin],
) -> tuple[type[BridgePlugin], PluginManifest]:
    if isinstance(plugin_or_cls, type):
        cls = plugin_or_cls
        instance = cls()
        return cls, instance.get_manifest()
    return type(plugin_or_cls), plugin_or_cls.get_manifest()


def hash_plugin_path(path: Path) -> str:
    """Compute a deterministic SHA-256 fingerprint for a plugin source file or package folder."""
    resolved = path.resolve()
    hasher = hashlib.sha256()
    if resolved.name in {"plugin.py", "__init__.py"}:
        folder = resolved.parent
        assets_dir = (folder / "studio_assets").resolve()
        skills_dir = (folder / "skills").resolve()
        code_files: list[Path] = []
        for f in folder.rglob("*"):
            if "__pycache__" in f.parts:
                continue
            if f.is_symlink():
                if not f.resolve().is_relative_to(folder):
                    raise ValueError(f"Symlink '{f.name}' escapes plugin root '{folder}'")
                continue
            if not f.is_file() or f.name == "plugin.sig.json":
                continue
            if (
                f.suffix.lower() in {".py", ".pyd", ".so", ".dll", ".dylib"}
                or f.name.upper() == "SKILL.MD"
                or (assets_dir.is_dir() and f.resolve().is_relative_to(assets_dir))
                or (skills_dir.is_dir() and f.resolve().is_relative_to(skills_dir))
            ):
                code_files.append(f)
        for code_file in sorted(code_files):
            rel = code_file.relative_to(folder).as_posix()
            hasher.update(rel.encode("utf-8"))
            hasher.update(b"\x00")
            hasher.update(code_file.read_bytes())
            hasher.update(b"\x00")
    else:
        hasher.update(resolved.name.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(resolved.read_bytes())
    return hasher.hexdigest()


def hash_plugin_code(plugin_or_cls: BridgePlugin | type[BridgePlugin]) -> str:
    """Compute a deterministic SHA-256 fingerprint of a plugin's Python source code.

    For drop-in plugin directories (containing ``plugin.py``), hashes all ``.py``
    files and ``studio_assets/`` in sorted relative-path order so helper modules
    and UI assets are also tamper-protected. Falls back to ``inspect.getsource``
    for dynamically defined classes (e.g. inside unit tests).
    """
    cls = plugin_or_cls if isinstance(plugin_or_cls, type) else type(plugin_or_cls)
    src_file = inspect.getsourcefile(cls)
    if src_file:
        path = Path(src_file).resolve()
        if path.is_file():
            return hash_plugin_path(path)

    hasher = hashlib.sha256()
    try:
        source_text = inspect.getsource(cls)
        hasher.update(source_text.encode("utf-8"))
    except (OSError, TypeError):
        # Last-resort fallback for dynamically constructed classes without source
        hasher.update(f"{cls.__module__}.{cls.__qualname__}".encode())
        for name in sorted(cls.__dict__):
            hasher.update(f"|{name}".encode())
    return hasher.hexdigest()


def hash_manifest(manifest: PluginManifest) -> str:
    """Compute a deterministic SHA-256 fingerprint of a canonical PluginManifest."""
    return hashlib.sha256(_canonical_json(manifest.model_dump(mode="json"))).hexdigest()


class TrustedPluginRecord(BaseModel):
    """Cryptographically signed trust entry persisted in the plugin registry."""

    plugin_id: str
    version: str
    api_version: str
    code_sha256: str
    manifest_sha256: str
    signed_at: str
    signed_by: str = "local"
    signature: str


class RegistrySigner:
    """Signs and verifies plugin code & manifest fingerprints with HMAC-SHA256."""

    def __init__(self, secret: str | bytes) -> None:
        raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        if not raw:
            raise ValueError("Registry signing secret must not be empty")
        # Derive a domain-separated HMAC key via RFC 5869 HKDF-SHA256
        self._secret = hkdf_sha256(raw, 32, info=b"edbridge-registry-v1")

    def _compute_signature(
        self,
        *,
        plugin_id: str,
        version: str,
        api_version: str,
        code_sha256: str,
        manifest_sha256: str,
        signed_at: str,
        signed_by: str,
    ) -> str:
        payload = (
            f"edbridge-registry-v1|{plugin_id}|{version}|{api_version}|"
            f"{code_sha256}|{manifest_sha256}|{signed_at}|{signed_by}"
        ).encode()
        return hmac.new(self._secret, payload, hashlib.sha256).hexdigest()

    def sign_plugin(
        self,
        plugin_or_cls: BridgePlugin | type[BridgePlugin],
        *,
        signed_by: str = "local",
    ) -> TrustedPluginRecord:
        """Create a signed trust record pinning the plugin's code and manifest hashes."""
        cls, manifest = _resolve_plugin_class_and_manifest(plugin_or_cls)
        code_hash = hash_plugin_code(cls)
        manifest_hash = hash_manifest(manifest)
        signed_at = datetime.now(UTC).isoformat()
        sig = self._compute_signature(
            plugin_id=manifest.plugin_id,
            version=manifest.version,
            api_version=manifest.api_version,
            code_sha256=code_hash,
            manifest_sha256=manifest_hash,
            signed_at=signed_at,
            signed_by=signed_by,
        )
        return TrustedPluginRecord(
            plugin_id=manifest.plugin_id,
            version=manifest.version,
            api_version=manifest.api_version,
            code_sha256=code_hash,
            manifest_sha256=manifest_hash,
            signed_at=signed_at,
            signed_by=signed_by,
            signature=sig,
        )

    def verify_record(
        self,
        record: TrustedPluginRecord,
        plugin_or_cls: BridgePlugin | type[BridgePlugin],
    ) -> tuple[bool, str]:
        """Verify both the HMAC signature on ``record`` and the live plugin's hashes."""
        expected_sig = self._compute_signature(
            plugin_id=record.plugin_id,
            version=record.version,
            api_version=record.api_version,
            code_sha256=record.code_sha256,
            manifest_sha256=record.manifest_sha256,
            signed_at=record.signed_at,
            signed_by=record.signed_by,
        )
        if not hmac.compare_digest(expected_sig, record.signature):
            return False, "Registry trust signature is invalid (record may be forged)"

        cls, manifest = _resolve_plugin_class_and_manifest(plugin_or_cls)
        if manifest.plugin_id != record.plugin_id:
            return (
                False,
                f"Plugin ID mismatch: expected '{record.plugin_id}', got '{manifest.plugin_id}'",
            )

        live_code_hash = hash_plugin_code(cls)
        if not hmac.compare_digest(live_code_hash, record.code_sha256):
            return (
                False,
                f"Plugin '{record.plugin_id}' source code hash changed since signing "
                "(re-sign with 'edbridge trust-plugin' if this update was intentional)",
            )

        live_manifest_hash = hash_manifest(manifest)
        if not hmac.compare_digest(live_manifest_hash, record.manifest_sha256):
            return (
                False,
                f"Plugin '{record.plugin_id}' manifest changed since signing "
                "(re-sign with 'edbridge trust-plugin' if this update was intentional)",
            )

        return True, "verified"

    def verify_record_for_path(
        self,
        record: TrustedPluginRecord,
        spec_path: Path,
        *,
        expected_plugin_id: str | None = None,
    ) -> tuple[bool, str]:
        """Verify HMAC signature on ``record`` and live code hash at ``spec_path`` pre-import."""
        expected_sig = self._compute_signature(
            plugin_id=record.plugin_id,
            version=record.version,
            api_version=record.api_version,
            code_sha256=record.code_sha256,
            manifest_sha256=record.manifest_sha256,
            signed_at=record.signed_at,
            signed_by=record.signed_by,
        )
        if not hmac.compare_digest(expected_sig, record.signature):
            return False, "Registry trust signature is invalid (record may be forged)"

        if expected_plugin_id and record.plugin_id != expected_plugin_id:
            return (
                False,
                f"Plugin ID mismatch: expected '{expected_plugin_id}', got '{record.plugin_id}'",
            )

        live_code_hash = hash_plugin_path(spec_path)
        if not hmac.compare_digest(live_code_hash, record.code_sha256):
            return (
                False,
                f"Plugin '{record.plugin_id}' source code hash changed since signing "
                "(re-sign with 'edbridge trust-plugin' if this update was intentional)",
            )
        return True, "verified"


async def resolve_registry_signer(state: StateStore) -> RegistrySigner:
    """Build a RegistrySigner using EDBRIDGE_REGISTRY_SECRET or a persisted SQLite key."""
    env_secret = os.environ.get(REGISTRY_SECRET_ENV, "").strip()
    if env_secret:
        return RegistrySigner(env_secret)
    persisted = await state.get_or_create_security_key("registry_signing_secret")
    return RegistrySigner(persisted)


# --- Asymmetric Publisher Code Signing (RFC 8032 Ed25519) ---

OFFICIAL_PUBLISHER_NAME = "ED-Bridge Official"
OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM = (
    "-----BEGIN PUBLIC KEY-----\n"
    "MCowBQYDK2VwAyEAnb46bkmkO3XG0kQQeiA3HxbLKWq4/8dYdhMEaD7Gc5Q=\n"
    "-----END PUBLIC KEY-----\n"
)
OFFICIAL_PUBLISHER_KEY_ID = "ed25519:69396da87dc35bc0"


def get_official_publisher_key_info(
    *, trusted_key_ids: set[str] | list[str] | tuple[str, ...] = ()
) -> dict[str, Any]:
    """Return metadata for the bundled official ED-Bridge publisher Ed25519 public key."""
    return {
        "publisher": OFFICIAL_PUBLISHER_NAME,
        "key_id": OFFICIAL_PUBLISHER_KEY_ID,
        "public_key_pem": OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM,
        "trusted": OFFICIAL_PUBLISHER_KEY_ID in set(trusted_key_ids),
    }


def compute_public_key_id(public_key_pem: str | bytes) -> str:
    """Return the deterministic ``ed25519:<sha256[:16]>`` fingerprint of an Ed25519 PEM key."""
    raw_pem = (
        public_key_pem.encode("utf-8") if isinstance(public_key_pem, str) else bytes(public_key_pem)
    )
    pub = serialization.load_pem_public_key(raw_pem)
    if not isinstance(pub, Ed25519PublicKey):
        raise ValueError("Public key must be an Ed25519 key (RFC 8032)")
    raw_bytes = pub.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return f"ed25519:{hashlib.sha256(raw_bytes).hexdigest()[:16]}"


def generate_publisher_keypair() -> tuple[str, str, str]:
    """Generate an OpenSSL-compatible Ed25519 PKCS#8 private PEM, SPKI public PEM, and key_id."""
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub_pem = pub.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return priv_pem, pub_pem, compute_public_key_id(pub_pem)


class PublisherSignatureBundle(BaseModel):
    """Detached asymmetric Ed25519 signature envelope (``plugin.sig.json``)."""

    specversion: str = "1.0"
    algorithm: str = "Ed25519"
    key_id: str
    publisher: str
    plugin_id: str
    version: str
    api_version: str
    code_sha256: str
    manifest_sha256: str
    signed_at: str
    signature: str


def _publisher_statement(
    *,
    key_id: str,
    publisher: str,
    plugin_id: str,
    version: str,
    api_version: str,
    code_sha256: str,
    manifest_sha256: str,
    signed_at: str,
) -> bytes:
    return (
        f"edbridge-publisher-sig-v1|{key_id}|{publisher}|{plugin_id}|{version}|"
        f"{api_version}|{code_sha256}|{manifest_sha256}|{signed_at}"
    ).encode()


def sign_plugin_as_publisher(
    plugin_or_cls: BridgePlugin | type[BridgePlugin],
    private_key_pem: str | bytes,
    *,
    publisher: str,
) -> PublisherSignatureBundle:
    """Create a detached RFC 8032 Ed25519 signature bundle for a plugin release."""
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
    cls, manifest = _resolve_plugin_class_and_manifest(plugin_or_cls)
    code_hash = hash_plugin_code(cls)
    manifest_hash = hash_manifest(manifest)
    signed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    statement = _publisher_statement(
        key_id=key_id,
        publisher=publisher,
        plugin_id=manifest.plugin_id,
        version=manifest.version,
        api_version=manifest.api_version,
        code_sha256=code_hash,
        manifest_sha256=manifest_hash,
        signed_at=signed_at,
    )
    sig_b64 = base64.urlsafe_b64encode(priv.sign(statement)).decode("ascii")
    return PublisherSignatureBundle(
        key_id=key_id,
        publisher=publisher,
        plugin_id=manifest.plugin_id,
        version=manifest.version,
        api_version=manifest.api_version,
        code_sha256=code_hash,
        manifest_sha256=manifest_hash,
        signed_at=signed_at,
        signature=sig_b64,
    )


def verify_publisher_signature(
    bundle: PublisherSignatureBundle,
    plugin_or_cls: BridgePlugin | type[BridgePlugin],
    public_key_pem: str | bytes,
) -> tuple[bool, str]:
    """Verify an Ed25519 ``PublisherSignatureBundle`` against a pinned public key and live code."""
    if bundle.algorithm != "Ed25519":
        return False, f"Unsupported publisher signature algorithm '{bundle.algorithm}'"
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

    statement = _publisher_statement(
        key_id=bundle.key_id,
        publisher=bundle.publisher,
        plugin_id=bundle.plugin_id,
        version=bundle.version,
        api_version=bundle.api_version,
        code_sha256=bundle.code_sha256,
        manifest_sha256=bundle.manifest_sha256,
        signed_at=bundle.signed_at,
    )
    try:
        sig_bytes = base64.urlsafe_b64decode(bundle.signature.encode("ascii"))
        pub.verify(sig_bytes, statement)
    except (InvalidSignature, ValueError):
        return False, "Ed25519 publisher signature verification failed (possible forgery)"

    cls, manifest = _resolve_plugin_class_and_manifest(plugin_or_cls)
    if manifest.plugin_id != bundle.plugin_id:
        return (
            False,
            f"Plugin ID mismatch: expected '{bundle.plugin_id}', got '{manifest.plugin_id}'",
        )
    if not hmac.compare_digest(hash_plugin_code(cls), bundle.code_sha256):
        return (
            False,
            f"Plugin '{bundle.plugin_id}' source code hash does not match Ed25519 signature",
        )
    if not hmac.compare_digest(hash_manifest(manifest), bundle.manifest_sha256):
        return (
            False,
            f"Plugin '{bundle.plugin_id}' manifest does not match Ed25519 signature",
        )
    return True, f"verified by publisher '{bundle.publisher}' ({bundle.key_id})"


def verify_publisher_signature_for_path(
    bundle: PublisherSignatureBundle,
    spec_path: Path,
    public_key_pem: str | bytes,
    *,
    expected_plugin_id: str | None = None,
) -> tuple[bool, str]:
    """Verify Ed25519 ``PublisherSignatureBundle`` against a pinned public key and file path
    without importing or executing plugin Python code."""
    if bundle.algorithm != "Ed25519":
        return False, f"Unsupported publisher signature algorithm '{bundle.algorithm}'"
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

    statement = _publisher_statement(
        key_id=bundle.key_id,
        publisher=bundle.publisher,
        plugin_id=bundle.plugin_id,
        version=bundle.version,
        api_version=bundle.api_version,
        code_sha256=bundle.code_sha256,
        manifest_sha256=bundle.manifest_sha256,
        signed_at=bundle.signed_at,
    )
    try:
        sig_bytes = base64.urlsafe_b64decode(bundle.signature.encode("ascii"))
        pub.verify(sig_bytes, statement)
    except (InvalidSignature, ValueError):
        return False, "Ed25519 publisher signature verification failed (possible forgery)"

    if expected_plugin_id and bundle.plugin_id != expected_plugin_id:
        return (
            False,
            f"Plugin ID mismatch: expected '{expected_plugin_id}', got '{bundle.plugin_id}'",
        )
    if not hmac.compare_digest(hash_plugin_path(spec_path), bundle.code_sha256):
        return (
            False,
            f"Plugin '{bundle.plugin_id}' source code hash does not match Ed25519 signature",
        )
    return True, f"verified by publisher '{bundle.publisher}' ({bundle.key_id})"


def find_plugin_signature_file(
    plugin_or_cls: BridgePlugin | type[BridgePlugin],
) -> Path | None:
    """Locate a sibling ``plugin.sig.json`` file next to a plugin's source module."""
    cls = plugin_or_cls if isinstance(plugin_or_cls, type) else type(plugin_or_cls)
    src_file = inspect.getsourcefile(cls)
    if not src_file:
        return None
    sig_path = Path(src_file).resolve().parent / SIGNATURE_FILENAME
    return sig_path if sig_path.is_file() else None


# --- Standard Webhooks (standardwebhooks.com) Helpers ---


def decode_standard_webhook_secret(secret: str) -> bytes:
    """Decode a Standard Webhooks secret (``whsec_<base64>``, hex session key, or raw string)."""
    cleaned = secret.strip()
    if cleaned.startswith("whsec_"):
        b64_part = cleaned[len("whsec_") :]
        try:
            return base64.b64decode(b64_part, validate=True)
        except Exception as exc:
            raise SignalSecurityError("Invalid base64 in 'whsec_' Standard Webhook secret") from exc
    if len(cleaned) >= 16 and len(cleaned) % 2 == 0 and re.fullmatch(r"[0-9a-fA-F]+", cleaned):
        return bytes.fromhex(cleaned)
    return cleaned.encode("utf-8")


def encode_standard_webhook_secret(secret_hex_or_bytes: str | bytes) -> str:
    """Encode raw key bytes or a hex session key into Standard Webhooks ``whsec_<base64>`` form."""
    raw = (
        secret_hex_or_bytes
        if isinstance(secret_hex_or_bytes, (bytes, bytearray))
        else decode_standard_webhook_secret(secret_hex_or_bytes)
    )
    return "whsec_" + base64.b64encode(bytes(raw)).decode("ascii")


def compute_standard_webhook_signature(
    secret: str,
    webhook_id: str,
    timestamp: str,
    raw_body: bytes,
) -> str:
    """Compute a Standard Webhooks v1 signature (``v1,<base64(HMAC-SHA256)>``).

    Accepts Standard Webhooks ``whsec_<base64>`` secrets as well as hex HKDF session keys.
    """
    key_bytes = decode_standard_webhook_secret(secret)
    mac = hmac.new(key_bytes, digestmod=hashlib.sha256)
    mac.update(f"{webhook_id}.{timestamp}.".encode())
    mac.update(raw_body)
    return "v1," + base64.b64encode(mac.digest()).decode("ascii")


def build_standard_webhook_headers(
    session_id: str,
    session_key_hex: str,
    raw_body: bytes,
    *,
    webhook_id: str | None = None,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Build Standard Webhooks v1 headers paired with ``X-EDBridge-Session``."""
    ts_str = str(int(time.time()) if timestamp is None else timestamp)
    wid = webhook_id or f"msg_{secrets.token_hex(12)}"
    sig = compute_standard_webhook_signature(session_key_hex, wid, ts_str, raw_body)
    return {
        HEADER_SESSION: session_id,
        HEADER_WEBHOOK_ID: wid,
        HEADER_WEBHOOK_TIMESTAMP: ts_str,
        HEADER_WEBHOOK_SIGNATURE: sig,
    }


# --- Ephemeral Session Keys & Anti-Hijack Signal Signing ---


def compute_ingest_signature(
    session_key_hex: str,
    timestamp: str,
    nonce: str,
    raw_body: bytes,
) -> str:
    """Compute the ``X-EDBridge-Signature`` header value (RFC 2104 HMAC-SHA256)."""
    key_bytes = bytes.fromhex(session_key_hex)
    mac = hmac.new(key_bytes, digestmod=hashlib.sha256)
    mac.update(f"{timestamp}.{nonce}.".encode())
    mac.update(raw_body)
    return f"sha256={mac.hexdigest()}"


def build_signed_ingest_headers(
    session_id: str,
    session_key_hex: str,
    raw_body: bytes,
    *,
    timestamp: int | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    """Build the four signed-session HTTP headers for an outgoing ingest request."""
    ts_str = str(int(time.time()) if timestamp is None else timestamp)
    nonce_str = nonce or secrets.token_hex(16)
    sig = compute_ingest_signature(session_key_hex, ts_str, nonce_str, raw_body)
    return {
        HEADER_SESSION: session_id,
        HEADER_TIMESTAMP: ts_str,
        HEADER_NONCE: nonce_str,
        HEADER_SIGNATURE: sig,
    }


@dataclass
class BusSession:
    """Ephemeral in-process session key assigned to a single plugin or host publisher."""

    session_id: str
    owner_id: str
    session_key: bytes
    issued_at: float
    tx_seq: int = 0
    rx_seq: int = 0


@dataclass
class IngestSession:
    """Short-lived wire session issued to an authenticated external ingest client."""

    session_id: str
    target_id: str
    source_type: str
    session_key: str
    issued_at: float
    expires_at: float
    seen_nonces: dict[str, float] = field(default_factory=dict)


class SessionKeyManager:
    """Issues ephemeral session keys and verifies signed bus & wire signals."""

    def __init__(
        self,
        *,
        bus_skew_seconds: float = 60.0,
        ingest_skew_seconds: float = 120.0,
        ingest_ttl_seconds: float = 3600.0,
    ) -> None:
        self._bus_skew = bus_skew_seconds
        self._ingest_skew = ingest_skew_seconds
        self._ingest_ttl = ingest_ttl_seconds
        self._bus_sessions: dict[str, BusSession] = {}
        self._owner_sessions: dict[str, set[str]] = {}
        self._ingest_sessions: dict[str, IngestSession] = {}

    # --- In-process EventBus sessions ---

    def issue_bus_session(self, owner_id: str) -> BusSession:
        """Issue a fresh 256-bit ephemeral session key derived via HKDF-SHA256."""
        sid = f"bus_{secrets.token_hex(12)}"
        raw_entropy = secrets.token_bytes(32)
        derived_key = hkdf_sha256(
            raw_entropy,
            32,
            salt=sid.encode("utf-8"),
            info=f"edbridge-bus-session-v1|{owner_id}".encode(),
        )
        session = BusSession(
            session_id=sid,
            owner_id=owner_id,
            session_key=derived_key,
            issued_at=time.time(),
        )
        self._bus_sessions[sid] = session
        self._owner_sessions.setdefault(owner_id, set()).add(sid)
        return session

    def revoke_bus_owner(self, owner_id: str) -> None:
        """Revoke all active bus sessions owned by ``owner_id``."""
        sids = self._owner_sessions.pop(owner_id, set())
        for sid in sids:
            self._bus_sessions.pop(sid, None)

    def revoke_all_bus_sessions(self) -> None:
        self._bus_sessions.clear()
        self._owner_sessions.clear()

    def _bus_event_mac(
        self,
        session: BusSession,
        event: InternalEvent,
        *,
        seq: int,
        ts: float,
    ) -> str:
        meta_unsigned = {k: v for k, v in event.metadata.items() if k != SIG_METADATA_KEY}
        payload_hash = hashlib.sha256(
            _canonical_json(
                {
                    "data": event.data,
                    "traits": event.traits,
                    "context": event.context,
                    "metadata": meta_unsigned,
                    "extends": event.extends,
                    "trigger_mode": event.trigger_mode,
                    "timestamp": event.timestamp.isoformat(),
                }
            )
        ).hexdigest()
        msg = (
            f"edbridge-bus-v1|{session.session_id}|{session.owner_id}|{seq}|{ts:.6f}|"
            f"{event.event_id}|{event.event_type}|{event.source_id}|"
            f"{event.target_id or ''}|{payload_hash}"
        ).encode()
        return hmac.new(session.session_key, msg, hashlib.sha256).hexdigest()

    def sign_event(self, session: BusSession, event: InternalEvent) -> InternalEvent:
        """Return a deep copy of ``event`` carrying a fresh HMAC-SHA256 session signature."""
        if session.session_id not in self._bus_sessions:
            raise SignalSecurityError(f"Bus session '{session.session_id}' has been revoked")
        copied = event.model_copy(deep=True)
        session.tx_seq += 1
        seq = session.tx_seq
        ts = time.time()
        mac = self._bus_event_mac(session, copied, seq=seq, ts=ts)
        copied.metadata[SIG_METADATA_KEY] = {
            "sid": session.session_id,
            "owner": session.owner_id,
            "seq": seq,
            "ts": ts,
            "hmac": mac,
        }
        return copied

    def verify_event(
        self, event: InternalEvent, *, require_signed: bool = False
    ) -> tuple[bool, str]:
        """Verify an ``InternalEvent`` signature, session binding, timestamp, and replay seq."""
        sig = event.metadata.get(SIG_METADATA_KEY)
        if sig is None:
            if require_signed:
                return False, "Unsigned event rejected (session signature required)"
            return True, "unsigned"

        if not isinstance(sig, dict):
            return False, "Malformed signal signature block"

        sid = sig.get("sid")
        owner = sig.get("owner")
        seq = sig.get("seq")
        ts = sig.get("ts")
        provided_mac = sig.get("hmac")

        if (
            not isinstance(sid, str)
            or not isinstance(owner, str)
            or not isinstance(seq, int)
            or isinstance(seq, bool)
            or not isinstance(ts, (int, float))
            or not isinstance(provided_mac, str)
        ):
            return False, "Incomplete signal signature fields"

        session = self._bus_sessions.get(sid)
        if session is None:
            return False, f"Unknown or revoked bus session '{sid}'"

        if owner != session.owner_id:
            return (
                False,
                f"Signal owner '{owner}' does not match session owner '{session.owner_id}'",
            )

        ts_float = float(ts)
        if not math.isfinite(ts_float):
            return False, "Invalid non-finite signal timestamp"

        now = time.time()
        if abs(now - ts_float) > self._bus_skew:
            return False, "Signal timestamp outside allowed clock-skew window"

        if seq <= session.rx_seq:
            return (
                False,
                f"Replayed or out-of-order signal sequence ({seq} <= {session.rx_seq})",
            )

        expected_mac = self._bus_event_mac(session, event, seq=seq, ts=ts_float)
        if not hmac.compare_digest(expected_mac, provided_mac):
            return False, "Signal HMAC verification failed (payload tampered or forged)"

        session.rx_seq = seq
        return True, "verified"

    # --- Wire / HTTP Ingest sessions ---

    def issue_ingest_session(
        self,
        target_id: str,
        source_type: str,
        *,
        ttl_seconds: float | None = None,
    ) -> IngestSession:
        """Issue an ephemeral 256-bit HMAC session key for an authenticated ingest client."""
        self._prune_expired_ingest_sessions()
        now = time.time()
        ttl = self._ingest_ttl if ttl_seconds is None else max(30.0, float(ttl_seconds))
        sid = f"ing_{secrets.token_hex(16)}"
        derived_key = hkdf_sha256(
            secrets.token_bytes(32),
            32,
            salt=sid.encode("utf-8"),
            info=f"edbridge-ingest-session-v1|{target_id}|{source_type}".encode(),
        )
        session = IngestSession(
            session_id=sid,
            target_id=target_id,
            source_type=source_type,
            session_key=derived_key.hex(),
            issued_at=now,
            expires_at=now + ttl,
        )
        self._ingest_sessions[sid] = session
        return session

    def revoke_ingest_session(self, session_id: str) -> None:
        self._ingest_sessions.pop(session_id, None)

    def revoke_ingest_sessions_for_target(self, target_id: str) -> int:
        to_remove = [
            sid for sid, sess in self._ingest_sessions.items() if sess.target_id == target_id
        ]
        for sid in to_remove:
            self._ingest_sessions.pop(sid, None)
        return len(to_remove)

    def revoke_all_ingest_sessions(self) -> None:
        self._ingest_sessions.clear()

    def _prune_expired_ingest_sessions(self) -> None:
        now = time.time()
        expired = [sid for sid, s in self._ingest_sessions.items() if s.expires_at < now]
        for sid in expired:
            self._ingest_sessions.pop(sid, None)

    def _validate_ingest_session_window(
        self,
        *,
        session_id: str,
        timestamp_str: str,
        nonce_or_id: str,
        ts_header_name: str,
        id_header_name: str,
    ) -> tuple[IngestSession, float]:
        """Shared session lookup, expiry, clock-skew, and replay-window validation."""
        session = self._ingest_sessions.get(session_id)
        if session is None:
            raise SignalSecurityError("Unknown or expired ingest session")

        now = time.time()
        if now > session.expires_at:
            self._ingest_sessions.pop(session_id, None)
            raise SignalSecurityError("Ingest session expired; perform handshake again")

        try:
            ts = float(timestamp_str)
        except (TypeError, ValueError) as exc:
            raise SignalSecurityError(f"Invalid {ts_header_name} header") from exc

        if not math.isfinite(ts):
            raise SignalSecurityError(f"Invalid non-finite {ts_header_name} header")

        if abs(now - ts) > self._ingest_skew:
            raise SignalSecurityError("Request timestamp outside allowed window")

        if not nonce_or_id or len(nonce_or_id) > 128:
            raise SignalSecurityError(f"Missing or invalid {id_header_name} header")

        return session, now

    def _record_ingest_nonce(
        self,
        session: IngestSession,
        nonce_or_id: str,
        now: float,
        *,
        id_header_name: str,
    ) -> None:
        """O(1)-amortized replay check and recording run AFTER HMAC verification succeeds."""
        # Nonces are inserted with monotonically non-decreasing expiry timestamps
        while session.seen_nonces:
            oldest_key = next(iter(session.seen_nonces))
            if session.seen_nonces[oldest_key] < now:
                session.seen_nonces.pop(oldest_key, None)
            else:
                break
        if nonce_or_id in session.seen_nonces:
            raise SignalSecurityError(f"Replayed {id_header_name} detected")
        if len(session.seen_nonces) >= 10_000:
            raise SignalSecurityError(
                "Ingest session replay cache full; perform a new handshake"
            )
        session.seen_nonces[nonce_or_id] = now + (self._ingest_skew * 2.0)

    def verify_ingest_request(
        self,
        *,
        session_id: str,
        timestamp_str: str,
        nonce: str,
        signature: str,
        raw_body: bytes,
    ) -> IngestSession:
        """Verify signed HTTP ingest request headers against an active IngestSession."""
        session, now = self._validate_ingest_session_window(
            session_id=session_id,
            timestamp_str=timestamp_str,
            nonce_or_id=nonce,
            ts_header_name=HEADER_TIMESTAMP,
            id_header_name=HEADER_NONCE,
        )
        expected = compute_ingest_signature(session.session_key, timestamp_str, nonce, raw_body)
        if not signature or not hmac.compare_digest(expected, signature.strip()):
            raise SignalSecurityError("Invalid X-EDBridge-Signature (payload tampered or forged)")

        self._record_ingest_nonce(session, nonce, now, id_header_name=HEADER_NONCE)
        return session

    def verify_standard_webhook_request(
        self,
        *,
        session_id: str,
        webhook_id: str,
        webhook_timestamp: str,
        webhook_signature: str,
        raw_body: bytes,
    ) -> IngestSession:
        """Verify Standard Webhooks v1 headers bound to an active ``IngestSession``."""
        if not isinstance(webhook_timestamp, str) or not re.fullmatch(
            r"\d+", webhook_timestamp.strip()
        ):
            raise SignalSecurityError(
                f"Invalid {HEADER_WEBHOOK_TIMESTAMP} header (expected integer Unix seconds)"
            )
        session, now = self._validate_ingest_session_window(
            session_id=session_id,
            timestamp_str=webhook_timestamp,
            nonce_or_id=webhook_id,
            ts_header_name=HEADER_WEBHOOK_TIMESTAMP,
            id_header_name=HEADER_WEBHOOK_ID,
        )
        expected = compute_standard_webhook_signature(
            session.session_key, webhook_id, webhook_timestamp, raw_body
        )
        # Standard Webhooks allows space-separated signatures for key rotation
        candidates = [tok.strip() for tok in (webhook_signature or "").split() if tok.strip()]
        if not any(hmac.compare_digest(expected, cand) for cand in candidates):
            raise SignalSecurityError("Invalid webhook-signature (payload tampered or forged)")

        self._record_ingest_nonce(session, webhook_id, now, id_header_name=HEADER_WEBHOOK_ID)
        return session
