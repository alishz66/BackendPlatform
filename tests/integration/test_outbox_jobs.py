"""Integration tests for outbox/relay, consumer inbox/DLQ, jobs, scheduler, and 0005_jobs."""

from __future__ import annotations

import asyncio
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Integer, String, create_engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from cache.backends import InMemoryRedisBackend
from cache.clients import RedisControlClient
from cache.namespace import KeyNamespace
from database.models import InboxEvent, OutboxEvent
from events import (
    DeadLetterJob,
    EventConsumer,
    OutboxPublisher,
    OutboxRelay,
    ScheduledJobRecord,
    SequenceCounter,
)
from jobs import JobsService, JobWorker, WorkerConfig
from platform_core.errors import ServiceUnavailableError, ValidationAppError
from platform_core.ports import JobsReadPort
from platform_db import Base, DatabaseConfig, DatabaseManager
from platform_jobs import (
    STREAM_CORE,
    STREAM_STORAGE_DERIVATIVES,
    STREAM_STORAGE_SCAN,
    EnvelopeValidationError,
    EventEnvelope,
    RetryBudget,
    RetryPolicy,
    compute_backoff_seconds,
    remaining_attempts,
    resolve_stream_for_topic,
    should_retry,
)
from scheduler import DistributedScheduler

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"


class _FakeClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> datetime:
        self.current = self.current + timedelta(seconds=seconds)
        return self.current


class _FakeMonoClock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def _sqlite_url(tmp_path: Path, filename: str = "jobs.db") -> str:
    return f"sqlite+aiosqlite:///{(tmp_path / filename).as_posix()}"


