"""End-to-end Wave 5 wiring, migration merge, 85-op parity, MCP & SC-02 lockout tests (T-5.5)."""

from __future__ import annotations

import base64
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import create_engine, inspect, select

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
from core.main import create_app
from database.flag_store import AsyncFeatureFlagRepository
from database.idempotency import IdempotencyService
from database.models import IdempotencyRecord, OutboxEvent
from events.models import DeadLetterJob
from identity.config import IdentityConfig
from identity.models import IdentityRecord, RoleRecord, UserRecord, UserRoleRecord
from identity.service import IdentityService
from jobs.service import JobsService
from knowledge.models import KnowledgeChunkRecord, KnowledgeDocumentRecord
from knowledge.normalize import INSUFFICIENT_EVIDENCE_TEXT
from knowledge.service import KnowledgeConfig, KnowledgeService
from mcp.auth import McpAuthGuard, McpPrincipal, parse_scopes
from mcp.catalog import (
    DEFAULT_MCP_CATALOG_PATH,
    READ_ONLY_TOOL_NAMES,
    load_tool_catalog,
    scope_for_tool,
)
from mcp.server import McpService, McpSettings
from monitoring.service import MonitoringService
from notifications.schemas import NotificationsConfig
from notifications.service import (
    DirectOtpDeliveryAdapter,
    NotificationService,
    SqlVerifiedRecipientAdapter,
)
from platform_access.policy import Principal, ServicePrincipal
from platform_core.errors import UnauthorizedError
from platform_core.ports import HealthCheckResult
from platform_db.base import Base
from platform_db.engine import DatabaseConfig, DatabaseManager
from platform_identity.jwt_keys import JwtKeyManager, generate_rsa_keypair_pem
from platform_identity.passwords import PasswordHasherService
from platform_identity.tokens import TokenManager
from platform_jobs.envelope import EventEnvelope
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
    build_wave5_registry,
    build_wired_mcp_dispatcher,
    wire_wave3_ports,
)
from security.csrf import CSRFProtector
from storage.models import FileRecord
from storage.scanner import MockClamAVScanner
from storage.service_v4 import StorageServiceV4
from storage.service_v41a import StorageServiceV41a
from storage.service_v41b import StorageServiceV41b

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
OPENAPI_PATH = REPO_ROOT / "docs" / "Backend_Core_OpenAPI.json"
ALLOWED_ORIGIN = "https://app.example.com"
MCP_ORIGIN = "https://assistant.example.com"

EXPECTED_RELEASE1_TABLES: frozenset[str] = frozenset(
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
        # billing (0008_billing)
        "payment_intents",
        "payment_attempts",
        "payment_events",
        "refunds",
        # bridge (0009_bridge)
        "bridge_grants",
        # ai + approvals (0009_ai)
        "ai_runs",
        "ai_budgets",
        "ai_proposals",
        # knowledge (0009_knowledge)
        "knowledge_documents",
        "knowledge_chunks",
    }
)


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


class _FakeMcpTokenVerifier:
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
            raise UnauthorizedError("Invalid MCP token.", code="UNAUTHORIZED")
        if principal.audience != expected_audience:
            raise UnauthorizedError("Wrong MCP audience.", code="MCP_INVALID_AUDIENCE")
        return principal


def _load_expected_openapi_operation_ids() -> set[str]:
    spec = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    ops: set[str] = set()
    for path_item in spec["paths"].values():
        for operation in path_item.values():
            if isinstance(operation, dict) and isinstance(operation.get("operationId"), str):
                ops.add(operation["operationId"])
    return ops


def _extract_live_openapi_operation_ids(app: FastAPI) -> set[str]:
    schema = app.openapi()
    ops: set[str] = set()
    for path_item in schema["paths"].values():
        for operation in path_item.values():
            if isinstance(operation, dict) and isinstance(operation.get("operationId"), str):
                ops.add(operation["operationId"])
    return ops


