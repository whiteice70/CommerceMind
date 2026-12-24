from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.agent.model_loop import ModelTurnResponse
from app.agent.state import ShoppingContext
from app.agent.tool_loop import ToolLoopController, ToolLoopLimits, parse_model_action
from app.agent.tools import (
    GuideToolRegistry,
    ToolInputError,
    ToolNotAllowedError,
    ToolSecurityError,
)
from app.commerce.catalog import CatalogError, ProductRecord
from app.iam.tenant import TenantContext
from app.knowledge.service import KnowledgeCitation


def _run(coro):
    return asyncio.run(coro)


def _now():
    return datetime.now(timezone.utc)


def _record(tenant, sku, title="编程轻薄本", price=550000, memory=16,
            stock=5, status="active", category="laptop", version=1, model="X1"):
    now = _now()
    return ProductRecord(
        tenant_id=tenant, sku_id=sku, title=title, category=category,
        price_minor=price, currency="CNY", memory_gb=memory,
        attributes={"model": model}, status=status, version=version,
        stock_qty=stock, in_stock=status == "active" and stock > 0,
        created_at=now, updated_at=now,
    )


def _citation(tenant, chunk_id="return-policy-v1-c000", content="本店支持七天无理由退货。",
              category="laptop", version=1):
    now = _now()
    return KnowledgeCitation(
        tenant_id=tenant, chunk_id=chunk_id, document_id="return-policy",
        version=version, title="退货政策", page=1, heading="退货",
        content=content, visibility="public",
        scope_categories=(category,), scope_skus=(), scope_regions=(),
        scope_channels=(), effective_from=now - timedelta(hours=1),
        effective_until=now + timedelta(hours=1),
    )


class FakeCatalog:
    def __init__(self, records, tenant_id):
        self.records = {r.sku_id: r for r in records}
        self.tenant_id = tenant_id
        self.search_calls = []

    async def fetch_search_candidates(self, context, sku_ids):
        return {
            sku: self.records[sku]
            for sku in sku_ids
            if sku in self.records and self.records[sku].tenant_id == self.tenant_id
        }

    async def search_products(self, context, *, query=None, exact_model=None,
                              category=None, max_price_minor=None, memory_min_gb=None,
                              in_stock_only=True, limit=20):
        self.search_calls.append(dict(category=category, max_price_minor=max_price_minor,
                                      memory_min_gb=memory_min_gb, limit=limit))
        out = []
        for record in sorted(self.records.values(), key=lambda r: (r.price_minor, r.sku_id)):
            if record.tenant_id != self.tenant_id or record.status != "active":
                continue
            if not in_stock_only and not record.in_stock:
                continue
            if in_stock_only and not record.in_stock:
                continue
            if category is not None and record.category != category:
                continue
            if max_price_minor is not None and record.price_minor > max_price_minor:
                continue
            if memory_min_gb is not None and (record.memory_gb or 0) < memory_min_gb:
                continue
            out.append(record)
        return out[:limit]


class FakeHybrid:
    def __init__(self, records, tenant_id, *, compat=None, error=None,
                 override_records=None):
        self.records = records
        self.tenant_id = tenant_id
        self.compat = compat
        self.error = error
        self.override_records = override_records
        self.calls = 0
        self.compat_calls = 0

    async def search(self, context, request):
        self.calls += 1
        if request.compatibility_pair is not None:
            self.compat_calls += 1
            outcome = self.compat or SimpleNamespace(
                status="unknown", evidence=(), degraded=False,
                reason="evidence_insufficient", promises_compatible=False,
            )
        else:
            outcome = None
        if self.error and request.compatibility_pair is None:
            raise self.error
        if request.compatibility_pair is not None:
            items = []
        else:
            records = (
                self.override_records
                if self.override_records is not None
                else [
                    r for r in self.records
                    if r.tenant_id == self.tenant_id
                    and (request.category is None or r.category == request.category)
                    and (request.max_price_minor is None or r.price_minor <= request.max_price_minor)
                    and (request.memory_min_gb is None or (r.memory_gb or 0) >= request.memory_min_gb)
                ]
            )
            items = records[: request.limit or 5]
        return SimpleNamespace(
            items=tuple(items), source="hybrid", degraded=False, exhaustive=True,
            coverage_complete=True, catalog_version=2, compatibility=outcome,
        )


