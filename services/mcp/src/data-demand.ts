import { marketValidation } from "./market-validation.js";
import { qualifiedFundWindow, qualifiedScopes } from "./qualified-scopes.js";
import { isWriteRequest, unknownWriteResult } from "./write-outcome.js";

const BACKEND_TIMEOUT_MS = 8000;

type Fetcher = (input: string, init?: RequestInit) => Promise<Response>;
export type DataDemandLookup = { demand_id: string } | { job_id: string } | { idempotency_key: string };
export type DataDemandRequest = Record<string, unknown>;
export type DataDemandResult = { content: Array<{ type: "text"; text: string }>; isError: boolean };

function result(payload: unknown, isError: boolean): DataDemandResult {
  return { content: [{ type: "text", text: JSON.stringify(payload) }], isError };
}

function errorStatus(status: number): string {
  if (status === 403) return "data_demand_forbidden";
  if (status === 404) return "data_demand_not_found";
  if (status === 409) return "data_demand_conflict";
  if (status === 422) return "data_demand_invalid";
  return "data_demand_unavailable";
}

const eventKinds = ["fund_holdings_research", "fund_dividend_research", "etf_split_research"] as const;
type FundEventKind = typeof eventKinds[number];

type ConversationResearchScope = {
  purpose: "research";
  scope_kind: "conversation_research" | "conversation_index_history" | "conversation_index_valuation" | "capability";
  capability_id?: "index_daily" | "index_valuation" | "fund_nav_research" | "etf_price_share_research"
    | "sw2021_comparison" | "sw2021_breadth" | "cn_macro_release_research" | "market_series" | FundEventKind;
  symbols: string[];
  start_date?: string;
  end_date?: string;
  fields?: string[];
  industry_code?: string | null;
  as_of_date?: string;
  data_requirements?: Record<string, unknown>;
};

const INDEX_VALUATION_FIELDS = ["pe", "pe_ttm", "pb"] as const;

function validIndexValuationFields(value: unknown): value is string[] {
  return Array.isArray(value) && value.length >= 1 && value.length <= INDEX_VALUATION_FIELDS.length
    && value.every((field) => typeof field === "string" && INDEX_VALUATION_FIELDS.includes(field as typeof INDEX_VALUATION_FIELDS[number]))
    && new Set(value).size === value.length;
}

function conversationResearchRequest(init: RequestInit): ConversationResearchScope | undefined {
  if (init.method?.toUpperCase() !== "POST" || typeof init.body !== "string") return undefined;
  try {
    const body = JSON.parse(init.body) as Record<string, unknown>;
    if (body.purpose !== "research" || !["conversation_research", "conversation_index_history", "conversation_index_valuation", "capability"].includes(String(body.scope_kind))
        || !Array.isArray(body.symbols) || !body.symbols.every((symbol) => typeof symbol === "string")
        || (body.capability_id === "cn_macro_release_research" ? typeof body.as_of_date !== "string"
          : typeof body.start_date !== "string" || typeof body.end_date !== "string")) return undefined;
    if (body.scope_kind === "capability" && !["index_daily", "index_valuation", "fund_nav_research", "etf_price_share_research",
      "sw2021_comparison", "sw2021_breadth", "cn_macro_release_research", "market_series", ...eventKinds].includes(String(body.capability_id))) return undefined;
    if ((body.scope_kind === "conversation_index_valuation" || body.capability_id === "index_valuation")
        && (body.symbols.length !== 1 || !qualifiedScopes.index_valuation.includes(body.symbols[0]) || !validIndexValuationFields(body.fields))) return undefined;
    return body as ConversationResearchScope;
  } catch { return undefined; }
}

function validResearchRequirements(value: unknown): value is Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const requirements = value as Record<string, unknown>;
  if (Object.keys(requirements).some((key) => !["daily_basic", "fundamentals"].includes(key))) return false;
  return ["daily_basic", "fundamentals"].every((key) => requirements[key] === undefined
    || Array.isArray(requirements[key]) && (requirements[key] as unknown[]).length <= 12
      && (requirements[key] as unknown[]).every((item) => typeof item === "string"));
}

function canonicalResearchRequirements(value: Record<string, unknown>): string {
  return JSON.stringify(Object.keys(value).sort().map((key) => {
    const item = value[key];
    return [key, Array.isArray(item) ? (item as string[]).slice().sort() : item];
  }));
}

