"""Pack Store onboarding, catalog, and update check mixin for BridgeApp."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime
from typing import Any

from edbridge import __version__

logger = logging.getLogger(__name__)

logger = logging.getLogger("edbridge.core.app")


class AppUpdatesMixin:
    """Pack Store onboarding, catalog browsing, update checks, and URL installation."""

    async def is_packs_onboarding_dismissed(self) -> bool:
        """Return True if an admin has dismissed the first-run Pack Store onboarding flow."""
        val = await self.state.get_state("core.studio", "packs_onboarding_dismissed")
        return bool(val)

    async def set_packs_onboarding_dismissed(self, dismissed: bool = True) -> None:
        """Persist the first-run Pack Store onboarding dismissal state."""
        await self.state.set_state("core.studio", "packs_onboarding_dismissed", bool(dismissed))

    async def packs_onboarding_needed(self) -> bool:
        """Return True when 0 Bridge Packs are installed and onboarding has not been dismissed."""
        if self.packs.packs:
            return False
        return not await self.is_packs_onboarding_dismissed()

    async def fetch_pack_catalog(
        self,
        catalog_url: str,
        *,
        session: Any | None = None,
    ) -> dict[str, Any]:
        """Fetch a remote static ``pack-index.json`` catalog under outbound SSRF policy."""
        from edbridge.core.pack_catalog import (
            fetch_pack_catalog as _fetch_catalog,
        )
        from edbridge.core.pack_catalog import (
            is_core_version_compatible,
            is_newer_version,
        )

        trusted_rows = await self.state.list_trusted_publishers()
        trusted_keys = {k["key_id"]: k["public_key_pem"] for k in trusted_rows}
        result = await _fetch_catalog(
            catalog_url,
            policy=self.config.effective_network_policy(),
            trusted_keys=trusted_keys,
            session=session,
        )
        for item in result.get("packs", []):
            existing = self.packs.get(str(item.get("pack_id") or ""))
            installed_ver = existing.manifest.pack.version if existing is not None else None
            min_core = str(item.get("min_core_version") or "0.1.0").strip() or "0.1.0"
            core_compat = is_core_version_compatible(min_core, __version__)
            item["already_installed"] = existing is not None
            item["installed_version"] = installed_ver
            item["installed_source"] = existing.source if existing is not None else None
            item["core_version"] = __version__
            item["core_compatible"] = core_compat
            item["core_compatibility_error"] = (
                ""
                if core_compat
                else f"Requires Core >= {min_core} (running {__version__})"
            )
            item["update_available"] = bool(
                installed_ver and is_newer_version(str(item.get("version") or ""), installed_ver)
            )
        result["core_version"] = __version__
        result["trust_mode"] = self.config.app.plugin_trust_mode
        return result

    async def install_pack_by_id(
        self,
        pack_id: str,
        *,
        catalog_urls: list[str] | None = None,
        overwrite: bool = True,
        session: Any | None = None,
    ) -> dict[str, Any]:
        """Resolve ``pack_id`` in configured catalogs, verify, install, and hot-reload."""
        from edbridge.core.pack_catalog import resolve_pack_in_catalogs

        urls = list(catalog_urls) if catalog_urls is not None else list(
            self.config.app.pack_catalog_urls
        )
        trusted_rows = await self.state.list_trusted_publishers()
        trusted_keys = {k["key_id"]: k["public_key_pem"] for k in trusted_rows}
        resolved = await resolve_pack_in_catalogs(
            pack_id,
            urls,
            policy=self.config.effective_network_policy(),
            trusted_keys=trusted_keys,
            session=session,
        )
        entry = resolved["entry"]
        result = await self.install_ebpack_url(
            str(entry["download_url"]),
            expected_sha256=str(entry.get("sha256") or ""),
            expected_pack_id=pack_id.strip(),
            overwrite=overwrite,
            session=session,
        )
        result["catalog_url"] = resolved["catalog_url"]
        result["catalog_signature_status"] = resolved["signature_status"]
        return result

    async def check_pack_updates(
        self,
        *,
        catalog_urls: list[str] | None = None,
        session: Any | None = None,
        _persist: bool = True,
    ) -> dict[str, Any]:
        """Check configured signed catalogs for newer versions of installed Bridge Packs."""
        from edbridge.core.pack_catalog import (
            is_core_version_compatible,
            is_newer_version,
            parse_semver_tuple,
        )

        urls = [
            u.strip()
            for u in (
                catalog_urls if catalog_urls is not None else self.config.app.pack_catalog_urls
            )
            if u and u.strip()
        ]
        warnings: list[str] = []
        best_by_pack: dict[str, tuple[int, Any, dict[str, Any]]] = {}

        for url in urls:
            try:
                cat = await self.fetch_pack_catalog(url, session=session)
            except Exception as exc:
                warnings.append(f"{url}: {exc}")
                continue
            sig_status = str(cat.get("signature_status") or "unsigned")
            if sig_status == "tampered":
                warnings.append(f"{url}: skipped tampered catalog")
                continue
            trust_rank = 1 if sig_status == "publisher_signed" else 0
            for item in cat.get("packs", []):
                pid = str(item.get("pack_id") or "").strip()
                if not pid:
                    continue
                ver_tuple = parse_semver_tuple(str(item.get("version") or ""))
                cand_record = {
                    **item,
                    "catalog_url": url,
                    "catalog_signature_status": sig_status,
                }
                prev = best_by_pack.get(pid)
                if prev is None or (trust_rank, ver_tuple) > (prev[0], prev[1]):
                    best_by_pack[pid] = (trust_rank, ver_tuple, cand_record)

        updates: list[dict[str, Any]] = []
        for pid, lp in sorted(self.packs.packs.items()):
            installed_ver = lp.manifest.pack.version
            found = best_by_pack.get(pid)
            if found is None:
                min_core_installed = (
                    str(lp.manifest.pack.min_core_version or "0.1.0").strip() or "0.1.0"
                )
                updates.append(
                    {
                        "pack_id": pid,
                        "name": lp.manifest.pack.name,
                        "installed_version": installed_ver,
                        "latest_version": None,
                        "min_core_version": min_core_installed,
                        "core_compatible": is_core_version_compatible(
                            min_core_installed, __version__
                        ),
                        "update_available": False,
                        "source": lp.source,
                        "can_auto_update": False,
                        "download_url": "",
                        "sha256": "",
                        "catalog_url": "",
                        "catalog_signature_status": "",
                        "publisher_trusted": False,
                    }
                )
                continue
            cand = found[2]
            latest_ver = str(cand.get("version") or "")
            min_core = str(cand.get("min_core_version") or "0.1.0").strip() or "0.1.0"
            core_compat = is_core_version_compatible(min_core, __version__)
            has_update = is_newer_version(latest_ver, installed_ver)
            updates.append(
                {
                    "pack_id": pid,
                    "name": lp.manifest.pack.name,
                    "installed_version": installed_ver,
                    "latest_version": latest_ver,
                    "min_core_version": min_core,
                    "core_compatible": core_compat,
                    "update_available": has_update,
                    "source": lp.source,
                    "can_auto_update": bool(
                        has_update and lp.source == "directory" and core_compat
                    ),
                    "download_url": str(cand.get("download_url") or ""),
                    "sha256": str(cand.get("sha256") or ""),
                    "catalog_url": str(cand.get("catalog_url") or ""),
                    "catalog_signature_status": str(cand.get("catalog_signature_status") or ""),
                    "publisher_trusted": bool(cand.get("publisher_trusted")),
                }
            )

        if _persist:
            existing = await self._load_cached_update_snapshot()
            merged = dict(existing or {})
            merged["last_checked_at"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            merged["source"] = "manual"
            merged["packs"] = updates
            merged["warnings"] = warnings
            await self._save_cached_update_snapshot(merged)

        return {
            "ok": True,
            "checked_catalogs": urls,
            "warnings": warnings,
            "updates": updates,
            "updates_available": sum(1 for u in updates if u["update_available"]),
        }

    async def _load_cached_update_snapshot(self) -> dict[str, Any] | None:
        if self._cached_update_status is not None:
            return self._cached_update_status
        stored = await self.state.get_state("core.updates", "last_check")
        if isinstance(stored, dict):
            self._cached_update_status = stored
            return stored
        return None

    async def _save_cached_update_snapshot(self, snapshot: dict[str, Any]) -> None:
        self._cached_update_status = snapshot
        with contextlib.suppress(Exception):
            await self.state.set_state("core.updates", "last_check", snapshot)

    async def get_update_status(self) -> dict[str, Any]:
        """Return cached Core + Bridge Pack update status reconciled with live versions."""
        from edbridge.core.updates import reconcile_update_snapshot

        cached = await self._load_cached_update_snapshot()
        return reconcile_update_snapshot(
            cached,
            current_version=__version__,
            installed_packs=self.packs.packs,
            enabled=self.config.app.update_check_enabled,
            interval_hours=self.config.app.update_check_interval_hours,
            core_release_check_url=self.config.app.core_release_check_url,
            pack_catalog_urls=list(self.config.app.pack_catalog_urls),
        )

    async def check_all_updates(
        self,
        *,
        catalog_urls: list[str] | None = None,
        core_url: str | None = None,
        session: Any | None = None,
        source: str = "manual",
    ) -> dict[str, Any]:
        """Check both Core release metadata and configured Pack catalogs for updates."""
        from edbridge.core.updates import fetch_latest_core_release, reconcile_update_snapshot

        async with self._update_check_lock:
            warnings: list[str] = []
            target_core_url = (
                core_url if core_url is not None else self.config.app.core_release_check_url
            ).strip()
            core_info: dict[str, Any] = {
                "current_version": __version__,
                "latest_version": None,
                "tag_name": "",
                "update_available": False,
                "release_url": "",
                "release_name": "",
                "published_at": "",
                "checked_url": target_core_url,
                "error": None,
            }
            if target_core_url:
                try:
                    core_info = await fetch_latest_core_release(
                        target_core_url,
                        current_version=__version__,
                        policy=self.config.effective_network_policy(),
                        session=session,
                    )
                except Exception as exc:
                    err_msg = str(exc)
                    core_info["error"] = err_msg
                    warnings.append(f"core ({target_core_url}): {err_msg}")

            pack_res = await self.check_pack_updates(
                catalog_urls=catalog_urls,
                session=session,
                _persist=False,
            )
            warnings.extend(pack_res.get("warnings") or [])

            raw_snapshot: dict[str, Any] = {
                "last_checked_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "source": source,
                "core": core_info,
                "packs": pack_res.get("updates") or [],
                "warnings": warnings,
            }
            await self._save_cached_update_snapshot(raw_snapshot)
            return reconcile_update_snapshot(
                raw_snapshot,
                current_version=__version__,
                installed_packs=self.packs.packs,
                enabled=self.config.app.update_check_enabled,
                interval_hours=self.config.app.update_check_interval_hours,
                core_release_check_url=self.config.app.core_release_check_url,
                pack_catalog_urls=list(self.config.app.pack_catalog_urls),
            )

    async def _background_update_check_tick(self) -> None:
        if not self.config.app.update_check_enabled or self._reload_lock.locked():
            return
        from edbridge.core.updates import is_update_check_due

        cached = await self._load_cached_update_snapshot()
        if not is_update_check_due(
            cached, interval_hours=self.config.app.update_check_interval_hours
        ):
            return
        try:
            res = await self.check_all_updates(source="background")
            if res.get("total_updates_available", 0) > 0:
                logger.info(
                    "Background update check found %d update(s) (core=%s, packs=%d)",
                    res["total_updates_available"],
                    res.get("core", {}).get("latest_version")
                    if res.get("core_update_available")
                    else "current",
                    res.get("pack_updates_available", 0),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Opt-in background update check failed", exc_info=True)

    async def inspect_ebpack_url(
        self,
        url: str,
        *,
        expected_sha256: str = "",
        session: Any | None = None,
    ) -> dict[str, Any]:
        """Download a remote ``.ebpack`` under SSRF policy and inspect/verify before install."""
        from edbridge.core.pack_catalog import download_ebpack_from_url

        raw_bytes, actual_sha = await download_ebpack_from_url(
            url,
            policy=self.config.effective_network_policy(),
            expected_sha256=expected_sha256,
            session=session,
        )
        report = await self.inspect_ebpack(raw_bytes)
        report["source_url"] = url.strip()
        report["archive_sha256"] = actual_sha
        return report

    async def install_ebpack_url(
        self,
        url: str,
        *,
        expected_sha256: str = "",
        expected_pack_id: str = "",
        overwrite: bool = True,
        session: Any | None = None,
    ) -> dict[str, Any]:
        """Download, verify (SSRF + SHA-256 + Ed25519), install, and hot-reload a remote pack."""
        from edbridge.core.pack_catalog import download_ebpack_from_url

        raw_bytes, actual_sha = await download_ebpack_from_url(
            url,
            policy=self.config.effective_network_policy(),
            expected_sha256=expected_sha256,
            session=session,
        )
        result = await self.install_ebpack(
            raw_bytes, overwrite=overwrite, expected_pack_id=expected_pack_id
        )
        result["source_url"] = url.strip()
        result["archive_sha256"] = actual_sha
        return result
