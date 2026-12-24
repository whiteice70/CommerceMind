from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.agent.preferences import strip_long_term_preferences
from app.agent.state import context_from_state
from app.agent.tool_loop import ToolLoopController, ToolLoopLimits
from app.agent.tools import GuideToolRegistry
from app.commerce.catalog import ProductRecord
from app.iam.tenant import TenantContext
from app.infrastructure.cache import AsyncRedisCache
from app.knowledge.faq import (
    FAQ_DEFAULT_TTL_SECONDS,
    PublicFAQService,
    build_public_faq_cache_key,
    payload_matches,
    render_public_faq_reply,
)
from app.knowledge.faq_rules import (
    FAQValidationError,
    is_private_faq_query,
    normalize_faq_language,
    normalize_faq_question,
    parse_publish_faqs,
)
from app.knowledge.service import KnowledgeCitation, PublicFAQMatch


def _run(coro):
    return asyncio.run(coro)


class InMemoryRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, key: str):
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None):
        self.data[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def ping(self):
        return True

    async def aclose(self):
        return None


def _ctx(tenant=None, user=None):
    return TenantContext(tenant_id=tenant or uuid4(), user_id=user or uuid4(), request_id="u-faq")


def _citation(
    tenant,
    *,
    chunk_id="return-policy-v1-c000",
    document_id="return-policy",
    version=1,
    content="本店支持七天无理由退货。",
    effective_until=None,
    effective_from=None,
):
    now = datetime.now(timezone.utc)
    return KnowledgeCitation(
        tenant_id=tenant,
        chunk_id=chunk_id,
        document_id=document_id,
        version=version,
        title="退货政策",
        page=1,
        heading="退货",
        content=content,
        visibility="public",
        scope_categories=(),
        scope_skus=(),
        scope_regions=(),
        scope_channels=(),
        effective_from=effective_from or now - timedelta(hours=1),
        effective_until=effective_until,
    )


class FakeFAQKnowledge:
    def __init__(self, tenant, match=None, valid=None):
        self.tenant = tenant
        self.match = match
        self.valid = valid
        self.authorize_calls = 0
        self.lookup_calls: list[dict] = []
        self.fetch_calls = 0
        self.fetch_missing = False
        self.deny = False

    async def authorize_search(self, context):
        self.authorize_calls += 1
        if self.deny:
            from app.knowledge.service import KnowledgeAccessDeniedError

            raise KnowledgeAccessDeniedError("membership revoked")
        return "consumer"

    async def lookup_public_faq(
        self,
        context,
        question,
        *,
        language="zh-cn",
        category=None,
        sku_id=None,
        region=None,
        channel=None,
        now=None,
    ):
        self.lookup_calls.append(
            {
                "question": question,
                "language": language,
                "category": category,
                "sku_id": sku_id,
                "region": region,
                "channel": channel,
            }
        )
        if callable(self.match):
            return self.match(question, category, region, channel, language)
        return self.match

    async def fetch_valid_chunks(
        self,
        context,
        chunk_ids,
        *,
        allowed_visibilities,
        category=None,
        sku_id=None,
        region=None,
        channel=None,
        now=None,
    ):
        self.fetch_calls += 1
        assert tuple(allowed_visibilities) == ("public",)
        citation = self.valid
        if citation is None and isinstance(self.match, PublicFAQMatch):
            citation = self.match.citation
        if self.fetch_missing or citation is None:
            return {}, len(chunk_ids)
        return {citation.chunk_id: citation}, 0


def _service(tenant, *, clock=None, ttl=FAQ_DEFAULT_TTL_SECONDS):
    match = PublicFAQMatch(
        faq_id="return-policy-v1-f000",
        question="退货政策是什么？",
        language="zh-cn",
        citation=_citation(tenant),
    )
    knowledge = FakeFAQKnowledge(tenant, match)
    redis = InMemoryRedis()
    cache = AsyncRedisCache(client=redis)
    service = PublicFAQService(
        knowledge=knowledge,
        cache=cache,
        env="test",
        ttl_seconds=ttl,
        clock=clock or (lambda: datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)),
    )
    return service, knowledge, redis, match


