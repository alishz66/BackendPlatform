"""Local development & interactive testing ASGI factory (all 12 modules, mock adapters).

STRICTLY FOR LOCAL DEVELOPMENT/TESTING: refuses to boot when ENVIRONMENT or APP_ENV is
``staging`` or ``production``. Leaves production ``core.main:create_app`` untouched.
"""

from __future__ import annotations

import base64
import os
import secrets
from decimal import Decimal
from pathlib import Path
from typing import Any

import jwt
from fastapi import FastAPI
from pydantic import SecretStr

import administration.models  # noqa: F401 - register app_settings
import ai.models  # noqa: F401 - register ai tables
import approvals.models  # noqa: F401 - register ai_proposals
import audit.models  # noqa: F401 - register audit_log
import billing.models  # noqa: F401 - register billing tables
import bridge.models  # noqa: F401 - register bridge_grants
import database.models  # noqa: F401 - register core tables
import events.models  # noqa: F401 - register jobs tables
import identity.models  # noqa: F401 - register identity tables
import knowledge.models  # noqa: F401 - register knowledge tables
import notifications.models  # noqa: F401 - register notifications tables
import storage.models  # noqa: F401 - register storage tables
from administration.service import AdminService
from ai.providers import MockAIProvider
from ai.service import AIConfig, AIService
from audit.service import AuditService
from billing.service import BillingService
from bridge.config import BridgeConfig
from bridge.service import BridgeService
from cache.backends import InMemoryRedisBackend
from cache.clients import RedisCacheClient, RedisControlClient
from cache.namespace import KeyNamespace
from configuration.settings import Settings
from core.dev_ui import mount_dev_ui_and_helpers
from core.main import create_app
from database.flag_store import AsyncFeatureFlagRepository
from database.idempotency import IdempotencyService
from identity.config import IdentityConfig
from identity.service import IdentityService
from jobs.service import JobsService
from knowledge.service import KnowledgeConfig, KnowledgeService
from mcp.auth import McpAuthGuard, McpPrincipal, parse_scopes
from mcp.catalog import DEFAULT_MCP_CATALOG_PATH, load_tool_catalog
from mcp.server import McpService, McpSettings
from monitoring.service import MonitoringService
from notifications.schemas import NotificationsConfig
from notifications.service import (
    DirectOtpDeliveryAdapter,
    NotificationService,
    SqlVerifiedRecipientAdapter,
)
from platform_core.clock import SystemClock
from platform_core.errors import StartupError, UnauthorizedError
from platform_core.ports import HealthCheckResult
from platform_db.base import Base
from platform_db.engine import DatabaseConfig, DatabaseManager
from platform_identity.jwt_keys import (
    ALLOWED_JWT_CLAIMS,
    JWT_ALGORITHM,
    InvalidTokenError,
    JwtKeyManager,
    _inspect_and_validate_header,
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
from realtime.hub import RealtimeHub
from realtime.service import RealtimeService
from registry.bootstrap import (
    FULL_PLATFORM_MODULE_IDS,
    build_full_platform_registry,
    build_wired_mcp_dispatcher,
    wire_wave3_ports,
)
from registry.manifest import LifecycleHooks
from security.csrf import CSRFProtector
from storage.scanner import MockClamAVScanner
from storage.service_v4 import StorageServiceV4
from storage.service_v41a import StorageServiceV41a
from storage.service_v41b import StorageServiceV41b

_REPO_ROOT = Path(__file__).resolve().parents[3]
_FORBIDDEN_ENVS: frozenset[str] = frozenset({"production", "staging"})


class _LocalDevEncryption:
    """Dev-only reversible context-prefixed adapter (never use in staging/production)."""

    def encrypt(self, plaintext: bytes, *, context: str = "") -> str:
        return f"{context}:{base64.urlsafe_b64encode(plaintext).decode('ascii')}"

    def decrypt(self, ciphertext: str, *, context: str = "") -> bytes:
        prefix, encoded = ciphertext.rsplit(":", 1)
        if prefix != context:
            raise ValueError("Encryption context mismatch.")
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
            detail="local-dev-mock" if self._ok else "down",
        )


