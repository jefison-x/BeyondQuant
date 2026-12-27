import { createHash } from "node:crypto";
import { z } from "zod";

// Local validation rejects malformed input. Backend owns endpoint admission,
// historical cutoffs, provider permission, quota and workspace authorization.
const stockCode = /^(?:(?:60[0135]|68[89])\d{3}\.SH|(?:00[0-3]|30[0-2])\d{3}\.SZ|(?:430|83\d|87\d|88\d|920)\d{3}\.BJ)$/;
const reportFields = {
  fina_indicator: ["roe","roe_dt","eps","bps","debt_to_assets","netprofit_yoy","or_yoy","grossprofit_margin",
    "netprofit_margin","roic","roa","roe_waa","profit_dedt","extra_item","dt_netprofit_yoy","current_ratio",
    "quick_ratio","cash_ratio","ar_turn","assets_turn","assets_to_eqt","dp_assets_to_eqt","ocf_to_debt",
    "ocf_to_shortdebt","ocfps","ocf_yoy","q_roe","q_dt_roe","q_ocf_to_sales","q_sales_yoy","q_op_qoq",
    "ebit","ebitda","interestdebt","netdebt"],
  income: ["revenue","total_revenue","n_income","n_income_attr_p","basic_eps","operate_profit","oper_cost",
    "total_profit","sell_exp","admin_exp","fin_exp","rd_exp","income_tax"],
  balancesheet: ["total_assets","total_liab","total_hldr_eqy_exc_min_int","money_cap","total_hldr_eqy_inc_min_int",
    "total_cur_assets","total_cur_liab","accounts_receiv","inventories","goodwill","st_borr","lt_borr"],
  cashflow: ["n_cashflow_act","n_cashflow_inv_act","n_cash_flows_fnc_act","free_cashflow","net_profit",
    "c_fr_sale_sg","c_pay_acq_const_fiolta"],
};
const statements = Object.keys(reportFields) as (keyof typeof reportFields)[];
const evidence = ["disclosure_date", "forecast", "express", "fina_audit", "fina_mainbz"] as const;
export const finance: ReadonlySet<string> = new Set([...statements, ...evidence]);
const sparseFlowEndpoints = ["block_trade", "top_list", "top_inst", "hk_hold", "stk_holdernumber", "top10_holders",
  "pledge_stat", "pledge_detail", "share_float", "stk_holdertrade", "repurchase"] as const;
