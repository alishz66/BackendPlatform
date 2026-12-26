"""Validation, filename sanitization, Magic Bytes MIME detection, and streaming SHA-256."""

from __future__ import annotations

import hashlib
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Literal
from urllib.parse import quote

DEFAULT_MAX_FILE_SIZE_BYTES = 100 * 1024 * 1024  # 100 MiB
SYNC_AV_MAX_BYTES = 26_214_400  # 25 MiB (HITL A3)
SYNC_AV_TIMEOUT_SEC = 15  # 15s cap for V4 sync confirm AV scan
MULTIPART_MIN_PART_BYTES = 5 * 1024 * 1024  # 5 MiB S3 rule
MULTIPART_MAX_PARTS = 10_000
MAX_FOLDER_DEPTH = 10
MAX_VERSIONS_PER_FILE = 50

DEFAULT_ALLOWED_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
        "application/pdf",
        "text/plain",
        "text/csv",
        "application/json",
        "application/zip",
        "application/gzip",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "audio/mpeg",
        "audio/wav",
        "audio/ogg",
        "video/mp4",
        "video/webm",
    }
)

BLOCKED_MIME_TYPES: frozenset[str] = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "image/svg+xml",
        "text/xml",
        "application/xml",
        "application/javascript",
        "text/javascript",
        "application/x-executable",
        "application/x-dosexec",
        "application/x-msdownload",
        "application/x-mach-binary",
        "application/x-shellscript",
        "application/x-sh",
        "application/x-php",
        "application/x-httpd-php",
        "application/wasm",
        "application/java-archive",
    }
)

BLOCKED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".exe",
        ".dll",
        ".bat",
        ".cmd",
        ".com",
        ".msi",
        ".ps1",
        ".sh",
        ".bash",
        ".php",
        ".jsp",
        ".asp",
        ".aspx",
        ".html",
        ".htm",
        ".xhtml",
        ".svg",
        ".svgz",
        ".js",
        ".mjs",
        ".cjs",
        ".vbs",
        ".jar",
        ".scr",
        ".pif",
        ".wasm",
        ".elf",
    }
)

_OOXML_MIME_TYPES: frozenset[str] = frozenset(
    {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }
)

_TEXT_FAMILY_MIMES: frozenset[str] = frozenset(
    {
        "text/plain",
        "text/csv",
        "application/json",
    }
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_INVALID_RE = re.compile(r'[:*?"<>|]')
_MULTI_SPACE_RE = re.compile(r"\s+")
_ASCII_FALLBACK_RE = re.compile(r"[^A-Za-z0-9._-]")
_RESERVED_BASENAMES: frozenset[str] = frozenset({"", ".", ".."})
_MACHO_MAGICS: tuple[bytes, ...] = (
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
)
_ZIP_MAGICS: tuple[bytes, ...] = (
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
)
_HTML_SVG_SNIFF_RE = re.compile(
    rb"^\s*(?:<!doctype\s+html|<html|<script|<svg|<\?xml|<iframe|<object|<embed)\b",
    re.IGNORECASE,
)


def normalize_mime_type(content_type: str) -> str:
    """Lowercase and strip parameters from a MIME content-type header value."""
    if not isinstance(content_type, str):
        raise ValueError("content_type must be a string.")
    base = content_type.split(";", 1)[0].strip().lower()
    if not base or "/" not in base:
        raise ValueError(f"Invalid MIME content type: {content_type!r}.")
    return base


def validate_file_size(
    size: int,
    *,
    max_bytes: int = DEFAULT_MAX_FILE_SIZE_BYTES,
) -> int:
    """Enforce integer file size strictly within [1, max_bytes] (rejects bool, 0, negative)."""
    if isinstance(size, bool) or not isinstance(size, int):
        raise ValueError("File size must be an integer.")
    if size < 1:
        raise ValueError("File size must be >= 1 byte.")
    if size > max_bytes:
        raise ValueError(f"File size {size} exceeds maximum allowed {max_bytes} bytes.")
    return size


def sanitize_filename(filename: str, *, max_length: int = 255) -> str:
    """Sanitize a user-provided filename by removing path separators and control characters."""
    if not isinstance(filename, str):
        raise ValueError("Filename must be a string.")
    if "\x00" in filename:
        raise ValueError("Filename must not contain null bytes.")
    cleaned = _CONTROL_CHARS_RE.sub("", filename).strip()
    if not cleaned:
        raise ValueError("Filename must not be empty.")

    # Split on both POSIX and Windows separators so only the leaf basename survives.
    parts = [segment for segment in re.split(r"[/\\]+", cleaned) if segment]
    if not parts:
        raise ValueError("Filename must not be empty.")
    leaf = parts[-1].strip()
    if leaf in _RESERVED_BASENAMES:
        raise ValueError("Filename must not resolve to '.', '..', or empty.")

    leaf = _WINDOWS_INVALID_RE.sub("_", leaf)
    leaf = _MULTI_SPACE_RE.sub(" ", leaf).strip(" .")
    if leaf in _RESERVED_BASENAMES:
        raise ValueError("Filename is invalid after sanitization.")

    if len(leaf) > max_length:
        dot = leaf.rfind(".")
        if dot > 0 and (len(leaf) - dot) <= 16:
            ext = leaf[dot:]
            stem_max = max(1, max_length - len(ext))
            leaf = leaf[:stem_max] + ext
        else:
            leaf = leaf[:max_length]
    return leaf


def extract_extension(filename: str) -> str:
    """Extract lowercase file extension (including leading dot) from a sanitized filename."""
    safe = sanitize_filename(filename)
    dot = safe.rfind(".")
    if dot <= 0 or dot == len(safe) - 1:
        return ""
    ext = safe[dot:].lower()
    return ext if len(ext) <= 32 else ext[:32]


def validate_safe_extension(filename: str) -> str:
    """Return normalized safe extension or raise ValueError for blocked executable/script types."""
    ext = extract_extension(filename)
    if ext in BLOCKED_EXTENSIONS:
        raise ValueError(f"File extension {ext!r} is forbidden.")
    return ext


def build_content_disposition(
    filename: str,
    *,
    disposition: Literal["attachment", "inline"] = "attachment",
) -> str:
    """Build an RFC 5987 hardened Content-Disposition header value."""
    if disposition not in ("attachment", "inline"):
        raise ValueError(f"Unsupported disposition: {disposition!r}.")
    safe_name = sanitize_filename(filename)
    ascii_fallback = _ASCII_FALLBACK_RE.sub("_", safe_name).strip("._") or "download"
    encoded_utf8 = quote(safe_name, safe="")
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_utf8}'


