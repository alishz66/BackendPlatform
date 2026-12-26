"""Antivirus scanner protocol, MockClamAVScanner, and ClamAVTcpScanner stub."""

from __future__ import annotations

import asyncio
import struct
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from platform_storage.validation import SYNC_AV_TIMEOUT_SEC

ScanVerdict = Literal["clean", "quarantined", "scan_failed"]

EICAR_SIGNATURE = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


@dataclass(frozen=True, slots=True)
class ScanResult:
    """Outcome returned by an antivirus inspection pass."""

    verdict: ScanVerdict
    signature: str | None = None
    detail: str | None = None
    engine: str = "mock-clamav"


@runtime_checkable
class AntivirusScanner(Protocol):
    """Protocol for pluggable antivirus inspection engines."""

    async def scan_stream(
        self,
        stream: AsyncIterator[bytes],
        *,
        timeout_sec: float = SYNC_AV_TIMEOUT_SEC,
    ) -> ScanResult: ...

    async def scan_bytes(
        self,
        data: bytes,
        *,
        timeout_sec: float = SYNC_AV_TIMEOUT_SEC,
    ) -> ScanResult: ...


class MockClamAVScanner:
    """Deterministic offline AV scanner detecting EICAR even across chunk boundaries."""

    def __init__(
        self,
        *,
        force_verdict: ScanVerdict | None = None,
        simulate_timeout: bool = False,
        simulate_error: bool = False,
        extra_signatures: tuple[bytes, ...] = (),
    ) -> None:
        self._force_verdict = force_verdict
        self._simulate_timeout = simulate_timeout
        self._simulate_error = simulate_error
        self._signatures: tuple[bytes, ...] = (EICAR_SIGNATURE, *extra_signatures)
        self._max_sig_len = max((len(sig) for sig in self._signatures), default=0)

    async def scan_stream(
        self,
        stream: AsyncIterator[bytes],
        *,
        timeout_sec: float = SYNC_AV_TIMEOUT_SEC,
    ) -> ScanResult:
        if self._simulate_timeout:
            return ScanResult(
                verdict="scan_failed",
                detail="Antivirus scan timed out.",
                engine="mock-clamav",
            )
        if self._simulate_error:
            return ScanResult(
                verdict="scan_failed",
                detail="Antivirus engine returned an internal error.",
                engine="mock-clamav",
            )

        async def _inspect() -> ScanResult:
            tail = b""
            found_sig: str | None = None
            async for chunk in stream:
                if not chunk:
                    continue
                if found_sig is not None:
                    # Drain remaining chunks so upstream single-pass hashers finish accurately.
                    continue
                window = tail + chunk
                for sig in self._signatures:
                    if sig in window:
                        found_sig = (
                            "Eicar-Test-Signature"
                            if sig == EICAR_SIGNATURE
                            else "Custom-Test-Signature"
                        )
                        break
                overlap = max(0, self._max_sig_len - 1)
                tail = window[-overlap:] if overlap else b""

            if self._force_verdict == "quarantined":
                return ScanResult(
                    verdict="quarantined",
                    signature="Forced-Quarantine",
                    detail="Scanner configured to quarantine.",
                    engine="mock-clamav",
                )
            if self._force_verdict == "scan_failed":
                return ScanResult(
                    verdict="scan_failed",
                    detail="Scanner configured to fail.",
                    engine="mock-clamav",
                )
            if found_sig is not None:
                return ScanResult(
                    verdict="quarantined",
                    signature=found_sig,
                    detail="Malware signature detected.",
                    engine="mock-clamav",
                )
            return ScanResult(verdict="clean", engine="mock-clamav")

        try:
            return await asyncio.wait_for(_inspect(), timeout=timeout_sec)
        except TimeoutError:
            return ScanResult(
                verdict="scan_failed",
                detail="Antivirus scan exceeded timeout budget.",
                engine="mock-clamav",
            )
        except Exception as exc:
            return ScanResult(
                verdict="scan_failed",
                detail=f"Antivirus scan error: {type(exc).__name__}",
                engine="mock-clamav",
            )

    async def scan_bytes(
        self,
        data: bytes,
        *,
        timeout_sec: float = SYNC_AV_TIMEOUT_SEC,
    ) -> ScanResult:
        async def _single() -> AsyncIterator[bytes]:
            yield data

        return await self.scan_stream(_single(), timeout_sec=timeout_sec)


class ClamAVTcpScanner:
    """ClamAV clamd INSTREAM TCP scanner stub.

    Live daemon verification is ``EXTERNAL_VERIFICATION_REQUIRED``.
    """

    EXTERNAL_VERIFICATION_REQUIRED = True

    def __init__(self, *, host: str = "127.0.0.1", port: int = 3310) -> None:
        if not host.strip():
            raise ValueError("ClamAV host must be non-empty.")
        if port < 1 or port > 65535:
            raise ValueError("ClamAV port must be in [1, 65535].")
        self._host = host.strip()
        self._port = port

    async def scan_stream(
        self,
        stream: AsyncIterator[bytes],
        *,
        timeout_sec: float = SYNC_AV_TIMEOUT_SEC,
    ) -> ScanResult:
        async def _talk() -> ScanResult:
            reader, writer = await asyncio.open_connection(self._host, self._port)
            try:
                writer.write(b"zINSTREAM\x00")
                async for chunk in stream:
                    if not chunk:
                        continue
                    writer.write(struct.pack("!I", len(chunk)))
                    writer.write(chunk)
                writer.write(struct.pack("!I", 0))
                await writer.drain()
                raw_reply = await reader.readline()
            finally:
                writer.close()
                await writer.wait_closed()

            reply = raw_reply.decode("utf-8", errors="replace").strip("\x00\r\n ")
            if reply.endswith("OK"):
                return ScanResult(verdict="clean", engine="clamd")
            if "FOUND" in reply:
                sig = reply.split(":", 1)[-1].replace("FOUND", "").strip()
                return ScanResult(
                    verdict="quarantined",
                    signature=sig or "unknown",
                    detail="ClamAV detected malware.",
                    engine="clamd",
                )
            return ScanResult(
                verdict="scan_failed",
                detail="Unexpected ClamAV response.",
                engine="clamd",
            )

        try:
            return await asyncio.wait_for(_talk(), timeout=timeout_sec)
        except TimeoutError:
            return ScanResult(
                verdict="scan_failed",
                detail="ClamAV scan timed out.",
                engine="clamd",
            )
        except OSError as exc:
            return ScanResult(
                verdict="scan_failed",
                detail=f"ClamAV unreachable: {type(exc).__name__}",
                engine="clamd",
            )

    async def scan_bytes(
        self,
        data: bytes,
        *,
        timeout_sec: float = SYNC_AV_TIMEOUT_SEC,
    ) -> ScanResult:
        async def _single() -> AsyncIterator[bytes]:
            yield data

        return await self.scan_stream(_single(), timeout_sec=timeout_sec)
