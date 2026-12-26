"""Integration, security, concurrency, and contract tests for T-3.3b storage V4.1a."""

from __future__ import annotations

import asyncio
import base64
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pyotp
from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi import FastAPI
from sqlalchemy import select

from audit.models import AuditLogRecord
from audit.service import AuditService
from cache.backends import InMemoryRedisBackend
from cache.clients import RedisControlClient
from cache.namespace import KeyNamespace
from database.idempotency import IdempotencyService
from database.models import OutboxEvent
from identity.models import AdminMfaRecord, UserRecord
from platform_access.policy import Principal, ServicePrincipal
from platform_core.errors import UnauthorizedError, register_exception_handlers
from platform_db.engine import DatabaseConfig, DatabaseManager
from platform_jobs.envelope import STREAM_STORAGE_SCAN, resolve_stream_for_topic
from platform_storage import LocalFilesystemAdapter, SignedTokenClaims, build_hmac_token
from storage.models import FileRecord, StorageQuotaRecord
from storage.router_v4 import build_storage_v4_router
from storage.router_v41a import build_storage_v41a_router
from storage.scanner import EICAR_SIGNATURE, MockClamAVScanner
from storage.service_v4 import StorageConfig, StorageServiceV4
from storage.service_v41a import StorageServiceV41a

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 32
TEXT_BYTES = b"Hello World! This is a clean test artifact file."
ADMIN_TOTP_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"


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


class _StubAccessResolver:
    def __init__(self) -> None:
        self._users: dict[str, Principal] = {
            "tok-user-a": Principal(
                user_id="user-a",
                session_id="sess-a",
                audience="core-client",
                is_admin_session=False,
            ),
            "tok-user-b": Principal(
                user_id="user-b",
                session_id="sess-b",
                audience="core-client",
                is_admin_session=False,
            ),
        }
        self._admins: dict[str, Principal] = {
            "tok-admin": Principal(
                user_id="admin-1",
                session_id="sess-adm",
                audience="core-admin",
                is_admin_session=True,
                permissions=frozenset(
                    {
                        "get_admin_files",
                        "get_admin_files_quarantine",
                        "post_admin_files_id_quarantine_decision",
                        "get_admin_storage_quotas",
                        "put_admin_storage_quotas_scope_id",
                        "get_admin_storage_usage",
                    }
                ),
            ),
            "tok-admin-noperm": Principal(
                user_id="admin-2",
                session_id="sess-adm-2",
                audience="core-admin",
                is_admin_session=True,
                permissions=frozenset(),
            ),
        }
        self._services: dict[str, ServicePrincipal] = {
            "tok-svc-read": ServicePrincipal(
                service_id="knowledge",
                session_id="svc-1",
                audience="core-internal",
                permissions=frozenset(
                    {
                        "post_internal_files_id_download_url",
                        "get_internal_files_id_metadata",
                        "files:read",
                    }
                ),
            ),
            "tok-svc-write": ServicePrincipal(
                service_id="ai-gateway",
                session_id="svc-2",
                audience="core-internal",
                permissions=frozenset(
                    {
                        "post_internal_files_from_artifact",
                        "files:write",
                    }
                ),
            ),
            "tok-svc-noscope": ServicePrincipal(
                service_id="other",
                session_id="svc-3",
                audience="core-internal",
                permissions=frozenset({"get_internal_files_id_metadata"}),
            ),
        }

    async def authenticate_access_token(self, token: str, *, admin: bool = False) -> Principal:
        pool = self._admins if admin else self._users
        principal = pool.get(token)
        if principal is None:
            raise UnauthorizedError("Invalid token.", code="UNAUTHORIZED")
        return principal

    async def authenticate_service_token(self, token: str) -> ServicePrincipal:
        svc = self._services.get(token)
        if svc is None:
            raise UnauthorizedError("Invalid service token.", code="UNAUTHORIZED")
        return svc

    async def resolve_refresh_cookie_session(self, raw_token: str, *, admin: bool = False) -> str:
        _ = (raw_token, admin)
        raise UnauthorizedError("Not supported in test.", code="UNAUTHORIZED")

    def verify_csrf_for_session(self, session_id: str, csrf_token: str | None) -> None:
        _ = (session_id, csrf_token)


def _sqlite_url(tmp_path: Path, name: str = "storage_v41a.db") -> str:
    return f"sqlite+aiosqlite:///{(tmp_path / name).as_posix()}"


