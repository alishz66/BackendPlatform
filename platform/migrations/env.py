"""Alembic async environment with multi-branch recursive discovery and SQLite batch mode."""

from __future__ import annotations

import asyncio
import os
import sys
from logging.config import fileConfig
from pathlib import Path
from typing import Any

from alembic import context
from sqlalchemy import event, pool
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import async_engine_from_config

MIGRATIONS_DIR = Path(__file__).resolve().parent
PLATFORM_DIR = MIGRATIONS_DIR.parent
REPO_ROOT = PLATFORM_DIR.parent
VERSIONS_ROOT = MIGRATIONS_DIR / "versions"

# Ensure platform packages/src are importable without shadowing stdlib `platform`.
for _import_root in (PLATFORM_DIR / "packages", PLATFORM_DIR / "src"):
    _root_str = str(_import_root)
    if _root_str not in sys.path:
        sys.path.insert(0, _root_str)

from database import models as _core_models  # noqa: E402, F401
from platform_db.base import Base  # noqa: E402

# Ordered registry of module migration branch subdirectories (SC-01).
KNOWN_BRANCH_DIRS: tuple[str, ...] = (
    "core",
    "audit",
    "identity",
    "admin",
    "jobs",
    "notifications",
    "storage",
    "billing",
    "bridge",
    "ai",
    "knowledge",
    "webhooks",
    "tenancy",
    "ai_gov",
    "v5_sec",
    "workflows",
    "ai_agents",
    "merges",
)

DEFAULT_SQLITE_URL = "sqlite+aiosqlite:///./backend_platform.db"

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def discover_version_locations(versions_root: Path | None = None) -> list[Path]:
    """Return existing migration branch directories across KNOWN_BRANCH_DIRS and extras."""
    root = versions_root or VERSIONS_ROOT
    discovered: list[Path] = []
    seen: set[Path] = set()

    for branch in KNOWN_BRANCH_DIRS:
        candidate = (root / branch).resolve()
        if candidate.is_dir() and candidate not in seen:
            discovered.append(candidate)
            seen.add(candidate)

    if root.is_dir():
        for entry in sorted(root.iterdir()):
            if (
                entry.is_dir()
                and not entry.name.startswith(".")
                and entry.name != "__pycache__"
            ):
                resolved = entry.resolve()
                if resolved not in seen:
                    discovered.append(resolved)
                    seen.add(resolved)

    return discovered


def _resolve_database_url() -> str:
    x_args = context.get_x_argument(as_dictionary=True)
    x_url = x_args.get("db_url")
    if x_url:
        return x_url
    configured = (config.get_main_option("sqlalchemy.url") or "").strip()
    if configured:
        return configured
    env_url = os.environ.get("DATABASE_URL", "").strip()
    if env_url:
        return env_url
    return DEFAULT_SQLITE_URL


def _configure_version_locations() -> list[str]:
    locations = [str(path) for path in discover_version_locations()]
    if not locations:
        locations = [str(VERSIONS_ROOT.resolve())]
    config.set_main_option("version_locations", " ".join(locations))
    return locations


def _build_configure_kwargs(dialect_name: str, **extra: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "target_metadata": target_metadata,
        "compare_type": True,
        "compare_server_default": True,
        "render_as_batch": dialect_name == "sqlite",
        **extra,
    }
    return kwargs


def _attach_sqlite_pragmas(sync_engine: Any) -> None:
    @event.listens_for(sync_engine, "connect")
    def _on_sqlite_connect(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA busy_timeout=5000;")
        finally:
            cursor.close()


def run_migrations_offline() -> None:
    """Run migrations in offline SQL-emission mode."""
    _configure_version_locations()
    url = _resolve_database_url()
    dialect_name = make_url(url).get_backend_name()
    context.configure(
        **_build_configure_kwargs(
            dialect_name,
            url=url,
            literal_binds=True,
            dialect_opts={"paramstyle": "named"},
        )
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Execute migrations against a synchronous SQLAlchemy connection."""
    dialect_name = connection.dialect.name
    context.configure(**_build_configure_kwargs(dialect_name, connection=connection))
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Create an async engine and run migrations via ``run_sync``."""
    _configure_version_locations()
    url = _resolve_database_url()
    parsed = make_url(url)
    section = dict(config.get_section(config.config_ini_section) or {})
    section["sqlalchemy.url"] = url

    connectable = async_engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    if parsed.get_backend_name() == "sqlite":
        _attach_sqlite_pragmas(connectable.sync_engine)

    try:
        async with connectable.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations against an injected connection or a new async engine."""
    _configure_version_locations()
    injected_connection = config.attributes.get("connection")
    if injected_connection is not None:
        do_run_migrations(injected_connection)
        return
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
