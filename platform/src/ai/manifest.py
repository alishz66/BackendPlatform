"""13-element ModuleManifest helper for the optional AI gateway module."""

from __future__ import annotations

from ai.router import build_ai_router
from ai.service import AIService
from platform_access.policy import AccessResolver
from registry.manifest import LifecycleHooks, ModuleManifest, RouterMount

AI_PERMISSIONS: tuple[str, ...] = (
    "post_admin_ai_runs",
    "get_admin_ai_runs_id",
    "get_admin_ai_usage",
    "get_admin_ai_proposals",
    "get_admin_ai_proposals_id",
    "post_admin_ai_proposals_id_decision",
)


def get_ai_manifest(
    service: AIService | None = None,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> ModuleManifest:
    """Return the typed 13-element ModuleManifest for optional AI gateway (zero required keys)."""
    routers: tuple[RouterMount, ...] = ()
    if service is not None:
        routers = (
            RouterMount(router=build_ai_router(service, resolver=resolver, prefix=prefix)),
        )
    return ModuleManifest(
        module_id="ai",
        version="4.0.0",
        dependencies=("core", "identity"),
        config_schema=None,
        routers=routers,
        permissions=AI_PERMISSIONS,
        migrations=("platform/migrations/versions/ai/0009_ai.py",),
        events_published=("ai.run.changed",),
        events_subscribed=(),
        health_checks=(),
        lifecycle_hooks=LifecycleHooks(),
        tests=("tests/integration/test_ai_gateway.py",),
        docs=("docs/BackendPlatform_Architectural_Analysis.md",),
        required_secrets=(),
    )


__all__ = ["AI_PERMISSIONS", "build_ai_router", "get_ai_manifest"]
