"""DAG-validated ModuleRegistry enforcing zero-route/zero-worker/zero-secret disablement."""

from __future__ import annotations

from collections import deque

from fastapi import FastAPI

from platform_core.errors import StartupError
from platform_core.ports import HealthCheckPort
from registry.manifest import ModuleManifest


class ModuleRegistry:
    """Holds registered manifests and resolves enabled modules in topological order."""

    def __init__(self) -> None:
        self._manifests: dict[str, ModuleManifest] = {}

    def register(self, manifest: ModuleManifest) -> None:
        """Register a module manifest; reject duplicates or blank IDs."""
        module_id = manifest.module_id.strip()
        if not module_id:
            raise StartupError("Module manifest module_id cannot be empty.")
        if module_id in self._manifests:
            raise StartupError(f"Duplicate module registration for '{module_id}'.")
        self._manifests[module_id] = manifest

    @property
    def registered_ids(self) -> tuple[str, ...]:
        """Return all registered module IDs."""
        return tuple(self._manifests.keys())

    def get(self, module_id: str) -> ModuleManifest | None:
        """Return the manifest for module_id, if registered."""
        return self._manifests.get(module_id)

    def resolve_order(self, enabled_ids: tuple[str, ...] | None = None) -> list[ModuleManifest]:
        """Return manifests sorted topologically; raise StartupError on cycles or missing deps."""
        if enabled_ids is None:
            target_ids = set(self._manifests.keys())
        else:
            target_ids = set(enabled_ids)
            missing = sorted(target_ids - self._manifests.keys())
            if missing:
                raise StartupError(f"Unknown enabled module(s): {', '.join(missing)}.")

        # Always expand check over dependencies of enabled modules.
        for mod_id in sorted(target_ids):
            manifest = self._manifests[mod_id]
            for dep in manifest.dependencies:
                if dep not in self._manifests:
                    raise StartupError(
                        f"Module '{mod_id}' depends on unregistered module '{dep}'."
                    )
                if dep not in target_ids:
                    raise StartupError(
                        f"Module '{mod_id}' depends on disabled module '{dep}'."
                    )

        indegree: dict[str, int] = {mod_id: 0 for mod_id in target_ids}
        dependents: dict[str, list[str]] = {mod_id: [] for mod_id in target_ids}

        for mod_id in sorted(target_ids):
            for dep in dict.fromkeys(self._manifests[mod_id].dependencies):
                dependents[dep].append(mod_id)
                indegree[mod_id] += 1

        queue: deque[str] = deque(sorted(m for m, deg in indegree.items() if deg == 0))
        ordered: list[ModuleManifest] = []

        while queue:
            current = queue.popleft()
            ordered.append(self._manifests[current])
            for child in sorted(dependents[current]):
                indegree[child] -= 1
                if indegree[child] == 0:
                    queue.append(child)

        if len(ordered) != len(target_ids):
            cyclic = sorted(m for m, deg in indegree.items() if deg > 0)
            raise StartupError(
                f"Circular module dependency detected involving: {', '.join(cyclic)}."
            )
        return ordered

    def required_secrets_map(self, enabled_ids: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
        """Return secret requirements ONLY for enabled modules."""
        enabled_set = set(enabled_ids)
        return {
            mod_id: manifest.required_secrets
            for mod_id, manifest in self._manifests.items()
            if mod_id in enabled_set and manifest.required_secrets
        }

    def mount_routers(self, app: FastAPI, enabled_manifests: list[ModuleManifest]) -> None:
        """Mount routers solely for enabled modules; disabled modules expose zero routes."""
        for manifest in enabled_manifests:
            for mount in manifest.routers:
                app.include_router(mount.router, prefix=mount.prefix)

    def collect_health_checks(
        self, enabled_manifests: list[ModuleManifest]
    ) -> list[HealthCheckPort]:
        """Collect readiness health probes solely from enabled modules."""
        checks: list[HealthCheckPort] = []
        for manifest in enabled_manifests:
            checks.extend(manifest.health_checks)
        return checks
