"""FastAPI router exposing all 11 exact OpenAPI v4.0.0 billing operations."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import RedirectResponse

from billing.schemas import (
    Intent,
    IntentCreateRequest,
    Payment,
    PaymentCreateRequest,
    PaymentPage,
    Provider,
    ProviderId,
    Refund,
    RefundCreateRequest,
    RefundDecisionRequest,
    RefundPage,
)
from billing.service import BillingService
from platform_access.policy import (
    AccessResolver,
    Principal,
    ServicePrincipal,
    require_permission,
    require_service_token,
    require_user,
)
from platform_core.schemas import Error

_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    "default": {"model": Error, "description": "Error"},
}


def _admin_meta(operation_id: str) -> dict[str, str]:
    return {
        "x-access": "admin",
        "x-permission": operation_id,
        "x-module": "billing",
    }


def build_billing_router(
    service: BillingService,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> APIRouter:
    """Build the FastAPI APIRouter for all 11 OpenAPI billing operations."""
    router = APIRouter(prefix=prefix)

    @router.get(
        "/payments/providers",
        operation_id="get_payments_providers",
        tags=["core"],
        response_model=list[Provider],
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "public", "x-module": "billing"},
    )
    async def get_payments_providers() -> list[Provider]:
        return await service.list_providers()

    @router.get(
        "/payments/callback/{provider}",
        operation_id="get_payments_callback_provider",
        tags=["core"],
        status_code=303,
        responses={
            303: {
                "description": "Success",
                "headers": {
                    "Location": {
                        "schema": {"type": "string"},
                        "required": True,
                    }
                },
            },
            **_ERROR_RESPONSES,
        },
        openapi_extra={"x-access": "public", "x-module": "billing"},
    )
    async def get_payments_callback_provider(
        provider: ProviderId,
        Authority: str | None = Query(default=None),
        Status: str | None = Query(default=None),
        trans_id: str | None = Query(default=None),
        order_id: str | None = Query(default=None),
        amount: str | None = Query(default=None),
        trackId: str | None = Query(default=None),
        success: str | None = Query(default=None),
        status: str | None = Query(default=None),
        orderId: str | None = Query(default=None),
    ) -> RedirectResponse:
        location = await service.handle_callback(
            provider=provider,
            authority=Authority,
            status_param=Status,
            trans_id=trans_id,
            order_id=order_id,
            amount=amount,
            track_id=trackId,
            success=success,
            lower_status=status,
            order_id_camel=orderId,
        )
        return RedirectResponse(url=location, status_code=303)

    @router.post(
        "/internal/intents",
        operation_id="post_internal_intents",
        tags=["billing"],
        response_model=Intent,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={
            "x-access": "service",
            "x-permission": "post_internal_intents",
            "x-module": "billing",
        },
    )
    async def post_internal_intents(
        body: IntentCreateRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        service_principal: ServicePrincipal = Depends(
            require_service_token("post_internal_intents", resolver=resolver)
        ),
    ) -> Intent:
        return await service.create_intent(
            service_principal,
            subject=body.subject,
            reference=body.reference,
            amount=body.amount,
            idempotency_key=idempotency_key,
        )

    @router.post(
        "/intents/{id}/payments",
        operation_id="post_intents_id_payments",
        tags=["billing"],
        response_model=Payment,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "billing"},
    )
    async def post_intents_id_payments(
        id: str,
        body: PaymentCreateRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Payment:
        return await service.initiate_payment(
            principal,
            intent_id=id,
            provider=body.provider,
            idempotency_key=idempotency_key,
        )

    @router.get(
        "/intents/{id}/status",
        operation_id="get_intents_id_status",
        tags=["billing"],
        response_model=Payment,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "billing"},
    )
    async def get_intents_id_status(
        id: str,
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Payment:
        return await service.get_intent_status(principal, intent_id=id)

    @router.get(
        "/admin/payments",
        operation_id="get_admin_payments",
        tags=["panel"],
        response_model=PaymentPage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_admin_meta("get_admin_payments"),
    )
    async def get_admin_payments(
        search: str | None = Query(default=None),
        status: str | None = Query(default=None),
        cursor: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        _principal: Principal = Depends(
            require_permission("get_admin_payments", resolver=resolver)
        ),
    ) -> PaymentPage:
        return await service.list_payments(
            search=search, status=status, cursor=cursor, limit=limit
        )

    @router.get(
        "/admin/payments/{id}",
        operation_id="get_admin_payments_id",
        tags=["panel"],
        response_model=Payment,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_admin_meta("get_admin_payments_id"),
    )
    async def get_admin_payments_id(
        id: str,
        _principal: Principal = Depends(
            require_permission("get_admin_payments_id", resolver=resolver)
        ),
    ) -> Payment:
        return await service.get_payment(id)

    @router.post(
        "/admin/payments/{id}/reconcile",
        operation_id="post_admin_payments_id_reconcile",
        tags=["panel"],
        response_model=Payment,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_admin_meta("post_admin_payments_id_reconcile"),
    )
    async def post_admin_payments_id_reconcile(
        id: str,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(
            require_permission("post_admin_payments_id_reconcile", resolver=resolver)
        ),
    ) -> Payment:
        return await service.reconcile_payment(
            principal,
            payment_id=id,
            idempotency_key=idempotency_key,
        )

    @router.post(
        "/admin/payments/{id}/refunds",
        operation_id="post_admin_payments_id_refunds",
        tags=["panel"],
        response_model=Refund,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_admin_meta("post_admin_payments_id_refunds"),
    )
    async def post_admin_payments_id_refunds(
        id: str,
        body: RefundCreateRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(
            require_permission("post_admin_payments_id_refunds", resolver=resolver)
        ),
    ) -> Refund:
        return await service.request_refund(
            principal,
            payment_id=id,
            amount=body.amount,
            reason=body.reason,
            code=body.code,
            idempotency_key=idempotency_key,
        )

    @router.get(
        "/admin/refunds",
        operation_id="get_admin_refunds",
        tags=["panel"],
        response_model=RefundPage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_admin_meta("get_admin_refunds"),
    )
    async def get_admin_refunds(
        search: str | None = Query(default=None),
        status: str | None = Query(default=None),
        cursor: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        _principal: Principal = Depends(
            require_permission("get_admin_refunds", resolver=resolver)
        ),
    ) -> RefundPage:
        return await service.list_refunds(
            search=search, status=status, cursor=cursor, limit=limit
        )

    @router.post(
        "/admin/refunds/{id}/decision",
        operation_id="post_admin_refunds_id_decision",
        tags=["panel"],
        response_model=Refund,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_admin_meta("post_admin_refunds_id_decision"),
    )
    async def post_admin_refunds_id_decision(
        id: str,
        body: RefundDecisionRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(
            require_permission("post_admin_refunds_id_decision", resolver=resolver)
        ),
    ) -> Refund:
        return await service.decide_refund(
            principal,
            refund_id=id,
            decision=body.decision,
            code=body.code,
            reason=body.reason,
            idempotency_key=idempotency_key,
        )

    return router


__all__ = ["build_billing_router"]