def test_public_faq_rules_normalize_private_and_publish_validation():
    assert normalize_faq_question("  退货政策是什么？？ ") == "退货政策是什么"
    assert normalize_faq_question("How  To Return?") == "how to return"
    assert normalize_faq_question("退货政策是什么。") == "退货政策是什么"
    assert normalize_faq_language("ZH-cn") == "zh-cn"
    for bad in ("", "   ", "？？", None, "x" * 201):
        with pytest.raises(FAQValidationError):
            normalize_faq_question(bad)
    with pytest.raises(FAQValidationError):
        normalize_faq_language("chinese")
    for private in (
        "我的手机号 13800000000 能退货吗",
        "订单号 A123456 的退货政策",
        "查询我的订单余额",
        "支付密码怎么改",
        "能查一下我的账号地址吗",
    ):
        assert is_private_faq_query(private) is True
    for public in ("退货政策是什么？", "换货需要订单号吗？", "保修期多久？"):
        assert is_private_faq_query(public) is False

    parsed = parse_publish_faqs(
        [
            {"question": " 退货政策是什么？ "},
            {"question": "How to return?", "chunk_index": 1, "language": "en-US"},
        ],
        chunk_count=2,
    )
    assert [item.normalized_question for item in parsed] == [
        "退货政策是什么",
        "how to return",
    ]
    assert parsed[0].language == "zh-cn" and parsed[0].chunk_index == 0
    assert parsed[1].language == "en-us" and parsed[1].chunk_index == 1
    with pytest.raises(FAQValidationError):
        parse_publish_faqs({"question": "退货政策是什么"}, chunk_count=1)
    with pytest.raises(FAQValidationError):
        parse_publish_faqs(
            [{"question": "退货政策是什么"}] * 21, chunk_count=1
        )
    with pytest.raises(FAQValidationError):
        parse_publish_faqs(
            [{"question": "我的手机号 13800000000 怎么退货"}], chunk_count=1
        )
    with pytest.raises(FAQValidationError):
        parse_publish_faqs(
            [{"question": "退货政策是什么", "answer": "绕过审核"}], chunk_count=1
        )
    with pytest.raises(FAQValidationError):
        parse_publish_faqs(
            [{"question": "退货政策是什么", "chunk_index": 2}], chunk_count=1
        )
    with pytest.raises(FAQValidationError):
        parse_publish_faqs(
            [{"question": "退货政策是什么", "chunk_index": True}], chunk_count=1
        )
    with pytest.raises(FAQValidationError):
        parse_publish_faqs(
            [
                {"question": "退货政策是什么？"},
                {"question": " 退货政策是什么。 "},
            ],
            chunk_count=1,
        )


