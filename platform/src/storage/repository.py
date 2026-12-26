"""Storage repository: canonical lock order, atomic quotas, Orphan GC, and reconcile."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from events.outbox import OutboxPublisher
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_core.errors import AppError, ConflictError, ValidationAppError
from platform_storage.adapter import StorageAdapter, StorageError
from platform_storage.validation import MAX_VERSIONS_PER_FILE
from storage.models import (
    FileDerivativeRecord,
    FileRecord,
    FileShareRecord,
    FileVersionRecord,
    StorageQuotaRecord,
)

logger = logging.getLogger("storage.repository")

FILE_EVENT_TOPICS: frozenset[str] = frozenset(
    {
        "file.uploaded",
        "file.scanned",
        "file.quarantined",
        "file.versioned",
        "file.deleted",
        "file.purged",
    }
)


class QuotaExceededError(AppError):
    """Raised when an upload exceeds hard_limit_bytes or max_file_count (413)."""

    status_code = 413
    code = "QUOTA_EXCEEDED"


@dataclass(frozen=True, slots=True)
class OrphanGCResult:
    """Summary returned by Orphan GC expired pending_upload cleanup."""

    scanned: int
    expired: int
    bytes_released: int
    objects_deleted: int


@dataclass(frozen=True, slots=True)
class QuotaReconcileResult:
    """Before/after snapshot produced by storage-reconcile quota recomputation."""

    scope_type: str
    scope_id: str
    previous_used_bytes: int
    new_used_bytes: int
    previous_reserved_bytes: int
    new_reserved_bytes: int
    previous_file_count: int
    new_file_count: int


def _dialect_name(session: AsyncSession) -> str:
    bind = session.get_bind()
    return bind.dialect.name.lower() if bind is not None else "sqlite"


async def lock_file_for_update(session: AsyncSession, file_id: str) -> FileRecord | None:
    """Fetch a FileRecord using SELECT ... FOR UPDATE on PostgreSQL."""
    stmt = select(FileRecord).where(FileRecord.id == file_id)
    if _dialect_name(session) == "postgresql":
        stmt = stmt.with_for_update()
    return await session.scalar(stmt)


async def lock_quota_for_update(
    session: AsyncSession,
    scope_type: str,
    scope_id: str,
) -> StorageQuotaRecord | None:
    """Fetch a StorageQuotaRecord using SELECT ... FOR UPDATE on PostgreSQL."""
    stmt = select(StorageQuotaRecord).where(
        StorageQuotaRecord.scope_type == scope_type,
        StorageQuotaRecord.scope_id == scope_id,
    )
    if _dialect_name(session) == "postgresql":
        stmt = stmt.with_for_update()
    return await session.scalar(stmt)


async def lock_file_then_quota(
    session: AsyncSession,
    *,
    file_id: str,
    scope_type: str,
    scope_id: str,
) -> tuple[FileRecord | None, StorageQuotaRecord | None]:
    """Enforce canonical lock order ``files`` -> ``storage_quotas`` (SC-03 deadlock guard)."""
    file_row = await lock_file_for_update(session, file_id)
    if file_row is None:
        return None, None
    quota_row = await lock_quota_for_update(session, scope_type, scope_id)
    return file_row, quota_row


async def ensure_quota_row(
    session: AsyncSession,
    *,
    scope_type: str,
    scope_id: str,
    soft_limit_bytes: int,
    hard_limit_bytes: int,
    max_file_count: int | None = None,
    now: datetime,
) -> StorageQuotaRecord:
    """Idempotently create a quota row if absent and return it."""
    ts = ensure_utc(now)
    table = StorageQuotaRecord.__table__
    dialect = _dialect_name(session)
    insert_fn: Any = postgresql.insert if dialect == "postgresql" else sqlite.insert
    stmt = (
        insert_fn(table)
        .values(
            scope_type=scope_type,
            scope_id=scope_id,
            soft_limit_bytes=soft_limit_bytes,
            hard_limit_bytes=hard_limit_bytes,
            used_bytes=0,
            reserved_bytes=0,
            max_file_count=max_file_count,
            used_file_count=0,
            updated_at=ts,
        )
        .on_conflict_do_nothing(index_elements=["scope_type", "scope_id"])
    )
    await session.execute(stmt)
    row = await session.scalar(
        select(StorageQuotaRecord).where(
            StorageQuotaRecord.scope_type == scope_type,
            StorageQuotaRecord.scope_id == scope_id,
        )
    )
    assert row is not None
    return row


async def reserve_quota(
    session: AsyncSession,
    *,
    scope_type: str,
    scope_id: str,
    size_bytes: int,
    reserve_file_count: int = 1,
    now: datetime,
) -> None:
    """Atomically reserve bytes and file count when within hard_limit_bytes."""
    if isinstance(size_bytes, bool) or size_bytes < 1:
        raise ValidationAppError("Reserved size_bytes must be >= 1.", code="INVALID_SIZE")
    if isinstance(reserve_file_count, bool) or reserve_file_count < 0:
        raise ValidationAppError("reserve_file_count must be >= 0.", code="VALIDATION_ERROR")
    ts = ensure_utc(now)
    stmt = (
        update(StorageQuotaRecord)
        .where(
            StorageQuotaRecord.scope_type == scope_type,
            StorageQuotaRecord.scope_id == scope_id,
            (
                StorageQuotaRecord.used_bytes
                + StorageQuotaRecord.reserved_bytes
                + size_bytes
            )
            <= StorageQuotaRecord.hard_limit_bytes,
            (
                StorageQuotaRecord.max_file_count.is_(None)
                | (
                    (StorageQuotaRecord.used_file_count + reserve_file_count)
                    <= StorageQuotaRecord.max_file_count
                )
            ),
        )
        .values(
            reserved_bytes=StorageQuotaRecord.reserved_bytes + size_bytes,
            used_file_count=StorageQuotaRecord.used_file_count + reserve_file_count,
            updated_at=ts,
        )
    )
    result = await session.execute(stmt)
    if int(getattr(result, "rowcount", 0) or 0) != 1:
        raise QuotaExceededError("Storage quota exceeded for this upload.")


async def commit_reserved_quota(
    session: AsyncSession,
    *,
    scope_type: str,
    scope_id: str,
    reserved_bytes: int,
    actual_bytes: int,
    now: datetime,
) -> bool:
    """Atomically move bytes from ``reserved_bytes`` to ``used_bytes`` without going negative."""
    ts = ensure_utc(now)
    stmt = (
        update(StorageQuotaRecord)
        .where(
            StorageQuotaRecord.scope_type == scope_type,
            StorageQuotaRecord.scope_id == scope_id,
            StorageQuotaRecord.reserved_bytes >= reserved_bytes,
        )
        .values(
            reserved_bytes=StorageQuotaRecord.reserved_bytes - reserved_bytes,
            used_bytes=StorageQuotaRecord.used_bytes + actual_bytes,
            updated_at=ts,
        )
    )
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def release_reserved_quota(
    session: AsyncSession,
    *,
    scope_type: str,
    scope_id: str,
    reserved_bytes: int,
    release_file_count: int = 0,
    now: datetime,
) -> bool:
    """Atomically release ``reserved_bytes`` (and optional file count), guarding double-free."""
    ts = ensure_utc(now)
    stmt = (
        update(StorageQuotaRecord)
        .where(
            StorageQuotaRecord.scope_type == scope_type,
            StorageQuotaRecord.scope_id == scope_id,
            StorageQuotaRecord.reserved_bytes >= reserved_bytes,
            StorageQuotaRecord.used_file_count >= release_file_count,
        )
        .values(
            reserved_bytes=StorageQuotaRecord.reserved_bytes - reserved_bytes,
            used_file_count=StorageQuotaRecord.used_file_count - release_file_count,
            updated_at=ts,
        )
    )
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def compute_actual_used_bytes(
    session: AsyncSession,
    *,
    owner_id: str,
    include_heavy_derivatives: bool = True,
) -> tuple[int, int, int]:
    """Recompute `(used_bytes, used_file_count, reserved_bytes)` from authoritative rows.

    ``used_bytes`` sums ALL non-purged, non-expired, non-pending_upload ``file_versions``
    plus ready heavy ``file_derivatives`` when enabled (prevents version quota bypass).
    """
    versions_sum = await session.scalar(
        select(func.coalesce(func.sum(FileVersionRecord.size_bytes), 0))
        .join(FileRecord, FileVersionRecord.file_id == FileRecord.id)
        .where(
            FileRecord.owner_id == owner_id,
            FileVersionRecord.purged_at.is_(None),
            FileVersionRecord.scan_state.notin_(("purged", "expired", "pending_upload")),
        )
    )
    used_bytes = int(versions_sum or 0)

    if include_heavy_derivatives:
        deriv_sum = await session.scalar(
            select(func.coalesce(func.sum(FileDerivativeRecord.size_bytes), 0))
            .join(FileRecord, FileDerivativeRecord.file_id == FileRecord.id)
            .where(
                FileRecord.owner_id == owner_id,
                FileDerivativeRecord.is_heavy.is_(True),
                FileDerivativeRecord.status == "ready",
            )
        )
        used_bytes += int(deriv_sum or 0)

    reserved_versions_sum = await session.scalar(
        select(func.coalesce(func.sum(FileVersionRecord.size_bytes), 0))
        .join(FileRecord, FileVersionRecord.file_id == FileRecord.id)
        .where(
            FileRecord.owner_id == owner_id,
            FileVersionRecord.purged_at.is_(None),
            FileVersionRecord.scan_state == "pending_upload",
        )
    )
    reserved_bytes = int(reserved_versions_sum or 0)

    file_count = await session.scalar(
        select(func.count(FileRecord.id)).where(
            FileRecord.owner_id == owner_id,
            FileRecord.scan_state.notin_(("purged", "expired")),
        )
    )
    return used_bytes, int(file_count or 0), reserved_bytes


async def check_version_limit(
    session: AsyncSession,
    *,
    file_id: str,
    max_versions: int = MAX_VERSIONS_PER_FILE,
) -> int:
    """Count non-purged versions for a file and reject additions beyond max_versions."""
    active_versions = int(
        (
            await session.scalar(
                select(func.count(FileVersionRecord.id)).where(
                    FileVersionRecord.file_id == file_id,
                    FileVersionRecord.purged_at.is_(None),
                    FileVersionRecord.scan_state.notin_(("purged", "expired")),
                )
            )
        )
        or 0
    )
    if active_versions >= max_versions:
        raise ConflictError(
            f"File reached maximum version count ({max_versions}).",
            code="MAX_VERSIONS_EXCEEDED",
        )
    return active_versions


async def revoke_active_shares(
    session: AsyncSession,
    *,
    file_id: str,
    now: datetime,
) -> int:
    """Immediately revoke all unrevoked shares attached to a file."""
    ts = ensure_utc(now)
    result = await session.execute(
        update(FileShareRecord)
        .where(
            FileShareRecord.file_id == file_id,
            FileShareRecord.revoked_at.is_(None),
        )
        .values(revoked_at=ts)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def publish_file_event(
    outbox: OutboxPublisher,
    session: AsyncSession,
    *,
    topic: str,
    file_id: str,
    data: dict[str, object],
    version: int = 1,
    occurred_at: datetime | None = None,
) -> None:
    """Publish a validated file.* lifecycle event to the transactional outbox."""
    if topic not in FILE_EVENT_TOPICS:
        raise ValueError(f"Unknown file event topic: {topic!r}.")
    await outbox.publish(
        session,
        topic=topic,
        aggregate="file",
        resource_id=file_id,
        data=data,
        version=version,
        occurred_at=occurred_at,
    )


async def reconcile_user_quota(
    session: AsyncSession,
    *,
    owner_id: str,
    include_heavy_derivatives: bool = True,
    now: datetime,
) -> QuotaReconcileResult:
    """Recompute and synchronize ``storage_quotas`` for a user from authoritative rows."""
    ts = ensure_utc(now)
    quota = await lock_quota_for_update(session, "user", owner_id)
    if quota is None:
        raise ConflictError(
            f"No storage_quotas row found for user {owner_id!r}.",
            code="QUOTA_NOT_FOUND",
        )
    prev_used = int(quota.used_bytes)
    prev_reserved = int(quota.reserved_bytes)
    prev_count = int(quota.used_file_count)
    actual_used, actual_count, actual_reserved = await compute_actual_used_bytes(
        session,
        owner_id=owner_id,
        include_heavy_derivatives=include_heavy_derivatives,
    )
    quota.used_bytes = actual_used
    quota.reserved_bytes = actual_reserved
    quota.used_file_count = actual_count
    quota.updated_at = ts
    await session.flush()
    return QuotaReconcileResult(
        scope_type="user",
        scope_id=owner_id,
        previous_used_bytes=prev_used,
        new_used_bytes=actual_used,
        previous_reserved_bytes=prev_reserved,
        new_reserved_bytes=actual_reserved,
        previous_file_count=prev_count,
        new_file_count=actual_count,
    )


async def release_expired_pending_uploads(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    adapter: StorageAdapter,
    outbox: OutboxPublisher | None = None,
    clock: Clock | None = None,
    batch_size: int = 100,
) -> OrphanGCResult:
    """Expire stale pending_upload rows, releasing reserved_bytes exactly once.

    Locks ``files`` -> ``storage_quotas`` (SC-03) and deletes underlying storage objects
    strictly outside open database transactions.
    """
    active_clock = clock or SystemClock()
    publisher = outbox or OutboxPublisher(clock=active_clock)
    now = ensure_utc(active_clock.now())

    async with session_factory() as session:
        candidate_ids = list(
            (
                await session.scalars(
                    select(FileRecord.id)
                    .where(
                        FileRecord.scan_state == "pending_upload",
                        FileRecord.upload_expires_at.is_not(None),
                        FileRecord.upload_expires_at <= now,
                    )
                    .order_by(FileRecord.upload_expires_at.asc())
                    .limit(batch_size)
                )
            ).all()
        )

    expired_count = 0
    bytes_released = 0
    objects_to_delete: list[str] = []

    for file_id in candidate_ids:
        async with session_factory() as session:
            # First read owner_id without holding quota lock, then lock files -> storage_quotas.
            file_row = await lock_file_for_update(session, file_id)
            if (
                file_row is None
                or file_row.scan_state != "pending_upload"
                or file_row.upload_expires_at is None
                or ensure_utc(file_row.upload_expires_at) > now
            ):
                await session.rollback()
                continue
            released_size = int(file_row.size_bytes)
            owner_id = file_row.owner_id
            object_key = file_row.object_key
            next_version = int(file_row.version) + 1

            # Conditional CAS UPDATE ensures stale GC never overwrites scanning/clean
            # (or double-releases quota), even on SQLite where FOR UPDATE is a no-op.
            expire_result = await session.execute(
                update(FileRecord)
                .where(
                    FileRecord.id == file_id,
                    FileRecord.scan_state == "pending_upload",
                    FileRecord.upload_expires_at.is_not(None),
                    FileRecord.upload_expires_at <= now,
                )
                .values(
                    scan_state="expired",
                    version=FileRecord.version + 1,
                    updated_at=now,
                )
            )
            if int(getattr(expire_result, "rowcount", 0) or 0) != 1:
                await session.rollback()
                continue

            await lock_quota_for_update(session, "user", owner_id)
            await session.execute(
                update(FileVersionRecord)
                .where(
                    FileVersionRecord.file_id == file_id,
                    FileVersionRecord.scan_state == "pending_upload",
                )
                .values(scan_state="expired", purged_at=now)
            )
            released_ok = await release_reserved_quota(
                session,
                scope_type="user",
                scope_id=owner_id,
                reserved_bytes=released_size,
                release_file_count=1,
                now=now,
            )
            await publish_file_event(
                publisher,
                session,
                topic="file.purged",
                file_id=file_id,
                data={
                    "file_id": file_id,
                    "owner_id": owner_id,
                    "reason": "orphan_upload_expired",
                    "released_bytes": released_size if released_ok else 0,
                },
                version=next_version,
                occurred_at=now,
            )
            await session.commit()
            expired_count += 1
            if released_ok:
                bytes_released += released_size
            objects_to_delete.append(object_key)

    objects_deleted = 0
    for key in objects_to_delete:
        try:
            if await adapter.delete_object(key):
                objects_deleted += 1
        except StorageError as exc:
            logger.warning(
                "orphan_gc_delete_failed",
                extra={"object_key": key, "error_type": type(exc).__name__},
            )

    return OrphanGCResult(
        scanned=len(candidate_ids),
        expired=expired_count,
        bytes_released=bytes_released,
        objects_deleted=objects_deleted,
    )
