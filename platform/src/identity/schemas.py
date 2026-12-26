"""Strict Pydantic schemas (extra='forbid') matching OpenAPI v4.0.0 auth/session contracts."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import model_validator

from platform_core.schemas import StrictSchema

UserStatus = Literal["active", "blocked"]
OtpChannel = Literal["sms", "email"]
OtpPurpose = Literal["login", "reset"]


# --- Response schemas matching OpenAPI components.schemas verbatim ---


class UserResponse(StrictSchema):
    id: str
    name: str
    email: str | None = None
    mobile: str | None = None
    status: UserStatus
    permissions: list[str]


class TokenResponse(StrictSchema):
    access_token: str
    token_type: str = "Bearer"
    expires_in: int


class NativeTokenResponse(StrictSchema):
    access_token: str
    token_type: str = "Bearer"
    expires_in: int
    refresh_token: str


class MfaResponse(StrictSchema):
    mfa_ticket: str
    expires_in: int


class ChallengeResponse(StrictSchema):
    challenge_id: str
    expires_in: int
    retry_after: int


class ProofResponse(StrictSchema):
    reset_token: str
    expires_in: int


class ReauthResponse(StrictSchema):
    reauth_token: str
    expires_in: int


class SessionResponse(StrictSchema):
    id: str
    device: str
    created_at: datetime
    current: bool


class CsrfResponse(StrictSchema):
    csrf_token: str


# --- Request bodies matching OpenAPI inline requestBody schemas verbatim ---


class RegisterRequest(StrictSchema):
    name: str
    email: str
    password: str


class LoginRequest(StrictSchema):
    identifier: str
    password: str


class OtpRequest(StrictSchema):
    target: str
    channel: OtpChannel
    purpose: OtpPurpose


class OtpVerifyRequest(StrictSchema):
    challenge_id: str
    code: str


class NativeRefreshRequest(StrictSchema):
    refresh_token: str


class NativeLogoutRequest(StrictSchema):
    refresh_token: str


class LogoutAllRequest(StrictSchema):
    reauth_token: str


class ReauthRequest(StrictSchema):
    password: str | None = None
    challenge_id: str | None = None
    code: str | None = None

    @model_validator(mode="after")
    def _enforce_one_of(self) -> ReauthRequest:
        has_password = self.password is not None
        has_challenge = self.challenge_id is not None or self.code is not None
        if has_password and has_challenge:
            raise ValueError("Provide either 'password' or ('challenge_id' and 'code'), not both.")
        if has_password:
            return self
        if self.challenge_id is not None and self.code is not None:
            return self
        raise ValueError("Provide either 'password' or both 'challenge_id' and 'code'.")


class EmailVerifyRequest(StrictSchema):
    token: str


class PasswordForgotRequest(StrictSchema):
    email: str


class PasswordResetRequest(StrictSchema):
    reset_token: str
    password: str


class PasswordChangeRequest(StrictSchema):
    current_password: str
    password: str


class AdminMfaRequest(StrictSchema):
    mfa_ticket: str
    code: str
