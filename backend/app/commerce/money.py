"""Money helpers: parse yuan inputs and store integer minor units.

Floating point inputs are rejected on purpose: binary floats cannot represent
decimal prices exactly. All persisted prices are integer minor units plus an
explicit uppercase ISO currency code.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

_CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")
_YUAN_PATTERN = re.compile(r"^(0|[1-9][0-9]{0,9})(?:\.([0-9]{1,2}))?$")
MAX_MINOR = 2_000_000_000


class MoneyFormatError(ValueError):
    """Money or currency input is malformed or out of bounds."""


def normalize_currency(value: Any) -> str:
    if not isinstance(value, str) or not _CURRENCY_PATTERN.fullmatch(value):
        raise MoneyFormatError("currency must be a three-letter uppercase code")
    return value


def yuan_to_minor(value: Any, *, currency: str = "CNY") -> int:
    """Convert a yuan amount to integer minor units (fen) without floats.

    Accepts an integer number of yuan, a decimal string with at most two
    fractional digits, or an exact :class:`Decimal`. ``float`` is rejected.
    """
    normalize_currency(currency)
    if isinstance(value, bool):
        raise MoneyFormatError("yuan amount must not be a boolean")
    if isinstance(value, float):
        raise MoneyFormatError("yuan amount must not be a float")
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, Decimal):
        if not value.is_finite():
            raise MoneyFormatError("yuan amount must be finite")
        text = format(value, "f")
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise MoneyFormatError("yuan amount must be a string, integer or Decimal")
    match = _YUAN_PATTERN.fullmatch(text)
    if match is None:
        raise MoneyFormatError(
            "yuan amount must be a non-negative decimal with at most two decimals"
        )
    whole = int(match.group(1))
    fraction = (match.group(2) or "").ljust(2, "0")
    minor = whole * 100 + int(fraction or "0")
    if minor > MAX_MINOR:
        raise MoneyFormatError("yuan amount exceeds the supported maximum")
    return minor


def minor_to_yuan_text(minor: int, *, currency: str = "CNY") -> str:
    """Render integer minor units back to an exact two-decimal yuan string."""
    normalize_currency(currency)
    if isinstance(minor, bool) or not isinstance(minor, int) or minor < 0:
        raise MoneyFormatError("minor amount must be a non-negative integer")
    return f"{minor // 100}.{minor % 100:02d}"
