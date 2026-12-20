"""Out-of-process isolated plugin host using signed JSON-RPC 2.0 over stdio.

Follows the open-source Language Server Protocol (LSP) / Model Context Protocol (MCP) /
HashiCorp go-plugin architecture: untrusted or polyglot plugins execute in a separate OS
process with a scrubbed environment, communicating exclusively via newline-delimited
JSON-RPC 2.0 frames authenticated with an ephemeral HKDF-derived HMAC-SHA256 session key
and strictly monotonic sequence numbers.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
from pathlib import Path
from typing import Any

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import (
    BridgePlugin,
    ContextProvider,
    EventIngestor,
    EventSink,
    TargetPoller,
)
from edbridge.core.manifest import PluginManifest
from edbridge.core.permissions import PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.security import SignalSecurityError, hkdf_sha256
from edbridge.core.targets import Target

logger = logging.getLogger(__name__)

ENV_RPC_SESSION_ID = "EDBRIDGE_RPC_SESSION_ID"
ENV_RPC_SESSION_KEY = "EDBRIDGE_RPC_SESSION_KEY"

_SAFE_ENV_KEYS = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "COMSPEC",
        "WINDIR",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "LANG",
        "LC_ALL",
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
    }
)


def _canonical_frame(frame: dict[str, Any]) -> bytes:
    clean = {k: v for k, v in frame.items() if k != "_auth"}
    return json.dumps(clean, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def sign_rpc_frame(
    session_key_hex: str,
    session_id: str,
    seq: int,
    direction: str,
    frame: dict[str, Any],
) -> bytes:
    """Attach an HMAC-SHA256 ``_auth`` block to a JSON-RPC 2.0 frame and encode as NDJSON."""
    body = _canonical_frame(frame)
    mac = hmac.new(bytes.fromhex(session_key_hex), digestmod=hashlib.sha256)
    mac.update(f"edbridge-rpc-v1|{session_id}|{direction}|{seq}|".encode())
    mac.update(body)
    signed = {
        **frame,
        "_auth": {
            "sid": session_id,
            "dir": direction,
            "seq": seq,
            "hmac": mac.hexdigest(),
        },
    }
    return (json.dumps(signed, separators=(",", ":"), default=str) + "\n").encode("utf-8")


def verify_rpc_frame(
    session_key_hex: str,
    session_id: str,
    expected_direction: str,
    last_seq: int,
    raw_line: bytes,
) -> tuple[dict[str, Any], int]:
    """Verify an authenticated NDJSON JSON-RPC 2.0 frame and enforce monotonic sequencing."""
    try:
        frame = json.loads(raw_line.decode("utf-8"))
    except Exception as exc:
        raise SignalSecurityError(f"Malformed RPC JSON frame: {exc}") from exc

    if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
        raise SignalSecurityError("Frame is not a valid JSON-RPC 2.0 object")

    auth = frame.get("_auth")
    if not isinstance(auth, dict):
        raise SignalSecurityError("Missing _auth block on JSON-RPC 2.0 frame")

    sid = auth.get("sid")
    direction = auth.get("dir")
    seq = auth.get("seq")
    provided_mac = auth.get("hmac")
    if (
        sid != session_id
        or direction != expected_direction
        or not isinstance(seq, int)
        or isinstance(seq, bool)
        or not isinstance(provided_mac, str)
    ):
        raise SignalSecurityError("Invalid _auth metadata on JSON-RPC 2.0 frame")

    if seq <= last_seq:
        raise SignalSecurityError(f"Replayed RPC frame sequence ({seq} <= {last_seq})")

    body = _canonical_frame(frame)
    mac = hmac.new(bytes.fromhex(session_key_hex), digestmod=hashlib.sha256)
    mac.update(f"edbridge-rpc-v1|{session_id}|{expected_direction}|{seq}|".encode())
    mac.update(body)
    if not hmac.compare_digest(mac.hexdigest(), provided_mac):
        raise SignalSecurityError("JSON-RPC 2.0 frame HMAC verification failed")

    return frame, seq


def build_isolated_env(
    session_id: str,
    session_key_hex: str,
    *,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Create a secret-scrubbed environment dictionary for an isolated plugin subprocess."""
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k.upper() in _SAFE_ENV_KEYS:
            env[k] = v
    # Ensure current package src/ is importable if running from editable checkout
    src_root = str(Path(__file__).resolve().parents[2])
    existing_pp = env.get("PYTHONPATH", "")
    if src_root not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{src_root}{os.pathsep}{existing_pp}" if existing_pp else src_root
    env["PYTHONUTF8"] = "1"
    env[ENV_RPC_SESSION_ID] = session_id
    env[ENV_RPC_SESSION_KEY] = session_key_hex
    if extra_env:
        env.update(extra_env)
    return env


