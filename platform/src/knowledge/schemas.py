"""Strict OpenAPI v4.0.0 and V4.1+ Pydantic schemas for the knowledge module."""

from __future__ import annotations

from datetime import datetime

from pydantic import Field

from platform_core.schemas import StrictSchema


class Document(StrictSchema):
    """Exact OpenAPI v4.0.0 Document schema."""

    id: str
    file_id: str
    state: str
    version: int


class DocumentCreateRequest(StrictSchema):
    """Request body for POST /knowledge/documents."""

    file_id: str = Field(min_length=1, max_length=64)


class SearchRequest(StrictSchema):
    """Request body for POST /knowledge/search (limit 1..999; silently clamped to <= 5)."""

    query: str = Field(min_length=1, max_length=4000)
    limit: int = Field(ge=1, le=999)


class Answer(StrictSchema):
    """Exact OpenAPI v4.0.0 Answer schema (structured citations deferred to V4.1+ per SC-21)."""

    excerpts: list[str]
    document_ids: list[str]


class KnowledgeDocumentItem(StrictSchema):
    """V4.1+ document index status item for GET /knowledge/documents."""

    id: str
    file_id: str
    file_version: int
    owner_id: str
    namespace: str
    status: str
    is_locked_out: bool
    index_version: int
    embedding_model: str
    chunk_count: int
    created_at: datetime
    updated_at: datetime


class KnowledgeDocumentPage(StrictSchema):
    """V4.1+ keyset cursor page for GET /knowledge/documents."""

    items: list[KnowledgeDocumentItem]
    next_cursor: str | None = None
    has_more: bool = False


__all__ = [
    "Answer",
    "Document",
    "DocumentCreateRequest",
    "KnowledgeDocumentItem",
    "KnowledgeDocumentPage",
    "SearchRequest",
]
