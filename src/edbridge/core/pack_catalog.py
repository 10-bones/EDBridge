"""Static signed Community Pack Catalog (``pack-index.json`` v1.0) & SSRF-safe URL installer."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

import aiohttp
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import BaseModel, Field, field_validator

from edbridge.core.config import OutboundNetworkPolicy
from edbridge.core.net import safe_request
from edbridge.core.packs import MAX_EBPACK_BYTES
from edbridge.core.security import compute_public_key_id

PACK_INDEX_SCHEMA_ID = "https://edbridge.dev/schemas/pack-index/v1.0.json"
MAX_CATALOG_BYTES = 2 * 1024 * 1024  # 2 MB cap for remote pack-index.json documents

_PACK_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_KEY_ID_RE = re.compile(r"^ed25519:[0-9a-f]{16}$")
_SEMVER_RE = re.compile(
    r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?"
    r"(?:(?:-([0-9A-Za-z.-]+))|(?:\.?(dev|a|alpha|b|beta|rc|post)(\d*)))?"
    r"(?:\+[0-9A-Za-z.-]+)?$",
    re.IGNORECASE,
)
_PEP440_PRE_ALIASES = {
    "a": "alpha",
    "alpha": "alpha",
    "b": "beta",
    "beta": "beta",
    "rc": "rc",
}
_KNOWN_STAGE_PREFIX_RE = re.compile(r"^(dev|a|alpha|b|beta|rc)(\d+)$")
_MAX_VERSION_INT_DIGITS = 32

_VersionTuple = tuple[int, int, int, int, tuple[tuple[int, int, str], ...]]


def is_valid_pack_id(value: str) -> bool:
    """Return True if ``value`` is a valid Bridge Pack identifier."""
    cleaned = value.strip()
    return bool(_PACK_ID_RE.match(cleaned) and ".." not in cleaned and not cleaned.endswith("."))


def _safe_nonneg_int(raw: str) -> int | None:
    """Parse a bounded non-negative decimal integer without risking int str-digit limits."""
    if not raw or not raw.isascii() or not raw.isdigit() or len(raw) > _MAX_VERSION_INT_DIGITS:
        return None
    return int(raw)


def _parse_prerelease_tokens(tokens: list[str]) -> tuple[tuple[int, int, str], ...] | None:
    """Parse dot-separated SemVer prerelease identifiers per SemVer 2.0.0 §11.4.

    Numeric identifiers compare as integers and have lower precedence than
    non-numeric identifiers; non-numeric identifiers remain case-sensitive ASCII.
    Returns ``None`` if any numeric identifier exceeds ``_MAX_VERSION_INT_DIGITS``.
    """
    parts: list[tuple[int, int, str]] = []
    for raw_tok in tokens:
        tok = raw_tok.strip()
        if not tok:
            continue
        if tok.isascii() and tok.isdigit():
            val = _safe_nonneg_int(tok)
            if val is None:
                return None
            parts.append((0, val, ""))
        else:
            parts.append((1, 0, tok))
    return tuple(parts)


def _parse_version_parts(
    version: str, *, normalize_stages: bool
) -> tuple[_VersionTuple, bool] | None:
    """Parse a SemVer or PEP-440 version string safely.

    Returns ``(comparable_tuple, is_pep440)`` or ``None`` when malformed or
    containing oversized numeric counters.
    """
    cleaned = (version or "").strip()
    if not cleaned:
        return None
    m = _SEMVER_RE.match(cleaned)
    if not m:
        return None
    major = _safe_nonneg_int(m.group(1) or "0")
    minor = _safe_nonneg_int(m.group(2) or "0")
    patch = _safe_nonneg_int(m.group(3) or "0")
    if major is None or minor is None or patch is None:
        return None
    semver_pre = m.group(4) or ""
    pep_tag = (m.group(5) or "").lower()
    pep_num = m.group(6) or ""

    if semver_pre:
        tokens = [t.strip() for t in semver_pre.split(".") if t.strip()]
        if not tokens:
            return None
        if normalize_stages:
            head = tokens[0]
            tail_tokens = tokens[1:]
            # Handle 'dev', 'dev.1', 'dev.1.test', 'dev1', 'dev1.test' consistently at rank 0
            if head == "dev":
                rest = _parse_prerelease_tokens(tail_tokens)
                if rest is None:
                    return None
                return (major, minor, patch, 0, rest), False
            stage_m = _KNOWN_STAGE_PREFIX_RE.match(head)
            if stage_m:
                stage = stage_m.group(1)
                num_val = _safe_nonneg_int(stage_m.group(2))
                rest = _parse_prerelease_tokens(tail_tokens)
                if num_val is None or rest is None:
                    return None
                if stage == "dev":
                    return (major, minor, patch, 0, ((0, num_val, ""), *rest)), False
                norm_tag = _PEP440_PRE_ALIASES[stage]
                return (
                    major,
                    minor,
                    patch,
                    1,
                    ((1, 0, norm_tag), (0, num_val, ""), *rest),
                ), False
            if head in _PEP440_PRE_ALIASES:
                rest = _parse_prerelease_tokens(tail_tokens)
                if rest is None:
                    return None
                norm_tag = _PEP440_PRE_ALIASES[head]
                return (major, minor, patch, 1, ((1, 0, norm_tag), *rest)), False
        # Even in strict SemVer mode, validate any attached stage counter length so
        # is_valid_semver rejects oversized counters consistently across both modes.
        stage_len_check = _KNOWN_STAGE_PREFIX_RE.match(tokens[0])
        if stage_len_check and len(stage_len_check.group(2)) > _MAX_VERSION_INT_DIGITS:
            return None
        pre_key = _parse_prerelease_tokens(tokens)
        if pre_key is None:
            return None
        return (major, minor, patch, 1, pre_key), False

    if pep_tag:
        num_val = _safe_nonneg_int(pep_num) if pep_num else 0
        if num_val is None:
            return None
        if pep_tag == "dev":
            return (major, minor, patch, 0, ((0, num_val, ""),)), True
        if pep_tag == "post":
            return (major, minor, patch, 3, ((0, num_val, ""),)), True
        norm_tag = _PEP440_PRE_ALIASES.get(pep_tag, pep_tag)
        return (major, minor, patch, 1, ((1, 0, norm_tag), (0, num_val, ""))), True

    return (major, minor, patch, 2, ()), False


def _compare_versions(lhs: str, rhs: str) -> int | None:
    """Compare two version strings, returning -1, 0, +1, or None if invalid.

    Pure SemVer pairs are compared using strict SemVer 2.0.0 §11.4 ordering.
    Pairs where either side uses PEP-440 syntax normalize equivalent known
    prerelease stages (including trailing identifiers) across formats.
    """
    p_lhs = _parse_version_parts(lhs, normalize_stages=False)
    p_rhs = _parse_version_parts(rhs, normalize_stages=False)
    if p_lhs is None or p_rhs is None:
        return None
    t_lhs, pep_lhs = p_lhs
    t_rhs, pep_rhs = p_rhs
    if pep_lhs or pep_rhs:
        n_lhs = _parse_version_parts(lhs, normalize_stages=True)
        n_rhs = _parse_version_parts(rhs, normalize_stages=True)
        if n_lhs is None or n_rhs is None:
            return None
        t_lhs, t_rhs = n_lhs[0], n_rhs[0]
    if t_lhs < t_rhs:
        return -1
    if t_lhs > t_rhs:
        return 1
    return 0


def is_valid_semver(version: str) -> bool:
    """Return True when ``version`` matches supported SemVer or PEP-440 version syntax."""
    return _parse_version_parts(version, normalize_stages=False) is not None


def parse_semver_tuple(version: str) -> _VersionTuple:
    """Parse a SemVer or PEP-440 version string into a comparable tuple.

    Release rank: ``0`` = dev pre-release, ``1`` = pre-release (SemVer or PEP-440 a/b/rc),
    ``2`` = final release, ``3`` = PEP-440 post-release.
    """
    parsed = _parse_version_parts(version, normalize_stages=True)
    if parsed is None:
        return (0, 0, 0, 0, ())
    return parsed[0]


def is_newer_version(candidate: str, installed: str) -> bool:
    """Return True when ``candidate`` represents a strictly newer version than ``installed``."""
    cand_s = (candidate or "").strip()
    inst_s = (installed or "").strip()
    if not cand_s or not inst_s or cand_s == inst_s:
        return False
    cmp = _compare_versions(cand_s, inst_s)
    return cmp is not None and cmp > 0


def is_core_version_compatible(min_core_version: str, current_core_version: str) -> bool:
    """Return True when ``current_core_version`` satisfies ``min_core_version``.

    Fails closed (returns ``False``) if ``min_core_version`` is non-empty and unparseable
    (e.g. ``">=4.0.0"``) or if ``current_core_version`` is empty/unparseable.
    """
    req = (min_core_version or "").strip()
    cur = (current_core_version or "").strip()
    if not req:
        return True
    if not cur:
        return False
    cmp = _compare_versions(cur, req)
    return cmp is not None and cmp >= 0


class PackIndexEntry(BaseModel):
    """One distributable Bridge Pack entry inside a static ``pack-index.json`` catalog."""

    pack_id: str
    name: str
    version: str
    description: str = ""
    author: str = ""
    license: str = "MIT"
    min_core_version: str = "0.1.0"
    homepage: str = ""
    tags: list[str] = Field(default_factory=list)
    download_url: str
    sha256: str = ""
    publisher: str = ""
    key_id: str = ""
    plugins: list[str] = Field(default_factory=list)
    companions: list[str] = Field(default_factory=list)

    @field_validator("pack_id")
    @classmethod
    def _validate_pack_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not _PACK_ID_RE.match(cleaned) or ".." in cleaned or cleaned.endswith("."):
            raise ValueError(
                f"Invalid pack_id '{value}' (expected lowercase letters, digits, '_', '-', '.')"
            )
        return cleaned

    @field_validator("min_core_version")
    @classmethod
    def _validate_min_core_version(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            return "0.1.0"
        if not is_valid_semver(cleaned):
            raise ValueError(
                f"Invalid min_core_version '{value}' (expected SemVer such as '3.1.0')"
            )
        return cleaned

    @field_validator("homepage")
    @classmethod
    def _validate_homepage(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned and not cleaned.lower().startswith(("http://", "https://")):
            raise ValueError("homepage must use http:// or https://")
        return cleaned

    @field_validator("download_url")
    @classmethod
    def _validate_download_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("download_url cannot be empty")
        if cleaned.startswith("//"):
            raise ValueError("download_url cannot be protocol-relative ('//...')")
        parsed = urlparse(cleaned)
        if parsed.scheme and parsed.scheme.lower() not in {"http", "https"}:
            raise ValueError("download_url must use http://, https://, or a relative path")
        return cleaned

    @field_validator("sha256")
    @classmethod
    def _validate_sha256(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned and not _SHA256_RE.match(cleaned):
            raise ValueError("sha256 must be a 64-character lowercase hexadecimal digest")
        return cleaned

    @field_validator("key_id")
    @classmethod
    def _validate_key_id(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned and not _KEY_ID_RE.match(cleaned):
            raise ValueError("key_id must match 'ed25519:<16-hex>'")
        return cleaned


class PackIndexSignature(BaseModel):
    """Optional RFC 8032 Ed25519 signature over a ``pack-index.json`` document."""

    algorithm: Literal["Ed25519"] = "Ed25519"
    key_id: str
    publisher: str
    signed_at: str
    signature: str


class PackIndexDocument(BaseModel):
    """Static JSON catalog schema (``schemas/pack-index-v1.0.json``) for Bridge Packs."""

    api_version: Literal["1.0"] = "1.0"
    catalog_name: str = "Community Bridge Pack Catalog"
    description: str = ""
    maintainer: str = ""
    homepage: str = ""
    updated_at: str = ""
    public_key_url: str = ""
    packs: list[PackIndexEntry] = Field(default_factory=list)
    signature: PackIndexSignature | None = None

    @field_validator("homepage")
    @classmethod
    def _validate_doc_homepage(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned and not cleaned.lower().startswith(("http://", "https://")):
            raise ValueError("homepage must use http:// or https://")
        return cleaned

    @field_validator("public_key_url")
    @classmethod
    def _validate_public_key_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        if cleaned.startswith("//"):
            raise ValueError("public_key_url cannot be protocol-relative ('//...')")
        parsed = urlparse(cleaned)
        if parsed.scheme and parsed.scheme.lower() not in {"http", "https"}:
            raise ValueError("public_key_url must use http://, https://, or a relative path")
        return cleaned


def export_pack_index_json_schema() -> dict[str, Any]:
    """Export the ``PackIndexDocument`` contract as JSON Schema Draft 2020-12."""
    schema = PackIndexDocument.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["$id"] = PACK_INDEX_SCHEMA_ID
    return schema


def _catalog_canonical_bytes(doc: PackIndexDocument) -> bytes:
    payload = doc.model_dump(mode="json", exclude={"signature"})
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _catalog_statement(
    *,
    key_id: str,
    publisher: str,
    signed_at: str,
    body_sha256: str,
) -> bytes:
    return f"edbridge-pack-index-sig-v1|{key_id}|{publisher}|{signed_at}|{body_sha256}".encode()


def sign_pack_index(
    doc: PackIndexDocument,
    private_key_pem: str | bytes,
    *,
    publisher: str,
) -> PackIndexDocument:
    """Return a copy of ``doc`` signed with an RFC 8032 Ed25519 private key."""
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
    signed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    body_sha = hashlib.sha256(_catalog_canonical_bytes(doc)).hexdigest()
    statement = _catalog_statement(
        key_id=key_id,
        publisher=publisher,
        signed_at=signed_at,
        body_sha256=body_sha,
    )
    sig_b64 = base64.urlsafe_b64encode(priv.sign(statement)).decode("ascii")
    return doc.model_copy(
        update={
            "signature": PackIndexSignature(
                algorithm="Ed25519",
                key_id=key_id,
                publisher=publisher,
                signed_at=signed_at,
                signature=sig_b64,
            )
        }
    )


def verify_pack_index_signature(
    doc: PackIndexDocument,
    trusted_keys: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Verify an optional Ed25519 catalog signature against pinned ``trusted_keys``.

    Returns ``(status, detail)`` where status is one of
    ``'publisher_signed' | 'unsigned' | 'untrusted_key' | 'tampered'``.
    """
    sig = doc.signature
    if sig is None:
        return "unsigned", "Catalog index is unsigned (individual packs are still verified)."
    keys = trusted_keys or {}
    pub_pem = keys.get(sig.key_id)
    if not pub_pem:
        return (
            "untrusted_key",
            f"Catalog signed by unpinned publisher key '{sig.key_id}' ({sig.publisher})",
        )
    try:
        expected_key_id = compute_public_key_id(pub_pem)
    except Exception as exc:
        return "tampered", f"Invalid pinned publisher key: {exc}"
    if not hmac.compare_digest(expected_key_id, sig.key_id):
        return "tampered", f"Catalog key_id mismatch ({sig.key_id} vs {expected_key_id})"

    try:
        pub = serialization.load_pem_public_key(pub_pem.encode("utf-8"))
        if not isinstance(pub, Ed25519PublicKey):
            return "tampered", "Pinned key is not Ed25519"
        sig_bytes = base64.urlsafe_b64decode(sig.signature.encode("ascii"))
        body_sha = hashlib.sha256(_catalog_canonical_bytes(doc)).hexdigest()
        statement = _catalog_statement(
            key_id=sig.key_id,
            publisher=sig.publisher,
            signed_at=sig.signed_at,
            body_sha256=body_sha,
        )
        pub.verify(sig_bytes, statement)
    except InvalidSignature:
        return "tampered", "Catalog Ed25519 signature verification failed (index may be tampered)"
    except Exception as exc:
        return "tampered", f"Malformed catalog signature: {exc}"

    return "publisher_signed", f"Verified Ed25519 catalog by {sig.publisher} ({sig.key_id})"


