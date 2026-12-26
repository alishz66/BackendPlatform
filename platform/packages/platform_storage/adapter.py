"""StorageAdapter protocol, DTOs, object key generator, and HMAC token utilities."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from platform_core.clock import utc_now

TokenMode = Literal["upload", "download"]
Disposition = Literal["attachment", "inline"]

_SAFE_NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_MIN_SIGNING_SECRET_BYTES = 16
_REQUIRED_CLAIM_KEYS: frozenset[str] = frozenset(
    {"file_id", "version_id", "object_key", "mode", "disposition", "max_bytes", "exp"}
)


class StorageError(Exception):
    """Base error raised by storage adapters."""


class ObjectNotFoundError(StorageError):
    """Raised when an object key does not exist in storage."""


class PathTraversalError(StorageError):
    """Raised when an object key attempts path traversal or escapes the storage root."""


class InvalidUploadTokenError(StorageError):
    """Raised when an HMAC upload/download token is malformed, tampered, or expired."""


class StoragePayloadTooLargeError(StorageError):
    """Raised when a streamed upload exceeds the signed max_bytes limit."""


class MultipartConstraintError(StorageError):
    """Raised when multipart upload parameters violate S3/storage constraints."""


@dataclass(frozen=True, slots=True)
class ObjectStat:
    """Metadata returned by ``stat_object`` and write operations."""

    object_key: str
    size_bytes: int
    content_type: str | None = None
    etag: str | None = None
    version_id: str | None = None
    sha256: str | None = None
    last_modified: datetime | None = None


@dataclass(frozen=True, slots=True)
class PresignedUrl:
    """Signed upload or download URL returned by a storage adapter."""

    url: str
    expires_at: datetime
    method: str = "PUT"
    headers: Mapping[str, str] = field(default_factory=dict)
    token: str | None = None


@dataclass(frozen=True, slots=True)
class MultipartInit:
    """Descriptor returned when initiating a multipart upload."""

    upload_id: str
    object_key: str
    bucket: str | None = None


@dataclass(frozen=True, slots=True)
class MultipartPart:
    """Single uploaded part in a multipart upload."""

    part_number: int
    etag: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class SignedTokenClaims:
    """Claims bound inside HMAC-SHA256 local upload/download tokens."""

    file_id: str
    version_id: int | str
    object_key: str
    mode: TokenMode
    disposition: Disposition
    max_bytes: int
    exp: int


def generate_object_key(namespace: str = "default") -> str:
    """Generate a random UUID object key decoupled from user-supplied filenames."""
    normalized = namespace.strip().lower()
    if not _SAFE_NAMESPACE_RE.fullmatch(normalized):
        raise ValueError(f"Invalid storage namespace: {namespace!r}.")
    return f"{normalized}/{uuid.uuid4().hex}"


def validate_object_key_syntax(object_key: str) -> str:
    """Reject empty, absolute, backslash, null-byte, or dot-segment object keys."""
    if not isinstance(object_key, str) or not object_key:
        raise PathTraversalError("Object key must be a non-empty string.")
    if "\x00" in object_key or "\\" in object_key or ":" in object_key:
        raise PathTraversalError("Object key contains forbidden path characters.")
    if object_key.startswith("/") or object_key.endswith("/"):
        raise PathTraversalError("Object key must be a relative non-directory path.")
    segments = object_key.split("/")
    for seg in segments:
        if not seg or seg in (".", ".."):
            raise PathTraversalError("Object key contains forbidden traversal segment.")
    return object_key


def normalize_signing_secret(signing_secret: bytes | str) -> bytes:
    """Normalize and validate HMAC signing secret length (>= 16 bytes)."""
    secret = signing_secret.encode("utf-8") if isinstance(signing_secret, str) else signing_secret
    if len(secret) < _MIN_SIGNING_SECRET_BYTES:
        raise ValueError(
            f"Storage signing secret must be at least {_MIN_SIGNING_SECRET_BYTES} bytes."
        )
    return secret


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(token_part: str) -> bytes:
    padding = "=" * (-len(token_part) % 4)
    return base64.urlsafe_b64decode((token_part + padding).encode("ascii"))


def build_hmac_token(
    claims: SignedTokenClaims,
    *,
    signing_secret: bytes | str,
) -> str:
    """Sign `(file_id, version_id, object_key, mode, disposition, max_bytes, exp)` with HMAC."""
    secret = normalize_signing_secret(signing_secret)
    if claims.mode not in ("upload", "download"):
        raise ValueError(f"Unsupported token mode: {claims.mode!r}.")
    if claims.disposition not in ("attachment", "inline"):
        raise ValueError(f"Unsupported disposition: {claims.disposition!r}.")
    if isinstance(claims.max_bytes, bool) or claims.max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer.")
    if isinstance(claims.exp, bool) or claims.exp <= 0:
        raise ValueError("exp must be a positive UNIX timestamp integer.")
    validate_object_key_syntax(claims.object_key)

    payload: dict[str, Any] = {
        "file_id": str(claims.file_id),
        "version_id": claims.version_id,
        "object_key": claims.object_key,
        "mode": claims.mode,
        "disposition": claims.disposition,
        "max_bytes": claims.max_bytes,
        "exp": claims.exp,
    }
    encoded_payload = _b64url_encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    signature = hmac.new(
        secret,
        encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{encoded_payload}.{_b64url_encode(signature)}"


def verify_hmac_token(
    token: str,
    *,
    signing_secret: bytes | str,
    expected_mode: TokenMode | None = None,
    now: datetime | None = None,
) -> SignedTokenClaims:
    """Verify HMAC-SHA256 signature, claim completeness, optional mode, and expiry."""
    secret = normalize_signing_secret(signing_secret)
    if not isinstance(token, str) or "." not in token:
        raise InvalidUploadTokenError("Malformed storage token.")
    parts = token.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise InvalidUploadTokenError("Malformed storage token.")
    encoded_payload, encoded_sig = parts

    expected_sig = hmac.new(
        secret,
        encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    try:
        actual_sig = _b64url_decode(encoded_sig)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise InvalidUploadTokenError("Malformed storage token signature.") from exc

    if not hmac.compare_digest(actual_sig, expected_sig):
        raise InvalidUploadTokenError("Invalid storage token signature.")

    try:
        raw_json = _b64url_decode(encoded_payload).decode("utf-8")
        data = json.loads(raw_json)
    except (binascii.Error, UnicodeDecodeError, UnicodeEncodeError, ValueError) as exc:
        raise InvalidUploadTokenError("Malformed storage token payload.") from exc

    if not isinstance(data, dict) or set(data.keys()) != _REQUIRED_CLAIM_KEYS:
        raise InvalidUploadTokenError("Storage token payload claims mismatch.")

    mode = data["mode"]
    disposition = data["disposition"]
    max_bytes = data["max_bytes"]
    exp = data["exp"]
    file_id = data["file_id"]
    version_id = data["version_id"]
    object_key = data["object_key"]

    if (
        not isinstance(file_id, str)
        or not file_id
        or not isinstance(version_id, (int, str))
        or isinstance(version_id, bool)
        or mode not in ("upload", "download")
        or disposition not in ("attachment", "inline")
        or isinstance(max_bytes, bool)
        or not isinstance(max_bytes, int)
        or max_bytes < 1
        or isinstance(exp, bool)
        or not isinstance(exp, int)
    ):
        raise InvalidUploadTokenError("Invalid storage token claim types.")

    validate_object_key_syntax(object_key)
    if expected_mode is not None and mode != expected_mode:
        raise InvalidUploadTokenError(
            f"Storage token mode {mode!r} does not match expected {expected_mode!r}."
        )

    current_ts = int((now or utc_now()).timestamp())
    if exp <= current_ts:
        raise InvalidUploadTokenError("Storage token has expired.")

    return SignedTokenClaims(
        file_id=file_id,
        version_id=version_id,
        object_key=object_key,
        mode=mode,
        disposition=disposition,
        max_bytes=max_bytes,
        exp=exp,
    )


@runtime_checkable
class StorageAdapter(Protocol):
    """Unified async object storage adapter contract (local filesystem and S3-compatible)."""

    async def create_presigned_put(
        self,
        *,
        file_id: str,
        version_id: int | str,
        object_key: str,
        content_type: str,
        size_bytes: int,
        expires_in: int = 900,
    ) -> PresignedUrl: ...

    async def create_presigned_multipart(
        self,
        *,
        object_key: str,
        content_type: str,
    ) -> MultipartInit: ...

    async def create_part_upload_url(
        self,
        *,
        file_id: str,
        version_id: int | str,
        object_key: str,
        upload_id: str,
        part_number: int,
        size_bytes: int,
        expires_in: int = 900,
    ) -> PresignedUrl: ...

    async def list_parts(
        self,
        *,
        object_key: str,
        upload_id: str,
    ) -> list[MultipartPart]: ...

    async def complete_multipart(
        self,
        *,
        object_key: str,
        upload_id: str,
        parts: Sequence[MultipartPart],
    ) -> ObjectStat: ...

    async def abort_multipart(
        self,
        *,
        object_key: str,
        upload_id: str,
    ) -> None: ...

    async def stat_object(
        self,
        object_key: str,
        *,
        version_id: str | None = None,
    ) -> ObjectStat: ...

    def open_stream(
        self,
        object_key: str,
        *,
        start: int = 0,
        end: int | None = None,
        chunk_size: int = 65_536,
    ) -> AsyncIterator[bytes]: ...

    async def create_presigned_get(
        self,
        *,
        file_id: str,
        version_id: int | str,
        object_key: str,
        filename: str,
        content_type: str,
        size_bytes: int,
        disposition: Disposition = "attachment",
        expires_in: int = 300,
    ) -> PresignedUrl: ...

    async def delete_object(
        self,
        object_key: str,
        *,
        version_id: str | None = None,
    ) -> bool: ...
