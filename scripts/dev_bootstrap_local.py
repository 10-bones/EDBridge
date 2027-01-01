"""Bootstrap local Conduit (Matrix) and Gotify dev containers for ED-Bridge testing.

Usage:
    docker compose -f docker-compose.dev.yml up -d
    python scripts/dev_bootstrap_local.py

Creates (or logs into) a local Matrix user + dev room on ``http://127.0.0.1:6167`` and a
Gotify application on ``http://127.0.0.1:8080``, then prints ready-to-paste ``config.yaml``
destination snippets. Uses Python stdlib only, disables HTTP redirects, bypasses system
proxies for loopback traffic, and requires HTTPS when ``--allow-remote`` is used.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import quote, urlparse


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail closed on HTTP 3xx redirects so dev credentials never leave the target origin."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise urllib.error.HTTPError(
            req.full_url, code, f"Refusing HTTP redirect ({code}) to {newurl}", headers, fp
        )


_DIRECT_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)


def _http_json(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, Any]:
    req_headers = {"Accept": "application/json", **(headers or {})}
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return int(resp.status), json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return int(resp.status), raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = raw
        return int(exc.code), body


def _validate_target_url(url: str, *, allow_remote: bool = False) -> str:
    clean = url.strip()
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid HTTP(S) URL '{url}'")
    is_loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
    if not is_loopback:
        if not allow_remote:
            raise ValueError(
                f"Refusing non-loopback dev URL '{url}'. "
                "Pass --allow-remote (with https://) only for a trusted dev server."
            )
        if parsed.scheme != "https":
            raise ValueError(
                f"Refusing non-HTTPS remote URL '{url}' when --allow-remote is set."
            )
    return clean.rstrip("/")


def _ensure_loopback(url: str) -> str:
    return _validate_target_url(url, allow_remote=False)


def _wait_ready(url: str, *, wait_seconds: float = 0.0) -> tuple[int, Any]:
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    last_exc: Exception | None = None
    while True:
        try:
            return _http_json("GET", url)
        except (urllib.error.URLError, OSError) as exc:
            last_exc = exc
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Endpoint unavailable at {url}: {last_exc}") from exc
            time.sleep(1.0)


def _register_matrix_user(
    base: str,
    *,
    username: str,
    password: str,
    registration_token: str,
) -> tuple[int, Any]:
    """Attempt Matrix registration using registration_token UIAA (with dummy fallback)."""
    reg_url = f"{base}/_matrix/client/v3/register"
    if registration_token:
        # 1) Start UIAA session (or direct registration if server accepts immediate token)
        st0, body0 = _http_json(
            "POST",
            reg_url,
            payload={"username": username, "password": password},
        )
        if st0 == 200 and isinstance(body0, dict) and body0.get("access_token"):
            return st0, body0
        session = body0.get("session") if isinstance(body0, dict) else None
        auth: dict[str, Any] = {
            "type": "m.login.registration_token",
            "token": registration_token,
        }
        if session:
            auth["session"] = session
        st1, body1 = _http_json(
            "POST",
            reg_url,
            payload={"username": username, "password": password, "auth": auth},
        )
        if st1 == 200 and isinstance(body1, dict) and body1.get("access_token"):
            return st1, body1
        if st1 == 401 and isinstance(body1, dict):
            # Follow-up dummy stage after registration_token in multi-stage UIAA
            dummy_auth: dict[str, Any] = {"type": "m.login.dummy"}
            if body1.get("session") or session:
                dummy_auth["session"] = body1.get("session") or session
            st2, body2 = _http_json(
                "POST",
                reg_url,
                payload={"username": username, "password": password, "auth": dummy_auth},
            )
            if st2 == 200 and isinstance(body2, dict) and body2.get("access_token"):
                return st2, body2
            return st2, body2
        if isinstance(body1, dict) and body1.get("errcode") == "M_USER_IN_USE":
            return st1, body1

    return _http_json(
        "POST",
        reg_url,
        payload={
            "username": username,
            "password": password,
            "auth": {"type": "m.login.dummy"},
        },
    )


def bootstrap_matrix(
    homeserver_url: str,
    *,
    username: str = "edbridge_dev",
    password: str = "edbridge-dev-pass",
    room_alias: str = "edbridge-dev",
    room_name: str = "ED-Bridge Local Dev",
    registration_token: str = "edbridge-dev-reg",
    wait_seconds: float = 0.0,
) -> dict[str, str]:
    """Register/login a dev Matrix account on Conduit and ensure the target dev room exists."""
    base = homeserver_url.rstrip("/")

    # 1. Verify Conduit is reachable
    status, versions = _wait_ready(
        f"{base}/_matrix/client/versions", wait_seconds=wait_seconds
    )
    if status != 200 or not isinstance(versions, dict):
        raise RuntimeError(f"Matrix homeserver unavailable at {base} (HTTP {status}: {versions})")

    # 2. Register user (or log in if already created)
    reg_status, reg_body = _register_matrix_user(
        base,
        username=username,
        password=password,
        registration_token=registration_token,
    )
    if reg_status == 200 and isinstance(reg_body, dict) and reg_body.get("access_token"):
        access_token = str(reg_body["access_token"])
        user_id = str(reg_body.get("user_id") or f"@{username}:localhost")
    else:
        login_status, login_body = _http_json(
            "POST",
            f"{base}/_matrix/client/v3/login",
            payload={
                "type": "m.login.password",
                "identifier": {"type": "m.id.user", "user": username},
                "password": password,
            },
        )
        if (
            login_status != 200
            or not isinstance(login_body, dict)
            or not login_body.get("access_token")
        ):
            raise RuntimeError(
                f"Matrix register (HTTP {reg_status}: {reg_body}) and login "
                f"(HTTP {login_status}: {login_body}) both failed"
            )
        access_token = str(login_body["access_token"])
        user_id = str(login_body.get("user_id") or f"@{username}:localhost")

    auth_hdr = {"Authorization": f"Bearer {access_token}"}
    server_name = user_id.split(":", 1)[1] if ":" in user_id else "localhost"

    # 3. Create dev room or explicitly resolve the requested room alias (never pick #admins!)
    room_status, room_body = _http_json(
        "POST",
        f"{base}/_matrix/client/v3/createRoom",
        headers=auth_hdr,
        payload={
            "name": room_name,
            "room_alias_name": room_alias,
            "preset": "public_chat",
            "topic": "ED-Bridge local development & live-edit (m.replace) test room",
        },
    )
    if room_status == 200 and isinstance(room_body, dict) and room_body.get("room_id"):
        room_id = str(room_body["room_id"])
    else:
        full_alias = f"#{room_alias}:{server_name}"
        alias_url = f"{base}/_matrix/client/v3/directory/room/{quote(full_alias, safe='')}"
        a_status, a_body = _http_json("GET", alias_url, headers=auth_hdr)
        if a_status == 200 and isinstance(a_body, dict) and a_body.get("room_id"):
            room_id = str(a_body["room_id"])
        else:
            raise RuntimeError(
                f"Failed to create room (HTTP {room_status}: {room_body}) and failed to "
                f"resolve alias '{full_alias}' (HTTP {a_status}: {a_body})"
            )

    return {
        "homeserver_url": base,
        "user_id": user_id,
        "room_id": room_id,
        "access_token": access_token,
    }


def bootstrap_gotify(
    server_url: str,
    *,
    username: str = "admin",
    password: str = "edbridge-dev",
    app_name: str = "ED-Bridge Dev",
    wait_seconds: float = 0.0,
) -> dict[str, str]:
    """Ensure a Gotify Application exists and return its ``app_token``."""
    base = server_url.rstrip("/")
    ver_status, ver_body = _wait_ready(f"{base}/version", wait_seconds=wait_seconds)
    if ver_status != 200 or not isinstance(ver_body, dict):
        raise RuntimeError(f"Gotify unavailable at {base} (HTTP {ver_status}: {ver_body})")

    basic = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    auth_hdr = {"Authorization": f"Basic {basic}"}

    list_status, apps = _http_json("GET", f"{base}/application", headers=auth_hdr)
    if list_status != 200 or not isinstance(apps, list):
        raise RuntimeError(
            f"Gotify auth failed at {base}/application (HTTP {list_status}: {apps})"
        )
    for app in apps:
        if isinstance(app, dict) and app.get("name") == app_name and app.get("token"):
            return {
                "server_url": base,
                "app_name": app_name,
                "app_token": str(app["token"]),
            }

    create_status, created = _http_json(
        "POST",
        f"{base}/application",
        headers=auth_hdr,
        payload={"name": app_name, "description": "ED-Bridge local development push target"},
    )
    if (
        not (200 <= create_status < 300)
        or not isinstance(created, dict)
        or not created.get("token")
    ):
        raise RuntimeError(
            f"Failed creating Gotify app (HTTP {create_status}: {created})"
        )
    return {
        "server_url": base,
        "app_name": app_name,
        "app_token": str(created["token"]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bootstrap local Matrix Conduit + Gotify dev destinations for ED-Bridge."
    )
    parser.add_argument("--matrix-url", default="http://127.0.0.1:6167")
    parser.add_argument("--gotify-url", default="http://127.0.0.1:8080")
    parser.add_argument("--gotify-user", default="admin")
    parser.add_argument("--gotify-pass", default="edbridge-dev")
    parser.add_argument("--matrix-user", default="edbridge_dev")
    parser.add_argument("--matrix-pass", default="edbridge-dev-pass")
    parser.add_argument("--registration-token", default="edbridge-dev-reg")
    parser.add_argument("--wait-seconds", type=float, default=15.0)
    parser.add_argument("--skip-matrix", action="store_true")
    parser.add_argument("--skip-gotify", action="store_true")
    parser.add_argument("--allow-remote", action="store_true")
    args = parser.parse_args(argv)

    mx_info: dict[str, str] | None = None
    gt_info: dict[str, str] | None = None

    if not args.skip_matrix:
        mx_url = _validate_target_url(args.matrix_url, allow_remote=args.allow_remote)
        try:
            mx_info = bootstrap_matrix(
                mx_url,
                username=args.matrix_user,
                password=args.matrix_pass,
                registration_token=args.registration_token,
                wait_seconds=args.wait_seconds,
            )
        except Exception as exc:
            print(f"[matrix] skipped: {exc}", file=sys.stderr)

    if not args.skip_gotify:
        gt_url = _validate_target_url(args.gotify_url, allow_remote=args.allow_remote)
        try:
            gt_info = bootstrap_gotify(
                gt_url,
                username=args.gotify_user,
                password=args.gotify_pass,
                wait_seconds=args.wait_seconds,
            )
        except Exception as exc:
            print(f"[gotify] skipped: {exc}", file=sys.stderr)

    if mx_info is None and gt_info is None:
        print(
            "Neither Conduit nor Gotify responded. Start them first with:\n"
            "  docker compose -f docker-compose.dev.yml up -d",
            file=sys.stderr,
        )
        return 1

    print(
        "# Paste into your local config.yaml "
        "(allow_private_networks is default in local mode):\n"
    )
    print("app:")
    print("  network:")
    print("    allow_private_networks: true\n")
    print("destinations:")
    if gt_info:
        print("  local_gotify:")
        print("    plugin: gotify.push")
        print("    settings:")
        print(f'      server_url: "{gt_info["server_url"]}"')
        print(f'      app_token: "{gt_info["app_token"]}"')
    if mx_info:
        print("  local_matrix:")
        print("    plugin: matrix.room")
        print("    settings:")
        print(f'      homeserver_url: "{mx_info["homeserver_url"]}"')
        print(f'      room_id: "{mx_info["room_id"]}"')
        print(f'      access_token: "{mx_info["access_token"]}"')
        print('      msgtype: "m.notice"')
        print(
            f"\n# Matrix user: {mx_info['user_id']}  (web UI: point Element/Cinny at "
            f"{mx_info['homeserver_url']})"
        )
    if gt_info:
        print(f"# Gotify web UI: {gt_info['server_url']}  (login: {args.gotify_user})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
