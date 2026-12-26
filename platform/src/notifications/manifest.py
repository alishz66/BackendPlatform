"""13-element ModuleManifest helper for the notifications module."""

from __future__ import annotations

from notifications.router import build_notifications_router
from notifications.service import NotificationService
from platform_access.policy import AccessResolver
from registry.manifest import LifecycleHooks, ModuleManifest, RouterMount

NOTIFICATIONS_PERMISSIONS: tuple[str, ...] = ("post_internal_notifications",)


def get_notifications_manifest(
    service: NotificationService | None = None,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> ModuleManifest:
    """Return the typed 13-element ModuleManifest for notifications."""
    routers: tuple[RouterMount, ...] = ()
    if service is not None:
        routers = (
            RouterMount(
                router=build_notifications_router(service, resolver=resolver, prefix=prefix)
            ),
        )
    return ModuleManifest(
        module_id="notifications",
        version="4.0.0",
        dependencies=("core", "identity"),
        config_schema=None,
        routers=routers,
        permissions=NOTIFICATIONS_PERMISSIONS,
        migrations=("platform/migrations/versions/notifications/0006_notifications.py",),
        events_published=(),
        events_subscribed=(),
        health_checks=(),
        lifecycle_hooks=LifecycleHooks(),
        tests=("tests/integration/test_notifications.py",),
        docs=("docs/BackendPlatform_Architectural_Analysis.md",),
        required_secrets=("SMS_API_KEY", "SMTP_PASSWORD"),
    )


__all__ = [
    "NOTIFICATIONS_PERMISSIONS",
    "build_notifications_router",
    "get_notifications_manifest",
]
