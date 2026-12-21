import { createHttpClient } from "@commercemind/http-client";
import {
  AxiosError,
  AxiosHeaders,
  type AxiosAdapter,
  type AxiosResponse,
} from "axios";

/** Deterministic request_id used only by the M0-04 simulated 503 demo. */
export const SIMULATED_REQUEST_ID = "req-sim-7f3a9c21";

const simulatedFailureAdapter: AxiosAdapter = async (config) => {
  const payload = {
    error: {
      code: "DEPENDENCY_UNAVAILABLE",
      message: "模拟依赖不可用",
      request_id: SIMULATED_REQUEST_ID,
      retryable: true,
    },
  };
  const response: AxiosResponse = {
    data: payload,
    status: 503,
    statusText: "Service Unavailable",
    headers: new AxiosHeaders({
      "content-type": "application/json",
      "x-request-id": SIMULATED_REQUEST_ID,
    }),
    config,
  };
  throw new AxiosError(
    "Request failed with status code 503",
    "ERR_BAD_RESPONSE",
    config,
    null,
    response,
  );
};

/**
 * Demo-only client that runs the real shared HTTP client error pipeline
 * against a simulated 503 response until backend endpoints are available.
 */
export const demoClient = createHttpClient({
  baseURL: "/api/v1",
  adapter: simulatedFailureAdapter,
});
