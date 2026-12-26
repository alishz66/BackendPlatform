"""Strict V4.0 storage service implementing all 4 OpenAPI storage operations."""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.idempotency import IdempotencyService
from events.outbox import OutboxPublisher
from platform_access.policy import Principal, require_owner_or_permission
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_core.errors import (
    AppError,
    ConflictError,
    NotFoundError,
    ValidationAppError,
)
from platform_core.schemas import Ok
from platform_storage.adapter import (
    ObjectNotFoundError,
    StorageAdapter,
    StorageError,
    generate_object_key,
)
from platform_storage.validation import (
    DEFAULT_ALLOWED_MIME_TYPES,
    DEFAULT_MAX_FILE_SIZE_BYTES,
    MAX_VERSIONS_PER_FILE,
    SYNC_AV_MAX_BYTES,
    SYNC_AV_TIMEOUT_SEC,
    sanitize_filename,
    validate_declared_mime,
    validate_file_size,
    validate_magic_and_mime,
    validate_safe_extension,
)
from storage.models import FileRecord, FileVersionRecord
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
from storage.scanner import AntivirusScanner
from storage.schemas_v4 import File, Upload

_HEADER_SNIFF_BYTES = 4096


@dataclass(frozen=True, slots=True)
class StorageConfig:
    """Configuration knobs for V4.0 storage control plane."""

    max_file_size_bytes: int = DEFAULT_MAX_FILE_SIZE_BYTES
    sync_av_max_bytes: int = SYNC_AV_MAX_BYTES
    sync_av_timeout_sec: float = SYNC_AV_TIMEOUT_SEC
    upload_url_ttl_sec: int = 900
    download_url_ttl_sec: int = 300
    default_soft_quota_bytes: int = 512 * 1024 * 1024
    default_hard_quota_bytes: int = 1024 * 1024 * 1024
    default_max_file_count: int | None = None
    max_versions_per_file: int = MAX_VERSIONS_PER_FILE
    include_heavy_derivatives_in_quota: bool = True
    allowed_mime_types: frozenset[str] = DEFAULT_ALLOWED_MIME_TYPES
    storage_driver: str = "local"
    bucket: str = "local"
    namespace: str = "default"


@dataclass(frozen=True, slots=True)
class _ConfirmSnapshot:
    file_id: str
    owner_id: str
    object_key: str
    filename: str
    declared_content_type: str
    expected_size: int
    current_version: int


