"""13-element ModuleManifest helper for the knowledge & RAG module."""

from __future__ import annotations

from knowledge.router import build_knowledge_router
from knowledge.service import SUBSCRIBED_FILE_EVENTS, KnowledgeService
from platform_access.policy import AccessResolver
from platform_core.ports import HealthCheckPort
from registry.manifest import LifecycleHooks, ModuleManifest, RouterMount

KNOWLEDGE_EVENTS_PUBLISHED: tuple[str, ...] = (
    "knowledge.document.indexed",
    "knowledge.document.reindexed",
    "knowledge.document.locked_out",
    "knowledge.document.deleted",
)

KNOWLEDGE_EVENTS_SUBSCRIBED: tuple[str, ...] = SUBSCRIBED_FILE_EVENTS


def get_knowledge_manifest(
    service: KnowledgeService | None = None,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
    lifecycle_hooks: LifecycleHooks | None = None,
    health_checks: tuple[HealthCheckPort, ...] = (),
) -> ModuleManifest:
    """Return the typed 13-element ModuleManifest for the knowledge module."""
    routers: tuple[RouterMount, ...] = ()
    if service is not None:
        routers = (
            RouterMount(
                router=build_knowledge_router(service, resolver=resolver, prefix=prefix)
            ),
        )

    return ModuleManifest(
        module_id="knowledge",
        version="4.0.0",
        dependencies=("core", "identity", "storage"),
        config_schema=None,
        routers=routers,
        permissions=(),
        migrations=("platform/migrations/versions/knowledge/0009_knowledge.py",),
        events_published=KNOWLEDGE_EVENTS_PUBLISHED,
        events_subscribed=KNOWLEDGE_EVENTS_SUBSCRIBED,
        health_checks=health_checks,
        lifecycle_hooks=lifecycle_hooks or LifecycleHooks(),
        tests=("tests/integration/test_knowledge_rag.py",),
        docs=("docs/BackendPlatform_Architectural_Analysis.md",),
        required_secrets=(),
    )


__all__ = [
    "KNOWLEDGE_EVENTS_PUBLISHED",
    "KNOWLEDGE_EVENTS_SUBSCRIBED",
    "build_knowledge_router",
    "get_knowledge_manifest",
]
