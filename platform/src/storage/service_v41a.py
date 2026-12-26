"""Additive V4.1a storage service: async confirm, metadata, folders, quotas, admin, internal."""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import hmac
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from sqlalchemy import Select, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from audit.service import AuditService
from cache.clients import RedisControlClient
from database.idempotency import IdempotencyService
from events.outbox import OutboxPublisher
from identity.models import AdminMfaRecord
from platform_access.policy import Principal, ServicePrincipal, require_owner_or_permission
from platform_core.clock import Clock, SystemClock, ensure_utc, format_rfc3339
from platform_core.errors import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ServiceUnavailableError,
    UnauthorizedError,
    ValidationAppError,
)
from platform_core.ports import EncryptionProvider
from platform_core.schemas import Ok
from platform_db.pagination import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    apply_keyset_pagination,
    build_cursor_page,
)
from platform_identity.totp import TotpService
from platform_jobs.envelope import STREAM_STORAGE_SCAN
from platform_storage.adapter import (
    InvalidUploadTokenError,
    MultipartConstraintError,
    ObjectNotFoundError,
    PathTraversalError,
    StorageAdapter,
    StorageError,
    StoragePayloadTooLargeError,
    generate_object_key,
)
from platform_storage.local_adapter import LocalFilesystemAdapter
from platform_storage.validation import (
    MAX_FOLDER_DEPTH,
    MULTIPART_MAX_PARTS,
    build_content_disposition,
    sanitize_filename,
    validate_declared_mime,
    validate_file_size,
    validate_magic_and_mime,
    validate_safe_extension,
)
from storage.models import (
    FileDerivativeRecord,
    FileFolderRecord,
    FileRecord,
    FileVersionRecord,
    ScanState,
    StorageQuotaRecord,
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
from storage.scanner import AntivirusScanner, ScanResult
from storage.schemas_v41a import (
    AdminQuotaItem,
    AdminQuotaPage,
    Disposition,
    DownloadUrlResponse,
    FileMetadata,
    FileMetadataPage,
    FolderPage,
    FolderResponse,
    InternalFileMetadata,
    LocalUploadResponse,
    QuarantineDecision,
    QuarantineDecisionResponse,
    QuotaResponse,
    QuotaScopeType,
    StorageUsageResponse,
    Visibility,
)
from storage.service_v4 import StorageConfig

logger = logging.getLogger("storage.service_v41a")

_HEADER_SNIFF_BYTES = 4096
_INT_ETAG_RE = re.compile(r'^"(\d+)"$')
_STRONG_QUOTA_ETAG_RE = re.compile(r'^"([A-Za-z0-9._-]+)"$')
_SINGLE_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

DEFAULT_ALLOWED_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "description",
        "tags",
        "alt_text",
        "category",
        "locale",
        "label",
        "source",
        "external_ref",
    }
)

SAFE_INLINE_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
        "application/pdf",
        "text/plain",
        "audio/mpeg",
        "audio/wav",
        "audio/ogg",
        "video/mp4",
        "video/webm",
    }
)

VALID_SCAN_STATES: frozenset[str] = frozenset(
    {
        "pending_upload",
        "pending_scan",
        "scanning",
        "clean",
        "quarantined",
        "scan_failed",
        "expired",
        "purged",
    }
)

ASYNC_SCAN_TOPIC = "storage.scan"
ASYNC_SCAN_STREAM = STREAM_STORAGE_SCAN
_TERMINAL_SCAN_STATES: frozenset[str] = frozenset(
    {"clean", "quarantined", "scan_failed", "expired", "purged"}
)


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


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


def _parse_quota_etag(if_match: str | None) -> str:
    if if_match is None or not if_match.strip():
        raise AppError(
            "If-Match header is required.",
            status_code=428,
            code="PRECONDITION_REQUIRED",
        )
    cleaned = if_match.strip()
    if _STRONG_QUOTA_ETAG_RE.fullmatch(cleaned) is None:
        raise AppError(
            "If-Match must be a strong quoted ETag.",
            status_code=412,
            code="PRECONDITION_FAILED",
        )
    return cleaned


