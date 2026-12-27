import { marketSeriesRead, validSeriesDemand } from "../src/market-series.js";
import assert from "node:assert/strict";
import { localCatalogArguments } from "../src/local-catalog.js";

import {
  fetchByqMarketDaily,
  fetchByqMarketSeries,
  fetchByqMarketFundResearch,
  fetchByqMarketIndexDaily,
  fetchByqMarketFundamentals,
  fetchByqMarketSessionContext,
  fetchByqMarketDataCapabilities,
  fetchByqMarketLocalCatalog,
  fetchByqMarketValuation,
} from "../src/market-data.js";

const capabilities = await fetchByqMarketDataCapabilities("http://backend:8000", async (url, init) => {
  assert.equal(url, "http://backend:8000/v1/data-center/capabilities");
  assert.equal(init?.method, "GET");
  assert.equal(init?.body, undefined);
  return Response.json({ schema_version: "market-data-capabilities.v1", datasets: [{ id: "index_daily" }],
    asset_status: { schema_version: "market-assets.v1", stock_basic: { total: 7 }, fund_basic: { total: 5, listed: 3, otc: 2 }, recent_syncs: [], interfaces: [] },
    answer_guidance: "未配置", provider_access_checked: false, coverage_completeness_claimed: false });
});
assert.equal(capabilities.isError, false);
assert.ok(capabilities.content[0].text.indexOf("asset_status") > 0);
assert.ok(capabilities.content[0].text.indexOf("asset_status") < capabilities.content[0].text.indexOf("datasets"));
assert.equal(JSON.parse(capabilities.content[0].text).asset_status.stock_basic.total, 7);
assert.equal(JSON.parse(capabilities.content[0].text).asset_status.fund_basic.listed, 3);
assert.ok(capabilities.content[0].text.indexOf("answer_guidance") < capabilities.content[0].text.indexOf("datasets"));
assert.equal(JSON.parse(capabilities.content[0].text).datasets[0].id, "index_daily");
const futureAssets = await fetchByqMarketDataCapabilities("http://backend:8000",
  async () => Response.json({schema_version: "market-data-capabilities.v1", datasets: [],
    provider_access_checked: false, coverage_completeness_claimed: false,
    asset_status: {schema_version: "market-assets.v2"}}));
assert.equal(futureAssets.isError, true);
const invalidCapabilities = await fetchByqMarketDataCapabilities("http://backend:8000",
  async () => Response.json({ schema_version: "unexpected", datasets: [] }));
assert.equal(invalidCapabilities.isError, true);
const unsafeCapabilities = await fetchByqMarketDataCapabilities("http://backend:8000",
  async () => Response.json({ schema_version: "market-data-capabilities.v1", datasets: [],
    provider_access_checked: "unknown", coverage_completeness_claimed: false }));
assert.equal(unsafeCapabilities.isError, true);
const malformedCapabilities = await fetchByqMarketDataCapabilities("http://backend:8000",
  async () => new Response("not-json"));
assert.equal(JSON.parse(malformedCapabilities.content[0].text).backend.status, "invalid_response");

const catalogVersion = "a".repeat(64);
const catalog = { dataset: "funds", name_contains: "医药", market: "E", category: "LOF", exchange: "SZ",
  limit: 1, offset: 1, version: catalogVersion } as const;
assert.equal(localCatalogArguments.safeParse({ catalog }).success, true);
assert.equal(localCatalogArguments.safeParse({}).success, true);
assert.equal(localCatalogArguments.safeParse({ catalog: { dataset: "funds", q: "𠮷".repeat(128) } }).success, true);
for (const change of [{ dataset: "other" }, { q: "𠮷".repeat(129) }, { q: " " }, { category: null },
    { q: "fund\nname" }, { name_contains: " " }, { name_contains: "汉".repeat(129) }, { limit: "1" }, { limit: 0 }, { limit: 101 }, { offset: -1 }, { offset: 2147483648 },
    { version: undefined }, { version: "A".repeat(64) }, { workspace_id: "workspace_other" }]) {
  assert.equal(localCatalogArguments.safeParse({ catalog: { ...catalog, ...change } }).success, false);
}
assert.equal(localCatalogArguments.safeParse({ catalog: null }).success, false);
assert.equal(localCatalogArguments.safeParse({ catalog: { dataset: "funds" }, token: "ignored" }).success, false);
const catalogPage = { schema_version: "local-catalog.v1", dataset: "funds", version: catalogVersion,
  total: 2, limit: 1, offset: 1, next_offset: null,
  items: [{ code: "160000.SZ", name: "本地基金", market: "E", status: "L", category: ["LOF"], exchange: "SZ" }],
  counts: { market: { E: 2 }, status: { L: 2 }, category: { LOF: 2 }, exchange: { SZ: 2 } },
  provenance: { source: "tushare", endpoint: "fund_basic", source_version: null, observed_at: null },
  coverage: { status: "observed", scope: "shared", inventory_total: 10 } };
const dated = { ...catalog, eligible_on: "20210101" };
assert.equal(localCatalogArguments.safeParse({catalog: dated}).success, true);
for (const extra of [{status:"L"}, {dataset:"industries"}, {eligible_on:"20210229"}, {eligible_on:"29990101"}]) {
  assert.equal(localCatalogArguments.safeParse({catalog: {...dated,...extra}}).success, false);
}
const lifecycle = { eligible_on: dated.eligible_on, matched_before: 4, excluded: {not_started:2},
  basis:"current_directory_dates", historical_inventory_verified:false, observation_digest:null };
for (const [info, invalid] of [[lifecycle,false], [undefined,true], [{...lifecycle,matched_before:3},true],
  [{...lifecycle,eligible_on:"20220101"},true]] as const) {
  const result = await fetchByqMarketLocalCatalog("http://backend",dated,async () =>
    Response.json({...catalogPage,coverage:{...catalogPage.coverage,lifecycle:info}}));
  assert.equal(result.isError,invalid);
}
const localCatalog = await fetchByqMarketLocalCatalog("http://backend:8000", catalog, async (url, init) => {
  assert.equal(url, "http://backend:8000/v1/data-center/capabilities/catalog");
  assert.equal(init?.method, "POST");
  assert.deepEqual(JSON.parse(String(init?.body)), { catalog });
  return Response.json({ ...catalogPage, service: "injected", status: "injected",
    items: [{ ...catalogPage.items[0], private_field: "ignore" }] });
});
assert.equal(localCatalog.isError, false);
assert.deepEqual(JSON.parse(localCatalog.content[0].text), { ...catalogPage, service: "beyondquant-mcp",
  status: "ok", status_labels: { L: "存续", I: "发行中", D: "到期或终止" } });
for (const change of [{ dataset: "stocks" }, { version: "b".repeat(64) }, { limit: 2 }, { offset: 0 },
    { next_offset: 2 }, { items: [] }, { counts: { market: { E: -1 } } }]) {
  const invalidPage = await fetchByqMarketLocalCatalog("http://backend", catalog,
    async () => Response.json({ ...catalogPage, ...change }));
  assert.equal(invalidPage.isError, true);
  assert.equal(JSON.parse(invalidPage.content[0].text).backend.status, "invalid_response");
}
const fundDetail = await fetchByqMarketLocalCatalog("http://backend", { dataset: "funds", q: "160000.SZ" },
  async () => Response.json({ ...catalogPage, total: 1, limit: 20, offset: 0,
    counts: { market: { E: 1 }, status: { L: 1 }, category: { LOF: 1 }, exchange: { SZ: 1 } },
    items: [{ ...catalogPage.items[0], managers: [{
      ts_code: "160000.SZ", name: null, ann_date: "2020-01-01", begin_date: null,
      end_date: null, date_conflict: false,
    }] }] }));
assert.equal(fundDetail.isError, false);
assert.equal(JSON.parse(fundDetail.content[0].text).items[0].managers[0].name, null);
const stalePage = await fetchByqMarketLocalCatalog("http://backend", catalog,
  async () => Response.json({ detail: "private backend context" }, { status: 409 }));
