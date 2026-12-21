"""Authentication service: bcrypt login, JWT issuance and refresh rotation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .audit import record_security_event
from .passwords import DEFAULT_BCRYPT_ROUNDS, hash_password, verify_password
from .rbac import Role
from .tokens import (
    AccessTokenClaims,
    JwtTokenService,
    generate_refresh_token,
    hash_refresh_token,
)

DEFAULT_REFRESH_TTL_SECONDS = 2_592_000  # 30 days


class AuthError(Exception):
    """Authentication failure with a stable, non-enumerating code."""

    code = "AUTHENTICATION_FAILED"

    def __init__(self, code: str | None = None, message: str | None = None) -> None:
        if code is not None:
            self.code = code
        super().__init__(message or self.code)
        self.message = message or self.code


class InvalidCredentialsError(AuthError):
    code = "INVALID_CREDENTIALS"

    def __init__(self) -> None:
        super().__init__(self.code, "email or password is incorrect")


class InvalidRefreshTokenError(AuthError):
    code = "INVALID_REFRESH_TOKEN"

    def __init__(self) -> None:
        super().__init__(self.code, "refresh token is invalid")


class RefreshTokenExpiredError(AuthError):
    code = "REFRESH_TOKEN_EXPIRED"

    def __init__(self) -> None:
        super().__init__(self.code, "refresh token has expired")


class RefreshTokenReplayError(AuthError):
    code = "REFRESH_TOKEN_REPLAY"

    def __init__(self) -> None:
        super().__init__(
            self.code, "refresh token was already used; session has been revoked"
        )


class MembershipUnavailableError(AuthError):
    code = "MEMBERSHIP_UNAVAILABLE"

    def __init__(self) -> None:
        super().__init__(self.code, "no active membership for this tenant")


class AccessTokenRevokedError(AuthError):
    code = "ACCESS_TOKEN_REVOKED"

    def __init__(self) -> None:
        super().__init__(self.code, "access token is no longer valid")


@dataclass(frozen=True)
class UserCredential:
    user_id: UUID
    email: str
    display_name: str
    password_hash: str | None
    user_status: str


@dataclass(frozen=True)
class TenantMembership:
    tenant_id: UUID
    tenant_slug: str
    tenant_name: str
    tenant_status: str
    role: Role
    user_id: UUID
    user_status: str


@dataclass(frozen=True)
class IssuedTokens:
    access_token: str
    refresh_token: str
    token_type: str
    expires_in: int
    session_id: UUID
    session_version: int
    user_id: UUID
    tenant_id: UUID
    role: Role


@dataclass(frozen=True)
class AuthenticatedSession:
    user_id: UUID
    tenant_id: UUID
    session_id: UUID
    session_version: int
    role: Role
    expires_at: datetime
    claims: AccessTokenClaims


def _as_uuid(value: UUID | str) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def _load_memberships(
    session: AsyncSession, user_id: UUID
) -> list[TenantMembership]:
    rows = (
        await session.execute(
            text(
                "SELECT tenant_id, tenant_slug, tenant_name, tenant_status, "
                "role, user_id, user_status "
                "FROM iam.auth_memberships_for_user(CAST(:user_id AS uuid))"
            ),
            {"user_id": user_id},
        )
    ).mappings().all()
    memberships: list[TenantMembership] = []
    for row in rows:
        memberships.append(
            TenantMembership(
                tenant_id=_as_uuid(row["tenant_id"]),
                tenant_slug=str(row["tenant_slug"]),
                tenant_name=str(row["tenant_name"]),
                tenant_status=str(row["tenant_status"]),
                role=Role(str(row["role"])),
                user_id=_as_uuid(row["user_id"]),
                user_status=str(row["user_status"]),
            )
        )
    return memberships


class AuthService:
    """Database-backed authentication primitives for M1-02/M1-03."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        token_service: JwtTokenService,
        refresh_ttl_seconds: int = DEFAULT_REFRESH_TTL_SECONDS,
        password_rounds: int = DEFAULT_BCRYPT_ROUNDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if (
            isinstance(refresh_ttl_seconds, bool)
            or not isinstance(refresh_ttl_seconds, int)
            or refresh_ttl_seconds <= 0
        ):
            raise ValueError("refresh token TTL must be a positive integer")
        self._session_factory = session_factory
        self._tokens = token_service
        self._refresh_ttl_seconds = refresh_ttl_seconds
        self._password_rounds = password_rounds
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _now(self) -> datetime:
        return _as_utc(self._clock())

    def hash_password(self, password: str) -> str:
        return hash_password(password, rounds=self._password_rounds)

    async def authenticate(self, *, email: str, password: str) -> UserCredential | None:
        """Return the user only when password and status are valid."""
        if not isinstance(email, str) or not email.strip():
            return None
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT user_id, email, display_name, password_hash, user_status "
                        "FROM iam.auth_find_user_by_email(CAST(:email AS text))"
                    ),
                    {"email": email.strip()},
                )
            ).mappings().first()
        if row is None:
            return None
        stored_hash = row["password_hash"]
        if not verify_password(password, stored_hash):
            return None
        if row["user_status"] != "active":
            return None
        return UserCredential(
            user_id=_as_uuid(row["user_id"]),
            email=str(row["email"]),
            display_name=str(row["display_name"]),
            password_hash=stored_hash,
            user_status=str(row["user_status"]),
        )

    async def list_memberships(self, user_id: UUID) -> list[TenantMembership]:
        async with self._session_factory() as session:
            return await _load_memberships(session, user_id)

    async def create_session(self, *, user_id: UUID, tenant_id: UUID) -> IssuedTokens:
        """Create a session bound to an active tenant membership."""
        now = self._now()
        async with self._session_factory() as session:
            async with session.begin():
                memberships = await _load_memberships(session, user_id)
                membership = next(
                    (
                        item
                        for item in memberships
                        if item.tenant_id == tenant_id
                        and item.user_id == user_id
                        and item.user_status == "active"
                        and item.tenant_status == "active"
                    ),
                    None,
                )
                if membership is None:
                    raise MembershipUnavailableError()
                row = (
                    await session.execute(
                        text(
                            "INSERT INTO iam.auth_sessions (user_id, tenant_id) "
                            "VALUES (:user_id, :tenant_id) "
                            "RETURNING id, session_version"
                        ),
                        {"user_id": user_id, "tenant_id": tenant_id},
                    )
                ).mappings().one()
                session_id = _as_uuid(row["id"])
                session_version = int(row["session_version"])
                raw_refresh, refresh_hash = generate_refresh_token()
                await session.execute(
                    text(
                        "INSERT INTO iam.refresh_tokens "
                        "(token_hash, session_id, issued_at, expires_at) "
                        "VALUES (:token_hash, :session_id, :issued_at, :expires_at)"
                    ),
                    {
                        "token_hash": refresh_hash,
                        "session_id": session_id,
                        "issued_at": now,
                        "expires_at": now
                        + timedelta(seconds=self._refresh_ttl_seconds),
                    },
                )
                access_token, _ = self._tokens.issue_access_token(
                    user_id=user_id,
                    tenant_id=tenant_id,
                    session_id=session_id,
                    session_version=session_version,
                    role=membership.role,
                    now=now,
                )
        return IssuedTokens(
            access_token=access_token,
            refresh_token=raw_refresh,
            token_type="bearer",
            expires_in=self._tokens.access_ttl_seconds,
            session_id=session_id,
            session_version=session_version,
            user_id=user_id,
            tenant_id=tenant_id,
            role=membership.role,
        )

    async def switch_tenant(
        self,
        *,
        session_id: UUID,
        user_id: UUID,
        tenant_id: UUID,
        current_session_version: int,
    ) -> IssuedTokens:
        """Atomically switch the active store, bump version and rotate tokens.

        The version check under a row lock prevents a stale in-flight request
        from overwriting a newer store selection.
        """
        now = self._now()
        async with self._session_factory() as session:
            async with session.begin():
                row = (
                    await session.execute(
                        text(
                            "SELECT id, user_id, tenant_id, session_version, status, revoked_at "
                            "FROM iam.auth_sessions WHERE id = :session_id FOR UPDATE"
                        ),
                        {"session_id": session_id},
                    )
                ).mappings().first()
                if (
                    row is None
                    or row["status"] != "active"
                    or row["revoked_at"] is not None
                    or _as_uuid(row["user_id"]) != user_id
                    or int(row["session_version"]) != current_session_version
                ):
                    raise AccessTokenRevokedError()

                memberships = await _load_memberships(session, user_id)
                membership = next(
                    (
                        item
                        for item in memberships
                        if item.tenant_id == tenant_id
                        and item.user_id == user_id
                        and item.user_status == "active"
                        and item.tenant_status == "active"
                    ),
                    None,
                )
                if membership is None:
                    raise MembershipUnavailableError()

                new_version = current_session_version + 1
                await session.execute(
                    text(
                        "UPDATE iam.auth_sessions SET tenant_id = :tenant_id, "
                        "session_version = :new_version, updated_at = :now "
                        "WHERE id = :session_id"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "new_version": new_version,
                        "now": now,
                        "session_id": session_id,
                    },
                )
                await session.execute(
                    text(
                        "UPDATE iam.refresh_tokens "
                        "SET revoked_at = COALESCE(revoked_at, :now) "
                        "WHERE session_id = :session_id"
                    ),
                    {"now": now, "session_id": session_id},
                )
                raw_refresh, refresh_hash = generate_refresh_token()
                await session.execute(
                    text(
                        "INSERT INTO iam.refresh_tokens "
                        "(token_hash, session_id, issued_at, expires_at) "
                        "VALUES (:token_hash, :session_id, :issued_at, :expires_at)"
                    ),
                    {
                        "token_hash": refresh_hash,
                        "session_id": session_id,
                        "issued_at": now,
                        "expires_at": now
                        + timedelta(seconds=self._refresh_ttl_seconds),
                    },
                )
                access_token, _ = self._tokens.issue_access_token(
                    user_id=user_id,
                    tenant_id=tenant_id,
                    session_id=session_id,
                    session_version=new_version,
                    role=membership.role,
                    now=now,
                )
        return IssuedTokens(
            access_token=access_token,
            refresh_token=raw_refresh,
            token_type="bearer",
            expires_in=self._tokens.access_ttl_seconds,
            session_id=session_id,
            session_version=new_version,
            user_id=user_id,
            tenant_id=tenant_id,
            role=membership.role,
        )

    async def refresh(self, refresh_token: str) -> IssuedTokens:
        """Rotate a refresh token; replayed rotated tokens revoke the session."""
        try:
            token_hash = hash_refresh_token(refresh_token)
        except ValueError:
            raise InvalidRefreshTokenError() from None
        now = self._now()
        replayed = False
        membership_failure = False
        issued: IssuedTokens | None = None

        async with self._session_factory() as session:
            async with session.begin():
                row = (
                    await session.execute(
                        text(
                            "SELECT rt.token_hash, rt.expires_at, rt.rotated_at, "
                            "rt.revoked_at, s.id AS session_id, s.user_id, "
                            "s.tenant_id, s.session_version, s.status AS session_status, "
                            "s.revoked_at AS session_revoked_at "
                            "FROM iam.refresh_tokens rt "
                            "JOIN iam.auth_sessions s ON s.id = rt.session_id "
                            "WHERE rt.token_hash = :token_hash "
                            "FOR UPDATE OF rt, s"
                        ),
                        {"token_hash": token_hash},
                    )
                ).mappings().first()
                if row is None:
                    raise InvalidRefreshTokenError()

                session_id = _as_uuid(row["session_id"])
                user_id = _as_uuid(row["user_id"])
                tenant_id = _as_uuid(row["tenant_id"])
                session_version = int(row["session_version"])

                if row["rotated_at"] is not None:
                    replayed = True
                    await session.execute(
                        text(
                            "UPDATE iam.auth_sessions SET status = 'revoked', "
                            "revoked_at = :now, revoked_reason = 'refresh_token_replay', "
                            "session_version = session_version + 1, updated_at = :now "
                            "WHERE id = :session_id"
                        ),
                        {"now": now, "session_id": session_id},
                    )
                    await session.execute(
                        text(
                            "UPDATE iam.refresh_tokens "
                            "SET revoked_at = COALESCE(revoked_at, :now) "
                            "WHERE session_id = :session_id"
                        ),
                        {"now": now, "session_id": session_id},
                    )
                    await record_security_event(
                        session,
                        event_type="refresh_token_replay",
                        reason="rotated_token_reused",
                        tenant_id=tenant_id,
                        actor_user_id=user_id,
                    )
                elif (
                    row["revoked_at"] is not None
                    or row["session_status"] != "active"
                    or row["session_revoked_at"] is not None
                ):
                    raise InvalidRefreshTokenError()
                elif _as_utc(row["expires_at"]) <= now:
                    raise RefreshTokenExpiredError()
                else:
                    memberships = await _load_memberships(session, user_id)
                    membership = next(
                        (
                            item
                            for item in memberships
                            if item.tenant_id == tenant_id
                            and item.user_id == user_id
                            and item.user_status == "active"
                            and item.tenant_status == "active"
                        ),
                        None,
                    )
                    if membership is None:
                        membership_failure = True
                        await session.execute(
                            text(
                                "UPDATE iam.auth_sessions SET status = 'revoked', "
                                "revoked_at = :now, revoked_reason = 'membership_unavailable', "
                                "session_version = session_version + 1, updated_at = :now "
                                "WHERE id = :session_id"
                            ),
                            {"now": now, "session_id": session_id},
                        )
                        await session.execute(
                            text(
                                "UPDATE iam.refresh_tokens "
                                "SET revoked_at = COALESCE(revoked_at, :now) "
                                "WHERE session_id = :session_id"
                            ),
                            {"now": now, "session_id": session_id},
                        )
                        await record_security_event(
                            session,
                            event_type="auth_session_revoked",
                            reason="membership_unavailable",
                            tenant_id=tenant_id,
                            actor_user_id=user_id,
                        )
                    else:
                        raw_refresh, new_hash = generate_refresh_token()
                        await session.execute(
                            text(
                                "UPDATE iam.refresh_tokens "
                                "SET rotated_at = :now, replaced_by_hash = :new_hash "
                                "WHERE token_hash = :old_hash AND rotated_at IS NULL "
                                "AND revoked_at IS NULL"
                            ),
                            {
                                "now": now,
                                "new_hash": new_hash,
                                "old_hash": token_hash,
                            },
                        )
                        await session.execute(
                            text(
                                "INSERT INTO iam.refresh_tokens "
                                "(token_hash, session_id, issued_at, expires_at) "
                                "VALUES (:token_hash, :session_id, :issued_at, :expires_at)"
                            ),
                            {
                                "token_hash": new_hash,
                                "session_id": session_id,
                                "issued_at": now,
                                "expires_at": now
                                + timedelta(seconds=self._refresh_ttl_seconds),
                            },
                        )
                        await session.execute(
                            text(
                                "UPDATE iam.auth_sessions SET updated_at = :now "
                                "WHERE id = :session_id"
                            ),
                            {"now": now, "session_id": session_id},
                        )
                        access_token, _ = self._tokens.issue_access_token(
                            user_id=user_id,
                            tenant_id=tenant_id,
                            session_id=session_id,
                            session_version=session_version,
                            role=membership.role,
                            now=now,
                        )
                        issued = IssuedTokens(
                            access_token=access_token,
                            refresh_token=raw_refresh,
                            token_type="bearer",
                            expires_in=self._tokens.access_ttl_seconds,
                            session_id=session_id,
                            session_version=session_version,
                            user_id=user_id,
                            tenant_id=tenant_id,
                            role=membership.role,
                        )

        if replayed:
            raise RefreshTokenReplayError()
        if membership_failure:
            raise MembershipUnavailableError()
        assert issued is not None
        return issued

    async def logout(self, refresh_token: str) -> bool:
        """Revoke the session owning this refresh token. Idempotent best-effort."""
        try:
            token_hash = hash_refresh_token(refresh_token)
        except ValueError:
            return False
        now = self._now()
        async with self._session_factory() as session:
            async with session.begin():
                row = (
                    await session.execute(
                        text(
                            "SELECT rt.session_id, s.status "
                            "FROM iam.refresh_tokens rt "
                            "JOIN iam.auth_sessions s ON s.id = rt.session_id "
                            "WHERE rt.token_hash = :token_hash "
                            "FOR UPDATE OF rt, s"
                        ),
                        {"token_hash": token_hash},
                    )
                ).mappings().first()
                if row is None or row["status"] != "active":
                    return False
                session_id = _as_uuid(row["session_id"])
                await session.execute(
                    text(
                        "UPDATE iam.auth_sessions SET status = 'revoked', "
                        "revoked_at = :now, revoked_reason = 'logout', "
                        "session_version = session_version + 1, updated_at = :now "
                        "WHERE id = :session_id"
                    ),
                    {"now": now, "session_id": session_id},
                )
                await session.execute(
                    text(
                        "UPDATE iam.refresh_tokens "
                        "SET revoked_at = COALESCE(revoked_at, :now) "
                        "WHERE session_id = :session_id"
                    ),
                    {"now": now, "session_id": session_id},
                )
                return True

    async def validate_access_token(self, access_token: str) -> AuthenticatedSession:
        """Verify JWT signature AND current session/version/membership state."""
        claims = self._tokens.decode_access_token(access_token)
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT id, user_id, tenant_id, session_version, status, revoked_at "
                        "FROM iam.auth_sessions WHERE id = :session_id"
                    ),
                    {"session_id": claims.session_id},
                )
            ).mappings().first()
            if (
                row is None
                or row["status"] != "active"
                or row["revoked_at"] is not None
                or _as_uuid(row["user_id"]) != claims.user_id
                or _as_uuid(row["tenant_id"]) != claims.tenant_id
                or int(row["session_version"]) != claims.session_version
            ):
                raise AccessTokenRevokedError()
            memberships = await _load_memberships(session, claims.user_id)
            membership = next(
                (
                    item
                    for item in memberships
                    if item.tenant_id == claims.tenant_id
                    and item.user_id == claims.user_id
                    and item.user_status == "active"
                    and item.tenant_status == "active"
                ),
                None,
            )
            if membership is None or membership.role != claims.role:
                raise AccessTokenRevokedError()
        return AuthenticatedSession(
            user_id=claims.user_id,
            tenant_id=claims.tenant_id,
            session_id=claims.session_id,
            session_version=claims.session_version,
            role=membership.role,
            expires_at=claims.expires_at,
            claims=claims,
        )
