<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { dailyConnectionLabel, evidenceLabel, evidenceTime } from "@/marketAccess";
import LifecycleQuality from "@/components/LifecycleQuality.vue";
import MacroDatabase from '@/components/MacroDatabase.vue';
import FundCatalogue from "@/components/FundCatalogue.vue";
import MarketCapabilityTable from "@/components/MarketCapabilityTable.vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { getStockPool, listStockPools } from "@/api/paper";
import {
  createDataSourceCredential,
  createSecurityMasterSyncJob,
  getDataCenterStatus,
  getMarketDataCapabilities,
  getSecurityMasterSyncJob,
  listSecurities,
  queryDataReadiness,
  runMarketSyncNow,
  revokeDataSourceCredential,
  testDataSource,
  updateDataSourceCredential,
  updateMarketSyncAutomation,
} from "@/api/dataCenter";
import type {
  DataCenterStatus,
  DataReadinessResult,
  DataSourceCredential,
  DataSyncJob,
  MarketDataCapabilities,
  SecurityCataloguePage,
  SecurityMasterSyncJob,
} from "@/api/types";
import { useAuthStore } from "@/stores/auth";
import { boundedReadinessSymbols, stockPoolSymbols } from "@/readinessInputs";
import { mergeDataCenterProgress, syncFailureLabel } from "@/dataCenterProgress";
import ListFilterPagination from "@/components/ui/ListFilterPagination.vue";
import ResearchPreparationApproval from "@/views/ResearchPreparationApproval.vue";
import ResearchSyncRequests from "@/components/ResearchSyncRequests.vue";
import { useFilteredPagination } from "@/composables/useFilteredPagination";

const auth = useAuthStore();
const route = useRoute();

const loading = ref(true);
const refreshing = ref(false);
const busy = ref(false);
const error = ref("");
const router = useRouter();
function requestedTab() {
  const tab = route.query.tab;
  return typeof tab === "string" && ["macro", "funds", "quality", "sync", "source", "securities", "capabilities"].includes(tab) ? tab : "coverage";
}
const activeTab = ref(requestedTab());
watch(() => route.query.tab, () => {
  if (route.name === "system-settings-data") activeTab.value = requestedTab();
});
function updateTabLink(tab: string | number) {
  const next = tab === "coverage" ? undefined : String(tab);
  if (next !== route.query.tab) {
    void router.replace({ query: { ...route.query, tab: next } });
  }
}
const status = ref<DataCenterStatus | null>(null);
const budgetSummary = computed(() => {
  const b = status.value?.provider_budget;
  if (!b) return "";
  const daily = b.official_calls_per_day
    ? `每日合计 ${b.official_calls_per_day.toLocaleString()} 次`
    : b.official_calls_per_api_per_day
      ? `每个接口每日 ${b.official_calls_per_api_per_day.toLocaleString()} 次`
      : "常规数据无每日总量上限";
  const points = b.configured_points ? `（配置 ${b.configured_points} 积分）` : "";
  return `Tushare 共享预算${points} · 每分钟 ${b.official_calls_per_minute} 次 · ${daily}`;
});
const callsToday = computed(() => {
  const usage = status.value?.provider_budget.calls_today;
  return usage ? Object.values(usage).reduce((total, n) => total + n, 0) : undefined;
});
const interfaceUsage = computed(() => {
  const b = status.value?.provider_budget;
  const usage = b?.calls_today ?? {};
  const checks = new Map(b?.interfaces?.map(item => [item.endpoint, item]));
  return Array.from(new Set([...Object.keys(usage), ...checks.keys()])).sort().map(endpoint => ({
    endpoint, count: usage[endpoint] ?? 0, proof: checks.get(endpoint),
  }));
});
const capabilities = ref<MarketDataCapabilities | null>(null);
const capabilitiesLoading = ref(false);
const capabilitiesError = ref("");
const credentialDialog = ref(false);
const editingCredential = ref<DataSourceCredential | null>(null);
const credentialForm = reactive({ label: "Tushare 系统数据源", secret: "" });
const testForm = reactive({ symbol: "", trade_date: "" });
const testResult = ref<Record<string, unknown> | null>(null);
watch(testForm, () => { testResult.value = null; });
const automationForm = reactive({
  enabled: false,
  schedule_time: "18:30",
  catchup_days: 7,
  security_master_enabled: true,
  version: 1,
});
const selectedJob = ref<DataSyncJob | null>(null);
const selectedSecurityJob = ref<SecurityMasterSyncJob | null>(null);
const activityLoaded = ref(false);
const catalogue = ref<SecurityCataloguePage>({ securities: [], total: 0, limit: 50, offset: 0, snapshot: null });
const catalogueLoading = ref(false);
const catalogueFilters = reactive({ query: "", statuses: ["L"], exchanges: [] as string[] });
const cataloguePage = ref(1);
const cataloguePageSize = 50;
const readinessBusy = ref(false);
const readinessResult = ref<DataReadinessResult | null>(null);
const readinessPools = ref<Array<Record<string, unknown>>>([]);
const readinessPoolId = ref("");
const readinessPoolMembers = ref<string[]>([]);
const readinessSelectedMembers = ref<string[]>([]);
const readinessPoolBusy = ref(false);
function shanghaiDate(daysAgo: number) {
  const day = new Date(Date.now() - daysAgo * 86_400_000);
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  }).format(day).replaceAll("-", "");
}

const readinessForm = reactive({
  symbols: "", start_date: shanghaiDate(30), end_date: shanghaiDate(0),
  use_case: "research" as "research" | "backtest",
});

const credentials = computed(() => status.value?.source.credentials ?? []);
const credentialRevision = computed(() => [
  status.value?.source.effective_source,
  ...credentials.value.map(row => [row.credential_id, row.status, row.version].join(":")),
].join("|"));
watch(credentialRevision, () => { testResult.value = null; });
const coverageRows = computed(() => status.value?.coverage.symbols ?? []);
const coveragePages = useFilteredPagination(
  coverageRows,
  (item) => `${item.symbol} ${item.date_min ?? ""} ${item.date_max ?? ""}`,
  20,
);
const canAddCredential = computed(() => !credentials.value.some((item) => item.status !== "revoked"));
let refreshTimer: number | undefined;
let refreshFailures = 0;
let refreshStopped = false;
const refreshIntervalMs = 5000;
const maxRefreshBackoffMs = 60000;
const ACTIVE_PROGRESS_STATES = new Set(["queued", "pending", "running", "syncing", "waiting_for_data"]);