assert.equal(stalePage.isError, true);
assert.deepEqual(JSON.parse(stalePage.content[0].text).backend,
  { status: "catalog_version_changed", http_status: 409 });

const fundRequest = { scope_kind: "fund_nav_research", symbol: "015915.OF",
  start_date: "2026-01-01", end_date: "2026-01-08", as_of_date: "2026-01-08",
  data_version: "a".repeat(64) } as const;
const fundResult = { ...fundRequest, state: "ready", nav_basis: "unit_nav",
  start_date: "20260101", end_date: "20260108", as_of_date: "20260108", rows: [{nav_date:"20260102", ann_date:"20260103"}] };
const fundRead = (patch: Record<string,unknown>) => fetchByqMarketFundResearch("http://backend",fundRequest,
  async () => Response.json({...fundResult,...patch}));
assert.equal((await fundRead({})).isError, false);
for (const patch of [{ symbol:"510880.SH" }, { end_date:"20260107" }, { as_of_date:"20260109" },
    { scope_kind:"fund_dividend_research" }, { nav_basis:"adj_nav" }, { data_version:"b".repeat(64) },
    {rows:[{nav_date:"20260102", ann_date:"20260109"}]}, {state:"not_prepared"}, {rows:[{nav_date:"20260110"}]}]) {
  const bad = await fundRead(patch);
  assert.equal(bad.isError,true);
  assert.doesNotMatch(bad.content[0].text, /nav_date|510880/);
}

const indexScope = { symbols: ["000300.SH"], start_date: "2016-11-25", end_date: "2026-11-24",
  data_version: "a".repeat(64), offset: 50, limit: 25 };
const verifiedSummaryMarkdown = "| 指数 | 区间涨跌幅 |\n| --- | ---: |\n| 沪深300 | +12.57% |";
const indexHistory = await fetchByqMarketIndexDaily("http://backend:8000", indexScope, async (url, init) => {
  assert.equal(url, "http://backend:8000/v1/data/research/index-daily");
  assert.equal(init?.method, "POST");
  assert.deepEqual(JSON.parse(String(init?.body)), indexScope);
  return Response.json({ state: "ready", rows: [{ ts_code: "000300.SH" }], data_version: indexScope.data_version,
    verified_summary_markdown: verifiedSummaryMarkdown });
});
assert.equal(indexHistory.isError, false);
const indexHistoryPayload = JSON.parse(indexHistory.content[0].text);
assert.equal(indexHistoryPayload.data_version, indexScope.data_version);
assert.equal(indexHistoryPayload.verified_summary_markdown, verifiedSummaryMarkdown);

const indexValuationRequest = {
  symbols: ["000905.SH"], start_date: "2021-11-29", end_date: "2026-11-24",
  fields: ["pe_ttm", "pb", "pe"] as Array<"pe" | "pe_ttm" | "pb">,
  offset: 25, limit: 50,
};
const indexValuationSummary = [
  "| PE | 12.0000 | 2026-11-24 | 2/2 | 100.00% |",
  "与最新值相同的样本计入分子。",
  "[Tushare 字段说明](https://tushare.pro/document/2?doc_id=128)",
].join("\n");
const indexValuation = await fetchByqMarketIndexDaily("http://backend:8000", indexValuationRequest, async (url, init) => {
  assert.equal(url, "http://backend:8000/v1/data/research/index-daily");
  assert.deepEqual(JSON.parse(String(init?.body)), indexValuationRequest,
    "the MCP forwards the selected valuation fields and existing paging arguments unchanged");
  return Response.json({ state: "ready", rows: [{ trade_date: "20211129", pe: 11, pe_ttm: 12, pb: 1 }],
    data_version: "b".repeat(64), verified_summary_markdown: indexValuationSummary });
});
assert.equal(indexValuation.isError, false);
assert.equal(JSON.parse(indexValuation.content[0].text).verified_summary_markdown, indexValuationSummary);
assert.equal(JSON.parse(indexValuation.content[0].text).data_version, "b".repeat(64));

const sessionContext = await fetchByqMarketSessionContext(
  "http://backend:8000",
  async (url, init) => {
    assert.equal(url, "http://backend:8000/v1/data/research/session-context");
    assert.equal(init?.method, "GET");
    assert.equal(init?.body, undefined);
    return new Response(JSON.stringify({
      schema_version: "market-session-context.v1",
      exchange: "SSE",
      timezone: "Asia/Shanghai",
      current_date: "20260828",
      current_session: { state: "open", calendar_verified: true },
      latest_complete_session: { trade_date: "20260827", row_count: 5200 },
      source: "persisted_byq",
      live_provider_called: false,
    }), { status: 200 });
  },
);
assert.equal(sessionContext.isError, false);
assert.match(sessionContext.content[0].text, /market-session-context\.v1/);
assert.match(sessionContext.content[0].text, /20260827/);
assert.doesNotMatch(sessionContext.content[0].text, /dataset_sha256|worker|job_id/);

const success = await fetchByqMarketDaily(
  "http://backend:8000",
  { ts_code: "000001.SZ", start_date: "20240102", end_date: "20240103" },
  async (url, init) => {
    assert.equal(url, "http://backend:8000/v1/data/research/daily");
    assert.equal(init?.method, "POST");
    assert.deepEqual(JSON.parse(String(init?.body)), {
      ts_code: "000001.SZ", start_date: "20240102", end_date: "20240103",
    });
    assert.ok(init?.signal);
    assert.doesNotMatch(url, /token/i);
    return new Response(
      JSON.stringify({
        data: [
          {
            ts_code: "000001.SZ",
            trade_date: "20240103",
            close: 10.1,
          },
        ],
        provenance: {
          provider: "tushare",
          source: "persisted_byq",
          endpoint: "durable_daily",
          latest_trade_date: "20240103",
          live_provider_called: false,
          row_count: 1,
        },
        coverage: { usable: true, requested_sessions: ["20240102", "20240103"], missing: [] },
        evidence_scope: {
          requested_start_date: "20240102", requested_end_date: "20240103",
          outside_requested_range_checked: false,
        },
      }),
      { status: 200 },
    );
  },
);
assert.equal(success.isError, false);
assert.deepEqual(JSON.parse(success.content[0].text).evidence_scope, {
  requested_start_date: "20240102", requested_end_date: "20240103",
  outside_requested_range_checked: false,
});
assert.match(success.content[0].text, /persisted_byq/);
assert.match(success.content[0].text, /live_provider_called/);

const unavailable = await fetchByqMarketDaily(
  "http://backend:8000",
  { trade_date: "20240103" },
  async () => new Response(JSON.stringify({ detail: "provider token must not cross MCP" }), { status: 503 }),
);
assert.equal(unavailable.isError, true);
assert.match(unavailable.content[0].text, /research_data_unavailable/);
assert.doesNotMatch(unavailable.content[0].text, /provider token/);

const valuation = await fetchByqMarketValuation(
  "http://backend:8000",
  { symbols: ["000001.SZ"], trade_date: "20260825", fields: ["pe_ttm", "pb", "dv_ttm"] },
  async (url, init) => {
    assert.equal(url, "http://backend:8000/v1/data/research/valuation");
    assert.equal(init?.method, "POST");
    assert.deepEqual(JSON.parse(String(init?.body)), {
      symbols: ["000001.SZ"], trade_date: "20260825", fields: ["pe_ttm", "pb", "dv_ttm"],
    });
    return new Response(JSON.stringify({
      schema_version: "market-valuation-research.v1",
      trade_date: "20260825",
      rows: [{ symbol: "000001.SZ", values: { pe_ttm: 6.5, pb: 0.7, dv_ttm: 4.5 } }],
      coverage: { usable: true, missing_symbols: [] },
      evidence_scope: { selection: "requested_symbols_and_fields", all_market_field_completeness_verified: false },
      field_semantics: { dv_ttm: { calculation_basis: "unverified", implemented_distributions: "unverified" } },
    }), { status: 200 });
  },
);
assert.equal(valuation.isError, false);
assert.match(valuation.content[0].text, /market-valuation-research\.v1/);

