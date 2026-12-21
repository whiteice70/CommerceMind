import { normalizeApiError } from "@commercemind/http-client";
import { defineStore } from "pinia";

import {
  authApi,
  type AuthApi,
  type AuthSessionResponse,
  type AuthUser,
  type LoginRequest,
  type StoreInfo,
} from "../services/authApi";
import { toUiError, type UiApiError } from "./error";

export type AuthStatus = "anonymous" | "selecting_store" | "authenticated";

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

function cloneStore(store: StoreInfo): StoreInfo {
  return { ...store };
}

export const useAuthStore = defineStore("auth", {
  state: () => ({
    status: "anonymous" as AuthStatus,
    user: null as AuthUser | null,
    stores: [] as StoreInfo[],
    activeTenant: null as StoreInfo | null,
    sessionVersion: 0,
    accessToken: null as string | null,
    csrfToken: null as string | null,
    /** Monotonic epoch invalidates all in-flight reads after any auth transition. */
    epoch: 0,
    loading: false,
    error: null as UiApiError | null,
    staleResponsesIgnored: 0,
  }),
  getters: {
    isAuthenticated: (state) => state.status === "authenticated",
    currentEpoch: (state) => state.epoch,
  },
  actions: {
    _clearSessionFields() {
      this.user = null;
      this.stores = [];
      this.activeTenant = null;
      this.sessionVersion = 0;
      this.accessToken = null;
      this.csrfToken = null;
    },
    _applySession(response: AuthSessionResponse) {
      this.status = "authenticated";
      if (response.user) {
        this.user = { ...response.user };
      }
      this.stores = response.stores.map(cloneStore);
      this.activeTenant = cloneStore(response.active_tenant);
      this.sessionVersion = response.session_version;
      this.accessToken = response.access_token;
      this.csrfToken = response.csrf_token;
      this.error = null;
    },
    _invalidateSession(error?: UiApiError) {
      this.epoch += 1;
      this._clearSessionFields();
      this.status = "anonymous";
      this.loading = false;
      if (error) {
        this.error = error;
      }
    },
    async login(
      email: string,
      password: string,
      tenantId?: string,
      api: AuthApi = authApi,
    ) {
      const operationEpoch = ++this.epoch;
      this.loading = true;
      this.error = null;
      this.status = "anonymous";
      this._clearSessionFields();
      const payload: LoginRequest = { email, password };
      if (tenantId) {
        payload.tenant_id = tenantId;
      }
      try {
        const response = await api.login(payload);
        if (this.epoch !== operationEpoch) {
          this.staleResponsesIgnored += 1;
          return;
        }
        if ("requires_store_selection" in response) {
          this.status = "selecting_store";
          this.user = { ...response.user };
          this.stores = response.stores.map(cloneStore);
          return;
        }
        this._applySession(response);
      } catch (error) {
        if (this.epoch !== operationEpoch) {
          this.staleResponsesIgnored += 1;
          return;
        }
        this.status = "anonymous";
        this.error = toUiError(normalizeApiError(error));
      } finally {
        if (this.epoch === operationEpoch) {
          this.loading = false;
        }
      }
    },
    async switchTenant(tenantId: string, api: AuthApi = authApi) {
      if (
        this.status !== "authenticated" ||
        !this.accessToken ||
        !this.csrfToken
      ) {
        return;
      }
      const snapshot = {
        access_token: this.accessToken,
        csrf_token: this.csrfToken,
        session_version: this.sessionVersion,
      };
      // Bump epoch before waiting so late responses from the old store are dropped.
      const operationEpoch = ++this.epoch;
      this.loading = true;
      this.error = null;
      try {
        const response = await api.switchTenant(tenantId, snapshot);
        if (this.epoch !== operationEpoch) {
          this.staleResponsesIgnored += 1;
          return;
        }
        this._applySession(response);
      } catch (error) {
        if (this.epoch !== operationEpoch) {
          this.staleResponsesIgnored += 1;
          return;
        }
        const apiError = normalizeApiError(error);
        const uiError = toUiError(apiError);
        if (INVALID_SESSION_CODES.has(apiError.code)) {
          this._invalidateSession(uiError);
        } else {
          this.error = uiError;
        }
      } finally {
        if (this.epoch === operationEpoch) {
          this.loading = false;
        }
      }
    },
    async refresh(api: AuthApi = authApi) {
      if (!this.csrfToken) {
        return;
      }
      const csrf = this.csrfToken;
      const operationEpoch = ++this.epoch;
      this.loading = true;
      this.error = null;
      try {
        const response = await api.refresh(csrf);
        if (this.epoch !== operationEpoch) {
          this.staleResponsesIgnored += 1;
          return;
        }
        this._applySession(response);
      } catch (error) {
        if (this.epoch !== operationEpoch) {
          this.staleResponsesIgnored += 1;
          return;
        }
        const apiError = normalizeApiError(error);
        const uiError = toUiError(apiError);
        if (INVALID_SESSION_CODES.has(apiError.code)) {
          this._invalidateSession(uiError);
        } else {
          this.error = uiError;
        }
      } finally {
        if (this.epoch === operationEpoch) {
          this.loading = false;
        }
      }
    },
    async logout(api: AuthApi = authApi) {
      const snapshot = {
        accessToken: this.accessToken,
        csrfToken: this.csrfToken,
      };
      // Clear private state immediately; late responses and errors are stale.
      this.epoch += 1;
      this._clearSessionFields();
      this.status = "anonymous";
      this.loading = false;
      this.error = null;
      try {
        await api.logout(snapshot);
      } catch {
        // Local logout is authoritative; server session will expire or be revoked.
      }
    },
    clearSession() {
      this._invalidateSession();
    },
    /** Capture before starting a read; pass to commitIfCurrent when it resolves. */
    beginRequest(): number {
      return this.epoch;
    },
    commitIfCurrent(epoch: number, apply: () => void): boolean {
      if (this.status !== "authenticated" || this.epoch !== epoch) {
        this.staleResponsesIgnored += 1;
        return false;
      }
      apply();
      return true;
    },
    /**
     * Suppress errors from stale epochs and invalidate private state on
     * revoked/expired sessions. Returns true when a session was invalidated.
     */
    handleAuthError(error: unknown, epoch?: number): boolean {
      if (epoch !== undefined && this.epoch !== epoch) {
        this.staleResponsesIgnored += 1;
        return false;
      }
      const apiError = normalizeApiError(error);
      const uiError = toUiError(apiError);
      if (INVALID_SESSION_CODES.has(apiError.code)) {
        this._invalidateSession(uiError);
        return true;
      }
      this.error = uiError;
      return false;
    },
  },
});
