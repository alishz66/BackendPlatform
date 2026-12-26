"""Full authentication, session, refresh-rotation, OTP, and admin MFA lifecycle service."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta
from typing import Any

import jwt
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from audit.service import AuditService
from authorization.roles import permissions_for_roles
from cache.clients import RedisControlClient
from identity.config import (
    EmailActionDeliveryPort,
    IdentityConfig,
    NoopEmailActionDeliveryAdapter,
    NoopOtpDeliveryAdapter,
    OtpDeliveryPort,
)
from identity.models import (
    ActionTokenRecord,
    AdminMfaRecord,
    CredentialRecord,
    IdentityRecord,
    OtpAuditMetaRecord,
    RefreshTokenRecord,
    RoleRecord,
    SessionRecord,
    UserRecord,
    UserRoleRecord,
)
from identity.schemas import (
    ChallengeResponse,
    CsrfResponse,
    MfaResponse,
    NativeTokenResponse,
    ReauthResponse,
    SessionResponse,
    TokenResponse,
    UserResponse,
)
from platform_access.policy import Principal, ServicePrincipal
from platform_core.clock import Clock, SystemClock
from platform_core.errors import (
    AppError,
    ForbiddenError,
    NotFoundError,
    UnauthorizedError,
    ValidationAppError,
)
from platform_core.ports import EncryptionProvider
from platform_identity.jwt_keys import (
    ALLOWED_JWT_CLAIMS,
    JWT_ALGORITHM,
    InvalidTokenError,
    JwtKeyManager,
    _inspect_and_validate_header,
)
from platform_identity.normalize import (
    mask_email,
    mask_mobile,
    normalize_email,
    normalize_identifier,
    normalize_iranian_mobile,
)
from platform_identity.otp import OtpManager
from platform_identity.passwords import (
    PasswordHasherService,
    PasswordPolicyError,
    validate_password_policy,
)
from platform_identity.tokens import TokenManager, hmac_sha256_hex
from platform_identity.totp import TotpEnrollmentResult, TotpService, build_cli_totp_enrollment
from security.csrf import CSRFProtector

_SERVICE_ALLOWED_CLAIMS: frozenset[str] = ALLOWED_JWT_CLAIMS | {"scopes", "scope"}
_MFA_TICKET_MAX_ATTEMPTS = 5


def _extract_service_permissions(claims: dict[str, Any]) -> frozenset[str]:
    """Extract verified scope strings from service JWT `scopes` list or `scope` string."""
    perms: set[str] = set()
    if "scopes" in claims:
        raw_scopes = claims["scopes"]
        if not isinstance(raw_scopes, list) or not all(
            isinstance(item, str) for item in raw_scopes
        ):
            raise UnauthorizedError("Invalid service token scopes claim.", code="TOKEN_INVALID")
        perms.update(item.strip() for item in raw_scopes if item.strip())
    if "scope" in claims:
        raw_scope = claims["scope"]
        if not isinstance(raw_scope, str):
            raise UnauthorizedError("Invalid service token scope claim.", code="TOKEN_INVALID")
        perms.update(item for item in raw_scope.split() if item)
    return frozenset(perms)


class TooManyRequestsError(AppError):
    """HTTP 429 error carrying Retry-After."""

    status_code = 429
    code = "RATE_LIMITED"


class IdentityService:
    """Implements all 27 core auth/session flows plus AccessResolver protocol."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        redis_control: RedisControlClient,
        jwt_keys: JwtKeyManager,
        token_manager: TokenManager,
        csrf_protector: CSRFProtector,
        password_hasher: PasswordHasherService,
        encryption: EncryptionProvider,
        hmac_secret: bytes | str,
        config: IdentityConfig | None = None,
        clock: Clock | None = None,
        audit_service: AuditService | None = None,
        otp_delivery: OtpDeliveryPort | None = None,
        email_delivery: EmailActionDeliveryPort | None = None,
        dialect_name: str = "sqlite",
    ) -> None:
        self.config = config or IdentityConfig()
        self._session_factory = session_factory
        self._redis_control = redis_control
        self._jwt_keys = jwt_keys
        self._tokens = token_manager
        self._csrf = csrf_protector
        self._passwords = password_hasher
        self._encryption = encryption
        secret_bytes = hmac_secret.encode("utf-8") if isinstance(hmac_secret, str) else hmac_secret
        if not secret_bytes:
            raise ValueError("hmac_secret must be non-empty.")
        self._hmac_secret = secret_bytes
        self._clock: Clock = clock or SystemClock()
        self._audit = audit_service
        self._otp_delivery: OtpDeliveryPort = otp_delivery or NoopOtpDeliveryAdapter()
        self._email_delivery: EmailActionDeliveryPort = (
            email_delivery or NoopEmailActionDeliveryAdapter()
        )
        self._otp_manager = OtpManager(
            hmac_secret=secret_bytes,
            ttl_seconds=self.config.otp_ttl_seconds,
            max_attempts=self.config.otp_max_attempts,
            cooldown_seconds=self.config.otp_cooldown_seconds,
        )
        self._totp = TotpService(clock=self._clock)
        self._dialect_name = dialect_name.lower()
        # SQLite lacks row-level FOR UPDATE; serialize rotation per service instance.
        self._sqlite_refresh_lock = asyncio.Lock()

    async def _audit_event(
        self,
        *,
        actor_id: str | None,
        actor_type: str,
        action: str,
        resource_type: str,
        resource_id: str | None,
        outcome: str,
        reason: str | None = None,
        metadata: dict[str, str] | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        if self._audit is None:
            return
        await self._audit.record(
            actor_id=actor_id,
            actor_type=actor_type,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome,
            reason=reason,
            metadata=metadata,
            created_at=self._clock.now(),
            session=session,
        )

    def _safe_normalize_identifier(self, identifier: str) -> tuple[str, str] | None:
        try:
            return normalize_identifier(identifier)
        except ValueError:
            return None

    async def _load_user_permissions(
        self, session: AsyncSession, user_id: str
    ) -> tuple[frozenset[str], frozenset[str]]:
        stmt = (
            select(RoleRecord.name, RoleRecord.permissions_json)
            .join(UserRoleRecord, UserRoleRecord.role_id == RoleRecord.id)
            .where(UserRoleRecord.user_id == user_id)
        )
        rows = (await session.execute(stmt)).all()
        role_names: set[str] = set()
        perms: set[str] = set()
        for role_name, perm_list in rows:
            role_names.add(str(role_name))
            if isinstance(perm_list, list):
                perms.update(str(p) for p in perm_list)
        if not perms and role_names:
            perms.update(permissions_for_roles(role_names))
        return frozenset(role_names), frozenset(perms)

    async def _build_user_response(
        self,
        session: AsyncSession,
        user: UserRecord,
        *,
        include_permissions: bool,
    ) -> UserResponse:
        identities = list(
            (
                await session.scalars(
                    select(IdentityRecord).where(IdentityRecord.user_id == user.id)
                )
            ).all()
        )
        email: str | None = None
        mobile: str | None = None
        for ident in identities:
            if ident.kind == "email":
                email = ident.value
            elif ident.kind == "mobile":
                mobile = ident.value
        perms: list[str] = []
        if include_permissions:
            _, perm_set = await self._load_user_permissions(session, user.id)
            perms = sorted(perm_set)
        return UserResponse(
            id=user.id,
            name=user.name,
            email=email,
            mobile=mobile,
            status="blocked" if user.status == "blocked" else "active",
            permissions=perms,
        )

    async def _create_session_and_refresh(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        audience: str,
        device_label: str,
        admin: bool,
    ) -> tuple[SessionRecord, str, str, int]:
        now = self._clock.now()
        idle_ttl = (
            self.config.admin_idle_ttl_seconds if admin else self.config.client_idle_ttl_seconds
        )
        abs_ttl = (
            self.config.admin_absolute_ttl_seconds
            if admin
            else self.config.client_absolute_ttl_seconds
        )
        access_ttl = (
            self.config.admin_access_ttl_seconds if admin else self.config.access_ttl_seconds
        )
        sid = uuid.uuid4().hex
        family_id = uuid.uuid4().hex
        sess = SessionRecord(
            sid=sid,
            user_id=user_id,
            audience=audience,
            family_id=family_id,
            device_label=device_label[:128] if device_label else "web",
            idle_expires_at=now + timedelta(seconds=idle_ttl),
            absolute_expires_at=now + timedelta(seconds=abs_ttl),
            revoked_at=None,
            created_at=now,
        )
        raw_refresh, refresh_digest = self._tokens.issue_refresh_token()
        rt = RefreshTokenRecord(
            id=uuid.uuid4().hex,
            session_id=sid,
            family_id=family_id,
            digest=refresh_digest,
            parent_id=None,
            used_at=None,
            replaced_by_id=None,
            revoked_at=None,
            expires_at=min(sess.idle_expires_at, sess.absolute_expires_at),
            created_at=now,
        )
        session.add(sess)
        await session.flush()
        session.add(rt)
        access_token, _ = self._jwt_keys.issue_access_token(
            sub=user_id,
            sid=sid,
            audience=audience,
            ttl_seconds=access_ttl,
            typ="access",
        )
        return sess, access_token, raw_refresh, access_ttl

    async def _revoke_family(
        self,
        session: AsyncSession,
        family_id: str,
        now: datetime,
    ) -> None:
        await session.execute(
            update(SessionRecord)
            .where(SessionRecord.family_id == family_id, SessionRecord.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await session.execute(
            update(RefreshTokenRecord)
            .where(
                RefreshTokenRecord.family_id == family_id,
                RefreshTokenRecord.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )

    async def _revoke_all_user_sessions(
        self, session: AsyncSession, user_id: str, now: datetime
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

    async def _issue_action_token(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        purpose: str,
        ttl_seconds: int,
    ) -> str:
        raw, digest = self._tokens.issue_action_token(purpose)
        now = self._clock.now()
        session.add(
            ActionTokenRecord(
                id=uuid.uuid4().hex,
                user_id=user_id,
                purpose=purpose,
                digest=digest,
                expires_at=now + timedelta(seconds=ttl_seconds),
                used_at=None,
                created_at=now,
            )
        )
        return raw

    async def _consume_action_token(
        self,
        session: AsyncSession,
        *,
        purpose: str,
        raw_token: str,
        expected_user_id: str | None = None,
    ) -> ActionTokenRecord | None:
        digest = self._tokens.digest_action_token(purpose, raw_token)
        now = self._clock.now()
        conditions = [
            ActionTokenRecord.purpose == purpose,
            ActionTokenRecord.digest == digest,
            ActionTokenRecord.used_at.is_(None),
            ActionTokenRecord.expires_at > now,
        ]
        if expected_user_id is not None:
            conditions.append(ActionTokenRecord.user_id == expected_user_id)
        result = await session.execute(
            update(ActionTokenRecord)
            .where(*conditions)
            .values(used_at=now)
            .returning(ActionTokenRecord)
        )
        return result.scalar_one_or_none()

    # --- AccessResolver protocol implementation ---

    async def authenticate_access_token(
        self,
        token: str,
        *,
        admin: bool = False,
    ) -> Principal:
        expected_aud = self.config.admin_audience if admin else self.config.client_audience
        try:
            claims = self._jwt_keys.verify_access_token(
                token,
                expected_audience=expected_aud,
                expected_typ="access",
            )
        except InvalidTokenError as exc:
            raise UnauthorizedError(str(exc), code=exc.code) from exc

        user_id = str(claims["sub"])
        sid = str(claims["sid"])
        now = self._clock.now()
        async with self._session_factory() as session:
            sess = await session.get(SessionRecord, sid)
            if (
                sess is None
                or sess.user_id != user_id
                or sess.audience != expected_aud
                or sess.revoked_at is not None
                or sess.idle_expires_at <= now
                or sess.absolute_expires_at <= now
            ):
                raise UnauthorizedError("Session is expired or revoked.", code="SESSION_REVOKED")
            user = await session.get(UserRecord, user_id)
            if user is None or user.status != "active":
                raise UnauthorizedError("Account is inactive or blocked.", code="UNAUTHORIZED")
            role_names, perms = await self._load_user_permissions(session, user_id)
            if admin and not perms:
                raise ForbiddenError("Admin privileges required.", code="FORBIDDEN")
            return Principal(
                user_id=user_id,
                session_id=sid,
                audience=expected_aud,
                is_admin_session=admin,
                permissions=perms if admin else frozenset(),
                roles=role_names,
            )

    def _verify_service_jwt_claims(self, token: str) -> dict[str, Any]:
        """Verify RS256 service token headers, key ring, aud, typ, and allowlisted claims."""
        kid = _inspect_and_validate_header(token)
        entry = self._jwt_keys._keys.get(kid)
        if entry is None:
            raise InvalidTokenError("Unknown JWT signing key.", code="TOKEN_INVALID")
        now = self._jwt_keys._clock.now()
        if entry.retire_after is not None and now >= entry.retire_after:
            raise InvalidTokenError("JWT signing key has retired.", code="TOKEN_EXPIRED")

        try:
            payload = jwt.decode(
                token,
                entry.public_key_pem,
                algorithms=[JWT_ALGORITHM],
                audience=self.config.service_audience,
                issuer=self._jwt_keys.issuer,
                leeway=self._jwt_keys.clock_skew_seconds,
                options={
                    "require": ["sub", "sid", "jti", "iss", "aud", "iat", "nbf", "exp", "typ"],
                    "verify_signature": True,
                    "verify_exp": False,
                    "verify_nbf": False,
                    "verify_iat": False,
                    "verify_aud": True,
                    "verify_iss": True,
                },
            )
        except jwt.InvalidAudienceError as exc:
            raise InvalidTokenError("Invalid JWT audience.", code="TOKEN_INVALID") from exc
        except jwt.InvalidIssuerError as exc:
            raise InvalidTokenError("Invalid JWT issuer.", code="TOKEN_INVALID") from exc
        except jwt.PyJWTError as exc:
            raise InvalidTokenError("JWT verification failed.", code="TOKEN_INVALID") from exc

        now_ts = int(now.timestamp())
        exp_ts = int(payload["exp"])
        nbf_ts = int(payload["nbf"])
        if now_ts > exp_ts + self._jwt_keys.clock_skew_seconds:
            raise InvalidTokenError("JWT has expired.", code="TOKEN_EXPIRED")
        if now_ts < nbf_ts - self._jwt_keys.clock_skew_seconds:
            raise InvalidTokenError("JWT is not yet valid.", code="TOKEN_INVALID")

        if payload.get("typ") != "service":
            raise InvalidTokenError("Unexpected JWT token type.", code="TOKEN_INVALID")

        extra_claims = set(payload.keys()) - _SERVICE_ALLOWED_CLAIMS
        if extra_claims:
            raise InvalidTokenError("Unexpected claims present in JWT.", code="TOKEN_INVALID")

        return payload

    async def authenticate_service_token(self, token: str) -> ServicePrincipal:
        try:
            claims = self._verify_service_jwt_claims(token)
        except InvalidTokenError as exc:
            raise UnauthorizedError(str(exc), code=exc.code) from exc
        raw_sub = claims["sub"]
        raw_sid = claims["sid"]
        if not isinstance(raw_sub, str) or not raw_sub.strip():
            raise UnauthorizedError("Invalid service token subject.", code="TOKEN_INVALID")
        if not isinstance(raw_sid, str) or not raw_sid.strip():
            raise UnauthorizedError("Invalid service token session.", code="TOKEN_INVALID")
        permissions = _extract_service_permissions(claims)
        return ServicePrincipal(
            service_id=raw_sub,
            session_id=raw_sid,
            audience=self.config.service_audience,
            permissions=permissions,
        )

    async def resolve_refresh_cookie_session(
        self,
        raw_token: str,
        *,
        admin: bool = False,
        allow_used: bool = True,
    ) -> str:
        digest = self._tokens.digest_refresh_token(raw_token)
        expected_aud = self.config.admin_audience if admin else self.config.client_audience
        now = self._clock.now()
        async with self._session_factory() as session:
            rt = await session.scalar(
                select(RefreshTokenRecord).where(RefreshTokenRecord.digest == digest)
            )
            if rt is None:
                raise UnauthorizedError("Invalid refresh token.", code="UNAUTHORIZED")
            sess = await session.get(SessionRecord, rt.session_id)
            if sess is None or sess.audience != expected_aud:
                raise UnauthorizedError("Invalid refresh session.", code="UNAUTHORIZED")
            if not allow_used and (
                rt.used_at is not None
                or rt.revoked_at is not None
                or sess.revoked_at is not None
                or rt.expires_at <= now
                or sess.idle_expires_at <= now
                or sess.absolute_expires_at <= now
            ):
                raise UnauthorizedError("Refresh session is not active.", code="UNAUTHORIZED")
            return sess.sid

    def verify_csrf_for_session(self, session_id: str, csrf_token: str | None) -> None:
        self._csrf.require(session_id, csrf_token)

    def issue_csrf(self, session_id: str) -> CsrfResponse:
        return CsrfResponse(csrf_token=self._csrf.issue(session_id))

    # --- Refresh rotation & logout ---

    async def _rotate_refresh_locked(
        self,
        raw_token: str,
        *,
        expected_audience: str,
        admin: bool,
    ) -> tuple[str, str, int]:
        digest = self._tokens.digest_refresh_token(raw_token)
        now = self._clock.now()
        reuse_detected = False
        reused_user_id: str | None = None
        reused_family_id: str | None = None

        async with self._session_factory() as session:
            stmt = select(RefreshTokenRecord).where(RefreshTokenRecord.digest == digest)
            if self._dialect_name == "postgresql":
                stmt = stmt.with_for_update()
            rt = await session.scalar(stmt)
            if rt is None:
                raise UnauthorizedError("Invalid refresh token.", code="UNAUTHORIZED")

            sess_stmt = select(SessionRecord).where(SessionRecord.sid == rt.session_id)
            if self._dialect_name == "postgresql":
                sess_stmt = sess_stmt.with_for_update()
            sess = await session.scalar(sess_stmt)
            if sess is None or sess.audience != expected_audience:
                raise UnauthorizedError("Invalid refresh token.", code="UNAUTHORIZED")

            if rt.used_at is not None:
                # CRITICAL INVARIANT: commit full session-family revocation BEFORE raising 401.
                await self._revoke_family(session, rt.family_id, now)
                await self._audit_event(
                    actor_id=sess.user_id,
                    actor_type="admin" if admin else "user",
                    action="auth.refresh_reused",
                    resource_type="session",
                    resource_id=sess.sid,
                    outcome="denied",
                    reason="refresh_token_reuse_detected",
                    metadata={"family_id": rt.family_id},
                    session=session,
                )
                await session.commit()
                reuse_detected = True
                reused_user_id = sess.user_id
                reused_family_id = rt.family_id
            else:
                if rt.revoked_at is not None or sess.revoked_at is not None:
                    raise UnauthorizedError("Session has been revoked.", code="SESSION_REVOKED")
                if (
                    rt.expires_at <= now
                    or sess.idle_expires_at <= now
                    or sess.absolute_expires_at <= now
                ):
                    raise UnauthorizedError("Refresh token expired.", code="TOKEN_EXPIRED")

                user = await session.get(UserRecord, sess.user_id)
                if user is None or user.status != "active":
                    await self._revoke_family(session, rt.family_id, now)
                    await session.commit()
                    raise UnauthorizedError("Account is inactive or blocked.", code="UNAUTHORIZED")
                if admin:
                    _, perms = await self._load_user_permissions(session, user.id)
                    if not perms:
                        await self._revoke_family(session, rt.family_id, now)
                        await session.commit()
                        raise ForbiddenError("Admin privileges required.", code="FORBIDDEN")

                idle_ttl = (
                    self.config.admin_idle_ttl_seconds
                    if admin
                    else self.config.client_idle_ttl_seconds
                )
                access_ttl = (
                    self.config.admin_access_ttl_seconds
                    if admin
                    else self.config.access_ttl_seconds
                )
                new_idle = min(now + timedelta(seconds=idle_ttl), sess.absolute_expires_at)
                new_raw, new_digest = self._tokens.issue_refresh_token()
                new_rt = RefreshTokenRecord(
                    id=uuid.uuid4().hex,
                    session_id=sess.sid,
                    family_id=rt.family_id,
                    digest=new_digest,
                    parent_id=rt.id,
                    used_at=None,
                    replaced_by_id=None,
                    revoked_at=None,
                    expires_at=new_idle,
                    created_at=now,
                )
                rt.used_at = now
                rt.replaced_by_id = new_rt.id
                sess.idle_expires_at = new_idle
                session.add(new_rt)
                access_token, _ = self._jwt_keys.issue_access_token(
                    sub=user.id,
                    sid=sess.sid,
                    audience=expected_audience,
                    ttl_seconds=access_ttl,
                    typ="access",
                )
                await session.commit()
                return access_token, new_raw, access_ttl

        if reuse_detected:
            del reused_user_id, reused_family_id
            raise UnauthorizedError("Refresh token reuse detected.", code="REFRESH_REUSED")
        raise UnauthorizedError("Invalid refresh token.", code="UNAUTHORIZED")

    async def rotate_refresh_token(
        self,
        raw_token: str,
        *,
        admin: bool = False,
    ) -> tuple[str, str, int]:
        expected_aud = self.config.admin_audience if admin else self.config.client_audience
        if self._dialect_name == "sqlite":
            async with self._sqlite_refresh_lock:
                return await self._rotate_refresh_locked(
                    raw_token, expected_audience=expected_aud, admin=admin
                )
        return await self._rotate_refresh_locked(
            raw_token, expected_audience=expected_aud, admin=admin
        )

    async def logout_by_refresh_token(self, raw_token: str, *, admin: bool = False) -> None:
        digest = self._tokens.digest_refresh_token(raw_token)
        expected_aud = self.config.admin_audience if admin else self.config.client_audience
        now = self._clock.now()
        async with self._session_factory() as session:
            rt = await session.scalar(
                select(RefreshTokenRecord).where(RefreshTokenRecord.digest == digest)
            )
            if rt is None:
                return
            sess = await session.get(SessionRecord, rt.session_id)
            if sess is None or sess.audience != expected_aud:
                return
            await self._revoke_family(session, rt.family_id, now)
            await self._audit_event(
                actor_id=sess.user_id,
                actor_type="admin" if admin else "user",
                action="auth.logout",
                resource_type="session",
                resource_id=sess.sid,
                outcome="success",
                session=session,
            )
            await session.commit()

    # --- User/Web authentication & account lifecycle ---

    async def register_user(self, *, name: str, email: str, password: str) -> None:
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValidationAppError("Name must be non-empty.")
        try:
            normalized_email = normalize_email(email)
        except ValueError as exc:
            raise ValidationAppError(str(exc)) from exc
        try:
            validate_password_policy(password)
        except PasswordPolicyError as exc:
            raise ValidationAppError(str(exc)) from exc

        pw_hash = self._passwords.hash_password(password, enforce_policy=False)
        now = self._clock.now()
        verify_token: str | None = None

        async with self._session_factory() as session:
            existing = await session.scalar(
                select(IdentityRecord).where(
                    IdentityRecord.kind == "email", IdentityRecord.value == normalized_email
                )
            )
            if existing is not None:
                # Anti-enumeration: emit uniform 202 without disclosing existence.
                await self._audit_event(
                    actor_id=None,
                    actor_type="anonymous",
                    action="auth.register_duplicate",
                    resource_type="identity",
                    resource_id=None,
                    outcome="ignored",
                    metadata={"target": mask_email(normalized_email)},
                    session=session,
                )
                await session.commit()
                return

            user = UserRecord(
                id=uuid.uuid4().hex,
                name=cleaned_name[:200],
                status="active",
                created_at=now,
                updated_at=now,
            )
            ident = IdentityRecord(
                id=uuid.uuid4().hex,
                user_id=user.id,
                kind="email",
                value=normalized_email,
                created_at=now,
                updated_at=now,
            )
            cred = CredentialRecord(
                user_id=user.id,
                password_hash=pw_hash,
                password_changed_at=now,
                created_at=now,
                updated_at=now,
            )
            session.add(user)
            await session.flush()
            session.add_all([ident, cred])
            await session.flush()
            verify_token = await self._issue_action_token(
                session,
                user_id=user.id,
                purpose="email_verify",
                ttl_seconds=self.config.email_verify_ttl_seconds,
            )
            await self._audit_event(
                actor_id=user.id,
                actor_type="user",
                action="auth.register",
                resource_type="user",
                resource_id=user.id,
                outcome="success",
                metadata={"target": mask_email(normalized_email)},
                session=session,
            )
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return

        if verify_token is not None:
            await self._email_delivery.send_email_verify(
                email=normalized_email, token=verify_token
            )

    async def _authenticate_password(
        self,
        session: AsyncSession,
        *,
        identifier: str,
        password: str,
    ) -> UserRecord | None:
        normalized = self._safe_normalize_identifier(identifier)
        if normalized is None:
            self._passwords.verify_dummy(password)
            return None
        kind, value = normalized
        ident = await session.scalar(
            select(IdentityRecord).where(
                IdentityRecord.kind == kind, IdentityRecord.value == value
            )
        )
        if ident is None:
            self._passwords.verify_dummy(password)
            return None
        user = await session.get(UserRecord, ident.user_id)
        cred = await session.get(CredentialRecord, ident.user_id)
        if user is None or cred is None:
            self._passwords.verify_dummy(password)
            return None
        valid, new_hash = self._passwords.verify_and_maybe_rehash(cred.password_hash, password)
        if not valid:
            return None
        if new_hash is not None:
            cred.password_hash = new_hash
            cred.updated_at = self._clock.now()
        if user.status != "active":
            return None
        return user

    async def login_user(
        self,
        *,
        identifier: str,
        password: str,
        device_label: str = "web",
    ) -> tuple[TokenResponse, str]:
        async with self._session_factory() as session:
            user = await self._authenticate_password(
                session, identifier=identifier, password=password
            )
            if user is None:
                await self._audit_event(
                    actor_id=None,
                    actor_type="anonymous",
                    action="auth.login",
                    resource_type="session",
                    resource_id=None,
                    outcome="denied",
                    reason="invalid_credentials",
                    session=session,
                )
                await session.commit()
                raise UnauthorizedError("Invalid credentials.", code="INVALID_CREDENTIALS")

            sess, access_token, raw_refresh, expires_in = await self._create_session_and_refresh(
                session,
                user_id=user.id,
                audience=self.config.client_audience,
                device_label=device_label,
                admin=False,
            )
            await self._audit_event(
                actor_id=user.id,
                actor_type="user",
                action="auth.login",
                resource_type="session",
                resource_id=sess.sid,
                outcome="success",
                session=session,
            )
            await session.commit()
            return (
                TokenResponse(
                    access_token=access_token, token_type="Bearer", expires_in=expires_in
                ),
                raw_refresh,
            )

    async def login_native(
        self,
        *,
        identifier: str,
        password: str,
        device_label: str = "native",
    ) -> NativeTokenResponse:
        token, raw_refresh = await self.login_user(
            identifier=identifier, password=password, device_label=device_label
        )
        return NativeTokenResponse(
            access_token=token.access_token,
            token_type=token.token_type,
            expires_in=token.expires_in,
            refresh_token=raw_refresh,
        )

    async def get_me(self, principal: Principal) -> UserResponse:
        async with self._session_factory() as session:
            user = await session.get(UserRecord, principal.user_id)
            if user is None or user.status != "active":
                raise UnauthorizedError("Account is inactive or blocked.", code="UNAUTHORIZED")
            return await self._build_user_response(
                session, user, include_permissions=principal.is_admin_session
            )

    async def list_sessions(self, principal: Principal) -> list[SessionResponse]:
        now = self._clock.now()
        async with self._session_factory() as session:
            rows = list(
                (
                    await session.scalars(
                        select(SessionRecord)
                        .where(
                            SessionRecord.user_id == principal.user_id,
                            SessionRecord.audience == principal.audience,
                            SessionRecord.revoked_at.is_(None),
                            SessionRecord.idle_expires_at > now,
                            SessionRecord.absolute_expires_at > now,
                        )
                        .order_by(SessionRecord.created_at.desc())
                    )
                ).all()
            )
            return [
                SessionResponse(
                    id=row.sid,
                    device=row.device_label,
                    created_at=row.created_at,
                    current=(row.sid == principal.session_id),
                )
                for row in rows
            ]

    async def revoke_session(self, principal: Principal, sid: str) -> None:
        now = self._clock.now()
        async with self._session_factory() as session:
            sess = await session.get(SessionRecord, sid)
            if sess is None or sess.user_id != principal.user_id:
                raise NotFoundError("Session not found.", code="NOT_FOUND")
            await self._revoke_family(session, sess.family_id, now)
            await self._audit_event(
                actor_id=principal.user_id,
                actor_type="user",
                action="auth.session_revoked",
                resource_type="session",
                resource_id=sid,
                outcome="success",
                session=session,
            )
            await session.commit()

    # --- OTP challenge, verification, and reset proof ---

    async def request_otp(
        self,
        *,
        target: str,
        channel: str,
        purpose: str,
    ) -> ChallengeResponse:
        if channel not in ("sms", "email"):
            raise ValidationAppError("Invalid OTP channel.")
        if purpose not in ("login", "reset"):
            raise ValidationAppError("Invalid OTP purpose.")
        try:
            normalized_target = (
                normalize_iranian_mobile(target)
                if channel == "sms"
                else normalize_email(target)
            )
        except ValueError as exc:
            raise ValidationAppError(str(exc)) from exc

        target_digest = hmac_sha256_hex(
            self._hmac_secret, f"otp_target:{purpose}:{channel}", normalized_target
        )
        rl = await self._redis_control.check_rate_limit(
            f"otp_req:{purpose}:{target_digest}",
            limit=5,
            window_seconds=300,
        )
        if not rl.allowed:
            raise TooManyRequestsError(
                "Too many OTP requests. Please retry later.",
                retry_after=max(1, rl.retry_after),
            )
        acquired, retry_after = await self._redis_control.acquire_cooldown(
            f"otp_cd:{purpose}:{target_digest}",
            cooldown_seconds=self.config.otp_cooldown_seconds,
        )
        if not acquired:
            raise TooManyRequestsError(
                "Please wait before requesting another code.",
                retry_after=max(1, retry_after),
            )

        kind = "mobile" if channel == "sms" else "email"
        masked = (
            mask_mobile(normalized_target)
            if channel == "sms"
            else mask_email(normalized_target)
        )
        now = self._clock.now()
        raw_code: str | None = None

        async with self._session_factory() as session:
            ident = await session.scalar(
                select(IdentityRecord).where(
                    IdentityRecord.kind == kind, IdentityRecord.value == normalized_target
                )
            )
            user: UserRecord | None = None
            if ident is not None:
                user = await session.get(UserRecord, ident.user_id)
            eligible = user is not None and user.status == "active"

            challenge, raw_code = await self._otp_manager.issue_challenge(
                self._redis_control,
                target_normalized=normalized_target,
                purpose=purpose,
                skip_storage=not eligible,
            )
            if eligible and user is not None:
                session.add(
                    OtpAuditMetaRecord(
                        id=uuid.uuid4().hex,
                        challenge_id=challenge.challenge_id,
                        user_id=user.id,
                        target_digest=target_digest,
                        target_masked=masked,
                        channel=channel,
                        purpose=purpose,
                        status="issued",
                        expires_at=now + timedelta(seconds=challenge.expires_in),
                        consumed_at=None,
                        created_at=now,
                    )
                )
                await self._audit_event(
                    actor_id=user.id,
                    actor_type="user",
                    action="auth.otp_requested",
                    resource_type="otp_challenge",
                    resource_id=challenge.challenge_id,
                    outcome="success",
                    metadata={"channel": channel, "purpose": purpose, "target": masked},
                    session=session,
                )
            await session.commit()

        if raw_code is not None:
            # Deliver directly over out-of-band port; raw code is NEVER logged or stored.
            await self._otp_delivery.send_otp(
                target=normalized_target,
                channel=channel,
                purpose=purpose,
                code=raw_code,
                challenge_id=challenge.challenge_id,
            )
        return ChallengeResponse(
            challenge_id=challenge.challenge_id,
            expires_in=challenge.expires_in,
            retry_after=challenge.retry_after,
        )

    async def _verify_and_consume_otp_meta(
        self,
        *,
        challenge_id: str,
        purpose: str,
        code: str,
    ) -> str:
        async with self._session_factory() as session:
            meta = await session.scalar(
                select(OtpAuditMetaRecord).where(
                    OtpAuditMetaRecord.challenge_id == challenge_id,
                    OtpAuditMetaRecord.purpose == purpose,
                )
            )
            if meta is None or meta.user_id is None or meta.consumed_at is not None:
                raise UnauthorizedError("Invalid or expired OTP code.", code="OTP_INVALID")

        result = await self._otp_manager.verify_challenge(
            self._redis_control,
            challenge_id=challenge_id,
            purpose=purpose,
            code=code,
        )
        if not result.ok:
            if result.status == "exhausted":
                raise TooManyRequestsError(
                    "Maximum OTP verification attempts exceeded.",
                    code="OTP_EXHAUSTED",
                    retry_after=self.config.otp_cooldown_seconds,
                )
            raise UnauthorizedError("Invalid or expired OTP code.", code="OTP_INVALID")

        now = self._clock.now()
        async with self._session_factory() as session:
            claimed = await session.execute(
                update(OtpAuditMetaRecord)
                .where(
                    OtpAuditMetaRecord.challenge_id == challenge_id,
                    OtpAuditMetaRecord.purpose == purpose,
                    OtpAuditMetaRecord.consumed_at.is_(None),
                )
                .values(consumed_at=now, status="consumed")
                .returning(OtpAuditMetaRecord)
            )
            meta_row = claimed.scalar_one_or_none()
            if meta_row is None or meta_row.user_id is None:
                raise UnauthorizedError("Invalid or expired OTP code.", code="OTP_INVALID")
            await self._audit_event(
                actor_id=meta_row.user_id,
                actor_type="user",
                action="auth.otp_verified",
                resource_type="otp_challenge",
                resource_id=challenge_id,
                outcome="success",
                metadata={"purpose": purpose},
                session=session,
            )
            await session.commit()
            return meta_row.user_id

    async def verify_otp_login(
        self,
        *,
        challenge_id: str,
        code: str,
        device_label: str = "web",
    ) -> tuple[TokenResponse, str]:
        user_id = await self._verify_and_consume_otp_meta(
            challenge_id=challenge_id, purpose="login", code=code
        )
        async with self._session_factory() as session:
            user = await session.get(UserRecord, user_id)
            if user is None or user.status != "active":
                raise UnauthorizedError("Account is inactive or blocked.", code="UNAUTHORIZED")
            _sess, access_token, raw_refresh, expires_in = await self._create_session_and_refresh(
                session,
                user_id=user.id,
                audience=self.config.client_audience,
                device_label=device_label,
                admin=False,
            )
            await session.commit()
            return (
                TokenResponse(
                    access_token=access_token, token_type="Bearer", expires_in=expires_in
                ),
                raw_refresh,
            )

    async def verify_otp_reset_proof(
        self,
        *,
        challenge_id: str,
        code: str,
    ) -> tuple[str, int]:
        user_id = await self._verify_and_consume_otp_meta(
            challenge_id=challenge_id, purpose="reset", code=code
        )
        async with self._session_factory() as session:
            user = await session.get(UserRecord, user_id)
            if user is None or user.status != "active":
                raise UnauthorizedError("Account is inactive or blocked.", code="UNAUTHORIZED")
            reset_token = await self._issue_action_token(
                session,
                user_id=user.id,
                purpose="password_reset",
                ttl_seconds=self.config.reset_token_ttl_seconds,
            )
            await session.commit()
            return reset_token, self.config.reset_token_ttl_seconds

    # --- Email verification, password management, reauth, and logout-all ---

    async def verify_email(self, *, token: str) -> None:
        async with self._session_factory() as session:
            action = await self._consume_action_token(
                session, purpose="email_verify", raw_token=token
            )
            if action is None:
                raise UnauthorizedError(
                    "Invalid or expired verification token.", code="TOKEN_INVALID"
                )
            now = self._clock.now()
            user = await session.get(UserRecord, action.user_id)
            if user is None:
                raise UnauthorizedError("Invalid verification token.", code="TOKEN_INVALID")
            user.email_verified_at = now
            ident = await session.scalar(
                select(IdentityRecord).where(
                    IdentityRecord.user_id == user.id, IdentityRecord.kind == "email"
                )
            )
            if ident is not None:
                ident.verified_at = now
            await self._audit_event(
                actor_id=user.id,
                actor_type="user",
                action="auth.email_verified",
                resource_type="user",
                resource_id=user.id,
                outcome="success",
                session=session,
            )
            await session.commit()

    async def forgot_password(self, *, email: str) -> None:
        try:
            normalized_email = normalize_email(email)
        except ValueError as exc:
            raise ValidationAppError(str(exc)) from exc
        reset_token: str | None = None
        async with self._session_factory() as session:
            ident = await session.scalar(
                select(IdentityRecord).where(
                    IdentityRecord.kind == "email", IdentityRecord.value == normalized_email
                )
            )
            if ident is not None:
                user = await session.get(UserRecord, ident.user_id)
                if user is not None and user.status == "active":
                    reset_token = await self._issue_action_token(
                        session,
                        user_id=user.id,
                        purpose="password_reset",
                        ttl_seconds=self.config.reset_token_ttl_seconds,
                    )
                    await self._audit_event(
                        actor_id=user.id,
                        actor_type="user",
                        action="auth.password_forgot",
                        resource_type="user",
                        resource_id=user.id,
                        outcome="success",
                        metadata={"target": mask_email(normalized_email)},
                        session=session,
                    )
            await session.commit()
        if reset_token is not None:
            await self._email_delivery.send_password_reset(
                email=normalized_email, token=reset_token
            )

    async def reset_password(self, *, reset_token: str, password: str) -> None:
        try:
            validate_password_policy(password)
        except PasswordPolicyError as exc:
            raise ValidationAppError(str(exc)) from exc
        new_hash = self._passwords.hash_password(password, enforce_policy=False)
        now = self._clock.now()
        async with self._session_factory() as session:
            action = await self._consume_action_token(
                session, purpose="password_reset", raw_token=reset_token
            )
            if action is None:
                raise UnauthorizedError("Invalid or expired reset token.", code="TOKEN_INVALID")
            cred = await session.get(CredentialRecord, action.user_id)
            if cred is None:
                cred = CredentialRecord(
                    user_id=action.user_id,
                    password_hash=new_hash,
                    password_changed_at=now,
                    created_at=now,
                    updated_at=now,
                )
                session.add(cred)
            else:
                cred.password_hash = new_hash
                cred.password_changed_at = now
                cred.updated_at = now
            # Password reset MUST revoke ALL sessions and refresh families.
            await self._revoke_all_user_sessions(session, action.user_id, now)
            await self._audit_event(
                actor_id=action.user_id,
                actor_type="user",
                action="auth.password_reset",
                resource_type="user",
                resource_id=action.user_id,
                outcome="success",
                session=session,
            )
            await session.commit()

    async def change_password(
        self,
        principal: Principal,
        *,
        current_password: str,
        new_password: str,
    ) -> None:
        try:
            validate_password_policy(new_password)
        except PasswordPolicyError as exc:
            raise ValidationAppError(str(exc)) from exc
        now = self._clock.now()
        async with self._session_factory() as session:
            cred = await session.get(CredentialRecord, principal.user_id)
            if cred is None or not self._passwords.verify_password(
                cred.password_hash, current_password
            ):
                raise UnauthorizedError("Current password is invalid.", code="INVALID_CREDENTIALS")
            cred.password_hash = self._passwords.hash_password(new_password, enforce_policy=False)
            cred.password_changed_at = now
            cred.updated_at = now
            await self._revoke_all_user_sessions(session, principal.user_id, now)
            await self._audit_event(
                actor_id=principal.user_id,
                actor_type="user",
                action="auth.password_changed",
                resource_type="user",
                resource_id=principal.user_id,
                outcome="success",
                session=session,
            )
            await session.commit()

    async def reauthenticate(
        self,
        principal: Principal,
        *,
        password: str | None = None,
        challenge_id: str | None = None,
        code: str | None = None,
    ) -> ReauthResponse:
        async with self._session_factory() as session:
            if password is not None:
                cred = await session.get(CredentialRecord, principal.user_id)
                if cred is None or not self._passwords.verify_password(
                    cred.password_hash, password
                ):
                    raise UnauthorizedError("Invalid credentials.", code="INVALID_CREDENTIALS")
            elif challenge_id is not None and code is not None:
                verified_uid = await self._verify_and_consume_otp_meta(
                    challenge_id=challenge_id, purpose="login", code=code
                )
                if verified_uid != principal.user_id:
                    raise UnauthorizedError("Invalid OTP challenge.", code="OTP_INVALID")
            else:
                raise ValidationAppError("Provide password or challenge_id and code.")

            raw_token = await self._issue_action_token(
                session,
                user_id=principal.user_id,
                purpose="reauth",
                ttl_seconds=self.config.reauth_token_ttl_seconds,
            )
            await session.commit()
            return ReauthResponse(
                reauth_token=raw_token,
                expires_in=self.config.reauth_token_ttl_seconds,
            )

    async def logout_all_sessions(self, principal: Principal, *, reauth_token: str) -> None:
        now = self._clock.now()
        async with self._session_factory() as session:
            action = await self._consume_action_token(
                session,
                purpose="reauth",
                raw_token=reauth_token,
                expected_user_id=principal.user_id,
            )
            if action is None:
                raise UnauthorizedError("Invalid or expired reauth token.", code="REAUTH_REQUIRED")
            await self._revoke_all_user_sessions(session, principal.user_id, now)
            await self._audit_event(
                actor_id=principal.user_id,
                actor_type="user",
                action="auth.logout_all",
                resource_type="user",
                resource_id=principal.user_id,
                outcome="success",
                session=session,
            )
            await session.commit()

    # --- Admin MFA login & CLI out-of-band enrollment (D-08) ---

    async def admin_login(self, *, identifier: str, password: str) -> MfaResponse:
        async with self._session_factory() as session:
            user = await self._authenticate_password(
                session, identifier=identifier, password=password
            )
            if user is None:
                raise UnauthorizedError("Invalid credentials.", code="INVALID_CREDENTIALS")
            _, perms = await self._load_user_permissions(session, user.id)
            mfa = await session.get(AdminMfaRecord, user.id)
            if not perms or mfa is None or not mfa.enabled:
                raise UnauthorizedError("Invalid credentials.", code="INVALID_CREDENTIALS")
            ticket = await self._issue_action_token(
                session,
                user_id=user.id,
                purpose="admin_mfa",
                ttl_seconds=self.config.mfa_ticket_ttl_seconds,
            )
            await self._audit_event(
                actor_id=user.id,
                actor_type="admin",
                action="auth.admin_login_password_ok",
                resource_type="admin_mfa",
                resource_id=user.id,
                outcome="success",
                session=session,
            )
            await session.commit()
            return MfaResponse(mfa_ticket=ticket, expires_in=self.config.mfa_ticket_ttl_seconds)

    async def admin_verify_mfa(
        self,
        *,
        mfa_ticket: str,
        code: str,
        device_label: str = "admin",
    ) -> tuple[TokenResponse, str]:
        digest = self._tokens.digest_action_token("admin_mfa", mfa_ticket)
        now = self._clock.now()
        async with self._session_factory() as session:
            action = await session.scalar(
                select(ActionTokenRecord).where(
                    ActionTokenRecord.purpose == "admin_mfa",
                    ActionTokenRecord.digest == digest,
                    ActionTokenRecord.used_at.is_(None),
                    ActionTokenRecord.expires_at > now,
                )
            )
            if action is None:
                raise UnauthorizedError("Invalid or expired MFA ticket.", code="MFA_INVALID")
            mfa = await session.get(AdminMfaRecord, action.user_id)
            user = await session.get(UserRecord, action.user_id)
            if mfa is None or not mfa.enabled or user is None or user.status != "active":
                raise UnauthorizedError("Invalid MFA configuration.", code="MFA_INVALID")
            secret_bytes = self._encryption.decrypt(
                mfa.totp_secret_encrypted_ref, context=f"admin_mfa:{user.id}"
            )
            secret_b32 = secret_bytes.decode("utf-8")

        # Atomic per-ticket attempt cap (SEC-03); fails closed 503 if Redis Control is down.
        attempt_rl = await self._redis_control.check_rate_limit(
            f"mfa_ticket_attempts:{digest}",
            limit=_MFA_TICKET_MAX_ATTEMPTS,
            window_seconds=self.config.mfa_ticket_ttl_seconds,
        )
        if not attempt_rl.allowed:
            async with self._session_factory() as session:
                await session.execute(
                    update(ActionTokenRecord)
                    .where(
                        ActionTokenRecord.purpose == "admin_mfa",
                        ActionTokenRecord.digest == digest,
                        ActionTokenRecord.used_at.is_(None),
                    )
                    .values(used_at=now)
                )
                await self._audit_event(
                    actor_id=action.user_id,
                    actor_type="admin",
                    action="auth.admin_mfa_exhausted",
                    resource_type="admin_mfa",
                    resource_id=action.user_id,
                    outcome="denied",
                    reason="mfa_ticket_exhausted",
                    session=session,
                )
                await session.commit()
            raise UnauthorizedError(
                "MFA ticket exhausted after too many invalid attempts.",
                code="MFA_TICKET_EXHAUSTED",
            )

        verified = await self._totp.verify_and_claim(
            principal_id=action.user_id,
            secret_base32=secret_b32,
            code=code,
            redis_control=self._redis_control,
        )
        if not verified:
            exhausted = attempt_rl.remaining == 0
            async with self._session_factory() as session:
                if exhausted:
                    await session.execute(
                        update(ActionTokenRecord)
                        .where(
                            ActionTokenRecord.purpose == "admin_mfa",
                            ActionTokenRecord.digest == digest,
                            ActionTokenRecord.used_at.is_(None),
                        )
                        .values(used_at=now)
                    )
                await self._audit_event(
                    actor_id=action.user_id,
                    actor_type="admin",
                    action="auth.admin_mfa_exhausted" if exhausted else "auth.admin_mfa_failed",
                    resource_type="admin_mfa",
                    resource_id=action.user_id,
                    outcome="denied",
                    reason="mfa_ticket_exhausted" if exhausted else "invalid_or_replayed_totp",
                    session=session,
                )
                await session.commit()
            if exhausted:
                raise UnauthorizedError(
                    "MFA ticket exhausted after too many invalid attempts.",
                    code="MFA_TICKET_EXHAUSTED",
                )
            raise UnauthorizedError("Invalid or replayed MFA code.", code="MFA_INVALID")

        async with self._session_factory() as session:
            consumed = await self._consume_action_token(
                session, purpose="admin_mfa", raw_token=mfa_ticket
            )
            if consumed is None:
                raise UnauthorizedError("Invalid or expired MFA ticket.", code="MFA_INVALID")
            _, perms = await self._load_user_permissions(session, consumed.user_id)
            if not perms:
                raise ForbiddenError("Admin privileges required.", code="FORBIDDEN")
            sess, access_token, raw_refresh, expires_in = await self._create_session_and_refresh(
                session,
                user_id=consumed.user_id,
                audience=self.config.admin_audience,
                device_label=device_label,
                admin=True,
            )
            await self._audit_event(
                actor_id=consumed.user_id,
                actor_type="admin",
                action="auth.admin_mfa_verified",
                resource_type="session",
                resource_id=sess.sid,
                outcome="success",
                session=session,
            )
            await session.commit()
            return (
                TokenResponse(
                    access_token=access_token, token_type="Bearer", expires_in=expires_in
                ),
                raw_refresh,
            )

    async def enroll_admin_mfa_cli(
        self,
        *,
        user_id: str,
        account_name: str,
        issuer_name: str,
        secret_base32: str | None = None,
    ) -> TotpEnrollmentResult:
        """Out-of-band CLI MFA enrollment (D-08); NEVER expose via HTTP endpoints."""
        enrollment = build_cli_totp_enrollment(
            account_name=account_name,
            issuer_name=issuer_name,
            secret_base32=secret_base32,
        )
        encrypted_ref = self._encryption.encrypt(
            enrollment.secret_base32.encode("utf-8"),
            context=f"admin_mfa:{user_id}",
        )
        now = self._clock.now()
        async with self._session_factory() as session:
            existing = await session.get(AdminMfaRecord, user_id)
            if existing is None:
                session.add(
                    AdminMfaRecord(
                        user_id=user_id,
                        totp_secret_encrypted_ref=encrypted_ref,
                        enabled=True,
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                existing.totp_secret_encrypted_ref = encrypted_ref
                existing.enabled = True
                existing.updated_at = now
            await self._audit_event(
                actor_id=user_id,
                actor_type="cli",
                action="auth.admin_mfa_enrolled",
                resource_type="admin_mfa",
                resource_id=user_id,
                outcome="success",
                session=session,
            )
            await session.commit()
        return enrollment
