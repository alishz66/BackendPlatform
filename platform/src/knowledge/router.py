"""FastAPI router for the 3 strict V4 knowledge ops + V4.1+ GET /knowledge/documents."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query

from knowledge.schemas import (
    Answer,
    Document,
    DocumentCreateRequest,
    KnowledgeDocumentPage,
    SearchRequest,
)
from knowledge.service import KnowledgeService
from platform_access.policy import AccessResolver, Principal, require_user
from platform_core.errors import ValidationAppError
from platform_core.schemas import Error, Ok

_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    "default": {"model": Error, "description": "Error"},
}


def _require_non_blank_key(idempotency_key: str) -> str:
    cleaned = idempotency_key.strip()
    if not cleaned:
        raise ValidationAppError(
            "Idempotency-Key header must not be blank.",
            code="INVALID_IDEMPOTENCY_KEY",
        )
    return cleaned


def build_knowledge_router(
    service: KnowledgeService,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> APIRouter:
    """Build the FastAPI APIRouter for knowledge endpoints (static routes before {id})."""
    router = APIRouter(prefix=prefix, tags=["knowledge"])

    @router.post(
        "/knowledge/documents",
        operation_id="post_knowledge_documents",
        response_model=Document,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "knowledge"},
    )
    async def post_knowledge_documents(
        body: DocumentCreateRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Document:
        return await service.index_document(
            principal,
            file_id=body.file_id,
            idempotency_key=_require_non_blank_key(idempotency_key),
        )

    @router.get(
        "/knowledge/documents",
        operation_id="get_knowledge_documents",
        response_model=KnowledgeDocumentPage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "knowledge", "x-version": "4.1"},
    )
    async def get_knowledge_documents(
        cursor: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> KnowledgeDocumentPage:
        return await service.list_documents(principal, cursor=cursor, limit=limit)

    @router.delete(
        "/knowledge/documents/{id}",
        operation_id="delete_knowledge_documents_id",
        response_model=Ok,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "knowledge"},
    )
    async def delete_knowledge_documents_id(
        id: str,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Ok:
        return await service.delete_document(
            principal,
            document_id=id,
            idempotency_key=_require_non_blank_key(idempotency_key),
        )

    @router.post(
        "/knowledge/search",
        operation_id="post_knowledge_search",
        response_model=Answer,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "knowledge"},
    )
    async def post_knowledge_search(
        body: SearchRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Answer:
        # SC-02: Idempotency-Key is accepted for contract compliance but NEVER replayed.
        return await service.search(
            principal,
            query=body.query,
            limit=body.limit,
            idempotency_key=_require_non_blank_key(idempotency_key),
        )

    return router


__all__ = ["build_knowledge_router"]
