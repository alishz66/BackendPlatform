"""Read-only MCP tool catalog loaded directly from docs/contracts/MCP.json (SC-19, SC-22)."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from jsonschema import Draft202012Validator

AccessTier = Literal["public", "user", "admin"]
HttpMethod = Literal["GET", "POST"]

DEFAULT_MCP_CATALOG_PATH: Path = (
    Path(__file__).resolve().parents[3] / "docs" / "contracts" / "MCP.json"
)

# Exact read-only contract metadata aligned with docs/Backend_Core_OpenAPI.json.
TOOL_SPEC_METADATA: Mapping[str, tuple[AccessTier, HttpMethod, str]] = {
    "get_config": ("public", "GET", "/config"),
    "get_payments_providers": ("public", "GET", "/payments/providers"),
    "get_ai_usage": ("user", "GET", "/ai/usage"),
    "get_admin_ai_usage": ("admin", "GET", "/admin/ai/usage"),
    "get_admin_ops_health": ("admin", "GET", "/admin/ops/health"),
    "get_admin_ops_metrics": ("admin", "GET", "/admin/ops/metrics"),
    "get_intents_id_status": ("user", "GET", "/intents/{id}/status"),
    "get_admin_jobs": ("admin", "GET", "/admin/jobs"),
    "get_admin_flags": ("admin", "GET", "/admin/flags"),
    "post_knowledge_search": ("user", "POST", "/knowledge/search"),
}

READ_ONLY_TOOL_NAMES: tuple[str, ...] = tuple(TOOL_SPEC_METADATA.keys())
READ_ONLY_TOOL_SET: frozenset[str] = frozenset(READ_ONLY_TOOL_NAMES)

# Hard bans (ADR-07, SC-19): zero SQL, shell, raw credentials, unrestricted files, or mutations.
_BANNED_NAME_RE = re.compile(
    r"(?i)(^|_)(sql|query_db|exec|execute|eval|run|shell|bash|sh|powershell|cmd|"
    r"ssh|subprocess|file_write|write_file|delete|remove|drop|alter|insert|update|"
    r"patch|put|create|refund|transfer|pay|credential|credentials|secret|secrets|"
    r"password|env|raw_file|fs_read|fs_write)(_|$)"
)


class McpCatalogError(ValueError):
    """Raised when the MCP tool catalog violates read-only or schema invariants."""


class McpBannedToolError(McpCatalogError):
    """Raised when a forbidden, mutating, or non-allowlisted tool name is referenced."""


def scope_for_tool(operation_id: str) -> str:
    """Return the exact least-privilege OAuth scope required for a tool."""
    return f"read:{operation_id}"


def assert_tool_not_banned(name: str) -> None:
    """Enforce ADR-07 / SC-19 hard bans: reject non-allowlisted or mutating tool names."""
    if not isinstance(name, str) or not name.strip():
        raise McpBannedToolError("Tool name must be a non-empty string.")
    if name not in READ_ONLY_TOOL_SET or _BANNED_NAME_RE.search(name):
        raise McpBannedToolError(
            f"Tool '{name}' is prohibited by the read-only MCP allowlist."
        )


@dataclass(frozen=True, slots=True)
class McpToolDefinition:
    """Validated read-only MCP tool descriptor backed by Draft 2020-12 JSON Schema."""

    name: str
    description: str
    input_schema: dict[str, Any]
    required_scope: str
    access_tier: AccessTier
    http_method: HttpMethod
    openapi_path: str
    validator: Draft202012Validator

    def to_mcp_tool_dict(self) -> dict[str, Any]:
        """Serialize for `tools/list` (outputSchema intentionally deferred per SC-21)."""
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": copy.deepcopy(self.input_schema),
        }

    def validate_arguments(self, arguments: Mapping[str, Any]) -> None:
        """Validate tool call arguments strictly against the MCP.json inputSchema."""
        if not isinstance(arguments, Mapping):
            raise ValueError("Tool arguments must be a JSON object.")
        errors = sorted(
            self.validator.iter_errors(dict(arguments)),
            key=lambda err: list(err.path),
        )
        if errors:
            first = errors[0]
            path = ".".join(str(part) for part in first.path) or "arguments"
            raise ValueError(f"Invalid argument at '{path}': {first.message}")


class McpToolCatalog:
    """Immutable allowlist catalog of all 10 read-only MCP.json tools."""

    def __init__(self, tools: Iterable[McpToolDefinition]) -> None:
        ordered: dict[str, McpToolDefinition] = {}
        for tool in tools:
            assert_tool_not_banned(tool.name)
            if tool.name in ordered:
                raise McpCatalogError(f"Duplicate MCP tool '{tool.name}'.")
            ordered[tool.name] = tool
        if frozenset(ordered.keys()) != READ_ONLY_TOOL_SET:
            missing = sorted(READ_ONLY_TOOL_SET - ordered.keys())
            extra = sorted(ordered.keys() - READ_ONLY_TOOL_SET)
            raise McpCatalogError(
                f"MCP catalog mismatch (missing={missing}, extra={extra})."
            )
        self._tools: dict[str, McpToolDefinition] = ordered

    @property
    def tools(self) -> tuple[McpToolDefinition, ...]:
        return tuple(self._tools.values())

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._tools.keys())

    def get(self, name: str) -> McpToolDefinition | None:
        return self._tools.get(name)

    def is_authorized(
        self,
        tool: McpToolDefinition,
        *,
        scopes: frozenset[str],
        is_admin: bool,
    ) -> bool:
        """Enforce exact `read:{operationId}` scope AND admin-tier defense in depth."""
        if tool.required_scope not in scopes:
            return False
        return not (tool.access_tier == "admin" and not is_admin)

    def list_authorized(
        self,
        *,
        scopes: frozenset[str],
        is_admin: bool,
    ) -> tuple[McpToolDefinition, ...]:
        """Return only tools the caller is explicitly authorized to see and invoke."""
        return tuple(
            tool
            for tool in self._tools.values()
            if self.is_authorized(tool, scopes=scopes, is_admin=is_admin)
        )


def _build_tool_definition(raw: Any) -> McpToolDefinition:
    if not isinstance(raw, Mapping):
        raise McpCatalogError("Each MCP.json entry must be a JSON object.")
    name = raw.get("name")
    description = raw.get("description")
    input_schema = raw.get("inputSchema")
    if not isinstance(name, str) or not isinstance(description, str):
        raise McpCatalogError("MCP tool entry requires string 'name' and 'description'.")
    assert_tool_not_banned(name)
    if not isinstance(input_schema, Mapping):
        raise McpCatalogError(f"Tool '{name}' must define an object 'inputSchema'.")
    if input_schema.get("type") != "object":
        raise McpCatalogError(f"Tool '{name}' inputSchema.type must be 'object'.")
    if input_schema.get("additionalProperties") is not False:
        raise McpCatalogError(
            f"Tool '{name}' inputSchema must set additionalProperties: false."
        )
    schema_copy = copy.deepcopy(dict(input_schema))
    Draft202012Validator.check_schema(schema_copy)
    validator = Draft202012Validator(schema_copy)
    access_tier, http_method, openapi_path = TOOL_SPEC_METADATA[name]
    return McpToolDefinition(
        name=name,
        description=description,
        input_schema=schema_copy,
        required_scope=scope_for_tool(name),
        access_tier=access_tier,
        http_method=http_method,
        openapi_path=openapi_path,
        validator=validator,
    )


def load_tool_catalog(catalog_path: Path | None = None) -> McpToolCatalog:
    """Load and strictly validate all 10 tools from docs/contracts/MCP.json."""
    target = catalog_path if catalog_path is not None else DEFAULT_MCP_CATALOG_PATH
    with target.open("r", encoding="utf-8") as handle:
        raw_entries = json.load(handle)
    if not isinstance(raw_entries, list):
        raise McpCatalogError("MCP.json root document must be a JSON array.")
    definitions = [_build_tool_definition(entry) for entry in raw_entries]
    return McpToolCatalog(definitions)


def validate_catalog_against_openapi(catalog: McpToolCatalog, openapi_path: Path) -> None:
    """Verify every MCP tool maps to a real OpenAPI operationId, method, path, and tier."""
    with openapi_path.open("r", encoding="utf-8") as handle:
        spec = json.load(handle)
    ops: dict[str, tuple[str, str, str | None]] = {}
    for path, path_item in spec.get("paths", {}).items():
        if not isinstance(path_item, Mapping):
            continue
        for method, operation in path_item.items():
            if not isinstance(operation, Mapping):
                continue
            op_id = operation.get("operationId")
            if isinstance(op_id, str):
                ops[op_id] = (method.upper(), path, operation.get("x-access"))
    for tool in catalog.tools:
        if tool.name not in ops:
            raise McpCatalogError(f"Tool '{tool.name}' missing from OpenAPI operationIds.")
        method, path, x_access = ops[tool.name]
        if method != tool.http_method or path != tool.openapi_path:
            raise McpCatalogError(
                f"Tool '{tool.name}' route mismatch: "
                f"catalog=({tool.http_method} {tool.openapi_path}) vs OpenAPI=({method} {path})."
            )
        if x_access != tool.access_tier:
            raise McpCatalogError(
                f"Tool '{tool.name}' access tier mismatch: "
                f"catalog={tool.access_tier!r} vs OpenAPI={x_access!r}."
            )


__all__ = [
    "DEFAULT_MCP_CATALOG_PATH",
    "READ_ONLY_TOOL_NAMES",
    "READ_ONLY_TOOL_SET",
    "TOOL_SPEC_METADATA",
    "AccessTier",
    "HttpMethod",
    "McpBannedToolError",
    "McpCatalogError",
    "McpToolCatalog",
    "McpToolDefinition",
    "assert_tool_not_banned",
    "load_tool_catalog",
    "scope_for_tool",
    "validate_catalog_against_openapi",
]
