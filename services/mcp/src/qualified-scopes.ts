import { readFileSync } from "node:fs";
import { z } from "zod";

// Read the same versioned scope contract as Backend. These local checks only
// reject mismatches; they do not grant access, establish coverage or authorize.
const day = z.string().regex(/^\d{8}$/);
const window = z.object({ start_date: day, end_date: day });
const symbol = z.string().regex(/^\d{6}\.(?:SH|SZ|OF)$/);
const fund = z.object({symbol, label: z.string().min(1)});
const event = fund.extend(window.shape);
const index = z.array(z.string().regex(/^\d{6}\.(?:SH|SZ)$/)).min(1);
const contract = z.object({
  schema_version: z.literal("market-scopes.v1"),
  funds: z.object({
    fund_nav_research: fund.strict(),
    etf_price_share_research: fund.extend({benchmark_symbol: symbol}).strict(),
    fund_holdings_research: event.strict(),
    fund_dividend_research: event.strict(),
    etf_split_research: event.strict(),
  }).strict(),
  macro: window,
  index_history: index,
  index_valuation: index,
});

// dist/src is the compiled entry location in both the repository and image.
const path = new URL("../../../../packages/contracts/qualifiedScopes.json", import.meta.url);
export const qualifiedScopes = contract.parse(JSON.parse(readFileSync(path, "utf8")));
export type FundKind = keyof typeof qualifiedScopes.funds;

export function qualifiedFundWindow(
  kind: FundKind, requested: string, start: string, end: string,
): boolean {
  const entry = qualifiedScopes.funds[kind];
  if (!entry || requested !== entry.symbol || start > end) return false;
  return !("start_date" in entry)
    || (start.replaceAll("-", "") === entry.start_date && end.replaceAll("-", "") === entry.end_date);
}
