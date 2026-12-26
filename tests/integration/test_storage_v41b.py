"""Integration, security, concurrency, and manifest tests for T-3.3c storage V4.1b."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi import FastAPI
from sqlalchemy import select

from database.idempotency import IdempotencyService
from database.models import OutboxEvent
from platform_access.policy import Principal, ServicePrincipal
from platform_core.errors import ConflictError, UnauthorizedError, register_exception_handlers
from platform_db.engine import DatabaseConfig, DatabaseManager
from platform_storage import LocalFilesystemAdapter
from platform_storage.adapter import generate_object_key
from platform_storage.validation import MAX_VERSIONS_PER_FILE, MULTIPART_MIN_PART_BYTES
from registry.bootstrap import build_core_registry
from registry.manifest import ModuleManifest
from storage.manifest import (
    STORAGE_EVENTS_PUBLISHED,
    STORAGE_PERMISSIONS,
    get_storage_manifest,
)
from storage.models import (
    FileDerivativeRecord,
    FileRecord,
    FileShareRecord,
    FileVersionRecord,
    StorageQuotaRecord,
)
from storage.repository import (
    OrphanGCResult,
    check_version_limit,
    compute_actual_used_bytes,
    ensure_quota_row,
    reconcile_user_quota,
    release_expired_pending_uploads,
)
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
SIGNING_SECRET = b"test-storage-signing-secret-32-bytes!"
SHARE_SECRET = b"test-share-hmac-secret-32-bytes!!"


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 26, 20, 0, 0, tzinfo=UTC)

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


def _upgrade_sqlite(db_path: Path) -> str:
    async_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    cfg = AlembicConfig(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", async_url)
    command.upgrade(cfg, "0006_storage")
    return async_url


def _auth(token: str, idem: str | None = None, if_match: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if idem is not None:
        headers["Idempotency-Key"] = idem
    if if_match is not None:
        headers["If-Match"] = if_match
    return headers


async def _build_env(
    tmp_path: Path,
    *,
    hard_quota_bytes: int = 50 * 1024 * 1024,
) -> dict[str, Any]:
    db_path = tmp_path / "storage_v41b.db"
    async_url = await asyncio.to_thread(_upgrade_sqlite, db_path)
    clock = _FakeClock()
    db = DatabaseManager(DatabaseConfig(url=async_url))
    adapter = LocalFilesystemAdapter(
        tmp_path / "objects",
        signing_secret=SIGNING_SECRET,
        clock=clock,
    )
    idempotency = IdempotencyService(db.session_factory, clock=clock)
    config = StorageConfig(
        default_soft_quota_bytes=hard_quota_bytes // 2,
        default_hard_quota_bytes=hard_quota_bytes,
    )
    scanner = MockClamAVScanner()
    service_v4 = StorageServiceV4(
        db.session_factory,
        adapter=adapter,
        scanner=scanner,
        idempotency=idempotency,
        config=config,
        clock=clock,
    )
    service_v41a = StorageServiceV41a(
        db.session_factory,
        adapter=adapter,
        scanner=scanner,
        idempotency=idempotency,
        config=config,
        clock=clock,
    )
    service_v41b = StorageServiceV41b(
        db.session_factory,
        adapter=adapter,
        idempotency=idempotency,
        config=config,
        clock=clock,
        share_token_secret=SHARE_SECRET,
    )
    resolver = _StubAccessResolver()
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(build_storage_v41a_router(service_v41a, resolver=resolver))
    app.include_router(build_storage_v41b_router(service_v41b, resolver=resolver))
    app.include_router(build_storage_v4_router(service_v4, resolver=resolver))
    return {
        "app": app,
        "db": db,
        "adapter": adapter,
        "clock": clock,
        "service_v4": service_v4,
        "service_v41a": service_v41a,
        "service_v41b": service_v41b,
        "resolver": resolver,
    }


async def _seed_clean_file(
    env: dict[str, Any],
    *,
    owner_id: str = "user-a",
    filename: str = "doc.png",
    data: bytes = PNG_BYTES,
    legal_hold: bool = False,
    retention_until: datetime | None = None,
    deleted_at: datetime | None = None,
) -> tuple[str, str]:
    db: DatabaseManager = env["db"]
    adapter: LocalFilesystemAdapter = env["adapter"]
    clock: _FakeClock = env["clock"]
    now = clock.now()
    key = generate_object_key("default")
    stat = await adapter.put_bytes(key, data)
    async with db.session_factory() as session:
        quota = await ensure_quota_row(
            session,
            scope_type="user",
            scope_id=owner_id,
            soft_limit_bytes=25 * 1024 * 1024,
            hard_limit_bytes=50 * 1024 * 1024,
            now=now,
        )
        quota.used_bytes = int(quota.used_bytes) + len(data)
        quota.used_file_count = int(quota.used_file_count) + 1
        file_row = FileRecord(
            owner_id=owner_id,
            namespace="default",
            filename=filename,
            extension=".png",
            declared_content_type="image/png",
            detected_content_type="image/png",
            size_bytes=len(data),
            sha256=stat.sha256,
            object_key=key,
            storage_driver="local",
            bucket="local",
            scan_state="clean",
            visibility="private",
            current_version=1,
            legal_hold=legal_hold,
            retention_until=retention_until,
            deleted_at=deleted_at,
            metadata_json={},
            created_at=now,
            updated_at=now,
        )
        session.add(file_row)
        await session.flush()
        session.add(
            FileVersionRecord(
                file_id=file_row.id,
                version_number=1,
                object_key=key,
                size_bytes=len(data),
                sha256=stat.sha256,
                scan_state="clean",
                created_by=owner_id,
                created_at=now,
            )
        )
        await session.commit()
        return file_row.id, key


async def test_multipart_validation_complete_and_size_mismatch(tmp_path: Path) -> None:
    env = await _build_env(tmp_path)
    app: FastAPI = env["app"]
    db: DatabaseManager = env["db"]
    adapter: LocalFilesystemAdapter = env["adapter"]
    part_min = MULTIPART_MIN_PART_BYTES
    part1_data = b"A" * part_min
    part2_data = b"B" * 128
    total_size = len(part1_data) + len(part2_data)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # size_bytes=0 rejected 422
            bad_zero = await client.post(
                "/api/v1/files/multipart/initiate",
                headers=_auth("tok-user-a", "mp-zero"),
                json={
                    "filename": "a.bin",
                    "content_type": "text/plain",
                    "size_bytes": 0,
                    "part_size_bytes": part_min,
                },
            )
            assert bad_zero.status_code == 422

            # < 5 MiB non-final part rejected 422
            bad_part = await client.post(
                "/api/v1/files/multipart/initiate",
                headers=_auth("tok-user-a", "mp-small-part"),
                json={
                    "filename": "a.txt",
                    "content_type": "text/plain",
                    "size_bytes": part_min + 10,
                    "part_size_bytes": 1024,
                },
            )
            assert bad_part.status_code == 422
            assert bad_part.json()["code"] == "INVALID_PART_SIZE"

            # Valid single-part < 5 MiB allowed
            single_ok = await client.post(
                "/api/v1/files/multipart/initiate",
                headers=_auth("tok-user-a", "mp-single"),
                json={
                    "filename": "tiny.txt",
                    "content_type": "text/plain",
                    "size_bytes": 512,
                    "part_size_bytes": 512,
                },
            )
            assert single_ok.status_code == 201
            assert single_ok.json()["total_parts"] == 1
            # Clean up single upload reservation
            del_single = await client.delete(
                f"/api/v1/files/{single_ok.json()['file_id']}/multipart",
                headers=_auth("tok-user-a", "mp-single-del"),
            )
            assert del_single.status_code == 200

            # Initiate 2-part upload and complete with exact byte sum
            init = await client.post(
                "/api/v1/files/multipart/initiate",
                headers=_auth("tok-user-a", "mp-init-1"),
                json={
                    "filename": "big.txt",
                    "content_type": "text/plain",
                    "size_bytes": total_size,
                    "part_size_bytes": part_min,
                },
            )
            assert init.status_code == 201
            data = init.json()
            assert data["total_parts"] == 2
            file_id = data["file_id"]
            upload_id = data["upload_id"]
            p1 = await adapter.write_part(upload_id=upload_id, part_number=1, data=part1_data)
            p2 = await adapter.write_part(upload_id=upload_id, part_number=2, data=part2_data)

            complete = await client.post(
                f"/api/v1/files/{file_id}/multipart/complete",
                headers=_auth("tok-user-a", "mp-comp-1"),
                json={
                    "parts": [
                        {"part_number": 1, "etag": p1.etag},
                        {"part_number": 2, "etag": p2.etag},
                    ]
                },
            )
            assert complete.status_code == 200
            comp_body = complete.json()
            assert comp_body["scan_state"] == "scanning"
            assert comp_body["sha256"] == hashlib.sha256(part1_data + part2_data).hexdigest()

            async with db.session_factory() as session:
                quota = await session.get(StorageQuotaRecord, ("user", "user-a"))
                assert quota is not None
                assert quota.reserved_bytes == 0
                assert quota.used_bytes == total_size
                assert quota.used_file_count == 1
                topics = list(
                    (
                        await session.scalars(
                            select(OutboxEvent.topic).where(OutboxEvent.resource_id == file_id)
                        )
                    ).all()
                )
                assert "file.uploaded" in topics
                assert "storage.scan" in topics

            # Mismatch byte sum releases reserved_bytes once and returns 422
            init_mm = await client.post(
                "/api/v1/files/multipart/initiate",
                headers=_auth("tok-user-a", "mp-init-mm"),
                json={
                    "filename": "mismatch.txt",
                    "content_type": "text/plain",
                    "size_bytes": 1000,
                    "part_size_bytes": 1000,
                },
            )
            assert init_mm.status_code == 201
            mm_id = init_mm.json()["file_id"]
            mm_up = init_mm.json()["upload_id"]
            wrong_p = await adapter.write_part(upload_id=mm_up, part_number=1, data=b"X" * 500)

            comp_mm = await client.post(
                f"/api/v1/files/{mm_id}/multipart/complete",
                headers=_auth("tok-user-a", "mp-comp-mm"),
                json={"parts": [{"part_number": 1, "etag": wrong_p.etag}]},
            )
            assert comp_mm.status_code == 422
            assert comp_mm.json()["code"] == "SIZE_MISMATCH"

            async with db.session_factory() as session:
                quota = await session.get(StorageQuotaRecord, ("user", "user-a"))
                assert quota is not None
                assert quota.reserved_bytes == 0
                assert quota.used_bytes == total_size
                assert quota.used_file_count == 1
    finally:
        await db.dispose()


async def test_multipart_complete_vs_abort_vs_orphan_gc_race(tmp_path: Path) -> None:
    env = await _build_env(tmp_path)
    app: FastAPI = env["app"]
    db: DatabaseManager = env["db"]
    adapter: LocalFilesystemAdapter = env["adapter"]
    clock: _FakeClock = env["clock"]
    payload_bytes = b"Z" * 1024

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            init = await client.post(
                "/api/v1/files/multipart/initiate",
                headers=_auth("tok-user-a", "mp-race-init"),
                json={
                    "filename": "race.txt",
                    "content_type": "text/plain",
                    "size_bytes": len(payload_bytes),
                    "part_size_bytes": len(payload_bytes),
                },
            )
            assert init.status_code == 201
            file_id = init.json()["file_id"]
            upload_id = init.json()["upload_id"]
            part = await adapter.write_part(upload_id=upload_id, part_number=1, data=payload_bytes)

            # Expire upload timestamp so Orphan GC genuinely competes with complete & abort.
            clock.advance(3600)

            results = await asyncio.gather(
                client.post(
                    f"/api/v1/files/{file_id}/multipart/complete",
                    headers=_auth("tok-user-a", "mp-race-complete"),
                    json={"parts": [{"part_number": 1, "etag": part.etag}]},
                ),
                client.delete(
                    f"/api/v1/files/{file_id}/multipart",
                    headers=_auth("tok-user-a", "mp-race-abort-1"),
                ),
                client.delete(
                    f"/api/v1/files/{file_id}/multipart",
                    headers=_auth("tok-user-a", "mp-race-abort-2"),
                ),
                release_expired_pending_uploads(
                    db.session_factory,
                    adapter=adapter,
                    clock=clock,
                ),
                return_exceptions=True,
            )
            # No unhandled unexpected exceptions; every HTTP response must not be 5xx.
            unexpected = [r for r in results if isinstance(r, BaseException)]
            assert not unexpected, f"Unexpected race exceptions: {unexpected!r}"
            http_statuses = [
                r.status_code for r in results if isinstance(r, httpx.Response)
            ]
            assert all(code < 500 for code in http_statuses)

            complete_resp = results[0]
            abort1_resp = results[1]
            abort2_resp = results[2]
            gc_result = results[3]
            assert isinstance(complete_resp, httpx.Response)
            assert isinstance(abort1_resp, httpx.Response)
            assert isinstance(abort2_resp, httpx.Response)
            assert isinstance(gc_result, OrphanGCResult)
            abort_ok_count = sum(
                1 for r in (abort1_resp, abort2_resp) if r.status_code == 200
            )
            assert abort_ok_count <= 1

            async with db.session_factory() as session:
                quota = await session.get(StorageQuotaRecord, ("user", "user-a"))
                file_row = await session.get(FileRecord, file_id)
                assert quota is not None
                assert file_row is not None
                assert quota.reserved_bytes == 0
                assert quota.used_bytes >= 0
                assert quota.used_file_count >= 0
                if complete_resp.status_code == 200:
                    # complete won: reserved_bytes moved to used_bytes once; GC/abort freed 0.
                    assert abort_ok_count == 0
                    assert gc_result.bytes_released == 0
                    assert quota.used_bytes == len(payload_bytes)
                    assert quota.used_file_count == 1
                else:
                    assert complete_resp.status_code == 409
                    assert quota.used_bytes == 0
                    assert quota.used_file_count == 0
                    # Exactly one of {abort1, abort2, Orphan GC} released reserved_bytes.
                    gc_freed = gc_result.bytes_released > 0
                    assert abort_ok_count + int(gc_freed) == 1
                    assert gc_result.bytes_released in (0, len(payload_bytes))

            async with db.session_factory() as session:
                quota_mid = await session.get(StorageQuotaRecord, ("user", "user-a"))
                assert quota_mid is not None
                base_used = int(quota_mid.used_bytes)
                base_count = int(quota_mid.used_file_count)

            # Deterministic abort vs double-abort vs Orphan GC never double-frees reserved_bytes.
            init2 = await client.post(
                "/api/v1/files/multipart/initiate",
                headers=_auth("tok-user-a", "mp-race2-init"),
                json={
                    "filename": "race2.txt",
                    "content_type": "text/plain",
                    "size_bytes": len(payload_bytes),
                    "part_size_bytes": len(payload_bytes),
                },
            )
            assert init2.status_code == 201
            file_id2 = init2.json()["file_id"]
            clock.advance(3600)
            abort_results = await asyncio.gather(
                client.delete(
                    f"/api/v1/files/{file_id2}/multipart",
                    headers=_auth("tok-user-a", "mp-race2-a1"),
                ),
                client.delete(
                    f"/api/v1/files/{file_id2}/multipart",
                    headers=_auth("tok-user-a", "mp-race2-a2"),
                ),
                release_expired_pending_uploads(
                    db.session_factory,
                    adapter=adapter,
                    clock=clock,
                ),
            )
            a1, a2, gc2 = abort_results
            assert isinstance(a1, httpx.Response) and isinstance(a2, httpx.Response)
            assert a1.status_code < 500 and a2.status_code < 500
            a_ok = sum(1 for r in (a1, a2) if r.status_code == 200)
            assert a_ok + int(gc2.bytes_released > 0) == 1
            async with db.session_factory() as session:
                quota2 = await session.get(StorageQuotaRecord, ("user", "user-a"))
                assert quota2 is not None
                assert quota2.reserved_bytes == 0
                assert quota2.used_bytes == base_used
                assert quota2.used_file_count == base_count
    finally:
        await db.dispose()


async def test_versions_list_restore_quota_sum_and_max_versions(tmp_path: Path) -> None:
    env = await _build_env(tmp_path)
    app: FastAPI = env["app"]
    db: DatabaseManager = env["db"]
    clock: _FakeClock = env["clock"]

    try:
        file_id, _k1 = await _seed_clean_file(env, data=PNG_BYTES)
        now = clock.now()
        async with db.session_factory() as session:
            # Add v2 (clean, larger) and v3 (quarantined) and v4 (pending_upload).
            session.add_all(
                [
                    FileVersionRecord(
                        file_id=file_id,
                        version_number=2,
                        object_key=f"default/{file_id}-v2",
                        size_bytes=500,
                        sha256="b" * 64,
                        scan_state="clean",
                        created_by="user-a",
                        created_at=now + timedelta(seconds=1),
                    ),
                    FileVersionRecord(
                        file_id=file_id,
                        version_number=3,
                        object_key=f"default/{file_id}-v3",
                        size_bytes=200,
                        sha256="c" * 64,
                        scan_state="quarantined",
                        created_by="user-a",
                        created_at=now + timedelta(seconds=2),
                    ),
                    FileVersionRecord(
                        file_id=file_id,
                        version_number=4,
                        object_key=f"default/{file_id}-v4",
                        size_bytes=100,
                        scan_state="pending_upload",
                        created_by="user-a",
                        created_at=now + timedelta(seconds=3),
                    ),
                ]
            )
            await session.commit()

            # Version quota sum counts ALL unpurged non-pending versions (prevents bypass).
            used_bytes, file_count, reserved_bytes = await compute_actual_used_bytes(
                session, owner_id="user-a"
            )
            assert used_bytes == len(PNG_BYTES) + 500 + 200
            assert file_count == 1
            assert reserved_bytes == 100

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # Cursor pagination works on versions endpoint.
            page1 = await client.get(
                f"/api/v1/files/{file_id}/versions?limit=2",
                headers=_auth("tok-user-a"),
            )
            assert page1.status_code == 200
            b1 = page1.json()
            assert len(b1["items"]) == 2
            assert b1["has_more"] is True
            page2 = await client.get(
                f"/api/v1/files/{file_id}/versions?limit=2&cursor={b1['next_cursor']}",
                headers=_auth("tok-user-a"),
            )
            assert page2.status_code == 200
            assert len(page2.json()["items"]) == 2
            assert page2.json()["has_more"] is False

            # Missing If-Match -> 428; stale If-Match -> 412.
            r428 = await client.post(
                f"/api/v1/files/{file_id}/versions/2/restore",
                headers=_auth("tok-user-a", "ver-428"),
            )
            assert r428.status_code == 428
            r412 = await client.post(
                f"/api/v1/files/{file_id}/versions/2/restore",
                headers=_auth("tok-user-a", "ver-412", '"999"'),
            )
            assert r412.status_code == 412

            # Non-clean versions blocked: quarantined (423), pending_upload (409).
            r_quar = await client.post(
                f"/api/v1/files/{file_id}/versions/3/restore",
                headers=_auth("tok-user-a", "ver-q", '"1"'),
            )
            assert r_quar.status_code == 423
            r_pend = await client.post(
                f"/api/v1/files/{file_id}/versions/4/restore",
                headers=_auth("tok-user-a", "ver-p", '"1"'),
            )
            assert r_pend.status_code == 409

            # Restoring clean v2 succeeds, updates current_version, emits file.versioned.
            r_ok = await client.post(
                f"/api/v1/files/{file_id}/versions/2/restore",
                headers=_auth("tok-user-a", "ver-ok", '"1"'),
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["current_version"] == 2
            assert r_ok.headers["ETag"] == '"2"'

            # Replay-before-If-Match: stale old ETag still returns cached 200 replay!
            r_replay = await client.post(
                f"/api/v1/files/{file_id}/versions/2/restore",
                headers=_auth("tok-user-a", "ver-ok", '"1"'),
            )
            assert r_replay.status_code == 200
            assert r_replay.json()["current_version"] == 2

        async with db.session_factory() as session:
            topics = list(
                (
                    await session.scalars(
                        select(OutboxEvent.topic).where(OutboxEvent.resource_id == file_id)
                    )
                ).all()
            )
            assert "file.versioned" in topics

            # Enforce MAX_VERSIONS_PER_FILE.
            for ver in range(5, MAX_VERSIONS_PER_FILE + 1):
                session.add(
                    FileVersionRecord(
                        file_id=file_id,
                        version_number=ver,
                        object_key=f"default/{file_id}-v{ver}",
                        size_bytes=10,
                        scan_state="clean",
                        created_by="user-a",
                        created_at=now + timedelta(seconds=ver),
                    )
                )
            await session.commit()
            try:
                await check_version_limit(
                    session, file_id=file_id, max_versions=MAX_VERSIONS_PER_FILE
                )
                raise AssertionError("Expected MAX_VERSIONS_EXCEEDED ConflictError.")
            except ConflictError as exc:
                assert exc.code == "MAX_VERSIONS_EXCEEDED"
    finally:
        await db.dispose()


async def test_trash_restore_and_purge_legal_hold_retention(tmp_path: Path) -> None:
    env = await _build_env(tmp_path)
    app: FastAPI = env["app"]
    db: DatabaseManager = env["db"]
    adapter: LocalFilesystemAdapter = env["adapter"]
    clock: _FakeClock = env["clock"]
    service_v41b: StorageServiceV41b = env["service_v41b"]
    now = clock.now()

    try:
        held_id, _ = await _seed_clean_file(
            env, filename="held.png", legal_hold=True, deleted_at=now
        )
        ret_id, _ = await _seed_clean_file(
            env,
            filename="retained.png",
            retention_until=now + timedelta(days=30),
            deleted_at=now,
        )
        free_id, free_key = await _seed_clean_file(env, filename="free.png", data=PNG_BYTES)

        # Add a second clean version and a heavy ready derivative to free_id.
        v2_key = f"default/{free_id}-v2-obj"
        await adapter.put_bytes(v2_key, b"V2" * 100)
        async with db.session_factory() as session:
            session.add(
                FileVersionRecord(
                    file_id=free_id,
                    version_number=2,
                    object_key=v2_key,
                    size_bytes=200,
                    scan_state="clean",
                    created_by="user-a",
                    created_at=now + timedelta(seconds=1),
                )
            )
            quota = await session.get(StorageQuotaRecord, ("user", "user-a"))
            assert quota is not None
            quota.used_bytes = int(quota.used_bytes) + 200
            await session.commit()

        heavy_deriv = await service_v41b.enqueue_or_build_derivative_stub(
            file_id=free_id,
            version_number=1,
            kind="thumb_md",
            content=b"D" * 150,
            content_type="image/png",
            is_heavy=True,
        )
        assert heavy_deriv.status == "ready"

        # Soft-delete free_id first, restore from trash, then soft-delete again and purge.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            r_held = await client.post(
                f"/api/v1/files/{held_id}/purge",
                headers=_auth("tok-user-a", "purge-held", '"1"'),
            )
            assert r_held.status_code == 409
            assert r_held.json()["code"] == "LEGAL_HOLD_ACTIVE"

            r_ret = await client.post(
                f"/api/v1/files/{ret_id}/purge",
                headers=_auth("tok-user-a", "purge-ret", '"1"'),
            )
            assert r_ret.status_code == 409
            assert r_ret.json()["code"] == "RETENTION_ACTIVE"

            # Non-trashed file cannot be purged yet.
            r_active = await client.post(
                f"/api/v1/files/{free_id}/purge",
                headers=_auth("tok-user-a", "purge-active", '"1"'),
            )
            assert r_active.status_code == 409
            assert r_active.json()["code"] == "FILE_NOT_TRASHED"

            # Soft-delete -> version becomes 2.
            r_del = await client.delete(
                f"/api/v1/files/{free_id}",
                headers=_auth("tok-user-a", "del-free-1"),
            )
            assert r_del.status_code == 200

            # Restore from trash -> version becomes 3.
            r_res = await client.post(
                f"/api/v1/files/{free_id}/restore",
                headers=_auth("tok-user-a", "res-free-1", '"2"'),
            )
            assert r_res.status_code == 200
            assert r_res.json().get("deleted_at") is None
            assert r_res.headers["ETag"] == '"3"'

            # Soft-delete again -> version becomes 4, then purge!
            r_del2 = await client.delete(
                f"/api/v1/files/{free_id}",
                headers=_auth("tok-user-a", "del-free-2"),
            )
            assert r_del2.status_code == 200

            expected_release = len(PNG_BYTES) + 200 + 150
            r_purge = await client.post(
                f"/api/v1/files/{free_id}/purge",
                headers=_auth("tok-user-a", "purge-free-ok", '"4"'),
            )
            assert r_purge.status_code == 200
            assert r_purge.json()["scan_state"] == "purged"
            assert r_purge.json()["released_bytes"] == expected_release
            assert r_purge.json()["purged_versions"] == 2

            # Replay returns cached 200 even after file is purged!
            r_purge_replay = await client.post(
                f"/api/v1/files/{free_id}/purge",
                headers=_auth("tok-user-a", "purge-free-ok", '"4"'),
            )
            assert r_purge_replay.status_code == 200
            assert r_purge_replay.json()["released_bytes"] == expected_release

        # Verify objects deleted from disk & DB quota matches reconcile_user_quota exactly.
        assert not (adapter.root_dir / free_key).exists()
        assert not (adapter.root_dir / v2_key).exists()
        assert not (adapter.root_dir / heavy_deriv.object_key).exists()
        async with db.session_factory() as session:
            reconciled = await reconcile_user_quota(session, owner_id="user-a", now=clock.now())
            assert reconciled.previous_used_bytes == reconciled.new_used_bytes
            assert reconciled.new_used_bytes == len(PNG_BYTES) * 2
    finally:
        await db.dispose()


async def test_shares_hmac_digest_atomic_max_downloads_and_revocation(tmp_path: Path) -> None:
    env = await _build_env(tmp_path)
    app: FastAPI = env["app"]
    db: DatabaseManager = env["db"]
    clock: _FakeClock = env["clock"]

    try:
        file_id, _ = await _seed_clean_file(env, filename="shared.png")
        future_exp = (clock.now() + timedelta(hours=1)).isoformat()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # signed_link requires expires_at
            bad_share = await client.post(
                f"/api/v1/files/{file_id}/shares",
                headers=_auth("tok-user-a", "sh-bad"),
                json={"share_type": "signed_link"},
            )
            assert bad_share.status_code == 422

            # Create signed_link with max_downloads=2
            created = await client.post(
                f"/api/v1/files/{file_id}/shares",
                headers=_auth("tok-user-a", "sh-create-1"),
                json={
                    "share_type": "signed_link",
                    "permission": "download",
                    "expires_at": future_exp,
                    "max_downloads": 2,
                },
            )
            assert created.status_code == 201
            sh_data = created.json()
            share_id = sh_data["id"]
            raw_token = sh_data["token"]
            assert raw_token and len(raw_token) >= 32

            # Cross-user access denied (403)
            cross = await client.get(
                f"/api/v1/files/{file_id}/shares",
                headers=_auth("tok-user-b"),
            )
            assert cross.status_code == 403

            # GET /shares NEVER exposes raw token or token_digest!
            listed = await client.get(
                f"/api/v1/files/{file_id}/shares",
                headers=_auth("tok-user-a"),
            )
            assert listed.status_code == 200
            raw_list_text = listed.text
            assert raw_token not in raw_list_text
            assert "token_digest" not in raw_list_text

            # Verify DB stores HMAC digest only, never plaintext token.
            async with db.session_factory() as session:
                row = await session.get(FileShareRecord, share_id)
                assert row is not None
                assert row.token_digest is not None
                assert len(row.token_digest) == 64
                assert row.token_digest != raw_token

            # Unknown token -> 404
            r_unknown = await client.get("/api/v1/files/shares/nonexistent-token-xyz")
            assert r_unknown.status_code == 404

            # Concurrent max_downloads=2 enforcement across 8 public requests!
            responses = await asyncio.gather(
                *[client.get(f"/api/v1/files/shares/{raw_token}") for _ in range(8)]
            )
            codes = sorted(r.status_code for r in responses)
            assert codes.count(200) == 2
            assert codes.count(403) == 6
            ok_resp = next(r for r in responses if r.status_code == 200)
            assert ok_resp.json()["headers"]["X-Content-Type-Options"] == "nosniff"
            assert "attachment" in ok_resp.json()["headers"]["Content-Disposition"]

            # Create another share to test expiry, non-clean, and revocation.
            created2 = await client.post(
                f"/api/v1/files/{file_id}/shares",
                headers=_auth("tok-user-a", "sh-create-2"),
                json={
                    "share_type": "signed_link",
                    "permission": "read",
                    "expires_at": (clock.now() + timedelta(minutes=10)).isoformat(),
                },
            )
            assert created2.status_code == 201
            share2_id = created2.json()["id"]
            token2 = created2.json()["token"]

            # Non-clean file blocked with 423.
            async with db.session_factory() as session:
                f_row = await session.get(FileRecord, file_id)
                assert f_row is not None
                f_row.scan_state = "quarantined"
                await session.commit()
            r_quar = await client.get(f"/api/v1/files/shares/{token2}")
            assert r_quar.status_code == 423
            async with db.session_factory() as session:
                f_row = await session.get(FileRecord, file_id)
                assert f_row is not None
                f_row.scan_state = "clean"
                await session.commit()

            # Revoked share rejected with 410 and emits file.share.revoked.
            rev = await client.delete(
                f"/api/v1/files/{file_id}/shares/{share2_id}",
                headers=_auth("tok-user-a", "sh-rev-2"),
            )
            assert rev.status_code == 200
            r_rev = await client.get(f"/api/v1/files/shares/{token2}")
            assert r_rev.status_code == 410
            assert r_rev.json()["code"] == "SHARE_REVOKED"

            # Expired share rejected with 410.
            created3 = await client.post(
                f"/api/v1/files/{file_id}/shares",
                headers=_auth("tok-user-a", "sh-create-3"),
                json={
                    "share_type": "signed_link",
                    "expires_at": (clock.now() + timedelta(seconds=30)).isoformat(),
                },
            )
            assert created3.status_code == 201
            token3 = created3.json()["token"]
            clock.advance(60)
            r_exp = await client.get(f"/api/v1/files/shares/{token3}")
            assert r_exp.status_code == 410
            assert r_exp.json()["code"] == "SHARE_EXPIRED"

        async with db.session_factory() as session:
            topics = list(
                (
                    await session.scalars(
                        select(OutboxEvent.topic).where(OutboxEvent.resource_id == file_id)
                    )
                ).all()
            )
            assert "file.share.created" in topics
            assert "file.share.revoked" in topics
    finally:
        await db.dispose()


async def test_preview_derivatives_and_unified_storage_manifest(tmp_path: Path) -> None:
    env = await _build_env(tmp_path)
    app: FastAPI = env["app"]
    db: DatabaseManager = env["db"]
    service_v41b: StorageServiceV41b = env["service_v41b"]

    try:
        file_id, _ = await _seed_clean_file(env, filename="photo.png")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # Missing derivative -> 404.
            r_missing = await client.get(
                f"/api/v1/files/{file_id}/preview?kind=thumb_sm",
                headers=_auth("tok-user-a"),
            )
            assert r_missing.status_code == 404

            # Pending derivative stub -> 409 PREVIEW_NOT_READY.
            pending = await service_v41b.enqueue_or_build_derivative_stub(
                file_id=file_id, kind="thumb_sm", content=None
            )
            assert pending.status == "pending"
            r_pending = await client.get(
                f"/api/v1/files/{file_id}/preview?kind=thumb_sm",
                headers=_auth("tok-user-a"),
            )
            assert r_pending.status_code == 409
            assert r_pending.json()["code"] == "PREVIEW_NOT_READY"

            # Ready derivative returns signed inline URL with sandbox CSP & nosniff.
            ready = await service_v41b.enqueue_or_build_derivative_stub(
                file_id=file_id,
                kind="thumb_sm",
                content=PNG_BYTES,
                content_type="image/png",
            )
            assert ready.status == "ready"
            async with db.session_factory() as session:
                deriv = await session.get(FileDerivativeRecord, ready.id)
                assert deriv is not None and deriv.status == "ready"

            r_ok = await client.get(
                f"/api/v1/files/{file_id}/preview?kind=thumb_sm",
                headers=_auth("tok-user-a"),
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["headers"]["Content-Security-Policy"] == "sandbox"
            assert r_ok.json()["headers"]["X-Content-Type-Options"] == "nosniff"

            # Blocked when file is quarantined.
            async with db.session_factory() as session:
                f_row = await session.get(FileRecord, file_id)
                assert f_row is not None
                f_row.scan_state = "quarantined"
                await session.commit()
            r_quar = await client.get(
                f"/api/v1/files/{file_id}/preview?kind=thumb_sm",
                headers=_auth("tok-user-a"),
            )
            assert r_quar.status_code == 423

        # Unified 13-element ModuleManifest registers cleanly without route collisions.
        identity_stub = ModuleManifest(
            module_id="identity", version="4.0.0", dependencies=("core",)
        )
        storage_manifest = get_storage_manifest(
            env["service_v4"],
            env["service_v41a"],
            env["service_v41b"],
            resolver=env["resolver"],
        )
        assert storage_manifest.module_id == "storage"
        assert storage_manifest.permissions == STORAGE_PERMISSIONS
        assert storage_manifest.events_published == STORAGE_EVENTS_PUBLISHED

        reg = build_core_registry((identity_stub, storage_manifest))
        ordered = reg.resolve_order(("core", "identity", "storage"))
        reg_app = FastAPI()
        reg.mount_routers(reg_app, ordered)

        seen_routes: set[tuple[str, str]] = set()
        routes_in_order: list[tuple[str, str]] = []
        for mount in storage_manifest.routers:
            for route in mount.router.routes:
                path = getattr(route, "path", None)
                methods = getattr(route, "methods", None) or set()
                if path and path.startswith("/api/v1"):
                    for method in sorted(methods):
                        pair = (method, path)
                        assert pair not in seen_routes, f"Duplicate route collision: {pair}"
                        seen_routes.add(pair)
                        routes_in_order.append(pair)

        # OpenAPI schema on mounted app exposes all V4 + V4.1a + V4.1b routes.
        openapi_paths = reg_app.openapi()["paths"]
        assert "/api/v1/files/{id}" in openapi_paths
        assert "/api/v1/files/multipart/initiate" in openapi_paths
        assert "/api/v1/files/shares/{token}" in openapi_paths
        assert "/api/v1/files/quota" in openapi_paths
        assert "/api/v1/files/folders" in openapi_paths

        # router_v41a + router_v41b static routes precede router_v4 /files/{id}.
        v4_id_idx = min(
            routes_in_order.index(("GET", "/api/v1/files/{id}")),
            routes_in_order.index(("DELETE", "/api/v1/files/{id}")),
        )
        assert routes_in_order.index(("POST", "/api/v1/files/multipart/initiate")) < v4_id_idx
        assert routes_in_order.index(("GET", "/api/v1/files/shares/{token}")) < v4_id_idx
        assert routes_in_order.index(("GET", "/api/v1/files/quota")) < v4_id_idx
        assert routes_in_order.index(("GET", "/api/v1/files/folders")) < v4_id_idx

        # Zero routes exposed when storage module is omitted.
        minimal_reg = build_core_registry((identity_stub,))
        minimal_app = FastAPI()
        minimal_reg.mount_routers(minimal_app, minimal_reg.resolve_order(("core", "identity")))
        assert minimal_app.openapi()["paths"] == {}
    finally:
        await db.dispose()
