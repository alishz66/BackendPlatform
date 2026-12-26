"""Standardized domain exceptions and FastAPI error handlers (zero secret leakage)."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from platform_core.context import DEFAULT_REQUEST_ID_HEADER, get_request_id
from platform_core.schemas import Error, FieldError

logger = logging.getLogger("platform_core.errors")

_STATUS_CODE_NAMES: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    412: "PRECONDITION_FAILED",
    413: "PAYLOAD_TOO_LARGE",
    422: "VALIDATION_ERROR",
    423: "LOCKED",
    428: "PRECONDITION_REQUIRED",
    429: "RATE_LIMITED",
    500: "INTERNAL_ERROR",
    503: "SERVICE_UNAVAILABLE",
}


class AppError(Exception):
    """Base domain/application exception mapped directly to the OpenAPI Error schema."""

    status_code: int = 500
    code: str = "INTERNAL_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        retry_after: int | None = None,
        fields: Sequence[FieldError] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        self.retry_after = retry_after
        self.fields = list(fields) if fields is not None else None


class StartupError(AppError):
    """Raised when module registration or application startup validation fails."""

    status_code = 500
    code = "STARTUP_ERROR"


class ConfigError(StartupError):
    """Raised on invalid or incomplete configuration."""

    code = "CONFIG_ERROR"


class SecretConflictError(ConfigError):
    """Raised when VAR and VAR_FILE conflict or a secret file is missing/empty."""

    code = "SECRET_CONFLICT"


class ProductionGuardrailError(ConfigError):
    """Raised when unsafe settings are enabled in production."""

    code = "PRODUCTION_GUARDRAIL_VIOLATION"


class UnauthorizedError(AppError):
    """Authentication failure (401)."""

    status_code = 401
    code = "UNAUTHORIZED"


class ForbiddenError(AppError):
    """Authorization failure (403)."""

    status_code = 403
    code = "FORBIDDEN"


class NotFoundError(AppError):
    """Resource not found (404)."""

    status_code = 404
    code = "NOT_FOUND"


class ConflictError(AppError):
    """Resource or optimistic concurrency conflict (409)."""

    status_code = 409
    code = "CONFLICT"


class ValidationAppError(AppError):
    """Domain validation error (422)."""

    status_code = 422
    code = "VALIDATION_ERROR"


class ServiceUnavailableError(AppError):
    """Upstream/required dependency unavailable (503)."""

    status_code = 503
    code = "SERVICE_UNAVAILABLE"


def _build_error_response(
    *,
    status_code: int,
    code: str,
    message: str,
    request_id: str,
    retry_after: int | None = None,
    fields: list[FieldError] | None = None,
) -> JSONResponse:
    payload = Error(
        code=code,
        message=message,
        request_id=request_id,
        retry_after=retry_after,
        fields=fields,
    )
    headers: dict[str, str] = {DEFAULT_REQUEST_ID_HEADER: request_id}
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse(
        status_code=status_code,
        content=payload.model_dump(exclude_none=True),
        headers=headers,
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Attach standardized OpenAPI Error handlers with zero traceback or secret leakage."""

    @app.exception_handler(AppError)
    async def handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        request_id = get_request_id()
        safe_message = exc.message if exc.status_code < 500 else "An internal error occurred."
        if exc.status_code >= 500:
            logger.error(
                "application_error",
                extra={"code": exc.code, "status_code": exc.status_code, "request_id": request_id},
            )
        return _build_error_response(
            status_code=exc.status_code,
            code=exc.code,
            message=safe_message,
            request_id=request_id,
            retry_after=exc.retry_after,
            fields=exc.fields,
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        request_id = get_request_id()
        code = _STATUS_CODE_NAMES.get(exc.status_code, "HTTP_ERROR")
        message = (
            str(exc.detail)
            if exc.status_code < 500 and isinstance(exc.detail, str)
            else "Request could not be completed."
        )
        return _build_error_response(
            status_code=exc.status_code,
            code=code,
            message=message,
            request_id=request_id,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        request_id = get_request_id()
        fields: list[FieldError] = []
        for err in exc.errors():
            loc_parts = [str(part) for part in err.get("loc", ()) if part != "body"]
            field_name = ".".join(loc_parts) if loc_parts else "body"
            fields.append(
                FieldError(field=field_name, message=str(err.get("msg", "Invalid value")))
            )
        return _build_error_response(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Request validation failed.",
            request_id=request_id,
            fields=fields,
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        request_id = get_request_id()
        # Log only the exception type and correlation ID; never return tracebacks or raw args.
        logger.error(
            "unhandled_exception",
            extra={"exception_type": type(exc).__name__, "request_id": request_id},
        )
        return _build_error_response(
            status_code=500,
            code="INTERNAL_ERROR",
            message="An internal error occurred.",
            request_id=request_id,
        )
