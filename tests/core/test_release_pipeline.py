"""Tests for release asset packaging, EDMC companion parity, and CI/Release workflows."""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from edbridge.core.packs import PACK_SIGNATURE_FILENAME, inspect_ebpack_bytes
from edbridge.core.security import compute_public_key_id, generate_publisher_keypair

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_release_script() -> Any:
    script_path = REPO_ROOT / "scripts" / "build_release_assets.py"
    spec = importlib.util.spec_from_file_location("build_release_assets", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_check_edmc_parity_passes_and_detects_drift(tmp_path: Path) -> None:
    mod = _load_release_script()
    assert mod.check_edmc_parity(REPO_ROOT) == []

    # Mirror both trees into tmp_path and mutate one file to confirm drift detection
    src_copy = tmp_path / mod.EDMC_SOURCE_REL
    pack_copy = tmp_path / mod.EDMC_PACK_REL
    shutil.copytree(REPO_ROOT / mod.EDMC_SOURCE_REL, src_copy)
    shutil.copytree(REPO_ROOT / mod.EDMC_PACK_REL, pack_copy)
    assert mod.check_edmc_parity(tmp_path) == []

    (pack_copy / "load.py").write_text("# drifted\n", encoding="utf-8")
    drift = mod.check_edmc_parity(tmp_path)
    assert any("Content mismatch for 'load.py'" in err for err in drift)

    (pack_copy / "extra_untracked.py").write_text("x = 1\n", encoding="utf-8")
    drift2 = mod.check_edmc_parity(tmp_path)
    assert any("extra_untracked.py" in err for err in drift2)


def test_build_release_assets_unsigned_is_deterministic_and_writes_checksums(
    tmp_path: Path,
) -> None:
    mod = _load_release_script()
    extra_zip = tmp_path / "EDBridge.zip"
    extra_zip.write_bytes(b"fake-edmc-zip-payload")

    out1 = tmp_path / "release1"
    out2 = tmp_path / "release2"

    res1 = mod.build_release_assets(out_dir=out1, extra_files=[extra_zip])
    res2 = mod.build_release_assets(out_dir=out2, extra_files=[extra_zip])

    assert res1["ok"] is True
    assert res1["signed"] is False
    assert (out1 / "edbridge-elite.ebpack").is_file()
    assert (out1 / "edbridge-devops.ebpack").is_file()
    assert (out1 / "edbridge-matrix.ebpack").is_file()
    assert (out1 / "EDBridge.zip").is_file()
    assert (out1 / "SHA256SUMS.txt").is_file()
    assert not (out1 / "edbridge-official.pub").exists()

    # Deterministic .ebpack output across repeated builds
    assert res1["checksums"]["edbridge-elite.ebpack"] == res2["checksums"]["edbridge-elite.ebpack"]
    assert (
        res1["checksums"]["edbridge-devops.ebpack"] == res2["checksums"]["edbridge-devops.ebpack"]
    )
    assert (
        res1["checksums"]["edbridge-matrix.ebpack"] == res2["checksums"]["edbridge-matrix.ebpack"]
    )

    # Verify SHA256SUMS.txt matches actual file bytes on disk
    lines = [
        line.strip()
        for line in (out1 / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 4
    for line in lines:
        digest, fname = line.split("  ", 1)
        actual = hashlib.sha256((out1 / fname).read_bytes()).hexdigest()
        assert digest == actual

    # Confirm all official .ebpack archives pass inspection
    for pack_file in (
        "edbridge-elite.ebpack",
        "edbridge-devops.ebpack",
        "edbridge-matrix.ebpack",
    ):
        report = inspect_ebpack_bytes((out1 / pack_file).read_bytes(), strict=False)
        assert report["ok"] is True, report
        assert report["signature_status"] == "unsigned"


def test_build_release_assets_signed_verifies_strictly_without_mutating_repo(
    tmp_path: Path,
) -> None:
    mod = _load_release_script()
    priv_pem, pub_pem, key_id = generate_publisher_keypair()

    # Simulate single-line \n-escaped GitHub Actions secret format
    escaped_priv = priv_pem.strip().replace("\n", "\\n")
    out = tmp_path / "signed_release"
    res = mod.build_release_assets(
        out_dir=out,
        signing_key_pem=escaped_priv,
        publisher="ED-Bridge Release Bot",
    )

    assert res["ok"] is True
    assert res["signed"] is True
    assert res["key_id"] == key_id
    pub_file = out / "edbridge-official.pub"
    assert pub_file.is_file()
    assert compute_public_key_id(pub_file.read_text(encoding="utf-8")) == key_id
    assert "edbridge-official.pub" in res["checksums"]

    trusted = {key_id: pub_pem}
    for pack_file in (
        "edbridge-elite.ebpack",
        "edbridge-devops.ebpack",
        "edbridge-matrix.ebpack",
    ):
        report = inspect_ebpack_bytes(
            (out / pack_file).read_bytes(),
            trusted_keys=trusted,
            strict=True,
        )
        assert report["ok"] is True, report
        assert report["signature_status"] == "publisher_signed"

    # Signing must NEVER leave bridge-pack.sig.json dirty inside the git working tree
    for _stem, rel_pack in mod.OFFICIAL_PACKS:
        assert not (REPO_ROOT / rel_pack / PACK_SIGNATURE_FILENAME).exists()


def test_build_release_assets_missing_extra_file_raises(tmp_path: Path) -> None:
    mod = _load_release_script()
    with pytest.raises(FileNotFoundError):
        mod.build_release_assets(
            out_dir=tmp_path / "out",
            extra_files=[tmp_path / "does-not-exist.zip"],
        )


def test_github_workflows_cover_both_packs_and_release_assets() -> None:
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    rel_path = REPO_ROOT / ".github" / "workflows" / "release.yml"
    ci_data = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    rel_data = yaml.safe_load(rel_path.read_text(encoding="utf-8"))

    backend_runs = "\n".join(
        str(step.get("run", "")) for step in ci_data["jobs"]["backend"]["steps"]
    )
    assert "packages/edbridge-elite/src/edbridge_elite/pack" in backend_runs
    assert "packages/edbridge-devops/src/edbridge_devops/pack" in backend_runs
    assert "packages/edbridge-matrix/src/edbridge_matrix/pack" in backend_runs
    assert "packages/edbridge-devops" in backend_runs
    assert "packages/edbridge-matrix" in backend_runs

    release_steps = rel_data["jobs"]["build-windows"]["steps"]
    release_runs = "\n".join(str(step.get("run", "")) for step in release_steps)
    assert "scripts/build_release_assets.py" in release_runs
    gh_release_steps = [
        step for step in release_steps if "action-gh-release" in str(step.get("uses", ""))
    ]
    assert len(gh_release_steps) == 1
    files_spec = str(gh_release_steps[0]["with"]["files"])
    assert "dist/release/edbridge-elite.ebpack" in files_spec
    assert "dist/release/edbridge-devops.ebpack" in files_spec
    assert "dist/release/edbridge-matrix.ebpack" in files_spec
    assert "dist/release/SHA256SUMS.txt" in files_spec
