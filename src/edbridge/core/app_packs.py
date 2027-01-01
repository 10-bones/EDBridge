"""Bridge Pack discovery, installation, rollback, recipe, and setup mixin for BridgeApp."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from edbridge import __version__
from edbridge.core.auth import (
    generate_token,
)
from edbridge.core.config import (
    RouteEntryConfig,
    TargetEntryConfig,
)
from edbridge.core.packs import (
    MAX_EBPACK_BYTES,
    PACK_SIGNATURE_FILENAME,
    LoadedPack,
    PackSignatureBundle,
    _safe_rel_path,
    build_companion_archive,
    build_pack_archive,
    discover_directory_pack_sources,
    discover_entrypoint_packs,
    hash_pack_directory,
    inspect_ebpack_bytes,
    load_pack_manifest,
    load_pack_plugin_classes,
    load_pack_recipe,
    render_companion_config,
    verify_pack_signature,
)
from edbridge.core.state import _run_cleanup_shielded
from edbridge.core.templates import ReportTemplate

logger = logging.getLogger("edbridge.core.app")


class AppPacksMixin:
    """Pack lifecycle, archive inspection, rollback snapshots, recipes, and setup."""

    async def _discover_and_load_packs(self) -> None:
        """Discover, verify, and register Bridge Packs from explicit paths, wheels, and disk."""
        from edbridge.core.pack_catalog import is_core_version_compatible

        candidates: list[
            tuple[Path, Literal["explicit", "entrypoint", "directory"], Path | None]
        ] = [(p, "explicit", None) for p in self._explicit_pack_dirs]
        if self._discover_entrypoints:
            for p in discover_entrypoint_packs():
                candidates.append((p, "entrypoint", None))
        if self._discover_directory_packs:
            packs_dir = self._resolved_packs_dir()
            for p, arc in discover_directory_pack_sources(packs_dir):
                candidates.append((p, "directory", arc))

        if not candidates:
            return

        trusted_keys_rows = await self.state.list_trusted_publishers()
        trusted_keys = {k["key_id"]: k["public_key_pem"] for k in trusted_keys_rows}
        existing_ids = {p.plugin_id for p in self._plugin_instances}
        seen_dirs: set[Path] = set()
        resolved_packs: dict[str, tuple[LoadedPack, PackSignatureBundle | None]] = {}

        # Phase 1: validate and resolve winning pack source per pack_id before
        # instantiating any plugins so PackRegistry and active runtime plugins
        # always come from the exact same archive/directory.
        for pack_dir, source, archive_path in candidates:
            resolved = pack_dir.resolve()
            if resolved in seen_dirs:
                continue
            seen_dirs.add(resolved)
            try:
                manifest = load_pack_manifest(resolved)
            except Exception as exc:
                logger.warning("Skipping invalid Bridge Pack at %s: %s", resolved, exc)
                continue

            if not is_core_version_compatible(manifest.pack.min_core_version, __version__):
                logger.warning(
                    "Blocked incompatible Bridge Pack '%s' (v%s): requires Core >= %s "
                    "(running %s)",
                    manifest.pack.pack_id,
                    manifest.pack.version,
                    manifest.pack.min_core_version,
                    __version__,
                )
                continue

            tree_sha = hash_pack_directory(resolved)
            sig_status = "unsigned"
            sig_detail = "No detached bridge-pack.sig.json"
            sig_bundle: PackSignatureBundle | None = None
            sig_file = resolved / PACK_SIGNATURE_FILENAME
            if sig_file.is_file():
                try:
                    bundle = PackSignatureBundle.model_validate_json(
                        sig_file.read_text(encoding="utf-8")
                    )
                    pub_pem = trusted_keys.get(bundle.key_id)
                    if pub_pem:
                        ok_sig, detail = verify_pack_signature(bundle, resolved, pub_pem)
                        sig_status = "publisher_signed" if ok_sig else "tampered"
                        sig_detail = detail
                        if ok_sig:
                            sig_bundle = bundle
                    else:
                        sig_status = "untrusted_key"
                        sig_detail = (
                            f"Signed by unpinned publisher key '{bundle.key_id}' "
                            f"({bundle.publisher})"
                        )
                except Exception as exc:
                    sig_status = "tampered"
                    sig_detail = f"Invalid pack signature: {exc}"

            if sig_status == "tampered":
                logger.warning(
                    "Blocked tampered Bridge Pack '%s': %s", manifest.pack.pack_id, sig_detail
                )
                continue
            if (
                self.config.app.plugin_trust_mode == "strict"
                and source == "directory"
                and sig_status != "publisher_signed"
            ):
                logger.warning(
                    "Blocked unsigned/untrusted directory Bridge Pack '%s' in strict mode: %s",
                    manifest.pack.pack_id,
                    sig_detail,
                )
                continue

            comp_digests: dict[str, dict[str, str]] = {}
            for comp in manifest.data.companions:
                try:
                    _raw, fname, sha = build_companion_archive(resolved, comp)
                    comp_digests[comp.companion_id] = {"filename": fname, "sha256": sha}
                except Exception as exc:
                    logger.warning(
                        "Pack '%s' companion '%s' archive check failed: %s",
                        manifest.pack.pack_id,
                        comp.companion_id,
                        exc,
                    )

            loaded = LoadedPack(
                manifest=manifest,
                root_dir=resolved,
                source=source,
                archive_path=archive_path,
                tree_sha256=tree_sha,
                signature_status=sig_status,
                signature_detail=sig_detail,
                companion_digests=comp_digests,
            )
            prev_entry = resolved_packs.pop(manifest.pack.pack_id, None)
            if prev_entry is not None:
                logger.warning(
                    "Duplicate Bridge Pack '%s' at %s (v%s) overrides earlier source %s (v%s)",
                    manifest.pack.pack_id,
                    archive_path or resolved,
                    manifest.pack.version,
                    prev_entry[0].archive_path or prev_entry[0].root_dir,
                    prev_entry[0].manifest.pack.version,
                )
            resolved_packs[manifest.pack.pack_id] = (loaded, sig_bundle)

        # Verify pending pack install target BEFORE loading or instantiating any plugins
        # so a shadowed duplicate archive can never execute before rollback.
        expected_install = getattr(self, "_expected_install_pack", None)
        if expected_install is not None:
            exp_pid, exp_arc, exp_ver, exp_sha = expected_install
            resolved_entry = resolved_packs.get(exp_pid)
            if resolved_entry is None:
                raise RuntimeError(
                    f"Pack '{exp_pid}' did not activate after reload; rolled back"
                )
            resolved_pack = resolved_entry[0]
            if exp_ver and resolved_pack.manifest.pack.version != exp_ver:
                raise RuntimeError(
                    f"Pack '{exp_pid}' expected version '{exp_ver}' but active "
                    f"version is '{resolved_pack.manifest.pack.version}'; rolled back"
                )
            if (
                resolved_pack.source != "directory"
                or resolved_pack.archive_path is None
                or resolved_pack.archive_path.resolve() != exp_arc
            ):
                raise RuntimeError(
                    f"Pack '{exp_pid}' did not activate from installed archive "
                    f"'{exp_arc.name}' (active source: "
                    f"{resolved_pack.archive_path or resolved_pack.root_dir}); rolled back"
                )
            if exp_sha and resolved_pack.tree_sha256 != exp_sha:
                raise RuntimeError(
                    f"Pack '{exp_pid}' active content hash did not match installed archive; "
                    "rolled back"
                )

        # Phase 2: register resolved packs and load their plugins
        for loaded, sig_bundle in resolved_packs.values():
            manifest = loaded.manifest
            resolved = loaded.root_dir
            source = loaded.source
            sig_status = loaded.signature_status
            sig_detail = loaded.signature_detail
            self.packs.register(loaded)

            for cls in load_pack_plugin_classes(loaded):
                try:
                    instance = cls()
                except Exception as exc:
                    logger.warning(
                        "Failed instantiating plugin '%s' from pack '%s': %s",
                        getattr(cls, "__name__", cls),
                        manifest.pack.pack_id,
                        exc,
                    )
                    continue
                if instance.plugin_id not in existing_ids:
                    self._plugin_instances.append(instance)
                    self._plugin_factories.append(cls)
                    if source == "directory":
                        self._external_plugin_ids.add(instance.plugin_id)
                    if sig_status == "publisher_signed" and sig_bundle is not None:
                        src_file = inspect.getsourcefile(cls)
                        in_pack_tree = bool(
                            src_file and Path(src_file).resolve().is_relative_to(resolved)
                        )
                        if in_pack_tree:
                            self._pack_verified_plugins[instance.plugin_id] = {
                                "status": "publisher_signed",
                                "detail": (
                                    f"Verified via Bridge Pack '{manifest.pack.pack_id}' "
                                    f"({sig_detail})"
                                ),
                                "publisher": sig_bundle.publisher,
                                "key_id": sig_bundle.key_id,
                                "signed_at": sig_bundle.signed_at,
                                "pack_id": manifest.pack.pack_id,
                            }
                    existing_ids.add(instance.plugin_id)

    def _sync_ai_skills(self) -> None:
        """Refresh the AI Skills Library from authorized Bridge Packs and active plugins."""
        self.ai.skills.clear_external()
        trust_mode = self.config.ai.skill_trust_mode
        active_plugins = set(self.registry.plugins.keys())

        # 1. Bridge Pack skills (under <pack_root>/server/skills/)
        for lp in sorted(self.packs.packs.values(), key=lambda x: x.manifest.pack.pack_id):
            pack_id = lp.manifest.pack.pack_id
            skills_root = (lp.root_dir / "server" / "skills").resolve()
            for sk in lp.manifest.server.skills:
                if sk.required_plugin and sk.required_plugin not in active_plugins:
                    continue
                spath = _safe_rel_path(lp.root_dir, sk.file)
                if spath is None or not spath.is_file():
                    logger.warning("Pack '%s' skill file '%s' not found", pack_id, sk.file)
                    continue
                try:
                    spath.relative_to(skills_root)
                except ValueError:
                    logger.warning(
                        "Pack '%s' skill '%s' escapes server/skills/: %s",
                        pack_id,
                        sk.skill_id,
                        sk.file,
                    )
                    continue
                try:
                    raw_md = spath.read_text(encoding="utf-8")
                except Exception as exc:
                    logger.warning("Failed reading pack skill '%s': %s", spath, exc)
                    continue
                self.ai.skills.register_external_skill(
                    source_kind="pack",
                    source_id=pack_id,
                    trust_status=lp.signature_status,
                    raw_markdown=raw_md,
                    local_skill_id=sk.skill_id,
                    fallback_description=sk.description,
                    source_path=str(spath),
                    pack_source=lp.source,
                    skill_trust_mode=trust_mode,
                )

        # 2. Plugin manifest skills (file inside plugin package dir or inline content)
        for pid, plugin in sorted(self.registry.plugins.items()):
            manifest = plugin.get_manifest()
            if not manifest.skills:
                continue
            trust_status = str(
                (self._plugin_trust_status.get(pid) or {}).get("status", "unsigned")
            )
            src_file = inspect.getsourcefile(type(plugin))
            pkg_root = Path(src_file).resolve().parent if src_file else None
            for sk in manifest.skills:
                raw_md = ""
                source_path = ""
                if sk.file:
                    if pkg_root is None:
                        logger.warning(
                            "Plugin '%s' skill '%s' specifies file but source dir is unknown",
                            pid,
                            sk.skill_id,
                        )
                        continue
                    spath = _safe_rel_path(pkg_root, sk.file)
                    if spath is None or not spath.is_file():
                        logger.warning(
                            "Plugin '%s' skill file '%s' not found", pid, sk.file
                        )
                        continue
                    raw_md = spath.read_text(encoding="utf-8")
                    source_path = str(spath)
                elif sk.content.strip():
                    raw_md = sk.content
                else:
                    continue
                self.ai.skills.register_external_skill(
                    source_kind="plugin",
                    source_id=pid,
                    trust_status=trust_status,
                    raw_markdown=raw_md,
                    local_skill_id=sk.skill_id,
                    fallback_name=sk.name,
                    fallback_description=sk.description,
                    fallback_tags=sk.tags,
                    fallback_min_role=sk.min_role,
                    source_path=source_path,
                    skill_trust_mode=trust_mode,
                )

    def _resolved_packs_dir(self) -> Path:
        packs_dir = Path(self.config.app.packs_dir)
        if self.config_path is not None and not packs_dir.is_absolute():
            packs_dir = self.config_path.parent / packs_dir
        return packs_dir.resolve()

    @staticmethod
    def _is_owned_rollback_archive_name(pack_id: str, filename: str) -> bool:
        """Return True only when ``filename`` is a valid rollback archive owned by ``pack_id``."""
        if not filename or "/" in filename or "\\" in filename:
            return False
        if filename == f"{pack_id}.ebpack":
            return True
        if re.fullmatch(rf"{re.escape(pack_id)}@[0-9a-f]{{16}}\.ebpack", filename):
            return True
        return bool(re.fullmatch(rf"{re.escape(pack_id)}-[0-9a-f]{{16}}\.ebpack", filename))

    def _pack_rollback_paths(self, pack_id: str) -> tuple[Path, Path] | None:
        from edbridge.core.pack_catalog import is_valid_pack_id

        pid = (pack_id or "").strip()
        if not is_valid_pack_id(pid):
            return None
        packs_dir = self._resolved_packs_dir()
        arc = _safe_rel_path(packs_dir, f".rollback/{pid}.ebpack")
        meta = _safe_rel_path(packs_dir, f".rollback/{pid}.json")
        if arc is None or meta is None:
            return None
        return arc, meta

    def _load_verified_rollback_snapshot(
        self, pack_id: str
    ) -> tuple[dict[str, Any], bytes] | None:
        """Load and SHA-256-verify the active rollback snapshot pair for ``pack_id``."""
        paths = self._pack_rollback_paths(pack_id)
        if paths is None:
            return None
        legacy_arc_path, meta_path = paths
        rb_dir = meta_path.parent
        if rb_dir.is_symlink() or not meta_path.is_file() or meta_path.is_symlink():
            return None
        try:
            parsed = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(parsed, dict):
            return None
        if str(parsed.get("pack_id") or "").strip() != pack_id.strip():
            return None
        expected_sha = str(parsed.get("archive_sha256") or "").strip().lower()
        if len(expected_sha) != 64 or any(c not in "0123456789abcdef" for c in expected_sha):
            return None
        archive_file = str(parsed.get("archive_file") or "").strip()
        if archive_file:
            if not self._is_owned_rollback_archive_name(pack_id, archive_file):
                return None
            arc_path = _safe_rel_path(rb_dir, archive_file)
        else:
            arc_path = legacy_arc_path
        if arc_path is None or not arc_path.is_file() or arc_path.is_symlink():
            return None
        try:
            if arc_path.stat().st_size > MAX_EBPACK_BYTES:
                return None
            raw = arc_path.read_bytes()
        except OSError:
            return None
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != expected_sha:
            logger.warning(
                "Ignoring corrupted/mismatched rollback snapshot for pack '%s' "
                "(expected sha256=%s, actual=%s)",
                pack_id,
                expected_sha[:16],
                actual_sha[:16],
            )
            return None
        info: dict[str, Any] = {
            "pack_id": pack_id,
            "version": str(parsed.get("version") or ""),
            "saved_at": str(parsed.get("saved_at") or ""),
            "archive_file": arc_path.name,
            "archive_sha256": actual_sha,
            "replaced_by_version": str(parsed.get("replaced_by_version") or ""),
        }
        return info, raw

    def get_pack_rollback_info(self, pack_id: str) -> dict[str, Any] | None:
        """Return verified rollback snapshot metadata for a directory pack, if available."""
        loaded = self._load_verified_rollback_snapshot(pack_id)
        if loaded is None:
            return None
        return loaded[0]

    def serialize_packs_catalog(self) -> list[dict[str, Any]]:
        """Serialize loaded packs enriched with runtime rollback snapshot availability."""
        items = self.packs.serialize_catalog()
        for item in items:
            pid = str(item.get("pack_id") or "")
            rb = self.get_pack_rollback_info(pid) if item.get("source") == "directory" else None
            item["rollback_available"] = rb is not None
            item["rollback_version"] = rb.get("version") or None if rb else None
            item["rollback_saved_at"] = rb.get("saved_at") or None if rb else None
        return items

    def _save_pack_rollback_snapshot(
        self,
        pack_id: str,
        prev_archive_bytes: bytes,
        *,
        previous_version: str,
        replaced_by_version: str,
    ) -> dict[str, Any] | None:
        paths = self._pack_rollback_paths(pack_id)
        if paths is None or not prev_archive_bytes:
            return None
        if len(prev_archive_bytes) > MAX_EBPACK_BYTES:
            raise ValueError(
                f"Previous pack archive exceeds maximum size ({MAX_EBPACK_BYTES} bytes)"
            )
        legacy_arc_path, meta_path = paths
        rb_dir = meta_path.parent
        if rb_dir.is_symlink():
            raise ValueError("Refusing to write pack rollback into symlinked directory")
        rb_dir.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256(prev_archive_bytes).hexdigest()
        saved_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        # Use '@' separator (disallowed in valid pack_ids) so generation archives
        # can never collide with legacy '<sibling_pack_id>.ebpack' files.
        archive_file = f"{pack_id}@{sha[:16]}.ebpack"
        gen_arc_path = _safe_rel_path(rb_dir, archive_file)
        if gen_arc_path is None:
            raise ValueError(f"Invalid rollback archive filename '{archive_file}'")

        # Check whether the currently committed metadata already references this content hash
        prev_referenced_file = ""
        if meta_path.is_file() and not meta_path.is_symlink():
            with contextlib.suppress(Exception):
                old_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(old_meta, dict):
                    prev_referenced_file = str(old_meta.get("archive_file") or "")

        tmp_arc: Path | None = None
        tmp_meta: Path | None = None
        created_new_gen = False
        meta_committed = False
        try:
            need_write_gen = True
            if gen_arc_path.is_file() and not gen_arc_path.is_symlink():
                with contextlib.suppress(OSError):
                    if (
                        gen_arc_path.stat().st_size == len(prev_archive_bytes)
                        and hashlib.sha256(gen_arc_path.read_bytes()).hexdigest() == sha
                    ):
                        need_write_gen = False
            if need_write_gen:
                if gen_arc_path.is_symlink():
                    raise ValueError(
                        f"Refusing to overwrite symlinked rollback archive '{gen_arc_path.name}'"
                    )
                with tempfile.NamedTemporaryFile(
                    mode="wb", dir=rb_dir, prefix=f".{pack_id}-rb-", suffix=".tmp", delete=False
                ) as fh:
                    fh.write(prev_archive_bytes)
                    tmp_arc = Path(fh.name)
                tmp_arc.replace(gen_arc_path)
                tmp_arc = None
                created_new_gen = True
            meta = {
                "pack_id": pack_id,
                "version": previous_version,
                "saved_at": saved_at,
                "archive_file": archive_file,
                "archive_sha256": sha,
                "replaced_by_version": replaced_by_version,
            }
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=rb_dir,
                prefix=f".{pack_id}-rbmeta-",
                suffix=".tmp",
                delete=False,
            ) as fh:
                json.dump(meta, fh, indent=2)
                tmp_meta = Path(fh.name)
            tmp_meta.replace(meta_path)
            tmp_meta = None
            meta_committed = True

            # Best-effort prune superseded generation archives belonging strictly to pack_id
            gen_pattern = re.compile(rf"^{re.escape(pack_id)}@[0-9a-f]{{16}}\.ebpack$")
            with contextlib.suppress(OSError):
                for cand in rb_dir.iterdir():
                    if (
                        cand.name != archive_file
                        and gen_pattern.match(cand.name)
                        and cand.is_file()
                        and not cand.is_symlink()
                    ):
                        with contextlib.suppress(OSError):
                            cand.unlink(missing_ok=True)
            if (
                prev_referenced_file
                and prev_referenced_file != archive_file
                and self._is_owned_rollback_archive_name(pack_id, prev_referenced_file)
            ):
                prev_cand = _safe_rel_path(rb_dir, prev_referenced_file)
                if prev_cand is not None and prev_cand.is_file() and not prev_cand.is_symlink():
                    sibling_meta = _safe_rel_path(rb_dir, f"{prev_cand.stem}.json")
                    if sibling_meta is None or not sibling_meta.exists():
                        with contextlib.suppress(OSError):
                            prev_cand.unlink(missing_ok=True)
            if legacy_arc_path.is_file() and not legacy_arc_path.is_symlink():
                with contextlib.suppress(OSError):
                    legacy_arc_path.unlink(missing_ok=True)
            return meta
        finally:
            if tmp_arc is not None and tmp_arc.exists():
                tmp_arc.unlink(missing_ok=True)
            if tmp_meta is not None and tmp_meta.exists():
                tmp_meta.unlink(missing_ok=True)
            if not meta_committed and created_new_gen and prev_referenced_file != archive_file:
                with contextlib.suppress(OSError):
                    gen_arc_path.unlink(missing_ok=True)

    async def inspect_ebpack(self, archive_bytes: bytes) -> dict[str, Any]:
        """Inspect and cryptographically verify an uploaded .ebpack archive before install."""
        trusted_rows = await self.state.list_trusted_publishers()
        trusted_keys = {k["key_id"]: k["public_key_pem"] for k in trusted_rows}
        strict = self.config.app.plugin_trust_mode == "strict"
        report = inspect_ebpack_bytes(
            archive_bytes,
            trusted_keys=trusted_keys,
            strict=strict,
            core_version=__version__,
        )
        pid = str(report.get("pack_id") or "")
        existing = self.packs.get(pid) if pid else None
        report["already_installed"] = existing is not None
        report["installed_source"] = existing.source if existing is not None else None
        report["trust_mode"] = self.config.app.plugin_trust_mode
        return report

    async def install_ebpack(
        self,
        archive_bytes: bytes,
        *,
        overwrite: bool = True,
        expected_pack_id: str = "",
    ) -> dict[str, Any]:
        """Verify, install a .ebpack archive into packs_dir, and hot-reload BridgeApp."""
        report = await self.inspect_ebpack(archive_bytes)
        if not report.get("ok"):
            errs = "; ".join(report.get("errors") or ["Pack verification failed"])
            raise ValueError(errs)
        pack_id = str(report.get("pack_id") or "").strip()
        if not pack_id:
            raise ValueError("Pack manifest missing pack_id")
        want_id = expected_pack_id.strip()
        if want_id and pack_id != want_id:
            raise ValueError(
                f"Pack ID mismatch: expected '{want_id}', but archive contains '{pack_id}'"
            )

        async with self._reload_lock:
            return await self._install_ebpack_unlocked(
                archive_bytes,
                pack_id=pack_id,
                report=report,
                overwrite=overwrite,
            )

    async def _install_ebpack_unlocked(
        self,
        archive_bytes: bytes,
        *,
        pack_id: str,
        report: dict[str, Any],
        overwrite: bool = True,
    ) -> dict[str, Any]:
        """Install verified ``.ebpack`` bytes while ``self._reload_lock`` is held."""
        existing = self.packs.get(pack_id)
        if existing is not None and existing.source == "entrypoint":
            raise ValueError(
                f"Pack '{pack_id}' is installed via a Python wheel entry point; "
                "manage it with pip instead of uploading an archive"
            )
        if existing is not None and not overwrite:
            raise FileExistsError(f"Pack '{pack_id}' is already installed")

        packs_dir = self._resolved_packs_dir()
        packs_dir.mkdir(parents=True, exist_ok=True)
        dest_arc = _safe_rel_path(packs_dir, f"{pack_id}.ebpack")
        if dest_arc is None:
            raise ValueError(f"Invalid pack_id '{pack_id}'")
        extracted_dir = _safe_rel_path(packs_dir, f".extracted/{pack_id}")
        legacy_dir = _safe_rel_path(packs_dir, pack_id)
        if legacy_dir is not None and legacy_dir.is_symlink():
            raise ValueError(
                f"Refusing to replace symlinked pack directory '{legacy_dir.name}'"
            )
        if not overwrite and (
            dest_arc.exists() or (legacy_dir is not None and legacy_dir.exists())
        ):
            raise FileExistsError(
                f"Pack '{pack_id}' already exists on disk (use overwrite=True to replace)"
            )
        expected_version = str(report.get("version") or "").strip()
        expected_tree_sha = str(report.get("tree_sha256") or "").strip()

        # Resolve any noncanonical source archive or unpacked directory for the loaded pack
        prev_noncanonical_arc: Path | None = None
        prev_noncanonical_extracted: Path | None = None
        prev_noncanonical_dir: Path | None = None
        extracted_root = (packs_dir / ".extracted").resolve()
        if existing is not None and existing.source == "directory":
            if (
                existing.archive_path is not None
                and not existing.archive_path.is_symlink()
                and existing.archive_path.is_file()
                and existing.archive_path.resolve().is_relative_to(packs_dir)
                and existing.archive_path.resolve() != dest_arc.resolve()
            ):
                prev_noncanonical_arc = existing.archive_path.resolve()
                cand_ext = _safe_rel_path(
                    packs_dir, f".extracted/{prev_noncanonical_arc.stem}"
                )
                if cand_ext is not None and cand_ext.exists():
                    prev_noncanonical_extracted = cand_ext
            elif (
                existing.archive_path is None
                and not existing.root_dir.is_symlink()
                and existing.root_dir.is_dir()
                and existing.root_dir.resolve().is_relative_to(packs_dir)
                and not existing.root_dir.resolve().is_relative_to(extracted_root)
                and (legacy_dir is None or existing.root_dir.resolve() != legacy_dir.resolve())
            ):
                prev_noncanonical_dir = existing.root_dir.resolve()

        backup_dir = Path(tempfile.mkdtemp(prefix=f".{pack_id}-bak-", dir=packs_dir))
        had_prev_arc = dest_arc.exists()
        had_prev_extracted = bool(extracted_dir is not None and extracted_dir.exists())
        had_prev_legacy_dir = bool(
            legacy_dir is not None and legacy_dir.is_dir() and not legacy_dir.is_symlink()
        )
        prev_discover = self._discover_directory_packs
        prev_version = existing.manifest.pack.version if existing is not None else ""
        prev_rollback_bytes: bytes | None = None
        if had_prev_arc:
            shutil.copy2(dest_arc, backup_dir / "prev.ebpack")
        if prev_noncanonical_arc is not None:
            shutil.copy2(prev_noncanonical_arc, backup_dir / "prev_noncanonical.ebpack")
        if prev_noncanonical_extracted is not None:
            shutil.copytree(prev_noncanonical_extracted, backup_dir / "prev_noncanonical_ext")
        if had_prev_extracted and extracted_dir is not None:
            shutil.copytree(extracted_dir, backup_dir / "prev_extracted")
        if had_prev_legacy_dir and legacy_dir is not None:
            shutil.copytree(legacy_dir, backup_dir / "prev_legacy_dir")
        if prev_noncanonical_dir is not None:
            shutil.copytree(prev_noncanonical_dir, backup_dir / "prev_noncanonical_dir")

        # Select rollback snapshot bytes strictly from the active loaded pack source
        if existing is not None and existing.source == "directory":
            if prev_noncanonical_arc is not None:
                prev_rollback_bytes = (backup_dir / "prev_noncanonical.ebpack").read_bytes()
            elif (
                existing.archive_path is not None
                and had_prev_arc
                and existing.archive_path.resolve() == dest_arc.resolve()
            ):
                prev_rollback_bytes = (backup_dir / "prev.ebpack").read_bytes()
            elif prev_noncanonical_dir is not None:
                with contextlib.suppress(Exception):
                    arc_out, _ = build_pack_archive(
                        backup_dir / "prev_noncanonical_dir",
                        backup_dir / "prev_noncanonical_dir.ebpack",
                    )
                    prev_rollback_bytes = arc_out.read_bytes()
            elif had_prev_legacy_dir:
                with contextlib.suppress(Exception):
                    arc_out, _ = build_pack_archive(
                        backup_dir / "prev_legacy_dir",
                        backup_dir / "prev_legacy.ebpack",
                    )
                    prev_rollback_bytes = arc_out.read_bytes()
            elif had_prev_arc:
                prev_rollback_bytes = (backup_dir / "prev.ebpack").read_bytes()

        def _restore_pack_backup() -> None:
            if had_prev_arc:
                bak_arc = backup_dir / "prev.ebpack"
                if bak_arc.exists():
                    tmp_restore = dest_arc.with_suffix(".ebpack.restore")
                    shutil.copy2(bak_arc, tmp_restore)
                    tmp_restore.replace(dest_arc)
            elif dest_arc.exists():
                dest_arc.unlink(missing_ok=True)
            if prev_noncanonical_arc is not None:
                bak_nc = backup_dir / "prev_noncanonical.ebpack"
                if bak_nc.exists():
                    tmp_nc = prev_noncanonical_arc.with_suffix(".ebpack.restore")
                    shutil.copy2(bak_nc, tmp_nc)
                    tmp_nc.replace(prev_noncanonical_arc)
            if prev_noncanonical_extracted is not None:
                if prev_noncanonical_extracted.exists():
                    shutil.rmtree(prev_noncanonical_extracted, ignore_errors=True)
                bak_nc_ext = backup_dir / "prev_noncanonical_ext"
                if bak_nc_ext.exists():
                    prev_noncanonical_extracted.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(bak_nc_ext, prev_noncanonical_extracted)
            if extracted_dir is not None:
                if extracted_dir.exists():
                    shutil.rmtree(extracted_dir, ignore_errors=True)
                if had_prev_extracted and (backup_dir / "prev_extracted").exists():
                    extracted_dir.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(backup_dir / "prev_extracted", extracted_dir)
            if legacy_dir is not None:
                if legacy_dir.exists():
                    shutil.rmtree(legacy_dir, ignore_errors=True)
                if had_prev_legacy_dir and (backup_dir / "prev_legacy_dir").exists():
                    shutil.copytree(backup_dir / "prev_legacy_dir", legacy_dir)
            if prev_noncanonical_dir is not None:
                if prev_noncanonical_dir.exists():
                    shutil.rmtree(prev_noncanonical_dir, ignore_errors=True)
                bak_nc_dir = backup_dir / "prev_noncanonical_dir"
                if bak_nc_dir.exists():
                    shutil.copytree(bak_nc_dir, prev_noncanonical_dir)
            self._discover_directory_packs = prev_discover

        tmp_path: Path | None = None
        install_succeeded = False
        rollback_succeeded = False
        try:
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=packs_dir,
                    prefix=f".{pack_id}-",
                    suffix=".ebpack.tmp",
                    delete=False,
                ) as fh:
                    fh.write(archive_bytes)
                    tmp_path = Path(fh.name)
                tmp_path.replace(dest_arc)
                tmp_path = None
            finally:
                if tmp_path is not None and tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)

            if had_prev_legacy_dir and legacy_dir is not None and legacy_dir.is_dir():
                shutil.rmtree(legacy_dir)
            if prev_noncanonical_arc is not None and prev_noncanonical_arc.exists():
                prev_noncanonical_arc.unlink(missing_ok=True)
            if prev_noncanonical_extracted is not None and prev_noncanonical_extracted.exists():
                shutil.rmtree(prev_noncanonical_extracted, ignore_errors=True)
            if prev_noncanonical_dir is not None and prev_noncanonical_dir.is_dir():
                shutil.rmtree(prev_noncanonical_dir)

            from edbridge.core.registry import _PACK_SOURCE_FINDER

            _PACK_SOURCE_FINDER.unregister_prefix(f"edbridge_pack_{pack_id}")
            self._discover_directory_packs = True
            self._suppress_reload_stream_refresh = True
            self._expected_install_pack = (
                pack_id,
                dest_arc.resolve(),
                expected_version,
                expected_tree_sha,
            )
            try:
                await self._reload_unlocked(self.config)
            finally:
                self._expected_install_pack = None
                self._suppress_reload_stream_refresh = False
            loaded = self.packs.get(pack_id)
            if loaded is None:
                raise RuntimeError(
                    f"Pack '{pack_id}' did not activate after reload; rolled back"
                )
            if expected_version and loaded.manifest.pack.version != expected_version:
                raise RuntimeError(
                    f"Pack '{pack_id}' expected version '{expected_version}' but active "
                    f"version is '{loaded.manifest.pack.version}'; rolled back"
                )
            if (
                loaded.source != "directory"
                or loaded.archive_path is None
                or loaded.archive_path.resolve() != dest_arc.resolve()
            ):
                raise RuntimeError(
                    f"Pack '{pack_id}' did not activate from installed archive "
                    f"'{dest_arc.name}' (active source: "
                    f"{loaded.archive_path or loaded.root_dir}); rolled back"
                )
            if expected_tree_sha and loaded.tree_sha256 != expected_tree_sha:
                raise RuntimeError(
                    f"Pack '{pack_id}' active content hash did not match installed archive; "
                    "rolled back"
                )
            rollback_meta: dict[str, Any] | None = None
            rollback_warning: str | None = None
            if (
                existing is not None
                and existing.source == "directory"
                and prev_rollback_bytes is not None
                and prev_rollback_bytes != archive_bytes
            ):
                try:
                    rollback_meta = self._save_pack_rollback_snapshot(
                        pack_id,
                        prev_rollback_bytes,
                        previous_version=prev_version,
                        replaced_by_version=loaded.manifest.pack.version,
                    )
                except Exception as rb_exc:
                    rollback_warning = f"Failed saving rollback snapshot: {rb_exc}"
                    logger.warning(
                        "Installed pack '%s' v%s, but failed saving rollback snapshot for v%s: %s",
                        pack_id,
                        loaded.manifest.pack.version,
                        prev_version,
                        rb_exc,
                    )
            self.notify_stream_refresh(
                ["status", "routes", "timers", "deliveries", "packs"], reason="reload"
            )
            install_succeeded = True
            self.audit.record(
                "pack.installed",
                target=pack_id,
                detail={
                    "version": loaded.manifest.pack.version,
                    "signature_status": loaded.signature_status,
                },
            )
            return {
                "ok": True,
                "pack_id": pack_id,
                "version": loaded.manifest.pack.version,
                "signature_status": loaded.signature_status,
                "archive_path": str(dest_arc),
                "rollback_saved": rollback_meta is not None,
                "rollback_version": (rollback_meta or {}).get("version") or None,
                "rollback_warning": rollback_warning,
                "report": report,
            }
        except BaseException:

            async def _rollback_pack() -> None:
                nonlocal rollback_succeeded
                _restore_pack_backup()
                await self._reload_unlocked(self.config)
                rollback_succeeded = True

            try:
                await _run_cleanup_shielded(_rollback_pack())
            except BaseException:
                logger.exception(
                    "Failed rolling back pack '%s' installation; preserving backup at '%s'",
                    pack_id,
                    backup_dir,
                )
            raise
        finally:
            if install_succeeded or rollback_succeeded:
                shutil.rmtree(backup_dir, ignore_errors=True)


    async def rollback_pack(self, pack_id: str) -> dict[str, Any]:
        """Restore a directory Bridge Pack to its verified rollback snapshot atomically."""
        async with self._reload_lock:
            loaded = self.packs.get(pack_id)
            if loaded is None:
                raise KeyError(f"Unknown pack '{pack_id}'")
            if loaded.source != "directory":
                raise PermissionError(
                    f"Pack '{pack_id}' is loaded from '{loaded.source}' and cannot be rolled "
                    "back via Studio (manage wheel packs with pip)"
                )
            if self._pack_rollback_paths(pack_id) is None:
                raise ValueError(f"Invalid pack_id '{pack_id}'")
            snap = self._load_verified_rollback_snapshot(pack_id)
            if snap is None:
                raise FileNotFoundError(
                    f"No valid rollback snapshot available for pack '{pack_id}'"
                )
            _meta, rollback_bytes = snap
            report = await self.inspect_ebpack(rollback_bytes)
            if not report.get("ok"):
                errs = "; ".join(report.get("errors") or ["Rollback snapshot verification failed"])
                raise ValueError(errs)
            resolved_pid = str(report.get("pack_id") or "").strip()
            if resolved_pid != pack_id.strip():
                raise ValueError(
                    f"Rollback snapshot pack_id mismatch: expected '{pack_id}', "
                    f"got '{resolved_pid}'"
                )
            previous_active_version = loaded.manifest.pack.version
            res = await self._install_ebpack_unlocked(
                rollback_bytes,
                pack_id=pack_id,
                report=report,
                overwrite=True,
            )
            self.audit.record(
                "pack.rolled_back",
                target=pack_id,
                detail={
                    "from_version": previous_active_version,
                    "to_version": res.get("version", ""),
                },
            )
            return {
                **res,
                "rolled_back_from": previous_active_version,
                "rolled_back_to": res.get("version", ""),
            }

    async def uninstall_pack(self, pack_id: str) -> dict[str, Any]:
        """Uninstall a directory/.ebpack Bridge Pack from packs_dir and hot-reload."""
        async with self._reload_lock:
            loaded = self.packs.get(pack_id)
            if loaded is None:
                raise KeyError(f"Unknown pack '{pack_id}'")
            if loaded.source != "directory":
                raise PermissionError(
                    f"Pack '{pack_id}' is loaded from '{loaded.source}' and cannot be uninstalled "
                    "from disk via Studio (use pip uninstall for wheel packs)"
                )
            # Gate readers and drain active generation leases BEFORE stopping plugins/removing files
            self._runtime_ready.clear()
            try:
                await self._drain_generation_readers()
            except BaseException:
                if not self._runtime_degraded:
                    self._runtime_ready.set()
                raise
            packs_dir = self._resolved_packs_dir()
            removed: list[str] = []
            reloaded = False
            staged_moves: list[tuple[Path, Path]] = []
            stage_root = packs_dir / ".uninstall_tmp" / f"{pack_id}_{secrets.token_hex(6)}"

            def _stage_remove(cand: Path) -> None:
                stage_root.mkdir(parents=True, exist_ok=True)
                dest = stage_root / f"{len(staged_moves)}_{cand.name}"
                shutil.move(str(cand), str(dest))
                staged_moves.append((cand, dest))
                removed.append(str(cand))

            try:
                await self._stop_runtime_components()
                rb_dir = _safe_rel_path(packs_dir, ".rollback")
                referenced_rb_file = ""
                if rb_dir is not None and not rb_dir.is_symlink():
                    meta_cand = _safe_rel_path(rb_dir, f"{pack_id}.json")
                    if meta_cand is not None and meta_cand.is_file() and not meta_cand.is_symlink():
                        with contextlib.suppress(Exception):
                            meta_obj = json.loads(meta_cand.read_text(encoding="utf-8"))
                            if isinstance(meta_obj, dict):
                                raw_ref = str(meta_obj.get("archive_file") or "").strip()
                                if self._is_owned_rollback_archive_name(pack_id, raw_ref):
                                    referenced_rb_file = raw_ref

                for rel in (
                    f"{pack_id}.ebpack",
                    pack_id,
                    f".extracted/{pack_id}",
                    f".rollback/{pack_id}.ebpack",
                    f".rollback/{pack_id}.json",
                ):
                    cand = _safe_rel_path(packs_dir, rel)
                    if cand is None or not cand.exists():
                        continue
                    _stage_remove(cand)

                if rb_dir is not None and not rb_dir.is_symlink():
                    if referenced_rb_file:
                        ref_cand = _safe_rel_path(rb_dir, referenced_rb_file)
                        if (
                            ref_cand is not None
                            and ref_cand.is_file()
                            and not ref_cand.is_symlink()
                        ):
                            sibling_meta = _safe_rel_path(rb_dir, f"{ref_cand.stem}.json")
                            if sibling_meta is None or not sibling_meta.exists():
                                with contextlib.suppress(OSError):
                                    _stage_remove(ref_cand)
                    if rb_dir.is_dir():
                        gen_pattern = re.compile(
                            rf"^{re.escape(pack_id)}@[0-9a-f]{{16}}\.ebpack$"
                        )
                        with contextlib.suppress(OSError):
                            for gen_arc in rb_dir.iterdir():
                                if (
                                    gen_pattern.match(gen_arc.name)
                                    and gen_arc.is_file()
                                    and not gen_arc.is_symlink()
                                ):
                                    with contextlib.suppress(OSError):
                                        _stage_remove(gen_arc)

                if (
                    loaded.archive_path is not None
                    and loaded.archive_path.is_file()
                    and not loaded.archive_path.is_symlink()
                    and loaded.archive_path.resolve().is_relative_to(packs_dir)
                ):
                    _stage_remove(loaded.archive_path)
                # Also stage the exact loaded root if named differently from pack_id
                if loaded.root_dir.exists() and loaded.root_dir.is_relative_to(packs_dir):
                    _stage_remove(loaded.root_dir)
                from edbridge.core.registry import _PACK_SOURCE_FINDER

                _PACK_SOURCE_FINDER.unregister_prefix(f"edbridge_pack_{pack_id}")
                await self._reload_unlocked(self.config, already_stopped=True)
                reloaded = True
                if stage_root.exists():
                    shutil.rmtree(stage_root, ignore_errors=True)
                with contextlib.suppress(OSError):
                    if stage_root.parent.exists() and not any(stage_root.parent.iterdir()):
                        stage_root.parent.rmdir()
                self.audit.record("pack.uninstalled", target=pack_id)
                return {"ok": True, "pack_id": pack_id, "removed": removed}
            finally:
                if not reloaded:
                    restore_failed = False
                    for orig_path, staged_path in reversed(staged_moves):
                        try:
                            if staged_path.exists():
                                orig_path.parent.mkdir(parents=True, exist_ok=True)
                                shutil.move(str(staged_path), str(orig_path))
                        except Exception:
                            restore_failed = True
                            logger.exception(
                                "Failed restoring staged pack path '%s' during rollback; "
                                "preserving staging directory '%s'",
                                orig_path,
                                stage_root,
                            )
                    if not restore_failed:
                        if stage_root.exists():
                            shutil.rmtree(stage_root, ignore_errors=True)
                        with contextlib.suppress(OSError):
                            if stage_root.parent.exists() and not any(stage_root.parent.iterdir()):
                                stage_root.parent.rmdir()
                    try:
                        await _run_cleanup_shielded(
                            self._reload_unlocked(
                                self.config, already_stopped=not self._runtime_needs_stop
                            )
                        )
                    except BaseException:
                        self._runtime_degraded = True
                        self._runtime_ready.set()

    def get_pack_recipe(self, pack_id: str, recipe_id: str) -> dict[str, Any]:
        """Parse a pack recipe and annotate any template/route/target ID conflicts."""
        loaded = self.packs.get(pack_id)
        if loaded is None:
            raise KeyError(f"Unknown pack '{pack_id}'")
        rec_spec = next(
            (r for r in loaded.manifest.recipes if r.recipe_id == recipe_id),
            None,
        )
        if rec_spec is None:
            raise KeyError(f"Unknown recipe '{recipe_id}' in pack '{pack_id}'")
        parsed = load_pack_recipe(loaded.root_dir, rec_spec, pack_id=pack_id)
        parsed["conflicts"] = {
            "templates": [tid for tid in parsed["templates"] if tid in self.config.templates],
            "routes": [rid for rid in parsed["routes"] if rid in self.config.routes],
            "targets": [tid for tid in parsed["targets"] if tid in self.config.targets],
        }
        return parsed

    async def apply_pack_recipe(
        self,
        pack_id: str,
        recipe_id: str,
        *,
        overwrite: bool = False,
        destination_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate and import a Bridge Pack recipe's templates, routes, and targets."""
        if self.config_manager is None:
            raise RuntimeError("Config persistence is unavailable (no config_path configured)")
        parsed = self.get_pack_recipe(pack_id, recipe_id)

        validated_templates: dict[str, dict[str, Any]] = {}
        for tid, raw_tpl in parsed["templates"].items():
            tpl = ReportTemplate.model_validate({**raw_tpl, "template_id": tid})
            validated_templates[tid] = tpl.model_dump(mode="json", exclude={"template_id"})

        validated_targets: dict[str, dict[str, Any]] = {}
        for tid, raw_t in parsed["targets"].items():
            tcfg = TargetEntryConfig.model_validate(raw_t)
            validated_targets[tid] = tcfg.model_dump(mode="json", exclude_none=True)

        validated_routes: dict[str, dict[str, Any]] = {}
        for rid, raw_r in parsed["routes"].items():
            rcopy = dict(raw_r)
            if destination_id and not rcopy.get("destinations"):
                rcopy["destinations"] = [destination_id]
            rcfg = RouteEntryConfig.model_validate(rcopy)
            validated_routes[rid] = rcfg.model_dump(mode="json", exclude_none=True)

        applied = {"templates": [], "routes": [], "targets": []}
        skipped = {"templates": [], "routes": [], "targets": []}

        async with self.config_lock:
            snap = self.config_manager.snapshot()
            prev_cfg = self.config
            raw_cfg = self.config_manager.read_raw()
            for sec_name, items in (
                ("templates", validated_templates),
                ("targets", validated_targets),
                ("routes", validated_routes),
            ):
                if not items:
                    continue
                sec = raw_cfg.setdefault(sec_name, {})
                for item_id, payload in items.items():
                    if item_id in sec and not overwrite:
                        skipped[sec_name].append(item_id)
                        continue
                    sec[item_id] = payload
                    applied[sec_name].append(item_id)
            new_cfg = self.config_manager.save_raw(raw_cfg)
            self._reload_skipped_teardown = False
            try:
                await self.reload(new_cfg)
            except BaseException:
                self.config_manager.restore(snap)
                if not self._reload_skipped_teardown:
                    try:
                        await _run_cleanup_shielded(self.reload(prev_cfg))
                    except BaseException:
                        logger.exception(
                            "Failed restoring previous runtime config after recipe error"
                        )
                raise

        return {
            "ok": True,
            "pack_id": pack_id,
            "recipe_id": recipe_id,
            "applied": applied,
            "skipped": skipped,
        }

    def _is_setup_field_configured(self, plugin_id: str, field_key: str) -> bool:
        """Generic non-secret indicator of whether a plugin's setup field is configured."""
        plugin = self.registry.plugins.get(plugin_id)
        if plugin is None:
            return False
        try:
            probe = plugin.setup_contributions(
                {field_key: "__probe__", "ingest_token": "__probe__"}
            )
        except Exception:
            probe = {}
        if isinstance(probe, dict) and probe:
            probe_dests = probe.get("destinations")
            if isinstance(probe_dests, dict) and probe_dests:
                dest_plugins = {
                    str(v.get("plugin") or "")
                    for v in probe_dests.values()
                    if isinstance(v, dict) and v.get("plugin")
                }
                if any(did in self.config.destinations for did in probe_dests) or any(
                    d.plugin in dest_plugins for d in self.config.destinations.values()
                ):
                    return True
            probe_targets = probe.get("targets")
            if isinstance(probe_targets, dict) and probe_targets:
                target_plugins = {
                    str(v.get("plugin") or "")
                    for v in probe_targets.values()
                    if isinstance(v, dict) and v.get("plugin")
                }
                if any(tid in self.config.targets for tid in probe_targets) or any(
                    t.plugin in target_plugins for t in self.config.targets.values()
                ):
                    return True
            probe_env = probe.get("env")
            if isinstance(probe_env, dict) and probe_env:
                pcfg = self.config.plugins.get(plugin_id)
                boot = plugin.bootstrap_config() or {}
                boot_settings = boot.get("settings") if isinstance(boot, dict) else None
                if pcfg is not None and isinstance(boot_settings, dict):
                    for s_key, s_tmpl in boot_settings.items():
                        if not isinstance(s_tmpl, str):
                            continue
                        if any(f"${{{ek}" in s_tmpl for ek in probe_env):
                            val = str(pcfg.settings.get(s_key) or "").strip()
                            if val and not val.startswith("${"):
                                return True
        pcfg = self.config.plugins.get(plugin_id)
        if pcfg is not None:
            val = str(pcfg.settings.get(field_key) or "").strip()
            if val and not val.startswith("${"):
                return True
        return False

    def get_pack_setup_context(self, pack_ids: list[str] | None = None) -> dict[str, Any]:
        """Build non-secret post-install guided setup metadata for installed Bridge Packs."""
        all_serialized = self.packs.serialize_catalog()
        if pack_ids:
            wanted_order = [str(pid).strip() for pid in pack_ids if str(pid).strip()]
            by_id = {p["pack_id"]: p for p in all_serialized}
            selected_packs = [by_id[pid] for pid in wanted_order if pid in by_id]
        else:
            selected_packs = all_serialized

        pack_plugin_owner: dict[str, str] = {}
        for p in selected_packs:
            for p_entry in p.get("plugins") or []:
                pid = str(p_entry.get("plugin_id") or "").strip()
                if pid and pid not in pack_plugin_owner:
                    pack_plugin_owner[pid] = p["pack_id"]

        # Ordered candidate plugins: selected pack plugins first, then Core built-ins
        ordered_plugins: list[tuple[str, str, str]] = []
        seen_pids: set[str] = set()
        for pid, owner_pack_id in pack_plugin_owner.items():
            if pid in self.registry.plugins and pid not in seen_pids:
                seen_pids.add(pid)
                ordered_plugins.append((pid, "pack", owner_pack_id))
        for pid in self.registry.plugins:
            if pid in seen_pids:
                continue
            trust_meta = self._plugin_trust_status.get(pid, {})
            if trust_meta.get("status") == "builtin":
                seen_pids.add(pid)
                ordered_plugins.append((pid, "core", ""))

        setup_fields: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        post_setup_hints: list[str] = []
        for pid, source_kind, owner_pack_id in ordered_plugins:
            plugin = self.registry.plugins[pid]
            manifest = plugin.get_manifest()
            studio = manifest.studio
            for fld in studio.setup_fields:
                if fld.key in seen_keys:
                    continue
                seen_keys.add(fld.key)
                setup_fields.append(
                    {
                        "plugin_id": pid,
                        "plugin_name": manifest.name or pid,
                        "source": source_kind,
                        "pack_id": owner_pack_id,
                        "already_configured": self._is_setup_field_configured(pid, fld.key),
                        **fld.model_dump(mode="json"),
                    }
                )
            hint = studio.post_setup_hint.strip()
            if hint and hint not in post_setup_hints:
                post_setup_hints.append(hint)

        recipes_out: list[dict[str, Any]] = []
        companions_out: list[dict[str, Any]] = []
        for p in selected_packs:
            pid = p["pack_id"]
            for rec in p.get("recipes") or []:
                rid = str(rec.get("recipe_id") or "")
                try:
                    parsed = self.get_pack_recipe(pid, rid)
                except Exception:
                    continue
                tpl_ids = list(parsed["templates"].keys())
                rt_ids = list(parsed["routes"].keys())
                tgt_ids = list(parsed["targets"].keys())
                conflicts = parsed["conflicts"]
                total_items = len(tpl_ids) + len(rt_ids) + len(tgt_ids)
                total_conflicts = (
                    len(conflicts["templates"])
                    + len(conflicts["routes"])
                    + len(conflicts["targets"])
                )
                needs_dest = any(
                    not (rcfg.get("destinations") or [])
                    for rcfg in parsed["routes"].values()
                    if isinstance(rcfg, dict)
                )
                recipes_out.append(
                    {
                        "pack_id": pid,
                        "pack_name": p["name"],
                        "recipe_id": rid,
                        "name": parsed["name"],
                        "description": parsed.get("description") or "",
                        "templates": tpl_ids,
                        "routes": rt_ids,
                        "targets": tgt_ids,
                        "conflicts": conflicts,
                        "already_imported": total_items > 0 and total_conflicts == total_items,
                        "needs_destination": needs_dest,
                    }
                )
            for comp in p.get("companions") or []:
                ingestor_type = str(comp.get("ingestor_target_type") or "")
                ingest_ready = bool(
                    ingestor_type
                    and any(
                        t.plugin == ingestor_type
                        and bool(str(t.settings.get("ingest_token") or "").strip())
                        for t in self.config.targets.values()
                    )
                )
                companions_out.append(
                    {
                        "pack_id": pid,
                        "pack_name": p["name"],
                        "ingest_ready": ingest_ready,
                        **comp,
                    }
                )

        return {
            "packs": selected_packs,
            "setup_fields": setup_fields,
            "recipes": recipes_out,
            "companions": companions_out,
            "post_setup_hints": post_setup_hints,
            "existing_destinations": list(self.config.destinations.keys()),
            "existing_targets": list(self.config.targets.keys()),
            "existing_templates": list(self.config.templates.keys()),
            "existing_routes": list(self.config.routes.keys()),
        }

    async def apply_pack_setup(
        self,
        *,
        answers: dict[str, Any] | None = None,
        pack_ids: list[str] | None = None,
        recipes: list[dict[str, Any]] | None = None,
        destination_id: str | None = None,
    ) -> dict[str, Any]:
        """Atomically apply plugin setup contributions and optional starter recipes."""
        if self.config_manager is None:
            raise RuntimeError("Config persistence is unavailable (no config_path configured)")

        clean_answers = dict(answers or {})
        requested_recipes = list(recipes or [])

        # Determine eligible plugins: requested pack plugins + built-in core plugins
        eligible_pids: set[str] | None = None
        if pack_ids:
            wanted = {str(p).strip() for p in pack_ids if str(p).strip()}
            eligible_pids = set()
            for pid, meta in self._plugin_trust_status.items():
                if meta.get("status") == "builtin":
                    eligible_pids.add(pid)
            for pid_pack in wanted:
                loaded = self.packs.get(pid_pack)
                if loaded is None:
                    raise KeyError(f"Unknown pack '{pid_pack}'")
                for pspec in loaded.manifest.server.plugins:
                    eligible_pids.add(pspec.plugin_id)

        # Reuse any existing ingest token to avoid rotating paired companions
        existing_ingest_token = str(clean_answers.get("ingest_token") or "").strip()
        if not existing_ingest_token or existing_ingest_token.startswith("${"):
            existing_ingest_token = ""
            for tcfg in self.config.targets.values():
                tok = str(tcfg.settings.get("ingest_token") or "").strip()
                if tok and not tok.startswith("${"):
                    existing_ingest_token = tok
                    break
        if not existing_ingest_token:
            env_tok = os.environ.get("EDBRIDGE_INGEST_TOKEN", "").strip()
            if env_tok and not env_tok.startswith("${"):
                existing_ingest_token = env_tok
        effective_answers = {
            **clean_answers,
            "ingest_token": existing_ingest_token or generate_token(),
        }

        env_updates: dict[str, str] = {}
        contrib_sections: dict[str, dict[str, Any]] = {
            "plugins": {},
            "targets": {},
            "destinations": {},
            "destination_groups": {},
        }
        bootstrap_seeds: dict[str, dict[str, Any]] = {}
        for pid, plugin in self.registry.plugins.items():
            if eligible_pids is not None and pid not in eligible_pids:
                continue
            contrib = plugin.setup_contributions(effective_answers)
            if not isinstance(contrib, dict) or not contrib:
                continue
            boot = plugin.bootstrap_config()
            if isinstance(boot, dict) and boot:
                bootstrap_seeds[pid] = dict(boot)
            for ek, ev in (contrib.get("env") or {}).items():
                key_str = str(ek).strip()
                if key_str:
                    env_updates[key_str] = str(ev)
            for sec_name in ("plugins", "targets", "destinations", "destination_groups"):
                entries = contrib.get(sec_name)
                if isinstance(entries, dict):
                    for item_id, payload in entries.items():
                        if isinstance(payload, dict):
                            contrib_sections[sec_name][str(item_id)] = payload

        # Resolve destination for recipe routes with empty destinations
        explicit_dest = str(destination_id or "").strip()
        known_destinations = set(self.config.destinations.keys()) | set(
            contrib_sections["destinations"].keys()
        )
        if explicit_dest:
            if explicit_dest not in known_destinations:
                raise ValueError(f"Unknown destination '{explicit_dest}'")
            effective_dest_id: str | None = explicit_dest
        else:
            effective_dest_id = (
                next(iter(contrib_sections["destinations"]), None)
                or next(iter(self.config.destinations), None)
            )

        # Pre-validate all selected recipes before touching config
        prepared_recipes: list[
            tuple[
                str,
                str,
                bool,
                dict[str, dict[str, Any]],
                dict[str, dict[str, Any]],
                dict[str, dict[str, Any]],
            ]
        ] = []
        for idx, rec_req in enumerate(requested_recipes):
            if not isinstance(rec_req, dict):
                raise ValueError(f"recipes[{idx}] must be an object")
            r_pack = str(rec_req.get("pack_id") or "").strip()
            r_id = str(rec_req.get("recipe_id") or "").strip()
            if not r_pack or not r_id:
                raise ValueError(f"recipes[{idx}] requires 'pack_id' and 'recipe_id'")
            r_overwrite = bool(rec_req.get("overwrite", False))
            parsed = self.get_pack_recipe(r_pack, r_id)

            v_tpls: dict[str, dict[str, Any]] = {}
            for tid, raw_tpl in parsed["templates"].items():
                tpl = ReportTemplate.model_validate({**raw_tpl, "template_id": tid})
                v_tpls[tid] = tpl.model_dump(mode="json", exclude={"template_id"})

            v_tgts: dict[str, dict[str, Any]] = {}
            for tid, raw_t in parsed["targets"].items():
                tcfg = TargetEntryConfig.model_validate(raw_t)
                v_tgts[tid] = tcfg.model_dump(mode="json", exclude_none=True)

            v_rts: dict[str, dict[str, Any]] = {}
            for rid, raw_r in parsed["routes"].items():
                rcopy = dict(raw_r)
                if effective_dest_id and not rcopy.get("destinations"):
                    rcopy["destinations"] = [effective_dest_id]
                rcfg = RouteEntryConfig.model_validate(rcopy)
                v_rts[rid] = rcfg.model_dump(mode="json", exclude_none=True)

            prepared_recipes.append((r_pack, r_id, r_overwrite, v_tpls, v_tgts, v_rts))

        recipes_applied: list[dict[str, Any]] = []
        recipes_skipped: list[dict[str, Any]] = []

        async with self.config_lock:
            snap = self.config_manager.snapshot()
            prev_cfg = self.config
            raw_cfg = self.config_manager.read_raw()
            saved = False
            try:
                # Seed bootstrap_config() for contributing pack plugins not yet in config.yaml
                # so ${ENV_VAR} references (e.g. plugin API keys) bind on reload.
                for pid_k, boot_entry in bootstrap_seeds.items():
                    sec = raw_cfg.setdefault("plugins", {})
                    if pid_k not in sec:
                        sec[pid_k] = boot_entry
                # Merge plugin setup contributions safely
                for pid_k, p_entry in contrib_sections["plugins"].items():
                    sec = raw_cfg.setdefault("plugins", {})
                    raw_existing = sec.get(pid_k)
                    existing_p = dict(raw_existing) if isinstance(raw_existing, dict) else {}
                    existing_p.update(p_entry)
                    sec[pid_k] = existing_p
                for sec_name in ("targets", "destinations", "destination_groups"):
                    if contrib_sections[sec_name]:
                        raw_cfg.setdefault(sec_name, {}).update(contrib_sections[sec_name])

                # Merge validated recipes
                for r_pack, r_id, r_overwrite, v_tpls, v_tgts, v_rts in prepared_recipes:
                    rec_applied: dict[str, list[str]] = {
                        "templates": [],
                        "targets": [],
                        "routes": [],
                    }
                    rec_skipped: dict[str, list[str]] = {
                        "templates": [],
                        "targets": [],
                        "routes": [],
                    }
                    for sec_name, items in (
                        ("templates", v_tpls),
                        ("targets", v_tgts),
                        ("routes", v_rts),
                    ):
                        if not items:
                            continue
                        sec = raw_cfg.setdefault(sec_name, {})
                        for item_id, payload in items.items():
                            if item_id in sec and not r_overwrite:
                                rec_skipped[sec_name].append(item_id)
                                continue
                            sec[item_id] = payload
                            rec_applied[sec_name].append(item_id)
                    if any(rec_applied.values()):
                        recipes_applied.append(
                            {"pack_id": r_pack, "recipe_id": r_id, **rec_applied}
                        )
                    if any(rec_skipped.values()):
                        recipes_skipped.append(
                            {"pack_id": r_pack, "recipe_id": r_id, **rec_skipped}
                        )

                new_cfg = self.config_manager.save_raw(
                    raw_cfg, env_updates=env_updates or None
                )
                saved = True
                self._reload_skipped_teardown = False
                await self.reload(new_cfg)
            except BaseException:
                self.config_manager.restore(snap)
                if saved and not self._reload_skipped_teardown:
                    with contextlib.suppress(BaseException):
                        await _run_cleanup_shielded(self.reload(prev_cfg))
                raise

        return {
            "ok": True,
            "env_keys_updated": sorted(env_updates.keys()),
            "destinations_updated": sorted(contrib_sections["destinations"].keys()),
            "targets_updated": sorted(contrib_sections["targets"].keys()),
            "recipes_applied": recipes_applied,
            "recipes_skipped": recipes_skipped,
            "effective_destination_id": effective_dest_id,
            "context": self.get_pack_setup_context(pack_ids=pack_ids),
        }

    def resolve_pack_studio_asset(self, pack_id: str, rel_path: str) -> Path | None:
        return self.packs.resolve_studio_asset(pack_id, rel_path)

    def build_pack_companion_download(
        self, pack_id: str, companion_id: str
    ) -> tuple[bytes, str, str, str] | None:
        """Build immutable companion archive: (bytes, filename, sha256, pack_tree_sha256)."""
        loaded = self.packs.get(pack_id)
        if loaded is None:
            return None
        comp = next(
            (c for c in loaded.manifest.data.companions if c.companion_id == companion_id),
            None,
        )
        if comp is None:
            return None
        raw, filename, sha = build_companion_archive(loaded.root_dir, comp)
        return raw, filename, sha, loaded.tree_sha256

    def render_pack_companion_config(
        self, pack_id: str, companion_id: str, variables: dict[str, Any]
    ) -> tuple[str, str] | None:
        loaded = self.packs.get(pack_id)
        if loaded is None:
            return None
        comp = next(
            (c for c in loaded.manifest.data.companions if c.companion_id == companion_id),
            None,
        )
        if comp is None:
            return None
        return render_companion_config(loaded.root_dir, comp, variables)
