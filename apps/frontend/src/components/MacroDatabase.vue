<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useAuthStore } from "@/stores/auth";
import {
  getMacroHistory, getMacroOverview, updateMacroDatabase, updateMacroSchedule,
  type MacroHistory, type MacroInterval, type MacroOverview,
} from "@/api/dataCenter";

const auth = useAuthStore();
const overview = ref<MacroOverview>();
const selected = ref("nbs_gdp");
const detail = ref<MacroHistory>();
const entry = computed(() => overview.value?.datasets.find(row => row.endpoint === selected.value));
const since = ref(""), until = ref(""), cutoff = ref("");
const metric = ref(""), version = ref(""), baseline = ref(false);
const loading = ref(false), saving = ref(false), error = ref("");
const offset = ref(0);
const busy = computed(() => saving.value || overview.value?.task?.status === "running");
const schedule = computed(() => overview.value?.schedule);
const scheduled = ref(false), hours = ref<MacroInterval>(24);
const changing = ref(false), planMessage = ref(""), planError = ref("");
const dirty = computed(() => schedule.value &&
  (schedule.value.enabled !== scheduled.value || schedule.value.interval_hours !== hours.value));
const search = ref("");
const catalog = computed(() => {
  const query = search.value.trim().toLowerCase();
  return overview.value?.datasets.filter(row => !query ||
    [row.name,row.symbol,row.endpoint,...Object.values(row.fields)].some(str => str.toLowerCase().includes(query)));
});
const status: Record<string,string> = {
  running:"同步中", succeeded:"同步完成", partial:"部分可用", failed:"同步失败", interrupted:"任务中断",
  ready:"可用", empty:"无观测", unavailable:"暂不可用", denied:"接口未授权", rate_limited:"接口限频",
  invalid_response:"返回异常", not_prepared:"未同步", not_published:"尚无发布", version_changed:"版本已变化，请重新查询",
  complete:"期间齐全", observed_only:"仅已观测", missing:"未同步", quarterly:"季", monthly:"月", daily:"日", event:"发布日",
  archive:"历史存档", auxiliary:"辅助事件", structured:"结构化指标",
};
const label = (value: string) => status[value] ?? value;
const columns = computed(() => {
  const fields = detail.value?.fields ?? entry.value?.fields ?? {};
  return Object.entries({
    ...(selected.value !== "nbs_gdp" && detail.value?.rows?.some(row => row.published_at != null) ? {published_at:"发布时点"} : {}),
    ...(detail.value?.rows?.some(row => row.ann_date != null) ? {ann_date:"公告日期"} : {}),
    ...(metric.value ? { [metric.value]: fields[metric.value] ?? entry.value?.fields[metric.value] } : fields),
  });
});
const tier = computed(() => detail.value?.quality_tier ?? entry.value?.quality_tier);
const metricCount = computed(() => detail.value?.integrity?.valid_counts?.[metric.value]);
const acceptsCutoff = computed(() => entry.value?.supports_release_cutoff ??
  ["nbs_gdp","pbc_credit","nbs_activity"].includes(selected.value));
const baselineFields = computed(() => entry.value?.baseline_metrics ?? []);
const acceptsBaseline = computed(() => baselineFields.value.length > 0 &&
  (!metric.value || baselineFields.value.includes(metric.value)));
const release = computed(() => selected.value === "nbs_gdp" ? detail.value?.rows?.[0] : undefined);
const officialURL = computed(() => {
  const url = release.value?.source_url;
  return typeof url === "string" && url.startsWith("https://www.stats.gov.cn/") ? url : "";
});
const timeText = (value: unknown) => typeof value !== "string" ? "暂无"
  : value.length === 10 ? value : new Date(value).toLocaleString("zh-CN", { timeZone:"Asia/Shanghai", hour12:false });
const period = (row: Record<string,unknown>) =>
  row.quarter ?? row.month ?? row.trade_date ?? row.date ?? row.period ?? row.period_end;

let timer: ReturnType<typeof setTimeout> | undefined;
let generation = 0, overviewGeneration = 0, planGeneration = 0, disposed = false;
watch([since,until,cutoff,metric,version,baseline], () => {
  generation++;
  detail.value = undefined;
  loading.value = false;
}, { flush:"sync" });

