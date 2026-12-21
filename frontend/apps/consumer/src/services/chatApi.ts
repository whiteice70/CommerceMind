import { ApiError } from "@commercemind/http-client";

import { apiClient } from "./http";
import { readSseEvents } from "./sse";
import type { ChatStreamRequest } from "./chatTypes";

export interface ConversationResponse {
  conversation_id: string;
  created_at: string;
}

export interface MessagesResponse {
  conversation_id: string;
  messages: unknown[];
  has_more: boolean;
  next_after_seq: number;
}

export interface RunResponse {
  run_id: string;
  conversation_id: string;
  status: "running" | "completed" | "failed" | "reconciling";
  execution_version: number;
  duplicate: boolean;
  snapshot: unknown | null;
  created_at: string | null;
  updated_at: string | null;
  completed_at: string | null;
  error?: { code: string; retryable: boolean };
}

export interface StreamErrorData {
  code: string;
  message: string;
  request_id?: string | null;
  retryable?: boolean;
}

export interface ParsedStreamEvent {
  id: number | null;
  event: string;
  data: Record<string, unknown>;
}

export type ChatStreamResult =
  | {
      kind: "stream";
      terminal: "done";
      runId: string | null;
      done: Record<string, unknown>;
    }
  | {
      kind: "stream";
      terminal: "error";
      runId: string | null;
      error: StreamErrorData;
    }
  | {
      kind: "snapshot";
      runId: string | null;
      conversationId: string | null;
      snapshot: unknown;
    }
  | {
      kind: "running";
      runId: string;
      conversationId: string | null;
    }
  | {
      kind: "interrupted";
      runId: string | null;
      reason: "network" | "eof" | "protocol";
    };

export interface StreamTurnOptions {
  signal?: AbortSignal;
  onEvent?: (event: ParsedStreamEvent) => void;
}

export interface ChatApi {
  createConversation(accessToken: string): Promise<ConversationResponse>;
  listMessages(
    accessToken: string,
    conversationId: string,
    options?: { afterSeq?: number; limit?: number },
  ): Promise<MessagesResponse>;
  getRun(accessToken: string, runId: string): Promise<RunResponse>;
  streamTurn(
    accessToken: string,
    request: ChatStreamRequest,
    options?: StreamTurnOptions,
  ): Promise<ChatStreamResult>;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function defaultRetryable(status: number): boolean {
  return status === 408 || status === 425 || status === 429 || status >= 500;
}

function fallbackMessage(status: number): string {
  if (status === 401) return "登录状态已失效，请重新登录";
  if (status === 403) return "没有权限执行该操作";
  if (status === 404) return "请求的资源不存在";
  if (status === 409) return "操作冲突，请刷新后重试";
  if (status === 422) return "请求内容不合法";
  if (status === 429) return "请求过于频繁，请稍后重试";
  if (status >= 500) return "服务暂时不可用，请稍后重试";
  return "请求失败，请稍后重试";
}

export function apiErrorFromResponse(
  status: number,
  payload: unknown,
  headerRequestId: string | null,
): ApiError {
  const record = isRecord(payload)
    ? (isRecord(payload.error) ? payload.error : payload)
    : {};
  const code =
    typeof record.code === "string" && record.code.length > 0
      ? record.code
      : `HTTP_${status}`;
  const serverMessage =
    typeof record.message === "string" && record.message.length > 0
      ? record.message
      : null;
  const requestIdCandidate =
    typeof record.request_id === "string"
      ? record.request_id
      : typeof record.requestId === "string"
        ? record.requestId
        : headerRequestId;
  const retryable =
    typeof record.retryable === "boolean"
      ? record.retryable
      : defaultRetryable(status);
  return new ApiError({
    code,
    message: status >= 500 ? fallbackMessage(status) : (serverMessage ?? fallbackMessage(status)),
    requestId: requestIdCandidate ?? null,
    status,
    retryable,
  });
}

async function parseJson(response: Response): Promise<unknown> {
  const text = await response.text();
  if (!text.trim()) {
    return null;
  }
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return null;
  }
}

