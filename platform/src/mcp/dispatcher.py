"""Typed service dispatcher, sanitizers, timeouts, rate limits, and redacted audits."""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from mcp.auth import McpPrincipal
from mcp.catalog import assert_tool_not_banned
from platform_observability.redaction import redact_mapping, redact_string, redact_value

ADMIN_JOBS_MAX_LIMIT = 100
KNOWLEDGE_SEARCH_MAX_LIMIT = 5
DEFAULT_MCP_TOOL_TIMEOUT_SEC = 10.0

AuditOutcome = Literal[
    "ok",
    "denied",
    "banned",
    "invalid_args",
    "rate_limited",
    "timeout",
    "error",
]


class McpDispatchError(RuntimeError):
    """Base error raised by the MCP tool dispatcher."""


class McpToolNotRegisteredError(McpDispatchError):
    """Raised when no runtime handler is bound for an allowlisted operationId."""


class McpToolTimeoutError(McpDispatchError):
    """Raised when a tool invocation exceeds MCP_TOOL_TIMEOUT_SEC."""


class McpRateLimitError(McpDispatchError):
    """Raised by a rate limiter hook when the caller exceeds MCP quotas."""


@dataclass(frozen=True, slots=True)
class McpToolRequestContext:
    """Execution context injected into runtime operationId service handlers (SC-07)."""

    principal: McpPrincipal
    tool_name: str
    request_id: str
    timeout_sec: float
    idempotency_key: str | None = None
    origin: str | None = None


@dataclass(frozen=True, slots=True)
class McpAuditEvent:
    """Redacted audit payload recorded for every MCP tool invocation attempt."""

    request_id: str
    tool_name: str
    principal_subject: str
    principal_client_id: str | None
    outcome: AuditOutcome
    duration_ms: float
    idempotency_key_hash: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


McpToolHandler = Callable[[dict[str, Any], McpToolRequestContext], Awaitable[Any]]


@runtime_checkable
class McpToolDispatcher(Protocol):
    """Port dispatching allowlisted MCP tool calls to thin core service callables."""

    async def dispatch(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        principal: McpPrincipal,
        request_id: str,
        timeout_sec: float,
        origin: str | None = None,
    ) -> tuple[Any, str | None]:
        """Execute a sanitized tool call and return (sanitized_output, idempotency_key)."""
        ...


@runtime_checkable
class McpRateLimiter(Protocol):
    """Optional hook enforcing per-principal/per-tool MCP rate limits."""

    async def check(self, principal: McpPrincipal, tool_name: str) -> None: ...


@runtime_checkable
class McpAuditHook(Protocol):
    """Optional hook recording redacted MCP audit events."""

    async def record(self, event: McpAuditEvent) -> None: ...


def mask_reference(reference: Any) -> str | None:
    """Mask payment/intent reference leaving at most the final 4 characters visible."""
    if reference is None:
        return None
    text = str(reference).strip()
    if not text:
        return None
    if len(text) <= 4:
        return "*" * len(text)
    return ("*" * (len(text) - 4)) + text[-4:]


def hash_idempotency_key(idempotency_key: str | None) -> str | None:
    """Return a short SHA-256 digest prefix for safe audit correlation (never raw key)."""
    if not idempotency_key:
        return None
    return hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:16]


def sanitize_tool_arguments(
    tool_name: str,
    arguments: Mapping[str, Any],
) -> tuple[dict[str, Any], str | None]:
    """Clamp limits (D-04, SC-18) and inject fresh per-request UUID keys (SC-02)."""
    clean_args = dict(arguments)
    idempotency_key: str | None = None

    if tool_name == "get_admin_jobs":
        limit = clean_args.get("limit")
        if isinstance(limit, int) and not isinstance(limit, bool):
            clean_args["limit"] = min(limit, ADMIN_JOBS_MAX_LIMIT)
    elif tool_name == "post_knowledge_search":
        limit = clean_args.get("limit")
        if isinstance(limit, int) and not isinstance(limit, bool):
            clean_args["limit"] = min(limit, KNOWLEDGE_SEARCH_MAX_LIMIT)
        # SC-02: Always generate a fresh non-deterministic UUID4 per request so
        # idempotency can never replay stale RAG results after Read-ACL lockout.
        idempotency_key = str(uuid.uuid4())

    return clean_args, idempotency_key