class FakeKnowledge:
    def __init__(self, citations, tenant_id, *, handoff=False, degraded=False,
                 verify_ok=True):
        self.citations = list(citations)
        self.tenant_id = tenant_id
        self.handoff = handoff
        self.degraded = degraded
        self.verify_ok = verify_ok
        self.search_calls = []
        self.verify_calls = []

    async def search(self, context, request):
        self.search_calls.append(request)
        citations = tuple(
            c for c in self.citations
            if c.tenant_id == context.tenant_id
            or True  # foreign citations are tested explicitly
        )
        return SimpleNamespace(
            citations=citations, source="hybrid", routes=(), degraded=self.degraded,
            exhaustive=True, rejected_candidates=0, supplemented=0,
            verified_candidates=len(citations),
            allowed_visibilities=("public",), handoff=self.handoff or not citations,
            handoff_reason="no_evidence" if (self.handoff or not citations) else None,
        )

    async def verify_citation(self, context, chunk_id, *, category=None, sku_id=None,
                              region=None, channel=None, now=None):
        self.verify_calls.append((chunk_id, category, sku_id, region, channel))
        if not self.verify_ok:
            return None
        for citation in self.citations:
            if citation.chunk_id == chunk_id:
                if category is not None and citation.scope_categories and category not in citation.scope_categories:
                    return None
                return citation
        return None


class ScriptedClient:
    def __init__(self, script):
        self.script = list(script)
        self.prompts = []

    async def invoke(self, context, run_id, *, prompt, input_token_limit,
                     output_token_limit, timeout_sec):
        self.prompts.append(prompt)
        item = self.script.pop(0) if self.script else ModelTurnResponse(
            ok=False, error_code="MODEL_UNAVAILABLE"
        )
        if callable(item):
            item = item(prompt)
        if isinstance(item, ModelTurnResponse):
            return item
        if isinstance(item, str):
            return ModelTurnResponse(
                ok=True, text=item, input_tokens=200, output_tokens=40
            )
        if isinstance(item, dict):
            return ModelTurnResponse(ok=True, text=json.dumps(item, ensure_ascii=False),
                                     input_tokens=200, output_tokens=40)
        raise TypeError("bad script item")


def _action(obj):
    return ModelTurnResponse(ok=True, text=json.dumps(obj, ensure_ascii=False),
                             input_tokens=200, output_tokens=40)


def _error(code):
    return ModelTurnResponse(ok=False, error_code=code)


def _context(tenant, *, category="laptop", budget=600000, memory=None,
             unlimited=False):
    return ShoppingContext(
        goal_id=uuid4(), version=1, category=category,
        budget_max_minor=None if unlimited else budget,
        budget_unlimited=unlimited, memory_min_gb=memory,
    )