const flowEndpoints = ["moneyflow", "margin", "margin_detail", "moneyflow_hsgt", ...sparseFlowEndpoints] as const;
export const flow: ReadonlySet<string> = new Set(flowEndpoints);
const sparseFlow: ReadonlySet<string> = new Set(sparseFlowEndpoints);
const fundEndpoints = ["fund_peer", "fund_benchmark", "fund_filing"] as const;
export const fundResearch: ReadonlySet<string> = new Set(fundEndpoints);
const emptyDatesHash = createHash("sha256").update("[]").digest("hex");
const endpoint = z.enum([
  "daily", "daily_basic", "adj_factor", ...statements, ...evidence, ...flowEndpoints, ...fundEndpoints,
  "fund_screen", "fund_nav", "fund_daily", "fund_share", "fund_portfolio", "fund_div", "fund_adj",
  "index_daily", "index_dailybasic", "cn_gdp", "cn_cpi", "cn_ppi", "cn_pmi",
]);
const han = "[一-鿿]";
const theme = `${han}{2,12}`;
const category = "ETF|LOF|QDII|股票型|混合型|债券型|货币型";
const end = "(?![\\s\\S])";
const batchBounds = "([1-9][0-9]{0,6})-([1-9][0-9]{0,6})";
const batchSuffix = `(?:#(?:${batchBounds}|全部|深度))?`;
const fullSuffix = /#(?:全部|深度)$/;
const wholeMarket = /^(?:场内|场外)全部$/;
const screenBatch = new RegExp(`#${batchBounds}${end}`);
const categorySuffix = new RegExp(`(?:${category})${end}`);
// A trailing category is reserved, so a one-character theme cannot fall through
// as a longer plain theme when its category is written in Han characters.
const plainTheme = `(?!${han}{1,12}(?:${category})${batchSuffix}${end})${theme}`;
const screenSelector = `(?:${theme}(?:${category})|${category}|${plainTheme})`;
const offExchangeCode = /^[0-9]{6}\.OF(?![\s\S])/;
const listedCode = /^[0-9]{6}\.(?:SH|SZ)(?![\s\S])/;
const listedScreen = new RegExp(`^场内${screenSelector}${batchSuffix}${end}`);
const otcScreen = new RegExp(`^(?!场内)${screenSelector}${batchSuffix}${end}`);
const explicitOTC = new RegExp(`^场外${screenSelector}#(?:全部|深度)${end}`);
const seriesSymbol = /^(?:[0-9A-Z]{6,12}\.(?:SH|SZ|CSI)|[0-9]{6}\.(?:OF|BJ)|ALL|SSE|SZSE|BSE|HSGT|GDP|CPI|PPI|PMI)(?![\s\S])/;
const filingKeyword = new RegExp(`^${theme}${end}`);
const symbol = z.string().regex(new RegExp(`${filingKeyword.source}|${seriesSymbol.source}|${listedScreen.source}|${otcScreen.source}|${explicitOTC.source}`));
const day = z.string().regex(/^(?!0000)\d{8}$/);
const dates = { start_date: day, end_date: day };
// The Backend registry owns the list of authorized data sets and fields.
// Syntax is bounded here so a new registered metric does not require a new tool.
const localMacro = z.string().regex(/^[A-Z][A-Z0-9_]{0,31}(?![\s\S])/).refine(x => x !== "ALL");
export const metricKey = z.string().regex(/^[a-z0-9][a-z0-9_]{0,47}(?![\s\S])/);
export const qualityTier = z.enum(["structured", "archive", "auxiliary"]);
const interval = z.object({ endpoint: z.enum([...endpoint.options, "macro_local"]), symbol: z.union([symbol, localMacro]), ...dates }).strict();
type Series = z.infer<typeof interval>;

function utcDay(value: string): number {
  const iso = value.slice(0, 4) + "-" + value.slice(4, 6) + "-" + value.slice(6);
  const time = Date.parse(iso);
  return Number.isFinite(time) && new Date(time).toISOString().startsWith(iso) ? time : NaN;
}

function validInterval(scope: Series): boolean {
  const { endpoint, symbol, start_date, end_date } = scope;
  const macro = endpoint.startsWith("cn_");
  // One logical demand covers the full inclusive interval. Worker owns
  // provider windows, retries and checkpointing, even for multi-year queries.
  const start = utcDay(start_date);
  const end = utcDay(end_date);
  if (!(start <= end)) return false;
  if (endpoint === "macro_local") return localMacro.safeParse(symbol).success;
  if (endpoint === "margin") return ["SSE", "SZSE", "BSE"].includes(symbol);
  if (endpoint === "moneyflow_hsgt") return symbol === "HSGT";
  if (flow.has(endpoint)) return stockCode.test(symbol);
  if (endpoint === "fund_filing") return symbol === "ALL" || filingKeyword.test(symbol);
  if (endpoint === "fund_peer" || endpoint === "fund_benchmark") {
    return (endpoint === "fund_benchmark" && symbol === "ALL") || offExchangeCode.test(symbol) || listedCode.test(symbol);
  }
  const financial = finance.has(endpoint);
  if (financial || ["daily", "daily_basic", "adj_factor"].includes(endpoint)) {
    if (financial) {
      const quarter = new Date(start);
      quarter.setUTCMonth(Math.floor(quarter.getUTCMonth() / 3) * 3 + 3, 0);
      if (quarter.getTime() > end) return false;
      if (symbol === "ALL") {
        if (!Object.hasOwn(reportFields, endpoint)) return false;
        quarter.setUTCMonth(quarter.getUTCMonth() + 4, 0);
        return quarter.getTime() > end;
      }
    }
    return stockCode.test(symbol);
  }
  if (endpoint === "fund_screen") {
    const base = symbol.split("#", 1)[0];
    if (base === "全部") return false;
    if (wholeMarket.test(base)) return symbol === base || symbol === base + "#全部" || symbol === base + "#深度";
    if (fullSuffix.test(symbol) && base.startsWith("场外")) return explicitOTC.test(symbol);
    const batch = symbol.match(screenBatch);
    if (batch) {
      const size = Number(batch[2]) - Number(batch[1]) + 1;
      if (size < 1 || size > 40) return false;
    }
    return offExchangeCode.test(symbol) || listedCode.test(symbol) ||
      listedScreen.test(symbol) || otcScreen.test(symbol);
  }
  if (macro || endpoint === "fund_portfolio") {
    const monthEnd = new Date(start);
    const step = endpoint === "cn_gdp" || endpoint === "fund_portfolio" ? 3 : 1;
    monthEnd.setUTCMonth(Math.floor(monthEnd.getUTCMonth() / step) * step + step, 0);
    if (monthEnd.getTime() > end) return false;
  }
  if (macro) return symbol === endpoint.slice(3).toUpperCase();
  if (endpoint.startsWith("index_")) return /^[0-9A-Z]{6,12}\.(SH|SZ|CSI)$/.test(symbol);
  return listedCode.test(symbol) || (["fund_nav", "fund_portfolio", "fund_div"].includes(endpoint) && offExchangeCode.test(symbol));
}

