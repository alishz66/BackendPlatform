"""Generic billing SQLAlchemy ORM models (zero carts, orders, products, or coins)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from platform_core.clock import utc_now
from platform_db.base import Base, UTCTimestampMixin
from platform_db.types import JSONPortable, UTCDateTime

_BIGINT = BigInteger().with_variant(Integer(), "sqlite")

MAX_SAFE_IRR = 9_007_199_254_740_991

OPEN_ATTEMPT_STATUSES: tuple[str, ...] = ("created", "pending", "verifying", "unknown")
ACTIVE_REFUND_STATUSES: tuple[str, ...] = (
    "requested",
    "approved",
    "submitted",
    "unknown",
    "completed",
    "manual_required",
)


def _uuid_str() -> str:
    return uuid.uuid4().hex


class PaymentIntentRecord(Base, UTCTimestampMixin):
    """Generic payment intent issued by an authorized internal service (ADR-04, SC-11)."""

    __tablename__ = "payment_intents"
    __table_args__ = (
        UniqueConstraint("issuer", "reference", name="uq_payment_intents_issuer_reference"),
        CheckConstraint(
            f"amount_irr > 0 AND amount_irr <= {MAX_SAFE_IRR}",
            name="amount_irr_range",
        ),
        Index("ix_payment_intents_subject_created", "subject", "created_at"),
        Index("ix_payment_intents_expires_at", "expires_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    issuer: Mapped[str] = mapped_column(String(128), nullable=False)
    subject: Mapped[str] = mapped_column(String(128), nullable=False)
    reference: Mapped[str] = mapped_column(String(128), nullable=False)
    amount_irr: Mapped[int] = mapped_column(_BIGINT, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class PaymentAttemptRecord(Base, UTCTimestampMixin):
    """Single gateway attempt linked to a payment intent (max 1 open per intent)."""

    __tablename__ = "payment_attempts"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "merchant_alias",
            "provider_token",
            name="uq_payment_attempts_provider_token",
        ),
        CheckConstraint(
            "provider IN ('zarinpal', 'zibal', 'nextpay')",
            name="provider_valid",
        ),
        CheckConstraint(
            "unit IN ('IRR', 'IRT')",
            name="unit_valid",
        ),
        CheckConstraint(
            f"amount_irr > 0 AND amount_irr <= {MAX_SAFE_IRR}",
            name="amount_irr_range",
        ),
        CheckConstraint(
            f"sent_amount > 0 AND sent_amount <= {MAX_SAFE_IRR}",
            name="sent_amount_range",
        ),
        CheckConstraint(
            f"refunded_irr >= 0 AND refunded_irr <= {MAX_SAFE_IRR}",
            name="refunded_irr_range",
        ),
        CheckConstraint(
            "refunded_irr <= amount_irr",
            name="refunded_lte_amount",
        ),
        CheckConstraint(
            "status IN ("
            "'created', 'pending', 'verifying', 'unknown', 'paid', 'failed', "
            "'cancelled', 'refund_pending', 'partially_refunded', 'refunded'"
            ")",
            name="status_valid",
        ),
        Index("ix_payment_attempts_created_id", "created_at", "id"),
        Index("ix_payment_attempts_intent_created", "intent_id", "created_at"),
        Index("ix_payment_attempts_reconcile", "status", "next_check_at"),
        Index(
            "ix_payment_attempts_one_open_per_intent",
            "intent_id",
            unique=True,
            postgresql_where=text("status IN ('created', 'pending', 'verifying', 'unknown')"),
            sqlite_where=text("status IN ('created', 'pending', 'verifying', 'unknown')"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    intent_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("payment_intents.id", ondelete="RESTRICT"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    merchant_alias: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="default",
        server_default=text("'default'"),
    )
    provider_token: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    amount_irr: Mapped[int] = mapped_column(_BIGINT, nullable=False)
    sent_amount: Mapped[int] = mapped_column(_BIGINT, nullable=False)
    unit: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="created",
        server_default=text("'created'"),
    )
    reference: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    redirect_url: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    refunded_irr: Mapped[int] = mapped_column(
        _BIGINT,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    paid_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    verified_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True, default=None
    )
    next_check_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True, default=None
    )
    late_paid: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )


class PaymentEventRecord(Base):
    """Append-only redacted audit ledger of callbacks, verifies, reconciles, and anomalies."""

    __tablename__ = "payment_events"
    __table_args__ = (
        Index("ix_payment_events_intent_created", "intent_id", "created_at"),
        Index("ix_payment_events_attempt_created", "attempt_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    intent_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("payment_intents.id", ondelete="RESTRICT"),
        nullable=False,
    )
    attempt_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("payment_attempts.id", ondelete="RESTRICT"),
        nullable=True,
        default=None,
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[str | None] = mapped_column(String(256), nullable=True, default=None)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONPortable(),
        nullable=False,
        default=dict,
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class RefundRecord(Base, UTCTimestampMixin):
    """Two-person MFA refund record preventing self-approval and over-refunds."""

    __tablename__ = "refunds"
    __table_args__ = (
        CheckConstraint(
            f"amount_irr > 0 AND amount_irr <= {MAX_SAFE_IRR}",
            name="amount_irr_range",
        ),
        CheckConstraint(
            "status IN ("
            "'requested', 'approved', 'rejected', 'submitted', 'unknown', "
            "'completed', 'manual_required'"
            ")",
            name="status_valid",
        ),
        CheckConstraint(
            "approved_by IS NULL OR approved_by <> requested_by",
            name="no_self_approval",
        ),
        Index("ix_refunds_created_id", "created_at", "id"),
        Index("ix_refunds_payment_status", "payment_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    payment_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("payment_attempts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    amount_irr: Mapped[int] = mapped_column(_BIGINT, nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="requested",
        server_default=text("'requested'"),
    )
    reason: Mapped[str] = mapped_column(String(512), nullable=False)
    decision_reason: Mapped[str | None] = mapped_column(String(512), nullable=True, default=None)
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    provider_ref: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)


__all__ = [
    "ACTIVE_REFUND_STATUSES",
    "MAX_SAFE_IRR",
    "OPEN_ATTEMPT_STATUSES",
    "PaymentAttemptRecord",
    "PaymentEventRecord",
    "PaymentIntentRecord",
    "RefundRecord",
]
