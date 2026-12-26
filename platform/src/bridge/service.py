"""API Bridge service: default-deny grants, MFA accept, 5-min tokens, single-parse invoke."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

import jwt
from sqlalchemy import and_, desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from audit.service import AuditService
from bridge.config import (
    MAX_SERVICE_TOKEN_TTL_SECONDS,
    BridgeConfig,
    BridgeToolContext,
    BridgeToolDefinition,
    TrustedDeployment,
    parse_arguments_json,
    sanitize_tool_output,
    validate_scope_name,
    validate_tool_arguments,
)
from bridge.models import BridgeGrantRecord
from bridge.schemas import Grant, GrantState, Result, Tool
from cache.clients import RedisControlClient
from database.idempotency import IdempotencyService
from identity.models import AdminMfaRecord
from platform_access.policy import Principal, ServicePrincipal
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_core.context import get_request_id
from platform_core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ServiceUnavailableError,
    UnauthorizedError,
    ValidationAppError,
)
from platform_core.ports import EncryptionProvider
from platform_core.schemas import Ok
from platform_identity.jwt_keys import JWT_ALGORITHM, JwtKeyManager
from platform_identity.totp import TotpService

logger = logging.getLogger("bridge.service")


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


def _is_postgres(session: AsyncSession) -> bool:
    bind = session.get_bind()
    return bind is not None and bind.dialect.name.lower() == "postgresql"


def _to_grant_schema(row: BridgeGrantRecord) -> Grant:
    """Project internal ORM row to strict V4.0.0 Grant (explicitly hiding `version`)."""
    state: GrantState = row.state  # type: ignore[assignment]
    scopes = [str(s) for s in row.scopes_json] if isinstance(row.scopes_json, list) else []
    return Grant(
        id=row.id,
        source=row.source,
        target=row.target,
        scopes=scopes,
        expires_at=ensure_utc(row.expires_at),
        state=state,
    )


def _normalize_unique_scopes(scopes: Iterable[str]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in scopes:
        cleaned = validate_scope_name(raw)
        if cleaned not in seen:
            ordered.append(cleaned)
            seen.add(cleaned)
    if not ordered:
        raise ValidationAppError("At least one bridge scope is required.", code="INVALID_SCOPE")
    return ordered


class BridgeService:
    """Implements all 6 OpenAPI v4.0.0 `bridge` operations with fail-closed security."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        idempotency: IdempotencyService,
        config: BridgeConfig | None = None,
        tools: Iterable[BridgeToolDefinition] = (),
        redis_control: RedisControlClient | None = None,
        encryption: EncryptionProvider | None = None,
        audit_service: AuditService | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._idempotency = idempotency
        self._config = config or BridgeConfig()
        self._redis_control = redis_control
        self._encryption = encryption
        self._audit = audit_service
        self._clock: Clock = clock or SystemClock()
        self._totp = TotpService(clock=self._clock)
        self._tools: dict[str, BridgeToolDefinition] = {}
        for tool in tools:
            if tool.name in self._tools:
                raise ValueError(f"Duplicate bridge tool registration: '{tool.name}'.")
            self._tools[tool.name] = tool
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def config(self) -> BridgeConfig:
        return self._config

    def _grant_lock(self, grant_id: str) -> asyncio.Lock:
        lock = self._locks.get(grant_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[grant_id] = lock
        return lock

    def _ensure_enabled(self) -> None:
        if not self._config.enabled:
            raise ForbiddenError("API Bridge is disabled.", code="BRIDGE_DISABLED")

    def _get_trusted_deployment(self, deployment_id: str) -> TrustedDeployment | None:
        dep = self._config.deployments.get(deployment_id)
        if dep is None:
            return None
        if dep.issuer not in self._config.trusted_issuers:
            return None
        return dep

    async def _audit_event(
        self,
        *,
        actor_id: str | None,
        actor_type: str,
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
            actor_type=actor_type,
            action=action,
            resource_type="bridge_grant",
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
        async with self._session_factory() as session:
            mfa = await session.get(AdminMfaRecord, principal.user_id)
            if mfa is None or not mfa.enabled:
                await self._audit_event(
                    actor_id=principal.user_id,
                    actor_type="admin",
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
            code=code,
            redis_control=self._redis_control,
        )
        if not verified:
            async with self._session_factory() as session:
                await self._audit_event(
                    actor_id=principal.user_id,
                    actor_type="admin",
                    action=action,
                    resource_id=principal.user_id,
                    outcome="denied",
                    reason="invalid_or_replayed_totp",
                    session=session,
                )
                await session.commit()
            raise UnauthorizedError("Invalid or replayed MFA code.", code="MFA_INVALID")

    async def _fetch_grant_for_update(
        self, session: AsyncSession, grant_id: str
    ) -> BridgeGrantRecord | None:
        stmt = select(BridgeGrantRecord).where(BridgeGrantRecord.id == grant_id)
        if _is_postgres(session):
            stmt = stmt.with_for_update()
        return await session.scalar(stmt)

    # --- 1. GET /admin/connections ---

    async def list_connections(
        self,
        _principal: Principal,
        *,
        active_only: bool = False,
        limit: int | None = None,
    ) -> list[Grant]:
        """Return bounded connections for this deployment (active + retention cap)."""
        self._ensure_enabled()
        now = ensure_utc(self._clock.now())
        cap = self._config.max_connections_returned
        if limit is not None:
            cap = max(1, min(int(limit), self._config.max_connections_returned))
        deployment_id = self._config.deployment_id

        party_filter = or_(
            BridgeGrantRecord.source == deployment_id,
            BridgeGrantRecord.target == deployment_id,
        )
        if active_only:
            visibility_filter = and_(
                BridgeGrantRecord.state == "active",
                BridgeGrantRecord.expires_at > now,
                BridgeGrantRecord.revoked_at.is_(None),
            )
        else:
            retention_cutoff = now - self._config.revoked_retention
            visibility_filter = or_(
                and_(
                    BridgeGrantRecord.state.in_(("pending", "active")),
                    BridgeGrantRecord.expires_at > now,
                ),
                and_(
                    BridgeGrantRecord.state == "revoked",
                    BridgeGrantRecord.revoked_at.is_not(None),
                    BridgeGrantRecord.revoked_at >= retention_cutoff,
                ),
                and_(
                    BridgeGrantRecord.state != "revoked",
                    BridgeGrantRecord.expires_at <= now,
                    BridgeGrantRecord.expires_at >= retention_cutoff,
                ),
            )

        stmt = (
            select(BridgeGrantRecord)
            .where(party_filter, visibility_filter)
            .order_by(desc(BridgeGrantRecord.created_at), desc(BridgeGrantRecord.id))
            .limit(cap)
        )
        async with self._session_factory() as session:
            rows = list((await session.scalars(stmt)).all())
        return [_to_grant_schema(row) for row in rows]

    # --- 2. POST /admin/connections ---

    async def create_connection(
        self,
        principal: Principal,
        *,
        target: str,
        scopes: list[str],
        expires_at: datetime,
        idempotency_key: str,
    ) -> Grant:
        """Create a pending one-way bridge grant (`source` strictly from server config)."""
        self._ensure_enabled()
        idem_key = _validate_idempotency_key(idempotency_key)
        clean_target = target.strip()
        if not clean_target:
            raise ValidationAppError("Target deployment must be non-empty.", code="INVALID_TARGET")
        if expires_at.tzinfo is None or expires_at.utcoffset() is None:
            raise ValidationAppError(
                "expires_at must include an explicit UTC timezone offset.",
                code="INVALID_EXPIRES_AT",
            )
        expires_utc = ensure_utc(expires_at)
        normalized_scopes = _normalize_unique_scopes(scopes)
        source = self._config.deployment_id

        payload = {
            "source": source,
            "target": clean_target,
            "scopes": normalized_scopes,
            "expires_at": expires_utc.isoformat(),
        }

        async def _execute() -> tuple[int, dict[str, Any]]:
            now = ensure_utc(self._clock.now())
            if clean_target == source:
                raise ValidationAppError(
                    "Bridge grant source and target must differ.",
                    code="INVALID_BRIDGE_TARGET",
                )
            dep = self._get_trusted_deployment(clean_target)
            if dep is None:
                raise ForbiddenError(
                    "Target deployment is not in the trusted registry.",
                    code="UNTRUSTED_TARGET",
                )
            if expires_utc <= now:
                raise ValidationAppError(
                    "Bridge grant expires_at must be in the future.",
                    code="GRANT_EXPIRED",
                )
            if expires_utc - now > self._config.max_grant_ttl:
                raise ValidationAppError(
                    "Bridge grant TTL exceeds configured maximum.",
                    code="GRANT_TTL_EXCEEDED",
                )
            if not dep.allowed_scopes or not set(normalized_scopes).issubset(dep.allowed_scopes):
                raise ForbiddenError(
                    "Requested bridge scope(s) are not allowed for target deployment.",
                    code="SCOPE_NOT_ALLOWED",
                )

            grant = BridgeGrantRecord(
                id=uuid.uuid4().hex,
                source=source,
                target=clean_target,
                scopes_json=normalized_scopes,
                expires_at=expires_utc,
                state="pending",
                requested_by=principal.user_id,
                version=1,
                created_at=now,
                updated_at=now,
            )
            async with self._session_factory() as session:
                session.add(grant)
                await session.flush()
                await self._audit_event(
                    actor_id=principal.user_id,
                    actor_type="admin",
                    action="bridge.connection_requested",
                    resource_id=grant.id,
                    outcome="success",
                    metadata={
                        "source": source,
                        "target": clean_target,
                        "scopes": normalized_scopes,
                    },
                    session=session,
                )
                await session.commit()
                result = _to_grant_schema(grant)
            return 200, result.model_dump(mode="json", exclude_none=True)

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=f"admin:{principal.user_id}",
            operation="post_admin_connections",
            key=idem_key,
            payload=payload,
            handler=_execute,
        )
        return Grant.model_validate(body)

    # --- 3. POST /admin/connections/{id}/accept ---

    async def accept_connection(
        self,
        principal: Principal,
        *,
        connection_id: str,
        code: str,
        idempotency_key: str,
    ) -> Grant:
        """Accept a pending grant on the target side with fresh TOTP MFA (SC-09)."""
        self._ensure_enabled()
        idem_key = _validate_idempotency_key(idempotency_key)
        clean_id = connection_id.strip()
        if not clean_id:
            raise NotFoundError("Bridge grant not found.", code="NOT_FOUND")

        async def _execute() -> tuple[int, dict[str, Any]]:
            await self._verify_fresh_mfa(
                principal,
                code,
                action="bridge.connection_accept",
            )
            async with self._grant_lock(clean_id), self._session_factory() as session:
                grant = await self._fetch_grant_for_update(session, clean_id)
                if grant is None:
                    raise NotFoundError("Bridge grant not found.", code="NOT_FOUND")
                if grant.target != self._config.deployment_id:
                    raise ForbiddenError(
                        "Only the target deployment may accept a bridge grant.",
                        code="TARGET_APPROVAL_REQUIRED",
                    )
                if self._get_trusted_deployment(grant.source) is None:
                    raise ForbiddenError(
                        "Source deployment is not in the trusted registry.",
                        code="UNTRUSTED_SOURCE",
                    )
                if grant.requested_by == principal.user_id:
                    raise ForbiddenError(
                        "Grant requester cannot self-approve a bridge grant.",
                        code="SELF_APPROVAL_FORBIDDEN",
                    )
                if grant.state != "pending":
                    raise ConflictError(
                        f"Bridge grant cannot be accepted from state '{grant.state}'.",
                        code="GRANT_STATE_CONFLICT",
                    )
                now = ensure_utc(self._clock.now())
                expires_utc = ensure_utc(grant.expires_at)
                if expires_utc <= now:
                    raise ConflictError("Bridge grant has expired.", code="GRANT_EXPIRED")
                if expires_utc - now > self._config.max_grant_ttl:
                    raise ValidationAppError(
                        "Bridge grant TTL exceeds configured maximum.",
                        code="GRANT_TTL_EXCEEDED",
                    )

                grant.state = "active"
                grant.accepted_by = principal.user_id
                grant.version = int(grant.version) + 1
                grant.updated_at = now
                await self._audit_event(
                    actor_id=principal.user_id,
                    actor_type="admin",
                    action="bridge.connection_accepted",
                    resource_id=grant.id,
                    outcome="success",
                    metadata={"source": grant.source, "target": grant.target},
                    session=session,
                )
                await session.commit()
                result = _to_grant_schema(grant)
            return 200, result.model_dump(mode="json", exclude_none=True)

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=f"admin:{principal.user_id}",
            operation="post_admin_connections_id_accept",
            key=idem_key,
            payload={"connection_id": clean_id, "code": code},
            handler=_execute,
        )
        return Grant.model_validate(body)

    # --- 4. DELETE /admin/connections/{id} ---

    async def revoke_connection(
        self,
        principal: Principal,
        *,
        connection_id: str,
    ) -> Ok:
        """Immediately revoke a grant from either participating deployment."""
        self._ensure_enabled()
        clean_id = connection_id.strip()
        if not clean_id:
            raise NotFoundError("Bridge grant not found.", code="NOT_FOUND")

        async with self._grant_lock(clean_id), self._session_factory() as session:
            grant = await self._fetch_grant_for_update(session, clean_id)
            if grant is None:
                raise NotFoundError("Bridge grant not found.", code="NOT_FOUND")
            deployment_id = self._config.deployment_id
            if grant.source != deployment_id and grant.target != deployment_id:
                raise ForbiddenError(
                    "Only participating deployments may revoke this bridge grant.",
                    code="FORBIDDEN",
                )
            if grant.state != "revoked":
                now = ensure_utc(self._clock.now())
                grant.state = "revoked"
                grant.revoked_by = principal.user_id
                grant.revoked_at = now
                grant.version = int(grant.version) + 1
                grant.updated_at = now
                await self._audit_event(
                    actor_id=principal.user_id,
                    actor_type="admin",
                    action="bridge.connection_revoked",
                    resource_id=grant.id,
                    outcome="success",
                    metadata={"source": grant.source, "target": grant.target},
                    session=session,
                )
                await session.commit()
        return Ok(ok=True)

    # --- 5. GET /bridge/tools ---

    async def list_tools(self, service_principal: ServicePrincipal) -> list[Tool]:
        """Return only allowlisted tools in (enabled modules ∩ grant scopes ∩ token scopes)."""
        self._ensure_enabled()
        if service_principal.audience != self._config.service_audience:
            raise UnauthorizedError("Invalid service token audience.", code="TOKEN_INVALID")
        if self._get_trusted_deployment(service_principal.service_id) is None:
            return []

        now = ensure_utc(self._clock.now())
        stmt = select(BridgeGrantRecord).where(
            BridgeGrantRecord.target == self._config.deployment_id,
            BridgeGrantRecord.source == service_principal.service_id,
            BridgeGrantRecord.state == "active",
            BridgeGrantRecord.revoked_at.is_(None),
            BridgeGrantRecord.expires_at > now,
        )
        async with self._session_factory() as session:
            grants = list((await session.scalars(stmt)).all())

        grant_scopes: set[str] = set()
        for grant in grants:
            if grant.source != grant.target and isinstance(grant.scopes_json, list):
                grant_scopes.update(str(s) for s in grant.scopes_json)
        if not grant_scopes:
            return []

        allowed: list[Tool] = []
        for tool in self._tools.values():
            if (
                tool.module_id in self._config.enabled_modules
                and tool.scope in grant_scopes
                and tool.scope in service_principal.permissions
            ):
                allowed.append(
                    Tool(
                        name=tool.name,
                        scope=tool.scope,
                        description=tool.description,
                    )
                )
        allowed.sort(key=lambda item: item.name)
        return allowed

    # --- 6. POST /bridge/invoke ---

    async def invoke_tool(
        self,
        service_principal: ServicePrincipal,
        *,
        grant_id: str,
        tool_name: str,
        arguments_json: str,
        idempotency_key: str,
    ) -> Result:
        """Single-parse `arguments_json` and execute 6-point fail-closed destination checks."""
        self._ensure_enabled()
        if service_principal.audience != self._config.service_audience:
            raise UnauthorizedError("Invalid service token audience.", code="TOKEN_INVALID")
        idem_key = _validate_idempotency_key(idempotency_key)
        clean_grant_id = grant_id.strip()
        clean_tool = tool_name.strip()

        # SC-12: parse arguments_json EXACTLY ONCE before idempotency hashing and dispatch.
        parsed_args = parse_arguments_json(arguments_json)

        async def _execute() -> tuple[int, dict[str, Any]]:
            request_id = get_request_id()
            # Check 1: Registered tool & enabled destination module.
            tool_def = self._tools.get(clean_tool)
            if tool_def is None:
                raise ForbiddenError("Requested bridge tool is not allowed.", code="TOOL_DENIED")
            if tool_def.module_id not in self._config.enabled_modules:
                raise ForbiddenError(
                    "Destination module for requested bridge tool is disabled.",
                    code="MODULE_DISABLED",
                )

            # Check 2 & 3: Fresh DB read verifying active/unexpired grant and trusted parties.
            now = ensure_utc(self._clock.now())
            async with self._session_factory() as session:
                grant = await session.get(BridgeGrantRecord, clean_grant_id)
                if grant is None:
                    raise ForbiddenError("Bridge grant is not valid.", code="GRANT_INVALID")
                if grant.state != "active" or grant.revoked_at is not None:
                    raise ForbiddenError("Bridge grant is not active.", code="GRANT_NOT_ACTIVE")
                if ensure_utc(grant.expires_at) <= now:
                    raise ForbiddenError("Bridge grant has expired.", code="GRANT_EXPIRED")
                if (
                    grant.target != self._config.deployment_id
                    or grant.source != service_principal.service_id
                    or grant.source == grant.target
                    or self._get_trusted_deployment(grant.source) is None
                ):
                    raise ForbiddenError(
                        "Bridge grant parties do not match trusted caller.",
                        code="GRANT_PARTY_MISMATCH",
                    )
                grant_scopes = (
                    {str(s) for s in grant.scopes_json}
                    if isinstance(grant.scopes_json, list)
                    else set()
                )
                grant_source = grant.source
                grant_target = grant.target

            # Check 4: Grant scope & service token scope intersection + strict JSON Schema.
            if (
                tool_def.scope not in grant_scopes
                or tool_def.scope not in service_principal.permissions
            ):
                raise ForbiddenError(
                    "Insufficient scope for requested bridge tool.",
                    code="INSUFFICIENT_SCOPE",
                )
            validate_tool_arguments(parsed_args, tool_def.input_schema)

            # Isolated context: zero user JWT, email, mobile, or inherited admin roles.
            ctx = BridgeToolContext(
                request_id=request_id,
                grant_id=clean_grant_id,
                source=grant_source,
                target=grant_target,
                service_id=service_principal.service_id,
                scope=tool_def.scope,
                tool_name=tool_def.name,
                arguments=dict(parsed_args),
            )

            # Check 5: Destination policy check (fail-closed on missing, False, or error).
            if tool_def.policy_check is None:
                raise ForbiddenError(
                    "Destination policy check is not configured.",
                    code="POLICY_DENIED",
                )
            try:
                policy_ok = await tool_def.policy_check(ctx)
            except Exception as exc:
                logger.warning(
                    "bridge_policy_check_failed",
                    extra={"tool": tool_def.name, "error_type": type(exc).__name__},
                )
                raise ForbiddenError(
                    "Destination policy denied request.", code="POLICY_DENIED"
                ) from exc
            if policy_ok is not True:
                raise ForbiddenError("Destination policy denied request.", code="POLICY_DENIED")

            # Check 6: Resource ownership check (fail-closed on missing, False, or error).
            if tool_def.requires_resource_ownership:
                if tool_def.ownership_check is None:
                    raise ForbiddenError(
                        "Resource ownership check is not configured.",
                        code="OWNERSHIP_DENIED",
                    )
                try:
                    owner_ok = await tool_def.ownership_check(ctx)
                except Exception as exc:
                    logger.warning(
                        "bridge_ownership_check_failed",
                        extra={"tool": tool_def.name, "error_type": type(exc).__name__},
                    )
                    raise ForbiddenError(
                        "Resource ownership denied request.",
                        code="OWNERSHIP_DENIED",
                    ) from exc
                if owner_ok is not True:
                    raise ForbiddenError(
                        "Resource ownership denied request.",
                        code="OWNERSHIP_DENIED",
                    )

            try:
                raw_output = await tool_def.handler(ctx)
            except Exception as exc:
                logger.error(
                    "bridge_tool_handler_failed",
                    extra={"tool": tool_def.name, "error_type": type(exc).__name__},
                )
                async with self._session_factory() as session:
                    await self._audit_event(
                        actor_id=service_principal.service_id,
                        actor_type="service",
                        action="bridge.tool_invoked",
                        resource_id=clean_grant_id,
                        outcome="error",
                        reason=type(exc).__name__,
                        metadata={"tool": tool_def.name, "scope": tool_def.scope},
                        session=session,
                    )
                    await session.commit()
                raise ServiceUnavailableError(
                    "Bridge tool execution failed.",
                    code="BRIDGE_TOOL_FAILED",
                ) from exc

            data_json = sanitize_tool_output(
                raw_output,
                allowed_keys=tool_def.sanitized_output_keys,
            )
            async with self._session_factory() as session:
                await self._audit_event(
                    actor_id=service_principal.service_id,
                    actor_type="service",
                    action="bridge.tool_invoked",
                    resource_id=clean_grant_id,
                    outcome="success",
                    metadata={
                        "tool": tool_def.name,
                        "scope": tool_def.scope,
                        "target": grant_target,
                        "request_id": request_id,
                    },
                    session=session,
                )
                await session.commit()
            result = Result(request_id=request_id, data_json=data_json)
            return 200, result.model_dump(mode="json")

        _status, body, _replayed = await self._idempotency.execute_with_idempotency(
            principal=f"service:{service_principal.service_id}",
            operation="post_bridge_invoke",
            key=idem_key,
            payload={
                "grant_id": clean_grant_id,
                "tool": clean_tool,
                "arguments": parsed_args,
            },
            handler=_execute,
        )
        return Result.model_validate(body)

    # --- Short-lived client_credentials service token issuer (<= 5 min, zero user JWT) ---

    async def issue_service_token(
        self,
        *,
        jwt_keys: JwtKeyManager,
        grant_id: str,
        target_deployment_id: str,
        requested_scopes: Iterable[str],
        ttl_seconds: int = MAX_SERVICE_TOKEN_TTL_SECONDS,
    ) -> tuple[str, dict[str, Any]]:
        """Mint a <= 5-minute RS256 client_credentials service token scoped to an active grant.

        NEVER forwards a source user JWT, email, mobile, or admin role claims.
        """
        self._ensure_enabled()
        max_ttl = min(self._config.service_token_ttl_seconds, MAX_SERVICE_TOKEN_TTL_SECONDS)
        if not (1 <= ttl_seconds <= max_ttl):
            raise ValidationAppError(
                f"Service token TTL must be between 1 and {MAX_SERVICE_TOKEN_TTL_SECONDS} seconds.",
                code="INVALID_TOKEN_TTL",
            )
        clean_target = target_deployment_id.strip()
        target_dep = self._get_trusted_deployment(clean_target)
        if target_dep is None:
            raise ForbiddenError(
                "Target deployment is not in the trusted registry.",
                code="UNTRUSTED_TARGET",
            )
        clean_scopes = _normalize_unique_scopes(requested_scopes)

        now = ensure_utc(self._clock.now())
        async with self._session_factory() as session:
            grant = await session.get(BridgeGrantRecord, grant_id.strip())
            if (
                grant is None
                or grant.state != "active"
                or grant.revoked_at is not None
                or ensure_utc(grant.expires_at) <= now
                or grant.source != self._config.deployment_id
                or grant.target != clean_target
            ):
                raise ForbiddenError(
                    "Active grant required to mint bridge service token.",
                    code="GRANT_NOT_ACTIVE",
                )
            grant_scopes = (
                {str(s) for s in grant.scopes_json}
                if isinstance(grant.scopes_json, list)
                else set()
            )

        if not set(clean_scopes).issubset(grant_scopes):
            raise ForbiddenError(
                "Requested service token scopes exceed grant scopes.",
                code="INSUFFICIENT_SCOPE",
            )
        if target_dep.allowed_scopes and not set(clean_scopes).issubset(target_dep.allowed_scopes):
            raise ForbiddenError(
                "Requested service token scopes exceed target deployment allowlist.",
                code="SCOPE_NOT_ALLOWED",
            )

        active_key = jwt_keys._keys[jwt_keys.active_kid]
        if active_key.private_key_pem is None:
            raise RuntimeError("Active signing key lacks a private key.")
        now_ts = int(now.timestamp())
        claims: dict[str, Any] = {
            "sub": self._config.deployment_id,
            "sid": uuid.uuid4().hex,
            "jti": uuid.uuid4().hex,
            "iss": jwt_keys.issuer,
            "aud": target_dep.audience,
            "iat": now_ts,
            "nbf": now_ts,
            "exp": now_ts + ttl_seconds,
            "typ": "service",
            "scopes": sorted(clean_scopes),
        }
        token = jwt.encode(
            claims,
            active_key.private_key_pem,
            algorithm=JWT_ALGORITHM,
            headers={"kid": jwt_keys.active_kid, "typ": "JWT"},
        )
        return token, claims


__all__ = ["BridgeService"]
