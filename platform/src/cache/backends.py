"""Redis backend protocol, in-memory protocol-faithful fake, and live adapter.

Note: Live execution against a real dual Redis deployment (ACL, Lua, AOF,
eviction policies) remains marked EXTERNAL_VERIFICATION_REQUIRED until run in
Docker/staging.
"""

from __future__ import annotations

import asyncio
import hmac
import math
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from redis import asyncio as aioredis
from redis.exceptions import ResponseError

OtpStatus = Literal["ok", "invalid", "expired", "exhausted"]


@dataclass(frozen=True, slots=True)
class OtpConsumeResult:
    """Result of an atomic OTP challenge verification and consumption attempt."""

    status: OtpStatus
    attempts: int
    max_attempts: int
    remaining_attempts: int

    @property
    def ok(self) -> bool:
        """Return True only when the challenge matched and was consumed."""
        return self.status == "ok"


@dataclass(frozen=True, slots=True)
class RateLimitState:
    """Raw atomic rate-limit counter evaluation result from a Redis backend."""

    allowed: bool
    remaining: int
    retry_after: int
    count: int
    limit: int


@dataclass(frozen=True, slots=True)
class StreamMessage:
    """Single Redis Stream entry returned from a consumer group read or claim."""

    message_id: str
    fields: dict[str, str]
    delivery_count: int = 1
    idle_ms: int = 0


@dataclass(frozen=True, slots=True)
class PubSubMessage:
    """Single message delivered over a Redis Pub/Sub subscription."""

    channel: str
    data: str


