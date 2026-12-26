"""Audit log service with mandatory pre-persistence redaction and keyset pagination."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from audit.models import AuditLogRecord
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_core.context import get_request_id
from platform_db.pagination import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    apply_keyset_pagination,
    build_cursor_page,
)
from platform_observability.redaction import mask_ip, redact_mapping, redact_string


class AuditService:
    """Persist redacted audit records and query them via keyset cursor pagination."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._clock: Clock = clock or SystemClock()

    async def record(
        self,
        *,
        actor_id: str | None,
        actor_type: str,
        action: str,
        resource_type: str,
        resource_id: str | None = None,
        outcome: str,
        reason: str | None = None,
        request_id: str | None = None,
        ip_address: str | None = None,
        ip_masked: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        created_at: datetime | None = None,
        session: AsyncSession | None = None,
    ) -> AuditLogRecord:
        """Redact metadata/reason, mask IP, and write an audit entry."""
        safe_metadata = redact_mapping(metadata)
        safe_reason = redact_string(reason)[:256] if reason is not None else None
        safe_ip = ip_masked if ip_masked is not None else mask_ip(ip_address)
        entry_ts = ensure_utc(created_at) if created_at is not None else self._clock.now()
        entry = AuditLogRecord(
            actor_id=actor_id,
            actor_type=actor_type,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome,
            reason=safe_reason,
            request_id=request_id or get_request_id(),
            ip_masked=safe_ip,
            metadata_json=safe_metadata,
            created_at=entry_ts,
        )

        if session is not None:
            session.add(entry)
            await session.flush()
            return entry

        async with self._session_factory() as owned_session:
            owned_session.add(entry)
            await owned_session.commit()
            await owned_session.refresh(entry)
            return entry

    async def list_entries(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        default_limit: int = DEFAULT_PAGE_LIMIT,
        max_limit: int = MAX_PAGE_LIMIT,
        resource_type: str | None = None,
        resource_id: str | None = None,
        actor_id: str | None = None,
        action: str | None = None,
        outcome: str | None = None,
    ) -> tuple[list[AuditLogRecord], str | None, bool]:
        """Query audit logs newest-first using deterministic (created_at, id) keyset cursors."""
        stmt: Select[Any] = select(AuditLogRecord)
        if resource_type is not None:
            stmt = stmt.where(AuditLogRecord.resource_type == resource_type)
        if resource_id is not None:
            stmt = stmt.where(AuditLogRecord.resource_id == resource_id)
        if actor_id is not None:
            stmt = stmt.where(AuditLogRecord.actor_id == actor_id)
        if action is not None:
            stmt = stmt.where(AuditLogRecord.action == action)
        if outcome is not None:
            stmt = stmt.where(AuditLogRecord.outcome == outcome)

        paginated_stmt, effective_limit = apply_keyset_pagination(
            stmt,
            created_at_col=AuditLogRecord.created_at,
            id_col=AuditLogRecord.id,
            cursor=cursor,
            limit=limit,
            default_limit=default_limit,
            max_limit=max_limit,
            descending=True,
        )
        async with self._session_factory() as session:
            rows = list((await session.scalars(paginated_stmt)).all())

        return build_cursor_page(
            rows,
            limit=effective_limit,
            key_getter=lambda row: (row.created_at, str(row.id)),
        )