export const marketSeriesRead = interval.extend({
  metric: metricKey.optional().describe("macro_local only: registered field key from the macro catalog. Omit to read a dataset summary."),
  compare_metric: metricKey.optional().describe("Only with metric and compare_version: exact field previously read on the other side."),
  include_baseline: z.literal(true).optional().describe("Only for requested SOCIAL_FINANCING year-on-year calculations. No extra rows are returned."),
  as_of_date: day.optional().describe("Only macro_local NBS_GDP, CREDIT or ACTIVITY: official publication cutoff YYYYMMDD."),
  compare_version: z.string().regex(/^[0-9a-f]{64}$/).optional().describe("Exact data_version of another successful read in this conversation for the same dates. Uses backend comparison only."),
  screen: z.object({
    field: z.string().regex(/^[a-z_]{1,40}$/).describe("Single-quarter ALL numeric keys by endpoint: " + JSON.stringify(reportFields)), min: z.number().optional(), max: z.number().optional(),
    ascending: z.boolean().optional(), limit: z.number().int().min(1).max(20).optional(),
  }).strict().optional(),
  offset: z.number().int().min(0).optional(),
  data_version: z.string().regex(/^[0-9a-f]{64}$/).optional(),
}).refine(scope => !scope.as_of_date || (scope.endpoint === "macro_local" && ["NBS_GDP","CREDIT","ACTIVITY"].includes(scope.symbol)
  && Number.isFinite(utcDay(scope.as_of_date)) && !scope.compare_version), "Official release sources only.")
  .refine(scope => !scope.metric || scope.endpoint === "macro_local", "metric requires macro_local.")
  .refine(scope => !scope.compare_metric || !!(scope.metric && scope.compare_version),
    "compare_metric requires metric and compare_version.")
  .refine(scope => !scope.include_baseline || (scope.endpoint === "macro_local" && scope.symbol === "SOCIAL_FINANCING"
    && !scope.compare_version && (!scope.metric || ["stock_yoy_pct","monthly_increment_yoy_delta_100m"].includes(scope.metric))),
    "Only SOCIAL_FINANCING year-on-year calculations can include a baseline.")
  .refine(scope => !scope.compare_version || !flow.has(scope.endpoint), "Fund flows and shareholder events use only the requested series.")
  .refine(scope => !scope.compare_version || !fundResearch.has(scope.endpoint), "Fund benchmarks, peers and filings use one exact scope.")
  .refine(scope => !(scope.screen && scope.compare_version), "A screen cannot compare two versions.")
  .refine(scope => !scope.screen || (scope.symbol === "ALL" &&
  Object.hasOwn(reportFields, scope.endpoint) && reportFields[scope.endpoint as keyof typeof reportFields].includes(scope.screen.field) &&
  (scope.screen.min === undefined || scope.screen.max === undefined || scope.screen.min <= scope.screen.max)),
  "Use an allowed field of the matching single-quarter ALL report and min <= max.")
  .refine(validInterval, "Check exact symbol and YYYYMMDD range. For fund_screen, use a six-digit .OF/.SH/.SZ fund code or a 2–12 Han character theme, prefixed with 场内 for listed search. ETF, LOF, QDII, 股票型, 混合型, 债券型 and 货币型 work as a theme suffix or by themselves. For all listed or OTC funds use 场内全部 or 场外全部. To scan all matches append #全部 to a theme or category, or #深度 for additional NAV, holdings and manager checks. Add #start-end to a theme or category for 1–40 inclusive positions, starting at 1. Include a period end for reports, macro and holdings.")
  .refine(scope => !scope.offset || !!scope.data_version, "Pagination requires the original data_version.");
