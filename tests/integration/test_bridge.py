"""Integration, contract, security, and migration tests for T-5.1 API Bridge."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt
import pyotp
import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi import FastAPI
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError

import bridge.models  # noqa: F401 - register bridge tables on Base.metadata
from audit.models import AuditLogRecord
from audit.service import AuditService
from bridge.config import (
    MAX_ARGUMENTS_JSON_BYTES,
    BridgeConfig,
    BridgeToolContext,
    BridgeToolDefinition,
    TrustedDeployment,
)
from bridge.manifest import BRIDGE_PERMISSIONS, build_bridge_router, get_bridge_manifest
from bridge.models import BridgeGrantRecord
from bridge.service import BridgeService
from cache.backends import InMemoryRedisBackend
from cache.clients import RedisControlClient
from cache.namespace import KeyNamespace
from database.idempotency import IdempotencyService
from identity.config import IdentityConfig
from identity.models import AdminMfaRecord, UserRecord
from identity.service import IdentityService
from platform_access.policy import AccessResolver, Principal, ServicePrincipal
from platform_core.errors import (
    ForbiddenError,
    ServiceUnavailableError,
    ValidationAppError,
    register_exception_handlers,
)
from platform_db.base import Base
from platform_db.engine import DatabaseConfig, DatabaseManager
from platform_identity.jwt_keys import (
    JWT_ALGORITHM,
    JwtKeyManager,
    generate_rsa_keypair_pem,
)
from platform_identity.passwords import PasswordHasherService
from platform_identity.tokens import TokenManager
from security.csrf import CSRFProtector
from security.ssrf import SSRFValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
OPENAPI_PATH = REPO_ROOT / "docs" / "Backend_Core_OpenAPI.json"

BRIDGE_6_OPS: dict[str, tuple[str, str]] = {
    "get_admin_connections": ("GET", "/api/v1/admin/connections"),
    "post_admin_connections": ("POST", "/api/v1/admin/connections"),
    "post_admin_connections_id_accept": ("POST", "/api/v1/admin/connections/{id}/accept"),
    "delete_admin_connections_id": ("DELETE", "/api/v1/admin/connections/{id}"),
    "get_bridge_tools": ("GET", "/api/v1/bridge/tools"),
    "post_bridge_invoke": ("POST", "/api/v1/bridge/invoke"),
}

ALL_SCOPES: frozenset[str] = frozenset(
    {
        "get_bridge_tools",
        "post_bridge_invoke",
        "records.read",
        "records.write",
        "disabled.read",
        "nopolicy.read",
        "noowner.read",
        "boom.read",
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


class _StubResolver(AccessResolver):
    def __init__(self, identity_service: IdentityService | None = None) -> None:
        self._identity = identity_service
        self.admins: dict[str, Principal] = {
            "src-admin-tok": Principal(
                user_id="admin-src",
                session_id="s-src",
                audience="panel",
                is_admin_session=True,
                permissions=frozenset(BRIDGE_PERMISSIONS),
            ),
            "dst-admin-tok": Principal(
                user_id="admin-dst",
                session_id="s-dst",
                audience="panel",
                is_admin_session=True,
                permissions=frozenset(BRIDGE_PERMISSIONS),
            ),
            "other-admin-tok": Principal(
                user_id="admin-other",
                session_id="s-oth",
                audience="panel",
                is_admin_session=True,
                permissions=frozenset(BRIDGE_PERMISSIONS),
            ),
        }
        self.service_tokens: dict[str, ServicePrincipal] = {}

    async def authenticate_access_token(self, token: str, *, admin: bool = False) -> Principal:
        if admin and token in self.admins:
            return self.admins[token]
        if self._identity is not None:
            return await self._identity.authenticate_access_token(token, admin=admin)
        raise ServiceUnavailableError("No identity service configured.")

    async def authenticate_service_token(self, token: str) -> ServicePrincipal:
        if token in self.service_tokens:
            return self.service_tokens[token]
        if self._identity is not None:
            return await self._identity.authenticate_service_token(token)
        raise ServiceUnavailableError("No identity service configured.")

    async def resolve_refresh_cookie_session(self, raw_token: str, *, admin: bool = False) -> str:
        raise NotImplementedError

    def verify_csrf_for_session(self, session_id: str, csrf_token: str | None) -> None:
        raise NotImplementedError


def _make_config(
    deployment_id: str,
    *,
    enabled: bool = True,
    enabled_modules: frozenset[str] = frozenset({"records"}),
    max_grant_ttl: timedelta = timedelta(days=7),
    max_connections_returned: int = 100,
    revoked_retention: timedelta = timedelta(days=30),
    allowed_scopes: frozenset[str] = ALL_SCOPES,
) -> BridgeConfig:
    deps = {
        "app-a": TrustedDeployment(
            deployment_id="app-a",
            base_url="https://app-a.example.test",
            audience="app-a-service",
            issuer="https://idp.example.test",
            owner="team-a",
            environment="production",
            allowed_scopes=allowed_scopes,
        ),
        "app-b": TrustedDeployment(
            deployment_id="app-b",
            base_url="https://app-b.example.test",
            audience="app-b-service",
            issuer="https://idp.example.test",
            owner="team-b",
            environment="production",
            allowed_scopes=allowed_scopes,
        ),
        "app-c": TrustedDeployment(
            deployment_id="app-c",
            base_url="https://app-c.example.test",
            audience="app-c-service",
            issuer="https://idp.example.test",
            owner="team-c",
            environment="production",
            allowed_scopes=allowed_scopes,
        ),
    }
    return BridgeConfig(
        enabled=enabled,
        deployment_id=deployment_id,
        service_audience=f"{deployment_id}-service",
        trusted_issuers=frozenset({"https://idp.example.test"}),
        deployments=deps,
        allowed_outbound_hosts=frozenset(
            {"app-a.example.test", "app-b.example.test", "app-c.example.test"}
        ),
        enabled_modules=enabled_modules,
        max_grant_ttl=max_grant_ttl,
        max_connections_returned=max_connections_returned,
        revoked_retention=revoked_retention,
    )


def _make_tools(
    captured_contexts: list[BridgeToolContext] | None = None,
    invoke_counter: list[int] | None = None,
) -> list[BridgeToolDefinition]:
    async def _allow(_ctx: BridgeToolContext) -> bool:
        return True

    async def _deny(_ctx: BridgeToolContext) -> bool:
        return False

    async def _raise_check(_ctx: BridgeToolContext) -> bool:
        raise RuntimeError("policy backend down")

    async def _read_record(ctx: BridgeToolContext) -> dict[str, Any]:
        if captured_contexts is not None:
            captured_contexts.append(ctx)
        if invoke_counter is not None:
            invoke_counter.append(1)
        return {
            "record_id": ctx.arguments["record_id"],
            "status": "ok",
            "secret": "MUST_BE_REDACTED",
            "internal_note": "MUST_BE_STRIPPED",
        }

    async def _boom(_ctx: BridgeToolContext) -> dict[str, Any]:
        raise RuntimeError("sensitive internal stack detail")

    strict_schema: dict[str, Any] = {
        "type": "object",
        "properties": {"record_id": {"type": "string", "minLength": 1}},
        "required": ["record_id"],
        "additionalProperties": False,
    }
    return [
        BridgeToolDefinition(
            name="records.get",
            module_id="records",
            scope="records.read",
            description="Read a record by ID.",
            input_schema=strict_schema,
            handler=_read_record,
            policy_check=_allow,
            ownership_check=_allow,
            sanitized_output_keys=frozenset({"record_id", "status", "secret"}),
        ),
        BridgeToolDefinition(
            name="records.write",
            module_id="records",
            scope="records.write",
            description="Write a record.",
            input_schema=strict_schema,
            handler=_read_record,
            policy_check=_allow,
            ownership_check=_allow,
        ),
        BridgeToolDefinition(
            name="disabled.get",
            module_id="disabled_mod",
            scope="disabled.read",
            description="Disabled module tool.",
            input_schema=strict_schema,
            handler=_read_record,
            policy_check=_allow,
            ownership_check=_allow,
        ),
        BridgeToolDefinition(
            name="nopolicy.get",
            module_id="records",
            scope="nopolicy.read",
            description="Missing policy check.",
            input_schema=strict_schema,
            handler=_read_record,
            policy_check=None,
            ownership_check=_allow,
        ),
        BridgeToolDefinition(
            name="policy_deny.get",
            module_id="records",
            scope="records.read",
            description="Denied policy check.",
            input_schema=strict_schema,
            handler=_read_record,
            policy_check=_deny,
            ownership_check=_allow,
        ),
        BridgeToolDefinition(
            name="policy_err.get",
            module_id="records",
            scope="records.read",
            description="Errored policy check.",
            input_schema=strict_schema,
            handler=_read_record,
            policy_check=_raise_check,
            ownership_check=_allow,
        ),
        BridgeToolDefinition(
            name="noowner.get",
            module_id="records",
            scope="noowner.read",
            description="Missing ownership check.",
            input_schema=strict_schema,
            handler=_read_record,
            policy_check=_allow,
            ownership_check=None,
            requires_resource_ownership=True,
        ),
        BridgeToolDefinition(
            name="owner_deny.get",
            module_id="records",
            scope="records.read",
            description="Denied ownership check.",
            input_schema=strict_schema,
            handler=_read_record,
            policy_check=_allow,
            ownership_check=_deny,
        ),
        BridgeToolDefinition(
            name="owner_err.get",
            module_id="records",
            scope="records.read",
            description="Errored ownership check.",
            input_schema=strict_schema,
            handler=_read_record,
            policy_check=_allow,
            ownership_check=_raise_check,
        ),
        BridgeToolDefinition(
            name="boom.get",
            module_id="records",
            scope="boom.read",
            description="Failing handler.",
            input_schema=strict_schema,
            handler=_boom,
            policy_check=_allow,
            ownership_check=_allow,
        ),
    ]


def _alembic_cfg(db_path: Path) -> AlembicConfig:
    cfg = AlembicConfig(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    return cfg


def test_alembic_0009_bridge_upgrade_downgrade_upgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "bridge_mig.db"
    cfg = _alembic_cfg(db_path)

    command.upgrade(cfg, "0009_bridge")
    sync_engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        insp = inspect(sync_engine)
        assert "bridge_grants" in insp.get_table_names()
        cols = {c["name"] for c in insp.get_columns("bridge_grants")}
        assert {
            "id",
            "source",
            "target",
            "scopes_json",
            "expires_at",
            "state",
            "requested_by",
            "accepted_by",
            "revoked_by",
            "revoked_at",
            "version",
            "created_at",
            "updated_at",
        }.issubset(cols)
        idx_names = {ix["name"] for ix in insp.get_indexes("bridge_grants")}
        assert {
            "ix_bridge_grants_state_expires",
            "ix_bridge_grants_source_target",
            "ix_bridge_grants_created_id",
        }.issubset(idx_names)
    finally:
        sync_engine.dispose()

    command.downgrade(cfg, "0008_billing")
    sync_engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        assert "bridge_grants" not in inspect(sync_engine).get_table_names()
    finally:
        sync_engine.dispose()

    command.upgrade(cfg, "0009_bridge")
    sync_engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        assert "bridge_grants" in inspect(sync_engine).get_table_names()
    finally:
        sync_engine.dispose()


def test_openapi_exact_parity_and_manifest() -> None:
    spec = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    manifest = get_bridge_manifest()
    assert manifest.module_id == "bridge"
    assert manifest.permissions == BRIDGE_PERMISSIONS
    assert len(manifest.permissions) == 6

    db_cfg = DatabaseConfig(url="sqlite+aiosqlite:///:memory:")
    db = DatabaseManager(db_cfg)
    svc = BridgeService(
        session_factory=db.session_factory,
        idempotency=IdempotencyService(db.session_factory),
        config=_make_config("app-a"),
    )
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(build_bridge_router(svc, resolver=_StubResolver()))
    live = app.openapi()

    expected_ops: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for path, methods in spec["paths"].items():
        for method, op in methods.items():
            if isinstance(op, dict) and op.get("x-module") == "bridge":
                expected_ops[op["operationId"]] = (method.upper(), f"/api/v1{path}", op)

    assert set(expected_ops.keys()) == set(BRIDGE_6_OPS.keys())

    live_ops: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for path, methods in live["paths"].items():
        for method, op in methods.items():
            if isinstance(op, dict) and op.get("x-module") == "bridge":
                live_ops[op["operationId"]] = (method.upper(), path, op)

    assert set(live_ops.keys()) == set(expected_ops.keys())
    for op_id, (exp_method, exp_path, exp_op) in expected_ops.items():
        live_method, live_path, live_op = live_ops[op_id]
        assert (live_method, live_path) == (exp_method, exp_path)
        assert live_op.get("tags") == exp_op.get("tags")
        assert live_op.get("x-access") == exp_op.get("x-access")
        assert live_op.get("x-permission") == op_id
        exp_headers = {
            p["name"]
            for p in exp_op.get("parameters", [])
            if p.get("in") == "header" and p.get("required")
        }
        live_headers = {
            p["name"]
            for p in live_op.get("parameters", [])
            if p.get("in") == "header" and p.get("required")
        }
        assert live_headers == exp_headers

    grant_schema = live["components"]["schemas"]["Grant"]
    assert set(grant_schema["properties"].keys()) == {
        "id",
        "source",
        "target",
        "scopes",
        "expires_at",
        "state",
    }
    assert grant_schema.get("additionalProperties") is False
    assert "version" not in grant_schema["properties"]


def test_default_deny_and_ssrf_registry_guards() -> None:
    default_cfg = BridgeConfig()
    assert default_cfg.enabled is False
    assert default_cfg.deployments == {}
    assert default_cfg.trusted_issuers == frozenset()

    for bad_url in (
        "http://app-b.example.test",
        "https://127.0.0.1",
        "https://169.254.169.254",
        "https://user:pass@app-b.example.test",
        "https://evil.example.net",
    ):
        with pytest.raises(SSRFValidationError):
            BridgeConfig(
                enabled=True,
                deployment_id="app-a",
                trusted_issuers=frozenset({"https://idp.example.test"}),
                allowed_outbound_hosts=frozenset({"app-b.example.test"}),
                deployments={
                    "app-b": TrustedDeployment(
                        deployment_id="app-b",
                        base_url=bad_url,
                        audience="app-b-svc",
                        issuer="https://idp.example.test",
                        owner="team-b",
                        environment="production",
                        allowed_scopes=frozenset({"records.read"}),
                    )
                },
            )


@pytest.fixture()
async def bridge_env() -> AsyncIterator[dict[str, Any]]:
    clock = _FakeClock()
    db = DatabaseManager(DatabaseConfig(url="sqlite+aiosqlite:///:memory:"))
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    encryption = _TestEncryption()
    redis_backend = InMemoryRedisBackend(clock=lambda: clock.now().timestamp())
    redis_control = RedisControlClient(
        redis_backend,
        namespace=KeyNamespace(env="test", app_id="bridge-test"),
        hmac_secret=b"bridge-test-secret-key-32bytes!!",
    )
    audit = AuditService(db.session_factory, clock=clock)
    idempotency = IdempotencyService(db.session_factory, clock=clock)

    priv_pem, pub_pem = generate_rsa_keypair_pem()
    jwt_keys = JwtKeyManager(
        issuer="https://idp.example.test",
        active_kid="k1",
        private_key_pem=priv_pem,
        public_key_pem=pub_pem,
        clock=clock,
    )
    identity_svc = IdentityService(
        session_factory=db.session_factory,
        redis_control=redis_control,
        jwt_keys=jwt_keys,
        token_manager=TokenManager(pepper="test-secret-key-bridge-32bytes!!"),
        csrf_protector=CSRFProtector(secret="test-csrf-key-bridge-32bytes!!!!"),
        password_hasher=PasswordHasherService(),
        encryption=encryption,
        hmac_secret="test-hmac-key-bridge-32bytes!!!!",
        config=IdentityConfig(
            app_id="app-b",
            issuer="https://idp.example.test",
        ),
        clock=clock,
        audit_service=audit,
    )

    dst_secret = pyotp.random_base32(length=32)
    src_secret = pyotp.random_base32(length=32)
    async with db.session_factory() as session:
        session.add_all(
            [
                UserRecord(id="admin-src", name="Src Admin", status="active"),
                UserRecord(id="admin-dst", name="Dst Admin", status="active"),
                UserRecord(id="admin-other", name="Other Admin", status="active"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                AdminMfaRecord(
                    user_id="admin-dst",
                    totp_secret_encrypted_ref=encryption.encrypt(
                        dst_secret.encode("utf-8"), context="admin_mfa:admin-dst"
                    ),
                    enabled=True,
                ),
                AdminMfaRecord(
                    user_id="admin-src",
                    totp_secret_encrypted_ref=encryption.encrypt(
                        src_secret.encode("utf-8"), context="admin_mfa:admin-src"
                    ),
                    enabled=True,
                ),
            ]
        )
        await session.commit()

    captured_contexts: list[BridgeToolContext] = []
    invoke_counter: list[int] = []
    src_svc = BridgeService(
        session_factory=db.session_factory,
        idempotency=idempotency,
        config=_make_config("app-a"),
        redis_control=redis_control,
        encryption=encryption,
        audit_service=audit,
        clock=clock,
    )
    dst_svc = BridgeService(
        session_factory=db.session_factory,
        idempotency=idempotency,
        config=_make_config("app-b"),
        tools=_make_tools(captured_contexts, invoke_counter),
        redis_control=redis_control,
        encryption=encryption,
        audit_service=audit,
        clock=clock,
    )
    other_svc = BridgeService(
        session_factory=db.session_factory,
        idempotency=idempotency,
        config=_make_config("app-c"),
        redis_control=redis_control,
        encryption=encryption,
        audit_service=audit,
        clock=clock,
    )
    resolver = _StubResolver(identity_svc)

    src_app = FastAPI()
    register_exception_handlers(src_app)
    src_app.include_router(build_bridge_router(src_svc, resolver=resolver))

    dst_app = FastAPI()
    register_exception_handlers(dst_app)
    dst_app.include_router(build_bridge_router(dst_svc, resolver=resolver))

    other_app = FastAPI()
    register_exception_handlers(other_app)
    other_app.include_router(build_bridge_router(other_svc, resolver=resolver))

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=src_app), base_url="http://src.test"
        ) as src_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=dst_app), base_url="http://dst.test"
        ) as dst_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://other.test"
        ) as other_client,
    ):
        yield {
            "clock": clock,
            "db": db,
            "redis_backend": redis_backend,
            "jwt_keys": jwt_keys,
            "src_svc": src_svc,
            "dst_svc": dst_svc,
            "other_svc": other_svc,
            "src_client": src_client,
            "dst_client": dst_client,
            "other_client": other_client,
            "dst_secret": dst_secret,
            "src_secret": src_secret,
            "captured_contexts": captured_contexts,
            "invoke_counter": invoke_counter,
        }

    await db.dispose()


def _totp_at(secret: str, clock: _FakeClock) -> str:
    return pyotp.TOTP(secret, digits=6, interval=30).at(int(clock.now().timestamp()))


async def _create_grant(
    env: dict[str, Any],
    *,
    scopes: list[str] | None = None,
    ttl_seconds: int = 3600,
    idem_key: str = "create-1",
) -> dict[str, Any]:
    expires = (env["clock"].now() + timedelta(seconds=ttl_seconds)).isoformat()
    resp = await env["src_client"].post(
        "/api/v1/admin/connections",
        headers={
            "Authorization": "Bearer src-admin-tok",
            "Idempotency-Key": idem_key,
        },
        json={
            "target": "app-b",
            "scopes": scopes or ["get_bridge_tools", "post_bridge_invoke", "records.read"],
            "expires_at": expires,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _accept_grant(
    env: dict[str, Any],
    grant_id: str,
    *,
    idem_key: str = "accept-1",
) -> dict[str, Any]:
    code = _totp_at(env["dst_secret"], env["clock"])
    resp = await env["dst_client"].post(
        f"/api/v1/admin/connections/{grant_id}/accept",
        headers={
            "Authorization": "Bearer dst-admin-tok",
            "Idempotency-Key": idem_key,
        },
        json={"code": code},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_bridge_disabled_flag_denies_all_service_calls(bridge_env: dict[str, Any]) -> None:
    disabled_svc = BridgeService(
        session_factory=bridge_env["db"].session_factory,
        idempotency=IdempotencyService(bridge_env["db"].session_factory),
        config=_make_config("app-a", enabled=False),
    )
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(build_bridge_router(disabled_svc, resolver=_StubResolver()))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://off.test"
    ) as client:
        resp = await client.get(
            "/api/v1/admin/connections",
            headers={"Authorization": "Bearer src-admin-tok"},
        )
        assert resp.status_code == 403
        assert resp.json()["code"] == "BRIDGE_DISABLED"


async def test_create_validation_source_ne_target_ttl_and_hides_version(
    bridge_env: dict[str, Any],
) -> None:
    src = bridge_env["src_client"]
    clock: _FakeClock = bridge_env["clock"]
    future = (clock.now() + timedelta(hours=1)).isoformat()

    # Body attempting to spoof `source` is rejected (`extra="forbid"`).
    r_spoof = await src.post(
        "/api/v1/admin/connections",
        headers={"Authorization": "Bearer src-admin-tok", "Idempotency-Key": "k-spoof"},
        json={
            "source": "evil",
            "target": "app-b",
            "scopes": ["records.read"],
            "expires_at": future,
        },
    )
    assert r_spoof.status_code == 422

    # source == target rejected at service + DB constraint level.
    r_self = await src.post(
        "/api/v1/admin/connections",
        headers={"Authorization": "Bearer src-admin-tok", "Idempotency-Key": "k-self"},
        json={"target": "app-a", "scopes": ["records.read"], "expires_at": future},
    )
    assert r_self.status_code == 422
    assert r_self.json()["code"] == "INVALID_BRIDGE_TARGET"

    async with bridge_env["db"].session_factory() as session:
        session.add(
            BridgeGrantRecord(
                id="bad-self",
                source="app-a",
                target="app-a",
                scopes_json=["records.read"],
                expires_at=clock.now() + timedelta(hours=1),
                state="pending",
                requested_by="admin-src",
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

    # Untrusted target / SSRF URL rejected.
    r_url = await src.post(
        "/api/v1/admin/connections",
        headers={"Authorization": "Bearer src-admin-tok", "Idempotency-Key": "k-url"},
        json={
            "target": "https://169.254.169.254/latest",
            "scopes": ["records.read"],
            "expires_at": future,
        },
    )
    assert r_url.status_code == 403
    assert r_url.json()["code"] == "UNTRUSTED_TARGET"

    # Expired / excessive TTL / naive timestamp rejected.
    r_past = await src.post(
        "/api/v1/admin/connections",
        headers={"Authorization": "Bearer src-admin-tok", "Idempotency-Key": "k-past"},
        json={
            "target": "app-b",
            "scopes": ["records.read"],
            "expires_at": (clock.now() - timedelta(seconds=1)).isoformat(),
        },
    )
    assert r_past.status_code == 422

    r_ttl = await src.post(
        "/api/v1/admin/connections",
        headers={"Authorization": "Bearer src-admin-tok", "Idempotency-Key": "k-ttl"},
        json={
            "target": "app-b",
            "scopes": ["records.read"],
            "expires_at": (clock.now() + timedelta(days=30)).isoformat(),
        },
    )
    assert r_ttl.status_code == 422
    assert r_ttl.json()["code"] == "GRANT_TTL_EXCEEDED"

    # Valid grant sets source strictly from config and hides internal `version`.
    g1 = await _create_grant(bridge_env, idem_key="k-valid")
    assert set(g1.keys()) == {"id", "source", "target", "scopes", "expires_at", "state"}
    assert "version" not in g1
    assert g1["source"] == "app-a"
    assert g1["state"] == "pending"

    # Idempotency replay returns identical grant; different payload returns 409.
    g1_replay = await _create_grant(bridge_env, idem_key="k-valid")
    assert g1_replay == g1

    r_conflict = await src.post(
        "/api/v1/admin/connections",
        headers={"Authorization": "Bearer src-admin-tok", "Idempotency-Key": "k-valid"},
        json={"target": "app-c", "scopes": ["records.read"], "expires_at": future},
    )
    assert r_conflict.status_code == 409


async def test_accept_mfa_anti_replay_target_authority_and_redis_outage(
    bridge_env: dict[str, Any],
) -> None:
    clock: _FakeClock = bridge_env["clock"]
    g1 = await _create_grant(bridge_env, idem_key="acc-g1")
    g2 = await _create_grant(bridge_env, idem_key="acc-g2")

    # Source side cannot accept its own outgoing grant.
    r_src = await bridge_env["src_client"].post(
        f"/api/v1/admin/connections/{g1['id']}/accept",
        headers={"Authorization": "Bearer src-admin-tok", "Idempotency-Key": "acc-src"},
        json={"code": _totp_at(bridge_env["src_secret"], clock)},
    )
    assert r_src.status_code == 403
    assert r_src.json()["code"] == "TARGET_APPROVAL_REQUIRED"

    # Invalid MFA code rejected.
    r_bad = await bridge_env["dst_client"].post(
        f"/api/v1/admin/connections/{g1['id']}/accept",
        headers={"Authorization": "Bearer dst-admin-tok", "Idempotency-Key": "acc-bad"},
        json={"code": "000000"},
    )
    assert r_bad.status_code == 401
    assert r_bad.json()["code"] == "MFA_INVALID"

    # Valid target-side accept succeeds and increments internal `version` without exposing it.
    valid_code = _totp_at(bridge_env["dst_secret"], clock)
    r_ok = await bridge_env["dst_client"].post(
        f"/api/v1/admin/connections/{g1['id']}/accept",
        headers={"Authorization": "Bearer dst-admin-tok", "Idempotency-Key": "acc-ok-1"},
        json={"code": valid_code},
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["state"] == "active"
    assert set(body.keys()) == {"id", "source", "target", "scopes", "expires_at", "state"}

    async with bridge_env["db"].session_factory() as session:
        row = await session.get(BridgeGrantRecord, g1["id"])
        assert row is not None and row.version == 2 and row.accepted_by == "admin-dst"

    # Exact idempotency replay succeeds without tripping TOTP anti-replay.
    r_idem = await bridge_env["dst_client"].post(
        f"/api/v1/admin/connections/{g1['id']}/accept",
        headers={"Authorization": "Bearer dst-admin-tok", "Idempotency-Key": "acc-ok-1"},
        json={"code": valid_code},
    )
    assert r_idem.status_code == 200
    assert r_idem.json() == body

    # Replaying the same TOTP code on another grant is rejected (SC-09).
    r_replay = await bridge_env["dst_client"].post(
        f"/api/v1/admin/connections/{g2['id']}/accept",
        headers={"Authorization": "Bearer dst-admin-tok", "Idempotency-Key": "acc-replay"},
        json={"code": valid_code},
    )
    assert r_replay.status_code == 401
    assert r_replay.json()["code"] == "MFA_INVALID"

    # Redis Control outage fails closed with 503.
    bridge_env["redis_backend"].set_failure(RedisConnectionError("redis control down"))
    try:
        clock.advance(31)
        r_503 = await bridge_env["dst_client"].post(
            f"/api/v1/admin/connections/{g2['id']}/accept",
            headers={"Authorization": "Bearer dst-admin-tok", "Idempotency-Key": "acc-503"},
            json={"code": _totp_at(bridge_env["dst_secret"], clock)},
        )
        assert r_503.status_code == 503
    finally:
        bridge_env["redis_backend"].set_failure(None)


async def test_tools_invoke_security_and_isolation(bridge_env: dict[str, Any]) -> None:
    clock: _FakeClock = bridge_env["clock"]
    jwt_keys: JwtKeyManager = bridge_env["jwt_keys"]
    dst_client = bridge_env["dst_client"]
    src_svc: BridgeService = bridge_env["src_svc"]

    g = await _create_grant(
        bridge_env,
        scopes=[
            "get_bridge_tools",
            "post_bridge_invoke",
            "records.read",
            "disabled.read",
            "nopolicy.read",
            "noowner.read",
            "boom.read",
        ],
        idem_key="inv-create",
    )

    # Minting service token for pending grant is forbidden.
    with pytest.raises(ForbiddenError):
        await src_svc.issue_service_token(
            jwt_keys=jwt_keys,
            grant_id=g["id"],
            target_deployment_id="app-b",
            requested_scopes=["get_bridge_tools", "post_bridge_invoke", "records.read"],
        )

    await _accept_grant(bridge_env, g["id"], idem_key="inv-accept")

    # Minting TTL > 300s or scope outside grant rejected.
    with pytest.raises(ValidationAppError):
        await src_svc.issue_service_token(
            jwt_keys=jwt_keys,
            grant_id=g["id"],
            target_deployment_id="app-b",
            requested_scopes=["records.read"],
            ttl_seconds=301,
        )
    with pytest.raises(ForbiddenError):
        await src_svc.issue_service_token(
            jwt_keys=jwt_keys,
            grant_id=g["id"],
            target_deployment_id="app-b",
            requested_scopes=["records.write"],
        )

    # Mint valid 5-min service token (minimal claims, zero user/email/mobile/role claims).
    svc_tok, claims = await src_svc.issue_service_token(
        jwt_keys=jwt_keys,
        grant_id=g["id"],
        target_deployment_id="app-b",
        requested_scopes=[
            "get_bridge_tools",
            "post_bridge_invoke",
            "records.read",
            "disabled.read",
            "nopolicy.read",
            "noowner.read",
            "boom.read",
        ],
    )
    assert claims["exp"] - claims["iat"] == 300
    assert claims["aud"] == "app-b-service"
    assert claims["typ"] == "service"
    assert not (set(claims.keys()) & {"email", "mobile", "roles", "is_admin"})

    # User JWT forwarded to /bridge/invoke is rejected with 401.
    user_jwt, _ = jwt_keys.issue_access_token(
        sub="human-user-1",
        sid="sess-1",
        audience="app-b",
        ttl_seconds=300,
        typ="access",
    )
    r_user_jwt = await dst_client.post(
        "/api/v1/bridge/invoke",
        headers={"Authorization": f"Bearer {user_jwt}", "Idempotency-Key": "u-jwt"},
        json={
            "grant_id": g["id"],
            "tool": "records.get",
            "arguments_json": '{"record_id":"r1"}',
        },
    )
    assert r_user_jwt.status_code == 401

    # Service JWT attempting to smuggle `roles` / `is_admin` is rejected with 401.
    active_key = jwt_keys._keys[jwt_keys.active_kid]
    assert active_key.private_key_pem is not None
    now_ts = int(clock.now().timestamp())
    spoofed_svc_tok = jwt.encode(
        {
            **claims,
            "iat": now_ts,
            "nbf": now_ts,
            "exp": now_ts + 300,
            "roles": ["superadmin"],
        },
        active_key.private_key_pem,
        algorithm=JWT_ALGORITHM,
        headers={"kid": jwt_keys.active_kid, "typ": "JWT"},
    )
    r_spoof_role = await dst_client.post(
        "/api/v1/bridge/invoke",
        headers={"Authorization": f"Bearer {spoofed_svc_tok}", "Idempotency-Key": "spoof-r"},
        json={
            "grant_id": g["id"],
            "tool": "records.get",
            "arguments_json": '{"record_id":"r1"}',
        },
    )
    assert r_spoof_role.status_code == 401

    # GET /bridge/tools returns intersection (disabled module & ungranted write omitted).
    r_tools = await dst_client.get(
        "/api/v1/bridge/tools",
        headers={"Authorization": f"Bearer {svc_tok}"},
    )
    assert r_tools.status_code == 200
    tool_names = {t["name"] for t in r_tools.json()}
    assert "records.get" in tool_names
    assert "disabled.get" not in tool_names
    assert "records.write" not in tool_names

    # Valid invocation returns sanitized output & isolated context (no role/admin/PII attrs).
    r_inv = await dst_client.post(
        "/api/v1/bridge/invoke",
        headers={"Authorization": f"Bearer {svc_tok}", "Idempotency-Key": "inv-ok"},
        json={
            "grant_id": g["id"],
            "tool": "records.get",
            "arguments_json": '{"record_id":"r-42"}',
        },
    )
    assert r_inv.status_code == 200, r_inv.text
    res_data = json.loads(r_inv.json()["data_json"])
    assert res_data["record_id"] == "r-42"
    assert res_data["secret"] == "[REDACTED]"
    assert "internal_note" not in res_data
    ctx = bridge_env["captured_contexts"][0]
    for forbidden_attr in ("roles", "is_admin", "email", "mobile", "jwt"):
        assert not hasattr(ctx, forbidden_attr)

    # Idempotency replay does not re-execute handler.
    r_inv_dup = await dst_client.post(
        "/api/v1/bridge/invoke",
        headers={"Authorization": f"Bearer {svc_tok}", "Idempotency-Key": "inv-ok"},
        json={
            "grant_id": g["id"],
            "tool": "records.get",
            "arguments_json": '{"record_id":"r-42"}',
        },
    )
    assert r_inv_dup.status_code == 200
    assert r_inv_dup.json() == r_inv.json()
    assert len(bridge_env["invoke_counter"]) == 1

    # Duplicate keys, > 16 KiB, NaN/Infinity, non-object, schema violations rejected.
    bad_args = [
        ('{"record_id":"a","record_id":"b"}', 422, "DUPLICATE_JSON_KEY"),
        ('{"record_id":"ok","nested":{"x":1,"x":2}}', 422, "DUPLICATE_JSON_KEY"),
        (
            json.dumps({"record_id": "x" * (MAX_ARGUMENTS_JSON_BYTES + 1)}),
            413,
            "PAYLOAD_TOO_LARGE",
        ),
        ('{"record_id":"a","extra":NaN}', 422, "INVALID_JSON_CONSTANT"),
        ('{"record_id":"a","extra":Infinity}', 422, "INVALID_JSON_CONSTANT"),
        ('["not","an","object"]', 422, "INVALID_TOOL_ARGUMENTS"),
        ('{"record_id":"a","extra":1}', 422, "INVALID_TOOL_ARGUMENTS"),
        ("{}", 422, "INVALID_TOOL_ARGUMENTS"),
    ]
    for idx, (raw_arg, exp_status, exp_code) in enumerate(bad_args):
        r_bad = await dst_client.post(
            "/api/v1/bridge/invoke",
            headers={"Authorization": f"Bearer {svc_tok}", "Idempotency-Key": f"bad-{idx}"},
            json={"grant_id": g["id"], "tool": "records.get", "arguments_json": raw_arg},
        )
        msg = f"{raw_arg[:40]} -> {r_bad.status_code} {r_bad.text}"
        assert r_bad.status_code == exp_status, msg
        assert r_bad.json()["code"] == exp_code

    # Fail-closed checks: unknown tool, disabled module, ungranted scope, policy/owner/handler.
    denied_tools = [
        ("unknown.tool", 403, "TOOL_DENIED"),
        ("disabled.get", 403, "MODULE_DISABLED"),
        ("records.write", 403, "INSUFFICIENT_SCOPE"),
        ("nopolicy.get", 403, "POLICY_DENIED"),
        ("policy_deny.get", 403, "POLICY_DENIED"),
        ("policy_err.get", 403, "POLICY_DENIED"),
        ("noowner.get", 403, "OWNERSHIP_DENIED"),
        ("owner_deny.get", 403, "OWNERSHIP_DENIED"),
        ("owner_err.get", 403, "OWNERSHIP_DENIED"),
        ("boom.get", 503, "BRIDGE_TOOL_FAILED"),
    ]
    for idx, (tool_name, exp_status, exp_code) in enumerate(denied_tools):
        r_den = await dst_client.post(
            "/api/v1/bridge/invoke",
            headers={"Authorization": f"Bearer {svc_tok}", "Idempotency-Key": f"den-{idx}"},
            json={
                "grant_id": g["id"],
                "tool": tool_name,
                "arguments_json": '{"record_id":"r1"}',
            },
        )
        assert r_den.status_code == exp_status, f"{tool_name} -> {r_den.status_code} {r_den.text}"
        if exp_status < 500:
            assert r_den.json()["code"] == exp_code
        assert "sensitive internal stack detail" not in r_den.text


async def test_revocation_expiry_and_connections_retention_cap(
    bridge_env: dict[str, Any],
) -> None:
    clock: _FakeClock = bridge_env["clock"]
    jwt_keys: JwtKeyManager = bridge_env["jwt_keys"]
    src_svc: BridgeService = bridge_env["src_svc"]

    g = await _create_grant(bridge_env, ttl_seconds=600, idem_key="rev-create")
    await _accept_grant(bridge_env, g["id"], idem_key="rev-accept")

    svc_tok, _ = await src_svc.issue_service_token(
        jwt_keys=jwt_keys,
        grant_id=g["id"],
        target_deployment_id="app-b",
        requested_scopes=["get_bridge_tools", "post_bridge_invoke", "records.read"],
        ttl_seconds=300,
    )

    # Unrelated third party cannot revoke.
    r_other = await bridge_env["other_client"].delete(
        f"/api/v1/admin/connections/{g['id']}",
        headers={"Authorization": "Bearer other-admin-tok"},
    )
    assert r_other.status_code == 403

    # Active grant is invocable prior to revocation.
    r_before_rev = await bridge_env["dst_client"].post(
        "/api/v1/bridge/invoke",
        headers={"Authorization": f"Bearer {svc_tok}", "Idempotency-Key": "before-rev"},
        json={"grant_id": g["id"], "tool": "records.get", "arguments_json": '{"record_id":"r0"}'},
    )
    assert r_before_rev.status_code == 200

    # Source party can immediately revoke; subsequent invoke fails closed.
    r_del = await bridge_env["src_client"].delete(
        f"/api/v1/admin/connections/{g['id']}",
        headers={"Authorization": "Bearer src-admin-tok"},
    )
    assert r_del.status_code == 200
    assert r_del.json() == {"ok": True}

    r_after_rev = await bridge_env["dst_client"].post(
        "/api/v1/bridge/invoke",
        headers={"Authorization": f"Bearer {svc_tok}", "Idempotency-Key": "after-rev"},
        json={"grant_id": g["id"], "tool": "records.get", "arguments_json": '{"record_id":"r1"}'},
    )
    assert r_after_rev.status_code == 403
    assert r_after_rev.json()["code"] == "GRANT_NOT_ACTIVE"

    # Expired grant rejected on invoke and omitted from retention window once aged.
    clock.advance(60)
    g_exp = await _create_grant(bridge_env, ttl_seconds=120, idem_key="exp-create")
    await _accept_grant(bridge_env, g_exp["id"], idem_key="exp-accept")
    exp_tok, _ = await src_svc.issue_service_token(
        jwt_keys=jwt_keys,
        grant_id=g_exp["id"],
        target_deployment_id="app-b",
        requested_scopes=["get_bridge_tools", "post_bridge_invoke", "records.read"],
        ttl_seconds=300,
    )
    clock.advance(121)
    r_exp_inv = await bridge_env["dst_client"].post(
        "/api/v1/bridge/invoke",
        headers={"Authorization": f"Bearer {exp_tok}", "Idempotency-Key": "after-exp"},
        json={
            "grant_id": g_exp["id"],
            "tool": "records.get",
            "arguments_json": '{"record_id":"r1"}',
        },
    )
    assert r_exp_inv.status_code == 403
    assert r_exp_inv.json()["code"] == "GRANT_EXPIRED"

    # Seed old revoked record outside 30-day retention + test max_connections_returned cap.
    async with bridge_env["db"].session_factory() as session:
        session.add(
            BridgeGrantRecord(
                id="ancient-revoked",
                source="app-a",
                target="app-b",
                scopes_json=["records.read"],
                expires_at=clock.now() - timedelta(days=40),
                state="revoked",
                requested_by="admin-src",
                revoked_by="admin-src",
                revoked_at=clock.now() - timedelta(days=40),
                created_at=clock.now() - timedelta(days=45),
                updated_at=clock.now() - timedelta(days=40),
            )
        )
        for i in range(5):
            session.add(
                BridgeGrantRecord(
                    id=f"cap-{i}",
                    source="app-a",
                    target="app-b",
                    scopes_json=["records.read"],
                    expires_at=clock.now() + timedelta(hours=2),
                    state="active",
                    requested_by="admin-src",
                    accepted_by="admin-dst",
                )
            )
        await session.commit()

    capped_svc = BridgeService(
        session_factory=bridge_env["db"].session_factory,
        idempotency=IdempotencyService(bridge_env["db"].session_factory),
        config=_make_config("app-a", max_connections_returned=3),
        clock=clock,
    )
    capped_app = FastAPI()
    register_exception_handlers(capped_app)
    capped_app.include_router(build_bridge_router(capped_svc, resolver=_StubResolver()))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=capped_app), base_url="http://cap.test"
    ) as cap_client:
        r_list = await cap_client.get(
            "/api/v1/admin/connections",
            headers={"Authorization": "Bearer src-admin-tok"},
        )
        assert r_list.status_code == 200
        items = r_list.json()
        assert len(items) == 3
        for item in items:
            assert set(item.keys()) == {"id", "source", "target", "scopes", "expires_at", "state"}
            assert item["id"] != "ancient-revoked"

    # Verify audit entries were recorded for bridge lifecycle actions.
    async with bridge_env["db"].session_factory() as session:
        audit_actions = set(
            (await session.scalars(select(AuditLogRecord.action))).all()
        )
    assert {
        "bridge.connection_requested",
        "bridge.connection_accepted",
        "bridge.connection_revoked",
        "bridge.tool_invoked",
    }.issubset(audit_actions)
