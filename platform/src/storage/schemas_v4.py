"""Strict OpenAPI v4.0.0 storage schemas (additionalProperties: false)."""

from __future__ import annotations

from datetime import datetime

from pydantic import Field, field_serializer, field_validator

from platform_core.clock import format_rfc3339
from platform_core.schemas import Ok, StrictSchema
from platform_storage.validation import DEFAULT_MAX_FILE_SIZE_BYTES


class UploadRequest(StrictSchema):
    """Strict request schema for POST /files/upload-url."""

    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=1, max_length=128)
    size: int = Field(ge=1, le=DEFAULT_MAX_FILE_SIZE_BYTES)

    @field_validator("size", mode="before")
    @classmethod
    def _reject_bool_size(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("File size must be an integer, not boolean.")
        return value


class Upload(StrictSchema):
    """Exact OpenAPI v4.0.0 Upload response schema ({id, url, expires_at})."""

    id: str
    url: str
    expires_at: datetime

    @field_serializer("expires_at")
    def _serialize_expires_at(self, value: datetime) -> str:
        return format_rfc3339(value)


class File(StrictSchema):
    """Exact OpenAPI v4.0.0 File response schema ({id, url, expires_at})."""

    id: str
    url: str
    expires_at: datetime

    @field_serializer("expires_at")
    def _serialize_expires_at(self, value: datetime) -> str:
        return format_rfc3339(value)


__all__ = ["File", "Ok", "Upload", "UploadRequest"]
