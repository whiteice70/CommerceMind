from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.iam.tenant import TenantContext
from app.knowledge.chunking import (
    CHUNK_MAX_TOKENS,
    ChunkingError,
    estimate_tokens,
    extract_text,
    normalize_content_type,
    slice_document,
)
from app.knowledge.index import KnowledgeIndexer
from app.knowledge.retrieval import (
    KnowledgeRetrievalService,
    KnowledgeSearchRequest,
    KnowledgeSearchResult,
)
from app.knowledge.service import (
    IndexableChunk,
    IndexableDocument,
    KnowledgeCitation,
    KnowledgeInputError,
    KnowledgeService,
)
from app.knowledge.storage import (
    DocumentNotFoundError,
    DocumentStorageError,
    S3DocumentStore,
    validate_object_key,
)
from app.rag.milvus import MilvusUnavailableError
from app.search.elastic import SearchBackendError
from app.workers.jobs import target_for_event


def _run(coro):
    return asyncio.run(coro)


def _vec(dim: int = 1024) -> list[float]:
    return [1.0] + [0.0] * (dim - 1)


def _key(tenant=None, doc="return-policy", version=1, digest="a" * 64, ext="txt"):
    return f"knowledge/{tenant or uuid4()}/{doc}/v{version}/{digest}.{ext}"


def test_chunking_pages_headings_overlap_limits_and_embed_bound():
    first = "退货政策说明，本店支持七天无理由退货。" * 80
    second = "换货政策说明，质量问题十五天内可换货。" * 60
    text = f"# 退货政策\n{first}\f# 换货政策\n{second}"
    chunks = slice_document("售后政策", text)
    assert len(chunks) >= 4
    assert {chunk.page for chunk in chunks} == {1, 2}
    assert any(chunk.heading == "退货政策" for chunk in chunks)
    assert any(chunk.heading == "换货政策" for chunk in chunks)
    assert all(1 <= chunk.token_count <= CHUNK_MAX_TOKENS for chunk in chunks)
    assert all(estimate_tokens(chunk.embed_text) <= 512 for chunk in chunks)
    assert all(chunk.embed_text.startswith("标题：售后政策") for chunk in chunks)
    # Adjacent chunks from the same long section overlap by 60 estimated tokens.
    overlap_found = False
    for left, right in zip(chunks, chunks[1:]):
        if left.page != right.page:
            continue
        tail = left.content[-80:]
        if any(tail[offset:] and tail[offset:] in right.content for offset in (0, 20, 40, 60)):
            overlap_found = True
    assert overlap_found
    # Small document stays one chunk without inventing overlap.
    small = slice_document("标题", "简短政策：支持七天退货。")
    assert len(small) == 1 and small[0].page == 1 and small[0].heading is None
    assert small[0].token_count == estimate_tokens(small[0].content)


def test_chunking_and_extraction_reject_invalid_inputs():
    assert normalize_content_type("text/markdown; charset=utf-8") == "text/markdown"
    for bad_type in ("application/pdf", "", None):
        with pytest.raises(ChunkingError):
            normalize_content_type(bad_type)
    for raw in (b"", b"\xff\xfe", b"hello\x00world", b"   \n  "):
        with pytest.raises(ChunkingError):
            extract_text(raw, "text/plain")
    with pytest.raises(ChunkingError):
        slice_document("", "正文")
    with pytest.raises(ChunkingError):
        slice_document("标题", "   ")
    with pytest.raises(ChunkingError):
        slice_document("标题", "正文", max_tokens=50)
    with pytest.raises(ChunkingError):
        slice_document("标题", "正文", max_tokens=450, overlap=450)
    with pytest.raises(ChunkingError):
        slice_document("标题", "# 只有标题\n")
    assert estimate_tokens("中文 abcdefgh 12345678") == 2 + 2 + 2


