"""Public exact-match FAQ resolution with cache and authoritative recheck.

Only approved public FAQ entries bound to the current knowledge document
version are eligible. Every request first checks active membership against the
primary database, rejects private/personal questions, resolves the active FAQ
row authoritatively, and then uses a tenant/scope/version-keyed Redis cache
with TTL capped by the policy's remaining validity. Cached entries are never
trusted blindly: the cited chunk is rechecked against PostgreSQL before the
trusted template is rendered, so expiry, withdrawal, or a new version can never
serve an old policy answer.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from app.iam.tenant import TenantContext
from app.infrastructure.cache import AsyncRedisCache, build_cache_key
from app.knowledge.faq_rules import (
    FAQ_QUERY_MAX_CHARS,
    FAQValidationError,
    is_private_faq_query,
    normalize_faq_language,
    normalize_faq_question,
)
from app.knowledge.service import (
    KnowledgeCitation,
    KnowledgeInputError,
    KnowledgeService,
)

FAQ_CACHE_KIND = "public_faq"
FAQ_CACHE_FORMAT_VERSION = "v1"
FAQ_DEFAULT_LANGUAGE = "zh-cn"
FAQ_DEFAULT_TTL_SECONDS = 600
FAQ_MAX_TTL_SECONDS = 600
_REQUIRED_PAYLOAD_FIELDS = frozenset(
    {
        "faq_id",
        "document_id",
        "version",
        "chunk_id",
        "language",
        "question_digest",
    }
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def question_digest(normalized_question: str) -> str:
    return hashlib.sha256(normalized_question.encode("utf-8")).hexdigest()


def render_public_faq_reply(citation: KnowledgeCitation) -> str:
    excerpt = " ".join(citation.content.strip().split())[:400]
    return (
        "根据已核验的现行政策：\n"
        f"《{citation.title}》（版本 {citation.version}，第 {citation.page} 页）："
        f"{excerpt} [引用 {citation.chunk_id}]"
    )


@dataclass(frozen=True)
class FAQResolution:
    status: str
    reply_text: str | None = None
    citation: KnowledgeCitation | None = None
    faq_id: str | None = None
    policy_version: int | None = None
    cache_status: str | None = None
    ttl_seconds: int | None = None
    generation_skipped: bool = False


def build_public_faq_cache_key(
    *,
    env: str,
    tenant_id: Any,
    normalized_question: str,
    language: str,
    category: str | None,
    region: str | None,
    channel: str | None,
    sku_id: str | None,
    document_id: str,
    policy_version: int,
) -> str:
    """Build a tenant/scope/policy-version key; raw text never appears."""
    return build_cache_key(
        env=env,
        tenant_id=str(tenant_id),
        kind=FAQ_CACHE_KIND,
        version=FAQ_CACHE_FORMAT_VERSION,
        scope={
            "question": normalized_question,
            "language": language,
            "category": category,
            "region": region,
            "channel": channel,
            "sku_id": sku_id,
            "document_id": document_id,
            "policy_version": int(policy_version),
            "visibility": "public",
        },
    )


def _payload(
    *,
    faq_id: str,
    document_id: str,
    version: int,
    chunk_id: str,
    language: str,
    normalized_question: str,
) -> dict[str, Any]:
    return {
        "faq_id": faq_id,
        "document_id": document_id,
        "version": int(version),
        "chunk_id": chunk_id,
        "language": language,
        "question_digest": question_digest(normalized_question),
    }


def payload_matches(value: Any, expected: Mapping[str, Any]) -> bool:
    if not isinstance(value, Mapping) or set(value.keys()) != _REQUIRED_PAYLOAD_FIELDS:
        return False
    for field in ("faq_id", "document_id", "chunk_id", "language", "question_digest"):
        if not isinstance(value.get(field), str) or not value.get(field):
            return False
    version = value.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        return False
    return all(value.get(field) == expected.get(field) for field in _REQUIRED_PAYLOAD_FIELDS)


def _delta_status(before: Mapping[str, Any], after: Mapping[str, Any]) -> str:
    if after["hit"] > before["hit"]:
        return "HIT"
    if after["coalesced"] > before["coalesced"]:
        return "COALESCED"
    if after["bypass"] > before["bypass"]:
        return "BYPASS"
    if after["error"] > before["error"]:
        return "ERROR"
    return "MISS"


class PublicFAQService:
    """Resolve approved public exact FAQs without model generation."""

    def __init__(
        self,
        *,
        knowledge: KnowledgeService,
        cache: AsyncRedisCache,
        env: str,
        ttl_seconds: int = FAQ_DEFAULT_TTL_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= FAQ_MAX_TTL_SECONDS:
            raise ValueError(
                f"public FAQ cache ttl must be in [1, {FAQ_MAX_TTL_SECONDS}]"
            )
        if not isinstance(env, str) or not env:
            raise ValueError("env is required")
        self._knowledge = knowledge
        self._cache = cache
        self._env = env
        self._ttl_seconds = ttl_seconds
        self._clock = clock or _utcnow

    @property
    def env(self) -> str:
        return self._env

    @property
    def ttl_seconds(self) -> int:
        return self._ttl_seconds

    @property
    def cache(self) -> AsyncRedisCache:
        return self._cache

    async def resolve(
        self,
        context: TenantContext,
        question: str,
        *,
        category: str | None = None,
        sku_id: str | None = None,
        region: str | None = None,
        channel: str | None = None,
        language: str = FAQ_DEFAULT_LANGUAGE,
    ) -> FAQResolution:
        if (
            not isinstance(question, str)
            or not question.strip()
            or "\x00" in question
            or len(question) > FAQ_QUERY_MAX_CHARS
        ):
            raise KnowledgeInputError("question is invalid")
        # Membership is always checked against the primary source per request.
        await self._knowledge.authorize_search(context)
        try:
            normalized = normalize_faq_question(question)
            normalized_language = normalize_faq_language(language)
        except FAQValidationError:
            self._cache.stats.misses += 1
            return FAQResolution(status="miss", cache_status="MISS")
        if is_private_faq_query(question) or is_private_faq_query(normalized):
            self._cache.stats.bypasses += 1
            return FAQResolution(status="private_bypass", cache_status="BYPASS")
        current = self._clock()
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("FAQ clock must return a timezone-aware datetime")
        try:
            match = await self._knowledge.lookup_public_faq(
                context,
                question,
                language=normalized_language,
                category=category,
                sku_id=sku_id,
                region=region,
                channel=channel,
                now=current,
            )
        except KnowledgeInputError:
            raise
        if match is None:
            self._cache.stats.misses += 1
            return FAQResolution(status="miss", cache_status="MISS")
        citation = match.citation
        ttl = self._ttl_seconds
        if citation.effective_until is not None:
            remaining = int((citation.effective_until - current).total_seconds())
            if remaining <= 0:
                self._cache.stats.misses += 1
                return FAQResolution(status="miss", cache_status="MISS")
            ttl = min(ttl, remaining)
        if ttl < 1:
            self._cache.stats.bypasses += 1
            cache_status = "BYPASS"
        else:
            expected = _payload(
                faq_id=match.faq_id,
                document_id=citation.document_id,
                version=citation.version,
                chunk_id=citation.chunk_id,
                language=normalized_language,
                normalized_question=normalized,
            )
            key = build_public_faq_cache_key(
                env=self._env,
                tenant_id=context.tenant_id,
                normalized_question=normalized,
                language=normalized_language,
                category=category,
                region=region,
                channel=channel,
                sku_id=sku_id,
                document_id=citation.document_id,
                policy_version=citation.version,
            )

            async def loader() -> dict[str, Any]:
                return dict(expected)

            def validate(value: Any) -> bool:
                return payload_matches(value, expected)

            before = self._cache.stats.snapshot()
            await self._cache.get_or_load(
                key,
                loader,
                ttl_seconds=ttl,
                validate=validate,
            )
            after = self._cache.stats.snapshot()
            cache_status = _delta_status(before, after)

        # Always recheck the cited chunk against authoritative rows before use.
        valid, _ = await self._knowledge.fetch_valid_chunks(
            context,
            [citation.chunk_id],
            allowed_visibilities=("public",),
            category=category,
            sku_id=sku_id,
            region=region,
            channel=channel,
            now=current,
        )
        fresh = valid.get(citation.chunk_id)
        if fresh is None or fresh.tenant_id != context.tenant_id:
            return FAQResolution(
                status="miss",
                cache_status=cache_status,
                ttl_seconds=ttl if ttl >= 1 else None,
            )
        status = "hit_cache" if cache_status == "HIT" else "hit_authoritative"
        return FAQResolution(
            status=status,
            reply_text=render_public_faq_reply(fresh),
            citation=fresh,
            faq_id=match.faq_id,
            policy_version=int(fresh.version),
            cache_status=cache_status,
            ttl_seconds=ttl if ttl >= 1 else None,
            generation_skipped=True,
        )
