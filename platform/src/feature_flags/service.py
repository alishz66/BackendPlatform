"""In-memory / port-backed versioned FeatureFlagService with optimistic locking."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from platform_core.clock import Clock, SystemClock
from platform_core.errors import ConflictError


class FeatureFlagConflictError(ConflictError):
    """Raised when toggling a feature flag with a stale version."""

    code = "FLAG_VERSION_CONFLICT"


@dataclass(frozen=True, slots=True)
class FeatureFlag:
    """Immutable snapshot of a versioned feature flag."""

    key: str
    enabled: bool
    version: int
    updated_at: datetime
    description: str = ""


@runtime_checkable
class FeatureFlagStore(Protocol):
    """Storage port allowing database-backed implementations in later waves."""

    def get(self, key: str) -> FeatureFlag | None:
        ...

    def list_all(self) -> list[FeatureFlag]:
        ...

    def save(self, flag: FeatureFlag) -> None:
        ...


class InMemoryFeatureFlagStore:
    """Thread-safe-by-value in-memory store for core boot and tests."""

    def __init__(self) -> None:
        self._flags: dict[str, FeatureFlag] = {}

    def get(self, key: str) -> FeatureFlag | None:
        return self._flags.get(key)

    def list_all(self) -> list[FeatureFlag]:
        return [self._flags[k] for k in sorted(self._flags)]

    def save(self, flag: FeatureFlag) -> None:
        self._flags[flag.key] = flag


class FeatureFlagService:
    """Non-destructive versioned feature flag manager."""

    def __init__(
        self,
        store: FeatureFlagStore | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._store: FeatureFlagStore = store or InMemoryFeatureFlagStore()
        self._clock: Clock = clock or SystemClock()

    def get(self, key: str) -> FeatureFlag | None:
        """Return the current flag state or None if unregistered."""
        return self._store.get(key.strip())

    def is_enabled(self, key: str, *, default: bool = False) -> bool:
        """Return whether a flag is enabled without deleting or mutating data."""
        flag = self.get(key)
        return flag.enabled if flag is not None else default

    def list_flags(self) -> list[FeatureFlag]:
        """Return all registered flags sorted by key."""
        return self._store.list_all()

    def set_flag(
        self,
        key: str,
        *,
        enabled: bool,
        expected_version: int | None = None,
        description: str | None = None,
    ) -> FeatureFlag:
        """Create or non-destructively toggle a flag using optimistic version checks."""
        normalized_key = key.strip()
        if not normalized_key:
            raise ValueError("Feature flag key cannot be empty.")

        current = self._store.get(normalized_key)
        if current is None:
            if expected_version is not None and expected_version != 0:
                raise FeatureFlagConflictError(
                    f"Feature flag '{normalized_key}' does not exist at version {expected_version}."
                )
            new_flag = FeatureFlag(
                key=normalized_key,
                enabled=enabled,
                version=1,
                updated_at=self._clock.now(),
                description=description or "",
            )
            self._store.save(new_flag)
            return new_flag

        if expected_version is None or expected_version != current.version:
            raise FeatureFlagConflictError(
                f"Stale version for feature flag '{normalized_key}': "
                f"expected {current.version}, got {expected_version}."
            )

        updated = FeatureFlag(
            key=normalized_key,
            enabled=enabled,
            version=current.version + 1,
            updated_at=self._clock.now(),
            description=current.description if description is None else description,
        )
        self._store.save(updated)
        return updated
