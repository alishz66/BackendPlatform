"""Alembic migration 0008_billing creating generic payment tables."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from platform_db.types import JSONPortable, UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "0008_billing"
down_revision: str | Sequence[str] | None = "0007_wave3_merge"
branch_labels: str | Sequence[str] | None = ("billing",)
depends_on: str | Sequence[str] | None = None

_BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
_MAX_SAFE_IRR = 9_007_199_254_740_991
_OPEN_STATUS_FILTER = "status IN ('created', 'pending', 'verifying', 'unknown')"


def upgrade() -> None:
    op.create_table(
        "payment_intents",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("issuer", sa.String(length=128), nullable=False),
        sa.Column("subject", sa.String(length=128), nullable=False),
        sa.Column("reference", sa.String(length=128), nullable=False),
        sa.Column("amount_irr", _BIGINT, nullable=False),
        sa.Column("expires_at", UTCDateTime(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            f"amount_irr > 0 AND amount_irr <= {_MAX_SAFE_IRR}",
            name="ck_payment_intents_amount_irr_range",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_payment_intents"),
        sa.UniqueConstraint(
            "issuer", "reference", name="uq_payment_intents_issuer_reference"
        ),
    )
    op.create_index(
        "ix_payment_intents_subject_created",
        "payment_intents",
        ["subject", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_payment_intents_expires_at",
        "payment_intents",
        ["expires_at"],
        unique=False,
    )

    op.create_table(
        "payment_attempts",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("intent_id", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column(
            "merchant_alias",
            sa.String(length=64),
            server_default=sa.text("'default'"),
            nullable=False,
        ),
        sa.Column("provider_token", sa.String(length=128), nullable=True),
        sa.Column("amount_irr", _BIGINT, nullable=False),
        sa.Column("sent_amount", _BIGINT, nullable=False),
        sa.Column("unit", sa.String(length=8), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'created'"),
            nullable=False,
        ),
        sa.Column("reference", sa.String(length=128), nullable=True),
        sa.Column("redirect_url", sa.Text(), nullable=True),
        sa.Column(
            "refunded_irr",
            _BIGINT,
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("paid_at", UTCDateTime(), nullable=True),
        sa.Column("verified_at", UTCDateTime(), nullable=True),
        sa.Column("next_check_at", UTCDateTime(), nullable=True),
        sa.Column(
            "late_paid",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "provider IN ('zarinpal', 'zibal', 'nextpay')",
            name="ck_payment_attempts_provider_valid",
        ),
        sa.CheckConstraint(
            "unit IN ('IRR', 'IRT')",
            name="ck_payment_attempts_unit_valid",
        ),
        sa.CheckConstraint(
            f"amount_irr > 0 AND amount_irr <= {_MAX_SAFE_IRR}",
            name="ck_payment_attempts_amount_irr_range",
        ),
        sa.CheckConstraint(
            f"sent_amount > 0 AND sent_amount <= {_MAX_SAFE_IRR}",
            name="ck_payment_attempts_sent_amount_range",
        ),
        sa.CheckConstraint(
            f"refunded_irr >= 0 AND refunded_irr <= {_MAX_SAFE_IRR}",
            name="ck_payment_attempts_refunded_irr_range",
        ),
        sa.CheckConstraint(
            "refunded_irr <= amount_irr",
            name="ck_payment_attempts_refunded_lte_amount",
        ),
        sa.CheckConstraint(
            "status IN ("
            "'created', 'pending', 'verifying', 'unknown', 'paid', 'failed', "
            "'cancelled', 'refund_pending', 'partially_refunded', 'refunded'"
            ")",
            name="ck_payment_attempts_status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["intent_id"],
            ["payment_intents.id"],
            name="fk_payment_attempts_intent_id_payment_intents",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_payment_attempts"),
        sa.UniqueConstraint(
            "provider",
            "merchant_alias",
            "provider_token",
            name="uq_payment_attempts_provider_token",
        ),
    )
    op.create_index(
        "ix_payment_attempts_created_id",
        "payment_attempts",
        ["created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_payment_attempts_intent_created",
        "payment_attempts",
        ["intent_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_payment_attempts_reconcile",
        "payment_attempts",
        ["status", "next_check_at"],
        unique=False,
    )
    op.create_index(
        "ix_payment_attempts_one_open_per_intent",
        "payment_attempts",
        ["intent_id"],
        unique=True,
        postgresql_where=sa.text(_OPEN_STATUS_FILTER),
        sqlite_where=sa.text(_OPEN_STATUS_FILTER),
    )

    op.create_table(
        "payment_events",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("intent_id", sa.String(length=64), nullable=False),
        sa.Column("attempt_id", sa.String(length=64), nullable=True),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=True),
        sa.Column("outcome", sa.String(length=32), nullable=False),
        sa.Column("detail", sa.String(length=256), nullable=True),
        sa.Column("metadata_json", JSONPortable(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["attempt_id"],
            ["payment_attempts.id"],
            name="fk_payment_events_attempt_id_payment_attempts",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["intent_id"],
            ["payment_intents.id"],
            name="fk_payment_events_intent_id_payment_intents",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_payment_events"),
    )
    op.create_index(
        "ix_payment_events_intent_created",
        "payment_events",
        ["intent_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_payment_events_attempt_created",
        "payment_events",
        ["attempt_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "refunds",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("payment_id", sa.String(length=64), nullable=False),
        sa.Column("amount_irr", _BIGINT, nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'requested'"),
            nullable=False,
        ),
        sa.Column("reason", sa.String(length=512), nullable=False),
        sa.Column("decision_reason", sa.String(length=512), nullable=True),
        sa.Column("requested_by", sa.String(length=128), nullable=False),
        sa.Column("approved_by", sa.String(length=128), nullable=True),
        sa.Column("provider_ref", sa.String(length=128), nullable=True),
        sa.Column("decided_at", UTCDateTime(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            f"amount_irr > 0 AND amount_irr <= {_MAX_SAFE_IRR}",
            name="ck_refunds_amount_irr_range",
        ),
        sa.CheckConstraint(
            "status IN ("
            "'requested', 'approved', 'rejected', 'submitted', 'unknown', "
            "'completed', 'manual_required'"
            ")",
            name="ck_refunds_status_valid",
        ),
        sa.CheckConstraint(
            "approved_by IS NULL OR approved_by <> requested_by",
            name="ck_refunds_no_self_approval",
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            ["payment_attempts.id"],
            name="fk_refunds_payment_id_payment_attempts",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_refunds"),
    )
    op.create_index(
        "ix_refunds_created_id",
        "refunds",
        ["created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_refunds_payment_status",
        "refunds",
        ["payment_id", "status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_refunds_payment_status", table_name="refunds")
    op.drop_index("ix_refunds_created_id", table_name="refunds")
    op.drop_table("refunds")
    op.drop_index("ix_payment_events_attempt_created", table_name="payment_events")
    op.drop_index("ix_payment_events_intent_created", table_name="payment_events")
    op.drop_table("payment_events")
    op.drop_index("ix_payment_attempts_one_open_per_intent", table_name="payment_attempts")
    op.drop_index("ix_payment_attempts_reconcile", table_name="payment_attempts")
    op.drop_index("ix_payment_attempts_intent_created", table_name="payment_attempts")
    op.drop_index("ix_payment_attempts_created_id", table_name="payment_attempts")
    op.drop_table("payment_attempts")
    op.drop_index("ix_payment_intents_expires_at", table_name="payment_intents")
    op.drop_index("ix_payment_intents_subject_created", table_name="payment_intents")
    op.drop_table("payment_intents")
