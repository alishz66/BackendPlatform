"""13-element ModuleManifest helper for the optional API Bridge module."""

from __future__ import annotations

from bridge.router import build_bridge_router
from bridge.service import BridgeService
from platform_access.policy import AccessResolver
from registry.manifest import LifecycleHooks, ModuleManifest, RouterMount

BRIDGE_PERMISSIONS: tuple[str, ...] = (
    "get_admin_connections",
    "post_admin_connections",
    "post_admin_connections_id_accept",
    "delete_admin_connections_id",
    "get_bridge_tools",
    "post_bridge_invoke",
)


def get_bridge_manifest(
    service: BridgeService | None = None,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> ModuleManifest:
    """Return the typed 13-element ModuleManifest for scoped cross-app API Bridge."""
    routers: tuple[RouterMount, ...] = ()
    if service is not None:
        routers = (
            RouterMount(
                router=build_bridge_router(service, resolver=resolver, prefix=prefix)
            ),
        )
    return ModuleManifest(
        module_id="bridge",
        version="4.0.0",
        dependencies=("core", "identity"),
        config_schema=None,
        routers=routers,
        permissions=BRIDGE_PERMISSIONS,
        migrations=("platform/migrations/versions/bridge/0009_bridge.py",),
        events_published=(
            "bridge.connection_requested",
            "bridge.connection_accepted",
            "bridge.connection_revoked",
            "bridge.tool_invoked",
        ),
        events_subscribed=(),
        health_checks=(),
        lifecycle_hooks=LifecycleHooks(),
        tests=("tests/integration/test_bridge.py",),
        docs=("docs/BackendPlatform_Architectural_Analysis.md",),
        required_secrets=(),
    )


__all__ = ["BRIDGE_PERMISSIONS", "build_bridge_router", "get_bridge_manifest"]
