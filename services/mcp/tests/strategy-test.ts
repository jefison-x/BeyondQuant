import assert from "node:assert/strict";

import {
  fetchByqStrategyApprove,
  fetchByqStrategyDraftDelete,
  fetchByqStrategyDraftSave,
  fetchByqStrategyExport,
  fetchByqStrategyValidate,
  fetchByqStrategyVersionCreate,
  strategyValidationInputSchema,
} from "../src/strategy.js";

const taskId = "task_0123456789abcdef0123456789abcdef";
const artifactId = "artifact_0123456789abcdef0123456789abcdef";
for (const reason of ["domain_validation_failed", "correction_failed"]) {
  for (const field of ["strategy.script", "private-source-field"]) {
    const response = await fetchByqStrategyValidate("http://backend:8000", {}, async () => Response.json({ detail: {
      schema_version: "domain-call-admission.v1", state: "correctable_failure", reason,
      validation: { schema_version: "strategy-validation-problem.v1", field, code: "static_validation_failed",
        message: "private-source-value", allowed_values: ["private-source-value"] },
    } }, { status: 422 }));
    const value = JSON.parse(response.content[0].text).backend;
    assert.equal(value.admission.stop, reason === "correction_failed");
    assert.equal(value.admission.validation, undefined);
    assert.equal(value.validation?.field, field === "strategy.script" ? field : undefined);
    assert.equal(value.validation?.repair_limit, undefined);
    assert.equal(value.validation?.next_action,
      reason === "correction_failed" && field === "strategy.script" ? "stop_correction_failed" : undefined);
    assert.doesNotMatch(response.content[0].text, /private-source/);
  }
}
const request = {
  task_id: taskId,
  trace_id: "byq-trace-strategy-mcp",
  idempotency_key: "strategy-mcp-1",
};
const validStrategy = {
  strategy_id: "MomentumStrategy",
  name: "Momentum",
  category: "momentum",
  data_requirements: { benchmark: "000300.SH", daily_basic: ["pe_ttm", "pb"] },
  script: "class CustomStrategy:\n    def generate_signals(self, data, parameters):\n        return {}",
};
assert.equal(strategyValidationInputSchema.safeParse({ ...request, strategy: validStrategy }).success, true);
assert.equal(strategyValidationInputSchema.safeParse({
  ...request,
  strategy: {
    ...validStrategy,
    data_requirements: { index_valuation: { index_symbol: "000905.SH", fields: ["pe", "pe_ttm", "pb"] } },
  },
}).success, true);
for (const index_valuation of [
  { index_symbol: "000300.SH", fields: ["pe"] },
  { index_symbol: "000905.SH", fields: ["total_mv"] },
  { index_symbol: "000905.SH", fields: [] },
]) {
  assert.equal(strategyValidationInputSchema.safeParse({
    ...request,
    strategy: { ...validStrategy, data_requirements: { index_valuation } },
  }).success, false);
}
assert.equal(strategyValidationInputSchema.safeParse({
  ...request,
  strategy: { ...validStrategy, data_requirements: { daily_basic: ["not_a_byq_field"] } },
}).success, false);
assert.equal(strategyValidationInputSchema.safeParse({
  ...request,
  strategy: { ...validStrategy, untrusted_extension: true },
}).success, false);

const validated = await fetchByqStrategyValidate(
  "http://backend:8000",
  { ...request, strategy: validStrategy },
  async (url, init) => {
    assert.equal(url, "http://backend:8000/v1/research/strategies/validate");
    assert.equal(init?.method, "POST");
    assert.doesNotMatch(String(init?.body), /password|secret|token/i);
    assert.match(String(init?.body), /generate_signals/);
    assert.match(String(init?.body), /data_requirements/);
    return new Response(JSON.stringify({ validation: { success: true }, artifact: { artifact_id: artifactId } }), { status: 201 });
  },
);
assert.equal(validated.isError, false);
assert.match(validated.content[0].text, /"success":true/);

const draftSaved = await fetchByqStrategyDraftSave(
  "http://backend:8000",
  { ...request, strategy: validStrategy },
  async (url, init) => {
    assert.equal(url, "http://backend:8000/v1/research/strategies/drafts");
    assert.equal(init?.method, "POST");
    assert.doesNotMatch(String(init?.body), /password|secret|token/i);
    return new Response(JSON.stringify({ artifact: { artifact_id: artifactId, kind: "strategy_draft", status: "draft" }, validation: { success: true } }), { status: 201 });
  },
);
assert.equal(draftSaved.isError, false);
assert.match(draftSaved.content[0].text, /strategy_draft/);

