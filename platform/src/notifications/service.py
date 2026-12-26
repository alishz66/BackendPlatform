"""NotificationService, SQL bounce suppression, read port, and DirectOtpDeliveryAdapter."""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import Select, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.idempotency import IdempotencyService
from identity.models import IdentityRecord, UserRecord
from notifications.models import (
    EmailSuppressionRecord,
    NotificationRecord,
    hash_email_for_suppression,
)
from notifications.schemas import (
    Notice,
    NotificationChannel,
    NotificationsConfig,
    RecipientContact,
    VerifiedRecipientPort,
)
from platform_access.policy import ServicePrincipal
from platform_core.clock import Clock, SystemClock, ensure_utc, format_rfc3339
from platform_core.errors import (
    AppError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationAppError,
)
from platform_core.ports import NotificationsReadPort
from platform_db.pagination import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    apply_keyset_pagination,
    build_cursor_page,
)
from platform_identity.normalize import mask_email, normalize_email
from platform_notifications.smsir import SmsAdapter
from platform_notifications.smtp import BounceSuppressionPort, EmailAdapter
from platform_notifications.templates import (
    DEFAULT_TEMPLATE_REGISTRY,
    TemplateError,
    TemplateRegistry,
)

logger = logging.getLogger("notifications.service")

_ACTIVE_BUDGET_STATUSES: tuple[str, ...] = ("pending", "sent")
_MAX_IDEMPOTENCY_KEY_LEN = 256


def _validate_idempotency_key(key: str | None) -> str:
    if key is None:
        raise ValidationAppError("Idempotency-Key header is required.", code="MISSING_HEADER")
    cleaned = key.strip()
    if not cleaned or len(cleaned) > _MAX_IDEMPOTENCY_KEY_LEN:
        raise ValidationAppError(
            "Idempotency-Key must be between 1 and 256 characters.",
            code="INVALID_IDEMPOTENCY_KEY",
        )
    return cleaned


class SqlBounceSuppressionStore(BounceSuppressionPort):
    """Database-backed permanent email bounce suppression list using SHA-256 hashes."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._clock: Clock = clock or SystemClock()

    async def is_suppressed(self, email: str) -> bool:
        email_hash = hash_email_for_suppression(email)
        async with self._session_factory() as session:
            existing = await session.get(EmailSuppressionRecord, email_hash)
            return existing is not None

    async def record_bounce(
        self,
        *,
        email: str,
        reason: str,
        provider_code: str | None = None,
    ) -> None:
        normalized = normalize_email(email)
        email_hash = hash_email_for_suppression(normalized)
        masked = mask_email(normalized)
        now = ensure_utc(self._clock.now())
        safe_reason = reason.strip()[:64] or "permanent_bounce"
        safe_code = provider_code.strip()[:32] if provider_code else None

        try:
            async with self._session_factory() as session:
                existing = await session.get(EmailSuppressionRecord, email_hash)
                if existing is not None:
                    existing.reason = safe_reason
                    existing.provider_code = safe_code
                    existing.bounced_at = now
                    existing.updated_at = now
                else:
                    session.add(
                        EmailSuppressionRecord(
                            email_hash=email_hash,
                            email_masked=masked,
                            reason=safe_reason,
                            provider_code=safe_code,
                            bounced_at=now,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                await session.commit()
        except IntegrityError:
            async with self._session_factory() as session:
                await session.execute(
                    update(EmailSuppressionRecord)
                    .where(EmailSuppressionRecord.email_hash == email_hash)
                    .values(
                        reason=safe_reason,
                        provider_code=safe_code,
                        bounced_at=now,
                        updated_at=now,
                    )
                )
                await session.commit()


class SqlVerifiedRecipientAdapter(VerifiedRecipientPort):
    """Default VerifiedRecipientPort querying `users` and verified `identities` rows."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def get_verified_contact(self, recipient_id: str) -> RecipientContact | None:
        clean_id = recipient_id.strip()
        if not clean_id:
            return None
        async with self._session_factory() as session:
            user = await session.get(UserRecord, clean_id)
            if user is None:
                return None
            identities = list(
                (
                    await session.scalars(
                        select(IdentityRecord).where(
                            IdentityRecord.user_id == clean_id,
                            IdentityRecord.verified_at.is_not(None),
                        )
                    )
                ).all()
            )
            email: str | None = None
            mobile: str | None = None
            for ident in identities:
                if ident.kind == "email" and email is None:
                    email = ident.value
                elif ident.kind == "mobile" and mobile is None:
                    mobile = ident.value
            return RecipientContact(
                user_id=user.id,
                email=email,
                email_verified=email is not None,
                mobile=mobile,
                mobile_verified=mobile is not None,
            )


