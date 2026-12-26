"""Default-deny deployment registry, tool definitions, and strict JSON parsing for API Bridge."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from platform_core.errors import AppError, ValidationAppError
from platform_core.schemas import FieldError
from platform_observability.redaction import redact_mapping
from security.ssrf import validate_outbound_url

MAX_ARGUMENTS_JSON_BYTES = 16 * 1024
MAX_JSON_DEPTH = 16
MAX_SERVICE_TOKEN_TTL_SECONDS = 300
DEFAULT_MAX_GRANT_TTL = timedelta(days=30)
DEFAULT_MAX_CONNECTIONS_RETURNED = 100
DEFAULT_REVOKED_RETENTION = timedelta(days=90)

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_SAFE_SCOPE_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")


class PayloadTooLargeError(AppError):
    """HTTP 413 error when bridge arguments_json exceeds 16 KiB."""

    status_code = 413
    code = "PAYLOAD_TOO_LARGE"


@dataclass(frozen=True, slots=True)
class TrustedDeployment:
    """Operator-registered deployment entry (`BRIDGE_TRUSTED_ISSUERS` allowlist)."""

    deployment_id: str
    base_url: str
    audience: str
    issuer: str
    owner: str
    environment: str
    allowed_scopes: frozenset[str] = field(default_factory=frozenset)
    public_key_pem: bytes | None = None

    def validate(
        self,
        *,
        allowed_hosts: frozenset[str],
        allow_http: bool = False,
    ) -> None:
        if not _SAFE_ID_RE.fullmatch(self.deployment_id):
            raise ValueError(f"Invalid deployment_id '{self.deployment_id}'.")
        if not self.audience.strip() or not self.issuer.strip():
            raise ValueError("Deployment audience and issuer must be non-empty.")
        if not self.owner.strip() or not self.environment.strip():
            raise ValueError("Deployment owner and environment must be non-empty.")
        # SSRF-proof: deployment base_url must pass strict scheme/allowlist/IP validation.
        validate_outbound_url(
            self.base_url,
            allowed_hosts=allowed_hosts,
            allow_http=allow_http,
        )
        for scope in self.allowed_scopes:
            if not _SAFE_SCOPE_RE.fullmatch(scope):
                raise ValueError(f"Invalid scope '{scope}' in deployment registry.")


@dataclass(frozen=True, slots=True)
class BridgeConfig:
    """Default-deny configuration for API Bridge (`enabled=False` by default)."""

    enabled: bool = False
    deployment_id: str = "core"
    service_audience: str = "service"
    trusted_issuers: frozenset[str] = field(default_factory=frozenset)
    deployments: Mapping[str, TrustedDeployment] = field(default_factory=dict)
    allowed_outbound_hosts: frozenset[str] = field(default_factory=frozenset)
    enabled_modules: frozenset[str] = field(default_factory=frozenset)
    max_grant_ttl: timedelta = DEFAULT_MAX_GRANT_TTL
    service_token_ttl_seconds: int = MAX_SERVICE_TOKEN_TTL_SECONDS
    max_connections_returned: int = DEFAULT_MAX_CONNECTIONS_RETURNED
    revoked_retention: timedelta = DEFAULT_REVOKED_RETENTION
    allow_http_for_tests: bool = False

    def __post_init__(self) -> None:
        if not _SAFE_ID_RE.fullmatch(self.deployment_id):
            raise ValueError("BridgeConfig.deployment_id is invalid.")
        if not self.service_audience.strip():
            raise ValueError("BridgeConfig.service_audience must be non-empty.")
        if self.max_grant_ttl.total_seconds() <= 0:
            raise ValueError("max_grant_ttl must be positive.")
        if not (1 <= self.service_token_ttl_seconds <= MAX_SERVICE_TOKEN_TTL_SECONDS):
            raise ValueError(
                f"service_token_ttl_seconds must be between 1 and {MAX_SERVICE_TOKEN_TTL_SECONDS}."
            )
        if not (1 <= self.max_connections_returned <= 500):
            raise ValueError("max_connections_returned must be between 1 and 500.")
        if self.revoked_retention.total_seconds() < 0:
            raise ValueError("revoked_retention must be >= 0.")
        for key, dep in self.deployments.items():
            if key != dep.deployment_id:
                raise ValueError(
                    f"Deployment registry key '{key}' does not match '{dep.deployment_id}'."
                )
            dep.validate(
                allowed_hosts=self.allowed_outbound_hosts,
                allow_http=self.allow_http_for_tests,
            )


@dataclass(frozen=True, slots=True)
class BridgeToolContext:
    """Isolated destination invocation context (zero user JWT, email, mobile, or admin role)."""

    request_id: str
    grant_id: str
    source: str
    target: str
    service_id: str
    scope: str
    tool_name: str
    arguments: dict[str, Any]


BridgeToolHandler = Callable[[BridgeToolContext], Awaitable[Mapping[str, Any]]]
BridgeToolPolicyCheck = Callable[[BridgeToolContext], Awaitable[bool]]
BridgeToolOwnershipCheck = Callable[[BridgeToolContext], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class BridgeToolDefinition:
    """Allowlisted destination tool registered explicitly by code."""

    name: str
    module_id: str
    scope: str
    description: str
    input_schema: Mapping[str, Any]
    handler: BridgeToolHandler
    policy_check: BridgeToolPolicyCheck | None = None
    ownership_check: BridgeToolOwnershipCheck | None = None
    requires_resource_ownership: bool = True
    sanitized_output_keys: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if not _SAFE_ID_RE.fullmatch(self.name):
            raise ValueError(f"Invalid bridge tool name '{self.name}'.")
        if not _SAFE_ID_RE.fullmatch(self.module_id):
            raise ValueError(f"Invalid bridge tool module_id '{self.module_id}'.")
        if not _SAFE_SCOPE_RE.fullmatch(self.scope):
            raise ValueError(f"Invalid bridge tool scope '{self.scope}'.")
        if not self.description.strip():
            raise ValueError("Bridge tool description must be non-empty.")
        try:
            Draft202012Validator.check_schema(dict(self.input_schema))
        except SchemaError as exc:
            raise ValueError(f"Invalid JSON Schema for tool '{self.name}': {exc.message}") from exc


def validate_scope_name(scope: str) -> str:
    """Validate and normalize a bridge scope token."""
    cleaned = scope.strip()
    if not _SAFE_SCOPE_RE.fullmatch(cleaned):
        raise ValidationAppError("Invalid bridge scope identifier.", code="INVALID_SCOPE")
    return cleaned


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValidationAppError(
                "Duplicate JSON key in arguments_json is forbidden.",
                code="DUPLICATE_JSON_KEY",
            )
        result[key] = value
    return result


def _reject_non_finite_constant(token: str) -> Any:
    raise ValidationAppError(
        f"Non-finite JSON constant '{token}' is forbidden.",
        code="INVALID_JSON_CONSTANT",
    )


def _check_json_depth(value: Any, *, depth: int = 0) -> None:
    if depth > MAX_JSON_DEPTH:
        raise ValidationAppError(
            "arguments_json exceeds maximum nesting depth.",
            code="INVALID_TOOL_ARGUMENTS",
        )
    if isinstance(value, dict):
        for item in value.values():
            _check_json_depth(item, depth=depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_json_depth(item, depth=depth + 1)


def parse_arguments_json(
    raw: str,
    *,
    max_bytes: int = MAX_ARGUMENTS_JSON_BYTES,
) -> dict[str, Any]:
    """Single-parse `arguments_json` enforcing <= 16 KiB, unique keys, and finite JSON (SC-12)."""
    if not isinstance(raw, str):
        raise ValidationAppError("arguments_json must be a string.", code="INVALID_TOOL_ARGUMENTS")
    if len(raw.encode("utf-8")) > max_bytes:
        raise PayloadTooLargeError(f"arguments_json exceeds {max_bytes} byte limit.")
    try:
        parsed = json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite_constant,
        )
    except ValidationAppError:
        raise
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ValidationAppError(
            "arguments_json is not valid JSON.",
            code="INVALID_TOOL_ARGUMENTS",
        ) from exc

    if not isinstance(parsed, dict):
        raise ValidationAppError(
            "arguments_json must decode to a JSON object.",
            code="INVALID_TOOL_ARGUMENTS",
        )
    _check_json_depth(parsed)
    return parsed


def validate_tool_arguments(arguments: Mapping[str, Any], schema: Mapping[str, Any]) -> None:
    """Validate parsed tool arguments against the tool's strict JSON Schema."""
    validator = Draft202012Validator(dict(schema))
    errors = sorted(validator.iter_errors(dict(arguments)), key=lambda err: list(err.absolute_path))
    if errors:
        fields = [
            FieldError(
                field=".".join(str(p) for p in err.absolute_path) or "arguments_json",
                message=err.message,
            )
            for err in errors[:10]
        ]
        raise ValidationAppError(
            "Tool arguments failed schema validation.",
            code="INVALID_TOOL_ARGUMENTS",
            fields=fields,
        )


