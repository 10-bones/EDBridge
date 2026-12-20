"""Distributed remote plugin proxy over HTTPS + JSON-RPC 2.0 + Standard Webhooks v1 HMAC.

Allows ED-Bridge hosts to connect to plugins running in separate containers, hosts,
or polyglot runtimes (Python, Go, Rust, Node.js) with full SSRF policy enforcement
(``core/net.py``) and mutual Standard Webhooks v1 HMAC-SHA256 authentication.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import time
from typing import Any

import aiohttp

from edbridge.core.config import OutboundNetworkPolicy
from edbridge.core.interfaces import BridgePlugin
from edbridge.core.manifest import PluginManifest
from edbridge.core.net import safe_request, validate_outbound_url
from edbridge.core.permissions import PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.rpc_host import _RpcIngestor, _RpcPoller, _RpcProvider, _RpcSink
from edbridge.core.security import (
    HEADER_WEBHOOK_ID,
    HEADER_WEBHOOK_SIGNATURE,
    HEADER_WEBHOOK_TIMESTAMP,
    SignalSecurityError,
    compute_standard_webhook_signature,
)

logger = logging.getLogger(__name__)

_DEFAULT_MAX_SKEW_SECONDS = 300


def sign_remote_rpc_headers(
    secret: str,
    raw_body: bytes,
    *,
    webhook_id: str | None = None,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Build Standard Webhooks v1 headers for a remote JSON-RPC 2.0 HTTP payload."""
    wid = webhook_id or f"rpc_{secrets.token_hex(12)}"
    ts = str(int(time.time()) if timestamp is None else int(timestamp))
    sig = compute_standard_webhook_signature(secret, wid, ts, raw_body)
    return {
        HEADER_WEBHOOK_ID: wid,
        HEADER_WEBHOOK_TIMESTAMP: ts,
        HEADER_WEBHOOK_SIGNATURE: sig,
    }


def verify_remote_rpc_headers(
    secret: str,
    *,
    webhook_id: str,
    webhook_timestamp: str,
    webhook_signature: str,
    raw_body: bytes,
    seen_ids: dict[str, float] | None = None,
    max_skew_seconds: int = _DEFAULT_MAX_SKEW_SECONDS,
) -> None:
    """Verify Standard Webhooks v1 headers with timestamp skew & optional replay tracking."""
    wid = (webhook_id or "").strip()
    ts_str = (webhook_timestamp or "").strip()
    sig_header = (webhook_signature or "").strip()
    if not wid or not ts_str or not sig_header:
        raise SignalSecurityError("Missing Standard Webhooks authentication headers")

    try:
        ts_val = int(ts_str)
    except ValueError as exc:
        raise SignalSecurityError("Invalid webhook-timestamp header") from exc

    now = time.time()
    if abs(now - ts_val) > max_skew_seconds:
        raise SignalSecurityError(
            f"Remote RPC signature timestamp outside ±{max_skew_seconds}s replay window"
        )

    expected = compute_standard_webhook_signature(secret, wid, ts_str, raw_body)
    candidates = [tok.strip() for tok in sig_header.split() if tok.strip()]
    if not any(hmac.compare_digest(expected, cand) for cand in candidates):
        raise SignalSecurityError("Remote RPC Standard Webhooks HMAC signature verification failed")

    if seen_ids is not None:
        cutoff = now - max_skew_seconds
        expired = [k for k, t in seen_ids.items() if t < cutoff]
        for k in expired:
            del seen_ids[k]
        if wid in seen_ids:
            raise SignalSecurityError(f"Replayed remote RPC webhook-id '{wid}'")
        seen_ids[wid] = now