class StorageServiceV4:
    """Control-plane service for the 4 strict OpenAPI v4.0.0 storage operations."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        adapter: StorageAdapter,
        scanner: AntivirusScanner,
        idempotency: IdempotencyService,
        outbox: OutboxPublisher | None = None,
        config: StorageConfig | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._adapter = adapter
        self._scanner = scanner
        self._idempotency = idempotency
        self._clock: Clock = clock or SystemClock()
        self._outbox = outbox or OutboxPublisher(clock=self._clock)
        self._config = config or StorageConfig()

    async def create_upload_url(
        self,
        principal: Principal,
        *,
        filename: str,
        content_type: str,
        size: int,
        idempotency_key: str,
    ) -> Upload:
        """Reserve quota, persist pending_upload record, and return presigned PUT Upload."""
        payload = {"filename": filename, "content_type": content_type, "size": size}

        async def _run() -> tuple[int, dict[str, Any]]:
            try:
                validated_size = validate_file_size(
                    size, max_bytes=self._config.max_file_size_bytes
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

            now = ensure_utc(self._clock.now())
            expires_at = now + timedelta(seconds=self._config.upload_url_ttl_sec)
            object_key = generate_object_key(self._config.namespace)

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
                version_row = FileVersionRecord(
                    file_id=file_row.id,
                    version_number=1,
                    object_key=object_key,
                    size_bytes=validated_size,
                    scan_state="pending_upload",
                    created_by=principal.user_id,
                    created_at=now,
                )
                session.add(version_row)
                await session.commit()
                file_id = file_row.id

            # Generate presigned PUT URL strictly outside open DB transactions.
            presigned = await self._adapter.create_presigned_put(
                file_id=file_id,
                version_id=1,
                object_key=object_key,
                content_type=normalized_ct,
                size_bytes=validated_size,
                expires_in=self._config.upload_url_ttl_sec,
            )
            result = Upload(
                id=file_id,
                url=presigned.url,
                expires_at=presigned.expires_at,
            )
            return 200, result.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_files_upload_url",
            key=idempotency_key,
            payload=payload,
            handler=_run,
        )
        return Upload.model_validate(body)

    async def _abort_and_release(
        self,
        snapshot: _ConfirmSnapshot,
        *,
        new_state: str,
        event_topic: str,
        reason: str,
        detected_mime: str | None = None,
    ) -> None:
        now = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            file_row = await lock_file_for_update(session, snapshot.file_id)
            if file_row is None or file_row.scan_state != "pending_upload":
                await session.rollback()
                return
            await lock_quota_for_update(session, "user", snapshot.owner_id)
            next_version = int(file_row.version) + 1
            file_row.scan_state = new_state
            file_row.upload_expires_at = None
            file_row.detected_content_type = detected_mime
            file_row.version = next_version
            file_row.updated_at = now
            await session.execute(
                update(FileVersionRecord)
                .where(
                    FileVersionRecord.file_id == snapshot.file_id,
                    FileVersionRecord.version_number == snapshot.current_version,
                )
                .values(scan_state=new_state, purged_at=now)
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
                topic=event_topic,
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
            await self._adapter.delete_object(snapshot.object_key)

    async def confirm_upload(
        self,
        principal: Principal,
        *,
        file_id: str,
        idempotency_key: str,
    ) -> File:
        """Verify uploaded bytes, magic MIME, SHA-256, and synchronous ClamAV scan (SC-03)."""

        async def _run() -> tuple[int, dict[str, Any]]:
            # Phase 1: Short DB read to validate ownership/state, then close TX before I/O.
            async with self._session_factory() as session:
                record = await session.get(FileRecord, file_id)
                if record is None or record.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, record.owner_id)
                if record.deleted_at is not None:
                    raise ConflictError("File has been deleted.", code="FILE_DELETED")
                if record.scan_state == "quarantined":
                    raise AppError(
                        "File is quarantined.",
                        status_code=423,
                        code="FILE_QUARANTINED",
                    )
                if record.scan_state == "scan_failed":
                    raise AppError(
                        "File scan failed; download is blocked.",
                        status_code=423,
                        code="FILE_SCAN_FAILED",
                    )
                if record.scan_state == "expired":
                    raise ConflictError("Upload has expired.", code="UPLOAD_EXPIRED")
                if record.scan_state != "pending_upload":
                    raise ConflictError(
                        f"File cannot be confirmed in state '{record.scan_state}'.",
                        code="INVALID_FILE_STATE",
                    )
                snapshot = _ConfirmSnapshot(
                    file_id=record.id,
                    owner_id=record.owner_id,
                    object_key=record.object_key,
                    filename=record.filename,
                    declared_content_type=record.declared_content_type,
                    expected_size=int(record.size_bytes),
                    current_version=int(record.current_version),
                )

            # Phase 2: All storage & AV I/O strictly OUTSIDE open DB transactions (SC-03).
            try:
                stat = await self._adapter.stat_object(snapshot.object_key)
            except ObjectNotFoundError as exc:
                raise ConflictError(
                    "Uploaded object not found in storage.",
                    code="UPLOAD_NOT_FOUND",
                ) from exc

            if stat.size_bytes < 1 or stat.size_bytes != snapshot.expected_size:
                await self._abort_and_release(
                    snapshot,
                    new_state="expired",
                    event_topic="file.purged",
                    reason="size_mismatch",
                )
                raise ValidationAppError(
                    "Uploaded object size does not match declared size.",
                    code="SIZE_MISMATCH",
                )

            if stat.size_bytes > self._config.sync_av_max_bytes:
                now = ensure_utc(self._clock.now())
                async with self._session_factory() as session:
                    file_row = await lock_file_for_update(session, snapshot.file_id)
                    if file_row is not None and file_row.scan_state == "pending_upload":
                        file_row.scan_state = "pending_scan"
                        file_row.version = int(file_row.version) + 1
                        file_row.updated_at = now
                        await session.execute(
                            update(FileVersionRecord)
                            .where(
                                FileVersionRecord.file_id == snapshot.file_id,
                                FileVersionRecord.version_number == snapshot.current_version,
                            )
                            .values(scan_state="pending_scan")
                        )
                        await session.commit()
                raise ValidationAppError(
                    f"File exceeds synchronous antivirus limit "
                    f"({self._config.sync_av_max_bytes} bytes); "
                    "use POST /files/{id}/confirm-async.",
                    code="SYNC_AV_SIZE_LIMIT_EXCEEDED",
                )

            # Single-pass stream: sniff Magic Bytes first, then compute SHA-256 + run ClamAV.
            stream = self._adapter.open_stream(snapshot.object_key)
            header_buf = bytearray()
            first_chunks: list[bytes] = []
            async for chunk in stream:
                if not chunk:
                    continue
                first_chunks.append(chunk)
                if len(header_buf) < _HEADER_SNIFF_BYTES:
                    need = _HEADER_SNIFF_BYTES - len(header_buf)
                    header_buf.extend(chunk[:need])
                if len(header_buf) >= _HEADER_SNIFF_BYTES:
                    break

            try:
                detected_mime = validate_magic_and_mime(
                    bytes(header_buf),
                    declared_content_type=snapshot.declared_content_type,
                    filename=snapshot.filename,
                    allowlist=self._config.allowed_mime_types,
                )
            except ValueError as exc:
                await self._abort_and_release(
                    snapshot,
                    new_state="quarantined",
                    event_topic="file.quarantined",
                    reason="mime_magic_mismatch",
                )
                raise ValidationAppError(str(exc), code="INVALID_FILE_CONTENT") from exc

            hasher = hashlib.sha256()
            total_bytes = 0

            async def _hashing_stream() -> AsyncIterator[bytes]:
                nonlocal total_bytes
                for initial in first_chunks:
                    hasher.update(initial)
                    total_bytes += len(initial)
                    yield initial
                async for remainder in stream:
                    if not remainder:
                        continue
                    hasher.update(remainder)
                    total_bytes += len(remainder)
                    yield remainder

            scan_result = await self._scanner.scan_stream(
                _hashing_stream(),
                timeout_sec=self._config.sync_av_timeout_sec,
            )
            stream_complete = total_bytes == snapshot.expected_size
            sha256_hex = hasher.hexdigest() if stream_complete else None

            # Only raise SIZE_MISMATCH when the AV scan actually succeeded without error/timeout.
            if scan_result.verdict == "clean" and not stream_complete:
                await self._abort_and_release(
                    snapshot,
                    new_state="expired",
                    event_topic="file.purged",
                    reason="stream_size_mismatch",
                    detected_mime=detected_mime,
                )
                raise ValidationAppError(
                    "Uploaded stream byte count does not match declared size.",
                    code="SIZE_MISMATCH",
                )

            final_size = total_bytes if stream_complete else snapshot.expected_size

            # Phase 3: Commit final state locking files -> storage_quotas (SC-03).
            now = ensure_utc(self._clock.now())
            async with self._session_factory() as session:
                file_row = await lock_file_for_update(session, snapshot.file_id)
                if file_row is None or file_row.scan_state != "pending_upload":
                    raise ConflictError(
                        "File state changed concurrently during confirmation.",
                        code="CONCURRENT_STATE_CHANGE",
                    )
                await lock_quota_for_update(session, "user", snapshot.owner_id)
                next_version = int(file_row.version) + 1
                file_row.scan_state = scan_result.verdict
                file_row.detected_content_type = detected_mime
                file_row.sha256 = sha256_hex
                file_row.size_bytes = final_size
                file_row.upload_expires_at = None
                file_row.version = next_version
                file_row.updated_at = now

                await session.execute(
                    update(FileVersionRecord)
                    .where(
                        FileVersionRecord.file_id == snapshot.file_id,
                        FileVersionRecord.version_number == snapshot.current_version,
                    )
                    .values(
                        scan_state=scan_result.verdict,
                        sha256=sha256_hex,
                        size_bytes=final_size,
                    )
                )
                # Keep quarantined/failed objects accounted in used_bytes until purged.
                await commit_reserved_quota(
                    session,
                    scope_type="user",
                    scope_id=snapshot.owner_id,
                    reserved_bytes=snapshot.expected_size,
                    actual_bytes=final_size,
                    now=now,
                )
                await publish_file_event(
                    self._outbox,
                    session,
                    topic="file.uploaded",
                    file_id=snapshot.file_id,
                    data={
                        "file_id": snapshot.file_id,
                        "owner_id": snapshot.owner_id,
                        "size_bytes": final_size,
                        "sha256": sha256_hex,
                        "content_type": detected_mime,
                        "version_number": snapshot.current_version,
                    },
                    version=next_version,
                    occurred_at=now,
                )
                outcome_topic = (
                    "file.quarantined"
                    if scan_result.verdict == "quarantined"
                    else "file.scanned"
                )
                await publish_file_event(
                    self._outbox,
                    session,
                    topic=outcome_topic,
                    file_id=snapshot.file_id,
                    data={
                        "file_id": snapshot.file_id,
                        "owner_id": snapshot.owner_id,
                        "verdict": scan_result.verdict,
                        "signature": scan_result.signature,
                        "engine": scan_result.engine,
                    },
                    version=next_version,
                    occurred_at=now,
                )
                await session.commit()

            if scan_result.verdict == "quarantined":
                raise AppError(
                    "File failed antivirus inspection and has been quarantined.",
                    status_code=423,
                    code="FILE_QUARANTINED",
                )
            if scan_result.verdict == "scan_failed":
                raise AppError(
                    "Antivirus inspection failed; file download is blocked.",
                    status_code=423,
                    code="FILE_SCAN_FAILED",
                )

            presigned = await self._adapter.create_presigned_get(
                file_id=snapshot.file_id,
                version_id=snapshot.current_version,
                object_key=snapshot.object_key,
                filename=snapshot.filename,
                content_type=detected_mime,
                size_bytes=total_bytes,
                disposition="attachment",
                expires_in=self._config.download_url_ttl_sec,
            )
            result = File(
                id=snapshot.file_id,
                url=presigned.url,
                expires_at=presigned.expires_at,
            )
            return 200, result.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_files_id_confirm",
            key=idempotency_key,
            payload={"file_id": file_id},
            handler=_run,
        )
        return File.model_validate(body)

    async def get_file(self, principal: Principal, *, file_id: str) -> File:
        """Return a presigned GET URL only when owned, not deleted, and scan_state == 'clean'."""
        async with self._session_factory() as session:
            record = await session.get(FileRecord, file_id)
            if record is None or record.scan_state == "purged":
                raise NotFoundError("File not found.", code="NOT_FOUND")
            require_owner_or_permission(principal, record.owner_id)
            if record.deleted_at is not None:
                raise ConflictError("File has been deleted.", code="FILE_DELETED")
            if record.scan_state == "quarantined":
                raise AppError(
                    "File is quarantined and cannot be downloaded.",
                    status_code=423,
                    code="FILE_QUARANTINED",
                )
            if record.scan_state == "scan_failed":
                raise AppError(
                    "File failed antivirus inspection and cannot be downloaded.",
                    status_code=423,
                    code="FILE_SCAN_FAILED",
                )
            if record.scan_state != "clean":
                raise ConflictError(
                    f"File is not available for download (state: {record.scan_state}).",
                    code="FILE_NOT_READY",
                )
            object_key = record.object_key
            version_number = int(record.current_version)
            filename = record.filename
            content_type = record.detected_content_type or record.declared_content_type
            size_bytes = int(record.size_bytes)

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
        return File(id=file_id, url=presigned.url, expires_at=presigned.expires_at)

    async def delete_file(
        self,
        principal: Principal,
        *,
        file_id: str,
        idempotency_key: str,
    ) -> Ok:
        """Strictly soft-delete a file (D-14), revoke active shares, and emit file.deleted."""

        async def _run() -> tuple[int, dict[str, Any]]:
            now = ensure_utc(self._clock.now())
            async with self._session_factory() as session:
                file_row = await lock_file_for_update(session, file_id)
                if file_row is None or file_row.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, file_row.owner_id)
                if file_row.legal_hold:
                    raise ConflictError(
                        "File is under legal hold and cannot be deleted.",
                        code="LEGAL_HOLD_ACTIVE",
                    )
                if file_row.deleted_at is None:
                    next_version = int(file_row.version) + 1
                    file_row.deleted_at = now
                    file_row.version = next_version
                    file_row.updated_at = now
                    revoked_count = await revoke_active_shares(
                        session, file_id=file_id, now=now
                    )
                    await publish_file_event(
                        self._outbox,
                        session,
                        topic="file.deleted",
                        file_id=file_id,
                        data={
                            "file_id": file_id,
                            "owner_id": file_row.owner_id,
                            "revoked_shares": revoked_count,
                        },
                        version=next_version,
                        occurred_at=now,
                    )
                await session.commit()
            return 200, Ok(ok=True).model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="delete_files_id",
            key=idempotency_key,
            payload={"file_id": file_id},
            handler=_run,
        )
        return Ok.model_validate(body)
