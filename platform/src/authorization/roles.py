"""5-role RBAC matrix definitions mapped to exact OpenAPI x-permission names."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RoleDefinition:
    """Immutable RBAC role specification."""

    name: str
    display_name: str
    description: str
    permissions: frozenset[str]


# All 35 exact OpenAPI `x-access: admin` permissions (x-permission == operationId).
ALL_ADMIN_PERMISSIONS: frozenset[str] = frozenset(
    {
        # core (13)
        "get_admin_dashboard",
        "get_admin_users",
        "get_admin_users_id",
        "post_admin_users_id_status",
        "post_admin_users_id_roles",
        "post_admin_users_id_revoke",
        "get_admin_roles",
        "post_admin_roles",
        "put_admin_roles_id",
        "get_admin_settings",
        "post_admin_settings_key",
        "get_admin_audit",
        "get_admin_notifications",
        # ops (5)
        "get_admin_ops_health",
        "get_admin_ops_metrics",
        "get_admin_jobs",
        "get_admin_flags",
        "put_admin_flags_key",
        # billing (6)
        "get_admin_payments",
        "get_admin_payments_id",
        "post_admin_payments_id_reconcile",
        "post_admin_payments_id_refunds",
        "get_admin_refunds",
        "post_admin_refunds_id_decision",
        # bridge (4)
        "get_admin_connections",
        "post_admin_connections",
        "post_admin_connections_id_accept",
        "delete_admin_connections_id",
        # ai (6)
        "post_admin_ai_runs",
        "get_admin_ai_runs_id",
        "get_admin_ai_usage",
        "get_admin_ai_proposals",
        "get_admin_ai_proposals_id",
        "post_admin_ai_proposals_id_decision",
        # realtime (1)
        "admin_stream_ticket",
    }
)

# All 4 exact OpenAPI `x-access: service` permissions (x-permission == operationId).
ALL_SERVICE_PERMISSIONS: frozenset[str] = frozenset(
    {
        "post_internal_intents",
        "post_internal_notifications",
        "get_bridge_tools",
        "post_bridge_invoke",
    }
)

_COMMON_PANEL_READ: frozenset[str] = frozenset(
    {
        "get_admin_dashboard",
        "admin_stream_ticket",
    }
)

ROLE_DEFINITIONS: dict[str, RoleDefinition] = {
    "product_manager": RoleDefinition(
        name="product_manager",
        display_name="Product Manager",
        description="Manages runtime settings, feature flags, bridge connections, and AI usage.",
        permissions=_COMMON_PANEL_READ
        | frozenset(
            {
                "get_admin_settings",
                "post_admin_settings_key",
                "get_admin_flags",
                "put_admin_flags_key",
                "get_admin_ops_health",
                "get_admin_ops_metrics",
                "get_admin_jobs",
                "get_admin_notifications",
                "get_admin_roles",
                "post_admin_roles",
                "put_admin_roles_id",
                "post_admin_users_id_roles",
                "get_admin_users",
                "get_admin_users_id",
                "get_admin_connections",
                "post_admin_connections",
                "delete_admin_connections_id",
                "post_admin_ai_runs",
                "get_admin_ai_runs_id",
                "get_admin_ai_usage",
                "get_admin_ai_proposals",
                "get_admin_ai_proposals_id",
            }
        ),
    ),
    "support": RoleDefinition(
        name="support",
        display_name="Support",
        description="Handles user status, session revocation, notifications, and read-only checks.",
        permissions=_COMMON_PANEL_READ
        | frozenset(
            {
                "get_admin_users",
                "get_admin_users_id",
                "post_admin_users_id_status",
                "post_admin_users_id_revoke",
                "get_admin_notifications",
                "get_admin_ops_health",
                "get_admin_jobs",
                "get_admin_payments",
                "get_admin_payments_id",
                "get_admin_refunds",
                "get_admin_ai_runs_id",
            }
        ),
    ),
    "finance": RoleDefinition(
        name="finance",
        display_name="Finance",
        description="Inspects payments/refunds, reconciles transactions, and requests refunds.",
        permissions=_COMMON_PANEL_READ
        | frozenset(
            {
                "get_admin_payments",
                "get_admin_payments_id",
                "post_admin_payments_id_reconcile",
                "post_admin_payments_id_refunds",
                "get_admin_refunds",
                "get_admin_ai_usage",
                "get_admin_audit",
            }
        ),
    ),
    "approver": RoleDefinition(
        name="approver",
        display_name="Approver",
        description="Executes separation-of-duties approvals for refunds, AI proposals, and links.",
        permissions=_COMMON_PANEL_READ
        | frozenset(
            {
                "get_admin_payments",
                "get_admin_payments_id",
                "get_admin_refunds",
                "post_admin_refunds_id_decision",
                "get_admin_connections",
                "post_admin_connections_id_accept",
                "get_admin_ai_proposals",
                "get_admin_ai_proposals_id",
                "post_admin_ai_proposals_id_decision",
                "get_admin_audit",
            }
        ),
    ),
    "auditor": RoleDefinition(
        name="auditor",
        display_name="Auditor",
        description="Strictly read-only visibility across audit logs, users, ops, billing, and AI.",
        permissions=_COMMON_PANEL_READ
        | frozenset(
            {
                "get_admin_users",
                "get_admin_users_id",
                "get_admin_roles",
                "get_admin_settings",
                "get_admin_audit",
                "get_admin_notifications",
                "get_admin_ops_health",
                "get_admin_ops_metrics",
                "get_admin_jobs",
                "get_admin_flags",
                "get_admin_payments",
                "get_admin_payments_id",
                "get_admin_refunds",
                "get_admin_connections",
                "get_admin_ai_runs_id",
                "get_admin_ai_usage",
                "get_admin_ai_proposals",
                "get_admin_ai_proposals_id",
            }
        ),
    ),
}


def get_role_definition(role_name: str) -> RoleDefinition | None:
    """Return a canonical role definition by normalized role key."""
    return ROLE_DEFINITIONS.get(role_name.strip().lower())


def permissions_for_roles(role_names: Iterable[str]) -> frozenset[str]:
    """Compute the union of valid OpenAPI x-permission identifiers for the given role keys."""
    granted: set[str] = set()
    for name in role_names:
        role = get_role_definition(name)
        if role is not None:
            granted.update(role.permissions)
    return frozenset(granted)
