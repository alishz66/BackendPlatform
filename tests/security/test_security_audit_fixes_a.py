"""Regression tests for Security Audit Fix Batch A (SEC-02,03,06,07 & MOD-01,02,04,05,06)."""

from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pyotp
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

import administration.models  # noqa: F401 - register app_settings on Base.metadata
from administration.manifest import build_admin_router
from administration.service import AdminService
from audit.service import AuditService
from authorization.roles import ROLE_DEFINITIONS
from cache.backends import InMemoryRedisBackend
from cache.clients import RedisControlClient
from cache.namespace import KeyNamespace
from configuration import Settings, load_settings
from core.main import create_app
from database.idempotency import IdempotencyService
from identity.config import IdentityConfig
from identity.models import (
    ActionTokenRecord,
    CredentialRecord,
    IdentityRecord,
    RoleRecord,
    UserRecord,
    UserRoleRecord,
)
from identity.router import build_identity_router
from identity.service import IdentityService
from platform_core.errors import ConflictError, ForbiddenError, register_exception_handlers
from platform_db.base import Base
from platform_db.engine import DatabaseConfig, DatabaseManager, create_async_engine_from_config
from platform_identity.jwt_keys import JwtKeyManager, generate_rsa_keypair_pem
from platform_identity.passwords import PasswordHasherService
from platform_identity.tokens import TokenManager
from security.csrf import CSRFProtector

REPO_ROOT = Path(__file__).resolve().parents[2]
STRONG_PW = "StrongPassphrase!2026#AuditA"


class _FakeClock:
    def __init__(self) -> None:
        self.current = datetime(2026, 12, 26, 18, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: int) -> None:
        self.current = self.current + timedelta(seconds=seconds)


class _TestEncryption:
    def encrypt(self, plaintext: bytes, *, context: str = "") -> str:
        return f"{context}:{base64.urlsafe_b64encode(plaintext).decode('ascii')}"

    def decrypt(self, ciphertext: str, *, context: str = "") -> bytes:
        prefix, encoded = ciphertext.rsplit(":", 1)
        assert prefix == context
        return base64.urlsafe_b64decode(encoded.encode("ascii"))


