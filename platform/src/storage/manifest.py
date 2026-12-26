"""Unified 13-element ModuleManifest helper for the storage module (V4.0 + V4.1a + V4.1b)."""

from __future__ import annotations

from platform_access.policy import AccessResolver
from platform_core.ports import HealthCheckPort
from registry.manifest import LifecycleHooks, ModuleManifest, RouterMount
from storage.router_v4 import build_storage_v4_router
from storage.router_v41a import build_storage_v41a_router
from storage.router_v41b import build_storage_v41b_router
from storage.service_v4 import StorageServiceV4
from storage.service_v41a import StorageServiceV41a
from storage.service_v41b import StorageServiceV41b

STORAGE_PERMISSIONS: tuple[str, ...] = (
    "get_admin_files",
    "get_admin_files_quarantine",
    "post_admin_files_id_quarantine_decision",
    "get_admin_storage_quotas",
    "put_admin_storage_quotas_scope_id",
    "get_admin_storage_usage",
)

STORAGE_EVENTS_PUBLISHED: tuple[str, ...] = (
    "file.uploaded",
    "file.scanned",
    "file.quarantined",
    "file.versioned",
    "file.deleted",
    "file.purged",
    "file.share.created",
    "file.share.revoked",
)


def get_storage_manifest(
    service_v4: StorageServiceV4 | None = None,
    service_v41a: StorageServiceV41a | None = None,
    service_v41b: StorageServiceV41b | None = None,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
    lifecycle_hooks: LifecycleHooks | None = None,
    health_checks: tuple[HealthCheckPort, ...] = (),
) -> ModuleManifest:
    """Return the unified 13-element ModuleManifest for storage.

    Routers are ordered static-before-``{id}``: ``router_v41a`` and ``router_v41b``
    are strictly mounted before ``router_v4``.
    """
    mounts: list[RouterMount] = []
    if service_v41a is not None:
        mounts.append(
            RouterMount(
                router=build_storage_v41a_router(
                    service_v41a, resolver=resolver, prefix=prefix
                )
            )
        )
    if service_v41b is not None:
        mounts.append(
            RouterMount(
                router=build_storage_v41b_router(
                    service_v41b, resolver=resolver, prefix=prefix
                )
            )
        )
    if service_v4 is not None:
        mounts.append(
            RouterMount(
                router=build_storage_v4_router(
                    service_v4, resolver=resolver, prefix=prefix
                )
            )
        )

    return ModuleManifest(
        module_id="storage",
        version="4.1.0",
        dependencies=("core", "identity"),
        config_schema=None,
        routers=tuple(mounts),
        permissions=STORAGE_PERMISSIONS,
        migrations=("platform/migrations/versions/storage/0006_storage.py",),
        events_published=STORAGE_EVENTS_PUBLISHED,
        events_subscribed=(),
        health_checks=health_checks,
        lifecycle_hooks=lifecycle_hooks or LifecycleHooks(),
        tests=(
            "tests/integration/test_storage_v4.py",
            "tests/integration/test_storage_v41a.py",
            "tests/integration/test_storage_v41b.py",
        ),
        docs=("docs/BackendPlatform_Architectural_Analysis.md",),
        required_secrets=("STORAGE_SIGNING_SECRET",),
    )


__all__ = [
    "STORAGE_EVENTS_PUBLISHED",
    "STORAGE_PERMISSIONS",
    "build_storage_v4_router",
    "build_storage_v41a_router",
    "build_storage_v41b_router",
    "get_storage_manifest",
]
