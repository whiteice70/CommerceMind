"""Fixed 200-query retrieval evaluation dataset with product-family holdout.

Query types: model, fuzzy, compatibility, policy and multi_turn, 40 queries
each. Product families F01-F06 form the calibration split and F07-F12 the
holdout split; every query targets holdout families (or holdout policy docs)
while calibration products and documents remain in the corpus as distractors.
The dataset is deterministic and fingerprinted by SHA-256.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any

QUERY_TYPES = ("model", "fuzzy", "compatibility", "policy", "multi_turn")
QUERIES_PER_TYPE = 40
USAGE_LABELS = {
    "programming": "编程",
    "office": "办公",
    "gaming": "游戏",
    "design": "设计",
}

FAMILY_SPECS = (
    ("F01", "Alpha 12", "office", "calibration", 420000),
    ("F02", "Bravo 13", "programming", "calibration", 450000),
    ("F03", "Cobalt 14", "gaming", "calibration", 580000),
    ("F04", "Delta 15", "design", "calibration", 620000),
    ("F05", "Echo 13", "office", "calibration", 380000),
    ("F06", "Flux 14", "programming", "calibration", 470000),
    ("F07", "Aero 14", "programming", "holdout", 500000),
    ("F08", "Vertex 16", "gaming", "holdout", 640000),
    ("F09", "Nova 13", "office", "holdout", 390000),
    ("F10", "Orbit 15", "design", "holdout", 610000),
    ("F11", "Pulse 14", "programming", "holdout", 520000),
    ("F12", "Quanta 16", "office", "holdout", 480000),
)
VARIANTS = ((16, 0), (32, 130000), (64, 330000))

POLICY_DOCS = (
    (
        "ret-policy",
        "退货政策",
        "退货政策说明：本店支持七天无理由退货，退货商品需保持完好，配件与包装齐全，退货运费由买家承担。",
        "holdout",
    ),
    (
        "warranty-policy",
        "保修政策",
        "保修政策说明：笔记本整机保修两年，主板与内存等主要部件保修三年，保修需提供购买凭证。",
        "holdout",
    ),
    (
        "shipping-policy",
        "配送政策",
        "配送政策说明：现货订单四十八小时内发货，全国包邮，偏远地区三至五天送达。",
        "holdout",
    ),
    (
        "price-protection",
        "价保政策",
        "价保政策说明：签收后十五天内发生降价可申请价保，每个订单仅可申请一次价保。",
        "holdout",
    ),
    (
        "invoice-policy",
        "发票政策",
        "发票政策说明：支持开具增值税普通发票与电子发票，下单后七天内可补开发票。",
        "holdout",
    ),
    (
        "installment-policy",
        "分期政策",
        "分期政策说明：支持六期与十二期免息分期，需完成实名认证并通过审核。",
        "holdout",
    ),
    (
        "return-shipping",
        "退货运费",
        "退货运费说明：七天无理由退货运费由买家承担，质量问题退货运费由本店承担。",
        "holdout",
    ),
    (
        "member-points",
        "会员积分",
        "会员积分说明：每消费一元累计一积分，积分可在结算时抵扣现金，积分有效期为一年。",
        "holdout",
    ),
    (
        "enterprise-policy",
        "企业采购",
        "企业采购政策：十台以上可申请企业专享报价与对公转账服务。",
        "calibration",
    ),
    (
        "gift-policy",
        "赠品政策",
        "赠品政策说明：活动赠品随主商品寄出，退货时需将赠品一并退回。",
        "calibration",
    ),
)

POLICY_QUESTIONS = {
    "ret-policy": (
        "七天无理由退货怎么办理",
        "退货需要满足什么条件",
        "本店退货政策是什么",
        "退货商品有什么要求",
        "退货期限是几天",
    ),
    "warranty-policy": (
        "笔记本保修几年",
        "主要部件保修多久",
        "保修需要购买凭证吗",
        "整机保修政策是什么",
        "主板保修期限是多长",
    ),
    "shipping-policy": (
        "下单后多久发货",
        "配送需要运费吗",
        "偏远地区几天送达",
        "配送政策怎么规定",
        "现货订单发货时间",
    ),
    "price-protection": (
        "价保怎么申请",
        "降价后可以退差价吗",
        "价保期限是几天",
        "价保可以申请几次",
        "签收后降价怎么办",
    ),
    "invoice-policy": (
        "可以开电子发票吗",
        "发票怎么补开",
        "支持哪些发票类型",
        "下单后多久能补开发票",
        "发票政策是什么",
    ),
    "installment-policy": (
        "支持免息分期吗",
        "分期需要实名认证吗",
        "可以分多少期",
        "分期政策怎么规定",
        "十二期免息怎么办理",
    ),
    "return-shipping": (
        "退货运费谁承担",
        "质量问题退货运费谁出",
        "无理由退货运费怎么算",
        "退货运费政策是什么",
        "退货邮费由谁支付",
    ),
    "member-points": (
        "积分怎么累计",
        "积分可以抵扣吗",
        "积分有效期多久",
        "会员积分规则是什么",
        "消费一元得多少积分",
    ),
}

STANDARDS = (
    ("std:dock", "扩展坞", "dock"),
    ("std:ram", "内存条", "ram"),
    ("std:charger65w", "65W充电器", "charger"),
    ("std:stylus", "触控笔", "stylus"),
)


def relation_status(standard_ref: str) -> str:
    return "incompatible" if standard_ref == "std:stylus" else "compatible"


@dataclass(frozen=True)
class EvalProductSpec:
    sku_id: str
    title: str
    category: str
    price_minor: int
    currency: str
    memory_gb: int
    attributes: dict[str, Any]
    stock_qty: int
    status: str
    family: str
    split: str


@dataclass(frozen=True)
class EvalKnowledgeDoc:
    document_id: str
    title: str
    content: str
    split: str


@dataclass(frozen=True)
class EvalGraphRelation:
    left_ref: str
    right_ref: str
    status: str
    approved: bool = True


@dataclass(frozen=True)
class EvalQuery:
    query_id: str
    query_type: str
    split: str
    family: str
    text: str
    filters: dict[str, Any]
    relevant_skus: tuple[str, ...] = ()
    relevant_chunk_ids: tuple[str, ...] = ()
    compatibility_pair: tuple[str, str] | None = None
    expected_compat: str | None = None
    turns: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvalDataset:
    products: tuple[EvalProductSpec, ...]
    knowledge_docs: tuple[EvalKnowledgeDoc, ...]
    graph_relations: tuple[EvalGraphRelation, ...]
    queries: tuple[EvalQuery, ...]
    digest: str

    def summary(self) -> dict[str, Any]:
        by_type = {
            query_type: sum(1 for q in self.queries if q.query_type == query_type)
            for query_type in QUERY_TYPES
        }
        holdout_families = sorted(
            {p.family for p in self.products if p.split == "holdout"}
        )
        calibration_families = sorted(
            {p.family for p in self.products if p.split == "calibration"}
        )
        return {
            "name": "cm-m3-05-fixed-200-holdout-v1",
            "digest": self.digest,
            "query_count": len(self.queries),
            "queries_by_type": by_type,
            "queries_by_split": {
                split: sum(1 for q in self.queries if q.split == split)
                for split in ("holdout", "calibration")
            },
            "product_count": len(self.products),
            "products_by_split": {
                split: sum(1 for p in self.products if p.split == split)
                for split in ("holdout", "calibration")
            },
            "knowledge_doc_count": len(self.knowledge_docs),
            "graph_relation_count": len(self.graph_relations),
            "holdout_families": holdout_families,
            "calibration_families": calibration_families,
            "holdout_rule": (
                "Queries target holdout families F07-F12 (and holdout policy docs); "
                "calibration families F01-F06 remain in the corpus as distractors."
            ),
        }


def _build_products() -> tuple[EvalProductSpec, ...]:
    products: list[EvalProductSpec] = []
    for family, model, usage, split, base_price in FAMILY_SPECS:
        for memory_gb, delta in VARIANTS:
            sku_id = f"EV-{family}-{memory_gb}"
            title = f"{model} {memory_gb}GB {USAGE_LABELS[usage]}笔记本"
            products.append(
                EvalProductSpec(
                    sku_id=sku_id,
                    title=title,
                    category="laptop",
                    price_minor=base_price + delta,
                    currency="CNY",
                    memory_gb=memory_gb,
                    attributes={
                        "model": model,
                        "usage": usage,
                        "family": family,
                        "memory_gb": memory_gb,
                    },
                    stock_qty=5,
                    status="active",
                    family=family,
                    split=split,
                )
            )
    return tuple(products)


def _holdout_products(products: tuple[EvalProductSpec, ...]):
    return tuple(p for p in products if p.split == "holdout")


def _build_queries(products: tuple[EvalProductSpec, ...]) -> tuple[EvalQuery, ...]:
    holdout = _holdout_products(products)
    by_family: dict[str, tuple[EvalProductSpec, ...]] = {}
    for family in sorted({p.family for p in holdout}):
        by_family[family] = tuple(p for p in holdout if p.family == family)
    queries: list[EvalQuery] = []

    # 40 exact-model queries over holdout SKUs.
    phrases = (
        "报价多少", "参数怎么样", "想买这款", "值得买吗",
        "有现货吗", "详细配置", "评测如何", "推荐吗",
    )
    for i in range(40):
        sku = holdout[i % len(holdout)]
        phrase = phrases[(i + i // len(holdout)) % len(phrases)]
        queries.append(
            EvalQuery(
                query_id=f"model-{i + 1:03d}",
                query_type="model",
                split="holdout",
                family=sku.family,
                text=f"{sku.attributes['model']} {sku.memory_gb}GB {phrase}",
                filters={"category": "laptop", "in_stock_only": True},
                relevant_skus=(sku.sku_id,),
            )
        )

    # 40 fuzzy semantic queries derived from holdout family usage/budget/memory.
    fuzzy_templates = (
        "预算{budget}元以内，想要{usage}用的，内存至少{memory}GB的轻薄本",
        "想买一台{usage}笔记本，价格不超过{budget}元，内存{memory}GB以上",
        "{usage}场景使用，预算{budget}元，内存至少{memory}GB，有什么推荐",
        "需要{usage}用的轻薄本，预算控制在{budget}元以内，内存{memory}GB起",
        "找一台{usage}用笔记本，{budget}元以内，{memory}GB以上内存",
    )
    for i in range(40):
        sku = holdout[(i * 7) % len(holdout)]
        usage = sku.attributes["usage"]
        budget = sku.price_minor + (i % 3) * 25000
        memory = sku.memory_gb
        relevant = tuple(
            p.sku_id
            for p in holdout
            if p.attributes["usage"] == usage
            and p.price_minor <= budget
            and p.memory_gb >= memory
        )
        queries.append(
            EvalQuery(
                query_id=f"fuzzy-{i + 1:03d}",
                query_type="fuzzy",
                split="holdout",
                family=sku.family,
                text=fuzzy_templates[i % len(fuzzy_templates)].format(
                    budget=budget // 100, usage=USAGE_LABELS[usage], memory=memory
                ),
                filters={
                    "category": "laptop",
                    "max_price_minor": budget,
                    "memory_min_gb": memory,
                    "in_stock_only": True,
                },
                relevant_skus=relevant,
            )
        )

    # 40 compatibility queries; graph relations are seeded for every pair.
    for i in range(40):
        sku = holdout[(i * 5) % len(holdout)]
        standard_ref, standard_label, _ = STANDARDS[i % len(STANDARDS)]
        relevant = tuple(p.sku_id for p in by_family[sku.family])
        queries.append(
            EvalQuery(
                query_id=f"compat-{i + 1:03d}",
                query_type="compatibility",
                split="holdout",
                family=sku.family,
                text=f"{sku.attributes['model']} {sku.memory_gb}GB 和{standard_label}兼容吗",
                filters={"category": "laptop", "in_stock_only": True},
                relevant_skus=relevant,
                compatibility_pair=(sku.sku_id, standard_ref),
                expected_compat=relation_status(standard_ref),
            )
        )

    # 40 policy queries over eight holdout knowledge documents.
    policy_counter = 0
    for document_id, _title, _content, split in POLICY_DOCS:
        if split != "holdout":
            continue
        for question in POLICY_QUESTIONS[document_id]:
            policy_counter += 1
            queries.append(
                EvalQuery(
                    query_id=f"policy-{policy_counter:03d}",
                    query_type="policy",
                    split="holdout",
                    family=f"policy:{document_id}",
                    text=question,
                    filters={},
                    relevant_chunk_ids=(f"{document_id}-v1-c000",),
                )
            )
    assert policy_counter == 40

    # 40 multi-turn resolved queries (prior condition + current turn).
    for i in range(40):
        sku = holdout[(i * 11) % len(holdout)]
        usage = sku.attributes["usage"]
        budget = sku.price_minor + (i % 2) * 15000
        memory = sku.memory_gb
        relevant = tuple(
            p.sku_id
            for p in holdout
            if p.attributes["usage"] == usage
            and p.price_minor <= budget
            and p.memory_gb >= memory
        )
        prior = f"{USAGE_LABELS[usage]}笔记本，预算{budget // 100}元以内"
        current = f"内存至少 {memory}GB"
        queries.append(
            EvalQuery(
                query_id=f"multi-{i + 1:03d}",
                query_type="multi_turn",
                split="holdout",
                family=sku.family,
                text=f"{USAGE_LABELS[usage]} 预算{budget // 100}元 内存至少{memory}GB 轻薄本",
                filters={
                    "category": "laptop",
                    "max_price_minor": budget,
                    "memory_min_gb": memory,
                    "in_stock_only": True,
                },
                relevant_skus=relevant,
                turns=(prior, current),
            )
        )

    counts = {query_type: 0 for query_type in QUERY_TYPES}
    for query in queries:
        counts[query.query_type] += 1
    if len(queries) != 200 or any(
        counts[query_type] != QUERIES_PER_TYPE for query_type in QUERY_TYPES
    ):
        raise RuntimeError(f"fixed evaluation dataset invariant broken: {counts}")
    if any(q.query_type != "policy" and not q.relevant_skus for q in queries):
        raise RuntimeError("every product query requires relevance labels")
    if any(q.query_type == "policy" and not q.relevant_chunk_ids for q in queries):
        raise RuntimeError("every policy query requires a relevant chunk")
    return tuple(queries)


def _build_graph_relations(
    products: tuple[EvalProductSpec, ...],
) -> tuple[EvalGraphRelation, ...]:
    relations: list[EvalGraphRelation] = []
    for product in _holdout_products(products):
        for standard_ref, _label, _key in STANDARDS:
            relations.append(
                EvalGraphRelation(
                    left_ref=product.sku_id,
                    right_ref=standard_ref,
                    status=relation_status(standard_ref),
                    approved=True,
                )
            )
    return tuple(relations)


def fixed_eval_dataset() -> EvalDataset:
    products = _build_products()
    docs = tuple(
        EvalKnowledgeDoc(document_id=doc_id, title=title, content=content, split=split)
        for doc_id, title, content, split in POLICY_DOCS
    )
    queries = _build_queries(products)
    relations = _build_graph_relations(products)
    payload = {
        "products": [asdict(item) for item in products],
        "knowledge_docs": [asdict(item) for item in docs],
        "graph_relations": [asdict(item) for item in relations],
        "queries": [asdict(item) for item in queries],
    }
    digest = hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    return EvalDataset(
        products=products,
        knowledge_docs=docs,
        graph_relations=relations,
        queries=queries,
        digest=digest,
    )
