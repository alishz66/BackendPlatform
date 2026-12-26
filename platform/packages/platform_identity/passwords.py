"""Argon2id password hashing, 15-128 char policy, weak blocklist, and rehash upgrade."""

from __future__ import annotations

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

MIN_PASSWORD_LENGTH = 15
MAX_PASSWORD_LENGTH = 128

# Normalized lowercase blocklist of commonly abused or trivial passwords/phrases.
_COMMON_WEAK_PASSWORDS: frozenset[str] = frozenset(
    {
        "123456789012345",
        "1234567890123456",
        "0123456789012345",
        "password1234567",
        "password12345678",
        "passwordpassword",
        "qwertyuiopasdfg",
        "qwertyuiopasdfgh",
        "letmeinletmein1",
        "admin1234567890",
        "changeme1234567",
        "welcome12345678",
        "correcthorsebatterystaple",
        "aaaaaaaaaaaaaaaa",
        "1111111111111111",
        "0000000000000000",
        "abc123abc123abc",
        "p@ssw0rd1234567",
        "iloveyouiloveyou",
        "monkey123456789",
    }
)


class PasswordPolicyError(ValueError):
    """Raised when a candidate password violates length or strength rules."""


def validate_password_policy(password: str) -> str:
    """Enforce 15-128 character password policy without silent truncation."""
    if not isinstance(password, str):
        raise PasswordPolicyError("Password must be a string.")
    # Do NOT strip or truncate: preserve exact user-supplied characters.
    length = len(password)
    if length < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(
            f"Password must be at least {MIN_PASSWORD_LENGTH} characters long."
        )
    if length > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(
            f"Password must not exceed {MAX_PASSWORD_LENGTH} characters."
        )
    if not password.strip():
        raise PasswordPolicyError("Password must not consist solely of whitespace.")
    if password.lower() in _COMMON_WEAK_PASSWORDS:
        raise PasswordPolicyError("Password is too common or weak.")
    if len(set(password)) < 3:
        raise PasswordPolicyError("Password is too repetitive.")
    return password


class PasswordHasherService:
    """Argon2id hasher with transparent rehash-on-verify upgrade support."""

    def __init__(
        self,
        *,
        time_cost: int = 2,
        memory_cost: int = 65536,
        parallelism: int = 1,
        hash_len: int = 32,
        salt_len: int = 16,
    ) -> None:
        self._hasher = PasswordHasher(
            time_cost=time_cost,
            memory_cost=memory_cost,
            parallelism=parallelism,
            hash_len=hash_len,
            salt_len=salt_len,
            type=Type.ID,
        )
        # Precomputed dummy hash used to equalize login timing for unknown accounts.
        self._dummy_hash = self._hasher.hash("dummy-timing-equalizer-password-0000")

    def hash_password(self, password: str, *, enforce_policy: bool = True) -> str:
        """Validate policy (by default) and hash password using Argon2id."""
        if enforce_policy:
            validate_password_policy(password)
        return self._hasher.hash(password)

    def verify_password(self, password_hash: str, candidate: str) -> bool:
        """Verify candidate against an Argon2id hash in constant time."""
        if not password_hash or not candidate or len(candidate) > MAX_PASSWORD_LENGTH:
            return False
        try:
            return bool(self._hasher.verify(password_hash, candidate))
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    def verify_dummy(self, candidate: str) -> None:
        """Run a dummy Argon2id check to reduce account-existence timing side channels."""
        bounded = candidate[:MAX_PASSWORD_LENGTH] if candidate else "invalid"
        try:
            self._hasher.verify(self._dummy_hash, bounded)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return

    def needs_rehash(self, password_hash: str) -> bool:
        """Return True when the stored hash uses outdated Argon2id parameters."""
        try:
            return bool(self._hasher.check_needs_rehash(password_hash))
        except InvalidHashError:
            return True

    def verify_and_maybe_rehash(
        self, password_hash: str, candidate: str
    ) -> tuple[bool, str | None]:
        """Verify password and return `(valid, new_hash_if_rehash_needed)`."""
        if not self.verify_password(password_hash, candidate):
            return False, None
        if self.needs_rehash(password_hash):
            return True, self._hasher.hash(candidate)
        return True, None
