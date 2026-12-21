from __future__ import annotations

from decimal import Decimal

import pytest

from app.commerce import (
    CatalogAccessDeniedError,
    CatalogError,
    InsufficientStockError,
    MoneyFormatError,
    ProductInputError,
    ProductNotFoundError,
    ProductUnavailableError,
    build_product_input,
    coerce_product_input,
    minor_to_yuan_text,
    normalize_currency,
    yuan_to_minor,
)
from app.commerce.seed import SMOKE_PRODUCT_SPECS, build_smoke_products


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("5499", 549900),
        ("5499.00", 549900),
        ("5799", 579900),
        ("0.01", 1),
        ("0.1", 10),
        ("0.10", 10),
        (" 6299.5 ", 629950),
        (5499, 549900),
        (0, 0),
        ("0", 0),
        (Decimal("5499.00"), 549900),
        (Decimal("0.05"), 5),
        ("20000000.00", 2_000_000_000),
    ],
)
def test_yuan_to_minor_uses_exact_integer_minor_units(value, expected):
    assert yuan_to_minor(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "5499.999",
        "5499.000",
        "-1",
        "-0.01",
        "1e3",
        "NaN",
        "Infinity",
        "5499元",
        "05499",
        "",
        "   ",
        5499.0,
        Decimal("1.005"),
        Decimal("NaN"),
        True,
        None,
        [],
    ],
)
def test_yuan_to_minor_rejects_inexact_or_invalid_values(value):
    with pytest.raises(MoneyFormatError):
        yuan_to_minor(value)


def test_yuan_to_minor_rejects_overflow_and_bad_currency():
    with pytest.raises(MoneyFormatError):
        yuan_to_minor("20000000.01")
    with pytest.raises(MoneyFormatError):
        yuan_to_minor("10", currency="cny")
    with pytest.raises(MoneyFormatError):
        yuan_to_minor("10", currency="CN")
    with pytest.raises(MoneyFormatError):
        yuan_to_minor("10", currency="CNY1")


def test_currency_and_minor_rendering():
    assert normalize_currency("CNY") == "CNY"
    assert normalize_currency("USD") == "USD"
    for bad in ("cny", "CN", "CNYY", "", None, 123):
        with pytest.raises(MoneyFormatError):
            normalize_currency(bad)
    assert minor_to_yuan_text(549900) == "5499.00"
    assert minor_to_yuan_text(1) == "0.01"
    with pytest.raises(MoneyFormatError):
        minor_to_yuan_text(-1)
    with pytest.raises(MoneyFormatError):
        minor_to_yuan_text(True)


def _valid_product_kwargs(**overrides):
    values = {
        "sku_id": "P01",
        "title": "合成商品",
        "category": "laptop",
        "price_minor": 549900,
        "currency": "CNY",
        "memory_gb": 16,
        "attributes": {"usage": ["programming"]},
        "stock_qty": 5,
        "status": "active",
    }
    values.update(overrides)
    return values


def test_build_product_input_normalizes_defaults():
    product = build_product_input(
        sku_id="P01",
        title="  合成商品  ",
        category="laptop",
        price_minor=549900,
    )
    assert product.sku_id == "P01"
    assert product.title == "合成商品"
    assert product.currency == "CNY"
    assert product.memory_gb is None
    assert product.attributes == {}
    assert product.stock_qty == 0
    assert product.status == "active"
    assert product.price_minor == 549900


def test_build_product_input_accepts_valid_full_row():
    product = build_product_input(**_valid_product_kwargs())
    assert product.memory_gb == 16
    assert product.attributes == {"usage": ["programming"]}
    assert product.stock_qty == 5
    assert coerce_product_input(product) is product


@pytest.mark.parametrize(
    "overrides",
    [
        {"sku_id": ""},
        {"sku_id": " bad"},
        {"sku_id": "with space"},
        {"sku_id": "x" * 65},
        {"sku_id": "a/b"},
        {"title": ""},
        {"title": "   "},
        {"title": "x" * 201},
        {"title": "bad\x00title"},
        {"title": None},
        {"category": "Laptop"},
        {"category": "x"},
        {"category": "laptop space"},
        {"category": "笔记本"},
        {"price_minor": 0},
        {"price_minor": -1},
        {"price_minor": 549900.0},
        {"price_minor": True},
        {"price_minor": "549900"},
        {"price_minor": 2_000_000_001},
        {"currency": "cny"},
        {"currency": "CN"},
        {"memory_gb": -1},
        {"memory_gb": True},
        {"memory_gb": "16"},
        {"stock_qty": -1},
        {"stock_qty": True},
        {"stock_qty": 1_000_001},
        {"stock_qty": 1.5},
        {"status": "deleted"},
        {"status": None},
        {"attributes": []},
        {"attributes": "str"},
        {"attributes": {"bad": object()}},
        {"attributes": {"bad": float("nan")}},
    ],
)
def test_build_product_input_rejects_invalid_fields(overrides):
    with pytest.raises(ProductInputError):
        build_product_input(**_valid_product_kwargs(**overrides))


def test_build_product_input_rejects_too_large_attributes():
    with pytest.raises(ProductInputError):
        build_product_input(
            **_valid_product_kwargs(attributes={"blob": "x" * 20_001})
        )


def test_coerce_product_input_rejects_unknown_keys_and_wrong_types():
    row = _valid_product_kwargs()
    product = coerce_product_input(row)
    assert product.sku_id == "P01"
    with pytest.raises(ProductInputError):
        coerce_product_input({**row, "unexpected": 1})
    for bad in (None, "P01", 123, ["P01"]):
        with pytest.raises(ProductInputError):
            coerce_product_input(bad)


def test_smoke_dataset_matches_design_section_9_and_minor_units():
    products = build_smoke_products()
    assert set(products) == {"shop-a", "shop-b"}
    store_a = {item.sku_id: item for item in products["shop-a"]}
    store_b = {item.sku_id: item for item in products["shop-b"]}
    assert list(store_a) == ["P01", "P02", "P03"]
    assert store_a["P01"].price_minor == 549900
    assert store_a["P01"].memory_gb == 16
    assert store_a["P02"].price_minor == 579900
    assert store_a["P02"].memory_gb == 32
    assert store_a["P03"].price_minor == 629900
    assert store_a["P03"].memory_gb == 32
    assert list(store_b) == ["P01"]
    assert store_b["P01"].price_minor == 399900
    assert store_b["P01"].memory_gb == 32
    assert all(item.currency == "CNY" for item in (*store_a.values(), *store_b.values()))
    assert all(item.category == "laptop" for item in (*store_a.values(), *store_b.values()))
    assert all(item.stock_qty > 0 for item in (*store_a.values(), *store_b.values()))
    assert len(SMOKE_PRODUCT_SPECS["shop-a"]) == 3
    assert len(SMOKE_PRODUCT_SPECS["shop-b"]) == 1


def test_catalog_error_codes_are_stable():
    assert CatalogError().code == "CATALOG_ERROR"
    assert ProductInputError().http_status == 422
    assert CatalogAccessDeniedError().http_status == 403
    assert ProductNotFoundError().http_status == 404
    assert ProductUnavailableError().code == "PRODUCT_UNAVAILABLE"
    assert InsufficientStockError().code == "INSUFFICIENT_STOCK"
