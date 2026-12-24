from __future__ import annotations

import json
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.test_m2_02_outbox_kafka import (
    _ctx,
    _drop_database,
    _prepare_outbox_database,
    _run,
)
from tests.integration.test_m2_04_product_static_cache import _admin_query
from app.agent import GatewayGuideModelClient, ToolLoopLimits, build_guide_graph
from app.commerce import CatalogService, build_product_input
from app.core.config import Settings
from app.infrastructure.cache import AsyncRedisCache
from app.knowledge import (
    KnowledgeInputError,
    KnowledgeService,
    PublicFAQService,
    S3DocumentStore,
)
from app.model_gateway import (
    ModelGateway,
    ModelLedger,
    ProviderError,
    ProviderResponse,
    TokenUsage,
)

HOST = "127.0.0.1"
REDIS_PORT = 16379
S3_ENDPOINT = "http://127.0.0.1:19100"


@pytest.fixture
def faq_env(isolated_test_env: dict[str, str]):
    db_name = f"cmh_m405_{secrets.token_hex(4)}"
    data = _run(_prepare_outbox_database(isolated_test_env, db_name))
    data.update({"env": isolated_test_env, "db_name": db_name})
    try:
        yield data
    finally:
        _run(_drop_database(isolated_test_env, db_name))


class ScriptedProvider:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = 0
        self.prompts: list[str] = []

    provider_name = "fixture-primary"
    model = "cm-primary-v1"
    simulated = True

    async def invoke(self, request, attempt_id):
        self.calls += 1
        self.prompts.append(request.prompt or "")
        item = self.responses.pop(0) if self.responses else "{}"
        if item == "__UNAVAILABLE__":
            raise ProviderError(
                "all providers down", status_code=503,
                dispatched=False, retryable=True,
            )
        text = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return ProviderResponse(
            text=text,
            usage=TokenUsage(
                input_tokens=min(request.input_token_limit, 100),
                cached_read_tokens=0,
                output_tokens=min(request.output_token_limit, 20),
            ),
            provider_request_id=f"m405-scripted-{attempt_id}",
        )

    async def confirm_stopped(self, attempt_id):
        return True


def _settings(data):
    env = data["env"]
    return Settings(
        app_env="test",
        pg_host=HOST, pg_port=15432, postgres_db=data["db_name"],
        pg_app_password=env["PG_APP_PASSWORD"],
        cache_host=HOST, cache_port=REDIS_PORT,
        docs_s3_endpoint=S3_ENDPOINT,
        docs_s3_access_key=env["DOCS_S3_ACCESS_KEY"],
        docs_s3_secret_key=env["DOCS_S3_SECRET_KEY"],
        docs_s3_bucket="cm-documents", docs_s3_timeout_sec=3.0,
        enable_long_memory=False, enable_semantic_faq=False,
        faq_cache_ttl_sec=600,
        model_mode="fixture", allow_paid_llm=False,
        llm_global_limit=4, llm_tenant_limit=2, llm_user_limit=1,
        turn_model_budget_minor=60,
    )


