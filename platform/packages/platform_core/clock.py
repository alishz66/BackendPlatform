"""UTC clock helpers and injectable clock protocol."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    """Protocol for injectable UTC clocks to keep tests deterministic."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC datetime."""
        ...


class SystemClock:
    """Default clock backed by the system UTC time."""

    def now(self) -> datetime:
        return utc_now()


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(UTC)


def ensure_utc(value: datetime) -> datetime:
    """Convert an aware datetime to UTC or reject naive datetimes."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Naive datetime is not allowed; provide a timezone-aware datetime.")
    return value.astimezone(UTC)


def format_rfc3339(value: datetime) -> str:
    """Format a timezone-aware datetime as an RFC 3339 UTC string ending in 'Z'."""
    return ensure_utc(value).isoformat().replace("+00:00", "Z")
