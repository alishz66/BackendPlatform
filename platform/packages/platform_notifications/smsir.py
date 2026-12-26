"""SMS.ir verify adapter plus isolated Mock and Sandbox adapters."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import httpx

from platform_identity.normalize import mask_mobile, normalize_iranian_mobile

logger = logging.getLogger("platform_notifications.smsir")

SMS_IR_VERIFY_URL = "https://api.sms.ir/v1/send/verify"
DEFAULT_CONNECT_TIMEOUT_SEC = 3.0
DEFAULT_READ_TIMEOUT_SEC = 8.0


def normalize_sms_ir_mobile(value: str) -> str:
    """Normalize Iranian mobile (incl. Persian/Arabic digits) to 10-digit format without +98."""
    e164 = normalize_iranian_mobile(value)
    # normalize_iranian_mobile always yields '+989XXXXXXXXX' (13 chars).
    return e164[3:]


@dataclass(frozen=True, slots=True)
class SmsDeliveryResult:
    """Safe SMS delivery outcome without raw OTP codes or full mobile numbers."""

    accepted: bool
    provider: str
    provider_message_id: str | None = None
    cost_irr: int = 0
    status_code: int | None = None
    error_code: str | None = None


@runtime_checkable
class SmsAdapter(Protocol):
    """Port implemented by SMS.ir, Mock, and Sandbox SMS adapters."""

    @property
    def provider_name(self) -> str:
        """Low-cardinality provider identifier."""
        ...

    async def send_verify(
        self,
        *,
        mobile: str,
        template_id: int,
        parameters: Sequence[Mapping[str, str]],
    ) -> SmsDeliveryResult:
        """Send a templated verify SMS without logging parameter values."""
        ...


def _build_sms_ir_payload(
    *,
    mobile: str,
    template_id: int,
    parameters: Sequence[Mapping[str, str]],
) -> tuple[str, dict[str, Any]]:
    if template_id <= 0:
        raise ValueError("SMS.ir template_id must be a positive integer.")
    mobile_10 = normalize_sms_ir_mobile(mobile)
    formatted_params: list[dict[str, str]] = []
    for item in parameters:
        name = str(item.get("name", "")).strip()
        value = str(item.get("value", ""))
        if not name:
            raise ValueError("SMS.ir parameter name cannot be empty.")
        formatted_params.append({"name": name, "value": value})
    payload: dict[str, Any] = {
        "mobile": mobile_10,
        "templateId": template_id,
        "parameters": formatted_params,
    }
    return mobile_10, payload


def _parse_non_negative_int(value: Any, *, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
    return default


class SmsIrAdapter:
    """Production SMS.ir `/v1/send/verify` adapter with strict timeouts and zero OTP logging."""

    provider_name: str = "sms_ir"

    def __init__(
        self,
        api_key: str,
        *,
        verify_url: str = SMS_IR_VERIFY_URL,
        connect_timeout_sec: float = DEFAULT_CONNECT_TIMEOUT_SEC,
        read_timeout_sec: float = DEFAULT_READ_TIMEOUT_SEC,
        default_cost_irr: int = 0,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cleaned_key = api_key.strip()
        if not cleaned_key:
            raise ValueError("SMS.ir api_key must be non-empty.")
        if connect_timeout_sec <= 0 or read_timeout_sec <= 0:
            raise ValueError("Timeouts must be positive.")
        if default_cost_irr < 0:
            raise ValueError("default_cost_irr cannot be negative.")
        self._api_key = cleaned_key
        self._verify_url = verify_url
        self._timeout = httpx.Timeout(
            connect=connect_timeout_sec,
            read=read_timeout_sec,
            write=5.0,
            pool=connect_timeout_sec,
        )
        self._default_cost_irr = default_cost_irr
        self._client = client
        self._transport = transport

    def __repr__(self) -> str:
        return (
            f"SmsIrAdapter(verify_url={self._verify_url!r}, "
            "api_key='[REDACTED]')"
        )

    async def send_verify(
        self,
        *,
        mobile: str,
        template_id: int,
        parameters: Sequence[Mapping[str, str]],
    ) -> SmsDeliveryResult:
        try:
            mobile_10, payload = _build_sms_ir_payload(
                mobile=mobile,
                template_id=template_id,
                parameters=parameters,
            )
        except ValueError:
            return SmsDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="INVALID_SMS_REQUEST",
            )

        masked_mobile = mask_mobile(f"+98{mobile_10}")
        headers = {
            "x-api-key": self._api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            if self._client is not None:
                response = await self._client.post(
                    self._verify_url,
                    json=payload,
                    headers=headers,
                    timeout=self._timeout,
                )
            else:
                async with httpx.AsyncClient(
                    timeout=self._timeout,
                    transport=self._transport,
                ) as temp_client:
                    response = await temp_client.post(
                        self._verify_url,
                        json=payload,
                        headers=headers,
                    )
        except httpx.TimeoutException:
            logger.warning(
                "sms_ir_timeout",
                extra={"provider": self.provider_name, "recipient": masked_mobile},
            )
            return SmsDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="SMS_PROVIDER_TIMEOUT",
            )
        except httpx.HTTPError:
            logger.warning(
                "sms_ir_network_error",
                extra={"provider": self.provider_name, "recipient": masked_mobile},
            )
            return SmsDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="SMS_PROVIDER_UNAVAILABLE",
            )

        if response.status_code != 200:
            logger.warning(
                "sms_ir_http_error",
                extra={
                    "provider": self.provider_name,
                    "status_code": response.status_code,
                    "recipient": masked_mobile,
                },
            )
            return SmsDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                status_code=response.status_code,
                error_code=f"SMS_HTTP_{response.status_code}",
            )

        try:
            body = response.json()
        except ValueError:
            return SmsDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                status_code=response.status_code,
                error_code="SMS_INVALID_RESPONSE",
            )

        if not isinstance(body, dict):
            return SmsDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                status_code=response.status_code,
                error_code="SMS_INVALID_RESPONSE",
            )

        provider_status = body.get("status")
        if provider_status != 1:
            logger.warning(
                "sms_ir_rejected",
                extra={
                    "provider": self.provider_name,
                    "provider_status": provider_status,
                    "recipient": masked_mobile,
                },
            )
            return SmsDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                status_code=provider_status if isinstance(provider_status, int) else None,
                error_code="SMS_PROVIDER_REJECTED",
            )

        raw_data = body.get("data")
        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        raw_message_id = data.get("messageId")
        message_id = str(raw_message_id) if raw_message_id is not None else None
        cost_irr = _parse_non_negative_int(data.get("cost"), default=self._default_cost_irr)

        # Log only safe delivery metadata; never log parameter values or raw mobile.
        logger.info(
            "sms_ir_accepted",
            extra={
                "provider": self.provider_name,
                "template_id": template_id,
                "recipient": masked_mobile,
                "message_id": message_id,
                "cost_irr": cost_irr,
            },
        )
        return SmsDeliveryResult(
            accepted=True,
            provider=self.provider_name,
            provider_message_id=message_id,
            cost_irr=cost_irr,
            status_code=1,
        )


class MockSmsAdapter:
    """Isolated in-memory SMS.ir mock adapter (zero network calls)."""

    provider_name: str = "sms_ir_mock"

    def __init__(
        self,
        *,
        default_cost_irr: int = 1000,
        simulated_status: int = 1,
        fail_with_error_code: str | None = None,
    ) -> None:
        self._default_cost_irr = max(0, default_cost_irr)
        self._simulated_status = simulated_status
        self._fail_with_error_code = fail_with_error_code
        self.sent_requests: list[dict[str, Any]] = []

    async def send_verify(
        self,
        *,
        mobile: str,
        template_id: int,
        parameters: Sequence[Mapping[str, str]],
    ) -> SmsDeliveryResult:
        try:
            _mobile_10, payload = _build_sms_ir_payload(
                mobile=mobile,
                template_id=template_id,
                parameters=parameters,
            )
        except ValueError:
            return SmsDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="INVALID_SMS_REQUEST",
            )

        self.sent_requests.append(payload)

        if self._fail_with_error_code is not None or self._simulated_status != 1:
            return SmsDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                status_code=self._simulated_status,
                error_code=self._fail_with_error_code or "SMS_PROVIDER_REJECTED",
            )

        return SmsDeliveryResult(
            accepted=True,
            provider=self.provider_name,
            provider_message_id=f"mock-sms-{uuid.uuid4().hex[:16]}",
            cost_irr=self._default_cost_irr,
            status_code=1,
        )


class SandboxSmsAdapter:
    """Isolated sandbox SMS adapter that discards raw parameter values (zero network calls)."""

    provider_name: str = "sms_ir_sandbox"

    def __init__(self, *, default_cost_irr: int = 0) -> None:
        self._default_cost_irr = max(0, default_cost_irr)
        self.recorded_events: list[dict[str, Any]] = []

    async def send_verify(
        self,
        *,
        mobile: str,
        template_id: int,
        parameters: Sequence[Mapping[str, str]],
    ) -> SmsDeliveryResult:
        try:
            mobile_10, payload = _build_sms_ir_payload(
                mobile=mobile,
                template_id=template_id,
                parameters=parameters,
            )
        except ValueError:
            return SmsDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="INVALID_SMS_REQUEST",
            )

        message_id = f"sandbox-sms-{uuid.uuid4().hex[:16]}"
        self.recorded_events.append(
            {
                "mobile_masked": mask_mobile(f"+98{mobile_10}"),
                "template_id": payload["templateId"],
                "parameter_names": [item["name"] for item in payload["parameters"]],
                "provider_message_id": message_id,
            }
        )
        return SmsDeliveryResult(
            accepted=True,
            provider=self.provider_name,
            provider_message_id=message_id,
            cost_irr=self._default_cost_irr,
            status_code=1,
        )


__all__ = [
    "DEFAULT_CONNECT_TIMEOUT_SEC",
    "DEFAULT_READ_TIMEOUT_SEC",
    "SMS_IR_VERIFY_URL",
    "MockSmsAdapter",
    "SandboxSmsAdapter",
    "SmsAdapter",
    "SmsDeliveryResult",
    "SmsIrAdapter",
    "normalize_sms_ir_mobile",
]
