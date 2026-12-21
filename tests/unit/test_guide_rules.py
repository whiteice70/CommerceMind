from __future__ import annotations

from uuid import UUID

import pytest
from pydantic import ValidationError

from app.agent.rules import interpret_message, parse_ordinal
from app.agent.state import (
    PatchConflictError,
    PatchValidationError,
    ShoppingContext,
    ShoppingPatch,
    StaleGoalPatchError,
    apply_shopping_patch,
    compute_pending_fields,
    context_from_state,
    parse_patch,
    serialize_context,
)

GOAL_ID = "77777777-7777-4777-8777-777777777777"


def _context(**overrides) -> ShoppingContext:
    data = {
        "goal_id": UUID(GOAL_ID),
        "version": 1,
        "category": "laptop",
        "budget_max_minor": 600000,
        "usage": ["programming"],
        "memory_min_gb": None,
        "storage_min_gb": None,
    }
    data.update(overrides)
    return ShoppingContext(**data)


def _apply(context, text):
    interpretation = interpret_message(text, current_context=context)
    assert interpretation.intent == "shopping"
    return apply_shopping_patch(
        context,
        interpretation.patch,
        expected_goal_id=context.goal_id if context else None,
        expected_version=context.version if context else None,
    )


def test_a01_first_message_extracts_budget_usage_and_default_laptop():
    interpretation = interpret_message("6000 以内，写 Python")
    assert interpretation.intent == "shopping"
    assert interpretation.patch is not None
    assert interpretation.patch.set == {
        "category": "laptop",
        "budget_max_minor": 600000,
    }
    assert interpretation.patch.add == {"usage": ["programming"]}

    context = apply_shopping_patch(
        None,
        interpretation.patch,
        expected_goal_id=None,
        expected_version=None,
    )
    assert context.category == "laptop"
    assert context.budget_max_minor == 600000
    assert context.budget_unlimited is False
    assert context.usage == ["programming"]
    assert context.memory_min_gb is None
    assert context.version == 1
    assert context.goal_id is not None
    assert context.pending_fields == []


def test_a01_memory_patch_preserves_budget_and_usage_and_increments_version():
    context = _apply(None, "6000 以内，写 Python")
    updated = _apply(context, "内存至少 32GB")
    assert updated.goal_id == context.goal_id
    assert updated.version == 2
    assert updated.category == "laptop"
    assert updated.budget_max_minor == 600000
    assert updated.usage == ["programming"]
    assert updated.memory_min_gb == 32
    assert updated.pending_fields == []


def test_a02_budget_change_keeps_usage_and_memory():
    context = _apply(_apply(None, "6000 以内，写 Python"), "内存至少 32GB")
    updated = _apply(context, "再轻一点，预算改为 5000")
    assert updated.version == 3
    assert updated.goal_id == context.goal_id
    assert updated.budget_max_minor == 500000
    assert updated.usage == ["programming"]
    assert updated.memory_min_gb == 32
    assert updated.category == "laptop"
    assert updated.budget_unlimited is False


def test_a03_storage_is_not_mapped_to_budget_or_memory():
    context = _apply(_apply(None, "6000 以内，写 Python"), "内存至少 32GB")
    assert context.budget_max_minor == 600000
    updated = _apply(context, "要 512GB 硬盘")
    assert updated.version == 3
    assert updated.storage_min_gb == 512
    assert updated.budget_max_minor == 600000
    assert updated.memory_min_gb == 32
    assert updated.usage == ["programming"]

    unlimited = _apply(updated, "预算不限")
    assert unlimited.version == 4
    assert unlimited.budget_max_minor is None
    assert unlimited.budget_unlimited is True
    assert unlimited.storage_min_gb == 512
    assert unlimited.memory_min_gb == 32
    assert unlimited.usage == ["programming"]


def test_storage_tb_is_converted_to_gb_without_touching_other_fields():
    context = _context()
    updated = _apply(context, "1TB 硬盘")
    assert updated.storage_min_gb == 1024
    assert updated.budget_max_minor == 600000
    assert updated.memory_min_gb is None


def test_a16_bare_gigabytes_in_laptop_message_become_memory():
    context = apply_shopping_patch(
        None,
        interpret_message("电脑 6000 元、32GB").patch,
        expected_goal_id=None,
        expected_version=None,
    )
    assert context.category == "laptop"
    assert context.budget_max_minor == 600000
    assert context.memory_min_gb == 32
    assert context.usage == []
    assert context.storage_min_gb is None


