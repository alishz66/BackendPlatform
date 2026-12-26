"""Security middleware, single-owner CORS, CSRF, rate limit, SSRF, audit, and Alembic tests."""

from __future__ import annotations

import io
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi import APIRouter, Depends, Request, Response
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import create_engine, inspect

from audit import AuditService
from cache.backends import InMemoryRedisBackend
from cache.clients import RedisControlClient
from cache.namespace import KeyNamespace
from configuration import load_settings
from core.main import create_app
from platform_core.context import DEFAULT_REQUEST_ID_HEADER
from platform_core.errors import ConflictError, ForbiddenError, UnauthorizedError
from platform_core.ports import OpsMetricsPort
from platform_core.schemas import Error
from platform_db import Base, DatabaseConfig, DatabaseManager
from platform_observability import (
    REDACTED,
    JsonLogFormatter,
    MetricsRegistry,
    mask_ip,
    redact_mapping,
    redact_string,
    redact_url_query,
    reset_trace_id,
    sanitize_labels,
    set_trace_id,
    validate_label_names,
)
from registry import ModuleManifest, RouterMount, build_core_registry
from security import (
    CSRF_HEADER_NAME,
    HSTS_VALUE,
    CSRFProtector,
    EncryptionProvider,
    NullEncryptionProvider,
    SSRFValidationError,
    extract_client_ip,
    generate_csrf_token,
    is_blocked_ip,
    rate_limit_dependency,
    require_csrf_token,
    validate_outbound_url,
    verify_csrf_token,
)
from security.headers import _parse_trusted_networks

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
WEB_ORIGIN = "https://app.example.com"
ADMIN_ORIGIN = "https://admin.example.com"
WS_ORIGIN = "https://ws.example.com"


class _EchoPayload(BaseModel):
    name: str


def _make_control_client(
    *, failing: bool = False
) -> tuple[RedisControlClient, InMemoryRedisBackend]:
    backend = InMemoryRedisBackend()
    if failing:
        backend.set_failure(ConnectionError("redis control unavailable"))
    ns = KeyNamespace(env="test", app_id="sec-app")
    return RedisControlClient(backend, ns, hmac_secret="test-control-secret-key"), backend


def _build_security_app(
    *,
    control_client: RedisControlClient | None = None,
    environment: str = "test",
    allowed_hosts: str = "",
    trusted_proxy_ips: tuple[str, ...] = (),
    max_body_bytes: int = 1_048_576,
) -> Any:
    router = APIRouter(prefix="/api/v1")

    @router.get("/sec/ok")
    async def ok_route(response: Response) -> dict[str, Any]:
        response.headers["Vary"] = "Accept-Encoding"
        return {"ok": True}

    @router.get("/sec/401")
    async def err_401() -> dict[str, Any]:
        raise UnauthorizedError("Auth required.")

    @router.get("/sec/403")
    async def err_403() -> dict[str, Any]:
        raise ForbiddenError("Denied.")

    @router.get("/sec/409")
    async def err_409() -> dict[str, Any]:
        raise ConflictError("Conflict.")

    @router.post("/sec/422")
    async def err_422(payload: _EchoPayload) -> dict[str, Any]:
        return {"name": payload.name}

    @router.get(
        "/sec/429",
        dependencies=[Depends(rate_limit_dependency("sec_test", limit=1, window_seconds=60))],
    )
    async def err_429() -> dict[str, Any]:
        return {"ok": True}

    @router.get("/sec/500")
    async def err_500() -> dict[str, Any]:
        raise RuntimeError("secret-boom-never-leak")

    @router.get("/sec/ip")
    async def echo_ip(request: Request) -> dict[str, str]:
        return {"client_ip": str(request.scope.get("state", {}).get("client_ip", ""))}

    @router.get("/sec/sandbox")
    async def sandbox_route(response: Response) -> dict[str, bool]:
        response.headers["Content-Security-Policy"] = "sandbox"
        return {"ok": True}

    @router.post("/sec/upload-check")
    async def regular_body(request: Request) -> dict[str, int]:
        return {"bytes": len(await request.body())}

    @router.post("/files/local-upload/{token}")
    async def local_upload(token: str, request: Request) -> dict[str, Any]:
        return {"token": token, "bytes": len(await request.body())}

    @router.get("/admin/sec-check")
    async def admin_check() -> dict[str, bool]:
        return {"admin": True}

    @router.get("/realtime/ws-check")
    async def ws_check() -> dict[str, bool]:
        return {"ws": True}

    env: dict[str, str] = {
        "ENVIRONMENT": environment,
        "APP_ID": "sec-app",
        "ENABLED_MODULES": "sec",
        "WEB_ORIGINS": WEB_ORIGIN,
        "ADMIN_ORIGINS": ADMIN_ORIGIN,
        "WS_ALLOWED_ORIGINS": WS_ORIGIN,
    }
    if allowed_hosts:
        env["ALLOWED_HOSTS"] = allowed_hosts
    if environment == "production":
        env.update(
            {
                "APP_URL": "https://api.myservice.ir",
                "WEB_ORIGINS": "https://app.myservice.ir",
                "ADMIN_ORIGINS": "https://admin.myservice.ir",
                "WS_ALLOWED_ORIGINS": "https://ws.myservice.ir",
                "ALLOWED_HOSTS": allowed_hosts or "api.myservice.ir",
                "DB_URL": "postgresql+asyncpg://app:strongpass@db.internal:5432/appdb",
                "REDIS_CACHE_URL": "redis://cache.internal:6379/0",
                "REDIS_CONTROL_URL": "redis://control.internal:6379/0",
                "SESSION_SECRET": "a-very-strong-unique-session-secret-001",
                "ENCRYPTION_MASTER_KEY": "a-very-strong-unique-master-key-002",
            }
        )

    settings = load_settings(env=env)
    registry = build_core_registry(
        [ModuleManifest(module_id="sec", version="4.0.0", routers=(RouterMount(router),))]
    )
    return create_app(
        settings=settings,
        registry=registry,
        redis_control=control_client,
        trusted_proxy_ips=trusted_proxy_ips,
        max_body_bytes=max_body_bytes,
    )


