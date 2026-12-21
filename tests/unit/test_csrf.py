from __future__ import annotations

import re

import pytest
from pydantic import SecretStr

from app.iam.csrf import CsrfTokenService
from app.iam.tokens import TokenConfigurationError

KEY = "unit-test-signing-key-0123456789abcdef-0123456789abcdef"


def test_csrf_token_is_bound_to_refresh_token():
    service = CsrfTokenService(KEY)
    token = service.issue_for_refresh_token("refresh-token-one")

    assert re.fullmatch(r"[0-9a-f]{64}", token)
    assert service.verify("refresh-token-one", token) is True
    assert service.verify("refresh-token-two", token) is False
    assert service.verify("refresh-token-one", "wrong-csrf") is False
    assert service.issue_for_refresh_token("refresh-token-two") != token


def test_csrf_token_rotates_with_refresh_token():
    service = CsrfTokenService(SecretStr(KEY))
    first = service.issue("refresh-one")
    second = service.issue("refresh-two")

    assert first != second
    assert service.verify("refresh-one", first) is True
    assert service.verify("refresh-one", second) is False


@pytest.mark.parametrize("csrf", [None, "", "wrong"])
def test_csrf_verify_rejects_missing_or_wrong_values(csrf):
    service = CsrfTokenService(KEY)
    assert service.verify("refresh-token", csrf) is False


@pytest.mark.parametrize("key", ["", "short", "x" * 31])
def test_csrf_service_requires_strong_key(key):
    with pytest.raises(TokenConfigurationError):
        CsrfTokenService(key)
