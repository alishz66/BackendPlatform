"""Core database ORM models: outbox, inbox, idempotency_keys, and feature_flags."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from platform_core.clock import utc_now
from platform_db.base import Base, UTCTimestampMixin, VersionMixin
from platform_db.types import JSONPortable, UTCDateTime

IdempotencyState = Literal["in_progress", "completed"]

_BIGINT_PK = BigInteger().with_variant(Integer(), "sqlite")


class OutboxEvent(Base, UTCTimestampMixin):
    """Transactional outbox record committed alongside domain state mutations."""

    __tablename__ = "outbox"
    __table_args__ = (
        CheckConstraint("seq >= 0", name="seq_non_negative"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint("payload_version >= 1", name="payload_version_positive"),
        Index("ix_outbox_pending", "processed_at", "next_attempt_at", "id"),
        Index("ix_outbox_aggregate_resource_seq", "aggregate", "resource_id", "seq"),
    )

    id: Mapped[int] = mapped_column(_BIGINT_PK, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    aggregate: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(128), nullable=False)
    seq: Mapped[int] = mapped_column(
        _BIGINT_PK,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    payload_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    topic: Mapped[str] = mapped_column(String(128), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONPortable(), nullable=False)
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    next_attempt_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
    )
    processed_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        nullable=True,
        default=None,
    )


class InboxEvent(Base):
    """Consumer deduplication log keyed by UNIQUE(consumer_name, event_id)."""

    __tablename__ = "inbox"
    __table_args__ = (
        UniqueConstraint("consumer_name", "event_id", name="uq_inbox_consumer_event"),
    )

    id: Mapped[int] = mapped_column(_BIGINT_PK, primary_key=True, autoincrement=True)
    consumer_name: Mapped[str] = mapped_column(String(128), nullable=False)
    event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    topic: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        default="",
        server_default=text("''"),
    )
    processed_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
    )


class IdempotencyRecord(Base, UTCTimestampMixin):
    """Persistent idempotency ledger keyed by UNIQUE(principal, operation, key)."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint(
            "principal",
            "operation",
            "key",
            name="uq_idempotency_principal_op_key",
        ),
        CheckConstraint("state IN ('in_progress', 'completed')", name="state_valid"),
        Index("ix_idempotency_expires_at", "expires_at"),
    )

    id: Mapped[int] = mapped_column(_BIGINT_PK, primary_key=True, autoincrement=True)
    principal: Mapped[str] = mapped_column(String(256), nullable=False)
    operation: Mapped[str] = mapped_column(String(128), nullable=False)
    key: Mapped[str] = mapped_column(String(256), nullable=False)
    body_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="in_progress",
        server_default=text("'in_progress'"),
    )
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    response_json: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(
        JSONPortable(),
        nullable=True,
        default=None,
    )
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class FeatureFlagRecord(Base, VersionMixin):
    """Database-backed versioned feature flag row."""

    __tablename__ = "feature_flags"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    description: Mapped[str] = mapped_column(
        String(512),
        nullable=False,
        default="",
        server_default=text("''"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )
