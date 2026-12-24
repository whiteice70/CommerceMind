from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.test_m2_02_outbox_kafka import (
    _ctx,
    _drop_database,
    _prepare_outbox_database,
    _run,
)
from app.commerce import CatalogService, build_product_input
from app.core.config import Settings
from app.evaluation import (
    fixed_eval_dataset,
    format_eval_summary,
    run_retrieval_evaluation,
)
from app.knowledge import (
    KnowledgeIndexer,
    KnowledgeRetrievalService,
    KnowledgeSearchRequest,
    KnowledgeService,
    S3DocumentStore,
)
from app.rag import (
    EmbeddingGuard,
    HybridSearchRequest,
    HybridSearchService,
    MilvusVectorStore,
    Neo4jGraphStore,
    RemoteEmbeddingClient,
)
from app.search import ElasticKnowledgeSearch, ElasticProductSearch

ROOT = Path(__file__).resolve().parents[2]
MODEL_PATH = ROOT / "embedding" / "bge-m3"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def eval_gpu_service():
    port = _free_port()
    log_path = Path(tempfile.mkstemp(prefix="cm-m305-bge-", suffix=".log")[1])
    env = os.environ.copy()
    env.update(
        {
            "EMBED_PORT": str(port),
            "EMBED_HOST": "127.0.0.1",
            "EMBED_MODEL_PATH": str(MODEL_PATH),
            "EMBED_MODEL": "BAAI/bge-m3",
            "EMBED_DEVICE": "cuda",
            "EMBED_FP16": "1",
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
        }
    )
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        env.pop(key, None)
    log_file = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [os.environ.get("CM_MODEL_PYTHON", sys.executable), str(ROOT / "model-service" / "server.py")],
        cwd=str(ROOT),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.time() + 180
        ready = False
        sync = httpx.Client(trust_env=False, timeout=2.0)
        try:
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    response = sync.get(f"http://127.0.0.1:{port}/health")
                    if (
                        response.status_code == 200
                        and response.json().get("loaded")
                        and response.json().get("cuda")
                    ):
                        ready = True
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.5)
        finally:
            sync.close()
        log_file.flush()
        assert ready, (
            "GPU model service not ready: "
            + log_path.read_text(encoding="utf-8", errors="replace")[-1500:]
        )
        yield port
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log_file.close()
        try:
            log_path.unlink()
        except OSError:
            pass


@pytest.fixture
def eval_env(isolated_test_env: dict[str, str], eval_gpu_service: int):
    db_name = f"cmh_m305_{secrets.token_hex(4)}"
    data = _run(_prepare_outbox_database(isolated_test_env, db_name))
    data.update(
        {
            "env": isolated_test_env,
            "db_name": db_name,
            "gpu_port": eval_gpu_service,
            "index": f"cm-test-eval-{secrets.token_hex(4)}",
            "collection": f"cm_test_eval_vectors_{secrets.token_hex(4)}",
            "kindex": f"cm-test-keval-{secrets.token_hex(4)}",
            "kcollection": f"cm_test_keval_vectors_{secrets.token_hex(4)}",
        }
    )
    try:
        yield data
    finally:
        _run(_drop_database(isolated_test_env, db_name))


def _settings(data) -> Settings:
    env = data["env"]
    return Settings(
        app_env="test",
        pg_host="127.0.0.1",
        pg_port=15432,
        postgres_db=data["db_name"],
        pg_app_password=env["PG_APP_PASSWORD"],
        es_url="http://127.0.0.1:19200",
        es_app_user="cm_search",
        es_app_password=env["ES_APP_PASSWORD"],
        search_index=data["index"],
        search_timeout_sec=3.0,
        search_max_candidates=50,
        search_max_results=10,
        milvus_uri="http://127.0.0.1:19530",
        milvus_collection=data["collection"],
        milvus_timeout_sec=3.0,
        embed_service_url=f"http://127.0.0.1:{data['gpu_port']}",
        embed_timeout_sec=10.0,
        embed_batch=8,
        neo4j_uri="bolt://127.0.0.1:17687",
        neo4j_password=env["NEO4J_PASSWORD"],
        neo4j_timeout_sec=3.0,
        retrieval_route_timeout_sec=3.0,
        retrieval_candidate_limit=50,
        retrieval_verify_limit=30,
        retrieval_target_limit=5,
        knowledge_search_index=data["kindex"],
        knowledge_milvus_collection=data["kcollection"],
        knowledge_chunk_tokens=450,
        knowledge_chunk_overlap=60,
        knowledge_verify_limit=30,
        knowledge_target_limit=5,
        docs_s3_endpoint="http://127.0.0.1:19100",
        docs_s3_access_key=env["DOCS_S3_ACCESS_KEY"],
        docs_s3_secret_key=env["DOCS_S3_SECRET_KEY"],
        docs_s3_bucket="cm-documents",
        docs_s3_timeout_sec=3.0,
        enable_rerank=False,
        enable_long_memory=False,
        enable_semantic_faq=False,
    )