assert.equal(JSON.parse(valuation.content[0].text).evidence_scope.all_market_field_completeness_verified, false);
assert.equal(JSON.parse(valuation.content[0].text).field_semantics.dv_ttm.implemented_distributions, "unverified");

const fundamentals = await fetchByqMarketFundamentals(
  "http://backend:8000",
  { symbols: ["000001.SZ"], as_of_date: "20260825", fields: ["roe"] },
  async (url, init) => {
    assert.equal(url, "http://backend:8000/v1/data/research/fundamentals");
    assert.deepEqual(JSON.parse(String(init?.body)), {
      symbols: ["000001.SZ"], as_of_date: "20260825", fields: ["roe"],
    });
    return new Response(JSON.stringify({
      schema_version: "market-fundamentals-research.v1",
      as_of_date: "20260825",
      rows: [{
        symbol: "000001.SZ", report_period: "20250331",
        announcement_date: "20250430", effective_date: "20250501", values: { roe: 8 },
      }],
      coverage: { usable: true, missing: [] },
      evidence_scope: { historical_report_series_returned: false },
      field_semantics: { roe: { annualization: "unverified", comparability_to_reported_roae: "unverified" } },
    }), { status: 200 });
  },
);
assert.equal(fundamentals.isError, false);
assert.equal(JSON.parse(fundamentals.content[0].text).rows[0].values.roe, 8);
assert.deepEqual(JSON.parse(fundamentals.content[0].text).field_semantics, {
  roe: { annualization: "unverified", comparability_to_reported_roae: "unverified" },
});
assert.equal(JSON.parse(fundamentals.content[0].text).evidence_scope.historical_report_series_returned, false);
assert.match(fundamentals.content[0].text, /announcement_date/);

const safeFailure = await fetchByqMarketFundamentals(
  "http://backend:8000",
  { symbols: ["000001.SZ"], as_of_date: "20260825", fields: ["roe"] },
  async () => new Response(JSON.stringify({ detail: "secret=/tmp/provider-token" }), { status: 422 }),
);
assert.equal(safeFailure.isError, true);
assert.match(safeFailure.content[0].text, /research_request_invalid/);
assert.doesNotMatch(safeFailure.content[0].text, /provider-token|\/tmp/);

console.log("Market data MCP translation PASS: session context, durable daily/valuation/fundamentals, safe failures");

const seriesInput = { endpoint: "fund_nav", symbol: "000001.OF", start_date: "20250201", end_date: "20250228" } as const;
const version3 = "3".repeat(64);
const integrity = { status: "complete", segment_count: 1, missing_count: 0, dates_sha256: "f".repeat(64) };
const seriesReady = { ...seriesInput, integrity, analysis: { count: 1 }, state: "ready", offset: 0, total_rows: 1, next_offset: null, rows: [{ ts_code: seriesInput.symbol }], data_version: version3 };
for (const [change, expected] of [
  [{}, true], [{ endpoint: "fund_daily" }, false], [{ end_date: "20250229" }, false],
  [{ offset: 40 }, false], [{ offset: 40, data_version: version3 }, true],
  [{ end_date: "20250501" }, true],
  [{ start_date: "20260101" }, false],
  [{ start_date: "00000101" }, false],
  [{ offset: 10000, data_version: version3 }, true], [{ offset: 10000 }, false],
  [{ offset: Number.MAX_SAFE_INTEGER + 1, data_version: version3 }, false], [{ symbol: "000922.CSI", endpoint: "index_daily" }, true],
  [{ endpoint: "cn_pmi", symbol: "CPI" }, false],
  [{ endpoint: "daily", symbol: "510300.SH" }, false],
  [{ endpoint: "daily", symbol: "600519.SH" }, true], [{ endpoint: "daily", symbol: "ALL" }, false],
  [{ endpoint: "income", symbol: "ALL", end_date: "20250331", screen: {field: "revenue", min: 0} }, true],
  [{ endpoint: "income", symbol: "ALL", end_date: "20250630" }, false],
  [{ endpoint: "income", symbol: "ALL", end_date: "20250331", screen: {field: "revenue", limit: 21} }, false],
  [{ endpoint: "cn_gdp", symbol: "GDP" }, false],
  [{ endpoint: "fund_portfolio", symbol: "510300.SH", end_date: "20250331" }, true],
  [{ endpoint: "cn_cpi", symbol: "CPI", end_date: "20251231" }, true],
] as const) assert.equal(marketSeriesRead.safeParse({ ...seriesInput, ...change }).success, expected);
for (const [change, expectedError] of [
  [{ integrity: { ...integrity, status: "partial", missing_count: 2 } }, false],
  [{ integrity: { ...integrity, status: "observed_only", missing_count: null } }, false],
  [{ integrity: { ...integrity, missing_count: 1 } }, true],
  [{ integrity: { ...integrity, segment_count: 0 } }, true],
  [{ integrity: { ...integrity, status: "unknown" } }, true],
  [{ analysis: [] }, true], [{ analysis: { count: 2 } }, true],
  [{}, false], [{ state: "empty", rows: [], data_version: null }, false],
  [{ state: "not_prepared", rows: [], data_version: null }, false],
  [{ offset: 40 }, true], [{ next_offset: 40 }, true], [{ total_rows: 2 }, true],
  [{ symbol: "000002.OF" }, true], [{ rows: [{ ts_code: "000002.OF" }] }, true],
  [{ start_date: "20250202" }, true], [{ data_version: "4".repeat(64) }, true],
  [{ endpoint: "fund_daily" }, true], [{ rows: [] }, true], [{ state: "empty" }, true],
] as const) {
  const result = await fetchByqMarketSeries("http://backend", { ...seriesInput, data_version: version3 },
    async (url, init) => {
      assert.equal(url, "http://backend/v1/data/research/series");
      assert.equal(init?.method, "POST");
      return Response.json({ ...seriesReady, ...change });
    });
  assert.equal(result.isError, expectedError);
}

for (const [endpoint, symbol] of [
  ["fund_daily", "159915.SZ"], ["index_daily", "000852.SH"], ["cn_cpi", "CPI"],
  ["cn_gdp", "GDP"], ["fund_portfolio", "510300.SH"],
] as const) {
  const dates = { start_date: "20200101", end_date: "20241231" };
  assert.ok(marketSeriesRead.safeParse({ ...dates, endpoint, symbol }).success);
  assert.ok(validSeriesDemand({ ...dates, symbols: [symbol], fields: [endpoint], capability_id: "market_series" }));
}

const longRequest = { ...seriesInput, start_date: "20200101", offset: 10000, data_version: version3 };
const longResult = await fetchByqMarketSeries("http://backend", longRequest, async () => Response.json({
  ...seriesReady, ...longRequest, rows: Array.from({length:40}, () => ({ts_code: seriesInput.symbol})),
  total_rows: 10041, next_offset: 10040, integrity: { ...integrity, segment_count: 31 }, analysis: { count: 10041 },
}));
assert.equal(longResult.isError, false);
const serialized = longResult.content[0].text;
for (const key of ["analysis", "data_version", "integrity", "total_rows"]) {
  assert.ok(serialized.indexOf('"' + key + '"') > 0 && serialized.indexOf('"' + key + '"') < serialized.indexOf('"rows"'));
}

