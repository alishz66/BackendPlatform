"""RFC 8785 digest verification, hard action bans, and MFA-gated HITL approval service."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
import uuid
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from approvals.models import AIProposalRecord
from audit.service import AuditService
from cache.clients import RedisControlClient
from database.idempotency import IdempotencyService
from identity.models import AdminMfaRecord
from platform_access.policy import Principal
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    UnauthorizedError,
    ValidationAppError,
)
from platform_core.ports import EncryptionProvider
from platform_identity.totp import TotpService

logger = logging.getLogger("approvals.service")

ProposalState = Literal["pending", "approved", "rejected", "expired", "executed"]
ProposalDecision = Literal["approve", "reject"]

DEFAULT_PROPOSAL_TTL_SECONDS = 900
DEFAULT_PROPOSAL_LIST_CAP = 100
DEFAULT_PROPOSAL_RETENTION_DAYS = 7

_ACTION_NAME_RE = re.compile(r"^[a-z][a-z0-9._:/-]{1,127}$")

# Hard bans: AI proposals can NEVER execute payments, send user messages, alter roles,
# or restore databases regardless of delimiter style (., _, -, :, /).
_FORBIDDEN_ACTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "payments",
        re.compile(
            r"(?:^|[._:/-])"
            r"(?:payment|payments|pay|refund|refunds|payout|payouts|charge|charges|"
            r"billing|invoice_pay|transfer|wire|withdraw|withdrawal)"
            r"(?:$|[._:/-])",
            re.IGNORECASE,
        ),
    ),
    (
        "user_messages",
        re.compile(
            r"(?:^|[._:/-])"
            r"(?:send_message|send_messages|send_sms|send_email|send_push|send_notification|"
            r"sms|email|push|notify|notification|notifications|broadcast|direct_message|dm|"
            r"message_send|messages)"
            r"(?:$|[._:/-])",
            re.IGNORECASE,
        ),
    ),
    (
        "roles",
        re.compile(
            r"(?:^|[._:/-])"
            r"(?:role|roles|permission|permissions|rbac|user_roles|grant_role|revoke_role|"
            r"alter_role|assign_role|privilege|privileges|admin_grant|superadmin)"
            r"(?:$|[._:/-])",
            re.IGNORECASE,
        ),
    ),
    (
        "db_restore",
        re.compile(
            r"(?:^|[._:/-])"
            r"(?:restore|db_restore|restore_db|restore_database|database_restore|"
            r"pitr|pgbackrest|backup_restore|rollback_db)"
            r"(?:$|[._:/-])",
            re.IGNORECASE,
        ),
    ),
)

_FORBIDDEN_COMBINATIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("user_messages", re.compile(r"send.*(?:user|msg|message|mail|sms|notif)", re.IGNORECASE)),
    ("user_messages", re.compile(r"(?:user|msg|message|mail|sms|notif).*send", re.IGNORECASE)),
    ("payments", re.compile(r"(?:execute|submit|create|process).*pay", re.IGNORECASE)),
    (
        "roles",
        re.compile(r"(?:alter|update|modify|set|add|delete|grant|revoke).*role", re.IGNORECASE),
    ),
    ("db_restore", re.compile(r"restore.*(?:db|database|backup|snapshot)", re.IGNORECASE)),
    ("db_restore", re.compile(r"(?:db|database|backup|snapshot).*restore", re.IGNORECASE)),
)


def _is_postgres(session: AsyncSession) -> bool:
    bind = session.get_bind()
    return bind is not None and bind.dialect.name.lower() == "postgresql"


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


def _normalize_jcs_string(value: str) -> str:
    """Serialize a JSON string per RFC 8785 §3.2.2.2 (minimal escaping, UTF-8)."""
    out: list[str] = ['"']
    for ch in value:
        code = ord(ch)
        if code == 0x22:
            out.append('\\"')
        elif code == 0x5C:
            out.append("\\\\")
        elif code == 0x08:
            out.append("\\b")
        elif code == 0x0C:
            out.append("\\f")
        elif code == 0x0A:
            out.append("\\n")
        elif code == 0x0D:
            out.append("\\r")
        elif code == 0x09:
            out.append("\\t")
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _normalize_jcs_number(value: int | float) -> str:
    """Serialize a JSON number per RFC 8785 / ECMAScript shortest representation."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if not math.isfinite(value):
        raise ValidationAppError(
            "Non-finite numbers are forbidden in canonical proposal payloads.",
            code="INVALID_PROPOSAL_PAYLOAD",
        )
    if value == 0.0:
        return "0"
    if value.is_integer() and abs(value) < 1e21:
        return str(int(value))
    return json.dumps(value, allow_nan=False)


