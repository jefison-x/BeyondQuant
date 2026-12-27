import { preparationArgs } from "./research-preparation.js";
import { localCatalogPage, type LocalCatalogRequest } from "./local-catalog.js";
import { marketValidation } from "./market-validation.js";
import { matchesSeriesRead, type MarketSeriesRequest } from "./market-series.js";
import { qualifiedFundWindow, qualifiedScopes } from "./qualified-scopes.js";
const BACKEND_TIMEOUT_MS = 8000;

type Fetcher = (input: string, init?: RequestInit) => Promise<Response>;

export type MarketDailyRequest = {
  ts_code?: string;
  trade_date?: string;
  start_date?: string;
  end_date?: string;
};

export type MarketIndexDailyRequest = {
  symbols: string[];
  start_date: string;
  end_date: string;
  fields?: Array<"pe" | "pe_ttm" | "pb">;
  data_version?: string;
  offset?: number;
  limit?: number;
};

export type MarketIndustryComparisonRequest = {
  start_date: string;
  end_date: string;
  fields?: Array<"close" | "amount_ten_thousand_cny" | "pe" | "pb">;
  mode?: "breadth";
  industry_code?: string;
  offset?: number;
  limit?: number;
  data_version?: string;
};

export const MARKET_FUND_RESEARCH_KINDS = [
  "fund_nav_research", "etf_price_share_research", "fund_holdings_research",
  "fund_dividend_research", "etf_split_research",
] as const;

export type MarketFundResearchRequest = {
  symbol: string;
  scope_kind: typeof MARKET_FUND_RESEARCH_KINDS[number];
  start_date: string;
  end_date: string;
  as_of_date?: string;
  nav_basis?: "unit_nav" | "adj_nav";
  data_version?: string;
};

export type MarketValuationRequest = {
  symbols: string[];
  trade_date: string;
  fields: string[];
};

export type MarketFundamentalsRequest = {
  symbols: string[];
  as_of_date: string;
  fields: string[];
};

export type ByqMarketDailyResult = {
  content: Array<{ type: "text"; text: string }>;
  isError: boolean;
};

function result(payload: unknown, isError: boolean): ByqMarketDailyResult {
  return {
    content: [{ type: "text", text: JSON.stringify(payload) }],
    isError,
  };
}

export async function fetchByqMarketDaily(
  backendUrl: string,
  request: MarketDailyRequest,
  fetcher: Fetcher = fetch,
): Promise<ByqMarketDailyResult> {
  try {
    const response = await fetcher(`${backendUrl}/v1/data/research/daily`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(request),
      signal: AbortSignal.timeout(BACKEND_TIMEOUT_MS),
    });
    let payload: unknown;
    try {
      payload = await response.json();
    } catch (error) {
      return result(
        {
          service: "beyondquant-mcp",
          status: "error",
          backend: { status: "invalid_response" },
        },
        true,
      );
    }
    if (payload === null || typeof payload !== "object" || Array.isArray(payload)) {
      return result(
        {
          service: "beyondquant-mcp",
          status: "error",
          backend: { status: "invalid_response" },
        },
        true,
      );
    }
    if (!response.ok) {
      return result(
        {
          service: "beyondquant-mcp",
          status: "error",
          backend: { status: response.status === 422 ? "research_request_invalid" : "research_data_unavailable",
            http_status: response.status, ...marketValidation(response.status, payload) },
        },
        true,
      );
    }
    return result(
      {
        service: "beyondquant-mcp",
        status: "ok",
        ...payload,
      },
      false,
    );
  } catch (error) {
    return result(
      {
        service: "beyondquant-mcp",
        status: "error",
        backend: { status: "unreachable" },
      },
      true,
    );
  }
}

export async function fetchByqMarketSessionContext(
  backendUrl: string,
  fetcher: Fetcher = fetch,
): Promise<ByqMarketDailyResult> {
  try {
    const response = await fetcher(`${backendUrl}/v1/data/research/session-context`, {
      method: "GET",
      signal: AbortSignal.timeout(BACKEND_TIMEOUT_MS),
    });
    let payload: unknown;
    try {
      payload = await response.json();
    } catch {
      return result({ service: "beyondquant-mcp", status: "error", backend: { status: "invalid_response" } }, true);
    }
    if (payload === null || typeof payload !== "object" || Array.isArray(payload)) {
      return result({ service: "beyondquant-mcp", status: "error", backend: { status: "invalid_response" } }, true);
    }
    if (!response.ok) {
      return result({ service: "beyondquant-mcp", status: "error", backend: { status: "market_session_unavailable", http_status: response.status } }, true);
    }
    return result({ service: "beyondquant-mcp", status: "ok", ...payload }, false);
  } catch {
    return result({ service: "beyondquant-mcp", status: "error", backend: { status: "unreachable" } }, true);
  }
}

