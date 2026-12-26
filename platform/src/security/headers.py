"""Security headers, TrustedHost/proxy IP extraction, and MAX_BODY_BYTES ASGI guards."""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable
from urllib.parse import unquote

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from platform_core.context import DEFAULT_REQUEST_ID_HEADER, get_request_id
from platform_core.schemas import Error

DEFAULT_MAX_BODY_BYTES = 1_048_576  # 1 MiB
DEFAULT_UPLOAD_EXEMPT_PREFIXES: tuple[str, ...] = ("/api/v1/files/local-upload/",)
DEFAULT_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
HSTS_VALUE = "max-age=31536000; includeSubDomains"

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def _parse_ip(raw: str) -> IPAddress | None:
    try:
        parsed = ipaddress.ip_address(raw.strip())
    except ValueError:
        return None
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return parsed.ipv4_mapped
    return parsed


def _parse_trusted_networks(entries: Iterable[str]) -> tuple[IPNetwork, ...]:
    networks: list[IPNetwork] = []
    for raw in entries:
        cleaned = raw.strip()
        if not cleaned:
            continue
        networks.append(ipaddress.ip_network(cleaned, strict=False))
    return tuple(networks)


def _is_trusted_ip(ip_addr: IPAddress | None, networks: tuple[IPNetwork, ...]) -> bool:
    if ip_addr is None or not networks:
        return False
    return any(ip_addr in net for net in networks)


def _extract_host_without_port(host_header: str) -> str | None:
    raw = host_header.strip()
    if not raw or any(ch.isspace() for ch in raw) or "/" in raw or "\\" in raw:
        return None
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return None
        host = raw[1:end].lower()
        rest = raw[end + 1 :]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return None
        return host or None
    if raw.count(":") > 1:
        return None
    if ":" in raw:
        host, port = raw.rsplit(":", 1)
        if not port.isdigit():
            return None
        return host.lower() or None
    return raw.lower()


def extract_client_ip(
    headers: Headers,
    peer_host: str | None,
    trusted_networks: tuple[IPNetwork, ...],
) -> str:
    """Resolve client IP trusting X-Forwarded-For ONLY when immediate peer is trusted."""
    peer_ip = _parse_ip(peer_host) if peer_host else None
    if not _is_trusted_ip(peer_ip, trusted_networks):
        return str(peer_ip) if peer_ip is not None else (peer_host or "unknown")

    xff = headers.get("x-forwarded-for")
    if not xff:
        return str(peer_ip)

    hops = [part.strip() for part in xff.split(",") if part.strip()]
    for raw_hop in reversed(hops):
        hop_ip = _parse_ip(raw_hop)
        if hop_ip is None:
            return str(peer_ip)
        if not _is_trusted_ip(hop_ip, trusted_networks):
            return str(hop_ip)
    return str(peer_ip)


def is_https_request(scope: Scope, trusted_networks: tuple[IPNetwork, ...]) -> bool:
    """Return True if request scheme is HTTPS or forwarded HTTPS from a trusted proxy."""
    if str(scope.get("scheme", "")).lower() == "https":
        return True
    client = scope.get("client")
    peer_host = client[0] if isinstance(client, (tuple, list)) and client else None
    peer_ip = _parse_ip(str(peer_host)) if peer_host else None
    if not _is_trusted_ip(peer_ip, trusted_networks):
        return False
    headers = Headers(scope=scope)
    proto = headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return proto == "https"


def _is_upload_exempt(path: str, prefixes: tuple[str, ...]) -> bool:
    decoded = unquote(path)
    if ".." in path or ".." in decoded or "\\" in path or "\\" in decoded:
        return False
    return any(path.startswith(prefix) for prefix in prefixes)


def _json_error(status_code: int, code: str, message: str) -> JSONResponse:
    req_id = get_request_id()
    return JSONResponse(
        status_code=status_code,
        content=Error(code=code, message=message, request_id=req_id).model_dump(exclude_none=True),
        headers={
            DEFAULT_REQUEST_ID_HEADER: req_id,
            "Cache-Control": "no-store",
        },
    )


