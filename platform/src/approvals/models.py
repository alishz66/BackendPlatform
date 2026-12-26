"""SQLAlchemy ORM model for HITL AI proposals."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from platform_db.base import Base, UTCTimestampMixin
from platform_db.types import JSONPortable, UTCDateTime

PROPOSAL_STATES: tuple[str, ...] = (
    "pending",
    "approved",
    "rejected",
    "expired",
    "executed",
)


def _uuid_str() -> str:
    return uuid.uuid4().hex


class AIProposalRecord(Base, UTCTimestampMixin):
    """Human-in-the-loop proposal produced by an AI run requiring MFA approval."""

    __tablename__ = "ai_proposals"
    __table_args__ = (
        CheckConstraint(
            "state IN ('pending', 'approved', 'rejected', 'expired', 'executed')",
            name="state_valid",
        ),
        CheckConstraint(
            "approved_by IS NULL OR approved_by <> requested_by",
            name="no_self_approval",
        ),
        Index("ix_ai_proposals_state_expires", "state", "expires_at"),
        Index("ix_ai_proposals_run_created", "run_id", "created_at"),
        Index("ix_ai_proposals_created_id", "created_at", "id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    run_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("ai_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    target: Mapped[str] = mapped_column(String(256), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSONPortable(),
        nullable=False,
        default=dict,
    )
    canonical_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    state: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    decided_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        nullable=True,
        default=None,
    )


__all__ = ["PROPOSAL_STATES", "AIProposalRecord"]