// Read and preparation must accept exactly the same instrument families.
const completed = { start_date: "20240101", end_date: "20241231" };
for (const [endpoint, symbol] of [
  ["daily", "430047.BJ"], ["daily_basic", "000333.SZ"], ["adj_factor", "601899.SH"],
  ["fina_indicator", "000333.SZ"], ["income", "000333.SZ"], ["balancesheet", "000333.SZ"], ["cashflow", "000333.SZ"],
  ["index_daily", "000922.CSI"], ["index_dailybasic", "000300.SH"],
  ["cn_gdp", "GDP"], ["cn_cpi", "CPI"], ["cn_ppi", "PPI"], ["cn_pmi", "PMI"],
  ["fund_screen", "场内全部"], ["fund_screen", "场外全部"], ["fund_screen", "场内全部#深度"],
  ["fund_screen", "场外全部#深度"], ["fund_screen", "场内医药ETF#全部"], ["fund_screen", "医药#深度"],
  ["fund_screen", "场外混合型#全部"], ["fund_screen", "场内ETF#全部"], ["fund_screen", "场内全部#全部"],
  ["fund_screen", "创新药"], ["fund_screen", "123456.OF"], ["fund_nav", "123456.OF"],
  ["fund_screen", "医药ETF"], ["fund_screen", "医药LOF"], ["fund_screen", "医药QDII"],
  ["fund_screen", "股票型"], ["fund_screen", "混合型"], ["fund_screen", "债券型"], ["fund_screen", "货币型"],
  ["fund_screen", "医药股票型"], ["fund_screen", "消费混合型"], ["fund_screen", "场内医药股票型"],
  ["fund_screen", "场内债券型"], ["fund_screen", "场内货币型"], ["fund_screen", "场内消费混合型"],
  ["fund_screen", "医".repeat(12) + "债券型"], ["fund_screen", "医".repeat(12)],
  ["fund_screen", "ETF"], ["fund_screen", "LOF"], ["fund_screen", "QDII"],
  ["fund_screen", "场内医药"], ["fund_screen", "场内医药ETF"], ["fund_screen", "场内医药LOF"],
  ["fund_screen", "场内医药QDII"], ["fund_screen", "场内ETF"], ["fund_screen", "场内LOF"],
  ["fund_screen", "场内QDII"], ["fund_screen", "510300.SH"], ["fund_screen", "159920.SZ"],
  ["fund_screen", "场内医药ETF#1-8"], ["fund_screen", "生物医药#257-296"], ["fund_screen", "股票型#9-16"],
  ["fund_portfolio", "123456.OF"], ["fund_div", "123456.OF"],
  ["fund_daily", "510300.SH"], ["fund_share", "510300.SH"], ["fund_adj", "510300.SH"],
] as const) {
  assert.ok(marketSeriesRead.safeParse({ ...completed, endpoint, symbol }).success, endpoint);
  assert.ok(validSeriesDemand({ ...completed, fields: [endpoint], symbols: [symbol], capability_id: "market_series" }));
}
for (const [endpoint, symbol] of [
  ["fund_screen", "全部"], ["fund_screen", "场内全部#1-8"], ["fund_screen", "全部#深度"],
  ["fund_screen", "场内医药ETF#1-8#深度"], ["fund_screen", "场内医#全部"], ["fund_screen", "场内#全部"],
  ["fund_screen", "场外#深度"], ["fund_screen", "123456.OF#全部"], ["fund_screen", "场内全部#深度#全部"],
  ["fund_screen", "医"], ["fund_screen", "中药\n"], ["fund_screen", "510300.SH\n"],
  ["fund_screen", "场内"], ["fund_screen", "场内医"], ["fund_screen", "场内医ETF"],
  ["fund_screen", "医股票型"], ["fund_screen", "场内医混合型"], ["fund_screen", "医".repeat(13) + "债券型"],
  ["fund_screen", "场内医药 股票型"], ["fund_nav", "股票型"],
  ["fund_screen", "场内医药etf"], ["fund_screen", "场内医药 ETF"],
  ["fund_screen", "场内医药ETFLOF"], ["fund_screen", "１２３４５６.SH"],
  ["fund_screen", "510300.BJ"], ["fund_screen", "000300.CSI"],
  ["fund_screen", "510300.SH#1-1"], ["fund_screen", "场内医药ETF#01-8"], ["fund_screen", "场内医药ETF#8-7"],
  ["fund_screen", "医股票型#1-8"], ["fund_screen", "场内医药ETF#1-41"], ["fund_screen", "生物医药#1-2\n"],
  ["fund_nav", "生物医药#1-2"],
  ["fund_nav", "场内医药ETF"], ["fund_adj", "ETF"],
  ["fund_screen", "ALL"], ["fund_screen", "任意主题长度超过十二个汉字"], ["fund_nav", "中药"],
  ["fund_div", "CPI"], ["fund_daily", "123456.OF"], ["cn_gdp", "PMI"], ["fund_portfolio", "ALL"],
] as const) {
  assert.equal(marketSeriesRead.safeParse({ ...completed, endpoint, symbol }).success, false, endpoint);
  assert.equal(validSeriesDemand({ ...completed, fields: [endpoint], symbols: [symbol], capability_id: "market_series" }), false, symbol);
}
assert.equal(marketSeriesRead.safeParse({ endpoint: "income", symbol: "ALL", ...completed,
  end_date: "20240331", screen: { field: "revenue", min: 3, max: 2 } }).success, false);
const screen = { ...completed, endpoint: "fund_screen", symbol: "创新药" } as const;
const candidates = [{ fund_code: "123456.OF", name: "示例创新药基金", manager_count: 2 }, { fund_code: "123457.OF" }];
const screenAnalysis = {count: 2, notes: ["observed only"]};
const screenResult = { ...seriesReady, ...screen, integrity: { ...integrity, status: "observed_only", missing_count: null },
  rows: candidates, total_rows: 2, analysis: screenAnalysis };
const screened = await fetchByqMarketSeries("http://backend", screen, async () => Response.json(screenResult));
assert.equal(screened.isError, false);
assert.deepEqual(JSON.parse(screened.content[0].text).rows, candidates);
assert.deepEqual(JSON.parse(screened.content[0].text).analysis, screenAnalysis);
for (const change of [
  {symbol: "大消费"}, {rows: [candidates[0], candidates[0]]}, {rows: [candidates[0], {fund_code: "123457.SH"}]},
  {rows: [candidates[0], {ts_code: "123457.OF"}]}, {rows: [candidates[0], {fund_code: "123457.OF", ts_code: "123450.OF"}]},
]) {
  assert.equal((await fetchByqMarketSeries("http://backend", screen, async () =>
    Response.json({ ...screenResult, ...change }))).isError, true);
}
const mismatchedScreen = { ...screen, symbol: "123458.OF" };
assert.equal((await fetchByqMarketSeries("http://backend", mismatchedScreen, async () =>
  Response.json({ ...screenResult, ...mismatchedScreen }))).isError, true);
const listedScreen = { ...screen, symbol: "场内创新药ETF" };
const listedCandidates = [
  { fund_code: "510300.SH", price: { count: 2, first_date: "20240102", last_date: "20241231",
    first_close: 1, last_close: 1.05, return_pct: 5 } },
  { fund_code: "159920.SZ", price: null },
];
const listedResult = { ...screenResult, ...listedScreen, rows: listedCandidates,
  integrity: { ...screenResult.integrity, catalog_version: "a".repeat(64), catalog_source: "local",
    market: "E", category: "ETF" } };