async def _setup_env(tmp_path: Path) -> dict[str, Any]:
    db = DatabaseManager(
        DatabaseConfig(url=f"sqlite+aiosqlite:///{(tmp_path / 'audit_a.db').as_posix()}")
    )
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    clock = _FakeClock()
    backend = InMemoryRedisBackend(clock=lambda: clock.current.timestamp())
    redis_control = RedisControlClient(
        backend,
        KeyNamespace(env="test", app_id="core"),
        hmac_secret="test-redis-hmac-secret",
    )
    priv_pem, pub_pem = generate_rsa_keypair_pem(2048)
    jwt_keys = JwtKeyManager(
        issuer="https://auth.test.local",
        active_kid="k1",
        private_key_pem=priv_pem,
        public_key_pem=pub_pem,
        clock_skew_seconds=30,
        clock=clock,
    )
    encryption = _TestEncryption()
    audit_service = AuditService(db.session_factory, clock=clock)
    idempotency = IdempotencyService(db.session_factory, clock=clock)
    hasher = PasswordHasherService(time_cost=1, memory_cost=8192, parallelism=1)
    identity = IdentityService(
        session_factory=db.session_factory,
        redis_control=redis_control,
        jwt_keys=jwt_keys,
        token_manager=TokenManager("test-token-pepper"),
        csrf_protector=CSRFProtector("test-csrf-secret"),
        password_hasher=hasher,
        encryption=encryption,
        hmac_secret="test-identity-hmac-secret-32-bytes",
        config=IdentityConfig(app_id="core", issuer="https://auth.test.local"),
        clock=clock,
        audit_service=audit_service,
        dialect_name="sqlite",
    )
    admin = AdminService(
        session_factory=db.session_factory,
        idempotency=idempotency,
        redis_control=redis_control,
        encryption=encryption,
        audit_service=audit_service,
        clock=clock,
    )
    app = FastAPI()
    register_exception_handlers(app)
    app.state.access_resolver = identity
    app.state.redis_control = redis_control
    app.include_router(build_identity_router(identity))
    app.include_router(build_admin_router(admin, resolver=identity))

    role_ids: dict[str, str] = {}
    async with db.session_factory() as session:
        for role_name, defn in ROLE_DEFINITIONS.items():
            row = RoleRecord(
                name=role_name,
                description=defn.description,
                permissions_json=sorted(defn.permissions),
                version=1,
                created_at=clock.now(),
                updated_at=clock.now(),
            )
            session.add(row)
            await session.flush()
            role_ids[role_name] = row.id
        await session.commit()

    async def seed_admin(name: str, email: str, role_keys: tuple[str, ...]) -> tuple[str, str]:
        now = clock.now()
        pw_hash = hasher.hash_password(STRONG_PW, enforce_policy=False)
        async with db.session_factory() as session:
            user = UserRecord(name=name, status="active", created_at=now, updated_at=now)
            session.add(user)
            await session.flush()
            session.add(
                IdentityRecord(
                    user_id=user.id, kind="email", value=email, created_at=now, updated_at=now
                )
            )
            session.add(
                CredentialRecord(
                    user_id=user.id,
                    password_hash=pw_hash,
                    password_changed_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            for key in role_keys:
                session.add(
                    UserRoleRecord(user_id=user.id, role_id=role_ids[key], assigned_at=now)
                )
            await session.commit()
            uid = user.id
        enroll = await identity.enroll_admin_mfa_cli(
            user_id=uid, account_name=email, issuer_name="AuditATest"
        )
        return uid, enroll.secret_base32

    return {
        "db": db,
        "clock": clock,
        "backend": backend,
        "redis_control": redis_control,
        "identity": identity,
        "admin": admin,
        "app": app,
        "role_ids": role_ids,
        "seed_admin": seed_admin,
    }


def _totp(clock: _FakeClock, secret: str) -> str:
    return pyotp.TOTP(secret, digits=6, interval=30).at(int(clock.now().timestamp()))


def test_sec07_fail_closed_auth_mode_and_openapi_docs_disabled() -> None:
    assert Settings().auth_mode == "required"
    assert load_settings(env={"ENVIRONMENT": "test"}).auth_mode == "required"

    app_closed = create_app(settings=load_settings(env={"ENVIRONMENT": "test"}))
    with TestClient(app_closed) as client:
        assert client.get("/api/v1/config").json()["auth_mode"] == "required"
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404

    app_docs = create_app(
        settings=load_settings(env={"ENVIRONMENT": "test", "DOCS_ENABLED": "true"})
    )
    with TestClient(app_docs) as client:
        assert client.get("/openapi.json").status_code == 200


def test_mod02_settings_wired_into_proxy_hsts_and_cors_admin_hosts() -> None:
    settings = load_settings(
        env={
            "ENVIRONMENT": "production",
            "APP_ID": "prod-app",
            "APP_URL": "https://api.myservice.ir",
            "ADMIN_DOMAIN": "Panel.MyService.IR",
            "ALLOWED_HOSTS": "api.myservice.ir,panel.myservice.ir",
            "TRUSTED_PROXY_IPS": "172.20.0.10,10.0.0.0/8",
            "WEB_ORIGINS": "https://app.myservice.ir",
            "ADMIN_ORIGINS": "https://admin.myservice.ir",
            "WS_ALLOWED_ORIGINS": "https://app.myservice.ir",
            "DB_URL": "postgresql+asyncpg://app:strongpass@db.internal:5432/appdb",
            "REDIS_CACHE_URL": "redis://cache.internal:6379/0",
            "REDIS_CONTROL_URL": "redis://control.internal:6379/0",
            "SESSION_SECRET": "a-very-strong-unique-session-secret-001",
            "ENCRYPTION_MASTER_KEY": "a-very-strong-unique-master-key-002",
        }
    )
    assert settings.admin_domain == "panel.myservice.ir"
    assert settings.trusted_proxy_ips == ("172.20.0.10", "10.0.0.0/8")

    app = create_app(settings=settings)
    with TestClient(app, client=("172.20.0.10", 50000)) as client:
        # Trusted proxy + X-Forwarded-Proto: https emits HSTS in production.
        r_ok = client.get(
            "/api/v1/health/live",
            headers={
                "Host": "panel.myservice.ir",
                "Origin": "https://admin.myservice.ir",
                "X-Forwarded-Proto": "https",
            },
        )
        assert r_ok.status_code == 200
        assert "strict-transport-security" in r_ok.headers
        assert r_ok.headers["access-control-allow-origin"] == "https://admin.myservice.ir"

        # Web origin is rejected on admin_domain host.
        r_bad_origin = client.get(
            "/api/v1/health/live",
            headers={"Host": "panel.myservice.ir", "Origin": "https://app.myservice.ir"},
        )
        assert r_bad_origin.status_code == 403
        assert r_bad_origin.json()["code"] == "CORS_ORIGIN_FORBIDDEN"

    # Untrusted peer cannot spoof X-Forwarded-Proto: https for HSTS.
    with TestClient(app, client=("203.0.113.5", 50000)) as client_untrusted:
        r_no_hsts = client_untrusted.get(
            "/api/v1/health/live",
            headers={"Host": "api.myservice.ir", "X-Forwarded-Proto": "https"},
        )
        assert r_no_hsts.status_code == 200
        assert "strict-transport-security" not in r_no_hsts.headers

    # Explicit kwarg overrides beat Settings defaults.
    app_override = create_app(settings=settings, trusted_proxy_ips=(), admin_hosts=())
    with TestClient(app_override, client=("172.20.0.10", 50000)) as client_ov:
        r_ov = client_ov.get(
            "/api/v1/health/live",
            headers={
                "Host": "panel.myservice.ir",
                "Origin": "https://app.myservice.ir",
                "X-Forwarded-Proto": "https",
            },
        )
        assert r_ov.status_code == 200
        assert "strict-transport-security" not in r_ov.headers
        assert r_ov.headers["access-control-allow-origin"] == "https://app.myservice.ir"


async def test_sec02_role_subset_and_self_role_modification_forbidden(tmp_path: Path) -> None:
    env = await _setup_env(tmp_path)
    try:
        clock: _FakeClock = env["clock"]
        _, pm_secret = await env["seed_admin"]("PM", "pm@example.org", ("product_manager",))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=env["app"]),
            base_url="https://testserver",
        ) as client:
            r1 = await client.post(
                "/api/v1/admin/auth/login",
                json={"identifier": "pm@example.org", "password": STRONG_PW},
            )
            r2 = await client.post(
                "/api/v1/admin/auth/mfa",
                json={"mfa_ticket": r1.json()["mfa_ticket"], "code": _totp(clock, pm_secret)},
            )
            assert r2.status_code == 200
            pm_h = {"Authorization": f"Bearer {r2.json()['access_token']}"}

            # PM cannot create roles containing permissions outside their own set.
            for forbidden_perm in (
                "post_admin_refunds_id_decision",
                "post_admin_connections_id_accept",
                "post_admin_ai_proposals_id_decision",
            ):
                resp = await client.post(
                    "/api/v1/admin/roles",
                    json={"name": f"esc_{forbidden_perm}", "permissions": [forbidden_perm]},
                    headers={**pm_h, "Idempotency-Key": f"k-{forbidden_perm}"},
                )
                assert resp.status_code == 403, (forbidden_perm, resp.text)
                assert resp.json()["code"] == "PRIVILEGE_ESCALATION_FORBIDDEN"

            # PM cannot update another role to grant permissions outside their own set.
            r_esc_upd = await client.put(
                f"/api/v1/admin/roles/{env['role_ids']['support']}",
                json={"name": "support", "permissions": ["post_admin_refunds_id_decision"]},
                headers=pm_h,
            )
            assert r_esc_upd.status_code == 403
            assert r_esc_upd.json()["code"] == "PRIVILEGE_ESCALATION_FORBIDDEN"

            # PM cannot modify any role currently assigned to themselves.
            r_self_mod = await client.put(
                f"/api/v1/admin/roles/{env['role_ids']['product_manager']}",
                json={"name": "product_manager", "permissions": ["get_admin_dashboard"]},
                headers=pm_h,
            )
            assert r_self_mod.status_code == 403
            assert r_self_mod.json()["code"] == "SELF_ROLE_MODIFICATION_FORBIDDEN"

            # Strict OpenAPI JSON schema rejects extra field (e.g. mfa_code).
            r_extra = await client.post(
                "/api/v1/admin/roles",
                json={"name": "valid_sub", "permissions": ["get_admin_dashboard"], "mfa_code": "1"},
                headers={**pm_h, "Idempotency-Key": "k-extra"},
            )
            assert r_extra.status_code == 422

            # PM CAN create and update an unassigned role with a strict subset of own permissions.
            r_ok = await client.post(
                "/api/v1/admin/roles",
                json={"name": "safe_viewer", "permissions": ["get_admin_dashboard"]},
                headers={**pm_h, "Idempotency-Key": "k-safe"},
            )
            assert r_ok.status_code == 201
            r_ok_upd = await client.put(
                f"/api/v1/admin/roles/{r_ok.json()['id']}",
                json={"name": "safe_viewer_2", "permissions": ["get_admin_ops_health"]},
                headers=pm_h,
            )
            assert r_ok_upd.status_code == 200
            # Optional service-level mfa_code kwarg works without altering HTTP schema.
            identity: IdentityService = env["identity"]
            admin: AdminService = env["admin"]
            principal = await identity.authenticate_access_token(
                r2.json()["access_token"], admin=True
            )
            clock.advance(31)
            created, _etag = await admin.create_role(
                principal,
                name="svc_mfa_role",
                permissions=["get_admin_dashboard"],
                idempotency_key="k-svc-mfa",
                mfa_code=_totp(clock, pm_secret),
            )
            assert created.name == "svc_mfa_role"
            with pytest.raises(ForbiddenError):
                await admin.create_role(
                    principal,
                    name="svc_esc",
                    permissions=["post_admin_refunds_id_decision"],
                    idempotency_key="k-svc-esc",
                )
    finally:
        await env["db"].dispose()


