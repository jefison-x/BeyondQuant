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

const FUND_EVENT_SCOPES = {
  fund_holdings_research: { symbol: "512480.SH", start: "20241231", end: "20241231", label: "基金持仓披露" },
  fund_dividend_research: { symbol: "510880.SH", start: "20260116", end: "20260116", label: "基金现金分红" },
  etf_split_research: { symbol: "512480.SH", start: "20260629", end: "20260708", label: "ETF 份额拆分" },
} as const;

export type FundEventCapability = keyof typeof FUND_EVENT_SCOPES;

export function fundEventLabel(capability: string | undefined) {
  return capability && Object.hasOwn(FUND_EVENT_SCOPES, capability)
    ? FUND_EVENT_SCOPES[capability as FundEventCapability].label : undefined;
}

export interface ResearchPreparationScope {
  asset_type?: "index" | "fund" | "industry" | "macro";
  capability_id?: "sw2021_comparison" | "sw2021_breadth" | "cn_macro_release_research" | FundEventCapability;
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
  value: unknown, { allowIndexHistory = false, allowFundResearch = false, allowIndustryResearch = false, allowMacroResearch = false } = {},
): ResearchPreparationScope | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  const item = value as Record<string, unknown>;
  if (allowMacroResearch && item.asset_type === "macro") {
    const as_of_date = normalizeDate(item.as_of_date);
    return as_of_date && item.capability_id === "cn_macro_release_research"
      && Array.isArray(item.symbols) && item.symbols.length === 1 && item.symbols[0] === "CN_MACRO"
      && normalizeDate(item.start_date) === "20241231" && normalizeDate(item.end_date) === "20260331"
      && item.use_case === "research"
      ? { asset_type: "macro", capability_id: item.capability_id, symbols: ["CN_MACRO"], as_of_date,
        start_date: "20241231", end_date: "20260331", use_case: "research", data_requirements: {} }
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
  const symbolPattern = industryResearch ? /^SW2021$/ : fundResearch ? /^(015915\.OF|512480\.SH|510880\.SH)$/ : indexHistory ? /^(000300|000905)\.SH$/ : /^\d{6}\.(SH|SZ|BJ)$/;
  if (symbols.length !== item.symbols.length || symbols.some((symbol) => !symbolPattern.test(symbol))) return null;
  const startDate = normalizeDate(item.start_date);
  const endDate = normalizeDate(item.end_date);
  if (!startDate || !endDate || dayDifference(startDate, endDate) < 0
      || (!indexHistory && dayDifference(startDate, endDate) + 1 > MAX_RESEARCH_PREPARATION_DAYS)) return null;

  const rawRequirements = item.data_requirements ?? {};
  if (typeof rawRequirements !== "object" || rawRequirements === null || Array.isArray(rawRequirements)) return null;
  const requirements = rawRequirements as Record<string, unknown>;
  if (industryResearch) {
    if (symbols.length !== 1 || Object.keys(requirements).length || dayDifference(startDate, endDate) >= 60) return null;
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
      if (symbols[0] !== event.symbol || startDate !== event.start || endDate !== event.end
          || item.nav_basis !== undefined) return null;
      if (capability_id === "etf_split_research") {
        return item.as_of_date === undefined ? { ...scope, capability_id } : null;
      }
      const cutoff = normalizeDate(item.as_of_date);
      return cutoff ? { ...scope, capability_id, as_of_date: cutoff } : null;
    }
    if (symbols[0] === "510880.SH") return null;
    if (symbols[0] === "512480.SH") {
      return item.as_of_date === undefined && item.nav_basis === undefined ? scope : null;
    }
    return normalizeDate(item.as_of_date) === endDate && item.nav_basis === "unit_nav"
      ? { ...scope, as_of_date: endDate, nav_basis: "unit_nav" }
      : null;
  }
  const indexValuation = indexHistory && Object.hasOwn(requirements, "index_valuation");
  if (indexValuation && (symbols.length !== 1 || symbols[0] !== "000905.SH")) return null;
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
  if (typeof value !== "string") return null;
  const compact = value.replaceAll("-", "");
  if (!/^\d{8}$/.test(compact)) return null;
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
