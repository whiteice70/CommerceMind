from __future__ import annotations

import hashlib
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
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
from tests.integration.test_m2_04_product_static_cache import _admin_exec, _admin_query
from app.core.config import Settings
from app.iam.tenant import TenantContext
from app.knowledge import (
    KnowledgeAccessDeniedError,
    KnowledgeIndexer,
    KnowledgeInputError,
    KnowledgePublishForbiddenError,
    KnowledgeRetrievalService,
    KnowledgeSearchRequest,
    KnowledgeService,
    S3DocumentStore,
)
from app.rag import EmbeddingGuard, MilvusVectorStore, RemoteEmbeddingClient
from app.search import ElasticKnowledgeSearch

ROOT = Path(__file__).resolve().parents[2]
MODEL_PATH = ROOT / "embedding" / "bge-m3"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def gpu_model_service():
    port = _free_port()
    log_path = Path(tempfile.mkstemp(prefix="cm-m304-bge-", suffix=".log")[1])
    env = os.environ.copy()
    env.update({
        "EMBED_PORT": str(port), "EMBED_HOST": "127.0.0.1",
        "EMBED_MODEL_PATH": str(MODEL_PATH), "EMBED_MODEL": "BAAI/bge-m3",
        "EMBED_DEVICE": "cuda", "EMBED_FP16": "1",
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
    })
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        env.pop(key, None)
    log_file = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [os.environ.get("CM_MODEL_PYTHON", sys.executable), str(ROOT / "model-service" / "server.py")],
        cwd=str(ROOT), env=env, stdout=log_file, stderr=subprocess.STDOUT,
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
                    if response.status_code == 200 and response.json().get("loaded") and response.json().get("cuda"):
                        ready = True
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.5)
        finally:
            sync.close()
        log_file.flush()
        assert ready, f"GPU model service not ready: {log_path.read_text(encoding='utf-8', errors='replace')[-1500:]}"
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
def knowledge_env(isolated_test_env: dict[str, str], gpu_model_service: int):
    db_name = f"cmh_m304_{secrets.token_hex(4)}"
    data = _run(_prepare_outbox_database(isolated_test_env, db_name))
    data.update({
        "env": isolated_test_env,
        "db_name": db_name,
        "gpu_port": gpu_model_service,
        "kindex": f"cm-test-k-{secrets.token_hex(4)}",
        "collection": f"cm_test_k_vectors_{secrets.token_hex(4)}",
    })
    try:
        yield data
    finally:
        _run(_drop_database(isolated_test_env, db_name))


def _settings(data: dict) -> Settings:
    env = data["env"]
    return Settings(
        app_env="test", pg_host="127.0.0.1", pg_port=15432, postgres_db=data["db_name"],
        pg_app_password=env["PG_APP_PASSWORD"],
        es_url="http://127.0.0.1:19200", es_app_user="cm_search",
        es_app_password=env["ES_APP_PASSWORD"],
        search_index=f"cm-test-p-{secrets.token_hex(3)}",
        knowledge_search_index=data["kindex"],
        search_timeout_sec=3.0,
        milvus_uri="http://127.0.0.1:19530",
        milvus_collection=f"cm_test_p_vectors_{secrets.token_hex(3)}",
        knowledge_milvus_collection=data["collection"],
        milvus_timeout_sec=3.0,
        embed_service_url=f"http://127.0.0.1:{data['gpu_port']}",
        embed_timeout_sec=10.0, embed_batch=8,
        docs_s3_endpoint="http://127.0.0.1:19100",
        docs_s3_access_key=env["DOCS_S3_ACCESS_KEY"],
        docs_s3_secret_key=env["DOCS_S3_SECRET_KEY"],
        docs_s3_bucket="cm-documents", docs_s3_timeout_sec=3.0,
        knowledge_chunk_tokens=450, knowledge_chunk_overlap=60,
        knowledge_verify_limit=30, knowledge_target_limit=5,
        retrieval_route_timeout_sec=5.0,
        retrieval_candidate_limit=50, retrieval_verify_limit=30, retrieval_target_limit=5,
    )


