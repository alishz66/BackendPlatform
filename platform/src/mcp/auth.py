"""OAuth 2.1 Resource Server Bearer verification, PKCE, and exact Origin checks (ADR-07)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit

from platform_core.errors import ForbiddenError, UnauthorizedError
from security.cors import is_origin_allowed, normalize_exact_origin

_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True, slots=True)
class McpPrincipal:
    """Verified OAuth 2.1 Resource Server principal for /mcp requests."""

    subject: str
    scopes: frozenset[str]
    audience: str
    is_admin: bool = False
    session_id: str | None = None
    client_id: str | None = None

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


@runtime_checkable
class OAuthTokenVerifier(Protocol):
    """Port validating OAuth 2.1 Bearer tokens for the MCP Resource Server."""

    async def verify_bearer_token(
        self,
        token: str,
        *,
        expected_audience: str,
    ) -> McpPrincipal: ...


def parse_scopes(raw: str | Iterable[str] | None) -> frozenset[str]:
    """Parse RFC 6749 space-delimited scope strings or iterables into a frozenset."""
    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        return frozenset(token for token in raw.strip().split() if token)
    return frozenset(str(token).strip() for token in raw if str(token).strip())


def build_allowed_origins(origins: Iterable[str]) -> frozenset[str]:
    """Normalize and validate an exact MCP_ALLOWED_ORIGINS allowlist."""
    allowed: set[str] = set()
    for raw in origins:
        cleaned = raw.strip()
        if not cleaned:
            continue
        normalized = normalize_exact_origin(cleaned)
        if normalized is None:
            raise ValueError(
                f"Invalid MCP_ALLOWED_ORIGINS entry '{cleaned}'; "
                "must be an exact http(s) origin without wildcards, null, or path."
            )
        allowed.add(normalized)
    return frozenset(allowed)


def validate_origin(
    origin: str | None,
    allowed_origins: frozenset[str],
    *,
    require_origin: bool = False,
) -> None:
    """Reject forged/disallowed Origin headers to prevent DNS rebinding and CSRF."""
    if origin is None:
        if require_origin:
            raise ForbiddenError("Origin header is required.", code="MCP_ORIGIN_FORBIDDEN")
        return
    if not is_origin_allowed(origin, allowed_origins):
        raise ForbiddenError("MCP origin is not permitted.", code="MCP_ORIGIN_FORBIDDEN")


def extract_bearer_token(authorization_header: str | None) -> str:
    """Extract an RFC 6750 Bearer token or raise 401 UNAUTHORIZED."""
    if not authorization_header:
        raise UnauthorizedError("Missing bearer token.", code="UNAUTHORIZED")
    parts = authorization_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise UnauthorizedError("Malformed Authorization header.", code="UNAUTHORIZED")
    token = parts[1].strip()
    if not token:
        raise UnauthorizedError("Empty bearer token.", code="UNAUTHORIZED")
    return token


def compute_pkce_s256_challenge(code_verifier: str) -> str:
    """Compute RFC 7636 S256 code_challenge from a valid code_verifier."""
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def is_valid_pkce_redirect_uri(redirect_uri: str) -> bool:
    """Validate OAuth 2.1 public-client redirect URI (HTTPS or loopback HTTP only)."""
    if not redirect_uri or "*" in redirect_uri:
        return False
    try:
        parts = urlsplit(redirect_uri)
        _ = parts.port
    except ValueError:
        return False
    if parts.fragment or parts.username is not None or parts.password is not None:
        return False
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not host:
        return False
    if scheme == "https":
        return True
    return scheme == "http" and host in _LOOPBACK_HOSTS


def validate_pkce_public_client(
    *,
    code_verifier: str,
    code_challenge: str,
    code_challenge_method: str,
    redirect_uri: str | None = None,
) -> bool:
    """Validate RFC 7636 PKCE strictly requiring S256 (plain method is rejected)."""
    if code_challenge_method != "S256":
        return False
    if not code_challenge or not _PKCE_VERIFIER_RE.fullmatch(code_verifier):
        return False
    if redirect_uri is not None and not is_valid_pkce_redirect_uri(redirect_uri):
        return False
    expected = compute_pkce_s256_challenge(code_verifier)
    return hmac.compare_digest(expected, code_challenge)


class McpAuthGuard:
    """Combines Origin allowlist verification and OAuth 2.1 audience-pinned Bearer auth."""

    def __init__(
        self,
        *,
        verifier: OAuthTokenVerifier,
        expected_audience: str,
        allowed_origins: Iterable[str] = (),
        require_origin: bool = False,
    ) -> None:
        clean_audience = expected_audience.strip()
        if not clean_audience:
            raise ValueError("MCP expected_audience must be non-empty.")
        self.verifier = verifier
        self.expected_audience = clean_audience
        self.allowed_origins = build_allowed_origins(allowed_origins)
        self.require_origin = require_origin

    def check_origin(self, origin: str | None) -> None:
        """Enforce exact MCP_ALLOWED_ORIGINS check."""
        validate_origin(
            origin,
            self.allowed_origins,
            require_origin=self.require_origin,
        )

    async def authenticate(
        self,
        *,
        authorization_header: str | None,
        origin: str | None,
    ) -> McpPrincipal:
        """Validate Origin (403), extract Bearer token (401), and verify audience (401)."""
        self.check_origin(origin)
        token = extract_bearer_token(authorization_header)
        principal = await self.verifier.verify_bearer_token(
            token,
            expected_audience=self.expected_audience,
        )
        if not principal.subject or not hmac.compare_digest(
            principal.audience,
            self.expected_audience,
        ):
            raise UnauthorizedError(
                "Invalid token audience for MCP server.",
                code="MCP_INVALID_AUDIENCE",
            )
        return principal


__all__ = [
    "McpAuthGuard",
    "McpPrincipal",
    "OAuthTokenVerifier",
    "build_allowed_origins",
    "compute_pkce_s256_challenge",
    "extract_bearer_token",
    "is_valid_pkce_redirect_uri",
    "parse_scopes",
    "validate_origin",
    "validate_pkce_public_client",
]