export type MarketSeriesRequest = z.infer<typeof marketSeriesRead>;

export const marketSeriesDemand = z.object({
  capability_id: z.literal("market_series"),
  fields: z.tuple([endpoint]),
  symbols: z.tuple([symbol]),
  ...dates,
}).strict();

export function validSeriesDemand(scope: z.infer<typeof marketSeriesDemand>): boolean {
  return validInterval({ ...scope, symbol: scope.symbols[0], endpoint: scope.fields[0] });
}

const coverage = z.object({
  status: z.enum(["complete", "partial", "observed_only"]),
  segment_count: z.number().int().positive(),
  missing_count: z.number().int().nonnegative().nullable(),
  dates_sha256: z.string().regex(/^[0-9a-f]{64}$/).nullable().optional(),
}).refine(item => item.status !== "complete" || item.missing_count === 0);

const statistics = z.object({ count: z.number().int().nonnegative().optional() }).nullable();

const positive = z.number().int().positive();
const fundBatch = z.object({
  distinct_products: z.number().int().nonnegative(),
  matching_classes: z.number().int().nonnegative(),
  detail_count: z.number().int().nonnegative(),
  ranking_version: z.string().regex(/^[0-9a-f]{64}$/),
  selection_order: z.enum(["manager_tenure", "founded_date", "global_return"]),
  batch: z.object({
    explicit: z.boolean(),
    requested_start: positive,
    requested_end: positive,
    screened_start: positive.nullable(),
    screened_end: positive.nullable(),
    next_selector: z.string().nullable(),
    shortfall_reason: z.enum(["segment_budget", "catalog_exhausted"]).nullable(),
  }),
});

const scanAnalysis = z.object({
  basis: z.enum(["price", "nav"]),
  eligible_count: z.number().int().nonnegative(),
  excluded_count: z.number().int().nonnegative(),
  global_ranking: z.array(z.object({ fund_code: z.string(), rank: positive, return_pct: z.number() })).max(20),
});

function matchesFundBatch(selector: string, integrity: Record<string, unknown>, total: number,
    analysis: unknown, rows: unknown, offset: number): boolean {
  const parsed = fundBatch.safeParse(integrity);
  if (!parsed.success) return false;
  const { batch, distinct_products, matching_classes, detail_count } = parsed.data;
  const bounds = selector.match(screenBatch);
  const { requested_start: first, requested_end: last } = batch;
  if (wholeMarket.test(selector) || fullSuffix.test(selector)) {
    const stats = scanAnalysis.safeParse(analysis);
    if (!stats.success || !Array.isArray(rows)) return false;
    const { basis, eligible_count, excluded_count, global_ranking } = stats.data;
    const listed = selector.startsWith("场内");
    const code = listed ? listedCode : offExchangeCode;
    return basis === (listed ? "price" : "nav") && eligible_count + excluded_count === total
      && global_ranking.length === Math.min(20, eligible_count)
      && new Set(global_ranking.map(r => r.fund_code)).size === global_ranking.length
      && global_ranking.every((r, i) => r.rank === i + 1 && code.test(r.fund_code)
        && (i === 0 || global_ranking[i - 1].return_pct >= r.return_pct)
        && (i < offset || r.fund_code === rows[i - offset]?.fund_code
          && r.return_pct === rows[i - offset]?.[basis]?.return_pct))
      && integrity.full_scan === true && integrity.deep_scan === selector.endsWith("#深度")
      && integrity.catalog_source === "local" && parsed.data.selection_order === "global_return"
      && detail_count === total && distinct_products === total && matching_classes === total
      && batch.explicit && first === 1 && last === Math.max(total, 1)
      && batch.screened_start === (total ? 1 : null) && batch.screened_end === (total || null)
      && batch.shortfall_reason === null && batch.next_selector === null;
  }
  if (integrity.full_scan || parsed.data.selection_order === "global_return") return false;
  if (detail_count !== total || distinct_products > matching_classes || batch.explicit !== !!bounds
      || first !== (bounds ? Number(bounds[1]) : 1) || (bounds && last !== Number(bounds[2]))) return false;
  const width = last - first + 1;
  const planned = Math.min(width, Math.max(0, distinct_products - first + 1));
  const lastScreened = total ? first + total - 1 : null;
  if (width < 1 || width > 40 || total > planned || (planned > 0 && total === 0)
      || batch.screened_start !== (total ? first : null) || batch.screened_end !== lastScreened) return false;
  const deferred = total < planned;
  const shortfall = deferred ? "segment_budget" : bounds && planned < width ? "catalog_exhausted" : null;
  const nextEnd = Math.min(distinct_products, deferred ? last : (lastScreened ?? 0) + width);
  const next = lastScreened !== null && lastScreened < distinct_products
    ? `${selector.replace(screenBatch, "")}#${lastScreened + 1}-${nextEnd}` : null;
  return batch.shortfall_reason === shortfall && batch.next_selector === next;
}