watch(acceptsBaseline, supported => { if (!supported) baseline.value = false; }, { flush:"sync" });
async function history(page = 0, paging = false) {
  if (baseline.value && !(since.value && until.value)) {
    error.value = "使用同比基期时请同时选择起始和截止日期。";
    return;
  }
  const id = ++generation;
  const params = new URLSearchParams({ endpoint: selected.value, offset: String(page) });
  const pinned = paging ? detail.value?.data_version : version.value;
  if (pinned) params.set("data_version",pinned);
  if (metric.value) params.set("metric",metric.value);
  if (baseline.value && acceptsBaseline.value) params.set("include_baseline","true");
  for (const [key,val] of [["start",since.value],["end",until.value],["as_of_date",cutoff.value]] as const) {
    if (val && (key !== "as_of_date" || acceptsCutoff.value)) params.set(key,val.replaceAll("-",""));
  }
  loading.value = true;
  error.value = "";
  if (!paging) detail.value = undefined;
  try {
    const response = await getMacroHistory(params);
    if (generation === id) { detail.value = response; offset.value = page; }
  } catch {
    if (generation === id) { detail.value = undefined; error.value = "无法读取记录，请检查指标、日期和发布版本。"; }
  } finally { if (generation === id) loading.value = false; }
}
function choose(key: string) {
  selected.value = key;
  cutoff.value = metric.value = version.value = "";
  baseline.value = false;
  void history();
}
async function refresh() {
  clearTimeout(timer);
  const id = ++overviewGeneration, savedRevision = planGeneration;
  try {
    const state = await getMacroOverview();
    if (disposed || id !== overviewGeneration) return;
    if (!dirty.value && !changing.value && savedRevision === planGeneration && state.schedule) {
      scheduled.value = state.schedule.enabled;
      hours.value = state.schedule.interval_hours;
    }
    // Polling may have started before a schedule write. Keep the confirmed settings.
    if ((changing.value || savedRevision !== planGeneration) && overview.value?.schedule) state.schedule = overview.value.schedule;
    overview.value = state;
    if (state.task?.status === "running") timer = setTimeout(refresh, 2500);
    else if (entry.value) await history();
    else if (state.datasets.length) choose(state.datasets[0].endpoint);
  } catch { if (!disposed && id === overviewGeneration) error.value = "无法获取宏观数据库状态，请稍后刷新。"; }
}
async function sync(mode: "incremental" | "full") {
  if (busy.value) return;
  saving.value = true;
  try { await updateMacroDatabase(mode); await refresh(); }
  catch { error.value = "未能提交同步，请检查权限、凭据和运行中的任务。"; }
  finally { saving.value = false; }
}
async function saveSchedule() {
  if (!auth.isAdmin || !dirty.value || changing.value || !overview.value) return;
  changing.value = true;
  planMessage.value = planError.value = "";
  try {
    const saved = await updateMacroSchedule(scheduled.value, hours.value);
    if (disposed) return;
    planGeneration++;
    overview.value.schedule = saved;
    scheduled.value = saved.enabled;
    hours.value = saved.interval_hours;
    planMessage.value = "计划已保存";
  } catch { planError.value = "未能确认计划变更，请刷新核对。"; }
  finally { changing.value = false; }
}
watch([hours,scheduled], () => { planMessage.value = planError.value = ""; }, { flush:"sync" });
onMounted(refresh);
onBeforeUnmount(() => { disposed = true; clearTimeout(timer); generation++; });
</script>

