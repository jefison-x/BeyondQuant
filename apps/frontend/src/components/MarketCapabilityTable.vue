<script setup lang="ts">
import MarketAssetSummary from "./MarketAssetSummary.vue";
import { evidenceLabel, evidenceTime } from "@/marketAccess";
import type { MarketDataCapabilities } from "@/api/types";
import { formatResearchPreparationDate as date, seriesLabel } from "@/researchPreparation";

defineProps<{ capabilities: MarketDataCapabilities }>();
type Dataset = MarketDataCapabilities["datasets"][number];
const dateFields = {
  trade_date: "交易日", announcement_date: "公告日", nav_date: "净值日", report_period: "报告期", request_range: "查询区间",
};
const modes = { breadth: "历史成分与广度", trade_date: "按交易日查", series: "按日期区间查", as_of: "按历史时点查" };
const uses = { bars: "行情输入", declared_fields: "策略声明的字段", benchmark: "回测基准", not_eligible: "仅研究" };
const series: Record<string, string> = {
  gdp_annual: "年度 GDP", gdp_quarter: "季度 GDP", cpi: "CPI", ppi: "PPI", manufacturing_pmi: "制造业 PMI",
};

function span(start: string, end: string) {
  return start === end ? date(start) : date(start) + " 至 " + date(end);
}
function credentials(row: Dataset) {
  switch (row.availability?.credential?.status) {
    case "configured": return "凭据已配置";
    case "missing": return "凭据未配置";
    case "unavailable": return "凭据不可用";
    case "not_required": return "无需凭据";
    default: return "凭据状态未知";
  }
}
function preparation(row: Dataset) {
  if (row.source_kind === "embedded_official") return "按发布日导入，仅限已列期次";
  if (row.availability?.credential?.status === "missing") return "新增取数需先配置凭据";
  if (row.availability?.credential?.status !== "configured") return "暂不能确认能否补数";
  return row.availability?.generic_preparation?.status === "bounded_scope_registered"
    ? "已登记补数范围，仍需核验权限与日期" : "按具体请求检查补数条件";
}
</script>

