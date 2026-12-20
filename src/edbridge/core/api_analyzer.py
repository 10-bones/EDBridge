"""Domain-agnostic Target API Analyzer.

Probes an arbitrary HTTP/HTTPS URL to discover available REST/OpenAPI endpoints,
authentication requirements, rate-limit headers, and JSON response schemas, then
asks loaded plugins whether any built-in integration matches — or falls back to
recommending a generic ``http_json.endpoint`` source / ``webhook.generic`` sink.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlparse

import aiohttp

from edbridge.core.config import OutboundNetworkPolicy
from edbridge.core.interfaces import BridgePlugin
from edbridge.core.net import safe_request, validate_outbound_url

_OPENAPI_PATHS = (
    "/openapi.json",
    "/swagger.json",
    "/.well-known/openapi.json",
    "/api/openapi.json",
    "/swagger/v1/swagger.json",
)
_DISCOVERY_PATHS = ("/api", "/api/v1", "/health", "/status")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(text: str, fallback: str = "custom_api") -> str:
    slug = _SLUG_RE.sub("_", text.lower()).strip("_")
    return (slug[:32] or fallback).strip("_") or fallback


def _flatten_json_schema(
    obj: Any, *, prefix: str = "data", max_fields: int = 60, depth: int = 0
) -> list[dict[str, Any]]:
    """Extract readable field paths, inferred types, and short sample values from JSON."""
    fields: list[dict[str, Any]] = []

    def _walk(val: Any, path: str, lvl: int) -> None:
        if len(fields) >= max_fields or lvl > 4:
            return
        if isinstance(val, dict):
            if not val:
                fields.append({"path": path, "type": "object", "sample": "{}"})
                return
            for k, v in val.items():
                if len(fields) >= max_fields:
                    break
                child = f"{path}.{k}"
                if isinstance(v, (dict, list)):
                    _walk(v, child, lvl + 1)
                else:
                    fields.append(
                        {
                            "path": child,
                            "type": _json_type(v),
                            "sample": _short_sample(v),
                        }
                    )
        elif isinstance(val, list):
            fields.append(
                {
                    "path": path,
                    "type": f"array[{len(val)}]",
                    "sample": f"{len(val)} items",
                }
            )
            if val and isinstance(val[0], dict):
                _walk(val[0], f"{path}[]", lvl + 1)
        else:
            fields.append({"path": path, "type": _json_type(val), "sample": _short_sample(val)})

    _walk(obj, prefix, depth)
    return fields


def _json_type(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "boolean"
    if isinstance(val, int):
        return "integer"
    if isinstance(val, float):
        return "number"
    if isinstance(val, str):
        return "string"
    return type(val).__name__


def _short_sample(val: Any, limit: int = 80) -> str:
    s = str(val)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _extract_openapi_summary(doc: dict[str, Any], spec_url: str) -> dict[str, Any] | None:
    if not isinstance(doc, dict):
        return None
    if not ("openapi" in doc or "swagger" in doc or isinstance(doc.get("paths"), dict)):
        return None
    info = doc.get("info") if isinstance(doc.get("info"), dict) else {}
    paths = doc.get("paths") if isinstance(doc.get("paths"), dict) else {}
    endpoints: list[dict[str, Any]] = []
    for path_str, methods in paths.items():
        if not isinstance(methods, dict):
            continue
        for method, op in methods.items():
            m_up = method.upper()
            if m_up not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                continue
            op_dict = op if isinstance(op, dict) else {}
            params = [
                p.get("name")
                for p in (op_dict.get("parameters") or [])
                if isinstance(p, dict) and p.get("name")
            ]
            summary_text = str(op_dict.get("summary") or op_dict.get("description") or "")
            endpoints.append(
                {
                    "method": m_up,
                    "path": str(path_str),
                    "summary": summary_text[:120],
                    "operation_id": str(op_dict.get("operationId") or ""),
                    "parameters": params[:10],
                }
            )
            if len(endpoints) >= 40:
                break
        if len(endpoints) >= 40:
            break
    return {
        "spec_url": spec_url,
        "spec_version": str(doc.get("openapi") or doc.get("swagger") or ""),
        "title": str(info.get("title") or ""),
        "version": str(info.get("version") or ""),
        "description": str(info.get("description") or "")[:300],
        "endpoint_count": len(endpoints),
        "endpoints": endpoints,
    }


async def _probe_get(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict[str, str],
    *,
    network_policy: OutboundNetworkPolicy | None = None,
) -> dict[str, Any]:
    try:
        async with safe_request(
            session, "GET", url, policy=network_policy, headers=headers, allow_redirects=True
        ) as resp:
            ctype = resp.headers.get("Content-Type", "")
            raw_bytes = await resp.content.read(256 * 1024)
            text = raw_bytes.decode("utf-8", errors="replace")
            parsed_json: Any = None
            if "json" in ctype.lower() or text.lstrip().startswith(("{", "[")):
                try:
                    parsed_json = json.loads(text)
                except Exception:
                    parsed_json = None
            rate_limits = {
                k: v
                for k, v in resp.headers.items()
                if "ratelimit" in k.lower() or k.lower() == "retry-after"
            }
            return {
                "ok": 200 <= resp.status < 300,
                "reachable": True,
                "url": str(resp.url),
                "status": resp.status,
                "content_type": ctype,
                "headers": {
                    k: v
                    for k, v in resp.headers.items()
                    if k.lower() in ("server", "www-authenticate", "x-powered-by", "allow")
                },
                "rate_limits": rate_limits,
                "json": parsed_json,
                "text_preview": text[:400] if parsed_json is None else "",
            }
    except Exception as exc:
        return {
            "ok": False,
            "reachable": False,
            "url": url,
            "status": None,
            "content_type": "",
            "headers": {},
            "rate_limits": {},
            "json": None,
            "error": str(exc),
        }


async def analyze_target_url(
    url: str,
    *,
    auth_header: str = "",
    token: str = "",
    plugins: Iterable[BridgePlugin] = (),
    timeout_seconds: float = 8.0,
    session: aiohttp.ClientSession | None = None,
    network_policy: OutboundNetworkPolicy | None = None,
) -> dict[str, Any]:
    """Analyze a target URL for API capabilities, OpenAPI specs, JSON fields, and plugin matches."""
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("URL is required")
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("URL must be a valid http:// or https:// address")
    # Enforce SSRF / outbound network policy up front on the primary URL
    cleaned = await validate_outbound_url(cleaned, network_policy)

    origin = f"{parsed.scheme}://{parsed.netloc}"
    req_headers: dict[str, str] = {
        "Accept": "application/json, text/plain;q=0.8, */*;q=0.5",
        "User-Agent": "EDBridge-ApiAnalyzer/0.1",
    }
    if token.strip():
        h_name = auth_header.strip() or "Authorization"
        req_headers[h_name] = (
            f"Bearer {token.strip()}"
            if h_name.lower() == "authorization" and " " not in token.strip()
            else token.strip()
        )

    owns_session = session is None
    if session is None:
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_seconds))

    try:
        primary = await _probe_get(session, cleaned, req_headers, network_policy=network_policy)
        openapi: dict[str, Any] | None = None
        primary_is_openapi = False
        if isinstance(primary.get("json"), dict):
            openapi = _extract_openapi_summary(primary["json"], cleaned)
            primary_is_openapi = openapi is not None

        discovered: list[dict[str, Any]] = []
        if primary["reachable"] and openapi is None:
            for spec_path in _OPENAPI_PATHS:
                spec_url = origin + spec_path
                if spec_url == cleaned:
                    continue
                res = await _probe_get(
                    session, spec_url, req_headers, network_policy=network_policy
                )
                if res["ok"] and isinstance(res.get("json"), dict):
                    openapi = _extract_openapi_summary(res["json"], spec_url)
                    if openapi is not None:
                        break

            # If user entered a bare host, check common discovery endpoints
            if parsed.path in ("", "/"):
                for dpath in _DISCOVERY_PATHS:
                    durl = origin + dpath
                    res = await _probe_get(
                        session, durl, req_headers, network_policy=network_policy
                    )
                    if res["status"] is not None and res["status"] < 500 and res["status"] != 404:
                        discovered.append(
                            {
                                "path": dpath,
                                "url": durl,
                                "status": res["status"],
                                "is_json": res.get("json") is not None,
                                "content_type": res["content_type"],
                            }
                        )

        json_fields: list[dict[str, Any]] = []
        sample_payload: Any = None
        if primary.get("json") is not None and not primary_is_openapi:
            json_fields = _flatten_json_schema(primary["json"])
            sample_payload = primary["json"]

        auth_required = primary["status"] in (401, 403) or (
            "www-authenticate" in {k.lower() for k in primary.get("headers", {})}
        )

        probe_context: dict[str, Any] = {
            "url": cleaned,
            "origin": origin,
            "host": parsed.hostname or "",
            "path": parsed.path or "/",
            "reachable": primary["reachable"],
            "ok": primary["ok"],
            "status": primary["status"],
            "content_type": primary["content_type"],
            "auth_required": auth_required,
            "headers": primary.get("headers", {}),
            "rate_limits": primary.get("rate_limits", {}),
            "json": primary.get("json"),
            "openapi": openapi,
        }

        suggestions: list[dict[str, Any]] = []
        for plugin in plugins:
            try:
                match = plugin.match_analyzed_target(probe_context)
            except Exception:
                match = None
            if match:
                suggestions.append({"plugin_id": plugin.plugin_id, **match})

        # Generic fallback suggestions for custom / player-built APIs
        host_slug = _slugify(parsed.hostname or "custom_api")
        if primary.get("json") is not None and not primary_is_openapi:
            settings: dict[str, Any] = {
                "url": cleaned,
                "event_type": f"custom.{host_slug}.snapshot",
                "poll_interval_seconds": 300,
            }
            if token.strip():
                settings["auth_header"] = auth_header.strip() or "Authorization"
                settings["token"] = token.strip()
            suggestions.append(
                {
                    "plugin_id": "http_json",
                    "kind": "target",
                    "type": "http_json.endpoint",
                    "label": f"Custom HTTP JSON Source ({parsed.hostname})",
                    "confidence": "high" if not suggestions else "medium",
                    "reason": (
                        f"Endpoint returned valid JSON with {len(json_fields)} discovered fields."
                    ),
                    "suggested_id": f"api_{host_slug}",
                    "suggested_settings": settings,
                }
            )
        elif openapi is not None:
            get_ep = next((e for e in openapi["endpoints"] if e["method"] == "GET"), None)
            ep_url = (origin + get_ep["path"]) if get_ep else cleaned
            suggestions.append(
                {
                    "plugin_id": "http_json",
                    "kind": "target",
                    "type": "http_json.endpoint",
                    "label": f"OpenAPI JSON Source ({openapi.get('title') or parsed.hostname})",
                    "confidence": "medium",
                    "reason": (
                        f"Discovered OpenAPI spec with {openapi['endpoint_count']} endpoints."
                    ),
                    "suggested_id": f"api_{host_slug}",
                    "suggested_settings": {
                        "url": ep_url,
                        "event_type": f"custom.{host_slug}.snapshot",
                        "poll_interval_seconds": 300,
                    },
                }
            )

        if primary["status"] in (405, 400) or "webhook" in cleaned.lower():
            suggestions.append(
                {
                    "plugin_id": "generic_webhook",
                    "kind": "destination",
                    "type": "webhook.generic",
                    "label": f"Generic JSON Webhook ({parsed.hostname})",
                    "confidence": "medium",
                    "reason": "URL looks like a POST webhook receiver.",
                    "suggested_id": f"hook_{host_slug}",
                    "suggested_settings": {"webhook_url": cleaned},
                }
            )

        return {
            "url": cleaned,
            "origin": origin,
            "host": parsed.hostname or "",
            "reachable": primary["reachable"],
            "ok": primary["ok"],
            "status": primary["status"],
            "content_type": primary["content_type"],
            "auth_required": auth_required,
            "rate_limits": primary.get("rate_limits", {}),
            "error": primary.get("error"),
            "openapi": openapi,
            "discovered_endpoints": discovered,
            "json_fields": json_fields,
            "sample_payload": sample_payload,
            "suggestions": suggestions,
        }
    finally:
        if owns_session:
            await session.close()
