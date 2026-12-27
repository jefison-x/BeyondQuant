import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { setTimeout as delay } from "node:timers/promises";
import { Client, StreamableHTTPClientTransport } from "@modelcontextprotocol/client";
import { loadWebEvidencePolicy } from "../src/web-evidence-provenance.js";

// Runs the actual BYQ server factory. The Backend is deliberately synthetic;
// authoritative persistence/ownership is tested separately against PostgreSQL.
const root = "a".repeat(32);
const runtimeBootId = "c".repeat(32);
const requests: Array<{ path: string; body: Record<string, unknown> }> = [];
let schemaCalls = 0;
const researchContext = { schema_version: "research-task-context.v1", status: "available", has_more: false,
  tasks: [{ task_id: "task_" + "c".repeat(32), title: "原会话研究", objective_excerpt: "不使用其他会话的最新任务",
    objective_truncated: false, status: "planned", version: 1, stage: null, next_action: null, blocked_reason: null }] };
const backend = createServer(async (req, res) => {
  if (req.method === "GET") {
    assert.ok(["/v1/agent/data-demand-notifications", "/v1/agent/research-context",
      "/v1/data-center/capabilities"].includes(req.url ?? ""));
    assert.equal(req.headers["x-byq-runtime-boot-id"], runtimeBootId);
    assert.equal(req.headers["x-byq-root-run-id"], undefined); // private header is limited to qualified admitted actions
    if (req.url === "/v1/data-center/capabilities") {
      assert.equal(req.headers["x-byq-actor-principal"], "byq-product-agent-session-wire");
      assert.equal(req.headers["x-byq-owner-principal"], "alice");
      assert.equal(req.headers["x-byq-workspace-id"], "workspace-wire");
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ schema_version: "market-data-capabilities.v1", datasets: [{ id: "index_daily" }],
        provider_access_checked: false, coverage_completeness_claimed: false }));
      return;
    }
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify(req.url === "/v1/agent/research-context" ? researchContext : { notifications: [] }));
    return;
  }
  const chunks: Buffer[] = [];
  for await (const chunk of req) chunks.push(Buffer.from(chunk));
  const body = JSON.parse(Buffer.concat(chunks).toString());
  assert.equal(req.headers["x-byq-root-run-id"],
    req.url === "/v1/research/web-evidence-records" ? undefined : root,
    "legacy BYQ_MCP_TOKEN requests must preserve the admitted root evidence header");
  assert.equal(req.headers["x-byq-actor-principal"], "byq-product-agent-session-wire");
  assert.equal(req.headers["x-byq-dsh-run-id"], "generation-wire");
  assert.equal(req.headers["x-byq-runtime-boot-id"], runtimeBootId);
  requests.push({ path: req.url ?? "", body });
  let status = 201;
  let result: unknown = { artifact: { artifact_id: "synthetic-artifact", status: "validated" } };
  if (req.url === "/internal/domain-validation/schema-rejection") {
    schemaCalls += 1;
    status = schemaCalls === 1 ? 422 : 409;
    result = { detail: { schema_version: "domain-call-admission.v1",
      state: schemaCalls === 1 ? "correctable_failure" : "blocked",
      reason: schemaCalls === 1 ? "domain_validation_failed" : "correction_budget_exhausted" } };
  } else if (["/v1/research/factors/compute", "/v1/research/strategies/versions"].includes(req.url ?? "")) {
    status = 409;
    result = { detail: { schema_version: "domain-call-admission.v1", state: "blocked", reason: "correction_budget_exhausted" } };
  } else if (req.url === "/v1/research/web-evidence-records") {
    const task = body.task as Record<string, unknown>;
    const content = body.content as Record<string, unknown>;
    const sources = content.sources as unknown[];
    const taskId = "task_" + "d".repeat(32);
    result = {
      record_status: "saved",
      idempotency_key: body.idempotency_key,
      source_count: sources.length,
      task: { task_id: taskId, title: task.title, objective: task.objective },
      artifact: { artifact_id: "artifact_" + "d".repeat(32), task_id: taskId,
        kind: "web_research_evidence", content: { sources } },
    };
  } else if (requests.length === 1) {
    status = 425;
    result = { detail: { schema_version: "domain-call-admission.v1", state: "blocked", reason: "call_evidence_pending" } };
  }
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify(result));
});
await new Promise<void>(resolve => backend.listen(0, "127.0.0.1", resolve));
const address = backend.address();
assert.ok(address && typeof address === "object");
const reserve = createServer();
await new Promise<void>(resolve => reserve.listen(0, "127.0.0.1", resolve));
const selected = reserve.address();
assert.ok(selected && typeof selected === "object");
await new Promise<void>(resolve => reserve.close(() => resolve()));
const server = spawn(process.execPath, ["dist/src/server.js"], { env: { ...process.env,
  PORT: String(selected.port), BYQ_MCP_TOKEN: "synthetic-wire-token",
  BYQ_BACKEND_URL: `http://127.0.0.1:${address.port}` }, stdio: "ignore" });
