import { describe, expect, it } from "vitest";

import {
  formatMinorAmount,
  parseBatchSnapshot,
  parseProductItem,
  parseProductItems,
  parseProductsEvent,
} from "../src/services/chatTypes";
import { SseDecoder, readSseEvents } from "../src/services/sse";

const encoder = new TextEncoder();
const BATCH = "11111111-1111-4111-8111-111111111111";

function frame(event: string, data: unknown, id = 1): string {
  return `id: ${id}\nevent: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
}

function validItem(overrides: Record<string, unknown> = {}) {
  return {
    position: 1,
    sku_id: "P01",
    title: "甲店 P01 16GB 编程本",
    price_minor: 549900,
    currency: "CNY",
    memory_gb: 16,
    source: "catalog",
    ...overrides,
  };
}

describe("incremental SSE decoder", () => {
  it("decodes Chinese events split across every UTF-8 byte boundary", () => {
    const decoder = new SseDecoder();
    const events: ReturnType<SseDecoder["push"]> = [];
    const raw = encoder.encode(
      frame("products", {
        batch_id: BATCH,
        items: [validItem(), validItem({ position: 2, sku_id: "P02", price_minor: 579900 })],
      }),
    );
    for (const byte of raw) {
      events.push(...decoder.push(new Uint8Array([byte])));
    }
    events.push(...decoder.finish());
    expect(events).toHaveLength(1);
    expect(events[0]?.id).toBe("1");
    expect(events[0]?.event).toBe("products");
    expect(JSON.parse(events[0]!.data).items[0].title).toBe("甲店 P01 16GB 编程本");
    expect(JSON.parse(events[0]!.data).items[1].price_minor).toBe(579900);
  });

  it("handles CRLF split across chunks, multiple events, comments and multi-line data", () => {
    const decoder = new SseDecoder();
    const events: ReturnType<SseDecoder["push"]> = [];
    const raw =
      ": heartbeat\r\n\r\n" +
      "id: 1\r\nevent: start\r\ndata: {\"run_id\":\"r1\"}\r\n\r\n" +
      "id: 2\r\nevent: message\r\ndata: line-one\r\ndata: line-two\r\n\r\n";
    const bytes = encoder.encode(raw);
    for (let index = 0; index < bytes.length; index += 3) {
      events.push(...decoder.push(bytes.slice(index, index + 3)));
    }
    events.push(...decoder.finish());
    expect(events.map((event) => event.event)).toEqual(["start", "message"]);
    expect(events[0]?.data).toBe('{"run_id":"r1"}');
    expect(events[1]?.data).toBe("line-one\nline-two");
    expect(events[1]?.id).toBe("2");
  });

  it("never dispatches a half products event and discards unterminated trailers", () => {
    const decoder = new SseDecoder();
    const full = frame("products", {
      batch_id: BATCH,
      message_seq: 2,
      items: [validItem()],
    });
    const splitAt = full.indexOf("编程本") + 4; // inside the data line, mid-JSON string
    expect(decoder.push(encoder.encode(full.slice(0, splitAt)))).toEqual([]);
    const events = decoder.push(encoder.encode(full.slice(splitAt)));
    expect(events).toHaveLength(1);
    expect(events[0]?.event).toBe("products");
    expect(JSON.parse(events[0]!.data).batch_id).toBe(BATCH);

    // At EOF a half-received event is discarded rather than exposed.
    const trailing = new SseDecoder();
    expect(trailing.push(encoder.encode(full.slice(0, splitAt)))).toEqual([]);
    expect(trailing.finish()).toEqual([]);
  });

  it("exposes parsed events from a ReadableStream split by arbitrary chunks", async () => {
    const payload =
      frame("start", { run_id: "r-1", conversation_id: "c-1" }, 1) +
      frame("products", { batch_id: BATCH, message_seq: 2, items: [validItem()] }, 2) +
      frame("done", { run_id: "r-1", status: "completed" }, 3);
    const bytes = encoder.encode(payload);
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        for (let index = 0; index < bytes.length; index += 7) {
          controller.enqueue(bytes.slice(index, index + 7));
        }
        controller.close();
      },
    });
    const events: Array<{ id: string | null; event: string; data: string }> = [];
    for await (const event of readSseEvents(stream)) {
      events.push(event);
    }
    expect(events.map((event) => event.event)).toEqual(["start", "products", "done"]);
    expect(events.map((event) => event.id)).toEqual(["1", "2", "3"]);
    expect(JSON.parse(events[1]!.data).items[0].sku_id).toBe("P01");
  });
});

describe("strict product/snapshot validation", () => {
  it("accepts integer minor prices and a three-letter uppercase currency only", () => {
    expect(parseProductItem(validItem())).toEqual(validItem());
    for (const bad of [
      validItem({ price_minor: 5499.5 }),
      validItem({ price_minor: "549900" }),
      validItem({ price_minor: 0 }),
      validItem({ price_minor: -1 }),
      validItem({ price_minor: 2_000_000_001 }),
      validItem({ currency: "cny" }),
      validItem({ currency: "CN" }),
      validItem({ position: 0 }),
      validItem({ position: 1.5 }),
      validItem({ sku_id: "" }),
      validItem({ title: "   " }),
      validItem({ memory_gb: -1 }),
      validItem({ memory_gb: 1.5 }),
      validItem({ source: "" }),
    ]) {
      expect(parseProductItem(bad), JSON.stringify(bad)).toBeNull();
    }
    expect(parseProductItems([])).toEqual([]);
    expect(
      parseProductItems([validItem(), validItem({ position: 1, sku_id: "P02" })]),
    ).toBeNull();
    expect(parseProductItems([validItem(), validItem()])).toBeNull();
  });

  it("rejects malformed products events before any price reaches the UI", () => {
    const valid = {
      batch_id: BATCH,
      message_seq: 2,
      items: [validItem()],
      degraded: false,
    };
    const parsed = parseProductsEvent(valid);
    expect(parsed?.batchId).toBe(BATCH);
    expect(parsed?.items).toHaveLength(1);
    expect(parsed?.messageSeq).toBe(2);
    expect(parseProductsEvent({ ...valid, batch_id: "not-a-batch" })).toBeNull();
    expect(parseProductsEvent({ ...valid, items: [] })).toBeNull();
    expect(
      parseProductsEvent({ ...valid, items: [validItem({ price_minor: 5799.5 })] }),
    ).toBeNull();
    expect(parseProductsEvent({ ...valid, items: [validItem({ currency: "rmb" })] })).toBeNull();
    expect(parseProductsEvent({ ...valid, message_seq: 0 })).toBeNull();
  });

  it("validates committed history snapshots and formats minor amounts", () => {
    const snapshot = parseBatchSnapshot({
      batch_id: BATCH,
      items: [validItem()],
      goal_id: null,
      degraded: false,
      message_seq: 2,
      historical: true,
    });
    expect(snapshot?.batch_id).toBe(BATCH);
    expect(snapshot?.historical).toBe(true);
    expect(parseBatchSnapshot({ batch_id: BATCH, items: [validItem({ price_minor: 1.2 })] })).toBeNull();
    expect(parseBatchSnapshot({ batch_id: BATCH, items: [] })).toBeNull();
    expect(formatMinorAmount(549900, "CNY")).toBe("¥5,499.00");
    expect(formatMinorAmount(579900, "CNY")).toBe("¥5,799.00");
    expect(formatMinorAmount(100009, "CNY")).toBe("¥1,000.09");
    expect(formatMinorAmount(399900, "USD")).toBe("USD 3,999.00");
  });
});
