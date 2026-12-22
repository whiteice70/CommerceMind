from __future__ import annotations

from uuid import uuid4

import pytest

from app.commerce.product_cache import (
    _valid_static_payload,
    build_product_static_key,
)


def test_product_static_key_includes_tenant_sku_version_and_hashes_scope():
    tenant = uuid4()
    key_v1 = build_product_static_key(env="test", tenant_id=tenant, sku_id="SKU-1", version=1)
    key_v2 = build_product_static_key(env="test", tenant_id=tenant, sku_id="SKU-1", version=2)
    assert key_v1 != key_v2
    assert key_v1.startswith(f"cm:v1:test:{tenant}:product_static_detail:1:")
    assert "SKU-1" not in key_v1
    assert "price" not in key_v1


def test_static_payload_validation_rejects_missing_extra_and_wrong_version():
    good = {
        "version": 3, "sku_id": "SKU-1", "title": "T", "category": "laptop",
        "currency": "CNY", "memory_gb": 16, "attributes": {"ram": "16GB"},
    }
    assert _valid_static_payload(good, expected_version=3, sku_id="SKU-1") is True
    assert _valid_static_payload({**good, "version": 2}, expected_version=3, sku_id="SKU-1") is False
    assert _valid_static_payload({**good, "price_minor": 1}, expected_version=3, sku_id="SKU-1") is False
    assert _valid_static_payload({**good, "attributes": []}, expected_version=3, sku_id="SKU-1") is False
    assert _valid_static_payload(None, expected_version=3, sku_id="SKU-1") is False
