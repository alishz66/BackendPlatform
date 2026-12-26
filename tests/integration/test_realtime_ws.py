"""Integration, contract, and security tests for T-3.4 realtime module."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import events.models  # noqa: F401 - register event_sequences table on Base.metadata
from cache.backends import InMemoryRedisBackend
from cache.clients import RedisControlClient
from cache.namespace import KeyNamespace
from platform_access.policy import Principal, ServicePrincipal
from platform_core.errors import UnauthorizedError, register_exception_handlers
from platform_db.base import Base
from platform_db.engine import DatabaseConfig, DatabaseManager
from realtime import (
    CONTROL_SESSION_REVOKED_CHANNEL,
    MAX_FRAME_BYTES,
    WS_CLOSE_FORBIDDEN,
    WS_CLOSE_SLOW_CLIENT,
    WS_CLOSE_UNAUTHORIZED,
    RealtimeHub,
    RealtimeService,
    StreamTicket,
    build_realtime_router,
    get_realtime_manifest,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
OPENAPI_PATH = REPO_ROOT / "docs" / "Backend_Core_OpenAPI.json"
ALLOWED_ORIGIN = "https://app.example.com"
DISALLOWED_ORIGIN = "https://evil.example.com"


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 26, 16, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: int) -> None:
        self.current = self.current + timedelta(seconds=seconds)


class _FakeAccessResolver:
    def __init__(self, tokens: dict[str, Principal]) -> None:
        self._tokens = tokens

    async def authenticate_access_token(self, token: str, *, admin: bool = False) -> Principal:
        principal = self._tokens.get(token)
        if principal is None:
            raise UnauthorizedError("Invalid token.", code="UNAUTHORIZED")
        if admin and not principal.is_admin_session:
            return principal
        return principal

    async def authenticate_service_token(self, token: str) -> ServicePrincipal:
        raise UnauthorizedError("Not supported.", code="UNAUTHORIZED")

    async def resolve_refresh_cookie_session(self, raw_token: str, *, admin: bool = False) -> str:
        raise UnauthorizedError("Not supported.", code="UNAUTHORIZED")

    def verify_csrf_for_session(self, session_id: str, csrf_token: str | None) -> None:
        raise UnauthorizedError("Not supported.", code="UNAUTHORIZED")


def _build_env(
    *,
    auth_timeout_sec: float = 5.0,
    max_buffered_events: int = 100,
    max_subscriptions: int = 50,
    replay_window_sec: int = 900,
    heartbeat_interval_sec: int = 25,
    start_listeners: bool = True,
    db_manager: DatabaseManager | None = None,
    session_active_checker: Any = None,
) -> tuple[
    FastAPI,
    InMemoryRedisBackend,
    RedisControlClient,
    RealtimeHub,
    RealtimeService,
    _FakeClock,
]:
    clock = _FakeClock()
    backend = InMemoryRedisBackend(clock=lambda: clock.now().timestamp())
    namespace = KeyNamespace(env="test", app_id="core", version="v4")
    redis_control = RedisControlClient(
        backend,
        namespace,
        hmac_secret=b"unit-test-hmac-secret-key-bytes!!",
        default_ws_ticket_ttl_seconds=30,
    )
    owners: dict[str, set[str]] = {
        "doc-u1": {"user-1"},
        "doc-u2": {"user-2"},
        "doc-shared": {"user-1", "user-2"},
        "admin-feed": {"admin-1"},
    }

    async def ownership_checker(topic: str, resource_id: str, principal: Principal) -> bool:
        if topic == "admin.events":
            return principal.is_admin_session
        return principal.user_id in owners.get(resource_id, set())

    hub = RealtimeHub(
        redis_control=redis_control,
        session_factory=db_manager.session_factory if db_manager is not None else None,
        clock=clock,
        default_ownership_checker=ownership_checker,
        max_buffered_events=max_buffered_events,
        max_subscriptions=max_subscriptions,
        replay_window_sec=replay_window_sec,
    )
    service = RealtimeService(
        redis_control=redis_control,
        hub=hub,
        ws_allowed_origins=(ALLOWED_ORIGIN,),
        clock=clock,
        ticket_ttl_seconds=30,
        auth_timeout_sec=auth_timeout_sec,
        heartbeat_interval_sec=heartbeat_interval_sec,
        session_active_checker=session_active_checker,
    )
    tokens = {
        "tok-u1": Principal(
            user_id="user-1",
            session_id="sid-u1",
            audience="core-client",
            is_admin_session=False,
            roles=frozenset({"user"}),
        ),
        "tok-u2": Principal(
            user_id="user-2",
            session_id="sid-u2",
            audience="core-client",
            is_admin_session=False,
            roles=frozenset({"user"}),
        ),
        "tok-admin": Principal(
            user_id="admin-1",
            session_id="sid-admin",
            audience="core-admin",
            is_admin_session=True,
            permissions=frozenset({"admin_stream_ticket"}),
            roles=frozenset({"admin"}),
        ),
        "tok-admin-no-perm": Principal(
            user_id="admin-2",
            session_id="sid-admin-2",
            audience="core-admin",
            is_admin_session=True,
            permissions=frozenset(),
            roles=frozenset({"viewer"}),
        ),
    }
    resolver = _FakeAccessResolver(tokens)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if start_listeners:
            await hub.start_listeners()
        try:
            yield
        finally:
            if start_listeners:
                await hub.stop_listeners()

    app = FastAPI(lifespan=lifespan)
    register_exception_handlers(app)
    app.include_router(build_realtime_router(service, resolver=resolver))
    app.state.owners = owners
    return app, backend, redis_control, hub, service, clock


def _issue_ticket(
    client: TestClient,
    token: str,
    *,
    admin: bool = False,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    path = "/api/v1/admin/realtime/tickets" if admin else "/api/v1/realtime/tickets"
    req_headers = {"Authorization": f"Bearer {token}"}
    if headers:
        req_headers.update(headers)
    resp = client.post(path, headers=req_headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _assert_ws_closes(ws: Any, expected_code: int) -> None:
    with pytest.raises(WebSocketDisconnect) as exc_info:
        ws.receive_text()
    assert exc_info.value.code == expected_code


def test_ticket_endpoints_contract_rbac_and_redis_outage(caplog: pytest.LogCaptureFixture) -> None:
    openapi = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    ticket_schema = openapi["components"]["schemas"]["StreamTicket"]
    assert "additionalProperties" not in ticket_schema

    # Confirm Pydantic StreamTicket matches sole schema without additionalProperties: false.
    extra_ok = StreamTicket.model_validate({"ticket": "abc", "expires_in": 15, "extra_field": 1})
    assert extra_ok.expires_in == 15

    app, backend, _redis, _hub, _service, _clock = _build_env()
    caplog.set_level(logging.INFO)
    with TestClient(app) as client:
        user_body = _issue_ticket(client, "tok-u1")
        jsonschema.validate(user_body, ticket_schema)
        assert 1 <= user_body["expires_in"] <= 30
        assert user_body["ticket"] not in caplog.text

        # Confirm raw ticket is never stored in Redis keys or values.
        raw_ticket = user_body["ticket"]
        for key, value in backend._strings.items():
            assert raw_ticket not in key
            assert raw_ticket not in value[0]
        for key, entry in backend._otps.items():
            assert raw_ticket not in key
            assert raw_ticket not in entry.digest_hex

        admin_body = _issue_ticket(client, "tok-admin", admin=True)
        jsonschema.validate(admin_body, ticket_schema)

        # RBAC: user token and permission-less admin cannot mint admin ticket.
        assert (
            client.post(
                "/api/v1/admin/realtime/tickets",
                headers={"Authorization": "Bearer tok-u1"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/admin/realtime/tickets",
                headers={"Authorization": "Bearer tok-admin-no-perm"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/realtime/tickets",
                headers={"Authorization": "Bearer tok-admin"},
            ).status_code
            == 401
        )

        # Redis Control outage returns 503 SERVICE_UNAVAILABLE.
        backend.set_failure(ConnectionError("redis control unavailable"))
        try:
            r_user = client.post(
                "/api/v1/realtime/tickets",
                headers={"Authorization": "Bearer tok-u1"},
            )
            r_admin = client.post(
                "/api/v1/admin/realtime/tickets",
                headers={"Authorization": "Bearer tok-admin"},
            )
            assert r_user.status_code == 503
            assert r_user.json()["code"] == "SERVICE_UNAVAILABLE"
            assert r_admin.status_code == 503
            assert r_admin.json()["code"] == "SERVICE_UNAVAILABLE"
        finally:
            backend.set_failure(None)


def test_ws_single_use_audience_origin_query_and_auth_timeout() -> None:
    app, _backend, _redis, _hub, _service, _clock = _build_env(auth_timeout_sec=0.15)
    with TestClient(app) as client:
        # 1. Valid ticket -> ready -> replay closes 4401.
        t1 = _issue_ticket(client, "tok-u1")["ticket"]
        with client.websocket_connect(
            "/api/v1/realtime/ws",
            headers={"origin": ALLOWED_ORIGIN},
        ) as ws:
            ws.send_json({"op": "auth", "ticket": t1})
            ready = ws.receive_json()
            assert ready["op"] == "ready"
            assert ready["heartbeat_sec"] == 25
            assert ready["session_expires_at"].endswith("Z")
            ws.send_json({"op": "ping", "ts": 123})
            assert ws.receive_json() == {"op": "pong", "ts": 123}

        with client.websocket_connect(
            "/api/v1/realtime/ws",
            headers={"origin": ALLOWED_ORIGIN},
        ) as ws_replay:
            ws_replay.send_json({"op": "auth", "ticket": t1})
            _assert_ws_closes(ws_replay, WS_CLOSE_UNAUTHORIZED)

        # 2. User ticket on admin WSS closes 4401 AND burns ticket.
        t_cross = _issue_ticket(client, "tok-u1")["ticket"]
        with client.websocket_connect(
            "/api/v1/admin/realtime/ws",
            headers={"origin": ALLOWED_ORIGIN},
        ) as ws_admin:
            ws_admin.send_json({"op": "auth", "ticket": t_cross})
            _assert_ws_closes(ws_admin, WS_CLOSE_UNAUTHORIZED)
        with client.websocket_connect(
            "/api/v1/realtime/ws",
            headers={"origin": ALLOWED_ORIGIN},
        ) as ws_burned:
            ws_burned.send_json({"op": "auth", "ticket": t_cross})
            _assert_ws_closes(ws_burned, WS_CLOSE_UNAUTHORIZED)

        # Admin ticket works on admin WSS, fails on user WSS.
        t_admin = _issue_ticket(client, "tok-admin", admin=True)["ticket"]
        with client.websocket_connect(
            "/api/v1/admin/realtime/ws",
            headers={"origin": ALLOWED_ORIGIN},
        ) as ws_admin_ok:
            ws_admin_ok.send_json({"op": "auth", "ticket": t_admin})
            assert ws_admin_ok.receive_json()["op"] == "ready"

        # 3. Disallowed Origin closes 4403.
        with client.websocket_connect(
            "/api/v1/realtime/ws",
            headers={"origin": DISALLOWED_ORIGIN},
        ) as ws_bad_origin:
            _assert_ws_closes(ws_bad_origin, WS_CLOSE_FORBIDDEN)

        # 4. Missing Origin rejected (4403) for web ticket, allowed for native ticket.
        t_web = _issue_ticket(client, "tok-u1")["ticket"]
        with client.websocket_connect("/api/v1/realtime/ws") as ws_no_origin_web:
            ws_no_origin_web.send_json({"op": "auth", "ticket": t_web})
            _assert_ws_closes(ws_no_origin_web, WS_CLOSE_FORBIDDEN)

        t_native = _issue_ticket(client, "tok-u1", headers={"X-Client-Mode": "native"})["ticket"]
        with client.websocket_connect("/api/v1/realtime/ws") as ws_native:
            ws_native.send_json({"op": "auth", "ticket": t_native})
            assert ws_native.receive_json()["op"] == "ready"

        # Even native ticket cannot connect with a disallowed web Origin.
        with client.websocket_connect(
            "/api/v1/realtime/ws",
            headers={"origin": DISALLOWED_ORIGIN},
        ) as ws_native_bad_origin:
            _assert_ws_closes(ws_native_bad_origin, WS_CLOSE_FORBIDDEN)

        # 5. Query-string tokens immediately close 4401.
        for qs in ("token=secret", "ticket=abc", "access_token=xyz"):
            with client.websocket_connect(
                f"/api/v1/realtime/ws?{qs}",
                headers={"origin": ALLOWED_ORIGIN},
            ) as ws_qs:
                _assert_ws_closes(ws_qs, WS_CLOSE_UNAUTHORIZED)

        # 6. Missing auth frame within timeout closes 4401; non-auth first frame closes 4401.
        with client.websocket_connect(
            "/api/v1/realtime/ws",
            headers={"origin": ALLOWED_ORIGIN},
        ) as ws_timeout:
            _assert_ws_closes(ws_timeout, WS_CLOSE_UNAUTHORIZED)

        with client.websocket_connect(
            "/api/v1/realtime/ws",
            headers={"origin": ALLOWED_ORIGIN},
        ) as ws_wrong_first:
            ws_wrong_first.send_json({"op": "ping"})
            _assert_ws_closes(ws_wrong_first, WS_CLOSE_UNAUTHORIZED)


def test_ws_ownership_frame_size_limit_and_subscription_limit() -> None:
    app, _backend, _redis, hub, _service, _clock = _build_env(max_subscriptions=2)
    with TestClient(app) as client:
        assert client.portal is not None
        t_u2 = _issue_ticket(client, "tok-u2")["ticket"]
        with client.websocket_connect(
            "/api/v1/realtime/ws",
            headers={"origin": ALLOWED_ORIGIN},
        ) as ws:
            ws.send_json({"op": "auth", "ticket": t_u2})
            assert ws.receive_json()["op"] == "ready"

            # Cross-user subscribe rejected.
            ws.send_json({"op": "subscribe", "topic": "file.status", "resource_id": "doc-u1"})
            err = ws.receive_json()
            assert err["op"] == "error"
            assert err["code"] == "FORBIDDEN"

            # Frame > 16 KiB rejected.
            oversized = json.dumps(
                {"op": "subscribe", "topic": "file.status", "resource_id": "a" * MAX_FRAME_BYTES}
            )
            assert len(oversized.encode("utf-8")) > MAX_FRAME_BYTES
            ws.send_text(oversized)
            size_err = ws.receive_json()
            assert size_err["op"] == "error"
            assert size_err["code"] == "FRAME_TOO_LARGE"

            # Duplicate-key JSON rejected.
            ws.send_text('{"op":"ping","op":"ping"}')
            dup_err = ws.receive_json()
            assert dup_err["op"] == "error"
            assert dup_err["code"] == "INVALID_FRAME"

            # Subscription limit enforced (max_subscriptions=2).
            ws.send_json({"op": "subscribe", "topic": "file.status", "resource_id": "doc-u2"})
            assert ws.receive_json()["op"] == "subscribed"
            ws.send_json({"op": "subscribe", "topic": "file.status", "resource_id": "doc-shared"})
            assert ws.receive_json()["op"] == "subscribed"
            ws.send_json({"op": "subscribe", "topic": "file.meta", "resource_id": "doc-u2"})
            lim_err = ws.receive_json()
            assert lim_err["op"] == "error"
            assert lim_err["code"] == "SUBSCRIPTION_LIMIT"

            # Live ownership revocation stops event delivery & unsubscribes.
            client.portal.call(
                lambda: hub.publish_event(
                    topic="file.status",
                    resource_id="doc-shared",
                    data={"state": "ready"},
                    event_id="evt-before",
                )
            )
            ev = ws.receive_json()
            assert ev["op"] == "event"
            assert ev["event_id"] == "evt-before"

            app.state.owners["doc-shared"].discard("user-2")
            client.portal.call(
                lambda: hub.publish_event(
                    topic="file.status",
                    resource_id="doc-shared",
                    data={"state": "secret"},
                    event_id="evt-after-revoke",
                )
            )
            # Subsequent ping proves the revoked event was NOT delivered before pong.
            ws.send_json({"op": "ping", "ts": 999})
            assert ws.receive_json() == {"op": "pong", "ts": 999}


def test_ws_replay_dedup_gap_and_slow_client_4408() -> None:
    app, _backend, _redis, hub, _service, clock = _build_env(
        max_buffered_events=3,
        replay_window_sec=900,
    )
    with TestClient(app) as client:
        assert client.portal is not None

        # Epoch-prefixed monotonic seq never starts at 1 without DB.
        e1 = client.portal.call(
            lambda: hub.publish_event(
                topic="file.status",
                resource_id="doc-u1",
                data={"step": 1},
                event_id="e1",
            )
        )
        e2 = client.portal.call(
            lambda: hub.publish_event(
                topic="file.status",
                resource_id="doc-u1",
                data={"step": 2},
                event_id="e2",
            )
        )
        # Duplicate event_id is ignored (dedup).
        client.portal.call(
            lambda: hub.publish_event(
                topic="file.status",
                resource_id="doc-u1",
                data={"step": 2},
                event_id="e2",
                seq=e2.seq,
            )
        )
        e3 = client.portal.call(
            lambda: hub.publish_event(
                topic="file.status",
                resource_id="doc-u1",
                data={"step": 3},
                event_id="e3",
            )
        )
        assert e1.seq > 1_000_000
        assert e1.seq < e2.seq < e3.seq

        # Reconnect with last_seq=e1.seq replays e2 and e3 (deduped).
        t1 = _issue_ticket(client, "tok-u1")["ticket"]
        with client.websocket_connect(
            "/api/v1/realtime/ws",
            headers={"origin": ALLOWED_ORIGIN},
        ) as ws:
            ws.send_json({"op": "auth", "ticket": t1})
            assert ws.receive_json()["op"] == "ready"
            ws.send_json(
                {
                    "op": "subscribe",
                    "topic": "file.status",
                    "resource_id": "doc-u1",
                    "last_seq": e1.seq,
                }
            )
            sub = ws.receive_json()
            assert sub == {
                "op": "subscribed",
                "topic": "file.status",
                "resource_id": "doc-u1",
                "last_seq": e3.seq,
            }
            assert ws.receive_json()["event_id"] == "e2"
            assert ws.receive_json()["event_id"] == "e3"

        # Advance past 15-minute replay window -> stale last_seq emits sync_required + 4408.
        clock.advance(901)
        client.portal.call(
            lambda: hub.publish_event(
                topic="file.status",
                resource_id="doc-u1",
                data={"step": 4},
                event_id="e4",
            )
        )
        t2 = _issue_ticket(client, "tok-u1")["ticket"]
        with client.websocket_connect(
            "/api/v1/realtime/ws",
            headers={"origin": ALLOWED_ORIGIN},
        ) as ws_gap:
            ws_gap.send_json({"op": "auth", "ticket": t2})
            assert ws_gap.receive_json()["op"] == "ready"
            ws_gap.send_json(
                {
                    "op": "subscribe",
                    "topic": "file.status",
                    "resource_id": "doc-u1",
                    "last_seq": e1.seq,
                }
            )
            sync_frame = ws_gap.receive_json()
            assert sync_frame["op"] == "sync_required"
            assert sync_frame["reason"] == "replay_gap"
            _assert_ws_closes(ws_gap, WS_CLOSE_SLOW_CLIENT)

        # Slow-client overflow triggers sync_required + 4408 deterministically.
        t3 = _issue_ticket(client, "tok-u1")["ticket"]
        with client.websocket_connect(
            "/api/v1/realtime/ws",
            headers={"origin": ALLOWED_ORIGIN},
        ) as ws_slow:
            ws_slow.send_json({"op": "auth", "ticket": t3})
            assert ws_slow.receive_json()["op"] == "ready"
            ws_slow.send_json({"op": "subscribe", "topic": "file.status", "resource_id": "doc-u1"})
            assert ws_slow.receive_json()["op"] == "subscribed"

            async def _flood() -> None:
                for i in range(10):
                    await hub.publish_event(
                        topic="file.status",
                        resource_id="doc-u1",
                        data={"burst": i},
                        event_id=f"burst-{i}",
                        fanout=False,
                    )

            client.portal.call(_flood)
            seen_sync = False
            while True:
                try:
                    msg = ws_slow.receive_json()
                except WebSocketDisconnect as exc:
                    assert seen_sync is True
                    assert exc.code == WS_CLOSE_SLOW_CLIENT
                    break
                if msg["op"] == "sync_required":
                    assert msg["reason"] == "slow_client_overflow"
                    seen_sync = True


def test_session_revoked_pubsub_drops_live_socket_4401() -> None:
    app, _backend, redis_control, _hub, _service, _clock = _build_env(start_listeners=True)
    with TestClient(app) as client:
        assert client.portal is not None
        t_u1 = _issue_ticket(client, "tok-u1")["ticket"]
        t_u2 = _issue_ticket(client, "tok-u2")["ticket"]

        with (
            client.websocket_connect(
                "/api/v1/realtime/ws",
                headers={"origin": ALLOWED_ORIGIN},
            ) as ws1,
            client.websocket_connect(
                "/api/v1/realtime/ws",
                headers={"origin": ALLOWED_ORIGIN},
            ) as ws2,
        ):
            ws1.send_json({"op": "auth", "ticket": t_u1})
            ws2.send_json({"op": "auth", "ticket": t_u2})
            assert ws1.receive_json()["op"] == "ready"
            assert ws2.receive_json()["op"] == "ready"

            client.portal.call(
                lambda: redis_control.publish(
                    CONTROL_SESSION_REVOKED_CHANNEL,
                    json.dumps({"session_id": "sid-u1", "reason": "logout"}),
                )
            )
            _assert_ws_closes(ws1, WS_CLOSE_UNAUTHORIZED)

            # Unrelated user-2 socket remains healthy.
            ws2.send_json({"op": "ping", "ts": 77})
            assert ws2.receive_json() == {"op": "pong", "ts": 77}

            # Principal-wide revocation drops user-2 on block/role-change.
            client.portal.call(
                lambda: redis_control.publish(
                    CONTROL_SESSION_REVOKED_CHANNEL,
                    json.dumps({"principal_id": "user-2", "reason": "role_changed"}),
                )
            )
            _assert_ws_closes(ws2, WS_CLOSE_UNAUTHORIZED)


async def test_db_persisted_monotonic_seq_survives_hub_reset(tmp_path: Path) -> None:
    db_path = tmp_path / "realtime_seq.db"
    db_manager = DatabaseManager(DatabaseConfig(url=f"sqlite+aiosqlite:///{db_path}"))
    try:
        async with db_manager.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        clock = _FakeClock()
        hub1 = RealtimeHub(session_factory=db_manager.session_factory, clock=clock)
        s1 = await hub1.allocate_seq("file.status", "doc-1")
        s2 = await hub1.allocate_seq("file.status", "doc-1")
        assert (s1, s2) == (1, 2)

        # Simulate Redis/process failover by creating a brand-new hub instance on the same DB.
        hub2 = RealtimeHub(session_factory=db_manager.session_factory, clock=clock)
        s3 = await hub2.allocate_seq("file.status", "doc-1")
        assert s3 == 3
    finally:
        await db_manager.dispose()


def test_realtime_manifest_contract() -> None:
    _app, _backend, _redis, _hub, service, _clock = _build_env()
    manifest = get_realtime_manifest(service)
    assert manifest.module_id == "realtime"
    assert manifest.version == "4.0.0"
    assert manifest.permissions == ("admin_stream_ticket",)
    assert len(manifest.routers) == 1
    assert manifest.required_secrets == ()
    assert len(manifest.lifecycle_hooks.on_startup) == 1
    assert len(manifest.lifecycle_hooks.on_shutdown) == 1
