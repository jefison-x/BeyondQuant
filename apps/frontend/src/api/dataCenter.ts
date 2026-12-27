import type { FundEventCapability } from "@/researchPreparation";
import type { DataCenterStatus, DataReadinessResult, DataSyncJob, MarketDataCapabilities, MarketSyncAutomationConfig, SecurityCataloguePage, SecurityMasterSyncJob } from "./types";
import type { ResearchPreparationScope } from "@/researchPreparation";

const ROOT = "/api/product/data-center";

export class DataCenterRequestError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
    this.name = "DataCenterRequestError";
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`${ROOT}${path}`, {
    ...init,
    credentials: "include",
    headers: {
      ...(init.body ? { "content-type": "application/json" } : {}),
      ...(init.headers ?? {}),
    },
  });
  if (!response.ok) {
    const body = (await response.json().catch(() => ({}))) as { error?: { message?: string }; detail?: string };
    throw new DataCenterRequestError(body.error?.message ?? body.detail ?? "data center request failed", response.status);
  }
  return (await response.json()) as T;
}

export function getDataCenterStatus(view: "summary" | "full" = "summary"): Promise<DataCenterStatus> {
  return request(`/status?view=${view}`);
}

export function getMarketDataCapabilities(): Promise<MarketDataCapabilities> {
  return request("/capabilities");
}

export interface ResearchProgress {
  done: number;
  total: number;
  unit: "funds" | "sessions" | "industries" | "segments";
}

export function progressText(progress: ResearchProgress) {
  const unit = { funds: "只基金", sessions: "个交易日", industries: "个行业", segments: "段" }[progress.unit];
  if (!unit || !Number.isSafeInteger(progress.done) || !Number.isSafeInteger(progress.total)
    || progress.done < 0 || progress.total < 1 || progress.done > progress.total) return "";
  const percent = Math.floor(progress.done * 1000 / progress.total) / 10;
  return `已处理 ${progress.done.toLocaleString("zh-CN")} / ${progress.total.toLocaleString("zh-CN")} ${unit}（${percent}%）`;
}

export interface ResearchSyncRequest {
  paused?: boolean;
  progress?: ResearchProgress;
  request_id: string;
  status: string;
  symbols: string[];
  capability_id?: "sw2021_comparison" | "sw2021_breadth" | "cn_macro_release_research" | "market_series" | FundEventCapability;
  as_of_date?: string;
  fields?: string[];
  industry_code?: string;
  start_date: string | null;
  end_date: string | null;
  updated_at: string;
  conversation_id?: string | null;
  continuation_status?: string | null;
  requested_by?: string;
  sync_id?: string | null;
  sync_status?: string | null;
  stop_attempt?: number;
  stop_audit?: { actor: string; reason: string; requested_at: string };
}

export function stopResearchSync(syncId: string, attempt: number, reason: string) {
  return request<{ status: "stopping" | "stopped" }>(`/research-sync-requests/${encodeURIComponent(syncId)}/stop`, {
    method: "POST", body: JSON.stringify({ attempt, reason }),
  });
}

export function listResearchSyncRequests(view: "personal" | "operations") {
  return request<{ requests: ResearchSyncRequest[] }>(`/research-sync-requests?view=${view}`);
}

export function queryDataReadiness(payload: {
  symbols: string[]; start_date: string; end_date: string; use_case: "research" | "backtest";
  data_requirements?: { daily_basic?: string[]; fundamentals?: string[] };
}): Promise<DataReadinessResult> {
  return request("/readiness", { method: "POST", body: JSON.stringify(payload) });
}

export interface ResearchPreparationSubmission {
  request_id: string | null;
  status: string;
  retry_token?: string | null;
  failure_reason?: string | null;
  failure_message?: string | null;
  error?: string | null;
}

export interface ConversationResearchPreparationReceipt extends ResearchPreparationSubmission {
  scope: ResearchPreparationScope;
  failure_kind?: "provider";
  control?: { paused: boolean; revision: number };
  progress?: ResearchProgress;
  auto_continuation?: {
    wait_reason?: "tool_outcome_unknown" | "continuation_delayed" | "recovery_pending" | "dispatch_unconfirmed";
    status: "waiting" | "dispatching" | "bound" | "succeeded" | "failed" | "cancelled";
  };
}

