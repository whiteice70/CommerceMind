import {
  AxiosError,
  AxiosHeaders,
  type AxiosAdapter,
  type AxiosResponse,
  type InternalAxiosRequestConfig,
} from "axios";
import { describe, expect, it } from "vitest";

import { ApiError, createHttpClient, normalizeApiError } from "../src";

function responseFor(
  config: InternalAxiosRequestConfig,
  status: number,
  data: unknown,
  headers: Record<string, string> = {},
): AxiosResponse {
  return {
    data,
    status,
    statusText: status === 200 ? "OK" : "Error",
    headers: new AxiosHeaders(headers),
    config,
  };
}

function rejectingAdapter(
  status: number,
  data: unknown,
  headers: Record<string, string> = {},
): AxiosAdapter {
  return async (config) => {
    const response = responseFor(config, status, data, headers);
    throw new AxiosError(
      `Request failed with status code ${status}`,
      "ERR_BAD_RESPONSE",
      config,
      null,
      response,
    );
  };
}

async function captureApiError(promise: Promise<unknown>): Promise<ApiError> {
  try {
    await promise;
  } catch (error) {
    expect(error).toBeInstanceOf(ApiError);
    return error as ApiError;
  }
  throw new Error("expected request to reject");
}

describe("createHttpClient", () => {
  it("returns JSON data from a successful GET", async () => {
    let captured: InternalAxiosRequestConfig | undefined;
    const adapter: AxiosAdapter = async (config) => {
      captured = config;
      return responseFor(config, 200, { sku_id: "P02", price_minor: 579900 });
    };
    const client = createHttpClient({ baseURL: "/api/v1", adapter });

    const result = await client.get<{ sku_id: string; price_minor: number }>(
      "/products/P02",
    );

    expect(result).toEqual({ sku_id: "P02", price_minor: 579900 });
    expect(captured?.baseURL).toBe("/api/v1");
    expect(captured?.url).toBe("/products/P02");
    expect(captured?.method).toBe("get");
  });

  it("sends JSON body and Idempotency-Key on POST", async () => {
    let captured: InternalAxiosRequestConfig | undefined;
    const adapter: AxiosAdapter = async (config) => {
      captured = config;
      return responseFor(config, 200, { accepted: true });
    };
    const client = createHttpClient({ baseURL: "", adapter });

    const result = await client.post<{ accepted: boolean }>(
      "/cart/items/P02",
      { quantity: 1 },
      { headers: { "Idempotency-Key": "idem-123" } },
    );

    expect(result).toEqual({ accepted: true });
    expect(captured?.headers.get("Idempotency-Key")).toBe("idem-123");
    expect(captured?.headers.get("Content-Type")).toContain("application/json");
    expect(JSON.parse(String(captured?.data))).toEqual({ quantity: 1 });
  });

  it("normalizes nested 503 error and hides upstream internal message", async () => {
    const client = createHttpClient({
      adapter: rejectingAdapter(503, {
        error: {
          code: "DEPENDENCY_UNAVAILABLE",
          message: "psycopg pool timeout at /srv/app/internal.py:42",
          request_id: "req-503-abc",
          retryable: true,
        },
      }),
    });

    const error = await captureApiError(client.get("/products/P02"));

    expect(error.code).toBe("DEPENDENCY_UNAVAILABLE");
    expect(error.requestId).toBe("req-503-abc");
    expect(error.status).toBe(503);
    expect(error.retryable).toBe(true);
    expect(error.message).toBe("服务暂时不可用，请稍后重试");
    expect(error.message).not.toContain("psycopg");
    expect(error.requestId).not.toContain("psycopg");
  });

  it("falls back to X-Request-ID header for top-level conflict payload", async () => {
    const client = createHttpClient({
      adapter: rejectingAdapter(
        409,
        { code: "VERSION_CONFLICT", message: "版本冲突，请刷新后重试" },
        { "X-Request-ID": "req-409-header" },
      ),
    });

    const error = await captureApiError(client.post("/actions/a7/decision", {}));

    expect(error.code).toBe("VERSION_CONFLICT");
    expect(error.message).toBe("版本冲突，请刷新后重试");
    expect(error.requestId).toBe("req-409-header");
    expect(error.status).toBe(409);
    expect(error.retryable).toBe(false);
  });

  it("supports FastAPI-style detail object", async () => {
    const client = createHttpClient({
      adapter: rejectingAdapter(422, {
        detail: {
          code: "VALIDATION_ERROR",
          message: "请求结构不合法",
          request_id: "req-422-detail",
          retryable: false,
        },
      }),
    });

    const error = await captureApiError(client.post("/chat/stream", {}));

    expect(error.code).toBe("VALIDATION_ERROR");
    expect(error.message).toBe("请求结构不合法");
    expect(error.requestId).toBe("req-422-detail");
    expect(error.retryable).toBe(false);
  });

  it("normalizes non-JSON 502 response using HTTP fallback code", async () => {
    const client = createHttpClient({
      adapter: rejectingAdapter(502, "<html>Bad Gateway</html>", {
        "x-request-id": "req-502-gateway",
      }),
    });

    const error = await captureApiError(client.get("/health/ready"));

    expect(error.code).toBe("HTTP_502");
    expect(error.requestId).toBe("req-502-gateway");
    expect(error.message).toBe("服务暂时不可用，请稍后重试");
    expect(error.retryable).toBe(true);
  });

  it("keeps request_id null when neither payload nor header provides one", async () => {
    const client = createHttpClient({
      adapter: rejectingAdapter(404, { message: "商品不存在" }),
    });

    const error = await captureApiError(client.get("/products/missing"));

    expect(error.requestId).toBeNull();
    expect(error.code).toBe("HTTP_404");
    expect(error.status).toBe(404);
  });

  it("normalizes timeout errors as retryable TIMEOUT", async () => {
    const adapter: AxiosAdapter = async (config) => {
      throw new AxiosError("timeout of 10ms exceeded", "ECONNABORTED", config);
    };
    const client = createHttpClient({ timeoutMs: 10, adapter });

    const error = await captureApiError(client.get("/slow"));

    expect(error.code).toBe("TIMEOUT");
    expect(error.message).toBe("请求超时，请稍后重试");
    expect(error.requestId).toBeNull();
    expect(error.retryable).toBe(true);
  });

  it("normalizes network failures as retryable NETWORK_ERROR", async () => {
    const adapter: AxiosAdapter = async (config) => {
      throw new AxiosError("Network Error", "ERR_NETWORK", config);
    };
    const client = createHttpClient({ adapter });

    const error = await captureApiError(client.get("/products"));

    expect(error.code).toBe("NETWORK_ERROR");
    expect(error.requestId).toBeNull();
    expect(error.retryable).toBe(true);
  });

  it("normalizes canceled requests without marking them retryable", async () => {
    const adapter: AxiosAdapter = async (config) => {
      throw new AxiosError("canceled", "ERR_CANCELED", config);
    };
    const client = createHttpClient({ adapter });

    const error = await captureApiError(client.get("/products"));

    expect(error.code).toBe("REQUEST_CANCELED");
    expect(error.message).toBe("请求已取消");
    expect(error.requestId).toBeNull();
    expect(error.retryable).toBe(false);
  });
});

describe("normalizeApiError", () => {
  it("passes through an existing ApiError and serializes request_id", () => {
    const original = new ApiError({
      code: "DEPENDENCY_UNAVAILABLE",
      message: "服务暂时不可用，请稍后重试",
      requestId: "req-existing",
      status: 503,
      retryable: true,
    });

    const normalized = normalizeApiError(original);

    expect(normalized).toBe(original);
    expect(original.toJSON()).toEqual({
      code: "DEPENDENCY_UNAVAILABLE",
      message: "服务暂时不可用，请稍后重试",
      request_id: "req-existing",
      status: 503,
      retryable: true,
    });
  });

  it("normalizes unknown thrown values safely", () => {
    const error = normalizeApiError(new Error("secret database dsn"));

    expect(error.code).toBe("UNKNOWN_ERROR");
    expect(error.requestId).toBeNull();
    expect(error.retryable).toBe(false);
    expect(error.message).not.toContain("secret");
  });
});
