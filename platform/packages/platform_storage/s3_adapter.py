"""S3CompatibleAdapter with pure-Python AWS SigV4 URL signing (offline-safe).

Live S3/MinIO calls via ``aiobotocore``/``boto3`` are marked
``EXTERNAL_VERIFICATION_REQUIRED`` until executed against a real endpoint.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import timedelta
from typing import Protocol
from urllib.parse import quote, urlencode, urlsplit

from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_storage.adapter import (
    Disposition,
    MultipartConstraintError,
    MultipartInit,
    MultipartPart,
    ObjectStat,
    PresignedUrl,
    StorageError,
    validate_object_key_syntax,
)
from platform_storage.validation import (
    MULTIPART_MAX_PARTS,
    MULTIPART_MIN_PART_BYTES,
    build_content_disposition,
    validate_file_size,
)

_SIGV4_ALGORITHM = "AWS4-HMAC-SHA256"
_MAX_PRESIGN_EXPIRES_SEC = 604_800  # 7 days
_UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"


class LiveS3Client(Protocol):
    """Optional live S3 client hook (aiobotocore/boto3 wrapper; EXTERNAL_VERIFICATION_REQUIRED)."""

    async def create_multipart_upload(self, *, bucket: str, key: str, content_type: str) -> str: ...

    async def list_parts(
        self, *, bucket: str, key: str, upload_id: str
    ) -> list[MultipartPart]: ...

    async def complete_multipart_upload(
        self,
        *,
        bucket: str,
        key: str,
        upload_id: str,
        parts: Sequence[MultipartPart],
    ) -> ObjectStat: ...

    async def abort_multipart_upload(self, *, bucket: str, key: str, upload_id: str) -> None: ...

    async def head_object(
        self, *, bucket: str, key: str, version_id: str | None = None
    ) -> ObjectStat: ...

    def get_object_stream(
        self,
        *,
        bucket: str,
        key: str,
        start: int = 0,
        end: int | None = None,
        chunk_size: int = 65_536,
    ) -> AsyncIterator[bytes]: ...

    async def delete_object(
        self, *, bucket: str, key: str, version_id: str | None = None
    ) -> bool: ...


def _hmac_sha256(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _derive_signing_key(
    secret_key: str, date_stamp: str, region: str, service: str = "s3"
) -> bytes:
    k_date = _hmac_sha256(f"AWS4{secret_key}".encode(), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def _sigv4_quote(value: str, *, safe: str = "-_.~") -> str:
    return quote(value, safe=safe)


class S3CompatibleAdapter:
    """S3/MinIO StorageAdapter with strict SigV4 Content-Length & Content-Type locking."""

    EXTERNAL_VERIFICATION_REQUIRED = True

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        region: str = "us-east-1",
        client: LiveS3Client | None = None,
        clock: Clock | None = None,
        stub_mode: bool = True,
        min_part_bytes: int = MULTIPART_MIN_PART_BYTES,
    ) -> None:
        if not endpoint_url.strip() or not bucket.strip():
            raise ValueError("endpoint_url and bucket must be non-empty.")
        if not access_key.strip() or not secret_key.strip():
            raise ValueError("access_key and secret_key must be non-empty.")
        self._endpoint_url = endpoint_url.rstrip("/")
        parsed = urlsplit(self._endpoint_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"Invalid S3 endpoint_url: {endpoint_url!r}.")
        self._scheme = parsed.scheme
        self._host = parsed.netloc
        self._base_path = parsed.path.rstrip("/")
        self._bucket = bucket.strip()
        self._access_key = access_key
        self._secret_key = secret_key
        self._region = region
        self._client = client
        self._clock: Clock = clock or SystemClock()
        self._stub_mode = stub_mode
        self._min_part_bytes = min_part_bytes
        self._stub_multiparts: dict[str, tuple[str, list[MultipartPart]]] = {}

    @property
    def bucket(self) -> str:
        return self._bucket

    def _canonical_uri(self, object_key: str) -> str:
        validate_object_key_syntax(object_key)
        raw_path = f"{self._base_path}/{self._bucket}/{object_key}"
        return _sigv4_quote(raw_path, safe="/-_.~")

    def _sign_presigned_url(
        self,
        *,
        method: str,
        object_key: str,
        signed_headers_map: Mapping[str, str],
        extra_query: Mapping[str, str] | None = None,
        expires_in: int,
    ) -> PresignedUrl:
        if isinstance(expires_in, bool) or expires_in < 1 or expires_in > _MAX_PRESIGN_EXPIRES_SEC:
            raise ValueError(
                f"expires_in must be between 1 and {_MAX_PRESIGN_EXPIRES_SEC} seconds."
            )
        now = ensure_utc(self._clock.now())
        expires_at = now + timedelta(seconds=expires_in)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        credential_scope = f"{date_stamp}/{self._region}/s3/aws4_request"

        canonical_headers_dict = {k.lower(): v.strip() for k, v in signed_headers_map.items()}
        canonical_headers_dict["host"] = self._host
        sorted_header_names = sorted(canonical_headers_dict.keys())
        signed_headers_str = ";".join(sorted_header_names)
        canonical_headers_str = "".join(
            f"{name}:{canonical_headers_dict[name]}\n" for name in sorted_header_names
        )

        query_params: dict[str, str] = dict(extra_query or {})
        query_params.update(
            {
                "X-Amz-Algorithm": _SIGV4_ALGORITHM,
                "X-Amz-Credential": f"{self._access_key}/{credential_scope}",
                "X-Amz-Date": amz_date,
                "X-Amz-Expires": str(expires_in),
                "X-Amz-SignedHeaders": signed_headers_str,
            }
        )
        canonical_query = "&".join(
            f"{_sigv4_quote(k)}={_sigv4_quote(query_params[k])}"
            for k in sorted(query_params.keys())
        )
        canonical_uri = self._canonical_uri(object_key)
        canonical_request = "\n".join(
            [
                method.upper(),
                canonical_uri,
                canonical_query,
                canonical_headers_str,
                signed_headers_str,
                _UNSIGNED_PAYLOAD,
            ]
        )
        hashed_request = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
        string_to_sign = "\n".join(
            [_SIGV4_ALGORITHM, amz_date, credential_scope, hashed_request]
        )
        signing_key = _derive_signing_key(self._secret_key, date_stamp, self._region)
        signature = hmac.new(
            signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        final_query = f"{canonical_query}&X-Amz-Signature={signature}"
        url = f"{self._scheme}://{self._host}{canonical_uri}?{final_query}"
        returned_headers = {k: v for k, v in signed_headers_map.items() if k.lower() != "host"}
        return PresignedUrl(
            url=url,
            expires_at=expires_at,
            method=method.upper(),
            headers=returned_headers,
        )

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
        _ = (file_id, version_id)
        validate_file_size(size_bytes)
        # Lock exact Content-Length AND Content-Type inside SigV4 canonical signed headers.
        return self._sign_presigned_url(
            method="PUT",
            object_key=object_key,
            signed_headers_map={
                "Content-Length": str(size_bytes),
                "Content-Type": content_type,
            },
            expires_in=expires_in,
        )

    async def create_presigned_multipart(
        self,
        *,
        object_key: str,
        content_type: str,
    ) -> MultipartInit:
        validate_object_key_syntax(object_key)
        if self._client is not None:
            upload_id = await self._client.create_multipart_upload(
                bucket=self._bucket,
                key=object_key,
                content_type=content_type,
            )
            return MultipartInit(upload_id=upload_id, object_key=object_key, bucket=self._bucket)
        if not self._stub_mode:
            raise StorageError("Live S3 client not configured (EXTERNAL_VERIFICATION_REQUIRED).")
        upload_id = uuid.uuid4().hex
        self._stub_multiparts[upload_id] = (object_key, [])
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
        _ = (file_id, version_id)
        if part_number < 1 or part_number > MULTIPART_MAX_PARTS:
            raise MultipartConstraintError(
                f"part_number must be between 1 and {MULTIPART_MAX_PARTS}."
            )
        validate_file_size(size_bytes)
        return self._sign_presigned_url(
            method="PUT",
            object_key=object_key,
            signed_headers_map={"Content-Length": str(size_bytes)},
            extra_query={
                "partNumber": str(part_number),
                "uploadId": upload_id,
            },
            expires_in=expires_in,
        )

    async def list_parts(
        self,
        *,
        object_key: str,
        upload_id: str,
    ) -> list[MultipartPart]:
        validate_object_key_syntax(object_key)
        if self._client is not None:
            return await self._client.list_parts(
                bucket=self._bucket, key=object_key, upload_id=upload_id
            )
        if not self._stub_mode:
            raise StorageError("Live S3 client not configured (EXTERNAL_VERIFICATION_REQUIRED).")
        entry = self._stub_multiparts.get(upload_id)
        return list(entry[1]) if entry is not None else []

    async def complete_multipart(
        self,
        *,
        object_key: str,
        upload_id: str,
        parts: Sequence[MultipartPart],
    ) -> ObjectStat:
        validate_object_key_syntax(object_key)
        if not parts:
            raise MultipartConstraintError("At least one part is required to complete multipart.")
        if len(parts) > MULTIPART_MAX_PARTS:
            raise MultipartConstraintError(
                f"Multipart upload exceeds maximum {MULTIPART_MAX_PARTS} parts."
            )
        sorted_parts = sorted(parts, key=lambda p: p.part_number)
        for idx, part in enumerate(sorted_parts):
            if part.part_number < 1 or part.part_number > MULTIPART_MAX_PARTS:
                raise MultipartConstraintError(f"Invalid part_number: {part.part_number}.")
            is_last = idx == len(sorted_parts) - 1
            if not is_last and part.size_bytes < self._min_part_bytes:
                raise MultipartConstraintError(
                    f"Non-final part {part.part_number} is {part.size_bytes} bytes "
                    f"(minimum {self._min_part_bytes} bytes)."
                )
        if self._client is not None:
            return await self._client.complete_multipart_upload(
                bucket=self._bucket,
                key=object_key,
                upload_id=upload_id,
                parts=sorted_parts,
            )
        if not self._stub_mode:
            raise StorageError("Live S3 client not configured (EXTERNAL_VERIFICATION_REQUIRED).")
        self._stub_multiparts.pop(upload_id, None)
        total_size = sum(p.size_bytes for p in sorted_parts)
        etag = hashlib.md5(
            b"".join(p.etag.encode("utf-8") for p in sorted_parts),
            usedforsecurity=False,
        ).hexdigest()
        return ObjectStat(
            object_key=object_key,
            size_bytes=total_size,
            etag=f"{etag}-{len(sorted_parts)}",
            last_modified=ensure_utc(self._clock.now()),
        )

    async def abort_multipart(
        self,
        *,
        object_key: str,
        upload_id: str,
    ) -> None:
        validate_object_key_syntax(object_key)
        if self._client is not None:
            await self._client.abort_multipart_upload(
                bucket=self._bucket, key=object_key, upload_id=upload_id
            )
            return
        if not self._stub_mode:
            raise StorageError("Live S3 client not configured (EXTERNAL_VERIFICATION_REQUIRED).")
        self._stub_multiparts.pop(upload_id, None)

    async def stat_object(
        self,
        object_key: str,
        *,
        version_id: str | None = None,
    ) -> ObjectStat:
        validate_object_key_syntax(object_key)
        if self._client is not None:
            return await self._client.head_object(
                bucket=self._bucket, key=object_key, version_id=version_id
            )
        raise StorageError("Live S3 client not configured (EXTERNAL_VERIFICATION_REQUIRED).")

    def open_stream(
        self,
        object_key: str,
        *,
        start: int = 0,
        end: int | None = None,
        chunk_size: int = 65_536,
    ) -> AsyncIterator[bytes]:
        validate_object_key_syntax(object_key)
        if self._client is not None:
            return self._client.get_object_stream(
                bucket=self._bucket,
                key=object_key,
                start=start,
                end=end,
                chunk_size=chunk_size,
            )
        raise StorageError("Live S3 client not configured (EXTERNAL_VERIFICATION_REQUIRED).")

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
        _ = file_id
        validate_file_size(size_bytes)
        extra_query: dict[str, str] = {
            "response-content-disposition": build_content_disposition(
                filename, disposition=disposition
            ),
            "response-content-type": content_type,
        }
        if isinstance(version_id, str) and version_id:
            extra_query["versionId"] = version_id
        headers: dict[str, str] = {
            "Content-Type": content_type,
            "Content-Disposition": extra_query["response-content-disposition"],
            "X-Content-Type-Options": "nosniff",
        }
        if disposition == "inline":
            headers["Content-Security-Policy"] = "sandbox"
        signed = self._sign_presigned_url(
            method="GET",
            object_key=object_key,
            signed_headers_map={},
            extra_query=extra_query,
            expires_in=expires_in,
        )
        return PresignedUrl(
            url=signed.url,
            expires_at=signed.expires_at,
            method="GET",
            headers=headers,
        )

    async def delete_object(
        self,
        object_key: str,
        *,
        version_id: str | None = None,
    ) -> bool:
        validate_object_key_syntax(object_key)
        if self._client is not None:
            return await self._client.delete_object(
                bucket=self._bucket, key=object_key, version_id=version_id
            )
        raise StorageError("Live S3 client not configured (EXTERNAL_VERIFICATION_REQUIRED).")


def parse_query_params_preview(url: str) -> str:
    """Helper returning normalized query string encoding for SigV4 debugging."""
    return urlencode(dict(pair.split("=", 1) for pair in urlsplit(url).query.split("&") if pair))
