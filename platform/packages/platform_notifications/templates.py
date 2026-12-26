"""Safe HTML/text email and SMS.ir template registry with strict escaping."""

from __future__ import annotations

import html
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

_HEADER_CONTROL_RE = re.compile(r"[\r\n\x00]+")
_SMS_PARAM_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,25}$")
_SMS_PARAM_VALUE_MAX_LEN = 25


def sanitize_header_text(value: str) -> str:
    """Strip CR/LF/NUL characters to prevent email header injection."""
    return _HEADER_CONTROL_RE.sub(" ", str(value)).strip()


def _escape_html_vars(variables: Mapping[str, str]) -> dict[str, str]:
    return {key: html.escape(str(val), quote=True) for key, val in variables.items()}


def _clean_text_vars(variables: Mapping[str, str]) -> dict[str, str]:
    return {key: _HEADER_CONTROL_RE.sub(" ", str(val)) for key, val in variables.items()}


@dataclass(frozen=True, slots=True)
class RenderedEmail:
    """Rendered multipart email with escaped HTML and plain-text variants."""

    template_id: str
    subject: str
    html_body: str
    text_body: str


@dataclass(frozen=True, slots=True)
class RenderedSms:
    """Rendered SMS.ir verify payload parameters and safe plain-text summary."""

    template_id: str
    sms_ir_template_id: int
    parameters: tuple[dict[str, str], ...]
    text_body: str


@dataclass(frozen=True, slots=True)
class TemplateSpec:
    """Definition of an allowlisted notification template."""

    template_id: str
    channels: frozenset[str]
    allow_internal_api: bool = False
    sms_ir_template_id: int | None = None
    sms_param_names: tuple[str, ...] = ()
    required_vars: tuple[str, ...] = ()
    default_vars: Mapping[str, str] = field(default_factory=dict)
    email_subject: str = ""
    email_html: str = ""
    email_text: str = ""
    sms_text: str = ""


class TemplateError(ValueError):
    """Raised when a template ID is unknown, disallowed, or missing required variables."""


class TemplateRegistry:
    """Registry holding safe, pre-escaped notification templates."""

    def __init__(self, specs: tuple[TemplateSpec, ...] = ()) -> None:
        self._specs: dict[str, TemplateSpec] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: TemplateSpec) -> None:
        """Register or validate a template specification."""
        tid = spec.template_id.strip()
        if not tid:
            raise TemplateError("template_id cannot be empty.")
        if tid in self._specs:
            raise TemplateError(f"Duplicate template_id '{tid}'.")
        for param_name in spec.sms_param_names:
            if not _SMS_PARAM_NAME_RE.fullmatch(param_name):
                raise TemplateError(f"Invalid SMS.ir parameter name '{param_name}'.")
        self._specs[tid] = spec

    def get(self, template_id: str) -> TemplateSpec | None:
        """Return a template spec by ID, or None if not registered."""
        return self._specs.get(template_id.strip())

    def require(
        self,
        template_id: str,
        *,
        channel: str,
        for_internal_api: bool = False,
    ) -> TemplateSpec:
        """Return a validated template spec allowed for the target channel and caller."""
        spec = self.get(template_id)
        if spec is None:
            raise TemplateError(f"Unknown template_id '{template_id}'.")
        if for_internal_api and not spec.allow_internal_api:
            raise TemplateError(f"Template '{template_id}' is not allowed on internal API.")
        if channel not in spec.channels:
            raise TemplateError(
                f"Template '{template_id}' does not support channel '{channel}'."
            )
        return spec

    @property
    def internal_template_ids(self) -> frozenset[str]:
        """Return template IDs explicitly allowlisted for POST /internal/notifications."""
        return frozenset(
            tid for tid, spec in self._specs.items() if spec.allow_internal_api
        )

    def _merge_vars(
        self,
        spec: TemplateSpec,
        variables: Mapping[str, str] | None,
    ) -> dict[str, str]:
        merged = {k: str(v) for k, v in spec.default_vars.items()}
        if variables:
            for key, val in variables.items():
                merged[str(key)] = str(val)
        missing = [name for name in spec.required_vars if not merged.get(name)]
        if missing:
            raise TemplateError(
                f"Template '{spec.template_id}' missing required variable(s): "
                + ", ".join(missing)
            )
        return merged

    def render_email(
        self,
        template_id: str,
        variables: Mapping[str, str] | None = None,
        *,
        for_internal_api: bool = False,
    ) -> RenderedEmail:
        """Render escaped HTML and plain-text email content for the given template."""
        spec = self.require(
            template_id,
            channel="email",
            for_internal_api=for_internal_api,
        )
        merged = self._merge_vars(spec, variables)
        text_vars = _clean_text_vars(merged)
        html_vars = _escape_html_vars(merged)
        return RenderedEmail(
            template_id=spec.template_id,
            subject=sanitize_header_text(spec.email_subject.format_map(text_vars)),
            html_body=spec.email_html.format_map(html_vars),
            text_body=spec.email_text.format_map(text_vars),
        )

    def render_sms(
        self,
        template_id: str,
        variables: Mapping[str, str] | None = None,
        *,
        for_internal_api: bool = False,
    ) -> RenderedSms:
        """Render SMS.ir verify parameters (each truncated <= 25 chars) and text variant."""
        spec = self.require(
            template_id,
            channel="sms",
            for_internal_api=for_internal_api,
        )
        if spec.sms_ir_template_id is None or spec.sms_ir_template_id <= 0:
            raise TemplateError(f"Template '{template_id}' lacks a valid sms_ir_template_id.")
        merged = self._merge_vars(spec, variables)
        text_vars = _clean_text_vars(merged)
        params = tuple(
            {
                "name": name,
                "value": text_vars.get(name, "")[:_SMS_PARAM_VALUE_MAX_LEN],
            }
            for name in spec.sms_param_names
        )
        return RenderedSms(
            template_id=spec.template_id,
            sms_ir_template_id=spec.sms_ir_template_id,
            parameters=params,
            text_body=spec.sms_text.format_map(text_vars),
        )


