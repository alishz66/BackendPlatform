"""SQLAlchemy ORM models for all 6 Ch. 17.2 File Manager / Storage domain tables."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    event,
    false,
    text,
)
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapped, mapped_column

from platform_core.clock import utc_now
from platform_db.base import Base, UTCTimestampMixin, VersionMixin
from platform_db.types import JSONPortable, UTCDateTime

ScanState = Literal[
    "pending_upload",
    "pending_scan",
    "scanning",
    "clean",
    "quarantined",
    "scan_failed",
    "expired",
    "purged",
]

VALID_SCAN_STATES_SQL = (
    "('pending_upload', 'pending_scan', 'scanning', 'clean', "
    "'quarantined', 'scan_failed', 'expired', 'purged')"
)

FILE_FOLDERS_UNIQUE_INDEX_NAME = "uq_file_folders_owner_parent_name_active"

FILE_FOLDERS_UNIQUE_INDEX_PG_SQL = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {FILE_FOLDERS_UNIQUE_INDEX_NAME} "
    "ON file_folders (owner_id, parent_id, lower(name)) "
    "NULLS NOT DISTINCT WHERE deleted_at IS NULL"
)

FILE_FOLDERS_UNIQUE_INDEX_SQLITE_SQL = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {FILE_FOLDERS_UNIQUE_INDEX_NAME} "
    "ON file_folders (owner_id, COALESCE(parent_id, ''), lower(name)) "
    "WHERE deleted_at IS NULL"
)

_BIGINT = BigInteger().with_variant(Integer(), "sqlite")


def _uuid_str() -> str:
    return uuid.uuid4().hex


def get_folder_unique_index_ddl(dialect_name: str) -> str:
    """Return dialect-specific unique index DDL preventing duplicate root/child folders."""
    normalized = dialect_name.strip().lower()
    if normalized == "postgresql":
        return FILE_FOLDERS_UNIQUE_INDEX_PG_SQL
    if normalized == "sqlite":
        return FILE_FOLDERS_UNIQUE_INDEX_SQLITE_SQL
    raise ValueError(f"Unsupported dialect {dialect_name!r} for file_folders unique index.")


class FileFolderRecord(Base, UTCTimestampMixin, VersionMixin):
    """Hierarchical folder node with materialized path and depth <= 10."""

    __tablename__ = "file_folders"
    __table_args__ = (
        CheckConstraint("depth >= 0 AND depth <= 10", name="depth_bounds"),
        Index("ix_file_folders_owner_parent", "owner_id", "parent_id"),
        Index("ix_file_folders_materialized_path", "materialized_path"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    parent_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("file_folders.id", ondelete="RESTRICT"),
        nullable=True,
        default=None,
    )
    namespace: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="default",
        server_default=text("'default'"),
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    materialized_path: Mapped[str] = mapped_column(String(2048), nullable=False)
    depth: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        nullable=True,
        default=None,
    )


@event.listens_for(FileFolderRecord.__table__, "after_create")
def _create_folder_unique_index(_target: Any, connection: Connection, **_kw: Any) -> None:
    ddl = get_folder_unique_index_ddl(connection.dialect.name)
    connection.exec_driver_sql(ddl)


class FileRecord(Base, UTCTimestampMixin, VersionMixin):
    """Logical file record (object storage metadata, AV state, retention, legal hold)."""

    __tablename__ = "files"
    __table_args__ = (
        CheckConstraint("size_bytes >= 1", name="size_bytes_positive"),
        CheckConstraint("current_version >= 1", name="current_version_positive"),
        CheckConstraint(f"scan_state IN {VALID_SCAN_STATES_SQL}", name="scan_state_valid"),
        CheckConstraint("visibility IN ('private', 'shared', 'public')", name="visibility_valid"),
        Index("ix_files_owner_deleted_created", "owner_id", "deleted_at", "created_at", "id"),
        Index("ix_files_owner_folder_deleted", "owner_id", "folder_id", "deleted_at"),
        Index("ix_files_scan_state_expires", "scan_state", "upload_expires_at"),
        Index("ix_files_namespace_created", "namespace", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    folder_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("file_folders.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    namespace: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="default",
        server_default=text("'default'"),
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    extension: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="",
        server_default=text("''"),
    )
    declared_content_type: Mapped[str] = mapped_column(String(128), nullable=False)
    detected_content_type: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        default=None,
    )
    size_bytes: Mapped[int] = mapped_column(_BIGINT, nullable=False)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    object_key: Mapped[str] = mapped_column(String(512), unique=True, nullable=False)
    storage_driver: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="local",
        server_default=text("'local'"),
    )
    bucket: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        default="local",
        server_default=text("'local'"),
    )
    scan_state: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="pending_upload",
        server_default=text("'pending_upload'"),
    )
    visibility: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="private",
        server_default=text("'private'"),
    )
    current_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    upload_expires_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        nullable=True,
        default=None,
    )
    multipart_upload_id: Mapped[str | None] = mapped_column(
        String(256),
        nullable=True,
        default=None,
    )
    retention_until: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        nullable=True,
        default=None,
    )
    legal_hold: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        nullable=True,
        default=None,
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONPortable(),
        nullable=False,
        default=dict,
    )


class FileVersionRecord(Base):
    """Immutable version snapshot for a file (all non-purged versions count toward quota)."""

    __tablename__ = "file_versions"
    __table_args__ = (
        UniqueConstraint("file_id", "version_number", name="uq_file_versions_file_version"),
        CheckConstraint("version_number >= 1", name="version_number_positive"),
        CheckConstraint("size_bytes >= 1", name="size_bytes_positive"),
        CheckConstraint(f"scan_state IN {VALID_SCAN_STATES_SQL}", name="scan_state_valid"),
        Index("ix_file_versions_file_purged", "file_id", "purged_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    file_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("files.id", ondelete="CASCADE"),
        nullable=False,
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    object_key: Mapped[str] = mapped_column(String(512), unique=True, nullable=False)
    s3_version_id: Mapped[str | None] = mapped_column(String(256), nullable=True, default=None)
    size_bytes: Mapped[int] = mapped_column(_BIGINT, nullable=False)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    scan_state: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="pending_upload",
        server_default=text("'pending_upload'"),
    )
    purged_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class FileShareRecord(Base):
    """Principal or HMAC-digested link share grant (never stores plaintext share tokens)."""

    __tablename__ = "file_shares"
    __table_args__ = (
        CheckConstraint("share_type IN ('link', 'principal')", name="share_type_valid"),
        CheckConstraint("permission IN ('read', 'download')", name="permission_valid"),
        CheckConstraint(
            "max_downloads IS NULL OR max_downloads >= 1",
            name="max_downloads_positive",
        ),
        CheckConstraint("download_count >= 0", name="download_count_non_negative"),
        Index("ix_file_shares_file_revoked", "file_id", "revoked_at"),
        Index("ix_file_shares_target_principal", "target_principal_id", "revoked_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    file_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("files.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    share_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_principal_id: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        default=None,
    )
    token_digest: Mapped[str | None] = mapped_column(
        String(64),
        unique=True,
        nullable=True,
        default=None,
    )
    permission: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="read",
        server_default=text("'read'"),
    )
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    max_downloads: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    download_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class StorageQuotaRecord(Base):
    """Per-scope storage quota ledger with atomic used/reserved byte tracking."""

    __tablename__ = "storage_quotas"
    __table_args__ = (
        CheckConstraint(
            "scope_type IN ('user', 'namespace', 'tenant', 'global')",
            name="scope_type_valid",
        ),
        CheckConstraint("soft_limit_bytes >= 0", name="soft_limit_non_negative"),
        CheckConstraint("hard_limit_bytes >= 0", name="hard_limit_non_negative"),
        CheckConstraint("soft_limit_bytes <= hard_limit_bytes", name="soft_le_hard"),
        CheckConstraint("used_bytes >= 0", name="used_bytes_non_negative"),
        CheckConstraint("reserved_bytes >= 0", name="reserved_bytes_non_negative"),
        CheckConstraint(
            "max_file_count IS NULL OR max_file_count >= 0",
            name="max_file_count_non_negative",
        ),
        CheckConstraint("used_file_count >= 0", name="used_file_count_non_negative"),
    )

    scope_type: Mapped[str] = mapped_column(String(32), primary_key=True)
    scope_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    soft_limit_bytes: Mapped[int] = mapped_column(_BIGINT, nullable=False)
    hard_limit_bytes: Mapped[int] = mapped_column(_BIGINT, nullable=False)
    used_bytes: Mapped[int] = mapped_column(
        _BIGINT,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    reserved_bytes: Mapped[int] = mapped_column(
        _BIGINT,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    max_file_count: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    used_file_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )


class FileDerivativeRecord(Base):
    """Derived artifacts (thumbnails, text extracts) associated with a file version."""

    __tablename__ = "file_derivatives"
    __table_args__ = (
        UniqueConstraint(
            "file_id",
            "version_number",
            "kind",
            name="uq_file_derivatives_file_ver_kind",
        ),
        CheckConstraint("version_number >= 1", name="version_number_positive"),
        CheckConstraint("size_bytes >= 0", name="size_bytes_non_negative"),
        CheckConstraint(
            "status IN ('pending', 'ready', 'failed', 'purged')",
            name="status_valid",
        ),
        Index("ix_file_derivatives_file_status", "file_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    file_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("files.id", ondelete="CASCADE"),
        nullable=False,
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    object_key: Mapped[str] = mapped_column(String(512), unique=True, nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(_BIGINT, nullable=False, default=0)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    is_heavy: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


__all__ = [
    "FILE_FOLDERS_UNIQUE_INDEX_NAME",
    "FILE_FOLDERS_UNIQUE_INDEX_PG_SQL",
    "FILE_FOLDERS_UNIQUE_INDEX_SQLITE_SQL",
    "VALID_SCAN_STATES_SQL",
    "FileDerivativeRecord",
    "FileFolderRecord",
    "FileRecord",
    "FileShareRecord",
    "FileVersionRecord",
    "ScanState",
    "StorageQuotaRecord",
    "get_folder_unique_index_ddl",
]
