import { dailyConnectionLabel } from "@/marketAccess";
import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";
import type { MarketDataCapabilities } from "@/api/types";
import MarketCapabilityTable from "./MarketCapabilityTable.vue";

function render(overrides: Record<string, unknown> = {}, metadata: Partial<MarketDataCapabilities> = {}) {
  const row = {
    id: "fund_holdings_research", label: "基金持仓", market: "上交所 ETF", symbols: ["512480.SH"],
    qualification_window: { start_date: "20241231", end_date: "20241231" },
    scope_type: "qualified_sample", scope_version: "market-scopes.v1",
    source_kind: "tushare", modes: ["as_of"], backtest_use: "not_eligible",
    availability: {
      credential: { status: "missing" }, provider_access: { status: "unknown" },
      persisted_coverage: { checked_at: "2026-01-03T03:00:00Z", status: "bounds_observed" },
      generic_preparation: { status: "bounded_scope_registered" },
    },
    observed_coverage: { date_field: "report_period", windows: [{ start_date: "20241231", end_date: "20241231" }] },
    ...overrides,
  };
  return mount(MarketCapabilityTable, { props: {
    capabilities: { datasets: [row], answer_guidance: "仅供研究", ...metadata } as unknown as MarketDataCapabilities,
  } });
}

describe("market capability projection", () => {
  it("describes screening only for a registered series and distinguishes historical from live coverage", () => {
    const row = { id: "market_series", asset_type: "series", market: "国内基金", fields: ["fund_nav"] };
    expect(render(row).text()).not.toContain("场内外基金筛选");
    const view = render({ ...row, fields: ["fund_nav", "fund_screen"] });
    expect(view.text()).toContain("场内外基金筛选");
    expect(view.text()).toContain("北京时间昨天");
    expect(view.text()).toContain("候选范围");
    expect(view.text()).not.toContain("接口已授权");
  });

  it("advertises only registered fund research operations", () => {
    const row = { id: "market_series", fields: ["fund_peer"] };
    const peer = render(row).text();
    expect(peer).toContain("同指数 ETF");
    expect(peer).not.toContain("基金申报");
    const reference = render({ ...row, fields: ["fund_filing", "fund_benchmark"] }).text();
    expect(reference).toContain("申报不等于发行或上市");
    expect(reference).toContain("当前跟踪指数");
    expect(reference).not.toContain("同指数 ETF");
  });

  it("keeps index uses separate and only renders a supplied catalog", () => {
    expect(render().find("dl").exists()).toBe(false);
    const view = render({}, { index_uses: [
      { purpose: "历史行情", symbols: ["000300.SH", "000905.SH"] },
      { purpose: "历史估值", symbols: ["000905.SH"] },
    ] });
    expect(view.findAll("dt").map(item => item.text())).toEqual(["历史行情", "历史估值"]);
    expect(view.findAll("dd").map(item => item.text())).toEqual(["000300.SH、000905.SH", "000905.SH"]);
  });

  it("separates the registered scope, local observations, and provider access", () => {
    const view = render();
    const text = view.text();
    for (const label of ["仅供研究", "512480.SH", "2024-12-31", "限定样本", "未配置", "权限未核验",
      "报告期", "market-scopes.v1", "2026/01/03"]) expect(text).toContain(label);
    expect(text).not.toContain("交易日");
  });

  it("does not advertise embedded macro samples as live provider coverage", () => {
    const view = render({
      id: "cn_macro_release_research", label: "历史资料", market: "中国", symbols: ["CN_MACRO"],
      source_kind: "embedded_official", qualification_window: undefined,
      qualification_periods: { gdp_annual: ["2024"], manufacturing_pmi: ["2026-03"] },
      observed_coverage: { date_field: "announcement_date", windows: [] },
      availability: { credential: { status: "not_required" }, provider_access: { status: "not_required" },
        persisted_coverage: { status: "no_rows_observed" } },
    });
    expect(view.text()).toContain("内置历史发布样本");
    expect(view.text()).toContain("年度 GDP");
    expect(view.text()).toContain("2026-03");
    expect(view.text()).toContain("暂无记录");
    expect(view.text()).not.toContain("Tushare");
  });

  it("does not infer access from a configured token or a missing capability field", () => {
    const view = render({ availability: { credential: { status: "configured" } } });
    expect(view.text()).toContain("已配置");
    expect(view.text()).toContain("权限未核验");
    expect(view.text()).not.toContain("已授权");
  });
});

