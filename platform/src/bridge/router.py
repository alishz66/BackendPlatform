"""FastAPI router exposing all 6 exact OpenAPI v4.0.0 bridge operations."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header

from bridge.schemas import (
    AcceptConnectionRequest,
    BridgeInvokeRequest,
    CreateConnectionRequest,
    Grant,
    Result,
    Tool,
)
from bridge.service import BridgeService
from platform_access.policy import (
    AccessResolver,
    Principal,
    ServicePrincipal,
    require_permission,
    require_service_token,
)
from platform_core.schemas import Error, Ok

_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    "default": {"model": Error, "description": "Error"},
}


def _meta(access: str, operation_id: str) -> dict[str, str]:
    return {
        "x-access": access,
        "x-permission": operation_id,
        "x-module": "bridge",
    }


def build_bridge_router(
    service: BridgeService,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> APIRouter:
    """Build the FastAPI APIRouter for all 6 OpenAPI bridge operations."""
    router = APIRouter(prefix=prefix)

    @router.get(
        "/admin/connections",
        operation_id="get_admin_connections",
        tags=["bridge"],
        response_model=list[Grant],
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_meta("admin", "get_admin_connections"),
    )
    async def get_admin_connections(
        principal: Principal = Depends(
            require_permission("get_admin_connections", resolver=resolver)
        ),
    ) -> list[Grant]:
        return await service.list_connections(principal)

    @router.post(
        "/admin/connections",
        operation_id="post_admin_connections",
        tags=["bridge"],
        response_model=Grant,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_meta("admin", "post_admin_connections"),
    )
    async def post_admin_connections(
        body: CreateConnectionRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(
            require_permission("post_admin_connections", resolver=resolver)
        ),
    ) -> Grant:
        return await service.create_connection(
            principal,
            target=body.target,
            scopes=body.scopes,
            expires_at=body.expires_at,
            idempotency_key=idempotency_key,
        )

    @router.post(
        "/admin/connections/{id}/accept",
        operation_id="post_admin_connections_id_accept",
        tags=["bridge"],
        response_model=Grant,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_meta("admin", "post_admin_connections_id_accept"),
    )
    async def post_admin_connections_id_accept(
        id: str,
        body: AcceptConnectionRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(
            require_permission("post_admin_connections_id_accept", resolver=resolver)
        ),
    ) -> Grant:
        return await service.accept_connection(
            principal,
            connection_id=id,
            code=body.code,
            idempotency_key=idempotency_key,
        )

    @router.delete(
        "/admin/connections/{id}",
        operation_id="delete_admin_connections_id",
        tags=["bridge"],
        response_model=Ok,
        responses=_ERROR_RESPONSES,
        openapi_extra=_meta("admin", "delete_admin_connections_id"),
    )
    async def delete_admin_connections_id(
        id: str,
        principal: Principal = Depends(
            require_permission("delete_admin_connections_id", resolver=resolver)
        ),
    ) -> Ok:
        return await service.revoke_connection(principal, connection_id=id)

    @router.get(
        "/bridge/tools",
        operation_id="get_bridge_tools",
        tags=["bridge"],
        response_model=list[Tool],
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_meta("service", "get_bridge_tools"),
    )
    async def get_bridge_tools(
        service_principal: ServicePrincipal = Depends(
            require_service_token("get_bridge_tools", resolver=resolver)
        ),
    ) -> list[Tool]:
        return await service.list_tools(service_principal)

    @router.post(
        "/bridge/invoke",
        operation_id="post_bridge_invoke",
        tags=["bridge"],
        response_model=Result,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_meta("service", "post_bridge_invoke"),
    )
    async def post_bridge_invoke(
        body: BridgeInvokeRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        service_principal: ServicePrincipal = Depends(
            require_service_token("post_bridge_invoke", resolver=resolver)
        ),
    ) -> Result:
        return await service.invoke_tool(
            service_principal,
            grant_id=body.grant_id,
            tool_name=body.tool,
            arguments_json=body.arguments_json,
            idempotency_key=idempotency_key,
        )

    return router


__all__ = ["build_bridge_router"]
