"""Optional AI gateway service: routing, atomic SQL budget reserve, cancel race, outbox."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from typing import Any

from sqlalchemy import case, func, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ai.models import AI_TASKS, AIBudgetRecord, AIRunRecord
from ai.providers import (
    DEFAULT_AI_PROVIDER_ALLOWLIST,
    AIProviderAdapter,
    AIProviderRequest,
    AIProviderRouter,
    AIProviderTimeoutError,
    AIProviderUnavailableError,
    contains_persian_text,
    quantize_usd,
)
from ai.schemas import Proposal, Run, Usage
from approvals.models import AIProposalRecord
from approvals.service import ApprovalService, ProposalDecision
from audit.service import AuditService
from database.idempotency import IdempotencyService
from events.outbox import OutboxPublisher
from platform_access.policy import Principal
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_core.errors import (
    AppError,
    ForbiddenError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationAppError,
)

logger = logging.getLogger("ai.service")

_MICRO_SCALE = Decimal("1000000")
_MICRO_INT = 1_000_000


def _is_postgres(session: AsyncSession) -> bool:
    bind = session.get_bind()
    return bind is not None and bind.dialect.name.lower() == "postgresql"


def _dialect_name(session: AsyncSession) -> str:
    bind = session.get_bind()
    return bind.dialect.name.lower() if bind is not None else "sqlite"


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


def _to_micro_usd(amount: Decimal) -> int:
    q = quantize_usd(amount)
    return int((q * _MICRO_SCALE).to_integral_value(rounding=ROUND_CEILING))


def estimate_input_tokens(message: str, resource_ids: Sequence[str]) -> int:
    """Deterministic lightweight input token estimator (zero external tokenizer deps)."""
    return max(1, (len(message) + 3) // 4 + len(resource_ids) * 16)


def current_budget_period(now: datetime) -> str:
    """Return canonical UTC day period string YYYY-MM-DD."""
    ts = ensure_utc(now)
    return f"{ts.year:04d}-{ts.month:02d}-{ts.day:02d}"


def _run_to_dict(row: AIRunRecord) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": row.id,
        "state": row.state,
        "evidence": list(row.evidence_json or []),
        "tokens": int(row.actual_tokens if row.actual_tokens > 0 else row.reserved_tokens),
    }
    if row.answer is not None:
        out["answer"] = row.answer
    return out


def _run_to_schema(row: AIRunRecord) -> Run:
    return Run.model_validate(_run_to_dict(row))


@dataclass(frozen=True, slots=True)
class AIConfig:
    """Runtime AI gateway guardrails (safe defaults: disabled, zero budget, no content logs)."""

    enabled: bool = False
    external_data: bool = False
    log_content: bool = False
    provider_allowlist: tuple[str, ...] = DEFAULT_AI_PROVIDER_ALLOWLIST
    max_steps: int = 4
    tool_limit: int = 6
    timeout_sec: float = 45.0
    max_input_tokens: int = 8192
    max_output_tokens: int = 1024
    default_daily_token_limit: int = 0
    default_monthly_cost_limit_usd: Decimal = Decimal("0.000000")
    admin_scope_id: str = "global"


class AIBudgetExceededError(AppError):
    """Raised when atomic conditional SQL budget reserve rejects a run (429)."""

    status_code = 429
    code = "AI_BUDGET_EXCEEDED"


class AIService:
    """Coordinates optional AI runs, atomic SQL budget accounting, cancel race, and HITL."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        config: AIConfig | None = None,
        providers: Sequence[AIProviderAdapter] = (),
        approvals: ApprovalService | None = None,
        idempotency: IdempotencyService | None = None,
        outbox: OutboxPublisher | None = None,
        audit: AuditService | None = None,
        clock: Clock | None = None,
        auto_execute: bool = False,
    ) -> None:
        self._session_factory = session_factory
        self._config = config or AIConfig()
        if self._config.max_steps < 1 or self._config.tool_limit < 0:
            raise ValueError("Invalid AI step/tool limits.")
        if self._config.timeout_sec <= 0:
            raise ValueError("timeout_sec must be > 0.")
        if self._config.max_input_tokens < 1 or self._config.max_output_tokens < 1:
            raise ValueError("Token limits must be >= 1.")

        self._clock: Clock = clock or SystemClock()
        self._idempotency = idempotency or IdempotencyService(session_factory, clock=self._clock)
        self._outbox = outbox or OutboxPublisher(clock=self._clock)
        self._audit = audit
        self._approvals = approvals or ApprovalService(
            session_factory,
            idempotency=self._idempotency,
            audit=self._audit,
            clock=self._clock,
        )
        self._router = AIProviderRouter(
            providers=providers,
            allowlist=self._config.provider_allowlist,
            external_data_allowed=self._config.external_data,
        )
        self._auto_execute = auto_execute
        self._run_locks: dict[str, asyncio.Lock] = {}
        self._pending_requests: dict[str, AIProviderRequest] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    @property
    def approvals(self) -> ApprovalService:
        return self._approvals

    @property
    def config(self) -> AIConfig:
        return self._config

    @asynccontextmanager
    async def _run_lock(self, run_id: str) -> Any:
        lock = self._run_locks.get(run_id)
        if lock is None:
            lock = asyncio.Lock()
            self._run_locks[run_id] = lock
        async with lock:
            yield

    async def drain(self) -> None:
        """Await any background run tasks scheduled when auto_execute=True."""
        while self._tasks:
            batch = list(self._tasks)
            await asyncio.gather(*batch, return_exceptions=True)

    async def _emit_run_changed(self, session: AsyncSession, row: AIRunRecord) -> None:
        """Emit lightweight ai.run.changed outbox event (id, version, state ONLY)."""
        await self._outbox.publish(
            session,
            topic="ai.run.changed",
            aggregate="ai_run",
            resource_id=row.id,
            version=row.version,
            data={
                "id": row.id,
                "version": row.version,
                "state": row.state,
            },
            occurred_at=self._clock.now(),
        )

    async def _ensure_budget_row(
        self,
        session: AsyncSession,
        *,
        scope_type: str,
        scope_id: str,
        period: str,
        now: datetime,
    ) -> None:
        table = AIBudgetRecord.__table__
        insert_fn: Any = (
            postgresql.insert if _dialect_name(session) == "postgresql" else sqlite.insert
        )
        stmt = (
            insert_fn(table)
            .values(
                scope_type=scope_type,
                scope_id=scope_id,
                period=period,
                daily_token_limit=self._config.default_daily_token_limit,
                monthly_cost_limit_usd=quantize_usd(self._config.default_monthly_cost_limit_usd),
                used_tokens=0,
                reserved_tokens=0,
                used_cost_usd=Decimal("0.000000"),
                reserved_cost_usd=Decimal("0.000000"),
                updated_at=ensure_utc(now),
            )
            .on_conflict_do_nothing(index_elements=["scope_type", "scope_id", "period"])
        )
        await session.execute(stmt)

    async def set_budget(
        self,
        *,
        scope_type: str,
        scope_id: str,
        period: str | None = None,
        daily_token_limit: int,
        monthly_cost_limit_usd: Decimal,
    ) -> None:
        """Upsert a budget limit row (used by admin provisioning and tests)."""
        if daily_token_limit < 0:
            raise ValueError("daily_token_limit must be >= 0.")
        cost_limit = quantize_usd(monthly_cost_limit_usd)
        if cost_limit < Decimal("0"):
            raise ValueError("monthly_cost_limit_usd must be >= 0.")
        now = ensure_utc(self._clock.now())
        target_period = period or current_budget_period(now)
        async with self._session_factory() as session:
            table = AIBudgetRecord.__table__
            insert_fn: Any = (
                postgresql.insert if _dialect_name(session) == "postgresql" else sqlite.insert
            )
            stmt = (
                insert_fn(table)
                .values(
                    scope_type=scope_type,
                    scope_id=scope_id,
                    period=target_period,
                    daily_token_limit=daily_token_limit,
                    monthly_cost_limit_usd=cost_limit,
                    used_tokens=0,
                    reserved_tokens=0,
                    used_cost_usd=Decimal("0.000000"),
                    reserved_cost_usd=Decimal("0.000000"),
                    updated_at=now,
                )
                .on_conflict_do_update(
                    index_elements=["scope_type", "scope_id", "period"],
                    set_={
                        "daily_token_limit": daily_token_limit,
                        "monthly_cost_limit_usd": cost_limit,
                        "updated_at": now,
                    },
                )
            )
            await session.execute(stmt)
            await session.commit()

    async def _atomic_reserve_budget(
        self,
        session: AsyncSession,
        *,
        scope_type: str,
        scope_id: str,
        period: str,
        est_tokens: int,
        est_cost_usd: Decimal,
        now: datetime,
    ) -> bool:
        """Single-statement conditional SQL budget reserve (SC-12)."""
        cost_q = quantize_usd(est_cost_usd)
        is_paid = cost_q > Decimal("0")
        if _is_postgres(session):
            conditions = [
                AIBudgetRecord.scope_type == scope_type,
                AIBudgetRecord.scope_id == scope_id,
                AIBudgetRecord.period == period,
                AIBudgetRecord.daily_token_limit > 0,
                (
                    AIBudgetRecord.used_tokens
                    + AIBudgetRecord.reserved_tokens
                    + est_tokens
                    <= AIBudgetRecord.daily_token_limit
                ),
                (
                    AIBudgetRecord.used_cost_usd
                    + AIBudgetRecord.reserved_cost_usd
                    + cost_q
                    <= AIBudgetRecord.monthly_cost_limit_usd
                ),
            ]
            if is_paid:
                conditions.append(AIBudgetRecord.monthly_cost_limit_usd > Decimal("0"))
            stmt = (
                update(AIBudgetRecord)
                .where(*conditions)
                .values(
                    reserved_tokens=AIBudgetRecord.reserved_tokens + est_tokens,
                    reserved_cost_usd=AIBudgetRecord.reserved_cost_usd + cost_q,
                    updated_at=ensure_utc(now),
                )
            )
        else:
            # SQLite stores NUMERIC via float affinity; perform exact integer micro-USD checks.
            est_micro = _to_micro_usd(cost_q)
            used_micro = func.round(AIBudgetRecord.used_cost_usd * _MICRO_INT)
            res_micro = func.round(AIBudgetRecord.reserved_cost_usd * _MICRO_INT)
            limit_micro = func.round(AIBudgetRecord.monthly_cost_limit_usd * _MICRO_INT)
            conditions = [
                AIBudgetRecord.scope_type == scope_type,
                AIBudgetRecord.scope_id == scope_id,
                AIBudgetRecord.period == period,
                AIBudgetRecord.daily_token_limit > 0,
                (
                    AIBudgetRecord.used_tokens
                    + AIBudgetRecord.reserved_tokens
                    + est_tokens
                    <= AIBudgetRecord.daily_token_limit
                ),
                (used_micro + res_micro + est_micro <= limit_micro),
            ]
            if is_paid:
                conditions.append(limit_micro > 0)
            stmt = (
                update(AIBudgetRecord)
                .where(*conditions)
                .values(
                    reserved_tokens=AIBudgetRecord.reserved_tokens + est_tokens,
                    reserved_cost_usd=(res_micro + est_micro) / float(_MICRO_INT),
                    updated_at=ensure_utc(now),
                )
            )
        result = await session.execute(stmt)
        return int(getattr(result, "rowcount", 0) or 0) == 1

    async def _release_budget(
        self,
        session: AsyncSession,
        *,
        scope_type: str,
        scope_id: str,
        period: str,
        release_tokens: int,
        release_cost_usd: Decimal,
        add_used_tokens: int = 0,
        add_used_cost_usd: Decimal = Decimal("0.000000"),
        now: datetime,
    ) -> None:
        """Atomically release reserved budget and optionally commit actual usage."""
        rel_cost = quantize_usd(release_cost_usd)
        used_cost = quantize_usd(add_used_cost_usd)
        if _is_postgres(session):
            stmt = (
                update(AIBudgetRecord)
                .where(
                    AIBudgetRecord.scope_type == scope_type,
                    AIBudgetRecord.scope_id == scope_id,
                    AIBudgetRecord.period == period,
                )
                .values(
                    reserved_tokens=case(
                        (
                            AIBudgetRecord.reserved_tokens >= release_tokens,
                            AIBudgetRecord.reserved_tokens - release_tokens,
                        ),
                        else_=0,
                    ),
                    reserved_cost_usd=case(
                        (
                            AIBudgetRecord.reserved_cost_usd >= rel_cost,
                            AIBudgetRecord.reserved_cost_usd - rel_cost,
                        ),
                        else_=Decimal("0.000000"),
                    ),
                    used_tokens=AIBudgetRecord.used_tokens + add_used_tokens,
                    used_cost_usd=AIBudgetRecord.used_cost_usd + used_cost,
                    updated_at=ensure_utc(now),
                )
            )
        else:
            rel_micro = _to_micro_usd(rel_cost)
            used_add_micro = _to_micro_usd(used_cost)
            res_micro = func.round(AIBudgetRecord.reserved_cost_usd * _MICRO_INT)
            used_micro = func.round(AIBudgetRecord.used_cost_usd * _MICRO_INT)
            stmt = (
                update(AIBudgetRecord)
                .where(
                    AIBudgetRecord.scope_type == scope_type,
                    AIBudgetRecord.scope_id == scope_id,
                    AIBudgetRecord.period == period,
                )
                .values(
                    reserved_tokens=case(
                        (
                            AIBudgetRecord.reserved_tokens >= release_tokens,
                            AIBudgetRecord.reserved_tokens - release_tokens,
                        ),
                        else_=0,
                    ),
                    reserved_cost_usd=case(
                        (res_micro >= rel_micro, (res_micro - rel_micro) / float(_MICRO_INT)),
                        else_=0.0,
                    ),
                    used_tokens=AIBudgetRecord.used_tokens + add_used_tokens,
                    used_cost_usd=(used_micro + used_add_micro) / float(_MICRO_INT),
                    updated_at=ensure_utc(now),
                )
            )
        await session.execute(stmt)

    def _scope_for_run(self, *, owner_id: str, is_admin: bool) -> tuple[str, str]:
        if is_admin:
            return "admin", self._config.admin_scope_id
        return "user", owner_id

    async def create_run(
        self,
        principal: Principal,
        *,
        task: str,
        message: str,
        resource_ids: Sequence[str],
        idempotency_key: str,
        is_admin: bool = False,
        is_private_data: bool = True,
        requires_tools: bool = False,
    ) -> Run:
        """Validate, route, atomically reserve budget, and enqueue an AI run (202)."""
        validated_key = _validate_idempotency_key(idempotency_key)
        operation = "post_admin_ai_runs" if is_admin else "post_ai_runs"
        payload = {
            "task": task,
            "message": message,
            "resource_ids": list(resource_ids),
        }

        async def _execute() -> tuple[int, dict[str, Any]]:
            if not self._config.enabled:
                raise ServiceUnavailableError(
                    "AI gateway is disabled.",
                    code="AI_UNAVAILABLE",
                )
            if task not in AI_TASKS:
                raise ValidationAppError(
                    f"Unsupported AI task '{task}'.",
                    code="VALIDATION_ERROR",
                )
            if not message or not message.strip():
                raise ValidationAppError("message must not be blank.", code="VALIDATION_ERROR")

            res_ids = tuple(resource_ids)
            est_input = estimate_input_tokens(message, res_ids)
            if est_input > self._config.max_input_tokens:
                raise ValidationAppError(
                    "Prompt exceeds AI_MAX_INPUT token limit.",
                    code="AI_INPUT_TOO_LARGE",
                )

            provider_req = AIProviderRequest(
                task=task,
                message=message,
                resource_ids=res_ids,
                max_input_tokens=self._config.max_input_tokens,
                max_output_tokens=self._config.max_output_tokens,
                max_steps=self._config.max_steps,
                tool_limit=self._config.tool_limit,
                timeout_sec=self._config.timeout_sec,
                requires_tools=requires_tools,
                requires_persian=contains_persian_text(message),
                is_private_data=is_private_data,
            )
            routing = self._router.select_candidates(provider_req)
            if routing.blocked_by_privacy:
                raise ForbiddenError(
                    "External AI providers are blocked for private data (AI_EXTERNAL_DATA=false).",
                    code="AI_EXTERNAL_DATA_FORBIDDEN",
                )
            if not routing.candidates:
                raise ServiceUnavailableError(
                    "All AI providers are currently unavailable.",
                    code="AI_UNAVAILABLE",
                )

            primary = routing.candidates[0]
            est_tokens = est_input + self._config.max_output_tokens
            est_cost_usd = primary.capabilities.estimate_cost_usd(
                input_tokens=est_input,
                output_tokens=self._config.max_output_tokens,
            )
            scope_type, scope_id = self._scope_for_run(
                owner_id=principal.user_id,
                is_admin=is_admin,
            )
            now = ensure_utc(self._clock.now())
            period = current_budget_period(now)
            run_id = uuid.uuid4().hex

            async with self._session_factory() as session:
                await self._ensure_budget_row(
                    session,
                    scope_type=scope_type,
                    scope_id=scope_id,
                    period=period,
                    now=now,
                )
                reserved = await self._atomic_reserve_budget(
                    session,
                    scope_type=scope_type,
                    scope_id=scope_id,
                    period=period,
                    est_tokens=est_tokens,
                    est_cost_usd=est_cost_usd,
                    now=now,
                )
                if not reserved:
                    await session.rollback()
                    raise AIBudgetExceededError(
                        "AI token or cost budget limit exceeded or set to zero."
                    )

                run = AIRunRecord(
                    id=run_id,
                    owner_id=principal.user_id,
                    is_admin=is_admin,
                    task=task,
                    state="queued",
                    provider=primary.provider_id,
                    model=primary.model_name,
                    reserved_tokens=est_tokens,
                    actual_tokens=0,
                    reserved_cost_usd=est_cost_usd,
                    actual_cost_usd=Decimal("0.000000"),
                    answer=None,
                    evidence_json=[],
                    error_code=None,
                    reservation_uncertain=False,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(run)
                await session.flush()
                await self._emit_run_changed(session, run)
                await session.commit()

            # Keep request in memory solely for optional worker dispatch; never log content.
            self._pending_requests[run_id] = provider_req
            logger.info(
                "ai_run_queued",
                extra={
                    "run_id": run_id,
                    "task": task,
                    "is_admin": is_admin,
                    "provider": primary.provider_id,
                    "reserved_tokens": est_tokens,
                },
            )
            if self._auto_execute:
                bg_task = asyncio.create_task(self.execute_run(run_id, provider_req))
                self._tasks.add(bg_task)
                bg_task.add_done_callback(self._tasks.discard)

            return 202, _run_to_dict(run)

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation=operation,
            key=validated_key,
            payload=payload,
            handler=_execute,
        )
        assert isinstance(body, dict)
        return Run.model_validate(body)

    async def execute_run(
        self,
        run_id: str,
        provider_request: AIProviderRequest | None = None,
    ) -> Run | None:
        """Execute a queued AI run safely outside DB locks, racing cleanly against cancel."""
        req = provider_request or self._pending_requests.get(run_id)
        if req is None:
            raise NotFoundError("Pending AI provider request not found.", code="NOT_FOUND")

        async with self._run_lock(run_id), self._session_factory() as session:
            stmt = select(AIRunRecord).where(AIRunRecord.id == run_id)
            if _is_postgres(session):
                stmt = stmt.with_for_update()
            row = await session.scalar(stmt)
            if row is None:
                return None
            if row.state != "queued":
                return _run_to_schema(row)

            now = ensure_utc(self._clock.now())
            row.state = "running"
            row.version += 1
            row.updated_at = now
            scope_type, scope_id = self._scope_for_run(
                owner_id=row.owner_id,
                is_admin=row.is_admin,
            )
            period = current_budget_period(row.created_at)
            await self._emit_run_changed(session, row)
            await session.commit()

        routing = self._router.select_candidates(req)
        try:
            if not routing.candidates:
                raise AIProviderUnavailableError("No eligible AI providers available.")
            response = await self._router.generate_with_fallback(req, routing.candidates)
        except AIProviderTimeoutError:
            async with self._run_lock(run_id), self._session_factory() as session:
                stmt = select(AIRunRecord).where(AIRunRecord.id == run_id)
                if _is_postgres(session):
                    stmt = stmt.with_for_update()
                row = await session.scalar(stmt)
                if row is None:
                    return None
                now = ensure_utc(self._clock.now())
                # SC-12: retain uncertain budget reservation until reconciled!
                row.reservation_uncertain = True
                row.error_code = "TIMEOUT_UNCERTAIN"
                row.updated_at = now
                if row.state != "cancelled":
                    row.state = "failed"
                    row.version += 1
                    await self._emit_run_changed(session, row)
                await session.commit()
                self._pending_requests.pop(run_id, None)
                logger.warning(
                    "ai_run_timeout_reservation_retained",
                    extra={
                        "run_id": run_id,
                        "state": row.state,
                        "reserved_tokens": int(row.reserved_tokens),
                    },
                )
                return _run_to_schema(row)
        except AIProviderUnavailableError as exc:
            async with self._run_lock(run_id), self._session_factory() as session:
                stmt = select(AIRunRecord).where(AIRunRecord.id == run_id)
                if _is_postgres(session):
                    stmt = stmt.with_for_update()
                row = await session.scalar(stmt)
                if row is None:
                    return None
                now = ensure_utc(self._clock.now())
                row.error_code = "AI_UNAVAILABLE"
                row.updated_at = now
                if row.state != "cancelled":
                    row.state = "failed"
                    row.version += 1
                    await self._emit_run_changed(session, row)
                if exc.tool_side_effect_occurred:
                    row.reservation_uncertain = True
                else:
                    rel_tok = int(row.reserved_tokens)
                    rel_cost = quantize_usd(Decimal(str(row.reserved_cost_usd)))
                    row.reserved_tokens = 0
                    row.reserved_cost_usd = Decimal("0.000000")
                    await self._release_budget(
                        session,
                        scope_type=scope_type,
                        scope_id=scope_id,
                        period=period,
                        release_tokens=rel_tok,
                        release_cost_usd=rel_cost,
                        now=now,
                    )
                await session.commit()
                self._pending_requests.pop(run_id, None)
                return _run_to_schema(row)

        # Enforce step & tool guardrails before accepting result.
        limit_exceeded = (
            response.steps_used > self._config.max_steps
            or response.tool_calls_used > self._config.tool_limit
        )
        actual_tokens = max(0, response.input_tokens) + max(0, response.output_tokens)
        actual_cost_usd = quantize_usd(response.cost_usd)

        async with self._run_lock(run_id), self._session_factory() as session:
            stmt = select(AIRunRecord).where(AIRunRecord.id == run_id)
            if _is_postgres(session):
                stmt = stmt.with_for_update()
            row = await session.scalar(stmt)
            if row is None:
                return None
            now = ensure_utc(self._clock.now())
            rel_tok = int(row.reserved_tokens)
            rel_cost = quantize_usd(Decimal(str(row.reserved_cost_usd)))
            row.reserved_tokens = 0
            row.reserved_cost_usd = Decimal("0.000000")
            row.actual_tokens = actual_tokens
            row.actual_cost_usd = actual_cost_usd
            row.provider = response.provider
            row.model = response.model
            row.updated_at = now

            # Settle real billed tokens/cost even if cancel won the race mid-flight.
            await self._release_budget(
                session,
                scope_type=scope_type,
                scope_id=scope_id,
                period=period,
                release_tokens=rel_tok,
                release_cost_usd=rel_cost,
                add_used_tokens=actual_tokens,
                add_used_cost_usd=actual_cost_usd,
                now=now,
            )

            if row.state == "cancelled":
                await session.commit()
                self._pending_requests.pop(run_id, None)
                return _run_to_schema(row)

            if limit_exceeded:
                row.state = "failed"
                row.error_code = "AI_LIMIT_EXCEEDED"
                row.version += 1
                await self._emit_run_changed(session, row)
                await session.commit()
                self._pending_requests.pop(run_id, None)
                return _run_to_schema(row)

            if response.proposal is not None:
                try:
                    await self._approvals.create_proposal(
                        run_id=row.id,
                        action=response.proposal.action,
                        target=response.proposal.target,
                        payload=response.proposal.payload,
                        requested_by=row.owner_id,
                        session=session,
                    )
                except AppError as exc:
                    row.state = "failed"
                    row.error_code = exc.code
                    row.answer = None
                    row.version += 1
                    await self._emit_run_changed(session, row)
                    await session.commit()
                    self._pending_requests.pop(run_id, None)
                    return _run_to_schema(row)

                row.state = "waiting_approval"
                row.answer = response.answer
                row.evidence_json = list(response.evidence)
                row.version += 1
                await self._emit_run_changed(session, row)
            else:
                row.state = "done"
                row.answer = response.answer
                row.evidence_json = list(response.evidence)
                row.version += 1
                await self._emit_run_changed(session, row)

            await session.commit()
            self._pending_requests.pop(run_id, None)
            logger.info(
                "ai_run_finished",
                extra={
                    "run_id": row.id,
                    "provider": row.provider,
                    "state": row.state,
                    "tokens": actual_tokens,
                },
            )
            return _run_to_schema(row)

    async def reconcile_uncertain_run(
        self,
        run_id: str,
        *,
        actual_tokens: int,
        actual_cost_usd: Decimal,
    ) -> Run:
        """Settle a timed-out uncertain budget reservation after upstream reconciliation."""
        if actual_tokens < 0:
            raise ValueError("actual_tokens must be >= 0.")
        cost_q = quantize_usd(actual_cost_usd)
        if cost_q < Decimal("0"):
            raise ValueError("actual_cost_usd must be >= 0.")
        async with self._run_lock(run_id), self._session_factory() as session:
            stmt = select(AIRunRecord).where(AIRunRecord.id == run_id)
            if _is_postgres(session):
                stmt = stmt.with_for_update()
            row = await session.scalar(stmt)
            if row is None:
                raise NotFoundError("AI run not found.", code="NOT_FOUND")
            if not row.reservation_uncertain:
                return _run_to_schema(row)
            now = ensure_utc(self._clock.now())
            scope_type, scope_id = self._scope_for_run(
                owner_id=row.owner_id,
                is_admin=row.is_admin,
            )
            period = current_budget_period(row.created_at)
            rel_tok = int(row.reserved_tokens)
            rel_cost = quantize_usd(Decimal(str(row.reserved_cost_usd)))
            row.reserved_tokens = 0
            row.reserved_cost_usd = Decimal("0.000000")
            row.actual_tokens = actual_tokens
            row.actual_cost_usd = cost_q
            row.reservation_uncertain = False
            row.updated_at = now
            await self._release_budget(
                session,
                scope_type=scope_type,
                scope_id=scope_id,
                period=period,
                release_tokens=rel_tok,
                release_cost_usd=rel_cost,
                add_used_tokens=actual_tokens,
                add_used_cost_usd=cost_q,
                now=now,
            )
            await session.commit()
            return _run_to_schema(row)

    async def get_run(
        self,
        principal: Principal,
        *,
        run_id: str,
        is_admin: bool = False,
    ) -> Run:
        """Fetch an AI run enforcing strict owner-only isolation on user endpoints."""
        async with self._session_factory() as session:
            row = await session.get(AIRunRecord, run_id)
            if row is None:
                raise NotFoundError("AI run not found.", code="NOT_FOUND")
            if not is_admin and (row.is_admin or row.owner_id != principal.user_id):
                raise ForbiddenError("You do not have permission to view this AI run.")
            return _run_to_schema(row)

    async def cancel_run(
        self,
        principal: Principal,
        *,
        run_id: str,
        idempotency_key: str,
    ) -> Run:
        """Atomically cancel an owned run (SELECT ... FOR UPDATE racing worker finish)."""
        validated_key = _validate_idempotency_key(idempotency_key)
        payload = {"run_id": run_id}

        async def _execute() -> tuple[int, dict[str, Any]]:
            async with self._run_lock(run_id), self._session_factory() as session:
                stmt = select(AIRunRecord).where(AIRunRecord.id == run_id)
                if _is_postgres(session):
                    stmt = stmt.with_for_update()
                row = await session.scalar(stmt)
                if row is None:
                    raise NotFoundError("AI run not found.", code="NOT_FOUND")
                if row.is_admin or row.owner_id != principal.user_id:
                    raise ForbiddenError("You do not have permission to cancel this AI run.")

                if row.state in ("done", "failed", "cancelled"):
                    return 200, _run_to_dict(row)

                now = ensure_utc(self._clock.now())
                previous_state = row.state
                row.state = "cancelled"
                row.version += 1
                row.updated_at = now

                if previous_state == "queued":
                    scope_type, scope_id = self._scope_for_run(
                        owner_id=row.owner_id,
                        is_admin=row.is_admin,
                    )
                    period = current_budget_period(row.created_at)
                    rel_tok = int(row.reserved_tokens)
                    rel_cost = quantize_usd(Decimal(str(row.reserved_cost_usd)))
                    row.reserved_tokens = 0
                    row.reserved_cost_usd = Decimal("0.000000")
                    await self._release_budget(
                        session,
                        scope_type=scope_type,
                        scope_id=scope_id,
                        period=period,
                        release_tokens=rel_tok,
                        release_cost_usd=rel_cost,
                        now=now,
                    )
                elif previous_state == "waiting_approval":
                    await self._approvals.expire_proposals_for_run(
                        row.id,
                        session=session,
                        now=now,
                    )

                await self._emit_run_changed(session, row)
                await session.commit()
                self._pending_requests.pop(run_id, None)
                return 200, _run_to_dict(row)

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_ai_runs_id_cancel",
            key=validated_key,
            payload=payload,
            handler=_execute,
        )
        assert isinstance(body, dict)
        return Run.model_validate(body)

    async def get_usage(
        self,
        principal: Principal,
        *,
        is_admin: bool = False,
    ) -> Usage:
        """Return token usage, remaining quota, and period string."""
        scope_type, scope_id = self._scope_for_run(
            owner_id=principal.user_id,
            is_admin=is_admin,
        )
        period = current_budget_period(self._clock.now())
        async with self._session_factory() as session:
            row = await session.get(AIBudgetRecord, (scope_type, scope_id, period))
            if row is None:
                return Usage(
                    tokens=0,
                    remaining=max(0, self._config.default_daily_token_limit),
                    period=period,
                )
            consumed = int(row.used_tokens) + int(row.reserved_tokens)
            remaining = max(0, int(row.daily_token_limit) - consumed)
            return Usage(tokens=consumed, remaining=remaining, period=period)

    def _proposal_to_schema(self, record: AIProposalRecord, *, now: datetime) -> Proposal:
        return Proposal(
            id=record.id,
            action=record.action,
            target=record.target,
            digest=record.canonical_digest,
            expires_at=ensure_utc(record.expires_at),
            state=self._approvals.effective_state(record, now=now),  # type: ignore[arg-type]
        )

    async def list_proposals(self) -> list[Proposal]:
        now = ensure_utc(self._clock.now())
        records = await self._approvals.list_proposals()
        return [self._proposal_to_schema(rec, now=now) for rec in records]

    async def get_proposal(self, proposal_id: str) -> Proposal:
        now = ensure_utc(self._clock.now())
        record = await self._approvals.get_proposal(proposal_id)
        return self._proposal_to_schema(record, now=now)

    async def decide_proposal(
        self,
        principal: Principal,
        *,
        proposal_id: str,
        digest: str,
        decision: ProposalDecision,
        code: str,
        idempotency_key: str,
    ) -> Proposal:
        body = await self._approvals.decide_proposal(
            principal,
            proposal_id=proposal_id,
            digest=digest,
            decision=decision,
            code=code,
            idempotency_key=idempotency_key,
        )
        return Proposal.model_validate(body)


__all__ = [
    "AIBudgetExceededError",
    "AIConfig",
    "AIService",
    "current_budget_period",
    "estimate_input_tokens",
]
