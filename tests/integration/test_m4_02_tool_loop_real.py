from __future__ import annotations

import json
import secrets
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.test_m2_02_outbox_kafka import (
    _ctx,
    _drop_database,
    _prepare_outbox_database,
    _run,
)
from tests.integration.test_m2_04_product_static_cache import _admin_query
from app.agent import (
    GatewayGuideModelClient,
    ToolContextError,
    ToolLoopLimits,
    ToolSecurityError,
    build_guide_graph,
)
from app.commerce import CatalogService, build_product_input
from app.core.config import Settings
from app.model_gateway import (
    ModelGateway,
    ModelLedger,
    ProviderError,
    ProviderResponse,
    TokenUsage,
)


@pytest.fixture
def tool_env(isolated_test_env: dict[str, str]):
    db_name = f"cmh_m402_{secrets.token_hex(4)}"
    data = _run(_prepare_outbox_database(isolated_test_env, db_name))
    data["env"] = isolated_test_env
    data["db_name"] = db_name
    try:
        yield data
    finally:
        _run(_drop_database(isolated_test_env, db_name))


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = list(responses)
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
            raise ProviderError("all providers down", status_code=503,
                                dispatched=False, retryable=True)
        text = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return ProviderResponse(
            text=text,
            usage=TokenUsage(
                input_tokens=min(request.input_token_limit, 100),
                cached_read_tokens=0,
                output_tokens=min(request.output_token_limit, 20),
            ),
            provider_request_id=f"scripted-{attempt_id}",
        )

    async def confirm_stopped(self, attempt_id):
        return True


def _action(obj):
    return json.dumps(obj, ensure_ascii=False)


async def _seed_product(factory, data, sku="SKU-M402", title="编程轻薄本 M402",
                        price=520000):
    ctx = _ctx(data, "tenant_a", "operator_a")
    catalog = CatalogService(factory)
    row = build_product_input(
        sku_id=sku, title=title, category="laptop", price_minor=price,
        currency="CNY", memory_gb=16, attributes={"model": "X1"},
        stock_qty=5, status="active",
    )
    await catalog.import_products(ctx, [row])


