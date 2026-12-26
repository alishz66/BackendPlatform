"""Notifications module: internal API, direct OTP port, and read port."""

from notifications.manifest import (
    NOTIFICATIONS_PERMISSIONS,
    build_notifications_router,
    get_notifications_manifest,
)
from notifications.models import (
    EmailSuppressionRecord,
    NotificationRecord,
    hash_email_for_suppression,
)
from notifications.schemas import (
    InternalNotificationRequest,
    Notice,
    NotificationBudgetConfig,
    NotificationChannel,
    NotificationsConfig,
    RecipientContact,
    VerifiedRecipientPort,
)
from notifications.service import (
    DirectOtpDeliveryAdapter,
    NotificationService,
    SqlBounceSuppressionStore,
    SqlVerifiedRecipientAdapter,
)

__all__ = [
    "NOTIFICATIONS_PERMISSIONS",
    "DirectOtpDeliveryAdapter",
    "EmailSuppressionRecord",
    "InternalNotificationRequest",
    "Notice",
    "NotificationBudgetConfig",
    "NotificationChannel",
    "NotificationRecord",
    "NotificationService",
    "NotificationsConfig",
    "RecipientContact",
    "SqlBounceSuppressionStore",
    "SqlVerifiedRecipientAdapter",
    "VerifiedRecipientPort",
    "build_notifications_router",
    "get_notifications_manifest",
    "hash_email_for_suppression",
]