def test_a16_category_switch_creates_new_goal_and_clears_old_fields():
    old = _apply(_apply(None, "电脑 6000 元、32GB"), "写 Python")
    assert old.memory_min_gb == 32
    assert old.usage == ["programming"]
    switched = _apply(old, "买鼠标")
    assert switched.goal_id != old.goal_id
    assert switched.version == 1
    assert switched.category == "mouse"
    assert switched.budget_max_minor is None
    assert switched.budget_unlimited is False
    assert switched.memory_min_gb is None
    assert switched.storage_min_gb is None
    assert switched.usage == []
    assert switched.pending_fields == ["budget_max_minor"]

    budgeted = _apply(switched, "预算 200")
    assert budgeted.goal_id == switched.goal_id
    assert budgeted.version == 2
    assert budgeted.category == "mouse"
    assert budgeted.budget_max_minor == 20000
    assert budgeted.memory_min_gb is None
    assert budgeted.usage == []
    assert budgeted.pending_fields == []


def test_a16_stale_patch_for_old_goal_is_rejected():
    old = _apply(None, "电脑 6000 元、32GB")
    switched = _apply(old, "买鼠标")
    stale_patch = parse_patch({"set": {"memory_min_gb": 64, "budget_max_minor": 800000}})
    with pytest.raises(StaleGoalPatchError) as excinfo:
        apply_shopping_patch(
            switched,
            stale_patch,
            expected_goal_id=old.goal_id,
            expected_version=old.version,
        )
    assert excinfo.value.code == "STALE_GOAL_PATCH"
    assert switched.memory_min_gb is None
    assert switched.category == "mouse"
    assert switched.budget_max_minor is None

    with pytest.raises(StaleGoalPatchError):
        apply_shopping_patch(
            switched,
            stale_patch,
            expected_goal_id=switched.goal_id,
            expected_version=old.version + 1,
        )


def test_category_switch_carries_only_explicit_fields_from_same_patch():
    old = _apply(_apply(None, "电脑 6000 元、32GB"), "写 Python")
    patch = parse_patch(
        {
            "set": {"category": "mouse", "budget_max_minor": 20000},
            "add": {"usage": ["office"]},
        }
    )
    switched = apply_shopping_patch(
        old,
        patch,
        expected_goal_id=old.goal_id,
        expected_version=old.version,
    )
    assert switched.goal_id != old.goal_id
    assert switched.category == "mouse"
    assert switched.budget_max_minor == 20000
    assert switched.usage == ["office"]
    assert switched.memory_min_gb is None


def test_patch_requires_expected_goal_and_version():
    context = _context()
    patch = parse_patch({"set": {"memory_min_gb": 32}})
    with pytest.raises(PatchValidationError):
        apply_shopping_patch(context, patch)
    with pytest.raises(StaleGoalPatchError):
        apply_shopping_patch(
            None, patch, expected_goal_id=GOAL_ID, expected_version=1
        )
    with pytest.raises(PatchValidationError):
        apply_shopping_patch(context, patch, expected_goal_id="bad", expected_version=1)


def test_usage_add_remove_clear_and_clear_scalar_operations():
    context = _context(usage=["programming"])
    patch = parse_patch(
        {
            "add": {"usage": ["office", "gaming"]},
            "set": {"memory_min_gb": 16},
        }
    )
    added = apply_shopping_patch(
        context, patch, expected_goal_id=context.goal_id, expected_version=1
    )
    assert added.usage == ["programming", "office", "gaming"]
    assert added.memory_min_gb == 16
    assert added.version == 2

    removed = apply_shopping_patch(
        added,
        parse_patch({"remove": {"usage": ["office"]}}),
        expected_goal_id=added.goal_id,
        expected_version=added.version,
    )
    assert removed.usage == ["programming", "gaming"]

    cleared = apply_shopping_patch(
        removed,
        parse_patch({"clear": {"usage", "memory_min_gb"}}),
        expected_goal_id=removed.goal_id,
        expected_version=removed.version,
    )
    assert cleared.usage == []
    assert cleared.memory_min_gb is None
    assert cleared.budget_max_minor == 600000


def test_noop_patch_keeps_version_and_real_change_increments():
    context = _context(memory_min_gb=32)
    noop = apply_shopping_patch(
        context,
        parse_patch({"set": {"memory_min_gb": 32}}),
        expected_goal_id=context.goal_id,
        expected_version=context.version,
    )
    assert noop.version == context.version
    changed = apply_shopping_patch(
        context,
        parse_patch({"set": {"memory_min_gb": 64}}),
        expected_goal_id=context.goal_id,
        expected_version=context.version,
    )
    assert changed.version == context.version + 1
    assert changed.memory_min_gb == 64


def test_patch_conflicts_and_validation_errors():
    conflict_cases = [
        {"set": {"budget_max_minor": 1000}, "unlimited": {"budget_max_minor"}},
        {"set": {"memory_min_gb": 32}, "clear": {"memory_min_gb"}},
        {"clear": {"budget_max_minor"}, "unlimited": {"budget_max_minor"}},
        {"clear": {"usage"}, "add": {"usage": ["office"]}},
        {"add": {"usage": ["office"]}, "remove": {"usage": ["office"]}},
    ]
    for payload in conflict_cases:
        with pytest.raises(PatchConflictError):
            parse_patch(payload)

    invalid_cases = [
        {"set": {"unknown": 1}},
        {"set": {"usage": ["office"]}},
        {"add": {"category": ["laptop"]}},
        {"add": {"usage": ["unknown"]}},
        {"remove": {"usage": []}},
        {"clear": {"unknown"}},
        {"unlimited": {"memory_min_gb"}},
        {"extra": {}},
    ]
    for payload in invalid_cases:
        with pytest.raises(PatchValidationError):
            parse_patch(payload)