def test_public_faq_cache_hit_ttl_scope_private_bypass_and_key_has_no_raw_text():
    tenant = uuid4()
    user = uuid4()
    t0 = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
    clock_box = {"now": t0}
    service, knowledge, redis, match = _service(tenant, clock=lambda: clock_box["now"])
    context = _ctx(tenant, user)

    async def scenario():
        first = await service.resolve(
            context, "退货政策是什么？", category="laptop", channel="web"
        )
        assert first.generation_skipped is True
        assert first.status == "hit_authoritative"
        assert first.cache_status == "MISS"
        assert first.policy_version == 1
        assert first.citation.chunk_id == "return-policy-v1-c000"
        assert "七天无理由退货" in (first.reply_text or "")
        assert "return-policy-v1-c000" in (first.reply_text or "")
        assert first.reply_text == render_public_faq_reply(match.citation)
        assert knowledge.authorize_calls == 1 and knowledge.fetch_calls == 1
        assert len(redis.data) == 1
        key = next(iter(redis.data))
        assert "public_faq" in key and str(tenant) in key
        assert "退货政策" not in key and "退货政策" not in redis.data[key]
        assert redis.ttls[key] == 600

        clock_box["now"] = t0 + timedelta(seconds=30)
        second = await service.resolve(
            context, "  退货政策是什么 " , category="laptop", channel="web"
        )
        assert second.generation_skipped is True
        assert second.status == "hit_cache" and second.cache_status == "HIT"
        assert second.reply_text == first.reply_text
        assert knowledge.authorize_calls == 2 and knowledge.fetch_calls == 2
        assert len(redis.data) == 1

        # Scope/region/channel/language are separate cache keys and require
        # authoritative scope matching (fake lookup counts every call).
        other_language = await service.resolve(
            context, "退货政策是什么？", category="laptop", channel="web", language="en-US"
        )
        assert other_language.status == "hit_authoritative"
        assert len(redis.data) == 2
        other_channel = await service.resolve(
            context, "退货政策是什么？", category="laptop", channel="app"
        )
        assert other_channel.status == "hit_authoritative"
        assert len(redis.data) == 3
        # A different tenant with no approved FAQ gets a miss and never reads
        # the first tenant's cached answer.
        other_ctx = _ctx(uuid4(), uuid4())
        other_knowledge = FakeFAQKnowledge(other_ctx.tenant_id, None)
        other_service = PublicFAQService(
            knowledge=other_knowledge,
            cache=AsyncRedisCache(client=redis),
            env="test",
            clock=lambda: clock_box["now"],
        )
        keys_before_foreign = set(redis.data)
        foreign = await other_service.resolve(other_ctx, "退货政策是什么？")
        assert foreign.status == "miss" and foreign.generation_skipped is False
        assert foreign.reply_text is None and foreign.citation is None
        assert set(redis.data) == keys_before_foreign
        assert other_knowledge.authorize_calls == 1

        # Private/personal questions bypass cache and never reach FAQ lookup.
        before_keys = set(redis.data)
        lookup_before = len(knowledge.lookup_calls)
        private = await service.resolve(context, "我的手机号 13800000000 能退货吗")
        assert private.status == "private_bypass"
        assert private.generation_skipped is False
        assert private.cache_status == "BYPASS"
        assert set(redis.data) == before_keys
        assert len(knowledge.lookup_calls) == lookup_before

        # TTL never exceeds the policy's remaining validity window.
        soon = clock_box["now"] + timedelta(seconds=45)
        short_match = PublicFAQMatch(
            faq_id="return-policy-v1-f000",
            question="退货政策是什么？",
            language="zh-cn",
            citation=_citation(tenant, effective_until=soon),
        )
        knowledge.match = short_match
        knowledge.valid = short_match.citation
        capped = await service.resolve(
            context, "退货政策是什么？", category="laptop", channel="web2"
        )
        assert capped.generation_skipped is True
        assert capped.ttl_seconds is not None and 1 <= capped.ttl_seconds <= 45
        new_key = next(k for k in redis.data if k not in before_keys and k != key)
        assert redis.ttls[new_key] == capped.ttl_seconds

    _run(scenario())


def test_public_faq_stale_cache_races_withdrawal_and_new_version_never_reuse_old_answer():
    tenant = uuid4()
    t0 = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
    clock_box = {"now": t0}

    async def scenario():
        service, knowledge, redis, match = _service(tenant, clock=lambda: clock_box["now"])
        context = _ctx(tenant)
        first = await service.resolve(context, "退货政策是什么？")
        assert first.status == "hit_authoritative" and first.policy_version == 1
        old_key = next(iter(redis.data))

        # Race: authoritative FAQ row matched, but chunk recheck says invalid.
        knowledge.fetch_missing = True
        invalidated = await service.resolve(context, "退货政策是什么？")
        assert invalidated.status == "miss"
        assert invalidated.reply_text is None and invalidated.citation is None
        assert invalidated.generation_skipped is False
        knowledge.fetch_missing = False

        # Withdrawn or expired: authoritative lookup returns nothing; stale
        # cache entry must not be served.
        knowledge.match = None
        knowledge.valid = None
        gone = await service.resolve(context, "退货政策是什么？")
        assert gone.status == "miss" and gone.reply_text is None
        assert old_key in redis.data  # stale entry may linger until TTL, never used

        # New version v3: separate key, fresh content and policy version.
        new_citation = _citation(
            tenant,
            chunk_id="return-policy-v3-c000",
            version=3,
            content="本店支持十五天无理由退货，并新增价保服务。",
        )
        knowledge.match = PublicFAQMatch(
            faq_id="return-policy-v3-f000",
            question="退货政策是什么？",
            language="zh-cn",
            citation=new_citation,
        )
        knowledge.valid = new_citation
        fresh = await service.resolve(context, "退货政策是什么？")
        assert fresh.generation_skipped is True
        assert fresh.status == "hit_authoritative"
        assert fresh.policy_version == 3
        assert fresh.citation.chunk_id == "return-policy-v3-c000"
        assert "十五天" in (fresh.reply_text or "")
        assert "七天" not in (fresh.reply_text or "")
        assert len(redis.data) == 2

        # Revoked membership fails before any cache read.
        knowledge.deny = True
        from app.knowledge.service import KnowledgeAccessDeniedError

        with pytest.raises(KnowledgeAccessDeniedError):
            await service.resolve(context, "退货政策是什么？")

    _run(scenario())


