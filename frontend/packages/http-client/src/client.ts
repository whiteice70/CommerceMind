import axios, {
  type AxiosAdapter,
  type AxiosInstance,
  type AxiosRequestConfig,
} from "axios";

import { normalizeApiError } from "./normalize";

export interface HttpClientOptions {
  /** API prefix, default `/api/v1`. */
  baseURL?: string;
  timeoutMs?: number;
  headers?: Record<string, string>;
  /** Optional Axios adapter, used by tests and the simulated-error demo. */
  adapter?: AxiosAdapter;
}

export interface RequestOptions {
  headers?: Record<string, string>;
  timeoutMs?: number;
  signal?: AbortSignal;
}

export interface HttpClient {
  readonly baseURL: string;
  get<T>(path: string, options?: RequestOptions): Promise<T>;
  post<T>(path: string, body?: unknown, options?: RequestOptions): Promise<T>;
  put<T>(path: string, body?: unknown, options?: RequestOptions): Promise<T>;
}

const DEFAULT_BASE_URL = "/api/v1";
const DEFAULT_TIMEOUT_MS = 15_000;

function pickRequestConfig(
  method: "GET" | "POST" | "PUT",
  path: string,
  body: unknown,
  options: RequestOptions | undefined,
): AxiosRequestConfig {
  return {
    method,
    url: path,
    data: body,
    headers: options?.headers,
    timeout: options?.timeoutMs,
    signal: options?.signal,
  };
}

/**
 * Shared HTTP client for ordinary JSON APIs.
 *
 * - Base URL defaults to `/api/v1`; callers never pass tenant/thread/tool ids
 *   through the client itself.
 * - Every failure is normalized to ApiError, preserving request_id.
 * - Credentials are never read from or written to storage here.
 */
export function createHttpClient(options: HttpClientOptions = {}): HttpClient {
  const baseURL = options.baseURL ?? DEFAULT_BASE_URL;
  const timeout = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;

  const instance: AxiosInstance = axios.create({
    baseURL,
    timeout,
    headers: {
      Accept: "application/json",
      ...options.headers,
    },
    ...(options.adapter ? { adapter: options.adapter } : {}),
  });

  async function request<T>(config: AxiosRequestConfig): Promise<T> {
    try {
      const response = await instance.request<T>(config);
      return response.data;
    } catch (error) {
      throw normalizeApiError(error);
    }
  }

  return {
    baseURL,
    get: <T>(path: string, requestOptions?: RequestOptions) =>
      request<T>(pickRequestConfig("GET", path, undefined, requestOptions)),
    post: <T>(path: string, body?: unknown, requestOptions?: RequestOptions) =>
      request<T>(pickRequestConfig("POST", path, body, requestOptions)),
    put: <T>(path: string, body?: unknown, requestOptions?: RequestOptions) =>
      request<T>(pickRequestConfig("PUT", path, body, requestOptions)),
  };
}
