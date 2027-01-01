"""Outbound network security & SSRF guardrails for distributed operators and plugins."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import socket
from collections.abc import AsyncIterator, Iterable
from typing import Any
from urllib.parse import urljoin, urlparse

import aiohttp

from edbridge.core.config import OutboundNetworkPolicy

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_IPV4_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
_IPV4_COMPAT_IPV6 = ipaddress.ip_network("::/96")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SENSITIVE_REDIRECT_HEADERS = frozenset(
    {
        "authorization",
        "cookie",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "x-auth-token",
        "x-goog-api-key",
        "x-goog-user-project",
        "x-gotify-key",
        "openai-organization",
        "rcc-key",
    }
)
_SENSITIVE_REDIRECT_PREFIXES = ("webhook-", "x-edbridge-")


class NetworkPolicyError(ValueError):
    """Raised when an outbound URL violates the configured SSRF/network policy."""


def _unwrap_ip(ip: IPAddress) -> IPAddress:
    """Unwrap IPv4-mapped IPv6 addresses (e.g. ::ffff:169.254.169.254) to IPv4."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _embedded_ipv4_addresses(ip: IPAddress) -> list[ipaddress.IPv4Address]:
    """Extract embedded IPv4 addresses from IPv6 transition/translation formats."""
    if not isinstance(ip, ipaddress.IPv6Address):
        return []
    out: list[ipaddress.IPv4Address] = []
    if ip.ipv4_mapped is not None:
        out.append(ip.ipv4_mapped)
    if ip.sixtofour is not None:
        out.append(ip.sixtofour)
    if ip.teredo is not None:
        out.extend(ip.teredo)
    if ip in _NAT64_WELL_KNOWN or ip in _NAT64_LOCAL or ip in _IPV4_TRANSLATED:
        out.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    if ip in _IPV4_COMPAT_IPV6 and int(ip) > 1:
        out.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return out


def _parse_ip_or_none(value: str) -> IPAddress | None:
    try:
        return _unwrap_ip(ipaddress.ip_address(value.strip("[]")))
    except ValueError:
        return None


def _split_host_and_cidr_rules(
    entries: Iterable[str],
) -> tuple[list[str], list[IPNetwork]]:
    hosts: list[str] = []
    nets: list[IPNetwork] = []
    for raw in entries:
        item = raw.strip().lower()
        if not item:
            continue
        try:
            net = ipaddress.ip_network(item, strict=False)
            nets.append(net)
            # Also add unwrapped IPv4 host/network for IPv4-mapped IPv6 CIDRs (::ffff:a.b.c.d/...)
            if (
                isinstance(net, ipaddress.IPv6Network)
                and net.network_address.ipv4_mapped is not None
                and net.prefixlen >= 96
            ):
                v4_prefix = net.prefixlen - 96
                nets.append(
                    ipaddress.ip_network(
                        f"{net.network_address.ipv4_mapped}/{v4_prefix}", strict=False
                    )
                )
            continue
        except ValueError:
            pass
        hosts.append(item)
    return hosts, nets


def _host_matches(host: str, patterns: Iterable[str]) -> bool:
    h = host.strip().lower().rstrip(".")
    for pat in patterns:
        p = pat.strip().lower().rstrip(".")
        if not p:
            continue
        if p.startswith("*."):
            suffix = p[1:]  # ".example.com"
            if h.endswith(suffix) and len(h) > len(suffix):
                return True
        elif h == p:
            return True
    return False


def _ip_in_networks(ip: IPAddress, nets: Iterable[IPNetwork]) -> bool:
    return any(ip.version == net.version and ip in net for net in nets)


