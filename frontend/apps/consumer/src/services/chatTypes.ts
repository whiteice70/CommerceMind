export interface ProductItem {
  position: number;
  sku_id: string;
  title: string;
  price_minor: number;
  currency: string;
  memory_gb: number | null;
  source: string;
}

export interface BatchSnapshot {
  batch_id: string;
  items: ProductItem[];
  goal_id: string | null;
  degraded: boolean;
  message_id?: string | null;
  message_seq?: number | null;
  run_id?: string | null;
  historical: true;
}

export interface ChatMessage {
  id: string;
  seq: number;
  role: "user" | "assistant";
  content: string;
  run_id: string | null;
  created_at: string | null;
  client_message_id?: string | null;
  reference_batch_id?: string | null;
  snapshot: BatchSnapshot | null;
}

export interface BatchReference {
  batchId: string;
  items: ProductItem[];
  messageId: string | null;
  messageSeq: number | null;
  goalId: string | null;
  degraded: boolean;
}

export interface ChatStreamRequest {
  conversation_id: string;
  client_message_id: string;
  text: string;
  reference_batch_id: string | null;
}

const MAX_PRICE_MINOR = 2_000_000_000;
const SKU_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;
const CURRENCY_PATTERN = /^[A-Z]{3}$/;
const UUID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value);
}

export function isBatchId(value: unknown): value is string {
  return typeof value === "string" && UUID_PATTERN.test(value);
}

/**
 * Validate one product item before any price reaches the DOM.
 * Prices are integer minor units with an explicit three-letter currency.
 */
export function parseProductItem(value: unknown): ProductItem | null {
  if (!isRecord(value)) {
    return null;
  }
  const position = value.position;
  const sku = value.sku_id;
  const title = value.title;
  const price = value.price_minor;
  const currency = value.currency;
  const memory = value.memory_gb;
  const source = value.source ?? "catalog";
  if (!isInteger(position) || position < 1 || position > 50) {
    return null;
  }
  if (typeof sku !== "string" || !SKU_PATTERN.test(sku)) {
    return null;
  }
  if (typeof title !== "string" || title.trim().length === 0 || title.length > 200) {
    return null;
  }
  if (!isInteger(price) || price < 1 || price > MAX_PRICE_MINOR) {
    return null;
  }
  if (typeof currency !== "string" || !CURRENCY_PATTERN.test(currency)) {
    return null;
  }
  if (memory !== null && memory !== undefined) {
    if (!isInteger(memory) || memory < 0 || memory > 1_000_000) {
      return null;
    }
  }
  if (typeof source !== "string" || source.length === 0 || source.length > 64) {
    return null;
  }
  return {
    position,
    sku_id: sku,
    title,
    price_minor: price,
    currency,
    memory_gb: memory === undefined ? null : memory,
    source,
  };
}

export function parseProductItems(value: unknown): ProductItem[] | null {
  if (!Array.isArray(value) || value.length > 50) {
    return null;
  }
  const items: ProductItem[] = [];
  const positions = new Set<number>();
  for (const raw of value) {
    const item = parseProductItem(raw);
    if (item === null || positions.has(item.position)) {
      return null;
    }
    positions.add(item.position);
    items.push(item);
  }
  return items;
}

/** Validate a products SSE event payload. A malformed event yields null. */
export function parseProductsEvent(data: unknown): {
  batchId: string;
  items: ProductItem[];
  messageId: string | null;
  messageSeq: number | null;
  goalId: string | null;
  degraded: boolean;
} | null {
  if (!isRecord(data) || !isBatchId(data.batch_id)) {
    return null;
  }
  const items = parseProductItems(data.items);
  if (items === null || items.length === 0) {
    return null;
  }
  const messageSeq = data.message_seq;
  if (messageSeq !== null && messageSeq !== undefined && (!isInteger(messageSeq) || messageSeq < 1)) {
    return null;
  }
  return {
    batchId: data.batch_id,
    items,
    messageId: typeof data.message_id === "string" ? data.message_id : null,
    messageSeq: isInteger(messageSeq) ? messageSeq : null,
    goalId: typeof data.goal_id === "string" ? data.goal_id : null,
    degraded: data.degraded === true,
  };
}

/** Validate a committed batch snapshot returned by history/run APIs. */
export function parseBatchSnapshot(value: unknown): BatchSnapshot | null {
  if (!isRecord(value) || !isBatchId(value.batch_id)) {
    return null;
  }
  const items = parseProductItems(value.items);
  if (items === null || items.length === 0) {
    return null;
  }
  const messageSeq = value.message_seq;
  if (messageSeq !== null && messageSeq !== undefined && (!isInteger(messageSeq) || messageSeq < 1)) {
    return null;
  }
  return {
    batch_id: value.batch_id,
    items,
    goal_id: typeof value.goal_id === "string" ? value.goal_id : null,
    degraded: value.degraded === true,
    message_id: typeof value.message_id === "string" ? value.message_id : null,
    message_seq: isInteger(messageSeq) ? messageSeq : null,
    run_id: typeof value.run_id === "string" ? value.run_id : null,
    historical: true,
  };
}

export function formatMinorAmount(priceMinor: number, currency: string): string {
  const major = Math.trunc(priceMinor / 100);
  const cents = String(Math.abs(priceMinor % 100)).padStart(2, "0");
  const majorText = String(major).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return `${currency === "CNY" ? "¥" : currency + " "}${majorText}.${cents}`;
}
