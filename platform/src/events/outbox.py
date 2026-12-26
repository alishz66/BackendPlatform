"""Transactional OutboxPublisher with DB monotonic seq (SC-13) and OutboxRelay."""

from __future__ import annotations

import json
import logging
import random
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cache.clients import RedisControlClient
from database.models import OutboxEvent
from events.models import SequenceCounter
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_jobs.envelope import (
    CURRENT_SCHEMA_VERSION,
    DEFAULT_TOPIC_STREAM_MAP,
    STREAM_CORE,
    EventEnvelope,
    resolve_stream_for_topic,
)
from platform_jobs.retry import RetryPolicy, compute_next_attempt_at

logger = logging.getLogger("events.outbox")


@dataclass(frozen=True, slots=True)
class RelayStats:
    """Counts produced by a single OutboxRelay batch execution."""

    fetched: int
    published: int
    failed: int


def _dialect_name(session: AsyncSession) -> str:
    bind = session.get_bind()
    return bind.dialect.name.lower() if bind is not None else "sqlite"


async def allocate_next_seq(
    session: AsyncSession,
    *,
    topic: str,
    resource_id: str,
    now: datetime,
) -> int:
    """Atomically increment and return DB-persisted monotonic seq per (topic, resource_id).

    Executes inside the caller's active transaction so sequence allocation commits or
    rolls back atomically alongside domain mutations and outbox rows (SC-13).
    """
    utc_ts = ensure_utc(now)
    table = SequenceCounter.__table__
    dialect = _dialect_name(session)
    insert_fn: Any = postgresql.insert if dialect == "postgresql" else sqlite.insert

    stmt = insert_fn(table).values(
        topic=topic,
        resource_id=resource_id,
        last_seq=1,
        created_at=utc_ts,
        updated_at=utc_ts,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["topic", "resource_id"],
        set_={
            "last_seq": table.c.last_seq + 1,
            "updated_at": utc_ts,
        },
    ).returning(table.c.last_seq)

    result = await session.execute(stmt)
    return int(result.scalar_one())


class OutboxPublisher:
    """Writes versioned EventEnvelopes into the transactional outbox inside caller TX."""

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        schema_version: int = CURRENT_SCHEMA_VERSION,
    ) -> None:
        if schema_version < 1:
            raise ValueError("schema_version must be >= 1.")
        self._clock: Clock = clock or SystemClock()
        self._schema_version = schema_version

    async def publish(
        self,
        session: AsyncSession,
        *,
        topic: str,
        aggregate: str,
        resource_id: str,
        data: Mapping[str, Any],
        event_id: str | None = None,
        version: int = 1,
        schema_version: int | None = None,
        occurred_at: datetime | None = None,
    ) -> EventEnvelope:
        """Persist an outbox event using the caller's session WITHOUT committing."""
        ts = ensure_utc(self._clock.now() if occurred_at is None else occurred_at)
        seq = await allocate_next_seq(
            session,
            topic=topic,
            resource_id=resource_id,
            now=ts,
        )
        envelope = EventEnvelope(
            schema_version=self._schema_version if schema_version is None else schema_version,
            event_id=event_id or uuid.uuid4().hex,
            topic=topic,
            aggregate=aggregate,
            resource_id=resource_id,
            seq=seq,
            version=version,
            occurred_at=ts,
            data=dict(data),
        )
        canonical_payload = json.loads(envelope.to_json())
        record = OutboxEvent(
            event_id=envelope.event_id,
            aggregate=envelope.aggregate,
            resource_id=envelope.resource_id,
            seq=envelope.seq,
            payload_version=envelope.version,
            topic=envelope.topic,
            payload_json=canonical_payload,
            attempts=0,
            next_attempt_at=ts,
            processed_at=None,
            created_at=ts,
            updated_at=ts,
        )
        session.add(record)
        await session.flush()
        return envelope


