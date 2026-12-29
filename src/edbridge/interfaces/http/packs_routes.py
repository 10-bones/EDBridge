"""Bridge Packs, Pack Store catalog, companion downloads, updates, and quick-setup routes."""

from __future__ import annotations

import asyncio
import base64
import mimetypes
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from edbridge.core.app import BridgeApp
from edbridge.core.auth import (
    CampaignPermission,
    Role,
    User,
    can_access_target_with_permission,
)
from edbridge.core.net import NetworkPolicyError
from edbridge.core.security import (
    OFFICIAL_PUBLISHER_KEY_ID,
    OFFICIAL_PUBLISHER_NAME,
    OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM,
    get_official_publisher_key_info,
)

ResolveUserFn = Callable[[web.Request], Awaitable[User | None]]
RequireRoleFn = Callable[[web.Request, Role], Awaitable[User | web.Response]]
ReadJsonFn = Callable[[web.Request], Awaitable[tuple[dict[str, Any] | None, web.Response | None]]]


def register_packs_routes(
    app: web.Application,
    bridge: BridgeApp,
    *,
    config_lock: asyncio.Lock,
    allowed_asset_exts: frozenset[str],
    max_asset_bytes: int,
    resolve_user: ResolveUserFn,
    require: RequireRoleFn,
    read_json: ReadJsonFn,
) -> None:
    """Register Bridge Pack lifecycle, catalog, updates, recipes, and companion routes."""

    async def handle_list_packs(request: web.Request) -> web.Response:
        user = await resolve_user(request)
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        trusted_pubs = await bridge.state.list_trusted_publishers()
        trusted_ids = {str(p.get("key_id") or "") for p in trusted_pubs}
        official_info = get_official_publisher_key_info(trusted_key_ids=trusted_ids)
        dismissed = await bridge.is_packs_onboarding_dismissed()
        return web.json_response(
            {
                "packs": bridge.serialize_packs_catalog(),
                "suggested_allowed_hosts": bridge.packs.suggested_allowed_hosts(),
                "pack_catalog_urls": list(bridge.config.app.pack_catalog_urls),
                "packs_onboarding_dismissed": dismissed,
                "packs_onboarding_needed": bool(
                    user.is_admin() and len(bridge.packs.packs) == 0 and not dismissed
                ),
                "official_publisher_key": {
                    "publisher": official_info["publisher"],
                    "key_id": official_info["key_id"],
                    "trusted": official_info["trusted"],
                },
            }
        )

    async def handle_pack_studio_asset(request: web.Request) -> web.Response:
        user = await resolve_user(request)
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        pack_id = request.match_info["pack_id"]
        asset_path = request.match_info["asset_path"]
        resolved = bridge.resolve_pack_studio_asset(pack_id, asset_path)
        if resolved is None:
            return web.json_response({"error": "Pack studio asset not found"}, status=404)
        if resolved.suffix.lower() not in allowed_asset_exts:
            return web.json_response({"error": "Unsupported studio asset file type"}, status=403)
        if resolved.stat().st_size > max_asset_bytes:
            return web.json_response({"error": "Studio asset exceeds size limit"}, status=413)
        raw_bytes = resolved.read_bytes()
        ctype, _ = mimetypes.guess_type(resolved.name)
        resp = web.Response(
            body=raw_bytes,
            content_type=ctype or "application/octet-stream",
        )
        resp.headers["Content-Security-Policy"] = (
            "sandbox allow-scripts; "
            "default-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "connect-src 'none'; "
            "object-src 'none'; "
            "frame-src 'none'; "
            "form-action 'none'; "
            "base-uri 'none'; "
            "frame-ancestors 'self';"
        )
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    async def handle_pack_companion_download(request: web.Request) -> web.Response:
        user = await resolve_user(request)
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        pack_id = request.match_info["pack_id"]
        companion_id = request.match_info["companion_id"]
        try:
            built = bridge.build_pack_companion_download(pack_id, companion_id)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if built is None:
            return web.json_response({"error": "Pack companion not found"}, status=404)
        raw_bytes, filename, comp_sha, pack_sha = built
        ctype = "application/zip" if filename.endswith(".zip") else "application/octet-stream"
        resp = web.Response(body=raw_bytes, content_type=ctype)
        resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        resp.headers["X-EDBridge-Companion-SHA256"] = comp_sha
        resp.headers["X-EDBridge-Pack-SHA256"] = pack_sha
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    async def handle_pack_companion_config(request: web.Request) -> web.Response:
        user = await resolve_user(request)
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        pack_id = request.match_info["pack_id"]
        companion_id = request.match_info["companion_id"]
        body: dict[str, Any] = {}
        if request.can_read_body:
            try:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
            except Exception:
                body = {}
        loaded = bridge.packs.get(pack_id)
        if loaded is None:
            return web.json_response({"error": f"Unknown pack '{pack_id}'"}, status=404)
        comp = next(
            (c for c in loaded.manifest.data.companions if c.companion_id == companion_id),
            None,
        )
        if comp is None:
            return web.json_response({"error": f"Unknown companion '{companion_id}'"}, status=404)

        default_base = f"{request.scheme}://{request.host}"
        bridge_url = str(body.get("bridge_url") or default_base).rstrip("/")
        source = str(body.get("source") or comp.ingestor_target_type)
        # Resolve ingest token from override or configured target (admin/route-manager only)
        ingest_token = str(body.get("ingest_token") or "").strip()
        if not ingest_token and source:
            for tid, tcfg in bridge.config.targets.items():
                if tcfg.plugin == source and (
                    user.is_admin()
                    or can_access_target_with_permission(
                        user, tid, bridge.config, CampaignPermission.ROUTE_MANAGE
                    )
                ):
                    tok = str(tcfg.settings.get("ingest_token") or "").strip()
                    if tok:
                        ingest_token = tok
                        break
        variables = {
            "bridge_url": bridge_url,
            "source": source,
            "ingest_token": ingest_token,
            "member_handle": str(
                body.get("member_handle") or user.display_handle or user.username
            ),
            "username": user.username,
        }
        try:
            rendered = bridge.render_pack_companion_config(pack_id, companion_id, variables)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if rendered is None:
            return web.json_response({"error": "Pack companion not found"}, status=404)
        filename, content = rendered
        return web.json_response(
            {
                "ok": True,
                "filename": filename,
                "content": content,
                "bridge_url": bridge_url,
                "source": source,
                "has_token": bool(ingest_token),
            }
        )

    async def _read_ebpack_upload(
        request: web.Request,
    ) -> tuple[bytes | None, dict[str, Any], web.Response | None]:
        """Accept raw .ebpack bytes, multipart/form-data file, or base64 JSON payload."""
        ctype = (request.content_type or "").lower()
        opts: dict[str, Any] = {}
        if ctype.startswith("multipart/"):
            reader = await request.multipart()
            file_bytes: bytes | None = None
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name == "file":
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        chunk = await part.read_chunk(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > 25 * 1024 * 1024:
                            return (
                                None,
                                opts,
                                web.json_response(
                                    {"error": "Archive exceeds 25 MB limit"}, status=413
                                ),
                            )
                        chunks.append(chunk)
                    file_bytes = b"".join(chunks)
                elif part.name == "overwrite":
                    raw_flag = await part.read_chunk(1024)
                    val = raw_flag.decode("utf-8", errors="ignore").strip().lower()
                    opts["overwrite"] = val in ("1", "true", "yes")
            if not file_bytes:
                return (
                    None,
                    opts,
                    web.json_response({"error": "Missing 'file' upload"}, status=400),
                )
            return file_bytes, opts, None
        if "json" in ctype:
            body, err = await read_json(request)
            if err is not None or body is None:
                return (
                    None,
                    opts,
                    err or web.json_response({"error": "Invalid JSON"}, status=400),
                )
            b64 = str(body.get("archive_base64") or "").strip()
            if not b64:
                return (
                    None,
                    opts,
                    web.json_response({"error": "'archive_base64' is required"}, status=400),
                )
            try:
                raw_bytes = base64.b64decode(b64, validate=True)
            except Exception:
                return (
                    None,
                    opts,
                    web.json_response({"error": "Invalid base64 payload"}, status=400),
                )
            opts["overwrite"] = bool(body.get("overwrite", True))
            return raw_bytes, opts, None
        raw_bytes = await request.read()
        if not raw_bytes:
            return None, opts, web.json_response({"error": "Empty upload body"}, status=400)
        opts["overwrite"] = request.query.get("overwrite", "true").lower() in ("1", "true", "yes")
        return raw_bytes, opts, None

    async def handle_pack_inspect(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        raw_bytes, _opts, err = await _read_ebpack_upload(request)
        if err is not None or raw_bytes is None:
            return err or web.json_response({"error": "Invalid archive"}, status=400)
        try:
            report = await bridge.inspect_ebpack(raw_bytes)
            return web.json_response(report)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_pack_install(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        raw_bytes, opts, err = await _read_ebpack_upload(request)
        if err is not None or raw_bytes is None:
            return err or web.json_response({"error": "Invalid archive"}, status=400)
        try:
            result = await bridge.install_ebpack(
                raw_bytes, overwrite=bool(opts.get("overwrite", True))
            )
            return web.json_response(result)
        except FileExistsError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_catalog_fetch(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        url = str((body if isinstance(body, dict) else {}).get("url") or "").strip()
        if not url:
            return web.json_response({"error": "Catalog 'url' is required"}, status=400)
        try:
            catalog = await bridge.fetch_pack_catalog(url)
            return web.json_response(catalog)
        except NetworkPolicyError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_inspect_url(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON object expected"}, status=400)
        url = str(body.get("url") or "").strip()
        sha256 = str(body.get("sha256") or "").strip()
        if not url:
            return web.json_response({"error": "Pack 'url' is required"}, status=400)
        try:
            report = await bridge.inspect_ebpack_url(url, expected_sha256=sha256)
            return web.json_response(report)
        except NetworkPolicyError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=403)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_pack_install_url(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON object expected"}, status=400)
        url = str(body.get("url") or "").strip()
        sha256 = str(body.get("sha256") or "").strip()
        overwrite = bool(body.get("overwrite", True))
        if not url:
            return web.json_response({"error": "Pack 'url' is required"}, status=400)
        try:
            result = await bridge.install_ebpack_url(
                url, expected_sha256=sha256, overwrite=overwrite
            )
            return web.json_response(result)
        except NetworkPolicyError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except FileExistsError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_install_batch(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body, err = await read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        raw_items = body.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            return web.json_response(
                {"error": "'items' must be a non-empty list of pack download descriptors"},
                status=400,
            )
        if len(raw_items) > 20:
            return web.json_response(
                {"error": "Batch install is limited to at most 20 packs per request"},
                status=400,
            )
        normalized_items: list[dict[str, str]] = []
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                return web.json_response(
                    {"error": f"items[{idx}] must be a JSON object"}, status=400
                )
            url = str(item.get("url") or "").strip()
            if not url:
                return web.json_response(
                    {"error": f"items[{idx}].url is required"}, status=400
                )
            normalized_items.append(
                {
                    "url": url,
                    "sha256": str(item.get("sha256") or "").strip(),
                    "pack_id": str(item.get("pack_id") or "").strip(),
                }
            )

        trust_official = bool(body.get("trust_official_key", False))
        overwrite = bool(body.get("overwrite", True))
        trusted_official_now = False
        if trust_official:
            async with config_lock:
                existing = await bridge.state.list_trusted_publishers()
                already = any(
                    str(p.get("key_id") or "") == OFFICIAL_PUBLISHER_KEY_ID for p in existing
                )
                if not already:
                    await bridge.state.save_trusted_publisher(
                        key_id=OFFICIAL_PUBLISHER_KEY_ID,
                        publisher=OFFICIAL_PUBLISHER_NAME,
                        public_key_pem=OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM,
                    )
                    trusted_official_now = True

        results: list[dict[str, Any]] = []
        installed_count = 0
        failed_count = 0
        for item in normalized_items:
            try:
                inst = await bridge.install_ebpack_url(
                    item["url"],
                    expected_sha256=item["sha256"],
                    expected_pack_id=item["pack_id"],
                    overwrite=overwrite,
                )
                installed_count += 1
                results.append(
                    {
                        "ok": True,
                        "pack_id": inst.get("pack_id") or item["pack_id"],
                        "version": inst.get("version", ""),
                        "signature_status": inst.get("signature_status", ""),
                        "source_url": item["url"],
                    }
                )
            except Exception as exc:
                failed_count += 1
                results.append(
                    {
                        "ok": False,
                        "pack_id": item["pack_id"],
                        "source_url": item["url"],
                        "error": str(exc),
                    }
                )

        dismissed = await bridge.is_packs_onboarding_dismissed()
        return web.json_response(
            {
                "ok": failed_count == 0,
                "installed_count": installed_count,
                "failed_count": failed_count,
                "trusted_official_key": trust_official,
                "trusted_official_key_added": trusted_official_now,
                "results": results,
                "packs": bridge.serialize_packs_catalog(),
                "packs_onboarding_dismissed": dismissed,
                "packs_onboarding_needed": bool(
                    len(bridge.packs.packs) == 0 and not dismissed
                ),
            }
        )

    async def handle_pack_onboarding_dismiss(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        dismissed = True
        if request.can_read_body:
            try:
                raw_body = await request.json()
                if isinstance(raw_body, dict) and "dismissed" in raw_body:
                    dismissed = bool(raw_body["dismissed"])
            except Exception:
                dismissed = True
        await bridge.set_packs_onboarding_dismissed(dismissed)
        return web.json_response(
            {
                "ok": True,
                "packs_onboarding_dismissed": dismissed,
                "packs_onboarding_needed": await bridge.packs_onboarding_needed(),
            }
        )

    async def handle_updates_status(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        return web.json_response(await bridge.get_update_status())

    async def handle_updates_check(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        catalog_urls: list[str] | None = None
        core_url: str | None = None
        if request.can_read_body:
            try:
                raw_body = await request.json()
                if isinstance(raw_body, dict):
                    if "catalog_urls" in raw_body:
                        raw_urls = raw_body["catalog_urls"]
                        if not isinstance(raw_urls, list) or not all(
                            isinstance(u, str) for u in raw_urls
                        ):
                            return web.json_response(
                                {"error": "'catalog_urls' must be a list of strings"},
                                status=400,
                            )
                        catalog_urls = raw_urls
                    if "core_url" in raw_body:
                        if not isinstance(raw_body["core_url"], str):
                            return web.json_response(
                                {"error": "'core_url' must be a string"},
                                status=400,
                            )
                        core_url = raw_body["core_url"]
            except Exception:
                catalog_urls = None
                core_url = None
        try:
            report = await bridge.check_all_updates(
                catalog_urls=catalog_urls,
                core_url=core_url,
                source="manual",
            )
            return web.json_response(report)
        except NetworkPolicyError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_check_updates(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        catalog_urls: list[str] | None = None
        if request.can_read_body:
            try:
                raw_body = await request.json()
                if isinstance(raw_body, dict) and "catalog_urls" in raw_body:
                    raw_urls = raw_body["catalog_urls"]
                    if not isinstance(raw_urls, list) or not all(
                        isinstance(u, str) for u in raw_urls
                    ):
                        return web.json_response(
                            {"error": "'catalog_urls' must be a list of strings"}, status=400
                        )
                    catalog_urls = raw_urls
            except Exception:
                catalog_urls = None
        try:
            report = await bridge.check_pack_updates(catalog_urls=catalog_urls)
            return web.json_response(report)
        except NetworkPolicyError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_rollback(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        pack_id = request.match_info["pack_id"]
        try:
            result = await bridge.rollback_pack(pack_id)
            return web.json_response(result)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except FileNotFoundError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_uninstall(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        pack_id = request.match_info["pack_id"]
        try:
            result = await bridge.uninstall_pack(pack_id)
            return web.json_response(result)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_get_recipe(request: web.Request) -> web.Response:
        res = await require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        pack_id = request.match_info["pack_id"]
        recipe_id = request.match_info["recipe_id"]
        try:
            recipe = bridge.get_pack_recipe(pack_id, recipe_id)
            return web.json_response({"recipe": recipe})
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_pack_apply_recipe(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        pack_id = request.match_info["pack_id"]
        recipe_id = request.match_info["recipe_id"]
        body: dict[str, Any] = {}
        try:
            if request.can_read_body:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:
            body = {}
        overwrite = bool(body.get("overwrite", False))
        dest_id = str(body.get("destination_id") or "").strip() or None
        try:
            result = await bridge.apply_pack_recipe(
                pack_id, recipe_id, overwrite=overwrite, destination_id=dest_id
            )
            return web.json_response(result)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=501)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_setup_pack_context(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        raw_ids = request.query.get("pack_ids", "").strip()
        pack_ids = [p.strip() for p in raw_ids.split(",") if p.strip()] if raw_ids else None
        return web.json_response(bridge.get_pack_setup_context(pack_ids=pack_ids))

    async def handle_setup_apply(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body, err = await read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)

        answers = body.get("answers", {})
        if not isinstance(answers, dict):
            return web.json_response({"error": "'answers' must be a JSON object"}, status=400)

        pack_ids = body.get("pack_ids")
        if pack_ids is not None and (
            not isinstance(pack_ids, list) or not all(isinstance(p, str) for p in pack_ids)
        ):
            return web.json_response(
                {"error": "'pack_ids' must be a list of strings"}, status=400
            )

        recipes = body.get("recipes", [])
        if not isinstance(recipes, list):
            return web.json_response({"error": "'recipes' must be a list"}, status=400)

        dest_id = str(body.get("destination_id") or "").strip() or None
        try:
            result = await bridge.apply_pack_setup(
                answers=answers,
                pack_ids=pack_ids,
                recipes=recipes,
                destination_id=dest_id,
            )
            return web.json_response(result)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=501)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    app.router.add_get("/api/v1/updates/status", handle_updates_status)
    app.router.add_post("/api/v1/updates/check", handle_updates_check)
    app.router.add_get("/api/v1/packs", handle_list_packs)
    app.router.add_post("/api/v1/packs/catalog", handle_pack_catalog_fetch)
    app.router.add_post("/api/v1/packs/check-updates", handle_pack_check_updates)
    app.router.add_post("/api/v1/packs/onboarding/dismiss", handle_pack_onboarding_dismiss)
    app.router.add_post("/api/v1/packs/inspect", handle_pack_inspect)
    app.router.add_post("/api/v1/packs/inspect-url", handle_pack_inspect_url)
    app.router.add_post("/api/v1/packs/install", handle_pack_install)
    app.router.add_post("/api/v1/packs/install-url", handle_pack_install_url)
    app.router.add_post("/api/v1/packs/install-batch", handle_pack_install_batch)
    app.router.add_post("/api/v1/packs/{pack_id}/rollback", handle_pack_rollback)
    app.router.add_delete("/api/v1/packs/{pack_id}", handle_pack_uninstall)
    app.router.add_get("/api/v1/packs/{pack_id}/recipes/{recipe_id}", handle_pack_get_recipe)
    app.router.add_post(
        "/api/v1/packs/{pack_id}/recipes/{recipe_id}/apply",
        handle_pack_apply_recipe,
    )
    app.router.add_get("/api/v1/setup/pack-context", handle_setup_pack_context)
    app.router.add_post("/api/v1/setup/apply", handle_setup_apply)
    app.router.add_get(
        "/api/v1/packs/{pack_id}/studio-assets/{asset_path:.+}",
        handle_pack_studio_asset,
    )
    app.router.add_get(
        "/api/v1/packs/{pack_id}/companions/{companion_id}/download",
        handle_pack_companion_download,
    )
    app.router.add_post(
        "/api/v1/packs/{pack_id}/companions/{companion_id}/config",
        handle_pack_companion_config,
    )
