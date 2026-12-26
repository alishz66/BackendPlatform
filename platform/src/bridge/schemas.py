"""Strict OpenAPI v4.0.0 bridge schemas (`additionalProperties: false`)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from platform_core.schemas import StrictSchema

GrantState = Literal["pending", "active", "revoked"]


class Grant(StrictSchema):
    """Public V4.0.0 bridge grant view (internal `version` column strictly hidden)."""

    id: str
    source: str
    target: str
    scopes: list[str]
    expires_at: datetime
    state: GrantState


class Tool(StrictSchema):
    """Allowlisted bridge tool descriptor matching OpenAPI `Tool`."""

    name: str
    scope: str
    description: str


class Result(StrictSchema):
    """Bridge invocation envelope matching OpenAPI `Result`."""

    request_id: str
    data_json: str


class CreateConnectionRequest(StrictSchema):
    """Request body for POST /admin/connections (`source` comes strictly from server config)."""

    target: str = Field(min_length=1, max_length=128)
    scopes: list[str] = Field(min_length=1, max_length=64)
    expires_at: datetime


class AcceptConnectionRequest(StrictSchema):
    """Request body for POST /admin/connections/{id}/accept (MFA code required, SC-09)."""

    code: str = Field(min_length=1, max_length=16)


class BridgeInvokeRequest(StrictSchema):
    """Request body for POST /bridge/invoke (UTF-8 <= 16 KiB enforced in service)."""

    grant_id: str = Field(min_length=1, max_length=64)
    tool: str = Field(min_length=1, max_length=128)
    arguments_json: str


__all__ = [
    "AcceptConnectionRequest",
    "BridgeInvokeRequest",
    "CreateConnectionRequest",
    "Grant",
    "GrantState",
    "Result",
    "Tool",
]
