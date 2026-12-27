import assert from "node:assert/strict";

import {
  fetchByqDataDemandCancel,
  fetchByqDataDemandCreate,
  fetchByqDataDemandGet,
  fetchByqDataDemandNotifications,
} from "../src/data-demand.js";

const fetcher = async (url: string, init?: RequestInit): Promise<Response> => {
  assert.equal((init?.headers as Record<string, string> | undefined)?.authorization, undefined);
  if (url.endsWith("/v1/agent/data-demands") && init?.method === "POST") {
    const body = JSON.parse(String(init.body)) as Record<string, unknown>;
    assert.equal(body.stock_pool_snapshot_id, "stock_pool_snapshot_1");
    assert.equal(body.purpose, "machine_learning");
    return new Response(JSON.stringify({ demand: { schema_version: "data-demand.v1", demand_id: "datademand_0123456789abcdef0123456789abcdef", status: "queued" }, created: true }), { status: 202 });
  }
  if (url.endsWith("/v1/agent/data-demand-notifications")) {
    return new Response(JSON.stringify({ notifications: [{ demand_id: "datademand_0123456789abcdef0123456789abcdef", status: "ready" }] }), { status: 200 });
  }
  assert.match(url, /\/v1\/agent\/data-demands\/datademand_/);
  return new Response(JSON.stringify({ demand: { schema_version: "data-demand.v1", demand_id: "datademand_0123456789abcdef0123456789abcdef", status: "ready" } }), { status: 200 });
};

const created = await fetchByqDataDemandCreate("http://backend:8000", {
  purpose: "machine_learning", stock_pool_snapshot_id: "stock_pool_snapshot_1",
  start_date: "2023-01-01", end_date: "2026-08-28", idempotency_key: "demand-1",
}, fetcher);
assert.equal(created.isError, false);

const read = await fetchByqDataDemandGet(
  "http://backend:8000", "datademand_0123456789abcdef0123456789abcdef", fetcher,
);
assert.equal(read.isError, false);
assert.match(read.content[0].text, /"status":"ready"/);

const demandId = "datademand_" + "c".repeat(32);
const taskId = "task_" + "d".repeat(32);
const businessJob = {
  job_id: demandId, workspace_id: "workspace_" + "e".repeat(32), type: "DATA_IMPORT",
  status: "QUEUED", progress: 0, input_ref: "f".repeat(64), result_ref: null,
  error: null, created_at: "2026-09-28T00:00:00+00:00", started_at: null, finished_at: null,
};
const taskBoundDemand = {
  schema_version: "data-demand.v1", demand_id: demandId, task_id: taskId, status: "queued",
  job: businessJob,
};
const taskFetcher = async (url: string, init?: RequestInit): Promise<Response> => {
  if (url.endsWith("/v1/agent/data-demands") && init?.method === "POST") {
    const request = JSON.parse(String(init.body)) as Record<string, unknown>;
    assert.equal(request.task_id, taskId);
    assert.equal(request.idempotency_key, "task-demand-1");
    return Response.json({ demand: taskBoundDemand, business_job: businessJob, created: true }, { status: 202 });
  }
  assert.equal(url, `http://backend/v1/agent/data-demands/${demandId}`);
  return Response.json({ demand: taskBoundDemand, business_job: businessJob });
};
const taskCreate = await fetchByqDataDemandCreate("http://backend", {
  purpose: "research", task_id: taskId, stock_pool_snapshot_id: "pool_snapshot_1",
  start_date: "2026-01-01", end_date: "2026-01-31", idempotency_key: "task-demand-1",
}, taskFetcher);
assert.equal(taskCreate.isError, false);
assert.match(taskCreate.content[0].text, /"type":"DATA_IMPORT"/);

const conversationResearchRequest = {
  purpose: "research", scope_kind: "conversation_research",
  symbols: ["600036.SH", "000001.SZ"], start_date: "2026-11-18", end_date: "2026-11-18",
  data_requirements: { daily_basic: ["pe_ttm"] }, idempotency_key: "conversation-research-1",
};
const readyScope = {
  symbols: conversationResearchRequest.symbols, start_date: "20261118",
  end_date: "20261118", use_case: "research",
  data_requirements: conversationResearchRequest.data_requirements,
};
const readyWithoutJob = await fetchByqDataDemandCreate("http://backend", conversationResearchRequest,
  async (url, init) => {
    assert.equal(url, "http://backend/v1/agent/data-demands");
    assert.equal(init?.method, "POST");
    assert.deepEqual(JSON.parse(String(init?.body)), conversationResearchRequest);
    return Response.json({ preparation: { request_id: null, status: "ready", scope: readyScope } });
  });
