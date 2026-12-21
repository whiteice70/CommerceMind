import { ApiError } from "@commercemind/http-client";
import { createPinia, setActivePinia } from "pinia";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type {
  AuthApi,
  AuthSessionResponse,
  LoginSelectionResponse,
  StoreInfo,
} from "../src/services/authApi";
import { useAuthStore } from "../src/stores/auth";

const storeA: StoreInfo = {
  tenant_id: "t-a",
  slug: "shop-a",
  name: "店铺 A",
  role: "consumer",
};
const storeB: StoreInfo = {
  tenant_id: "t-b",
  slug: "shop-b",
  name: "店铺 B",
  role: "operator",
};
const user = {
  id: "u-alice",
  email: "alice@example.test",
  display_name: "Alice",
};

const selection: LoginSelectionResponse = {
  requires_store_selection: true,
  user,
  stores: [storeA, storeB],
};

const sessionA: AuthSessionResponse = {
  token_type: "bearer",
  access_token: "access-a-v1",
  expires_in: 900,
  session_version: 1,
  csrf_token: "csrf-a-v1",
  user,
  active_tenant: storeA,
  stores: [storeA, storeB],
};

const sessionB: AuthSessionResponse = {
  token_type: "bearer",
  access_token: "access-b-v2",
  expires_in: 900,
  session_version: 2,
  csrf_token: "csrf-b-v2",
  user_id: user.id,
  active_tenant: storeB,
  stores: [storeA, storeB],
};

