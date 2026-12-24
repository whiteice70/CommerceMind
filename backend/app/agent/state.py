"""Shopping context and Pydantic field-patch model for the rule graph.

Patch operations:
- ``set``: replace a single value
- ``add`` / ``remove``: modify a collection (``usage``)
- ``clear``: remove a field value
- ``unlimited``: explicitly mark the budget as unlimited

Unmentioned fields keep their previous values. Applying a patch always checks
the caller's expected ``goal_id`` and ``version`` so a stale patch can never
pollute a newly created goal.
"""
from __future__ import annotations

import builtins
import json
import re
from collections.abc import Mapping
from typing import Any, Set
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.commerce.money import MAX_MINOR

_CATEGORY_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_SCALAR_FIELDS = frozenset(
    {"category", "budget_max_minor", "memory_min_gb", "storage_min_gb"}
)
_COLLECTION_FIELDS = frozenset({"usage"})
_CLEARABLE_FIELDS = _SCALAR_FIELDS | _COLLECTION_FIELDS | {"budget_unlimited"}
_UNLIMITED_FIELDS = frozenset({"budget_max_minor"})
ALLOWED_USAGE = frozenset({"programming", "office", "gaming", "study", "design"})
MAX_MEMORY_GB = 1_000_000
MAX_STORAGE_GB = 1_000_000


class PatchValidationError(ValueError):
    """Patch structure or value is invalid."""

    code = "PATCH_INVALID"


class PatchConflictError(PatchValidationError):
    """The same field has conflicting operations in one patch."""

    code = "PATCH_CONFLICT"


class StaleGoalPatchError(PatchValidationError):
    """Patch was prepared for a different goal id or version."""

    code = "STALE_GOAL_PATCH"


class ShoppingContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    goal_id: UUID
    version: int = Field(ge=1)
    category: str | None = None
    budget_max_minor: int | None = Field(default=None, ge=1, le=MAX_MINOR)
    budget_unlimited: bool = False
    usage: list[str] = Field(default_factory=list)
    memory_min_gb: int | None = Field(default=None, ge=0, le=MAX_MEMORY_GB)
    storage_min_gb: int | None = Field(default=None, ge=0, le=MAX_STORAGE_GB)
    pending_fields: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_budget_state(self) -> "ShoppingContext":
        if self.budget_unlimited and self.budget_max_minor is not None:
            raise ValueError("budget cannot be both capped and unlimited")
        if any(usage not in ALLOWED_USAGE for usage in self.usage):
            raise ValueError("usage contains an unsupported tag")
        return self


class ShoppingPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    set: dict[str, Any] = Field(default_factory=dict)
    add: dict[str, list[str]] = Field(default_factory=dict)
    remove: dict[str, list[str]] = Field(default_factory=dict)
    clear: Set[str] = Field(default_factory=builtins.set)
    unlimited: Set[str] = Field(default_factory=builtins.set)

    @model_validator(mode="after")
    def _validate_operations(self) -> "ShoppingPatch":
        for field in self.set:
            if field not in _SCALAR_FIELDS:
                raise ValueError(f"field {field} cannot be set")
        for field, values in self.add.items():
            if field not in _COLLECTION_FIELDS:
                raise ValueError(f"field {field} cannot be added")
            if not values or any(
                not isinstance(v, str) or v not in ALLOWED_USAGE for v in values
            ):
                raise ValueError(f"invalid values for add.{field}")
        for field, values in self.remove.items():
            if field not in _COLLECTION_FIELDS:
                raise ValueError(f"field {field} cannot be removed")
            if not values or any(
                not isinstance(v, str) or v not in ALLOWED_USAGE for v in values
            ):
                raise ValueError(f"invalid values for remove.{field}")
        for field in self.clear:
            if field not in _CLEARABLE_FIELDS:
                raise ValueError(f"field {field} cannot be cleared")
        for field in self.unlimited:
            if field not in _UNLIMITED_FIELDS:
                raise ValueError(f"field {field} cannot be unlimited")

        # Conflicts: the same field operated on by incompatible operations.
        scalar_ops: dict[str, Set[str]] = {}
        for field in self.set:
            scalar_ops.setdefault(field, builtins.set()).add("set")
        for field in self.clear:
            if field in _SCALAR_FIELDS:
                scalar_ops.setdefault(field, builtins.set()).add("clear")
        for field in self.unlimited:
            scalar_ops.setdefault(field, builtins.set()).add("unlimited")
        for field, ops in scalar_ops.items():
            if len(ops) > 1:
                raise ValueError(f"conflicting operations for field {field}")

        if "usage" in self.clear and (
            "usage" in self.add or "usage" in self.remove
        ):
            raise ValueError("conflicting operations for field usage")
        for field in _COLLECTION_FIELDS:
            overlap = builtins.set(self.add.get(field, [])) & builtins.set(self.remove.get(field, []))
            if overlap:
                raise ValueError(f"conflicting operations for field {field}")
        return self


def parse_patch(data: Mapping[str, Any] | ShoppingPatch) -> ShoppingPatch:
    if isinstance(data, ShoppingPatch):
        return data
    if not isinstance(data, Mapping):
        raise PatchValidationError("patch must be a mapping")
    try:
        return ShoppingPatch.model_validate(dict(data))
    except ValidationError as exc:
        text = str(exc)
        if "conflicting operations" in text:
            raise PatchConflictError("patch contains conflicting field operations") from None
        raise PatchValidationError("patch is invalid") from None


def compute_pending_fields(
    *, category: str | None, budget_max_minor: int | None, budget_unlimited: bool
) -> list[str]:
    pending: list[str] = []
    if category is None:
        pending.append("category")
    elif budget_max_minor is None and not budget_unlimited:
        pending.append("budget_max_minor")
    return pending


