"""ZarinPal V4 payment gateway adapter and deterministic zero-network mock."""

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
    validate_irr_amount,
)

DEFAULT_ZARINPAL_BASE_URL = "https://payment.zarinpal.com"
DEFAULT_ZARINPAL_SANDBOX_URL = "https://sandbox.zarinpal.com"


class ZarinPalAdapter:
    """Live ZarinPal V4 adapter enforcing strict JSON headers and connect 3s / read 10s."""

    provider_id: str = "zarinpal"
    display_name: str = "ZarinPal"

    def __init__(
        self,
        *,
        merchant_id: str,
        base_url: str = DEFAULT_ZARINPAL_BASE_URL,
        merchant_alias: str = "default",
        min_amount_irr: int = 1,
        max_amount_irr: int = MAX_SAFE_IRR,
        timeouts: ProviderTimeoutConfig | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        cleaned_merchant = merchant_id.strip()
        if not cleaned_merchant:
            raise ValueError("ZarinPal merchant_id must be non-empty.")
        self._merchant_id = cleaned_merchant
        self.base_url = base_url.rstrip("/")
        self.merchant_alias = merchant_alias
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
                "ZarinPal upstream service error.",
                provider=self.provider_id,
                is_technical=True,
                outcome_unknown=True,
                provider_code=str(resp.status_code),
            )
        if resp.status_code >= 400:
            raise PaymentProviderError(
                "ZarinPal rejected request.",
                provider=self.provider_id,
                is_technical=False,
                provider_code=str(resp.status_code),
            )
        body = resp.json()
        if not isinstance(body, dict):
            raise PaymentProviderError(
                "Malformed ZarinPal JSON response.",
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
            "merchant_id": self._merchant_id,
            "amount": amount,
            "currency": "IRR",
            "description": req.description or f"Payment {req.attempt_id}",
            "callback_url": req.callback_url,
        }
        try:
            body = await self._post_json("/pg/v4/payment/request.json", payload)
        except (httpx.TimeoutException, httpx.TransportError, ValueError) as exc:
            raise PaymentProviderError(
                "ZarinPal initiation failed due to transport or parsing error.",
                provider=self.provider_id,
                is_technical=True,
                outcome_unknown=True,
            ) from exc

        data = body.get("data")
        if not isinstance(data, dict):
            raise PaymentProviderError(
                "ZarinPal response missing data object.",
                provider=self.provider_id,
                is_technical=True,
                outcome_unknown=True,
            )
        code = data.get("code")
        authority = data.get("authority")
        if code != 100 or not isinstance(authority, str) or not authority.strip():
            raise PaymentProviderError(
                "ZarinPal initiation did not return code 100 with a valid authority.",
                provider=self.provider_id,
                is_technical=True,
                provider_code=str(code) if code is not None else None,
            )
        token = authority.strip()
        return PaymentInitiationResult(
            provider_token=token,
            redirect_url=f"{self.base_url}/pg/StartPay/{token}",
            sent_amount=amount,
            unit="IRR",
            raw_code="100",
        )

    async def verify_payment(self, req: PaymentVerifyRequest) -> PaymentVerifyResult:
        amount = validate_irr_amount(
            req.amount_irr, min_irr=self.min_amount_irr, max_irr=self.max_amount_irr
        )
        payload = {
            "merchant_id": self._merchant_id,
            "authority": req.provider_token,
            "amount": amount,
        }
        try:
            body = await self._post_json("/pg/v4/payment/verify.json", payload)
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
                message="ZarinPal verify outcome unknown due to transport error.",
            )

        data = body.get("data")
        if not isinstance(data, dict):
            return PaymentVerifyResult(
                status="unknown",
                message="ZarinPal verify response missing data object.",
            )
        code = data.get("code")
        ref_raw = data.get("ref_id")
        ref_id = str(ref_raw) if ref_raw is not None and str(ref_raw).strip() else None
        if code == 100 and ref_id is not None:
            return PaymentVerifyResult(
                status="verified",
                reference=ref_id,
                verified_amount_irr=amount,
                raw_code="100",
            )
        if code == 101:
            return PaymentVerifyResult(
                status="already_verified",
                reference=ref_id,
                verified_amount_irr=amount,
                raw_code="101",
            )
        return PaymentVerifyResult(
            status="failed",
            raw_code=str(code) if code is not None else None,
            message="ZarinPal verification declined.",
        )


class MockZarinPalAdapter:
    """Zero-network ZarinPal V4 mock supporting code 100, 101, failures, and timeouts."""

    provider_id: str = "zarinpal"
    display_name: str = "ZarinPal"

    def __init__(
        self,
        *,
        merchant_alias: str = "default",
        base_url: str = DEFAULT_ZARINPAL_SANDBOX_URL,
        min_amount_irr: int = 1,
        max_amount_irr: int = MAX_SAFE_IRR,
    ) -> None:
        self.merchant_alias = merchant_alias
        self.base_url = base_url.rstrip("/")
        self.min_amount_irr = min_amount_irr
        self.max_amount_irr = max_amount_irr
        self.tokens: dict[str, int] = {}
        self.verify_overrides: dict[str, PaymentVerifyResult] = {}
        self.initiate_error: PaymentProviderError | None = None
        self.verify_calls: list[PaymentVerifyRequest] = []
        self.initiate_calls: list[PaymentInitiationRequest] = []

    def set_verify_outcome(self, token: str, result: PaymentVerifyResult) -> None:
        self.verify_overrides[token] = result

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
        token = f"A{uuid.uuid4().hex[:35].upper()}"
        self.tokens[token] = amount
        return PaymentInitiationResult(
            provider_token=token,
            redirect_url=f"{self.base_url}/pg/StartPay/{token}",
            sent_amount=amount,
            unit="IRR",
            raw_code="100",
        )

    async def verify_payment(self, req: PaymentVerifyRequest) -> PaymentVerifyResult:
        self.verify_calls.append(req)
        amount = validate_irr_amount(
            req.amount_irr, min_irr=self.min_amount_irr, max_irr=self.max_amount_irr
        )
        override = self.verify_overrides.get(req.provider_token)
        if override is not None:
            return override
        expected = self.tokens.get(req.provider_token)
        if expected is not None and expected != amount:
            return PaymentVerifyResult(
                status="failed",
                raw_code="-50",
                message="Amount mismatch.",
            )
        return PaymentVerifyResult(
            status="verified",
            reference=f"ZP-{req.provider_token[-10:]}",
            verified_amount_irr=amount,
            raw_code="100",
        )


__all__ = [
    "DEFAULT_ZARINPAL_BASE_URL",
    "DEFAULT_ZARINPAL_SANDBOX_URL",
    "MockZarinPalAdapter",
    "ZarinPalAdapter",
]
