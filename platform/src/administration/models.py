"""SQLAlchemy ORM models for the administration module."""

from __future__ import annotations

from typing import Any

from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from platform_db.base import Base, UTCTimestampMixin, VersionMixin
from platform_db.types import JSONPortable


class AppSettingRecord(Base, UTCTimestampMixin, VersionMixin):
    """Allowlisted public runtime setting stored with optimistic concurrency versioning."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value_json: Mapped[dict[str, Any]] = mapped_column(
        JSONPortable(),
        nullable=False,
        default=dict,
    )
    updated_by: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        default=None,
    )
