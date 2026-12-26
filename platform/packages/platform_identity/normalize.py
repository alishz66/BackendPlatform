"""Normalization helpers for Persian/Arabic digits, Iranian mobiles, and emails."""

from __future__ import annotations

import re
from typing import Literal

IdentifierKind = Literal["email", "mobile"]

# Persian (U+06F0..U+06F9) and Arabic-Indic (U+0660..U+0669) digits -> ASCII 0..9.
_DIGIT_TRANSLATION = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)

_MOBILE_DIGITS_RE = re.compile(r"^9\d{9}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_STRIP_SEPARATORS_RE = re.compile(r"[\s\-()]+")


def normalize_digits(value: str) -> str:
    """Convert Persian and Arabic-Indic digits to ASCII digits."""
    return value.translate(_DIGIT_TRANSLATION)


def normalize_email(value: str) -> str:
    """Trim whitespace and lowercase an email address; reject malformed values."""
    normalized = value.strip().lower()
    if not normalized or len(normalized) > 254 or not _EMAIL_RE.match(normalized):
        raise ValueError("Invalid email address.")
    local, domain = normalized.split("@", 1)
    if not local or not domain or len(local) > 64:
        raise ValueError("Invalid email address.")
    return normalized


def normalize_iranian_mobile(value: str) -> str:
    """Normalize Iranian mobile formats (09, ۰۹, 989, 00989, +989) to +989XXXXXXXXX."""
    cleaned = _STRIP_SEPARATORS_RE.sub("", normalize_digits(value.strip()))
    if cleaned.startswith("+98"):
        national = cleaned[3:]
    elif cleaned.startswith("0098"):
        national = cleaned[4:]
    elif cleaned.startswith("98") and len(cleaned) == 12:
        national = cleaned[2:]
    elif cleaned.startswith("0") and len(cleaned) == 11:
        national = cleaned[1:]
    else:
        national = cleaned

    if not _MOBILE_DIGITS_RE.match(national):
        raise ValueError("Invalid Iranian mobile number.")
    return f"+98{national}"


def detect_identifier_kind(value: str) -> IdentifierKind:
    """Detect whether an identifier string represents an email address or mobile number."""
    return "email" if "@" in value else "mobile"


def normalize_identifier(value: str) -> tuple[IdentifierKind, str]:
    """Normalize an email or Iranian mobile identifier and return `(kind, normalized_value)`."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Identifier must be non-empty.")
    kind = detect_identifier_kind(value)
    if kind == "email":
        return "email", normalize_email(value)
    return "mobile", normalize_iranian_mobile(value)


def mask_email(email: str) -> str:
    """Mask an email address for safe audit/log output."""
    if "@" not in email:
        return "***"
    local, domain = email.split("@", 1)
    prefix = local[:1] if local else ""
    return f"{prefix}***@{domain}"


def mask_mobile(mobile: str) -> str:
    """Mask an Iranian mobile number for safe audit/log output."""
    if len(mobile) < 6:
        return "***"
    return f"{mobile[:5]}****{mobile[-2:]}"
