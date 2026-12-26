"""SQLAlchemy implementations of the FeatureFlagStore protocol plus async repository."""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session, sessionmaker

from database.models import FeatureFlagRecord
from feature_flags.service import FeatureFlag, FeatureFlagConflictError, FeatureFlagStore
from platform_core.clock import Clock, SystemClock, ensure_utc


def _to_domain(record: FeatureFlagRecord) -> FeatureFlag:
    return FeatureFlag(
        key=record.key,
        enabled=bool(record.enabled),
        version=int(record.version),
        updated_at=ensure_utc(record.updated_at),
        description=record.description,
    )


class SQLAlchemyFeatureFlagStore(FeatureFlagStore):
    """Synchronous SQLAlchemy store implementing ``feature_flags.service.FeatureFlagStore``."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def get(self, key: str) -> FeatureFlag | None:
        with self._session_factory() as session:
            record = session.get(FeatureFlagRecord, key)
            return _to_domain(record) if record is not None else None

    def list_all(self) -> list[FeatureFlag]:
        with self._session_factory() as session:
            rows = session.scalars(
                select(FeatureFlagRecord).order_by(FeatureFlagRecord.key.asc())
            ).all()
            return [_to_domain(row) for row in rows]

    def save(self, flag: FeatureFlag) -> None:
        updated_at = ensure_utc(flag.updated_at)
        with self._session_factory() as session:
            existing = session.get(FeatureFlagRecord, flag.key)
            if existing is None:
                session.add(
                    FeatureFlagRecord(
                        key=flag.key,
                        enabled=flag.enabled,
                        version=flag.version,
                        description=flag.description,
                        updated_at=updated_at,
                    )
                )
            else:
                existing.enabled = flag.enabled
                existing.version = flag.version
                existing.description = flag.description
                existing.updated_at = updated_at
            session.commit()


class AsyncFeatureFlagRepository:
    """Async repository over ``feature_flags`` with atomic optimistic version locking."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._clock: Clock = clock or SystemClock()

    async def get(self, key: str) -> FeatureFlag | None:
        async with self._session_factory() as session:
            record = await session.get(FeatureFlagRecord, key.strip())
            return _to_domain(record) if record is not None else None

    async def list_all(self) -> list[FeatureFlag]:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(FeatureFlagRecord).order_by(FeatureFlagRecord.key.asc())
                )
            ).all()
            return [_to_domain(row) for row in rows]

    async def set_flag(
        self,
        key: str,
        *,
        enabled: bool,
        expected_version: int | None = None,
        description: str | None = None,
    ) -> FeatureFlag:
        normalized_key = key.strip()
        if not normalized_key:
            raise ValueError("Feature flag key cannot be empty.")
        now = ensure_utc(self._clock.now())

        async with self._session_factory() as session:
            existing = await session.get(FeatureFlagRecord, normalized_key)
            if existing is None:
                if expected_version is not None and expected_version != 0:
                    raise FeatureFlagConflictError(
                        f"Feature flag '{normalized_key}' does not exist at version "
                        f"{expected_version}."
                    )
                record = FeatureFlagRecord(
                    key=normalized_key,
                    enabled=enabled,
                    version=1,
                    description=description or "",
                    updated_at=now,
                )
                session.add(record)
                await session.commit()
                return _to_domain(record)

            if expected_version is None:
                raise FeatureFlagConflictError(
                    f"Stale version for feature flag '{normalized_key}': "
                    f"expected {existing.version}, got None."
                )

            next_description = existing.description if description is None else description
            result = await session.execute(
                update(FeatureFlagRecord)
                .where(
                    FeatureFlagRecord.key == normalized_key,
                    FeatureFlagRecord.version == expected_version,
                )
                .values(
                    enabled=enabled,
                    version=expected_version + 1,
                    description=next_description,
                    updated_at=now,
                )
            )
            if (getattr(result, "rowcount", 0) or 0) != 1:
                await session.rollback()
                raise FeatureFlagConflictError(
                    f"Stale version for feature flag '{normalized_key}': got {expected_version}."
                )
            await session.commit()
            return FeatureFlag(
                key=normalized_key,
                enabled=enabled,
                version=expected_version + 1,
                updated_at=now,
                description=next_description,
            )
