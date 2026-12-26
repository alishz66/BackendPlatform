"""13-element ModuleManifest helper for the read-only MCP Server module."""

from __future__ import annotations

from mcp.catalog import READ_ONLY_TOOL_NAMES, scope_for_tool
from mcp.server import McpService, McpSettings, build_mcp_router
from registry.manifest import LifecycleHooks, ModuleManifest, RouterMount

MCP_PERMISSIONS: tuple[str, ...] = tuple(scope_for_tool(name) for name in READ_ONLY_TOOL_NAMES)


def get_mcp_manifest(
    service: McpService | None = None,
    *,
    path: str = "/mcp",
) -> ModuleManifest:
    """Return the typed 13-element ModuleManifest for /mcp (zero routes when disabled)."""
    routers: tuple[RouterMount, ...] = ()
    if service is not None and service.settings.mcp_enabled:
        routers = (RouterMount(router=build_mcp_router(service, path=path)),)
    return ModuleManifest(
        module_id="mcp",
        version="4.0.0",
        dependencies=("core", "identity"),
        config_schema=McpSettings,
        routers=routers,
        permissions=MCP_PERMISSIONS,
        migrations=(),
        events_published=(),
        events_subscribed=(),
        health_checks=(),
        lifecycle_hooks=LifecycleHooks(),
        tests=("tests/contracts/test_mcp_server.py",),
        docs=(
            "docs/BackendPlatform_Architectural_Analysis.md",
            "docs/contracts/MCP.json",
        ),
        required_secrets=(),
    )


__all__ = ["MCP_PERMISSIONS", "build_mcp_router", "get_mcp_manifest"]
