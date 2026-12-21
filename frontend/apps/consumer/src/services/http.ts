import { createHttpClient } from "@commercemind/http-client";

/** Shared JSON API client for the consumer entry. */
export const apiClient = createHttpClient({
  baseURL: "/api/v1",
  timeoutMs: 15_000,
});
