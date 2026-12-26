"""Generic payment provider contracts, amount guards, and Redis-backed circuit breaker."""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Protocol, runtime_checkable

import httpx
from redis.exceptions import RedisError

from cache.clients import RedisControlClient
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_core.errors import (
    AppError,
    ProductionGuardrailError,
    ServiceUnavailableError,
    ValidationAppError,
)

logger = logging.getLogger("platform_payments.provider")

MAX_SAFE_IRR: int = 9_007_199_254_740_991  # 2^53 - 1 (SC-11)
DEFAULT_CONNECT_TIMEOUT_SECONDS: float = 3.0
DEFAULT_READ_TIMEOUT_SECONDS: float = 10.0

DEFAULT_CB_MIN_REQUESTS: int = 30
DEFAULT_CB_WINDOW_SECONDS: int = 300  # 5 minutes
DEFAULT_CB_ERROR_THRESHOLD: float = 0.20  # strictly > 20%
DEFAULT_CB_OPEN_SECONDS: int = 60

ProviderUnit = Literal["IRR", "IRT"]
VerifyStatus = Literal[
    "verified",
    "already_verified",
    "failed",
    "cancelled",
    "unknown",
    "expired_window",
]
RefundOutcomeStatus = Literal[
    "completed",
    "submitted",
    "failed",
    "unknown",
    "manual_required",
]

_REDIS_FALLBACK_ERRORS = (
    ServiceUnavailableError,
    RedisError,
    OSError,
    TimeoutError,
    ConnectionError,
)


class InvalidAmountError(ValidationAppError):
    """Raised when a payment or refund amount violates IRR/IRT invariants."""

    status_code = 422
    code = "VALIDATION_ERROR"


class SandboxMerchantForbiddenError(ProductionGuardrailError):
    """Raised when a sandbox merchant credential is used in production."""

    code = "PRODUCTION_GUARDRAIL_VIOLATION"


class ProviderCircuitOpenError(ServiceUnavailableError):
    """Raised when a provider circuit breaker blocks new payment initiations."""

    status_code = 503
    code = "PROVIDER_CIRCUIT_OPEN"

    def __init__(
        self,
        provider: str,
        *,
        retry_after: int = DEFAULT_CB_OPEN_SECONDS,
    ) -> None:
        super().__init__(
            f"Payment provider '{provider}' is temporarily paused for new payments.",
            code="PROVIDER_CIRCUIT_OPEN",
            status_code=503,
            retry_after=retry_after,
        )
        self.provider = provider


class PaymentProviderError(AppError):
    """Raised when a payment provider rejects or fails an initiation/verify/refund call."""

    status_code = 502
    code = "PAYMENT_PROVIDER_ERROR"

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        is_technical: bool = True,
        outcome_unknown: bool = False,
        provider_code: str | None = None,
        status_code: int = 502,
        code: str = "PAYMENT_PROVIDER_ERROR",
    ) -> None:
        super().__init__(message, code=code, status_code=status_code)
        self.provider = provider
        self.is_technical = is_technical
        self.outcome_unknown = outcome_unknown
        self.provider_code = provider_code


def validate_irr_amount(
    amount_irr: int,
    *,
    min_irr: int = 1,
    max_irr: int = MAX_SAFE_IRR,
) -> int:
    """Validate that an amount is a strict integer IRR value within safe bounds."""
    if isinstance(amount_irr, bool) or not isinstance(amount_irr, int):
        raise InvalidAmountError("Amount must be an integer IRR value.")
    if amount_irr <= 0:
        raise InvalidAmountError("Amount must be strictly greater than 0 IRR.")
    if amount_irr > MAX_SAFE_IRR:
        raise InvalidAmountError(f"Amount must not exceed {MAX_SAFE_IRR} IRR.")
    if amount_irr < min_irr:
        raise InvalidAmountError(f"Amount must be at least {min_irr} IRR.")
    if amount_irr > max_irr:
        raise InvalidAmountError(f"Amount must not exceed {max_irr} IRR.")
    return amount_irr