export async function fetchByqMarketDataCapabilities(
  backendUrl: string,
  fetcher: Fetcher = fetch,
): Promise<ByqMarketDailyResult> {
  try {
    const response = await fetcher(`${backendUrl}/v1/data-center/capabilities`, {
      method: "GET",
      signal: AbortSignal.timeout(BACKEND_TIMEOUT_MS),
    });
    let payload: unknown;
    try {
      payload = await response.json();
    } catch {
      return result({ service: "beyondquant-mcp", status: "error",
        backend: { status: "invalid_response" } }, true);
    }
    if (!response.ok) {
      return result({ service: "beyondquant-mcp", status: "error",
        backend: { status: "data_capabilities_unavailable", http_status: response.status } }, true);
    }
    if (!payload || typeof payload !== "object" || Array.isArray(payload)
        || (payload as Record<string, unknown>).schema_version !== "market-data-capabilities.v1"
        || !Array.isArray((payload as Record<string, unknown>).datasets)
        || typeof (payload as Record<string, unknown>).provider_access_checked !== "boolean"
        || typeof (payload as Record<string, unknown>).coverage_completeness_claimed !== "boolean") {
      return result({ service: "beyondquant-mcp", status: "error",
        backend: { status: "invalid_response" } }, true);
    }
    // Keep current facts before large field lists, even when the provider
    // truncates its context. Only project registered top-level sections.
    const {schema_version, answer_guidance, asset_status, provider, provider_access_checked,
      coverage_completeness_claimed, datasets, index_uses} = payload as Record<string, unknown>;
    if (asset_status !== undefined && (!asset_status || typeof asset_status !== "object"
        || (asset_status as Record<string, unknown>).schema_version !== "market-assets.v1")) {
      return result({ service: "beyondquant-mcp", status: "error",
        backend: { status: "invalid_response" } }, true);
    }
    return result({ service: "beyondquant-mcp", status: "ok", schema_version, answer_guidance,
      asset_status, provider, provider_access_checked, coverage_completeness_claimed,
      datasets: [...(datasets as unknown[])].sort((a, b) =>
        Number((b as {id?: string})?.id === "market_series") - Number((a as {id?: string})?.id === "market_series")),
      index_uses }, false);
  } catch {
    return result({ service: "beyondquant-mcp", status: "error",
      backend: { status: "unreachable" } }, true);
  }
}

export async function fetchByqMarketLocalCatalog(
  backendUrl: string,
  catalog: LocalCatalogRequest,
  fetcher: Fetcher = fetch,
): Promise<ByqMarketDailyResult> {
  try {
    const response = await fetcher(`${backendUrl}/v1/data-center/capabilities/catalog`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ catalog }),
      signal: AbortSignal.timeout(BACKEND_TIMEOUT_MS),
    });
    if (!response.ok) {
      const status = response.status === 409 ? "catalog_version_changed"
        : response.status === 422 ? "catalog_request_invalid" : "catalog_unavailable";
      return result({ service: "beyondquant-mcp", status: "error",
        backend: { status, http_status: response.status } }, true);
    }
    const payload = await response.json().catch(() => undefined);
    const page = localCatalogPage(catalog, payload);
    return page
      ? result({ service: "beyondquant-mcp", status: "ok", ...page }, false)
      : result({ service: "beyondquant-mcp", status: "error",
        backend: { status: "invalid_response" } }, true);
  } catch {
    return result({ service: "beyondquant-mcp", status: "error",
      backend: { status: "unreachable" } }, true);
  }
}

export type MarketMacroRequest = { as_of_date: string; data_version?: string };

