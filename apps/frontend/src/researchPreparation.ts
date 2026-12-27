import catalog from "./qualifiedScopes.json";

const stockCode = /^(?:(?:60[0135]|68[89])\d{3}\.SH|(?:00[0-3]|30[0-2])\d{3}\.SZ|(?:430|83\d|87\d|88\d|920)\d{3}\.BJ)$/;
export const MARKET_SCOPE_VERSION = catalog.schema_version;
export const MAX_RESEARCH_PREPARATION_SYMBOLS = 20;
export const MAX_RESEARCH_PREPARATION_DAYS = 180;

export const VALUATION_FIELDS = [
  { value: "pe_ttm", label: "市盈率 TTM" },
  { value: "pb", label: "市净率" },
  { value: "ps_ttm", label: "市销率 TTM" },
  { value: "dv_ttm", label: "股息率 TTM" },
  { value: "dv_ratio", label: "股息率" },
  { value: "total_mv", label: "总市值" },
  { value: "turnover_rate", label: "换手率" },
] as const;

export const FINANCIAL_FIELDS = [
  { value: "eps", label: "每股收益" },
  { value: "roe", label: "净资产收益率" },
  { value: "roa", label: "总资产收益率" },
  { value: "grossprofit_margin", label: "毛利率" },
  { value: "debt_to_assets", label: "资产负债率" },
  { value: "or_yoy", label: "营业收入同比" },
  { value: "netprofit_yoy", label: "净利润同比" },
] as const;

export type ResearchDataRequirements = {
  daily_basic?: string[];
  fundamentals?: string[];
  index_valuation?: string[];
};

export const INDEX_VALUATION_FIELDS = ["pe", "pe_ttm", "pb"] as const;
export const INDEX_VALUATION_FIELD_LABELS: Record<typeof INDEX_VALUATION_FIELDS[number], string> = {
  pe: "市盈率",
  pe_ttm: "市盈率 TTM",
  pb: "市净率",
};

const SW2021_FIELDS = ["close", "amount_ten_thousand_cny", "pe", "pb"] as const;

const { funds, macro, index_history, index_valuation } = catalog;
const FUND_EVENT_SCOPES = {
  fund_holdings_research: funds.fund_holdings_research,
  fund_dividend_research: funds.fund_dividend_research,
  etf_split_research: funds.etf_split_research,
};
const fundSymbols = new Set(Object.values(funds).map(item => item.symbol));

export type FundEventCapability = keyof typeof FUND_EVENT_SCOPES;

export function fundEventLabel(capability: string | undefined) {
  return capability && Object.hasOwn(FUND_EVENT_SCOPES, capability)
    ? FUND_EVENT_SCOPES[capability as FundEventCapability].label : undefined;
}

const stockFlowLabels = {
  moneyflow: "个股资金流向", margin_detail: "个股融资融券明细", block_trade: "大宗交易",
  top_list: "龙虎榜明细", top_inst: "龙虎榜机构交易", hk_hold: "沪深股通持股",
  stk_holdernumber: "股东人数", top10_holders: "十大股东", pledge_stat: "股权质押统计",
  pledge_detail: "股权质押明细", share_float: "限售解禁", stk_holdertrade: "股东增减持", repurchase: "股份回购",
};

const seriesLabels: Record<string, string> = {
  ...stockFlowLabels, margin: "交易所融资融券汇总", moneyflow_hsgt: "沪深港通资金流向",
  daily: "个股行情", daily_basic: "个股估值", adj_factor: "复权因子", fina_indicator: "财务指标",
  disclosure_date: "财报披露日程", forecast: "业绩预告", express: "业绩快报",
  fina_audit: "财报审计意见", fina_mainbz: "主营业务构成",
  income: "利润表", balancesheet: "资产负债表", cashflow: "现金流量表", fund_nav: "基金净值",
  fund_daily: "基金行情", fund_share: "基金份额", fund_portfolio: "基金持仓", fund_div: "基金分红",
  fund_peer: "同类基金比较", fund_benchmark: "基金业绩基准", fund_filing: "新发基金申报",
  fund_adj: "基金复权因子", fund_screen: "场内外基金筛选", index_daily: "指数行情", index_dailybasic: "指数估值",
  cn_gdp: "国内生产总值", cn_cpi: "居民消费价格指数", cn_ppi: "工业生产者出厂价格指数", cn_pmi: "制造业采购经理指数",
};

export function seriesLabel(field: string) {
  return Object.hasOwn(seriesLabels, field) ? seriesLabels[field] : field;
}

