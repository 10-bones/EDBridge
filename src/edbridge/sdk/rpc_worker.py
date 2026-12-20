"""Standard JSON-RPC 2.0 stdio worker runner for isolated ED-Bridge plugins.

Usage (spawned automatically by ``SubprocessPluginProxy.from_python_spec``):
    python -u -m edbridge.sdk.rpc_worker path/to/plugin.py
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import Any

from edbridge.core.bus import EventBus
from edbridge.core.config import OutboundNetworkPolicy
from edbridge.core.events import InternalEvent, OutboundMessage
from edbridge.core.interfaces import BridgePlugin
from edbridge.core.permissions import (
    PermissionGuard,
    PluginContext,
    ScopedEventBus,
    ScopedState,
    ScopedTimers,
)
from edbridge.core.registry import PluginRegistry
from edbridge.core.rpc_host import (
    ENV_RPC_SESSION_ID,
    ENV_RPC_SESSION_KEY,
    sign_rpc_frame,
    verify_rpc_frame,
)
from edbridge.core.state import StateStore
from edbridge.core.targets import Target, TargetRegistry
from edbridge.core.timers import TimerService
from edbridge.sdk.testing import load_plugin_from_spec


class _RpcPluginWorker:
    def __init__(self, plugin: BridgePlugin, session_id: str, session_key: str) -> None:
        self._plugin = plugin
        self._session_id = session_id
        self._session_key = session_key
        self._tx_seq = 0
        self._rx_seq = 0
        self._registry = PluginRegistry()
        self._state = StateStore(":memory:")
        self._bus = EventBus()
        self._timers = TimerService()
        self._targets = TargetRegistry()
        self._init_lock = asyncio.Lock()
        self._initialized = False

    async def _ensure_initialized(
        self,
        settings: dict[str, Any],
        *,
        network_policy: OutboundNetworkPolicy | None = None,
        reinitialize: bool = False,
    ) -> None:
        async with self._init_lock:
            if self._initialized and not reinitialize:
                return
            if self._initialized and reinitialize:
                await self._plugin.stop()
                await self._timers.stop_all()
                self._registry = PluginRegistry()
            else:
                await self._state.initialize()
                await self._bus.start()
            manifest = self._plugin.get_manifest()
            perms = set(self._plugin.default_permissions) | set(manifest.required_permissions)
            guard = PermissionGuard(self._plugin.plugin_id, list(perms))
            ctx = PluginContext(
                plugin_id=self._plugin.plugin_id,
                settings=settings,
                guard=guard,
                state=ScopedState(guard, self._state),
                bus=ScopedEventBus(guard, self._bus),
                timers=ScopedTimers(guard, self._timers),
                logger=logging.getLogger(f"edbridge.worker.{self._plugin.plugin_id}"),
                targets=self._targets,
                network_policy=network_policy,
            )
            await self._plugin.initialize(ctx)
            self._plugin.register(self._registry)
            self._initialized = True

    async def handle_method(self, method: str, params: dict[str, Any]) -> tuple[Any, bool]:
        """Dispatch a JSON-RPC 2.0 method; returns ``(result, should_exit)``."""
        if method == "plugin.manifest":
            return self._plugin.get_manifest().model_dump(mode="json"), False

        if method == "plugin.config_schemas":
            return self._plugin.config_schemas(), False

        if method == "plugin.initialize":
            raw_policy = params.get("network_policy")
            policy = (
                OutboundNetworkPolicy.model_validate(raw_policy)
                if isinstance(raw_policy, dict)
                else None
            )
            await self._ensure_initialized(
                dict(params.get("settings") or {}),
                network_policy=policy,
                reinitialize=True,
            )
            return {"ok": True, "plugin_id": self._plugin.plugin_id}, False

        if method == "plugin.poll":
            await self._ensure_initialized({})
            target_type = str(params["target_type"])
            poller = self._registry.pollers[target_type]
            t_raw = params["target"]
            target = Target(
                target_id=t_raw["target_id"],
                plugin=t_raw["plugin"],
                enabled=bool(t_raw.get("enabled", True)),
                tags=list(t_raw.get("tags", [])),
                settings=dict(t_raw.get("settings", {})),
                metadata=dict(t_raw.get("metadata", {})),
            )
            events = await poller.poll(target, force=bool(params.get("force", False)))
            return {"events": [e.model_dump(mode="json") for e in events]}, False

        if method == "plugin.send":
            await self._ensure_initialized({})
            dest_type = str(params["destination_type"])
            sink = self._registry.sinks[dest_type]
            msg = OutboundMessage.model_validate(params["message"])
            evs = [InternalEvent.model_validate(e) for e in (params.get("events") or [])]
            receipt = await sink.send(
                msg,
                destination_id=str(params["destination_id"]),
                settings=dict(params.get("settings") or {}),
                events=evs or None,
            )
            return receipt.model_dump(mode="json"), False

        if method == "plugin.enrich":
            await self._ensure_initialized({})
            provider = self._registry.providers[str(params["name"])]
            ev = InternalEvent.model_validate(params["event"])
            enriched = await provider.enrich(ev)
            return {"event": enriched.model_dump(mode="json")}, False

        if method == "plugin.ingest":
            await self._ensure_initialized({})
            ingestor = self._registry.ingestors[str(params["source_type"])]
            t_raw = params["target"]
            target = Target(
                target_id=t_raw["target_id"],
                plugin=t_raw["plugin"],
                enabled=bool(t_raw.get("enabled", True)),
                tags=list(t_raw.get("tags", [])),
                settings=dict(t_raw.get("settings", {})),
                metadata=dict(t_raw.get("metadata", {})),
            )
            captured: list[dict[str, Any]] = []

            async def _capture(ev: InternalEvent) -> None:
                captured.append(ev.model_dump(mode="json"))

            sub_id = self._bus.subscribe("*", _capture, owner_id="__rpc_capture__")
            try:
                res = await ingestor.ingest(dict(params.get("payload") or {}), target=target)
                await self._bus.drain()
            finally:
                self._bus.unsubscribe(sub_id)
            out = dict(res) if isinstance(res, dict) else {"ok": True}
            if captured:
                out["_emitted_events"] = captured
            return out, False

        if method == "plugin.action":
            await self._ensure_initialized({})
            action = str(params.get("action") or "")
            payload = dict(params.get("payload") or {})
            res = await self._plugin.handle_action(action, payload)
            return dict(res) if isinstance(res, dict) else {"ok": True, "result": res}, False

        if method == "plugin.query_format_spec":
            await self._ensure_initialized({})
            dest_type = str(params.get("destination_type") or "")
            sink = self._registry.sinks[dest_type]
            spec = await sink.query_format_spec(dict(params.get("settings") or {}))
            return (spec.model_dump(mode="json") if spec is not None else None), False

        if method == "plugin.health":
            return await self._plugin.health_check(), False

        if method == "plugin.shutdown":
            async with self._init_lock:
                was_init = self._initialized
                self._initialized = False
                try:
                    if was_init:
                        await self._plugin.stop()
                finally:
                    if was_init:
                        await self._timers.stop_all()
                        await self._bus.stop()
                        await self._state.close()
            return {"ok": True}, True

        raise KeyError(f"Unknown RPC method '{method}'")

    def _write_frame(self, frame: dict[str, Any]) -> None:
        self._tx_seq += 1
        wire = sign_rpc_frame(
            self._session_key, self._session_id, self._tx_seq, "worker->host", frame
        )
        sys.stdout.buffer.write(wire)
        sys.stdout.buffer.flush()

    async def serve_stdio(self) -> None:
        stdin = sys.stdin.buffer
        while True:
            raw_line = await asyncio.to_thread(stdin.readline)
            if not raw_line:
                break
            req_id: Any = None
            try:
                req, new_rx = verify_rpc_frame(
                    self._session_key,
                    self._session_id,
                    "host->worker",
                    self._rx_seq,
                    raw_line,
                )
                self._rx_seq = new_rx
                req_id = req.get("id")
                method = str(req.get("method") or "")
                params = req.get("params") if isinstance(req.get("params"), dict) else {}
                result, should_exit = await self.handle_method(method, params)
                self._write_frame({"jsonrpc": "2.0", "id": req_id, "result": result})
                if should_exit:
                    break
            except Exception as exc:
                self._write_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": str(exc)},
                    }
                )


def main(argv: list[str] | None = None) -> None:
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        sys.stderr.write("Usage: python -m edbridge.sdk.rpc_worker <plugin_spec>\n")
        sys.exit(2)
    session_id = os.environ.get(ENV_RPC_SESSION_ID, "").strip()
    session_key = os.environ.get(ENV_RPC_SESSION_KEY, "").strip()
    if not session_id or not session_key:
        sys.stderr.write("Missing EDBRIDGE_RPC_SESSION_ID or EDBRIDGE_RPC_SESSION_KEY\n")
        sys.exit(2)

    cls = load_plugin_from_spec(args[0])
    worker = _RpcPluginWorker(cls(), session_id, session_key)
    asyncio.run(worker.serve_stdio())


if __name__ == "__main__":
    main()
