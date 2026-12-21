<script setup lang="ts">
import { formatMinorAmount, type ProductItem } from "../services/chatTypes";

const props = defineProps<{
  batchId: string;
  items: ProductItem[];
  messageSeq?: number | null;
  degraded?: boolean;
}>();

const emit = defineEmits<{
  (event: "ask", batchId: string, position: number): void;
}>();
</script>

<template>
  <section
    class="product-card"
    data-testid="product-card"
    :data-batch-id="props.batchId"
    :data-message-seq="props.messageSeq ?? undefined"
    :aria-label="`商品卡片 ${props.batchId}`"
  >
    <header class="product-card__head">
      <span class="product-card__label">商品卡片 · 当时展示价</span>
      <span class="product-card__tag" data-testid="historical-price-tag">历史快照</span>
      <span v-if="props.degraded" class="product-card__tag" data-testid="degraded-tag">已降级</span>
    </header>
    <ol class="product-list">
      <li
        v-for="item in props.items"
        :key="`${item.position}-${item.sku_id}`"
        class="product-item"
        data-testid="product-item"
        :data-sku="item.sku_id"
        :data-position="item.position"
        :data-price-minor="item.price_minor"
        :data-currency="item.currency"
      >
        <div class="product-item__main">
          <span class="product-item__position">#{{ item.position }}</span>
          <div>
            <strong class="product-item__sku">{{ item.sku_id }}</strong>
            <span class="product-item__title">{{ item.title }}</span>
            <span v-if="item.memory_gb !== null" class="product-item__memory">{{ item.memory_gb }}GB</span>
          </div>
        </div>
        <div class="product-item__side">
          <span class="product-item__price" data-testid="product-price">{{
            formatMinorAmount(item.price_minor, item.currency)
          }}</span>
          <button
            type="button"
            class="product-ask-button"
            :data-testid="`ask-item-${item.position}`"
            @click="emit('ask', props.batchId, item.position)"
          >
            问第{{ item.position }}款
          </button>
        </div>
      </li>
    </ol>
  </section>
</template>