def convert_irr_to_irt(amount_irr: int) -> int:
    """Convert integer IRR to integer IRT strictly without rounding (ADR-04)."""
    validated = validate_irr_amount(amount_irr)
    if validated % 10 != 0:
        raise InvalidAmountError(
            "NextPay requires an amount divisible by 10 IRR; rounding is forbidden."
        )
    return validated // 10


@dataclass(frozen=True, slots=True)
class ProviderTimeoutConfig:
    """HTTP timeout configuration enforced by all live payment adapters."""

    connect_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS
    read_seconds: float = DEFAULT_READ_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        if (
            self.connect_seconds <= 0
            or not math.isfinite(self.connect_seconds)
            or self.read_seconds <= 0
            or not math.isfinite(self.read_seconds)
        ):
            raise ValueError("Provider timeout values must be finite positive numbers.")

    def to_httpx_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(
            connect=self.connect_seconds,
            read=self.read_seconds,
            write=self.read_seconds,
            pool=self.connect_seconds,
        )


@dataclass(frozen=True, slots=True)
class PaymentInitiationRequest:
    """Generic initiation payload passed from BillingService to a provider adapter."""

    intent_id: str
    attempt_id: str
    merchant_alias: str
    amount_irr: int
    callback_url: str
    description: str = ""
    order_ref: str = ""


@dataclass(frozen=True, slots=True)
class PaymentInitiationResult:
    """Result returned by a provider initiation call."""

    provider_token: str
    redirect_url: str
    sent_amount: int
    unit: ProviderUnit
    raw_code: str | None = None


@dataclass(frozen=True, slots=True)
class PaymentVerifyRequest:
    """Verification payload constructed strictly from persisted DB state."""

    attempt_id: str
    merchant_alias: str
    provider_token: str
    amount_irr: int
    initiated_at: datetime | None = None
    paid_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PaymentVerifyResult:
    """Normalized provider verification outcome."""

    status: VerifyStatus
    reference: str | None = None
    verified_amount_irr: int | None = None
    raw_code: str | None = None
    message: str | None = None


@dataclass(frozen=True, slots=True)
class PaymentRefundRequest:
    """Authorized refund submission payload constructed strictly from persisted DB state."""

    refund_id: str
    payment_id: str
    merchant_alias: str
    provider_token: str
    amount_irr: int
    verified_at: datetime | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class PaymentRefundResult:
    """Normalized provider refund outcome."""

    status: RefundOutcomeStatus
    provider_ref: str | None = None
    raw_code: str | None = None
    message: str | None = None


@runtime_checkable
class PaymentProviderAdapter(Protocol):
    """Base protocol implemented by every payment gateway adapter."""

    provider_id: str
    display_name: str
    merchant_alias: str
    min_amount_irr: int
    max_amount_irr: int

    async def request_payment(
        self,
        req: PaymentInitiationRequest,
    ) -> PaymentInitiationResult: ...

    async def verify_payment(
        self,
        req: PaymentVerifyRequest,
    ) -> PaymentVerifyResult: ...


@runtime_checkable
class RefundCapableAdapter(Protocol):
    """Optional extension protocol for providers supporting automated refund submission."""

    async def refund_payment(
        self,
        req: PaymentRefundRequest,
    ) -> PaymentRefundResult: ...


