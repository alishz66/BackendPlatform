"""Sandboxed subprocess document text extraction and token-window chunking (SC-18)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from knowledge.normalize import normalize_persian_text, sanitize_untrusted_text

SUPPORTED_TEXT_CONTENT_TYPES: frozenset[str] = frozenset(
    {
        "text/plain",
        "text/markdown",
        "text/x-markdown",
        "text/html",
        "text/csv",
        "application/json",
    }
)


class ExtractionError(RuntimeError):
    """Base error raised when sandboxed text extraction fails."""


class ExtractionTimeoutError(ExtractionError):
    """Raised when the sandboxed extraction subprocess exceeds timeout_sec."""


class ExtractionUnsupportedError(ExtractionError):
    """Raised when content type or optional PDF extractor is unavailable."""


@dataclass(frozen=True, slots=True)
class ExtractionConfig:
    """Strict resource and chunking caps for sandboxed document extraction."""

    timeout_sec: float = 10.0
    max_memory_mb: int = 256
    max_input_bytes: int = 10 * 1024 * 1024
    max_output_chars: int = 2_000_000
    chunk_size_tokens: int = 500
    chunk_overlap_tokens: int = 75


@dataclass(frozen=True, slots=True)
class ExtractedPage:
    """Single extracted document page (1-indexed)."""

    page: int
    text: str


@dataclass(frozen=True, slots=True)
class TextChunk:
    """Chunk produced by sliding token window preserving page and chunk_index."""

    chunk_index: int
    page: int
    content: str
    normalized_text: str
    token_count: int


# Self-contained worker executed via `python -I -c` with zero secret env inheritance.
_SUBPROCESS_WORKER_CODE = r"""
import base64
import io
import json
import sys

def _apply_memory_limit(max_bytes):
    if max_bytes <= 0:
        return
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (max_bytes, max_bytes))
    except (ImportError, ValueError, OSError):
        pass

def _main():
    raw_in = sys.stdin.buffer.read()
    req = json.loads(raw_in.decode("utf-8"))
    max_mem = int(req.get("max_memory_mb", 256)) * 1024 * 1024
    max_out = int(req.get("max_output_chars", 2_000_000))
    _apply_memory_limit(max_mem)

    sleep_sec = float(req.get("debug_sleep_sec", 0.0))
    if sleep_sec > 0.0:
        import time
        time.sleep(sleep_sec)

    content_type = str(req.get("content_type", "text/plain")).split(";", 1)[0].strip().lower()
    data = base64.b64decode(req["data_b64"].encode("ascii"))

    pages = []
    if content_type == "application/pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            sys.stdout.buffer.write(
                json.dumps(
                    {
                        "ok": False,
                        "error_kind": "unsupported",
                        "message": "PDF extraction requires optional dependency 'pypdf'.",
                    },
                    ensure_ascii=True,
                ).encode("utf-8")
            )
            sys.stdout.buffer.flush()
            return
        reader = PdfReader(io.BytesIO(data))
        for idx, page in enumerate(reader.pages, start=1):
            pages.append({"page": idx, "text": page.extract_text() or ""})
    else:
        if len(data) > 0 and (data.count(b"\x00") / len(data)) > 0.05:
            sys.stdout.buffer.write(
                json.dumps(
                    {
                        "ok": False,
                        "error_kind": "invalid",
                        "message": "Binary payload rejected by text extractor.",
                    },
                    ensure_ascii=True,
                ).encode("utf-8")
            )
            sys.stdout.buffer.flush()
            return
        decoded = data.decode("utf-8", errors="replace")
        # Split form-feed page breaks if present.
        segments = decoded.split("\f")
        for idx, seg in enumerate(segments, start=1):
            pages.append({"page": idx, "text": seg})

    total_chars = 0
    capped_pages = []
    for item in pages:
        txt = str(item["text"])
        remaining = max_out - total_chars
        if remaining <= 0:
            break
        if len(txt) > remaining:
            txt = txt[:remaining]
        total_chars += len(txt)
        capped_pages.append({"page": int(item["page"]), "text": txt})

    sys.stdout.buffer.write(
        json.dumps({"ok": True, "pages": capped_pages}, ensure_ascii=True).encode("utf-8")
    )
    sys.stdout.buffer.flush()

try:
    _main()
except Exception as exc:
    sys.stdout.buffer.write(
        json.dumps(
            {"ok": False, "error_kind": "error", "message": type(exc).__name__},
            ensure_ascii=True,
        ).encode("utf-8")
    )
    sys.stdout.buffer.flush()
    sys.exit(1)
