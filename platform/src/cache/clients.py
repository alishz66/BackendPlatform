"""Dual Redis clients: degradable Cache (allkeys-lru) and fail-closed Control (noeviction)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import random
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import NamedTuple, TypeVar

from redis.exceptions import RedisError

from cache.backends import OtpConsumeResult, PubSubMessage, RedisBackend, StreamMessage
from cache.namespace import KeyNamespace
from platform_core.errors import ServiceUnavailableError
from platform_core.ports import HealthCheckResult

logger = logging.getLogger("cache.clients")

T = TypeVar("T")

_BACKEND_ERRORS = (RedisError, OSError, TimeoutError, ConnectionError)


class RateLimitResult(NamedTuple):
    """Unpackable `(allowed, remaining, retry_after)` result from the atomic rate limiter."""

    allowed: bool
    remaining: int
    retry_after: int


class CacheHealthCheck:
    """Optional/degradable HealthCheckPort adapter for Redis Cache."""

    name: str = "redis_cache"
    required: bool = False

    def __init__(self, client: RedisCacheClient) -> None:
        self._client = client

    async def check(self) -> HealthCheckResult:
        return await cache_health(self._client)


class ControlHealthCheck:
    """Required HealthCheckPort adapter for Redis Control."""

    name: str = "redis_control"
    required: bool = True

    def __init__(self, client: RedisControlClient) -> None:
        self._client = client

    async def check(self) -> HealthCheckResult:
        return await control_health(self._client)


async def cache_health(client: RedisCacheClient) -> HealthCheckResult:
    """Probe Cache Redis health; failure is degradable (`required=False`)."""
    try:
        ok = bool(await client.ping())
    except _BACKEND_ERRORS:
        return HealthCheckResult(
            name="redis_cache",
            ok=False,
            required=False,
            detail="cache_unavailable_degraded",
        )
    return HealthCheckResult(
        name="redis_cache",
        ok=ok,
        required=False,
        detail="ok" if ok else "cache_ping_failed",
    )


async def control_health(client: RedisControlClient) -> HealthCheckResult:
    """Probe Control Redis health; failure marks service unready (`required=True`)."""
    try:
        ok = bool(await client.ping())
    except _BACKEND_ERRORS:
        return HealthCheckResult(
            name="redis_control",
            ok=False,
            required=True,
            detail="control_unavailable",
        )
    return HealthCheckResult(
        name="redis_control",
        ok=ok,
        required=True,
        detail="ok" if ok else "control_ping_failed",
    )


class RedisCacheClient:
    """Cache-aside Redis client targeting `allkeys-lru` with stampede protection.

    Outage contract: degrades gracefully by invoking the loader directly rather
    than throwing HTTP 503.
    """

    def __init__(
        self,
        backend: RedisBackend,
        namespace: KeyNamespace,
        *,
        default_ttl_seconds: int = 300,
        jitter_ratio: float = 0.1,
        stampede_lock_ttl_seconds: int = 5,
        stampede_wait_timeout_seconds: float = 5.0,
        stampede_poll_interval_seconds: float = 0.02,
        rng: random.Random | None = None,
    ) -> None:
        if default_ttl_seconds <= 0:
            raise ValueError("default_ttl_seconds must be > 0.")
        if not 0.0 <= jitter_ratio <= 1.0:
            raise ValueError("jitter_ratio must be between 0.0 and 1.0.")
        if stampede_lock_ttl_seconds <= 0:
            raise ValueError("stampede_lock_ttl_seconds must be > 0.")
        self._backend = backend
        self.namespace = namespace
        self.default_ttl_seconds = default_ttl_seconds
        self.jitter_ratio = jitter_ratio
        self.stampede_lock_ttl_seconds = stampede_lock_ttl_seconds
        self.stampede_wait_timeout_seconds = stampede_wait_timeout_seconds
        self.stampede_poll_interval_seconds = stampede_poll_interval_seconds
        self._rng = rng if rng is not None else random.Random()

    def _data_key(self, cache_key: str) -> str:
        return self.namespace.key(f"cache:{cache_key}")

    def _fill_lock_key(self, cache_key: str) -> str:
        return self.namespace.key(f"fill:{cache_key}")

    def compute_ttl(self, base_ttl_seconds: int | None = None) -> int:
        """Compute TTL plus non-negative bounded jitter to avoid synchronized expiry."""
        base = self.default_ttl_seconds if base_ttl_seconds is None else base_ttl_seconds
        if base <= 0:
            raise ValueError("base_ttl_seconds must be > 0.")
        max_jitter = round(base * self.jitter_ratio)
        if max_jitter <= 0:
            return base
        return base + self._rng.randint(0, max_jitter)

    async def ping(self) -> bool:
        return await self._backend.ping()

    async def get(self, cache_key: str) -> str | None:
        key = self._data_key(cache_key)
        try:
            return await self._backend.get(key)
        except _BACKEND_ERRORS as exc:
            logger.warning(
                "redis_cache_degraded_get",
                extra={"app_id": self.namespace.app_id, "error_type": type(exc).__name__},
            )
            return None

    async def set(
        self,
        cache_key: str,
        value: str,
        *,
        ttl_seconds: int | None = None,
    ) -> bool:
        key = self._data_key(cache_key)
        ttl = self.compute_ttl(ttl_seconds)
        try:
            return await self._backend.set(key, value, ex=ttl)
        except _BACKEND_ERRORS as exc:
            logger.warning(
                "redis_cache_degraded_set",
                extra={"app_id": self.namespace.app_id, "error_type": type(exc).__name__},
            )
            return False

    async def invalidate(self, cache_key: str) -> bool:
        key = self._data_key(cache_key)
        try:
            await self._backend.delete(key)
            return True
        except _BACKEND_ERRORS as exc:
            logger.warning(
                "redis_cache_degraded_invalidate",
                extra={"app_id": self.namespace.app_id, "error_type": type(exc).__name__},
            )
            return False

    async def _fill_under_lock(
        self,
        data_key: str,
        lock_key: str,
        token: str,
        loader: Callable[[], Awaitable[T]],
        ttl_seconds: int | None,
        serializer: Callable[[T], str],
        deserializer: Callable[[str], T],
    ) -> T:
        try:
            try:
                cached = await self._backend.get(data_key)
            except _BACKEND_ERRORS:
                cached = None
            if cached is not None:
                return deserializer(cached)
            value = await loader()
            try:
                await self._backend.set(
                    data_key, serializer(value), ex=self.compute_ttl(ttl_seconds)
                )
            except _BACKEND_ERRORS as exc:
                logger.warning(
                    "redis_cache_degraded_fill",
                    extra={"app_id": self.namespace.app_id, "error_type": type(exc).__name__},
                )
            return value
        finally:
            with contextlib.suppress(*_BACKEND_ERRORS):
                await self._backend.delete_if_equals(lock_key, token)

    async def get_or_load(
        self,
        cache_key: str,
        loader: Callable[[], Awaitable[T]],
        *,
        ttl_seconds: int | None = None,
        serializer: Callable[[T], str] = json.dumps,
        deserializer: Callable[[str], T] = json.loads,
    ) -> T:
        """Cache-aside read with `fill:{cacheKey}` single-flight lock and outage fallback."""
        data_key = self._data_key(cache_key)
        lock_key = self._fill_lock_key(cache_key)

        try:
            cached = await self._backend.get(data_key)
        except _BACKEND_ERRORS as exc:
            logger.warning(
                "redis_cache_outage_fallback",
                extra={"app_id": self.namespace.app_id, "error_type": type(exc).__name__},
            )
            return await loader()

        if cached is not None:
            return deserializer(cached)

        token = uuid.uuid4().hex
        try:
            acquired = await self._backend.set(
                lock_key, token, ex=self.stampede_lock_ttl_seconds, nx=True
            )
        except _BACKEND_ERRORS as exc:
            logger.warning(
                "redis_cache_lock_outage_fallback",
                extra={"app_id": self.namespace.app_id, "error_type": type(exc).__name__},
            )
            return await loader()

        if acquired:
            return await self._fill_under_lock(
                data_key, lock_key, token, loader, ttl_seconds, serializer, deserializer
            )

        deadline = time.monotonic() + self.stampede_wait_timeout_seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(self.stampede_poll_interval_seconds)
            try:
                cached = await self._backend.get(data_key)
                if cached is not None:
                    return deserializer(cached)
                if await self._backend.set(
                    lock_key, token, ex=self.stampede_lock_ttl_seconds, nx=True
                ):
                    return await self._fill_under_lock(
                        data_key, lock_key, token, loader, ttl_seconds, serializer, deserializer
                    )
            except _BACKEND_ERRORS as exc:
                logger.warning(
                    "redis_cache_wait_outage_fallback",
                    extra={"app_id": self.namespace.app_id, "error_type": type(exc).__name__},
                )
                return await loader()

        logger.warning("redis_cache_stampede_wait_timeout", extra={"app_id": self.namespace.app_id})
        return await loader()


class RedisControlClient:
    """Fail-closed Control Redis client targeting `noeviction` + AOF.

    Stores only HMAC-SHA256 digests for OTP challenges and single-use WS tickets.
    Any backend outage raises standardized `503 SERVICE_UNAVAILABLE`.
    """

    def __init__(
        self,
        backend: RedisBackend,
        namespace: KeyNamespace,
        *,
        hmac_secret: bytes | str,
        default_otp_ttl_seconds: int = 120,
        default_otp_max_attempts: int = 5,
        default_ws_ticket_ttl_seconds: int = 30,
    ) -> None:
        secret_bytes = hmac_secret.encode("utf-8") if isinstance(hmac_secret, str) else hmac_secret
        if not secret_bytes:
            raise ValueError("hmac_secret must be non-empty.")
        if default_otp_ttl_seconds <= 0:
            raise ValueError("default_otp_ttl_seconds must be > 0.")
        if default_otp_max_attempts <= 0:
            raise ValueError("default_otp_max_attempts must be > 0.")
        if default_ws_ticket_ttl_seconds <= 0:
            raise ValueError("default_ws_ticket_ttl_seconds must be > 0.")
        self._backend = backend
        self.namespace = namespace
        self._hmac_secret = secret_bytes
        self.default_otp_ttl_seconds = default_otp_ttl_seconds
        self.default_otp_max_attempts = default_otp_max_attempts
        self.default_ws_ticket_ttl_seconds = default_ws_ticket_ttl_seconds

    def _hmac_hex(self, domain: str, value: str) -> str:
        payload = f"{domain}\x00{value}".encode()
        return hmac.new(self._hmac_secret, payload, hashlib.sha256).hexdigest()

    @staticmethod
    def _unavailable() -> ServiceUnavailableError:
        return ServiceUnavailableError(
            "Control store is temporarily unavailable.",
            code="SERVICE_UNAVAILABLE",
            status_code=503,
        )

    async def _run(self, op: Awaitable[T]) -> T:
        try:
            return await op
        except _BACKEND_ERRORS as exc:
            logger.error(
                "redis_control_unavailable",
                extra={"app_id": self.namespace.app_id, "error_type": type(exc).__name__},
            )
            raise self._unavailable() from exc

    async def ping(self) -> bool:
        return await self._backend.ping()

    async def store_otp_challenge(
        self,
        scope: str,
        code: str,
        *,
        ttl_seconds: int | None = None,
        max_attempts: int | None = None,
    ) -> None:
        """Store an OTP challenge as an HMAC digest (never stores the raw code)."""
        if not code:
            raise ValueError("OTP code must be non-empty.")
        key = self.namespace.key(f"otp:{scope}")
        ttl = self.default_otp_ttl_seconds if ttl_seconds is None else ttl_seconds
        attempts = self.default_otp_max_attempts if max_attempts is None else max_attempts
        digest = self._hmac_hex(f"otp:{scope}", code)
        await self._run(
            self._backend.otp_store(
                key, digest_hex=digest, ttl_seconds=ttl, max_attempts=attempts
            )
        )

    async def verify_otp_challenge(self, scope: str, code: str) -> OtpConsumeResult:
        """Atomically verify and consume an OTP challenge using constant-time HMAC compare."""
        key = self.namespace.key(f"otp:{scope}")
        candidate_digest = self._hmac_hex(f"otp:{scope}", code)
        return await self._run(
            self._backend.otp_consume(key, candidate_digest_hex=candidate_digest)
        )

    async def check_rate_limit(
        self,
        scope: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> RateLimitResult:
        """Atomically enforce a fixed-window rate limit (`allowed, remaining, retry_after`)."""
        key = self.namespace.key(f"rl:{scope}")
        state = await self._run(
            self._backend.rate_limit_check(key, limit=limit, window_seconds=window_seconds)
        )
        return RateLimitResult(
            allowed=state.allowed,
            remaining=state.remaining,
            retry_after=state.retry_after,
        )

    async def acquire_cooldown(
        self,
        scope: str,
        *,
        cooldown_seconds: int,
    ) -> tuple[bool, int]:
        """Set a cooldown lock key; returns `(acquired, retry_after_seconds)`."""
        if cooldown_seconds <= 0:
            raise ValueError("cooldown_seconds must be > 0.")
        key = self.namespace.key(f"cooldown:{scope}")
        acquired = await self._run(self._backend.set(key, "1", ex=cooldown_seconds, nx=True))
        if acquired:
            return True, 0
        remaining_ttl = await self._run(self._backend.ttl(key))
        return False, max(1, remaining_ttl if remaining_ttl > 0 else cooldown_seconds)

    async def get_cooldown_remaining(self, scope: str) -> int:
        """Return remaining cooldown seconds (0 if inactive)."""
        key = self.namespace.key(f"cooldown:{scope}")
        remaining_ttl = await self._run(self._backend.ttl(key))
        return max(0, remaining_ttl)

    def _ws_ticket_binding(
        self,
        ticket: str,
        principal_id: str,
        session_id: str,
        audience: str,
    ) -> tuple[str, str]:
        if not ticket or not principal_id or not session_id or not audience:
            raise ValueError("ticket, principal_id, session_id, and audience must be non-empty.")
        ticket_key = self.namespace.key(f"ws_ticket:{self._hmac_hex('ws_ticket_id', ticket)}")
        binding_digest = self._hmac_hex(
            "ws_ticket_bind", f"{ticket}\x00{principal_id}\x00{session_id}\x00{audience}"
        )
        return ticket_key, binding_digest

    async def issue_ws_ticket(
        self,
        ticket: str,
        *,
        principal_id: str,
        session_id: str,
        audience: str,
        ttl_seconds: int | None = None,
    ) -> None:
        """Store a single-use WS ticket bound to `(principal_id, session_id, audience)` digest."""
        ticket_key, binding_digest = self._ws_ticket_binding(
            ticket, principal_id, session_id, audience
        )
        ttl = self.default_ws_ticket_ttl_seconds if ttl_seconds is None else ttl_seconds
        await self._run(
            self._backend.otp_store(
                ticket_key, digest_hex=binding_digest, ttl_seconds=ttl, max_attempts=1
            )
        )

    async def consume_ws_ticket(
        self,
        ticket: str,
        *,
        principal_id: str,
        session_id: str,
        audience: str,
    ) -> bool:
        """Atomically verify binding and consume a WS ticket (single-use; burns on mismatch)."""
        ticket_key, binding_digest = self._ws_ticket_binding(
            ticket, principal_id, session_id, audience
        )
        result = await self._run(
            self._backend.otp_consume(ticket_key, candidate_digest_hex=binding_digest)
        )
        return result.ok

    async def claim_totp_timestep(
        self,
        principal_id: str,
        time_step: int,
        *,
        ttl_seconds: int = 90,
    ) -> bool:
        """Prevent RFC 6238 TOTP replay within a time step; returns True only on first use."""
        if not principal_id:
            raise ValueError("principal_id must be non-empty.")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0.")
        key = self.namespace.key(f"totp_used:{principal_id}:{time_step}")
        return await self._run(self._backend.set(key, "1", ex=ttl_seconds, nx=True))

    async def record_circuit_outcome(
        self,
        breaker_name: str,
        *,
        success: bool,
        window_seconds: int = 300,
    ) -> dict[str, int]:
        """Atomically record a provider outcome for sliding/fixed circuit-breaker metrics."""
        total_key = self.namespace.key(f"cb:{breaker_name}:total")
        errors_key = self.namespace.key(f"cb:{breaker_name}:errors")
        total = await self._run(self._backend.incr_with_ttl(total_key, ttl_seconds=window_seconds))
        if not success:
            errors = await self._run(
                self._backend.incr_with_ttl(errors_key, ttl_seconds=window_seconds)
            )
        else:
            raw_errors = await self._run(self._backend.get(errors_key))
            errors = int(raw_errors) if raw_errors is not None else 0
        return {"total": total, "errors": errors}

    async def get_circuit_counts(self, breaker_name: str) -> dict[str, int]:
        """Return current circuit-breaker `(total, errors)` counters."""
        total_raw = await self._run(
            self._backend.get(self.namespace.key(f"cb:{breaker_name}:total"))
        )
        errors_raw = await self._run(
            self._backend.get(self.namespace.key(f"cb:{breaker_name}:errors"))
        )
        return {
            "total": int(total_raw) if total_raw is not None else 0,
            "errors": int(errors_raw) if errors_raw is not None else 0,
        }

    async def open_circuit(self, breaker_name: str, *, open_seconds: int = 60) -> None:
        """Trip a named circuit breaker for `open_seconds`."""
        key = self.namespace.key(f"cb:{breaker_name}:open")
        await self._run(self._backend.set(key, "1", ex=open_seconds))

    async def is_circuit_open(self, breaker_name: str) -> bool:
        """Return True when the named circuit breaker is currently open."""
        key = self.namespace.key(f"cb:{breaker_name}:open")
        return (await self._run(self._backend.get(key))) is not None

    async def stream_add(
        self,
        stream_name: str,
        fields: Mapping[str, str],
        *,
        maxlen: int | None = None,
    ) -> str:
        stream_key = self.namespace.key(f"stream:{stream_name}")
        return await self._run(self._backend.stream_add(stream_key, fields, maxlen=maxlen))

    async def stream_read_group(
        self,
        stream_name: str,
        group: str,
        consumer: str,
        *,
        count: int = 10,
        block_ms: int = 0,
    ) -> list[StreamMessage]:
        stream_key = self.namespace.key(f"stream:{stream_name}")
        return await self._run(
            self._backend.stream_read_group(
                stream_key, group, consumer, count=count, block_ms=block_ms
            )
        )

    async def stream_ack(self, stream_name: str, group: str, *message_ids: str) -> int:
        stream_key = self.namespace.key(f"stream:{stream_name}")
        return await self._run(self._backend.stream_ack(stream_key, group, *message_ids))

    async def stream_claim_pending(
        self,
        stream_name: str,
        group: str,
        consumer: str,
        *,
        min_idle_ms: int,
        count: int = 10,
    ) -> list[StreamMessage]:
        stream_key = self.namespace.key(f"stream:{stream_name}")
        return await self._run(
            self._backend.stream_claim_pending(
                stream_key, group, consumer, min_idle_ms=min_idle_ms, count=count
            )
        )

    async def publish(self, channel_name: str, message: str) -> int:
        channel_key = self.namespace.key(f"channel:{channel_name}")
        return await self._run(self._backend.publish(channel_key, message))

    async def subscribe_messages(self, *channel_names: str) -> AsyncIterator[PubSubMessage]:
        if not channel_names:
            raise ValueError("At least one channel_name is required.")
        channel_keys = tuple(self.namespace.key(f"channel:{name}") for name in channel_names)
        try:
            async for message in self._backend.subscribe_messages(*channel_keys):
                yield message
        except _BACKEND_ERRORS as exc:
            logger.error(
                "redis_control_subscribe_unavailable",
                extra={"app_id": self.namespace.app_id, "error_type": type(exc).__name__},
            )
            raise self._unavailable() from exc