def compute_quota_etag(row: StorageQuotaRecord) -> str:
    """Compute a deterministic strong quoted ETag for a StorageQuotaRecord."""
    canonical = (
        f"{row.scope_type}|{row.scope_id}|{int(row.soft_limit_bytes)}|"
        f"{int(row.hard_limit_bytes)}|{row.max_file_count}|"
        f"{format_rfc3339(row.updated_at)}"
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f'"{digest}"'


def _if_none_match_hit(if_none_match: str | None, current_etag: str) -> bool:
    """Evaluate RFC 9110 weak comparison for GET If-None-Match headers."""
    if not if_none_match or not if_none_match.strip():
        return False
    normalized_current = current_etag.removeprefix("W/").strip()
    for raw_tag in if_none_match.split(","):
        candidate = raw_tag.strip()
        if candidate == "*":
            return True
        if candidate.removeprefix("W/").strip() == normalized_current:
            return True
    return False


def parse_single_byte_range(range_header: str, total_size: int) -> tuple[int, int]:
    """Parse a single RFC 9110 bytes= Range header or raise 416 Range Not Satisfiable."""
    if total_size < 1:
        raise AppError(
            "Requested range not satisfiable.",
            status_code=416,
            code="RANGE_NOT_SATISFIABLE",
        )
    cleaned = range_header.strip()
    if "," in cleaned:
        raise AppError(
            "Multi-part byte ranges are not supported.",
            status_code=416,
            code="RANGE_NOT_SATISFIABLE",
        )
    match = _SINGLE_RANGE_RE.fullmatch(cleaned)
    if match is None:
        raise AppError(
            "Invalid Range header syntax.",
            status_code=416,
            code="RANGE_NOT_SATISFIABLE",
        )
    start_str, end_str = match.group(1), match.group(2)
    if not start_str and not end_str:
        raise AppError(
            "Empty byte range.",
            status_code=416,
            code="RANGE_NOT_SATISFIABLE",
        )
    if not start_str:
        suffix = int(end_str)
        if suffix <= 0:
            raise AppError(
                "Invalid suffix byte range.",
                status_code=416,
                code="RANGE_NOT_SATISFIABLE",
            )
        start = max(0, total_size - suffix)
        end = total_size - 1
        return start, end
    start = int(start_str)
    if start >= total_size:
        raise AppError(
            "Byte range start exceeds object size.",
            status_code=416,
            code="RANGE_NOT_SATISFIABLE",
        )
    if not end_str:
        return start, total_size - 1
    end = int(end_str)
    if end < start:
        raise AppError(
            "Byte range end precedes start.",
            status_code=416,
            code="RANGE_NOT_SATISFIABLE",
        )
    return start, min(end, total_size - 1)


def _validate_folder_name(name: str) -> str:
    if "\x00" in name or "/" in name or "\\" in name:
        raise ValidationAppError("Folder name contains forbidden path characters.")
    cleaned = _CONTROL_CHARS_RE.sub("", name).strip()
    if not cleaned or cleaned in (".", ".."):
        raise ValidationAppError("Folder name must be a non-empty valid segment.")
    if len(cleaned) > 255:
        raise ValidationAppError("Folder name exceeds maximum length of 255 characters.")
    return cleaned


def _validate_metadata_json(
    data: dict[str, Any],
    *,
    allowlist: frozenset[str],
    max_bytes: int,
) -> dict[str, Any]:
    disallowed = sorted(k for k in data if k not in allowlist)
    if disallowed:
        raise ValidationAppError(
            f"Metadata key(s) not permitted: {', '.join(disallowed)}.",
            code="INVALID_METADATA_KEY",
        )
    encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(
        "utf-8"
    )
    if len(encoded) > max_bytes:
        raise ValidationAppError(
            f"Metadata payload exceeds {max_bytes} bytes.",
            code="METADATA_TOO_LARGE",
        )
    return dict(data)


def _assert_downloadable_state(scan_state: str) -> None:
    if scan_state == "quarantined":
        raise AppError(
            "File is quarantined and cannot be downloaded.",
            status_code=423,
            code="FILE_QUARANTINED",
        )
    if scan_state == "scan_failed":
        raise AppError(
            "File failed antivirus inspection and cannot be downloaded.",
            status_code=423,
            code="FILE_SCAN_FAILED",
        )
    if scan_state != "clean":
        raise ConflictError(
            f"File is not available for download (state: {scan_state}).",
            code="FILE_NOT_CLEAN",
        )


def _assert_safe_inline_mime(content_type: str) -> None:
    base = content_type.split(";", 1)[0].strip().lower()
    if base not in SAFE_INLINE_MIME_TYPES:
        raise ValidationAppError(
            f"Inline disposition is not allowed for content type {base!r}.",
            code="UNSAFE_INLINE_DISPOSITION",
        )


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


def _to_folder_response(row: FileFolderRecord) -> FolderResponse:
    return FolderResponse(
        id=row.id,
        owner_id=row.owner_id,
        parent_id=row.parent_id,
        namespace=row.namespace,
        name=row.name,
        materialized_path=row.materialized_path,
        depth=int(row.depth),
        version=int(row.version),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_admin_quota_item(row: StorageQuotaRecord) -> AdminQuotaItem:
    return AdminQuotaItem(
        scope_type=cast(QuotaScopeType, row.scope_type),
        scope_id=row.scope_id,
        soft_limit_bytes=int(row.soft_limit_bytes),
        hard_limit_bytes=int(row.hard_limit_bytes),
        used_bytes=int(row.used_bytes),
        reserved_bytes=int(row.reserved_bytes),
        max_file_count=int(row.max_file_count) if row.max_file_count is not None else None,
        used_file_count=int(row.used_file_count),
        etag=compute_quota_etag(row),
        updated_at=row.updated_at,
    )


@dataclass(frozen=True, slots=True)
class _FileSnapshot:
    file_id: str
    owner_id: str
    object_key: str
    filename: str
    declared_content_type: str
    expected_size: int
    current_version: int
    scan_state: str
    version: int


@dataclass(frozen=True, slots=True)
class _InspectOutcome:
    detected_mime: str | None
    sha256_hex: str | None
    total_bytes: int
    scan_result: ScanResult | None
    failure_reason: str | None = None
    failure_code: str | None = None


@dataclass(frozen=True, slots=True)
class ContentDownloadTarget:
    """Validated file metadata needed to stream GET /files/{id}/content."""

    file_id: str
    object_key: str
    filename: str
    content_type: str
    size_bytes: int
    version: int
    disposition: Disposition


async def _release_used_quota(
    session: AsyncSession,
    *,
    scope_type: str,
    scope_id: str,
    used_bytes: int,
    release_file_count: int = 0,
    now: datetime,
) -> int:
    """Atomically deduct ``used_bytes`` (clamped >= 0 under lock) and optional file count."""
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


class StorageServiceV41a:
    """Control-plane service for V4.1a additive storage, folder, admin, and internal ops."""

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
        async_av_timeout_sec: float = 120.0,
        enable_x_accel_redirect: bool = False,
        allowed_metadata_keys: frozenset[str] = DEFAULT_ALLOWED_METADATA_KEYS,
        max_metadata_json_bytes: int = 4096,
        audit_service: AuditService | None = None,
        encryption: EncryptionProvider | None = None,
        redis_control: RedisControlClient | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._adapter = adapter
        self._scanner = scanner
        self._idempotency = idempotency
        self._clock: Clock = clock or SystemClock()
        self._outbox = outbox or OutboxPublisher(clock=self._clock)
        self._config = config or StorageConfig()
        self._async_av_timeout_sec = async_av_timeout_sec
        self._enable_x_accel_redirect = enable_x_accel_redirect
        self._allowed_metadata_keys = allowed_metadata_keys
        self._max_metadata_json_bytes = max_metadata_json_bytes
        self._audit = audit_service
        self._encryption = encryption
        self._redis_control = redis_control
        self._totp = TotpService(clock=self._clock)

    @property
    def adapter(self) -> StorageAdapter:
        return self._adapter

    @property
    def enable_x_accel_redirect(self) -> bool:
        return self._enable_x_accel_redirect

    async def _audit_event(
        self,
        *,
        actor_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        outcome: str,
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        if self._audit is None:
            return
        await self._audit.record(
            actor_id=actor_id,
            actor_type="admin",
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome,
            reason=reason,
            metadata=metadata,
            created_at=self._clock.now(),
            session=session,
        )

    async def _verify_fresh_mfa(self, principal: Principal, code: str, *, action: str) -> None:
        if self._encryption is None or self._redis_control is None:
            raise ServiceUnavailableError(
                "MFA verification infrastructure is unavailable.",
                code="MFA_UNAVAILABLE",
            )
        async with self._session_factory() as session:
            mfa = await session.get(AdminMfaRecord, principal.user_id)
            if mfa is None or not mfa.enabled:
                await self._audit_event(
                    actor_id=principal.user_id,
                    action=action,
                    resource_type="admin_mfa",
                    resource_id=principal.user_id,
                    outcome="denied",
                    reason="mfa_not_enrolled",
                    session=session,
                )
                await session.commit()
                raise UnauthorizedError("MFA verification required.", code="MFA_INVALID")
            secret_b32 = self._encryption.decrypt(
                mfa.totp_secret_encrypted_ref,
                context=f"admin_mfa:{principal.user_id}",
            ).decode("utf-8")

        verified = await self._totp.verify_and_claim(
            principal_id=principal.user_id,
            secret_base32=secret_b32,
            code=code,
            redis_control=self._redis_control,
        )
        if not verified:
            async with self._session_factory() as session:
                await self._audit_event(
                    actor_id=principal.user_id,
                    action=action,
                    resource_type="admin_mfa",
                    resource_id=principal.user_id,
                    outcome="denied",
                    reason="invalid_or_replayed_totp",
                    session=session,
                )
                await session.commit()
            raise UnauthorizedError("Invalid or replayed MFA code.", code="MFA_INVALID")

    async def _inspect_object_outside_tx(self, snapshot: _FileSnapshot) -> _InspectOutcome:
        """Stat, sniff Magic Bytes, hash SHA-256, and run ClamAV outside DB transactions."""
        stat = await self._adapter.stat_object(snapshot.object_key)
        if stat.size_bytes < 1 or stat.size_bytes != snapshot.expected_size:
            return _InspectOutcome(
                detected_mime=None,
                sha256_hex=None,
                total_bytes=stat.size_bytes,
                scan_result=None,
                failure_reason="size_mismatch",
                failure_code="SIZE_MISMATCH",
            )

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
        except ValueError:
            return _InspectOutcome(
                detected_mime=None,
                sha256_hex=None,
                total_bytes=stat.size_bytes,
                scan_result=None,
                failure_reason="mime_magic_mismatch",
                failure_code="INVALID_FILE_CONTENT",
            )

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
            timeout_sec=self._async_av_timeout_sec,
        )
        stream_complete = total_bytes == snapshot.expected_size
        if scan_result.verdict == "clean" and not stream_complete:
            return _InspectOutcome(
                detected_mime=detected_mime,
                sha256_hex=None,
                total_bytes=total_bytes,
                scan_result=scan_result,
                failure_reason="stream_size_mismatch",
                failure_code="SIZE_MISMATCH",
            )
        sha256_hex = hasher.hexdigest() if stream_complete else None
        return _InspectOutcome(
            detected_mime=detected_mime,
            sha256_hex=sha256_hex,
            total_bytes=total_bytes if stream_complete else snapshot.expected_size,
            scan_result=scan_result,
        )

    async def _abort_reserved_object(
        self,
        snapshot: _FileSnapshot,
        *,
        new_state: str,
        event_topic: str,
        reason: str,
    ) -> None:
        now = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            file_row = await lock_file_for_update(session, snapshot.file_id)
            if file_row is None or file_row.scan_state not in ("pending_upload", "pending_scan"):
                await session.rollback()
                return
            await lock_quota_for_update(session, "user", snapshot.owner_id)
            next_version = int(file_row.version) + 1
            file_row.scan_state = new_state
            file_row.upload_expires_at = None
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


    async def confirm_async(
        self,
        principal: Principal,
        *,
        file_id: str,
        idempotency_key: str,
    ) -> FileMetadata:
        """Transition pending_upload/pending_scan -> scanning and enqueue jobs:storage_scan."""

        async def _run() -> tuple[int, dict[str, Any]]:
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
                if record.scan_state not in ("pending_upload", "pending_scan"):
                    raise ConflictError(
                        f"File cannot be confirmed in state '{record.scan_state}'.",
                        code="INVALID_FILE_STATE",
                    )
                snapshot = _FileSnapshot(
                    file_id=record.id,
                    owner_id=record.owner_id,
                    object_key=record.object_key,
                    filename=record.filename,
                    declared_content_type=record.declared_content_type,
                    expected_size=int(record.size_bytes),
                    current_version=int(record.current_version),
                    scan_state=record.scan_state,
                    version=int(record.version),
                )

            # Verify object existence and exact byte size outside open DB transactions (SC-03).
            try:
                stat = await self._adapter.stat_object(snapshot.object_key)
            except ObjectNotFoundError as exc:
                raise ConflictError(
                    "Uploaded object not found in storage.",
                    code="UPLOAD_NOT_FOUND",
                ) from exc

            if stat.size_bytes < 1 or stat.size_bytes != snapshot.expected_size:
                await self._abort_reserved_object(
                    snapshot,
                    new_state="expired",
                    event_topic="file.purged",
                    reason="size_mismatch",
                )
                raise ValidationAppError(
                    "Uploaded object size does not match declared size.",
                    code="SIZE_MISMATCH",
                )

            now = ensure_utc(self._clock.now())
            async with self._session_factory() as session:
                file_row = await lock_file_for_update(session, snapshot.file_id)
                if file_row is None or file_row.scan_state not in (
                    "pending_upload",
                    "pending_scan",
                ):
                    raise ConflictError(
                        "File state changed concurrently during async confirmation.",
                        code="CONCURRENT_STATE_CHANGE",
                    )
                await lock_quota_for_update(session, "user", snapshot.owner_id)
                next_version = int(file_row.version) + 1
                file_row.scan_state = "scanning"
                file_row.upload_expires_at = None
                file_row.version = next_version
                file_row.updated_at = now
                await session.execute(
                    update(FileVersionRecord)
                    .where(
                        FileVersionRecord.file_id == snapshot.file_id,
                        FileVersionRecord.version_number == snapshot.current_version,
                    )
                    .values(scan_state="scanning")
                )
                # Transition reserved_bytes -> used_bytes immediately (matches reconcile sum).
                await commit_reserved_quota(
                    session,
                    scope_type="user",
                    scope_id=snapshot.owner_id,
                    reserved_bytes=snapshot.expected_size,
                    actual_bytes=stat.size_bytes,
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
                        "size_bytes": stat.size_bytes,
                        "version_number": snapshot.current_version,
                        "mode": "async",
                        "phase": "uploaded",
                    },
                    version=next_version,
                    occurred_at=now,
                )
                # Routed by OutboxRelay DEFAULT_TOPIC_STREAM_MAP to STREAM_STORAGE_SCAN.
                await self._outbox.publish(
                    session,
                    topic=ASYNC_SCAN_TOPIC,
                    aggregate="file",
                    resource_id=snapshot.file_id,
                    data={
                        "file_id": snapshot.file_id,
                        "owner_id": snapshot.owner_id,
                        "version_number": snapshot.current_version,
                        "object_key": snapshot.object_key,
                        "filename": snapshot.filename,
                        "declared_content_type": snapshot.declared_content_type,
                        "expected_size": snapshot.expected_size,
                        "stream": ASYNC_SCAN_STREAM,
                    },
                    version=next_version,
                    occurred_at=now,
                )
                await session.commit()
                meta = _to_file_metadata(file_row)
            return 202, meta.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_files_id_confirm_async",
            key=idempotency_key,
            payload={"file_id": file_id},
            handler=_run,
        )
        return FileMetadata.model_validate(body)

    async def process_async_scan_job(
        self,
        file_id: str,
        *,
        version_number: int | None = None,
    ) -> FileMetadata:
        """Worker helper scanning an async-confirmed file strictly outside open DB TX."""
        async with self._session_factory() as session:
            record = await session.get(FileRecord, file_id)
            if record is None:
                raise NotFoundError("File not found.", code="NOT_FOUND")
            if record.scan_state in _TERMINAL_SCAN_STATES:
                return _to_file_metadata(record)
            if record.scan_state not in ("scanning", "pending_scan"):
                raise ConflictError(
                    f"File is not queued for async scan (state: {record.scan_state}).",
                    code="INVALID_FILE_STATE",
                )
            snapshot = _FileSnapshot(
                file_id=record.id,
                owner_id=record.owner_id,
                object_key=record.object_key,
                filename=record.filename,
                declared_content_type=record.declared_content_type,
                expected_size=int(record.size_bytes),
                current_version=version_number or int(record.current_version),
                scan_state=record.scan_state,
                version=int(record.version),
            )

        try:
            outcome = await self._inspect_object_outside_tx(snapshot)
        except ObjectNotFoundError:
            now = ensure_utc(self._clock.now())
            async with self._session_factory() as session:
                file_row = await lock_file_for_update(session, snapshot.file_id)
                if file_row is None:
                    raise NotFoundError("File not found.", code="NOT_FOUND") from None
                if file_row.scan_state in _TERMINAL_SCAN_STATES:
                    return _to_file_metadata(file_row)
                next_version = int(file_row.version) + 1
                file_row.scan_state = "scan_failed"
                file_row.version = next_version
                file_row.updated_at = now
                await session.execute(
                    update(FileVersionRecord)
                    .where(
                        FileVersionRecord.file_id == snapshot.file_id,
                        FileVersionRecord.version_number == snapshot.current_version,
                    )
                    .values(scan_state="scan_failed")
                )
                await publish_file_event(
                    self._outbox,
                    session,
                    topic="file.scanned",
                    file_id=snapshot.file_id,
                    data={
                        "file_id": snapshot.file_id,
                        "owner_id": snapshot.owner_id,
                        "verdict": "scan_failed",
                        "reason": "object_not_found",
                    },
                    version=next_version,
                    occurred_at=now,
                )
                await session.commit()
                return _to_file_metadata(file_row)

        now = ensure_utc(self._clock.now())
        delete_object_after_commit = False
        async with self._session_factory() as session:
            file_row = await lock_file_for_update(session, snapshot.file_id)
            if file_row is None:
                raise NotFoundError("File not found.", code="NOT_FOUND")
            if file_row.scan_state in _TERMINAL_SCAN_STATES:
                return _to_file_metadata(file_row)

            next_version = int(file_row.version) + 1
            if outcome.failure_reason is not None:
                is_mime_err = outcome.failure_reason == "mime_magic_mismatch"
                new_state = "quarantined" if is_mime_err else "expired"
                event_topic = "file.quarantined" if is_mime_err else "file.purged"
                file_row.scan_state = new_state
                file_row.detected_content_type = outcome.detected_mime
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
                    topic=event_topic,
                    file_id=snapshot.file_id,
                    data={
                        "file_id": snapshot.file_id,
                        "owner_id": snapshot.owner_id,
                        "reason": outcome.failure_reason,
                        "version_number": snapshot.current_version,
                    },
                    version=next_version,
                    occurred_at=now,
                )
                await session.commit()
                delete_object_after_commit = True
                meta = _to_file_metadata(file_row)
            else:
                assert outcome.scan_result is not None
                verdict = outcome.scan_result.verdict
                file_row.scan_state = verdict
                file_row.detected_content_type = outcome.detected_mime
                file_row.sha256 = outcome.sha256_hex
                file_row.size_bytes = outcome.total_bytes
                file_row.version = next_version
                file_row.updated_at = now
                await session.execute(
                    update(FileVersionRecord)
                    .where(
                        FileVersionRecord.file_id == snapshot.file_id,
                        FileVersionRecord.version_number == snapshot.current_version,
                    )
                    .values(
                        scan_state=verdict,
                        sha256=outcome.sha256_hex,
                        size_bytes=outcome.total_bytes,
                    )
                )
                outcome_topic = "file.quarantined" if verdict == "quarantined" else "file.scanned"
                await publish_file_event(
                    self._outbox,
                    session,
                    topic=outcome_topic,
                    file_id=snapshot.file_id,
                    data={
                        "file_id": snapshot.file_id,
                        "owner_id": snapshot.owner_id,
                        "verdict": verdict,
                        "signature": outcome.scan_result.signature,
                        "engine": outcome.scan_result.engine,
                        "mode": "async",
                    },
                    version=next_version,
                    occurred_at=now,
                )
                await session.commit()
                meta = _to_file_metadata(file_row)

        if delete_object_after_commit:
            with contextlib.suppress(StorageError):
                await self._adapter.delete_object(snapshot.object_key)
        return meta


    async def list_files(
        self,
        principal: Principal,
        *,
        folder_id: str | None = None,
        q: str | None = None,
        mime_prefix: str | None = None,
        scan_state: str | None = None,
        trashed: bool = False,
        cursor: str | None = None,
        limit: int | None = DEFAULT_PAGE_LIMIT,
    ) -> FileMetadataPage:
        """Cursor-paginated user file listing with filtering (zero download URLs)."""
        stmt: Select[Any] = select(FileRecord).where(
            FileRecord.owner_id == principal.user_id,
            FileRecord.scan_state != "purged",
        )
        if trashed:
            stmt = stmt.where(FileRecord.deleted_at.is_not(None))
        else:
            stmt = stmt.where(FileRecord.deleted_at.is_(None))
        if folder_id is not None:
            stmt = stmt.where(FileRecord.folder_id == folder_id)
        if q is not None and q.strip():
            escaped = f"%{_escape_like(q.strip().lower())}%"
            stmt = stmt.where(func.lower(FileRecord.filename).like(escaped, escape="\\"))
        if mime_prefix is not None and mime_prefix.strip():
            escaped_mime = f"{_escape_like(mime_prefix.strip().lower())}%"
            effective_mime = func.coalesce(
                FileRecord.detected_content_type, FileRecord.declared_content_type
            )
            stmt = stmt.where(func.lower(effective_mime).like(escaped_mime, escape="\\"))
        if scan_state is not None:
            if scan_state not in VALID_SCAN_STATES:
                raise ValidationAppError(f"Unknown scan_state filter: {scan_state!r}.")
            stmt = stmt.where(FileRecord.scan_state == scan_state)

        paginated_stmt, eff_limit = apply_keyset_pagination(
            stmt,
            created_at_col=FileRecord.created_at,
            id_col=FileRecord.id,
            cursor=cursor,
            limit=limit,
            default_limit=DEFAULT_PAGE_LIMIT,
            max_limit=MAX_PAGE_LIMIT,
            descending=True,
        )
        async with self._session_factory() as session:
            rows = list((await session.scalars(paginated_stmt)).all())
        items, next_cursor, has_more = build_cursor_page(
            rows, limit=eff_limit, key_getter=lambda r: (r.created_at, r.id)
        )
        return FileMetadataPage(
            items=[_to_file_metadata(r) for r in items],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def get_file_metadata(
        self,
        principal: Principal,
        *,
        file_id: str,
        if_none_match: str | None = None,
    ) -> tuple[FileMetadata | None, str]:
        """Return `(metadata, etag)` or `(None, etag)` on If-None-Match 304 (no download URL)."""
        async with self._session_factory() as session:
            record = await session.get(FileRecord, file_id)
            if record is None or record.scan_state == "purged":
                raise NotFoundError("File not found.", code="NOT_FOUND")
            require_owner_or_permission(principal, record.owner_id)
            etag = f'"{int(record.version)}"'
            if _if_none_match_hit(if_none_match, etag):
                return None, etag
            return _to_file_metadata(record), etag

    async def patch_file(
        self,
        principal: Principal,
        *,
        file_id: str,
        filename: str | None,
        folder_id: str | None,
        folder_id_set: bool,
        visibility: Visibility | None,
        metadata_json: dict[str, Any] | None,
        if_match: str | None,
        idempotency_key: str,
    ) -> tuple[FileMetadata, str]:
        """Update file metadata with replay-before-If-Match optimistic concurrency (SC-12)."""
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
                        f"Stale ETag for file '{file_id}': expected {row.version}, got {expected}.",
                        status_code=412,
                        code="PRECONDITION_FAILED",
                    )
            expected_holder.append(expected)

        async def _run() -> tuple[int, dict[str, Any]]:
            safe_name: str | None = None
            new_ext: str | None = None
            if filename is not None:
                try:
                    safe_name = sanitize_filename(filename)
                    new_ext = validate_safe_extension(safe_name)
                except ValueError as exc:
                    raise ValidationAppError(str(exc), code="VALIDATION_ERROR") from exc
            validated_meta: dict[str, Any] | None = None
            if metadata_json is not None:
                validated_meta = _validate_metadata_json(
                    metadata_json,
                    allowlist=self._allowed_metadata_keys,
                    max_bytes=self._max_metadata_json_bytes,
                )

            expected = expected_holder[0]
            now = ensure_utc(self._clock.now())
            async with self._session_factory() as session:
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
                if folder_id_set and folder_id is not None:
                    target_folder = await session.get(FileFolderRecord, folder_id)
                    if target_folder is None or target_folder.deleted_at is not None:
                        raise NotFoundError("Target folder not found.", code="NOT_FOUND")
                    require_owner_or_permission(principal, target_folder.owner_id)
                    file_row.folder_id = target_folder.id
                elif folder_id_set:
                    file_row.folder_id = None

                if safe_name is not None and new_ext is not None:
                    file_row.filename = safe_name
                    file_row.extension = new_ext
                if visibility is not None:
                    file_row.visibility = visibility
                if validated_meta is not None:
                    file_row.metadata_json = validated_meta

                file_row.version = int(file_row.version) + 1
                file_row.updated_at = now
                await session.commit()
                meta = _to_file_metadata(file_row)
            return 200, meta.model_dump(mode="json")

        payload: dict[str, Any] = {
            "file_id": file_id,
            "filename": filename,
            "folder_id_set": folder_id_set,
            "folder_id": folder_id,
            "visibility": visibility,
            "metadata_json": metadata_json,
        }
        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="patch_files_id",
            key=idempotency_key,
            payload=payload,
            handler=_run,
            version_check=_check_version,
        )
        result = FileMetadata.model_validate(body)
        return result, f'"{result.version}"'

    async def _resolve_download_target(
        self,
        *,
        file_id: str,
        disposition: Disposition,
        version: int | None,
        owner_check: Principal | None,
    ) -> ContentDownloadTarget:
        async with self._session_factory() as session:
            record = await session.get(FileRecord, file_id)
            if record is None or record.scan_state == "purged":
                raise NotFoundError("File not found.", code="NOT_FOUND")
            if owner_check is not None:
                require_owner_or_permission(owner_check, record.owner_id)
            if record.deleted_at is not None:
                raise ConflictError("File has been deleted.", code="FILE_DELETED")
            _assert_downloadable_state(record.scan_state)

            object_key = record.object_key
            target_version = int(record.current_version)
            size_bytes = int(record.size_bytes)
            if version is not None and version != target_version:
                ver_row = await session.scalar(
                    select(FileVersionRecord).where(
                        FileVersionRecord.file_id == file_id,
                        FileVersionRecord.version_number == version,
                    )
                )
                if ver_row is None or ver_row.purged_at is not None:
                    raise NotFoundError("Requested file version not found.", code="NOT_FOUND")
                _assert_downloadable_state(ver_row.scan_state)
                object_key = ver_row.object_key
                target_version = int(ver_row.version_number)
                size_bytes = int(ver_row.size_bytes)

            content_type = record.detected_content_type or record.declared_content_type
            if disposition == "inline":
                _assert_safe_inline_mime(content_type)
            return ContentDownloadTarget(
                file_id=record.id,
                object_key=object_key,
                filename=record.filename,
                content_type=content_type,
                size_bytes=size_bytes,
                version=target_version,
                disposition=disposition,
            )

    async def create_download_url(
        self,
        principal: Principal,
        *,
        file_id: str,
        disposition: Disposition,
        version: int | None,
        idempotency_key: str,
    ) -> DownloadUrlResponse:
        """Issue short-lived download URL with disposition & clean scan gate."""

        async def _run() -> tuple[int, dict[str, Any]]:
            target = await self._resolve_download_target(
                file_id=file_id,
                disposition=disposition,
                version=version,
                owner_check=principal,
            )
            presigned = await self._adapter.create_presigned_get(
                file_id=target.file_id,
                version_id=target.version,
                object_key=target.object_key,
                filename=target.filename,
                content_type=target.content_type,
                size_bytes=target.size_bytes,
                disposition=target.disposition,
                expires_in=self._config.download_url_ttl_sec,
            )
            headers = dict(presigned.headers)
            headers.setdefault(
                "Content-Disposition",
                build_content_disposition(target.filename, disposition=target.disposition),
            )
            headers["X-Content-Type-Options"] = "nosniff"
            if target.disposition == "inline":
                headers["Content-Security-Policy"] = "sandbox"
            resp = DownloadUrlResponse(
                id=target.file_id,
                url=presigned.url,
                expires_at=presigned.expires_at,
                disposition=target.disposition,
                content_type=target.content_type,
                filename=target.filename,
                version=target.version,
                headers=headers,
            )
            return 200, resp.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_files_id_download_url",
            key=idempotency_key,
            payload={"file_id": file_id, "disposition": disposition, "version": version},
            handler=_run,
        )
        return DownloadUrlResponse.model_validate(body)

    async def prepare_content_download(
        self,
        principal: Principal,
        *,
        file_id: str,
        disposition: Disposition = "attachment",
        version: int | None = None,
    ) -> tuple[ContentDownloadTarget, int, dict[str, str]]:
        """Validate ownership/clean gate and compute hardened headers for content streaming."""
        target = await self._resolve_download_target(
            file_id=file_id,
            disposition=disposition,
            version=version,
            owner_check=principal,
        )
        stat = await self._adapter.stat_object(target.object_key)
        headers: dict[str, str] = {
            "Content-Type": target.content_type,
            "Content-Disposition": build_content_disposition(
                target.filename, disposition=target.disposition
            ),
            "X-Content-Type-Options": "nosniff",
            "Accept-Ranges": "bytes",
            "ETag": f'"{target.version}"',
        }
        if target.disposition == "inline":
            headers["Content-Security-Policy"] = "sandbox"
        return target, stat.size_bytes, headers


    async def handle_local_upload(
        self,
        *,
        token: str,
        content_length: str | None,
        stream: AsyncIterator[bytes],
        part_number: int | None = None,
        upload_id: str | None = None,
    ) -> LocalUploadResponse:
        """Verify HMAC token, DB pending_upload state, and stream object or multipart part."""
        if not isinstance(self._adapter, LocalFilesystemAdapter):
            raise NotFoundError("Local upload endpoint is not enabled.", code="NOT_FOUND")
        try:
            claims = self._adapter.verify_token(token, expected_mode="upload")
        except (InvalidUploadTokenError, PathTraversalError) as exc:
            raise ForbiddenError(
                "Invalid, expired, or wrong-mode upload token.",
                code="INVALID_UPLOAD_TOKEN",
            ) from exc

        is_multipart = part_number is not None or upload_id is not None
        if is_multipart and (part_number is None or not upload_id or not upload_id.strip()):
            raise ValidationAppError(
                "Both partNumber and uploadId query parameters are required for multipart upload.",
                code="INVALID_MULTIPART_PARAMS",
            )
        clean_upload_id = upload_id.strip() if upload_id is not None else None
        if part_number is not None and (
            isinstance(part_number, bool) or part_number < 1 or part_number > MULTIPART_MAX_PARTS
        ):
            raise ValidationAppError(
                f"partNumber must be between 1 and {MULTIPART_MAX_PARTS}.",
                code="INVALID_PART_NUMBER",
            )

        now = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            record = await session.get(FileRecord, claims.file_id)
            if record is None or record.scan_state == "purged" or record.deleted_at is not None:
                raise ForbiddenError(
                    "Upload token does not reference an active file.",
                    code="INVALID_UPLOAD_TOKEN",
                )
            if record.object_key != claims.object_key:
                raise ForbiddenError(
                    "Upload token object key does not match active file record.",
                    code="INVALID_UPLOAD_TOKEN",
                )
            if record.scan_state != "pending_upload":
                raise ConflictError(
                    "Upload token has already been consumed or file is no longer pending upload.",
                    code="UPLOAD_TOKEN_CONSUMED",
                )
            if record.upload_expires_at is None or ensure_utc(record.upload_expires_at) <= now:
                raise ForbiddenError(
                    "Upload token has expired.",
                    code="INVALID_UPLOAD_TOKEN",
                )
            record_multipart_upload_id = record.multipart_upload_id

        if is_multipart:
            assert part_number is not None and clean_upload_id is not None
            if (
                not record_multipart_upload_id
                or not hmac.compare_digest(
                    record_multipart_upload_id.encode("utf-8"),
                    clean_upload_id.encode("utf-8"),
                )
            ):
                raise ForbiddenError(
                    "Upload token multipart uploadId does not match active file record.",
                    code="INVALID_UPLOAD_TOKEN",
                )
            version_claim = str(claims.version_id)
            version_parts = version_claim.split(":")
            if (
                len(version_parts) != 3
                or not hmac.compare_digest(
                    version_parts[1].encode("utf-8"),
                    clean_upload_id.encode("utf-8"),
                )
                or version_parts[2] != str(part_number)
            ):
                raise ForbiddenError(
                    "Upload token does not match requested multipart part.",
                    code="INVALID_UPLOAD_TOKEN",
                )

        if content_length is not None and content_length.strip():
            try:
                declared_len = int(content_length.strip())
            except ValueError as exc:
                raise ValidationAppError("Invalid Content-Length header.") from exc
            if declared_len < 0:
                raise ValidationAppError("Content-Length must be non-negative.")
            if declared_len > claims.max_bytes:
                raise AppError(
                    f"Upload payload ({declared_len} bytes) exceeds signed max_bytes "
                    f"({claims.max_bytes}).",
                    status_code=413,
                    code="PAYLOAD_TOO_LARGE",
                )

        if is_multipart:
            assert part_number is not None and clean_upload_id is not None
            buf = bytearray()
            async for chunk in stream:
                if not chunk:
                    continue
                if len(buf) + len(chunk) > claims.max_bytes:
                    raise AppError(
                        f"Upload stream exceeded signed max_bytes ({claims.max_bytes}).",
                        status_code=413,
                        code="PAYLOAD_TOO_LARGE",
                    )
                buf.extend(chunk)
            if len(buf) < 1:
                raise ValidationAppError("Upload body must be >= 1 byte.", code="INVALID_SIZE")
            try:
                part = await self._adapter.write_part(
                    upload_id=clean_upload_id,
                    part_number=part_number,
                    data=bytes(buf),
                )
            except MultipartConstraintError as exc:
                raise ValidationAppError(str(exc), code="INVALID_MULTIPART_PARAMS") from exc
            except ObjectNotFoundError as exc:
                raise NotFoundError(str(exc), code="NOT_FOUND") from exc
            except PathTraversalError as exc:
                raise ForbiddenError(
                    "Invalid upload target path.",
                    code="INVALID_UPLOAD_TOKEN",
                ) from exc
            return LocalUploadResponse(
                ok=True,
                file_id=claims.file_id,
                size_bytes=part.size_bytes,
                sha256=part.etag,
            )

        try:
            stat = await self._adapter.write_stream(
                claims.object_key,
                stream,
                max_bytes=claims.max_bytes,
            )
        except StoragePayloadTooLargeError as exc:
            raise AppError(
                f"Upload stream exceeded signed max_bytes ({claims.max_bytes}).",
                status_code=413,
                code="PAYLOAD_TOO_LARGE",
            ) from exc
        except PathTraversalError as exc:
            raise ForbiddenError(
                "Invalid upload target path.",
                code="INVALID_UPLOAD_TOKEN",
            ) from exc

        if stat.size_bytes < 1:
            with contextlib.suppress(StorageError):
                await self._adapter.delete_object(claims.object_key)
            raise ValidationAppError("Upload body must be >= 1 byte.", code="INVALID_SIZE")

        return LocalUploadResponse(
            ok=True,
            file_id=claims.file_id,
            size_bytes=stat.size_bytes,
            sha256=stat.sha256 or "",
        )

    async def list_folders(
        self,
        principal: Principal,
        *,
        parent_id: str | None = None,
        cursor: str | None = None,
        limit: int | None = DEFAULT_PAGE_LIMIT,
    ) -> FolderPage:
        """List active folders owned by the caller using (created_at, id) keyset cursors."""
        stmt: Select[Any] = select(FileFolderRecord).where(
            FileFolderRecord.owner_id == principal.user_id,
            FileFolderRecord.deleted_at.is_(None),
        )
        if parent_id is not None:
            stmt = stmt.where(FileFolderRecord.parent_id == parent_id)
        paginated_stmt, eff_limit = apply_keyset_pagination(
            stmt,
            created_at_col=FileFolderRecord.created_at,
            id_col=FileFolderRecord.id,
            cursor=cursor,
            limit=limit,
            default_limit=DEFAULT_PAGE_LIMIT,
            max_limit=MAX_PAGE_LIMIT,
            descending=True,
        )
        async with self._session_factory() as session:
            rows = list((await session.scalars(paginated_stmt)).all())
        items, next_cursor, has_more = build_cursor_page(
            rows, limit=eff_limit, key_getter=lambda r: (r.created_at, r.id)
        )
        return FolderPage(
            items=[_to_folder_response(r) for r in items],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def create_folder(
        self,
        principal: Principal,
        *,
        name: str,
        parent_id: str | None,
        idempotency_key: str,
    ) -> tuple[FolderResponse, str]:
        """Create a folder enforcing depth <= 10 and dialect-safe uniqueness."""

        async def _run() -> tuple[int, dict[str, Any]]:
            safe_name = _validate_folder_name(name)
            now = ensure_utc(self._clock.now())
            folder_id = uuid.uuid4().hex
            async with self._session_factory() as session:
                if parent_id is not None:
                    parent = await session.get(FileFolderRecord, parent_id)
                    if parent is None or parent.deleted_at is not None:
                        raise NotFoundError("Parent folder not found.", code="NOT_FOUND")
                    require_owner_or_permission(principal, parent.owner_id)
                    depth = int(parent.depth) + 1
                    if depth > MAX_FOLDER_DEPTH:
                        raise ValidationAppError(
                            f"Maximum folder depth ({MAX_FOLDER_DEPTH}) exceeded.",
                            code="MAX_FOLDER_DEPTH_EXCEEDED",
                        )
                    path = f"{parent.materialized_path}{folder_id}/"
                else:
                    depth = 0
                    path = f"/{folder_id}/"

                record = FileFolderRecord(
                    id=folder_id,
                    owner_id=principal.user_id,
                    parent_id=parent_id,
                    namespace=self._config.namespace,
                    name=safe_name,
                    materialized_path=path,
                    depth=depth,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(record)
                try:
                    await session.commit()
                except IntegrityError as exc:
                    await session.rollback()
                    raise ConflictError(
                        "A folder with this name already exists in the destination.",
                        code="FOLDER_EXISTS",
                    ) from exc
                resp = _to_folder_response(record)
            return 201, resp.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_files_folders",
            key=idempotency_key,
            payload={"name": name, "parent_id": parent_id},
            handler=_run,
        )
        folder = FolderResponse.model_validate(body)
        return folder, f'"{folder.version}"'

    async def patch_folder(
        self,
        principal: Principal,
        *,
        folder_id: str,
        name: str | None,
        parent_id: str | None,
        parent_id_set: bool,
        if_match: str | None,
        idempotency_key: str | None = None,
    ) -> tuple[FolderResponse, str]:
        """Rename or move a folder with If-Match, cycle detection, and depth <= 10."""
        expected_holder: list[int] = []

        async def _check_version() -> None:
            expected = _parse_int_etag(if_match)
            async with self._session_factory() as session:
                row = await session.get(FileFolderRecord, folder_id)
                if row is None or row.deleted_at is not None:
                    raise NotFoundError("Folder not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, row.owner_id)
                if int(row.version) != expected:
                    raise AppError(
                        f"Stale ETag for folder '{folder_id}': "
                        f"expected {row.version}, got {expected}.",
                        status_code=412,
                        code="PRECONDITION_FAILED",
                    )
            expected_holder.append(expected)

        async def _run() -> tuple[int, dict[str, Any]]:
            safe_name = _validate_folder_name(name) if name is not None else None
            expected = expected_holder[0]
            now = ensure_utc(self._clock.now())
            async with self._session_factory() as session:
                folder = await session.get(FileFolderRecord, folder_id)
                if folder is None or folder.deleted_at is not None:
                    raise NotFoundError("Folder not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, folder.owner_id)
                if int(folder.version) != expected:
                    raise AppError(
                        f"Stale ETag for folder '{folder_id}'.",
                        status_code=412,
                        code="PRECONDITION_FAILED",
                    )

                old_path = folder.materialized_path
                old_depth = int(folder.depth)
                if parent_id_set and parent_id != folder.parent_id:
                    if parent_id is None:
                        new_depth = 0
                        new_path = f"/{folder.id}/"
                    else:
                        if parent_id == folder.id:
                            raise ConflictError(
                                "Cannot move a folder into itself.",
                                code="FOLDER_CYCLE",
                            )
                        new_parent = await session.get(FileFolderRecord, parent_id)
                        if new_parent is None or new_parent.deleted_at is not None:
                            raise NotFoundError("Target parent folder not found.", code="NOT_FOUND")
                        require_owner_or_permission(principal, new_parent.owner_id)
                        # Materialized path prefix check + parent-chain cycle defense.
                        if new_parent.materialized_path.startswith(old_path):
                            raise ConflictError(
                                "Cannot move a folder into its own descendant.",
                                code="FOLDER_CYCLE",
                            )
                        cursor_id = new_parent.parent_id
                        seen: set[str] = {new_parent.id}
                        while cursor_id is not None:
                            if cursor_id == folder.id or cursor_id in seen:
                                raise ConflictError(
                                    "Cannot move a folder into its own descendant.",
                                    code="FOLDER_CYCLE",
                                )
                            seen.add(cursor_id)
                            anc = await session.get(FileFolderRecord, cursor_id)
                            cursor_id = anc.parent_id if anc is not None else None
                        new_depth = int(new_parent.depth) + 1
                        new_path = f"{new_parent.materialized_path}{folder.id}/"

                    # Ensure moved subtree never exceeds MAX_FOLDER_DEPTH.
                    desc_prefix = f"{_escape_like(old_path)}%"
                    descendants = list(
                        (
                            await session.scalars(
                                select(FileFolderRecord).where(
                                    FileFolderRecord.owner_id == folder.owner_id,
                                    FileFolderRecord.deleted_at.is_(None),
                                    FileFolderRecord.materialized_path.like(
                                        desc_prefix, escape="\\"
                                    ),
                                    FileFolderRecord.id != folder.id,
                                )
                            )
                        ).all()
                    )
                    max_rel_depth = max(
                        ((int(d.depth) - old_depth) for d in descendants),
                        default=0,
                    )
                    if new_depth + max_rel_depth > MAX_FOLDER_DEPTH:
                        raise ValidationAppError(
                            f"Moving folder would exceed maximum depth ({MAX_FOLDER_DEPTH}).",
                            code="MAX_FOLDER_DEPTH_EXCEEDED",
                        )
                    depth_delta = new_depth - old_depth
                    folder.parent_id = parent_id
                    folder.depth = new_depth
                    folder.materialized_path = new_path
                    for desc in descendants:
                        suffix = desc.materialized_path[len(old_path) :]
                        desc.materialized_path = f"{new_path}{suffix}"
                        desc.depth = int(desc.depth) + depth_delta
                        desc.version = int(desc.version) + 1
                        desc.updated_at = now

                if safe_name is not None:
                    folder.name = safe_name
                folder.version = int(folder.version) + 1
                folder.updated_at = now
                try:
                    await session.commit()
                except IntegrityError as exc:
                    await session.rollback()
                    raise ConflictError(
                        "A folder with this name already exists in the destination.",
                        code="FOLDER_EXISTS",
                    ) from exc
                resp = _to_folder_response(folder)
            return 200, resp.model_dump(mode="json")

        if idempotency_key is not None and idempotency_key.strip():
            _status, body, _replayed = await self._idempotency.execute_with_idempotency(
                principal=principal.user_id,
                operation="patch_files_folders_id",
                key=idempotency_key,
                payload={
                    "folder_id": folder_id,
                    "name": name,
                    "parent_id_set": parent_id_set,
                    "parent_id": parent_id,
                },
                handler=_run,
                version_check=_check_version,
            )
            folder_resp = FolderResponse.model_validate(body)
        else:
            await _check_version()
            _status, body = await _run()
            folder_resp = FolderResponse.model_validate(body)
        return folder_resp, f'"{folder_resp.version}"'

    async def delete_folder(
        self,
        principal: Principal,
        *,
        folder_id: str,
        idempotency_key: str,
    ) -> Ok:
        """Soft-delete a folder and any active descendant folders."""

        async def _run() -> tuple[int, dict[str, Any]]:
            now = ensure_utc(self._clock.now())
            async with self._session_factory() as session:
                folder = await session.get(FileFolderRecord, folder_id)
                if folder is None:
                    raise NotFoundError("Folder not found.", code="NOT_FOUND")
                require_owner_or_permission(principal, folder.owner_id)
                if folder.deleted_at is None:
                    desc_prefix = f"{_escape_like(folder.materialized_path)}%"
                    await session.execute(
                        update(FileFolderRecord)
                        .where(
                            FileFolderRecord.owner_id == folder.owner_id,
                            FileFolderRecord.deleted_at.is_(None),
                            or_(
                                FileFolderRecord.id == folder.id,
                                FileFolderRecord.materialized_path.like(
                                    desc_prefix, escape="\\"
                                ),
                            ),
                        )
                        .values(
                            deleted_at=now,
                            version=FileFolderRecord.version + 1,
                            updated_at=now,
                        )
                    )
                    await session.commit()
            return 200, Ok(ok=True).model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="delete_files_folders_id",
            key=idempotency_key,
            payload={"folder_id": folder_id},
            handler=_run,
        )
        return Ok.model_validate(body)

    async def get_user_quota(self, principal: Principal) -> QuotaResponse:
        """Return storage quota snapshot for the authenticated user."""
        async with self._session_factory() as session:
            row = await session.get(StorageQuotaRecord, ("user", principal.user_id))
        if row is None:
            return QuotaResponse(
                used_bytes=0,
                reserved_bytes=0,
                soft_limit_bytes=self._config.default_soft_quota_bytes,
                hard_limit_bytes=self._config.default_hard_quota_bytes,
                used_file_count=0,
                max_file_count=self._config.default_max_file_count,
            )
        return QuotaResponse(
            used_bytes=int(row.used_bytes),
            reserved_bytes=int(row.reserved_bytes),
            soft_limit_bytes=int(row.soft_limit_bytes),
            hard_limit_bytes=int(row.hard_limit_bytes),
            used_file_count=int(row.used_file_count),
            max_file_count=int(row.max_file_count) if row.max_file_count is not None else None,
        )


    async def admin_list_files(
        self,
        *,
        owner_id: str | None = None,
        scan_state: str | None = None,
        q: str | None = None,
        trashed: bool | None = None,
        cursor: str | None = None,
        limit: int | None = DEFAULT_PAGE_LIMIT,
    ) -> FileMetadataPage:
        """Admin metadata-only cursor-paginated listing of all files."""
        stmt: Select[Any] = select(FileRecord)
        if owner_id is not None and owner_id.strip():
            stmt = stmt.where(FileRecord.owner_id == owner_id.strip())
        if scan_state is not None:
            if scan_state not in VALID_SCAN_STATES:
                raise ValidationAppError(f"Unknown scan_state filter: {scan_state!r}.")
            stmt = stmt.where(FileRecord.scan_state == scan_state)
        if trashed is True:
            stmt = stmt.where(FileRecord.deleted_at.is_not(None))
        elif trashed is False:
            stmt = stmt.where(FileRecord.deleted_at.is_(None))
        if q is not None and q.strip():
            escaped = f"%{_escape_like(q.strip().lower())}%"
            stmt = stmt.where(func.lower(FileRecord.filename).like(escaped, escape="\\"))

        paginated_stmt, eff_limit = apply_keyset_pagination(
            stmt,
            created_at_col=FileRecord.created_at,
            id_col=FileRecord.id,
            cursor=cursor,
            limit=limit,
            default_limit=DEFAULT_PAGE_LIMIT,
            max_limit=MAX_PAGE_LIMIT,
            descending=True,
        )
        async with self._session_factory() as session:
            rows = list((await session.scalars(paginated_stmt)).all())
        items, next_cursor, has_more = build_cursor_page(
            rows, limit=eff_limit, key_getter=lambda r: (r.created_at, r.id)
        )
        return FileMetadataPage(
            items=[_to_file_metadata(r) for r in items],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def admin_list_quarantine(
        self,
        *,
        scan_state: str | None = None,
        cursor: str | None = None,
        limit: int | None = DEFAULT_PAGE_LIMIT,
    ) -> FileMetadataPage:
        """Admin queue listing files in quarantined or scan_failed states."""
        stmt: Select[Any] = select(FileRecord)
        if scan_state is not None:
            if scan_state not in ("quarantined", "scan_failed"):
                raise ValidationAppError(
                    "Quarantine filter scan_state must be 'quarantined' or 'scan_failed'."
                )
            stmt = stmt.where(FileRecord.scan_state == scan_state)
        else:
            stmt = stmt.where(FileRecord.scan_state.in_(("quarantined", "scan_failed")))

        paginated_stmt, eff_limit = apply_keyset_pagination(
            stmt,
            created_at_col=FileRecord.created_at,
            id_col=FileRecord.id,
            cursor=cursor,
            limit=limit,
            default_limit=DEFAULT_PAGE_LIMIT,
            max_limit=MAX_PAGE_LIMIT,
            descending=True,
        )
        async with self._session_factory() as session:
            rows = list((await session.scalars(paginated_stmt)).all())
        items, next_cursor, has_more = build_cursor_page(
            rows, limit=eff_limit, key_getter=lambda r: (r.created_at, r.id)
        )
        return FileMetadataPage(
            items=[_to_file_metadata(r) for r in items],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def admin_quarantine_decision(
        self,
        principal: Principal,
        *,
        file_id: str,
        decision: QuarantineDecision,
        reason: str,
        code: str,
        idempotency_key: str,
    ) -> QuarantineDecisionResponse:
        """Release (requires fresh re-scan pass outside DB TX) or purge a quarantined file."""
        clean_reason = reason.strip()
        if len(clean_reason) < 3:
            raise ValidationAppError("Audit reason must be at least 3 characters.")

        async def _run() -> tuple[int, dict[str, Any]]:
            await self._verify_fresh_mfa(
                principal, code, action="admin.file_quarantine_mfa_check"
            )
            async with self._session_factory() as session:
                record = await session.get(FileRecord, file_id)
                if record is None or record.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                if record.scan_state not in ("quarantined", "scan_failed"):
                    raise ConflictError(
                        f"File is not in quarantine (state: {record.scan_state}).",
                        code="INVALID_FILE_STATE",
                    )
                if decision == "purge" and record.legal_hold:
                    await self._audit_event(
                        actor_id=principal.user_id,
                        action="admin.file_quarantine_purge_denied",
                        resource_type="file",
                        resource_id=file_id,
                        outcome="denied",
                        reason="legal_hold_active",
                        session=session,
                    )
                    await session.commit()
                    raise ConflictError(
                        "File is under legal hold and cannot be purged.",
                        code="LEGAL_HOLD_ACTIVE",
                    )
                snapshot = _FileSnapshot(
                    file_id=record.id,
                    owner_id=record.owner_id,
                    object_key=record.object_key,
                    filename=record.filename,
                    declared_content_type=record.declared_content_type,
                    expected_size=int(record.size_bytes),
                    current_version=int(record.current_version),
                    scan_state=record.scan_state,
                    version=int(record.version),
                )

            if decision == "release":
                # SC-03: Mandatory fresh re-scan pass strictly outside open DB transactions.
                try:
                    outcome = await self._inspect_object_outside_tx(snapshot)
                except ObjectNotFoundError as exc:
                    raise ConflictError(
                        "Quarantined object not found in storage.",
                        code="UPLOAD_NOT_FOUND",
                    ) from exc

                if outcome.failure_reason is not None:
                    async with self._session_factory() as session:
                        await self._audit_event(
                            actor_id=principal.user_id,
                            action="admin.file_quarantine_release_denied",
                            resource_type="file",
                            resource_id=file_id,
                            outcome="denied",
                            reason=outcome.failure_reason,
                            metadata={"admin_reason": clean_reason},
                            session=session,
                        )
                        await session.commit()
                    raise ValidationAppError(
                        f"Re-scan failed content verification ({outcome.failure_reason}); "
                        "release rejected.",
                        code=outcome.failure_code or "RESCAN_FAILED",
                    )

                assert outcome.scan_result is not None
                if outcome.scan_result.verdict != "clean":
                    now = ensure_utc(self._clock.now())
                    async with self._session_factory() as session:
                        file_row = await lock_file_for_update(session, file_id)
                        if file_row is not None and file_row.scan_state in (
                            "quarantined",
                            "scan_failed",
                        ):
                            file_row.scan_state = outcome.scan_result.verdict
                            file_row.version = int(file_row.version) + 1
                            file_row.updated_at = now
                            await session.execute(
                                update(FileVersionRecord)
                                .where(
                                    FileVersionRecord.file_id == file_id,
                                    FileVersionRecord.version_number == snapshot.current_version,
                                )
                                .values(scan_state=outcome.scan_result.verdict)
                            )
                        await self._audit_event(
                            actor_id=principal.user_id,
                            action="admin.file_quarantine_release_denied",
                            resource_type="file",
                            resource_id=file_id,
                            outcome="denied",
                            reason=f"rescan_{outcome.scan_result.verdict}",
                            metadata={
                                "admin_reason": clean_reason,
                                "signature": outcome.scan_result.signature or "",
                            },
                            session=session,
                        )
                        await session.commit()
                    raise AppError(
                        f"Fresh re-scan returned '{outcome.scan_result.verdict}'; release blocked.",
                        status_code=423,
                        code="RESCAN_FAILED",
                    )

                now = ensure_utc(self._clock.now())
                async with self._session_factory() as session:
                    file_row = await lock_file_for_update(session, file_id)
                    if file_row is None or file_row.scan_state not in (
                        "quarantined",
                        "scan_failed",
                    ):
                        raise ConflictError(
                            "File state changed concurrently during quarantine release.",
                            code="CONCURRENT_STATE_CHANGE",
                        )
                    next_version = int(file_row.version) + 1
                    file_row.scan_state = "clean"
                    file_row.detected_content_type = outcome.detected_mime
                    file_row.sha256 = outcome.sha256_hex
                    file_row.size_bytes = outcome.total_bytes
                    file_row.version = next_version
                    file_row.updated_at = now
                    await session.execute(
                        update(FileVersionRecord)
                        .where(
                            FileVersionRecord.file_id == file_id,
                            FileVersionRecord.version_number == snapshot.current_version,
                        )
                        .values(
                            scan_state="clean",
                            sha256=outcome.sha256_hex,
                            size_bytes=outcome.total_bytes,
                        )
                    )
                    await publish_file_event(
                        self._outbox,
                        session,
                        topic="file.scanned",
                        file_id=file_id,
                        data={
                            "file_id": file_id,
                            "owner_id": file_row.owner_id,
                            "verdict": "clean",
                            "rescan": True,
                            "engine": outcome.scan_result.engine,
                        },
                        version=next_version,
                        occurred_at=now,
                    )
                    await self._audit_event(
                        actor_id=principal.user_id,
                        action="admin.file_quarantine_released",
                        resource_type="file",
                        resource_id=file_id,
                        outcome="success",
                        reason=clean_reason,
                        metadata={"rescan_verdict": "clean"},
                        session=session,
                    )
                    await session.commit()
                resp = QuarantineDecisionResponse(
                    file_id=file_id,
                    decision="release",
                    scan_state="clean",
                    rescan_verdict="clean",
                    released_bytes=0,
                )
                return 200, resp.model_dump(mode="json")

            # decision == "purge": lock files -> storage_quotas (SC-03).
            now = ensure_utc(self._clock.now())
            object_keys: list[str] = []
            async with self._session_factory() as session:
                file_row = await lock_file_for_update(session, file_id)
                if file_row is None or file_row.scan_state == "purged":
                    raise NotFoundError("File not found.", code="NOT_FOUND")
                if file_row.scan_state not in ("quarantined", "scan_failed"):
                    raise ConflictError(
                        f"File is not in quarantine (state: {file_row.scan_state}).",
                        code="INVALID_FILE_STATE",
                    )
                if file_row.legal_hold:
                    raise ConflictError(
                        "File is under legal hold and cannot be purged.",
                        code="LEGAL_HOLD_ACTIVE",
                    )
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
                bytes_to_release = sum(int(v.size_bytes) for v in versions)
                object_keys = [v.object_key for v in versions] or [file_row.object_key]
                if self._config.include_heavy_derivatives_in_quota:
                    deriv_sum = await session.scalar(
                        select(func.coalesce(func.sum(FileDerivativeRecord.size_bytes), 0)).where(
                            FileDerivativeRecord.file_id == file_id,
                            FileDerivativeRecord.is_heavy.is_(True),
                            FileDerivativeRecord.status == "ready",
                        )
                    )
                    bytes_to_release += int(deriv_sum or 0)
                await session.execute(
                    update(FileVersionRecord)
                    .where(
                        FileVersionRecord.file_id == file_id,
                        FileVersionRecord.purged_at.is_(None),
                    )
                    .values(scan_state="purged", purged_at=now)
                )
                next_version = int(file_row.version) + 1
                file_row.scan_state = "purged"
                file_row.deleted_at = file_row.deleted_at or now
                file_row.version = next_version
                file_row.updated_at = now
                released_bytes = await _release_used_quota(
                    session,
                    scope_type="user",
                    scope_id=file_row.owner_id,
                    used_bytes=bytes_to_release,
                    release_file_count=1,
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
                        "reason": "admin_quarantine_purge",
                        "released_bytes": released_bytes,
                    },
                    version=next_version,
                    occurred_at=now,
                )
                await self._audit_event(
                    actor_id=principal.user_id,
                    action="admin.file_quarantine_purged",
                    resource_type="file",
                    resource_id=file_id,
                    outcome="success",
                    reason=clean_reason,
                    metadata={"released_bytes": str(released_bytes)},
                    session=session,
                )
                await session.commit()

            for key in object_keys:
                with contextlib.suppress(StorageError):
                    await self._adapter.delete_object(key)

            resp = QuarantineDecisionResponse(
                file_id=file_id,
                decision="purge",
                scan_state="purged",
                released_bytes=released_bytes,
            )
            return 200, resp.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_admin_files_id_quarantine_decision",
            key=idempotency_key,
            payload={
                "file_id": file_id,
                "decision": decision,
                "reason": clean_reason,
                "code": code,
            },
            handler=_run,
        )
        return QuarantineDecisionResponse.model_validate(body)


    async def admin_list_quotas(
        self,
        *,
        scope_type: QuotaScopeType | None = None,
        limit: int | None = DEFAULT_PAGE_LIMIT,
    ) -> tuple[AdminQuotaPage, str]:
        """List storage quota rows with strong ETags for concurrency-safe updates."""
        eff_limit = min(max(1, limit or DEFAULT_PAGE_LIMIT), MAX_PAGE_LIMIT)
        stmt = select(StorageQuotaRecord).order_by(
            StorageQuotaRecord.scope_type.asc(),
            StorageQuotaRecord.scope_id.asc(),
        )
        if scope_type is not None:
            stmt = stmt.where(StorageQuotaRecord.scope_type == scope_type)
        stmt = stmt.limit(eff_limit + 1)
        async with self._session_factory() as session:
            rows = list((await session.scalars(stmt)).all())
        has_more = len(rows) > eff_limit
        items = [_to_admin_quota_item(r) for r in rows[:eff_limit]]
        digest_src = "|".join(f"{i.scope_type}:{i.scope_id}:{i.etag}" for i in items)
        collection_etag = f'"{hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:16]}"'
        return AdminQuotaPage(items=items, next_cursor=None, has_more=has_more), collection_etag

    async def admin_update_quota(
        self,
        principal: Principal,
        *,
        scope_type: QuotaScopeType,
        scope_id: str,
        soft_limit_bytes: int,
        hard_limit_bytes: int,
        max_file_count: int | None,
        if_match: str | None,
        idempotency_key: str,
    ) -> tuple[AdminQuotaItem, str]:
        """Update (or create with If-Match: \"0\") a storage quota row with audit logging."""
        clean_scope_id = scope_id.strip()
        if not clean_scope_id:
            raise ValidationAppError("scope_id must be non-empty.")
        if soft_limit_bytes > hard_limit_bytes:
            raise ValidationAppError("soft_limit_bytes must be <= hard_limit_bytes.")

        is_create_holder: list[bool] = []
        matched_etag_holder: list[str] = []

        async def _check_precondition() -> None:
            provided = _parse_quota_etag(if_match)
            async with self._session_factory() as session:
                row = await session.get(StorageQuotaRecord, (scope_type, clean_scope_id))
                if row is None:
                    if provided != '"0"':
                        raise NotFoundError(
                            f"Quota '{scope_type}:{clean_scope_id}' not found.",
                            code="NOT_FOUND",
                        )
                    is_create_holder.append(True)
                    matched_etag_holder.append(provided)
                    return
                current_etag = compute_quota_etag(row)
                if provided != current_etag:
                    raise AppError(
                        f"Stale ETag for quota '{scope_type}:{clean_scope_id}'.",
                        status_code=412,
                        code="PRECONDITION_FAILED",
                    )
                is_create_holder.append(False)
                matched_etag_holder.append(current_etag)

        async def _run() -> tuple[int, dict[str, Any]]:
            now = ensure_utc(self._clock.now())
            is_create = is_create_holder[0]
            expected_etag = matched_etag_holder[0]
            async with self._session_factory() as session:
                if is_create:
                    row = StorageQuotaRecord(
                        scope_type=scope_type,
                        scope_id=clean_scope_id,
                        soft_limit_bytes=soft_limit_bytes,
                        hard_limit_bytes=hard_limit_bytes,
                        used_bytes=0,
                        reserved_bytes=0,
                        max_file_count=max_file_count,
                        used_file_count=0,
                        updated_at=now,
                    )
                    session.add(row)
                    try:
                        await session.flush()
                    except IntegrityError as exc:
                        await session.rollback()
                        raise AppError(
                            "Concurrent quota creation detected.",
                            status_code=412,
                            code="PRECONDITION_FAILED",
                        ) from exc
                    before_soft: int | None = None
                    before_hard: int | None = None
                else:
                    row_opt = await lock_quota_for_update(session, scope_type, clean_scope_id)
                    if row_opt is None:
                        raise NotFoundError("Quota not found.", code="NOT_FOUND")
                    if compute_quota_etag(row_opt) != expected_etag:
                        raise AppError(
                            f"Stale ETag for quota '{scope_type}:{clean_scope_id}'.",
                            status_code=412,
                            code="PRECONDITION_FAILED",
                        )
                    before_soft = int(row_opt.soft_limit_bytes)
                    before_hard = int(row_opt.hard_limit_bytes)
                    row_opt.soft_limit_bytes = soft_limit_bytes
                    row_opt.hard_limit_bytes = hard_limit_bytes
                    row_opt.max_file_count = max_file_count
                    row_opt.updated_at = now
                    row = row_opt

                await self._audit_event(
                    actor_id=principal.user_id,
                    action="admin.storage_quota_updated",
                    resource_type="storage_quota",
                    resource_id=f"{scope_type}:{clean_scope_id}",
                    outcome="success",
                    metadata={
                        "before_soft": before_soft,
                        "before_hard": before_hard,
                        "after_soft": soft_limit_bytes,
                        "after_hard": hard_limit_bytes,
                        "max_file_count": max_file_count,
                    },
                    session=session,
                )
                await session.commit()
                item = _to_admin_quota_item(row)
            return 200, item.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="put_admin_storage_quotas_scope_id",
            key=idempotency_key,
            payload={
                "scope_type": scope_type,
                "scope_id": clean_scope_id,
                "soft_limit_bytes": soft_limit_bytes,
                "hard_limit_bytes": hard_limit_bytes,
                "max_file_count": max_file_count,
            },
            handler=_run,
            version_check=_check_precondition,
        )
        item_model = AdminQuotaItem.model_validate(body)
        return item_model, item_model.etag

    async def admin_storage_usage(self) -> StorageUsageResponse:
        """Return aggregate storage metrics across files and storage_quotas."""
        async with self._session_factory() as session:
            total_files = int((await session.scalar(select(func.count(FileRecord.id)))) or 0)
            active_files = int(
                (
                    await session.scalar(
                        select(func.count(FileRecord.id)).where(
                            FileRecord.deleted_at.is_(None),
                            FileRecord.scan_state.notin_(("purged", "expired")),
                        )
                    )
                )
                or 0
            )
            trashed_files = int(
                (
                    await session.scalar(
                        select(func.count(FileRecord.id)).where(
                            FileRecord.deleted_at.is_not(None),
                            FileRecord.scan_state != "purged",
                        )
                    )
                )
                or 0
            )
            used_sum = int(
                (
                    await session.scalar(
                        select(func.coalesce(func.sum(StorageQuotaRecord.used_bytes), 0))
                    )
                )
                or 0
            )
            reserved_sum = int(
                (
                    await session.scalar(
                        select(func.coalesce(func.sum(StorageQuotaRecord.reserved_bytes), 0))
                    )
                )
                or 0
            )
            counts_rows = (
                await session.execute(
                    select(FileRecord.scan_state, func.count(FileRecord.id)).group_by(
                        FileRecord.scan_state
                    )
                )
            ).all()
            state_counts = {str(state): int(cnt) for state, cnt in counts_rows}

        return StorageUsageResponse(
            total_files=total_files,
            active_files=active_files,
            trashed_files=trashed_files,
            total_used_bytes=used_sum,
            total_reserved_bytes=reserved_sum,
            pending_upload_count=state_counts.get("pending_upload", 0),
            orphan_expired_count=state_counts.get("expired", 0),
            quarantined_count=state_counts.get("quarantined", 0),
            scan_failed_count=state_counts.get("scan_failed", 0),
            purged_count=state_counts.get("purged", 0),
        )

    async def internal_create_download_url(
        self,
        service_principal: ServicePrincipal,
        *,
        file_id: str,
        disposition: Disposition,
        version: int | None,
        idempotency_key: str,
    ) -> DownloadUrlResponse:
        """Issue service-to-service download URL strictly for clean, non-deleted files."""

        async def _run() -> tuple[int, dict[str, Any]]:
            target = await self._resolve_download_target(
                file_id=file_id,
                disposition=disposition,
                version=version,
                owner_check=None,
            )
            presigned = await self._adapter.create_presigned_get(
                file_id=target.file_id,
                version_id=target.version,
                object_key=target.object_key,
                filename=target.filename,
                content_type=target.content_type,
                size_bytes=target.size_bytes,
                disposition=target.disposition,
                expires_in=self._config.download_url_ttl_sec,
            )
            headers = dict(presigned.headers)
            headers.setdefault(
                "Content-Disposition",
                build_content_disposition(target.filename, disposition=target.disposition),
            )
            headers["X-Content-Type-Options"] = "nosniff"
            if target.disposition == "inline":
                headers["Content-Security-Policy"] = "sandbox"
            resp = DownloadUrlResponse(
                id=target.file_id,
                url=presigned.url,
                expires_at=presigned.expires_at,
                disposition=target.disposition,
                content_type=target.content_type,
                filename=target.filename,
                version=target.version,
                headers=headers,
            )
            return 200, resp.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=f"service:{service_principal.service_id}",
            operation="post_internal_files_id_download_url",
            key=idempotency_key,
            payload={"file_id": file_id, "disposition": disposition, "version": version},
            handler=_run,
        )
        return DownloadUrlResponse.model_validate(body)

    async def internal_get_metadata(self, *, file_id: str) -> InternalFileMetadata:
        """Return internal metadata including sha256, scan_state, and acl_scope."""
        async with self._session_factory() as session:
            row = await session.get(FileRecord, file_id)
            if row is None or row.scan_state == "purged":
                raise NotFoundError("File not found.", code="NOT_FOUND")
            vis = cast(Visibility, row.visibility)
            return InternalFileMetadata(
                id=row.id,
                owner_id=row.owner_id,
                folder_id=row.folder_id,
                namespace=row.namespace,
                filename=row.filename,
                content_type=row.detected_content_type or row.declared_content_type,
                size_bytes=int(row.size_bytes),
                sha256=row.sha256,
                scan_state=cast(ScanState, row.scan_state),
                visibility=vis,
                acl_scope=vis,
                current_version=int(row.current_version),
                legal_hold=bool(row.legal_hold),
                retention_until=row.retention_until,
                version=int(row.version),
                deleted_at=row.deleted_at,
                created_at=row.created_at,
                updated_at=row.updated_at,
            )

    async def internal_create_from_artifact(
        self,
        service_principal: ServicePrincipal,
        *,
        owner_id: str,
        filename: str,
        content_type: str,
        content_base64: str,
        folder_id: str | None,
        namespace: str | None,
        visibility: Visibility,
        metadata_json: dict[str, Any],
        idempotency_key: str,
    ) -> FileMetadata:
        """Persist a service-generated artifact with atomic quota reserve+commit and events."""

        async def _run() -> tuple[int, dict[str, Any]]:
            try:
                raw_bytes = base64.b64decode(content_base64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValidationAppError("content_base64 is not valid base64.") from exc
            try:
                validated_size = validate_file_size(
                    len(raw_bytes), max_bytes=self._config.max_file_size_bytes
                )
                safe_filename = sanitize_filename(filename)
                extension = validate_safe_extension(safe_filename)
                normalized_ct = validate_declared_mime(
                    content_type,
                    filename=safe_filename,
                    allowlist=self._config.allowed_mime_types,
                )
                detected_mime = validate_magic_and_mime(
                    raw_bytes[:_HEADER_SNIFF_BYTES],
                    declared_content_type=normalized_ct,
                    filename=safe_filename,
                    allowlist=self._config.allowed_mime_types,
                )
            except ValueError as exc:
                raise ValidationAppError(str(exc), code="VALIDATION_ERROR") from exc

            validated_meta = _validate_metadata_json(
                metadata_json,
                allowlist=self._allowed_metadata_keys,
                max_bytes=self._max_metadata_json_bytes,
            )
            if not isinstance(self._adapter, LocalFilesystemAdapter):
                raise ServiceUnavailableError(
                    "Storage adapter does not support direct artifact writes.",
                    code="ARTIFACT_WRITE_UNSUPPORTED",
                )

            # AV inspection outside DB transaction (SC-03).
            scan_result = await self._scanner.scan_bytes(
                raw_bytes,
                timeout_sec=self._async_av_timeout_sec,
            )
            if scan_result.verdict == "quarantined":
                raise AppError(
                    "Artifact failed antivirus inspection and was rejected.",
                    status_code=423,
                    code="FILE_QUARANTINED",
                )
            if scan_result.verdict == "scan_failed":
                raise AppError(
                    "Artifact antivirus inspection failed.",
                    status_code=423,
                    code="FILE_SCAN_FAILED",
                )

            target_ns = (namespace or self._config.namespace).strip().lower()
            object_key = generate_object_key(target_ns)
            sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
            now = ensure_utc(self._clock.now())

            # Phase 1: Atomically reserve quota under target owner_id.
            async with self._session_factory() as session:
                if folder_id is not None:
                    folder = await session.get(FileFolderRecord, folder_id)
                    if (
                        folder is None
                        or folder.deleted_at is not None
                        or folder.owner_id != owner_id
                    ):
                        raise NotFoundError("Target folder not found for owner.", code="NOT_FOUND")
                await ensure_quota_row(
                    session,
                    scope_type="user",
                    scope_id=owner_id,
                    soft_limit_bytes=self._config.default_soft_quota_bytes,
                    hard_limit_bytes=self._config.default_hard_quota_bytes,
                    max_file_count=self._config.default_max_file_count,
                    now=now,
                )
                await reserve_quota(
                    session,
                    scope_type="user",
                    scope_id=owner_id,
                    size_bytes=validated_size,
                    reserve_file_count=1,
                    now=now,
                )
                await session.commit()

            # Phase 2: Write bytes via StorageAdapter strictly outside DB transactions.
            async def _bytes_stream() -> AsyncIterator[bytes]:
                yield raw_bytes

            try:
                await self._adapter.write_stream(
                    object_key, _bytes_stream(), max_bytes=validated_size
                )
            except BaseException:
                async with self._session_factory() as session:
                    await release_reserved_quota(
                        session,
                        scope_type="user",
                        scope_id=owner_id,
                        reserved_bytes=validated_size,
                        release_file_count=1,
                        now=ensure_utc(self._clock.now()),
                    )
                    await session.commit()
                raise

            # Phase 3: Persist records, commit reserved quota, emit file.uploaded + file.scanned.
            try:
                async with self._session_factory() as session:
                    file_row = FileRecord(
                        folder_id=folder_id,
                        owner_id=owner_id,
                        namespace=target_ns,
                        filename=safe_filename,
                        extension=extension,
                        declared_content_type=normalized_ct,
                        detected_content_type=detected_mime,
                        size_bytes=validated_size,
                        sha256=sha256_hex,
                        object_key=object_key,
                        storage_driver=self._config.storage_driver,
                        bucket=self._adapter.bucket,
                        scan_state="clean",
                        visibility=visibility,
                        current_version=1,
                        legal_hold=False,
                        metadata_json=validated_meta,
                        version=1,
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
                            sha256=sha256_hex,
                            scan_state="clean",
                            created_by=f"service:{service_principal.service_id}",
                            created_at=now,
                        )
                    )
                    await commit_reserved_quota(
                        session,
                        scope_type="user",
                        scope_id=owner_id,
                        reserved_bytes=validated_size,
                        actual_bytes=validated_size,
                        now=now,
                    )
                    await publish_file_event(
                        self._outbox,
                        session,
                        topic="file.uploaded",
                        file_id=file_row.id,
                        data={
                            "file_id": file_row.id,
                            "owner_id": owner_id,
                            "size_bytes": validated_size,
                            "sha256": sha256_hex,
                            "content_type": detected_mime,
                            "source": f"service:{service_principal.service_id}",
                        },
                        version=1,
                        occurred_at=now,
                    )
                    await publish_file_event(
                        self._outbox,
                        session,
                        topic="file.scanned",
                        file_id=file_row.id,
                        data={
                            "file_id": file_row.id,
                            "owner_id": owner_id,
                            "verdict": "clean",
                            "engine": scan_result.engine,
                        },
                        version=1,
                        occurred_at=now,
                    )
                    await session.commit()
                    meta = _to_file_metadata(file_row)
            except BaseException:
                with contextlib.suppress(StorageError):
                    await self._adapter.delete_object(object_key)
                async with self._session_factory() as session:
                    await release_reserved_quota(
                        session,
                        scope_type="user",
                        scope_id=owner_id,
                        reserved_bytes=validated_size,
                        release_file_count=1,
                        now=ensure_utc(self._clock.now()),
                    )
                    await session.commit()
                raise

            return 201, meta.model_dump(mode="json")

        payload = {
            "owner_id": owner_id,
            "filename": filename,
            "content_type": content_type,
            "content_sha256": hashlib.sha256(content_base64.encode("ascii")).hexdigest(),
            "folder_id": folder_id,
            "namespace": namespace,
            "visibility": visibility,
            "metadata_json": metadata_json,
        }
        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=f"service:{service_principal.service_id}",
            operation="post_internal_files_from_artifact",
            key=idempotency_key,
            payload=payload,
            handler=_run,
        )
        return FileMetadata.model_validate(body)