const listedScreened = await fetchByqMarketSeries("http://backend", listedScreen, async () => Response.json(listedResult));
assert.equal(listedScreened.isError, false);
assert.deepEqual(JSON.parse(listedScreened.content[0].text).rows, listedCandidates);
assert.deepEqual(JSON.parse(listedScreened.content[0].text).integrity, listedResult.integrity);
for (const change of [
  {rows: [listedCandidates[0], candidates[0]]},
  {integrity: {...listedResult.integrity, category: null}},
  {integrity: {...listedResult.integrity, market: "O"}},
  {integrity: {...listedResult.integrity, catalog_source: ["local"]}},
]) {
  assert.equal((await fetchByqMarketSeries("http://backend", listedScreen, async () =>
    Response.json({ ...listedResult, ...change }))).isError, true);
}
const universe = { ...listedScreen, symbol: "场内全部" };
const universeResult = { ...listedResult, ...universe, total_rows: 42, next_offset: 40,
  rows: Array.from({ length: 40 }, (_, n) => ({ fund_code: String(510000 + n) + ".SH", price: { return_pct: 20 - n } })),
  analysis: { count: 42, basis: "price", eligible_count: 41, excluded_count: 1,
    global_ranking: Array.from({ length: 20 }, (_, n) => ({
      fund_code: String(510000 + n) + ".SH", rank: n + 1, return_pct: 20 - n })) },
  integrity: { ...listedResult.integrity, category: null, detail_count: 42, matching_classes: 42, distinct_products: 42,
    selection_order: "global_return", full_scan: true, deep_scan: false, ranking_version: "b".repeat(64),
    batch: { explicit: true, requested_start: 1, requested_end: 42, screened_start: 1, screened_end: 42,
      next_selector: null, shortfall_reason: null } } };
const fullRead = await fetchByqMarketSeries("http://backend", universe, async () => Response.json(universeResult));
assert.equal(fullRead.isError, false);
assert.equal(JSON.parse(fullRead.content[0].text).next_offset, 40);
assert.equal((await fetchByqMarketSeries("http://backend", { ...universe, offset: 40,
  data_version: universeResult.data_version }, async () => Response.json({
    ...universeResult, rows: listedCandidates, offset: 40, next_offset: null }))).isError, false);
for (const patch of [{ full_scan: false }, { deep_scan: true }, { market: "O" }, { category: "ETF" },
    { catalog_source: "provider" }, { matching_classes: 41 }, { detail_count: 40 },
    { batch: { ...universeResult.integrity.batch, next_selector: "场内全部#43-50" } }]) {
  assert.equal((await fetchByqMarketSeries("http://backend", universe, async () => Response.json({
    ...universeResult, integrity: { ...universeResult.integrity, ...patch } }))).isError, true);
}
for (const patch of [{ count: 40 }, { basis: "nav" }, { excluded_count: 0 }, { eligible_count: 42 },
    { global_ranking: [] }, { global_ranking: universeResult.analysis.global_ranking.map(
      (r, i) => i ? r : { ...r, fund_code: "159919.SZ" }) }]) {
  assert.equal((await fetchByqMarketSeries("http://backend", universe, async () => Response.json({
    ...universeResult, analysis: { ...universeResult.analysis, ...patch } }))).isError, true);
}
const shortlisted = { ...listedScreen, symbol: "场内创新药ETF#1-8" };
const batchProof = {
  explicit: true, requested_start: 1, requested_end: 8, screened_start: 1, screened_end: 2,
  next_selector: "场内创新药ETF#3-8", shortfall_reason: "segment_budget",
};
const shortlistResult = { ...listedResult, ...shortlisted, integrity: {
  ...listedResult.integrity, detail_count: 2, matching_classes: 10, distinct_products: 10,
  selection_order: "manager_tenure", ranking_version: "b".repeat(64), batch: batchProof,
} };
const shortlistRead = await fetchByqMarketSeries("http://backend", shortlisted, async () => Response.json(shortlistResult));
assert.equal(shortlistRead.isError, false);
assert.deepEqual(JSON.parse(shortlistRead.content[0].text).integrity.batch, batchProof);
for (const batch of [
  undefined, { ...batchProof, requested_end: 7 }, { ...batchProof, screened_end: 3 },
  { ...batchProof, next_selector: "场内创新药LOF#3-8" }, { ...batchProof, shortfall_reason: "catalog_exhausted" },
]) {
  assert.equal((await fetchByqMarketSeries("http://backend", shortlisted, async () =>
    Response.json({ ...shortlistResult, integrity: { ...shortlistResult.integrity, batch } }))).isError, true);
}
const outOfRange = { ...shortlisted, symbol: "场内创新药ETF#11-18" };
const outOfRangeResult = { ...shortlistResult, ...outOfRange, total_rows: 0, rows: [], analysis: { count: 0 },
  integrity: { ...shortlistResult.integrity, detail_count: 0, batch: {
    explicit: true, requested_start: 11, requested_end: 18, screened_start: null, screened_end: null,
    next_selector: null, shortfall_reason: "catalog_exhausted",
  } },
};
assert.equal((await fetchByqMarketSeries("http://backend", outOfRange, async () =>
  Response.json(outOfRangeResult))).isError, false);
const otcCategory = { ...screen, symbol: "医药股票型" };
const otcCategoryResult = { ...screenResult, ...otcCategory,
  integrity: { ...screenResult.integrity, market: "O", category: "股票型" } };
assert.equal((await fetchByqMarketSeries("http://backend", otcCategory, async () =>
  Response.json(otcCategoryResult))).isError, false);
assert.equal((await fetchByqMarketSeries("http://backend", otcCategory, async () =>
  Response.json({ ...otcCategoryResult, integrity: { ...otcCategoryResult.integrity, category: "混合型" } }))).isError, true);
const zeroMatches = { ...listedResult, rows: [], total_rows: 0, analysis: { count: 0 },
  integrity: { ...listedResult.integrity, detail_count: 0, matching_classes: 0, distinct_products: 0 } };
const zeroRequest = { ...listedScreen, data_version: zeroMatches.data_version };
const zeroScreened = await fetchByqMarketSeries("http://backend", zeroRequest, async () => Response.json(zeroMatches));
assert.equal(zeroScreened.isError, false);
assert.deepEqual(JSON.parse(zeroScreened.content[0].text).rows, []);
assert.equal(JSON.parse(zeroScreened.content[0].text).total_rows, 0);
for (const change of [
  {next_offset: 40}, {offset: 1}, {analysis: {count: 1}}, {rows: [listedCandidates[0]]},
  {data_version: null}, {data_version: "7".repeat(64)},
  {integrity: {...zeroMatches.integrity, status: "complete", missing_count: 0}},
  {integrity: {...zeroMatches.integrity, market: undefined}},
  {integrity: {...zeroMatches.integrity, catalog_source: undefined}},
  {integrity: {...zeroMatches.integrity, catalog_version: undefined}},
  {integrity: {...zeroMatches.integrity, matching_classes: 1}},
  {integrity: {...zeroMatches.integrity, distinct_products: 1}},
  {integrity: {...zeroMatches.integrity, detail_count: 1}},
]) {
  assert.equal((await fetchByqMarketSeries("http://backend", zeroRequest, async () =>
    Response.json({ ...zeroMatches, ...change }))).isError, true);
}
assert.equal((await fetchByqMarketSeries("http://backend", seriesInput, async () =>
  Response.json({ ...zeroMatches, ...seriesInput }))).isError, true);
const listedCode = { ...screen, symbol: "159920.SZ" };
assert.equal((await fetchByqMarketSeries("http://backend", listedCode, async () =>
  Response.json({ ...screenResult, ...listedCode, rows: [listedCandidates[0]],
    total_rows: 1, analysis: { count: 1 } }))).isError, true);

const cutoff = { code: "historical_date_required", field: "end_date", latest_allowed_date: "20241231" };
for (const [detail, valid] of [
  [{ ...cutoff, message: "secret /tmp/token" }, true], [{ ...cutoff, code: "secret" }, false],
  [{ ...cutoff, field: "secret" }, false], [{ ...cutoff, latest_allowed_date: "20240231" }, false],
  [{ ...cutoff, latest_allowed_date: "secret" }, false], [null, false],
] as const) {
  const err = await fetchByqMarketSeries("http://backend", seriesInput, async () => Response.json({ detail }, { status: 422 }));
  assert.equal(err.isError, true);
  const failure = JSON.parse(err.content[0].text).backend;
  assert.equal(failure.retry_same_request, false);
  assert.doesNotMatch(err.content[0].text, /secret|token|20240231/);
  if (valid) assert.deepEqual(failure.validation, cutoff);
  else assert.equal(failure.validation, undefined);
}

