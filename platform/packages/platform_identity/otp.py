"""CSPRNG 6-digit OTP challenge manager backed by RedisControlClient (zero raw OTP storage)."""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass

from cache.backends import OtpConsumeResult
from cache.clients import RedisControlClient
from platform_identity.normalize import normalize_digits
from platform_identity.tokens import hmac_sha256_hex


@dataclass(frozen=True, slots=True)
class OtpChallenge:
    """Issued OTP metadata returned internally (raw code passed directly to delivery port)."""

    challenge_id: str
    expires_in: int
    retry_after: int


def generate_otp_code(digits: int = 6) -> str:
    """Generate a CSPRNG numeric OTP code (default 6 digits)."""
    if digits != 6:
        raise ValueError("OTP code length is fixed at 6 digits.")
    return f"{secrets.randbelow(1_000_000):06d}"


class OtpManager:
    """Manages single active OTP challenge per `(target, purpose)` using HMAC digests only."""

    def __init__(
        self,
        *,
        hmac_secret: bytes | str,
        ttl_seconds: int = 120,
        max_attempts: int = 5,
        cooldown_seconds: int = 60,
    ) -> None:
        raw = hmac_secret.encode("utf-8") if isinstance(hmac_secret, str) else hmac_secret
        if not raw:
            raise ValueError("hmac_secret must be non-empty.")
        if ttl_seconds <= 0 or max_attempts <= 0 or cooldown_seconds <= 0:
            raise ValueError("ttl_seconds, max_attempts, and cooldown_seconds must be > 0.")
        self._hmac_secret = raw
        self.ttl_seconds = ttl_seconds
        self.max_attempts = max_attempts
        self.cooldown_seconds = cooldown_seconds

    def _active_scope_key(self, target_normalized: str, purpose: str) -> str:
        target_digest = hmac_sha256_hex(
            self._hmac_secret, f"otp_target:{purpose}", target_normalized
        )
        return f"otp_active:{purpose}:{target_digest}"

    @staticmethod
    def _challenge_scope(challenge_id: str, purpose: str) -> str:
        return f"ch:{purpose}:{challenge_id}"

    @staticmethod
    def _challenge_meta_key(challenge_id: str, purpose: str) -> str:
        return f"otp_meta:{purpose}:{challenge_id}"

    async def issue_challenge(
        self,
        redis_control: RedisControlClient,
        *,
        target_normalized: str,
        purpose: str,
        challenge_id: str | None = None,
        skip_storage: bool = False,
    ) -> tuple[OtpChallenge, str | None]:
        """Issue a single active OTP challenge for `(target, purpose)`.

        Returns `(OtpChallenge, raw_code_or_none)`. When `skip_storage=True` (used for
        anti-enumeration when a target is ineligible/absent), no raw code is emitted.
        """
        cid = challenge_id or uuid.uuid4().hex
        if skip_storage:
            return (
                OtpChallenge(
                    challenge_id=cid,
                    expires_in=self.ttl_seconds,
                    retry_after=self.cooldown_seconds,
                ),
                None,
            )

        active_key = redis_control.namespace.key(
            self._active_scope_key(target_normalized, purpose)
        )
        # Invalidate any previously active challenge for the same (target, purpose).
        previous_cid = await redis_control._run(redis_control._backend.get(active_key))
        if previous_cid:
            prev_otp_key = redis_control.namespace.key(
                f"otp:{self._challenge_scope(previous_cid, purpose)}"
            )
            await redis_control._run(redis_control._backend.delete(prev_otp_key))

        raw_code = generate_otp_code()
        scope = self._challenge_scope(cid, purpose)
        await redis_control.store_otp_challenge(
            scope,
            raw_code,
            ttl_seconds=self.ttl_seconds,
            max_attempts=self.max_attempts,
        )
        await redis_control._run(
            redis_control._backend.set(active_key, cid, ex=self.ttl_seconds)
        )
        return (
            OtpChallenge(
                challenge_id=cid,
                expires_in=self.ttl_seconds,
                retry_after=self.cooldown_seconds,
            ),
            raw_code,
        )

    async def verify_challenge(
        self,
        redis_control: RedisControlClient,
        *,
        challenge_id: str,
        purpose: str,
        code: str,
    ) -> OtpConsumeResult:
        """Atomically verify and consume an OTP challenge after Persian/Arabic digit cleanup."""
        normalized_code = normalize_digits(code.strip())
        if len(normalized_code) != 6 or not normalized_code.isdigit():
            # Still consume an attempt slot atomically via a guaranteed non-matching marker.
            normalized_code = "INVALID"
        scope = self._challenge_scope(challenge_id, purpose)
        return await redis_control.verify_otp_challenge(scope, normalized_code)