class _InProcessBreakerState:
    """Sliding 5-minute window circuit state used when Redis Control is unavailable."""

    def __init__(self) -> None:
        self.outcomes: deque[tuple[datetime, bool]] = deque()
        self.open_until: datetime | None = None

    def prune(self, now: datetime, window_seconds: int) -> None:
        cutoff = now - timedelta(seconds=window_seconds)
        while self.outcomes and self.outcomes[0][0] <= cutoff:
            self.outcomes.popleft()

    def is_open(self, now: datetime) -> bool:
        if self.open_until is None:
            return False
        if now >= self.open_until:
            self.open_until = None
            return False
        return True

    def record(
        self,
        *,
        now: datetime,
        success: bool,
        window_seconds: int,
        min_requests: int,
        error_threshold: float,
        open_seconds: int,
    ) -> tuple[int, int, bool]:
        self.prune(now, window_seconds)
        self.outcomes.append((now, success))
        total = len(self.outcomes)
        errors = sum(1 for _, ok in self.outcomes if not ok)
        tripped = False
        if not success and total >= min_requests and (errors / total) > error_threshold:
            self.open_until = now + timedelta(seconds=open_seconds)
            tripped = True
        return total, errors, tripped

    def counts(self, now: datetime, window_seconds: int) -> tuple[int, int]:
        self.prune(now, window_seconds)
        total = len(self.outcomes)
        errors = sum(1 for _, ok in self.outcomes if not ok)
        return total, errors


