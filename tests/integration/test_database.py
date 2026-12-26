"""Integration tests for platform_db, database models, Alembic, and IdempotencyService."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    inspect,
    select,
    text,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column, sessionmaker
from sqlalchemy.schema import CreateIndex

from database import (
    AsyncFeatureFlagRepository,
    DatabaseHealthCheck,
    FeatureFlagRecord,
    IdempotencyConflictError,
    IdempotencyInProgressError,
    IdempotencyService,
    InboxEvent,
    OutboxEvent,
    SQLAlchemyFeatureFlagStore,
    compute_body_hash,
)
from feature_flags.service import FeatureFlagConflictError, FeatureFlagService, FeatureFlagStore
from platform_core.errors import ConflictError, ValidationAppError
from platform_core.ports import HealthCheckPort
from platform_db import (
    Base,
    DatabaseConfig,
    DatabaseManager,
    ServicePoolSpec,
    UniqueNullsNotDistinctIndex,
    UTCDateTime,
    apply_keyset_pagination,
    build_cursor_page,
    build_pgvector_extension_ddl,
    build_role_separation_ddl,
    calculate_pool_budget,
    clamp_limit,
    create_async_engine_from_config,
    create_session_factory,
    decode_cursor,
    encode_cursor,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"


class _FakeClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


def _alembic_config(db_url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _list_tables(sync_conn: Any) -> set[str]:
    return set(inspect(sync_conn).get_table_names())


def _sqlite_url(tmp_path: Path, filename: str = "test.db") -> str:
    return f"sqlite+aiosqlite:///{(tmp_path / filename).as_posix()}"


async def _create_manager(tmp_path: Path, filename: str = "test.db") -> DatabaseManager:
    manager = DatabaseManager(DatabaseConfig(url=_sqlite_url(tmp_path, filename)))
    async with manager.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return manager


def test_alembic_single_head_and_roundtrip(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path, "alembic_roundtrip.db")
    cfg = _alembic_config(db_url)
    script = ScriptDirectory.from_config(cfg)

    heads = script.get_heads()
    assert heads == ["0001_core_initial"]
    head_rev = script.get_revision(heads[0])
    assert head_rev is not None
    assert head_rev.branch_labels == {"core"}

    command.upgrade(cfg, "head")
    sync_engine_url = db_url.replace("sqlite+aiosqlite://", "sqlite://")
    from sqlalchemy import create_engine

    sync_engine = create_engine(sync_engine_url)
    try:
        with sync_engine.connect() as conn:
            assert {"outbox", "inbox", "idempotency_keys", "feature_flags"} <= _list_tables(conn)

        command.downgrade(cfg, "base")
        with sync_engine.connect() as conn:
            remaining = _list_tables(conn)
            assert remaining.isdisjoint({"outbox", "inbox", "idempotency_keys", "feature_flags"})

        command.upgrade(cfg, "head")
        with sync_engine.connect() as conn:
            assert {"outbox", "inbox", "idempotency_keys", "feature_flags"} <= _list_tables(conn)
    finally:
        sync_engine.dispose()


async def test_sqlite_pragmas_enabled_on_file_db(tmp_path: Path) -> None:
    manager = await _create_manager(tmp_path, "pragmas.db")
    try:
        async with manager.engine.connect() as conn:
            journal_mode = (await conn.execute(text("PRAGMA journal_mode;"))).scalar_one()
            busy_timeout = (await conn.execute(text("PRAGMA busy_timeout;"))).scalar_one()
            foreign_keys = (await conn.execute(text("PRAGMA foreign_keys;"))).scalar_one()
        assert str(journal_mode).lower() == "wal"
        assert int(busy_timeout) == 5000
        assert int(foreign_keys) == 1
    finally:
        await manager.dispose()


async def test_utc_datetime_roundtrip_and_naive_rejection(tmp_path: Path) -> None:
    manager = await _create_manager(tmp_path, "utc.db")
    try:
        tehran_tz = timezone(timedelta(hours=3, minutes=30))
        aware_tehran = datetime(2026, 6, 15, 12, 30, 0, tzinfo=tehran_tz)
        expected_utc = datetime(2026, 6, 15, 9, 0, 0, tzinfo=UTC)

        async with manager.session_factory() as session:
            event = OutboxEvent(
                event_id="evt-utc-1",
                aggregate="file",
                resource_id="f-1",
                seq=1,
                payload_version=1,
                topic="file.uploaded",
                payload_json={"nested": [1, 2, {"ok": True}]},
                attempts=0,
                next_attempt_at=aware_tehran,
                created_at=aware_tehran,
                updated_at=aware_tehran,
            )
            session.add(event)
            await session.commit()

        async with manager.session_factory() as session:
            loaded = await session.scalar(
                select(OutboxEvent).where(OutboxEvent.event_id == "evt-utc-1")
            )
            assert loaded is not None
            assert loaded.created_at.tzinfo == UTC
            assert loaded.next_attempt_at.tzinfo == UTC
            assert loaded.created_at == expected_utc
            assert loaded.next_attempt_at == expected_utc
            assert loaded.payload_json == {"nested": [1, 2, {"ok": True}]}

        # Naive datetime must be rejected at bind time.
        naive = datetime(2026, 6, 15, 9, 0, 0)
        async with manager.session_factory() as session:
            session.add(
                OutboxEvent(
                    event_id="evt-naive",
                    aggregate="file",
                    resource_id="f-2",
                    topic="file.uploaded",
                    payload_json={},
                    next_attempt_at=naive,
                )
            )
            with pytest.raises((ValueError, Exception)) as exc_info:
                await session.commit()
            assert "Naive datetime" in str(exc_info.value)
    finally:
        await manager.dispose()


async def test_unique_nulls_not_distinct_pg_and_sqlite_coalesce(tmp_path: Path) -> None:
    pg_meta = MetaData()
    pg_folders = Table(
        "test_folders",
        pg_meta,
        Column("id", Integer, primary_key=True),
        Column("owner_id", String(64), nullable=False),
        Column("parent_id", String(64), nullable=True),
        Column("name", String(128), nullable=False),
    )
    pg_helper = UniqueNullsNotDistinctIndex(
        "uq_test_folders_owner_parent_name",
        pg_folders.c.owner_id,
        pg_folders.c.parent_id,
        pg_folders.c.name,
        nullable_defaults={"parent_id": ""},
    )
    pg_idx = pg_helper.build_postgresql()
    pg_sql = str(CreateIndex(pg_idx).compile(dialect=postgresql.dialect()))
    assert "NULLS NOT DISTINCT" in pg_sql.upper()

    meta = MetaData()
    folders = Table(
        "test_folders",
        meta,
        Column("id", Integer, primary_key=True),
        Column("owner_id", String(64), nullable=False),
        Column("parent_id", String(64), nullable=True),
        Column("name", String(128), nullable=False),
    )

    missing_sentinel = UniqueNullsNotDistinctIndex(
        "uq_missing",
        folders.c.owner_id,
        folders.c.parent_id,
    )
    with pytest.raises(ValueError, match="COALESCE sentinel"):
        missing_sentinel.build_sqlite_coalesce()

    helper = UniqueNullsNotDistinctIndex(
        "uq_test_folders_owner_parent_name",
        folders.c.owner_id,
        folders.c.parent_id,
        folders.c.name,
        nullable_defaults={"parent_id": ""},
    )
    helper.for_dialect("sqlite")
    engine = create_async_engine_from_config(
        DatabaseConfig(url=_sqlite_url(tmp_path, "coalesce.db"))
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                folders.insert().values(id=1, owner_id="u1", parent_id=None, name="root")
            )
        with pytest.raises(IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(
                    folders.insert().values(id=2, owner_id="u1", parent_id=None, name="root")
                )
    finally:
        await engine.dispose()


def test_pool_budget_math_and_validation() -> None:
    budget = calculate_pool_budget(
        [
            ServicePoolSpec(name="api", replicas=3, workers=2, pool_size=5, max_overflow=5),
            ServicePoolSpec(name="worker", replicas=2, workers=1, pool_size=4, max_overflow=2),
        ],
        admin_reserve=8,
    )
    assert budget.per_service == {"api": 60, "worker": 12}
    assert budget.total_connections == 80
    assert budget.admin_reserve == 8

    with pytest.raises(ValueError, match="admin_reserve"):
        calculate_pool_budget([], admin_reserve=-1)
    with pytest.raises(ValueError, match="pool_size"):
        calculate_pool_budget([ServicePoolSpec(name="api", replicas=1, workers=1, pool_size=0)])
    with pytest.raises(ValueError, match="Duplicate service"):
        calculate_pool_budget(
            [
                ServicePoolSpec(name="api", replicas=1, workers=1, pool_size=1),
                ServicePoolSpec(name="api", replicas=1, workers=1, pool_size=1),
            ]
        )


def test_postgres_ddl_and_sqli_guard() -> None:
    ddl = build_role_separation_ddl(
        database="app_core",
        owner_role="app_owner",
        migrator_role="app_migrator",
        runtime_role="app_runtime",
        schema="public",
        enable_pgvector=True,
    )
    sql = ddl.as_sql()
    assert 'REVOKE CONNECT ON DATABASE "app_core" FROM PUBLIC;' in sql
    assert 'CREATE ROLE "app_owner" NOLOGIN;' in sql
    assert 'CREATE ROLE "app_migrator" LOGIN;' in sql
    assert 'CREATE ROLE "app_runtime" LOGIN;' in sql
    assert 'ALTER DEFAULT PRIVILEGES FOR ROLE "app_migrator"' in sql
    assert 'CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA "public";' in sql
    assert build_pgvector_extension_ddl(schema="rag_data") == (
        'CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA "rag_data";'
    )

    bad_identifiers = [
        "app; DROP TABLE users;--",
        'app"quoted',
        "app'quoted",
        "APP_UPPER",
        "bad-hyphen",
        "1starts_with_digit",
        "public",
        "postgres",
        "a" * 64,
        "",
    ]
    for bad in bad_identifiers:
        with pytest.raises(ValueError):
            build_role_separation_ddl(
                database=bad,
                owner_role="app_owner",
                migrator_role="app_migrator",
                runtime_role="app_runtime",
            )

    with pytest.raises(ValueError, match="distinct"):
        build_role_separation_ddl(
            database="app_core",
            owner_role="same_role",
            migrator_role="same_role",
            runtime_role="app_runtime",
        )


async def test_idempotency_replay_conflict_in_progress_and_replay_before_version(
    tmp_path: Path,
) -> None:
    manager = await _create_manager(tmp_path, "idempotency.db")
    clock = _FakeClock(datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC))
    service = IdempotencyService(
        manager.session_factory,
        clock=clock,
        ttl=timedelta(minutes=30),
    )

    try:
        # Canonical hash ignores dict key order.
        assert compute_body_hash({"a": 1, "b": 2}) == compute_body_hash({"b": 2, "a": 1})

        # Concurrent duplicate hits 409 IDEMPOTENCY_IN_PROGRESS.
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def slow_handler() -> tuple[int, dict[str, Any]]:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return 201, {"created_id": "item-1"}

        first_task = asyncio.create_task(
            service.execute_with_idempotency(
                principal="user:1",
                operation="post_item",
                key="key-1",
                payload={"name": "alpha", "count": 2},
                handler=slow_handler,
            )
        )
        await started.wait()

        with pytest.raises(IdempotencyInProgressError) as in_prog:
            await service.execute_with_idempotency(
                principal="user:1",
                operation="post_item",
                key="key-1",
                payload={"count": 2, "name": "alpha"},
                handler=slow_handler,
            )
        assert in_prog.value.status_code == 409
        assert in_prog.value.code == "IDEMPOTENCY_IN_PROGRESS"

        release.set()
        status1, body1, replay1 = await first_task
        assert (status1, body1, replay1) == (201, {"created_id": "item-1"}, False)
        assert calls == 1

        # Replay executes BEFORE If-Match/version check (SC-12).
        version_check_called = 0

        def stale_version_check() -> None:
            nonlocal version_check_called
            version_check_called += 1
            raise ConflictError("Stale If-Match header", code="PRECONDITION_FAILED")

        status2, body2, replay2 = await service.execute_with_idempotency(
            principal="user:1",
            operation="post_item",
            key="key-1",
            payload={"count": 2, "name": "alpha"},
            handler=slow_handler,
            version_check=stale_version_check,
        )
        assert (status2, body2, replay2) == (201, {"created_id": "item-1"}, True)
        assert version_check_called == 0
        assert calls == 1

        # Mismatched body hash yields 409 IDEMPOTENCY_CONFLICT.
        with pytest.raises(IdempotencyConflictError) as conflict:
            await service.execute_with_idempotency(
                principal="user:1",
                operation="post_item",
                key="key-1",
                payload={"name": "beta", "count": 2},
                handler=slow_handler,
            )
        assert conflict.value.status_code == 409
        assert conflict.value.code == "IDEMPOTENCY_CONFLICT"

        # Failure aborts in_progress reservation so retry works cleanly.
        async def failing_check() -> None:
            raise ConflictError("Missing precondition", code="PRECONDITION_REQUIRED")

        with pytest.raises(ConflictError):
            await service.execute_with_idempotency(
                principal="user:1",
                operation="post_item",
                key="key-retry",
                payload={"x": 1},
                handler=slow_handler,
                version_check=failing_check,
            )

        async def ok_handler() -> tuple[int, dict[str, Any]]:
            return 200, {"ok": True}

        status_retry, body_retry, replay_retry = await service.execute_with_idempotency(
            principal="user:1",
            operation="post_item",
            key="key-retry",
            payload={"x": 1},
            handler=ok_handler,
        )
        assert (status_retry, body_retry, replay_retry) == (200, {"ok": True}, False)

        # Expiration allows re-claiming and purge_expired removes old rows.
        clock.current = clock.current + timedelta(hours=1)
        removed = await service.purge_expired()
        assert removed == 2
    finally:
        await manager.dispose()


async def test_inbox_uniqueness_and_constraints(tmp_path: Path) -> None:
    manager = await _create_manager(tmp_path, "inbox.db")
    try:
        async with manager.session_factory() as session:
            session.add(InboxEvent(consumer_name="consumer-a", event_id="evt-1", topic="t"))
            session.add(InboxEvent(consumer_name="consumer-b", event_id="evt-1", topic="t"))
            await session.commit()

        async with manager.session_factory() as session:
            session.add(InboxEvent(consumer_name="consumer-a", event_id="evt-1", topic="t"))
            with pytest.raises(IntegrityError):
                await session.commit()

        async with manager.session_factory() as session:
            session.add(
                OutboxEvent(
                    event_id="evt-neg-seq",
                    aggregate="job",
                    resource_id="j-1",
                    seq=-1,
                    topic="job.failed",
                    payload_json={},
                )
            )
            with pytest.raises(IntegrityError):
                await session.commit()

        async with manager.session_factory() as session:
            session.add(FeatureFlagRecord(key="bad", enabled=False, version=0))
            with pytest.raises(IntegrityError):
                await session.commit()
    finally:
        await manager.dispose()


async def test_feature_flag_store_sync_and_async_repo(tmp_path: Path) -> None:
    from sqlalchemy import create_engine

    db_url = _sqlite_url(tmp_path, "flags.db")
    sync_url = db_url.replace("sqlite+aiosqlite://", "sqlite://")
    manager = DatabaseManager(DatabaseConfig(url=db_url))
    async with manager.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    sync_engine = create_engine(sync_url)
    try:
        sync_factory = sessionmaker(bind=sync_engine, expire_on_commit=False)
        store = SQLAlchemyFeatureFlagStore(sync_factory)
        assert isinstance(store, FeatureFlagStore)

        svc = FeatureFlagService(store=store)
        created = svc.set_flag("payments.enabled", enabled=True, description="Enable billing")
        assert created.version == 1
        assert svc.is_enabled("payments.enabled") is True

        updated = svc.set_flag("payments.enabled", enabled=False, expected_version=1)
        assert updated.version == 2
        assert svc.list_flags()[0].key == "payments.enabled"

        with pytest.raises(FeatureFlagConflictError):
            svc.set_flag("payments.enabled", enabled=True, expected_version=1)

        repo = AsyncFeatureFlagRepository(manager.session_factory)
        loaded = await repo.get("payments.enabled")
        assert loaded is not None and loaded.version == 2
        bumped = await repo.set_flag("payments.enabled", enabled=True, expected_version=2)
        assert bumped.version == 3
        with pytest.raises(FeatureFlagConflictError):
            await repo.set_flag("payments.enabled", enabled=False, expected_version=2)
    finally:
        sync_engine.dispose()
        await manager.dispose()


async def test_keyset_pagination_ties_and_bounds(tmp_path: Path) -> None:
    class _Item(Base):
        __tablename__ = "page_items"
        id: Mapped[str] = mapped_column(String(32), primary_key=True)
        created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)

    engine = create_async_engine_from_config(
        DatabaseConfig(url=_sqlite_url(tmp_path, "pagination.db"))
    )
    session_factory = create_session_factory(engine)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: _Item.__table__.create(c, checkfirst=True))

        base_ts = datetime(2026, 12, 26, 10, 0, 0, tzinfo=UTC)
        rows_to_insert = [
            _Item(id="item-a", created_at=base_ts),
            _Item(id="item-b", created_at=base_ts),
            _Item(id="item-c", created_at=base_ts + timedelta(seconds=10)),
            _Item(id="item-d", created_at=base_ts + timedelta(seconds=10)),
            _Item(id="item-e", created_at=base_ts + timedelta(seconds=20)),
        ]
        async with session_factory() as session:
            session.add_all(rows_to_insert)
            await session.commit()

        seen_desc: list[str] = []
        cursor: str | None = None
        while True:
            stmt, limit = apply_keyset_pagination(
                select(_Item),
                created_at_col=_Item.created_at,
                id_col=_Item.id,
                cursor=cursor,
                limit=2,
                descending=True,
            )
            async with session_factory() as session:
                fetched = list((await session.scalars(stmt)).all())
            page, cursor, has_more = build_cursor_page(
                fetched,
                limit=limit,
                key_getter=lambda row: (row.created_at, row.id),
            )
            seen_desc.extend(row.id for row in page)
            if not has_more:
                assert cursor is None
                break

        assert seen_desc == ["item-e", "item-d", "item-c", "item-b", "item-a"]

        assert clamp_limit(None) == 20
        assert clamp_limit(999) == 100
        with pytest.raises(ValidationAppError) as bad_limit:
            clamp_limit(0)
        assert bad_limit.value.code == "INVALID_LIMIT"

        encoded = encode_cursor(base_ts, "item-a")
        decoded = decode_cursor(encoded)
        assert decoded.created_at == base_ts
        assert decoded.id == "item-a"

        with pytest.raises(ValidationAppError) as bad_cursor:
            decode_cursor("not-a-valid-cursor!!!")
        assert bad_cursor.value.code == "INVALID_CURSOR"
    finally:
        await engine.dispose()
        Base.metadata.remove(_Item.__table__)


async def test_database_health_check(tmp_path: Path) -> None:
    manager = await _create_manager(tmp_path, "health.db")
    probe = DatabaseHealthCheck(manager.engine)
    assert isinstance(probe, HealthCheckPort)

    ok_result = await probe.check()
    assert ok_result.name == "database"
    assert ok_result.ok is True
    assert ok_result.required is True

    await manager.dispose()
    bad_engine = create_async_engine_from_config(
        DatabaseConfig(url=f"sqlite+aiosqlite:///{(tmp_path / 'missing_dir' / 'x.db').as_posix()}")
    )
    try:
        bad_probe = DatabaseHealthCheck(bad_engine, timeout_sec=1.0)
        fail_result = await bad_probe.check()
        assert fail_result.ok is False
        assert fail_result.detail is not None
        assert fail_result.detail.startswith("database_unreachable:")
        assert "missing_dir" not in fail_result.detail
    finally:
        await bad_engine.dispose()
