import { createHash } from "node:crypto";
import type { MarketSeriesRequest } from "./market-series.js";
import type { MarketFundResearchRequest, MarketIndexDailyRequest, MarketIndustryComparisonRequest, MarketMacroRequest } from "./market-data.js";
import { z } from "zod";
import { marketSeriesDemand, validSeriesDemand } from "./market-series.js";
import { qualifiedFundWindow, qualifiedScopes, type FundKind } from "./qualified-scopes.js";

export const dataDemandIdempotencyKey = z.string().regex(
  /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/,
  "Use 1 to 128 ASCII letters, digits, dots, underscores, colons or hyphens, starting with a letter or digit.",
);
// Matches the closed index-catalogue.v1 constituent list, independent of price history.
export const indexSnapshotSymbol = z.enum(["000016.SH", "000300.SH", "000688.SH", "000852.SH", "000905.SH", "399006.SZ"]);
export const indexHistoryScope = {
  symbols: z.array(z.enum(qualifiedScopes.index_history)).min(1).max(qualifiedScopes.index_history.length)
    .refine((symbols) => new Set(symbols).size === symbols.length),
  start_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
  end_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
};
export const industryComparisonFields = z.array(z.enum(["close", "amount_ten_thousand_cny", "pe", "pb"]))
  .min(1).max(4).refine(fields => new Set(fields).size === fields.length);
const industryResearchDemand = {
  purpose: z.literal("research"),
  scope_kind: z.literal("capability"),
  symbols: z.tuple([z.literal("SW2021")]),
  start_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
  end_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
  idempotency_key: dataDemandIdempotencyKey,
};
const capabilityDemand = {
  purpose: z.literal("research"),
  scope_kind: z.literal("capability"),
  idempotency_key: dataDemandIdempotencyKey,
};
export const fundSymbol = z.string().regex(/^\d{6}\.(?:SH|SZ|OF)$/);
const fundDemand = {
  ...capabilityDemand,
  symbols: z.tuple([fundSymbol]),
  start_date: z.iso.date(),
  end_date: z.iso.date(),
};
const validFundDemand = (request: {
  capability_id: FundKind; symbols: [string]; start_date: string; end_date: string;
}) => qualifiedFundWindow(request.capability_id, request.symbols[0], request.start_date, request.end_date);
export const indexValuationFields = z.array(z.enum(["pe", "pe_ttm", "pb"]))
  .min(1).max(3).refine((fields) => new Set(fields).size === fields.length);
export const demandInput = z.union([
  z.object({
    purpose: z.enum(["research", "backtest", "machine_learning"]),
    task_id: z.string().regex(/^task_[0-9a-f]{32}$/).optional(),
    stock_pool_snapshot_id: z.string(),
    start_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
    end_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
    data_requirements: z.object({
      benchmark: z.string().regex(/^\d{6}\.(?:SH|SZ)$/).optional(),
      index_universe: z.string().regex(/^\d{6}\.(?:SH|SZ)$/).optional(),
      daily_basic: z.array(z.string()).max(12).optional(),
      fundamentals: z.array(z.string()).max(12).optional(),
    }).strict().optional(),
    idempotency_key: dataDemandIdempotencyKey,
  }).strict(),
  z.object({
    purpose: z.literal("research"),
    scope_kind: z.literal("conversation_research"),
    symbols: z.array(z.string().regex(/^\d{6}\.(?:SH|SZ|BJ)$/)).min(1).max(20)
      .refine((symbols) => new Set(symbols).size === symbols.length),
    start_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
    end_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
    data_requirements: z.object({
      daily_basic: z.array(z.string()).max(12).optional(),
      fundamentals: z.array(z.string()).max(12).optional(),
    }).strict().optional(),
    idempotency_key: dataDemandIdempotencyKey,
  }).strict(),
  z.object({
    purpose: z.literal("research"),
    scope_kind: z.literal("conversation_index_history"),
    ...indexHistoryScope,
    idempotency_key: dataDemandIdempotencyKey,
  }).strict(),
  z.object({
    purpose: z.literal("research"),
    scope_kind: z.literal("conversation_index_valuation"),
    symbols: z.tuple([z.enum(qualifiedScopes.index_valuation)]),
    start_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
    end_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
    fields: indexValuationFields,
    idempotency_key: dataDemandIdempotencyKey,
  }).strict(),
  z.object({
    purpose: z.literal("research"),
    scope_kind: z.literal("capability"),
    capability_id: z.literal("index_daily"),
    ...indexHistoryScope,
    idempotency_key: dataDemandIdempotencyKey,
  }).strict(),
  z.object({
    purpose: z.literal("research"),
    scope_kind: z.literal("capability"),
    capability_id: z.literal("index_valuation"),
    symbols: z.tuple([z.enum(qualifiedScopes.index_valuation)]),
    start_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
    end_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
    fields: indexValuationFields,
    idempotency_key: dataDemandIdempotencyKey,
  }).strict(),
  z.object({ purpose: z.enum(["research", "backtest", "machine_learning"]),
    task_id: z.string().regex(/^task_[0-9a-f]{32}$/).optional(),
    scope_kind: z.literal("index_snapshot"), index_symbol: indexSnapshotSymbol,
    requested_as_of: z.string().regex(/^(?:\d{8}|\d{4}-\d{2}-\d{2})$/),
    idempotency_key: dataDemandIdempotencyKey,
  }).strict(),
  z.object({
    ...fundDemand,
    capability_id: z.enum(["fund_nav_research", "etf_price_share_research", "etf_split_research"]),
  }).strict().refine(validFundDemand),
  z.object({
    ...fundDemand,
    capability_id: z.enum(["fund_holdings_research", "fund_dividend_research"]),
    as_of_date: z.iso.date(),
  }).strict().refine(validFundDemand),
  z.object({
    ...industryResearchDemand,
    capability_id: z.literal("sw2021_comparison"),
    fields: industryComparisonFields,
  }).strict(),
  z.object({
    ...industryResearchDemand,
    capability_id: z.literal("sw2021_breadth"),
    industry_code: z.union([z.string().regex(/^\d{6}\.SI$/), z.literal("aggregate")]).nullable()
      .describe("Use the exact requested industry code for member details; use aggregate for all industries (null also accepted)."),
  }).strict(),
  marketSeriesDemand.extend(capabilityDemand).refine(validSeriesDemand, "Match the original series endpoint, symbol and completed interval exactly. Check required quarter/month ends."),
  z.object({
    ...capabilityDemand,
    capability_id: z.literal("cn_macro_release_research"),
    symbols: z.tuple([z.literal("CN_MACRO")]),
    as_of_date: z.iso.date(),
  }).strict(),
]);


