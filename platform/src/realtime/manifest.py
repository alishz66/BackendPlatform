"""13-element ModuleManifest helper for the realtime module."""

from __future__ import annotations

from platform_access.policy import AccessResolver
from realtime.hub import CONTROL_SESSION_REVOKED_CHANNEL, REALTIME_EVENTS_CHANNEL
from realtime.router import build_realtime_router
from realtime.service import RealtimeService
from registry.manifest import LifecycleHooks, ModuleManifest, RouterMount

REALTIME_PERMISSIONS: tuple[str, ...] = ("admin_stream_ticket",)


def get_realtime_manifest(
    service: RealtimeService | None = None,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> ModuleManifest:
    """Return the typed 13-element ModuleManifest for realtime."""
    routers: tuple[RouterMount, ...] = ()
    hooks = LifecycleHooks()
    if service is not None:
        routers = (
            RouterMount(
                router=build_realtime_router(service, resolver=resolver, prefix=prefix)
            ),
        )
        hooks = LifecycleHooks(
            on_startup=(service.hub.start_listeners,),
            on_shutdown=(service.hub.stop_listeners,),
        )
    return ModuleManifest(
        module_id="realtime",
        version="4.0.0",
        dependencies=("core", "identity"),
        config_schema=None,
        routers=routers,
        permissions=REALTIME_PERMISSIONS,
        migrations=(),
        events_published=(),
        events_subscribed=(REALTIME_EVENTS_CHANNEL, CONTROL_SESSION_REVOKED_CHANNEL),
        health_checks=(),
        lifecycle_hooks=hooks,
        tests=("tests/integration/test_realtime_ws.py",),
        docs=("docs/BackendPlatform_Architectural_Analysis.md",),
        required_secrets=(),
    )


__all__ = ["REALTIME_PERMISSIONS", "build_realtime_router", "get_realtime_manifest"]
