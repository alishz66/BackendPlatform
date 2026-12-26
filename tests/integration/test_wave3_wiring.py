"""End-to-end Wave 3 wiring, migration merge, security, and realtime integration tests (T-3.5)."""

from __future__ import annotations

import base64
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, inspect, select, update

import administration.models  # noqa: F401 - register app_settings
import audit.models  # noqa: F401 - register audit_log
import database.models  # noqa: F401 - register core tables
import events.models  # noqa: F401 - register jobs tables
import identity.models  # noqa: F401 - register identity tables
import notifications.models  # noqa: F401 - register notifications tables
import storage.models  # noqa: F401 - register storage tables
import storage.repository as storage_repo
from administration.service import AdminService
from audit.service import AuditService
from cache.backends import InMemoryRedisBackend
from cache.clients import RedisControlClient
from cache.namespace import KeyNamespace
from configuration.settings import Settings
from core.main import create_app
from database.flag_store import AsyncFeatureFlagRepository
from database.idempotency import IdempotencyService
from events.models import DeadLetterJob
from identity.config import IdentityConfig
from identity.models import IdentityRecord, RoleRecord, UserRecord, UserRoleRecord
from identity.service import IdentityService
from jobs.service import JobsService
from monitoring.service import MonitoringService
from notifications.models import NotificationRecord
from notifications.schemas import NotificationsConfig
from notifications.service import (
    DirectOtpDeliveryAdapter,
    NotificationService,
    SqlVerifiedRecipientAdapter,
)
from platform_access.policy import Principal
from platform_core.ports import HealthCheckResult
from platform_db.base import Base
from platform_db.engine import DatabaseConfig, DatabaseManager
from platform_identity.jwt_keys import (
    JWT_ALGORITHM,
    JwtKeyManager,
    generate_rsa_keypair_pem,
)
from platform_identity.passwords import PasswordHasherService
from platform_identity.tokens import TokenManager
from platform_notifications.smsir import MockSmsAdapter
from platform_notifications.smtp import MockEmailAdapter
from platform_storage.local_adapter import LocalFilesystemAdapter
from realtime.hub import RealtimeHub
from realtime.service import RealtimeService
from registry.bootstrap import build_wave3_registry, wire_wave3_ports
from security.csrf import CSRFProtector
from storage.models import FileRecord, FileVersionRecord, StorageQuotaRecord
from storage.repository import release_expired_pending_uploads
from storage.scanner import MockClamAVScanner
from storage.service_v4 import StorageServiceV4
from storage.service_v41a import StorageServiceV41a
from storage.service_v41b import StorageServiceV41b

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
ALLOWED_ORIGIN = "https://app.example.com"

EXPECTED_WAVE1_TO_3_TABLES: frozenset[str] = frozenset(
    {
        # core (0001)
        "outbox",
        "inbox",
        "idempotency_keys",
        "feature_flags",
        # audit (0002)
        "audit_log",
        # identity (0003)
        "users",
        "identities",
        "credentials",
        "roles",
        "user_roles",
        "sessions",
        "refresh_tokens",
        "otp_audit_meta",
        "action_tokens",
        "admin_mfa",
        # admin (0004)
        "app_settings",
        # jobs (0005)
        "event_sequences",
        "dead_letter_jobs",
        "scheduled_jobs",
        # notifications (0006_notifications)
        "notifications",
        "email_suppressions",
        # storage (0006_storage)
        "file_folders",
        "files",
        "file_versions",
        "file_shares",
        "storage_quotas",
        "file_derivatives",
    }
)


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 26, 20, 0, 0, tzinfo=UTC)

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


class _StaticHealthCheck:
    def __init__(self, name: str, *, ok: bool = True, required: bool = False) -> None:
        self.name = name
        self.required = required
        self._ok = ok

    async def check(self) -> HealthCheckResult:
        return HealthCheckResult(
            name=self.name,
            ok=self._ok,
            required=self.required,
            detail="ok" if self._ok else "down",
        )