def _alembic_config(db_url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


async def _migrate_head(db_url: str) -> None:
    await asyncio.to_thread(command.upgrade, _alembic_config(db_url), "head")


def _make_redis(
    mono_clock: _FakeMonoClock | None = None,
) -> tuple[InMemoryRedisBackend, RedisControlClient]:
    backend = InMemoryRedisBackend(clock=mono_clock if mono_clock is not None else _FakeMonoClock())
    ns = KeyNamespace(env="test", app_id="core")
    client = RedisControlClient(backend, ns, hmac_secret=b"test-secret-bytes-32-chars-min!!")
    return backend, client


def test_alembic_jobs_single_head_and_roundtrip(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path, "alembic_jobs.db")
    cfg = _alembic_config(db_url)
    script = ScriptDirectory.from_config(cfg)

    heads = script.get_heads()
    assert len(heads) == 1
    assert heads[0] == "0005_jobs"

    jobs_rev = script.get_revision("0005_jobs")
    assert jobs_rev is not None
    assert jobs_rev.down_revision == "0004_admin"
    assert "jobs" in jobs_rev.branch_labels

    job_tables = {"event_sequences", "dead_letter_jobs", "scheduled_jobs"}
    command.upgrade(cfg, "head")

    sync_engine = create_engine(db_url.replace("sqlite+aiosqlite://", "sqlite://"))
    try:
        with sync_engine.connect() as conn:
            assert job_tables <= set(inspect(conn).get_table_names())

        command.downgrade(cfg, "0004_admin")
        with sync_engine.connect() as conn:
            remaining = set(inspect(conn).get_table_names())
            assert remaining.isdisjoint(job_tables)
            assert "app_settings" in remaining

        command.upgrade(cfg, "head")
        with sync_engine.connect() as conn:
            assert job_tables <= set(inspect(conn).get_table_names())
    finally:
        sync_engine.dispose()


def test_event_envelope_strict_serialization_and_routing() -> None:
    now = datetime(2026, 12, 26, 15, 0, 0, tzinfo=UTC)
    env = EventEnvelope(
        schema_version=1,
        event_id="evt-1",
        topic="storage.scan.requested",
        aggregate="file",
        resource_id="file-1",
        seq=3,
        version=2,
        occurred_at=now,
        data={"bytes": 1024, "ok": True},
    )
    raw = env.to_json()
    parsed = EventEnvelope.from_json(raw)
    assert parsed == env

    fields = env.to_stream_fields()
    assert EventEnvelope.from_stream_fields(fields) == env

    tampered = dict(fields)
    tampered["seq"] = "99"
    with pytest.raises(EnvelopeValidationError, match="mismatch"):
        EventEnvelope.from_stream_fields(tampered)

    # Reject duplicate keys, NaN, unknown fields, and naive datetime.
    dup_json = (
        '{"schema_version":1,"event_id":"e1","event_id":"e2","topic":"t",'
        '"aggregate":"a","resource_id":"r","seq":1,"version":1,'
        '"occurred_at":"2026-12-26T15:00:00Z","data":{}}'
    )
    with pytest.raises(EnvelopeValidationError, match="Duplicate JSON key"):
        EventEnvelope.from_json(dup_json)

    nan_json = raw.replace("1024", "NaN")
    with pytest.raises(EnvelopeValidationError, match="Non-finite"):
        EventEnvelope.from_json(nan_json)

    with pytest.raises(EnvelopeValidationError, match="Unexpected"):
        EventEnvelope.from_mapping({**env.to_canonical_dict(), "extra_field": 1})

    with pytest.raises(ValueError, match="Naive datetime"):
        EventEnvelope(
            event_id="e-naive",
            topic="t",
            aggregate="a",
            resource_id="r",
            seq=1,
            occurred_at=datetime(2026, 12, 26, 15, 0, 0),
        )

    assert resolve_stream_for_topic("storage.scan.requested") == STREAM_STORAGE_SCAN
    assert resolve_stream_for_topic("file.derivative.thumb") == STREAM_STORAGE_DERIVATIVES
    assert resolve_stream_for_topic("payment.paid") == STREAM_CORE
    assert (
        resolve_stream_for_topic("custom.topic", {"custom.topic": "jobs:custom"})
        == "jobs:custom"
    )


def test_retry_backoff_and_budget() -> None:
    policy = RetryPolicy(
        max_attempts=3,
        base_delay_seconds=2.0,
        max_delay_seconds=5.0,
        jitter_ratio=0.25,
    )
    assert should_retry(1, policy) is True
    assert should_retry(2, policy) is True
    assert should_retry(3, policy) is False
    assert remaining_attempts(1, policy) == 2
    assert remaining_attempts(5, policy) == 0

    rng = random.Random(42)
    d1 = compute_backoff_seconds(1, policy, rng=rng)
    d2 = compute_backoff_seconds(2, policy, rng=rng)
    d3 = compute_backoff_seconds(10, policy, rng=rng)
    assert 1.5 <= d1 <= 2.0
    assert 3.0 <= d2 <= 4.0
    assert 3.75 <= d3 <= 5.0

    mono = _FakeMonoClock(100.0)
    budget = RetryBudget(
        window_seconds=10.0,
        max_retry_ratio=0.5,
        min_retries_per_window=1,
        clock=mono,
    )
    assert budget.can_retry() is True
    budget.record_retry()
    budget.record_attempt()
    assert budget.can_retry() is False
    budget.record_attempt()
    budget.record_attempt()
    budget.record_attempt()
    assert budget.can_retry() is True
    mono.value = 120.0
    assert budget.can_retry() is True


async def test_outbox_atomic_commit_rollback_and_persistent_monotonic_seq(tmp_path: Path) -> None:
    class _DomainWidget(Base):
        __tablename__ = "test_widgets_t31"
        id: Mapped[str] = mapped_column(String(64), primary_key=True)
        name: Mapped[str] = mapped_column(String(128), nullable=False)

    db_url = _sqlite_url(tmp_path, "outbox_seq.db")
    await _migrate_head(db_url)
    clock = _FakeClock(datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC))
    publisher = OutboxPublisher(clock=clock)

    mgr1 = DatabaseManager(DatabaseConfig(url=db_url))
    try:
        async with mgr1.engine.begin() as conn:
            await conn.run_sync(lambda c: _DomainWidget.__table__.create(c, checkfirst=True))

        # Rollback discards domain state, outbox event, AND sequence increment atomically.
        async with mgr1.session_factory() as session:
            session.add(_DomainWidget(id="w-rolled", name="temp"))
            env_rb = await publisher.publish(
                session,
                topic="file.uploaded",
                aggregate="file",
                resource_id="res-1",
                data={"step": 0},
            )
            assert env_rb.seq == 1
            await session.rollback()

        async with mgr1.session_factory() as session:
            assert await session.get(_DomainWidget, "w-rolled") is None
            assert (await session.scalars(select(OutboxEvent))).all() == []
            assert (await session.scalars(select(SequenceCounter))).all() == []

        # Atomic commit writes domain state + seq 1, 2 for res-1 and seq 1 for res-2.
        async with mgr1.session_factory() as session:
            session.add(_DomainWidget(id="w-1", name="committed"))
            e1 = await publisher.publish(
                session, topic="file.uploaded", aggregate="file", resource_id="res-1", data={"n": 1}
            )
            e2 = await publisher.publish(
                session, topic="file.uploaded", aggregate="file", resource_id="res-1", data={"n": 2}
            )
            e_other = await publisher.publish(
                session, topic="file.uploaded", aggregate="file", resource_id="res-2", data={"n": 1}
            )
            await session.commit()
        assert (e1.seq, e2.seq, e_other.seq) == (1, 2, 1)
    finally:
        await mgr1.dispose()
        Base.metadata.remove(_DomainWidget.__table__)

    # Simulate full process restart + brand-new empty Redis failover: seq continues at 3 (SC-13).
    mgr2 = DatabaseManager(DatabaseConfig(url=db_url))
    _backend2, redis2 = _make_redis()
    try:
        async with mgr2.session_factory() as session:
            e3 = await publisher.publish(
                session, topic="file.uploaded", aggregate="file", resource_id="res-1", data={"n": 3}
            )
            await session.commit()
        assert e3.seq == 3

        relay = OutboxRelay(
            mgr2.session_factory,
            redis2,
            topic_stream_map={"file.uploaded": STREAM_STORAGE_SCAN},
            clock=clock,
        )
        stats = await relay.relay_batch()
        assert (stats.fetched, stats.published, stats.failed) == (4, 4, 0)

        msgs = await redis2.stream_read_group(STREAM_STORAGE_SCAN, "g1", "c1", count=10)
        seqs = [EventEnvelope.from_stream_fields(m.fields).seq for m in msgs]
        assert seqs == [1, 2, 1, 3]
    finally:
        await mgr2.dispose()