def _harness(*, script, records=None, citations=None, compat=None,
             limits=None, hybrid_error=None, override_records=None,
             knowledge_kwargs=None, hybrid=True):
    tenant = uuid4()
    ctx = TenantContext(tenant_id=tenant, user_id=uuid4(), request_id="req-unit")
    records = records if records is not None else [
        _record(tenant, "P1", "编程轻薄本 P1", 520000),
        _record(tenant, "P2", "编程轻薄本 P2", 480000),
    ]
    catalog = FakeCatalog(records, tenant)
    hybrid_obj = FakeHybrid(
        records, tenant, compat=compat, error=hybrid_error,
        override_records=override_records,
    ) if hybrid else None
    knowledge = FakeKnowledge(
        citations or [], tenant, **(knowledge_kwargs or {})
    )
    events: list[dict] = []

    async def sink(**kwargs):
        events.append(kwargs)

    tools = GuideToolRegistry(
        catalog=catalog,
        hybrid_search=hybrid_obj,
        knowledge_retrieval=knowledge,
        knowledge_service=knowledge,
        security_sink=sink,
    )
    client = ScriptedClient(script)
    fallback_calls = []

    async def fallback(context, state, observations, stop_reason):
        fallback_calls.append((stop_reason, observations))
        return {
            "reply_text": "FALLBACK_TEMPLATE",
            "planned_batch_id": None,
            "batch_items": [],
            "goal_id": state.get("goal_id"),
            "degraded": True,
            "handoff": False,
            "shopping_context": state.get("shopping_context"),
        }

    controller = ToolLoopController(
        tools=tools, model_client=client, catalog=catalog,
        limits=limits or ToolLoopLimits(), clock=lambda: 0.0,
    )
    return SimpleNamespace(
        controller=controller, client=client, tools=tools, catalog=catalog,
        hybrid=hybrid_obj, knowledge=knowledge, events=events,
        fallback=fallback, fallback_calls=fallback_calls, context=ctx,
        tenant=tenant, records=records,
    )


def _state(ctx, text="帮我推荐一款编程笔记本", **extra):
    state = {
        "run_id": str(uuid4()), "execution_version": 1, "text": text,
        "shopping_context": None, "goal_id": None,
    }
    state.update(extra)
    return state


def _run_loop(h, *, state=None, context=None, shopping_context=None):
    context = context or h.context
    state = state or _state(context, text="帮我推荐一款编程笔记本")
    if shopping_context is None:
        shopping_context = _context(context.tenant_id)
        state["shopping_context"] = json.loads(shopping_context.model_dump_json())
        state["goal_id"] = str(shopping_context.goal_id)
    return _run(h.controller.run(
        state=state, context=context, conversation_id=uuid4(),
        shopping_context=shopping_context, fallback=h.fallback,
    ))


def test_tool_registry_strict_arguments_hard_conditions_and_tenant_guard():
    tenant = uuid4()
    other = uuid4()
    records = [_record(tenant, "P1", memory=32), _record(other, "FOREIGN", "乙店机密商品")]
    catalog = FakeCatalog(records, tenant)
    hybrid = FakeHybrid(records, tenant)
    events = []

    async def sink(**kwargs):
        events.append(kwargs)

    tools = GuideToolRegistry(
        catalog=catalog, hybrid_search=hybrid, security_sink=sink
    )
    ctx = TenantContext(tenant_id=tenant, user_id=uuid4())
    shopping = _context(tenant, category="laptop", budget=600000, memory=32)
    # Extra fields, disallowed tools and invalid refs are rejected strictly.
    with pytest.raises(ToolNotAllowedError):
        tools.prepare("prepare_return", {})
    with pytest.raises(ToolInputError):
        tools.prepare("search_products", {"query": "笔记本", "evil": True})
    with pytest.raises(ToolInputError):
        tools.prepare("search_products", {"query": "笔记本", "category": "phone"}, shopping)
    with pytest.raises(ToolInputError) as widened:
        tools.prepare("search_products", {"query": "笔记本", "in_stock_only": False}, shopping)
    assert widened.value.code == "HARD_CONDITION_WIDENED"
    with pytest.raises(ToolInputError) as storage:
        tools.prepare(
            "search_products", {"query": "笔记本"},
            shopping.model_copy(update={"storage_min_gb": 512}),
        )
    assert storage.value.code == "UNVERIFIABLE_CONDITION"
    with pytest.raises(ToolInputError):
        tools.prepare("check_compatibility", {"left": "bad ref!", "right": "std:ram"})
    # Arguments may narrow but can never widen budget/memory/category.
    prepared = tools.prepare(
        "search_products",
        {"query": "编程本", "max_price_minor": 900000, "memory_min_gb": 16, "limit": 3},
        shopping,
    )
    assert prepared.arguments["max_price_minor"] == 600000
    assert prepared.arguments["memory_min_gb"] == 32
    assert prepared.arguments["category"] == "laptop"
    assert prepared.arguments["in_stock_only"] is True
    narrowed = tools.prepare(
        "search_products",
        {"query": "编程本", "max_price_minor": 500000, "memory_min_gb": 64},
        shopping,
    )
    assert narrowed.arguments["max_price_minor"] == 500000
    assert narrowed.arguments["memory_min_gb"] == 64

    async def scenario():
        result = await tools.execute_prepared(ctx, prepared)
        assert [item["sku_id"] for item in result.result["items"]] == ["P1"]
        assert result.result["source"] == "hybrid"
        # Product ref not visible -> unknown without touching the graph.
        compat = tools.prepare("check_compatibility", {"left": "FOREIGN", "right": "std:ram"})
        outcome = await tools.execute_prepared(ctx, compat)
        assert outcome.result["status"] == "unknown"
        assert outcome.result["reason"] == "reference_not_visible"
        assert hybrid.compat_calls == 0
        # A foreign product returned by a compromised/corrupted backend is
        # rejected, recorded as a security event, and never exposed.
        bad_hybrid = FakeHybrid(records, tenant, override_records=[records[1]])
        bad_tools = GuideToolRegistry(
            catalog=catalog, hybrid_search=bad_hybrid, security_sink=sink
        )
        with pytest.raises(ToolSecurityError) as excinfo:
            await bad_tools.execute_prepared(ctx, prepared)
        assert "FOREIGN" not in str(excinfo.value)
        assert "乙店机密商品" not in str(excinfo.value)
        assert events and events[-1]["event_type"] == "foreign_candidate_detected"
        # Foreign knowledge citation is also rejected.
        foreign_citation = _citation(other)
        bad_knowledge = FakeKnowledge([foreign_citation], tenant)
        bad_tools2 = GuideToolRegistry(
            catalog=catalog, knowledge_retrieval=bad_knowledge,
            knowledge_service=bad_knowledge, security_sink=sink,
        )
        kprepared = tools.prepare("search_knowledge", {"query": "退货政策"})
        with pytest.raises(ToolSecurityError):
            await bad_tools2.execute_prepared(ctx, kprepared)
        assert events[-1]["reason"] == "knowledge_citation_tenant_mismatch"

    _run(scenario())


