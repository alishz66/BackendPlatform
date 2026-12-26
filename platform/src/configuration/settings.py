"""Typed Pydantic Settings model for Backend Core Platform."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from platform_core.schemas import AuthMode

Environment = Literal["development", "test", "staging", "production"]

SECRET_FIELDS: dict[str, str] = {
    "db_url": "DB_URL",
    "redis_cache_url": "REDIS_CACHE_URL",
    "redis_control_url": "REDIS_CONTROL_URL",
    "jwt_private_key": "JWT_PRIVATE_KEY",
    "jwt_public_key": "JWT_PUBLIC_KEY",
    "session_secret": "SESSION_SECRET",
    "encryption_master_key": "ENCRYPTION_MASTER_KEY",
    "sms_api_key": "SMS_API_KEY",
    "smtp_password": "SMTP_PASSWORD",
    "s3_secret_key": "S3_SECRET_KEY",
    "ai_api_key": "AI_API_KEY",
    "payment_merchant_secret": "PAYMENT_MERCHANT_SECRET",
}

NON_SECRET_URL_FIELDS: tuple[str, ...] = ("app_url",)
ORIGIN_LIST_FIELDS: tuple[str, ...] = (
    "web_origins",
    "admin_origins",
    "ws_allowed_origins",
    "storage_cors",
)


def _parse_str_tuple(value: Any) -> tuple[str, ...]:
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return ()
        return tuple(item.strip() for item in stripped.split(",") if item.strip())
    if isinstance(value, (list, tuple, set)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    raise ValueError("Expected a comma-separated string or sequence of strings.")


class Settings(BaseSettings):
    """Platform configuration loaded via load_settings() or environment defaults."""

    model_config = SettingsConfigDict(
        extra="ignore",
        populate_by_name=True,
        frozen=True,
        validate_default=True,
    )

    # Identity & runtime mode
    app_id: str = "core"
    environment: Environment = "development"
    debug: bool = False
    docs_enabled: bool = False
    mock_mode: bool = False
    sandbox_mode: bool = False
    auth_mode: AuthMode = "required"
    currency: str = "IRR"
    enabled_modules: tuple[str, ...] = ()
    channels: tuple[str, ...] = ("web",)
    providers: tuple[str, ...] = ()

    # Network & CORS allowlists (ADR-03)
    app_url: str | None = None
    admin_domain: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    trusted_proxy_ips: tuple[str, ...] = ()
    web_origins: tuple[str, ...] = ()
    admin_origins: tuple[str, ...] = ()
    ws_allowed_origins: tuple[str, ...] = ()
    storage_cors: tuple[str, ...] = ()
    cors_allow_credentials: bool = True

    # Secrets & external connection strings (never exposed via repr)
    db_url: SecretStr | None = None
    redis_cache_url: SecretStr | None = None
    redis_control_url: SecretStr | None = None
    jwt_private_key: SecretStr | None = None
    jwt_public_key: SecretStr | None = None
    session_secret: SecretStr | None = None
    encryption_master_key: SecretStr | None = None
    sms_api_key: SecretStr | None = None
    smtp_password: SecretStr | None = None
    s3_secret_key: SecretStr | None = None
    ai_api_key: SecretStr | None = None
    payment_merchant_secret: SecretStr | None = None

    # Arbitrary module-scoped secrets resolved via *_FILE (kept masked)
    extra_secrets: dict[str, SecretStr] = Field(default_factory=dict)

    # Non-fatal deprecation messages recorded during loading (e.g., D-10)
    deprecation_warnings: tuple[str, ...] = ()

    @field_validator(
        "enabled_modules",
        "channels",
        "providers",
        "allowed_hosts",
        "trusted_proxy_ips",
        "web_origins",
        "admin_origins",
        "ws_allowed_origins",
        "storage_cors",
        mode="before",
    )
    @classmethod
    def _coerce_tuple(cls, value: Any) -> tuple[str, ...]:
        return _parse_str_tuple(value)

    @field_validator("admin_domain", mode="before")
    @classmethod
    def _normalize_admin_domain(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip().lower()
        return cleaned or None

    @field_validator("environment", mode="before")
    @classmethod
    def _normalize_environment(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    def get_secret_value(self, field_name: str) -> str | None:
        """Safely retrieve a raw secret value by field name without exposing it in repr."""
        if field_name in SECRET_FIELDS:
            secret = getattr(self, field_name)
            return secret.get_secret_value() if isinstance(secret, SecretStr) else None
        extra = self.extra_secrets.get(field_name)
        return extra.get_secret_value() if isinstance(extra, SecretStr) else None

    def to_public_config_dict(self) -> dict[str, Any]:
        """Return safe non-secret metadata suitable for diagnostics."""
        return {
            "app_id": self.app_id,
            "environment": self.environment,
            "auth_mode": self.auth_mode,
            "currency": self.currency,
            "enabled_modules": list(self.enabled_modules),
            "channels": list(self.channels),
            "providers": list(self.providers),
        }
