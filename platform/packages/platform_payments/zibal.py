"""Zibal payment gateway adapter (exact string trackId, prod sandbox guard) and mock."""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from platform_payments.provider import (
    MAX_SAFE_IRR,
    PaymentInitiationRequest,
    PaymentInitiationResult,
    PaymentProviderError,
    PaymentVerifyRequest,
    PaymentVerifyResult,
    ProviderTimeoutConfig,
    SandboxMerchantForbiddenError,
    validate_irr_amount,
)

DEFAULT_ZIBAL_BASE_URL = "https://gateway.zibal.ir"
ZIBAL_SANDBOX_MERCHANT = "zibal"


def _assert_not_sandbox_in_prod(merchant: str, *, is_production: bool) -> None:
    if is_production and merchant.strip().lower() == ZIBAL_SANDBOX_MERCHANT:
        raise SandboxMerchantForbiddenError(
            "Sandbox merchant 'zibal' is forbidden in production."
        )


def _exact_track_id(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return None


class ZibalAdapter:
    """Live Zibal gateway adapter storing trackId strictly as exact string."""

    provider_id: str = "zibal"
    display_name: str = "Zibal"

    def __init__(
        self,
        *,
        merchant: str,
        base_url: str = DEFAULT_ZIBAL_BASE_URL,
        merchant_alias: str = "default",
        is_production: bool = False,
        min_amount_irr: int = 1,
        max_amount_irr: int = MAX_SAFE_IRR,
        timeouts: ProviderTimeoutConfig | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        cleaned = merchant.strip()
        if not cleaned:
            raise ValueError("Zibal merchant must be non-empty.")
        _assert_not_sandbox_in_prod(cleaned, is_production=is_production)
        self._merchant = cleaned
        self.base_url = base_url.rstrip("/")
        self.merchant_alias = merchant_alias
        self.is_production = is_production
        self.min_amount_irr = min_amount_irr
        self.max_amount_irr = max_amount_irr
        self.timeouts = timeouts or ProviderTimeoutConfig()
        self._client = client

    async def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        timeout = self.timeouts.to_httpx_timeout()
        if self._client is not None:
            resp = await self._client.post(url, json=payload, headers=headers, timeout=timeout)
        else:
            async with httpx.AsyncClient(timeout=timeout) as owned:
                resp = await owned.post(url, json=payload, headers=headers)
        if resp.status_code >= 500:
            raise PaymentProviderError(
                "Zibal upstream service error.",
                provider=self.provider_id,
                is_technical=True,
                outcome_unknown=True,
                provider_code=str(resp.status_code),
            )
        if resp.status_code >= 400:
            raise PaymentProviderError(
                "Zibal rejected request.",
                provider=self.provider_id,
                is_technical=False,
                provider_code=str(resp.status_code),
            )
        body = resp.json()
        if not isinstance(body, dict):
            raise PaymentProviderError(
                "Malformed Zibal JSON response.",
                provider=self.provider_id,
                is_technical=True,
                outcome_unknown=True,
            )
        return body

    async def request_payment(
        self,
        req: PaymentInitiationRequest,
    ) -> PaymentInitiationResult:
        amount = validate_irr_amount(
            req.amount_irr, min_irr=self.min_amount_irr, max_irr=self.max_amount_irr
        )
        payload = {
            "merchant": self._merchant,
            "amount": amount,
            "callbackUrl": req.callback_url,
            "orderId": req.attempt_id,
            "description": req.description or f"Payment {req.attempt_id}",
        }
        try:
            body = await self._post_json("/v1/request", payload)
        except (httpx.TimeoutException, httpx.TransportError, ValueError) as exc:
            raise PaymentProviderError(
                "Zibal initiation failed due to transport or parsing error.",
                provider=self.provider_id,
                is_technical=True,
                outcome_unknown=True,
            ) from exc

        result_code = body.get("result")
        track_id = _exact_track_id(body.get("trackId"))
        if result_code != 100 or track_id is None:
            raise PaymentProviderError(
                "Zibal initiation did not return result 100 with a valid trackId.",
                provider=self.provider_id,
                is_technical=True,
                provider_code=str(result_code) if result_code is not None else None,
            )
        return PaymentInitiationResult(
            provider_token=track_id,
            redirect_url=f"{self.base_url}/start/{track_id}",
            sent_amount=amount,
            unit="IRR",
            raw_code="100",
        )

    async def verify_payment(self, req: PaymentVerifyRequest) -> PaymentVerifyResult:
        expected_amount = validate_irr_amount(
            req.amount_irr, min_irr=self.min_amount_irr, max_irr=self.max_amount_irr
        )
        payload = {
            "merchant": self._merchant,
            "trackId": str(req.provider_token),
        }
        try:
            body = await self._post_json("/v1/verify", payload)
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
                message="Zibal verify outcome unknown due to transport error.",
            )

        result_code = body.get("result")
        raw_amount = body.get("amount")
        verified_amount: int | None = None
        if raw_amount is not None:
            if isinstance(raw_amount, bool) or not isinstance(raw_amount, int):
                return PaymentVerifyResult(
                    status="unknown",
                    raw_code=str(result_code) if result_code is not None else None,
                    message="Zibal returned non-integer amount.",
                )
            verified_amount = raw_amount
        ref_raw = body.get("refNumber")
        ref_id = str(ref_raw) if ref_raw is not None and str(ref_raw).strip() else None

        if result_code == 100:
            if verified_amount is not None and verified_amount != expected_amount:
                return PaymentVerifyResult(
                    status="unknown",
                    reference=ref_id,
                    verified_amount_irr=verified_amount,
                    raw_code="100",
                    message="Zibal verified amount mismatch.",
                )
            return PaymentVerifyResult(
                status="verified",
                reference=ref_id,
                verified_amount_irr=(
                    verified_amount if verified_amount is not None else expected_amount
                ),
                raw_code="100",
            )
        if result_code == 201:
            return PaymentVerifyResult(
                status="already_verified",
                reference=ref_id,
                verified_amount_irr=verified_amount,
                raw_code="201",
            )
        return PaymentVerifyResult(
            status="failed",
            raw_code=str(result_code) if result_code is not None else None,
            message="Zibal verification declined.",
        )


class MockZibalAdapter:
    """Zero-network Zibal mock enforcing string trackId and prod sandbox merchant rejection."""

    provider_id: str = "zibal"
    display_name: str = "Zibal"

    def __init__(
        self,
        *,
        merchant: str = "zibal",
        merchant_alias: str = "default",
        base_url: str = DEFAULT_ZIBAL_BASE_URL,
        is_production: bool = False,
        min_amount_irr: int = 1,
        max_amount_irr: int = MAX_SAFE_IRR,
    ) -> None:
        _assert_not_sandbox_in_prod(merchant, is_production=is_production)
        self._merchant = merchant
        self.merchant_alias = merchant_alias
        self.base_url = base_url.rstrip("/")
        self.is_production = is_production
        self.min_amount_irr = min_amount_irr
        self.max_amount_irr = max_amount_irr
        self.tokens: dict[str, int] = {}
        self.verify_overrides: dict[str, PaymentVerifyResult] = {}
        self.initiate_error: PaymentProviderError | None = None
        self.verify_calls: list[PaymentVerifyRequest] = []
        self.initiate_calls: list[PaymentInitiationRequest] = []

    def set_verify_outcome(self, track_id: str, result: PaymentVerifyResult) -> None:
        self.verify_overrides[str(track_id)] = result

    async def request_payment(
        self,
        req: PaymentInitiationRequest,
    ) -> PaymentInitiationResult:
        self.initiate_calls.append(req)
        amount = validate_irr_amount(
            req.amount_irr, min_irr=self.min_amount_irr, max_irr=self.max_amount_irr
        )
        if self.initiate_error is not None:
            raise self.initiate_error
        # Preserve exact string trackId including large digits (beyond float53).
        track_id = f"{uuid.uuid4().int % 10**18:018d}"
        self.tokens[track_id] = amount
        return PaymentInitiationResult(
            provider_token=track_id,
            redirect_url=f"{self.base_url}/start/{track_id}",
            sent_amount=amount,
            unit="IRR",
            raw_code="100",
        )

    async def verify_payment(self, req: PaymentVerifyRequest) -> PaymentVerifyResult:
        self.verify_calls.append(req)
        amount = validate_irr_amount(
            req.amount_irr, min_irr=self.min_amount_irr, max_irr=self.max_amount_irr
        )
        override = self.verify_overrides.get(str(req.provider_token))
        if override is not None:
            return override
        return PaymentVerifyResult(
            status="verified",
            reference=f"ZB-{req.provider_token[-10:]}",
            verified_amount_irr=amount,
            raw_code="100",
        )


__all__ = [
    "DEFAULT_ZIBAL_BASE_URL",
    "ZIBAL_SANDBOX_MERCHANT",
    "MockZibalAdapter",
    "ZibalAdapter",
]