@asynccontextmanager
async def _resources(data, *, clock=None):
    settings = _settings(data)
    engine = create_async_engine(settings.sqlalchemy_url(), pool_size=4, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    storage = S3DocumentStore.from_settings(settings)
    service = KnowledgeService(
        factory, storage,
        chunk_max_tokens=settings.knowledge_chunk_tokens,
        chunk_overlap_tokens=settings.knowledge_chunk_overlap,
        max_document_bytes=settings.knowledge_max_document_bytes,
        clock=clock,
    )
    es = ElasticKnowledgeSearch.from_settings(settings)
    embed_client = RemoteEmbeddingClient.from_settings(settings)
    guard = EmbeddingGuard(embed_client, batch_size=8, probe_timeout_sec=5.0)
    store = MilvusVectorStore(
        uri=settings.milvus_uri,
        collection=settings.knowledge_milvus_collection,
        timeout_sec=settings.milvus_timeout_sec,
        dim=1024,
    )
    indexer = KnowledgeIndexer(
        knowledge=service, es_search=es, embedding_guard=guard, vector_store=store
    )
    retrieval = KnowledgeRetrievalService(
        knowledge=service, es_search=es, embedding_guard=guard, vector_store=store,
        route_timeout_sec=settings.retrieval_route_timeout_sec,
        candidate_limit=settings.retrieval_candidate_limit,
        verify_limit=settings.knowledge_verify_limit,
        target_limit=settings.knowledge_target_limit,
        clock=clock,
    )
    try:
        await es.delete_index()
        await es.ensure_index()
        yield factory, storage, service, es, guard, store, indexer, retrieval, settings
    finally:
        try:
            await store.drop_collection()
        except Exception:
            pass
        try:
            await store.close()
        finally:
            await es.delete_index()
            await es.aclose()
            await embed_client.aclose()
            await storage.aclose()
            await engine.dispose()


def _policy_content() -> bytes:
    page1 = (
        "# 退货政策\n"
        "本店支持七天无理由退货。退货商品需保持完好，配件与包装齐全。\n"
        + ("七天无理由退货流程：用户提交申请后等待审核，寄回商品并填写物流单号。" * 40)
    )
    page2 = (
        "# 换货政策\n"
        "质量问题十五天内可换货。换货需提供订单号与质量凭证。\n"
        + ("十五天换货流程：检测确认质量问题后安排换新或补发，运费由本店承担。" * 35)
    )
    return (page1 + "\f" + page2).encode("utf-8")


def test_publish_chunk_citation_minio_tenant_scope_and_internal_visibility(knowledge_env):
    data = knowledge_env
    now = datetime.now(timezone.utc)

    async def scenario():
        async with _resources(data) as (
            factory, storage, service, es, guard, store, indexer, retrieval, settings
        ):
            ctx = _ctx(data, "tenant_a", "operator_a")
            consumer_ctx = _ctx(data, "tenant_a", "buyer_a")
            other_ctx = _ctx(data, "tenant_b", "operator_b")
            raw = _policy_content()
            draft = await service.create_document(ctx, "return-policy", "退货与换货政策")
            assert draft.status == "draft" and draft.current_version == 0
            with pytest.raises(KnowledgePublishForbiddenError):
                await service.publish_document(
                    consumer_ctx, "return-policy", content=raw, content_type="text/plain"
                )
            with pytest.raises(KnowledgeInputError):
                await service.publish_document(
                    ctx, "return-policy", content=raw, content_type="application/pdf"
                )
            with pytest.raises(KnowledgeInputError):
                await service.publish_document(
                    ctx, "return-policy", content=raw,
                    effective_from=now, effective_until=now - timedelta(seconds=1),
                )
            with pytest.raises(KnowledgeInputError):
                await service.create_document(ctx, "Bad ID!", "坏编号")
            with pytest.raises(KnowledgeInputError):
                await service.publish_document(
                    ctx, "return-policy", content=raw, visibility="secret"
                )

            result = await service.publish_document(
                ctx, "return-policy",
                content=raw,
                content_type="text/plain",
                title="退货与换货政策",
                visibility="public",
                categories=["laptop"],
                regions=["cn-east"],
                channels=["web"],
                effective_from=now - timedelta(hours=1),
                effective_until=now + timedelta(hours=2),
            )
            assert result.publish_version == 1
            assert result.chunk_count >= 2
            assert len(result.job_ids) == 2
            assert result.sha256 == hashlib.sha256(raw).hexdigest()
            assert f"/{data['tenant_a']}/return-policy/v1/" in result.object_key
            assert await storage.get(result.object_key) == raw

            # Authoritative rows: document, immutable version, page-aware chunks.
            version_rows = await _admin_query(
                data["env"], data["db_name"],
                "SELECT version, visibility, scope_categories, effective_until, "
                "original_sha256, content_bytes FROM knowledge.document_versions "
                "WHERE document_id = 'return-policy'",
            )
            assert len(version_rows) == 1
            assert version_rows[0][0] == 1 and version_rows[0][1] == "public"
            assert version_rows[0][2] == ["laptop"]
            assert version_rows[0][4] == result.sha256
            chunk_rows = await _admin_query(
                data["env"], data["db_name"],
                "SELECT chunk_id, version, page, token_count FROM knowledge.chunks "
                "WHERE document_id = 'return-policy' ORDER BY chunk_index",
            )
            assert {row[2] for row in chunk_rows} == {1, 2}
            assert all(row[1] == 1 and 1 <= row[3] <= 450 for row in chunk_rows)
            doc_row = await _admin_query(
                data["env"], data["db_name"],
                "SELECT status, current_version FROM knowledge.documents WHERE document_id = 'return-policy'",
            )
            assert doc_row[0] == ("published", 1)
            outbox = await _admin_query(
                data["env"], data["db_name"],
                "SELECT event_type, source_version, topic, payload->>'chunk_count' "
                "FROM events.outbox WHERE entity_type = 'knowledge'",
            )
            assert outbox[0][:3] == ("knowledge.published", 1, "knowledge.events")
            assert int(outbox[0][3]) == result.chunk_count
            jobs = await _admin_query(
                data["env"], data["db_name"],
                "SELECT target, operation, source_version, status FROM workers.jobs "
                "WHERE entity_type = 'knowledge' ORDER BY target",
            )
            assert jobs == [("milvus_vectors", "upsert", 1, "pending"), ("search_docs", "upsert", 1, "pending")]

            # Real ES + Milvus + BGE-M3 chunk indexing.
            outcome = await indexer.index_document(ctx, "return-policy")
            assert outcome.version == 1
            assert outcome.chunk_count == result.chunk_count
            assert outcome.es_indexed == result.chunk_count
            assert outcome.vector_indexed == result.chunk_count
            assert outcome.pending_vectors == 0 and outcome.degraded is False

            request = KnowledgeSearchRequest(
                query="七天无理由退货", category="laptop", region="cn-east",
                channel="web", limit=3,
            )
            found = await retrieval.search(ctx, request)
            assert found.handoff is False and found.handoff_reason is None
            assert found.source.startswith("hybrid")
            assert found.degraded is False and found.exhaustive is True
            assert found.routes[0].available and found.routes[1].available
            assert found.verified_candidates <= 30 and len(found.citations) <= 3
            assert found.citations
            top_text = " ".join(c.content for c in found.citations)
            assert "七天无理由退货" in top_text
            assert all(c.document_id == "return-policy" and c.version == 1 for c in found.citations)
            assert all(c.page in {1, 2} and c.visibility == "public" for c in found.citations)
            target = next(c for c in found.citations if "七天无理由退货" in c.content)
            verified = await retrieval.verify_citation(
                ctx, target.chunk_id, category="laptop", region="cn-east", channel="web"
            )
            assert verified is not None and verified.chunk_id == target.chunk_id

            # Tenant isolation and scope mismatch never leak the policy.
            other = await retrieval.search(other_ctx, request)
            assert other.citations == () and other.handoff is True
            assert other.handoff_reason == "no_evidence"
            wrong_scope = await retrieval.search(
                ctx, KnowledgeSearchRequest(query="七天无理由退货", category="phone", region="cn-east", channel="web")
            )
            assert wrong_scope.citations == () and wrong_scope.handoff is True
            missing_scope = await retrieval.search(
                ctx, KnowledgeSearchRequest(query="七天无理由退货")
            )
            assert missing_scope.citations == () and missing_scope.handoff is True

            # Internal policy is unavailable to consumers but visible to operators.
            await service.create_document(ctx, "internal-playbook", "内部赔付流程")
            await service.publish_document(
                ctx, "internal-playbook",
                content="内部赔付审批流程：仅客服与运营可见，需主管复核。",
                visibility="internal", categories=["laptop"],
                effective_from=now - timedelta(hours=1),
            )
            await indexer.index_document(ctx, "internal-playbook")
            internal_req = KnowledgeSearchRequest(query="内部赔付审批流程", category="laptop")
            consumer_result = await retrieval.search(consumer_ctx, internal_req)
            assert consumer_result.allowed_visibilities == ("public",)
            assert consumer_result.citations == () and consumer_result.handoff is True
            operator_result = await retrieval.search(ctx, internal_req)
            assert operator_result.allowed_visibilities == ("public", "internal")
            assert operator_result.citations
            assert all(c.visibility == "internal" for c in operator_result.citations)

            # Revocation stops retrieval before any external search.
            await _admin_exec(
                data,
                "DELETE FROM iam.memberships WHERE tenant_id = :t AND user_id = :u",
                {"t": data["tenant_a"], "u": data["buyer_a"]},
            )
            with pytest.raises(KnowledgeAccessDeniedError):
                await retrieval.search(consumer_ctx, internal_req)
            with pytest.raises(KnowledgeAccessDeniedError):
                await retrieval.verify_citation(consumer_ctx, operator_result.citations[0].chunk_id)

    _run(scenario())


def test_f20_stale_index_expiry_withdraw_handoff_and_new_version_citation(knowledge_env):
    data = knowledge_env
    t0 = datetime(2026, 12, 23, 1, 0, tzinfo=timezone.utc)
    clock_box = {"now": t0}

    async def scenario():
        async with _resources(data, clock=lambda: clock_box["now"]) as (
            factory, storage, service, es, guard, store, indexer, retrieval, settings
        ):
            ctx = _ctx(data, "tenant_a", "operator_a")

            # Expired document with stale index entry: recheck drops it and hands off.
            await service.create_document(ctx, "expiry-policy", "时效政策")
            expired_pub = await service.publish_document(
                ctx, "expiry-policy",
                content="时效政策：本活动仅在今日有效，过期后不再适用。",
                categories=["laptop"],
                effective_from=t0 - timedelta(hours=1),
                effective_until=t0 + timedelta(hours=1),
            )
            indexed = await indexer.index_document(ctx, "expiry-policy")
            assert indexed.version == 1 and indexed.es_indexed == 1
            req = KnowledgeSearchRequest(query="时效政策", category="laptop")
            before = await retrieval.search(ctx, req)
            assert [c.chunk_id for c in before.citations] == [
                f"expiry-policy-v1-c000"
            ]
            # Advance the service/retrieval clock past expiry; index still holds v1.
            clock_box["now"] = t0 + timedelta(hours=2)
            still_indexed = await es.search_chunk_ids(
                tenant_id=str(data["tenant_a"]), query="时效政策",
                allowed_visibilities=["public"], size=10,
            )
            assert "expiry-policy-v1-c000" in still_indexed
            expired = await retrieval.search(ctx, req)
            assert expired.citations == ()
            assert expired.handoff is True and expired.handoff_reason == "no_evidence"
            assert expired.rejected_candidates >= 1
            assert expired.verified_candidates >= 1
            assert expired.routes[0].available and expired.routes[1].available

            # Withdraw without index sync: old chunks are immediately uncitable.
            clock_box["now"] = t0
            await service.create_document(ctx, "withdraw-policy", "撤回政策")
            first_pub = await service.publish_document(
                ctx, "withdraw-policy",
                content="撤回政策旧版本：支持七天无理由退货。",
                categories=["laptop"],
                effective_from=t0 - timedelta(hours=1),
                effective_until=t0 + timedelta(hours=10),
            )
            assert first_pub.publish_version == 1
            await indexer.index_document(ctx, "withdraw-policy")
            withdraw_req = KnowledgeSearchRequest(query="撤回政策", category="laptop")
            cited = await retrieval.search(ctx, withdraw_req)
            assert cited.citations and cited.citations[0].version == 1

            clock_box["now"] = t0 + timedelta(hours=1)
            withdrawn = await service.withdraw_document(ctx, "withdraw-policy")
            assert withdrawn.already_withdrawn is False and withdrawn.version == 2
            assert len(withdrawn.job_ids) == 2
            again = await service.withdraw_document(ctx, "withdraw-policy")
            assert again.already_withdrawn is True and again.version == 2
            assert again.job_ids == ()
            # Stale index still has v1, but current_status is withdrawn.
            clock_box["now"] = t0 + timedelta(hours=1, minutes=5)
            stale_after_withdraw = await retrieval.search(ctx, withdraw_req)
            assert stale_after_withdraw.citations == ()
            assert stale_after_withdraw.handoff is True
            assert stale_after_withdraw.handoff_reason == "no_evidence"
            assert stale_after_withdraw.rejected_candidates >= 1

            # Republish new policy; before indexing, stale v1 is rejected and
            # bounded SQL returns the new current version instead of old policy.
            clock_box["now"] = t0 + timedelta(hours=2)
            second_pub = await service.publish_document(
                ctx, "withdraw-policy",
                content="撤回政策新版本：支持十五天无理由退货，并新增价保服务。",
                categories=["laptop"],
                effective_from=t0 + timedelta(hours=2),
                effective_until=t0 + timedelta(hours=10),
            )
            assert second_pub.publish_version == 3
            clock_box["now"] = t0 + timedelta(hours=2, minutes=5)
            lagging = await retrieval.search(ctx, withdraw_req)
            assert lagging.citations
            assert lagging.citations[0].version == 3
            assert "十五天" in lagging.citations[0].content
            assert "旧版本" not in lagging.citations[0].content
            assert lagging.source.endswith("+sql_supplement")
            assert lagging.supplemented >= 1 and lagging.rejected_candidates >= 1
            assert lagging.handoff is False

            # Publish the new index version -> citation is cleanly from v3.
            new_index = await indexer.index_document(ctx, "withdraw-policy")
            assert new_index.version == 3 and new_index.es_indexed >= 1
            assert new_index.vector_indexed == new_index.chunk_count
            fresh = await retrieval.search(ctx, withdraw_req)
            assert fresh.citations
            assert fresh.citations[0].version == 3
            assert "十五天" in fresh.citations[0].content
            assert fresh.source == "hybrid" and fresh.supplemented == 0
            assert fresh.handoff is False
            assert all(c.version == 3 for c in fresh.citations)

    _run(scenario())
