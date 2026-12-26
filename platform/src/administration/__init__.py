"""Core administration module exposing the 13 OpenAPI v4.0.0 admin operations."""

from administration.manifest import build_admin_router, get_admin_manifest
from administration.models import AppSettingRecord
from administration.service import ALLOWED_PUBLIC_SETTINGS, AdminService

__all__ = [
    "ALLOWED_PUBLIC_SETTINGS",
    "AdminService",
    "AppSettingRecord",
    "build_admin_router",
    "get_admin_manifest",
]
