"""RS256 JWT keypair manager, kid rotation ring, and strict header/audience validation."""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from platform_core.clock import Clock, SystemClock

JWT_ALGORITHM = "RS256"
BANNED_JWT_HEADERS: frozenset[str] = frozenset({"jku", "x5u", "jwk", "x5c"})
ALLOWED_JWT_CLAIMS: frozenset[str] = frozenset(
    {"sub", "sid", "jti", "iss", "aud", "iat", "nbf", "exp", "typ"}
)


class InvalidTokenError(ValueError):
    """Raised whenever a JWT fails header, signature, claim, audience, or expiry checks."""

    def __init__(self, message: str, *, code: str = "TOKEN_INVALID") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class KeyEntry:
    """Single RSA key slot in the local kid verification ring."""

    kid: str
    public_key_pem: bytes
    private_key_pem: bytes | None = None
    retire_after: datetime | None = None


def generate_rsa_keypair_pem(key_size: int = 2048) -> tuple[bytes, bytes]:
    """Generate an RSA private/public PEM keypair for RS256 signing."""
    if key_size < 2048:
        raise ValueError("RSA key_size must be >= 2048.")
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=key_size)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_pem, public_pem


def _decode_b64url_json(segment: str) -> dict[str, Any]:
    padded = segment + "=" * (-len(segment) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise InvalidTokenError("Malformed JWT header.") from exc
    if not isinstance(parsed, dict):
        raise InvalidTokenError("JWT header must be a JSON object.")
    return parsed


def _inspect_and_validate_header(token: str) -> str:
    """Strictly inspect raw JWT header BEFORE any crypto verification; return `kid`."""
    if not isinstance(token, str) or token.count(".") != 2:
        raise InvalidTokenError("Malformed JWT structure.")
    header_segment = token.split(".", 1)[0]
    if not header_segment:
        raise InvalidTokenError("Missing JWT header.")
    header = _decode_b64url_json(header_segment)

    alg = header.get("alg")
    if not isinstance(alg, str) or alg != JWT_ALGORITHM:
        raise InvalidTokenError("Unsupported or forbidden JWT algorithm.", code="TOKEN_INVALID")

    for forbidden in BANNED_JWT_HEADERS:
        if forbidden in header:
            raise InvalidTokenError(
                f"Forbidden JWT header parameter '{forbidden}'.",
                code="TOKEN_INVALID",
            )

    kid = header.get("kid")
    if not isinstance(kid, str) or not kid.strip():
        raise InvalidTokenError("Missing JWT key identifier (kid).", code="TOKEN_INVALID")
    return kid.strip()


class JwtKeyManager:
    """Local RS256 signer and kid verification ring with bounded rotation grace window."""

    def __init__(
        self,
        *,
        issuer: str,
        active_kid: str,
        private_key_pem: bytes,
        public_key_pem: bytes,
        clock_skew_seconds: int = 30,
        clock: Clock | None = None,
    ) -> None:
        if not issuer.strip():
            raise ValueError("issuer must be non-empty.")
        if not active_kid.strip():
            raise ValueError("active_kid must be non-empty.")
        if clock_skew_seconds < 0:
            raise ValueError("clock_skew_seconds must be >= 0.")
        self.issuer = issuer.strip()
        self.clock_skew_seconds = clock_skew_seconds
        self._clock: Clock = clock or SystemClock()
        self._active_kid = active_kid.strip()
        self._keys: dict[str, KeyEntry] = {
            self._active_kid: KeyEntry(
                kid=self._active_kid,
                public_key_pem=public_key_pem,
                private_key_pem=private_key_pem,
                retire_after=None,
            )
        }

    @property
    def active_kid(self) -> str:
        return self._active_kid

    @property
    def known_kids(self) -> tuple[str, ...]:
        return tuple(self._keys.keys())

    def register_verification_key(
        self,
        kid: str,
        public_key_pem: bytes,
        *,
        retire_after: datetime | None = None,
    ) -> None:
        """Add or update a public key for verification in the local ring."""
        if not kid.strip():
            raise ValueError("kid must be non-empty.")
        self._keys[kid.strip()] = KeyEntry(
            kid=kid.strip(),
            public_key_pem=public_key_pem,
            private_key_pem=None,
            retire_after=retire_after,
        )

    def rotate_signing_key(
        self,
        new_kid: str,
        new_private_key_pem: bytes,
        new_public_key_pem: bytes,
        *,
        previous_access_ttl_seconds: int,
    ) -> datetime:
        """Promote a new active RS256 signing key and keep the old key for the grace window.

        Grace window = `previous_access_ttl_seconds + clock_skew_seconds`.
        """
        cleaned_kid = new_kid.strip()
        if not cleaned_kid or cleaned_kid in self._keys:
            raise ValueError("new_kid must be non-empty and unique.")
        if previous_access_ttl_seconds < 0:
            raise ValueError("previous_access_ttl_seconds must be >= 0.")

        now = self._clock.now()
        grace_until = now + timedelta(
            seconds=previous_access_ttl_seconds + self.clock_skew_seconds
        )
        old = self._keys[self._active_kid]
        self._keys[self._active_kid] = KeyEntry(
            kid=old.kid,
            public_key_pem=old.public_key_pem,
            private_key_pem=None,
            retire_after=grace_until,
        )
        self._keys[cleaned_kid] = KeyEntry(
            kid=cleaned_kid,
            public_key_pem=new_public_key_pem,
            private_key_pem=new_private_key_pem,
            retire_after=None,
        )
        self._active_kid = cleaned_kid
        return grace_until

    def prune_retired_keys(self) -> list[str]:
        """Remove verification keys whose grace window has expired."""
        now = self._clock.now()
        removed: list[str] = []
        for kid in list(self._keys.keys()):
            if kid == self._active_kid:
                continue
            entry = self._keys[kid]
            if entry.retire_after is not None and now >= entry.retire_after:
                del self._keys[kid]
                removed.append(kid)
        return removed

    def issue_access_token(
        self,
        *,
        sub: str,
        sid: str,
        audience: str,
        ttl_seconds: int,
        typ: str = "access",
        jti: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Mint a minimal-claim RS256 access token with zero PII."""
        if not sub or not sid or not audience:
            raise ValueError("sub, sid, and audience must be non-empty.")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0.")
        active = self._keys[self._active_kid]
        if active.private_key_pem is None:
            raise RuntimeError("Active signing key lacks a private key.")

        now_ts = int(self._clock.now().timestamp())
        claims: dict[str, Any] = {
            "sub": sub,
            "sid": sid,
            "jti": jti or uuid.uuid4().hex,
            "iss": self.issuer,
            "aud": audience,
            "iat": now_ts,
            "nbf": now_ts,
            "exp": now_ts + ttl_seconds,
            "typ": typ,
        }
        token = jwt.encode(
            claims,
            active.private_key_pem,
            algorithm=JWT_ALGORITHM,
            headers={"kid": self._active_kid, "typ": "JWT"},
        )
        return token, claims

    def verify_access_token(
        self,
        token: str,
        *,
        expected_audience: str,
        expected_typ: str = "access",
    ) -> dict[str, Any]:
        """Strictly verify header, kid ring, RS256 signature, iss/aud/exp/nbf, and claims."""
        kid = _inspect_and_validate_header(token)
        entry = self._keys.get(kid)
        if entry is None:
            raise InvalidTokenError("Unknown JWT signing key.", code="TOKEN_INVALID")
        now = self._clock.now()
        if entry.retire_after is not None and now >= entry.retire_after:
            raise InvalidTokenError("JWT signing key has retired.", code="TOKEN_EXPIRED")

        try:
            # Verify signature and standard claims using the explicit RS256 algorithm allowlist.
            payload = jwt.decode(
                token,
                entry.public_key_pem,
                algorithms=[JWT_ALGORITHM],
                audience=expected_audience,
                issuer=self.issuer,
                leeway=self.clock_skew_seconds,
                options={
                    "require": ["sub", "sid", "jti", "iss", "aud", "iat", "nbf", "exp", "typ"],
                    "verify_signature": True,
                    "verify_exp": False,
                    "verify_nbf": False,
                    "verify_iat": False,
                    "verify_aud": True,
                    "verify_iss": True,
                },
            )
        except jwt.InvalidAudienceError as exc:
            raise InvalidTokenError("Invalid JWT audience.", code="TOKEN_INVALID") from exc
        except jwt.InvalidIssuerError as exc:
            raise InvalidTokenError("Invalid JWT issuer.", code="TOKEN_INVALID") from exc
        except jwt.PyJWTError as exc:
            raise InvalidTokenError("JWT verification failed.", code="TOKEN_INVALID") from exc

        def _require_int_claim(name: str) -> int:
            raw = payload.get(name)
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise InvalidTokenError(
                    f"JWT claim '{name}' must be an integer timestamp.",
                    code="TOKEN_INVALID",
                )
            return raw

        now_ts = int(now.timestamp())
        iat_ts = _require_int_claim("iat")
        exp_ts = _require_int_claim("exp")
        nbf_ts = _require_int_claim("nbf")
        if iat_ts > now_ts + self.clock_skew_seconds:
            raise InvalidTokenError("JWT issued-at time is in the future.", code="TOKEN_INVALID")
        if now_ts > exp_ts + self.clock_skew_seconds:
            raise InvalidTokenError("JWT has expired.", code="TOKEN_EXPIRED")
        if now_ts < nbf_ts - self.clock_skew_seconds:
            raise InvalidTokenError("JWT is not yet valid.", code="TOKEN_INVALID")

        if payload.get("typ") != expected_typ:
            raise InvalidTokenError("Unexpected JWT token type.", code="TOKEN_INVALID")

        extra_claims = set(payload.keys()) - ALLOWED_JWT_CLAIMS
        if extra_claims:
            raise InvalidTokenError("Unexpected claims present in JWT.", code="TOKEN_INVALID")

        return payload