assert.equal(readyWithoutJob.isError, false);
assert.equal(JSON.parse(readyWithoutJob.content[0].text).preparation.status, "ready");

const notPublished = await fetchByqDataDemandCreate("http://backend", conversationResearchRequest,
  async () => Response.json({ preparation: {
    request_id: null, status: "not_published", error: "coverage_not_published", scope: readyScope,
  } }));
assert.equal(notPublished.isError, false);
assert.equal(JSON.parse(notPublished.content[0].text).preparation.status, "not_published");

const indexRequest = {
  purpose: "research", scope_kind: "conversation_index_history", symbols: ["000300.SH", "000905.SH"],
  start_date: "2016-11-25", end_date: "2026-11-24", idempotency_key: "conversation-index-1",
};
const indexScope = {
  asset_type: "index", symbols: indexRequest.symbols, start_date: "20161125", end_date: "20261124",
  use_case: "research", data_requirements: {},
};
const indexReady = await fetchByqDataDemandCreate("http://backend", indexRequest, async () =>
  Response.json({ preparation: { request_id: null, status: "ready", scope: indexScope } }));
assert.equal(JSON.parse(indexReady.content[0].text).preparation.status, "ready");
const closedIndex = await fetchByqDataDemandCreate("http://backend", indexRequest, async () =>
  Response.json({ preparation: { request_id: null, status: "no_sessions", scope: indexScope } }));
assert.equal(JSON.parse(closedIndex.content[0].text).preparation.status, "no_sessions");
const wrongIndexScope = await fetchByqDataDemandCreate("http://backend", indexRequest, async () =>
  Response.json({ preparation: { request_id: null, status: "ready", scope: { ...indexScope, asset_type: "stock" } } }));
assert.equal(JSON.parse(wrongIndexScope.content[0].text).status, "outcome_unknown");

const indexValuationRequest = {
  purpose: "research", scope_kind: "conversation_index_valuation", symbols: ["000905.SH"],
  start_date: "2021-11-29", end_date: "2026-11-24", fields: ["pe_ttm", "pb", "pe"],
  idempotency_key: "conversation-index-valuation-1",
};
const indexValuationScope = {
  asset_type: "index", symbols: indexValuationRequest.symbols, start_date: "20211129", end_date: "20261124",
  use_case: "research", data_requirements: { index_valuation: ["pb", "pe", "pe_ttm"] },
};
const indexValuationReady = await fetchByqDataDemandCreate("http://backend", indexValuationRequest, async (url, init) => {
  assert.equal(url, "http://backend/v1/agent/data-demands");
  assert.deepEqual(JSON.parse(String(init?.body)), indexValuationRequest,
    "the MCP forwards selected valuation fields in caller order for Backend canonicalization");
  return Response.json({ preparation: { request_id: null, status: "ready", scope: indexValuationScope } });
});
assert.equal(JSON.parse(indexValuationReady.content[0].text).preparation.status, "ready");
const capabilityDaily = { ...indexRequest, scope_kind: "capability", capability_id: "index_daily",
  idempotency_key: "capability-index-daily-1" };
const capabilityReady = await fetchByqDataDemandCreate("http://backend", capabilityDaily,
  async (url, init) => {
    assert.deepEqual(JSON.parse(String(init?.body)), capabilityDaily);
    return Response.json({ preparation: { request_id: null, status: "ready", scope: indexScope } });
  });
assert.equal(JSON.parse(capabilityReady.content[0].text).preparation.status, "ready");
const capabilityValuation = { ...indexValuationRequest, scope_kind: "capability",
  capability_id: "index_valuation", idempotency_key: "capability-index-valuation-1" };
const capabilityValuationReady = await fetchByqDataDemandCreate("http://backend", capabilityValuation,
  async () => Response.json({ preparation: { request_id: null, status: "ready", scope: indexValuationScope } }));
