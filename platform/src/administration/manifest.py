"""13-element ModuleManifest helper for the administration module."""

from __future__ import annotations

from administration.router import build_admin_router
from administration.service import AdminService
from platform_access.policy import AccessResolver
from registry.manifest import LifecycleHooks, ModuleManifest, RouterMount

ADMIN_PERMISSIONS: tuple[str, ...] = (
    "get_admin_dashboard",
    "get_admin_users",
    "get_admin_users_id",
    "post_admin_users_id_status",
    "post_admin_users_id_roles",
    "post_admin_users_id_revoke",
    "get_admin_roles",
    "post_admin_roles",
    "put_admin_roles_id",
    "get_admin_settings",
    "post_admin_settings_key",
    "get_admin_audit",
    "get_admin_notifications",
)


def get_admin_manifest(
    service: AdminService | None = None,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> ModuleManifest:
    """Return the typed 13-element ModuleManifest for core administration."""
    routers: tuple[RouterMount, ...] = ()
    if service is not None:
        routers = (
            RouterMount(
                router=build_admin_router(service, resolver=resolver, prefix=prefix)
            ),
        )
    return ModuleManifest(
        module_id="administration",
        version="4.0.0",
        dependencies=("core", "identity"),
        config_schema=None,
        routers=routers,
        permissions=ADMIN_PERMISSIONS,
        migrations=("platform/migrations/versions/admin/0004_admin.py",),
        events_published=(
            "admin.user_status_updated",
            "admin.user_roles_updated",
            "admin.role_updated",
            "admin.setting_updated",
        ),
        events_subscribed=(),
        health_checks=(),
        lifecycle_hooks=LifecycleHooks(),
        tests=("tests/integration/test_admin_ops.py",),
        docs=("docs/BackendPlatform_Architectural_Analysis.md",),
        required_secrets=(),
    )


__all__ = ["ADMIN_PERMISSIONS", "build_admin_router", "get_admin_manifest"]