async def test_outbox_relay_backoff_on_redis_outage(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path, "relay_outage.db")
    await _migrate_head(db_url)
    clock = _FakeClock(datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC))
    backend, redis = _make_redis()
    mgr = DatabaseManager(DatabaseConfig(url=db_url))
    publisher = OutboxPublisher(clock=clock)
    relay = OutboxRelay(
        mgr.session_factory,
        redis,
        retry_policy=RetryPolicy(
            max_attempts=3,
            base_delay_seconds=5.0,
            max_delay_seconds=20.0,
            jitter_ratio=0.0,
        ),
        clock=clock,
    )
    try:
        async with mgr.session_factory() as session:
            await publisher.publish(
                session,
                topic="payment.paid",
                aggregate="payment",
                resource_id="p-1",
                data={"irr": 1000},
            )
            await session.commit()

        backend.set_failure(ConnectionError("redis down"))
        s1 = await relay.relay_batch()
        assert (s1.fetched, s1.published, s1.failed) == (1, 0, 1)

        # Immediately retrying respects next_attempt_at backoff.
        backend.set_failure(None)
        s2 = await relay.relay_batch()
        assert (s2.fetched, s2.published, s2.failed) == (0, 0, 0)

        # After backoff window elapses, relay publishes successfully.
        clock.advance(5.0)
        s3 = await relay.relay_batch()
        assert (s3.fetched, s3.published, s3.failed) == (1, 1, 0)
    finally:
        await mgr.dispose()


