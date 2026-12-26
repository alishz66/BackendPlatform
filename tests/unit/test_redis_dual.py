"""Unit tests for dual Redis layer (T-1.3 / ADR-02)."""

from __future__ import annotations

import asyncio
import random
from typing import Any

import pytest

from cache import (
    BANNED_REDIS_COMMANDS,
    CacheHealthCheck,
    ControlHealthCheck,
    InMemoryRedisBackend,
    KeyNamespace,
    LiveRedisBackend,
    RedisBackend,
    RedisCacheClient,
    RedisControlClient,
    cache_health,
    control_health,
    generate_redis_acl_rule,
)
from platform_core.errors import ServiceUnavailableError
from platform_core.ports import HealthCheckPort


class FakeClock:
    """Deterministic monotonic clock for TTL and idle-time tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _StubScript:
    def __init__(self, body: str) -> None:
        self.body = body

    async def __call__(self, *, keys: list[str], args: list[Any]) -> Any:
        return ["ok", 1, 1]


class _StubAsyncRedis:
    def __init__(self) -> None:
        self.scripts: list[str] = []

    def register_script(self, script: str) -> _StubScript:
        self.scripts.append(script)
        return _StubScript(script)


def _make_control(
    backend: InMemoryRedisBackend,
    *,
    env: str = "test",
    app_id: str = "app_a",
    secret: str = "unit-test-hmac-secret-not-for-prod",
) -> RedisControlClient:
    return RedisControlClient(
        backend,
        KeyNamespace(env=env, app_id=app_id),
        hmac_secret=secret,
        default_otp_ttl_seconds=60,
        default_otp_max_attempts=3,
        default_ws_ticket_ttl_seconds=30,
    )


def test_namespace_validation_and_acl_policy() -> None:
    ns = KeyNamespace(env="prod", app_id="core_app")
    assert ns.prefix == "prod:core_app:v4:"
    assert ns.acl_pattern == "prod:core_app:v4:*"
    assert ns.key("otp:sms:abc") == "prod:core_app:v4:otp:sms:abc"

    for bad in ("", "app:other", "app*", "app?", "app[1]", "app space", "app\nbad"):
        with pytest.raises(ValueError):
            KeyNamespace(env="prod", app_id=bad)
        with pytest.raises(ValueError):
            KeyNamespace(env=bad, app_id="core_app")

    for bad_key in ("", ":lead", "trail:", "a::b", "foo*", "foo bar", "a\x00b"):
        with pytest.raises(ValueError):
            ns.key(bad_key)

    cache_acl = generate_redis_acl_rule("core_app", "prod", role="cache")
    control_acl = generate_redis_acl_rule("core_app", "prod", role="control")

    assert "~prod:core_app:v4:*" in cache_acl
    assert "~prod:core_app:v4:*" in control_acl
    assert "&prod:core_app:v4:*" in control_acl
    assert "+@stream" not in cache_acl
    assert "+@stream" in control_acl
    assert "+@pubsub" in control_acl
    assert "+EVAL" in control_acl
    for banned in BANNED_REDIS_COMMANDS:
        assert f"-{banned}" in cache_acl
        assert f"-{banned}" in control_acl
    assert cache_acl.index("+@read") < cache_acl.index("-KEYS")
    assert control_acl.index("+EVAL") < control_acl.index("-SCRIPT")

    with pytest.raises(ValueError):
        generate_redis_acl_rule("core_app", "prod", role="cache", password_placeholder="bad\npass")


async def test_protocols_and_live_backend_stub() -> None:
    mem = InMemoryRedisBackend()
    stub_redis = _StubAsyncRedis()
    live = LiveRedisBackend(stub_redis)  # type: ignore[arg-type]
    assert isinstance(mem, RedisBackend)
    assert isinstance(live, RedisBackend)
    assert len(stub_redis.scripts) == 5

    cache = RedisCacheClient(mem, KeyNamespace("test", "app_a"))
    control = _make_control(mem)
    assert isinstance(CacheHealthCheck(cache), HealthCheckPort)
    assert isinstance(ControlHealthCheck(control), HealthCheckPort)


async def test_cache_ttl_jitter_and_expiry() -> None:
    clock = FakeClock()
    backend = InMemoryRedisBackend(clock=clock)
    cache = RedisCacheClient(
        backend,
        KeyNamespace("test", "app_a"),
        default_ttl_seconds=100,
        jitter_ratio=0.2,
        rng=random.Random(42),
    )

    samples = {cache.compute_ttl() for _ in range(30)}
    assert len(samples) > 1
    assert all(100 <= value <= 120 for value in samples)

    assert await cache.set("profile:1", '{"name":"ali"}', ttl_seconds=10) is True
    assert await cache.get("profile:1") == '{"name":"ali"}'
    ttl = await backend.ttl("test:app_a:v4:cache:profile:1")
    assert 10 <= ttl <= 12

    clock.advance(ttl + 0.1)
    assert await cache.get("profile:1") is None


async def test_cache_stampede_single_flight_and_lock_release() -> None:
    backend = InMemoryRedisBackend()
    ns = KeyNamespace("test", "app_a")
    cache = RedisCacheClient(
        backend,
        ns,
        default_ttl_seconds=60,
        jitter_ratio=0.0,
        stampede_lock_ttl_seconds=5,
        stampede_poll_interval_seconds=0.005,
    )
    calls = 0

    async def loader() -> dict[str, int]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.04)
        return {"value": 42}

    results = await asyncio.gather(*(cache.get_or_load("hot:item", loader) for _ in range(20)))
    assert calls == 1
    assert results == [{"value": 42}] * 20
    assert await backend.get(ns.key("fill:hot:item")) is None

    # Safe lock release: mismatched token cannot delete another owner's lock.
    await backend.set(ns.key("fill:other"), "owner-a", ex=5, nx=True)
    assert await backend.delete_if_equals(ns.key("fill:other"), "owner-b") is False
    assert await backend.get(ns.key("fill:other")) == "owner-a"
    assert await backend.delete_if_equals(ns.key("fill:other"), "owner-a") is True

    # Loader exception must release the fill lock immediately.
    async def boom() -> dict[str, int]:
        raise RuntimeError("loader_failed")

    with pytest.raises(RuntimeError, match="loader_failed"):
        await cache.get_or_load("fail:item", boom)
    assert await backend.get(ns.key("fill:fail:item")) is None


async def test_atomic_otp_concurrency_attempts_and_no_raw_storage() -> None:
    clock = FakeClock()
    backend = InMemoryRedisBackend(clock=clock)
    control = _make_control(backend)
    raw_code = "482913"

    await control.store_otp_challenge(
        "login:+989120000000", raw_code, ttl_seconds=60, max_attempts=3
    )
    # Raw OTP code must never exist anywhere in backend storage.
    assert all(raw_code not in entry.digest_hex for entry in backend._otps.values())
    assert all(raw_code not in val for val, _exp in backend._strings.values())

    # 20 concurrent verifies with the correct code -> exactly 1 winner.
    outcomes = await asyncio.gather(
        *(control.verify_otp_challenge("login:+989120000000", raw_code) for _ in range(20))
    )
    winners = [item for item in outcomes if item.ok]
    assert len(winners) == 1
    assert all(item.status == "expired" for item in outcomes if not item.ok)

    # Attempt counter increments on wrong codes until exhausted, blocking even valid code.
    await control.store_otp_challenge("reset:u1", "654321", ttl_seconds=60, max_attempts=3)
    r1 = await control.verify_otp_challenge("reset:u1", "000001")
    r2 = await control.verify_otp_challenge("reset:u1", "000002")
    r3 = await control.verify_otp_challenge("reset:u1", "000003")
    r4 = await control.verify_otp_challenge("reset:u1", "654321")
    assert (r1.status, r1.attempts, r1.remaining_attempts) == ("invalid", 1, 2)
    assert (r2.status, r2.attempts, r2.remaining_attempts) == ("invalid", 2, 1)
    assert (r3.status, r3.attempts, r3.remaining_attempts) == ("exhausted", 3, 0)
    assert r4.status == "exhausted" and r4.ok is False

    # Expiry check.
    await control.store_otp_challenge("exp:u1", "111222", ttl_seconds=10, max_attempts=3)
    clock.advance(10.1)
    expired = await control.verify_otp_challenge("exp:u1", "111222")
    assert expired.status == "expired"


async def test_rate_limiter_cooldown_and_totp_and_circuit_breaker() -> None:
    clock = FakeClock()
    backend = InMemoryRedisBackend(clock=clock)
    control = _make_control(backend)

    # Tuple unpacking: (allowed, remaining, retry_after).
    allowed, remaining, retry_after = await control.check_rate_limit(
        "otp:ip:1.2.3.4", limit=3, window_seconds=10
    )
    assert (allowed, remaining, retry_after) == (True, 2, 0)
    assert await control.check_rate_limit("otp:ip:1.2.3.4", limit=3, window_seconds=10) == (
        True,
        1,
        0,
    )
    assert await control.check_rate_limit("otp:ip:1.2.3.4", limit=3, window_seconds=10) == (
        True,
        0,
        0,
    )
    blocked, rem_blocked, retry_blocked = await control.check_rate_limit(
        "otp:ip:1.2.3.4", limit=3, window_seconds=10
    )
    assert blocked is False
    assert rem_blocked == 0
    assert 1 <= retry_blocked <= 10

    clock.advance(10.1)
    assert (await control.check_rate_limit("otp:ip:1.2.3.4", limit=3, window_seconds=10)).allowed

    # limit=0 strictly denies.
    zero = await control.check_rate_limit("blocked:op", limit=0, window_seconds=30)
    assert (zero.allowed, zero.remaining, zero.retry_after) == (False, 0, 30)

    # Cooldown keys.
    assert await control.acquire_cooldown("sms:+989120000000", cooldown_seconds=60) == (True, 0)
    acquired, cd_retry = await control.acquire_cooldown("sms:+989120000000", cooldown_seconds=60)
    assert acquired is False and 1 <= cd_retry <= 60
    assert await control.get_cooldown_remaining("sms:+989120000000") > 0
    clock.advance(60.1)
    assert await control.get_cooldown_remaining("sms:+989120000000") == 0
    assert await control.acquire_cooldown("sms:+989120000000", cooldown_seconds=60) == (True, 0)

    # TOTP time-step anti-replay.
    assert await control.claim_totp_timestep("admin-1", 59000123, ttl_seconds=90) is True
    assert await control.claim_totp_timestep("admin-1", 59000123, ttl_seconds=90) is False
    assert await control.claim_totp_timestep("admin-1", 59000124, ttl_seconds=90) is True

    # Circuit-breaker counters.
    assert await control.record_circuit_outcome("zarinpal", success=True) == {
        "total": 1,
        "errors": 0,
    }
    assert await control.record_circuit_outcome("zarinpal", success=False) == {
        "total": 2,
        "errors": 1,
    }
    assert await control.get_circuit_counts("zarinpal") == {"total": 2, "errors": 1}
    assert await control.is_circuit_open("zarinpal") is False
    await control.open_circuit("zarinpal", open_seconds=60)
    assert await control.is_circuit_open("zarinpal") is True


async def test_namespace_isolation_between_app_a_and_app_b() -> None:
    backend = InMemoryRedisBackend()
    cache_a = RedisCacheClient(backend, KeyNamespace("prod", "app_a"))
    cache_b = RedisCacheClient(backend, KeyNamespace("prod", "app_b"))
    ctrl_a = _make_control(backend, env="prod", app_id="app_a")
    ctrl_b = _make_control(backend, env="prod", app_id="app_b")

    await cache_a.set("cfg", "value-a")
    assert await cache_b.get("cfg") is None
    await cache_b.invalidate("cfg")
    assert await cache_a.get("cfg") == "value-a"

    await ctrl_a.store_otp_challenge("login:u1", "112233")
    assert (await ctrl_b.verify_otp_challenge("login:u1", "112233")).status == "expired"
    assert (await ctrl_a.verify_otp_challenge("login:u1", "112233")).ok is True

    await ctrl_a.check_rate_limit("login", limit=1, window_seconds=60)
    assert (await ctrl_a.check_rate_limit("login", limit=1, window_seconds=60)).allowed is False
    assert (await ctrl_b.check_rate_limit("login", limit=1, window_seconds=60)).allowed is True

    await ctrl_a.stream_add("jobs:core", {"event": "a"})
    assert await ctrl_b.stream_read_group("jobs:core", "grp", "w1") == []
    assert len(await ctrl_a.stream_read_group("jobs:core", "grp", "w1")) == 1


async def test_cache_outage_degrades_while_control_fails_closed_503() -> None:
    backend = InMemoryRedisBackend()
    cache = RedisCacheClient(backend, KeyNamespace("test", "app_a"))
    control = _make_control(backend)

    # Healthy probes.
    c_ok = await cache_health(cache)
    k_ok = await control_health(control)
    assert (c_ok.ok, c_ok.required) == (True, False)
    assert (k_ok.ok, k_ok.required) == (True, True)

    backend.set_failure(ConnectionError("redis down"))

    # Cache degrades gracefully without raising 503.
    assert await cache.get("k") is None
    assert await cache.set("k", "v") is False
    assert await cache.invalidate("k") is False
    assert await cache.get_or_load("k", lambda: asyncio.sleep(0, result={"db": True})) == {
        "db": True
    }
    c_down = await cache_health(cache)
    assert (c_down.ok, c_down.required) == (False, False)

    # Control fails closed with 503 SERVICE_UNAVAILABLE across critical paths.
    k_down = await control_health(control)
    assert (k_down.ok, k_down.required) == (False, True)

    calls = [
        control.store_otp_challenge("s", "123456"),
        control.verify_otp_challenge("s", "123456"),
        control.check_rate_limit("s", limit=5, window_seconds=10),
        control.acquire_cooldown("s", cooldown_seconds=10),
        control.issue_ws_ticket("t", principal_id="u", session_id="s", audience="app_a"),
        control.consume_ws_ticket("t", principal_id="u", session_id="s", audience="app_a"),
        control.claim_totp_timestep("u", 12345),
        control.stream_add("jobs:core", {"a": "1"}),
        control.publish("events", "payload"),
    ]
    for coro in calls:
        with pytest.raises(ServiceUnavailableError) as exc_info:
            await coro
        assert exc_info.value.status_code == 503
        assert exc_info.value.code == "SERVICE_UNAVAILABLE"

    with pytest.raises(ServiceUnavailableError) as sub_exc:
        async for _msg in control.subscribe_messages("events"):
            break
    assert sub_exc.value.status_code == 503


async def test_streams_consumer_group_ack_claim_and_pubsub() -> None:
    clock = FakeClock()
    backend = InMemoryRedisBackend(clock=clock)
    control = _make_control(backend)

    id1 = await control.stream_add("jobs:core", {"event_id": "e1", "topic": "file.scanned"})
    id2 = await control.stream_add("jobs:core", {"event_id": "e2", "topic": "file.deleted"})
    assert id1 != id2

    msgs = await control.stream_read_group("jobs:core", "workers", "worker-1", count=10)
    assert [m.message_id for m in msgs] == [id1, id2]
    assert await control.stream_read_group("jobs:core", "workers", "worker-1", count=10) == []

    # Ack only the first message; advance clock so second message becomes claimable.
    assert await control.stream_ack("jobs:core", "workers", id1) == 1
    assert await control.stream_ack("jobs:core", "workers", id1) == 0

    assert (
        await control.stream_claim_pending("jobs:core", "workers", "worker-2", min_idle_ms=5000)
        == []
    )
    clock.advance(6.0)
    claimed = await control.stream_claim_pending(
        "jobs:core", "workers", "worker-2", min_idle_ms=5000
    )
    assert [m.message_id for m in claimed] == [id2]
    assert claimed[0].delivery_count == 2
    assert claimed[0].fields["event_id"] == "e2"
    assert await control.stream_ack("jobs:core", "workers", id2) == 1
    assert (
        await control.stream_claim_pending("jobs:core", "workers", "worker-3", min_idle_ms=0) == []
    )

    # Pub/Sub delivery and clean teardown.
    received: list[tuple[str, str]] = []

    async def consumer() -> None:
        async for msg in control.subscribe_messages("control.session_revoked"):
            received.append((msg.channel, msg.data))
            break

    task = asyncio.create_task(consumer())
    await asyncio.sleep(0.01)
    delivered = await control.publish("control.session_revoked", '{"session_id":"sid-1"}')
    assert delivered == 1
    await asyncio.wait_for(task, timeout=1.0)
    assert received == [
        ("test:app_a:v4:channel:control.session_revoked", '{"session_id":"sid-1"}')
    ]


async def test_ws_ticket_single_use_and_strict_binding() -> None:
    backend = InMemoryRedisBackend()
    control = _make_control(backend)
    raw_ticket = "opaque-random-ticket-value-xyz"

    await control.issue_ws_ticket(
        raw_ticket,
        principal_id="user-1",
        session_id="sess-1",
        audience="app_a",
        ttl_seconds=30,
    )
    # Raw ticket must never be stored as key or value.
    assert all(raw_ticket not in key for key in backend._otps)
    assert all(raw_ticket not in entry.digest_hex for entry in backend._otps.values())

    # Valid consume succeeds exactly once.
    assert (
        await control.consume_ws_ticket(
            raw_ticket, principal_id="user-1", session_id="sess-1", audience="app_a"
        )
        is True
    )
    assert (
        await control.consume_ws_ticket(
            raw_ticket, principal_id="user-1", session_id="sess-1", audience="app_a"
        )
        is False
    )

    # Mismatched audience/session/principal fails AND burns the ticket.
    for field, bad_kwargs in (
        ("audience", {"principal_id": "user-1", "session_id": "sess-1", "audience": "app_a-admin"}),
        ("session", {"principal_id": "user-1", "session_id": "sess-2", "audience": "app_a"}),
        ("principal", {"principal_id": "user-2", "session_id": "sess-1", "audience": "app_a"}),
    ):
        ticket = f"ticket-{field}"
        await control.issue_ws_ticket(
            ticket, principal_id="user-1", session_id="sess-1", audience="app_a"
        )
        assert await control.consume_ws_ticket(ticket, **bad_kwargs) is False
        assert (
            await control.consume_ws_ticket(
                ticket, principal_id="user-1", session_id="sess-1", audience="app_a"
            )
            is False
        )
