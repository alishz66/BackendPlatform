"""13-element ModuleManifest helper for the identity module."""

from __future__ import annotations

from identity.router import build_identity_router
from identity.service import IdentityService
from registry.manifest import LifecycleHooks, ModuleManifest, RouterMount


def get_identity_manifest(
    service: IdentityService | None = None,
    *,
    prefix: str = "/api/v1",
) -> ModuleManifest:
    """Return the typed 13-element ModuleManifest for identity/auth/sessions."""
    routers: tuple[RouterMount, ...] = ()
    if service is not None:
        routers = (RouterMount(router=build_identity_router(service, prefix=prefix)),)
    return ModuleManifest(
        module_id="identity",
        version="4.0.0",
        dependencies=("core",),
        config_schema=None,
        routers=routers,
        permissions=(),
        migrations=("platform/migrations/versions/identity/0003_identity.py",),
        events_published=(
            "auth.user_registered",
            "auth.refresh_reused",
            "auth.sessions_revoked",
        ),
        events_subscribed=(),
        health_checks=(),
        lifecycle_hooks=LifecycleHooks(),
        tests=("tests/security/test_auth_sessions.py",),
        docs=("docs/BackendPlatform_Architectural_Analysis.md",),
        required_secrets=("JWT_PRIVATE_KEY", "JWT_PUBLIC_KEY", "SESSION_SECRET"),
    )


__all__ = ["build_identity_router", "get_identity_manifest"]
