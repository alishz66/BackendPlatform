"""Async database readiness probe returning platform_core HealthCheckResult."""

from __future__ import annotations

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from platform_core.ports import HealthCheckPort, HealthCheckResult


async def check_database_health(
    engine: AsyncEngine,
    *,
    name: str = "database",
    required: bool = True,
    timeout_sec: float = 2.0,
) -> HealthCheckResult:
    """Execute a bounded ``SELECT 1`` probe without leaking DSNs or exception details."""
    if timeout_sec <= 0:
        raise ValueError("timeout_sec must be > 0.")

    async def _ping() -> None:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(_ping(), timeout=timeout_sec)
    except Exception as exc:
        return HealthCheckResult(
            name=name,
            ok=False,
            required=required,
            detail=f"database_unreachable:{type(exc).__name__}",
        )
    return HealthCheckResult(name=name, ok=True, required=required, detail="ok")


class DatabaseHealthCheck(HealthCheckPort):
    """HealthCheckPort adapter probing an async SQLAlchemy engine."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        name: str = "database",
        required: bool = True,
        timeout_sec: float = 2.0,
    ) -> None:
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be > 0.")
        self._engine = engine
        self._name = name
        self._required = required
        self._timeout_sec = timeout_sec

    @property
    def name(self) -> str:
        return self._name

    @property
    def required(self) -> bool:
        return self._required

    async def check(self) -> HealthCheckResult:
        return await check_database_health(
            self._engine,
            name=self._name,
            required=self._required,
            timeout_sec=self._timeout_sec,
        )