const client = new Client({ name: "byq-private-wire", version: "1.0.0" });
try {
  const endpoint = `http://127.0.0.1:${selected.port}`;
  let ready = false;
  for (let attempt = 0; attempt < 50; attempt += 1) {
    ready = await fetch(endpoint + "/healthz").then(reply => reply.ok).catch(() => false);
    if (ready) break;
    await delay(50);
  }
  assert.ok(ready, "actual MCP server must start");
  await client.connect(new StreamableHTTPClientTransport(new URL(endpoint + "/mcp/v1"), {
    authProvider: { token: async () => "synthetic-wire-token" }, requestInit: { headers: {
      "x-byq-root-run-id": root, "x-byq-owner-principal": "alice", "x-byq-workspace-id": "workspace-wire",
      "x-byq-session-id": "session-wire", "x-byq-trace-id": "trace-wire",
      "x-byq-dsh-run-id": "generation-wire", "x-byq-actor-principal": "byq-product-agent-session-wire",
      "x-byq-runtime-boot-id": runtimeBootId,
    } },
  }));
  assert.ok(client.getServerCapabilities()?.resources, "BYQ must advertise its empty resource surface");
  assert.deepEqual((await client.listResources()).resources, []);
  assert.deepEqual((await client.listResourceTemplates()).resourceTemplates, []);
  await assert.rejects(client.readResource({ uri: "byq://nonexistent" }));
  assert.equal(requests.length, 0, "resource discovery must not reach the Backend");
  const listed = await client.listTools();
  const industryTool = listed.tools.find(tool => tool.name === "byq_market_industry_comparison");
  const interval = { start_date: "2021-12-24", end_date: "2026-12-24" };
  assert.equal(new Set(listed.tools.map(t => t.name)).size, 94);
  for (const [name, args, hint] of [
    ["byq_market_daily", { trade_date: "20211231", "secret-canary": true }, "unrecognized"],
    ["byq_market_industry_comparison", { ...interval, end_date: "2026-02-29", fields: ["close"] }, "YYYY-MM-DD"],
    ["byq_data_demand_create", { purpose: "research", scope_kind: "capability", capability_id: "market_series", symbols: ["ALL"], fields: ["fina_indicator"], start_date: "2021-02-29", end_date: "20211231", idempotency_key: "a" }, "YYYYMMDD"],
    ["byq_market_industry_comparison", { ...interval, mode: "breadth", limit: 200 }, "omit industry_code, limit and offset"],
    ["byq_market_industry_comparison", { ...interval, mode: "breadth", offset: 0 }, "omit industry_code, limit and offset"],
    ["byq_market_industry_comparison", { ...interval, mode: "breadth", fields: ["close"] }, "omit fields"],
    ["byq_market_industry_comparison", { ...interval, mode: "breadth", industry_code: "801780.SI", offset: 1 }, "data_version"],
    ["byq_market_industry_comparison", { ...interval, fields: ["close", "close"] }, "unique fields"],
    ["byq_market_index_daily", { ...interval, symbols: ["000300.SH"], offset: 1 }, "data_version"],
    ["byq_market_series", { endpoint: "daily", symbol: "000001.SZ", start_date: "20200101", end_date: "20211224", offset: 1 }, "data_version"],
    ["byq_market_data_capabilities", { catalog: { dataset: "funds", offset: 1 } }, "catalog.version"],
    ["byq_market_fund_research", { ...interval, scope_kind: "fund_nav_research", symbol: "000001.OF" }, "as_of_date"],
    ["byq_data_demand_create", { capability_id: "sw2021_breadth", fields: ["close"] }, "aggregate"],
    ["byq_data_demand_get", { job_id: "secret-canary", demand_id: "secret-canary" }, "exactly one"],
    ["byq_market_industry_comparison", { ...interval, "secret-canary": true }, "unrecognized"],
    ["byq_pool_get", { pool_id: "one", creation_kind: "custom", idempotency_key: "original" }, "exactly one"],
    ["byq_paper_account_get", { operation: "order", idempotency_key: "original" }, "account_id"],
    ["byq_feedback_get", { operation: "update", idempotency_key: "original" }, "feedback_id"],
    ["byq_learning_run_get", { task_id: "one" }, "exactly one"],
    ["byq_evaluation_signal_get", { signal_id: "one", task_id: "two" }, "exactly one"],
    ["byq_lesson_get", { lesson_id: "one", task_id: "two" }, "exactly one"],
    ["byq_workflow_card_propose", { kind: "stock_candidates", title: "test", items: [{ symbol: "000001.SZ" }, { symbol: "000001.SZ" }] }, "unique"],
    ["byq_agent_authorize", { run_id: "secret-canary", action: 1 }, "action"],
  ] as const) {
    const error = await client.callTool({ name, arguments: args }).catch(e => ({isError: true, content: String(e)}));
    assert.equal(error.isError, true, name);
    const rendered = JSON.stringify(error.content);
    assert.ok(rendered.includes(hint), rendered);
    assert.ok(!rendered.includes("secret-canary"), rendered);
  }
  assert.match(industryTool?.description ?? "", /omit industry_code, limit and offset/);
  assert.equal(requests.length, 0);
  const marketDailyDescription = listed.tools.find((tool) => tool.name === "byq_market_daily")?.description ?? "";
  assert.match(marketDailyDescription, /closes and price differences in yuan/i);
  assert.match(marketDailyDescription, /return only the requested fields/i);
  assert.match(marketDailyDescription, /never label the close as the low/i);
  for (const name of ["byq_market_session_context", "byq_market_data_capabilities"]) {
    const description = listed.tools.find((tool) => tool.name === name)?.description ?? "";
    assert.ok(description.includes("MCP performs byq_agent_authorize for " + name));
    assert.match(description, /must immediately follow its exact successful authorization/);
    assert.match(description, /Backend records the read outcome audit/);
    assert.match(description, /do not submit a second byq_agent_audit/);
  }
  const fundReadDescription = listed.tools.find((tool) => tool.name === "byq_market_fund_research")?.description ?? "";
  assert.match(fundReadDescription, /drawdown peak precedes the trough/);
  assert.match(fundReadDescription, /without a prior close/);
  assert.match(fundReadDescription, /byq_agent_audit/);
  const agentAuthorize = listed.tools.find((tool) => tool.name === "byq_agent_authorize");
  assert.ok(agentAuthorize);
  assert.match(agentAuthorize.description ?? "", /One authorization covers exactly one/);
  assert.match(agentAuthorize.description ?? "", /After each explicitly authorized domain call, call byq_agent_audit once/i);
  assert.match(agentAuthorize.description ?? "", /Backend writes the verified read outcome audit/);
  assert.match(agentAuthorize.description ?? "", /For a verified successful call, use outcome='success' \(not 'ok' or 'allowed'\)/i);
  assert.match(agentAuthorize.description ?? "", /Authorization alone is not a successful domain result/i);
  const webEvidenceTool = listed.tools.find(tool => tool.name === "byq_web_evidence_create");
  const webProperties = webEvidenceTool?.inputSchema?.properties as Record<string, unknown> | undefined;
  const contentSchema = webProperties?.content as { properties?: Record<string, unknown> } | undefined;
  const searchSchema = contentSchema?.properties?.search as { properties?: Record<string, unknown> } | undefined;
  assert.ok(searchSchema?.properties?.queries, "listed web evidence tool must expose the search query schema");
  assert.ok(!Object.hasOwn(searchSchema?.properties ?? {}, "plugin_id"));
  assert.ok(!Object.hasOwn(searchSchema?.properties ?? {}, "plugin_version"));
  const context = await client.callTool({ name: "byq_agent_context", arguments: {} });
  assert.ok(!JSON.stringify(context).includes(root));
  assert.ok(!JSON.stringify(context).includes("root_run_id"));
  assert.deepEqual(JSON.parse((context.content as Array<{ text: string }>)[0].text).research_context, researchContext);
  const capabilities = await client.callTool({ name: "byq_market_data_capabilities", arguments: {} });
  assert.notEqual(capabilities.isError, true);
  assert.equal(JSON.parse((capabilities.content as Array<{ text: string }>)[0].text).datasets[0].id, "index_daily");
  const args = { task_id: "task-wire", agent_run_id: "run-wire", trace_id: "model-supplied-trace",
    idempotency_key: "same-request", strategy: { strategy_id: "synthetic", name: "合成", category: "custom", script: "pass" } };
  const reply = await client.callTool({ name: "byq_strategy_validate", arguments: args });
  assert.notEqual(reply.isError, true);
  assert.equal(requests.length, 2);
  assert.deepEqual(requests[0], requests[1]);
  assert.equal(requests[0].body.trace_id, "trace-wire");
  assert.equal(requests[0].body.agent_run_id, "run-wire");
  const bad = { ...args, strategy: {} };
  const rejected = await client.callTool({ name: "byq_strategy_validate", arguments: bad }).catch(error => ({ error }));
  assert.ok("error" in rejected || rejected.isError === true);
  const stopped = await client.callTool({ name: "byq_strategy_validate", arguments: { ...bad, idempotency_key: "repair" } });
  assert.equal(stopped.isError, true);
  const content = stopped.content as Array<{ text: string }>;
  assert.equal(JSON.parse(content[0].text).backend.admission.stop, true);
  assert.match(content[1].text, /(?:Invalid|validation|invalid)/);
  assert.equal(requests.filter(item => item.path === "/v1/research/strategies/validate").length, 2);
  assert.equal(schemaCalls, 2);
  const factor = await client.callTool({ name: "byq_factor_compute", arguments: {
    task_id: "task-wire", agent_run_id: "run-wire", trace_id: "untrusted", idempotency_key: "factor-wire",
    as_of_date: "20260831", factor: { name: "momentum", version: "1", lookback: 2 },
    securities: [], sessions: [], bars: [], universe_snapshots: [], sources: [],
  } });
  assert.equal(factor.isError, true);
  assert.equal(JSON.parse((factor.content as Array<{ text: string }>)[0].text).backend.admission.stop, true);
  assert.equal(requests.at(-1)?.path, "/v1/research/factors/compute");
  assert.equal(requests.at(-1)?.body.trace_id, "trace-wire");
  assert.equal(requests.at(-1)?.body.agent_run_id, "run-wire");
  const version = await client.callTool({ name: "byq_strategy_version_create", arguments: {
    task_id: "task-wire", agent_run_id: "run-wire", trace_id: "untrusted", idempotency_key: "version-wire",
    draft_artifact_id: "draft-wire",
  } });
  assert.equal(version.isError, true);
  assert.equal(JSON.parse((version.content as Array<{ text: string }>)[0].text).backend.admission.stop, true);
  assert.equal(requests.at(-1)?.path, "/v1/research/strategies/versions");
  assert.equal(requests.at(-1)?.body.trace_id, "trace-wire");
  assert.equal(requests.at(-1)?.body.agent_run_id, "run-wire");

  for (const bootHeader of [undefined, "D".repeat(32)]) {
    const missingOrMalformedBootClient = new Client({ name: "byq-missing-runtime-boot", version: "1.0.0" });
    const headers: Record<string, string> = {
      "x-byq-root-run-id": root, "x-byq-owner-principal": "alice", "x-byq-workspace-id": "workspace-wire",
      "x-byq-session-id": "session-wire", "x-byq-trace-id": "trace-wire",
      "x-byq-dsh-run-id": "generation-wire", "x-byq-actor-principal": "byq-product-agent-session-wire",
    };
    if (bootHeader !== undefined) headers["x-byq-runtime-boot-id"] = bootHeader;
    await missingOrMalformedBootClient.connect(new StreamableHTTPClientTransport(
      new URL(endpoint + "/mcp/v1"), {
        authProvider: { token: async () => "synthetic-wire-token" },
        requestInit: { headers },
      }));
    const callsBeforeRejectedWrite: number = requests.length;
    const rejectedCapabilities = await missingOrMalformedBootClient.callTool({
      name: "byq_market_data_capabilities", arguments: {},
    });
    assert.equal(rejectedCapabilities.isError, true);
    const rejectedBootWrite = await missingOrMalformedBootClient.callTool({
      name: "byq_strategy_validate",
      arguments: { ...args, idempotency_key: bootHeader ?? "boot-id-missing" },
    });
    assert.equal(rejectedBootWrite.isError, true);
    assert.equal(requests.length, callsBeforeRejectedWrite,
      "missing or malformed boot identity must stop a mutation before Backend");
    await missingOrMalformedBootClient.close();
  }
  const actorSpoofClient = new Client({ name: "byq-human-actor-spoof", version: "1.0.0" });
  await actorSpoofClient.connect(new StreamableHTTPClientTransport(new URL(endpoint + "/mcp/v1"), {
    authProvider: { token: async () => "synthetic-wire-token" },
    requestInit: { headers: {
      "x-byq-root-run-id": root, "x-byq-owner-principal": "alice", "x-byq-workspace-id": "workspace-wire",
      "x-byq-session-id": "session-wire", "x-byq-trace-id": "trace-wire",
      "x-byq-dsh-run-id": "generation-wire", "x-byq-actor-principal": "alice",
      "x-byq-runtime-boot-id": runtimeBootId,
    } },
  }));
  const callsBeforeSpoofedAuthorization = requests.length;
  const rejectedSpoofedAuthorization = await actorSpoofClient.callTool({ name: "byq_agent_authorize", arguments: {
    run_id: "agent_run_" + "a".repeat(32), action: "byq_market_daily",
  } });
  assert.equal(rejectedSpoofedAuthorization.isError, true);
  assert.equal(requests.length, callsBeforeSpoofedAuthorization,
    "Product MCP must reject a human actor before forwarding Agent authorization to Backend");
  await actorSpoofClient.close();

  const evidenceArgs = {
    task: { title: "Wire provenance", objective: "Store evidence with deployment-bound producer identity." },
    content: {
      schema_version: "web-research-evidence.v1",
      research_as_of: "2026-08-31T12:00:00+08:00",
      market_context: { as_of_date: "20260831", trading_session: null,
        persisted_data_cutoff: null, calendar_verified: false },
      search: { queries: [{ text: "wire fixture", language: "en", purpose: "test producer binding" }],
        stopped_reason: "EVIDENCE_SUFFICIENT" },
      sources: [], claims: [], limitations: ["Synthetic wire fixture."],
      usage_policy: { research_only: true, deterministic_input: false, authoritative_market_data: false },
    },
    lineage: [], idempotency_key: "wire-web-evidence-producer",
  };
  const evidenceRequestCount = () => requests.filter(item => item.path === "/v1/research/web-evidence-records").length;
  const beforeProducerRejections = evidenceRequestCount();
  for (const producerVersion of [loadWebEvidencePolicy().active_producer.plugin_version, "9.9.9"]) {
    const rejectedProducer = await client.callTool({ name: "byq_web_evidence_create", arguments: {
      ...evidenceArgs,
      content: { ...evidenceArgs.content, search: { ...evidenceArgs.content.search,
        plugin_id: "web-search", plugin_version: producerVersion } },
    } }).catch(() => ({ isError: true }));
    assert.equal(rejectedProducer.isError, true,
      "matching or forged producer fields must fail the strict listed MCP input schema");
    assert.equal(evidenceRequestCount(), beforeProducerRejections,
      "caller-supplied producer identity must be rejected before Backend");
  }
  const trustedEvidence = await client.callTool({ name: "byq_web_evidence_create", arguments: evidenceArgs });
  assert.equal(trustedEvidence.isError, false);
  const trustedEvidenceRequest = requests.filter(item => item.path === "/v1/research/web-evidence-records").at(-1);
  assert.ok(trustedEvidenceRequest);
  const trustedSearch = (trustedEvidenceRequest.body.content as Record<string, unknown>).search as Record<string, unknown>;
  assert.equal(trustedSearch.plugin_id, "web-search");
  assert.equal(trustedSearch.plugin_version, loadWebEvidencePolicy().active_producer.plugin_version);
  assert.equal(trustedEvidenceRequest.body.idempotency_key, evidenceArgs.idempotency_key);
  // Probe every registered schema through the SDK, including tools whose
  // entire input is optional. No valid write payload or live Backend is used.
  for (const tool of listed.tools) {
    const before: number = requests.length;
    const response = await client.callTool({ name: tool.name, arguments: { "secret-canary": "secret-value" } })
      .catch(error => ({ isError: true, content: String(error) }));
    assert.equal(response.isError, true, tool.name);
    const rendered = JSON.stringify(response.content);
    assert.match(rendered, /Invalid arguments for tool/i, tool.name);
    assert.doesNotMatch(rendered, /secret-canary|secret-value/, tool.name);
    // These four tools must audit schema rejection, without business dispatch.
    const observes = ["byq_strategy_validate", "byq_strategy_version_create", "byq_factor_compute",
      "byq_ml_strategy_create"].includes(tool.name);
    assert.deepEqual(requests.slice(before).map(r => r.path),
      observes ? ["/internal/domain-validation/schema-rejection"] : [], tool.name);
  }
  console.log("domain-server-wire: boot identity forwarding, actor binding, and fail-closed mutations PASS");
} finally {
  await client.close();
  server.kill("SIGTERM");
  await new Promise<void>(resolve => {
    if (server.exitCode !== null) resolve();
    else server.once("exit", () => resolve());
  });
  await new Promise<void>(resolve => backend.close(() => resolve()));
}