DEFAULT_TEMPLATES: tuple[TemplateSpec, ...] = (
    TemplateSpec(
        template_id="login_otp",
        channels=frozenset({"sms", "email"}),
        allow_internal_api=False,  # SC-18: OTP strictly travels on direct internal port.
        sms_ir_template_id=100001,
        sms_param_names=("CODE",),
        required_vars=("CODE",),
        default_vars={"APP_NAME": "BackendPlatform"},
        email_subject="{APP_NAME} verification code",
        email_html=(
            "<!doctype html><html><body>"
            "<h1>{APP_NAME}</h1>"
            "<p>Your one-time verification code is:</p>"
            "<p><strong>{CODE}</strong></p>"
            "<p>If you did not request this code, you can ignore this message.</p>"
            "</body></html>"
        ),
        email_text=(
            "{APP_NAME}\n"
            "Your one-time verification code is: {CODE}\n"
            "If you did not request this code, you can ignore this message."
        ),
        sms_text="{APP_NAME} verification code: {CODE}",
    ),
    TemplateSpec(
        template_id="password_reset",
        channels=frozenset({"email"}),
        allow_internal_api=False,
        required_vars=("RESET_URL",),
        default_vars={"APP_NAME": "BackendPlatform"},
        email_subject="{APP_NAME} password reset request",
        email_html=(
            "<!doctype html><html><body>"
            "<h1>Password reset</h1>"
            "<p>Use the link below to reset your {APP_NAME} password:</p>"
            '<p><a href="{RESET_URL}">Reset password</a></p>'
            "<p>If you did not request this, ignore this email.</p>"
            "</body></html>"
        ),
        email_text=(
            "Password reset for {APP_NAME}\n"
            "Open the following link to reset your password: {RESET_URL}\n"
            "If you did not request this, ignore this email."
        ),
    ),
    TemplateSpec(
        template_id="email_verify",
        channels=frozenset({"email"}),
        allow_internal_api=False,
        required_vars=("VERIFY_URL",),
        default_vars={"APP_NAME": "BackendPlatform"},
        email_subject="Verify your {APP_NAME} email",
        email_html=(
            "<!doctype html><html><body>"
            "<h1>Email verification</h1>"
            "<p>Confirm your email address for {APP_NAME}:</p>"
            '<p><a href="{VERIFY_URL}">Verify email</a></p>'
            "</body></html>"
        ),
        email_text=(
            "Email verification for {APP_NAME}\n"
            "Confirm your email address: {VERIFY_URL}"
        ),
    ),
    TemplateSpec(
        template_id="payment_receipt",
        channels=frozenset({"sms", "email"}),
        allow_internal_api=True,
        sms_ir_template_id=100002,
        sms_param_names=("REFERENCE", "AMOUNT"),
        required_vars=(),
        default_vars={
            "APP_NAME": "BackendPlatform",
            "REFERENCE": "N/A",
            "AMOUNT": "0",
            "CURRENCY": "IRR",
        },
        email_subject="{APP_NAME} payment receipt {REFERENCE}",
        email_html=(
            "<!doctype html><html><body>"
            "<h1>Payment receipt</h1>"
            "<p>Thank you for your payment to {APP_NAME}.</p>"
            "<p>Reference: <strong>{REFERENCE}</strong></p>"
            "<p>Amount: <strong>{AMOUNT} {CURRENCY}</strong></p>"
            "</body></html>"
        ),
        email_text=(
            "Payment receipt for {APP_NAME}\n"
            "Reference: {REFERENCE}\n"
            "Amount: {AMOUNT} {CURRENCY}"
        ),
        sms_text="{APP_NAME} receipt {REFERENCE} amount {AMOUNT}",
    ),
    TemplateSpec(
        template_id="account_notice",
        channels=frozenset({"sms", "email"}),
        allow_internal_api=True,
        sms_ir_template_id=100003,
        sms_param_names=("TOPIC",),
        required_vars=(),
        default_vars={
            "APP_NAME": "BackendPlatform",
            "TOPIC": "account",
            "MESSAGE": "There is an important update on your account.",
        },
        email_subject="{APP_NAME} account notice",
        email_html=(
            "<!doctype html><html><body>"
            "<h1>{APP_NAME}</h1>"
            "<p>{MESSAGE}</p>"
            "</body></html>"
        ),
        email_text="{APP_NAME}\n{MESSAGE}",
        sms_text="{APP_NAME} notice: {TOPIC}",
    ),
)

DEFAULT_TEMPLATE_REGISTRY = TemplateRegistry(DEFAULT_TEMPLATES)

__all__ = [
    "DEFAULT_TEMPLATES",
    "DEFAULT_TEMPLATE_REGISTRY",
    "RenderedEmail",
    "RenderedSms",
    "TemplateError",
    "TemplateRegistry",
    "TemplateSpec",
    "sanitize_header_text",
]