type Read = MarketSeriesRequest | MarketIndustryComparisonRequest | MarketIndexDailyRequest
  | MarketFundResearchRequest | MarketMacroRequest;

// Project only the caller's validated scope. No payload values, paging, ranking
// filters or authority cross this boundary. A pinned continuation never queues.
export function preparationArgs(read: Read, state: unknown, rootRunId?: string) {
  if (read.data_version !== undefined || ("offset" in read && read.offset)) return undefined;
  const base = { purpose: "research", scope_kind: "capability" };
  let scope: Record<string, unknown>;
  if (!("start_date" in read)) {
    if (state !== "not_prepared") return undefined;
    scope = { capability_id: "cn_macro_release_research", symbols: ["CN_MACRO"], as_of_date: read.as_of_date };
  } else {
    const dates = { start_date: read.start_date, end_date: read.end_date };
    if (dates.start_date > dates.end_date) return undefined;
    if ("endpoint" in read) {
      if (read.endpoint === "macro_local" || read.compare_version) return undefined;
      if (state !== "not_prepared") return undefined;
      scope = { ...dates, capability_id: "market_series", symbols: [read.symbol], fields: [read.endpoint] };
    } else if ("scope_kind" in read) {
      if (state !== "not_prepared") return undefined;
      const nav = read.scope_kind === "fund_nav_research";
      if (nav && (read.nav_basis === "adj_nav" || read.as_of_date !== read.end_date)) return undefined;
      scope = { ...dates, capability_id: read.scope_kind, symbols: [read.symbol],
        ...(!nav && read.as_of_date ? { as_of_date: read.as_of_date } : {}) };
    } else if ("symbols" in read) {
      if (state !== "missing" && state !== "partial" && state !== "calendar_incomplete" && state !== "not_prepared") return undefined;
      scope = { ...dates, symbols: read.symbols, capability_id: read.fields ? "index_valuation" : "index_daily",
        ...(read.fields ? { fields: read.fields } : {}) };
    } else {
      if (state !== "not_prepared" && state !== "calendar_incomplete" && state !== "catalogue_changed"
          && !(state === "partial" && read.mode !== "breadth")) return undefined;
      scope = { ...dates, symbols: ["SW2021"], ...(read.mode === "breadth"
        ? { capability_id: "sw2021_breadth", industry_code: read.industry_code ?? "aggregate" }
        : { capability_id: "sw2021_comparison", fields: read.fields }) };
    }
  }
  // Give the authorized caller an ASCII key for this exact root and scope.
  // Do not disclose root identifiers, rewrite submitted keys, or retry a write.
  const idempotency_key = rootRunId
    ? "research-" + createHash("sha256").update(JSON.stringify([rootRunId, scope])).digest("hex").slice(0, 32)
    : "validation-only";
  const checked = demandInput.safeParse({ ...base, ...scope, idempotency_key });
  if (!checked.success) return undefined;
  if (rootRunId) return checked.data;
  const { idempotency_key: _, ...args } = checked.data;
  return args;
}
