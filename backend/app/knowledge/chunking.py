"""Deterministic knowledge document text extraction and chunk slicing.

Chunking uses a conservative token estimator (CJK characters count as one
token, ASCII words in groups of four characters, punctuation as one). Documents
are split on form-feed page boundaries and Markdown headings, then windowed to
at most 450 estimated tokens per chunk with 60-token overlap. The embedding
text prepends a bounded title/heading prefix so each input stays within the
512-token BGE-M3 limit.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from app.rag.bge_m3 import MAX_INPUT_TOKENS

CHUNK_MAX_TOKENS = 450
CHUNK_OVERLAP_TOKENS = 60
EMBED_PREFIX_MAX_TOKENS = MAX_INPUT_TOKENS - CHUNK_MAX_TOKENS

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")
_ASCII_WORD_RE = re.compile(r"^[A-Za-z0-9_]+$")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_ALLOWED_CONTENT_TYPES = ("text/plain", "text/markdown")


class ChunkingError(ValueError):
    """Document text cannot be extracted or sliced."""


@dataclass(frozen=True)
class ChunkDraft:
    page: int
    heading: str | None
    content: str
    embed_text: str
    token_count: int


@dataclass(frozen=True)
class _Token:
    start: int
    end: int


@dataclass
class _Section:
    page: int
    heading: str | None
    tokens: list[_Token]


def _iter_tokens(text: str) -> list[_Token]:
    tokens: list[_Token] = []
    for match in _TOKEN_RE.finditer(text):
        value = match.group(0)
        start, end = match.start(), match.end()
        if _ASCII_WORD_RE.fullmatch(value) and len(value) > 4:
            for offset in range(0, len(value), 4):
                tokens.append(_Token(start + offset, start + min(offset + 4, len(value))))
        else:
            tokens.append(_Token(start, end))
    return tokens


def estimate_tokens(text: str) -> int:
    if not isinstance(text, str):
        raise ChunkingError("text must be a string")
    return len(_iter_tokens(text))


def _truncate_tokens(text: str, limit: int) -> str:
    if limit <= 0 or not text:
        return ""
    tokens = _iter_tokens(text)
    if len(tokens) <= limit:
        return text
    return text[: tokens[limit - 1].end]


def normalize_content_type(content_type: str) -> str:
    if not isinstance(content_type, str):
        raise ChunkingError("content_type must be a string")
    base = content_type.split(";", 1)[0].strip().lower()
    if base not in _ALLOWED_CONTENT_TYPES:
        raise ChunkingError("content_type must be text/plain or text/markdown")
    return base


def extract_text(raw: bytes, content_type: str) -> str:
    """Decode a UTF-8 text/markdown document, rejecting binary content."""
    normalize_content_type(content_type)
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise ChunkingError("document content is empty")
    try:
        text = bytes(raw).decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise ChunkingError("document content must be valid UTF-8") from None
    if "\x00" in text:
        raise ChunkingError("document content contains NUL")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip():
        raise ChunkingError("document content is blank")
    return normalized


def _sections(text: str) -> list[_Section]:
    sections: list[_Section] = []
    current: _Section | None = None
    base = 0
    pages = text.split("\f")
    for page_index, page_text in enumerate(pages):
        page_number = page_index + 1
        heading: str | None = None
        local = 0
        for line in page_text.split("\n"):
            line_start = base + local
            local += len(line) + 1
            heading_match = _HEADING_RE.match(line)
            if heading_match:
                if current is not None and current.tokens:
                    sections.append(current)
                current = None
                heading = heading_match.group(1).strip()[:200] or None
                continue
            tokens = _iter_tokens(line)
            if not tokens:
                continue
            if current is None or current.page != page_number or current.heading != heading:
                if current is not None and current.tokens:
                    sections.append(current)
                current = _Section(page=page_number, heading=heading, tokens=[])
            for token in tokens:
                current.tokens.append(
                    _Token(start=line_start + token.start, end=line_start + token.end)
                )
        if current is not None and current.tokens:
            sections.append(current)
        current = None
        base += len(page_text) + 1
    return sections


def _embed_text(
    title: str, heading: str | None, content: str, *, max_total: int = MAX_INPUT_TOKENS
) -> str:
    prefix = f"标题：{title}\n"
    if heading:
        prefix += f"小节：{heading}\n"
    prefix = _truncate_tokens(prefix, min(EMBED_PREFIX_MAX_TOKENS, max_total - CHUNK_MAX_TOKENS))
    if not prefix.endswith("\n"):
        prefix += "\n"
    combined = prefix + content
    # Guard against estimator/boundary drift; the chunk body is already bounded.
    if estimate_tokens(combined) > max_total:
        room = max(0, max_total - estimate_tokens(content))
        prefix = _truncate_tokens(prefix, room)
        combined = prefix + content
    return combined


def slice_document(
    title: str,
    text: str,
    *,
    max_tokens: int = CHUNK_MAX_TOKENS,
    overlap: int = CHUNK_OVERLAP_TOKENS,
) -> tuple[ChunkDraft, ...]:
    """Slice document text into deterministic page/heading-aware chunks."""
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 200:
        raise ChunkingError("document title is invalid")
    if not isinstance(text, str) or not text.strip():
        raise ChunkingError("document text is empty")
    if "\x00" in text:
        raise ChunkingError("document text contains NUL")
    if isinstance(max_tokens, bool) or isinstance(overlap, bool):
        raise ChunkingError("chunk parameters must be integers")
    if not 100 <= max_tokens <= CHUNK_MAX_TOKENS:
        raise ChunkingError("max_tokens is out of range")
    if not 0 <= overlap < max_tokens:
        raise ChunkingError("overlap must be smaller than max_tokens")

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    sections = _sections(normalized)
    if not sections:
        raise ChunkingError("document has no indexable text")

    clean_title = title.strip()
    drafts: list[ChunkDraft] = []
    for section in sections:
        tokens = section.tokens
        total = len(tokens)
        start = 0
        while start < total:
            end = min(start + max_tokens, total)
            window = tokens[start:end]
            content = normalized[window[0].start : window[-1].end]
            if content.strip():
                drafts.append(
                    ChunkDraft(
                        page=section.page,
                        heading=section.heading,
                        content=content,
                        embed_text=_embed_text(clean_title, section.heading, content),
                        token_count=len(window),
                    )
                )
            if end >= total:
                break
            next_start = end - overlap
            if next_start <= start:
                next_start = start + 1
            start = next_start
    if not drafts:
        raise ChunkingError("document has no indexable text")
    return tuple(drafts)
