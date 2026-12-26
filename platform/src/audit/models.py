"""Audit log ORM model."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from platform_core.clock import utc_now
from platform_db.base import Base
from platform_db.types import JSONPortable, UTCDateTime

_BIGINT_PK = BigInteger().with_variant(Integer(), "sqlite")


class AuditLogRecord(Base):
    """Append-oriented audit event record with redacted metadata."""

    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_log_created_at_id", "created_at", "id"),
        Index("ix_audit_log_resource_type_id", "resource_type", "resource_id"),
    )

    id: Mapped[int] = mapped_column(_BIGINT_PK, primary_key=True, autoincrement=True)
    actor_id: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(256), nullable=True, default=None)
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    ip_masked: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONPortable(),
        nullable=False,
        default=dict,
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
    )