async def test_consumer_crash_before_ack_deduplicates_via_inbox(tmp_path: Path) -> None:
    class _SideEffect(Base):
        __tablename__ = "test_effects_t31"
        id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
        event_id: Mapped[str] = mapped_column(String(64), nullable=False)

    db_url = _sqlite_url(tmp_path, "crash_ack.db")
    await _migrate_head(db_url)
    clock = _FakeClock(datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC))
    mono = _FakeMonoClock(10.0)
    _backend, redis = _make_redis(mono)
    mgr = DatabaseManager(DatabaseConfig(url=db_url))
    publisher = OutboxPublisher(clock=clock)
    relay = OutboxRelay(mgr.session_factory, redis, clock=clock)

    invocations = 0

    async def apply_effect(env: EventEnvelope, session: Any) -> None:
        nonlocal invocations
        invocations += 1
        session.add(_SideEffect(event_id=env.event_id))

    class _CrashBeforeAckRedis(RedisControlClient):
        def __init__(self, inner: RedisControlClient) -> None:
            self._inner = inner

        async def stream_read_group(self, *args: Any, **kwargs: Any) -> Any:
            return await self._inner.stream_read_group(*args, **kwargs)

        async def stream_claim_pending(self, *args: Any, **kwargs: Any) -> Any:
            return await self._inner.stream_claim_pending(*args, **kwargs)

        async def stream_ack(self, *args: Any, **kwargs: Any) -> int:
            raise RuntimeError("simulated crash before Redis ACK")

    try:
        async with mgr.engine.begin() as conn:
            await conn.run_sync(lambda c: _SideEffect.__table__.create(c, checkfirst=True))

        async with mgr.session_factory() as session:
            env = await publisher.publish(
                session, topic="order.noop", aggregate="order", resource_id="r-1", data={"ok": True}
            )
            await session.commit()
        await relay.relay_batch()

        # Worker 1 commits inbox + side effect inside one TX, then crashes before ACK.
        crashing_consumer = EventConsumer(
            consumer_name="effect-worker",
            stream_name=STREAM_CORE,
            group_name="effect-group",
            consumer_id="worker-1",
            session_factory=mgr.session_factory,
            redis_control=_CrashBeforeAckRedis(redis),
            handler=apply_effect,
            clock=clock,
        )
        with pytest.raises(RuntimeError, match="simulated crash before Redis ACK"):
            await crashing_consumer.consume_batch(count=10)

        assert invocations == 1

        # Advance idle clock past claim threshold; worker 2 claims un-ACKed PEL entry.
        mono.value += 60.0
        healthy_consumer = EventConsumer(
            consumer_name="effect-worker",
            stream_name=STREAM_CORE,
            group_name="effect-group",
            consumer_id="worker-2",
            session_factory=mgr.session_factory,
            redis_control=redis,
            handler=apply_effect,
            clock=clock,
            min_idle_claim_ms=30_000,
        )
        claimed = await healthy_consumer.claim_and_process_pending(count=10)
        assert len(claimed) == 1
        assert claimed[0].event_id == env.event_id
        assert claimed[0].status == "duplicate"
        assert invocations == 1

        async with mgr.session_factory() as session:
            effects = list((await session.scalars(select(_SideEffect))).all())
            inbox_rows = list((await session.scalars(select(InboxEvent))).all())
            assert len(effects) == 1
            assert len(inbox_rows) == 1

        # PEL is now empty after ACK.
        assert await healthy_consumer.claim_and_process_pending(min_idle_ms=0) == []
    finally:
        await mgr.dispose()
        Base.metadata.remove(_SideEffect.__table__)


async def test_handler_integrity_error_is_not_misclassified_as_duplicate(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path, "handler_integrity.db")
    await _migrate_head(db_url)
    clock = _FakeClock(datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC))
    _backend, redis = _make_redis()
    mgr = DatabaseManager(DatabaseConfig(url=db_url))
    publisher = OutboxPublisher(clock=clock)
    relay = OutboxRelay(mgr.session_factory, redis, clock=clock)

    async def bad_handler(_env: EventEnvelope, _session: Any) -> None:
        raise IntegrityError("INSERT", {}, Exception("domain constraint violation"))

    try:
        async with mgr.session_factory() as session:
            await publisher.publish(
                session, topic="core.check", aggregate="core", resource_id="x-1", data={}
            )
            await session.commit()
        await relay.relay_batch()

        consumer = EventConsumer(
            consumer_name="integrity-worker",
            stream_name=STREAM_CORE,
            group_name="g1",
            consumer_id="c1",
            session_factory=mgr.session_factory,
            redis_control=redis,
            handler=bad_handler,
            retry_policy=RetryPolicy(max_attempts=1, base_delay_seconds=0.1, max_delay_seconds=1.0),
            clock=clock,
        )
        results = await consumer.consume_batch()
        assert len(results) == 1
        assert results[0].status == "dead_lettered"
        async with mgr.session_factory() as session:
            assert (await session.scalars(select(InboxEvent))).all() == []
            dlq_rows = list((await session.scalars(select(DeadLetterJob))).all())
            assert len(dlq_rows) == 1
    finally:
        await mgr.dispose()


