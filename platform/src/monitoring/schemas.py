"""Strict OpenAPI v4.0.0 schemas for the 5 ops operations."""

from __future__ import annotations

from datetime import datetime

from pydantic import Field

from platform_core.schemas import StrictSchema


class Ops(StrictSchema):
    """Operational health summary matching OpenAPI Ops."""

    health: str
    backup_age_seconds: int
    queue_lag_seconds: int
    incidents: int


class Metric(StrictSchema):
    """Low-cardinality operational metric matching OpenAPI Metric."""

    key: str
    value: str
    as_of: datetime


class Job(StrictSchema):
    """Background job summary matching OpenAPI Job."""

    id: str
    state: str
    attempts: int


class JobPage(StrictSchema):
    """Cursor-paginated job list matching OpenAPI JobPage."""

    items: list[Job]
    next_cursor: str | None = None


class Flag(StrictSchema):
    """Versioned feature flag matching OpenAPI Flag."""

    key: str
    enabled: bool
    version: int


class FlagUpdateRequest(StrictSchema):
    """Request body for put_admin_flags_key preserving V4 body.version (D-13)."""

    enabled: bool
    version: int = Field(ge=0)