assert.equal(JSON.parse(capabilityValuationReady.content[0].text).preparation.status, "ready");
const capabilityWrongFields = await fetchByqDataDemandCreate("http://backend", capabilityValuation,
  async () => Response.json({ preparation: { request_id: null, status: "ready", scope: indexScope } }));
assert.equal(JSON.parse(capabilityWrongFields.content[0].text).status, "outcome_unknown");
const wrongIndexValuationScope = await fetchByqDataDemandCreate("http://backend", indexValuationRequest, async () =>
  Response.json({ preparation: { request_id: null, status: "ready", scope: {
    ...indexValuationScope, data_requirements: { index_valuation: ["pb", "pe"] },
  } } }));
assert.equal(JSON.parse(wrongIndexValuationScope.content[0].text).status, "outcome_unknown");

const etfScope = {
  asset_type: "fund", use_case: "research", symbols: ["512480.SH"],
  start_date: "20261127", end_date: "20261203",
};
const etfRequest = {
  scope_kind: "capability", capability_id: "etf_price_share_research", purpose: "research",
  symbols: etfScope.symbols, start_date: "2026-11-27", end_date: "2026-12-03", idempotency_key: "etf-ready-test",
};
const etfReady = await fetchByqDataDemandCreate("http://backend", etfRequest,
  async () => Response.json({ preparation: { request_id: null, status: "ready", scope: etfScope } }));
assert.equal(JSON.parse(etfReady.content[0].text).preparation.status, "ready");
const etfWrongReceipt = await fetchByqDataDemandCreate("http://backend", etfRequest,
  async () => Response.json({ preparation: { request_id: null, status: "ready", scope: {
    ...etfScope, nav_basis: "unit_nav",
  } } }));
assert.equal(JSON.parse(etfWrongReceipt.content[0].text).status, "outcome_unknown");

const longEtf = { ...etfRequest, start_date: "2026-10-16", end_date: "2026-12-14" };
const longScope = { ...etfScope, start_date: "20261016", end_date: "20261214" };
const overLimit = { request_id: null, status: "fund_too_many_sessions", scope: longScope };
const noJob = await fetchByqDataDemandCreate("http://backend", longEtf,
  async () => Response.json({ preparation: overLimit }, { status: 202 }));
assert.deepEqual(JSON.parse(noJob.content[0].text).preparation, overLimit);
for (const invalid of [
  { ...overLimit, request_id: "unexpected" },
  { ...overLimit, scope: { ...longScope, symbols: ["015915.OF"] } },
  { ...overLimit, scope: { ...longScope, end_date: "20261213" } },
  { ...overLimit, scope: { ...longScope, nav_basis: "unit_nav" } },
  { ...overLimit, extra: true },
]) {
  const result = await fetchByqDataDemandCreate("http://backend", longEtf,
    async () => Response.json({ preparation: invalid }, { status: 202 }));
  assert.equal(JSON.parse(result.content[0].text).status, "outcome_unknown");
}

const swRequest = {
  scope_kind: "capability", capability_id: "sw2021_breadth", purpose: "research",
  symbols: ["SW2021"], start_date: "2026-11-27", end_date: "2026-12-03", industry_code: "801010.SI",
  idempotency_key: "breadth-preopen-test",
};
const swScope = {
  asset_type: "industry", capability_id: swRequest.capability_id, symbols: swRequest.symbols,
  start_date: "20261127", end_date: "20261203", industry_code: swRequest.industry_code, use_case: "research",
};
const swNotPublished = await fetchByqDataDemandCreate("http://backend", swRequest,
  async () => Response.json({ preparation: { request_id: null, status: "not_published", scope: swScope } }));
assert.equal(JSON.parse(swNotPublished.content[0].text).preparation.status, "not_published");
const swWrongCode = await fetchByqDataDemandCreate("http://backend", swRequest,
  async () => Response.json({ preparation: { request_id: null, status: "ready",
    scope: { ...swScope, industry_code: "801020.SI" },
  } }));
assert.equal(JSON.parse(swWrongCode.content[0].text).status, "outcome_unknown");

