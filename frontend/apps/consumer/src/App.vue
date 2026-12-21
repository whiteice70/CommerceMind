<script setup lang="ts">
import { onMounted } from "vue";
import { RouterView } from "vue-router";

import ApiErrorBanner from "./components/ApiErrorBanner.vue";
import { useAuthStore } from "./stores/auth";

const auth = useAuthStore();

onMounted(() => {
  void auth.bootstrap();
});
</script>

<template>
  <div class="app-shell">
    <header class="site-header">
      <div class="brand">
        CommerceMind <span class="brand-sub">消费者端</span>
      </div>
      <span class="env-pill">本地演示 · fixture</span>
    </header>
    <main class="page">
      <ApiErrorBanner />
      <RouterView />
    </main>
  </div>
</template>
