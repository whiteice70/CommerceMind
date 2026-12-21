"""Single deterministic rule graph for shopping guidance and field patches.

Flow:
``START -> interpret -> (search | reference | finalize) -> finalize -> END``

The graph has no LLM dependency. It persists ``shopping_context`` in
LangGraph checkpoints so process restarts keep conditions. Category switches
create a new goal, and reference-batch follow-ups resolve from the committed
batch's original order rather than re-running a new ranking.
"""
from __future__ import annotations

from typing import Any, TypedDict
from uuid import NAMESPACE_URL, UUID, uuid5

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.rules import interpret_message
from app.agent.state import (
    PatchConflictError,
    PatchValidationError,
    ShoppingContext,
    StaleGoalPatchError,
    apply_shopping_patch,
    context_from_state,
    serialize_context,
)
from app.commerce import (
    BatchReferenceNotFoundError,
    CatalogError,
    CatalogService,
    ProductBatchService,
    ProductNotFoundError,
    ProductRecord,
    minor_to_yuan_text,
)
from app.iam.tenant import TenantContext, build_tenant_context


class GuideState(TypedDict, total=False):
    run_id: str
    execution_version: int
    text: str
    client_message_id: str
    reference_batch_id: str | None
    shopping_context: dict[str, Any] | None
    reply_text: str
    planned_batch_id: str | None
    batch_items: list[dict[str, Any]]
    goal_id: str | None
    degraded: bool
    final_ready: bool
    route: str
    intent: str
    ordinal: int | None


def _runtime_context(config: Any) -> tuple[TenantContext, UUID]:
    configurable = (config or {}).get("configurable", {})
    tenant_id = configurable.get("cm_tenant_id")
    user_id = configurable.get("cm_user_id")
    conversation_id = configurable.get("cm_conversation_id")
    request_id = configurable.get("cm_request_id") or None
    if not tenant_id or not user_id or not conversation_id:
        raise ValueError("rule graph runtime context is missing")
    context = build_tenant_context(
        tenant_id, user_id=user_id, request_id=request_id
    )
    return context, UUID(str(conversation_id))


def _condition_text(context: ShoppingContext) -> str:
    parts: list[str] = []
    if context.category:
        parts.append(f"品类={context.category}")
    if context.budget_unlimited:
        parts.append("预算不限")
    elif context.budget_max_minor is not None:
        parts.append(f"预算≤{minor_to_yuan_text(context.budget_max_minor)}元")
    if context.memory_min_gb is not None:
        parts.append(f"内存≥{context.memory_min_gb}GB")
    if context.usage:
        parts.append("用途=" + "/".join(context.usage))
    return "，".join(parts) if parts else "未设置条件"


def _render_results(
    context: ShoppingContext, products: list[ProductRecord]
) -> str:
    lines = [
        f"按当前条件（{_condition_text(context)}）找到 {len(products)} 款商品："
    ]
    for position, product in enumerate(products, start=1):
        memory = (
            f"，{product.memory_gb}GB"
            if product.memory_gb is not None
            else ""
        )
        lines.append(
            f"{position}. {product.sku_id} {product.title}，"
            f"{minor_to_yuan_text(product.price_minor)} 元{memory}"
        )
    return "\n".join(lines)


def _serialize_product(product: ProductRecord, *, position: int, source: str) -> dict[str, Any]:
    return {
        "position": position,
        "sku_id": product.sku_id,
        "title": product.title,
        "price_minor": product.price_minor,
        "currency": product.currency,
        "memory_gb": product.memory_gb,
        "source": source,
    }


