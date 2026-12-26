"""Unit & contract tests for T-1.1 core foundation.

Import root note: pytest loads `pythonpath = ["platform/src", "platform/packages"]`
from `pyproject.toml`, keeping Python's stdlib `platform` module unshadowed.
"""

from __future__ import annotations

import platform as stdlib_platform
import warnings
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from pydantic import ValidationError

from configuration import load_settings
from core.main import create_app
from feature_flags import FeatureFlagConflictError, FeatureFlagService
from platform_core.clock import ensure_utc, format_rfc3339, utc_now
from platform_core.context import DEFAULT_REQUEST_ID_HEADER
from platform_core.errors import (
    ConfigError,
    ProductionGuardrailError,
    SecretConflictError,
    StartupError,
)
from platform_core.ports import HealthCheckResult
from platform_core.schemas import Config, CursorPage, Error, Ok
from registry import (
    LifecycleHooks,
    ModuleManifest,
    ModuleRegistry,
    RouterMount,
    build_core_registry,
)


class _StaticHealthCheck:
    def __init__(
        self,
        name: str,
        *,
        ok: bool,
        required: bool,
        raise_error: bool = False,
    ) -> None:
        self._name = name
        self._ok = ok
        self._required = required
        self._raise_error = raise_error

    @property
    def name(self) -> str:
        return self._name

    @property
    def required(self) -> bool:
        return self._required

    async def check(self) -> HealthCheckResult:
        if self._raise_error:
            raise RuntimeError("sensitive_db_dsn=postgres://user:pass@host/db")
        return HealthCheckResult(name=self._name, ok=self._ok, required=self._required)


def _valid_prod_env() -> dict[str, str]:
    return {
        "ENVIRONMENT": "production",
        "APP_ID": "prod-app",
        "APP_URL": "https://api.myservice.ir",
        "WEB_ORIGINS": "https://app.myservice.ir",
        "ADMIN_ORIGINS": "https://admin.myservice.ir",
        "WS_ALLOWED_ORIGINS": "https://app.myservice.ir",
        "ALLOWED_HOSTS": "api.myservice.ir",
        "DB_URL": "postgresql+asyncpg://app:strongpass@db.internal:5432/appdb",
        "REDIS_CACHE_URL": "redis://cache.internal:6379/0",
        "REDIS_CONTROL_URL": "redis://control.internal:6379/0",
        "SESSION_SECRET": "a-very-strong-unique-session-secret-001",
        "ENCRYPTION_MASTER_KEY": "a-very-strong-unique-master-key-002",
    }


def test_stdlib_platform_not_shadowed() -> None:
    """Ensure local `platform/` directory does not shadow Python stdlib `platform`."""
    assert callable(stdlib_platform.python_version)
    assert stdlib_platform.system() != ""


