"""Async SQLAlchemy engine/session factory and connection pool budget calculator."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool


@dataclass(frozen=True, slots=True)
class ServicePoolSpec:
    """Pool sizing parameters for a single deployed service/process group."""

    name: str
    replicas: int
    workers: int
    pool_size: int
    max_overflow: int = 0


@dataclass(frozen=True, slots=True)
class PoolBudget:
    """Calculated total PostgreSQL connection budget across services."""

    services: tuple[ServicePoolSpec, ...]
    admin_reserve: int
    total_connections: int
    per_service: dict[str, int]


def calculate_pool_budget(
    services: Sequence[ServicePoolSpec],
    admin_reserve: int = 5,
) -> PoolBudget:
    """Calculate max connections: sum(replicas * workers * (pool_size + max_overflow)) + reserve."""
    if admin_reserve < 0:
        raise ValueError("admin_reserve must be >= 0.")

    per_service: dict[str, int] = {}
    service_total = 0
    for spec in services:
        if not spec.name.strip():
            raise ValueError("Service name must be non-empty.")
        if spec.name in per_service:
            raise ValueError(f"Duplicate service name '{spec.name}' in pool budget calculation.")
        if spec.replicas < 0:
            raise ValueError(f"replicas must be >= 0 for service '{spec.name}'.")
        if spec.workers < 0:
            raise ValueError(f"workers must be >= 0 for service '{spec.name}'.")
        if spec.pool_size < 1:
            raise ValueError(f"pool_size must be >= 1 for service '{spec.name}'.")
        if spec.max_overflow < 0:
            raise ValueError(f"max_overflow must be >= 0 for service '{spec.name}'.")
        budget = spec.replicas * spec.workers * (spec.pool_size + spec.max_overflow)
        per_service[spec.name] = budget
        service_total += budget

    return PoolBudget(
        services=tuple(services),
        admin_reserve=admin_reserve,
        total_connections=service_total + admin_reserve,
        per_service=per_service,
    )


@dataclass(frozen=True, slots=True)
class DatabaseConfig:
    """Configuration for async SQLAlchemy engines (PostgreSQL asyncpg or SQLite aiosqlite)."""

    url: str
    pool_size: int = 10
    max_overflow: int = 10
    pool_timeout: float = 30.0
    pool_recycle: int = 1800
    pool_pre_ping: bool = True
    echo: bool = False
    sqlite_busy_timeout_ms: int = 5000
    sqlite_wal_mode: bool = True
    sqlite_foreign_keys: bool = True
    use_null_pool: bool = False
    pgbouncer_transaction_pooling: bool = True


def _configure_sqlite_pragmas(
    engine: AsyncEngine,
    *,
    wal_mode: bool,
    busy_timeout_ms: int,
    foreign_keys: bool,
) -> None:
    if busy_timeout_ms < 0:
        raise ValueError("sqlite_busy_timeout_ms must be >= 0.")

    @event.listens_for(engine.sync_engine, "connect")
    def _on_sqlite_connect(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            if foreign_keys:
                cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)};")
            if wal_mode:
                cursor.execute("PRAGMA journal_mode=WAL;")
        finally:
            cursor.close()


def create_async_engine_from_config(config: DatabaseConfig) -> AsyncEngine:
    """Create a configured async SQLAlchemy engine for PostgreSQL or SQLite."""
    parsed = make_url(config.url)
    backend = parsed.get_backend_name()

    engine_kwargs: dict[str, Any] = {
        "echo": config.echo,
        "pool_pre_ping": config.pool_pre_ping,
    }

    if backend == "sqlite":
        is_memory = parsed.database in (None, "", ":memory:")
        if config.use_null_pool and not is_memory:
            engine_kwargs["poolclass"] = NullPool
        engine = create_async_engine(config.url, **engine_kwargs)
        _configure_sqlite_pragmas(
            engine,
            wal_mode=config.sqlite_wal_mode and not is_memory,
            busy_timeout_ms=config.sqlite_busy_timeout_ms,
            foreign_keys=config.sqlite_foreign_keys,
        )
        return engine

    if (
        backend == "postgresql"
        and parsed.get_driver_name() == "asyncpg"
        and config.pgbouncer_transaction_pooling
    ):
        engine_kwargs["connect_args"] = {
            "statement_cache_size": 0,
            "prepared_statement_cache_size": 0,
        }

    if config.use_null_pool:
        engine_kwargs["poolclass"] = NullPool
    else:
        engine_kwargs["pool_size"] = config.pool_size
        engine_kwargs["max_overflow"] = config.max_overflow
        engine_kwargs["pool_timeout"] = config.pool_timeout
        engine_kwargs["pool_recycle"] = config.pool_recycle
    return create_async_engine(config.url, **engine_kwargs)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async session factory with safe non-expiring commits."""
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


@asynccontextmanager
async def session_scope(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """Provide a transactional async session scope that rolls back on error."""
    async with session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


class DatabaseManager:
    """Container owning an async engine and its bound session factory."""

    def __init__(self, config: DatabaseConfig) -> None:
        self.config = config
        self.engine: AsyncEngine = create_async_engine_from_config(config)
        self.session_factory: async_sessionmaker[AsyncSession] = create_session_factory(self.engine)

    async def dispose(self) -> None:
        """Close all pooled connections cleanly."""
        await self.engine.dispose()