def _resolve_http_url(base_url: str, raw_url: str) -> str:
    cleaned = raw_url.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("//"):
        raise ValueError(f"Protocol-relative catalog URL '{raw_url}' is not permitted")
    resolved = urljoin(base_url, cleaned)
    parsed = urlparse(resolved)
    if (parsed.scheme or "").lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Catalog URL '{raw_url}' must resolve to an http:// or https:// URL")
    return resolved


async def _read_bounded_response(resp: aiohttp.ClientResponse, max_bytes: int, label: str) -> bytes:
    cl = resp.headers.get("Content-Length")
    if cl is not None:
        try:
            if int(cl) > max_bytes:
                raise ValueError(
                    f"{label} exceeds maximum allowed size ({max_bytes // (1024 * 1024)} MB)"
                )
        except ValueError as exc:
            if "exceeds maximum" in str(exc):
                raise
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(65536):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ValueError(
                f"{label} exceeds maximum allowed size ({max_bytes // (1024 * 1024)} MB)"
            )
    return bytes(buf)


async def fetch_pack_catalog(
    url: str,
    *,
    policy: OutboundNetworkPolicy,
    trusted_keys: dict[str, str] | None = None,
    session: aiohttp.ClientSession | None = None,
    timeout_seconds: float = 20.0,
) -> dict[str, Any]:
    """Fetch, parse, and verify a remote ``pack-index.json`` under SSRF network policy."""
    own_session = session is None
    sess = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_seconds))
    try:
        async with safe_request(
            sess,
            "GET",
            url,
            policy=policy,
            headers={"Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
        ) as resp:
            if resp.status >= 400:
                raise ValueError(f"Catalog fetch failed with HTTP {resp.status}")
            raw_bytes = await _read_bounded_response(resp, MAX_CATALOG_BYTES, "Pack catalog")
            effective_url = str(resp.url)
    finally:
        if own_session:
            await sess.close()

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Pack catalog is not valid UTF-8 JSON: {exc}") from exc

    doc = PackIndexDocument.model_validate(parsed)
    sig_status, sig_detail = verify_pack_index_signature(doc, trusted_keys=trusted_keys)
    keys = trusted_keys or {}

    resolved_pub_key_url = (
        _resolve_http_url(effective_url, doc.public_key_url) if doc.public_key_url else ""
    )
    packs_out: list[dict[str, Any]] = []
    for entry in doc.packs:
        resolved_dl = _resolve_http_url(effective_url, entry.download_url)
        item = entry.model_dump(mode="json")
        item["download_url"] = resolved_dl
        # Only mark publisher_trusted=True when the catalog signature itself is verified;
        # unsigned catalogs cannot assert key provenance.
        item["publisher_trusted"] = bool(
            sig_status == "publisher_signed" and entry.key_id and entry.key_id in keys
        )
        packs_out.append(item)

    return {
        "ok": True,
        "catalog_url": url.strip(),
        "resolved_url": effective_url,
        "api_version": doc.api_version,
        "catalog_name": doc.catalog_name,
        "description": doc.description,
        "maintainer": doc.maintainer,
        "homepage": doc.homepage,
        "updated_at": doc.updated_at,
        "public_key_url": resolved_pub_key_url,
        "signature_status": sig_status,
        "signature_detail": sig_detail,
        "signature": doc.signature.model_dump(mode="json") if doc.signature else None,
        "packs": packs_out,
    }


async def download_ebpack_from_url(
    url: str,
    *,
    policy: OutboundNetworkPolicy,
    expected_sha256: str = "",
    session: aiohttp.ClientSession | None = None,
    timeout_seconds: float = 60.0,
) -> tuple[bytes, str]:
    """Download a remote ``.ebpack`` archive under SSRF policy with bounded size & SHA-256 check."""
    expected = expected_sha256.strip().lower()
    if expected and not _SHA256_RE.match(expected):
        raise ValueError("expected_sha256 must be a 64-character hexadecimal SHA-256 digest")

    own_session = session is None
    sess = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_seconds))
    try:
        async with safe_request(
            sess,
            "GET",
            url,
            policy=policy,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
        ) as resp:
            if resp.status >= 400:
                raise ValueError(f"Pack archive download failed with HTTP {resp.status}")
            raw_bytes = await _read_bounded_response(resp, MAX_EBPACK_BYTES, ".ebpack archive")
    finally:
        if own_session:
            await sess.close()

    if not raw_bytes:
        raise ValueError("Downloaded .ebpack archive is empty")

    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if expected and not hmac.compare_digest(actual_sha, expected):
        raise ValueError(
            f"SHA-256 checksum mismatch for downloaded .ebpack "
            f"(expected {expected[:12]}..., got {actual_sha[:12]}...)"
        )
    return raw_bytes, actual_sha