function assets(): NonNullable<MarketDataCapabilities["asset_status"]> {
  const time = "2026-12-25T06:52:42+00:00";
  return {
    schema_version: "market-assets.v1", checked_at: time,
    fund_basic: { total: 3500, listed: 1250, otc: 2000, etf: 800, lof: 200, issuing: 50, delisted: 200, last_sync_at: time },
    stock_basic: { total: 5931, listed: 5585, delisted: 346, paused: 0, quarantined: 1, last_sync_at: time },
    interfaces: [
      { endpoint: "stock_basic", status: "observed", checked_at: time, source: "sync", row_count: 5932, credential_binding: "historical" },
      { endpoint: "daily", status: "empty", checked_at: time, source: "connection_test", row_count: 0, credential_binding: "current" },
    ],
    recent_syncs: [
      { kind: "stock_basic", status: "completed", updated_at: time, received: 5932, imported: 5931, quarantined: 1, error_code: null },
      { kind: "market_session", status: "failed", updated_at: time, received: 0, imported: 0, quarantined: 0, error_code: "rate_limited" },
    ],
  };
}

describe("market asset status", () => {
  it("distinguishes a local security list from a daily probe with no rows", () => {
    const view = render({}, { asset_status: assets() });
    const panel = view.get('[aria-label="数据资产概览"]');
    for (const key of ["本地基金清单", "3,500", "1,250", "2,000", "股票基础信息", "5,931", "5,585", "346", "暂停上市", "历史凭据", "当前凭据",
      "14:52:42", "隔离 1", "日线", "未返回数据", "限流", "接收 5,932", "入库 5,931"]) {
      expect(panel.text()).toContain(key);
    }
    expect(panel.text()).not.toContain("已授权");
    expect(panel.find("button").exists()).toBe(false);
  });

  it("labels an old successful probe as historical only, even when a newer check exists", () => {
    const asset_status = assets();
    asset_status.historical_probe = { endpoint: "daily", status: "passed", checked_at: asset_status.checked_at,
      source: "access_log", row_count: null, credential_binding: "unverified" };
    for (const existing of [true, false]) {
      if (existing) asset_status.interfaces.push(asset_status.historical_probe);
      else asset_status.interfaces.pop();
      const panel = render({}, { asset_status }).get('[aria-label="接口验证"]');
      expect(panel.text().match(/当时连接通过，返回行数未知/g)).toHaveLength(1);
      expect(panel.text()).toContain("连接测试日志");
      expect(panel.text()).toContain("凭据归属未确认");
      expect(panel.text()).not.toContain("已授权");
    }
  });

  it("keeps errors scoped to an interface and conceals unrecognized machine codes", () => {
    const asset_status = assets();
    asset_status.interfaces[1].status = "denied";
    asset_status.recent_syncs[1].error_code = "private-error-detail";
    const view = render({
      endpoint: "daily", availability: { credential: { status: "configured" },
        provider_access: { status: "denied", checked_at: asset_status.checked_at, source: "connection_test" } },
    }, { asset_status });
    const text = view.text();
    expect(text).not.toContain("private-error-detail");
    expect(view.get("tbody th").text()).toContain("请求被拒绝");
    expect(view.get("tbody th").text()).toContain("14:52:42");
    expect(view.get("tbody th").text()).not.toContain("权限未核验");
  });

  it("does not promote stale, malformed or absent evidence to current access", () => {
    const asset_status = assets();
    const access = { status: "observed", checked_at: null, source: "sync" };
    const row = { availability: { credential: { status: "configured" }, provider_access: access } };
    expect(render(row).text()).toContain("接口权限未核验");
    const unsupported = render(row, { asset_status: { ...asset_status, schema_version: "future" as never } });
    expect(unsupported.text()).not.toContain("5,931");
    expect(unsupported.text()).toContain("资产概览暂不可用");
    const empty = render(row, { asset_status: { ...asset_status, interfaces: [], recent_syncs: [] } });
    expect(empty.text()).toContain("暂无接口验证记录");
    expect(empty.text()).toContain("暂无同步任务记录");
  });
});

describe("daily credential verification", () => {
  it("never infers usable rows from an HTTP success alone", () => {
    const probe = { status: "passed", endpoint: "daily" };
    expect(dailyConnectionLabel(probe)).toContain("行数未知");
    expect(dailyConnectionLabel({ ...probe, row_count: 0 })).toContain("未返回数据");
    expect(dailyConnectionLabel({ ...probe, row_count: 1 })).toContain("已返回数据");
    expect(dailyConnectionLabel({ ...probe, row_count: 1, status: "unknown" })).toContain("待核对");
  });
});
