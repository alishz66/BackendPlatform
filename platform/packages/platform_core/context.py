"""Request-scoped correlation context built on contextvars."""

from __future__ import annotations

import re
import uuid
from contextvars import ContextVar, Token

DEFAULT_REQUEST_ID_HEADER = "X-Request-ID"
_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_request_id_var: ContextVar[str | None] = ContextVar("platform_request_id", default=None)


def generate_request_id() -> str:
    """Generate a new correlation identifier."""
    return uuid.uuid4().hex


def sanitize_request_id(candidate: str | None) -> str:
    """Accept a safe client-provided request ID or generate a fresh one."""
    if candidate:
        stripped = candidate.strip()
        if _SAFE_REQUEST_ID_RE.match(stripped):
            return stripped
    return generate_request_id()


def get_request_id() -> str:
    """Return the active request ID, or generate a fallback ID if unset."""
    current = _request_id_var.get()
    if current is None:
        return generate_request_id()
    return current


def set_request_id(request_id: str) -> Token[str | None]:
    """Bind a request ID to the current async execution context."""
    return _request_id_var.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    """Restore the previous request ID contextvar state."""
    _request_id_var.reset(token)