const eventDemand = {
  scope_kind: "capability", purpose: "research", symbols: ["512480.SH"], capability_id: "fund_holdings_research",
  start_date: "2024-12-31", end_date: "2024-12-31", as_of_date: "2025-01-21", idempotency_key: "holdings-cutoff-test",
};
const eventScope = {
  asset_type: "fund", use_case: "research", capability_id: eventDemand.capability_id, symbols: eventDemand.symbols,
  start_date: "20241231", end_date: "20241231", as_of_date: "20250121",
};
const undisclosed = await fetchByqDataDemandCreate("http://backend", eventDemand, async () =>
  Response.json({ preparation: { request_id: null, status: "not_disclosed", scope: eventScope } }));
assert.equal(JSON.parse(undisclosed.content[0].text).preparation.status, "not_disclosed");
const futureEvent = await fetchByqDataDemandCreate("http://backend", eventDemand, async () =>
  Response.json({ preparation: { request_id: null, status: "ready", scope: { ...eventScope, as_of_date: "20250122" } } }));
assert.equal(JSON.parse(futureEvent.content[0].text).status, "outcome_unknown");

const mismatchedNoJobScope = await fetchByqDataDemandCreate("http://backend", conversationResearchRequest,
  async () => Response.json({ preparation: {
    request_id: null, status: "ready", scope: { ...readyScope, symbols: ["000002.SZ"] },
  } }));
assert.equal(JSON.parse(mismatchedNoJobScope.content[0].text).status, "outcome_unknown");

const unexpectedNoJobRequirement = await fetchByqDataDemandCreate("http://backend", conversationResearchRequest,
  async () => Response.json({ preparation: {
    request_id: null, status: "ready",
    scope: { ...readyScope, data_requirements: { ...readyScope.data_requirements, provider_token: "secret" } },
  } }));
assert.equal(JSON.parse(unexpectedNoJobRequirement.content[0].text).status, "outcome_unknown");
assert.doesNotMatch(unexpectedNoJobRequirement.content[0].text, /secret|provider_token/);

const legacyPreparationShape = await fetchByqDataDemandCreate("http://backend", {
  purpose: "research", stock_pool_snapshot_id: "stock_pool_snapshot_1",
  start_date: "2026-11-18", end_date: "2026-11-18", idempotency_key: "legacy-scope-1",
}, async () => Response.json({ preparation: { request_id: null, status: "ready", scope: readyScope } }));
assert.equal(JSON.parse(legacyPreparationShape.content[0].text).status, "outcome_unknown");

const taskRead = await fetchByqDataDemandGet("http://backend", { job_id: demandId }, taskFetcher);
assert.equal(taskRead.isError, false);
assert.match(taskRead.content[0].text, /"business_job"/);
const invalidTaskRead = await fetchByqDataDemandGet("http://backend", { job_id: demandId }, async () =>
  Response.json({ demand: taskBoundDemand, business_job: { ...businessJob, status: "SUCCEEDED" } }));
assert.equal(invalidTaskRead.isError, true);

const cancelledJob = { ...businessJob, status: "CANCELLED", finished_at: "2026-09-28T00:01:00+00:00" };
const cancelledDemand = { ...taskBoundDemand, status: "cancelled", job: cancelledJob };
const cancelled = await fetchByqDataDemandCancel("http://backend", demandId, async (url, init) => {
  assert.equal(url, `http://backend/v1/agent/data-demands/${demandId}/cancel`);
  assert.equal(init?.method, "POST");
  return Response.json({ demand: cancelledDemand, business_job: cancelledJob });
});
assert.equal(cancelled.isError, false);
assert.match(cancelled.content[0].text, /"status":"CANCELLED"/);
const uncertainCancel = await fetchByqDataDemandCancel("http://backend", demandId, async () => {
  throw new Error("private lost cancel response");
});
assert.equal(uncertainCancel.isError, false);
assert.deepEqual(JSON.parse(uncertainCancel.content[0].text).reconciliation, {
  tool: "byq_data_demand_get", arguments: { job_id: demandId },
});

const inbox = await fetchByqDataDemandNotifications("http://backend:8000", fetcher);
assert.equal(inbox.isError, false);
assert.match(inbox.content[0].text, /notifications/);

const forbidden = await fetchByqDataDemandCreate("http://backend:8000", {}, async () =>
  new Response(JSON.stringify({ detail: "admin token /var/lib/private" }), { status: 403 }),
);
assert.equal(forbidden.isError, true);
assert.match(forbidden.content[0].text, /data_demand_forbidden/);
assert.doesNotMatch(forbidden.content[0].text, /var\/lib|token/i);

