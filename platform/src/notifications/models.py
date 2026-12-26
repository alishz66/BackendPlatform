"""SQLAlchemy ORM models for notifications and permanent email bounce suppressions."""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from platform_core.clock import utc_now
from platform_db.base import Base, UTCTimestampMixin
from platform_db.types import UTCDateTime
from platform_identity.normalize import normalize_email

_BIGINT = BigInteger().with_variant(Integer(), "sqlite")


def _uuid_str() -> str:
    return uuid.uuid4().hex


def hash_email_for_suppression(email: str) -> str:
    """Return deterministic SHA-256 hex digest of a normalized email address."""
    normalized = normalize_email(email)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class NotificationRecord(Base, UTCTimestampMixin):
    """Secret-free notification delivery record (NEVER stores raw OTP or message body)."""

    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint("channel IN ('sms', 'email', 'push')", name="channel_valid"),
        CheckConstraint(
            "status IN ('pending', 'sent', 'failed', 'suppressed', 'budget_exceeded')",
            name="status_valid",
        ),
        CheckConstraint("cost_irr >= 0", name="cost_irr_non_negative"),
        Index("ix_notifications_created_id", "created_at", "id"),
        Index("ix_notifications_channel_created_id", "channel", "created_at", "id"),
        Index("ix_notifications_app_created", "app_id", "created_at"),
        Index("ix_notifications_recipient_created", "recipient_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    app_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="core",
        server_default=text("'core'"),
    )
    recipient_id: Mapped[str] = mapped_column(String(64), nullable=False)
    template_id: Mapped[str] = mapped_column(String(64), nullable=False)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_message_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True, default=None
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    cost_irr: Mapped[int] = mapped_column(
        _BIGINT,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)


class EmailSuppressionRecord(Base, UTCTimestampMixin):
    """Permanently bounced email suppression list stored as SHA-256 hash + masked preview."""

    __tablename__ = "email_suppressions"
    __table_args__ = (Index("ix_email_suppressions_bounced_at", "bounced_at"),)

    email_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    email_masked: Mapped[str] = mapped_column(String(254), nullable=False)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_code: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)
    bounced_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


__all__ = [
    "EmailSuppressionRecord",
    "NotificationRecord",
    "hash_email_for_suppression",
]
