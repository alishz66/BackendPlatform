"""Strict Redis key namespacing and per-app ACL rule generation (ADR-02)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

DEFAULT_KEY_VERSION = "v4"

# Explicitly forbidden Redis commands in generated per-app ACL policies.
BANNED_REDIS_COMMANDS: tuple[str, ...] = (
    "FLUSHALL",
    "FLUSHDB",
    "KEYS",
    "CONFIG",
    "SHUTDOWN",
    "SCRIPT",
)

AclRole = Literal["cache", "control"]

_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WILDCARD_OR_BAD_KEY_CHARS = frozenset("*?[]{}\\\x00\r\n\t ")
_PASSWORD_BAD_CHARS = frozenset("\x00\r\n\t ")


def _validate_segment(value: str, label: str) -> str:
    """Validate a single namespace segment (reject empty, colons, wildcards, control chars)."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string.")
    if ":" in value:
        raise ValueError(f"{label} must not contain ':' (colon injection rejected).")
    if any(ch in _WILDCARD_OR_BAD_KEY_CHARS for ch in value):
        raise ValueError(f"{label} contains forbidden wildcard or whitespace characters.")
    if not _SEGMENT_RE.fullmatch(value):
        raise ValueError(
            f"{label} must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$."
        )
    return value


def validate_logical_key(logical_key: str) -> str:
    """Validate a logical key suffix appended after `{env}:{app_id}:{version}:`."""
    if not isinstance(logical_key, str) or not logical_key:
        raise ValueError("Redis logical key must be a non-empty string.")
    if logical_key.startswith(":") or logical_key.endswith(":") or "::" in logical_key:
        raise ValueError("Redis logical key must not start/end with ':' or contain '::'.")
    if any(
        ch in _WILDCARD_OR_BAD_KEY_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in logical_key
    ):
        raise ValueError("Redis logical key contains forbidden wildcard, control, or space chars.")
    return logical_key


@dataclass(frozen=True, slots=True)
class KeyNamespace:
    """Strict `{env}:{app_id}:{version}:{key}` namespace prefix for Redis isolation."""

    env: str
    app_id: str
    version: str = DEFAULT_KEY_VERSION

    def __post_init__(self) -> None:
        _validate_segment(self.env, "env")
        _validate_segment(self.app_id, "app_id")
        _validate_segment(self.version, "version")

    @property
    def prefix(self) -> str:
        """Return canonical namespace prefix ending in ':'."""
        return f"{self.env}:{self.app_id}:{self.version}:"

    @property
    def acl_pattern(self) -> str:
        """Return Redis ACL key/channel glob pattern restricting access to this app."""
        return f"{self.prefix}*"

    def key(self, logical_key: str) -> str:
        """Build a fully qualified, validated Redis key under this namespace."""
        return f"{self.prefix}{validate_logical_key(logical_key)}"

    def validate_scoped_key(self, full_key: str) -> str:
        """Ensure an already-built key belongs strictly to this namespace."""
        if not full_key.startswith(self.prefix):
            raise ValueError(f"Key is outside namespace prefix {self.prefix!r}.")
        remainder = full_key[len(self.prefix) :]
        validate_logical_key(remainder)
        return full_key


def generate_redis_acl_rule(
    app_id: str,
    env: str,
    role: AclRole = "cache",
    password_placeholder: str = "<REPLACE_WITH_SECRET>",
    *,
    version: str = DEFAULT_KEY_VERSION,
) -> str:
    """Generate a least-privilege Redis ACL rule scoped to `{env}:{app_id}:{version}:*`.

    DB indexes are never used as a security boundary; isolation is enforced via
    key/channel prefixes and explicit bans on dangerous administrative commands.
    """
    if role not in ("cache", "control"):
        raise ValueError(f"Unsupported ACL role: {role!r}. Expected 'cache' or 'control'.")
    if not password_placeholder or any(
        ch in _PASSWORD_BAD_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in password_placeholder
    ):
        raise ValueError("password_placeholder must be non-empty without whitespace/control chars.")

    ns = KeyNamespace(env=env, app_id=app_id, version=version)
    username = f"{ns.env}_{ns.app_id}_{role}"
    denied_tail = " ".join(
        [
            "-@dangerous",
            "-@admin",
            *(f"-{cmd}" for cmd in BANNED_REDIS_COMMANDS),
        ]
    )

    if role == "cache":
        return (
            f"user {username} on >{password_placeholder} "
            f"resetkeys ~{ns.acl_pattern} resetchannels "
            f"-@all +@read +@write +@keyspace +@string +PING {denied_tail}"
        )

    return (
        f"user {username} on >{password_placeholder} "
        f"resetkeys ~{ns.acl_pattern} resetchannels &{ns.acl_pattern} "
        f"-@all +@read +@write +@keyspace +@string +@stream +@pubsub +PING +EVAL +EVALSHA "
        f"{denied_tail}"
    )