function needsProgressRefresh(value: DataCenterStatus | null): boolean {
  if (!value) return false;
  return [
    ...value.jobs,
    ...value.security_master_jobs,
    ...value.automation.jobs,
    ...value.data_tasks,
    ...value.data_demands,
  ].some((item) => ACTIVE_PROGRESS_STATES.has(String(item.status)));
}

const taskStatusLabel = (value: string) => ({
  queued: "已排队", syncing: "同步中", waiting_for_data: "等待数据", running: "运行中",
  ready: "已就绪", completed: "已完成", partial: "部分完成", failed: "失败", cancelled: "已取消",
}[value] ?? value);
const taskStageLabel = (value: string) => ({
  queued: "等待调度", synchronizing: "同步并校验", verified: "完整性已验证",
  preparing_data: "准备训练数据", training: "训练模型", finished: "已结束", failed: "处理失败",
}[value] ?? value);
const taskStatusType = (value: string) => value === "completed" || value === "ready" ? "success"
  : value === "failed" ? "danger" : value === "partial" ? "warning" : "info";

async function loadCatalogue() {
  catalogueLoading.value = true;
  try {
    catalogue.value = await listSecurities({
      query: catalogueFilters.query.trim(),
      statuses: catalogueFilters.statuses,
      exchanges: catalogueFilters.exchanges,
      limit: cataloguePageSize,
      offset: (cataloguePage.value - 1) * cataloguePageSize,
    });
  } finally {
    catalogueLoading.value = false;
  }
}

function applyProgressStatus(next: DataCenterStatus) {
  if (!status.value) {
    status.value = next;
    return;
  }
  status.value = { ...mergeDataCenterProgress(status.value, next), provider_budget: next.provider_budget };
}

async function load(options: { progressOnly?: boolean } = {}): Promise<boolean> {
  const progressOnly = options.progressOnly === true;
  if (!progressOnly) {
    if (status.value) refreshing.value = true;
    else loading.value = true;
  }
  error.value = "";
  try {
    const needsActivity = progressOnly || ["sync", "securities"].includes(activeTab.value);
    const next = await getDataCenterStatus(needsActivity ? "full" : "summary");
    activityLoaded.value = needsActivity;
    const hadStatus = status.value !== null;
    if (progressOnly) applyProgressStatus(next);
    else status.value = next;
    if (!status.value) return false;
    if (!progressOnly || !hadStatus) {
      Object.assign(automationForm, {
        enabled: status.value.automation.config.enabled,
        schedule_time: status.value.automation.config.schedule_time,
        catchup_days: status.value.automation.config.catchup_days,
        security_master_enabled: status.value.automation.config.security_master_enabled,
        version: status.value.automation.config.version,
      });
    }
    if (selectedJob.value) {
      selectedJob.value = status.value.jobs.find((item) => item.job_id === selectedJob.value?.job_id) ?? selectedJob.value;
    }
    if (selectedSecurityJob.value) {
      selectedSecurityJob.value = status.value.security_master_jobs.find((item) => item.job_id === selectedSecurityJob.value?.job_id) ?? selectedSecurityJob.value;
    }
    if (
      (!progressOnly || !hadStatus) &&
      activeTab.value === "securities" &&
      status.value.security_master.latest_snapshot
    ) await loadCatalogue();
    if (!progressOnly && needsProgressRefresh(status.value) && refreshTimer === undefined) {
      scheduleRefresh(refreshIntervalMs);
    }
    return true;
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : "数据中心加载失败";
    return false;
  } finally {
    if (!progressOnly) {
      loading.value = false;
      refreshing.value = false;
    }
  }
}

function scheduleRefresh(delayMs: number) {
  if (refreshStopped) return;
  refreshTimer = window.setTimeout(() => { void refreshStatus(); }, delayMs);
}

async function refreshStatus() {
  refreshTimer = undefined;
  if (refreshStopped) return;
  if (document.hidden) {
    scheduleRefresh(refreshIntervalMs);
    return;
  }
  const succeeded = await load({ progressOnly: true });
  refreshFailures = succeeded ? 0 : Math.min(refreshFailures + 1, 4);
  if (needsProgressRefresh(status.value)) {
    scheduleRefresh(Math.min(refreshIntervalMs * (2 ** refreshFailures), maxRefreshBackoffMs));
  }
}

onMounted(async () => {
  const [loaded] = await Promise.all([load(), loadReadinessPools()]);
  refreshFailures = loaded ? 0 : 1;
});
onBeforeUnmount(() => {
  refreshStopped = true;
  if (refreshTimer !== undefined) window.clearTimeout(refreshTimer);
});
watch(activeTab, (tab) => {
  if (tab === "capabilities") {
    void loadCapabilities();
  } else if (["sync", "securities"].includes(tab) && !activityLoaded.value) {
    void load();
  } else if (tab === "securities" && status.value?.security_master.latest_snapshot && !catalogue.value.snapshot) {
    void loadCatalogue();
  }
});

async function loadCapabilities() {
  if (capabilitiesLoading.value) return;
  capabilitiesLoading.value = true;
  capabilities.value = null;
  capabilitiesError.value = "";
  try {
    capabilities.value = await getMarketDataCapabilities();
  } catch (cause) {
    capabilitiesError.value = cause instanceof Error ? cause.message : "数据能力目录暂不可用";
  } finally {
    capabilitiesLoading.value = false;
  }
}

async function loadReadinessPools() {
  try {
    readinessPools.value = (await listStockPools(auth.token)).pools
      .filter((pool) => pool.status !== "deleted");
  } catch {
    readinessPools.value = [];
  }
}

async function selectReadinessPool(poolId: string) {
  readinessPoolId.value = poolId;
  readinessPoolMembers.value = [];
  readinessSelectedMembers.value = [];
  readinessResult.value = null;
  if (!poolId) return;
  readinessPoolBusy.value = true;
  try {
    const { pool } = await getStockPool(poolId, auth.token);
    const symbols = stockPoolSymbols(pool);
    readinessPoolMembers.value = symbols;
    readinessSelectedMembers.value = boundedReadinessSymbols(symbols);
    readinessForm.symbols = readinessSelectedMembers.value.join(",");
    if (symbols.length > 20) {
      ElMessage.info(`该股票池有 ${symbols.length} 只股票；单次最多检查 20 只，请在下方选择范围。`);
    } else if (!symbols.length) {
      ElMessage.warning("该股票池当前没有可检查的成分股");
    }
  } catch (exc) {
    ElMessage.error(exc instanceof Error ? exc.message : "读取股票池成分失败");
  } finally {
    readinessPoolBusy.value = false;
  }
}

