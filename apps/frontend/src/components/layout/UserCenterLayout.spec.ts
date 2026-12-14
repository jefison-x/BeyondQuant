import { defineComponent, h } from "vue";
import { createPinia } from "pinia";
import { useAuthStore } from "@/stores/auth";
import { mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import UserCenterLayout from "./UserCenterLayout.vue";

const push = vi.fn();

vi.mock("vue-router", () => ({
  useRoute: () => ({ path: "/user/reset" }),
  useRouter: () => ({ push }),
}));

describe("UserCenterLayout navigation", () => {
  it.each([
    { research: true, operations: false },
    { research: false, operations: true },
    { research: true, operations: true },
    { research: false, operations: false },
  ])("shows reset and authorized sections on desktop and mobile for %o", ({ research, operations }) => {
    const pinia = createPinia();
    useAuthStore(pinia).setUser({
      subject: "navigation-test",
      research_sync_groups: [
        ...(research ? ["research" as const] : []),
        ...(operations ? ["operations" as const] : []),
      ],
      workspace: {
        contract: "personal-workspace.v1", workspace_id: "workspace_test",
        kind: "personal", display_name: "测试工作区", role: "owner",
      },
    });
    const wrapper = mount(UserCenterLayout, {
      global: {
        plugins: [pinia],
        stubs: {
          RouterView: true,
          RouterLink: defineComponent({
            props: { to: { type: String, required: true } },
            setup(props, { slots }) {
              return () => h("a", { href: props.to }, slots.default?.());
            },
          }),
          "el-select": { props: ["modelValue"], template: "<select :value='modelValue'><slot /></select>" },
          "el-option": { props: ["label", "value"], template: "<option :value='value'>{{ label }}</option>" },
        },
      },
    });

    for (const [path, visible] of [["research-sync", research], ["sync-operations", operations]] as const) {
      expect(wrapper.find(`a[href="/user/${path}"]`).exists()).toBe(visible);
      expect(wrapper.find(`select option[value="/user/${path}"]`).exists()).toBe(visible);
    }
    expect(wrapper.find('a[href="/user/reset"]').text()).toContain("重置工作区");
    expect(wrapper.find('select option[value="/user/reset"]').text()).toBe("重置工作区");
  });
});
