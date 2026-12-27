<script setup lang="ts">
import { onMounted, ref } from "vue";
import { DataCenterRequestError, lifecycleQuality, type QualityDataset, type QualityPage } from "@/api/dataCenter";

const groups: Record<QualityDataset, string> = {
  stocks: "股票", indices: "指数", listed: "场内基金", otc: "场外基金", industries: "申万行业",
};
const notes: Record<QualityDataset, string> = {
  stocks: "最新股票清单含隔离记录。隔离代码不参与选股。",
  indices: "按已核验的各指数最新权重快照逐条检查成员上市资格。快照只证明对应日期。",
  listed: "核对场内基金成立、上市、到期及摘牌日期。当前目录不能证明历史基金池。",
  otc: "场外基金核对成立和到期日期，不要求交易所上市日期。当前目录不能证明历史基金池。",
  industries: "按最新广度快照窗口内的行业归属记录计数，同一股票可能有多条。纳入早于上市不等于基期不可用。历史退出记录的完整性未核实。",
};
const labels: Record<string, string> = {
  historical_provider_code: "历史代码待核实", missing_found: "缺成立日", invalid_term: "到期不晚于成立", listed_before_found: "上市早于成立",
  future_found: "存续但尚未成立", missing_end: "缺终止日期", past_due: "存续但已过到期日",
  missing_listing: "缺上市日", invalid_listing: "退市不晚于上市", future_listing: "尚未上市",
  past_delisting: "存续但已摘牌", quarantined: "身份隔离", lifecycle_unverified: "存续期未核实",
  outside_snapshot: "权重日不在上市期内", interval_gap: "归属间断", overlap: "归属重叠",
  entered_before_listing: "纳入早于上市", active_after_delisting: "退市后仍有归属",
  empty_effective_interval: "没有有效交集", list_date: "上市", delist_date: "退市或摘牌",
  found_date: "成立", due_date: "到期", in_date: "纳入", out_date: "剔除", snapshot_date: "权重日",
  L: "存续", P: "暂停", D: "终止", I: "发行中",
};
const dataset = ref<QualityDataset>("stocks");
const page = ref<QualityPage>();
const q = ref(""), severity = ref(""), error = ref(""), loading = ref(false);
let term = "", level = "", serial = 0;
const date = (s: string) => s.replace(/^(\d{4})(\d\d)(\d\d)$/, "$1-$2-$3");
async function load(number = 1) {
  const id = ++serial;
  if (number === 1) { term = q.value.trim(); level = severity.value; }
  const version = number > 1 ? page.value?.version ?? undefined : undefined;
  loading.value = true;
  error.value = "";
  try {
    const result = await lifecycleQuality(dataset.value, term, level, (number - 1) * 25, version);
    if (id === serial) page.value = result;
  } catch (e) {
    if (id !== serial) return;
    page.value = undefined;
    error.value = e instanceof DataCenterRequestError && e.status === 409
      ? "来源已更新，请重新查询。" : "暂时无法核验数据质量，请稍后重试。";
  } finally { if (id === serial) loading.value = false; }
}
function choose(key: QualityDataset) {
  dataset.value = key;
  page.value = undefined;
  q.value = severity.value = "";
  void load();
}
onMounted(() => load());
</script>