const draftDeleted = await fetchByqStrategyDraftDelete(
  "http://backend:8000",
  artifactId,
  async (url, init) => {
    assert.equal(url, `http://backend:8000/v1/research/strategies/drafts/${artifactId}`);
    assert.equal(init?.method, "DELETE");
    return new Response(JSON.stringify({ artifact: { artifact_id: artifactId, kind: "strategy_draft", status: "superseded" } }), { status: 200 });
  },
);
assert.equal(draftDeleted.isError, false);
assert.match(draftDeleted.content[0].text, /superseded/);

const version = await fetchByqStrategyVersionCreate(
  "http://backend:8000",
  { ...request, draft_artifact_id: artifactId },
  async (url, init) => {
    assert.equal(url, "http://backend:8000/v1/research/strategies/versions");
    assert.equal(init?.method, "POST");
    return new Response(JSON.stringify({ artifact: { kind: "strategy_version", status: "validated" } }), { status: 201 });
  },
);
assert.equal(version.isError, false);

const approved = await fetchByqStrategyApprove(
  "http://backend:8000",
  {
    ...request, strategy_version_artifact_id: artifactId, reviewer_principal: "human-owner",
    agent_approval_id: "agent_approval_" + "a".repeat(32), decision: "approved",
  },
  async (url, init) => {
    assert.equal(url, "http://backend:8000/v1/research/strategies/approvals");
    assert.equal(init?.method, "POST");
    assert.match(String(init?.body), /agent_approval_id/);
    return new Response(JSON.stringify({ approval: { execution_authorized: true, execution_outcome: "not_started" } }), { status: 201 });
  },
);
assert.equal(approved.isError, false);
assert.match(approved.content[0].text, /not_started/);

const exported = await fetchByqStrategyExport(
  "http://backend:8000",
  artifactId,
  async (url, init) => {
    assert.equal(url, `http://backend:8000/v1/research/strategies/versions/${artifactId}/export`);
    assert.equal(init?.method, "GET");
    return new Response(JSON.stringify({ export: { version_id: "a".repeat(64) } }), { status: 200 });
  },
);
assert.equal(exported.isError, false);
assert.match(exported.content[0].text, /version_id/);

const invalid = await fetchByqStrategyValidate(
  "http://backend:8000",
  request,
  async () => new Response(JSON.stringify({ detail: "strategy failed BYQ static validation: CustomStrategy must implement generate_signals or generate_target_weights" }), { status: 422 }),
);
assert.equal(invalid.isError, true);
assert.match(invalid.content[0].text, /strategy_request_invalid/);
assert.match(invalid.content[0].text, /CustomStrategy must implement generate_signals/);
assert.doesNotMatch(invalid.content[0].text, /repair_limit|correct_once|at most one repair/i);

const sensitiveInvalid = await fetchByqStrategyValidate(
  "http://backend:8000",
  request,
  async () => new Response(JSON.stringify({ detail: "validator path /home/service/private.py token=do-not-expose" }), { status: 422 }),
);
assert.equal(sensitiveInvalid.isError, true);
assert.doesNotMatch(sensitiveInvalid.content[0].text, /private\.py|do-not-expose/);
assert.doesNotMatch(sensitiveInvalid.content[0].text, /"validation"/);

console.log("Strategy MCP translation PASS: draft save/delete, validation, version, approval, export and safe error mapping");

for (const create of [fetchByqStrategyVersionCreate, fetchByqStrategyApprove]) {
  let calls = 0;
  const response = await create('http://backend', { task_id:taskId, idempotency_key:'lost-strategy' }, async () => {
    calls++;
    throw new Error('private lost response');
  });
  assert.equal(calls, 1);
  const value = JSON.parse(response.content[0].text);
  assert.equal(value.status, 'outcome_unknown');
  assert.equal(value.retryable, false);
  assert.deepEqual(value.reconciliation, { tool:'byq_research_get', arguments:{
    entity_type:'artifact', task_id:taskId, idempotency_key:'lost-strategy',
  } });
}
console.log('Strategy original-key recovery guidance PASS');


for (const mode of ["disconnect", "server_error", "bad_json", "null", "array"]) {
  let calls = 0;
  const reply = await fetchByqStrategyDraftDelete("http://backend:8000", artifactId, async () => {
    calls++;
    if (mode === "disconnect") throw new TypeError("synthetic lost response");
    if (mode === "server_error") return new Response("unavailable", { status: 503 });
    if (mode === "bad_json") return new Response("{");
    return Response.json(mode === "null" ? null : []);
  });
  const payload = JSON.parse(reply.content[0].text);
  assert.equal(payload.status, "outcome_unknown");
  assert.deepEqual(payload.reconciliation, { tool: "byq_research_get", arguments: {
    entity_type: "artifact", entity_id: artifactId,
  } });
  assert.equal(calls, 1, "unknown deletion cannot trigger another write");
}
console.log("Draft deletion unknown result preserves exact read identity PASS");
