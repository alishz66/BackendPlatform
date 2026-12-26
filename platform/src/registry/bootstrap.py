"""Bootstrap registries and port-wiring helpers for core and Wave 3 modules."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from platform_core.errors import StartupError
from platform_core.ports import HealthCheckPort, JobsReadPort, NotificationsReadPort
from registry.manifest import LifecycleHooks, ModuleManifest
from registry.registry import ModuleRegistry

if TYPE_CHECKING:
    from administration.service import AdminService
    from billing.service import BillingService
    from identity.config import OtpDeliveryPort
    from identity.service import IdentityService
    from monitoring.service import MonitoringService
    from notifications.service import NotificationService
    from platform_access.policy import AccessResolver
    from realtime.service import RealtimeService
    from storage.service_v4 import StorageServiceV4
    from storage.service_v41a import StorageServiceV41a
    from storage.service_v41b import StorageServiceV41b

WAVE3_MODULE_IDS: tuple[str, ...] = (
    "core",
    "identity",
    "administration",
    "monitoring",
    "notifications",
    "storage",
    "realtime",
)

WAVE4_MODULE_IDS: tuple[str, ...] = (*WAVE3_MODULE_IDS, "billing")


@dataclass(frozen=True, slots=True)
class Wave3Ports:
    """Bundle of concrete Wave 3 cross-module ports ready for constructor or runtime wiring."""

    jobs_port: JobsReadPort | None = None
    notifications_port: NotificationsReadPort | None = None
    otp_delivery: OtpDeliveryPort | None = None
    health_checks: tuple[HealthCheckPort, ...] = ()


def _merge_health_checks(
    existing: Sequence[HealthCheckPort],
    incoming: Sequence[HealthCheckPort],
) -> tuple[HealthCheckPort, ...]:
    merged: dict[str, HealthCheckPort] = {probe.name: probe for probe in existing}
    for probe in incoming:
        merged[probe.name] = probe
    return tuple(merged.values())


def wire_wave3_ports(
    *,
    jobs_service: JobsReadPort | None = None,
    notification_service: NotificationsReadPort | None = None,
    otp_delivery: OtpDeliveryPort | None = None,
    health_checks: Sequence[HealthCheckPort] = (),
    admin_service: AdminService | None = None,
    monitoring_service: MonitoringService | None = None,
    identity_service: IdentityService | None = None,
) -> Wave3Ports:
    """Connect concrete Wave 3 ports into administration, monitoring, and identity (SC-07)."""
    probes = _merge_health_checks((), health_checks)

    if admin_service is not None and notification_service is not None:
        admin_service._notifications_port = notification_service

    if monitoring_service is not None:
        if jobs_service is not None:
            monitoring_service._jobs_port = jobs_service
        if probes:
            monitoring_service._health_checks = _merge_health_checks(
                monitoring_service._health_checks,
                probes,
            )

    if identity_service is not None and otp_delivery is not None:
        identity_service._otp_delivery = otp_delivery

    return Wave3Ports(
        jobs_port=jobs_service,
        notifications_port=notification_service,
        otp_delivery=otp_delivery,
        health_checks=probes,
    )


def build_core_registry(extra_manifests: Sequence[ModuleManifest] = ()) -> ModuleRegistry:
    """Create a ModuleRegistry containing the minimal core manifest plus optional modules."""
    registry = ModuleRegistry()
    registry.register(
        ModuleManifest(
            module_id="core",
            version="4.0.0",
            dependencies=(),
            permissions=(),
            migrations=(),
            events_published=(),
            events_subscribed=(),
            health_checks=(),
            tests=("tests/unit/test_core_foundation.py",),
            docs=("docs/BackendPlatform_Architectural_Analysis.md",),
        )
    )
    for manifest in extra_manifests:
        registry.register(manifest)
    return registry


def build_wave3_registry(
    *,
    enabled_modules: Sequence[str] | None = None,
    identity_service: IdentityService | None = None,
    admin_service: AdminService | None = None,
    monitoring_service: MonitoringService | None = None,
    notification_service: NotificationService | None = None,
    storage_service_v4: StorageServiceV4 | None = None,
    storage_service_v41a: StorageServiceV41a | None = None,
    storage_service_v41b: StorageServiceV41b | None = None,
    realtime_service: RealtimeService | None = None,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
    storage_lifecycle_hooks: LifecycleHooks | None = None,
    storage_health_checks: tuple[HealthCheckPort, ...] = (),
    extra_manifests: Sequence[ModuleManifest] = (),
) -> ModuleRegistry:
    """Build a ModuleRegistry wiring core, identity, admin, monitoring, and Wave 3 modules.

    When ``enabled_modules`` is provided, ``core`` is always kept and any omitted Wave 3
    module (e.g. ``storage`` or ``realtime``) is excluded so its routes and secrets are absent.
    """
    from administration.manifest import get_admin_manifest
    from identity.manifest import get_identity_manifest
    from monitoring.manifest import get_monitoring_manifest
    from notifications.manifest import get_notifications_manifest
    from realtime.manifest import get_realtime_manifest
    from storage.manifest import get_storage_manifest

    if enabled_modules is None:
        selected = set(WAVE3_MODULE_IDS)
    else:
        requested = {m.strip() for m in enabled_modules if m.strip()}
        unknown = sorted(requested - set(WAVE3_MODULE_IDS))
        if unknown:
            raise StartupError(f"Unknown Wave 3 module(s): {', '.join(unknown)}.")
        selected = requested | {"core"}

    active_resolver = resolver if resolver is not None else identity_service
    manifests: list[ModuleManifest] = []

    if "identity" in selected:
        manifests.append(get_identity_manifest(identity_service, prefix=prefix))
    if "administration" in selected:
        manifests.append(
            get_admin_manifest(admin_service, resolver=active_resolver, prefix=prefix)
        )
    if "monitoring" in selected:
        manifests.append(
            get_monitoring_manifest(monitoring_service, resolver=active_resolver, prefix=prefix)
        )
    if "notifications" in selected:
        manifests.append(
            get_notifications_manifest(
                notification_service, resolver=active_resolver, prefix=prefix
            )
        )
    if "storage" in selected:
        manifests.append(
            get_storage_manifest(
                service_v4=storage_service_v4,
                service_v41a=storage_service_v41a,
                service_v41b=storage_service_v41b,
                resolver=active_resolver,
                prefix=prefix,
                lifecycle_hooks=storage_lifecycle_hooks,
                health_checks=storage_health_checks,
            )
        )
    if "realtime" in selected:
        manifests.append(
            get_realtime_manifest(realtime_service, resolver=active_resolver, prefix=prefix)
        )

    manifests.extend(extra_manifests)
    return build_core_registry(manifests)


def build_wave4_registry(
    *,
    enabled_modules: Sequence[str] | None = None,
    identity_service: IdentityService | None = None,
    admin_service: AdminService | None = None,
    monitoring_service: MonitoringService | None = None,
    notification_service: NotificationService | None = None,
    storage_service_v4: StorageServiceV4 | None = None,
    storage_service_v41a: StorageServiceV41a | None = None,
    storage_service_v41b: StorageServiceV41b | None = None,
    realtime_service: RealtimeService | None = None,
    billing_service: BillingService | None = None,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
    storage_lifecycle_hooks: LifecycleHooks | None = None,
    storage_health_checks: tuple[HealthCheckPort, ...] = (),
    extra_manifests: Sequence[ModuleManifest] = (),
) -> ModuleRegistry:
    """Build a ModuleRegistry adding the generic billing module atop Wave 3."""
    from billing.manifest import get_billing_manifest

    if enabled_modules is None:
        selected = set(WAVE4_MODULE_IDS)
    else:
        requested = {m.strip() for m in enabled_modules if m.strip()}
        unknown = sorted(requested - set(WAVE4_MODULE_IDS))
        if unknown:
            raise StartupError(f"Unknown Wave 4 module(s): {', '.join(unknown)}.")
        selected = requested | {"core"}

    wave3_selected = [m for m in WAVE3_MODULE_IDS if m in selected]
    active_resolver = resolver if resolver is not None else identity_service
    extras: list[ModuleManifest] = list(extra_manifests)
    if "billing" in selected:
        extras.insert(
            0,
            get_billing_manifest(billing_service, resolver=active_resolver, prefix=prefix),
        )
    return build_wave3_registry(
        enabled_modules=wave3_selected,
        identity_service=identity_service,
        admin_service=admin_service,
        monitoring_service=monitoring_service,
        notification_service=notification_service,
        storage_service_v4=storage_service_v4,
        storage_service_v41a=storage_service_v41a,
        storage_service_v41b=storage_service_v41b,
        realtime_service=realtime_service,
        resolver=active_resolver,
        prefix=prefix,
        storage_lifecycle_hooks=storage_lifecycle_hooks,
        storage_health_checks=storage_health_checks,
        extra_manifests=extras,
    )


__all__ = [
    "WAVE3_MODULE_IDS",
    "WAVE4_MODULE_IDS",
    "Wave3Ports",
    "build_core_registry",
    "build_wave3_registry",
    "build_wave4_registry",
    "wire_wave3_ports",
]
