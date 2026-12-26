"""Versioned EventEnvelope contract and strict JSON/Stream serialization."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from platform_core.clock import ensure_utc, format_rfc3339

CURRENT_SCHEMA_VERSION = 1

STREAM_CORE = "jobs:core"
STREAM_STORAGE_SCAN = "jobs:storage_scan"
STREAM_STORAGE_DERIVATIVES = "jobs:storage_derivatives"

DEFAULT_TOPIC_STREAM_MAP: dict[str, str] = {
    "storage.scan": STREAM_STORAGE_SCAN,
    "storage.scan.*": STREAM_STORAGE_SCAN,
    "file.scan.*": STREAM_STORAGE_SCAN,
    "storage.derivatives": STREAM_STORAGE_DERIVATIVES,
    "storage.derivatives.*": STREAM_STORAGE_DERIVATIVES,
    "file.derivative.*": STREAM_STORAGE_DERIVATIVES,
}

_REQUIRED_ENVELOPE_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "event_id",
        "topic",
        "aggregate",
        "resource_id",
        "seq",
        "version",
        "occurred_at",
        "data",
    }
)


class EnvelopeValidationError(ValueError):
    """Raised when an event envelope fails strict schema or JSON validation."""


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise EnvelopeValidationError(f"Duplicate JSON key detected: {key!r}.")
        obj[key] = value
    return obj


def _reject_non_finite_constant(token: str) -> Any:
    raise EnvelopeValidationError(f"Non-finite JSON constant is forbidden: {token!r}.")


def _validate_json_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 32:
        raise EnvelopeValidationError("Event data nesting exceeds maximum depth (32).")
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise EnvelopeValidationError("Event data must not contain NaN or Infinity.")
        return value
    if isinstance(value, list):
        return [_validate_json_value(item, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        validated: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise EnvelopeValidationError("Event data object keys must be strings.")
            validated[k] = _validate_json_value(v, depth=depth + 1)
        return validated
    raise EnvelopeValidationError(f"Unsupported non-JSON value type: {type(value).__name__}.")


def resolve_stream_for_topic(
    topic: str,
    topic_stream_map: Mapping[str, str] | None = None,
    *,
    default_stream: str = STREAM_CORE,
) -> str:
    """Resolve the Redis Stream name for a topic via exact or wildcard prefix match."""
    cleaned = topic.strip()
    if not cleaned:
        raise ValueError("topic must be non-empty.")
    mapping = DEFAULT_TOPIC_STREAM_MAP if topic_stream_map is None else topic_stream_map
    exact = mapping.get(cleaned)
    if exact is not None:
        return exact

    best_stream: str | None = None
    best_prefix_len = -1
    for pattern, stream in mapping.items():
        if pattern.endswith(".*"):
            prefix = pattern[:-1]
            if cleaned.startswith(prefix) and len(prefix) > best_prefix_len:
                best_prefix_len = len(prefix)
                best_stream = stream
        elif (
            pattern.endswith(".")
            and cleaned.startswith(pattern)
            and len(pattern) > best_prefix_len
        ):
            best_prefix_len = len(pattern)
            best_stream = stream
    return best_stream if best_stream is not None else default_stream


class EventEnvelope(BaseModel):
    """Strict, immutable, versioned event envelope carried by Outbox and Redis Streams."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: int = Field(default=CURRENT_SCHEMA_VERSION, ge=1)
    event_id: str = Field(min_length=1, max_length=64)
    topic: str = Field(min_length=1, max_length=128)
    aggregate: str = Field(min_length=1, max_length=64)
    resource_id: str = Field(min_length=1, max_length=128)
    seq: int = Field(ge=0)
    version: int = Field(default=1, ge=1)
    occurred_at: datetime
    data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("event_id", "topic", "aggregate", "resource_id")
    @classmethod
    def _reject_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Field must not be blank.")
        if stripped != value:
            raise ValueError("Field must not have leading or trailing whitespace.")
        return value

    @field_validator("occurred_at", mode="before")
    @classmethod
    def _parse_and_require_utc(cls, value: Any) -> datetime:
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("occurred_at must be a valid RFC 3339 timestamp.") from exc
            return ensure_utc(parsed)
        if isinstance(value, datetime):
            return ensure_utc(value)
        raise ValueError("occurred_at must be a timezone-aware datetime or RFC 3339 string.")

    @field_validator("data")
    @classmethod
    def _validate_data(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _validate_json_value(value)

    def to_canonical_dict(self) -> dict[str, Any]:
        """Return a strictly JSON-safe dictionary preserving RFC 3339 UTC timestamp."""
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "topic": self.topic,
            "aggregate": self.aggregate,
            "resource_id": self.resource_id,
            "seq": self.seq,
            "version": self.version,
            "occurred_at": format_rfc3339(self.occurred_at),
            "data": self.data,
        }

    def to_json(self) -> str:
        """Serialize strictly to canonical JSON (rejects NaN/Infinity)."""
        try:
            return json.dumps(
                self.to_canonical_dict(),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise EnvelopeValidationError(f"Failed to serialize EventEnvelope: {exc}") from exc

    def to_stream_fields(self) -> dict[str, str]:
        """Encode envelope as flat string fields for Redis Streams XADD."""
        return {
            "envelope": self.to_json(),
            "event_id": self.event_id,
            "topic": self.topic,
            "schema_version": str(self.schema_version),
            "aggregate": self.aggregate,
            "resource_id": self.resource_id,
            "seq": str(self.seq),
            "version": str(self.version),
            "occurred_at": format_rfc3339(self.occurred_at),
        }

    @classmethod
    def from_json(cls, raw: str) -> EventEnvelope:
        """Strictly parse and validate an EventEnvelope from JSON text."""
        if not isinstance(raw, str) or not raw:
            raise EnvelopeValidationError("Envelope JSON must be a non-empty string.")
        try:
            parsed = json.loads(
                raw,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_non_finite_constant,
            )
        except EnvelopeValidationError:
            raise
        except (TypeError, ValueError) as exc:
            raise EnvelopeValidationError(f"Invalid envelope JSON: {exc}") from exc

        if not isinstance(parsed, dict):
            raise EnvelopeValidationError("Envelope JSON root must be an object.")
        return cls.from_mapping(parsed)

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> EventEnvelope:
        """Strictly construct an EventEnvelope from a raw mapping."""
        keys = set(payload.keys())
        missing = _REQUIRED_ENVELOPE_KEYS - keys
        extra = keys - _REQUIRED_ENVELOPE_KEYS
        if missing:
            raise EnvelopeValidationError(f"Missing envelope fields: {sorted(missing)}.")
        if extra:
            raise EnvelopeValidationError(f"Unexpected envelope fields: {sorted(extra)}.")
        try:
            return cls.model_validate(dict(payload))
        except (ValidationError, ValueError) as exc:
            raise EnvelopeValidationError(f"Invalid EventEnvelope: {exc}") from exc

    @classmethod
    def from_stream_fields(cls, fields: Mapping[str, str]) -> EventEnvelope:
        """Decode and cross-check an EventEnvelope from Redis Stream fields."""
        raw_envelope = fields.get("envelope")
        if not raw_envelope:
            raise EnvelopeValidationError("Stream message is missing 'envelope' field.")
        envelope = cls.from_json(raw_envelope)

        expected_headers = {
            "event_id": envelope.event_id,
            "topic": envelope.topic,
            "schema_version": str(envelope.schema_version),
            "aggregate": envelope.aggregate,
            "resource_id": envelope.resource_id,
            "seq": str(envelope.seq),
            "version": str(envelope.version),
            "occurred_at": format_rfc3339(envelope.occurred_at),
        }
        for key, expected in expected_headers.items():
            if key in fields and fields[key] != expected:
                raise EnvelopeValidationError(
                    f"Stream header mismatch for '{key}': header does not match envelope."
                )
        return envelope