<template>
  <section class="macro" aria-label="宏观经济数据库">
    <header>
      <div><h2>宏观经济数据库</h2><p>统计期间与发布日期分别记录。缺失值不按零处理。</p></div>
      <div class="actions">
        <span v-if="overview?.task" role="status">{{ label(overview.task.status) }}</span>
        <el-button :disabled="changing" @click="refresh">刷新</el-button>
        <template v-if="auth.isAdmin">
          <el-button :disabled="busy" @click="sync('full')">全量核对</el-button>
          <el-button type="primary" :loading="busy" @click="sync('incremental')">增量同步</el-button>
        </template>
      </div>
    </header>
    <form v-if="auth.isAdmin && schedule" class="schedule" @submit.prevent="saveSchedule">
      <label class="check"><input v-model="scheduled" type="checkbox" name="scheduled" :disabled="changing" />定时增量同步</label>
      <select v-model.number="hours" aria-label="同步间隔" name="interval_hours" :disabled="changing || !scheduled">
        <option v-for="interval in [6,12,24]" :key="interval" :value="interval">每 {{ interval }} 小时</option>
      </select>
      <el-button size="small" :disabled="!dirty || changing" native-type="submit">保存计划</el-button>
      <small v-if="planMessage" role="status">{{ planMessage }}</small>
      <small v-if="planError" role="alert">{{ planError }}</small>
      <small>
        {{ schedule.enabled ? "下次执行（北京时间） " + timeText(schedule.next_run_at) : "当前未启用" }}
        <template v-if="schedule.last_status"> · 上次{{ label(schedule.last_status) }}</template>
      </small>
    </form>
    <p v-if="error" role="alert">{{ error }}</p>
    <div class="layout">
      <div class="directory">
        <input v-model="search" type="search" placeholder="搜索数据集或指标" aria-label="搜索数据集或指标" />
        <aside aria-label="指标目录">
          <button v-for="row in catalog" :key="row.endpoint" type="button"
            :aria-pressed="row.endpoint === selected" @click="choose(row.endpoint)">
            <strong>{{ row.name }}</strong>
            <small>{{ label(row.frequency) }} · {{ row.count }} 条 · {{ label(row.status) }}</small>
            <small v-if="row.count">{{ row.first }} — {{ row.last }}</small>
          </button>
          <p v-if="!catalog?.length && overview">没有匹配的数据集</p>
        </aside>
      </div>
      <article v-if="entry" v-loading="loading">
        <h3>{{ entry.name }} <small v-if="tier">{{ label(tier) }}</small></h3>
        <p>{{ detail?.source ?? entry.source }} · 最近核对（北京时间） {{ timeText(entry.checked_at) }}</p>
        <p v-if="tier === 'auxiliary'" class="notice">日程和事件仅供辅助研究，可能存在空值、重复和口径冲突，不能替代正式指标。</p>
        <p v-if="tier === 'archive'" class="notice">历史存档仅覆盖已核验的发布版本，不随 Tushare 自动更新。</p>
        <form @submit.prevent="history()">
          <label>起始日期<input v-model="since" type="date" :required="baseline" /></label>
          <label>截止日期<input v-model="until" type="date" :required="baseline" /></label>
          <label v-if="acceptsCutoff">发布截至<input v-model="cutoff" type="date" /></label>
          <label class="field">分析指标
            <select v-model="metric" name="metric">
              <option value="">全部指标（{{ Object.keys(entry.fields).length }}）</option>
              <option v-for="(name, key) in entry.fields" :key="key" :value="key">{{ name }}</option>
            </select>
          </label>
          <label v-if="entry.versions?.length">数据快照
            <select v-model="version" name="version">
              <option value="">最新版本</option>
              <option v-for="item in entry.versions" :key="item.data_version" :value="item.data_version">
                {{ timeText(item.stored_at) }} · {{ item.data_version.slice(0,8) }}
              </option>
            </select>
          </label>
          <label v-if="acceptsBaseline" class="check">
            <input v-model="baseline" name="include_baseline" type="checkbox" />允许读取区间前的同比基期，仅用于计算
          </label>
          <el-button native-type="submit" type="primary" plain>查询</el-button>
        </form>
        <p v-if="selected === 'cn_gdp'">供应商同比字段不能单独证明单季增速。请在国家统计局发布表核对单季和累计值。</p>
        <p v-if="selected === 'cn_m'">跨口径调整期间比较 M1 时，请先核对统计范围和可比口径。</p>
        <template v-if="detail?.state === 'ready'">
          <div class="quality">
            <span>{{ detail.total_rows }} 条记录</span>
            <span v-if="metric && metricCount != null">指标有效 {{ metricCount }} 条</span>
            <span>{{ label(detail.integrity?.status ?? "observed_only") }}</span>
            <span>缺失期间 {{ detail.integrity?.missing_count ?? "未核实" }}</span>
            <span :title="detail.data_version || ''">快照 {{ detail.data_version?.slice(0,12) }}</span>
            <span v-if="detail.contract_version || entry.contract_version">接口支持 {{ detail.contract_version ?? entry.contract_version }}</span>
            <span v-if="detail.formula_version || entry.formula_version">公式 {{ detail.formula_version ?? entry.formula_version }}</span>
          </div>
          <p v-if="detail.include_baseline">同比计算使用同一快照中的上年同期，不展示查询区间外的记录。</p>
          <p v-if="detail.integrity?.missing_sample?.length" class="notice">缺失期末示例 {{ detail.integrity.missing_sample.join("、") }}</p>
          <p>{{ detail.point_in_time_verified ? "有官方发布依据" : "未核实历史时点可见性" }}
            {{ release?.published_at ? timeText(release.published_at) : "" }}</p>
          <p v-if="release">核算表版本 <code :title="String(release.version)">{{ String(release.version).slice(0,12) }}</code>
            <a style="margin-left:12px" v-if="officialURL" :href="officialURL" target="_blank" rel="noopener noreferrer">查阅国家统计局原表</a>
          </p>
          <p v-if="release">单季与季调环比按同一版核算表展示。累计和现价金额仅列该表明确发布的当期值，其他季度请切换发布截至日期。</p>
          <p v-if="selected === 'nbs_activity'">1–2 月合并发布，不能用合报值代替单月。横向滚动可查看消费、投资和外贸。</p>
          <p v-if="entry.status !== 'ready'">最近一次更新未取得新数据，正在展示历史版本。</p>
          <div class="history">
            <table><thead><tr><th>{{ tier === "auxiliary" ? "事件日期" : "统计期" }}</th>
              <th v-for="[field,title] in columns" :key="field">{{ title }}</th>
              <th v-if="tier === 'auxiliary' && !metric">事件明细</th>
            </tr></thead>
              <tbody><tr v-for="(row,i) in detail.rows" :key="i">
                <th>{{ period(row) }}</th><td v-for="[field] in columns" :key="field">{{ row[field] ?? "—" }}</td>
                <td v-if="tier === 'auxiliary' && !metric" class="events">
                  <details v-if="row.events?.length">
                    <summary>查看事件</summary>
                    <div v-for="(event,j) in row.events" :key="j">
                      {{ event.period ?? "统计期待核" }} · {{ event.title }}
                      {{ event.value == null ? "—" : event.value + event.unit }}
                      <strong v-if="event.conflict">口径冲突</strong>
                    </div>
                  </details>
                  <span v-else>—</span>
                </td>
              </tr></tbody>
            </table>
          </div>
          <footer>
            <el-button :disabled="!offset" @click="history(Math.max(0,offset-40),true)">上一页</el-button>
            {{ offset+1 }} – {{ offset+detail.rows.length }}
            <el-button :disabled="detail.next_offset == null" @click="history(detail.next_offset ?? 0,true)">下一页</el-button>
          </footer>
        </template>
        <p v-else-if="detail">{{ label(detail.state) }}。请核对数据覆盖范围或联系管理员同步。</p>
      </article>
    </div>
  </section>