class DirectOtpDeliveryAdapter:
    """Direct internal OtpDeliveryPort bypassing generic HTTP history and logs (SC-18).

    Raw OTP codes are handed straight to SMS.ir or SMTP adapters and are NEVER written
    to the ``notifications`` table or application logs.
    """

    def __init__(
        self,
        *,
        sms_adapter: SmsAdapter,
        email_adapter: EmailAdapter,
        templates: TemplateRegistry = DEFAULT_TEMPLATE_REGISTRY,
        app_name: str = "BackendPlatform",
    ) -> None:
        self._sms_adapter = sms_adapter
        self._email_adapter = email_adapter
        self._templates = templates
        self._app_name = app_name

    async def send_otp(
        self,
        *,
        target: str,
        channel: str,
        purpose: str,
        code: str,
        challenge_id: str,
    ) -> None:
        # Never log code, target, or challenge_id; never write to notifications table.
        del purpose, challenge_id
        normalized_channel = channel.strip().lower()
        variables = {"CODE": code, "APP_NAME": self._app_name}

        if normalized_channel in ("sms", "mobile"):
            rendered_sms = self._templates.render_sms(
                "login_otp",
                variables,
                for_internal_api=False,
            )
            sms_result = await self._sms_adapter.send_verify(
                mobile=target,
                template_id=rendered_sms.sms_ir_template_id,
                parameters=rendered_sms.parameters,
            )
            if not sms_result.accepted:
                raise ServiceUnavailableError(
                    "OTP delivery failed.",
                    code="OTP_DELIVERY_FAILED",
                )
            return

        if normalized_channel == "email":
            rendered_email = self._templates.render_email(
                "login_otp",
                variables,
                for_internal_api=False,
            )
            email_result = await self._email_adapter.send_email(
                to_email=target,
                rendered=rendered_email,
            )
            if not email_result.accepted:
                raise ServiceUnavailableError(
                    "OTP delivery failed.",
                    code="OTP_DELIVERY_FAILED",
                )
            return

        raise ValidationAppError(
            "Unsupported OTP delivery channel.",
            code="UNSUPPORTED_OTP_CHANNEL",
        )


