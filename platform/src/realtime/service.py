"""Realtime ticket issuance, single-use consumption, and WS Origin validation."""

from __future__ import annotations

import contextlib
import logging
import secrets
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Literal

from cache.clients import RedisControlClient
from platform_access.policy import Principal
from platform_core.clock import Clock, SystemClock, ensure_utc, format_rfc3339
from platform_core.errors import ForbiddenError
from realtime.hub import (
    AUTH_TIMEOUT_SEC,
    HEARTBEAT_INTERVAL_SEC,
    HEARTBEAT_TIMEOUT_SEC,
    RealtimeHub,
)
from realtime.schemas import RealtimeTicketMetadata, StreamTicket
from security.cors import normalize_exact_origin

logger = logging.getLogger("realtime.service")

SessionActiveChecker = Callable[[str, str], Awaitable[bool]]
SessionExpiresResolver = Callable[[Principal], Awaitable[datetime | None]]

_TOKEN_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "access_token",
        "ticket",
        "auth",
        "authorization",
        "jwt",
        "bearer",
        "session",
        "sid",
        "api_key",
    }
)


def parse_rfc3339(value: str) -> datetime:
    """Parse an RFC 3339 UTC timestamp string into an aware UTC datetime."""
    return ensure_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))


def has_query_string_token(query_params: list[tuple[str, str]]) -> bool:
    """Return True if any WebSocket query parameter attempts to carry auth material."""
    return any(key.strip().lower() in _TOKEN_QUERY_KEYS for key, _ in query_params)


