"""Structured JSON logging formatter with correlation IDs and PII/secret redaction."""

from __future__ import annotations

import json
import logging
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any

from platform_core.clock import format_rfc3339
from platform_core.context import get_request_id
from platform_observability.redaction import redact_mapping, redact_string

_trace_id_var: ContextVar[str | None] = ContextVar("platform_trace_id", default=None)

_STANDARD_RECORD_ATTRS: frozenset[str] = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)

_RESERVED_OUTPUT_KEYS: frozenset[str] = frozenset(
    {"timestamp", "level", "logger", "message", "request_id", "trace_id", "exception_type"}
)


def get_trace_id() -> str | None:
    """Return the active trace ID for the current execution context, if any."""
    return _trace_id_var.get()


def set_trace_id(trace_id: str | None) -> Token[str | None]:
    """Bind a trace ID to the current execution context."""
    return _trace_id_var.set(trace_id)


def reset_trace_id(token: Token[str | None]) -> None:
    """Restore the previous trace ID contextvar state."""
    _trace_id_var.reset(token)


class JsonLogFormatter(logging.Formatter):
    """Single-line UTC JSON formatter that redacts secrets before serialization."""

    def format(self, record: logging.LogRecord) -> str:
        created_utc = datetime.fromtimestamp(record.created, tz=UTC)
        extra_raw: dict[str, Any] = {
            k: v
            for k, v in record.__dict__.items()
            if k not in _STANDARD_RECORD_ATTRS and k not in _RESERVED_OUTPUT_KEYS
        }

        request_id_raw = record.__dict__.get("request_id")
        request_id = (
            redact_string(str(request_id_raw))
            if request_id_raw is not None
            else get_request_id()
        )
        trace_id_raw = record.__dict__.get("trace_id") or get_trace_id()
        trace_id = redact_string(str(trace_id_raw)) if trace_id_raw is not None else None

        payload: dict[str, Any] = {
            "timestamp": format_rfc3339(created_utc),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_string(record.getMessage()),
            "request_id": request_id,
            "trace_id": trace_id,
        }

        if record.exc_info and record.exc_info[0] is not None:
            # Never emit raw tracebacks or exception args that could leak credentials.
            payload["exception_type"] = record.exc_info[0].__name__

        if extra_raw:
            payload.update(redact_mapping(extra_raw))

        return json.dumps(payload, default=str, ensure_ascii=False, separators=(",", ":"))


def configure_json_logging(level: int | str = logging.INFO) -> logging.Handler:
    """Configure the root logger with a single JSON handler (idempotent)."""
    root = logging.getLogger()
    root.setLevel(level)
    for existing in root.handlers:
        if isinstance(existing.formatter, JsonLogFormatter):
            return existing
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter())
    root.addHandler(handler)
    return handler