import { withToolGuidance } from "../src/tool-guidance.js";
const readInput = withToolGuidance("byq_market_series", marketSeriesRead)["~standard"];
const fiscal = { endpoint: "fina_indicator", symbol: "ALL", start_date: "2021-12-31", end_date: "20211231" };
assert.deepEqual((await readInput.validate(fiscal)), { value: { ...fiscal, start_date: "20211231" } });
import { demandInput, preparationArgs } from "../src/research-preparation.js";
const createInput = withToolGuidance("byq_data_demand_create", demandInput)["~standard"];
const span = { start_date: "2024-02-29", end_date: "2024-03-31" };
for (const [read, expected] of [
  [{ ...span, mode: "breadth" }, { capability_id: "sw2021_breadth", symbols: ["SW2021"], industry_code: "aggregate" }],
  [{ ...span, mode: "breadth", industry_code: "801780.SI", limit: 5 }, { capability_id: "sw2021_breadth", symbols: ["SW2021"], industry_code: "801780.SI" }],
  [{ ...span, fields: ["pb", "close"] }, { capability_id: "sw2021_comparison", symbols: ["SW2021"], fields: ["pb", "close"] }],
  [{ ...span, symbols: ["000300.SH"] }, { capability_id: "index_daily", symbols: ["000300.SH"] }],
  [{ ...span, symbols: ["000905.SH"], fields: ["pe"] }, { capability_id: "index_valuation", symbols: ["000905.SH"], fields: ["pe"] }],
  [{ ...span, symbol: "015915.OF", scope_kind: "fund_nav_research", as_of_date: span.end_date },
    { capability_id: "fund_nav_research", symbols: ["015915.OF"] }],
] satisfies [Parameters<typeof preparationArgs>[0], object][]) {
  const draft = preparationArgs(read, "not_prepared");
  assert.deepEqual(draft, { ...span, ...expected, purpose: "research", scope_kind: "capability" });
  assert.equal(preparationArgs({ ...read, data_version: "a".repeat(64) }, "not_prepared"), undefined);
  assert.equal(preparationArgs(read, "not_published"), undefined);
  assert.equal(preparationArgs(read, "ready"), undefined);
  const submitted = { ...draft, idempotency_key: "same-key" };
  assert.deepEqual(await createInput.validate({ ...submitted, start_date: "20240229", end_date: "20240331" }),
    { value: submitted });
  for (const start_date of ["20230229", "2024-02-30", "2024-2-01", "2024/02/01", 20240229, "00000000", "20240401"]) {
    assert.ok((await createInput.validate({ ...submitted, start_date })).issues?.length);
  }
}
for (const [endpoint, symbol] of [["daily", "000001.SZ"], ["fund_screen", "场内全部"],
  ["fund_nav", "015915.OF"], ["cn_gdp", "GDP"], ["index_daily", "000300.SH"]]) {
  const read = marketSeriesRead.parse({ endpoint, symbol, start_date: "20240229", end_date: "20240331" });
  const args = preparationArgs(read, "not_prepared");
  assert.deepEqual(args, { purpose: "research", scope_kind: "capability", capability_id: "market_series",
    symbols: [symbol], fields: [endpoint], start_date: read.start_date, end_date: read.end_date });
  assert.equal(preparationArgs(read, "empty"), undefined);
  assert.equal(preparationArgs({ ...read, data_version: "b".repeat(64) }, "not_prepared"), undefined);
}
assert.deepEqual(preparationArgs({ as_of_date: span.end_date }, "not_prepared"),
  { purpose: "research", scope_kind: "capability", capability_id: "cn_macro_release_research",
    symbols: ["CN_MACRO"], as_of_date: span.end_date });
assert.equal(preparationArgs({ ...span, symbol: "015915.OF", scope_kind: "fund_nav_research",
  as_of_date: span.end_date, nav_basis: "adj_nav" }, "not_prepared"), undefined);
const catalogInput = withToolGuidance("byq_market_data_capabilities", localCatalogArguments)["~standard"];
assert.deepEqual(await catalogInput.validate({ catalog: { dataset: "stocks", eligible_on: "2024-02-29" } }),
  await catalogInput.validate({ catalog: { dataset: "stocks", eligible_on: "20240229" } }));
const allFunds = marketSeriesRead.parse({ endpoint: "fund_screen", symbol: "场内全部",
  start_date: "20261201", end_date: "20261224" });
const first = preparationArgs(allFunds, "not_prepared", "root-one");
assert.ok(first && "idempotency_key" in first && typeof first.idempotency_key === "string");
assert.match(first.idempotency_key, /^research-[a-f0-9]{32}$/);
assert.deepEqual(await createInput.validate(first), { value: first });
assert.deepEqual(first, preparationArgs(allFunds, "not_prepared", "root-one"));
for (const changed of [preparationArgs(allFunds, "not_prepared", "root-two"),
  preparationArgs({ ...allFunds, symbol: "场外全部" }, "not_prepared", "root-one")]) {
  assert.ok(changed && "idempotency_key" in changed && changed.idempotency_key !== first.idempotency_key);
}
assert.ok((await createInput.validate({ ...first, idempotency_key: "demand:场内全部" })).issues?.length);

{
  const { matchesSeriesRead } = await import("../src/market-series.js");
  const query = {endpoint: "macro_local", symbol: "NBS_GDP", start_date: "20240101",
    end_date: "20241231", as_of_date: "20250119"} as const;
  const sample = {version: "a".repeat(64), published_at: "2025-01-18T09:30:00+08:00"};
  const read = {...query, state:"ready", point_in_time_verified:true, offset:0, next_offset:null,
    analysis:{count:2}, integrity:{status:"complete", missing_count:0, segment_count:1},
    data_version:"b".repeat(64), rows:[sample,sample], total_rows:2};
  assert.ok(matchesSeriesRead(query,read));
  for (const invalid of [{point_in_time_verified:false}, {as_of_date:"20250120"},
    {rows:[sample,{...sample,version:"c".repeat(64)}]},
    {rows:[sample,{...sample,published_at:"2025-01-20T09:30:00+08:00"}]}]) {
    assert.equal(matchesSeriesRead(query,{...read,...invalid}),false);
  }
  const activity = {...query, symbol:"ACTIVITY"};
  assert.ok(matchesSeriesRead(activity,{...read, symbol:"ACTIVITY", rows:[sample,{published_at:"2025-01-17"}]}));
  assert.equal(marketSeriesRead.safeParse({...query,symbol:"PMI"}).success,false);
  assert.equal(marketSeriesRead.safeParse({...query,compare_version:"c".repeat(64)}).success,false);
}