class NotificationService(NotificationsReadPort):
    """Core service for POST /internal/notifications and NotificationsReadPort."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        idempotency: IdempotencyService,
        recipients: VerifiedRecipientPort,
        sms_adapter: SmsAdapter,
        email_adapter: EmailAdapter,
        suppression: BounceSuppressionPort | None = None,
        templates: TemplateRegistry = DEFAULT_TEMPLATE_REGISTRY,
        config: NotificationsConfig | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._idempotency = idempotency
        self._recipients = recipients
        self._sms_adapter = sms_adapter
        self._email_adapter = email_adapter
        self._clock: Clock = clock or SystemClock()
        self._suppression: BounceSuppressionPort = (
            suppression
            if suppression is not None
            else SqlBounceSuppressionStore(session_factory, clock=self._clock)
        )
        self._templates = templates
        self._config = config or NotificationsConfig()

    async def send_internal_notification(
        self,
        principal: ServicePrincipal,
        *,
        recipient_id: str,
        template_id: str,
        channel: NotificationChannel,
        idempotency_key: str,
    ) -> Notice:
        """Send an allowlisted internal notification with idempotency, budgets, and push gate."""
        norm_key = _validate_idempotency_key(idempotency_key)

        # D-07 / SC-18: push channel is deterministically gated when disabled.
        if channel == "push":
            if not self._config.push_adapter_enabled:
                raise ServiceUnavailableError(
                    "Push notification channel is disabled.",
                    code="CHANNEL_DISABLED",
                )
            raise ServiceUnavailableError(
                "Push notification adapter is not configured.",
                code="CHANNEL_DISABLED",
            )

        try:
            self._templates.require(template_id, channel=channel, for_internal_api=True)
        except TemplateError as exc:
            raise ValidationAppError(
                "Template is not allowed for this channel.",
                code="INVALID_TEMPLATE",
            ) from exc

        payload = {
            "recipient_id": recipient_id,
            "template_id": template_id,
            "channel": channel,
        }

        async def _execute() -> tuple[int, dict[str, Any]]:
            notice = await self._dispatch_notification(
                recipient_id=recipient_id,
                template_id=template_id,
                channel=channel,
            )
            return 200, notice.model_dump(mode="json")

        _status, response_json, _replayed = await self._idempotency.execute_with_idempotency(
            principal=f"service:{principal.service_id}",
            operation="post_internal_notifications",
            key=norm_key,
            payload=payload,
            handler=_execute,
        )
        return Notice.model_validate(response_json)

    async def _dispatch_notification(
        self,
        *,
        recipient_id: str,
        template_id: str,
        channel: NotificationChannel,
    ) -> Notice:
        contact = await self._recipients.get_verified_contact(recipient_id)
        if contact is None:
            raise NotFoundError("Recipient not found.", code="NOT_FOUND")

        target_value = self._extract_verified_target(contact, channel=channel)
        now = ensure_utc(self._clock.now())
        notice_id = uuid.uuid4().hex

        if channel == "email" and await self._suppression.is_suppressed(target_value):
            record = NotificationRecord(
                id=notice_id,
                app_id=self._config.app_id,
                recipient_id=recipient_id,
                template_id=template_id,
                channel=channel,
                provider=self._email_adapter.provider_name,
                status="suppressed",
                cost_irr=0,
                error_code="EMAIL_SUPPRESSED",
                created_at=now,
                updated_at=now,
            )
            async with self._session_factory() as session:
                session.add(record)
                await session.commit()
            return Notice(
                id=record.id,
                channel=record.channel,
                status=record.status,
                created_at=now,
            )

        estimated_cost = (
            self._config.sms_default_cost_irr
            if channel == "sms"
            else self._config.email_default_cost_irr
        )
        provider_name = (
            self._sms_adapter.provider_name
            if channel == "sms"
            else self._email_adapter.provider_name
        )

        # Short TX: enforce hourly/daily volume & cost budget and reserve pending row.
        await self._check_budget_and_reserve(
            notice_id=notice_id,
            recipient_id=recipient_id,
            template_id=template_id,
            channel=channel,
            provider_name=provider_name,
            estimated_cost=estimated_cost,
            now=now,
        )

        # External provider I/O executes strictly outside any open DB transaction.
        try:
            if channel == "sms":
                rendered_sms = self._templates.render_sms(
                    template_id,
                    {"APP_NAME": self._config.app_name},
                    for_internal_api=True,
                )
                sms_res = await self._sms_adapter.send_verify(
                    mobile=target_value,
                    template_id=rendered_sms.sms_ir_template_id,
                    parameters=rendered_sms.parameters,
                )
                final_status = "sent" if sms_res.accepted else "failed"
                final_provider = sms_res.provider
                final_msg_id = sms_res.provider_message_id
                final_cost = max(0, sms_res.cost_irr) if sms_res.accepted else 0
                final_error = None if sms_res.accepted else sms_res.error_code
            else:
                rendered_email = self._templates.render_email(
                    template_id,
                    {"APP_NAME": self._config.app_name},
                    for_internal_api=True,
                )
                email_res = await self._email_adapter.send_email(
                    to_email=target_value,
                    rendered=rendered_email,
                )
                if email_res.accepted:
                    final_status = "sent"
                elif email_res.error_code == "EMAIL_SUPPRESSED":
                    final_status = "suppressed"
                else:
                    final_status = "failed"
                if email_res.permanent_bounce and email_res.error_code == "EMAIL_PERMANENT_BOUNCE":
                    await self._suppression.record_bounce(
                        email=target_value,
                        reason="provider_permanent_bounce",
                        provider_code=email_res.error_code,
                    )
                final_provider = email_res.provider
                final_msg_id = email_res.provider_message_id
                final_cost = max(0, email_res.cost_irr) if email_res.accepted else 0
                final_error = None if email_res.accepted else email_res.error_code
        except BaseException:
            await self._finalize_record(
                notice_id=notice_id,
                provider=provider_name,
                provider_message_id=None,
                status="failed",
                cost_irr=0,
                error_code="DELIVERY_ERROR",
            )
            raise

        await self._finalize_record(
            notice_id=notice_id,
            provider=final_provider,
            provider_message_id=final_msg_id,
            status=final_status,
            cost_irr=final_cost,
            error_code=final_error,
        )
        logger.info(
            "notification_dispatched",
            extra={
                "notice_id": notice_id,
                "channel": channel,
                "template_id": template_id,
                "status": final_status,
                "provider": final_provider,
                "cost_irr": final_cost,
            },
        )
        return Notice(id=notice_id, channel=channel, status=final_status, created_at=now)

    def _extract_verified_target(
        self,
        contact: RecipientContact,
        *,
        channel: NotificationChannel,
    ) -> str:
        if channel == "sms":
            if not contact.mobile or not contact.mobile_verified:
                raise ValidationAppError(
                    "Recipient has no verified mobile number.",
                    code="RECIPIENT_CONTACT_UNAVAILABLE",
                )
            return contact.mobile
        if not contact.email or not contact.email_verified:
            raise ValidationAppError(
                "Recipient has no verified email address.",
                code="RECIPIENT_CONTACT_UNAVAILABLE",
            )
        return contact.email

    async def _check_budget_and_reserve(
        self,
        *,
        notice_id: str,
        recipient_id: str,
        template_id: str,
        channel: NotificationChannel,
        provider_name: str,
        estimated_cost: int,
        now: Any,
    ) -> None:
        hour_ago = now - timedelta(hours=1)
        day_ago = now - timedelta(hours=24)
        budgets = self._config.budgets

        exceeded = False
        async with self._session_factory() as session:
            hourly_count = int(
                (
                    await session.scalar(
                        select(func.count(NotificationRecord.id)).where(
                            NotificationRecord.app_id == self._config.app_id,
                            NotificationRecord.status.in_(_ACTIVE_BUDGET_STATUSES),
                            NotificationRecord.created_at >= hour_ago,
                        )
                    )
                )
                or 0
            )
            daily_count = int(
                (
                    await session.scalar(
                        select(func.count(NotificationRecord.id)).where(
                            NotificationRecord.app_id == self._config.app_id,
                            NotificationRecord.status.in_(_ACTIVE_BUDGET_STATUSES),
                            NotificationRecord.created_at >= day_ago,
                        )
                    )
                )
                or 0
            )
            daily_cost = int(
                (
                    await session.scalar(
                        select(func.coalesce(func.sum(NotificationRecord.cost_irr), 0)).where(
                            NotificationRecord.app_id == self._config.app_id,
                            NotificationRecord.status.in_(_ACTIVE_BUDGET_STATUSES),
                            NotificationRecord.created_at >= day_ago,
                        )
                    )
                )
                or 0
            )

            if (
                hourly_count >= budgets.hourly_limit
                or daily_count >= budgets.daily_limit
                or daily_cost + estimated_cost > budgets.daily_cost_limit_irr
            ):
                exceeded = True
                session.add(
                    NotificationRecord(
                        id=notice_id,
                        app_id=self._config.app_id,
                        recipient_id=recipient_id,
                        template_id=template_id,
                        channel=channel,
                        provider=provider_name,
                        status="budget_exceeded",
                        cost_irr=0,
                        error_code="NOTIFICATION_BUDGET_EXCEEDED",
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                session.add(
                    NotificationRecord(
                        id=notice_id,
                        app_id=self._config.app_id,
                        recipient_id=recipient_id,
                        template_id=template_id,
                        channel=channel,
                        provider=provider_name,
                        status="pending",
                        cost_irr=max(0, estimated_cost),
                        error_code=None,
                        created_at=now,
                        updated_at=now,
                    )
                )
            await session.commit()

        if exceeded:
            raise AppError(
                "Notification sending budget exceeded.",
                status_code=429,
                code="NOTIFICATION_BUDGET_EXCEEDED",
                retry_after=3600,
            )

    async def _finalize_record(
        self,
        *,
        notice_id: str,
        provider: str,
        provider_message_id: str | None,
        status: str,
        cost_irr: int,
        error_code: str | None,
    ) -> None:
        now = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            await session.execute(
                update(NotificationRecord)
                .where(NotificationRecord.id == notice_id)
                .values(
                    provider=provider,
                    provider_message_id=provider_message_id,
                    status=status,
                    cost_irr=max(0, cost_irr),
                    error_code=error_code,
                    updated_at=now,
                )
            )
            await session.commit()

    async def list_notifications(
        self,
        *,
        channel: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Implement NotificationsReadPort returning secret-free cursor-paginated Notices."""
        stmt: Select[Any] = select(NotificationRecord)
        if channel is not None and channel.strip():
            stmt = stmt.where(NotificationRecord.channel == channel.strip().lower())
        paginated_stmt, effective_limit = apply_keyset_pagination(
            stmt,
            created_at_col=NotificationRecord.created_at,
            id_col=NotificationRecord.id,
            cursor=cursor,
            limit=limit,
            default_limit=DEFAULT_PAGE_LIMIT,
            max_limit=MAX_PAGE_LIMIT,
            descending=True,
        )
        async with self._session_factory() as session:
            rows = list((await session.scalars(paginated_stmt)).all())

        page_rows, next_cursor, _has_more = build_cursor_page(
            rows,
            limit=effective_limit,
            key_getter=lambda r: (ensure_utc(r.created_at), r.id),
        )
        return {
            "items": [
                {
                    "id": row.id,
                    "channel": row.channel,
                    "status": row.status,
                    "created_at": format_rfc3339(row.created_at),
                }
                for row in page_rows
            ],
            "next_cursor": next_cursor,
        }


__all__ = [
    "DirectOtpDeliveryAdapter",
    "NotificationService",
    "SqlBounceSuppressionStore",
    "SqlVerifiedRecipientAdapter",
]