const eventSchema = z.strictObject({
  code: z.string().regex(/^[a-z_]{1,32}(?![\s\S])/),
  title: z.string().regex(/^[一-鿿A-Za-z0-9]{1,40}(?![\s\S])/),
  period: z.string().regex(/^[0-9]{4}(?:0[1-9]|1[0-2])$/).nullable(),
  value: z.number().nullable(), unit: z.string().regex(/^[一-鿿%]{1,12}(?![\s\S])/),
  conflict: z.boolean(),
});
const selected = z.object({metric:metricKey, points:z.array(z.object({
  period_end:day, value:z.number().nullable(),
})).max(40)});
const side = z.object({symbol:z.string(), start_date:day, end_date:day, data_version:z.string()});
const pair = z.object({state:z.literal("ready"),left:side,right:side,comparison:z.object({
  left_field:metricKey.optional(),right_field:metricKey.optional(),
})});

function macroScopeMatches(req: MarketSeriesRequest, response: Record<string,unknown>, rows: unknown[]): boolean {
  for (const k of ["metric","compare_metric","include_baseline"] as const) {
    if ((response[k] ?? undefined) !== req[k]) return false;
  }
  if (response.quality_tier !== undefined && !qualityTier.safeParse(response.quality_tier).success) return false;
  // v1 has no formula metadata. Never interpret unknown revisions as v2.
  if ((req.metric !== undefined || req.compare_metric !== undefined || req.include_baseline !== undefined) &&
      (response.contract_version !== "data-center.v2" || response.formula_version !== "macro.v2")) return false;
  if (response.contract_version !== undefined && response.contract_version !== "data-center.v2") return false;
  if (response.formula_version !== undefined && response.formula_version !== "macro.v2") return false;
  for (const row of rows) {
    if (!row || typeof row !== "object" || Array.isArray(row)) return false;
    if ("period_end" in row && (typeof row.period_end !== "string" || !day.safeParse(row.period_end).success
        || !Number.isFinite(utcDay(row.period_end)) || row.period_end < req.start_date || row.period_end > req.end_date)) return false;
    if ("events" in row && (response.quality_tier !== "auxiliary" ||
        !z.array(eventSchema).max(100).safeParse(row.events).success)) return false;
  }
  const stats = response.analysis as Record<string, unknown> | undefined;
  if (req.metric) {
    const field = req.metric;
    const result = selected.safeParse(stats?.selected_metric);
    if (!result.success || field !== result.data.metric || result.data.points.length !== rows.length ||
        result.data.points.some((point, i) => {
          const row = rows[i] as Record<string,unknown>;
          return point.period_end !== row.period_end || point.value !== (row[field] ?? null);
        })) return false;
  } else if (stats?.selected_metric != null) return false;
  if (!req.compare_version) return stats?.comparison == null;
  const comparison = stats?.comparison as Record<string, unknown> | undefined;
  if (comparison?.state === "incomparable") return true;
  const parsed = pair.safeParse(comparison);
  if (!parsed.success) return false;
  const {left,right,comparison:values} = parsed.data;
  return left.symbol === req.symbol && left.data_version === response.data_version
    && right.data_version === req.compare_version
    && [left,right].every(r => r.start_date === req.start_date && r.end_date === req.end_date)
    && (!req.metric || values.left_field === req.metric)
    && (!req.compare_metric || values.right_field === req.compare_metric);
}