def test_apply_validates_scalar_ranges_and_types():
    context = _context()
    invalid_patches = [
        {"set": {"memory_min_gb": -1}},
        {"set": {"memory_min_gb": True}},
        {"set": {"memory_min_gb": "32"}},
        {"set": {"budget_max_minor": 0}},
        {"set": {"category": "Laptop"}},
        {"set": {"storage_min_gb": 2_000_000}},
    ]
    for payload in invalid_patches:
        with pytest.raises(PatchValidationError):
            apply_shopping_patch(
                context,
                parse_patch(payload),
                expected_goal_id=context.goal_id,
                expected_version=context.version,
            )


def test_context_model_rejects_both_capped_and_unlimited_budget():
    with pytest.raises(ValidationError):
        _context(budget_max_minor=100, budget_unlimited=True)
    with pytest.raises(ValidationError):
        _context(usage=["unknown"])


def test_pending_fields_and_serialization_roundtrip():
    assert compute_pending_fields(
        category=None, budget_max_minor=None, budget_unlimited=False
    ) == ["category"]
    assert compute_pending_fields(
        category="mouse", budget_max_minor=None, budget_unlimited=False
    ) == ["budget_max_minor"]
    assert compute_pending_fields(
        category="mouse", budget_max_minor=20000, budget_unlimited=False
    ) == []
    assert compute_pending_fields(
        category="mouse", budget_max_minor=None, budget_unlimited=True
    ) == []
    context = _context(memory_min_gb=32, storage_min_gb=512)
    raw = serialize_context(context)
    assert raw["goal_id"] == GOAL_ID
    assert raw["memory_min_gb"] == 32
    assert context_from_state(raw) == context
    assert context_from_state(None) is None
    assert serialize_context(None) is None
    with pytest.raises(PatchValidationError):
        context_from_state({"bad": "shape"})


def test_budget_parsing_formats():
    base = _context()
    for text, expected in (
        ("预算改为 5000", 500000),
        ("预算 200", 20000),
        ("预算为5799元", 579900),
        ("不超过 6000 元", 600000),
        ("最多 5500", 550000),
        ("6000以内", 600000),
        ("预算 0.5 元", 50),
    ):
        updated = _apply(base, text)
        assert updated.budget_max_minor == expected, text


def test_budget_and_memory_conflicts_raise():
    base = _context()
    with pytest.raises(PatchConflictError):
        interpret_message("预算不限，预算改为 5000", current_context=base)
    with pytest.raises(PatchConflictError):
        interpret_message("预算改为 5000，预算 6000", current_context=base)
    with pytest.raises(PatchConflictError):
        interpret_message("内存 32GB，内存 64GB", current_context=base)
    malformed = interpret_message("预算改为 5000.999", current_context=base)
    assert malformed.intent == "clarify" and malformed.patch is None
    with pytest.raises(PatchConflictError):
        interpret_message("电脑和鼠标", current_context=base)


def test_policy_ordinal_clarify_intents():
    policy = interpret_message("查一下退货政策", current_context=_context())
    assert policy.intent == "policy" and policy.patch is None
    for text, ordinal in (
        ("第二款是什么", 2),
        ("第二款呢", 2),
        ("第1款", 1),
        ("第三个", 3),
        ("第五台", 5),
        ("第十款", 10),
        ("第十二款", None),
    ):
        if ordinal is None:
            assert parse_ordinal(text) is None
        else:
            interpretation = interpret_message(text)
            assert interpretation.intent == "reference"
            assert interpretation.ordinal == ordinal
    for text in ("你好", "便宜一点", ""):
        interpretation = interpret_message(text, current_context=_context())
        assert interpretation.intent == "clarify"


def test_unknown_message_does_not_change_existing_context():
    context = _context()
    for text in ("再轻一点", "你好"):
        interpretation = interpret_message(text, current_context=context)
        assert interpretation.intent == "clarify"
        assert interpretation.patch is None


def test_patch_parse_accepts_existing_patch_and_rejects_bad_shape():
    patch = parse_patch({"set": {"memory_min_gb": 32}})
    assert parse_patch(patch) is patch
    with pytest.raises(PatchValidationError):
        parse_patch("not-a-mapping")
    with pytest.raises(ValidationError):
        ShoppingPatch.model_validate({"set": {"memory_min_gb": 32}, "bad": 1})
