"""FastAPI router exposing all 27 exact OpenAPI v4.0.0 core auth/session operations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, Request, Response

from identity.schemas import (
    AdminMfaRequest,
    ChallengeResponse,
    CsrfResponse,
    EmailVerifyRequest,
    LoginRequest,
    LogoutAllRequest,
    MfaResponse,
    NativeLogoutRequest,
    NativeRefreshRequest,
    NativeTokenResponse,
    OtpRequest,
    OtpVerifyRequest,
    PasswordChangeRequest,
    PasswordForgotRequest,
    PasswordResetRequest,
    ProofResponse,
    ReauthRequest,
    ReauthResponse,
    RegisterRequest,
    SessionResponse,
    TokenResponse,
    UserResponse,
)
from identity.service import IdentityService
from platform_access.policy import (
    Principal,
    require_admin_session,
    require_refresh_cookie,
    require_user,
)
from platform_core.errors import ServiceUnavailableError
from platform_core.schemas import Error, Ok
from security.rate_limit import RateLimitError, _default_key_func

_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    "default": {"model": Error, "description": "Error"},
}


def _set_refresh_cookie(
    response: Response,
    *,
    cookie_name: str,
    raw_token: str,
    max_age: int,
) -> None:
    """Set hardened `__Host-` refresh cookie (HttpOnly, Secure, SameSite=Lax, Path=/, no Domain)."""
    response.set_cookie(
        key=cookie_name,
        value=raw_token,
        max_age=max_age,
        path="/",
        domain=None,
        secure=True,
        httponly=True,
        samesite="lax",
    )


def _clear_refresh_cookie(response: Response, *, cookie_name: str) -> None:
    response.delete_cookie(
        key=cookie_name,
        path="/",
        domain=None,
        secure=True,
        httponly=True,
        samesite="lax",
    )


def _device_label(request: Request, default: str) -> str:
    ua = request.headers.get("User-Agent", "").strip()
    return ua[:128] if ua else default


def _identity_rate_limit_dep(
    scope_prefix: str,
    *,
    limit: int,
    window_seconds: int,
    service: IdentityService,
    rate_limit_enabled: bool,
) -> Callable[[Request], Awaitable[None]]:
    """Build per-route Redis-Control rate-limit dependency for auth endpoints (SEC-03)."""

    async def _enforce(request: Request) -> None:
        if not rate_limit_enabled:
            return
        if hasattr(request.app.state, "redis_control"):
            client = request.app.state.redis_control
        else:
            client = getattr(service, "_redis_control", None)
        if client is None:
            raise ServiceUnavailableError(
                "Control store is temporarily unavailable.",
                code="SERVICE_UNAVAILABLE",
            )
        identifier = _default_key_func(request)
        result = await client.check_rate_limit(
            f"{scope_prefix}:{identifier}",
            limit=limit,
            window_seconds=window_seconds,
        )
        if not result.allowed:
            raise RateLimitError(
                "Rate limit exceeded. Please retry later.",
                retry_after=max(1, result.retry_after),
            )

    return _enforce


def build_identity_router(
    service: IdentityService,
    *,
    prefix: str = "/api/v1",
    rate_limit_enabled: bool = True,
) -> APIRouter:
    """Build the FastAPI APIRouter for all 27 OpenAPI auth/session operations."""
    router = APIRouter(prefix=prefix, tags=["core"])
    rl_register = _identity_rate_limit_dep(
        "auth_register", limit=5, window_seconds=60, service=service,
        rate_limit_enabled=rate_limit_enabled,
    )
    rl_login = _identity_rate_limit_dep(
        "auth_login", limit=10, window_seconds=60, service=service,
        rate_limit_enabled=rate_limit_enabled,
    )
    rl_otp_req = _identity_rate_limit_dep(
        "auth_otp_req", limit=10, window_seconds=60, service=service,
        rate_limit_enabled=rate_limit_enabled,
    )
    rl_otp_verify = _identity_rate_limit_dep(
        "auth_otp_verify", limit=25, window_seconds=60, service=service,
        rate_limit_enabled=rate_limit_enabled,
    )
    rl_otp_reset_proof = _identity_rate_limit_dep(
        "auth_otp_reset_proof", limit=10, window_seconds=60, service=service,
        rate_limit_enabled=rate_limit_enabled,
    )
    rl_pw_forgot = _identity_rate_limit_dep(
        "auth_pw_forgot", limit=5, window_seconds=60, service=service,
        rate_limit_enabled=rate_limit_enabled,
    )
    rl_pw_reset = _identity_rate_limit_dep(
        "auth_pw_reset", limit=5, window_seconds=60, service=service,
        rate_limit_enabled=rate_limit_enabled,
    )
    rl_native_login = _identity_rate_limit_dep(
        "auth_native_login", limit=10, window_seconds=60, service=service,
        rate_limit_enabled=rate_limit_enabled,
    )
    rl_native_otp_verify = _identity_rate_limit_dep(
        "auth_native_otp_verify", limit=25, window_seconds=60, service=service,
        rate_limit_enabled=rate_limit_enabled,
    )
    rl_native_refresh = _identity_rate_limit_dep(
        "auth_native_refresh", limit=30, window_seconds=60, service=service,
        rate_limit_enabled=rate_limit_enabled,
    )
    rl_native_logout = _identity_rate_limit_dep(
        "auth_native_logout", limit=30, window_seconds=60, service=service,
        rate_limit_enabled=rate_limit_enabled,
    )
    rl_admin_login = _identity_rate_limit_dep(
        "admin_auth_login", limit=10, window_seconds=60, service=service,
        rate_limit_enabled=rate_limit_enabled,
    )
    rl_admin_mfa = _identity_rate_limit_dep(
        "admin_auth_mfa", limit=10, window_seconds=60, service=service,
        rate_limit_enabled=rate_limit_enabled,
    )
    user_dep = require_user(resolver=service)
    admin_session_dep = require_admin_session(resolver=service)
    client_csrf_cookie_dep = require_refresh_cookie(
        admin=False, require_csrf=True, resolver=service
    )
    client_read_cookie_dep = require_refresh_cookie(
        admin=False, require_csrf=False, resolver=service
    )
    admin_csrf_cookie_dep = require_refresh_cookie(
        admin=True, require_csrf=True, resolver=service
    )
    admin_read_cookie_dep = require_refresh_cookie(
        admin=True, require_csrf=False, resolver=service
    )

    # --- User / Web (17 operations) ---

    @router.get(
        "/me",
        operation_id="get_me",
        response_model=UserResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
    )
    async def get_me(principal: Principal = Depends(user_dep)) -> UserResponse:
        return await service.get_me(principal)

    @router.get(
        "/auth/csrf",
        operation_id="get_auth_csrf",
        response_model=CsrfResponse,
        responses=_ERROR_RESPONSES,
    )
    async def get_auth_csrf(
        cookie_ctx: tuple[str, str] = Depends(client_read_cookie_dep),
    ) -> CsrfResponse:
        raw_refresh, _session_id = cookie_ctx
        session_id = await service.resolve_refresh_cookie_session(
            raw_refresh, admin=False, allow_used=False
        )
        return service.issue_csrf(session_id)

    @router.post(
        "/auth/register",
        operation_id="post_auth_register",
        status_code=202,
        response_model=Ok,
        responses=_ERROR_RESPONSES,
        dependencies=[Depends(rl_register)],
    )
    async def post_auth_register(body: RegisterRequest) -> Ok:
        await service.register_user(name=body.name, email=body.email, password=body.password)
        return Ok(ok=True)

    @router.post(
        "/auth/login",
        operation_id="post_auth_login",
        response_model=TokenResponse,
        responses=_ERROR_RESPONSES,
        dependencies=[Depends(rl_login)],
    )
    async def post_auth_login(
        body: LoginRequest, request: Request, response: Response
    ) -> TokenResponse:
        token, raw_refresh = await service.login_user(
            identifier=body.identifier,
            password=body.password,
            device_label=_device_label(request, "web"),
        )
        _set_refresh_cookie(
            response,
            cookie_name=service.config.client_refresh_cookie,
            raw_token=raw_refresh,
            max_age=service.config.client_absolute_ttl_seconds,
        )
        return token

    @router.post(
        "/auth/refresh",
        operation_id="post_auth_refresh",
        response_model=TokenResponse,
        responses=_ERROR_RESPONSES,
    )
    async def post_auth_refresh(
        response: Response,
        cookie_ctx: tuple[str, str] = Depends(client_csrf_cookie_dep),
    ) -> TokenResponse:
        raw_refresh, _session_id = cookie_ctx
        access_token, new_refresh, expires_in = await service.rotate_refresh_token(
            raw_refresh, admin=False
        )
        _set_refresh_cookie(
            response,
            cookie_name=service.config.client_refresh_cookie,
            raw_token=new_refresh,
            max_age=service.config.client_absolute_ttl_seconds,
        )
        return TokenResponse(
            access_token=access_token, token_type="Bearer", expires_in=expires_in
        )

    @router.post(
        "/auth/logout",
        operation_id="post_auth_logout",
        status_code=204,
        responses=_ERROR_RESPONSES,
    )
    async def post_auth_logout(
        cookie_ctx: tuple[str, str] = Depends(client_csrf_cookie_dep),
    ) -> Response:
        raw_refresh, _session_id = cookie_ctx
        await service.logout_by_refresh_token(raw_refresh, admin=False)
        resp = Response(status_code=204)
        _clear_refresh_cookie(resp, cookie_name=service.config.client_refresh_cookie)
        return resp

    @router.post(
        "/auth/logout-all",
        operation_id="post_auth_logout_all",
        status_code=204,
        responses=_ERROR_RESPONSES,
    )
    async def post_auth_logout_all(
        body: LogoutAllRequest,
        principal: Principal = Depends(user_dep),
    ) -> Response:
        await service.logout_all_sessions(principal, reauth_token=body.reauth_token)
        resp = Response(status_code=204)
        _clear_refresh_cookie(resp, cookie_name=service.config.client_refresh_cookie)
        return resp

    @router.post(
        "/auth/reauth",
        operation_id="post_auth_reauth",
        response_model=ReauthResponse,
        responses=_ERROR_RESPONSES,
    )
    async def post_auth_reauth(
        body: ReauthRequest,
        principal: Principal = Depends(user_dep),
    ) -> ReauthResponse:
        return await service.reauthenticate(
            principal,
            password=body.password,
            challenge_id=body.challenge_id,
            code=body.code,
        )

    @router.get(
        "/auth/sessions",
        operation_id="get_auth_sessions",
        response_model=list[SessionResponse],
        responses=_ERROR_RESPONSES,
    )
    async def get_auth_sessions(
        principal: Principal = Depends(user_dep),
    ) -> list[SessionResponse]:
        return await service.list_sessions(principal)

    @router.delete(
        "/auth/sessions/{sid}",
        operation_id="delete_auth_sessions_sid",
        status_code=204,
        responses=_ERROR_RESPONSES,
    )
    async def delete_auth_sessions_sid(
        sid: str,
        principal: Principal = Depends(user_dep),
    ) -> Response:
        await service.revoke_session(principal, sid)
        return Response(status_code=204)

    @router.post(
        "/auth/otp/request",
        operation_id="post_auth_otp_request",
        status_code=202,
        response_model=ChallengeResponse,
        responses=_ERROR_RESPONSES,
        dependencies=[Depends(rl_otp_req)],
    )
    async def post_auth_otp_request(body: OtpRequest) -> ChallengeResponse:
        return await service.request_otp(
            target=body.target, channel=body.channel, purpose=body.purpose
        )

    @router.post(
        "/auth/otp/verify",
        operation_id="post_auth_otp_verify",
        response_model=TokenResponse,
        responses=_ERROR_RESPONSES,
        dependencies=[Depends(rl_otp_verify)],
    )
    async def post_auth_otp_verify(
        body: OtpVerifyRequest, request: Request, response: Response
    ) -> TokenResponse:
        token, raw_refresh = await service.verify_otp_login(
            challenge_id=body.challenge_id,
            code=body.code,
            device_label=_device_label(request, "web"),
        )
        _set_refresh_cookie(
            response,
            cookie_name=service.config.client_refresh_cookie,
            raw_token=raw_refresh,
            max_age=service.config.client_absolute_ttl_seconds,
        )
        return token

    @router.post(
        "/auth/otp/reset-proof",
        operation_id="post_auth_otp_reset_proof",
        response_model=ProofResponse,
        responses=_ERROR_RESPONSES,
        dependencies=[Depends(rl_otp_reset_proof)],
    )
    async def post_auth_otp_reset_proof(body: OtpVerifyRequest) -> ProofResponse:
        reset_token, expires_in = await service.verify_otp_reset_proof(
            challenge_id=body.challenge_id, code=body.code
        )
        return ProofResponse(reset_token=reset_token, expires_in=expires_in)

    @router.post(
        "/auth/email/verify",
        operation_id="post_auth_email_verify",
        response_model=Ok,
        responses=_ERROR_RESPONSES,
    )
    async def post_auth_email_verify(body: EmailVerifyRequest) -> Ok:
        await service.verify_email(token=body.token)
        return Ok(ok=True)

    @router.post(
        "/auth/password/forgot",
        operation_id="post_auth_password_forgot",
        status_code=202,
        response_model=Ok,
        responses=_ERROR_RESPONSES,
        dependencies=[Depends(rl_pw_forgot)],
    )
    async def post_auth_password_forgot(body: PasswordForgotRequest) -> Ok:
        await service.forgot_password(email=body.email)
        return Ok(ok=True)

    @router.post(
        "/auth/password/reset",
        operation_id="post_auth_password_reset",
        response_model=Ok,
        responses=_ERROR_RESPONSES,
        dependencies=[Depends(rl_pw_reset)],
    )
    async def post_auth_password_reset(body: PasswordResetRequest) -> Ok:
        await service.reset_password(reset_token=body.reset_token, password=body.password)
        return Ok(ok=True)

    @router.post(
        "/auth/password/change",
        operation_id="post_auth_password_change",
        response_model=Ok,
        responses=_ERROR_RESPONSES,
    )
    async def post_auth_password_change(
        body: PasswordChangeRequest,
        principal: Principal = Depends(user_dep),
    ) -> Ok:
        await service.change_password(
            principal,
            current_password=body.current_password,
            new_password=body.password,
        )
        return Ok(ok=True)

    # --- Native mobile/desktop (4 operations; NEVER read web cookies) ---

    @router.post(
        "/auth/native/login",
        operation_id="post_auth_native_login",
        response_model=NativeTokenResponse,
        responses=_ERROR_RESPONSES,
        dependencies=[Depends(rl_native_login)],
    )
    async def post_auth_native_login(
        body: LoginRequest, request: Request
    ) -> NativeTokenResponse:
        return await service.login_native(
            identifier=body.identifier,
            password=body.password,
            device_label=_device_label(request, "native"),
        )

    @router.post(
        "/auth/native/otp/verify",
        operation_id="post_auth_native_otp_verify",
        response_model=NativeTokenResponse,
        responses=_ERROR_RESPONSES,
        dependencies=[Depends(rl_native_otp_verify)],
    )
    async def post_auth_native_otp_verify(
        body: OtpVerifyRequest, request: Request
    ) -> NativeTokenResponse:
        token, raw_refresh = await service.verify_otp_login(
            challenge_id=body.challenge_id,
            code=body.code,
            device_label=_device_label(request, "native"),
        )
        return NativeTokenResponse(
            access_token=token.access_token,
            token_type=token.token_type,
            expires_in=token.expires_in,
            refresh_token=raw_refresh,
        )

    @router.post(
        "/auth/native/refresh",
        operation_id="post_auth_native_refresh",
        response_model=NativeTokenResponse,
        responses=_ERROR_RESPONSES,
        dependencies=[Depends(rl_native_refresh)],
    )
    async def post_auth_native_refresh(body: NativeRefreshRequest) -> NativeTokenResponse:
        access_token, new_refresh, expires_in = await service.rotate_refresh_token(
            body.refresh_token, admin=False
        )
        return NativeTokenResponse(
            access_token=access_token,
            token_type="Bearer",
            expires_in=expires_in,
            refresh_token=new_refresh,
        )

    @router.post(
        "/auth/native/logout",
        operation_id="post_auth_native_logout",
        status_code=204,
        responses=_ERROR_RESPONSES,
        dependencies=[Depends(rl_native_logout)],
    )
    async def post_auth_native_logout(body: NativeLogoutRequest) -> Response:
        # x-access: public; body refresh_token ONLY, strictly ignores web cookies.
        await service.logout_by_refresh_token(body.refresh_token, admin=False)
        return Response(status_code=204)

    # --- Admin panel auth (6 operations) ---

    @router.get(
        "/admin/auth/csrf",
        operation_id="panel_get_auth_csrf",
        response_model=CsrfResponse,
        responses=_ERROR_RESPONSES,
    )
    async def panel_get_auth_csrf(
        cookie_ctx: tuple[str, str] = Depends(admin_read_cookie_dep),
    ) -> CsrfResponse:
        raw_refresh, _session_id = cookie_ctx
        session_id = await service.resolve_refresh_cookie_session(
            raw_refresh, admin=True, allow_used=False
        )
        return service.issue_csrf(session_id)

    @router.post(
        "/admin/auth/login",
        operation_id="post_admin_auth_login",
        response_model=MfaResponse,
        responses=_ERROR_RESPONSES,
        dependencies=[Depends(rl_admin_login)],
    )
    async def post_admin_auth_login(body: LoginRequest) -> MfaResponse:
        return await service.admin_login(identifier=body.identifier, password=body.password)

    @router.post(
        "/admin/auth/mfa",
        operation_id="post_admin_auth_mfa",
        response_model=TokenResponse,
        responses=_ERROR_RESPONSES,
        dependencies=[Depends(rl_admin_mfa)],
    )
    async def post_admin_auth_mfa(
        body: AdminMfaRequest, request: Request, response: Response
    ) -> TokenResponse:
        token, raw_refresh = await service.admin_verify_mfa(
            mfa_ticket=body.mfa_ticket,
            code=body.code,
            device_label=_device_label(request, "admin"),
        )
        _set_refresh_cookie(
            response,
            cookie_name=service.config.admin_refresh_cookie,
            raw_token=raw_refresh,
            max_age=service.config.admin_absolute_ttl_seconds,
        )
        return token

    @router.post(
        "/admin/auth/refresh",
        operation_id="panel_post_auth_refresh",
        response_model=TokenResponse,
        responses=_ERROR_RESPONSES,
    )
    async def panel_post_auth_refresh(
        response: Response,
        cookie_ctx: tuple[str, str] = Depends(admin_csrf_cookie_dep),
    ) -> TokenResponse:
        raw_refresh, _session_id = cookie_ctx
        access_token, new_refresh, expires_in = await service.rotate_refresh_token(
            raw_refresh, admin=True
        )
        _set_refresh_cookie(
            response,
            cookie_name=service.config.admin_refresh_cookie,
            raw_token=new_refresh,
            max_age=service.config.admin_absolute_ttl_seconds,
        )
        return TokenResponse(
            access_token=access_token, token_type="Bearer", expires_in=expires_in
        )

    @router.post(
        "/admin/auth/logout",
        operation_id="panel_post_auth_logout",
        status_code=204,
        responses=_ERROR_RESPONSES,
    )
    async def panel_post_auth_logout(
        cookie_ctx: tuple[str, str] = Depends(admin_csrf_cookie_dep),
    ) -> Response:
        raw_refresh, _session_id = cookie_ctx
        await service.logout_by_refresh_token(raw_refresh, admin=True)
        resp = Response(status_code=204)
        _clear_refresh_cookie(resp, cookie_name=service.config.admin_refresh_cookie)
        return resp

    @router.get(
        "/admin/me",
        operation_id="get_admin_me",
        response_model=UserResponse,
        response_model_exclude_none=True,
        responses=_ERROR_RESPONSES,
    )
    async def get_admin_me(
        principal: Principal = Depends(admin_session_dep),
    ) -> UserResponse:
        return await service.get_me(principal)

    return router
