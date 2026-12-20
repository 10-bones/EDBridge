"""Remote HTTP JSON-RPC 2.0 server helper for hosting any ED-Bridge plugin as a microservice.

Exposes ``POST /rpc`` (authenticated with Standard Webhooks v1 HMAC-SHA256 when
``webhook_secret`` is provided) and ``GET /health``, reusing the exact same
``_RpcPluginWorker`` method dispatcher as subprocess plugins.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from aiohttp import web

from edbridge.core.interfaces import BridgePlugin
from edbridge.core.remote_rpc import sign_remote_rpc_headers, verify_remote_rpc_headers
from edbridge.core.security import (
    HEADER_WEBHOOK_ID,
    HEADER_WEBHOOK_SIGNATURE,
    HEADER_WEBHOOK_TIMESTAMP,
    SignalSecurityError,
)
from edbridge.sdk.rpc_worker import _RpcPluginWorker

logger = logging.getLogger(__name__)


def create_remote_plugin_app(
    plugin: BridgePlugin,
    *,
    webhook_secret: str = "",
) -> web.Application:
    """Create an aiohttp web Application hosting ``plugin`` over JSON-RPC 2.0 ``POST /rpc``."""
    worker = _RpcPluginWorker(plugin, session_id="remote", session_key="00" * 32)
    secret = webhook_secret.strip()
    seen_ids: dict[str, float] = {}

    def _signed_json_response(payload: dict[str, Any], *, status: int = 200) -> web.Response:
        raw = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
        headers: dict[str, str] = {}
        if secret:
            headers.update(sign_remote_rpc_headers(secret, raw))
        return web.Response(
            body=raw,
            status=status,
            content_type="application/json",
            headers=headers,
        )

    async def handle_health(_: web.Request) -> web.Response:
        return web.json_response({"ok": True, "plugin_id": plugin.plugin_id})

    async def handle_rpc(request: web.Request) -> web.Response:
        raw_body = await request.read()
        if secret:
            try:
                verify_remote_rpc_headers(
                    secret,
                    webhook_id=request.headers.get(HEADER_WEBHOOK_ID, ""),
                    webhook_timestamp=request.headers.get(HEADER_WEBHOOK_TIMESTAMP, ""),
                    webhook_signature=request.headers.get(HEADER_WEBHOOK_SIGNATURE, ""),
                    raw_body=raw_body,
                    seen_ids=seen_ids,
                )
            except SignalSecurityError as exc:
                return web.json_response({"error": str(exc)}, status=401)

        try:
            req = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            return _signed_json_response(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Invalid JSON: {exc}"},
                },
                status=400,
            )

        if not isinstance(req, dict) or req.get("jsonrpc") != "2.0":
            return _signed_json_response(
                {
                    "jsonrpc": "2.0",
                    "id": req.get("id") if isinstance(req, dict) else None,
                    "error": {"code": -32600, "message": "Request must be JSON-RPC 2.0"},
                },
                status=400,
            )

        req_id = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        try:
            result, _ = await worker.handle_method(method, params)
            return _signed_json_response({"jsonrpc": "2.0", "id": req_id, "result": result})
        except Exception as exc:
            logger.exception("Remote plugin '%s' error on '%s'", plugin.plugin_id, method)
            return _signed_json_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": str(exc)},
                }
            )

    async def _on_shutdown(_: web.Application) -> None:
        try:
            await worker.handle_method("plugin.shutdown", {})
        except Exception:
            logger.exception("Error shutting down remote plugin '%s'", plugin.plugin_id)

    app = web.Application()
    app.router.add_get("/health", handle_health)
    app.router.add_post("/rpc", handle_rpc)
    app.on_shutdown.append(_on_shutdown)
    return app
