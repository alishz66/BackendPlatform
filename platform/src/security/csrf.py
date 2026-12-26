"""Session-bound HMAC-SHA256 CSRF token generator and constant-time validator."""

from __future__ import annotations

import hashlib
import hmac
import secrets

from platform_core.errors import ForbiddenError

CSRF_HEADER_NAME = "X-CSRF-Token"


def _to_secret_bytes(secret: bytes | str) -> bytes:
    raw = secret.encode("utf-8") if isinstance(secret, str) else secret
    if not raw:
        raise ValueError("CSRF secret must be non-empty.")
    return raw


def _sign_csrf(secret_bytes: bytes, session_id: str, nonce: str) -> str:
    payload = f"csrf\x00{session_id}\x00{nonce}".encode()
    return hmac.new(secret_bytes, payload, hashlib.sha256).hexdigest()


def generate_csrf_token(
    secret: bytes | str,
    session_id: str,
    *,
    nonce: str | None = None,
) -> str:
    """Issue a session-bound HMAC-SHA256 token formatted as `<nonce>.<hmac>`."""
    secret_bytes = _to_secret_bytes(secret)
    if not session_id or not session_id.strip():
        raise ValueError("session_id must be non-empty.")
    token_nonce = nonce if nonce is not None else secrets.token_hex(16)
    if not token_nonce or "." in token_nonce:
        raise ValueError("nonce must be non-empty and cannot contain '.'.")
    mac = _sign_csrf(secret_bytes, session_id, token_nonce)
    return f"{token_nonce}.{mac}"


def verify_csrf_token(
    secret: bytes | str,
    session_id: str,
    token: str | None,
) -> bool:
    """Verify a session-bound CSRF token using constant-time HMAC comparison."""
    secret_bytes = _to_secret_bytes(secret)
    if not session_id or not token:
        return False
    parts = token.strip().split(".")
    if len(parts) != 2:
        return False
    nonce, provided_mac = parts
    if not nonce or len(provided_mac) != 64:
        return False
    expected_mac = _sign_csrf(secret_bytes, session_id, nonce)
    return hmac.compare_digest(expected_mac, provided_mac)


def require_csrf_token(
    secret: bytes | str,
    session_id: str,
    token: str | None,
) -> None:
    """Raise 403 CSRF_INVALID if the supplied token is missing, malformed, or mismatched."""
    if not verify_csrf_token(secret, session_id, token):
        raise ForbiddenError("Invalid or missing CSRF token.", code="CSRF_INVALID")


class CSRFProtector:
    """Stateful convenience wrapper around the session-bound CSRF helpers."""

    def __init__(self, secret: bytes | str) -> None:
        self._secret = _to_secret_bytes(secret)

    def issue(self, session_id: str) -> str:
        """Issue a new CSRF token bound to `session_id`."""
        return generate_csrf_token(self._secret, session_id)

    def verify(self, session_id: str, token: str | None) -> bool:
        """Return True iff `token` matches `session_id`."""
        return verify_csrf_token(self._secret, session_id, token)

    def require(self, session_id: str, token: str | None) -> None:
        """Enforce CSRF token validity or raise 403 CSRF_INVALID."""
        require_csrf_token(self._secret, session_id, token)