def build_guide_graph(
    checkpointer: BaseCheckpointSaver,
    session_factory: async_sessionmaker[AsyncSession],
):
    """Build and compile the single rule guide graph with Saver checkpoints."""
    catalog = CatalogService(session_factory)
    batch_service = ProductBatchService(session_factory)

    async def interpret_node(state: GuideState, config: RunnableConfig) -> dict[str, Any]:
        text = str(state.get("text") or "")
        raw_context = state.get("shopping_context")
        try:
            current = context_from_state(raw_context)
        except PatchValidationError:
            current = None
        base: dict[str, Any] = {
            "route": "finalize",
            "intent": "clarify",
            "planned_batch_id": None,
            "batch_items": [],
            "reply_text": "",
            "degraded": False,
            "final_ready": False,
            "ordinal": None,
            "shopping_context": serialize_context(current),
            "goal_id": str(current.goal_id) if current is not None else None,
        }
        try:
            interpretation = interpret_message(text, current_context=current)
        except PatchConflictError:
            return {
                **base,
                "reply_text": "检测到冲突条件，请一次说明一个条件，或确认要保留哪一个。",
            }
        except PatchValidationError:
            return {
                **base,
                "reply_text": "条件格式无法识别，请换一种方式描述，例如“预算 5000”或“内存至少 32GB”。",
            }

        if interpretation.intent == "policy":
            return {
                **base,
                "reply_text": "订单与政策查询暂未接入规则导购演示；已保留当前导购条件。",
            }
        if interpretation.intent == "clarify":
            return {
                **base,
                "reply_text": interpretation.clarification
                or "请补充商品品类、预算或内存等信息。",
            }
        if interpretation.intent == "reference":
            return {
                **base,
                "route": "reference",
                "intent": "reference",
                "ordinal": interpretation.ordinal,
            }

        assert interpretation.patch is not None
        try:
            updated = apply_shopping_patch(
                current,
                interpretation.patch,
                expected_goal_id=current.goal_id if current is not None else None,
                expected_version=current.version if current is not None else None,
            )
        except StaleGoalPatchError:
            return {
                **base,
                "reply_text": "条件已发生变化，请重新描述你的需求。",
            }
        except PatchConflictError:
            return {
                **base,
                "reply_text": "检测到冲突条件，请一次说明一个条件，或确认要保留哪一个。",
            }
        except PatchValidationError:
            return {
                **base,
                "reply_text": "条件格式无法识别，请换一种方式描述。",
            }

        serialized = serialize_context(updated)
        if updated.pending_fields:
            if updated.pending_fields[0] == "category":
                reply = "请告诉我你想购买的商品品类，例如电脑或鼠标。"
            else:
                reply = (
                    "已记录当前条件。请告诉我预算范围"
                    "（例如“预算 200”，或说“预算不限”）。"
                )
            return {
                **base,
                "intent": "shopping",
                "shopping_context": serialized,
                "goal_id": str(updated.goal_id),
                "reply_text": reply,
            }
        return {
            **base,
            "route": "search",
            "intent": "shopping",
            "shopping_context": serialized,
            "goal_id": str(updated.goal_id),
        }

    async def search_node(state: GuideState, config: RunnableConfig) -> dict[str, Any]:
        context, _conversation_id = _runtime_context(config)
        current = context_from_state(state.get("shopping_context"))
        if current is None:
            return {
                "reply_text": "当前没有可用的导购条件，请重新描述需求。",
                "planned_batch_id": None,
                "batch_items": [],
                "goal_id": None,
                "degraded": False,
            }
        goal_id = str(current.goal_id)
        if current.storage_min_gb is not None:
            return {
                "reply_text": (
                    f"当前商品数据暂无可核实的硬盘规格，无法确认满足"
                    f"“硬盘至少 {current.storage_min_gb}GB”的条件，"
                    "本次不展示可能不符合的商品；其他条件已保留。"
                ),
                "planned_batch_id": None,
                "batch_items": [],
                "goal_id": goal_id,
                "degraded": False,
            }
        try:
            products = await catalog.search_products(
                context,
                category=current.category,
                max_price_minor=current.budget_max_minor,
                memory_min_gb=current.memory_min_gb,
                in_stock_only=True,
                limit=5,
            )
        except CatalogError:
            return {
                "reply_text": "商品查询暂时不可用，已保留你的条件，请稍后再试。",
                "planned_batch_id": None,
                "batch_items": [],
                "goal_id": goal_id,
                "degraded": True,
            }
        if not products:
            return {
                "reply_text": (
                    f"当前条件（{_condition_text(current)}）下暂未找到匹配商品，"
                    "可以调整预算或其他条件。"
                ),
                "planned_batch_id": None,
                "batch_items": [],
                "goal_id": goal_id,
                "degraded": False,
            }
        run_id = str(state.get("run_id"))
        batch_id = str(uuid5(NAMESPACE_URL, f"cm-batch:{run_id}"))
        items = [
            _serialize_product(product, position=position, source="catalog")
            for position, product in enumerate(products, start=1)
        ]
        return {
            "reply_text": _render_results(current, products),
            "planned_batch_id": batch_id,
            "batch_items": items,
            "goal_id": goal_id,
            "degraded": False,
        }

    async def reference_node(state: GuideState, config: RunnableConfig) -> dict[str, Any]:
        context, conversation_id = _runtime_context(config)
        current = context_from_state(state.get("shopping_context"))
        raw_batch_id = state.get("reference_batch_id")
        raw_ordinal = state.get("ordinal")
        fallback_goal = str(current.goal_id) if current is not None else None

        def refuse(reply: str, *, degraded: bool = False) -> dict[str, Any]:
            return {
                "reply_text": reply,
                "planned_batch_id": None,
                "batch_items": [],
                "goal_id": fallback_goal,
                "degraded": degraded,
            }

        if not raw_batch_id or not isinstance(raw_batch_id, str):
            return refuse("请从商品卡片发起追问并携带对应批次，或重新描述你的需求。")
        try:
            batch_uuid = UUID(raw_batch_id)
            ordinal = int(raw_ordinal) if raw_ordinal is not None else 0
        except (ValueError, TypeError):
            return refuse("引用的商品批次不可用，请重新描述你的需求。")
        try:
            batch = await batch_service.get_referenced_batch(
                context, batch_uuid, conversation_id=conversation_id
            )
        except BatchReferenceNotFoundError:
            return refuse("引用的商品批次不可用，请重新描述你的需求。")
        except CatalogError:
            return refuse("商品批次查询暂时不可用，请稍后再试。", degraded=True)

        goal_id = fallback_goal or (
            str(batch.goal_id) if batch.goal_id is not None else None
        )
        if ordinal < 1 or ordinal > len(batch.items):
            return {
                "reply_text": f"引用的展示批次中没有第 {ordinal} 款，请重新描述你的需求。",
                "planned_batch_id": None,
                "batch_items": [],
                "goal_id": goal_id,
                "degraded": False,
            }
        item = batch.items[ordinal - 1]
        sku = item.get("sku_id") if isinstance(item, dict) else None
        if not isinstance(sku, str) or not sku:
            return {
                "reply_text": "引用的展示批次内容无法识别，请重新描述你的需求。",
                "planned_batch_id": None,
                "batch_items": [],
                "goal_id": goal_id,
                "degraded": False,
            }
        try:
            product = await catalog.get_product(context, sku)
        except ProductNotFoundError:
            return {
                "reply_text": f"原展示批次的第 {ordinal} 款 {sku} 当前已下架或无库存，无法展示。",
                "planned_batch_id": None,
                "batch_items": [],
                "goal_id": goal_id,
                "degraded": False,
            }
        except CatalogError:
            return {
                "reply_text": "商品查询暂时不可用，已保留你的条件，请稍后再试。",
                "planned_batch_id": None,
                "batch_items": [],
                "goal_id": goal_id,
                "degraded": True,
            }
        if product.status != "active" or product.stock_qty <= 0:
            return {
                "reply_text": f"原展示批次的第 {ordinal} 款 {product.sku_id} 当前已下架或无库存，无法展示。",
                "planned_batch_id": None,
                "batch_items": [],
                "goal_id": goal_id,
                "degraded": False,
            }
        run_id = str(state.get("run_id"))
        batch_id = str(uuid5(NAMESPACE_URL, f"cm-batch:{run_id}"))
        return {
            "reply_text": (
                f"原展示批次的第 {ordinal} 款是 {product.sku_id} {product.title}，"
                f"当前价格 {minor_to_yuan_text(product.price_minor)} 元。"
            ),
            "planned_batch_id": batch_id,
            "batch_items": [
                _serialize_product(product, position=1, source="reference")
            ],
            "goal_id": goal_id,
            "degraded": False,
            "shopping_context": serialize_context(current),
        }

    async def finalize_node(state: GuideState) -> dict[str, Any]:
        return {
            "final_ready": True,
            "reply_text": str(state.get("reply_text") or "已完成。"),
            "planned_batch_id": state.get("planned_batch_id"),
            "batch_items": list(state.get("batch_items") or []),
            "goal_id": state.get("goal_id"),
            "degraded": bool(state.get("degraded", False)),
        }

    def route_after_interpret(state: GuideState) -> str:
        route = state.get("route")
        if route in ("search", "reference"):
            return route
        return "finalize"

    builder = StateGraph(GuideState)
    builder.add_node("interpret", interpret_node)
    builder.add_node("search", search_node)
    builder.add_node("reference", reference_node)
    builder.add_node("finalize", finalize_node)
    builder.add_edge(START, "interpret")
    builder.add_conditional_edges(
        "interpret",
        route_after_interpret,
        {
            "search": "search",
            "reference": "reference",
            "finalize": "finalize",
        },
    )
    builder.add_edge("search", "finalize")
    builder.add_edge("reference", "finalize")
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=checkpointer)