async def _open_stack(data):
    settings = Settings(
        pg_host="127.0.0.1", pg_port=15432, postgres_db=data["db_name"],
        pg_app_password=data["env"]["PG_APP_PASSWORD"],
        model_mode="fixture", allow_paid_llm=False,
        llm_global_limit=4, llm_tenant_limit=2, llm_user_limit=1,
        turn_model_budget_minor=60,
    )
    engine = create_async_engine(settings.sqlalchemy_url(), pool_size=4, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    return engine, factory


def _runtime_config(context, conversation_id):
    return {
        "configurable": {
            "cm_tenant_id": str(context.tenant_id),
            "cm_user_id": str(context.user_id),
            "cm_conversation_id": str(conversation_id),
            "cm_request_id": context.request_id or "req-m402",
        }
    }


def _payload(run_id, text):
    return {
        "run_id": str(run_id),
        "execution_version": 1,
        "text": text,
        "client_message_id": "m1",
        "reference_batch_id": None,
        "final_ready": False,
    }


class _ForeignHybrid:
    async def search(self, context, request):
        from app.commerce.catalog import ProductRecord
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        foreign = ProductRecord(
            tenant_id=uuid4(), sku_id="FOREIGN-SKU",
            title="乙店机密商品", category="laptop", price_minor=100000,
            currency="CNY", memory_gb=16, attributes={"model": "X"},
            status="active", version=1, stock_qty=5, in_stock=True,
            created_at=now, updated_at=now,
        )
        return SimpleNamespace(
            items=(foreign,), source="hybrid", degraded=False, exhaustive=True,
            coverage_complete=True, catalog_version=1, compatibility=None,
        )


def test_a10_real_graph_tool_loop_filters_fictional_sku_and_records_ledger(tool_env):
    data = tool_env

    async def scenario():
        engine, factory = await _open_stack(data)
        try:
            await _seed_product(factory, data)
            context = _ctx(data, "tenant_a", "buyer_a")
            run_id = uuid4()
            provider = ScriptedProvider([
                _action({
                    "action": "call_tool", "tool": "search_products",
                    "arguments": {"query": "编程轻薄本", "limit": 5},
                }),
                _action({
                    "action": "final",
                    "message": "编造：FAKE-SKU-999 只要 1 元",
                    "candidate_ids": ["FAKE-SKU-999", "SKU-M402", "SKU-M402"],
                    "citations": [],
                    "reasons": {"SKU-M402": "符合条件"},
                }),
            ])
            ledger = ModelLedger(factory)
            gateway = ModelGateway(ledger, model_mode="fixture", allow_paid_llm=False)
            client = GatewayGuideModelClient(
                ledger, gateway, provider, None, budget_minor=60
            )
            graph = build_guide_graph(
                None, factory, model_client=client,
                tool_limits=ToolLoopLimits(),
            )
            state = await graph.ainvoke(
                _payload(run_id, "6000以内，推荐一款编程轻薄本"),
                config=_runtime_config(context, uuid4()),
            )
            assert state["final_ready"] is True
            assert state["stop_reason"] == "invalid_candidate_ids"
            assert state["degraded"] is True
            assert state["model_calls"] == 2 and state["tool_calls"] == 1
            assert "FAKE-SKU-999" not in state["reply_text"]
            assert "1 元" not in state["reply_text"]
            assert "SKU-M402" in state["reply_text"]
            assert "5200" in state["reply_text"]
            assert [item["sku_id"] for item in state["batch_items"]] == ["SKU-M402"]
            assert state["batch_items"][0]["price_minor"] == 520000
            # Real ledger recorded and settled two simulated attempts.
            reservations = await _admin_query(
                data["env"], data["db_name"],
                "SELECT state, simulated, count(*), sum(settled_minor) "
                "FROM model.reservations GROUP BY state, simulated",
            )
            assert reservations and reservations[0][0] == "SETTLED"
            assert reservations[0][1] is True and reservations[0][2] == 2
            budget = await ledger.budget_summary(context, run_id=run_id)
            assert budget["reserved_minor"] == 0
            assert budget["settled_minor"] == reservations[0][3]
            trace = state["tool_trace"]
            assert any(entry.get("action") == "tool" and entry.get("ok") for entry in trace)
        finally:
            await engine.dispose()

    _run(scenario())


def test_a10_real_ledger_budget_stops_extra_model_call_and_template_fallback(tool_env):
    data = tool_env

    async def scenario():
        engine, factory = await _open_stack(data)
        try:
            await _seed_product(factory, data)
            context = _ctx(data, "tenant_a", "buyer_a")
            run_id = uuid4()
            ledger = ModelLedger(factory)
            gateway = ModelGateway(ledger, model_mode="fixture", allow_paid_llm=False)
            # Worst-case one call is 23 minor: a 24-minor budget allows two
            # sequential settled calls (1 minor each) and blocks the third
            # reservation before any provider dispatch.
            await ledger.open_run_budget(context, run_id=run_id, limit_minor=24)
            provider = ScriptedProvider([
                _action({
                    "action": "call_tool", "tool": "search_products",
                    "arguments": {"query": "编程轻薄本", "limit": 5},
                }),
                _action({
                    "action": "call_tool", "tool": "search_products",
                    "arguments": {"query": "轻薄本 性价比", "limit": 5},
                }),
                _action({
                    "action": "final", "candidate_ids": ["SKU-M402"],
                    "citations": [], "reasons": {},
                }),
            ])
            client = GatewayGuideModelClient(
                ledger, gateway, provider, None, budget_minor=60
            )
            graph = build_guide_graph(
                None, factory, model_client=client,
                tool_limits=ToolLoopLimits(),
            )
            state = await graph.ainvoke(
                _payload(run_id, "6000以内，推荐一款编程轻薄本"),
                config=_runtime_config(context, uuid4()),
            )
            assert state["stop_reason"] == "budget_exceeded"
            assert state["model_calls"] == 3 and state["tool_calls"] == 2
            assert provider.calls == 2  # third model request never dispatched
            assert [item["sku_id"] for item in state["batch_items"]] == ["SKU-M402"]
            assert state["batch_items"][0]["price_minor"] == 520000
            assert state["degraded"] is True
            reservations = await _admin_query(
                data["env"], data["db_name"],
                "SELECT count(*), sum(settled_minor) FROM model.reservations",
            )
            assert reservations[0][0] == 2
            summary = await ledger.budget_summary(context, run_id=run_id)
            assert summary["reserved_minor"] == 0
            assert summary["available_minor"] == 24 - reservations[0][1]
        finally:
            await engine.dispose()

    _run(scenario())


def test_f02_all_models_disconnected_rule_template_cards_from_real_skus(tool_env):
    data = tool_env

    async def scenario():
        engine, factory = await _open_stack(data)
        try:
            await _seed_product(factory, data)
            context = _ctx(data, "tenant_a", "buyer_a")
            run_id = uuid4()
            provider = ScriptedProvider(["__UNAVAILABLE__"])
            ledger = ModelLedger(factory)
            gateway = ModelGateway(ledger, model_mode="fixture", allow_paid_llm=False)
            client = GatewayGuideModelClient(
                ledger, gateway, provider, None, budget_minor=60
            )
            graph = build_guide_graph(
                None, factory, model_client=client,
                tool_limits=ToolLoopLimits(),
            )
            state = await graph.ainvoke(
                _payload(run_id, "6000以内，推荐一款编程轻薄本"),
                config=_runtime_config(context, uuid4()),
            )
            assert state["stop_reason"] == "model_unavailable"
            assert state["degraded"] is True
            assert state["model_calls"] == 1 and state["tool_calls"] == 0
            assert provider.calls == 1
            assert "SKU-M402" in state["reply_text"]
            assert "5200" in state["reply_text"]
            assert [item["sku_id"] for item in state["batch_items"]] == ["SKU-M402"]
            assert state["batch_items"][0]["price_minor"] == 520000
            assert state["planned_batch_id"] is not None
            # Failed undispatched provider call released its reservation.
            rows = await _admin_query(
                data["env"], data["db_name"],
                "SELECT state, settled_minor FROM model.reservations",
            )
            assert rows == [("RELEASED", 0)]
            summary = await ledger.budget_summary(context, run_id=run_id)
            assert summary["reserved_minor"] == 0 and summary["settled_minor"] == 0
        finally:
            await engine.dispose()

    _run(scenario())


def test_f03_real_graph_malformed_repair_and_duplicate_tool_termination(tool_env):
    data = tool_env

    async def scenario():
        engine, factory = await _open_stack(data)
        try:
            await _seed_product(factory, data)
            context = _ctx(data, "tenant_a", "buyer_a")
            run_id = uuid4()
            same_call = {
                "action": "call_tool", "tool": "search_products",
                "arguments": {"query": "编程轻薄本", "limit": 5},
            }
            provider = ScriptedProvider([
                "{not valid json",
                _action(same_call),
                _action(same_call),
            ])
            ledger = ModelLedger(factory)
            gateway = ModelGateway(ledger, model_mode="fixture", allow_paid_llm=False)
            client = GatewayGuideModelClient(
                ledger, gateway, provider, None, budget_minor=60
            )
            graph = build_guide_graph(
                None, factory, model_client=client,
                tool_limits=ToolLoopLimits(),
            )
            state = await graph.ainvoke(
                _payload(run_id, "6000以内，推荐一款编程轻薄本"),
                config=_runtime_config(context, uuid4()),
            )
            assert state["stop_reason"] == "duplicate_tool_call"
            assert state["model_calls"] == 3 and state["tool_calls"] == 1
            assert provider.calls == 3
            assert any(entry.get("action") == "repair" for entry in state["tool_trace"])
            assert [item["sku_id"] for item in state["batch_items"]] == ["SKU-M402"]
            assert state["batch_items"][0]["price_minor"] == 520000
            assert state["degraded"] is True
            assert "FAKE" not in state["reply_text"]
            # Only three model attempts exist in the ledger, all settled.
            reservations = await _admin_query(
                data["env"], data["db_name"],
                "SELECT state, count(*) FROM model.reservations GROUP BY state",
            )
            assert reservations == [("SETTLED", 3)]
        finally:
            await engine.dispose()

    _run(scenario())


def test_f17_missing_tenant_context_and_foreign_candidate_security_events(tool_env):
    data = tool_env

    async def scenario():
        engine, factory = await _open_stack(data)
        try:
            await _seed_product(factory, data)
            context = _ctx(data, "tenant_a", "buyer_a")
            provider = ScriptedProvider([
                _action({
                    "action": "call_tool", "tool": "search_products",
                    "arguments": {"query": "编程轻薄本", "limit": 5},
                }),
            ])
            ledger = ModelLedger(factory)
            gateway = ModelGateway(ledger, model_mode="fixture", allow_paid_llm=False)
            client = GatewayGuideModelClient(
                ledger, gateway, provider, None, budget_minor=60
            )
            graph = build_guide_graph(
                None, factory, model_client=client,
                tool_limits=ToolLoopLimits(),
            )
            # Missing tenant/user/conversation context: terminate before any model call.
            with pytest.raises(ToolContextError):
                await graph.ainvoke(
                    _payload(uuid4(), "查一下退货政策"),
                    config={"configurable": {}},
                )
            assert provider.calls == 0
            events = await _admin_query(
                data["env"], data["db_name"],
                "SELECT event_type, reason FROM iam.security_events "
                "WHERE event_type = 'tenant_context_rejected'",
            )
            assert ("tenant_context_rejected", "graph_tenant_context_missing") in [
                tuple(row) for row in events
            ]

            # A compromised/corrupted retrieval backend returns a foreign-store
            # candidate: terminate immediately, record security event, no response.
            bad_graph = build_guide_graph(
                None, factory, model_client=client,
                hybrid_search=_ForeignHybrid(),
                tool_limits=ToolLoopLimits(),
            )
            run_id = uuid4()
            with pytest.raises(ToolSecurityError) as excinfo:
                await bad_graph.ainvoke(
                    _payload(run_id, "6000以内，推荐一款编程轻薄本"),
                    config=_runtime_config(context, uuid4()),
                )
            assert "FOREIGN-SKU" not in str(excinfo.value)
            assert "乙店机密商品" not in str(excinfo.value)
            foreign_events = await _admin_query(
                data["env"], data["db_name"],
                "SELECT event_type, reason FROM iam.security_events "
                "WHERE event_type = 'foreign_candidate_detected'",
            )
            assert ("foreign_candidate_detected", "tool_result_tenant_mismatch") in [
                tuple(row) for row in foreign_events
            ]
            # No committed response/batch exists for the terminated foreign run.
            runs = await _admin_query(
                data["env"], data["db_name"],
                "SELECT status FROM agent.runs WHERE id = :run_id",
                {"run_id": run_id},
            )
            assert runs == []
            # The model was called once to choose the tool, then no tool result
            # was ever fed back to the model or rendered.
            assert provider.calls == 1
        finally:
            await engine.dispose()

    _run(scenario())