def _mint_service_jwt(
    *,
    private_pem: bytes,
    kid: str,
    issuer: str,
    audience: str,
    now: datetime,
    sub: str = "svc-notifier",
    sid: str = "svc-sess-1",
    typ: str = "service",
    ttl_seconds: int = 300,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    now_ts = int(now.timestamp())
    claims: dict[str, Any] = {
        "sub": sub,
        "sid": sid,
        "jti": uuid.uuid4().hex,
        "iss": issuer,
        "aud": audience,
        "iat": now_ts,
        "nbf": now_ts,
        "exp": now_ts + ttl_seconds,
        "typ": typ,
    }
    if extra_claims:
        claims.update(extra_claims)
    return jwt.encode(
        claims,
        private_pem,
        algorithm=JWT_ALGORITHM,
        headers={"kid": kid, "typ": "JWT"},
    )


def _base_settings(
    *,
    enabled_modules: tuple[str, ...],
    include_notification_secrets: bool = False,
    include_storage_secret: bool = False,
    public_pem: bytes,
    private_pem: bytes,
) -> Settings:
    extra_secrets: dict[str, SecretStr] = {}
    if include_storage_secret:
        extra_secrets["storage_signing_secret"] = SecretStr(
            "storage-signing-secret-for-wave3-integration-tests-32b"
        )
    return Settings(
        app_id="core",
        environment="test",
        auth_mode="required",
        enabled_modules=enabled_modules,
        allowed_hosts=("testserver", "localhost", "127.0.0.1"),
        web_origins=(ALLOWED_ORIGIN,),
        admin_origins=(ALLOWED_ORIGIN,),
        ws_allowed_origins=(ALLOWED_ORIGIN,),
        jwt_private_key=SecretStr(private_pem.decode("utf-8")),
        jwt_public_key=SecretStr(public_pem.decode("utf-8")),
        session_secret=SecretStr("session-secret-wave3-integration-tests-32bytes"),
        sms_api_key=SecretStr("sms-key-test-123456") if include_notification_secrets else None,
        smtp_password=SecretStr("smtp-pass-test-123456") if include_notification_secrets else None,
        extra_secrets=extra_secrets,
    )


@dataclass
class _Wave3Stack:
    app: FastAPI
    db: DatabaseManager
    clock: _FakeClock
    private_pem: bytes
    public_pem: bytes
    kid: str
    issuer: str
    identity: IdentityService
    admin: AdminService
    monitoring: MonitoringService
    notifications: NotificationService
    jobs: JobsService
    otp_adapter: DirectOtpDeliveryAdapter
    sms_adapter: MockSmsAdapter
    email_adapter: MockEmailAdapter
    hub: RealtimeHub
    realtime: RealtimeService
    storage_adapter: LocalFilesystemAdapter
    file_owners: dict[str, str]


async def _build_wave3_stack(
    tmp_path: Path,
    *,
    enabled_modules: tuple[str, ...] | None = None,
    settings_modules: tuple[str, ...] | None = None,
    include_notification_secrets: bool = True,
    include_storage_secret: bool = True,
    health_ok: bool = True,
) -> _Wave3Stack:
    clock = _FakeClock()
    db_path = tmp_path / f"wave3_{uuid.uuid4().hex}.db"
    db = DatabaseManager(DatabaseConfig(url=f"sqlite+aiosqlite:///{db_path.as_posix()}"))
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    private_pem, public_pem = generate_rsa_keypair_pem()
    kid = "wave3-k1"
    issuer = "https://auth.platform.local"
    jwt_keys = JwtKeyManager(
        issuer=issuer,
        active_kid=kid,
        private_key_pem=private_pem,
        public_key_pem=public_pem,
        clock=clock,
    )
    redis_backend = InMemoryRedisBackend(clock=lambda: clock.now().timestamp())
    redis_control = RedisControlClient(
        redis_backend,
        KeyNamespace(env="test", app_id="core", version="v4"),
        hmac_secret=b"wave3-control-hmac-secret-32bytes!",
    )
    idempotency = IdempotencyService(db.session_factory, clock=clock)
    audit = AuditService(db.session_factory, clock=clock)
    encryption = _TestEncryption()
    hasher = PasswordHasherService(time_cost=1, memory_cost=8192, parallelism=1)
    tokens = TokenManager(pepper="wave3-token-hmac-secret-32bytes!")
    csrf = CSRFProtector(secret=b"wave3-csrf-hmac-secret-32bytes!!")
    cfg = IdentityConfig(app_id="core", issuer=issuer)

    identity = IdentityService(
        session_factory=db.session_factory,
        redis_control=redis_control,
        jwt_keys=jwt_keys,
        token_manager=tokens,
        csrf_protector=csrf,
        password_hasher=hasher,
        encryption=encryption,
        hmac_secret="wave3-otp-hmac-secret-32bytes!!",
        config=cfg,
        clock=clock,
        audit_service=audit,
    )
    sms_adapter = MockSmsAdapter()
    email_adapter = MockEmailAdapter()
    otp_adapter = DirectOtpDeliveryAdapter(
        sms_adapter=sms_adapter,
        email_adapter=email_adapter,
    )
    notifications = NotificationService(
        session_factory=db.session_factory,
        idempotency=idempotency,
        recipients=SqlVerifiedRecipientAdapter(db.session_factory),
        sms_adapter=sms_adapter,
        email_adapter=email_adapter,
        config=NotificationsConfig(app_id="core", push_adapter_enabled=False),
        clock=clock,
    )
    jobs = JobsService(db.session_factory, redis_control=redis_control, clock=clock)
    health_check = _StaticHealthCheck("wave3-smoke-check", ok=health_ok, required=False)

    ports = wire_wave3_ports(
        jobs_service=jobs,
        notification_service=notifications,
        otp_delivery=otp_adapter,
        health_checks=(health_check,),
        identity_service=identity,
    )
    admin = AdminService(
        session_factory=db.session_factory,
        idempotency=idempotency,
        redis_control=redis_control,
        encryption=encryption,
        audit_service=audit,
        notifications_port=ports.notifications_port,
        clock=clock,
    )
    monitoring = MonitoringService(
        flag_repo=AsyncFeatureFlagRepository(db.session_factory, clock=clock),
        idempotency=idempotency,
        audit_service=audit,
        health_checks=ports.health_checks,
        jobs_port=ports.jobs_port,
        clock=clock,
    )

    storage_root = tmp_path / f"storage_{uuid.uuid4().hex}"
    storage_adapter = LocalFilesystemAdapter(
        storage_root,
        signing_secret=b"storage-signing-secret-for-wave3-integration-tests-32b",
    )
    scanner = MockClamAVScanner()
    storage_v4 = StorageServiceV4(
        db.session_factory,
        adapter=storage_adapter,
        scanner=scanner,
        idempotency=idempotency,
        clock=clock,
    )
    storage_v41a = StorageServiceV41a(
        db.session_factory,
        adapter=storage_adapter,
        scanner=scanner,
        idempotency=idempotency,
        audit_service=audit,
        encryption=encryption,
        redis_control=redis_control,
        clock=clock,
    )
    storage_v41b = StorageServiceV41b(
        db.session_factory,
        adapter=storage_adapter,
        idempotency=idempotency,
        share_token_secret=b"wave3-share-secret-for-tests-32bytes",
        clock=clock,
    )

    file_owners: dict[str, str] = {}

    async def _file_ownership(topic: str, resource_id: str, principal: Principal) -> bool:
        del topic
        return file_owners.get(resource_id) == principal.user_id

    hub = RealtimeHub(
        redis_control=redis_control,
        session_factory=db.session_factory,
        clock=clock,
    )
    hub.register_ownership_checker("file.*", _file_ownership)
    realtime = RealtimeService(
        redis_control=redis_control,
        hub=hub,
        ws_allowed_origins=(ALLOWED_ORIGIN,),
        clock=clock,
    )

    effective_settings_modules = (
        settings_modules
        if settings_modules is not None
        else (
            enabled_modules
            if enabled_modules is not None
            else (
                "identity",
                "administration",
                "monitoring",
                "notifications",
                "storage",
                "realtime",
            )
        )
    )
    settings = _base_settings(
        enabled_modules=effective_settings_modules,
        include_notification_secrets=include_notification_secrets,
        include_storage_secret=include_storage_secret,
        public_pem=public_pem,
        private_pem=private_pem,
    )
    registry = build_wave3_registry(
        enabled_modules=enabled_modules,
        identity_service=identity,
        admin_service=admin,
        monitoring_service=monitoring,
        notification_service=notifications,
        storage_service_v4=storage_v4,
        storage_service_v41a=storage_v41a,
        storage_service_v41b=storage_v41b,
        realtime_service=realtime,
        resolver=identity,
    )
    app = create_app(
        settings=settings,
        registry=registry,
        audit_service=audit,
        redis_control=redis_control,
    )
    app.state.access_resolver = identity
    return _Wave3Stack(
        app=app,
        db=db,
        clock=clock,
        private_pem=private_pem,
        public_pem=public_pem,
        kid=kid,
        issuer=issuer,
        identity=identity,
        admin=admin,
        monitoring=monitoring,
        notifications=notifications,
        jobs=jobs,
        otp_adapter=otp_adapter,
        sms_adapter=sms_adapter,
        email_adapter=email_adapter,
        hub=hub,
        realtime=realtime,
        storage_adapter=storage_adapter,
        file_owners=file_owners,
    )


async def _seed_user_and_token(
    stack: _Wave3Stack,
    *,
    user_id: str,
    email: str,
    mobile: str | None = None,
    permissions: list[str] | None = None,
    admin: bool = False,
) -> str:
    now = stack.clock.now()
    async with stack.db.session_factory() as session:
        session.add(
            UserRecord(id=user_id, name=user_id, status="active", created_at=now, updated_at=now)
        )
        await session.flush()
        session.add(
            IdentityRecord(
                id=uuid.uuid4().hex,
                user_id=user_id,
                kind="email",
                value=email,
                verified_at=now,
                created_at=now,
            )
        )
        if mobile is not None:
            session.add(
                IdentityRecord(
                    id=uuid.uuid4().hex,
                    user_id=user_id,
                    kind="mobile",
                    value=mobile,
                    verified_at=now,
                    created_at=now,
                )
            )
        if permissions:
            role_id = f"role-{user_id}"
            session.add(
                RoleRecord(
                    id=role_id,
                    name=f"Role-{user_id}",
                    description="Wave 3 test role",
                    permissions_json=permissions,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.flush()
            session.add(
                UserRoleRecord(
                    id=uuid.uuid4().hex,
                    user_id=user_id,
                    role_id=role_id,
                )
            )
        await session.flush()
        _sess, access_token, _refresh, _ttl = await stack.identity._create_session_and_refresh(
            session,
            user_id=user_id,
            audience="core-admin" if admin else "core",
            device_label="wave3-test",
            admin=admin,
        )
        await session.commit()
    return access_token


def test_alembic_single_head_and_upgrade_creates_all_wave1_to_3_tables(tmp_path: Path) -> None:
    cfg = AlembicConfig(str(ALEMBIC_INI))
    script_dir = ScriptDirectory.from_config(cfg)
    heads = script_dir.get_heads()
    assert len(heads) == 1
    assert script_dir.get_revision("0007_wave3_merge") is not None

    db_file = tmp_path / "wave3_migrate.db"
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file.as_posix()}")
    command.upgrade(cfg, "head")

    sync_engine = create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        tables = set(inspect(sync_engine).get_table_names())
    finally:
        sync_engine.dispose()

    missing = EXPECTED_WAVE1_TO_3_TABLES - tables
    assert not missing, f"Missing expected migrated tables: {sorted(missing)}"


async def test_disabled_storage_and_realtime_omit_routes_and_secrets(tmp_path: Path) -> None:
    # Subset without storage/realtime and without STORAGE_SIGNING_SECRET.
    subset_stack = await _build_wave3_stack(
        tmp_path,
        enabled_modules=("identity", "administration", "monitoring", "notifications"),
        include_notification_secrets=True,
        include_storage_secret=False,
    )
    try:
        paths = subset_stack.app.openapi()["paths"]
        assert "/api/v1/admin/notifications" in paths
        assert "/api/v1/admin/jobs" in paths
        assert "/api/v1/internal/notifications" in paths
        assert not any(p.startswith("/api/v1/files") for p in paths)
        assert not any("/realtime" in p for p in paths)
        assert not any("/shares" in p for p in paths)
        assert "storage" not in subset_stack.app.state.enabled_modules
        assert "realtime" not in subset_stack.app.state.enabled_modules
    finally:
        await subset_stack.db.dispose()

    # Full registry filtered via Settings.enabled_modules omits notifications/storage/realtime
    # and requires ZERO SMS_API_KEY / SMTP_PASSWORD / STORAGE_SIGNING_SECRET.
    filtered_stack = await _build_wave3_stack(
        tmp_path,
        enabled_modules=None,
        settings_modules=("identity", "administration", "monitoring"),
        include_notification_secrets=False,
        include_storage_secret=False,
    )
    try:
        paths = filtered_stack.app.openapi()["paths"]
        assert "/api/v1/admin/notifications" in paths
        assert "/api/v1/admin/jobs" in paths
        assert "/api/v1/internal/notifications" not in paths
        assert not any(p.startswith("/api/v1/files") for p in paths)
        assert not any("/realtime" in p for p in paths)
    finally:
        await filtered_stack.db.dispose()

    # Full Wave 3 stack includes all module routes.
    full_stack = await _build_wave3_stack(tmp_path)
    try:
        paths = full_stack.app.openapi()["paths"]
        assert "/api/v1/internal/notifications" in paths
        assert "/api/v1/files/upload-url" in paths
        assert "/api/v1/realtime/tickets" in paths
        assert "/api/v1/admin/realtime/tickets" in paths
    finally:
        await full_stack.db.dispose()


async def test_wired_admin_notifications_jobs_health_and_otp_port(tmp_path: Path) -> None:
    stack = await _build_wave3_stack(tmp_path)
    statuses: list[int] = []
    try:
        assert stack.identity._otp_delivery is stack.otp_adapter
        await _seed_user_and_token(
            stack,
            user_id="recip-1",
            email="recip1@example.com",
            mobile="09123456789",
        )
        admin_tok = await _seed_user_and_token(
            stack,
            user_id="admin-1",
            email="admin1@example.com",
            permissions=["get_admin_notifications", "get_admin_jobs", "get_admin_ops_health"],
            admin=True,
        )
        now = stack.clock.now()
        async with stack.db.session_factory() as session:
            session.add(
                DeadLetterJob(
                    event_id="evt-dlq-1",
                    consumer_name="storage-scan",
                    stream_name="storage.scan",
                    stream_message_id="1-0",
                    topic="file.uploaded",
                    aggregate="file",
                    resource_id="file-1",
                    seq=1,
                    payload_json={"file_id": "file-1"},
                    attempts=3,
                    last_error="transient_timeout",
                    state="dead_letter",
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.commit()

        svc_tok = _mint_service_jwt(
            private_pem=stack.private_pem,
            kid=stack.kid,
            issuer=stack.issuer,
            audience="core-service",
            now=now,
            extra_claims={"scopes": ["post_internal_notifications"]},
        )

        # Direct OTP delivery bypasses the generic notifications history table (SC-18).
        await stack.identity._otp_delivery.send_otp(
            target="09123456789",
            channel="sms",
            purpose="login",
            code="123456",
            challenge_id="chg-1",
        )
        assert len(stack.sms_adapter.sent_requests) == 1

        transport = httpx.ASGITransport(app=stack.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_send = await client.post(
                "/api/v1/internal/notifications",
                headers={
                    "Authorization": f"Bearer {svc_tok}",
                    "Idempotency-Key": "wave3-notif-1",
                },
                json={
                    "recipient_id": "recip-1",
                    "template_id": "account_notice",
                    "channel": "email",
                },
            )
            statuses.append(r_send.status_code)
            assert r_send.status_code == 200, r_send.text
            sent_id = r_send.json()["id"]

            r_notifs = await client.get(
                "/api/v1/admin/notifications",
                headers={"Authorization": f"Bearer {admin_tok}"},
            )
            statuses.append(r_notifs.status_code)
            assert r_notifs.status_code == 200, r_notifs.text
            notif_items = r_notifs.json()["items"]
            assert [item["id"] for item in notif_items] == [sent_id]

            r_jobs = await client.get(
                "/api/v1/admin/jobs",
                headers={"Authorization": f"Bearer {admin_tok}"},
            )
            statuses.append(r_jobs.status_code)
            assert r_jobs.status_code == 200, r_jobs.text
            job_items = r_jobs.json()["items"]
            assert len(job_items) == 1
            assert job_items[0]["id"].startswith("dlq:")
            assert job_items[0]["state"] == "dead_letter"
            assert job_items[0]["attempts"] == 3

            r_health = await client.get(
                "/api/v1/admin/ops/health",
                headers={"Authorization": f"Bearer {admin_tok}"},
            )
            statuses.append(r_health.status_code)
            assert r_health.status_code == 200
            assert r_health.json()["health"] == "healthy"
            assert r_health.json()["incidents"] == 0

        async with stack.db.session_factory() as session:
            db_notifs = list((await session.scalars(select(NotificationRecord))).all())
            assert len(db_notifs) == 1  # OTP never persisted in notifications table.
        assert all(code < 500 for code in statuses), f"Unexpected 5xx: {statuses}"
    finally:
        await stack.db.dispose()


async def test_service_jwt_scope_enforcement_on_internal_notifications(tmp_path: Path) -> None:
    stack = await _build_wave3_stack(tmp_path)
    statuses: list[int] = []
    try:
        await _seed_user_and_token(
            stack,
            user_id="recip-2",
            email="recip2@example.com",
            mobile="09123456780",
        )
        now = stack.clock.now()
        body = {
            "recipient_id": "recip-2",
            "template_id": "account_notice",
            "channel": "email",
        }

        tok_scopes_ok = _mint_service_jwt(
            private_pem=stack.private_pem,
            kid=stack.kid,
            issuer=stack.issuer,
            audience="core-service",
            now=now,
            extra_claims={"scopes": ["post_internal_notifications"]},
        )
        tok_scope_str_ok = _mint_service_jwt(
            private_pem=stack.private_pem,
            kid=stack.kid,
            issuer=stack.issuer,
            audience="core-service",
            now=now,
            extra_claims={"scope": "other_scope post_internal_notifications"},
        )
        tok_no_scope = _mint_service_jwt(
            private_pem=stack.private_pem,
            kid=stack.kid,
            issuer=stack.issuer,
            audience="core-service",
            now=now,
        )
        tok_wrong_scope = _mint_service_jwt(
            private_pem=stack.private_pem,
            kid=stack.kid,
            issuer=stack.issuer,
            audience="core-service",
            now=now,
            extra_claims={"scopes": ["read_only"]},
        )
        tok_wrong_aud = _mint_service_jwt(
            private_pem=stack.private_pem,
            kid=stack.kid,
            issuer=stack.issuer,
            audience="core",
            now=now,
            extra_claims={"scopes": ["post_internal_notifications"]},
        )
        tok_wrong_typ = _mint_service_jwt(
            private_pem=stack.private_pem,
            kid=stack.kid,
            issuer=stack.issuer,
            audience="core-service",
            now=now,
            typ="access",
            extra_claims={"scopes": ["post_internal_notifications"]},
        )
        tok_extra_claim = _mint_service_jwt(
            private_pem=stack.private_pem,
            kid=stack.kid,
            issuer=stack.issuer,
            audience="core-service",
            now=now,
            extra_claims={"scopes": ["post_internal_notifications"], "admin": True},
        )
        tok_bad_scopes_type = _mint_service_jwt(
            private_pem=stack.private_pem,
            kid=stack.kid,
            issuer=stack.issuer,
            audience="core-service",
            now=now,
            extra_claims={"scopes": [123]},
        )

        cases = [
            ("svc-ok-list", tok_scopes_ok, 200),
            ("svc-ok-str", tok_scope_str_ok, 200),
            ("svc-empty", tok_no_scope, 403),
            ("svc-wrong-scope", tok_wrong_scope, 403),
            ("svc-wrong-aud", tok_wrong_aud, 401),
            ("svc-wrong-typ", tok_wrong_typ, 401),
            ("svc-extra-claim", tok_extra_claim, 401),
            ("svc-bad-type", tok_bad_scopes_type, 401),
        ]

        transport = httpx.ASGITransport(app=stack.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for idem_key, token, expected_status in cases:
                resp = await client.post(
                    "/api/v1/internal/notifications",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Idempotency-Key": idem_key,
                    },
                    json=body,
                )
                statuses.append(resp.status_code)
                assert resp.status_code == expected_status, (
                    f"Case {idem_key}: expected {expected_status}, got {resp.status_code} "
                    f"({resp.text})"
                )

        assert all(code < 500 for code in statuses), f"Unexpected 5xx: {statuses}"
    finally:
        await stack.db.dispose()


def test_file_scanned_event_reaches_authorized_wss_subscriber_and_denies_other(
    tmp_path: Path,
) -> None:
    import asyncio

    stack = asyncio.run(_build_wave3_stack(tmp_path))
    owner_tok = asyncio.run(
        _seed_user_and_token(stack, user_id="owner-1", email="owner1@example.com")
    )
    other_tok = asyncio.run(
        _seed_user_and_token(stack, user_id="other-1", email="other1@example.com")
    )
    file_id = "file-wave3-scan-1"
    stack.file_owners[file_id] = "owner-1"
    statuses: list[int] = []

    try:
        with TestClient(stack.app) as client:
            r_owner_ticket = client.post(
                "/api/v1/realtime/tickets",
                headers={"Authorization": f"Bearer {owner_tok}"},
            )
            statuses.append(r_owner_ticket.status_code)
            assert r_owner_ticket.status_code == 201, r_owner_ticket.text
            owner_ticket = r_owner_ticket.json()["ticket"]

            r_other_ticket = client.post(
                "/api/v1/realtime/tickets",
                headers={"Authorization": f"Bearer {other_tok}"},
            )
            statuses.append(r_other_ticket.status_code)
            assert r_other_ticket.status_code == 201, r_other_ticket.text
            other_ticket = r_other_ticket.json()["ticket"]

            ws_headers = {"Origin": ALLOWED_ORIGIN}
            with (
                client.websocket_connect("/api/v1/realtime/ws", headers=ws_headers) as ws_owner,
                client.websocket_connect("/api/v1/realtime/ws", headers=ws_headers) as ws_other,
            ):
                ws_owner.send_json({"op": "auth", "ticket": owner_ticket})
                assert ws_owner.receive_json()["op"] == "ready"

                ws_other.send_json({"op": "auth", "ticket": other_ticket})
                assert ws_other.receive_json()["op"] == "ready"

                ws_owner.send_json(
                    {"op": "subscribe", "topic": "file.scanned", "resource_id": file_id}
                )
                sub_ok = ws_owner.receive_json()
                assert sub_ok["op"] == "subscribed"
                assert sub_ok["topic"] == "file.scanned"
                assert sub_ok["resource_id"] == file_id

                ws_other.send_json(
                    {"op": "subscribe", "topic": "file.scanned", "resource_id": file_id}
                )
                sub_err = ws_other.receive_json()
                assert sub_err["op"] == "error"
                assert sub_err["code"] == "FORBIDDEN"

                assert client.portal is not None
                client.portal.call(
                    lambda: stack.hub.publish_event(
                        topic="file.scanned",
                        resource_id=file_id,
                        data={"file_id": file_id, "scan_state": "clean"},
                    )
                )

                ev_owner = ws_owner.receive_json()
                assert ev_owner["op"] == "event"
                assert ev_owner["topic"] == "file.scanned"
                assert ev_owner["resource_id"] == file_id
                assert ev_owner["data"]["scan_state"] == "clean"

                # Unauthorized subscriber receives pong with no leaked file.scanned frame.
                ws_other.send_json({"op": "ping"})
                assert ws_other.receive_json()["op"] == "pong"

        assert all(code < 500 for code in statuses), f"Unexpected 5xx: {statuses}"
    finally:
        asyncio.run(stack.db.dispose())


async def test_orphan_gc_conditional_update_never_overwrites_scanning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stack = await _build_wave3_stack(tmp_path)
    try:
        now = stack.clock.now()
        expired_at = now - timedelta(seconds=60)
        file_id = "file-race-1"
        object_key = "default/owner-race/file-race-1/v1.png"
        await stack.storage_adapter.put_bytes(object_key, b"x" * 1024)

        async with stack.db.session_factory() as session:
            session.add(
                StorageQuotaRecord(
                    scope_type="user",
                    scope_id="owner-race",
                    soft_limit_bytes=2048,
                    hard_limit_bytes=4096,
                    used_bytes=0,
                    reserved_bytes=1024,
                    used_file_count=1,
                    updated_at=now,
                )
            )
            session.add(
                FileRecord(
                    id=file_id,
                    owner_id="owner-race",
                    namespace="default",
                    filename="race.png",
                    extension=".png",
                    declared_content_type="image/png",
                    size_bytes=1024,
                    object_key=object_key,
                    storage_driver="local",
                    bucket="local",
                    scan_state="pending_upload",
                    visibility="private",
                    current_version=1,
                    upload_expires_at=expired_at,
                    version=1,
                    created_at=expired_at - timedelta(seconds=60),
                    updated_at=expired_at - timedelta(seconds=60),
                )
            )
            session.add(
                FileVersionRecord(
                    id="ver-race-1",
                    file_id=file_id,
                    version_number=1,
                    object_key=object_key,
                    size_bytes=1024,
                    scan_state="pending_upload",
                    created_by="owner-race",
                    created_at=expired_at - timedelta(seconds=60),
                )
            )
            await session.commit()

        # Simulate concurrent transition to 'scanning' right after Orphan GC reads the row.
        orig_lock = storage_repo.lock_file_for_update
        raced = False

        async def _racing_lock(session: Any, fid: str) -> FileRecord | None:
            nonlocal raced
            row = await orig_lock(session, fid)
            if not raced and row is not None and fid == file_id:
                raced = True
                async with stack.db.session_factory() as other_session:
                    await other_session.execute(
                        update(FileRecord)
                        .where(FileRecord.id == file_id)
                        .values(scan_state="scanning", version=FileRecord.version + 1)
                    )
                    await other_session.commit()
            return row

        monkeypatch.setattr(storage_repo, "lock_file_for_update", _racing_lock)

        gc = await release_expired_pending_uploads(
            stack.db.session_factory,
            adapter=stack.storage_adapter,
            clock=stack.clock,
        )
        assert raced is True
        assert gc.scanned == 1
        assert gc.expired == 0
        assert gc.bytes_released == 0
        assert gc.objects_deleted == 0

        async with stack.db.session_factory() as session:
            refreshed = await session.get(FileRecord, file_id)
            assert refreshed is not None
            assert refreshed.scan_state == "scanning"
            quota = await session.get(StorageQuotaRecord, ("user", "owner-race"))
            assert quota is not None
            assert quota.reserved_bytes == 1024
            assert quota.used_file_count == 1
            ver = await session.get(FileVersionRecord, "ver-race-1")
            assert ver is not None
            assert ver.scan_state == "pending_upload"

        # Object must NOT have been deleted because CAS UPDATE matched 0 rows.
        obj_stat = await stack.storage_adapter.stat_object(object_key)
        assert obj_stat.size_bytes == 1024
    finally:
        await stack.db.dispose()
