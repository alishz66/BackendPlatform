"""SQLAlchemy ORM model for one-way cross-app API Bridge grants (SC-12)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from platform_db.base import Base, UTCTimestampMixin, VersionMixin
from platform_db.types import JSONPortable, UTCDateTime

BRIDGE_GRANT_STATES: tuple[str, ...] = ("pending", "active", "revoked")


def _uuid_str() -> str:
    return uuid.uuid4().hex


class BridgeGrantRecord(Base, UTCTimestampMixin, VersionMixin):
    """One-way cross-app delegation grant stored in `bridge_grants`.

    The inherited `version` column is strictly internal (optimistic concurrency / audit)
    and MUST NEVER be exposed in the V4.0.0 `Grant` JSON response (`additionalProperties: false`).
    """

    __tablename__ = "bridge_grants"
    __table_args__ = (
        CheckConstraint("source <> target", name="source_ne_target"),
        CheckConstraint(
            "state IN ('pending', 'active', 'revoked')",
            name="state_valid",
        ),
        Index("ix_bridge_grants_state_expires", "state", "expires_at"),
        Index("ix_bridge_grants_source_target", "source", "target"),
        Index("ix_bridge_grants_created_id", "created_at", "id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    source: Mapped[str] = mapped_column(String(128), nullable=False)
    target: Mapped[str] = mapped_column(String(128), nullable=False)
    scopes_json: Mapped[list[str]] = mapped_column(
        JSONPortable(),
        nullable=False,
        default=list,
    )
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    state: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="pending",
        server_default="'pending'",
    )
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    accepted_by: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    revoked_by: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True, default=None
    )


__all__ = ["BRIDGE_GRANT_STATES", "BridgeGrantRecord"]