def _validate_scalar(field: str, value: Any) -> Any:
    if field == "category":
        if not isinstance(value, str) or not _CATEGORY_PATTERN.fullmatch(value):
            raise PatchValidationError("category is invalid")
        return value
    if field == "budget_max_minor":
        if isinstance(value, bool) or not isinstance(value, int):
            raise PatchValidationError("budget_max_minor must be an integer")
        if not 1 <= value <= MAX_MINOR:
            raise PatchValidationError("budget_max_minor is out of range")
        return value
    if field in ("memory_min_gb", "storage_min_gb"):
        if isinstance(value, bool) or not isinstance(value, int):
            raise PatchValidationError(f"{field} must be an integer")
        limit = MAX_MEMORY_GB if field == "memory_min_gb" else MAX_STORAGE_GB
        if not 0 <= value <= limit:
            raise PatchValidationError(f"{field} is out of range")
        return value
    raise PatchValidationError(f"field {field} cannot be set")


def _apply_operations(
    base: ShoppingContext, patch: ShoppingPatch, *, increment_version: bool
) -> ShoppingContext:
    data = base.model_dump()
    # clear operations
    for field in patch.clear:
        if field == "usage":
            data["usage"] = []
        elif field == "budget_unlimited":
            data["budget_unlimited"] = False
        else:
            data[field] = None
        if field == "budget_max_minor":
            data["budget_unlimited"] = False
    # set operations
    for field, value in patch.set.items():
        validated = _validate_scalar(field, value)
        data[field] = validated
        if field == "budget_max_minor":
            data["budget_unlimited"] = False
    # unlimited operations
    for field in patch.unlimited:
        if field == "budget_max_minor":
            data["budget_max_minor"] = None
            data["budget_unlimited"] = True
    # collection operations
    usage = list(data.get("usage", []))
    for value in patch.add.get("usage", []):
        if value not in usage:
            usage.append(value)
    for value in patch.remove.get("usage", []):
        if value in usage:
            usage.remove(value)
    data["usage"] = usage
    if data["budget_unlimited"] and data["budget_max_minor"] is not None:
        raise PatchConflictError("budget cannot be both capped and unlimited")

    pending = compute_pending_fields(
        category=data["category"],
        budget_max_minor=data["budget_max_minor"],
        budget_unlimited=bool(data["budget_unlimited"]),
    )
    comparable_before = base.model_dump(exclude={"version", "pending_fields"})
    comparable_after = {
        key: value
        for key, value in data.items()
        if key not in ("version", "pending_fields")
    }
    changed = comparable_before != comparable_after
    data["pending_fields"] = pending
    data["version"] = base.version + 1 if (changed and increment_version) else base.version
    return ShoppingContext.model_validate(data)


def apply_shopping_patch(
    context: ShoppingContext | None,
    patch: ShoppingPatch,
    *,
    expected_goal_id: UUID | str | None = None,
    expected_version: int | None = None,
) -> ShoppingContext:
    """Apply a patch after checking the expected goal id and version.

    Switching to an explicit different category creates a brand-new goal:
    old hard conditions, usage, preferences and pending fields are discarded;
    only fields explicitly present in the same patch are carried into the
    new goal.
    """
    if context is None:
        if expected_goal_id is not None or expected_version is not None:
            raise StaleGoalPatchError("expected goal was not found")
    else:
        if expected_goal_id is None or expected_version is None:
            raise PatchValidationError(
                "expected_goal_id and expected_version are required"
            )
        try:
            expected_uuid = UUID(str(expected_goal_id))
        except (ValueError, AttributeError, TypeError):
            raise PatchValidationError("expected_goal_id is invalid") from None
        if (
            context.goal_id != expected_uuid
            or context.version != expected_version
        ):
            raise StaleGoalPatchError(
                "shopping goal changed; stale patch was rejected"
            )

    requested_category = patch.set.get("category")
    if requested_category is not None:
        _validate_scalar("category", requested_category)

    is_switch = context is None or (
        requested_category is not None and requested_category != context.category
    )
    if is_switch:
        new_base = ShoppingContext(
            goal_id=uuid4(),
            version=1,
            category=requested_category,
        )
        # Category is already applied to the new goal; ignore the rest of the
        # old context and apply only the remaining operations from this patch.
        remaining = patch.model_copy(
            update={"set": {k: v for k, v in patch.set.items() if k != "category"}}
        )
        if remaining.set or remaining.add or remaining.remove or remaining.clear or remaining.unlimited:
            return _apply_operations(new_base, remaining, increment_version=False)
        pending = compute_pending_fields(
            category=new_base.category,
            budget_max_minor=new_base.budget_max_minor,
            budget_unlimited=new_base.budget_unlimited,
        )
        return new_base.model_copy(update={"pending_fields": pending})

    assert context is not None
    return _apply_operations(context, patch, increment_version=True)


def serialize_context(context: ShoppingContext | None) -> dict[str, Any] | None:
    if context is None:
        return None
    return json.loads(context.model_dump_json())


def context_from_state(raw: Any) -> ShoppingContext | None:
    if raw is None:
        return None
    if isinstance(raw, ShoppingContext):
        return raw
    if isinstance(raw, Mapping):
        from app.agent.preferences import strip_long_term_preferences

        cleaned, _ = strip_long_term_preferences(raw)
        try:
            return ShoppingContext.model_validate(cleaned)
        except ValidationError:
            raise PatchValidationError("stored shopping_context is invalid") from None
    raise PatchValidationError("stored shopping_context is invalid")
