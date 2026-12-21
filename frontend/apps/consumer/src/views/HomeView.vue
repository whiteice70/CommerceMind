<script setup lang="ts">
import { normalizeApiError } from "@commercemind/http-client";
import { ref } from "vue";

import AuthPanel from "../components/AuthPanel.vue";
import ChatPanel from "../components/ChatPanel.vue";
import { useAuthStore } from "../stores/auth";
import {
  SIMULATED_REQUEST_ID,
  demoClient,
} from "../services/demoClient";
import { useErrorStore } from "../stores/error";

const errorStore = useErrorStore();
const auth = useAuthStore();
const loading = ref(false);

async function simulateApiFailure() {
  errorStore.clear();
  loading.value = true;
  try {
    await demoClient.get("/products/P02");
  } catch (error) {
    errorStore.setApiError(normalizeApiError(error));
  } finally {
    loading.value = false;
  }
}
</script>

<template>
  <section class="hero">
    <p class="eyebrow">Demo A · 消费者入口</p>
    <h1>先看懂，再下单。</h1>
    <p class="lead">
      双店导购、真实价格核验与会话恢复。登录后即可开始对话，切换店铺会清空本标签页的旧会话引用。
    </p>
  </section>

  <AuthPanel />

  <ChatPanel v-if="auth.isAuthenticated" />

  <section class="grid" aria-label="后续能力">
    <article class="feature-card">
      <h2>规则导购</h2>
      <p>按预算、用途和库存给出可解释的商品组合。</p>
      <span class="status-tag">后续里程碑</span>
    </article>
    <article class="feature-card">
      <h2>价格核验</h2>
      <p>金额统一为最小货币单位，展示价格与实时核价分离。</p>
      <span class="status-tag">后续里程碑</span>
    </article>
    <article class="feature-card">
      <h2>会话恢复</h2>
      <p>断线后按消息号与批次恢复，避免重复提交。</p>
      <span class="status-tag">后续里程碑</span>
    </article>
  </section>

  <section class="demo-card" aria-labelledby="sim-title">
    <div>
      <h2 id="sim-title">客户端错误链路演示</h2>
      <p>
        点击后调用共享 HTTP 客户端，并通过 Axios
        适配器模拟 503 响应（request_id：<code>{{
          SIMULATED_REQUEST_ID
        }}</code>）。
      </p>
    </div>
    <button
      type="button"
      class="primary-button"
      data-testid="simulate-error"
      :disabled="loading"
      @click="simulateApiFailure"
    >
      {{ loading ? "请求中…" : "模拟接口错误（503）" }}
    </button>
  </section>
</template>
