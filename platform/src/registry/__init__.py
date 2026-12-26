"""13-element module manifest contract and DAG-validated module registry."""

from registry.bootstrap import build_core_registry
from registry.manifest import LifecycleHooks, ModuleManifest, RouterMount
from registry.registry import ModuleRegistry

__all__ = [
    "LifecycleHooks",
    "ModuleManifest",
    "ModuleRegistry",
    "RouterMount",
    "build_core_registry",
]