class _RpcPoller(TargetPoller):
    def __init__(self, proxy: SubprocessPluginProxy, target_type: str) -> None:
        self._proxy = proxy
        self._target_type = target_type

    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        res = await self._proxy.rpc_call(
            "plugin.poll",
            {
                "target_type": self._target_type,
                "force": force,
                "target": {
                    "target_id": target.target_id,
                    "plugin": target.plugin,
                    "enabled": target.enabled,
                    "tags": list(target.tags),
                    "settings": dict(target.settings),
                    "metadata": dict(target.metadata),
                },
            },
        )
        items = res.get("events", []) if isinstance(res, dict) else []
        out: list[InternalEvent] = []
        for item in items:
            if isinstance(item, dict) and item.get("specversion") == "1.0":
                out.append(InternalEvent.from_cloudevent(item))
            else:
                out.append(InternalEvent.model_validate(item))
        return out


class _RpcSink(EventSink):
    def __init__(self, proxy: SubprocessPluginProxy, destination_type: str) -> None:
        self._proxy = proxy
        self._destination_type = destination_type

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        res = await self._proxy.rpc_call(
            "plugin.send",
            {
                "destination_type": self._destination_type,
                "destination_id": destination_id,
                "settings": dict(settings),
                "message": message.model_dump(mode="json"),
                "events": [e.model_dump(mode="json") for e in (events or [])],
            },
        )
        return DeliveryReceipt.model_validate(res)


class _RpcProvider(ContextProvider):
    def __init__(self, proxy: SubprocessPluginProxy, name: str) -> None:
        self._proxy = proxy
        self._name = name

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        res = await self._proxy.rpc_call(
            "plugin.enrich",
            {"name": self._name, "event": event.model_dump(mode="json")},
        )
        if isinstance(res, dict) and "event" in res:
            return InternalEvent.model_validate(res["event"])
        if isinstance(res, dict):
            ctx = dict(event.context)
            ctx[self._name] = res
            return event.model_copy(update={"context": ctx})
        return event


class _RpcIngestor(EventIngestor):
    def __init__(self, proxy: SubprocessPluginProxy, source_type: str) -> None:
        self._proxy = proxy
        self._source_type = source_type

    async def ingest(self, payload: dict[str, Any], *, target: Target) -> dict[str, Any]:
        res = await self._proxy.rpc_call(
            "plugin.ingest",
            {
                "source_type": self._source_type,
                "payload": payload,
                "target": {
                    "target_id": target.target_id,
                    "plugin": target.plugin,
                    "enabled": target.enabled,
                    "tags": list(target.tags),
                    "settings": dict(target.settings),
                    "metadata": dict(target.metadata),
                },
            },
        )
        return dict(res) if isinstance(res, dict) else {"ok": True}