class RealtimeService:
    """Coordinates single-use WS ticket lifecycle, Origin enforcement, and RealtimeHub."""

    def __init__(
        self,
        *,
        redis_control: RedisControlClient,
        hub: RealtimeHub,
        ws_allowed_origins: tuple[str, ...] | list[str] | frozenset[str] = (),
        admin_ws_allowed_origins: tuple[str, ...] | list[str] | frozenset[str] | None = None,
        clock: Clock | None = None,
        ticket_ttl_seconds: int = 30,
        auth_timeout_sec: float = AUTH_TIMEOUT_SEC,
        heartbeat_interval_sec: int = HEARTBEAT_INTERVAL_SEC,
        heartbeat_timeout_sec: int = HEARTBEAT_TIMEOUT_SEC,
        default_session_ttl_seconds: int = 900,
        session_active_checker: SessionActiveChecker | None = None,
        session_expires_resolver: SessionExpiresResolver | None = None,
    ) -> None:
        if not 1 <= ticket_ttl_seconds <= 30:
            raise ValueError("ticket_ttl_seconds must be between 1 and 30.")
        if auth_timeout_sec <= 0:
            raise ValueError("auth_timeout_sec must be > 0.")
        if heartbeat_interval_sec < 1:
            raise ValueError("heartbeat_interval_sec must be >= 1.")
        if heartbeat_timeout_sec <= 0:
            raise ValueError("heartbeat_timeout_sec must be > 0.")
        self._redis = redis_control
        self.hub = hub
        self._clock: Clock = clock or SystemClock()
        self.ticket_ttl_seconds = ticket_ttl_seconds
        self.auth_timeout_sec = auth_timeout_sec
        self.heartbeat_interval_sec = heartbeat_interval_sec
        self.heartbeat_timeout_sec = heartbeat_timeout_sec
        self.default_session_ttl_seconds = default_session_ttl_seconds
        self._session_active_checker = session_active_checker
        self._session_expires_resolver = session_expires_resolver

        normalized_origins: set[str] = set()
        for raw_origin in ws_allowed_origins:
            normalized = normalize_exact_origin(raw_origin)
            if normalized is not None:
                normalized_origins.add(normalized)
        self._ws_allowed_origins: frozenset[str] = frozenset(normalized_origins)

        if admin_ws_allowed_origins is None:
            self._admin_ws_allowed_origins: frozenset[str] = self._ws_allowed_origins
        else:
            normalized_admin_origins: set[str] = set()
            for raw_origin in admin_ws_allowed_origins:
                normalized = normalize_exact_origin(raw_origin)
                if normalized is not None:
                    normalized_admin_origins.add(normalized)
            self._admin_ws_allowed_origins = frozenset(normalized_admin_origins)

    def validate_ws_origin(
        self,
        origin: str | None,
        *,
        expected_channel: Literal["user", "admin"] = "user",
    ) -> bool:
        """Strictly validate a WS Origin header against the channel allowlist (exact match)."""
        if origin is None:
            return False
        normalized = normalize_exact_origin(origin)
        if normalized is None:
            return False
        allowed = (
            self._admin_ws_allowed_origins
            if expected_channel == "admin"
            else self._ws_allowed_origins
        )
        return normalized in allowed

    def _ticket_meta_key(self, ticket: str) -> str:
        digest = self._redis._hmac_hex("ws_ticket_meta", ticket)
        return self._redis.namespace.key(f"ws_ticket_meta:{digest}")

    async def issue_ticket(
        self,
        principal: Principal,
        *,
        expected_admin: bool,
        client_mode: Literal["web", "native"] = "web",
        ttl_seconds: int | None = None,
    ) -> StreamTicket:
        """Issue a single-use CSPRNG WS ticket bound to `(principal_id, session_id, audience)`."""
        if expected_admin and not principal.is_admin_session:
            raise ForbiddenError("Admin session required for admin stream ticket.")
        if not expected_admin and principal.is_admin_session:
            raise ForbiddenError("Admin session cannot issue user stream ticket.")

        ttl = self.ticket_ttl_seconds if ttl_seconds is None else ttl_seconds
        if not 1 <= ttl <= 30:
            raise ValueError("ttl_seconds must be between 1 and 30.")

        now = ensure_utc(self._clock.now())
        session_expires_at: datetime | None = None
        if self._session_expires_resolver is not None:
            session_expires_at = await self._session_expires_resolver(principal)
        if session_expires_at is None:
            session_expires_at = now + timedelta(seconds=self.default_session_ttl_seconds)
        else:
            session_expires_at = ensure_utc(session_expires_at)

        channel: Literal["user", "admin"] = "admin" if expected_admin else "user"
        bound_audience = f"{channel}:{principal.audience}"
        ticket = secrets.token_urlsafe(32)
        meta = RealtimeTicketMetadata(
            principal_id=principal.user_id,
            session_id=principal.session_id,
            audience=principal.audience,
            channel=channel,
            is_admin_session=principal.is_admin_session,
            roles=tuple(sorted(principal.roles)),
            permissions=tuple(sorted(principal.permissions)),
            session_expires_at=format_rfc3339(session_expires_at),
            client_mode=client_mode,
            issued_at=format_rfc3339(now),
        )
        meta_key = self._ticket_meta_key(ticket)

        # Store hashed metadata before issuing ticket digest so no orphan ticket exists.
        await self._redis._run(
            self._redis._backend.set(meta_key, meta.model_dump_json(), ex=ttl, nx=True)
        )
        try:
            await self._redis.issue_ws_ticket(
                ticket,
                principal_id=principal.user_id,
                session_id=principal.session_id,
                audience=bound_audience,
                ttl_seconds=ttl,
            )
        except Exception:
            with contextlib.suppress(Exception):
                await self._redis._backend.delete(meta_key)
            raise

        return StreamTicket(ticket=ticket, expires_in=ttl)

    async def consume_ticket_for_ws(
        self,
        ticket: str,
        *,
        expected_channel: Literal["user", "admin"],
    ) -> tuple[Principal, RealtimeTicketMetadata] | None:
        """Atomically verify audience-bound ticket digest and consume it (single-use)."""
        if not ticket:
            return None

        meta_key = self._ticket_meta_key(ticket)
        raw_meta = await self._redis._run(self._redis._backend.get(meta_key))
        if raw_meta is None:
            return None

        try:
            meta = RealtimeTicketMetadata.model_validate_json(raw_meta)
        except Exception:
            with contextlib.suppress(Exception):
                await self._redis._backend.delete(meta_key)
            return None

        # Always verify against expected_channel so cross-audience attempts fail & burn ticket.
        expected_audience = f"{expected_channel}:{meta.audience}"
        try:
            ok = await self._redis.consume_ws_ticket(
                ticket,
                principal_id=meta.principal_id,
                session_id=meta.session_id,
                audience=expected_audience,
            )
        finally:
            with contextlib.suppress(Exception):
                await self._redis._backend.delete(meta_key)

        if not ok:
            return None
        if meta.channel != expected_channel:
            return None
        if meta.is_admin_session != (expected_channel == "admin"):
            return None

        expires_at = parse_rfc3339(meta.session_expires_at)
        if expires_at <= ensure_utc(self._clock.now()):
            return None

        if self._session_active_checker is not None:
            is_active = await self._session_active_checker(meta.principal_id, meta.session_id)
            if not is_active:
                return None

        principal = Principal(
            user_id=meta.principal_id,
            session_id=meta.session_id,
            audience=meta.audience,
            is_admin_session=meta.is_admin_session,
            permissions=frozenset(meta.permissions),
            roles=frozenset(meta.roles),
        )
        return principal, meta
