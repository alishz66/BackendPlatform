"""5-level configuration loader, *_FILE secret conflict checks, D-10 & prod guardrails."""

from __future__ import annotations

import json
import os
import warnings
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml
from pydantic import SecretStr, ValidationError

from configuration.settings import (
    NON_SECRET_URL_FIELDS,
    ORIGIN_LIST_FIELDS,
    SECRET_FIELDS,
    Settings,
)
from platform_core.errors import ConfigError, ProductionGuardrailError, SecretConflictError

_LOCALHOST_TOKENS = ("localhost", "127.0.0.1", "0.0.0.0", "::1")
_SAMPLE_DOMAINS = ("example.com", "example.org", "example.net", "test.local", "yourdomain.com")
_WEAK_SECRET_VALUES = frozenset(
    {
        "secret",
        "changeme",
        "password",
        "dev",
        "test",
        "default",
        "placeholder",
        "example",
        "dummy",
        "admin",
        "123456",
        "12345678",
    }
)
_MIN_SYMMETRIC_SECRET_LEN = 16
_SYMMETRIC_SECRET_FIELDS = frozenset({"session_secret", "encryption_master_key"})
_LEGACY_KEYS = ("REDIS_URL", "REDIS_URL_FILE", "CORS_ORIGINS")
_FIELD_BY_ENV: dict[str, str] = {env_key: field for field, env_key in SECRET_FIELDS.items()}
_KNOWN_FIELDS: frozenset[str] = frozenset(Settings.model_fields.keys()) - frozenset(
    {"extra_secrets", "deprecation_warnings"}
)


def load_config_mapping(source: Mapping[str, Any] | Path | str | None) -> dict[str, Any]:
    """Load a config layer from a dict, JSON file, or YAML file."""
    if source is None:
        return {}
    if isinstance(source, Mapping):
        return {str(k): v for k, v in source.items()}
    path = Path(source)
    if not path.is_file():
        raise ConfigError(f"Configuration file not found: {path.name}.")
    raw_text = path.read_text(encoding="utf-8")
    parsed: Any
    if path.suffix.lower() == ".json":
        parsed = json.loads(raw_text)
    elif path.suffix.lower() in {".yaml", ".yml"}:
        parsed = yaml.safe_load(raw_text)
    else:
        raise ConfigError(f"Unsupported configuration file format: {path.suffix}.")
    if parsed is None:
        return {}
    if not isinstance(parsed, Mapping):
        raise ConfigError(f"Configuration file {path.name} must contain a mapping object.")
    return {str(k): v for k, v in parsed.items()}