async def test_dlq_routing_redaction_jobs_port_and_retry_recovery(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path, "dlq_jobs.db")
    await _migrate_head(db_url)
    clock = _FakeClock(datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC))
    mono = _FakeMonoClock(0.0)
    _backend, redis = _make_redis(mono)
    mgr = DatabaseManager(DatabaseConfig(url=db_url))
    publisher = OutboxPublisher(clock=clock)
    relay = OutboxRelay(mgr.session_factory, redis, clock=clock)

    fail_mode = True
    processed_ids: list[str] = []

    async def flaky_handler(env: EventEnvelope, _session: Any) -> None:
        if fail_mode:
            raise ValueError("upstream failed with Bearer super-secret-token-value")
        processed_ids.append(env.event_id)

    try:
        async with mgr.session_factory() as session:
            env = await publisher.publish(
                session,
                topic="storage.scan.requested",
                aggregate="file",
                resource_id="f-1",
                data={"size": 10},
            )
            await session.commit()
        await relay.relay_batch()

        consumer = EventConsumer(
            consumer_name="scanner",
            stream_name=STREAM_STORAGE_SCAN,
            group_name="scan-grp",
            consumer_id="scan-1",
            session_factory=mgr.session_factory,
            redis_control=redis,
            handler=flaky_handler,
            retry_policy=RetryPolicy(max_attempts=3, base_delay_seconds=0.1, max_delay_seconds=1.0),
            clock=clock,
            min_idle_claim_ms=1000,
        )
        r1 = await consumer.consume_batch()
        assert len(r1) == 1 and r1[0].status == "retried" and r1[0].attempts == 1

        mono.value += 2.0
        r2 = await consumer.claim_and_process_pending()
        assert len(r2) == 1 and r2[0].status == "retried" and r2[0].attempts == 2

        mono.value += 2.0
        r3 = await consumer.claim_and_process_pending()
        assert len(r3) == 1 and r3[0].status == "dead_lettered" and r3[0].attempts == 3
        assert "super-secret-token-value" not in (r3[0].error or "")
        assert "[REDACTED]" in (r3[0].error or "")

        # Surface via JobsReadPort with pagination, limit clamping, and malformed payload DLQ.
        await redis.stream_add(STREAM_STORAGE_SCAN, {"envelope": "{bad-json"})
        malformed_res = await consumer.consume_batch()
        assert len(malformed_res) == 1 and malformed_res[0].status == "dead_lettered"

        jobs_service = JobsService(mgr.session_factory, redis_control=redis, clock=clock)
        assert isinstance(jobs_service, JobsReadPort)

        page1 = await jobs_service.list_jobs(status="failed", limit=1)
        assert len(page1["items"]) == 1
        assert page1["next_cursor"] is not None

        page2 = await jobs_service.list_jobs(
            status="failed",
            limit=999,
            cursor=page1["next_cursor"],
        )
        assert len(page2["items"]) == 1
        assert page2["next_cursor"] is None

        with pytest.raises(ValidationAppError):
            await jobs_service.list_jobs(cursor="bad-cursor")

        # Retry recovery re-enqueues original event and processes it successfully once healthy.
        dlq_items = (await jobs_service.list_dead_letters(state="dead_letter"))["items"]
        target = next(item for item in dlq_items if item["event_id"] == env.event_id)
        fail_mode = False
        assert await jobs_service.retry_dead_letter(target["dlq_id"]) is True
        assert await jobs_service.retry_dead_letter(target["dlq_id"]) is False

        recovered = await consumer.consume_batch()
        assert len(recovered) == 1 and recovered[0].status == "processed"
        assert processed_ids == [env.event_id]

        # Test no-Redis fallback failure when outbox row is missing.
        malformed_item = next(item for item in dlq_items if item["event_id"] != env.event_id)
        jobs_no_redis = JobsService(mgr.session_factory, redis_control=None, clock=clock)
        with pytest.raises(ServiceUnavailableError):
            await jobs_no_redis.retry_dead_letter(malformed_item["dlq_id"])
    finally:
        await mgr.dispose()


