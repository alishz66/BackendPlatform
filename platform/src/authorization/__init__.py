"""RBAC 5-role definitions mapped to exact OpenAPI x-permission operation IDs."""

from authorization.roles import (
    ALL_ADMIN_PERMISSIONS,
    ALL_SERVICE_PERMISSIONS,
    ROLE_DEFINITIONS,
    RoleDefinition,
    get_role_definition,
    permissions_for_roles,
)

__all__ = [
    "ALL_ADMIN_PERMISSIONS",
    "ALL_SERVICE_PERMISSIONS",
    "ROLE_DEFINITIONS",
    "RoleDefinition",
    "get_role_definition",
    "permissions_for_roles",
]
