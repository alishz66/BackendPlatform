"""Canonical OpenAPI v4.0.0 shared schemas with strict additionalProperties=false."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

AuthMode = Literal["public", "optional", "required"]


class StrictSchema(BaseModel):
    """Base model enforcing OpenAPI additionalProperties: false."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class FieldError(StrictSchema):
    """Field-level validation error matching OpenAPI FieldError."""

    field: str
    message: str


class Error(StrictSchema):
    """Standard error envelope matching OpenAPI Error."""

    code: str
    message: str
    request_id: str
    retry_after: int | None = None
    fields: list[FieldError] | None = None


class Ok(StrictSchema):
    """Health/acknowledgement envelope matching OpenAPI Ok."""

    ok: bool


class Config(StrictSchema):
    """Public runtime configuration matching OpenAPI Config."""

    app_id: str
    modules: list[str]
    auth_mode: AuthMode
    channels: list[str]
    currency: str
    providers: list[str]


class CursorPage[T](StrictSchema):
    """Generic keyset cursor pagination envelope."""

    items: list[T]
    next_cursor: str | None = None
    has_more: bool = Field(default=False)
