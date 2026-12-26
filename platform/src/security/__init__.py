"""Security middleware, CSRF, rate limiting, SSRF guard, and encryption port helpers."""

from security.cors import (
    DEFAULT_ALLOW_HEADERS,
    DEFAULT_ALLOW_METHODS,
    DEFAULT_EXPOSE_HEADERS,
    DEFAULT_MAX_AGE,
    CORSMiddleware,
    is_origin_allowed,
    merge_vary_header,
    normalize_exact_origin,
)
from security.csrf import (
    CSRF_HEADER_NAME,
    CSRFProtector,
    generate_csrf_token,
    require_csrf_token,
    verify_csrf_token,
)
from security.encryption import EncryptionProvider, NullEncryptionProvider
from security.headers import (
    DEFAULT_CSP,
    DEFAULT_MAX_BODY_BYTES,
    DEFAULT_UPLOAD_EXEMPT_PREFIXES,
    HSTS_VALUE,
    MaxBodyBytesMiddleware,
    SecurityHeadersMiddleware,
    TrustedHostAndProxyMiddleware,
    extract_client_ip,
    is_https_request,
)
from security.rate_limit import RateLimitError, rate_limit_dependency
from security.ssrf import SSRFValidationError, is_blocked_ip, validate_outbound_url

__all__ = [
    "CSRF_HEADER_NAME",
    "DEFAULT_ALLOW_HEADERS",
    "DEFAULT_ALLOW_METHODS",
    "DEFAULT_CSP",
    "DEFAULT_EXPOSE_HEADERS",
    "DEFAULT_MAX_AGE",
    "DEFAULT_MAX_BODY_BYTES",
    "DEFAULT_UPLOAD_EXEMPT_PREFIXES",
    "HSTS_VALUE",
    "CORSMiddleware",
    "CSRFProtector",
    "EncryptionProvider",
    "MaxBodyBytesMiddleware",
    "NullEncryptionProvider",
    "RateLimitError",
    "SSRFValidationError",
    "SecurityHeadersMiddleware",
    "TrustedHostAndProxyMiddleware",
    "extract_client_ip",
    "generate_csrf_token",
    "is_blocked_ip",
    "is_https_request",
    "is_origin_allowed",
    "merge_vary_header",
    "normalize_exact_origin",
    "rate_limit_dependency",
    "require_csrf_token",
    "validate_outbound_url",
    "verify_csrf_token",
]
