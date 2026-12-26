"""FastAPI router exposing all 10 exact OpenAPI v4.0.0 AI operations."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header

from ai.schemas import (
    AIRunCreateRequest,
    Proposal,
    ProposalDecisionRequest,
    Run,
    Usage,
)
from ai.service import AIService
from platform_access.policy import (
    AccessResolver,
    Principal,
    require_permission,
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
        "x-module": "ai",
    }


def build_ai_router(
    service: AIService,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> APIRouter:
    """Build the FastAPI APIRouter for all 10 OpenAPI AI operations."""
    router = APIRouter(prefix=prefix)

    @router.post(
        "/ai/runs",
        operation_id="post_ai_runs",
        tags=["ai"],
        status_code=202,
        response_model=Run,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "ai"},
    )
    async def post_ai_runs(
        body: AIRunCreateRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Run:
        return await service.create_run(
            principal,
            task=body.task,
            message=body.message,
            resource_ids=body.resource_ids,
            idempotency_key=idempotency_key,
            is_admin=False,
        )

    @router.get(
        "/ai/runs/{id}",
        operation_id="get_ai_runs_id",
        tags=["ai"],
        response_model=Run,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "ai"},
    )
    async def get_ai_runs_id(
        id: str,
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Run:
        return await service.get_run(principal, run_id=id, is_admin=False)

    @router.post(
        "/ai/runs/{id}/cancel",
        operation_id="post_ai_runs_id_cancel",
        tags=["ai"],
        response_model=Run,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "ai"},
    )
    async def post_ai_runs_id_cancel(
        id: str,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Run:
        return await service.cancel_run(
            principal,
            run_id=id,
            idempotency_key=idempotency_key,
        )

    @router.get(
        "/ai/usage",
        operation_id="get_ai_usage",
        tags=["ai"],
        response_model=Usage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "ai"},
    )
    async def get_ai_usage(
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> Usage:
        return await service.get_usage(principal, is_admin=False)

    @router.post(
        "/admin/ai/runs",
        operation_id="post_admin_ai_runs",
        tags=["ai"],
        status_code=202,
        response_model=Run,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_admin_meta("post_admin_ai_runs"),
    )
    async def post_admin_ai_runs(
        body: AIRunCreateRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(
            require_permission("post_admin_ai_runs", resolver=resolver)
        ),
    ) -> Run:
        return await service.create_run(
            principal,
            task=body.task,
            message=body.message,
            resource_ids=body.resource_ids,
            idempotency_key=idempotency_key,
            is_admin=True,
        )

    @router.get(
        "/admin/ai/runs/{id}",
        operation_id="get_admin_ai_runs_id",
        tags=["ai"],
        response_model=Run,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_admin_meta("get_admin_ai_runs_id"),
    )
    async def get_admin_ai_runs_id(
        id: str,
        principal: Principal = Depends(
            require_permission("get_admin_ai_runs_id", resolver=resolver)
        ),
    ) -> Run:
        return await service.get_run(principal, run_id=id, is_admin=True)

    @router.get(
        "/admin/ai/usage",
        operation_id="get_admin_ai_usage",
        tags=["ai"],
        response_model=Usage,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_admin_meta("get_admin_ai_usage"),
    )
    async def get_admin_ai_usage(
        principal: Principal = Depends(
            require_permission("get_admin_ai_usage", resolver=resolver)
        ),
    ) -> Usage:
        return await service.get_usage(principal, is_admin=True)

    @router.get(
        "/admin/ai/proposals",
        operation_id="get_admin_ai_proposals",
        tags=["ai"],
        response_model=list[Proposal],
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_admin_meta("get_admin_ai_proposals"),
    )
    async def get_admin_ai_proposals(
        _principal: Principal = Depends(
            require_permission("get_admin_ai_proposals", resolver=resolver)
        ),
    ) -> list[Proposal]:
        return await service.list_proposals()

    @router.get(
        "/admin/ai/proposals/{id}",
        operation_id="get_admin_ai_proposals_id",
        tags=["ai"],
        response_model=Proposal,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_admin_meta("get_admin_ai_proposals_id"),
    )
    async def get_admin_ai_proposals_id(
        id: str,
        _principal: Principal = Depends(
            require_permission("get_admin_ai_proposals_id", resolver=resolver)
        ),
    ) -> Proposal:
        return await service.get_proposal(id)

    @router.post(
        "/admin/ai/proposals/{id}/decision",
        operation_id="post_admin_ai_proposals_id_decision",
        tags=["ai"],
        response_model=Proposal,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
        openapi_extra=_admin_meta("post_admin_ai_proposals_id_decision"),
    )
    async def post_admin_ai_proposals_id_decision(
        id: str,
        body: ProposalDecisionRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        principal: Principal = Depends(
            require_permission("post_admin_ai_proposals_id_decision", resolver=resolver)
        ),
    ) -> Proposal:
        return await service.decide_proposal(
            principal,
            proposal_id=id,
            digest=body.digest,
            decision=body.decision,
            code=body.code,
            idempotency_key=idempotency_key,
        )

    return router


__all__ = ["build_ai_router"]
