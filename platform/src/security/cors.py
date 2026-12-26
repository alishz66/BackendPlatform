"""Single-owner outer ASGI CORS middleware (ADR-03)."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Sequence
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from platform_core.context import DEFAULT_REQUEST_ID_HEADER, get_request_id
from platform_core.schemas import Error

logger = logging.getLogger("security.cors")

DEFAULT_ALLOW_METHODS: tuple[str, ...] = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
DEFAULT_ALLOW_HEADERS: tuple[str, ...] = (
    "Authorization",
    "Content-Type",
    "X-CSRF-Token",
    "X-Request-ID",
    "Idempotency-Key",
    "If-Match",
    "If-None-Match",
    "Range",
)
DEFAULT_EXPOSE_HEADERS: tuple[str, ...] = ("ETag", "Retry-After", "X-Request-ID", "Location")
DEFAULT_MAX_AGE = 600
_REQUIRED_VARY_HEADERS: tuple[str, ...] = (
    "Origin",
    "Access-Control-Request-Method",
    "Access-Control-Request-Headers",
)
_CTRL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")


def normalize_exact_origin(origin: str) -> str | None:
    """Validate and normalize a strict RFC 6454 origin (no *, null, path, query, or userinfo)."""
    if not origin or _CTRL_OR_WS_RE.search(origin):
        return None
    lowered = origin.lower()
    if lowered in {"null", "*"} or "*" in lowered:
        return None
    try:
        parts = urlsplit(origin)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in {"http", "https"}:
        return None
    if not parts.hostname or parts.username is not None or parts.password is not None:
        return None
    if parts.path or parts.query or parts.fragment:
        return None
    scheme = parts.scheme.lower()
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    if port is not None:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def _build_allowlist(origins: Iterable[str]) -> frozenset[str]:
    allowed: set[str] = set()
    for raw in origins:
        normalized = normalize_exact_origin(raw.strip())
        if normalized is not None:
            allowed.add(normalized)
    return frozenset(allowed)


def is_origin_allowed(origin: str | None, allowlist: frozenset[str]) -> bool:
    """Check strict exact-match origin membership; rejects wildcards, null, and spoofing."""
    if not origin or not allowlist:
        return False
    normalized = normalize_exact_origin(origin)
    if normalized is None:
        return False
    return normalized in allowlist


def merge_vary_header(existing: str | None, additions: Sequence[str]) -> str:
    """Append Vary tokens without dropping existing values or introducing duplicates."""
    tokens: list[str] = []
    seen: set[str] = set()
    if existing:
        for item in existing.split(","):
            cleaned = item.strip()
            lowered = cleaned.lower()
            if cleaned and lowered not in seen:
                tokens.append(cleaned)
                seen.add(lowered)
    for item in additions:
        cleaned = item.strip()
        lowered = cleaned.lower()
        if cleaned and lowered not in seen:
            tokens.append(cleaned)
            seen.add(lowered)
    return ", ".join(tokens)


def _strip_host_port(host_header: str) -> str:
    raw = host_header.strip().lower()
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end] if end != -1 else raw
    if ":" in raw:
        return raw.rsplit(":", 1)[0]
    return raw


def _is_private_response(path: str, req_headers: Headers, status_code: int) -> bool:
    if status_code >= 400:
        return True
    if req_headers.get("authorization") or req_headers.get("cookie"):
        return True
    if req_headers.get("x-csrf-token"):
        return True
    private_prefixes = (
        "/api/v1/admin",
        "/admin",
        "/api/v1/auth",
        "/api/v1/me",
    )
    return any(path == p or path.startswith(f"{p}/") for p in private_prefixes)


def _strip_cors_headers(raw_headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    return [
        (k, v)
        for k, v in raw_headers
        if not k.lower().startswith(b"access-control-")
    ]


class CORSMiddleware:
    """Outer ASGI middleware guaranteeing single-owner exact CORS across all responses."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        web_origins: Iterable[str] = (),
        admin_origins: Iterable[str] = (),
        ws_allowed_origins: Iterable[str] = (),
        admin_hosts: Iterable[str] = (),
        allow_credentials: bool = True,
        allow_methods: Sequence[str] = DEFAULT_ALLOW_METHODS,
        allow_headers: Sequence[str] = DEFAULT_ALLOW_HEADERS,
        expose_headers: Sequence[str] = DEFAULT_EXPOSE_HEADERS,
        max_age: int = DEFAULT_MAX_AGE,
    ) -> None:
        self.app = app
        self.web_origins = _build_allowlist(web_origins)
        self.admin_origins = _build_allowlist(admin_origins)
        self.ws_allowed_origins = _build_allowlist(ws_allowed_origins)
        self.admin_hosts = frozenset(h.strip().lower() for h in admin_hosts if h.strip())
        self.allow_credentials = allow_credentials
        self.allow_methods = tuple(m.upper() for m in allow_methods)
        self._allow_methods_header = ", ".join(self.allow_methods)
        self._allow_headers_header = ", ".join(allow_headers)
        self._expose_headers_header = ", ".join(expose_headers)
        self._max_age_header = str(max_age)

    def select_allowlist(self, scope: Scope, req_headers: Headers) -> frozenset[str]:
        """Select exact origin allowlist by host/path prefix with strict admin isolation."""
        path = str(scope.get("path", ""))
        host = _strip_host_port(req_headers.get("host", ""))
        is_admin_path = (
            path == "/api/v1/admin"
            or path.startswith("/api/v1/admin/")
            or path == "/admin"
            or path.startswith("/admin/")
        )
        is_admin_host = host in self.admin_hosts or host.startswith("admin.")
        if is_admin_path or is_admin_host:
            return self.admin_origins
        if scope.get("type") == "websocket" or path.endswith("/realtime/ws"):
            return self.ws_allowed_origins
        return self.web_origins

    def _apply_cors_headers(
        self,
        headers: MutableHeaders,
        *,
        allowed_origin: str | None,
        is_preflight: bool,
        include_full_vary: bool,
    ) -> None:
        vary_additions = _REQUIRED_VARY_HEADERS if include_full_vary else ("Origin",)
        headers["Vary"] = merge_vary_header(headers.get("Vary"), vary_additions)
        if allowed_origin is not None:
            headers["Access-Control-Allow-Origin"] = allowed_origin
            if self.allow_credentials:
                headers["Access-Control-Allow-Credentials"] = "true"
            if self._expose_headers_header:
                headers["Access-Control-Expose-Headers"] = self._expose_headers_header
            if is_preflight:
                headers["Access-Control-Allow-Methods"] = self._allow_methods_header
                headers["Access-Control-Allow-Headers"] = self._allow_headers_header
                headers["Access-Control-Max-Age"] = self._max_age_header

    def _error_response(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        request_id: str,
        allowed_origin: str | None,
        include_full_vary: bool,
    ) -> JSONResponse:
        resp = JSONResponse(
            status_code=status_code,
            content=Error(
                code=code,
                message=message,
                request_id=request_id,
            ).model_dump(exclude_none=True),
            headers={
                DEFAULT_REQUEST_ID_HEADER: request_id,
                "Cache-Control": "no-store",
            },
        )
        self._apply_cors_headers(
            resp.headers,
            allowed_origin=allowed_origin,
            is_preflight=False,
            include_full_vary=include_full_vary,
        )
        return resp

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        req_headers = Headers(scope=scope)
        origin = req_headers.get("origin")
        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", ""))
        req_id = get_request_id()
        allowlist = self.select_allowlist(scope, req_headers)
        origin_present = origin is not None
        allowed_origin = (
            normalize_exact_origin(origin)
            if origin is not None and is_origin_allowed(origin, allowlist)
            else None
        )

        # Preflight OPTIONS must run BEFORE authentication, host, and body checks.
        acrm = req_headers.get("access-control-request-method")
        if method == "OPTIONS" and origin_present and acrm is not None:
            if allowed_origin is None:
                resp = self._error_response(
                    status_code=403,
                    code="CORS_ORIGIN_FORBIDDEN",
                    message="Origin is not permitted.",
                    request_id=req_id,
                    allowed_origin=None,
                    include_full_vary=True,
                )
                await resp(scope, receive, send)
                return
            if acrm.strip().upper() not in self.allow_methods:
                resp = self._error_response(
                    status_code=405,
                    code="METHOD_NOT_ALLOWED",
                    message="Requested method is not permitted.",
                    request_id=req_id,
                    allowed_origin=None,
                    include_full_vary=True,
                )
                await resp(scope, receive, send)
                return
            preflight = Response(
                status_code=204,
                headers={
                    DEFAULT_REQUEST_ID_HEADER: req_id,
                    "Cache-Control": "no-store",
                },
            )
            self._apply_cors_headers(
                preflight.headers,
                allowed_origin=allowed_origin,
                is_preflight=True,
                include_full_vary=True,
            )
            await preflight(scope, receive, send)
            return

        # Reject explicitly disallowed Origin headers before downstream execution.
        if origin_present and allowed_origin is None:
            resp = self._error_response(
                status_code=403,
                code="CORS_ORIGIN_FORBIDDEN",
                message="Origin is not permitted.",
                request_id=req_id,
                allowed_origin=None,
                include_full_vary=True,
            )
            await resp(scope, receive, send)
            return

        response_started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                raw_headers = _strip_cors_headers(list(message.get("headers", [])))
                message = {**message, "headers": raw_headers}
                headers = MutableHeaders(scope=message)
                status_code = int(message.get("status", 500))
                self._apply_cors_headers(
                    headers,
                    allowed_origin=allowed_origin,
                    is_preflight=False,
                    include_full_vary=origin_present,
                )
                headers.setdefault(DEFAULT_REQUEST_ID_HEADER, req_id)
                if _is_private_response(path, req_headers, status_code):
                    headers["Cache-Control"] = "no-store"
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            if response_started:
                raise
            logger.error(
                "unhandled_cors_boundary_exception",
                extra={"exception_type": type(exc).__name__, "request_id": req_id},
            )
            fallback = self._error_response(
                status_code=500,
                code="INTERNAL_ERROR",
                message="An internal error occurred.",
                request_id=req_id,
                allowed_origin=allowed_origin,
                include_full_vary=origin_present,
            )
            await fallback(scope, receive, send)