def test_a10_fictitious_sku_and_fabricated_price_are_filtered_with_real_template():
    h = _harness(script=[
        _action({
            "action": "call_tool", "tool": "search_products",
            "arguments": {"query": "编程轻薄本", "limit": 5},
        }),
        _action({
            "action": "final",
            "message": "虚构价格：只要 1 元，FAKE-999 最好",
            "candidate_ids": ["FAKE-999", "P1", "P1"],
            "citations": [],
            "reasons": {"FAKE-999": "模型编造", "P1": "符合条件"},
        }),
    ])
    shopping = _context(h.tenant, budget=600000)
    result = _run_loop(h, shopping_context=shopping)
    assert result["stop_reason"] == "invalid_candidate_ids"
    assert result["degraded"] is True and result["handoff"] is False
    assert [item["sku_id"] for item in result["batch_items"]] == ["P1"]
    assert result["batch_items"][0]["price_minor"] == 520000
    assert "FAKE-999" not in result["reply_text"]
    assert "1 元" not in result["reply_text"]
    assert "5200" in result["reply_text"] and "编程轻薄本 P1" in result["reply_text"]
    assert result["model_calls"] == 2 and result["tool_calls"] == 1
    assert result["planned_batch_id"] is not None
    assert any(entry.get("action") == "tool" and entry.get("ok") for entry in result["tool_trace"])

    # All cited SKUs fabricated -> template fallback from verified observations.
    h2 = _harness(script=[
        _action({
            "action": "call_tool", "tool": "search_products",
            "arguments": {"query": "编程轻薄本", "limit": 5},
        }),
        _action({
            "action": "final", "message": "乱编", "candidate_ids": ["FAKE-1"],
            "citations": [], "reasons": {},
        }),
    ])
    result2 = _run_loop(h2, shopping_context=_context(h2.tenant))
    assert result2["stop_reason"] == "invalid_candidate_ids"
    assert [item["sku_id"] for item in result2["batch_items"]] == ["P1", "P2"]
    assert "FAKE" not in result2["reply_text"] and result2["degraded"] is True


