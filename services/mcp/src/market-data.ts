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
          backend: { status: "research_data_unavailable", http_status: response.status },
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
    return result({ service: "beyondquant-mcp", status: "ok", ...payload }, false);
  } catch {
    return result({ service: "beyondquant-mcp", status: "error",
      backend: { status: "unreachable" } }, true);
  }
}

export type MarketMacroRequest = { as_of_date: string; data_version?: string };

async function fetchPersistedResearch(
  backendUrl: string,
  path: string,
  request: MarketValuationRequest | MarketFundamentalsRequest | MarketIndexDailyRequest | MarketIndustryComparisonRequest | MarketMacroRequest,
  fetcher: Fetcher = fetch,
): Promise<ByqMarketDailyResult> {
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
      return result({ service: "beyondquant-mcp", status: "error", backend: { status, http_status: response.status } }, true);
    }
    return result({ service: "beyondquant-mcp", status: "ok", ...payload }, false);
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
  fetcher: Fetcher = fetch,
): Promise<ByqMarketDailyResult> {
  return fetchPersistedResearch(backendUrl, "/v1/data/research/index-daily", request, fetcher);
}

export function fetchByqMarketMacroReleases(backendUrl: string, request: MarketMacroRequest, fetcher: Fetcher) {
  return fetchPersistedResearch(backendUrl, "/v1/data/research/macro-releases", request, fetcher);
}

export function fetchByqMarketIndustryComparison(
  backendUrl: string, request: MarketIndustryComparisonRequest, fetcher: Fetcher = fetch,
): Promise<ByqMarketDailyResult> {
  return fetchPersistedResearch(backendUrl, "/v1/data/research/industry-comparison", request, fetcher);
}

export function fetchByqMarketFundResearch(
  backendUrl: string, request: MarketFundResearchRequest, fetcher: Fetcher = fetch,
): Promise<ByqMarketDailyResult> {
  return fetchPersistedResearch(backendUrl, "/v1/data/research/fund", request, fetcher);
}

export async function fetchByqMarketFundamentals(
  backendUrl: string,
  request: MarketFundamentalsRequest,
  fetcher: Fetcher = fetch,
): Promise<ByqMarketDailyResult> {
  return fetchPersistedResearch(backendUrl, "/v1/data/research/fundamentals", request, fetcher);
}
