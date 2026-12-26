"""Alembic migration 0009_bridge creating the one-way bridge_grants table."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from platform_db.types import JSONPortable, UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "0009_bridge"
down_revision: str | Sequence[str] | None = "0008_billing"
branch_labels: str | Sequence[str] | None = ("bridge",)
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bridge_grants",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=128), nullable=False),
        sa.Column("target", sa.String(length=128), nullable=False),
        sa.Column("scopes_json", JSONPortable(), nullable=False),
        sa.Column("expires_at", UTCDateTime(), nullable=False),
        sa.Column(
            "state",
            sa.String(length=16),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("requested_by", sa.String(length=128), nullable=False),
        sa.Column("accepted_by", sa.String(length=128), nullable=True),
        sa.Column("revoked_by", sa.String(length=128), nullable=True),
        sa.Column("revoked_at", UTCDateTime(), nullable=True),
        sa.Column(
            "version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint("source <> target", name="ck_bridge_grants_source_ne_target"),
        sa.CheckConstraint(
            "state IN ('pending', 'active', 'revoked')",
            name="ck_bridge_grants_state_valid",
        ),
        sa.CheckConstraint("version >= 1", name="ck_bridge_grants_version_positive"),
        sa.PrimaryKeyConstraint("id", name="pk_bridge_grants"),
    )
    op.create_index(
        "ix_bridge_grants_state_expires",
        "bridge_grants",
        ["state", "expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_bridge_grants_source_target",
        "bridge_grants",
        ["source", "target"],
        unique=False,
    )
    op.create_index(
        "ix_bridge_grants_created_id",
        "bridge_grants",
        ["created_at", "id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_bridge_grants_created_id", table_name="bridge_grants")
    op.drop_index("ix_bridge_grants_source_target", table_name="bridge_grants")
    op.drop_index("ix_bridge_grants_state_expires", table_name="bridge_grants")
    op.drop_table("bridge_grants")