class ProviderHealthCircuitBreaker:
    """Per-provider circuit breaker backed by Redis Control with in-process fallback (SC-11).

    Trips open for ``open_seconds`` (default 60s) when at least ``min_requests`` (30)
    have been observed in ``window_seconds`` (300s / 5m) and technical errors exceed
    ``error_threshold`` (> 20%). Pauses new payment initiations ONLY — ``verify`` and
    ``reconcile`` always bypass the breaker.
    """

    def __init__(
        self,
        redis_control: RedisControlClient | None = None,
        *,
        min_requests: int = DEFAULT_CB_MIN_REQUESTS,
        window_seconds: int = DEFAULT_CB_WINDOW_SECONDS,
        error_threshold: float = DEFAULT_CB_ERROR_THRESHOLD,
        open_seconds: int = DEFAULT_CB_OPEN_SECONDS,
        clock: Clock | None = None,
    ) -> None:
        if min_requests < 1:
            raise ValueError("min_requests must be >= 1.")
        if window_seconds < 1:
            raise ValueError("window_seconds must be >= 1.")
        if not 0.0 <= error_threshold < 1.0:
            raise ValueError("error_threshold must be in [0.0, 1.0).")
        if open_seconds < 1:
            raise ValueError("open_seconds must be >= 1.")
        self._redis = redis_control
        self.min_requests = min_requests
        self.window_seconds = window_seconds
        self.error_threshold = error_threshold
        self.open_seconds = open_seconds
        self._clock: Clock = clock or SystemClock()
        self._fallback: dict[str, _InProcessBreakerState] = {}

    @staticmethod
    def _breaker_name(provider: str) -> str:
        return f"payments:{provider.strip().lower()}"

    def _state(self, provider: str) -> _InProcessBreakerState:
        key = self._breaker_name(provider)
        state = self._fallback.get(key)
        if state is None:
            state = _InProcessBreakerState()
            self._fallback[key] = state
        return state

    def _warn_fallback(self, provider: str, reason: str, error_type: str | None = None) -> None:
        extra: dict[str, str] = {"provider": provider, "reason": reason}
        if error_type is not None:
            extra["error_type"] = error_type
        logger.warning("payment_circuit_breaker_in_process_fallback", extra=extra)

    async def is_open(self, provider: str) -> bool:
        """Return True if new payment initiations are currently paused for ``provider``."""
        now = ensure_utc(self._clock.now())
        breaker = self._breaker_name(provider)
        if self._redis is not None:
            try:
                return await self._redis.is_circuit_open(breaker)
            except _REDIS_FALLBACK_ERRORS as exc:
                self._warn_fallback(provider, "redis_unavailable", type(exc).__name__)
        else:
            self._warn_fallback(provider, "redis_not_configured")
        return self._state(provider).is_open(now)

    async def ensure_closed(self, provider: str) -> None:
        """Raise ``ProviderCircuitOpenError`` when initiation is paused for ``provider``."""
        if await self.is_open(provider):
            raise ProviderCircuitOpenError(provider, retry_after=self.open_seconds)

    async def record_outcome(
        self,
        provider: str,
        *,
        success: bool,
        is_technical: bool = True,
    ) -> dict[str, int | bool | str]:
        """Record an outcome; non-technical failures (e.g. user cancel) are ignored."""
        if not success and not is_technical:
            return {"ignored": True, "open": await self.is_open(provider)}

        now = ensure_utc(self._clock.now())
        breaker = self._breaker_name(provider)
        if self._redis is not None:
            try:
                counts = await self._redis.record_circuit_outcome(
                    breaker,
                    success=success,
                    window_seconds=self.window_seconds,
                )
                total = counts["total"]
                errors = counts["errors"]
                tripped = False
                if (
                    not success
                    and total >= self.min_requests
                    and (errors / total) > self.error_threshold
                ):
                    await self._redis.open_circuit(breaker, open_seconds=self.open_seconds)
                    tripped = True
                    logger.warning(
                        "payment_circuit_breaker_opened",
                        extra={
                            "provider": provider,
                            "total": total,
                            "errors": errors,
                            "open_seconds": self.open_seconds,
                        },
                    )
                return {
                    "total": total,
                    "errors": errors,
                    "open": tripped or await self._redis.is_circuit_open(breaker),
                    "mode": "redis",
                }
            except _REDIS_FALLBACK_ERRORS as exc:
                self._warn_fallback(provider, "redis_unavailable", type(exc).__name__)
        else:
            self._warn_fallback(provider, "redis_not_configured")

        state = self._state(provider)
        total, errors, tripped = state.record(
            now=now,
            success=success,
            window_seconds=self.window_seconds,
            min_requests=self.min_requests,
            error_threshold=self.error_threshold,
            open_seconds=self.open_seconds,
        )
        if tripped:
            logger.warning(
                "payment_circuit_breaker_opened",
                extra={
                    "provider": provider,
                    "total": total,
                    "errors": errors,
                    "open_seconds": self.open_seconds,
                    "mode": "in_process_fallback",
                },
            )
        return {
            "total": total,
            "errors": errors,
            "open": state.is_open(now),
            "mode": "in_process_fallback",
        }

    async def get_snapshot(self, provider: str) -> dict[str, int | bool | str]:
        """Return diagnostic circuit state without mutating counters."""
        now = ensure_utc(self._clock.now())
        breaker = self._breaker_name(provider)
        if self._redis is not None:
            try:
                counts = await self._redis.get_circuit_counts(breaker)
                opened = await self._redis.is_circuit_open(breaker)
                return {
                    "total": counts["total"],
                    "errors": counts["errors"],
                    "open": opened,
                    "mode": "redis",
                }
            except _REDIS_FALLBACK_ERRORS as exc:
                self._warn_fallback(provider, "redis_unavailable", type(exc).__name__)
        else:
            self._warn_fallback(provider, "redis_not_configured")
        state = self._state(provider)
        total, errors = state.counts(now, self.window_seconds)
        return {
            "total": total,
            "errors": errors,
            "open": state.is_open(now),
            "mode": "in_process_fallback",
        }


__all__ = [
    "DEFAULT_CB_ERROR_THRESHOLD",
    "DEFAULT_CB_MIN_REQUESTS",
    "DEFAULT_CB_OPEN_SECONDS",
    "DEFAULT_CB_WINDOW_SECONDS",
    "DEFAULT_CONNECT_TIMEOUT_SECONDS",
    "DEFAULT_READ_TIMEOUT_SECONDS",
    "MAX_SAFE_IRR",
    "InvalidAmountError",
    "PaymentInitiationRequest",
    "PaymentInitiationResult",
    "PaymentProviderAdapter",
    "PaymentProviderError",
    "PaymentRefundRequest",
    "PaymentRefundResult",
    "PaymentVerifyRequest",
    "PaymentVerifyResult",
    "ProviderCircuitOpenError",
    "ProviderHealthCircuitBreaker",
    "ProviderTimeoutConfig",
    "ProviderUnit",
    "RefundCapableAdapter",
    "RefundOutcomeStatus",
    "SandboxMerchantForbiddenError",
    "VerifyStatus",
    "convert_irr_to_irt",
    "validate_irr_amount",
]
