"""aiohttp-based HTTP Control API, realtime ingest endpoint, and Web Button UI."""

from __future__ import annotations

import logging
import mimetypes
from pathlib import Path
from typing import Any

from aiohttp import web

from edbridge import __version__
from edbridge.core.app import BridgeApp
from edbridge.core.interfaces import AccessInterface
from edbridge.core.permissions import InterfaceContext
from edbridge.interfaces.http.auth import check_control_auth, extract_bearer_token
from edbridge.interfaces.http.studio_routes import register_studio_routes
from edbridge.interfaces.http.ui import CONTROL_UI_HTML

_STATIC_DIR = Path(__file__).resolve().parent / "static"

logger = logging.getLogger(__name__)

_BRIDGE_KEY: web.AppKey[BridgeApp] = web.AppKey("bridge", BridgeApp)
_TOKEN_KEY: web.AppKey[str] = web.AppKey("api_token", str)


def create_web_app(
    bridge: BridgeApp, *, api_token: str = "", ui_enabled: bool = True
) -> web.Application:
    """Build the aiohttp Application wired strictly to BridgeApp."""
    app = web.Application()
    app[_BRIDGE_KEY] = bridge
    app[_TOKEN_KEY] = api_token

    def _require_control(request: web.Request) -> web.Response | None:
        if not check_control_auth(request, app[_TOKEN_KEY]):
            return web.json_response({"error": "Unauthorized"}, status=401)
        return None

    async def handle_ui(_: web.Request) -> web.Response:
        index_file = _STATIC_DIR / "index.html"
        if index_file.is_file():
            return web.Response(body=index_file.read_bytes(), content_type="text/html")
        return web.Response(text=CONTROL_UI_HTML, content_type="text/html")

    async def handle_asset(request: web.Request) -> web.Response:
        name = Path(request.match_info["filename"]).name
        asset_path = _STATIC_DIR / "assets" / name
        if not name or not asset_path.is_file():
            raise web.HTTPNotFound()
        ctype, _ = mimetypes.guess_type(name)
        return web.Response(
            body=asset_path.read_bytes(),
            content_type=ctype or "application/octet-stream",
        )

    async def handle_health(request: web.Request) -> web.Response:
        if denied := _require_control(request):
            return denied
        return web.json_response(await bridge.check_health())

    async def handle_status(request: web.Request) -> web.Response:
        if denied := _require_control(request):
            return denied
        return web.json_response(bridge.get_status())

    async def handle_routes(request: web.Request) -> web.Response:
        if denied := _require_control(request):
            return denied
        return web.json_response({"routes": bridge.list_routes()})

    async def handle_trigger_route(request: web.Request) -> web.Response:
        if denied := _require_control(request):
            return denied
        route_id = request.match_info["route_id"]
        body: dict[str, Any] = {}
        if request.can_read_body:
            try:
                body = await request.json()
            except Exception:
                return web.json_response({"error": "Invalid JSON body"}, status=400)
        force = bool(body.get("force", True))
        dry_run = bool(body.get("dry_run", False))
        try:
            result = await bridge.trigger_route(route_id, force=force, dry_run=dry_run)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        return web.json_response(result.model_dump(mode="json"))

    async def handle_pause_route(request: web.Request) -> web.Response:
        if denied := _require_control(request):
            return denied
        route_id = request.match_info["route_id"]
        if not bridge.pause_route(route_id):
            return web.json_response({"error": f"Unknown route '{route_id}'"}, status=404)
        return web.json_response({"route_id": route_id, "paused": True})

    async def handle_resume_route(request: web.Request) -> web.Response:
        if denied := _require_control(request):
            return denied
        route_id = request.match_info["route_id"]
        if not bridge.resume_route(route_id):
            return web.json_response({"error": f"Unknown route '{route_id}'"}, status=404)
        return web.json_response({"route_id": route_id, "paused": False})

    async def handle_targets(request: web.Request) -> web.Response:
        if denied := _require_control(request):
            return denied
        return web.json_response({"targets": bridge.list_targets()})

    async def handle_timers(request: web.Request) -> web.Response:
        if denied := _require_control(request):
            return denied
        return web.json_response({"timers": bridge.list_timers()})

    async def handle_fire_timer(request: web.Request) -> web.Response:
        if denied := _require_control(request):
            return denied
        timer_id = request.match_info["timer_id"]
        fired = await bridge.fire_timer(timer_id)
        if not fired:
            return web.json_response({"error": f"Unknown timer '{timer_id}'"}, status=404)
        return web.json_response({"timer_id": timer_id, "fired": True})

    async def handle_history(request: web.Request) -> web.Response:
        if denied := _require_control(request):
            return denied
        try:
            limit = int(request.query.get("limit", "50"))
        except ValueError:
            return web.json_response({"error": "Invalid limit parameter"}, status=400)
        route_id = request.query.get("route_id")
        rows = await bridge.get_run_history(limit=max(1, min(limit, 500)), route_id=route_id)
        return web.json_response({"history": rows})

    # --- Realtime ingress endpoints (domain-agnostic) ---

    async def handle_ingest_ping(request: web.Request) -> web.Response:
        source = request.query.get("source", "elite_dangerous.edmc")
        token = extract_bearer_token(request)
        target = bridge.targets.find_by_ingest_token(source, token)
        if target is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        return web.json_response(
            {
                "ok": True,
                "protocol_version": 1,
                "version": __version__,
                "target_id": target.target_id,
            }
        )

    async def handle_ingest_events(request: web.Request) -> web.Response:
        token = extract_bearer_token(request)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "Payload must be a JSON object"}, status=400)
        source = str(payload.get("source") or "elite_dangerous.edmc")
        try:
            result = await bridge.ingest_events(source, token, payload)
        except PermissionError:
            return web.json_response({"error": "Unauthorized"}, status=401)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(result)

    if ui_enabled:
        app.router.add_get("/", handle_ui)
    app.router.add_get("/api/v1/health", handle_health)
    app.router.add_get("/api/v1/status", handle_status)
    app.router.add_get("/api/v1/routes", handle_routes)
    app.router.add_post("/api/v1/routes/{route_id}/trigger", handle_trigger_route)
    app.router.add_post("/api/v1/routes/{route_id}/pause", handle_pause_route)
    app.router.add_post("/api/v1/routes/{route_id}/resume", handle_resume_route)
    app.router.add_get("/api/v1/targets", handle_targets)
    app.router.add_get("/api/v1/timers", handle_timers)
    app.router.add_post("/api/v1/timers/{timer_id}/fire", handle_fire_timer)
    app.router.add_get("/api/v1/history", handle_history)
    app.router.add_get("/api/v1/ingest/ping", handle_ingest_ping)
    app.router.add_post("/api/v1/ingest/events", handle_ingest_events)
    register_studio_routes(app, bridge, api_token)
    if ui_enabled:
        app.router.add_get("/assets/{filename}", handle_asset)
    return app


class HttpControlInterface(AccessInterface):
    """Lifecycle wrapper running the aiohttp server inside BridgeApp."""

    interface_id = "http"

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        api_token: str = "",
        ui_enabled: bool = True,
    ) -> None:
        self.host = host
        self.port = port
        self.api_token = api_token
        self.ui_enabled = ui_enabled
        self._runner: web.AppRunner | None = None

    async def start(self, ctx: InterfaceContext) -> None:
        web_app = create_web_app(ctx.app, api_token=self.api_token, ui_enabled=self.ui_enabled)
        self._runner = web.AppRunner(web_app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        ctx.logger.info("HTTP control interface listening on http://%s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
