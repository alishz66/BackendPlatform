"""SMTP TLS adapter (STARTTLS 587 / implicit TLS 465), bounce suppression, and mocks."""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
import uuid
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any, Literal, Protocol, runtime_checkable

from platform_identity.normalize import mask_email, normalize_email
from platform_notifications.templates import RenderedEmail, sanitize_header_text

logger = logging.getLogger("platform_notifications.smtp")

SmtpTlsMode = Literal["starttls", "implicit_tls"]
PERMANENT_BOUNCE_CODES: frozenset[int] = frozenset({550, 551, 553, 554})


@dataclass(frozen=True, slots=True)
class EmailDeliveryResult:
    """Safe email delivery outcome without message body or raw email content."""

    accepted: bool
    provider: str
    provider_message_id: str | None = None
    cost_irr: int = 0
    error_code: str | None = None
    permanent_bounce: bool = False


@runtime_checkable
class BounceSuppressionPort(Protocol):
    """Port storing permanently bounced email addresses."""

    async def is_suppressed(self, email: str) -> bool:
        """Return True if the normalized email is suppressed from further delivery."""
        ...

    async def record_bounce(
        self,
        *,
        email: str,
        reason: str,
        provider_code: str | None = None,
    ) -> None:
        """Record a permanent bounce for the normalized email address."""
        ...


class InMemoryBounceSuppressionStore:
    """In-memory bounce suppression store for isolated tests and standalone usage."""

    def __init__(self, suppressed: set[str] | None = None) -> None:
        self._entries: dict[str, tuple[str, str | None]] = {}
        if suppressed:
            for email in suppressed:
                norm = normalize_email(email)
                self._entries[norm] = ("pre_suppressed", None)

    async def is_suppressed(self, email: str) -> bool:
        return normalize_email(email) in self._entries

    async def record_bounce(
        self,
        *,
        email: str,
        reason: str,
        provider_code: str | None = None,
    ) -> None:
        self._entries[normalize_email(email)] = (reason, provider_code)


@runtime_checkable
class EmailAdapter(Protocol):
    """Port implemented by SMTP TLS, Mock, and Sandbox email adapters."""

    @property
    def provider_name(self) -> str:
        """Low-cardinality provider identifier."""
        ...

    async def send_email(
        self,
        *,
        to_email: str,
        rendered: RenderedEmail,
    ) -> EmailDeliveryResult:
        """Send a multipart plain-text + escaped HTML email."""
        ...


def build_mime_message(
    *,
    from_email: str,
    to_email: str,
    rendered: RenderedEmail,
    message_id: str,
) -> EmailMessage:
    """Construct a header-safe multipart/alternative email message."""
    clean_from = sanitize_header_text(normalize_email(from_email))
    clean_to = sanitize_header_text(normalize_email(to_email))
    clean_subject = sanitize_header_text(rendered.subject)
    clean_msg_id = sanitize_header_text(message_id)

    msg = EmailMessage()
    msg["From"] = clean_from
    msg["To"] = clean_to
    msg["Subject"] = clean_subject
    msg["Message-ID"] = clean_msg_id
    msg.set_content(rendered.text_body, subtype="plain", charset="utf-8")
    msg.add_alternative(rendered.html_body, subtype="html", charset="utf-8")
    return msg


