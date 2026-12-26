"""Configuration dataclasses and delivery ports for the identity module."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from platform_access.policy import ADMIN_REFRESH_COOKIE_NAME, CLIENT_REFRESH_COOKIE_NAME


@dataclass(frozen=True, slots=True)
class IdentityConfig:
    """Runtime parameters controlling token TTLs, cookies, audiences, and OTP rules."""

    app_id: str = "core"
    issuer: str = "https://auth.platform.local"
    access_ttl_seconds: int = 900  # 15m client access JWT
    admin_access_ttl_seconds: int = 300  # 5m admin access JWT
    client_idle_ttl_seconds: int = 7 * 24 * 3600  # 7d idle
    client_absolute_ttl_seconds: int = 30 * 24 * 3600  # 30d max
    admin_idle_ttl_seconds: int = 30 * 60  # 30m idle
    admin_absolute_ttl_seconds: int = 8 * 3600  # 8h max
    otp_ttl_seconds: int = 120
    otp_max_attempts: int = 5
    otp_cooldown_seconds: int = 60
    email_verify_ttl_seconds: int = 24 * 3600
    reset_token_ttl_seconds: int = 600  # 10m
    reauth_token_ttl_seconds: int = 300  # 5m
    mfa_ticket_ttl_seconds: int = 300  # 5m
    clock_skew_seconds: int = 30
    client_refresh_cookie: str = CLIENT_REFRESH_COOKIE_NAME
    admin_refresh_cookie: str = ADMIN_REFRESH_COOKIE_NAME

    @property
    def client_audience(self) -> str:
        return self.app_id

    @property
    def admin_audience(self) -> str:
        return f"{self.app_id}-admin"

    @property
    def service_audience(self) -> str:
        return f"{self.app_id}-service"


@runtime_checkable
class OtpDeliveryPort(Protocol):
    """Out-of-band delivery port for OTP codes (raw code MUST NEVER be logged/persisted)."""

    async def send_otp(
        self,
        *,
        target: str,
        channel: str,
        purpose: str,
        code: str,
        challenge_id: str,
    ) -> None: ...


@runtime_checkable
class EmailActionDeliveryPort(Protocol):
    """Out-of-band delivery port for email verification and password-reset tokens."""

    async def send_email_verify(self, *, email: str, token: str) -> None: ...

    async def send_password_reset(self, *, email: str, token: str) -> None: ...


class NoopOtpDeliveryAdapter:
    """Default no-op OTP delivery port until T-3.2 wires SMS.ir / SMTP."""

    async def send_otp(
        self,
        *,
        target: str,
        channel: str,
        purpose: str,
        code: str,
        challenge_id: str,
    ) -> None:
        del target, channel, purpose, code, challenge_id


class NoopEmailActionDeliveryAdapter:
    """Default no-op email action delivery port until T-3.2 wires SMTP."""

    async def send_email_verify(self, *, email: str, token: str) -> None:
        del email, token

    async def send_password_reset(self, *, email: str, token: str) -> None:
        del email, token
