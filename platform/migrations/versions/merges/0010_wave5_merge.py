"""Alembic merge revision joining parallel Wave 5 branch heads (SC-01)."""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0010_wave5_merge"
down_revision: str | Sequence[str] | None = ("0009_bridge", "0009_ai", "0009_knowledge")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