def canonicalize_rfc8785(value: Any, *, _depth: int = 0) -> bytes:
    """Return RFC 8785 (JCS) canonical UTF-8 JSON bytes."""
    if _depth > 32:
        raise ValidationAppError(
            "Proposal payload exceeds maximum nesting depth (32).",
            code="INVALID_PROPOSAL_PAYLOAD",
        )
    if value is None:
        return b"null"
    if isinstance(value, bool):
        return b"true" if value else b"false"
    if isinstance(value, (int, float)):
        return _normalize_jcs_number(value).encode("utf-8")
    if isinstance(value, str):
        return _normalize_jcs_string(value).encode("utf-8")
    if isinstance(value, list):
        items = [canonicalize_rfc8785(item, _depth=_depth + 1) for item in value]
        return b"[" + b",".join(items) + b"]"
    if isinstance(value, Mapping):
        entries: list[tuple[bytes, str, Any]] = []
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValidationAppError(
                    "Proposal payload object keys must be strings.",
                    code="INVALID_PROPOSAL_PAYLOAD",
                )
            # RFC 8785 §3.2.3: sort member names by UTF-16 code unit order.
            entries.append((k.encode("utf-16-be"), k, v))
        entries.sort(key=lambda item: item[0])
        parts = [
            _normalize_jcs_string(k).encode("utf-8")
            + b":"
            + canonicalize_rfc8785(v, _depth=_depth + 1)
            for _, k, v in entries
        ]
        return b"{" + b",".join(parts) + b"}"
    raise ValidationAppError(
        f"Unsupported type in canonical proposal payload: {type(value).__name__}.",
        code="INVALID_PROPOSAL_PAYLOAD",
    )


def compute_canonical_digest(
    *,
    action: str,
    target: str,
    payload: Mapping[str, Any],
) -> str:
    """Compute SHA-256 hex digest over the RFC 8785 canonical proposal envelope."""
    envelope = {
        "action": action,
        "target": target,
        "payload": dict(payload),
    }
    return hashlib.sha256(canonicalize_rfc8785(envelope)).hexdigest()


def is_action_forbidden(action: str) -> str | None:
    """Return the violated hard-ban category name, or None if action is permitted."""
    normalized = action.strip().lower()
    if not normalized:
        return "invalid_action"
    for category, pattern in _FORBIDDEN_ACTION_PATTERNS:
        if pattern.search(normalized):
            return category
    for category, pattern in _FORBIDDEN_COMBINATIONS:
        if pattern.search(normalized):
            return category
    return None


def ensure_action_allowed(action: str) -> str:
    """Validate proposal action syntax and enforce all HITL hard bans."""
    cleaned = action.strip().lower()
    if not _ACTION_NAME_RE.fullmatch(cleaned):
        raise ValidationAppError(
            "Invalid AI proposal action identifier.",
            code="INVALID_PROPOSAL_ACTION",
        )
    violated = is_action_forbidden(cleaned)
    if violated is not None:
        raise ForbiddenError(
            f"AI proposals are permanently forbidden from '{violated}' actions.",
            code="AI_ACTION_FORBIDDEN",
        )
    return cleaned


