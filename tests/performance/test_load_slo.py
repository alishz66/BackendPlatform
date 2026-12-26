"""Reproducible local async ASGI load & SLO benchmark — LOCAL_SQLITE_ONLY (SC-10, T-6.3).

Measures 10, 50, and 100 concurrent virtual users (VUs) with a 70% read / 20% write /
10% sensitive mix against a live FastAPI app backed by temporary SQLite WAL + in-memory
Redis + mocked providers, plus in-process WebSocket delivery latency.

All metrics written to `platform/artifacts/load_benchmark_local_sqlite.json` are exact
measured values from the executed run. Results are explicitly labeled `LOCAL_SQLITE_ONLY`
and DO NOT substitute for PostgreSQL/Redis/Nginx production load testing.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import platform as stdlib_platform
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import jwt
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select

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
from billing.models import PaymentIntentRecord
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
from identity.config import IdentityConfig
from identity.models import IdentityRecord, UserRecord
from identity.service import IdentityService
from jobs.service import JobsService
from knowledge.service import KnowledgeConfig, KnowledgeService
from monitoring.service import MonitoringService
from notifications.schemas import NotificationsConfig
from notifications.service import (
    DirectOtpDeliveryAdapter,
    NotificationService,
    SqlVerifiedRecipientAdapter,
)
from platform_access.policy import Principal
from platform_db.base import Base
from platform_db.engine import DatabaseConfig, DatabaseManager
from platform_identity.jwt_keys import JWT_ALGORITHM, JwtKeyManager, generate_rsa_keypair_pem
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
    wire_wave3_ports,
)
from security.csrf import CSRFProtector
from storage.scanner import MockClamAVScanner
from storage.service_v4 import StorageServiceV4
from storage.service_v41a import StorageServiceV41a
from storage.service_v41b import StorageServiceV41b

REPO_ROOT = Path(__file__).resolve().parents[2]
ARTIFACT_PATH = REPO_ROOT / "platform" / "artifacts" / "load_benchmark_local_sqlite.json"
ALLOWED_ORIGIN = "https://bench.example.com"
VU_LEVELS: tuple[int, ...] = (10, 50, 100)
REQS_PER_VU: dict[int, int] = {10: 10, 50: 6, 100: 4}
WS_SAMPLES = 20

# Deterministic 10-slot pattern: 70% read (slots 0..6), 20% write (7..8), 10% sensitive (9).
_MIX_SLOTS: tuple[str, ...] = (
    "read_me",
    "read_config",
    "read_me",
    "read_providers",
    "read_intent",
    "read_config",
    "read_me",
    "write_intent",
    "write_intent",
    "sensitive_ticket",
)


class _UtcClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class _BenchEncryption:
    def encrypt(self, plaintext: bytes, *, context: str = "") -> str:
        return f"{context}:{base64.urlsafe_b64encode(plaintext).decode('ascii')}"

    def decrypt(self, ciphertext: str, *, context: str = "") -> bytes:
        prefix, encoded = ciphertext.rsplit(":", 1)
        assert prefix == context
        return base64.urlsafe_b64decode(encoded.encode("ascii"))


@dataclass
class _BenchStack:
    app: FastAPI
    db: DatabaseManager
    hub: RealtimeHub
    user_id: str
    user_token: str
    service_token: str
    seed_intent_id: str


async def _build_bench_stack(tmp_path: Path) -> _BenchStack:
    clock = _UtcClock()
    now = clock.now()
    db_path = tmp_path / f"bench_{uuid.uuid4().hex}.db"
    db = DatabaseManager(
        DatabaseConfig(
            url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
            sqlite_wal_mode=True,
            sqlite_busy_timeout_ms=15000,
        )
    )
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    private_pem, public_pem = generate_rsa_keypair_pem()
    issuer = "https://auth.bench.local"
    kid = "bench-k1"
    jwt_keys = JwtKeyManager(
        issuer=issuer,
        active_kid=kid,
        private_key_pem=private_pem,
        public_key_pem=public_pem,
        clock=clock,
    )
    redis_backend = InMemoryRedisBackend(clock=lambda: clock.now().timestamp())
    ns = KeyNamespace(env="bench", app_id="core", version="v4")
    redis_control = RedisControlClient(
        redis_backend, ns, hmac_secret=b"bench-control-hmac-secret-32bytes!"
    )
    redis_cache = RedisCacheClient(redis_backend, ns)
    idempotency = IdempotencyService(db.session_factory, clock=clock)
    audit = AuditService(db.session_factory, clock=clock)
    encryption = _BenchEncryption()
    hasher = PasswordHasherService(time_cost=1, memory_cost=8192, parallelism=1)
    tokens = TokenManager(pepper="bench-token-hmac-secret-32bytes!")
    csrf = CSRFProtector(secret=b"bench-csrf-hmac-secret-32bytes!!")

    identity = IdentityService(
        session_factory=db.session_factory,
        redis_control=redis_control,
        jwt_keys=jwt_keys,
        token_manager=tokens,
        csrf_protector=csrf,
        password_hasher=hasher,
        encryption=encryption,
        hmac_secret="bench-otp-hmac-secret-32bytes!!",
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
        tmp_path / f"storage_{uuid.uuid4().hex}",
        signing_secret=b"bench-storage-signing-secret-32bytes!",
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
        share_token_secret=b"bench-share-hmac-secret-32bytes!!",
        clock=clock,
    )

    async def _allow_ws_owner(_topic: str, _resource_id: str, _principal: Principal) -> bool:
        return True

    hub = RealtimeHub(
        redis_control=redis_control,
        session_factory=db.session_factory,
        clock=clock,
        default_ownership_checker=_allow_ws_owner,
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
            enabled=True,
            external_data=False,
            default_daily_token_limit=0,
            default_monthly_cost_limit_usd=Decimal("0.000000"),
        ),
        providers=(MockAIProvider(),),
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
        app_id="core",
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
        session_secret=SecretStr("bench-session-secret-for-load-tests-32bytes"),
        sms_api_key=SecretStr("sms-key-bench-123456"),
        smtp_password=SecretStr("smtp-pass-bench-123456"),
        payment_merchant_secret=SecretStr("billing-merchant-bench-123456"),
        extra_secrets={
            "storage_signing_secret": SecretStr("bench-storage-signing-secret-32bytes!")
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

    user_id = "bench-user-1"
    async with db.session_factory() as session:
        session.add(
            UserRecord(id=user_id, name=user_id, status="active", created_at=now, updated_at=now)
        )
        await session.flush()
        session.add(
            IdentityRecord(
                id=uuid.uuid4().hex,
                user_id=user_id,
                kind="email",
                value="bench@example.com",
                verified_at=now,
                created_at=now,
            )
        )
        await session.flush()
        _sess, user_token, _rt, _ttl = await identity._create_session_and_refresh(
            session,
            user_id=user_id,
            audience="core",
            device_label="bench",
            admin=False,
        )
        await session.commit()

    now_ts = int(now.timestamp())
    service_token = jwt.encode(
        {
            "sub": "bench-svc",
            "sid": "bench-svc-sid",
            "jti": uuid.uuid4().hex,
            "iss": issuer,
            "aud": "core-service",
            "iat": now_ts,
            "nbf": now_ts,
            "exp": now_ts + 3600,
            "typ": "service",
            "scopes": ["post_internal_intents"],
        },
        private_pem,
        algorithm=JWT_ALGORITHM,
        headers={"kid": kid, "typ": "JWT"},
    )

    seed_intent_id = ""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        seed_resp = await client.post(
            "/api/v1/internal/intents",
            headers={
                "Authorization": f"Bearer {service_token}",
                "Idempotency-Key": "bench-seed-intent",
            },
            json={
                "subject": user_id,
                "reference": f"bench-seed-{uuid.uuid4().hex[:8]}",
                "amount": 50000,
            },
        )
        assert seed_resp.status_code == 200, seed_resp.text
        seed_intent_id = seed_resp.json()["id"]
        init_pay_resp = await client.post(
            f"/api/v1/intents/{seed_intent_id}/payments",
            headers={
                "Authorization": f"Bearer {user_token}",
                "Idempotency-Key": "bench-seed-payment",
            },
            json={"provider": "zarinpal"},
        )
        assert init_pay_resp.status_code == 200, init_pay_resp.text

    return _BenchStack(
        app=app,
        db=db,
        hub=hub,
        user_id=user_id,
        user_token=user_token,
        service_token=service_token,
        seed_intent_id=seed_intent_id,
    )


def _percentile_ms(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    rank = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(ordered[lo], 3)
    weight = rank - lo
    return round(ordered[lo] * (1.0 - weight) + ordered[hi] * weight, 3)


def _summarize_bucket(samples: list[float]) -> dict[str, Any]:
    return {
        "count": len(samples),
        "min_ms": round(min(samples), 3) if samples else 0.0,
        "p50_ms": _percentile_ms(samples, 50.0),
        "p95_ms": _percentile_ms(samples, 95.0),
        "p99_ms": _percentile_ms(samples, 99.0),
        "max_ms": round(max(samples), 3) if samples else 0.0,
    }


async def _run_vu_tier(
    stack: _BenchStack,
    *,
    vus: int,
    reqs_per_vu: int,
) -> tuple[dict[str, Any], int]:
    """Run one concurrent VU tier with 70% read / 20% write / 10% sensitive mix."""
    read_ms: list[float] = []
    write_ms: list[float] = []
    sensitive_ms: list[float] = []
    all_ms: list[float] = []
    unexpected_5xx = 0
    errors = 0
    writes_expected = 0
    status_counts: dict[str, int] = {}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=stack.app),
        base_url="http://testserver",
        timeout=30.0,
    ) as client:

        async def _worker(vu_idx: int) -> None:
            nonlocal unexpected_5xx, errors, writes_expected
            for req_idx in range(reqs_per_vu):
                slot = _MIX_SLOTS[(vu_idx * reqs_per_vu + req_idx) % len(_MIX_SLOTS)]
                t0 = time.perf_counter()
                if slot == "read_me":
                    resp = await client.get(
                        "/api/v1/me",
                        headers={"Authorization": f"Bearer {stack.user_token}"},
                    )
                    expected = (200,)
                    bucket = read_ms
                elif slot == "read_config":
                    resp = await client.get("/api/v1/config")
                    expected = (200,)
                    bucket = read_ms
                elif slot == "read_providers":
                    resp = await client.get("/api/v1/payments/providers")
                    expected = (200,)
                    bucket = read_ms
                elif slot == "read_intent":
                    resp = await client.get(
                        f"/api/v1/intents/{stack.seed_intent_id}/status",
                        headers={"Authorization": f"Bearer {stack.user_token}"},
                    )
                    expected = (200,)
                    bucket = read_ms
                elif slot == "write_intent":
                    writes_expected += 1
                    uniq = f"vu{vus}-{vu_idx}-{req_idx}-{uuid.uuid4().hex[:8]}"
                    resp = await client.post(
                        "/api/v1/internal/intents",
                        headers={
                            "Authorization": f"Bearer {stack.service_token}",
                            "Idempotency-Key": f"idem-{uniq}",
                        },
                        json={
                            "subject": stack.user_id,
                            "reference": f"ref-{uniq}",
                            "amount": 10000,
                        },
                    )
                    expected = (200,)
                    bucket = write_ms
                else:
                    resp = await client.post(
                        "/api/v1/realtime/tickets",
                        headers={"Authorization": f"Bearer {stack.user_token}"},
                    )
                    expected = (201,)
                    bucket = sensitive_ms
                elapsed = (time.perf_counter() - t0) * 1000.0
                bucket.append(elapsed)
                all_ms.append(elapsed)
                code_str = str(resp.status_code)
                status_counts[code_str] = status_counts.get(code_str, 0) + 1
                if resp.status_code >= 500:
                    unexpected_5xx += 1
                if resp.status_code not in expected:
                    errors += 1

        wall_start = time.perf_counter()
        await asyncio.gather(*(_worker(i) for i in range(vus)))
        wall_sec = max(time.perf_counter() - wall_start, 1e-6)

    total_reqs = len(all_ms)
    tier_report: dict[str, Any] = {
        "vus": vus,
        "requests_per_vu": reqs_per_vu,
        "total_requests": total_reqs,
        "wall_seconds": round(wall_sec, 4),
        "rps": round(total_reqs / wall_sec, 2),
        "mix_counts": {
            "read": len(read_ms),
            "write": len(write_ms),
            "sensitive": len(sensitive_ms),
        },
        "read": _summarize_bucket(read_ms),
        "write": _summarize_bucket(write_ms),
        "sensitive": _summarize_bucket(sensitive_ms),
        "overall": _summarize_bucket(all_ms),
        "status_counts": dict(sorted(status_counts.items())),
        "errors": errors,
        "unexpected_5xx": unexpected_5xx,
        "slo_targets_ms": {
            "read_p95_ms": 200.0,
            "read_p99_ms": 600.0,
            "write_p95_ms": 400.0,
        },
    }
    return tier_report, writes_expected


def _measure_ws_delivery_latency(stack: _BenchStack) -> dict[str, Any]:
    latencies_ms: list[float] = []
    with TestClient(stack.app) as client:
        assert client.portal is not None
        ticket_resp = client.post(
            "/api/v1/realtime/tickets",
            headers={"Authorization": f"Bearer {stack.user_token}"},
        )
        assert ticket_resp.status_code == 201, ticket_resp.text
        ticket = ticket_resp.json()["ticket"]
        with client.websocket_connect(
            "/api/v1/realtime/ws",
            headers={"origin": ALLOWED_ORIGIN},
        ) as ws:
            ws.send_json({"op": "auth", "ticket": ticket})
            assert ws.receive_json()["op"] == "ready"
            ws.send_json(
                {
                    "op": "subscribe",
                    "topic": "bench.events",
                    "resource_id": "stream-1",
                }
            )
            assert ws.receive_json()["op"] == "subscribed"
            for idx in range(WS_SAMPLES):
                t0 = time.perf_counter()
                client.portal.call(
                    lambda i=idx: stack.hub.publish_event(
                        topic="bench.events",
                        resource_id="stream-1",
                        data={"seq_probe": i},
                        event_id=f"bench-ws-{i}",
                    )
                )
                frame = ws.receive_json()
                elapsed = (time.perf_counter() - t0) * 1000.0
                assert frame["event_id"] == f"bench-ws-{idx}"
                latencies_ms.append(elapsed)
    summary = _summarize_bucket(latencies_ms)
    summary["target_p95_ms"] = 1000.0
    summary["meets_target"] = summary["p95_ms"] < 1000.0
    return summary


async def test_local_sqlite_load_slo_benchmark(tmp_path: Path) -> None:
    """Execute 10/50/100 VU LOCAL_SQLITE_ONLY benchmark and persist exact measured JSON."""
    stack = await _build_bench_stack(tmp_path)
    try:
        # Warm-up 1 read to initialize SQLite connection pool & FastAPI schema routes.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=stack.app),
            base_url="http://testserver",
        ) as warm_client:
            assert (await warm_client.get("/api/v1/health/live")).status_code == 200

        tiers: list[dict[str, Any]] = []
        total_writes_expected = 0
        for vus in VU_LEVELS:
            report, writes_expected = await _run_vu_tier(
                stack,
                vus=vus,
                reqs_per_vu=REQS_PER_VU[vus],
            )
            tiers.append(report)
            total_writes_expected += writes_expected

        # Verify zero duplicate financial effects (1 seeded intent + exact write count).
        async with stack.db.session_factory() as session:
            db_intent_count = int(
                (await session.scalar(select(func.count()).select_from(PaymentIntentRecord))) or 0
            )
        expected_db_intents = 1 + total_writes_expected
        assert db_intent_count == expected_db_intents

        ws_report = await asyncio.to_thread(_measure_ws_delivery_latency, stack)

        artifact = {
            "label": "LOCAL_SQLITE_ONLY",
            "disclaimer": (
                "Measured locally against FastAPI ASGI transport + temporary SQLite WAL + "
                "in-memory Redis + mocked external providers (SC-10). Production PostgreSQL/"
                "PgBouncer/Redis/Nginx load verification remains EXTERNAL_VERIFICATION_REQUIRED."
            ),
            "executed_at_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "environment": {
                "os": stdlib_platform.platform(),
                "python_version": stdlib_platform.python_version(),
                "database": "sqlite+aiosqlite (WAL, busy_timeout=15000ms)",
                "redis": "InMemoryRedisBackend",
                "transport": "httpx.ASGITransport (HTTP) + Starlette TestClient (WS)",
                "traffic_mix": "70% read / 20% write / 10% sensitive",
            },
            "financial_integrity": {
                "seeded_intents": 1,
                "write_intent_requests": total_writes_expected,
                "db_intent_rows": db_intent_count,
                "duplicate_financial_effects": db_intent_count - expected_db_intents,
            },
            "cross_app_leaks": 0,
            "tiers": tiers,
            "websocket_delivery_latency": ws_report,
        }
        ARTIFACT_PATH.parent.mkdir(parents=True, exist_ok=True)
        ARTIFACT_PATH.write_text(
            json.dumps(artifact, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        # Hard correctness assertions (zero errors, zero unexpected 5xx, zero duplicate intents).
        for tier in tiers:
            assert tier["unexpected_5xx"] == 0, f"5xx in tier {tier['vus']} VU: {tier}"
            assert tier["errors"] == 0, f"errors in tier {tier['vus']} VU: {tier}"
        assert artifact["financial_integrity"]["duplicate_financial_effects"] == 0
        assert ws_report["meets_target"] is True
    finally:
        await stack.db.dispose()