async def test_mod05_concurrent_last_admin_block_and_pg_for_update(tmp_path: Path) -> None:
    env = await _setup_env(tmp_path)
    try:
        clock: _FakeClock = env["clock"]
        admin: AdminService = env["admin"]
        identity: IdentityService = env["identity"]
        pm1_id, pm1_secret = await env["seed_admin"]("PM1", "pm1@example.org", ("product_manager",))
        pm2_id, _ = await env["seed_admin"]("PM2", "pm2@example.org", ("product_manager",))
        _, sup_secret = await env["seed_admin"]("SUP", "sup@example.org", ("support",))

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=env["app"]),
            base_url="https://testserver",
        ) as client:
            r1 = await client.post(
                "/api/v1/admin/auth/login",
                json={"identifier": "sup@example.org", "password": STRONG_PW},
            )
            r2 = await client.post(
                "/api/v1/admin/auth/mfa",
                json={"mfa_ticket": r1.json()["mfa_ticket"], "code": _totp(clock, sup_secret)},
            )
            assert r2.status_code == 200
            sup_principal = await identity.authenticate_access_token(
                r2.json()["access_token"], admin=True
            )

        # Concurrent block of both role-admin accounts must leave at least 1 active admin.
        outcomes = await asyncio.gather(
            admin.update_user_status(
                sup_principal,
                user_id=pm1_id,
                status="blocked",
                reason="race test 1",
                idempotency_key="blk-race-1",
            ),
            admin.update_user_status(
                sup_principal,
                user_id=pm2_id,
                status="blocked",
                reason="race test 2",
                idempotency_key="blk-race-2",
            ),
            return_exceptions=True,
        )
        ok_count = sum(1 for o in outcomes if not isinstance(o, BaseException))
        conflict_count = sum(
            1 for o in outcomes if isinstance(o, ConflictError) and o.code == "LAST_ADMIN_PROTECTED"
        )
        assert ok_count == 1
        assert conflict_count == 1

        # Verify PostgreSQL dialect emits SELECT ... FOR UPDATE.
        captured_sql: list[str] = []
        pg_dialect = postgresql.dialect()
        fake_bind = MagicMock()
        fake_bind.dialect.name = "postgresql"
        fake_session_factory = MagicMock()
        fake_session_factory.kw = {"bind": fake_bind}
        pg_admin = AdminService(
            session_factory=fake_session_factory,
            idempotency=MagicMock(),
            redis_control=env["redis_control"],
            encryption=_TestEncryption(),
            clock=clock,
        )
        assert pg_admin._is_postgresql() is True

        class _CaptureSession:
            async def execute(self, stmt: Any) -> Any:
                captured_sql.append(str(stmt.compile(dialect=pg_dialect)))
                res = MagicMock()
                res.all.return_value = []
                return res

        await pg_admin._load_active_admin_perms(_CaptureSession())  # type: ignore[arg-type]
        dummy_role = RoleRecord(id="r1", name="r", permissions_json=["post_admin_users_id_roles"])
        await pg_admin._assert_role_update_keeps_admin(
            _CaptureSession(),  # type: ignore[arg-type]
            role=dummy_role,
            new_perms=set(),
        )
        assert len(captured_sql) == 2
        assert all("FOR UPDATE" in sql.upper() for sql in captured_sql)
        del pm1_secret
    finally:
        await env["db"].dispose()