// These scopes come from persisted Product API receipts. The server decides the
// historical cutoff in Shanghai time, independent of a browser's local clock.
function matchesSeries(field: string, symbol: string, start: string, end: string) {
  if (!Object.hasOwn(seriesLabels, field)) return false;
  const evidence = ["disclosure_date", "forecast", "express", "fina_audit", "fina_mainbz"].includes(field);
  const financial = evidence || ["fina_indicator", "income", "balancesheet", "cashflow"].includes(field);
  const macro = field.startsWith("cn_");
  if (financial || macro || field === "fund_portfolio") {
    const step = macro && field !== "cn_gdp" ? 1 : 3;
    const year = Number(start.slice(0, 4));
    const month = Math.ceil(Number(start.slice(4, 6)) / step) * step;
    const periodEnd = (n: number) => new Date(Date.UTC(year, n, 0)).toISOString().slice(0, 10).replaceAll("-", "");
    if (periodEnd(month) > end) return false;
    if (financial && symbol === "ALL") return !evidence && periodEnd(month + step) > end;
  }
  if (macro) return symbol === field.slice(3).toUpperCase();
  if (field === "margin") return ["SSE", "SZSE", "BSE"].includes(symbol);
  if (field === "moneyflow_hsgt") return symbol === "HSGT";
  if (financial || Object.hasOwn(stockFlowLabels, field) || ["daily", "daily_basic", "adj_factor"].includes(field)) return stockCode.test(symbol);
  if (field.startsWith("index_")) return /^[0-9A-Z]{6,12}\.(SH|SZ|CSI)$/.test(symbol);
  const otc = /^\d{6}\.OF$/.test(symbol);
  if (field === "fund_filing") return symbol === "ALL" || /^[一-鿿]{2,12}$/.test(symbol);
  if (field === "fund_peer" || field === "fund_benchmark") {
    return (field === "fund_benchmark" && symbol === "ALL") || /^\d{6}\.(OF|SH|SZ)$/.test(symbol);
  }
  if (field === "fund_screen") {
    if (/^场[内外]全部(?:#深度)?$/.test(symbol)) return true;
    const whole = /^([^#]+)#(?:全部|深度)$/.exec(symbol);
    const batch = /^([^#]+)#([1-9][0-9]{0,6})-([1-9][0-9]{0,6})$/.exec(symbol);
    if (batch && (+batch[3] < +batch[2] || +batch[3] - +batch[2] >= 40)) return false;
    const target = batch?.[1] ?? whole?.[1] ?? symbol;
    const selector = target.startsWith("场内") ? target.slice(2) : target;
    if (/^\d{6}\.(OF|SH|SZ)$/.test(symbol)) return true;
    const category = ["ETF", "LOF", "QDII", "股票型", "混合型", "债券型", "货币型"].find(item => selector.endsWith(item));
    const theme = category ? selector.slice(0, -category.length) : selector;
    return category && !theme ? true : /^[一-鿿]{2,12}$/.test(theme);
  }
  return /^\d{6}\.(SH|SZ)$/.test(symbol) || (otc && ["fund_nav", "fund_portfolio", "fund_div"].includes(field));
}

export interface ResearchPreparationScope {
  asset_type?: "index" | "fund" | "industry" | "macro" | "series";
  capability_id?: "sw2021_comparison" | "sw2021_breadth" | "cn_macro_release_research" | "market_series" | FundEventCapability;
  fields?: string[];
  industry_code?: string;
  as_of_date?: string;
  nav_basis?: "unit_nav";
  symbols: string[];
  start_date: string;
  end_date: string;
  use_case: "research";
  data_requirements: ResearchDataRequirements;
}

export function normalizeResearchPreparationScope(
  value: unknown, { allowIndexHistory = false, allowFundResearch = false, allowIndustryResearch = false, allowMacroResearch = false, allowSeries = false } = {},
): ResearchPreparationScope | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  const item = value as Record<string, unknown>;
  if (item.scope_version !== undefined && item.scope_version !== MARKET_SCOPE_VERSION) return null;
  if (allowSeries && item.asset_type === "series") {
    const start_date = normalizeDate(item.start_date), end_date = normalizeDate(item.end_date);
    const symbol = Array.isArray(item.symbols) && item.symbols.length === 1 && item.symbols[0];
    const field = Array.isArray(item.fields) && item.fields.length === 1 && item.fields[0];
    if (typeof symbol !== "string" || typeof field !== "string" || !start_date || !end_date || start_date > end_date
      || item.capability_id !== "market_series" || item.use_case !== "research"
      || !matchesSeries(field, symbol, start_date, end_date)) return null;
    return { asset_type: "series", capability_id: "market_series", symbols: [symbol],
      fields: [field], start_date, end_date, use_case: "research", data_requirements: {} };
  }
  if (item.asset_type !== "fund" && item.nav_basis !== undefined) return null;
  if (item.asset_type !== "industry" && (item.fields !== undefined || item.industry_code !== undefined)) return null;
  if (item.asset_type !== "fund" && item.asset_type !== "macro" && item.as_of_date !== undefined) return null;
  if (item.asset_type !== "fund" && item.asset_type !== "macro" && item.asset_type !== "industry" && item.capability_id !== undefined) return null;
  if (allowMacroResearch && item.asset_type === "macro") {
    const as_of_date = normalizeDate(item.as_of_date);
    return as_of_date && item.capability_id === "cn_macro_release_research"
      && Array.isArray(item.symbols) && item.symbols.length === 1 && item.symbols[0] === "CN_MACRO"
      && normalizeDate(item.start_date) === macro.start_date && normalizeDate(item.end_date) === macro.end_date
      && (item.data_requirements === undefined || (item.data_requirements !== null
        && typeof item.data_requirements === "object" && !Array.isArray(item.data_requirements)
        && !Object.keys(item.data_requirements).length))
      && item.use_case === "research"
      ? { asset_type: "macro", capability_id: item.capability_id, symbols: ["CN_MACRO"], as_of_date,
        start_date: macro.start_date, end_date: macro.end_date, use_case: "research", data_requirements: {} }
      : null;
  }
  const indexHistory = allowIndexHistory && item.asset_type === "index";
  const fundResearch = allowFundResearch && item.asset_type === "fund";
  const industryResearch = allowIndustryResearch && item.asset_type === "industry";
  if (item.asset_type !== undefined && !indexHistory && !fundResearch && !industryResearch) return null;
  if (!Array.isArray(item.symbols) || item.symbols.length < 1
      || item.symbols.length > MAX_RESEARCH_PREPARATION_SYMBOLS
      || item.use_case !== "research") return null;
  const symbols = [...new Set(item.symbols.map((symbol) =>
    typeof symbol === "string" ? symbol.trim().toUpperCase() : ""))];
  const acceptsSymbol = (symbol: string) => industryResearch ? symbol === "SW2021"
    : fundResearch ? fundSymbols.has(symbol)
    : indexHistory ? index_history.includes(symbol)
    : /^\d{6}\.(SH|SZ|BJ)$/.test(symbol);
  if (symbols.length !== item.symbols.length || !symbols.every(acceptsSymbol)) return null;
  const startDate = normalizeDate(item.start_date);
  const endDate = normalizeDate(item.end_date);
  if (!startDate || !endDate || dayDifference(startDate, endDate) < 0
      || (!indexHistory && !industryResearch && dayDifference(startDate, endDate) + 1 > MAX_RESEARCH_PREPARATION_DAYS)) return null;

  const rawRequirements = item.data_requirements ?? {};
  if (typeof rawRequirements !== "object" || rawRequirements === null || Array.isArray(rawRequirements)) return null;
  const requirements = rawRequirements as Record<string, unknown>;
  if (industryResearch) {
    if (symbols.length !== 1 || Object.keys(requirements).length) return null;
    const scope = {
      asset_type: "industry", symbols, start_date: startDate, end_date: endDate,
      use_case: "research", data_requirements: {},
    } as const;
    if (item.capability_id === "sw2021_comparison") {
      const fields = normalizeFieldList(item.fields, SW2021_FIELDS);
      return item.industry_code === undefined && Array.isArray(item.fields) && fields?.length
        && fields.length === item.fields.length ? { ...scope, capability_id: item.capability_id, fields } : null;
    }
    if (item.capability_id !== "sw2021_breadth" || item.fields !== undefined) return null;
    if (item.industry_code === undefined) return { ...scope, capability_id: item.capability_id };
    return typeof item.industry_code === "string" && /^\d{6}\.SI$/.test(item.industry_code)
      ? { ...scope, capability_id: item.capability_id, industry_code: item.industry_code } : null;
  }
  if (fundResearch) {
    if (symbols.length !== 1 || Object.keys(requirements).length || dayDifference(startDate, endDate) >= 60) return null;
    const scope = {
      asset_type: "fund", symbols, start_date: startDate, end_date: endDate,
      use_case: "research", data_requirements: {},
    } as const;
    if (item.capability_id !== undefined) {
      if (typeof item.capability_id !== "string" || !Object.hasOwn(FUND_EVENT_SCOPES, item.capability_id)) return null;
      const capability_id = item.capability_id as FundEventCapability;
      const event = FUND_EVENT_SCOPES[capability_id];
      if (symbols[0] !== event.symbol || startDate !== event.start_date || endDate !== event.end_date
          || item.nav_basis !== undefined) return null;
      if (capability_id === "etf_split_research") {
        return item.as_of_date === undefined ? { ...scope, capability_id } : null;
      }
      const cutoff = normalizeDate(item.as_of_date);
      return cutoff ? { ...scope, capability_id, as_of_date: cutoff } : null;
    }
    if (symbols[0] === funds.etf_price_share_research.symbol) {
      return item.as_of_date === undefined && item.nav_basis === undefined ? scope : null;
    }
    return symbols[0] === funds.fund_nav_research.symbol && normalizeDate(item.as_of_date) === endDate && item.nav_basis === "unit_nav"
      ? { ...scope, as_of_date: endDate, nav_basis: "unit_nav" }
      : null;
  }
  const indexValuation = indexHistory && Object.hasOwn(requirements, "index_valuation");
  if (indexValuation && (symbols.length !== 1 || !index_valuation.includes(symbols[0]))) return null;
  if (indexHistory && (indexValuation
    ? Object.keys(requirements).some((key) => key !== "index_valuation")
    : Object.keys(requirements).length > 0)) return null;
  if (Object.keys(requirements).some((key) => !["daily_basic", "fundamentals", ...(indexHistory ? ["index_valuation"] : [])].includes(key))) return null;
  const dailyBasic = normalizeFieldList(requirements.daily_basic, VALUATION_FIELDS.map((field) => field.value));
  const fundamentals = normalizeFieldList(requirements.fundamentals, FINANCIAL_FIELDS.map((field) => field.value));
  const indexValuationFields = normalizeFieldList(requirements.index_valuation, INDEX_VALUATION_FIELDS);
  if (dailyBasic === null || fundamentals === null || indexValuationFields === null
      || indexValuation && (indexValuationFields.length < 1
        || !Array.isArray(requirements.index_valuation)
        || requirements.index_valuation.length !== indexValuationFields.length)) return null;
  return {
    ...(indexHistory ? { asset_type: "index" as const } : {}),
    symbols,
    start_date: startDate,
    end_date: endDate,
    use_case: "research",
    data_requirements: {
      ...(dailyBasic.length ? { daily_basic: dailyBasic } : {}),
      ...(fundamentals.length ? { fundamentals } : {}),
      ...(indexValuation && indexValuationFields.length ? { index_valuation: indexValuationFields } : {}),
    },
  };
}

export function buildResearchPreparationHandoffUrl(
  scope: ResearchPreparationScope,
  origin = typeof window === "undefined" ? "http://localhost" : window.location.origin,
): string {
  const query = new URLSearchParams({ researchPreparation: JSON.stringify(scope) });
  return `${origin}/settings/system/data?${query.toString()}`;
}

export function researchPreparationScopeFromHandoffQuery(value: unknown): ResearchPreparationScope | null {
  if (typeof value !== "string" || value.length > 5000) return null;
  try {
    return normalizeResearchPreparationScope(JSON.parse(value));
  } catch {
    return null;
  }
}

export function formatResearchPreparationDate(value: string): string {
  const date = normalizeDate(value);
  return date ? `${date.slice(0, 4)}-${date.slice(4, 6)}-${date.slice(6, 8)}` : value;
}

function normalizeFieldList(value: unknown, allowed: readonly string[]): string[] | null {
  if (value === undefined) return [];
  if (!Array.isArray(value) || value.length > 12
      || value.some((field) => typeof field !== "string" || !allowed.includes(field))) return null;
  return [...new Set(value as string[])];
}

function normalizeDate(value: unknown): string | null {
  if (typeof value !== "string" || !/^(?:\d{8}|\d{4}-\d{2}-\d{2})$/.test(value)) return null;
  const compact = value.replaceAll("-", "");
  const year = Number(compact.slice(0, 4));
  const month = Number(compact.slice(4, 6));
  const day = Number(compact.slice(6, 8));
  const date = new Date(Date.UTC(year, month - 1, day));
  return date.getUTCFullYear() === year && date.getUTCMonth() === month - 1 && date.getUTCDate() === day
    ? compact : null;
}

function dayDifference(start: string, end: string): number {
  const toUtc = (date: string) => Date.UTC(Number(date.slice(0, 4)), Number(date.slice(4, 6)) - 1, Number(date.slice(6, 8)));
  return Math.floor((toUtc(end) - toUtc(start)) / 86_400_000);
}
