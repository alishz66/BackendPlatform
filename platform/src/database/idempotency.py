"""Persistent Idempotency-Key service enforcing replay-before-version-check (SC-12)."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.models import IdempotencyRecord
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_core.errors import ConflictError

IDEMPOTENCY_IN_PROGRESS_CODE = "IDEMPOTENCY_IN_PROGRESS"
IDEMPOTENCY_CONFLICT_CODE = "IDEMPOTENCY_CONFLICT"
DEFAULT_IDEMPOTENCY_TTL = timedelta(hours=24)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

ResponsePayload = dict[str, Any] | list[Any] | None
VersionCheckFn = Callable[[], Awaitable[None] | None]
HandlerFn = Callable[[], Awaitable[tuple[int, ResponsePayload]]]


class IdempotencyInProgressError(ConflictError):
    """Raised when an identical idempotency key is currently executing."""

    status_code = 409
    code = IDEMPOTENCY_IN_PROGRESS_CODE


class IdempotencyConflictError(ConflictError):
    """Raised when an idempotency key is reused with a different request body hash."""

    status_code = 409
    code = IDEMPOTENCY_CONFLICT_CODE


@dataclass(frozen=True, slots=True)
class IdempotencyBeginResult:
    """Result of atomically claiming or matching an idempotency record."""

    is_replay: bool
    record_id: int
    status_code: int | None = None
    response_json: ResponsePayload = None


def compute_body_hash(payload: Any) -> str:
    """Compute canonical SHA-256 hex digest for request payloads."""
    if isinstance(payload, (bytes, bytearray, memoryview)):
        raw = bytes(payload)
    else:
        normalized = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload
        raw = json.dumps(
            normalized,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class IdempotencyService:
    """Atomic DB-backed idempotency coordinator.

    Always commits an ``in_progress`` reservation before executing business logic so
    concurrent duplicate requests fail cleanly with ``409 IDEMPOTENCY_IN_PROGRESS``.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        clock: Clock | None = None,
        ttl: timedelta = DEFAULT_IDEMPOTENCY_TTL,
    ) -> None:
        if ttl.total_seconds() <= 0:
            raise ValueError("Idempotency TTL must be positive.")
        self._session_factory = session_factory
        self._clock: Clock = clock or SystemClock()
        self._ttl = ttl

    async def begin(
        self,
        *,
        principal: str,
        operation: str,
        key: str,
        body_hash: str,
    ) -> IdempotencyBeginResult:
        """Atomically reserve an idempotency slot or return a completed replay."""
        norm_principal = principal.strip()
        norm_operation = operation.strip()
        norm_key = key.strip()
        if not norm_principal or not norm_operation or not norm_key:
            raise ValueError("principal, operation, and key must all be non-empty.")
        if not _SHA256_HEX_RE.fullmatch(body_hash):
            raise ValueError("body_hash must be a lowercase 64-character SHA-256 hex string.")

        for _attempt in range(2):
            now = ensure_utc(self._clock.now())
            expires_at = now + self._ttl
            record = IdempotencyRecord(
                principal=norm_principal,
                operation=norm_operation,
                key=norm_key,
                body_hash=body_hash,
                state="in_progress",
                expires_at=expires_at,
                created_at=now,
                updated_at=now,
            )
            try:
                async with self._session_factory() as session:
                    session.add(record)
                    await session.commit()
                    return IdempotencyBeginResult(is_replay=False, record_id=record.id)
            except IntegrityError:
                async with self._session_factory() as session:
                    existing = await session.scalar(
                        select(IdempotencyRecord).where(
                            IdempotencyRecord.principal == norm_principal,
                            IdempotencyRecord.operation == norm_operation,
                            IdempotencyRecord.key == norm_key,
                        )
                    )
                    if existing is None:
                        continue

                    if ensure_utc(existing.expires_at) <= now:
                        await session.execute(
                            delete(IdempotencyRecord).where(
                                IdempotencyRecord.id == existing.id,
                                IdempotencyRecord.expires_at <= now,
                            )
                        )
                        await session.commit()
                        continue

                    if existing.body_hash != body_hash:
                        raise IdempotencyConflictError(
                            "Idempotency-Key was already used with a different request payload."
                        ) from None

                    if existing.state == "in_progress":
                        raise IdempotencyInProgressError(
                            "A request with this Idempotency-Key is already in progress."
                        ) from None

                    return IdempotencyBeginResult(
                        is_replay=True,
                        record_id=existing.id,
                        status_code=existing.status_code,
                        response_json=existing.response_json,
                    )

        raise IdempotencyInProgressError(
            "Unable to acquire idempotency lock due to concurrent activity."
        )

    async def complete(
        self,
        record_id: int,
        *,
        status_code: int,
        response_json: ResponsePayload,
    ) -> None:
        """Persist the final replayable response snapshot for an in-progress reservation."""
        now = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            await session.execute(
                update(IdempotencyRecord)
                .where(
                    IdempotencyRecord.id == record_id,
                    IdempotencyRecord.state == "in_progress",
                )
                .values(
                    state="completed",
                    status_code=status_code,
                    response_json=response_json,
                    updated_at=now,
                )
            )
            await session.commit()

    async def abort(self, record_id: int) -> None:
        """Release an in-progress reservation after a failed/rejected execution."""
        async with self._session_factory() as session:
            await session.execute(
                delete(IdempotencyRecord).where(
                    IdempotencyRecord.id == record_id,
                    IdempotencyRecord.state == "in_progress",
                )
            )
            await session.commit()

    async def purge_expired(self) -> int:
        """Delete expired idempotency records and return the number of rows removed."""
        now = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            result = await session.execute(
                delete(IdempotencyRecord).where(IdempotencyRecord.expires_at <= now)
            )
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0)

    async def execute_with_idempotency(
        self,
        *,
        principal: str,
        operation: str,
        key: str,
        payload: Any,
        handler: HandlerFn,
        version_check: VersionCheckFn | None = None,
    ) -> tuple[int, ResponsePayload, bool]:
        """Run an idempotent operation, checking replay BEFORE ``version_check``.

        Returns ``(status_code, response_json, is_replay)``.
        """
        body_hash = compute_body_hash(payload)
        reservation = await self.begin(
            principal=principal,
            operation=operation,
            key=key,
            body_hash=body_hash,
        )
        if reservation.is_replay:
            replay_status = reservation.status_code if reservation.status_code is not None else 200
            return replay_status, reservation.response_json, True

        try:
            # SC-12: optimistic concurrency / If-Match checks execute ONLY after replay lookup.
            if version_check is not None:
                check_outcome = version_check()
                if inspect.isawaitable(check_outcome):
                    await check_outcome
            status_code, response_json = await handler()
            await self.complete(
                reservation.record_id,
                status_code=status_code,
                response_json=response_json,
            )
            return status_code, response_json, False
        except BaseException:
            await self.abort(reservation.record_id)
            raise
