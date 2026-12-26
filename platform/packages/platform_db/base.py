"""SQLAlchemy 2 Async declarative base and reusable UTC/versioning mixins."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, Integer, MetaData, text
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from platform_core.clock import utc_now
from platform_db.types import UTCDateTime

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(AsyncAttrs, DeclarativeBase):
    """Base declarative class shared by all platform database models."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class UTCTimestampMixin:
    """Mixin adding timezone-aware UTC created_at and updated_at columns."""

    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )


class VersionMixin:
    """Mixin adding optimistic concurrency version >= 1 column."""

    version: Mapped[int] = mapped_column(
        Integer,
        CheckConstraint("version >= 1", name="version_positive"),
        nullable=False,
        default=1,
        server_default=text("1"),
    )
