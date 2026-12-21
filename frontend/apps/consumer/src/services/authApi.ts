import type { HttpClient } from "@commercemind/http-client";

import { apiClient } from "./http";

export interface StoreInfo {
  tenant_id: string;
  slug: string;
  name: string;
  role: string;
}

export interface AuthUser {
  id: string;
  email: string;
  display_name: string;
}

export interface LoginRequest {
  email: string;
  password: string;
  tenant_id?: string;
}

export interface LoginSelectionResponse {
  requires_store_selection: true;
  user: AuthUser;
  stores: StoreInfo[];
}

export interface AuthSessionResponse {
  token_type: "bearer";
  access_token: string;
  expires_in: number;
  session_version: number;
  csrf_token: string;
  user?: AuthUser;
  user_id?: string;
  active_tenant: StoreInfo;
  stores: StoreInfo[];
}

export type LoginResponse = LoginSelectionResponse | AuthSessionResponse;

export interface SwitchPayload {
  access_token: string;
  csrf_token: string;
  session_version: number;
}

export interface SessionInfoResponse {
  user_id: string;
  session_id: string;
  session_version: number;
  role: string;
  active_tenant: StoreInfo;
  stores: StoreInfo[];
  permissions: string[];
  expires_at: string;
  request_id?: string;
}

export interface AuthApi {
  login(payload: LoginRequest): Promise<LoginResponse>;
  refresh(csrfToken: string): Promise<AuthSessionResponse>;
  switchTenant(
    tenantId: string,
    payload: SwitchPayload,
  ): Promise<AuthSessionResponse>;
  logout(payload: {
    accessToken: string | null;
    csrfToken: string | null;
  }): Promise<{ logged_out: boolean }>;
  getSession(accessToken: string): Promise<SessionInfoResponse>;
}

export function createAuthApi(client: HttpClient): AuthApi {
  return {
    login: (payload) => client.post<LoginResponse>("/auth/login", payload),
    refresh: (csrfToken) =>
      client.post<AuthSessionResponse>("/auth/refresh", undefined, {
        headers: { "X-CSRF-Token": csrfToken },
      }),
    switchTenant: (tenantId, payload) =>
      client.post<AuthSessionResponse>(
        "/auth/switch",
        { tenant_id: tenantId },
        {
          headers: {
            Authorization: `Bearer ${payload.access_token}`,
            "X-CSRF-Token": payload.csrf_token,
          },
        },
      ),
    logout: (payload) => {
      const headers: Record<string, string> = {};
      if (payload.csrfToken) {
        headers["X-CSRF-Token"] = payload.csrfToken;
      }
      if (payload.accessToken) {
        headers.Authorization = `Bearer ${payload.accessToken}`;
      }
      return client.post<{ logged_out: boolean }>("/auth/logout", undefined, {
        headers,
      });
    },
    getSession: (accessToken) =>
      client.get<SessionInfoResponse>("/auth/session", {
        headers: { Authorization: `Bearer ${accessToken}` },
      }),
  };
}

export const authApi = createAuthApi(apiClient);