def test_public_faq_payload_validation_and_key_builder():
    key_a = build_public_faq_cache_key(
        env="test", tenant_id="t1", normalized_question="退货政策", language="zh-cn",
        category=None, region=None, channel=None, sku_id=None,
        document_id="return-policy", policy_version=1,
    )
    key_b = build_public_faq_cache_key(
        env="test", tenant_id="t1", normalized_question="退货政策", language="zh-cn",
        category=None, region=None, channel=None, sku_id=None,
        document_id="return-policy", policy_version=2,
    )
    assert key_a != key_b and "return-policy" not in key_a
    expected = {
        "faq_id": "f-v1-f000",
        "document_id": "return-policy",
        "version": 1,
        "chunk_id": "return-policy-v1-c000",
        "language": "zh-cn",
        "question_digest": hashlib.sha256("退货政策".encode("utf-8")).hexdigest(),
    }
    assert payload_matches(expected, expected) is True
    assert payload_matches({**expected, "version": True}, expected) is False
    assert payload_matches({**expected, "faq_id": "other"}, expected) is False
    assert payload_matches({**expected, "extra": 1}, expected) is False
    assert payload_matches("not-a-mapping", expected) is False


class _FakeCatalog:
    def __init__(self, tenant):
        self.tenant = tenant

    async def fetch_search_candidates(self, context, sku_ids):
        return {}

    async def search_products(self, context, **kwargs):
        return []


class _CapturingModel:
    def __init__(self, text=None):
        self.calls = 0
        self.prompts: list[str] = []
        self.text = text or json.dumps(
            {"action": "final", "message": "ok", "candidate_ids": [], "citations": [], "reasons": {}},
            ensure_ascii=False,
        )

    async def invoke(self, context, run_id, *, prompt, input_token_limit, output_token_limit, timeout_sec):
        self.calls += 1
        self.prompts.append(prompt)
        return SimpleNamespace(
            ok=True, text=self.text, input_tokens=50, output_tokens=10, error_code=None
        )


def _fallback(context, state, observations, stop_reason):
    async def inner():
        return {
            "reply_text": "fallback",
            "planned_batch_id": None,
            "batch_items": [],
            "goal_id": None,
            "degraded": True,
            "handoff": False,
            "shopping_context": None,
        }

    return inner()