async def test_scheduler_concurrent_acquire_lease_recovery_renewal_cancel_and_backoff(
    tmp_path: Path,
) -> None:
    db_url = _sqlite_url(tmp_path, "scheduler.db")
    await _migrate_head(db_url)
    clock = _FakeClock(datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC))
    mgr = DatabaseManager(DatabaseConfig(url=db_url))

    try:
        # 1) Concurrent acquire race across 8 workers -> exactly 1 winner.
        schedulers = [
            DistributedScheduler(
                worker_id=f"worker-{i}",
                session_factory=mgr.session_factory,
                clock=clock,
                default_lease_seconds=30,
            )
            for i in range(8)
        ]
        await schedulers[0].ensure_registered("orphan-gc", interval_sec=60)
        outcomes = await asyncio.gather(
            *(s.try_acquire_lease("orphan-gc", lease_seconds=30) for s in schedulers)
        )
        assert outcomes.count(True) == 1

        winner = schedulers[outcomes.index(True)]
        loser = schedulers[outcomes.index(False)]

        # 2) Active lease cannot be taken over before expiry.
        assert await loser.try_acquire_lease("orphan-gc", lease_seconds=30) is False

        # 3) Lease renewal extends lease_until for owner only.
        clock.advance(20.0)
        assert await loser.renew_lease("orphan-gc", lease_seconds=30) is False
        assert await winner.renew_lease("orphan-gc", lease_seconds=30) is True

        # 4) Expired lease recovered by secondary worker.
        clock.advance(31.0)
        assert await loser.try_acquire_lease("orphan-gc", lease_seconds=30) is True
        async with mgr.session_factory() as session:
            row = await session.get(ScheduledJobRecord, "orphan-gc")
            assert row is not None and row.lease_owner == loser.worker_id
        assert await loser.release_success("orphan-gc", interval_sec=60) is True

        # 5) Graceful cancellation releases lease back to idle cleanly.
        entered = asyncio.Event()

        async def slow_job() -> None:
            entered.set()
            await asyncio.sleep(30)

        spec_cancel = winner.register(
            "slow-job",
            interval_sec=30,
            handler=slow_job,
            lease_seconds=10,
        )
        task = asyncio.create_task(winner.run_job_once(spec_cancel))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        async with mgr.session_factory() as session:
            row_cancel = await session.get(ScheduledJobRecord, "slow-job")
            assert row_cancel is not None
            assert row_cancel.state == "idle"
            assert row_cancel.lease_owner is None
            assert row_cancel.attempts == 0

        # 6) Failure backoff transitions idle -> retrying -> failed.
        async def always_fail() -> None:
            raise RuntimeError("boom password=secret123")

        spec_fail = winner.register(
            "flaky-cron",
            interval_sec=60,
            handler=always_fail,
            lease_seconds=10,
            retry_policy=RetryPolicy(
                max_attempts=2,
                base_delay_seconds=5.0,
                max_delay_seconds=20.0,
                jitter_ratio=0.0,
            ),
        )
        assert await winner.run_job_once(spec_fail) is True
        async with mgr.session_factory() as session:
            r1 = await session.get(ScheduledJobRecord, "flaky-cron")
            assert r1 is not None and r1.state == "retrying" and r1.attempts == 1
            assert "secret123" not in (r1.last_error or "")

        assert await winner.run_job_once(spec_fail) is False  # backoff not elapsed yet
        clock.advance(5.0)
        assert await winner.run_job_once(spec_fail) is True
        async with mgr.session_factory() as session:
            r2 = await session.get(ScheduledJobRecord, "flaky-cron")
            assert r2 is not None and r2.state == "failed" and r2.attempts == 2
    finally:
        await mgr.dispose()


async def test_job_worker_run_once_end_to_end(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path, "worker_e2e.db")
    await _migrate_head(db_url)
    clock = _FakeClock(datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC))
    _backend, redis = _make_redis()
    mgr = DatabaseManager(DatabaseConfig(url=db_url))

    seen_events: list[str] = []
    cron_runs = 0

    async def handle_event(env: EventEnvelope, _session: Any) -> None:
        seen_events.append(env.event_id)

    async def run_cron() -> None:
        nonlocal cron_runs
        cron_runs += 1

    try:
        publisher = OutboxPublisher(clock=clock)
        async with mgr.session_factory() as session:
            env = await publisher.publish(
                session,
                topic="file.uploaded",
                aggregate="file",
                resource_id="f-99",
                data={"k": "v"},
            )
            await session.commit()

        relay = OutboxRelay(mgr.session_factory, redis, clock=clock)
        consumer = EventConsumer(
            consumer_name="e2e-consumer",
            stream_name=STREAM_CORE,
            group_name="e2e-grp",
            consumer_id="e2e-1",
            session_factory=mgr.session_factory,
            redis_control=redis,
            handler=handle_event,
            clock=clock,
        )
        scheduler = DistributedScheduler(
            worker_id="e2e-worker",
            session_factory=mgr.session_factory,
            clock=clock,
        )
        scheduler.register("heartbeat", interval_sec=60, handler=run_cron)

        worker = JobWorker(
            relay=relay,
            consumers=[consumer],
            scheduler=scheduler,
            config=WorkerConfig(poll_interval_seconds=0.05, max_iterations=1),
        )
        result = await worker.run_once()
        assert result.relay.published == 1
        assert result.consumed == 1
        assert result.claimed == 0
        assert result.scheduled == ("heartbeat",)
        assert seen_events == [env.event_id]
        assert cron_runs == 1

        # Verify run_forever respects max_iterations and exits cleanly.
        await worker.run_forever()
    finally:
        await mgr.dispose()
