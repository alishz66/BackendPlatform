"""Regression tests for Security Audit Fix Batch B.

Covers: SEC-01, SEC-04, SEC-05, SEC-07 (share secret), MOD-03, MOD-06 (share idempotency),
INFO-01, INFO-02, INFO-03, and INFO-06 (csrf_token).
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

import billing.models  # noqa: F401
import events.models  # noqa: F401
from billing.manifest import build_billing_router
from billing.models import PaymentAttemptRecord
from billing.service import BillingService
from cache.backends import InMemoryRedisBackend
from cache.clients import RedisControlClient
from cache.namespace import KeyNamespace
from database.idempotency import IdempotencyService
from database.models import IdempotencyRecord
from platform_access.policy import Principal, ServicePrincipal
from platform_core.errors import UnauthorizedError, register_exception_handlers
from platform_db.base import Base
from platform_db.engine import DatabaseConfig, DatabaseManager
from platform_identity.jwt_keys import (
    InvalidTokenError,
    JwtKeyManager,
    generate_rsa_keypair_pem,
)
from platform_observability.redaction import REDACTED, redact_string
from platform_payments.nextpay import NextPayAdapter
from platform_payments.provider import PaymentVerifyRequest
from platform_payments.zarinpal import MockZarinPalAdapter
from platform_storage import LocalFilesystemAdapter, SignedTokenClaims, build_hmac_token
from platform_storage.adapter import MultipartConstraintError, MultipartPart
from realtime import (
    WS_CLOSE_FORBIDDEN,
    WS_CLOSE_SLOW_CLIENT,
    RealtimeHub,
    RealtimeService,
    build_realtime_router,
)
from realtime.hub import ConnectionLimitExceededError
from storage import service_v41b as service_v41b_module
from storage.models import FileRecord
from storage.router_v4 import build_storage_v4_router
from storage.router_v41a import build_storage_v41a_router
from storage.router_v41b import build_storage_v41b_router
from storage.scanner import MockClamAVScanner
from storage.service_v4 import StorageConfig, StorageServiceV4
from storage.service_v41a import StorageServiceV41a
from storage.service_v41b import StorageServiceV41b

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 32
SIGNING_SECRET = b"batch-b-storage-signing-secret-32b!"
SHARE_SECRET = b"batch-b-share-hmac-secret-32-bytes!"


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 26, 21, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: int) -> None:
        self.current = self.current + timedelta(seconds=seconds)


class _StubResolver:
    def __init__(
        self,
        users: dict[str, Principal] | None = None,
        admins: dict[str, Principal] | None = None,
        services: dict[str, ServicePrincipal] | None = None,
    ) -> None:
        self.users = users or {
            "tok-user-a": Principal(
                user_id="user-a",
                session_id="sess-a",
                audience="core-client",
                is_admin_session=False,
            ),
        }
        self.admins = admins or {
            "tok-admin": Principal(
                user_id="admin-1",
                session_id="sess-adm",
                audience="core-admin",
                is_admin_session=True,
                permissions=frozenset({"admin_stream_ticket"}),
                roles=frozenset({"admin"}),
            ),
        }
        self.services = services or {
            "tok-svc": ServicePrincipal(
                service_id="shop",
                session_id="sess-svc",
                audience="billing",
                permissions=frozenset({"post_internal_intents"}),
            ),
        }

    async def authenticate_access_token(self, token: str, *, admin: bool = False) -> Principal:
        pool = self.admins if admin else self.users
        principal = pool.get(token)
        if principal is None:
            raise UnauthorizedError("Invalid token.", code="UNAUTHORIZED")
        return principal

    async def authenticate_service_token(self, token: str) -> ServicePrincipal:
        svc = self.services.get(token)
        if svc is None:
            raise UnauthorizedError("Invalid service token.", code="UNAUTHORIZED")
        return svc

    async def resolve_refresh_cookie_session(self, raw_token: str, *, admin: bool = False) -> str:
        _ = (raw_token, admin)
        raise UnauthorizedError("Not supported.", code="UNAUTHORIZED")

    def verify_csrf_for_session(self, session_id: str, csrf_token: str | None) -> None:
        _ = (session_id, csrf_token)


def _upgrade_storage_db(db_path: Path) -> str:
    url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    cfg = AlembicConfig(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0006_storage")
    return url


async def _make_storage_app(
    tmp_path: Path,
    *,
    min_part_bytes: int = 8,
) -> tuple[FastAPI, DatabaseManager, LocalFilesystemAdapter, StorageServiceV41b, _FakeClock]:
    url = await asyncio.to_thread(_upgrade_storage_db, tmp_path / "storage_b.db")
    clock = _FakeClock()
    db = DatabaseManager(DatabaseConfig(url=url))
    adapter = LocalFilesystemAdapter(
        tmp_path / "objects",
        signing_secret=SIGNING_SECRET,
        clock=clock,
        min_part_bytes=min_part_bytes,
    )
    idempotency = IdempotencyService(db.session_factory, clock=clock)
    config = StorageConfig()
    scanner = MockClamAVScanner()
    s4 = StorageServiceV4(
        db.session_factory,
        adapter=adapter,
        scanner=scanner,
        idempotency=idempotency,
        config=config,
        clock=clock,
    )
    s41a = StorageServiceV41a(
        db.session_factory,
        adapter=adapter,
        scanner=scanner,
        idempotency=idempotency,
        config=config,
        clock=clock,
    )
    s41b = StorageServiceV41b(
        db.session_factory,
        adapter=adapter,
        idempotency=idempotency,
        config=config,
        clock=clock,
        share_token_secret=SHARE_SECRET,
        min_part_bytes=min_part_bytes,
    )
    resolver = _StubResolver()
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(build_storage_v41a_router(s41a, resolver=resolver))
    app.include_router(build_storage_v41b_router(s41b, resolver=resolver))
    app.include_router(build_storage_v4_router(s4, resolver=resolver))
    return app, db, adapter, s41b, clock


def _auth(token: str, idem: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if idem is not None:
        headers["Idempotency-Key"] = idem
    return headers


async def test_sec01_upload_token_reuse_blocked_after_confirm(tmp_path: Path) -> None:
    app, db, adapter, _s41b, clock = await _make_storage_app(tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            r_up = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth("tok-user-a", "s01-up"),
                json={
                    "filename": "verified.png",
                    "content_type": "image/png",
                    "size": len(PNG_BYTES),
                },
            )
            assert r_up.status_code == 200
            file_id = r_up.json()["id"]
            upload_url = r_up.json()["url"]

            # Initial upload via PUT succeeds (SEC-04).
            r_put = await client.put(upload_url, content=PNG_BYTES)
            assert r_put.status_code == 200

            r_conf = await client.post(
                f"/api/v1/files/{file_id}/confirm",
                headers=_auth("tok-user-a", "s01-conf"),
            )
            assert r_conf.status_code == 200

            async with db.session_factory() as session:
                rec = await session.get(FileRecord, file_id)
                assert rec is not None
                assert rec.scan_state == "clean"
                object_key = rec.object_key

            # Replay via PUT and POST MUST be rejected with 409 and leave bytes untouched.
            poison = b"\x89PNG" + b"X" * (len(PNG_BYTES) - 4)
            r_reuse_put = await client.put(upload_url, content=poison)
            assert r_reuse_put.status_code == 409
            assert r_reuse_put.json()["code"] == "UPLOAD_TOKEN_CONSUMED"

            r_reuse_post = await client.post(upload_url, content=poison)
            assert r_reuse_post.status_code == 409
            assert r_reuse_post.json()["code"] == "UPLOAD_TOKEN_CONSUMED"

            stored = b"".join([chunk async for chunk in adapter.open_stream(object_key)])
            assert stored == PNG_BYTES

            # Forged token referencing valid file_id with mismatched object_key -> 403.
            r_up2 = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth("tok-user-a", "s01-up2"),
                json={"filename": "ok.png", "content_type": "image/png", "size": len(PNG_BYTES)},
            )
            fid2 = r_up2.json()["id"]
            bad_tok = build_hmac_token(
                SignedTokenClaims(
                    file_id=fid2,
                    version_id=1,
                    object_key="default/wrongobjectkey",
                    mode="upload",
                    disposition="attachment",
                    max_bytes=len(PNG_BYTES),
                    exp=int(clock.now().timestamp()) + 300,
                ),
                signing_secret=SIGNING_SECRET,
            )
            r_mismatch = await client.put(
                f"/api/v1/files/local-upload/{bad_tok}",
                content=PNG_BYTES,
            )
            assert r_mismatch.status_code == 403
            assert r_mismatch.json()["code"] == "INVALID_UPLOAD_TOKEN"
    finally:
        await db.dispose()


async def test_sec04_put_multipart_upload_and_accel_prefix(tmp_path: Path) -> None:
    app, db, adapter, _s41b, _clock = await _make_storage_app(tmp_path, min_part_bytes=8)
    try:
        headers = adapter.build_accel_redirect_headers(
            "default/sample-key",
            filename="sample.png",
            content_type="image/png",
        )
        assert headers["X-Accel-Redirect"] == "/_internal/storage/default/sample-key"

        part1 = PNG_BYTES[:24]
        part2 = PNG_BYTES[24:]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            r_init = await client.post(
                "/api/v1/files/multipart/initiate",
                headers=_auth("tok-user-a", "s04-init"),
                json={
                    "filename": "multi.png",
                    "content_type": "image/png",
                    "size_bytes": len(PNG_BYTES),
                    "part_size_bytes": 24,
                },
            )
            assert r_init.status_code == 201
            init_data = r_init.json()
            file_id = init_data["file_id"]
            parts_meta = init_data["parts"]
            assert len(parts_meta) == 2

            # Upload part 1 via PUT and part 2 via POST (both supported).
            r_p1 = await client.put(parts_meta[0]["url"], content=part1)
            assert r_p1.status_code == 200
            etag1 = r_p1.headers["etag"].strip('"')
            assert etag1 == r_p1.json()["sha256"]

            # Part-1 token cannot be used to overwrite part 2.
            wrong_part_url = parts_meta[0]["url"].replace("partNumber=1", "partNumber=2")
            r_wrong = await client.put(wrong_part_url, content=part2)
            assert r_wrong.status_code == 403

            # Oversized part rejected (413).
            r_big = await client.put(parts_meta[1]["url"], content=b"Z" * (len(part2) + 5))
            assert r_big.status_code == 413

            r_p2 = await client.post(parts_meta[1]["url"], content=part2)
            assert r_p2.status_code == 200
            etag2 = r_p2.json()["sha256"]

            r_comp = await client.post(
                f"/api/v1/files/{file_id}/multipart/complete",
                headers=_auth("tok-user-a", "s04-comp"),
                json={
                    "parts": [
                        {"part_number": 1, "etag": etag1},
                        {"part_number": 2, "etag": etag2},
                    ]
                },
            )
            assert r_comp.status_code == 200

            # After complete moves file out of pending_upload, part PUT is rejected with 409.
            r_after = await client.put(parts_meta[0]["url"], content=part1)
            assert r_after.status_code == 409
            assert r_after.json()["code"] == "UPLOAD_TOKEN_CONSUMED"
    finally:
        await db.dispose()


async def test_info03_local_adapter_rejects_duplicate_multipart_parts(tmp_path: Path) -> None:
    adapter = LocalFilesystemAdapter(
        tmp_path / "objects",
        signing_secret=SIGNING_SECRET,
        min_part_bytes=4,
    )
    mp = await adapter.create_presigned_multipart(
        object_key="default/dup-test",
        content_type="application/octet-stream",
    )
    p1 = await adapter.write_part(upload_id=mp.upload_id, part_number=1, data=b"ABCDEFGH")
    with pytest.raises(MultipartConstraintError, match=r"[Dd]uplicate"):
        await adapter.complete_multipart(
            object_key="default/dup-test",
            upload_id=mp.upload_id,
            parts=[p1, MultipartPart(part_number=1, etag=p1.etag, size_bytes=p1.size_bytes)],
        )


async def test_sec07_share_token_secret_required_and_mod06_idempotency_redacts_token(
    tmp_path: Path,
) -> None:
    assert not hasattr(service_v41b_module, "_DEFAULT_SHARE_SECRET_PLACEHOLDER")
    app, db, adapter, _s41b, clock = await _make_storage_app(tmp_path)
    try:
        idempotency = IdempotencyService(db.session_factory, clock=clock)
        with pytest.raises(ValueError, match="share_token_secret"):
            StorageServiceV41b(
                db.session_factory,
                adapter=adapter,
                idempotency=idempotency,
                clock=clock,
                share_token_secret=None,
            )
        with pytest.raises(ValueError, match="16 bytes"):
            StorageServiceV41b(
                db.session_factory,
                adapter=adapter,
                idempotency=idempotency,
                clock=clock,
                share_token_secret=b"too-short",
            )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            r_up = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth("tok-user-a", "m06-up"),
                json={"filename": "share.png", "content_type": "image/png", "size": len(PNG_BYTES)},
            )
            file_id = r_up.json()["id"]
            assert (await client.put(r_up.json()["url"], content=PNG_BYTES)).status_code == 200
            assert (
                await client.post(
                    f"/api/v1/files/{file_id}/confirm",
                    headers=_auth("tok-user-a", "m06-conf"),
                )
            ).status_code == 200

            body = {
                "share_type": "signed_link",
                "permission": "download",
                "expires_at": (clock.now() + timedelta(hours=1)).isoformat(),
                "max_downloads": 2,
            }
            r_create = await client.post(
                f"/api/v1/files/{file_id}/shares",
                headers=_auth("tok-user-a", "m06-share-1"),
                json=body,
            )
            assert r_create.status_code == 201
            raw_token = r_create.json()["token"]
            share_url = r_create.json()["share_url"]
            assert raw_token and share_url and raw_token in share_url

            async with db.session_factory() as session:
                idem_row = await session.scalar(
                    select(IdempotencyRecord).where(
                        IdempotencyRecord.operation == "post_files_id_shares",
                        IdempotencyRecord.key == "m06-share-1",
                    )
                )
                assert idem_row is not None
                stored_json = json.dumps(idem_row.response_json)
                assert raw_token not in stored_json
                assert "share_url" not in stored_json
                assert '"token"' not in stored_json

            # Replay returns metadata without plaintext token; mismatched payload -> 409.
            r_replay = await client.post(
                f"/api/v1/files/{file_id}/shares",
                headers=_auth("tok-user-a", "m06-share-1"),
                json=body,
            )
            assert r_replay.status_code == 201
            assert r_replay.json()["id"] == r_create.json()["id"]
            assert r_replay.json().get("token") is None
            assert r_replay.json().get("share_url") is None

            r_conflict = await client.post(
                f"/api/v1/files/{file_id}/shares",
                headers=_auth("tok-user-a", "m06-share-1"),
                json={**body, "max_downloads": 5},
            )
            assert r_conflict.status_code == 409
            assert r_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    finally:
        await db.dispose()


async def test_sec05_zarinpal_nok_retains_reconcile_schedule_and_preserves_paid(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'billing_b.db').as_posix()}"
    db = DatabaseManager(DatabaseConfig(url=db_url))
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    clock = _FakeClock()
    zarinpal = MockZarinPalAdapter(merchant_alias="zp-main")
    idempotency = IdempotencyService(db.session_factory, clock=clock)
    service = BillingService(
        session_factory=db.session_factory,
        idempotency=idempotency,
        providers=(zarinpal,),
        clock=clock,
    )
    resolver = _StubResolver()
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(build_billing_router(service, resolver=resolver))

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            r_intent = await client.post(
                "/api/v1/internal/intents",
                headers=_auth("tok-svc", "s05-int"),
                json={"subject": "user-a", "reference": "ord-s05", "amount": 50_000},
            )
            assert r_intent.status_code == 200
            intent_id = r_intent.json()["id"]

            r_pay = await client.post(
                f"/api/v1/intents/{intent_id}/payments",
                headers=_auth("tok-user-a", "s05-pay"),
                json={"provider": "zarinpal"},
            )
            assert r_pay.status_code == 200
            payment_id = r_pay.json()["id"]
            token = r_pay.json()["redirect_url"].rsplit("/", 1)[-1]

            # Unauthenticated Status=NOK MUST NOT cancel or clear next_check_at.
            r_nok = await client.get(
                "/api/v1/payments/callback/zarinpal",
                params={"Authority": token, "Status": "NOK"},
                follow_redirects=False,
            )
            assert r_nok.status_code == 303
            async with db.session_factory() as session:
                row = await session.get(PaymentAttemptRecord, payment_id)
                assert row is not None
                assert row.status == "pending"
                assert row.next_check_at is not None

            # Subsequent server-side reconciliation still marks paid.
            await service._verify_and_finalize_attempt(payment_id, source="reconcile")
            async with db.session_factory() as session:
                paid_row = await session.get(PaymentAttemptRecord, payment_id)
                assert paid_row is not None
                assert paid_row.status == "paid"

            # Duplicate NOK after paid must never downgrade paid.
            r_nok2 = await client.get(
                "/api/v1/payments/callback/zarinpal",
                params={"Authority": token, "Status": "NOK"},
                follow_redirects=False,
            )
            assert r_nok2.status_code == 303
            async with db.session_factory() as session:
                still_paid = await session.get(PaymentAttemptRecord, payment_id)
                assert still_paid is not None
                assert still_paid.status == "paid"
    finally:
        await db.dispose()


@pytest.mark.parametrize("bad_amount", [True, False])
async def test_info02_nextpay_rejects_bool_amount(bad_amount: bool) -> None:
    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "amount": bad_amount, "Shaparak_Ref_Id": "REF"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        adapter = NextPayAdapter(api_key="test-key", client=http_client)
        result = await adapter.verify_payment(
            PaymentVerifyRequest(
                attempt_id="att-1",
                merchant_alias="default",
                provider_token="NP123",
                amount_irr=10,
            )
        )
    assert result.status == "unknown"
    assert result.message == "NextPay returned non-integer amount."


def test_mod03_admin_ws_origin_separation_and_connection_caps() -> None:
    user_origin = "https://client.example.com"
    admin_origin = "https://admin.example.com"
    clock = _FakeClock()
    backend = InMemoryRedisBackend(clock=lambda: clock.now().timestamp())
    redis_control = RedisControlClient(
        backend,
        KeyNamespace(env="test", app_id="core", version="v4"),
        hmac_secret=b"mod03-hmac-secret-key-bytes-32!!!",
        default_ws_ticket_ttl_seconds=30,
    )
    hub = RealtimeHub(
        redis_control=redis_control,
        clock=clock,
        max_connections_total=2,
        max_connections_per_user=1,
    )
    service = RealtimeService(
        redis_control=redis_control,
        hub=hub,
        ws_allowed_origins=(user_origin,),
        admin_ws_allowed_origins=(admin_origin,),
        clock=clock,
    )
    # Default fallback check when admin_ws_allowed_origins is omitted.
    default_service = RealtimeService(
        redis_control=redis_control,
        hub=hub,
        ws_allowed_origins=(user_origin,),
        clock=clock,
    )
    assert default_service.validate_ws_origin(user_origin, expected_channel="admin") is True
    assert service.validate_ws_origin(user_origin, expected_channel="admin") is False
    assert service.validate_ws_origin(admin_origin, expected_channel="admin") is True
    assert service.validate_ws_origin(admin_origin, expected_channel="user") is False

    resolver = _StubResolver()
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(build_realtime_router(service, resolver=resolver))

    with TestClient(app) as client:
        # Admin WS rejects client origin with 4403.
        with (
            pytest.raises(WebSocketDisconnect) as exc_admin_bad,
            client.websocket_connect(
                "/api/v1/admin/realtime/ws",
                headers={"Origin": user_origin},
            ) as ws,
        ):
            ws.receive_text()
        assert exc_admin_bad.value.code == WS_CLOSE_FORBIDDEN

        # User WS rejects admin origin with 4403.
        with (
            pytest.raises(WebSocketDisconnect) as exc_user_bad,
            client.websocket_connect(
                "/api/v1/realtime/ws",
                headers={"Origin": admin_origin},
            ) as ws,
        ):
            ws.receive_text()
        assert exc_user_bad.value.code == WS_CLOSE_FORBIDDEN

        # Per-user cap enforced via router (4408) when user-a already holds 1 socket.
        t1 = client.post("/api/v1/realtime/tickets", headers=_auth("tok-user-a")).json()["ticket"]
        t2 = client.post("/api/v1/realtime/tickets", headers=_auth("tok-user-a")).json()["ticket"]
        with client.websocket_connect(
            "/api/v1/realtime/ws",
            headers={"Origin": user_origin},
        ) as ws1:
            ws1.send_text(json.dumps({"op": "auth", "ticket": t1}))
            assert json.loads(ws1.receive_text())["op"] == "ready"
            with client.websocket_connect(
                "/api/v1/realtime/ws",
                headers={"Origin": user_origin},
            ) as ws2:
                ws2.send_text(json.dumps({"op": "auth", "ticket": t2}))
                err_frame = json.loads(ws2.receive_text())
                assert err_frame["op"] == "error"
                assert err_frame["code"] == "CONNECTION_LIMIT"
                with pytest.raises(WebSocketDisconnect) as exc_cap:
                    ws2.receive_text()
                assert exc_cap.value.code == WS_CLOSE_SLOW_CLIENT

    # Direct hub cap check for max_connections_total=2.
    exp = clock.now() + timedelta(minutes=5)
    c1 = hub.register_connection(
        resolver.users["tok-user-a"], channel="user", session_expires_at=exp
    )
    c2 = hub.register_connection(
        resolver.admins["tok-admin"], channel="admin", session_expires_at=exp
    )
    with pytest.raises(ConnectionLimitExceededError, match="max_connections_total"):
        hub.register_connection(
            Principal(user_id="user-b", session_id="s-b", audience="core-client"),
            channel="user",
            session_expires_at=exp,
        )
    hub.unregister_connection(c1)
    hub.unregister_connection(c2)


def test_info01_jwt_rejects_non_int_time_claims_and_future_iat() -> None:
    priv_pem, pub_pem = generate_rsa_keypair_pem()
    clock = _FakeClock()
    mgr = JwtKeyManager(
        issuer="https://issuer.test",
        active_kid="k1",
        private_key_pem=priv_pem,
        public_key_pem=pub_pem,
        clock_skew_seconds=30,
        clock=clock,
    )
    now_ts = int(clock.now().timestamp())
    base_claims: dict[str, Any] = {
        "sub": "u1",
        "sid": "s1",
        "jti": "j1",
        "iss": "https://issuer.test",
        "aud": "core-client",
        "iat": now_ts,
        "nbf": now_ts,
        "exp": now_ts + 300,
        "typ": "access",
    }

    bad_cases: list[dict[str, Any]] = [
        {**base_claims, "exp": True},
        {**base_claims, "nbf": False},
        {**base_claims, "iat": True},
        {**base_claims, "exp": "9999999999"},
        {**base_claims, "nbf": "1"},
        {**base_claims, "iat": str(now_ts)},
        {**base_claims, "exp": float(now_ts + 300)},
        {**base_claims, "iat": now_ts + 120},
    ]
    for claims in bad_cases:
        tok = jwt.encode(claims, priv_pem, algorithm="RS256", headers={"kid": "k1"})
        with pytest.raises(InvalidTokenError):
            mgr.verify_access_token(tok, expected_audience="core-client")


def test_info06_redaction_scrubs_csrf_token_kv() -> None:
    assert redact_string("csrf_token=secret123") == f"csrf_token={REDACTED}"
    assert redact_string("csrf-token: abc-def") == f"csrf-token: {REDACTED}"
    assert redact_string("csrftoken=xyz789") == f"csrftoken={REDACTED}"
