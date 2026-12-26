"""Additive V4.1a storage schemas (async confirm, metadata, folders, quotas, admin, internal)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import Field, field_serializer, field_validator, model_validator

from platform_core.clock import format_rfc3339
from platform_core.schemas import StrictSchema
from storage.models import ScanState

Visibility = Literal["private", "shared", "public"]
Disposition = Literal["attachment", "inline"]
QuotaScopeType = Literal["user", "namespace", "tenant", "global"]
QuarantineDecision = Literal["release", "purge"]


def _reject_bool_int(value: object) -> object:
    if isinstance(value, bool):
        raise ValueError("Value must be an integer, not boolean.")
    return value


class FileMetadata(StrictSchema):
    """Full V4.1a file metadata envelope (never includes a download URL)."""

    id: str
    folder_id: str | None = None
    owner_id: str
    namespace: str
    filename: str
    extension: str
    content_type: str
    declared_content_type: str
    detected_content_type: str | None = None
    size_bytes: int
    sha256: str | None = None
    scan_state: ScanState
    visibility: Visibility
    current_version: int
    retention_until: datetime | None = None
    legal_hold: bool
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    version: int
    deleted_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @field_serializer("retention_until", "deleted_at", "created_at", "updated_at")
    def _serialize_dt(self, value: datetime | None) -> str | None:
        return format_rfc3339(value) if value is not None else None


class FileMetadataPage(StrictSchema):
    """Keyset-paginated list of FileMetadata records."""

    items: list[FileMetadata]
    next_cursor: str | None = None
    has_more: bool = False


class FilePatchRequest(StrictSchema):
    """Patch payload for PATCH /files/{id} (requires If-Match and Idempotency-Key)."""

    filename: str | None = Field(default=None, min_length=1, max_length=255)
    folder_id: str | None = Field(default=None, min_length=1, max_length=64)
    visibility: Visibility | None = None
    metadata_json: dict[str, Any] | None = None


class DownloadUrlRequest(StrictSchema):
    """Request payload for POST /files/{id}/download-url."""

    disposition: Disposition = "attachment"
    version: int | None = Field(default=None, ge=1)

    @field_validator("version", mode="before")
    @classmethod
    def _validate_version(cls, value: object) -> object:
        return _reject_bool_int(value)


class DownloadUrlResponse(StrictSchema):
    """Short-lived signed download URL response with hardened headers."""

    id: str
    url: str
    expires_at: datetime
    disposition: Disposition
    content_type: str
    filename: str
    version: int
    headers: dict[str, str] = Field(default_factory=dict)

    @field_serializer("expires_at")
    def _serialize_expires_at(self, value: datetime) -> str:
        return format_rfc3339(value)


class LocalUploadResponse(StrictSchema):
    """Response returned after streaming bytes to POST /files/local-upload/{token}."""

    ok: bool = True
    file_id: str
    size_bytes: int
    sha256: str


class FolderCreateRequest(StrictSchema):
    """Request payload for POST /files/folders."""

    name: str = Field(min_length=1, max_length=255)
    parent_id: str | None = Field(default=None, min_length=1, max_length=64)


class FolderPatchRequest(StrictSchema):
    """Request payload for PATCH /files/folders/{id} (requires If-Match)."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    parent_id: str | None = Field(default=None, min_length=1, max_length=64)


class FolderResponse(StrictSchema):
    """Folder node representation returned by folder CRUD endpoints."""

    id: str
    owner_id: str
    parent_id: str | None = None
    namespace: str
    name: str
    materialized_path: str
    depth: int
    version: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _serialize_dt(self, value: datetime) -> str:
        return format_rfc3339(value)


class FolderPage(StrictSchema):
    """Keyset-paginated list of FolderResponse records."""

    items: list[FolderResponse]
    next_cursor: str | None = None
    has_more: bool = False


class QuotaResponse(StrictSchema):
    """Current user storage quota snapshot returned by GET /files/quota."""

    used_bytes: int
    reserved_bytes: int
    soft_limit_bytes: int
    hard_limit_bytes: int
    used_file_count: int
    max_file_count: int | None = None


class AdminQuotaItem(StrictSchema):
    """Admin quota ledger entry including strong concurrency ETag."""

    scope_type: QuotaScopeType
    scope_id: str
    soft_limit_bytes: int
    hard_limit_bytes: int
    used_bytes: int
    reserved_bytes: int
    max_file_count: int | None = None
    used_file_count: int
    etag: str
    updated_at: datetime

    @field_serializer("updated_at")
    def _serialize_updated_at(self, value: datetime) -> str:
        return format_rfc3339(value)


