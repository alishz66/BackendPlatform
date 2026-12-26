"""Knowledge & RAG service: strict ingestion gate, ACL search, lockout, and event sync."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import Select, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cache.clients import RedisCacheClient
from database.idempotency import IdempotencyService
from database.models import IdempotencyRecord
from events.outbox import OutboxPublisher
from knowledge.embeddings import (
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_INDEX_VERSION,
    DEFAULT_VECTOR_DIM,
    EmbeddingAdapter,
    OfflineHashEmbeddingAdapter,
    bm25_score,
    cosine_similarity,
    hybrid_score,
)
from knowledge.extraction import (
    ExtractionConfig,
    ExtractionError,
    ExtractionTimeoutError,
    ExtractionUnsupportedError,
    chunk_pages,
    extract_document_pages,
)
from knowledge.models import KnowledgeChunkRecord, KnowledgeDocumentRecord
from knowledge.normalize import (
    INSUFFICIENT_EVIDENCE_TEXT,
    MAX_RAG_EXCERPTS,
    detect_prompt_injection,
    normalize_persian_text,
    tokenize_persian,
    wrap_untrusted_chunk,
)
from knowledge.schemas import (
    Answer,
    Document,
    KnowledgeDocumentItem,
    KnowledgeDocumentPage,
)
from platform_access.policy import Principal, require_owner_or_permission
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_core.errors import AppError, ConflictError, NotFoundError, ValidationAppError
from platform_core.schemas import Ok
from platform_db.pagination import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    apply_keyset_pagination,
    build_cursor_page,
)
from platform_jobs.envelope import EventEnvelope
from platform_storage.adapter import StorageAdapter, StorageError
from storage.models import FileRecord, FileShareRecord, FileVersionRecord

logger = logging.getLogger("knowledge.service")

SUBSCRIBED_FILE_EVENTS: tuple[str, ...] = (
    "file.deleted",
    "file.quarantined",
    "file.versioned",
    "file.share.created",
    "file.share.revoked",
)


@dataclass(frozen=True, slots=True)
class KnowledgeConfig:
    """Configuration knobs for the Knowledge & RAG engine."""

    vector_dim: int = DEFAULT_VECTOR_DIM
    embedding_model: str = DEFAULT_EMBEDDING_MODEL
    initial_index_version: int = DEFAULT_INDEX_VERSION
    max_excerpts: int = MAX_RAG_EXCERPTS
    min_relevance_score: float = 0.12
    min_semantic_only_cosine: float = 0.45
    namespace: str = "default"
    extraction: ExtractionConfig = field(default_factory=ExtractionConfig)
    search_cache_ttl_seconds: int = 120
    lexical_weight: float = 0.55
    semantic_weight: float = 0.45


@dataclass(frozen=True, slots=True)
class SearchDiagnostics:
    """Measured retrieval metrics returned by search_with_diagnostics for eval suites."""

    answer: Answer
    ttft_ms: float
    effective_limit: int
    raw_limit: int
    candidate_count: int
    returned_count: int
    grounded: bool
    injection_flags: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _FileSnapshot:
    file_id: str
    owner_id: str
    namespace: str
    visibility: str
    current_version: int
    object_key: str
    content_type: str
    acl_scope: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _ScoredChunk:
    chunk_id: str
    document_id: str
    file_id: str
    file_version: int
    page: int
    chunk_index: int
    index_version: int
    content: str
    score: float


def _acl_allows(acl_scope: dict[str, Any] | None, *, owner_id: str, user_id: str) -> bool:
    if user_id == owner_id:
        return True
    if not isinstance(acl_scope, dict):
        return False
    if acl_scope.get("owner_id") == user_id:
        return True
    if acl_scope.get("visibility") == "public":
        return True
    allowed = acl_scope.get("allowed_principals")
    return isinstance(allowed, list) and user_id in allowed


def _build_acl_scope(
    *,
    owner_id: str,
    visibility: str,
    shared_principals: list[str],
) -> dict[str, Any]:
    deduped = sorted({pid for pid in shared_principals if pid and pid != owner_id})
    return {
        "owner_id": owner_id,
        "visibility": visibility,
        "allowed_principals": deduped,
    }


def _to_doc_item(row: KnowledgeDocumentRecord) -> KnowledgeDocumentItem:
    return KnowledgeDocumentItem(
        id=row.id,
        file_id=row.file_id,
        file_version=int(row.file_version),
        owner_id=row.owner_id,
        namespace=row.namespace,
        status=row.status,
        is_locked_out=bool(row.is_locked_out),
        index_version=int(row.index_version),
        embedding_model=row.embedding_model,
        chunk_count=int(row.chunk_count),
        created_at=ensure_utc(row.created_at),
        updated_at=ensure_utc(row.updated_at),
    )


class KnowledgeService:
    """RAG indexing, hybrid ACL search, Read-ACL Lockout, and outbox event sync."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        storage_adapter: StorageAdapter,
        idempotency: IdempotencyService,
        embedding_adapter: EmbeddingAdapter | None = None,
        cache: RedisCacheClient | None = None,
        outbox: OutboxPublisher | None = None,
        config: KnowledgeConfig | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage_adapter
        self._idempotency = idempotency
        self._config = config or KnowledgeConfig()
        self._embeddings: EmbeddingAdapter = embedding_adapter or OfflineHashEmbeddingAdapter(
            dimension=self._config.vector_dim,
            model_name=self._config.embedding_model,
        )
        self._cache = cache
        self._clock: Clock = clock or SystemClock()
        self._outbox = outbox or OutboxPublisher(clock=self._clock)
        self._cache_epoch: int = 0
        self._tracked_cache_keys: set[str] = set()
        self._local_search_cache: dict[str, dict[str, Any]] = {}

    @property
    def cache_epoch(self) -> int:
        return self._cache_epoch

    async def _publish_knowledge_event(
        self,
        session: AsyncSession,
        *,
        topic: str,
        doc_id: str,
        data: dict[str, Any],
        version: int,
        occurred_at: datetime,
    ) -> None:
        await self._outbox.publish(
            session,
            topic=topic,
            aggregate="knowledge_document",
            resource_id=doc_id,
            data=data,
            version=version,
            occurred_at=occurred_at,
        )

    async def _load_active_shared_principals(
        self,
        session: AsyncSession,
        *,
        file_id: str,
        now: datetime,
    ) -> list[str]:
        rows = list(
            (
                await session.scalars(
                    select(FileShareRecord).where(
                        FileShareRecord.file_id == file_id,
                        FileShareRecord.share_type == "principal",
                        FileShareRecord.revoked_at.is_(None),
                        FileShareRecord.target_principal_id.is_not(None),
                    )
                )
            ).all()
        )
        active: list[str] = []
        for share in rows:
            if share.expires_at is not None and ensure_utc(share.expires_at) <= now:
                continue
            if share.target_principal_id:
                active.append(share.target_principal_id)
        return sorted(set(active))

    async def _load_file_acl_scope(
        self,
        session: AsyncSession,
        file_row: FileRecord,
        *,
        now: datetime,
    ) -> dict[str, Any]:
        shared = await self._load_active_shared_principals(
            session,
            file_id=file_row.id,
            now=now,
        )
        return _build_acl_scope(
            owner_id=file_row.owner_id,
            visibility=file_row.visibility,
            shared_principals=shared,
        )

    async def _read_file_bytes(self, object_key: str) -> bytes:
        max_bytes = self._config.extraction.max_input_bytes
        buf = bytearray()
        try:
            async for chunk in self._storage.open_stream(object_key):
                if not chunk:
                    continue
                if len(buf) + len(chunk) > max_bytes:
                    raise ValidationAppError(
                        f"File exceeds extraction size limit ({max_bytes} bytes).",
                        code="FILE_TOO_LARGE",
                    )
                buf.extend(chunk)
        except StorageError as exc:
            raise ConflictError(
                "Unable to read source file content from storage.",
                code="STORAGE_READ_ERROR",
            ) from exc
        return bytes(buf)

    async def invalidate_search_caches(
        self,
        *,
        file_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        """Synchronously bump cache epoch, purge search caches, and drop search idempotency rows."""
        self._cache_epoch += 1
        keys_to_clear = list(self._tracked_cache_keys)
        self._tracked_cache_keys.clear()
        self._local_search_cache.clear()
        if self._cache is not None:
            for cache_key in keys_to_clear:
                await self._cache.invalidate(cache_key)

        purge_stmt = delete(IdempotencyRecord).where(
            IdempotencyRecord.operation == "post_knowledge_search"
        )
        if session is not None:
            await session.execute(purge_stmt)
        else:
            async with self._session_factory() as own_session:
                await own_session.execute(purge_stmt)
                await own_session.commit()

        logger.info(
            "knowledge_search_cache_purged",
            extra={"file_id": file_id or "*", "cache_epoch": self._cache_epoch},
        )

    async def _prepare_file_snapshot(
        self,
        session: AsyncSession,
        *,
        file_id: str,
        target_version: int | None,
        caller: Principal | None,
        now: datetime,
    ) -> _FileSnapshot:
        file_row = await session.get(FileRecord, file_id)
        if file_row is None or file_row.scan_state == "purged":
            raise NotFoundError("File not found.", code="NOT_FOUND")

        acl_scope = await self._load_file_acl_scope(session, file_row, now=now)
        if caller is not None:
            allowed_principals = acl_scope.get("allowed_principals", [])
            is_shared_with_caller = (
                isinstance(allowed_principals, list) and caller.user_id in allowed_principals
            )
            if caller.user_id != file_row.owner_id and not is_shared_with_caller:
                require_owner_or_permission(caller, file_row.owner_id)

        if file_row.deleted_at is not None:
            raise ConflictError("File has been deleted and cannot be indexed.", code="FILE_DELETED")
        if file_row.scan_state == "quarantined":
            raise AppError(
                "File is quarantined and cannot be indexed.",
                status_code=423,
                code="FILE_QUARANTINED",
            )
        if file_row.scan_state == "scan_failed":
            raise AppError(
                "File failed antivirus scan and cannot be indexed.",
                status_code=423,
                code="FILE_SCAN_FAILED",
            )
        if file_row.scan_state != "clean":
            raise ConflictError(
                f"File is not clean for indexing (state: {file_row.scan_state}).",
                code="FILE_NOT_CLEAN",
            )

        version_num = int(file_row.current_version if target_version is None else target_version)
        object_key = file_row.object_key
        ver_row = await session.scalar(
            select(FileVersionRecord).where(
                FileVersionRecord.file_id == file_id,
                FileVersionRecord.version_number == version_num,
            )
        )
        if ver_row is not None:
            if ver_row.purged_at is not None:
                raise ConflictError("Target file version has been purged.", code="FILE_DELETED")
            if ver_row.scan_state == "quarantined":
                raise AppError(
                    "Target file version is quarantined.",
                    status_code=423,
                    code="FILE_QUARANTINED",
                )
            if ver_row.scan_state == "scan_failed":
                raise AppError(
                    "Target file version failed antivirus scan.",
                    status_code=423,
                    code="FILE_SCAN_FAILED",
                )
            if ver_row.scan_state != "clean":
                raise ConflictError(
                    f"Target file version is not clean (state: {ver_row.scan_state}).",
                    code="FILE_NOT_CLEAN",
                )
            object_key = ver_row.object_key

        content_type = file_row.detected_content_type or file_row.declared_content_type
        return _FileSnapshot(
            file_id=file_row.id,
            owner_id=file_row.owner_id,
            namespace=file_row.namespace or self._config.namespace,
            visibility=file_row.visibility,
            current_version=version_num,
            object_key=object_key,
            content_type=content_type,
            acl_scope=acl_scope,
        )

    async def _extract_and_embed(
        self,
        snapshot: _FileSnapshot,
    ) -> list[tuple[int, int, str, str, list[float]]]:
        raw_bytes = await self._read_file_bytes(snapshot.object_key)
        try:
            pages = await extract_document_pages(
                raw_bytes,
                content_type=snapshot.content_type,
                config=self._config.extraction,
            )
        except ExtractionTimeoutError as exc:
            raise AppError(str(exc), status_code=504, code="EXTRACTION_TIMEOUT") from exc
        except ExtractionUnsupportedError as exc:
            raise ValidationAppError(str(exc), code="UNSUPPORTED_FILE_TYPE") from exc
        except ExtractionError as exc:
            raise ValidationAppError(str(exc), code="EXTRACTION_FAILED") from exc

        chunks = chunk_pages(
            pages,
            chunk_size_tokens=self._config.extraction.chunk_size_tokens,
            chunk_overlap_tokens=self._config.extraction.chunk_overlap_tokens,
        )
        if not chunks:
            return []

        vectors = await self._embeddings.embed_texts([c.normalized_text for c in chunks])
        return [
            (c.page, c.chunk_index, c.content, c.normalized_text, vec)
            for c, vec in zip(chunks, vectors, strict=True)
        ]

    async def index_document(
        self,
        principal: Principal,
        *,
        file_id: str,
        idempotency_key: str,
    ) -> Document:
        """Index a clean, non-deleted file (or shadow re-index an existing doc) idempotently."""

        async def _run() -> tuple[int, dict[str, Any]]:
            now = ensure_utc(self._clock.now())
            async with self._session_factory() as session:
                snapshot = await self._prepare_file_snapshot(
                    session,
                    file_id=file_id,
                    target_version=None,
                    caller=principal,
                    now=now,
                )
                existing_doc = await session.scalar(
                    select(KnowledgeDocumentRecord).where(
                        KnowledgeDocumentRecord.file_id == file_id,
                        KnowledgeDocumentRecord.owner_id == snapshot.owner_id,
                        KnowledgeDocumentRecord.status != "deleted",
                    )
                )
                existing_id = existing_doc.id if existing_doc is not None else None
                old_index_version = (
                    int(existing_doc.index_version) if existing_doc is not None else 0
                )

            # Perform storage read, sandboxed extraction, and embeddings strictly outside DB TX.
            embedded_chunks = await self._extract_and_embed(snapshot)
            new_index_version = (
                old_index_version + 1
                if existing_id is not None
                else self._config.initial_index_version
            )
            now_commit = ensure_utc(self._clock.now())

            async with self._session_factory() as session:
                if existing_id is not None:
                    doc = await session.get(KnowledgeDocumentRecord, existing_id)
                    if doc is None:
                        raise NotFoundError("Knowledge document disappeared.", code="NOT_FOUND")
                    event_topic = "knowledge.document.reindexed"
                else:
                    doc = KnowledgeDocumentRecord(
                        file_id=snapshot.file_id,
                        file_version=snapshot.current_version,
                        owner_id=snapshot.owner_id,
                        acl_scope=snapshot.acl_scope,
                        namespace=snapshot.namespace,
                        status="indexing",
                        is_locked_out=False,
                        index_version=new_index_version,
                        embedding_model=self._embeddings.model_name,
                        chunk_count=0,
                        created_at=now_commit,
                        updated_at=now_commit,
                    )
                    session.add(doc)
                    await session.flush()
                    event_topic = "knowledge.document.indexed"

                # Shadow-write chunks under new_index_version before swapping active pointer.
                for page, chunk_idx, content, norm_text, vec in embedded_chunks:
                    session.add(
                        KnowledgeChunkRecord(
                            document_id=doc.id,
                            file_id=snapshot.file_id,
                            file_version=snapshot.current_version,
                            owner_id=snapshot.owner_id,
                            acl_scope=snapshot.acl_scope,
                            page=page,
                            chunk_index=chunk_idx,
                            content=content,
                            normalized_text=norm_text,
                            embedding_json=vec,
                            index_version=new_index_version,
                            embedding_model=self._embeddings.model_name,
                            created_at=now_commit,
                        )
                    )
                await session.flush()

                # Atomic swap on the document row.
                doc.file_version = snapshot.current_version
                doc.acl_scope = snapshot.acl_scope
                doc.status = "ready"
                doc.is_locked_out = False
                doc.index_version = new_index_version
                doc.embedding_model = self._embeddings.model_name
                doc.chunk_count = len(embedded_chunks)
                doc.updated_at = now_commit

                await self._publish_knowledge_event(
                    session,
                    topic=event_topic,
                    doc_id=doc.id,
                    data={
                        "document_id": doc.id,
                        "file_id": snapshot.file_id,
                        "file_version": snapshot.current_version,
                        "owner_id": snapshot.owner_id,
                        "index_version": new_index_version,
                        "chunk_count": len(embedded_chunks),
                    },
                    version=new_index_version,
                    occurred_at=now_commit,
                )
                await session.commit()
                doc_id = doc.id
                doc_state = doc.status
                doc_version = int(doc.index_version)

            if existing_id is not None and old_index_version > 0:
                async with self._session_factory() as cleanup_session:
                    await cleanup_session.execute(
                        delete(KnowledgeChunkRecord).where(
                            KnowledgeChunkRecord.document_id == doc_id,
                            KnowledgeChunkRecord.index_version != new_index_version,
                        )
                    )
                    await cleanup_session.commit()

            await self.invalidate_search_caches(file_id=snapshot.file_id)
            result = Document(
                id=doc_id,
                file_id=snapshot.file_id,
                state=doc_state,
                version=doc_version,
            )
            return 200, result.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_knowledge_documents",
            key=idempotency_key,
            payload={"file_id": file_id},
            handler=_run,
        )
        return Document.model_validate(body)

    async def _lock_out_and_purge_docs(
        self,
        doc_ids: list[str],
        *,
        file_id: str | None,
        final_status: str,
        event_topic: str,
        reason: str,
        external_session: AsyncSession | None = None,
    ) -> int:
        if not doc_ids:
            await self.invalidate_search_caches(file_id=file_id, session=external_session)
            return 0

        now = ensure_utc(self._clock.now())
        if external_session is not None:
            await external_session.execute(
                update(KnowledgeDocumentRecord)
                .where(KnowledgeDocumentRecord.id.in_(doc_ids))
                .values(is_locked_out=True, status="locked_out", updated_at=now)
            )
            await external_session.flush()
            await self.invalidate_search_caches(file_id=file_id, session=external_session)
            await external_session.execute(
                delete(KnowledgeChunkRecord).where(
                    KnowledgeChunkRecord.document_id.in_(doc_ids)
                )
            )
            await external_session.execute(
                update(KnowledgeDocumentRecord)
                .where(KnowledgeDocumentRecord.id.in_(doc_ids))
                .values(status=final_status, chunk_count=0, updated_at=now)
            )
            for doc_id in doc_ids:
                await self._publish_knowledge_event(
                    external_session,
                    topic=event_topic,
                    doc_id=doc_id,
                    data={"document_id": doc_id, "file_id": file_id, "reason": reason},
                    version=1,
                    occurred_at=now,
                )
            await external_session.flush()
            return len(doc_ids)

        # Step 1 (SC-02): Commit Read-ACL Lockout (is_locked_out=True) FIRST.
        async with self._session_factory() as session:
            await session.execute(
                update(KnowledgeDocumentRecord)
                .where(KnowledgeDocumentRecord.id.in_(doc_ids))
                .values(is_locked_out=True, status="locked_out", updated_at=now)
            )
            await session.commit()

        # Step 2 (SC-02): Synchronously purge search/idempotency caches.
        await self.invalidate_search_caches(file_id=file_id)

        # Step 3 (SC-02): Purge chunks/vectors and finalize document status.
        async with self._session_factory() as session:
            await session.execute(
                delete(KnowledgeChunkRecord).where(
                    KnowledgeChunkRecord.document_id.in_(doc_ids)
                )
            )
            await session.execute(
                update(KnowledgeDocumentRecord)
                .where(KnowledgeDocumentRecord.id.in_(doc_ids))
                .values(
                    status=final_status,
                    chunk_count=0,
                    updated_at=ensure_utc(self._clock.now()),
                )
            )
            for doc_id in doc_ids:
                await self._publish_knowledge_event(
                    session,
                    topic=event_topic,
                    doc_id=doc_id,
                    data={"document_id": doc_id, "file_id": file_id, "reason": reason},
                    version=1,
                    occurred_at=ensure_utc(self._clock.now()),
                )
            await session.commit()
        return len(doc_ids)

    async def delete_document(
        self,
        principal: Principal,
        *,
        document_id: str,
        idempotency_key: str,
    ) -> Ok:
        """Commit is_locked_out=True FIRST + purge caches synchronously, then purge chunks."""

        async def _run() -> tuple[int, dict[str, Any]]:
            async with self._session_factory() as session:
                doc = await session.get(KnowledgeDocumentRecord, document_id)
                if doc is None or doc.status == "deleted":
                    raise NotFoundError("Knowledge document not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, doc.owner_id)
                file_id = doc.file_id

            await self._lock_out_and_purge_docs(
                [document_id],
                file_id=file_id,
                final_status="deleted",
                event_topic="knowledge.document.deleted",
                reason="user_deleted",
            )
            return 200, Ok(ok=True).model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="delete_knowledge_documents_id",
            key=idempotency_key,
            payload={"document_id": document_id},
            handler=_run,
        )
        return Ok.model_validate(body)

    async def list_documents(
        self,
        principal: Principal,
        *,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> KnowledgeDocumentPage:
        """V4.1+ cursor-paginated index status restricted to the caller's documents."""
        async with self._session_factory() as session:
            stmt: Select[Any] = select(KnowledgeDocumentRecord).where(
                KnowledgeDocumentRecord.owner_id == principal.user_id
            )
            paginated, effective_limit = apply_keyset_pagination(
                stmt,
                created_at_col=KnowledgeDocumentRecord.created_at,
                id_col=KnowledgeDocumentRecord.id,
                cursor=cursor,
                limit=limit,
                default_limit=DEFAULT_PAGE_LIMIT,
                max_limit=MAX_PAGE_LIMIT,
                descending=True,
            )
            rows = list((await session.scalars(paginated)).all())

        page_rows, next_cursor, has_more = build_cursor_page(
            rows,
            limit=effective_limit,
            key_getter=lambda r: (ensure_utc(r.created_at), r.id),
        )
        return KnowledgeDocumentPage(
            items=[_to_doc_item(r) for r in page_rows],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    def _search_cache_key(self, user_id: str, normalized_query: str, effective_limit: int) -> str:
        digest = hashlib.sha256(
            f"{self._cache_epoch}|{user_id}|{effective_limit}|{normalized_query}".encode()
        ).hexdigest()
        return f"knowledge:search:{digest}"

    async def _post_retrieval_verify(
        self,
        session: AsyncSession,
        *,
        scored: list[_ScoredChunk],
        user_id: str,
        effective_limit: int,
        now: datetime,
    ) -> list[_ScoredChunk]:
        """Post-retrieval ACL, lockout, index_version, and source file liveness re-check."""
        if not scored:
            return []
        doc_ids = {s.document_id for s in scored}
        file_ids = {s.file_id for s in scored}

        docs_by_id = {
            row.id: row
            for row in (
                await session.scalars(
                    select(KnowledgeDocumentRecord).where(
                        KnowledgeDocumentRecord.id.in_(doc_ids)
                    )
                )
            ).all()
        }
        files_by_id = {
            row.id: row
            for row in (
                await session.scalars(select(FileRecord).where(FileRecord.id.in_(file_ids)))
            ).all()
        }
        active_shares: dict[str, set[str]] = {}
        if files_by_id:
            share_rows = list(
                (
                    await session.scalars(
                        select(FileShareRecord).where(
                            FileShareRecord.file_id.in_(set(files_by_id.keys())),
                            FileShareRecord.share_type == "principal",
                            FileShareRecord.revoked_at.is_(None),
                            FileShareRecord.target_principal_id.is_not(None),
                        )
                    )
                ).all()
            )
            for share in share_rows:
                if share.expires_at is not None and ensure_utc(share.expires_at) <= now:
                    continue
                if share.target_principal_id:
                    active_shares.setdefault(share.file_id, set()).add(share.target_principal_id)

        verified: list[_ScoredChunk] = []
        for item in scored:
            if len(verified) >= effective_limit:
                break
            doc = docs_by_id.get(item.document_id)
            if (
                doc is None
                or doc.is_locked_out
                or doc.status != "ready"
                or int(doc.index_version) != item.index_version
                or not _acl_allows(doc.acl_scope, owner_id=doc.owner_id, user_id=user_id)
            ):
                continue

            file_row = files_by_id.get(item.file_id)
            if file_row is not None:
                if file_row.deleted_at is not None or file_row.scan_state != "clean":
                    continue
                is_owner = file_row.owner_id == user_id
                is_public = file_row.visibility == "public"
                is_shared = user_id in active_shares.get(file_row.id, set())
                if not (is_owner or is_public or is_shared):
                    continue

            verified.append(item)
        return verified

    async def search_with_diagnostics(
        self,
        principal: Principal,
        *,
        query: str,
        limit: int,
        idempotency_key: str,
    ) -> SearchDiagnostics:
        """Execute ACL-enforced hybrid RAG search (EXCLUDED from idempotency_keys per SC-02)."""
        if not idempotency_key or not idempotency_key.strip():
            raise ValidationAppError(
                "Idempotency-Key header must not be blank.",
                code="INVALID_IDEMPOTENCY_KEY",
            )
        t0 = time.perf_counter()
        raw_limit = int(limit)
        if raw_limit < 1:
            raise ValidationAppError("limit must be >= 1.", code="INVALID_LIMIT")
        # D-04 / SC-18: silently clamp limit to min(limit, 5).
        effective_limit = min(raw_limit, self._config.max_excerpts)
        normalized_query = normalize_persian_text(query)
        query_tokens = tokenize_persian(normalized_query, drop_stopwords=True)
        if not query_tokens:
            query_tokens = tokenize_persian(normalized_query)

        if not query_tokens:
            ttft_ms = (time.perf_counter() - t0) * 1000.0
            return SearchDiagnostics(
                answer=Answer(excerpts=[INSUFFICIENT_EVIDENCE_TEXT], document_ids=[]),
                ttft_ms=ttft_ms,
                effective_limit=effective_limit,
                raw_limit=raw_limit,
                candidate_count=0,
                returned_count=0,
                grounded=False,
                injection_flags=(),
            )

        # Track cache key strictly for synchronous purge verification; always re-verify live ACL.
        cache_key = self._search_cache_key(principal.user_id, normalized_query, effective_limit)
        cached_candidates: list[_ScoredChunk] | None = None
        raw_cached = self._local_search_cache.get(cache_key)
        if raw_cached is None and self._cache is not None:
            cached_str = await self._cache.get(cache_key)
            if cached_str is not None:
                try:
                    raw_cached = json.loads(cached_str)
                except ValueError:
                    raw_cached = None
        if isinstance(raw_cached, dict) and raw_cached.get("epoch") == self._cache_epoch:
            raw_items = raw_cached.get("items", [])
            cached_candidates = [_ScoredChunk(**entry) for entry in raw_items]

        now = ensure_utc(self._clock.now())
        if cached_candidates is None:
            # Pre-retrieval ACL enforcement: load only active, unlocked, authorized chunks.
            async with self._session_factory() as session:
                stmt = (
                    select(KnowledgeChunkRecord, KnowledgeDocumentRecord)
                    .join(
                        KnowledgeDocumentRecord,
                        (KnowledgeChunkRecord.document_id == KnowledgeDocumentRecord.id)
                        & (
                            KnowledgeChunkRecord.index_version
                            == KnowledgeDocumentRecord.index_version
                        ),
                    )
                    .where(
                        KnowledgeDocumentRecord.is_locked_out.is_(False),
                        KnowledgeDocumentRecord.status == "ready",
                    )
                )
                rows = list((await session.execute(stmt)).all())

            authorized: list[tuple[KnowledgeChunkRecord, list[str]]] = []
            for chunk_row, doc_row in rows:
                if not _acl_allows(
                    doc_row.acl_scope, owner_id=doc_row.owner_id, user_id=principal.user_id
                ):
                    continue
                if not _acl_allows(
                    chunk_row.acl_scope, owner_id=chunk_row.owner_id, user_id=principal.user_id
                ):
                    continue
                doc_tokens = tokenize_persian(chunk_row.normalized_text, drop_stopwords=True)
                if not doc_tokens:
                    doc_tokens = tokenize_persian(chunk_row.normalized_text)
                authorized.append((chunk_row, doc_tokens))

            candidate_count = len(authorized)
            if authorized:
                query_vec = await self._embeddings.embed_query(normalized_query)
                total_docs = len(authorized)
                avg_doc_len = sum(len(toks) for _c, toks in authorized) / float(total_docs)
                df_counter: Counter[str] = Counter()
                for _chunk, toks in authorized:
                    for term in set(toks):
                        df_counter[term] += 1

                query_term_set = set(query_tokens)
                scored_all: list[_ScoredChunk] = []
                for chunk_row, doc_tokens in authorized:
                    lex = bm25_score(
                        query_tokens,
                        doc_tokens,
                        avg_doc_len=avg_doc_len,
                        doc_freq=df_counter,
                        total_docs=total_docs,
                    )
                    vec = chunk_row.embedding_json
                    cos = (
                        cosine_similarity(query_vec, vec)
                        if isinstance(vec, list) and len(vec) == len(query_vec)
                        else 0.0
                    )
                    base_score = hybrid_score(
                        lex,
                        cos,
                        lexical_weight=self._config.lexical_weight,
                        semantic_weight=self._config.semantic_weight,
                    )
                    # Deterministic reranker boost for exact phrase / token coverage.
                    coverage = len(query_term_set & set(doc_tokens)) / float(len(query_term_set))
                    phrase_boost = (
                        0.10 if normalized_query in chunk_row.normalized_text.lower() else 0.0
                    )
                    final_score = base_score + (0.05 * coverage) + phrase_boost

                    if (
                        (lex > 0.0 and final_score >= self._config.min_relevance_score)
                        or cos >= self._config.min_semantic_only_cosine
                    ):
                        scored_all.append(
                            _ScoredChunk(
                                chunk_id=chunk_row.id,
                                document_id=chunk_row.document_id,
                                file_id=chunk_row.file_id,
                                file_version=int(chunk_row.file_version),
                                page=int(chunk_row.page),
                                chunk_index=int(chunk_row.chunk_index),
                                index_version=int(chunk_row.index_version),
                                content=chunk_row.content,
                                score=final_score,
                            )
                        )

                scored_all.sort(
                    key=lambda item: (-item.score, item.document_id, item.chunk_index)
                )
                ranked = scored_all[: effective_limit * 2]
            else:
                ranked = []

            serialized = {
                "epoch": self._cache_epoch,
                "items": [
                    {
                        "chunk_id": s.chunk_id,
                        "document_id": s.document_id,
                        "file_id": s.file_id,
                        "file_version": s.file_version,
                        "page": s.page,
                        "chunk_index": s.chunk_index,
                        "index_version": s.index_version,
                        "content": s.content,
                        "score": s.score,
                    }
                    for s in ranked
                ],
            }
            self._tracked_cache_keys.add(cache_key)
            self._local_search_cache[cache_key] = serialized
            if self._cache is not None:
                await self._cache.set(
                    cache_key,
                    json.dumps(serialized, ensure_ascii=False),
                    ttl_seconds=self._config.search_cache_ttl_seconds,
                )
        else:
            ranked = cached_candidates
            candidate_count = len(ranked)

        # Post-retrieval ACL & liveness check against fresh DB state (SC-02).
        async with self._session_factory() as verify_session:
            verified = await self._post_retrieval_verify(
                verify_session,
                scored=ranked,
                user_id=principal.user_id,
                effective_limit=effective_limit,
                now=now,
            )

        ttft_ms = (time.perf_counter() - t0) * 1000.0
        if not verified:
            return SearchDiagnostics(
                answer=Answer(excerpts=[INSUFFICIENT_EVIDENCE_TEXT], document_ids=[]),
                ttft_ms=ttft_ms,
                effective_limit=effective_limit,
                raw_limit=raw_limit,
                candidate_count=candidate_count,
                returned_count=0,
                grounded=False,
                injection_flags=(),
            )

        excerpts: list[str] = []
        doc_ids: list[str] = []
        seen_docs: set[str] = set()
        flags: set[str] = set()
        for item in verified:
            flags.update(detect_prompt_injection(item.content))
            excerpts.append(
                wrap_untrusted_chunk(
                    item.content,
                    source=f"{item.file_id}:v{item.file_version}",
                    page=item.page,
                )
            )
            if item.document_id not in seen_docs:
                seen_docs.add(item.document_id)
                doc_ids.append(item.document_id)

        return SearchDiagnostics(
            answer=Answer(excerpts=excerpts, document_ids=doc_ids),
            ttft_ms=ttft_ms,
            effective_limit=effective_limit,
            raw_limit=raw_limit,
            candidate_count=candidate_count,
            returned_count=len(excerpts),
            grounded=True,
            injection_flags=tuple(sorted(flags)),
        )

    async def search(
        self,
        principal: Principal,
        *,
        query: str,
        limit: int,
        idempotency_key: str,
    ) -> Answer:
        """Public V4 POST /knowledge/search endpoint handler (strict Answer schema)."""
        diagnostics = await self.search_with_diagnostics(
            principal,
            query=query,
            limit=limit,
            idempotency_key=idempotency_key,
        )
        return diagnostics.answer

    async def _handle_file_versioned(
        self,
        *,
        file_id: str,
        target_version: int | None,
        external_session: AsyncSession | None = None,
    ) -> None:
        now = ensure_utc(self._clock.now())
        if external_session is not None:
            docs = list(
                (
                    await external_session.scalars(
                        select(KnowledgeDocumentRecord).where(
                            KnowledgeDocumentRecord.file_id == file_id,
                            KnowledgeDocumentRecord.status != "deleted",
                        )
                    )
                ).all()
            )
        else:
            async with self._session_factory() as session:
                docs = list(
                    (
                        await session.scalars(
                            select(KnowledgeDocumentRecord).where(
                                KnowledgeDocumentRecord.file_id == file_id,
                                KnowledgeDocumentRecord.status != "deleted",
                            )
                        )
                    ).all()
                )
        if not docs:
            return

        doc_ids = [d.id for d in docs]
        try:
            if external_session is not None:
                snapshot = await self._prepare_file_snapshot(
                    external_session,
                    file_id=file_id,
                    target_version=target_version,
                    caller=None,
                    now=now,
                )
            else:
                async with self._session_factory() as session:
                    snapshot = await self._prepare_file_snapshot(
                        session,
                        file_id=file_id,
                        target_version=target_version,
                        caller=None,
                        now=now,
                    )
        except AppError as exc:
            # If the new version is quarantined/deleted/not clean, immediately lock out!
            if exc.status_code in (409, 423):
                await self._lock_out_and_purge_docs(
                    doc_ids,
                    file_id=file_id,
                    final_status="locked_out",
                    event_topic="knowledge.document.locked_out",
                    reason=exc.code.lower(),
                    external_session=external_session,
                )
            return

        embedded_chunks = await self._extract_and_embed(snapshot)
        swap_now = ensure_utc(self._clock.now())

        async def _apply_swap(sess: AsyncSession) -> list[tuple[str, int]]:
            swapped: list[tuple[str, int]] = []
            for doc_id in doc_ids:
                doc = await sess.get(KnowledgeDocumentRecord, doc_id)
                if doc is None or doc.status == "deleted":
                    continue
                new_idx_ver = int(doc.index_version) + 1
                for page, chunk_idx, content, norm_text, vec in embedded_chunks:
                    sess.add(
                        KnowledgeChunkRecord(
                            document_id=doc.id,
                            file_id=snapshot.file_id,
                            file_version=snapshot.current_version,
                            owner_id=doc.owner_id,
                            acl_scope=snapshot.acl_scope,
                            page=page,
                            chunk_index=chunk_idx,
                            content=content,
                            normalized_text=norm_text,
                            embedding_json=vec,
                            index_version=new_idx_ver,
                            embedding_model=self._embeddings.model_name,
                            created_at=swap_now,
                        )
                    )
                await sess.flush()
                doc.file_version = snapshot.current_version
                doc.acl_scope = snapshot.acl_scope
                doc.index_version = new_idx_ver
                doc.status = "ready"
                doc.is_locked_out = False
                doc.embedding_model = self._embeddings.model_name
                doc.chunk_count = len(embedded_chunks)
                doc.updated_at = swap_now
                await self._publish_knowledge_event(
                    sess,
                    topic="knowledge.document.reindexed",
                    doc_id=doc.id,
                    data={
                        "document_id": doc.id,
                        "file_id": snapshot.file_id,
                        "file_version": snapshot.current_version,
                        "index_version": new_idx_ver,
                        "chunk_count": len(embedded_chunks),
                    },
                    version=new_idx_ver,
                    occurred_at=swap_now,
                )
                swapped.append((doc.id, new_idx_ver))
            return swapped

        if external_session is not None:
            swapped = await _apply_swap(external_session)
            await external_session.flush()
            for doc_id, new_idx_ver in swapped:
                await external_session.execute(
                    delete(KnowledgeChunkRecord).where(
                        KnowledgeChunkRecord.document_id == doc_id,
                        KnowledgeChunkRecord.index_version != new_idx_ver,
                    )
                )
            await self.invalidate_search_caches(file_id=file_id, session=external_session)
            return

        async with self._session_factory() as session:
            swapped = await _apply_swap(session)
            await session.commit()

        await self.invalidate_search_caches(file_id=file_id)

        if swapped:
            async with self._session_factory() as cleanup_session:
                for doc_id, new_idx_ver in swapped:
                    await cleanup_session.execute(
                        delete(KnowledgeChunkRecord).where(
                            KnowledgeChunkRecord.document_id == doc_id,
                            KnowledgeChunkRecord.index_version != new_idx_ver,
                        )
                    )
                await cleanup_session.commit()

    async def _handle_share_acl_sync(
        self,
        *,
        file_id: str,
        topic: str,
        data: dict[str, Any],
        external_session: AsyncSession | None = None,
    ) -> None:
        now = ensure_utc(self._clock.now())

        async def _sync(sess: AsyncSession) -> None:
            docs = list(
                (
                    await sess.scalars(
                        select(KnowledgeDocumentRecord).where(
                            KnowledgeDocumentRecord.file_id == file_id,
                            KnowledgeDocumentRecord.status != "deleted",
                        )
                    )
                ).all()
            )
            if not docs:
                return
            file_row = await sess.get(FileRecord, file_id)
            if file_row is not None:
                authoritative_acl = await self._load_file_acl_scope(sess, file_row, now=now)
                for doc in docs:
                    doc.acl_scope = authoritative_acl
                    doc.updated_at = now
                await sess.execute(
                    update(KnowledgeChunkRecord)
                    .where(KnowledgeChunkRecord.file_id == file_id)
                    .values(acl_scope=authoritative_acl)
                )
            elif topic == "file.share.revoked":
                # Fail-closed fallback when file row is unavailable: only allow revocation.
                target_pid = data.get("target_principal_id")
                if isinstance(target_pid, str) and target_pid:
                    for doc in docs:
                        current = dict(doc.acl_scope or {})
                        principals = [
                            p
                            for p in current.get("allowed_principals", [])
                            if p != target_pid
                        ]
                        current["allowed_principals"] = principals
                        doc.acl_scope = current
                        doc.updated_at = now
                        await sess.execute(
                            update(KnowledgeChunkRecord)
                            .where(KnowledgeChunkRecord.document_id == doc.id)
                            .values(acl_scope=current)
                        )
            await sess.flush()

        if external_session is not None:
            await _sync(external_session)
            await self.invalidate_search_caches(file_id=file_id, session=external_session)
            return

        async with self._session_factory() as session:
            await _sync(session)
            await session.commit()
        await self.invalidate_search_caches(file_id=file_id)

    async def handle_event(
        self,
        envelope: EventEnvelope,
        session: AsyncSession | None = None,
    ) -> None:
        """Process subscribed storage outbox events (compatible with EventConsumer)."""
        topic = envelope.topic
        data = dict(envelope.data or {})
        file_id = str(data.get("file_id") or envelope.resource_id)
        if not file_id:
            return

        if topic in ("file.deleted", "file.quarantined"):
            if session is not None:
                doc_ids = list(
                    (
                        await session.scalars(
                            select(KnowledgeDocumentRecord.id).where(
                                KnowledgeDocumentRecord.file_id == file_id,
                                KnowledgeDocumentRecord.status != "deleted",
                            )
                        )
                    ).all()
                )
            else:
                async with self._session_factory() as read_session:
                    doc_ids = list(
                        (
                            await read_session.scalars(
                                select(KnowledgeDocumentRecord.id).where(
                                    KnowledgeDocumentRecord.file_id == file_id,
                                    KnowledgeDocumentRecord.status != "deleted",
                                )
                            )
                        ).all()
                    )
            is_deleted = topic == "file.deleted"
            await self._lock_out_and_purge_docs(
                doc_ids,
                file_id=file_id,
                final_status="deleted" if is_deleted else "locked_out",
                event_topic=(
                    "knowledge.document.deleted" if is_deleted else "knowledge.document.locked_out"
                ),
                reason=topic,
                external_session=session,
            )
            return

        if topic == "file.versioned":
            raw_ver = data.get("version_number")
            target_ver = int(raw_ver) if isinstance(raw_ver, int) and raw_ver >= 1 else None
            await self._handle_file_versioned(
                file_id=file_id,
                target_version=target_ver,
                external_session=session,
            )
            return

        if topic in ("file.share.created", "file.share.revoked"):
            await self._handle_share_acl_sync(
                file_id=file_id,
                topic=topic,
                data=data,
                external_session=session,
            )


__all__ = [
    "SUBSCRIBED_FILE_EVENTS",
    "KnowledgeConfig",
    "KnowledgeService",
    "SearchDiagnostics",
]