class SecurityHeadersMiddleware:
    """Apply baseline hardening response headers and conditional production HSTS."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        is_production: bool = False,
        trusted_proxy_ips: Iterable[str] = (),
        csp: str = DEFAULT_CSP,
    ) -> None:
        self.app = app
        self.is_production = is_production
        self.trusted_networks = _parse_trusted_networks(trusted_proxy_ips)
        self.csp = csp

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        use_hsts = self.is_production and is_https_request(scope, self.trusted_networks)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "no-referrer"
                # Preserve stricter route-level policies such as `CSP: sandbox` on inline files.
                headers.setdefault("Content-Security-Policy", self.csp)
                if use_hsts:
                    headers["Strict-Transport-Security"] = HSTS_VALUE
            await send(message)

        await self.app(scope, receive, send_wrapper)


class MaxBodyBytesMiddleware:
    """Enforce a hard request body limit while exempting dedicated local upload routes."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        exempt_prefixes: tuple[str, ...] = DEFAULT_UPLOAD_EXEMPT_PREFIXES,
    ) -> None:
        if max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be > 0.")
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.exempt_prefixes = exempt_prefixes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        if _is_upload_exempt(path, self.exempt_prefixes):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        content_length_raw = headers.get("content-length")
        if content_length_raw is not None:
            try:
                content_length = int(content_length_raw.strip())
            except ValueError:
                resp = _json_error(400, "BAD_REQUEST", "Invalid Content-Length header.")
                await resp(scope, receive, send)
                return
            if content_length < 0:
                resp = _json_error(400, "BAD_REQUEST", "Invalid Content-Length header.")
                await resp(scope, receive, send)
                return
            if content_length > self.max_body_bytes:
                resp = _json_error(
                    413,
                    "PAYLOAD_TOO_LARGE",
                    "Request body exceeds maximum allowed size.",
                )
                await resp(scope, receive, send)
                return

        # Buffer up to max_body_bytes + 1 to defend against missing/spoofed Content-Length.
        chunks: list[bytes] = []
        total_bytes = 0
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body_part = bytes(message.get("body", b""))
            total_bytes += len(body_part)
            if total_bytes > self.max_body_bytes:
                resp = _json_error(
                    413,
                    "PAYLOAD_TOO_LARGE",
                    "Request body exceeds maximum allowed size.",
                )
                await resp(scope, receive, send)
                return
            chunks.append(body_part)
            more_body = bool(message.get("more_body", False))

        buffered = b"".join(chunks)
        sent = False

        async def replay_receive() -> Message:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": buffered, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        await self.app(scope, replay_receive, send)


class TrustedHostAndProxyMiddleware:
    """Validate Host against exact allowlist and resolve proxy-safe client IP."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_hosts: Iterable[str] = (),
        trusted_proxy_ips: Iterable[str] = (),
    ) -> None:
        self.app = app
        self.allowed_hosts = frozenset(h.strip().lower() for h in allowed_hosts if h.strip())
        self.trusted_networks = _parse_trusted_networks(trusted_proxy_ips)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        host_header = headers.get("host", "")
        parsed_host = _extract_host_without_port(host_header)
        if parsed_host is None:
            resp = _json_error(400, "INVALID_HOST", "Invalid Host header.")
            await resp(scope, receive, send)
            return

        if self.allowed_hosts and parsed_host not in self.allowed_hosts:
            resp = _json_error(400, "INVALID_HOST", "Host header is not allowed.")
            await resp(scope, receive, send)
            return

        client = scope.get("client")
        peer_host = str(client[0]) if isinstance(client, (tuple, list)) and client else None
        state = scope.setdefault("state", {})
        state["client_ip"] = extract_client_ip(headers, peer_host, self.trusted_networks)
        await self.app(scope, receive, send)
