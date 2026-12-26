"""Enforcement for all 7 OpenAPI x-access modes, AUTH_MODE, x-permission, and ownership."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

from fastapi import Depends, Request

from platform_core.errors import ForbiddenError, UnauthorizedError
from platform_core.schemas import AuthMode

AccessMode = Literal[
    "public",
    "user",
    "cookie",
    "read",
    "admin-session",
    "admin",
    "service",
]

ACCESS_MODES: frozenset[str] = frozenset(
    {"public", "user", "cookie", "read", "admin-session", "admin", "service"}
)

CLIENT_REFRESH_COOKIE_NAME = "__Host-rt"
ADMIN_REFRESH_COOKIE_NAME = "__Host-admin-rt"
CSRF_HEADER_NAME = "X-CSRF-Token"


class AccessPolicyError(ValueError):
    """Raised when route/policy declarations violate OpenAPI access invariants."""


@dataclass(frozen=True, slots=True)
class Principal:
    """Authenticated human user or admin session principal."""

    user_id: str
    session_id: str
    audience: str
    is_admin_session: bool = False
    permissions: frozenset[str] = field(default_factory=frozenset)
    roles: frozenset[str] = field(default_factory=frozenset)

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions


@dataclass(frozen=True, slots=True)
class ServicePrincipal:
    """Authenticated internal service-to-service principal."""

    service_id: str
    session_id: str
    audience: str
    permissions: frozenset[str] = field(default_factory=frozenset)

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions


@runtime_checkable
class AccessResolver(Protocol):
    """Port implemented by IdentityService to validate access tokens and cookie sessions."""

    async def authenticate_access_token(
        self,
        token: str,
        *,
        admin: bool = False,
    ) -> Principal: ...

    async def authenticate_service_token(
        self,
        token: str,
    ) -> ServicePrincipal: ...

    async def resolve_refresh_cookie_session(
        self,
        raw_token: str,
        *,
        admin: bool = False,
    ) -> str: ...

    def verify_csrf_for_session(self, session_id: str, csrf_token: str | None) -> None: ...


def extract_bearer_token(request: Request) -> str | None:
    """Extract an RFC 6750 Bearer token from the Authorization header."""
    auth_header = request.headers.get("Authorization")
    if not auth_header:
        return None
    parts = auth_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token if token else None


def _get_access_resolver(request: Request) -> AccessResolver:
    resolver = getattr(request.app.state, "access_resolver", None)
    if resolver is None:
        raise UnauthorizedError("Authentication service unavailable.", code="UNAUTHORIZED")
    return resolver


def _get_auth_mode(request: Request) -> AuthMode:
    settings = getattr(request.app.state, "settings", None)
    mode = getattr(settings, "auth_mode", "required")
    if mode in ("public", "optional", "required"):
        return mode  # type: ignore[return-value]
    return "required"


def validate_operation_permission_binding(
    *,
    operation_id: str,
    x_permission: str | None,
    x_access: AccessMode,
) -> str:
    """Guarantee strict OpenAPI invariant: `x-permission == operationId` for admin/service."""
    if x_access not in ACCESS_MODES:
        raise AccessPolicyError(f"Unknown x-access mode '{x_access}'.")
    if x_access in ("admin", "service"):
        if not x_permission or x_permission != operation_id:
            raise AccessPolicyError(
                f"Operation '{operation_id}' with x-access='{x_access}' "
                f"must declare x-permission == operation_id (got {x_permission!r})."
            )
        return x_permission
    return x_permission or operation_id


def require_owner_or_permission(
    principal: Principal,
    owner_user_id: str,
    *,
    override_permission: str | None = None,
) -> None:
    """Enforce resource ownership unless principal holds an explicit override permission."""
    if principal.user_id == owner_user_id:
        return
    if (
        override_permission
        and principal.is_admin_session
        and principal.has_permission(override_permission)
    ):
        return
    raise ForbiddenError("You do not have permission to access this resource.", code="FORBIDDEN")


def require_user(
    *,
    resolver: AccessResolver | None = None,
    respect_auth_mode: bool = False,
) -> Callable[[Request], Awaitable[Principal]]:
    """FastAPI dependency enforcing an authenticated client-audience Bearer JWT."""

    async def _dep(request: Request) -> Principal:
        token = extract_bearer_token(request)
        if token is None:
            if respect_auth_mode and _get_auth_mode(request) == "public":
                return Principal(user_id="anonymous", session_id="public", audience="public")
            raise UnauthorizedError("Missing bearer token.", code="UNAUTHORIZED")
        active_resolver = resolver or _get_access_resolver(request)
        principal = await active_resolver.authenticate_access_token(token, admin=False)
        if principal.is_admin_session:
            raise UnauthorizedError(
                "Admin token is not valid for user endpoints.", code="UNAUTHORIZED"
            )
        return principal

    return _dep


def require_optional_user(
    *,
    resolver: AccessResolver | None = None,
) -> Callable[[Request], Awaitable[Principal | None]]:
    """FastAPI dependency accepting anonymous callers under AUTH_MODE=optional/public."""

    async def _dep(request: Request) -> Principal | None:
        auth_mode = _get_auth_mode(request)
        token = extract_bearer_token(request)
        if token is None:
            if auth_mode in ("optional", "public"):
                return None
            raise UnauthorizedError("Missing bearer token.", code="UNAUTHORIZED")
        active_resolver = resolver or _get_access_resolver(request)
        principal = await active_resolver.authenticate_access_token(token, admin=False)
        if principal.is_admin_session:
            raise UnauthorizedError(
                "Admin token is not valid for user endpoints.", code="UNAUTHORIZED"
            )
        return principal

    return _dep


def require_admin_session(
    *,
    resolver: AccessResolver | None = None,
) -> Callable[[Request], Awaitable[Principal]]:
    """FastAPI dependency enforcing an admin-audience MFA-verified Bearer JWT."""

    async def _dep(request: Request) -> Principal:
        token = extract_bearer_token(request)
        if token is None:
            raise UnauthorizedError("Missing admin bearer token.", code="UNAUTHORIZED")
        active_resolver = resolver or _get_access_resolver(request)
        principal = await active_resolver.authenticate_access_token(token, admin=True)
        if not principal.is_admin_session:
            raise ForbiddenError("Admin session required.", code="FORBIDDEN")
        return principal

    return _dep


def require_permission(
    operation_id: str,
    *,
    x_permission: str | None = None,
    resolver: AccessResolver | None = None,
) -> Callable[[Request], Awaitable[Principal]]:
    """FastAPI dependency enforcing `x-access: admin` and `x-permission == operationId`."""
    expected_perm = validate_operation_permission_binding(
        operation_id=operation_id,
        x_permission=x_permission if x_permission is not None else operation_id,
        x_access="admin",
    )
    admin_dep = require_admin_session(resolver=resolver)

    async def _dep(request: Request) -> Principal:
        principal = await admin_dep(request)
        if not principal.has_permission(expected_perm):
            raise ForbiddenError(
                "Insufficient permission for this operation.",
                code="FORBIDDEN",
            )
        return principal

    return _dep


def require_service_token(
    operation_id: str,
    *,
    x_permission: str | None = None,
    resolver: AccessResolver | None = None,
) -> Callable[[Request], Awaitable[ServicePrincipal]]:
    """FastAPI dependency enforcing `x-access: service` and `x-permission == operationId`."""
    expected_perm = validate_operation_permission_binding(
        operation_id=operation_id,
        x_permission=x_permission if x_permission is not None else operation_id,
        x_access="service",
    )

    async def _dep(request: Request) -> ServicePrincipal:
        token = extract_bearer_token(request)
        if token is None:
            raise UnauthorizedError("Missing service bearer token.", code="UNAUTHORIZED")
        active_resolver = resolver or _get_access_resolver(request)
        service_principal = await active_resolver.authenticate_service_token(token)
        if not service_principal.has_permission(expected_perm):
            raise ForbiddenError(
                "Service token lacks required permission.",
                code="FORBIDDEN",
            )
        return service_principal

    return _dep


def require_refresh_cookie(
    *,
    admin: bool = False,
    require_csrf: bool = True,
    resolver: AccessResolver | None = None,
) -> Callable[[Request], Awaitable[tuple[str, str]]]:
    """Dependency validating `__Host-rt` or `__Host-admin-rt` (+ optional `X-CSRF-Token`).

    Returns `(raw_refresh_token, session_id)`.
    """
    cookie_name = ADMIN_REFRESH_COOKIE_NAME if admin else CLIENT_REFRESH_COOKIE_NAME

    async def _dep(request: Request) -> tuple[str, str]:
        raw_cookie = request.cookies.get(cookie_name)
        if not raw_cookie:
            raise UnauthorizedError("Missing refresh cookie.", code="UNAUTHORIZED")
        active_resolver = resolver or _get_access_resolver(request)
        session_id = await active_resolver.resolve_refresh_cookie_session(
            raw_cookie, admin=admin
        )
        if require_csrf:
            csrf_token = request.headers.get(CSRF_HEADER_NAME)
            active_resolver.verify_csrf_for_session(session_id, csrf_token)
        return raw_cookie, session_id

    return _dep


def enforce_access_mode(
    mode: AccessMode,
    *,
    operation_id: str,
    x_permission: str | None = None,
    admin_cookie: bool = False,
    resolver: AccessResolver | None = None,
) -> Callable[[Request], Awaitable[Principal | ServicePrincipal | tuple[str, str] | None]]:
    """Unified factory dispatching all 7 OpenAPI `x-access` modes."""
    if mode not in ACCESS_MODES:
        raise AccessPolicyError(f"Unsupported x-access mode '{mode}'.")
    if mode == "public":
        async def _public(_request: Request) -> None:
            return None
        return _public
    if mode == "user":
        return require_user(resolver=resolver)
    if mode == "cookie":
        return require_refresh_cookie(admin=admin_cookie, require_csrf=True, resolver=resolver)
    if mode == "read":
        return require_refresh_cookie(admin=admin_cookie, require_csrf=False, resolver=resolver)
    if mode == "admin-session":
        return require_admin_session(resolver=resolver)
    if mode == "admin":
        return require_permission(operation_id, x_permission=x_permission, resolver=resolver)
    return require_service_token(operation_id, x_permission=x_permission, resolver=resolver)


__all__ = [
    "ACCESS_MODES",
    "ADMIN_REFRESH_COOKIE_NAME",
    "CLIENT_REFRESH_COOKIE_NAME",
    "CSRF_HEADER_NAME",
    "AccessMode",
    "AccessPolicyError",
    "AccessResolver",
    "Depends",
    "Principal",
    "ServicePrincipal",
    "enforce_access_mode",
    "extract_bearer_token",
    "require_admin_session",
    "require_optional_user",
    "require_owner_or_permission",
    "require_permission",
    "require_refresh_cookie",
    "require_service_token",
    "require_user",
    "validate_operation_permission_binding",
]
