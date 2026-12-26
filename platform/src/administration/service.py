"""Core administration service implementing all 13 OpenAPI v4.0.0 admin operations."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from sqlalchemy import Select, delete, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from administration.models import AppSettingRecord
from administration.schemas import (
    AdminUser,
    Audit,
    AuditPage,
    Notice,
    NoticePage,
    Role,
    Setting,
    Stats,
    UserPage,
    UserStatus,
)
from audit.models import AuditLogRecord
from audit.service import AuditService
from authorization.roles import ALL_ADMIN_PERMISSIONS
from cache.clients import RedisControlClient
from database.idempotency import IdempotencyService
from identity.models import (
    AdminMfaRecord,
    IdentityRecord,
    RefreshTokenRecord,
    RoleRecord,
    SessionRecord,
    UserRecord,
    UserRoleRecord,
)
from platform_access.policy import Principal
from platform_core.clock import Clock, SystemClock, ensure_utc
from platform_core.errors import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    UnauthorizedError,
    ValidationAppError,
)
from platform_core.ports import EncryptionProvider, NotificationsReadPort
from platform_core.schemas import Ok
from platform_db.pagination import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    apply_keyset_pagination,
    build_cursor_page,
    clamp_limit,
)
from platform_identity.normalize import mask_email, mask_mobile, normalize_email
from platform_identity.totp import TotpService
from platform_observability.redaction import redact_string

ALLOWED_PUBLIC_SETTINGS: frozenset[str] = frozenset(
    {
        "brand_name",
        "support_email",
        "support_phone",
        "banner_text",
        "maintenance_message",
        "signup_enabled_notice",
    }
)

_ROLE_ADMIN_PERMISSION = "post_admin_users_id_roles"
_STRONG_ETAG_RE = re.compile(r'^"(\d+)"$')
_EMAIL_INLINE_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_IR_MOBILE_INLINE_RE = re.compile(r"(?:\+98|0098|0)9\d{9}")
_EXTRA_SECRET_KV_RE = re.compile(
    r"(?i)\b(token|reset[_-]?token|reauth[_-]?token|mfa[_-]?ticket|mfa[_-]?code|totp|code)"
    r"(\s*[:=]\s*)([^\r\n,;\s\"']+)"
)


class EmptyNotificationsReadAdapter:
    """Default empty NotificationsReadPort until T-3.5 wiring (SC-07)."""

    async def list_notifications(
        self,
        *,
        channel: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        del channel, cursor
        _ = clamp_limit(limit, default=DEFAULT_PAGE_LIMIT, max_limit=MAX_PAGE_LIMIT)
        return {"items": [], "next_cursor": None}


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _sanitize_audit_text(value: str) -> str:
    scrubbed = redact_string(value)
    scrubbed = _EXTRA_SECRET_KV_RE.sub(r"\1\2[REDACTED]", scrubbed)
    scrubbed = _EMAIL_INLINE_RE.sub(lambda m: mask_email(m.group(0)), scrubbed)
    scrubbed = _IR_MOBILE_INLINE_RE.sub(lambda m: mask_mobile(m.group(0)), scrubbed)
    return scrubbed


def _parse_strong_etag(if_match: str | None) -> int:
    if if_match is None or not if_match.strip():
        raise AppError(
            "If-Match header is required.",
            status_code=428,
            code="PRECONDITION_REQUIRED",
        )
    match = _STRONG_ETAG_RE.fullmatch(if_match.strip())
    if match is None:
        raise AppError(
            "If-Match must be a strong quoted integer ETag.",
            status_code=412,
            code="PRECONDITION_FAILED",
        )
    return int(match.group(1))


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


def _validate_role_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned or len(cleaned) > 64:
        raise ValidationAppError("Role name must be between 1 and 64 characters.")
    return cleaned


def _validate_permissions(permissions: list[str]) -> list[str]:
    normalized = sorted({p.strip() for p in permissions if p.strip()})
    if len(normalized) != len({p.strip() for p in permissions}):
        raise ValidationAppError("Permission entries must be non-empty.")
    unknown = [p for p in normalized if p not in ALL_ADMIN_PERMISSIONS]
    if unknown:
        raise ValidationAppError(
            f"Unknown admin permission(s): {', '.join(unknown)}.",
            code="INVALID_PERMISSION",
        )
    return normalized


def _validate_setting_value(key: str, value: str) -> str:
    if "\x00" in value:
        raise ValidationAppError("Setting value must not contain null bytes.")
    if len(value) > 2000:
        raise ValidationAppError("Setting value exceeds maximum length of 2000 characters.")
    if key == "support_email" and value.strip():
        try:
            return normalize_email(value)
        except ValueError as exc:
            raise ValidationAppError(str(exc)) from exc
    return value


class AdminService:
    """Implements all 13 core OpenAPI v4.0.0 admin operations."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        idempotency: IdempotencyService,
        redis_control: RedisControlClient,
        encryption: EncryptionProvider,
        audit_service: AuditService | None = None,
        notifications_port: NotificationsReadPort | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._idempotency = idempotency
        self._redis_control = redis_control
        self._encryption = encryption
        self._audit = audit_service
        self._notifications_port: NotificationsReadPort = (
            notifications_port or EmptyNotificationsReadAdapter()
        )
        self._clock: Clock = clock or SystemClock()
        self._totp = TotpService(clock=self._clock)
        self._sqlite_admin_lock = asyncio.Lock()

    def _is_postgresql(self) -> bool:
        kw = getattr(self._session_factory, "kw", None)
        bind = kw.get("bind") if isinstance(kw, dict) else None
        dialect = getattr(bind, "dialect", None)
        return str(getattr(dialect, "name", "")).lower() == "postgresql"

    @asynccontextmanager
    async def _admin_guard_scope(self) -> AsyncIterator[None]:
        """Serialize last-admin mutations on SQLite; PostgreSQL uses SELECT ... FOR UPDATE."""
        if self._is_postgresql():
            yield
            return
        async with self._sqlite_admin_lock:
            yield

    async def _audit_event(
        self,
        *,
        actor_id: str,
        action: str,
        resource_type: str,
        resource_id: str | None,
        outcome: str,
        reason: str | None = None,
        metadata: dict[str, Any] | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        if self._audit is None:
            return
        await self._audit.record(
            actor_id=actor_id,
            actor_type="admin",
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome,
            reason=reason,
            metadata=metadata,
            created_at=self._clock.now(),
            session=session,
        )

    async def _verify_fresh_mfa(self, principal: Principal, code: str, *, action: str) -> None:
        async with self._session_factory() as session:
            mfa = await session.get(AdminMfaRecord, principal.user_id)
            if mfa is None or not mfa.enabled:
                await self._audit_event(
                    actor_id=principal.user_id,
                    action=action,
                    resource_type="admin_mfa",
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
                    action=action,
                    resource_type="admin_mfa",
                    resource_id=principal.user_id,
                    outcome="denied",
                    reason="invalid_or_replayed_totp",
                    session=session,
                )
                await session.commit()
            raise UnauthorizedError("Invalid or replayed MFA code.", code="MFA_INVALID")

    async def _load_active_admin_perms(
        self,
        session: AsyncSession,
    ) -> dict[str, set[str]]:
        stmt = (
            select(UserRoleRecord.user_id, RoleRecord.permissions_json)
            .join(UserRecord, UserRecord.id == UserRoleRecord.user_id)
            .join(RoleRecord, RoleRecord.id == UserRoleRecord.role_id)
            .where(UserRecord.status == "active")
            .order_by(UserRecord.id.asc(), RoleRecord.id.asc(), UserRoleRecord.id.asc())
        )
        if self._is_postgresql():
            stmt = stmt.with_for_update()
        rows = (await session.execute(stmt)).all()
        user_perms: dict[str, set[str]] = {}
        for uid, perms in rows:
            if isinstance(perms, list):
                user_perms.setdefault(str(uid), set()).update(str(p) for p in perms)
        return user_perms

    async def _load_user_role_ids_and_perms(
        self,
        session: AsyncSession,
        user_id: str,
    ) -> tuple[set[str], set[str]]:
        stmt = (
            select(RoleRecord.id, RoleRecord.permissions_json)
            .join(UserRoleRecord, UserRoleRecord.role_id == RoleRecord.id)
            .where(UserRoleRecord.user_id == user_id)
        )
        rows = (await session.execute(stmt)).all()
        role_ids: set[str] = set()
        perms: set[str] = set()
        for rid, perm_list in rows:
            role_ids.add(str(rid))
            if isinstance(perm_list, list):
                perms.update(str(p) for p in perm_list)
        return role_ids, perms

    async def _assert_not_last_admin(
        self,
        session: AsyncSession,
        *,
        target_user_id: str,
        target_new_perms: set[str],
        action_verb: str,
    ) -> None:
        active_map = await self._load_active_admin_perms(session)
        current_perms = active_map.get(target_user_id, set())
        if not current_perms:
            return

        if (
            _ROLE_ADMIN_PERMISSION in current_perms
            and _ROLE_ADMIN_PERMISSION not in target_new_perms
        ):
            remaining_role_admins = sum(
                1
                for uid, perms in active_map.items()
                if uid != target_user_id and _ROLE_ADMIN_PERMISSION in perms
            )
            if remaining_role_admins == 0:
                raise ConflictError(
                    f"Cannot {action_verb} the last admin.",
                    code="LAST_ADMIN_PROTECTED",
                )

        if not target_new_perms:
            remaining_admins = sum(
                1 for uid, perms in active_map.items() if uid != target_user_id and perms
            )
            if remaining_admins == 0:
                raise ConflictError(
                    f"Cannot {action_verb} the last admin.",
                    code="LAST_ADMIN_PROTECTED",
                )

    async def _build_masked_user(
        self,
        session: AsyncSession,
        user: UserRecord,
    ) -> AdminUser:
        identities = list(
            (
                await session.scalars(
                    select(IdentityRecord).where(IdentityRecord.user_id == user.id)
                )
            ).all()
        )
        masked_email: str | None = None
        masked_mobile: str | None = None
        for ident in identities:
            if ident.kind == "email":
                masked_email = mask_email(ident.value)
            elif ident.kind == "mobile":
                masked_mobile = mask_mobile(ident.value)

        _, perms = await self._load_user_role_ids_and_perms(session, user.id)
        status: UserStatus = "blocked" if user.status == "blocked" else "active"
        return AdminUser(
            id=user.id,
            name=user.name,
            email=masked_email,
            mobile=masked_mobile,
            status=status,
            permissions=sorted(perms),
        )

    async def _revoke_all_user_sessions(
        self,
        session: AsyncSession,
        user_id: str,
        now: datetime,
    ) -> None:
        await session.execute(
            update(SessionRecord)
            .where(SessionRecord.user_id == user_id, SessionRecord.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        user_sids = select(SessionRecord.sid).where(SessionRecord.user_id == user_id)
        await session.execute(
            update(RefreshTokenRecord)
            .where(
                RefreshTokenRecord.session_id.in_(user_sids),
                RefreshTokenRecord.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )

    # --- 1. Dashboard ---

    async def get_dashboard(self) -> Stats:
        now = self._clock.now()
        async with self._session_factory() as session:
            total_users = int((await session.scalar(select(func.count(UserRecord.id)))) or 0)
            active_sessions = int(
                (
                    await session.scalar(
                        select(func.count(SessionRecord.sid)).where(
                            SessionRecord.revoked_at.is_(None),
                            SessionRecord.idle_expires_at > now,
                            SessionRecord.absolute_expires_at > now,
                        )
                    )
                )
                or 0
            )
            return Stats(users=total_users, active_sessions=active_sessions, pending=0)

    # --- 2. Users list / 3. User detail ---

    async def list_users(
        self,
        *,
        search: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> UserPage:
        stmt: Select[Any] = select(UserRecord)
        if status is not None and status.strip():
            cleaned_status = status.strip().lower()
            if cleaned_status not in ("active", "blocked"):
                raise ValidationAppError("Invalid status filter; must be 'active' or 'blocked'.")
            stmt = stmt.where(UserRecord.status == cleaned_status)

        if search is not None and search.strip():
            pattern = f"%{_escape_like(search.strip())}%"
            identity_match = exists(
                select(1).where(
                    IdentityRecord.user_id == UserRecord.id,
                    IdentityRecord.value.ilike(pattern, escape="\\"),
                )
            )
            stmt = stmt.where(
                or_(
                    UserRecord.name.ilike(pattern, escape="\\"),
                    identity_match,
                )
            )

        paginated_stmt, effective_limit = apply_keyset_pagination(
            stmt,
            created_at_col=UserRecord.created_at,
            id_col=UserRecord.id,
            cursor=cursor,
            limit=limit,
            default_limit=DEFAULT_PAGE_LIMIT,
            max_limit=MAX_PAGE_LIMIT,
            descending=True,
        )
        async with self._session_factory() as session:
            rows = list((await session.scalars(paginated_stmt)).all())
            page_rows, next_cursor, _has_more = build_cursor_page(
                rows,
                limit=effective_limit,
                key_getter=lambda row: (row.created_at, row.id),
            )
            items = [await self._build_masked_user(session, row) for row in page_rows]
            return UserPage(items=items, next_cursor=next_cursor)

    async def get_user(self, user_id: str) -> AdminUser:
        async with self._session_factory() as session:
            user = await session.get(UserRecord, user_id)
            if user is None:
                raise NotFoundError("User not found.", code="NOT_FOUND")
            return await self._build_masked_user(session, user)

    # --- 4. Update user status ---

    async def update_user_status(
        self,
        principal: Principal,
        *,
        user_id: str,
        status: UserStatus,
        reason: str,
        idempotency_key: str | None,
    ) -> AdminUser:
        idem_key = _validate_idempotency_key(idempotency_key)
        cleaned_reason = reason.strip()
        if not cleaned_reason:
            raise ValidationAppError("Reason must be non-empty.")

        async def _execute() -> tuple[int, dict[str, Any]]:
            now = self._clock.now()
            async with self._admin_guard_scope(), self._session_factory() as session:
                user = await session.get(UserRecord, user_id)
                if user is None:
                    raise NotFoundError("User not found.", code="NOT_FOUND")
                if status == "blocked":
                    await self._assert_not_last_admin(
                        session,
                        target_user_id=user.id,
                        target_new_perms=set(),
                        action_verb="block",
                    )
                    await self._revoke_all_user_sessions(session, user.id, now)
                user.status = status
                user.updated_at = now
                await self._audit_event(
                    actor_id=principal.user_id,
                    action="admin.user_status_updated",
                    resource_type="user",
                    resource_id=user.id,
                    outcome="success",
                    reason=cleaned_reason,
                    metadata={"new_status": status},
                    session=session,
                )
                await session.commit()
                result = await self._build_masked_user(session, user)
                return 200, result.model_dump(mode="json", exclude_none=True)

        _status, payload, _replay = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_admin_users_id_status",
            key=idem_key,
            payload={"user_id": user_id, "status": status, "reason": cleaned_reason},
            handler=_execute,
        )
        return AdminUser.model_validate(payload)

    # --- 5. Update user roles (MFA + anti-replay + anti-self-promotion + last-admin) ---

    async def update_user_roles(
        self,
        principal: Principal,
        *,
        user_id: str,
        role_ids: list[str],
        code: str,
        idempotency_key: str | None,
    ) -> AdminUser:
        idem_key = _validate_idempotency_key(idempotency_key)
        normalized_role_ids = list(dict.fromkeys(r.strip() for r in role_ids if r.strip()))
        if len(normalized_role_ids) != len(dict.fromkeys(r.strip() for r in role_ids)):
            raise ValidationAppError("Role IDs must be non-empty.")

        async def _execute() -> tuple[int, dict[str, Any]]:
            # Fresh TOTP MFA verification + RFC 6238 anti-replay happens ONLY on non-replay.
            await self._verify_fresh_mfa(
                principal,
                code,
                action="admin.user_roles_mfa_check",
            )
            if user_id == principal.user_id:
                async with self._session_factory() as session:
                    await self._audit_event(
                        actor_id=principal.user_id,
                        action="admin.user_roles_updated",
                        resource_type="user",
                        resource_id=user_id,
                        outcome="denied",
                        reason="self_promotion_forbidden",
                        session=session,
                    )
                    await session.commit()
                raise ForbiddenError(
                    "Admins cannot modify their own roles.",
                    code="SELF_PROMOTION_FORBIDDEN",
                )

            now = self._clock.now()
            async with self._admin_guard_scope(), self._session_factory() as session:
                user = await session.get(UserRecord, user_id)
                if user is None:
                    raise NotFoundError("User not found.", code="NOT_FOUND")

                requested_roles: list[RoleRecord] = []
                if normalized_role_ids:
                    requested_roles = list(
                        (
                            await session.scalars(
                                select(RoleRecord).where(RoleRecord.id.in_(normalized_role_ids))
                            )
                        ).all()
                    )
                found_ids = {r.id for r in requested_roles}
                missing = [rid for rid in normalized_role_ids if rid not in found_ids]
                if missing:
                    raise ValidationAppError(
                        f"Unknown role ID(s): {', '.join(missing)}.",
                        code="INVALID_ROLE_ID",
                    )

                new_perms: set[str] = set()
                for role in requested_roles:
                    if isinstance(role.permissions_json, list):
                        new_perms.update(str(p) for p in role.permissions_json)

                await self._assert_not_last_admin(
                    session,
                    target_user_id=user.id,
                    target_new_perms=new_perms,
                    action_verb="remove",
                )

                await session.execute(
                    delete(UserRoleRecord).where(UserRoleRecord.user_id == user.id)
                )
                for rid in normalized_role_ids:
                    session.add(
                        UserRoleRecord(
                            id=uuid.uuid4().hex,
                            user_id=user.id,
                            role_id=rid,
                            assigned_at=now,
                        )
                    )
                await self._audit_event(
                    actor_id=principal.user_id,
                    action="admin.user_roles_updated",
                    resource_type="user",
                    resource_id=user.id,
                    outcome="success",
                    metadata={"role_count": str(len(normalized_role_ids))},
                    session=session,
                )
                await session.commit()
                result = await self._build_masked_user(session, user)
                return 200, result.model_dump(mode="json", exclude_none=True)

        _status, payload, _replay = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_admin_users_id_roles",
            key=idem_key,
            payload={"user_id": user_id, "role_ids": role_ids, "code": code},
            handler=_execute,
        )
        return AdminUser.model_validate(payload)

    # --- 6. Revoke user sessions ---

    async def revoke_user_sessions(
        self,
        principal: Principal,
        *,
        user_id: str,
        idempotency_key: str | None,
    ) -> Ok:
        idem_key = _validate_idempotency_key(idempotency_key)

        async def _execute() -> tuple[int, dict[str, Any]]:
            now = self._clock.now()
            async with self._session_factory() as session:
                user = await session.get(UserRecord, user_id)
                if user is None:
                    raise NotFoundError("User not found.", code="NOT_FOUND")
                await self._revoke_all_user_sessions(session, user.id, now)
                await self._audit_event(
                    actor_id=principal.user_id,
                    action="admin.user_sessions_revoked",
                    resource_type="user",
                    resource_id=user.id,
                    outcome="success",
                    session=session,
                )
                await session.commit()
                return 200, Ok(ok=True).model_dump(mode="json")

        _status, payload, _replay = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_admin_users_id_revoke",
            key=idem_key,
            payload={"user_id": user_id},
            handler=_execute,
        )
        return Ok.model_validate(payload)

    # --- 7. List roles (strong ETag) / 8. Create role / 9. Update role ---

    async def list_roles(self) -> tuple[list[Role], str]:
        async with self._session_factory() as session:
            rows = list(
                (await session.scalars(select(RoleRecord).order_by(RoleRecord.name.asc()))).all()
            )
            total_version = sum(int(r.version) for r in rows)
            items = [
                Role(
                    id=r.id,
                    name=r.name,
                    permissions=sorted(str(p) for p in (r.permissions_json or [])),
                )
                for r in rows
            ]
            return items, f'"{total_version}"'

    async def create_role(
        self,
        principal: Principal,
        *,
        name: str,
        permissions: list[str],
        idempotency_key: str | None,
        mfa_code: str | None = None,
    ) -> tuple[Role, str]:
        idem_key = _validate_idempotency_key(idempotency_key)
        cleaned_name = _validate_role_name(name)
        valid_perms = _validate_permissions(permissions)
        if not set(valid_perms) <= set(principal.permissions):
            async with self._session_factory() as session:
                await self._audit_event(
                    actor_id=principal.user_id,
                    action="admin.role_created",
                    resource_type="role",
                    resource_id=None,
                    outcome="denied",
                    reason="privilege_escalation_forbidden",
                    metadata={"role_name": cleaned_name},
                    session=session,
                )
                await session.commit()
            raise ForbiddenError(
                "Cannot grant permissions outside the caller's own permissions.",
                code="PRIVILEGE_ESCALATION_FORBIDDEN",
            )

        async def _execute() -> tuple[int, dict[str, Any]]:
            if mfa_code is not None:
                await self._verify_fresh_mfa(
                    principal,
                    mfa_code,
                    action="admin.role_create_mfa_check",
                )
            now = self._clock.now()
            async with self._session_factory() as session:
                existing = await session.scalar(
                    select(RoleRecord).where(RoleRecord.name == cleaned_name)
                )
                if existing is not None:
                    raise ConflictError(
                        f"Role '{cleaned_name}' already exists.",
                        code="ROLE_NAME_CONFLICT",
                    )
                role = RoleRecord(
                    id=uuid.uuid4().hex,
                    name=cleaned_name,
                    description="",
                    permissions_json=valid_perms,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(role)
                await self._audit_event(
                    actor_id=principal.user_id,
                    action="admin.role_created",
                    resource_type="role",
                    resource_id=role.id,
                    outcome="success",
                    metadata={"role_name": cleaned_name, "perm_count": str(len(valid_perms))},
                    session=session,
                )
                try:
                    await session.commit()
                except IntegrityError as exc:
                    await session.rollback()
                    raise ConflictError(
                        f"Role '{cleaned_name}' already exists.",
                        code="ROLE_NAME_CONFLICT",
                    ) from exc
                body = Role(id=role.id, name=role.name, permissions=valid_perms).model_dump(
                    mode="json"
                )
                return 201, {"role": body, "version": int(role.version)}

        idem_payload: dict[str, Any] = {"name": cleaned_name, "permissions": valid_perms}
        if mfa_code is not None:
            idem_payload["mfa_code"] = mfa_code
        _status, envelope, _replay = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_admin_roles",
            key=idem_key,
            payload=idem_payload,
            handler=_execute,
        )
        assert isinstance(envelope, dict)
        role_model = Role.model_validate(envelope["role"])
        version = int(envelope["version"])
        return role_model, f'"{version}"'

    async def _assert_role_update_keeps_admin(
        self,
        session: AsyncSession,
        *,
        role: RoleRecord,
        new_perms: set[str],
    ) -> None:
        old_perms = {str(p) for p in (role.permissions_json or [])}
        loses_role_admin = (
            _ROLE_ADMIN_PERMISSION in old_perms and _ROLE_ADMIN_PERMISSION not in new_perms
        )
        loses_all_perms = bool(old_perms) and not new_perms
        if not loses_role_admin and not loses_all_perms:
            return

        stmt = (
            select(UserRoleRecord.user_id, RoleRecord.id, RoleRecord.permissions_json)
            .join(UserRecord, UserRecord.id == UserRoleRecord.user_id)
            .join(RoleRecord, RoleRecord.id == UserRoleRecord.role_id)
            .where(UserRecord.status == "active")
            .order_by(UserRecord.id.asc(), RoleRecord.id.asc(), UserRoleRecord.id.asc())
        )
        if self._is_postgresql():
            stmt = stmt.with_for_update()
        rows = (await session.execute(stmt)).all()
        before_by_user: dict[str, set[str]] = {}
        after_by_user: dict[str, set[str]] = {}
        for uid, rid, perms in rows:
            uid_s = str(uid)
            perm_set = {str(p) for p in perms} if isinstance(perms, list) else set()
            before_by_user.setdefault(uid_s, set()).update(perm_set)
            effective = new_perms if str(rid) == role.id else perm_set
            after_by_user.setdefault(uid_s, set()).update(effective)

        if loses_role_admin:
            had_any = any(_ROLE_ADMIN_PERMISSION in p for p in before_by_user.values())
            still_has = any(_ROLE_ADMIN_PERMISSION in p for p in after_by_user.values())
            if had_any and not still_has:
                raise ConflictError(
                    "Cannot remove role-management permission from the last admin.",
                    code="LAST_ADMIN_PROTECTED",
                )
        if loses_all_perms:
            had_any = any(bool(p) for p in before_by_user.values())
            still_has = any(bool(p) for p in after_by_user.values())
            if had_any and not still_has:
                raise ConflictError(
                    "Cannot strip all permissions from the last admin.",
                    code="LAST_ADMIN_PROTECTED",
                )

    async def update_role(
        self,
        principal: Principal,
        *,
        role_id: str,
        name: str,
        permissions: list[str],
        mfa_code: str | None = None,
    ) -> tuple[Role, str]:
        cleaned_name = _validate_role_name(name)
        valid_perms = _validate_permissions(permissions)
        if not set(valid_perms) <= set(principal.permissions):
            async with self._session_factory() as session:
                await self._audit_event(
                    actor_id=principal.user_id,
                    action="admin.role_updated",
                    resource_type="role",
                    resource_id=role_id,
                    outcome="denied",
                    reason="privilege_escalation_forbidden",
                    metadata={"role_name": cleaned_name},
                    session=session,
                )
                await session.commit()
            raise ForbiddenError(
                "Cannot grant permissions outside the caller's own permissions.",
                code="PRIVILEGE_ESCALATION_FORBIDDEN",
            )
        if mfa_code is not None:
            await self._verify_fresh_mfa(
                principal,
                mfa_code,
                action="admin.role_update_mfa_check",
            )
        now = self._clock.now()
        async with self._admin_guard_scope(), self._session_factory() as session:
            role = await session.get(RoleRecord, role_id)
            if role is None:
                raise NotFoundError("Role not found.", code="NOT_FOUND")
            assigned_to_self = await session.scalar(
                select(UserRoleRecord.id).where(
                    UserRoleRecord.user_id == principal.user_id,
                    UserRoleRecord.role_id == role_id,
                )
            )
            if assigned_to_self is not None:
                await self._audit_event(
                    actor_id=principal.user_id,
                    action="admin.role_updated",
                    resource_type="role",
                    resource_id=role_id,
                    outcome="denied",
                    reason="self_role_modification_forbidden",
                    session=session,
                )
                await session.commit()
                raise ForbiddenError(
                    "Admins cannot modify a role assigned to themselves.",
                    code="SELF_ROLE_MODIFICATION_FORBIDDEN",
                )
            conflict = await session.scalar(
                select(RoleRecord).where(RoleRecord.name == cleaned_name, RoleRecord.id != role_id)
            )
            if conflict is not None:
                raise ConflictError(
                    f"Role '{cleaned_name}' already exists.",
                    code="ROLE_NAME_CONFLICT",
                )
            await self._assert_role_update_keeps_admin(
                session,
                role=role,
                new_perms=set(valid_perms),
            )
            expected_version = int(role.version)
            new_version = expected_version + 1
            result = await session.execute(
                update(RoleRecord)
                .where(RoleRecord.id == role_id, RoleRecord.version == expected_version)
                .values(
                    name=cleaned_name,
                    permissions_json=valid_perms,
                    version=new_version,
                    updated_at=now,
                )
            )
            if (getattr(result, "rowcount", 0) or 0) != 1:
                await session.rollback()
                raise ConflictError(
                    "Role was modified concurrently. Retry the update.",
                    code="ROLE_VERSION_CONFLICT",
                )
            await self._audit_event(
                actor_id=principal.user_id,
                action="admin.role_updated",
                resource_type="role",
                resource_id=role_id,
                outcome="success",
                metadata={
                    "old_version": str(expected_version),
                    "new_version": str(new_version),
                },
                session=session,
            )
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError(
                    f"Role '{cleaned_name}' already exists.",
                    code="ROLE_NAME_CONFLICT",
                ) from exc
            return Role(id=role_id, name=cleaned_name, permissions=valid_perms), f'"{new_version}"'

    # --- 10. Get settings (strong ETag) / 11. Update setting (replay before If-Match + MFA) ---

    async def list_settings(self) -> tuple[list[Setting], str]:
        async with self._session_factory() as session:
            rows = list(
                (
                    await session.scalars(
                        select(AppSettingRecord).order_by(AppSettingRecord.key.asc())
                    )
                ).all()
            )
            total_version = sum(int(r.version) for r in rows)
            items = [
                Setting(
                    key=r.key,
                    value=str((r.value_json or {}).get("value", "")),
                    version=int(r.version),
                )
                for r in rows
                if r.key in ALLOWED_PUBLIC_SETTINGS
            ]
            return items, f'"{total_version}"'

    async def update_setting(
        self,
        principal: Principal,
        *,
        key: str,
        value: str,
        code: str,
        idempotency_key: str | None,
        if_match: str | None,
    ) -> tuple[Setting, str]:
        idem_key = _validate_idempotency_key(idempotency_key)
        normalized_key = key.strip()
        expected_version_holder: list[int] = []

        async def _check_precondition() -> None:
            # SC-12: runs ONLY on non-replay requests, BEFORE mutating state or claiming TOTP.
            expected = _parse_strong_etag(if_match)
            if normalized_key not in ALLOWED_PUBLIC_SETTINGS:
                raise ForbiddenError(
                    f"Setting key '{normalized_key}' is not editable.",
                    code="SETTING_KEY_FORBIDDEN",
                )
            async with self._session_factory() as session:
                current = await session.get(AppSettingRecord, normalized_key)
                current_version = int(current.version) if current is not None else 0
            if expected != current_version:
                raise AppError(
                    f"Stale ETag for setting '{normalized_key}': "
                    f"expected {current_version}, got {expected}.",
                    status_code=412,
                    code="PRECONDITION_FAILED",
                )
            expected_version_holder.append(expected)

        async def _execute() -> tuple[int, dict[str, Any]]:
            validated_value = _validate_setting_value(normalized_key, value)
            await self._verify_fresh_mfa(
                principal,
                code,
                action="admin.setting_mfa_check",
            )
            expected_version = expected_version_holder[0]
            new_version = expected_version + 1
            now = self._clock.now()
            async with self._session_factory() as session:
                if expected_version == 0:
                    record = AppSettingRecord(
                        key=normalized_key,
                        value_json={"value": validated_value},
                        version=1,
                        updated_by=principal.user_id,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(record)
                    try:
                        await session.flush()
                    except IntegrityError as exc:
                        await session.rollback()
                        raise AppError(
                            f"Concurrent update for setting '{normalized_key}'.",
                            status_code=412,
                            code="PRECONDITION_FAILED",
                        ) from exc
                else:
                    result = await session.execute(
                        update(AppSettingRecord)
                        .where(
                            AppSettingRecord.key == normalized_key,
                            AppSettingRecord.version == expected_version,
                        )
                        .values(
                            value_json={"value": validated_value},
                            version=new_version,
                            updated_by=principal.user_id,
                            updated_at=now,
                        )
                    )
                    if (getattr(result, "rowcount", 0) or 0) != 1:
                        await session.rollback()
                        raise AppError(
                            f"Stale ETag for setting '{normalized_key}'.",
                            status_code=412,
                            code="PRECONDITION_FAILED",
                        )

                await self._audit_event(
                    actor_id=principal.user_id,
                    action="admin.setting_updated",
                    resource_type="setting",
                    resource_id=normalized_key,
                    outcome="success",
                    metadata={
                        "old_version": str(expected_version),
                        "new_version": str(new_version),
                    },
                    session=session,
                )
                await session.commit()
                setting = Setting(key=normalized_key, value=validated_value, version=new_version)
                return 200, setting.model_dump(mode="json")

        _status, payload, _replay = await self._idempotency.execute_with_idempotency(
            principal=principal.user_id,
            operation="post_admin_settings_key",
            key=idem_key,
            payload={"key": normalized_key, "value": value, "code": code},
            handler=_execute,
            version_check=_check_precondition,
        )
        setting_model = Setting.model_validate(payload)
        return setting_model, f'"{setting_model.version}"'

    # --- 12. Audit log list ---

    async def list_audit(
        self,
        *,
        search: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> AuditPage:
        stmt: Select[Any] = select(AuditLogRecord)
        if status is not None and status.strip():
            stmt = stmt.where(AuditLogRecord.outcome == status.strip())
        if search is not None and search.strip():
            pattern = f"%{_escape_like(search.strip())}%"
            stmt = stmt.where(
                or_(
                    AuditLogRecord.action.ilike(pattern, escape="\\"),
                    AuditLogRecord.resource_type.ilike(pattern, escape="\\"),
                    AuditLogRecord.resource_id.ilike(pattern, escape="\\"),
                    AuditLogRecord.actor_id.ilike(pattern, escape="\\"),
                )
            )

        paginated_stmt, effective_limit = apply_keyset_pagination(
            stmt,
            created_at_col=AuditLogRecord.created_at,
            id_col=AuditLogRecord.id,
            cursor=cursor,
            limit=limit,
            default_limit=DEFAULT_PAGE_LIMIT,
            max_limit=MAX_PAGE_LIMIT,
            descending=True,
        )
        async with self._session_factory() as session:
            rows = list((await session.scalars(paginated_stmt)).all())

        page_rows, next_cursor, _has_more = build_cursor_page(
            rows,
            limit=effective_limit,
            key_getter=lambda row: (row.created_at, str(row.id)),
        )
        items: list[Audit] = []
        for row in page_rows:
            raw_target = (
                f"{row.resource_type}:{row.resource_id}" if row.resource_id else row.resource_type
            )
            items.append(
                Audit(
                    id=str(row.id),
                    actor=_sanitize_audit_text(row.actor_id or row.actor_type),
                    action=_sanitize_audit_text(row.action),
                    target=_sanitize_audit_text(raw_target),
                    created_at=ensure_utc(row.created_at),
                    request_id=row.request_id,
                )
            )
        return AuditPage(items=items, next_cursor=next_cursor)

    # --- 13. Notifications log list (port-backed with empty default per SC-07) ---

    async def list_notifications(
        self,
        *,
        search: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> NoticePage:
        effective_limit = clamp_limit(
            limit, default=DEFAULT_PAGE_LIMIT, max_limit=MAX_PAGE_LIMIT
        )
        raw_page = await self._notifications_port.list_notifications(
            channel=None,
            limit=effective_limit,
            cursor=cursor,
        )
        raw_items = raw_page.get("items", []) if isinstance(raw_page, dict) else []
        filtered: list[Notice] = []
        needle = search.strip().lower() if search and search.strip() else None
        status_filter = status.strip().lower() if status and status.strip() else None
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            raw_ts = entry["created_at"]
            created_at = (
                ensure_utc(raw_ts)
                if isinstance(raw_ts, datetime)
                else ensure_utc(datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00")))
            )
            item = Notice(
                id=str(entry["id"]),
                channel=str(entry["channel"]),
                status=str(entry["status"]),
                created_at=created_at,
            )
            if status_filter and item.status.lower() != status_filter:
                continue
            if needle and needle not in item.id.lower() and needle not in item.channel.lower():
                continue
            filtered.append(item)
            if len(filtered) >= effective_limit:
                break
        next_cursor = raw_page.get("next_cursor") if isinstance(raw_page, dict) else None
        return NoticePage(
            items=filtered,
            next_cursor=str(next_cursor) if next_cursor else None,
        )