<template>
  <section class="capabilities" aria-label="数据能力目录">
    <MarketAssetSummary v-if="capabilities.asset_status" :assets="capabilities.asset_status" />
    <p v-if="!capabilities.asset_status && capabilities.answer_guidance" class="summary" role="status">{{ capabilities.answer_guidance }}</p>
    <p class="note">已存日期仅表示首末记录。具体标的、日期及用途请在覆盖审计中核对。凭据配置不能证明接口权限。</p>
    <section v-if="capabilities.datasets.some(row => row.id === 'market_series')" class="index-scopes">
      <strong>历史序列查询</strong>
      <p>可以向小巴查询个股历史行情、复权、估值、财务指标和三大报表，或按单个报告期筛选股票。也可以查询基金净值、ETF 行情、份额、持仓、分红、复权因子及指数日线和估值，也可以查询 GDP、CPI、PPI 和制造业 PMI。多年历史可一次提出，后台自动分段取数并核对缺口。</p>
      <template v-if="capabilities.datasets.some(row => row.id === 'market_series' && row.fields?.includes('fund_screen'))">
        <p>可直接询问小巴清单、数量或下一页，无需指定日期。场内、场外或指定分类可全量筛选，后台自动分批核验。指定序号时单批最多 40 只。申万一级行业长区间可自动分段对照。场内外基金筛选支持 2 至 12 个汉字的主题。直接输入主题可查场外基金；加上“场内”前缀可查场内基金，分类可输入 ETF、LOF、QDII、股票型、混合型、债券型或货币型，可单独使用或加在主题后。也可输入单只基金的六位代码及 .OF、.SH 或 .SZ 后缀。请结合实际候选范围、报告期和缺失项判断结果。</p>
        <p>场外基金可查净值、持仓和分红。持仓区间须包含季末日。行情、份额和复权因子限上市基金。</p>
      </template>
      <p v-if="capabilities.datasets.some(row => row.id === 'market_series' && row.fields?.includes('fund_benchmark'))">可按基金代码核对业绩比较基准及 ETF 当前跟踪指数。当前对应关系不能证明历史期间的跟踪关系。</p>
      <p v-if="capabilities.datasets.some(row => row.id === 'market_series' && row.fields?.includes('fund_peer'))">可指定一只基金，比较同指数 ETF 或场外同类基金，查看收益排名、跟踪误差和经理任期。排名仅覆盖实际核验的样本。</p>
      <p v-if="capabilities.datasets.some(row => row.id === 'market_series' && row.fields?.includes('fund_filing'))">可按上报日期查询基金申报进度，或用公司、基金名称或类型中的 2 至 12 个汉字筛选。申报不等于发行或上市。</p>
      <p>通用历史序列最晚查到北京时间昨天，实际可用日期取决于数据发布情况。报告期不代表发布日期，复权因子变动也不能单独证明拆分。</p>
    </section>
    <section v-if="capabilities.index_uses?.length" class="index-scopes" aria-label="指数用途与范围">
      <strong>指数用途与范围</strong>
      <p>同一指数在不同用途下的支持范围可能不同，具体权限与本地覆盖需单独核对。</p>
      <dl>
        <template v-for="item in capabilities.index_uses" :key="item.purpose">
          <dt>{{ item.purpose }}</dt>
          <dd>{{ item.symbols.join("、") || "暂无登记标的" }}</dd>
        </template>
      </dl>
    </section>
    <table>
      <thead><tr><th>数据类型与来源</th><th>标的与适用范围</th><th>本地覆盖</th><th>查询与用途</th></tr></thead>
      <tbody>
        <tr v-for="row in capabilities.datasets" :key="row.id">
          <th scope="row">
            <strong>{{ row.label }}</strong>
            <span v-if="row.source_kind === 'embedded_official'">国家统计局 · 内置历史发布样本</span>
            <span v-else>{{ row.source_kind === 'tushare' ? 'Tushare' : '来源待核对' }} · {{ credentials(row) }}</span>
            <template v-if="row.availability?.provider_access?.status !== 'not_required'">
              <span>{{ evidenceLabel(row.availability?.provider_access) }}</span>
              <small v-if="evidenceTime(row.availability?.provider_access?.checked_at)">
                验证时间 {{ evidenceTime(row.availability.provider_access.checked_at) }} 北京时间
              </small>
            </template>
          </th>
          <td>
            <span class="kind" v-if="row.scope_type === 'qualified_sample'">限定样本</span>
            {{ row.market }}
            <span v-if="row.symbols?.length && row.asset_type !== 'macro'">{{ row.symbols.join("、") }}</span>
            <span v-if="row.qualification_window">限定日期 {{ span(row.qualification_window.start_date, row.qualification_window.end_date) }}</span>
            <span v-for="(periods, key) in row.qualification_periods" :key="key">{{ series[key] ?? key }} · {{ periods.join("、") }}</span>
            <span v-if="row.max_calendar_days">最长 {{ row.max_calendar_days }} 个日历日</span>
            <span v-if="row.max_verified_sessions">最多 {{ row.max_verified_sessions }} 个核验交易日</span>
          </td>
          <td>
            <template v-if="row.observed_coverage.cached_series?.length">
              <span v-for="entry in row.observed_coverage.cached_series" :key="entry.endpoint">
                {{ seriesLabel(entry.endpoint) }} · {{ entry.snapshot_count }} 个非空快照
              </span>
              <small>快照可重叠，按标的和日期另查覆盖。</small>
            </template>
            <template v-else-if="row.observed_coverage.windows.length">
              <span v-for="window in row.observed_coverage.windows" :key="window.symbol ?? window.start_date">
                {{ window.symbol }} {{ dateFields[row.observed_coverage.date_field] ?? "日期" }}
                {{ span(window.start_date, window.end_date) }}
              </span>
            </template>
            <span v-else>暂无记录</span>
            <small v-if="row.availability?.persisted_coverage?.checked_at">
              检查时间 {{ evidenceTime(row.availability.persisted_coverage.checked_at) || "未知" }} 北京时间
            </small>
          </td>
          <td>
            {{ row.modes.map(mode => modes[mode]).join("、") }} · {{ uses[row.backtest_use] }}
            <span>{{ preparation(row) }}</span>
            <span v-if="row.id === 'fund_nav_research'">收益按单位或复权净值计算。自动续研仅支持单位净值，截止日须为区间末日。</span>
            <small v-if="row.scope_version">范围版本 {{ row.scope_version }}</small>
          </td>
        </tr>
      </tbody>
    </table>
  </section>
</template>

<style scoped>
.capabilities { min-width: 0; font-size: 13px; line-height: 1.6; }
.summary { background: var(--byq-surface-subtle); padding: 12px; border-left: 3px solid var(--byq-brand); margin: 0; white-space: pre-line; }
.note, small, th span { color: var(--byq-text-muted); }
.index-scopes { margin: 12px 0; padding: 12px; border: 1px solid var(--byq-border); border-radius: 6px; }
.index-scopes p { margin: 4px 0; color: var(--byq-text-muted); }
dl { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 3fr); gap: 4px 12px; margin: 8px 0 0; }
dd { margin: 0; overflow-wrap: anywhere; }
table { width: 100%; border-collapse: collapse; table-layout: fixed; }
th, td { text-align: left; vertical-align: top; padding: 12px; border-bottom: 1px solid var(--byq-border); overflow-wrap: anywhere; }
tbody th { font-weight: normal; }
thead { background: var(--byq-surface-muted); }
span, small { display: block; }
.kind { display: inline-block; background: var(--byq-warning-soft); color: var(--byq-warning); padding: 1px 5px; border-radius: 4px; font-size: 12px; }
@media (max-width: 850px) {
  dl { grid-template-columns: 1fr; }
  dt { font-weight: bold; }
  thead { display: none; }
  tr { display: grid; gap: 6px; padding: 12px 0; border-top: 1px solid var(--byq-border); }
  td, th { border: none; padding: 0; }
  td:nth-child(3)::before { content: "本地覆盖"; font-weight: bold; }
}
</style>
