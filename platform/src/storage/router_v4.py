"""FastAPI router exposing the 4 strict OpenAPI v4.0.0 storage operations."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header

from platform_access.policy import AccessResolver, Principal, require_user
from platform_core.schemas import Error, Ok
from storage.schemas_v4 import File, Upload, UploadRequest
from storage.service_v4 import StorageServiceV4

_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    "default": {"model": Error, "description": "Error"},
}


def build_storage_v4_router(
    service: StorageServiceV4,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> APIRouter:
    """Build the FastAPI APIRouter for the 4 strict V4.0 storage endpoints."""
    router = APIRouter(prefix=prefix, tags=["storage"])

    @router.post(
        "/files/upload-url",
        operation_id="post_files_upload_url",
        response_model=Upload,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def post_files_upload_url(
        body: UploadRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Upload:
        return await service.create_upload_url(
            principal,
            filename=body.filename,
            content_type=body.content_type,
            size=body.size,
            idempotency_key=idempotency_key,
        )

    @router.post(
        "/files/{id}/confirm",
        operation_id="post_files_id_confirm",
        response_model=File,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def post_files_id_confirm(
        id: str,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> File:
        return await service.confirm_upload(
            principal,
            file_id=id,
            idempotency_key=idempotency_key,
        )

    @router.get(
        "/files/{id}",
        operation_id="get_files_id",
        response_model=File,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def get_files_id(
        id: str,
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> File:
        return await service.get_file(principal, file_id=id)

    @router.delete(
        "/files/{id}",
        operation_id="delete_files_id",
        response_model=Ok,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "storage"},
    )
    async def delete_files_id(
        id: str,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Ok:
        # Strictly soft-delete ONLY per D-14; zero ?permanent=true parameter allowed.
        return await service.delete_file(
            principal,
            file_id=id,
            idempotency_key=idempotency_key,
        )

    return router
