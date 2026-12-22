from __future__ import annotations

import pytest

from app.core.config import Settings
from app.search import (
    ElasticProductSearch,
    build_index_mapping,
    build_search_query,
    extract_model_hint,
    normalize_model,
)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("X1 Carbon 轻薄本", "x1 carbon"),
        ("想买 ThinkPad X1 Carbon 笔记本", "thinkpad x1 carbon"),
        ("S14-A 编程本", "s14-a"),
        ("预算6000 轻薄本 16GB", None),
        ("16GB 1TB 游戏本", None),
        ("有没有好用的商务本", None),
    ],
)
def test_model_hint_is_extracted_without_rewriting(query, expected):
    assert extract_model_hint(query) == expected


def test_model_normalization_validates_and_collapses_whitespace():
    assert normalize_model("  X1   Carbon ") == "x1 carbon"
    for bad in ("", "   ", "x" * 81, "a\x00b", 123):
        with pytest.raises(ValueError):
            normalize_model(bad)


def test_query_filters_tenant_hard_conditions_and_exact_model_boost():
    query = build_search_query(
        tenant_id="tenant-a", query="X1 Carbon 商务本", model_hint="x1 carbon",
        category="laptop", max_price_minor=600000, memory_min_gb=16,
        in_stock_only=True, size=30,
    )
    assert query["size"] == 30
    bool_q = query["query"]["bool"]
    filters = bool_q["filter"]
    assert {"term": {"tenant_id": "tenant-a"}} in filters
    assert {"term": {"category": "laptop"}} in filters
    assert {"range": {"price_minor": {"lte": 600000}}} in filters
    assert {"range": {"memory_gb": {"gte": 16}}} in filters
    should = bool_q["must"][0]["bool"]["should"]
    assert any(
        clause.get("term", {}).get("model", {}).get("value") == "x1 carbon"
        for clause in should
    )


def test_mapping_is_strict_and_search_settings_reject_admin_and_bad_index():
    mapping = build_index_mapping()
    assert mapping["mappings"]["dynamic"] == "strict"
    assert mapping["mappings"]["properties"]["model"]["type"] == "keyword"
    assert mapping["mappings"]["properties"]["price_minor"]["type"] == "long"
    with pytest.raises(ValueError):
        Settings(es_app_user="elastic")
    with pytest.raises(ValueError):
        Settings(search_index="products")
    with pytest.raises(ValueError):
        ElasticProductSearch(es_url="http://127.0.0.1:9200", username="elastic", password="x")
