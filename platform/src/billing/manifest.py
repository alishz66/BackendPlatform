"""13-element ModuleManifest helper for the generic billing module."""

from __future__ import annotations

from billing.router import build_billing_router
from billing.service import BillingService
from platform_access.policy import AccessResolver
from registry.manifest import LifecycleHooks, ModuleManifest, RouterMount

BILLING_PERMISSIONS: tuple[str, ...] = (
    "post_internal_intents",
    "get_admin_payments",
    "get_admin_payments_id",
    "post_admin_payments_id_reconcile",
    "post_admin_payments_id_refunds",
    "get_admin_refunds",
    "post_admin_refunds_id_decision",
)


def get_billing_manifest(
    service: BillingService | None = None,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> ModuleManifest:
    """Return the typed 13-element ModuleManifest for generic payment infrastructure."""
    routers: tuple[RouterMount, ...] = ()
    if service is not None:
        routers = (
            RouterMount(
                router=build_billing_router(service, resolver=resolver, prefix=prefix)
            ),
        )
    return ModuleManifest(
        module_id="billing",
        version="4.0.0",
        dependencies=("core", "identity"),
        config_schema=None,
        routers=routers,
        permissions=BILLING_PERMISSIONS,
        migrations=("platform/migrations/versions/billing/0008_billing.py",),
        events_published=(
            "payment.paid",
            "payment.late_paid",
            "payment.refund_completed",
            "payment.refund_manual_required",
        ),
        events_subscribed=(),
        health_checks=(),
        lifecycle_hooks=LifecycleHooks(),
        tests=("tests/integration/test_billing_payments.py",),
        docs=("docs/BackendPlatform_Architectural_Analysis.md",),
        required_secrets=("PAYMENT_MERCHANT_SECRET",),
    )


__all__ = ["BILLING_PERMISSIONS", "build_billing_router", "get_billing_manifest"]
