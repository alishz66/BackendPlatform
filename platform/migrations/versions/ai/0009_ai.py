"""Alembic migration 0009_ai creating ai_runs, ai_budgets, and ai_proposals tables."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from platform_db.types import JSONPortable, UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "0009_ai"
down_revision: str | Sequence[str] | None = "0008_billing"
branch_labels: str | Sequence[str] | None = ("ai",)
depends_on: str | Sequence[str] | None = None

_BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
_COST_NUMERIC = sa.Numeric(precision=18, scale=6)


def upgrade() -> None:
    op.create_table(
        "ai_runs",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=128), nullable=False),
        sa.Column("is_admin", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("task", sa.String(length=32), nullable=False),
        sa.Column(
            "state",
            sa.String(length=32),
            server_default=sa.text("'queued'"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(length=64), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("reserved_tokens", _BIGINT, server_default=sa.text("0"), nullable=False),
        sa.Column("actual_tokens", _BIGINT, server_default=sa.text("0"), nullable=False),
        sa.Column(
            "reserved_cost_usd",
            _COST_NUMERIC,
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "actual_cost_usd",
            _COST_NUMERIC,
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("answer", sa.Text(), nullable=True),
        sa.Column("evidence_json", JSONPortable(), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column(
            "reservation_uncertain",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "task IN ('summarize', 'explain_metrics', 'search_knowledge', 'draft_report')",
            name="ck_ai_runs_task_valid",
        ),
        sa.CheckConstraint(
            "state IN ('queued', 'running', 'waiting_approval', 'done', 'failed', 'cancelled')",
            name="ck_ai_runs_state_valid",
        ),
        sa.CheckConstraint(
            "reserved_tokens >= 0",
            name="ck_ai_runs_reserved_tokens_non_negative",
        ),
        sa.CheckConstraint(
            "actual_tokens >= 0",
            name="ck_ai_runs_actual_tokens_non_negative",
        ),
        sa.CheckConstraint(
            "reserved_cost_usd >= 0",
            name="ck_ai_runs_reserved_cost_non_negative",
        ),
        sa.CheckConstraint(
            "actual_cost_usd >= 0",
            name="ck_ai_runs_actual_cost_non_negative",
        ),
        sa.CheckConstraint("version >= 1", name="ck_ai_runs_version_positive"),
        sa.PrimaryKeyConstraint("id", name="pk_ai_runs"),
    )
    op.create_index("ix_ai_runs_owner_created", "ai_runs", ["owner_id", "created_at"])
    op.create_index("ix_ai_runs_state_created", "ai_runs", ["state", "created_at"])
    op.create_index("ix_ai_runs_is_admin_state", "ai_runs", ["is_admin", "state"])

    op.create_table(
        "ai_budgets",
        sa.Column("scope_type", sa.String(length=32), nullable=False),
        sa.Column("scope_id", sa.String(length=128), nullable=False),
        sa.Column("period", sa.String(length=32), nullable=False),
        sa.Column("daily_token_limit", _BIGINT, server_default=sa.text("0"), nullable=False),
        sa.Column(
            "monthly_cost_limit_usd",
            _COST_NUMERIC,
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("used_tokens", _BIGINT, server_default=sa.text("0"), nullable=False),
        sa.Column("reserved_tokens", _BIGINT, server_default=sa.text("0"), nullable=False),
        sa.Column(
            "used_cost_usd",
            _COST_NUMERIC,
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "reserved_cost_usd",
            _COST_NUMERIC,
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "scope_type IN ('user', 'admin', 'global')",
            name="ck_ai_budgets_scope_type_valid",
        ),
        sa.CheckConstraint(
            "daily_token_limit >= 0",
            name="ck_ai_budgets_daily_token_limit_non_negative",
        ),
        sa.CheckConstraint(
            "monthly_cost_limit_usd >= 0",
            name="ck_ai_budgets_monthly_cost_limit_non_negative",
        ),
        sa.CheckConstraint(
            "used_tokens >= 0",
            name="ck_ai_budgets_used_tokens_non_negative",
        ),
        sa.CheckConstraint(
            "reserved_tokens >= 0",
            name="ck_ai_budgets_reserved_tokens_non_negative",
        ),
        sa.CheckConstraint(
            "used_cost_usd >= 0",
            name="ck_ai_budgets_used_cost_non_negative",
        ),
        sa.CheckConstraint(
            "reserved_cost_usd >= 0",
            name="ck_ai_budgets_reserved_cost_non_negative",
        ),
        sa.PrimaryKeyConstraint("scope_type", "scope_id", "period", name="pk_ai_budgets"),
    )

    op.create_table(
        "ai_proposals",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=128), nullable=False),
        sa.Column("target", sa.String(length=256), nullable=False),
        sa.Column("payload_json", JSONPortable(), nullable=False),
        sa.Column("canonical_digest", sa.String(length=64), nullable=False),
        sa.Column("requested_by", sa.String(length=128), nullable=False),
        sa.Column("approved_by", sa.String(length=128), nullable=True),
        sa.Column("expires_at", UTCDateTime(), nullable=False),
        sa.Column(
            "state",
            sa.String(length=32),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("decided_at", UTCDateTime(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "state IN ('pending', 'approved', 'rejected', 'expired', 'executed')",
            name="ck_ai_proposals_state_valid",
        ),
        sa.CheckConstraint(
            "approved_by IS NULL OR approved_by <> requested_by",
            name="ck_ai_proposals_no_self_approval",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["ai_runs.id"],
            name="fk_ai_proposals_run_id_ai_runs",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_ai_proposals"),
    )
    op.create_index(
        "ix_ai_proposals_state_expires",
        "ai_proposals",
        ["state", "expires_at"],
    )
    op.create_index(
        "ix_ai_proposals_run_created",
        "ai_proposals",
        ["run_id", "created_at"],
    )
    op.create_index(
        "ix_ai_proposals_created_id",
        "ai_proposals",
        ["created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_ai_proposals_created_id", table_name="ai_proposals")
    op.drop_index("ix_ai_proposals_run_created", table_name="ai_proposals")
    op.drop_index("ix_ai_proposals_state_expires", table_name="ai_proposals")
    op.drop_table("ai_proposals")
    op.drop_table("ai_budgets")
    op.drop_index("ix_ai_runs_is_admin_state", table_name="ai_runs")
    op.drop_index("ix_ai_runs_state_created", table_name="ai_runs")
    op.drop_index("ix_ai_runs_owner_created", table_name="ai_runs")
    op.drop_table("ai_runs")
