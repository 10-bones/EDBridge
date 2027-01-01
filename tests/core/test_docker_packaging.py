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
    import re

    sha_pin_re = re.compile(r"^[^@]+@[0-9a-f]{40}$")
    release_text = (_REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    release = yaml.safe_load(release_text)
    assert "verify-version" in release["jobs"]
    for gated_job in ("build-windows", "publish-docker", "publish-pypi"):
        needs = release["jobs"][gated_job].get("needs")
        needs_list = [needs] if isinstance(needs, str) else list(needs or [])
        assert "verify-version" in needs_list, f"{gated_job} must depend on verify-version"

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

    ci_text = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    ci = yaml.safe_load(ci_text)
    assert ci.get("permissions") == {"contents": "read"}
    assert "docker" in ci["jobs"]
    assert "discover_entrypoint_packs() == []" in ci_text

    # Every third-party/GitHub Action in CI and Release must be pinned to a 40-char commit SHA
    for wf_name, wf in (("ci.yml", ci), ("release.yml", release)):
        for job_name, job in wf["jobs"].items():
            for step in job.get("steps", []):
                uses = step.get("uses")
                if uses:
                    assert sha_pin_re.match(str(uses)), (
                        f"{wf_name} job '{job_name}' action '{uses}' must be SHA-pinned"
                    )

    dependabot = yaml.safe_load(
        (_REPO_ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    )
    ecosystems = {u["package-ecosystem"] for u in dependabot.get("updates", [])}
    assert "github-actions" in ecosystems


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


def test_docker_compose_dev_stack_binds_loopback_only_and_disables_federation() -> None:
    compose = yaml.safe_load((_REPO_ROOT / "docker-compose.dev.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert {"conduit", "gotify"} <= set(services.keys())

    for name, svc in services.items():
        img = str(svc.get("image") or "")
        assert img and not img.endswith(":latest"), (
            f"Dev service '{name}' image '{img}' must pin an explicit version tag"
        )
        ports = svc.get("ports") or []
        assert ports, f"Dev service '{name}' must publish a loopback port"
        for mapping in ports:
            assert str(mapping).startswith("127.0.0.1:"), (
                f"Dev service '{name}' port '{mapping}' must bind strictly to 127.0.0.1"
            )

    conduit_env = services["conduit"]["environment"]
    assert str(conduit_env["CONDUIT_ALLOW_FEDERATION"]).lower() == "false"
    assert conduit_env["CONDUIT_SERVER_NAME"] == "localhost"
    assert "CONDUIT_REGISTRATION_TOKEN" in conduit_env
    assert {"conduit_dev_data", "gotify_dev_data"} <= set(compose.get("volumes", {}).keys())


def test_dev_bootstrap_script_loopback_guard_and_idempotent_bootstrap() -> None:
    import importlib.util
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import pytest

    script_path = _REPO_ROOT / "scripts" / "dev_bootstrap_local.py"
    spec = importlib.util.spec_from_file_location("dev_bootstrap_local", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Loopback guard rejects remote URLs; --allow-remote requires HTTPS
    assert mod._ensure_loopback("http://127.0.0.1:6167/") == "http://127.0.0.1:6167"
    with pytest.raises(ValueError, match="non-loopback"):
        mod._ensure_loopback("https://matrix.example.org")
    with pytest.raises(ValueError, match="non-HTTPS"):
        mod._validate_target_url("http://matrix.example.org", allow_remote=True)
    assert (
        mod._validate_target_url("https://matrix.example.org/", allow_remote=True)
        == "https://matrix.example.org"
    )

    state = {"mx_registered": False, "mx_room_created": False, "gt_apps": []}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def _send(self, code: int, body: object) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/_matrix/client/versions":
                self._send(200, {"versions": ["v1.11"]})
            elif self.path == "/_matrix/client/v3/joined_rooms":
                # Conduit always puts #admins:localhost first; bootstrap must NOT pick it
                self._send(200, {"joined_rooms": ["!admins:localhost", "!devroom:localhost"]})
            elif self.path == "/_matrix/client/v3/directory/room/%23edbridge-dev%3Alocalhost":
                self._send(200, {"room_id": "!devroom:localhost"})
            elif self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:1/leak")
                self.end_headers()
            elif self.path == "/version":
                self._send(200, {"version": "2.6.3"})
            elif self.path == "/application":
                self._send(200, list(state["gt_apps"]))
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if self.path == "/_matrix/client/v3/register":
                if state["mx_registered"]:
                    self._send(400, {"errcode": "M_USER_IN_USE"})
                elif not isinstance(body.get("auth"), dict):
                    # Exercise Conduit UIAA 401 registration_token challenge
                    self._send(
                        401,
                        {
                            "session": "uiaa-sess-1",
                            "flows": [{"stages": ["m.login.registration_token"]}],
                        },
                    )
                else:
                    assert body["auth"]["type"] == "m.login.registration_token"
                    assert body["auth"]["token"] == "edbridge-dev-reg"
                    assert body["auth"]["session"] == "uiaa-sess-1"
                    state["mx_registered"] = True
                    self._send(
                        200,
                        {"user_id": "@edbridge_dev:localhost", "access_token": "mx_tok_1"},
                    )
            elif self.path == "/_matrix/client/v3/login":
                self._send(
                    200,
                    {"user_id": "@edbridge_dev:localhost", "access_token": "mx_tok_2"},
                )
            elif self.path == "/_matrix/client/v3/createRoom":
                if state["mx_room_created"]:
                    self._send(400, {"errcode": "M_ROOM_IN_USE"})
                else:
                    state["mx_room_created"] = True
                    self._send(200, {"room_id": "!devroom:localhost"})
            elif self.path == "/application":
                app_obj = {"id": 1, "name": body["name"], "token": "gt_tok_1"}
                state["gt_apps"].append(app_obj)
                self._send(201, app_obj)
            else:
                self._send(404, {"error": "not found"})

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{srv.server_port}"

        # Redirects are never followed (prevents credential leakage on 3xx)
        r_status, _ = mod._http_json("GET", f"{base}/redirect")
        assert r_status == 302

        mx1 = mod.bootstrap_matrix(base)
        assert mx1["room_id"] == "!devroom:localhost"
        assert mx1["access_token"] == "mx_tok_1"

        # Second run falls back cleanly from register -> login & explicit room alias lookup
        mx2 = mod.bootstrap_matrix(base)
        assert mx2["room_id"] == "!devroom:localhost"
        assert mx2["access_token"] == "mx_tok_2"

        gt1 = mod.bootstrap_gotify(base)
        assert gt1["app_token"] == "gt_tok_1"

        # Second run reuses existing app without duplicating
        gt2 = mod.bootstrap_gotify(base)
        assert gt2["app_token"] == "gt_tok_1"
        assert len(state["gt_apps"]) == 1
    finally:
        srv.shutdown()
        srv.server_close()