def reconstruct_envelope(row: OutboxEvent) -> EventEnvelope:
    """Reconstruct a strict EventEnvelope from an OutboxEvent row."""
    payload = row.payload_json
    if isinstance(payload, dict) and "schema_version" in payload and "data" in payload:
        return EventEnvelope.from_mapping(payload)
    raw_data = payload if isinstance(payload, dict) else {"value": payload}
    return EventEnvelope(
        schema_version=CURRENT_SCHEMA_VERSION,
        event_id=row.event_id,
        topic=row.topic,
        aggregate=row.aggregate,
        resource_id=row.resource_id,
        seq=row.seq,
        version=row.payload_version,
        occurred_at=ensure_utc(row.created_at),
        data=raw_data,
    )


class OutboxRelay:
    """Publishes pending committed outbox rows to Redis Control Streams with backoff."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        redis_control: RedisControlClient,
        *,
        topic_stream_map: Mapping[str, str] | None = None,
        default_stream: str = STREAM_CORE,
        retry_policy: RetryPolicy | None = None,
        clock: Clock | None = None,
        batch_size: int = 50,
        stream_maxlen: int | None = 100_000,
        rng: random.Random | None = None,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1.")
        self._session_factory = session_factory
        self._redis = redis_control
        self._topic_stream_map: dict[str, str] = (
            dict(DEFAULT_TOPIC_STREAM_MAP)
            if topic_stream_map is None
            else dict(topic_stream_map)
        )
        self._default_stream = default_stream
        self._retry_policy = retry_policy or RetryPolicy()
        self._clock: Clock = clock or SystemClock()
        self._batch_size = batch_size
        self._stream_maxlen = stream_maxlen
        self._rng = rng

    def resolve_stream(self, topic: str) -> str:
        """Resolve destination Redis Stream name for a topic."""
        return resolve_stream_for_topic(
            topic,
            self._topic_stream_map,
            default_stream=self._default_stream,
        )

    async def relay_batch(self, *, batch_size: int | None = None) -> RelayStats:
        """Fetch due pending outbox rows and publish them to Redis Control Streams."""
        effective_batch = self._batch_size if batch_size is None else batch_size
        if effective_batch < 1:
            raise ValueError("batch_size must be >= 1.")

        now = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            stmt = (
                select(OutboxEvent)
                .where(
                    OutboxEvent.processed_at.is_(None),
                    OutboxEvent.next_attempt_at <= now,
                )
                .order_by(OutboxEvent.next_attempt_at.asc(), OutboxEvent.id.asc())
                .limit(effective_batch)
            )
            if _dialect_name(session) == "postgresql":
                stmt = stmt.with_for_update(skip_locked=True)
            rows = list((await session.scalars(stmt)).all())

        published = 0
        failed = 0
        for row in rows:
            stream_name = self.resolve_stream(row.topic)
            try:
                envelope = reconstruct_envelope(row)
                await self._redis.stream_add(
                    stream_name,
                    envelope.to_stream_fields(),
                    maxlen=self._stream_maxlen,
                )
            except Exception as exc:
                failed += 1
                attempts = int(row.attempts) + 1
                retry_at = compute_next_attempt_at(
                    now,
                    attempts,
                    self._retry_policy,
                    rng=self._rng,
                )
                logger.warning(
                    "outbox_relay_publish_failed",
                    extra={
                        "event_id": row.event_id,
                        "topic": row.topic,
                        "stream": stream_name,
                        "attempts": attempts,
                        "error_type": type(exc).__name__,
                    },
                )
                async with self._session_factory() as session:
                    await session.execute(
                        update(OutboxEvent)
                        .where(OutboxEvent.id == row.id, OutboxEvent.processed_at.is_(None))
                        .values(
                            attempts=attempts,
                            next_attempt_at=retry_at,
                            updated_at=ensure_utc(self._clock.now()),
                        )
                    )
                    await session.commit()
                continue

            mark_ts = ensure_utc(self._clock.now())
            async with self._session_factory() as session:
                await session.execute(
                    update(OutboxEvent)
                    .where(OutboxEvent.id == row.id, OutboxEvent.processed_at.is_(None))
                    .values(processed_at=mark_ts, updated_at=mark_ts)
                )
                await session.commit()
            published += 1

        return RelayStats(fetched=len(rows), published=published, failed=failed)