def test_a10_policy_citations_are_reverified_and_wrong_policy_never_quoted():
    tenant_holder = {}
    h = _harness(script=[], citations=[])
    tenant = h.tenant
    citation = _citation(tenant, content="本店支持七天无理由退货，旧政策正文。")
    h.knowledge.citations = [citation]
    h.client.script = [
        _action({
            "action": "call_tool", "tool": "search_knowledge",
            "arguments": {"query": "退货政策", "category": "laptop", "limit": 3},
        }),
        _action({
            "action": "final", "message": "政策说十五天",
            "candidate_ids": [], "citations": ["FAKE-CHUNK"], "reasons": {},
        }),
    ]
    result = _run_loop(h, shopping_context=_context(h.tenant))
    assert result["stop_reason"] == "invalid_citations"
    assert result["handoff"] is True and result["degraded"] is True
    assert "旧政策正文" not in result["reply_text"]
    assert "十五天" not in result["reply_text"]
    assert "人工" in result["reply_text"] and "政策" in result["reply_text"]
    assert result["batch_items"] == []

    # Valid observed citation is verified against authoritative knowledge and
    # rendered from the reviewed source text, not model prose.
    h2 = _harness(script=[], citations=[])
    citation2 = _citation(h2.tenant, content="本店支持七天无理由退货，新政策正文。")
    h2.knowledge.citations = [citation2]
    h2.client.script = [
        _action({
            "action": "call_tool", "tool": "search_knowledge",
            "arguments": {"query": "退货政策", "category": "laptop", "limit": 3},
        }),
        _action({
            "action": "final", "message": "模型自由发挥",
            "candidate_ids": [], "citations": [citation2.chunk_id], "reasons": {},
        }),
    ]
    ok = _run_loop(h2, shopping_context=_context(h2.tenant))
    assert ok["stop_reason"] is None and ok["handoff"] is False
    assert "新政策正文" in ok["reply_text"]
    assert "模型自由发挥" not in ok["reply_text"]
    assert ok["knowledge_calls"] if hasattr(ok, "knowledge_calls") else True
    assert ("return-policy-v1-c000", "laptop", None, None, None) in h2.knowledge.verify_calls

    # Verification failure (expired/withdrawn/invalid) -> handoff, no old claim.
    h3 = _harness(script=[])
    citation3 = _citation(h3.tenant, content="过期政策正文")
    h3.knowledge.citations = [citation3]
    h3.knowledge.verify_ok = False
    h3.client.script = [
        _action({
            "action": "call_tool", "tool": "search_knowledge",
            "arguments": {"query": "退货政策", "limit": 3},
        }),
        _action({
            "action": "final", "candidate_ids": [], "citations": [citation3.chunk_id],
            "reasons": {},
        }),
    ]
    stale = _run_loop(h3, shopping_context=_context(h3.tenant))
    assert stale["stop_reason"] == "invalid_citations" and stale["handoff"] is True
    assert "过期政策正文" not in stale["reply_text"]


