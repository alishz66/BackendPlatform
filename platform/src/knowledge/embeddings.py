"""Embedding adapter, offline pure-Python hybrid scorer, and pgvector DDL helper."""

from __future__ import annotations

import hashlib
import math
import re
import struct
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from knowledge.normalize import tokenize_persian

DEFAULT_VECTOR_DIM = 128
DEFAULT_EMBEDDING_MODEL = "offline-hash-tf-v1"
DEFAULT_INDEX_VERSION = 1

_SAFE_TABLE_PREFIX_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")


@runtime_checkable
class EmbeddingAdapter(Protocol):
    """Protocol for pluggable text embedding backends."""

    @property
    def model_name(self) -> str: ...

    @property
    def dimension(self) -> int: ...

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]: ...

    async def embed_query(self, query: str) -> list[float]: ...


def _hash_feature(feature: str, dimension: int) -> tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    raw_idx, raw_sign = struct.unpack("<II", digest)
    idx = raw_idx % dimension
    sign = 1.0 if (raw_sign & 1) == 0 else -1.0
    return idx, sign


def _embed_single(text: str, *, dimension: int) -> list[float]:
    tokens = tokenize_persian(text)
    if not tokens:
        return [0.0] * dimension

    vec = [0.0] * dimension
    counts = Counter(tokens)
    for token, count in counts.items():
        weight = 1.0 + math.log(float(count))
        idx, sign = _hash_feature(f"tok:{token}", dimension)
        vec[idx] += sign * weight
        # Include character 3-grams for offline Persian/morphological similarity.
        if len(token) >= 3:
            for pos in range(len(token) - 2):
                gram = token[pos : pos + 3]
                g_idx, g_sign = _hash_feature(f"tri:{gram}", dimension)
                vec[g_idx] += g_sign * (0.35 * weight)

    norm = math.sqrt(sum(val * val for val in vec))
    if norm <= 0.0:
        return [0.0] * dimension
    return [val / norm for val in vec]


