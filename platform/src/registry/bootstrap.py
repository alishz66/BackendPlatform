"""Bootstrap registries and port-wiring helpers for core through Wave 5 modules."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from platform_core.errors import ServiceUnavailableError, StartupError
from platform_core.ports import HealthCheckPort, JobsReadPort, NotificationsReadPort
from registry.manifest import LifecycleHooks, ModuleManifest
from registry.registry import ModuleRegistry

if TYPE_CHECKING:
    from administration.service import AdminService
    from ai.service import AIService
    from billing.service import BillingService
    from bridge.service import BridgeService
    from configuration.settings import Settings
    from identity.config import OtpDeliveryPort
    from identity.service import IdentityService
    from knowledge.service import KnowledgeService
    from mcp.dispatcher import McpToolRequestContext, ServiceMcpDispatcher
    from mcp.server import McpService
    from monitoring.service import MonitoringService
    from notifications.service import NotificationService
    from platform_access.policy import AccessResolver
    from platform_core.schemas import Config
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

WAVE5_MODULE_IDS: tuple[str, ...] = ("bridge", "mcp", "ai", "knowledge")

FULL_PLATFORM_MODULE_IDS: tuple[str, ...] = (*WAVE4_MODULE_IDS, *WAVE5_MODULE_IDS)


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


def build_full_platform_registry(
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
    bridge_service: BridgeService | None = None,
    mcp_service: McpService | None = None,
    ai_service: AIService | None = None,
    knowledge_service: KnowledgeService | None = None,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
    mcp_path: str = "/mcp",
    storage_lifecycle_hooks: LifecycleHooks | None = None,
    storage_health_checks: tuple[HealthCheckPort, ...] = (),
    knowledge_lifecycle_hooks: LifecycleHooks | None = None,
    knowledge_health_checks: tuple[HealthCheckPort, ...] = (),
    extra_manifests: Sequence[ModuleManifest] = (),
) -> ModuleRegistry:
    """Build a full platform ModuleRegistry across Waves 1-5.

    Wave 5 modules (``bridge``, ``mcp``, ``ai``, ``knowledge``) remain **disabled by default**
    when ``enabled_modules`` is ``None`` so disabled deployments omit their routes from
    ``/openapi.json`` and require zero module secrets.
    """
    from ai.manifest import get_ai_manifest
    from bridge.manifest import get_bridge_manifest
    from knowledge.manifest import get_knowledge_manifest
    from mcp.manifest import get_mcp_manifest

    if enabled_modules is None:
        selected = set(WAVE4_MODULE_IDS)
    else:
        requested = {m.strip() for m in enabled_modules if m.strip()}
        unknown = sorted(requested - set(FULL_PLATFORM_MODULE_IDS))
        if unknown:
            raise StartupError(f"Unknown platform module(s): {', '.join(unknown)}.")
        selected = requested | {"core"}

    wave4_selected = [m for m in WAVE4_MODULE_IDS if m in selected]
    active_resolver = resolver if resolver is not None else identity_service
    extras: list[ModuleManifest] = list(extra_manifests)

    if "bridge" in selected:
        extras.append(
            get_bridge_manifest(bridge_service, resolver=active_resolver, prefix=prefix)
        )
    if "mcp" in selected:
        extras.append(get_mcp_manifest(mcp_service, path=mcp_path))
    if "ai" in selected:
        extras.append(get_ai_manifest(ai_service, resolver=active_resolver, prefix=prefix))
    if "knowledge" in selected:
        extras.append(
            get_knowledge_manifest(
                knowledge_service,
                resolver=active_resolver,
                prefix=prefix,
                lifecycle_hooks=knowledge_lifecycle_hooks,
                health_checks=knowledge_health_checks,
            )
        )

    return build_wave4_registry(
        enabled_modules=wave4_selected,
        identity_service=identity_service,
        admin_service=admin_service,
        monitoring_service=monitoring_service,
        notification_service=notification_service,
        storage_service_v4=storage_service_v4,
        storage_service_v41a=storage_service_v41a,
        storage_service_v41b=storage_service_v41b,
        realtime_service=realtime_service,
        billing_service=billing_service,
        resolver=active_resolver,
        prefix=prefix,
        storage_lifecycle_hooks=storage_lifecycle_hooks,
        storage_health_checks=storage_health_checks,
        extra_manifests=extras,
    )


build_wave5_registry = build_full_platform_registry


def _principal_from_mcp(ctx: McpToolRequestContext) -> Any:
    from platform_access.policy import Principal

    return Principal(
        user_id=ctx.principal.subject,
        session_id=ctx.principal.session_id or f"mcp:{ctx.request_id}",
        audience=ctx.principal.audience,
        is_admin_session=ctx.principal.is_admin,
        permissions=ctx.principal.scopes,
    )


def build_wired_mcp_dispatcher(
    *,
    config_provider: Callable[[], Config | Mapping[str, Any]] | None = None,
    settings: Settings | None = None,
    enabled_modules: Sequence[str] = (),
    billing_service: BillingService | None = None,
    ai_service: AIService | None = None,
    monitoring_service: MonitoringService | None = None,
    knowledge_service: KnowledgeService | None = None,
) -> ServiceMcpDispatcher:
    """Wire runtime ``operationId`` service callables for all 10/10 MCP.json tools (SC-07)."""
    from mcp.dispatcher import ServiceMcpDispatcher
    from platform_core.schemas import Config

    async def _handle_get_config(
        _args: dict[str, Any], _ctx: McpToolRequestContext
    ) -> dict[str, Any]:
        if config_provider is not None:
            raw_cfg = config_provider()
            if isinstance(raw_cfg, Config):
                return raw_cfg.model_dump(mode="json", exclude_none=True)
            return dict(raw_cfg)
        if settings is not None:
            modules = list(enabled_modules) if enabled_modules else list(settings.enabled_modules)
            cfg = Config(
                app_id=settings.app_id,
                modules=modules,
                auth_mode=settings.auth_mode,
                channels=list(settings.channels),
                currency=settings.currency,
                providers=list(settings.providers),
            )
            return cfg.model_dump(mode="json", exclude_none=True)
        raise ServiceUnavailableError(
            "Configuration provider is unavailable.",
            code="SERVICE_UNAVAILABLE",
        )

    async def _handle_get_payments_providers(
        _args: dict[str, Any], _ctx: McpToolRequestContext
    ) -> list[dict[str, Any]]:
        if billing_service is None:
            raise ServiceUnavailableError(
                "Billing service is unavailable.",
                code="SERVICE_UNAVAILABLE",
            )
        providers = await billing_service.list_providers()
        return [item.model_dump(mode="json", exclude_none=True) for item in providers]

    async def _handle_get_ai_usage(
        _args: dict[str, Any], ctx: McpToolRequestContext
    ) -> dict[str, Any]:
        if ai_service is None:
            raise ServiceUnavailableError(
                "AI service is unavailable.",
                code="AI_UNAVAILABLE",
            )
        usage = await ai_service.get_usage(_principal_from_mcp(ctx), is_admin=False)
        return usage.model_dump(mode="json", exclude_none=True)

    async def _handle_get_admin_ai_usage(
        _args: dict[str, Any], ctx: McpToolRequestContext
    ) -> dict[str, Any]:
        if ai_service is None:
            raise ServiceUnavailableError(
                "AI service is unavailable.",
                code="AI_UNAVAILABLE",
            )
        usage = await ai_service.get_usage(_principal_from_mcp(ctx), is_admin=True)
        return usage.model_dump(mode="json", exclude_none=True)

    async def _handle_get_admin_ops_health(
        _args: dict[str, Any], _ctx: McpToolRequestContext
    ) -> dict[str, Any]:
        if monitoring_service is None:
            raise ServiceUnavailableError(
                "Monitoring service is unavailable.",
                code="SERVICE_UNAVAILABLE",
            )
        ops = await monitoring_service.get_ops_health()
        return ops.model_dump(mode="json", exclude_none=True)

    async def _handle_get_admin_ops_metrics(
        _args: dict[str, Any], _ctx: McpToolRequestContext
    ) -> list[dict[str, Any]]:
        if monitoring_service is None:
            raise ServiceUnavailableError(
                "Monitoring service is unavailable.",
                code="SERVICE_UNAVAILABLE",
            )
        metrics = await monitoring_service.get_ops_metrics()
        return [item.model_dump(mode="json", exclude_none=True) for item in metrics]

    async def _handle_get_intents_id_status(
        args: dict[str, Any], ctx: McpToolRequestContext
    ) -> dict[str, Any]:
        if billing_service is None:
            raise ServiceUnavailableError(
                "Billing service is unavailable.",
                code="SERVICE_UNAVAILABLE",
            )
        payment = await billing_service.get_intent_status(
            _principal_from_mcp(ctx),
            intent_id=str(args["id"]),
        )
        return payment.model_dump(mode="json", exclude_none=True)

    async def _handle_get_admin_jobs(
        args: dict[str, Any], _ctx: McpToolRequestContext
    ) -> dict[str, Any]:
        if monitoring_service is None:
            raise ServiceUnavailableError(
                "Monitoring service is unavailable.",
                code="SERVICE_UNAVAILABLE",
            )
        raw_cursor = args.get("cursor")
        raw_limit = args.get("limit")
        page = await monitoring_service.list_jobs(
            cursor=str(raw_cursor) if raw_cursor is not None else None,
            limit=(
                int(raw_limit)
                if isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
                else None
            ),
        )
        return page.model_dump(mode="json", exclude_none=True)

    async def _handle_get_admin_flags(
        _args: dict[str, Any], _ctx: McpToolRequestContext
    ) -> list[dict[str, Any]]:
        if monitoring_service is None:
            raise ServiceUnavailableError(
                "Monitoring service is unavailable.",
                code="SERVICE_UNAVAILABLE",
            )
        flags = await monitoring_service.list_flags()
        return [item.model_dump(mode="json", exclude_none=True) for item in flags]

    async def _handle_post_knowledge_search(
        args: dict[str, Any], ctx: McpToolRequestContext
    ) -> dict[str, Any]:
        if knowledge_service is None:
            raise ServiceUnavailableError(
                "Knowledge service is unavailable.",
                code="SERVICE_UNAVAILABLE",
            )
        # SC-02: Always use the fresh per-request UUID4 generated by ServiceMcpDispatcher.
        fresh_key = ctx.idempotency_key or str(uuid.uuid4())
        answer = await knowledge_service.search(
            _principal_from_mcp(ctx),
            query=str(args["query"]),
            limit=int(args["limit"]),
            idempotency_key=fresh_key,
        )
        return answer.model_dump(mode="json", exclude_none=True)

    return ServiceMcpDispatcher(
        handlers={
            "get_config": _handle_get_config,
            "get_payments_providers": _handle_get_payments_providers,
            "get_ai_usage": _handle_get_ai_usage,
            "get_admin_ai_usage": _handle_get_admin_ai_usage,
            "get_admin_ops_health": _handle_get_admin_ops_health,
            "get_admin_ops_metrics": _handle_get_admin_ops_metrics,
            "get_intents_id_status": _handle_get_intents_id_status,
            "get_admin_jobs": _handle_get_admin_jobs,
            "get_admin_flags": _handle_get_admin_flags,
            "post_knowledge_search": _handle_post_knowledge_search,
        }
    )


__all__ = [
    "FULL_PLATFORM_MODULE_IDS",
    "WAVE3_MODULE_IDS",
    "WAVE4_MODULE_IDS",
    "WAVE5_MODULE_IDS",
    "Wave3Ports",
    "build_core_registry",
    "build_full_platform_registry",
    "build_wave3_registry",
    "build_wave4_registry",
    "build_wave5_registry",
    "build_wired_mcp_dispatcher",
    "wire_wave3_ports",
]