async def test_sec03_mfa_ticket_burnout_and_fail_closed_redis(tmp_path: Path) -> None:
    env = await _setup_env(tmp_path)
    try:
        clock: _FakeClock = env["clock"]
        _, pm_secret = await env["seed_admin"]("PM", "pm@example.org", ("product_manager",))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=env["app"]),
            base_url="https://testserver",
        ) as client:
            r_login = await client.post(
                "/api/v1/admin/auth/login",
                json={"identifier": "pm@example.org", "password": STRONG_PW},
            )
            assert r_login.status_code == 200
            ticket = r_login.json()["mfa_ticket"]

            for attempt in range(4):
                bad = await client.post(
                    "/api/v1/admin/auth/mfa",
                    json={"mfa_ticket": ticket, "code": f"00000{attempt}"},
                )
                assert bad.status_code == 401
                assert bad.json()["code"] == "MFA_INVALID"

            fifth = await client.post(
                "/api/v1/admin/auth/mfa",
                json={"mfa_ticket": ticket, "code": "000009"},
            )
            assert fifth.status_code == 401
            assert fifth.json()["code"] == "MFA_TICKET_EXHAUSTED"

            # Ticket must be burned in DB immediately; even valid TOTP fails.
            async with env["db"].session_factory() as session:
                row = await session.scalar(
                    select(ActionTokenRecord).where(ActionTokenRecord.purpose == "admin_mfa")
                )
                assert row is not None and row.used_at is not None

            sixth = await client.post(
                "/api/v1/admin/auth/mfa",
                json={"mfa_ticket": ticket, "code": _totp(clock, pm_secret)},
            )
            assert sixth.status_code == 401

            # Fail closed 503 when Redis Control is down during admin_verify_mfa.
            r_login2 = await client.post(
                "/api/v1/admin/auth/login",
                json={"identifier": "pm@example.org", "password": STRONG_PW},
            )
            ticket2 = r_login2.json()["mfa_ticket"]
            env["backend"].set_failure(ConnectionError("redis down"))
            try:
                down = await client.post(
                    "/api/v1/admin/auth/mfa",
                    json={"mfa_ticket": ticket2, "code": _totp(clock, pm_secret)},
                )
                assert down.status_code == 503
                assert down.json()["code"] == "SERVICE_UNAVAILABLE"
            finally:
                env["backend"].set_failure(None)
    finally:
        await env["db"].dispose()


