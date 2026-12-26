"""Transactional EventConsumer with inbox deduplication, post-commit ACK, and DLQ."""

from __future__ import annotations

import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cache.backends import StreamMessage
from cache.clients import RedisControlClient
from database.models import InboxEvent
from events.models import DeadLetterJob
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_jobs.envelope import EnvelopeValidationError, EventEnvelope
from platform_jobs.retry import RetryBudget, RetryPolicy, compute_backoff_seconds, should_retry
from platform_observability.redaction import redact_string

logger = logging.getLogger("events.consumer")

EventHandler = Callable[[EventEnvelope, AsyncSession], Awaitable[None]]
ConsumeStatus = Literal["processed", "duplicate", "retried", "dead_lettered"]


@dataclass(frozen=True, slots=True)
class ConsumeResult:
    """Outcome of handling a single Redis Stream message."""

    message_id: str
    event_id: str
    status: ConsumeStatus
    attempts: int
    error: str | None = None
    next_retry_delay_seconds: float | None = None


def _sanitize_error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {redact_string(str(exc))}"[:1024]


class EventConsumer:
    """Processes stream messages with same-TX inbox dedup and ACK strictly after commit."""

    def __init__(
        self,
        *,
        consumer_name: str,
        stream_name: str,
        group_name: str,
        consumer_id: str,
        session_factory: async_sessionmaker[AsyncSession],
        redis_control: RedisControlClient,
        handler: EventHandler,
        retry_policy: RetryPolicy | None = None,
        retry_budget: RetryBudget | None = None,
        clock: Clock | None = None,
        min_idle_claim_ms: int = 30_000,
        rng: random.Random | None = None,
    ) -> None:
        if not consumer_name.strip() or not stream_name.strip():
            raise ValueError("consumer_name and stream_name must be non-empty.")
        if not group_name.strip() or not consumer_id.strip():
            raise ValueError("group_name and consumer_id must be non-empty.")
        if min_idle_claim_ms < 0:
            raise ValueError("min_idle_claim_ms must be >= 0.")
        self.consumer_name = consumer_name
        self.stream_name = stream_name
        self.group_name = group_name
        self.consumer_id = consumer_id
        self._session_factory = session_factory
        self._redis = redis_control
        self._handler = handler
        self._retry_policy = retry_policy or RetryPolicy()
        self._retry_budget = retry_budget
        self._clock: Clock = clock or SystemClock()
        self.min_idle_claim_ms = min_idle_claim_ms
        self._rng = rng
        # Tracks retry attempts locally as fallback when Redis XAUTOCLAIM omits delivery count.
        self._attempt_counts: dict[str, int] = {}

    def _next_attempt_number(self, msg: StreamMessage) -> int:
        tracked = self._attempt_counts.get(msg.message_id, 0) + 1
        attempt = max(int(msg.delivery_count), tracked)
        self._attempt_counts[msg.message_id] = attempt
        return attempt

    async def _write_dead_letter(
        self,
        *,
        event_id: str,
        stream_message_id: str,
        topic: str,
        aggregate: str,
        resource_id: str,
        seq: int,
        payload_json: dict[str, Any],
        attempts: int,
        error: str,
    ) -> None:
        now = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            session.add(
                DeadLetterJob(
                    event_id=event_id[:64],
                    consumer_name=self.consumer_name,
                    stream_name=self.stream_name,
                    stream_message_id=stream_message_id[:64],
                    topic=topic[:128],
                    aggregate=aggregate[:64],
                    resource_id=resource_id[:128],
                    seq=max(0, seq),
                    payload_json=payload_json,
                    attempts=max(1, attempts),
                    last_error=error[:1024],
                    state="dead_letter",
                    created_at=now,
                    updated_at=now,
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                # Duplicate DLQ record for the same (consumer_name, event_id) is safe to ignore.
                await session.rollback()

    async def _inbox_exists(self, event_id: str) -> bool:
        async with self._session_factory() as session:
            existing_id = await session.scalar(
                select(InboxEvent.id).where(
                    InboxEvent.consumer_name == self.consumer_name,
                    InboxEvent.event_id == event_id,
                )
            )
            return existing_id is not None

    async def process_message(self, msg: StreamMessage) -> ConsumeResult:
        """Execute inbox check + handler in one TX, then ACK Redis Stream strictly after commit."""
        try:
            envelope = EventEnvelope.from_stream_fields(msg.fields)
        except EnvelopeValidationError as exc:
            safe_error = _sanitize_error(exc)
            fallback_event_id = (msg.fields.get("event_id") or f"malformed:{msg.message_id}")[:64]
            await self._write_dead_letter(
                event_id=fallback_event_id,
                stream_message_id=msg.message_id,
                topic=msg.fields.get("topic") or "unknown",
                aggregate=msg.fields.get("aggregate") or "unknown",
                resource_id=msg.fields.get("resource_id") or "unknown",
                seq=0,
                payload_json={"raw_fields": dict(msg.fields)},
                attempts=max(1, int(msg.delivery_count)),
                error=safe_error,
            )
            await self._redis.stream_ack(self.stream_name, self.group_name, msg.message_id)
            self._attempt_counts.pop(msg.message_id, None)
            return ConsumeResult(
                message_id=msg.message_id,
                event_id=fallback_event_id,
                status="dead_lettered",
                attempts=max(1, int(msg.delivery_count)),
                error=safe_error,
            )

        now = ensure_utc(self._clock.now())
        duplicate = False
        handler_error: Exception | None = None

        async with self._session_factory() as session:
            existing_id = await session.scalar(
                select(InboxEvent.id).where(
                    InboxEvent.consumer_name == self.consumer_name,
                    InboxEvent.event_id == envelope.event_id,
                )
            )
            if existing_id is not None:
                duplicate = True
            else:
                try:
                    # Insert inbox row before handler so concurrent duplicates block/fail
                    # on UNIQUE(consumer_name, event_id) prior to executing side effects.
                    session.add(
                        InboxEvent(
                            consumer_name=self.consumer_name,
                            event_id=envelope.event_id,
                            topic=envelope.topic,
                            processed_at=now,
                        )
                    )
                    await session.flush()
                    await self._handler(envelope, session)
                    await session.commit()
                except IntegrityError as exc:
                    await session.rollback()
                    if await self._inbox_exists(envelope.event_id):
                        duplicate = True
                    else:
                        handler_error = exc
                except Exception as exc:
                    await session.rollback()
                    handler_error = exc

        if duplicate:
            await self._redis.stream_ack(self.stream_name, self.group_name, msg.message_id)
            self._attempt_counts.pop(msg.message_id, None)
            return ConsumeResult(
                message_id=msg.message_id,
                event_id=envelope.event_id,
                status="duplicate",
                attempts=max(1, int(msg.delivery_count)),
            )

        if handler_error is None:
            # ACK ONLY AFTER DB commit succeeds; crash before this line triggers safe redelivery.
            await self._redis.stream_ack(self.stream_name, self.group_name, msg.message_id)
            self._attempt_counts.pop(msg.message_id, None)
            if self._retry_budget is not None:
                self._retry_budget.record_attempt()
            return ConsumeResult(
                message_id=msg.message_id,
                event_id=envelope.event_id,
                status="processed",
                attempts=max(1, int(msg.delivery_count)),
            )

        attempt = self._next_attempt_number(msg)
        safe_error = _sanitize_error(handler_error)
        if self._retry_budget is not None:
            self._retry_budget.record_attempt()

        budget_allows = True if self._retry_budget is None else self._retry_budget.can_retry()
        if should_retry(attempt, self._retry_policy) and budget_allows:
            if self._retry_budget is not None:
                self._retry_budget.record_retry()
            delay = compute_backoff_seconds(attempt, self._retry_policy, rng=self._rng)
            logger.warning(
                "event_consumer_retry_scheduled",
                extra={
                    "consumer": self.consumer_name,
                    "event_id": envelope.event_id,
                    "topic": envelope.topic,
                    "attempts": attempt,
                    "error_type": type(handler_error).__name__,
                },
            )
            return ConsumeResult(
                message_id=msg.message_id,
                event_id=envelope.event_id,
                status="retried",
                attempts=attempt,
                error=safe_error,
                next_retry_delay_seconds=delay,
            )

        await self._write_dead_letter(
            event_id=envelope.event_id,
            stream_message_id=msg.message_id,
            topic=envelope.topic,
            aggregate=envelope.aggregate,
            resource_id=envelope.resource_id,
            seq=envelope.seq,
            payload_json=envelope.to_canonical_dict(),
            attempts=attempt,
            error=safe_error,
        )
        await self._redis.stream_ack(self.stream_name, self.group_name, msg.message_id)
        self._attempt_counts.pop(msg.message_id, None)
        logger.error(
            "event_consumer_dead_lettered",
            extra={
                "consumer": self.consumer_name,
                "event_id": envelope.event_id,
                "topic": envelope.topic,
                "attempts": attempt,
                "error_type": type(handler_error).__name__,
            },
        )
        return ConsumeResult(
            message_id=msg.message_id,
            event_id=envelope.event_id,
            status="dead_lettered",
            attempts=attempt,
            error=safe_error,
        )

    async def consume_batch(self, *, count: int = 10, block_ms: int = 0) -> list[ConsumeResult]:
        """Read new messages from the consumer group and process each transactionally."""
        messages = await self._redis.stream_read_group(
            self.stream_name,
            self.group_name,
            self.consumer_id,
            count=count,
            block_ms=block_ms,
        )
        results: list[ConsumeResult] = []
        for msg in messages:
            results.append(await self.process_message(msg))
        return results

    async def claim_and_process_pending(
        self,
        *,
        min_idle_ms: int | None = None,
        count: int = 10,
    ) -> list[ConsumeResult]:
        """Claim idle stuck entries from Redis PEL and re-process them safely."""
        idle_threshold = self.min_idle_claim_ms if min_idle_ms is None else min_idle_ms
        claimed = await self._redis.stream_claim_pending(
            self.stream_name,
            self.group_name,
            self.consumer_id,
            min_idle_ms=idle_threshold,
            count=count,
        )
        results: list[ConsumeResult] = []
        for msg in claimed:
            results.append(await self.process_message(msg))
        return results
