"""Contract and security tests for the read-only /mcp Server (T-5.2)."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from mcp.auth import (
    McpAuthGuard,
    McpPrincipal,
    compute_pkce_s256_challenge,
    parse_scopes,
    validate_pkce_public_client,
)
from mcp.catalog import (
    DEFAULT_MCP_CATALOG_PATH,
    READ_ONLY_TOOL_NAMES,
    McpBannedToolError,
    assert_tool_not_banned,
    load_tool_catalog,
    scope_for_tool,
    validate_catalog_against_openapi,
)
from mcp.dispatcher import (
    ADMIN_JOBS_MAX_LIMIT,
    KNOWLEDGE_SEARCH_MAX_LIMIT,
    McpAuditEvent,
    McpRateLimitError,
    McpToolRequestContext,
    ServiceMcpDispatcher,
)
from mcp.manifest import MCP_PERMISSIONS, get_mcp_manifest
from mcp.server import (
    JSONRPC_FORBIDDEN,
    JSONRPC_INVALID_PARAMS,
    JSONRPC_RATE_LIMITED,
    JSONRPC_TIMEOUT,
    OFFICIAL_MCP_SDK_AVAILABLE,
    OFFICIAL_MCP_SDK_STATUS,
    McpSdkUnavailableError,
    McpService,
    McpSettings,
    build_mcp_router,
    build_official_mcp_sdk_server,
)
from platform_core.errors import UnauthorizedError, register_exception_handlers

REPO_ROOT = Path(__file__).resolve().parents[2]
OPENAPI_PATH = REPO_ROOT / "docs" / "Backend_Core_OpenAPI.json"
ALLOWED_ORIGIN = "https://assistant.example.com"


class FakeOAuthVerifier:
    """In-memory OAuth 2.1 token verifier mapping bearer tokens to principals."""

    def __init__(self, tokens: dict[str, McpPrincipal]) -> None:
        self._tokens = tokens

    async def verify_bearer_token(
        self,
        token: str,
        *,
        expected_audience: str,
    ) -> McpPrincipal:
        principal = self._tokens.get(token)
        if principal is None:
            raise UnauthorizedError("Invalid token.", code="UNAUTHORIZED")
        if principal.audience != expected_audience:
            raise UnauthorizedError("Wrong audience.", code="MCP_INVALID_AUDIENCE")
        return principal


class RecordingAuditHook:
    def __init__(self) -> None:
        self.events: list[McpAuditEvent] = []

    async def record(self, event: McpAuditEvent) -> None:
        self.events.append(event)


class DenyingRateLimiter:
    async def check(self, principal: McpPrincipal, tool_name: str) -> None:
        raise McpRateLimitError("Quota exceeded.")


def _build_test_harness(
    *,
    mcp_enabled: bool = True,
    timeout_sec: float = 0.2,
    handlers: dict[str, Any] | None = None,
    rate_limiter: Any | None = None,
) -> tuple[FastAPI, McpService, RecordingAuditHook]:
    catalog = load_tool_catalog(DEFAULT_MCP_CATALOG_PATH)
    dispatcher = ServiceMcpDispatcher(handlers or {})
    tokens = {
        "user-token": McpPrincipal(
            subject="user-1",
            scopes=parse_scopes(
                "read:get_config read:get_intents_id_status read:post_knowledge_search"
            ),
            audience="mcp",
            is_admin=False,
            client_id="cli-app",
        ),
        "admin-token": McpPrincipal(
            subject="admin-1",
            scopes=frozenset(scope_for_tool(name) for name in READ_ONLY_TOOL_NAMES),
            audience="mcp",
            is_admin=True,
            client_id="admin-app",
        ),
        "spoofed-non-admin": McpPrincipal(
            subject="user-2",
            scopes=frozenset({"read:get_admin_jobs", "read:get_config"}),
            audience="mcp",
            is_admin=False,
            client_id="cli-app",
        ),
        "wrong-aud-token": McpPrincipal(
            subject="user-3",
            scopes=frozenset({"read:get_config"}),
            audience="other-api",
            is_admin=False,
        ),
    }
    audit_hook = RecordingAuditHook()
    settings = McpSettings(
        mcp_enabled=mcp_enabled,
        mcp_audience="mcp",
        mcp_allowed_origins=(ALLOWED_ORIGIN,),
        mcp_tool_timeout_sec=timeout_sec,
    )
    service = McpService(
        settings=settings,
        catalog=catalog,
        dispatcher=dispatcher,
        auth_guard=McpAuthGuard(
            verifier=FakeOAuthVerifier(tokens),
            expected_audience="mcp",
            allowed_origins=(ALLOWED_ORIGIN,),
        ),
        rate_limiter=rate_limiter,
        audit_hook=audit_hook,
    )
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(build_mcp_router(service))
    return app, service, audit_hook


def test_catalog_matches_raw_mcp_json_and_openapi() -> None:
    raw = json.loads(DEFAULT_MCP_CATALOG_PATH.read_text(encoding="utf-8"))
    catalog = load_tool_catalog()

    assert len(raw) == 10
    assert len(catalog.tools) == 10
    assert [t["name"] for t in raw] == list(catalog.names) == list(READ_ONLY_TOOL_NAMES)

    for raw_tool, defn in zip(raw, catalog.tools, strict=True):
        assert defn.name == raw_tool["name"]
        assert defn.description == raw_tool["description"]
        assert defn.input_schema == raw_tool["inputSchema"]
        assert defn.input_schema["additionalProperties"] is False
        assert defn.required_scope == f"read:{defn.name}"
        serialized = defn.to_mcp_tool_dict()
        assert "outputSchema" not in serialized

    validate_catalog_against_openapi(catalog, OPENAPI_PATH)


@pytest.mark.parametrize(
    "banned_name",
    [
        "execute_sql",
        "run_shell",
        "delete_files_id",
        "post_admin_settings_key",
        "read_raw_file",
        "dump_credentials",
        "drop_table",
    ],
)
def test_hard_ban_rejects_arbitrary_and_mutating_tools(banned_name: str) -> None:
    with pytest.raises(McpBannedToolError):
        assert_tool_not_banned(banned_name)

    dispatcher = ServiceMcpDispatcher()

    async def _noop(args: dict[str, Any], ctx: McpToolRequestContext) -> dict[str, Any]:
        return {}

    with pytest.raises(McpBannedToolError):
        dispatcher.register(banned_name, _noop)


async def test_mcp_lifecycle_scope_filtering_and_direct_call_blocking() -> None:
    async def _get_config(args: dict[str, Any], ctx: McpToolRequestContext) -> dict[str, Any]:
        return {
            "app_id": "core",
            "modules": ["core", "mcp"],
            "auth_mode": "required",
            "channels": ["web"],
            "currency": "IRR",
            "providers": ["zarinpal"],
        }

    async def _get_admin_jobs(args: dict[str, Any], ctx: McpToolRequestContext) -> dict[str, Any]:
        return {"items": []}

    app, _, audit = _build_test_harness(
        handlers={
            "get_config": _get_config,
            "get_admin_jobs": _get_admin_jobs,
        }
    )
    headers = {
        "Authorization": "Bearer user-token",
        "Origin": ALLOWED_ORIGIN,
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://api.example.com",
    ) as client:
        init_res = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
        )
        assert init_res.status_code == 200
        assert init_res.headers["cache-control"] == "no-store"
        assert init_res.json()["result"]["protocolVersion"] == "2025-06-18"

        notif_res = await client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "method": "initialized"},
        )
        assert notif_res.status_code == 202

        list_res = await client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert list_res.status_code == 200
        visible = {t["name"] for t in list_res.json()["result"]["tools"]}
        assert visible == {"get_config", "get_intents_id_status", "post_knowledge_search"}
        assert "get_admin_jobs" not in visible

        # Direct call to unauthorized tool must be rejected even though handler exists.
        denied_res = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_admin_jobs", "arguments": {}},
            },
        )
        assert denied_res.status_code == 200
        assert denied_res.json()["error"]["code"] == JSONRPC_FORBIDDEN

        # Non-admin principal holding read:get_admin_jobs is still blocked (defense in depth).
        spoof_headers = {
            "Authorization": "Bearer spoofed-non-admin",
            "Origin": ALLOWED_ORIGIN,
        }
        spoof_list = await client.post(
            "/mcp",
            headers=spoof_headers,
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
        )
        assert "get_admin_jobs" not in {
            t["name"] for t in spoof_list.json()["result"]["tools"]
        }
        spoof_call = await client.post(
            "/mcp",
            headers=spoof_headers,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "get_admin_jobs", "arguments": {}},
            },
        )
        assert spoof_call.json()["error"]["code"] == JSONRPC_FORBIDDEN

        # Authorized call succeeds and omits structuredContent (SC-21).
        ok_res = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "get_config", "arguments": {}},
            },
        )
        assert ok_res.status_code == 200
        tool_result = ok_res.json()["result"]
        assert tool_result["isError"] is False
        assert "structuredContent" not in tool_result
        assert json.loads(tool_result["content"][0]["text"])["app_id"] == "core"

    assert any(ev.tool_name == "get_admin_jobs" and ev.outcome == "denied" for ev in audit.events)
    assert any(ev.tool_name == "get_config" and ev.outcome == "ok" for ev in audit.events)


async def test_origin_and_oauth_token_rejection() -> None:
    app, _, _ = _build_test_harness()
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://api.example.com",
    ) as client:
        bad_origin = await client.post(
            "/mcp",
            headers={"Authorization": "Bearer user-token", "Origin": "https://evil.example.com"},
            json=rpc,
        )
        assert bad_origin.status_code == 403

        no_token = await client.post(
            "/mcp",
            headers={"Origin": ALLOWED_ORIGIN},
            json=rpc,
        )
        assert no_token.status_code == 401

        wrong_aud = await client.post(
            "/mcp",
            headers={"Authorization": "Bearer wrong-aud-token", "Origin": ALLOWED_ORIGIN},
            json=rpc,
        )
        assert wrong_aud.status_code == 401


async def test_sanitizers_idempotency_uuid_clamping_and_masking() -> None:
    seen_keys: list[str] = []
    seen_rag_limits: list[int] = []
    seen_job_limits: list[int] = []

    async def _search(args: dict[str, Any], ctx: McpToolRequestContext) -> dict[str, Any]:
        assert ctx.idempotency_key is not None
        uuid.UUID(ctx.idempotency_key)
        seen_keys.append(ctx.idempotency_key)
        seen_rag_limits.append(args["limit"])
        return {
            "excerpts": [f"e{i}" for i in range(10)],
            "document_ids": [f"d{i}" for i in range(10)],
        }

    async def _jobs(args: dict[str, Any], ctx: McpToolRequestContext) -> dict[str, Any]:
        seen_job_limits.append(args["limit"])
        return {
            "items": [{"id": f"j{i}", "state": "done", "attempts": 1} for i in range(150)],
        }

    async def _intent_status(args: dict[str, Any], ctx: McpToolRequestContext) -> dict[str, Any]:
        return {
            "id": "pay-1",
            "intent_id": args["id"],
            "provider": "zarinpal",
            "status": "pending",
            "amount": 500000,
            "refunded": 0,
            "reference": "ZP-SECRET-9876",
            "redirect_url": "https://gateway.example.com/pay/SECRETTOKEN",
        }

    app, _, audit = _build_test_harness(
        handlers={
            "post_knowledge_search": _search,
            "get_admin_jobs": _jobs,
            "get_intents_id_status": _intent_status,
        }
    )
    user_headers = {"Authorization": "Bearer user-token", "Origin": ALLOWED_ORIGIN}
    admin_headers = {"Authorization": "Bearer admin-token", "Origin": ALLOWED_ORIGIN}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://api.example.com",
    ) as client:
        # Two consecutive RAG searches without client Idempotency-Key get distinct UUIDs.
        r1 = await client.post(
            "/mcp",
            headers=user_headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "post_knowledge_search",
                    "arguments": {"query": "سلام", "limit": 999},
                },
            },
        )
        r2 = await client.post(
            "/mcp",
            headers=user_headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "post_knowledge_search",
                    "arguments": {"query": "سلام", "limit": 999},
                },
            },
        )
        assert r1.status_code == r2.status_code == 200
        rag_payload = json.loads(r1.json()["result"]["content"][0]["text"])
        assert len(seen_keys) == 2
        assert seen_keys[0] != seen_keys[1]
        assert seen_rag_limits == [KNOWLEDGE_SEARCH_MAX_LIMIT, KNOWLEDGE_SEARCH_MAX_LIMIT]
        assert len(rag_payload["excerpts"]) == KNOWLEDGE_SEARCH_MAX_LIMIT
        assert len(rag_payload["document_ids"]) == KNOWLEDGE_SEARCH_MAX_LIMIT

        # Admin jobs limit silently clamped to 100.
        jobs_res = await client.post(
            "/mcp",
            headers=admin_headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_admin_jobs", "arguments": {"limit": 999}},
            },
        )
        jobs_payload = json.loads(jobs_res.json()["result"]["content"][0]["text"])
        assert seen_job_limits == [ADMIN_JOBS_MAX_LIMIT]
        assert len(jobs_payload["items"]) == ADMIN_JOBS_MAX_LIMIT

        # Intent status strips redirect_url / sensitive fields and masks reference.
        status_res = await client.post(
            "/mcp",
            headers=user_headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "get_intents_id_status", "arguments": {"id": "int-1"}},
            },
        )
        status_payload = json.loads(status_res.json()["result"]["content"][0]["text"])
        assert set(status_payload.keys()) == {"status", "reference"}
        assert status_payload["status"] == "pending"
        assert status_payload["reference"].endswith("9876")
        assert "SECRET" not in status_payload["reference"]
        assert "redirect_url" not in status_res.text

    # Audit logs hash the idempotency key rather than storing the raw UUID.
    rag_events = [e for e in audit.events if e.tool_name == "post_knowledge_search"]
    assert all(
        e.idempotency_key_hash and e.idempotency_key_hash not in seen_keys
        for e in rag_events
    )


async def test_timeout_extra_args_banned_call_rate_limit_and_duplicate_keys() -> None:
    async def _slow(args: dict[str, Any], ctx: McpToolRequestContext) -> dict[str, Any]:
        await asyncio.sleep(0.5)
        return {}

    app, _, _ = _build_test_harness(timeout_sec=0.05, handlers={"get_config": _slow})
    headers = {"Authorization": "Bearer user-token", "Origin": ALLOWED_ORIGIN}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://api.example.com",
    ) as client:
        timeout_res = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_config", "arguments": {}},
            },
        )
        assert timeout_res.json()["error"]["code"] == JSONRPC_TIMEOUT

        extra_res = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "get_config", "arguments": {"unexpected": 1}},
            },
        )
        assert extra_res.json()["error"]["code"] == JSONRPC_INVALID_PARAMS

        for bad_tool in ("execute_sql", "run_shell", "delete_files_id"):
            ban_res = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": bad_tool, "arguments": {}},
                },
            )
            assert ban_res.json()["error"]["code"] == JSONRPC_INVALID_PARAMS

        dup_res = await client.post(
            "/mcp",
            headers={**headers, "Content-Type": "application/json"},
            content=b'{"jsonrpc":"2.0","id":1,"method":"tools/list","method":"initialize"}',
        )
        assert dup_res.status_code == 400

    rl_app, _, _ = _build_test_harness(rate_limiter=DenyingRateLimiter())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rl_app),
        base_url="https://api.example.com",
    ) as client:
        rl_res = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "get_config", "arguments": {}},
            },
        )
        assert rl_res.json()["error"]["code"] == JSONRPC_RATE_LIMITED


async def test_pkce_manifest_disabled_default_and_sdk_probe() -> None:
    verifier = "a" * 43
    challenge = compute_pkce_s256_challenge(verifier)
    assert validate_pkce_public_client(
        code_verifier=verifier,
        code_challenge=challenge,
        code_challenge_method="S256",
        redirect_uri="http://127.0.0.1:8080/cb",
    )
    assert not validate_pkce_public_client(
        code_verifier=verifier,
        code_challenge=verifier,
        code_challenge_method="plain",
    )
    assert not validate_pkce_public_client(
        code_verifier=verifier,
        code_challenge=challenge,
        code_challenge_method="S256",
        redirect_uri="http://evil.example.com/cb",
    )

    # Disabled by default -> zero exposed routes in manifest and HTTP 404 on /mcp.
    assert McpSettings().mcp_enabled is False
    disabled_app, disabled_service, _ = _build_test_harness(mcp_enabled=False)
    manifest = get_mcp_manifest(disabled_service)
    assert manifest.module_id == "mcp"
    assert manifest.routers == ()
    assert manifest.permissions == MCP_PERMISSIONS
    assert len(manifest.permissions) == 10
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=disabled_app),
        base_url="https://api.example.com",
    ) as client:
        disabled_res = await client.post(
            "/mcp",
            headers={"Authorization": "Bearer user-token", "Origin": ALLOWED_ORIGIN},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert disabled_res.status_code == 404

    enabled_app, enabled_service, _ = _build_test_harness(mcp_enabled=True)
    enabled_manifest = get_mcp_manifest(enabled_service)
    assert len(enabled_manifest.routers) == 1
    assert "/mcp" in {
        getattr(route, "path", None) for route in enabled_manifest.routers[0].router.routes
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=enabled_app),
        base_url="https://api.example.com",
    ) as client:
        enabled_res = await client.post(
            "/mcp",
            headers={"Origin": ALLOWED_ORIGIN},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert enabled_res.status_code == 401

    if not OFFICIAL_MCP_SDK_AVAILABLE:
        assert OFFICIAL_MCP_SDK_STATUS == "EXTERNAL_VERIFICATION_REQUIRED"
        with pytest.raises(McpSdkUnavailableError, match="EXTERNAL_VERIFICATION_REQUIRED"):
            build_official_mcp_sdk_server(enabled_service)
