"""Knowledge chunk hybrid retrieval with authoritative recheck and handoff.

ES BM25 and BGE-M3 -> Milvus knowledge vectors run in parallel and fuse by
chunk_id with RRF 1/(60+rank). Every candidate is rechecked against
PostgreSQL for tenant, current published version, effective window, scope and
visibility; stale index entries for expired, withdrawn or superseded versions
are rejected. Bounded authoritative SQL supplements missing evidence. When no
valid evidence remains the result is an explicit human handoff, never an old
policy citation.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from app.iam.tenant import TenantContext
from app.knowledge.service import (
    KnowledgeCitation,
    KnowledgeService,
    _validate_query,
)
from app.rag.embedding import EmbeddingError
from app.rag.milvus import MilvusError
from app.rag.retrieval import RouteStatus, reciprocal_rank_fusion
from app.search.elastic import SearchBackendError

_INTERNAL_ROLES = frozenset({"support", "operator", "tenant_admin"})


@dataclass(frozen=True)
class KnowledgeSearchRequest:
    query: str
    category: str | None = None
    sku_id: str | None = None
    region: str | None = None
    channel: str | None = None
    limit: int | None = None


@dataclass(frozen=True)
class KnowledgeSearchResult:
    citations: tuple[KnowledgeCitation, ...]
    source: str
    routes: tuple[RouteStatus, ...]
    degraded: bool
    exhaustive: bool
    rejected_candidates: int
    supplemented: int
    verified_candidates: int
    allowed_visibilities: tuple[str, ...]
    handoff: bool
    handoff_reason: str | None

    @property
    def empty(self) -> bool:
        return not self.citations


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class KnowledgeRetrievalService:
    def __init__(
        self,
        *,
        knowledge: KnowledgeService,
        es_search: Any | None = None,
        embedding_guard: Any | None = None,
        vector_store: Any | None = None,
        route_timeout_sec: float = 1.5,
        candidate_limit: int = 50,
        verify_limit: int = 30,
        target_limit: int = 5,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if route_timeout_sec <= 0:
            raise ValueError("route timeout must be positive")
        if not 1 <= target_limit <= verify_limit <= candidate_limit <= 50:
            raise ValueError(
                "knowledge retrieval limits must satisfy 1 <= target <= verify <= candidate <= 50"
            )
        self._knowledge = knowledge
        self._es = es_search
        self._guard = embedding_guard
        self._store = vector_store
        self._route_timeout = route_timeout_sec
        self._candidate_limit = candidate_limit
        self._verify_limit = verify_limit
        self._target_limit = target_limit
        self._clock = clock or _utcnow

    async def _es_route(
        self,
        tenant_id: str,
        query: str,
        allowed_visibilities: tuple[str, ...],
    ) -> tuple[RouteStatus, list[str]]:
        if self._es is None:
            return RouteStatus("es", False, 0, "disabled"), []
        try:
            await asyncio.wait_for(self._es.ensure_index(), timeout=self._route_timeout)
            chunk_ids = await asyncio.wait_for(
                self._es.search_chunk_ids(
                    tenant_id=tenant_id,
                    query=query,
                    allowed_visibilities=list(allowed_visibilities),
                    size=self._candidate_limit,
                ),
                timeout=self._route_timeout,
            )
            return RouteStatus("es", True, len(chunk_ids), None), list(chunk_ids)
        except asyncio.TimeoutError:
            return RouteStatus("es", False, 0, "es_timeout"), []
        except SearchBackendError:
            return RouteStatus("es", False, 0, "es_unavailable"), []
        except Exception as exc:  # noqa: BLE001 - degrade only this route
            return RouteStatus("es", False, 0, f"es_{type(exc).__name__.lower()}"), []

    async def _vector_route(
        self, tenant_id: str, query: str
    ) -> tuple[RouteStatus, list[str]]:
        if self._guard is None or self._store is None:
            return RouteStatus("vector", False, 0, "disabled"), []
        if getattr(self._guard, "paused", False):
            return RouteStatus(
                "vector",
                False,
                0,
                getattr(self._guard, "reason", None) or "embedding_unavailable",
            ), []
        try:
            embedded = await asyncio.wait_for(
                self._guard.embed_query(query), timeout=self._route_timeout
            )
        except asyncio.TimeoutError:
            note = getattr(self._guard, "note_failure", None)
            if callable(note):
                note("embedding_timeout")
            return RouteStatus("vector", False, 0, "embedding_timeout"), []
        except EmbeddingError as exc:
            return RouteStatus("vector", False, 0, exc.code.lower()), []
        except Exception as exc:  # noqa: BLE001
            return RouteStatus(
                "vector", False, 0, getattr(exc, "code", "embedding_error").lower()
            ), []
        if embedded is None:
            return RouteStatus(
                "vector",
                False,
                0,
                getattr(self._guard, "reason", None) or "embedding_unavailable",
            ), []
        try:
            hits = await asyncio.wait_for(
                self._store.search_knowledge_chunks(
                    tenant_id=tenant_id,
                    vector=embedded.vectors[0],
                    limit=self._candidate_limit,
                ),
                timeout=self._route_timeout,
            )
            chunk_ids = [hit.entity_id for hit in hits]
            return RouteStatus("vector", True, len(chunk_ids), None), chunk_ids
        except asyncio.TimeoutError:
            return RouteStatus("vector", False, 0, "milvus_timeout"), []
        except MilvusError as exc:
            return RouteStatus("vector", False, 0, exc.code.lower()), []
        except Exception as exc:  # noqa: BLE001
            return RouteStatus("vector", False, 0, f"vector_{type(exc).__name__.lower()}"), []

    async def search(
        self, context: TenantContext, request: KnowledgeSearchRequest
    ) -> KnowledgeSearchResult:
        query = _validate_query(request.query)
        limit = self._target_limit if request.limit is None else request.limit
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= self._target_limit:
            from app.knowledge.service import KnowledgeInputError

            raise KnowledgeInputError(f"limit must be in [1, {self._target_limit}]")
        filters = KnowledgeService._normalize_filters(
            category=request.category,
            sku_id=request.sku_id,
            region=request.region,
            channel=request.channel,
        )
        role = await self._knowledge.authorize_search(context)
        allowed = (
            ("public", "internal") if role in _INTERNAL_ROLES else ("public",)
        )
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("retrieval clock must return a timezone-aware datetime")
        tenant_id = str(context.tenant_id)
        (es_status, es_ids), (vec_status, vec_ids) = await asyncio.gather(
            self._es_route(tenant_id, query, allowed),
            self._vector_route(tenant_id, query),
        )
        routes = (es_status, vec_status)
        es_ok, vec_ok = es_status.available, vec_status.available

        if not es_ok and not vec_ok:
            rows = await self._knowledge.search_valid_chunks(
                context,
                query,
                allowed_visibilities=allowed,
                category=filters["category"],
                sku_id=filters["sku_id"],
                region=filters["region"],
                channel=filters["channel"],
                limit=limit,
                now=now,
            )
            citations = tuple(rows[:limit])
            return KnowledgeSearchResult(
                citations=citations,
                source="sql_fallback",
                routes=routes,
                degraded=True,
                exhaustive=False,
                rejected_candidates=0,
                supplemented=0,
                verified_candidates=0,
                allowed_visibilities=allowed,
                handoff=not citations,
                handoff_reason="no_evidence" if not citations else None,
            )

        fused: dict[str, float] = {}
        if es_ok and vec_ok:
            scored = reciprocal_rank_fusion([es_ids, vec_ids])
            fused = dict(scored)
            candidate_ids = [chunk_id for chunk_id, _ in scored[: self._verify_limit]]
        else:
            ranking = es_ids if es_ok else vec_ids
            candidate_ids = []
            seen: set[str] = set()
            for chunk_id in ranking:
                if chunk_id in seen:
                    continue
                seen.add(chunk_id)
                candidate_ids.append(chunk_id)
                if len(candidate_ids) >= self._verify_limit:
                    break

        valid_map, rejected = await self._knowledge.fetch_valid_chunks(
            context,
            candidate_ids,
            allowed_visibilities=allowed,
            category=filters["category"],
            sku_id=filters["sku_id"],
            region=filters["region"],
            channel=filters["channel"],
            now=now,
        )
        if es_ok and vec_ok:
            ordered = [
                valid_map[chunk_id]
                for chunk_id, _ in reciprocal_rank_fusion([es_ids, vec_ids])
                if chunk_id in valid_map
            ]
        else:
            ordered = [
                valid_map[chunk_id]
                for chunk_id in candidate_ids
                if chunk_id in valid_map
            ]
        validated: list[KnowledgeCitation] = ordered[:limit]
        supplemented = 0
        if len(validated) < limit:
            seen_ids = {item.chunk_id for item in validated}
            rows = await self._knowledge.search_valid_chunks(
                context,
                query,
                allowed_visibilities=allowed,
                category=filters["category"],
                sku_id=filters["sku_id"],
                region=filters["region"],
                channel=filters["channel"],
                limit=limit,
                now=now,
            )
            for row in rows:
                if row.chunk_id in seen_ids:
                    continue
                validated.append(row)
                seen_ids.add(row.chunk_id)
                supplemented += 1
                if len(validated) >= limit:
                    break

        base_source = (
            "hybrid" if es_ok and vec_ok else ("es_only" if es_ok else "vector_only")
        )
        source = (
            f"{base_source}+sql_supplement" if supplemented else base_source
        )
        citations = tuple(validated[:limit])
        return KnowledgeSearchResult(
            citations=citations,
            source=source,
            routes=routes,
            degraded=not (es_ok and vec_ok),
            exhaustive=bool(es_ok and vec_ok),
            rejected_candidates=rejected,
            supplemented=supplemented,
            verified_candidates=len(candidate_ids),
            allowed_visibilities=allowed,
            handoff=not citations,
            handoff_reason="no_evidence" if not citations else None,
        )

    async def verify_citation(
        self,
        context: TenantContext,
        chunk_id: str,
        *,
        category: str | None = None,
        sku_id: str | None = None,
        region: str | None = None,
        channel: str | None = None,
        now: datetime | None = None,
    ) -> KnowledgeCitation | None:
        """Re-verify one citation against the authoritative source."""
        role = await self._knowledge.authorize_search(context)
        allowed = (
            ("public", "internal") if role in _INTERNAL_ROLES else ("public",)
        )
        current = now or self._clock()
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("clock must return a timezone-aware datetime")
        valid, _ = await self._knowledge.fetch_valid_chunks(
            context,
            [chunk_id],
            allowed_visibilities=allowed,
            category=category,
            sku_id=sku_id,
            region=region,
            channel=channel,
            now=current,
        )
        return valid.get(chunk_id)
