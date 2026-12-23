"""Knowledge chunk indexing into Elasticsearch BM25 and Milvus vectors.

Index writes are explicit and can lag behind PostgreSQL; retrieval always
rechecks authoritative rows. When embedding is paused (F04), BM25 chunks are
still indexed while pending vector chunks are reported without being dropped.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.iam.tenant import TenantContext
from app.knowledge.service import IndexableDocument, KnowledgeService


class KnowledgeIndexError(RuntimeError):
    code = "KNOWLEDGE_INDEX_FAILED"


@dataclass(frozen=True)
class KnowledgeIndexOutcome:
    document_id: str
    version: int
    chunk_count: int
    es_indexed: int
    vector_indexed: int
    pending_vectors: int
    degraded: bool
    reason: str | None


class KnowledgeIndexer:
    def __init__(
        self,
        *,
        knowledge: KnowledgeService,
        es_search: Any | None,
        embedding_guard: Any | None,
        vector_store: Any | None,
    ) -> None:
        self._knowledge = knowledge
        self._es = es_search
        self._guard = embedding_guard
        self._store = vector_store

    async def index_document(
        self, context: TenantContext, document_id: str
    ) -> KnowledgeIndexOutcome:
        document: IndexableDocument = await self._knowledge.load_indexable_document(
            context, document_id
        )
        chunks = document.chunks
        if not chunks:
            raise KnowledgeIndexError("published document has no chunks")
        tenant_id = str(context.tenant_id)
        es_indexed = 0
        if self._es is not None:
            try:
                await self._es.ensure_index()
                for chunk in chunks:
                    await self._es.index_chunk(
                        tenant_id=tenant_id,
                        chunk_id=chunk.chunk_id,
                        document_id=chunk.document_id,
                        version=chunk.version,
                        chunk_index=chunk.chunk_index,
                        page=chunk.page,
                        heading=chunk.heading,
                        title=chunk.title,
                        content=chunk.content,
                        visibility=chunk.visibility,
                        scope_categories=chunk.scope_categories,
                        scope_skus=chunk.scope_skus,
                        scope_regions=chunk.scope_regions,
                        scope_channels=chunk.scope_channels,
                        effective_from=chunk.effective_from.isoformat(),
                        effective_until=(
                            chunk.effective_until.isoformat()
                            if chunk.effective_until is not None
                            else None
                        ),
                    )
                    es_indexed += 1
            except Exception as exc:  # noqa: BLE001 - typed index failure
                raise KnowledgeIndexError(
                    f"knowledge search indexing failed: {type(exc).__name__}"
                ) from None

        if self._guard is None or self._store is None:
            return KnowledgeIndexOutcome(
                document_id=document.document_id,
                version=document.version,
                chunk_count=len(chunks),
                es_indexed=es_indexed,
                vector_indexed=0,
                pending_vectors=len(chunks),
                degraded=True,
                reason="vector_disabled",
            )
        outcome = await self._guard.embed_documents(
            [(chunk.chunk_id, chunk.embed_text) for chunk in chunks]
        )
        by_id = {chunk.chunk_id: chunk for chunk in chunks}
        vector_indexed = 0
        pending = len(outcome.pending)
        degraded = bool(outcome.paused)
        reason = outcome.reason if outcome.paused else None
        for chunk_id, vector in outcome.processed:
            chunk = by_id.get(chunk_id)
            if chunk is None:
                continue
            try:
                await self._store.upsert_knowledge_chunk(
                    tenant_id=tenant_id,
                    document_id=chunk.document_id,
                    chunk_id=chunk.chunk_id,
                    version=chunk.version,
                    vector=vector,
                    content=chunk.embed_text,
                )
            except Exception as exc:  # noqa: BLE001 - vector write failure is partial
                degraded = True
                reason = type(exc).__name__.lower()
                pending += len(outcome.processed) - vector_indexed
                break
            vector_indexed += 1
        return KnowledgeIndexOutcome(
            document_id=document.document_id,
            version=document.version,
            chunk_count=len(chunks),
            es_indexed=es_indexed,
            vector_indexed=vector_indexed,
            pending_vectors=pending,
            degraded=degraded,
            reason=reason,
        )
