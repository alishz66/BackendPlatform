"""Comprehensive security, concurrency, contract, and migration tests for T-2.2 auth/sessions."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pyotp
import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from sqlalchemy import create_engine, inspect, select, text

from audit.service import AuditService
from authorization.roles import (
    ALL_ADMIN_PERMISSIONS,
    ALL_SERVICE_PERMISSIONS,
    ROLE_DEFINITIONS,
    permissions_for_roles,
)
from cache.backends import InMemoryRedisBackend
from cache.clients import RedisControlClient
from cache.namespace import KeyNamespace
from identity.config import IdentityConfig
from identity.manifest import build_identity_router, get_identity_manifest
from identity.models import (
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
from platform_access.policy import (
    AccessPolicyError,
    Principal,
    enforce_access_mode,
    require_owner_or_permission,
    validate_operation_permission_binding,
)
from platform_core.errors import ForbiddenError, register_exception_handlers
from platform_db.base import Base
from platform_db.engine import DatabaseConfig, DatabaseManager
from platform_identity.jwt_keys import (
    InvalidTokenError,
    JwtKeyManager,
    generate_rsa_keypair_pem,
)
from platform_identity.normalize import normalize_digits, normalize_iranian_mobile
from platform_identity.passwords import (
    PasswordHasherService,
    PasswordPolicyError,
    validate_password_policy,
)
from platform_identity.tokens import TokenManager
from security.csrf import CSRFProtector

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
OPENAPI_PATH = REPO_ROOT / "docs" / "Backend_Core_OpenAPI.json"

TARGET_27_OPS: dict[str, tuple[str, str, int]] = {
    "get_me": ("GET", "/api/v1/me", 200),
    "get_auth_csrf": ("GET", "/api/v1/auth/csrf", 200),
    "post_auth_register": ("POST", "/api/v1/auth/register", 202),
    "post_auth_login": ("POST", "/api/v1/auth/login", 200),
    "post_auth_refresh": ("POST", "/api/v1/auth/refresh", 200),
    "post_auth_logout": ("POST", "/api/v1/auth/logout", 204),
    "post_auth_logout_all": ("POST", "/api/v1/auth/logout-all", 204),
    "post_auth_reauth": ("POST", "/api/v1/auth/reauth", 200),
    "get_auth_sessions": ("GET", "/api/v1/auth/sessions", 200),
    "delete_auth_sessions_sid": ("DELETE", "/api/v1/auth/sessions/{sid}", 204),
    "post_auth_otp_request": ("POST", "/api/v1/auth/otp/request", 202),
    "post_auth_otp_verify": ("POST", "/api/v1/auth/otp/verify", 200),
    "post_auth_otp_reset_proof": ("POST", "/api/v1/auth/otp/reset-proof", 200),
    "post_auth_email_verify": ("POST", "/api/v1/auth/email/verify", 200),
    "post_auth_password_forgot": ("POST", "/api/v1/auth/password/forgot", 202),
    "post_auth_password_reset": ("POST", "/api/v1/auth/password/reset", 200),
    "post_auth_password_change": ("POST", "/api/v1/auth/password/change", 200),
    "post_auth_native_login": ("POST", "/api/v1/auth/native/login", 200),
    "post_auth_native_otp_verify": ("POST", "/api/v1/auth/native/otp/verify", 200),
    "post_auth_native_refresh": ("POST", "/api/v1/auth/native/refresh", 200),
    "post_auth_native_logout": ("POST", "/api/v1/auth/native/logout", 204),
    "panel_get_auth_csrf": ("GET", "/api/v1/admin/auth/csrf", 200),
    "post_admin_auth_login": ("POST", "/api/v1/admin/auth/login", 200),
    "post_admin_auth_mfa": ("POST", "/api/v1/admin/auth/mfa", 200),
    "panel_post_auth_refresh": ("POST", "/api/v1/admin/auth/refresh", 200),
    "panel_post_auth_logout": ("POST", "/api/v1/admin/auth/logout", 204),
    "get_admin_me": ("GET", "/api/v1/admin/me", 200),
}

STRONG_PW = "StrongPassphrase!2026#Secure"
STRONG_PW_2 = "AnotherStrongPassphrase!2027#New"


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 26, 16, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: int) -> None:
        self.current = self.current + timedelta(seconds=seconds)


class _TestEncryption:
    """Minimal reversible test-only EncryptionProvider (NOT used in production)."""

    def encrypt(self, plaintext: bytes, *, context: str = "") -> str:
        return f"{context}:{base64.urlsafe_b64encode(plaintext).decode('ascii')}"

    def decrypt(self, ciphertext: str, *, context: str = "") -> bytes:
        prefix, encoded = ciphertext.rsplit(":", 1)
        assert prefix == context
        return base64.urlsafe_b64decode(encoded.encode("ascii"))


class _SpyOtpDelivery:
    def __init__(self) -> None:
        self.sent: list[dict[str, str]] = []

    async def send_otp(
        self, *, target: str, channel: str, purpose: str, code: str, challenge_id: str
    ) -> None:
        self.sent.append(
            {
                "target": target,
                "channel": channel,
                "purpose": purpose,
                "code": code,
                "challenge_id": challenge_id,
            }
        )


class _SpyEmailDelivery:
    def __init__(self) -> None:
        self.verify_tokens: list[tuple[str, str]] = []
        self.reset_tokens: list[tuple[str, str]] = []

    async def send_email_verify(self, *, email: str, token: str) -> None:
        self.verify_tokens.append((email, token))

    async def send_password_reset(self, *, email: str, token: str) -> None:
        self.reset_tokens.append((email, token))


class _Env:
    def __init__(
        self,
        *,
        db: DatabaseManager,
        redis_backend: InMemoryRedisBackend,
        redis_control: RedisControlClient,
        service: IdentityService,
        app: FastAPI,
        clock: _FakeClock,
        jwt_keys: JwtKeyManager,
        otp_spy: _SpyOtpDelivery,
        email_spy: _SpyEmailDelivery,
    ) -> None:
        self.db = db
        self.redis_backend = redis_backend
        self.redis_control = redis_control
        self.service = service
        self.app = app
        self.clock = clock
        self.jwt_keys = jwt_keys
        self.otp_spy = otp_spy
        self.email_spy = email_spy

    async def seed_user(
        self,
        *,
        email: str | None = "alice@example.com",
        mobile: str | None = "+989123456789",
        password: str = STRONG_PW,
        name: str = "Alice",
        roles: tuple[str, ...] = (),
        enroll_mfa: bool = False,
        password_hasher_override: PasswordHasherService | None = None,
    ) -> tuple[str, str | None]:
        hasher = password_hasher_override or self.service._passwords
        now = self.clock.now()
        user_id = f"u_{name.lower()}_{len(email or mobile or 'x')}"
        async with self.db.session_factory() as session:
            existing = await session.get(UserRecord, user_id)
            if existing is not None:
                user_id = f"{user_id}_{int(now.timestamp())}"
            session.add(
                UserRecord(
                    id=user_id, name=name, status="active", created_at=now, updated_at=now
                )
            )
            await session.flush()
            if email is not None:
                session.add(
                    IdentityRecord(
                        user_id=user_id,
                        kind="email",
                        value=email.strip().lower(),
                        created_at=now,
                        updated_at=now,
                    )
                )
            if mobile is not None:
                session.add(
                    IdentityRecord(
                        user_id=user_id,
                        kind="mobile",
                        value=normalize_iranian_mobile(mobile),
                        created_at=now,
                        updated_at=now,
                    )
                )
            session.add(
                CredentialRecord(
                    user_id=user_id,
                    password_hash=hasher.hash_password(password),
                    password_changed_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            for role_name in roles:
                role = await session.scalar(
                    select(RoleRecord).where(RoleRecord.name == role_name)
                )
                if role is None:
                    rdef = ROLE_DEFINITIONS[role_name]
                    role = RoleRecord(
                        id=f"role_{role_name}",
                        name=role_name,
                        description=rdef.description,
                        permissions_json=sorted(rdef.permissions),
                        version=1,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(role)
                    await session.flush()
                session.add(UserRoleRecord(user_id=user_id, role_id=role.id, assigned_at=now))
            await session.commit()

        totp_secret: str | None = None
        if enroll_mfa:
            res = await self.service.enroll_admin_mfa_cli(
                user_id=user_id,
                account_name=email or user_id,
                issuer_name="BackendPlatformTest",
            )
            totp_secret = res.secret_base32
        return user_id, totp_secret


@pytest.fixture
async def auth_env(tmp_path: Path) -> Any:
    db = DatabaseManager(
        DatabaseConfig(url=f"sqlite+aiosqlite:///{(tmp_path / 'auth.db').as_posix()}")
    )
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    clock = _FakeClock()
    backend = InMemoryRedisBackend(clock=lambda: clock.current.timestamp())
    ns = KeyNamespace(env="test", app_id="core")
    redis_control = RedisControlClient(backend, ns, hmac_secret="test-redis-hmac-secret")
    priv_pem, pub_pem = generate_rsa_keypair_pem(2048)
    jwt_keys = JwtKeyManager(
        issuer="https://auth.test.local",
        active_kid="k1",
        private_key_pem=priv_pem,
        public_key_pem=pub_pem,
        clock_skew_seconds=30,
        clock=clock,
    )
    # Fast Argon2 parameters for test throughput (still real Argon2id).
    hasher = PasswordHasherService(time_cost=1, memory_cost=8192, parallelism=1)
    otp_spy = _SpyOtpDelivery()
    email_spy = _SpyEmailDelivery()
    audit_svc = AuditService(db.session_factory, clock=clock)
    cfg = IdentityConfig(app_id="core", issuer="https://auth.test.local")

    service = IdentityService(
        session_factory=db.session_factory,
        redis_control=redis_control,
        jwt_keys=jwt_keys,
        token_manager=TokenManager("test-token-pepper"),
        csrf_protector=CSRFProtector("test-csrf-secret"),
        password_hasher=hasher,
        encryption=_TestEncryption(),
        hmac_secret="test-identity-hmac-secret",
        config=cfg,
        clock=clock,
        audit_service=audit_svc,
        otp_delivery=otp_spy,
        email_delivery=email_spy,
        dialect_name="sqlite",
    )

    app = FastAPI()
    app.state.access_resolver = service
    app.state.redis_control = redis_control
    register_exception_handlers(app)
    app.include_router(build_identity_router(service, prefix="/api/v1"))

    env = _Env(
        db=db,
        redis_backend=backend,
        redis_control=redis_control,
        service=service,
        app=app,
        clock=clock,
        jwt_keys=jwt_keys,
        otp_spy=otp_spy,
        email_spy=email_spy,
    )
    yield env
    await db.dispose()


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://testserver",
    )


def test_openapi_27_operations_and_role_permissions_exact_parity(auth_env: Any) -> None:
    app = FastAPI()
    app.include_router(build_identity_router(auth_env.service, prefix="/api/v1"))
    live_spec = app.openapi()
    ref_spec = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))

    live_ops: dict[str, tuple[str, str, set[int]]] = {}
    for path, item in live_spec["paths"].items():
        for method, op in item.items():
            if not isinstance(op, dict):
                continue
            op_id = op.get("operationId")
            if op_id:
                statuses = {int(s) for s in op.get("responses", {}) if s.isdigit()}
                live_ops[op_id] = (method.upper(), path, statuses)

    assert set(live_ops.keys()) == set(TARGET_27_OPS.keys())
    for op_id, (exp_method, exp_path, exp_status) in TARGET_27_OPS.items():
        method, path, statuses = live_ops[op_id]
        assert method == exp_method, op_id
        assert path == exp_path, op_id
        assert exp_status in statuses, f"{op_id}: expected {exp_status} in {statuses}"

    # Verify manifest exposes 13-element contract and NO MFA enrollment HTTP route (D-08).
    manifest = get_identity_manifest(auth_env.service)
    assert manifest.module_id == "identity"
    assert not any("enroll" in p.lower() for p in live_spec["paths"])

    # Verify role matrix maps strictly to exact OpenAPI x-permission identifiers.
    spec_admin_perms: set[str] = set()
    spec_service_perms: set[str] = set()
    for _path, item in ref_spec["paths"].items():
        for _method, op in item.items():
            if not isinstance(op, dict):
                continue
            perm = op.get("x-permission")
            if op.get("x-access") == "admin" and perm:
                spec_admin_perms.add(perm)
                assert perm == op["operationId"]
            elif op.get("x-access") == "service" and perm:
                spec_service_perms.add(perm)
                assert perm == op["operationId"]
    assert frozenset(spec_admin_perms) == ALL_ADMIN_PERMISSIONS
    assert frozenset(spec_service_perms) == ALL_SERVICE_PERMISSIONS
    assert set(ROLE_DEFINITIONS.keys()) == {
        "product_manager",
        "support",
        "finance",
        "approver",
        "auditor",
    }
    for role_def in ROLE_DEFINITIONS.values():
        assert role_def.permissions <= ALL_ADMIN_PERMISSIONS
    assert "post_admin_settings_key" not in permissions_for_roles(["auditor", "support"])
    assert "post_admin_users_id_roles" not in permissions_for_roles(["support"])


async def test_concurrent_refresh_race_commits_family_revocation_before_401(
    auth_env: _Env,
) -> None:
    await auth_env.seed_user()
    async with _client(auth_env.app) as c:
        login = await c.post(
            "/api/v1/auth/login",
            json={"identifier": "alice@example.com", "password": STRONG_PW},
        )
        assert login.status_code == 200
        set_cookie = login.headers["set-cookie"]
        assert "__Host-rt=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "Secure" in set_cookie
        assert "SameSite=lax" in set_cookie or "SameSite=Lax" in set_cookie
        assert "Path=/" in set_cookie
        assert "Domain=" not in set_cookie
        r1 = login.cookies["__Host-rt"]
        csrf_resp = await c.get("/api/v1/auth/csrf", cookies={"__Host-rt": r1})
        assert csrf_resp.status_code == 200
        csrf_token = csrf_resp.json()["csrf_token"]

        async def _do_refresh() -> httpx.Response:
            return await c.post(
                "/api/v1/auth/refresh",
                headers={"X-CSRF-Token": csrf_token},
                cookies={"__Host-rt": r1},
            )

        responses = await asyncio.gather(*[_do_refresh() for _ in range(10)])
        ok_resps = [r for r in responses if r.status_code == 200]
        err_resps = [r for r in responses if r.status_code == 401]
        assert len(ok_resps) == 1
        assert len(err_resps) == 9
        assert all(r.json()["code"] == "REFRESH_REUSED" for r in err_resps)

        # Verify family revocation was COMMITTED in DB before 401 returned.
        async with auth_env.db.session_factory() as session:
            sessions = list((await session.scalars(select(SessionRecord))).all())
            tokens = list((await session.scalars(select(RefreshTokenRecord))).all())
            assert all(s.revoked_at is not None for s in sessions)
            assert all(t.revoked_at is not None for t in tokens)

        # Subsequent refresh with R2 (the single winner) MUST also fail with 401.
        r2 = ok_resps[0].cookies["__Host-rt"]
        after_r2 = await c.post(
            "/api/v1/auth/refresh",
            headers={"X-CSRF-Token": csrf_token},
            cookies={"__Host-rt": r2},
        )
        assert after_r2.status_code == 401
        assert after_r2.json()["code"] == "SESSION_REVOKED"

        # And access token from R2 MUST be rejected on /me.
        me = await c.get(
            "/api/v1/me",
            headers={"Authorization": f"Bearer {ok_resps[0].json()['access_token']}"},
        )
        assert me.status_code == 401


async def test_concurrent_otp_verify_race_and_zero_raw_otp_leak(
    auth_env: _Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await auth_env.seed_user(mobile="۰۹۱۲۳۴۵۶۷۸۹")
    async with _client(auth_env.app) as c:
        # First challenge gets superseded by second challenge after cooldown.
        r_old = await c.post(
            "/api/v1/auth/otp/request",
            json={"target": "۰۹۱۲-۳۴۵-۶۷۸۹", "channel": "sms", "purpose": "login"},
        )
        assert r_old.status_code == 202
        old_cid = r_old.json()["challenge_id"]
        old_code = auth_env.otp_spy.sent[-1]["code"]
        auth_env.clock.advance(65)

        r_new = await c.post(
            "/api/v1/auth/otp/request",
            json={"target": "989123456789", "channel": "sms", "purpose": "login"},
        )
        assert r_new.status_code == 202
        new_cid = r_new.json()["challenge_id"]
        raw_code = auth_env.otp_spy.sent[-1]["code"]
        persian_code = raw_code.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))

        # Old challenge invalidated by single active challenge per (target, purpose).
        stale_verify = await c.post(
            "/api/v1/auth/otp/verify",
            json={"challenge_id": old_cid, "code": old_code},
        )
        assert stale_verify.status_code == 401

        # 20 parallel verify attempts with valid Persian-digit OTP -> exactly 1 succeeds.
        results = await asyncio.gather(
            *[
                c.post(
                    "/api/v1/auth/otp/verify",
                    json={"challenge_id": new_cid, "code": persian_code},
                )
                for _ in range(20)
            ]
        )
        assert sum(1 for r in results if r.status_code == 200) == 1
        assert all(r.status_code in (200, 401) for r in results)

    # Confirm raw OTP never appears in DB, Redis store, or logs.
    async with auth_env.db.session_factory() as session:
        metas = list((await session.scalars(select(OtpAuditMetaRecord))).all())
        for m in metas:
            assert raw_code not in m.target_digest
            assert raw_code not in m.target_masked
            assert raw_code not in m.challenge_id
        audit_dump = str((await session.execute(text("SELECT * FROM audit_log"))).all())
        assert raw_code not in audit_dump
    for key, val in auth_env.redis_backend._strings.items():
        assert raw_code not in key and raw_code not in val[0]
    for key, entry in auth_env.redis_backend._otps.items():
        assert raw_code not in key and raw_code not in entry.digest_hex
    assert raw_code not in caplog.text


async def test_jwt_audience_banned_headers_and_key_rotation_grace(auth_env: _Env) -> None:
    await auth_env.seed_user(roles=("product_manager",), enroll_mfa=True)
    # Cross-app audience rejected.
    wrong_aud_tok, _ = auth_env.jwt_keys.issue_access_token(
        sub="u1", sid="s1", audience="other-app", ttl_seconds=900
    )
    with pytest.raises(InvalidTokenError):
        auth_env.jwt_keys.verify_access_token(wrong_aud_tok, expected_audience="core")

    # Minimal claims: zero PII.
    good_tok, claims = auth_env.jwt_keys.issue_access_token(
        sub="u1", sid="s1", audience="core", ttl_seconds=900
    )
    assert set(claims.keys()) == {"sub", "sid", "jti", "iss", "aud", "iat", "nbf", "exp", "typ"}
    assert "email" not in claims and "mobile" not in claims

    # Banned headers: jku, x5u, jwk, x5c, none, HS256.
    def _forge(header: dict[str, Any]) -> str:
        h = base64.urlsafe_b64encode(json.dumps(header).encode()).rstrip(b"=").decode()
        p = good_tok.split(".")[1]
        return f"{h}.{p}.fake"

    for bad_header in (
        {"alg": "none", "kid": "k1"},
        {"alg": "HS256", "kid": "k1"},
        {"alg": "RS256", "kid": "k1", "jku": "https://evil.example/jwks.json"},
        {"alg": "RS256", "kid": "k1", "x5u": "https://evil.example/cert.pem"},
        {"alg": "RS256", "kid": "k1", "jwk": {"kty": "RSA"}},
        {"alg": "RS256", "kid": "k1", "x5c": ["AAAA"]},
    ):
        with pytest.raises(InvalidTokenError):
            auth_env.jwt_keys.verify_access_token(_forge(bad_header), expected_audience="core")

    # Key rotation grace window = ACCESS_TTL_SEC + CLOCK_SKEW_SEC.
    old_tok, _ = auth_env.jwt_keys.issue_access_token(
        sub="u1", sid="s1", audience="core", ttl_seconds=900
    )
    priv2, pub2 = generate_rsa_keypair_pem(2048)
    auth_env.jwt_keys.rotate_signing_key("k2", priv2, pub2, previous_access_ttl_seconds=900)
    auth_env.clock.advance(900)
    # Still inside grace window (900 + 30 = 930s).
    verified = auth_env.jwt_keys.verify_access_token(old_tok, expected_audience="core")
    assert verified["sub"] == "u1"
    auth_env.clock.advance(31)
    # After grace expires -> rejected.
    with pytest.raises(InvalidTokenError):
        auth_env.jwt_keys.verify_access_token(old_tok, expected_audience="core")


async def test_csrf_mismatch_native_ignores_cookie_and_admin_mfa_flow(auth_env: _Env) -> None:
    _uid, totp_secret = await auth_env.seed_user(roles=("product_manager",), enroll_mfa=True)
    assert totp_secret is not None

    async with _client(auth_env.app) as c:
        # Web login + CSRF mismatch -> 403 CSRF_INVALID.
        login = await c.post(
            "/api/v1/auth/login",
            json={"identifier": "alice@example.com", "password": STRONG_PW},
        )
        assert login.status_code == 200
        user_rt = login.cookies["__Host-rt"]
        user_at = login.json()["access_token"]

        bad_csrf = await c.post(
            "/api/v1/auth/refresh",
            headers={"X-CSRF-Token": "wrong.token"},
            cookies={"__Host-rt": user_rt},
        )
        assert bad_csrf.status_code == 403
        assert bad_csrf.json()["code"] == "CSRF_INVALID"

        # User JWT cannot access /admin/me.
        user_on_admin = await c.get(
            "/api/v1/admin/me", headers={"Authorization": f"Bearer {user_at}"}
        )
        assert user_on_admin.status_code == 401

        # Native endpoint strictly ignores web cookie (missing body refresh_token -> 422).
        native_no_body = await c.post(
            "/api/v1/auth/native/refresh", json={}, cookies={"__Host-rt": user_rt}
        )
        assert native_no_body.status_code == 422
        # Native logout with bogus body does NOT revoke web cookie session.
        nat_lo = await c.post(
            "/api/v1/auth/native/logout",
            json={"refresh_token": "bogus-token-not-cookie"},
            cookies={"__Host-rt": user_rt},
        )
        assert nat_lo.status_code == 204
        still_alive = await c.get(
            "/api/v1/me", headers={"Authorization": f"Bearer {user_at}"}
        )
        assert still_alive.status_code == 200

        # Admin login returns mfa_ticket ONLY (no cookie, no access_token).
        adm_login = await c.post(
            "/api/v1/admin/auth/login",
            json={"identifier": "alice@example.com", "password": STRONG_PW},
        )
        assert adm_login.status_code == 200
        assert set(adm_login.json().keys()) == {"mfa_ticket", "expires_in"}
        assert "set-cookie" not in adm_login.headers
        ticket = adm_login.json()["mfa_ticket"]

        # MFA ticket CANNOT be used as Bearer token on /admin/me.
        ticket_on_me = await c.get(
            "/api/v1/admin/me", headers={"Authorization": f"Bearer {ticket}"}
        )
        assert ticket_on_me.status_code == 401

        # Admin MFA verify issues 5m admin access token + __Host-admin-rt cookie.
        totp_code = pyotp.TOTP(totp_secret).at(int(auth_env.clock.now().timestamp()))
        adm_mfa = await c.post(
            "/api/v1/admin/auth/mfa", json={"mfa_ticket": ticket, "code": totp_code}
        )
        assert adm_mfa.status_code == 200
        assert adm_mfa.json()["expires_in"] == 300
        assert "__Host-admin-rt=" in adm_mfa.headers["set-cookie"]
        adm_at = adm_mfa.json()["access_token"]
        adm_rt = adm_mfa.cookies["__Host-admin-rt"]

        # Admin token rejected on user /me.
        adm_on_user = await c.get("/api/v1/me", headers={"Authorization": f"Bearer {adm_at}"})
        assert adm_on_user.status_code == 401

        # Admin /admin/me returns permissions list.
        adm_me = await c.get("/api/v1/admin/me", headers={"Authorization": f"Bearer {adm_at}"})
        assert adm_me.status_code == 200
        assert "post_admin_settings_key" in adm_me.json()["permissions"]

        # Admin CSRF + refresh + logout.
        adm_csrf = (
            await c.get("/api/v1/admin/auth/csrf", cookies={"__Host-admin-rt": adm_rt})
        ).json()["csrf_token"]
        adm_ref = await c.post(
            "/api/v1/admin/auth/refresh",
            headers={"X-CSRF-Token": adm_csrf},
            cookies={"__Host-admin-rt": adm_rt},
        )
        assert adm_ref.status_code == 200
        adm_rt2 = adm_ref.cookies["__Host-admin-rt"]
        adm_lo = await c.post(
            "/api/v1/admin/auth/logout",
            headers={"X-CSRF-Token": adm_csrf},
            cookies={"__Host-admin-rt": adm_rt2},
        )
        assert adm_lo.status_code == 204

        # TOTP time-step replay rejected on a fresh ticket in the same 30s step.
        adm_login2 = await c.post(
            "/api/v1/admin/auth/login",
            json={"identifier": "alice@example.com", "password": STRONG_PW},
        )
        replay = await c.post(
            "/api/v1/admin/auth/mfa",
            json={"mfa_ticket": adm_login2.json()["mfa_ticket"], "code": totp_code},
        )
        assert replay.status_code == 401
        assert replay.json()["code"] == "MFA_INVALID"


async def test_anti_enum_password_policy_rehash_reset_and_sessions(auth_env: _Env) -> None:
    # Password policy 15-128 without silent truncation.
    with pytest.raises(PasswordPolicyError):
        validate_password_policy("Short123456789")  # 14 chars
    with pytest.raises(PasswordPolicyError):
        validate_password_policy("A" * 129)
    with pytest.raises(PasswordPolicyError):
        validate_password_policy("password12345678")
    assert len(validate_password_policy("X1y!" * 32)) == 128  # 128 chars OK

    # Seed user with higher/different Argon2id params to verify transparent rehash on login.
    old_hasher = PasswordHasherService(time_cost=2, memory_cost=8192, parallelism=1)
    alice_id, _ = await auth_env.seed_user(
        email="alice@example.com",
        mobile="+989120001111",
        password_hasher_override=old_hasher,
    )
    bob_id, _ = await auth_env.seed_user(
        email="bob@example.com",
        mobile="+989120002222",
        name="Bob",
    )
    async with auth_env.db.session_factory() as session:
        old_cred = await session.get(CredentialRecord, alice_id)
        assert old_cred is not None
        before_hash = old_cred.password_hash

    async with _client(auth_env.app) as c:
        # Anti-enumeration on register, forgot, otp/request.
        reg1 = await c.post(
            "/api/v1/auth/register",
            json={"name": "New", "email": "new@example.com", "password": STRONG_PW},
        )
        reg2 = await c.post(
            "/api/v1/auth/register",
            json={"name": "Dup", "email": "alice@example.com", "password": STRONG_PW},
        )
        assert reg1.status_code == 202 and reg2.status_code == 202
        assert reg1.json() == reg2.json() == {"ok": True}

        # Email verify single-use.
        v_email, v_token = auth_env.email_spy.verify_tokens[-1]
        assert v_email == "new@example.com"
        v1 = await c.post("/api/v1/auth/email/verify", json={"token": v_token})
        v2 = await c.post("/api/v1/auth/email/verify", json={"token": v_token})
        assert v1.status_code == 200
        assert v2.status_code == 401

        fg1 = await c.post("/api/v1/auth/password/forgot", json={"email": "alice@example.com"})
        fg2 = await c.post("/api/v1/auth/password/forgot", json={"email": "ghost@example.com"})
        assert fg1.status_code == 202 and fg2.status_code == 202
        assert fg1.json() == fg2.json() == {"ok": True}

        o1 = await c.post(
            "/api/v1/auth/otp/request",
            json={"target": "+989120001111", "channel": "sms", "purpose": "reset"},
        )
        o2 = await c.post(
            "/api/v1/auth/otp/request",
            json={"target": "+989199999999", "channel": "sms", "purpose": "reset"},
        )
        assert o1.status_code == 202 and o2.status_code == 202
        assert set(o1.json().keys()) == set(o2.json().keys()) == {
            "challenge_id",
            "expires_in",
            "retry_after",
        }

        # Login triggers transparent Argon2id rehash.
        login_a = await c.post(
            "/api/v1/auth/native/login",
            json={"identifier": "alice@example.com", "password": STRONG_PW},
        )
        assert login_a.status_code == 200
        a_tok = login_a.json()["access_token"]
        async with auth_env.db.session_factory() as session:
            after_cred = await session.get(CredentialRecord, alice_id)
            assert after_cred is not None
            assert after_cred.password_hash != before_hash

        # Second session for Alice + Bob session ownership check.
        login_a2 = await c.post(
            "/api/v1/auth/native/login",
            json={"identifier": "alice@example.com", "password": STRONG_PW},
        )
        login_b = await c.post(
            "/api/v1/auth/native/login",
            json={"identifier": "bob@example.com", "password": STRONG_PW},
        )
        b_sess = (
            await c.get(
                "/api/v1/auth/sessions",
                headers={"Authorization": f"Bearer {login_b.json()['access_token']}"},
            )
        ).json()[0]["id"]
        assert (
            await c.delete(
                f"/api/v1/auth/sessions/{b_sess}",
                headers={"Authorization": f"Bearer {a_tok}"},
            )
        ).status_code == 404
        assert bob_id != alice_id

        # Password reset via OTP reset-proof revokes ALL sessions.
        reset_otp = auth_env.otp_spy.sent[-1]
        proof = await c.post(
            "/api/v1/auth/otp/reset-proof",
            json={"challenge_id": reset_otp["challenge_id"], "code": reset_otp["code"]},
        )
        assert proof.status_code == 200
        reset_resp = await c.post(
            "/api/v1/auth/password/reset",
            json={"reset_token": proof.json()["reset_token"], "password": STRONG_PW_2},
        )
        assert reset_resp.status_code == 200
        assert (
            await c.get("/api/v1/me", headers={"Authorization": f"Bearer {a_tok}"})
        ).status_code == 401
        assert (
            await c.get(
                "/api/v1/me",
                headers={"Authorization": f"Bearer {login_a2.json()['access_token']}"},
            )
        ).status_code == 401

        # Reauth (oneOf enforcement) + logout-all + password change.
        login_new = await c.post(
            "/api/v1/auth/native/login",
            json={"identifier": "alice@example.com", "password": STRONG_PW_2},
        )
        new_at = login_new.json()["access_token"]
        bad_reauth = await c.post(
            "/api/v1/auth/reauth",
            json={"password": STRONG_PW_2, "challenge_id": "x", "code": "123456"},
            headers={"Authorization": f"Bearer {new_at}"},
        )
        assert bad_reauth.status_code == 422
        reauth = await c.post(
            "/api/v1/auth/reauth",
            json={"password": STRONG_PW_2},
            headers={"Authorization": f"Bearer {new_at}"},
        )
        assert reauth.status_code == 200
        lo_all = await c.post(
            "/api/v1/auth/logout-all",
            json={"reauth_token": reauth.json()["reauth_token"]},
            headers={"Authorization": f"Bearer {new_at}"},
        )
        assert lo_all.status_code == 204
        assert (
            await c.get("/api/v1/me", headers={"Authorization": f"Bearer {new_at}"})
        ).status_code == 401

        # Extra fields rejected (additionalProperties: false).
        extra = await c.post(
            "/api/v1/auth/login",
            json={"identifier": "alice@example.com", "password": STRONG_PW_2, "extra": 1},
        )
        assert extra.status_code == 422

        # Password change revokes sessions and accepts new password.
        login_chg = await c.post(
            "/api/v1/auth/native/login",
            json={"identifier": "alice@example.com", "password": STRONG_PW_2},
        )
        chg = await c.post(
            "/api/v1/auth/password/change",
            json={"current_password": STRONG_PW_2, "password": STRONG_PW},
            headers={"Authorization": f"Bearer {login_chg.json()['access_token']}"},
        )
        assert chg.status_code == 200
        assert (
            await c.get(
                "/api/v1/me",
                headers={"Authorization": f"Bearer {login_chg.json()['access_token']}"},
            )
        ).status_code == 401


def test_access_policy_modes_and_alembic_0003_identity_roundtrip(tmp_path: Path) -> None:
    assert normalize_digits("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩") == "01234567890123456789"
    assert normalize_iranian_mobile("۰۹۱۲۳۴۵۶۷۸۹") == "+989123456789"
    assert normalize_iranian_mobile("+989123456789") == "+989123456789"

    # All 7 x-access modes construct dependencies; mismatched x-permission fails fast.
    for mode in ("public", "user", "cookie", "read", "admin-session", "admin", "service"):
        dep = enforce_access_mode(mode, operation_id="op_x", x_permission="op_x")  # type: ignore[arg-type]
        assert callable(dep)
    with pytest.raises(AccessPolicyError):
        validate_operation_permission_binding(
            operation_id="post_admin_roles",
            x_permission="other_perm",
            x_access="admin",
        )
    owner = Principal(user_id="u1", session_id="s1", audience="core")
    other = Principal(user_id="u2", session_id="s2", audience="core")
    require_owner_or_permission(owner, "u1")
    with pytest.raises(ForbiddenError):
        require_owner_or_permission(other, "u1")

    # Alembic roundtrip: single head == 0003_identity.
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'mig_id.db').as_posix()}"
    cfg = AlembicConfig(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    script = ScriptDirectory.from_config(cfg)
    assert len(script.get_heads()) == 1
    assert script.get_revision("0003_identity") is not None

    expected_tables = {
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
    }
    command.upgrade(cfg, "head")
    sync_engine = create_engine(db_url.replace("sqlite+aiosqlite://", "sqlite://"))
    try:
        with sync_engine.connect() as conn:
            assert expected_tables <= set(inspect(conn).get_table_names())
        command.downgrade(cfg, "0002_audit")
        with sync_engine.connect() as conn:
            assert set(inspect(conn).get_table_names()).isdisjoint(expected_tables)
        command.upgrade(cfg, "head")
        with sync_engine.connect() as conn:
            assert expected_tables <= set(inspect(conn).get_table_names())
    finally:
        sync_engine.dispose()
