"""Additive V4.1b storage schemas (multipart, versions, purge, shares, preview)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field, field_serializer, field_validator, model_validator

from platform_core.clock import format_rfc3339
from platform_core.schemas import StrictSchema
from platform_storage.validation import MULTIPART_MAX_PARTS
from storage.models import ScanState

ShareTypeApi = Literal["principal", "signed_link"]
SharePermission = Literal["read", "download"]
DerivativeKind = Literal["thumb_sm", "thumb_md"]


def _reject_bool_int(value: object) -> object:
    if isinstance(value, bool):
        raise ValueError("Value must be an integer, not boolean.")
    return value


class MultipartInitiateRequest(StrictSchema):
    """Request payload for POST /files/multipart/initiate."""

    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=1, max_length=128)
    size_bytes: int = Field(ge=1)
    part_size_bytes: int = Field(ge=1)
    folder_id: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("size_bytes", "part_size_bytes", mode="before")
    @classmethod
    def _validate_ints(cls, value: object) -> object:
        return _reject_bool_int(value)


class MultipartPartUrl(StrictSchema):
    """Signed upload URL descriptor for a single multipart chunk."""

    part_number: int
    size_bytes: int
    url: str
    expires_at: datetime
    headers: dict[str, str] = Field(default_factory=dict)

    @field_serializer("expires_at")
    def _serialize_expires_at(self, value: datetime) -> str:
        return format_rfc3339(value)


class MultipartInitiateResponse(StrictSchema):
    """Response returned by POST /files/multipart/initiate."""

    file_id: str
    upload_id: str
    part_size_bytes: int
    total_parts: int
    parts: list[MultipartPartUrl]
    expires_at: datetime

    @field_serializer("expires_at")
    def _serialize_expires_at(self, value: datetime) -> str:
        return format_rfc3339(value)


class CompletedPartInput(StrictSchema):
    """Client-submitted part number and ETag pair for multipart completion."""

    part_number: int = Field(ge=1, le=MULTIPART_MAX_PARTS)
    etag: str = Field(min_length=1, max_length=256)

    @field_validator("part_number", mode="before")
    @classmethod
    def _validate_part_number(cls, value: object) -> object:
        return _reject_bool_int(value)


class MultipartCompleteRequest(StrictSchema):
    """Request payload for POST /files/{id}/multipart/complete."""

    parts: list[CompletedPartInput] = Field(min_length=1, max_length=MULTIPART_MAX_PARTS)


class FileVersionResponse(StrictSchema):
    """Immutable version snapshot representation for GET /files/{id}/versions."""

    id: str
    file_id: str
    version_number: int
    size_bytes: int
    sha256: str | None = None
    scan_state: ScanState
    purged_at: datetime | None = None
    created_by: str
    created_at: datetime

    @field_serializer("purged_at", "created_at")
    def _serialize_dt(self, value: datetime | None) -> str | None:
        return format_rfc3339(value) if value is not None else None


class FileVersionPage(StrictSchema):
    """Keyset-paginated list of FileVersionResponse records."""

    items: list[FileVersionResponse]
    next_cursor: str | None = None
    has_more: bool = False


class FilePurgeResponse(StrictSchema):
    """Response returned after permanently purging an unheld trashed file."""

    ok: bool = True
    file_id: str
    scan_state: ScanState = "purged"
    released_bytes: int
    purged_versions: int


class ShareCreateRequest(StrictSchema):
    """Request payload for POST /files/{id}/shares."""

    share_type: ShareTypeApi
    target_principal_id: str | None = Field(default=None, min_length=1, max_length=64)
    permission: SharePermission = "read"
    expires_at: datetime | None = None
    max_downloads: int | None = Field(default=None, ge=1)

    @field_validator("max_downloads", mode="before")
    @classmethod
    def _validate_max_downloads(cls, value: object) -> object:
        return _reject_bool_int(value)

    @model_validator(mode="after")
    def _validate_share_type_fields(self) -> ShareCreateRequest:
        if self.share_type == "signed_link":
            if self.expires_at is None:
                raise ValueError("expires_at is required for signed_link shares.")
            if self.target_principal_id is not None:
                raise ValueError("target_principal_id must be omitted for signed_link shares.")
        elif self.target_principal_id is None:
            raise ValueError("target_principal_id is required for principal shares.")
        return self


class ShareResponse(StrictSchema):
    """Share metadata representation (never exposes raw link token or digest)."""

    id: str
    file_id: str
    created_by: str
    share_type: ShareTypeApi
    target_principal_id: str | None = None
    permission: SharePermission
    expires_at: datetime | None = None
    max_downloads: int | None = None
    download_count: int
    revoked_at: datetime | None = None
    created_at: datetime

    @field_serializer("expires_at", "revoked_at", "created_at")
    def _serialize_dt(self, value: datetime | None) -> str | None:
        return format_rfc3339(value) if value is not None else None


class ShareCreateResponse(ShareResponse):
    """Creation response exposing raw signed_link token and URL strictly once."""

    token: str | None = None
    share_url: str | None = None


class SharePage(StrictSchema):
    """Keyset-paginated list of ShareResponse records."""

    items: list[ShareResponse]
    next_cursor: str | None = None
    has_more: bool = False


class ShareDownloadResponse(StrictSchema):
    """Short-lived signed download URL returned by public GET /files/shares/{token}."""

    file_id: str
    filename: str
    content_type: str
    size_bytes: int
    permission: SharePermission
    url: str
    expires_at: datetime
    headers: dict[str, str] = Field(default_factory=dict)
    remaining_downloads: int | None = None

    @field_serializer("expires_at")
    def _serialize_expires_at(self, value: datetime) -> str:
        return format_rfc3339(value)


class PreviewResponse(StrictSchema):
    """Short-lived signed derivative preview URL for GET /files/{id}/preview."""

    file_id: str
    version_number: int
    kind: DerivativeKind
    content_type: str
    size_bytes: int
    url: str
    expires_at: datetime
    headers: dict[str, str] = Field(default_factory=dict)

    @field_serializer("expires_at")
    def _serialize_expires_at(self, value: datetime) -> str:
        return format_rfc3339(value)


__all__ = [
    "CompletedPartInput",
    "DerivativeKind",
    "FilePurgeResponse",
    "FileVersionPage",
    "FileVersionResponse",
    "MultipartCompleteRequest",
    "MultipartInitiateRequest",
    "MultipartInitiateResponse",
    "MultipartPartUrl",
    "PreviewResponse",
    "ShareCreateRequest",
    "ShareCreateResponse",
    "ShareDownloadResponse",
    "SharePage",
    "SharePermission",
    "ShareResponse",
    "ShareTypeApi",
]
