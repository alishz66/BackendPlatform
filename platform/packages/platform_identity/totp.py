"""pyotp TOTP verification with Redis Control anti-replay and CLI enrollment helper (D-08)."""

from __future__ import annotations

import hmac
from dataclasses import dataclass

import pyotp

from cache.clients import RedisControlClient
from platform_core.clock import Clock, SystemClock
from platform_identity.normalize import normalize_digits


@dataclass(frozen=True, slots=True)
class TotpEnrollmentResult:
    """Out-of-band CLI enrollment payload (NEVER returned over HTTP APIs, D-08)."""

    secret_base32: str
    provisioning_uri: str


def build_cli_totp_enrollment(
    *,
    account_name: str,
    issuer_name: str,
    secret_base32: str | None = None,
) -> TotpEnrollmentResult:
    """Generate TOTP enrollment data for CLI / out-of-band admin provisioning ONLY."""
    if not account_name.strip() or not issuer_name.strip():
        raise ValueError("account_name and issuer_name must be non-empty.")
    secret = secret_base32 or pyotp.random_base32(length=32)
    totp = pyotp.TOTP(secret, digits=6, interval=30)
    uri = totp.provisioning_uri(name=account_name.strip(), issuer_name=issuer_name.strip())
    return TotpEnrollmentResult(secret_base32=secret, provisioning_uri=uri)


class TotpService:
    """Verify RFC 6238 TOTP codes with Redis Control time-step anti-replay."""

    def __init__(
        self,
        *,
        interval_seconds: int = 30,
        valid_window: int = 1,
        clock: Clock | None = None,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be > 0.")
        if valid_window < 0 or valid_window > 2:
            raise ValueError("valid_window must be between 0 and 2.")
        self.interval_seconds = interval_seconds
        self.valid_window = valid_window
        self._clock: Clock = clock or SystemClock()

    def _matching_time_step(self, secret_base32: str, code: str) -> int | None:
        normalized = normalize_digits(code.strip())
        if len(normalized) != 6 or not normalized.isdigit():
            return None
        totp = pyotp.TOTP(secret_base32, digits=6, interval=self.interval_seconds)
        now = self._clock.now()
        current_step = int(now.timestamp()) // self.interval_seconds
        for offset in range(-self.valid_window, self.valid_window + 1):
            candidate_step = current_step + offset
            if candidate_step < 0:
                continue
            expected = totp.at(candidate_step * self.interval_seconds)
            if hmac.compare_digest(expected, normalized):
                return candidate_step
        return None

    async def verify_and_claim(
        self,
        *,
        principal_id: str,
        secret_base32: str,
        code: str,
        redis_control: RedisControlClient,
    ) -> bool:
        """Verify TOTP code and atomically claim its RFC 6238 time-step to block replay."""
        matched_step = self._matching_time_step(secret_base32, code)
        if matched_step is None:
            return False
        ttl_seconds = self.interval_seconds * (self.valid_window * 2 + 2)
        return await redis_control.claim_totp_timestep(
            principal_id,
            matched_step,
            ttl_seconds=ttl_seconds,
        )
