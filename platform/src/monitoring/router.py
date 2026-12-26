"""FastAPI router exposing all 5 exact OpenAPI v4.0.0 ops operations."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query

from monitoring.schemas import Flag, FlagUpdateRequest, JobPage, Metric, Ops
from monitoring.service import MonitoringService
from platform_access.policy import AccessResolver, Principal, require_permission
from platform_core.schemas import Error

_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    "default": {"model": Error, "description": "Error"},
}


def _op_meta(operation_id: str) -> dict[str, str]:
    return {
        "x-access": "admin",
        "x-permission": operation_id,
        "x-module": "ops",
    }


def build_monitoring_router(
    service: MonitoringService,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> APIRouter:
    """Build the FastAPI APIRouter for all 5 OpenAPI ops operations."""
    router = APIRouter(prefix=prefix, tags=["ops"])

    @router.get(
        "/admin/ops/health",
        operation_id="get_admin_ops_health",
        response_model=Ops,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("get_admin_ops_health"),
    )
    async def get_admin_ops_health(
        _principal: Principal = Depends(
            require_permission("get_admin_ops_health", resolver=resolver)
        ),
    ) -> Ops:
        return await service.get_ops_health()

    @router.get(
        "/admin/ops/metrics",
        operation_id="get_admin_ops_metrics",
        response_model=list[Metric],
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("get_admin_ops_metrics"),
    )
    async def get_admin_ops_metrics(
        _principal: Principal = Depends(
            require_permission("get_admin_ops_metrics", resolver=resolver)
        ),
    ) -> list[Metric]:
        return await service.get_ops_metrics()

    @router.get(
        "/admin/jobs",
        operation_id="get_admin_jobs",
        response_model=JobPage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("get_admin_jobs"),
    )
    async def get_admin_jobs(
        cursor: str | None = Query(default=None),
        # Accept OpenAPI maximum 999 and clamp to MAX_PAGE_LIMIT=100 in service (D-04).
        limit: int | None = Query(default=None, ge=1, le=999),
        _principal: Principal = Depends(
            require_permission("get_admin_jobs", resolver=resolver)
        ),
    ) -> JobPage:
        return await service.list_jobs(cursor=cursor, limit=limit)

    @router.get(
        "/admin/flags",
        operation_id="get_admin_flags",
        response_model=list[Flag],
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("get_admin_flags"),
    )
    async def get_admin_flags(
        _principal: Principal = Depends(
            require_permission("get_admin_flags", resolver=resolver)
        ),
    ) -> list[Flag]:
        return await service.list_flags()

    @router.put(
        "/admin/flags/{key}",
        operation_id="put_admin_flags_key",
        response_model=Flag,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("put_admin_flags_key"),
    )
    async def put_admin_flags_key(
        key: str,
        body: FlagUpdateRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(
            require_permission("put_admin_flags_key", resolver=resolver)
        ),
    ) -> Flag:
        return await service.update_flag(
            principal,
            key=key,
            enabled=body.enabled,
            version=body.version,
            idempotency_key=idempotency_key,
        )

    return router
