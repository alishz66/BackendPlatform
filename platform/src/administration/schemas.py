"""Strict OpenAPI v4.0.0 schemas for the 13 core admin operations."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from platform_core.schemas import StrictSchema

UserStatus = Literal["active", "blocked"]


class Stats(StrictSchema):
    """Admin dashboard summary matching OpenAPI Stats."""

    users: int
    active_sessions: int
    pending: int | None = None


class AdminUser(StrictSchema):
    """PII-masked user view matching OpenAPI User."""

    id: str
    name: str
    email: str | None = None
    mobile: str | None = None
    status: UserStatus
    permissions: list[str]


class UserPage(StrictSchema):
    """Cursor-paginated user list matching OpenAPI UserPage."""

    items: list[AdminUser]
    next_cursor: str | None = None


class Role(StrictSchema):
    """RBAC role view matching OpenAPI Role."""

    id: str
    name: str
    permissions: list[str]


class Audit(StrictSchema):
    """Redacted audit log entry matching OpenAPI Audit."""

    id: str
    actor: str
    action: str
    target: str
    created_at: datetime
    request_id: str


class AuditPage(StrictSchema):
    """Cursor-paginated audit log list matching OpenAPI AuditPage."""

    items: list[Audit]
    next_cursor: str | None = None


class Notice(StrictSchema):
    """Notification delivery summary matching OpenAPI Notice."""

    id: str
    channel: str
    status: str
    created_at: datetime


class NoticePage(StrictSchema):
    """Cursor-paginated notification log matching OpenAPI NoticePage."""

    items: list[Notice]
    next_cursor: str | None = None


class Setting(StrictSchema):
    """Public editable setting view matching OpenAPI Setting."""

    key: str
    value: str
    version: int


class UserStatusRequest(StrictSchema):
    """Request body for post_admin_users_id_status."""

    status: UserStatus
    reason: str = Field(min_length=1, max_length=256)


class UserRolesRequest(StrictSchema):
    """Request body for post_admin_users_id_roles."""

    role_ids: list[str]
    code: str = Field(min_length=1, max_length=16)


class RoleUpsertRequest(StrictSchema):
    """Request body for post_admin_roles and put_admin_roles_id."""

    name: str = Field(min_length=1, max_length=64)
    permissions: list[str]


class SettingUpdateRequest(StrictSchema):
    """Request body for post_admin_settings_key."""

    value: str = Field(max_length=2000)
    code: str = Field(min_length=1, max_length=16)
