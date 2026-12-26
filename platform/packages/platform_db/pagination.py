"""Keyset cursor pagination helpers ordered by (created_at, id)."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Select, and_, or_
from sqlalchemy.orm import InstrumentedAttribute

from platform_core.clock import ensure_utc, format_rfc3339
from platform_core.errors import ValidationAppError

DEFAULT_PAGE_LIMIT = 20
MAX_PAGE_LIMIT = 100


@dataclass(frozen=True, slots=True)
class CursorPayload:
    """Decoded keyset cursor identifying the last seen (created_at, id) row."""

    created_at: datetime
    id: str


def clamp_limit(
    limit: int | None,
    *,
    default: int = DEFAULT_PAGE_LIMIT,
    max_limit: int = MAX_PAGE_LIMIT,
) -> int:
    """Validate and clamp pagination limit to [1, max_limit]."""
    if default < 1 or max_limit < default:
        raise ValueError("Pagination defaults must satisfy 1 <= default <= max_limit.")
    if limit is None:
        return default
    if limit < 1:
        raise ValidationAppError(
            "Pagination limit must be >= 1.",
            code="INVALID_LIMIT",
        )
    return min(limit, max_limit)


def encode_cursor(created_at: datetime, record_id: str) -> str:
    """Encode a UTC timestamp and record ID into a URL-safe opaque cursor string."""
    if not record_id:
        raise ValueError("record_id must be non-empty.")
    payload = {"id": str(record_id), "t": format_rfc3339(created_at)}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> CursorPayload:
    """Decode and strictly validate a base64url keyset cursor."""
    if not cursor or not isinstance(cursor, str):
        raise ValidationAppError("Invalid pagination cursor.", code="INVALID_CURSOR")
    padding = "=" * (-len(cursor) % 4)
    try:
        decoded = base64.urlsafe_b64decode(cursor + padding).decode("utf-8")
        data = json.loads(decoded)
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise ValidationAppError("Invalid pagination cursor.", code="INVALID_CURSOR") from exc

    if not isinstance(data, dict) or set(data.keys()) != {"t", "id"}:
        raise ValidationAppError("Invalid pagination cursor.", code="INVALID_CURSOR")

    raw_ts = data["t"]
    raw_id = data["id"]
    if not isinstance(raw_ts, str) or not isinstance(raw_id, str) or not raw_id:
        raise ValidationAppError("Invalid pagination cursor.", code="INVALID_CURSOR")

    try:
        parsed_dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        utc_dt = ensure_utc(parsed_dt)
    except ValueError as exc:
        raise ValidationAppError("Invalid pagination cursor.", code="INVALID_CURSOR") from exc

    return CursorPayload(created_at=utc_dt, id=raw_id)


def apply_keyset_pagination[SelectT: tuple[Any, ...]](
    stmt: Select[SelectT],
    *,
    created_at_col: InstrumentedAttribute[datetime],
    id_col: InstrumentedAttribute[Any],
    cursor: str | None = None,
    limit: int | None = None,
    default_limit: int = DEFAULT_PAGE_LIMIT,
    max_limit: int = MAX_PAGE_LIMIT,
    descending: bool = True,
) -> tuple[Select[SelectT], int]:
    """Apply keyset filter, deterministic (created_at, id) ordering, and limit + 1 fetch."""
    effective_limit = clamp_limit(limit, default=default_limit, max_limit=max_limit)

    if cursor is not None:
        parsed = decode_cursor(cursor)
        if descending:
            stmt = stmt.where(
                or_(
                    created_at_col < parsed.created_at,
                    and_(created_at_col == parsed.created_at, id_col < parsed.id),
                )
            )
        else:
            stmt = stmt.where(
                or_(
                    created_at_col > parsed.created_at,
                    and_(created_at_col == parsed.created_at, id_col > parsed.id),
                )
            )

    order_cols = (
        (created_at_col.desc(), id_col.desc())
        if descending
        else (created_at_col.asc(), id_col.asc())
    )
    stmt = stmt.order_by(*order_cols).limit(effective_limit + 1)
    return stmt, effective_limit


def build_cursor_page[T](
    rows: Sequence[T],
    *,
    limit: int,
    key_getter: Callable[[T], tuple[datetime, str]],
) -> tuple[list[T], str | None, bool]:
    """Slice limit + 1 fetched rows into (items, next_cursor, has_more)."""
    has_more = len(rows) > limit
    page_items = list(rows[:limit])
    next_cursor: str | None = None
    if has_more and page_items:
        last_ts, last_id = key_getter(page_items[-1])
        next_cursor = encode_cursor(last_ts, last_id)
    return page_items, next_cursor, has_more
