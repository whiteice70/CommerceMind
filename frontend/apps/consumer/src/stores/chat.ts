import { ApiError, normalizeApiError } from "@commercemind/http-client";
import { defineStore } from "pinia";
import { markRaw } from "vue";

import {
  chatApi,
  type ChatApi,
  type ChatStreamResult,
  type MessagesResponse,
  type ParsedStreamEvent,
  type RunResponse,
} from "../services/chatApi";
import {
  isBatchId,
  parseBatchSnapshot,
  parseProductsEvent,
  type BatchReference,
  type BatchSnapshot,
  type ChatMessage,
  type ChatStreamRequest,
  type ProductItem,
} from "../services/chatTypes";
import { useAuthStore } from "./auth";
import { toUiError, type UiApiError } from "./error";

const PENDING_KEY = "cm.pending_turn.v1";
const INVALID_SESSION_CODES = new Set([
  "AUTHENTICATION_REQUIRED",
  "INVALID_ACCESS_TOKEN",
  "ACCESS_TOKEN_EXPIRED",
  "ACCESS_TOKEN_REVOKED",
  "INVALID_REFRESH_TOKEN",
  "REFRESH_TOKEN_EXPIRED",
  "REFRESH_TOKEN_REPLAY",
  "MEMBERSHIP_UNAVAILABLE",
]);

export interface PendingTurn {
  conversationId: string;
  clientMessageId: string;
  text: string;
  referenceBatchId: string | null;
  runId: string | null;
}

export interface SendMessageOptions {
  /** undefined = use this tab's latest rendered batch; null = send no reference. */
  referenceBatchId?: string | null;
  clientMessageId?: string;
  api?: ChatApi;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readPendingStorage(): PendingTurn | null {
  if (typeof sessionStorage === "undefined") {
    return null;
  }
  try {
    const raw = sessionStorage.getItem(PENDING_KEY);
    if (!raw) return null;
    const value: unknown = JSON.parse(raw);
    if (!isRecord(value)) return null;
    if (
      typeof value.conversationId !== "string" ||
      typeof value.clientMessageId !== "string" ||
      typeof value.text !== "string"
    ) {
      return null;
    }
    const referenceBatchId =
      typeof value.referenceBatchId === "string" ? value.referenceBatchId : null;
    if (referenceBatchId !== null && !isBatchId(referenceBatchId)) {
      return null;
    }
    return {
      conversationId: value.conversationId,
      clientMessageId: value.clientMessageId,
      text: value.text,
      referenceBatchId,
      runId: typeof value.runId === "string" ? value.runId : null,
    };
  } catch {
    return null;
  }
}

function writePendingStorage(pending: PendingTurn | null): void {
  if (typeof sessionStorage === "undefined") {
    return;
  }
  try {
    if (pending === null) {
      sessionStorage.removeItem(PENDING_KEY);
    } else {
      sessionStorage.setItem(PENDING_KEY, JSON.stringify(pending));
    }
  } catch {
    // Storage may be unavailable in private contexts; in-memory state still works.
  }
}

function makeClientMessageId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `m-${Date.now()}-${Math.random().toString(36).slice(2, 12)}`;
}

