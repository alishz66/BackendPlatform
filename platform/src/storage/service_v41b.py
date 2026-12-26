"""Additive V4.1b storage service: multipart, versions, purge, shares, and derivatives."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import math
import re
import secrets
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import Select, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.idempotency import IdempotencyService
from events.outbox import OutboxPublisher
from platform_access.policy import Principal, require_owner_or_permission
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_core.errors import AppError, ConflictError, NotFoundError, ValidationAppError
from platform_core.schemas import Ok
from platform_db.pagination import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    apply_keyset_pagination,
    build_cursor_page,
)
from platform_jobs.envelope import STREAM_STORAGE_DERIVATIVES
from platform_storage.adapter import (
    MultipartConstraintError,
    MultipartPart,
    ObjectNotFoundError,
    StorageAdapter,
    StorageError,
    generate_object_key,
    normalize_signing_secret,
)
from platform_storage.local_adapter import LocalFilesystemAdapter
from platform_storage.validation import (
    MULTIPART_MAX_PARTS,
    MULTIPART_MIN_PART_BYTES,
    sanitize_filename,
    validate_declared_mime,
    validate_file_size,
    validate_safe_extension,
)
from storage.models import (
    FileDerivativeRecord,
    FileFolderRecord,
    FileRecord,
    FileShareRecord,
    FileVersionRecord,
    ScanState,
)
from storage.repository import (
    commit_reserved_quota,
    ensure_quota_row,
    lock_file_for_update,
    lock_quota_for_update,
    publish_file_event,
    release_reserved_quota,
    reserve_quota,
    revoke_active_shares,
)
from storage.schemas_v41a import FileMetadata, Visibility
from storage.schemas_v41b import (
    CompletedPartInput,
    DerivativeKind,
    FilePurgeResponse,
    FileVersionPage,
    FileVersionResponse,
    MultipartInitiateResponse,
    MultipartPartUrl,
    PreviewResponse,
    ShareCreateResponse,
    ShareDownloadResponse,
    SharePage,
    SharePermission,
    ShareResponse,
    ShareTypeApi,
)
from storage.service_v4 import StorageConfig

_INT_ETAG_RE = re.compile(r'^"(\d+)"$')
_DERIVATIVE_TOPIC = "storage.derivatives"
_MAX_SHARE_TOKEN_LEN = 256


def _parse_int_etag(if_match: str | None) -> int:
    if if_match is None or not if_match.strip():
        raise AppError(
            "If-Match header is required.",
            status_code=428,
            code="PRECONDITION_REQUIRED",
        )
    match = _INT_ETAG_RE.fullmatch(if_match.strip())
    if match is None:
        raise AppError(
            "If-Match must be a strong quoted integer ETag.",
            status_code=412,
            code="PRECONDITION_FAILED",
        )
    return int(match.group(1))


def _api_to_db_share_type(share_type: ShareTypeApi) -> str:
    return "link" if share_type == "signed_link" else "principal"


def _db_to_api_share_type(share_type: str) -> ShareTypeApi:
    return "signed_link" if share_type == "link" else "principal"


def _compute_share_digest(raw_token: str, *, secret: bytes) -> str:
    return hmac.new(secret, raw_token.encode("utf-8"), hashlib.sha256).hexdigest()


def _to_file_metadata(row: FileRecord) -> FileMetadata:
    return FileMetadata(
        id=row.id,
        folder_id=row.folder_id,
        owner_id=row.owner_id,
        namespace=row.namespace,
        filename=row.filename,
        extension=row.extension,
        content_type=row.detected_content_type or row.declared_content_type,
        declared_content_type=row.declared_content_type,
        detected_content_type=row.detected_content_type,
        size_bytes=int(row.size_bytes),
        sha256=row.sha256,
        scan_state=cast(ScanState, row.scan_state),
        visibility=cast(Visibility, row.visibility),
        current_version=int(row.current_version),
        retention_until=row.retention_until,
        legal_hold=bool(row.legal_hold),
        metadata_json=dict(row.metadata_json or {}),
        version=int(row.version),
        deleted_at=row.deleted_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_version_response(row: FileVersionRecord) -> FileVersionResponse:
    return FileVersionResponse(
        id=row.id,
        file_id=row.file_id,
        version_number=int(row.version_number),
        size_bytes=int(row.size_bytes),
        sha256=row.sha256,
        scan_state=cast(ScanState, row.scan_state),
        purged_at=row.purged_at,
        created_by=row.created_by,
        created_at=row.created_at,
    )


def _to_share_response(row: FileShareRecord) -> ShareResponse:
    return ShareResponse(
        id=row.id,
        file_id=row.file_id,
        created_by=row.created_by,
        share_type=_db_to_api_share_type(row.share_type),
        target_principal_id=row.target_principal_id,
        permission=cast(SharePermission, row.permission),
        expires_at=row.expires_at,
        max_downloads=int(row.max_downloads) if row.max_downloads is not None else None,
        download_count=int(row.download_count),
        revoked_at=row.revoked_at,
        created_at=row.created_at,
    )


async def _release_used_quota(
    session: AsyncSession,
    *,
    scope_type: str,
    scope_id: str,
    used_bytes: int,
    release_file_count: int = 0,
    now: datetime,
) -> int:
    """Deduct ``used_bytes`` (clamped >= 0 under lock) and optional file count."""
    quota = await lock_quota_for_update(session, scope_type, scope_id)
    if quota is None:
        return 0
    deduct_bytes = min(int(quota.used_bytes), max(0, used_bytes))
    deduct_files = min(int(quota.used_file_count), max(0, release_file_count))
    quota.used_bytes = int(quota.used_bytes) - deduct_bytes
    quota.used_file_count = int(quota.used_file_count) - deduct_files
    quota.updated_at = ensure_utc(now)
    await session.flush()
    return deduct_bytes


@dataclass(frozen=True, slots=True)
class _MultipartSnapshot:
    file_id: str
    owner_id: str
    object_key: str
    upload_id: str
    filename: str
    declared_content_type: str
    expected_size: int
    current_version: int


class _CanonicalLockRegistry:
    """In-process asyncio locks serializing SQLite writes in canonical order."""

    def __init__(self) -> None:
        self._file_locks: dict[str, asyncio.Lock] = {}
        self._quota_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._share_locks: dict[str, asyncio.Lock] = {}

    def file_lock(self, file_id: str) -> asyncio.Lock:
        lock = self._file_locks.get(file_id)
        if lock is None:
            lock = asyncio.Lock()
            self._file_locks[file_id] = lock
        return lock

    def quota_lock(self, scope_type: str, scope_id: str) -> asyncio.Lock:
        key = (scope_type, scope_id)
        lock = self._quota_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._quota_locks[key] = lock
        return lock

    def share_lock(self, share_id: str) -> asyncio.Lock:
        lock = self._share_locks.get(share_id)
        if lock is None:
            lock = asyncio.Lock()
            self._share_locks[share_id] = lock
        return lock


class StorageServiceV41b:
    """Control-plane service for V4.1b multipart, versions, purge, shares, and preview."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        adapter: StorageAdapter,
        idempotency: IdempotencyService,
        outbox: OutboxPublisher | None = None,
        config: StorageConfig | None = None,
        clock: Clock | None = None,
        share_token_secret: bytes | str | None = None,
        public_share_base_url: str = "/api/v1/files/shares",
        min_part_bytes: int = MULTIPART_MIN_PART_BYTES,
    ) -> None:
        self._session_factory = session_factory
        self._adapter = adapter
        self._idempotency = idempotency
        self._clock: Clock = clock or SystemClock()
        self._outbox = outbox or OutboxPublisher(clock=self._clock)
        self._config = config or StorageConfig()
        if share_token_secret is None:
            raise ValueError(
                "share_token_secret is required and must be at least 16 bytes."
            )
        self._share_secret = normalize_signing_secret(share_token_secret)
        self._public_share_base_url = public_share_base_url.rstrip("/")
        self._min_part_bytes = min_part_bytes
        self._locks = _CanonicalLockRegistry()

    @contextlib.asynccontextmanager
    async def _lock_file_then_quota(
        self,
        file_id: str,
        scope_type: str,
        scope_id: str,
    ) -> AsyncGenerator[None]:
        """Acquire canonical lock order ``files`` -> ``storage_quotas``."""
        async with (
            self._locks.file_lock(file_id),
            self._locks.quota_lock(scope_type, scope_id),
        ):
            yield

    # ------------------------------------------------------------------
    # 1. Multipart Uploads (canonical lock order: files -> storage_quotas)
    # ------------------------------------------------------------------

    async def initiate_multipart(
        self,
        principal: Principal,
        *,
        filename: str,
        content_type: str,
        size_bytes: int,
        part_size_bytes: int,
        folder_id: str | None = None,
        idempotency_key: str,
    ) -> MultipartInitiateResponse:
        """Validate part constraints, reserve quota atomically, and return signed part URLs."""
        payload = {
            "filename": filename,
            "content_type": content_type,
            "size_bytes": size_bytes,
            "part_size_bytes": part_size_bytes,
            "folder_id": folder_id,
        }

        async def _run() -> tuple[int, dict[str, Any]]:
            try:
                validated_size = validate_file_size(
                    size_bytes, max_bytes=self._config.max_file_size_bytes
                )
                safe_filename = sanitize_filename(filename)
                extension = validate_safe_extension(safe_filename)
                normalized_ct = validate_declared_mime(
                    content_type,
                    filename=safe_filename,
                    allowlist=self._config.allowed_mime_types,
                )
            except ValueError as exc:
                raise ValidationAppError(str(exc), code="VALIDATION_ERROR") from exc

            if isinstance(part_size_bytes, bool) or part_size_bytes < 1:
                raise ValidationAppError(
                    "part_size_bytes must be >= 1.",
                    code="INVALID_PART_SIZE",
                )
            total_parts = math.ceil(validated_size / part_size_bytes)
            if total_parts > MULTIPART_MAX_PARTS:
                raise ValidationAppError(
                    f"Multipart upload exceeds maximum {MULTIPART_MAX_PARTS} parts.",
                    code="TOO_MANY_PARTS",
                )
            if total_parts > 1 and part_size_bytes < self._min_part_bytes:
                raise ValidationAppError(
                    f"Non-final part_size_bytes must be >= {self._min_part_bytes} bytes.",
                    code="INVALID_PART_SIZE",
                )

            now = ensure_utc(self._clock.now())
            expires_at = now + timedelta(seconds=self._config.upload_url_ttl_sec)
            object_key = generate_object_key(self._config.namespace)

            # Validate optional target folder before reserving quota.
            if folder_id is not None:
                async with self._session_factory() as session:
                    folder = await session.get(FileFolderRecord, folder_id)
                    if folder is None or folder.deleted_at is not None:
                        raise NotFoundError("Target folder not found.", code="NOT_FOUND")
                    require_owner_or_permission(principal, folder.owner_id)

            # Reserve quota + create pending_upload file row (short TX).
            async with self._session_factory() as session:
                await ensure_quota_row(
                    session,
                    scope_type="user",
                    scope_id=principal.user_id,
                    soft_limit_bytes=self._config.default_soft_quota_bytes,
                    hard_limit_bytes=self._config.default_hard_quota_bytes,
                    max_file_count=self._config.default_max_file_count,
                    now=now,
                )
                await reserve_quota(
                    session,
                    scope_type="user",
                    scope_id=principal.user_id,
                    size_bytes=validated_size,
                    reserve_file_count=1,
                    now=now,
                )
                file_row = FileRecord(
                    owner_id=principal.user_id,
                    folder_id=folder_id,
                    namespace=self._config.namespace,
                    filename=safe_filename,
                    extension=extension,
                    declared_content_type=normalized_ct,
                    size_bytes=validated_size,
                    object_key=object_key,
                    storage_driver=self._config.storage_driver,
                    bucket=self._config.bucket,
                    scan_state="pending_upload",
                    visibility="private",
                    current_version=1,
                    upload_expires_at=expires_at,
                    legal_hold=False,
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
                        object_key=object_key,
                        size_bytes=validated_size,
                        scan_state="pending_upload",
                        created_by=principal.user_id,
                        created_at=now,
                    )
                )
                await session.commit()
                file_id = file_row.id

            # Storage I/O strictly outside open DB transactions (SC-03).
            try:
                mp_init = await self._adapter.create_presigned_multipart(
                    object_key=object_key,
                    content_type=normalized_ct,
                )
                part_urls: list[MultipartPartUrl] = []
                remaining = validated_size
                for part_number in range(1, total_parts + 1):
                    chunk_len = min(part_size_bytes, remaining)
                    remaining -= chunk_len
                    presigned = await self._adapter.create_part_upload_url(
                        file_id=file_id,
                        version_id=1,
                        object_key=object_key,
                        upload_id=mp_init.upload_id,
                        part_number=part_number,
                        size_bytes=chunk_len,
                        expires_in=self._config.upload_url_ttl_sec,
                    )
                    part_urls.append(
                        MultipartPartUrl(
                            part_number=part_number,
                            size_bytes=chunk_len,
                            url=presigned.url,
                            expires_at=presigned.expires_at,
                            headers=dict(presigned.headers),
                        )
                    )
            except BaseException:
                await self._abort_and_release_multipart(
                    _MultipartSnapshot(
                        file_id=file_id,
                        owner_id=principal.user_id,
                        object_key=object_key,
                        upload_id="",
                        filename=safe_filename,
                        declared_content_type=normalized_ct,
                        expected_size=validated_size,
                        current_version=1,
                    ),
                    reason="multipart_init_failed",
                )
                raise

            async with (
                self._lock_file_then_quota(file_id, "user", principal.user_id),
                self._session_factory() as session,
            ):
                file_row_upd = await lock_file_for_update(session, file_id)
                if file_row_upd is not None and file_row_upd.scan_state == "pending_upload":
                    file_row_upd.multipart_upload_id = mp_init.upload_id
                    file_row_upd.updated_at = ensure_utc(self._clock.now())
                    await session.commit()

            response = MultipartInitiateResponse(
                file_id=file_id,
                upload_id=mp_init.upload_id,
                part_size_bytes=part_size_bytes,
                total_parts=total_parts,
                parts=part_urls,
                expires_at=expires_at,
            )
            return 201, response.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_files_multipart_initiate",
            key=idempotency_key,
            payload=payload,
            handler=_run,
        )
        return MultipartInitiateResponse.model_validate(body)

    async def _abort_and_release_multipart(
        self,
        snapshot: _MultipartSnapshot,
        *,
        reason: str,
    ) -> bool:
        """Transition pending_upload -> expired and release reserved_bytes EXACTLY ONCE."""
        now = ensure_utc(self._clock.now())
        transitioned = False
        async with (
            self._lock_file_then_quota(snapshot.file_id, "user", snapshot.owner_id),
            self._session_factory() as session,
        ):
            file_row = await lock_file_for_update(session, snapshot.file_id)
            if file_row is None or file_row.scan_state != "pending_upload":
                await session.rollback()
                return False
            await lock_quota_for_update(session, "user", snapshot.owner_id)
            next_version = int(file_row.version) + 1
            result = await session.execute(
                update(FileRecord)
                .where(
                    FileRecord.id == snapshot.file_id,
                    FileRecord.scan_state == "pending_upload",
                )
                .values(
                    scan_state="expired",
                    upload_expires_at=None,
                    multipart_upload_id=None,
                    version=next_version,
                    updated_at=now,
                )
            )
            if int(getattr(result, "rowcount", 0) or 0) != 1:
                await session.rollback()
                return False
            transitioned = True
            await session.execute(
                update(FileVersionRecord)
                .where(
                    FileVersionRecord.file_id == snapshot.file_id,
                    FileVersionRecord.version_number == snapshot.current_version,
                    FileVersionRecord.scan_state == "pending_upload",
                )
                .values(scan_state="expired", purged_at=now)
            )
            await release_reserved_quota(
                session,
                scope_type="user",
                scope_id=snapshot.owner_id,
                reserved_bytes=snapshot.expected_size,
                release_file_count=1,
                now=now,
            )
            await publish_file_event(
                self._outbox,
                session,
                topic="file.purged",
                file_id=snapshot.file_id,
                data={
                    "file_id": snapshot.file_id,
                    "owner_id": snapshot.owner_id,
                    "reason": reason,
                    "version_number": snapshot.current_version,
                },
                version=next_version,
                occurred_at=now,
            )
            await session.commit()

        if snapshot.upload_id:
            with contextlib.suppress(StorageError):
                await self._adapter.abort_multipart(
                    object_key=snapshot.object_key,
                    upload_id=snapshot.upload_id,
                )
        return transitioned

    async def _expire_claimed_multipart(
        self,
        snapshot: _MultipartSnapshot,
        *,
        reason: str,
    ) -> None:
        """Roll back a claimed scanning multipart upload whose adapter assembly failed."""
        now = ensure_utc(self._clock.now())
        async with (
            self._lock_file_then_quota(snapshot.file_id, "user", snapshot.owner_id),
            self._session_factory() as session,
        ):
            file_row = await lock_file_for_update(session, snapshot.file_id)
            if file_row is None or file_row.scan_state != "scanning":
                await session.rollback()
                return
            next_version = int(file_row.version) + 1
            result = await session.execute(
                update(FileRecord)
                .where(
                    FileRecord.id == snapshot.file_id,
                    FileRecord.scan_state == "scanning",
                )
                .values(
                    scan_state="expired",
                    multipart_upload_id=None,
                    version=next_version,
                    updated_at=now,
                )
            )
            if int(getattr(result, "rowcount", 0) or 0) != 1:
                await session.rollback()
                return
            await session.execute(
                update(FileVersionRecord)
                .where(
                    FileVersionRecord.file_id == snapshot.file_id,
                    FileVersionRecord.version_number == snapshot.current_version,
                )
                .values(scan_state="expired", purged_at=now)
            )
            await _release_used_quota(
                session,
                scope_type="user",
                scope_id=snapshot.owner_id,
                used_bytes=snapshot.expected_size,
                release_file_count=1,
                now=now,
            )
            await publish_file_event(
                self._outbox,
                session,
                topic="file.purged",
                file_id=snapshot.file_id,
                data={
                    "file_id": snapshot.file_id,
                    "owner_id": snapshot.owner_id,
                    "reason": reason,
                    "version_number": snapshot.current_version,
                },
                version=next_version,
                occurred_at=now,
            )
            await session.commit()
        with contextlib.suppress(StorageError):
            await self._adapter.abort_multipart(
                object_key=snapshot.object_key,
                upload_id=snapshot.upload_id,
            )

    async def complete_multipart(
        self,
        principal: Principal,
        *,
        file_id: str,
        parts: Sequence[CompletedPartInput],
        idempotency_key: str,
    ) -> FileMetadata:
        """Verify server-side parts byte sum == size_bytes, claim atomically, and assemble."""
        payload = {
            "file_id": file_id,
            "parts": [{"part_number": p.part_number, "etag": p.etag} for p in parts],
        }

        async def _run() -> tuple[int, dict[str, Any]]:
            # Phase 1: Short DB read validating ownership & state (no I/O inside TX).
            async with self._session_factory() as session:
                record = await session.get(FileRecord, file_id)
                if record is None or record.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, record.owner_id)
                if record.deleted_at is not None:
                    raise ConflictError("File has been deleted.", code="FILE_DELETED")
                if record.scan_state == "expired":
                    raise ConflictError("Multipart upload has expired.", code="UPLOAD_EXPIRED")
                if record.scan_state != "pending_upload" or not record.multipart_upload_id:
                    raise ConflictError(
                        f"File has no active multipart upload (state: {record.scan_state}).",
                        code="INVALID_FILE_STATE",
                    )
                snapshot = _MultipartSnapshot(
                    file_id=record.id,
                    owner_id=record.owner_id,
                    object_key=record.object_key,
                    upload_id=record.multipart_upload_id,
                    filename=record.filename,
                    declared_content_type=record.declared_content_type,
                    expected_size=int(record.size_bytes),
                    current_version=int(record.current_version),
                )

            # Phase 2: Verify client part list against server-side list_parts outside DB TX.
            seen_numbers: set[int] = set()
            for part in parts:
                if part.part_number in seen_numbers:
                    raise ValidationAppError(
                        f"Duplicate part_number {part.part_number}.",
                        code="DUPLICATE_PART",
                    )
                seen_numbers.add(part.part_number)

            server_parts = await self._adapter.list_parts(
                object_key=snapshot.object_key,
                upload_id=snapshot.upload_id,
            )
            server_by_num = {sp.part_number: sp for sp in server_parts}
            matched_parts: list[MultipartPart] = []
            for req_part in sorted(parts, key=lambda p: p.part_number):
                srv = server_by_num.get(req_part.part_number)
                if srv is None:
                    await self._abort_and_release_multipart(
                        snapshot, reason="multipart_missing_part"
                    )
                    raise ValidationAppError(
                        f"Part {req_part.part_number} was not uploaded.",
                        code="SIZE_MISMATCH",
                    )
                if srv.etag.strip('"') != req_part.etag.strip('"'):
                    await self._abort_and_release_multipart(
                        snapshot, reason="multipart_etag_mismatch"
                    )
                    raise ValidationAppError(
                        f"ETag mismatch for part {req_part.part_number}.",
                        code="ETAG_MISMATCH",
                    )
                matched_parts.append(srv)

            for idx, matched in enumerate(matched_parts):
                is_last = idx == len(matched_parts) - 1
                if not is_last and matched.size_bytes < self._min_part_bytes:
                    await self._abort_and_release_multipart(
                        snapshot, reason="multipart_invalid_part_size"
                    )
                    raise ValidationAppError(
                        f"Non-final part {matched.part_number} is below minimum "
                        f"{self._min_part_bytes} bytes.",
                        code="INVALID_PART_SIZE",
                    )

            total_server_bytes = sum(p.size_bytes for p in matched_parts)
            if total_server_bytes != snapshot.expected_size:
                await self._abort_and_release_multipart(
                    snapshot, reason="multipart_size_mismatch"
                )
                raise ValidationAppError(
                    f"Uploaded multipart byte sum ({total_server_bytes}) does not match "
                    f"declared size_bytes ({snapshot.expected_size}).",
                    code="SIZE_MISMATCH",
                )

            # Phase 3: Atomically claim pending_upload -> scanning under files -> storage_quotas.
            now = ensure_utc(self._clock.now())
            async with (
                self._lock_file_then_quota(snapshot.file_id, "user", snapshot.owner_id),
                self._session_factory() as session,
            ):
                file_row = await lock_file_for_update(session, snapshot.file_id)
                if file_row is None or file_row.scan_state != "pending_upload":
                    await session.rollback()
                    raise ConflictError(
                        "Multipart upload state changed concurrently.",
                        code="CONCURRENT_STATE_CHANGE",
                    )
                await lock_quota_for_update(session, "user", snapshot.owner_id)
                next_version = int(file_row.version) + 1
                upd = await session.execute(
                    update(FileRecord)
                    .where(
                        FileRecord.id == snapshot.file_id,
                        FileRecord.scan_state == "pending_upload",
                    )
                    .values(
                        scan_state="scanning",
                        upload_expires_at=None,
                        multipart_upload_id=None,
                        version=next_version,
                        updated_at=now,
                    )
                )
                if int(getattr(upd, "rowcount", 0) or 0) != 1:
                    await session.rollback()
                    raise ConflictError(
                        "Multipart upload state changed concurrently.",
                        code="CONCURRENT_STATE_CHANGE",
                    )
                committed_quota = await commit_reserved_quota(
                    session,
                    scope_type="user",
                    scope_id=snapshot.owner_id,
                    reserved_bytes=snapshot.expected_size,
                    actual_bytes=total_server_bytes,
                    now=now,
                )
                if not committed_quota:
                    await session.rollback()
                    raise ConflictError(
                        "Multipart upload quota reservation is no longer available.",
                        code="CONCURRENT_STATE_CHANGE",
                    )
                await session.execute(
                    update(FileVersionRecord)
                    .where(
                        FileVersionRecord.file_id == snapshot.file_id,
                        FileVersionRecord.version_number == snapshot.current_version,
                    )
                    .values(scan_state="scanning")
                )
                await publish_file_event(
                    self._outbox,
                    session,
                    topic="file.uploaded",
                    file_id=snapshot.file_id,
                    data={
                        "file_id": snapshot.file_id,
                        "owner_id": snapshot.owner_id,
                        "size_bytes": total_server_bytes,
                        "version_number": snapshot.current_version,
                        "mode": "multipart",
                    },
                    version=next_version,
                    occurred_at=now,
                )
                await self._outbox.publish(
                    session,
                    topic="storage.scan",
                    aggregate="file",
                    resource_id=snapshot.file_id,
                    data={
                        "file_id": snapshot.file_id,
                        "owner_id": snapshot.owner_id,
                        "version_number": snapshot.current_version,
                        "object_key": snapshot.object_key,
                        "filename": snapshot.filename,
                        "declared_content_type": snapshot.declared_content_type,
                        "expected_size": total_server_bytes,
                    },
                    version=next_version,
                    occurred_at=now,
                )
                await session.commit()

            # Phase 4: Assemble multipart parts strictly outside open DB transactions (SC-03).
            try:
                stat = await self._adapter.complete_multipart(
                    object_key=snapshot.object_key,
                    upload_id=snapshot.upload_id,
                    parts=matched_parts,
                )
            except (ObjectNotFoundError, MultipartConstraintError) as exc:
                await self._expire_claimed_multipart(
                    snapshot, reason="multipart_assembly_failed"
                )
                raise ConflictError(str(exc), code="MULTIPART_COMPLETE_FAILED") from exc
            except StorageError as exc:
                await self._expire_claimed_multipart(
                    snapshot, reason="multipart_storage_error"
                )
                raise AppError(
                    "Storage failed to assemble multipart upload.",
                    status_code=503,
                    code="STORAGE_UNAVAILABLE",
                ) from exc

            if stat.size_bytes != snapshot.expected_size:
                await self._expire_claimed_multipart(
                    snapshot, reason="multipart_assembled_size_mismatch"
                )
                with contextlib.suppress(StorageError):
                    await self._adapter.delete_object(snapshot.object_key)
                raise ValidationAppError(
                    "Assembled object size does not match declared size_bytes.",
                    code="SIZE_MISMATCH",
                )

            async with self._session_factory() as session:
                file_row_done = await lock_file_for_update(session, snapshot.file_id)
                if file_row_done is None:
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                if stat.sha256:
                    file_row_done.sha256 = stat.sha256
                    await session.execute(
                        update(FileVersionRecord)
                        .where(
                            FileVersionRecord.file_id == snapshot.file_id,
                            FileVersionRecord.version_number == snapshot.current_version,
                        )
                        .values(sha256=stat.sha256)
                    )
                file_row_done.updated_at = ensure_utc(self._clock.now())
                await session.commit()
                meta = _to_file_metadata(file_row_done)
            return 200, meta.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_files_id_multipart_complete",
            key=idempotency_key,
            payload=payload,
            handler=_run,
        )
        return FileMetadata.model_validate(body)

    async def abort_multipart(
        self,
        principal: Principal,
        *,
        file_id: str,
        idempotency_key: str,
    ) -> Ok:
        """Cancel unfinished multipart upload under files -> storage_quotas, releasing once."""

        async def _run() -> tuple[int, dict[str, Any]]:
            async with self._session_factory() as session:
                record = await session.get(FileRecord, file_id)
                if record is None or record.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, record.owner_id)
                owner_id = record.owner_id
                expected_size = int(record.size_bytes)
                current_version = int(record.current_version)
                object_key = record.object_key
                upload_id = record.multipart_upload_id or ""

            now = ensure_utc(self._clock.now())
            async with (
                self._lock_file_then_quota(file_id, "user", owner_id),
                self._session_factory() as session,
            ):
                file_row = await lock_file_for_update(session, file_id)
                if file_row is None or file_row.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, file_row.owner_id)
                if file_row.scan_state == "expired":
                    await session.rollback()
                    raise ConflictError(
                        "Multipart upload has already expired or been aborted.",
                        code="UPLOAD_EXPIRED",
                    )
                if file_row.scan_state != "pending_upload":
                    current_state = file_row.scan_state
                    await session.rollback()
                    raise ConflictError(
                        f"File cannot be aborted in state '{current_state}'.",
                        code="INVALID_FILE_STATE",
                    )
                await lock_quota_for_update(session, "user", file_row.owner_id)
                upload_id = file_row.multipart_upload_id or upload_id
                next_version = int(file_row.version) + 1
                upd = await session.execute(
                    update(FileRecord)
                    .where(
                        FileRecord.id == file_id,
                        FileRecord.scan_state == "pending_upload",
                    )
                    .values(
                        scan_state="expired",
                        upload_expires_at=None,
                        multipart_upload_id=None,
                        version=next_version,
                        updated_at=now,
                    )
                )
                if int(getattr(upd, "rowcount", 0) or 0) != 1:
                    await session.rollback()
                    raise ConflictError(
                        "Multipart upload state changed concurrently.",
                        code="CONCURRENT_STATE_CHANGE",
                    )
                await session.execute(
                    update(FileVersionRecord)
                    .where(
                        FileVersionRecord.file_id == file_id,
                        FileVersionRecord.version_number == current_version,
                        FileVersionRecord.scan_state == "pending_upload",
                    )
                    .values(scan_state="expired", purged_at=now)
                )
                await release_reserved_quota(
                    session,
                    scope_type="user",
                    scope_id=file_row.owner_id,
                    reserved_bytes=expected_size,
                    release_file_count=1,
                    now=now,
                )
                await publish_file_event(
                    self._outbox,
                    session,
                    topic="file.purged",
                    file_id=file_id,
                    data={
                        "file_id": file_id,
                        "owner_id": file_row.owner_id,
                        "reason": "multipart_aborted",
                        "version_number": current_version,
                    },
                    version=next_version,
                    occurred_at=now,
                )
                await session.commit()

            # Abort in storage adapter strictly outside open DB transactions.
            if upload_id:
                with contextlib.suppress(StorageError):
                    await self._adapter.abort_multipart(
                        object_key=object_key,
                        upload_id=upload_id,
                    )
            return 200, Ok(ok=True).model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="delete_files_id_multipart",
            key=idempotency_key,
            payload={"file_id": file_id},
            handler=_run,
        )
        return Ok.model_validate(body)

    # ------------------------------------------------------------------
    # 2. Versions & Trash / Purge
    # ------------------------------------------------------------------

    async def list_versions(
        self,
        principal: Principal,
        *,
        file_id: str,
        cursor: str | None = None,
        limit: int | None = DEFAULT_PAGE_LIMIT,
    ) -> FileVersionPage:
        """Return cursor-paginated immutable versions for an owned file."""
        async with self._session_factory() as session:
            file_row = await session.get(FileRecord, file_id)
            if file_row is None or file_row.scan_state == "purged":
                raise NotFoundError("File not found.", code="NOT_FOUND")
            require_owner_or_permission(principal, file_row.owner_id)

            stmt: Select[Any] = select(FileVersionRecord).where(
                FileVersionRecord.file_id == file_id
            )
            paginated_stmt, eff_limit = apply_keyset_pagination(
                stmt,
                created_at_col=FileVersionRecord.created_at,
                id_col=FileVersionRecord.id,
                cursor=cursor,
                limit=limit,
                default_limit=DEFAULT_PAGE_LIMIT,
                max_limit=MAX_PAGE_LIMIT,
                descending=True,
            )
            rows = list((await session.scalars(paginated_stmt)).all())

        items, next_cursor, has_more = build_cursor_page(
            rows, limit=eff_limit, key_getter=lambda r: (r.created_at, r.id)
        )
        return FileVersionPage(
            items=[_to_version_response(r) for r in items],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def restore_version(
        self,
        principal: Principal,
        *,
        file_id: str,
        version_number: int,
        if_match: str | None,
        idempotency_key: str,
    ) -> tuple[FileMetadata, str]:
        """Restore a prior clean version (replay-before-If-Match, emits file.versioned)."""
        expected_holder: list[int] = []

        async def _check_version() -> None:
            expected = _parse_int_etag(if_match)
            async with self._session_factory() as session:
                row = await session.get(FileRecord, file_id)
                if row is None or row.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, row.owner_id)
                if row.deleted_at is not None:
                    raise ConflictError("File has been deleted.", code="FILE_DELETED")
                if int(row.version) != expected:
                    raise AppError(
                        f"Stale ETag for file '{file_id}'.",
                        status_code=412,
                        code="PRECONDITION_FAILED",
                    )
            expected_holder.append(expected)

        async def _run() -> tuple[int, dict[str, Any]]:
            expected = expected_holder[0]
            now = ensure_utc(self._clock.now())
            async with (
                self._locks.file_lock(file_id),
                self._session_factory() as session,
            ):
                file_row = await lock_file_for_update(session, file_id)
                if file_row is None or file_row.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, file_row.owner_id)
                if file_row.deleted_at is not None:
                    raise ConflictError("File has been deleted.", code="FILE_DELETED")
                if int(file_row.version) != expected:
                    raise AppError(
                        f"Stale ETag for file '{file_id}'.",
                        status_code=412,
                        code="PRECONDITION_FAILED",
                    )
                target = await session.scalar(
                    select(FileVersionRecord).where(
                        FileVersionRecord.file_id == file_id,
                        FileVersionRecord.version_number == version_number,
                    )
                )
                if target is None or target.purged_at is not None:
                    raise NotFoundError("File version not found.", code="VERSION_NOT_FOUND")
                if target.scan_state == "quarantined":
                    raise AppError(
                        "Quarantined version cannot be restored.",
                        status_code=423,
                        code="FILE_QUARANTINED",
                    )
                if target.scan_state == "scan_failed":
                    raise AppError(
                        "Version with failed antivirus scan cannot be restored.",
                        status_code=423,
                        code="FILE_SCAN_FAILED",
                    )
                if target.scan_state != "clean":
                    raise ConflictError(
                        f"Only clean versions can be restored (state: {target.scan_state}).",
                        code="VERSION_NOT_CLEAN",
                    )

                previous_ver = int(file_row.current_version)
                next_etag_ver = int(file_row.version) + 1
                file_row.current_version = int(target.version_number)
                file_row.object_key = target.object_key
                file_row.size_bytes = int(target.size_bytes)
                file_row.sha256 = target.sha256
                file_row.scan_state = "clean"
                file_row.version = next_etag_ver
                file_row.updated_at = now
                await publish_file_event(
                    self._outbox,
                    session,
                    topic="file.versioned",
                    file_id=file_id,
                    data={
                        "file_id": file_id,
                        "owner_id": file_row.owner_id,
                        "version_number": int(target.version_number),
                        "previous_version": previous_ver,
                        "action": "restored",
                    },
                    version=next_etag_ver,
                    occurred_at=now,
                )
                await session.commit()
                meta = _to_file_metadata(file_row)
            return 200, meta.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_files_id_versions_ver_restore",
            key=idempotency_key,
            payload={"file_id": file_id, "version_number": version_number},
            handler=_run,
            version_check=_check_version,
        )
        result = FileMetadata.model_validate(body)
        return result, f'"{result.version}"'

    async def restore_file(
        self,
        principal: Principal,
        *,
        file_id: str,
        if_match: str | None,
        idempotency_key: str,
    ) -> tuple[FileMetadata, str]:
        """Restore a soft-deleted file from trash (replay-before-If-Match)."""
        expected_holder: list[int] = []

        async def _check_version() -> None:
            expected = _parse_int_etag(if_match)
            async with self._session_factory() as session:
                row = await session.get(FileRecord, file_id)
                if row is None or row.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, row.owner_id)
                if int(row.version) != expected:
                    raise AppError(
                        f"Stale ETag for file '{file_id}'.",
                        status_code=412,
                        code="PRECONDITION_FAILED",
                    )
            expected_holder.append(expected)

        async def _run() -> tuple[int, dict[str, Any]]:
            expected = expected_holder[0]
            now = ensure_utc(self._clock.now())
            async with (
                self._locks.file_lock(file_id),
                self._session_factory() as session,
            ):
                file_row = await lock_file_for_update(session, file_id)
                if file_row is None or file_row.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, file_row.owner_id)
                if int(file_row.version) != expected:
                    raise AppError(
                        f"Stale ETag for file '{file_id}'.",
                        status_code=412,
                        code="PRECONDITION_FAILED",
                    )
                if file_row.deleted_at is None:
                    raise ConflictError(
                        "File is not in trash.",
                        code="FILE_NOT_DELETED",
                    )
                file_row.deleted_at = None
                file_row.version = int(file_row.version) + 1
                file_row.updated_at = now
                await session.commit()
                meta = _to_file_metadata(file_row)
            return 200, meta.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_files_id_restore",
            key=idempotency_key,
            payload={"file_id": file_id},
            handler=_run,
            version_check=_check_version,
        )
        result = FileMetadata.model_validate(body)
        return result, f'"{result.version}"'

    async def purge_file(
        self,
        principal: Principal,
        *,
        file_id: str,
        if_match: str | None,
        idempotency_key: str,
    ) -> FilePurgeResponse:
        """Permanently purge an unheld trashed file, releasing all versions + heavy derivs."""
        expected_holder: list[int] = []

        async def _check_version() -> None:
            expected = _parse_int_etag(if_match)
            async with self._session_factory() as session:
                row = await session.get(FileRecord, file_id)
                if row is None or row.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, row.owner_id)
                if int(row.version) != expected:
                    raise AppError(
                        f"Stale ETag for file '{file_id}'.",
                        status_code=412,
                        code="PRECONDITION_FAILED",
                    )
            expected_holder.append(expected)

        async def _run() -> tuple[int, dict[str, Any]]:
            expected = expected_holder[0]
            async with self._session_factory() as session:
                pre = await session.get(FileRecord, file_id)
                if pre is None or pre.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, pre.owner_id)
                owner_id = pre.owner_id

            now = ensure_utc(self._clock.now())
            object_keys_to_delete: list[str] = []
            primary_object_key = ""
            purged_versions = 0
            released_bytes = 0
            upload_id_to_abort = ""

            async with (
                self._lock_file_then_quota(file_id, "user", owner_id),
                self._session_factory() as session,
            ):
                file_row = await lock_file_for_update(session, file_id)
                if file_row is None or file_row.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, file_row.owner_id)
                if int(file_row.version) != expected:
                    raise AppError(
                        f"Stale ETag for file '{file_id}'.",
                        status_code=412,
                        code="PRECONDITION_FAILED",
                    )
                if file_row.legal_hold:
                    raise ConflictError(
                        "File is under legal hold and cannot be purged.",
                        code="LEGAL_HOLD_ACTIVE",
                    )
                if (
                    file_row.retention_until is not None
                    and ensure_utc(file_row.retention_until) > now
                ):
                    raise ConflictError(
                        "File retention period is still active and cannot be purged.",
                        code="RETENTION_ACTIVE",
                    )
                if file_row.deleted_at is None:
                    raise ConflictError(
                        "File must be moved to trash before purging.",
                        code="FILE_NOT_TRASHED",
                    )

                previous_state = file_row.scan_state
                primary_object_key = file_row.object_key
                upload_id_to_abort = file_row.multipart_upload_id or ""

                versions = list(
                    (
                        await session.scalars(
                            select(FileVersionRecord).where(
                                FileVersionRecord.file_id == file_id,
                                FileVersionRecord.purged_at.is_(None),
                            )
                        )
                    ).all()
                )
                purged_versions = len(versions)
                used_to_release = sum(
                    int(v.size_bytes)
                    for v in versions
                    if v.scan_state not in ("purged", "expired", "pending_upload")
                )
                reserved_to_release = sum(
                    int(v.size_bytes)
                    for v in versions
                    if v.scan_state == "pending_upload"
                )
                keys_set = {v.object_key for v in versions}
                keys_set.add(file_row.object_key)

                derivatives = list(
                    (
                        await session.scalars(
                            select(FileDerivativeRecord).where(
                                FileDerivativeRecord.file_id == file_id,
                                FileDerivativeRecord.status != "purged",
                            )
                        )
                    ).all()
                )
                if self._config.include_heavy_derivatives_in_quota:
                    used_to_release += sum(
                        int(d.size_bytes)
                        for d in derivatives
                        if d.is_heavy and d.status == "ready"
                    )
                keys_set.update(d.object_key for d in derivatives)
                object_keys_to_delete = sorted(keys_set)

                await session.execute(
                    update(FileVersionRecord)
                    .where(
                        FileVersionRecord.file_id == file_id,
                        FileVersionRecord.purged_at.is_(None),
                    )
                    .values(scan_state="purged", purged_at=now)
                )
                await session.execute(
                    update(FileDerivativeRecord)
                    .where(
                        FileDerivativeRecord.file_id == file_id,
                        FileDerivativeRecord.status != "purged",
                    )
                    .values(status="purged")
                )
                next_version = int(file_row.version) + 1
                file_row.scan_state = "purged"
                file_row.multipart_upload_id = None
                file_row.upload_expires_at = None
                file_row.version = next_version
                file_row.updated_at = now

                release_count = 0 if previous_state in ("purged", "expired") else 1
                if reserved_to_release > 0:
                    await lock_quota_for_update(session, "user", file_row.owner_id)
                    released_ok = await release_reserved_quota(
                        session,
                        scope_type="user",
                        scope_id=file_row.owner_id,
                        reserved_bytes=reserved_to_release,
                        release_file_count=release_count,
                        now=now,
                    )
                    if released_ok:
                        released_bytes += reserved_to_release
                        release_count = 0
                released_bytes += await _release_used_quota(
                    session,
                    scope_type="user",
                    scope_id=file_row.owner_id,
                    used_bytes=used_to_release,
                    release_file_count=release_count,
                    now=now,
                )
                await revoke_active_shares(session, file_id=file_id, now=now)
                await publish_file_event(
                    self._outbox,
                    session,
                    topic="file.purged",
                    file_id=file_id,
                    data={
                        "file_id": file_id,
                        "owner_id": file_row.owner_id,
                        "reason": "user_purge",
                        "released_bytes": released_bytes,
                        "purged_versions": purged_versions,
                    },
                    version=next_version,
                    occurred_at=now,
                )
                await session.commit()

            # Delete underlying storage objects strictly outside open DB transactions.
            if upload_id_to_abort and primary_object_key:
                with contextlib.suppress(StorageError):
                    await self._adapter.abort_multipart(
                        object_key=primary_object_key,
                        upload_id=upload_id_to_abort,
                    )
            for key in object_keys_to_delete:
                with contextlib.suppress(StorageError):
                    await self._adapter.delete_object(key)

            resp = FilePurgeResponse(
                ok=True,
                file_id=file_id,
                scan_state="purged",
                released_bytes=released_bytes,
                purged_versions=purged_versions,
            )
            return 200, resp.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_files_id_purge",
            key=idempotency_key,
            payload={"file_id": file_id},
            handler=_run,
            version_check=_check_version,
        )
        return FilePurgeResponse.model_validate(body)

    # ------------------------------------------------------------------
    # 3. Shares & Public Share Download
    # ------------------------------------------------------------------

    async def list_shares(
        self,
        principal: Principal,
        *,
        file_id: str,
        cursor: str | None = None,
        limit: int | None = DEFAULT_PAGE_LIMIT,
    ) -> SharePage:
        """Return cursor-paginated share grants without ever exposing raw link tokens."""
        async with self._session_factory() as session:
            file_row = await session.get(FileRecord, file_id)
            if file_row is None or file_row.scan_state == "purged":
                raise NotFoundError("File not found.", code="NOT_FOUND")
            require_owner_or_permission(principal, file_row.owner_id)

            stmt: Select[Any] = select(FileShareRecord).where(
                FileShareRecord.file_id == file_id
            )
            paginated_stmt, eff_limit = apply_keyset_pagination(
                stmt,
                created_at_col=FileShareRecord.created_at,
                id_col=FileShareRecord.id,
                cursor=cursor,
                limit=limit,
                default_limit=DEFAULT_PAGE_LIMIT,
                max_limit=MAX_PAGE_LIMIT,
                descending=True,
            )
            rows = list((await session.scalars(paginated_stmt)).all())

        items, next_cursor, has_more = build_cursor_page(
            rows, limit=eff_limit, key_getter=lambda r: (r.created_at, r.id)
        )
        return SharePage(
            items=[_to_share_response(r) for r in items],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def create_share(
        self,
        principal: Principal,
        *,
        file_id: str,
        share_type: ShareTypeApi,
        target_principal_id: str | None = None,
        permission: SharePermission = "read",
        expires_at: datetime | None = None,
        max_downloads: int | None = None,
        idempotency_key: str,
    ) -> ShareCreateResponse:
        """Create a principal or HMAC-digested signed_link share; emits file.share.created."""
        payload = {
            "file_id": file_id,
            "share_type": share_type,
            "target_principal_id": target_principal_id,
            "permission": permission,
            "expires_at": ensure_utc(expires_at).isoformat() if expires_at is not None else None,
            "max_downloads": max_downloads,
        }

        one_time_token: str | None = None
        one_time_share_url: str | None = None

        async def _run() -> tuple[int, dict[str, Any]]:
            nonlocal one_time_token, one_time_share_url
            now = ensure_utc(self._clock.now())
            norm_expires = ensure_utc(expires_at) if expires_at is not None else None
            if share_type == "signed_link":
                if norm_expires is None:
                    raise ValidationAppError(
                        "expires_at is required for signed_link shares.",
                        code="INVALID_EXPIRY",
                    )
                if norm_expires <= now:
                    raise ValidationAppError(
                        "expires_at must be in the future.",
                        code="INVALID_EXPIRY",
                    )
                if target_principal_id is not None:
                    raise ValidationAppError(
                        "target_principal_id must be omitted for signed_link shares.",
                        code="VALIDATION_ERROR",
                    )
            else:
                if not target_principal_id or not target_principal_id.strip():
                    raise ValidationAppError(
                        "target_principal_id is required for principal shares.",
                        code="VALIDATION_ERROR",
                    )
                if norm_expires is not None and norm_expires <= now:
                    raise ValidationAppError(
                        "expires_at must be in the future.",
                        code="INVALID_EXPIRY",
                    )

            raw_token: str | None = None
            token_digest: str | None = None
            if share_type == "signed_link":
                raw_token = secrets.token_urlsafe(32)
                token_digest = _compute_share_digest(raw_token, secret=self._share_secret)

            async with self._session_factory() as session:
                file_row = await lock_file_for_update(session, file_id)
                if file_row is None or file_row.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, file_row.owner_id)
                if file_row.deleted_at is not None:
                    raise ConflictError("File has been deleted.", code="FILE_DELETED")

                share = FileShareRecord(
                    file_id=file_id,
                    created_by=principal.user_id,
                    share_type=_api_to_db_share_type(share_type),
                    target_principal_id=(
                        target_principal_id.strip() if target_principal_id is not None else None
                    ),
                    token_digest=token_digest,
                    permission=permission,
                    expires_at=norm_expires,
                    max_downloads=max_downloads,
                    download_count=0,
                    revoked_at=None,
                    created_at=now,
                )
                session.add(share)
                await session.flush()
                await self._outbox.publish(
                    session,
                    topic="file.share.created",
                    aggregate="file",
                    resource_id=file_id,
                    data={
                        "file_id": file_id,
                        "share_id": share.id,
                        "owner_id": file_row.owner_id,
                        "share_type": share_type,
                        "target_principal_id": share.target_principal_id,
                        "permission": permission,
                    },
                    version=int(file_row.version),
                    occurred_at=now,
                )
                await session.commit()
                base = _to_share_response(share)

            one_time_token = raw_token
            one_time_share_url = (
                f"{self._public_share_base_url}/{raw_token}"
                if raw_token is not None
                else None
            )
            # Never persist plaintext raw share token/share_url in idempotency_keys.
            return 201, base.model_dump(mode="json")

        _status, body, replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_files_id_shares",
            key=idempotency_key,
            payload=payload,
            handler=_run,
        )
        if not replayed and one_time_token is not None and isinstance(body, dict):
            return ShareCreateResponse.model_validate(
                {**body, "token": one_time_token, "share_url": one_time_share_url}
            )
        return ShareCreateResponse.model_validate(body)

    async def revoke_share(
        self,
        principal: Principal,
        *,
        file_id: str,
        share_id: str,
        idempotency_key: str,
    ) -> Ok:
        """Immediately revoke a share and emit file.share.revoked for RAG ACL sync."""

        one_time_token: str | None = None
        one_time_share_url: str | None = None

        async def _run() -> tuple[int, dict[str, Any]]:
            nonlocal one_time_token, one_time_share_url
            now = ensure_utc(self._clock.now())
            async with self._session_factory() as session:
                file_row = await lock_file_for_update(session, file_id)
                if file_row is None or file_row.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, file_row.owner_id)

                share = await session.scalar(
                    select(FileShareRecord).where(
                        FileShareRecord.id == share_id,
                        FileShareRecord.file_id == file_id,
                    )
                )
                if share is None:
                    raise NotFoundError("Share not found.", code="SHARE_NOT_FOUND")
                if share.revoked_at is None:
                    share.revoked_at = now
                    await self._outbox.publish(
                        session,
                        topic="file.share.revoked",
                        aggregate="file",
                        resource_id=file_id,
                        data={
                            "file_id": file_id,
                            "share_id": share.id,
                            "owner_id": file_row.owner_id,
                            "share_type": _db_to_api_share_type(share.share_type),
                            "target_principal_id": share.target_principal_id,
                        },
                        version=int(file_row.version),
                        occurred_at=now,
                    )
                    await session.commit()
            return 200, Ok(ok=True).model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="delete_files_id_shares_share_id",
            key=idempotency_key,
            payload={"file_id": file_id, "share_id": share_id},
            handler=_run,
        )
        return Ok.model_validate(body)

    async def resolve_public_share(self, *, token: str) -> ShareDownloadResponse:
        """Resolve signed link token via HMAC digest with atomic max_downloads enforcement."""
        if not token or len(token) > _MAX_SHARE_TOKEN_LEN:
            raise NotFoundError("Share link not found.", code="SHARE_NOT_FOUND")
        digest = _compute_share_digest(token, secret=self._share_secret)
        now = ensure_utc(self._clock.now())

        # Initial lookup to locate share_id for SQLite per-share serialization lock.
        async with self._session_factory() as session:
            initial = await session.scalar(
                select(FileShareRecord).where(
                    FileShareRecord.token_digest == digest,
                    FileShareRecord.share_type == "link",
                )
            )
            if initial is None:
                raise NotFoundError("Share link not found.", code="SHARE_NOT_FOUND")
            share_id = initial.id

        async with self._locks.share_lock(share_id), self._session_factory() as session:
            share = await session.get(FileShareRecord, share_id)
            if share is None or share.share_type != "link":
                raise NotFoundError("Share link not found.", code="SHARE_NOT_FOUND")
            if share.revoked_at is not None:
                raise AppError(
                    "Share link has been revoked.",
                    status_code=410,
                    code="SHARE_REVOKED",
                )
            if share.expires_at is not None and ensure_utc(share.expires_at) <= now:
                raise AppError(
                    "Share link has expired.",
                    status_code=410,
                    code="SHARE_EXPIRED",
                )

            file_row = await session.get(FileRecord, share.file_id)
            if file_row is None or file_row.scan_state == "purged":
                raise NotFoundError("Shared file not found.", code="NOT_FOUND")
            if file_row.deleted_at is not None:
                raise AppError(
                    "Shared file has been deleted.",
                    status_code=410,
                    code="FILE_DELETED",
                )
            if file_row.scan_state == "quarantined":
                raise AppError(
                    "Shared file is quarantined and cannot be downloaded.",
                    status_code=423,
                    code="FILE_QUARANTINED",
                )
            if file_row.scan_state == "scan_failed":
                raise AppError(
                    "Shared file failed antivirus scan and cannot be downloaded.",
                    status_code=423,
                    code="FILE_SCAN_FAILED",
                )
            if file_row.scan_state != "clean":
                raise AppError(
                    f"Shared file unavailable (state: {file_row.scan_state}).",
                    status_code=423,
                    code="FILE_NOT_CLEAN",
                )

            # Atomic conditional increment guarding max_downloads under concurrency.
            inc_result = await session.execute(
                update(FileShareRecord)
                .where(
                    FileShareRecord.id == share_id,
                    FileShareRecord.revoked_at.is_(None),
                    or_(
                        FileShareRecord.expires_at.is_(None),
                        FileShareRecord.expires_at > now,
                    ),
                    or_(
                        FileShareRecord.max_downloads.is_(None),
                        FileShareRecord.download_count < FileShareRecord.max_downloads,
                    ),
                )
                .values(download_count=FileShareRecord.download_count + 1)
            )
            if int(getattr(inc_result, "rowcount", 0) or 0) != 1:
                await session.rollback()
                raise AppError(
                    "Share link download limit exceeded.",
                    status_code=403,
                    code="SHARE_DOWNLOAD_LIMIT_EXCEEDED",
                )
            await session.refresh(share)
            remaining: int | None = (
                None
                if share.max_downloads is None
                else max(0, int(share.max_downloads) - int(share.download_count))
            )
            file_id = file_row.id
            version_number = int(file_row.current_version)
            object_key = file_row.object_key
            filename = file_row.filename
            content_type = file_row.detected_content_type or file_row.declared_content_type
            size_bytes = int(file_row.size_bytes)
            permission = cast(SharePermission, share.permission)
            await session.commit()

        # Generate short-lived presigned GET strictly outside open DB transactions.
        presigned = await self._adapter.create_presigned_get(
            file_id=file_id,
            version_id=version_number,
            object_key=object_key,
            filename=filename,
            content_type=content_type,
            size_bytes=size_bytes,
            disposition="attachment",
            expires_in=self._config.download_url_ttl_sec,
        )
        return ShareDownloadResponse(
            file_id=file_id,
            filename=filename,
            content_type=content_type,
            size_bytes=size_bytes,
            permission=permission,
            url=presigned.url,
            expires_at=presigned.expires_at,
            headers=dict(presigned.headers),
            remaining_downloads=remaining,
        )

    # ------------------------------------------------------------------
    # 4. Derivatives / Preview
    # ------------------------------------------------------------------

    async def enqueue_or_build_derivative_stub(
        self,
        *,
        file_id: str,
        version_number: int | None = None,
        kind: DerivativeKind = "thumb_sm",
        content: bytes | None = None,
        content_type: str = "image/png",
        is_heavy: bool = False,
    ) -> FileDerivativeRecord:
        """Create a pending derivative row (and outbox job) or persist a ready stub."""
        now = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            file_row = await session.get(FileRecord, file_id)
            if file_row is None or file_row.scan_state == "purged":
                raise NotFoundError("File not found.", code="NOT_FOUND")
            target_version = version_number or int(file_row.current_version)
            owner_id = file_row.owner_id
            namespace = file_row.namespace
            existing = await session.scalar(
                select(FileDerivativeRecord).where(
                    FileDerivativeRecord.file_id == file_id,
                    FileDerivativeRecord.version_number == target_version,
                    FileDerivativeRecord.kind == kind,
                )
            )
            if existing is not None and existing.status == "ready":
                return existing
            existing_id = existing.id if existing is not None else None
            object_key = (
                existing.object_key if existing is not None else generate_object_key(namespace)
            )

        written_size = 0
        new_status = "pending"
        if content is not None:
            if isinstance(self._adapter, LocalFilesystemAdapter):
                stat = await self._adapter.put_bytes(object_key, content)
                written_size = stat.size_bytes
                new_status = "ready"
            else:
                written_size = len(content)
                new_status = "pending"

        async with (
            self._lock_file_then_quota(file_id, "user", owner_id),
            self._session_factory() as session,
        ):
            prev_status: str | None = None
            if existing_id is not None:
                row = await session.get(FileDerivativeRecord, existing_id)
                assert row is not None
                prev_status = row.status
                row.content_type = content_type
                row.size_bytes = written_size
                row.status = new_status
                row.is_heavy = is_heavy
            else:
                row = FileDerivativeRecord(
                    file_id=file_id,
                    version_number=target_version,
                    kind=kind,
                    object_key=object_key,
                    content_type=content_type,
                    size_bytes=written_size,
                    status=new_status,
                    is_heavy=is_heavy,
                    created_at=now,
                )
                session.add(row)
            await session.flush()

            if (
                new_status == "ready"
                and prev_status != "ready"
                and is_heavy
                and written_size > 0
                and self._config.include_heavy_derivatives_in_quota
            ):
                quota = await lock_quota_for_update(session, "user", owner_id)
                if quota is not None:
                    quota.used_bytes = int(quota.used_bytes) + written_size
                    quota.updated_at = now
            elif new_status == "pending":
                await self._outbox.publish(
                    session,
                    topic=_DERIVATIVE_TOPIC,
                    aggregate="file",
                    resource_id=file_id,
                    data={
                        "file_id": file_id,
                        "version_number": target_version,
                        "kind": kind,
                        "object_key": object_key,
                        "stream": STREAM_STORAGE_DERIVATIVES,
                    },
                    version=target_version,
                    occurred_at=now,
                )
            await session.commit()
            await session.refresh(row)
            return row

    async def get_preview(
        self,
        principal: Principal,
        *,
        file_id: str,
        kind: DerivativeKind = "thumb_sm",
    ) -> PreviewResponse:
        """Return a short-lived signed preview URL only for clean files & ready derivatives."""
        async with self._session_factory() as session:
            file_row = await session.get(FileRecord, file_id)
            if file_row is None or file_row.scan_state == "purged":
                raise NotFoundError("File not found.", code="NOT_FOUND")
            require_owner_or_permission(principal, file_row.owner_id)
            if file_row.deleted_at is not None:
                raise ConflictError("File has been deleted.", code="FILE_DELETED")
            if file_row.scan_state == "quarantined":
                raise AppError(
                    "File is quarantined and preview is blocked.",
                    status_code=423,
                    code="FILE_QUARANTINED",
                )
            if file_row.scan_state == "scan_failed":
                raise AppError(
                    "File failed antivirus scan and preview is blocked.",
                    status_code=423,
                    code="FILE_SCAN_FAILED",
                )
            if file_row.scan_state != "clean":
                raise AppError(
                    f"File preview is unavailable in state '{file_row.scan_state}'.",
                    status_code=423,
                    code="FILE_NOT_CLEAN",
                )

            deriv = await session.scalar(
                select(FileDerivativeRecord).where(
                    FileDerivativeRecord.file_id == file_id,
                    FileDerivativeRecord.version_number == int(file_row.current_version),
                    FileDerivativeRecord.kind == kind,
                )
            )
            if deriv is None or deriv.status in ("failed", "purged"):
                raise NotFoundError(
                    f"Preview '{kind}' not found for this file.",
                    code="PREVIEW_NOT_FOUND",
                )
            if deriv.status != "ready":
                raise ConflictError(
                    f"Preview '{kind}' is not ready yet (status: {deriv.status}).",
                    code="PREVIEW_NOT_READY",
                )
            object_key = deriv.object_key
            content_type = deriv.content_type
            size_bytes = int(deriv.size_bytes)
            version_number = int(deriv.version_number)
            filename = f"{file_row.filename}.{kind}"

        if size_bytes < 1:
            raise ConflictError(
                f"Preview '{kind}' has empty content.",
                code="PREVIEW_NOT_READY",
            )

        presigned = await self._adapter.create_presigned_get(
            file_id=file_id,
            version_id=f"{version_number}:{kind}",
            object_key=object_key,
            filename=filename,
            content_type=content_type,
            size_bytes=size_bytes,
            disposition="inline",
            expires_in=self._config.download_url_ttl_sec,
        )
        return PreviewResponse(
            file_id=file_id,
            version_number=version_number,
            kind=kind,
            content_type=content_type,
            size_bytes=size_bytes,
            url=presigned.url,
            expires_at=presigned.expires_at,
            headers=dict(presigned.headers),
        )


__all__ = ["StorageServiceV41b"]
