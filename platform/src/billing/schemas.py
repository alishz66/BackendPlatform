"""Strict OpenAPI v4.0.0 billing schemas enforcing D-14 and SC-11 IRR bounds."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from platform_core.schemas import StrictSchema
from platform_payments.provider import MAX_SAFE_IRR

ProviderId = Literal["zarinpal", "zibal", "nextpay"]

PaymentStatus = Literal[
    "created",
    "pending",
    "verifying",
    "unknown",
    "paid",
    "failed",
    "cancelled",
    "refund_pending",
    "partially_refunded",
    "refunded",
]

# Includes HITL A4 approved `manual_required` Finance ops queue state alongside v4.0.0 states.
RefundStatus = Literal[
    "requested",
    "approved",
    "submitted",
    "unknown",
    "rejected",
    "completed",
    "manual_required",
]

RefundDecision = Literal["approve", "reject"]


class Provider(StrictSchema):
    """Public payment gateway descriptor matching OpenAPI Provider."""

    id: str
    name: str


class Intent(StrictSchema):
    """Generic payment intent matching OpenAPI Intent (integer IRR)."""

    id: str
    subject: str
    reference: str
    amount: int = Field(ge=1, le=MAX_SAFE_IRR, strict=True, description="IRR")
    expires_at: datetime


class Payment(StrictSchema):
    """Payment attempt status matching OpenAPI Payment."""

    id: str
    intent_id: str
    provider: str
    status: PaymentStatus
    amount: int = Field(ge=1, le=MAX_SAFE_IRR, strict=True, description="IRR")
    redirect_url: str | None = None
    reference: str | None = None
    refunded: int = Field(ge=0, le=MAX_SAFE_IRR, strict=True, description="IRR")


class PaymentPage(StrictSchema):
    """Cursor-paginated payment listing matching OpenAPI PaymentPage."""

    items: list[Payment]
    next_cursor: str | None = None


class Refund(StrictSchema):
    """Refund workflow record matching OpenAPI Refund (+ HITL A4 manual_required)."""

    id: str
    payment_id: str
    amount: int = Field(ge=1, le=MAX_SAFE_IRR, strict=True, description="IRR")
    status: RefundStatus


class RefundPage(StrictSchema):
    """Cursor-paginated refund listing matching OpenAPI RefundPage."""

    items: list[Refund]
    next_cursor: str | None = None


class IntentCreateRequest(StrictSchema):
    """Request body for POST /internal/intents (D-14: amount >= 1, SC-11: <= 2^53-1)."""

    subject: str = Field(min_length=1, max_length=128)
    reference: str = Field(min_length=1, max_length=128)
    amount: int = Field(ge=1, le=MAX_SAFE_IRR, strict=True, description="IRR")


class PaymentCreateRequest(StrictSchema):
    """Request body for POST /intents/{id}/payments."""

    provider: ProviderId


class RefundCreateRequest(StrictSchema):
    """Request body for POST /admin/payments/{id}/refunds (MFA code required, SC-09)."""

    amount: int = Field(ge=1, le=MAX_SAFE_IRR, strict=True, description="IRR")
    reason: str = Field(min_length=1, max_length=512)
    code: str = Field(min_length=1, max_length=16)


class RefundDecisionRequest(StrictSchema):
    """Request body for POST /admin/refunds/{id}/decision (MFA code required, SC-09)."""

    decision: RefundDecision
    code: str = Field(min_length=1, max_length=16)
    reason: str = Field(min_length=1, max_length=512)


__all__ = [
    "Intent",
    "IntentCreateRequest",
    "Payment",
    "PaymentCreateRequest",
    "PaymentPage",
    "PaymentStatus",
    "Provider",
    "ProviderId",
    "Refund",
    "RefundCreateRequest",
    "RefundDecision",
    "RefundDecisionRequest",
    "RefundPage",
    "RefundStatus",
]
