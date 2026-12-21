"""bcrypt password hashing and verification helpers."""
from __future__ import annotations

import bcrypt

MAX_PASSWORD_BYTES = 72
MIN_BCRYPT_ROUNDS = 4
MAX_BCRYPT_ROUNDS = 31
DEFAULT_BCRYPT_ROUNDS = 12


class PasswordPolicyError(ValueError):
    """Raised when a password cannot be safely passed to bcrypt."""


def _encode_password(password: str) -> bytes:
    if not isinstance(password, str) or password == "":
        raise PasswordPolicyError("password must not be empty")
    encoded = password.encode("utf-8")
    if len(encoded) > MAX_PASSWORD_BYTES:
        raise PasswordPolicyError("password must be at most 72 UTF-8 bytes")
    return encoded


def hash_password(password: str, *, rounds: int = DEFAULT_BCRYPT_ROUNDS) -> str:
    """Hash a password with bcrypt; returns a ``$2b$`` hash string."""
    if (
        isinstance(rounds, bool)
        or not isinstance(rounds, int)
        or not (MIN_BCRYPT_ROUNDS <= rounds <= MAX_BCRYPT_ROUNDS)
    ):
        raise ValueError("bcrypt rounds must be an integer between 4 and 31")
    encoded = _encode_password(password)
    salt = bcrypt.gensalt(rounds=rounds)
    return bcrypt.hashpw(encoded, salt).decode("ascii")


def verify_password(password: str, password_hash: str | None) -> bool:
    """Verify a password against a stored bcrypt hash, never raising on bad input."""
    if not isinstance(password, str) or password == "":
        return False
    if not isinstance(password_hash, str) or password_hash == "":
        return False
    try:
        encoded = password.encode("utf-8")
        if len(encoded) > MAX_PASSWORD_BYTES:
            return False
        return bcrypt.checkpw(encoded, password_hash.encode("ascii"))
    except (ValueError, TypeError, UnicodeError):
        return False
