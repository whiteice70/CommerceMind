import type { ApiError } from "@commercemind/http-client";
import { defineStore } from "pinia";

export interface UiApiError {
  code: string;
  message: string;
  requestId: string | null;
  retryable: boolean;
  status: number | null;
}

export const useErrorStore = defineStore("ui-error", {
  state: () => ({
    current: null as UiApiError | null,
  }),
  actions: {
    setApiError(error: ApiError) {
      this.current = {
        code: error.code,
        message: error.message,
        requestId: error.requestId,
        retryable: error.retryable,
        status: error.status,
      };
    },
    clear() {
      this.current = null;
    },
  },
});
