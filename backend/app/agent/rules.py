"""Deterministic rule parsing for the single guide graph (no LLM calls)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from app.agent.state import (
    MAX_STORAGE_GB,
    PatchConflictError,
    PatchValidationError,
    ShoppingContext,
    ShoppingPatch,
    parse_patch,
)
from app.commerce.money import MoneyFormatError, yuan_to_minor

_ORDINAL_RE = re.compile(r"第\s*([一二两三四五六七八九十\d]+)\s*(?:款|个|件|台)")
_ORDINAL_VALUES = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}
_POLICY_RE = re.compile(r"(政策|订单|物流|售后|退货规则|退货流程|保修)")

CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("laptop", ("笔记本", "电脑", "laptop", "notebook")),
    ("mouse", ("鼠标", "mouse")),
    ("keyboard", ("键盘", "keyboard")),
    ("headset", ("耳机", "headset")),
)

USAGE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("programming", ("python", "编程", "写代码", "写程序", "programming")),
    ("office", ("办公", "office")),
    ("gaming", ("游戏", "gaming")),
    ("study", ("学习", "study")),
    ("design", ("设计", "design")),
)

_DISK_BEFORE = re.compile(
    r"(?:硬盘|固态(?:硬盘)?|存储|SSD)\s*(?:容量)?\s*"
    r"(?:要|需要|至少|不小于|为|是|[:：]|>=|≥)?\s*"
    r"(\d+(?:\.\d+)?)\s*(GB|TB|G|T)\b",
    re.IGNORECASE,
)
_DISK_AFTER = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*(GB|TB|G|T)\s*的?\s*(?:硬盘|固态(?:硬盘)?|存储|SSD)",
    re.IGNORECASE,
)
_MEM_BEFORE = re.compile(
    r"(?:内存|运存|RAM)\s*(?:至少|不小于|>=|≥|要|需要)?\s*(\d+)\s*(GB|G)\b",
    re.IGNORECASE,
)
_MEM_AFTER = re.compile(
    r"(?<![\d.])(\d+)\s*(GB|G)\s*(?:内存|运存|RAM)",
    re.IGNORECASE,
)
_MEM_BARE = re.compile(r"(?<![\d.])(\d+)\s*(GB|G)\b", re.IGNORECASE)

_BUDGET_UNLIMITED = re.compile(
    r"(?:预算\s*(?:不限|没有限制|无限制|不设限)|不限预算|没有预算限制|预算无上限)"
)
_BUDGET_PREFIX = re.compile(
    r"预算\s*(?:改为|改成|调整为|调到|变为|设为|为|是|[:：])?\s*"
    r"(\d+(?:\.\d{1,2})?)(?![.\d])\s*(?:元|块钱|块|RMB|CNY)?",
    re.IGNORECASE,
)
_BUDGET_YUAN = re.compile(r"(?<![\d.])(\d+(?:\.\d{1,2})?)(?![.\d])\s*(?:元|块钱|块)")
_BUDGET_WITHIN = re.compile(
    r"(?<![\d.])(\d+(?:\.\d{1,2})?)(?![.\d])\s*(?:元|块钱|块)?\s*(?:以内|以下|之内)"
)
_BUDGET_UP_TO = re.compile(
    r"(?:不超过|最多|不高于|小于等于|≤|<=)\s*(\d+(?:\.\d{1,2})?)(?![.\d])"
    r"\s*(?:元|块钱|块)?"
)


@dataclass(frozen=True)
class Interpretation:
    intent: str
    patch: ShoppingPatch | None = None
    ordinal: int | None = None
    clarification: str | None = None


def parse_ordinal(text: str) -> int | None:
    match = _ORDINAL_RE.search(text)
    if match is None:
        return None
    raw = match.group(1)
    if raw.isdigit():
        value = int(raw)
    else:
        value = _ORDINAL_VALUES.get(raw, 0)
    return value if 1 <= value <= 50 else None


def _capacity_gb(number_text: str, unit: str, *, field: str) -> int:
    try:
        amount = Decimal(number_text)
    except InvalidOperation:
        raise PatchValidationError(f"{field} capacity is invalid") from None
    factor = Decimal(1024) if unit.upper().startswith("T") else Decimal(1)
    total = amount * factor
    if total != total.to_integral_value():
        raise PatchValidationError(f"{field} capacity must convert to integer GB")
    value = int(total)
    if value > MAX_STORAGE_GB:
        raise PatchValidationError(f"{field} capacity is out of range")
    return value


def _extract_storage(text: str) -> tuple[int | None, list[tuple[int, int]]]:
    spans: list[tuple[int, int]] = []
    values: set[int] = set()
    for pattern in (_DISK_BEFORE, _DISK_AFTER):
        for match in pattern.finditer(text):
            if any(match.start() < end and match.end() > start for start, end in spans):
                continue
            spans.append(match.span())
            values.add(
                _capacity_gb(match.group(1), match.group(2), field="storage")
            )
    if len(values) > 1:
        raise PatchConflictError("conflicting storage conditions")
    return (next(iter(values)) if values else None), spans


def _extract_memory(
    text: str, disk_spans: list[tuple[int, int]]
) -> int | None:
    values: set[int] = set()
    explicit_spans: list[tuple[int, int]] = []
    for pattern in (_MEM_BEFORE, _MEM_AFTER):
        for match in pattern.finditer(text):
            explicit_spans.append(match.span())
            values.add(int(match.group(1)))
    for match in _MEM_BARE.finditer(text):
        if any(
            not (match.end() <= start or match.start() >= end)
            for start, end in disk_spans
        ):
            continue
        if any(
            not (match.end() <= start or match.start() >= end)
            for start, end in explicit_spans
        ):
            continue
        window = text[max(0, match.start() - 6) : match.end() + 6]
        if re.search(r"(硬盘|固态|存储|SSD)", window, re.IGNORECASE):
            continue
        values.add(int(match.group(1)))
    if len(values) > 1:
        raise PatchConflictError("conflicting memory conditions")
    return next(iter(values)) if values else None


def _extract_budget(text: str) -> tuple[int | None, bool]:
    unlimited = bool(_BUDGET_UNLIMITED.search(text))
    amounts: set[int] = set()
    for pattern in (
        _BUDGET_PREFIX,
        _BUDGET_YUAN,
        _BUDGET_WITHIN,
        _BUDGET_UP_TO,
    ):
        for match in pattern.finditer(text):
            raw = match.group(1)
            try:
                amounts.add(yuan_to_minor(raw, currency="CNY"))
            except MoneyFormatError:
                raise PatchValidationError("budget amount is invalid") from None
    if len(amounts) > 1:
        raise PatchConflictError("conflicting budget conditions")
    if unlimited and amounts:
        raise PatchConflictError("budget cannot be both unlimited and capped")
    return (next(iter(amounts)) if amounts else None), unlimited


def _extract_category(lower_text: str) -> str | None:
    found = [
        category
        for category, keywords in CATEGORY_KEYWORDS
        if any(keyword.lower() in lower_text for keyword in keywords)
    ]
    if len(found) > 1:
        raise PatchConflictError("multiple categories in one message")
    return found[0] if found else None


def _extract_usage(lower_text: str) -> list[str]:
    return [
        tag
        for tag, keywords in USAGE_KEYWORDS
        if any(keyword.lower() in lower_text for keyword in keywords)
    ]


def interpret_message(
    text: str,
    *,
    current_context: ShoppingContext | None = None,
) -> Interpretation:
    """Parse deterministic intents: ordinal reference, policy/order, or patch."""
    if not isinstance(text, str) or not text.strip():
        return Interpretation(
            intent="clarify", clarification="请描述想购买的商品或需要修改的条件。"
        )
    ordinal = parse_ordinal(text)
    if ordinal is not None:
        return Interpretation(intent="reference", ordinal=ordinal)
    if _POLICY_RE.search(text):
        return Interpretation(intent="policy")

    lower_text = text.casefold()
    try:
        explicit_category = _extract_category(lower_text)
        usage_add = _extract_usage(lower_text)
        storage, disk_spans = _extract_storage(text)
        memory = _extract_memory(text, disk_spans)
        budget_minor, budget_unlimited = _extract_budget(text)
    except PatchValidationError:
        raise

    category = explicit_category
    if (
        category is None
        and current_context is None
        and ("programming" in usage_add or memory is not None)
    ):
        category = "laptop"

    set_ops: dict[str, object] = {}
    if category is not None:
        set_ops["category"] = category
    if memory is not None:
        set_ops["memory_min_gb"] = memory
    if storage is not None:
        set_ops["storage_min_gb"] = storage
    if budget_minor is not None:
        set_ops["budget_max_minor"] = budget_minor
    add_ops = {"usage": usage_add} if usage_add else {}
    unlimited = {"budget_max_minor"} if budget_unlimited else set()

    if not set_ops and not add_ops and not unlimited:
        return Interpretation(
            intent="clarify",
            clarification="没有识别到可更新的条件，请补充商品品类、预算或内存等信息。",
        )
    patch = parse_patch(
        {
            "set": set_ops,
            "add": add_ops,
            "unlimited": unlimited,
        }
    )
    return Interpretation(intent="shopping", patch=patch)
