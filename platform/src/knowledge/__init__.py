"""Knowledge & RAG engine module (T-5.4)."""

from __future__ import annotations

from knowledge.embeddings import (
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_INDEX_VERSION,
    DEFAULT_VECTOR_DIM,
    EmbeddingAdapter,
    OfflineHashEmbeddingAdapter,
    PgVectorDDL,
    bm25_score,
    build_pgvector_schema_ddl,
    cosine_similarity,
    hybrid_score,
)
from knowledge.extraction import (
    ExtractedPage,
    ExtractionConfig,
    ExtractionError,
    ExtractionTimeoutError,
    ExtractionUnsupportedError,
    TextChunk,
    chunk_pages,
    extract_document_pages,
)
from knowledge.manifest import (
    KNOWLEDGE_EVENTS_PUBLISHED,
    KNOWLEDGE_EVENTS_SUBSCRIBED,
    get_knowledge_manifest,
)
from knowledge.models import KnowledgeChunkRecord, KnowledgeDocumentRecord
from knowledge.normalize import (
    INSUFFICIENT_EVIDENCE_TEXT,
    MAX_RAG_EXCERPTS,
    detect_prompt_injection,
    normalize_persian_text,
    sanitize_untrusted_text,
    strip_unbalanced_bidi,
    tokenize_persian,
    wrap_untrusted_chunk,
)
from knowledge.router import build_knowledge_router
from knowledge.schemas import (
    Answer,
    Document,
    DocumentCreateRequest,
    KnowledgeDocumentItem,
    KnowledgeDocumentPage,
    SearchRequest,
)
from knowledge.service import KnowledgeConfig, KnowledgeService, SearchDiagnostics

__all__ = [
    "DEFAULT_EMBEDDING_MODEL",
    "DEFAULT_INDEX_VERSION",
    "DEFAULT_VECTOR_DIM",
    "INSUFFICIENT_EVIDENCE_TEXT",
    "KNOWLEDGE_EVENTS_PUBLISHED",
    "KNOWLEDGE_EVENTS_SUBSCRIBED",
    "MAX_RAG_EXCERPTS",
    "Answer",
    "Document",
    "DocumentCreateRequest",
    "EmbeddingAdapter",
    "ExtractedPage",
    "ExtractionConfig",
    "ExtractionError",
    "ExtractionTimeoutError",
    "ExtractionUnsupportedError",
    "KnowledgeChunkRecord",
    "KnowledgeConfig",
    "KnowledgeDocumentItem",
    "KnowledgeDocumentPage",
    "KnowledgeDocumentRecord",
    "KnowledgeService",
    "OfflineHashEmbeddingAdapter",
    "PgVectorDDL",
    "SearchDiagnostics",
    "SearchRequest",
    "TextChunk",
    "bm25_score",
    "build_knowledge_router",
    "build_pgvector_schema_ddl",
    "chunk_pages",
    "cosine_similarity",
    "detect_prompt_injection",
    "extract_document_pages",
    "get_knowledge_manifest",
    "hybrid_score",
    "normalize_persian_text",
    "sanitize_untrusted_text",
    "strip_unbalanced_bidi",
    "tokenize_persian",
    "wrap_untrusted_chunk",
]