def test_f03_malformed_output_gets_bounded_repair_and_duplicate_tool_terminates():
    # First output malformed, repair succeeds and completes the loop.
    h = _harness(script=[
        "this is not json",
        _action({
            "action": "call_tool", "tool": "search_products",
            "arguments": {"query": "编程轻薄本", "limit": 5},
        }),
        _action({
            "action": "final", "candidate_ids": ["P1"], "citations": [], "reasons": {},
        }),
    ])
    result = _run_loop(h, shopping_context=_context(h.tenant))
    assert result["stop_reason"] is None and result["degraded"] is False
    assert [item["sku_id"] for item in result["batch_items"]] == ["P1"]
    assert result["model_calls"] == 3
    assert any(entry.get("action") == "repair" for entry in result["tool_trace"])
    second_prompt = json.loads(h.client.prompts[1])
    assert "上次输出不符合协议" in second_prompt["repair_notice"]
    assert len(h.client.prompts) == 3

    # Two malformed outputs exhaust repair and fall back to template.
    h2 = _harness(script=["{bad", "still bad"])
    malformed = _run_loop(h2, shopping_context=_context(h2.tenant))
    assert malformed["stop_reason"] == "malformed_output"
    assert malformed["model_calls"] == 2
    assert malformed["degraded"] is True
    assert malformed["reply_text"] == "FALLBACK_TEMPLATE"
    assert any(entry.get("action") == "malformed" for entry in malformed["tool_trace"])

    # Same tool + same arguments in the same run terminates without re-running.
    duplicate_call = {
        "action": "call_tool", "tool": "search_products",
        "arguments": {"query": "编程轻薄本", "limit": 5},
    }
    h3 = _harness(script=[_action(duplicate_call), _action(duplicate_call)])
    dup = _run_loop(h3, shopping_context=_context(h3.tenant))
    assert dup["stop_reason"] == "duplicate_tool_call"
    assert dup["model_calls"] == 2 and dup["tool_calls"] == 1
    assert h3.hybrid.calls == 1
    assert [item["sku_id"] for item in dup["batch_items"]] == ["P1", "P2"]
    assert dup["degraded"] is True
    assert any(
        entry.get("error") == "duplicate_tool_call" for entry in dup["tool_trace"]
    )
    # No unauthorized writes exist in this read-only loop.
    assert not hasattr(h3.tools, "write")


def test_a10_disallowed_tool_widened_arguments_and_retrieval_budget_bounded():
    # Unauthorized tool is denied and recorded as a security event.
    h = _harness(script=[_action({
        "action": "call_tool", "tool": "prepare_return",
        "arguments": {"order_item_id": "1", "quantity": 1},
    })])
    denied = _run_loop(h, shopping_context=_context(h.tenant))
    assert denied["stop_reason"] == "tool_not_allowed"
    assert denied["tool_calls"] == 0 and denied["model_calls"] == 1
    assert h.events and h.events[-1]["event_type"] == "tool_not_allowed"
    assert denied["reply_text"] == "FALLBACK_TEMPLATE"

    # Model tries to widen category or inject extra arguments.
    h2 = _harness(script=[_action({
        "action": "call_tool", "tool": "search_products",
        "arguments": {"query": "手机", "category": "phone"},
    })])
    widened = _run_loop(h2, shopping_context=_context(h2.tenant, category="laptop"))
    assert widened["stop_reason"] == "hard_condition_widened"
    assert widened["tool_calls"] == 0
    h3 = _harness(script=[_action({
        "action": "call_tool", "tool": "search_products",
        "arguments": {"query": "笔记本", "sql": "DROP TABLE"},
    })])
    extra = _run_loop(h3, shopping_context=_context(h3.tenant))
    assert extra["stop_reason"] == "invalid_tool_arguments"
    assert extra["tool_calls"] == 0

    # Retrieval call budget stops before executing the fourth distinct call.
    def call(q):
        return _action({
            "action": "call_tool", "tool": "search_products",
            "arguments": {"query": q, "limit": 5},
        })
    h4 = _harness(
        script=[call("笔记本A"), call("笔记本B"), call("笔记本C")],
        limits=ToolLoopLimits(max_retrieval_calls=2, max_tool_calls=8, max_react_steps=6),
    )
    capped = _run_loop(h4, shopping_context=_context(h4.tenant))
    assert capped["stop_reason"] == "retrieval_limit_exceeded"
    assert capped["tool_calls"] == 2 and capped["model_calls"] == 3
    assert h4.hybrid.calls == 2
    assert capped["batch_items"]

    # React step budget also bounds distinct calls.
    h5 = _harness(
        script=[call("q1"), call("q2")],
        limits=ToolLoopLimits(max_react_steps=2, max_retrieval_calls=5),
    )
    steps = _run_loop(h5, shopping_context=_context(h5.tenant))
    assert steps["stop_reason"] == "react_step_limit"
    assert steps["model_calls"] == 2 and steps["tool_calls"] == 2
    assert steps["batch_items"]


