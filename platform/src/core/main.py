"""FastAPI ASGI factory for the reusable Backend Core Platform (v4.0)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse

from configuration import Settings, load_settings, validate_module_secrets
from feature_flags import FeatureFlagService
from platform_core.context import (
    DEFAULT_REQUEST_ID_HEADER,
    reset_request_id,
    sanitize_request_id,
    set_request_id,
)
from platform_core.errors import (
    ServiceUnavailableError,
    register_exception_handlers,
)
from platform_core.ports import HealthCheckPort
from platform_core.schemas import Config, Error, Ok
from registry import ModuleManifest, ModuleRegistry, build_core_registry

API_PREFIX = "/api/v1"
logger = logging.getLogger("core.main")


def _effective_enabled_ids(settings: Settings, registry: ModuleRegistry) -> tuple[str, ...]:
    """Always include 'core' plus any configured enabled modules."""
    ids = list(dict.fromkeys(["core", *settings.enabled_modules]))
    # Validate only explicitly requested modules (core is always registered in default registry).
    if "core" not in registry.registered_ids:
        return tuple(dict.fromkeys(settings.enabled_modules))
    return tuple(ids)


def _build_core_router(
    settings: Settings,
    enabled_manifests: list[ModuleManifest],
    health_checks: list[HealthCheckPort],
) -> APIRouter:
    router = APIRouter(prefix=API_PREFIX, tags=["core"])
    enabled_module_ids = [manifest.module_id for manifest in enabled_manifests]

    @router.get(
        "/health/live",
        operation_id="get_health_live",
        response_model=Ok,
        responses={"default": {"model": Error, "description": "Error"}},
    )
    async def get_health_live() -> Ok:
        return Ok(ok=True)

    @router.get(
        "/health/ready",
        operation_id="get_health_ready",
        response_model=Ok,
        responses={"default": {"model": Error, "description": "Error"}},
    )
    async def get_health_ready() -> Ok:
        for check in health_checks:
            try:
                result = await check.check()
                is_ok = result.ok
            except Exception:
                is_ok = False
            if not is_ok and check.required:
                raise ServiceUnavailableError(
                    "One or more required dependencies are unavailable.",
                    code="NOT_READY",
                )
        return Ok(ok=True)

    @router.get(
        "/config",
        operation_id="get_config",
        response_model=Config,
        responses={"default": {"model": Error, "description": "Error"}},
    )
    async def get_config() -> Config:
        return Config(
            app_id=settings.app_id,
            modules=enabled_module_ids,
            auth_mode=settings.auth_mode,
            channels=list(settings.channels),
            currency=settings.currency,
            providers=list(settings.providers),
        )

    return router


def create_app(
    settings: Settings | None = None,
    registry: ModuleRegistry | None = None,
    feature_flags: FeatureFlagService | None = None,
) -> FastAPI:
    """Create the core ASGI app booting cleanly with zero business modules."""
    active_settings = settings or load_settings()
    active_registry = registry or build_core_registry()
    active_flags = feature_flags or FeatureFlagService()

    enabled_ids = _effective_enabled_ids(active_settings, active_registry)
    enabled_manifests = active_registry.resolve_order(enabled_ids)

    # Enforce secrets ONLY for enabled modules; disabled modules require zero secrets.
    secret_requirements = active_registry.required_secrets_map(enabled_ids)
    validate_module_secrets(active_settings, secret_requirements)

    health_checks = active_registry.collect_health_checks(enabled_manifests)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        started: list[ModuleManifest] = []
        try:
            for manifest in enabled_manifests:
                for hook in manifest.lifecycle_hooks.on_startup:
                    await hook()
                started.append(manifest)
            yield
        finally:
            for manifest in reversed(started):
                for hook in reversed(manifest.lifecycle_hooks.on_shutdown):
                    await hook()

    docs_url = "/docs" if active_settings.docs_enabled else None
    redoc_url = "/redoc" if active_settings.docs_enabled else None

    app = FastAPI(
        title="Backend Core Platform",
        version="4.0.0",
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    app.state.settings = active_settings
    app.state.registry = active_registry
    app.state.feature_flags = active_flags
    app.state.enabled_modules = [m.module_id for m in enabled_manifests]

    register_exception_handlers(app)

    @app.middleware("http")
    async def request_id_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        req_id = sanitize_request_id(request.headers.get(DEFAULT_REQUEST_ID_HEADER))
        token = set_request_id(req_id)
        try:
            response = await call_next(request)
        except Exception as exc:
            # Defense-in-depth fallback; never leak tracebacks or raw exception messages.
            logger.error(
                "unhandled_middleware_exception",
                extra={"exception_type": type(exc).__name__, "request_id": req_id},
            )
            response = JSONResponse(
                status_code=500,
                content=Error(
                    code="INTERNAL_ERROR",
                    message="An internal error occurred.",
                    request_id=req_id,
                ).model_dump(exclude_none=True),
            )
        finally:
            reset_request_id(token)
        response.headers[DEFAULT_REQUEST_ID_HEADER] = req_id
        return response

    app.include_router(_build_core_router(active_settings, enabled_manifests, health_checks))
    active_registry.mount_routers(app, enabled_manifests)
    return app