@runtime_checkable
class RedisBackend(Protocol):
    """Protocol implemented by InMemoryRedisBackend and LiveRedisBackend."""

    async def get(self, key: str) -> str | None: ...

    async def set(
        self,
        key: str,
        value: str,
        *,
        ex: int | None = None,
        px: int | None = None,
        nx: bool = False,
    ) -> bool: ...

    async def delete(self, *keys: str) -> int: ...

    async def delete_if_equals(self, key: str, expected_value: str) -> bool: ...

    async def ttl(self, key: str) -> int: ...

    async def incr_with_ttl(self, key: str, *, ttl_seconds: int) -> int: ...

    async def otp_store(
        self,
        key: str,
        *,
        digest_hex: str,
        ttl_seconds: int,
        max_attempts: int,
    ) -> bool: ...

    async def otp_consume(self, key: str, *, candidate_digest_hex: str) -> OtpConsumeResult: ...

    async def rate_limit_check(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> RateLimitState: ...

    async def stream_add(
        self,
        stream: str,
        fields: Mapping[str, str],
        *,
        maxlen: int | None = None,
    ) -> str: ...

    async def stream_read_group(
        self,
        stream: str,
        group: str,
        consumer: str,
        *,
        count: int = 10,
        block_ms: int = 0,
    ) -> list[StreamMessage]: ...

    async def stream_ack(self, stream: str, group: str, *message_ids: str) -> int: ...

    async def stream_claim_pending(
        self,
        stream: str,
        group: str,
        consumer: str,
        *,
        min_idle_ms: int,
        count: int = 10,
    ) -> list[StreamMessage]: ...

    async def publish(self, channel: str, message: str) -> int: ...

    def subscribe_messages(self, *channels: str) -> AsyncIterator[PubSubMessage]: ...

    async def ping(self) -> bool: ...


@dataclass(slots=True)
class _OtpEntry:
    digest_hex: str
    attempts: int
    max_attempts: int
    expires_at: float


@dataclass(slots=True)
class _PendingEntry:
    consumer: str
    delivered_at: float
    delivery_count: int


@dataclass(slots=True)
class _GroupState:
    last_index: int = 0
    pending: dict[str, _PendingEntry] = field(default_factory=dict)


@dataclass(slots=True)
class _StreamState:
    entries: deque[tuple[str, dict[str, str]]] = field(default_factory=deque)
    last_ms: int = 0
    last_seq: int = 0
    groups: dict[str, _GroupState] = field(default_factory=dict)


def _as_str(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


def _validate_positive(value: int, label: str) -> None:
    if value <= 0:
        raise ValueError(f"{label} must be > 0.")


def _validate_non_negative(value: int, label: str) -> None:
    if value < 0:
        raise ValueError(f"{label} must be >= 0.")


_INCR_WITH_TTL_LUA = """
local count = redis.call('INCR', KEYS[1])
local pttl = redis.call('PTTL', KEYS[1])
if pttl < 0 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
end
return count
"""

_DELETE_IF_EQUALS_LUA = """
local current = redis.call('GET', KEYS[1])
if current == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

_OTP_STORE_LUA = """
redis.call('DEL', KEYS[1])
redis.call('HSET', KEYS[1], 'digest', ARGV[1], 'attempts', '0', 'max_attempts', ARGV[2])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
return 1
"""

_OTP_CONSUME_LUA = """
if redis.call('EXISTS', KEYS[1]) == 0 then
    return {'expired', 0, 0}
end
local stored = redis.call('HGET', KEYS[1], 'digest')
local attempts = tonumber(redis.call('HGET', KEYS[1], 'attempts') or '0')
local max_attempts = tonumber(redis.call('HGET', KEYS[1], 'max_attempts') or '0')
if not stored or max_attempts <= 0 then
    redis.call('DEL', KEYS[1])
    return {'expired', 0, 0}
end
if attempts >= max_attempts then
    return {'exhausted', attempts, max_attempts}
end
attempts = redis.call('HINCRBY', KEYS[1], 'attempts', 1)
local candidate = ARGV[1]
local len_a = #stored
local len_b = #candidate
local max_len = math.max(len_a, len_b)
local diff = (len_a == len_b) and 0 or 1
for i = 1, max_len do
    local ba = (i <= len_a) and string.byte(stored, i) or 0
    local bb = (i <= len_b) and string.byte(candidate, i) or 0
    if ba ~= bb then
        diff = diff + 1
    end
end
if diff == 0 then
    redis.call('DEL', KEYS[1])
    return {'ok', attempts, max_attempts}
end
if attempts >= max_attempts then
    return {'exhausted', attempts, max_attempts}
end
return {'invalid', attempts, max_attempts}
"""

_RATE_LIMIT_LUA = """
local limit = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
if limit == 0 then
    return {0, 0, window, 0}
end
local count = redis.call('INCR', KEYS[1])
local pttl = redis.call('PTTL', KEYS[1])
if pttl < 0 then
    redis.call('EXPIRE', KEYS[1], window)
    pttl = window * 1000
end
if count <= limit then
    return {1, limit - count, 0, count}
end
local retry_after = math.ceil(pttl / 1000)
if retry_after < 1 then
    retry_after = 1
end
return {0, 0, retry_after, count}
"""


class InMemoryRedisBackend:
    """Protocol-faithful async in-memory Redis fake protected by asyncio.Lock."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = asyncio.Lock()
        self._strings: dict[str, tuple[str, float | None]] = {}
        self._otps: dict[str, _OtpEntry] = {}
        self._streams: dict[str, _StreamState] = {}
        self._subscribers: dict[str, set[asyncio.Queue[PubSubMessage]]] = {}
        self._fail_with: Exception | None = None

    def set_failure(self, exc: Exception | None) -> None:
        """Inject or clear a simulated outage exception for offline resilience tests."""
        self._fail_with = exc

    def _check_available(self) -> None:
        if self._fail_with is not None:
            raise self._fail_with

    def _now(self) -> float:
        return self._clock()

    def _purge_expired(self, key: str, now: float) -> None:
        entry = self._strings.get(key)
        if entry is not None and entry[1] is not None and now >= entry[1]:
            self._strings.pop(key, None)
        otp = self._otps.get(key)
        if otp is not None and now >= otp.expires_at:
            self._otps.pop(key, None)

    async def get(self, key: str) -> str | None:
        async with self._lock:
            self._check_available()
            self._purge_expired(key, self._now())
            entry = self._strings.get(key)
            return entry[0] if entry is not None else None

    async def set(
        self,
        key: str,
        value: str,
        *,
        ex: int | None = None,
        px: int | None = None,
        nx: bool = False,
    ) -> bool:
        if ex is not None and px is not None:
            raise ValueError("Specify at most one of 'ex' or 'px'.")
        if ex is not None:
            _validate_positive(ex, "ex")
        if px is not None:
            _validate_positive(px, "px")
        async with self._lock:
            self._check_available()
            now = self._now()
            self._purge_expired(key, now)
            if nx and (key in self._strings or key in self._otps):
                return False
            expires_at: float | None = None
            if ex is not None:
                expires_at = now + float(ex)
            elif px is not None:
                expires_at = now + (float(px) / 1000.0)
            self._otps.pop(key, None)
            self._strings[key] = (value, expires_at)
            return True

    async def delete(self, *keys: str) -> int:
        async with self._lock:
            self._check_available()
            now = self._now()
            removed = 0
            for key in keys:
                self._purge_expired(key, now)
                if key in self._strings:
                    del self._strings[key]
                    removed += 1
                elif key in self._otps:
                    del self._otps[key]
                    removed += 1
            return removed

    async def delete_if_equals(self, key: str, expected_value: str) -> bool:
        async with self._lock:
            self._check_available()
            self._purge_expired(key, self._now())
            entry = self._strings.get(key)
            if entry is not None and hmac.compare_digest(entry[0], expected_value):
                del self._strings[key]
                return True
            return False

    async def ttl(self, key: str) -> int:
        async with self._lock:
            self._check_available()
            now = self._now()
            self._purge_expired(key, now)
            if key in self._strings:
                expires_at = self._strings[key][1]
            elif key in self._otps:
                expires_at = self._otps[key].expires_at
            else:
                return -2
            if expires_at is None:
                return -1
            return max(0, math.ceil(expires_at - now))

    async def incr_with_ttl(self, key: str, *, ttl_seconds: int) -> int:
        _validate_positive(ttl_seconds, "ttl_seconds")
        async with self._lock:
            self._check_available()
            now = self._now()
            self._purge_expired(key, now)
            entry = self._strings.get(key)
            if entry is None:
                count = 1
                expires_at: float | None = now + float(ttl_seconds)
            else:
                count = int(entry[0]) + 1
                expires_at = entry[1] if entry[1] is not None else now + float(ttl_seconds)
            self._strings[key] = (str(count), expires_at)
            return count

    async def otp_store(
        self,
        key: str,
        *,
        digest_hex: str,
        ttl_seconds: int,
        max_attempts: int,
    ) -> bool:
        if not digest_hex:
            raise ValueError("digest_hex must be non-empty.")
        _validate_positive(ttl_seconds, "ttl_seconds")
        _validate_positive(max_attempts, "max_attempts")
        async with self._lock:
            self._check_available()
            now = self._now()
            self._strings.pop(key, None)
            self._otps[key] = _OtpEntry(
                digest_hex=digest_hex,
                attempts=0,
                max_attempts=max_attempts,
                expires_at=now + float(ttl_seconds),
            )
            return True

    async def otp_consume(self, key: str, *, candidate_digest_hex: str) -> OtpConsumeResult:
        async with self._lock:
            self._check_available()
            now = self._now()
            self._purge_expired(key, now)
            entry = self._otps.get(key)
            if entry is None:
                return OtpConsumeResult(
                    status="expired", attempts=0, max_attempts=0, remaining_attempts=0
                )
            if entry.attempts >= entry.max_attempts:
                return OtpConsumeResult(
                    status="exhausted",
                    attempts=entry.attempts,
                    max_attempts=entry.max_attempts,
                    remaining_attempts=0,
                )
            # Increment attempts atomically before comparison so errors still consume budget.
            entry.attempts += 1
            remaining = max(0, entry.max_attempts - entry.attempts)
            matched = hmac.compare_digest(entry.digest_hex, candidate_digest_hex)
            if matched:
                del self._otps[key]
                return OtpConsumeResult(
                    status="ok",
                    attempts=entry.attempts,
                    max_attempts=entry.max_attempts,
                    remaining_attempts=remaining,
                )
            status: OtpStatus = "exhausted" if entry.attempts >= entry.max_attempts else "invalid"
            return OtpConsumeResult(
                status=status,
                attempts=entry.attempts,
                max_attempts=entry.max_attempts,
                remaining_attempts=remaining,
            )

    async def rate_limit_check(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> RateLimitState:
        _validate_non_negative(limit, "limit")
        _validate_positive(window_seconds, "window_seconds")
        async with self._lock:
            self._check_available()
            if limit == 0:
                return RateLimitState(
                    allowed=False, remaining=0, retry_after=window_seconds, count=0, limit=0
                )
            now = self._now()
            self._purge_expired(key, now)
            entry = self._strings.get(key)
            if entry is None:
                count = 1
                expires_at = now + float(window_seconds)
            else:
                count = int(entry[0]) + 1
                expires_at = entry[1] if entry[1] is not None else now + float(window_seconds)
            self._strings[key] = (str(count), expires_at)
            if count <= limit:
                return RateLimitState(
                    allowed=True,
                    remaining=limit - count,
                    retry_after=0,
                    count=count,
                    limit=limit,
                )
            retry_after = max(1, math.ceil(expires_at - now))
            return RateLimitState(
                allowed=False,
                remaining=0,
                retry_after=retry_after,
                count=count,
                limit=limit,
            )

    async def stream_add(
        self,
        stream: str,
        fields: Mapping[str, str],
        *,
        maxlen: int | None = None,
    ) -> str:
        if maxlen is not None:
            _validate_positive(maxlen, "maxlen")
        async with self._lock:
            self._check_available()
            state = self._streams.setdefault(stream, _StreamState())
            ms = int(self._now() * 1000)
            if ms <= state.last_ms:
                state.last_seq += 1
            else:
                state.last_ms = ms
                state.last_seq = 0
            msg_id = f"{state.last_ms}-{state.last_seq}"
            state.entries.append((msg_id, dict(fields)))
            if maxlen is not None:
                while len(state.entries) > maxlen:
                    state.entries.popleft()
                    for group in state.groups.values():
                        if group.last_index > 0:
                            group.last_index -= 1
            return msg_id

    async def stream_read_group(
        self,
        stream: str,
        group: str,
        consumer: str,
        *,
        count: int = 10,
        block_ms: int = 0,
    ) -> list[StreamMessage]:
        _validate_positive(count, "count")
        _validate_non_negative(block_ms, "block_ms")
        deadline = self._now() + (block_ms / 1000.0)
        while True:
            async with self._lock:
                self._check_available()
                state = self._streams.setdefault(stream, _StreamState())
                grp = state.groups.setdefault(group, _GroupState())
                entries = list(state.entries)
                if grp.last_index < len(entries):
                    now = self._now()
                    batch = entries[grp.last_index : grp.last_index + count]
                    grp.last_index += len(batch)
                    messages: list[StreamMessage] = []
                    for msg_id, fields in batch:
                        grp.pending[msg_id] = _PendingEntry(
                            consumer=consumer, delivered_at=now, delivery_count=1
                        )
                        messages.append(
                            StreamMessage(
                                message_id=msg_id,
                                fields=dict(fields),
                                delivery_count=1,
                                idle_ms=0,
                            )
                        )
                    return messages
                if block_ms == 0 or self._now() >= deadline:
                    return []
            await asyncio.sleep(min(0.01, max(0.001, deadline - self._now())))

    async def stream_ack(self, stream: str, group: str, *message_ids: str) -> int:
        async with self._lock:
            self._check_available()
            state = self._streams.get(stream)
            if state is None:
                return 0
            grp = state.groups.get(group)
            if grp is None:
                return 0
            acked = 0
            for msg_id in message_ids:
                if grp.pending.pop(msg_id, None) is not None:
                    acked += 1
            return acked

    async def stream_claim_pending(
        self,
        stream: str,
        group: str,
        consumer: str,
        *,
        min_idle_ms: int,
        count: int = 10,
    ) -> list[StreamMessage]:
        _validate_non_negative(min_idle_ms, "min_idle_ms")
        _validate_positive(count, "count")
        async with self._lock:
            self._check_available()
            state = self._streams.get(stream)
            if state is None:
                return []
            grp = state.groups.get(group)
            if grp is None:
                return []
            now = self._now()
            entry_map = dict(state.entries)
            claimed: list[StreamMessage] = []
            for msg_id, pending in list(grp.pending.items()):
                idle_ms = int((now - pending.delivered_at) * 1000)
                if idle_ms < min_idle_ms:
                    continue
                fields = entry_map.get(msg_id)
                if fields is None:
                    grp.pending.pop(msg_id, None)
                    continue
                pending.consumer = consumer
                pending.delivered_at = now
                pending.delivery_count += 1
                claimed.append(
                    StreamMessage(
                        message_id=msg_id,
                        fields=dict(fields),
                        delivery_count=pending.delivery_count,
                        idle_ms=idle_ms,
                    )
                )
                if len(claimed) >= count:
                    break
            return claimed

    async def publish(self, channel: str, message: str) -> int:
        async with self._lock:
            self._check_available()
            queues = list(self._subscribers.get(channel, ()))
            payload = PubSubMessage(channel=channel, data=message)
            for queue in queues:
                queue.put_nowait(payload)
            return len(queues)

    async def subscribe_messages(self, *channels: str) -> AsyncIterator[PubSubMessage]:
        if not channels:
            raise ValueError("At least one channel is required.")
        queue: asyncio.Queue[PubSubMessage] = asyncio.Queue()
        async with self._lock:
            self._check_available()
            for channel in channels:
                self._subscribers.setdefault(channel, set()).add(queue)
        try:
            while True:
                msg = await queue.get()
                async with self._lock:
                    self._check_available()
                yield msg
        finally:
            async with self._lock:
                for channel in channels:
                    subs = self._subscribers.get(channel)
                    if subs is not None:
                        subs.discard(queue)
                        if not subs:
                            del self._subscribers[channel]

    async def ping(self) -> bool:
        async with self._lock:
            self._check_available()
            return True


class LiveRedisBackend:
    """Async Redis backend wrapping `redis.asyncio` with Lua scripts for atomicity.

    EXTERNAL_VERIFICATION_REQUIRED: live ACL, Lua execution, AOF durability,
    and eviction policy checks must be validated against real Redis instances.
    """

    def __init__(self, client: aioredis.Redis) -> None:
        self._client = client
        self._incr_with_ttl_script = client.register_script(_INCR_WITH_TTL_LUA)
        self._delete_if_equals_script = client.register_script(_DELETE_IF_EQUALS_LUA)
        self._otp_store_script = client.register_script(_OTP_STORE_LUA)
        self._otp_consume_script = client.register_script(_OTP_CONSUME_LUA)
        self._rate_limit_script = client.register_script(_RATE_LIMIT_LUA)

    @classmethod
    def from_url(
        cls,
        url: str,
        *,
        socket_timeout: float = 2.0,
        socket_connect_timeout: float = 2.0,
        max_connections: int = 32,
    ) -> LiveRedisBackend:
        """Create a LiveRedisBackend from a `redis://` or `rediss://` URL."""
        client: aioredis.Redis = aioredis.from_url(
            url,
            decode_responses=True,
            socket_timeout=socket_timeout,
            socket_connect_timeout=socket_connect_timeout,
            max_connections=max_connections,
        )
        return cls(client)

    async def close(self) -> None:
        """Close the underlying async Redis client pool."""
        await self._client.aclose()

    async def get(self, key: str) -> str | None:
        value = await self._client.get(key)
        return _as_str(value) if value is not None else None

    async def set(
        self,
        key: str,
        value: str,
        *,
        ex: int | None = None,
        px: int | None = None,
        nx: bool = False,
    ) -> bool:
        if ex is not None and px is not None:
            raise ValueError("Specify at most one of 'ex' or 'px'.")
        if ex is not None:
            _validate_positive(ex, "ex")
        if px is not None:
            _validate_positive(px, "px")
        result = await self._client.set(key, value, ex=ex, px=px, nx=nx)
        return bool(result)

    async def delete(self, *keys: str) -> int:
        if not keys:
            return 0
        return int(await self._client.delete(*keys))

    async def delete_if_equals(self, key: str, expected_value: str) -> bool:
        result = await self._delete_if_equals_script(keys=[key], args=[expected_value])
        return int(result) == 1

    async def ttl(self, key: str) -> int:
        return int(await self._client.ttl(key))

    async def incr_with_ttl(self, key: str, *, ttl_seconds: int) -> int:
        _validate_positive(ttl_seconds, "ttl_seconds")
        result = await self._incr_with_ttl_script(keys=[key], args=[ttl_seconds])
        return int(result)

    async def otp_store(
        self,
        key: str,
        *,
        digest_hex: str,
        ttl_seconds: int,
        max_attempts: int,
    ) -> bool:
        if not digest_hex:
            raise ValueError("digest_hex must be non-empty.")
        _validate_positive(ttl_seconds, "ttl_seconds")
        _validate_positive(max_attempts, "max_attempts")
        result = await self._otp_store_script(
            keys=[key], args=[digest_hex, max_attempts, ttl_seconds]
        )
        return int(result) == 1

    async def otp_consume(self, key: str, *, candidate_digest_hex: str) -> OtpConsumeResult:
        raw = await self._otp_consume_script(keys=[key], args=[candidate_digest_hex])
        status_raw = _as_str(raw[0])
        attempts = int(raw[1])
        max_attempts = int(raw[2])
        status_map: dict[str, OtpStatus] = {
            "ok": "ok",
            "invalid": "invalid",
            "expired": "expired",
            "exhausted": "exhausted",
        }
        status: OtpStatus = status_map.get(status_raw, "invalid")
        return OtpConsumeResult(
            status=status,
            attempts=attempts,
            max_attempts=max_attempts,
            remaining_attempts=max(0, max_attempts - attempts),
        )

    async def rate_limit_check(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> RateLimitState:
        _validate_non_negative(limit, "limit")
        _validate_positive(window_seconds, "window_seconds")
        raw = await self._rate_limit_script(keys=[key], args=[limit, window_seconds])
        return RateLimitState(
            allowed=int(raw[0]) == 1,
            remaining=int(raw[1]),
            retry_after=int(raw[2]),
            count=int(raw[3]),
            limit=limit,
        )

    async def stream_add(
        self,
        stream: str,
        fields: Mapping[str, str],
        *,
        maxlen: int | None = None,
    ) -> str:
        if maxlen is not None:
            _validate_positive(maxlen, "maxlen")
        payload: dict[Any, Any] = dict(fields)
        msg_id = await self._client.xadd(
            stream, payload, maxlen=maxlen, approximate=maxlen is not None
        )
        return _as_str(msg_id)

    async def stream_read_group(
        self,
        stream: str,
        group: str,
        consumer: str,
        *,
        count: int = 10,
        block_ms: int = 0,
    ) -> list[StreamMessage]:
        _validate_positive(count, "count")
        _validate_non_negative(block_ms, "block_ms")
        try:
            await self._client.xgroup_create(stream, group, id="0-0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise
        block_arg: int | None = block_ms if block_ms > 0 else None
        raw: Any = await self._client.xreadgroup(
            group, consumer, streams={stream: ">"}, count=count, block=block_arg
        )
        messages: list[StreamMessage] = []
        for _stream_name, entries in raw or []:
            for msg_id, fields in entries:
                messages.append(
                    StreamMessage(
                        message_id=_as_str(msg_id),
                        fields={_as_str(k): _as_str(v) for k, v in fields.items()},
                    )
                )
        return messages

    async def stream_ack(self, stream: str, group: str, *message_ids: str) -> int:
        if not message_ids:
            return 0
        return int(await self._client.xack(stream, group, *message_ids))

    async def stream_claim_pending(
        self,
        stream: str,
        group: str,
        consumer: str,
        *,
        min_idle_ms: int,
        count: int = 10,
    ) -> list[StreamMessage]:
        _validate_non_negative(min_idle_ms, "min_idle_ms")
        _validate_positive(count, "count")
        raw = await self._client.xautoclaim(
            stream, group, consumer, min_idle_time=min_idle_ms, start_id="0-0", count=count
        )
        claimed_entries = raw[1] if raw and len(raw) > 1 else []
        messages: list[StreamMessage] = []
        for msg_id, fields in claimed_entries:
            if fields is None:
                continue
            messages.append(
                StreamMessage(
                    message_id=_as_str(msg_id),
                    fields={_as_str(k): _as_str(v) for k, v in fields.items()},
                )
            )
        return messages

    async def publish(self, channel: str, message: str) -> int:
        return int(await self._client.publish(channel, message))

    async def subscribe_messages(self, *channels: str) -> AsyncIterator[PubSubMessage]:
        if not channels:
            raise ValueError("At least one channel is required.")
        pubsub = self._client.pubsub()
        await pubsub.subscribe(*channels)
        try:
            async for raw in pubsub.listen():
                if raw.get("type") != "message":
                    continue
                yield PubSubMessage(
                    channel=_as_str(raw["channel"]),
                    data=_as_str(raw["data"]),
                )
        finally:
            await pubsub.unsubscribe(*channels)
            await pubsub.aclose()

    async def ping(self) -> bool:
        return bool(await self._client.ping())