def _alembic_cfg(db_url: str) -> AlembicConfig:
    cfg = AlembicConfig(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _auth(token: str = "tok-user-a", **headers: str) -> dict[str, str]:
    result = {"Authorization": f"Bearer {token}"}
    result.update(headers)
    return result


class _SwitchableScanner:
    """Scanner wrapper whose verdict can be switched between initial upload and re-scan."""

    def __init__(self, inner: MockClamAVScanner) -> None:
        self.inner = inner

    async def scan_stream(self, stream: Any, *, timeout_sec: float = 15) -> Any:
        return await self.inner.scan_stream(stream, timeout_sec=timeout_sec)

    async def scan_bytes(self, data: bytes, *, timeout_sec: float = 15) -> Any:
        return await self.inner.scan_bytes(data, timeout_sec=timeout_sec)


async def _make_env(
    tmp_path: Path,
    *,
    scanner: Any | None = None,
    config: StorageConfig | None = None,
    clock: _FakeClock | None = None,
    enable_x_accel_redirect: bool = False,
) -> tuple[
    FastAPI,
    DatabaseManager,
    LocalFilesystemAdapter,
    StorageServiceV4,
    StorageServiceV41a,
    _FakeClock,
]:
    active_clock = clock or _FakeClock()
    db_url = _sqlite_url(tmp_path)
    await asyncio.to_thread(command.upgrade, _alembic_cfg(db_url), "0006_storage")
    db = DatabaseManager(DatabaseConfig(url=db_url))
    encryption = _TestEncryption()
    async with db.session_factory() as session:
        session.add(
            UserRecord(
                id="admin-1",
                name="Admin One",
                status="active",
                created_at=active_clock.now(),
                updated_at=active_clock.now(),
            )
        )
        await session.flush()
        session.add(
            AdminMfaRecord(
                user_id="admin-1",
                totp_secret_encrypted_ref=encryption.encrypt(
                    ADMIN_TOTP_SECRET.encode("utf-8"),
                    context="admin_mfa:admin-1",
                ),
                enabled=True,
                created_at=active_clock.now(),
                updated_at=active_clock.now(),
            )
        )
        await session.commit()

    adapter = LocalFilesystemAdapter(
        tmp_path / "storage_root",
        signing_secret=b"test-storage-hmac-secret-32-bytes!",
        clock=active_clock,
    )
    active_scanner = scanner or MockClamAVScanner()
    idempotency = IdempotencyService(db.session_factory, clock=active_clock)
    audit_service = AuditService(db.session_factory, clock=active_clock)
    ns = KeyNamespace(env="test", app_id="core")
    redis_control = RedisControlClient(
        InMemoryRedisBackend(), ns, hmac_secret="test-redis-hmac-secret"
    )
    cfg = config or StorageConfig()
    service_v4 = StorageServiceV4(
        db.session_factory,
        adapter=adapter,
        scanner=active_scanner,
        idempotency=idempotency,
        config=cfg,
        clock=active_clock,
    )
    service_v41a = StorageServiceV41a(
        db.session_factory,
        adapter=adapter,
        scanner=active_scanner,
        idempotency=idempotency,
        config=cfg,
        clock=active_clock,
        enable_x_accel_redirect=enable_x_accel_redirect,
        audit_service=audit_service,
        encryption=encryption,
        redis_control=redis_control,
    )
    resolver = _StubAccessResolver()
    app = FastAPI()
    register_exception_handlers(app)
    # Mount V4.1a BEFORE V4 so static routes (/files/quota, /files/folders) match first.
    app.include_router(build_storage_v41a_router(service_v41a, resolver=resolver))
    app.include_router(build_storage_v4_router(service_v4, resolver=resolver))
    return app, db, adapter, service_v4, service_v41a, active_clock


def _totp_code(clock: _FakeClock) -> str:
    return pyotp.TOTP(ADMIN_TOTP_SECRET, digits=6, interval=30).at(int(clock.now().timestamp()))


async def _upload_via_api(
    client: httpx.AsyncClient,
    *,
    filename: str,
    content_type: str,
    data: bytes,
    token: str = "tok-user-a",
    key_prefix: str = "u",
    sync_confirm: bool = True,
) -> tuple[str, str]:
    r_up = await client.post(
        "/api/v1/files/upload-url",
        headers=_auth(token, **{"Idempotency-Key": f"{key_prefix}-up"}),
        json={"filename": filename, "content_type": content_type, "size": len(data)},
    )
    assert r_up.status_code == 200
    up = r_up.json()
    file_id: str = up["id"]
    upload_url: str = up["url"]
    # Upload through the public HMAC local-upload route (zero Bearer/cookie!).
    r_local = await client.post(upload_url, content=data)
    assert r_local.status_code == 200
    if sync_confirm:
        r_conf = await client.post(
            f"/api/v1/files/{file_id}/confirm",
            headers=_auth(token, **{"Idempotency-Key": f"{key_prefix}-conf"}),
        )
        assert r_conf.status_code == 200
    return file_id, upload_url


async def test_confirm_async_clean_and_eicar_and_sync_confirm_preserved(tmp_path: Path) -> None:
    app, db, _adapter, _s4, service_v41a, _clock = await _make_env(tmp_path)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Clean async confirm -> 202 -> scanning -> worker marks clean.
            fid_clean, _ = await _upload_via_api(
                client,
                filename="async_ok.png",
                content_type="image/png",
                data=PNG_BYTES,
                key_prefix="ac",
                sync_confirm=False,
            )
            r_async = await client.post(
                f"/api/v1/files/{fid_clean}/confirm-async",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "ac-conf"}),
            )
            assert r_async.status_code == 202
            assert r_async.json()["scan_state"] == "scanning"

            # Verify outbox emitted storage.scan targeting jobs:storage_scan.
            async with db.session_factory() as session:
                topics = list((await session.scalars(select(OutboxEvent.topic))).all())
            assert "file.uploaded" in topics
            assert "storage.scan" in topics
            assert resolve_stream_for_topic("storage.scan") == STREAM_STORAGE_SCAN

            # Worker processes scan job outside open DB TX.
            scanned = await service_v41a.process_async_scan_job(fid_clean)
            assert scanned.scan_state == "clean"
            assert scanned.sha256 == hashlib.sha256(PNG_BYTES).hexdigest()

            # Idempotent replay of worker job returns clean without error.
            scanned_again = await service_v41a.process_async_scan_job(fid_clean)
            assert scanned_again.scan_state == "clean"

            # 2. EICAR async confirm -> 202 -> worker marks quarantined & blocks download.
            fid_bad, _ = await _upload_via_api(
                client,
                filename="bad.txt",
                content_type="text/plain",
                data=EICAR_SIGNATURE,
                key_prefix="ae",
                sync_confirm=False,
            )
            r_async_bad = await client.post(
                f"/api/v1/files/{fid_bad}/confirm-async",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "ae-conf"}),
            )
            assert r_async_bad.status_code == 202
            bad_meta = await service_v41a.process_async_scan_job(fid_bad)
            assert bad_meta.scan_state == "quarantined"

            r_dl_blocked = await client.post(
                f"/api/v1/files/{fid_bad}/download-url",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "ae-dl"}),
                json={"disposition": "attachment"},
            )
            assert r_dl_blocked.status_code == 423

            async with db.session_factory() as session:
                all_topics = set((await session.scalars(select(OutboxEvent.topic))).all())
            assert {"file.scanned", "file.quarantined"}.issubset(all_topics)

            # 3. Strict V4 sync confirm remains untouched (200 File with exact 3 keys).
            r_up = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "sync-up"}),
                json={"filename": "s.png", "content_type": "image/png", "size": len(PNG_BYTES)},
            )
            fid_sync = r_up.json()["id"]
            assert (await client.post(r_up.json()["url"], content=PNG_BYTES)).status_code == 200
            r_sync = await client.post(
                f"/api/v1/files/{fid_sync}/confirm",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "sync-conf"}),
            )
            assert r_sync.status_code == 200
            assert set(r_sync.json().keys()) == {"id", "url", "expires_at"}
    finally:
        await db.dispose()


