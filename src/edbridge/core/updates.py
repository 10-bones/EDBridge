"""Opt-in Core release and Bridge Pack update checking helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import aiohttp

from edbridge.core.config import OutboundNetworkPolicy
from edbridge.core.net import safe_request
from edbridge.core.pack_catalog import is_core_version_compatible, is_newer_version

MAX_RELEASE_META_BYTES = 512 * 1024  # 512 KiB cap for release JSON metadata


def _validate_http_url(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if (parsed.scheme or "").lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    return cleaned


def _normalize_version(raw: str) -> str:
    cleaned = (raw or "").strip()
    if cleaned.startswith(("v", "V")) and len(cleaned) > 1 and cleaned[1].isdigit():
        return cleaned[1:]
    return cleaned


async def _read_bounded_json(resp: aiohttp.ClientResponse, max_bytes: int) -> dict[str, Any]:
    cl = resp.headers.get("Content-Length")
    if cl is not None:
        try:
            if int(cl) > max_bytes:
                raise ValueError(
                    f"Release metadata exceeds maximum allowed size ({max_bytes // 1024} KiB)"
                )
        except ValueError as exc:
            if "exceeds maximum" in str(exc):
                raise
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(16384):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ValueError(
                f"Release metadata exceeds maximum allowed size ({max_bytes // 1024} KiB)"
            )
    try:
        parsed = json.loads(buf.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Release metadata is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Release metadata JSON root must be an object")
    return parsed


async def fetch_latest_core_release(
    url: str,
    *,
    current_version: str,
    policy: OutboundNetworkPolicy,
    session: aiohttp.ClientSession | None = None,
    timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    """Fetch latest ED-Bridge Core release metadata under outbound SSRF policy.

    Supports both the GitHub Releases API payload (``tag_name``, ``html_url``,
    ``name``, ``published_at``) and minimal custom JSON payloads
    (``version``, ``release_url`` / ``url``).
    """
    target_url = _validate_http_url(url)
    if not target_url:
        raise ValueError("Core release check URL must be a valid http:// or https:// URL")

    own_session = session is None
    sess = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_seconds))
    headers = {
        "Accept": "application/vnd.github+json, application/json",
        "User-Agent": f"EDBridge/{current_version}",
    }
    try:
        async with safe_request(
            sess,
            "GET",
            target_url,
            policy=policy,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
        ) as resp:
            if resp.status >= 400:
                raise ValueError(f"Core release check failed with HTTP {resp.status}")
            payload = await _read_bounded_json(resp, MAX_RELEASE_META_BYTES)
    finally:
        if own_session:
            await sess.close()

    if payload.get("draft") is True:
        raise ValueError("Latest release metadata is marked as draft")

    raw_tag = str(payload.get("tag_name") or payload.get("version") or "").strip()
    if not raw_tag:
        raise ValueError("Release metadata is missing 'tag_name' or 'version'")

    latest_version = _normalize_version(raw_tag)
    release_url = _validate_http_url(
        str(payload.get("html_url") or payload.get("release_url") or payload.get("url") or "")
    )
    release_name = str(payload.get("name") or raw_tag).strip()
    published_at = str(payload.get("published_at") or "").strip()
    is_prerelease = bool(payload.get("prerelease", False))
    update_available = (not is_prerelease) and is_newer_version(latest_version, current_version)

    return {
        "current_version": current_version,
        "latest_version": latest_version,
        "tag_name": raw_tag,
        "update_available": update_available,
        "release_url": release_url,
        "release_name": release_name,
        "published_at": published_at,
        "checked_url": target_url,
        "error": None,
    }


def is_update_check_due(
    snapshot: Mapping[str, Any] | None,
    *,
    interval_hours: int,
    now: datetime | None = None,
) -> bool:
    """Return True if no previous check exists or ``interval_hours`` have elapsed."""
    if not snapshot or not isinstance(snapshot, Mapping):
        return True
    raw_ts = str(snapshot.get("last_checked_at") or "").strip()
    if not raw_ts:
        return True
    try:
        parsed = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
    except ValueError:
        return True
    current = now or datetime.now(UTC)
    return (current - parsed) >= timedelta(hours=max(1, int(interval_hours)))


def reconcile_update_snapshot(
    snapshot: Mapping[str, Any] | None,
    *,
    current_version: str,
    installed_packs: Mapping[str, Any],
    enabled: bool,
    interval_hours: int,
    core_release_check_url: str,
    pack_catalog_urls: list[str],
) -> dict[str, Any]:
    """Reconcile a cached update snapshot against live runtime versions and settings."""
    snap = dict(snapshot) if isinstance(snapshot, Mapping) else {}
    raw_core = snap.get("core") if isinstance(snap.get("core"), Mapping) else {}
    latest_core = str(raw_core.get("latest_version") or "").strip() or None
    core_update_avail = bool(latest_core and is_newer_version(latest_core, current_version))
    core_info: dict[str, Any] = {
        "current_version": current_version,
        "latest_version": latest_core,
        "tag_name": str(raw_core.get("tag_name") or "").strip(),
        "update_available": core_update_avail,
        "release_url": _validate_http_url(str(raw_core.get("release_url") or "")),
        "release_name": str(raw_core.get("release_name") or "").strip(),
        "published_at": str(raw_core.get("published_at") or "").strip(),
        "checked_url": str(raw_core.get("checked_url") or core_release_check_url or "").strip(),
        "error": str(raw_core.get("error")).strip() if raw_core.get("error") else None,
    }

    raw_packs = snap.get("packs")
    cached_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(raw_packs, list):
        for entry in raw_packs:
            if isinstance(entry, Mapping):
                pid = str(entry.get("pack_id") or "").strip()
                if pid:
                    cached_by_id[pid] = dict(entry)

    reconciled_packs: list[dict[str, Any]] = []
    for pid, lp in sorted(installed_packs.items()):
        installed_ver = str(lp.manifest.pack.version)
        pack_name = str(lp.manifest.pack.name)
        source = str(lp.source)
        cached = cached_by_id.get(pid)
        if cached is None:
            min_core_installed = (
                str(lp.manifest.pack.min_core_version or "0.1.0").strip() or "0.1.0"
            )
            reconciled_packs.append(
                {
                    "pack_id": pid,
                    "name": pack_name,
                    "installed_version": installed_ver,
                    "latest_version": None,
                    "min_core_version": min_core_installed,
                    "core_compatible": is_core_version_compatible(
                        min_core_installed, current_version
                    ),
                    "update_available": False,
                    "source": source,
                    "can_auto_update": False,
                    "download_url": "",
                    "sha256": "",
                    "catalog_url": "",
                    "catalog_signature_status": "",
                    "publisher_trusted": False,
                }
            )
            continue
        latest_ver = str(cached.get("latest_version") or "").strip() or None
        min_core = str(cached.get("min_core_version") or "0.1.0").strip() or "0.1.0"
        core_compat = is_core_version_compatible(min_core, current_version)
        has_update = bool(latest_ver and is_newer_version(latest_ver, installed_ver))
        reconciled_packs.append(
            {
                "pack_id": pid,
                "name": pack_name,
                "installed_version": installed_ver,
                "latest_version": latest_ver,
                "min_core_version": min_core,
                "core_compatible": core_compat,
                "update_available": has_update,
                "source": source,
                "can_auto_update": bool(has_update and source == "directory" and core_compat),
                "download_url": str(cached.get("download_url") or ""),
                "sha256": str(cached.get("sha256") or ""),
                "catalog_url": str(cached.get("catalog_url") or ""),
                "catalog_signature_status": str(cached.get("catalog_signature_status") or ""),
                "publisher_trusted": bool(cached.get("publisher_trusted")),
            }
        )

    pack_updates_count = sum(1 for item in reconciled_packs if item["update_available"])
    total_updates = pack_updates_count + (1 if core_update_avail else 0)
    warnings = [str(w) for w in (snap.get("warnings") or []) if w]

    return {
        "ok": True,
        "enabled": bool(enabled),
        "interval_hours": int(interval_hours),
        "core_release_check_url": core_release_check_url,
        "pack_catalog_urls": list(pack_catalog_urls),
        "last_checked_at": snap.get("last_checked_at") or None,
        "source": str(snap.get("source") or "none"),
        "core": core_info,
        "packs": reconciled_packs,
        "core_update_available": core_update_avail,
        "pack_updates_available": pack_updates_count,
        "total_updates_available": total_updates,
        "warnings": warnings,
    }