class SubprocessPluginProxy(BridgePlugin):
    """Host-side ``BridgePlugin`` proxy executing a plugin inside an isolated OS process."""

    def __init__(
        self,
        command: list[str],
        *,
        manifest: PluginManifest,
        schemas: dict[str, Any] | None = None,
        timeout: float = 15.0,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self._command = list(command)
        self.manifest = manifest
        self.plugin_id = manifest.plugin_id
        self.version = manifest.version
        self.api_version = manifest.api_version
        self.description = manifest.description
        self.default_permissions = tuple(manifest.required_permissions)
        self._schemas = dict(schemas or {})
        self._timeout = timeout
        self._cwd = cwd
        self._extra_env = dict(extra_env or {})

        self._session_id = f"rpc_{secrets.token_hex(12)}"
        self._session_key = hkdf_sha256(
            secrets.token_bytes(32),
            32,
            salt=self._session_id.encode("utf-8"),
            info=f"edbridge-rpc-session-v1|{manifest.plugin_id}".encode(),
        ).hex()
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._req_id = 0
        self._tx_seq = 0
        self._rx_seq = 0
        self._ctx: PluginContext | None = None

    @classmethod
    async def from_python_spec(
        cls,
        spec: str,
        *,
        timeout: float = 15.0,
        cwd: Path | None = None,
    ) -> SubprocessPluginProxy:
        """Spawn a Python plugin in an isolated subprocess and probe its manifest."""
        cmd = [sys.executable, "-u", "-m", "edbridge.sdk.rpc_worker", spec]
        return await cls.probe_and_create(cmd, timeout=timeout, cwd=cwd)

    @classmethod
    async def probe_and_create(
        cls,
        command: list[str],
        *,
        timeout: float = 15.0,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> SubprocessPluginProxy:
        """Spawn an arbitrary JSON-RPC 2.0 plugin binary, fetch its manifest, and return a proxy."""
        placeholder = PluginManifest(
            plugin_id="rpc_probe",
            name="RPC Probe",
            version="0.1.0",
            description="Temporary probe manifest",
        )
        proxy = cls(
            command,
            manifest=placeholder,
            timeout=timeout,
            cwd=cwd,
            extra_env=extra_env,
        )
        await proxy._ensure_process()
        try:
            manifest_raw = await proxy.rpc_call("plugin.manifest", {})
            manifest = PluginManifest.model_validate(manifest_raw)
            # Restrict proxy manifest.provides to the async RPC-proxied capability buckets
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

    async def _ensure_process(self) -> bool:
        """Spawn the isolated worker subprocess if not running. Returns True if newly spawned."""
        if self._proc is not None and self._proc.returncode is None:
            return False
        env = build_isolated_env(
            self._session_id,
            self._session_key,
            extra_env=self._extra_env,
        )
        self._tx_seq = 0
        self._rx_seq = 0
        self._proc = await asyncio.create_subprocess_exec(
            *self._command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self._cwd) if self._cwd is not None else None,
            env=env,
        )
        return True

    async def _send_rpc_locked(self, method: str, params: dict[str, Any]) -> Any:
        assert self._proc is not None
        assert self._proc.stdin is not None
        assert self._proc.stdout is not None

        self._req_id += 1
        req_id = self._req_id
        self._tx_seq += 1
        frame = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }
        wire = sign_rpc_frame(
            self._session_key, self._session_id, self._tx_seq, "host->worker", frame
        )
        self._proc.stdin.write(wire)
        await self._proc.stdin.drain()

        try:
            raw_line = await asyncio.wait_for(
                self._proc.stdout.readline(), timeout=self._timeout
            )
        except TimeoutError as exc:
            raise TimeoutError(
                f"Isolated plugin '{self.plugin_id}' timed out on RPC '{method}'"
            ) from exc

        if not raw_line:
            stderr_text = ""
            if self._proc.stderr is not None:
                stderr_bytes = await self._proc.stderr.read()
                stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"Isolated plugin '{self.plugin_id}' closed stdout unexpectedly: {stderr_text}"
            )

        resp, new_rx = verify_rpc_frame(
            self._session_key,
            self._session_id,
            "worker->host",
            self._rx_seq,
            raw_line,
        )
        self._rx_seq = new_rx

        if resp.get("id") != req_id:
            raise SignalSecurityError(
                f"JSON-RPC response id mismatch: expected {req_id}, got {resp.get('id')}"
            )
        if "error" in resp and resp["error"] is not None:
            err = resp["error"]
            raise RuntimeError(f"RPC error from '{self.plugin_id}': {err}")
        return resp.get("result")

    async def rpc_call(self, method: str, params: dict[str, Any]) -> Any:
        """Send an authenticated JSON-RPC 2.0 request and verify the signed response."""
        async with self._lock:
            spawned = await self._ensure_process()
            # Re-send plugin settings after a crash-respawn so worker never runs with {}
            if spawned and self._ctx is not None and method != "plugin.initialize":
                await self._send_rpc_locked(
                    "plugin.initialize",
                    {"plugin_id": self._ctx.plugin_id, "settings": dict(self._ctx.settings)},
                )
            return await self._send_rpc_locked(method, params)

    async def initialize(self, ctx: PluginContext) -> None:
        self._ctx = ctx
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
        if self._proc is None or self._proc.returncode is not None:
            return {"ok": False, "detail": "isolated worker process not running"}
        res = await self.rpc_call("plugin.health", {})
        return dict(res) if isinstance(res, dict) else {"ok": True}

    async def stop(self) -> None:
        if self._proc is None:
            return
        proc = self._proc
        if proc.returncode is None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.rpc_call("plugin.shutdown", {}), timeout=2.0)
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
        self._proc = None