function canonicalDate(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value.replaceAll("-", "");
  if (/^\d{8}$/.test(value)) return value;
  return undefined;
}

function validNoJobPreparation(payload: Record<string, unknown>, request: ConversationResearchScope): boolean {
  if (Object.keys(payload).join(",") !== "preparation") return false;
  const preparation = payload.preparation;
  if (!preparation || typeof preparation !== "object" || Array.isArray(preparation)) return false;
  const result = preparation as Record<string, unknown>;
  const keys = Object.keys(result).sort();
  if (!(keys.join(",") === "request_id,scope,status"
      || keys.join(",") === "error,request_id,scope,status")) return false;
  const indexHistory = request.scope_kind === "conversation_index_history" || request.capability_id === "index_daily";
  const indexValuation = request.scope_kind === "conversation_index_valuation" || request.capability_id === "index_valuation";
  if (request.capability_id === "market_series") {
    const scope = result.scope as Record<string, unknown> | null;
    return result.request_id === null && ["ready", "empty", "not_published"].includes(String(result.status))
      && scope !== null && typeof scope === "object" && !Array.isArray(scope)
      && Object.keys(scope).sort().join(",") === "asset_type,capability_id,end_date,fields,start_date,symbols,use_case"
      && scope.asset_type === "series" && scope.capability_id === request.capability_id && scope.use_case === "research"
      && scope.start_date === request.start_date && scope.end_date === request.end_date
      && request.symbols.length === 1 && Array.isArray(scope.symbols) && scope.symbols.length === 1
      && scope.symbols[0] === request.symbols[0]
      && Array.isArray(request.fields) && request.fields.length === 1 && Array.isArray(scope.fields)
      && scope.fields.length === 1 && scope.fields[0] === request.fields[0];
  }
  if (request.capability_id === "cn_macro_release_research") {
    const scope = result.scope as Record<string, unknown> | null;
    return result.request_id === null && ["ready", "not_published"].includes(String(result.status))
      && scope !== null && typeof scope === "object" && !Array.isArray(scope)
      && Object.keys(scope).sort().join(",") === "as_of_date,asset_type,capability_id,end_date,start_date,symbols,use_case"
      && scope.asset_type === "macro" && scope.capability_id === request.capability_id && scope.use_case === "research"
      && scope.start_date === qualifiedScopes.macro.start_date && scope.end_date === qualifiedScopes.macro.end_date
      && request.symbols.length === 1 && request.symbols[0] === "CN_MACRO"
      && Array.isArray(scope.symbols) && scope.symbols.length === 1 && scope.symbols[0] === "CN_MACRO"
      && canonicalDate(request.as_of_date) !== undefined
      && canonicalDate(scope.as_of_date) === canonicalDate(request.as_of_date);
  }
  const swComparison = request.capability_id === "sw2021_comparison";
  if (swComparison || request.capability_id === "sw2021_breadth") {
    const scope = result.scope as Record<string, unknown> | null;
    const selected = request.industry_code === "aggregate" ? undefined : request.industry_code ?? undefined;
    const fields = [
      "asset_type", "capability_id", "end_date", "start_date", "symbols", "use_case",
      ...(swComparison ? ["fields"] : selected ? ["industry_code"] : []),
    ].sort();
    return result.request_id === null
      && ["ready", "not_published", "no_sessions", "insufficient_sessions", "unsupported_scope"].includes(String(result.status))
      && scope !== null && typeof scope === "object" && !Array.isArray(scope)
      && Object.keys(scope).sort().join(",") === fields.join(",")
      && scope.asset_type === "industry" && scope.use_case === "research"
      && scope.capability_id === request.capability_id
      && Array.isArray(scope.symbols) && scope.symbols.length === 1 && scope.symbols[0] === "SW2021"
      && request.symbols.length === 1 && request.symbols[0] === "SW2021"
      && canonicalDate(scope.start_date) === canonicalDate(request.start_date)
      && canonicalDate(scope.end_date) === canonicalDate(request.end_date)
      && (swComparison
        ? Array.isArray(scope.fields) && Array.isArray(request.fields)
          && scope.fields.length === request.fields.length
          && new Set(scope.fields).size === scope.fields.length
          && request.fields.every(field => (scope.fields as unknown[]).includes(field))
        : scope.industry_code === selected);
  }
  if (request.capability_id && eventKinds.some(kind => kind === request.capability_id)) {
    const kind = request.capability_id as FundEventKind;
    const scope = result.scope as Record<string, unknown> | null;
    const disclosure = kind !== "etf_split_research";
    const fields = `${disclosure ? "as_of_date," : ""}asset_type,capability_id,end_date,start_date,symbols,use_case`;
    const cutoff = canonicalDate(request.as_of_date);
    const symbol = request.symbols[0];
    if (!request.start_date || !request.end_date
        || !qualifiedFundWindow(kind, symbol, request.start_date, request.end_date)) return false;
    return result.request_id === null && (result.status === "ready" || (disclosure && result.status === "not_disclosed"))
      && scope !== null && typeof scope === "object" && !Array.isArray(scope)
      && Object.keys(scope).sort().join(",") === fields
      && scope.asset_type === "fund" && scope.use_case === "research" && scope.capability_id === kind
      && canonicalDate(scope.start_date) === canonicalDate(request.start_date)
      && canonicalDate(scope.end_date) === canonicalDate(request.end_date)
      && (!disclosure || (cutoff !== undefined && canonicalDate(scope.as_of_date) === cutoff))
      && request.symbols.length === 1 && request.symbols[0] === symbol
      && Array.isArray(scope.symbols) && scope.symbols.length === 1 && scope.symbols[0] === symbol;
  }
  const fundNav = request.capability_id === "fund_nav_research";
  if (fundNav || request.capability_id === "etf_price_share_research") {
    const scope = result.scope as Record<string, unknown> | null;
    const fields = fundNav ? "as_of_date,asset_type,end_date,nav_basis,start_date,symbols,use_case"
      : "asset_type,end_date,start_date,symbols,use_case";
    const symbol = qualifiedScopes.funds[fundNav ? "fund_nav_research" : "etf_price_share_research"].symbol;
    const start = canonicalDate(request.start_date);
    const end = canonicalDate(request.end_date);
    return result.request_id === null && typeof result.status === "string"
      && ["ready", "not_published", "no_sessions", "insufficient_sessions", "fund_too_many_sessions"].includes(result.status)
      && (result.status !== "fund_too_many_sessions" || result.error === undefined)
      && start !== undefined && end !== undefined && start <= end
      && scope !== null && typeof scope === "object" && !Array.isArray(scope)
      && Object.keys(scope).sort().join(",") === fields
      && scope.asset_type === "fund" && scope.use_case === "research"
      && canonicalDate(scope.start_date) === start && canonicalDate(scope.end_date) === end
      && (!fundNav || (scope.nav_basis === "unit_nav" && canonicalDate(scope.as_of_date) === canonicalDate(scope.end_date)))
      && request.symbols.length === 1 && request.symbols[0] === symbol
      && Array.isArray(scope.symbols) && scope.symbols.length === 1 && scope.symbols[0] === symbol;
  }
  const states = indexHistory || indexValuation ? ["ready", "not_published", "no_sessions"] : ["ready", "not_published"];
  if (result.request_id !== null || !states.includes(result.status as string)) return false;
  if (result.error !== undefined && (typeof result.error !== "string" || result.error.length > 240
      || /[\u0000-\u001f\u007f]/.test(result.error))) return false;
  const scope = result.scope;
  if (!scope || typeof scope !== "object" || Array.isArray(scope)) return false;
  const scopeValue = scope as Record<string, unknown>;
  const fields = `${indexHistory || indexValuation ? "asset_type," : ""}data_requirements,end_date,start_date,symbols,use_case`;
  if (Object.keys(scopeValue).sort().join(",") !== fields
      || ((indexHistory || indexValuation) && scopeValue.asset_type !== "index")
      || scopeValue.use_case !== "research"
      || canonicalDate(scopeValue.start_date) !== canonicalDate(request.start_date)
      || canonicalDate(scopeValue.end_date) !== canonicalDate(request.end_date)
      || !Array.isArray(scopeValue.symbols)
      || !scopeValue.symbols.every((symbol) => typeof symbol === "string" && /^\d{6}\.(?:SH|SZ|BJ)$/.test(symbol))
      || (indexValuation
        ? !validIndexValuationRequirements(scopeValue.data_requirements, request.fields)
        : !validResearchRequirements(scopeValue.data_requirements))) return false;
  if (indexHistory && Object.keys(scopeValue.data_requirements as Record<string, unknown>).length !== 0) return false;
  if (request.data_requirements !== undefined && (!validResearchRequirements(request.data_requirements)
      || canonicalResearchRequirements(scopeValue.data_requirements as Record<string, unknown>)
        !== canonicalResearchRequirements(request.data_requirements))) return false;
  const requestedSymbols = [...request.symbols].sort();
  const returnedSymbols = (scopeValue.symbols as string[]).slice().sort();
  return returnedSymbols.length === requestedSymbols.length
    && returnedSymbols.every((symbol, index) => symbol === requestedSymbols[index]);
}