def test_s3_document_store_sigv4_put_get_and_typed_errors():
    tenant = uuid4()
    digest = hashlib.sha256(b"hello policy").hexdigest()
    key = _key(tenant=tenant, digest=digest)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "PUT":
            return httpx.Response(200)
        if "missing" in request.url.path:
            return httpx.Response(404)
        if request.headers.get("x-amz-date") == "bad":
            return httpx.Response(403)
        return httpx.Response(200, content=b"hello policy")

    async def scenario():
        store = S3DocumentStore(
            endpoint="http://127.0.0.1:19100",
            access_key="cm-docs",
            secret_key="unit-secret-never-log",
            transport=httpx.MockTransport(handler),
        )
        try:
            stored = await store.put(key, b"hello policy", content_type="text/plain")
            assert stored.sha256 == digest and stored.size == 12 and stored.object_key == key
            put = seen[0]
            assert put.url.path == f"/cm-documents/{key}"
            assert put.headers["Authorization"].startswith(
                "AWS4-HMAC-SHA256 Credential=cm-docs/"
            )
            assert "SignedHeaders=host;x-amz-content-sha256;x-amz-date" in put.headers["Authorization"]
            assert put.headers["x-amz-content-sha256"] == digest
            assert put.headers["content-type"] == "text/plain"
            fetched = await store.get(key)
            assert fetched == b"hello policy"
            get = seen[1]
            assert get.method == "GET"
            assert get.headers["x-amz-content-sha256"] == hashlib.sha256(b"").hexdigest()
            missing = _key(tenant=tenant, doc="missing", digest=digest)
            with pytest.raises(DocumentNotFoundError):
                await store.get(missing)
            bad = S3DocumentStore(
                endpoint="http://127.0.0.1:19100",
                access_key="cm-docs",
                secret_key="wrong-secret-never-log",
                transport=httpx.MockTransport(
                    lambda r: httpx.Response(403)
                ),
            )
            try:
                with pytest.raises(DocumentStorageError) as excinfo:
                    await bad.get(key)
                assert "wrong-secret-never-log" not in str(excinfo.value)
            finally:
                await bad.aclose()
        finally:
            await store.aclose()

    _run(scenario())
    for bad_key in ("../etc/passwd", "knowledge/not-a-uuid/x/v1/" + "a" * 64 + ".txt", key + ".exe"):
        with pytest.raises(DocumentStorageError):
            validate_object_key(bad_key)


def _citation(cid, doc, version, content, *, page=1, visibility="public",
              effective_from=None, effective_until=None, category_scope=("laptop",)):
    tenant = uuid4()
    now = datetime.now(timezone.utc)
    return KnowledgeCitation(
        tenant_id=tenant,
        chunk_id=cid,
        document_id=doc,
        version=version,
        title="政策文档",
        page=page,
        heading=None,
        content=content,
        visibility=visibility,
        scope_categories=tuple(category_scope),
        scope_skus=(),
        scope_regions=(),
        scope_channels=(),
        effective_from=effective_from or (now - timedelta(hours=1)),
        effective_until=effective_until,
    )


class _FakeKnowledge:
    def __init__(self, records, role="operator", valid_ids=None, sql_rows=None):
        self.records = {r.chunk_id: r for r in records}
        self.role = role
        self.valid_ids = set(valid_ids if valid_ids is not None else self.records)
        self.sql_rows = list(sql_rows or [])
        self.authorized = 0
        self.fetch_calls = []
        self.sql_calls = 0

    async def authorize_search(self, context):
        self.authorized += 1
        return self.role

    async def fetch_valid_chunks(self, context, chunk_ids, *, allowed_visibilities,
                                 category=None, sku_id=None, region=None, channel=None, now=None):
        self.fetch_calls.append((list(chunk_ids), tuple(allowed_visibilities), category, now))
        valid = {}
        rejected = 0
        for cid in chunk_ids:
            record = self.records.get(cid)
            if record is None or cid not in self.valid_ids:
                rejected += 1
                continue
            if record.visibility not in allowed_visibilities:
                rejected += 1
                continue
            if category is not None and record.scope_categories and category not in record.scope_categories:
                rejected += 1
                continue
            valid[cid] = record
        return valid, rejected

    async def search_valid_chunks(self, context, query, *, allowed_visibilities,
                                  category=None, sku_id=None, region=None, channel=None,
                                  limit=5, now=None):
        self.sql_calls += 1
        rows = []
        for row in self.sql_rows:
            if row.chunk_id not in self.valid_ids:
                continue
            if row.visibility not in allowed_visibilities:
                continue
            if query.lower() not in row.content.lower() and query.lower() not in row.title.lower():
                continue
            if category is not None and row.scope_categories and category not in row.scope_categories:
                continue
            rows.append(row)
        return rows[:limit]