function makeApi() {
  const login = vi.fn();
  const refresh = vi.fn();
  const switchTenant = vi.fn();
  const logout = vi.fn();
  const getSession = vi.fn();
  const api: AuthApi = { login, refresh, switchTenant, logout, getSession };
  return { api, login, refresh, switchTenant, logout, getSession };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("auth store session versioning", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it("handles multi-store login selection then selected store", async () => {
    const { api, login } = makeApi();
    const password = "local-password-not-stored";
    login.mockResolvedValueOnce(selection).mockResolvedValueOnce(sessionA);
    const store = useAuthStore();

    await store.login("alice@example.test", password, undefined, api);

    expect(store.status).toBe("selecting_store");
    expect(store.stores.map((item) => item.slug)).toEqual(["shop-a", "shop-b"]);
    expect(store.accessToken).toBeNull();
    expect(JSON.stringify(store.$state)).not.toContain(password);

    await store.login("alice@example.test", password, "t-a", api);

    expect(store.status).toBe("authenticated");
    expect(store.activeTenant?.slug).toBe("shop-a");
    expect(store.sessionVersion).toBe(1);
    expect(store.accessToken).toBe("access-a-v1");
    expect(store.csrfToken).toBe("csrf-a-v1");
    expect(store.user?.email).toBe("alice@example.test");
    expect(login).toHaveBeenLastCalledWith({
      email: "alice@example.test",
      password,
      tenant_id: "t-a",
    });
    expect(JSON.stringify(store.$state)).not.toContain(password);
  });

  it("drops late responses from the old store after switching", async () => {
    const { api, login, switchTenant } = makeApi();
    login.mockResolvedValueOnce(sessionA);
    const pendingSwitch = deferred<AuthSessionResponse>();
    switchTenant.mockReturnValueOnce(pendingSwitch.promise);
    const store = useAuthStore();
    await store.login("alice@example.test", "pw", "t-a", api);

    const oldEpoch = store.beginRequest();
    const switchPromise = store.switchTenant("t-b", api);

    // Epoch moves immediately when switching starts.
    expect(store.epoch).toBeGreaterThan(oldEpoch);
    const staleApply = vi.fn();
    expect(store.commitIfCurrent(oldEpoch, staleApply)).toBe(false);
    expect(staleApply).not.toHaveBeenCalled();
    expect(store.staleResponsesIgnored).toBe(1);

    pendingSwitch.resolve(sessionB);
    await switchPromise;

    expect(store.status).toBe("authenticated");
    expect(store.activeTenant?.slug).toBe("shop-b");
    expect(store.activeTenant?.role).toBe("operator");
    expect(store.sessionVersion).toBe(2);
    expect(store.accessToken).toBe("access-b-v2");
    expect(store.csrfToken).toBe("csrf-b-v2");
    expect(switchTenant).toHaveBeenCalledWith("t-b", {
      access_token: "access-a-v1",
      csrf_token: "csrf-a-v1",
      session_version: 1,
    });
    expect(store.commitIfCurrent(oldEpoch, staleApply)).toBe(false);
    expect(staleApply).not.toHaveBeenCalled();

    const currentEpoch = store.beginRequest();
    const freshApply = vi.fn();
    expect(store.commitIfCurrent(currentEpoch, freshApply)).toBe(true);
    expect(freshApply).toHaveBeenCalledTimes(1);
  });

  it("clears private state on logout and ignores late responses", async () => {
    const { api, login, logout } = makeApi();
    login.mockResolvedValueOnce(sessionA);
    logout.mockResolvedValue({ logged_out: true });
    const store = useAuthStore();
    await store.login("alice@example.test", "pw", "t-a", api);
    const oldEpoch = store.beginRequest();

    await store.logout(api);

    expect(store.status).toBe("anonymous");
    expect(store.user).toBeNull();
    expect(store.stores).toEqual([]);
    expect(store.activeTenant).toBeNull();
    expect(store.sessionVersion).toBe(0);
    expect(store.accessToken).toBeNull();
    expect(store.csrfToken).toBeNull();
    const lateApply = vi.fn();
    expect(store.commitIfCurrent(oldEpoch, lateApply)).toBe(false);
    expect(lateApply).not.toHaveBeenCalled();
    expect(logout).toHaveBeenCalledWith({
      accessToken: "access-a-v1",
      csrfToken: "csrf-a-v1",
    });
  });

  it("revocation clears the session and stale errors cannot clear a new store", async () => {
    const { api, login, switchTenant } = makeApi();
    login.mockResolvedValueOnce(sessionA);
    const store = useAuthStore();
    await store.login("alice@example.test", "pw", "t-a", api);

    const oldEpoch = store.beginRequest();
    const revoked = new ApiError({
      code: "ACCESS_TOKEN_REVOKED",
      message: "登录状态已失效，请重新登录",
      status: 401,
      requestId: "req-revoked",
    });
    expect(store.handleAuthError(revoked, oldEpoch)).toBe(true);
    expect(store.status).toBe("anonymous");
    expect(store.accessToken).toBeNull();
    expect(store.activeTenant).toBeNull();
    expect(store.error?.code).toBe("ACCESS_TOKEN_REVOKED");
    expect(store.error?.requestId).toBe("req-revoked");

    // A stale error from before a switch must not clear the new store session.
    login.mockResolvedValueOnce(sessionA);
    switchTenant.mockResolvedValueOnce(sessionB);
    await store.login("alice@example.test", "pw", "t-a", api);
    const preSwitchEpoch = store.beginRequest();
    await store.switchTenant("t-b", api);
    expect(store.activeTenant?.slug).toBe("shop-b");
    expect(store.handleAuthError(revoked, preSwitchEpoch)).toBe(false);
    expect(store.status).toBe("authenticated");
    expect(store.activeTenant?.slug).toBe("shop-b");
    expect(store.error).toBeNull();
  });

  it("rotates session tokens on refresh only within the same epoch", async () => {
    const { api, login, refresh } = makeApi();
    login.mockResolvedValueOnce(sessionA);
    refresh.mockResolvedValueOnce({
      ...sessionA,
      access_token: "access-a-refreshed",
      csrf_token: "csrf-a-refreshed",
    });
    const store = useAuthStore();
    await store.login("alice@example.test", "pw", "t-a", api);

    await store.refresh(api);

    expect(store.accessToken).toBe("access-a-refreshed");
    expect(store.csrfToken).toBe("csrf-a-refreshed");
    expect(store.activeTenant?.slug).toBe("shop-a");
    expect(store.sessionVersion).toBe(1);
    expect(refresh).toHaveBeenCalledWith("csrf-a-v1");
  });
});
