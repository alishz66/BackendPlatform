"""Cross-dialect SQLAlchemy column types and index helpers (PostgreSQL + SQLite)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, Column, DateTime, Index, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Dialect
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import TypeDecorator

from platform_core.clock import ensure_utc


class UTCDateTime(TypeDecorator[datetime]):
    """Store UTC datetimes safely on PostgreSQL (TIMESTAMPTZ) and SQLite (UTC ISO).

    Rejects naive datetimes on bind and always returns timezone-aware UTC datetimes.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        if dialect.name == "postgresql":
            return dialect.type_descriptor(DateTime(timezone=True))
        return dialect.type_descriptor(DateTime(timezone=False))

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        utc_value = ensure_utc(value)
        if dialect.name == "postgresql":
            return utc_value
        # SQLite lacks native timezone storage; storing naive UTC preserves lexical ordering.
        return utc_value.replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class JSONPortable(TypeDecorator[Any]):
    """Use JSONB on PostgreSQL and standard JSON on SQLite/other dialects."""

    impl = JSON
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        if dialect.name == "postgresql":
            return dialect.type_descriptor(JSONB())
        return dialect.type_descriptor(JSON())


class UniqueNullsNotDistinctIndex:
    """Helper producing PG 15+ NULLS NOT DISTINCT indexes with SQLite COALESCE fallback."""

    def __init__(
        self,
        name: str,
        *columns: Column[Any],
        nullable_defaults: Mapping[str, Any] | None = None,
        postgresql_where: ColumnElement[bool] | None = None,
        sqlite_where: ColumnElement[bool] | None = None,
    ) -> None:
        if not name.strip():
            raise ValueError("Index name must be non-empty.")
        if not columns:
            raise ValueError("At least one column is required.")
        self.name = name
        self.columns: tuple[Column[Any], ...] = columns
        self.nullable_defaults: dict[str, Any] = dict(nullable_defaults or {})
        self.postgresql_where = postgresql_where
        self.sqlite_where = sqlite_where

    def build_postgresql(self) -> Index:
        """Build a PostgreSQL 15+ unique index treating NULL values as equal."""
        return Index(
            self.name,
            *self.columns,
            unique=True,
            postgresql_nulls_not_distinct=True,
            postgresql_where=self.postgresql_where,
        )

    def build_sqlite_coalesce(self) -> Index:
        """Build a SQLite functional unique index using COALESCE sentinels for NULL columns."""
        exprs: list[ColumnElement[Any]] = []
        for col in self.columns:
            if col.nullable:
                if col.name not in self.nullable_defaults:
                    raise ValueError(
                        f"Missing COALESCE sentinel in nullable_defaults for column '{col.name}'."
                    )
                exprs.append(func.coalesce(col, self.nullable_defaults[col.name]))
            else:
                exprs.append(col)
        return Index(
            self.name,
            *exprs,
            unique=True,
            sqlite_where=self.sqlite_where,
        )

    def for_dialect(self, dialect_name: str) -> Index:
        """Return the dialect-appropriate unique index."""
        normalized = dialect_name.strip().lower()
        if normalized == "postgresql":
            return self.build_postgresql()
        if normalized == "sqlite":
            return self.build_sqlite_coalesce()
        raise ValueError(f"Unsupported dialect '{dialect_name}' for UniqueNullsNotDistinctIndex.")


def unique_nulls_not_distinct_index(
    name: str,
    columns: Sequence[Column[Any]],
    *,
    dialect_name: str,
    nullable_defaults: Mapping[str, Any] | None = None,
    postgresql_where: ColumnElement[bool] | None = None,
    sqlite_where: ColumnElement[bool] | None = None,
) -> Index:
    """Convenience functional builder around :class:`UniqueNullsNotDistinctIndex`."""
    return UniqueNullsNotDistinctIndex(
        name,
        *columns,
        nullable_defaults=nullable_defaults,
        postgresql_where=postgresql_where,
        sqlite_where=sqlite_where,
    ).for_dialect(dialect_name)
