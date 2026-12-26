"""Operations monitoring service implementing all 5 OpenAPI v4.0.0 ops operations."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from audit.service import AuditService
from database.flag_store import AsyncFeatureFlagRepository
from database.idempotency import IdempotencyService
from feature_flags.service import FeatureFlagConflictError
from monitoring.schemas import Flag, Job, JobPage, Metric, Ops
from platform_access.policy import Principal
from platform_core.clock import Clock, SystemClock
from platform_core.errors import AppError, ValidationAppError
from platform_core.ports import HealthCheckPort, JobsReadPort, OpsMetricsPort
from platform_db.pagination import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT, clamp_limit
from platform_observability.redaction import is_sensitive_key, redact_string

_FLAG_KEY_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
_MAX_METRICS_COUNT = 64


class EmptyJobsReadAdapter:
    """Default empty JobsReadPort until T-3.5 wiring (SC-07)."""

    async def list_jobs(
        self,
        *,
        status: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        del status, cursor
        _ = clamp_limit(limit, default=DEFAULT_PAGE_LIMIT, max_limit=MAX_PAGE_LIMIT)
        return {"items": [], "next_cursor": None}


class EmptyOpsMetricsAdapter:
    """Default low-cardinality OpsMetricsPort until T-3.5 wiring (SC-07)."""

    async def snapshot(self) -> Mapping[str, Any]:
        return {
            "platform_status": "healthy",
            "backup_age_seconds": 0,
            "queue_lag_seconds": 0,
            "active_incidents": 0,
        }


def _validate_idempotency_key(key: str | None) -> str:
    if key is None:
        raise ValidationAppError(
            "Idempotency-Key header is required.",
            code="INVALID_IDEMPOTENCY_KEY",
        )
    cleaned = key.strip()
    if not cleaned or len(cleaned) > 256:
        raise ValidationAppError(
            "Idempotency-Key header must be between 1 and 256 characters.",
            code="INVALID_IDEMPOTENCY_KEY",
        )
    return cleaned


def _safe_non_negative_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int) and value >= 0:
        return value
    return default


class MonitoringService:
    """Implements all 5 OpenAPI v4.0.0 ops operations."""

    def __init__(
        self,
        *,
        flag_repo: AsyncFeatureFlagRepository,
        idempotency: IdempotencyService,
        audit_service: AuditService | None = None,
        health_checks: Sequence[HealthCheckPort] = (),
        jobs_port: JobsReadPort | None = None,
        ops_metrics_port: OpsMetricsPort | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._flags = flag_repo
        self._idempotency = idempotency
        self._audit = audit_service
        self._health_checks: tuple[HealthCheckPort, ...] = tuple(health_checks)
        self._jobs_port: JobsReadPort = jobs_port or EmptyJobsReadAdapter()
        self._metrics_port: OpsMetricsPort = ops_metrics_port or EmptyOpsMetricsAdapter()
        self._clock: Clock = clock or SystemClock()

    async def get_ops_health(self) -> Ops:
        required_failed = False
        optional_failed = False
        incidents = 0

        for probe in self._health_checks:
            try:
                result = await probe.check()
                ok = bool(result.ok)
                is_required = bool(result.required or probe.required)
            except Exception:
                ok = False
                is_required = bool(probe.required)
            if not ok:
                incidents += 1
                if is_required:
                    required_failed = True
                else:
                    optional_failed = True

        if required_failed:
            health_status = "unhealthy"
        elif optional_failed:
            health_status = "degraded"
        else:
            health_status = "healthy"

        try:
            snap = await self._metrics_port.snapshot()
        except Exception:
            snap = {}

        backup_age = _safe_non_negative_int(snap.get("backup_age_seconds"), 0)
        queue_lag = _safe_non_negative_int(snap.get("queue_lag_seconds"), 0)
        return Ops(
            health=health_status,
            backup_age_seconds=backup_age,
            queue_lag_seconds=queue_lag,
            incidents=incidents,
        )

    async def get_ops_metrics(self) -> list[Metric]:
        now = self._clock.now()
        try:
            snap = await self._metrics_port.snapshot()
        except Exception:
            return []

        metrics: list[Metric] = []
        for raw_key in sorted(snap.keys()):
            if len(metrics) >= _MAX_METRICS_COUNT:
                break
            key = str(raw_key).strip()
            if not key or is_sensitive_key(key):
                continue
            raw_val = snap[raw_key]
            if isinstance(raw_val, (bool, int, float)):
                value_str = str(raw_val)
            elif isinstance(raw_val, str):
                value_str = redact_string(raw_val)[:128]
            else:
                continue
            metrics.append(Metric(key=key[:128], value=value_str, as_of=now))
        return metrics

    async def list_jobs(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> JobPage:
        # D-04: OpenAPI allows limit up to 999; clamp defensively to MAX_PAGE_LIMIT (100).
        effective_limit = clamp_limit(
            limit,
            default=DEFAULT_PAGE_LIMIT,
            max_limit=MAX_PAGE_LIMIT,
        )
        raw_page = await self._jobs_port.list_jobs(
            status=None,
            limit=effective_limit,
            cursor=cursor,
        )
        raw_items = raw_page.get("items", []) if isinstance(raw_page, dict) else []
        items: list[Job] = []
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            items.append(
                Job(
                    id=str(entry["id"]),
                    state=str(entry["state"]),
                    attempts=int(entry["attempts"]),
                )
            )
            if len(items) >= effective_limit:
                break
        next_cursor = raw_page.get("next_cursor") if isinstance(raw_page, dict) else None
        return JobPage(
            items=items,
            next_cursor=str(next_cursor) if next_cursor else None,
        )

    async def list_flags(self) -> list[Flag]:
        flags = await self._flags.list_all()
        return [Flag(key=f.key, enabled=bool(f.enabled), version=int(f.version)) for f in flags]

    async def update_flag(
        self,
        principal: Principal,
        *,
        key: str,
        enabled: bool,
        version: int,
        idempotency_key: str | None,
    ) -> Flag:
        idem_key = _validate_idempotency_key(idempotency_key)
        normalized_key = key.strip()
        if not _FLAG_KEY_RE.fullmatch(normalized_key):
            raise ValidationAppError(
                "Invalid feature flag key format.",
                code="INVALID_FLAG_KEY",
            )
        if version < 0:
            raise ValidationAppError(
                "Flag version must be >= 0.",
                code="VALIDATION_ERROR",
            )

        async def _execute() -> tuple[int, dict[str, Any]]:
            # D-13: preserve V4 body.version optimistic concurrency check (412 on stale).
            try:
                updated = await self._flags.set_flag(
                    normalized_key,
                    enabled=enabled,
                    expected_version=version,
                )
            except FeatureFlagConflictError as exc:
                raise AppError(
                    str(exc),
                    status_code=412,
                    code="PRECONDITION_FAILED",
                ) from exc

            if self._audit is not None:
                await self._audit.record(
                    actor_id=principal.user_id,
                    actor_type="admin",
                    action="ops.flag_updated",
                    resource_type="feature_flag",
                    resource_id=updated.key,
                    outcome="success",
                    metadata={
                        "enabled": str(updated.enabled).lower(),
                        "old_version": str(version),
                        "new_version": str(updated.version),
                    },
                    created_at=self._clock.now(),
                )
            flag_model = Flag(
                key=updated.key,
                enabled=bool(updated.enabled),
                version=int(updated.version),
            )
            return 200, flag_model.model_dump(mode="json")

        _status, payload, _replay = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="put_admin_flags_key",
            key=idem_key,
            payload={"key": normalized_key, "enabled": enabled, "version": version},
            handler=_execute,
        )
        return Flag.model_validate(payload)