def _extract_app_route_paths(app: FastAPI) -> set[str]:
    paths: set[str] = set()

    def _walk(routes: Any, prefix: str = "") -> None:
        for route in routes:
            orig_router = getattr(route, "original_router", None)
            if orig_router is not None:
                ctx = getattr(route, "include_context", None)
                sub_prefix = f"{prefix}{getattr(ctx, 'prefix', '')}"
                _walk(getattr(orig_router, "routes", ()), sub_prefix)
                continue
            route_path = getattr(route, "path", None)
            if isinstance(route_path, str):
                paths.add(f"{prefix}{route_path}")
            nested = getattr(route, "routes", None)
            if nested:
                _walk(nested, f"{prefix}{route_path or ''}")

    _walk(app.routes)
    return paths


def _envelope_from_outbox(row: OutboxEvent) -> EventEnvelope:
    payload = row.payload_json
    return EventEnvelope(
        schema_version=int(payload.get("schema_version", 1)),
        event_id=str(payload.get("event_id", row.event_id)),
        topic=str(payload.get("topic", row.topic)),
        aggregate=str(payload.get("aggregate", row.aggregate)),
        resource_id=str(payload.get("resource_id", row.resource_id)),
        seq=int(payload.get("seq", row.seq)),
        version=int(payload.get("version", row.payload_version)),
        occurred_at=datetime.fromisoformat(str(payload["occurred_at"]))
        if "occurred_at" in payload
        else row.created_at,
        data=dict(payload.get("data", {})),
    )


@dataclass
class _Wave5Stack:
    app: FastAPI
    db: DatabaseManager
    clock: _FakeClock
    identity: IdentityService
    admin: AdminService
    monitoring: MonitoringService
    billing: BillingService
    bridge: BridgeService
    ai: AIService
    knowledge: KnowledgeService
    mcp_service: McpService
    mcp_dispatcher: Any
    mcp_tokens: dict[str, McpPrincipal]


