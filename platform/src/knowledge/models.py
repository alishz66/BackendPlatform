"""SQLAlchemy ORM models for the Knowledge & RAG engine."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from platform_core.clock import utc_now
from platform_db.base import Base, UTCTimestampMixin
from platform_db.types import JSONPortable, UTCDateTime

KnowledgeDocStatus = Literal[
    "pending",
    "indexing",
    "ready",
    "locked_out",
    "failed",
    "deleted",
]

VALID_DOC_STATUSES_SQL = "('pending', 'indexing', 'ready', 'locked_out', 'failed', 'deleted')"


def _uuid_str() -> str:
    return uuid.uuid4().hex


class KnowledgeDocumentRecord(Base, UTCTimestampMixin):
    """Indexed document record with Read-ACL Lockout flag and active index_version."""

    __tablename__ = "knowledge_documents"
    __table_args__ = (
        CheckConstraint("file_version >= 1", name="file_version_positive"),
        CheckConstraint("index_version >= 1", name="index_version_positive"),
        CheckConstraint("chunk_count >= 0", name="chunk_count_non_negative"),
        CheckConstraint(f"status IN {VALID_DOC_STATUSES_SQL}", name="status_valid"),
        Index("ix_knowledge_documents_owner_created", "owner_id", "created_at", "id"),
        Index("ix_knowledge_documents_file_id", "file_id"),
        Index("ix_knowledge_documents_file_status", "file_id", "status", "is_locked_out"),
        Index("ix_knowledge_documents_file_index_ver", "file_id", "index_version"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    file_id: Mapped[str] = mapped_column(String(64), nullable=False)
    file_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    acl_scope: Mapped[dict[str, Any]] = mapped_column(
        JSONPortable(),
        nullable=False,
        default=dict,
    )
    namespace: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="default",
        server_default=text("'default'"),
    )
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    is_locked_out: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    index_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    embedding_model: Mapped[str] = mapped_column(String(128), nullable=False)
    chunk_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )


class KnowledgeChunkRecord(Base):
    """Chunk provenance + embedding record scoped to (document_id, index_version)."""

    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint(
            "document_id",
            "index_version",
            "chunk_index",
            name="uq_knowledge_chunks_doc_ver_idx",
        ),
        CheckConstraint("file_version >= 1", name="file_version_positive"),
        CheckConstraint("index_version >= 1", name="index_version_positive"),
        CheckConstraint("page >= 1", name="page_positive"),
        CheckConstraint("chunk_index >= 0", name="chunk_index_non_negative"),
        Index("ix_knowledge_chunks_doc_ver_idx", "document_id", "index_version", "chunk_index"),
        Index("ix_knowledge_chunks_file_id", "file_id"),
        Index("ix_knowledge_chunks_owner_id", "owner_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid_str)
    document_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    file_id: Mapped[str] = mapped_column(String(64), nullable=False)
    file_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    acl_scope: Mapped[dict[str, Any]] = mapped_column(
        JSONPortable(),
        nullable=False,
        default=dict,
    )
    page: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_text: Mapped[str] = mapped_column(Text, nullable=False)
    embedding_json: Mapped[list[float]] = mapped_column(
        JSONPortable(),
        nullable=False,
        default=list,
    )
    index_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    embedding_model: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


__all__ = [
    "VALID_DOC_STATUSES_SQL",
    "KnowledgeChunkRecord",
    "KnowledgeDocStatus",
    "KnowledgeDocumentRecord",
]
