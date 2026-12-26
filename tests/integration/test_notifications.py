"""Integration tests for T-3.2: SMS.ir, SMTP TLS, templates, budgets, push gate, and OTP port."""

from __future__ import annotations

import asyncio
import json
import logging
import smtplib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from sqlalchemy import create_engine, inspect, select

from database.idempotency import IdempotencyService
from identity.config import OtpDeliveryPort
from identity.models import IdentityRecord, UserRecord
from notifications.manifest import get_notifications_manifest
from notifications.models import (
    EmailSuppressionRecord,
    NotificationRecord,
    hash_email_for_suppression,
)
from notifications.router import build_notifications_router
from notifications.schemas import (
    NotificationBudgetConfig,
    NotificationsConfig,
    RecipientContact,
)
from notifications.service import (
    DirectOtpDeliveryAdapter,
    NotificationService,
    SqlBounceSuppressionStore,
    SqlVerifiedRecipientAdapter,
)
from platform_access.policy import Principal, ServicePrincipal
from platform_core.errors import ServiceUnavailableError, register_exception_handlers
from platform_core.ports import NotificationsReadPort
from platform_db.engine import (
    DatabaseConfig,
    create_async_engine_from_config,
    create_session_factory,
)
from platform_notifications.smsir import (
    SMS_IR_VERIFY_URL,
    MockSmsAdapter,
    SandboxSmsAdapter,
    SmsIrAdapter,
    normalize_sms_ir_mobile,
)
from platform_notifications.smtp import (
    InMemoryBounceSuppressionStore,
    MockEmailAdapter,
    SandboxEmailAdapter,
    SmtpTlsAdapter,
    build_mime_message,
)
from platform_notifications.templates import (
    DEFAULT_TEMPLATE_REGISTRY,
    TemplateError,
)
from registry.registry import ModuleRegistry

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
OPENAPI_PATH = REPO_ROOT / "docs" / "Backend_Core_OpenAPI.json"


class _FakeClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current

    def advance(self, delta: timedelta) -> None:
        self.current = self.current + delta


class _StubServiceResolver:
    def __init__(self, tokens: dict[str, ServicePrincipal]) -> None:
        self._tokens = tokens

    async def authenticate_access_token(self, token: str, *, admin: bool = False) -> Principal:
        del token, admin
        raise AssertionError("Unexpected user/admin token call.")

    async def authenticate_service_token(self, token: str) -> ServicePrincipal:
        if token not in self._tokens:
            from platform_core.errors import UnauthorizedError

            raise UnauthorizedError("Invalid service token.", code="UNAUTHORIZED")
        return self._tokens[token]

    async def resolve_refresh_cookie_session(self, raw_token: str, *, admin: bool = False) -> str:
        del raw_token, admin
        raise AssertionError("Unexpected cookie call.")

    def verify_csrf_for_session(self, session_id: str, csrf_token: str | None) -> None:
        del session_id, csrf_token


class _InMemoryRecipientPort:
    def __init__(self, contacts: dict[str, RecipientContact]) -> None:
        self._contacts = contacts

    async def get_verified_contact(self, recipient_id: str) -> RecipientContact | None:
        return self._contacts.get(recipient_id)


def _sqlite_url(tmp_path: Path, filename: str) -> str:
    return f"sqlite+aiosqlite:///{(tmp_path / filename).as_posix()}"


