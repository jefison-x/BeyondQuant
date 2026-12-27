import { z } from "zod";
import { metricKey, qualityTier } from "./market-series.js";

const datasets = z.enum(["funds", "stocks", "indices", "industries", "macro", "history"]);
const version = z.string().length(64).regex(/^[a-f0-9]{64}$/);
const pageOffset = z.number().int().min(0).max(2147483647);
const pageLimit = z.number().int().min(1).max(100);
const nonblank = (max: number) => z.string().refine(
  value => value.trim().length > 0 && [...value].length <= max && !/[\u0000-\u001f\u007f]/u.test(value),
  `Expected 1–${max} nonblank characters`,
);

const requestSchema = z.strictObject({
  dataset: datasets,
  eligible_on: z.string().regex(/^[0-9]{8}$/).refine(day => {
    const iso = day.slice(0,4) + "-" + day.slice(4,6) + "-" + day.slice(6);
    const date = new Date(iso);
    return day.slice(0,4) !== "0000" && Number.isFinite(+date) && date.toISOString().startsWith(iso)
      && iso < new Date(Date.now() + 8 * 3600000).toISOString().slice(0,10);
  }).optional(),
  q: nonblank(128).optional(),
  name_contains: nonblank(128).optional(),
  market: nonblank(64).optional(),
  status: nonblank(64).optional(),
  category: nonblank(64).optional(),
  exchange: nonblank(64).optional(),
  limit: pageLimit.optional(),
  offset: pageOffset.optional(),
  version: version.optional(),
}).refine(value => !value.eligible_on || (["stocks", "funds", "indices"].includes(value.dataset)
  && value.status === undefined)).refine(value => !value.offset || value.version !== undefined, {
  message: "A catalog version is required for a subsequent page.",
  path: ["version"],
});

export const localCatalogArguments = z.strictObject({ catalog: requestSchema.optional() });
export type LocalCatalogRequest = z.infer<typeof requestSchema>;

const count = z.number().int().nonnegative();
const counts = z.record(nonblank(128), count);
const optionalText = z.string().nullable().optional();
const optionalTexts = z.array(z.string()).optional();
const item = z.object({
  code: nonblank(128),
  name: nonblank(512),
  market: z.string().nullable(),
  status: z.string().nullable(),
  category: z.array(z.string()),
  exchange: z.string().nullable(),
  ts_code: optionalText,
  management: optionalText,
  custodian: optionalText,
  fund_type: optionalText,
  invest_type: optionalText,
  type: optionalText,
  benchmark: optionalText,
  found_date: optionalText,
  due_date: optionalText,
  list_date: optionalText,
  issue_date: optionalText,
  delist_date: optionalText,
  purc_startdate: optionalText,
  redm_startdate: optionalText,
  m_fee: z.number().nonnegative().nullable().optional(),
  c_fee: z.number().nonnegative().nullable().optional(),
  missing_fields: optionalTexts,
  categories: optionalTexts,
  lifecycle_warnings: optionalTexts,
  share_classes: z.array(z.object({
    code: z.string(), name: z.string(), market: z.string(), status: z.string(),
  })).max(50).optional(),
  share_class_coverage: optionalText,
  managers: z.array(z.object({
    ts_code: z.string(), name: z.string().nullable(), ann_date: z.string().nullable(),
    begin_date: z.string().nullable(), end_date: z.string().nullable(),
    date_conflict: z.boolean().nullable().optional(),
  })).max(50).optional(),
  manager_coverage: optionalText,
  manager_observed_at: optionalText,
  symbol: optionalText,
  local_symbol: optionalText,
  area: optionalText,
  industry: optionalText,
  list_status: optionalText,
  is_hs: optionalText,
  asset_type: optionalText,
  index_symbol: optionalText,
  family: optionalText,
  index_code: optionalText,
  endpoint: optionalText,
  start_date: optionalText,
  end_date: optionalText,
  row_count: count.optional(),
  periods: optionalTexts,
  fields: z.record(metricKey, nonblank(120)).optional(),
  quality_tier: qualityTier.optional(),
});
const responseSchema = z.object({
  schema_version: z.literal("local-catalog.v1"),
  dataset: datasets,
  version,
  total: count,
  limit: pageLimit,
  offset: pageOffset,
  next_offset: pageOffset.nullable(),
  items: z.array(item).max(100),
  counts: z.strictObject({ market: counts, status: counts, category: counts, exchange: counts }),
  provenance: z.object({
    source: z.string(),
    endpoint: z.string(),
    source_version: z.string().nullable(),
    observed_at: z.string().nullable(),
  }),
  coverage: z.object({
    status: z.enum(["observed", "no_rows_observed"]),
    scope: z.string(),
    inventory_total: count,
    lifecycle: z.object({
      eligible_on: z.string().regex(/^[0-9]{8}$/), matched_before: count, excluded: counts,
      basis: z.enum(["verified_index_bar", "current_directory_dates"]),
      historical_inventory_verified: z.literal(false), observation_digest: version.nullable(),
    }).optional(),
    shards: z.array(z.object({
      market: z.string(), status: z.string(), row_count: count, page_count: count,
    })).optional(),
    missing_fields: counts.optional(),
    lifecycle_warnings: counts.optional(),
    quarantined: count.optional(),
    requested_statuses: optionalTexts,
  }),
});

export function localCatalogPage(request: LocalCatalogRequest, payload: unknown) {
  const parsed = responseSchema.safeParse(payload);
  if (!parsed.success) return undefined;
  const page = parsed.data;
  const audit = page.coverage.lifecycle;
  if (audit?.eligible_on !== request.eligible_on || (audit && (
    audit.matched_before > page.coverage.inventory_total ||
    audit.matched_before !== page.total + Object.values(audit.excluded).reduce((n, v) => n + v, 0) ||
    (audit.basis === "verified_index_bar") !== (page.dataset === "indices") ||
    Boolean(audit.observation_digest) !== (page.dataset === "indices")
  ))) return undefined;
  const pageEnd = page.offset + page.items.length;
  if (page.dataset !== request.dataset || page.offset !== (request.offset ?? 0)
      || page.limit !== (request.limit ?? 20) || (request.version && page.version !== request.version)
      || page.total > page.coverage.inventory_total
      || page.items.length !== Math.min(page.limit, Math.max(0, page.total - page.offset))
      || page.next_offset !== (pageEnd < page.total ? pageEnd : null)
      || Object.values(page.counts).some(facet => Object.values(facet).some(value => value > page.total))) {
    return undefined;
  }
  if (page.dataset === "funds") {
    return { ...page, status_labels: { L: "存续", I: "发行中", D: "到期或终止" } };
  }
  if (page.dataset === "stocks") {
    return { ...page, status_labels: { L: "上市", P: "暂停上市", D: "退市" } };
  }
  return page;
}
