"""Alembic migration 0006_storage creating all 6 Ch. 17.2 storage domain tables."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from platform_db.types import JSONPortable, UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "0006_storage"
down_revision: str | Sequence[str] | None = "0005_jobs"
branch_labels: str | Sequence[str] | None = ("storage",)
depends_on: str | Sequence[str] | None = None

_BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")

_SCAN_STATES_CHECK = (
    "scan_state IN ('pending_upload', 'pending_scan', 'scanning', 'clean', "
    "'quarantined', 'scan_failed', 'expired', 'purged')"
)

_FOLDER_UNIQUE_IDX = "uq_file_folders_owner_parent_name_active"


def upgrade() -> None:
    op.create_table(
        "file_folders",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("parent_id", sa.String(length=64), nullable=True),
        sa.Column(
            "namespace",
            sa.String(length=64),
            server_default=sa.text("'default'"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("materialized_path", sa.String(length=2048), nullable=False),
        sa.Column(
            "depth",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("deleted_at", UTCDateTime(), nullable=True),
        sa.Column(
            "version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint("depth >= 0 AND depth <= 10", name="depth_bounds"),
        sa.CheckConstraint("version >= 1", name="version_positive"),
        sa.ForeignKeyConstraint(
            ["parent_id"],
            ["file_folders.id"],
            name="fk_file_folders_parent_id_file_folders",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_file_folders"),
    )
    op.create_index(
        "ix_file_folders_owner_parent",
        "file_folders",
        ["owner_id", "parent_id"],
        unique=False,
    )
    op.create_index(
        "ix_file_folders_materialized_path",
        "file_folders",
        ["materialized_path"],
        unique=False,
    )
    dialect_name = op.get_bind().dialect.name.lower()
    if dialect_name == "postgresql":
        op.execute(
            f"CREATE UNIQUE INDEX {_FOLDER_UNIQUE_IDX} "
            "ON file_folders (owner_id, parent_id, lower(name)) "
            "NULLS NOT DISTINCT WHERE deleted_at IS NULL"
        )
    else:
        op.execute(
            f"CREATE UNIQUE INDEX {_FOLDER_UNIQUE_IDX} "
            "ON file_folders (owner_id, COALESCE(parent_id, ''), lower(name)) "
            "WHERE deleted_at IS NULL"
        )

    op.create_table(
        "files",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("folder_id", sa.String(length=64), nullable=True),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column(
            "namespace",
            sa.String(length=64),
            server_default=sa.text("'default'"),
            nullable=False,
        ),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column(
            "extension",
            sa.String(length=32),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column("declared_content_type", sa.String(length=128), nullable=False),
        sa.Column("detected_content_type", sa.String(length=128), nullable=True),
        sa.Column("size_bytes", _BIGINT, nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column("object_key", sa.String(length=512), nullable=False),
        sa.Column(
            "storage_driver",
            sa.String(length=32),
            server_default=sa.text("'local'"),
            nullable=False,
        ),
        sa.Column(
            "bucket",
            sa.String(length=128),
            server_default=sa.text("'local'"),
            nullable=False,
        ),
        sa.Column(
            "scan_state",
            sa.String(length=32),
            server_default=sa.text("'pending_upload'"),
            nullable=False,
        ),
        sa.Column(
            "visibility",
            sa.String(length=32),
            server_default=sa.text("'private'"),
            nullable=False,
        ),
        sa.Column(
            "current_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("upload_expires_at", UTCDateTime(), nullable=True),
        sa.Column("multipart_upload_id", sa.String(length=256), nullable=True),
        sa.Column("retention_until", UTCDateTime(), nullable=True),
        sa.Column(
            "legal_hold",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("deleted_at", UTCDateTime(), nullable=True),
        sa.Column("metadata_json", JSONPortable(), nullable=False),
        sa.Column(
            "version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint("size_bytes >= 1", name="size_bytes_positive"),
        sa.CheckConstraint("current_version >= 1", name="current_version_positive"),
        sa.CheckConstraint(_SCAN_STATES_CHECK, name="scan_state_valid"),
        sa.CheckConstraint(
            "visibility IN ('private', 'shared', 'public')",
            name="visibility_valid",
        ),
        sa.CheckConstraint("version >= 1", name="version_positive"),
        sa.ForeignKeyConstraint(
            ["folder_id"],
            ["file_folders.id"],
            name="fk_files_folder_id_file_folders",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_files"),
        sa.UniqueConstraint("object_key", name="uq_files_object_key"),
    )
    op.create_index(
        "ix_files_owner_deleted_created",
        "files",
        ["owner_id", "deleted_at", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_files_owner_folder_deleted",
        "files",
        ["owner_id", "folder_id", "deleted_at"],
        unique=False,
    )
    op.create_index(
        "ix_files_scan_state_expires",
        "files",
        ["scan_state", "upload_expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_files_namespace_created",
        "files",
        ["namespace", "created_at"],
        unique=False,
    )

    op.create_table(
        "file_versions",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("file_id", sa.String(length=64), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("object_key", sa.String(length=512), nullable=False),
        sa.Column("s3_version_id", sa.String(length=256), nullable=True),
        sa.Column("size_bytes", _BIGINT, nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column(
            "scan_state",
            sa.String(length=32),
            server_default=sa.text("'pending_upload'"),
            nullable=False,
        ),
        sa.Column("purged_at", UTCDateTime(), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint("version_number >= 1", name="version_number_positive"),
        sa.CheckConstraint("size_bytes >= 1", name="size_bytes_positive"),
        sa.CheckConstraint(_SCAN_STATES_CHECK, name="scan_state_valid"),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["files.id"],
            name="fk_file_versions_file_id_files",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_file_versions"),
        sa.UniqueConstraint("file_id", "version_number", name="uq_file_versions_file_version"),
        sa.UniqueConstraint("object_key", name="uq_file_versions_object_key"),
    )
    op.create_index(
        "ix_file_versions_file_purged",
        "file_versions",
        ["file_id", "purged_at"],
        unique=False,
    )

    op.create_table(
        "file_shares",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("file_id", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("share_type", sa.String(length=16), nullable=False),
        sa.Column("target_principal_id", sa.String(length=64), nullable=True),
        sa.Column("token_digest", sa.String(length=64), nullable=True),
        sa.Column(
            "permission",
            sa.String(length=16),
            server_default=sa.text("'read'"),
            nullable=False,
        ),
        sa.Column("expires_at", UTCDateTime(), nullable=True),
        sa.Column("max_downloads", sa.Integer(), nullable=True),
        sa.Column(
            "download_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("revoked_at", UTCDateTime(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "share_type IN ('link', 'principal')",
            name="share_type_valid",
        ),
        sa.CheckConstraint(
            "permission IN ('read', 'download')",
            name="permission_valid",
        ),
        sa.CheckConstraint(
            "max_downloads IS NULL OR max_downloads >= 1",
            name="max_downloads_positive",
        ),
        sa.CheckConstraint(
            "download_count >= 0",
            name="download_count_non_negative",
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["files.id"],
            name="fk_file_shares_file_id_files",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_file_shares"),
        sa.UniqueConstraint("token_digest", name="uq_file_shares_token_digest"),
    )
    op.create_index(
        "ix_file_shares_file_revoked",
        "file_shares",
        ["file_id", "revoked_at"],
        unique=False,
    )
    op.create_index(
        "ix_file_shares_target_principal",
        "file_shares",
        ["target_principal_id", "revoked_at"],
        unique=False,
    )

    op.create_table(
        "storage_quotas",
        sa.Column("scope_type", sa.String(length=32), nullable=False),
        sa.Column("scope_id", sa.String(length=128), nullable=False),
        sa.Column("soft_limit_bytes", _BIGINT, nullable=False),
        sa.Column("hard_limit_bytes", _BIGINT, nullable=False),
        sa.Column(
            "used_bytes",
            _BIGINT,
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "reserved_bytes",
            _BIGINT,
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("max_file_count", sa.Integer(), nullable=True),
        sa.Column(
            "used_file_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "scope_type IN ('user', 'namespace', 'tenant', 'global')",
            name="scope_type_valid",
        ),
        sa.CheckConstraint(
            "soft_limit_bytes >= 0",
            name="soft_limit_non_negative",
        ),
        sa.CheckConstraint(
            "hard_limit_bytes >= 0",
            name="hard_limit_non_negative",
        ),
        sa.CheckConstraint(
            "soft_limit_bytes <= hard_limit_bytes",
            name="soft_le_hard",
        ),
        sa.CheckConstraint("used_bytes >= 0", name="used_bytes_non_negative"),
        sa.CheckConstraint(
            "reserved_bytes >= 0",
            name="reserved_bytes_non_negative",
        ),
        sa.CheckConstraint(
            "max_file_count IS NULL OR max_file_count >= 0",
            name="max_file_count_non_negative",
        ),
        sa.CheckConstraint(
            "used_file_count >= 0",
            name="used_file_count_non_negative",
        ),
        sa.PrimaryKeyConstraint("scope_type", "scope_id", name="pk_storage_quotas"),
    )

    op.create_table(
        "file_derivatives",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("file_id", sa.String(length=64), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("object_key", sa.String(length=512), nullable=False),
        sa.Column("content_type", sa.String(length=128), nullable=False),
        sa.Column(
            "size_bytes",
            _BIGINT,
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "is_heavy",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "version_number >= 1",
            name="version_number_positive",
        ),
        sa.CheckConstraint(
            "size_bytes >= 0",
            name="size_bytes_non_negative",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'ready', 'failed', 'purged')",
            name="status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["files.id"],
            name="fk_file_derivatives_file_id_files",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_file_derivatives"),
        sa.UniqueConstraint(
            "file_id",
            "version_number",
            "kind",
            name="uq_file_derivatives_file_ver_kind",
        ),
        sa.UniqueConstraint("object_key", name="uq_file_derivatives_object_key"),
    )
    op.create_index(
        "ix_file_derivatives_file_status",
        "file_derivatives",
        ["file_id", "status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_file_derivatives_file_status", table_name="file_derivatives")
    op.drop_table("file_derivatives")
    op.drop_table("storage_quotas")
    op.drop_index("ix_file_shares_target_principal", table_name="file_shares")
    op.drop_index("ix_file_shares_file_revoked", table_name="file_shares")
    op.drop_table("file_shares")
    op.drop_index("ix_file_versions_file_purged", table_name="file_versions")
    op.drop_table("file_versions")
    op.drop_index("ix_files_namespace_created", table_name="files")
    op.drop_index("ix_files_scan_state_expires", table_name="files")
    op.drop_index("ix_files_owner_folder_deleted", table_name="files")
    op.drop_index("ix_files_owner_deleted_created", table_name="files")
    op.drop_table("files")
    op.execute(f"DROP INDEX IF EXISTS {_FOLDER_UNIQUE_IDX}")
    op.drop_index("ix_file_folders_materialized_path", table_name="file_folders")
    op.drop_index("ix_file_folders_owner_parent", table_name="file_folders")
    op.drop_table("file_folders")