async function fetchPersistedResearch(
  backendUrl: string,
  path: string,
  request: MarketValuationRequest | MarketFundamentalsRequest | MarketIndexDailyRequest | MarketIndustryComparisonRequest | MarketMacroRequest | MarketFundResearchRequest | MarketSeriesRequest,
  fetcher: Fetcher = fetch, rootRunId?: string): Promise<ByqMarketDailyResult> {
  try {
    const response = await fetcher(`${backendUrl}${path}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(request),
      signal: AbortSignal.timeout(BACKEND_TIMEOUT_MS),
    });
    let payload: unknown;
    try {
      payload = await response.json();
    } catch (error) {
      return result({ service: "beyondquant-mcp", status: "error", backend: { status: "invalid_response" } }, true);
    }
    if (payload === null || typeof payload !== "object" || Array.isArray(payload)) {
      return result({ service: "beyondquant-mcp", status: "error", backend: { status: "invalid_response" } }, true);
    }
    if (!response.ok) {
      const status = response.status === 422 ? "research_request_invalid" : "research_data_unavailable";
      return result({ service: "beyondquant-mcp", status: "error", backend: { status, http_status: response.status, ...marketValidation(response.status, payload) } }, true);
    }
    if ("endpoint" in request) {
      const series = payload as Record<string, unknown>;
      if (!matchesSeriesRead(request, series)) {
        return result({ service: "beyondquant-mcp", status: "error",
          backend: { status: "series_scope_mismatch" } }, true);
      }
      // Make the scope, pinned receipt and full-window analysis readable
      // before a page of detail can consume the model's output budget.
      const { endpoint, symbol, start_date, end_date, state, data_version, source,
        point_in_time_verified, checked_at, total_rows, offset, next_offset, integrity, analysis, rows } = series;
      return result({ service: "beyondquant-mcp", status: "ok", endpoint, symbol, start_date, end_date,
        preparation_args: preparationArgs(request, state, rootRunId), state, data_version, source, point_in_time_verified, checked_at, total_rows, offset, next_offset,
        ...(endpoint === "macro_local" ? { as_of_date: series.as_of_date, refresh_status: series.refresh_status,
          quality_tier:series.quality_tier, name:series.name, metric:series.metric,
          contract_version:series.contract_version, formula_version:series.formula_version,
          compare_metric:series.compare_metric, include_baseline:series.include_baseline } : {}),
        ...(series.formula_version === "finance.v2" || series.formula_version === "flow.v1" || series.formula_version === "fund.v1" ? { contract_version:series.contract_version,
          formula_version:series.formula_version } : {}),
        integrity, analysis, rows: endpoint === "macro_local" && Array.isArray(rows)
          ? rows.map(({quotes: _private, ...item}) => item) : rows }, false);
    }
    if ("scope_kind" in request && !matchesFundRead(request, payload as Record<string, unknown>)) {
      return result({ service: "beyondquant-mcp", status: "error",
        backend: { status: "fund_scope_mismatch" } }, true);
    }
    const data = payload as Record<string, unknown>;
    const preparation_args = "symbols" in request && !("start_date" in request)
      ? undefined : preparationArgs(request, data.state, rootRunId);
    return result({ service: "beyondquant-mcp", status: "ok", ...data, preparation_args }, false);
  } catch (error) {
    return result({ service: "beyondquant-mcp", status: "error", backend: { status: "unreachable" } }, true);
  }
}

export async function fetchByqMarketValuation(
  backendUrl: string,
  request: MarketValuationRequest,
  fetcher: Fetcher = fetch,
): Promise<ByqMarketDailyResult> {
  return fetchPersistedResearch(backendUrl, "/v1/data/research/valuation", request, fetcher);
}

export function fetchByqMarketIndexDaily(
  backendUrl: string,
  request: MarketIndexDailyRequest,
  fetcher: Fetcher = fetch, rootRunId?: string): Promise<ByqMarketDailyResult> {
  return fetchPersistedResearch(backendUrl, "/v1/data/research/index-daily", request, fetcher, rootRunId);
}

export function fetchByqMarketSeries(backendUrl: string, request: MarketSeriesRequest, fetcher: Fetcher, rootRunId?: string) {
  return fetchPersistedResearch(backendUrl, "/v1/data/research/series", request, fetcher, rootRunId);
}

export function fetchByqMarketMacroReleases(backendUrl: string, request: MarketMacroRequest, fetcher: Fetcher, rootRunId?: string) {
  return fetchPersistedResearch(backendUrl, "/v1/data/research/macro-releases", request, fetcher, rootRunId);
}

export function fetchByqMarketIndustryComparison(
  backendUrl: string, request: MarketIndustryComparisonRequest, fetcher: Fetcher = fetch, rootRunId?: string): Promise<ByqMarketDailyResult> {
  return fetchPersistedResearch(backendUrl, "/v1/data/research/industry-comparison", request, fetcher, rootRunId);
}

function matchesFundRead(request: MarketFundResearchRequest, payload: Record<string, unknown>): boolean {
  const {scope_kind, symbol} = request;
  const start = request.start_date.replaceAll("-", "");
  const end = request.end_date.replaceAll("-", "");
  const cutoff = request.as_of_date?.replaceAll("-", "");
  if (!qualifiedFundWindow(scope_kind, symbol, start, end)) return false;
  if (payload.scope_kind !== undefined && payload.scope_kind !== scope_kind) return false;
  if (payload.symbol !== undefined && payload.symbol !== symbol) return false;
  if (payload.as_of_date != null && payload.as_of_date !== cutoff) return false;
  if (payload.start_date !== undefined && payload.start_date !== start) return false;
  if (payload.end_date !== undefined && payload.end_date !== end) return false;

  // Status-only responses may lack identity fields. Never forward observations
  // under one of these states, even if a malformed upstream attaches them.
  if (["not_disclosed", "not_prepared", "version_changed", "calendar_changed", "fund_too_many_sessions"]
      .includes(String(payload.state))) {
    return Object.keys(payload).every(key => ["state", "scope_kind", "symbol", "start_date", "end_date",
      "as_of_date", "data_version", "snapshot_version", "verified_sessions", "max_sessions"].includes(key));
  }
  if (!["ready", "partial", "insufficient_observations"].includes(String(payload.state))
      || payload.scope_kind !== scope_kind || payload.symbol !== symbol
      || payload.start_date !== start || payload.end_date !== end || payload.as_of_date !== cutoff
      || typeof payload.data_version !== "string" || !/^[a-f0-9]{64}$/.test(payload.data_version)
      || request.data_version !== undefined && request.data_version !== payload.data_version) return false;
  if (scope_kind === "fund_nav_research" && payload.nav_basis !== (request.nav_basis ?? "unit_nav")) return false;
  if (scope_kind === "etf_price_share_research"
      && payload.benchmark_symbol !== qualifiedScopes.funds.etf_price_share_research.benchmark_symbol) return false;
  if (scope_kind === "fund_holdings_research") {
    return payload.report_period === start && typeof payload.report_announcement_date === "string"
      && !!cutoff && payload.report_announcement_date >= start && payload.report_announcement_date <= cutoff;
  }
  if (scope_kind === "fund_dividend_research") {
    return Array.isArray(payload.events) && payload.events.every(event =>
      event && event.ts_code === symbol && event.ann_date === start);
  }
  const dateField = scope_kind === "fund_nav_research" ? "nav_date" : "trade_date";
  const inWindow = (date: unknown) => typeof date === "string" && /^\d{8}$/.test(date)
    && date >= start && date <= end && (!cutoff || date <= cutoff);
  if (payload.session_dates !== undefined && (!Array.isArray(payload.session_dates)
      || !payload.session_dates.every(inWindow))) return false;
  if (payload.share_rows !== undefined && (!Array.isArray(payload.share_rows)
      || !payload.share_rows.every(row => inWindow(row?.trade_date)))) return false;
  return Array.isArray(payload.rows) && payload.rows.every(row => {
    const date = row?.[dateField];
    return inWindow(date) && (!cutoff || typeof row.ann_date === "string"
      && /^\d{8}$/.test(row.ann_date) && row.ann_date >= date && row.ann_date <= cutoff);
  });
}

export function fetchByqMarketFundResearch(
  backendUrl: string, request: MarketFundResearchRequest, fetcher: Fetcher = fetch, rootRunId?: string): Promise<ByqMarketDailyResult> {
  return fetchPersistedResearch(backendUrl, "/v1/data/research/fund", request, fetcher, rootRunId);
}

export async function fetchByqMarketFundamentals(
  backendUrl: string,
  request: MarketFundamentalsRequest,
  fetcher: Fetcher = fetch,
): Promise<ByqMarketDailyResult> {
  return fetchPersistedResearch(backendUrl, "/v1/data/research/fundamentals", request, fetcher);
}