def _alembic_config(db_url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _build_test_app(
    service: NotificationService,
    resolver: _StubServiceResolver,
) -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(build_notifications_router(service, resolver=resolver, prefix="/api/v1"))
    return app


def test_alembic_notifications_branch_roundtrip(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path, "alembic_notifications.db")
    cfg = _alembic_config(db_url)
    script = ScriptDirectory.from_config(cfg)

    rev = script.get_revision("0006_notifications")
    assert rev is not None
    assert rev.down_revision == "0005_jobs"
    assert "notifications" in rev.branch_labels

    # Parallel branch discipline: upgrade/downgrade our branch explicitly (do not assert 1 head).
    command.upgrade(cfg, "0006_notifications")
    sync_engine = create_engine(db_url.replace("sqlite+aiosqlite://", "sqlite://"))
    try:
        target_tables = {"notifications", "email_suppressions"}
        with sync_engine.connect() as conn:
            inspector = inspect(conn)
            assert target_tables <= set(inspector.get_table_names())
            notif_cols = {col["name"] for col in inspector.get_columns("notifications")}
            assert {
                "id",
                "app_id",
                "recipient_id",
                "template_id",
                "channel",
                "provider",
                "provider_message_id",
                "status",
                "cost_irr",
                "error_code",
                "created_at",
                "updated_at",
            } == notif_cols
            # Must never have raw OTP, body, or contact PII columns.
            assert notif_cols.isdisjoint({"otp", "code", "body", "message", "mobile", "email"})

            supp_cols = {col["name"] for col in inspector.get_columns("email_suppressions")}
            assert "email_hash" in supp_cols
            assert "email" not in supp_cols

        command.downgrade(cfg, "0005_jobs")
        with sync_engine.connect() as conn:
            remaining = set(inspect(conn).get_table_names())
            assert remaining.isdisjoint(target_tables)
            assert "scheduled_jobs" in remaining

        command.upgrade(cfg, "0006_notifications")
        with sync_engine.connect() as conn:
            assert target_tables <= set(inspect(conn).get_table_names())
    finally:
        sync_engine.dispose()


def test_openapi_exact_parity_for_post_internal_notifications() -> None:
    baseline = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    base_op = baseline["paths"]["/internal/notifications"]["post"]
    base_notice = baseline["components"]["schemas"]["Notice"]

    app = FastAPI()
    app.include_router(
        build_notifications_router(service=None, resolver=None, prefix="/api/v1")  # type: ignore[arg-type]
    )
    generated = app.openapi()
    gen_op = generated["paths"]["/api/v1/internal/notifications"]["post"]

    assert gen_op["operationId"] == base_op["operationId"] == "post_internal_notifications"
    assert gen_op["tags"] == base_op["tags"] == ["notifications"]
    assert gen_op["security"] == base_op["security"] == [{"service": []}]
    assert gen_op["x-access"] == base_op["x-access"] == "service"
    assert gen_op["x-permission"] == base_op["x-permission"] == "post_internal_notifications"
    assert gen_op["x-module"] == base_op["x-module"] == "notifications"

    gen_headers = [p for p in gen_op.get("parameters", []) if p["in"] == "header"]
    assert len(gen_headers) == 1
    assert gen_headers[0]["name"] == "Idempotency-Key"
    assert gen_headers[0]["required"] is True

    base_req = base_op["requestBody"]["content"]["application/json"]["schema"]
    gen_req_ref = gen_op["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    gen_req_name = gen_req_ref.rsplit("/", 1)[-1]
    gen_req = generated["components"]["schemas"][gen_req_name]
    assert set(gen_req["properties"].keys()) == set(base_req["properties"].keys())
    assert set(gen_req["required"]) == set(base_req["required"])
    assert gen_req["additionalProperties"] is False
    assert gen_req["properties"]["channel"]["enum"] == base_req["properties"]["channel"]["enum"]

    gen_notice_ref = gen_op["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    gen_notice_name = gen_notice_ref.rsplit("/", 1)[-1]
    gen_notice = generated["components"]["schemas"][gen_notice_name]
    assert set(gen_notice["properties"].keys()) == set(base_notice["properties"].keys())
    assert set(gen_notice["required"]) == set(base_notice["required"])
    assert gen_notice["additionalProperties"] is False


def test_persian_and_arabic_digit_mobile_normalization() -> None:
    assert normalize_sms_ir_mobile("۰۹۱۲۳۴۵۶۷۸۹") == "9123456789"
    assert normalize_sms_ir_mobile("٠٩١٢٣٤٥٦٧٨٩") == "9123456789"
    assert normalize_sms_ir_mobile("+98 912-345-6789") == "9123456789"
    assert normalize_sms_ir_mobile("00989123456789") == "9123456789"
    assert normalize_sms_ir_mobile("9123456789") == "9123456789"
    with pytest.raises(ValueError):
        normalize_sms_ir_mobile("12345")


def test_template_escaping_header_sanitization_and_internal_allowlist() -> None:
    rendered = DEFAULT_TEMPLATE_REGISTRY.render_email(
        "account_notice",
        {"MESSAGE": '<script>alert("xss")</script>', "APP_NAME": "App\r\nBcc: evil@x.test"},
        for_internal_api=True,
    )
    assert "<script>" not in rendered.html_body
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in rendered.html_body
    assert "\r" not in rendered.subject
    assert "\n" not in rendered.subject
    assert rendered.text_body

    mime = build_mime_message(
        from_email="noreply@platform.local",
        to_email="user@example.com",
        rendered=rendered,
        message_id="<test-1@platform.local>",
    )
    assert mime.is_multipart()
    assert "\r" not in str(mime["Subject"])
    assert "\n" not in str(mime["Subject"])

    for forbidden_internal in ("login_otp", "password_reset", "email_verify"):
        with pytest.raises(TemplateError):
            DEFAULT_TEMPLATE_REGISTRY.require(
                forbidden_internal,
                channel="email",
                for_internal_api=True,
            )

    long_ref = DEFAULT_TEMPLATE_REGISTRY.render_sms(
        "payment_receipt",
        {"REFERENCE": "A" * 50, "AMOUNT": "12345"},
        for_internal_api=True,
    )
    assert len(long_ref.parameters[0]["value"]) == 25


async def test_sms_ir_adapter_mock_transport_and_secret_redaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key"] = request.headers.get("x-api-key")
        captured["timeout"] = request.extensions.get("timeout")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={"status": 1, "message": "ok", "data": {"messageId": 987654, "cost": 1500}},
        )

    adapter = SmsIrAdapter(
        "super-secret-sms-key",
        transport=httpx.MockTransport(handler),
    )
    assert "super-secret-sms-key" not in repr(adapter)

    with caplog.at_level(logging.INFO):
        res = await adapter.send_verify(
            mobile="۰۹۱۲۳۴۵۶۷۸۹",
            template_id=100001,
            parameters=[{"name": "CODE", "value": "842917"}],
        )

    assert res.accepted is True
    assert res.provider == "sms_ir"
    assert res.provider_message_id == "987654"
    assert res.cost_irr == 1500
    assert captured["url"] == SMS_IR_VERIFY_URL
    assert captured["api_key"] == "super-secret-sms-key"
    assert captured["body"] == {
        "mobile": "9123456789",
        "templateId": 100001,
        "parameters": [{"name": "CODE", "value": "842917"}],
    }
    assert captured["timeout"]["connect"] == 3.0
    assert captured["timeout"]["read"] == 8.0

    log_blob = "\n".join(rec.getMessage() + str(rec.__dict__) for rec in caplog.records)
    assert "842917" not in log_blob
    assert "super-secret-sms-key" not in log_blob
    assert "9123456789" not in log_blob

    rejected_adapter = SmsIrAdapter(
        "k",
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"status": 0, "message": "denied"})
        ),
    )
    rej = await rejected_adapter.send_verify(
        mobile="09123456789",
        template_id=100001,
        parameters=[{"name": "CODE", "value": "123456"}],
    )
    assert rej.accepted is False
    assert rej.error_code == "SMS_PROVIDER_REJECTED"

    timeout_adapter = SmsIrAdapter(
        "k",
        transport=httpx.MockTransport(
            lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("boom", request=req))
        ),
    )
    to_res = await timeout_adapter.send_verify(
        mobile="09123456789",
        template_id=100001,
        parameters=[{"name": "CODE", "value": "123456"}],
    )
    assert to_res.accepted is False
    assert to_res.error_code == "SMS_PROVIDER_TIMEOUT"