"""


def _build_minimal_env() -> dict[str, str]:
    """Construct minimal non-secret environment for the sandboxed extraction subprocess."""
    env: dict[str, str] = {
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    }
    for safe_key in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR"):
        value = os.environ.get(safe_key)
        if value:
            env[safe_key] = value
    return env


def _run_subprocess_sync(
    payload_bytes: bytes,
    *,
    timeout_sec: float,
) -> tuple[int, bytes, bytes]:
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", _SUBPROCESS_WORKER_CODE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_build_minimal_env(),
        close_fds=True,
    )
    try:
        stdout, stderr = proc.communicate(input=payload_bytes, timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.communicate()
        raise ExtractionTimeoutError(
            f"Sandboxed text extraction exceeded timeout ({timeout_sec}s)."
        ) from exc
    return int(proc.returncode or 0), stdout, stderr


async def extract_document_pages(
    data: bytes,
    *,
    content_type: str,
    config: ExtractionConfig | None = None,
    _debug_sleep_sec: float = 0.0,
) -> list[ExtractedPage]:
    """Extract sanitized text pages from raw bytes in a sandboxed subprocess (SC-18)."""
    cfg = config or ExtractionConfig()
    if cfg.timeout_sec <= 0:
        raise ValueError("timeout_sec must be > 0.")
    if cfg.max_memory_mb < 16:
        raise ValueError("max_memory_mb must be >= 16.")
    if len(data) > cfg.max_input_bytes:
        raise ExtractionError(
            f"Input payload exceeds extraction limit ({cfg.max_input_bytes} bytes)."
        )

    normalized_ct = content_type.split(";", 1)[0].strip().lower()
    if normalized_ct not in SUPPORTED_TEXT_CONTENT_TYPES and normalized_ct != "application/pdf":
        raise ExtractionUnsupportedError(
            f"Unsupported content type for RAG extraction: '{normalized_ct}'."
        )

    request_payload = json.dumps(
        {
            "content_type": normalized_ct,
            "data_b64": base64.b64encode(data).decode("ascii"),
            "max_memory_mb": cfg.max_memory_mb,
            "max_output_chars": cfg.max_output_chars,
            "debug_sleep_sec": _debug_sleep_sec,
        },
        separators=(",", ":"),
    ).encode("utf-8")

    returncode, stdout, _stderr = await asyncio.to_thread(
        _run_subprocess_sync,
        request_payload,
        timeout_sec=cfg.timeout_sec,
    )

    if not stdout:
        raise ExtractionError(f"Extraction subprocess produced no output (exit={returncode}).")

    try:
        response = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ExtractionError("Extraction subprocess returned malformed JSON.") from exc

    if not isinstance(response, dict) or not response.get("ok"):
        error_kind = response.get("error_kind") if isinstance(response, dict) else "error"
        message = (
            str(response.get("message", "Extraction failed."))
            if isinstance(response, dict)
            else "Extraction failed."
        )
        if error_kind == "unsupported":
            raise ExtractionUnsupportedError(message)
        raise ExtractionError(message)

    raw_pages = response.get("pages", [])
    extracted: list[ExtractedPage] = []
    for item in raw_pages:
        if not isinstance(item, dict):
            continue
        page_num = max(1, int(item.get("page", 1)))
        cleaned = sanitize_untrusted_text(str(item.get("text", "")))
        if cleaned:
            extracted.append(ExtractedPage(page=page_num, text=cleaned))
    return extracted


def chunk_pages(
    pages: Sequence[ExtractedPage],
    *,
    chunk_size_tokens: int = 500,
    chunk_overlap_tokens: int = 75,
) -> list[TextChunk]:
    """Chunk extracted pages using a sliding token window preserving page and chunk_index."""
    if chunk_size_tokens < 1:
        raise ValueError("chunk_size_tokens must be >= 1.")
    if chunk_overlap_tokens < 0 or chunk_overlap_tokens >= chunk_size_tokens:
        raise ValueError("chunk_overlap_tokens must satisfy 0 <= overlap < chunk_size_tokens.")

    stride = chunk_size_tokens - chunk_overlap_tokens
    chunks: list[TextChunk] = []
    next_chunk_index = 0

    for page_item in pages:
        sanitized_page = sanitize_untrusted_text(page_item.text)
        tokens = sanitized_page.split()
        if not tokens:
            continue

        start = 0
        while start < len(tokens):
            window = tokens[start : start + chunk_size_tokens]
            if not window:
                break
            content = " ".join(window)
            normalized = normalize_persian_text(content)
            chunks.append(
                TextChunk(
                    chunk_index=next_chunk_index,
                    page=max(1, int(page_item.page)),
                    content=content,
                    normalized_text=normalized,
                    token_count=len(window),
                )
            )
            next_chunk_index += 1
            if start + chunk_size_tokens >= len(tokens):
                break
            start += stride

    return chunks


__all__ = [
    "SUPPORTED_TEXT_CONTENT_TYPES",
    "ExtractedPage",
    "ExtractionConfig",
    "ExtractionError",
    "ExtractionTimeoutError",
    "ExtractionUnsupportedError",
    "TextChunk",
    "chunk_pages",
    "extract_document_pages",
]
