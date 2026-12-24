"""Guard for long-term preference payloads while long-term memory is disabled.

``ENABLE_LONG_MEMORY=0`` is the default. Any legacy or replayed state/context
payload that carries long-term preference fields is dropped before it can enter
the prompt, shopping context, ranking, checkpoint or shared FAQ answer; the
caller's explicit input in the current turn remains effective. The guard only
records generic key names/counts, never preference values.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

LONG_TERM_PREFERENCE_KEYS = frozenset(
    {
        "long_term_preferences",
        "long_term_preference",
        "long_term_memory",
        "long_term_profile",
        "preferences",
        "user_preferences",
        "user_profile",
        "preference_profile",
        "preference_store",
        "memory_preferences",
    }
)
_CONTAINER_KEYS = frozenset(
    {"shopping_context", "long_term_context", "user_context", "context", "memory"}
)


def strip_long_term_preferences(
    value: Any,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Return a copy without long-term preference fields and dropped names."""
    if not isinstance(value, Mapping):
        return {}, ()
    cleaned: dict[str, Any] = {}
    dropped: list[str] = []
    for key, item in value.items():
        name = str(key)
        if name in LONG_TERM_PREFERENCE_KEYS:
            dropped.append(name)
            continue
        if name in _CONTAINER_KEYS and isinstance(item, Mapping):
            nested_clean, nested_dropped = strip_long_term_preferences(item)
            cleaned[key] = nested_clean
            dropped.extend(f"{name}.{nested}" for nested in nested_dropped)
            continue
        cleaned[key] = item
    return cleaned, tuple(dropped)
