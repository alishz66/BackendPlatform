"""NextPay gateway adapter (isolated IRR->IRT, 10m verify, 20m refund guard) and mock."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import httpx

from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_payments.provider import (
    MAX_SAFE_IRR,
    PaymentInitiationRequest,
    PaymentInitiationResult,
    PaymentProviderError,
    PaymentRefundRequest,
    PaymentRefundResult,
    PaymentVerifyRequest,
    PaymentVerifyResult,
    ProviderTimeoutConfig,
    convert_irr_to_irt,
    validate_irr_amount,
)

DEFAULT_NEXTPAY_BASE_URL = "https://nextpay.org/nx/gateway"
NEXTPAY_VERIFY_DEADLINE = timedelta(minutes=10)
NEXTPAY_REFUND_DEADLINE = timedelta(minutes=20)


def _is_verify_deadline_exceeded(
    req: PaymentVerifyRequest,
    clock: Clock,
) -> bool:
    anchor = req.paid_at or req.initiated_at
    if anchor is None:
        return False
    return (ensure_utc(clock.now()) - ensure_utc(anchor)) > NEXTPAY_VERIFY_DEADLINE


def _is_refund_deadline_exceeded(
    req: PaymentRefundRequest,
    clock: Clock,
) -> bool:
    if req.verified_at is None:
        return True
    return (ensure_utc(clock.now()) - ensure_utc(req.verified_at)) > NEXTPAY_REFUND_DEADLINE


class NextPayAdapter:
    """Live NextPay adapter using form-encoded POST and strict IRR->IRT conversion."""

    provider_id: str = "nextpay"
    display_name: str = "NextPay"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_NEXTPAY_BASE_URL,
        merchant_alias: str = "default",
        min_amount_irr: int = 10,
        max_amount_irr: int = MAX_SAFE_IRR,
        timeouts: ProviderTimeoutConfig | None = None,
        clock: Clock | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        cleaned = api_key.strip()
        if not cleaned:
            raise ValueError("NextPay api_key must be non-empty.")
        self._api_key = cleaned
        self.base_url = base_url.rstrip("/")
        self.merchant_alias = merchant_alias
        self.min_amount_irr = min_amount_irr
        self.max_amount_irr = max_amount_irr
        self.timeouts = timeouts or ProviderTimeoutConfig()
        self._clock: Clock = clock or SystemClock()
        self._client = client

    async def _post_form(self, path: str, fields: dict[str, str]) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json"}
        timeout = self.timeouts.to_httpx_timeout()
        if self._client is not None:
            resp = await self._client.post(url, data=fields, headers=headers, timeout=timeout)
        else:
            async with httpx.AsyncClient(timeout=timeout) as owned:
                resp = await owned.post(url, data=fields, headers=headers)
        if resp.status_code >= 500:
            raise PaymentProviderError(
                "NextPay upstream service error.",
                provider=self.provider_id,
                is_technical=True,
                outcome_unknown=True,
                provider_code=str(resp.status_code),
            )
        if resp.status_code >= 400:
            raise PaymentProviderError(
                "NextPay rejected request.",
                provider=self.provider_id,
                is_technical=False,
                provider_code=str(resp.status_code),
            )
        body = resp.json()
        if not isinstance(body, dict):
            raise PaymentProviderError(
                "Malformed NextPay JSON response.",
                provider=self.provider_id,
                is_technical=True,
                outcome_unknown=True,
            )
        return body

    async def request_payment(
        self,
        req: PaymentInitiationRequest,
    ) -> PaymentInitiationResult:
        amount_irr = validate_irr_amount(
            req.amount_irr, min_irr=self.min_amount_irr, max_irr=self.max_amount_irr
        )
        # ADR-04: isolated IRR -> IRT conversion; rejects non-divisible-by-10 without rounding.
        amount_irt = convert_irr_to_irt(amount_irr)
        fields = {
            "api_key": self._api_key,
            "order_id": req.attempt_id,
            "amount": str(amount_irt),
            "currency": "IRT",
            "callback_uri": req.callback_url,
        }
        try:
            body = await self._post_form("/token", fields)
        except (httpx.TimeoutException, httpx.TransportError, ValueError) as exc:
            raise PaymentProviderError(
                "NextPay initiation failed due to transport or parsing error.",
                provider=self.provider_id,
                is_technical=True,
                outcome_unknown=True,
            ) from exc

        code = body.get("code")
        trans_id = body.get("trans_id")
        if code != -1 or not isinstance(trans_id, str) or not trans_id.strip():
            raise PaymentProviderError(
                "NextPay initiation did not return code -1 with a valid trans_id.",
                provider=self.provider_id,
                is_technical=True,
                provider_code=str(code) if code is not None else None,
            )
        token = trans_id.strip()
        return PaymentInitiationResult(
            provider_token=token,
            redirect_url=f"{self.base_url}/payment/{token}",
            sent_amount=amount_irt,
            unit="IRT",
            raw_code="-1",
        )

    async def verify_payment(self, req: PaymentVerifyRequest) -> PaymentVerifyResult:
        amount_irr = validate_irr_amount(
            req.amount_irr, min_irr=self.min_amount_irr, max_irr=self.max_amount_irr
        )
        amount_irt = convert_irr_to_irt(amount_irr)
        if _is_verify_deadline_exceeded(req, self._clock):
            return PaymentVerifyResult(
                status="expired_window",
                raw_code="VERIFY_DEADLINE_EXCEEDED",
                message="NextPay 10-minute verification deadline exceeded.",
            )
        fields = {
            "api_key": self._api_key,
            "trans_id": req.provider_token,
            "amount": str(amount_irt),
            "currency": "IRT",
        }
        try:
            body = await self._post_form("/verify", fields)
        except PaymentProviderError as exc:
            if exc.outcome_unknown:
                return PaymentVerifyResult(
                    status="unknown",
                    raw_code=exc.provider_code,
                    message=exc.message,
                )
            return PaymentVerifyResult(
                status="failed",
                raw_code=exc.provider_code,
                message=exc.message,
            )
        except (httpx.TimeoutException, httpx.TransportError, ValueError):
            return PaymentVerifyResult(
                status="unknown",
                message="NextPay verify outcome unknown due to transport error.",
            )

        code = body.get("code")
        raw_amount = body.get("amount")
        ref_raw = body.get("Shaparak_Ref_Id") or body.get("ref_id")
        ref_id = str(ref_raw) if ref_raw is not None and str(ref_raw).strip() else None

        if code == 0:
            if raw_amount is not None:
                if isinstance(raw_amount, bool):
                    return PaymentVerifyResult(
                        status="unknown",
                        reference=ref_id,
                        raw_code="0",
                        message="NextPay returned non-integer amount.",
                    )
                try:
                    returned_irt = int(raw_amount)
                except (TypeError, ValueError):
                    return PaymentVerifyResult(
                        status="unknown",
                        reference=ref_id,
                        raw_code="0",
                        message="NextPay returned non-integer amount.",
                    )
                if returned_irt != amount_irt:
                    return PaymentVerifyResult(
                        status="unknown",
                        reference=ref_id,
                        verified_amount_irr=returned_irt * 10,
                        raw_code="0",
                        message="NextPay verified amount mismatch.",
                    )
            return PaymentVerifyResult(
                status="verified",
                reference=ref_id,
                verified_amount_irr=amount_irr,
                raw_code="0",
            )
        return PaymentVerifyResult(
            status="failed",
            raw_code=str(code) if code is not None else None,
            message="NextPay verification declined.",
        )

    async def refund_payment(self, req: PaymentRefundRequest) -> PaymentRefundResult:
        """Separate NextPay refund path enforcing the 20m deadline (HITL A4)."""
        amount_irr = validate_irr_amount(
            req.amount_irr, min_irr=self.min_amount_irr, max_irr=self.max_amount_irr
        )
        amount_irt = convert_irr_to_irt(amount_irr)
        if _is_refund_deadline_exceeded(req, self._clock):
            return PaymentRefundResult(
                status="manual_required",
                raw_code="NEXTPAY_REFUND_DEADLINE_EXCEEDED",
                message="NextPay 20-minute refund window exceeded; routed to Finance ops queue.",
            )
        fields = {
            "api_key": self._api_key,
            "trans_id": req.provider_token,
            "amount": str(amount_irt),
            "refund_request": "yes_money_back",
        }
        try:
            body = await self._post_form("/verify", fields)
        except PaymentProviderError as exc:
            if exc.outcome_unknown:
                return PaymentRefundResult(
                    status="unknown",
                    raw_code=exc.provider_code,
                    message=exc.message,
                )
            return PaymentRefundResult(
                status="failed",
                raw_code=exc.provider_code,
                message=exc.message,
            )
        except (httpx.TimeoutException, httpx.TransportError, ValueError):
            return PaymentRefundResult(
                status="unknown",
                message="NextPay refund outcome unknown due to transport error.",
            )

        code = body.get("code")
        if code == -90:
            ref_raw = body.get("Shaparak_Ref_Id") or body.get("ref_id")
            ref_id = str(ref_raw) if ref_raw is not None and str(ref_raw).strip() else None
            return PaymentRefundResult(
                status="completed",
                provider_ref=ref_id or f"NP-REF-{req.refund_id[:12]}",
                raw_code="-90",
            )
        return PaymentRefundResult(
            status="manual_required",
            raw_code=str(code) if code is not None else None,
            message="NextPay refund did not return -90; routed to manual review.",
        )


class MockNextPayAdapter:
    """Zero-network NextPay mock enforcing IRR->IRT divisibility, 10m verify, 20m refund."""

    provider_id: str = "nextpay"
    display_name: str = "NextPay"

    def __init__(
        self,
        *,
        merchant_alias: str = "default",
        base_url: str = DEFAULT_NEXTPAY_BASE_URL,
        min_amount_irr: int = 10,
        max_amount_irr: int = MAX_SAFE_IRR,
        clock: Clock | None = None,
    ) -> None:
        self.merchant_alias = merchant_alias
        self.base_url = base_url.rstrip("/")
        self.min_amount_irr = min_amount_irr
        self.max_amount_irr = max_amount_irr
        self._clock: Clock = clock or SystemClock()
        self.tokens: dict[str, int] = {}
        self.verify_overrides: dict[str, PaymentVerifyResult] = {}
        self.refund_overrides: dict[str, PaymentRefundResult] = {}
        self.initiate_error: PaymentProviderError | None = None
        self.initiate_calls: list[PaymentInitiationRequest] = []
        self.verify_calls: list[PaymentVerifyRequest] = []
        self.refund_calls: list[PaymentRefundRequest] = []

    def set_verify_outcome(self, trans_id: str, result: PaymentVerifyResult) -> None:
        self.verify_overrides[trans_id] = result

    def set_refund_outcome(self, trans_id: str, result: PaymentRefundResult) -> None:
        self.refund_overrides[trans_id] = result

    async def request_payment(
        self,
        req: PaymentInitiationRequest,
    ) -> PaymentInitiationResult:
        self.initiate_calls.append(req)
        amount_irr = validate_irr_amount(
            req.amount_irr, min_irr=self.min_amount_irr, max_irr=self.max_amount_irr
        )
        amount_irt = convert_irr_to_irt(amount_irr)
        if self.initiate_error is not None:
            raise self.initiate_error
        trans_id = f"NP{uuid.uuid4().hex[:24].upper()}"
        self.tokens[trans_id] = amount_irt
        return PaymentInitiationResult(
            provider_token=trans_id,
            redirect_url=f"{self.base_url}/payment/{trans_id}",
            sent_amount=amount_irt,
            unit="IRT",
            raw_code="-1",
        )

    async def verify_payment(self, req: PaymentVerifyRequest) -> PaymentVerifyResult:
        self.verify_calls.append(req)
        amount_irr = validate_irr_amount(
            req.amount_irr, min_irr=self.min_amount_irr, max_irr=self.max_amount_irr
        )
        _ = convert_irr_to_irt(amount_irr)
        override = self.verify_overrides.get(req.provider_token)
        if override is not None:
            return override
        if _is_verify_deadline_exceeded(req, self._clock):
            return PaymentVerifyResult(
                status="expired_window",
                raw_code="VERIFY_DEADLINE_EXCEEDED",
                message="NextPay 10-minute verification deadline exceeded.",
            )
        return PaymentVerifyResult(
            status="verified",
            reference=f"NP-{req.provider_token[-10:]}",
            verified_amount_irr=amount_irr,
            raw_code="0",
        )

    async def refund_payment(self, req: PaymentRefundRequest) -> PaymentRefundResult:
        self.refund_calls.append(req)
        amount_irr = validate_irr_amount(
            req.amount_irr, min_irr=self.min_amount_irr, max_irr=self.max_amount_irr
        )
        _ = convert_irr_to_irt(amount_irr)
        override = self.refund_overrides.get(req.provider_token)
        if override is not None:
            return override
        if _is_refund_deadline_exceeded(req, self._clock):
            return PaymentRefundResult(
                status="manual_required",
                raw_code="NEXTPAY_REFUND_DEADLINE_EXCEEDED",
                message="NextPay 20-minute refund window exceeded; routed to Finance ops queue.",
            )
        return PaymentRefundResult(
            status="completed",
            provider_ref=f"NP-REF-{req.refund_id[:12]}",
            raw_code="-90",
        )


__all__ = [
    "DEFAULT_NEXTPAY_BASE_URL",
    "NEXTPAY_REFUND_DEADLINE",
    "NEXTPAY_VERIFY_DEADLINE",
    "MockNextPayAdapter",
    "NextPayAdapter",
]
