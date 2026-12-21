from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt
import pytest
from pydantic import SecretStr

from app.iam.rbac import Role
from app.iam.tokens import (
    AccessTokenExpiredError,
    InvalidAccessTokenError,
    JwtTokenService,
    TokenConfigurationError,
    generate_refresh_token,
    hash_refresh_token,
)

SIGNING_KEY = "unit-test-signing-key-0123456789abcdef-0123456789abcdef"
USER_ID = uuid4()
TENANT_ID = uuid4()
SESSION_ID = uuid4()


def _service(**overrides) -> JwtTokenService:
    options = {
        "issuer": "commercemind-api",
        "audience": "commercemind-web",
        "access_ttl_seconds": 900,
    }
    options.update(overrides)
    return JwtTokenService(SIGNING_KEY, **options)


def test_service_rejects_missing_or_short_signing_key():
    for key in ["", "short-key", "x" * 31, SecretStr("too-short")]:
        with pytest.raises(TokenConfigurationError):
            JwtTokenService(key)


def test_service_rejects_invalid_issuer_audience_and_ttl():
    with pytest.raises(TokenConfigurationError):
        _service(issuer=" ")
    with pytest.raises(TokenConfigurationError):
        _service(audience="")
    for ttl in (0, -5, True, 1.5):
        with pytest.raises(TokenConfigurationError):
            _service(access_ttl_seconds=ttl)


def test_issue_and_decode_access_token_roundtrip():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    service = JwtTokenService(SecretStr(SIGNING_KEY), access_ttl_seconds=900)

    token, issued = service.issue_access_token(
        user_id=USER_ID,
        tenant_id=TENANT_ID,
        session_id=SESSION_ID,
        session_version=3,
        role=Role.CONSUMER,
        now=now,
    )
    claims = service.decode_access_token(token)

    assert isinstance(token, str) and token.count(".") == 2
    assert claims.user_id == USER_ID
    assert claims.tenant_id == TENANT_ID
    assert claims.session_id == SESSION_ID
    assert claims.session_version == 3
    assert claims.role is Role.CONSUMER
    assert claims.jti == issued.jti and len(claims.jti) == 36
    assert claims.issued_at == now
    assert claims.expires_at == now + timedelta(seconds=900)


def test_each_issued_token_has_unique_jti():
    service = _service()
    first, first_claims = service.issue_access_token(
        user_id=USER_ID,
        tenant_id=TENANT_ID,
        session_id=SESSION_ID,
        session_version=1,
        role="consumer",
    )
    second, second_claims = service.issue_access_token(
        user_id=USER_ID,
        tenant_id=TENANT_ID,
        session_id=SESSION_ID,
        session_version=1,
        role="consumer",
    )

    assert first != second
    assert first_claims.jti != second_claims.jti


def test_expired_access_token_is_rejected():
    service = _service(access_ttl_seconds=60)
    past = datetime.now(timezone.utc) - timedelta(seconds=120)
    token, _ = service.issue_access_token(
        user_id=USER_ID,
        tenant_id=TENANT_ID,
        session_id=SESSION_ID,
        session_version=1,
        role=Role.CONSUMER,
        now=past,
    )

    with pytest.raises(AccessTokenExpiredError):
        service.decode_access_token(token)


def test_tampered_or_wrong_key_tokens_are_rejected():
    service = _service()
    token, _ = service.issue_access_token(
        user_id=USER_ID,
        tenant_id=TENANT_ID,
        session_id=SESSION_ID,
        session_version=1,
        role=Role.CONSUMER,
    )

    with pytest.raises(InvalidAccessTokenError):
        service.decode_access_token(token + "x")
    with pytest.raises(InvalidAccessTokenError):
        JwtTokenService(SIGNING_KEY + "-different").decode_access_token(token)


def test_issuer_and_audience_are_enforced():
    token, _ = _service().issue_access_token(
        user_id=USER_ID,
        tenant_id=TENANT_ID,
        session_id=SESSION_ID,
        session_version=1,
        role=Role.CONSUMER,
    )

    with pytest.raises(InvalidAccessTokenError):
        _service(issuer="other-issuer").decode_access_token(token)
    with pytest.raises(InvalidAccessTokenError):
        _service(audience="other-audience").decode_access_token(token)


def test_wrong_token_use_or_algorithm_is_rejected():
    service = _service()
    now = int(datetime.now(timezone.utc).timestamp())
    base_payload = {
        "iss": "commercemind-api",
        "aud": "commercemind-web",
        "sub": str(USER_ID),
        "tid": str(TENANT_ID),
        "sid": str(SESSION_ID),
        "sv": 1,
        "role": "consumer",
        "jti": str(uuid4()),
        "iat": now,
        "exp": now + 900,
    }
    wrong_use = jwt.encode(
        {**base_payload, "token_use": "refresh"},
        SIGNING_KEY,
        algorithm="HS256",
    )
    wrong_alg = jwt.encode(
        {**base_payload, "token_use": "access"},
        SIGNING_KEY,
        algorithm="HS512",
    )

    with pytest.raises(InvalidAccessTokenError):
        service.decode_access_token(wrong_use)
    with pytest.raises(InvalidAccessTokenError):
        service.decode_access_token(wrong_alg)
    with pytest.raises(InvalidAccessTokenError):
        service.decode_access_token("not-a-jwt")


def test_refresh_token_is_opaque_and_only_digest_is_stable():
    raw, digest = generate_refresh_token()

    assert len(raw) >= 48
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    assert raw != digest
    assert hash_refresh_token(raw) == digest
    other_raw, other_digest = generate_refresh_token()
    assert other_raw != raw and other_digest != digest
    with pytest.raises(ValueError):
        hash_refresh_token("")
