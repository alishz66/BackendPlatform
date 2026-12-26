"""Pure identity primitives: normalization, Argon2id, RS256 JWT, tokens, OTP, and TOTP."""

from platform_identity.jwt_keys import (
    BANNED_JWT_HEADERS,
    JWT_ALGORITHM,
    InvalidTokenError,
    JwtKeyManager,
    KeyEntry,
    generate_rsa_keypair_pem,
)
from platform_identity.normalize import (
    detect_identifier_kind,
    mask_email,
    mask_mobile,
    normalize_digits,
    normalize_email,
    normalize_identifier,
    normalize_iranian_mobile,
)
from platform_identity.otp import (
    OtpChallenge,
    OtpManager,
    generate_otp_code,
)
from platform_identity.passwords import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    PasswordHasherService,
    PasswordPolicyError,
    validate_password_policy,
)
from platform_identity.tokens import (
    TOKEN_BYTES,
    TokenManager,
    constant_time_equals,
    generate_opaque_token,
    hmac_sha256_hex,
)
from platform_identity.totp import (
    TotpEnrollmentResult,
    TotpService,
    build_cli_totp_enrollment,
)

__all__ = [
    "BANNED_JWT_HEADERS",
    "JWT_ALGORITHM",
    "MAX_PASSWORD_LENGTH",
    "MIN_PASSWORD_LENGTH",
    "TOKEN_BYTES",
    "InvalidTokenError",
    "JwtKeyManager",
    "KeyEntry",
    "OtpChallenge",
    "OtpManager",
    "PasswordHasherService",
    "PasswordPolicyError",
    "TokenManager",
    "TotpEnrollmentResult",
    "TotpService",
    "build_cli_totp_enrollment",
    "constant_time_equals",
    "detect_identifier_kind",
    "generate_opaque_token",
    "generate_otp_code",
    "generate_rsa_keypair_pem",
    "hmac_sha256_hex",
    "mask_email",
    "mask_mobile",
    "normalize_digits",
    "normalize_email",
    "normalize_identifier",
    "normalize_iranian_mobile",
    "validate_password_policy",
]