<template>
  <section class="quality" aria-label="证券生命周期质量" :aria-busy="loading">
    <header><h2>生命周期核验</h2><el-button :loading="loading" @click="load()">刷新</el-button></header>
    <div class="sources">
      <button v-for="(name, key) in groups" :key="key" :aria-pressed="dataset === key" @click="choose(key)">{{ name }}</button>
    </div>
    <p>{{ notes[dataset] }}</p>
    <form @submit.prevent="load()">
      <input v-model="q" type="search" placeholder="代码、名称或行业" aria-label="代码、名称或行业" maxlength="64" />
      <select v-model="severity" aria-label="异常级别"><option value="">全部异常</option><option value="conflict">冲突</option><option value="review">待核实</option></select>
      <el-button native-type="submit" type="primary" :loading="loading">查询</el-button>
    </form>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-else-if="loading" role="status">正在核对本地版本…</p>
    <p v-else-if="!page?.version" role="status">尚无可核验的本地快照。未检查不代表没有异常。</p>
    <template v-else>
      <div class="counts">
        <div>核验记录<strong>{{ page.total.toLocaleString() }}</strong></div>
        <div>日期冲突<strong>{{ page.conflicts.toLocaleString() }}</strong></div>
        <div>待核实<strong>{{ page.reviews.toLocaleString() }}</strong></div>
      </div>
      <p>来源 Tushare · {{ page.source }} · {{ page.dates.map(date).join(dataset === 'industries' ? " 至 " : "、") }}</p>
      <details><summary>来源版本与统计说明</summary>
        <p>版本 {{ page.source_version }}</p>
        <p>统计覆盖当前来源，筛选只改变明细。每条记录按最高级别计一次。冲突表示日期或资格矛盾，待核实表示证据缺失或可疑，均保留原始日期。结果不保证历史覆盖完整。</p>
      </details>
      <h3>异常明细 · {{ page.matches.toLocaleString() }} 条</h3>
      <div v-if="page.matches" class="table-wrap">
        <table><thead><tr><th>证券</th><th>分类或状态</th><th>级别</th><th>核验项</th><th>原始日期</th></tr></thead>
          <tbody><tr v-for="(row, i) in page.items" :key="i">
            <td>{{ row.name || "名称未留存" }}<small>{{ row.code }}</small></td>
            <td>{{ labels[row.group] || row.group }}</td>
            <td><el-tag :type="row.severity === 'conflict' ? 'danger' : 'warning'">{{ row.severity === 'conflict' ? "冲突" : "待核实" }}</el-tag></td>
            <td>{{ row.reasons.map(k => labels[k] || k).join("、") }}</td>
            <td><span v-for="(value,key) in row.dates" :key="key">{{ labels[key] }} {{ date(value) }}</span></td>
          </tr></tbody>
        </table>
      </div>
      <p v-else>当前筛选下未发现异常记录。</p>
      <el-pagination v-if="page.matches > 25" layout="prev, pager, next" :current-page="page.offset / 25 + 1"
        :page-size="25" :total="page.matches" :pager-count="5" @current-change="load" />
    </template>
  </section>
</template>

<style scoped>
.quality { padding: 1.2rem; background: var(--el-bg-color); border-radius: 12px; min-width: 0; overflow-wrap: anywhere; }
header, form, .sources, .counts { display: flex; align-items: center; gap: .65rem; flex-wrap: wrap; }
header { justify-content: space-between; margin-bottom: 1rem; }
h2 { margin: 0; font-size: 1.15rem; }
h3 { font-size: 1rem; }
p, small, summary { color: var(--byq-text-muted); font-size: .85rem; line-height: 1.6; }
input, select, button { font: inherit; font-size: .88rem; }
input, select, .sources button { padding: .5rem .7rem; border: 1px solid var(--el-border-color); border-radius: 7px; background: var(--el-bg-color); color: inherit; max-width: 100%; }
button, summary { cursor: pointer; }
button[aria-pressed=true] { border-color: var(--el-color-primary); color: var(--el-color-primary); background: var(--el-color-primary-light-9); }
.counts { margin-top: 1rem; }
.counts div { flex: 1; background: var(--byq-surface-subtle); padding: .9rem; min-width: 6rem; border-radius: 8px; font-size: .85rem; }
strong { display: block; font-size: 1.4rem; margin-top: .3rem; }
.table-wrap { overflow: auto; margin-bottom: 1rem; }
table { width: 100%; border-collapse: collapse; font-size: .87rem; }
th, td { border-top: 1px solid var(--el-border-color); padding: .65rem; text-align: left; min-width: 6rem; }
th { background: var(--byq-surface-subtle); color: var(--byq-text-muted); }
td span, small { display: block; white-space: nowrap; }
</style>