async def test_local_upload_hmac_tamper_expiry_wrong_mode_and_oversize(tmp_path: Path) -> None:
    app, db, adapter, _s4, _s41a, clock = await _make_env(tmp_path)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_up = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "lu-up"}),
                json={"filename": "doc.txt", "content_type": "text/plain", "size": 20},
            )
            assert r_up.status_code == 200
            upload_url = r_up.json()["url"]
            token = upload_url.rsplit("/", 1)[-1]

            # 1. Tampered HMAC signature -> 403
            tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
            r_tamp = await client.post(f"/api/v1/files/local-upload/{tampered}", content=b"x" * 20)
            assert r_tamp.status_code == 403

            # 2. Wrong mode (download token used on upload endpoint) -> 403
            dl_token = build_hmac_token(
                SignedTokenClaims(
                    file_id="f-x",
                    version_id=1,
                    object_key="default/wrongmode",
                    mode="download",
                    disposition="attachment",
                    max_bytes=20,
                    exp=int(clock.now().timestamp()) + 300,
                ),
                signing_secret=b"test-storage-hmac-secret-32-bytes!",
            )
            r_mode = await client.post(f"/api/v1/files/local-upload/{dl_token}", content=b"x" * 20)
            assert r_mode.status_code == 403

            # 3. Oversized body (> max_bytes=20) -> 413
            r_big = await client.post(upload_url, content=b"Z" * 25)
            assert r_big.status_code == 413

            # 4. Oversized Content-Length header -> 413
            r_cl = await client.post(
                upload_url,
                headers={"Content-Length": "100"},
                content=b"Z" * 100,
            )
            assert r_cl.status_code == 413

            # 5. Valid upload with zero auth headers succeeds -> 200
            r_ok = await client.post(upload_url, content=b"A" * 20)
            assert r_ok.status_code == 200
            assert r_ok.json()["size_bytes"] == 20

            # 6. Expired token -> 403
            clock.advance(1000)
            r_exp = await client.post(upload_url, content=b"A" * 20)
            assert r_exp.status_code == 403
            assert adapter.verify_token is not None
    finally:
        await db.dispose()


