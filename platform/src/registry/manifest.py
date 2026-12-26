"""Typed 13-element ModuleManifest contract matching Architectural Analysis §2.1."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from fastapi import APIRouter
from pydantic import BaseModel

from platform_core.ports import HealthCheckPort

LifecycleCallback = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class LifecycleHooks:
    """Async startup and shutdown hooks owned by a module."""

    on_startup: tuple[LifecycleCallback, ...] = ()
    on_shutdown: tuple[LifecycleCallback, ...] = ()


@dataclass(frozen=True, slots=True)
class RouterMount:
    """FastAPI router registration descriptor."""

    router: APIRouter
    prefix: str = ""


@dataclass(frozen=True, slots=True)
class ModuleManifest:
    """Complete 13-element module manifest contract."""

    module_id: str
    version: str
    dependencies: tuple[str, ...] = ()
    config_schema: type[BaseModel] | None = None
    routers: tuple[RouterMount, ...] = ()
    permissions: tuple[str, ...] = ()
    migrations: tuple[str, ...] = ()
    events_published: tuple[str, ...] = ()
    events_subscribed: tuple[str, ...] = ()
    health_checks: tuple[HealthCheckPort, ...] = ()
    lifecycle_hooks: LifecycleHooks = field(default_factory=LifecycleHooks)
    tests: tuple[str, ...] = ()
    docs: tuple[str, ...] = ()
    required_secrets: tuple[str, ...] = ()