function financeScopeMatches(req: MarketSeriesRequest, response: Record<string, unknown>): boolean {
  const stats = response.analysis as Record<string, unknown> | null;
  // An old statement snapshot has neither identifier. Do not accept missing
  // or mixed revisions on a new evidence endpoint or a typed v2 table.
  const v2 = response.contract_version === "data-center.v2" && response.formula_version === "finance.v2";
  if (!v2 && (!Object.hasOwn(reportFields, req.endpoint) || response.contract_version !== undefined ||
      response.formula_version !== undefined || stats?.financial_tables !== undefined)) return false;
  if (stats?.formula_version !== undefined && (!v2 || stats.formula_version !== "finance.v2")) return false;
  if (req.screen && stats?.field !== req.screen.field) return false;
  if (!Array.isArray(response.rows) || response.rows.some(row =>
      !row || typeof row.end_date !== "string" || !/^[0-9]{4}(0331|0630|0930|1231)$/.test(row.end_date)
      || row.end_date < req.start_date || row.end_date > req.end_date)) return false;
  const comparison = stats?.comparison as Record<string, unknown> | undefined;
  if (comparison == null) return !req.compare_version;
  // Backend alone can join two sealed sibling reads. A continuation can
  // carry only its own pinned data_version, not a user-chosen right version.
  if (!req.compare_version && !req.data_version) return false;
  if (comparison.state === "incomparable") return true;
  const financialSide = side.extend({endpoint:z.string(), symbol:z.string().regex(stockCode),
    data_version:z.string().regex(/^[a-f0-9]{64}$/)});
  const parsed = z.object({state:z.literal("ready"),left:financialSide,right:financialSide,
    comparison:z.object({formula_version:z.string().optional()})}).safeParse(comparison);
  if (!parsed.success) return false;
  const {left,right,comparison:summary} = parsed.data;
  const compatible = left.symbol === right.symbol
    ? (left.endpoint === "income" || right.endpoint === "income") && left.endpoint !== right.endpoint
      && ![left.endpoint,right.endpoint].includes("fina_mainbz")
    : left.endpoint === right.endpoint && Object.hasOwn(reportFields, left.endpoint);
  return compatible && finance.has(right.endpoint) && left.endpoint === req.endpoint
    && left.symbol === req.symbol && left.data_version === response.data_version
    && (!req.compare_version || right.data_version === req.compare_version)
    && (v2 ? summary.formula_version === "finance.v2" : summary.formula_version === undefined)
    && [left,right].every(r => r.start_date === req.start_date && r.end_date === req.end_date);
}

function flowScopeMatches(req: MarketSeriesRequest, response: Record<string,unknown>): boolean {
  const stats = response.analysis as Record<string,unknown> | null;
  if (response.contract_version !== "data-center.v2" || response.formula_version !== "flow.v1"
      || stats?.formula_version !== "flow.v1" || stats.date_field !== "date" || stats.count !== response.total_rows
      || !Array.isArray(stats.financial_tables) || stats.comparison != null || !Array.isArray(response.rows)) return false;
  if (response.total_rows === 0) {
    const integrity = response.integrity as Record<string,unknown> | null;
    // Only an observed event window may settle with zero rows. Missing
    // daily data cannot become an assertion that nothing occurred.
    return sparseFlow.has(req.endpoint) && integrity?.basis === "observed_events"
      && integrity.flow_schema === "flow.v1" && integrity.dates_sha256 === emptyDatesHash
      && integrity.status === "observed_only" && integrity.observed_count === 0
      && stats.latest === null && stats.truncated === false && stats.financial_tables.length === 0
      && Array.isArray(stats.notes) && stats.notes.length > 0;
  }
  const market = req.endpoint === "margin" || req.endpoint === "moneyflow_hsgt";
  return response.rows.every(row => row && row.symbol === req.symbol
    && (row.ts_code === req.symbol || (market && row.ts_code === undefined))
    && day.safeParse(row.date).success && Number.isFinite(utcDay(row.date))
    && row.date >= req.start_date && row.date <= req.end_date);
}