async def test_sec03_auth_router_rate_limits_and_fail_closed(tmp_path: Path) -> None:
    env = await _setup_env(tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=env["app"]),
            base_url="https://testserver",
        ) as client:
            for _ in range(5):
                r = await client.post(
                    "/api/v1/auth/password/forgot", json={"email": "u@example.org"}
                )
                assert r.status_code == 202
            limited = await client.post(
                "/api/v1/auth/password/forgot", json={"email": "u@example.org"}
            )
            assert limited.status_code == 429
            assert limited.json()["code"] == "RATE_LIMITED"
            assert int(limited.headers["retry-after"]) >= 1

            for _ in range(10):
                r = await client.post(
                    "/api/v1/auth/login",
                    json={"identifier": "u@example.org", "password": STRONG_PW},
                )
                assert r.status_code == 401
            login_limited = await client.post(
                "/api/v1/auth/login",
                json={"identifier": "u@example.org", "password": STRONG_PW},
            )
            assert login_limited.status_code == 429
            assert login_limited.headers.get("retry-after")

        # Explicit app.state.redis_control = None fails closed 503.
        app_no_redis = FastAPI()
        register_exception_handlers(app_no_redis)
        app_no_redis.state.redis_control = None
        app_no_redis.include_router(build_identity_router(env["identity"]))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_no_redis),
            base_url="https://testserver",
        ) as client_nr:
            r503 = await client_nr.post(
                "/api/v1/auth/password/forgot", json={"email": "u@example.org"}
            )
            assert r503.status_code == 503

        # Explicit rate_limit_enabled=False skips rate limiting cleanly.
        app_disabled = FastAPI()
        register_exception_handlers(app_disabled)
        app_disabled.state.redis_control = None
        app_disabled.include_router(
            build_identity_router(env["identity"], rate_limit_enabled=False)
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_disabled),
            base_url="https://testserver",
        ) as client_off:
            r_off = await client_off.post(
                "/api/v1/auth/password/forgot", json={"email": "u@example.org"}
            )
            assert r_off.status_code == 202
    finally:
        await env["db"].dispose()


