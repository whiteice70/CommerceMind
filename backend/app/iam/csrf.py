"""CSRF token derivation bound to the current refresh token."""
from __future__ import annotations

import hashlib
import hmac

from pydantic import SecretStr

from .tokens import MIN_SIGNING_KEY_BYTES, TokenConfigurationError


class CsrfTokenService:
    """Derive a per-session CSRF token as HMAC(derived_key, refresh_token).

    The CSRF token rotates automatically whenever the refresh token rotates, so
    stale cookies or headers cannot be replayed after logout/switch/rotation.
    """

    def __init__(self, signing_key: str | SecretStr) -> None:
        key = (
            signing_key.get_secret_value()
            if isinstance(signing_key, SecretStr)
            else signing_key
        )
        if not isinstance(key, str) or len(key.encode("utf-8")) < MIN_SIGNING_KEY_BYTES:
            raise TokenConfigurationError(
                "CSRF signing key must be at least 32 bytes"
            )
        self._key = hmac.new(
            key.encode("utf-8"), b"commercemind-csrf-token-v1", hashlib.sha256
        ).digest()

    def issue(self, refresh_token: str) -> str:
        if not isinstance(refresh_token, str) or not refresh_token:
            raise ValueError("refresh token must not be empty")
        return hmac.new(
            self._key, refresh_token.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def issue_for_refresh_token(self, refresh_token: str) -> str:
        return self.issue(refresh_token)

    def verify(self, refresh_token: str | None, csrf_token: str | None) -> bool:
        if (
            not isinstance(refresh_token, str)
            or not refresh_token
            or not isinstance(csrf_token, str)
            or not csrf_token
        ):
            return False
        expected = self.issue(refresh_token)
        return hmac.compare_digest(expected, csrf_token)