def test_cors_preflight_and_all_status_codes() -> None:
    control, _ = _make_control_client()
    app = _build_security_app(control_client=control)

    with TestClient(app, raise_server_exceptions=False) as client:
        # Preflight OPTIONS executes BEFORE auth and returns exact allow headers + Vary.
        preflight = client.options(
            "/api/v1/sec/401",
            headers={
                "Origin": WEB_ORIGIN,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Authorization, X-CSRF-Token",
            },
        )
        assert preflight.status_code == 204
        assert preflight.headers["access-control-allow-origin"] == WEB_ORIGIN
        assert preflight.headers["access-control-allow-credentials"] == "true"
        assert preflight.headers["access-control-max-age"] == "600"
        assert "X-Request-ID" in preflight.headers["access-control-expose-headers"]
        assert "ETag" in preflight.headers["access-control-expose-headers"]
        assert "Retry-After" in preflight.headers["access-control-expose-headers"]
        assert "Location" in preflight.headers["access-control-expose-headers"]
        assert preflight.headers["cache-control"] == "no-store"
        vary_tokens = {v.strip().lower() for v in preflight.headers["vary"].split(",")}
        assert {"origin", "access-control-request-method", "access-control-request-headers"} <= (
            vary_tokens
        )

        # Existing Vary header preserved on 200.
        ok_resp = client.get("/api/v1/sec/ok", headers={"Origin": WEB_ORIGIN})
        assert ok_resp.status_code == 200
        assert ok_resp.headers["access-control-allow-origin"] == WEB_ORIGIN
        assert "accept-encoding" in ok_resp.headers["vary"].lower()
        assert "origin" in ok_resp.headers["vary"].lower()

        # First call primes rate limit; second yields 429.
        assert client.get("/api/v1/sec/429", headers={"Origin": WEB_ORIGIN}).status_code == 200

        cases: list[tuple[str, str, int, dict[str, Any] | None]] = [
            ("GET", "/api/v1/sec/401", 401, None),
            ("GET", "/api/v1/sec/403", 403, None),
            ("GET", "/api/v1/sec/409", 409, None),
            ("POST", "/api/v1/sec/422", 422, {"wrong": 1}),
            ("GET", "/api/v1/sec/429", 429, None),
            ("GET", "/api/v1/sec/500", 500, None),
        ]
        for method, path, expected_status, body in cases:
            resp = client.request(method, path, headers={"Origin": WEB_ORIGIN}, json=body)
            assert resp.status_code == expected_status, f"{method} {path} -> {resp.status_code}"
            assert resp.headers.get("access-control-allow-origin") == WEB_ORIGIN
            assert resp.headers.get("access-control-allow-credentials") == "true"
            assert resp.headers.get("cache-control") == "no-store"
            assert "ETag" in resp.headers.get("access-control-expose-headers", "")
            assert resp.headers.get(DEFAULT_REQUEST_ID_HEADER)
            assert "secret-boom-never-leak" not in resp.text
            if expected_status == 429:
                assert int(resp.headers["retry-after"]) >= 1
                assert Error.model_validate(resp.json()).code == "RATE_LIMITED"


