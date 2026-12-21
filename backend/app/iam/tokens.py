"""JWT access tokens and opaque refresh token helpers."""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import jwt
from pydantic import SecretStr

from .rbac import Role

ACCESS_TOKEN_TYPE = "access"
ALLOWED_JWT_ALGORITHM = "HS256"
MIN_SIGNING_KEY_BYTES = 32
REFRESH_TOKEN_BYTES = 48
DEFAULT_ACCESS_TTL_SECONDS = 900


class TokenConfigurationError(ValueError):
    """Raised when JWT settings are missing or too weak."""


class TokenError(Exception):
    """Base class for token failures carrying a stable error code."""

    code = "TOKEN_ERROR"

    def __init__(self, message: str = "token is invalid") -> None:
        super().__init__(message)
        self.message = message


class InvalidAccessTokenError(TokenError):
    code = "INVALID_ACCESS_TOKEN"


class AccessTokenExpiredError(TokenError):
    code = "ACCESS_TOKEN_EXPIRED"


@dataclass(frozen=True)
class AccessTokenClaims:
    user_id: UUID
    tenant_id: UUID
    session_id: UUID
    session_version: int
    role: Role
    jti: str
    issued_at: datetime
    expires_at: datetime


def generate_refresh_token() -> tuple[str, str]:
    """Return (raw_token, sha256_hex_digest) for a new opaque refresh token."""
    raw = secrets.token_urlsafe(REFRESH_TOKEN_BYTES)
    return raw, hash_refresh_token(raw)


def hash_refresh_token(raw_token: str) -> str:
    if not isinstance(raw_token, str) or not raw_token:
        raise ValueError("refresh token must not be empty")
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _as_uuid(value: Any, field: str) -> UUID:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise InvalidAccessTokenError(f"{field} claim is invalid") from None


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


class JwtTokenService:
    """Issue and verify short-lived HS256 access tokens.

    The signing key must come from runtime configuration/secrets and be at
    least 32 bytes. No default key is embedded in source code.
    """

    def __init__(
        self,
        signing_key: str | SecretStr,
        *,
        issuer: str = "commercemind-api",
        audience: str = "commercemind-web",
        access_ttl_seconds: int = DEFAULT_ACCESS_TTL_SECONDS,
    ) -> None:
        key = (
            signing_key.get_secret_value()
            if isinstance(signing_key, SecretStr)
            else signing_key
        )
        if not isinstance(key, str) or len(key.encode("utf-8")) < MIN_SIGNING_KEY_BYTES:
            raise TokenConfigurationError(
                "JWT signing key must be at least 32 bytes"
            )
        if not isinstance(issuer, str) or not issuer.strip():
            raise TokenConfigurationError("JWT issuer must not be empty")
        if not isinstance(audience, str) or not audience.strip():
            raise TokenConfigurationError("JWT audience must not be empty")
        if (
            isinstance(access_ttl_seconds, bool)
            or not isinstance(access_ttl_seconds, int)
            or access_ttl_seconds <= 0
        ):
            raise TokenConfigurationError("access token TTL must be a positive integer")
        self._key = key
        self.issuer = issuer.strip()
        self.audience = audience.strip()
        self.access_ttl_seconds = access_ttl_seconds

    @classmethod
    def from_settings(cls, settings: Any) -> "JwtTokenService":
        return cls(
            settings.jwt_signing_key,
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            access_ttl_seconds=settings.access_token_ttl_sec,
        )

    def issue_access_token(
        self,
        *,
        user_id: UUID | str,
        tenant_id: UUID | str,
        session_id: UUID | str,
        session_version: int,
        role: Role | str,
        now: datetime | None = None,
    ) -> tuple[str, AccessTokenClaims]:
        issued_at = _normalize_now(now)
        expires_at = issued_at + timedelta(seconds=self.access_ttl_seconds)
        parsed_user = _as_uuid(user_id, "sub")
        parsed_tenant = _as_uuid(tenant_id, "tid")
        parsed_session = _as_uuid(session_id, "sid")
        parsed_role = role if isinstance(role, Role) else Role(str(role))
        if (
            isinstance(session_version, bool)
            or not isinstance(session_version, int)
            or session_version <= 0
        ):
            raise ValueError("session_version must be a positive integer")
        jti = str(uuid4())
        payload = {
            "iss": self.issuer,
            "aud": self.audience,
            "sub": str(parsed_user),
            "tid": str(parsed_tenant),
            "sid": str(parsed_session),
            "sv": session_version,
            "role": parsed_role.value,
            "token_use": ACCESS_TOKEN_TYPE,
            "jti": jti,
            "iat": int(issued_at.timestamp()),
            "exp": int(expires_at.timestamp()),
        }
        token = jwt.encode(payload, self._key, algorithm=ALLOWED_JWT_ALGORITHM)
        claims = AccessTokenClaims(
            user_id=parsed_user,
            tenant_id=parsed_tenant,
            session_id=parsed_session,
            session_version=session_version,
            role=parsed_role,
            jti=jti,
            issued_at=datetime.fromtimestamp(payload["iat"], tz=timezone.utc),
            expires_at=datetime.fromtimestamp(payload["exp"], tz=timezone.utc),
        )
        return token, claims

    def decode_access_token(self, token: str) -> AccessTokenClaims:
        if not isinstance(token, str) or not token.strip():
            raise InvalidAccessTokenError("access token must not be empty")
        try:
            payload = jwt.decode(
                token,
                self._key,
                algorithms=[ALLOWED_JWT_ALGORITHM],
                issuer=self.issuer,
                audience=self.audience,
                options={
                    "require": [
                        "iss",
                        "aud",
                        "sub",
                        "tid",
                        "sid",
                        "sv",
                        "role",
                        "token_use",
                        "jti",
                        "iat",
                        "exp",
                    ]
                },
            )
        except jwt.ExpiredSignatureError:
            raise AccessTokenExpiredError("access token has expired") from None
        except jwt.InvalidTokenError:
            raise InvalidAccessTokenError("access token is invalid") from None

        if payload.get("token_use") != ACCESS_TOKEN_TYPE:
            raise InvalidAccessTokenError("unexpected token use")
        raw_sv = payload.get("sv")
        if isinstance(raw_sv, bool) or not isinstance(raw_sv, int) or raw_sv <= 0:
            raise InvalidAccessTokenError("sv claim is invalid")
        raw_iat = payload.get("iat")
        raw_exp = payload.get("exp")
        if (
            isinstance(raw_iat, bool)
            or isinstance(raw_exp, bool)
            or not isinstance(raw_iat, (int, float))
            or not isinstance(raw_exp, (int, float))
        ):
            raise InvalidAccessTokenError("token timestamps are invalid")
        jti = payload.get("jti")
        if not isinstance(jti, str) or not jti.strip():
            raise InvalidAccessTokenError("jti claim is invalid")
        try:
            role = Role(str(payload.get("role")))
        except ValueError:
            raise InvalidAccessTokenError("role claim is invalid") from None

        return AccessTokenClaims(
            user_id=_as_uuid(payload.get("sub"), "sub"),
            tenant_id=_as_uuid(payload.get("tid"), "tid"),
            session_id=_as_uuid(payload.get("sid"), "sid"),
            session_version=raw_sv,
            role=role,
            jti=jti,
            issued_at=datetime.fromtimestamp(float(raw_iat), tz=timezone.utc),
            expires_at=datetime.fromtimestamp(float(raw_exp), tz=timezone.utc),
        )