class SmtpTlsAdapter:
    """Production SMTP adapter enforcing verified TLS (STARTTLS 587 / implicit TLS 465)."""

    provider_name: str = "smtp_tls"

    def __init__(
        self,
        *,
        host: str,
        from_email: str,
        port: int | None = None,
        tls_mode: SmtpTlsMode = "starttls",
        username: str | None = None,
        password: str | None = None,
        timeout_sec: float = 8.0,
        default_cost_irr: int = 0,
        suppression: BounceSuppressionPort | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        cleaned_host = host.strip()
        if not cleaned_host:
            raise ValueError("SMTP host must be non-empty.")
        if tls_mode not in ("starttls", "implicit_tls"):
            raise ValueError("tls_mode must be 'starttls' or 'implicit_tls'.")
        resolved_port = (
            port if port is not None else (587 if tls_mode == "starttls" else 465)
        )
        if not (1 <= resolved_port <= 65535):
            raise ValueError("SMTP port must be between 1 and 65535.")
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive.")
        if default_cost_irr < 0:
            raise ValueError("default_cost_irr cannot be negative.")

        self._host = cleaned_host
        self._port = resolved_port
        self._tls_mode: SmtpTlsMode = tls_mode
        self._from_email = normalize_email(from_email)
        self._username = username
        self._password = password
        self._timeout_sec = timeout_sec
        self._default_cost_irr = default_cost_irr
        self._suppression = suppression
        self._ssl_context = ssl_context or ssl.create_default_context()

    def __repr__(self) -> str:
        return (
            f"SmtpTlsAdapter(host={self._host!r}, port={self._port}, "
            f"tls_mode={self._tls_mode!r}, password='[REDACTED]')"
        )

    def _send_sync(self, *, to_email: str, message: EmailMessage) -> None:
        if self._tls_mode == "implicit_tls":
            with smtplib.SMTP_SSL(
                host=self._host,
                port=self._port,
                timeout=self._timeout_sec,
                context=self._ssl_context,
            ) as client:
                if self._username and self._password is not None:
                    client.login(self._username, self._password)
                client.send_message(message, from_addr=self._from_email, to_addrs=[to_email])
            return

        with smtplib.SMTP(
            host=self._host,
            port=self._port,
            timeout=self._timeout_sec,
        ) as client:
            client.ehlo()
            client.starttls(context=self._ssl_context)
            client.ehlo()
            if self._username and self._password is not None:
                client.login(self._username, self._password)
            client.send_message(message, from_addr=self._from_email, to_addrs=[to_email])

    async def send_email(
        self,
        *,
        to_email: str,
        rendered: RenderedEmail,
    ) -> EmailDeliveryResult:
        try:
            normalized_to = normalize_email(to_email)
        except ValueError:
            return EmailDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="INVALID_EMAIL_ADDRESS",
            )

        if self._suppression is not None and await self._suppression.is_suppressed(normalized_to):
            return EmailDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="EMAIL_SUPPRESSED",
                permanent_bounce=True,
            )

        domain = self._from_email.split("@", 1)[1]
        message_id = f"<{uuid.uuid4().hex}@{domain}>"
        message = build_mime_message(
            from_email=self._from_email,
            to_email=normalized_to,
            rendered=rendered,
            message_id=message_id,
        )
        masked_to = mask_email(normalized_to)

        try:
            await asyncio.to_thread(self._send_sync, to_email=normalized_to, message=message)
        except smtplib.SMTPRecipientsRefused as exc:
            first_code = next(
                (info[0] for info in exc.recipients.values() if isinstance(info, tuple)),
                None,
            )
            is_permanent = first_code in PERMANENT_BOUNCE_CODES
            if is_permanent and self._suppression is not None:
                await self._suppression.record_bounce(
                    email=normalized_to,
                    reason="smtp_recipient_refused",
                    provider_code=str(first_code),
                )
            logger.warning(
                "smtp_recipient_refused",
                extra={
                    "provider": self.provider_name,
                    "recipient": masked_to,
                    "smtp_code": first_code,
                    "permanent_bounce": is_permanent,
                },
            )
            return EmailDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="EMAIL_PERMANENT_BOUNCE" if is_permanent else "EMAIL_SEND_FAILED",
                permanent_bounce=is_permanent,
            )
        except smtplib.SMTPResponseException as exc:
            is_permanent = exc.smtp_code in PERMANENT_BOUNCE_CODES
            if is_permanent and self._suppression is not None:
                await self._suppression.record_bounce(
                    email=normalized_to,
                    reason="smtp_permanent_error",
                    provider_code=str(exc.smtp_code),
                )
            logger.warning(
                "smtp_response_error",
                extra={
                    "provider": self.provider_name,
                    "recipient": masked_to,
                    "smtp_code": exc.smtp_code,
                    "permanent_bounce": is_permanent,
                },
            )
            return EmailDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="EMAIL_PERMANENT_BOUNCE" if is_permanent else "EMAIL_SEND_FAILED",
                permanent_bounce=is_permanent,
            )
        except (OSError, smtplib.SMTPException):
            logger.warning(
                "smtp_transport_error",
                extra={"provider": self.provider_name, "recipient": masked_to},
            )
            return EmailDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="EMAIL_PROVIDER_UNAVAILABLE",
            )

        logger.info(
            "smtp_accepted",
            extra={
                "provider": self.provider_name,
                "template_id": rendered.template_id,
                "recipient": masked_to,
                "message_id": message_id,
            },
        )
        return EmailDeliveryResult(
            accepted=True,
            provider=self.provider_name,
            provider_message_id=message_id,
            cost_irr=self._default_cost_irr,
        )


