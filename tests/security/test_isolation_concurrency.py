"""Final Release 1 dual-app isolation, concurrency, chaos, and DR safety suite (T-6.3)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import jwt
import pyotp
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

import administration.models  # noqa: F401
import ai.models  # noqa: F401
import approvals.models  # noqa: F401
import audit.models  # noqa: F401
import billing.models  # noqa: F401
import bridge.models  # noqa: F401
import database.models  # noqa: F401
import events.models  # noqa: F401
import identity.models  # noqa: F401
import knowledge.models  # noqa: F401
import notifications.models  # noqa: F401
import storage.models  # noqa: F401
from administration.service import AdminService
from ai.providers import MockAIProvider
from ai.service import AIConfig, AIService
from audit.service import AuditService
from billing.models import PaymentAttemptRecord
from billing.service import BillingService
from bridge.config import BridgeConfig, BridgeToolDefinition, TrustedDeployment
from bridge.service import BridgeService
from cache.backends import InMemoryRedisBackend
from cache.clients import RedisCacheClient, RedisControlClient, cache_health, control_health
from cache.namespace import KeyNamespace
from configuration.settings import Settings
from core.main import create_app
from database.flag_store import AsyncFeatureFlagRepository
from database.idempotency import IdempotencyService
from database.models import OutboxEvent
from identity.config import IdentityConfig
from identity.models import (
    AdminMfaRecord,
    CredentialRecord,
    IdentityRecord,
    OtpAuditMetaRecord,
    RefreshTokenRecord,
    RoleRecord,
    SessionRecord,
    UserRecord,
    UserRoleRecord,
)
from identity.service import IdentityService
from jobs.service import JobsService
from knowledge.normalize import INSUFFICIENT_EVIDENCE_TEXT
from knowledge.service import KnowledgeConfig, KnowledgeService
from monitoring.service import MonitoringService
from notifications.schemas import NotificationsConfig
from notifications.service import (
    DirectOtpDeliveryAdapter,
    NotificationService,
    SqlVerifiedRecipientAdapter,
)
from platform_access.policy import Principal
from platform_core.errors import ServiceUnavailableError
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
from platform_payments.nextpay import MockNextPayAdapter
from platform_payments.zarinpal import MockZarinPalAdapter
from platform_payments.zibal import MockZibalAdapter
from platform_storage.local_adapter import LocalFilesystemAdapter
from realtime.hub import WS_CLOSE_SLOW_CLIENT, RealtimeHub
from realtime.service import RealtimeService
from registry.bootstrap import (
    FULL_PLATFORM_MODULE_IDS,
    build_full_platform_registry,
    wire_wave3_ports,
)
from security.csrf import CSRFProtector
from storage.models import FileRecord, StorageQuotaRecord
from storage.repository import OrphanGCResult, release_expired_pending_uploads
from storage.scanner import MockClamAVScanner
from storage.service_v4 import StorageServiceV4
from storage.service_v41a import StorageServiceV41a
from storage.service_v41b import StorageServiceV41b

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_PATH = REPO_ROOT / "platform" / "cli.py"
VENV_PYTHON = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
ALLOWED_ORIGIN = "https://app.example.com"
STRONG_PW = "Correct-Horse-Battery-Staple-42!"


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 26, 21, 0, 0, tzinfo=UTC)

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


class _OtpSpy:
    def __init__(self) -> None:
        self.sent: list[dict[str, str]] = []

    async def send_otp(
        self,
        *,
        target: str,
        channel: str,
        purpose: str,
        code: str,
        challenge_id: str,
    ) -> None:
        self.sent.append(
            {
                "channel": channel,
                "target": target,
                "code": code,
                "purpose": purpose,
                "challenge_id": challenge_id,
            }
        )


class _FailToggleBackend(InMemoryRedisBackend):
    """In-memory Redis backend with an explicit outage toggle."""

    def __init__(self, *, clock: Any = None) -> None:
        if clock is None:
            super().__init__()
        else:
            super().__init__(clock=clock)
        self.down: bool = False

    def _guard(self) -> None:
        if self.down:
            raise RedisConnectionError("Simulated Redis outage")

    async def get(self, key: str) -> str | None:
        self._guard()
        return await super().get(key)

    async def set(
        self,
        key: str,
        value: str,
        *,
        ex: int | None = None,
        px: int | None = None,
        nx: bool = False,
    ) -> bool:
        self._guard()
        return await super().set(key, value, ex=ex, px=px, nx=nx)

    async def delete(self, *keys: str) -> int:
        self._guard()
        return await super().delete(*keys)

    async def otp_store(
        self,
        key: str,
        *,
        digest_hex: str,
        ttl_seconds: int,
        max_attempts: int,
    ) -> bool:
        self._guard()
        return await super().otp_store(
            key,
            digest_hex=digest_hex,
            ttl_seconds=ttl_seconds,
            max_attempts=max_attempts,
        )

    async def otp_consume(self, key: str, *, candidate_digest_hex: str) -> Any:
        self._guard()
        return await super().otp_consume(key, candidate_digest_hex=candidate_digest_hex)

    async def rate_limit_check(self, key: str, *, limit: int, window_seconds: int) -> Any:
        self._guard()
        return await super().rate_limit_check(key, limit=limit, window_seconds=window_seconds)

    async def ping(self) -> bool:
        self._guard()
        return await super().ping()


@dataclass
class _IsolatedApp:
    app_id: str
    app: FastAPI
    db: DatabaseManager
    clock: _FakeClock
    private_pem: bytes
    public_pem: bytes
    issuer: str
    kid: str
    namespace: KeyNamespace
    redis_cache_backend: _FailToggleBackend
    redis_control_backend: _FailToggleBackend
    redis_cache: RedisCacheClient
    redis_control: RedisControlClient
    storage_root: Path
    storage_adapter: LocalFilesystemAdapter
    encryption: _TestEncryption
    hasher: PasswordHasherService
    otp_spy: _OtpSpy
    identity: IdentityService
    billing: BillingService
    bridge: BridgeService
    knowledge: KnowledgeService
    hub: RealtimeHub
    realtime: RealtimeService
    ai: AIService


async def _build_isolated_app(
    tmp_path: Path,
    *,
    app_id: str,
    peer_app_id: str,
    shared_cache_backend: _FailToggleBackend | None = None,
    shared_control_backend: _FailToggleBackend | None = None,
    ai_unavailable: bool = False,
) -> _IsolatedApp:
    clock = _FakeClock()
    db_path = tmp_path / f"{app_id}.db"
    db = DatabaseManager(
        DatabaseConfig(
            url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
            sqlite_wal_mode=True,
            sqlite_busy_timeout_ms=10000,
        )
    )
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    private_pem, public_pem = generate_rsa_keypair_pem()
    issuer = f"https://auth.{app_id}.example.test"
    kid = f"{app_id}-k1"
    jwt_keys = JwtKeyManager(
        issuer=issuer,
        active_kid=kid,
        private_key_pem=private_pem,
        public_key_pem=public_pem,
        clock=clock,
    )
    cache_backend = shared_cache_backend or _FailToggleBackend(
        clock=lambda: clock.now().timestamp()
    )
    control_backend = shared_control_backend or _FailToggleBackend(
        clock=lambda: clock.now().timestamp()
    )
    namespace = KeyNamespace(env="prod", app_id=app_id, version="v4")
    redis_cache = RedisCacheClient(cache_backend, namespace)
    redis_control = RedisControlClient(
        control_backend,
        namespace,
        hmac_secret=f"{app_id}-control-hmac-secret-32bytes!".encode(),
    )
    idempotency = IdempotencyService(db.session_factory, clock=clock)
    audit = AuditService(db.session_factory, clock=clock)
    encryption = _TestEncryption()
    hasher = PasswordHasherService(time_cost=1, memory_cost=8192, parallelism=1)
    tokens = TokenManager(pepper=f"{app_id}-token-hmac-secret-32bytes!")
    csrf = CSRFProtector(secret=f"{app_id}-csrf-hmac-secret-32bytes!!".encode())
    otp_spy = _OtpSpy()

    identity = IdentityService(
        session_factory=db.session_factory,
        redis_control=redis_control,
        jwt_keys=jwt_keys,
        token_manager=tokens,
        csrf_protector=csrf,
        password_hasher=hasher,
        encryption=encryption,
        hmac_secret=f"{app_id}-otp-hmac-secret-32bytes!!",
        config=IdentityConfig(app_id=app_id, issuer=issuer),
        clock=clock,
        audit_service=audit,
        otp_delivery=otp_spy,
    )
    sms_adapter = MockSmsAdapter()
    email_adapter = MockEmailAdapter()
    notifications = NotificationService(
        session_factory=db.session_factory,
        idempotency=idempotency,
        recipients=SqlVerifiedRecipientAdapter(db.session_factory),
        sms_adapter=sms_adapter,
        email_adapter=email_adapter,
        config=NotificationsConfig(app_id=app_id, push_adapter_enabled=False),
        clock=clock,
    )
    jobs = JobsService(db.session_factory, redis_control=redis_control, clock=clock)
    ports = wire_wave3_ports(
        jobs_service=jobs,
        notification_service=notifications,
        otp_delivery=DirectOtpDeliveryAdapter(
            sms_adapter=sms_adapter, email_adapter=email_adapter
        ),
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
    storage_root = tmp_path / f"storage_{app_id}"
    storage_adapter = LocalFilesystemAdapter(
        storage_root,
        signing_secret=f"{app_id}-storage-signing-secret-32bytes!".encode(),
        clock=clock,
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
        share_token_secret=f"{app_id}-share-secret-for-tests-32bytes!".encode(),
        clock=clock,
    )
    owners: dict[str, set[str]] = {}

    async def _own_check(_topic: str, resource_id: str, principal: Principal) -> bool:
        return principal.user_id in owners.get(resource_id, set())

    hub = RealtimeHub(
        redis_control=redis_control,
        session_factory=db.session_factory,
        clock=clock,
        default_ownership_checker=_own_check,
    )
    realtime = RealtimeService(
        redis_control=redis_control,
        hub=hub,
        ws_allowed_origins=(ALLOWED_ORIGIN,),
        clock=clock,
    )
    billing = BillingService(
        session_factory=db.session_factory,
        idempotency=idempotency,
        providers=(MockZarinPalAdapter(), MockZibalAdapter(), MockNextPayAdapter()),
        redis_control=redis_control,
        encryption=encryption,
        audit_service=audit,
        clock=clock,
    )

    deployments = {
        app_id: TrustedDeployment(
            deployment_id=app_id,
            base_url=f"https://{app_id}.example.test",
            audience=f"{app_id}-service",
            issuer=issuer,
            owner=app_id,
            environment="test",
            allowed_scopes=frozenset(
                {"get_bridge_tools", "post_bridge_invoke", "records.read"}
            ),
        ),
        peer_app_id: TrustedDeployment(
            deployment_id=peer_app_id,
            base_url=f"https://{peer_app_id}.example.test",
            audience=f"{peer_app_id}-service",
            issuer=issuer,
            owner=peer_app_id,
            environment="test",
            allowed_scopes=frozenset(
                {"get_bridge_tools", "post_bridge_invoke", "records.read"}
            ),
        ),
    }

    async def _allow_tool(_ctx: Any) -> bool:
        return True

    async def _echo_tool(_ctx: Any) -> dict[str, Any]:
        return {"owner": app_id, "ok": True}

    bridge = BridgeService(
        session_factory=db.session_factory,
        idempotency=idempotency,
        config=BridgeConfig(
            enabled=True,
            deployment_id=app_id,
            service_audience=f"{app_id}-service",
            trusted_issuers=frozenset({issuer}),
            deployments=deployments,
            allowed_outbound_hosts=frozenset(
                {f"{app_id}.example.test", f"{peer_app_id}.example.test"}
            ),
            enabled_modules=frozenset({"records"}),
        ),
        tools=(
            BridgeToolDefinition(
                name="records.read",
                scope="records.read",
                description="Read record",
                module_id="records",
                input_schema={
                    "type": "object",
                    "properties": {"id": {"type": "string"}},
                    "required": ["id"],
                    "additionalProperties": False,
                },
                handler=_echo_tool,
                policy_check=_allow_tool,
                ownership_check=_allow_tool,
                sanitized_output_keys=frozenset({"owner", "ok"}),
            ),
        ),
        redis_control=redis_control,
        encryption=encryption,
        audit_service=audit,
        clock=clock,
    )
    ai = AIService(
        db.session_factory,
        config=AIConfig(
            enabled=True,
            external_data=False,
            default_daily_token_limit=5000,
            default_monthly_cost_limit_usd=Decimal("10.000000"),
        ),
        providers=(
            MockAIProvider(provider_id="local", tier="local", mark_unavailable=ai_unavailable),
        ),
        idempotency=idempotency,
        audit=audit,
        clock=clock,
    )
    knowledge = KnowledgeService(
        db.session_factory,
        storage_adapter=storage_adapter,
        idempotency=idempotency,
        cache=redis_cache,
        config=KnowledgeConfig(min_relevance_score=0.05),
        clock=clock,
    )
    settings = Settings(
        app_id=app_id,
        environment="test",
        auth_mode="required",
        enabled_modules=FULL_PLATFORM_MODULE_IDS,
        channels=("web",),
        providers=("zarinpal", "zibal", "nextpay"),
        allowed_hosts=("testserver", "localhost", "127.0.0.1"),
        web_origins=(ALLOWED_ORIGIN,),
        admin_origins=(ALLOWED_ORIGIN,),
        ws_allowed_origins=(ALLOWED_ORIGIN,),
        jwt_private_key=SecretStr(private_pem.decode("utf-8")),
        jwt_public_key=SecretStr(public_pem.decode("utf-8")),
        session_secret=SecretStr(f"{app_id}-session-secret-for-tests-32bytes!"),
        sms_api_key=SecretStr(f"{app_id}-sms-key-123456"),
        smtp_password=SecretStr(f"{app_id}-smtp-pass-123456"),
        payment_merchant_secret=SecretStr(f"{app_id}-billing-secret-123456"),
        extra_secrets={
            "storage_signing_secret": SecretStr(f"{app_id}-storage-signing-secret-32bytes!")
        },
    )
    registry = build_full_platform_registry(
        enabled_modules=FULL_PLATFORM_MODULE_IDS,
        identity_service=identity,
        admin_service=admin,
        monitoring_service=monitoring,
        notification_service=notifications,
        storage_service_v4=storage_v4,
        storage_service_v41a=storage_v41a,
        storage_service_v41b=storage_v41b,
        realtime_service=realtime,
        billing_service=billing,
        bridge_service=bridge,
        ai_service=ai,
        knowledge_service=knowledge,
        resolver=identity,
    )
    app = create_app(
        settings=settings,
        registry=registry,
        audit_service=audit,
        redis_control=redis_control,
    )
    app.state.access_resolver = identity
    app.state.ws_owners = owners

    return _IsolatedApp(
        app_id=app_id,
        app=app,
        db=db,
        clock=clock,
        private_pem=private_pem,
        public_pem=public_pem,
        issuer=issuer,
        kid=kid,
        namespace=namespace,
        redis_cache_backend=cache_backend,
        redis_control_backend=control_backend,
        redis_cache=redis_cache,
        redis_control=redis_control,
        storage_root=storage_root,
        storage_adapter=storage_adapter,
        encryption=encryption,
        hasher=hasher,
        otp_spy=otp_spy,
        identity=identity,
        billing=billing,
        bridge=bridge,
        knowledge=knowledge,
        hub=hub,
        realtime=realtime,
        ai=ai,
    )


async def _seed_account(
    inst: _IsolatedApp,
    *,
    user_id: str,
    email: str,
    mobile: str | None = None,
    password: str = STRONG_PW,
    admin: bool = False,
    permissions: list[str] | None = None,
) -> tuple[str, str | None]:
    now = inst.clock.now()
    mfa_secret: str | None = None
    async with inst.db.session_factory() as session:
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
        session.add(
            CredentialRecord(
                user_id=user_id,
                password_hash=inst.hasher.hash_password(password),
                created_at=now,
                updated_at=now,
            )
        )
        if permissions:
            role_id = f"role-{user_id}"
            session.add(
                RoleRecord(
                    id=role_id,
                    name=f"Role-{user_id}",
                    description="Isolation test role",
                    permissions_json=permissions,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.flush()
            session.add(UserRoleRecord(id=uuid.uuid4().hex, user_id=user_id, role_id=role_id))
        if admin:
            mfa_secret = pyotp.random_base32(length=32)
            session.add(
                AdminMfaRecord(
                    user_id=user_id,
                    totp_secret_encrypted_ref=inst.encryption.encrypt(
                        mfa_secret.encode("utf-8"), context=f"admin_mfa:{user_id}"
                    ),
                    enabled=True,
                    created_at=now,
                    updated_at=now,
                )
            )
        await session.commit()
    return user_id, mfa_secret


async def _mint_session_tokens(
    inst: _IsolatedApp,
    *,
    user_id: str,
    admin: bool = False,
) -> tuple[str, str]:
    async with inst.db.session_factory() as session:
        _sess, access_token, refresh_token, _ttl = await inst.identity._create_session_and_refresh(
            session,
            user_id=user_id,
            audience=f"{inst.app_id}-admin" if admin else inst.app_id,
            device_label="isolation-test",
            admin=admin,
        )
        await session.commit()
    return access_token, refresh_token


def _mint_service_jwt(
    inst: _IsolatedApp,
    *,
    audience: str | None = None,
    scopes: list[str],
    sub: str | None = None,
) -> str:
    now_ts = int(inst.clock.now().timestamp())
    return jwt.encode(
        {
            "sub": sub or f"{inst.app_id}-svc",
            "sid": f"svc-{uuid.uuid4().hex[:8]}",
            "jti": uuid.uuid4().hex,
            "iss": inst.issuer,
            "aud": audience or f"{inst.app_id}-service",
            "iat": now_ts,
            "nbf": now_ts,
            "exp": now_ts + 300,
            "typ": "service",
            "scopes": scopes,
        },
        inst.private_pem,
        algorithm=JWT_ALGORITHM,
        headers={"kid": inst.kid, "typ": "JWT"},
    )


async def test_dual_app_isolation_jwt_cookie_file_redis_bridge_rag(tmp_path: Path) -> None:
    shared_cache = _FailToggleBackend()
    shared_control = _FailToggleBackend()
    app_a = await _build_isolated_app(
        tmp_path,
        app_id="app_a",
        peer_app_id="app_b",
        shared_cache_backend=shared_cache,
        shared_control_backend=shared_control,
    )
    app_b = await _build_isolated_app(
        tmp_path,
        app_id="app_b",
        peer_app_id="app_a",
        shared_cache_backend=shared_cache,
        shared_control_backend=shared_control,
    )
    try:
        admin_perms = [
            "get_admin_connections",
            "post_admin_connections",
            "post_admin_connections_id_accept",
            "delete_admin_connections_id",
        ]
        await _seed_account(app_a, user_id="u-a", email="a@example.com")
        await _seed_account(app_b, user_id="u-b", email="b@example.com")
        _, mfa_a = await _seed_account(
            app_a, user_id="adm-a", email="adm-a@example.com", admin=True, permissions=admin_perms
        )
        _, mfa_b = await _seed_account(
            app_b, user_id="adm-b", email="adm-b@example.com", admin=True, permissions=admin_perms
        )
        assert mfa_a and mfa_b

        tok_ua, _rt_ua = await _mint_session_tokens(app_a, user_id="u-a")
        tok_ub, _rt_ub = await _mint_session_tokens(app_b, user_id="u-b")
        tok_aa, rt_aa = await _mint_session_tokens(app_a, user_id="adm-a", admin=True)
        tok_ab, _rt_ab = await _mint_session_tokens(app_b, user_id="adm-b", admin=True)

        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_a.app), base_url="http://testserver"
            ) as ca,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_b.app), base_url="http://testserver"
            ) as cb,
        ):
            # 1) Cross-app user JWT & admin JWT / admin refresh cookie isolation.
            assert (
                await ca.get("/api/v1/me", headers={"Authorization": f"Bearer {tok_ua}"})
            ).status_code == 200
            assert (
                await cb.get("/api/v1/me", headers={"Authorization": f"Bearer {tok_ua}"})
            ).status_code == 401
            assert (
                await ca.get("/api/v1/me", headers={"Authorization": f"Bearer {tok_ub}"})
            ).status_code == 401
            assert (
                await ca.get("/api/v1/admin/me", headers={"Authorization": f"Bearer {tok_aa}"})
            ).status_code == 200
            assert (
                await cb.get("/api/v1/admin/me", headers={"Authorization": f"Bearer {tok_aa}"})
            ).status_code == 401
            assert (
                await ca.get("/api/v1/admin/me", headers={"Authorization": f"Bearer {tok_ua}"})
            ).status_code == 401
            csrf_b = await cb.get(
                "/api/v1/admin/auth/csrf", cookies={"__Host-admin-rt": rt_aa}
            )
            assert csrf_b.status_code == 401
            csrf_a = await ca.get(
                "/api/v1/admin/auth/csrf", cookies={"__Host-admin-rt": rt_aa}
            )
            assert csrf_a.status_code == 200
            cross_refresh = await cb.post(
                "/api/v1/admin/auth/refresh",
                headers={"X-CSRF-Token": csrf_a.json()["csrf_token"]},
                cookies={"__Host-admin-rt": rt_aa},
            )
            assert cross_refresh.status_code == 401

            # 2) Cross-app file ID & storage root isolation.
            payload = (
                "گزارش محرمانه سامانه الف درباره کلید اختصاصی آزمایش ایزولاسیون."
            ).encode()
            up_init = await ca.post(
                "/api/v1/files/upload-url",
                headers={"Authorization": f"Bearer {tok_ua}", "Idempotency-Key": "iso-up-1"},
                json={"filename": "secret.txt", "content_type": "text/plain", "size": len(payload)},
            )
            assert up_init.status_code == 200, up_init.text
            file_id = up_init.json()["id"]
            async with app_a.db.session_factory() as session:
                f_row = await session.get(FileRecord, file_id)
                assert f_row is not None
                obj_key = f_row.object_key
            await app_a.storage_adapter.put_bytes(obj_key, payload)
            confirm = await ca.post(
                f"/api/v1/files/{file_id}/confirm",
                headers={"Authorization": f"Bearer {tok_ua}", "Idempotency-Key": "iso-cf-1"},
            )
            assert confirm.status_code == 200, confirm.text
            assert (
                await ca.get(
                    f"/api/v1/files/{file_id}", headers={"Authorization": f"Bearer {tok_ua}"}
                )
            ).status_code == 200
            assert (
                await cb.get(
                    f"/api/v1/files/{file_id}", headers={"Authorization": f"Bearer {tok_ub}"}
                )
            ).status_code == 404
            assert app_a.storage_root != app_b.storage_root
            assert not (app_b.storage_root / obj_key).exists()

            # 3) Cross-app Redis cache & control key namespace isolation on shared backend.
            await app_a.redis_cache.set("shared-key", "secret-from-a")
            assert await app_b.redis_cache.get("shared-key") is None
            await app_a.redis_control.store_otp_challenge("login:u1", "654321")
            otp_b = await app_b.redis_control.verify_otp_challenge("login:u1", "654321")
            assert otp_b.ok is False
            await app_a.redis_control.check_rate_limit("iso-rl", limit=1, window_seconds=60)
            assert (
                await app_a.redis_control.check_rate_limit("iso-rl", limit=1, window_seconds=60)
            ).allowed is False
            assert (
                await app_b.redis_control.check_rate_limit("iso-rl", limit=1, window_seconds=60)
            ).allowed is True
            assert any(k.startswith("prod:app_a:v4:") for k in shared_cache._strings)
            assert any(k.startswith("prod:app_a:v4:") for k in shared_control._otps)

            # 4) Cross-app bridge grant isolation (unapproved & wrong-target/key rejected).
            expires = (app_a.clock.now() + timedelta(hours=1)).isoformat()
            grant_resp = await ca.post(
                "/api/v1/admin/connections",
                headers={"Authorization": f"Bearer {tok_aa}", "Idempotency-Key": "iso-gr-1"},
                json={
                    "target": "app_b",
                    "scopes": ["get_bridge_tools", "post_bridge_invoke", "records.read"],
                    "expires_at": expires,
                },
            )
            assert grant_resp.status_code == 200, grant_resp.text
            grant_id = grant_resp.json()["id"]
            svc_a = _mint_service_jwt(
                app_a,
                scopes=["get_bridge_tools", "post_bridge_invoke", "records.read"],
            )
            unapproved = await ca.post(
                "/api/v1/bridge/invoke",
                headers={"Authorization": f"Bearer {svc_a}", "Idempotency-Key": "iso-inv-1"},
                json={
                    "grant_id": grant_id,
                    "tool": "records.read",
                    "arguments_json": '{"id":"r1"}',
                },
            )
            assert unapproved.status_code == 403
            wrong_accept = await cb.post(
                f"/api/v1/admin/connections/{grant_id}/accept",
                headers={"Authorization": f"Bearer {tok_ab}", "Idempotency-Key": "iso-acc-b"},
                json={"code": pyotp.TOTP(mfa_b).at(int(app_b.clock.now().timestamp()))},
            )
            assert wrong_accept.status_code in (403, 404)
            wrong_target_tok = _mint_service_jwt(
                app_b,
                audience="app_a-service",
                scopes=["get_bridge_tools", "post_bridge_invoke", "records.read"],
            )
            wrong_target = await ca.post(
                "/api/v1/bridge/invoke",
                headers={
                    "Authorization": f"Bearer {wrong_target_tok}",
                    "Idempotency-Key": "iso-inv-2",
                },
                json={
                    "grant_id": grant_id,
                    "tool": "records.read",
                    "arguments_json": '{"id":"r1"}',
                },
            )
            assert wrong_target.status_code == 401

            # 5) Cross-app RAG vector/search isolation & cross-app file ingestion blocked.
            ing_a = await ca.post(
                "/api/v1/knowledge/documents",
                headers={"Authorization": f"Bearer {tok_ua}", "Idempotency-Key": "iso-rag-1"},
                json={"file_id": file_id},
            )
            assert ing_a.status_code == 200, ing_a.text
            ing_b_cross = await cb.post(
                "/api/v1/knowledge/documents",
                headers={"Authorization": f"Bearer {tok_ub}", "Idempotency-Key": "iso-rag-cross"},
                json={"file_id": file_id},
            )
            assert ing_b_cross.status_code in (403, 404)
            search_a = await ca.post(
                "/api/v1/knowledge/search",
                headers={"Authorization": f"Bearer {tok_ua}", "Idempotency-Key": "iso-s-a"},
                json={"query": "گزارش محرمانه سامانه الف", "limit": 5},
            )
            assert search_a.status_code == 200 and len(search_a.json()["excerpts"]) >= 1
            search_b = await cb.post(
                "/api/v1/knowledge/search",
                headers={"Authorization": f"Bearer {tok_ub}", "Idempotency-Key": "iso-s-b"},
                json={"query": "گزارش محرمانه سامانه الف", "limit": 5},
            )
            assert search_b.status_code == 200
            assert search_b.json()["document_ids"] == []
            assert search_b.json()["excerpts"] == [INSUFFICIENT_EVIDENCE_TEXT]
    finally:
        await app_a.db.dispose()
        await app_b.db.dispose()


async def test_otp_verify_and_refresh_reuse_concurrency_races(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    inst = await _build_isolated_app(tmp_path, app_id="app_race", peer_app_id="app_peer")
    try:
        await _seed_account(
            inst, user_id="u-race", email="race@example.com", mobile="+989123456789"
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=inst.app), base_url="http://testserver"
        ) as c:
            # OTP verify race: 20 parallel attempts with Persian digits -> strictly 1 success.
            req = await c.post(
                "/api/v1/auth/otp/request",
                json={"target": "۰۹۱۲۳۴۵۶۷۸۹", "channel": "sms", "purpose": "login"},
            )
            assert req.status_code == 202, req.text
            cid = req.json()["challenge_id"]
            raw_otp = inst.otp_spy.sent[-1]["code"]
            persian_otp = raw_otp.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
            otp_resps = await asyncio.gather(
                *(
                    c.post(
                        "/api/v1/auth/otp/verify",
                        json={"challenge_id": cid, "code": persian_otp},
                    )
                    for _ in range(20)
                )
            )
            assert sum(1 for r in otp_resps if r.status_code == 200) == 1
            assert all(r.status_code in (200, 401) for r in otp_resps)
            assert raw_otp not in caplog.text
            async with inst.db.session_factory() as session:
                metas = list((await session.scalars(select(OtpAuditMetaRecord))).all())
                assert all(raw_otp not in m.target_digest for m in metas)

            # Refresh reuse race: 10 parallel calls with R1 -> 1x 200, 9x 401 REFRESH_REUSED,
            # family revocation committed before returning 401.
            login = await c.post(
                "/api/v1/auth/login",
                json={"identifier": "race@example.com", "password": STRONG_PW},
            )
            assert login.status_code == 200
            r1 = login.cookies["__Host-rt"]
            csrf_tok = (
                await c.get("/api/v1/auth/csrf", cookies={"__Host-rt": r1})
            ).json()["csrf_token"]
            ref_resps = await asyncio.gather(
                *(
                    c.post(
                        "/api/v1/auth/refresh",
                        headers={"X-CSRF-Token": csrf_tok},
                        cookies={"__Host-rt": r1},
                    )
                    for _ in range(10)
                )
            )
            winners = [r for r in ref_resps if r.status_code == 200]
            reused = [r for r in ref_resps if r.status_code == 401]
            assert len(winners) == 1 and len(reused) == 9
            assert all(r.json()["code"] == "REFRESH_REUSED" for r in reused)
            async with inst.db.session_factory() as session:
                all_sessions = list(
                    (
                        await session.scalars(
                            select(SessionRecord).where(SessionRecord.user_id == "u-race")
                        )
                    ).all()
                )
                winner_tok_hash = inst.identity._tokens.digest_refresh_token(
                    winners[0].cookies["__Host-rt"]
                )
                ref_row = await session.scalar(
                    select(RefreshTokenRecord).where(
                        RefreshTokenRecord.digest == winner_tok_hash
                    )
                )
                assert ref_row is not None and ref_row.revoked_at is not None
                matched_sess = [s for s in all_sessions if s.sid == ref_row.session_id]
                assert matched_sess and matched_sess[0].revoked_at is not None
            r2 = winners[0].cookies["__Host-rt"]
            after_r2 = await c.post(
                "/api/v1/auth/refresh",
                headers={"X-CSRF-Token": csrf_tok},
                cookies={"__Host-rt": r2},
            )
            assert after_r2.status_code == 401
    finally:
        await inst.db.dispose()


async def test_payment_callback_vs_reconcile_and_storage_multipart_gc_races(
    tmp_path: Path,
) -> None:
    inst = await _build_isolated_app(tmp_path, app_id="app_pay", peer_app_id="app_peer")
    try:
        await _seed_account(inst, user_id="u-pay", email="pay@example.com")
        await _seed_account(
            inst,
            user_id="adm-fin",
            email="fin@example.com",
            admin=True,
            permissions=["post_admin_payments_id_reconcile", "get_admin_payments"],
        )
        tok_u, _ = await _mint_session_tokens(inst, user_id="u-pay")
        tok_fin, _ = await _mint_session_tokens(inst, user_id="adm-fin", admin=True)
        svc_tok = _mint_service_jwt(inst, scopes=["post_internal_intents"])

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=inst.app), base_url="http://testserver"
        ) as c:
            # Payment callback vs reconcile race -> exactly 1 payment.paid outbox row.
            intent = (
                await c.post(
                    "/api/v1/internal/intents",
                    headers={"Authorization": f"Bearer {svc_tok}", "Idempotency-Key": "pay-i1"},
                    json={"subject": "u-pay", "reference": "race-ref-1", "amount": 100000},
                )
            ).json()
            pay = (
                await c.post(
                    f"/api/v1/intents/{intent['id']}/payments",
                    headers={"Authorization": f"Bearer {tok_u}", "Idempotency-Key": "pay-p1"},
                    json={"provider": "zarinpal"},
                )
            ).json()
            authority = pay["redirect_url"].rsplit("/", 1)[-1]
            cb_resp, rec_resp = await asyncio.gather(
                c.get(
                    "/api/v1/payments/callback/zarinpal",
                    params={"Authority": authority, "Status": "OK"},
                    follow_redirects=False,
                ),
                c.post(
                    f"/api/v1/admin/payments/{pay['id']}/reconcile",
                    headers={
                        "Authorization": f"Bearer {tok_fin}",
                        "Idempotency-Key": "pay-rec-1",
                    },
                ),
            )
            assert cb_resp.status_code == 303
            assert "Authority=" not in cb_resp.headers["location"]
            assert rec_resp.status_code == 200 and rec_resp.json()["status"] == "paid"
            async with inst.db.session_factory() as session:
                attempt = await session.get(PaymentAttemptRecord, pay["id"])
                assert attempt is not None and attempt.status == "paid"
                paid_events = list(
                    (
                        await session.scalars(
                            select(OutboxEvent).where(OutboxEvent.resource_id == pay["id"])
                        )
                    ).all()
                )
                assert len(paid_events) == 1 and paid_events[0].topic == "payment.paid"

            # Storage multipart complete vs abort vs Orphan GC race -> zero negative/double-free.
            body = b"M" * 1024
            init = await c.post(
                "/api/v1/files/multipart/initiate",
                headers={"Authorization": f"Bearer {tok_u}", "Idempotency-Key": "mp-iso-1"},
                json={
                    "filename": "race.txt",
                    "content_type": "text/plain",
                    "size_bytes": len(body),
                    "part_size_bytes": len(body),
                },
            )
            assert init.status_code == 201, init.text
            fid = init.json()["file_id"]
            part = await inst.storage_adapter.write_part(
                upload_id=init.json()["upload_id"], part_number=1, data=body
            )
            inst.clock.advance(3600)
            res = await asyncio.gather(
                c.post(
                    f"/api/v1/files/{fid}/multipart/complete",
                    headers={"Authorization": f"Bearer {tok_u}", "Idempotency-Key": "mp-c"},
                    json={"parts": [{"part_number": 1, "etag": part.etag}]},
                ),
                c.delete(
                    f"/api/v1/files/{fid}/multipart",
                    headers={"Authorization": f"Bearer {tok_u}", "Idempotency-Key": "mp-a"},
                ),
                release_expired_pending_uploads(
                    inst.db.session_factory,
                    adapter=inst.storage_adapter,
                    clock=inst.clock,
                ),
            )
            complete_r, abort_r, gc_r = res
            assert isinstance(complete_r, httpx.Response) and isinstance(abort_r, httpx.Response)
            assert isinstance(gc_r, OrphanGCResult)
            assert complete_r.status_code < 500 and abort_r.status_code < 500
            async with inst.db.session_factory() as session:
                quota = await session.get(StorageQuotaRecord, ("user", "u-pay"))
                assert quota is not None and quota.reserved_bytes == 0
                if complete_r.status_code == 200:
                    assert abort_r.status_code != 200 and gc_r.bytes_released == 0
                    assert quota.used_bytes == len(body)
                else:
                    assert quota.used_bytes == 0
                    assert int(abort_r.status_code == 200) + int(gc_r.bytes_released > 0) == 1
    finally:
        await inst.db.dispose()


async def test_redis_outage_ws_gap_4408_ai_503_and_restore_check_dry_run(
    tmp_path: Path,
) -> None:
    inst = await _build_isolated_app(
        tmp_path, app_id="app_chaos", peer_app_id="app_peer", ai_unavailable=True
    )
    try:
        await _seed_account(inst, user_id="u-chaos", email="chaos@example.com")
        tok_u, _ = await _mint_session_tokens(inst, user_id="u-chaos")
        inst.app.state.ws_owners["doc-chaos"] = {"u-chaos"}

        # 1) WS reconnect & stale replay gap -> sync_required + 4408.
        with TestClient(inst.app) as ws_client:
            assert ws_client.portal is not None
            e1 = ws_client.portal.call(
                lambda: inst.hub.publish_event(
                    topic="file.status", resource_id="doc-chaos", data={"n": 1}, event_id="c-e1"
                )
            )
            ws_client.portal.call(
                lambda: inst.hub.publish_event(
                    topic="file.status", resource_id="doc-chaos", data={"n": 2}, event_id="c-e2"
                )
            )
            inst.clock.advance(901)
            ws_client.portal.call(
                lambda: inst.hub.publish_event(
                    topic="file.status", resource_id="doc-chaos", data={"n": 3}, event_id="c-e3"
                )
            )
            t_resp = ws_client.post(
                "/api/v1/realtime/tickets", headers={"Authorization": f"Bearer {tok_u}"}
            )
            assert t_resp.status_code == 201
            with ws_client.websocket_connect(
                "/api/v1/realtime/ws", headers={"origin": ALLOWED_ORIGIN}
            ) as ws:
                ws.send_json({"op": "auth", "ticket": t_resp.json()["ticket"]})
                assert ws.receive_json()["op"] == "ready"
                ws.send_json(
                    {
                        "op": "subscribe",
                        "topic": "file.status",
                        "resource_id": "doc-chaos",
                        "last_seq": e1.seq,
                    }
                )
                sync = ws.receive_json()
                assert sync["op"] == "sync_required" and sync["reason"] == "replay_gap"
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    ws.receive_text()
                assert exc_info.value.code == WS_CLOSE_SLOW_CLIENT

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=inst.app), base_url="http://testserver"
        ) as c:
            # 2) AI 503 AI_UNAVAILABLE leaves core /health/live 200.
            ai_resp = await c.post(
                "/api/v1/ai/runs",
                headers={"Authorization": f"Bearer {tok_u}", "Idempotency-Key": "ai-chaos-1"},
                json={"task": "summarize", "message": "hello", "resource_ids": []},
            )
            assert ai_resp.status_code == 503 and ai_resp.json()["code"] == "AI_UNAVAILABLE"
            assert (await c.get("/api/v1/health/live")).status_code == 200
            assert (await c.get("/api/v1/config")).status_code == 200

            # 3) Redis Cache outage degrades gracefully while Redis Control fails closed 503.
            inst.redis_cache_backend.down = True
            async def _fallback_load() -> str:
                return "db"

            loaded = await inst.redis_cache.get_or_load("k-fallback", _fallback_load)
            assert loaded == "db"
            assert (await cache_health(inst.redis_cache)).required is False
            inst.redis_cache_backend.down = False

            inst.redis_control_backend.down = True
            assert (await control_health(inst.redis_control)).ok is False
            with pytest.raises(ServiceUnavailableError):
                await inst.redis_control.check_rate_limit("k-rl", limit=5, window_seconds=60)
            otp_down = await c.post(
                "/api/v1/auth/otp/request",
                json={"target": "09120001122", "channel": "sms", "purpose": "login"},
            )
            assert otp_down.status_code == 503
            ws_down = await c.post(
                "/api/v1/realtime/tickets",
                headers={"Authorization": f"Bearer {tok_u}"},
            )
            assert ws_down.status_code == 503
            inst.redis_control_backend.down = False
    finally:
        await inst.db.dispose()

    # 4) Non-destructive cli.py restore-check --dry-run refuses live DB overwrite.
    py_exe = str(VENV_PYTHON if VENV_PYTHON.is_file() else Path(sys.executable))
    backup_dir = tmp_path / "backups"
    bak_proc = subprocess.run(
        [py_exe, str(CLI_PATH), "backup", "--stanza", "core-test", "--out", str(backup_dir)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert bak_proc.returncode == 0, bak_proc.stderr
    dry_proc = subprocess.run(
        [py_exe, str(CLI_PATH), "restore-check", "--backup-dir", str(backup_dir)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert dry_proc.returncode == 0, dry_proc.stderr
    dry_json = json.loads(dry_proc.stdout)
    assert dry_json["ok"] is True and dry_json["dry_run"] is True
    assert dry_json["verified_files"] >= 1

    fake_pgdata = tmp_path / "live_pgdata"
    (fake_pgdata / "pg_wal").mkdir(parents=True)
    (fake_pgdata / "PG_VERSION").write_text("16\n", encoding="utf-8")
    refused = subprocess.run(
        [
            py_exe,
            str(CLI_PATH),
            "restore-check",
            "--backup-dir",
            str(backup_dir),
            "--target",
            str(fake_pgdata),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert refused.returncode == 1
    assert "live PostgreSQL" in refused.stderr
    assert (fake_pgdata / "PG_VERSION").read_text(encoding="utf-8") == "16\n"