class _JwtMcpTokenVerifier:
    """Verifies OAuth 2.1 Bearer JWTs (including scope/scopes) for /mcp locally."""

    _ALLOWED_CLAIMS: frozenset[str] = ALLOWED_JWT_CLAIMS | {"scope", "scopes"}

    def __init__(self, jwt_keys: JwtKeyManager) -> None:
        self._jwt_keys = jwt_keys

    async def verify_bearer_token(
        self,
        token: str,
        *,
        expected_audience: str,
    ) -> McpPrincipal:
        try:
            kid = _inspect_and_validate_header(token)
            entry = self._jwt_keys._keys.get(kid)
            if entry is None:
                raise InvalidTokenError("Unknown JWT signing key.", code="TOKEN_INVALID")
            claims: dict[str, Any] = jwt.decode(
                token,
                entry.public_key_pem,
                algorithms=[JWT_ALGORITHM],
                audience=expected_audience,
                issuer=self._jwt_keys.issuer,
                leeway=self._jwt_keys.clock_skew_seconds,
                options={
                    "require": ["sub", "sid", "jti", "iss", "aud", "iat", "nbf", "exp", "typ"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_nbf": True,
                    "verify_iat": False,
                    "verify_aud": True,
                    "verify_iss": True,
                },
            )
            if set(claims.keys()) - self._ALLOWED_CLAIMS:
                raise InvalidTokenError("Unexpected claims present in MCP JWT.")
        except (InvalidTokenError, jwt.PyJWTError) as exc:
            code = exc.code if isinstance(exc, InvalidTokenError) else "TOKEN_INVALID"
            raise UnauthorizedError(str(exc), code=code) from exc

        subject = str(claims.get("sub", ""))
        sid = claims.get("sid")
        raw_scopes = claims.get("scopes") or claims.get("scope")
        return McpPrincipal(
            subject=subject,
            scopes=parse_scopes(raw_scopes),
            audience=str(claims.get("aud", "")),
            is_admin=False,
            session_id=str(sid) if sid is not None else None,
        )


def _guard_non_production_env() -> None:
    raw_env = os.environ.get("ENVIRONMENT") or os.environ.get("APP_ENV") or "development"
    if raw_env.strip().lower() in _FORBIDDEN_ENVS:
        raise StartupError("create_local_dev_app is strictly for local development/testing.")


def create_local_dev_app(
    data_dir: Path | None = None,
    *,
    base_url: str = "http://127.0.0.1:8000",
) -> FastAPI:
    """Boot all 12 Backend Core Platform modules locally with SQLite & mock adapters."""
    _guard_non_production_env()

    active_base = base_url.rstrip("/")
    active_data_dir = (data_dir or (_REPO_ROOT / ".local_dev")).resolve()
    active_data_dir.mkdir(parents=True, exist_ok=True)
    storage_dir = active_data_dir / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)

    db_path = active_data_dir / "platform_dev.db"
    db = DatabaseManager(DatabaseConfig(url=f"sqlite+aiosqlite:///{db_path.as_posix()}"))

    async def _init_db() -> None:
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def _close_db() -> None:
        await db.dispose()

    clock = SystemClock()
    private_pem, public_pem = generate_rsa_keypair_pem()
    jwt_keys = JwtKeyManager(
        issuer=active_base,
        active_kid="dev-k1",
        private_key_pem=private_pem,
        public_key_pem=public_pem,
        clock=clock,
    )

    redis_backend = InMemoryRedisBackend(clock=lambda: clock.now().timestamp())
    ns = KeyNamespace(env="development", app_id="core", version="v4")
    redis_control = RedisControlClient(redis_backend, ns, hmac_secret=secrets.token_bytes(32))
    redis_cache = RedisCacheClient(redis_backend, ns)

    idempotency = IdempotencyService(db.session_factory, clock=clock)
    audit = AuditService(db.session_factory, clock=clock)
    encryption = _LocalDevEncryption()
    hasher = PasswordHasherService(time_cost=1, memory_cost=8192, parallelism=1)
    tokens = TokenManager(pepper=secrets.token_urlsafe(32))
    csrf = CSRFProtector(secret=secrets.token_bytes(32))
    storage_signing_secret = secrets.token_bytes(32)
    share_token_secret = secrets.token_bytes(32)

    identity = IdentityService(
        session_factory=db.session_factory,
        redis_control=redis_control,
        jwt_keys=jwt_keys,
        token_manager=tokens,
        csrf_protector=csrf,
        password_hasher=hasher,
        encryption=encryption,
        hmac_secret=secrets.token_urlsafe(32),
        config=IdentityConfig(app_id="core", issuer=active_base),
        clock=clock,
        audit_service=audit,
    )
    sms_adapter = MockSmsAdapter()
    email_adapter = MockEmailAdapter()
    otp_adapter = DirectOtpDeliveryAdapter(sms_adapter=sms_adapter, email_adapter=email_adapter)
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
    ports = wire_wave3_ports(
        jobs_service=jobs,
        notification_service=notifications,
        otp_delivery=otp_adapter,
        health_checks=(_StaticHealthCheck("local-dev-db", ok=True, required=True),),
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

    storage_adapter = LocalFilesystemAdapter(
        storage_dir,
        signing_secret=storage_signing_secret,
        upload_base_url=f"{active_base}/api/v1/files/local-upload",
        download_base_url=f"{active_base}/api/v1/files/local-download",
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
        share_token_secret=share_token_secret,
        clock=clock,
    )

    ws_origins = ("http://127.0.0.1:8000", "http://localhost:8000")
    hub = RealtimeHub(redis_control=redis_control, session_factory=db.session_factory, clock=clock)
    realtime = RealtimeService(
        redis_control=redis_control,
        hub=hub,
        ws_allowed_origins=ws_origins,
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
    bridge = BridgeService(
        session_factory=db.session_factory,
        idempotency=idempotency,
        config=BridgeConfig(enabled=True, deployment_id="core"),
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
            default_daily_token_limit=100_000,
            default_monthly_cost_limit_usd=Decimal("25.000000"),
        ),
        providers=(MockAIProvider(answer_template="Local mock response for '{task}'"),),
        idempotency=idempotency,
        audit=audit,
        clock=clock,
        auto_execute=True,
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
        app_id="core",
        environment="development",
        debug=True,
        docs_enabled=True,
        mock_mode=True,
        sandbox_mode=True,
        auth_mode="required",
        enabled_modules=FULL_PLATFORM_MODULE_IDS,
        channels=("web", "mobile", "admin"),
        providers=("zarinpal", "zibal", "nextpay"),
        allowed_hosts=("127.0.0.1", "localhost", "testserver"),
        web_origins=(
            "http://127.0.0.1:8000",
            "http://localhost:8000",
            "http://localhost:4200",
            "http://localhost:3000",
        ),
        admin_origins=("http://127.0.0.1:8000", "http://localhost:8000"),
        ws_allowed_origins=ws_origins,
        jwt_private_key=SecretStr(private_pem.decode("utf-8")),
        jwt_public_key=SecretStr(public_pem.decode("utf-8")),
        session_secret=SecretStr(secrets.token_urlsafe(32)),
        sms_api_key=SecretStr(secrets.token_urlsafe(24)),
        smtp_password=SecretStr(secrets.token_urlsafe(24)),
        payment_merchant_secret=SecretStr(secrets.token_urlsafe(24)),
        extra_secrets={
            "storage_signing_secret": SecretStr(
                base64.urlsafe_b64encode(storage_signing_secret).decode("ascii")
            )
        },
    )

    mcp_service = McpService(
        settings=McpSettings(
            mcp_enabled=True,
            mcp_audience="mcp",
            mcp_allowed_origins=ws_origins,
            mcp_tool_timeout_sec=5.0,
        ),
        catalog=load_tool_catalog(DEFAULT_MCP_CATALOG_PATH),
        dispatcher=build_wired_mcp_dispatcher(
            settings=settings,
            enabled_modules=FULL_PLATFORM_MODULE_IDS,
            billing_service=billing,
            ai_service=ai,
            monitoring_service=monitoring,
            knowledge_service=knowledge,
        ),
        auth_guard=McpAuthGuard(
            verifier=_JwtMcpTokenVerifier(jwt_keys),
            expected_audience="mcp",
            allowed_origins=ws_origins,
        ),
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
        mcp_service=mcp_service,
        ai_service=ai,
        knowledge_service=knowledge,
        resolver=identity,
        storage_lifecycle_hooks=LifecycleHooks(on_startup=(_init_db,), on_shutdown=(_close_db,)),
        storage_health_checks=ports.health_checks,
    )
    app = create_app(
        settings=settings,
        registry=registry,
        audit_service=audit,
        redis_control=redis_control,
    )
    app.state.access_resolver = identity
    mount_dev_ui_and_helpers(
        app,
        storage_adapter=storage_adapter,
        storage_signing_secret=storage_signing_secret,
        jwt_keys=jwt_keys,
        clock=clock,
        service_audience=identity.config.service_audience,
        mcp_audience="mcp",
    )
    return app


__all__ = ["create_local_dev_app"]
