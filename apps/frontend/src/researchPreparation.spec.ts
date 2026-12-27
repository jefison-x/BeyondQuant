import { describe, expect, it } from "vitest";
import {
  buildResearchPreparationHandoffUrl,
  normalizeResearchPreparationScope,
  researchPreparationScopeFromHandoffQuery,
} from "./researchPreparation";

const validScope = {
  symbols: ["600036.SH"], start_date: "20260101", end_date: "20260629", use_case: "research",
  data_requirements: { daily_basic: ["pe_ttm", "pb"], fundamentals: ["roe"] },
};

describe("research preparation scope handoff", () => {
  it("accepts an explicit bounded scope and normalizes date and symbols", () => {
    expect(normalizeResearchPreparationScope({ ...validScope, symbols: [" 600036.sh "], start_date: "2026-01-01" }))
      .toEqual({ ...validScope, symbols: ["600036.SH"] });
  });

  it("rejects invalid symbols, reversed dates, excess scope, and unsupported fields", () => {
    expect(normalizeResearchPreparationScope({ ...validScope, symbols: ["600036"] })).toBeNull();
    expect(normalizeResearchPreparationScope({ ...validScope, start_date: "20260629", end_date: "20260101" })).toBeNull();
    expect(normalizeResearchPreparationScope({ ...validScope, end_date: "20260701" })).toBeNull();
    expect(normalizeResearchPreparationScope({ ...validScope, symbols: Array.from({ length: 21 }, () => "600036.SH") })).toBeNull();
    expect(normalizeResearchPreparationScope({ ...validScope, data_requirements: { daily_basic: ["invented_field"] } })).toBeNull();
  });

  it("creates a scope-only admin link and recovers the same scope", () => {
    const normalized = normalizeResearchPreparationScope(validScope)!;
    const url = new URL(buildResearchPreparationHandoffUrl(normalized, "https://byq.example"));
    const query = url.searchParams.get("researchPreparation");
    expect(url.pathname).toBe("/settings/system/data");
    expect(url.searchParams.has("session")).toBe(false);
    expect(url.searchParams.has("conversation_id")).toBe(false);
    expect(url.searchParams.has("user")).toBe(false);
    expect(researchPreparationScopeFromHandoffQuery(query)).toEqual(normalized);
    expect(researchPreparationScopeFromHandoffQuery("{" )).toBeNull();
  });

  it("requires the qualified fund symbol, event window and contract version together", () => {
    const opts = { allowFundResearch: true };
    const event = { asset_type: "fund", symbols: ["510880.SH"], capability_id: "fund_dividend_research",
      start_date: "20260116", end_date: "20260116", as_of_date: "20260120", use_case: "research", data_requirements: {} };
    expect(normalizeResearchPreparationScope(event, opts)).toEqual(event);
    for (const changes of [{ symbols: ["512480.SH"] }, { symbols: ["510300.SH"] }, { end_date: "20260117" },
      { scope_version: "market-scopes.v999" }, { capability_id: "toString" }, { nav_basis: "unit_nav" }]) {
      expect(normalizeResearchPreparationScope({ ...event, ...changes }, opts)).toBeNull();
    }
    expect(normalizeResearchPreparationScope({ ...event, symbols: ["015915.OF"], capability_id: undefined,
      as_of_date: event.end_date, nav_basis: "unit_nav" }, opts)).toMatchObject({ nav_basis: "unit_nav" });
  });

  it("only recognizes the registered historical macro sample and rejects time drift", () => {
    const opts = { allowMacroResearch: true };
    const macro = { asset_type: "macro", symbols: ["CN_MACRO"], capability_id: "cn_macro_release_research",
      start_date: "20241231", end_date: "20260331", as_of_date: "20260417", use_case: "research", data_requirements: {} };
    expect(normalizeResearchPreparationScope(macro, opts)).toEqual(macro);
    expect(normalizeResearchPreparationScope({ ...macro, end_date: "20260430" }, opts)).toBeNull();
    expect(normalizeResearchPreparationScope({ ...macro, nav_basis: "unit_nav" }, opts)).toBeNull();
  });

  it("accepts a ten-year index receipt without opening the manual stock handoff", () => {
    const receipt = {
      asset_type: "index", symbols: ["000300.SH", "000905.SH"], start_date: "20161125",
      end_date: "20261124", use_case: "research", data_requirements: {},
    };
    expect(normalizeResearchPreparationScope(receipt, { allowIndexHistory: true })).toEqual(receipt);
    expect(normalizeResearchPreparationScope(receipt)).toBeNull();
    expect(normalizeResearchPreparationScope({ ...receipt, symbols: ["600036.SH"] }, { allowIndexHistory: true })).toBeNull();
  });

  it("accepts only the CSI 500 index valuation scope and labels its field list", () => {
    const receipt = {
      asset_type: "index", symbols: ["000905.SH"], start_date: "20211129",
      end_date: "20261124", use_case: "research",
      data_requirements: { index_valuation: ["pe", "pe_ttm", "pb"] },
    };
    expect(normalizeResearchPreparationScope(receipt, { allowIndexHistory: true })).toEqual(receipt);
    expect(normalizeResearchPreparationScope({ ...receipt, symbols: ["000300.SH"] }, { allowIndexHistory: true })).toBeNull();
    expect(normalizeResearchPreparationScope({
      ...receipt, data_requirements: { index_valuation: ["pe", "pe"] },
    }, { allowIndexHistory: true })).toBeNull();
    expect(normalizeResearchPreparationScope({
      ...receipt, data_requirements: { index_valuation: ["close"] },
    }, { allowIndexHistory: true })).toBeNull();
    expect(normalizeResearchPreparationScope({ ...receipt, data_requirements: {} }, { allowIndexHistory: true }))
      .toEqual({ ...receipt, data_requirements: {} });
  });
});

