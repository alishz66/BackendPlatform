"""LocalFilesystemAdapter with traversal guard, HMAC tokens, and X-Accel-Redirect."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_storage.adapter import (
    Disposition,
    MultipartConstraintError,
    MultipartInit,
    MultipartPart,
    ObjectNotFoundError,
    ObjectStat,
    PathTraversalError,
    PresignedUrl,
    SignedTokenClaims,
    StoragePayloadTooLargeError,
    TokenMode,
    build_hmac_token,
    normalize_signing_secret,
    validate_object_key_syntax,
    verify_hmac_token,
)
from platform_storage.validation import (
    MULTIPART_MAX_PARTS,
    MULTIPART_MIN_PART_BYTES,
    build_content_disposition,
    validate_file_size,
)

_MULTIPART_DIR = ".multipart"
_TMP_DIR = ".tmp"
_SAFE_UPLOAD_ID_CHARS = frozenset("0123456789abcdefABCDEF-_")


class LocalFilesystemAdapter:
    """Dev/single-node filesystem StorageAdapter storing UUID keys outside the web root."""

    def __init__(
        self,
        root_dir: Path | str,
        *,
        signing_secret: bytes | str,
        upload_base_url: str = "/api/v1/files/local-upload",
        download_base_url: str = "/api/v1/files/local-download",
        accel_redirect_prefix: str = "/_internal/storage",
        clock: Clock | None = None,
        bucket: str = "local",
        min_part_bytes: int = MULTIPART_MIN_PART_BYTES,
    ) -> None:
        self._root_dir = Path(root_dir).resolve()
        self._root_dir.mkdir(parents=True, exist_ok=True)
        self._secret = normalize_signing_secret(signing_secret)
        self._upload_base_url = upload_base_url.rstrip("/")
        self._download_base_url = download_base_url.rstrip("/")
        self._accel_prefix = "/" + accel_redirect_prefix.strip("/")
        self._clock: Clock = clock or SystemClock()
        self._bucket = bucket
        self._min_part_bytes = min_part_bytes

    @property
    def root_dir(self) -> Path:
        return self._root_dir

    @property
    def bucket(self) -> str:
        return self._bucket

    def _resolve_safe_path(self, object_key: str) -> Path:
        validate_object_key_syntax(object_key)
        candidate = (self._root_dir / object_key).resolve()
        if candidate == self._root_dir or not candidate.is_relative_to(self._root_dir):
            raise PathTraversalError("Resolved path escapes storage root directory.")
        # Block accessing internal housekeeping directories via object keys.
        rel_parts = candidate.relative_to(self._root_dir).parts
        if rel_parts and rel_parts[0] in (_MULTIPART_DIR, _TMP_DIR):
            raise PathTraversalError("Access to internal storage directories is forbidden.")
        return candidate

    def _resolve_multipart_dir(self, upload_id: str) -> Path:
        if not upload_id or not all(ch in _SAFE_UPLOAD_ID_CHARS for ch in upload_id):
            raise MultipartConstraintError("Invalid multipart upload_id.")
        mp_root = (self._root_dir / _MULTIPART_DIR).resolve()
        target = (mp_root / upload_id).resolve()
        if target == mp_root or not target.is_relative_to(mp_root):
            raise PathTraversalError("Multipart path escapes storage root.")
        return target

    def _validate_expires(self, expires_in: int) -> datetime:
        if isinstance(expires_in, bool) or expires_in < 1:
            raise ValueError("expires_in must be a positive integer.")
        now = ensure_utc(self._clock.now())
        return now + timedelta(seconds=expires_in)

    def verify_token(
        self,
        token: str,
        *,
        expected_mode: TokenMode | None = None,
    ) -> SignedTokenClaims:
        """Verify an HMAC-SHA256 upload/download token against this adapter's secret & clock."""
        return verify_hmac_token(
            token,
            signing_secret=self._secret,
            expected_mode=expected_mode,
            now=ensure_utc(self._clock.now()),
        )

    def build_accel_redirect_headers(
        self,
        object_key: str,
        *,
        filename: str,
        content_type: str,
        disposition: Disposition = "attachment",
    ) -> dict[str, str]:
        """Build hardened Nginx X-Accel-Redirect headers for local protected streaming."""
        target = self._resolve_safe_path(object_key)
        rel_posix = target.relative_to(self._root_dir).as_posix()
        headers = {
            "X-Accel-Redirect": f"{self._accel_prefix}/{rel_posix}",
            "Content-Type": content_type,
            "Content-Disposition": build_content_disposition(filename, disposition=disposition),
            "X-Content-Type-Options": "nosniff",
        }
        if disposition == "inline":
            headers["Content-Security-Policy"] = "sandbox"
        return headers

    async def write_stream(
        self,
        object_key: str,
        stream: AsyncIterator[bytes],
        *,
        max_bytes: int | None = None,
    ) -> ObjectStat:
        """Atomically stream bytes into `object_key` while hashing SHA-256 and enforcing max."""
        target = self._resolve_safe_path(object_key)
        tmp_dir = self._root_dir / _TMP_DIR
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"{uuid.uuid4().hex}.part"

        digest = hashlib.sha256()
        total = 0
        handle = tmp_path.open("wb")
        try:
            async for chunk in stream:
                if not chunk:
                    continue
                total += len(chunk)
                if max_bytes is not None and total > max_bytes:
                    raise StoragePayloadTooLargeError(
                        f"Upload stream exceeded signed max_bytes ({max_bytes})."
                    )
                digest.update(chunk)
                await asyncio.to_thread(handle.write, chunk)
            await asyncio.to_thread(handle.flush)
            handle.close()
            target.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(os.replace, tmp_path, target)
        except BaseException:
            if not handle.closed:
                handle.close()
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

        sha_hex = digest.hexdigest()
        return ObjectStat(
            object_key=object_key,
            size_bytes=total,
            etag=sha_hex,
            sha256=sha_hex,
            last_modified=ensure_utc(self._clock.now()),
        )

    async def put_bytes(self, object_key: str, data: bytes) -> ObjectStat:
        """Convenience atomic write helper for tests and internal artifact uploads."""

        async def _single() -> AsyncIterator[bytes]:
            yield data

        return await self.write_stream(object_key, _single(), max_bytes=len(data) + 1)

    async def create_presigned_put(
        self,
        *,
        file_id: str,
        version_id: int | str,
        object_key: str,
        content_type: str,
        size_bytes: int,
        expires_in: int = 900,
    ) -> PresignedUrl:
        self._resolve_safe_path(object_key)
        validate_file_size(size_bytes)
        expires_at = self._validate_expires(expires_in)
        claims = SignedTokenClaims(
            file_id=file_id,
            version_id=version_id,
            object_key=object_key,
            mode="upload",
            disposition="attachment",
            max_bytes=size_bytes,
            exp=int(expires_at.timestamp()),
        )
        token = build_hmac_token(claims, signing_secret=self._secret)
        return PresignedUrl(
            url=f"{self._upload_base_url}/{token}",
            expires_at=expires_at,
            method="PUT",
            headers={
                "Content-Type": content_type,
                "Content-Length": str(size_bytes),
            },
            token=token,
        )

    async def create_presigned_multipart(
        self,
        *,
        object_key: str,
        content_type: str,
    ) -> MultipartInit:
        self._resolve_safe_path(object_key)
        _ = content_type
        upload_id = uuid.uuid4().hex
        mp_dir = self._resolve_multipart_dir(upload_id)
        mp_dir.mkdir(parents=True, exist_ok=True)
        return MultipartInit(upload_id=upload_id, object_key=object_key, bucket=self._bucket)

    async def create_part_upload_url(
        self,
        *,
        file_id: str,
        version_id: int | str,
        object_key: str,
        upload_id: str,
        part_number: int,
        size_bytes: int,
        expires_in: int = 900,
    ) -> PresignedUrl:
        self._resolve_safe_path(object_key)
        self._resolve_multipart_dir(upload_id)
        if part_number < 1 or part_number > MULTIPART_MAX_PARTS:
            raise MultipartConstraintError(
                f"part_number must be between 1 and {MULTIPART_MAX_PARTS}."
            )
        validate_file_size(size_bytes)
        expires_at = self._validate_expires(expires_in)
        claims = SignedTokenClaims(
            file_id=file_id,
            version_id=f"{version_id}:{upload_id}:{part_number}",
            object_key=object_key,
            mode="upload",
            disposition="attachment",
            max_bytes=size_bytes,
            exp=int(expires_at.timestamp()),
        )
        token = build_hmac_token(claims, signing_secret=self._secret)
        return PresignedUrl(
            url=f"{self._upload_base_url}/{token}?partNumber={part_number}&uploadId={upload_id}",
            expires_at=expires_at,
            method="PUT",
            headers={"Content-Length": str(size_bytes)},
            token=token,
        )

    async def write_part(
        self,
        *,
        upload_id: str,
        part_number: int,
        data: bytes,
    ) -> MultipartPart:
        """Persist a single multipart chunk locally (used by local upload endpoint/tests)."""
        if part_number < 1 or part_number > MULTIPART_MAX_PARTS:
            raise MultipartConstraintError(
                f"part_number must be between 1 and {MULTIPART_MAX_PARTS}."
            )
        mp_dir = self._resolve_multipart_dir(upload_id)
        if not mp_dir.is_dir():
            raise ObjectNotFoundError(f"Multipart upload {upload_id!r} not found.")
        part_path = mp_dir / f"{part_number:05d}.part"
        await asyncio.to_thread(part_path.write_bytes, data)
        etag = hashlib.sha256(data).hexdigest()
        return MultipartPart(part_number=part_number, etag=etag, size_bytes=len(data))

    async def list_parts(
        self,
        *,
        object_key: str,
        upload_id: str,
    ) -> list[MultipartPart]:
        self._resolve_safe_path(object_key)
        mp_dir = self._resolve_multipart_dir(upload_id)
        if not mp_dir.is_dir():
            return []
        parts: list[MultipartPart] = []
        for entry in sorted(mp_dir.glob("*.part")):
            part_num = int(entry.stem)
            content = await asyncio.to_thread(entry.read_bytes)
            parts.append(
                MultipartPart(
                    part_number=part_num,
                    etag=hashlib.sha256(content).hexdigest(),
                    size_bytes=len(content),
                )
            )
        return parts

    async def complete_multipart(
        self,
        *,
        object_key: str,
        upload_id: str,
        parts: Sequence[MultipartPart],
    ) -> ObjectStat:
        target = self._resolve_safe_path(object_key)
        mp_dir = self._resolve_multipart_dir(upload_id)
        if not mp_dir.is_dir():
            raise ObjectNotFoundError(f"Multipart upload {upload_id!r} not found.")
        if not parts:
            raise MultipartConstraintError("At least one part is required to complete multipart.")
        if len(parts) > MULTIPART_MAX_PARTS:
            raise MultipartConstraintError(
                f"Multipart upload exceeds maximum {MULTIPART_MAX_PARTS} parts."
            )

        seen_part_numbers: set[int] = set()
        for part in parts:
            if part.part_number in seen_part_numbers:
                raise MultipartConstraintError(
                    f"Duplicate part_number {part.part_number} in multipart completion request."
                )
            seen_part_numbers.add(part.part_number)

        sorted_parts = sorted(parts, key=lambda p: p.part_number)
        for idx, part in enumerate(sorted_parts):
            is_last = idx == len(sorted_parts) - 1
            part_path = mp_dir / f"{part.part_number:05d}.part"
            if not part_path.is_file():
                raise MultipartConstraintError(f"Missing part {part.part_number}.")
            actual_size = part_path.stat().st_size
            if not is_last and actual_size < self._min_part_bytes:
                raise MultipartConstraintError(
                    f"Non-final part {part.part_number} is {actual_size} bytes "
                    f"(minimum {self._min_part_bytes} bytes)."
                )

        tmp_dir = self._root_dir / _TMP_DIR
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"{uuid.uuid4().hex}.merged"
        digest = hashlib.sha256()
        total = 0

        def _assemble() -> tuple[str, int]:
            nonlocal total
            with tmp_path.open("wb") as out:
                for part in sorted_parts:
                    part_path = mp_dir / f"{part.part_number:05d}.part"
                    with part_path.open("rb") as inp:
                        while True:
                            chunk = inp.read(65_536)
                            if not chunk:
                                break
                            digest.update(chunk)
                            out.write(chunk)
                            total += len(chunk)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(tmp_path, target)
            shutil.rmtree(mp_dir, ignore_errors=True)
            return digest.hexdigest(), total

        try:
            sha_hex, final_size = await asyncio.to_thread(_assemble)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

        return ObjectStat(
            object_key=object_key,
            size_bytes=final_size,
            etag=sha_hex,
            sha256=sha_hex,
            last_modified=ensure_utc(self._clock.now()),
        )

    async def abort_multipart(
        self,
        *,
        object_key: str,
        upload_id: str,
    ) -> None:
        self._resolve_safe_path(object_key)
        mp_dir = self._resolve_multipart_dir(upload_id)
        if mp_dir.exists():
            await asyncio.to_thread(shutil.rmtree, mp_dir, True)

    async def stat_object(
        self,
        object_key: str,
        *,
        version_id: str | None = None,
    ) -> ObjectStat:
        _ = version_id
        target = self._resolve_safe_path(object_key)
        if not target.is_file():
            raise ObjectNotFoundError(f"Object {object_key!r} not found.")
        st = await asyncio.to_thread(target.stat)
        return ObjectStat(
            object_key=object_key,
            size_bytes=st.st_size,
            last_modified=datetime.fromtimestamp(st.st_mtime, tz=UTC),
        )

    async def open_stream(
        self,
        object_key: str,
        *,
        start: int = 0,
        end: int | None = None,
        chunk_size: int = 65_536,
    ) -> AsyncIterator[bytes]:
        if start < 0 or (end is not None and end < start):
            raise ValueError("Invalid byte range (start/end).")
        if chunk_size < 1:
            raise ValueError("chunk_size must be >= 1.")
        target = self._resolve_safe_path(object_key)
        if not target.is_file():
            raise ObjectNotFoundError(f"Object {object_key!r} not found.")

        handle = target.open("rb")
        try:
            handle.seek(start)
            remaining = None if end is None else (end - start + 1)
            while remaining is None or remaining > 0:
                to_read = chunk_size if remaining is None else min(chunk_size, remaining)
                chunk = await asyncio.to_thread(handle.read, to_read)
                if not chunk:
                    break
                if remaining is not None:
                    remaining -= len(chunk)
                yield chunk
        finally:
            handle.close()

    async def create_presigned_get(
        self,
        *,
        file_id: str,
        version_id: int | str,
        object_key: str,
        filename: str,
        content_type: str,
        size_bytes: int,
        disposition: Disposition = "attachment",
        expires_in: int = 300,
    ) -> PresignedUrl:
        self._resolve_safe_path(object_key)
        validate_file_size(size_bytes)
        expires_at = self._validate_expires(expires_in)
        claims = SignedTokenClaims(
            file_id=file_id,
            version_id=version_id,
            object_key=object_key,
            mode="download",
            disposition=disposition,
            max_bytes=size_bytes,
            exp=int(expires_at.timestamp()),
        )
        token = build_hmac_token(claims, signing_secret=self._secret)
        headers = {
            "Content-Type": content_type,
            "Content-Disposition": build_content_disposition(filename, disposition=disposition),
            "X-Content-Type-Options": "nosniff",
        }
        if disposition == "inline":
            headers["Content-Security-Policy"] = "sandbox"
        return PresignedUrl(
            url=f"{self._download_base_url}/{token}",
            expires_at=expires_at,
            method="GET",
            headers=headers,
            token=token,
        )

    async def delete_object(
        self,
        object_key: str,
        *,
        version_id: str | None = None,
    ) -> bool:
        _ = version_id
        target = self._resolve_safe_path(object_key)
        if not target.exists():
            return False
        await asyncio.to_thread(target.unlink)
        return True
