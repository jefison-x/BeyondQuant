import { createPinia, setActivePinia } from "pinia";
import { expect, it } from "vitest";
import { useAuthStore } from "@/stores/auth";
import router from "./index";

it("keeps old data links readable without exposing system settings", async () => {
  setActivePinia(createPinia());
  const auth = useAuthStore();
  await router.push("/data-center/macro");
  expect(router.currentRoute.value.name).toBe("login");
  auth.setUser({
    subject: "reader", role: "user",
    workspace: { contract: "personal-workspace.v1", workspace_id: "reader",
      kind: "personal", display_name: "读者", role: "owner" },
  });
  for (const tab of ["macro", "funds"]) {
    await router.push("/data-center/" + tab);
    expect(router.currentRoute.value.path).toBe("/data-center/" + tab);
    await router.push("/settings/system/data?tab=" + tab);
    expect(router.currentRoute.value.name).toBe("agent");
  }
  auth.setUser({ ...auth.user!, role: "admin" });
  for (const tab of ["macro", "funds"]) {
    await router.push("/data-center/" + tab);
    expect(router.currentRoute.value.fullPath).toBe("/settings/system/data?tab=" + tab);
  }
}, 30000);