function parseEventJson(raw: string): Record<string, unknown> | null {
  try {
    const parsed: unknown = JSON.parse(raw);
    return isRecord(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

function abortedError(): ApiError {
  return new ApiError({
    code: "REQUEST_CANCELED",
    message: "请求已取消",
    requestId: null,
    status: null,
    retryable: false,
  });
}

/**
 * Chat streaming uses Fetch POST (not EventSource) because the request carries
 * a JSON body and bearer token. Ordinary JSON responses cover duplicate
 * running (202) and completed replay (200) requests.
 */
export async function streamChatTurn(
  accessToken: string,
  request: ChatStreamRequest,
  options: StreamTurnOptions = {},
  fetchImpl: typeof fetch = fetch,
): Promise<ChatStreamResult> {
  let response: Response;
  try {
    response = await fetchImpl("/api/v1/chat/stream", {
      method: "POST",
      credentials: "same-origin",
      headers: {
        Authorization: `Bearer ${accessToken}`,
        "Content-Type": "application/json",
        Accept: "text/event-stream",
      },
      body: JSON.stringify(request),
      signal: options.signal,
    });
  } catch {
    if (options.signal?.aborted) {
      throw abortedError();
    }
    return { kind: "interrupted", runId: null, reason: "network" };
  }

  const contentType = (response.headers.get("content-type") ?? "").toLowerCase();
  const requestId = response.headers.get("x-request-id");

  if (response.status === 202 && contentType.includes("application/json")) {
    const payload = await parseJson(response);
    if (
      isRecord(payload) &&
      typeof payload.run_id === "string" &&
      payload.status === "running"
    ) {
      return {
        kind: "running",
        runId: payload.run_id,
        conversationId:
          typeof payload.conversation_id === "string"
            ? payload.conversation_id
            : null,
      };
    }
    return { kind: "interrupted", runId: null, reason: "protocol" };
  }

  if (!response.ok) {
    const payload = await parseJson(response);
    throw apiErrorFromResponse(response.status, payload, requestId);
  }

  if (contentType.includes("application/json")) {
    const payload = await parseJson(response);
    if (!isRecord(payload) || payload.status !== "completed") {
      return { kind: "interrupted", runId: null, reason: "protocol" };
    }
    return {
      kind: "snapshot",
      runId: typeof payload.run_id === "string" ? payload.run_id : null,
      conversationId:
        typeof payload.conversation_id === "string"
          ? payload.conversation_id
          : null,
      snapshot: payload.snapshot,
    };
  }

  if (!contentType.startsWith("text/event-stream") || !response.body) {
    return { kind: "interrupted", runId: null, reason: "protocol" };
  }

  let runId: string | null = null;
  let terminal: "done" | "error" | null = null;
  let doneData: Record<string, unknown> = {};
  let errorData: StreamErrorData | null = null;
  try {
    for await (const rawEvent of readSseEvents(response.body)) {
      const data = parseEventJson(rawEvent.data);
      if (data === null) {
        return { kind: "interrupted", runId, reason: "protocol" };
      }
      const numericId =
        rawEvent.id !== null && /^\d+$/.test(rawEvent.id)
          ? Number(rawEvent.id)
          : null;
      const event: ParsedStreamEvent = {
        id: numericId,
        event: rawEvent.event,
        data,
      };
      if (event.event === "start" && typeof data.run_id === "string") {
        runId = data.run_id;
      }
      options.onEvent?.(event);
      if (event.event === "done") {
        terminal = "done";
        doneData = data;
        break;
      }
      if (event.event === "error") {
        terminal = "error";
        errorData = {
          code: typeof data.code === "string" ? data.code : "TURN_EXECUTION_FAILED",
          message:
            typeof data.message === "string"
              ? data.message
              : "导购执行暂时失败，请稍后重试",
          request_id: typeof data.request_id === "string" ? data.request_id : null,
          retryable: data.retryable === true,
        };
        break;
      }
    }
  } catch {
    if (options.signal?.aborted) {
      throw abortedError();
    }
    return { kind: "interrupted", runId, reason: "protocol" };
  }

  if (terminal === "done") {
    return { kind: "stream", terminal: "done", runId, done: doneData };
  }
  if (terminal === "error" && errorData) {
    return { kind: "stream", terminal: "error", runId, error: errorData };
  }
  return { kind: "interrupted", runId, reason: "eof" };
}

export const chatApi: ChatApi = {
  createConversation: (accessToken) =>
    apiClient.post<ConversationResponse>("/conversations", undefined, {
      headers: { Authorization: `Bearer ${accessToken}` },
    }),
  listMessages: (accessToken, conversationId, options = {}) => {
    const afterSeq = options.afterSeq ?? 0;
    const limit = options.limit ?? 100;
    return apiClient.get<MessagesResponse>(
      `/conversations/${encodeURIComponent(conversationId)}/messages?after_seq=${afterSeq}&limit=${limit}`,
      { headers: { Authorization: `Bearer ${accessToken}` } },
    );
  },
  getRun: (accessToken, runId) =>
    apiClient.get<RunResponse>(`/runs/${encodeURIComponent(runId)}`, {
      headers: { Authorization: `Bearer ${accessToken}` },
    }),
  streamTurn: (accessToken, request, options) =>
    streamChatTurn(accessToken, request, options),
};