def test_clock_and_strict_schemas() -> None:
    now = utc_now()
    assert now.tzinfo is UTC
    assert (
        format_rfc3339(
            datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=3, minutes=30)))
        )
        == "2026-01-01T23:34:05Z"
    )
    with pytest.raises(ValueError):
        ensure_utc(datetime(2026, 1, 2, 3, 4, 5))

    page = CursorPage[str](items=["a", "b"], next_cursor="c2", has_more=True)
    assert page.items == ["a", "b"]

    with pytest.raises(ValidationError):
        Config(
            app_id="core",
            modules=["core"],
            auth_mode="public",
            channels=["web"],
            currency="IRR",
            providers=[],
            extra_field="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        Ok(ok=True, extra=1)  # type: ignore[call-arg]


def test_core_only_boot_endpoints_and_openapi_parity() -> None:
    settings = load_settings(
        env={"ENVIRONMENT": "test", "APP_ID": "core-boot", "DOCS_ENABLED": "true"}
    )
    app = create_app(settings=settings)

    with TestClient(app) as client:
        live = client.get("/api/v1/health/live")
        assert live.status_code == 200
        assert Ok.model_validate(live.json()) == Ok(ok=True)
        assert live.headers[DEFAULT_REQUEST_ID_HEADER]

        ready = client.get("/api/v1/health/ready")
        assert ready.status_code == 200
        assert Ok.model_validate(ready.json()) == Ok(ok=True)

        cfg = client.get("/api/v1/config")
        assert cfg.status_code == 200
        parsed = Config.model_validate(cfg.json())
        assert parsed.app_id == "core-boot"
        assert parsed.modules == ["core"]
        assert parsed.auth_mode == "required"
        assert parsed.currency == "IRR"
        assert parsed.providers == []

        schema = client.get("/openapi.json").json()
        assert schema["paths"]["/api/v1/health/live"]["get"]["operationId"] == "get_health_live"
        assert schema["paths"]["/api/v1/health/ready"]["get"]["operationId"] == "get_health_ready"
        assert schema["paths"]["/api/v1/config"]["get"]["operationId"] == "get_config"


def test_readiness_required_vs_optional_health_checks() -> None:
    optional_fail = _StaticHealthCheck("optional_ai", ok=False, required=False)
    reg_opt = build_core_registry(
        [ModuleManifest(module_id="ai", version="1.0.0", health_checks=(optional_fail,))]
    )
    app_opt = create_app(
        settings=load_settings(env={"ENVIRONMENT": "test", "ENABLED_MODULES": "ai"}),
        registry=reg_opt,
    )
    with TestClient(app_opt) as client:
        assert client.get("/api/v1/health/ready").status_code == 200

    required_fail = _StaticHealthCheck("core_db", ok=False, required=True, raise_error=True)
    reg_req = ModuleRegistry()
    reg_req.register(
        ModuleManifest(module_id="core", version="4.0.0", health_checks=(required_fail,))
    )
    app_req = create_app(settings=load_settings(env={"ENVIRONMENT": "test"}), registry=reg_req)
    with TestClient(app_req) as client:
        resp = client.get("/api/v1/health/ready")
        assert resp.status_code == 503
        err = Error.model_validate(resp.json())
        assert err.code == "NOT_READY"
        assert "sensitive_db_dsn" not in resp.text


def test_registry_dag_cycles_and_missing_dependencies() -> None:
    cyclic = ModuleRegistry()
    cyclic.register(ModuleManifest(module_id="a", version="1.0.0", dependencies=("b",)))
    cyclic.register(ModuleManifest(module_id="b", version="1.0.0", dependencies=("a",)))
    with pytest.raises(StartupError, match="Circular"):
        cyclic.resolve_order()

    missing = ModuleRegistry()
    missing.register(ModuleManifest(module_id="a", version="1.0.0", dependencies=("ghost",)))
    with pytest.raises(StartupError, match="unregistered"):
        missing.resolve_order(("a",))

    disabled_dep = ModuleRegistry()
    disabled_dep.register(ModuleManifest(module_id="base", version="1.0.0"))
    disabled_dep.register(
        ModuleManifest(module_id="child", version="1.0.0", dependencies=("base",))
    )
    with pytest.raises(StartupError, match="disabled"):
        disabled_dep.resolve_order(("child",))


def test_disabled_module_omits_routes_hooks_and_requires_zero_secrets() -> None:
    hook_calls: list[str] = []
    secret_router = APIRouter(prefix="/api/v1/billing")

    @secret_router.get("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    async def on_start() -> None:
        hook_calls.append("started")

    billing = ModuleManifest(
        module_id="billing",
        version="4.0.0",
        dependencies=("core",),
        routers=(RouterMount(router=secret_router),),
        lifecycle_hooks=LifecycleHooks(on_startup=(on_start,)),
        required_secrets=("PAYMENT_MERCHANT_SECRET",),
    )
    registry = build_core_registry([billing])

    # Disabled: boots with zero secrets, zero routes, zero lifecycle hooks.
    app = create_app(
        settings=load_settings(
            env={"ENVIRONMENT": "test", "ENABLED_MODULES": "", "DOCS_ENABLED": "true"}
        ),
        registry=registry,
    )
    with TestClient(app) as client:
        assert "/api/v1/billing/ping" not in client.get("/openapi.json").json()["paths"]
        assert client.get("/api/v1/billing/ping").status_code == 404
        assert hook_calls == []

    # Enabled without required secret: fails fast.
    with pytest.raises(ConfigError, match="PAYMENT_MERCHANT_SECRET"):
        create_app(
            settings=load_settings(env={"ENVIRONMENT": "test", "ENABLED_MODULES": "billing"}),
            registry=registry,
        )


def test_config_five_level_precedence_and_secret_conflicts(tmp_path: Path) -> None:
    secret_file = tmp_path / "session_secret.txt"
    secret_file.write_text("file-wins-unique-secret-value-1234", encoding="utf-8")

    settings = load_settings(
        env={
            "ENVIRONMENT": "development",
            "APP_ID": "from-env",
            "CURRENCY": "USD",
            "SESSION_SECRET_FILE": str(secret_file),
        },
        app_config={"APP_ID": "from-app", "CHANNELS": ["web", "mobile"]},
        deploy_config={"APP_ID": "from-deploy"},
    )
    assert settings.app_id == "from-deploy"
    assert settings.currency == "USD"
    assert settings.channels == ("web", "mobile")
    assert settings.get_secret_value("session_secret") == "file-wins-unique-secret-value-1234"
    assert "file-wins-unique-secret-value-1234" not in repr(settings)

    # Matching VAR and VAR_FILE is accepted.
    same = load_settings(
        env={
            "SESSION_SECRET": "file-wins-unique-secret-value-1234",
            "SESSION_SECRET_FILE": str(secret_file),
        }
    )
    assert same.get_secret_value("session_secret") == "file-wins-unique-secret-value-1234"

    # Conflicting VAR and VAR_FILE fails fast without leaking values.
    with pytest.raises(SecretConflictError) as exc_info:
        load_settings(
            env={
                "SESSION_SECRET": "super-secret-inline-conflict",
                "SESSION_SECRET_FILE": str(secret_file),
            }
        )
    assert "super-secret-inline-conflict" not in str(exc_info.value)
    assert "file-wins-unique-secret-value-1234" not in str(exc_info.value)

    # Empty or missing secret file fails fast.
    empty_file = tmp_path / "empty.txt"
    empty_file.write_text("   \n", encoding="utf-8")
    with pytest.raises(SecretConflictError, match="empty"):
        load_settings(env={"SESSION_SECRET_FILE": str(empty_file)})
    with pytest.raises(SecretConflictError, match="missing"):
        load_settings(env={"SESSION_SECRET_FILE": str(tmp_path / "does_not_exist.txt")})


def test_production_guardrails() -> None:
    valid = load_settings(env=_valid_prod_env())
    assert valid.environment == "production"

    cases = [
        ({"DEBUG": "true"}, "DEBUG"),
        ({"DOCS_ENABLED": "true"}, "DOCS_ENABLED"),
        ({"MOCK_MODE": "true"}, "Mock"),
        ({"APP_URL": "https://localhost:8000"}, "localhost"),
        ({"WEB_ORIGINS": "https://app.example.com"}, "example.com"),
        ({"WEB_ORIGINS": "*"}, "Wildcard"),
        ({"ENCRYPTION_MASTER_KEY": "a-very-strong-unique-session-secret-001"}, "Duplicate"),
        ({"SESSION_SECRET": "changeme"}, "weak"),
    ]
    for override, expected in cases:
        env = _valid_prod_env()
        env.update(override)
        with pytest.raises(ProductionGuardrailError, match=expected):
            load_settings(env=env)


def test_legacy_key_deprecation_warnings_and_prod_ambiguity(tmp_path: Path) -> None:
    redis_file = tmp_path / "redis_url.txt"
    redis_file.write_text("redis://cache.dev:6379/0", encoding="utf-8")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        settings = load_settings(
            env={
                "ENVIRONMENT": "development",
                "REDIS_URL_FILE": str(redis_file),
                "CORS_ORIGINS": "https://dev.myservice.ir",
            }
        )
    assert any(issubclass(w.category, DeprecationWarning) for w in caught)
    assert len(settings.deprecation_warnings) == 2
    assert settings.get_secret_value("redis_cache_url") == "redis://cache.dev:6379/0"
    assert settings.get_secret_value("redis_control_url") == "redis://cache.dev:6379/0"
    assert settings.web_origins == ("https://dev.myservice.ir",)

    # Ambiguous legacy + split keys fail fast in production.
    prod_redis = _valid_prod_env()
    prod_redis["REDIS_URL_FILE"] = str(redis_file)
    with (
        warnings.catch_warnings(record=True),
        pytest.raises(ProductionGuardrailError, match="REDIS_URL"),
    ):
        load_settings(env=prod_redis)

    prod_cors = _valid_prod_env()
    prod_cors["CORS_ORIGINS"] = "https://legacy.myservice.ir"
    with (
        warnings.catch_warnings(record=True),
        pytest.raises(ProductionGuardrailError, match="CORS_ORIGINS"),
    ):
        load_settings(env=prod_cors)


def test_feature_flags_non_destructive_toggle_and_version_conflict() -> None:
    service = FeatureFlagService()
    created = service.set_flag("billing_v4", enabled=True, description="Enable billing")
    assert created.version == 1
    assert service.is_enabled("billing_v4") is True

    # Stale version conflict rejected cleanly.
    with pytest.raises(FeatureFlagConflictError):
        service.set_flag("billing_v4", enabled=False, expected_version=99)

    with pytest.raises(FeatureFlagConflictError):
        service.set_flag("billing_v4", enabled=False, expected_version=None)

    disabled = service.set_flag("billing_v4", enabled=False, expected_version=1)
    assert disabled.version == 2
    assert disabled.enabled is False
    assert disabled.description == "Enable billing"
    assert len(service.list_flags()) == 1


def test_exception_handler_hides_secrets_and_propagates_request_id() -> None:
    boom_router = APIRouter(prefix="/api/v1/test")

    @boom_router.get("/boom")
    async def boom() -> dict[str, str]:
        raise RuntimeError("SECRET_TOKEN=top-secret-leak-value")

    reg = build_core_registry(
        [ModuleManifest(module_id="diag", version="1.0.0", routers=(RouterMount(boom_router),))]
    )
    app = create_app(
        settings=load_settings(env={"ENVIRONMENT": "test", "ENABLED_MODULES": "diag"}),
        registry=reg,
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/v1/test/boom", headers={DEFAULT_REQUEST_ID_HEADER: "req-abc-123"})
        assert resp.status_code == 500
        assert resp.headers[DEFAULT_REQUEST_ID_HEADER] == "req-abc-123"
        err = Error.model_validate(resp.json())
        assert err.code == "INTERNAL_ERROR"
        assert err.request_id == "req-abc-123"
        assert "top-secret-leak-value" not in resp.text
        assert "Traceback" not in resp.text
