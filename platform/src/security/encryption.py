"""Encryption provider port re-export and fail-closed default-null adapter.

Concrete AES-256-GCM envelope encryption ships in V5.0 (T-7.3b).
"""

from __future__ import annotations

from platform_core.errors import ServiceUnavailableError
from platform_core.ports import EncryptionProvider


class NullEncryptionProvider:
    """Fail-closed default adapter refusing encrypt/decrypt until a provider is wired."""

    def encrypt(self, plaintext: bytes, *, context: str = "") -> str:
        del plaintext, context
        raise ServiceUnavailableError(
            "Encryption provider is not configured.",
            code="ENCRYPTION_NOT_CONFIGURED",
        )

    def decrypt(self, ciphertext: str, *, context: str = "") -> bytes:
        del ciphertext, context
        raise ServiceUnavailableError(
            "Encryption provider is not configured.",
            code="ENCRYPTION_NOT_CONFIGURED",
        )


__all__ = ["EncryptionProvider", "NullEncryptionProvider"]