def sanitize_tool_output(
    tool_name: str,
    sanitized_args: Mapping[str, Any],
    result: Any,
) -> Any:
    """Strip sensitive fields (e.g. redirect_url) and enforce output caps."""
    if tool_name == "get_intents_id_status":
        status_value: str | None = None
        masked_ref: str | None = None
        if isinstance(result, Mapping):
            raw_status = result.get("status")
            status_value = redact_string(str(raw_status)) if raw_status is not None else None
            masked_ref = mask_reference(result.get("reference"))
        # Strict allowlist: redirect_url and all sensitive fields are stripped.
        return {
            "status": status_value,
            "reference": masked_ref,
        }

    safe_result = redact_value(result)

    if tool_name == "get_admin_jobs" and isinstance(safe_result, dict):
        items = safe_result.get("items")
        if isinstance(items, list):
            cap = int(sanitized_args.get("limit", ADMIN_JOBS_MAX_LIMIT))
            safe_result["items"] = items[: min(cap, ADMIN_JOBS_MAX_LIMIT)]
    elif tool_name == "post_knowledge_search" and isinstance(safe_result, dict):
        cap = min(
            int(sanitized_args.get("limit", KNOWLEDGE_SEARCH_MAX_LIMIT)),
            KNOWLEDGE_SEARCH_MAX_LIMIT,
        )
        excerpts = safe_result.get("excerpts")
        if isinstance(excerpts, list):
            safe_result["excerpts"] = excerpts[:cap]
        doc_ids = safe_result.get("document_ids")
        if isinstance(doc_ids, list):
            safe_result["document_ids"] = doc_ids[:cap]

    return safe_result


class ServiceMcpDispatcher:
    """Registry mapping the 10 read-only operationIds to injected service callables."""

    def __init__(
        self,
        handlers: Mapping[str, McpToolHandler] | None = None,
    ) -> None:
        self._handlers: dict[str, McpToolHandler] = {}
        if handlers:
            for operation_id, handler in handlers.items():
                self.register(operation_id, handler)

    def register(self, operation_id: str, handler: McpToolHandler) -> None:
        """Bind a thin service callable to an allowlisted read-only operationId."""
        assert_tool_not_banned(operation_id)
        self._handlers[operation_id] = handler

    @property
    def registered_tools(self) -> tuple[str, ...]:
        return tuple(self._handlers.keys())

    async def dispatch(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        principal: McpPrincipal,
        request_id: str,
        timeout_sec: float,
        origin: str | None = None,
    ) -> tuple[Any, str | None]:
        """Sanitize args, run handler with timeout, and sanitize output."""
        assert_tool_not_banned(tool_name)
        handler = self._handlers.get(tool_name)
        if handler is None:
            raise McpToolNotRegisteredError(
                f"No handler registered for MCP tool '{tool_name}'."
            )
        clean_args, idempotency_key = sanitize_tool_arguments(tool_name, arguments)
        ctx = McpToolRequestContext(
            principal=principal,
            tool_name=tool_name,
            request_id=request_id,
            timeout_sec=timeout_sec,
            idempotency_key=idempotency_key,
            origin=origin,
        )
        try:
            raw_result = await asyncio.wait_for(
                handler(clean_args, ctx),
                timeout=timeout_sec,
            )
        except TimeoutError as exc:
            raise McpToolTimeoutError(
                f"MCP tool '{tool_name}' exceeded timeout ({timeout_sec}s)."
            ) from exc
        sanitized = sanitize_tool_output(tool_name, clean_args, raw_result)
        return sanitized, idempotency_key


def build_audit_event(
    *,
    request_id: str,
    tool_name: str,
    principal: McpPrincipal,
    outcome: AuditOutcome,
    started_at: float,
    idempotency_key: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> McpAuditEvent:
    """Build a redacted McpAuditEvent (never stores raw query text or raw keys)."""
    duration_ms = round((time.perf_counter() - started_at) * 1000.0, 3)
    return McpAuditEvent(
        request_id=request_id,
        tool_name=tool_name,
        principal_subject=principal.subject,
        principal_client_id=principal.client_id,
        outcome=outcome,
        duration_ms=duration_ms,
        idempotency_key_hash=hash_idempotency_key(idempotency_key),
        metadata=redact_mapping(metadata),
    )


__all__ = [
    "ADMIN_JOBS_MAX_LIMIT",
    "DEFAULT_MCP_TOOL_TIMEOUT_SEC",
    "KNOWLEDGE_SEARCH_MAX_LIMIT",
    "AuditOutcome",
    "McpAuditEvent",
    "McpAuditHook",
    "McpDispatchError",
    "McpRateLimitError",
    "McpRateLimiter",
    "McpToolDispatcher",
    "McpToolHandler",
    "McpToolNotRegisteredError",
    "McpToolRequestContext",
    "McpToolTimeoutError",
    "ServiceMcpDispatcher",
    "build_audit_event",
    "hash_idempotency_key",
    "mask_reference",
    "sanitize_tool_arguments",
    "sanitize_tool_output",
]