{
  const { matchesSeriesRead } = await import("../src/market-series.js");
  const req = {endpoint:"macro_local", symbol:"DR007", start_date:"20261119", end_date:"20261120",
    metric:"weight", compare_version:"a".repeat(64), compare_metric:"weight"} as const;
  const row = {period_end:"20261120", weight:1.3639};
  const left = {symbol:req.symbol,start_date:req.start_date,end_date:req.end_date,data_version:"b".repeat(64)};
  const right = {...left,symbol:"R007",data_version:req.compare_version};
  const comparison = {state:"ready",left,right,comparison:{left_field:"weight",right_field:"weight"}};
  const selected_metric = {metric:"weight", label:"加权利率", points:[{period_end:row.period_end,value:row.weight}]};
  const read = {...req,state:"ready",point_in_time_verified:false,quality_tier:"structured",name:"资金利率",contract_version:"data-center.v2",formula_version:"macro.v2",
    offset:0,next_offset:null,analysis:{count:1,selected_metric,comparison},
    integrity:{status:"observed_only",missing_count:null,segment_count:1},data_version:left.data_version,
    rows:[row], total_rows:1};
  assert.ok(matchesSeriesRead(req,read));
  for (const change of [{contract_version:undefined},{formula_version:undefined},{metric:"close"}, {compare_metric:"amount"}, {include_baseline:true},
    {rows:[{...row,weight:99}]}, {rows:[{...row,period_end:"20261121"}]}, {contract_version:"data-center.v3"},
    {rows:[{...row,events:[{title:"untrusted"}]}]}, {formula_version:"macro.v99"},
    {analysis:{...read.analysis, selected_metric:{...selected_metric,metric:"close"}}},
    {analysis:{...read.analysis, comparison:{...comparison, right:left}}},
    {analysis:{...read.analysis, comparison:{...comparison,comparison:{left_field:"weight",right_field:"close"}}}}])
    assert.equal(matchesSeriesRead(req,{...read,...change}),false);
  for (const change of [{symbol:"DR007\n"}, {symbol:"DR007.IB"}, {symbol:"ALL"}, {symbol:"A".repeat(33)},
    {metric:"x;select"}, {metric:"WEIGHT"}, {metric:"a".repeat(49)}, {metric:undefined},
    {compare_version:undefined}, {include_baseline:true}, {endpoint:"cn_pmi",symbol:"PMI"},
    {endpoint:"index_daily",symbol:"000300.SH"}])
    assert.equal(marketSeriesRead.safeParse({...req,...change}).success,false);
  const baseline = {endpoint:"macro_local",symbol:"SOCIAL_FINANCING",metric:"stock_yoy_pct",
    start_date:"20251101", end_date:"20251130",include_baseline:true};
  assert.ok(marketSeriesRead.safeParse(baseline).success);
  for (const change of [{metric:"stk_endval"}, {include_baseline:1}, {include_baseline:false},
      {compare_version:left.data_version}])
    assert.equal(marketSeriesRead.safeParse({...baseline,...change}).success,false);
  const result = await fetchByqMarketSeries("http://backend",req,async (_,init)=>{
    assert.deepEqual(JSON.parse(String(init?.body)),req);
    return Response.json({...read,rows:[{...row,quotes:["private"]}]});
  });
  assert.equal(result.isError,false);
  const payload = JSON.parse(result.content[0].text);
  assert.equal(payload.metric,"weight");
  assert.equal(payload.quality_tier,"structured");
  assert.equal(payload.rows[0].quotes,undefined);
  const fields = {weight:"加权利率（%）"};
  const cat = await fetchByqMarketLocalCatalog("http://backend",{dataset:"macro",limit:1},async () =>
    Response.json({...catalogPage,dataset:"macro",offset:0,total:1,items:[{...catalogPage.items[0],
      symbol:"DR007",endpoint:"macro_local",fields,quality_tier:"structured"}],
      counts:{market:{},status:{},category:{},exchange:{}}}));
  assert.deepEqual(JSON.parse(cat.content[0].text).items[0].fields, fields);
}

// ADR-0150. Evidence requests and their exact preparation scope use the same
// single-stock report window. No evidence endpoint acquires ALL privileges.
{
  const { matchesSeriesRead } = await import("../src/market-series.js");
  for (const endpoint of ["disclosure_date","forecast","express","fina_audit","fina_mainbz"] as const) {
    const scope = {endpoint, symbol:"000333.SZ", start_date:"20241231", end_date:"20241231"};
    assert.ok(marketSeriesRead.safeParse(scope).success);
    assert.ok(validSeriesDemand({ ...scope, capability_id:"market_series",fields:[endpoint],symbols:[scope.symbol] }));
    for (const invalid of [{symbol:"ALL"}, {symbol:"000333.OF"}, {screen:{field:"roe"}}, {include_baseline:true},
      {start_date:"20241201",end_date:"20241230"}]) {
      assert.equal(marketSeriesRead.safeParse({...scope,...invalid}).success,false);
    }
    const draft = preparationArgs(scope,"not_prepared");
    assert.ok(draft && "fields" in draft);
    assert.deepEqual(draft.fields,[endpoint]);
    assert.equal(validSeriesDemand({ ...scope, capability_id:"market_series",fields:[endpoint],symbols:["ALL"] }),false);
    const record = {symbol:scope.symbol,ts_code:scope.symbol,end_date:scope.end_date};
    const ready = {...scope,state:"ready",integrity:{status:"observed_only",segment_count:1,missing_count:null},
      contract_version:"data-center.v2",formula_version:"finance.v2",data_version:"1".repeat(64),
      offset:0,next_offset:null,total_rows:1,analysis:{count:1},rows:[record]};
    assert.ok(matchesSeriesRead(scope,ready));
    for (const invalid of [{contract_version:undefined}, {formula_version:"macro.v2"}, {rows:[{...record,symbol:"000001.SZ"}]},
      {rows:[{...record,ts_code:"000001.SZ"}]}, {rows:[{...record,end_date:"20240930"}]}]) {
      assert.equal(matchesSeriesRead(scope,{...ready,...invalid}),false);
    }
    if (endpoint === "fina_mainbz") continue;
    const otherVersion = "2".repeat(64);
    const comparison = {state:"ready",left:{...scope,data_version:ready.data_version},
      right:{...scope,endpoint:"income",data_version:otherVersion},comparison:{financial_tables:[],formula_version:"finance.v2"}};
    const compared = {...ready,analysis:{count:1,comparison}};
    assert.ok(matchesSeriesRead({...scope,compare_version:otherVersion},compared));
    assert.equal(matchesSeriesRead({...scope,compare_version:ready.data_version},compared),false);
    assert.equal(matchesSeriesRead(scope,compared),false);
    const pinned = {...scope,data_version:ready.data_version};
    assert.ok(matchesSeriesRead(pinned,compared));
    for (const change of [{symbol:"600519.SH"},{start_date:"20240331"},{endpoint:"cashflow"},{data_version:"bad"}]) {
      assert.equal(matchesSeriesRead(pinned,{...compared,analysis:{comparison:{
        ...comparison,right:{...comparison.right,...change}}}}),false);
    }
    assert.equal(matchesSeriesRead(pinned,{...compared,analysis:{comparison:{
      ...comparison,comparison:{formula_version:"macro.v2"}}}}),false);
  }
  for (const [endpoint,field] of [["fina_indicator","roic"],["income","rd_exp"],
      ["balancesheet","goodwill"],["cashflow","c_fr_sale_sg"]]) {
    const req = {...fiscal,start_date:"20211231",endpoint};
    assert.ok(marketSeriesRead.safeParse({...req,screen:{field}}).success);
    assert.equal(marketSeriesRead.safeParse({...req,screen:{field:"ann_date"}}).success,false);
  }
}