class RemoteRpcPluginProxy(BridgePlugin):
    """Host-side ``BridgePlugin`` proxy speaking JSON-RPC 2.0 to a remote HTTP(S) plugin."""

    runtime_mode: str = "remote"

    def __init__(
        self,
        endpoint: str,
        *,
        manifest: PluginManifest,
        webhook_secret: str = "",
        network_policy: OutboundNetworkPolicy | None = None,
        schemas: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.remote_endpoint = endpoint.strip()
        self.manifest = manifest
        self.plugin_id = manifest.plugin_id
        self.version = manifest.version
        self.api_version = manifest.api_version
        self.description = manifest.description
        self.default_permissions = tuple(manifest.required_permissions)
        self._webhook_secret = webhook_secret.strip()
        self._network_policy = network_policy
        self._schemas = dict(schemas or {})
        self._timeout = max(1.0, float(timeout))
        self._session: aiohttp.ClientSession | None = None
        self._req_id = 0
        self._seen_response_ids: dict[str, float] = {}

    @classmethod
    async def probe_and_create(
        cls,
        endpoint: str,
        *,
        webhook_secret: str = "",
        network_policy: OutboundNetworkPolicy | None = None,
        timeout: float = 15.0,
        plugin_id_hint: str = "remote_probe",
    ) -> RemoteRpcPluginProxy:
        """Validate endpoint against SSRF policy, fetch remote manifest/schemas, return proxy."""
        cleaned = await validate_outbound_url(endpoint, network_policy)
        placeholder = PluginManifest(
            plugin_id=plugin_id_hint if plugin_id_hint.isidentifier() else "remote_probe",
            name="Remote RPC Probe",
            version="0.1.0",
            description="Temporary remote plugin probe",
        )
        proxy = cls(
            cleaned,
            manifest=placeholder,
            webhook_secret=webhook_secret,
            network_policy=network_policy,
            timeout=timeout,
        )
        try:
            manifest_raw = await proxy.rpc_call("plugin.manifest", {})
            manifest = PluginManifest.model_validate(manifest_raw)
            manifest = manifest.model_copy(
                update={
                    "provides": manifest.provides.model_copy(
                        update={
                            "sources": [],
                            "filters": [],
                            "formatters": [],
                            "mutation_sinks": [],
                            "types": [],
                        }
                    )
                }
            )
            schemas = await proxy.rpc_call("plugin.config_schemas", {})
            proxy.manifest = manifest
            proxy.plugin_id = manifest.plugin_id
            proxy.version = manifest.version
            proxy.api_version = manifest.api_version
            proxy.description = manifest.description
            proxy.default_permissions = tuple(manifest.required_permissions)
            proxy._schemas = schemas if isinstance(schemas, dict) else {}
            return proxy
        except Exception:
            await proxy.stop()
            raise

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout)
            )
        return self._session

    async def rpc_call(self, method: str, params: dict[str, Any]) -> Any:
        """Send an SSRF-checked, Standard-Webhooks-signed JSON-RPC 2.0 POST request."""
        session = await self._ensure_session()
        self._req_id += 1
        req_id = self._req_id
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }
        raw_body = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._webhook_secret:
            headers.update(sign_remote_rpc_headers(self._webhook_secret, raw_body))

        async with safe_request(
            session,
            "POST",
            self.remote_endpoint,
            policy=self._network_policy,
            data=raw_body,
            headers=headers,
        ) as resp:
            resp_bytes = await resp.read()
            if resp.status >= 400:
                detail = resp_bytes.decode("utf-8", errors="replace").strip()[:300]
                raise RuntimeError(
                    f"Remote plugin '{self.plugin_id}' HTTP {resp.status} on '{method}': {detail}"
                )
            if self._webhook_secret:
                resp_sig = resp.headers.get(HEADER_WEBHOOK_SIGNATURE, "")
                if resp_sig:
                    verify_remote_rpc_headers(
                        self._webhook_secret,
                        webhook_id=resp.headers.get(HEADER_WEBHOOK_ID, ""),
                        webhook_timestamp=resp.headers.get(HEADER_WEBHOOK_TIMESTAMP, ""),
                        webhook_signature=resp_sig,
                        raw_body=resp_bytes,
                        seen_ids=self._seen_response_ids,
                    )

        try:
            data = json.loads(resp_bytes.decode("utf-8"))
        except Exception as exc:
            raise RuntimeError(
                f"Remote plugin '{self.plugin_id}' returned invalid JSON on '{method}': {exc}"
            ) from exc

        if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
            raise SignalSecurityError(
                f"Remote plugin '{self.plugin_id}' response is not JSON-RPC 2.0"
            )
        if data.get("id") != req_id:
            raise SignalSecurityError(
                f"Remote JSON-RPC id mismatch: expected {req_id}, got {data.get('id')}"
            )
        if "error" in data and data["error"] is not None:
            raise RuntimeError(f"Remote RPC error from '{self.plugin_id}': {data['error']}")
        return data.get("result")

    async def initialize(self, ctx: PluginContext) -> None:
        self._network_policy = ctx.network_policy
        await self.rpc_call(
            "plugin.initialize",
            {"plugin_id": ctx.plugin_id, "settings": dict(ctx.settings)},
        )

    def register(self, registry: PluginRegistry) -> None:
        assert self.manifest is not None
        for p_name in self.manifest.provides.pollers:
            registry.register_poller(p_name, _RpcPoller(self, p_name))
        for s_name in self.manifest.provides.sinks:
            registry.register_sink(s_name, _RpcSink(self, s_name))
        for e_name in self.manifest.provides.providers:
            registry.register_provider(e_name, _RpcProvider(self, e_name))
        for i_name in self.manifest.provides.ingestors:
            registry.register_ingestor(i_name, _RpcIngestor(self, i_name))

    def config_schemas(self) -> dict[str, Any]:
        return dict(self._schemas)

    async def health_check(self) -> dict[str, Any]:
        try:
            res = await self.rpc_call("plugin.health", {})
            return dict(res) if isinstance(res, dict) else {"ok": True}
        except Exception as exc:
            return {
                "ok": False,
                "error": str(exc).strip() or type(exc).__name__,
                "endpoint": self.remote_endpoint,
            }

    async def stop(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