def test_f23a_unit_disabled_long_term_preferences_dropped_explicit_input_kept():
    prefs = {"brand": "SECRET-PREF-Apple", "preferred_sku": "SECRET-SKU-9"}
    legacy_context = {
        "goal_id": str(uuid4()),
        "version": 1,
        "category": "laptop",
        "budget_max_minor": 500000,
        "memory_min_gb": None,
        "preferences": prefs,
        "long_term_preferences": prefs,
    }
    cleaned_context, dropped_context = strip_long_term_preferences(legacy_context)
    assert dropped_context == (
        "preferences",
        "long_term_preferences",
    )
    assert cleaned_context["category"] == "laptop"
    assert cleaned_context["budget_max_minor"] == 500000
    assert "preferences" not in cleaned_context and "SECRET" not in json.dumps(cleaned_context)
    assert legacy_context["preferences"] == prefs  # original mapping untouched

    parsed = context_from_state(legacy_context)
    assert parsed is not None
    assert parsed.category == "laptop" and parsed.budget_max_minor == 500000
    assert not hasattr(parsed, "preferences")

    state = {
        "run_id": str(uuid4()),
        "execution_version": 1,
        "text": "推荐一款编程轻薄本",
        "intent": "shopping",
        "client_message_id": "m1",
        "long_term_preferences": prefs,
        "preferences": prefs,
        "shopping_context": legacy_context,
    }
    model = _CapturingModel()
    tools = GuideToolRegistry(catalog=_FakeCatalog(uuid4()))
    controller = ToolLoopController(
        tools=tools,
        model_client=model,
        catalog=_FakeCatalog(uuid4()),
        limits=ToolLoopLimits(),
        long_memory_enabled=False,
    )

    async def scenario():
        result = await controller.run(
            state=state,
            context=_ctx(uuid4(), uuid4()),
            conversation_id=uuid4(),
            shopping_context=parsed,
            fallback=_fallback,
        )
        assert model.calls == 1
        prompt = model.prompts[0]
        assert "SECRET-PREF-Apple" not in prompt
        assert "SECRET-SKU-9" not in prompt
        assert "laptop" in prompt and "500000" in prompt
        assert any(
            entry.get("action") == "preference_guard" and entry.get("dropped") == 4
            for entry in result["tool_trace"]
        )
        # Explicit current conditions remain in the serialized shopping context.
        assert '"category":"laptop"' in prompt
        assert '"budget_max_minor":500000' in prompt
        return result

    _run(scenario())


def test_public_faq_in_tool_loop_skips_model_and_private_bypass_proceeds():
    tenant = uuid4()
    citation = _citation(tenant, content="本店支持七天无理由退货。")

    class _FAQ:
        def __init__(self, resolution):
            self.resolution = resolution
            self.calls = []

        async def resolve(self, context, question, **kwargs):
            self.calls.append((question, kwargs))
            return self.resolution

    from app.knowledge.faq import FAQResolution

    hit = FAQResolution(
        status="hit_cache",
        reply_text=render_public_faq_reply(citation),
        citation=citation,
        faq_id="return-policy-v1-f000",
        policy_version=1,
        cache_status="HIT",
        ttl_seconds=600,
        generation_skipped=True,
    )
    faq = _FAQ(hit)
    model = _CapturingModel()
    catalog = _FakeCatalog(tenant)
    controller = ToolLoopController(
        tools=GuideToolRegistry(catalog=catalog),
        model_client=model,
        catalog=catalog,
        limits=ToolLoopLimits(),
        faq_service=faq,
    )
    state = {
        "run_id": str(uuid4()),
        "execution_version": 1,
        "text": "退货政策是什么？",
        "intent": "policy",
        "client_message_id": "m1",
    }

    async def scenario():
        result = await controller.run(
            state=state,
            context=_ctx(tenant),
            conversation_id=uuid4(),
            shopping_context=None,
            fallback=_fallback,
        )
        assert result["generation_skipped"] is True
        assert result["faq_status"] == "hit_cache"
        assert result["model_calls"] == 0 and result["tool_calls"] == 0
        assert model.calls == 0
        assert "七天无理由退货" in result["reply_text"]
        assert any(entry.get("action") == "faq" and entry.get("ok") for entry in result["tool_trace"])
        assert faq.calls and faq.calls[0][1]["language"] == "zh-cn"

        private = FAQResolution(status="private_bypass", cache_status="BYPASS")
        faq.resolution = private
        result2 = await controller.run(
            state={**state, "text": "我的手机号 13800000000 怎么退货？"},
            context=_ctx(tenant),
            conversation_id=uuid4(),
            shopping_context=None,
            fallback=_fallback,
        )
        assert model.calls == 1
        assert result2["generation_skipped"] is False
        assert result2["faq_status"] == "private_bypass"
        assert any(
            entry.get("action") == "faq" and entry.get("error") == "private_bypass"
            for entry in result2["tool_trace"]
        )
        return result2

    _run(scenario())
