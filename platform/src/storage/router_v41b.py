"""FastAPI router exposing V4.1b multipart, versions, purge, shares, and preview routes.

Mount this router BEFORE ``build_storage_v4_router`` so static routes
(``/files/multipart/initiate``, ``/files/shares/{token}``) match before ``GET /files/{id}``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query, Response

from platform_access.policy import AccessResolver, Principal, require_user
from platform_core.schemas import Error, Ok
from storage.schemas_v41a import FileMetadata
from storage.schemas_v41b import (
    DerivativeKind,
    FilePurgeResponse,
    FileVersionPage,
    MultipartCompleteRequest,
    MultipartInitiateRequest,
    MultipartInitiateResponse,
    PreviewResponse,
    ShareCreateRequest,
    ShareCreateResponse,
    ShareDownloadResponse,
    SharePage,
)
from storage.service_v41b import StorageServiceV41b

_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    "default": {"model": Error, "description": "Error"},
}


def build_storage_v41b_router(
    service: StorageServiceV41b,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> APIRouter:
    """Build the FastAPI APIRouter for V4.1b storage endpoints."""
    router = APIRouter(prefix=prefix, tags=["storage"])

    # --- 1. Static routes mounted before /files/{id} ---

    @router.post(
        "/files/multipart/initiate",
        operation_id="post_files_multipart_initiate",
        status_code=201,
        response_model=MultipartInitiateResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def post_files_multipart_initiate(
        body: MultipartInitiateRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> MultipartInitiateResponse:
        return await service.initiate_multipart(
            principal,
            filename=body.filename,
            content_type=body.content_type,
            size_bytes=body.size_bytes,
            part_size_bytes=body.part_size_bytes,
            folder_id=body.folder_id,
            idempotency_key=idempotency_key,
        )

    @router.get(
        "/files/shares/{token}",
        operation_id="get_files_shares_token",
        response_model=ShareDownloadResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "public", "x-module": "storage"},
    )
    async def get_files_shares_token(token: str) -> ShareDownloadResponse:
        return await service.resolve_public_share(token=token)

    # --- 2. Multipart completion & abort ---

    @router.post(
        "/files/{id}/multipart/complete",
        operation_id="post_files_id_multipart_complete",
        response_model=FileMetadata,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def post_files_id_multipart_complete(
        id: str,
        body: MultipartCompleteRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> FileMetadata:
        return await service.complete_multipart(
            principal,
            file_id=id,
            parts=body.parts,
            idempotency_key=idempotency_key,
        )

    @router.delete(
        "/files/{id}/multipart",
        operation_id="delete_files_id_multipart",
        response_model=Ok,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def delete_files_id_multipart(
        id: str,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Ok:
        return await service.abort_multipart(
            principal,
            file_id=id,
            idempotency_key=idempotency_key,
        )

    # --- 3. Versions, trash restore, and purge ---

    @router.get(
        "/files/{id}/versions",
        operation_id="get_files_id_versions",
        response_model=FileVersionPage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def get_files_id_versions(
        id: str,
        cursor: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> FileVersionPage:
        return await service.list_versions(
            principal,
            file_id=id,
            cursor=cursor,
            limit=limit,
        )

    @router.post(
        "/files/{id}/versions/{ver}/restore",
        operation_id="post_files_id_versions_ver_restore",
        response_model=FileMetadata,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def post_files_id_versions_ver_restore(
        id: str,
        ver: int,
        response: Response,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        # Optional so idempotency replay resolves BEFORE 428/412 If-Match validation (SC-12).
        if_match: str | None = Header(default=None, alias="If-Match"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> FileMetadata:
        meta, etag = await service.restore_version(
            principal,
            file_id=id,
            version_number=ver,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )
        response.headers["ETag"] = etag
        return meta

    @router.post(
        "/files/{id}/restore",
        operation_id="post_files_id_restore",
        response_model=FileMetadata,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def post_files_id_restore(
        id: str,
        response: Response,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        if_match: str | None = Header(default=None, alias="If-Match"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> FileMetadata:
        meta, etag = await service.restore_file(
            principal,
            file_id=id,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )
        response.headers["ETag"] = etag
        return meta

    @router.post(
        "/files/{id}/purge",
        operation_id="post_files_id_purge",
        response_model=FilePurgeResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def post_files_id_purge(
        id: str,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        if_match: str | None = Header(default=None, alias="If-Match"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> FilePurgeResponse:
        return await service.purge_file(
            principal,
            file_id=id,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    # --- 4. Shares CRUD ---

    @router.get(
        "/files/{id}/shares",
        operation_id="get_files_id_shares",
        response_model=SharePage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def get_files_id_shares(
        id: str,
        cursor: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> SharePage:
        return await service.list_shares(
            principal,
            file_id=id,
            cursor=cursor,
            limit=limit,
        )

    @router.post(
        "/files/{id}/shares",
        operation_id="post_files_id_shares",
        status_code=201,
        response_model=ShareCreateResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def post_files_id_shares(
        id: str,
        body: ShareCreateRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> ShareCreateResponse:
        return await service.create_share(
            principal,
            file_id=id,
            share_type=body.share_type,
            target_principal_id=body.target_principal_id,
            permission=body.permission,
            expires_at=body.expires_at,
            max_downloads=body.max_downloads,
            idempotency_key=idempotency_key,
        )

    @router.delete(
        "/files/{id}/shares/{share_id}",
        operation_id="delete_files_id_shares_share_id",
        response_model=Ok,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def delete_files_id_shares_share_id(
        id: str,
        share_id: str,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Ok:
        return await service.revoke_share(
            principal,
            file_id=id,
            share_id=share_id,
            idempotency_key=idempotency_key,
        )

    # --- 5. Derivatives / preview ---

    @router.get(
        "/files/{id}/preview",
        operation_id="get_files_id_preview",
        response_model=PreviewResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def get_files_id_preview(
        id: str,
        kind: DerivativeKind = Query(default="thumb_sm"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> PreviewResponse:
        return await service.get_preview(principal, file_id=id, kind=kind)

    return router


__all__ = ["build_storage_v41b_router"]
