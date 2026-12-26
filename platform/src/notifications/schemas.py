"""Strict OpenAPI v4.0.0 schemas, configuration, and recipient lookup ports."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from pydantic import Field

from platform_core.schemas import StrictSchema

NotificationChannel = Literal["sms", "email", "push"]


class InternalNotificationRequest(StrictSchema):
    """Request body for POST /internal/notifications matching OpenAPI exactly."""

    recipient_id: str = Field(min_length=1, max_length=64)
    template_id: str = Field(min_length=1, max_length=64)
    channel: NotificationChannel


class Notice(StrictSchema):
    """Notification delivery summary matching OpenAPI Notice exactly."""

    id: str
    channel: str
    status: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class NotificationBudgetConfig:
    """Per-app hourly/daily volume and daily IRR cost budgets."""

    hourly_limit: int = 500
    daily_limit: int = 5000
    daily_cost_limit_irr: int = 50_000_000

    def __post_init__(self) -> None:
        if self.hourly_limit < 0 or self.daily_limit < 0 or self.daily_cost_limit_irr < 0:
            raise ValueError("Notification budgets cannot be negative.")


@dataclass(frozen=True, slots=True)
class NotificationsConfig:
    """Runtime settings for the notifications module (push disabled by default per D-07)."""

    app_id: str = "core"
    app_name: str = "BackendPlatform"
    push_adapter_enabled: bool = False
    sms_default_cost_irr: int = 1000
    email_default_cost_irr: int = 0
    budgets: NotificationBudgetConfig = field(default_factory=NotificationBudgetConfig)


@dataclass(frozen=True, slots=True)
class RecipientContact:
    """Verified contact details resolved strictly from trusted identity storage."""

    user_id: str
    email: str | None = None
    email_verified: bool = False
    mobile: str | None = None
    mobile_verified: bool = False


@runtime_checkable
class VerifiedRecipientPort(Protocol):
    """Port resolving verified email/mobile contact data for a recipient_id."""

    async def get_verified_contact(self, recipient_id: str) -> RecipientContact | None:
        """Return verified contact details for the user, or None if not found."""
        ...


__all__ = [
    "InternalNotificationRequest",
    "Notice",
    "NotificationBudgetConfig",
    "NotificationChannel",
    "NotificationsConfig",
    "RecipientContact",
    "VerifiedRecipientPort",
]
