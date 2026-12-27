"""Local-dev-only Demo UI static routes, local-download helper, and dev token minter.

STRICTLY FOR LOCAL DEVELOPMENT/TESTING: only mounted by ``core.dev_runtime:create_local_dev_app``.
Never import or mount this module from production ``core.main:create_app``.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from pathlib import Path

import jwt
from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse

from mcp.catalog import READ_ONLY_TOOL_NAMES, scope_for_tool
from platform_core.clock import Clock
from platform_core.errors import NotFoundError, UnauthorizedError
from platform_identity.jwt_keys import JWT_ALGORITHM, JwtKeyManager
from platform_storage.adapter import (
    InvalidUploadTokenError,
    ObjectNotFoundError,
    PathTraversalError,
    verify_hmac_token,
)
from platform_storage.local_adapter import LocalFilesystemAdapter

_DEMO_UI_DIR = Path(__file__).resolve().parents[2] / "demo_ui"
_ALLOWED_DEMO_ASSETS: Mapping[str, str] = {
    "index.html": "text/html; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "modules_core.js": "application/javascript; charset=utf-8",
    "modules_platform.js": "application/javascript; charset=utf-8",
}
_DEMO_UI_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self' ws://127.0.0.1:8000 ws://localhost:8000; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)
_DEV_SERVICE_SCOPES: tuple[str, ...] = (
    "post_internal_intents",
    "post_internal_files_from_artifact",
    "post_internal_files_id_download_url",
    "get_internal_files_id_metadata",
)


def _mint_scoped_rs256(
    jwt_keys: JwtKeyManager,
    *,
    sub: str,
    sid: str,
    audience: str,
    typ: str,
    scopes: list[str],
    ttl_seconds: int = 3600,
) -> str:
    active = jwt_keys._keys[jwt_keys.active_kid]
    if active.private_key_pem is None:
        raise RuntimeError("Active signing key lacks a private key.")
    now_ts = int(jwt_keys._clock.now().timestamp())
    claims = {
        "sub": sub,
        "sid": sid,
        "jti": uuid.uuid4().hex,
        "iss": jwt_keys.issuer,
        "aud": audience,
        "iat": now_ts,
        "nbf": now_ts,
        "exp": now_ts + ttl_seconds,
        "typ": typ,
        "scope": " ".join(scopes),
        "scopes": scopes,
    }
    return jwt.encode(
        claims,
        active.private_key_pem,
        algorithm=JWT_ALGORITHM,
        headers={"kid": jwt_keys.active_kid, "typ": "JWT"},
    )


def mount_dev_ui_and_helpers(
    app: FastAPI,
    *,
    storage_adapter: LocalFilesystemAdapter,
    storage_signing_secret: bytes,
    jwt_keys: JwtKeyManager,
    clock: Clock,
    service_audience: str = "core-service",
    mcp_audience: str = "mcp",
) -> None:
    """Attach local-only Demo UI, signed file download, and dev token endpoints."""

    @app.get("/", include_in_schema=False)
    async def dev_root_redirect() -> RedirectResponse:
        return RedirectResponse(url="/demo", status_code=307)

    @app.get("/demo", include_in_schema=False)
    async def dev_demo_index() -> FileResponse:
        index_path = _DEMO_UI_DIR / "index.html"
        if not index_path.is_file():
            raise NotFoundError("Demo UI index not found.", code="NOT_FOUND")
        return FileResponse(
            index_path,
            media_type="text/html; charset=utf-8",
            headers={
                "Content-Security-Policy": _DEMO_UI_CSP,
                "Cache-Control": "no-store",
            },
        )

    @app.get("/demo/{asset}", include_in_schema=False)
    async def dev_demo_asset(asset: str) -> FileResponse:
        media_type = _ALLOWED_DEMO_ASSETS.get(asset)
        if media_type is None:
            raise NotFoundError("Demo asset not found.", code="NOT_FOUND")
        target = (_DEMO_UI_DIR / asset).resolve()
        if not target.is_relative_to(_DEMO_UI_DIR.resolve()) or not target.is_file():
            raise NotFoundError("Demo asset not found.", code="NOT_FOUND")
        return FileResponse(
            target,
            media_type=media_type,
            headers={
                "Content-Security-Policy": _DEMO_UI_CSP,
                "Cache-Control": "no-store",
            },
        )

    @app.get("/api/v1/files/local-download/{token}", include_in_schema=False)
    async def dev_local_download(token: str) -> Response:
        try:
            claims = verify_hmac_token(
                token,
                signing_secret=storage_signing_secret,
                expected_mode="download",
                now=clock.now(),
            )
            stat = await storage_adapter.stat_object(claims.object_key)
        except InvalidUploadTokenError as exc:
            raise UnauthorizedError(str(exc), code="DOWNLOAD_TOKEN_INVALID") from exc
        except (ObjectNotFoundError, PathTraversalError) as exc:
            raise NotFoundError("File object not found.", code="NOT_FOUND") from exc

        headers = {
            "Content-Disposition": (
                f'{claims.disposition}; filename="{claims.file_id}"'
            ),
            "Content-Length": str(stat.size_bytes),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        }
        return StreamingResponse(
            storage_adapter.open_stream(claims.object_key),
            status_code=200,
            media_type="application/octet-stream",
            headers=headers,
        )

    @app.post("/demo/api/mint-dev-tokens", include_in_schema=False)
    async def dev_mint_tokens() -> dict[str, object]:
        mcp_scopes = [scope_for_tool(name) for name in READ_ONLY_TOOL_NAMES]
        mcp_token = _mint_scoped_rs256(
            jwt_keys,
            sub="dev-demo-user",
            sid="dev-mcp-session",
            audience=mcp_audience,
            typ="access",
            scopes=mcp_scopes,
        )
        service_token = _mint_scoped_rs256(
            jwt_keys,
            sub="dev-demo-service",
            sid="dev-service-session",
            audience=service_audience,
            typ="service",
            scopes=list(_DEV_SERVICE_SCOPES),
        )
        return {
            "mcp_token": mcp_token,
            "mcp_audience": mcp_audience,
            "mcp_scopes": mcp_scopes,
            "service_token": service_token,
            "service_audience": service_audience,
            "service_scopes": list(_DEV_SERVICE_SCOPES),
            "expires_in": 3600,
        }


__all__ = ["mount_dev_ui_and_helpers"]