async def test_smtp_tls_adapter_starttls_implicit_and_bounce_suppression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class _FakeSmtp:
        should_bounce = False

        def __init__(self, host: str, port: int, timeout: float = 0.0, **kwargs: Any) -> None:
            events.append(f"init:{host}:{port}:{bool(kwargs.get('context'))}:{timeout}")

        def __enter__(self) -> _FakeSmtp:
            return self

        def __exit__(self, *_args: Any) -> None:
            events.append("close")

        def ehlo(self) -> None:
            events.append("ehlo")

        def starttls(self, context: Any = None) -> None:
            assert context is not None
            events.append("starttls")

        def login(self, user: str, password: str) -> None:
            assert user == "mailer"
            assert password == "smtp-secret-pw"
            events.append("login")

        def send_message(self, msg: Any, from_addr: str = "", to_addrs: Any = None) -> None:
            del msg, from_addr
            if self.should_bounce:
                raise smtplib.SMTPRecipientsRefused(
                    {to_addrs[0]: (550, b"User unknown")}
                )
            events.append(f"send:{to_addrs[0]}")

    monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _FakeSmtp)

    suppression = InMemoryBounceSuppressionStore()
    starttls_adapter = SmtpTlsAdapter(
        host="smtp.example.local",
        from_email="noreply@example.local",
        tls_mode="starttls",
        username="mailer",
        password="smtp-secret-pw",
        suppression=suppression,
    )
    assert "smtp-secret-pw" not in repr(starttls_adapter)

    rendered = DEFAULT_TEMPLATE_REGISTRY.render_email("payment_receipt", for_internal_api=True)
    ok_res = await starttls_adapter.send_email(to_email="alice@example.com", rendered=rendered)
    assert ok_res.accepted is True
    assert "init:smtp.example.local:587:False:8.0" in events
    assert "starttls" in events
    assert "send:alice@example.com" in events

    events.clear()
    implicit_adapter = SmtpTlsAdapter(
        host="smtp.example.local",
        from_email="noreply@example.local",
        tls_mode="implicit_tls",
        username="mailer",
        password="smtp-secret-pw",
        suppression=suppression,
    )
    ok_ssl = await implicit_adapter.send_email(to_email="bob@example.com", rendered=rendered)
    assert ok_ssl.accepted is True
    assert "init:smtp.example.local:465:True:8.0" in events

    # Simulate permanent bounce -> suppresses subsequent delivery without opening socket.
    events.clear()
    _FakeSmtp.should_bounce = True
    bounce_res = await starttls_adapter.send_email(
        to_email="bounced@example.com",
        rendered=rendered,
    )
    assert bounce_res.accepted is False
    assert bounce_res.permanent_bounce is True
    assert bounce_res.error_code == "EMAIL_PERMANENT_BOUNCE"
    assert await suppression.is_suppressed("bounced@example.com") is True

    events.clear()
    _FakeSmtp.should_bounce = False
    suppressed_res = await starttls_adapter.send_email(
        to_email="bounced@example.com",
        rendered=rendered,
    )
    assert suppressed_res.accepted is False
    assert suppressed_res.error_code == "EMAIL_SUPPRESSED"
    assert events == []