</template>

<style scoped>
.macro{min-width:0;color:var(--el-text-color-primary);font-size:14px}
header,.actions,form,.quality,footer{display:flex;align-items:center;flex-wrap:wrap;gap:10px}
header{justify-content:space-between;margin-bottom:18px}
h2,h3{margin:0}p,small{color:var(--el-text-color-secondary);line-height:1.65;margin:6px 0}
[role=alert]{color:var(--el-color-danger)}
.layout{display:grid;grid-template-columns:minmax(190px,240px) minmax(0,1fr);gap:18px}
.directory input{box-sizing:border-box;width:100%;margin-bottom:10px;padding:10px}
aside{display:grid;gap:6px;max-height:68vh;overflow:auto;align-content:start}
aside button,article,input,select{border:1px solid var(--el-border-color);border-radius:10px;background:var(--el-bg-color);color:inherit}
aside button{cursor:pointer;text-align:left;padding:12px 14px}
aside button[aria-pressed=true],aside button:hover{border-color:var(--el-color-primary);background:var(--el-color-primary-light-9)}
aside small{display:block;margin:1px 0}
article{padding:18px;min-width:0}
form{margin:16px 0;align-items:end}label{display:grid;gap:6px;font-size:12px;max-width:100%}
input,select{padding:6px;color-scheme:light dark;font:inherit;min-width:0;max-width:100%}
.field{flex:1 1 210px;min-width:0}
.schedule{align-items:center;padding:8px 12px;background:var(--el-fill-color-light);border-radius:8px}
.schedule small{margin:0}
.check{display:flex;align-items:center;gap:4px;min-height:32px;font-size:13px;cursor:pointer}
.check input{accent-color:var(--el-color-primary)}
.quality{gap:8px 18px;font-variant-numeric:tabular-nums;background:var(--el-fill-color-light);padding:12px;border-radius:8px}
.notice,.events strong{color:var(--el-color-warning-dark-2)}
.events{text-align:left;line-height:1.7}.events summary{cursor:pointer;color:var(--el-color-primary)}
.history{overflow:auto;max-height:48vh}table{border-spacing:0;width:100%;white-space:nowrap;text-align:right;font-variant-numeric:tabular-nums}
td,th{padding:10px 14px;border-bottom:1px solid var(--el-border-color-lighter)}
th{background:var(--el-bg-color);font-weight:500;position:sticky;left:0}
thead th{top:0;z-index:1;background:var(--el-fill-color-light)}
thead th:first-child{z-index:2}footer{margin-top:14px;justify-content:flex-end}
@media(max-width:760px){.layout{grid-template-columns:minmax(0,1fr)}aside{max-height:190px}article{padding:12px}}
</style>
