"""FastAPI router exposing all 13 exact OpenAPI v4.0.0 core admin operations."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query, Response

from administration.schemas import (
    AdminUser,
    AuditPage,
    NoticePage,
    Role,
    RoleUpsertRequest,
    Setting,
    SettingUpdateRequest,
    Stats,
    UserPage,
    UserRolesRequest,
    UserStatusRequest,
)
from administration.service import AdminService
from platform_access.policy import AccessResolver, Principal, require_permission
from platform_core.schemas import Error, Ok

_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    "default": {"model": Error, "description": "Error"},
}


def _op_meta(operation_id: str) -> dict[str, str]:
    return {
        "x-access": "admin",
        "x-permission": operation_id,
        "x-module": "core",
    }


def build_admin_router(
    service: AdminService,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> APIRouter:
    """Build the FastAPI APIRouter for all 13 OpenAPI core admin operations."""
    router = APIRouter(prefix=prefix, tags=["panel"])

    @router.get(
        "/admin/dashboard",
        operation_id="get_admin_dashboard",
        response_model=Stats,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("get_admin_dashboard"),
    )
    async def get_admin_dashboard(
        _principal: Principal = Depends(
            require_permission("get_admin_dashboard", resolver=resolver)
        ),
    ) -> Stats:
        return await service.get_dashboard()

    @router.get(
        "/admin/users",
        operation_id="get_admin_users",
        response_model=UserPage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("get_admin_users"),
    )
    async def get_admin_users(
        search: str | None = Query(default=None),
        status: str | None = Query(default=None),
        cursor: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        _principal: Principal = Depends(
            require_permission("get_admin_users", resolver=resolver)
        ),
    ) -> UserPage:
        return await service.list_users(search=search, status=status, cursor=cursor, limit=limit)

    @router.get(
        "/admin/users/{id}",
        operation_id="get_admin_users_id",
        response_model=AdminUser,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("get_admin_users_id"),
    )
    async def get_admin_users_id(
        id: str,
        _principal: Principal = Depends(
            require_permission("get_admin_users_id", resolver=resolver)
        ),
    ) -> AdminUser:
        return await service.get_user(id)

    @router.post(
        "/admin/users/{id}/status",
        operation_id="post_admin_users_id_status",
        response_model=AdminUser,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("post_admin_users_id_status"),
    )
    async def post_admin_users_id_status(
        id: str,
        body: UserStatusRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(
            require_permission("post_admin_users_id_status", resolver=resolver)
        ),
    ) -> AdminUser:
        return await service.update_user_status(
            principal,
            user_id=id,
            status=body.status,
            reason=body.reason,
            idempotency_key=idempotency_key,
        )

    @router.post(
        "/admin/users/{id}/roles",
        operation_id="post_admin_users_id_roles",
        response_model=AdminUser,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("post_admin_users_id_roles"),
    )
    async def post_admin_users_id_roles(
        id: str,
        body: UserRolesRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(
            require_permission("post_admin_users_id_roles", resolver=resolver)
        ),
    ) -> AdminUser:
        return await service.update_user_roles(
            principal,
            user_id=id,
            role_ids=body.role_ids,
            code=body.code,
            idempotency_key=idempotency_key,
        )

    @router.post(
        "/admin/users/{id}/revoke",
        operation_id="post_admin_users_id_revoke",
        response_model=Ok,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("post_admin_users_id_revoke"),
    )
    async def post_admin_users_id_revoke(
        id: str,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(
            require_permission("post_admin_users_id_revoke", resolver=resolver)
        ),
    ) -> Ok:
        return await service.revoke_user_sessions(
            principal,
            user_id=id,
            idempotency_key=idempotency_key,
        )

    @router.get(
        "/admin/roles",
        operation_id="get_admin_roles",
        response_model=list[Role],
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("get_admin_roles"),
    )
    async def get_admin_roles(
        response: Response,
        _principal: Principal = Depends(
            require_permission("get_admin_roles", resolver=resolver)
        ),
    ) -> list[Role]:
        roles, etag = await service.list_roles()
        response.headers["ETag"] = etag
        return roles

    @router.post(
        "/admin/roles",
        operation_id="post_admin_roles",
        status_code=201,
        response_model=Role,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("post_admin_roles"),
    )
    async def post_admin_roles(
        body: RoleUpsertRequest,
        response: Response,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(
            require_permission("post_admin_roles", resolver=resolver)
        ),
    ) -> Role:
        role, etag = await service.create_role(
            principal,
            name=body.name,
            permissions=body.permissions,
            idempotency_key=idempotency_key,
        )
        response.headers["ETag"] = etag
        return role

    @router.put(
        "/admin/roles/{id}",
        operation_id="put_admin_roles_id",
        response_model=Role,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("put_admin_roles_id"),
    )
    async def put_admin_roles_id(
        id: str,
        body: RoleUpsertRequest,
        response: Response,
        principal: Principal = Depends(
            require_permission("put_admin_roles_id", resolver=resolver)
        ),
    ) -> Role:
        role, etag = await service.update_role(
            principal,
            role_id=id,
            name=body.name,
            permissions=body.permissions,
        )
        response.headers["ETag"] = etag
        return role

    @router.get(
        "/admin/settings",
        operation_id="get_admin_settings",
        response_model=list[Setting],
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("get_admin_settings"),
    )
    async def get_admin_settings(
        response: Response,
        _principal: Principal = Depends(
            require_permission("get_admin_settings", resolver=resolver)
        ),
    ) -> list[Setting]:
        settings, etag = await service.list_settings()
        response.headers["ETag"] = etag
        return settings

    @router.post(
        "/admin/settings/{key}",
        operation_id="post_admin_settings_key",
        response_model=Setting,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("post_admin_settings_key"),
    )
    async def post_admin_settings_key(
        key: str,
        body: SettingUpdateRequest,
        response: Response,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        # Optional here so idempotency replay resolves BEFORE 428/412 If-Match validation (SC-12).
        if_match: str | None = Header(default=None, alias="If-Match"),
        principal: Principal = Depends(
            require_permission("post_admin_settings_key", resolver=resolver)
        ),
    ) -> Setting:
        setting, etag = await service.update_setting(
            principal,
            key=key,
            value=body.value,
            code=body.code,
            idempotency_key=idempotency_key,
            if_match=if_match,
        )
        response.headers["ETag"] = etag
        return setting

    @router.get(
        "/admin/audit",
        operation_id="get_admin_audit",
        response_model=AuditPage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("get_admin_audit"),
    )
    async def get_admin_audit(
        search: str | None = Query(default=None),
        status: str | None = Query(default=None),
        cursor: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        _principal: Principal = Depends(
            require_permission("get_admin_audit", resolver=resolver)
        ),
    ) -> AuditPage:
        return await service.list_audit(search=search, status=status, cursor=cursor, limit=limit)

    @router.get(
        "/admin/notifications",
        operation_id="get_admin_notifications",
        response_model=NoticePage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_op_meta("get_admin_notifications"),
    )
    async def get_admin_notifications(
        search: str | None = Query(default=None),
        status: str | None = Query(default=None),
        cursor: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        _principal: Principal = Depends(
            require_permission("get_admin_notifications", resolver=resolver)
        ),
    ) -> NoticePage:
        return await service.list_notifications(
            search=search, status=status, cursor=cursor, limit=limit
        )

    return router