async def test_list_metadata_etag_patch_replay_and_content_range_csp(tmp_path: Path) -> None:
    app, db, _adapter, _s4, _s41a, _clock = await _make_env(tmp_path)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Create folder & upload 2 files for user-a + 1 for user-b.
            r_fld = await client.post(
                "/api/v1/files/folders",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "fld-1"}),
                json={"name": "Projects"},
            )
            assert r_fld.status_code == 201
            folder_id = r_fld.json()["id"]

            fid1, _ = await _upload_via_api(
                client,
                filename="photo_گزارش.png",
                content_type="image/png",
                data=PNG_BYTES,
                key_prefix="f1",
            )
            fid2, _ = await _upload_via_api(
                client,
                filename="notes_100%.txt",
                content_type="text/plain",
                data=TEXT_BYTES,
                key_prefix="f2",
            )
            await _upload_via_api(
                client,
                filename="secret_b.txt",
                content_type="text/plain",
                data=TEXT_BYTES,
                token="tok-user-b",
                key_prefix="fb",
            )

            # GET /files paging (limit=1) & user isolation
            r_p1 = await client.get("/api/v1/files?limit=1", headers=_auth("tok-user-a"))
            assert r_p1.status_code == 200
            p1 = r_p1.json()
            assert len(p1["items"]) == 1 and p1["has_more"] is True and p1["next_cursor"]
            assert "url" not in p1["items"][0]
            r_p2 = await client.get(
                f"/api/v1/files?limit=1&cursor={p1['next_cursor']}", headers=_auth("tok-user-a")
            )
            assert r_p2.status_code == 200
            assert len(r_p2.json()["items"]) == 1
            seen_ids = {p1["items"][0]["id"], r_p2.json()["items"][0]["id"]}
            assert seen_ids == {fid1, fid2}

            # Filtering: q (LIKE literal %), mime_prefix
            r_q = await client.get("/api/v1/files?q=100%", headers=_auth("tok-user-a"))
            assert [i["id"] for i in r_q.json()["items"]] == [fid2]
            r_mime = await client.get(
                "/api/v1/files?mime_prefix=image/", headers=_auth("tok-user-a")
            )
            assert [i["id"] for i in r_mime.json()["items"]] == [fid1]

            # GET /files/{id}/metadata: strong ETag, 304, zero URL, cross-user 403.
            r_meta = await client.get(f"/api/v1/files/{fid1}/metadata", headers=_auth("tok-user-a"))
            assert r_meta.status_code == 200
            assert "url" not in r_meta.json()
            etag = r_meta.headers["etag"]
            assert etag == f'"{r_meta.json()["version"]}"'
            r_304 = await client.get(
                f"/api/v1/files/{fid1}/metadata",
                headers=_auth("tok-user-a", **{"If-None-Match": etag}),
            )
            assert r_304.status_code == 304
            assert (
                await client.get(f"/api/v1/files/{fid1}/metadata", headers=_auth("tok-user-b"))
            ).status_code == 403

            # PATCH /files/{id}: 428 missing If-Match, 412 stale/weak, unknown metadata 422
            patch_body = {
                "filename": "renamed.png",
                "folder_id": folder_id,
                "visibility": "shared",
                "metadata_json": {"category": "design", "tags": ["v4"]},
            }
            assert (
                await client.patch(
                    f"/api/v1/files/{fid1}",
                    headers=_auth("tok-user-a", **{"Idempotency-Key": "p-428"}),
                    json=patch_body,
                )
            ).status_code == 428
            assert (
                await client.patch(
                    f"/api/v1/files/{fid1}",
                    headers=_auth("tok-user-a", **{"Idempotency-Key": "p-412", "If-Match": '"99"'}),
                    json=patch_body,
                )
            ).status_code == 412
            assert (
                await client.patch(
                    f"/api/v1/files/{fid1}",
                    headers=_auth(
                        "tok-user-a",
                        **{"Idempotency-Key": "p-badmeta", "If-Match": etag},
                    ),
                    json={"metadata_json": {"forbidden_key": "x"}},
                )
            ).status_code == 422

            # Successful PATCH + replay-before-If-Match (SC-12: even with stale/missing If-Match!)
            r_patch = await client.patch(
                f"/api/v1/files/{fid1}",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "p-ok", "If-Match": etag}),
                json=patch_body,
            )
            assert r_patch.status_code == 200
            assert r_patch.json()["folder_id"] == folder_id
            assert r_patch.json()["visibility"] == "shared"
            r_replay = await client.patch(
                f"/api/v1/files/{fid1}",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "p-ok", "If-Match": '"999"'}),
                json=patch_body,
            )
            assert r_replay.status_code == 200
            assert r_replay.json() == r_patch.json()

            # Filter by folder_id + trashed
            r_in_fld = await client.get(
                f"/api/v1/files?folder_id={folder_id}", headers=_auth("tok-user-a")
            )
            assert [i["id"] for i in r_in_fld.json()["items"]] == [fid1]

            # GET /files/{id}/content: 200, Range 206, invalid 416, CSP: sandbox, nosniff, RFC 5987
            r_inline = await client.get(
                f"/api/v1/files/{fid1}/content?disposition=inline",
                headers=_auth("tok-user-a"),
            )
            assert r_inline.status_code == 200
            assert r_inline.headers["content-security-policy"] == "sandbox"
            assert r_inline.headers["x-content-type-options"] == "nosniff"
            assert "filename*=UTF-8''" in r_inline.headers["content-disposition"]
            assert r_inline.content == PNG_BYTES

            r_206 = await client.get(
                f"/api/v1/files/{fid2}/content",
                headers=_auth("tok-user-a", Range="bytes=0-4"),
            )
            assert r_206.status_code == 206
            assert r_206.headers["content-range"] == f"bytes 0-4/{len(TEXT_BYTES)}"
            assert r_206.content == TEXT_BYTES[:5]

            r_416 = await client.get(
                f"/api/v1/files/{fid2}/content",
                headers=_auth("tok-user-a", Range="bytes=99999-"),
            )
            assert r_416.status_code == 416
            assert r_416.headers["content-range"] == f"bytes */{len(TEXT_BYTES)}"

            # POST /files/{id}/download-url with inline returns CSP: sandbox header metadata
            r_dl_url = await client.post(
                f"/api/v1/files/{fid1}/download-url",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "dl-inline"}),
                json={"disposition": "inline"},
            )
            assert r_dl_url.status_code == 200
            assert r_dl_url.json()["headers"]["Content-Security-Policy"] == "sandbox"
    finally:
        await db.dispose()


