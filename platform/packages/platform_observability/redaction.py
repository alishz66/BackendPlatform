"""Recursive PII, credential, and callback-parameter redaction utilities."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REDACTED = "[REDACTED]"
REDACTED_JWT = "[REDACTED_JWT]"
MAX_REDACT_DEPTH = 16

SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy_authorization",
        "cookie",
        "set_cookie",
        "x_csrf_token",
        "csrf_token",
        "csrf",
        "x_api_key",
        "api_key",
        "apikey",
        "password",
        "passwd",
        "pwd",
        "otp",
        "otp_code",
        "code",
        "totp",
        "mfa_code",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "reset_token",
        "reauth_token",
        "secret",
        "client_secret",
        "session_secret",
        "private_key",
        "merchant_secret",
        "encryption_master_key",
        # Payment callback query parameters
        "authority",
        "trackid",
        "track_id",
        "trans_id",
        "amount",
    }
)

SENSITIVE_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "authority",
        "trackid",
        "track_id",
        "trans_id",
        "amount",
        "token",
        "access_token",
        "refresh_token",
        "otp",
        "code",
        "api_key",
        "apikey",
        "x_api_key",
        "secret",
    }
)

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*")
_BASIC_RE = re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/]+=*")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&])"
    r"(authority|trackid|track_id|trans_id|amount|token|access_token|refresh_token"
    r"|otp|code|api_key|apikey|x-api-key|secret)"
    r"=([^&#\s]+)"
)
_HEADER_KV_RE = re.compile(
    r"(?i)\b("
    r"authorization|proxy-authorization|cookie|set-cookie|x-csrf-token|csrf[_-]?token|x-api-key"
    r"|api[_-]?key|password|otp|refresh[_-]?token|access[_-]?token"
    r"|reset[_-]?token|reauth[_-]?token|mfa[_-]?ticket|mfa[_-]?code|totp|token|secret"
    r")(\s*[:=]\s*)([^\r\n,;\s\"']+)"
)


def normalize_key(key: str) -> str:
    """Normalize a header or field name for case-insensitive secret matching."""
    return key.strip().lower().replace("-", "_")


def is_sensitive_key(key: str) -> bool:
    """Return True if the given field/header/query key must be scrubbed."""
    return normalize_key(key) in SENSITIVE_KEYS


def redact_url_query(url: str) -> str:
    """Scrub sensitive query parameters from a URL string while preserving structure."""
    if "?" not in url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return _QUERY_SECRET_RE.sub(rf"\1\2={REDACTED}", url)

    pairs = parse_qsl(parts.query, keep_blank_values=True)
    redacted_pairs = [
        (k, REDACTED if normalize_key(k) in SENSITIVE_QUERY_PARAMS else v)
        for k, v in pairs
    ]
    new_query = urlencode(redacted_pairs, doseq=True)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def redact_string(value: str) -> str:
    """Scrub Bearer/Basic tokens, JWTs, callback query params, and inline secrets."""
    if not value:
        return value
    scrubbed = _BEARER_RE.sub(f"Bearer {REDACTED}", value)
    scrubbed = _BASIC_RE.sub(f"Basic {REDACTED}", scrubbed)
    scrubbed = _JWT_RE.sub(REDACTED_JWT, scrubbed)
    scrubbed = _QUERY_SECRET_RE.sub(rf"\1\2={REDACTED}", scrubbed)
    scrubbed = _HEADER_KV_RE.sub(rf"\1\2{REDACTED}", scrubbed)
    return scrubbed


def redact_value(
    value: Any,
    *,
    _depth: int = 0,
    _seen: set[int] | None = None,
) -> Any:
    """Recursively redact sensitive keys and secret substrings in arbitrary structures."""
    if _depth >= MAX_REDACT_DEPTH:
        return REDACTED

    if value is None or isinstance(value, (bool, int, float)):
        return value

    if isinstance(value, str):
        return redact_string(value)

    if isinstance(value, (bytes, bytearray)):
        decoded = bytes(value).decode("utf-8", errors="replace")
        return redact_string(decoded)

    seen = set() if _seen is None else _seen
    obj_id = id(value)
    if isinstance(value, Mapping):
        if obj_id in seen:
            return "[CIRCULAR]"
        seen.add(obj_id)
        try:
            result: dict[str, Any] = {}
            for raw_k, raw_v in value.items():
                key = str(raw_k)
                if is_sensitive_key(key):
                    result[key] = REDACTED
                else:
                    result[key] = redact_value(raw_v, _depth=_depth + 1, _seen=seen)
            return result
        finally:
            seen.discard(obj_id)

    if isinstance(value, (list, tuple, set, frozenset)):
        if obj_id in seen:
            return "[CIRCULAR]"
        seen.add(obj_id)
        try:
            redacted_items = [redact_value(item, _depth=_depth + 1, _seen=seen) for item in value]
            if isinstance(value, tuple):
                return tuple(redacted_items)
            return redacted_items
        finally:
            seen.discard(obj_id)

    return redact_string(str(value))


def redact_mapping(data: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a deep-copied dictionary with all sensitive keys and values redacted."""
    if not data:
        return {}
    redacted = redact_value(data)
    return redacted if isinstance(redacted, dict) else {}


def mask_ip(ip_address: str | None) -> str | None:
    """Mask client IP addresses for audit logs (zero full-IP retention)."""
    if not ip_address:
        return None
    candidate = ip_address.strip()
    if not candidate:
        return None
    try:
        parsed = ipaddress.ip_address(candidate)
    except ValueError:
        return "invalid"
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    if isinstance(parsed, ipaddress.IPv4Address):
        octets = parsed.exploded.split(".")
        return f"{octets[0]}.{octets[1]}.{octets[2]}.x"
    network = ipaddress.ip_network(f"{parsed}/48", strict=False)
    return str(network.network_address) + "::"
