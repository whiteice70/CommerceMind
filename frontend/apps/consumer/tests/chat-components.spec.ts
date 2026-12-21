import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";

import ProductCard from "../src/components/ProductCard.vue";
import type { ProductItem } from "../src/services/chatTypes";

const BATCH = "11111111-1111-4111-8111-111111111111";

const ITEMS: ProductItem[] = [
  {
    position: 1,
    sku_id: "P01",
    title: "甲店 P01 16GB 编程本",
    price_minor: 549900,
    currency: "CNY",
    memory_gb: 16,
    source: "catalog",
  },
  {
    position: 2,
    sku_id: "P02",
    title: "甲店 P02 32GB 编程本",
    price_minor: 579900,
    currency: "CNY",
    memory_gb: 32,
    source: "catalog",
  },
];

describe("ProductCard", () => {
  it("renders integer minor prices as formatted historical snapshots in stable order", () => {
    const wrapper = mount(ProductCard, {
      props: { batchId: BATCH, items: ITEMS, messageSeq: 2 },
    });
    expect(wrapper.get('[data-testid="product-card"]').attributes("data-batch-id")).toBe(BATCH);
    expect(wrapper.get('[data-testid="historical-price-tag"]').text()).toContain("历史快照");
    expect(wrapper.text()).toContain("当时展示价");
    const rows = wrapper.findAll('[data-testid="product-item"]');
    expect(rows.map((row) => row.attributes("data-sku"))).toEqual(["P01", "P02"]);
    expect(rows.map((row) => row.attributes("data-price-minor"))).toEqual([
      "549900",
      "579900",
    ]);
    expect(rows.map((row) => row.get('[data-testid="product-price"]').text())).toEqual([
      "¥5,499.00",
      "¥5,799.00",
    ]);
    expect(wrapper.text()).toContain("16GB");
    expect(wrapper.text()).toContain("32GB");
  });

  it("emits the card's own batch id and ordinal when asking about an item", async () => {
    const wrapper = mount(ProductCard, {
      props: { batchId: BATCH, items: ITEMS },
    });
    await wrapper.get('[data-testid="ask-item-2"]').trigger("click");
    expect(wrapper.emitted("ask")).toEqual([[BATCH, 2]]);
  });
});
