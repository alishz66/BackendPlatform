"""Strict OpenAPI StreamTicket and WebSocket frame schemas for realtime."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

MAX_FRAME_BYTES = 16_384


class FrameParseError(ValueError):
    """Raised when an incoming WebSocket frame is malformed or fails schema checks."""


class FrameTooLargeError(FrameParseError):
    """Raised when an incoming WebSocket frame exceeds MAX_FRAME_BYTES."""


class StreamTicket(BaseModel):
    """OpenAPI v4.0.0 StreamTicket (sole schema without additionalProperties: false)."""

    model_config = ConfigDict(extra="allow")

    ticket: str = Field(min_length=1)
    expires_in: int = Field(ge=1, le=30)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise FrameParseError(f"Duplicate JSON key: {key!r}.")
        obj[key] = value
    return obj


def _reject_non_finite(token: str) -> Any:
    raise FrameParseError(f"Non-finite JSON constant is forbidden: {token!r}.")


def _validate_non_blank(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("Field must not be blank.")
    if stripped != value:
        raise ValueError("Field must not have leading or trailing whitespace.")
    return value


class ClientAuthFrame(BaseModel):
    """Initial client authentication frame carrying a single-use WS ticket."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    op: Literal["auth"]
    ticket: str = Field(min_length=1, max_length=256)

    @field_validator("ticket")
    @classmethod
    def _clean_ticket(cls, value: str) -> str:
        return _validate_non_blank(value)


class ClientSubscribeFrame(BaseModel):
    """Subscribe (or reconnect with last_seq) to a `(topic, resource_id)` stream."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    op: Literal["subscribe"]
    topic: str = Field(min_length=1, max_length=128)
    resource_id: str = Field(min_length=1, max_length=128)
    last_seq: int | None = Field(default=None, ge=0)

    @field_validator("topic", "resource_id")
    @classmethod
    def _clean_identifiers(cls, value: str) -> str:
        return _validate_non_blank(value)


class ClientUnsubscribeFrame(BaseModel):
    """Unsubscribe from a `(topic, resource_id)` stream."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    op: Literal["unsubscribe"]
    topic: str = Field(min_length=1, max_length=128)
    resource_id: str = Field(min_length=1, max_length=128)

    @field_validator("topic", "resource_id")
    @classmethod
    def _clean_identifiers(cls, value: str) -> str:
        return _validate_non_blank(value)


class ClientPingFrame(BaseModel):
    """Client keepalive ping."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    op: Literal["ping"]
    ts: int | None = None


class ClientPongFrame(BaseModel):
    """Client keepalive pong."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    op: Literal["pong"]
    ts: int | None = None


ClientFrame = (
    ClientAuthFrame
    | ClientSubscribeFrame
    | ClientUnsubscribeFrame
    | ClientPingFrame
    | ClientPongFrame
)

_CLIENT_FRAME_MODELS: dict[str, type[BaseModel]] = {
    "auth": ClientAuthFrame,
    "subscribe": ClientSubscribeFrame,
    "unsubscribe": ClientUnsubscribeFrame,
    "ping": ClientPingFrame,
    "pong": ClientPongFrame,
}


def parse_client_frame(raw_text: str, *, max_frame_bytes: int = MAX_FRAME_BYTES) -> ClientFrame:
    """Strictly parse a UTF-8 JSON client frame with size, duplicate-key, and schema checks."""
    if not isinstance(raw_text, str):
        raise FrameParseError("WebSocket frame must be text.")
    if len(raw_text.encode("utf-8")) > max_frame_bytes:
        raise FrameTooLargeError(f"Frame exceeds maximum allowed size ({max_frame_bytes} bytes).")
    if not raw_text:
        raise FrameParseError("Empty WebSocket frame.")
    try:
        payload = json.loads(
            raw_text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite,
        )
    except FrameParseError:
        raise
    except (TypeError, ValueError) as exc:
        raise FrameParseError(f"Malformed JSON frame: {exc}") from exc

    if not isinstance(payload, dict):
        raise FrameParseError("WebSocket frame root must be a JSON object.")
    op = payload.get("op")
    if not isinstance(op, str) or op not in _CLIENT_FRAME_MODELS:
        raise FrameParseError("Unsupported or missing frame op.")
    model = _CLIENT_FRAME_MODELS[op]
    try:
        return model.model_validate(payload)  # type: ignore[return-value]
    except ValidationError as exc:
        raise FrameParseError(f"Invalid '{op}' frame: {exc.errors()[0]['msg']}") from exc


class ServerReadyFrame(BaseModel):
    """Sent immediately after successful first-message ticket auth."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    op: Literal["ready"] = "ready"
    heartbeat_sec: int = Field(ge=1)
    session_expires_at: str


class ServerSubscribedFrame(BaseModel):
    """Confirms an active subscription and current head sequence number."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    op: Literal["subscribed"] = "subscribed"
    topic: str
    resource_id: str
    last_seq: int = Field(ge=0)


class ServerUnsubscribedFrame(BaseModel):
    """Confirms removal of a subscription."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    op: Literal["unsubscribed"] = "unsubscribed"
    topic: str
    resource_id: str


class ServerEventFrame(BaseModel):
    """Delivers an ordered, deduplicated domain event to an authorized subscriber."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    op: Literal["event"] = "event"
    event_id: str = Field(min_length=1, max_length=64)
    topic: str = Field(min_length=1, max_length=128)
    resource_id: str = Field(min_length=1, max_length=128)
    seq: int = Field(ge=0)
    version: int = Field(default=1, ge=1)
    occurred_at: str
    data: dict[str, Any] = Field(default_factory=dict)


class ServerSyncRequiredFrame(BaseModel):
    """Signals the client to resync via REST snapshot before closing with 4408."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    op: Literal["sync_required"] = "sync_required"
    reason: str
    topic: str | None = None
    resource_id: str | None = None
    latest_seq: int | None = None


class ServerErrorFrame(BaseModel):
    """Non-fatal structured frame error."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    op: Literal["error"] = "error"
    code: str
    message: str


class ServerPingFrame(BaseModel):
    """Server keepalive ping."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    op: Literal["ping"] = "ping"
    ts: int


class ServerPongFrame(BaseModel):
    """Server keepalive pong."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    op: Literal["pong"] = "pong"
    ts: int


ServerFrame = (
    ServerReadyFrame
    | ServerSubscribedFrame
    | ServerUnsubscribedFrame
    | ServerEventFrame
    | ServerSyncRequiredFrame
    | ServerErrorFrame
    | ServerPingFrame
    | ServerPongFrame
)


class SessionRevokedMessage(BaseModel):
    """Payload published on Redis Control `control.session_revoked` channel."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    principal_id: str | None = None
    session_id: str | None = None
    reason: str = "session_revoked"

    @model_validator(mode="after")
    def _require_target(self) -> SessionRevokedMessage:
        if not self.principal_id and not self.session_id:
            raise ValueError("Either principal_id or session_id is required.")
        return self


class RealtimeTicketMetadata(BaseModel):
    """Server-side ticket binding metadata stored hashed in Redis Control."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    principal_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    audience: str = Field(min_length=1)
    channel: Literal["user", "admin"]
    is_admin_session: bool
    roles: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    session_expires_at: str
    client_mode: Literal["web", "native"] = "web"
    issued_at: str