function updateReadinessMembers(symbols: string[]) {
  readinessSelectedMembers.value = symbols;
  readinessForm.symbols = symbols.join(",");
  readinessResult.value = null;
}

function openCredential(item: DataSourceCredential | null = null) {
  editingCredential.value = item;
  credentialForm.label = item?.label ?? "Tushare 系统数据源";
  credentialForm.secret = "";
  credentialDialog.value = true;
}

async function saveCredential() {
  if (!credentialForm.label.trim() || !credentialForm.secret.trim()) return ElMessage.warning("请输入名称和 Tushare Token");
  busy.value = true;
  try {
    if (editingCredential.value) {
      await updateDataSourceCredential(editingCredential.value.credential_id, {
        label: credentialForm.label,
        secret: credentialForm.secret,
        expected_version: editingCredential.value.version,
        request_id: `browser-tushare-replace-${Date.now()}`,
      });
      ElMessage.success("Tushare Token 已安全替换");
    } else {
      await createDataSourceCredential({
        label: credentialForm.label,
        secret: credentialForm.secret,
        idempotency_key: `browser-tushare-create-${Date.now()}`,
      });
      ElMessage.success("Tushare 数据源已配置");
    }
    credentialDialog.value = false;
    credentialForm.secret = "";
    await load();
  } catch (exc) {
    ElMessage.error(exc instanceof Error ? exc.message : "保存数据源失败");
  } finally {
    busy.value = false;
  }
}

async function setCredentialStatus(item: DataSourceCredential, next: "active" | "disabled") {
  busy.value = true;
  try {
    await updateDataSourceCredential(item.credential_id, {
      label: item.label,
      status: next,
      expected_version: item.version,
      request_id: `browser-tushare-status-${Date.now()}`,
    });
    await load();
  } catch (exc) {
    ElMessage.error(exc instanceof Error ? exc.message : "更新数据源失败");
  } finally {
    busy.value = false;
  }
}

async function revoke(item: DataSourceCredential) {
  try {
    await ElMessageBox.confirm("撤销后加密密文会被清除，后续同步无法使用该 Token。", "撤销 Tushare 凭据", { type: "warning" });
    await revokeDataSourceCredential(item.credential_id, {
      expected_version: item.version,
      request_id: `browser-tushare-revoke-${Date.now()}`,
    });
    ElMessage.success("Tushare 凭据已撤销");
    await load();
  } catch (exc) {
    if (exc !== "cancel" && exc !== "close") ElMessage.error(exc instanceof Error ? exc.message : "撤销失败");
  }
}

async function runConnectionTest() {
  const input = { ...testForm };
  const revision = credentialRevision.value;
  busy.value = true;
  testResult.value = null;
  try {
    const result = (await testDataSource(input)).test;
    if (credentialRevision.value !== revision || testForm.symbol !== input.symbol || testForm.trade_date !== input.trade_date) return;
    testResult.value = result;
    ElMessage.info(dailyConnectionLabel(result));
  } catch (exc) {
    ElMessage.error(exc instanceof Error ? exc.message : "连接测试失败");
  } finally {
    busy.value = false;
  }
}

async function syncSecurityMaster() {
  busy.value = true;
  try {
    const response = await createSecurityMasterSyncJob();
    selectedSecurityJob.value = response.job;
    ElMessage.success("股票基本资料同步已创建");
    if (!["completed", "failed"].includes(response.job.status)) void pollSecurityJob(response.job.job_id);
    else await load();
  } catch (exc) {
    ElMessage.error(exc instanceof Error ? exc.message : "股票基本资料同步失败");
  } finally {
    busy.value = false;
  }
}

async function pollSecurityJob(jobId: string) {
  for (let attempt = 0; attempt < 120; attempt += 1) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    const job = (await getSecurityMasterSyncJob(jobId)).job;
    selectedSecurityJob.value = job;
    if (["completed", "failed"].includes(job.status)) {
      await load();
      return;
    }
  }
}

async function saveAutomation() {
  busy.value = true;
  try {
    const response = await updateMarketSyncAutomation({
      enabled: automationForm.enabled,
      schedule_time: automationForm.schedule_time,
      catchup_days: automationForm.catchup_days,
      security_master_enabled: automationForm.security_master_enabled,
      expected_version: automationForm.version,
      idempotency_key: `browser-market-config-${Date.now()}`,
    });
    automationForm.version = response.config.version;
    ElMessage.success("每日自动同步设置已保存");
    await load();
  } catch (exc) {
    ElMessage.error(exc instanceof Error ? exc.message : "保存自动同步设置失败");
  } finally {
    busy.value = false;
  }
}

async function triggerAutomation() {
  busy.value = true;
  try {
    await runMarketSyncNow();
    ElMessage.success("已提交立即同步请求，数据 Worker 将按交易日执行");
    await load();
  } catch (exc) {
    ElMessage.error(exc instanceof Error ? exc.message : "提交立即同步失败");
  } finally {
    busy.value = false;
  }
}

async function checkReadiness() {
  const symbols = readinessForm.symbols.split(/[，,\s]+/).map((item) => item.trim().toUpperCase()).filter(Boolean);
  if (!symbols.length) return ElMessage.warning("请输入至少一个股票代码");
  readinessBusy.value = true;
  readinessResult.value = null;
  try {
    readinessResult.value = await queryDataReadiness({
      symbols, start_date: readinessForm.start_date, end_date: readinessForm.end_date,
      use_case: readinessForm.use_case,
    });
  } catch (exc) {
    ElMessage.error(exc instanceof Error ? exc.message : "数据可用性检查失败");
  } finally {
    readinessBusy.value = false;
  }
}

function readinessLabel(value: DataReadinessResult["verdict"]) {
  return ({ usable: "可以使用", limited: "部分受限", unavailable: "暂不可用" } as const)[value];
}

function readinessType(value: DataReadinessResult["verdict"]) {
  return ({ usable: "success", limited: "warning", unavailable: "error" } as const)[value];
}

function goToSync() { activeTab.value = "sync"; }

async function changeCataloguePage(page: number) {
  cataloguePage.value = page;
  await loadCatalogue();
}

async function applyCatalogueFilters() {
  cataloguePage.value = 1;
  await loadCatalogue();
}

function qualityLabel(value: string) {
  return ({ empty: "暂无数据", observed: "已观察", issues: "需检查" } as Record<string, string>)[value] ?? value;
}

