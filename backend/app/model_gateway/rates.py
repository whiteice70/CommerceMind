"""Token usage normalization and integer minor-unit cost calculation."""
from __future__ import annotations

from dataclasses import dataclass

MILLION = 1_000_000


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    cached_read_tokens: int = 0
    output_tokens: int = 0

    def __post_init__(self) -> None:
        for name in ("input_tokens", "cached_read_tokens", "output_tokens"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise UsageValidationError(f"{name} must be a non-negative integer")
        if self.cached_read_tokens > self.input_tokens:
            raise UsageValidationError("cached_read_tokens cannot exceed input_tokens")

    @property
    def normal_input_tokens(self) -> int:
        """Uncached input = total input - cached read tokens (A09: 3000)."""
        return self.input_tokens - self.cached_read_tokens

    @property
    def cached_read_ratio(self) -> float | None:
        if self.input_tokens == 0:
            return None
        return self.cached_read_tokens / self.input_tokens

    def to_record(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "normal_input_tokens": self.normal_input_tokens,
            "cached_read_tokens": self.cached_read_tokens,
            "output_tokens": self.output_tokens,
        }


class UsageValidationError(ValueError):
    """Provider usage violates the accounting contract."""


@dataclass(frozen=True)
class RateCard:
    id: str
    provider: str
    model: str
    currency: str
    input_per_million_minor: int
    cached_read_per_million_minor: int
    output_per_million_minor: int
    simulated: bool


def _ceil_million(total_token_minor: int) -> int:
    if total_token_minor < 0:
        raise ValueError("token cost cannot be negative")
    return (total_token_minor + MILLION - 1) // MILLION


def calculate_cost_minor(rate: RateCard, usage: TokenUsage) -> int:
    """Charge normal input, cached reads and output at distinct rates once."""
    numerator = (
        usage.normal_input_tokens * rate.input_per_million_minor
        + usage.cached_read_tokens * rate.cached_read_per_million_minor
        + usage.output_tokens * rate.output_per_million_minor
    )
    return _ceil_million(numerator)


def worst_case_reservation_minor(
    rate: RateCard, *, input_token_limit: int, output_token_limit: int
) -> int:
    """Reserve as if all input is uncached and full output is produced."""
    for value in (input_token_limit, output_token_limit):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError("token limits must be positive integers")
    numerator = (
        input_token_limit * rate.input_per_million_minor
        + output_token_limit * rate.output_per_million_minor
    )
    return _ceil_million(numerator)
