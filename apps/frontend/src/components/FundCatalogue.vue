<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";
import { Refresh, Search } from "@element-plus/icons-vue";
import {
  DataCenterRequestError, getFundCatalogueDetail, getFundCatalogueSync, getFundManagerDisclosures,
  listFundCatalogue, startFundCatalogueSync,
} from "@/api/dataCenter";
import type {
  FundCatalogueCategory, FundCatalogueDetail, FundCatalogueFilters, FundCatalogueRecord,
  FundCatalogueSyncRun, FundManagerDisclosure, FundSyncMode,
} from "@/api/dataCenter";
import { evidenceTime } from "@/marketAccess";
import { useAuthStore } from "@/stores/auth";

const props = withDefaults(defineProps<{ canManage?: boolean; standalone?: boolean; active?: boolean }>(), { active: true });
const auth = useAuthStore();
const markets = { E: "场内", O: "场外" } as const;
const statuses = { L: "上市 / 存续", D: "退市 / 终止", I: "发行期" } as const;
const categories: Record<FundCatalogueCategory, string> = {
  ETF: "ETF", LOF: "LOF", equity: "股票", mixed: "混合", bond: "债券", money_market: "货币", QDII: "QDII",
};
const fields = {
  ts_code: "基金代码", name: "基金名称", management: "基金管理人", custodian: "托管人",
  fund_type: "基金类型", invest_type: "投资类型", type: "运作方式", found_date: "成立日期",
  list_date: "上市日期", issue_date: "发行日期", delist_date: "退市日期", due_date: "到期日期",
  purc_startdate: "申购起始日", redm_startdate: "赎回起始日", benchmark: "业绩比较基准",
  m_fee: "管理费（来源原值）", c_fee: "托管费（来源原值）", market: "市场", status: "状态",
  categories: "目录分类", missing_fields: "字段缺口",
};
const displayFields = ["management", "custodian", "fund_type", "invest_type", "type", "found_date", "issue_date",
  "list_date", "delist_date", "due_date", "purc_startdate", "redm_startdate", "m_fee", "c_fee", "benchmark"] as const;
const dateFields = new Set<string>(["found_date", "issue_date", "list_date", "delist_date", "due_date", "purc_startdate", "redm_startdate"]);
const runLabels = { queued: "排队中", running: "同步中", completed: "已完成", failed: "失败" };
const modeLabels = { full: "全量同步", incremental: "增量同步" };
const changes: Record<string, string> = { added: "新增", updated: "资料更新", status_changed: "状态变更" };
const lifecycleWarnings: Record<string, string> = {
  listed_status_with_delist_date: "来源标为存续，但同时记录了退市日期",
  historical_provider_code: "来源历史代码，仅供目录查阅",
};
const managerFields: Record<string, string> = { name: "经理姓名", begin_date: "任职起始日", ann_date: "公告日" };
const pageSize = 25;
const filters = reactive<FundCatalogueFilters>({ q: "", market: "", status: "", category: "" });
const applied = ref<FundCatalogueFilters>({});
const page = ref(1);
const result = ref<Awaited<ReturnType<typeof listFundCatalogue>>>();
const loading = ref(true);
const listError = ref("");
const syncError = ref("");
const syncReady = ref(false);
const syncLoading = ref(false);
const syncMode = ref<FundSyncMode>();
const syncRuns = ref<FundCatalogueSyncRun[]>([]);
const missingFields = computed(() => Object.entries(result.value?.version?.coverage?.missing_fields ?? {})
  .filter(([, count]) => count > 0));
const syncPending = computed(() => syncRuns.value.some(({ status }) => status === "queued" || status === "running"));
const dialogOpen = ref(false);
const selected = ref<FundCatalogueRecord>();
const detail = ref<FundCatalogueDetail>();
const managerApplicable = computed(() => /^\d{6}\.(OF|SH|SZ)$/.test(selected.value?.ts_code ?? ""));
const detailError = ref("");
const managers = ref<FundManagerDisclosure>();
const managerLoading = ref(false);
const managerError = ref("");
let queryGeneration = 0;
let detailGeneration = 0;
let syncTimer: ReturnType<typeof setTimeout> | undefined;
let stopped = false;

