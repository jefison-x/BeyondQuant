import { z } from "zod";

const compact = new Set(["byq_market_series", "byq_market_daily", "byq_market_valuation", "byq_market_fundamentals"]);
const dashed = new Set(["byq_market_index_daily", "byq_market_industry_comparison", "byq_market_fund_research", "byq_market_macro_releases"]);
const calendar = z.iso.date();

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

// Normalize only documented research dates, before both ingress and dispatch.
// Leave the published schema canonical and never coerce identifiers or timestamps.
export function researchDates(name: string, value: unknown): unknown {
  if (!record(value)) return value;
  const catalog = name === "byq_market_data_capabilities";
  const demand = name === "byq_data_demand_create" && value.purpose === "research";
  if (!catalog && !demand && !compact.has(name) && !dashed.has(name)) return value;
  const input = catalog ? value.catalog : value;
  if (!record(input)) return value;
  const plain = catalog || compact.has(name) || (demand && input.capability_id === "market_series");
  const out = { ...input };
  for (const key of catalog ? ["eligible_on"] : ["start_date", "end_date", "trade_date", "as_of_date", "requested_as_of"]) {
    if (!Object.hasOwn(input, key)) continue;
    const raw = input[key];
    if (typeof raw !== "string" || !/^(?!0000)(?:\d{8}|\d{4}-\d{2}-\d{2})$/.test(raw)) return null;
    const iso = raw.replace(/^(\d{4})(\d{2})(\d{2})$/, "$1-$2-$3");
    if (!calendar.safeParse(iso).success) return null;
    if (key !== "requested_as_of") out[key] = plain ? iso.replaceAll("-", "") : iso;
  }
  if (typeof out.start_date === "string" && typeof out.end_date === "string" && out.start_date > out.end_date) return null;
  return catalog ? { ...value, catalog: out } : out;
}