def _check_single_ip_against_policy(
    ip: IPAddress,
    policy: OutboundNetworkPolicy,
    *,
    allow_private: bool,
    host_explicitly_allowed: bool,
    blocked_nets: list[IPNetwork],
    allowed_nets: list[IPNetwork],
) -> str | None:
    if _ip_in_networks(ip, blocked_nets):
        return f"IP '{ip}' is explicitly blocked by outbound network policy"

    ip_explicitly_allowed = _ip_in_networks(ip, allowed_nets)
    explicitly_allowed = host_explicitly_allowed or ip_explicitly_allowed

    if ip.is_unspecified:
        return f"Unspecified IP '{ip}' is not permitted for outbound requests"
    if ip.is_multicast:
        return f"Multicast IP '{ip}' is not permitted for outbound requests"

    # Hostname/wildcard allowlists must never bypass cloud-metadata/link-local protection;
    # require an explicit IP or CIDR allowlist entry to reach link-local addresses.
    if policy.block_link_local and ip.is_link_local and not ip_explicitly_allowed:
        return (
            f"Link-local / cloud metadata IP '{ip}' is blocked by outbound network policy "
            "(add an explicit IP/CIDR entry to app.network.allowed_hosts to override)"
        )

    if not allow_private and not explicitly_allowed:
        if ip.is_loopback:
            return (
                f"Loopback IP '{ip}' is blocked in remote mode "
                "(allowlist in app.network.allowed_hosts or set allow_private_networks: true)"
            )
        if (
            ip.is_private
            or ip.is_reserved
            or (isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET)
        ):
            return (
                f"Private/internal IP '{ip}' is blocked by outbound network policy "
                "(allowlist in app.network.allowed_hosts or set allow_private_networks: true)"
            )
    return None


def check_ip_against_policy(
    ip: IPAddress,
    policy: OutboundNetworkPolicy,
    *,
    allow_private: bool,
    host_explicitly_allowed: bool = False,
) -> str | None:
    """Return a denial reason if ``ip`` (or any embedded transition IPv4) is blocked."""
    _, blocked_nets = _split_host_and_cidr_rules(policy.blocked_hosts)
    _, allowed_nets = _split_host_and_cidr_rules(policy.allowed_hosts)
    candidates: list[IPAddress] = [_unwrap_ip(ip), *_embedded_ipv4_addresses(ip)]
    for candidate in candidates:
        reason = _check_single_ip_against_policy(
            candidate,
            policy,
            allow_private=allow_private,
            host_explicitly_allowed=host_explicitly_allowed,
            blocked_nets=blocked_nets,
            allowed_nets=allowed_nets,
        )
        if reason:
            return reason
    return None


async def validate_outbound_url(
    url: str,
    policy: OutboundNetworkPolicy | None = None,
    *,
    resolve_dns: bool = True,
) -> str:
    """Validate an outbound URL (scheme, host, optional HTTPS, and DNS-resolved IPs)."""
    eff = policy or OutboundNetworkPolicy(allow_private_networks=True)
    allow_private = True if eff.allow_private_networks is None else bool(eff.allow_private_networks)

    cleaned = url.strip()
    if not cleaned:
        raise NetworkPolicyError("Outbound URL is empty")

    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    allowed_schemes = {s.lower() for s in eff.allowed_schemes}
    if scheme not in allowed_schemes:
        raise NetworkPolicyError(
            f"URL scheme '{scheme or '<none>'}' is not allowed "
            f"(permitted: {sorted(allowed_schemes)})"
        )

    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise NetworkPolicyError("Outbound URL is missing a valid hostname")

    blocked_host_pats, _ = _split_host_and_cidr_rules(eff.blocked_hosts)
    if _host_matches(host, blocked_host_pats):
        raise NetworkPolicyError(f"Host '{host}' is explicitly blocked by outbound network policy")

    allowed_host_pats, _ = _split_host_and_cidr_rules(eff.allowed_hosts)
    host_allowed = _host_matches(host, allowed_host_pats)

    if eff.require_https_for_remote and scheme != "https":
        literal_ip = _parse_ip_or_none(host)
        is_local_host = host == "localhost" or (literal_ip is not None and literal_ip.is_loopback)
        if not is_local_host:
            raise NetworkPolicyError(
                f"HTTPS is required for remote outbound URL '{host}' "
                "(app.network.require_https_for_remote is enabled)"
            )

    literal_ip = _parse_ip_or_none(host)
    if literal_ip is not None:
        reason = check_ip_against_policy(
            literal_ip,
            eff,
            allow_private=allow_private,
            host_explicitly_allowed=host_allowed,
        )
        if reason:
            raise NetworkPolicyError(reason)
        return cleaned

    # Hostname checks: block localhost aliases when private networks are disallowed
    if host in ("localhost", "localhost.localdomain") and not allow_private and not host_allowed:
        raise NetworkPolicyError(
            f"Loopback host '{host}' is blocked in remote mode "
            "(allowlist in app.network.allowed_hosts or set allow_private_networks: true)"
        )

    if not resolve_dns:
        return cleaned

    port = parsed.port or (443 if scheme == "https" else 80)
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise NetworkPolicyError(f"Outbound host '{host}' failed DNS resolution: {exc}") from exc

    seen_ips: set[IPAddress] = set()
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip_str = sockaddr[0]
        ip_obj = _parse_ip_or_none(ip_str)
        if ip_obj is not None:
            seen_ips.add(ip_obj)

    if not seen_ips:
        raise NetworkPolicyError(f"Outbound host '{host}' returned no valid IP addresses")

    for ip_obj in seen_ips:
        reason = check_ip_against_policy(
            ip_obj,
            eff,
            allow_private=allow_private,
            host_explicitly_allowed=host_allowed,
        )
        if reason:
            raise NetworkPolicyError(f"Host '{host}' resolved to blocked address: {reason}")

    return cleaned


