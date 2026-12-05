import assert from "node:assert/strict";

import {
  fetchByqMarketDaily,
  fetchByqMarketIndexDaily,
  fetchByqMarketFundamentals,
  fetchByqMarketSessionContext,
  fetchByqMarketDataCapabilities,
  fetchByqMarketValuation,
} from "../src/market-data.js";

const capabilities = await fetchByqMarketDataCapabilities("http://backend:8000", async (url, init) => {
  assert.equal(url, "http://backend:8000/v1/data-center/capabilities");
  assert.equal(init?.method, "GET");
  assert.equal(init?.body, undefined);
  return Response.json({ schema_version: "market-data-capabilities.v1", datasets: [{ id: "index_daily" }],
    provider_access_checked: false, coverage_completeness_claimed: false });
});
assert.equal(capabilities.isError, false);
assert.equal(JSON.parse(capabilities.content[0].text).datasets[0].id, "index_daily");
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