class AdminQuotaPage(StrictSchema):
    """Paginated list of storage quota entries for admin management."""

    items: list[AdminQuotaItem]
    next_cursor: str | None = None
    has_more: bool = False


class AdminQuotaUpdateRequest(StrictSchema):
    """Payload for PUT /admin/storage/quotas/{scope_id}."""

    scope_type: QuotaScopeType = "user"
    soft_limit_bytes: int = Field(ge=0)
    hard_limit_bytes: int = Field(ge=0)
    max_file_count: int | None = Field(default=None, ge=0)

    @field_validator("soft_limit_bytes", "hard_limit_bytes", "max_file_count", mode="before")
    @classmethod
    def _validate_ints(cls, value: object) -> object:
        return _reject_bool_int(value)

    @model_validator(mode="after")
    def _check_soft_le_hard(self) -> AdminQuotaUpdateRequest:
        if self.soft_limit_bytes > self.hard_limit_bytes:
            raise ValueError("soft_limit_bytes must be <= hard_limit_bytes.")
        return self


class QuarantineDecisionRequest(StrictSchema):
    """MFA-gated payload for POST /admin/files/{id}/quarantine/decision."""

    decision: QuarantineDecision
    reason: str = Field(min_length=3, max_length=500)
    code: str = Field(min_length=6, max_length=12)


class QuarantineDecisionResponse(StrictSchema):
    """Result of an admin quarantine release or purge decision."""

    file_id: str
    decision: QuarantineDecision
    scan_state: ScanState
    rescan_verdict: str | None = None
    released_bytes: int = 0


class StorageUsageResponse(StrictSchema):
    """Aggregated storage usage summary for GET /admin/storage/usage."""

    total_files: int
    active_files: int
    trashed_files: int
    total_used_bytes: int
    total_reserved_bytes: int
    pending_upload_count: int
    orphan_expired_count: int
    quarantined_count: int
    scan_failed_count: int
    purged_count: int


class InternalDownloadUrlRequest(StrictSchema):
    """Service-to-service download URL request payload."""

    disposition: Disposition = "attachment"
    version: int | None = Field(default=None, ge=1)
    actor_id: str | None = Field(default=None, max_length=64)
    reason: str | None = Field(default=None, max_length=256)

    @field_validator("version", mode="before")
    @classmethod
    def _validate_version(cls, value: object) -> object:
        return _reject_bool_int(value)


class InternalFileMetadata(StrictSchema):
    """Service-to-service file metadata response including sha256, scan_state, acl_scope."""

    id: str
    owner_id: str
    folder_id: str | None = None
    namespace: str
    filename: str
    content_type: str
    size_bytes: int
    sha256: str | None = None
    scan_state: ScanState
    visibility: Visibility
    acl_scope: Visibility
    current_version: int
    legal_hold: bool
    retention_until: datetime | None = None
    version: int
    deleted_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @field_serializer("retention_until", "deleted_at", "created_at", "updated_at")
    def _serialize_dt(self, value: datetime | None) -> str | None:
        return format_rfc3339(value) if value is not None else None


class InternalFromArtifactRequest(StrictSchema):
    """Service-to-service artifact persistence request (atomic quota reserve + commit)."""

    owner_id: str = Field(min_length=1, max_length=64)
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=1, max_length=128)
    content_base64: str = Field(min_length=1)
    folder_id: str | None = Field(default=None, min_length=1, max_length=64)
    namespace: str | None = Field(default=None, min_length=1, max_length=64)
    visibility: Visibility = "private"
    metadata_json: dict[str, Any] = Field(default_factory=dict)


__all__ = [
    "AdminQuotaItem",
    "AdminQuotaPage",
    "AdminQuotaUpdateRequest",
    "Disposition",
    "DownloadUrlRequest",
    "DownloadUrlResponse",
    "FileMetadata",
    "FileMetadataPage",
    "FilePatchRequest",
    "FolderCreateRequest",
    "FolderPage",
    "FolderPatchRequest",
    "FolderResponse",
    "InternalDownloadUrlRequest",
    "InternalFileMetadata",
    "InternalFromArtifactRequest",
    "LocalUploadResponse",
    "QuarantineDecision",
    "QuarantineDecisionRequest",
    "QuarantineDecisionResponse",
    "QuotaResponse",
    "QuotaScopeType",
    "StorageUsageResponse",
    "Visibility",
]
