import type { ModelProfile, ModelSettings } from "@/api/types";

export const steps = ["模型服务", "模型档案", "默认模型", "联网搜索", "配置概览"];

export function visibleProfiles(profiles: ModelProfile[]) {
  return profiles.filter(profile => profile.status !== "deleted");
}

export function newProfileKey(requested: string, profiles: ModelProfile[]) {
  const key = requested.trim();
  // A deleted profile still owns its creation receipt. Never reuse that identity.
  if (key && !profiles.some(p => p.key_name === key && p.status === "deleted")) return key;
  return "profile-" + crypto.randomUUID();
}

export function boundProfile(settings: ModelSettings) {
  const binding = settings.bindings.find(item => item.agent_id === "byq-product");
  return binding?.available && binding.effective_source === "personal"
    ? visibleProfiles(settings.profiles).find(profile => profile.available && profile.profile_id === binding.profile_id)
    : undefined;
}

export function systemModelLabel(system: ModelSettings["system_model"]) {
  if (system?.status === "configured") return "系统默认 · " + system.model;
  return system?.status === "missing" ? "未配置模型" : "系统默认模型暂时无法确认";
}

export function hasSystemDefault(settings: ModelSettings) {
  return settings.system_model?.status === "configured" && settings.bindings.some(
    item => item.agent_id === "byq-product" && item.effective_source === "system_default" && !item.profile_id,
  );
}

export function nextSetupStep(settings: ModelSettings) {
  if (boundProfile(settings)) return settings.search_credential.status === "active" ? 4 : 3;
  if (visibleProfiles(settings.profiles).some(profile => profile.available)) return 2;
  return settings.credential_items.some(item => item.purpose === "model_api_key" && item.status === "active") ? 1 : 0;
}