class PolicyEnforcingResolver(aiohttp.abc.AbstractResolver):
    """aiohttp DNS resolver that validates every resolved IP against ``OutboundNetworkPolicy``
    at connect time, eliminating DNS-rebinding TOCTOU windows while preserving Host & TLS SNI."""

    def __init__(self, policy: OutboundNetworkPolicy | None = None) -> None:
        self._policy = policy or OutboundNetworkPolicy(allow_private_networks=True)

    async def resolve(
        self, host: str, port: int = 0, family: int = socket.AF_UNSPEC
    ) -> list[dict[str, Any]]:
        eff = self._policy
        allow_private = (
            True if eff.allow_private_networks is None else bool(eff.allow_private_networks)
        )
        clean_host = (host or "").strip().lower()
        if not clean_host:
            raise NetworkPolicyError("Outbound host is empty")

        blocked_host_pats, _ = _split_host_and_cidr_rules(eff.blocked_hosts)
        if _host_matches(clean_host, blocked_host_pats):
            raise NetworkPolicyError(
                f"Host '{clean_host}' is explicitly blocked by outbound network policy"
            )
        allowed_host_pats, _ = _split_host_and_cidr_rules(eff.allowed_hosts)
        host_allowed = _host_matches(clean_host, allowed_host_pats)

        if (
            clean_host in ("localhost", "localhost.localdomain")
            and not allow_private
            and not host_allowed
        ):
            raise NetworkPolicyError(
                f"Loopback host '{clean_host}' is blocked in remote mode "
                "(allowlist in app.network.allowed_hosts or set allow_private_networks: true)"
            )

        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(
                clean_host, port, family=family, type=socket.SOCK_STREAM
            )
        except socket.gaierror as exc:
            raise NetworkPolicyError(
                f"Outbound host '{clean_host}' failed DNS resolution: {exc}"
            ) from exc

        results: list[dict[str, Any]] = []
        seen: set[tuple[int, str, int]] = set()
        for fam, _type, proto, _canon, sockaddr in infos:
            ip_str = str(sockaddr[0])
            ip_obj = _parse_ip_or_none(ip_str)
            if ip_obj is None:
                continue
            reason = check_ip_against_policy(
                ip_obj,
                eff,
                allow_private=allow_private,
                host_explicitly_allowed=host_allowed,
            )
            if reason:
                raise NetworkPolicyError(
                    f"Host '{clean_host}' resolved to blocked address: {reason}"
                )
            key = (fam, ip_str, port)
            if key in seen:
                continue
            seen.add(key)
            results.append(
                {
                    "hostname": host,
                    "host": ip_str,
                    "port": port,
                    "family": fam,
                    "proto": proto,
                    "flags": socket.AI_NUMERICHOST,
                }
            )
        if not results:
            raise NetworkPolicyError(
                f"Outbound host '{clean_host}' returned no valid IP addresses"
            )
        return results

    async def close(self) -> None:
        return None


def create_safe_connector(
    policy: OutboundNetworkPolicy | None = None, **kwargs: Any
) -> aiohttp.TCPConnector:
    """Create a ``TCPConnector`` backed by ``PolicyEnforcingResolver``."""
    return aiohttp.TCPConnector(resolver=PolicyEnforcingResolver(policy), **kwargs)