@asynccontextmanager
async def _resources(data):
    settings = _settings(data)
    engine = create_async_engine(settings.sqlalchemy_url(), pool_size=4, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    catalog = CatalogService(factory)
    es = ElasticProductSearch.from_settings(settings)
    knowledge_es = ElasticKnowledgeSearch.from_settings(settings)
    embed_client = RemoteEmbeddingClient.from_settings(settings)
    guard = EmbeddingGuard(embed_client, batch_size=8, probe_timeout_sec=5.0)
    store = MilvusVectorStore.from_settings(settings)
    knowledge_store = MilvusVectorStore(
        uri=settings.milvus_uri,
        collection=settings.knowledge_milvus_collection,
        token=settings.milvus_token.get_secret_value(),
        timeout_sec=settings.milvus_timeout_sec,
        dim=1024,
    )
    graph = Neo4jGraphStore.from_settings(settings)
    storage = S3DocumentStore.from_settings(settings)
    knowledge_service = KnowledgeService(
        factory,
        storage,
        chunk_max_tokens=settings.knowledge_chunk_tokens,
        chunk_overlap_tokens=settings.knowledge_chunk_overlap,
        max_document_bytes=settings.knowledge_max_document_bytes,
    )
    knowledge_indexer = KnowledgeIndexer(
        knowledge=knowledge_service,
        es_search=knowledge_es,
        embedding_guard=guard,
        vector_store=knowledge_store,
    )
    try:
        await es.delete_index()
        await es.ensure_index()
        await knowledge_es.delete_index()
        await knowledge_es.ensure_index()
        await store.ensure_collection()
        yield {
            "factory": factory,
            "catalog": catalog,
            "es": es,
            "knowledge_es": knowledge_es,
            "embed_client": embed_client,
            "guard": guard,
            "store": store,
            "knowledge_store": knowledge_store,
            "graph": graph,
            "storage": storage,
            "knowledge_service": knowledge_service,
            "knowledge_indexer": knowledge_indexer,
            "settings": settings,
        }
    finally:
        ctx = _ctx(data, "tenant_a", "operator_a")
        try:
            await graph.clear_tenant(ctx)
        except Exception:
            pass
        for closer in (
            graph.close,
            store.drop_collection,
            knowledge_store.drop_collection,
            store.close,
            knowledge_store.close,
            es.delete_index,
            knowledge_es.delete_index,
            es.aclose,
            knowledge_es.aclose,
            embed_client.aclose,
            storage.aclose,
        ):
            try:
                await closer()
            except Exception:
                pass
        await engine.dispose()


async def _seed_corpus(data, res, dataset):
    ctx = _ctx(data, "tenant_a", "operator_a")
    catalog = res["catalog"]
    rows = [
        build_product_input(
            sku_id=spec.sku_id,
            title=spec.title,
            category=spec.category,
            price_minor=spec.price_minor,
            currency=spec.currency,
            memory_gb=spec.memory_gb,
            attributes=spec.attributes,
            stock_qty=spec.stock_qty,
            status=spec.status,
        )
        for spec in dataset.products
    ]
    await catalog.import_products(ctx, rows)
    records_map = await catalog.fetch_search_candidates(
        ctx, [spec.sku_id for spec in dataset.products]
    )
    records = [records_map[spec.sku_id] for spec in dataset.products]

    texts = [
        f"{record.title} {record.attributes.get('model', '')} "
        f"{record.attributes.get('usage', '')}"
        for record in records
    ]
    vectors = []
    for start in range(0, len(texts), 8):
        batch = texts[start : start + 8]
        embedded = await res["embed_client"].embed(batch, batch_size=len(batch))
        vectors.extend(embedded.vectors)
    for record, vector in zip(records, vectors):
        await res["es"].index_product(record)
        await res["store"].upsert_product(
            tenant_id=str(record.tenant_id),
            sku_id=record.sku_id,
            version=record.version,
            vector=vector,
            content=f"{record.title} {record.attributes.get('usage', '')}",
        )

    for spec in dataset.knowledge_docs:
        await res["knowledge_service"].create_document(
            ctx, spec.document_id, spec.title
        )
        published = await res["knowledge_service"].publish_document(
            ctx,
            spec.document_id,
            content=spec.content,
            content_type="text/plain",
            title=spec.title,
            visibility="public",
        )
        assert published.publish_version == 1
        indexed = await res["knowledge_indexer"].index_document(ctx, spec.document_id)
        assert indexed.chunk_count == 1
        assert indexed.es_indexed == 1 and indexed.vector_indexed == 1

    standard_refs = sorted({rel.right_ref for rel in dataset.graph_relations})
    product_refs = sorted({rel.left_ref for rel in dataset.graph_relations})
    for ref in product_refs:
        await res["graph"].upsert_entity(ctx, ref=ref, kind="product")
    for ref in standard_refs:
        await res["graph"].upsert_entity(ctx, ref=ref, kind="standard")
    for rel in dataset.graph_relations:
        ok = await res["graph"].upsert_relation(
            ctx,
            left_ref=rel.left_ref,
            right_ref=rel.right_ref,
            status=rel.status,
            approved=rel.approved,
            source="eval-seed",
        )
        assert ok is True
    return records


def test_m3_05_real_200_query_comparison_es_vector_hybrid_graph_and_rerank_unmeasured(eval_env):
    data = eval_env
    dataset = fixed_eval_dataset()

    async def scenario():
        async with _resources(data) as res:
            await _seed_corpus(data, res, dataset)
            catalog = res["catalog"]
            es = res["es"]
            guard = res["guard"]
            store = res["store"]
            graph = res["graph"]
            ctx = _ctx(data, "tenant_a", "operator_a")

            es_only = HybridSearchService(
                catalog=catalog, es_search=es, embedding_guard=None, vector_store=None,
                graph_store=None, route_timeout_sec=3.0, candidate_limit=50,
                verify_limit=30, target_limit=10,
            )
            vector_only = HybridSearchService(
                catalog=catalog, es_search=None, embedding_guard=guard, vector_store=store,
                graph_store=None, route_timeout_sec=3.0, candidate_limit=50,
                verify_limit=30, target_limit=10,
            )
            hybrid = HybridSearchService(
                catalog=catalog, es_search=es, embedding_guard=guard, vector_store=store,
                graph_store=graph, route_timeout_sec=3.0, candidate_limit=50,
                verify_limit=30, target_limit=10,
            )
            service_by_mode = {
                "es_only": es_only,
                "vector_only": vector_only,
                "hybrid": hybrid,
                "graph_on_demand": hybrid,
            }
            knowledge_retrieval = KnowledgeRetrievalService(
                knowledge=res["knowledge_service"],
                es_search=res["knowledge_es"],
                embedding_guard=guard,
                vector_store=res["knowledge_store"],
                route_timeout_sec=3.0,
                candidate_limit=50,
                verify_limit=30,
                target_limit=10,
            )

            async def product_search(mode, query):
                filters = query.filters
                request = HybridSearchRequest(
                    query=query.text,
                    category=filters.get("category"),
                    max_price_minor=filters.get("max_price_minor"),
                    memory_min_gb=filters.get("memory_min_gb"),
                    in_stock_only=bool(filters.get("in_stock_only", True)),
                    limit=10,
                    compatibility_pair=(
                        query.compatibility_pair if mode == "graph_on_demand" else None
                    ),
                )
                result = await service_by_mode[mode].search(ctx, request)
                meta = {
                    "graph_used": bool(result.graph_used),
                    "graph_status": (
                        result.compatibility.status
                        if result.compatibility is not None
                        else None
                    ),
                    "degraded": bool(result.degraded),
                    "source": result.source,
                    "rerank_status": result.rerank_status,
                    "routes": [
                        {"name": route.name, "available": bool(route.available)}
                        for route in result.routes
                    ],
                }
                return [item.sku_id for item in result.items], meta

            async def knowledge_search(mode, query):
                allowed = ("public",)
                if mode == "hybrid":
                    result = await knowledge_retrieval.search(
                        ctx,
                        KnowledgeSearchRequest(query=query.text, limit=10),
                    )
                    return [c.chunk_id for c in result.citations], {
                        "source": result.source,
                        "degraded": bool(result.degraded),
                    }
                tenant_id = str(ctx.tenant_id)
                if mode == "es_only":
                    status, ids = await knowledge_retrieval._es_route(
                        tenant_id, query.text, allowed
                    )
                elif mode == "vector_only":
                    status, ids = await knowledge_retrieval._vector_route(
                        tenant_id, query.text
                    )
                else:
                    raise AssertionError(f"unsupported knowledge mode: {mode}")
                if not ids:
                    return [], {"route": status.name, "available": status.available}
                valid_map, _ = await res["knowledge_service"].fetch_valid_chunks(
                    ctx,
                    ids,
                    allowed_visibilities=allowed,
                    now=datetime.now(timezone.utc),
                )
                ordered = [chunk_id for chunk_id in ids if chunk_id in valid_map][:10]
                return ordered, {
                    "route": status.name,
                    "available": status.available,
                    "verified": len(ordered),
                }

            report = await run_retrieval_evaluation(
                dataset,
                product_search=product_search,
                knowledge_search=knowledge_search,
                rerank_reason=(
                    "ENABLE_RERANK=0 (real reranker disabled; F06a timeout "
                    "fallback verified with fixed stand-in)"
                ),
            )
            rendered = format_eval_summary(report)
            print("EVAL_SUMMARY", rendered)
            report_path = os.environ.get("CMH_RETRIEVAL_EVAL_REPORT")
            if report_path:
                Path(report_path).write_text(
                    json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )

            assert report["dataset"]["query_count"] == 200
            assert report["dataset"]["queries_by_type"] == {
                "model": 40, "fuzzy": 40, "compatibility": 40,
                "policy": 40, "multi_turn": 40,
            }
            assert report["stopped"] is False and report["stop_reason"] is None
            assert report["queries_executed"] == 640
            assert report["config"]["modes"] == [
                "es_only", "vector_only", "hybrid", "graph_on_demand"
            ]
            total_recall = 0.0
            for mode in ("es_only", "vector_only", "hybrid"):
                for query_type in ("model", "fuzzy", "compatibility", "policy", "multi_turn"):
                    cell = report["results"][mode][query_type]
                    assert cell["status"] == "measured", (mode, query_type, cell)
                    assert cell["query_count"] == 40
                    assert 0.0 <= cell["recall_at_10"] <= 1.0
                    assert 0.0 <= cell["mrr_at_10"] <= 1.0
                    assert 0.0 <= cell["ndcg_at_10"] <= 1.0
                    assert cell["p95_latency_ms"] > 0.0
                    total_recall += cell["recall_at_10"]
            assert total_recall > 0.0

            graph_cell = report["results"]["graph_on_demand"]["compatibility"]
            assert graph_cell["status"] == "measured"
            assert graph_cell["query_count"] == 40
            assert graph_cell["graph_queries"] == 40
            assert graph_cell["graph_verdict_accuracy"] == 1.0
            assert graph_cell["graph_degraded_count"] == 0
            for query_type in ("model", "fuzzy", "multi_turn", "policy"):
                assert report["results"]["graph_on_demand"][query_type]["status"] == "not_applicable"

            assert report["rerank"]["status"] == "not_measured"
            assert report["faults"]["F06b"]["status"] == "not_applicable"
            assert "ENABLE_RERANK=0" in report["rerank"]["reason"]
            for query_type in ("model", "fuzzy", "compatibility", "multi_turn", "policy"):
                assert report["results"]["rerank"][query_type]["status"] in {
                    "not_measured", "not_applicable"
                }
            assert report["results"]["rerank"]["model"]["status"] == "not_measured"

    _run(scenario())
