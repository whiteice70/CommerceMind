from __future__ import annotations

import pytest

from app.iam.passwords import PasswordPolicyError, hash_password, verify_password


def test_hash_and_verify_roundtrip():
    password = "correct horse battery staple"
    hashed = hash_password(password, rounds=4)

    assert hashed.startswith("$2b$04$")
    assert password not in hashed
    assert verify_password(password, hashed) is True
    assert verify_password("wrong password", hashed) is False


def test_same_password_gets_unique_salted_hashes():
    first = hash_password("same-password-123", rounds=4)
    second = hash_password("same-password-123", rounds=4)

    assert first != second
    assert verify_password("same-password-123", first) is True
    assert verify_password("same-password-123", second) is True


@pytest.mark.parametrize("password", ["", "a" * 73, "密" * 25])
def test_hash_rejects_empty_or_overlong_passwords(password):
    with pytest.raises(PasswordPolicyError):
        hash_password(password, rounds=4)


def test_hash_allows_72_utf8_bytes():
    password = "密" * 24  # 24 * 3 = 72 bytes
    hashed = hash_password(password, rounds=4)

    assert verify_password(password, hashed) is True
    assert verify_password(password + "x", hashed) is False


@pytest.mark.parametrize("rounds", [3, 32, 0, -1, True, 4.5])
def test_hash_rejects_invalid_rounds(rounds):
    with pytest.raises(ValueError):
        hash_password("valid-password", rounds=rounds)


@pytest.mark.parametrize(
    "stored",
    [None, "", "not-a-bcrypt-hash", "$2b$04$short", "plaintext-password"],
)
def test_verify_returns_false_for_missing_or_malformed_hash(stored):
    assert verify_password("valid-password", stored) is False


def test_verify_returns_false_for_empty_password():
    hashed = hash_password("valid-password", rounds=4)
    assert verify_password("", hashed) is False