class ApprovalService:
    """Coordinates HITL AI proposal creation, capped listing, and MFA-gated decisions."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        idempotency: IdempotencyService | None = None,
        audit: AuditService | None = None,
        redis_control: RedisControlClient | None = None,
        encryption: EncryptionProvider | None = None,
        clock: Clock | None = None,
        default_ttl_seconds: int = DEFAULT_PROPOSAL_TTL_SECONDS,
        list_cap: int = DEFAULT_PROPOSAL_LIST_CAP,
        retention_days: int = DEFAULT_PROPOSAL_RETENTION_DAYS,
    ) -> None:
        if default_ttl_seconds < 1:
            raise ValueError("default_ttl_seconds must be >= 1.")
        if list_cap < 1 or list_cap > 100:
            raise ValueError("list_cap must be between 1 and 100.")
        if retention_days < 1:
            raise ValueError("retention_days must be >= 1.")
        self._session_factory = session_factory
        self._idempotency = idempotency or IdempotencyService(session_factory, clock=clock)
        self._audit = audit
        self._redis_control = redis_control
        self._encryption = encryption
        self._clock: Clock = clock or SystemClock()
        self._totp = TotpService(clock=self._clock)
        self._default_ttl_seconds = default_ttl_seconds
        self._list_cap = list_cap
        self._retention_days = retention_days
        self._locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def _proposal_lock(self, proposal_id: str) -> Any:
        lock = self._locks.get(proposal_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[proposal_id] = lock
        async with lock:
            yield

    async def _audit_event(
        self,
        *,
        actor_id: str | None,
        action: str,
        resource_id: str | None,
        outcome: str,
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        if self._audit is None:
            return
        await self._audit.record(
            actor_id=actor_id,
            actor_type="admin",
            action=action,
            resource_type="ai_proposal",
            resource_id=resource_id,
            outcome=outcome,
            reason=reason,
            metadata=metadata,
            created_at=self._clock.now(),
            session=session,
        )

    async def _verify_fresh_mfa(self, principal: Principal, code: str, *, action: str) -> None:
        if self._encryption is None or self._redis_control is None:
            raise UnauthorizedError("MFA verification unavailable.", code="MFA_INVALID")
        cleaned_code = code.strip()
        if not cleaned_code:
            raise UnauthorizedError("MFA code is required.", code="MFA_INVALID")

        async with self._session_factory() as session:
            mfa = await session.get(AdminMfaRecord, principal.user_id)
            if mfa is None or not mfa.enabled:
                await self._audit_event(
                    actor_id=principal.user_id,
                    action=action,
                    resource_id=principal.user_id,
                    outcome="denied",
                    reason="mfa_not_enrolled",
                    session=session,
                )
                await session.commit()
                raise UnauthorizedError("MFA verification required.", code="MFA_INVALID")
            secret_b32 = self._encryption.decrypt(
                mfa.totp_secret_encrypted_ref,
                context=f"admin_mfa:{principal.user_id}",
            ).decode("utf-8")

        verified = await self._totp.verify_and_claim(
            principal_id=principal.user_id,
            secret_base32=secret_b32,
            code=cleaned_code,
            redis_control=self._redis_control,
        )
        if not verified:
            async with self._session_factory() as session:
                await self._audit_event(
                    actor_id=principal.user_id,
                    action=action,
                    resource_id=principal.user_id,
                    outcome="denied",
                    reason="invalid_or_replayed_totp",
                    session=session,
                )
                await session.commit()
            raise UnauthorizedError("Invalid or replayed MFA code.", code="MFA_INVALID")

    async def create_proposal(
        self,
        *,
        run_id: str,
        action: str,
        target: str,
        payload: Mapping[str, Any],
        requested_by: str,
        ttl_seconds: int | None = None,
        session: AsyncSession | None = None,
    ) -> AIProposalRecord:
        """Create a pending HITL proposal after enforcing hard bans and RFC 8785 digest."""
        safe_action = ensure_action_allowed(action)
        safe_target = target.strip()
        if not safe_target or len(safe_target) > 256:
            raise ValidationAppError(
                "Proposal target must be between 1 and 256 characters.",
                code="INVALID_PROPOSAL_TARGET",
            )
        normalized_payload = json.loads(canonicalize_rfc8785(dict(payload)).decode("utf-8"))
        digest = compute_canonical_digest(
            action=safe_action,
            target=safe_target,
            payload=normalized_payload,
        )
        now = ensure_utc(self._clock.now())
        ttl = self._default_ttl_seconds if ttl_seconds is None else ttl_seconds
        if ttl < 1:
            raise ValueError("ttl_seconds must be >= 1.")

        record = AIProposalRecord(
            id=uuid.uuid4().hex,
            run_id=run_id,
            action=safe_action,
            target=safe_target,
            payload_json=normalized_payload,
            canonical_digest=digest,
            requested_by=requested_by,
            approved_by=None,
            expires_at=now + timedelta(seconds=ttl),
            state="pending",
            decided_at=None,
            created_at=now,
            updated_at=now,
        )
        if session is not None:
            session.add(record)
            await session.flush()
            return record

        async with self._session_factory() as owned_session:
            owned_session.add(record)
            await owned_session.commit()
            await owned_session.refresh(record)
            return record

    def effective_state(self, record: AIProposalRecord, *, now: datetime | None = None) -> str:
        """Return effective state reflecting expiry without mutating the ORM instance."""
        current = ensure_utc(self._clock.now() if now is None else now)
        if record.state == "pending" and ensure_utc(record.expires_at) <= current:
            return "expired"
        return record.state

    async def list_proposals(self) -> list[AIProposalRecord]:
        """Return retention/active-capped proposals newest-first (V4 review finding #4)."""
        now = ensure_utc(self._clock.now())
        retention_cutoff = now - timedelta(days=self._retention_days)
        stmt = (
            select(AIProposalRecord)
            .where(
                or_(
                    and_(
                        AIProposalRecord.state == "pending",
                        AIProposalRecord.expires_at > now,
                    ),
                    AIProposalRecord.created_at >= retention_cutoff,
                )
            )
            .order_by(AIProposalRecord.created_at.desc(), AIProposalRecord.id.desc())
            .limit(self._list_cap)
        )
        async with self._session_factory() as session:
            return list((await session.scalars(stmt)).all())

    async def get_proposal(self, proposal_id: str) -> AIProposalRecord:
        """Fetch a single proposal by ID or raise 404."""
        async with self._session_factory() as session:
            record = await session.get(AIProposalRecord, proposal_id)
            if record is None:
                raise NotFoundError("AI proposal not found.", code="NOT_FOUND")
            return record

    async def expire_proposals_for_run(
        self,
        run_id: str,
        *,
        session: AsyncSession,
        now: datetime,
    ) -> None:
        """Mark pending proposals linked to a cancelled run as expired inside caller TX."""
        stmt = select(AIProposalRecord).where(
            AIProposalRecord.run_id == run_id,
            AIProposalRecord.state == "pending",
        )
        if _is_postgres(session):
            stmt = stmt.with_for_update()
        rows = list((await session.scalars(stmt)).all())
        ts = ensure_utc(now)
        for row in rows:
            row.state = "expired"
            row.updated_at = ts

    async def decide_proposal(
        self,
        principal: Principal,
        *,
        proposal_id: str,
        digest: str,
        decision: ProposalDecision,
        code: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Atomically approve or reject a pending proposal with MFA, digest, and SoD checks."""
        validated_key = _validate_idempotency_key(idempotency_key)
        payload_for_hash = {
            "proposal_id": proposal_id,
            "digest": digest,
            "decision": decision,
            # Exclude ephemeral TOTP code from body hash so safe retries work consistently.
        }

        async def _execute() -> tuple[int, dict[str, Any]]:
            if decision not in ("approve", "reject"):
                raise ValidationAppError("Invalid proposal decision.", code="VALIDATION_ERROR")
            await self._verify_fresh_mfa(
                principal,
                code,
                action="post_admin_ai_proposals_id_decision",
            )

            async with self._proposal_lock(proposal_id), self._session_factory() as session:
                stmt = select(AIProposalRecord).where(AIProposalRecord.id == proposal_id)
                if _is_postgres(session):
                    stmt = stmt.with_for_update()
                record = await session.scalar(stmt)
                if record is None:
                    raise NotFoundError("AI proposal not found.", code="NOT_FOUND")

                # Re-verify hard ban at decision time (defense in depth).
                ensure_action_allowed(record.action)

                now = ensure_utc(self._clock.now())
                if record.state != "pending":
                    err_code = (
                        "PROPOSAL_EXPIRED" if record.state == "expired" else "PROPOSAL_NOT_PENDING"
                    )
                    raise ConflictError(
                        f"AI proposal is in terminal state '{record.state}'.",
                        code=err_code,
                    )

                if ensure_utc(record.expires_at) <= now:
                    record.state = "expired"
                    record.updated_at = now
                    await self._audit_event(
                        actor_id=principal.user_id,
                        action="ai.proposal.decision",
                        resource_id=record.id,
                        outcome="expired",
                        reason="proposal_expired",
                        session=session,
                    )
                    await session.commit()
                    raise ConflictError("AI proposal has expired.", code="PROPOSAL_EXPIRED")

                if not hmac.compare_digest(record.canonical_digest, digest.strip().lower()):
                    await self._audit_event(
                        actor_id=principal.user_id,
                        action="ai.proposal.decision",
                        resource_id=record.id,
                        outcome="denied",
                        reason="digest_mismatch",
                        session=session,
                    )
                    await session.commit()
                    raise ConflictError(
                        "Proposal digest does not match canonical record digest.",
                        code="DIGEST_MISMATCH",
                    )

                if record.requested_by == principal.user_id:
                    await self._audit_event(
                        actor_id=principal.user_id,
                        action="ai.proposal.decision",
                        resource_id=record.id,
                        outcome="denied",
                        reason="self_approval_forbidden",
                        session=session,
                    )
                    await session.commit()
                    raise ForbiddenError(
                        "Requester cannot approve or reject their own AI proposal.",
                        code="SELF_APPROVAL_FORBIDDEN",
                    )

                new_state: ProposalState = "approved" if decision == "approve" else "rejected"
                record.state = new_state
                record.approved_by = principal.user_id
                record.decided_at = now
                record.updated_at = now

                await self._audit_event(
                    actor_id=principal.user_id,
                    action="ai.proposal.decision",
                    resource_id=record.id,
                    outcome=new_state,
                    metadata={
                        "action": record.action,
                        "run_id": record.run_id,
                        "digest": record.canonical_digest,
                    },
                    session=session,
                )
                await session.commit()

                logger.info(
                    "ai_proposal_decided",
                    extra={
                        "proposal_id": record.id,
                        "run_id": record.run_id,
                        "action": record.action,
                        "state": new_state,
                    },
                )
                return 200, {
                    "id": record.id,
                    "action": record.action,
                    "target": record.target,
                    "digest": record.canonical_digest,
                    "expires_at": ensure_utc(record.expires_at).isoformat().replace("+00:00", "Z"),
                    "state": new_state,
                }

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_admin_ai_proposals_id_decision",
            key=validated_key,
            payload=payload_for_hash,
            handler=_execute,
        )
        assert isinstance(body, dict)
        return body


__all__ = [
    "DEFAULT_PROPOSAL_LIST_CAP",
    "DEFAULT_PROPOSAL_RETENTION_DAYS",
    "DEFAULT_PROPOSAL_TTL_SECONDS",
    "ApprovalService",
    "ProposalDecision",
    "ProposalState",
    "canonicalize_rfc8785",
    "compute_canonical_digest",
    "ensure_action_allowed",
    "is_action_forbidden",
]