function validIndexValuationRequirements(value: unknown, expectedFields: unknown): boolean {
  if (!value || typeof value !== "object" || Array.isArray(value) || !validIndexValuationFields(expectedFields)) return false;
  const requirements = value as Record<string, unknown>;
  if (Object.keys(requirements).join(",") !== "index_valuation" || !validIndexValuationFields(requirements.index_valuation)) return false;
  const actual = (requirements.index_valuation as string[]).slice().sort();
  const expected = expectedFields.slice().sort();
  return actual.length === expected.length && actual.every((field, index) => field === expected[index]);
}

export function unknownDemand(init: RequestInit, path: string) {
  const response = unknownWriteResult(init);
  const body = JSON.parse(response.content[0].text);
  const cancelledId = /^\/v1\/agent\/data-demands\/(datademand_[0-9a-f]{32})\/cancel$/.exec(path)?.[1];
  if (cancelledId) body.reconciliation = {
    tool: "byq_data_demand_get", arguments: { job_id: cancelledId },
  };
  else if (typeof body.idempotency_key === "string") body.reconciliation = {
    tool: "byq_data_demand_get", arguments: { idempotency_key: body.idempotency_key },
  };
  return result(body, false);
}

async function requestDataDemand(
  backendUrl: string, path: string, init: RequestInit, fetcher: Fetcher,
): Promise<DataDemandResult> {
  try {
    const response = await fetcher(`${backendUrl}${path}`, {
      ...init,
      headers: { "content-type": "application/json", ...(init.headers ?? {}) },
      signal: AbortSignal.timeout(BACKEND_TIMEOUT_MS),
    });
    if (isWriteRequest(init) && response.status >= 500) return unknownDemand(init, path);
    let payload: unknown;
    try { payload = await response.json(); } catch {
      if (isWriteRequest(init) && response.ok) return unknownDemand(init, path);
      return result({ service: "beyondquant-mcp", status: "error", backend: { status: "invalid_response" } }, true);
    }
    if (payload === null || typeof payload !== "object" || Array.isArray(payload)) {
      if (isWriteRequest(init) && response.ok) return unknownDemand(init, path);
      return result({ service: "beyondquant-mcp", status: "error", backend: { status: "invalid_response" } }, true);
    }
    if (!response.ok) {
      const detail = (payload as { detail?: { code?: unknown } }).detail;
      const admission = detail?.code;
      if (response.status === 409 && path === "/v1/agent/data-demands" && conversationResearchRequest(init)
          && (admission === "research_sync_paused" || admission === "research_sync_capacity_reached"
              || admission === "research_sync_stopping" || admission === "research_group_full"
              || admission === "research_preparation_busy")) {
        // The Backend fenced admission before persisting any demand or repair.
        return result({ service: "beyondquant-mcp", status: "ok",
          preparation: { request_id: null, status: admission } }, false);
      }
      return result({ service: "beyondquant-mcp", status: "error",
        backend: { status: errorStatus(response.status), http_status: response.status,
          ...(conversationResearchRequest(init) ? marketValidation(response.status, payload) : {}) } }, true);
    }
    const value = payload as Record<string, any>;
    if (!path.endsWith("/data-demand-notifications")) {
      const byKey = path.includes("/by-key/");
      const researchRequest = path === "/v1/agent/data-demands" ? conversationResearchRequest(init) : undefined;
      if (researchRequest && validNoJobPreparation(value, researchRequest)) {
        return result({ service: "beyondquant-mcp", status: "ok", ...payload }, false);
      }
      const demand = value.demand;
      const valid = demand?.schema_version === "data-demand.v1"
        && typeof demand.demand_id === "string" && /^datademand_[0-9a-f]{32}$/.test(demand.demand_id);
      const taskBound = demand?.task_id !== undefined && demand?.task_id !== null;
      const job = demand?.job;
      const businessJob = value.business_job;
      const jobFields = ["job_id", "workspace_id", "type", "status", "progress", "input_ref", "result_ref", "error", "created_at", "started_at", "finished_at"];
      const validJob = (candidate: any) => candidate !== null && typeof candidate === "object" && !Array.isArray(candidate)
        && Object.keys(candidate).sort().join(",") === [...jobFields].sort().join(",")
        && candidate.job_id === demand.demand_id && typeof candidate.workspace_id === "string" && candidate.workspace_id.length > 0
        && candidate.type === "DATA_IMPORT" && ["QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"].includes(candidate.status)
        && (candidate.progress === null || typeof candidate.progress === "number" && Number.isFinite(candidate.progress) && candidate.progress >= 0 && candidate.progress <= 100)
        && (candidate.input_ref === null || typeof candidate.input_ref === "string")
        && (candidate.result_ref === null || typeof candidate.result_ref === "string")
        && (candidate.error === null || typeof candidate.error === "object" && !Array.isArray(candidate.error))
        && typeof candidate.created_at === "string"
        && (candidate.started_at === null || typeof candidate.started_at === "string")
        && (candidate.finished_at === null || typeof candidate.finished_at === "string");
      const jobValid = taskBound && validJob(job) && validJob(businessJob)
        && job.workspace_id === businessJob.workspace_id && job.status === businessJob.status
        && job.progress === businessJob.progress && job.input_ref === businessJob.input_ref
        && job.result_ref === businessJob.result_ref && JSON.stringify(job.error) === JSON.stringify(businessJob.error)
        && job.created_at === businessJob.created_at && job.started_at === businessJob.started_at
        && job.finished_at === businessJob.finished_at;
      if (!(byKey && value.state === "not_found" && Object.keys(value).length === 1)
          && (!valid || byKey && value.state !== "confirmed"
              || taskBound && (typeof demand.task_id !== "string" || !/^task_[0-9a-f]{32}$/.test(demand.task_id) || !jobValid)
              || !isWriteRequest(init) && !byKey && demand.demand_id !== path.split("/").at(-1))) {
        if (isWriteRequest(init)) return unknownDemand(init, path);
        return result({ service: "beyondquant-mcp", status: "error", backend: { status: "invalid_response" } }, true);
      }
    }
    return result({ service: "beyondquant-mcp", status: "ok", ...payload }, false);
  } catch {
    if (isWriteRequest(init)) return unknownDemand(init, path);
    return result({ service: "beyondquant-mcp", status: "error", backend: { status: "unreachable" } }, true);
  }
}