async def test_internal_notifications_http_flow_idempotency_push_gate_and_budgets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ensure zero real outbound network calls can ever be made (ASGI transport stays allowed).
    async def _forbid_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Real network call forbidden in mock notification tests.")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbid_network)

    db_url = _sqlite_url(tmp_path, "notifications.db")
    await asyncio.to_thread(command.upgrade, _alembic_config(db_url), "0006_notifications")

    engine = create_async_engine_from_config(DatabaseConfig(url=db_url))
    session_factory = create_session_factory(engine)
    clock = _FakeClock(datetime(2026, 12, 26, 16, 0, 0, tzinfo=UTC))

    sms_mock = MockSmsAdapter(default_cost_irr=1200)
    suppression = SqlBounceSuppressionStore(session_factory, clock=clock)
    email_mock = MockEmailAdapter(
        suppression=suppression,
        bounce_emails={"bounce@example.com"},
    )
    contacts = {
        "u-sms": RecipientContact(
            user_id="u-sms",
            mobile="۰۹۱۲۳۴۵۶۷۸۹",
            mobile_verified=True,
            email="alice@example.com",
            email_verified=True,
        ),
        "u-unverified": RecipientContact(
            user_id="u-unverified",
            mobile="09120000000",
            mobile_verified=False,
        ),
        "u-bounce": RecipientContact(
            user_id="u-bounce",
            email="bounce@example.com",
            email_verified=True,
        ),
    }
    service = NotificationService(
        session_factory=session_factory,
        idempotency=IdempotencyService(session_factory, clock=clock),
        recipients=_InMemoryRecipientPort(contacts),
        sms_adapter=sms_mock,
        email_adapter=email_mock,
        suppression=suppression,
        config=NotificationsConfig(
            app_id="core",
            push_adapter_enabled=False,
            sms_default_cost_irr=1200,
            budgets=NotificationBudgetConfig(
                hourly_limit=3,
                daily_limit=5,
                daily_cost_limit_irr=3000,
            ),
        ),
        clock=clock,
    )
    assert isinstance(service, NotificationsReadPort)

    resolver = _StubServiceResolver(
        {
            "svc-ok": ServicePrincipal(
                service_id="billing-svc",
                session_id="s-1",
                audience="core-service",
                permissions=frozenset({"post_internal_notifications"}),
            ),
            "svc-denied": ServicePrincipal(
                service_id="reader-svc",
                session_id="s-2",
                audience="core-service",
                permissions=frozenset(),
            ),
        }
    )
    app = _build_test_app(service, resolver)
    transport = httpx.ASGITransport(app=app)
    headers_ok = {"Authorization": "Bearer svc-ok"}

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Auth & validation checks.
            unauth = await client.post(
                "/api/v1/internal/notifications",
                headers={"Idempotency-Key": "k-unauth"},
                json={"recipient_id": "u-sms", "template_id": "payment_receipt", "channel": "sms"},
            )
            assert unauth.status_code == 401

            forbidden = await client.post(
                "/api/v1/internal/notifications",
                headers={"Authorization": "Bearer svc-denied", "Idempotency-Key": "k-deny"},
                json={"recipient_id": "u-sms", "template_id": "payment_receipt", "channel": "sms"},
            )
            assert forbidden.status_code == 403

            extra_field = await client.post(
                "/api/v1/internal/notifications",
                headers={**headers_ok, "Idempotency-Key": "k-extra"},
                json={
                    "recipient_id": "u-sms",
                    "template_id": "payment_receipt",
                    "channel": "sms",
                    "extra": "nope",
                },
            )
            assert extra_field.status_code == 422

            missing_idem = await client.post(
                "/api/v1/internal/notifications",
                headers=headers_ok,
                json={"recipient_id": "u-sms", "template_id": "payment_receipt", "channel": "sms"},
            )
            assert missing_idem.status_code == 422

            # 2. Push channel gated behind PUSH_ADAPTER_ENABLED=false -> 503 CHANNEL_DISABLED.
            push_res = await client.post(
                "/api/v1/internal/notifications",
                headers={**headers_ok, "Idempotency-Key": "k-push"},
                json={"recipient_id": "u-sms", "template_id": "account_notice", "channel": "push"},
            )
            assert push_res.status_code == 503
            assert push_res.json()["code"] == "CHANNEL_DISABLED"

            # 3. OTP template strictly rejected on generic HTTP notification endpoint.
            otp_http = await client.post(
                "/api/v1/internal/notifications",
                headers={**headers_ok, "Idempotency-Key": "k-otp-http"},
                json={"recipient_id": "u-sms", "template_id": "login_otp", "channel": "sms"},
            )
            assert otp_http.status_code == 422
            assert otp_http.json()["code"] == "INVALID_TEMPLATE"

            # 4. Unverified recipient rejected; unknown recipient -> 404.
            unverified = await client.post(
                "/api/v1/internal/notifications",
                headers={**headers_ok, "Idempotency-Key": "k-unver"},
                json={
                    "recipient_id": "u-unverified",
                    "template_id": "payment_receipt",
                    "channel": "sms",
                },
            )
            assert unverified.status_code == 422
            assert unverified.json()["code"] == "RECIPIENT_CONTACT_UNAVAILABLE"

            unknown = await client.post(
                "/api/v1/internal/notifications",
                headers={**headers_ok, "Idempotency-Key": "k-missing"},
                json={
                    "recipient_id": "no-such-user",
                    "template_id": "payment_receipt",
                    "channel": "sms",
                },
            )
            assert unknown.status_code == 404

            # 5. SMS happy path + Persian digits normalization + idempotency replay & conflict.
            sms_res = await client.post(
                "/api/v1/internal/notifications",
                headers={**headers_ok, "Idempotency-Key": "k-sms-1"},
                json={"recipient_id": "u-sms", "template_id": "payment_receipt", "channel": "sms"},
            )
            assert sms_res.status_code == 200
            sms_body = sms_res.json()
            assert set(sms_body.keys()) == {"id", "channel", "status", "created_at"}
            assert sms_body["channel"] == "sms"
            assert sms_body["status"] == "sent"
            assert len(sms_mock.sent_requests) == 1
            assert sms_mock.sent_requests[0]["mobile"] == "9123456789"

            replay_res = await client.post(
                "/api/v1/internal/notifications",
                headers={**headers_ok, "Idempotency-Key": "k-sms-1"},
                json={"recipient_id": "u-sms", "template_id": "payment_receipt", "channel": "sms"},
            )
            assert replay_res.status_code == 200
            assert replay_res.json() == sms_body
            assert len(sms_mock.sent_requests) == 1  # No duplicate send.

            conflict_res = await client.post(
                "/api/v1/internal/notifications",
                headers={**headers_ok, "Idempotency-Key": "k-sms-1"},
                json={
                    "recipient_id": "u-sms",
                    "template_id": "account_notice",
                    "channel": "email",
                },
            )
            assert conflict_res.status_code == 409
            assert conflict_res.json()["code"] == "IDEMPOTENCY_CONFLICT"

            # 6. Email bounce suppression persisted as SHA-256 hash in email_suppressions.
            clock.advance(timedelta(seconds=10))
            bounce_1 = await client.post(
                "/api/v1/internal/notifications",
                headers={**headers_ok, "Idempotency-Key": "k-bounce-1"},
                json={
                    "recipient_id": "u-bounce",
                    "template_id": "account_notice",
                    "channel": "email",
                },
            )
            assert bounce_1.status_code == 200
            assert bounce_1.json()["status"] == "failed"

            clock.advance(timedelta(seconds=10))
            bounce_2 = await client.post(
                "/api/v1/internal/notifications",
                headers={**headers_ok, "Idempotency-Key": "k-bounce-2"},
                json={
                    "recipient_id": "u-bounce",
                    "template_id": "account_notice",
                    "channel": "email",
                },
            )
            assert bounce_2.status_code == 200
            assert bounce_2.json()["status"] == "suppressed"

            async with session_factory() as session:
                supp_row = await session.get(
                    EmailSuppressionRecord,
                    hash_email_for_suppression("bounce@example.com"),
                )
                assert supp_row is not None
                assert supp_row.email_masked == "b***@example.com"

            # 7. Email happy path (zero cost).
            clock.advance(timedelta(seconds=10))
            email_ok = await client.post(
                "/api/v1/internal/notifications",
                headers={**headers_ok, "Idempotency-Key": "k-email-1"},
                json={
                    "recipient_id": "u-sms",
                    "template_id": "payment_receipt",
                    "channel": "email",
                },
            )
            assert email_ok.status_code == 200
            assert email_ok.json()["status"] == "sent"
            assert len(email_mock.sent_messages) == 1

            # 8. Daily cost budget enforcement (1200 + 1200 = 2400 <= 3000; 3rd = 3600 > 3000).
            clock.advance(timedelta(seconds=10))
            sms_2 = await client.post(
                "/api/v1/internal/notifications",
                headers={**headers_ok, "Idempotency-Key": "k-sms-2"},
                json={"recipient_id": "u-sms", "template_id": "account_notice", "channel": "sms"},
            )
            assert sms_2.status_code == 200

            clock.advance(timedelta(seconds=10))
            sms_budget = await client.post(
                "/api/v1/internal/notifications",
                headers={**headers_ok, "Idempotency-Key": "k-sms-3"},
                json={"recipient_id": "u-sms", "template_id": "account_notice", "channel": "sms"},
            )
            assert sms_budget.status_code == 429
            assert sms_budget.json()["code"] == "NOTIFICATION_BUDGET_EXCEEDED"
            assert sms_budget.headers.get("Retry-After") == "3600"

        # 9. NotificationsReadPort cursor pagination + channel filter (secret-free Notices).
        page_1 = await service.list_notifications(limit=2)
        assert len(page_1["items"]) == 2
        assert page_1["next_cursor"] is not None
        assert set(page_1["items"][0].keys()) == {"id", "channel", "status", "created_at"}

        page_2 = await service.list_notifications(limit=2, cursor=page_1["next_cursor"])
        assert len(page_2["items"]) == 2
        ids_1 = {item["id"] for item in page_1["items"]}
        ids_2 = {item["id"] for item in page_2["items"]}
        assert ids_1.isdisjoint(ids_2)

        sms_only = await service.list_notifications(channel="sms", limit=10)
        assert all(item["channel"] == "sms" for item in sms_only["items"])

        # 10. Verify SQL recipient adapter reads verified identities only.
        now = clock.now()
        async with session_factory() as session:
            session.add(UserRecord(id="db-u1", name="Test User", status="active"))
            await session.flush()
            session.add(
                IdentityRecord(
                    id="id-1",
                    user_id="db-u1",
                    kind="mobile",
                    value="+989121112233",
                    verified_at=now,
                )
            )
            session.add(
                IdentityRecord(
                    id="id-2",
                    user_id="db-u1",
                    kind="email",
                    value="unverified@example.com",
                    verified_at=None,
                )
            )
            await session.commit()

        sql_recipients = SqlVerifiedRecipientAdapter(session_factory)
        loaded = await sql_recipients.get_verified_contact("db-u1")
        assert loaded is not None
        assert loaded.mobile == "+989121112233"
        assert loaded.mobile_verified is True
        assert loaded.email is None
        assert loaded.email_verified is False
    finally:
        await engine.dispose()


