"""Unit tests for the local development full-platform ASGI factory."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from core.dev_runtime import create_local_dev_app
from platform_core.errors import StartupError
from registry.bootstrap import FULL_PLATFORM_MODULE_IDS


@pytest.mark.asyncio
async def test_local_dev_app_boots_all_modules_and_docs(tmp_path: Path) -> None:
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

        ready = await client.get("/api/v1/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {"ok": True}

        cfg = await client.get("/api/v1/config")
        assert cfg.status_code == 200
        assert set(cfg.json()["modules"]) == set(FULL_PLATFORM_MODULE_IDS)

        docs = await client.get("/docs")
        assert docs.status_code == 200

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
