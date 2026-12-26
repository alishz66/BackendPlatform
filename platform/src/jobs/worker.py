"""Background worker loop coordinating outbox relay, stream consumers, and scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from events.consumer import EventConsumer
from events.outbox import OutboxRelay, RelayStats
from scheduler.scheduler import DistributedScheduler

logger = logging.getLogger("jobs.worker")


@dataclass(frozen=True, slots=True)
class WorkerConfig:
    """Tuning parameters for the background JobWorker polling loop."""

    poll_interval_seconds: float = 0.5
    relay_batch_size: int = 50
    consume_batch_size: int = 10
    claim_batch_size: int = 10
    claim_min_idle_ms: int = 30_000
    max_iterations: int | None = None

    def __post_init__(self) -> None:
        if self.poll_interval_seconds <= 0.0:
            raise ValueError("poll_interval_seconds must be > 0.")
        if self.relay_batch_size < 1:
            raise ValueError("relay_batch_size must be >= 1.")
        if self.consume_batch_size < 1:
            raise ValueError("consume_batch_size must be >= 1.")
        if self.claim_batch_size < 1:
            raise ValueError("claim_batch_size must be >= 1.")
        if self.claim_min_idle_ms < 0:
            raise ValueError("claim_min_idle_ms must be >= 0.")
        if self.max_iterations is not None and self.max_iterations < 1:
            raise ValueError("max_iterations must be >= 1 when specified.")


@dataclass(frozen=True, slots=True)
class WorkerTickResult:
    """Summary counts from a single JobWorker iteration."""

    relay: RelayStats
    consumed: int
    claimed: int
    scheduled: tuple[str, ...]


class JobWorker:
    """Drains outbox batches, consumes stream batches, claims stuck PELs, and ticks scheduler."""

    def __init__(
        self,
        *,
        relay: OutboxRelay | None = None,
        consumers: Sequence[EventConsumer] = (),
        scheduler: DistributedScheduler | None = None,
        config: WorkerConfig | None = None,
    ) -> None:
        self._relay = relay
        self._consumers: tuple[EventConsumer, ...] = tuple(consumers)
        self._scheduler = scheduler
        self._config = config or WorkerConfig()
        self._stop_event = asyncio.Event()

    def request_stop(self) -> None:
        """Signal the worker loop to exit cleanly after its current tick."""
        self._stop_event.set()

    async def run_once(self) -> WorkerTickResult:
        """Execute a single pass across relay, stream consumers, PEL claim, and scheduler."""
        relay_stats = RelayStats(fetched=0, published=0, failed=0)
        if self._relay is not None:
            relay_stats = await self._relay.relay_batch(batch_size=self._config.relay_batch_size)

        consumed_count = 0
        claimed_count = 0
        for consumer in self._consumers:
            consumed_results = await consumer.consume_batch(count=self._config.consume_batch_size)
            consumed_count += len(consumed_results)
            claimed_results = await consumer.claim_and_process_pending(
                min_idle_ms=self._config.claim_min_idle_ms,
                count=self._config.claim_batch_size,
            )
            claimed_count += len(claimed_results)

        scheduled_names: tuple[str, ...] = ()
        if self._scheduler is not None:
            scheduled_names = tuple(await self._scheduler.run_tick())

        return WorkerTickResult(
            relay=relay_stats,
            consumed=consumed_count,
            claimed=claimed_count,
            scheduled=scheduled_names,
        )

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Run polling ticks until stopped or max_iterations is reached."""
        external_stop = stop_event
        iterations = 0
        try:
            while not self._stop_event.is_set() and (
                external_stop is None or not external_stop.is_set()
            ):
                await self.run_once()
                iterations += 1
                if (
                    self._config.max_iterations is not None
                    and iterations >= self._config.max_iterations
                ):
                    break
                await self._wait_next_tick(external_stop)
        except asyncio.CancelledError:
            logger.info("job_worker_cancelled")
            raise
        finally:
            if self._scheduler is not None:
                await self._scheduler.shutdown()

    async def _wait_next_tick(self, external_stop: asyncio.Event | None) -> None:
        if external_stop is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._config.poll_interval_seconds,
                )
            return

        wait_internal = asyncio.create_task(self._stop_event.wait())
        wait_external = asyncio.create_task(external_stop.wait())
        try:
            done, pending = await asyncio.wait(
                {wait_internal, wait_external},
                timeout=self._config.poll_interval_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in pending:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            del done
        except asyncio.CancelledError:
            for task in (wait_internal, wait_external):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            raise
