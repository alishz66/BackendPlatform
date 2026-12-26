"""Read-only /mcp Streamable HTTP JSON-RPC server & official SDK factory (SC-19, SC-21)."""

from __future__ import annotations

import importlib
import importlib.machinery
import json
import logging
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from mcp.auth import McpAuthGuard, McpPrincipal, build_allowed_origins
from mcp.catalog import (
    McpBannedToolError,
    McpToolCatalog,
    assert_tool_not_banned,
)
from mcp.dispatcher import (
    DEFAULT_MCP_TOOL_TIMEOUT_SEC,
    McpAuditHook,
    McpRateLimiter,
    McpRateLimitError,
    McpToolDispatcher,
    McpToolNotRegisteredError,
    McpToolTimeoutError,
    build_audit_event,
)
from platform_core.context import DEFAULT_REQUEST_ID_HEADER, get_request_id
from platform_core.errors import AppError

logger = logging.getLogger("mcp.server")

SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
DEFAULT_MCP_MAX_BODY_BYTES = 65_536

# JSON-RPC 2.0 error codes
JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603
JSONRPC_FORBIDDEN = -32003
JSONRPC_TIMEOUT = -32004
JSONRPC_RATE_LIMITED = -32005


class McpSdkUnavailableError(RuntimeError):
    """Raised when the optional official `mcp` SDK wheel is absent offline (SC-19)."""


def _probe_official_mcp_sdk() -> tuple[bool, str]:
    """Check whether the external official `mcp` SDK exists outside platform/src."""
    local_src_root = Path(__file__).resolve().parents[1]
    external_paths = [
        entry
        for entry in sys.path
        if entry and Path(entry).resolve() != local_src_root
    ]
    spec = importlib.machinery.PathFinder.find_spec("mcp", external_paths)
    if spec is None or spec.origin is None:
        return False, "EXTERNAL_VERIFICATION_REQUIRED"
    if Path(spec.origin).resolve().is_relative_to(Path(__file__).resolve().parent):
        return False, "EXTERNAL_VERIFICATION_REQUIRED"
    return True, "available"


OFFICIAL_MCP_SDK_AVAILABLE, OFFICIAL_MCP_SDK_STATUS = _probe_official_mcp_sdk()


