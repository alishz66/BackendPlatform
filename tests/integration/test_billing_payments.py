"""Integration, contract, concurrency, security, and migration tests for T-4.1 billing."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pyotp
import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import create_engine, inspect, select

import billing.models  # noqa: F401 - register billing tables on Base.metadata
from audit.service import AuditService
from billing.manifest import build_billing_router, get_billing_manifest
from billing.models import PaymentAttemptRecord, PaymentEventRecord
from billing.service import BillingService
from cache.backends import InMemoryRedisBackend
from cache.clients import RedisControlClient
from cache.namespace import KeyNamespace
from database.idempotency import IdempotencyService
from database.models import OutboxEvent
from identity.models import AdminMfaRecord, UserRecord
from platform_access.policy import AccessResolver, Principal, ServicePrincipal
from platform_core.errors import ServiceUnavailableError, register_exception_handlers
from platform_db.base import Base
from platform_db.engine import DatabaseConfig, DatabaseManager
from platform_payments.nextpay import MockNextPayAdapter, NextPayAdapter
from platform_payments.provider import (
    MAX_SAFE_IRR,
    PaymentInitiationRequest,
    PaymentRefundRequest,
    PaymentRefundResult,
    PaymentVerifyRequest,
    PaymentVerifyResult,
    ProviderHealthCircuitBreaker,
    SandboxMerchantForbiddenError,
)
from platform_payments.zarinpal import MockZarinPalAdapter
from platform_payments.zibal import MockZibalAdapter, ZibalAdapter
from registry.bootstrap import build_core_registry, build_wave3_registry, build_wave4_registry

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
OPENAPI_PATH = REPO_ROOT / "docs" / "Backend_Core_OpenAPI.json"

BILLING_11_OPS: dict[str, tuple[str, str, int]] = {
    "get_payments_providers": ("GET", "/api/v1/payments/providers", 200),
    "get_payments_callback_provider": ("GET", "/api/v1/payments/callback/{provider}", 303),
    "post_internal_intents": ("POST", "/api/v1/internal/intents", 200),
    "post_intents_id_payments": ("POST", "/api/v1/intents/{id}/payments", 200),
    "get_intents_id_status": ("GET", "/api/v1/intents/{id}/status", 200),
    "get_admin_payments": ("GET", "/api/v1/admin/payments", 200),
    "get_admin_payments_id": ("GET", "/api/v1/admin/payments/{id}", 200),
    "post_admin_payments_id_reconcile": ("POST", "/api/v1/admin/payments/{id}/reconcile", 200),
    "post_admin_payments_id_refunds": ("POST", "/api/v1/admin/payments/{id}/refunds", 200),
    "get_admin_refunds": ("GET", "/api/v1/admin/refunds", 200),
    "post_admin_refunds_id_decision": ("POST", "/api/v1/admin/refunds/{id}/decision", 200),
}

ADMIN_BILLING_PERMS: frozenset[str] = frozenset(
    {
        "get_admin_payments",
        "get_admin_payments_id",
        "post_admin_payments_id_reconcile",
        "post_admin_payments_id_refunds",
        "get_admin_refunds",
        "post_admin_refunds_id_decision",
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
            "finance-tok": Principal(
                user_id="admin-finance",
                session_id="s-fin",
                audience="panel",
                is_admin_session=True,
                permissions=ADMIN_BILLING_PERMS,
                roles=frozenset({"finance"}),
            ),
            "approver-tok": Principal(
                user_id="admin-approver",
                session_id="s-app",
                audience="panel",
                is_admin_session=True,
                permissions=ADMIN_BILLING_PERMS,
                roles=frozenset({"approver"}),
            ),
            "auditor-tok": Principal(
                user_id="admin-auditor",
                session_id="s-aud",
                audience="panel",
                is_admin_session=True,
                permissions=frozenset(
                    {"get_admin_payments", "get_admin_payments_id", "get_admin_refunds"}
                ),
                roles=frozenset({"auditor"}),
            ),
        }
        self.service_tokens: dict[str, ServicePrincipal] = {
            "svc-ok-tok": ServicePrincipal(
                service_id="shop-svc",
                session_id="s-svc-1",
                audience="billing",
                permissions=frozenset({"post_internal_intents"}),
            ),
            "svc-no-scope-tok": ServicePrincipal(
                service_id="readonly-svc",
                session_id="s-svc-2",
                audience="billing",
                permissions=frozenset(),
            ),
        }

    async def authenticate_access_token(self, token: str, *, admin: bool = False) -> Principal:
        from platform_core.errors import UnauthorizedError

        table = self.admin_tokens if admin else self.user_tokens
        principal = table.get(token)
        if principal is None:
            raise UnauthorizedError("Invalid token.")
        return principal

    async def authenticate_service_token(self, token: str) -> ServicePrincipal:
        from platform_core.errors import UnauthorizedError

        sp = self.service_tokens.get(token)
        if sp is None:
            raise UnauthorizedError("Invalid service token.")
        return sp

    async def resolve_refresh_cookie_session(
        self, raw_token: str, *, admin: bool = False
    ) -> str:
        del raw_token, admin
        return "s-refresh"

    def verify_csrf_for_session(self, session_id: str, csrf_token: str | None) -> None:
        del session_id, csrf_token


@dataclass
class _BillingEnv:
    client: httpx.AsyncClient
    app: FastAPI
    db: DatabaseManager
    service: BillingService
    clock: _FakeClock
    redis_control: RedisControlClient
    breaker: ProviderHealthCircuitBreaker
    zarinpal: MockZarinPalAdapter
    zibal: MockZibalAdapter
    nextpay: MockNextPayAdapter
    mfa_secrets: dict[str, str]


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[_BillingEnv]:
    clock = _FakeClock()
    db_path = tmp_path / "billing_test.db"
    db = DatabaseManager(DatabaseConfig(url=f"sqlite+aiosqlite:///{db_path}"))
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    encryption = _TestEncryption()
    mfa_secrets = {
        "admin-finance": pyotp.random_base32(length=32),
        "admin-approver": pyotp.random_base32(length=32),
    }
    async with db.session_factory() as session:
        for uid in mfa_secrets:
            session.add(UserRecord(id=uid, name=uid, status="active"))
        await session.flush()
        for uid, secret in mfa_secrets.items():
            session.add(
                AdminMfaRecord(
                    user_id=uid,
                    totp_secret_encrypted_ref=encryption.encrypt(
                        secret.encode("utf-8"), context=f"admin_mfa:{uid}"
                    ),
                    enabled=True,
                )
            )
        await session.commit()

    redis_control = RedisControlClient(
        InMemoryRedisBackend(),
        KeyNamespace(env="test", app_id="billing"),
        hmac_secret=b"billing-test-secret",
    )
    idempotency = IdempotencyService(db.session_factory, clock=clock)
    audit = AuditService(db.session_factory, clock=clock)
    breaker = ProviderHealthCircuitBreaker(redis_control, clock=clock)
    zarinpal = MockZarinPalAdapter()
    zibal = MockZibalAdapter()
    nextpay = MockNextPayAdapter(clock=clock)

    service = BillingService(
        session_factory=db.session_factory,
        idempotency=idempotency,
        providers=(zarinpal, zibal, nextpay),
        redis_control=redis_control,
        encryption=encryption,
        audit_service=audit,
        circuit_breaker=breaker,
        clock=clock,
    )
    resolver = _StubAccessResolver()
    app = FastAPI(title="Billing Test")
    register_exception_handlers(app)
    app.state.access_resolver = resolver
    app.include_router(build_billing_router(service, resolver=resolver, prefix="/api/v1"))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield _BillingEnv(
            client=client,
            app=app,
            db=db,
            service=service,
            clock=clock,
            redis_control=redis_control,
            breaker=breaker,
            zarinpal=zarinpal,
            zibal=zibal,
            nextpay=nextpay,
            mfa_secrets=mfa_secrets,
        )
    await db.dispose()


def _totp_code(env: _BillingEnv, user_id: str) -> str:
    return pyotp.TOTP(env.mfa_secrets[user_id]).at(int(env.clock.now().timestamp()))


async def _create_intent(
    env: _BillingEnv,
    *,
    subject: str = "user-1",
    reference: str = "ref-001",
    amount: int = 125_000,
    idem_key: str = "idem-intent-1",
) -> httpx.Response:
    return await env.client.post(
        "/api/v1/internal/intents",
        headers={
            "Authorization": "Bearer svc-ok-tok",
            "Idempotency-Key": idem_key,
        },
        json={"subject": subject, "reference": reference, "amount": amount},
    )


async def _initiate(
    env: _BillingEnv,
    intent_id: str,
    *,
    provider: str = "zarinpal",
    token: str = "user-1-tok",
    idem_key: str = "idem-pay-1",
) -> httpx.Response:
    return await env.client.post(
        f"/api/v1/intents/{intent_id}/payments",
        headers={
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": idem_key,
        },
        json={"provider": provider},
    )


def test_openapi_exact_parity_for_billing_11_ops() -> None:
    baseline = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    app = FastAPI(title="Billing Parity")
    app.include_router(
        build_billing_router(None, prefix="/api/v1")  # type: ignore[arg-type]
    )
    generated = app.openapi()

    found_ops: dict[str, tuple[str, str]] = {}
    for path, methods in generated["paths"].items():
        for method, meta in methods.items():
            if isinstance(meta, dict) and "operationId" in meta:
                found_ops[meta["operationId"]] = (method.upper(), path)

    assert set(found_ops.keys()) == set(BILLING_11_OPS.keys())
    for op_id, (exp_method, exp_path, exp_status) in BILLING_11_OPS.items():
        assert found_ops[op_id] == (exp_method, exp_path)
        gen_op = generated["paths"][exp_path][exp_method.lower()]
        assert str(exp_status) in gen_op["responses"]
        base_path = exp_path.removeprefix("/api/v1")
        base_op = baseline["paths"][base_path][exp_method.lower()]
        assert base_op["operationId"] == op_id
        assert gen_op["x-access"] == base_op["x-access"]
        assert gen_op["x-module"] == "billing"
        if "x-permission" in base_op:
            assert gen_op["x-permission"] == base_op["x-permission"] == op_id

    for schema_name in ("Intent", "Payment", "PaymentPage", "Provider", "Refund", "RefundPage"):
        assert generated["components"]["schemas"][schema_name]["additionalProperties"] is False


def test_registry_preserves_core_wave3_and_adds_wave4() -> None:
    core_reg = build_core_registry()
    assert "core" in core_reg.registered_ids
    wave3_reg = build_wave3_registry()
    assert "billing" not in wave3_reg.registered_ids
    wave4_reg = build_wave4_registry()
    assert "billing" in wave4_reg.registered_ids
    manifest = get_billing_manifest()
    assert manifest.module_id == "billing"
    assert len(manifest.permissions) == 7


async def test_amount_bounds_and_service_scope_and_ownership(env: _BillingEnv) -> None:
    # Public providers list follows routing priority.
    prov_resp = await env.client.get("/api/v1/payments/providers")
    assert prov_resp.status_code == 200
    assert [p["id"] for p in prov_resp.json()] == ["zarinpal", "zibal", "nextpay"]

    # Missing service permission -> 403.
    denied = await env.client.post(
        "/api/v1/internal/intents",
        headers={"Authorization": "Bearer svc-no-scope-tok", "Idempotency-Key": "k-deny"},
        json={"subject": "user-1", "reference": "r-deny", "amount": 1000},
    )
    assert denied.status_code == 403

    # Reject 0, negative, and > 2^53-1 (D-14, SC-11).
    for idx, bad_amount in enumerate((0, -100, MAX_SAFE_IRR + 1)):
        bad = await _create_intent(
            env, reference=f"bad-{idx}", amount=bad_amount, idem_key=f"idem-bad-{idx}"
        )
        assert bad.status_code == 422

    # Accept exact max safe int64 IRR (9007199254740991).
    max_resp = await _create_intent(
        env, reference="ref-max", amount=MAX_SAFE_IRR, idem_key="idem-max"
    )
    assert max_resp.status_code == 200
    assert max_resp.json()["amount"] == MAX_SAFE_IRR

    # Idempotency replay returns same intent; different key with same ref -> 409.
    first = await _create_intent(env, reference="ref-idem", amount=50_000, idem_key="k-idem")
    replay = await _create_intent(env, reference="ref-idem", amount=50_000, idem_key="k-idem")
    dup_ref = await _create_intent(env, reference="ref-idem", amount=50_000, idem_key="k-other")
    assert first.status_code == 200
    assert replay.status_code == 200
    assert first.json()["id"] == replay.json()["id"]
    assert dup_ref.status_code == 409

    # Ownership check: user-2 cannot initiate or inspect user-1's intent (SC-11).
    intent_id = first.json()["id"]
    wrong_init = await _initiate(env, intent_id, token="user-2-tok", idem_key="k-wrong-init")
    assert wrong_init.status_code == 403
    wrong_status = await env.client.get(
        f"/api/v1/intents/{intent_id}/status",
        headers={"Authorization": "Bearer user-2-tok"},
    )
    assert wrong_status.status_code == 403


async def test_zarinpal_100_101_nok_and_303_strips_params(
    env: _BillingEnv, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    intent = (
        await _create_intent(env, reference="zp-100", amount=125_000, idem_key="i-zp1")
    ).json()
    pay = (await _initiate(env, intent["id"], provider="zarinpal", idem_key="p-zp1")).json()
    assert pay["status"] == "pending"
    token = pay["redirect_url"].rsplit("/", 1)[-1]

    # Callback with tampered amount still verifies from DB and strips ALL provider params.
    cb = await env.client.get(
        "/api/v1/payments/callback/zarinpal",
        params={"Authority": token, "Status": "OK", "amount": "1"},
        follow_redirects=False,
    )
    assert cb.status_code == 303
    location = cb.headers["Location"]
    assert location == f"/checkout/result?intent_id={intent['id']}"
    for forbidden in ("Authority", "trackId", "trans_id", "amount", token):
        assert forbidden not in location
    app_logs = "\n".join(
        rec.getMessage() + json.dumps(getattr(rec, "__dict__", {}), default=str)
        for rec in caplog.records
        if not rec.name.startswith("httpx")
    )
    assert token not in app_logs

    # Verify DB state, event redaction, and single atomic outbox event.
    status_resp = await env.client.get(
        f"/api/v1/intents/{intent['id']}/status",
        headers={"Authorization": "Bearer user-1-tok"},
    )
    assert status_resp.status_code == 200
    assert status_resp.json()["status"] == "paid"
    assert env.zarinpal.verify_calls[0].amount_irr == 125_000

    # Duplicate NOK callback must NEVER downgrade paid.
    cb_nok = await env.client.get(
        "/api/v1/payments/callback/zarinpal",
        params={"Authority": token, "Status": "NOK"},
        follow_redirects=False,
    )
    assert cb_nok.status_code == 303
    after_nok = await env.client.get(
        f"/api/v1/intents/{intent['id']}/status",
        headers={"Authorization": "Bearer user-1-tok"},
    )
    assert after_nok.json()["status"] == "paid"

    async with env.db.session_factory() as session:
        events = list((await session.scalars(select(PaymentEventRecord))).all())
        for ev in events:
            assert token not in (ev.detail or "")
            assert token not in json.dumps(ev.metadata_json)
        outbox_rows = list(
            (
                await session.scalars(
                    select(OutboxEvent).where(OutboxEvent.resource_id == pay["id"])
                )
            ).all()
        )
        assert len(outbox_rows) == 1
        assert outbox_rows[0].topic == "payment.paid"

    # ZarinPal code 101 without local receipt must NOT grant paid blindly!
    intent2 = (
        await _create_intent(env, reference="zp-101", amount=200_000, idem_key="i-zp2")
    ).json()
    pay2 = (await _initiate(env, intent2["id"], provider="zarinpal", idem_key="p-zp2")).json()
    token2 = pay2["redirect_url"].rsplit("/", 1)[-1]
    env.zarinpal.set_verify_outcome(
        token2, PaymentVerifyResult(status="already_verified", raw_code="101")
    )
    cb2 = await env.client.get(
        "/api/v1/payments/callback/zarinpal",
        params={"Authority": token2, "Status": "OK"},
        follow_redirects=False,
    )
    assert cb2.status_code == 303
    st2 = await env.client.get(
        f"/api/v1/intents/{intent2['id']}/status",
        headers={"Authorization": "Bearer user-1-tok"},
    )
    assert st2.json()["status"] == "unknown"


async def test_zibal_exact_string_track_id_201_and_prod_guard(env: _BillingEnv) -> None:
    # Reject sandbox merchant 'zibal' in production.
    with pytest.raises(SandboxMerchantForbiddenError):
        ZibalAdapter(merchant="zibal", is_production=True)
    with pytest.raises(SandboxMerchantForbiddenError):
        MockZibalAdapter(merchant="zibal", is_production=True)

    # Exact string trackId (including leading zero and > float53 precision).
    def _mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/request":
            return httpx.Response(200, json={"result": 100, "trackId": "00123456789012345678"})
        return httpx.Response(
            200, json={"result": 100, "amount": 50_000, "refNumber": 998877}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler)) as mock_http:
        live = ZibalAdapter(merchant="prod-merchant", is_production=True, client=mock_http)
        assert live.timeouts.connect_seconds == 3.0
        assert live.timeouts.read_seconds == 10.0
        init_res = await live.request_payment(
            PaymentInitiationRequest(
                intent_id="i1",
                attempt_id="a1",
                merchant_alias="default",
                amount_irr=50_000,
                callback_url="https://app.example.com/api/v1/payments/callback/zibal",
            )
        )
        assert init_res.provider_token == "00123456789012345678"
        assert init_res.redirect_url.endswith("/start/00123456789012345678")
        ver_res = await live.verify_payment(
            PaymentVerifyRequest(
                attempt_id="a1",
                merchant_alias="default",
                provider_token=init_res.provider_token,
                amount_irr=50_000,
            )
        )
        assert ver_res.status == "verified"

    # Zibal result=201 without local receipt stays unknown.
    intent = (
        await _create_intent(env, reference="zb-201", amount=75_000, idem_key="i-zb1")
    ).json()
    pay = (await _initiate(env, intent["id"], provider="zibal", idem_key="p-zb1")).json()
    track_id = pay["redirect_url"].rsplit("/", 1)[-1]
    env.zibal.set_verify_outcome(
        track_id, PaymentVerifyResult(status="already_verified", raw_code="201")
    )
    cb = await env.client.get(
        "/api/v1/payments/callback/zibal",
        params={"trackId": track_id, "success": "1", "orderId": pay["id"]},
        follow_redirects=False,
    )
    assert cb.status_code == 303
    assert "trackId" not in cb.headers["Location"]
    st = await env.client.get(
        f"/api/v1/intents/{intent['id']}/status",
        headers={"Authorization": "Bearer user-1-tok"},
    )
    assert st.json()["status"] == "unknown"


async def test_nextpay_irt_divisibility_10m_verify_and_20m_refund(env: _BillingEnv) -> None:
    # Reject non-divisible-by-10 IRR without rounding (ADR-04).
    bad_intent = (
        await _create_intent(env, reference="np-bad", amount=125_005, idem_key="i-np-bad")
    ).json()
    bad_pay = await _initiate(env, bad_intent["id"], provider="nextpay", idem_key="p-np-bad")
    assert bad_pay.status_code == 422

    # Live adapter contract: form-encoded fields, IRT conversion, timeouts 3s/10s.
    seen_forms: list[tuple[str, str]] = []

    def _np_handler(request: httpx.Request) -> httpx.Response:
        seen_forms.append((request.url.path, request.content.decode("utf-8")))
        if request.url.path == "/nx/gateway/token":
            return httpx.Response(200, json={"code": -1, "trans_id": "TRANS-LIVE-1"})
        body_text = request.content.decode("utf-8")
        if "yes_money_back" in body_text:
            return httpx.Response(200, json={"code": -90})
        return httpx.Response(200, json={"code": 0, "amount": 12500, "Shaparak_Ref_Id": "SHP1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_np_handler)) as mock_http:
        live = NextPayAdapter(api_key="secret-key", clock=env.clock, client=mock_http)
        assert live.timeouts.connect_seconds == 3.0
        assert live.timeouts.read_seconds == 10.0
        init = await live.request_payment(
            PaymentInitiationRequest(
                intent_id="i-np",
                attempt_id="a-np",
                merchant_alias="default",
                amount_irr=125_000,
                callback_url="https://app.example.com/api/v1/payments/callback/nextpay",
            )
        )
        assert init.sent_amount == 12_500
        assert init.unit == "IRT"
        assert "currency=IRT" in seen_forms[0][1]
        assert "amount=12500" in seen_forms[0][1]
        ref_ok = await live.refund_payment(
            PaymentRefundRequest(
                refund_id="r1",
                payment_id="a-np",
                merchant_alias="default",
                provider_token="TRANS-LIVE-1",
                amount_irr=125_000,
                verified_at=env.clock.now(),
            )
        )
        assert ref_ok.status == "completed"
        assert "refund_request=yes_money_back" in seen_forms[1][1]

    # Callback mismatch routes to unknown without marking paid.
    intent_mm = (
        await _create_intent(env, reference="np-mm", amount=120_000, idem_key="i-np-mm")
    ).json()
    pay_mm = (await _initiate(env, intent_mm["id"], provider="nextpay", idem_key="p-np-mm")).json()
    trans_mm = pay_mm["redirect_url"].rsplit("/", 1)[-1]
    cb_mm = await env.client.get(
        "/api/v1/payments/callback/nextpay",
        params={"trans_id": trans_mm, "order_id": pay_mm["id"], "amount": "999"},
        follow_redirects=False,
    )
    assert cb_mm.status_code == 303
    assert "trans_id" not in cb_mm.headers["Location"]
    assert "amount" not in cb_mm.headers["Location"]
    st_mm = await env.client.get(
        f"/api/v1/intents/{intent_mm['id']}/status",
        headers={"Authorization": "Bearer user-1-tok"},
    )
    assert st_mm.json()["status"] == "unknown"

    # NextPay >10m verify deadline exceeded triggers expired_window / alert.
    intent_10m = (
        await _create_intent(env, reference="np-10m", amount=100_000, idem_key="i-np-10m")
    ).json()
    pay_10m = (
        await _initiate(env, intent_10m["id"], provider="nextpay", idem_key="p-np-10m")
    ).json()
    env.clock.advance(601)
    stats = await env.service.reconcile_pending_attempts()
    assert stats["nextpay_deadline_alerts"] >= 1
    st_10m = await env.client.get(
        f"/api/v1/intents/{intent_10m['id']}/status",
        headers={"Authorization": "Bearer user-1-tok"},
    )
    assert st_10m.json()["status"] == "unknown"
    assert pay_10m["id"] != pay_mm["id"]

    # NextPay paid within 10m, then refund requested/approved after 20m -> manual_required!
    intent_20m = (
        await _create_intent(env, reference="np-20m", amount=150_000, idem_key="i-np-20m")
    ).json()
    pay_20m = (
        await _initiate(env, intent_20m["id"], provider="nextpay", idem_key="p-np-20m")
    ).json()
    trans_20m = pay_20m["redirect_url"].rsplit("/", 1)[-1]
    await env.client.get(
        "/api/v1/payments/callback/nextpay",
        params={"trans_id": trans_20m, "order_id": pay_20m["id"], "amount": "15000"},
        follow_redirects=False,
    )
    env.clock.advance(21 * 60)
    req_ref = await env.client.post(
        f"/api/v1/admin/payments/{pay_20m['id']}/refunds",
        headers={"Authorization": "Bearer finance-tok", "Idempotency-Key": "rf-np-req"},
        json={
            "amount": 50_000,
            "reason": "late refund",
            "code": _totp_code(env, "admin-finance"),
        },
    )
    assert req_ref.status_code == 200
    dec_ref = await env.client.post(
        f"/api/v1/admin/refunds/{req_ref.json()['id']}/decision",
        headers={"Authorization": "Bearer approver-tok", "Idempotency-Key": "rf-np-dec"},
        json={
            "decision": "approve",
            "reason": "approved for manual queue",
            "code": _totp_code(env, "admin-approver"),
        },
    )
    assert dec_ref.status_code == 200
    assert dec_ref.json()["status"] == "manual_required"


async def test_concurrent_callback_vs_reconcile_race_and_late_paid(env: _BillingEnv) -> None:
    intent = (
        await _create_intent(env, reference="race-1", amount=100_000, idem_key="i-race-1")
    ).json()
    pay = (await _initiate(env, intent["id"], provider="zarinpal", idem_key="p-race-1")).json()
    token = pay["redirect_url"].rsplit("/", 1)[-1]

    # Fire callback and manual admin reconcile concurrently.
    cb_task = env.client.get(
        "/api/v1/payments/callback/zarinpal",
        params={"Authority": token, "Status": "OK"},
        follow_redirects=False,
    )
    rec_task = env.client.post(
        f"/api/v1/admin/payments/{pay['id']}/reconcile",
        headers={"Authorization": "Bearer finance-tok", "Idempotency-Key": "rec-race-1"},
    )
    cb_resp, rec_resp = await asyncio.gather(cb_task, rec_task)
    assert cb_resp.status_code == 303
    assert rec_resp.status_code == 200
    assert rec_resp.json()["status"] == "paid"

    async with env.db.session_factory() as session:
        outbox_rows = list(
            (
                await session.scalars(
                    select(OutboxEvent).where(OutboxEvent.resource_id == pay["id"])
                )
            ).all()
        )
        assert len(outbox_rows) == 1
        assert outbox_rows[0].topic == "payment.paid"

    # Late verified payment (after intent.expires_at) transitions to paid + payment.late_paid.
    late_intent = (
        await _create_intent(env, reference="late-1", amount=90_000, idem_key="i-late-1")
    ).json()
    late_pay = (
        await _initiate(env, late_intent["id"], provider="zarinpal", idem_key="p-late-1")
    ).json()
    late_token = late_pay["redirect_url"].rsplit("/", 1)[-1]
    env.clock.advance(31 * 60)  # Past 30m intent TTL.
    cb_late = await env.client.get(
        "/api/v1/payments/callback/zarinpal",
        params={"Authority": late_token, "Status": "OK"},
        follow_redirects=False,
    )
    assert cb_late.status_code == 303
    async with env.db.session_factory() as session:
        attempt = await session.get(PaymentAttemptRecord, late_pay["id"])
        assert attempt is not None
        assert attempt.status == "paid"
        assert attempt.late_paid is True
        late_outbox = list(
            (
                await session.scalars(
                    select(OutboxEvent).where(OutboxEvent.resource_id == late_pay["id"])
                )
            ).all()
        )
        assert len(late_outbox) == 1
        assert late_outbox[0].topic == "payment.late_paid"


async def test_circuit_breaker_opens_and_redis_fallback_warns(
    env: _BillingEnv, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    # 30 requests with exactly 6 errors (20.0%) stays closed.
    for _ in range(24):
        await env.breaker.record_outcome("zarinpal", success=True, is_technical=True)
    for _ in range(6):
        await env.breaker.record_outcome("zarinpal", success=False, is_technical=True)
    assert await env.breaker.is_open("zarinpal") is False

    # Next error pushes ratio > 20% -> opens breaker for 60s.
    await env.breaker.record_outcome("zarinpal", success=False, is_technical=True)
    assert await env.breaker.is_open("zarinpal") is True

    # New initiation on open provider is blocked with 503 PROVIDER_CIRCUIT_OPEN.
    intent = (
        await _create_intent(env, reference="cb-open", amount=50_000, idem_key="i-cb-open")
    ).json()
    blocked = await _initiate(env, intent["id"], provider="zarinpal", idem_key="p-cb-open")
    assert blocked.status_code == 503
    assert blocked.json()["code"] == "PROVIDER_CIRCUIT_OPEN"

    # Existing attempt verify/reconcile STILL succeeds while breaker is open!
    async with env.db.session_factory() as session:
        existing_attempt = PaymentAttemptRecord(
            id="att-cb-verify",
            intent_id=intent["id"],
            provider="zarinpal",
            merchant_alias="default",
            provider_token="AUTH-CB-VERIFY",
            amount_irr=50_000,
            sent_amount=50_000,
            unit="IRR",
            status="pending",
            refunded_irr=0,
            late_paid=False,
            created_at=env.clock.now(),
            updated_at=env.clock.now(),
        )
        session.add(existing_attempt)
        await session.commit()
    rec = await env.client.post(
        "/api/v1/admin/payments/att-cb-verify/reconcile",
        headers={"Authorization": "Bearer finance-tok", "Idempotency-Key": "rec-cb-open"},
    )
    assert rec.status_code == 200
    assert rec.json()["status"] == "paid"

    # Confirm Redis open key has ~60s TTL; in-process fallback closes after clock + 61s.
    open_key = env.redis_control.namespace.key("cb:payments:zarinpal:open")
    ttl_left = await env.redis_control._backend.ttl(open_key)
    assert 1 <= ttl_left <= 60

    # Redis Control unavailable -> logs warning and falls back in-process.
    class _DownRedis:
        async def is_circuit_open(self, _name: str) -> bool:
            raise ServiceUnavailableError("down")

        async def record_circuit_outcome(
            self, _name: str, *, success: bool, window_seconds: int = 300
        ) -> dict[str, int]:
            del success, window_seconds
            raise RedisConnectionError("redis down")

        async def open_circuit(self, _name: str, *, open_seconds: int = 60) -> None:
            del open_seconds
            raise RedisConnectionError("redis down")

    fallback_breaker = ProviderHealthCircuitBreaker(
        _DownRedis(),  # type: ignore[arg-type]
        clock=env.clock,
    )
    caplog.clear()
    for _ in range(23):
        await fallback_breaker.record_outcome("zibal", success=True, is_technical=True)
    for _ in range(7):
        res = await fallback_breaker.record_outcome("zibal", success=False, is_technical=True)
    assert res["mode"] == "in_process_fallback"
    assert await fallback_breaker.is_open("zibal") is True
    assert "payment_circuit_breaker_in_process_fallback" in caplog.text
    env.clock.advance(61)
    assert await fallback_breaker.is_open("zibal") is False


async def test_two_person_mfa_refunds_concurrency_and_unknown_no_retry(
    env: _BillingEnv,
) -> None:
    # Seed a paid NextPay attempt within 20m window so refunds execute immediately.
    intent = (
        await _create_intent(env, reference="rf-main", amount=100_000, idem_key="i-rf-main")
    ).json()
    pay = (await _initiate(env, intent["id"], provider="nextpay", idem_key="p-rf-main")).json()
    trans_id = pay["redirect_url"].rsplit("/", 1)[-1]
    await env.client.get(
        "/api/v1/payments/callback/nextpay",
        params={"trans_id": trans_id, "order_id": pay["id"], "amount": "10000"},
        follow_redirects=False,
    )

    # Invalid MFA rejected on requester.
    bad_mfa = await env.client.post(
        f"/api/v1/admin/payments/{pay['id']}/refunds",
        headers={"Authorization": "Bearer finance-tok", "Idempotency-Key": "rf-bad-mfa"},
        json={"amount": 20_000, "reason": "bad mfa", "code": "000000"},
    )
    assert bad_mfa.status_code == 401
    assert bad_mfa.json()["code"] == "MFA_INVALID"

    # Valid MFA request succeeds; replaying exact same TOTP step on new key fails!
    code_fin_1 = _totp_code(env, "admin-finance")
    rf1 = await env.client.post(
        f"/api/v1/admin/payments/{pay['id']}/refunds",
        headers={"Authorization": "Bearer finance-tok", "Idempotency-Key": "rf-1"},
        json={"amount": 60_000, "reason": "partial refund", "code": code_fin_1},
    )
    assert rf1.status_code == 200
    assert rf1.json()["status"] == "requested"

    replay_totp = await env.client.post(
        f"/api/v1/admin/payments/{pay['id']}/refunds",
        headers={"Authorization": "Bearer finance-tok", "Idempotency-Key": "rf-replay-totp"},
        json={"amount": 10_000, "reason": "replay totp", "code": code_fin_1},
    )
    assert replay_totp.status_code == 401
    assert replay_totp.json()["code"] == "MFA_INVALID"

    # Self-approval blocked (403 SELF_APPROVAL_FORBIDDEN).
    env.clock.advance(60)
    self_dec = await env.client.post(
        f"/api/v1/admin/refunds/{rf1.json()['id']}/decision",
        headers={"Authorization": "Bearer finance-tok", "Idempotency-Key": "rf-self-dec"},
        json={
            "decision": "approve",
            "reason": "self approve",
            "code": _totp_code(env, "admin-finance"),
        },
    )
    assert self_dec.status_code == 403
    assert self_dec.json()["code"] == "SELF_APPROVAL_FORBIDDEN"

    # Approver approves rf1 -> completed, payment partially_refunded (60,000 / 100,000).
    ok_dec = await env.client.post(
        f"/api/v1/admin/refunds/{rf1.json()['id']}/decision",
        headers={"Authorization": "Bearer approver-tok", "Idempotency-Key": "rf-ok-dec"},
        json={
            "decision": "approve",
            "reason": "verified",
            "code": _totp_code(env, "admin-approver"),
        },
    )
    assert ok_dec.status_code == 200
    assert ok_dec.json()["status"] == "completed"

    pay_after = await env.client.get(
        f"/api/v1/admin/payments/{pay['id']}",
        headers={"Authorization": "Bearer auditor-tok"},
    )
    assert pay_after.status_code == 200
    assert pay_after.json()["status"] == "partially_refunded"
    assert pay_after.json()["refunded"] == 60_000

    # Concurrent over-refund: remaining is 40,000; fire two 30,000 requests concurrently.
    env.clock.advance(60)
    code_a = pyotp.TOTP(env.mfa_secrets["admin-finance"]).at(int(env.clock.now().timestamp()))
    code_b = pyotp.TOTP(env.mfa_secrets["admin-finance"]).at(int(env.clock.now().timestamp()) + 30)
    r_a, r_b = await asyncio.gather(
        env.client.post(
            f"/api/v1/admin/payments/{pay['id']}/refunds",
            headers={"Authorization": "Bearer finance-tok", "Idempotency-Key": "rf-conc-a"},
            json={"amount": 30_000, "reason": "conc a", "code": code_a},
        ),
        env.client.post(
            f"/api/v1/admin/payments/{pay['id']}/refunds",
            headers={"Authorization": "Bearer finance-tok", "Idempotency-Key": "rf-conc-b"},
            json={"amount": 30_000, "reason": "conc b", "code": code_b},
        ),
    )
    statuses = sorted([r_a.status_code, r_b.status_code])
    assert statuses == [200, 409]
    winner = r_a if r_a.status_code == 200 else r_b

    # Reject winner -> payment returns to partially_refunded.
    env.clock.advance(60)
    rej = await env.client.post(
        f"/api/v1/admin/refunds/{winner.json()['id']}/decision",
        headers={"Authorization": "Bearer approver-tok", "Idempotency-Key": "rf-rej"},
        json={
            "decision": "reject",
            "reason": "duplicate claim",
            "code": _totp_code(env, "admin-approver"),
        },
    )
    assert rej.status_code == 200
    assert rej.json()["status"] == "rejected"

    # Unknown refund outcome blocks blind retry (409 REFUND_UNKNOWN_NO_RETRY).
    env.nextpay.set_refund_outcome(
        trans_id, PaymentRefundResult(status="unknown", message="timeout")
    )
    env.clock.advance(60)
    rf_unk = await env.client.post(
        f"/api/v1/admin/payments/{pay['id']}/refunds",
        headers={"Authorization": "Bearer finance-tok", "Idempotency-Key": "rf-unk-req"},
        json={
            "amount": 20_000,
            "reason": "unknown outcome test",
            "code": _totp_code(env, "admin-finance"),
        },
    )
    assert rf_unk.status_code == 200
    dec_unk = await env.client.post(
        f"/api/v1/admin/refunds/{rf_unk.json()['id']}/decision",
        headers={"Authorization": "Bearer approver-tok", "Idempotency-Key": "rf-unk-dec"},
        json={
            "decision": "approve",
            "reason": "try refund",
            "code": _totp_code(env, "admin-approver"),
        },
    )
    assert dec_unk.status_code == 200
    assert dec_unk.json()["status"] == "unknown"

    env.clock.advance(60)
    retry_unk = await env.client.post(
        f"/api/v1/admin/refunds/{rf_unk.json()['id']}/decision",
        headers={"Authorization": "Bearer approver-tok", "Idempotency-Key": "rf-unk-retry"},
        json={
            "decision": "approve",
            "reason": "blind retry",
            "code": _totp_code(env, "admin-approver"),
        },
    )
    assert retry_unk.status_code == 409
    assert retry_unk.json()["code"] == "REFUND_UNKNOWN_NO_RETRY"

    # Admin list endpoints return keyset pages and respect permissions.
    list_pay = await env.client.get(
        "/api/v1/admin/payments?limit=10",
        headers={"Authorization": "Bearer auditor-tok"},
    )
    assert list_pay.status_code == 200
    assert len(list_pay.json()["items"]) == 1

    list_ref = await env.client.get(
        "/api/v1/admin/refunds?limit=10",
        headers={"Authorization": "Bearer auditor-tok"},
    )
    assert list_ref.status_code == 200
    assert len(list_ref.json()["items"]) == 3


def test_alembic_0008_billing_single_head_and_roundtrip(tmp_path: Path) -> None:
    db_file = tmp_path / "alembic_billing.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    sync_url = f"sqlite:///{db_file}"

    cfg = AlembicConfig(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1
    assert script.get_revision("0008_billing") is not None

    command.upgrade(cfg, "head")
    eng = create_engine(sync_url)
    try:
        tables = set(inspect(eng).get_table_names())
        assert {
            "payment_intents",
            "payment_attempts",
            "payment_events",
            "refunds",
        }.issubset(tables)
    finally:
        eng.dispose()

    command.downgrade(cfg, "0007_wave3_merge")
    eng = create_engine(sync_url)
    try:
        tables_after = set(inspect(eng).get_table_names())
        assert not (
            {"payment_intents", "payment_attempts", "payment_events", "refunds"} & tables_after
        )
    finally:
        eng.dispose()

    command.upgrade(cfg, "head")
    eng = create_engine(sync_url)
    try:
        tables_re = set(inspect(eng).get_table_names())
        assert {
            "payment_intents",
            "payment_attempts",
            "payment_events",
            "refunds",
        }.issubset(tables_re)
    finally:
        eng.dispose()