console.log("Data-demand MCP translation PASS: bounded create/get/inbox and safe errors");

let writes = 0;
const lost = await fetchByqDataDemandCreate('http://backend', { idempotency_key:'original' }, async () => {
  writes++; throw new Error('private lost reply');
});
assert.equal(writes, 1);
assert.deepEqual(JSON.parse(lost.content[0].text).reconciliation, {
  tool:'byq_data_demand_get', arguments:{idempotency_key:'original'},
});
const recovered = await fetchByqDataDemandGet('http://backend', {idempotency_key:'original'}, async (url, init) => {
  assert.equal(init?.method, 'GET');
  assert.equal(url, 'http://backend/v1/agent/data-demands/by-key/original');
  return Response.json({state:'confirmed', demand:{schema_version:'data-demand.v1', demand_id:'datademand_'+'a'.repeat(32)}});
});
assert.equal(recovered.isError, false);
const mismatched = await fetchByqDataDemandGet('http://backend', 'datademand_'+'a'.repeat(32), async () =>
  Response.json({demand:{schema_version:'data-demand.v1', demand_id:'datademand_'+'b'.repeat(32)}}));
assert.equal(mismatched.isError, true);

const pausedAdmission = await fetchByqDataDemandCreate("http://backend", {
  scope_kind: "capability", capability_id: "etf_price_share_research", purpose: "research",
  symbols: ["512480.SH"], start_date: "2026-11-30", end_date: "2026-12-03", idempotency_key: "paused-test",
}, async () => Response.json({ detail: { code: "research_sync_paused" } }, { status: 409 }));
assert.equal(pausedAdmission.isError, false);
assert.deepEqual(JSON.parse(pausedAdmission.content[0].text).preparation, {
  request_id: null, status: "research_sync_paused",
});

const seriesScope = { asset_type: "series", use_case: "research", capability_id: "market_series",
  symbols: ["CPI"], fields: ["cn_cpi"], start_date: "20250201", end_date: "20250228" };
for (const patch of [{}, { symbols: ["PPI"] }, { fields: ["cn_ppi"] }, { end_date: "20250301" }]) {
  const { asset_type, use_case, ...scope } = seriesScope;
  const preparation = await fetchByqDataDemandCreate("http://backend", {
    ...scope, purpose: use_case, scope_kind: "capability", idempotency_key: "series-no-job",
  }, async () => Response.json({ preparation: { request_id: null, scope: { ...seriesScope, ...patch }, status: "ready" } }));
  const receipt = JSON.parse(preparation.content[0].text);
  assert.equal(receipt.preparation?.status === "ready", !Object.keys(patch).length);
  if (Object.keys(patch).length) assert.equal(receipt.reconciliation?.arguments.idempotency_key, "series-no-job");
}

for (const code of ["research_preparation_busy", "research_group_full", "unclassified_conflict"]) {
  const refused = await fetchByqDataDemandCreate("http://backend", {
    scope_kind: "capability", capability_id: "sw2021_comparison", purpose: "research",
    symbols: ["SW2021"], fields: ["close"], start_date: "20260105", end_date: "20260109",
    idempotency_key: "group-refusal",
  }, async () => Response.json({ detail: { code } }, { status: 409 }));
  assert.equal(refused.isError, code === "unclassified_conflict");
  if (!refused.isError) assert.deepEqual(JSON.parse(refused.content[0].text).preparation,
    { request_id: null, status: code });
}

const screenFailure = await fetchByqDataDemandCreate("http://backend", {
  purpose: "research", scope_kind: "capability", capability_id: "market_series", fields: ["fund_screen"],
  symbols: ["医疗健康"], start_date: "20240101", end_date: "20250101", idempotency_key: "screen-once",
}, async () => Response.json({ detail: {
  code: "historical_date_required", field: "end_date", latest_allowed_date: "20241231", debug: "/tmp/private-token"
} }, { status: 422 }));
assert.equal(screenFailure.isError, true);
const issue = JSON.parse(screenFailure.content[0].text).backend;
assert.equal(issue.status, "data_demand_invalid");
assert.equal(issue.retry_same_request, false);
assert.equal(issue.validation.latest_allowed_date, "20241231");
assert.doesNotMatch(screenFailure.content[0].text, /private-token/);
