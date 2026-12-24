"""Bounded in-process cache for short-lived query vector reuse.

Vectors are scoped to tenant, user and session; reuse requires the same
semantic text fingerprint, embedding model and preprocessing version within a
bounded TTL. At most ``max_sessions`` recent sessions are retained. Sensitive
queries bypass the cache, and authorization is always checked before lookup.
"""
from __future__ import annotations

import hashlib
import re
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from app.rag.embedding import validate_vector

QUERY_PREPROCESS_VERSION = "v1"
MAX_SESSIONS_DEFAULT = 256
TTL_SECONDS_DEFAULT = 600
_SENSITIVE_RE = re.compile(
    r"(密码|验证码|银行卡|信用卡|身份证|手机号|住址|私钥|api[_-]?key|access[_-]?token|password|secret)",
    re.IGNORECASE,
)
_SESSION_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


@dataclass
class _VectorEntry:
    fingerprint: str
    model: str
    preprocess_version: str
    vector: tuple[float, ...]
    expires_at: float


def normalize_query_text(query: str) -> str:
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    normalized = unicodedata.normalize("NFKC", query).strip()
    return " ".join(normalized.split())


def query_fingerprint(query: str) -> str:
    normalized = normalize_query_text(query)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def is_sensitive_query(query: str, explicit: bool = False) -> bool:
    if explicit:
        return True
    if not isinstance(query, str):
        return False
    return bool(_SENSITIVE_RE.search(query))


def validate_session_id(session_id: Any) -> str:
    if not isinstance(session_id, str) or not _SESSION_PATTERN.fullmatch(session_id):
        raise ValueError("session_id is invalid")
    return session_id


class QueryVectorCache:
    def __init__(
        self,
        *,
        max_sessions: int = MAX_SESSIONS_DEFAULT,
        ttl_seconds: int = TTL_SECONDS_DEFAULT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(max_sessions, bool) or not isinstance(max_sessions, int) or not 1 <= max_sessions <= 256:
            raise ValueError("max_sessions must be in [1, 256]")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= 600:
            raise ValueError("ttl_seconds must be in [1, 600]")
        self._max_sessions = max_sessions
        self._ttl = ttl_seconds
        self._clock = clock
        self._entries: "OrderedDict[tuple[str, str, str], _VectorEntry]" = OrderedDict()
        self._hits = 0
        self._misses = 0
        self._stores = 0
        self._evictions = 0
        self._bypasses = 0

    @property
    def max_sessions(self) -> int:
        return self._max_sessions

    @property
    def ttl_seconds(self) -> int:
        return self._ttl

    def lookup(
        self,
        *,
        tenant_id: Any,
        user_id: Any,
        session_id: str,
        query: str,
        model: str,
        preprocess_version: str = QUERY_PREPROCESS_VERSION,
    ) -> tuple[float, ...] | None:
        session = validate_session_id(session_id)
        key = (str(tenant_id), str(user_id), session)
        now = self._clock()
        entry = self._entries.get(key)
        if entry is None:
            self._misses += 1
            return None
        if entry.expires_at <= now:
            del self._entries[key]
            self._evictions += 1
            self._misses += 1
            return None
        fingerprint = query_fingerprint(query)
        if (
            entry.fingerprint != fingerprint
            or entry.model != model
            or entry.preprocess_version != preprocess_version
        ):
            self._misses += 1
            return None
        self._entries.move_to_end(key)
        self._hits += 1
        return entry.vector

    def store(
        self,
        *,
        tenant_id: Any,
        user_id: Any,
        session_id: str,
        query: str,
        vector: Sequence[float],
        model: str,
        preprocess_version: str = QUERY_PREPROCESS_VERSION,
    ) -> bool:
        session = validate_session_id(session_id)
        checked = validate_vector(list(vector))
        key = (str(tenant_id), str(user_id), session)
        now = self._clock()
        if key not in self._entries and len(self._entries) >= self._max_sessions:
            while len(self._entries) >= self._max_sessions:
                self._entries.popitem(last=False)
                self._evictions += 1
        self._entries[key] = _VectorEntry(
            fingerprint=query_fingerprint(query),
            model=model,
            preprocess_version=preprocess_version,
            vector=tuple(checked),
            expires_at=now + self._ttl,
        )
        self._entries.move_to_end(key)
        self._stores += 1
        return True

    def note_bypass(self) -> None:
        self._bypasses += 1

    def clear(self, *, tenant_id: Any = None, user_id: Any = None, session_id: str | None = None) -> int:
        if tenant_id is None and user_id is None and session_id is None:
            removed = len(self._entries)
            self._entries.clear()
            return removed
        target = (
            None if tenant_id is None else str(tenant_id),
            None if user_id is None else str(user_id),
            session_id,
        )
        keys = [
            key
            for key in self._entries
            if (target[0] is None or key[0] == target[0])
            and (target[1] is None or key[1] == target[1])
            and (target[2] is None or key[2] == target[2])
        ]
        for key in keys:
            del self._entries[key]
        return len(keys)

    def snapshot(self) -> dict[str, Any]:
        return {
            "sessions": len(self._entries),
            "max_sessions": self._max_sessions,
            "ttl_seconds": self._ttl,
            "hit": self._hits,
            "miss": self._misses,
            "store": self._stores,
            "evictions": self._evictions,
            "bypass": self._bypasses,
        }