def _normalize_layer(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize uppercase/lowercase config keys into canonical keys."""
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            continue
        upper = key.upper()
        lower = key.lower()
        if upper in _LEGACY_KEYS or upper.endswith("_FILE"):
            out[upper] = value
        elif lower in _KNOWN_FIELDS:
            out[lower] = value
        elif upper in _FIELD_BY_ENV:
            out[_FIELD_BY_ENV[upper]] = value
        else:
            out[lower] = value
    return out


def _read_secret_file(key_name: str, file_path_raw: Any) -> str:
    path_str = str(file_path_raw).strip()
    if not path_str:
        raise SecretConflictError(f"Secret file path for '{key_name}_FILE' is empty.")
    path = Path(path_str)
    if not path.is_file():
        raise SecretConflictError(f"Secret file for '{key_name}_FILE' is missing or unreadable.")
    try:
        content = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SecretConflictError(
            f"Secret file for '{key_name}_FILE' is missing or unreadable."
        ) from exc
    if not content:
        raise SecretConflictError(f"Secret file for '{key_name}_FILE' is empty.")
    return content


def _resolve_secret_pair(
    merged: dict[str, Any],
    *,
    field_name: str,
    env_name: str,
) -> str | None:
    file_key = f"{env_name}_FILE"
    plain_raw = merged.get(field_name)
    if plain_raw is None and env_name in merged:
        plain_raw = merged.get(env_name)
    plain_val = str(plain_raw).strip() if plain_raw is not None else None
    if plain_val == "":
        plain_val = None

    has_file = file_key in merged
    if has_file:
        file_val = _read_secret_file(env_name, merged[file_key])
        if plain_val is not None and plain_val != file_val:
            raise SecretConflictError(
                f"Conflicting values provided for '{env_name}' and '{file_key}'."
            )
        return file_val
    return plain_val


def _host_is_forbidden(value: str) -> str | None:
    candidate = value.strip().lower()
    if not candidate:
        return None
    parsed = urlparse(candidate if "://" in candidate else f"https://{candidate}")
    host = (parsed.hostname or candidate).lower().rstrip(".")
    if host in _LOCALHOST_TOKENS or host.endswith(".localhost"):
        return f"localhost ({host})"
    for domain in _SAMPLE_DOMAINS:
        if host == domain or host.endswith(f".{domain}"):
            return f"sample domain ({domain})"
    if host.endswith(".example"):
        return "sample domain (.example)"
    return None


def _validate_production_guardrails(
    settings: Settings,
    *,
    used_legacy_redis: bool,
    used_legacy_cors: bool,
    had_split_redis: bool,
    had_split_cors: bool,
) -> None:
    if settings.environment != "production":
        return

    if settings.debug:
        raise ProductionGuardrailError("DEBUG=true is forbidden in production.")
    if settings.docs_enabled:
        raise ProductionGuardrailError("DOCS_ENABLED=true is forbidden in production.")
    if settings.mock_mode or settings.sandbox_mode:
        raise ProductionGuardrailError("Mock and sandbox modes are forbidden in production.")

    if used_legacy_redis:
        reason = "ambiguous with split keys" if had_split_redis else "cannot isolate cache/control"
        raise ProductionGuardrailError(
            f"Deprecated REDIS_URL/REDIS_URL_FILE is disallowed in production ({reason})."
        )
    if used_legacy_cors and had_split_cors:
        raise ProductionGuardrailError(
            "Ambiguous CORS configuration: CORS_ORIGINS cannot be combined with WEB_ORIGINS."
        )

    for url_field in NON_SECRET_URL_FIELDS:
        url_val = getattr(settings, url_field)
        if url_val:
            hit = _host_is_forbidden(url_val)
            if hit:
                raise ProductionGuardrailError(f"Setting '{url_field}' cannot use {hit} in prod.")

    for host in settings.allowed_hosts:
        if host == "*":
            raise ProductionGuardrailError("Wildcard '*' in allowed_hosts is forbidden in prod.")
        hit = _host_is_forbidden(host)
        if hit:
            raise ProductionGuardrailError(f"Setting 'allowed_hosts' cannot use {hit} in prod.")

    for origin_field in ORIGIN_LIST_FIELDS:
        origins: tuple[str, ...] = getattr(settings, origin_field)
        for origin in origins:
            if origin == "*" and (
                settings.cors_allow_credentials or origin_field != "storage_cors"
            ):
                raise ProductionGuardrailError(
                    f"Wildcard '*' origin in '{origin_field}' is forbidden in production."
                )
            hit = _host_is_forbidden(origin)
            if hit:
                raise ProductionGuardrailError(
                    f"Setting '{origin_field}' cannot use {hit} in production."
                )

    seen_secrets: dict[str, str] = {}
    all_secret_fields: dict[str, str] = {}
    for field_name in SECRET_FIELDS:
        val = settings.get_secret_value(field_name)
        if val is not None:
            all_secret_fields[field_name] = val
    for extra_key, extra_secret in settings.extra_secrets.items():
        all_secret_fields[extra_key] = extra_secret.get_secret_value()

    for field_name, secret_val in all_secret_fields.items():
        cleaned = secret_val.strip()
        if not cleaned:
            raise ProductionGuardrailError(f"Secret '{field_name}' cannot be empty in production.")
        if cleaned.lower() in _WEAK_SECRET_VALUES:
            raise ProductionGuardrailError(f"Secret '{field_name}' uses a weak placeholder value.")
        if field_name in {"db_url", "redis_cache_url", "redis_control_url"}:
            hit = _host_is_forbidden(cleaned)
            if hit:
                raise ProductionGuardrailError(
                    f"Setting '{field_name}' cannot target {hit} in production."
                )
        elif field_name in _SYMMETRIC_SECRET_FIELDS and len(cleaned) < _MIN_SYMMETRIC_SECRET_LEN:
            raise ProductionGuardrailError(
                f"Secret '{field_name}' must be at least {_MIN_SYMMETRIC_SECRET_LEN} characters."
            )
        if cleaned in seen_secrets:
            other = seen_secrets[cleaned]
            raise ProductionGuardrailError(
                f"Duplicate secret value detected between '{other}' and '{field_name}'."
            )
        seen_secrets[cleaned] = field_name


def validate_module_secrets(
    settings: Settings,
    module_secret_requirements: Mapping[str, Sequence[str]],
) -> None:
    """Require secrets strictly for enabled modules; disabled modules require zero secrets."""
    enabled = set(settings.enabled_modules)
    for module_id, required_keys in module_secret_requirements.items():
        if module_id not in enabled:
            continue
        for key in required_keys:
            field_name = _FIELD_BY_ENV.get(key.upper(), key.lower())
            value = settings.get_secret_value(field_name)
            if not value or not value.strip():
                raise ConfigError(
                    f"Enabled module '{module_id}' requires missing secret '{key.upper()}'."
                )


def load_settings(
    *,
    env: Mapping[str, str] | None = None,
    app_config: Mapping[str, Any] | Path | str | None = None,
    deploy_config: Mapping[str, Any] | Path | str | None = None,
    extra_secret_keys: Sequence[str] = (),
    module_secret_requirements: Mapping[str, Sequence[str]] | None = None,
) -> Settings:
    """Load Settings using 5-level precedence: default -> env -> app -> deploy -> *_FILE secret."""
    env_layer = _normalize_layer(os.environ if env is None else env)
    app_layer = _normalize_layer(load_config_mapping(app_config))
    deploy_layer = _normalize_layer(load_config_mapping(deploy_config))

    merged: dict[str, Any] = {}
    merged.update(env_layer)
    merged.update(app_layer)
    merged.update(deploy_layer)

    deprecations: list[str] = []

    # Resolve declared and extra *_FILE secrets (level 5) with conflict fail-fast.
    resolved_secrets: dict[str, SecretStr | None] = {}
    for field_name, env_name in SECRET_FIELDS.items():
        value = _resolve_secret_pair(merged, field_name=field_name, env_name=env_name)
        resolved_secrets[field_name] = SecretStr(value) if value is not None else None

    extra_secrets: dict[str, SecretStr] = {}
    extra_key_names = {k.upper().removesuffix("_FILE") for k in extra_secret_keys}
    for key in list(merged.keys()):
        if key.endswith("_FILE"):
            base = key.removesuffix("_FILE")
            if base != "REDIS_URL" and base not in _FIELD_BY_ENV:
                extra_key_names.add(base)
    for base in sorted(extra_key_names):
        value = _resolve_secret_pair(merged, field_name=base.lower(), env_name=base)
        if value is not None:
            extra_secrets[base.lower()] = SecretStr(value)

    # Legacy key handling (D-10)
    had_split_redis = (
        resolved_secrets["redis_cache_url"] is not None
        or resolved_secrets["redis_control_url"] is not None
    )
    used_legacy_redis = "REDIS_URL" in merged or "REDIS_URL_FILE" in merged
    if used_legacy_redis:
        legacy_redis = _resolve_secret_pair(merged, field_name="redis_url", env_name="REDIS_URL")
        msg = (
            "Deprecated key REDIS_URL/REDIS_URL_FILE detected (D-10); "
            "migrate to split REDIS_CACHE_URL_FILE and REDIS_CONTROL_URL_FILE."
        )
        warnings.warn(msg, DeprecationWarning, stacklevel=2)
        deprecations.append(msg)
        if legacy_redis is not None:
            if resolved_secrets["redis_cache_url"] is None:
                resolved_secrets["redis_cache_url"] = SecretStr(legacy_redis)
            if resolved_secrets["redis_control_url"] is None:
                resolved_secrets["redis_control_url"] = SecretStr(legacy_redis)

    had_split_cors = "web_origins" in merged and bool(str(merged["web_origins"]).strip())
    used_legacy_cors = "CORS_ORIGINS" in merged
    if used_legacy_cors:
        msg = (
            "Deprecated key CORS_ORIGINS detected (D-10); "
            "migrate to WEB_ORIGINS, ADMIN_ORIGINS, and WS_ALLOWED_ORIGINS."
        )
        warnings.warn(msg, DeprecationWarning, stacklevel=2)
        deprecations.append(msg)
        if not had_split_cors:
            merged["web_origins"] = merged["CORS_ORIGINS"]

    init_data: dict[str, Any] = {k: v for k, v in merged.items() if k in _KNOWN_FIELDS}
    init_data.update(resolved_secrets)
    init_data["extra_secrets"] = extra_secrets
    init_data["deprecation_warnings"] = tuple(deprecations)

    try:
        settings = Settings(**init_data)
    except ValidationError as exc:
        raise ConfigError(
            f"Invalid configuration: {exc.error_count()} validation error(s)."
        ) from exc

    _validate_production_guardrails(
        settings,
        used_legacy_redis=used_legacy_redis,
        used_legacy_cors=used_legacy_cors,
        had_split_redis=had_split_redis,
        had_split_cors=had_split_cors,
    )
    if module_secret_requirements:
        validate_module_secrets(settings, module_secret_requirements)

    return settings
