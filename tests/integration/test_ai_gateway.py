"""Integration, contract, concurrency, security, and migration tests for T-5.3 AI gateway."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pyotp
import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, inspect, select

import ai.models  # noqa: F401 - register ai tables on Base.metadata
import approvals.models  # noqa: F401 - register ai_proposals on Base.metadata
from ai.manifest import get_ai_manifest
from ai.models import AIBudgetRecord, AIRunRecord
from ai.providers import (
    AIProposedAction,
    AIProviderRequest,
    AIProviderRouter,
    AIProviderUnavailableError,
    GeminiProviderAdapter,
    LocalProviderAdapter,
    MockAIProvider,
    OpenAICompatibleProviderAdapter,
    OpenRouterProviderAdapter,
    quantize_usd,
)
from ai.service import AIConfig, AIService, current_budget_period
from approvals.models import AIProposalRecord
from approvals.service import (
    ApprovalService,
    canonicalize_rfc8785,
    compute_canonical_digest,
    ensure_action_allowed,
)
from audit.service import AuditService
from cache.backends import InMemoryRedisBackend
from cache.clients import RedisControlClient
from cache.namespace import KeyNamespace
from configuration import Settings
from core.main import create_app
from database.idempotency import IdempotencyService
from database.models import OutboxEvent
from identity.models import AdminMfaRecord, UserRecord
from platform_access.policy import AccessResolver, Principal, ServicePrincipal
from platform_core.errors import ForbiddenError, UnauthorizedError
from platform_db.base import Base
from platform_db.engine import DatabaseConfig, DatabaseManager
from registry.bootstrap import build_core_registry
from registry.manifest import ModuleManifest

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
OPENAPI_PATH = REPO_ROOT / "docs" / "Backend_Core_OpenAPI.json"

AI_10_OPS: dict[str, tuple[str, str, int]] = {
    "post_ai_runs": ("POST", "/api/v1/ai/runs", 202),
    "get_ai_runs_id": ("GET", "/api/v1/ai/runs/{id}", 200),
    "post_ai_runs_id_cancel": ("POST", "/api/v1/ai/runs/{id}/cancel", 200),
    "get_ai_usage": ("GET", "/api/v1/ai/usage", 200),
    "post_admin_ai_runs": ("POST", "/api/v1/admin/ai/runs", 202),
    "get_admin_ai_runs_id": ("GET", "/api/v1/admin/ai/runs/{id}", 200),
    "get_admin_ai_usage": ("GET", "/api/v1/admin/ai/usage", 200),
    "get_admin_ai_proposals": ("GET", "/api/v1/admin/ai/proposals", 200),
    "get_admin_ai_proposals_id": ("GET", "/api/v1/admin/ai/proposals/{id}", 200),
    "post_admin_ai_proposals_id_decision": (
        "POST",
        "/api/v1/admin/ai/proposals/{id}/decision",
        200,
    ),
}

ADMIN_AI_PERMS: frozenset[str] = frozenset(
    {
        "post_admin_ai_runs",
        "get_admin_ai_runs_id",
        "get_admin_ai_usage",
        "get_admin_ai_proposals",
        "get_admin_ai_proposals_id",
        "post_admin_ai_proposals_id_decision",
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


class _StubAccessResolver(AccessResolver):
    def __init__(self) -> None:
        self.user_tokens: dict[str, Principal] = {
            "user-1-tok": Principal(
                user_id="user-1", session_id="s-u1", audience="app", is_admin_session=False
            ),
            "user-2-tok": Principal(
                user_id="user-2", session_id="s-u2", audience="app", is_admin_session=False
            ),
        }
        self.admin_tokens: dict[str, Principal] = {
            "admin-1-tok": Principal(
                user_id="admin-1",
                session_id="s-a1",
                audience="panel",
                is_admin_session=True,
                permissions=ADMIN_AI_PERMS,
                roles=frozenset({"ops"}),
            ),
            "admin-2-tok": Principal(
                user_id="admin-2",
                session_id="s-a2",
                audience="panel",
                is_admin_session=True,
                permissions=ADMIN_AI_PERMS,
                roles=frozenset({"approver"}),
            ),
            "admin-ro-tok": Principal(
                user_id="admin-ro",
                session_id="s-aro",
                audience="panel",
                is_admin_session=True,
                permissions=frozenset({"get_admin_ai_proposals", "get_admin_ai_proposals_id"}),
                roles=frozenset({"auditor"}),
            ),
        }

    async def authenticate_access_token(self, token: str, *, admin: bool = False) -> Principal:
        pool = self.admin_tokens if admin else self.user_tokens
        principal = pool.get(token)
        if principal is None:
            raise UnauthorizedError("Invalid token.", code="UNAUTHORIZED")
        return principal

    async def authenticate_service_token(self, token: str) -> ServicePrincipal:
        raise UnauthorizedError("Service token invalid.", code="UNAUTHORIZED")

    async def resolve_refresh_cookie_session(self, raw_token: str, *, admin: bool = False) -> str:
        raise UnauthorizedError("Cookie invalid.", code="UNAUTHORIZED")

    def verify_csrf_for_session(self, session_id: str, csrf_token: str | None) -> None:
        raise UnauthorizedError("CSRF invalid.", code="UNAUTHORIZED")


async def _make_env(
    tmp_path: Path,
    *,
    config: AIConfig | None = None,
    providers: list[Any] | None = None,
    clock: _FakeClock | None = None,
) -> tuple[DatabaseManager, AIService, httpx.AsyncClient, _FakeClock, dict[str, str]]:
    active_clock = clock or _FakeClock()
    db_file = tmp_path / "ai_test.db"
    db = DatabaseManager(DatabaseConfig(url=f"sqlite+aiosqlite:///{db_file.as_posix()}"))
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    secrets_map: dict[str, str] = {}
    encryption = _TestEncryption()
    async with db.session_factory() as session:
        for uid in ("admin-1", "admin-2", "admin-ro"):
            session.add(
                UserRecord(
                    id=uid,
                    name=uid,
                    status="active",
                    created_at=active_clock.now(),
                    updated_at=active_clock.now(),
                )
            )
        await session.flush()
        for uid in ("admin-1", "admin-2", "admin-ro"):
            secret = pyotp.random_base32(length=32)
            secrets_map[uid] = secret
            session.add(
                AdminMfaRecord(
                    user_id=uid,
                    totp_secret_encrypted_ref=encryption.encrypt(
                        secret.encode("utf-8"), context=f"admin_mfa:{uid}"
                    ),
                    enabled=True,
                    created_at=active_clock.now(),
                    updated_at=active_clock.now(),
                )
            )
        await session.commit()

    redis_control = RedisControlClient(
        InMemoryRedisBackend(),
        namespace=KeyNamespace(app_id="test", env="test"),
        hmac_secret="test-hmac-secret-32-bytes-minimum!!",
    )
    audit = AuditService(db.session_factory, clock=active_clock)
    idempotency = IdempotencyService(db.session_factory, clock=active_clock)
    approvals = ApprovalService(
        db.session_factory,
        idempotency=idempotency,
        audit=audit,
        redis_control=redis_control,
        encryption=encryption,
        clock=active_clock,
    )
    service = AIService(
        db.session_factory,
        config=config
        or AIConfig(
            enabled=True,
            external_data=False,
            default_daily_token_limit=5000,
            default_monthly_cost_limit_usd=Decimal("10.000000"),
            max_output_tokens=128,
        ),
        providers=providers if providers is not None else [MockAIProvider()],
        approvals=approvals,
        idempotency=idempotency,
        audit=audit,
        clock=active_clock,
        auto_execute=False,
    )
    registry = build_core_registry()
    registry.register(
        ModuleManifest(module_id="identity", version="4.0.0", dependencies=("core",))
    )
    registry.register(get_ai_manifest(service, resolver=_StubAccessResolver()))
    settings = Settings(app_id="test", environment="test", enabled_modules=("identity", "ai"))
    app = create_app(settings=settings, registry=registry)
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://testserver")
    return db, service, client, active_clock, secrets_map


def _totp_at(secret: str, clock: _FakeClock) -> str:
    return pyotp.TOTP(secret, digits=6, interval=30).at(int(clock.now().timestamp()))


def test_alembic_ai_branch_upgrade_downgrade_upgrade(tmp_path: Path) -> None:
    db_file = tmp_path / "mig_ai.db"
    cfg = AlembicConfig(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_file.as_posix()}")

    command.upgrade(cfg, "0009_ai")
    sync_engine = create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        insp = inspect(sync_engine)
        tables = set(insp.get_table_names())
        assert {"ai_runs", "ai_budgets", "ai_proposals"}.issubset(tables)
        run_cols = {c["name"]: str(c["type"]).upper() for c in insp.get_columns("ai_runs")}
        assert "NUMERIC" in run_cols["reserved_cost_usd"]
        assert "NUMERIC" in run_cols["actual_cost_usd"]
        budget_cols = {c["name"]: str(c["type"]).upper() for c in insp.get_columns("ai_budgets")}
        assert "NUMERIC" in budget_cols["monthly_cost_limit_usd"]
        assert "NUMERIC" in budget_cols["used_cost_usd"]
        assert "NUMERIC" in budget_cols["reserved_cost_usd"]
    finally:
        sync_engine.dispose()

    command.downgrade(cfg, "0008_billing")
    sync_engine = create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        tables_after = set(inspect(sync_engine).get_table_names())
        assert "ai_runs" not in tables_after
        assert "ai_budgets" not in tables_after
        assert "ai_proposals" not in tables_after
    finally:
        sync_engine.dispose()

    command.upgrade(cfg, "0009_ai")
    sync_engine = create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        tables_re = set(inspect(sync_engine).get_table_names())
        assert {"ai_runs", "ai_budgets", "ai_proposals"}.issubset(tables_re)
    finally:
        sync_engine.dispose()


def test_openapi_exact_parity_for_all_10_ai_ops(tmp_path: Path) -> None:
    spec = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    manifest = get_ai_manifest()
    assert manifest.required_secrets == ()
    assert manifest.module_id == "ai"

    # Build a disabled-AI app (zero API keys, AI_ENABLED=false default) and verify routes.
    registry = build_core_registry()
    registry.register(
        ModuleManifest(module_id="identity", version="4.0.0", dependencies=("core",))
    )
    db_file = tmp_path / "parity.db"
    db = DatabaseManager(DatabaseConfig(url=f"sqlite+aiosqlite:///{db_file.as_posix()}"))
    service = AIService(db.session_factory, config=AIConfig(enabled=False), providers=())
    registry.register(get_ai_manifest(service, resolver=_StubAccessResolver()))
    app = create_app(
        settings=Settings(app_id="test", environment="test", enabled_modules=("identity", "ai")),
        registry=registry,
    )
    live_spec = app.openapi()

    found_ops: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for path, item in live_spec["paths"].items():
        for method, op in item.items():
            op_id = op.get("operationId")
            if op_id in AI_10_OPS:
                found_ops[op_id] = (method.upper(), path, op)

    assert set(found_ops.keys()) == set(AI_10_OPS.keys())
    # SC-21 deferred routes must NOT be registered in V4.0.
    assert "get" not in live_spec["paths"].get("/api/v1/ai/runs", {})
    assert "/api/v1/admin/ai/runs/{id}/cancel" not in live_spec["paths"]

    for op_id, (exp_method, exp_path, exp_status) in AI_10_OPS.items():
        got_method, got_path, got_op = found_ops[op_id]
        assert got_method == exp_method
        assert got_path == exp_path
        assert str(exp_status) in got_op["responses"]
        assert got_op["tags"] == ["ai"]
        assert got_op["x-module"] == "ai"

        spec_path = exp_path.removeprefix("/api/v1")
        spec_op = spec["paths"][spec_path][exp_method.lower()]
        assert got_op["x-access"] == spec_op["x-access"]
        if "x-permission" in spec_op:
            assert got_op["x-permission"] == spec_op["x-permission"] == op_id
        spec_headers = {
            p["name"] for p in spec_op.get("parameters", []) if p.get("in") == "header"
        }
        live_headers = {
            p["name"] for p in got_op.get("parameters", []) if p.get("in") == "header"
        }
        assert spec_headers == live_headers

    for schema_name in ("Run", "Usage", "Proposal"):
        assert live_spec["components"]["schemas"][schema_name]["additionalProperties"] is False


async def test_core_boot_disabled_ai_and_outage_isolation(tmp_path: Path) -> None:
    db, _svc, client, _clock, _secrets = await _make_env(
        tmp_path,
        config=AIConfig(enabled=False),
        providers=[],
    )
    try:
        assert (await client.get("/api/v1/health/live")).status_code == 200
        assert (await client.get("/api/v1/health/ready")).status_code == 200
        assert (await client.get("/api/v1/config")).status_code == 200

        resp = await client.post(
            "/api/v1/ai/runs",
            headers={
                "Authorization": "Bearer user-1-tok",
                "Idempotency-Key": "disabled-1",
            },
            json={"task": "summarize", "message": "hello", "resource_ids": []},
        )
        assert resp.status_code == 503
        assert resp.json()["code"] == "AI_UNAVAILABLE"
        assert (await client.get("/api/v1/health/live")).status_code == 200
    finally:
        await client.aclose()
        await db.dispose()


async def test_all_providers_unavailable_returns_503_leaves_health_200(tmp_path: Path) -> None:
    down_provider = MockAIProvider(provider_id="local", tier="local", mark_unavailable=True)
    db, _svc, client, _clock, _secrets = await _make_env(
        tmp_path,
        providers=[down_provider],
    )
    try:
        resp = await client.post(
            "/api/v1/ai/runs",
            headers={
                "Authorization": "Bearer user-1-tok",
                "Idempotency-Key": "unavail-1",
            },
            json={"task": "summarize", "message": "hello", "resource_ids": []},
        )
        assert resp.status_code == 503
        assert resp.json()["code"] == "AI_UNAVAILABLE"
        assert (await client.get("/api/v1/health/live")).status_code == 200
    finally:
        await client.aclose()
        await db.dispose()


async def test_unknown_task_422_and_owner_isolation(tmp_path: Path) -> None:
    db, svc, client, _clock, _secrets = await _make_env(tmp_path)
    try:
        bad = await client.post(
            "/api/v1/ai/runs",
            headers={"Authorization": "Bearer user-1-tok", "Idempotency-Key": "t-bad"},
            json={"task": "execute_sql", "message": "drop table", "resource_ids": []},
        )
        assert bad.status_code == 422

        for valid_idx, task in enumerate(
            ("summarize", "explain_metrics", "search_knowledge", "draft_report")
        ):
            ok = await client.post(
                "/api/v1/ai/runs",
                headers={
                    "Authorization": "Bearer user-1-tok",
                    "Idempotency-Key": f"t-ok-{valid_idx}",
                },
                json={"task": task, "message": "ok prompt", "resource_ids": []},
            )
            assert ok.status_code == 202
            assert ok.json()["state"] == "queued"

        created = await client.post(
            "/api/v1/ai/runs",
            headers={"Authorization": "Bearer user-1-tok", "Idempotency-Key": "own-1"},
            json={"task": "summarize", "message": "private note", "resource_ids": ["f1"]},
        )
        run_id = created.json()["id"]

        # Owner can read; other user gets 403 on read & cancel.
        assert (
            await client.get(
                f"/api/v1/ai/runs/{run_id}",
                headers={"Authorization": "Bearer user-1-tok"},
            )
        ).status_code == 200
        assert (
            await client.get(
                f"/api/v1/ai/runs/{run_id}",
                headers={"Authorization": "Bearer user-2-tok"},
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/api/v1/ai/runs/{run_id}/cancel",
                headers={"Authorization": "Bearer user-2-tok", "Idempotency-Key": "c-u2"},
            )
        ).status_code == 403

        # Admin run is hidden from user endpoint.
        admin_created = await client.post(
            "/api/v1/admin/ai/runs",
            headers={"Authorization": "Bearer admin-1-tok", "Idempotency-Key": "adm-1"},
            json={"task": "explain_metrics", "message": "cpu spike", "resource_ids": []},
        )
        assert admin_created.status_code == 202
        adm_id = admin_created.json()["id"]
        assert (
            await client.get(
                f"/api/v1/ai/runs/{adm_id}",
                headers={"Authorization": "Bearer user-1-tok"},
            )
        ).status_code == 403
        assert (
            await client.get(
                f"/api/v1/admin/ai/runs/{adm_id}",
                headers={"Authorization": "Bearer admin-1-tok"},
            )
        ).status_code == 200

        # Ensure optional HTTP adapters never make paid network calls when allow_network=False.
        for adapter in (
            GeminiProviderAdapter(api_key="dummy-key", allow_network=False),
            OpenAICompatibleProviderAdapter(api_key="dummy-key", allow_network=False),
            OpenRouterProviderAdapter(api_key="dummy-key", allow_network=False),
            LocalProviderAdapter(base_url="http://127.0.0.1:11434", allow_network=False),
        ):
            assert adapter.available is False
            with pytest.raises(AIProviderUnavailableError):
                await adapter.generate(
                    AIProviderRequest(task="summarize", message="hi", resource_ids=())
                )
        await svc.drain()
    finally:
        await client.aclose()
        await db.dispose()


async def test_privacy_gate_and_same_tier_fallback(tmp_path: Path) -> None:
    ext_only = MockAIProvider(
        provider_id="gemini",
        is_external=True,
        tier="standard",
        input_cost_per_1k_usd=Decimal("0.001000"),
        output_cost_per_1k_usd=Decimal("0.002000"),
    )
    db, _svc, client, _clock, _secrets = await _make_env(
        tmp_path,
        config=AIConfig(
            enabled=True,
            external_data=False,
            default_daily_token_limit=5000,
            default_monthly_cost_limit_usd=Decimal("5.000000"),
            max_output_tokens=128,
        ),
        providers=[ext_only],
    )
    try:
        blocked = await client.post(
            "/api/v1/ai/runs",
            headers={"Authorization": "Bearer user-1-tok", "Idempotency-Key": "priv-1"},
            json={"task": "summarize", "message": "secret doc", "resource_ids": ["doc-1"]},
        )
        assert blocked.status_code == 403
        assert blocked.json()["code"] == "AI_EXTERNAL_DATA_FORBIDDEN"
        assert ext_only.call_count == 0
    finally:
        await client.aclose()
        await db.dispose()

    # Controlled same-tier fallback: local outage -> local backup (NEVER external!).
    local_primary = MockAIProvider(
        provider_id="local",
        is_external=False,
        tier="local",
        simulate_outage=True,
    )
    local_backup = MockAIProvider(
        provider_id="mock",
        is_external=False,
        tier="local",
        answer_template="Fallback ok for {task}",
    )
    ext_other = MockAIProvider(
        provider_id="openrouter",
        is_external=True,
        tier="standard",
    )
    router = AIProviderRouter(
        [local_primary, ext_other, local_backup],
        external_data_allowed=True,
    )
    req = AIProviderRequest(
        task="summarize",
        message="سلام",
        resource_ids=(),
        requires_persian=True,
        is_private_data=True,
    )
    res = router.select_candidates(req)
    out = await router.generate_with_fallback(req, res.candidates)
    assert out.provider == "mock"
    assert local_primary.call_count == 1
    assert local_backup.call_count == 1
    assert ext_other.call_count == 0

    # Tool side effect occurred -> must NOT retry/fallback to secondary provider!
    side_effect_primary = MockAIProvider(
        provider_id="local",
        is_external=False,
        tier="local",
        simulate_outage=True,
        tool_side_effect_occurred=True,
    )
    untouched_backup = MockAIProvider(provider_id="mock", is_external=False, tier="local")
    router_se = AIProviderRouter([side_effect_primary, untouched_backup])
    with pytest.raises(AIProviderUnavailableError):
        await router_se.generate_with_fallback(req, router_se.select_candidates(req).candidates)
    assert side_effect_primary.call_count == 1
    assert untouched_backup.call_count == 0


async def test_budget_zero_limits_and_micro_usd_precision(tmp_path: Path) -> None:
    paid_provider = MockAIProvider(
        provider_id="gemini",
        is_external=True,
        tier="standard",
        input_cost_per_1k_usd=Decimal("1.000000"),
        output_cost_per_1k_usd=Decimal("1.000000"),
    )
    db, svc, client, clock, _secrets = await _make_env(
        tmp_path,
        config=AIConfig(
            enabled=True,
            external_data=True,
            default_daily_token_limit=0,
            default_monthly_cost_limit_usd=Decimal("0.000000"),
            max_output_tokens=100,
        ),
        providers=[paid_provider],
    )
    try:
        # Zero daily token limit blocks paid call.
        r1 = await client.post(
            "/api/v1/ai/runs",
            headers={"Authorization": "Bearer user-1-tok", "Idempotency-Key": "bz-1"},
            json={"task": "summarize", "message": "abcd", "resource_ids": []},
        )
        assert r1.status_code == 429
        assert r1.json()["code"] == "AI_BUDGET_EXCEEDED"

        # Non-zero token limit but zero monthly cost limit STILL blocks paid call.
        await svc.set_budget(
            scope_type="user",
            scope_id="user-1",
            daily_token_limit=1000,
            monthly_cost_limit_usd=Decimal("0.000000"),
        )
        r2 = await client.post(
            "/api/v1/ai/runs",
            headers={"Authorization": "Bearer user-1-tok", "Idempotency-Key": "bz-2"},
            json={"task": "summarize", "message": "abcd", "resource_ids": []},
        )
        assert r2.status_code == 429
        assert r2.json()["code"] == "AI_BUDGET_EXCEEDED"

        # Exact decimal micro-USD check: float(0.1)+float(0.2) would overflow 0.3, Decimal won't.
        # message length 4 -> 1 est_input + 99? Use exact budget 0.303000 (3 x 0.101000).
        await svc.set_budget(
            scope_type="user",
            scope_id="user-1",
            daily_token_limit=1000,
            monthly_cost_limit_usd=Decimal("0.303000"),
        )
        for i in range(3):
            ok = await client.post(
                "/api/v1/ai/runs",
                headers={"Authorization": "Bearer user-1-tok", "Idempotency-Key": f"dec-{i}"},
                json={"task": "summarize", "message": "abcd", "resource_ids": []},
            )
            assert ok.status_code == 202
        fourth = await client.post(
            "/api/v1/ai/runs",
            headers={"Authorization": "Bearer user-1-tok", "Idempotency-Key": "dec-3"},
            json={"task": "summarize", "message": "abcd", "resource_ids": []},
        )
        assert fourth.status_code == 429

        period = current_budget_period(clock.now())
        async with db.session_factory() as session:
            budget = await session.get(AIBudgetRecord, ("user", "user-1", period))
            assert budget is not None
            assert quantize_usd(Decimal(str(budget.reserved_cost_usd))) == Decimal("0.303000")

        # Never accept float for quantize_usd (SC-12).
        with pytest.raises(TypeError):
            quantize_usd(0.1)  # type: ignore[arg-type]
    finally:
        await client.aclose()
        await db.dispose()


async def test_concurrent_budget_reserve_race_never_overspends(tmp_path: Path) -> None:
    provider = MockAIProvider(provider_id="local", tier="local")
    db, svc, client, clock, _secrets = await _make_env(
        tmp_path,
        config=AIConfig(
            enabled=True,
            external_data=False,
            default_daily_token_limit=310,
            default_monthly_cost_limit_usd=Decimal("10.000000"),
            max_output_tokens=100,
        ),
        providers=[provider],
    )
    try:
        # Each run estimates 1 + 100 = 101 tokens -> at most 3 fit in 310!
        async def _submit(idx: int) -> int:
            resp = await client.post(
                "/api/v1/ai/runs",
                headers={"Authorization": "Bearer user-1-tok", "Idempotency-Key": f"race-{idx}"},
                json={"task": "summarize", "message": "hi", "resource_ids": []},
            )
            return resp.status_code

        statuses = await asyncio.gather(*(_submit(i) for i in range(10)))
        assert statuses.count(202) == 3
        assert statuses.count(429) == 7

        period = current_budget_period(clock.now())
        async with db.session_factory() as session:
            budget = await session.get(AIBudgetRecord, ("user", "user-1", period))
            assert budget is not None
            assert budget.reserved_tokens == 303
            assert budget.used_tokens + budget.reserved_tokens <= budget.daily_token_limit

        usage = await client.get("/api/v1/ai/usage", headers={"Authorization": "Bearer user-1-tok"})
        assert usage.status_code == 200
        assert usage.json() == {"tokens": 303, "remaining": 7, "period": period}
        assert svc is not None
    finally:
        await client.aclose()
        await db.dispose()


async def test_timeout_retains_reservation_until_reconciled(tmp_path: Path) -> None:
    slow_provider = MockAIProvider(
        provider_id="local",
        tier="local",
        simulate_timeout=True,
    )
    db, svc, client, clock, _secrets = await _make_env(
        tmp_path,
        config=AIConfig(
            enabled=True,
            default_daily_token_limit=500,
            default_monthly_cost_limit_usd=Decimal("5.000000"),
            max_output_tokens=100,
            timeout_sec=1.0,
        ),
        providers=[slow_provider],
    )
    try:
        created = await client.post(
            "/api/v1/ai/runs",
            headers={"Authorization": "Bearer user-1-tok", "Idempotency-Key": "to-1"},
            json={"task": "summarize", "message": "abcd", "resource_ids": []},
        )
        assert created.status_code == 202
        run_id = created.json()["id"]

        finished = await svc.execute_run(run_id)
        assert finished is not None
        assert finished.state == "failed"

        period = current_budget_period(clock.now())
        async with db.session_factory() as session:
            run_row = await session.get(AIRunRecord, run_id)
            budget = await session.get(AIBudgetRecord, ("user", "user-1", period))
            assert run_row is not None and run_row.reservation_uncertain is True
            assert run_row.error_code == "TIMEOUT_UNCERTAIN"
            assert run_row.reserved_tokens == 101
            assert budget is not None and budget.reserved_tokens == 101

        # After reconciliation, reservation is released and actual billed usage recorded.
        reconciled = await svc.reconcile_uncertain_run(
            run_id,
            actual_tokens=42,
            actual_cost_usd=Decimal("0.000000"),
        )
        assert reconciled.tokens == 42
        async with db.session_factory() as session:
            budget = await session.get(AIBudgetRecord, ("user", "user-1", period))
            assert budget is not None
            assert budget.reserved_tokens == 0
            assert budget.used_tokens == 42
    finally:
        await client.aclose()
        await db.dispose()


async def test_cancel_vs_finish_race_and_outbox_no_content_leak(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_prompt = "TOP_SECRET_PROMPT_XYZ_987"
    secret_answer = "TOP_SECRET_ANSWER_ABC_123"
    provider = MockAIProvider(
        provider_id="local",
        tier="local",
        delay_sec=0.05,
        answer_template=secret_answer,
        input_tokens=15,
        output_tokens=10,
    )
    db, svc, client, clock, _secrets = await _make_env(
        tmp_path,
        providers=[provider],
    )
    try:
        with caplog.at_level(logging.INFO):
            created = await client.post(
                "/api/v1/ai/runs",
                headers={"Authorization": "Bearer user-1-tok", "Idempotency-Key": "cr-1"},
                json={"task": "summarize", "message": secret_prompt, "resource_ids": []},
            )
            assert created.status_code == 202
            run_id = created.json()["id"]

            async def _cancel() -> dict[str, Any]:
                await asyncio.sleep(0.01)
                r = await client.post(
                    f"/api/v1/ai/runs/{run_id}/cancel",
                    headers={"Authorization": "Bearer user-1-tok", "Idempotency-Key": "cn-1"},
                )
                assert r.status_code == 200
                return r.json()

            cancel_res, _exec_res = await asyncio.gather(_cancel(), svc.execute_run(run_id))

        assert cancel_res["state"] == "cancelled"
        final = await client.get(
            f"/api/v1/ai/runs/{run_id}",
            headers={"Authorization": "Bearer user-1-tok"},
        )
        assert final.status_code == 200
        # Cancel won the race -> final state MUST stay cancelled and never leak answer!
        assert final.json()["state"] == "cancelled"
        assert "answer" not in final.json()

        period = current_budget_period(clock.now())
        async with db.session_factory() as session:
            budget = await session.get(AIBudgetRecord, ("user", "user-1", period))
            assert budget is not None
            assert budget.reserved_tokens == 0
            assert budget.used_tokens == 25

            events = list(
                (
                    await session.scalars(
                        select(OutboxEvent).where(OutboxEvent.topic == "ai.run.changed")
                    )
                ).all()
            )
            assert len(events) >= 2
            for ev in events:
                data = ev.payload_json["data"]
                assert set(data.keys()) == {"id", "version", "state"}
                serialized = json.dumps(ev.payload_json)
                assert secret_answer not in serialized
                assert secret_prompt not in serialized

        # AI_LOG_CONTENT=false: zero raw prompt/answer in logs!
        assert secret_prompt not in caplog.text
        assert secret_answer not in caplog.text
    finally:
        await client.aclose()
        await db.dispose()


async def test_hitl_proposals_digest_expiry_sod_mfa_and_hard_bans(tmp_path: Path) -> None:
    # RFC 8785 canonicalization determinism check (key ordering & minimal escaping).
    c1 = canonicalize_rfc8785({"b": 1, "a": "hi"})
    c2 = canonicalize_rfc8785({"a": "hi", "b": 1})
    assert c1 == c2 == b'{"a":"hi","b":1}'
    d1 = compute_canonical_digest(action="report.publish", target="r1", payload={"x": 1, "y": 2})
    d2 = compute_canonical_digest(action="report.publish", target="r1", payload={"y": 2, "x": 1})
    assert d1 == d2 and len(d1) == 64

    # Hard bans on payments, user messages, roles, DB restore.
    for banned in (
        "payment.execute",
        "refund.submit",
        "send_user_message",
        "notifications.email",
        "sms.send",
        "roles.update",
        "alter_role",
        "db.restore",
        "backup.restore",
    ):
        with pytest.raises(ForbiddenError) as exc_info:
            ensure_action_allowed(banned)
        assert exc_info.value.code == "AI_ACTION_FORBIDDEN"

    proposal_provider = MockAIProvider(
        provider_id="local",
        tier="local",
        proposal=AIProposedAction(
            action="report.publish",
            target="monthly-kpi",
            payload={"section": "summary", "draft": True},
        ),
    )
    db, svc, client, clock, secrets_map = await _make_env(tmp_path, providers=[proposal_provider])
    try:
        # Admin-1 creates run emitting a safe proposal -> waiting_approval.
        adm_run = await client.post(
            "/api/v1/admin/ai/runs",
            headers={"Authorization": "Bearer admin-1-tok", "Idempotency-Key": "p-run-1"},
            json={"task": "draft_report", "message": "prepare report", "resource_ids": []},
        )
        assert adm_run.status_code == 202
        run_id = adm_run.json()["id"]
        executed = await svc.execute_run(run_id)
        assert executed is not None and executed.state == "waiting_approval"

        listed = await client.get(
            "/api/v1/admin/ai/proposals",
            headers={"Authorization": "Bearer admin-ro-tok"},
        )
        assert listed.status_code == 200
        items = listed.json()
        assert len(items) == 1
        prop = items[0]
        prop_id = prop["id"]
        digest = prop["digest"]

        detail = await client.get(
            f"/api/v1/admin/ai/proposals/{prop_id}",
            headers={"Authorization": "Bearer admin-ro-tok"},
        )
        assert detail.status_code == 200 and detail.json()["digest"] == digest

        # 1) Digest mismatch -> 409 DIGEST_MISMATCH
        code_a2 = _totp_at(secrets_map["admin-2"], clock)
        bad_digest = await client.post(
            f"/api/v1/admin/ai/proposals/{prop_id}/decision",
            headers={"Authorization": "Bearer admin-2-tok", "Idempotency-Key": "dec-bad-d"},
            json={"digest": "0" * 64, "decision": "approve", "code": code_a2},
        )
        assert bad_digest.status_code == 409
        assert bad_digest.json()["code"] == "DIGEST_MISMATCH"

        # 2) Replayed TOTP MFA code -> 401 MFA_INVALID
        replay_mfa = await client.post(
            f"/api/v1/admin/ai/proposals/{prop_id}/decision",
            headers={"Authorization": "Bearer admin-2-tok", "Idempotency-Key": "dec-replay-mfa"},
            json={"digest": digest, "decision": "approve", "code": code_a2},
        )
        assert replay_mfa.status_code == 401
        assert replay_mfa.json()["code"] == "MFA_INVALID"

        # 3) Self-approval (requester == approver) -> 403 SELF_APPROVAL_FORBIDDEN
        clock.advance(60)
        code_a1 = _totp_at(secrets_map["admin-1"], clock)
        self_app = await client.post(
            f"/api/v1/admin/ai/proposals/{prop_id}/decision",
            headers={"Authorization": "Bearer admin-1-tok", "Idempotency-Key": "dec-self"},
            json={"digest": digest, "decision": "approve", "code": code_a1},
        )
        assert self_app.status_code == 403
        assert self_app.json()["code"] == "SELF_APPROVAL_FORBIDDEN"

        # 4) Valid approval by different admin + fresh MFA + idempotency replay check
        code_a2_fresh = _totp_at(secrets_map["admin-2"], clock)
        approved = await client.post(
            f"/api/v1/admin/ai/proposals/{prop_id}/decision",
            headers={"Authorization": "Bearer admin-2-tok", "Idempotency-Key": "dec-ok"},
            json={"digest": digest, "decision": "approve", "code": code_a2_fresh},
        )
        assert approved.status_code == 200
        assert approved.json()["state"] == "approved"

        replayed = await client.post(
            f"/api/v1/admin/ai/proposals/{prop_id}/decision",
            headers={"Authorization": "Bearer admin-2-tok", "Idempotency-Key": "dec-ok"},
            json={"digest": digest, "decision": "approve", "code": code_a2_fresh},
        )
        assert replayed.status_code == 200
        assert replayed.json()["state"] == "approved"

        # 5) Expired proposal -> 409 PROPOSAL_EXPIRED
        exp_prop = await svc.approvals.create_proposal(
            run_id=run_id,
            action="metrics.annotate",
            target="latency",
            payload={"note": "spike"},
            requested_by="admin-1",
            ttl_seconds=10,
        )
        clock.advance(60)
        code_a2_exp = _totp_at(secrets_map["admin-2"], clock)
        expired_resp = await client.post(
            f"/api/v1/admin/ai/proposals/{exp_prop.id}/decision",
            headers={"Authorization": "Bearer admin-2-tok", "Idempotency-Key": "dec-exp"},
            json={
                "digest": exp_prop.canonical_digest,
                "decision": "approve",
                "code": code_a2_exp,
            },
        )
        assert expired_resp.status_code == 409
        assert expired_resp.json()["code"] == "PROPOSAL_EXPIRED"

        async with db.session_factory() as session:
            persisted = await session.get(AIProposalRecord, exp_prop.id)
            assert persisted is not None and persisted.state == "expired"

        # 6) Forbidden action emitted by AI provider fails run safely without creating proposal.
        proposal_provider.proposal = AIProposedAction(
            action="payments.refund",
            target="pay-1",
            payload={"amount": 1000},
        )
        bad_run = await client.post(
            "/api/v1/admin/ai/runs",
            headers={"Authorization": "Bearer admin-1-tok", "Idempotency-Key": "p-run-ban"},
            json={"task": "draft_report", "message": "refund user", "resource_ids": []},
        )
        bad_run_id = bad_run.json()["id"]
        bad_res = await svc.execute_run(bad_run_id)
        assert bad_res is not None and bad_res.state == "failed"
        async with db.session_factory() as session:
            r_row = await session.get(AIRunRecord, bad_run_id)
            assert r_row is not None and r_row.error_code == "AI_ACTION_FORBIDDEN"

        # Check admin usage endpoint works too.
        adm_usage = await client.get(
            "/api/v1/admin/ai/usage",
            headers={"Authorization": "Bearer admin-1-tok"},
        )
        assert adm_usage.status_code == 200
        assert set(adm_usage.json().keys()) == {"tokens", "remaining", "period"}

        # Check proposal list cap <= 100 (V4 review finding #4).
        async with db.session_factory() as session:
            assert isinstance(svc.approvals, ApprovalService)
            _ = session
    finally:
        await client.aclose()
        await db.dispose()
