"""Integration, contract, RBAC, concurrency, and migration tests for T-2.3 admin & ops."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pyotp
import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from sqlalchemy import create_engine, inspect, select

import administration.models  # noqa: F401 - register app_settings on Base.metadata
from administration.manifest import build_admin_router, get_admin_manifest
from administration.service import AdminService
from audit.service import AuditService
from authorization.roles import ROLE_DEFINITIONS
from cache.backends import InMemoryRedisBackend
from cache.clients import RedisControlClient
from cache.namespace import KeyNamespace
from database.flag_store import AsyncFeatureFlagRepository
from database.idempotency import IdempotencyService
from identity.config import IdentityConfig
from identity.manifest import build_identity_router
from identity.models import IdentityRecord, RoleRecord, UserRecord, UserRoleRecord
from identity.service import IdentityService
from monitoring.manifest import build_monitoring_router, get_monitoring_manifest
from monitoring.service import MonitoringService
from platform_core.errors import register_exception_handlers
from platform_core.ports import HealthCheckResult
from platform_db.base import Base
from platform_db.engine import DatabaseConfig, DatabaseManager
from platform_identity.jwt_keys import JwtKeyManager, generate_rsa_keypair_pem
from platform_identity.passwords import PasswordHasherService
from platform_identity.tokens import TokenManager
from security.csrf import CSRFProtector

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
OPENAPI_PATH = REPO_ROOT / "docs" / "Backend_Core_OpenAPI.json"

STRONG_PW = "StrongPassphrase!2026#Admin"

CORE_ADMIN_13_OPS: dict[str, tuple[str, str, int]] = {
    "get_admin_dashboard": ("GET", "/api/v1/admin/dashboard", 200),
    "get_admin_users": ("GET", "/api/v1/admin/users", 200),
    "get_admin_users_id": ("GET", "/api/v1/admin/users/{id}", 200),
    "post_admin_users_id_status": ("POST", "/api/v1/admin/users/{id}/status", 200),
    "post_admin_users_id_roles": ("POST", "/api/v1/admin/users/{id}/roles", 200),
    "post_admin_users_id_revoke": ("POST", "/api/v1/admin/users/{id}/revoke", 200),
    "get_admin_roles": ("GET", "/api/v1/admin/roles", 200),
    "post_admin_roles": ("POST", "/api/v1/admin/roles", 201),
    "put_admin_roles_id": ("PUT", "/api/v1/admin/roles/{id}", 200),
    "get_admin_settings": ("GET", "/api/v1/admin/settings", 200),
    "post_admin_settings_key": ("POST", "/api/v1/admin/settings/{key}", 200),
    "get_admin_audit": ("GET", "/api/v1/admin/audit", 200),
    "get_admin_notifications": ("GET", "/api/v1/admin/notifications", 200),
}

OPS_5_OPS: dict[str, tuple[str, str, int]] = {
    "get_admin_ops_health": ("GET", "/api/v1/admin/ops/health", 200),
    "get_admin_ops_metrics": ("GET", "/api/v1/admin/ops/metrics", 200),
    "get_admin_jobs": ("GET", "/api/v1/admin/jobs", 200),
    "get_admin_flags": ("GET", "/api/v1/admin/flags", 200),
    "put_admin_flags_key": ("PUT", "/api/v1/admin/flags/{key}", 200),
}


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 26, 16, 0, 0, tzinfo=UTC)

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


class _SpyJobsPort:
    def __init__(self, total: int = 150) -> None:
        self.total = total
        self.requested_limits: list[int] = []

    async def list_jobs(
        self,
        *,
        status: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        del status, cursor
        self.requested_limits.append(limit)
        # Deliberately return more than `limit` to verify defensive service clamping too.
        items = [{"id": f"job-{i}", "state": "queued", "attempts": 1} for i in range(self.total)]
        return {"items": items, "next_cursor": "cur-next"}


class _SpyNotificationsPort:
    async def list_notifications(
        self,
        *,
        channel: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        del channel, limit, cursor
        return {
            "items": [
                {
                    "id": "n-1",
                    "channel": "sms",
                    "status": "sent",
                    "created_at": datetime(2026, 12, 26, 15, 0, 0, tzinfo=UTC),
                },
                {
                    "id": "n-2",
                    "channel": "email",
                    "status": "failed",
                    "created_at": datetime(2026, 12, 26, 15, 1, 0, tzinfo=UTC),
                },
            ],
            "next_cursor": None,
        }


class _SpyHealthProbe:
    def __init__(self, name: str, ok: bool, required: bool = False) -> None:
        self._name = name
        self._ok = ok
        self._required = required

    @property
    def name(self) -> str:
        return self._name

    @property
    def required(self) -> bool:
        return self._required

    async def check(self) -> HealthCheckResult:
        return HealthCheckResult(name=self._name, ok=self._ok, required=self._required)


class _SpyMetricsPort:
    async def snapshot(self) -> Mapping[str, Any]:
        return {
            "backup_age_seconds": 120,
            "queue_lag_seconds": 5,
            "api_key": "must-never-leak",
            "password": "secret-password",
            "http_requests_total": 42,
        }


@dataclass
class _Harness:
    app: FastAPI
    client: httpx.AsyncClient
    db: DatabaseManager
    identity: IdentityService
    admin: AdminService
    monitoring: MonitoringService
    audit: AuditService
    clock: _FakeClock
    role_ids: dict[str, str]
    pm_id: str
    pm_secret: str
    support_id: str
    support_secret: str
    auditor_id: str
    auditor_secret: str
    finance_id: str
    finance_secret: str
    approver_id: str
    approver_secret: str
    customer_id: str

    def totp(self, secret: str) -> str:
        return pyotp.TOTP(secret, digits=6, interval=30).at(int(self.clock.now().timestamp()))

    async def login_admin(self, email: str, secret: str) -> tuple[str, str]:
        self.clock.advance(31)
        r1 = await self.client.post(
            "/api/v1/admin/auth/login",
            json={"identifier": email, "password": STRONG_PW},
        )
        assert r1.status_code == 200, r1.text
        ticket = r1.json()["mfa_ticket"]
        r2 = await self.client.post(
            "/api/v1/admin/auth/mfa",
            json={"mfa_ticket": ticket, "code": self.totp(secret)},
        )
        assert r2.status_code == 200, r2.text
        return r2.json()["access_token"], r2.cookies["__Host-admin-rt"]

    async def login_customer(self, email: str) -> tuple[str, str]:
        r = await self.client.post(
            "/api/v1/auth/login",
            json={"identifier": email, "password": STRONG_PW},
        )
        assert r.status_code == 200, r.text
        return r.json()["access_token"], r.cookies["__Host-rt"]


def _build_app(
    *,
    db: DatabaseManager,
    clock: _FakeClock,
    notifications_port: Any = None,
    jobs_port: Any = None,
    health_checks: tuple[Any, ...] = (),
    ops_metrics_port: Any = None,
) -> tuple[FastAPI, IdentityService, AdminService, MonitoringService, AuditService]:
    priv_pem, pub_pem = generate_rsa_keypair_pem(2048)
    jwt_keys = JwtKeyManager(
        issuer="https://auth.test.local",
        active_kid="k1",
        private_key_pem=priv_pem,
        public_key_pem=pub_pem,
        clock_skew_seconds=30,
        clock=clock,
    )
    backend = InMemoryRedisBackend(clock=lambda: clock.current.timestamp())
    ns = KeyNamespace(env="test", app_id="core")
    redis_control = RedisControlClient(backend, ns, hmac_secret="test-redis-hmac-secret")
    encryption = _TestEncryption()
    audit_service = AuditService(db.session_factory, clock=clock)
    idempotency = IdempotencyService(db.session_factory, clock=clock)
    flag_repo = AsyncFeatureFlagRepository(db.session_factory, clock=clock)
    identity = IdentityService(
        session_factory=db.session_factory,
        redis_control=redis_control,
        jwt_keys=jwt_keys,
        token_manager=TokenManager("test-token-pepper"),
        csrf_protector=CSRFProtector("test-csrf-secret"),
        password_hasher=PasswordHasherService(time_cost=1, memory_cost=8192, parallelism=1),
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
        notifications_port=notifications_port,
        clock=clock,
    )
    monitoring = MonitoringService(
        flag_repo=flag_repo,
        idempotency=idempotency,
        audit_service=audit_service,
        health_checks=health_checks,
        jobs_port=jobs_port,
        ops_metrics_port=ops_metrics_port,
        clock=clock,
    )
    app = FastAPI(title="AdminOpsTest")
    register_exception_handlers(app)
    app.state.access_resolver = identity
    app.include_router(build_identity_router(identity))
    app.include_router(build_admin_router(admin, resolver=identity))
    app.include_router(build_monitoring_router(monitoring, resolver=identity))
    return app, identity, admin, monitoring, audit_service


async def _seed_user(
    db: DatabaseManager,
    identity: IdentityService,
    *,
    name: str,
    email: str,
    mobile: str | None = None,
    role_ids: list[str] = (),
    enroll_mfa: bool = False,
    created_at: datetime,
) -> tuple[str, str]:
    pw_hash = identity._passwords.hash_password(STRONG_PW, enforce_policy=False)
    from identity.models import CredentialRecord

    async with db.session_factory() as session:
        user = UserRecord(name=name, status="active", created_at=created_at, updated_at=created_at)
        session.add(user)
        await session.flush()
        session.add(
            IdentityRecord(
                user_id=user.id,
                kind="email",
                value=email,
                created_at=created_at,
                updated_at=created_at,
            )
        )
        if mobile is not None:
            session.add(
                IdentityRecord(
                    user_id=user.id,
                    kind="mobile",
                    value=mobile,
                    created_at=created_at,
                    updated_at=created_at,
                )
            )
        session.add(
            CredentialRecord(
                user_id=user.id,
                password_hash=pw_hash,
                password_changed_at=created_at,
                created_at=created_at,
                updated_at=created_at,
            )
        )
        for rid in role_ids:
            session.add(UserRoleRecord(user_id=user.id, role_id=rid, assigned_at=created_at))
        await session.commit()
        uid = user.id

    secret = ""
    if enroll_mfa:
        enrollment = await identity.enroll_admin_mfa_cli(
            user_id=uid,
            account_name=email,
            issuer_name="BackendPlatform",
        )
        secret = enrollment.secret_base32
    return uid, secret


@pytest.fixture
async def harness(tmp_path: Path) -> AsyncIterator[_Harness]:
    db_file = tmp_path / "admin_ops.db"
    db = DatabaseManager(DatabaseConfig(url=f"sqlite+aiosqlite:///{db_file.as_posix()}"))
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    clock = _FakeClock()
    app, identity, admin, monitoring, audit_service = _build_app(db=db, clock=clock)

    role_ids: dict[str, str] = {}
    async with db.session_factory() as session:
        for role_key, defn in ROLE_DEFINITIONS.items():
            rec = RoleRecord(
                name=role_key,
                description=defn.description,
                permissions_json=sorted(defn.permissions),
                version=1,
                created_at=clock.now(),
                updated_at=clock.now(),
            )
            session.add(rec)
            await session.flush()
            role_ids[role_key] = rec.id
        await session.commit()

    base = clock.now()
    pm_id, pm_secret = await _seed_user(
        db, identity,
        name="PM Admin", email="pm@example.org", mobile="+989120000001",
        role_ids=[role_ids["product_manager"]], enroll_mfa=True, created_at=base,
    )
    support_id, support_secret = await _seed_user(
        db, identity,
        name="Support Admin", email="support@example.org", mobile="+989120000002",
        role_ids=[role_ids["support"]], enroll_mfa=True, created_at=base + timedelta(seconds=1),
    )
    auditor_id, auditor_secret = await _seed_user(
        db, identity,
        name="Auditor Admin", email="auditor@example.org", mobile="+989120000003",
        role_ids=[role_ids["auditor"]], enroll_mfa=True, created_at=base + timedelta(seconds=2),
    )
    finance_id, finance_secret = await _seed_user(
        db, identity,
        name="Finance Admin", email="finance@example.org", mobile="+989120000004",
        role_ids=[role_ids["finance"]], enroll_mfa=True, created_at=base + timedelta(seconds=3),
    )
    approver_id, approver_secret = await _seed_user(
        db, identity,
        name="Approver Admin", email="approver@example.org", mobile="+989120000005",
        role_ids=[role_ids["approver"]], enroll_mfa=True, created_at=base + timedelta(seconds=4),
    )
    customer_id, _ = await _seed_user(
        db, identity,
        name="Alice Customer", email="alice.customer@example.org", mobile="+989123456789",
        role_ids=[], enroll_mfa=False, created_at=base + timedelta(seconds=5),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
        yield _Harness(
            app=app,
            client=client,
            db=db,
            identity=identity,
            admin=admin,
            monitoring=monitoring,
            audit=audit_service,
            clock=clock,
            role_ids=role_ids,
            pm_id=pm_id,
            pm_secret=pm_secret,
            support_id=support_id,
            support_secret=support_secret,
            auditor_id=auditor_id,
            auditor_secret=auditor_secret,
            finance_id=finance_id,
            finance_secret=finance_secret,
            approver_id=approver_id,
            approver_secret=approver_secret,
            customer_id=customer_id,
        )
    await db.dispose()


def test_openapi_exact_parity_for_13_admin_and_5_ops() -> None:
    spec = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    spec_ops: dict[str, tuple[str, str, int, str, str]] = {}
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if not isinstance(op, dict):
                continue
            oid = op.get("operationId")
            if oid in CORE_ADMIN_13_OPS or oid in OPS_5_OPS:
                status_codes = [int(c) for c in op["responses"] if str(c).isdigit()]
                spec_ops[oid] = (
                    method.upper(),
                    f"/api/v1{path}",
                    min(status_codes),
                    op["x-permission"],
                    op["x-module"],
                )
    assert len(spec_ops) == 18

    app = FastAPI()
    admin_manifest = get_admin_manifest()
    mon_manifest = get_monitoring_manifest()
    assert len(admin_manifest.permissions) == 13
    assert len(mon_manifest.permissions) == 5

    dummy_svc: Any = object()
    app.include_router(build_admin_router(dummy_svc))
    app.include_router(build_monitoring_router(dummy_svc))
    generated = app.openapi()

    gen_ops: dict[str, tuple[str, str, int, str, str]] = {}
    for path, item in generated["paths"].items():
        for method, op in item.items():
            if not isinstance(op, dict):
                continue
            oid = op.get("operationId")
            if oid in CORE_ADMIN_13_OPS or oid in OPS_5_OPS:
                status_codes = [int(c) for c in op["responses"] if str(c).isdigit()]
                gen_ops[oid] = (
                    method.upper(),
                    path,
                    min(status_codes),
                    op["x-permission"],
                    op["x-module"],
                )

    assert gen_ops == spec_ops
    assert gen_ops["post_admin_roles"][2] == 201
    for oid, (_, _, _, x_perm, _) in gen_ops.items():
        assert x_perm == oid


async def test_5_role_rbac_separation_and_customer_rejected(harness: _Harness) -> None:
    cust_tok, _ = await harness.login_customer("alice.customer@example.org")
    r_cust = await harness.client.get(
        "/api/v1/admin/dashboard",
        headers={"Authorization": f"Bearer {cust_tok}"},
    )
    assert r_cust.status_code == 401

    aud_tok, _ = await harness.login_admin("auditor@example.org", harness.auditor_secret)
    aud_h = {"Authorization": f"Bearer {aud_tok}"}
    for path in (
        "/api/v1/admin/dashboard",
        "/api/v1/admin/users",
        f"/api/v1/admin/users/{harness.customer_id}",
        "/api/v1/admin/roles",
        "/api/v1/admin/settings",
        "/api/v1/admin/audit",
        "/api/v1/admin/notifications",
        "/api/v1/admin/ops/health",
        "/api/v1/admin/ops/metrics",
        "/api/v1/admin/jobs",
        "/api/v1/admin/flags",
    ):
        resp = await harness.client.get(path, headers=aud_h)
        assert resp.status_code == 200, (path, resp.text)

    # Auditor MUST NOT mutate anything.
    mut_calls = [
        (
            "POST",
            f"/api/v1/admin/users/{harness.customer_id}/status",
            {"status": "blocked", "reason": "x"},
            {"Idempotency-Key": "a1"},
        ),
        (
            "POST",
            f"/api/v1/admin/users/{harness.customer_id}/roles",
            {"role_ids": [], "code": "000000"},
            {"Idempotency-Key": "a2"},
        ),
        (
            "POST",
            f"/api/v1/admin/users/{harness.customer_id}/revoke",
            None,
            {"Idempotency-Key": "a3"},
        ),
        (
            "POST",
            "/api/v1/admin/roles",
            {"name": "rogue", "permissions": []},
            {"Idempotency-Key": "a4"},
        ),
        (
            "PUT",
            f"/api/v1/admin/roles/{harness.role_ids['support']}",
            {"name": "support", "permissions": []},
            {},
        ),
        (
            "POST",
            "/api/v1/admin/settings/brand_name",
            {"value": "X", "code": "000000"},
            {"Idempotency-Key": "a5", "If-Match": '"0"'},
        ),
        (
            "PUT",
            "/api/v1/admin/flags/new_ui",
            {"enabled": True, "version": 0},
            {"Idempotency-Key": "a6"},
        ),
    ]
    for method, path, body, extra in mut_calls:
        resp = await harness.client.request(method, path, json=body, headers={**aud_h, **extra})
        assert resp.status_code == 403, (method, path, resp.status_code, resp.text)

    # Support can read users & revoke/status, CANNOT edit roles/settings/flags.
    sup_tok, _ = await harness.login_admin("support@example.org", harness.support_secret)
    sup_h = {"Authorization": f"Bearer {sup_tok}"}
    assert (await harness.client.get("/api/v1/admin/users", headers=sup_h)).status_code == 200
    assert (
        await harness.client.post(
            "/api/v1/admin/roles",
            json={"name": "s_bad", "permissions": []},
            headers={**sup_h, "Idempotency-Key": "sup-1"},
        )
    ).status_code == 403
    assert (
        await harness.client.post(
            "/api/v1/admin/settings/brand_name",
            json={"value": "hack", "code": "123456"},
            headers={**sup_h, "Idempotency-Key": "sup-2", "If-Match": '"0"'},
        )
    ).status_code == 403
    assert (
        await harness.client.put(
            "/api/v1/admin/flags/foo",
            json={"enabled": True, "version": 0},
            headers={**sup_h, "Idempotency-Key": "sup-3"},
        )
    ).status_code == 403

    # Finance and Approver cannot mutate users/settings/flags.
    for email, sec in [
        ("finance@example.org", harness.finance_secret),
        ("approver@example.org", harness.approver_secret),
    ]:
        tok, _ = await harness.login_admin(email, sec)
        h = {"Authorization": f"Bearer {tok}"}
        assert (
            await harness.client.post(
                "/api/v1/admin/settings/brand_name",
                json={"value": "nope", "code": "123456"},
                headers={**h, "Idempotency-Key": f"fa-{email}", "If-Match": '"0"'},
            )
        ).status_code == 403


async def test_users_pagination_masking_status_and_revoke(harness: _Harness) -> None:
    sup_tok, _ = await harness.login_admin("support@example.org", harness.support_secret)
    sup_h = {"Authorization": f"Bearer {sup_tok}"}

    # Verify PII masking on list and detail.
    r_list = await harness.client.get("/api/v1/admin/users?limit=2", headers=sup_h)
    assert r_list.status_code == 200
    page1 = r_list.json()
    assert len(page1["items"]) == 2
    assert "next_cursor" in page1
    r_page2 = await harness.client.get(
        f"/api/v1/admin/users?limit=2&cursor={page1['next_cursor']}", headers=sup_h
    )
    assert r_page2.status_code == 200
    page2 = r_page2.json()
    assert set(u["id"] for u in page1["items"]).isdisjoint(u["id"] for u in page2["items"])

    r_detail = await harness.client.get(
        f"/api/v1/admin/users/{harness.customer_id}", headers=sup_h
    )
    assert r_detail.status_code == 200
    detail = r_detail.json()
    assert detail["email"] == "a***@example.org"
    assert detail["mobile"] == "+9891****89"
    assert "alice.customer@example.org" not in r_detail.text
    assert "+989123456789" not in r_detail.text

    # Customer logs in; revoke kills access immediately.
    cust_tok, _cust_rt = await harness.login_customer("alice.customer@example.org")
    assert (
        await harness.client.get("/api/v1/me", headers={"Authorization": f"Bearer {cust_tok}"})
    ).status_code == 200

    r_rev = await harness.client.post(
        f"/api/v1/admin/users/{harness.customer_id}/revoke",
        headers={**sup_h, "Idempotency-Key": "rev-1"},
    )
    assert r_rev.status_code == 200 and r_rev.json() == {"ok": True}
    # Idempotency replay.
    r_rev2 = await harness.client.post(
        f"/api/v1/admin/users/{harness.customer_id}/revoke",
        headers={**sup_h, "Idempotency-Key": "rev-1"},
    )
    assert r_rev2.status_code == 200 and r_rev2.json() == {"ok": True}
    assert (
        await harness.client.get("/api/v1/me", headers={"Authorization": f"Bearer {cust_tok}"})
    ).status_code == 401

    # Re-login and block customer -> session revoked and status blocked.
    cust_tok2, _ = await harness.login_customer("alice.customer@example.org")
    r_blk = await harness.client.post(
        f"/api/v1/admin/users/{harness.customer_id}/status",
        json={"status": "blocked", "reason": "abuse detected"},
        headers={**sup_h, "Idempotency-Key": "blk-1"},
    )
    assert r_blk.status_code == 200
    assert r_blk.json()["status"] == "blocked"
    assert (
        await harness.client.get("/api/v1/me", headers={"Authorization": f"Bearer {cust_tok2}"})
    ).status_code == 401

    # Blocking the last admin with role-management capability MUST fail (409).
    r_last = await harness.client.post(
        f"/api/v1/admin/users/{harness.pm_id}/status",
        json={"status": "blocked", "reason": "attempt lockout"},
        headers={**sup_h, "Idempotency-Key": "blk-last"},
    )
    assert r_last.status_code == 409
    assert r_last.json()["code"] == "LAST_ADMIN_PROTECTED"


async def test_roles_mfa_self_promotion_and_last_admin(harness: _Harness) -> None:
    pm_tok, _ = await harness.login_admin("pm@example.org", harness.pm_secret)
    pm_h = {"Authorization": f"Bearer {pm_tok}"}

    # List roles returns strong ETag.
    r_roles = await harness.client.get("/api/v1/admin/roles", headers=pm_h)
    assert r_roles.status_code == 200
    etag1 = r_roles.headers.get("etag", "")
    assert etag1.startswith('"') and etag1.endswith('"')

    # Create role returns 201 and increments ETag.
    r_create = await harness.client.post(
        "/api/v1/admin/roles",
        json={"name": "ops_viewer", "permissions": ["get_admin_ops_health", "get_admin_jobs"]},
        headers={**pm_h, "Idempotency-Key": "role-c1"},
    )
    assert r_create.status_code == 201
    new_role_id = r_create.json()["id"]
    assert (
        await harness.client.post(
            "/api/v1/admin/roles",
            json={"name": "ops_viewer", "permissions": ["get_admin_ops_health", "get_admin_jobs"]},
            headers={**pm_h, "Idempotency-Key": "role-c1"},
        )
    ).json()["id"] == new_role_id

    # Duplicate name -> 409; unknown permission -> 422.
    assert (
        await harness.client.post(
            "/api/v1/admin/roles",
            json={"name": "ops_viewer", "permissions": []},
            headers={**pm_h, "Idempotency-Key": "role-c2"},
        )
    ).status_code == 409
    assert (
        await harness.client.post(
            "/api/v1/admin/roles",
            json={"name": "bad_perm", "permissions": ["nonexistent_perm"]},
            headers={**pm_h, "Idempotency-Key": "role-c3"},
        )
    ).status_code == 422

    # Update role increments version atomically; removing last role-admin perm blocked.
    r_upd = await harness.client.put(
        f"/api/v1/admin/roles/{new_role_id}",
        json={"name": "ops_viewer_v2", "permissions": ["get_admin_ops_health"]},
        headers=pm_h,
    )
    assert r_upd.status_code == 200
    assert r_upd.json()["name"] == "ops_viewer_v2"
    r_roles2 = await harness.client.get("/api/v1/admin/roles", headers=pm_h)
    assert r_roles2.headers["etag"] != etag1

    r_strip_last = await harness.client.put(
        f"/api/v1/admin/roles/{harness.role_ids['product_manager']}",
        json={"name": "product_manager", "permissions": ["get_admin_dashboard"]},
        headers=pm_h,
    )
    assert r_strip_last.status_code == 403
    assert r_strip_last.json()["code"] == "SELF_ROLE_MODIFICATION_FORBIDDEN"

    # Bad MFA on role assignment -> 401.
    r_bad_mfa = await harness.client.post(
        f"/api/v1/admin/users/{harness.customer_id}/roles",
        json={"role_ids": [new_role_id], "code": "000000"},
        headers={**pm_h, "Idempotency-Key": "ur-bad"},
    )
    assert r_bad_mfa.status_code == 401

    # Self-promotion MUST be rejected with 403.
    harness.clock.advance(31)
    self_code = harness.totp(harness.pm_secret)
    r_self = await harness.client.post(
        f"/api/v1/admin/users/{harness.pm_id}/roles",
        json={"role_ids": [harness.role_ids["product_manager"], new_role_id], "code": self_code},
        headers={**pm_h, "Idempotency-Key": "ur-self"},
    )
    assert r_self.status_code == 403
    assert r_self.json()["code"] == "SELF_PROMOTION_FORBIDDEN"

    # TOTP replay with NEW Idempotency-Key MUST be rejected (401).
    r_replay_totp = await harness.client.post(
        f"/api/v1/admin/users/{harness.customer_id}/roles",
        json={"role_ids": [new_role_id], "code": self_code},
        headers={**pm_h, "Idempotency-Key": "ur-replay-totp"},
    )
    assert r_replay_totp.status_code == 401

    # Fresh TOTP assigns role to customer; same Idempotency-Key replays cleanly.
    harness.clock.advance(31)
    fresh_code = harness.totp(harness.pm_secret)
    r_ok = await harness.client.post(
        f"/api/v1/admin/users/{harness.customer_id}/roles",
        json={"role_ids": [new_role_id], "code": fresh_code},
        headers={**pm_h, "Idempotency-Key": "ur-ok"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["permissions"] == ["get_admin_ops_health"]
    r_idem = await harness.client.post(
        f"/api/v1/admin/users/{harness.customer_id}/roles",
        json={"role_ids": [new_role_id], "code": fresh_code},
        headers={**pm_h, "Idempotency-Key": "ur-ok"},
    )
    assert r_idem.status_code == 200
    assert r_idem.json()["permissions"] == ["get_admin_ops_health"]


async def test_settings_if_match_replay_before_version_mfa_and_allowlist(harness: _Harness) -> None:
    pm_tok, _ = await harness.login_admin("pm@example.org", harness.pm_secret)
    pm_h = {"Authorization": f"Bearer {pm_tok}"}

    r_get0 = await harness.client.get("/api/v1/admin/settings", headers=pm_h)
    assert r_get0.status_code == 200
    assert r_get0.headers["etag"] == '"0"'

    # Missing If-Match -> 428.
    r_428 = await harness.client.post(
        "/api/v1/admin/settings/brand_name",
        json={"value": "Acme", "code": "123456"},
        headers={**pm_h, "Idempotency-Key": "set-428"},
    )
    assert r_428.status_code == 428

    # Weak / stale If-Match -> 412.
    r_weak = await harness.client.post(
        "/api/v1/admin/settings/brand_name",
        json={"value": "Acme", "code": "123456"},
        headers={**pm_h, "Idempotency-Key": "set-weak", "If-Match": 'W/"0"'},
    )
    assert r_weak.status_code == 412
    r_stale0 = await harness.client.post(
        "/api/v1/admin/settings/brand_name",
        json={"value": "Acme", "code": "123456"},
        headers={**pm_h, "Idempotency-Key": "set-stale0", "If-Match": '"5"'},
    )
    assert r_stale0.status_code == 412

    # Disallowed secret/infra keys -> 403.
    for forbidden_key in ("DEBUG", "JWT_PRIVATE_KEY_FILE", "DB_URL", "REDIS_URL"):
        r_forb = await harness.client.post(
            f"/api/v1/admin/settings/{forbidden_key}",
            json={"value": "true", "code": "123456"},
            headers={**pm_h, "Idempotency-Key": f"forb-{forbidden_key}", "If-Match": '"0"'},
        )
        assert r_forb.status_code == 403, forbidden_key
        assert r_forb.json()["code"] == "SETTING_KEY_FORBIDDEN"

    # Bad MFA code -> 401.
    r_bad_mfa = await harness.client.post(
        "/api/v1/admin/settings/brand_name",
        json={"value": "Acme", "code": "000000"},
        headers={**pm_h, "Idempotency-Key": "set-bad-mfa", "If-Match": '"0"'},
    )
    assert r_bad_mfa.status_code == 401

    # Valid update creates v1.
    harness.clock.advance(31)
    code1 = harness.totp(harness.pm_secret)
    r_set1 = await harness.client.post(
        "/api/v1/admin/settings/brand_name",
        json={"value": "Acme Corp", "code": code1},
        headers={**pm_h, "Idempotency-Key": "set-v1", "If-Match": '"0"'},
    )
    assert r_set1.status_code == 200
    assert r_set1.headers["etag"] == '"1"'
    assert r_set1.json() == {"key": "brand_name", "value": "Acme Corp", "version": 1}

    # SC-12: Replay with STALE If-Match ("0") AND reused TOTP MUST return cached 200!
    r_replay_stale = await harness.client.post(
        "/api/v1/admin/settings/brand_name",
        json={"value": "Acme Corp", "code": code1},
        headers={**pm_h, "Idempotency-Key": "set-v1", "If-Match": '"0"'},
    )
    assert r_replay_stale.status_code == 200
    assert r_replay_stale.headers["etag"] == '"1"'
    assert r_replay_stale.json()["version"] == 1

    # Replay even with OMITTED If-Match returns cached 200!
    r_replay_no_hdr = await harness.client.post(
        "/api/v1/admin/settings/brand_name",
        json={"value": "Acme Corp", "code": code1},
        headers={**pm_h, "Idempotency-Key": "set-v1"},
    )
    assert r_replay_no_hdr.status_code == 200

    # Same Idempotency-Key with different body -> 409 IDEMPOTENCY_CONFLICT.
    r_conflict = await harness.client.post(
        "/api/v1/admin/settings/brand_name",
        json={"value": "Other", "code": code1},
        headers={**pm_h, "Idempotency-Key": "set-v1", "If-Match": '"1"'},
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

    # New key with stale If-Match "0" -> 412; new key with reused TOTP -> 401.
    r_stale1 = await harness.client.post(
        "/api/v1/admin/settings/brand_name",
        json={"value": "Beta", "code": code1},
        headers={**pm_h, "Idempotency-Key": "set-stale1", "If-Match": '"0"'},
    )
    assert r_stale1.status_code == 412
    r_totp_replay = await harness.client.post(
        "/api/v1/admin/settings/brand_name",
        json={"value": "Beta", "code": code1},
        headers={**pm_h, "Idempotency-Key": "set-totp-replay", "If-Match": '"1"'},
    )
    assert r_totp_replay.status_code == 401

    r_get1 = await harness.client.get("/api/v1/admin/settings", headers=pm_h)
    assert r_get1.headers["etag"] == '"1"'


async def test_audit_masks_secrets_and_pii(harness: _Harness) -> None:
    await harness.audit.record(
        actor_id="admin@example.org",
        actor_type="admin",
        action="test.secret_check",
        resource_type="user",
        resource_id="alice.customer@example.org token=supersecret123 +989123456789",
        outcome="success",
        created_at=harness.clock.now(),
    )
    aud_tok, _ = await harness.login_admin("auditor@example.org", harness.auditor_secret)
    r = await harness.client.get(
        "/api/v1/admin/audit?search=test.secret_check",
        headers={"Authorization": f"Bearer {aud_tok}"},
    )
    assert r.status_code == 200
    body = r.json()
    assert len(body["items"]) == 1
    entry = body["items"][0]
    assert "supersecret123" not in r.text
    assert "alice.customer@example.org" not in r.text
    assert "admin@example.org" not in r.text
    assert "+989123456789" not in r.text
    assert entry["actor"] == "a***@example.org"


async def test_ops_ports_jobs_clamp_and_flags_version(tmp_path: Path) -> None:
    db_file = tmp_path / "ops_ports.db"
    db = DatabaseManager(DatabaseConfig(url=f"sqlite+aiosqlite:///{db_file.as_posix()}"))
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    clock = _FakeClock()
    jobs_spy = _SpyJobsPort(total=150)
    app, identity, _admin, _mon, audit_service = _build_app(
        db=db,
        clock=clock,
        notifications_port=_SpyNotificationsPort(),
        jobs_port=jobs_spy,
        health_checks=(_SpyHealthProbe("db", True, True), _SpyHealthProbe("smtp", False, False)),
        ops_metrics_port=_SpyMetricsPort(),
    )
    async with db.session_factory() as session:
        pm_role = RoleRecord(
            name="product_manager",
            description="pm",
            permissions_json=sorted(ROLE_DEFINITIONS["product_manager"].permissions),
            version=1,
            created_at=clock.now(),
            updated_at=clock.now(),
        )
        session.add(pm_role)
        await session.flush()
        pm_role_id = pm_role.id
        await session.commit()
    _, pm_secret = await _seed_user(
        db, identity,
        name="PM", email="pm@example.org", role_ids=[pm_role_id],
        enroll_mfa=True, created_at=clock.now(),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
        r1 = await client.post(
            "/api/v1/admin/auth/login",
            json={"identifier": "pm@example.org", "password": STRONG_PW},
        )
        code = pyotp.TOTP(pm_secret, digits=6, interval=30).at(int(clock.now().timestamp()))
        r2 = await client.post(
            "/api/v1/admin/auth/mfa",
            json={"mfa_ticket": r1.json()["mfa_ticket"], "code": code},
        )
        h = {"Authorization": f"Bearer {r2.json()['access_token']}"}

        # Notifications wired via port + status filter.
        rn = await client.get("/api/v1/admin/notifications?status=sent", headers=h)
        assert rn.status_code == 200
        assert [i["id"] for i in rn.json()["items"]] == ["n-1"]

        # Ops health reflects optional probe failure as degraded.
        rh = await client.get("/api/v1/admin/ops/health", headers=h)
        assert rh.status_code == 200
        assert rh.json() == {
            "health": "degraded",
            "backup_age_seconds": 120,
            "queue_lag_seconds": 5,
            "incidents": 1,
        }

        # Metrics skip sensitive keys.
        rm = await client.get("/api/v1/admin/ops/metrics", headers=h)
        assert rm.status_code == 200
        metric_keys = {m["key"] for m in rm.json()}
        assert "http_requests_total" in metric_keys
        assert "api_key" not in metric_keys
        assert "password" not in metric_keys
        assert "must-never-leak" not in rm.text

        # D-04: limit=999 accepted and clamped to <= 100.
        rj = await client.get("/api/v1/admin/jobs?limit=999", headers=h)
        assert rj.status_code == 200
        assert jobs_spy.requested_limits == [100]
        assert len(rj.json()["items"]) == 100

        # D-13: put_admin_flags_key preserves body.version (412 on stale) + idempotency + audit.
        rf0 = await client.get("/api/v1/admin/flags", headers=h)
        assert rf0.status_code == 200 and rf0.json() == []

        rf1 = await client.put(
            "/api/v1/admin/flags/new_checkout",
            json={"enabled": True, "version": 0},
            headers={**h, "Idempotency-Key": "flag-1"},
        )
        assert rf1.status_code == 200
        assert rf1.json() == {"key": "new_checkout", "enabled": True, "version": 1}

        # Idempotency replay returns cached v1 even though DB is at v1.
        rf_replay = await client.put(
            "/api/v1/admin/flags/new_checkout",
            json={"enabled": True, "version": 0},
            headers={**h, "Idempotency-Key": "flag-1"},
        )
        assert rf_replay.status_code == 200
        assert rf_replay.json()["version"] == 1

        # Stale version with new key -> 412.
        rf_stale = await client.put(
            "/api/v1/admin/flags/new_checkout",
            json={"enabled": False, "version": 0},
            headers={**h, "Idempotency-Key": "flag-stale"},
        )
        assert rf_stale.status_code == 412

        # Correct version advances to v2.
        rf2 = await client.put(
            "/api/v1/admin/flags/new_checkout",
            json={"enabled": False, "version": 1},
            headers={**h, "Idempotency-Key": "flag-2"},
        )
        assert rf2.status_code == 200
        assert rf2.json() == {"key": "new_checkout", "enabled": False, "version": 2}

        entries, _, _ = await audit_service.list_entries(action="ops.flag_updated")
        assert len(entries) == 2

        # Confirm DB persisted setting/audit cleanly.
        async with db.session_factory() as session:
            from database.models import FeatureFlagRecord

            row = await session.scalar(
                select(FeatureFlagRecord).where(FeatureFlagRecord.key == "new_checkout")
            )
            assert row is not None and row.version == 2 and row.enabled is False

    await db.dispose()


def test_alembic_admin_migration_roundtrip(tmp_path: Path) -> None:
    db_file = tmp_path / "mig_admin.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    sync_url = f"sqlite:///{db_file.as_posix()}"

    cfg = AlembicConfig(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    script = ScriptDirectory.from_config(cfg)
    assert len(script.get_heads()) == 1
    assert script.get_revision("0004_admin") is not None

    engine = create_engine(sync_url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert "app_settings" in tables
        cols = {c["name"] for c in inspect(engine).get_columns("app_settings")}
        assert {"key", "value_json", "updated_by", "version", "created_at", "updated_at"} <= cols
    finally:
        engine.dispose()

    command.downgrade(cfg, "0003_identity")
    engine = create_engine(sync_url)
    try:
        assert "app_settings" not in set(inspect(engine).get_table_names())
    finally:
        engine.dispose()

    command.upgrade(cfg, "head")
    engine = create_engine(sync_url)
    try:
        assert "app_settings" in set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