def sanitize_tool_output(
    data: Mapping[str, Any],
    *,
    allowed_keys: frozenset[str] | None = None,
) -> str:
    """Allowlist, redact, and deterministically encode tool output as finite JSON."""
    if not isinstance(data, Mapping):
        raise AppError("Bridge tool returned an invalid response.", status_code=502)
    filtered: dict[str, Any] = (
        {k: v for k, v in data.items() if isinstance(k, str) and k in allowed_keys}
        if allowed_keys is not None
        else {str(k): v for k, v in data.items()}
    )
    scrubbed = redact_mapping(filtered)
    try:
        return json.dumps(
            scrubbed,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise AppError("Bridge tool returned non-serializable data.", status_code=502) from exc


__all__ = [
    "DEFAULT_MAX_CONNECTIONS_RETURNED",
    "DEFAULT_MAX_GRANT_TTL",
    "DEFAULT_REVOKED_RETENTION",
    "MAX_ARGUMENTS_JSON_BYTES",
    "MAX_JSON_DEPTH",
    "MAX_SERVICE_TOKEN_TTL_SECONDS",
    "BridgeConfig",
    "BridgeToolContext",
    "BridgeToolDefinition",
    "BridgeToolHandler",
    "BridgeToolOwnershipCheck",
    "BridgeToolPolicyCheck",
    "PayloadTooLargeError",
    "TrustedDeployment",
    "parse_arguments_json",
    "sanitize_tool_output",
    "validate_scope_name",
    "validate_tool_arguments",
]
