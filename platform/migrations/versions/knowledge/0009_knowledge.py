"""Alembic migration 0009_knowledge creating knowledge_documents and knowledge_chunks."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from platform_db.types import JSONPortable, UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "0009_knowledge"
down_revision: str | Sequence[str] | None = "0008_billing"
branch_labels: str | Sequence[str] | None = ("knowledge",)
depends_on: str | Sequence[str] | None = None

_DOC_STATUS_CHECK = "status IN ('pending', 'indexing', 'ready', 'locked_out', 'failed', 'deleted')"


def upgrade() -> None:
    op.create_table(
        "knowledge_documents",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("file_id", sa.String(length=64), nullable=False),
        sa.Column(
            "file_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("acl_scope", JSONPortable(), nullable=False),
        sa.Column(
            "namespace",
            sa.String(length=64),
            server_default=sa.text("'default'"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "is_locked_out",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "index_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("embedding_model", sa.String(length=128), nullable=False),
        sa.Column(
            "chunk_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "file_version >= 1",
            name="ck_knowledge_documents_file_version_positive",
        ),
        sa.CheckConstraint(
            "index_version >= 1",
            name="ck_knowledge_documents_index_version_positive",
        ),
        sa.CheckConstraint(
            "chunk_count >= 0",
            name="ck_knowledge_documents_chunk_count_non_negative",
        ),
        sa.CheckConstraint(_DOC_STATUS_CHECK, name="ck_knowledge_documents_status_valid"),
        sa.PrimaryKeyConstraint("id", name="pk_knowledge_documents"),
    )
    op.create_index(
        "ix_knowledge_documents_owner_created",
        "knowledge_documents",
        ["owner_id", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_knowledge_documents_file_id",
        "knowledge_documents",
        ["file_id"],
        unique=False,
    )
    op.create_index(
        "ix_knowledge_documents_file_status",
        "knowledge_documents",
        ["file_id", "status", "is_locked_out"],
        unique=False,
    )
    op.create_index(
        "ix_knowledge_documents_file_index_ver",
        "knowledge_documents",
        ["file_id", "index_version"],
        unique=False,
    )

    op.create_table(
        "knowledge_chunks",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("document_id", sa.String(length=64), nullable=False),
        sa.Column("file_id", sa.String(length=64), nullable=False),
        sa.Column(
            "file_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("acl_scope", JSONPortable(), nullable=False),
        sa.Column(
            "page",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("normalized_text", sa.Text(), nullable=False),
        sa.Column("embedding_json", JSONPortable(), nullable=False),
        sa.Column(
            "index_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("embedding_model", sa.String(length=128), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint("file_version >= 1", name="ck_knowledge_chunks_file_version_positive"),
        sa.CheckConstraint("index_version >= 1", name="ck_knowledge_chunks_index_version_positive"),
        sa.CheckConstraint("page >= 1", name="ck_knowledge_chunks_page_positive"),
        sa.CheckConstraint("chunk_index >= 0", name="ck_knowledge_chunks_chunk_index_non_negative"),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["knowledge_documents.id"],
            name="fk_knowledge_chunks_document_id_knowledge_documents",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_knowledge_chunks"),
        sa.UniqueConstraint(
            "document_id",
            "index_version",
            "chunk_index",
            name="uq_knowledge_chunks_doc_ver_idx",
        ),
    )
    op.create_index(
        "ix_knowledge_chunks_doc_ver_idx",
        "knowledge_chunks",
        ["document_id", "index_version", "chunk_index"],
        unique=False,
    )
    op.create_index(
        "ix_knowledge_chunks_file_id",
        "knowledge_chunks",
        ["file_id"],
        unique=False,
    )
    op.create_index(
        "ix_knowledge_chunks_owner_id",
        "knowledge_chunks",
        ["owner_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_knowledge_chunks_owner_id", table_name="knowledge_chunks")
    op.drop_index("ix_knowledge_chunks_file_id", table_name="knowledge_chunks")
    op.drop_index("ix_knowledge_chunks_doc_ver_idx", table_name="knowledge_chunks")
    op.drop_table("knowledge_chunks")
    op.drop_index("ix_knowledge_documents_file_index_ver", table_name="knowledge_documents")
    op.drop_index("ix_knowledge_documents_file_status", table_name="knowledge_documents")
    op.drop_index("ix_knowledge_documents_file_id", table_name="knowledge_documents")
    op.drop_index("ix_knowledge_documents_owner_created", table_name="knowledge_documents")
    op.drop_table("knowledge_documents")