// ADR-0151. The exact stock/market and date interval survive demand creation,
// version binding and MCP projection, including verified empty event snapshots.
{
  const { matchesSeriesRead } = await import("../src/market-series.js");
  for (const endpoint of ["moneyflow", "margin", "margin_detail", "moneyflow_hsgt", "block_trade", "top_list",
      "top_inst", "hk_hold", "stk_holdernumber", "top10_holders", "pledge_stat", "pledge_detail",
      "share_float", "stk_holdertrade", "repurchase"] as const) {
    const symbol = endpoint === "margin" ? "SSE" : endpoint === "moneyflow_hsgt" ? "HSGT" : "600036.SH";
    const scope = { endpoint, symbol, start_date:"20240101", end_date:"20240115" };
    assert.ok(marketSeriesRead.safeParse(scope).success);
    const prepared = preparationArgs(scope, "not_prepared");
    assert.deepEqual(prepared, { purpose:"research", scope_kind:"capability", capability_id:"market_series",
      fields:[endpoint], symbols:[symbol], start_date:scope.start_date, end_date:scope.end_date });
    const demand = { ...prepared, idempotency_key:"same-key" };
    assert.ok(demandInput.safeParse(demand).success);
    for (const wrong of ["ALL", "HKEX", "110023.OF", "000300.SH", symbol.includes(".") ? "SSE" : "600036.SH"]) {
      assert.equal(marketSeriesRead.safeParse({...scope, symbol:wrong}).success, false);
      assert.equal(demandInput.safeParse({...demand, symbols:[wrong]}).success, false);
    }
    const data_version = "a".repeat(64);
    for (const extra of [{metric:"roe"}, {screen:{field:"roe"}}, {compare_version:data_version}, {offset:1}])
      assert.equal(marketSeriesRead.safeParse({...scope,...extra}).success, false);
    const record = {symbol, date:scope.end_date, ...(symbol.includes(".") ? {ts_code:symbol} : {})};
    const analysis = {formula_version:"flow.v1", date_field:"date", count:1, financial_tables:[],
      latest:record, truncated:false, notes:["按观测记录核验"]};
    const ready = {...scope, state:"ready", contract_version:"data-center.v2", formula_version:"flow.v1",
      integrity:{status:"observed_only", basis:"observed_events", segment_count:1, observed_count:1, missing_count:null},
      data_version, offset:0, next_offset:null, total_rows:1, analysis, rows:[record]};
    const response = await fetchByqMarketSeries("http://backend",scope,async () => Response.json(ready));
    assert.equal(response.isError, false);
    assert.equal(JSON.parse(response.content[0].text).formula_version, "flow.v1");
    for (const invalid of [{contract_version:undefined}, {formula_version:"finance.v2"},
        {analysis:{...analysis, comparison:{}}}, {analysis:{...analysis, formula_version:"flow.v2"}},
        {rows:[{...record, symbol:"600519.SH"}]}, {rows:[{...record, ts_code:"600519.SH"}]},
        {rows:[{...record, date:"20231231"}]}, {rows:[{...record, date:"20240132"}]}])
      assert.equal(matchesSeriesRead(scope, {...ready,...invalid}), false);
    const empty = {...ready, rows:[],total_rows:0, integrity:{...ready.integrity, observed_count:0,
        flow_schema:"flow.v1", dates_sha256:"4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"},
      analysis:{...analysis, latest:null, count:0}};
    const pinned = {...scope,data_version};
    assert.equal(matchesSeriesRead(pinned,empty), !["moneyflow","margin","margin_detail","moneyflow_hsgt"].includes(endpoint));
    for (const invalid of [{integrity:ready.integrity},{analysis:{...empty.analysis,latest:record}},
      {integrity:{...empty.integrity,flow_schema:"flow.v2"}}, {integrity:{...empty.integrity,dates_sha256:data_version}},
      {analysis:{...empty.analysis,financial_tables:[{}]}},{data_version:"b".repeat(64)}])
      assert.equal(matchesSeriesRead(pinned,{...empty,...invalid}),false);
  }
  for (const symbol of ["BSE", "SZSE"]) {
    const read = marketSeriesRead.parse({endpoint:"margin",symbol,start_date:"20250101",end_date:"20250105"});
    assert.ok(demandInput.safeParse({...preparationArgs(read, "not_prepared"),idempotency_key:"margin"}).success);
  }
}

// ADR-0152. Keep the symbol unchanged for filing searches, fund benchmarks and peer selection.
{
  const { matchesSeriesRead } = await import("../src/market-series.js");
  const data_version = "a".repeat(64);
  for (const [endpoint,symbol] of [
    ["fund_benchmark","ALL"], ["fund_benchmark","110023.OF"], ["fund_peer","510300.SH"],
    ["fund_peer","159919.SZ"], ["fund_peer","110023.OF"], ["fund_filing","医股票型"],
    ["fund_filing","ALL"], ["fund_filing","创新药"], ["fund_filing","示例基金"],
  ] as const) {
    const scope = {endpoint, symbol, start_date:"20240301",end_date:"20240331"};
    assert.ok(marketSeriesRead.safeParse(scope).success);
    const prepared = preparationArgs(scope, "not_prepared");
    const demand = {...prepared,idempotency_key:"exact-fund"};
    assert.ok(demandInput.safeParse(demand).success);
    assert.deepEqual(prepared, {purpose:"research",scope_kind:"capability",capability_id:"market_series",
      fields:[endpoint],symbols:[symbol],start_date:scope.start_date,end_date:scope.end_date});
    const filing = endpoint === "fund_filing";
    for (const invalid of ["A", "场内全部#深度", "溢".repeat(13), "ETF", "000300.CSI", "000001.BJ", "医药\n",
        ...(filing ? ["510300.SH","医"] : ["创新药", "10000.OF"]), ...(endpoint === "fund_peer" ? ["ALL"] : [])]) {
      assert.equal(marketSeriesRead.safeParse({...scope,symbol:invalid}).success,false);
      assert.equal(demandInput.safeParse({...demand,symbols:[invalid]}).success,false);
    }
    for (const extra of [{compare_version:data_version},{offset:40},{metric:"roe"},{screen:{field:"roe"}},
      {start_date:"20240231"},{as_of_date:"20240101"}]) assert.equal(marketSeriesRead.safeParse({...scope,...extra}).success,false);
    const record = {symbol, date:scope.end_date, ...(filing ? {fund_name:symbol === "示例基金" ? "示例基金产品" : "创新药",type:"医股票型",company:"示例",report_date:scope.end_date} :
      {code:symbol === "ALL" ? "000300.SH" : symbol})};
    const analysis = {date_field:"date", formula_version:"fund.v1", count:1, financial_tables:[],
      latest:scope.end_date, notes:["仅按实得样本核验"],truncated:false};
    const integrity = {status:"observed_only",basis:filing ? "observed_filings" : "observed_funds",
      segment_count:1,missing_count:null,observed_count:1,fund_schema:"fund.v1"};
    const ready = {...scope, state:"ready",contract_version:"data-center.v2",formula_version:"fund.v1",analysis,
      integrity, data_version, offset:0,next_offset:null,total_rows:1,rows:[record]};
    const response = await fetchByqMarketSeries("http://backend", scope, async () => Response.json(ready));
    assert.equal(response.isError, false);
    assert.equal(JSON.parse(response.content[0].text).formula_version,"fund.v1");
    const pinned = {...scope,data_version};
    for (const invalid of [{contract_version:"data-center.v1"}, {formula_version:"flow.v1"},
      {analysis:{...analysis,comparison:{}}}, {integrity:{...integrity,basis:"observed_events"}},
      {rows:[{...record, symbol:"300100.SZ"}]}, {rows:[{...record,date:"20240229"}]},
      {data_version:"b".repeat(64)}, {rows:[{...record,date:"20240332"}]}])
      assert.equal(matchesSeriesRead(pinned,{...ready,...invalid}),false);
    if (endpoint === "fund_peer") {
      assert.equal(matchesSeriesRead(pinned,{...ready,rows:[{...record,code:"000001.BJ"}]}),false);
    }
    if (filing && symbol === "示例基金") {
      const short = {...ready, rows:[{...record, company:"示例", fund_name:"其他", type:"混合型"}]};
      const current = {...short, integrity:{...integrity, filing_match_version:2}};
      assert.equal(matchesSeriesRead(pinned,short),false);
      assert.equal(matchesSeriesRead(pinned,current),true);
      assert.equal(matchesSeriesRead(pinned,{...current, rows:[{...short.rows[0],company:"新示例"}]}),false);
    }
    if (filing && symbol !== "ALL") {
      assert.equal(matchesSeriesRead(pinned,{...ready,rows:[{...record,fund_name:"其他",type:"混合型"}]}),false);
    }
    const empty = {...ready,total_rows:0,rows:[],analysis:{...analysis,count:0,latest:null},
      integrity:{...integrity,observed_count:0,dates_sha256:"4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"}};
    assert.equal(matchesSeriesRead(pinned,empty),filing);
    assert.equal(matchesSeriesRead(pinned,{...empty,integrity:{...empty.integrity,dates_sha256:data_version}}),false);
  }
}
