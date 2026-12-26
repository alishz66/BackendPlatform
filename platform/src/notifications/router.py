"""FastAPI router exposing the exact OpenAPI v4.0.0 notifications operation."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header

from notifications.schemas import InternalNotificationRequest, Notice
from notifications.service import NotificationService
from platform_access.policy import AccessResolver, ServicePrincipal, require_service_token
from platform_core.schemas import Error

_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    "default": {"model": Error, "description": "Error"},
}


def build_notifications_router(
    service: NotificationService,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> APIRouter:
    """Build the FastAPI APIRouter for POST /internal/notifications."""
    router = APIRouter(prefix=prefix, tags=["notifications"])

    @router.post(
        "/internal/notifications",
        operation_id="post_internal_notifications",
        response_model=Notice,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={
            "security": [{"service": []}],
            "x-access": "service",
            "x-permission": "post_internal_notifications",
            "x-module": "notifications",
        },
    )
    async def post_internal_notifications(
        body: InternalNotificationRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: ServicePrincipal = Depends(
            require_service_token("post_internal_notifications", resolver=resolver)
        ),
    ) -> Notice:
        return await service.send_internal_notification(
            principal,
            recipient_id=body.recipient_id,
            template_id=body.template_id,
            channel=body.channel,
            idempotency_key=idempotency_key,
        )

    return router


__all__ = ["build_notifications_router"]
