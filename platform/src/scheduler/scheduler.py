"""DistributedScheduler using DB lease_until atomic acquire, renewal, and backoff."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from events.models import ScheduledJobRecord
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_jobs.retry import RetryPolicy, compute_next_attempt_at, should_retry
from platform_observability.redaction import redact_string

logger = logging.getLogger("scheduler")

ScheduledTaskFn = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ScheduledJobSpec:
    """Registered recurring job definition owned by DistributedScheduler."""

    job_name: str
    interval_sec: int
    handler: ScheduledTaskFn
    lease_seconds: int = 30
    retry_policy: RetryPolicy | None = None

    def __post_init__(self) -> None:
        if not self.job_name.strip() or len(self.job_name) > 128:
            raise ValueError("job_name must be 1..128 non-blank characters.")
        if self.interval_sec < 1:
            raise ValueError("interval_sec must be >= 1.")
        if self.lease_seconds < 1:
            raise ValueError("lease_seconds must be >= 1.")


def _dialect_name(session: AsyncSession) -> str:
    bind = session.get_bind()
    return bind.dialect.name.lower() if bind is not None else "sqlite"


def _sanitize_error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {redact_string(str(exc))}"[:1024]


class DistributedScheduler:
    """DB-coordinated lease scheduler guaranteeing zero duplicate runs per active lease."""

    def __init__(
        self,
        *,
        worker_id: str,
        session_factory: async_sessionmaker[AsyncSession],
        clock: Clock | None = None,
        default_lease_seconds: int = 30,
        renew_interval_seconds: float | None = None,
        retry_policy: RetryPolicy | None = None,
        rng: random.Random | None = None,
    ) -> None:
        if not worker_id.strip() or len(worker_id) > 128:
            raise ValueError("worker_id must be 1..128 non-blank characters.")
        if default_lease_seconds < 1:
            raise ValueError("default_lease_seconds must be >= 1.")
        if renew_interval_seconds is not None and renew_interval_seconds <= 0.0:
            raise ValueError("renew_interval_seconds must be > 0.")
        self.worker_id = worker_id
        self._session_factory = session_factory
        self._clock: Clock = clock or SystemClock()
        self.default_lease_seconds = default_lease_seconds
        self._renew_interval_seconds = renew_interval_seconds
        self._retry_policy = retry_policy or RetryPolicy()
        self._rng = rng
        self._specs: dict[str, ScheduledJobSpec] = {}
        self._active_tasks: set[asyncio.Task[Any]] = set()

    def register(
        self,
        job_name: str,
        *,
        interval_sec: int,
        handler: ScheduledTaskFn,
        lease_seconds: int | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> ScheduledJobSpec:
        """Register a recurring job handler with this scheduler instance."""
        spec = ScheduledJobSpec(
            job_name=job_name,
            interval_sec=interval_sec,
            handler=handler,
            lease_seconds=self.default_lease_seconds if lease_seconds is None else lease_seconds,
            retry_policy=retry_policy,
        )
        self._specs[job_name] = spec
        return spec

    async def ensure_registered(
        self,
        job_name: str,
        *,
        interval_sec: int,
        next_run_at: datetime | None = None,
    ) -> None:
        """Idempotently create the ScheduledJobRecord row if absent."""
        now = ensure_utc(self._clock.now())
        initial_next_run = now if next_run_at is None else ensure_utc(next_run_at)
        async with self._session_factory() as session:
            table = ScheduledJobRecord.__table__
            insert_fn: Any = (
                postgresql.insert if _dialect_name(session) == "postgresql" else sqlite.insert
            )
            stmt = insert_fn(table).values(
                job_name=job_name,
                interval_sec=interval_sec,
                lease_owner=None,
                lease_until=None,
                attempts=0,
                next_run_at=initial_next_run,
                last_error=None,
                state="idle",
                created_at=now,
                updated_at=now,
            ).on_conflict_do_nothing(index_elements=["job_name"])
            await session.execute(stmt)
            await session.commit()

    async def try_acquire_lease(
        self,
        job_name: str,
        *,
        lease_seconds: int | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Atomically claim a due job lease; returns True for at most one worker."""
        current = ensure_utc(self._clock.now() if now is None else now)
        ttl = self.default_lease_seconds if lease_seconds is None else lease_seconds
        if ttl < 1:
            raise ValueError("lease_seconds must be >= 1.")
        lease_until = current + timedelta(seconds=ttl)

        async with self._session_factory() as session:
            result = await session.execute(
                update(ScheduledJobRecord)
                .where(
                    ScheduledJobRecord.job_name == job_name,
                    ScheduledJobRecord.state.in_(("idle", "retrying", "running")),
                    ScheduledJobRecord.next_run_at <= current,
                    or_(
                        ScheduledJobRecord.lease_until.is_(None),
                        ScheduledJobRecord.lease_until <= current,
                    ),
                )
                .values(
                    lease_owner=self.worker_id,
                    lease_until=lease_until,
                    state="running",
                    updated_at=current,
                )
            )
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0) == 1

    async def renew_lease(
        self,
        job_name: str,
        *,
        lease_seconds: int | None = None,
    ) -> bool:
        """Extend lease_until if and only if this worker still owns the active lease."""
        current = ensure_utc(self._clock.now())
        ttl = self.default_lease_seconds if lease_seconds is None else lease_seconds
        new_until = current + timedelta(seconds=ttl)
        async with self._session_factory() as session:
            result = await session.execute(
                update(ScheduledJobRecord)
                .where(
                    ScheduledJobRecord.job_name == job_name,
                    ScheduledJobRecord.lease_owner == self.worker_id,
                    ScheduledJobRecord.state == "running",
                )
                .values(lease_until=new_until, updated_at=current)
            )
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0) == 1

    async def release_success(
        self,
        job_name: str,
        *,
        interval_sec: int,
        now: datetime | None = None,
    ) -> bool:
        """Release lease after successful execution and schedule next_run_at."""
        current = ensure_utc(self._clock.now() if now is None else now)
        next_run = current + timedelta(seconds=interval_sec)
        async with self._session_factory() as session:
            result = await session.execute(
                update(ScheduledJobRecord)
                .where(
                    ScheduledJobRecord.job_name == job_name,
                    ScheduledJobRecord.lease_owner == self.worker_id,
                    ScheduledJobRecord.state == "running",
                )
                .values(
                    lease_owner=None,
                    lease_until=None,
                    attempts=0,
                    last_error=None,
                    state="idle",
                    next_run_at=next_run,
                    updated_at=current,
                )
            )
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0) == 1

    async def release_cancelled(self, job_name: str) -> bool:
        """Release lease cleanly on graceful cancellation without counting as a failure."""
        current = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            result = await session.execute(
                update(ScheduledJobRecord)
                .where(
                    ScheduledJobRecord.job_name == job_name,
                    ScheduledJobRecord.lease_owner == self.worker_id,
                    ScheduledJobRecord.state == "running",
                )
                .values(
                    lease_owner=None,
                    lease_until=None,
                    state="idle",
                    updated_at=current,
                )
            )
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0) == 1

    async def release_failure(
        self,
        job_name: str,
        *,
        error: str,
        policy: RetryPolicy,
        now: datetime | None = None,
    ) -> tuple[bool, str]:
        """Release lease on failure, scheduling retry with exponential backoff or failed state."""
        current = ensure_utc(self._clock.now() if now is None else now)
        async with self._session_factory() as session:
            row = await session.scalar(
                select(ScheduledJobRecord).where(
                    and_(
                        ScheduledJobRecord.job_name == job_name,
                        ScheduledJobRecord.lease_owner == self.worker_id,
                        ScheduledJobRecord.state == "running",
                    )
                )
            )
            if row is None:
                return False, "lease_lost"
            new_attempts = int(row.attempts) + 1
            if should_retry(new_attempts, policy):
                next_state = "retrying"
                next_run = compute_next_attempt_at(current, new_attempts, policy, rng=self._rng)
            else:
                next_state = "failed"
                next_run = current

            result = await session.execute(
                update(ScheduledJobRecord)
                .where(
                    ScheduledJobRecord.job_name == job_name,
                    ScheduledJobRecord.lease_owner == self.worker_id,
                    ScheduledJobRecord.state == "running",
                )
                .values(
                    lease_owner=None,
                    lease_until=None,
                    attempts=new_attempts,
                    last_error=error[:1024],
                    state=next_state,
                    next_run_at=next_run,
                    updated_at=current,
                )
            )
            await session.commit()
            released = int(getattr(result, "rowcount", 0) or 0) == 1
            return released, next_state

    async def _heartbeat(self, job_name: str, *, lease_seconds: int, stop: asyncio.Event) -> None:
        interval = (
            self._renew_interval_seconds
            if self._renew_interval_seconds is not None
            else max(0.05, lease_seconds / 3.0)
        )
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=interval)
            if stop.is_set():
                return
            try:
                renewed = await self.renew_lease(job_name, lease_seconds=lease_seconds)
            except Exception as exc:
                logger.warning(
                    "scheduler_lease_renew_error",
                    extra={
                        "job_name": job_name,
                        "worker_id": self.worker_id,
                        "error_type": type(exc).__name__,
                    },
                )
                continue
            if not renewed:
                logger.warning(
                    "scheduler_lease_lost",
                    extra={"job_name": job_name, "worker_id": self.worker_id},
                )
                return

    async def run_job_once(self, spec: ScheduledJobSpec) -> bool:
        """Attempt to acquire lease and execute `spec` once with renewal heartbeat."""
        await self.ensure_registered(spec.job_name, interval_sec=spec.interval_sec)
        acquired = await self.try_acquire_lease(
            spec.job_name,
            lease_seconds=spec.lease_seconds,
        )
        if not acquired:
            return False

        policy = spec.retry_policy or self._retry_policy
        stop_hb = asyncio.Event()
        hb_task = asyncio.create_task(
            self._heartbeat(spec.job_name, lease_seconds=spec.lease_seconds, stop=stop_hb)
        )
        current_task = asyncio.current_task()
        if current_task is not None:
            self._active_tasks.add(current_task)
        try:
            await spec.handler()
        except asyncio.CancelledError:
            stop_hb.set()
            hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb_task
            await asyncio.shield(self.release_cancelled(spec.job_name))
            raise
        except Exception as exc:
            stop_hb.set()
            hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb_task
            safe_error = _sanitize_error(exc)
            await self.release_failure(spec.job_name, error=safe_error, policy=policy)
            logger.warning(
                "scheduler_job_failed",
                extra={
                    "job_name": spec.job_name,
                    "worker_id": self.worker_id,
                    "error_type": type(exc).__name__,
                },
            )
            return True
        else:
            stop_hb.set()
            hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb_task
            await self.release_success(spec.job_name, interval_sec=spec.interval_sec)
            return True
        finally:
            if current_task is not None:
                self._active_tasks.discard(current_task)

    async def run_tick(self) -> list[str]:
        """Run one pass over all registered scheduled jobs; returns executed job names."""
        executed: list[str] = []
        for spec in tuple(self._specs.values()):
            if await self.run_job_once(spec):
                executed.append(spec.job_name)
        return executed

    async def shutdown(self) -> None:
        """Gracefully cancel any in-flight tasks registered with this scheduler."""
        pending = [
            t
            for t in self._active_tasks
            if not t.done() and t is not asyncio.current_task()
        ]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
