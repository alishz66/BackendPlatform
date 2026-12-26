"""Linear Alembic migration 0005_jobs creating event_sequences, dead_letter_jobs, scheduled_jobs."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from platform_db.types import JSONPortable, UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "0005_jobs"
down_revision: str | Sequence[str] | None = "0004_admin"
branch_labels: str | Sequence[str] | None = ("jobs",)
depends_on: str | Sequence[str] | None = None

_BIGINT_PK = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "event_sequences",
        sa.Column("topic", sa.String(length=128), nullable=False),
        sa.Column("resource_id", sa.String(length=128), nullable=False),
        sa.Column(
            "last_seq",
            _BIGINT_PK,
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "last_seq >= 0",
            name="ck_event_sequences_last_seq_non_negative",
        ),
        sa.PrimaryKeyConstraint("topic", "resource_id", name="pk_event_sequences"),
    )

    op.create_table(
        "dead_letter_jobs",
        sa.Column("id", _BIGINT_PK, autoincrement=True, nullable=False),
        sa.Column("event_id", sa.String(length=64), nullable=False),
        sa.Column("consumer_name", sa.String(length=128), nullable=False),
        sa.Column("stream_name", sa.String(length=128), nullable=False),
        sa.Column(
            "stream_message_id",
            sa.String(length=64),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column("topic", sa.String(length=128), nullable=False),
        sa.Column("aggregate", sa.String(length=64), nullable=False),
        sa.Column("resource_id", sa.String(length=128), nullable=False),
        sa.Column(
            "seq",
            _BIGINT_PK,
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("payload_json", JSONPortable(), nullable=False),
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column(
            "last_error",
            sa.String(length=1024),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column(
            "state",
            sa.String(length=32),
            server_default=sa.text("'dead_letter'"),
            nullable=False,
        ),
        sa.Column("retried_at", UTCDateTime(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint("attempts >= 1", name="ck_dead_letter_jobs_attempts_positive"),
        sa.CheckConstraint("seq >= 0", name="ck_dead_letter_jobs_seq_non_negative"),
        sa.CheckConstraint(
            "state IN ('dead_letter', 'requeued', 'resolved')",
            name="ck_dead_letter_jobs_state_valid",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_dead_letter_jobs"),
        sa.UniqueConstraint(
            "consumer_name",
            "event_id",
            name="uq_dead_letter_jobs_consumer_event",
        ),
    )
    op.create_index(
        "ix_dead_letter_jobs_state_created",
        "dead_letter_jobs",
        ["state", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_dead_letter_jobs_created_id",
        "dead_letter_jobs",
        ["created_at", "id"],
        unique=False,
    )

    op.create_table(
        "scheduled_jobs",
        sa.Column("job_name", sa.String(length=128), nullable=False),
        sa.Column("interval_sec", sa.Integer(), nullable=False),
        sa.Column("lease_owner", sa.String(length=128), nullable=True),
        sa.Column("lease_until", UTCDateTime(), nullable=True),
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("next_run_at", UTCDateTime(), nullable=False),
        sa.Column("last_error", sa.String(length=1024), nullable=True),
        sa.Column(
            "state",
            sa.String(length=32),
            server_default=sa.text("'idle'"),
            nullable=False,
        ),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "interval_sec >= 1",
            name="ck_scheduled_jobs_interval_sec_positive",
        ),
        sa.CheckConstraint(
            "attempts >= 0",
            name="ck_scheduled_jobs_attempts_non_negative",
        ),
        sa.CheckConstraint(
            "state IN ('idle', 'running', 'retrying', 'failed', 'disabled')",
            name="ck_scheduled_jobs_state_valid",
        ),
        sa.PrimaryKeyConstraint("job_name", name="pk_scheduled_jobs"),
    )
    op.create_index(
        "ix_scheduled_jobs_due",
        "scheduled_jobs",
        ["state", "next_run_at", "lease_until"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_scheduled_jobs_due", table_name="scheduled_jobs")
    op.drop_table("scheduled_jobs")
    op.drop_index("ix_dead_letter_jobs_created_id", table_name="dead_letter_jobs")
    op.drop_index("ix_dead_letter_jobs_state_created", table_name="dead_letter_jobs")
    op.drop_table("dead_letter_jobs")
    op.drop_table("event_sequences")
