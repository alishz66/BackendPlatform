"""Shared zero-network Protocol ports for cross-module decoupling (SC-07)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class HealthCheckResult:
    """Result returned by a single readiness health probe."""

    name: str
    ok: bool
    required: bool = False
    detail: str | None = None


@runtime_checkable
class EncryptionProvider(Protocol):
    """Port for field-level encryption implementations."""

    def encrypt(self, plaintext: bytes, *, context: str = "") -> str:
        """Encrypt bytes and return a versioned envelope string."""
        ...

    def decrypt(self, ciphertext: str, *, context: str = "") -> bytes:
        """Decrypt a versioned envelope string back to plaintext bytes."""
        ...


@runtime_checkable
class HealthCheckPort(Protocol):
    """Port for module readiness checks evaluated by /health/ready and ops."""

    @property
    def name(self) -> str:
        """Unique check identifier."""
        ...

    @property
    def required(self) -> bool:
        """Whether failure marks core readiness as 503."""
        ...

    async def check(self) -> HealthCheckResult:
        """Execute the readiness probe safely without raising secrets."""
        ...


@runtime_checkable
class JobsReadPort(Protocol):
    """Read-only port supplying background job diagnostics to ops endpoints."""

    async def list_jobs(
        self,
        *,
        status: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Return bounded job records (implementations must clamp limit <= 100)."""
        ...


@runtime_checkable
class NotificationsReadPort(Protocol):
    """Read-only port supplying delivery logs to admin notifications endpoints."""

    async def list_notifications(
        self,
        *,
        channel: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Return bounded notification delivery records with PII masked."""
        ...


@runtime_checkable
class OpsMetricsPort(Protocol):
    """Read-only port returning low-cardinality operational metrics snapshots."""

    async def snapshot(self) -> Mapping[str, Any]:
        """Return a JSON-serializable operational metrics snapshot."""
        ...
