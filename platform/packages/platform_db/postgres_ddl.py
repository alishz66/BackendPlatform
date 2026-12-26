"""Pure PostgreSQL DDL generators with strict identifier validation (SQLi guard)."""

from __future__ import annotations

import re
from dataclasses import dataclass

_PG_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_FORBIDDEN_ROLE_OR_DB_NAMES = frozenset(
    {
        "all",
        "current_role",
        "current_user",
        "none",
        "postgres",
        "public",
        "session_user",
    }
)
_FORBIDDEN_SCHEMA_NAMES = frozenset(
    {
        "all",
        "current_user",
        "information_schema",
        "none",
        "pg_catalog",
        "pg_toast",
        "session_user",
    }
)


def validate_pg_identifier(
    name: str,
    *,
    label: str = "identifier",
    allow_public_schema: bool = False,
) -> str:
    """Validate a PostgreSQL identifier strictly against injection and reserved names."""
    if not isinstance(name, str) or not _PG_IDENTIFIER_RE.fullmatch(name):
        raise ValueError(
            f"Invalid PostgreSQL {label} {name!r}: must match ^[a-z_][a-z0-9_]{{0,62}}$."
        )
    forbidden = _FORBIDDEN_SCHEMA_NAMES if allow_public_schema else _FORBIDDEN_ROLE_OR_DB_NAMES
    if name in forbidden:
        raise ValueError(f"Forbidden PostgreSQL {label} name {name!r}.")
    return name


def build_pgvector_extension_ddl(*, schema: str = "public") -> str:
    """Emit DDL enabling the pgvector extension inside a validated schema."""
    safe_schema = validate_pg_identifier(schema, label="schema", allow_public_schema=True)
    return f'CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA "{safe_schema}";'


@dataclass(frozen=True, slots=True)
class RoleSeparationDDL:
    """Immutable collection of PostgreSQL role-separation DDL statements."""

    statements: tuple[str, ...]

    def as_sql(self) -> str:
        """Render all statements separated by newlines."""
        return "\n".join(self.statements)


def build_role_separation_ddl(
    *,
    database: str,
    owner_role: str,
    migrator_role: str,
    runtime_role: str,
    schema: str = "public",
    enable_pgvector: bool = True,
) -> RoleSeparationDDL:
    """Emit PostgreSQL DDL separating owner, migrator, and runtime roles cleanly."""
    safe_db = validate_pg_identifier(database, label="database")
    safe_owner = validate_pg_identifier(owner_role, label="owner_role")
    safe_migrator = validate_pg_identifier(migrator_role, label="migrator_role")
    safe_runtime = validate_pg_identifier(runtime_role, label="runtime_role")
    safe_schema = validate_pg_identifier(schema, label="schema", allow_public_schema=True)

    if len({safe_owner, safe_migrator, safe_runtime}) != 3:
        raise ValueError("owner_role, migrator_role, and runtime_role must be distinct.")

    statements: list[str] = [
        f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{safe_owner}') "
        f'THEN CREATE ROLE "{safe_owner}" NOLOGIN; END IF; END $$;',
        f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{safe_migrator}') "
        f'THEN CREATE ROLE "{safe_migrator}" LOGIN; END IF; END $$;',
        f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{safe_runtime}') "
        f'THEN CREATE ROLE "{safe_runtime}" LOGIN; END IF; END $$;',
        f'REVOKE ALL ON DATABASE "{safe_db}" FROM PUBLIC;',
        f'REVOKE CONNECT ON DATABASE "{safe_db}" FROM PUBLIC;',
        f'REVOKE CREATE ON SCHEMA "{safe_schema}" FROM PUBLIC;',
        f'ALTER DATABASE "{safe_db}" OWNER TO "{safe_owner}";',
        f'ALTER SCHEMA "{safe_schema}" OWNER TO "{safe_owner}";',
        f'GRANT CONNECT, TEMPORARY ON DATABASE "{safe_db}" TO "{safe_migrator}";',
        f'GRANT USAGE, CREATE ON SCHEMA "{safe_schema}" TO "{safe_migrator}";',
        f'GRANT "{safe_owner}" TO "{safe_migrator}";',
        f'GRANT CONNECT ON DATABASE "{safe_db}" TO "{safe_runtime}";',
        f'GRANT USAGE ON SCHEMA "{safe_schema}" TO "{safe_runtime}";',
        f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA "{safe_schema}" '
        f'TO "{safe_runtime}";',
        f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA "{safe_schema}" TO "{safe_runtime}";',
        f'ALTER DEFAULT PRIVILEGES FOR ROLE "{safe_migrator}" IN SCHEMA "{safe_schema}" '
        f'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "{safe_runtime}";',
        f'ALTER DEFAULT PRIVILEGES FOR ROLE "{safe_migrator}" IN SCHEMA "{safe_schema}" '
        f'GRANT USAGE, SELECT ON SEQUENCES TO "{safe_runtime}";',
    ]
    if enable_pgvector:
        statements.append(build_pgvector_extension_ddl(schema=safe_schema))

    return RoleSeparationDDL(statements=tuple(statements))