async def test_direct_otp_delivery_never_writes_db_or_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_url = _sqlite_url(tmp_path, "otp_isolation.db")
    await asyncio.to_thread(command.upgrade, _alembic_config(db_url), "0006_notifications")

    engine = create_async_engine_from_config(DatabaseConfig(url=db_url))
    session_factory = create_session_factory(engine)
    sms_sandbox = SandboxSmsAdapter()
    email_sandbox = SandboxEmailAdapter()

    otp_port = DirectOtpDeliveryAdapter(
        sms_adapter=sms_sandbox,
        email_adapter=email_sandbox,
    )
    assert isinstance(otp_port, OtpDeliveryPort)

    raw_otp = "842917"
    try:
        with caplog.at_level(logging.DEBUG):
            await otp_port.send_otp(
                target="۰۹۱۲۳۴۵۶۷۸۹",
                channel="sms",
                purpose="login",
                code=raw_otp,
                challenge_id="ch-secret-1",
            )
            await otp_port.send_otp(
                target="alice@example.com",
                channel="email",
                purpose="login",
                code=raw_otp,
                challenge_id="ch-secret-2",
            )

        # Zero rows in generic notifications table.
        async with session_factory() as session:
            rows = list((await session.scalars(select(NotificationRecord))).all())
            assert rows == []

        # Zero raw OTP in logs or sandbox recorded events.
        log_blob = "\n".join(rec.getMessage() + str(rec.__dict__) for rec in caplog.records)
        assert raw_otp not in log_blob
        assert "ch-secret-1" not in log_blob
        assert raw_otp not in json.dumps(sms_sandbox.recorded_events)
        assert raw_otp not in json.dumps(email_sandbox.recorded_events)
        assert len(sms_sandbox.recorded_events) == 1
        assert len(email_sandbox.recorded_events) == 1

        failing_port = DirectOtpDeliveryAdapter(
            sms_adapter=MockSmsAdapter(fail_with_error_code="SMS_PROVIDER_REJECTED"),
            email_adapter=email_sandbox,
        )
        with pytest.raises(ServiceUnavailableError) as exc_info:
            await failing_port.send_otp(
                target="09123456789",
                channel="sms",
                purpose="login",
                code="999111",
                challenge_id="ch-fail",
            )
        assert exc_info.value.code == "OTP_DELIVERY_FAILED"
        assert "999111" not in str(exc_info.value)
    finally:
        await engine.dispose()


def test_notifications_manifest_registers_cleanly() -> None:
    manifest = get_notifications_manifest()
    assert manifest.module_id == "notifications"
    assert manifest.dependencies == ("core", "identity")
    assert manifest.permissions == ("post_internal_notifications",)
    assert manifest.required_secrets == ("SMS_API_KEY", "SMTP_PASSWORD")

    registry = ModuleRegistry()
    from registry.manifest import ModuleManifest

    registry.register(ModuleManifest(module_id="core", version="4.0.0"))
    registry.register(ModuleManifest(module_id="identity", version="4.0.0", dependencies=("core",)))
    registry.register(manifest)
    order = [m.module_id for m in registry.resolve_order()]
    assert order == ["core", "identity", "notifications"]
