"""SQLAlchemy ORM models for AI runs and atomic token/cost budgets (SC-12)."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from platform_core.clock import utc_now
from platform_db.base import Base, UTCTimestampMixin, VersionMixin
from platform_db.types import JSONPortable, UTCDateTime

_BIGINT = BigInteger().with_variant(Integer(), "sqlite")
_COST_NUMERIC = Numeric(precision=18, scale=6, asdecimal=True)

AI_TASKS: tuple[str, ...] = (
    "summarize",
    "explain_metrics",
    "search_knowledge",
    "draft_report",
)

AI_RUN_STATES: tuple[str, ...] = (
    "queued",
    "running",
    "waiting_approval",
    "done",
    "failed",
    "cancelled",
)


def _uuid_str() -> str:
    return uuid.uuid4().hex


class AIRunRecord(Base, UTCTimestampMixin, VersionMixin):
    """Persisted AI execution state and exact Numeric(18,6) cost accounting."""

    __tablename__ = "ai_runs"
    __table_args__ = (
        CheckConstraint(
            "task IN ('summarize', 'explain_metrics', 'search_knowledge', 'draft_report')",
            name="task_valid",
        ),
        CheckConstraint(
            "state IN ('queued', 'running', 'waiting_approval', 'done', 'failed', 'cancelled')",
            name="state_valid",
        ),
        CheckConstraint("reserved_tokens >= 0", name="reserved_tokens_non_negative"),
        CheckConstraint("actual_tokens >= 0", name="actual_tokens_non_negative"),
        CheckConstraint("reserved_cost_usd >= 0", name="reserved_cost_non_negative"),
        CheckConstraint("actual_cost_usd >= 0", name="actual_cost_non_negative"),
        Index("ix_ai_runs_owner_created", "owner_id", "created_at"),
        Index("ix_ai_runs_state_created", "state", "created_at"),
        Index("ix_ai_runs_is_admin_state", "is_admin", "state"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    owner_id: Mapped[str] = mapped_column(String(128), nullable=False)
    is_admin: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    task: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="queued",
        server_default=text("'queued'"),
    )
    provider: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    reserved_tokens: Mapped[int] = mapped_column(
        _BIGINT,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    actual_tokens: Mapped[int] = mapped_column(
        _BIGINT,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    reserved_cost_usd: Mapped[Decimal] = mapped_column(
        _COST_NUMERIC,
        nullable=False,
        default=Decimal("0.000000"),
        server_default=text("0"),
    )
    actual_cost_usd: Mapped[Decimal] = mapped_column(
        _COST_NUMERIC,
        nullable=False,
        default=Decimal("0.000000"),
        server_default=text("0"),
    )
    answer: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    evidence_json: Mapped[list[str]] = mapped_column(
        JSONPortable(),
        nullable=False,
        default=list,
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    reservation_uncertain: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )


class AIBudgetRecord(Base):
    """Atomic token and Numeric(18,6) USD budget ledger per (scope_type, scope_id, period)."""

    __tablename__ = "ai_budgets"
    __table_args__ = (
        CheckConstraint(
            "scope_type IN ('user', 'admin', 'global')",
            name="scope_type_valid",
        ),
        CheckConstraint("daily_token_limit >= 0", name="daily_token_limit_non_negative"),
        CheckConstraint("monthly_cost_limit_usd >= 0", name="monthly_cost_limit_non_negative"),
        CheckConstraint("used_tokens >= 0", name="used_tokens_non_negative"),
        CheckConstraint("reserved_tokens >= 0", name="reserved_tokens_non_negative"),
        CheckConstraint("used_cost_usd >= 0", name="used_cost_non_negative"),
        CheckConstraint("reserved_cost_usd >= 0", name="reserved_cost_non_negative"),
    )

    scope_type: Mapped[str] = mapped_column(String(32), primary_key=True)
    scope_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    period: Mapped[str] = mapped_column(String(32), primary_key=True)
    daily_token_limit: Mapped[int] = mapped_column(
        _BIGINT,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    monthly_cost_limit_usd: Mapped[Decimal] = mapped_column(
        _COST_NUMERIC,
        nullable=False,
        default=Decimal("0.000000"),
        server_default=text("0"),
    )
    used_tokens: Mapped[int] = mapped_column(
        _BIGINT,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    reserved_tokens: Mapped[int] = mapped_column(
        _BIGINT,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    used_cost_usd: Mapped[Decimal] = mapped_column(
        _COST_NUMERIC,
        nullable=False,
        default=Decimal("0.000000"),
        server_default=text("0"),
    )
    reserved_cost_usd: Mapped[Decimal] = mapped_column(
        _COST_NUMERIC,
        nullable=False,
        default=Decimal("0.000000"),
        server_default=text("0"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )


__all__ = ["AI_RUN_STATES", "AI_TASKS", "AIBudgetRecord", "AIRunRecord"]