@asynccontextmanager
async def _stack(data, *, clock=None):
    settings = _settings(data)
    engine = create_async_engine(settings.sqlalchemy_url(), pool_size=4, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    storage = S3DocumentStore.from_settings(settings)
    service = KnowledgeService(
        factory, storage,
        chunk_max_tokens=450, chunk_overlap_tokens=60,
        max_document_bytes=1_000_000, clock=clock,
    )
    raw = Redis(
        host=HOST, port=REDIS_PORT,
        password=data["env"]["CACHE_PASSWORD"],
        decode_responses=True, socket_connect_timeout=2, socket_timeout=2,
    )
    cache = AsyncRedisCache(client=raw, failure_threshold=3, recovery_timeout=0.5)
    faq = PublicFAQService(
        knowledge=service, cache=cache, env="test",
        ttl_seconds=600, clock=clock,
    )
    try:
        yield {
            "factory": factory,
            "service": service,
            "storage": storage,
            "cache": cache,
            "raw": raw,
            "faq": faq,
        }
    finally:
        await cache.aclose()
        await storage.aclose()
        await engine.dispose()


def _runtime_config(context, conversation_id):
    return {
        "configurable": {
            "cm_tenant_id": str(context.tenant_id),
            "cm_user_id": str(context.user_id),
            "cm_conversation_id": str(conversation_id),
            "cm_request_id": context.request_id or "req-m405",
        }
    }


def _payload(run_id, text, *, shopping_context=None, **extra):
    payload = {
        "run_id": str(run_id),
        "execution_version": 1,
        "text": text,
        "client_message_id": "m1",
        "reference_batch_id": None,
        "shopping_context": shopping_context,
        "final_ready": False,
    }
    payload.update(extra)
    return payload


def _model_stack(factory):
    ledger = ModelLedger(factory)
    gateway = ModelGateway(ledger, model_mode="fixture", allow_paid_llm=False)
    provider = ScriptedProvider()
    client = GatewayGuideModelClient(ledger, gateway, provider, None, budget_minor=60)
    return ledger, client, provider


def _graph(factory, *, model_client, faq_service):
    return build_guide_graph(
        None, factory,
        model_client=model_client,
        tool_limits=ToolLoopLimits(),
        knowledge_retrieval=None,
        knowledge_service=None,
        faq_service=faq_service,
        long_memory_enabled=False,
    )


async def _scan_keys(raw, pattern):
    return [key async for key in raw.scan_iter(match=pattern)]


def test_m4_05_public_faq_publish_cache_hit_skips_generation_and_tenant_scope(faq_env):
    data = faq_env

    async def scenario():
        async with _stack(data) as res:
            service = res["service"]
            faq = res["faq"]
            raw = res["raw"]
            factory = res["factory"]
            operator_a = _ctx(data, "tenant_a", "operator_a")
            buyer_a = _ctx(data, "tenant_a", "buyer_a")
            buyer_b = _ctx(data, "tenant_b", "buyer_b")

            await service.create_document(operator_a, "return-policy", "退货政策")
            content = (
                "# 退货政策\n"
                "本店支持七天无理由退货。退货商品需保持完好，配件与包装齐全。"
            )
            with pytest.raises(KnowledgeInputError):
                await service.publish_document(
                    operator_a, "return-policy", content=content,
                    faqs=[{"question": "我的手机号 13800000000 能退货吗"}],
                )
            with pytest.raises(KnowledgeInputError):
                await service.publish_document(
                    operator_a, "return-policy", content=content,
                    faqs=[{"question": "退货政策是什么", "chunk_index": 9}],
                )
            published = await service.publish_document(
                operator_a, "return-policy",
                content=content,
                content_type="text/plain",
                title="退货政策",
                visibility="public",
                faqs=[{"question": "退货政策是什么？", "chunk_index": 0}],
            )
            assert published.publish_version == 1
            assert published.faq_count == 1
            rows = await _admin_query(
                data["env"], data["db_name"],
                "SELECT faq_id, document_id, version, chunk_id, question, "
                "normalized_question, language, tenant_id FROM knowledge.faq_entries",
            )
            assert len(rows) == 1
            faq_row = rows[0]
            assert faq_row[0] == "return-policy-v1-f000"
            assert faq_row[1] == "return-policy" and faq_row[2] == 1
            assert faq_row[3] == "return-policy-v1-c000"
            assert faq_row[5] == "退货政策是什么" and faq_row[6] == "zh-cn"
            assert str(faq_row[7]) == data["tenant_a"]

            ledger, client, provider = _model_stack(factory)
            graph = _graph(factory, model_client=client, faq_service=faq)
            conv = uuid4()
            run1 = uuid4()
            first = await graph.ainvoke(
                _payload(run1, "退货政策是什么？"),
                config=_runtime_config(buyer_a, conv),
            )
            assert first["final_ready"] is True
            assert first["faq_status"] == "hit_authoritative"
            assert first["generation_skipped"] is True
            assert first["model_calls"] == 0 and first["tool_calls"] == 0
            assert provider.calls == 0
            assert "七天无理由退货" in first["reply_text"]
            assert "return-policy-v1-c000" in first["reply_text"]
            assert "版本 1" in first["reply_text"]
            assert first["handoff"] is False and first["degraded"] is False
            reservations = await _admin_query(
                data["env"], data["db_name"],
                "SELECT count(*) FROM model.reservations",
            )
            assert reservations == [(0,)]

            tenant_a_pattern = f"cm:v1:test:{data['tenant_a']}:public_faq:*"
            tenant_b_pattern = f"cm:v1:test:{data['tenant_b']}:public_faq:*"
            tenant_a_keys = await _scan_keys(raw, tenant_a_pattern)
            assert len(tenant_a_keys) == 1
            key = tenant_a_keys[0]
            assert "退货政策" not in key
            value_text = await raw.get(key)
            assert value_text is not None
            assert "退货政策" not in value_text and "七天无理由退货" not in value_text
            assert set(json.loads(value_text).keys()) == {
                "faq_id", "document_id", "version", "chunk_id",
                "language", "question_digest",
            }
            ttl = await raw.ttl(key)
            assert 0 < ttl <= 600

            # Repeated identical (normalized) question hits Redis and still
            # skips generation and retrieval entirely.
            before_hits = res["cache"].stats.hits
            run2 = uuid4()
            second = await graph.ainvoke(
                _payload(run2, "  退货政策是什么 "),
                config=_runtime_config(buyer_a, uuid4()),
            )
            assert second["faq_status"] == "hit_cache"
            assert second["generation_skipped"] is True
            assert second["model_calls"] == 0 and second["tool_calls"] == 0
            assert provider.calls == 0
            assert res["cache"].stats.hits == before_hits + 1
            assert second["reply_text"] == first["reply_text"]
            assert second["policy_version"] == 1

            # Without a model client (live-mode wiring), approved public FAQ
            # still answers policy questions from the same cached entry.
            faq_only_graph = build_guide_graph(
                None, factory, model_client=None,
                faq_service=faq, long_memory_enabled=False,
            )
            third = await faq_only_graph.ainvoke(
                _payload(uuid4(), "退货政策是什么？"),
                config=_runtime_config(buyer_a, uuid4()),
            )
            assert third["faq_status"] == "hit_cache"
            assert third["generation_skipped"] is True
            assert "七天无理由退货" in third["reply_text"]
            assert third["model_calls"] == 0 and third["tool_calls"] == 0

            # Cross-tenant: tenant B never sees tenant A's FAQ; same question
            # misses, is not answered with shop A's policy, and cannot read
            # shop A's cache key.
            foreign_keys_before = set(await _scan_keys(raw, tenant_b_pattern))
            foreign = await faq.resolve(buyer_b, "退货政策是什么？")
            assert foreign.status == "miss"
            assert foreign.reply_text is None and foreign.citation is None
            assert foreign.generation_skipped is False
            foreign_keys_after = set(await _scan_keys(raw, tenant_b_pattern))
            assert foreign_keys_before == foreign_keys_after == set()
            tenant_b_provider = ScriptedProvider(["__UNAVAILABLE__"])
            ledger_b = ModelLedger(factory)
            gateway_b = ModelGateway(
                ledger_b, model_mode="fixture", allow_paid_llm=False
            )
            client_b = GatewayGuideModelClient(
                ledger_b, gateway_b, tenant_b_provider, None, budget_minor=60
            )
            graph_b = _graph(factory, model_client=client_b, faq_service=faq)
            cross = await graph_b.ainvoke(
                _payload(uuid4(), "退货政策是什么？"),
                config=_runtime_config(buyer_b, uuid4()),
            )
            assert cross["faq_status"] == "miss"
            assert cross["generation_skipped"] is False
            assert "七天无理由退货" not in cross["reply_text"]
            assert tenant_b_provider.calls == 1  # normal tool loop path, not FAQ

            # Private questions bypass shared FAQ entry/cache entirely.
            keys_before_private = set(await _scan_keys(raw, tenant_a_pattern))
            private = await faq.resolve(
                buyer_a, "我的手机号 13800000000 能退货吗？"
            )
            assert private.status == "private_bypass"
            assert private.cache_status == "BYPASS"
            assert private.generation_skipped is False
            keys_after_private = set(await _scan_keys(raw, tenant_a_pattern))
            assert keys_after_private == keys_before_private

    _run(scenario())


def test_f20_real_faq_expiry_withdraw_new_version_and_scope(faq_env):
    data = faq_env
    t0 = datetime(2026, 12, 24, 1, 0, tzinfo=timezone.utc)
    clock_box = {"now": t0}

    async def scenario():
        async with _stack(data, clock=lambda: clock_box["now"]) as res:
            service = res["service"]
            faq = res["faq"]
            raw = res["raw"]
            operator_a = _ctx(data, "tenant_a", "operator_a")
            buyer_a = _ctx(data, "tenant_a", "buyer_a")
            buyer_b = _ctx(data, "tenant_b", "buyer_b")

            # Expiry: cached FAQ answer must stop being served once the policy
            # validity window ends, even though the old Redis key still exists.
            await service.create_document(operator_a, "expiry-policy", "时效政策")
            exp_pub = await service.publish_document(
                operator_a, "expiry-policy",
                content="时效政策：本活动今日有效，过期后不再适用。",
                effective_from=t0 - timedelta(hours=1),
                effective_until=t0 + timedelta(hours=1),
                faqs=[{"question": "时效政策是什么？"}],
            )
            assert exp_pub.faq_count == 1
            first = await faq.resolve(buyer_a, "时效政策是什么？")
            assert first.generation_skipped is True
            assert first.status == "hit_authoritative"
            assert first.ttl_seconds is not None and 0 < first.ttl_seconds <= 600
            cached = await faq.resolve(buyer_a, "时效政策是什么？")
            assert cached.status == "hit_cache" and cached.reply_text == first.reply_text
            old_keys = [
                key async for key in raw.scan_iter(
                    match=f"cm:v1:test:{data['tenant_a']}:public_faq:*"
                )
            ]
            assert old_keys

            clock_box["now"] = t0 + timedelta(hours=2)
            expired = await faq.resolve(buyer_a, "时效政策是什么？")
            assert expired.status == "miss"
            assert expired.reply_text is None and expired.citation is None
            assert expired.generation_skipped is False
            assert await raw.get(old_keys[0]) is not None  # stale key not trusted

            # Scope must match the document's category/region/channel.
            clock_box["now"] = t0
            await service.create_document(operator_a, "laptop-warranty", "笔记本保修")
            await service.publish_document(
                operator_a, "laptop-warranty",
                content="笔记本保修政策：整机保修两年，需凭购买凭证。",
                categories=["laptop"], regions=["cn-east"], channels=["web"],
                effective_from=t0 - timedelta(hours=1),
                effective_until=t0 + timedelta(days=2),
                faqs=[{"question": "笔记本保修多久？", "chunk_index": 0}],
            )
            matched = await faq.resolve(
                buyer_a, "笔记本保修多久？", category="laptop",
                region="cn-east", channel="web",
            )
            assert matched.generation_skipped is True
            assert "整机保修两年" in (matched.reply_text or "")
            for kwargs in (
                {"category": "phone", "region": "cn-east", "channel": "web"},
                {"category": "laptop", "region": "us-west", "channel": "web"},
                {"category": "laptop", "region": "cn-east", "channel": "app"},
                {"category": None, "region": "cn-east", "channel": "web"},
            ):
                miss = await faq.resolve(buyer_a, "笔记本保修多久？", **kwargs)
                assert miss.status == "miss" and miss.reply_text is None

            # Withdraw: cached answer is immediately uncitable; republish v3
            # returns the new answer and a new policy-version cache key.
            await service.create_document(operator_a, "withdraw-policy", "撤回政策")
            await service.publish_document(
                operator_a, "withdraw-policy",
                content="撤回政策旧版本：支持七天无理由退货。",
                effective_from=t0 - timedelta(hours=1),
                effective_until=t0 + timedelta(hours=10),
                faqs=[{"question": "撤回政策是什么？"}],
            )
            v1 = await faq.resolve(buyer_a, "撤回政策是什么？")
            assert v1.policy_version == 1 and "七天" in (v1.reply_text or "")
            assert (await faq.resolve(buyer_a, "撤回政策是什么？")).status == "hit_cache"

            clock_box["now"] = t0 + timedelta(hours=1)
            withdrawn = await service.withdraw_document(operator_a, "withdraw-policy")
            assert withdrawn.version == 2
            gone = await faq.resolve(buyer_a, "撤回政策是什么？")
            assert gone.status == "miss" and gone.reply_text is None
            assert gone.generation_skipped is False
            other_tenant = await faq.resolve(buyer_b, "撤回政策是什么？")
            assert other_tenant.status == "miss" and other_tenant.reply_text is None

            clock_box["now"] = t0 + timedelta(hours=2)
            await service.publish_document(
                operator_a, "withdraw-policy",
                content="撤回政策新版本：支持十五天无理由退货，并新增价保服务。",
                effective_from=t0 + timedelta(hours=2),
                effective_until=t0 + timedelta(hours=10),
                faqs=[{"question": "撤回政策是什么？"}],
            )
            v3 = await faq.resolve(buyer_a, "撤回政策是什么？")
            assert v3.generation_skipped is True
            assert v3.status == "hit_authoritative"
            assert v3.policy_version == 3
            assert v3.citation.chunk_id == "withdraw-policy-v3-c000"
            assert "十五天" in (v3.reply_text or "")
            assert "七天" not in (v3.reply_text or "")
            assert "旧版本" not in (v3.reply_text or "")
            keys_now = [
                key async for key in raw.scan_iter(
                    match=f"cm:v1:test:{data['tenant_a']}:public_faq:*"
                )
            ]
            assert len(keys_now) > len(old_keys)
            v3_again = await faq.resolve(buyer_a, "撤回政策是什么？")
            assert v3_again.status == "hit_cache"
            assert "十五天" in (v3_again.reply_text or "")

    _run(scenario())


def test_f23a_real_disabled_long_term_preferences_dropped_explicit_input_effective(faq_env):
    data = faq_env

    async def scenario():
        async with _stack(data) as res:
            service = res["service"]
            faq = res["faq"]
            factory = res["factory"]
            raw = res["raw"]
            operator_a = _ctx(data, "tenant_a", "operator_a")
            buyer_a = _ctx(data, "tenant_a", "buyer_a")
            catalog = CatalogService(factory)
            await catalog.import_products(
                operator_a,
                [
                    build_product_input(
                        sku_id="SKU-M32", title="编程轻薄本 M32", category="laptop",
                        price_minor=550000, currency="CNY", memory_gb=32,
                        attributes={"model": "X1"}, stock_qty=5, status="active",
                    ),
                    build_product_input(
                        sku_id="SKU-M16", title="编程轻薄本 M16", category="laptop",
                        price_minor=450000, currency="CNY", memory_gb=16,
                        attributes={"model": "X1"}, stock_qty=5, status="active",
                    ),
                    build_product_input(
                        sku_id="SKU-PREF", title="旧偏好推荐机型 PREF", category="laptop",
                        price_minor=900000, currency="CNY", memory_gb=32,
                        attributes={"model": "X9"}, stock_qty=5, status="active",
                    ),
                ],
            )
            await service.create_document(operator_a, "faq-policy", "退货政策")
            await service.publish_document(
                operator_a, "faq-policy",
                content="退货政策：本店支持七天无理由退货。",
                faqs=[{"question": "退货政策是什么？"}],
            )
            _, client, provider = _model_stack(factory)
            graph = _graph(factory, model_client=client, faq_service=faq)
            old_prefs = {
                "brand": "SECRET-PREF-Apple",
                "preferred_sku": "SKU-PREF",
                "category": "mouse",
            }
            legacy_context = {
                "goal_id": str(uuid4()),
                "version": 1,
                "category": "laptop",
                "budget_max_minor": 600000,
                "memory_min_gb": None,
                "usage": [],
                "storage_min_gb": None,
                "pending_fields": [],
                "preferences": old_prefs,
                "long_term_preferences": old_prefs,
            }
            state = await graph.ainvoke(
                _payload(
                    uuid4(), "内存至少 32GB",
                    shopping_context=legacy_context,
                    long_term_preferences=old_prefs,
                    preferences=old_prefs,
                ),
                config=_runtime_config(buyer_a, uuid4()),
            )
            assert state["final_ready"] is True
            # Current explicit input (memory >= 32GB) and the old explicit
            # budget (600000) are effective; SKU-M16 fails memory, SKU-PREF
            # fails budget, so only SKU-M32 is shown.
            assert "SKU-M32" in state["reply_text"]
            assert "SKU-M16" not in state["reply_text"]
            assert "SKU-PREF" not in state["reply_text"]
            assert "SECRET-PREF" not in state["reply_text"]
            assert [item["sku_id"] for item in state["batch_items"]] == ["SKU-M32"]
            context = state["shopping_context"]
            assert context["category"] == "laptop"
            assert context["budget_max_minor"] == 600000
            assert context["memory_min_gb"] == 32
            assert "preferences" not in context and "long_term_preferences" not in context
            assert "long_term_preferences" not in state and "preferences" not in state
            assert "SECRET-PREF" not in json.dumps(state, ensure_ascii=False)
            assert provider.calls == 0  # deterministic search path, no model call

            # Old preference payload replayed on a policy question is dropped
            # and never enters the prompt, FAQ cache key/value or shared answer.
            policy_state = await graph.ainvoke(
                _payload(
                    uuid4(), "退货政策是什么？",
                    shopping_context=legacy_context,
                    long_term_preferences=old_prefs,
                    preferences=old_prefs,
                ),
                config=_runtime_config(buyer_a, uuid4()),
            )
            assert policy_state["faq_status"] in ("hit_authoritative", "hit_cache")
            assert policy_state["generation_skipped"] is True
            assert policy_state["model_calls"] == 0 and policy_state["tool_calls"] == 0
            assert provider.calls == 0
            assert "七天无理由退货" in policy_state["reply_text"]
            assert "SECRET-PREF" not in policy_state["reply_text"]
            assert "SKU-PREF" not in policy_state["reply_text"]
            assert "preferences" not in policy_state["shopping_context"]
            assert "SECRET-PREF" not in json.dumps(policy_state, ensure_ascii=False)
            keys = [
                key async for key in raw.scan_iter(
                    match=f"cm:v1:test:{data['tenant_a']}:public_faq:*"
                )
            ]
            assert keys
            for key in keys:
                assert "SECRET-PREF" not in key and "退货政策" not in key
                value = await raw.get(key)
                assert value is not None and "SECRET-PREF" not in value
            # Same tenant, clean state with the same explicit scope: shares the
            # same public cached answer.
            clean_context = {
                key_name: value
                for key_name, value in legacy_context.items()
                if key_name not in ("preferences", "long_term_preferences")
            }
            clean_state = await graph.ainvoke(
                _payload(uuid4(), "退货政策是什么？", shopping_context=clean_context),
                config=_runtime_config(buyer_a, uuid4()),
            )
            assert clean_state["faq_status"] == "hit_cache"
            assert clean_state["reply_text"] == policy_state["reply_text"]

    _run(scenario())
