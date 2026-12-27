"""Unit & integration checks for local dev runtime, scoped docs CSP, and Demo UI."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from core.dev_runtime import create_local_dev_app
from platform_core.errors import StartupError
from registry.bootstrap import FULL_PLATFORM_MODULE_IDS


@pytest.mark.asyncio
async def test_local_dev_app_boots_all_modules_and_scoped_docs_csp(tmp_path: Path) -> None:
    app = create_local_dev_app(data_dir=tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as client,
    ):
        live = await client.get("/api/v1/health/live")
        assert live.status_code == 200
        assert live.json() == {"ok": True}
        assert (
            live.headers.get("content-security-policy")
            == "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        )

        ready = await client.get("/api/v1/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {"ok": True}

        cfg = await client.get("/api/v1/config")
        assert cfg.status_code == 200
        assert set(cfg.json()["modules"]) == set(FULL_PLATFORM_MODULE_IDS)

        docs = await client.get("/docs")
        assert docs.status_code == 200
        assert "SwaggerUIBundle" in docs.text
        docs_csp = docs.headers.get("content-security-policy", "")
        assert "https://cdn.jsdelivr.net" in docs_csp
        assert "default-src 'none'" not in docs_csp

        redoc = await client.get("/redoc")
        assert redoc.status_code == 200
        assert "redoc" in redoc.text.lower()
        redoc_csp = redoc.headers.get("content-security-policy", "")
        assert "worker-src 'self' blob:" in redoc_csp
        assert "default-src 'none'" not in redoc_csp

        openapi = await client.get("/openapi.json")
        assert openapi.status_code == 200
        paths = openapi.json()["paths"]
        op_count = sum(
            1
            for item in paths.values()
            for method, operation in item.items()
            if method in {"get", "post", "put", "patch", "delete"}
            and isinstance(operation, dict)
            and "operationId" in operation
        )
        assert op_count >= 115


@pytest.mark.asyncio
async def test_demo_ui_assets_dev_tokens_and_local_download_roundtrip(tmp_path: Path) -> None:
    app = create_local_dev_app(data_dir=tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as client,
    ):
        root = await client.get("/", follow_redirects=False)
        assert root.status_code == 307
        assert root.headers["location"] == "/demo"

        for path in (
            "/demo",
            "/demo/styles.css",
            "/demo/app.js",
            "/demo/modules_core.js",
            "/demo/modules_platform.js",
        ):
            resp = await client.get(path)
            assert resp.status_code == 200, f"failed loading {path}"
            assert "script-src 'self'" in resp.headers.get("content-security-policy", "")

        assert (await client.get("/demo/nonexistent.js")).status_code == 404
        assert (await client.get("/demo/..%2F..%2FREADME.md")).status_code == 404

        minted = await client.post("/demo/api/mint-dev-tokens")
        assert minted.status_code == 200
        tokens = minted.json()

        mcp_resp = await client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {tokens['mcp_token']}",
                "Origin": "http://127.0.0.1:8000",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert mcp_resp.status_code == 200
        # Non-admin dev MCP token sees the 5 public/user read-only tools (5 admin tools stay gated).
        assert len(mcp_resp.json()["result"]["tools"]) == 5

        intent_resp = await client.post(
            "/api/v1/internal/intents",
            headers={
                "Authorization": f"Bearer {tokens['service_token']}",
                "Idempotency-Key": "dev-intent-key-1",
            },
            json={"subject": "demo_order", "reference": "REF-1", "amount": 50000},
        )
        assert intent_resp.status_code in (200, 201)
        assert intent_resp.json()["amount"] == 50000

        # Real 3-step file upload + confirm + local-download roundtrip
        email = "dl_roundtrip@example.com"
        password = "StrongPass!12345"
        assert (
            await client.post(
                "/api/v1/auth/register",
                json={"name": "DL User", "email": email, "password": password},
            )
        ).status_code == 202
        login = await client.post(
            "/api/v1/auth/login",
            json={"identifier": email, "password": password},
        )
        assert login.status_code == 200
        auth_header = {"Authorization": f"Bearer {login.json()['access_token']}"}

        payload = b"hello local download bytes"
        up = await client.post(
            "/api/v1/files/upload-url",
            headers={**auth_header, "Idempotency-Key": "up-key-1"},
            json={"filename": "note.txt", "content_type": "text/plain", "size": len(payload)},
        )
        assert up.status_code == 200
        upload_url = up.json()["url"].replace("http://127.0.0.1:8000", "")
        put_resp = await client.put(
            upload_url,
            headers={"Content-Type": "text/plain"},
            content=payload,
        )
        assert put_resp.status_code == 200
        conf = await client.post(
            f"/api/v1/files/{up.json()['id']}/confirm",
            headers={**auth_header, "Idempotency-Key": "conf-key-1"},
        )
        assert conf.status_code == 200
        dl_url = conf.json()["url"].replace("http://127.0.0.1:8000", "")
        dl_resp = await client.get(dl_url)
        assert dl_resp.status_code == 200
        assert dl_resp.content == payload


@pytest.mark.parametrize("env_var,env_val", [("ENVIRONMENT", "production"), ("APP_ENV", "staging")])
def test_local_dev_app_refuses_prod_and_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    env_val: str,
) -> None:
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv(env_var, env_val)

    with pytest.raises(StartupError, match="strictly for local development"):
        create_local_dev_app(data_dir=tmp_path)
