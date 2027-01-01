"""CI & release smoke test for CLI entrypoints, plugin scaffolding, wheel & EDMC packaging."""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run(cmd: list[str], *, cwd: Path = ROOT) -> None:
    print("+", " ".join(cmd))
    subprocess.run(cmd, cwd=cwd, check=True)


def _setuptools_supports_pep639() -> bool:
    """Return True if installed setuptools meets pyproject.toml's >=77.0.3 requirement."""
    if importlib.util.find_spec("setuptools") is None:
        return False
    try:
        raw = importlib.metadata.version("setuptools")
    except importlib.metadata.PackageNotFoundError:
        return False
    try:
        from packaging.version import Version

        return Version(raw) >= Version("77.0.3")
    except Exception:
        m = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(.*)$", raw.strip())
        if not m:
            return False
        ver = (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))
        suffix = (m.group(4) or "").strip()
        if ver > (77, 0, 3):
            return True
        if ver == (77, 0, 3):
            return not bool(re.match(r"^(?:a|b|rc|\.dev)", suffix, re.IGNORECASE))
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description="ED-Bridge CLI & packaging smoke test")
    parser.add_argument(
        "--build-plugin-wheel",
        action="store_true",
        help="Also build the scaffolded hatchling plugin wheel (requires hatchling or network).",
    )
    parser.add_argument(
        "--require-ui",
        action="store_true",
        help="Fail if setuptools is missing or built Web Studio assets are absent from the wheel.",
    )
    args = parser.parse_args()

    # 1. Verify CLI entrypoint, built-in plugins, and repository Bridge Packs
    _run([sys.executable, "-m", "edbridge", "--help"])
    _run([sys.executable, "-m", "edbridge", "verify-plugin", "--all-builtins", "--strict"])
    for pack_rel in (
        "packages/edbridge-elite/src/edbridge_elite/pack",
        "packages/edbridge-devops/src/edbridge_devops/pack",
        "packages/edbridge-matrix/src/edbridge_matrix/pack",
    ):
        pack_dir = ROOT / pack_rel
        if pack_dir.is_dir():
            _run([sys.executable, "-m", "edbridge", "verify-pack", str(pack_dir)])

    with tempfile.TemporaryDirectory(prefix="edbridge_smoke_") as tmp:
        tmp_path = Path(tmp)

        # 2. Scaffold a new plugin, verify it strictly, and run its generated pytest contract test
        plugins_out = tmp_path / "plugins"
        _run(
            [
                sys.executable,
                "-m",
                "edbridge",
                "new-plugin",
                "ci_smoke_sink",
                "--kind",
                "sink",
                "--out",
                str(plugins_out),
            ]
        )
        plugin_dir = plugins_out / "ci_smoke_sink"
        plugin_py = plugin_dir / "plugin.py"
        assert plugin_py.is_file(), f"Missing scaffolded {plugin_py}"
        _run([sys.executable, "-m", "edbridge", "verify-plugin", str(plugin_py), "--strict"])
        _run([sys.executable, "-m", "pytest", "-q", str(plugin_dir / "tests")])

        # 3. Build an ED-Bridge wheel (offline if setuptools>=77.0.3; mandatory if --require-ui)
        wheel_dir = tmp_path / "wheels"
        wheel_dir.mkdir()
        has_setuptools = importlib.util.find_spec("setuptools") is not None
        has_pep639_setuptools = _setuptools_supports_pep639()
        if args.require_ui or has_setuptools:
            wheel_cmd = [sys.executable, "-m", "pip", "wheel", "--no-deps"]
            if has_pep639_setuptools:
                wheel_cmd.append("--no-build-isolation")
            wheel_cmd.extend([str(ROOT), "-w", str(wheel_dir)])
            _run(wheel_cmd)
            edbridge_wheels = list(wheel_dir.glob("edbridge-*.whl"))
            assert len(edbridge_wheels) == 1, f"Expected 1 edbridge wheel, found: {edbridge_wheels}"
            with zipfile.ZipFile(edbridge_wheels[0], "r") as zf:
                wheel_names = set(zf.namelist())
            assert "edbridge/launcher.py" in wheel_names, "edbridge/launcher.py missing from wheel"
            for forbidden_pkg in ("elite_dangerous", "raven_colonial", "inara", "edsm"):
                leaked = [
                    n for n in wheel_names if n.startswith(f"edbridge/plugins/{forbidden_pkg}/")
                ]
                assert not leaked, (
                    f"Core wheel must stay domain-free, but bundled {forbidden_pkg}: {leaked[:3]}"
                )
            assert any(
                n.startswith("edbridge/ai/builtin_skills/") and n.endswith(".md")
                for n in wheel_names
            ), "Built-in AI skills missing from wheel"
            static_index = (
                ROOT / "src" / "edbridge" / "interfaces" / "http" / "static" / "index.html"
            )
            if args.require_ui:
                assert static_index.is_file(), (
                    f"--require-ui set, but built Web Studio index not found at {static_index}"
                )
            if args.require_ui or static_index.is_file():
                assert (
                    "edbridge/interfaces/http/static/index.html" in wheel_names
                ), "Web Studio index.html missing from wheel"
                assert any(
                    n.startswith("edbridge/interfaces/http/static/assets/") and n.endswith(".js")
                    for n in wheel_names
                ), "Web Studio JS assets missing from wheel"
                assert any(
                    n.startswith("edbridge/interfaces/http/static/assets/") and n.endswith(".css")
                    for n in wheel_names
                ), "Web Studio CSS assets missing from wheel"

        # Optionally build the scaffolded hatchling plugin wheel (always on in CI)
        if args.build_plugin_wheel or importlib.util.find_spec("hatchling") is not None:
            pwheel_dir = tmp_path / "plugin_wheels"
            pwheel_dir.mkdir()
            cmd = [sys.executable, "-m", "pip", "wheel", "--no-deps"]
            if importlib.util.find_spec("hatchling") is not None:
                cmd.append("--no-build-isolation")
            cmd.extend([str(plugin_dir), "-w", str(pwheel_dir)])
            _run(cmd)
            pwheels = list(pwheel_dir.glob("edbridge_plugin_ci_smoke_sink-*.whl"))
            assert len(pwheels) == 1, f"Expected 1 plugin wheel, found: {pwheels}"

        # 4. Smoke-test EDMC companion plugin zip packaging into temp output
        sys.path.insert(0, str(ROOT / "scripts"))
        import build_release_assets
        import package_edmc

        from edbridge.core.packs import inspect_ebpack_bytes
        from edbridge.core.security import generate_publisher_keypair

        edmc_zip = package_edmc.build_zip(tmp_path / "EDBridge_smoke.zip")
        with zipfile.ZipFile(edmc_zip, "r") as zf:
            names = set(zf.namelist())
        assert "EDBridge/load.py" in names, "EDBridge/load.py missing from EDMC zip"
        assert "EDBridge/edbridge_sender.py" in names, "EDBridge/edbridge_sender.py missing"

        # 5. Smoke-test EDMC parity + signed .ebpack release asset generation & SHA256SUMS
        # Verify fail-closed --require-signed gate rejects missing signing key
        try:
            build_release_assets.build_release_assets(
                out_dir=tmp_path / "release_unsigned_fail",
                signing_key_pem="",
                require_signed=True,
            )
            raise AssertionError("Expected require_signed=True without key to fail")
        except ValueError:
            pass

        priv_pem, pub_pem, key_id = generate_publisher_keypair()
        release_out = tmp_path / "release"
        rel_report = build_release_assets.build_release_assets(
            out_dir=release_out,
            extra_files=[edmc_zip],
            signing_key_pem=priv_pem,
            publisher="CI Smoke Test",
            index_base_url="https://example.invalid/releases/v2.1.0",
            require_signed=True,
        )
        assert rel_report["ok"] is True
        assert (release_out / "SHA256SUMS.txt").is_file()
        assert (release_out / "edbridge-official.pub").is_file()
        assert (release_out / "pack-index.json").is_file()
        for pack_name in (
            "edbridge-elite.ebpack",
            "edbridge-devops.ebpack",
            "edbridge-matrix.ebpack",
        ):
            pack_bytes = (release_out / pack_name).read_bytes()
            inspect = inspect_ebpack_bytes(
                pack_bytes,
                trusted_keys={key_id: pub_pem},
                strict=True,
            )
            assert inspect["ok"] is True, f"{pack_name} strict inspection failed: {inspect}"
        with zipfile.ZipFile(release_out / "edbridge-elite.ebpack", "r") as zf:
            elite_names = set(zf.namelist())
        for plugin_pkg in ("elite_dangerous", "raven_colonial", "inara", "edsm"):
            expected_init = f"server/plugins/{plugin_pkg}/__init__.py"
            assert expected_init in elite_names, (
                f"Self-contained edbridge-elite.ebpack missing {expected_init}"
            )
        with zipfile.ZipFile(release_out / "edbridge-matrix.ebpack", "r") as zf:
            matrix_names = set(zf.namelist())
        assert "server/plugins/matrix_sink/plugin.py" in matrix_names, (
            "edbridge-matrix.ebpack missing server/plugins/matrix_sink/plugin.py"
        )
        from edbridge.core.pack_catalog import PackIndexDocument, verify_pack_index_signature

        idx_doc = PackIndexDocument.model_validate_json(
            (release_out / "pack-index.json").read_text(encoding="utf-8")
        )
        idx_status, idx_detail = verify_pack_index_signature(
            idx_doc, trusted_keys={key_id: pub_pem}
        )
        assert idx_status == "publisher_signed", idx_detail
        assert {p.pack_id for p in idx_doc.packs} == {
            "elite_dangerous",
            "devops_ops",
            "matrix",
        }

    print("All packaging & CLI smoke checks passed.")


if __name__ == "__main__":
    main()