def _looks_like_text(sample: bytes) -> bool:
    if not sample or b"\x00" in sample:
        return False
    try:
        decoded = sample.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if not decoded:
        return False
    control_count = sum(
        1 for ch in decoded if ord(ch) < 32 and ch not in ("\t", "\n", "\r")
    )
    return (control_count / len(decoded)) <= 0.02


def detect_mime_from_magic(header: bytes) -> str:
    """Detect MIME type from leading magic bytes, flagging executables and HTML/SVG."""
    if not header:
        return "application/octet-stream"

    # Reject dangerous executable binary headers first.
    if header.startswith(b"\x7fELF"):
        return "application/x-executable"
    if header.startswith(b"MZ"):
        return "application/x-dosexec"
    if header.startswith(_MACHO_MAGICS):
        return "application/x-mach-binary"
    if header.startswith(b"\x00asm"):
        return "application/wasm"
    if header.startswith(b"#!"):
        return "application/x-shellscript"

    # Strip UTF-8 BOM before sniffing markup.
    sniff = header[3:] if header.startswith(b"\xef\xbb\xbf") else header
    if _HTML_SVG_SNIFF_RE.match(sniff):
        lower_prefix = sniff.lstrip()[:64].lower()
        if lower_prefix.startswith(b"<svg"):
            return "image/svg+xml"
        if lower_prefix.startswith(b"<?xml"):
            if b"<svg" in sniff[:512].lower():
                return "image/svg+xml"
            return "application/xml"
        return "text/html"

    # Safe binary media & document signatures.
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        return "audio/wav"
    if header.startswith(b"%PDF-"):
        return "application/pdf"
    if header.startswith(_ZIP_MAGICS):
        return "application/zip"
    if header.startswith(b"\x1f\x8b"):
        return "application/gzip"
    if header.startswith(b"ID3") or (
        len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0
    ):
        return "audio/mpeg"
    if header.startswith(b"OggS"):
        return "audio/ogg"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        return "video/mp4"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"

    if _looks_like_text(sniff):
        return "text/plain"
    return "application/octet-stream"


def validate_declared_mime(
    declared_content_type: str,
    *,
    filename: str,
    allowlist: frozenset[str] = DEFAULT_ALLOWED_MIME_TYPES,
) -> str:
    """Validate declared MIME type and filename extension before issuing upload URL."""
    validate_safe_extension(filename)
    normalized = normalize_mime_type(declared_content_type)
    if normalized in BLOCKED_MIME_TYPES:
        raise ValueError(f"Content type {normalized!r} is forbidden.")
    if normalized not in allowlist:
        raise ValueError(f"Content type {normalized!r} is not permitted.")
    return normalized


def validate_magic_and_mime(
    header: bytes,
    *,
    declared_content_type: str,
    filename: str,
    allowlist: frozenset[str] = DEFAULT_ALLOWED_MIME_TYPES,
) -> str:
    """Verify file magic bytes match the declared allowlisted MIME type."""
    normalized_declared = validate_declared_mime(
        declared_content_type,
        filename=filename,
        allowlist=allowlist,
    )
    detected = detect_mime_from_magic(header)
    if detected in BLOCKED_MIME_TYPES:
        raise ValueError(f"Detected dangerous content type {detected!r}.")
    if detected == normalized_declared:
        return detected
    if detected == "application/zip" and normalized_declared in _OOXML_MIME_TYPES:
        return normalized_declared
    if detected == "text/plain" and normalized_declared in _TEXT_FAMILY_MIMES:
        return normalized_declared
    raise ValueError(
        f"Uploaded content type mismatch: declared {normalized_declared!r}, detected {detected!r}."
    )


def compute_sha256_file(path: Path, *, chunk_size: int = 65_536) -> tuple[str, int]:
    """Stream a local file from disk and return `(sha256_hex, total_bytes)`."""
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


async def compute_sha256_stream(stream: AsyncIterator[bytes]) -> tuple[str, int]:
    """Consume an async byte stream and return `(sha256_hex, total_bytes)`."""
    digest = hashlib.sha256()
    total = 0
    async for chunk in stream:
        if chunk:
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total
