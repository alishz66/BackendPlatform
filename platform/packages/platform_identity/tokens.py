"""Opaque refresh tokens, single-use action tokens, and constant-time HMAC digests."""

from __future__ import annotations

import hashlib
import hmac
import secrets

TOKEN_BYTES = 32


def generate_opaque_token(num_bytes: int = TOKEN_BYTES) -> str:
    """Generate a CSPRNG URL-safe opaque token with at least `num_bytes` bytes of entropy."""
    if num_bytes < TOKEN_BYTES:
        raise ValueError(f"num_bytes must be >= {TOKEN_BYTES}.")
    return secrets.token_urlsafe(num_bytes)


def hmac_sha256_hex(secret: bytes, domain: str, value: str) -> str:
    """Compute a domain-separated HMAC-SHA256 hex digest."""
    if not secret:
        raise ValueError("HMAC secret must be non-empty.")
    payload = f"{domain}\x00{value}".encode()
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def constant_time_equals(expected: str, candidate: str) -> bool:
    """Compare two strings using constant-time digest comparison."""
    return hmac.compare_digest(expected, candidate)


class TokenManager:
    """Issues and digests opaque refresh tokens and single-use email/reset/reauth tokens."""

    def __init__(self, pepper: bytes | str) -> None:
        raw = pepper.encode("utf-8") if isinstance(pepper, str) else pepper
        if not raw:
            raise ValueError("Token pepper must be non-empty.")
        self._pepper = raw

    def issue_refresh_token(self) -> tuple[str, str]:
        """Return `(raw_token, hmac_digest_hex)` for a 32-byte opaque refresh token."""
        raw = generate_opaque_token(TOKEN_BYTES)
        return raw, self.digest_refresh_token(raw)

    def digest_refresh_token(self, raw_token: str) -> str:
        """Compute domain-separated HMAC-SHA256 digest of a refresh token."""
        return hmac_sha256_hex(self._pepper, "refresh_token", raw_token)

    def verify_refresh_token(self, expected_digest: str, raw_token: str) -> bool:
        """Verify a raw refresh token against its stored digest in constant time."""
        if not expected_digest or not raw_token:
            return False
        candidate = self.digest_refresh_token(raw_token)
        return constant_time_equals(expected_digest, candidate)

    def issue_action_token(self, purpose: str) -> tuple[str, str]:
        """Return `(raw_token, hmac_digest_hex)` for a single-use purpose-bound token."""
        if not purpose or not purpose.strip():
            raise ValueError("purpose must be non-empty.")
        raw = generate_opaque_token(TOKEN_BYTES)
        return raw, self.digest_action_token(purpose, raw)

    def digest_action_token(self, purpose: str, raw_token: str) -> str:
        """Compute domain-separated HMAC-SHA256 digest for a single-use action token."""
        return hmac_sha256_hex(self._pepper, f"action:{purpose}", raw_token)

    def verify_action_token(self, purpose: str, expected_digest: str, raw_token: str) -> bool:
        """Verify a raw action token against its stored digest in constant time."""
        if not expected_digest or not raw_token:
            return False
        candidate = self.digest_action_token(purpose, raw_token)
        return constant_time_equals(expected_digest, candidate)