class _FakeES:
    def __init__(self, ranking=None, error=None):
        self.ranking = list(ranking or [])
        self.error = error
        self.calls = 0

    async def ensure_index(self):
        return False

    async def search_chunk_ids(self, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return list(self.ranking)


class _FakeGuard:
    def __init__(self, available=True):
        self.available = available
        self.paused = False
        self.reason = None
        self.calls = 0

    async def embed_query(self, text):
        self.calls += 1
        if not self.available:
            self.paused = True
            self.reason = "embedding_unavailable"
            return None
        return SimpleNamespace(vectors=(_vec(),))

    def note_failure(self, reason):
        self.paused = True
        self.reason = reason


class _FakeStore:
    def __init__(self, ranking=None, error=None):
        self.ranking = list(ranking or [])
        self.error = error
        self.calls = 0

    async def search_knowledge_chunks(self, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return [SimpleNamespace(entity_id=cid) for cid in self.ranking]


def _ctx(role_id=None):
    return TenantContext(tenant_id=uuid4(), user_id=role_id or uuid4(), request_id="test")


def test_retrieval_hybrid_rrf_recheck_supplement_visibility_and_route_degradation():
    ctx = _ctx()
    v1 = _citation("return-policy-v1-c000", "return-policy", 1, "七天无理由退货政策")
    v2 = _citation("return-policy-v2-c000", "return-policy", 2, "退货政策：十五天价保政策")
    internal = _citation(
        "internal-v1-c000", "internal", 1, "内部赔付审批流程", visibility="internal"
    )
    now = datetime.now(timezone.utc)

    async def scenario():
        # Stale v1 rejected; current v2 comes from bounded SQL supplement.
        knowledge = _FakeKnowledge(
            [v1, v2], role="operator", valid_ids={v2.chunk_id}, sql_rows=[v2]
        )
        service = KnowledgeRetrievalService(
            knowledge=knowledge,
            es_search=_FakeES(["return-policy-v1-c000"]),
            embedding_guard=_FakeGuard(),
            vector_store=_FakeStore(["return-policy-v1-c000"]),
            route_timeout_sec=1.0,
            candidate_limit=10,
            verify_limit=10,
            target_limit=5,
            clock=lambda: now,
        )
        result = await service.search(
            ctx, KnowledgeSearchRequest(query="退货政策", category="laptop", limit=2)
        )
        assert knowledge.authorized == 1
        assert result.source == "hybrid+sql_supplement"
        assert result.supplemented == 1
        assert result.rejected_candidates == 1
        assert [c.chunk_id for c in result.citations] == [v2.chunk_id]
        assert result.citations[0].version == 2
        assert result.handoff is False and result.handoff_reason is None
        assert result.degraded is False and result.exhaustive is True
        assert result.allowed_visibilities == ("public", "internal")
        # Consumers only see public; internal is filtered out by both routes.
        consumer = _FakeKnowledge([internal], role="consumer", valid_ids={internal.chunk_id})
        consumer_service = KnowledgeRetrievalService(
            knowledge=consumer, es_search=_FakeES([internal.chunk_id]),
            embedding_guard=_FakeGuard(), vector_store=_FakeStore([internal.chunk_id]),
            candidate_limit=10, verify_limit=10, target_limit=5, clock=lambda: now,
        )
        hidden = await consumer_service.search(
            ctx, KnowledgeSearchRequest(query="内部赔付", category="laptop")
        )
        assert hidden.allowed_visibilities == ("public",)
        assert hidden.citations == () and hidden.handoff is True

        # Both routes down -> bounded SQL fallback marked degraded.
        fallback = KnowledgeRetrievalService(
            knowledge=_FakeKnowledge([v2], role="operator", sql_rows=[v2]),
            es_search=_FakeES(error=SearchBackendError("down")),
            embedding_guard=_FakeGuard(available=False),
            vector_store=_FakeStore(error=MilvusUnavailableError("down")),
            candidate_limit=10, verify_limit=10, target_limit=5, clock=lambda: now,
        )
        sql_only = await fallback.search(
            ctx, KnowledgeSearchRequest(query="十五天价保", category="laptop")
        )
        assert sql_only.source == "sql_fallback"
        assert sql_only.degraded is True and sql_only.exhaustive is False
        assert [c.chunk_id for c in sql_only.citations] == [v2.chunk_id]
        assert sql_only.handoff is False

        # Single route preserves order; no evidence -> explicit handoff.
        empty = KnowledgeRetrievalService(
            knowledge=_FakeKnowledge([v1], role="operator", valid_ids=set()),
            es_search=_FakeES(["return-policy-v1-c000"]),
            embedding_guard=_FakeGuard(available=False),
            vector_store=_FakeStore(error=MilvusUnavailableError("down")),
            candidate_limit=10, verify_limit=10, target_limit=5, clock=lambda: now,
        )
        none = await empty.search(
            ctx, KnowledgeSearchRequest(query="七天无理由", category="laptop")
        )
        assert none.source == "es_only" and none.degraded is True
        assert none.citations == () and none.handoff is True
        assert none.handoff_reason == "no_evidence"
        assert none.rejected_candidates == 1

        with pytest.raises(KnowledgeInputError):
            await service.search(ctx, KnowledgeSearchRequest(query="  "))

    _run(scenario())


def test_f20_unit_stale_index_expired_withdrawn_and_new_version_citation():
    now = datetime.now(timezone.utc)
    expired_until = now - timedelta(minutes=1)
    old = _citation(
        "price-v1-c000", "price-policy", 1, "价保七天旧政策",
        effective_from=now - timedelta(days=1), effective_until=expired_until,
    )
    new = _citation(
        "price-v2-c000", "price-policy", 2, "价保十五天新政策",
        effective_from=now - timedelta(minutes=1),
    )

    async def scenario():
        # Stale index still contains expired v1; recheck rejects and hands off.
        stale = _FakeKnowledge([old], role="operator", valid_ids=set(), sql_rows=[])
        service = KnowledgeRetrievalService(
            knowledge=stale,
            es_search=_FakeES([old.chunk_id]),
            embedding_guard=_FakeGuard(),
            vector_store=_FakeStore([old.chunk_id]),
            candidate_limit=10, verify_limit=10, target_limit=5, clock=lambda: now,
        )
        result = await service.search(
            _ctx(), KnowledgeSearchRequest(query="价保政策", category="laptop")
        )
        assert result.citations == ()
        assert result.handoff is True and result.handoff_reason == "no_evidence"
        assert result.rejected_candidates >= 1
        assert result.verified_candidates == 1
        assert stale.fetch_calls[-1][0] == [old.chunk_id]
        # After new index version, cite the current version only.
        fresh = _FakeKnowledge([old, new], role="operator", valid_ids={new.chunk_id})
        fresh_service = KnowledgeRetrievalService(
            knowledge=fresh,
            es_search=_FakeES([new.chunk_id]),
            embedding_guard=_FakeGuard(),
            vector_store=_FakeStore([new.chunk_id]),
            candidate_limit=10, verify_limit=10, target_limit=5, clock=lambda: now,
        )
        cited = await fresh_service.search(
            _ctx(), KnowledgeSearchRequest(query="价保政策", category="laptop")
        )
        assert [c.chunk_id for c in cited.citations] == [new.chunk_id]
        assert cited.citations[0].version == 2
        assert "十五天" in cited.citations[0].content
        assert cited.handoff is False and cited.source == "hybrid"
        assert fresh_service.verify_citation is not None
        valid = await fresh_service.verify_citation(_ctx(), new.chunk_id, category="laptop")
        assert valid is not None and valid.version == 2
        missing = await fresh_service.verify_citation(_ctx(), old.chunk_id, category="laptop")
        assert missing is None

    _run(scenario())


class _IndexKnowledge:
    def __init__(self, document):
        self.document = document
        self.calls = 0

    async def load_indexable_document(self, context, document_id):
        self.calls += 1
        assert document_id == self.document.document_id
        return self.document


class _IndexES:
    def __init__(self):
        self.indexed = []

    async def ensure_index(self):
        return False

    async def index_chunk(self, **kwargs):
        self.indexed.append(kwargs)


class _IndexGuard:
    def __init__(self, outcome):
        self.outcome = outcome
        self.seen = []

    async def embed_documents(self, items):
        self.seen.extend(items)
        return self.outcome


class _IndexStore:
    def __init__(self):
        self.rows = []

    async def upsert_knowledge_chunk(self, **kwargs):
        self.rows.append(kwargs)
        return f"{kwargs['tenant_id']}:{kwargs['chunk_id']}:v{kwargs['version']}"


def _indexable_document():
    now = datetime.now(timezone.utc)
    chunks = tuple(
        IndexableChunk(
            chunk_id=f"policy-v1-c{i:03d}",
            document_id="policy",
            version=1,
            chunk_index=i,
            page=1,
            heading="退货",
            content=f"内容 {i}",
            embed_text=f"标题：政策\n内容 {i}",
            token_count=5,
            title="政策",
            visibility="public",
            scope_categories=("laptop",),
            scope_skus=(),
            scope_regions=(),
            scope_channels=(),
            effective_from=now,
            effective_until=None,
        )
        for i in range(3)
    )
    return IndexableDocument(document_id="policy", version=1, title="政策", chunks=chunks)


def test_indexer_writes_es_and_pauses_pending_vectors_without_dropping():
    ctx = _ctx()
    doc = _indexable_document()

    async def scenario():
        es = _IndexES()
        store = _IndexStore()
        guard = _IndexGuard(
            SimpleNamespace(
                processed=(("policy-v1-c000", _vec()),),
                pending=(("policy-v1-c001", "x"), ("policy-v1-c002", "y")),
                paused=True,
                reason="embedding_oom",
            )
        )
        indexer = KnowledgeIndexer(
            knowledge=_IndexKnowledge(doc), es_search=es,
            embedding_guard=guard, vector_store=store,
        )
        outcome = await indexer.index_document(ctx, "policy")
        assert outcome.es_indexed == 3 and len(es.indexed) == 3
        assert outcome.vector_indexed == 1 and len(store.rows) == 1
        assert outcome.pending_vectors == 2 and outcome.degraded is True
        assert outcome.reason == "embedding_oom"
        assert len(guard.seen) == 3
        # All vectors processed -> no pending; ES remains indexed.
        es2, store2 = _IndexES(), _IndexStore()
        guard2 = _IndexGuard(
            SimpleNamespace(
                processed=tuple((c.chunk_id, _vec()) for c in doc.chunks),
                pending=(),
                paused=False,
                reason=None,
            )
        )
        outcome2 = await KnowledgeIndexer(
            knowledge=_IndexKnowledge(doc), es_search=es2,
            embedding_guard=guard2, vector_store=store2,
        ).index_document(ctx, "policy")
        assert outcome2.vector_indexed == 3 and outcome2.pending_vectors == 0
        assert outcome2.degraded is False and len(store2.rows) == 3

    _run(scenario())


def test_knowledge_events_route_to_both_worker_targets():
    assert target_for_event("knowledge.published") == ("search_docs", "milvus_vectors")
    assert target_for_event("knowledge.withdrawn") == ("search_docs", "milvus_vectors")
    assert target_for_event("knowledge.deleted") == ("search_docs", "milvus_vectors")
    assert KnowledgeService._normalize_filters(category="Laptop", sku_id="SKU-1", region=None, channel="web") == {
        "category": "laptop", "sku_id": "SKU-1", "region": None, "channel": "web",
    }