class MockEmailAdapter:
    """Isolated in-memory email adapter exercising MIME generation and bounce suppression."""

    provider_name: str = "smtp_mock"

    def __init__(
        self,
        *,
        from_email: str = "noreply@platform.local",
        default_cost_irr: int = 0,
        suppression: BounceSuppressionPort | None = None,
        bounce_emails: set[str] | None = None,
        fail_with_error_code: str | None = None,
    ) -> None:
        self._from_email = normalize_email(from_email)
        self._default_cost_irr = max(0, default_cost_irr)
        self._suppression = suppression
        self._bounce_emails = {normalize_email(addr) for addr in (bounce_emails or set())}
        self._fail_with_error_code = fail_with_error_code
        self.sent_messages: list[EmailMessage] = []

    async def send_email(
        self,
        *,
        to_email: str,
        rendered: RenderedEmail,
    ) -> EmailDeliveryResult:
        try:
            normalized_to = normalize_email(to_email)
        except ValueError:
            return EmailDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="INVALID_EMAIL_ADDRESS",
            )

        if self._suppression is not None and await self._suppression.is_suppressed(normalized_to):
            return EmailDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="EMAIL_SUPPRESSED",
                permanent_bounce=True,
            )

        if normalized_to in self._bounce_emails:
            if self._suppression is not None:
                await self._suppression.record_bounce(
                    email=normalized_to,
                    reason="simulated_permanent_bounce",
                    provider_code="550",
                )
            return EmailDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="EMAIL_PERMANENT_BOUNCE",
                permanent_bounce=True,
            )

        if self._fail_with_error_code is not None:
            return EmailDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code=self._fail_with_error_code,
            )

        domain = self._from_email.split("@", 1)[1]
        message_id = f"<mock-{uuid.uuid4().hex}@{domain}>"
        msg = build_mime_message(
            from_email=self._from_email,
            to_email=normalized_to,
            rendered=rendered,
            message_id=message_id,
        )
        self.sent_messages.append(msg)
        return EmailDeliveryResult(
            accepted=True,
            provider=self.provider_name,
            provider_message_id=message_id,
            cost_irr=self._default_cost_irr,
        )


class SandboxEmailAdapter:
    """Isolated sandbox email adapter recording masked metadata only (zero network calls)."""

    provider_name: str = "smtp_sandbox"

    def __init__(
        self,
        *,
        suppression: BounceSuppressionPort | None = None,
        default_cost_irr: int = 0,
    ) -> None:
        self._suppression = suppression
        self._default_cost_irr = max(0, default_cost_irr)
        self.recorded_events: list[dict[str, Any]] = []

    async def send_email(
        self,
        *,
        to_email: str,
        rendered: RenderedEmail,
    ) -> EmailDeliveryResult:
        try:
            normalized_to = normalize_email(to_email)
        except ValueError:
            return EmailDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="INVALID_EMAIL_ADDRESS",
            )

        if self._suppression is not None and await self._suppression.is_suppressed(normalized_to):
            return EmailDeliveryResult(
                accepted=False,
                provider=self.provider_name,
                error_code="EMAIL_SUPPRESSED",
                permanent_bounce=True,
            )

        message_id = f"<sandbox-{uuid.uuid4().hex}@platform.local>"
        self.recorded_events.append(
            {
                "recipient_masked": mask_email(normalized_to),
                "template_id": rendered.template_id,
                "provider_message_id": message_id,
            }
        )
        return EmailDeliveryResult(
            accepted=True,
            provider=self.provider_name,
            provider_message_id=message_id,
            cost_irr=self._default_cost_irr,
        )


__all__ = [
    "PERMANENT_BOUNCE_CODES",
    "BounceSuppressionPort",
    "EmailAdapter",
    "EmailDeliveryResult",
    "InMemoryBounceSuppressionStore",
    "MockEmailAdapter",
    "SandboxEmailAdapter",
    "SmtpTlsAdapter",
    "SmtpTlsMode",
    "build_mime_message",
]
