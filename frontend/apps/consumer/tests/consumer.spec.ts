import { flushPromises, mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { createMemoryHistory } from "vue-router";
import { describe, expect, it } from "vitest";

import App from "../src/App.vue";
import { createAppRouter } from "../src/router";
import { SIMULATED_REQUEST_ID } from "../src/services/demoClient";

async function mountConsumer() {
  const router = createAppRouter(createMemoryHistory());
  await router.push("/");
  await router.isReady();
  return mount(App, {
    global: {
      plugins: [createPinia(), router],
    },
  });
}

describe("consumer entry", () => {
  it("renders the home entry with simulated error trigger", async () => {
    const wrapper = await mountConsumer();

    expect(wrapper.text()).toContain("CommerceMind");
    expect(wrapper.text()).toContain("先看懂，再下单。");
    expect(wrapper.find('[data-testid="simulate-error"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="api-error"]').exists()).toBe(false);
  });

  it("displays request_id when simulated 503 passes through shared HTTP client", async () => {
    const wrapper = await mountConsumer();

    await wrapper.get('[data-testid="simulate-error"]').trigger("click");
    await flushPromises();

    const alert = wrapper.get('[data-testid="api-error"]');
    expect(alert.attributes("role")).toBe("alert");
    expect(alert.text()).toContain("请求未完成");
    expect(alert.text()).toContain("服务暂时不可用，请稍后重试");
    expect(alert.text()).toContain("request_id");
    expect(alert.text()).toContain("可稍后重试");
    expect(wrapper.get('[data-testid="error-code"]').text()).toBe(
      "DEPENDENCY_UNAVAILABLE",
    );
    expect(wrapper.get('[data-testid="request-id"]').text()).toBe(
      SIMULATED_REQUEST_ID,
    );
    expect(alert.text()).not.toContain("模拟依赖不可用");
  });

  it("clears the error banner when dismissed", async () => {
    const wrapper = await mountConsumer();

    await wrapper.get('[data-testid="simulate-error"]').trigger("click");
    await flushPromises();
    expect(wrapper.find('[data-testid="api-error"]').exists()).toBe(true);

    await wrapper.get('[data-testid="dismiss-error"]').trigger("click");

    expect(wrapper.find('[data-testid="api-error"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="simulate-error"]').exists()).toBe(true);
  });
});