describe("persisted research series receipts", () => {
  const normalize = (field: string, symbol: string, start_date = "20260101", end_date = "20260331") =>
    normalizeResearchPreparationScope({ asset_type: "series", capability_id: "market_series", fields: [field],
      symbols: [symbol], start_date, end_date, use_case: "research" }, { allowSeries: true });

  it("keeps peer, benchmark and application scopes separate", () => {
    for (const target of ["110023.OF", "510300.SH", "159915.SZ"]) {
      expect(normalize("fund_peer", target)?.symbols).toEqual([target]);
      expect(normalize("fund_benchmark", target)?.symbols).toEqual([target]);
      expect(normalize("fund_filing", target)).toBeNull();
    }
    for (const target of ["创新药", "医股票型", "ALL"]) {
      expect(normalize("fund_filing", target)?.symbols).toEqual([target]);
      expect(normalize("fund_peer", target)).toBeNull();
    }
    expect(normalize("fund_benchmark", "ALL")?.symbols).toEqual(["ALL"]);
    expect(normalize("fund_benchmark", "创新药")).toBeNull();
    for (const target of ["医", "ETF", "创新药#全部", "医".repeat(13), "创新药\n"]) {
      expect(normalize("fund_filing", target)).toBeNull();
    }
  });

  it("restricts topics to screening and separates listed and OTC endpoints", () => {
    for (const target of ["场内全部", "场外全部#深度", "场内ETF#全部", "场内ETF#257-296", "医药#1-8", "生物医药", "新能源ETF", "场内ETF", "QDII", "场内生物医药ETF", "场内创新药", "场内半导体LOF", "场内海外科技QDII", "混合型", "场内医药股票型", "利率债债券型", "场内货币型", "110023.OF", "510300.SH", "159915.SZ"]) {
      expect(normalize("fund_screen", target)?.symbols).toEqual([target]);
    }
    for (const target of ["场内ETF#1-41", "医药#2-1", "110023.OF#1-2", "药", "生物医药1", "药".repeat(13), "新能源1ETF", "场内医ETF", "医股票型", "ALL", "110023.OF\n"]) {
      expect(normalize("fund_screen", target)).toBeNull();
    }
    for (const field of ["fund_nav", "fund_portfolio", "fund_div"]) {
      expect(normalize(field, "110023.OF")?.fields).toEqual([field]);
      expect(normalize(field, "510300.SH")?.fields).toEqual([field]);
      expect(normalize(field, "生物医药")).toBeNull();
    }
    for (const field of ["fund_daily", "index_daily", "daily", "future_api"]) {
      expect(normalize(field, "110023.OF")).toBeNull();
    }
  });

  it("checks calendar dates, period ends and the single-quarter market scope", () => {
    for (const [field, symbol] of [["fund_portfolio", "110023.OF"], ["income", "600036.SH"], ["cn_gdp", "GDP"]]) {
      expect(normalize(field, symbol, "20260331", "20260331")).not.toBeNull();
      expect(normalize(field, symbol, "20260101", "20260330")).toBeNull();
    }
    expect(normalize("cn_cpi", "CPI", "20240201", "20240228")).toBeNull();
    expect(normalize("cn_cpi", "CPI", "20240201", "20240229")).not.toBeNull();
    expect(normalize("cn_cpi", "CPI", "20240201", "20240230")).toBeNull();
    expect(normalize("fund_nav", "110023.OF", "2026-01-01", "202603-31")).toBeNull();
    expect(normalize("income", "ALL", "20260301", "20260630")).toBeNull();
    expect(normalize("income", "ALL", "20260301", "20260629")).not.toBeNull();
    expect(normalize("index_daily", "000300.CSI")).not.toBeNull();
    expect(normalize("daily_basic", "920001.BJ")).not.toBeNull();
  });
});
