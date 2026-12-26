"""Alembic merge revision joining parallel Wave 3 branch heads (SC-01)."""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0007_wave3_merge"
down_revision: str | Sequence[str] | None = ("0006_notifications", "0006_storage")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
