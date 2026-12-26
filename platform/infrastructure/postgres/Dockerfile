# PostgreSQL 17 with pgvector extension and pgBackRest client for PITR DR (ADR-08)
FROM pgvector/pgvector:pg17

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        pgbackrest \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /var/log/pgbackrest /var/spool/pgbackrest /etc/pgbackrest \
    && chown -R postgres:postgres /var/log/pgbackrest /var/spool/pgbackrest /etc/pgbackrest

# Notes:
# - Configure archive_timeout=60s, archive_mode=on, wal_level=replica at runtime
#   (see platform/compose.yaml and infrastructure/backup/pgbackrest.conf.template).
# - Runs as non-root `postgres` user.
USER postgres
