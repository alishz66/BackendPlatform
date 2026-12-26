"""Minimal core bootstrap registry with extension points for later waves."""

from __future__ import annotations

from collections.abc import Sequence

from registry.manifest import ModuleManifest
from registry.registry import ModuleRegistry


def build_core_registry(extra_manifests: Sequence[ModuleManifest] = ()) -> ModuleRegistry:
    """Create a ModuleRegistry containing the minimal core manifest plus optional modules."""
    registry = ModuleRegistry()
    registry.register(
        ModuleManifest(
            module_id="core",
            version="4.0.0",
            dependencies=(),
            permissions=(),
            migrations=(),
            events_published=(),
            events_subscribed=(),
            health_checks=(),
            tests=("tests/unit/test_core_foundation.py",),
            docs=("docs/BackendPlatform_Architectural_Analysis.md",),
        )
    )
    for manifest in extra_manifests:
        registry.register(manifest)
    return registry
