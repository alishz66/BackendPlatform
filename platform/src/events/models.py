"""ORM models for DB-persisted event sequences, dead-letter jobs, and scheduled jobs."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from platform_core.clock import utc_now
from platform_db.base import Base, UTCTimestampMixin
from platform_db.types import JSONPortable, UTCDateTime

DeadLetterState = Literal["dead_letter", "requeued", "resolved"]
ScheduledJobState = Literal["idle", "running", "retrying", "failed", "disabled"]

_BIGINT_PK = BigInteger().with_variant(Integer(), "sqlite")


class SequenceCounter(Base, UTCTimestampMixin):
    """DB-persisted monotonic sequence counter per (topic, resource_id) (SC-13)."""

    __tablename__ = "event_sequences"
    __table_args__ = (
        CheckConstraint("last_seq >= 0", name="last_seq_non_negative"),
    )

    topic: Mapped[str] = mapped_column(String(128), primary_key=True)
    resource_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    last_seq: Mapped[int] = mapped_column(
        _BIGINT_PK,
        nullable=False,
        default=0,
        server_default=text("0"),
    )


class DeadLetterJob(Base, UTCTimestampMixin):
    """Dead-letter queue record for events exhausting retries or failing schema checks."""

    __tablename__ = "dead_letter_jobs"
    __table_args__ = (
        UniqueConstraint(
            "consumer_name",
            "event_id",
            name="uq_dead_letter_jobs_consumer_event",
        ),
        CheckConstraint("attempts >= 1", name="attempts_positive"),
        CheckConstraint("seq >= 0", name="seq_non_negative"),
        CheckConstraint(
            "state IN ('dead_letter', 'requeued', 'resolved')",
            name="state_valid",
        ),
        Index("ix_dead_letter_jobs_state_created", "state", "created_at", "id"),
        Index("ix_dead_letter_jobs_created_id", "created_at", "id"),
    )

    id: Mapped[int] = mapped_column(_BIGINT_PK, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    consumer_name: Mapped[str] = mapped_column(String(128), nullable=False)
    stream_name: Mapped[str] = mapped_column(String(128), nullable=False)
    stream_message_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="",
        server_default=text("''"),
    )
    topic: Mapped[str] = mapped_column(String(128), nullable=False)
    aggregate: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(128), nullable=False)
    seq: Mapped[int] = mapped_column(
        _BIGINT_PK,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONPortable(), nullable=False)
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    last_error: Mapped[str] = mapped_column(
        String(1024),
        nullable=False,
        default="",
        server_default=text("''"),
    )
    state: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="dead_letter",
        server_default=text("'dead_letter'"),
    )
    retried_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        nullable=True,
        default=None,
    )


class ScheduledJobRecord(Base, UTCTimestampMixin):
    """Lease-coordinated distributed scheduler job state."""

    __tablename__ = "scheduled_jobs"
    __table_args__ = (
        CheckConstraint("interval_sec >= 1", name="interval_sec_positive"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint(
            "state IN ('idle', 'running', 'retrying', 'failed', 'disabled')",
            name="state_valid",
        ),
        Index("ix_scheduled_jobs_due", "state", "next_run_at", "lease_until"),
    )

    job_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    interval_sec: Mapped[int] = mapped_column(Integer, nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    lease_until: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        nullable=True,
        default=None,
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    next_run_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
    )
    last_error: Mapped[str | None] = mapped_column(String(1024), nullable=True, default=None)
    state: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="idle",
        server_default=text("'idle'"),
    )