def test_cors_rejects_disallowed_null_wildcard_endswith_and_admin_cross_origin() -> None:
    app = _build_security_app()
    disallowed = [
        "https://evil.example.com",
        "null",
        "*",
        "https://evil-app.example.com",
        "https://app.example.com.evil.com",
        "https://app.example.com/",
    ]
    with TestClient(app, raise_server_exceptions=False) as client:
        for origin in disallowed:
            resp = client.get("/api/v1/sec/ok", headers={"Origin": origin})
            assert resp.status_code == 403
            assert "access-control-allow-origin" not in resp.headers
            assert Error.model_validate(resp.json()).code == "CORS_ORIGIN_FORBIDDEN"

            preflight = client.options(
                "/api/v1/sec/ok",
                headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
            )
            assert preflight.status_code == 403
            assert "access-control-allow-origin" not in preflight.headers

        # ADMIN_ORIGINS vs WEB_ORIGINS strict path isolation.
        web_on_admin = client.get("/api/v1/admin/sec-check", headers={"Origin": WEB_ORIGIN})
        assert web_on_admin.status_code == 403
        assert "access-control-allow-origin" not in web_on_admin.headers

        admin_on_admin = client.get("/api/v1/admin/sec-check", headers={"Origin": ADMIN_ORIGIN})
        assert admin_on_admin.status_code == 200
        assert admin_on_admin.headers["access-control-allow-origin"] == ADMIN_ORIGIN
        assert admin_on_admin.headers["cache-control"] == "no-store"

        # Host-based admin isolation.
        web_on_admin_host = client.get(
            "/api/v1/sec/ok",
            headers={"Origin": WEB_ORIGIN, "Host": "admin.myservice.ir"},
        )
        assert web_on_admin_host.status_code == 403


