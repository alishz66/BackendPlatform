"""Integration, contract, security, quota, and migration tests for T-3.3a storage V4.0."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi import FastAPI
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError

from database.idempotency import IdempotencyService
from database.models import OutboxEvent
from platform_access.policy import Principal, ServicePrincipal
from platform_core.errors import ConflictError, UnauthorizedError, register_exception_handlers
from platform_db.engine import DatabaseConfig, DatabaseManager
from platform_storage import (
    SYNC_AV_MAX_BYTES,
    SYNC_AV_TIMEOUT_SEC,
    InvalidUploadTokenError,
    LocalFilesystemAdapter,
    MultipartConstraintError,
    MultipartPart,
    PathTraversalError,
    S3CompatibleAdapter,
    SignedTokenClaims,
    build_content_disposition,
    build_hmac_token,
    detect_mime_from_magic,
    sanitize_filename,
    verify_hmac_token,
)
from storage import (
    EICAR_SIGNATURE,
    FILE_FOLDERS_UNIQUE_INDEX_PG_SQL,
    FileDerivativeRecord,
    FileFolderRecord,
    FileRecord,
    FileShareRecord,
    FileVersionRecord,
    MockClamAVScanner,
    StorageConfig,
    StorageQuotaRecord,
    StorageServiceV4,
    build_storage_v4_router,
    check_version_limit,
    get_folder_unique_index_ddl,
    reconcile_user_quota,
    release_expired_pending_uploads,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
OPENAPI_PATH = REPO_ROOT / "docs" / "Backend_Core_OpenAPI.json"

PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 32


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 26, 16, 30, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: int) -> None:
        self.current = self.current + timedelta(seconds=seconds)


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

    async def authenticate_access_token(self, token: str, *, admin: bool = False) -> Principal:
        _ = admin
        principal = self._users.get(token)
        if principal is None:
            raise UnauthorizedError("Invalid token.", code="UNAUTHORIZED")
        return principal

    async def authenticate_service_token(self, token: str) -> ServicePrincipal:
        _ = token
        raise UnauthorizedError("Not supported in test.", code="UNAUTHORIZED")

    async def resolve_refresh_cookie_session(self, raw_token: str, *, admin: bool = False) -> str:
        _ = (raw_token, admin)
        raise UnauthorizedError("Not supported in test.", code="UNAUTHORIZED")

    def verify_csrf_for_session(self, session_id: str, csrf_token: str | None) -> None:
        _ = (session_id, csrf_token)


def _sqlite_url(tmp_path: Path, name: str = "storage.db") -> str:
    return f"sqlite+aiosqlite:///{(tmp_path / name).as_posix()}"


def _alembic_cfg(db_url: str, *, output_buffer: io.StringIO | None = None) -> AlembicConfig:
    cfg = AlembicConfig(str(ALEMBIC_INI), stdout=output_buffer)
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _auth_header(token: str = "tok-user-a", *, key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


async def _make_env(
    tmp_path: Path,
    *,
    scanner: MockClamAVScanner | None = None,
    config: StorageConfig | None = None,
    clock: _FakeClock | None = None,
) -> tuple[
    FastAPI,
    DatabaseManager,
    LocalFilesystemAdapter,
    StorageServiceV4,
    _FakeClock,
]:
    active_clock = clock or _FakeClock()
    db_url = _sqlite_url(tmp_path)
    await asyncio.to_thread(command.upgrade, _alembic_cfg(db_url), "0006_storage")
    db = DatabaseManager(DatabaseConfig(url=db_url))
    adapter = LocalFilesystemAdapter(
        tmp_path / "storage_root",
        signing_secret=b"test-storage-hmac-secret-32-bytes!",
        clock=active_clock,
    )
    idempotency = IdempotencyService(db.session_factory, clock=active_clock)
    service = StorageServiceV4(
        db.session_factory,
        adapter=adapter,
        scanner=scanner or MockClamAVScanner(),
        idempotency=idempotency,
        config=config or StorageConfig(),
        clock=active_clock,
    )
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(build_storage_v4_router(service, resolver=_StubAccessResolver()))
    return app, db, adapter, service, active_clock


def _object_key_from_upload_url(adapter: LocalFilesystemAdapter, upload_url: str) -> str:
    token = upload_url.rsplit("/", 1)[-1]
    claims = adapter.verify_token(token, expected_mode="upload")
    return claims.object_key


def test_alembic_storage_branch_roundtrip_and_pg_ddl(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    expected_tables = {
        "file_folders",
        "files",
        "file_versions",
        "file_shares",
        "storage_quotas",
        "file_derivatives",
    }
    db_url = _sqlite_url(tmp_path, "alembic_storage.db")
    cfg = _alembic_cfg(db_url)

    # Branch-scoped migration verification (parallel wave safe: no single-head assertion).
    command.upgrade(cfg, "0006_storage")
    sync_engine = create_engine(db_url.replace("+aiosqlite", ""))
    try:
        tables = set(inspect(sync_engine).get_table_names())
        assert expected_tables.issubset(tables)
        with sync_engine.connect() as conn:
            idx_sql = conn.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND name='uq_file_folders_owner_parent_name_active'"
            ).scalar_one()
        assert "COALESCE" in idx_sql.upper()
    finally:
        sync_engine.dispose()

    command.downgrade(cfg, "0005_jobs")
    sync_engine = create_engine(db_url.replace("+aiosqlite", ""))
    try:
        tables_after_down = set(inspect(sync_engine).get_table_names())
        assert expected_tables.isdisjoint(tables_after_down)
    finally:
        sync_engine.dispose()

    command.upgrade(cfg, "0006_storage")
    sync_engine = create_engine(db_url.replace("+aiosqlite", ""))
    try:
        tables_after_reup = set(inspect(sync_engine).get_table_names())
        assert expected_tables.issubset(tables_after_reup)
    finally:
        sync_engine.dispose()

    # Verify PostgreSQL offline DDL emits UNIQUE NULLS NOT DISTINCT.
    capsys.readouterr()
    pg_cfg = _alembic_cfg("postgresql+asyncpg://user:pass@localhost/db")
    command.upgrade(pg_cfg, "0005_jobs:0006_storage", sql=True)
    pg_sql = capsys.readouterr().out
    assert "NULLS NOT DISTINCT" in pg_sql
    assert "lower(name)" in pg_sql
    assert "WHERE deleted_at IS NULL" in pg_sql
    assert "NULLS NOT DISTINCT" in get_folder_unique_index_ddl("postgresql")
    assert "NULLS NOT DISTINCT" in FILE_FOLDERS_UNIQUE_INDEX_PG_SQL


async def test_duplicate_root_folders_blocked_and_soft_delete_allows_recreate(
    tmp_path: Path,
) -> None:
    db_url = _sqlite_url(tmp_path, "folders.db")
    await asyncio.to_thread(command.upgrade, _alembic_cfg(db_url), "0006_storage")
    db = DatabaseManager(DatabaseConfig(url=db_url))
    clock = _FakeClock()
    try:
        async with db.session_factory() as session:
            session.add(
                FileFolderRecord(
                    id="f1",
                    owner_id="user-a",
                    parent_id=None,
                    name="Docs",
                    materialized_path="/f1/",
                    depth=0,
                    created_at=clock.now(),
                    updated_at=clock.now(),
                )
            )
            await session.commit()

        # Case-insensitive duplicate root folder for same owner MUST fail.
        with pytest.raises(IntegrityError):
            async with db.session_factory() as session:
                session.add(
                    FileFolderRecord(
                        id="f2",
                        owner_id="user-a",
                        parent_id=None,
                        name="docs",
                        materialized_path="/f2/",
                        depth=0,
                        created_at=clock.now(),
                        updated_at=clock.now(),
                    )
                )
                await session.commit()

        # Different owner with same root folder name succeeds.
        async with db.session_factory() as session:
            session.add(
                FileFolderRecord(
                    id="f3",
                    owner_id="user-b",
                    parent_id=None,
                    name="Docs",
                    materialized_path="/f3/",
                    depth=0,
                    created_at=clock.now(),
                    updated_at=clock.now(),
                )
            )
            await session.commit()

        # Soft-deleting f1 allows user-a to recreate Docs.
        async with db.session_factory() as session:
            folder = await session.get(FileFolderRecord, "f1")
            assert folder is not None
            folder.deleted_at = clock.now()
            await session.commit()

        async with db.session_factory() as session:
            session.add(
                FileFolderRecord(
                    id="f4",
                    owner_id="user-a",
                    parent_id=None,
                    name="docs",
                    materialized_path="/f4/",
                    depth=0,
                    created_at=clock.now(),
                    updated_at=clock.now(),
                )
            )
            await session.commit()
    finally:
        await db.dispose()


async def test_v4_happy_path_strict_schemas_and_d14_soft_delete(tmp_path: Path) -> None:
    assert SYNC_AV_MAX_BYTES == 26_214_400
    assert SYNC_AV_TIMEOUT_SEC == 15

    openapi_spec = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    upload_schema_keys = set(openapi_spec["components"]["schemas"]["Upload"]["properties"].keys())
    file_schema_keys = set(openapi_spec["components"]["schemas"]["File"]["properties"].keys())
    ok_schema_keys = set(openapi_spec["components"]["schemas"]["Ok"]["properties"].keys())

    app, db, adapter, _service, clock = await _make_env(tmp_path)
    try:
        # D-14: DELETE /files/{id} must expose ZERO `permanent` query parameter.
        generated_openapi = app.openapi()
        delete_params = generated_openapi["paths"]["/api/v1/files/{id}"]["delete"].get(
            "parameters", []
        )
        assert all(p["name"] != "permanent" for p in delete_params)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Request upload URL
            r_up = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth_header("tok-user-a", key="k-up-1"),
                json={
                    "filename": "../../dir/report.png",
                    "content_type": "image/png",
                    "size": len(PNG_BYTES),
                },
            )
            assert r_up.status_code == 200
            up_data = r_up.json()
            assert set(up_data.keys()) == upload_schema_keys == {"id", "url", "expires_at"}

            # Replay with same Idempotency-Key returns exact same payload.
            r_up_replay = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth_header("tok-user-a", key="k-up-1"),
                json={
                    "filename": "../../dir/report.png",
                    "content_type": "image/png",
                    "size": len(PNG_BYTES),
                },
            )
            assert r_up_replay.status_code == 200
            assert r_up_replay.json() == up_data

            file_id = up_data["id"]
            object_key = _object_key_from_upload_url(adapter, up_data["url"])
            assert "report" not in object_key  # Random UUID key decoupled from filename.

            # Before upload confirm, GET /files/{id} must block.
            r_pre_get = await client.get(
                f"/api/v1/files/{file_id}",
                headers=_auth_header("tok-user-a"),
            )
            assert r_pre_get.status_code == 409

            # Simulate presigned PUT directly to local storage adapter.
            await adapter.put_bytes(object_key, PNG_BYTES)

            # 2. Confirm upload (sync AV clean)
            r_conf = await client.post(
                f"/api/v1/files/{file_id}/confirm",
                headers=_auth_header("tok-user-a", key="k-conf-1"),
            )
            assert r_conf.status_code == 200
            conf_data = r_conf.json()
            assert set(conf_data.keys()) == file_schema_keys == {"id", "url", "expires_at"}
            assert conf_data["id"] == file_id

            # 3. Cross-user access denied (user B cannot GET/confirm/DELETE user A's file).
            r_b_get = await client.get(
                f"/api/v1/files/{file_id}",
                headers=_auth_header("tok-user-b"),
            )
            assert r_b_get.status_code == 403
            r_b_del = await client.delete(
                f"/api/v1/files/{file_id}",
                headers=_auth_header("tok-user-b", key="k-b-del"),
            )
            assert r_b_del.status_code == 403
            r_b_conf = await client.post(
                f"/api/v1/files/{file_id}/confirm",
                headers=_auth_header("tok-user-b", key="k-b-conf"),
            )
            assert r_b_conf.status_code == 403

            # 4. Authorized GET returns strict File schema.
            r_get = await client.get(
                f"/api/v1/files/{file_id}",
                headers=_auth_header("tok-user-a"),
            )
            assert r_get.status_code == 200
            assert set(r_get.json().keys()) == file_schema_keys

            # Attach an active share to verify DELETE revokes shares immediately.
            async with db.session_factory() as session:
                session.add(
                    FileShareRecord(
                        id="share-1",
                        file_id=file_id,
                        created_by="user-a",
                        share_type="link",
                        token_digest=hashlib.sha256(b"secret").hexdigest(),
                        permission="download",
                        created_at=clock.now(),
                    )
                )
                await session.commit()

            # 5. DELETE with ?permanent=true MUST still strictly soft-delete (D-14).
            r_del = await client.delete(
                f"/api/v1/files/{file_id}?permanent=true",
                headers=_auth_header("tok-user-a", key="k-del-1"),
            )
            assert r_del.status_code == 200
            assert set(r_del.json().keys()) == ok_schema_keys == {"ok"}
            assert r_del.json() == {"ok": True}

            # Verify soft-delete state, sha256, share revocation, object retained, outbox topics.
            async with db.session_factory() as session:
                frow = await session.get(FileRecord, file_id)
                assert frow is not None
                assert frow.deleted_at is not None
                assert frow.filename == "report.png"
                assert frow.sha256 == hashlib.sha256(PNG_BYTES).hexdigest()
                share = await session.get(FileShareRecord, "share-1")
                assert share is not None
                assert share.revoked_at is not None
                topics = list((await session.scalars(select(OutboxEvent.topic))).all())
            assert {"file.uploaded", "file.scanned", "file.deleted"}.issubset(set(topics))
            assert (await adapter.stat_object(object_key)).size_bytes == len(PNG_BYTES)

            # Deleted file GET returns 409.
            r_after_del = await client.get(
                f"/api/v1/files/{file_id}",
                headers=_auth_header("tok-user-a"),
            )
            assert r_after_del.status_code == 409
    finally:
        await db.dispose()


async def test_legal_hold_blocks_delete(tmp_path: Path) -> None:
    app, db, adapter, _service, _clock = await _make_env(tmp_path)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_up = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth_header("tok-user-a", key="k-lh-up"),
                json={"filename": "hold.png", "content_type": "image/png", "size": len(PNG_BYTES)},
            )
            file_id = r_up.json()["id"]
            object_key = _object_key_from_upload_url(adapter, r_up.json()["url"])
            await adapter.put_bytes(object_key, PNG_BYTES)
            assert (
                await client.post(
                    f"/api/v1/files/{file_id}/confirm",
                    headers=_auth_header("tok-user-a", key="k-lh-conf"),
                )
            ).status_code == 200

            async with db.session_factory() as session:
                frow = await session.get(FileRecord, file_id)
                assert frow is not None
                frow.legal_hold = True
                await session.commit()

            r_del = await client.delete(
                f"/api/v1/files/{file_id}",
                headers=_auth_header("tok-user-a", key="k-lh-del"),
            )
            assert r_del.status_code == 409
            assert r_del.json()["code"] == "LEGAL_HOLD_ACTIVE"
    finally:
        await db.dispose()


@pytest.mark.parametrize("bad_size", [0, -5, -1, True])
async def test_invalid_sizes_and_extra_fields_rejected_422(
    tmp_path: Path, bad_size: Any
) -> None:
    app, db, _adapter, _service, _clock = await _make_env(tmp_path)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_bad = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth_header("tok-user-a", key=f"k-bad-{bad_size}"),
                json={"filename": "a.png", "content_type": "image/png", "size": bad_size},
            )
            assert r_bad.status_code == 422

            r_extra = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth_header("tok-user-a", key=f"k-extra-{bad_size}"),
                json={
                    "filename": "a.png",
                    "content_type": "image/png",
                    "size": 10,
                    "unexpected": "nope",
                },
            )
            assert r_extra.status_code == 422
    finally:
        await db.dispose()


async def test_eicar_quarantined_and_scan_failed_block_download(tmp_path: Path) -> None:
    # 1. EICAR quarantine flow
    app, db, adapter, _service, _clock = await _make_env(tmp_path)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_up = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth_header("tok-user-a", key="k-eicar-up"),
                json={
                    "filename": "note.txt",
                    "content_type": "text/plain",
                    "size": len(EICAR_SIGNATURE),
                },
            )
            assert r_up.status_code == 200
            file_id = r_up.json()["id"]
            object_key = _object_key_from_upload_url(adapter, r_up.json()["url"])
            await adapter.put_bytes(object_key, EICAR_SIGNATURE)

            r_conf = await client.post(
                f"/api/v1/files/{file_id}/confirm",
                headers=_auth_header("tok-user-a", key="k-eicar-conf"),
            )
            assert r_conf.status_code == 423
            assert r_conf.json()["code"] == "FILE_QUARANTINED"
            assert "url" not in r_conf.json()

            r_get = await client.get(
                f"/api/v1/files/{file_id}",
                headers=_auth_header("tok-user-a"),
            )
            assert r_get.status_code == 423

            async with db.session_factory() as session:
                topics = list((await session.scalars(select(OutboxEvent.topic))).all())
            assert "file.quarantined" in topics
    finally:
        await db.dispose()

    # 2. Scanner timeout -> scan_failed blocks confirm & GET with 423 (zero 5xx).
    timeout_dir = tmp_path / "timeout_case"
    timeout_dir.mkdir(parents=True, exist_ok=True)
    app2, db2, adapter2, _s2, _c2 = await _make_env(
        timeout_dir,
        scanner=MockClamAVScanner(simulate_timeout=True),
    )
    try:
        transport2 = httpx.ASGITransport(app=app2)
        async with httpx.AsyncClient(transport=transport2, base_url="http://test") as client:
            r_up = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth_header("tok-user-a", key="k-to-up"),
                json={"filename": "ok.png", "content_type": "image/png", "size": len(PNG_BYTES)},
            )
            file_id = r_up.json()["id"]
            object_key = _object_key_from_upload_url(adapter2, r_up.json()["url"])
            await adapter2.put_bytes(object_key, PNG_BYTES)

            r_conf = await client.post(
                f"/api/v1/files/{file_id}/confirm",
                headers=_auth_header("tok-user-a", key="k-to-conf"),
            )
            assert r_conf.status_code == 423
            assert r_conf.json()["code"] == "FILE_SCAN_FAILED"
            assert "url" not in r_conf.json()

            r_get = await client.get(
                f"/api/v1/files/{file_id}",
                headers=_auth_header("tok-user-a"),
            )
            assert r_get.status_code == 423
    finally:
        await db2.dispose()

    # 3. EICAR split across stream chunks is still detected.
    async def _split_stream() -> AsyncIterator[bytes]:
        mid = len(EICAR_SIGNATURE) // 2
        yield EICAR_SIGNATURE[:mid]
        yield EICAR_SIGNATURE[mid:]

    split_result = await MockClamAVScanner().scan_stream(_split_stream())
    assert split_result.verdict == "quarantined"


async def test_size_mismatch_and_magic_bytes_block_and_release_quota(tmp_path: Path) -> None:
    app, db, adapter, _service, _clock = await _make_env(tmp_path)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Size mismatch -> 422 + object purged + reserved_bytes released.
            r_up = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth_header("tok-user-a", key="k-mm-up"),
                json={"filename": "pic.png", "content_type": "image/png", "size": 100},
            )
            file_id = r_up.json()["id"]
            object_key = _object_key_from_upload_url(adapter, r_up.json()["url"])
            await adapter.put_bytes(object_key, PNG_BYTES)  # len(PNG_BYTES) != 100

            r_conf = await client.post(
                f"/api/v1/files/{file_id}/confirm",
                headers=_auth_header("tok-user-a", key="k-mm-conf"),
            )
            assert r_conf.status_code == 422
            assert r_conf.json()["code"] == "SIZE_MISMATCH"
            assert not (adapter.root_dir / object_key).exists()

            async with db.session_factory() as session:
                quota = await session.get(StorageQuotaRecord, ("user", "user-a"))
                assert quota is not None
                assert quota.reserved_bytes == 0
                assert quota.used_bytes == 0
                assert quota.used_file_count == 0

            # Disguised PE executable uploaded as image/png -> 422 + purged + quota released.
            fake_exe = b"MZ" + b"\x00" * 64
            r_up2 = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth_header("tok-user-a", key="k-exe-up"),
                json={
                    "filename": "innocent.png",
                    "content_type": "image/png",
                    "size": len(fake_exe),
                },
            )
            file_id2 = r_up2.json()["id"]
            object_key2 = _object_key_from_upload_url(adapter, r_up2.json()["url"])
            await adapter.put_bytes(object_key2, fake_exe)

            r_conf2 = await client.post(
                f"/api/v1/files/{file_id2}/confirm",
                headers=_auth_header("tok-user-a", key="k-exe-conf"),
            )
            assert r_conf2.status_code == 422
            assert r_conf2.json()["code"] == "INVALID_FILE_CONTENT"
            assert not (adapter.root_dir / object_key2).exists()

            # Dangerous extensions & HTML/SVG declared MIME rejected immediately.
            for fname, mime in [
                ("evil.exe", "application/octet-stream"),
                ("xss.html", "text/html"),
                ("vec.svg", "image/svg+xml"),
                ("run.sh", "text/plain"),
            ]:
                r_rej = await client.post(
                    "/api/v1/files/upload-url",
                    headers=_auth_header("tok-user-a", key=f"k-rej-{fname}"),
                    json={"filename": fname, "content_type": mime, "size": 10},
                )
                assert r_rej.status_code == 422
    finally:
        await db.dispose()


async def test_sync_av_size_cap_rejects_oversized_confirm_cleanly(tmp_path: Path) -> None:
    cfg = StorageConfig(sync_av_max_bytes=200, max_file_size_bytes=5000)
    app, db, adapter, _service, _clock = await _make_env(tmp_path, config=cfg)
    big_png = b"\x89PNG\r\n\x1a\n" + b"A" * 300
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_up = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth_header("tok-user-a", key="k-big-up"),
                json={"filename": "big.png", "content_type": "image/png", "size": len(big_png)},
            )
            assert r_up.status_code == 200
            file_id = r_up.json()["id"]
            object_key = _object_key_from_upload_url(adapter, r_up.json()["url"])
            await adapter.put_bytes(object_key, big_png)

            r_conf = await client.post(
                f"/api/v1/files/{file_id}/confirm",
                headers=_auth_header("tok-user-a", key="k-big-conf"),
            )
            assert r_conf.status_code == 422
            assert r_conf.json()["code"] == "SYNC_AV_SIZE_LIMIT_EXCEEDED"
            assert "confirm-async" in r_conf.json()["message"]

            r_get = await client.get(
                f"/api/v1/files/{file_id}",
                headers=_auth_header("tok-user-a"),
            )
            assert r_get.status_code == 409
    finally:
        await db.dispose()


async def test_version_quota_sum_reconcile_and_orphan_gc_idempotent(tmp_path: Path) -> None:
    cfg = StorageConfig(
        default_soft_quota_bytes=100,
        default_hard_quota_bytes=150,
        upload_url_ttl_sec=60,
    )
    app, db, adapter, _service, clock = await _make_env(tmp_path, config=cfg)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Confirm v1 (50 bytes)
            payload1 = b"\x89PNG\r\n\x1a\n" + b"1" * 42
            r_up = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth_header("tok-user-a", key="k-q-1"),
                json={"filename": "v.png", "content_type": "image/png", "size": len(payload1)},
            )
            assert r_up.status_code == 200
            file_id = r_up.json()["id"]
            key1 = _object_key_from_upload_url(adapter, r_up.json()["url"])
            await adapter.put_bytes(key1, payload1)
            assert (
                await client.post(
                    f"/api/v1/files/{file_id}/confirm",
                    headers=_auth_header("tok-user-a", key="k-q-1c"),
                )
            ).status_code == 200

            # Add version 2 (60 bytes) + heavy derivative (20 bytes) directly to verify sum.
            async with db.session_factory() as session:
                session.add(
                    FileVersionRecord(
                        file_id=file_id,
                        version_number=2,
                        object_key="default/v2-key",
                        size_bytes=60,
                        scan_state="clean",
                        created_by="user-a",
                        created_at=clock.now(),
                    )
                )
                session.add(
                    FileDerivativeRecord(
                        file_id=file_id,
                        version_number=1,
                        kind="thumb_hd",
                        object_key="default/deriv-1",
                        content_type="image/webp",
                        size_bytes=20,
                        status="ready",
                        is_heavy=True,
                        created_at=clock.now(),
                    )
                )
                await session.commit()

            # Reconcile sums v1(50) + v2(60) + heavy_deriv(20) = 130 bytes (prevents bypass!).
            async with db.session_factory() as session:
                rec = await reconcile_user_quota(
                    session, owner_id="user-a", include_heavy_derivatives=True, now=clock.now()
                )
                await session.commit()
            assert rec.new_used_bytes == 130
            assert rec.new_reserved_bytes == 0
            assert rec.new_file_count == 1

            # MAX_VERSIONS_PER_FILE guard blocks adding a 3rd version when cap=2.
            async with db.session_factory() as session:
                with pytest.raises(ConflictError) as exc_info:
                    await check_version_limit(session, file_id=file_id, max_versions=2)
                assert exc_info.value.code == "MAX_VERSIONS_EXCEEDED"

            # Uploading 30 bytes exceeds hard_limit_bytes=150 (130+30=160) -> 413.
            r_over = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth_header("tok-user-a", key="k-q-over"),
                json={"filename": "over.png", "content_type": "image/png", "size": 30},
            )
            assert r_over.status_code == 413
            assert r_over.json()["code"] == "QUOTA_EXCEEDED"

            # Reserve 20 bytes (130+20=150), upload orphan, advance past TTL, run Orphan GC twice.
            r_orph = await client.post(
                "/api/v1/files/upload-url",
                headers=_auth_header("tok-user-a", key="k-q-orph"),
                json={"filename": "orph.png", "content_type": "image/png", "size": 20},
            )
            assert r_orph.status_code == 200
            orph_key = _object_key_from_upload_url(adapter, r_orph.json()["url"])
            await adapter.put_bytes(orph_key, b"x" * 20)

            clock.advance(120)
            gc1 = await release_expired_pending_uploads(
                db.session_factory, adapter=adapter, clock=clock
            )
            assert gc1.expired == 1
            assert gc1.bytes_released == 20
            assert gc1.objects_deleted == 1

            # Second GC run MUST be a no-op (never double-frees reserved_bytes).
            gc2 = await release_expired_pending_uploads(
                db.session_factory, adapter=adapter, clock=clock
            )
            assert gc2.expired == 0
            assert gc2.bytes_released == 0

            async with db.session_factory() as session:
                quota = await session.get(StorageQuotaRecord, ("user", "user-a"))
                assert quota is not None
                assert quota.reserved_bytes == 0
                assert quota.used_bytes == 130
                assert quota.used_file_count == 1
    finally:
        await db.dispose()


async def test_path_traversal_hmac_tampering_validation_and_s3_sigv4(tmp_path: Path) -> None:
    clock = _FakeClock()
    secret = b"another-storage-hmac-secret-32-b!"
    adapter = LocalFilesystemAdapter(tmp_path / "local", signing_secret=secret, clock=clock)

    # Path traversal blocked across all forms.
    for bad_key in [
        "../outside.txt",
        "/etc/passwd",
        "default/../../outside",
        "default\\evil",
        "default/file\x00.png",
        ".tmp/secret",
        ".multipart/abc/00001.part",
    ]:
        with pytest.raises(PathTraversalError):
            await adapter.stat_object(bad_key)

    # Symlink escape blocked.
    outside = tmp_path / "outside_secret.txt"
    outside.write_bytes(b"secret")
    link_dir = adapter.root_dir / "default"
    link_dir.mkdir(parents=True, exist_ok=True)
    link_path = link_dir / "escape_link"
    try:
        os.symlink(outside, link_path)
    except OSError:
        # Windows without Developer Mode / symlink privilege skips only symlink creation.
        pass
    else:
        with pytest.raises(PathTraversalError):
            await adapter.stat_object("default/escape_link")

    # HMAC token binds all 7 claims; tampering or expiry or mode mismatch fails.
    claims = SignedTokenClaims(
        file_id="f1",
        version_id=1,
        object_key="default/abc123",
        mode="upload",
        disposition="attachment",
        max_bytes=128,
        exp=int((clock.now() + timedelta(seconds=60)).timestamp()),
    )
    tok = build_hmac_token(claims, signing_secret=secret)
    verified = verify_hmac_token(
        tok, signing_secret=secret, expected_mode="upload", now=clock.now()
    )
    assert verified == claims
    with pytest.raises(InvalidUploadTokenError):
        verify_hmac_token(tok, signing_secret=secret, expected_mode="download", now=clock.now())
    with pytest.raises(InvalidUploadTokenError):
        verify_hmac_token(tok + "x", signing_secret=secret, now=clock.now())
    with pytest.raises(InvalidUploadTokenError):
        verify_hmac_token(
            tok,
            signing_secret=secret,
            now=clock.now() + timedelta(seconds=120),
        )

    # X-Accel-Redirect headers include sandbox CSP for inline and RFC 5987 disposition.
    inline_headers = adapter.build_accel_redirect_headers(
        "default/abc123",
        filename='my report "2026".pdf',
        content_type="application/pdf",
        disposition="inline",
    )
    assert inline_headers["X-Accel-Redirect"] == "/_protected_storage/default/abc123"
    assert inline_headers["X-Content-Type-Options"] == "nosniff"
    assert inline_headers["Content-Security-Policy"] == "sandbox"
    assert "filename*=UTF-8''" in inline_headers["Content-Disposition"]

    # Filename sanitization & Magic Bytes detection.
    assert "/" not in sanitize_filename("../../etc/passwd")
    assert "\\" not in sanitize_filename(r"C:\evil\file.png")
    assert "filename*=UTF-8''" in build_content_disposition("گزارش.pdf")
    assert detect_mime_from_magic(b"\x7fELF\x02\x01") == "application/x-executable"
    assert detect_mime_from_magic(b"<!doctype html><html>") == "text/html"
    assert detect_mime_from_magic(b'<svg xmlns="http://www.w3.org/2000/svg">') == "image/svg+xml"

    # S3CompatibleAdapter SigV4 URL locks exact Content-Length & Content-Type.
    s3 = S3CompatibleAdapter(
        endpoint_url="https://s3.example.test",
        bucket="app-files",
        access_key="AKIAEXAMPLE",
        secret_key="SECRETEXAMPLEKEY123456",
        region="eu-central-1",
        clock=clock,
    )
    presigned = await s3.create_presigned_put(
        file_id="f1",
        version_id=1,
        object_key="default/obj1",
        content_type="image/png",
        size_bytes=4096,
        expires_in=300,
    )
    qs = parse_qs(urlsplit(presigned.url).query)
    assert qs["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert qs["X-Amz-SignedHeaders"] == ["content-length;content-type;host"]
    assert presigned.headers["Content-Length"] == "4096"
    assert presigned.headers["Content-Type"] == "image/png"

    # Multipart enforces >= 5 MiB non-final part rule.
    mp = await s3.create_presigned_multipart(
        object_key="default/big", content_type="application/zip"
    )
    with pytest.raises(MultipartConstraintError):
        await s3.complete_multipart(
            object_key="default/big",
            upload_id=mp.upload_id,
            parts=[
                MultipartPart(part_number=1, etag="e1", size_bytes=1024),
                MultipartPart(part_number=2, etag="e2", size_bytes=512),
            ],
        )
    stat = await s3.complete_multipart(
        object_key="default/big",
        upload_id=mp.upload_id,
        parts=[
            MultipartPart(part_number=1, etag="e1", size_bytes=5 * 1024 * 1024),
            MultipartPart(part_number=2, etag="e2", size_bytes=512),
        ],
    )
    assert stat.size_bytes == 5 * 1024 * 1024 + 512