class McpSettings(BaseModel):
    """Configuration schema for the read-only MCP module (MCP_ENABLED=false default)."""

    model_config = ConfigDict(frozen=True)

    mcp_enabled: bool = False
    mcp_audience: str = "mcp"
    mcp_allowed_origins: tuple[str, ...] = ()
    mcp_require_origin: bool = False
    mcp_tool_timeout_sec: float = Field(default=DEFAULT_MCP_TOOL_TIMEOUT_SEC, gt=0, le=60.0)
    mcp_protocol_version: str = DEFAULT_PROTOCOL_VERSION
    mcp_server_name: str = "backend-core-platform-mcp"
    mcp_server_version: str = "4.0.0"
    mcp_max_body_bytes: int = Field(default=DEFAULT_MCP_MAX_BODY_BYTES, gt=0, le=1_048_576)

    @field_validator("mcp_allowed_origins", mode="after")
    @classmethod
    def _validate_origins(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(sorted(build_allowed_origins(value)))


def _jsonrpc_result(rpc_id: Any, result: Mapping[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": dict(result)}


def _jsonrpc_error(rpc_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "error": {"code": code, "message": message},
    }


def _loads_strict_no_duplicate_keys(raw_bytes: bytes) -> Any:
    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"Duplicate JSON key '{key}'.")
            obj[key] = value
        return obj

    return json.loads(raw_bytes.decode("utf-8"), object_pairs_hook=_no_dups)


class McpService:
    """Single source-of-truth handler for /mcp JSON-RPC and official SDK bindings."""

    def __init__(
        self,
        *,
        settings: McpSettings,
        catalog: McpToolCatalog,
        dispatcher: McpToolDispatcher,
        auth_guard: McpAuthGuard,
        rate_limiter: McpRateLimiter | None = None,
        audit_hook: McpAuditHook | None = None,
    ) -> None:
        self.settings = settings
        self.catalog = catalog
        self.dispatcher = dispatcher
        self.auth_guard = auth_guard
        self.rate_limiter = rate_limiter
        self.audit_hook = audit_hook

    async def _emit_audit(self, event: Any) -> None:
        if self.audit_hook is not None:
            await self.audit_hook.record(event)

    async def _handle_initialize(self, rpc_id: Any, params: Any) -> dict[str, Any]:
        requested = (
            params.get("protocolVersion") if isinstance(params, Mapping) else None
        )
        negotiated = (
            requested
            if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS
            else self.settings.mcp_protocol_version
        )
        return _jsonrpc_result(
            rpc_id,
            {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": self.settings.mcp_server_name,
                    "version": self.settings.mcp_server_version,
                },
            },
        )

    async def _handle_tools_call(
        self,
        rpc_id: Any,
        params: Any,
        *,
        principal: McpPrincipal,
        request_id: str,
        origin: str | None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        if not isinstance(params, Mapping):
            return _jsonrpc_error(rpc_id, JSONRPC_INVALID_PARAMS, "Params must be an object.")
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or not name.strip():
            return _jsonrpc_error(rpc_id, JSONRPC_INVALID_PARAMS, "Tool 'name' is required.")
        if not isinstance(arguments, Mapping):
            return _jsonrpc_error(
                rpc_id, JSONRPC_INVALID_PARAMS, "Tool 'arguments' must be an object."
            )

        try:
            assert_tool_not_banned(name)
        except McpBannedToolError:
            await self._emit_audit(
                build_audit_event(
                    request_id=request_id,
                    tool_name=name,
                    principal=principal,
                    outcome="banned",
                    started_at=started,
                )
            )
            return _jsonrpc_error(
                rpc_id, JSONRPC_INVALID_PARAMS, "Tool is prohibited or unknown."
            )

        tool = self.catalog.get(name)
        if tool is None:
            return _jsonrpc_error(rpc_id, JSONRPC_INVALID_PARAMS, "Tool is not available.")

        if not self.catalog.is_authorized(
            tool,
            scopes=principal.scopes,
            is_admin=principal.is_admin,
        ):
            await self._emit_audit(
                build_audit_event(
                    request_id=request_id,
                    tool_name=name,
                    principal=principal,
                    outcome="denied",
                    started_at=started,
                    metadata={"required_scope": tool.required_scope},
                )
            )
            return _jsonrpc_error(
                rpc_id, JSONRPC_FORBIDDEN, "Tool is not authorized for caller."
            )

        try:
            tool.validate_arguments(arguments)
        except ValueError as exc:
            await self._emit_audit(
                build_audit_event(
                    request_id=request_id,
                    tool_name=name,
                    principal=principal,
                    outcome="invalid_args",
                    started_at=started,
                )
            )
            return _jsonrpc_error(rpc_id, JSONRPC_INVALID_PARAMS, str(exc))

        if self.rate_limiter is not None:
            try:
                await self.rate_limiter.check(principal, name)
            except McpRateLimitError:
                await self._emit_audit(
                    build_audit_event(
                        request_id=request_id,
                        tool_name=name,
                        principal=principal,
                        outcome="rate_limited",
                        started_at=started,
                    )
                )
                return _jsonrpc_error(rpc_id, JSONRPC_RATE_LIMITED, "Rate limit exceeded.")

        try:
            result, idempotency_key = await self.dispatcher.dispatch(
                name,
                dict(arguments),
                principal=principal,
                request_id=request_id,
                timeout_sec=self.settings.mcp_tool_timeout_sec,
                origin=origin,
            )
        except McpToolTimeoutError:
            await self._emit_audit(
                build_audit_event(
                    request_id=request_id,
                    tool_name=name,
                    principal=principal,
                    outcome="timeout",
                    started_at=started,
                )
            )
            return _jsonrpc_error(rpc_id, JSONRPC_TIMEOUT, "Tool execution timed out.")
        except McpToolNotRegisteredError:
            await self._emit_audit(
                build_audit_event(
                    request_id=request_id,
                    tool_name=name,
                    principal=principal,
                    outcome="error",
                    started_at=started,
                )
            )
            return _jsonrpc_error(rpc_id, JSONRPC_INTERNAL_ERROR, "Tool handler unavailable.")
        except AppError as exc:
            await self._emit_audit(
                build_audit_event(
                    request_id=request_id,
                    tool_name=name,
                    principal=principal,
                    outcome="denied" if exc.status_code in (401, 403) else "error",
                    started_at=started,
                    metadata={"code": exc.code},
                )
            )
            err_code = (
                JSONRPC_FORBIDDEN if exc.status_code in (401, 403) else JSONRPC_INTERNAL_ERROR
            )
            safe_msg = exc.message if exc.status_code < 500 else "Tool execution failed."
            return _jsonrpc_error(rpc_id, err_code, safe_msg)
        except Exception as exc:
            logger.error(
                "mcp_tool_dispatch_failed",
                extra={
                    "tool_name": name,
                    "exception_type": type(exc).__name__,
                    "request_id": request_id,
                },
            )
            await self._emit_audit(
                build_audit_event(
                    request_id=request_id,
                    tool_name=name,
                    principal=principal,
                    outcome="error",
                    started_at=started,
                )
            )
            return _jsonrpc_error(rpc_id, JSONRPC_INTERNAL_ERROR, "Internal tool error.")

        await self._emit_audit(
            build_audit_event(
                request_id=request_id,
                tool_name=name,
                principal=principal,
                outcome="ok",
                started_at=started,
                idempotency_key=idempotency_key,
            )
        )
        # structuredContent intentionally omitted per SC-21 (deferred to V4.1+).
        return _jsonrpc_result(
            rpc_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                    }
                ],
                "isError": False,
            },
        )

    async def handle_rpc(
        self,
        payload: Any,
        *,
        principal: McpPrincipal,
        request_id: str | None = None,
        origin: str | None = None,
    ) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 MCP message (single source of truth)."""
        if not isinstance(payload, Mapping) or payload.get("jsonrpc") != "2.0":
            return _jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Invalid JSON-RPC request.")
        method = payload.get("method")
        if not isinstance(method, str) or not method:
            return _jsonrpc_error(
                payload.get("id"), JSONRPC_INVALID_REQUEST, "Missing JSON-RPC method."
            )
        has_id = "id" in payload
        rpc_id = payload.get("id")
        params = payload.get("params")
        active_request_id = request_id or get_request_id()

        if method == "initialize":
            return await self._handle_initialize(rpc_id, params)
        if method in ("initialized", "notifications/initialized"):
            return _jsonrpc_result(rpc_id, {}) if has_id else None
        if method == "tools/list":
            allowed = self.catalog.list_authorized(
                scopes=principal.scopes,
                is_admin=principal.is_admin,
            )
            return _jsonrpc_result(
                rpc_id,
                {"tools": [tool.to_mcp_tool_dict() for tool in allowed]},
            )
        if method == "tools/call":
            return await self._handle_tools_call(
                rpc_id,
                params,
                principal=principal,
                request_id=active_request_id,
                origin=origin,
            )
        return _jsonrpc_error(rpc_id, JSONRPC_METHOD_NOT_FOUND, "Method not found.")


def build_official_mcp_sdk_server(
    service: McpService,
    *,
    sdk_module: Any | None = None,
) -> Any:
    """Bind McpService to the official `mcp` SDK server without divergent logic (SC-19).

    When the optional `mcp` wheel is absent offline in `.venv`, raises
    McpSdkUnavailableError documenting `EXTERNAL_VERIFICATION_REQUIRED`.
    """
    active_sdk = sdk_module
    if active_sdk is None:
        if not OFFICIAL_MCP_SDK_AVAILABLE:
            raise McpSdkUnavailableError(
                "Official 'mcp' SDK wheel is not installed (EXTERNAL_VERIFICATION_REQUIRED). "
                "Install optional extra 'backend-core-platform[mcp]'."
            )
        # Load external `mcp` SDK cleanly without colliding with `platform/src/mcp`.
        local_src_root = Path(__file__).resolve().parents[1]
        saved_sys_path = list(sys.path)
        saved_mcp_modules = {
            k: v for k, v in sys.modules.items() if k == "mcp" or k.startswith("mcp.")
        }
        try:
            sys.path = [p for p in sys.path if not p or Path(p).resolve() != local_src_root]
            for key in list(saved_mcp_modules):
                sys.modules.pop(key, None)
            active_sdk = importlib.import_module("mcp.server.lowlevel")
        finally:
            sys.path = saved_sys_path
            for key in list(sys.modules):
                if key == "mcp" or key.startswith("mcp."):
                    sys.modules.pop(key, None)
            sys.modules.update(saved_mcp_modules)

    server = active_sdk.Server(service.settings.mcp_server_name)

    async def _list_tools_adapter(principal: McpPrincipal) -> list[dict[str, Any]]:
        reply = await service.handle_rpc(
            {"jsonrpc": "2.0", "id": "sdk-list", "method": "tools/list"},
            principal=principal,
        )
        assert reply is not None
        return list(reply["result"]["tools"])

    async def _call_tool_adapter(
        name: str,
        arguments: dict[str, Any],
        principal: McpPrincipal,
    ) -> dict[str, Any]:
        reply = await service.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": "sdk-call",
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            principal=principal,
        )
        assert reply is not None
        if "error" in reply:
            raise RuntimeError(reply["error"]["message"])
        return dict(reply["result"])

    # Attach delegation hooks if caller invokes the SDK server directly.
    server._platform_list_tools = _list_tools_adapter
    server._platform_call_tool = _call_tool_adapter
    return server


def build_mcp_router(service: McpService, *, path: str = "/mcp") -> APIRouter:
    """Build the FastAPI Streamable HTTP POST router for /mcp (disabled unless enabled)."""
    router = APIRouter(tags=["mcp"])
    if not service.settings.mcp_enabled:
        return router

    @router.post(path, operation_id="post_mcp_jsonrpc", include_in_schema=False)
    async def post_mcp(request: Request) -> Response:
        req_id = get_request_id()
        origin = request.headers.get("origin")
        principal = await service.auth_guard.authenticate(
            authorization_header=request.headers.get("authorization"),
            origin=origin,
        )
        raw_body = await request.body()
        if len(raw_body) > service.settings.mcp_max_body_bytes:
            return JSONResponse(
                status_code=413,
                content={"code": "PAYLOAD_TOO_LARGE", "message": "MCP body exceeds limit."},
                headers={
                    DEFAULT_REQUEST_ID_HEADER: req_id,
                    "Cache-Control": "no-store",
                },
            )
        try:
            payload = _loads_strict_no_duplicate_keys(raw_body)
        except (UnicodeDecodeError, ValueError):
            return JSONResponse(
                status_code=400,
                content=_jsonrpc_error(None, JSONRPC_PARSE_ERROR, "Invalid JSON payload."),
                headers={
                    DEFAULT_REQUEST_ID_HEADER: req_id,
                    "Cache-Control": "no-store",
                },
            )
        reply = await service.handle_rpc(
            payload,
            principal=principal,
            request_id=req_id,
            origin=origin,
        )
        base_headers = {
            DEFAULT_REQUEST_ID_HEADER: req_id,
            "Cache-Control": "no-store",
        }
        if reply is None:
            return Response(status_code=202, headers=base_headers)
        return JSONResponse(status_code=200, content=reply, headers=base_headers)

    return router


__all__ = [
    "DEFAULT_MCP_MAX_BODY_BYTES",
    "DEFAULT_PROTOCOL_VERSION",
    "JSONRPC_FORBIDDEN",
    "JSONRPC_INTERNAL_ERROR",
    "JSONRPC_INVALID_PARAMS",
    "JSONRPC_INVALID_REQUEST",
    "JSONRPC_METHOD_NOT_FOUND",
    "JSONRPC_PARSE_ERROR",
    "JSONRPC_RATE_LIMITED",
    "JSONRPC_TIMEOUT",
    "OFFICIAL_MCP_SDK_AVAILABLE",
    "OFFICIAL_MCP_SDK_STATUS",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "McpSdkUnavailableError",
    "McpService",
    "McpSettings",
    "build_mcp_router",
    "build_official_mcp_sdk_server",
]