async def test_x_accel_redirect_and_folders_crud_cycle_depth_quota(tmp_path: Path) -> None:
    app, db, _adapter, _s4, _s41a, _clock = await _make_env(
        tmp_path, enable_x_accel_redirect=True
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Default quota before any upload
            r_q0 = await client.get("/api/v1/files/quota", headers=_auth("tok-user-a"))
            assert r_q0.status_code == 200
            assert r_q0.json()["used_bytes"] == 0 and r_q0.json()["reserved_bytes"] == 0

            # X-Accel-Redirect header mode on GET /files/{id}/content
            fid, _ = await _upload_via_api(
                client,
                filename="accel.png",
                content_type="image/png",
                data=PNG_BYTES,
                key_prefix="acc",
            )
            r_accel = await client.get(
                f"/api/v1/files/{fid}/content?disposition=inline",
                headers=_auth("tok-user-a"),
            )
            assert r_accel.status_code == 200
            assert r_accel.headers["x-accel-redirect"].startswith("/_protected_storage/")
            assert r_accel.headers["content-security-policy"] == "sandbox"
            assert r_accel.headers["x-content-type-options"] == "nosniff"
            assert r_accel.content == b""

            # Quota reflects uploaded file
            r_q1 = await client.get("/api/v1/files/quota", headers=_auth("tok-user-a"))
            assert r_q1.json()["used_bytes"] == len(PNG_BYTES)
            assert r_q1.json()["used_file_count"] == 1

            # Root folder + case-insensitive duplicate root rejected (409)
            r_root = await client.post(
                "/api/v1/files/folders",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "rf-1"}),
                json={"name": "RootDocs"},
            )
            assert r_root.status_code == 201
            root_id = r_root.json()["id"]
            root_etag = r_root.headers["etag"]

            r_dup = await client.post(
                "/api/v1/files/folders",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "rf-dup"}),
                json={"name": "rootdocs"},
            )
            assert r_dup.status_code == 409

            # User B cannot mutate user A's folder
            assert (
                await client.patch(
                    f"/api/v1/files/folders/{root_id}",
                    headers=_auth("tok-user-b", **{"If-Match": root_etag}),
                    json={"name": "Stolen"},
                )
            ).status_code == 403

            # Build chain to depth 10; depth 11 MUST fail (422)
            parent_id = root_id
            last_id = root_id
            for d in range(1, 11):
                r_child = await client.post(
                    "/api/v1/files/folders",
                    headers=_auth("tok-user-a", **{"Idempotency-Key": f"rf-d{d}"}),
                    json={"name": f"L{d}", "parent_id": parent_id},
                )
                assert r_child.status_code == 201, f"Failed at depth {d}: {r_child.text}"
                parent_id = r_child.json()["id"]
                last_id = parent_id

            r_d11 = await client.post(
                "/api/v1/files/folders",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "rf-d11"}),
                json={"name": "TooDeep", "parent_id": last_id},
            )
            assert r_d11.status_code == 422
            assert r_d11.json()["code"] == "MAX_FOLDER_DEPTH_EXCEEDED"

            # Self-cycle & descendant-cycle rejected (409 FOLDER_CYCLE)
            r_self = await client.patch(
                f"/api/v1/files/folders/{root_id}",
                headers=_auth("tok-user-a", **{"If-Match": root_etag}),
                json={"parent_id": root_id},
            )
            assert r_self.status_code == 409 and r_self.json()["code"] == "FOLDER_CYCLE"

            r_desc = await client.patch(
                f"/api/v1/files/folders/{root_id}",
                headers=_auth("tok-user-a", **{"If-Match": root_etag}),
                json={"parent_id": last_id},
            )
            assert r_desc.status_code == 409 and r_desc.json()["code"] == "FOLDER_CYCLE"

            # Soft-delete root folder cascades subtree and allows recreating RootDocs
            r_del = await client.delete(
                f"/api/v1/files/folders/{root_id}",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "rf-del"}),
            )
            assert r_del.status_code == 200 and r_del.json() == {"ok": True}

            r_re = await client.post(
                "/api/v1/files/folders",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "rf-re"}),
                json={"name": "rootdocs"},
            )
            assert r_re.status_code == 201
    finally:
        await db.dispose()