class OfflineHashEmbeddingAdapter:
    """Deterministic pure-Python signed-hash TF + char-trigram embedding backend."""

    def __init__(
        self,
        *,
        dimension: int = DEFAULT_VECTOR_DIM,
        model_name: str = DEFAULT_EMBEDDING_MODEL,
    ) -> None:
        if isinstance(dimension, bool) or dimension < 8 or dimension > 4096:
            raise ValueError("dimension must be an integer between 8 and 4096.")
        if not model_name.strip():
            raise ValueError("model_name must be non-empty.")
        self._dimension = dimension
        self._model_name = model_name.strip()

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimension(self) -> int:
        return self._dimension

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        return [_embed_single(text, dimension=self._dimension) for text in texts]

    async def embed_query(self, query: str) -> list[float]:
        return _embed_single(query, dimension=self._dimension)


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity between two equal-length float vectors."""
    if len(vec_a) != len(vec_b):
        raise ValueError(
            f"Vector dimension mismatch: {len(vec_a)} != {len(vec_b)}."
        )
    if not vec_a:
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b, strict=True):
        fa = float(a)
        fb = float(b)
        dot += fa * fb
        norm_a += fa * fa
        norm_b += fb * fb
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


def bm25_score(
    query_tokens: Sequence[str],
    doc_tokens: Sequence[str],
    *,
    avg_doc_len: float,
    doc_freq: Mapping[str, int],
    total_docs: int,
    k1: float = 1.5,
    b: float = 0.75,
) -> float:
    """Compute standard BM25 lexical relevance score for a tokenized document."""
    if not query_tokens or not doc_tokens or total_docs <= 0:
        return 0.0
    doc_len = float(len(doc_tokens))
    safe_avg = avg_doc_len if avg_doc_len > 0.0 else doc_len
    tf_map = Counter(doc_tokens)
    score = 0.0
    for term in set(query_tokens):
        tf = float(tf_map.get(term, 0))
        if tf <= 0.0:
            continue
        df = float(doc_freq.get(term, 0))
        idf = math.log(((total_docs - df + 0.5) / (df + 0.5)) + 1.0)
        denom = tf + k1 * (1.0 - b + b * (doc_len / safe_avg))
        score += idf * ((tf * (k1 + 1.0)) / denom)
    return score


def hybrid_score(
    lexical: float,
    semantic: float,
    *,
    lexical_weight: float = 0.55,
    semantic_weight: float = 0.45,
) -> float:
    """Combine lexical BM25 score (squashed to [0, 1)) and cosine similarity into [0, 1]."""
    norm_lex = lexical / (lexical + 1.5) if lexical > 0.0 else 0.0
    norm_sem = max(0.0, min(1.0, semantic))
    total_weight = lexical_weight + semantic_weight
    if total_weight <= 0.0:
        return 0.0
    return ((lexical_weight * norm_lex) + (semantic_weight * norm_sem)) / total_weight


@dataclass(frozen=True, slots=True)
class PgVectorDDL:
    """SQL/DDL template bundle for pgvector shadow-index creation, atomic swap, and rollback."""

    extension_sql: str
    table_name: str
    active_view_name: str
    create_table_sql: str
    create_index_sql: str
    atomic_swap_sql: str
    rollback_sql: str
    drop_shadow_sql: str


def build_pgvector_schema_ddl(
    *,
    vector_dim: int = DEFAULT_VECTOR_DIM,
    index_version: int = DEFAULT_INDEX_VERSION,
    previous_version: int | None = None,
    table_prefix: str = "knowledge_vectors",
    index_type: Literal["hnsw", "ivfflat"] = "hnsw",
    ivfflat_lists: int = 100,
) -> PgVectorDDL:
    """Generate PostgreSQL pgvector DDL with shadow-index atomic swap and rollback SQL."""
    if isinstance(vector_dim, bool) or vector_dim < 1 or vector_dim > 16_000:
        raise ValueError("vector_dim must be between 1 and 16000.")
    if isinstance(index_version, bool) or index_version < 1:
        raise ValueError("index_version must be >= 1.")
    if previous_version is not None and (
        isinstance(previous_version, bool) or previous_version < 1
    ):
        raise ValueError("previous_version must be >= 1 when provided.")
    if not _SAFE_TABLE_PREFIX_RE.fullmatch(table_prefix):
        raise ValueError(f"Unsafe table_prefix: {table_prefix!r}.")
    if index_type not in ("hnsw", "ivfflat"):
        raise ValueError(f"Unsupported pgvector index_type: {index_type!r}.")
    if isinstance(ivfflat_lists, bool) or ivfflat_lists < 1:
        raise ValueError("ivfflat_lists must be >= 1.")

    shadow_table = f"{table_prefix}_v{index_version}"
    active_view = f"{table_prefix}_active"
    index_name = f"ix_{shadow_table}_{index_type}_cosine"

    create_table_sql = (
        f"CREATE TABLE IF NOT EXISTS {shadow_table} (\n"
        "    chunk_id VARCHAR(64) PRIMARY KEY,\n"
        "    document_id VARCHAR(64) NOT NULL,\n"
        "    file_id VARCHAR(64) NOT NULL,\n"
        "    owner_id VARCHAR(64) NOT NULL,\n"
        f"    embedding VECTOR({vector_dim}) NOT NULL,\n"
        f"    index_version INTEGER NOT NULL DEFAULT {index_version},\n"
        "    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()\n"
        ");"
    )
    if index_type == "hnsw":
        create_index_sql = (
            f"CREATE INDEX IF NOT EXISTS {index_name} "
            f"ON {shadow_table} USING hnsw (embedding vector_cosine_ops);"
        )
    else:
        create_index_sql = (
            f"CREATE INDEX IF NOT EXISTS {index_name} "
            f"ON {shadow_table} USING ivfflat (embedding vector_cosine_ops) "
            f"WITH (lists = {ivfflat_lists});"
        )

    atomic_swap_sql = (
        "BEGIN;\n"
        f"CREATE OR REPLACE VIEW {active_view} AS SELECT * FROM {shadow_table};\n"
        "COMMIT;"
    )
    rollback_target = (
        f"{table_prefix}_v{previous_version}" if previous_version is not None else None
    )
    rollback_sql = (
        "BEGIN;\n"
        f"CREATE OR REPLACE VIEW {active_view} AS SELECT * FROM {rollback_target};\n"
        "COMMIT;"
        if rollback_target is not None
        else "-- No previous_version supplied; rollback target unavailable."
    )
    drop_shadow_sql = f"DROP TABLE IF EXISTS {shadow_table};"

    return PgVectorDDL(
        extension_sql="CREATE EXTENSION IF NOT EXISTS vector;",
        table_name=shadow_table,
        active_view_name=active_view,
        create_table_sql=create_table_sql,
        create_index_sql=create_index_sql,
        atomic_swap_sql=atomic_swap_sql,
        rollback_sql=rollback_sql,
        drop_shadow_sql=drop_shadow_sql,
    )


__all__ = [
    "DEFAULT_EMBEDDING_MODEL",
    "DEFAULT_INDEX_VERSION",
    "DEFAULT_VECTOR_DIM",
    "EmbeddingAdapter",
    "OfflineHashEmbeddingAdapter",
    "PgVectorDDL",
    "bm25_score",
    "build_pgvector_schema_ddl",
    "cosine_similarity",
    "hybrid_score",
]