function parseHistory(
  response: MessagesResponse,
  conversationId: string,
): ChatMessage[] | null {
  if (
    !isRecord(response) ||
    response.conversation_id !== conversationId ||
    !Array.isArray(response.messages)
  ) {
    return null;
  }
  const byId = new Map<string, ChatMessage>();
  const seenSeq = new Set<number>();
  const seenBatches = new Set<string>();
  for (const raw of response.messages as unknown[]) {
    if (!isRecord(raw)) {
      return null;
    }
    const id = raw.id;
    const seq = raw.seq;
    const role = raw.role;
    const content = raw.content;
    if (
      typeof id !== "string" ||
      typeof seq !== "number" ||
      !Number.isInteger(seq) ||
      seq < 1 ||
      (role !== "user" && role !== "assistant") ||
      typeof content !== "string"
    ) {
      return null;
    }
    if (byId.has(id) || seenSeq.has(seq)) {
      continue;
    }
    let snapshot: BatchSnapshot | null = null;
    if (role === "assistant" && raw.snapshot !== null && raw.snapshot !== undefined) {
      const parsed = parseBatchSnapshot(raw.snapshot);
      if (parsed && !seenBatches.has(parsed.batch_id)) {
        snapshot = parsed;
        seenBatches.add(parsed.batch_id);
      }
    }
    byId.set(id, {
      id,
      seq,
      role,
      content,
      run_id: typeof raw.run_id === "string" ? raw.run_id : null,
      created_at: typeof raw.created_at === "string" ? raw.created_at : null,
      client_message_id:
        typeof raw.client_message_id === "string" ? raw.client_message_id : null,
      reference_batch_id:
        typeof raw.reference_batch_id === "string"
          ? raw.reference_batch_id
          : null,
      snapshot,
    });
    seenSeq.add(seq);
  }
  return [...byId.values()].sort((left, right) => left.seq - right.seq);
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

export const useChatStore = defineStore("chat", {
  state: () => ({
    conversationId: null as string | null,
    messages: [] as ChatMessage[],
    /** Only batches actually rendered by the current tab's DOM appear here. */
    batchRefs: {} as Record<string, BatchReference>,
    latestBatchId: null as string | null,
    renderedBatchIds: [] as string[],
    loadingHistory: false,
    streaming: false,
    stage: "",
    interrupted: false,
    error: null as UiApiError | null,
    pendingTurn: readPendingStorage() as PendingTurn | null,
    pendingUserText: null as string | null,
    pendingClientMessageId: null as string | null,
    chatEpoch: 0,
    staleResponsesIgnored: 0,
    invalidEventsIgnored: 0,
    _abortController: null as AbortController | null,
  }),
  getters: {
    isBusy: (state) => state.streaming,
    hasPendingTurn: (state) => state.pendingTurn !== null,
    latestBatch: (state) =>
      state.latestBatchId ? state.batchRefs[state.latestBatchId] ?? null : null,
  },
  actions: {
    _clearPending() {
      this.pendingTurn = null;
      this.pendingUserText = null;
      this.pendingClientMessageId = null;
      this.interrupted = false;
      writePendingStorage(null);
    },
    _setPending(pending: PendingTurn) {
      this.pendingTurn = {
        conversationId: pending.conversationId,
        clientMessageId: pending.clientMessageId,
        text: pending.text,
        referenceBatchId: pending.referenceBatchId,
        runId: pending.runId,
      };
      writePendingStorage(this.pendingTurn);
    },
    _clearMessages() {
      this.messages = [];
      this.batchRefs = {};
      this.latestBatchId = null;
      this.renderedBatchIds = [];
    },
    _abortActive() {
      const controller = this._abortController;
      this._abortController = null;
      if (controller) {
        try {
          controller.abort();
        } catch {
          // Already aborted.
        }
      }
    },
    _isCurrent(authEpoch: number, chatEpoch: number): boolean {
      const auth = useAuthStore();
      if (
        this.chatEpoch !== chatEpoch ||
        auth.epoch !== authEpoch ||
        !auth.isAuthenticated
      ) {
        this.staleResponsesIgnored += 1;
        return false;
      }
      return true;
    },
    _handleRequestError(
      error: unknown,
      authEpoch: number,
      chatEpoch: number,
    ): boolean {
      if (!this._isCurrent(authEpoch, chatEpoch)) {
        return true;
      }
      const auth = useAuthStore();
      const apiError = normalizeApiError(error);
      if (apiError instanceof ApiError && INVALID_SESSION_CODES.has(apiError.code)) {
        auth.handleAuthError(apiError, authEpoch);
        this.resetForAuthChange();
        return true;
      }
      this.error = toUiError(apiError);
      return false;
    },
    /** Clear all private per-tab state on switch/login/logout/session loss. */
    resetForAuthChange() {
      this._abortActive();
      this.chatEpoch += 1;
      this._clearMessages();
      this._clearPending();
      this.conversationId = null;
      this.loadingHistory = false;
      this.streaming = false;
      this.stage = "";
      this.error = null;
      this.invalidEventsIgnored = 0;
    },
    startNewConversation() {
      this._abortActive();
      this.chatEpoch += 1;
      this._clearMessages();
      this._clearPending();
      this.conversationId = null;
      this.streaming = false;
      this.stage = "";
      this.interrupted = false;
      this.error = null;
    },
    async openConversation(conversationId: string, api: ChatApi = chatApi) {
      const auth = useAuthStore();
      if (!auth.isAuthenticated || !auth.accessToken) {
        return;
      }
      this._abortActive();
      this.chatEpoch += 1;
      const chatEpoch = this.chatEpoch;
      const authEpoch = auth.epoch;
      const preservePending =
        this.pendingTurn !== null &&
        this.pendingTurn.conversationId === conversationId;
      if (!preservePending) {
        this._clearPending();
      }
      this._clearMessages();
      this.conversationId = conversationId;
      this.error = null;
      this.streaming = false;
      this.stage = "loading";
      await this._loadHistory(conversationId, api, authEpoch, chatEpoch);
    },
    async _loadHistory(
      conversationId: string,
      api: ChatApi,
      authEpoch: number,
      chatEpoch: number,
    ): Promise<boolean> {
      const auth = useAuthStore();
      if (!auth.accessToken) {
        return false;
      }
      this.loadingHistory = true;
      try {
        const response = await api.listMessages(auth.accessToken, conversationId, {
          afterSeq: 0,
          limit: 100,
        });
        if (!this._isCurrent(authEpoch, chatEpoch)) {
          return false;
        }
        const parsed = parseHistory(response, conversationId);
        if (parsed === null) {
          this.error = {
            code: "HISTORY_INVALID",
            message: "历史记录格式无法识别",
            requestId: null,
            retryable: true,
            status: null,
          };
          return false;
        }
        // Replace (not append) so replay/recovery renders each message once.
        this.messages = parsed;
        this.batchRefs = {};
        this.latestBatchId = null;
        this.renderedBatchIds = [];
        return true;
      } catch (error) {
        if (!this._isCurrent(authEpoch, chatEpoch)) {
          return false;
        }
        this._handleRequestError(error, authEpoch, chatEpoch);
        return false;
      } finally {
        if (this.chatEpoch === chatEpoch) {
          this.loadingHistory = false;
        }
      }
    },
    /**
     * Called by ChatPanel after Vue has rendered the current message list.
     * Only batch IDs whose card root exists in the DOM are recorded, so half
     * events or failed renders can never become referenceable.
     */
    registerRenderedBatches(renderedBatchIds: string[]) {
      const present = new Set(renderedBatchIds);
      const refs: Record<string, BatchReference> = {};
      let latest: string | null = null;
      const ordered = [...this.messages].sort((a, b) => a.seq - b.seq);
      for (const message of ordered) {
        const snapshot = message.snapshot;
        if (!snapshot || !present.has(snapshot.batch_id)) {
          continue;
        }
        const items: ProductItem[] = snapshot.items.map((item) => ({ ...item }));
        refs[snapshot.batch_id] = {
          batchId: snapshot.batch_id,
          items,
          messageId: snapshot.message_id ?? message.id,
          messageSeq: snapshot.message_seq ?? message.seq,
          goalId: snapshot.goal_id,
          degraded: snapshot.degraded,
        };
        latest = snapshot.batch_id;
      }
      this.batchRefs = refs;
      this.latestBatchId = latest;
      this.renderedBatchIds = [...present];
    },
    _handleStreamEvent(
      event: ParsedStreamEvent,
      pending: PendingTurn,
      authEpoch: number,
      chatEpoch: number,
    ) {
      if (!this._isCurrent(authEpoch, chatEpoch)) {
        return;
      }
      if (event.event === "start") {
        if (typeof event.data.run_id === "string") {
          pending.runId = event.data.run_id;
          this._setPending(pending);
        }
        this.stage = "started";
        return;
      }
      if (event.event === "status") {
        if (typeof event.data.stage === "string") {
          this.stage = event.data.stage;
        }
        return;
      }
      if (event.event === "products") {
        if (parseProductsEvent(event.data) === null) {
          this.invalidEventsIgnored += 1;
        }
        return;
      }
      if (event.event === "message" || event.event === "question") {
        if (typeof event.data.text !== "string") {
          this.invalidEventsIgnored += 1;
        }
      }
    },
    async _finishFromHistory(
      pending: PendingTurn,
      api: ChatApi,
      authEpoch: number,
      chatEpoch: number,
    ) {
      this.stage = "finalizing";
      if (this.conversationId !== pending.conversationId) {
        this.conversationId = pending.conversationId;
      }
      const loaded = await this._loadHistory(
        pending.conversationId,
        api,
        authEpoch,
        chatEpoch,
      );
      if (!this._isCurrent(authEpoch, chatEpoch)) {
        return;
      }
      if (!loaded) {
        this.streaming = false;
        this.interrupted = true;
        this.stage = "interrupted";
        return;
      }
      this._clearPending();
      this.streaming = false;
      this.stage = "completed";
    },
    _markInterrupted(pending: PendingTurn) {
      this.streaming = false;
      this.interrupted = true;
      this.stage = "interrupted";
      this._setPending(pending);
    },
    _terminalError(error: UiApiError) {
      this._clearPending();
      this.streaming = false;
      this.stage = "error";
      this.error = error;
    },
    async _waitForRun(
      pending: PendingTurn,
      api: ChatApi,
      authEpoch: number,
      chatEpoch: number,
      signal?: AbortSignal,
    ) {
      const auth = useAuthStore();
      if (!pending.runId) {
        return;
      }
      this.streaming = true;
      this.stage = "recovering";
      for (let attempt = 0; attempt < 150; attempt += 1) {
        if (signal?.aborted || !this._isCurrent(authEpoch, chatEpoch)) {
          return;
        }
        if (!auth.accessToken) {
          return;
        }
        let run: RunResponse;
        try {
          run = await api.getRun(auth.accessToken, pending.runId);
        } catch (error) {
          if (!this._isCurrent(authEpoch, chatEpoch)) {
            return;
          }
          const apiError = normalizeApiError(error);
          if (apiError instanceof ApiError && INVALID_SESSION_CODES.has(apiError.code)) {
            this._handleRequestError(apiError, authEpoch, chatEpoch);
            return;
          }
          this._markInterrupted(pending);
          this.error = toUiError(apiError);
          return;
        }
        if (!this._isCurrent(authEpoch, chatEpoch)) {
          return;
        }
        if (run.status === "completed") {
          await this._finishFromHistory(pending, api, authEpoch, chatEpoch);
          return;
        }
        if (run.status === "failed" || run.status === "reconciling") {
          this._terminalError({
            code: run.error?.code ?? "RUN_NOT_COMPLETED",
            message: "本轮执行未完成，请稍后重试",
            requestId: null,
            retryable: false,
            status: null,
          });
          return;
        }
        await delay(100);
      }
      if (this._isCurrent(authEpoch, chatEpoch)) {
        this._markInterrupted(pending);
      }
    },
    async _runTurn(
      pending: PendingTurn,
      api: ChatApi,
      authEpoch: number,
      chatEpoch: number,
    ) {
      const auth = useAuthStore();
      if (!auth.accessToken || !this._isCurrent(authEpoch, chatEpoch)) {
        return;
      }
      const controller = markRaw(new AbortController());
      this._abortController = controller;
      this.streaming = true;
      this.error = null;
      this.interrupted = false;
      this.pendingUserText = pending.text;
      this.pendingClientMessageId = pending.clientMessageId;
      this.stage = "sending";
      this._setPending(pending);

      const request: ChatStreamRequest = {
        conversation_id: pending.conversationId,
        client_message_id: pending.clientMessageId,
        text: pending.text,
        reference_batch_id: pending.referenceBatchId,
      };

      try {
        const result: ChatStreamResult = await api.streamTurn(
          auth.accessToken,
          request,
          {
            signal: controller.signal,
            onEvent: (event) =>
              this._handleStreamEvent(event, pending, authEpoch, chatEpoch),
          },
        );
        if (!this._isCurrent(authEpoch, chatEpoch)) {
          return;
        }
        if (result.kind === "stream" && result.terminal === "done") {
          if (result.runId) {
            pending.runId = result.runId;
            this._setPending(pending);
          }
          await this._finishFromHistory(pending, api, authEpoch, chatEpoch);
        } else if (result.kind === "stream" && result.terminal === "error") {
          this._terminalError({
            code: result.error.code,
            message: result.error.message,
            requestId: result.error.request_id ?? null,
            retryable: result.error.retryable === true,
            status: null,
          });
        } else if (result.kind === "snapshot") {
          if (result.runId) {
            pending.runId = result.runId;
          }
          await this._finishFromHistory(pending, api, authEpoch, chatEpoch);
        } else if (result.kind === "running") {
          pending.runId = result.runId;
          this._setPending(pending);
          this.streaming = false;
          await this._waitForRun(pending, api, authEpoch, chatEpoch);
        } else {
          if (result.runId) {
            pending.runId = result.runId;
            this._setPending(pending);
            this.streaming = false;
            await this._waitForRun(pending, api, authEpoch, chatEpoch);
          } else {
            this._markInterrupted(pending);
          }
        }
      } catch (error) {
        if (!this._isCurrent(authEpoch, chatEpoch)) {
          return;
        }
        const apiError = normalizeApiError(error);
        if (apiError.code === "REQUEST_CANCELED") {
          return;
        }
        if (
          apiError instanceof ApiError &&
          INVALID_SESSION_CODES.has(apiError.code)
        ) {
          this._handleRequestError(apiError, authEpoch, chatEpoch);
          return;
        }
        if (apiError.code === "NETWORK_ERROR" || apiError.code === "TIMEOUT") {
          this._markInterrupted(pending);
          return;
        }
        this._terminalError(toUiError(apiError));
      } finally {
        if (this._abortController === controller) {
          this._abortController = null;
        }
        if (this.chatEpoch === chatEpoch) {
          this.streaming = false;
        }
      }
    },
    async sendMessage(text: string, options: SendMessageOptions = {}) {
      const auth = useAuthStore();
      if (!auth.isAuthenticated || !auth.accessToken) {
        return;
      }
      const trimmed = text.trim();
      if (!trimmed || trimmed.length > 8000) {
        return;
      }
      if (this.streaming || this.pendingTurn !== null) {
        return;
      }
      const api = options.api ?? chatApi;
      const authEpoch = auth.epoch;
      const chatEpoch = this.chatEpoch;
      this.error = null;
      this.stage = "preparing";
      const token = auth.accessToken;

      let conversationId = this.conversationId;
      if (!conversationId) {
        try {
          const created = await api.createConversation(token);
          if (!this._isCurrent(authEpoch, chatEpoch)) {
            return;
          }
          if (!isRecord(created) || typeof created.conversation_id !== "string") {
            this.error = {
              code: "CONVERSATION_RESPONSE_INVALID",
              message: "会话创建响应无法识别",
              requestId: null,
              retryable: true,
              status: null,
            };
            this.stage = "";
            return;
          }
          conversationId = created.conversation_id;
          this.conversationId = conversationId;
        } catch (error) {
          if (!this._isCurrent(authEpoch, chatEpoch)) {
            return;
          }
          this._handleRequestError(error, authEpoch, chatEpoch);
          this.stage = "";
          return;
        }
      }

      const referenceBatchId =
        options.referenceBatchId !== undefined
          ? options.referenceBatchId
          : this.latestBatchId;
      if (referenceBatchId !== null && !isBatchId(referenceBatchId)) {
        this.error = {
          code: "BATCH_REFERENCE_INVALID",
          message: "商品批次引用无效",
          requestId: null,
          retryable: false,
          status: null,
        };
        this.stage = "";
        return;
      }
      const pending: PendingTurn = {
        conversationId,
        clientMessageId: options.clientMessageId ?? makeClientMessageId(),
        text: trimmed,
        referenceBatchId,
        runId: null,
      };
      await this._runTurn(pending, api, authEpoch, chatEpoch);
    },
    async askFromCard(batchId: string, position: number, api: ChatApi = chatApi) {
      if (!this.batchRefs[batchId] || !Number.isInteger(position) || position < 1) {
        return;
      }
      await this.sendMessage(`第${position}款是什么`, {
        referenceBatchId: batchId,
        api,
      });
    },
    /**
     * Resume an interrupted turn. With a run_id, poll the run and load its
     * committed snapshot; without one, resend the SAME client_message_id.
     */
    async resumePending(api: ChatApi = chatApi) {
      const auth = useAuthStore();
      const pending = this.pendingTurn;
      if (!auth.isAuthenticated || !auth.accessToken || !pending || this.streaming) {
        return;
      }
      this.error = null;
      this.interrupted = false;
      const authEpoch = auth.epoch;
      const chatEpoch = this.chatEpoch;
      const copy: PendingTurn = { ...pending };
      if (copy.runId) {
        await this._waitForRun(copy, api, authEpoch, chatEpoch);
      } else {
        await this._runTurn(copy, api, authEpoch, chatEpoch);
      }
    },
    /** Used by App bootstrap to expose whether a turn is pending across reload. */
    hasStoredPendingFor(conversationId: string): boolean {
      return (
        this.pendingTurn !== null &&
        this.pendingTurn.conversationId === conversationId
      );
    },
  },
});