def create_safe_session(
    policy: OutboundNetworkPolicy | None = None, **kwargs: Any
) -> aiohttp.ClientSession:
    """Create an ``aiohttp.ClientSession`` with DNS-rebinding-safe SSRF enforcement."""
    connector = kwargs.pop("connector", None) or create_safe_connector(policy)
    return aiohttp.ClientSession(connector=connector, **kwargs)


@contextlib.asynccontextmanager
async def safe_request(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    *,
    policy: OutboundNetworkPolicy | None = None,
    max_redirects: int | None = None,
    **kwargs: Any,
) -> AsyncIterator[aiohttp.ClientResponse]:
    """Perform an aiohttp request with SSRF validation on the initial URL and every redirect hop."""
    eff = policy or OutboundNetworkPolicy(allow_private_networks=True)
    limit = eff.max_redirects if max_redirects is None else max(0, int(max_redirects))

    req_kwargs = dict(kwargs)
    follow = bool(req_kwargs.pop("allow_redirects", True))
    headers = dict(req_kwargs.get("headers") or {})
    if headers:
        req_kwargs["headers"] = headers

    # If caller supplied a real ClientSession whose connector does not enforce policy at DNS
    # resolution time, wrap with an ephemeral PolicyEnforcingResolver session so DNS rebinding
    # cannot bypass validate_outbound_url() between check and connect.
    ephemeral_session: aiohttp.ClientSession | None = None
    active_session = session
    needs_safe_wrapper = False
    if isinstance(session, aiohttp.ClientSession):
        conn = getattr(session, "connector", None)
        resolver = getattr(conn, "_resolver", None) if conn is not None else None
        if isinstance(conn, aiohttp.TCPConnector) and not isinstance(
            resolver, PolicyEnforcingResolver
        ):
            needs_safe_wrapper = True

    def _ensure_safe_session(target_url: str) -> None:
        nonlocal ephemeral_session, active_session
        if not needs_safe_wrapper or ephemeral_session is not None:
            return
        parsed_target = urlparse(target_url.strip())
        target_host = (parsed_target.hostname or "").strip().lower()
        if _parse_ip_or_none(target_host) is None:
            ephemeral_session = aiohttp.ClientSession(
                connector=create_safe_connector(eff),
                timeout=session.timeout,
                headers=session.headers,
                cookie_jar=session.cookie_jar,
            )
            active_session = ephemeral_session

    _ensure_safe_session(url)

    try:
        current_url = await validate_outbound_url(url, eff, resolve_dns=ephemeral_session is None)
        current_method = method.upper()
        hops = 0

        while True:
            resp = await active_session.request(
                current_method,
                current_url,
                allow_redirects=False,
                **req_kwargs,
            )
            if not follow or resp.status not in _REDIRECT_STATUSES:
                try:
                    yield resp
                finally:
                    resp.release()
                return

            location = resp.headers.get("Location")
            if not location:
                try:
                    yield resp
                finally:
                    resp.release()
                return

            resp.release()
            hops += 1
            if hops > limit:
                raise NetworkPolicyError(f"Exceeded maximum outbound redirects ({limit})")

            prev_origin = (
                urlparse(current_url).scheme.lower(),
                urlparse(current_url).netloc.lower(),
            )
            next_url = urljoin(current_url, location)
            _ensure_safe_session(next_url)
            next_url = await validate_outbound_url(
                next_url, eff, resolve_dns=ephemeral_session is None
            )
            next_origin = (urlparse(next_url).scheme.lower(), urlparse(next_url).netloc.lower())

            # Strip sensitive auth, query params, and HMAC headers on cross-origin redirect
            if prev_origin != next_origin:
                req_kwargs.pop("auth", None)
                req_kwargs.pop("params", None)
                if "headers" in req_kwargs:
                    req_kwargs["headers"] = {
                        k: v
                        for k, v in dict(req_kwargs["headers"]).items()
                        if k.lower() not in _SENSITIVE_REDIRECT_HEADERS
                        and not k.lower().startswith(_SENSITIVE_REDIRECT_PREFIXES)
                    }

            if resp.status == 303 or (resp.status in (301, 302) and current_method == "POST"):
                current_method = "GET"
                req_kwargs.pop("data", None)
                req_kwargs.pop("json", None)

            current_url = next_url
    finally:
        if ephemeral_session is not None:
            await ephemeral_session.close()