function fundScopeMatches(req: MarketSeriesRequest, response: Record<string,unknown>): boolean {
  const stats = response.analysis as Record<string,unknown> | null;
  const integrity = response.integrity as Record<string,unknown> | null;
  const filing = req.endpoint === "fund_filing";
  const rows = response.rows;
  if (response.contract_version !== "data-center.v2" || response.formula_version !== "fund.v1"
      || integrity?.fund_schema !== "fund.v1" || integrity.basis !== (filing ? "observed_filings" : "observed_funds")
      || stats?.formula_version !== "fund.v1" || stats.date_field !== "date" || stats.count !== response.total_rows
      || !Array.isArray(stats.financial_tables) || stats.comparison != null || !Array.isArray(rows)) return false;
  if (response.total_rows === 0) {
    return filing && integrity.status === "observed_only" && integrity.observed_count === 0
      && integrity.dates_sha256 === emptyDatesHash && stats.latest === null && stats.truncated === false
      && stats.financial_tables.length === 0 && Array.isArray(stats.notes) && stats.notes.length > 0;
  }
  if (req.endpoint === "fund_peer" && new Set(rows.map(row => row?.code)).size !== rows.length) return false;
  return rows.every(row => {
    if (!row || row.symbol !== req.symbol || !day.safeParse(row.date).success || !Number.isFinite(utcDay(row.date))
        || row.date < req.start_date || row.date > req.end_date) return false;
    if (filing) {
      // Keep the exact short-company expansion in sync with fund_study.filing_match.
      const companyMatch = integrity.filing_match_version === 2 &&
        typeof row.company === "string" && row.company.length > 0 &&
        ["基金", "基金管理有限公司", "基金管理股份有限公司"].some(suffix => row.company + suffix === req.symbol);
      return row.report_date === row.date && (req.symbol === "ALL" || companyMatch ||
        [row.company, row.fund_name, row.type].some(value => typeof value === "string" && value.includes(req.symbol)));
    }
    if (typeof row.code !== "string" || !row.code.length) return false;
    if (req.endpoint === "fund_benchmark") return req.symbol === "ALL" || row.code === req.symbol;
    return offExchangeCode.test(req.symbol) ? offExchangeCode.test(row.code) : listedCode.test(row.code);
  });
}

