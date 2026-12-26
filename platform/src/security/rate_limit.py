"""FastAPI rate-limiting dependency backed by RedisControlClient (fail-closed 503)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import Request

from cache.clients import RedisControlClient
from platform_core.errors import AppError, ServiceUnavailableError


class RateLimitError(AppError):
    """HTTP 429 RATE_LIMITED carrying an explicit Retry-After value."""

    status_code = 429
    code = "RATE_LIMITED"


def _default_key_func(request: Request) -> str:
    state = request.scope.get("state")
    if isinstance(state, dict):
        client_ip = state.get("client_ip")
        if isinstance(client_ip, str) and client_ip.strip():
            return client_ip.strip()
    if request.client is not None and request.client.host:
        return request.client.host
    return "unknown"


def rate_limit_dependency(
    scope_prefix: str,
    *,
    limit: int,
    window_seconds: int,
    key_func: Callable[[Request], str] | None = None,
    control_client: RedisControlClient | None = None,
) -> Callable[[Request], Awaitable[None]]:
    """Build a FastAPI dependency enforcing atomic fixed-window limits in Redis Control.

    Returns 429 RATE_LIMITED with Retry-After when exceeded, and fails closed with
    503 SERVICE_UNAVAILABLE when Redis Control is unconfigured or unavailable.
    """
    if not scope_prefix.strip():
        raise ValueError("scope_prefix must be non-empty.")
    if limit <= 0 or window_seconds <= 0:
        raise ValueError("limit and window_seconds must be > 0.")

    resolve_key = key_func or _default_key_func

    async def _enforce(request: Request) -> None:
        client = control_client or getattr(request.app.state, "redis_control", None)
        if client is None:
            raise ServiceUnavailableError(
                "Control store is temporarily unavailable.",
                code="SERVICE_UNAVAILABLE",
            )
        identifier = resolve_key(request)
        result = await client.check_rate_limit(
            f"{scope_prefix}:{identifier}",
            limit=limit,
            window_seconds=window_seconds,
        )
        if not result.allowed:
            raise RateLimitError(
                "Rate limit exceeded. Please retry later.",
                retry_after=max(1, result.retry_after),
            )

    return _enforce
