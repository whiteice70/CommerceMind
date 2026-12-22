"""Deterministic model hint extraction for exact keyword recall."""
from __future__ import annotations

import re

# ASCII model-like phrase containing at least one digit, optionally followed
# by one alphabetic suffix word (e.g. "X1 Carbon", "S14-A", "MateBook 14").
_MODEL_PATTERN = re.compile(
    r"(?<![A-Za-z0-9-])(?:[A-Za-z][A-Za-z0-9-]*\s+)?"
    r"(?=[A-Za-z0-9-]*\d)[A-Za-z0-9][A-Za-z0-9-]*"
    r"(?:\s+[A-Za-z][A-Za-z0-9-]*)?(?![A-Za-z0-9-])"
)
_SPEC_VALUE = re.compile(r"^\d+(?:gb|tb|g|t|hz|w|mah|kg)$", re.IGNORECASE)


def normalize_model(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("model must be a string")
    normalized = " ".join(value.strip().split()).lower()
    if not normalized or len(normalized) > 80 or "\x00" in normalized:
        raise ValueError("model is invalid")
    return normalized


def extract_model_hint(query: str) -> str | None:
    """Extract an explicit model phrase without rewriting its content."""
    if not isinstance(query, str) or not query.strip():
        return None
    match = _MODEL_PATTERN.search(query)
    if match is None:
        return None
    phrase = match.group(0)
    if not re.search(r"[A-Za-z]", phrase) or _SPEC_VALUE.fullmatch(phrase.strip()):
        return None
    try:
        return normalize_model(phrase)
    except ValueError:
        return None


def escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
