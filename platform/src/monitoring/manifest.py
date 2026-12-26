"""13-element ModuleManifest helper for the monitoring/ops module."""

from __future__ import annotations

from monitoring.router import build_monitoring_router
from monitoring.service import MonitoringService
from platform_access.policy import AccessResolver
from registry.manifest import LifecycleHooks, ModuleManifest, RouterMount

OPS_PERMISSIONS: tuple[str, ...] = (
    "get_admin_ops_health",
    "get_admin_ops_metrics",
    "get_admin_jobs",
    "get_admin_flags",
    "put_admin_flags_key",
)


def get_monitoring_manifest(
    service: MonitoringService | None = None,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> ModuleManifest:
    """Return the typed 13-element ModuleManifest for monitoring/ops."""
    routers: tuple[RouterMount, ...] = ()
    if service is not None:
        routers = (
            RouterMount(
                router=build_monitoring_router(service, resolver=resolver, prefix=prefix)
            ),
        )
    return ModuleManifest(
        module_id="monitoring",
        version="4.0.0",
        dependencies=("core", "identity"),
        config_schema=None,
        routers=routers,
        permissions=OPS_PERMISSIONS,
        migrations=(),
        events_published=("ops.flag_updated",),
        events_subscribed=(),
        health_checks=(),
        lifecycle_hooks=LifecycleHooks(),
        tests=("tests/integration/test_admin_ops.py",),
        docs=("docs/BackendPlatform_Architectural_Analysis.md",),
        required_secrets=(),
    )


__all__ = ["OPS_PERMISSIONS", "build_monitoring_router", "get_monitoring_manifest"]
