"""Authentication helpers for the HTTP control and ingest interfaces."""

from __future__ import annotations

import hmac

from aiohttp import web


def extract_bearer_token(request: web.Request) -> str:
    """Extract a token from Authorization: Bearer <tok> or X-EDBridge-Token."""
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("X-EDBridge-Token", "").strip()


def check_control_auth(request: web.Request, expected_token: str) -> bool:
    """Return True if control auth is disabled (empty token) or token matches."""
    if not expected_token:
        return True
    provided = extract_bearer_token(request)
    if not provided:
        return False
    return hmac.compare_digest(expected_token, provided)