async def _build_wave5_stack(
    tmp_path: Path,
    *,
    registry_enabled_modules: tuple[str, ...] | None = FULL_PLATFORM_MODULE_IDS,
    settings_enabled_modules: tuple[str, ...] | None = None,
    mcp_enabled: bool = True,
    ai_enabled: bool = True,
    use_wave5_alias: bool = False,
) -> _Wave5Stack:
    clock = _FakeClock()
    db_path = tmp_path / f"wave5_{uuid.uuid4().hex}.db"
    db = DatabaseManager(DatabaseConfig(url=f"sqlite+aiosqlite:///{db_path.as_posix()}"))
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    private_pem, public_pem = generate_rsa_keypair_pem()
    issuer = "https://auth.platform.local"
    jwt_keys = JwtKeyManager(
        issuer=issuer,
        active_kid="wave5-k1",
        private_key_pem=private_pem,
        public_key_pem=public_pem,
        clock=clock,
    )
    redis_backend = InMemoryRedisBackend(clock=lambda: clock.now().timestamp())
    ns = KeyNamespace(env="test", app_id="core", version="v4")
    redis_control = RedisControlClient(
        redis_backend,
        ns,
        hmac_secret=b"wave5-control-hmac-secret-32bytes!",
    )
    redis_cache = RedisCacheClient(redis_backend, ns)
    idempotency = IdempotencyService(db.session_factory, clock=clock)
    audit = AuditService(db.session_factory, clock=clock)
    encryption = _TestEncryption()
    hasher = PasswordHasherService(time_cost=1, memory_cost=8192, parallelism=1)
    tokens = TokenManager(pepper="wave5-token-hmac-secret-32bytes!")
    csrf = CSRFProtector(secret=b"wave5-csrf-hmac-secret-32bytes!!")

    identity = IdentityService(
        session_factory=db.session_factory,
        redis_control=redis_control,
        jwt_keys=jwt_keys,
        token_manager=tokens,
        csrf_protector=csrf,
        password_hasher=hasher,
        encryption=encryption,
        hmac_secret="wave5-otp-hmac-secret-32bytes!!",
        config=IdentityConfig(app_id="core", issuer=issuer),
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
        health_checks=(_StaticHealthCheck("wave5-smoke", ok=True, required=False),),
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
        signing_secret=b"storage-signing-secret-for-wave5-integration-tests-32b",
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
        share_token_secret=b"wave5-share-secret-for-tests-32bytes",
        clock=clock,
    )
    hub = RealtimeHub(
        redis_control=redis_control,
        session_factory=db.session_factory,
        clock=clock,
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
    bridge = BridgeService(
        session_factory=db.session_factory,
        idempotency=idempotency,
        config=BridgeConfig(enabled=False, deployment_id="core"),
        redis_control=redis_control,
        encryption=encryption,
        audit_service=audit,
        clock=clock,
    )
    ai = AIService(
        db.session_factory,
        config=AIConfig(
            enabled=ai_enabled,
            external_data=False,
            default_daily_token_limit=0,
            default_monthly_cost_limit_usd=Decimal("0.000000"),
        ),
        providers=(MockAIProvider(answer_template="Grounded summary for '{task}'"),),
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

    effective_settings_modules = (
        settings_enabled_modules
        if settings_enabled_modules is not None
        else (
            registry_enabled_modules
            if registry_enabled_modules is not None
            else (
                "identity",
                "administration",
                "monitoring",
                "notifications",
                "storage",
                "realtime",
                "billing",
            )
        )
    )
    settings = Settings(
        app_id="core",
        environment="test",
        auth_mode="required",
        enabled_modules=effective_settings_modules,
        channels=("web",),
        providers=("zarinpal", "zibal", "nextpay"),
        allowed_hosts=("testserver", "localhost", "127.0.0.1"),
        web_origins=(ALLOWED_ORIGIN, MCP_ORIGIN),
        admin_origins=(ALLOWED_ORIGIN,),
        ws_allowed_origins=(ALLOWED_ORIGIN,),
        jwt_private_key=SecretStr(private_pem.decode("utf-8")),
        jwt_public_key=SecretStr(public_pem.decode("utf-8")),
        session_secret=SecretStr("session-secret-wave5-integration-tests-32bytes"),
        sms_api_key=SecretStr("sms-key-wave5-test-123456"),
        smtp_password=SecretStr("smtp-pass-wave5-test-123456"),
        payment_merchant_secret=SecretStr("billing-merchant-wave5-test-123456"),
        extra_secrets={
            "storage_signing_secret": SecretStr(
                "storage-signing-secret-for-wave5-integration-tests-32b"
            )
        },
    )

    mcp_dispatcher = build_wired_mcp_dispatcher(
        settings=settings,
        enabled_modules=effective_settings_modules,
        billing_service=billing,
        ai_service=ai,
        monitoring_service=monitoring,
        knowledge_service=knowledge,
    )
    mcp_tokens: dict[str, McpPrincipal] = {}
    mcp_service = McpService(
        settings=McpSettings(
            mcp_enabled=mcp_enabled,
            mcp_audience="mcp",
            mcp_allowed_origins=(MCP_ORIGIN,),
            mcp_tool_timeout_sec=5.0,
        ),
        catalog=load_tool_catalog(DEFAULT_MCP_CATALOG_PATH),
        dispatcher=mcp_dispatcher,
        auth_guard=McpAuthGuard(
            verifier=_FakeMcpTokenVerifier(mcp_tokens),
            expected_audience="mcp",
            allowed_origins=(MCP_ORIGIN,),
        ),
    )

    builder = build_wave5_registry if use_wave5_alias else build_full_platform_registry
    registry = builder(
        enabled_modules=registry_enabled_modules,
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
    )
    app = create_app(
        settings=settings,
        registry=registry,
        audit_service=audit,
        redis_control=redis_control,
    )
    app.state.access_resolver = identity
    return _Wave5Stack(
        app=app,
        db=db,
        clock=clock,
        identity=identity,
        admin=admin,
        monitoring=monitoring,
        billing=billing,
        bridge=bridge,
        ai=ai,
        knowledge=knowledge,
        mcp_service=mcp_service,
        mcp_dispatcher=mcp_dispatcher,
        mcp_tokens=mcp_tokens,
    )


async def _seed_user_and_token(
    stack: _Wave5Stack,
    *,
    user_id: str,
    email: str,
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
        if permissions:
            role_id = f"role-{user_id}"
            session.add(
                RoleRecord(
                    id=role_id,
                    name=f"Role-{user_id}",
                    description="Wave 5 test role",
                    permissions_json=permissions,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.flush()
            session.add(UserRoleRecord(id=uuid.uuid4().hex, user_id=user_id, role_id=role_id))
        await session.flush()
        _sess, access_token, _refresh, _ttl = await stack.identity._create_session_and_refresh(
            session,
            user_id=user_id,
            audience="core-admin" if admin else "core",
            device_label="wave5-test",
            admin=admin,
        )
        await session.commit()
    return access_token


async def _mcp_call(
    client: httpx.AsyncClient,
    *,
    token: str,
    tool_name: str,
    arguments: dict[str, Any],
    rpc_id: str = "1",
) -> dict[str, Any]:
    resp = await client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {token}", "Origin": MCP_ORIGIN},
        json={
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
    )
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def test_alembic_single_head_and_upgrade_creates_all_release1_tables(tmp_path: Path) -> None:
    cfg = AlembicConfig(str(ALEMBIC_INI))
    script_dir = ScriptDirectory.from_config(cfg)
    assert script_dir.get_heads() == ["0010_wave5_merge"]

    db_file = tmp_path / "wave5_migrate.db"
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file.as_posix()}")
    command.upgrade(cfg, "head")

    sync_engine = create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        tables = set(inspect(sync_engine).get_table_names())
    finally:
        sync_engine.dispose()

    missing = EXPECTED_RELEASE1_TABLES - tables
    assert not missing, f"Missing Release 1 tables: {sorted(missing)}"


async def test_wave5_modules_disabled_by_default_omit_routes_and_secrets(tmp_path: Path) -> None:
    stack = await _build_wave5_stack(
        tmp_path,
        registry_enabled_modules=None,
        mcp_enabled=True,  # Must stay absent because 'mcp' is disabled by default.
        ai_enabled=False,
    )
    try:
        paths = stack.app.openapi()["paths"]
        route_paths = _extract_app_route_paths(stack.app)

        assert "/mcp" not in route_paths
        assert not any(p.startswith("/api/v1/bridge") for p in paths)
        assert not any(p.startswith("/api/v1/admin/connections") for p in paths)
        assert not any(p.startswith("/api/v1/ai") for p in paths)
        assert not any(p.startswith("/api/v1/admin/ai") for p in paths)
        assert not any(p.startswith("/api/v1/knowledge") for p in paths)

        for mod in ("bridge", "mcp", "ai", "knowledge"):
            assert mod not in stack.app.state.enabled_modules

        # Core through Wave 4 remain mounted and serving with zero Wave 5 secrets.
        assert "/api/v1/health/live" in paths
        assert "/api/v1/config" in paths
        assert "/api/v1/payments/providers" in paths
        assert "/api/v1/files/upload-url" in paths
        assert "/api/v1/realtime/tickets" in paths

        transport = httpx.ASGITransport(app=stack.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for endpoint in ("/api/v1/health/live", "/api/v1/config", "/api/v1/payments/providers"):
                res = await client.get(endpoint)
                assert res.status_code == 200, f"{endpoint}: {res.status_code} {res.text}"
            res_mcp = await client.post("/mcp", json={})
            assert res_mcp.status_code == 404
    finally:
        await stack.db.dispose()

    # Full registry filtered down via Settings.enabled_modules also omits all 4 Wave 5 modules.
    filtered = await _build_wave5_stack(
        tmp_path,
        registry_enabled_modules=FULL_PLATFORM_MODULE_IDS,
        settings_enabled_modules=(
            "identity",
            "administration",
            "monitoring",
            "notifications",
            "storage",
            "realtime",
            "billing",
        ),
        mcp_enabled=True,
        use_wave5_alias=True,
    )
    try:
        paths = filtered.app.openapi()["paths"]
        assert "/mcp" not in _extract_app_route_paths(filtered.app)
        assert not any(p.startswith("/api/v1/bridge") for p in paths)
        assert not any(p.startswith("/api/v1/ai") for p in paths)
        assert not any(p.startswith("/api/v1/knowledge") for p in paths)
    finally:
        await filtered.db.dispose()


async def test_full_registry_mounts_all_85_openapi_operation_ids_and_mcp(tmp_path: Path) -> None:
    stack = await _build_wave5_stack(tmp_path, mcp_enabled=True, ai_enabled=True)
    try:
        expected_ops = _load_expected_openapi_operation_ids()
        assert len(expected_ops) == 85

        live_ops = _extract_live_openapi_operation_ids(stack.app)
        missing_ops = sorted(expected_ops - live_ops)
        assert not missing_ops, f"Missing OpenAPI v4.0.0 operationIds: {missing_ops}"

        route_paths = _extract_app_route_paths(stack.app)
        assert "/mcp" in route_paths
        assert "/mcp" not in stack.app.openapi()["paths"]

        assert len(stack.mcp_dispatcher.registered_tools) == 10
        assert set(stack.mcp_dispatcher.registered_tools) == set(READ_ONLY_TOOL_NAMES)
    finally:
        await stack.db.dispose()


async def test_e2e_storage_knowledge_ai_mcp_and_file_deleted_lockout(tmp_path: Path) -> None:
    stack = await _build_wave5_stack(tmp_path, mcp_enabled=True, ai_enabled=True)
    statuses: list[int] = []
    try:
        user_a_tok = await _seed_user_and_token(
            stack,
            user_id="user-a",
            email="user-a@example.com",
        )
        await _seed_user_and_token(
            stack,
            user_id="user-b",
            email="user-b@example.com",
        )
        await stack.ai.set_budget(
            scope_type="user",
            scope_id="user-a",
            daily_token_limit=50_000,
            monthly_cost_limit_usd=Decimal("5.000000"),
        )
        await stack.ai.set_budget(
            scope_type="admin",
            scope_id="global",
            daily_token_limit=50_000,
            monthly_cost_limit_usd=Decimal("5.000000"),
        )
        now = stack.clock.now()
        async with stack.db.session_factory() as session:
            session.add(
                DeadLetterJob(
                    event_id="evt-wave5-dlq",
                    consumer_name="storage-scan",
                    stream_name="storage.scan",
                    stream_message_id="1-0",
                    topic="file.uploaded",
                    aggregate="file",
                    resource_id="f-dlq",
                    seq=1,
                    payload_json={"file_id": "f-dlq"},
                    attempts=2,
                    last_error="timeout",
                    state="dead_letter",
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.commit()

        # Seed a real payment intent + attempt owned by user-a to verify MCP masking.
        svc_principal = ServicePrincipal(
            service_id="core-svc",
            session_id="svc-s1",
            audience="core-service",
            permissions=frozenset({"post_internal_intents"}),
        )
        intent = await stack.billing.create_intent(
            svc_principal,
            subject="user-a",
            reference="ORDER-99887766",
            amount=150_000,
            idempotency_key="w5-intent-1",
        )
        await stack.billing.initiate_payment(
            Principal(user_id="user-a", session_id="s-ua", audience="core"),
            intent_id=intent.id,
            provider="zarinpal",
            idempotency_key="w5-pay-1",
        )

        # Register OAuth 2.1 MCP tokens.
        stack.mcp_tokens["mcp-user-a"] = McpPrincipal(
            subject="user-a",
            scopes=parse_scopes(
                "read:get_config read:get_payments_providers read:get_ai_usage "
                "read:get_intents_id_status read:post_knowledge_search"
            ),
            audience="mcp",
            is_admin=False,
            client_id="assistant-a",
        )
        stack.mcp_tokens["mcp-user-b"] = McpPrincipal(
            subject="user-b",
            scopes=parse_scopes("read:post_knowledge_search"),
            audience="mcp",
            is_admin=False,
            client_id="assistant-b",
        )
        stack.mcp_tokens["mcp-admin"] = McpPrincipal(
            subject="admin-1",
            scopes=frozenset(scope_for_tool(name) for name in READ_ONLY_TOOL_NAMES),
            audience="mcp",
            is_admin=True,
            client_id="assistant-admin",
        )

        content_bytes = (
            "توافقنامه سطح سرویس سامانه مرکزی معادل ۹۹.۹ درصد پایداری سالانه است."
        ).encode()
        search_query = "توافقنامه سطح سرویس پایداری"

        transport = httpx.ASGITransport(app=stack.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Storage: presign -> local upload -> sync confirm (clean).
            r_presign = await client.post(
                "/api/v1/files/upload-url",
                headers={
                    "Authorization": f"Bearer {user_a_tok}",
                    "Idempotency-Key": "w5-upload-1",
                },
                json={
                    "filename": "sla.txt",
                    "content_type": "text/plain",
                    "size": len(content_bytes),
                },
            )
            statuses.append(r_presign.status_code)
            assert r_presign.status_code == 200, r_presign.text
            upload_payload = r_presign.json()
            file_id = upload_payload["id"]
            upload_path = urlsplit(upload_payload["url"]).path

            r_put = await client.post(
                upload_path,
                content=content_bytes,
                headers={"Content-Type": "text/plain"},
            )
            statuses.append(r_put.status_code)
            assert r_put.status_code == 200, r_put.text

            r_confirm = await client.post(
                f"/api/v1/files/{file_id}/confirm",
                headers={
                    "Authorization": f"Bearer {user_a_tok}",
                    "Idempotency-Key": "w5-confirm-1",
                },
            )
            statuses.append(r_confirm.status_code)
            assert r_confirm.status_code == 200, r_confirm.text
            assert set(r_confirm.json().keys()) == {"id", "url", "expires_at"}
            assert r_confirm.json()["id"] == file_id
            async with stack.db.session_factory() as session:
                file_row = await session.get(FileRecord, file_id)
                assert file_row is not None and file_row.scan_state == "clean"

            # 2. Knowledge: ingest the clean file.
            r_ingest = await client.post(
                "/api/v1/knowledge/documents",
                headers={
                    "Authorization": f"Bearer {user_a_tok}",
                    "Idempotency-Key": "w5-ingest-1",
                },
                json={"file_id": file_id},
            )
            statuses.append(r_ingest.status_code)
            assert r_ingest.status_code == 200, r_ingest.text
            doc_id = r_ingest.json()["id"]
            assert r_ingest.json()["state"] == "ready"

            # 3. AI: run with mock provider referencing ingested knowledge doc.
            r_ai = await client.post(
                "/api/v1/ai/runs",
                headers={
                    "Authorization": f"Bearer {user_a_tok}",
                    "Idempotency-Key": "w5-ai-1",
                },
                json={
                    "task": "summarize",
                    "message": "خلاصه توافقنامه سطح سرویس را بنویس",
                    "resource_ids": [doc_id],
                },
            )
            statuses.append(r_ai.status_code)
            assert r_ai.status_code == 202, r_ai.text
            run_id = r_ai.json()["id"]
            await stack.ai.drain()

            r_ai_get = await client.get(
                f"/api/v1/ai/runs/{run_id}",
                headers={"Authorization": f"Bearer {user_a_tok}"},
            )
            statuses.append(r_ai_get.status_code)
            assert r_ai_get.status_code == 200, r_ai_get.text
            assert r_ai_get.json()["state"] == "done"

            # 4. MCP: exercise all 10/10 wired tools via /mcp tools/call.
            rag_reply = await _mcp_call(
                client,
                token="mcp-user-a",
                tool_name="post_knowledge_search",
                arguments={"query": search_query, "limit": 999},
                rpc_id="rag-1",
            )
            rag_data = json.loads(rag_reply["result"]["content"][0]["text"])
            assert doc_id in rag_data["document_ids"]
            assert len(rag_data["excerpts"]) <= 5
            assert any("پایداری" in excerpt for excerpt in rag_data["excerpts"])

            # Cross-user isolation via MCP.
            rag_b_reply = await _mcp_call(
                client,
                token="mcp-user-b",
                tool_name="post_knowledge_search",
                arguments={"query": search_query, "limit": 5},
                rpc_id="rag-b",
            )
            rag_b_data = json.loads(rag_b_reply["result"]["content"][0]["text"])
            assert rag_b_data["excerpts"] == [INSUFFICIENT_EVIDENCE_TEXT]
            assert rag_b_data["document_ids"] == []

            # Remaining 9/10 wired tools.
            cfg_data = json.loads(
                (
                    await _mcp_call(
                        client, token="mcp-user-a", tool_name="get_config", arguments={}
                    )
                )["result"]["content"][0]["text"]
            )
            assert cfg_data["app_id"] == "core"

            prov_data = json.loads(
                (
                    await _mcp_call(
                        client,
                        token="mcp-user-a",
                        tool_name="get_payments_providers",
                        arguments={},
                    )
                )["result"]["content"][0]["text"]
            )
            assert {item["id"] for item in prov_data} == {"zarinpal", "zibal", "nextpay"}

            ai_usage = json.loads(
                (
                    await _mcp_call(
                        client, token="mcp-user-a", tool_name="get_ai_usage", arguments={}
                    )
                )["result"]["content"][0]["text"]
            )
            assert ai_usage["tokens"] > 0

            status_data = json.loads(
                (
                    await _mcp_call(
                        client,
                        token="mcp-user-a",
                        tool_name="get_intents_id_status",
                        arguments={"id": intent.id},
                    )
                )["result"]["content"][0]["text"]
            )
            assert set(status_data.keys()) == {"status", "reference"}
            assert "redirect_url" not in status_data

            admin_ai_usage = json.loads(
                (
                    await _mcp_call(
                        client,
                        token="mcp-admin",
                        tool_name="get_admin_ai_usage",
                        arguments={},
                    )
                )["result"]["content"][0]["text"]
            )
            assert admin_ai_usage["remaining"] == 50_000

            ops_health = json.loads(
                (
                    await _mcp_call(
                        client,
                        token="mcp-admin",
                        tool_name="get_admin_ops_health",
                        arguments={},
                    )
                )["result"]["content"][0]["text"]
            )
            assert ops_health["health"] == "healthy"

            ops_metrics = json.loads(
                (
                    await _mcp_call(
                        client,
                        token="mcp-admin",
                        tool_name="get_admin_ops_metrics",
                        arguments={},
                    )
                )["result"]["content"][0]["text"]
            )
            assert isinstance(ops_metrics, list)

            jobs_data = json.loads(
                (
                    await _mcp_call(
                        client,
                        token="mcp-admin",
                        tool_name="get_admin_jobs",
                        arguments={"limit": 999},
                    )
                )["result"]["content"][0]["text"]
            )
            assert len(jobs_data["items"]) == 1

            flags_data = json.loads(
                (
                    await _mcp_call(
                        client,
                        token="mcp-admin",
                        tool_name="get_admin_flags",
                        arguments={},
                    )
                )["result"]["content"][0]["text"]
            )
            assert isinstance(flags_data, list)

            # 5. Soft-delete file -> relay file.deleted outbox event -> SC-02 lockout.
            r_del = await client.delete(
                f"/api/v1/files/{file_id}",
                headers={
                    "Authorization": f"Bearer {user_a_tok}",
                    "Idempotency-Key": "w5-delete-1",
                },
            )
            statuses.append(r_del.status_code)
            assert r_del.status_code == 200, r_del.text

            async with stack.db.session_factory() as session:
                deleted_events = list(
                    (
                        await session.scalars(
                            select(OutboxEvent).where(
                                OutboxEvent.topic == "file.deleted",
                                OutboxEvent.resource_id == file_id,
                            )
                        )
                    ).all()
                )
            assert len(deleted_events) == 1
            await stack.knowledge.handle_event(_envelope_from_outbox(deleted_events[0]))

            # Repeat exact same query via MCP: must return insufficient evidence immediately.
            post_del_reply = await _mcp_call(
                client,
                token="mcp-user-a",
                tool_name="post_knowledge_search",
                arguments={"query": search_query, "limit": 5},
                rpc_id="rag-after-delete",
            )
            post_del_data = json.loads(post_del_reply["result"]["content"][0]["text"])
            assert post_del_data["excerpts"] == [INSUFFICIENT_EVIDENCE_TEXT]
            assert post_del_data["document_ids"] == []

        async with stack.db.session_factory() as session:
            doc = await session.get(KnowledgeDocumentRecord, doc_id)
            assert doc is not None
            assert doc.is_locked_out is True
            assert doc.status == "deleted"
            remaining_chunks = list(
                (
                    await session.scalars(
                        select(KnowledgeChunkRecord).where(
                            KnowledgeChunkRecord.document_id == doc_id
                        )
                    )
                ).all()
            )
            assert remaining_chunks == []
            rag_idem_rows = list(
                (
                    await session.scalars(
                        select(IdempotencyRecord).where(
                            IdempotencyRecord.operation == "post_knowledge_search"
                        )
                    )
                ).all()
            )
            assert rag_idem_rows == []

        assert all(code < 500 for code in statuses), f"Unexpected HTTP 5xx: {statuses}"
    finally:
        await stack.db.dispose()
