import { ApiError } from "@commercemind/http-client";
import { createPinia, setActivePinia, type Pinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { nextTick } from "vue";

import type {
  ChatApi,
  ChatStreamResult,
  MessagesResponse,
  RunResponse,
} from "../src/services/chatApi";
import type { ProductItem } from "../src/services/chatTypes";
import { useAuthStore } from "../src/stores/auth";
import { useChatStore } from "../src/stores/chat";

const CONV = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const BATCH1 = "11111111-1111-4111-8111-111111111111";
const BATCH2 = "22222222-2222-4222-8222-222222222222";
const RUN1 = "33333333-3333-4333-8333-333333333333";
const PENDING_KEY = "cm.pending_turn.v1";

const STORE_A = {
  tenant_id: "t-a",
  slug: "shop-a",
  name: "甲店",
  role: "consumer",
};
const STORE_B = {
  tenant_id: "t-b",
  slug: "shop-b",
  name: "乙店",
  role: "consumer",
};

function item(overrides: Partial<ProductItem> = {}): ProductItem {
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

function snapshot(batchId: string, items: ProductItem[], messageSeq = 2) {
  return {
    batch_id: batchId,
    items,
    goal_id: null,
    degraded: false,
    message_id: `msg-${batchId}`,
    message_seq: messageSeq,
    run_id: RUN1,
    historical: true,
  };
}

function historyMessage(
  seq: number,
  role: "user" | "assistant",
  content: string,
  snap: ReturnType<typeof snapshot> | null = null,
) {
  return {
    id: `message-${seq}`,
    seq,
    role,
    content,
    run_id: RUN1,
    created_at: "2026-12-21T12:00:00Z",
    client_message_id: role === "user" ? "client-msg" : null,
    reference_batch_id: null,
    snapshot: snap,
  };
}

function history(...messages: ReturnType<typeof historyMessage>[]): MessagesResponse {
  return {
    conversation_id: CONV,
    messages,
    has_more: false,
    next_after_seq: messages.length,
  };
}

function makeApi() {
  const createConversation = vi.fn<ChatApi["createConversation"]>(
    async () => ({
      conversation_id: CONV,
      created_at: "2026-12-21T12:00:00Z",
    }),
  );
  const listMessages = vi.fn<ChatApi["listMessages"]>(async () => history());
  const getRun = vi.fn<ChatApi["getRun"]>(async () => {
    throw new Error("getRun not configured");
  });
  const streamTurn = vi.fn<ChatApi["streamTurn"]>(
    async (): Promise<ChatStreamResult> => ({
      kind: "interrupted",
      runId: null,
      reason: "network",
    }),
  );
  const api: ChatApi = {
    createConversation,
    listMessages,
    getRun,
    streamTurn,
  };
  return { api, createConversation, listMessages, getRun, streamTurn };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function authenticate(pinia: Pinia) {
  setActivePinia(pinia);
  const auth = useAuthStore();
  auth.$patch({
    status: "authenticated",
    user: {
      id: "u1",
      email: "buyer-a@example.test",
      display_name: "Alice",
    },
    stores: [STORE_A, STORE_B],
    activeTenant: STORE_A,
    sessionVersion: 1,
    accessToken: "token-a",
    csrfToken: "csrf-a",
    epoch: 2,
    loading: false,
    error: null,
  });
  return auth;
}

describe("chat store", () => {
  beforeEach(() => {
    sessionStorage.clear();
    setActivePinia(createPinia());
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("commits reply and batch only after done, and registers a batch only after render", async () => {
    authenticate(createPinia());
    const { api, listMessages, streamTurn } = makeApi();
    const assistantSnapshot = snapshot(BATCH1, [
      item(),
      item({ position: 2, sku_id: "P02", price_minor: 579900, memory_gb: 32 }),
    ]);
    const assistantHistory = history(
      historyMessage(1, "user", "6000 以内，写 Python"),
      historyMessage(2, "assistant", "推荐 P01、P02", assistantSnapshot),
    );
    listMessages.mockResolvedValue(assistantHistory);
    const pendingStream = deferred<ChatStreamResult>();
    streamTurn.mockImplementation(async (_token, _request, options) => {
      options?.onEvent?.({ id: 1, event: "start", data: { run_id: RUN1 } });
      options?.onEvent?.({ id: 2, event: "status", data: { stage: "checking_products" } });
      options?.onEvent?.({
        id: 3,
        event: "products",
        data: {
          run_id: RUN1,
          batch_id: BATCH1,
          message_seq: 2,
          items: assistantSnapshot.items,
        },
      });
      return pendingStream.promise;
    });
    const chat = useChatStore();

    const sendPromise = chat.sendMessage("6000 以内，写 Python", {
      api,
      clientMessageId: "m-1",
    });
    await vi.waitFor(() => expect(streamTurn).toHaveBeenCalledTimes(1));
    await nextTick();

    // Products event received, but no terminal done yet: nothing committed.
    expect(chat.streaming).toBe(true);
    expect(chat.messages).toEqual([]);
    expect(chat.pendingUserText).toBe("6000 以内，写 Python");
    expect(chat.batchRefs).toEqual({});
    expect(chat.latestBatchId).toBeNull();
    expect(chat.pendingTurn?.runId).toBe(RUN1);
    const request = streamTurn.mock.calls[0]![1];
    expect(request).toEqual({
      conversation_id: CONV,
      client_message_id: "m-1",
      text: "6000 以内，写 Python",
      reference_batch_id: null,
    });
    expect(Object.keys(request).sort()).toEqual([
      "client_message_id",
      "conversation_id",
      "reference_batch_id",
      "text",
    ]);
    expect(sessionStorage.getItem(PENDING_KEY)).toContain('"m-1"');

    pendingStream.resolve({
      kind: "stream",
      terminal: "done",
      runId: RUN1,
      done: { status: "completed" },
    });
    await sendPromise;

    expect(listMessages).toHaveBeenCalledTimes(1);
    expect(chat.stage).toBe("completed");
    expect(chat.streaming).toBe(false);
    expect(chat.pendingTurn).toBeNull();
    expect(chat.pendingUserText).toBeNull();
    expect(sessionStorage.getItem(PENDING_KEY)).toBeNull();
    expect(chat.messages.map((m) => m.role)).toEqual(["user", "assistant"]);
    // The card has not been observed in the DOM yet, so no reference exists.
    expect(chat.batchRefs).toEqual({});
    expect(chat.latestBatchId).toBeNull();

    chat.registerRenderedBatches([BATCH1]);
    expect(chat.latestBatchId).toBe(BATCH1);
    expect(chat.batchRefs[BATCH1]?.items.map((i) => i.sku_id)).toEqual([
      "P01",
      "P02",
    ]);
    expect(chat.batchRefs[BATCH1]?.messageSeq).toBe(2);
  });

  it("registers only rendered batches, tracks latest per tab, and explicit card ask keeps its batch", async () => {
    authenticate(createPinia());
    const { api, listMessages, streamTurn } = makeApi();
    const historyWithTwo = history(
      historyMessage(1, "user", "第一批"),
      historyMessage(2, "assistant", "第一批结果", snapshot(BATCH1, [item()], 2)),
      historyMessage(3, "user", "第二批"),
      historyMessage(
        4,
        "assistant",
        "第二批结果",
        snapshot(BATCH2, [item({ sku_id: "P02", price_minor: 579900, memory_gb: 32 })], 4),
      ),
    );
    listMessages.mockResolvedValue(historyWithTwo);
    streamTurn.mockResolvedValueOnce({
      kind: "snapshot",
      runId: RUN1,
      conversationId: CONV,
      snapshot: snapshot(BATCH2, [item()], 6),
    });
    const chat = useChatStore();

    await chat.openConversation(CONV, api);
    expect(chat.messages).toHaveLength(4);
    expect(chat.batchRefs).toEqual({});
    chat.registerRenderedBatches([]);
    expect(chat.latestBatchId).toBeNull();
    chat.registerRenderedBatches([BATCH1]);
    expect(chat.latestBatchId).toBe(BATCH1);
    expect(Object.keys(chat.batchRefs)).toEqual([BATCH1]);
    chat.registerRenderedBatches([BATCH1, BATCH2]);
    expect(chat.latestBatchId).toBe(BATCH2);

    await chat.askFromCard(BATCH1, 2, api);
    expect(streamTurn).toHaveBeenCalledTimes(1);
    const request = streamTurn.mock.calls[0]![1];
    expect(request.text).toBe("第2款是什么");
    expect(request.reference_batch_id).toBe(BATCH1);

    // A malformed render removes stale references instead of keeping old ones.
    chat.registerRenderedBatches([]);
    expect(chat.latestBatchId).toBeNull();
    expect(chat.batchRefs).toEqual({});
  });

  it("keeps latest batch references independent per tab", async () => {
    const pinia1 = createPinia();
    const pinia2 = createPinia();
    const tabHistory = history(
      historyMessage(1, "user", "排序 A"),
      historyMessage(2, "assistant", "排序 A 结果", snapshot(BATCH1, [item()], 2)),
      historyMessage(3, "user", "排序 B"),
      historyMessage(
        4,
        "assistant",
        "排序 B 结果",
        snapshot(BATCH2, [item({ sku_id: "P02", price_minor: 579900, memory_gb: 32 })], 4),
      ),
    );

    authenticate(pinia1);
    const api1 = makeApi();
    api1.listMessages.mockResolvedValue(tabHistory);
    api1.streamTurn.mockResolvedValue({
      kind: "snapshot",
      runId: RUN1,
      conversationId: CONV,
      snapshot: snapshot(BATCH2, [item()], 6),
    });
    const chat1 = useChatStore();
    await chat1.openConversation(CONV, api1.api);
    chat1.registerRenderedBatches([BATCH1]);

    authenticate(pinia2);
    const api2 = makeApi();
    api2.listMessages.mockResolvedValue(tabHistory);
    api2.streamTurn.mockResolvedValue({
      kind: "snapshot",
      runId: RUN1,
      conversationId: CONV,
      snapshot: snapshot(BATCH2, [item()], 6),
    });
    const chat2 = useChatStore();
    await chat2.openConversation(CONV, api2.api);
    chat2.registerRenderedBatches([BATCH1, BATCH2]);

    expect(chat1.latestBatchId).toBe(BATCH1);
    expect(chat2.latestBatchId).toBe(BATCH2);

    setActivePinia(pinia1);
    await chat1.sendMessage("第二款是什么", { api: api1.api, clientMessageId: "tab1-m" });
    setActivePinia(pinia2);
    await chat2.sendMessage("第二款是什么", { api: api2.api, clientMessageId: "tab2-m" });

    expect(api1.streamTurn.mock.calls[0]![1].reference_batch_id).toBe(BATCH1);
    expect(api2.streamTurn.mock.calls[0]![1].reference_batch_id).toBe(BATCH2);
    expect(api1.streamTurn.mock.calls[0]![1].conversation_id).toBe(CONV);
    expect(api2.streamTurn.mock.calls[0]![1].conversation_id).toBe(CONV);
  });

  it("retries an interrupted turn with the exact same client_message_id and renders once", async () => {
    authenticate(createPinia());
    const { api, listMessages, streamTurn } = makeApi();
    streamTurn
      .mockResolvedValueOnce({ kind: "interrupted", runId: null, reason: "network" })
      .mockResolvedValueOnce({
        kind: "stream",
        terminal: "done",
        runId: RUN1,
        done: { status: "completed" },
      });
    listMessages.mockResolvedValue(
      history(
        historyMessage(1, "user", "6000 以内，写 Python"),
        historyMessage(2, "assistant", "推荐 P01、P02", snapshot(BATCH1, [item()])),
      ),
    );
    const chat = useChatStore();

    await chat.sendMessage("6000 以内，写 Python", {
      api,
      clientMessageId: "m-retry",
    });
    expect(chat.streaming).toBe(false);
    expect(chat.interrupted).toBe(true);
    expect(chat.pendingTurn?.clientMessageId).toBe("m-retry");
    expect(chat.pendingUserText).toBe("6000 以内，写 Python");
    expect(chat.messages).toEqual([]);
    expect(sessionStorage.getItem(PENDING_KEY)).toContain("m-retry");
    expect(streamTurn).toHaveBeenCalledTimes(1);

    await chat.resumePending(api);
    expect(streamTurn).toHaveBeenCalledTimes(2);
    expect(streamTurn.mock.calls[1]![1].client_message_id).toBe("m-retry");
    expect(streamTurn.mock.calls[1]![1].text).toBe("6000 以内，写 Python");
    expect(listMessages).toHaveBeenCalledTimes(1);
    expect(chat.messages).toHaveLength(2);
    expect(chat.pendingTurn).toBeNull();
    expect(chat.interrupted).toBe(false);
    expect(chat.pendingUserText).toBeNull();
    expect(sessionStorage.getItem(PENDING_KEY)).toBeNull();

    await chat.resumePending(api);
    expect(streamTurn).toHaveBeenCalledTimes(2);
  });

  it("polls a 202 running run to completion and loads the committed snapshot once", async () => {
    authenticate(createPinia());
    const { api, getRun, listMessages, streamTurn } = makeApi();
    streamTurn.mockResolvedValueOnce({
      kind: "running",
      runId: RUN1,
      conversationId: CONV,
    });
    getRun
      .mockResolvedValueOnce({
        run_id: RUN1,
        conversation_id: CONV,
        status: "running",
        execution_version: 1,
        duplicate: false,
        snapshot: null,
        created_at: null,
        updated_at: null,
        completed_at: null,
      })
      .mockResolvedValueOnce({
        run_id: RUN1,
        conversation_id: CONV,
        status: "completed",
        execution_version: 1,
        duplicate: false,
        snapshot: snapshot(BATCH1, [item()]),
        created_at: null,
        updated_at: null,
        completed_at: null,
      });
    listMessages.mockResolvedValue(
      history(
        historyMessage(1, "user", "第二款是什么"),
        historyMessage(2, "assistant", "P02", snapshot(BATCH1, [item()])),
      ),
    );
    const chat = useChatStore();

    await chat.sendMessage("第二款是什么", { api, clientMessageId: "m-poll" });
    expect(streamTurn).toHaveBeenCalledTimes(1);
    expect(getRun).toHaveBeenCalledTimes(2);
    expect(listMessages).toHaveBeenCalledTimes(1);
    expect(chat.messages).toHaveLength(2);
    expect(chat.pendingTurn).toBeNull();
    expect(chat.streaming).toBe(false);
    expect(chat.stage).toBe("completed");
  });

  it("replays a completed snapshot via 200 JSON without starting a new stream", async () => {
    authenticate(createPinia());
    const { api, listMessages, streamTurn } = makeApi();
    streamTurn.mockResolvedValueOnce({
      kind: "snapshot",
      runId: RUN1,
      conversationId: CONV,
      snapshot: snapshot(BATCH1, [item()]),
    });
    listMessages.mockResolvedValue(
      history(
        historyMessage(1, "user", "6000 以内，写 Python"),
        historyMessage(2, "assistant", "推荐 P01", snapshot(BATCH1, [item()])),
      ),
    );
    const chat = useChatStore();
    await chat.sendMessage("6000 以内，写 Python", { api, clientMessageId: "m-replay" });
    expect(streamTurn).toHaveBeenCalledTimes(1);
    expect(listMessages).toHaveBeenCalledTimes(1);
    expect(chat.messages.map((m) => m.seq)).toEqual([1, 2]);
    expect(chat.batchRefs).toEqual({});
    chat.registerRenderedBatches([BATCH1]);
    expect(chat.latestBatchId).toBe(BATCH1);
  });

  it("ignores malformed product events and invalid history prices so they never render", async () => {
    authenticate(createPinia());
    const { api, listMessages, streamTurn } = makeApi();
    streamTurn.mockImplementationOnce(async (_token, _request, options) => {
      options?.onEvent?.({
        id: 1,
        event: "products",
        data: {
          batch_id: BATCH1,
          items: [item({ price_minor: 5499.5 as unknown as number })],
          message_seq: 2,
        },
      });
      options?.onEvent?.({ id: 2, event: "done", data: { run_id: RUN1 } });
      return {
        kind: "stream",
        terminal: "done",
        runId: RUN1,
        done: { status: "completed" },
      };
    });
    listMessages.mockResolvedValue(
      history(
        historyMessage(1, "user", "6000 以内，写 Python"),
        historyMessage(
          2,
          "assistant",
          "推荐 P01",
          snapshot(BATCH1, [item({ price_minor: Number.NaN })]),
        ),
      ),
    );
    const chat = useChatStore();
    await chat.sendMessage("6000 以内，写 Python", { api });
    expect(chat.invalidEventsIgnored).toBe(1);
    expect(chat.messages).toHaveLength(2);
    expect(chat.messages[1]?.snapshot).toBeNull();
    chat.registerRenderedBatches([BATCH1]);
    expect(chat.batchRefs).toEqual({});
    expect(chat.latestBatchId).toBeNull();
    expect(JSON.stringify(chat.messages)).not.toContain("5499.5");
  });

  it("surfaces a terminal SSE error without committing a partial assistant message", async () => {
    authenticate(createPinia());
    const { api, listMessages, streamTurn } = makeApi();
    streamTurn.mockResolvedValueOnce({
      kind: "stream",
      terminal: "error",
      runId: RUN1,
      error: {
        code: "TURN_EXECUTION_FAILED",
        message: "导购执行暂时失败，请稍后重试",
        request_id: "req-sse-error",
        retryable: true,
      },
    });
    listMessages.mockResolvedValue(history());
    const chat = useChatStore();
    await chat.sendMessage("6000 以内，写 Python", { api });
    expect(chat.error).toEqual({
      code: "TURN_EXECUTION_FAILED",
      message: "导购执行暂时失败，请稍后重试",
      requestId: "req-sse-error",
      retryable: true,
      status: null,
    });
    expect(chat.pendingTurn).toBeNull();
    expect(chat.pendingUserText).toBeNull();
    expect(chat.messages).toEqual([]);
    expect(chat.streaming).toBe(false);
    expect(chat.stage).toBe("error");
    expect(listMessages).not.toHaveBeenCalled();
  });

  it("shows HTTP conflicts without claiming success", async () => {
    authenticate(createPinia());
    const { api, listMessages, streamTurn } = makeApi();
    streamTurn.mockRejectedValueOnce(
      new ApiError({
        code: "CLIENT_MESSAGE_CONFLICT",
        message: "消息号已用于不同内容",
        status: 409,
        requestId: "req-conflict",
        retryable: false,
      }),
    );
    const chat = useChatStore();
    await chat.sendMessage("6000 以内，写 Python", { api, clientMessageId: "m-same" });
    expect(chat.error?.code).toBe("CLIENT_MESSAGE_CONFLICT");
    expect(chat.error?.requestId).toBe("req-conflict");
    expect(chat.messages).toEqual([]);
    expect(chat.pendingTurn).toBeNull();
    expect(chat.streaming).toBe(false);
    expect(listMessages).not.toHaveBeenCalled();
  });

  it("clears private state on auth switch and ignores the old stream result", async () => {
    const pinia = createPinia();
    const auth = authenticate(pinia);
    const { api, listMessages, streamTurn } = makeApi();
    listMessages.mockResolvedValue(
      history(
        historyMessage(1, "user", "旧店问题"),
        historyMessage(2, "assistant", "旧店结果", snapshot(BATCH1, [item()])),
      ),
    );
    const pendingStream = deferred<ChatStreamResult>();
    let capturedSignal: AbortSignal | undefined;
    streamTurn.mockImplementation(async (_token, _request, options) => {
      capturedSignal = options?.signal;
      return pendingStream.promise;
    });
    const chat = useChatStore();
    await chat.openConversation(CONV, api);
    chat.registerRenderedBatches([BATCH1]);
    expect(chat.latestBatchId).toBe(BATCH1);

    const sendPromise = chat.sendMessage("第二款是什么", { api, clientMessageId: "old-tab" });
    await vi.waitFor(() => expect(streamTurn).toHaveBeenCalledTimes(1));

    auth.epoch += 1;
    auth.$patch({ accessToken: "token-b", activeTenant: STORE_B, sessionVersion: 2 });
    chat.resetForAuthChange();

    expect(capturedSignal?.aborted).toBe(true);
    expect(chat.conversationId).toBeNull();
    expect(chat.messages).toEqual([]);
    expect(chat.batchRefs).toEqual({});
    expect(chat.latestBatchId).toBeNull();
    expect(chat.pendingTurn).toBeNull();
    expect(sessionStorage.getItem(PENDING_KEY)).toBeNull();

    pendingStream.resolve({
      kind: "stream",
      terminal: "done",
      runId: RUN1,
      done: { status: "completed" },
    });
    await sendPromise;
    expect(listMessages).toHaveBeenCalledTimes(1);
    expect(chat.messages).toEqual([]);
    expect(chat.latestBatchId).toBeNull();
    expect(chat.staleResponsesIgnored).toBeGreaterThan(0);
  });

  it("restores a persisted pending turn after reload and resends the same message id", async () => {
    sessionStorage.setItem(
      PENDING_KEY,
      JSON.stringify({
        conversationId: CONV,
        clientMessageId: "m-reload",
        text: "6000 以内，写 Python",
        referenceBatchId: null,
        runId: null,
      }),
    );
    authenticate(createPinia());
    const { api, listMessages, streamTurn } = makeApi();
    streamTurn.mockResolvedValueOnce({
      kind: "stream",
      terminal: "done",
      runId: RUN1,
      done: { status: "completed" },
    });
    listMessages.mockResolvedValue(
      history(
        historyMessage(1, "user", "6000 以内，写 Python"),
        historyMessage(2, "assistant", "推荐 P01", snapshot(BATCH1, [item()])),
      ),
    );
    const chat = useChatStore();
    expect(chat.pendingTurn?.clientMessageId).toBe("m-reload");

    await chat.resumePending(api);
    expect(streamTurn).toHaveBeenCalledTimes(1);
    expect(streamTurn.mock.calls[0]![1].client_message_id).toBe("m-reload");
    expect(streamTurn.mock.calls[0]![1].conversation_id).toBe(CONV);
    expect(chat.messages).toHaveLength(2);
    expect(chat.pendingTurn).toBeNull();
    expect(sessionStorage.getItem(PENDING_KEY)).toBeNull();
  });

  it("resumes a persisted run id by polling runs without resending the chat request", async () => {
    sessionStorage.setItem(
      PENDING_KEY,
      JSON.stringify({
        conversationId: CONV,
        clientMessageId: "m-run",
        text: "6000 以内，写 Python",
        referenceBatchId: null,
        runId: RUN1,
      }),
    );
    authenticate(createPinia());
    const { api, getRun, listMessages, streamTurn } = makeApi();
    getRun.mockResolvedValueOnce({
      run_id: RUN1,
      conversation_id: CONV,
      status: "completed",
      execution_version: 1,
      duplicate: false,
      snapshot: snapshot(BATCH1, [item()]),
      created_at: null,
      updated_at: null,
      completed_at: null,
    });
    listMessages.mockResolvedValue(
      history(
        historyMessage(1, "user", "6000 以内，写 Python"),
        historyMessage(2, "assistant", "推荐 P01", snapshot(BATCH1, [item()])),
      ),
    );
    const chat = useChatStore();
    await chat.resumePending(api);
    expect(streamTurn).not.toHaveBeenCalled();
    expect(getRun).toHaveBeenCalledTimes(1);
    expect(listMessages).toHaveBeenCalledTimes(1);
    expect(chat.messages).toHaveLength(2);
    expect(chat.pendingTurn).toBeNull();
  });

  it("keeps a hidden conversation inaccessible with an error and no old messages", async () => {
    authenticate(createPinia());
    const { api, listMessages } = makeApi();
    listMessages.mockRejectedValueOnce(
      new ApiError({
        code: "CONVERSATION_NOT_FOUND",
        message: "会话不存在或不可见",
        status: 404,
        requestId: "req-hidden",
        retryable: false,
      }),
    );
    const chat = useChatStore();
    await chat.openConversation(CONV, api);
    expect(chat.error?.code).toBe("CONVERSATION_NOT_FOUND");
    expect(chat.error?.requestId).toBe("req-hidden");
    expect(chat.messages).toEqual([]);
    expect(chat.batchRefs).toEqual({});
    expect(chat.latestBatchId).toBeNull();
  });
});
