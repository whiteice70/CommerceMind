import { ApiError } from "@commercemind/http-client";
import { describe, expect, it, vi } from "vitest";

import { streamChatTurn } from "../src/services/chatApi";

const encoder = new TextEncoder();
const BATCH = "11111111-1111-4111-8111-111111111111";
const REQUEST = {
  conversation_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  client_message_id: "m-1",
  text: "6000 以内，写 Python",
  reference_batch_id: null,
};

function sse(event: string, data: unknown, id = 1): string {
  return `id: ${id}\nevent: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
}

function streamResponse(chunks: Uint8Array[], status = 200, contentType = "text/event-stream; charset=utf-8") {
  let index = 0;
  const body = new ReadableStream<Uint8Array>({
    pull(controller) {
      if (index >= chunks.length) {
        controller.close();
        return;
      }
      controller.enqueue(chunks[index]!);
      index += 1;
    },
  });
  return new Response(body, { status, headers: { "content-type": contentType } });
}

describe("streamChatTurn fetch contract", () => {
  it("sends POST with bearer, JSON body and SSE Accept, and decodes split Chinese frames", async () => {
    const payload =
      sse("start", { run_id: "r-1", conversation_id: REQUEST.conversation_id }, 1) +
      sse("status", { stage: "checking_products" }, 2) +
      sse("products", { batch_id: BATCH, items: [{ position: 1, sku_id: "P01", title: "甲店编程本", price_minor: 549900, currency: "CNY", memory_gb: 16, source: "catalog" }] }, 3) +
      sse("done", { run_id: "r-1", status: "completed" }, 4);
    const bytes = encoder.encode(payload);
    const chunks: Uint8Array[] = [];
    for (let index = 0; index < bytes.length; index += 11) {
      chunks.push(bytes.slice(index, index + 11));
    }
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const response = streamResponse(chunks);
      expect(init?.method).toBe("POST");
      expect(init?.credentials).toBe("same-origin");
      expect(init?.headers).toEqual({
        Authorization: "Bearer token-a",
        "Content-Type": "application/json",
        Accept: "text/event-stream",
      });
      expect(JSON.parse(String(init?.body))).toEqual(REQUEST);
      return response;
    });
    const events: string[] = [];
    const result = await streamChatTurn("token-a", REQUEST, {
      onEvent: (event) => events.push(event.event),
    }, fetchMock as unknown as typeof fetch);

    expect(result).toEqual({
      kind: "stream",
      terminal: "done",
      runId: "r-1",
      done: { run_id: "r-1", status: "completed" },
    });
    expect(events).toEqual(["start", "status", "products", "done"]);
    expect(fetchMock).toHaveBeenCalledWith("/api/v1/chat/stream", expect.any(Object));
  });

  it("returns a running handle for 202 JSON duplicate and a snapshot for 200 JSON replay", async () => {
    const running = await streamChatTurn("token-a", REQUEST, {}, (async () =>
      new Response(
        JSON.stringify({
          conversation_id: REQUEST.conversation_id,
          run_id: "r-2",
          status: "running",
          duplicate: true,
        }),
        { status: 202, headers: { "content-type": "application/json" } },
      )) as unknown as typeof fetch);
    expect(running).toEqual({
      kind: "running",
      runId: "r-2",
      conversationId: REQUEST.conversation_id,
    });

    const snapshot = await streamChatTurn("token-a", REQUEST, {}, (async () =>
      new Response(
        JSON.stringify({
          run_id: "r-2",
          conversation_id: REQUEST.conversation_id,
          status: "completed",
          duplicate: true,
          snapshot: { batch_id: BATCH },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )) as unknown as typeof fetch);
    expect(snapshot).toEqual({
      kind: "snapshot",
      runId: "r-2",
      conversationId: REQUEST.conversation_id,
      snapshot: { batch_id: BATCH },
    });
  });

  it("normalizes 409 and hides upstream 5xx messages while keeping request_id", async () => {
    const conflict = streamChatTurn("token-a", REQUEST, {}, (async () =>
      new Response(
        JSON.stringify({
          error: {
            code: "CLIENT_MESSAGE_CONFLICT",
            message: "消息号已用于不同内容",
            request_id: "req-409",
            retryable: false,
          },
        }),
        { status: 409, headers: { "content-type": "application/json" } },
      )) as unknown as typeof fetch).catch((error: unknown) => error);
    const conflictError = await conflict;
    expect(conflictError).toBeInstanceOf(ApiError);
    expect((conflictError as ApiError).code).toBe("CLIENT_MESSAGE_CONFLICT");
    expect((conflictError as ApiError).requestId).toBe("req-409");
    expect((conflictError as ApiError).status).toBe(409);

    const upstream = streamChatTurn("token-a", REQUEST, {}, (async () =>
      new Response(
        JSON.stringify({
          error: {
            code: "TURN_EXECUTION_FAILED",
            message: "psycopg pool timeout at /srv/internal.py:42",
            request_id: "req-503",
            retryable: true,
          },
        }),
        { status: 503, headers: { "content-type": "application/json" } },
      )) as unknown as typeof fetch).catch((error: unknown) => error);
    const upstreamError = await upstream;
    expect(upstreamError).toBeInstanceOf(ApiError);
    expect((upstreamError as ApiError).message).toBe("服务暂时不可用，请稍后重试");
    expect((upstreamError as ApiError).message).not.toContain("psycopg");
    expect((upstreamError as ApiError).requestId).toBe("req-503");
    expect((upstreamError as ApiError).retryable).toBe(true);
  });

  it("reports interrupted EOF with the known run_id when done never arrives", async () => {
    const chunks = [
      encoder.encode(sse("start", { run_id: "r-9", conversation_id: "c-1" }, 1)),
      encoder.encode(sse("products", { batch_id: BATCH, items: [] }, 2).slice(0, 40)),
    ];
    const result = await streamChatTurn("token-a", REQUEST, {}, (async () =>
      streamResponse(chunks)) as unknown as typeof fetch);
    expect(result).toEqual({
      kind: "interrupted",
      runId: "r-9",
      reason: "eof",
    });
  });

  it("returns interrupted on network failure and REQUEST_CANCELED on abort", async () => {
    const network = await streamChatTurn("token-a", REQUEST, {}, (async () => {
      throw new TypeError("network down");
    }) as unknown as typeof fetch);
    expect(network).toEqual({ kind: "interrupted", runId: null, reason: "network" });

    const controller = new AbortController();
    controller.abort();
    const aborted = streamChatTurn(
      "token-a",
      REQUEST,
      { signal: controller.signal },
      (async () => {
        throw new DOMException("aborted", "AbortError");
      }) as unknown as typeof fetch,
    ).catch((error: unknown) => error);
    const abortedError = await aborted;
    expect(abortedError).toBeInstanceOf(ApiError);
    expect((abortedError as ApiError).code).toBe("REQUEST_CANCELED");
  });

  it("treats a malformed complete event JSON as a protocol interruption", async () => {
    const chunks = [
      encoder.encode(`id: 1\nevent: start\ndata: {"run_id":"r-3"}\n\n`),
      encoder.encode(`id: 2\nevent: products\ndata: {broken-json}\n\n`),
    ];
    const result = await streamChatTurn("token-a", REQUEST, {}, (async () =>
      streamResponse(chunks)) as unknown as typeof fetch);
    expect(result).toEqual({ kind: "interrupted", runId: "r-3", reason: "protocol" });
  });
});
