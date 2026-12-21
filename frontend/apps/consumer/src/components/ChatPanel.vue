<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";

import { useAuthStore } from "../stores/auth";
import { useChatStore } from "../stores/chat";
import ProductCard from "./ProductCard.vue";

const auth = useAuthStore();
const chat = useChatStore();
const route = useRoute();
const router = useRouter();

const draft = ref("");
const messagesEl = ref<HTMLElement | null>(null);

const stageLabels: Record<string, string> = {
  preparing: "正在准备会话",
  sending: "正在提交",
  loading: "正在加载历史",
  started: "请求已受理",
  checking_products: "正在核对商品与价格",
  degraded: "部分结果降级",
  finalizing: "正在保存快照",
  recovering: "正在恢复运行状态",
  completed: "已完成",
  interrupted: "连接中断",
  error: "请求未完成",
};

const stageLabel = computed(
  () => stageLabels[chat.stage] || chat.stage || "处理中",
);

const activeStoreName = computed(() => auth.activeTenant?.name ?? "");

function syncRenderedBatches() {
  const root = messagesEl.value;
  if (!root) {
    return;
  }
  const ids = Array.from(
    root.querySelectorAll<HTMLElement>('[data-testid="product-card"]'),
  )
    .map((element) => element.dataset.batchId ?? "")
    .filter((id) => id.length > 0);
  chat.registerRenderedBatches(ids);
}

watch(
  () => chat.messages,
  async () => {
    await nextTick();
    syncRenderedBatches();
  },
  { deep: true, flush: "post" },
);

watch(
  () => chat.conversationId,
  async (conversationId) => {
    const current =
      typeof route.query.conversation === "string"
        ? route.query.conversation
        : null;
    if (conversationId === current) {
      return;
    }
    const query = { ...route.query };
    if (conversationId) {
      query.conversation = conversationId;
    } else {
      delete query.conversation;
    }
    await router.replace({ path: route.path, query });
  },
);

watch(
  () => auth.epoch,
  async () => {
    chat.resetForAuthChange();
    if (route.query.conversation) {
      const query = { ...route.query };
      delete query.conversation;
      await router.replace({ path: route.path, query });
    }
  },
);

onMounted(async () => {
  if (!auth.isAuthenticated) {
    return;
  }
  const queryConversation =
    typeof route.query.conversation === "string"
      ? route.query.conversation
      : null;
  const pendingConversation = chat.pendingTurn?.conversationId ?? null;
  const target = queryConversation ?? pendingConversation;
  if (!target) {
    return;
  }
  if (chat.conversationId !== target) {
    await chat.openConversation(target);
  }
  if (
    chat.pendingTurn !== null &&
    chat.pendingTurn.conversationId === target &&
    !chat.streaming
  ) {
    await chat.resumePending();
  }
});

async function submit() {
  const text = draft.value;
  if (!text.trim() || chat.streaming || chat.pendingTurn !== null) {
    return;
  }
  draft.value = "";
  await chat.sendMessage(text);
}

async function newConversation() {
  chat.startNewConversation();
  const query = { ...route.query };
  delete query.conversation;
  await router.replace({ path: route.path, query });
}

async function handleAsk(batchId: string, position: number) {
  await chat.askFromCard(batchId, position);
}

async function resume() {
  await chat.resumePending();
}
</script>

<template>
  <section
    class="chat-panel"
    data-testid="chat-panel"
    aria-labelledby="chat-title"
  >
    <header class="chat-panel__head">
      <div>
        <h2 id="chat-title">导购对话</h2>
        <p class="chat-panel__sub" data-testid="chat-context">
          当前店铺：{{ activeStoreName }}
          <template v-if="chat.conversationId">
            · 会话 <code data-testid="conversation-id">{{ chat.conversationId }}</code>
          </template>
        </p>
      </div>
      <button
        type="button"
        class="secondary-button"
        data-testid="new-conversation"
        :disabled="chat.streaming"
        @click="newConversation"
      >
        新会话
      </button>
    </header>

    <div
      v-if="chat.error"
      class="chat-error"
      role="alert"
      data-testid="chat-error"
    >
      <strong>请求未完成：</strong>{{ chat.error.message }}
      <span class="chat-error__meta">
        （{{ chat.error.code }}
        <template v-if="chat.error.requestId">
          · request_id <code data-testid="chat-error-request-id">{{ chat.error.requestId }}</code>
        </template>）
      </span>
    </div>

    <div
      ref="messagesEl"
      class="chat-messages"
      data-testid="chat-messages"
      aria-live="polite"
    >
      <p v-if="chat.messages.length === 0 && !chat.pendingUserText" class="chat-empty" data-testid="chat-empty">
        可以说“6000 以内，写 Python”，随后用“第二款是什么”或补充条件继续。
      </p>
      <article
        v-for="message in chat.messages"
        :key="message.id"
        class="chat-message"
        :class="`chat-message--${message.role}`"
        data-testid="message"
        :data-role="message.role"
        :data-seq="message.seq"
        :data-message-id="message.id"
      >
        <span class="chat-message__role">{{ message.role === "user" ? "你" : "导购" }}</span>
        <p class="chat-message__content">{{ message.content }}</p>
        <ProductCard
          v-if="message.role === 'assistant' && message.snapshot"
          :batch-id="message.snapshot.batch_id"
          :items="message.snapshot.items"
          :message-seq="message.snapshot.message_seq ?? message.seq"
          :degraded="message.snapshot.degraded"
          @ask="handleAsk"
        />
      </article>
      <article
        v-if="chat.pendingUserText"
        class="chat-message chat-message--user chat-message--pending"
        data-testid="pending-user-message"
        data-role="user"
      >
        <span class="chat-message__role">你</span>
        <p class="chat-message__content">{{ chat.pendingUserText }}</p>
      </article>
      <p
        v-if="chat.streaming || chat.interrupted || chat.stage === 'completed'"
        class="chat-stage"
        data-testid="chat-stage"
        :data-stage="chat.stage"
      >
        {{ stageLabel }}
      </p>
    </div>

    <div v-if="chat.pendingTurn && chat.interrupted" class="chat-recovery" data-testid="chat-recovery">
      <p>连接中断，本轮尚未确认完成。恢复时会沿用原消息号，不会重复创建回复。</p>
      <button
        type="button"
        class="primary-button"
        data-testid="resume-turn"
        :disabled="chat.streaming"
        @click="resume"
      >
        {{ chat.streaming ? "恢复中…" : "恢复原请求" }}
      </button>
    </div>

    <form class="chat-form" @submit.prevent="submit">
      <label class="chat-form__label" for="chat-input">继续描述你的需求</label>
      <div class="chat-form__row">
        <input
          id="chat-input"
          v-model="draft"
          type="text"
          maxlength="8000"
          autocomplete="off"
          data-testid="chat-input"
          placeholder="例如：第二款是什么 / 内存至少 32GB"
          :disabled="chat.streaming || chat.pendingTurn !== null"
        />
        <button
          type="submit"
          class="primary-button"
          data-testid="chat-send"
          :disabled="chat.streaming || chat.pendingTurn !== null || !draft.trim()"
        >
          {{ chat.streaming ? "处理中…" : "发送" }}
        </button>
      </div>
    </form>
  </section>
</template>
