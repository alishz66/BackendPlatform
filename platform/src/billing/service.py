"""Generic billing service: intents, callbacks, reconcile, and two-person MFA refunds."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Any, Literal
from urllib.parse import quote

from sqlalchemy import Select, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from audit.service import AuditService
from billing.models import (
    ACTIVE_REFUND_STATUSES,
    OPEN_ATTEMPT_STATUSES,
    PaymentAttemptRecord,
    PaymentEventRecord,
    PaymentIntentRecord,
    RefundRecord,
)
from billing.schemas import (
    Intent,
    Payment,
    PaymentPage,
    PaymentStatus,
    Provider,
    ProviderId,
    Refund,
    RefundDecision,
    RefundPage,
    RefundStatus,
)
from cache.clients import RedisControlClient
from database.idempotency import IdempotencyService
from events.outbox import OutboxPublisher
from identity.models import AdminMfaRecord
from platform_access.policy import Principal, ServicePrincipal
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    UnauthorizedError,
    ValidationAppError,
)
from platform_core.ports import EncryptionProvider
from platform_db.pagination import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    apply_keyset_pagination,
    build_cursor_page,
)
from platform_identity.totp import TotpService
from platform_observability.redaction import redact_mapping, redact_string
from platform_payments.nextpay import NEXTPAY_VERIFY_DEADLINE
from platform_payments.provider import (
    InvalidAmountError,
    PaymentInitiationRequest,
    PaymentProviderAdapter,
    PaymentProviderError,
    PaymentRefundRequest,
    PaymentRefundResult,
    PaymentVerifyRequest,
    PaymentVerifyResult,
    ProviderHealthCircuitBreaker,
    RefundCapableAdapter,
    convert_irr_to_irt,
    validate_irr_amount,
)

logger = logging.getLogger("billing.service")

_PAID_OR_REFUNDED_STATUSES: frozenset[str] = frozenset(
    {"paid", "refund_pending", "partially_refunded", "refunded"}
)
_REFUNDABLE_STATUSES: frozenset[str] = frozenset(
    {"paid", "partially_refunded", "refund_pending"}
)
_RECONCILABLE_STATUSES: tuple[str, ...] = ("pending", "verifying", "unknown")
_PENDING_ALERT_AFTER = timedelta(minutes=2)
_DEFAULT_INTENT_TTL = timedelta(minutes=30)
_DEFAULT_RECONCILE_INTERVAL = timedelta(seconds=60)
_CALLBACK_PRIORITY: tuple[str, ...] = ("zarinpal", "zibal", "nextpay")


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _validate_idempotency_key(key: str | None) -> str:
    if key is None:
        raise ValidationAppError(
            "Idempotency-Key header is required.",
            code="INVALID_IDEMPOTENCY_KEY",
        )
    cleaned = key.strip()
    if not cleaned or len(cleaned) > 256:
        raise ValidationAppError(
            "Idempotency-Key header must be between 1 and 256 characters.",
            code="INVALID_IDEMPOTENCY_KEY",
        )
    return cleaned


def _validate_return_path(return_path: str) -> str:
    cleaned = return_path.strip()
    if (
        not cleaned.startswith("/")
        or cleaned.startswith("//")
        or "://" in cleaned
        or "?" in cleaned
        or "#" in cleaned
    ):
        raise ValueError("return_path must be a fixed relative path starting with '/'.")
    return cleaned


def _is_postgres(session: AsyncSession) -> bool:
    bind = session.get_bind()
    return bind is not None and bind.dialect.name.lower() == "postgresql"


def _to_intent_schema(row: PaymentIntentRecord) -> Intent:
    return Intent(
        id=row.id,
        subject=row.subject,
        reference=row.reference,
        amount=int(row.amount_irr),
        expires_at=ensure_utc(row.expires_at),
    )


def _to_payment_schema(row: PaymentAttemptRecord) -> Payment:
    status: PaymentStatus = row.status  # type: ignore[assignment]
    return Payment(
        id=row.id,
        intent_id=row.intent_id,
        provider=row.provider,
        status=status,
        amount=int(row.amount_irr),
        redirect_url=row.redirect_url,
        reference=row.reference,
        refunded=int(row.refunded_irr),
    )


def _to_refund_schema(row: RefundRecord) -> Refund:
    status: RefundStatus = row.status  # type: ignore[assignment]
    return Refund(
        id=row.id,
        payment_id=row.payment_id,
        amount=int(row.amount_irr),
        status=status,
    )


def _recompute_attempt_status_after_refund(
    *,
    amount_irr: int,
    refunded_irr: int,
    has_other_open_refunds: bool,
) -> str:
    if refunded_irr >= amount_irr:
        return "refunded"
    if has_other_open_refunds:
        return "refund_pending"
    if refunded_irr > 0:
        return "partially_refunded"
    return "paid"


class BillingService:
    """Implements all 11 OpenAPI v4.0.0 billing operations and reconciliation helpers."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        idempotency: IdempotencyService,
        providers: Sequence[PaymentProviderAdapter],
        redis_control: RedisControlClient | None = None,
        encryption: EncryptionProvider | None = None,
        outbox: OutboxPublisher | None = None,
        audit_service: AuditService | None = None,
        circuit_breaker: ProviderHealthCircuitBreaker | None = None,
        clock: Clock | None = None,
        callback_base_url: str = "https://app.example.com/api/v1/payments/callback",
        return_path: str = "/checkout/result",
        intent_ttl: timedelta = _DEFAULT_INTENT_TTL,
        reconcile_interval: timedelta = _DEFAULT_RECONCILE_INTERVAL,
    ) -> None:
        if intent_ttl.total_seconds() <= 0:
            raise ValueError("intent_ttl must be positive.")
        if reconcile_interval.total_seconds() <= 0:
            raise ValueError("reconcile_interval must be positive.")
        self._session_factory = session_factory
        self._idempotency = idempotency
        self._redis_control = redis_control
        self._encryption = encryption
        self._clock: Clock = clock or SystemClock()
        self._outbox = outbox or OutboxPublisher(clock=self._clock)
        self._audit = audit_service
        self._totp = TotpService(clock=self._clock)
        self._circuit_breaker = circuit_breaker or ProviderHealthCircuitBreaker(
            redis_control,
            clock=self._clock,
        )
        self._callback_base_url = callback_base_url.rstrip("/")
        self._return_path = _validate_return_path(return_path)
        self._intent_ttl = intent_ttl
        self._reconcile_interval = reconcile_interval
        self._providers: dict[str, PaymentProviderAdapter] = {}
        for adapter in providers:
            pid = adapter.provider_id.strip().lower()
            self._providers[pid] = adapter
        self._locks: dict[str, asyncio.Lock] = {}

    def _payment_lock(self, payment_id: str) -> asyncio.Lock:
        lock = self._locks.get(payment_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[payment_id] = lock
        return lock

    def _get_adapter(self, provider: str) -> PaymentProviderAdapter:
        adapter = self._providers.get(provider.strip().lower())
        if adapter is None:
            raise ValidationAppError(
                f"Payment provider '{provider}' is not enabled.",
                code="PROVIDER_NOT_ENABLED",
            )
        return adapter

    def _safe_result_location(self, intent_id: str | None) -> str:
        if not intent_id:
            return self._return_path
        return f"{self._return_path}?intent_id={quote(intent_id, safe='')}"

    async def _record_event(
        self,
        session: AsyncSession,
        *,
        intent_id: str,
        attempt_id: str | None,
        event_type: str,
        provider: str | None,
        outcome: str,
        detail: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        safe_detail = redact_string(detail)[:256] if detail is not None else None
        safe_meta = redact_mapping(metadata)
        session.add(
            PaymentEventRecord(
                id=uuid.uuid4().hex,
                intent_id=intent_id,
                attempt_id=attempt_id,
                event_type=event_type,
                provider=provider,
                outcome=outcome,
                detail=safe_detail,
                metadata_json=safe_meta,
                created_at=ensure_utc(self._clock.now()),
            )
        )
        await session.flush()

    async def _audit_event(
        self,
        *,
        actor_id: str,
        action: str,
        resource_type: str,
        resource_id: str | None,
        outcome: str,
        reason: str | None = None,
        metadata: dict[str, Any] | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        if self._audit is None:
            return
        await self._audit.record(
            actor_id=actor_id,
            actor_type="admin",
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome,
            reason=reason,
            metadata=metadata,
            created_at=self._clock.now(),
            session=session,
        )

    async def _verify_fresh_mfa(self, principal: Principal, code: str, *, action: str) -> None:
        if self._encryption is None or self._redis_control is None:
            raise UnauthorizedError("MFA verification unavailable.", code="MFA_INVALID")
        async with self._session_factory() as session:
            mfa = await session.get(AdminMfaRecord, principal.user_id)
            if mfa is None or not mfa.enabled:
                await self._audit_event(
                    actor_id=principal.user_id,
                    action=action,
                    resource_type="admin_mfa",
                    resource_id=principal.user_id,
                    outcome="denied",
                    reason="mfa_not_enrolled",
                    session=session,
                )
                await session.commit()
                raise UnauthorizedError("MFA verification required.", code="MFA_INVALID")
            secret_b32 = self._encryption.decrypt(
                mfa.totp_secret_encrypted_ref,
                context=f"admin_mfa:{principal.user_id}",
            ).decode("utf-8")

        verified = await self._totp.verify_and_claim(
            principal_id=principal.user_id,
            secret_base32=secret_b32,
            code=code,
            redis_control=self._redis_control,
        )
        if not verified:
            async with self._session_factory() as session:
                await self._audit_event(
                    actor_id=principal.user_id,
                    action=action,
                    resource_type="admin_mfa",
                    resource_id=principal.user_id,
                    outcome="denied",
                    reason="invalid_or_replayed_totp",
                    session=session,
                )
                await session.commit()
            raise UnauthorizedError("Invalid or replayed MFA code.", code="MFA_INVALID")

    # --- 1. Public providers ---

    async def list_providers(self) -> list[Provider]:
        ordered_ids = [
            pid for pid in _CALLBACK_PRIORITY if pid in self._providers
        ] + sorted(set(self._providers.keys()) - set(_CALLBACK_PRIORITY))
        return [
            Provider(id=self._providers[pid].provider_id, name=self._providers[pid].display_name)
            for pid in ordered_ids
        ]

    # --- 2. Service intent creation ---

    async def create_intent(
        self,
        service_principal: ServicePrincipal,
        *,
        subject: str,
        reference: str,
        amount: int,
        idempotency_key: str,
    ) -> Intent:
        idem_key = _validate_idempotency_key(idempotency_key)
        clean_subject = subject.strip()
        clean_reference = reference.strip()
        if not clean_subject or not clean_reference:
            raise ValidationAppError("subject and reference must be non-empty.")
        validated_amount = validate_irr_amount(amount)
        issuer = service_principal.service_id

        async def _handler() -> tuple[int, dict[str, Any]]:
            now = ensure_utc(self._clock.now())
            expires_at = now + self._intent_ttl
            record = PaymentIntentRecord(
                id=uuid.uuid4().hex,
                issuer=issuer,
                subject=clean_subject,
                reference=clean_reference,
                amount_irr=validated_amount,
                expires_at=expires_at,
                created_at=now,
                updated_at=now,
            )
            async with self._session_factory() as session:
                session.add(record)
                try:
                    await session.flush()
                    await self._record_event(
                        session,
                        intent_id=record.id,
                        attempt_id=None,
                        event_type="intent_created",
                        provider=None,
                        outcome="ok",
                    )
                    await session.commit()
                except IntegrityError as exc:
                    await session.rollback()
                    raise ConflictError(
                        "An intent with this issuer and reference already exists.",
                        code="INTENT_REFERENCE_CONFLICT",
                    ) from exc
            return 200, _to_intent_schema(record).model_dump(mode="json")

        _status, payload, _replay = await self._idempotency.execute_with_idempotency(
            principal=f"service:{issuer}",
            operation="post_internal_intents",
            key=idem_key,
            payload={
                "subject": clean_subject,
                "reference": clean_reference,
                "amount": validated_amount,
            },
            handler=_handler,
        )
        return Intent.model_validate(payload)

    # --- 3. User payment initiation ---

    async def initiate_payment(
        self,
        principal: Principal,
        *,
        intent_id: str,
        provider: ProviderId,
        idempotency_key: str,
    ) -> Payment:
        idem_key = _validate_idempotency_key(idempotency_key)
        adapter = self._get_adapter(provider)

        async def _handler() -> tuple[int, dict[str, Any]]:
            now = ensure_utc(self._clock.now())
            async with self._session_factory() as session:
                intent = await session.get(PaymentIntentRecord, intent_id)
                if intent is None:
                    raise NotFoundError("Payment intent not found.")
                if intent.subject != principal.user_id:
                    raise ForbiddenError(
                        "You do not own this payment intent.",
                        code="FORBIDDEN",
                    )
                if ensure_utc(intent.expires_at) <= now:
                    raise ConflictError(
                        "Payment intent has expired.",
                        code="INTENT_EXPIRED",
                    )

                existing_paid = await session.scalar(
                    select(PaymentAttemptRecord.id).where(
                        PaymentAttemptRecord.intent_id == intent.id,
                        PaymentAttemptRecord.status.in_(_PAID_OR_REFUNDED_STATUSES),
                    )
                )
                if existing_paid is not None:
                    raise ConflictError(
                        "Payment intent is already paid.",
                        code="INTENT_ALREADY_PAID",
                    )

                existing_open = await session.scalar(
                    select(PaymentAttemptRecord.id).where(
                        PaymentAttemptRecord.intent_id == intent.id,
                        PaymentAttemptRecord.status.in_(OPEN_ATTEMPT_STATUSES),
                    )
                )
                if existing_open is not None:
                    raise ConflictError(
                        "An open payment attempt already exists for this intent.",
                        code="OPEN_ATTEMPT_EXISTS",
                    )

                amount_irr = validate_irr_amount(
                    int(intent.amount_irr),
                    min_irr=adapter.min_amount_irr,
                    max_irr=adapter.max_amount_irr,
                )
                if adapter.provider_id == "nextpay":
                    sent_amount = convert_irr_to_irt(amount_irr)
                    unit = "IRT"
                else:
                    sent_amount = amount_irr
                    unit = "IRR"

                await self._circuit_breaker.ensure_closed(adapter.provider_id)

                attempt = PaymentAttemptRecord(
                    id=uuid.uuid4().hex,
                    intent_id=intent.id,
                    provider=adapter.provider_id,
                    merchant_alias=adapter.merchant_alias,
                    provider_token=None,
                    amount_irr=amount_irr,
                    sent_amount=sent_amount,
                    unit=unit,
                    status="created",
                    refunded_irr=0,
                    late_paid=False,
                    created_at=now,
                    updated_at=now,
                )
                session.add(attempt)
                try:
                    await session.commit()
                except IntegrityError as exc:
                    await session.rollback()
                    raise ConflictError(
                        "An open payment attempt already exists for this intent.",
                        code="OPEN_ATTEMPT_EXISTS",
                    ) from exc
                attempt_id = attempt.id
                intent_ref = intent.reference

            # Perform gateway HTTP I/O strictly outside any open DB transaction.
            callback_url = f"{self._callback_base_url}/{adapter.provider_id}"
            init_req = PaymentInitiationRequest(
                intent_id=intent_id,
                attempt_id=attempt_id,
                merchant_alias=adapter.merchant_alias,
                amount_irr=amount_irr,
                callback_url=callback_url,
                description=f"Intent {intent_ref}",
                order_ref=attempt_id,
            )
            try:
                init_res = await adapter.request_payment(init_req)
            except InvalidAmountError:
                async with self._session_factory() as session:
                    row = await session.get(PaymentAttemptRecord, attempt_id)
                    if row is not None and row.status == "created":
                        row.status = "failed"
                        row.updated_at = ensure_utc(self._clock.now())
                        await self._record_event(
                            session,
                            intent_id=intent_id,
                            attempt_id=attempt_id,
                            event_type="initiation_rejected",
                            provider=adapter.provider_id,
                            outcome="validation_error",
                        )
                        await session.commit()
                raise
            except PaymentProviderError as exc:
                await self._circuit_breaker.record_outcome(
                    adapter.provider_id,
                    success=False,
                    is_technical=exc.is_technical,
                )
                async with self._session_factory() as session:
                    row = await session.get(PaymentAttemptRecord, attempt_id)
                    if row is not None and row.status == "created":
                        row.status = "unknown" if exc.outcome_unknown else "failed"
                        ts = ensure_utc(self._clock.now())
                        row.updated_at = ts
                        if exc.outcome_unknown:
                            row.next_check_at = ts + self._reconcile_interval
                        await self._record_event(
                            session,
                            intent_id=intent_id,
                            attempt_id=attempt_id,
                            event_type="initiation_failed",
                            provider=adapter.provider_id,
                            outcome=row.status,
                            detail=exc.provider_code,
                        )
                        await session.commit()
                raise

            await self._circuit_breaker.record_outcome(
                adapter.provider_id, success=True, is_technical=True
            )
            ts = ensure_utc(self._clock.now())
            async with self._session_factory() as session:
                row = await session.get(PaymentAttemptRecord, attempt_id)
                if row is None:
                    raise NotFoundError("Payment attempt disappeared during initiation.")
                row.provider_token = str(init_res.provider_token)
                row.redirect_url = init_res.redirect_url
                row.sent_amount = int(init_res.sent_amount)
                row.unit = init_res.unit
                row.status = "pending"
                row.next_check_at = ts + self._reconcile_interval
                row.updated_at = ts
                try:
                    await self._record_event(
                        session,
                        intent_id=intent_id,
                        attempt_id=attempt_id,
                        event_type="payment_initiated",
                        provider=adapter.provider_id,
                        outcome="pending",
                    )
                    await session.commit()
                except IntegrityError as exc:
                    await session.rollback()
                    raise ConflictError(
                        "Duplicate provider token received from gateway.",
                        code="DUPLICATE_PROVIDER_TOKEN",
                    ) from exc
                return 200, _to_payment_schema(row).model_dump(mode="json", exclude_none=True)

        _status, payload, _replay = await self._idempotency.execute_with_idempotency(
            principal=f"user:{principal.user_id}",
            operation="post_intents_id_payments",
            key=idem_key,
            payload={"intent_id": intent_id, "provider": provider},
            handler=_handler,
        )
        return Payment.model_validate(payload)

    # --- 4. User intent status ---

    async def get_intent_status(
        self,
        principal: Principal,
        *,
        intent_id: str,
    ) -> Payment:
        async with self._session_factory() as session:
            intent = await session.get(PaymentIntentRecord, intent_id)
            if intent is None:
                raise NotFoundError("Payment intent not found.")
            if intent.subject != principal.user_id:
                raise ForbiddenError(
                    "You do not own this payment intent.",
                    code="FORBIDDEN",
                )
            attempt = await session.scalar(
                select(PaymentAttemptRecord)
                .where(PaymentAttemptRecord.intent_id == intent.id)
                .order_by(PaymentAttemptRecord.created_at.desc(), PaymentAttemptRecord.id.desc())
                .limit(1)
            )
            if attempt is None:
                raise NotFoundError("No payment attempt exists for this intent.")
            return _to_payment_schema(attempt)

    # --- 5. Public gateway callback (303 redirect stripping ALL provider params) ---

    async def handle_callback(
        self,
        *,
        provider: ProviderId,
        authority: str | None = None,
        status_param: str | None = None,
        trans_id: str | None = None,
        order_id: str | None = None,
        amount: str | None = None,
        track_id: str | None = None,
        success: str | None = None,
        lower_status: str | None = None,
        order_id_camel: str | None = None,
    ) -> str:
        """Process callback, verify strictly via DB amount, strip all provider params from URL."""
        del success, lower_status  # Callback flags are never trusted as proof of payment.
        provider_key = provider.strip().lower()
        adapter = self._providers.get(provider_key)
        if adapter is None:
            logger.warning("payment_callback_unknown_provider", extra={"provider": provider_key})
            return self._safe_result_location(None)

        if provider_key == "zarinpal":
            token = authority.strip() if authority else None
        elif provider_key == "zibal":
            raw_tid = str(track_id).strip() if track_id is not None else ""
            token = raw_tid if raw_tid else None
        else:
            token = trans_id.strip() if trans_id else None

        if not token:
            logger.warning("payment_callback_missing_token", extra={"provider": provider_key})
            return self._safe_result_location(None)

        async with self._session_factory() as session:
            attempt = await session.scalar(
                select(PaymentAttemptRecord).where(
                    PaymentAttemptRecord.provider == provider_key,
                    PaymentAttemptRecord.merchant_alias == adapter.merchant_alias,
                    PaymentAttemptRecord.provider_token == token,
                )
            )
            if attempt is None:
                logger.warning(
                    "payment_callback_attempt_not_found", extra={"provider": provider_key}
                )
                return self._safe_result_location(None)
            attempt_id = attempt.id
            intent_id = attempt.intent_id
            current_status = attempt.status
            expected_sent_amount = str(attempt.sent_amount)

        if current_status in _PAID_OR_REFUNDED_STATUSES:
            async with self._session_factory() as session:
                await self._record_event(
                    session,
                    intent_id=intent_id,
                    attempt_id=attempt_id,
                    event_type="callback_duplicate_ignored",
                    provider=provider_key,
                    outcome="paid_preserved",
                )
                await session.commit()
            return self._safe_result_location(intent_id)

        # Validate non-secret binding checks for NextPay and Zibal without logging raw params.
        if provider_key == "nextpay" and (
            (order_id is not None and order_id.strip() != attempt_id)
            or (amount is not None and amount.strip() != expected_sent_amount)
        ):
            logger.warning(
                "payment_callback_mismatch",
                extra={"provider": provider_key, "attempt_id": attempt_id},
            )
            async with self._session_factory() as session:
                row = await session.get(PaymentAttemptRecord, attempt_id)
                if row is not None and row.status not in _PAID_OR_REFUNDED_STATUSES:
                    row.status = "unknown"
                    row.updated_at = ensure_utc(self._clock.now())
                    row.next_check_at = row.updated_at + self._reconcile_interval
                await self._record_event(
                    session,
                    intent_id=intent_id,
                    attempt_id=attempt_id,
                    event_type="callback_mismatch",
                    provider=provider_key,
                    outcome="unknown",
                )
                await session.commit()
            return self._safe_result_location(intent_id)

        if (
            provider_key == "zibal"
            and order_id_camel is not None
            and order_id_camel.strip() != attempt_id
        ):
            logger.warning(
                "payment_callback_mismatch",
                extra={"provider": provider_key, "attempt_id": attempt_id},
            )
            async with self._session_factory() as session:
                row = await session.get(PaymentAttemptRecord, attempt_id)
                if row is not None and row.status not in _PAID_OR_REFUNDED_STATUSES:
                    row.status = "unknown"
                    row.updated_at = ensure_utc(self._clock.now())
                    row.next_check_at = row.updated_at + self._reconcile_interval
                await self._record_event(
                    session,
                    intent_id=intent_id,
                    attempt_id=attempt_id,
                    event_type="callback_mismatch",
                    provider=provider_key,
                    outcome="unknown",
                )
                await session.commit()
            return self._safe_result_location(intent_id)

        if (
            provider_key == "zarinpal"
            and status_param is not None
            and status_param.strip().upper() == "NOK"
        ):
            # Never trust unauthenticated callback query flags to cancel a pending attempt;
            # retain reconciliation polling until verified server-side with the provider.
            async with self._payment_lock(attempt_id), self._session_factory() as session:
                stmt = select(PaymentAttemptRecord).where(PaymentAttemptRecord.id == attempt_id)
                if _is_postgres(session):
                    stmt = stmt.with_for_update()
                row = await session.scalar(stmt)
                if row is not None and row.status not in _PAID_OR_REFUNDED_STATUSES:
                    now = ensure_utc(self._clock.now())
                    if row.next_check_at is None or ensure_utc(row.next_check_at) <= now:
                        row.next_check_at = now + self._reconcile_interval
                    row.updated_at = now
                    await self._record_event(
                        session,
                        intent_id=intent_id,
                        attempt_id=attempt_id,
                        event_type="callback_nok_pending_reconcile",
                        provider=provider_key,
                        outcome="reconcile_scheduled",
                    )
                    await session.commit()
            return self._safe_result_location(intent_id)

        # Always verify strictly using DB amount outside any open DB transaction.
        await self._verify_and_finalize_attempt(attempt_id, source="callback")
        return self._safe_result_location(intent_id)

    async def _verify_and_finalize_attempt(
        self,
        attempt_id: str,
        *,
        source: Literal["callback", "reconcile"],
    ) -> Payment:
        """Verify attempt strictly from DB values outside DB tx, then commit atomically."""
        async with self._session_factory() as session:
            attempt = await session.get(PaymentAttemptRecord, attempt_id)
            if attempt is None:
                raise NotFoundError("Payment attempt not found.")
            if attempt.status in _PAID_OR_REFUNDED_STATUSES or not attempt.provider_token:
                return _to_payment_schema(attempt)
            verify_req = PaymentVerifyRequest(
                attempt_id=attempt.id,
                merchant_alias=attempt.merchant_alias,
                provider_token=attempt.provider_token,
                amount_irr=int(attempt.amount_irr),
                initiated_at=ensure_utc(attempt.created_at),
                paid_at=ensure_utc(attempt.paid_at) if attempt.paid_at is not None else None,
            )
            provider_key = attempt.provider

        adapter = self._get_adapter(provider_key)
        # Note: verify & reconcile intentionally BYPASS the circuit breaker.
        try:
            verify_res = await adapter.verify_payment(verify_req)
        except Exception as exc:
            logger.warning(
                "payment_verify_exception",
                extra={
                    "provider": provider_key,
                    "attempt_id": attempt_id,
                    "error_type": type(exc).__name__,
                },
            )
            verify_res = PaymentVerifyResult(
                status="unknown",
                message="Verification failed with unexpected error.",
            )

        if verify_res.status == "unknown":
            await self._circuit_breaker.record_outcome(
                provider_key, success=False, is_technical=True
            )
        elif verify_res.status in ("verified", "already_verified"):
            await self._circuit_breaker.record_outcome(
                provider_key, success=True, is_technical=True
            )

        return await self._apply_verify_result(
            attempt_id=attempt_id,
            source=source,
            verify_res=verify_res,
        )

    async def _apply_verify_result(
        self,
        *,
        attempt_id: str,
        source: Literal["callback", "reconcile"],
        verify_res: PaymentVerifyResult,
    ) -> Payment:
        async with self._payment_lock(attempt_id), self._session_factory() as session:
            stmt = select(PaymentAttemptRecord).where(PaymentAttemptRecord.id == attempt_id)
            if _is_postgres(session):
                stmt = stmt.with_for_update()
            row = await session.scalar(stmt)
            if row is None:
                raise NotFoundError("Payment attempt not found.")
            if row.status in _PAID_OR_REFUNDED_STATUSES:
                await self._record_event(
                    session,
                    intent_id=row.intent_id,
                    attempt_id=row.id,
                    event_type=f"{source}_duplicate_preserved",
                    provider=row.provider,
                    outcome="paid_preserved",
                )
                await session.commit()
                return _to_payment_schema(row)

            now = ensure_utc(self._clock.now())
            if verify_res.status == "verified":
                if (
                    verify_res.verified_amount_irr is not None
                    and verify_res.verified_amount_irr != int(row.amount_irr)
                ):
                    row.status = "unknown"
                    row.next_check_at = now + self._reconcile_interval
                    row.updated_at = now
                    await self._record_event(
                        session,
                        intent_id=row.intent_id,
                        attempt_id=row.id,
                        event_type="amount_mismatch",
                        provider=row.provider,
                        outcome="unknown",
                    )
                    await session.commit()
                    return _to_payment_schema(row)

                intent = await session.get(PaymentIntentRecord, row.intent_id)
                if intent is None:
                    raise NotFoundError("Payment intent not found.")
                late_paid = now > ensure_utc(intent.expires_at)
                row.status = "paid"
                row.reference = verify_res.reference
                row.paid_at = row.paid_at or now
                row.verified_at = now
                row.next_check_at = None
                row.late_paid = late_paid
                row.updated_at = now

                topic = "payment.late_paid" if late_paid else "payment.paid"
                await self._outbox.publish(
                    session,
                    topic=topic,
                    aggregate="payment",
                    resource_id=row.id,
                    data={
                        "intent_id": row.intent_id,
                        "payment_id": row.id,
                        "provider": row.provider,
                        "reference": row.reference,
                        "issuer": intent.issuer,
                        "subject": intent.subject,
                        "intent_reference": intent.reference,
                        "amount_irr": int(row.amount_irr),
                        "late_paid": late_paid,
                    },
                    occurred_at=now,
                )
                await self._record_event(
                    session,
                    intent_id=row.intent_id,
                    attempt_id=row.id,
                    event_type=f"{source}_verified",
                    provider=row.provider,
                    outcome="late_paid" if late_paid else "paid",
                )
                await session.commit()
                return _to_payment_schema(row)

            if verify_res.status == "already_verified":
                # Code 101 / 201: never grant blindly without an existing local receipt.
                row.status = "unknown"
                row.next_check_at = now + self._reconcile_interval
                row.updated_at = now
                await self._record_event(
                    session,
                    intent_id=row.intent_id,
                    attempt_id=row.id,
                    event_type="already_verified_missing_local_receipt",
                    provider=row.provider,
                    outcome="unknown",
                    detail=verify_res.raw_code,
                )
                await session.commit()
                return _to_payment_schema(row)

            if verify_res.status == "expired_window":
                logger.warning(
                    "nextpay_verify_deadline_exceeded",
                    extra={"provider": row.provider, "attempt_id": row.id},
                )
                row.status = "unknown"
                row.next_check_at = None
                row.updated_at = now
                await self._record_event(
                    session,
                    intent_id=row.intent_id,
                    attempt_id=row.id,
                    event_type="nextpay_verify_deadline_exceeded",
                    provider=row.provider,
                    outcome="unknown",
                    detail=verify_res.raw_code,
                )
                await session.commit()
                return _to_payment_schema(row)

            if verify_res.status == "unknown":
                row.status = "unknown"
                row.next_check_at = now + self._reconcile_interval
                row.updated_at = now
                await self._record_event(
                    session,
                    intent_id=row.intent_id,
                    attempt_id=row.id,
                    event_type=f"{source}_verify_unknown",
                    provider=row.provider,
                    outcome="unknown",
                    detail=verify_res.raw_code,
                )
                await session.commit()
                return _to_payment_schema(row)

            row.status = "cancelled" if verify_res.status == "cancelled" else "failed"
            row.next_check_at = None
            row.updated_at = now
            await self._record_event(
                session,
                intent_id=row.intent_id,
                attempt_id=row.id,
                event_type=f"{source}_verify_{row.status}",
                provider=row.provider,
                outcome=row.status,
                detail=verify_res.raw_code,
            )
            await session.commit()
            return _to_payment_schema(row)

    # --- 6. Reconciliation scheduler helper (every 60s) ---

    async def reconcile_pending_attempts(self, *, batch_size: int = 50) -> dict[str, int]:
        """Reconcile due pending/verifying/unknown attempts and alert on overdue deadlines."""
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1.")
        now = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            stmt = (
                select(PaymentAttemptRecord)
                .where(
                    PaymentAttemptRecord.status.in_(_RECONCILABLE_STATUSES),
                    or_(
                        PaymentAttemptRecord.next_check_at.is_(None),
                        PaymentAttemptRecord.next_check_at <= now,
                    ),
                )
                .order_by(
                    PaymentAttemptRecord.created_at.asc(),
                    PaymentAttemptRecord.id.asc(),
                )
                .limit(batch_size)
            )
            rows = list((await session.scalars(stmt)).all())

        checked = 0
        paid = 0
        overdue_alerts = 0
        nextpay_deadline_alerts = 0
        for row in rows:
            checked += 1
            age = now - ensure_utc(row.created_at)
            if age > _PENDING_ALERT_AFTER:
                overdue_alerts += 1
                logger.warning(
                    "payment_pending_overdue_alert",
                    extra={"provider": row.provider, "attempt_id": row.id},
                )
            if row.provider == "nextpay" and age > NEXTPAY_VERIFY_DEADLINE:
                nextpay_deadline_alerts += 1
                logger.warning(
                    "nextpay_verify_deadline_alert",
                    extra={"provider": row.provider, "attempt_id": row.id},
                )
            updated = await self._verify_and_finalize_attempt(row.id, source="reconcile")
            if updated.status in _PAID_OR_REFUNDED_STATUSES:
                paid += 1

        return {
            "checked": checked,
            "paid": paid,
            "overdue_alerts": overdue_alerts,
            "nextpay_deadline_alerts": nextpay_deadline_alerts,
        }

    # --- 7. Admin payments list / detail / manual reconcile ---

    async def list_payments(
        self,
        *,
        search: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> PaymentPage:
        stmt: Select[Any] = select(PaymentAttemptRecord)
        if status is not None and status.strip():
            stmt = stmt.where(PaymentAttemptRecord.status == status.strip())
        if search is not None and search.strip():
            pattern = f"%{_escape_like(search.strip())}%"
            stmt = stmt.where(
                or_(
                    PaymentAttemptRecord.id.ilike(pattern, escape="\\"),
                    PaymentAttemptRecord.intent_id.ilike(pattern, escape="\\"),
                    PaymentAttemptRecord.provider.ilike(pattern, escape="\\"),
                    PaymentAttemptRecord.reference.ilike(pattern, escape="\\"),
                )
            )
        paginated, eff_limit = apply_keyset_pagination(
            stmt,
            created_at_col=PaymentAttemptRecord.created_at,
            id_col=PaymentAttemptRecord.id,
            cursor=cursor,
            limit=limit,
            default_limit=DEFAULT_PAGE_LIMIT,
            max_limit=MAX_PAGE_LIMIT,
            descending=True,
        )
        async with self._session_factory() as session:
            rows = list((await session.scalars(paginated)).all())
        items, next_cursor, _has_more = build_cursor_page(
            rows,
            limit=eff_limit,
            key_getter=lambda r: (ensure_utc(r.created_at), r.id),
        )
        return PaymentPage(
            items=[_to_payment_schema(r) for r in items],
            next_cursor=next_cursor,
        )

    async def get_payment(self, payment_id: str) -> Payment:
        async with self._session_factory() as session:
            row = await session.get(PaymentAttemptRecord, payment_id)
            if row is None:
                raise NotFoundError("Payment not found.")
            return _to_payment_schema(row)

    async def reconcile_payment(
        self,
        principal: Principal,
        *,
        payment_id: str,
        idempotency_key: str,
    ) -> Payment:
        idem_key = _validate_idempotency_key(idempotency_key)

        async def _handler() -> tuple[int, dict[str, Any]]:
            result = await self._verify_and_finalize_attempt(payment_id, source="reconcile")
            await self._audit_event(
                actor_id=principal.user_id,
                action="post_admin_payments_id_reconcile",
                resource_type="payment",
                resource_id=payment_id,
                outcome="ok",
                metadata={"status": result.status},
            )
            return 200, result.model_dump(mode="json", exclude_none=True)

        _status, payload, _replay = await self._idempotency.execute_with_idempotency(
            principal=f"admin:{principal.user_id}",
            operation="post_admin_payments_id_reconcile",
            key=idem_key,
            payload={"payment_id": payment_id},
            handler=_handler,
        )
        return Payment.model_validate(payload)

    # --- 8. Two-person MFA refunds (SC-09, SC-11, HITL A4) ---

    async def request_refund(
        self,
        principal: Principal,
        *,
        payment_id: str,
        amount: int,
        reason: str,
        code: str,
        idempotency_key: str,
    ) -> Refund:
        idem_key = _validate_idempotency_key(idempotency_key)
        validated_amount = validate_irr_amount(amount)
        clean_reason = reason.strip()
        if not clean_reason:
            raise ValidationAppError("Refund reason must be non-empty.")

        async def _handler() -> tuple[int, dict[str, Any]]:
            await self._verify_fresh_mfa(
                principal, code, action="post_admin_payments_id_refunds"
            )
            now = ensure_utc(self._clock.now())
            async with self._payment_lock(payment_id), self._session_factory() as session:
                stmt = select(PaymentAttemptRecord).where(PaymentAttemptRecord.id == payment_id)
                if _is_postgres(session):
                    stmt = stmt.with_for_update()
                attempt = await session.scalar(stmt)
                if attempt is None:
                    raise NotFoundError("Payment not found.")
                if attempt.status not in _REFUNDABLE_STATUSES:
                    raise ConflictError(
                        "Payment is not in a refundable state.",
                        code="PAYMENT_NOT_REFUNDABLE",
                    )

                reserved_sum = int(
                    (
                        await session.scalar(
                            select(func.coalesce(func.sum(RefundRecord.amount_irr), 0)).where(
                                RefundRecord.payment_id == payment_id,
                                RefundRecord.status.in_(ACTIVE_REFUND_STATUSES),
                            )
                        )
                    )
                    or 0
                )
                if reserved_sum + validated_amount > int(attempt.amount_irr):
                    raise ConflictError(
                        "Requested refund exceeds remaining paid amount.",
                        code="REFUND_EXCEEDS_PAID",
                    )

                refund = RefundRecord(
                    id=uuid.uuid4().hex,
                    payment_id=payment_id,
                    amount_irr=validated_amount,
                    status="requested",
                    reason=redact_string(clean_reason)[:512],
                    requested_by=principal.user_id,
                    created_at=now,
                    updated_at=now,
                )
                session.add(refund)
                if attempt.status in ("paid", "partially_refunded"):
                    attempt.status = "refund_pending"
                    attempt.updated_at = now
                await session.flush()
                await self._record_event(
                    session,
                    intent_id=attempt.intent_id,
                    attempt_id=attempt.id,
                    event_type="refund_requested",
                    provider=attempt.provider,
                    outcome="requested",
                    metadata={"refund_id": refund.id, "amount_irr": validated_amount},
                )
                await self._audit_event(
                    actor_id=principal.user_id,
                    action="post_admin_payments_id_refunds",
                    resource_type="refund",
                    resource_id=refund.id,
                    outcome="ok",
                    metadata={"payment_id": payment_id, "amount_irr": validated_amount},
                    session=session,
                )
                await session.commit()
                return 200, _to_refund_schema(refund).model_dump(mode="json")

        _status, payload, _replay = await self._idempotency.execute_with_idempotency(
            principal=f"admin:{principal.user_id}",
            operation="post_admin_payments_id_refunds",
            key=idem_key,
            payload={
                "payment_id": payment_id,
                "amount": validated_amount,
                "reason": clean_reason,
            },
            handler=_handler,
        )
        return Refund.model_validate(payload)

    async def list_refunds(
        self,
        *,
        search: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> RefundPage:
        stmt: Select[Any] = select(RefundRecord)
        if status is not None and status.strip():
            stmt = stmt.where(RefundRecord.status == status.strip())
        if search is not None and search.strip():
            pattern = f"%{_escape_like(search.strip())}%"
            stmt = stmt.where(
                or_(
                    RefundRecord.id.ilike(pattern, escape="\\"),
                    RefundRecord.payment_id.ilike(pattern, escape="\\"),
                    RefundRecord.provider_ref.ilike(pattern, escape="\\"),
                )
            )
        paginated, eff_limit = apply_keyset_pagination(
            stmt,
            created_at_col=RefundRecord.created_at,
            id_col=RefundRecord.id,
            cursor=cursor,
            limit=limit,
            default_limit=DEFAULT_PAGE_LIMIT,
            max_limit=MAX_PAGE_LIMIT,
            descending=True,
        )
        async with self._session_factory() as session:
            rows = list((await session.scalars(paginated)).all())
        items, next_cursor, _has_more = build_cursor_page(
            rows,
            limit=eff_limit,
            key_getter=lambda r: (ensure_utc(r.created_at), r.id),
        )
        return RefundPage(
            items=[_to_refund_schema(r) for r in items],
            next_cursor=next_cursor,
        )

    async def decide_refund(
        self,
        principal: Principal,
        *,
        refund_id: str,
        decision: RefundDecision,
        code: str,
        reason: str,
        idempotency_key: str,
    ) -> Refund:
        idem_key = _validate_idempotency_key(idempotency_key)
        clean_reason = reason.strip()
        if not clean_reason:
            raise ValidationAppError("Decision reason must be non-empty.")

        async def _handler() -> tuple[int, dict[str, Any]]:
            await self._verify_fresh_mfa(
                principal, code, action="post_admin_refunds_id_decision"
            )
            async with self._session_factory() as session:
                lookup = await session.get(RefundRecord, refund_id)
                if lookup is None:
                    raise NotFoundError("Refund not found.")
                payment_id = lookup.payment_id

            now = ensure_utc(self._clock.now())
            refund_req: PaymentRefundRequest | None = None
            provider_key = ""
            async with self._payment_lock(payment_id), self._session_factory() as session:
                p_stmt = select(PaymentAttemptRecord).where(PaymentAttemptRecord.id == payment_id)
                r_stmt = select(RefundRecord).where(RefundRecord.id == refund_id)
                if _is_postgres(session):
                    p_stmt = p_stmt.with_for_update()
                    r_stmt = r_stmt.with_for_update()
                attempt = await session.scalar(p_stmt)
                refund = await session.scalar(r_stmt)
                if attempt is None or refund is None:
                    raise NotFoundError("Refund or payment not found.")

                if refund.requested_by == principal.user_id:
                    await self._audit_event(
                        actor_id=principal.user_id,
                        action="post_admin_refunds_id_decision",
                        resource_type="refund",
                        resource_id=refund.id,
                        outcome="denied",
                        reason="self_approval_forbidden",
                        session=session,
                    )
                    await session.commit()
                    raise ForbiddenError(
                        "Requester cannot approve or reject their own refund.",
                        code="SELF_APPROVAL_FORBIDDEN",
                    )

                if refund.status == "unknown":
                    raise ConflictError(
                        "Blind retry on an unknown refund outcome is forbidden.",
                        code="REFUND_UNKNOWN_NO_RETRY",
                    )
                if refund.status != "requested":
                    raise ConflictError(
                        f"Refund in status '{refund.status}' cannot be decided.",
                        code="REFUND_INVALID_STATE",
                    )

                refund.approved_by = principal.user_id
                refund.decision_reason = redact_string(clean_reason)[:512]
                refund.decided_at = now
                refund.updated_at = now

                if decision == "reject":
                    refund.status = "rejected"
                    other_open = int(
                        (
                            await session.scalar(
                                select(func.count(RefundRecord.id)).where(
                                    RefundRecord.payment_id == payment_id,
                                    RefundRecord.id != refund.id,
                                    RefundRecord.status.in_(
                                        (
                                            "requested",
                                            "approved",
                                            "submitted",
                                            "unknown",
                                            "manual_required",
                                        )
                                    ),
                                )
                            )
                        )
                        or 0
                    )
                    attempt.status = _recompute_attempt_status_after_refund(
                        amount_irr=int(attempt.amount_irr),
                        refunded_irr=int(attempt.refunded_irr),
                        has_other_open_refunds=other_open > 0,
                    )
                    attempt.updated_at = now
                    await self._record_event(
                        session,
                        intent_id=attempt.intent_id,
                        attempt_id=attempt.id,
                        event_type="refund_rejected",
                        provider=attempt.provider,
                        outcome="rejected",
                        metadata={"refund_id": refund.id},
                    )
                    await self._audit_event(
                        actor_id=principal.user_id,
                        action="post_admin_refunds_id_decision",
                        resource_type="refund",
                        resource_id=refund.id,
                        outcome="ok",
                        metadata={"decision": "reject"},
                        session=session,
                    )
                    await session.commit()
                    return 200, _to_refund_schema(refund).model_dump(mode="json")

                # Re-verify total active/completed refunds <= paid under lock.
                active_total = int(
                    (
                        await session.scalar(
                            select(func.coalesce(func.sum(RefundRecord.amount_irr), 0)).where(
                                RefundRecord.payment_id == payment_id,
                                RefundRecord.status.in_(ACTIVE_REFUND_STATUSES),
                            )
                        )
                    )
                    or 0
                )
                if active_total > int(attempt.amount_irr):
                    raise ConflictError(
                        "Approved refunds exceed paid amount.",
                        code="REFUND_EXCEEDS_PAID",
                    )

                # Commit `submitted` state before performing external provider I/O.
                refund.status = "submitted"
                attempt.status = "refund_pending"
                attempt.updated_at = now
                await session.commit()

                provider_key = attempt.provider
                refund_req = PaymentRefundRequest(
                    refund_id=refund.id,
                    payment_id=attempt.id,
                    merchant_alias=attempt.merchant_alias,
                    provider_token=attempt.provider_token or "",
                    amount_irr=int(refund.amount_irr),
                    verified_at=(
                        ensure_utc(attempt.verified_at)
                        if attempt.verified_at is not None
                        else None
                    ),
                    reason=refund.reason,
                )

            assert refund_req is not None
            adapter = self._providers.get(provider_key)
            if isinstance(adapter, RefundCapableAdapter) and refund_req.provider_token:
                try:
                    refund_res = await adapter.refund_payment(refund_req)
                except Exception as exc:
                    logger.warning(
                        "payment_refund_exception",
                        extra={
                            "provider": provider_key,
                            "refund_id": refund_req.refund_id,
                            "error_type": type(exc).__name__,
                        },
                    )
                    refund_res = PaymentRefundResult(
                        status="unknown",
                        message="Refund outcome unknown due to provider error.",
                    )
            else:
                refund_res = PaymentRefundResult(
                    status="manual_required",
                    raw_code="MANUAL_REFUND_MODE",
                    message="Automated refund is disabled for this provider; manual ops required.",
                )

            done_at = ensure_utc(self._clock.now())
            async with self._payment_lock(payment_id), self._session_factory() as session:
                p_stmt = select(PaymentAttemptRecord).where(PaymentAttemptRecord.id == payment_id)
                r_stmt = select(RefundRecord).where(RefundRecord.id == refund_id)
                if _is_postgres(session):
                    p_stmt = p_stmt.with_for_update()
                    r_stmt = r_stmt.with_for_update()
                attempt = await session.scalar(p_stmt)
                refund = await session.scalar(r_stmt)
                if attempt is None or refund is None:
                    raise NotFoundError("Refund or payment not found.")

                refund.updated_at = done_at
                if refund_res.status == "completed":
                    refund.status = "completed"
                    refund.provider_ref = refund_res.provider_ref
                    attempt.refunded_irr = int(attempt.refunded_irr) + int(refund.amount_irr)
                    other_open = int(
                        (
                            await session.scalar(
                                select(func.count(RefundRecord.id)).where(
                                    RefundRecord.payment_id == payment_id,
                                    RefundRecord.id != refund.id,
                                    RefundRecord.status.in_(
                                        (
                                            "requested",
                                            "approved",
                                            "submitted",
                                            "unknown",
                                            "manual_required",
                                        )
                                    ),
                                )
                            )
                        )
                        or 0
                    )
                    attempt.status = _recompute_attempt_status_after_refund(
                        amount_irr=int(attempt.amount_irr),
                        refunded_irr=int(attempt.refunded_irr),
                        has_other_open_refunds=other_open > 0,
                    )
                    attempt.updated_at = done_at
                    await self._outbox.publish(
                        session,
                        topic="payment.refund_completed",
                        aggregate="payment",
                        resource_id=attempt.id,
                        data={
                            "payment_id": attempt.id,
                            "intent_id": attempt.intent_id,
                            "refund_id": refund.id,
                            "amount_irr": int(refund.amount_irr),
                            "provider_ref": refund.provider_ref,
                        },
                        occurred_at=done_at,
                    )
                elif refund_res.status == "submitted":
                    refund.status = "submitted"
                    refund.provider_ref = refund_res.provider_ref
                elif refund_res.status == "unknown":
                    refund.status = "unknown"
                else:
                    refund.status = "manual_required"
                    await self._outbox.publish(
                        session,
                        topic="payment.refund_manual_required",
                        aggregate="payment",
                        resource_id=attempt.id,
                        data={
                            "payment_id": attempt.id,
                            "intent_id": attempt.intent_id,
                            "refund_id": refund.id,
                            "amount_irr": int(refund.amount_irr),
                            "reason_code": refund_res.raw_code,
                        },
                        occurred_at=done_at,
                    )

                await self._record_event(
                    session,
                    intent_id=attempt.intent_id,
                    attempt_id=attempt.id,
                    event_type=f"refund_{refund.status}",
                    provider=attempt.provider,
                    outcome=refund.status,
                    detail=refund_res.raw_code,
                    metadata={"refund_id": refund.id},
                )
                await self._audit_event(
                    actor_id=principal.user_id,
                    action="post_admin_refunds_id_decision",
                    resource_type="refund",
                    resource_id=refund.id,
                    outcome="ok",
                    metadata={"decision": "approve", "status": refund.status},
                    session=session,
                )
                await session.commit()
                return 200, _to_refund_schema(refund).model_dump(mode="json")

        _status, payload, _replay = await self._idempotency.execute_with_idempotency(
            principal=f"admin:{principal.user_id}",
            operation="post_admin_refunds_id_decision",
            key=idem_key,
            payload={"refund_id": refund_id, "decision": decision, "reason": clean_reason},
            handler=_handler,
        )
        return Refund.model_validate(payload)


__all__ = ["BillingService"]
