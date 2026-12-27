import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { flushPromises, shallowMount } from "@vue/test-utils";
import { useAuthStore } from "@/stores/auth";
import * as settingsApi from "@/api/settings";
import ModelsView from "./ModelsView.vue";
import SetupFrame from "./SetupFrame.vue";

import type { ModelSettings } from "@/api/types";
import { nextSetupStep, visibleProfiles, newProfileKey, systemModelLabel } from "./modelSetup";

describe("model setup progress", () => {
  it("excludes deleted profiles before pagination and keeps creation receipts distinct", () => {
    const profiles = ["deleted", "active", "disabled"].map(status => (
      { status, key_name: status, display_name: "助手" } as ModelSettings["profiles"][number]
    ));
    expect(visibleProfiles(profiles)).toEqual(profiles.slice(1));
    expect(newProfileKey(" deleted ", profiles)).not.toBe("deleted");
    expect(newProfileKey("", profiles)).toBeTruthy();
    expect(newProfileKey("active", profiles)).toBe("active");
    expect(newProfileKey("disabled", profiles)).toBe("disabled");
  });

  it("resumes partial setup, independent of search and credential-only configured flag", () => {
    const s = {configured:true, credential_items:[], profiles:[], bindings:[], search_credential:{status:"missing"}} as unknown as ModelSettings;
    expect(nextSetupStep(s)).toBe(0);
    s.credential_items.push({purpose:"model_api_key",status:"active"} as ModelSettings["credential_items"][number]);
    expect(nextSetupStep(s)).toBe(1);
    s.profiles.push({profile_id:"p",available:true} as ModelSettings["profiles"][number]);
    expect(nextSetupStep(s)).toBe(2);
    s.bindings.push({agent_id:"byq-product",profile_id:"p",effective_source:"personal",available:true} as ModelSettings["bindings"][number]);
    expect(nextSetupStep(s)).toBe(3);
    s.search_credential.status="active";
    expect(nextSetupStep(s)).toBe(4);
    s.profiles[0].available=false;
    expect(nextSetupStep(s)).toBe(1);
    s.credential_items[0].status="disabled";
    expect(nextSetupStep(s)).toBe(0);
  });
});

vi.mock("vue-router", () => ({ useRouter: () => ({}) }));

describe("automatic model onboarding", () => {
  const open = () => shallowMount(ModelsView, { props:{ automatic:true }, global:{ stubs:{
    "el-alert":true, "el-button":true, "el-card":true, "el-dialog":true,
    "el-form":true, "el-form-item":true, "el-input":true, "el-option":true,
    "el-select":true, "el-slider":true, "el-switch":true, "el-table":true,
    "el-table-column":true, "el-tag":true,
  }}});
  const missing = {
    bindings:[{agent_id:"byq-product", effective_source:"system_default"}],
    profiles:[], credential_items:[], providers:[], models:[],
    search_credential:{status:"missing"}, encryption:{configured:true},
  } as unknown as ModelSettings;

  beforeEach(() => {
    setActivePinia(createPinia());
    useAuthStore().setUser({subject:"test",workspace:{workspace_id:"ws"}} as Parameters<ReturnType<typeof useAuthStore>["setUser"]>[0]);
    sessionStorage.clear();
  });
  afterEach(() => { vi.restoreAllMocks(); sessionStorage.clear(); });

  it("waits for a confirmed missing model and respects dismissal across remounts", async () => {
    const read = vi.spyOn(settingsApi,"getModelSettings").mockResolvedValue(missing);
    const view = open();
    expect(view.findComponent(SetupFrame).exists()).toBe(false);
    await flushPromises();
    expect(view.getComponent(SetupFrame).props("step")).toBe(0);
    view.getComponent(SetupFrame).vm.$emit("close");
    view.unmount();
    useAuthStore().modelSetupChecked = "";
    const again = open();
    await flushPromises();
    expect(again.findComponent(SetupFrame).exists()).toBe(false);
    expect(read).toHaveBeenCalledTimes(1);
    again.unmount();
  });
  it("does not prompt on an unavailable settings endpoint", async () => {
    vi.spyOn(settingsApi,"getModelSettings").mockRejectedValue(new Error("offline"));
    const view = open();
    await flushPromises();
    expect(view.findComponent(SetupFrame).exists()).toBe(false);
    view.unmount();
  });
  it("uses a qualified system model without prompting for a personal key", async () => {
    const system = {status:"configured", model:"deepseek-v4.1-flash"} as const;
    vi.spyOn(settingsApi,"getModelSettings").mockResolvedValue({...missing,system_model:system});
    const view = open();
    await flushPromises();
    expect(view.findComponent(SetupFrame).exists()).toBe(false);
    expect(systemModelLabel(system)).toBe("系统默认 · deepseek-v4.1-flash");
    expect(systemModelLabel({status:"missing"})).toBe("未配置模型");
    expect(systemModelLabel({status:"unavailable"})).toContain("暂时无法确认");
    view.unmount();
  });
  it("does not require search when a working personal model is bound", async () => {
    vi.spyOn(settingsApi,"getModelSettings").mockResolvedValue({...missing,
      bindings:[{...missing.bindings[0],available:true,effective_source:"personal",profile_id:"p"}],
      profiles:[{available:true,profile_id:"p"} as ModelSettings["profiles"][number]]});
    const view = open();
    await flushPromises();
    expect(view.findComponent(SetupFrame).exists()).toBe(false);
    view.unmount();
  });
});
