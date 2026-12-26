"""Read-only MCP Server module (/mcp Streamable HTTP — 10/10 MCP.json tools)."""

from __future__ import annotations

from mcp.auth import McpAuthGuard, McpPrincipal, OAuthTokenVerifier
from mcp.catalog import (
    READ_ONLY_TOOL_NAMES,
    McpBannedToolError,
    McpCatalogError,
    McpToolCatalog,
    McpToolDefinition,
    assert_tool_not_banned,
    load_tool_catalog,
    scope_for_tool,
    validate_catalog_against_openapi,
)
from mcp.dispatcher import (
    ADMIN_JOBS_MAX_LIMIT,
    KNOWLEDGE_SEARCH_MAX_LIMIT,
    McpAuditEvent,
    McpAuditHook,
    McpRateLimiter,
    McpRateLimitError,
    McpToolDispatcher,
    McpToolNotRegisteredError,
    McpToolRequestContext,
    McpToolTimeoutError,
    ServiceMcpDispatcher,
)
from mcp.manifest import MCP_PERMISSIONS, get_mcp_manifest
from mcp.server import (
    OFFICIAL_MCP_SDK_AVAILABLE,
    OFFICIAL_MCP_SDK_STATUS,
    McpSdkUnavailableError,
    McpService,
    McpSettings,
    build_mcp_router,
    build_official_mcp_sdk_server,
)

__all__ = [
    "ADMIN_JOBS_MAX_LIMIT",
    "KNOWLEDGE_SEARCH_MAX_LIMIT",
    "MCP_PERMISSIONS",
    "OFFICIAL_MCP_SDK_AVAILABLE",
    "OFFICIAL_MCP_SDK_STATUS",
    "READ_ONLY_TOOL_NAMES",
    "McpAuditEvent",
    "McpAuditHook",
    "McpAuthGuard",
    "McpBannedToolError",
    "McpCatalogError",
    "McpPrincipal",
    "McpRateLimitError",
    "McpRateLimiter",
    "McpSdkUnavailableError",
    "McpService",
    "McpSettings",
    "McpToolCatalog",
    "McpToolDefinition",
    "McpToolDispatcher",
    "McpToolNotRegisteredError",
    "McpToolRequestContext",
    "McpToolTimeoutError",
    "OAuthTokenVerifier",
    "ServiceMcpDispatcher",
    "assert_tool_not_banned",
    "build_mcp_router",
    "build_official_mcp_sdk_server",
    "get_mcp_manifest",
    "load_tool_catalog",
    "scope_for_tool",
    "validate_catalog_against_openapi",
]
