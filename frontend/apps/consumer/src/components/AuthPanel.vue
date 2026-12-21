<script setup lang="ts">
import { computed, ref } from "vue";

import { useAuthStore } from "../stores/auth";

const auth = useAuthStore();
const email = ref("");
const password = ref("");

const otherStores = computed(() =>
  auth.stores.filter(
    (store) => store.tenant_id !== auth.activeTenant?.tenant_id,
  ),
);

const roleLabels: Record<string, string> = {
  consumer: "消费者",
  operator: "运营",
  support: "客服",
  tenant_admin: "租户管理员",
  platform_admin: "平台管理员",
};

function roleLabel(role: string): string {
  return roleLabels[role] ?? role;
}

async function submitLogin() {
  await auth.login(email.value, password.value);
}

async function selectStore(tenantId: string) {
  await auth.login(email.value, password.value, tenantId);
}

async function switchStore(tenantId: string) {
  await auth.switchTenant(tenantId);
}

async function logout() {
  await auth.logout();
  password.value = "";
}
</script>

<template>
  <section class="auth-card" aria-labelledby="auth-title" data-testid="auth-panel">
    <div class="auth-card__head">
      <h2 id="auth-title">账号与店铺</h2>
      <span v-if="auth.isAuthenticated" class="status-tag">已登录</span>
    </div>

    <p v-if="auth.error" class="auth-error" role="alert" data-testid="auth-error">
      {{ auth.error.message }}（{{ auth.error.code }}）
    </p>

    <form
      v-if="auth.status === 'anonymous'"
      class="auth-form"
      @submit.prevent="submitLogin"
    >
      <label>
        邮箱
        <input
          v-model="email"
          type="email"
          required
          autocomplete="username"
          data-testid="login-email"
        />
      </label>
      <label>
        密码
        <input
          v-model="password"
          type="password"
          required
          autocomplete="current-password"
          data-testid="login-password"
        />
      </label>
      <button
        type="submit"
        class="primary-button"
        :disabled="auth.loading"
        data-testid="login-submit"
      >
        {{ auth.loading ? "登录中…" : "登录" }}
      </button>
    </form>

    <div v-else-if="auth.status === 'selecting_store'" data-testid="store-selection">
      <p class="auth-hint">
        {{ auth.user?.display_name }}，请选择要进入的店铺：
      </p>
      <div class="store-list">
        <button
          v-for="store in auth.stores"
          :key="store.tenant_id"
          type="button"
          class="store-button"
          :data-testid="`store-option-${store.slug}`"
          :disabled="auth.loading"
          @click="selectStore(store.tenant_id)"
        >
          {{ store.name }} · {{ roleLabel(store.role) }}
        </button>
      </div>
    </div>

    <div v-else class="auth-session" data-testid="auth-session">
      <p class="auth-hint">
        <strong>{{ auth.activeTenant?.name }}</strong>
        · {{ roleLabel(auth.activeTenant?.role ?? "") }}
        · 会话版本
        <span data-testid="session-version">{{ auth.sessionVersion }}</span>
      </p>
      <div v-if="otherStores.length" class="store-list">
        <button
          v-for="store in otherStores"
          :key="store.tenant_id"
          type="button"
          class="store-button"
          :data-testid="`switch-${store.slug}`"
          :disabled="auth.loading"
          @click="switchStore(store.tenant_id)"
        >
          切到 {{ store.name }}
        </button>
      </div>
      <div class="auth-actions">
        <button
          type="button"
          class="link-button"
          :disabled="auth.loading"
          data-testid="logout-button"
          @click="logout"
        >
          退出登录
        </button>
      </div>
    </div>
  </section>
</template>
