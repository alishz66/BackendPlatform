"""FastAPI router exposing V4.1a additive storage, folder, admin, and internal routes.

Mount this router BEFORE ``build_storage_v4_router`` so static segments
(``/files/quota``, ``/files/folders``, ``/files/local-upload/{token}``) match before
``GET /files/{id}``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from platform_access.policy import (
    AccessResolver,
    Principal,
    ServicePrincipal,
    require_permission,
    require_service_token,
    require_user,
)
from platform_core.context import get_request_id
from platform_core.errors import AppError, ForbiddenError
from platform_core.schemas import Error, Ok
from platform_storage.local_adapter import LocalFilesystemAdapter
from storage.schemas_v41a import (
    AdminQuotaItem,
    AdminQuotaPage,
    AdminQuotaUpdateRequest,
    Disposition,
    DownloadUrlRequest,
    DownloadUrlResponse,
    FileMetadata,
    FileMetadataPage,
    FilePatchRequest,
    FolderCreateRequest,
    FolderPage,
    FolderPatchRequest,
    FolderResponse,
    InternalDownloadUrlRequest,
    InternalFileMetadata,
    InternalFromArtifactRequest,
    LocalUploadResponse,
    QuarantineDecisionRequest,
    QuarantineDecisionResponse,
    QuotaResponse,
    QuotaScopeType,
    StorageUsageResponse,
)
from storage.service_v41a import StorageServiceV41a, parse_single_byte_range

_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    "default": {"model": Error, "description": "Error"},
}


def _require_service_scope(
    operation_id: str,
    *,
    scope: str,
    resolver: AccessResolver | None,
) -> Callable[[Request], Awaitable[ServicePrincipal]]:
    """Enforce both OpenAPI ``x-permission == operation_id`` and explicit scope check."""
    base_dep = require_service_token(operation_id, resolver=resolver)

    async def _dep(request: Request) -> ServicePrincipal:
        service_principal = await base_dep(request)
        if not service_principal.has_permission(scope):
            raise ForbiddenError(
                f"Service token lacks required scope '{scope}'.",
                code="FORBIDDEN",
            )
        return service_principal

    return _dep


def build_storage_v41a_router(
    service: StorageServiceV41a,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> APIRouter:
    """Build the FastAPI APIRouter for V4.1a storage, admin, and internal operations."""
    router = APIRouter(prefix=prefix, tags=["storage"])

    # --- 1. Public HMAC-signed local upload (zero cookie / Bearer required) ---

    @router.post(
        "/files/local-upload/{token}",
        operation_id="post_files_local_upload_token",
        response_model=LocalUploadResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "public", "x-module": "storage"},
    )
    async def post_files_local_upload_token(
        token: str,
        request: Request,
        response: Response,
        content_length: str | None = Header(default=None, alias="Content-Length"),
        part_number: int | None = Query(default=None, alias="partNumber", ge=1),
        upload_id: str | None = Query(default=None, alias="uploadId"),
    ) -> LocalUploadResponse:
        result = await service.handle_local_upload(
            token=token,
            content_length=content_length,
            stream=request.stream(),
            part_number=part_number,
            upload_id=upload_id,
        )
        if part_number is not None and upload_id is not None:
            response.headers["ETag"] = f'"{result.sha256}"'
        return result

    @router.put(
        "/files/local-upload/{token}",
        operation_id="put_files_local_upload_token",
        response_model=LocalUploadResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "public", "x-module": "storage"},
    )
    async def put_files_local_upload_token(
        token: str,
        request: Request,
        response: Response,
        content_length: str | None = Header(default=None, alias="Content-Length"),
        part_number: int | None = Query(default=None, alias="partNumber", ge=1),
        upload_id: str | None = Query(default=None, alias="uploadId"),
    ) -> LocalUploadResponse:
        result = await service.handle_local_upload(
            token=token,
            content_length=content_length,
            stream=request.stream(),
            part_number=part_number,
            upload_id=upload_id,
        )
        if part_number is not None and upload_id is not None:
            response.headers["ETag"] = f'"{result.sha256}"'
        return result

    # --- 2. Folders CRUD & quota (static routes before /files/{id}) ---

    @router.get(
        "/files/folders",
        operation_id="get_files_folders",
        response_model=FolderPage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def get_files_folders(
        parent_id: str | None = Query(default=None),
        cursor: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> FolderPage:
        return await service.list_folders(
            principal,
            parent_id=parent_id,
            cursor=cursor,
            limit=limit,
        )

    @router.post(
        "/files/folders",
        operation_id="post_files_folders",
        status_code=201,
        response_model=FolderResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def post_files_folders(
        body: FolderCreateRequest,
        response: Response,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> FolderResponse:
        folder, etag = await service.create_folder(
            principal,
            name=body.name,
            parent_id=body.parent_id,
            idempotency_key=idempotency_key,
        )
        response.headers["ETag"] = etag
        return folder

    @router.patch(
        "/files/folders/{id}",
        operation_id="patch_files_folders_id",
        response_model=FolderResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def patch_files_folders_id(
        id: str,
        body: FolderPatchRequest,
        response: Response,
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> FolderResponse:
        folder, etag = await service.patch_folder(
            principal,
            folder_id=id,
            name=body.name,
            parent_id=body.parent_id,
            parent_id_set="parent_id" in body.model_fields_set,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )
        response.headers["ETag"] = etag
        return folder

    @router.delete(
        "/files/folders/{id}",
        operation_id="delete_files_folders_id",
        response_model=Ok,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def delete_files_folders_id(
        id: str,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Ok:
        return await service.delete_folder(
            principal,
            folder_id=id,
            idempotency_key=idempotency_key,
        )

    @router.get(
        "/files/quota",
        operation_id="get_files_quota",
        response_model=QuotaResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def get_files_quota(
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> QuotaResponse:
        return await service.get_user_quota(principal)


    # --- 3. User file listing, async confirm (HITL A3), metadata, patch, download, content ---

    @router.get(
        "/files",
        operation_id="get_files",
        response_model=FileMetadataPage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def get_files(
        folder_id: str | None = Query(default=None),
        q: str | None = Query(default=None),
        mime_prefix: str | None = Query(default=None),
        scan_state: str | None = Query(default=None),
        trashed: bool = Query(default=False),
        cursor: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> FileMetadataPage:
        return await service.list_files(
            principal,
            folder_id=folder_id,
            q=q,
            mime_prefix=mime_prefix,
            scan_state=scan_state,
            trashed=trashed,
            cursor=cursor,
            limit=limit,
        )

    @router.post(
        "/files/{id}/confirm-async",
        operation_id="post_files_id_confirm_async",
        status_code=202,
        response_model=FileMetadata,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def post_files_id_confirm_async(
        id: str,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> FileMetadata:
        return await service.confirm_async(
            principal,
            file_id=id,
            idempotency_key=idempotency_key,
        )

    @router.get(
        "/files/{id}/metadata",
        operation_id="get_files_id_metadata",
        response_model=FileMetadata,
        response_model_exclude_none=True,
        responses={304: {"description": "Not Modified"}, **_ERROR_RESPONSES},
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def get_files_id_metadata(
        id: str,
        response: Response,
        if_none_match: str | None = Header(default=None, alias="If-None-Match"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> FileMetadata | Response:
        meta, etag = await service.get_file_metadata(
            principal,
            file_id=id,
            if_none_match=if_none_match,
        )
        if meta is None:
            return Response(status_code=304, headers={"ETag": etag})
        response.headers["ETag"] = etag
        return meta

    @router.patch(
        "/files/{id}",
        operation_id="patch_files_id",
        response_model=FileMetadata,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def patch_files_id(
        id: str,
        body: FilePatchRequest,
        response: Response,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        # Optional here so idempotency replay resolves BEFORE 428/412 If-Match validation (SC-12).
        if_match: str | None = Header(default=None, alias="If-Match"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> FileMetadata:
        meta, etag = await service.patch_file(
            principal,
            file_id=id,
            filename=body.filename,
            folder_id=body.folder_id,
            folder_id_set="folder_id" in body.model_fields_set,
            visibility=body.visibility,
            metadata_json=body.metadata_json,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )
        response.headers["ETag"] = etag
        return meta

    @router.post(
        "/files/{id}/download-url",
        operation_id="post_files_id_download_url",
        response_model=DownloadUrlResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def post_files_id_download_url(
        id: str,
        body: DownloadUrlRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> DownloadUrlResponse:
        return await service.create_download_url(
            principal,
            file_id=id,
            disposition=body.disposition,
            version=body.version,
            idempotency_key=idempotency_key,
        )

    @router.get(
        "/files/{id}/content",
        operation_id="get_files_id_content",
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def get_files_id_content(
        id: str,
        disposition: Disposition = Query(default="attachment"),
        version: int | None = Query(default=None, ge=1),
        range_header: str | None = Header(default=None, alias="Range"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Response:
        target, total_size, headers = await service.prepare_content_download(
            principal,
            file_id=id,
            disposition=disposition,
            version=version,
        )
        if service.enable_x_accel_redirect and isinstance(service.adapter, LocalFilesystemAdapter):
            accel_headers = service.adapter.build_accel_redirect_headers(
                target.object_key,
                filename=target.filename,
                content_type=target.content_type,
                disposition=target.disposition,
            )
            accel_headers["Accept-Ranges"] = "bytes"
            accel_headers["ETag"] = headers["ETag"]
            return Response(status_code=200, headers=accel_headers)

        if range_header is not None and range_header.strip():
            try:
                start, end = parse_single_byte_range(range_header, total_size)
            except AppError as exc:
                err_payload = Error(
                    code=exc.code,
                    message=exc.message,
                    request_id=get_request_id(),
                ).model_dump(exclude_none=True)
                err_headers = {
                    **headers,
                    "Content-Range": f"bytes */{total_size}",
                }
                return JSONResponse(status_code=416, content=err_payload, headers=err_headers)
            headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"
            headers["Content-Length"] = str(end - start + 1)
            return StreamingResponse(
                service.adapter.open_stream(target.object_key, start=start, end=end),
                status_code=206,
                media_type=target.content_type,
                headers=headers,
            )

        headers["Content-Length"] = str(total_size)
        return StreamingResponse(
            service.adapter.open_stream(target.object_key),
            status_code=200,
            media_type=target.content_type,
            headers=headers,
        )

    # --- 4. Admin storage & quarantine routes ---

    @router.get(
        "/admin/files/quarantine",
        operation_id="get_admin_files_quarantine",
        response_model=FileMetadataPage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={
            "x-access": "admin",
            "x-permission": "get_admin_files_quarantine",
            "x-module": "storage",
        },
    )
    async def get_admin_files_quarantine(
        scan_state: Literal["quarantined", "scan_failed"] | None = Query(default=None),
        cursor: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        _principal: Principal = Depends(
            require_permission("get_admin_files_quarantine", resolver=resolver)
        ),
    ) -> FileMetadataPage:
        return await service.admin_list_quarantine(
            scan_state=scan_state,
            cursor=cursor,
            limit=limit,
        )

    @router.get(
        "/admin/files",
        operation_id="get_admin_files",
        response_model=FileMetadataPage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={
            "x-access": "admin",
            "x-permission": "get_admin_files",
            "x-module": "storage",
        },
    )
    async def get_admin_files(
        owner_id: str | None = Query(default=None),
        scan_state: str | None = Query(default=None),
        q: str | None = Query(default=None),
        trashed: bool | None = Query(default=None),
        cursor: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        _principal: Principal = Depends(require_permission("get_admin_files", resolver=resolver)),
    ) -> FileMetadataPage:
        return await service.admin_list_files(
            owner_id=owner_id,
            scan_state=scan_state,
            q=q,
            trashed=trashed,
            cursor=cursor,
            limit=limit,
        )

    @router.post(
        "/admin/files/{id}/quarantine/decision",
        operation_id="post_admin_files_id_quarantine_decision",
        response_model=QuarantineDecisionResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={
            "x-access": "admin",
            "x-permission": "post_admin_files_id_quarantine_decision",
            "x-module": "storage",
        },
    )
    async def post_admin_files_id_quarantine_decision(
        id: str,
        body: QuarantineDecisionRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(
            require_permission("post_admin_files_id_quarantine_decision", resolver=resolver)
        ),
    ) -> QuarantineDecisionResponse:
        return await service.admin_quarantine_decision(
            principal,
            file_id=id,
            decision=body.decision,
            reason=body.reason,
            code=body.code,
            idempotency_key=idempotency_key,
        )

    @router.get(
        "/admin/storage/quotas",
        operation_id="get_admin_storage_quotas",
        response_model=AdminQuotaPage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={
            "x-access": "admin",
            "x-permission": "get_admin_storage_quotas",
            "x-module": "storage",
        },
    )
    async def get_admin_storage_quotas(
        response: Response,
        scope_type: QuotaScopeType | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        _principal: Principal = Depends(
            require_permission("get_admin_storage_quotas", resolver=resolver)
        ),
    ) -> AdminQuotaPage:
        page, etag = await service.admin_list_quotas(scope_type=scope_type, limit=limit)
        response.headers["ETag"] = etag
        return page

    @router.put(
        "/admin/storage/quotas/{scope_id}",
        operation_id="put_admin_storage_quotas_scope_id",
        response_model=AdminQuotaItem,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={
            "x-access": "admin",
            "x-permission": "put_admin_storage_quotas_scope_id",
            "x-module": "storage",
        },
    )
    async def put_admin_storage_quotas_scope_id(
        scope_id: str,
        body: AdminQuotaUpdateRequest,
        response: Response,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        # Optional here so idempotency replay resolves BEFORE 428/412 If-Match validation (SC-12).
        if_match: str | None = Header(default=None, alias="If-Match"),
        principal: Principal = Depends(
            require_permission("put_admin_storage_quotas_scope_id", resolver=resolver)
        ),
    ) -> AdminQuotaItem:
        item, etag = await service.admin_update_quota(
            principal,
            scope_type=body.scope_type,
            scope_id=scope_id,
            soft_limit_bytes=body.soft_limit_bytes,
            hard_limit_bytes=body.hard_limit_bytes,
            max_file_count=body.max_file_count,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )
        response.headers["ETag"] = etag
        return item

    @router.get(
        "/admin/storage/usage",
        operation_id="get_admin_storage_usage",
        response_model=StorageUsageResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={
            "x-access": "admin",
            "x-permission": "get_admin_storage_usage",
            "x-module": "storage",
        },
    )
    async def get_admin_storage_usage(
        _principal: Principal = Depends(
            require_permission("get_admin_storage_usage", resolver=resolver)
        ),
    ) -> StorageUsageResponse:
        return await service.admin_storage_usage()

    # --- 5. Internal service-to-service routes ---

    @router.post(
        "/internal/files/from-artifact",
        operation_id="post_internal_files_from_artifact",
        status_code=201,
        response_model=FileMetadata,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={
            "x-access": "service",
            "x-permission": "post_internal_files_from_artifact",
            "x-scope": "files:write",
            "x-module": "storage",
        },
    )
    async def post_internal_files_from_artifact(
        body: InternalFromArtifactRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        service_principal: ServicePrincipal = Depends(
            _require_service_scope(
                "post_internal_files_from_artifact",
                scope="files:write",
                resolver=resolver,
            )
        ),
    ) -> FileMetadata:
        return await service.internal_create_from_artifact(
            service_principal,
            owner_id=body.owner_id,
            filename=body.filename,
            content_type=body.content_type,
            content_base64=body.content_base64,
            folder_id=body.folder_id,
            namespace=body.namespace,
            visibility=body.visibility,
            metadata_json=body.metadata_json,
            idempotency_key=idempotency_key,
        )

    @router.post(
        "/internal/files/{id}/download-url",
        operation_id="post_internal_files_id_download_url",
        response_model=DownloadUrlResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={
            "x-access": "service",
            "x-permission": "post_internal_files_id_download_url",
            "x-scope": "files:read",
            "x-module": "storage",
        },
    )
    async def post_internal_files_id_download_url(
        id: str,
        body: InternalDownloadUrlRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        service_principal: ServicePrincipal = Depends(
            _require_service_scope(
                "post_internal_files_id_download_url",
                scope="files:read",
                resolver=resolver,
            )
        ),
    ) -> DownloadUrlResponse:
        return await service.internal_create_download_url(
            service_principal,
            file_id=id,
            disposition=body.disposition,
            version=body.version,
            idempotency_key=idempotency_key,
        )

    @router.get(
        "/internal/files/{id}/metadata",
        operation_id="get_internal_files_id_metadata",
        response_model=InternalFileMetadata,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={
            "x-access": "service",
            "x-permission": "get_internal_files_id_metadata",
            "x-scope": "files:read",
            "x-module": "storage",
        },
    )
    async def get_internal_files_id_metadata(
        id: str,
        _service_principal: ServicePrincipal = Depends(
            _require_service_scope(
                "get_internal_files_id_metadata",
                scope="files:read",
                resolver=resolver,
            )
        ),
    ) -> InternalFileMetadata:
        return await service.internal_get_metadata(file_id=id)

    return router