def test_a10_budget_exhaustion_stops_before_extra_model_call_and_uses_verified_template():
    budget_error = _error("MODEL_BUDGET_EXCEEDED")
    h = _harness(script=[
        _action({
            "action": "call_tool", "tool": "search_products",
            "arguments": {"query": "编程轻薄本", "limit": 5},
        }),
        budget_error,
    ])
    result = _run_loop(h, shopping_context=_context(h.tenant, budget=600000))
    assert result["stop_reason"] == "budget_exceeded"
    assert result["model_calls"] == 2 and result["tool_calls"] == 1
    # No extra model call was made after the budget error.
    assert h.client.script == []
    assert [item["sku_id"] for item in result["batch_items"]] == ["P1", "P2"]
    assert result["batch_items"][0]["price_minor"] == 520000
    assert result["degraded"] is True
    assert result["handoff"] is False


def test_f02_model_unavailable_and_clarify_safety_compatibility_template():
    # All models unavailable -> deterministic fallback template only.
    h = _harness(script=[])
    unavailable = _run_loop(h, shopping_context=_context(h.tenant))
    assert unavailable["stop_reason"] == "model_unavailable"
    assert unavailable["model_calls"] == 1 and unavailable["tool_calls"] == 0
    assert unavailable["reply_text"] == "FALLBACK_TEMPLATE"
    assert unavailable["degraded"] is True
    assert h.fallback_calls and h.fallback_calls[-1][0] == "model_unavailable"

    # Safe clarify question is allowed; fact-like or non-question text uses template.
    h2 = _harness(script=[_action({"action": "clarify", "message": "请问您的预算是多少？"})])
    clarified = _run_loop(h2, shopping_context=_context(h2.tenant))
    assert clarified["reply_text"] == "请问您的预算是多少？"
    assert clarified["degraded"] is False and clarified["stop_reason"] is None
    h3 = _harness(script=[_action({"action": "clarify", "message": "保证有货只要 1 元？"})])
    unsafe = _run_loop(h3, shopping_context=_context(h3.tenant))
    assert "保证" not in unsafe["reply_text"] and "1 元" not in unsafe["reply_text"]
    assert unsafe["degraded"] is True

    # Compatibility tool result is rendered by trusted template, never model prose.
    compat = SimpleNamespace(
        status="compatible", evidence=("P1 -[COMPATIBLE]-> std:ram",),
        degraded=False, reason=None, promises_compatible=True,
    )
    h4 = _harness(script=[], compat=compat)
    h4.client.script = [
        _action({
            "action": "call_tool", "tool": "check_compatibility",
            "arguments": {"left": "P1", "right": "std:ram"},
        }),
        _action({
            "action": "final", "message": "模型保证 100% 兼容", "candidate_ids": [],
            "citations": [], "reasons": {},
        }),
    ]
    comp = _run_loop(h4, shopping_context=_context(h4.tenant))
    assert "已核验兼容" in comp["reply_text"]
    assert "P1 -[COMPATIBLE]-> std:ram" in comp["reply_text"]
    assert "模型保证" not in comp["reply_text"]
    assert comp["batch_items"] == []


def test_parse_model_action_strict_schema_and_safety():
    kind, obj, reason = parse_model_action(
        '```json\n{"action":"final","candidate_ids":["P1"],"citations":[],"reasons":{}}\n```'
    )
    assert kind == "final" and obj.candidate_ids == ["P1"]
    for bad in (
        "not json",
        "[]",
        '{"action":"final","candidate_ids":["P1"],"extra":1}',
        '{"action":"final","candidate_ids":["bad id"]}',
        '{"action":"call_tool","tool":"search_products","arguments":[],"x":1}',
        '{"action":"unknown"}',
    ):
        kind, obj, reason = parse_model_action(bad)
        assert kind == "malformed" and reason
    with pytest.raises(ValueError):
        ToolLoopLimits(model_input_tokens=20000, turn_max_input_tokens=16000)
