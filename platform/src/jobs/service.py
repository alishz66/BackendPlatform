"""JobsService implementing JobsReadPort with DLQ inspection and retry recovery."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cache.clients import RedisControlClient
from database.models import OutboxEvent
from events.models import DeadLetterJob, ScheduledJobRecord
from platform_core.clock import Clock, SystemClock, ensure_utc, format_rfc3339
from platform_core.errors import ServiceUnavailableError, ValidationAppError
from platform_db.pagination import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    build_cursor_page,
    clamp_limit,
    decode_cursor,
)
from platform_jobs.envelope import CURRENT_SCHEMA_VERSION, EventEnvelope

_DLQ_STATES = frozenset({"dead_letter", "requeued", "resolved"})


def _parse_int_cursor_id(raw_id: str) -> int:
    try:
        parsed = int(raw_id)
    except ValueError as exc:
        raise ValidationAppError("Invalid pagination cursor.", code="INVALID_CURSOR") from exc
    if parsed < 0:
        raise ValidationAppError("Invalid pagination cursor.", code="INVALID_CURSOR")
    return parsed


def _serialize_dlq_row(row: DeadLetterJob) -> dict[str, Any]:
    return {
        "id": f"dlq:{row.id}",
        "dlq_id": int(row.id),
        "event_id": row.event_id,
        "consumer_name": row.consumer_name,
        "stream_name": row.stream_name,
        "topic": row.topic,
        "aggregate": row.aggregate,
        "resource_id": row.resource_id,
        "seq": int(row.seq),
        "state": row.state,
        "attempts": int(row.attempts),
        "last_error": row.last_error,
        "retried_at": format_rfc3339(row.retried_at) if row.retried_at is not None else None,
        "created_at": format_rfc3339(row.created_at),
    }


def _serialize_scheduled_row(row: ScheduledJobRecord) -> dict[str, Any]:
    return {
        "id": f"sched:{row.job_name}",
        "job_name": row.job_name,
        "state": row.state,
        "attempts": int(row.attempts),
        "interval_sec": int(row.interval_sec),
        "lease_owner": row.lease_owner,
        "lease_until": format_rfc3339(row.lease_until) if row.lease_until is not None else None,
        "next_run_at": format_rfc3339(row.next_run_at),
        "last_error": row.last_error,
        "created_at": format_rfc3339(row.created_at),
    }


def _serialize_outbox_row(row: OutboxEvent) -> dict[str, Any]:
    return {
        "id": f"outbox:{row.id}",
        "event_id": row.event_id,
        "topic": row.topic,
        "aggregate": row.aggregate,
        "resource_id": row.resource_id,
        "seq": int(row.seq),
        "state": "pending",
        "attempts": int(row.attempts),
        "next_run_at": format_rfc3339(row.next_attempt_at),
        "created_at": format_rfc3339(row.created_at),
    }


def _envelope_from_dlq(row: DeadLetterJob) -> EventEnvelope:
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
        seq=int(row.seq),
        version=1,
        occurred_at=ensure_utc(row.created_at),
        data=raw_data,
    )


class JobsService:
    """Implements JobsReadPort with DLQ inspection, outbox view, and retry recovery."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        redis_control: RedisControlClient | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._redis = redis_control
        self._clock: Clock = clock or SystemClock()

    async def list_jobs(
        self,
        *,
        status: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Return bounded keyset-paginated job records (clamped to limit <= 100)."""
        effective_limit = clamp_limit(limit, default=DEFAULT_PAGE_LIMIT, max_limit=MAX_PAGE_LIMIT)
        normalized = status.strip().lower() if status is not None else None

        if normalized is None or normalized == "failed" or normalized in _DLQ_STATES:
            state_filter: str | None
            if normalized is None:
                state_filter = None
            elif normalized == "failed":
                state_filter = "dead_letter"
            else:
                state_filter = normalized
            return await self.list_dead_letters(
                state=state_filter,
                limit=effective_limit,
                cursor=cursor,
            )

        if normalized == "scheduled":
            return await self._paginate_scheduled(limit=effective_limit, cursor=cursor)

        if normalized in ("pending", "outbox"):
            return await self._paginate_pending_outbox(limit=effective_limit, cursor=cursor)

        return {"items": [], "next_cursor": None}

    async def list_dead_letters(
        self,
        *,
        state: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """List DLQ records using keyset pagination on (created_at, id) descending."""
        effective_limit = clamp_limit(limit, default=DEFAULT_PAGE_LIMIT, max_limit=MAX_PAGE_LIMIT)
        stmt = select(DeadLetterJob)
        if state is not None:
            stmt = stmt.where(DeadLetterJob.state == state)
        if cursor is not None:
            parsed = decode_cursor(cursor)
            cursor_id = _parse_int_cursor_id(parsed.id)
            stmt = stmt.where(
                or_(
                    DeadLetterJob.created_at < parsed.created_at,
                    and_(
                        DeadLetterJob.created_at == parsed.created_at,
                        DeadLetterJob.id < cursor_id,
                    ),
                )
            )
        stmt = stmt.order_by(DeadLetterJob.created_at.desc(), DeadLetterJob.id.desc()).limit(
            effective_limit + 1
        )
        async with self._session_factory() as session:
            rows = list((await session.scalars(stmt)).all())
        page, next_cursor, _has_more = build_cursor_page(
            rows,
            limit=effective_limit,
            key_getter=lambda r: (r.created_at, str(r.id)),
        )
        return {
            "items": [_serialize_dlq_row(r) for r in page],
            "next_cursor": next_cursor,
        }

    async def _paginate_scheduled(
        self,
        *,
        limit: int,
        cursor: str | None,
    ) -> dict[str, Any]:
        stmt = select(ScheduledJobRecord)
        if cursor is not None:
            parsed = decode_cursor(cursor)
            stmt = stmt.where(
                or_(
                    ScheduledJobRecord.created_at < parsed.created_at,
                    and_(
                        ScheduledJobRecord.created_at == parsed.created_at,
                        ScheduledJobRecord.job_name < parsed.id,
                    ),
                )
            )
        stmt = stmt.order_by(
            ScheduledJobRecord.created_at.desc(),
            ScheduledJobRecord.job_name.desc(),
        ).limit(limit + 1)
        async with self._session_factory() as session:
            rows = list((await session.scalars(stmt)).all())
        page, next_cursor, _has_more = build_cursor_page(
            rows,
            limit=limit,
            key_getter=lambda r: (r.created_at, r.job_name),
        )
        return {
            "items": [_serialize_scheduled_row(r) for r in page],
            "next_cursor": next_cursor,
        }

    async def _paginate_pending_outbox(
        self,
        *,
        limit: int,
        cursor: str | None,
    ) -> dict[str, Any]:
        stmt = select(OutboxEvent).where(OutboxEvent.processed_at.is_(None))
        if cursor is not None:
            parsed = decode_cursor(cursor)
            cursor_id = _parse_int_cursor_id(parsed.id)
            stmt = stmt.where(
                or_(
                    OutboxEvent.created_at < parsed.created_at,
                    and_(
                        OutboxEvent.created_at == parsed.created_at,
                        OutboxEvent.id < cursor_id,
                    ),
                )
            )
        stmt = stmt.order_by(OutboxEvent.created_at.desc(), OutboxEvent.id.desc()).limit(
            limit + 1
        )
        async with self._session_factory() as session:
            rows = list((await session.scalars(stmt)).all())
        page, next_cursor, _has_more = build_cursor_page(
            rows,
            limit=limit,
            key_getter=lambda r: (r.created_at, str(r.id)),
        )
        return {
            "items": [_serialize_outbox_row(r) for r in page],
            "next_cursor": next_cursor,
        }

    async def get_dead_letter(self, dlq_id: int) -> dict[str, Any] | None:
        """Fetch full diagnostic summary for a single dead-letter record."""
        async with self._session_factory() as session:
            row = await session.get(DeadLetterJob, dlq_id)
            return _serialize_dlq_row(row) if row is not None else None

    async def list_scheduled_jobs(self) -> list[dict[str, Any]]:
        """Return all registered scheduled jobs and their current lease states."""
        async with self._session_factory() as session:
            rows = list(
                (
                    await session.scalars(
                        select(ScheduledJobRecord).order_by(ScheduledJobRecord.job_name.asc())
                    )
                ).all()
            )
        return [_serialize_scheduled_row(r) for r in rows]

    async def retry_dead_letter(self, dlq_id: int) -> bool:
        """Atomically transition a dead-letter job to requeued and re-publish its event."""
        now: datetime = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            row = await session.get(DeadLetterJob, dlq_id)
            if row is None or row.state != "dead_letter":
                return False
            claim = await session.execute(
                update(DeadLetterJob)
                .where(DeadLetterJob.id == dlq_id, DeadLetterJob.state == "dead_letter")
                .values(state="requeued", retried_at=now, updated_at=now)
            )
            if int(getattr(claim, "rowcount", 0) or 0) != 1:
                await session.rollback()
                return False
            envelope_snapshot = _envelope_from_dlq(row)
            stream_name = row.stream_name
            event_id = row.event_id
            await session.commit()

        if self._redis is not None:
            try:
                await self._redis.stream_add(stream_name, envelope_snapshot.to_stream_fields())
            except Exception:
                # Roll state back so the operator can retry once Redis recovers.
                async with self._session_factory() as session:
                    await session.execute(
                        update(DeadLetterJob)
                        .where(DeadLetterJob.id == dlq_id, DeadLetterJob.state == "requeued")
                        .values(
                            state="dead_letter",
                            retried_at=None,
                            updated_at=ensure_utc(self._clock.now()),
                        )
                    )
                    await session.commit()
                raise
            return True

        async with self._session_factory() as session:
            reset_res = await session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.event_id == event_id)
                .values(
                    processed_at=None,
                    attempts=0,
                    next_attempt_at=now,
                    updated_at=now,
                )
            )
            if int(getattr(reset_res, "rowcount", 0) or 0) != 1:
                await session.execute(
                    update(DeadLetterJob)
                    .where(DeadLetterJob.id == dlq_id, DeadLetterJob.state == "requeued")
                    .values(state="dead_letter", retried_at=None, updated_at=now)
                )
                await session.commit()
                raise ServiceUnavailableError(
                    "Cannot requeue dead-letter job without Redis Control or source outbox row.",
                    code="DLQ_RETRY_UNAVAILABLE",
                )
            await session.commit()
        return True

    async def resolve_dead_letter(self, dlq_id: int) -> bool:
        """Mark a dead-letter record as manually resolved."""
        now = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            result = await session.execute(
                update(DeadLetterJob)
                .where(DeadLetterJob.id == dlq_id, DeadLetterJob.state != "resolved")
                .values(state="resolved", updated_at=now)
            )
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0) == 1
