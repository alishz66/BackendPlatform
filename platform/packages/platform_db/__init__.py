"""Reusable async database primitives (PostgreSQL + SQLite dual-dialect)."""

from platform_db.base import NAMING_CONVENTION, Base, UTCTimestampMixin, VersionMixin
from platform_db.engine import (
    DatabaseConfig,
    DatabaseManager,
    PoolBudget,
    ServicePoolSpec,
    calculate_pool_budget,
    create_async_engine_from_config,
    create_session_factory,
    session_scope,
)
from platform_db.pagination import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    CursorPayload,
    apply_keyset_pagination,
    build_cursor_page,
    clamp_limit,
    decode_cursor,
    encode_cursor,
)
from platform_db.postgres_ddl import (
    RoleSeparationDDL,
    build_pgvector_extension_ddl,
    build_role_separation_ddl,
    validate_pg_identifier,
)
from platform_db.types import (
    JSONPortable,
    UniqueNullsNotDistinctIndex,
    UTCDateTime,
    unique_nulls_not_distinct_index,
)

__all__ = [
    "DEFAULT_PAGE_LIMIT",
    "MAX_PAGE_LIMIT",
    "NAMING_CONVENTION",
    "Base",
    "CursorPayload",
    "DatabaseConfig",
    "DatabaseManager",
    "JSONPortable",
    "PoolBudget",
    "RoleSeparationDDL",
    "ServicePoolSpec",
    "UTCDateTime",
    "UTCTimestampMixin",
    "UniqueNullsNotDistinctIndex",
    "VersionMixin",
    "apply_keyset_pagination",
    "build_cursor_page",
    "build_pgvector_extension_ddl",
    "build_role_separation_ddl",
    "calculate_pool_budget",
    "clamp_limit",
    "create_async_engine_from_config",
    "create_session_factory",
    "decode_cursor",
    "encode_cursor",
    "session_scope",
    "unique_nulls_not_distinct_index",
    "validate_pg_identifier",
]