export function fetchByqDataDemandCreate(
  backendUrl: string, request: DataDemandRequest, fetcher: Fetcher = fetch,
): Promise<DataDemandResult> {
  return requestDataDemand(backendUrl, "/v1/agent/data-demands", {
    method: "POST", body: JSON.stringify(request),
  }, fetcher);
}

export function fetchByqDataDemandGet(
  backendUrl: string, lookup: string | DataDemandLookup, fetcher: Fetcher = fetch,
): Promise<DataDemandResult> {
  const path = typeof lookup === "string" ? encodeURIComponent(lookup)
    : "demand_id" in lookup ? encodeURIComponent(lookup.demand_id)
    : "job_id" in lookup ? encodeURIComponent(lookup.job_id)
    : "by-key/" + encodeURIComponent(lookup.idempotency_key);
  return requestDataDemand(backendUrl, `/v1/agent/data-demands/${path}`, { method: "GET" }, fetcher);
}

export function fetchByqDataDemandCancel(
  backendUrl: string, jobId: string, fetcher: Fetcher = fetch,
): Promise<DataDemandResult> {
  return requestDataDemand(backendUrl, `/v1/agent/data-demands/${encodeURIComponent(jobId)}/cancel`,
    { method: "POST", body: "{}" }, fetcher);
}

export function fetchByqDataDemandNotifications(
  backendUrl: string, fetcher: Fetcher = fetch,
): Promise<DataDemandResult> {
  return requestDataDemand(backendUrl, "/v1/agent/data-demand-notifications", { method: "GET" }, fetcher);
}
