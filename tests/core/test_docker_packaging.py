"""Regression tests for Pure Core Docker packaging and multi-arch GHCR release workflows."""

from __future__ import annotations

from pathlib import Path

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_dockerfile_is_pure_core_non_root_and_has_healthcheck() -> None:
    dockerfile = (_REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    lower = dockerfile.lower()

    # Pure Core: never bake domain Bridge Packs into the base container image
    for forbidden in ("edbridge-elite", "edbridge-devops", "edbridge-matrix", "packages/"):
        assert forbidden not in lower, f"Dockerfile must remain Pure Core; found '{forbidden}'"

    assert "USER edbridge" in dockerfile
    assert "EDBRIDGE_AUTH_MODE=remote" in dockerfile
    assert "/data/packs" in dockerfile
    assert "/data/plugins" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "/api/v1/auth/status" in dockerfile


def test_docker_compose_uses_ghcr_loopback_port_and_data_volume() -> None:
    compose = yaml.safe_load((_REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    svc = compose["services"]["edbridge"]

    assert svc["image"].startswith("ghcr.io/10-bones/edbridge:")
    assert svc["ports"] == ["127.0.0.1:8765:8765"]
    assert "./data:/data" in svc["volumes"]
    assert svc["environment"]["EDBRIDGE_HTTP_HOST"] == "0.0.0.0"
    assert "remote" in str(svc["environment"]["EDBRIDGE_AUTH_MODE"])


def test_release_and_ci_workflows_configure_multiarch_ghcr_and_docker_smoke() -> None:
    release = yaml.safe_load(
        (_REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    )
    docker_job = release["jobs"]["publish-docker"]
    assert docker_job["permissions"]["packages"] == "write"
    steps = docker_job["steps"]
    build_step = next(
        s for s in steps if str(s.get("uses", "")).startswith("docker/build-push-action")
    )
    with_cfg = build_step["with"]
    assert with_cfg["platforms"] == "linux/amd64,linux/arm64"
    assert with_cfg["push"] is True
    assert with_cfg["provenance"] is True
    assert with_cfg["sbom"] is True

    ci = yaml.safe_load(
        (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    assert "docker" in ci["jobs"]
    docker_ci_text = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "discover_entrypoint_packs() == []" in docker_ci_text


def test_release_workflow_configures_gated_pypi_trusted_publishing() -> None:
    release = yaml.safe_load(
        (_REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    )
    pypi_job = release["jobs"]["publish-pypi"]
    assert pypi_job["permissions"]["id-token"] == "write"
    assert pypi_job["environment"]["name"] == "pypi"
    cond = str(pypi_job["if"])
    assert "ENABLE_PYPI_PUBLISH" in cond
    # Automatic publish must be scoped to tag push so manual dispatch opt-out is honored
    assert "github.event_name == 'push'" in cond
    assert "inputs.publish_pypi == true && startsWith(github.ref, 'refs/tags/v')" in cond
    publish_step = next(
        s
        for s in pypi_job["steps"]
        if str(s.get("uses", "")).startswith("pypa/gh-action-pypi-publish")
    )
    assert publish_step["with"]["packages-dir"] == "dist/pypi"
    run_scripts = "\n".join(str(s.get("run", "")) for s in pypi_job["steps"])
    assert "python -m build" in run_scripts
    assert "twine check" in run_scripts
    assert "ast.parse" in run_scripts
    assert "pv == iv == tag_v" in run_scripts
    assert "edbridge/interfaces/http/static/index.html" in run_scripts