function date(value: string | null | undefined) {
  return value?.replace(/^(\d{4})(\d{2})(\d{2})$/, "$1-$2-$3") || "—";
}

function fieldLabel(key: string) {
  return fields[key as keyof typeof fields] ?? key;
}

function statusLabel(status: FundCatalogueRecord["status"] | undefined) {
  return status ? statuses[status] ?? "状态未知" : "—";
}

function fieldValue(key: keyof FundCatalogueRecord, row: FundCatalogueRecord) {
  const value = row[key];
  if (dateFields.has(key)) return date(value as string | null);
  if (key === "status") return statusLabel(row.status);
  if (key === "market") return markets[row.market];
  if (key === "categories") return row.categories.map(category => categories[category]).join("、") || "—";
  return value ?? "—";
}

function changedFields(previous: FundCatalogueRecord, current: FundCatalogueRecord) {
  return (["name", "status", "market", "categories", ...displayFields] as const)
    .filter(key => fieldValue(key, previous) !== fieldValue(key, current));
}

function failureLabel(error: string | null) {
  if (!error) return "同步未完成";
  return ({
    provider_rate_limited: "Tushare 请求受限", provider_denied: "Tushare 接口权限不足",
    provider_credentials_missing: "未配置可用的 Tushare 凭据",
    worker_interrupted: "工作进程中断", incomplete_catalog: "目录覆盖核验未通过",
    provider_unavailable: "暂时无法访问 Tushare", provider_protocol_error: "Tushare 响应未通过校验",
    catalog_storage_unavailable: "目录存储暂不可用",
  } as Record<string, string>)[error] ?? `同步失败（${error}）`;
}

async function loadPage(next = page.value) {
  const generation = ++queryGeneration;
  loading.value = true;
  listError.value = "";
  try {
    const data = await listFundCatalogue(applied.value, { limit: pageSize, offset: (next - 1) * pageSize });
    if (generation !== queryGeneration || stopped) return;
    const lastPage = Math.max(1, Math.ceil(data.total / pageSize));
    if (next > lastPage) return await loadPage(lastPage);
    result.value = data;
    page.value = next;
  } catch (error) {
    if (generation === queryGeneration) {
      listError.value = error instanceof DataCenterRequestError && error.status === 401
        ? "登录已失效，请重新登录。" : "暂时无法读取基金目录，请重试。";
    }
  } finally {
    if (generation === queryGeneration) loading.value = false;
  }
}

function applyFilters() {
  applied.value = { ...filters, q: filters.q?.trim() };
  void loadPage(1);
}

function clearFilters() {
  Object.assign(filters, { q: "", market: "", status: "", category: "" });
  applyFilters();
}

async function loadSync() {
  if (!props.canManage || !props.active || stopped || syncLoading.value) return;
  clearTimeout(syncTimer);
  syncLoading.value = true;
  const wasPending = syncPending.value;
  let retry = false;
  try {
    const state = await getFundCatalogueSync();
    if (stopped) return;
    syncRuns.value = state.runs;
    syncReady.value = true;
    syncError.value = "";
    if (wasPending && !syncPending.value) void loadPage();
  } catch {
    if (stopped) return;
    syncError.value = "暂时无法确认同步状态，请刷新进度。";
    retry = wasPending;
  } finally {
    syncLoading.value = false;
    if (!stopped && props.active && (syncPending.value || retry)) {
      syncTimer = setTimeout(() => void loadSync(), retry ? 8000 : 3000);
    }
  }
}

async function sync(mode: FundSyncMode) {
  if (!props.canManage || !syncReady.value || syncLoading.value || syncMode.value || syncPending.value || syncError.value) return;
  syncMode.value = mode;
  try {
    const { run } = await startFundCatalogueSync(mode);
    if (stopped) return;
    syncRuns.value = [run, ...syncRuns.value.filter((item) => item.run_id !== run.run_id)];
    syncError.value = "";
    if (run.status === "completed") void loadPage();
    await loadSync();
  } catch (error) {
    if (stopped) return;
    if (error instanceof DataCenterRequestError && error.status === 409) {
      await loadSync();
    } else {
      syncError.value = error instanceof DataCenterRequestError && error.status === 403
        ? "此账号没有同步权限。" : "暂时无法确认同步是否已提交，请先刷新进度。";
    }
  } finally {
    syncMode.value = undefined;
  }
}

