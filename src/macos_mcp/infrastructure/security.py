"""SSRF protection and IP allowlist utilities for outbound HTTP requests."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

from starlette.datastructures import Headers
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from macos_mcp.infrastructure.auth import is_loopback_host


def _is_private_target(ip: ipaddress._BaseAddress) -> bool:
    return any((
        ip.is_private,
        ip.is_loopback,
        ip.is_link_local,
        ip.is_multicast,
        ip.is_reserved,
        ip.is_unspecified,
    ))


def validate_url(url: str, *, allow_private: bool = False) -> None:
    """Raise ValueError if the URL is unsafe to fetch (SSRF protection).

    Blocks non-http/https schemes, credential-embedded URLs, and hostnames
    that resolve to private, loopback, link-local, multicast, reserved, or
    unspecified addresses. Pass allow_private=True to skip the address check.
    """
    try:
        parsed = urlparse(url)
    except Exception as exc:
        raise ValueError(f"Invalid URL: {url}") from exc

    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"URL scheme '{parsed.scheme}' is not allowed; use http or https.")

    if not parsed.hostname:
        raise ValueError(f"URL has no hostname: {url}")

    if parsed.username or parsed.password:
        raise ValueError("URLs with embedded credentials are not allowed.")

    if allow_private:
        return

    try:
        addresses = {
            info[4][0]
            for info in socket.getaddrinfo(parsed.hostname, parsed.port, type=socket.SOCK_STREAM)
        }
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve hostname '{parsed.hostname}': {exc}") from exc

    for raw_addr in addresses:
        try:
            ip = ipaddress.ip_address(raw_addr)
        except ValueError:
            raise ValueError(f"Could not validate resolved address: {raw_addr}")
        if _is_private_target(ip):
            raise ValueError(
                f"Private, loopback, link-local, multicast, and reserved addresses are blocked: {ip}"
            )


def parse_ip_allowlist(raw_entries: list[str]) -> list[ipaddress._BaseNetwork]:
    """Parse a list of IP addresses and CIDR ranges into network objects.

    Accepts individual IPs (e.g. '192.168.1.5') and CIDR ranges
    (e.g. '10.0.0.0/8', '2001:db8::/32'). Raises ValueError on invalid entries.
    """
    parsed: list[ipaddress._BaseNetwork] = []
    errors: list[str] = []

    for entry in raw_entries:
        value = entry.strip()
        if not value:
            continue
        try:
            if "/" in value:
                parsed.append(ipaddress.ip_network(value, strict=False))
            else:
                ip = ipaddress.ip_address(value)
                suffix = "/32" if ip.version == 4 else "/128"
                parsed.append(ipaddress.ip_network(f"{ip}{suffix}", strict=False))
        except ValueError as exc:
            errors.append(f"{entry!r}: {exc}")

    if errors:
        raise ValueError("Invalid IP allowlist entries: " + "; ".join(errors))

    return parsed


class IPAllowlistMiddleware(BaseHTTPMiddleware):
    """Restrict inbound connections to a configured set of IP networks (CIDR supported)."""

    def __init__(self, app: ASGIApp, *, allowlist: list[ipaddress._BaseNetwork]) -> None:
        super().__init__(app)
        self.allowlist = allowlist

    async def dispatch(self, request, call_next):
        if request.url.path == "/health":
            return await call_next(request)

        client = request.client
        if client is None:
            return JSONResponse({"error": "Forbidden: missing client address"}, status_code=403)

        try:
            client_ip = ipaddress.ip_address(client.host)
        except ValueError:
            return JSONResponse(
                {"error": f"Forbidden: invalid client address '{client.host}'"}, status_code=403
            )

        if not any(client_ip in net for net in self.allowlist):
            return JSONResponse(
                {"error": f"Forbidden: {client_ip} is not in the IP allowlist"}, status_code=403
            )

        return await call_next(request)


# Origins a browser sends from a page served by this machine. Used both to let
# such pages through the origin guard and as the only CORS-permitted origins.
LOOPBACK_ORIGIN_REGEX = r"^https?://(localhost|127(\.\d{1,3}){3}|\[::1\])(:\d+)?$"


class LocalOriginGuardMiddleware:
    """Turn away browser requests from pages that are not on this machine.

    A server on a loopback address with no auth key is still reachable by any
    web page the user opens: the page can POST to http://127.0.0.1:<port>/mcp,
    and the Shell tool then runs as the user. MCP clients are not browsers and
    send no Origin header, whereas a browser always does and a page cannot
    forge it, so a foreign Origin is refused.

    On a loopback bind the Host header must also name a loopback address.
    Otherwise a page can rebind its own domain name to 127.0.0.1 and become
    same-origin with the server, which no Origin check would catch.
    """

    def __init__(self, app: ASGIApp, *, host: str) -> None:
        self.app = app
        self.check_host = is_loopback_host(host)
        # An origin naming the interface the server was told to bind is the
        # server's own; a wildcard bind has no single name to allow.
        specific = host.lower() not in ("", "0.0.0.0", "::")
        self.own_host = host.lower() if specific and not self.check_host else None

    @staticmethod
    def _hostname(value: str, *, origin: bool) -> str | None:
        try:
            return urlparse(value if origin else f"//{value}").hostname
        except ValueError:
            return None

    def _origin_allowed(self, origin: str) -> bool:
        name = self._hostname(origin, origin=True)
        return bool(name) and (is_loopback_host(name) or name == self.own_host)

    def _host_allowed(self, host: str) -> bool:
        name = self._hostname(host, origin=False)
        return bool(name) and is_loopback_host(name)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            origin = headers.get("origin")
            host = headers.get("host")
            if origin is not None and not self._origin_allowed(origin):
                reason = f"origin '{origin}' is not allowed"
            elif self.check_host and host is not None and not self._host_allowed(host):
                reason = f"host '{host}' is not allowed"
            else:
                reason = None
            if reason:
                response = JSONResponse({"error": f"Forbidden: {reason}"}, status_code=403)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