export function matchesSeriesRead(request: MarketSeriesRequest, response: Record<string, unknown>): boolean {
  if (!marketSeriesRead.safeParse(request).success ||
      response.symbol !== request.symbol || response.endpoint !== request.endpoint ||
      response.start_date !== request.start_date || response.end_date !== request.end_date) return false;
  const rows = response.rows;
  if (response.state !== "ready") {
    return (response.state === "not_prepared" || response.state === "empty" || response.state === "version_changed")
      && response.data_version === null
      && (rows === undefined || (Array.isArray(rows) && rows.length === 0));
  }
  if (fundResearch.has(request.endpoint) && !fundScopeMatches(request, response)) return false;
  if (flow.has(request.endpoint) && !flowScopeMatches(request, response)) return false;
  if (finance.has(request.endpoint) && !financeScopeMatches(request, response)) return false;
  if (request.endpoint === "macro_local") {
    const official = ["NBS_GDP","CREDIT","ACTIVITY"].includes(request.symbol);
    if ((response.as_of_date ?? undefined) !== request.as_of_date || response.point_in_time_verified !== official ||
        !Array.isArray(rows) || !rows.length || !macroScopeMatches(request, response, rows)) return false;
    if (official) {
      const first = rows[0];
      for (const row of rows) {
        if (!row || typeof row.published_at !== "string" || !Number.isFinite(Date.parse(row.published_at))
            || (!row.published_at.endsWith("+08:00") && !(request.symbol === "ACTIVITY"
                && z.iso.date().safeParse(row.published_at).success))
            || (request.as_of_date && row.published_at.slice(0,10).replaceAll("-", "") > request.as_of_date))
          return false;
        if (request.symbol === "NBS_GDP" && (typeof row.version !== "string" || !/^[a-f0-9]{64}$/.test(row.version)
            || row.version !== first.version || row.published_at !== first.published_at)) return false;
      }
    }
  }
  const offset = request.offset ?? 0;
  const total = response.total_rows;
  const stats = statistics.safeParse(response.analysis);
  if (!coverage.safeParse(response.integrity).success || !stats.success
      || (stats.data?.count !== undefined && stats.data.count !== total)) return false;
  const emptyScreen = request.endpoint === "fund_screen" && total === 0 && offset === 0;
  const emptyEvents = (sparseFlow.has(request.endpoint) || request.endpoint === "fund_filing") && total === 0 && offset === 0;
  if (response.offset !== offset || typeof total !== "number" || !Number.isSafeInteger(total)) return false;
  if (emptyScreen || emptyEvents) {
    if (response.next_offset !== null && response.next_offset !== undefined) return false;
  } else if (total <= offset || response.next_offset !== (offset + 40 < total ? offset + 40 : null)) return false;
  if (request.endpoint === "fund_screen") {
    const listed = listedCode.test(request.symbol) || listedScreen.test(request.symbol);
    const candidateCode = listed ? listedCode : offExchangeCode;
    const exactMatch = candidateCode.test(request.symbol);
    const expectedMarket = listed ? "E" : "O";
    const selector = request.symbol.replace(screenBatch, "").replace(fullSuffix, "");
    const expectedCategory = exactMatch ? null : selector.match(categorySuffix)?.[0] ?? null;
    const integrity = response.integrity as Record<string, unknown>;
    const validSource = integrity.catalog_source === "local" || integrity.catalog_source === "provider";
    if ((integrity.market !== undefined && integrity.market !== expectedMarket)
        || (integrity.category !== undefined && integrity.category !== expectedCategory)
        || (integrity.catalog_source !== undefined && !validSource)
        || (integrity.catalog_version !== undefined &&
            (typeof integrity.catalog_version !== "string" || !integrity.catalog_version))) return false;
    if ((integrity.batch !== undefined || selector !== request.symbol || wholeMarket.test(selector) || integrity.full_scan) && (
      integrity.status !== "observed_only" || integrity.market !== expectedMarket
      || integrity.category !== expectedCategory || !validSource
      || (integrity.catalog_source === "local" && integrity.catalog_version === undefined)
      || !matchesFundBatch(request.symbol, integrity, total, response.analysis, rows, offset))) return false;
    if (emptyScreen && integrity.batch === undefined && (integrity.status !== "observed_only" || integrity.market !== expectedMarket
        || (expectedCategory !== null && integrity.category !== expectedCategory)
        || !validSource || (integrity.catalog_source === "local" && integrity.catalog_version === undefined)
        || integrity.detail_count !== 0 || integrity.matching_classes !== 0 || integrity.distinct_products !== 0))
      return false;
    if (!Array.isArray(rows) || stats.data?.count !== total ||
        rows.some(row => !row || typeof row.fund_code !== "string" || !candidateCode.test(row.fund_code)
          || row.ts_code !== undefined || (exactMatch && row.fund_code !== request.symbol))
        || new Set(rows.map(row => row.fund_code)).size !== rows.length) return false;
  }
  return typeof response.data_version === "string" && /^[0-9a-f]{64}$/.test(response.data_version)
    && (!request.data_version || response.data_version === request.data_version)
    && Array.isArray(rows) && rows.length === Math.min(40, total - offset)
    && rows.every(row => row && typeof row === "object" && !Array.isArray(row)
      && (request.symbol === "ALL" && !fundResearch.has(request.endpoint)
        ? row.universe === "ALL" && stockCode.test(row.ts_code) && row.symbol === row.ts_code
          : finance.has(request.endpoint) || ["daily", "daily_basic", "adj_factor"].includes(request.endpoint)
          ? row.ts_code === request.symbol && row.symbol === request.symbol
          : request.endpoint === "macro_local" ? true
          : row.ts_code === undefined || row.ts_code === request.symbol));
}