export function createResearchPreparation(payload: {
  symbols: string[]; start_date: string; end_date: string; use_case: "research";
  data_requirements?: { daily_basic?: string[]; fundamentals?: string[] };
}): Promise<ResearchPreparationSubmission> {
  return request("/research-preparations", { method: "POST", body: JSON.stringify(payload) });
}

export function getResearchPreparation(requestId: string): Promise<ResearchPreparationSubmission> {
  return request(`/research-preparations/${encodeURIComponent(requestId)}`);
}

export function retryResearchPreparation(
  requestId: string,
  retryToken: string,
): Promise<ResearchPreparationSubmission> {
  return request(`/research-preparations/${encodeURIComponent(requestId)}/retry`, {
    method: "POST", body: JSON.stringify({ retry_token: retryToken }),
  });
}

export function createConversationResearchPreparation(
  conversationId: string,
  scope: ResearchPreparationScope,
): Promise<ConversationResearchPreparationReceipt> {
  return request(`/conversations/${encodeURIComponent(conversationId)}/research-preparations`, {
    method: "POST", body: JSON.stringify(scope),
  });
}

export function listConversationResearchPreparations(
  conversationId: string,
): Promise<{ preparations: ConversationResearchPreparationReceipt[] }> {
  return request(`/conversations/${encodeURIComponent(conversationId)}/research-preparations`);
}

export function getConversationResearchPreparation(
  conversationId: string,
  requestId: string,
): Promise<ConversationResearchPreparationReceipt> {
  return request(`/conversations/${encodeURIComponent(conversationId)}/research-preparations/${encodeURIComponent(requestId)}`);
}

export function retryConversationResearchPreparation(
  conversationId: string,
  requestId: string,
  retryToken: string,
): Promise<ConversationResearchPreparationReceipt> {
  return request(`/conversations/${encodeURIComponent(conversationId)}/research-preparations/${encodeURIComponent(requestId)}/retry`, {
    method: "POST", body: JSON.stringify({ retry_token: retryToken }),
  });
}

export function controlResearchPreparation(
  conversation: string, id: string, action: "pause" | "resume" | "cancel", revision: number,
): Promise<ConversationResearchPreparationReceipt> {
  return request(`/conversations/${encodeURIComponent(conversation)}/research-preparations/${encodeURIComponent(id)}/control`, {
    method: "POST", body: JSON.stringify({ action, revision }),
  });
}

export function stopConversationResearchContinuation(
  conversationId: string,
  requestId: string,
): Promise<ConversationResearchPreparationReceipt> {
  return request(`/conversations/${encodeURIComponent(conversationId)}/research-preparations/${encodeURIComponent(requestId)}/stop-continuation`, {
    method: "POST",
  });
}

export function createDataSourceCredential(payload: Record<string, unknown>): Promise<{ credential: Record<string, unknown> }> {
  return request("/source/credentials", { method: "POST", body: JSON.stringify(payload) });
}

export function updateDataSourceCredential(credentialId: string, payload: Record<string, unknown>): Promise<{ credential: Record<string, unknown> }> {
  return request(`/source/credentials/${credentialId}`, { method: "PUT", body: JSON.stringify(payload) });
}

export function revokeDataSourceCredential(credentialId: string, payload: Record<string, unknown>): Promise<{ credential: Record<string, unknown> }> {
  return request(`/source/credentials/${credentialId}/revoke`, { method: "POST", body: JSON.stringify(payload) });
}

export function testDataSource(payload: { symbol: string; trade_date: string }): Promise<{ test: Record<string, unknown> }> {
  return request("/source/test", { method: "POST", body: JSON.stringify(payload) });
}

export function createDataSyncJob(payload: Record<string, unknown>): Promise<{ job: DataSyncJob; created: boolean }> {
  return request("/sync-jobs", { method: "POST", body: JSON.stringify(payload) });
}

export function getDataSyncJob(jobId: string): Promise<{ job: DataSyncJob }> {
  return request(`/sync-jobs/${jobId}`);
}

export function updateMarketSyncAutomation(payload: {
  enabled: boolean;
  schedule_time: string;
  catchup_days: number;
  security_master_enabled: boolean;
  expected_version: number;
  idempotency_key: string;
}): Promise<{ config: MarketSyncAutomationConfig }> {
  return request("/automation/config", { method: "PUT", body: JSON.stringify(payload) });
}

export function runMarketSyncNow(): Promise<{ run_request: Record<string, unknown>; created: boolean }> {
  return request("/automation/run-now", {
    method: "POST",
    body: JSON.stringify({ idempotency_key: `browser-market-run-${Date.now()}` }),
  });
}