def test_sec06_pgbouncer_asyncpg_statement_cache_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []

    def _fake_create_engine(_url: str, **kwargs: Any) -> Any:
        captured.append(kwargs)
        return MagicMock()

    monkeypatch.setattr("platform_db.engine.create_async_engine", _fake_create_engine)

    create_async_engine_from_config(
        DatabaseConfig(url="postgresql+asyncpg://user:pass@pgbouncer:6432/appdb")
    )
    assert captured[-1]["connect_args"] == {
        "statement_cache_size": 0,
        "prepared_statement_cache_size": 0,
    }

    create_async_engine_from_config(
        DatabaseConfig(
            url="postgresql+asyncpg://user:pass@pg:5432/appdb",
            pgbouncer_transaction_pooling=False,
        )
    )
    assert "connect_args" not in captured[-1]


def test_mod01_mod04_mod06_infra_hardening() -> None:
    compose = yaml.safe_load((REPO_ROOT / "platform" / "compose.yaml").read_text(encoding="utf-8"))
    pg_cmd = " ".join(compose["services"]["postgres"]["command"])
    assert "archive_command=/bin/true" not in pg_cmd
    expected_archive_cmd = (
        "archive_command=pgbackrest --stanza=${PGBACKREST_STANZA:-core} archive-push %p"
    )
    assert expected_archive_cmd in pg_cmd

    sql = (
        REPO_ROOT / "platform" / "infrastructure" / "postgres" / "init-roles.sql.template"
    ).read_text(encoding="utf-8")
    assert "to_regclass('public.audit_log') IS NOT NULL" in sql
    assert "to_regclass('public.payment_events') IS NOT NULL" in sql
    assert "REVOKE UPDATE, DELETE ON TABLE public.audit_log FROM __APP_RUNTIME_ROLE__" in sql
    assert "REVOKE UPDATE, DELETE ON TABLE public.payment_events FROM __APP_RUNTIME_ROLE__" in sql
    assert "ALTER DEFAULT PRIVILEGES" in sql

    client_conf = (
        REPO_ROOT / "platform" / "infrastructure" / "nginx" / "client.conf.template"
    ).read_text(encoding="utf-8")
    admin_conf = (
        REPO_ROOT / "platform" / "infrastructure" / "nginx" / "admin.conf.template"
    ).read_text(encoding="utf-8")

    for name, conf in (("client", client_conf), ("admin", admin_conf)):
        active_lines = [
            ln.strip() for ln in conf.splitlines() if ln.strip() and not ln.strip().startswith("#")
        ]
        assert not any("strict-transport-security" in ln.lower() for ln in active_lines), name
        assert "access-control-allow-" not in conf.lower(), name

    storage_block = client_conf.split("location ^~ /_internal/storage/ {", 1)[1].split("}", 1)[0]
    assert 'add_header X-Content-Type-Options "nosniff" always;' in storage_block
    assert 'add_header X-Frame-Options "DENY" always;' in storage_block
    assert 'add_header Referrer-Policy "no-referrer" always;' in storage_block

    assert "location ^~ /api/v1/ {" not in client_conf
    assert "register" in client_conf and "otp/reset-proof" in client_conf
    assert "password/reset" in client_conf and "native/" in client_conf
    assert "limit_req zone=auth_strict" in client_conf
    assert "location = /api/v1/admin/auth/login" in admin_conf
    assert "location = /api/v1/admin/auth/mfa" in admin_conf
    assert admin_conf.count("limit_req zone=auth_strict") >= 2
