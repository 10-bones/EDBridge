"""Tests for multi-file zero-pyc pack package loading and self-contained edbridge-elite.ebpack."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from edbridge.core.app import BridgeApp
from edbridge.core.config import AppSettings, BridgeConfig
from edbridge.core.packs import (
    PACK_SIGNATURE_FILENAME,
    build_pack_archive,
    sign_pack_directory,
    verify_pack_directory,
)
from edbridge.core.registry import (
    _PACK_SOURCE_FINDER,
    load_plugin_classes_from_file,
)
from edbridge.core.security import generate_publisher_keypair
from edbridge.plugins import get_core_plugins
from edbridge.sdk.testing import verify_plugin_contract

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ELITE_PACK_DIR = _REPO_ROOT / "packages" / "edbridge-elite" / "src" / "edbridge_elite" / "pack"


def _write_multifile_pack(
    pack_dir: Path,
    *,
    pack_id: str = "demo_multi",
    version: str = "1.0.0",
    helper_value: str = "v1-from-submodule",
) -> None:
    pkg_dir = pack_dir / "server" / "plugins" / "alpha_pkg"
    sub_dir = pkg_dir / "sub"
    sub_dir.mkdir(parents=True, exist_ok=True)

    (pack_dir / "bridge-pack.yaml").write_text(
        f'api_version: "1.0"\n'
        f"pack:\n"
        f"  pack_id: {pack_id}\n"
        f'  name: "Demo Multi-File Pack"\n'
        f'  version: "{version}"\n'
        f'  description: "Multi-file plugin package test."\n'
        f'  author: "Tests"\n'
        f"server:\n"
        f"  plugins:\n"
        f"    - plugin_id: alpha_pkg\n"
        f"      isolation: in_process\n"
        f'      spec: "server/plugins/alpha_pkg/__init__.py:AlphaMultiPlugin"\n'
        f"      enabled_by_default: true\n",
        encoding="utf-8",
    )
    (sub_dir / "__init__.py").write_text(
        'from .values import get_tag\n__all__ = ["get_tag"]\n',
        encoding="utf-8",
    )
    (sub_dir / "values.py").write_text(
        f'def get_tag() -> str:\n    return "{helper_value}"\n',
        encoding="utf-8",
    )
    (pkg_dir / "helpers.py").write_text(
        "from .sub import get_tag\n\n"
        "def describe_version() -> str:\n"
        '    return f"alpha:{get_tag()}"\n',
        encoding="utf-8",
    )
    (pkg_dir / "__init__.py").write_text(
        "from edbridge.sdk import (\n"
        "    BridgePlugin,\n"
        "    PluginContext,\n"
        "    PluginManifest,\n"
        "    PluginProvides,\n"
        "    PluginRegistry,\n"
        ")\n"
        "from .helpers import describe_version\n\n"
        "class AlphaMultiPlugin(BridgePlugin):\n"
        '    plugin_id = "alpha_pkg"\n'
        f'    version = "{version}"\n'
        "    manifest = PluginManifest(\n"
        '        plugin_id="alpha_pkg",\n'
        '        name="Alpha Multi",\n'
        f'        version="{version}",\n'
        '        description="Multi-file test plugin.",\n'
        "        provides=PluginProvides(),\n"
        "    )\n\n"
        "    def tag(self) -> str:\n"
        "        return describe_version()\n\n"
        "    async def initialize(self, ctx: PluginContext) -> None:\n"
        "        self.ctx = ctx\n\n"
        "    def register(self, registry: PluginRegistry) -> None:\n"
        "        pass\n",
        encoding="utf-8",
    )


def test_multifile_package_loads_with_zero_pyc_and_single_meta_finder(tmp_path: Path) -> None:
    pack_dir = tmp_path / "pack"
    _write_multifile_pack(pack_dir, helper_value="zero-pyc-check")
    init_py = pack_dir / "server" / "plugins" / "alpha_pkg" / "__init__.py"

    # Load twice to verify singleton finder does not accumulate in sys.meta_path
    classes_1 = load_plugin_classes_from_file(init_py, module_prefix="edbridge_pack_test_multi")
    classes_2 = load_plugin_classes_from_file(init_py, module_prefix="edbridge_pack_test_multi")

    assert len(classes_1) == 1
    assert len(classes_2) == 1
    assert classes_2[0]().tag() == "alpha:zero-pyc-check"

    finder_count = sum(1 for f in sys.meta_path if f is _PACK_SOURCE_FINDER)
    assert finder_count == 1
    assert sys.meta_path[0] is _PACK_SOURCE_FINDER

    # Zero .pyc or __pycache__ created anywhere in the pack tree
    assert list(pack_dir.rglob("__pycache__")) == []
    assert list(pack_dir.rglob("*.pyc")) == []


def test_multifile_package_cleans_up_sys_modules_on_import_error(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "broken_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "ok_sub.py").write_text("VALUE = 1\n", encoding="utf-8")
    (pkg_dir / "__init__.py").write_text(
        "from .ok_sub import VALUE\nraise RuntimeError('boom during import')\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="boom during import"):
        load_plugin_classes_from_file(
            pkg_dir / "__init__.py", module_prefix="edbridge_pack_broken_test"
        )

    assert "edbridge_pack_broken_test_broken_pkg" not in sys.modules
    assert "edbridge_pack_broken_test_broken_pkg.ok_sub" not in sys.modules


async def test_hot_upgrade_reloads_modified_submodule_live(tmp_path: Path) -> None:
    v1_dir = tmp_path / "src_v1"
    v2_dir = tmp_path / "src_v2"
    _write_multifile_pack(v1_dir, pack_id="demo_hot", version="1.0.0", helper_value="v1-live")
    _write_multifile_pack(v2_dir, pack_id="demo_hot", version="2.0.0", helper_value="v2-upgraded")

    arc_v1, _ = build_pack_archive(v1_dir, tmp_path / "demo_hot_v1.ebpack")
    arc_v2, _ = build_pack_archive(v2_dir, tmp_path / "demo_hot_v2.ebpack")

    packs_dir = tmp_path / "packs"
    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "hot.db"),
            packs_dir=str(packs_dir),
            plugin_trust_mode="warn",
        )
    )
    app = BridgeApp(
        cfg,
        plugins=get_core_plugins(),
        discover_entrypoints=False,
        discover_directory_packs=True,
    )
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        res1 = await app.install_ebpack(arc_v1.read_bytes(), overwrite=True)
        assert res1["ok"] is True
        assert res1["version"] == "1.0.0"
        plug_v1 = app.registry.plugins["alpha_pkg"]
        assert plug_v1.tag() == "alpha:v1-live"  # type: ignore[attr-defined]

        # Upgrade to v2.0.0 -> modified nested submodule must reload live without restart
        res2 = await app.install_ebpack(arc_v2.read_bytes(), overwrite=True)
        assert res2["ok"] is True
        assert res2["version"] == "2.0.0"
        plug_v2 = app.registry.plugins["alpha_pkg"]
        assert plug_v2.tag() == "alpha:v2-upgraded"  # type: ignore[attr-defined]
        assert list(packs_dir.rglob("__pycache__")) == []
        assert list(packs_dir.rglob("*.pyc")) == []
    finally:
        await app.shutdown()


async def test_pure_core_installs_signed_self_contained_elite_pack_in_strict_mode(
    tmp_path: Path,
) -> None:
    assert _ELITE_PACK_DIR.is_dir()
    pre = verify_pack_directory(_ELITE_PACK_DIR, strict=False)
    assert pre.ok, f"Elite pack verification failed: {pre.errors}"

    # Stage & sign a clean copy of edbridge-elite.ebpack
    staged = tmp_path / "staged_elite"
    shutil.copytree(
        _ELITE_PACK_DIR,
        staged,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", PACK_SIGNATURE_FILENAME),
    )
    priv_pem, pub_pem, key_id = generate_publisher_keypair()
    bundle = sign_pack_directory(staged, priv_pem, publisher="Test Official")
    (staged / PACK_SIGNATURE_FILENAME).write_text(
        bundle.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    archive_path, _ = build_pack_archive(staged, tmp_path / "edbridge-elite.ebpack")

    # Boot 100% Pure Core in strict trust mode with 0 installed packs
    packs_dir = tmp_path / "packs"
    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "core.db"),
            packs_dir=str(packs_dir),
            plugin_trust_mode="strict",
        )
    )
    app = BridgeApp(
        cfg,
        plugins=get_core_plugins(),
        discover_entrypoints=False,
        discover_directory_packs=True,
    )
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        # Pure Core starts with 0 packs and only the 8 universal connectors
        assert app.packs.packs == {}
        assert set(app.registry.plugins.keys()) == {
            "discord",
            "gotify",
            "ntfy",
            "slack",
            "twilio_sms",
            "email_smtp",
            "generic_webhook",
            "http_json",
        }

        # Strict mode blocks unpinned signed pack before trusting the publisher key
        with pytest.raises(ValueError):
            await app.install_ebpack(archive_path.read_bytes(), overwrite=True)
        assert app.packs.packs == {}

        # Pin the publisher key explicitly, then install edbridge-elite.ebpack live
        await app.state.save_trusted_publisher(
            key_id=key_id,
            publisher="Test Official",
            public_key_pem=pub_pem,
        )
        res = await app.install_ebpack(archive_path.read_bytes(), overwrite=True)
        assert res["ok"] is True
        assert res["pack_id"] == "elite_dangerous"
        assert res["signature_status"] == "publisher_signed"

        # All 4 Elite plugins must now be live, aligned, and publisher_signed
        for pid in ("elite_dangerous", "raven_colonial", "inara", "edsm"):
            assert pid in app.registry.plugins, f"Missing Elite plugin '{pid}'"
            assert app.registry.alignments[pid].ok, (
                f"Alignment failed for '{pid}': {app.registry.alignments[pid].errors}"
            )
            trust = app._plugin_trust_status.get(pid, {})
            assert trust.get("status") == "publisher_signed", f"Unexpected trust for {pid}: {trust}"

        # Key capabilities, Studio tab, AI skills, companion, and overrides are all active
        assert "elite_dangerous.edmc" in app.registry.ingestors
        assert "elite_dangerous.journal" in app.registry.pollers
        assert "raven_colonial.project" in app.registry.pollers
        assert "raven_colonial.delivery" in app.registry.formatters
        assert "ed_session" in app.registry.providers
        assert "inara" in app.registry.providers
        assert "edsm" in app.registry.providers

        tabs = app.packs.collect_studio_tabs(enabled_plugin_ids=set(app.registry.plugins))
        assert any(t["tab_id"] == "raven_colonial.builds" for t in tabs)
        loaded_pack = app.packs.get("elite_dangerous")
        assert loaded_pack is not None
        assert "edmc_plugin" in loaded_pack.companion_digests
        overrides = app.packs.merged_overrides(enabled_plugin_ids=set(app.registry.plugins))
        assert overrides["vocabulary"]["member"] == "Commander"

        # Zero unsigned bytecode written inside the signed extracted pack directory
        assert list(packs_dir.rglob("__pycache__")) == []
        assert list(packs_dir.rglob("*.pyc")) == []
    finally:
        await app.shutdown()


async def test_elite_pack_plugins_pass_strict_sdk_contract() -> None:
    from edbridge_elite import get_plugins as get_elite_plugins

    elite_plugins = get_elite_plugins()
    assert {p.plugin_id for p in elite_plugins} == {
        "elite_dangerous",
        "raven_colonial",
        "inara",
        "edsm",
    }
    for plugin in elite_plugins:
        res = await verify_plugin_contract(plugin, require_manifest=True, allow_warnings=False)
        assert res.ok, f"Elite pack plugin '{plugin.plugin_id}' failed contract: {res.errors}"