async def test_admin_quarantine_mfa_rescan_quotas_usage_and_internal_routes(
    tmp_path: Path,
) -> None:
    switchable = _SwitchableScanner(MockClamAVScanner())
    app, db, adapter, _s4, _s41a, clock = await _make_env(tmp_path, scanner=switchable)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Admin RBAC check
            assert (
                await client.get("/api/v1/admin/files", headers=_auth("tok-user-a"))
            ).status_code == 401
            assert (
                await client.get("/api/v1/admin/files", headers=_auth("tok-admin-noperm"))
            ).status_code == 403

            # Upload 1 clean file & 1 EICAR quarantined file
            fid_clean, _ = await _upload_via_api(
                client,
                filename="clean.png",
                content_type="image/png",
                data=PNG_BYTES,
                key_prefix="adm-c",
            )
            fid_eicar, _ = await _upload_via_api(
                client,
                filename="virus.txt",
                content_type="text/plain",
                data=EICAR_SIGNATURE,
                key_prefix="adm-e",
                sync_confirm=False,
            )
            r_conf_eicar = await client.post(
                f"/api/v1/files/{fid_eicar}/confirm",
                headers=_auth("tok-user-a", **{"Idempotency-Key": "adm-ec"}),
            )
            assert r_conf_eicar.status_code == 423

            # Upload a clean text file while scanner forces quarantine (simulates false positive)
            switchable.inner = MockClamAVScanner(force_verdict="quarantined")
            fid_fp, _ = await _upload_via_api(
                client,
                filename="fp.txt",
                content_type="text/plain",
                data=TEXT_BYTES,
                key_prefix="adm-fp",
                sync_confirm=False,
            )
            assert (
                await client.post(
                    f"/api/v1/files/{fid_fp}/confirm",
                    headers=_auth("tok-user-a", **{"Idempotency-Key": "adm-fpc"}),
                )
            ).status_code == 423
            switchable.inner = MockClamAVScanner()

            # 2. Admin files & quarantine queues (metadata only, zero URL)
            r_adm_list = await client.get("/api/v1/admin/files", headers=_auth("tok-admin"))
            assert r_adm_list.status_code == 200
            assert len(r_adm_list.json()["items"]) == 3
            assert all("url" not in item for item in r_adm_list.json()["items"])

            r_q_list = await client.get(
                "/api/v1/admin/files/quarantine", headers=_auth("tok-admin")
            )
            assert r_q_list.status_code == 200
            assert {i["id"] for i in r_q_list.json()["items"]} == {fid_eicar, fid_fp}

            # 3. Quarantine release with bad MFA -> 401
            r_bad_mfa = await client.post(
                f"/api/v1/admin/files/{fid_eicar}/quarantine/decision",
                headers=_auth("tok-admin", **{"Idempotency-Key": "q-badmfa"}),
                json={"decision": "release", "reason": "Manual check", "code": "000000"},
            )
            assert r_bad_mfa.status_code == 401

            # 4. Release on EICAR MUST FAIL re-scan (423) even with valid MFA!
            valid_code = _totp_code(clock)
            r_rel_eicar = await client.post(
                f"/api/v1/admin/files/{fid_eicar}/quarantine/decision",
                headers=_auth("tok-admin", **{"Idempotency-Key": "q-rel-eicar"}),
                json={"decision": "release", "reason": "Force release", "code": valid_code},
            )
            assert r_rel_eicar.status_code == 423
            assert r_rel_eicar.json()["code"] == "RESCAN_FAILED"

            # Replaying same TOTP code in same time-step MUST be rejected (anti-replay -> 401)
            r_replay_mfa = await client.post(
                f"/api/v1/admin/files/{fid_fp}/quarantine/decision",
                headers=_auth("tok-admin", **{"Idempotency-Key": "q-rel-replay"}),
                json={"decision": "release", "reason": "False positive", "code": valid_code},
            )
            assert r_replay_mfa.status_code == 401

            # Advance 30s -> fresh TOTP releases false-positive clean file!
            clock.advance(30)
            r_rel_fp = await client.post(
                f"/api/v1/admin/files/{fid_fp}/quarantine/decision",
                headers=_auth("tok-admin", **{"Idempotency-Key": "q-rel-fp"}),
                json={"decision": "release", "reason": "Verified clean", "code": _totp_code(clock)},
            )
            assert r_rel_fp.status_code == 200
            assert r_rel_fp.json()["scan_state"] == "clean"
            assert r_rel_fp.json()["rescan_verdict"] == "clean"

            # Purge blocked by legal_hold (409), succeeds once hold cleared
            async with db.session_factory() as session:
                frow = await session.get(FileRecord, fid_eicar)
                assert frow is not None
                obj_key = frow.object_key
                frow.legal_hold = True
                await session.commit()

            clock.advance(30)
            r_purge_lh = await client.post(
                f"/api/v1/admin/files/{fid_eicar}/quarantine/decision",
                headers=_auth("tok-admin", **{"Idempotency-Key": "q-prg-lh"}),
                json={"decision": "purge", "reason": "Remove malware", "code": _totp_code(clock)},
            )
            assert (
                r_purge_lh.status_code == 409
                and r_purge_lh.json()["code"] == "LEGAL_HOLD_ACTIVE"
            )

            async with db.session_factory() as session:
                frow2 = await session.get(FileRecord, fid_eicar)
                assert frow2 is not None
                frow2.legal_hold = False
                await session.commit()

            clock.advance(30)
            r_purge_ok = await client.post(
                f"/api/v1/admin/files/{fid_eicar}/quarantine/decision",
                headers=_auth("tok-admin", **{"Idempotency-Key": "q-prg-ok"}),
                json={"decision": "purge", "reason": "Remove malware", "code": _totp_code(clock)},
            )
            assert r_purge_ok.status_code == 200
            assert r_purge_ok.json()["scan_state"] == "purged"
            assert r_purge_ok.json()["released_bytes"] == len(EICAR_SIGNATURE)
            assert not (adapter.root_dir / obj_key).exists()

            # 5. Admin quotas list & PUT (If-Match 428/412 + audited) & usage
            r_quotas = await client.get("/api/v1/admin/storage/quotas", headers=_auth("tok-admin"))
            assert r_quotas.status_code == 200
            user_q = next(i for i in r_quotas.json()["items"] if i["scope_id"] == "user-a")
            q_etag = user_q["etag"]

            assert (
                await client.put(
                    "/api/v1/admin/storage/quotas/user-a",
                    headers=_auth("tok-admin", **{"Idempotency-Key": "aq-428"}),
                    json={"scope_type": "user", "soft_limit_bytes": 1000, "hard_limit_bytes": 2000},
                )
            ).status_code == 428
            assert (
                await client.put(
                    "/api/v1/admin/storage/quotas/user-a",
                    headers=_auth(
                        "tok-admin", **{"Idempotency-Key": "aq-412", "If-Match": '"badetag"'}
                    ),
                    json={"scope_type": "user", "soft_limit_bytes": 1000, "hard_limit_bytes": 2000},
                )
            ).status_code == 412

            r_q_upd = await client.put(
                "/api/v1/admin/storage/quotas/user-a",
                headers=_auth("tok-admin", **{"Idempotency-Key": "aq-ok", "If-Match": q_etag}),
                json={"scope_type": "user", "soft_limit_bytes": 1000, "hard_limit_bytes": 2000},
            )
            assert r_q_upd.status_code == 200
            assert r_q_upd.json()["hard_limit_bytes"] == 2000
            assert r_q_upd.headers["etag"] != q_etag

            r_usage = await client.get("/api/v1/admin/storage/usage", headers=_auth("tok-admin"))
            assert r_usage.status_code == 200
            usage = r_usage.json()
            assert usage["purged_count"] == 1
            assert usage["quarantined_count"] == 0
            assert usage["active_files"] == 2

            async with db.session_factory() as session:
                audit_actions = set((await session.scalars(select(AuditLogRecord.action))).all())
            assert "admin.storage_quota_updated" in audit_actions
            assert "admin.file_quarantine_released" in audit_actions
            assert "admin.file_quarantine_purged" in audit_actions

            # 6. Internal routes: scope check, metadata, download-url, from-artifact
            assert (
                await client.get(
                    f"/api/v1/internal/files/{fid_clean}/metadata",
                    headers=_auth("tok-svc-noscope"),
                )
            ).status_code == 403

            r_imeta = await client.get(
                f"/api/v1/internal/files/{fid_clean}/metadata",
                headers=_auth("tok-svc-read"),
            )
            assert r_imeta.status_code == 200
            imeta = r_imeta.json()
            assert imeta["sha256"] == hashlib.sha256(PNG_BYTES).hexdigest()
            assert imeta["scan_state"] == "clean"
            assert imeta["acl_scope"] == "private"

            r_idl = await client.post(
                f"/api/v1/internal/files/{fid_clean}/download-url",
                headers=_auth("tok-svc-read", **{"Idempotency-Key": "idl-1"}),
                json={"disposition": "attachment"},
            )
            assert r_idl.status_code == 200 and r_idl.json()["url"]

            # Create a pending_upload file to verify internal download-url blocks non-clean
            fid_pend, _ = await _upload_via_api(
                client,
                filename="pending.txt",
                content_type="text/plain",
                data=TEXT_BYTES,
                key_prefix="pend",
                sync_confirm=False,
            )
            assert (
                await client.post(
                    f"/api/v1/internal/files/{fid_pend}/download-url",
                    headers=_auth("tok-svc-read", **{"Idempotency-Key": "idl-pend"}),
                    json={"disposition": "attachment"},
                )
            ).status_code == 409

            # Internal from-artifact credits quota under target owner + emits events
            artifact = b"Generated report payload"
            r_art = await client.post(
                "/api/v1/internal/files/from-artifact",
                headers=_auth("tok-svc-write", **{"Idempotency-Key": "art-1"}),
                json={
                    "owner_id": "user-b",
                    "filename": "report.txt",
                    "content_type": "text/plain",
                    "content_base64": base64.b64encode(artifact).decode("ascii"),
                    "visibility": "private",
                    "metadata_json": {"source": "ai-gateway"},
                },
            )
            assert r_art.status_code == 201
            assert r_art.json()["scan_state"] == "clean"
            assert r_art.json()["owner_id"] == "user-b"

            async with db.session_factory() as session:
                qb = await session.get(StorageQuotaRecord, ("user", "user-b"))
                assert qb is not None
                assert qb.used_bytes == len(artifact)
                assert qb.reserved_bytes == 0
                assert qb.used_file_count == 1

            # EICAR artifact rejected 423
            r_art_bad = await client.post(
                "/api/v1/internal/files/from-artifact",
                headers=_auth("tok-svc-write", **{"Idempotency-Key": "art-bad"}),
                json={
                    "owner_id": "user-b",
                    "filename": "bad.txt",
                    "content_type": "text/plain",
                    "content_base64": base64.b64encode(EICAR_SIGNATURE).decode("ascii"),
                },
            )
            assert r_art_bad.status_code == 423
    finally:
        await db.dispose()