function sourceLabel(value: string) {
  return ({ credential_store: "数据库加密凭据", environment: "环境引导配置", ambiguous: "配置冲突", none: "未配置" } as Record<string, string>)[value] ?? value;
}

function securityStatusLabel(value: string) {
  return ({ L: "上市", P: "暂停上市", D: "退市" } as Record<string, string>)[value] ?? value;
}
</script>

<template>
  <section class="data-center-page">
    <div class="page-heading">
      <div><p>检查研究和回测所需数据是否齐全，并在缺失时继续同步。</p></div>
      <el-button v-if="!['funds', 'macro'].includes(activeTab)" :loading="refreshing || capabilitiesLoading"
        @click="activeTab === 'capabilities' ? loadCapabilities() : load()">刷新状态</el-button>
    </div>

    <ResearchPreparationApproval @securities="activeTab = 'securities'" />

    <div v-if="loading" class="base-loading" role="status" aria-live="polite">正在读取数据平面...</div>
    <div v-else-if="error && !status" class="base-error" role="alert">{{ error }}</div>

    <template v-else-if="status">
      <el-alert v-if="error" :title="error" type="warning" show-icon :closable="false" />
      <div class="stats-strip">
        <div class="stat-item"><span>数据源</span><strong>Tushare</strong><small>{{ status.source.configured ? "已配置 · 验证记录见数据能力" : "无可用凭据" }}</small></div>
        <div class="stat-item"><span>证券目录</span><strong>{{ status.security_master.total.toLocaleString() }}</strong><small>{{ status.security_master.status_counts.L }} 只上市</small></div>
        <div class="stat-item"><span>日线数据</span><strong>{{ status.coverage.row_count.toLocaleString() }}</strong><small>{{ status.coverage.symbol_count }} 个标的</small></div>
        <div class="stat-item"><span>日线质量</span><strong>{{ qualityLabel(status.quality) }}</strong><small>{{ evidenceTime(status.coverage.checked_at) || "检查时间未知" }}</small></div>
      </div>

      <el-alert title="股票目录与日线为平台共享数据。凭据只在服务端使用，内置宏观历史资料可独立导入。" type="info" show-icon :closable="false" />

      <el-tabs v-model="activeTab" class="workspace-tabs" @tab-change="updateTabLink">
        <el-tab-pane label="数据能力" name="capabilities" lazy>
          <el-alert v-if="capabilitiesError" :title="capabilitiesError" type="warning" :closable="false" show-icon />
          <MarketCapabilityTable v-if="capabilities" :capabilities="capabilities" />
          <p v-else-if="capabilitiesLoading" role="status">正在读取数据能力目录…</p>
        </el-tab-pane>
        <el-tab-pane label="数据质量" name="quality" lazy><LifecycleQuality /></el-tab-pane>
        <el-tab-pane label="数据源配置" name="source" lazy>
          <el-card shadow="never">
            <template #header><div class="card-header"><div><strong>Tushare 系统数据源</strong><p>固定官方协议端点 · AES-256-GCM 信封加密 · 管理员专用</p></div><el-button v-if="status.source.can_manage" type="primary" :disabled="!status.source.encryption.configured || !canAddCredential" @click="openCredential()">添加 Token</el-button></div></template>
            <el-table :data="credentials" empty-text="尚未保存数据库凭据；可继续使用显式环境引导配置">
              <el-table-column prop="label" label="名称" min-width="180" />
              <el-table-column prop="masked" label="掩码" min-width="130" />
              <el-table-column label="状态" width="100"><template #default="scope"><el-tag :type="scope.row.status === 'active' ? 'success' : scope.row.status === 'revoked' ? 'danger' : 'info'">{{ scope.row.status }}</el-tag></template></el-table-column>
              <el-table-column prop="version" label="版本" width="80" />
              <el-table-column prop="updated_at" label="更新时间" min-width="180" />
              <el-table-column v-if="status.source.can_manage" label="操作" min-width="250"><template #default="scope"><el-button link type="primary" :disabled="scope.row.status === 'revoked'" @click="openCredential(scope.row)">替换</el-button><el-button v-if="scope.row.status === 'active'" link @click="setCredentialStatus(scope.row, 'disabled')">停用</el-button><el-button v-else-if="scope.row.status === 'disabled'" link @click="setCredentialStatus(scope.row, 'active')">启用</el-button><el-button link type="danger" :disabled="scope.row.status === 'revoked'" @click="revoke(scope.row)">撤销</el-button></template></el-table-column>
            </el-table>
          </el-card>
          <el-card v-if="status.source.can_manage" shadow="never">
            <template #header><div><strong>连接测试</strong><p>将对指定标的和交易日发起一次真实日线请求，可能占用额度。测试只核验本次请求，不会同步行情。验证记录见“数据能力”。</p></div></template>
            <el-form inline class="inline-form"><el-form-item label="股票代码"><el-input v-model.trim="testForm.symbol" maxlength="9" placeholder="代码及交易所后缀" /></el-form-item><el-form-item label="交易日"><el-input v-model.trim="testForm.trade_date" maxlength="8" placeholder="YYYYMMDD" /></el-form-item><el-form-item><el-button type="primary" :loading="busy" :disabled="!status.source.configured || !testForm.symbol || !testForm.trade_date" @click="runConnectionTest">测试连接</el-button></el-form-item></el-form>
            <el-descriptions v-if="testResult" :column="3" border><el-descriptions-item label="结果">{{ dailyConnectionLabel(testResult) }}</el-descriptions-item><el-descriptions-item label="凭据来源">{{ sourceLabel(String(testResult.credential_source)) }}</el-descriptions-item><el-descriptions-item label="返回行数">{{ testResult.row_count ?? "未知" }}</el-descriptions-item><el-descriptions-item label="延迟">{{ testResult.latency_ms }} ms</el-descriptions-item><el-descriptions-item label="端点">{{ testResult.endpoint }}</el-descriptions-item><el-descriptions-item label="北京时间">{{ evidenceTime(String(testResult.checked_at)) || "未知" }}</el-descriptions-item></el-descriptions>
          </el-card>
        </el-tab-pane>

        <el-tab-pane label="股票清单" name="securities" lazy>
          <el-card shadow="never">
            <template #header><div class="card-header"><div><strong>股票基本资料</strong><p>一次原子同步上市、暂停上市和退市证券；失败不会替换当前目录。</p></div><el-button type="primary" :loading="busy" :disabled="!status.source.configured" @click="syncSecurityMaster">同步基本资料</el-button></div></template>
            <el-descriptions :column="4" border>
              <el-descriptions-item label="总计">{{ status.security_master.total }}</el-descriptions-item>
              <el-descriptions-item label="上市">{{ status.security_master.status_counts.L }}</el-descriptions-item>
              <el-descriptions-item label="暂停上市">{{ status.security_master.status_counts.P }}</el-descriptions-item>
              <el-descriptions-item label="退市">{{ status.security_master.status_counts.D }}</el-descriptions-item>
              <el-descriptions-item label="快照" :span="4">{{ status.security_master.latest_snapshot?.snapshot_id ?? "尚未同步" }}</el-descriptions-item>
            </el-descriptions>
            <p v-if="syncFailureLabel(selectedSecurityJob?.error_code)" role="alert">{{ syncFailureLabel(selectedSecurityJob?.error_code) }}</p>
            <el-progress v-if="selectedSecurityJob" class="job-progress" :percentage="selectedSecurityJob.progress" :status="selectedSecurityJob.status === 'failed' ? 'exception' : selectedSecurityJob.status === 'completed' ? 'success' : undefined" />
            <el-alert
              v-if="selectedSecurityJob?.status === 'completed' && selectedSecurityJob.records_quarantined > 0"
              :title="`同步完成：已隔离 ${selectedSecurityJob.records_quarantined} 条非规范 Tushare 历史别名，未写入权威股票清单。`"
              type="warning"
              show-icon
              :closable="false"
            />
          </el-card>
          <el-card shadow="never">
            <template #header><div><strong>规范证券目录</strong><p>可搜索和筛选股票；结果来自当前不可变目录快照。</p></div></template>
            <div class="catalogue-toolbar">
              <el-input v-model="catalogueFilters.query" clearable placeholder="代码 / 名称" @keyup.enter="applyCatalogueFilters" />
              <el-select v-model="catalogueFilters.statuses" multiple collapse-tags placeholder="上市状态"><el-option label="上市" value="L" /><el-option label="暂停上市" value="P" /><el-option label="退市" value="D" /></el-select>
              <el-select v-model="catalogueFilters.exchanges" multiple collapse-tags placeholder="交易所"><el-option label="上交所" value="SSE" /><el-option label="深交所" value="SZSE" /><el-option label="北交所" value="BSE" /></el-select>
              <el-button :loading="catalogueLoading" @click="applyCatalogueFilters">查询</el-button>
            </div>
            <el-table v-loading="catalogueLoading" :data="catalogue.securities" empty-text="请先同步股票基本资料">
              <el-table-column prop="symbol" label="代码" width="120" />
              <el-table-column prop="name" label="名称" min-width="140" />
              <el-table-column prop="exchange" label="交易所" width="90" />
              <el-table-column prop="market" label="板块" width="100" />
              <el-table-column prop="industry" label="行业" min-width="120" />
              <el-table-column label="状态" width="100"><template #default="scope"><el-tag :type="scope.row.list_status === 'L' ? 'success' : scope.row.list_status === 'D' ? 'info' : 'warning'">{{ securityStatusLabel(scope.row.list_status) }}</el-tag></template></el-table-column>
              <el-table-column prop="list_date" label="上市日期" width="110" />
              <el-table-column prop="delist_date" label="退市日期" width="110" />
            </el-table>
            <div class="catalogue-footer"><span>当前目录快照 {{ catalogue.snapshot?.snapshot_id ?? "-" }}</span><el-pagination background layout="prev, pager, next, total" :page-size="cataloguePageSize" :total="catalogue.total" :current-page="cataloguePage" @current-change="changeCataloguePage" /></div>
          </el-card>
        </el-tab-pane>

        <el-tab-pane label="宏观经济" name="macro" lazy>
          <MacroDatabase v-if="activeTab === 'macro'" />
        </el-tab-pane>
        <el-tab-pane label="基金目录" name="funds" lazy>
          <FundCatalogue :can-manage="auth.isAdmin" :active="activeTab === 'funds'" />
        </el-tab-pane>

        <el-tab-pane label="行情同步" name="sync" lazy>
          <ResearchSyncRequests view="operations" />
          <el-card v-if="status.source.can_manage" shadow="never">
            <template #header><div class="card-header"><div><strong>每日自动同步</strong><p>按 Asia/Shanghai 交易日历，在盘后一次获取全市场日线并追赶遗漏交易日。</p></div><el-button type="primary" plain :loading="busy" :disabled="!status.source.configured" @click="triggerAutomation">立即检查并同步</el-button></div></template>
            <el-alert
              :title="status.automation.worker.healthy ? '数据 Worker 运行正常' : '数据 Worker 未运行或心跳已过期'"
              :type="status.automation.worker.healthy ? 'success' : 'warning'"
              show-icon
              :closable="false"
            />
            <el-alert
              class="provider-budget-alert"
              type="info"
              show-icon
              :closable="false"
              :title="budgetSummary"
              :description="`请求间隔至少 ${status.provider_budget.configured_request_interval_seconds} 秒。日线每次最多 ${status.provider_budget.daily_rows_per_call.toLocaleString()} 行。积分按配置调度，实际权限以各接口回执为准。`"
            />
            <details class="provider-usage">
              <summary>
                {{ callsToday == null ? "暂时无法读取调用量" : `今日已调度 ${callsToday.toLocaleString()} 次` }} · 查看接口回执
              </summary>
              <p>按北京时间统计本系统所有任务，含重试。回执仅展示当前密钥版本最近一次核验结果，未核验不代表无权限。</p>
              <el-table :data="interfaceUsage" empty-text="尚无可用的调用记录">
                <el-table-column prop="endpoint" label="接口" min-width="150" />
                <el-table-column prop="count" label="今日次数" width="92" />
                <el-table-column label="最近回执" min-width="200">
                  <template #default="{ row }">{{ evidenceLabel(row.proof) }}{{ row.proof?.row_count != null ? `（${row.proof.row_count} 行）` : "" }}</template>
                </el-table-column>
                <el-table-column label="核验时间" min-width="172">
                  <template #default="{ row }">{{ evidenceTime(row.proof?.checked_at) || "—" }}</template>
                </el-table-column>
              </el-table>
            </details>
            <el-form label-position="top" class="automation-form">
              <div class="automation-grid">
                <el-form-item label="自动同步"><el-switch v-model="automationForm.enabled" active-text="启用" inactive-text="关闭" /></el-form-item>
                <el-form-item label="盘后执行时间"><el-time-picker v-model="automationForm.schedule_time" format="HH:mm" value-format="HH:mm" placeholder="18:30" /></el-form-item>
                <el-form-item label="重启追赶天数"><el-input-number v-model="automationForm.catchup_days" :min="1" :max="30" /></el-form-item>
                <el-form-item label="同步前刷新股票清单"><el-switch v-model="automationForm.security_master_enabled" active-text="启用" inactive-text="关闭" /></el-form-item>
              </div>
              <div class="automation-actions"><div><el-tag effect="plain">交易日历</el-tag><el-tag effect="plain">未复权全市场日线</el-tag><el-tag effect="plain">停复牌与涨跌停</el-tag><el-tag effect="plain">复权因子</el-tag><el-tag effect="plain">实施公司行动</el-tag><el-tag effect="plain">每日估值因子</el-tag><el-tag effect="plain">沪深300基准/成分</el-tag><el-tag effect="plain">策略声明财务指标</el-tag><span>固定时区：Asia/Shanghai</span></div><el-button type="primary" :loading="busy" @click="saveAutomation">保存设置</el-button></div>
            </el-form>
            <el-descriptions :column="3" border class="automation-status">
              <el-descriptions-item label="最新开市日">{{ status.automation.latest_calendar_open_date ?? "尚未获取" }}</el-descriptions-item>
              <el-descriptions-item label="最新完整行情">{{ status.automation.latest_complete_session?.trade_date ?? "尚未完成" }}</el-descriptions-item>
              <el-descriptions-item label="下次检查">{{ status.automation.next_run_at }}</el-descriptions-item>
              <el-descriptions-item label="完整快照行数">{{ status.automation.latest_complete_session?.row_count?.toLocaleString() ?? "-" }}</el-descriptions-item>
              <el-descriptions-item label="最近心跳">{{ status.automation.worker.heartbeat_at ?? "-" }}</el-descriptions-item>
              <el-descriptions-item label="最近错误">{{ status.automation.worker.last_error ?? "无" }}</el-descriptions-item>
            </el-descriptions>
            <div class="card-header index-catalog-header">
              <div>
                <strong>指数股票池数据</strong>
                <p>仅已通过精确快照成员数、权重和与内容哈希验证的指数可用于创建股票池。</p>
              </div>
              <el-tag :type="status.index_catalog.available_total === status.index_catalog.total ? 'success' : 'warning'">
                {{ status.index_catalog.available_total }}/{{ status.index_catalog.total }} 可用
              </el-tag>
            </div>
            <el-table :data="status.index_catalog.indices" size="small" empty-text="暂无指数目录">
              <el-table-column prop="name" label="指数" min-width="130" />
              <el-table-column prop="index_symbol" label="代码" min-width="120" />
              <el-table-column label="状态" width="110">
                <template #default="scope">
                  <el-tag :type="scope.row.selectable ? 'success' : 'warning'">
                    {{ scope.row.selectable ? "可创建" : "等待同步" }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="latest_snapshot_date" label="最新快照" min-width="120">
                <template #default="scope">{{ scope.row.latest_snapshot_date ?? "-" }}</template>
              </el-table-column>
              <el-table-column prop="member_count" label="成分数" width="90" />
            </el-table>
            <el-table :data="status.automation.jobs" empty-text="暂无自动同步任务" size="small">
              <el-table-column prop="trade_date" label="交易日" width="110" /><el-table-column prop="status" label="状态" width="100" /><el-table-column prop="attempts" label="尝试" width="80" /><el-table-column prop="rows_received" label="获取" width="100" /><el-table-column prop="rows_inserted" label="新增" width="100" /><el-table-column prop="rows_kept" label="保留" width="100" />
              <el-table-column label="说明" min-width="220">
                <template #default="{ row }">{{ syncFailureLabel(row.error_code) ?? row.error_message ?? "—" }}</template>
              </el-table-column>
            </el-table>
          </el-card>
          <el-card shadow="never" class="task-board">
            <template #header><div class="card-header"><div><strong>后台任务进度</strong><p>统一展示同步、按需补数、股票目录和机器学习数据准备；进度来自持久任务单元，可在服务重启后继续。</p></div><el-tag effect="plain">每 5 秒刷新</el-tag></div></template>
            <el-table :data="status.data_tasks" empty-text="暂无后台数据任务" size="small">
              <el-table-column prop="title" label="任务" min-width="170" />
              <el-table-column label="状态" width="105"><template #default="scope"><el-tag :type="taskStatusType(scope.row.status)">{{ taskStatusLabel(scope.row.status) }}</el-tag></template></el-table-column>
              <el-table-column label="当前阶段" min-width="130"><template #default="scope">{{ taskStageLabel(scope.row.stage) }}</template></el-table-column>
              <el-table-column label="进度" min-width="230">
                <template #default="scope"><el-progress :percentage="scope.row.progress.percent" :status="scope.row.status === 'failed' ? 'exception' : ['completed', 'ready'].includes(scope.row.status) ? 'success' : undefined" /><small>{{ scope.row.progress.completed.toLocaleString() }} / {{ scope.row.progress.total.toLocaleString() }} {{ scope.row.progress.unit === 'symbols' ? '只标的' : scope.row.progress.unit === 'records' ? '条记录' : '个数据单元' }}</small></template>
              </el-table-column>
              <el-table-column label="新增行" width="100"><template #default="scope">{{ scope.row.rows.toLocaleString() }}</template></el-table-column>
              <el-table-column label="说明" min-width="190"><template #default="scope">{{ scope.row.safe_error ?? '—' }}</template></el-table-column>
              <el-table-column prop="updated_at" label="更新时间" min-width="180" />
            </el-table>
          </el-card>
          <el-card shadow="never">
            <template #header><div><strong>同步历史</strong><p>任务与逐标的结果持久化；增量模式从每只股票最后一个已存日期之后继续。</p></div></template>
            <el-table :data="status.jobs" empty-text="暂无同步任务" @row-click="selectedJob = $event"><el-table-column prop="job_id" label="任务" min-width="220" show-overflow-tooltip /><el-table-column prop="mode" label="模式" width="110" /><el-table-column prop="symbol_count" label="标的" width="90" /><el-table-column prop="status" label="状态" width="110" /><el-table-column prop="rows_inserted" label="新增行" width="100" /><el-table-column prop="rows_kept" label="保留行" width="100" /><el-table-column prop="created_at" label="创建时间" min-width="180" />
              <el-table-column label="说明" min-width="220">
                <template #default="{ row }">{{ syncFailureLabel(row.error_code) ?? (row.status === "failed" || row.status === "partial" ? "请查看逐标的结果" : "—") }}</template>
              </el-table-column>
            </el-table>
          </el-card>
          <el-card shadow="never">
            <template #header><div><strong>小巴按需准备</strong><p>小巴提交冻结股票池、日期和用途；可信数据 Worker 同步后，以完整性校验结果通知小巴继续研究。</p></div></template>
            <el-table :data="status.data_demands" empty-text="暂无小巴按需数据任务" size="small">
              <el-table-column prop="demand_id" label="需求" min-width="210" show-overflow-tooltip />
              <el-table-column label="用途" width="120"><template #default="scope">{{ ({ research: "市场研究", backtest: "策略回测", machine_learning: "机器学习" } as Record<string, string>)[scope.row.purpose] ?? scope.row.purpose }}</template></el-table-column>
              <el-table-column label="范围" min-width="210"><template #default="scope">{{ scope.row.scope.kind === "index_snapshot" ? `${scope.row.scope.index_symbol} · 截至 ${scope.row.scope.requested_as_of} 的单次快照` : `${scope.row.scope.symbol_count} 只 · ${scope.row.scope.start_date}—${scope.row.scope.end_date}` }}</template></el-table-column>
              <el-table-column label="分片" width="100"><template #default="scope">{{ scope.row.progress.ready_partitions }}/{{ scope.row.progress.partition_count }}</template></el-table-column>
              <el-table-column label="状态" width="110"><template #default="scope"><el-tag :type="scope.row.status === 'ready' ? 'success' : scope.row.status === 'failed' ? 'danger' : scope.row.status === 'partial' ? 'warning' : 'info'">{{ ({ queued: "已排队", syncing: "准备中", ready: "已就绪", partial: "部分就绪", failed: "失败" } as Record<string, string>)[scope.row.status] }}</el-tag></template></el-table-column>
              <el-table-column prop="notification" label="通知" min-width="220" />
              <el-table-column prop="updated_at" label="更新时间" min-width="180" />
            </el-table>
          </el-card>
          <el-card v-if="selectedJob" shadow="never"><template #header><strong>任务明细 · {{ selectedJob.job_id }}</strong></template><el-progress :percentage="selectedJob.progress" :status="selectedJob.status === 'failed' ? 'exception' : selectedJob.status === 'completed' ? 'success' : undefined" /><p v-if="selectedJob.results_truncated" class="bounded-note">逐标的结果已按公开合同截断：显示 {{ selectedJob.symbol_results.length }} / {{ selectedJob.result_count }}</p><el-table :data="selectedJob.symbol_results" size="small"><el-table-column prop="symbol" label="标的" width="120" /><el-table-column prop="status" label="状态" width="100" /><el-table-column prop="rows_received" label="获取" width="90" /><el-table-column prop="rows_inserted" label="新增" width="90" /><el-table-column prop="date_min" label="起始" width="110" /><el-table-column prop="date_max" label="结束" width="110" />
              <el-table-column label="说明" min-width="220">
                <template #default="{ row }">{{ syncFailureLabel(row.error_code) ?? row.message ?? "—" }}</template>
              </el-table-column>
            </el-table>
          </el-card>
        </el-tab-pane>

        <el-tab-pane label="覆盖审计" name="coverage" lazy>
          <el-card shadow="never" class="readiness-card">
            <template #header><div><strong>这批数据现在能用吗？</strong><p>按股票、日期和用途检查本地数据。日期默认从 30 天前至今天，检查本身不向数据源取数。</p></div></template>
            <el-form label-position="top">
              <div class="readiness-pool-row">
                <el-form-item label="从已有股票池选择（可选）">
                  <el-select
                    :model-value="readinessPoolId"
                    aria-label="选择数据可用性股票池"
                    clearable
                    filterable
                    :loading="readinessPoolBusy"
                    placeholder="选择股票池后自动带入成分股"
                    @update:model-value="selectReadinessPool"
                  >
                    <el-option
                      v-for="pool in readinessPools"
                      :key="String(pool.pool_id)"
                      :label="`${String(pool.name ?? '未命名股票池')}（${Number(pool.member_count ?? 0)} 只）`"
                      :value="String(pool.pool_id)"
                    />
                  </el-select>
                </el-form-item>
                <el-form-item v-if="readinessPoolMembers.length" label="本次检查成分（最多 20 只）">
                  <el-select
                    :model-value="readinessSelectedMembers"
                    aria-label="选择本次检查成分"
                    multiple
                    filterable
                    collapse-tags
                    collapse-tags-tooltip
                    :multiple-limit="20"
                    @update:model-value="updateReadinessMembers"
                  >
                    <el-option v-for="symbol in readinessPoolMembers" :key="symbol" :label="symbol" :value="symbol" />
                  </el-select>
                </el-form-item>
              </div>
              <div class="readiness-form">
                <el-form-item label="股票代码"><el-input v-model="readinessForm.symbols" placeholder="多个代码用逗号分隔，最多 20 个" /></el-form-item>
                <el-form-item label="开始日期"><el-input v-model="readinessForm.start_date" maxlength="8" /></el-form-item>
                <el-form-item label="结束日期"><el-input v-model="readinessForm.end_date" maxlength="8" /></el-form-item>
                <el-form-item label="准备做什么"><el-select v-model="readinessForm.use_case"><el-option label="研究走势" value="research" /><el-option label="运行回测" value="backtest" /></el-select></el-form-item>
              </div>
              <el-button type="primary" :loading="readinessBusy" @click="checkReadiness">检查可用性</el-button>
            </el-form>
            <div v-if="readinessResult" class="readiness-result">
              <el-alert :title="readinessLabel(readinessResult.verdict)" :type="readinessType(readinessResult.verdict)" show-icon :closable="false"
                :description="`已核对 ${readinessResult.scope.symbol_count} 只股票、${readinessResult.summary.required_sessions} 个交易日；缺少 ${readinessResult.summary.missing_items} 项必要数据。`" />
              <div v-if="readinessResult.datasets.length" class="dataset-tags"><el-tag v-for="item in readinessResult.datasets" :key="item.label" type="warning">{{ item.label }} · 缺 {{ item.missing_count }}</el-tag></div>
              <el-table v-if="readinessResult.issues.length" :data="readinessResult.issues" size="small">
                <el-table-column prop="symbol" label="股票" width="120" /><el-table-column prop="trade_date" label="交易日" width="110" />
                <el-table-column prop="label" label="缺少内容" min-width="150" /><el-table-column prop="impact" label="影响" min-width="190" />
                <el-table-column prop="recommended_action" label="下一步" min-width="160" />
              </el-table>
              <div v-if="readinessResult.verdict !== 'usable'" class="readiness-next"><span>{{ status.source.can_manage ? "可以前往行情同步补齐，再重新检查。" : "请联系管理员同步缺失范围，再重新检查。" }}</span><el-button v-if="status.source.can_manage" @click="goToSync">前往行情同步</el-button></div>
            </div>
          </el-card>
          <el-alert title="下方全局概览只说明已存数据量，不能代替上面的任务可用性检查。" type="info" show-icon :closable="false" />
          <div class="coverage-grid"><el-card shadow="never"><strong>总体覆盖</strong><el-descriptions :column="1" border><el-descriptions-item label="数据行">{{ status.coverage.row_count.toLocaleString() }}</el-descriptions-item><el-descriptions-item label="标的数">{{ status.coverage.symbol_count }}</el-descriptions-item><el-descriptions-item label="日期范围">{{ status.coverage.date_min ?? "-" }} — {{ status.coverage.date_max ?? "-" }}</el-descriptions-item><el-descriptions-item label="来源问题">{{ status.coverage.source_issues }}</el-descriptions-item><el-descriptions-item label="OHLC 问题">{{ status.coverage.ohlc_issues }}</el-descriptions-item></el-descriptions></el-card><el-card shadow="never"><strong>数据集分组</strong><el-table :data="status.coverage.groups" empty-text="暂无数据"><el-table-column prop="data_source" label="来源" /><el-table-column prop="asset_type" label="资产" /><el-table-column prop="row_count" label="数据行" /><el-table-column prop="symbol_count" label="标的" /></el-table></el-card></div>
          <el-card shadow="never"><template #header><strong>已同步标的覆盖</strong></template><ListFilterPagination v-model:query="coveragePages.query.value" v-model:page="coveragePages.page.value" :page-size="coveragePages.pageSize.value" :total="coveragePages.total.value" placeholder="筛选股票代码或日期" label="覆盖记录分页"><el-table :data="coveragePages.pageItems.value" empty-text="暂无覆盖记录"><el-table-column prop="symbol" label="股票代码" /><el-table-column prop="row_count" label="数据行" /><el-table-column prop="date_min" label="最早日期" /><el-table-column prop="date_max" label="最晚日期" /></el-table></ListFilterPagination></el-card>
        </el-tab-pane>
      </el-tabs>
    </template>

    <el-dialog v-model="credentialDialog" :title="editingCredential ? '替换 Tushare Token' : '配置 Tushare Token'" width="min(520px, 92vw)" destroy-on-close><el-form label-position="top"><el-form-item label="名称"><el-input v-model="credentialForm.label" maxlength="120" /></el-form-item><el-form-item label="Tushare Token"><el-input v-model="credentialForm.secret" type="password" show-password autocomplete="new-password" placeholder="写入后仅显示掩码" /></el-form-item></el-form><template #footer><el-button @click="credentialDialog = false">取消</el-button><el-button type="primary" :loading="busy" @click="saveCredential">安全保存</el-button></template></el-dialog>
  </section>
</template>

<style scoped>
.data-center-page { grid-template-columns: minmax(0, 1fr); display: grid; gap: 1rem; min-width: 0; }
.page-heading, .card-header { align-items: center; display: flex; gap: 1rem; justify-content: space-between; }
.page-heading h1 { font-size: clamp(24px, 3vw, 34px); margin: 0; }
.page-heading p, .card-header p { color: var(--byq-text-muted); margin: .35rem 0 0; }
.eyebrow { color: var(--byq-brand) !important; font-size: 11px; font-weight: 800; letter-spacing: .14em; text-transform: uppercase; }
.stat-item small, .bounded-note, .catalogue-footer { color: var(--byq-text-muted); }
.stat-item small { display: block; font-size: 11px; margin-top: .25rem; }
.workspace-tabs :deep(.el-tabs__content) { overflow: visible; }
.workspace-tabs { min-width: 0; }
.workspace-tabs :deep(.el-tab-pane) { grid-template-columns: minmax(0, 1fr); display: grid; gap: 1rem; }
.inline-form { align-items: end; }
.automation-form { margin-top: 1rem; }
.provider-budget-alert, .provider-usage { margin-top: .75rem; }
.provider-usage summary { cursor: pointer; color: var(--el-color-primary); font-weight: 600; }
.provider-usage p { font-size: .875rem; color: var(--el-text-color-secondary); }
.automation-grid { display: grid; gap: 1rem; grid-template-columns: repeat(4, minmax(0, 1fr)); }
.automation-actions { align-items: center; display: flex; gap: 1rem; justify-content: space-between; }
.automation-actions > div { align-items: center; color: var(--byq-text-muted); display: flex; flex-wrap: wrap; gap: .5rem; }
.automation-status { margin: 1rem 0; }
.catalogue-toolbar .el-select { width: 100%; }
.coverage-grid { display: grid; gap: 1rem; grid-template-columns: minmax(260px, .7fr) minmax(0, 1.3fr); }
.readiness-form { display: grid; gap: .75rem; grid-template-columns: minmax(220px, 1.4fr) repeat(3, minmax(130px, .6fr)); }.readiness-result { display: grid; gap: .75rem; margin-top: 1rem; }.dataset-tags { display: flex; flex-wrap: wrap; gap: .5rem; }.readiness-next { align-items: center; color: var(--byq-text-muted); display: flex; justify-content: space-between; }
.readiness-pool-row { display: grid; gap: .75rem; grid-template-columns: repeat(2, minmax(220px, 1fr)); }
.readiness-pool-row :deep(.el-select) { width: 100%; }
.coverage-grid :deep(.el-descriptions) { margin-top: 1rem; }
.catalogue-toolbar { display: grid; gap: .75rem; grid-template-columns: minmax(180px, 1fr) minmax(160px, .7fr) minmax(160px, .7fr) auto; margin-bottom: 1rem; }
.catalogue-footer { align-items: center; display: flex; font-size: 12px; gap: 1rem; justify-content: space-between; margin-top: 1rem; }
.job-progress { margin-top: 1rem; }
.bounded-note { font-size: 12px; }
@media (max-width: 760px) {
  .page-heading, .card-header, .catalogue-footer { align-items: flex-start; flex-direction: column; }
  .automation-grid, .coverage-grid, .catalogue-toolbar, .readiness-form, .readiness-pool-row { grid-template-columns: 1fr; }
  .automation-actions { align-items: stretch; flex-direction: column; }
  .stats-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .catalogue-footer :deep(.el-pagination) { flex-wrap: wrap; }
}
</style>
