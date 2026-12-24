"""Pure validation and normalization helpers for public exact FAQ entries.

FAQ questions are matched exactly after NFKC/case/whitespace/punctuation
normalization. Questions that contain personal, credential or private-order
content are rejected at publish time and bypass the shared FAQ path at query
time, so a private question can never populate or read a shared answer.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

FAQ_MAX_ENTRIES = 20
FAQ_QUESTION_MAX_CHARS = 200
FAQ_QUERY_MAX_CHARS = 500
FAQ_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,79}$")
FAQ_LANGUAGE_PATTERN = re.compile(r"^[a-z]{2}(?:-[a-z0-9]{2,8})?$")
_FAQ_KEYS = frozenset({"question", "chunk_index", "language"})
_TRIM_PUNCTUATION = "？?。.!！,，;；:：、…~～\"'“”‘’()（）[]【】"
_PRIVATE_RE = re.compile(
    r"(密码|验证码|银行卡|信用卡|身份证|手机号|手机号码|住址|收货地址|私钥|"
    r"api[_-]?key|access[_-]?token|password|secret|"
    r"私聊|私信|支付密码|"
    r"(?:我的|本人).{0,6}(?:订单|账号|账户|余额|地址|手机号|电话)|"
    r"订单号\s*[:：]?\s*[A-Za-z0-9_-]{4,}|"
    r"(?:手机号|手机号码|联系电话|收货地址|姓名)\s*[:：]?\s*\S{3,}|"
    r"1[3-9]\d{9})",
    re.IGNORECASE,
)


class FAQValidationError(ValueError):
    """FAQ input violates public, exact-match or privacy rules."""

    code = "FAQ_INPUT_INVALID"


@dataclass(frozen=True)
class FAQInput:
    question: str
    normalized_question: str
    language: str
    chunk_index: int = 0


def normalize_faq_question(value: Any) -> str:
    if not isinstance(value, str):
        raise FAQValidationError("FAQ question must be a string")
    if len(value) > 2000:
        raise FAQValidationError("FAQ question is too long")
    text = unicodedata.normalize("NFKC", value).strip().casefold()
    if not text or "\x00" in text:
        raise FAQValidationError("FAQ question is empty")
    text = " ".join(text.split())
    while text and text[0] in _TRIM_PUNCTUATION:
        text = text[1:].lstrip()
    while text and text[-1] in _TRIM_PUNCTUATION:
        text = text[:-1].rstrip()
    if not text:
        raise FAQValidationError("FAQ question is empty after normalization")
    if len(text) > FAQ_QUESTION_MAX_CHARS:
        raise FAQValidationError("FAQ question exceeds the maximum length")
    return text


def normalize_faq_language(value: Any) -> str:
    if not isinstance(value, str):
        raise FAQValidationError("FAQ language must be a string")
    normalized = value.strip().lower()
    if not FAQ_LANGUAGE_PATTERN.fullmatch(normalized):
        raise FAQValidationError("FAQ language is invalid")
    return normalized


def is_private_faq_query(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = unicodedata.normalize("NFKC", value).strip()
    if not text:
        return False
    return bool(_PRIVATE_RE.search(text))


def parse_publish_faqs(
    raw: Any, *, chunk_count: int
) -> tuple[FAQInput, ...]:
    """Validate FAQ entries attached to one immutable document version."""
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise FAQValidationError("faqs must be a sequence")
    if len(raw) > FAQ_MAX_ENTRIES:
        raise FAQValidationError("too many FAQ entries")
    parsed: list[FAQInput] = []
    seen: set[tuple[str, str]] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            raise FAQValidationError("FAQ entry must be an object")
        if any(key not in _FAQ_KEYS for key in item.keys()):
            raise FAQValidationError("FAQ entry contains unsupported fields")
        question_raw = item.get("question")
        if not isinstance(question_raw, str):
            raise FAQValidationError("FAQ question must be a string")
        question = question_raw.strip()
        if not question or "\x00" in question or len(question) > FAQ_QUESTION_MAX_CHARS:
            raise FAQValidationError("FAQ question is invalid")
        normalized = normalize_faq_question(question)
        if is_private_faq_query(question) or is_private_faq_query(normalized):
            raise FAQValidationError(
                "public FAQ must not contain private or personal questions"
            )
        language = normalize_faq_language(item.get("language", "zh-CN"))
        chunk_index = item.get("chunk_index", 0)
        if (
            isinstance(chunk_index, bool)
            or not isinstance(chunk_index, int)
            or not 0 <= chunk_index < chunk_count
        ):
            raise FAQValidationError("FAQ chunk_index is out of range")
        key = (normalized, language)
        if key in seen:
            raise FAQValidationError("duplicate FAQ question for this version")
        seen.add(key)
        parsed.append(
            FAQInput(
                question=question,
                normalized_question=normalized,
                language=language,
                chunk_index=chunk_index,
            )
        )
    return tuple(parsed)