def test_security_headers_hsts_trusted_proxy_and_max_body_bytes() -> None:
    app = _build_security_app(
        allowed_hosts="testserver",
        trusted_proxy_ips=("10.0.0.10/32",),
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/v1/sec/ok")
        assert resp.status_code == 200
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["referrer-policy"] == "no-referrer"
        assert "default-src 'none'" in resp.headers["content-security-policy"]
        assert "strict-transport-security" not in resp.headers

        # Preserve route-specific stricter CSP (e.g., inline file sandbox).
        sandbox = client.get("/api/v1/sec/sandbox")
        assert sandbox.headers["content-security-policy"] == "sandbox"

        # Untrusted Host rejected with CORS headers preserved for allowed origin.
        bad_host = client.get(
            "/api/v1/sec/ok",
            headers={"Host": "evil.host", "Origin": WEB_ORIGIN},
        )
        assert bad_host.status_code == 400
        assert Error.model_validate(bad_host.json()).code == "INVALID_HOST"
        assert bad_host.headers.get("access-control-allow-origin") == WEB_ORIGIN

        # Oversized JSON body > 1 MiB rejected with 413 (with CORS header).
        oversized = b"x" * (1_048_576 + 10)
        too_big = client.post(
            "/api/v1/sec/upload-check",
            content=oversized,
            headers={"Origin": WEB_ORIGIN, "Content-Type": "application/octet-stream"},
        )
        assert too_big.status_code == 413
        assert Error.model_validate(too_big.json()).code == "PAYLOAD_TOO_LARGE"
        assert too_big.headers.get("access-control-allow-origin") == WEB_ORIGIN

        # Dedicated local-upload route explicitly exempt from MAX_BODY_BYTES.
        upload_ok = client.post(
            "/api/v1/files/local-upload/tok-123",
            content=oversized,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert upload_ok.status_code == 200
        assert upload_ok.json()["bytes"] == len(oversized)

        # Path traversal attempt does NOT receive upload exemption.
        traversal = client.post(
            "/api/v1/files/local-upload/../sec/upload-check",
            content=oversized,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert traversal.status_code == 413

    # Production HSTS enabled strictly on HTTPS.
    prod_app = _build_security_app(
        environment="production",
        allowed_hosts="api.myservice.ir",
        trusted_proxy_ips=("10.0.0.10/32",),
    )
    with TestClient(prod_app, base_url="https://api.myservice.ir") as prod_client:
        hsts_resp = prod_client.get("/api/v1/sec/ok")
        assert hsts_resp.headers["strict-transport-security"] == HSTS_VALUE

    # Proxy IP extraction anti-spoofing check.
    trusted_nets = _parse_trusted_networks(("10.0.0.10/32", "10.0.0.11/32"))
    from starlette.datastructures import Headers

    spoofed_hdrs = Headers({"x-forwarded-for": "1.2.3.4, 203.0.113.9"})
    assert extract_client_ip(spoofed_hdrs, "198.51.100.5", trusted_nets) == "198.51.100.5"
    trusted_hdrs = Headers({"x-forwarded-for": "1.2.3.4, 203.0.113.9, 10.0.0.11"})
    assert extract_client_ip(trusted_hdrs, "10.0.0.10", trusted_nets) == "203.0.113.9"


def test_csrf_bind_and_mismatch() -> None:
    secret = "csrf-super-secret-value-for-test"
    protector = CSRFProtector(secret)
    token = protector.issue("sess-1")
    assert CSRF_HEADER_NAME == "X-CSRF-Token"
    assert protector.verify("sess-1", token) is True
    assert protector.verify("sess-2", token) is False
    assert verify_csrf_token(secret, "sess-1", None) is False
    assert verify_csrf_token(secret, "sess-1", "malformed") is False
    other_tok = generate_csrf_token("other-secret", "sess-1")
    assert verify_csrf_token(secret, "sess-1", other_tok) is False

    with pytest.raises(ForbiddenError) as exc_info:
        require_csrf_token(secret, "sess-2", token)
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "CSRF_INVALID"


def test_rate_limit_control_outage_returns_503() -> None:
    failing_control, _ = _make_control_client(failing=True)
    app = _build_security_app(control_client=failing_control)
    with TestClient(app) as client:
        resp = client.get("/api/v1/sec/429", headers={"Origin": WEB_ORIGIN})
        assert resp.status_code == 503
        assert Error.model_validate(resp.json()).code == "SERVICE_UNAVAILABLE"
        assert resp.headers.get("access-control-allow-origin") == WEB_ORIGIN

    # Missing redis_control also fails closed with 503.
    unwired_app = _build_security_app(control_client=None)
    with TestClient(unwired_app) as client:
        resp2 = client.get("/api/v1/sec/429")
        assert resp2.status_code == 503
        assert Error.model_validate(resp2.json()).code == "SERVICE_UNAVAILABLE"


def test_ssrf_validator_and_null_encryption_provider() -> None:
    blocked_urls = [
        "http://169.254.169.254/latest/meta-data/",
        "https://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1/admin",
        "http://[::ffff:127.0.0.1]/admin",
        "http://[::ffff:169.254.169.254]/meta",
        "https://10.0.0.1/internal",
        "https://evil.example.org/hook",
        "http://api.partner.ir/hook",
        "https://user:pass@api.partner.ir/hook",
    ]
    for bad_url in blocked_urls:
        with pytest.raises(SSRFValidationError) as exc_info:
            validate_outbound_url(bad_url, allowed_hosts=("api.partner.ir",), allow_http=False)
        assert exc_info.value.code == "SSRF_BLOCKED"

    assert is_blocked_ip("::ffff:127.0.0.1") is True
    assert is_blocked_ip("100.64.0.1") is True
    assert is_blocked_ip("93.184.216.34") is False

    safe_url = validate_outbound_url(
        "https://api.partner.ir/v1/webhook",
        allowed_hosts=("api.partner.ir",),
        dns_resolver=lambda _host, _port: ["93.184.216.34"],
    )
    assert safe_url == "https://api.partner.ir/v1/webhook"

    with pytest.raises(SSRFValidationError):
        validate_outbound_url(
            "https://api.partner.ir/v1/webhook",
            allowed_hosts=("api.partner.ir",),
            dns_resolver=lambda _host, _port: ["127.0.0.1"],
        )

    provider = NullEncryptionProvider()
    assert isinstance(provider, EncryptionProvider)
    with pytest.raises(Exception) as enc_err:
        provider.encrypt(b"secret")
    assert getattr(enc_err.value, "code", None) == "ENCRYPTION_NOT_CONFIGURED"


def test_redaction_json_logging_and_low_cardinality_metrics() -> None:
    sample_jwt = "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature123"
    raw = {
        "Authorization": f"Bearer {sample_jwt}",
        "Cookie": "sid=super-cookie",
        "Set-Cookie": "sid=new-cookie",
        "X-CSRF-Token": "csrf-secret",
        "x-api-key": "api-secret-key",
        "password": "my-password",
        "otp": "654321",
        "code": "112233",
        "token": "opaque-tok",
        "refresh_token": "rt-secret",
        "secret": "top-secret",
        "api_key": "k-secret",
        "nested": {
            "callback": (
                "https://app.ir/cb?Authority=AUTH999&trackId=TRK888"
                "&trans_id=TX777&amount=50000&ok=1"
            ),
            "note": f"called with Bearer {sample_jwt} and done",
        },
        "action": "auth.login",
    }
    redacted = redact_mapping(raw)
    serialized = json.dumps(redacted)
    for leaked in (
        sample_jwt,
        "super-cookie",
        "new-cookie",
        "csrf-secret",
        "api-secret-key",
        "my-password",
        "654321",
        "112233",
        "opaque-tok",
        "rt-secret",
        "top-secret",
        "k-secret",
        "AUTH999",
        "TRK888",
        "TX777",
        "50000",
    ):
        assert leaked not in serialized
    assert redacted["Authorization"] == REDACTED
    assert redacted["action"] == "auth.login"
    assert "ok=1" in redacted["nested"]["callback"]
    assert "AUTH999" not in redact_url_query(raw["nested"]["callback"])
    assert sample_jwt not in redact_string(f"Bearer {sample_jwt}")
    assert mask_ip("192.0.2.42") == "192.0.2.x"
    assert mask_ip("::ffff:192.0.2.42") == "192.0.2.x"

    # JSON formatter produces valid JSON with request_id, trace_id, and redacted extra.
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonLogFormatter())
    test_logger = logging.getLogger("test.redaction.json")
    test_logger.handlers = [handler]
    test_logger.propagate = False
    test_logger.setLevel(logging.INFO)
    tok = set_trace_id("trace-xyz-1")
    try:
        test_logger.info(
            "login attempt Bearer %s",
            sample_jwt,
            extra={
                "request_id": "req-log-1",
                "otp": "998877",
                "Cookie": "raw-cookie-val",
                "outcome": "ok",
            },
        )
    finally:
        reset_trace_id(tok)
    log_obj = json.loads(stream.getvalue().strip())
    assert log_obj["request_id"] == "req-log-1"
    assert log_obj["trace_id"] == "trace-xyz-1"
    assert log_obj["otp"] == REDACTED
    assert log_obj["Cookie"] == REDACTED
    assert log_obj["outcome"] == "ok"
    assert sample_jwt not in stream.getvalue()
    assert "998877" not in stream.getvalue()
    assert "raw-cookie-val" not in stream.getvalue()

    # Low-cardinality metrics enforcement.
    metrics = MetricsRegistry(app_id="sec-app", env="test", version="4.0.0")
    assert isinstance(metrics, OpsMetricsPort)
    for bad_label in ("user_id", "mobile", "payment_id", "session_id"):
        with pytest.raises(ValueError):
            validate_label_names([bad_label])
    assert sanitize_labels(
        {"app_id": "a", "user_id": "u1", "mobile": "0912", "payment_id": "p1", "session_id": "s1"}
    ) == {"app_id": "a"}
    metrics.record_http_request(
        route_template="/api/v1/sec/ok",
        method="GET",
        status=200,
        duration_seconds=0.01,
    )
    prom_bytes, _ = metrics.render_prometheus()
    prom_text = prom_bytes.decode("utf-8")
    assert "platform_http_requests_total" in prom_text
    assert "user_id=" not in prom_text


def test_redaction_bare_tokens_qa01() -> None:
    for sample in (
        "token=abc123",
        "reset_token=rst999",
        "reauth_token=ra888",
        "mfa_ticket=mfa777",
        "mfa_code=123456",
        "totp=654321",
    ):
        assert redact_string(sample).endswith(REDACTED), sample
    # Non-secret error code field remains untouched.
    assert redact_string("code=VALIDATION_ERROR") == "code=VALIDATION_ERROR"


def test_alembic_audit_migration_linear_head_and_roundtrip(tmp_path: Path) -> None:
    db_file = tmp_path / "audit_mig.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    cfg = AlembicConfig(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)

    script = ScriptDirectory.from_config(cfg)
    assert len(script.get_heads()) == 1
    assert script.get_revision("0002_audit") is not None

    command.upgrade(cfg, "head")
    sync_engine = create_engine(db_url.replace("sqlite+aiosqlite://", "sqlite://"))
    try:
        with sync_engine.connect() as conn:
            tables = set(inspect(conn).get_table_names())
            assert {"outbox", "inbox", "idempotency_keys", "feature_flags", "audit_log"} <= tables
            indexes = {idx["name"] for idx in inspect(conn).get_indexes("audit_log")}
            assert {"ix_audit_log_created_at_id", "ix_audit_log_resource_type_id"} <= indexes

        command.downgrade(cfg, "0001_core_initial")
        with sync_engine.connect() as conn:
            tables_after = set(inspect(conn).get_table_names())
            assert "audit_log" not in tables_after
            assert {"outbox", "inbox", "idempotency_keys", "feature_flags"} <= tables_after

        command.upgrade(cfg, "head")
    finally:
        sync_engine.dispose()


async def test_audit_service_redaction_and_keyset_pagination(tmp_path: Path) -> None:
    db_file = tmp_path / "audit_service.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    manager = DatabaseManager(DatabaseConfig(url=db_url))
    try:
        async with manager.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            assert "audit_log" in await conn.run_sync(lambda c: set(inspect(c).get_table_names()))

        service = AuditService(manager.session_factory)
        base_ts = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
        await service.record(
            actor_id="admin-1",
            actor_type="admin",
            action="settings.update",
            resource_type="setting",
            resource_id="k1",
            outcome="success",
            reason="Bearer super-secret-reason-token",
            request_id="req-aud-1",
            ip_address="203.0.113.45",
            metadata={"otp": "123456", "api_key": "sk-live", "setting": "rate_limit"},
            created_at=base_ts,
        )
        await service.record(
            actor_id="admin-1",
            actor_type="admin",
            action="role.grant",
            resource_type="user",
            resource_id="u1",
            outcome="success",
            request_id="req-aud-2",
            ip_address="203.0.113.46",
            metadata={"Authority": "AUTH-SECRET"},
            created_at=base_ts + timedelta(seconds=5),
        )

        page1, cursor1, has_more1 = await service.list_entries(limit=1)
        assert len(page1) == 1
        assert has_more1 is True
        assert cursor1 is not None
        assert page1[0].action == "role.grant"
        assert page1[0].metadata_json["Authority"] == REDACTED
        assert page1[0].ip_masked == "203.0.113.x"

        page2, cursor2, has_more2 = await service.list_entries(cursor=cursor1, limit=1)
        assert len(page2) == 1
        assert has_more2 is False
        assert cursor2 is None
        assert page2[0].action == "settings.update"
        assert page2[0].metadata_json["otp"] == REDACTED
        assert page2[0].metadata_json["api_key"] == REDACTED
        assert page2[0].metadata_json["setting"] == "rate_limit"
        assert "super-secret-reason-token" not in (page2[0].reason or "")
        assert Base.metadata is not None
    finally:
        await manager.dispose()