async function openDetail(fund: FundCatalogueRecord) {
  const generation = ++detailGeneration;
  selected.value = fund;
  detail.value = undefined;
  managers.value = undefined;
  detailError.value = "";
  managerError.value = "";
  managerLoading.value = false;
  dialogOpen.value = true;
  try {
    const data = await getFundCatalogueDetail(fund.ts_code);
    if (generation === detailGeneration && !stopped) detail.value = data;
  } catch {
    if (generation === detailGeneration) detailError.value = "基金详情暂时无法读取，请重试。";
  }
}

async function loadManagers(refresh = false) {
  if (!selected.value || !managerApplicable.value || managerLoading.value || (refresh && !props.canManage)) return;
  const generation = detailGeneration;
  managerLoading.value = true;
  managerError.value = "";
  try {
    const data = await getFundManagerDisclosures(selected.value.ts_code, refresh);
    if (generation === detailGeneration && !stopped) managers.value = data;
  } catch {
    if (generation === detailGeneration) managerError.value = "暂时无法读取经理披露，请重试。";
  } finally {
    if (generation === detailGeneration) managerLoading.value = false;
  }
}

watch(() => props.active, active => {
  if (active) {
    void loadPage();
    void loadSync();
  } else {
    clearTimeout(syncTimer);
    dialogOpen.value = false;
  }
}, { immediate: true });
onBeforeUnmount(() => {
  stopped = true;
  clearTimeout(syncTimer);
});
</script>

