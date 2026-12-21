<script setup lang="ts">
import { storeToRefs } from "pinia";

import { useErrorStore } from "../stores/error";

const errorStore = useErrorStore();
const { current } = storeToRefs(errorStore);
</script>

<template>
  <section
    v-if="current"
    class="api-error"
    role="alert"
    data-testid="api-error"
  >
    <div class="api-error__head">
      <strong>请求未完成</strong>
      <button
        type="button"
        class="link-button"
        data-testid="dismiss-error"
        @click="errorStore.clear()"
      >
        关闭
      </button>
    </div>
    <p class="api-error__message">{{ current.message }}</p>
    <dl class="api-error__meta">
      <div>
        <dt>错误码</dt>
        <dd data-testid="error-code">{{ current.code }}</dd>
      </div>
      <div>
        <dt>request_id</dt>
        <dd>
          <code data-testid="request-id">{{
            current.requestId ?? "未提供"
          }}</code>
        </dd>
      </div>
      <div v-if="current.retryable">
        <dt>重试</dt>
        <dd>可稍后重试</dd>
      </div>
    </dl>
  </section>
</template>
