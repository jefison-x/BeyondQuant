<script setup lang="ts">
import SetupFrame from "./SetupFrame.vue";
import { useRouter } from "vue-router";
import { boundProfile, nextSetupStep, visibleProfiles, newProfileKey, systemModelLabel, hasSystemDefault } from "./modelSetup";
import { computed, onMounted, reactive, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import {
  assertSearchCredentialMutation, assertSearchCredentialReceipt, createModelCredential, createModelProfile, deleteModelProfile, disableModelProfile, enableModelProfile, getModelSettings,
  revokeModelCredential, updateModelBinding, updateModelCredential, reconcileModelCredential, SettingsRequestError, getModelProfileReceipt, getModelCommandReceipt, discoverModelCredentialModels,
} from "@/api/settings";
import type { CredentialPurpose, ModelCredential, ModelProfile, ModelSettings, SearchCredentialSettings } from "@/api/types";
import ListFilterPagination from "@/components/ui/ListFilterPagination.vue";
import { useFilteredPagination } from "@/composables/useFilteredPagination";

import {useAuthStore} from '@/stores/auth';
import {beginCredentialWrite,credentialWriteScope,readCredentialWrite,finishCredentialWrite,type CredentialWrite} from '@/api/credentialSubmission';
import {beginProfileSubmission,readProfileSubmission,finishProfileSubmission,confirmProfileReceipt,type ProfileInput} from '@/api/profileSubmission';
import {beginModelCommand,readModelCommand,finishModelCommand,confirmModelCommand,type ModelCommand} from '@/api/modelCommand';
const pendingModelCommand=ref<ModelCommand|null>(null);
const pendingProfile=ref<ProfileInput|null>(null);
const auth=useAuthStore();
const pendingCredential=ref<CredentialWrite|null>(null);
const pendingSearchCredential=ref<CredentialWrite|null>(null);
const searchForm=reactive({secret:''});
function credentialScope(){if(!auth.user)throw Error('请先登录');return JSON.stringify([auth.user.subject,auth.user.workspace.workspace_id]);}
function pendingCredentialFor(purpose:CredentialPurpose){return purpose==='web_search_api_key'?pendingSearchCredential:pendingCredential;}
function credentialOperationScope(purpose:CredentialPurpose){return credentialWriteScope(credentialScope(),purpose);}
async function executeCredential(operation:CredentialWrite['operation'],payload:Record<string,unknown>,credentialId?:string,purpose:CredentialPurpose='model_api_key'){
  const scope=credentialOperationScope(purpose),pending=pendingCredentialFor(purpose),previous=readCredentialWrite(scope),command=beginCredentialWrite(scope,operation,payload,credentialId);pending.value=command;
  try {
    const requestPayload=operation==='create'&&purpose==='web_search_api_key'?{...payload,purpose}:payload;
    const value=operation==='create'?await createModelCredential({...requestPayload,idempotency_key:command.key})
      : operation==='update'?await updateModelCredential(credentialId!,{...payload,request_id:command.key})
      : await revokeModelCredential(credentialId!,{...payload,request_id:command.key});
    if(scope!==credentialOperationScope(purpose))throw Error('工作区已切换，请在原工作区核对');
    const credential=value.credential;
    if(!/^cred_[0-9a-f]{32}$/.test(String(credential?.credential_id ?? '')) || (credentialId && credential.credential_id!==credentialId))throw Error('凭据提交回执不完整，请核对原操作');
    if(purpose==='web_search_api_key'){
      const expectedStatus=operation==='create'?'active':operation==='update'?payload.status as 'active'|'disabled'|undefined:undefined;
      assertSearchCredentialMutation(credential,operation,payload.expected_version,expectedStatus);
    }
    if(purpose==='model_api_key'&&credential.purpose!==undefined&&credential.purpose!=='model_api_key')throw Error('模型凭据回执用途不匹配，请核对原操作');
    if(purpose==='model_api_key'&&operation==='update'&&Number.isSafeInteger(payload.expected_version)&&credential.version!==Number(payload.expected_version)+1)throw Error('凭据版本回执不匹配，请核对原操作');
    finishCredentialWrite(scope,command.key);pending.value=null;return value;
  } catch(cause){
    if(!previous && cause instanceof SettingsRequestError && [400,401,403,404,422].includes(cause.status)){finishCredentialWrite(scope,command.key);pending.value=null;}
    throw cause;
  }
}
async function recoverCredential(purpose:CredentialPurpose='model_api_key'){
  const pending=pendingCredentialFor(purpose);if(!pending.value)return;busy.value=true;
  try {
    const scope=credentialOperationScope(purpose),command=pending.value,value=await reconcileModelCredential(command,purpose==='model_api_key'?undefined:purpose);
    if(scope!==credentialOperationScope(purpose))throw Error('工作区已切换，请在原工作区核对');
    if(value.state==='not_found'){ElMessage.warning('尚未找到原回执。请稍后核对，或重新填写同一操作；密钥需要重新输入。');return;}
    if(purpose==='web_search_api_key')assertSearchCredentialReceipt(value,command.operation,command.metadata.expected_version);
    finishCredentialWrite(scope,command.key);pending.value=null;
    if(purpose==='web_search_api_key')searchForm.secret='';else{credentialDialog.value=false;credentialForm.secret='';}
    await load();ElMessage.success(purpose==='web_search_api_key'?'原搜索服务凭据操作已确认':'原凭据操作已确认');
  }catch(cause){ElMessage.error(cause instanceof Error?cause.message:'凭据核对失败');}finally{busy.value=false;}
}
const loading = ref(true);
const busy = ref(false);
const error = ref("");
const settings = ref<ModelSettings | null>(null);
const searchCredential = computed<SearchCredentialSettings|null>(()=>settings.value?.search_credential ?? null);
const credentialDialog = ref(false);
const profileDialog = ref(false);
const editingCredential = ref<ModelCredential | null>(null);
const credentialForm = reactive({ provider: "deepseek", label: "", secret: "" });
const profileForm = reactive({ credential_id: "", key_name: "", display_name: "", provider: "deepseek", model: "deepseek-v4-flash", temperature: 0.2, reasoning_enabled: false });

const modelCredentialItems = computed(() => (settings.value?.credential_items ?? []).filter((item) => item.purpose === "model_api_key"));
const activeCredentials = computed(() => modelCredentialItems.value.filter((item) => item.status === "active"));
const modelsForProvider = computed(() => (settings.value?.models ?? []).filter((item) => item.provider === profileForm.provider));
const discoveredModels = ref<Array<{ model: string; display_name: string; reasoning_supported: boolean; runtime_provider: string | null; supported: boolean }>>([]);
const discovering = ref(false);
const profileModelOptions = computed(() => {
  const supported = discoveredModels.value.filter((item) => item.supported);
  if (!supported.length) return modelsForProvider.value.map((item) => ({ model: item.model, display_name: item.display_name, reasoning_supported: item.reasoning_supported }));
  const options = supported.map(({ model, display_name, reasoning_supported }) =>
    ({ model, display_name, reasoning_supported }));
  const official = modelsForProvider.value.find(item => item.provider === "deepseek" && item.model === "deepseek-flash");
  if (official && !options.some(item => item.model === official.model)) {
    options.unshift({ ...official, display_name: official.display_name + " · 内置目录" });
  }
  return options;
});
const selectedProfileModel = computed(() => profileModelOptions.value.find((item) => item.model === profileForm.model));
watch(() => selectedProfileModel.value?.reasoning_supported, supported => {
  if (!supported) profileForm.reasoning_enabled = false;
});
const reasoningHint = computed(() => {
  if (profileForm.provider === "deepseek" && profileForm.model !== "deepseek-flash")
    return "小巴普通对话请选 DeepSeek V4.1 Flash（deepseek-flash），其他官方型号尚未接入。";
  if (!selectedProfileModel.value?.reasoning_supported) return "当前模型未开放推理模式";
  return profileForm.provider === "deepseek" ? "绑定此档案后，请新建对话使用。" : "此设置会保存到档案，实际支持取决于服务商和运行时。";
});
const managedProfiles = computed(() => visibleProfiles(settings.value?.profiles ?? []));
const availableProfiles = computed(() => managedProfiles.value.filter((item) => item.available));
const selectedProvider = computed(() => settings.value?.providers.find((item) => item.provider === credentialForm.provider));
const credentialPages = useFilteredPagination(modelCredentialItems, (item) => `${item.label} ${item.provider} ${item.status}`, 15);
const profilePages = useFilteredPagination(managedProfiles, (item) => `${item.display_name} ${item.provider} ${item.model} ${item.status}`, 15);

const searchCredentialEffectiveNotice="当前执行中的这一轮仍可能使用原 Key；结束后新开始的轮次会读取最新配置。若需立即使原 Key 失效，请到服务商处撤销。";

const props = defineProps<{ automatic?: boolean }>();
const router = useRouter();
const wizard = ref(false);
const step = ref(0);
const selectedProfile = ref("");
const addingKey = ref(false);
const creatingProfile = ref(false);
const discoveryNote = ref("");
const bound = computed(() => settings.value && boundProfile(settings.value));
const agent = computed(() => settings.value?.bindings.find(item => item.agent_id === "byq-product"));
const fallbackLabel = computed(() => systemModelLabel(settings.value?.system_model));
const firstProfile = computed(() => agent.value?.profile_id === null && managedProfiles.value.length === 0);
const currentModel = computed(() => {
  if (!agent.value) return "暂时无法读取小巴默认模型";
  if (!agent.value.profile_id) return fallbackLabel.value;
  if (!bound.value) return "当前档案不可用，请重新选择";
  return bound.value.display_name + " · " + bound.value.model;
});
const needsModel = computed(() => settings.value && !bound.value && !hasSystemDefault(settings.value));
const unresolved = computed(() => Boolean(pendingCredential.value || pendingSearchCredential.value || pendingProfile.value || pendingModelCommand.value));
const locked = computed(() => busy.value || loading.value || discovering.value);

function closeSetup() {
  wizard.value = false;
  credentialForm.secret = searchForm.secret = "";
  if (auth.user) {
    auth.modelSetupChecked = credentialScope();
    try { sessionStorage.setItem("byq.setup.dismissed", auth.modelSetupChecked); } catch { /* in-memory dismissal still applies */ }
  }
}

function showSetup() {
  if (!settings.value || locked.value) return;
  const current = bound.value ?? availableProfiles.value[0];
  selectedProfile.value = current?.profile_id ?? "";
  addingKey.value = !activeCredentials.value.length;
  creatingProfile.value = !current;
  editingCredential.value = null;
  credentialForm.provider = settings.value.providers[0]?.provider ?? "deepseek";
  selectCredentialProvider(credentialForm.provider);
  credentialForm.secret = searchForm.secret = "";
  step.value = nextSetupStep(settings.value);
  wizard.value = true;
  prepareProfile(current?.credential_id ?? activeCredentials.value[0]?.credential_id ?? "");
}

function prepareProfile(id:string) {
  const item = activeCredentials.value.find(c => c.credential_id === id);
  if (!item) return;
  discoveredModels.value = [];
  discoveryNote.value = "";
  profileForm.credential_id = id;
  profileForm.provider = item.provider;
  profileForm.model = modelsForProvider.value[0]?.model ?? "";
  profileForm.display_name = providerName(item.provider) + " · 个人助手";
  profileForm.key_name = "assistant-" + Date.now().toString(36);
  profileForm.temperature = 0.2;
  profileForm.reasoning_enabled = false;
}

function go(target:number) {
  credentialForm.secret = searchForm.secret = "";
  step.value = target;
}

async function advance() {
  if (locked.value || !settings.value) return;
  if (error.value) {
    // A confirmed write may have succeeded before the subsequent GET failed.
    // Recompute the first unfinished step from server state without replaying it.
    await load();
    if (!error.value) showSetup();
    return;
  }
  if (unresolved.value) {
    closeSetup();
    if (props.automatic) await router.push("/user/models");
    return;
  }
  if (step.value === 0) {
    if (addingKey.value) {
      credentialForm.secret = credentialForm.secret.trim();
      if (/\s/.test(credentialForm.secret)) return ElMessage.warning("密钥中不能包含空格或换行");
      const id = await saveCredential();
      if (typeof id !== "string" || !activeCredentials.value.some(item => item.credential_id === id)) return;
      prepareProfile(id);
      addingKey.value = false;
      creatingProfile.value = true;
    }
    if (profileForm.credential_id) go(1);
  } else if (step.value === 1) {
    if (creatingProfile.value) {
      if (settings.value.profiles.some(p => p.key_name === profileForm.key_name)) profileForm.key_name = "assistant-" + Date.now().toString(36);
      if (!selectedProfileModel.value) return ElMessage.warning("请选择可用模型");
      const id = await saveProfile();
      if (typeof id !== "string" || !availableProfiles.value.some(item => item.profile_id === id)) return;
      selectedProfile.value = id;
      creatingProfile.value = false;
    }
    if (selectedProfile.value) go(2);
  } else if (step.value === 2 && agent.value) {
    if (!selectedProfile.value) return;
    if (bound.value?.profile_id !== selectedProfile.value)
      await bind(agent.value.agent_id, selectedProfile.value, agent.value.version);
    if (bound.value?.profile_id === selectedProfile.value) go(3);
  } else if (step.value === 3) {
    if (searchForm.secret.trim()) {
      searchForm.secret = searchForm.secret.trim();
      if (/\s/.test(searchForm.secret)) return ElMessage.warning("密钥中不能包含空格或换行");
      const saved = await saveSearchCredential();
      if (saved !== true || error.value) return;
    }
    go(4);
  } else if (step.value === 4) closeSetup();
}

const nextLabel = computed(() => {
  if (error.value) return "重新加载";
  if (unresolved.value) return "核对原操作";
  if (step.value === 0 && addingKey.value) return "保存并继续";
  if (step.value === 1 && creatingProfile.value) return "创建档案";
  if (step.value === 2 && bound.value?.profile_id !== selectedProfile.value) return "确认绑定";
  if (step.value === 3) return searchForm.secret.trim() ? "保存搜索配置" : searchCredential.value?.configured ? "查看概览" : "暂不配置搜索";
  return step.value === 4 ? "完成" : "下一步";
});

const matchingProfiles = computed(() => availableProfiles.value.filter(p => p.credential_id === profileForm.credential_id));
function chooseKey(id:string) {
  addingKey.value = !id;
  credentialForm.secret = "";
  if (id) {
    prepareProfile(id);
    chooseProfile(matchingProfiles.value[0]?.profile_id ?? "");
  }
}
function chooseProfile(id:string) {
  selectedProfile.value = id;
  creatingProfile.value = !id;
  if (!id) prepareProfile(profileForm.credential_id);
}

function providerName(provider: string) {
  return settings.value?.providers.find((item) => item.provider === provider)?.display_name ?? provider;
}

function selectCredentialProvider(provider: string) {
  if (!editingCredential.value) credentialForm.label = `个人 ${providerName(provider)} API`;
}

async function load() {
  loading.value = true;
  error.value = "";
  try { settings.value = await getModelSettings(); }
  catch (exc) { error.value = exc instanceof Error ? exc.message : "加载个人模型失败"; }
  finally { loading.value = false; }
}

async function refreshModels(notify = true) {
  const credentialId = profileForm.credential_id;
  if (!credentialId) return;
  discovering.value = true;
  try {
    const result = await discoverModelCredentialModels(credentialId);
    if (credentialId !== profileForm.credential_id) return;
    discoveredModels.value = result.models ?? [];
    if (!profileModelOptions.value.some((item) => item.model === profileForm.model)) {
      profileForm.model = profileModelOptions.value[0]?.model ?? "";
      profileForm.reasoning_enabled = false;
    }
    discoveryNote.value = discoveredModels.value.some(item=>item.supported)
      ? `已从服务商读取 ${discoveredModels.value.filter(item => item.supported).length} 个支持的模型。`
      : "未发现支持的模型，当前显示内置目录。";
    if (notify) ElMessage.info(discoveryNote.value);
  } catch (exc) {
    discoveredModels.value = [];
    discoveryNote.value = "查询失败，当前显示内置目录。请检查密钥及服务商权限后重试。";
    if (notify) ElMessage.error(discoveryNote.value);
  } finally { discovering.value = false; }
}

onMounted(async () => {
  let scope: string;
  try {
    scope = credentialScope();
    if (props.automatic) {
      try {
        if (sessionStorage.getItem("byq.setup.dismissed") === scope) {
          auth.modelSetupChecked = scope;
          return;
        }
      } catch { /* storage disabled */ }
    }
    pendingCredential.value = readCredentialWrite(credentialWriteScope(scope, "model_api_key"));
    pendingSearchCredential.value = readCredentialWrite(credentialWriteScope(scope, "web_search_api_key"));
    pendingProfile.value = readProfileSubmission(scope);
    pendingModelCommand.value = readModelCommand(scope);
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : "原凭据操作无法读取";
    loading.value = false;
    return;
  }
  await load();
  if (!props.automatic || !auth.user || scope !== credentialScope() || auth.modelSetupChecked === scope) return;
  if (settings.value && agent.value && needsModel.value) showSetup();
  else auth.modelSetupChecked = scope;
});

function openCredential(item: ModelCredential | null = null) {
  editingCredential.value = item;
  credentialForm.provider = item?.provider ?? settings.value?.providers[0]?.provider ?? "deepseek";
  credentialForm.label = item?.label ?? `个人 ${providerName(credentialForm.provider)} API`;
  credentialForm.secret = "";
  credentialDialog.value = true;
}

async function saveCredential() {
  if (!credentialForm.label.trim() || !credentialForm.secret.trim()) return ElMessage.warning("请输入名称和 API Key");
  busy.value = true;
  try {
    let createdId: unknown;
    if (editingCredential.value) {
      await executeCredential("update", {
        label: credentialForm.label, secret: credentialForm.secret,
        expected_version: editingCredential.value.version,
      },editingCredential.value.credential_id);
      ElMessage.success("凭据已安全替换");
    } else {
      createdId = (await executeCredential("create",{provider:credentialForm.provider,label:credentialForm.label,secret:credentialForm.secret})).credential.credential_id;
      ElMessage.success("凭据已保存");
    }
    credentialDialog.value = false;
    credentialForm.secret = "";
    await load();
    return createdId;
  } catch (exc) { ElMessage.error(exc instanceof Error ? exc.message : "保存凭据失败"); }
  finally { busy.value = false; credentialForm.secret=""; if(pendingCredential.value)credentialDialog.value=false; }
}

async function setCredentialStatus(item: ModelCredential, status: "active" | "disabled") {
  busy.value = true;
  try {
    await executeCredential("update",{label:item.label,status,expected_version:item.version},item.credential_id);
    await load();
  } catch (exc) { ElMessage.error(exc instanceof Error ? exc.message : "更新凭据失败"); }
  finally { busy.value = false; }
}

function searchStatusLabel(status:SearchCredentialSettings['status']|undefined){
  return status==='active'?'已启用':status==='disabled'?'已停用':'未配置';
}

async function saveSearchCredential(){
  const current=searchCredential.value,secret=searchForm.secret;
  if(!secret.trim())return ElMessage.warning('请输入 DeepSeek 搜索服务 API Key');
  if(!settings.value?.encryption.configured)return ElMessage.error('凭据加密当前不可用');
  if(current&&current.status!=='missing'&&(!current.credential_id||!Number.isSafeInteger(current.version)))return ElMessage.error('搜索服务凭据状态不完整，请刷新后重试');
  busy.value=true;
  try{
    if(!current||current.status==='missing'){
      await executeCredential('create',{provider:'deepseek',label:'DeepSeek 搜索服务',secret},undefined,'web_search_api_key');
      ElMessage.success('搜索服务 Key 已安全保存');
    }else{
      await executeCredential('update',{secret,status:current.status,expected_version:current.version},current.credential_id!,'web_search_api_key');
      ElMessage.success('搜索服务 Key 已安全替换');
    }
    await load();
    return true;
  }catch(cause){ElMessage.error(cause instanceof Error?cause.message:'搜索服务 Key 保存失败');}
  finally{busy.value=false;searchForm.secret='';}
}

async function setSearchCredentialStatus(status:'active'|'disabled'){
  const current=searchCredential.value;
  if(!current||current.status==='missing'||!current.credential_id||!Number.isSafeInteger(current.version))return ElMessage.error('搜索服务凭据状态不完整，请刷新后重试');
  busy.value=true;
  try{
    await executeCredential('update',{status,expected_version:current.version},current.credential_id,'web_search_api_key');
    await load();ElMessage.success(status==='active'?'搜索服务已启用':'搜索服务已停用');
  }catch(cause){ElMessage.error(cause instanceof Error?cause.message:'搜索服务状态更新失败');}
  finally{busy.value=false;}
}

async function revokeSearchCredential(){
  const current=searchCredential.value;
  if(!current||current.status==='missing'||!current.credential_id||!Number.isSafeInteger(current.version))return ElMessage.error('搜索服务凭据状态不完整，请刷新后重试');
  try{
    await ElMessageBox.confirm(
      '这会在 BYQ 中撤销并清除已保存的 Key。当前执行中的这一轮仍可能使用原 Key；结束后新开始的轮次会读取最新配置。若需立即使原 Key 失效，请到服务商处撤销。',
      '撤销搜索服务 Key',{type:'warning',confirmButtonText:'确认撤销'},
    );
    busy.value=true;
    await executeCredential('revoke',{expected_version:current.version},current.credential_id,'web_search_api_key');
    await load();ElMessage.success('搜索服务 Key 已撤销');
  }catch(cause){if(cause!=='cancel'&&cause!=='close')ElMessage.error(cause instanceof Error?cause.message:'搜索服务 Key 撤销失败');}
  finally{busy.value=false;}
}

async function revoke(item: ModelCredential) {
  try {
    await ElMessageBox.confirm("撤销后密文会被清除，使用它的档案将立即不可用。", "撤销凭据", { type: "warning", confirmButtonText: "确认撤销" });
    await executeCredential("revoke",{expected_version:item.version},item.credential_id);
    ElMessage.success("凭据已撤销");
    await load();
  } catch (exc) { if (exc !== "cancel" && exc !== "close") ElMessage.error(exc instanceof Error ? exc.message : "撤销失败"); }
}

function openProfile() {
  const credential = activeCredentials.value[0];
  profileForm.provider = credential?.provider ?? settings.value?.providers[0]?.provider ?? "deepseek";
  profileForm.credential_id = credential?.credential_id ?? "";
  profileForm.key_name = "";
  profileForm.display_name = "";
  profileForm.model = modelsForProvider.value[0]?.model ?? "deepseek-v4-flash";
  profileForm.temperature = 0.2;
  profileForm.reasoning_enabled = false;
  profileDialog.value = true;
}

async function recoverProfile(){
  if(!pendingProfile.value)return;busy.value=true;
  try{
    const scope=credentialScope(),input=pendingProfile.value;
    const identity=confirmProfileReceipt(await getModelProfileReceipt(input.key_name),input);
    if(scope!==credentialScope())throw Error('工作区已切换，请在原工作区核对');
    if(!identity){ElMessage.warning('尚未找到原模型档案，请稍后核对或使用原内容重试');return;}
    finishProfileSubmission(scope,input);pendingProfile.value=null;profileDialog.value=false;await load();ElMessage.success('原模型档案创建已确认');
  }catch(cause){ElMessage.error(cause instanceof Error?cause.message:'档案核对失败');}finally{busy.value=false;}
}
async function saveProfile(useOriginal=false) {
  if (!useOriginal && (!profileForm.credential_id || !profileForm.display_name.trim())) return ElMessage.warning("请完整填写模型档案");
  busy.value = true;
  let scope='',input:ProfileInput|null=null,previous:ProfileInput|null=null;
  try {
    scope=credentialScope();previous=readProfileSubmission(scope);
    input=beginProfileSubmission(scope,useOriginal?previous:{
      ...profileForm, key_name: newProfileKey(profileForm.key_name, settings.value?.profiles ?? []),
    });pendingProfile.value=input;
    const result=await createModelProfile(input);
    if(scope!==credentialScope())throw Error('工作区已切换，请在原工作区核对');
    confirmProfileReceipt({state:'confirmed',profile_id:result.profile?.profile_id,committed_version:result.profile?.version,
      input:Object.fromEntries(Object.keys(input).map(k=>[k,result.profile?.[k]]))},input);
    finishProfileSubmission(scope,input);pendingProfile.value=null;profileDialog.value = false;
    const initialVersion = firstProfile.value ? agent.value?.version : undefined;
    await load();
    // Never replace a choice made in another tab while the profile was being saved.
    if (initialVersion !== undefined && !error.value && scope === credentialScope()
        && agent.value?.version === initialVersion && agent.value.profile_id === null
        && managedProfiles.value.length === 1 && availableProfiles.value[0]?.profile_id === result.profile.profile_id
        && !pendingModelCommand.value) {
      try {
        await executeModelCommand({ operation: "binding", resource_id: agent.value.agent_id,
          profile_id: result.profile.profile_id, expected_version: initialVersion });
        ElMessage.success("档案已创建并设为小巴默认模型");
      } catch {
        ElMessage.warning("档案已创建，请核对小巴默认模型设置。");
      }
      if (scope === credentialScope()) await load();
    } else {
      ElMessage.success("模型档案已创建");
    }
    return result.profile.profile_id;
  } catch (exc) {
    if(input && !previous && exc instanceof SettingsRequestError && [400,401,403,404,409,422].includes(exc.status)){finishProfileSubmission(scope,input);pendingProfile.value=null;}
    ElMessage.error(exc instanceof Error ? exc.message : "创建档案失败");
  } finally { busy.value = false;if(pendingProfile.value)profileDialog.value=false; }
}

watch(() => profileForm.credential_id, credentialId => {
  const credential = activeCredentials.value.find((item) => item.credential_id === credentialId);
  if (!credential) return;
  profileForm.provider = credential.provider;
  discoveredModels.value = [];
  if (!modelsForProvider.value.some((item) => item.model === profileForm.model)) {
    profileForm.model = modelsForProvider.value[0]?.model ?? "";
    profileForm.reasoning_enabled = false;
  }
  if (!wizard.value) void refreshModels(false);
});

async function executeModelCommand(input:ModelCommand){
  const scope=credentialScope(),previous=readModelCommand(scope),command=beginModelCommand(scope,input);pendingModelCommand.value=command;
  try{
    if(command.operation==='binding'){
      const {binding}=await updateModelBinding(command.resource_id,command.profile_id,command.expected_version);
      if(binding.agent_id!==command.resource_id || binding.profile_id!==command.profile_id || binding.version!==command.expected_version+1)throw Error('绑定回执不一致，请核对原操作');
    }else if(command.operation==='delete_profile'){
      const {profile}=await deleteModelProfile(command.resource_id,command.expected_version);
      if(profile.profile_id!==command.resource_id || profile.status!=='deleted' || profile.version!==command.expected_version+1)throw Error('删除回执不一致，请核对原操作');
    }else{
      const {profile}=command.operation==='disable_profile'
        ?await disableModelProfile(command.resource_id,command.expected_version)
        :await enableModelProfile(command.resource_id,command.expected_version);
      const expectedStatus=command.operation==='disable_profile'?'disabled':'active';
      if(profile.profile_id!==command.resource_id || profile.status!==expectedStatus || profile.version!==command.expected_version+1)throw Error('状态回执不一致，请核对原操作');
    }
    if(scope!==credentialScope())throw Error('工作区已切换，请在原工作区核对');
    finishModelCommand(scope,command);pendingModelCommand.value=null;
  }catch(cause){
    if(!previous && cause instanceof SettingsRequestError && [400,401,403,404,409,422].includes(cause.status)){finishModelCommand(scope,command);pendingModelCommand.value=null;}
    throw cause;
  }
}
async function recoverModelCommand(){
  if(!pendingModelCommand.value)return;busy.value=true;
  try{
    const scope=credentialScope(),command=pendingModelCommand.value;
    const confirmed=confirmModelCommand(await getModelCommandReceipt(command),command);
    if(scope!==credentialScope())throw Error('工作区已切换，请在原工作区核对');
    if(!confirmed){ElMessage.warning('尚未找到原模型操作回执，请稍后核对');return;}
    finishModelCommand(scope,command);pendingModelCommand.value=null;await load();ElMessage.success('原模型操作已确认');
  }catch(cause){ElMessage.error(cause instanceof Error?cause.message:'模型操作核对失败');}finally{busy.value=false;}
}
function removalNotice(item: ModelProfile, action: string) {
  if (agent.value?.profile_id !== item.profile_id) return "确认" + action + "此档案？";
  if (settings.value?.system_model?.status === "configured")
    return action + "后，小巴将使用" + fallbackLabel.value + "。";
  if (availableProfiles.value.some(p => p.profile_id !== item.profile_id))
    return action + "后，请为小巴选择其他默认模型。";
  return action + "后，请重新为小巴配置模型。";
}

async function removeProfile(item: ModelProfile) {
  try {
    await ElMessageBox.confirm(removalNotice(item, "删除"), "删除模型档案", { type: "warning" });
    busy.value=true;
    const removedDefault = agent.value?.profile_id === item.profile_id;
    await executeModelCommand({operation:'delete_profile',resource_id:item.profile_id,profile_id:item.profile_id,expected_version:item.version});await load();
    if (removedDefault && !error.value && needsModel.value)
      ElMessage.warning(availableProfiles.value.length ? "请选择其他档案作为小巴默认模型。" : "请重新为小巴配置模型。");
  } catch (exc) { if (exc !== "cancel" && exc !== "close") ElMessage.error(exc instanceof Error ? exc.message : "删除失败"); }
  finally{busy.value=false;}
}
async function setProfileStatus(item: ModelProfile, operation: "disable_profile" | "enable_profile") {
  const disable = operation === "disable_profile";
  try {
    await ElMessageBox.confirm(
      disable ? removalNotice(item, "停用") : "启用档案后，需要手动将其设为小巴默认模型。",
      disable ? "停用模型档案" : "启用模型档案",
      { type: "warning" },
    );
    busy.value=true;
    await executeModelCommand({operation,resource_id:item.profile_id,profile_id:item.profile_id,expected_version:item.version});
    ElMessage.success(disable ? "档案已停用" : "档案已启用");
    await load();
  } catch (exc) { if (exc !== "cancel" && exc !== "close") ElMessage.error(exc instanceof Error ? exc.message : (disable ? "停用失败" : "启用失败")); }
  finally{busy.value=false;}
}
function profileStatusLabel(status: string) {
  return ({ active: "启用", disabled: "禁用", deleted: "已删除" } as Record<string, string>)[status] ?? status;
}
async function bind(agentId: string, profileId: string | null, version: number) {
  busy.value = true;
  try {
    await executeModelCommand({operation:'binding',resource_id:agentId,profile_id:profileId || null,expected_version:version});
    await load();
    if (!error.value) ElMessage.success("小巴默认模型已更新");
  } catch (exc) { ElMessage.error(exc instanceof Error ? exc.message : "绑定失败"); }
  finally { busy.value = false; }
}

</script>

<template>
  <SetupFrame v-if="wizard && settings" :step="step" :locked="locked" @close="closeSetup" @back="go(step-1)">
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <el-alert v-else-if="unresolved" title="有一笔操作待核对，请到模型配置确认回执后再继续。" type="warning" :closable="false" />
    <el-form v-else label-position="top" :disabled="locked" @submit.prevent="advance">
      <template v-if="step===0">
        <h2>连接你的模型服务</h2>
        <p>小巴将使用你选择的模型回答问题。每一步单独保存，稍后可在「用户中心 → 模型配置」继续。</p>
        <el-form-item v-if="activeCredentials.length" label="选择凭据">
          <el-select :model-value="addingKey ? '' : profileForm.credential_id" @change="chooseKey">
            <el-option v-for="c in activeCredentials" :key="c.credential_id" :value="c.credential_id" :label="providerName(c.provider)+' · '+c.label+' '+c.masked" />
            <el-option value="" label="添加新凭据" />
          </el-select>
        </el-form-item>
        <template v-if="addingKey">
          <el-form-item label="模型服务商" required>
            <el-select v-model="credentialForm.provider" @change="credentialForm.secret=''; selectCredentialProvider($event)">
              <el-option v-for="p in settings.providers" :key="p.provider" :label="p.display_name" :value="p.provider" />
            </el-select>
          </el-form-item>
          <el-form-item label="凭据名称" required><el-input v-model="credentialForm.label" maxlength="120" /></el-form-item>
          <el-form-item :label="selectedProvider?.credential_label || 'API Key'" required>
            <el-input v-model="credentialForm.secret" type="password" autocomplete="new-password" placeholder="粘贴模型服务商提供的 API Key" />
          </el-form-item>
          <p>在 {{ providerName(credentialForm.provider) }} 控制台的 API Keys 页面创建并复制密钥，确认账户有可用额度。保存后仅显示掩码。</p>
          <el-alert v-if="!settings.encryption.configured" title="加密服务未就绪，暂时无法保存密钥。" type="warning" :closable="false" />
        </template>
      </template>
      <template v-else-if="step===1">
        <h2>选择小巴使用的模型</h2>
        <p>{{ firstProfile ? "首个档案将自动设为小巴默认模型。" : "模型档案保存模型和参数，可按需调整。" }}</p>
        <el-form-item v-if="matchingProfiles.length" label="模型档案">
          <el-select :model-value="creatingProfile ? '' : selectedProfile" @change="chooseProfile">
            <el-option v-for="p in matchingProfiles" :key="p.profile_id" :label="p.display_name+' · '+p.model" :value="p.profile_id" />
            <el-option value="" label="新建档案" />
          </el-select>
        </el-form-item>
        <template v-if="creatingProfile">
          <el-form-item label="档案名称" required><el-input v-model="profileForm.display_name" maxlength="120" /></el-form-item>
          <el-form-item label="模型" required>
            <div class="model-row">
              <el-select v-model="profileForm.model" @change="profileForm.reasoning_enabled=false">
                <el-option v-for="m in profileModelOptions" :key="m.model" :value="m.model" :label="m.display_name" />
              </el-select>
              <el-button :loading="discovering" @click="refreshModels()">刷新模型</el-button>
            </div>
          </el-form-item>
          <p aria-live="polite">{{ discoveryNote || "默认显示内置目录。点击刷新模型可用当前密钥向服务商查询，保存档案不会发起对话。" }}</p>
          <el-form-item label="温度 · 越低越稳定"><el-slider v-model="profileForm.temperature" :min="0" :max="2" :step="0.1" show-input /></el-form-item>
          <el-switch aria-label="推理模式" v-model="profileForm.reasoning_enabled" :disabled="!selectedProfileModel?.reasoning_supported" />
          推理模式
          <p>{{ reasoningHint }}</p>
        </template>
      </template>
      <template v-else-if="step===2">
        <h2>小巴默认模型</h2>
        <p>设置后，请新建对话使用此模型。</p>
        <el-form-item label="小巴的模型档案">
          <el-select v-model="selectedProfile">
            <el-option v-for="p in matchingProfiles" :key="p.profile_id" :value="p.profile_id" :label="p.display_name+' · '+p.model" />
          </el-select>
        </el-form-item>
        <p>当前设置：{{ currentModel }}</p>
        <el-alert v-if="!agent" title="未读取到小巴的绑定状态，请重新加载页面。" type="warning" :closable="false" />
      </template>
      <template v-else-if="step===3">
        <h2>启用联网搜索 · 可选</h2>
        <p>目前支持 DeepSeek 搜索。请在 DeepSeek 控制台获取有搜索权限的 API Key。搜索凭据独立保存，不会自动读取模型密钥。调用可能产生费用。</p>
        <p>DeepSeek 搜索 · {{ searchStatusLabel(searchCredential?.status) }} {{ searchCredential?.masked }}</p>
        <el-form-item :label="searchCredential?.credential_id ? '替换搜索 API Key（留空保留原配置）' : '搜索 API Key'">
          <el-input v-model="searchForm.secret" type="password" autocomplete="new-password" placeholder="粘贴搜索密钥，或暂时跳过" />
        </el-form-item>
        <template v-if="searchCredential?.status==='disabled'">
          <p>替换密钥会保留停用状态，需单独启用。</p>
          <el-button @click="setSearchCredentialStatus('active')">启用已保存的搜索凭据</el-button>
        </template>
        <p v-if="!settings.encryption.configured">加密服务未就绪，请稍后配置搜索。</p>
      </template>
      <template v-else>
        <h2>{{ bound ? "小巴的模型已绑定" : "请检查模型配置" }}</h2>
        <dl class="summary">
          <dt>模型服务</dt><dd>{{ bound && providerName(bound.provider) }}</dd>
          <dt>模型档案</dt><dd>{{ bound?.display_name }} · {{ bound?.model }}</dd>
          <dt>推理模式</dt><dd>{{ bound?.reasoning_enabled ? "已启用" : "未启用" }}</dd>
          <dt>联网搜索</dt><dd>DeepSeek · {{ searchStatusLabel(searchCredential?.status) }}</dd>
        </dl>
        <p>以上为保存状态。服务商权限和额度以实际调用为准。可在「用户中心 → 模型配置」随时修改。</p>
        <el-button @click="go(0)">重新选择模型服务</el-button>
      </template>
    </el-form>
    <template #next>
      <el-button type="primary" :loading="busy || loading" :disabled="locked || (!error && !unresolved && ((step===0 && addingKey && !settings.encryption.configured) || (step===2 && !agent)))" @click="advance">{{ nextLabel }}</el-button>
    </template>
  </SetupFrame>
  <section v-if="!automatic" class="my-space-page">
    <div class="card-header"><strong>模型与联网搜索</strong>
      <el-button type="primary" :disabled="locked || !settings" @click="showSetup">打开配置向导</el-button>
    </div>
    <el-alert v-if="pendingModelCommand" title="有一笔模型操作尚未确认" type="warning" :closable="false" show-icon>
      <el-button :loading="busy" @click="recoverModelCommand">核对原模型操作</el-button>
    </el-alert>
    <el-alert v-if="pendingProfile" title="有一笔模型档案创建尚未确认" type="warning" :closable="false" show-icon>
      <el-button :loading="busy" @click="recoverProfile">核对原模型档案</el-button>
      <el-button :loading="busy" @click="saveProfile(true)">使用原档案重试</el-button>
    </el-alert>
    <el-alert v-if="pendingCredential" title="有一笔凭据操作尚未确认" type="warning" :closable="false" show-icon>
      <p>已保存原请求标识，未保存密钥。请先核对；再次提交同一操作时需重新输入密钥。</p>
      <el-button :loading="busy" @click="recoverCredential">核对原凭据操作</el-button>
    </el-alert>
    <el-alert v-if="pendingSearchCredential" title="有一笔搜索服务凭据操作尚未确认" type="warning" :closable="false" show-icon>
      <p>已保存原请求标识和无密钥元数据，未保存 Key。请先核对；如需重试创建或替换，请重新输入原 Key。</p>
      <el-button :loading="busy" @click="recoverCredential('web_search_api_key')">核对原搜索服务操作</el-button>
    </el-alert>
    <el-alert title="密钥仅可写入，不会返回浏览器、日志或 WorkflowTrace；运行时通过 Backend 私有边界按当前用户解析。" type="info" show-icon :closable="false" />
    <div v-if="loading" class="base-loading" role="status" aria-live="polite">加载中...</div>
    <div v-else-if="error" class="base-error" role="alert">{{ error }}</div>
    <template v-else>
      <el-card shadow="never">
        <template #header><div class="card-header"><div><strong>模型凭据</strong><p class="muted">AES-256-GCM 信封加密 · {{ settings?.encryption.configured ? "密钥环就绪" : "加密不可用" }}</p></div><el-button type="primary" :disabled="!settings?.encryption.configured" @click="openCredential()">添加凭据</el-button></div></template>
        <ListFilterPagination v-model:query="credentialPages.query.value" v-model:page="credentialPages.page.value" :page-size="credentialPages.pageSize.value" :total="credentialPages.total.value" placeholder="筛选凭据名称、厂商或状态" label="模型凭据分页">
        <el-table :data="credentialPages.pageItems.value" empty-text="尚未配置凭据">
          <el-table-column prop="label" label="名称" min-width="150" />
          <el-table-column label="厂商" min-width="130"><template #default="scope">{{ providerName(scope.row.provider) }}</template></el-table-column>
          <el-table-column prop="masked" label="掩码" min-width="130" />
          <el-table-column label="状态" width="100"><template #default="scope"><el-tag :type="scope.row.status === 'active' ? 'success' : scope.row.status === 'revoked' ? 'danger' : 'info'">{{ scope.row.status }}</el-tag></template></el-table-column>
          <el-table-column label="操作" min-width="260"><template #default="scope"><el-button link type="primary" :disabled="scope.row.status === 'revoked'" @click="openCredential(scope.row)">替换</el-button><el-button v-if="scope.row.status === 'active'" link @click="setCredentialStatus(scope.row, 'disabled')">停用</el-button><el-button v-else-if="scope.row.status === 'disabled'" link @click="setCredentialStatus(scope.row, 'active')">启用</el-button><el-button link type="danger" :disabled="scope.row.status === 'revoked'" @click="revoke(scope.row)">撤销</el-button></template></el-table-column>
        </el-table>
        </ListFilterPagination>
      </el-card>

      <el-card shadow="never">
        <template #header><div class="card-header"><div><strong>模型档案</strong><p class="muted">保存模型和参数，供小巴使用。</p></div><el-button type="primary" :disabled="!activeCredentials.length" @click="openProfile">新建档案</el-button></div></template>
        <ListFilterPagination v-model:query="profilePages.query.value" v-model:page="profilePages.page.value" :page-size="profilePages.pageSize.value" :total="profilePages.total.value" placeholder="筛选档案、厂商、模型或状态" label="模型档案分页">
        <el-table :data="profilePages.pageItems.value" empty-text="尚无模型档案">
          <el-table-column prop="display_name" label="档案" min-width="150" />
          <el-table-column label="厂商" min-width="130"><template #default="scope">{{ providerName(scope.row.provider) }}</template></el-table-column>
          <el-table-column prop="model" label="模型" min-width="170" />
          <el-table-column label="推理模式" width="100"><template #default="scope">{{ scope.row.reasoning_enabled ? "开启" : "关闭" }}</template></el-table-column>
          <el-table-column prop="temperature" label="温度" width="80" />
          <el-table-column label="状态" width="100"><template #default="scope"><el-tag :type="scope.row.status === 'active' ? 'success' : scope.row.status === 'deleted' ? 'danger' : 'info'">{{ profileStatusLabel(scope.row.status) }}</el-tag></template></el-table-column>
          <el-table-column label="可用" width="90"><template #default="scope"><el-tag :type="scope.row.available ? 'success' : 'danger'">{{ scope.row.available ? "可用" : "不可用" }}</el-tag></template></el-table-column>
          <el-table-column label="操作" width="180"><template #default="scope"><el-button v-if="scope.row.status === 'active'" link type="warning" @click="setProfileStatus(scope.row, 'disable_profile')">禁用</el-button><el-button v-else-if="scope.row.status === 'disabled'" link type="success" @click="setProfileStatus(scope.row, 'enable_profile')">启用</el-button><el-button v-if="scope.row.status !== 'deleted'" link type="danger" @click="removeProfile(scope.row)">删除</el-button></template></el-table-column>
        </el-table>
        </ListFilterPagination>
      </el-card>

      <el-card shadow="never">
        <template #header>
          <strong>小巴默认模型</strong>
          <p class="muted">选择小巴在新建对话时使用的模型档案。</p>
        </template>
        <div v-if="agent" class="binding-row">
          <div>
            <strong>{{ currentModel }}</strong>
            <p v-if="bound" class="muted">推理模式：{{ bound.reasoning_enabled ? "已开启" : "已关闭" }}</p>
          </div>
          <el-select v-if="availableProfiles.length || agent.profile_id" :model-value="agent.profile_id ?? ''"
            aria-label="小巴默认模型" placeholder="选择模型档案" :empty-values="[null, undefined]"
            :disabled="busy || !!pendingModelCommand" @change="bind(agent.agent_id, String($event) || null, agent.version)">
            <el-option :label="fallbackLabel" value="" />
            <el-option v-for="profile in availableProfiles" :key="profile.profile_id"
              :label="profile.display_name + ' · ' + profile.model" :value="profile.profile_id" />
          </el-select>
        </div>
        <el-alert v-else title="暂时无法读取小巴默认模型，请刷新页面。" type="warning" :closable="false" />
        <el-alert v-if="agent && needsModel" type="warning" :closable="false"
          :title="availableProfiles.length ? '请选择一个可用档案作为小巴默认模型。' : '请使用配置向导为小巴设置模型。'">
          <el-button v-if="!availableProfiles.length" link type="primary" :disabled="locked" @click="showSetup">立即配置</el-button>
        </el-alert>
      </el-card>

      <el-card shadow="never">
        <template #header><div class="card-header"><div><strong>搜索服务</strong><p class="muted">DeepSeek 搜索 API Key · 与聊天模型凭据分开管理 · {{ settings?.encryption.configured ? "安全存储可用" : "安全存储暂不可用" }}</p></div><el-tag :type="searchCredential?.status === 'active' ? 'success' : searchCredential?.status === 'disabled' ? 'info' : 'warning'">{{ searchStatusLabel(searchCredential?.status) }}</el-tag></div></template>
        <p v-if="searchCredential?.masked" class="muted">当前 Key：{{ searchCredential.masked }}</p>
        <el-alert :title="searchCredentialEffectiveNotice" type="info" show-icon :closable="false" />
        <el-form label-position="top" class="search-key-form">
          <el-form-item label="DeepSeek 搜索服务 API Key"><el-input v-model="searchForm.secret" type="password" show-password autocomplete="new-password" placeholder="输入或替换 Key；保存后仅显示掩码" /></el-form-item>
        </el-form>
        <div class="search-key-actions">
          <el-button type="primary" :loading="busy" :disabled="!settings?.encryption.configured" @click="saveSearchCredential">{{ !searchCredential || searchCredential.status === 'missing' ? '安全保存' : '安全替换' }}</el-button>
          <template v-if="searchCredential && searchCredential.status !== 'missing'">
            <el-button :loading="busy" @click="setSearchCredentialStatus(searchCredential.status === 'active' ? 'disabled' : 'active')">{{ searchCredential.status === 'active' ? '停用' : '启用' }}</el-button>
            <el-button type="danger" plain :loading="busy" @click="revokeSearchCredential">撤销</el-button>
          </template>
        </div>
      </el-card>
    </template>

    <el-dialog v-model="credentialDialog" :title="editingCredential ? '替换模型凭据' : '添加模型凭据'" width="min(520px, 92vw)" destroy-on-close>
      <el-form label-position="top"><el-form-item label="模型厂商"><el-select v-model="credentialForm.provider" class="full" :disabled="Boolean(editingCredential)" @change="selectCredentialProvider"><el-option v-for="item in settings?.providers" :key="item.provider" :label="item.display_name" :value="item.provider" /></el-select></el-form-item><el-form-item label="名称"><el-input v-model="credentialForm.label" maxlength="120" /></el-form-item><el-form-item :label="selectedProvider?.credential_label ?? 'API Key'"><el-input v-model="credentialForm.secret" type="password" show-password autocomplete="new-password" placeholder="写入后仅显示掩码" /></el-form-item></el-form>
      <template #footer><el-button @click="credentialDialog = false">取消</el-button><el-button type="primary" :loading="busy" @click="saveCredential">安全保存</el-button></template>
    </el-dialog>

    <el-dialog v-model="profileDialog" title="新建模型档案" width="min(560px, 92vw)" destroy-on-close>
      <p v-if="firstProfile">首个档案将自动设为小巴默认模型。</p>
      <el-form label-position="top"><el-form-item label="档案名称"><el-input v-model="profileForm.display_name" /></el-form-item><el-form-item label="唯一键（选填）"><el-input v-model="profileForm.key_name" maxlength="64" placeholder="留空自动生成" /><span class="muted">若填写已删除档案的唯一键，系统会自动分配新键。</span></el-form-item><el-form-item label="凭据"><el-select v-model="profileForm.credential_id" class="full"><el-option v-for="item in activeCredentials" :key="item.credential_id" :label="`${providerName(item.provider)} · ${item.label} · ${item.masked}`" :value="item.credential_id" /></el-select></el-form-item><el-form-item label="模型"><div class="model-row"><el-select v-model="profileForm.model" class="full"><el-option v-for="model in profileModelOptions" :key="model.model" :label="model.display_name" :value="model.model" /></el-select><el-button :loading="discovering" @click="refreshModels()">刷新模型</el-button></div></el-form-item><el-form-item label="温度"><el-slider v-model="profileForm.temperature" :min="0" :max="2" :step="0.1" show-input /></el-form-item><el-form-item label="推理模式"><el-switch aria-label="推理模式" v-model="profileForm.reasoning_enabled" :disabled="!selectedProfileModel?.reasoning_supported" /><span class="muted">{{ reasoningHint }}</span></el-form-item></el-form>
      <template #footer><el-button @click="profileDialog = false">取消</el-button><el-button type="primary" :loading="busy" @click="saveProfile()">创建档案</el-button></template>
    </el-dialog>
  </section>
</template>

<style scoped>
.summary { display:grid; grid-template-columns:auto 1fr; gap:14px 24px; padding:18px; background:var(--byq-brand-soft); border-radius:12px; }
.summary dt { color:var(--byq-text-muted); }
.summary dd { margin:0; overflow-wrap:anywhere; font-weight:600; }
.my-space-page { display: grid; gap: 1rem; min-width: 0; }
.card-header, .binding-row { align-items: center; display: flex; gap: 1rem; justify-content: space-between; }
.binding-row { border-bottom: 1px solid var(--byq-border); padding: .75rem 0; }
.binding-row:last-child { border-bottom: 0; }
.binding-row > div:first-child { min-width: 0; overflow-wrap: anywhere; }
.binding-row .el-select { width: 48%; min-width: 240px; }
.muted { color: var(--byq-text-muted); font-size: 12px; margin: .3rem 0 0; }
.full { width: 100%; }
.search-key-form { margin-top: .75rem; max-width: 560px; }
.search-key-actions { display: flex; flex-wrap: wrap; gap: .5rem; }
.model-row { align-items: center; display: flex; gap: .5rem; width: 100%; }
@media (max-width: 640px) { .card-header, .binding-row { align-items: flex-start; flex-direction: column; } .binding-row .el-select { min-width: 0; width: 100%; } }
</style>
