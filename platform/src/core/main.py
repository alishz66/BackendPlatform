"""FastAPI ASGI factory for the reusable Backend Core Platform (v4.0)."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.responses import HTMLResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from audit import AuditService
from cache.clients import RedisControlClient
from configuration import Settings, load_settings, validate_module_secrets
from feature_flags import FeatureFlagService
from platform_core.context import (
    DEFAULT_REQUEST_ID_HEADER,
    reset_request_id,
    sanitize_request_id,
    set_request_id,
)
from platform_core.errors import ServiceUnavailableError, register_exception_handlers
from platform_core.ports import HealthCheckPort
from platform_core.schemas import Config, Error, Ok
from platform_observability import MetricsRegistry
from registry import ModuleManifest, ModuleRegistry, build_core_registry
from security import (
    DEFAULT_MAX_BODY_BYTES,
    CORSMiddleware,
    MaxBodyBytesMiddleware,
    SecurityHeadersMiddleware,
    TrustedHostAndProxyMiddleware,
)

API_PREFIX = "/api/v1"
logger = logging.getLogger("core.main")

_SWAGGER_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.jsdelivr.net; "
    "font-src 'self' data: https://cdn.jsdelivr.net; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)
_REDOC_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.jsdelivr.net; "
    "font-src 'self' data: https://fonts.gstatic.com https://cdn.jsdelivr.net; "
    "worker-src 'self' blob:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


class RequestIDAndMetricsMiddleware:
    """Outermost pure-ASGI middleware binding Request-ID and recording low-cardinality metrics."""

    def __init__(self, app: ASGIApp, *, metrics: MetricsRegistry) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        req_headers = Headers(scope=scope)
        req_id = sanitize_request_id(req_headers.get(DEFAULT_REQUEST_ID_HEADER))
        token = set_request_id(req_id)
        started_at = time.perf_counter()
        status_code = 500
        response_started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = int(message.get("status", 500))
                headers = MutableHeaders(scope=message)
                headers[DEFAULT_REQUEST_ID_HEADER] = req_id
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            # Defense-in-depth fallback; never leak tracebacks or raw exception messages.
            logger.error(
                "unhandled_middleware_exception",
                extra={"exception_type": type(exc).__name__, "request_id": req_id},
            )
            if response_started:
                raise
            response = JSONResponse(
                status_code=500,
                content=Error(
                    code="INTERNAL_ERROR",
                    message="An internal error occurred.",
                    request_id=req_id,
                ).model_dump(exclude_none=True),
                headers={
                    DEFAULT_REQUEST_ID_HEADER: req_id,
                    "Cache-Control": "no-store",
                },
            )
            status_code = 500
            await response(scope, receive, send)
        finally:
            duration = time.perf_counter() - started_at
            route = scope.get("route")
            route_path = getattr(route, "path", None)
            route_template = route_path if isinstance(route_path, str) else "unmatched"
            self.metrics.record_http_request(
                route_template=route_template,
                method=str(scope.get("method", "UNKNOWN")),
                status=status_code,
                duration_seconds=duration,
            )
            reset_request_id(token)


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
    *,
    metrics: MetricsRegistry | None = None,
    audit_service: AuditService | None = None,
    redis_control: RedisControlClient | None = None,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    trusted_proxy_ips: Sequence[str] | None = None,
    admin_hosts: Sequence[str] | None = None,
) -> FastAPI:
    """Create the core ASGI app booting cleanly with zero business modules."""
    active_settings = settings or load_settings()
    active_registry = registry or build_core_registry()
    active_flags = feature_flags or FeatureFlagService()
    active_metrics = metrics or MetricsRegistry(
        app_id=active_settings.app_id,
        env=active_settings.environment,
        version="4.0.0",
    )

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

    openapi_url = "/openapi.json" if active_settings.docs_enabled else None

    effective_trusted_proxy_ips: tuple[str, ...] = (
        active_settings.trusted_proxy_ips
        if trusted_proxy_ips is None
        else tuple(trusted_proxy_ips)
    )
    effective_admin_hosts: tuple[str, ...] = (
        (active_settings.admin_domain,)
        if admin_hosts is None and active_settings.admin_domain
        else (tuple(admin_hosts) if admin_hosts is not None else ())
    )

    app = FastAPI(
        title="Backend Core Platform",
        version="4.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=openapi_url,
        lifespan=lifespan,
    )

    if active_settings.docs_enabled:
        @app.get("/docs", include_in_schema=False)
        async def swagger_ui_html() -> HTMLResponse:
            resp = get_swagger_ui_html(
                openapi_url="/openapi.json",
                title="Backend Core Platform - Swagger UI",
                oauth2_redirect_url="/docs/oauth2-redirect",
            )
            resp.headers["Content-Security-Policy"] = _SWAGGER_CSP
            return resp

        @app.get("/docs/oauth2-redirect", include_in_schema=False)
        async def swagger_ui_redirect() -> HTMLResponse:
            resp = get_swagger_ui_oauth2_redirect_html()
            resp.headers["Content-Security-Policy"] = _SWAGGER_CSP
            return resp

        @app.get("/redoc", include_in_schema=False)
        async def redoc_html() -> HTMLResponse:
            resp = get_redoc_html(
                openapi_url="/openapi.json",
                title="Backend Core Platform - ReDoc",
            )
            resp.headers["Content-Security-Policy"] = _REDOC_CSP
            return resp

    app.state.settings = active_settings
    app.state.registry = active_registry
    app.state.feature_flags = active_flags
    app.state.enabled_modules = [m.module_id for m in enabled_manifests]
    app.state.metrics = active_metrics
    app.state.audit_service = audit_service
    app.state.redis_control = redis_control

    register_exception_handlers(app)

    # Starlette executes add_middleware LIFO: last added runs first (outermost).
    # Effective request order: Request-ID -> CORS -> SecurityHeaders -> MaxBodyBytes -> TrustedHost.
    app.add_middleware(
        TrustedHostAndProxyMiddleware,
        allowed_hosts=active_settings.allowed_hosts,
        trusted_proxy_ips=effective_trusted_proxy_ips,
    )
    app.add_middleware(
        MaxBodyBytesMiddleware,
        max_body_bytes=max_body_bytes,
    )
    app.add_middleware(
        SecurityHeadersMiddleware,
        is_production=active_settings.environment == "production",
        trusted_proxy_ips=effective_trusted_proxy_ips,
    )
    app.add_middleware(
        CORSMiddleware,
        web_origins=active_settings.web_origins,
        admin_origins=active_settings.admin_origins,
        ws_allowed_origins=active_settings.ws_allowed_origins,
        admin_hosts=effective_admin_hosts,
        allow_credentials=active_settings.cors_allow_credentials,
    )
    app.add_middleware(
        RequestIDAndMetricsMiddleware,
        metrics=active_metrics,
    )

    app.include_router(_build_core_router(active_settings, enabled_manifests, health_checks))
    active_registry.mount_routers(app, enabled_manifests)
    return app
