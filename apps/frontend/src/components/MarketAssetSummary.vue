<script setup lang="ts">
import { computed } from "vue";
import type { MarketAssetStatus } from "@/api/types";
import { seriesLabel } from "@/researchPreparation";
import { syncFailureLabel } from "@/dataCenterProgress";
import { evidenceLabel, evidenceTime } from "@/marketAccess";

const props = defineProps<{ assets: MarketAssetStatus }>();
const stock = computed(() => props.assets.stock_basic);
const checks = computed(() => {
  const rows = props.assets.interfaces.filter(row => row.status !== "unknown" || row.checked_at);
  const previous = props.assets.historical_probe;
  if (previous && !rows.some(row => row.source === "access_log")) rows.push(previous);
  return rows;
});
const tasks = { fund_basic: "基金基础信息", stock_basic: "股票基本资料", daily: "日线同步", market_session: "交易日同步" };
const endpoints = new Map([
  ["stock_basic", "股票基础信息"], ["daily", "A 股日线"], ["fund_basic", "基金基础信息"], ["fund_manager", "基金经理任职"],
]);
const bindings = { current: "当前凭据", historical: "历史凭据", unverified: "凭据归属未确认" };
function count(value: number) {
  return Number.isSafeInteger(value) && value >= 0 ? value.toLocaleString("zh-CN") : "待核对";
}

function taskStatus(value: string) {
  switch (value) {
    case "completed": return "已完成";
    case "queued": case "pending": return "等待调度";
    case "running": case "syncing": return "同步中";
    case "failed": return "失败";
    case "cancelled": return "已取消";
    default: return "状态待核对";
  }
}

function exception(code: string) {
  if (code === "provider_protocol_error") return "供应商返回格式异常。";
  if (code === "provider_unavailable") return "供应商暂不可用。";
  return syncFailureLabel(code) ?? "同步异常，请查看对应任务。";
}
</script>

<template>
  <section v-if="assets.schema_version === 'market-assets.v1' && stock && Array.isArray(assets.interfaces)
              && Array.isArray(assets.recent_syncs)" class="assets" aria-label="数据资产概览">
    <header>
      <strong>股票基础信息 · stock_basic</strong>
      <small>最近同步 {{ evidenceTime(stock.last_sync_at) || "暂无时间记录" }}</small>
    </header>
    <dl>
      <div><dt>本地股票清单</dt><dd>{{ count(stock.total) }}</dd></div>
      <div><dt>上市</dt><dd>{{ count(stock.listed) }}</dd></div>
      <div><dt>暂停上市</dt><dd>{{ count(stock.paused) }}</dd></div>
      <div><dt>退市</dt><dd>{{ count(stock.delisted) }}</dd></div>
      <div><dt>隔离记录</dt><dd>{{ count(stock.quarantined) }}</dd></div>
    </dl>
    <p>隔离记录不计入股票清单。日线、估值与财务数据的本地覆盖见下方明细。</p>
    <template v-if="assets.fund_basic">
      <header>
        <strong>基金基础信息 · fund_basic</strong>
        <small>最近同步 {{ evidenceTime(assets.fund_basic.last_sync_at) || "暂无时间记录" }}</small>
      </header>
      <dl>
        <div><dt>本地基金清单</dt><dd>{{ count(assets.fund_basic.total) }}</dd></div>
        <div><dt>场内存续</dt><dd>{{ count(assets.fund_basic.listed) }}</dd></div>
        <div><dt>场外存续</dt><dd>{{ count(assets.fund_basic.otc) }}</dd></div>
        <div><dt>发行中</dt><dd>{{ count(assets.fund_basic.issuing) }}</dd></div>
        <div><dt>已到期</dt><dd>{{ count(assets.fund_basic.delisted) }}</dd></div>
      </dl>
      <p>场内存续基金中含 ETF {{ count(assets.fund_basic.etf) }} 只、LOF {{ count(assets.fund_basic.lof) }} 只。当前清单不代表历史净值或持仓覆盖。</p>
    </template>
    <div class="evidence">
      <section aria-label="接口验证">
        <strong>接口验证</strong>
        <p>仅代表当次请求，其他接口及当前权限需单独核对。</p>
        <p v-if="!checks.length">暂无接口验证记录</p>
        <div class="record" v-for="item in checks" :key="[item.endpoint, item.source, item.checked_at].join()">
          <b>{{ endpoints.get(item.endpoint) ?? seriesLabel(item.endpoint) }} · {{ evidenceLabel(item) }}</b>
          <span>{{ bindings[item.source === "access_log" ? "unverified" : item.credential_binding] ?? "凭据归属未确认" }}
            · {{ item.source === "connection_test" ? "连接测试" : item.source === "sync" ? "接口请求记录" : item.source === "access_log" ? "连接测试日志" : "来源待核对" }}
            <template v-if="item.row_count != null"> · 返回 {{ count(item.row_count) }} 条</template>
          </span>
          <small>{{ evidenceTime(item.checked_at) || "验证时间未知" }}</small>
        </div>
      </section>
      <section aria-label="最近同步">
        <strong>最近同步</strong>
        <p v-if="!assets.recent_syncs.length">暂无同步任务记录</p>
        <div v-for="(item, index) in assets.recent_syncs" :key="index" class="record">
          <b>{{ tasks[item.kind] ?? "同步任务" }} · {{ taskStatus(item.status) }}</b>
          <span>接收 {{ count(item.received) }} · 入库 {{ count(item.imported) }} · 隔离 {{ count(item.quarantined) }}</span>
          <span v-if="item.error_code" class="warning">{{ exception(item.error_code) }}</span>
          <small>{{ evidenceTime(item.updated_at) || "更新时间未知" }}</small>
        </div>
      </section>
    </div>
    <small>概览更新于 {{ evidenceTime(assets.checked_at) || "未知时间" }} · 北京时间</small>
  </section>
  <p v-else role="status">资产概览暂不可用，请刷新后重试。</p>
</template>

<style scoped>
.assets { padding: 14px; border-radius: 8px; border: 1px solid var(--byq-border); overflow-wrap: anywhere; }
header { display: flex; justify-content: space-between; flex-wrap: wrap; gap: 4px; align-items: baseline; }
strong { font-size: 14px; }
dl { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 10px; margin: 12px 0 0; }
dt, small, p { color: var(--byq-text-muted); }
dd { font-weight: 600; font-size: 19px; margin: 0; font-variant-numeric: tabular-nums; }
dl div:first-child dd { color: var(--byq-brand); }
p { margin: 4px 0; }
.evidence { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; margin: 14px 0; }
.record { display: grid; gap: 2px; padding-top: 8px; margin-top: 8px; border-top: 1px solid var(--byq-border); }
small { font-size: 12px; }
.warning { color: var(--byq-warning); }
@media (max-width: 850px) {
  dl { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  dl div:first-child { grid-column: 1 / -1; }
  .evidence { grid-template-columns: minmax(0, 1fr); }
}
</style>