export function createSecurityMasterSyncJob(): Promise<{ job: SecurityMasterSyncJob; created: boolean }> {
  return request("/security-master/sync-jobs", {
    method: "POST",
    body: JSON.stringify({ idempotency_key: `browser-security-master-${Date.now()}` }),
  });
}

export function getSecurityMasterSyncJob(jobId: string): Promise<{ job: SecurityMasterSyncJob }> {
  return request(`/security-master/sync-jobs/${encodeURIComponent(jobId)}`);
}

export function listSecurities(params: {
  query?: string;
  statuses?: string[];
  exchanges?: string[];
  limit?: number;
  offset?: number;
} = {}): Promise<SecurityCataloguePage> {
  const query = new URLSearchParams();
  if (params.query) query.set("query", params.query);
  if (params.statuses?.length) query.set("statuses", params.statuses.join(","));
  if (params.exchanges?.length) query.set("exchanges", params.exchanges.join(","));
  query.set("limit", String(params.limit ?? 50));
  query.set("offset", String(params.offset ?? 0));
  return request(`/securities?${query.toString()}`);
}

export interface ResearchSyncControl {
  capability_id: string;
  label: string;
  paused: boolean;
  max_active: number | null;
  active: number;
  revision: number;
  last_change?: { actor: string; reason: string; changed_at: string } | null;
}

export function listResearchSyncControls() {
  return request<{ controls: ResearchSyncControl[] }>("/research-sync-controls");
}

export function updateResearchSyncControl(capabilityId: string, payload: {
  paused: boolean; max_active: number | null; revision: number; reason: string;
}) {
  return request(`/research-sync-controls/${encodeURIComponent(capabilityId)}`, {
    method: "PUT", body: JSON.stringify(payload),
  });
}

export type FundCatalogueMarket = "E" | "O";
export type FundCatalogueStatus = "L" | "D" | "I";
export type FundCatalogueCategory = "ETF" | "LOF" | "equity" | "mixed" | "bond" | "money_market" | "QDII";
export type FundSyncMode = "full" | "incremental";

export interface FundCatalogueRecord {
  ts_code: string;
  name: string;
  management: string | null;
  custodian: string | null;
  fund_type: string | null;
  invest_type: string | null;
  type: string | null;
  found_date: string | null;
  due_date: string | null;
  list_date: string | null;
  issue_date: string | null;
  delist_date: string | null;
  purc_startdate: string | null;
  redm_startdate: string | null;
  benchmark: string | null;
  m_fee: number | null;
  c_fee: number | null;
  status: FundCatalogueStatus;
  market: FundCatalogueMarket;
  categories: FundCatalogueCategory[];
  missing_fields: string[];
  lifecycle_warnings?: string[];
}

export interface FundCatalogueVersion {
  version_id: string;
  published_at: string;
  row_count: number;
  mode: FundSyncMode;
  changes: { added: number; updated: number; status_changed: number };
  coverage: {
    provider: string;
    endpoint: string;
    shards: { market: FundCatalogueMarket; status: FundCatalogueStatus; row_count: number }[];
    row_count: number;
    missing_fields: Record<string, number>;
    lifecycle_warnings?: Record<string, number>;
  };
}

interface FundCataloguePage {
  version: FundCatalogueVersion | null;
  items: FundCatalogueRecord[];
  total: number;
  limit: number;
  offset: number;
}

export interface FundCatalogueDetail {
  tracking?: {
    index_code: string | null;
    index_name: string | null;
    bmk_level: string | null;
    bmk_type: string | null;
    matched_count: number | null;
    checked_at: string;
  } | null;
  version: FundCatalogueVersion;
  fund: FundCatalogueRecord;
  share_classes?: FundCatalogueRecord[];
  share_class_coverage?: "name_match_only" | "unverified";
  history: {
    version_id: string;
    published_at: string;
    change: string;
    previous: FundCatalogueRecord | null;
    current: FundCatalogueRecord | null;
  }[];
}

export interface FundManagerDisclosure {
  symbol: string;
  coverage: "not_loaded" | "observed_only" | "missing" | "not_applicable";
  retrieved_at: string | null;
  items: {
    ts_code: string;
    name: string | null;
    ann_date: string | null;
    begin_date: string | null;
    end_date: string | null;
    missing_fields?: string[];
    date_conflict?: boolean;
  }[];
}