<template>
  <section class="fund-catalogue" aria-label="基金目录">
    <header class="catalogue-heading">
      <div>
        <component :is="standalone ? 'h1' : 'h2'">基金目录</component>
        <p>查找场内和场外基金，查看管理人、存续状态与目录变更。</p>
      </div>
      <div class="filter-actions">
        <RouterLink v-if="standalone" class="fund-link" to="/data-center/quality">数据质量</RouterLink>
        <RouterLink v-if="standalone && auth.isAdmin" class="fund-link" :to="{ name: 'system-settings-data', query: { tab: 'funds' } }">管理同步</RouterLink>
        <el-button :icon="Refresh" :loading="loading" @click="loadPage()">刷新目录</el-button>
      </div>
    </header>

    <div class="catalogue-card">
      <div class="catalogue-summary">
        <div><span>目录记录</span><strong>{{ result?.version?.row_count.toLocaleString('zh-CN') ?? "—" }}</strong></div>
        <div><span>最新发布时间</span><strong>{{ evidenceTime(result?.version?.published_at) || "尚未发布" }}</strong></div>
        <div><span>数据来源</span><strong>Tushare</strong></div>
      </div>
      <details v-if="result?.version" class="coverage">
        <summary>目录版本与覆盖说明</summary>
        <p>版本 {{ result.version.version_id }} · {{ modeLabels[result.version.mode] }} · 北京时间。</p>
        <p>以下是发布时实际观测到的目录范围。单次目录快照无法证明任意历史时点的完整基金池。</p>
        <ul v-if="result.version.coverage?.shards.length" class="coverage-shards">
          <li v-for="shard in result.version.coverage.shards" :key="shard.market + shard.status">
            {{ markets[shard.market] }} · {{ statusLabel(shard.status) }} <strong>{{ shard.row_count.toLocaleString('zh-CN') }}</strong>
          </li>
        </ul>
        <p v-if="result.version.changes">
          本次新增 {{ result.version.changes.added }} · 资料更新 {{ result.version.changes.updated }} · 状态变更 {{ result.version.changes.status_changed }}
        </p>
        <p v-for="(count, warning) in result.version.coverage?.lifecycle_warnings" :key="warning">
          {{ lifecycleWarnings[warning] ?? "其他状态差异" }} · {{ count }} 条
        </p>
        <p v-if="missingFields.length">
          缺失字段（记录数） {{ missingFields.map(([key, count]) => `${fieldLabel(key)} ${count}`).join("、") }}
        </p>
      </details>
    </div>

    <div class="catalogue-card" aria-label="基金查询">
      <form class="fund-filters" @submit.prevent="applyFilters">
        <label>搜索基金
          <input v-model="filters.q" type="search" maxlength="80" placeholder="代码 / 名称 / 管理人" />
        </label>
        <label>分类
          <select v-model="filters.category">
            <option value="">全部分类</option>
            <option v-for="(label, key) in categories" :key="key" :value="key">{{ label }}</option>
          </select>
        </label>
        <label>市场
          <select v-model="filters.market">
            <option value="">全部市场</option>
            <option v-for="(label, key) in markets" :key="key" :value="key">{{ label }}</option>
          </select>
        </label>
        <label>状态
          <select v-model="filters.status">
            <option value="">全部状态</option>
            <option v-for="(label, key) in statuses" :key="key" :value="key">{{ label }}</option>
          </select>
        </label>
        <div class="filter-actions">
          <el-button :icon="Search" native-type="submit" type="primary" :loading="loading">查询</el-button>
          <el-button native-type="button" @click="clearFilters">重置</el-button>
        </div>
      </form>

      <el-alert v-if="listError" :title="listError" type="error" :closable="false" show-icon />
      <div v-else-if="loading" class="empty-state" role="status">正在读取基金目录…</div>
      <div v-else-if="!result?.version" class="empty-state" role="status">基金目录尚未发布，请等待管理员同步。</div>
      <div v-else-if="!result.items.length" class="empty-state" role="status">没有符合条件的基金，请调整搜索或筛选条件。</div>
      <template v-else>
        <div class="table-wrap" tabindex="0" role="region" aria-label="基金查询结果">
          <table class="fund-table">
            <thead><tr><th scope="col">基金名称 / 代码</th><th scope="col">管理人</th><th scope="col">分类</th><th scope="col">市场</th><th scope="col">状态</th><th scope="col">成立日期</th></tr></thead>
            <tbody>
              <tr v-for="fund in result.items" :key="fund.ts_code">
                <th scope="row">
                  <button class="fund-link" type="button" @click="openDetail(fund)">{{ fund.name }}</button>
                  <span class="fund-code">{{ fund.ts_code }}</span>
                </th>
                <td>{{ fund.management || "—" }}</td>
                <td>{{ fund.categories?.map(category => categories[category]).join(" · ") || fund.fund_type || "—" }}</td>
                <td>{{ markets[fund.market] }}</td>
                <td><el-tag size="small" effect="plain" :type="fund.status === 'L' ? 'success' : fund.status === 'I' ? 'warning' : 'info'">{{ statusLabel(fund.status) }}</el-tag></td>
                <td class="fund-date">{{ date(fund.found_date) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <footer class="pagination">
          <span>共 {{ result.total.toLocaleString('zh-CN') }} 条结果</span>
          <el-pagination background layout="prev, pager, next" :pager-count="5" :page-size="pageSize"
            :total="result.total" :current-page="page" @current-change="loadPage" />
        </footer>
      </template>
    </div>

    <section v-if="canManage" class="catalogue-card sync-panel" aria-label="目录同步">
      <header class="catalogue-heading">
        <div><h3>目录同步</h3><p>全量同步适用于首次建库。增量同步比对已发布版本并记录本次变化。</p></div>
        <div class="filter-actions">
          <el-button type="primary" plain :loading="syncMode === 'incremental'"
            :disabled="!syncReady || syncLoading || Boolean(syncMode) || syncPending || Boolean(syncError) || !result?.version" @click="sync('incremental')">增量同步</el-button>
          <el-button :loading="syncMode === 'full'" :disabled="!syncReady || syncLoading || Boolean(syncMode) || syncPending || Boolean(syncError)" @click="sync('full')">全量同步</el-button>
          <el-button link type="primary" :loading="syncLoading" :disabled="Boolean(syncMode)" @click="loadSync">刷新进度</el-button>
        </div>
      </header>
      <el-alert v-if="syncError" :title="syncError" type="warning" :closable="false" show-icon />
      <p v-if="syncPending" class="sync-note" role="status">任务正在处理，完成后将自动刷新目录。</p>
      <div v-if="syncRuns.length" class="table-wrap" tabindex="0" role="region" aria-label="同步记录">
        <table class="fund-table runs">
          <thead><tr><th scope="col">同步方式</th><th scope="col">进度</th><th scope="col">提交时间</th><th scope="col">结果</th></tr></thead>
          <tbody><tr v-for="run in syncRuns" :key="run.run_id">
            <th scope="row">{{ modeLabels[run.mode] }}</th>
            <td><el-tag size="small" :type="run.status === 'failed' ? 'danger' : run.status === 'completed' ? 'success' : 'info'">{{ runLabels[run.status] }}</el-tag></td>
            <td>{{ evidenceTime(run.requested_at) || "—" }}<span v-if="run.completed_at" class="fund-code">结束 {{ evidenceTime(run.completed_at) }}</span></td>
            <td>{{ run.status === "failed" ? failureLabel(run.error) : run.version_id ? `版本 ${run.version_id}` : "—" }}</td>
          </tr></tbody>
        </table>
      </div>
      <p v-else-if="!syncError" class="sync-note">{{ syncReady ? "暂无同步记录。" : "正在读取同步进度…" }}</p>
    </section>

    <el-drawer v-model="dialogOpen" :title="selected?.name ?? '基金详情'" size="min(100vw, 620px)" append-to-body>
      <p class="fund-detail-code">{{ selected?.ts_code }}</p>
      <el-alert v-if="detailError" :title="detailError" type="error" show-icon :closable="false" />
      <el-button v-if="detailError && selected" class="detail-retry" @click="openDetail(selected)">重试</el-button>
      <div v-else-if="!detail" role="status">正在读取基金详情…</div>
      <div v-else class="fund-detail">
        <section>
          <h3>基本资料</h3>
          <dl class="detail-grid">
            <div><dt>市场</dt><dd>{{ markets[detail.fund.market] }}</dd></div>
            <div><dt>状态</dt><dd>{{ statusLabel(detail.fund.status) }}</dd></div>
            <div v-for="key in displayFields" :key="key">
              <dt>{{ fields[key] }}</dt><dd>{{ fieldValue(key, detail.fund) }}</dd>
            </div>
          </dl>
          <p v-for="warning in detail.fund.lifecycle_warnings" :key="warning" class="detail-note">
            {{ lifecycleWarnings[warning] ?? "来源记录存在状态差异" }}。
          </p>
          <p v-if="detail.fund.missing_fields?.length" class="detail-note">目录缺少 {{ detail.fund.missing_fields.map(fieldLabel).join("、") }}。</p>
        </section>

        <section v-if="detail.tracking || (detail.fund.market === 'E' && detail.fund.status === 'L'
          && detail.fund.categories?.includes('ETF'))" aria-label="ETF 跟踪关系">
          <h3>ETF 跟踪关系</h3>
          <template v-if="detail.tracking">
            <dl class="detail-grid">
              <div><dt>当前跟踪指数</dt><dd>
                <template v-if="detail.tracking.index_code">
                  {{ [detail.tracking.index_name, detail.tracking.index_code].filter(Boolean).join(" · ") }}
                </template>
                <template v-else>指数代码未核实</template>
              </dd></div>
              <div><dt>同指数 ETF（含本基金）</dt><dd>{{ detail.tracking.index_code ? detail.tracking.matched_count + " 只" : "—" }}</dd></div>
              <div><dt>基准库类别</dt><dd>{{ detail.tracking.index_code
                ? [detail.tracking.bmk_level, detail.tracking.bmk_type].filter(Boolean).join(" · ") || "未核实" : "—" }}</dd></div>
              <div><dt>核验时间（北京时间）</dt><dd>{{ evidenceTime(detail.tracking.checked_at) || "—" }}</dd></div>
            </dl>
            <p class="detail-note">当前跟踪指数与基金合同中的业绩比较基准可能不同。当前关系不能证明历史期间的跟踪关系。</p>
          </template>
          <p v-else class="detail-note">暂无已核验的跟踪关系。</p>
        </section>

        <section>
          <h3>份额类别</h3>
          <p v-if="detail.share_class_coverage === 'name_match_only'" class="detail-note">以下条目按名称关联，份额归属尚未经来源确认。</p>
          <p v-else class="detail-note">来源未提供可核验的份额归属标识。</p>
          <ul v-if="detail.share_classes?.length" class="entry-list">
            <li v-for="entry in detail.share_classes" :key="entry.ts_code">
              <button class="fund-link" type="button" @click="openDetail(entry)">{{ entry.name }} · {{ entry.ts_code }}</button>
            </li>
          </ul>
        </section>

        <section>
          <header class="catalogue-heading">
            <h3>经理任职披露</h3>
            <div v-if="managerApplicable" class="filter-actions">
              <el-button v-if="!managers || managerError" :loading="managerLoading" @click="loadManagers()">查询披露</el-button>
              <el-button v-if="canManage" :loading="managerLoading" @click="loadManagers(true)">更新披露</el-button>
            </div>
          </header>
          <p v-if="!managerApplicable" class="detail-note">经理披露查询仅支持规范的六位基金代码。</p>
          <el-alert v-if="managerError" :title="managerError" type="warning" :closable="false" show-icon />
          <template v-if="managers">
            <p v-if="managers.coverage === 'not_loaded'" class="detail-note">暂无已保存的披露。管理员可按基金更新。</p>
            <p v-else-if="managers.coverage === 'not_applicable'" class="detail-note">该代码仅用于历史目录查阅。</p>
            <p v-else-if="managers.coverage === 'missing'" class="detail-note">查询未返回经理任职记录。</p>
            <p v-else class="detail-note">以下为已观测的披露，任职和公告日期可能有缺口。</p>
            <p v-if="managers.retrieved_at" class="detail-note">最近核对 {{ evidenceTime(managers.retrieved_at) }}（北京时间）</p>
            <ul v-if="managers.items.length" class="entry-list">
              <li v-for="(manager, index) in managers.items" :key="(manager.name ?? manager.ts_code) + index">
                <strong>{{ manager.name || "姓名未披露" }}</strong><span>任职 {{ date(manager.begin_date) }} 至 {{ date(manager.end_date) }} · 公告 {{ date(manager.ann_date) }}</span>
                <span v-if="manager.date_conflict">所列任职日期有冲突。</span>
                <span v-if="manager.missing_fields?.length">披露缺少 {{ manager.missing_fields.map(key => managerFields[key] ?? key).join("、") }}。</span>
              </li>
            </ul>
          </template>
        </section>

        <section>
          <h3>目录变更</h3>
          <p class="detail-note">当前版本 {{ detail.version.version_id }}。下列记录按目录发布时间展示。</p>
          <ul v-if="detail.history.length" class="entry-list">
            <li v-for="entry in detail.history" :key="entry.version_id">
              <strong>{{ changes[entry.change] ?? "目录变更" }} · {{ evidenceTime(entry.published_at) }}</strong>
              <span>版本 {{ entry.version_id }}</span>
              <template v-if="entry.previous && entry.current">
                <span v-for="key in changedFields(entry.previous, entry.current)" :key="key">
                  {{ fieldLabel(key) }} {{ fieldValue(key, entry.previous) }} → {{ fieldValue(key, entry.current) }}
                </span>
              </template>
              <span v-else-if="entry.current">状态 {{ statusLabel(entry.current.status) }}</span>
            </li>
          </ul>
          <p v-else class="detail-note">暂无已记录的变更。</p>
        </section>
      </div>
    </el-drawer>
  </section>
</template>

<style scoped>
.fund-catalogue { display: grid; gap: 1rem; min-width: 0; }
.catalogue-heading { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: .75rem 1rem; }
.catalogue-heading h1, .catalogue-heading h2, h3 { margin: 0; }
.catalogue-heading h1 { font-size: clamp(24px, 3vw, 34px); }
.catalogue-heading h2 { font-size: 22px; }
h3 { font-size: 15px; }
.catalogue-heading p, .detail-note, .sync-note { margin: .35rem 0 0; color: var(--byq-text-muted); font-size: .875rem; }
.catalogue-card { min-width: 0; background: var(--byq-surface); border: 1px solid var(--el-border-color); border-radius: 12px; overflow: hidden; }
.catalogue-summary { background: var(--byq-surface-subtle); display: grid; grid-template-columns: 1fr 1.5fr 1fr; }
.catalogue-summary > div { padding: .9rem 1rem; display: grid; gap: .25rem; }
.catalogue-summary > div + div { border-inline-start: 1px solid var(--el-border-color); }
.catalogue-summary span, .fund-code, .pagination, .coverage { color: var(--byq-text-muted); font-size: .8rem; }
.catalogue-summary strong { font-size: clamp(.88rem, 2vw, 1.12rem); }
.coverage { border-top: 1px solid var(--el-border-color); padding: .65rem 1rem; overflow-wrap: anywhere; }
.coverage summary { cursor: pointer; color: var(--el-color-primary); font-weight: 600; }
.coverage-shards { list-style: none; display: flex; flex-wrap: wrap; gap: .5rem; padding: 0; }
.coverage-shards li { border: 1px solid var(--el-border-color); border-radius: 6px; padding: .25rem .5rem; }
.fund-filters { display: grid; grid-template-columns: minmax(165px, 2fr) repeat(3, minmax(92px, 1fr)) auto; gap: .75rem; padding: 1rem; align-items: end; }
.fund-filters label { display: grid; gap: .35rem; color: var(--byq-text-muted); font-size: .8rem; font-weight: 600; }
.fund-filters :is(input, select) { width: 100%; min-width: 0; min-height: 32px; box-sizing: border-box; padding: .28rem .5rem; border: 1px solid var(--el-border-color); border-radius: 5px; background: var(--byq-surface); color: var(--el-text-color-primary); font: inherit; font-weight: normal; }
.fund-filters :is(input, select):focus-visible, .fund-link:focus-visible { outline: 2px solid var(--el-color-primary); outline-offset: 2px; }
.filter-actions { display: flex; align-items: center; flex-wrap: wrap; gap: .5rem; }
.filter-actions .el-button + .el-button { margin: 0; }
.table-wrap { overflow-x: auto; }
.table-wrap:focus-visible { outline: 2px solid var(--el-color-primary); outline-offset: -2px; }
.fund-table { width: 100%; border-collapse: collapse; font-size: .875rem; }
.fund-table th, .fund-table td { padding: .65rem .75rem; text-align: left; border-top: 1px solid var(--el-border-color); }
.fund-table :is(th, td):first-child { padding-inline-start: 1rem; }
.fund-table thead th { background: var(--byq-surface-subtle); color: var(--byq-text-muted); white-space: nowrap; font-size: .8rem; }
.fund-table tbody th { min-width: 150px; }
.fund-table tbody tr:hover { background: var(--byq-surface-subtle); }
.fund-link { padding: 0; background: transparent; border: 0; color: var(--el-color-primary); font: inherit; font-weight: 600; cursor: pointer; text-align: start; }
.fund-link:hover { text-decoration: underline; }
.fund-code { display: block; font-weight: 400; margin-top: .2rem; }
.fund-date { white-space: nowrap; font-variant-numeric: tabular-nums; }
.empty-state, .pagination, .sync-panel > .catalogue-heading, .sync-note { padding: .8rem 1rem; }
.empty-state { border-top: 1px solid var(--el-border-color); color: var(--byq-text-muted); text-align: center; padding-block: 2rem; }
.pagination { border-top: 1px solid var(--el-border-color); display: flex; flex-wrap: wrap; gap: .5rem; align-items: center; justify-content: space-between; }
.sync-note { margin: 0; }
.runs tbody th { min-width: max-content; }
.fund-detail { display: grid; gap: 1.15rem; }
.fund-detail section + section { border-top: 1px solid var(--el-border-color); padding-top: 1rem; }
.fund-detail-code { color: var(--byq-text-muted); margin: 0 0 .9rem; }
.detail-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .75rem; margin: .6rem 0; }
.detail-grid dt { color: var(--byq-text-muted); font-size: .8rem; }
.detail-grid dd { margin: .2rem 0 0; }
.fund-detail :deep(.el-alert), .detail-retry { margin-top: .5rem; }
.entry-list { list-style: none; padding: 0; margin: .5rem 0 0; }
.entry-list li { padding: .45rem 0; overflow-wrap: anywhere; }
.entry-list li + li { border-top: 1px solid var(--el-border-color); }
.entry-list span { display: block; color: var(--byq-text-muted); font-size: .8rem; }
@media (max-width: 1080px) {
  .fund-filters { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .fund-filters label:first-child { grid-column: span 2; }
}
@media (max-width: 600px) {
  .fund-filters { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .catalogue-summary { grid-template-columns: 1fr 1.35fr 1fr; }
  .catalogue-summary > div { padding: .55rem; }
  .fund-table th, .fund-table td { padding-inline: .55rem; }
}
</style>