async def resolve_pack_in_catalogs(
    pack_id: str,
    catalog_urls: list[str],
    *,
    policy: OutboundNetworkPolicy,
    trusted_keys: dict[str, str] | None = None,
    session: aiohttp.ClientSession | None = None,
    timeout_seconds: float = 20.0,
) -> dict[str, Any]:
    """Resolve ``pack_id`` across configured ``pack-index.json`` catalogs.

    Prefers verified (``publisher_signed``) catalogs and the highest semantic version.
    Raises ``LookupError`` if no configured catalog contains ``pack_id``.
    """
    target_id = pack_id.strip()
    if not is_valid_pack_id(target_id):
        raise ValueError(f"Invalid pack_id '{pack_id}'")
    urls = [u.strip() for u in catalog_urls if u and u.strip()]
    if not urls:
        raise LookupError(
            f"Cannot resolve pack '{target_id}': no pack_catalog_urls are configured"
        )

    matches: list[tuple[int, tuple[int, int, int, int, str], dict[str, Any]]] = []
    warnings: list[str] = []

    own_session = session is None
    sess = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_seconds))
    try:
        for url in urls:
            try:
                cat = await fetch_pack_catalog(
                    url,
                    policy=policy,
                    trusted_keys=trusted_keys,
                    session=sess,
                    timeout_seconds=timeout_seconds,
                )
            except Exception as exc:
                warnings.append(f"{url}: {exc}")
                continue
            sig_status = str(cat.get("signature_status") or "unsigned")
            if sig_status == "tampered":
                warnings.append(f"{url}: skipped tampered catalog")
                continue
            trust_rank = 1 if sig_status == "publisher_signed" else 0
            for item in cat.get("packs", []):
                if str(item.get("pack_id") or "").strip() == target_id:
                    ver_tuple = parse_semver_tuple(str(item.get("version") or ""))
                    matches.append(
                        (
                            trust_rank,
                            ver_tuple,
                            {
                                "entry": item,
                                "catalog_url": url,
                                "resolved_catalog_url": cat.get("resolved_url", url),
                                "catalog_name": cat.get("catalog_name", ""),
                                "signature_status": sig_status,
                                "signature_detail": cat.get("signature_detail", ""),
                            },
                        )
                    )
    finally:
        if own_session:
            await sess.close()

    if not matches:
        detail = f" ({'; '.join(warnings)})" if warnings else ""
        raise LookupError(
            f"Pack '{target_id}' was not found in configured catalog(s){detail}"
        )

    matches.sort(key=lambda row: (row[0], row[1]), reverse=True)
    best = dict(matches[0][2])
    best["warnings"] = warnings
    return best