export interface FundCatalogueSyncRun {
  run_id: string;
  mode: FundSyncMode;
  status: "queued" | "running" | "completed" | "failed";
  requested_at: string;
  started_at: string | null;
  completed_at: string | null;
  error: string | null;
  version_id: string | null;
}

export interface FundCatalogueFilters {
  q?: string;
  market?: FundCatalogueMarket | "";
  status?: FundCatalogueStatus | "";
  category?: FundCatalogueCategory | "";
}

export function listFundCatalogue(
  filters: FundCatalogueFilters = {}, { limit = 50, offset = 0 } = {},
): Promise<FundCataloguePage> {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  for (const [key, value] of Object.entries(filters)) if (value) params.set(key, value);
  return request(`/fund-catalog?${params}`);
}

export function getFundCatalogueDetail(symbol: string): Promise<FundCatalogueDetail> {
  return request(`/fund-catalog/${encodeURIComponent(symbol)}`);
}

export function getFundManagerDisclosures(symbol: string, refresh = false): Promise<FundManagerDisclosure> {
  return request(`/fund-catalog/${encodeURIComponent(symbol)}/managers`, { method: refresh ? "POST" : "GET" });
}

export function getFundCatalogueSync(): Promise<{ version: FundCatalogueVersion | null; runs: FundCatalogueSyncRun[] }> {
  return request("/fund-catalog/sync");
}

export function startFundCatalogueSync(mode: FundSyncMode): Promise<{ run: FundCatalogueSyncRun }> {
  return request("/fund-catalog/sync", { method: "POST", body: JSON.stringify({ mode }) });
}

export type QualityDataset = "stocks" | "indices" | "listed" | "otc" | "industries";
export interface QualityPage {
  source: string; source_version: string | null; version: string | null; dates: string[];
  total: number; conflicts: number; reviews: number; matches: number; offset: number;
  items: Array<{ code: string; name: string | null; group: string; dates: Record<string, string>;
    severity: "conflict" | "review"; reasons: string[] }>;
}
export function lifecycleQuality(dataset: QualityDataset, q: string, severity: string, offset: number, version?: string) {
  const params = new URLSearchParams({ dataset, q, severity, offset: String(offset) });
  if (version) params.set("version", version);
  return request<QualityPage>(`/lifecycle-quality?${params}`);
}

export type MacroInterval = 6 | 12 | 24;
export interface MacroSchedule {
  enabled: boolean;
  interval_hours: MacroInterval;
  last_status: string | null;
  next_run_at: string | null;
}
export interface MacroMetadata {
  contract_version?: string;
  formula_version?: string;
  quality_tier?: string;
  baseline_metrics?: string[];
  supports_release_cutoff?: boolean;
}
export interface MacroDataset extends MacroMetadata {
  version_count?: number;
  versions?: { data_version: string; stored_at: string }[];
  endpoint: string; name: string; symbol: string; source: string; frequency: string;
  fields: Record<string,string>; count: number; first: string | null; last: string | null;
  checked_at: string | null; status: string; data_version: string | null; missing_count: number | null;
}
export interface MacroOverview {
  schedule?: MacroSchedule;
  datasets: MacroDataset[];
  task: { task_id: string; status: string; started_at: string; finished_at: string | null } | null;
}
export interface MacroEvent {
  code: string; title: string; period: string | null;
  value: number | null; unit: string; conflict: boolean;
}
export interface MacroHistory extends MacroMetadata {
  include_baseline?: boolean;
  state: string; source: string; data_version: string | null; total_rows: number;
  point_in_time_verified: boolean; next_offset: number | null; fields: Record<string,string>;
  rows: (Record<string, unknown> & { events?: MacroEvent[] })[];
  integrity?: { missing_count: number | null; status: string; missing_sample?: string[]; valid_counts?: Record<string,number> };
  published_at?: string; checked_at?: string;
}
export const getMacroOverview = () => request<MacroOverview>("/macro");
export const getMacroHistory = (params: URLSearchParams) => request<MacroHistory>("/macro/history?" + params);
export const updateMacroDatabase = (mode: "incremental" | "full") =>
  request<{ task_id: string }>("/macro/sync", { method: "POST", body: JSON.stringify({ mode }) });
export const updateMacroSchedule = (enabled: boolean, interval_hours: MacroInterval) =>
  request<MacroSchedule>("/macro/schedule", { method: "POST", body: JSON.stringify({ enabled, interval_hours }) });
