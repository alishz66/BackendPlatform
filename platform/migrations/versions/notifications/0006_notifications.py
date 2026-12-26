"""Alembic migration 0006_notifications creating notifications and email_suppressions."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from platform_db.types import UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "0006_notifications"
down_revision: str | Sequence[str] | None = "0005_jobs"
branch_labels: str | Sequence[str] | None = ("notifications",)
depends_on: str | Sequence[str] | None = None

_BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "notifications",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column(
            "app_id",
            sa.String(length=64),
            server_default=sa.text("'core'"),
            nullable=False,
        ),
        sa.Column("recipient_id", sa.String(length=64), nullable=False),
        sa.Column("template_id", sa.String(length=64), nullable=False),
        sa.Column("channel", sa.String(length=16), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("provider_message_id", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column(
            "cost_irr",
            _BIGINT,
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "channel IN ('sms', 'email', 'push')",
            name="ck_notifications_channel_valid",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'sent', 'failed', 'suppressed', 'budget_exceeded')",
            name="ck_notifications_status_valid",
        ),
        sa.CheckConstraint(
            "cost_irr >= 0",
            name="ck_notifications_cost_irr_non_negative",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_notifications"),
    )
    op.create_index(
        "ix_notifications_created_id",
        "notifications",
        ["created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_notifications_channel_created_id",
        "notifications",
        ["channel", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_notifications_app_created",
        "notifications",
        ["app_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_notifications_recipient_created",
        "notifications",
        ["recipient_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "email_suppressions",
        sa.Column("email_hash", sa.String(length=64), nullable=False),
        sa.Column("email_masked", sa.String(length=254), nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=False),
        sa.Column("provider_code", sa.String(length=32), nullable=True),
        sa.Column("bounced_at", UTCDateTime(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("email_hash", name="pk_email_suppressions"),
    )
    op.create_index(
        "ix_email_suppressions_bounced_at",
        "email_suppressions",
        ["bounced_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_email_suppressions_bounced_at", table_name="email_suppressions")
    op.drop_table("email_suppressions")
    op.drop_index("ix_notifications_recipient_created", table_name="notifications")
    op.drop_index("ix_notifications_app_created", table_name="notifications")
    op.drop_index("ix_notifications_channel_created_id", table_name="notifications")
    op.drop_index("ix_notifications_created_id", table_name="notifications")
    op.drop_table("notifications")
