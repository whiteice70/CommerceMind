import { isAxiosError } from "axios";

import { ApiError } from "./errors";

type JsonRecord = Record<string, unknown>;

interface ParsedFields {
  code: string | null;
  message: string | null;
  requestId: string | null;
  retryable: boolean | null;
}

function isRecord(value: unknown): value is JsonRecord {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function nonEmptyString(value: unknown): string | null {
  if (typeof value !== "string") {
    return null;
  }
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function parsePayload(data: unknown): unknown {
  if (typeof data !== "string") {
    return data;
  }
  const trimmed = data.trim();
  if (!trimmed.startsWith("{") && !trimmed.startsWith("[")) {
    return null;
  }
  try {
    return JSON.parse(trimmed) as unknown;
  } catch {
    return null;
  }
}

function candidateRecords(payload: unknown): JsonRecord[] {
  if (!isRecord(payload)) {
    return [];
  }
  const records: JsonRecord[] = [payload];
  for (const key of ["error", "detail"]) {
    const nested = payload[key];
    if (isRecord(nested)) {
      records.push(nested);
    }
  }
  return records;
}

function parseErrorFields(payload: unknown): ParsedFields {
  const fields: ParsedFields = {
    code: null,
    message: null,
    requestId: null,
    retryable: null,
  };
  for (const record of candidateRecords(payload)) {
    fields.code ??= nonEmptyString(record.code) ?? nonEmptyString(record.error_code);
    fields.message ??= nonEmptyString(record.message) ?? nonEmptyString(record.msg);
    fields.requestId ??=
      nonEmptyString(record.request_id) ?? nonEmptyString(record.requestId);
    if (fields.retryable === null && typeof record.retryable === "boolean") {
      fields.retryable = record.retryable;
    }
  }
  return fields;
}

function readHeader(headers: unknown, name: string): string | null {
  if (headers !== null && headers !== undefined) {
    const maybeHeaders = headers as { get?: unknown };
    if (typeof maybeHeaders.get === "function") {
      const value = (maybeHeaders.get as (headerName: string) => unknown)(name);
      return nonEmptyString(value);
    }
    if (isRecord(headers)) {
      for (const [key, value] of Object.entries(headers)) {
        if (key.toLowerCase() === name.toLowerCase()) {
          return nonEmptyString(value);
        }
      }
    }
  }
  return null;
}

function fallbackMessage(status: number | null): string {
  if (status === null) {
    return "网络异常，请检查连接后重试";
  }
  if (status === 408 || status === 504) {
    return "请求超时，请稍后重试";
  }
  if (status === 429) {
    return "请求过于频繁，请稍后重试";
  }
  if (status >= 500) {
    return "服务暂时不可用，请稍后重试";
  }
  switch (status) {
    case 401:
      return "登录状态已失效，请重新登录";
    case 403:
      return "没有权限执行该操作";
    case 404:
      return "请求的资源不存在";
    case 409:
      return "操作冲突，请刷新后重试";
    case 410:
      return "该操作已过期";
    case 422:
      return "请求内容不合法";
    default:
      return "请求失败，请稍后重试";
  }
}

function defaultRetryable(status: number | null): boolean {
  return (
    status === null ||
    status === 408 ||
    status === 425 ||
    status === 429 ||
    status >= 500
  );
}

/**
 * Convert arbitrary thrown values into a safe, UI-ready ApiError.
 *
 * Server-provided messages are only used for 4xx responses. For 5xx the
 * generic message is used so upstream stack traces or internal details never
 * reach the page. request_id still comes from the payload or X-Request-ID.
 */
export function normalizeApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  if (!isAxiosError(error)) {
    return new ApiError({
      code: "UNKNOWN_ERROR",
      message: "请求失败，请稍后重试",
      requestId: null,
      status: null,
      retryable: false,
    });
  }

  const response = error.response;
  if (response) {
    const status = typeof response.status === "number" ? response.status : null;
    const payload = parsePayload(response.data);
    const fields = parseErrorFields(payload);
    const requestId =
      fields.requestId ?? readHeader(response.headers, "x-request-id");
    const serverMessage = status !== null && status >= 500 ? null : fields.message;
    return new ApiError({
      code: fields.code ?? (status !== null ? `HTTP_${status}` : "HTTP_ERROR"),
      message: serverMessage ?? fallbackMessage(status),
      requestId,
      status,
      retryable: fields.retryable ?? defaultRetryable(status),
    });
  }

  const code = error.code ?? "";
  if (code === "ECONNABORTED" || code === "ETIMEDOUT") {
    return new ApiError({
      code: "TIMEOUT",
      message: "请求超时，请稍后重试",
      requestId: null,
      status: null,
      retryable: true,
    });
  }
  if (code === "ERR_CANCELED") {
    return new ApiError({
      code: "REQUEST_CANCELED",
      message: "请求已取消",
      requestId: null,
      status: null,
      retryable: false,
    });
  }
  return new ApiError({
    code: "NETWORK_ERROR",
    message: "网络异常，请检查连接后重试",
    requestId: null,
    status: null,
    retryable: true,
  });
}
