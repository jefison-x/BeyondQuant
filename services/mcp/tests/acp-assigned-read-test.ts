import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { setTimeout as delay } from "node:timers/promises";
import { Client, StreamableHTTPClientTransport } from "@modelcontextprotocol/client";

const key = "synthetic-assigned-read-signing-key-32-bytes"; // gitleaks:allow
const proof = "synthetic-assigned-read-proof";
const legacyToken = "synthetic-assigned-read-legacy";
const rootId = "00000000-0000-4000-8000-000000000001";
const childId = "00000000-0000-4000-8000-000000000002";
const base = {
  v: 1, aud: "byq-product-mcp", root_run_id: "a".repeat(32),
  runtime_boot_id: "b".repeat(32), owner_principal: "alice", workspace_id: "workspace_alice",
  actor_principal: "byq-product-agent-session-root", trace_id: "trace-root",
  session_id: "session-root", dsh_run_id: "generation-root", native_root_session_id: rootId,
  native_agent_session_id: rootId, native_parent_session_id: null as string | null,
  origin: "root", depth: 0, expires_at: Date.now() + 600_000,
};
const child = { ...base, native_agent_session_id: childId, native_parent_session_id: rootId,
  origin: "subagent", depth: 1 };
function bearer(claims: typeof base): string {
  const ordered = Object.fromEntries(Object.entries(claims).sort(([a], [b]) => a.localeCompare(b)));
  const bytes = Buffer.from(JSON.stringify(ordered));
  return `byq-acp-v1.${bytes.toString("base64url")}.${createHmac("sha256", key).update(bytes).digest("base64url")}`;
}
const observations = new Map<string, Record<string, unknown>>();
const reads: Array<{ path: string; headers: Headers }> = [];
const writes: Array<{ path: string; headers: Headers; body: Record<string, unknown> }> = [];
const backend = createServer(async (req, res) => {
  const chunks: Buffer[] = [];
  for await (const chunk of req) chunks.push(Buffer.from(chunk));
  const raw = Buffer.concat(chunks).toString();
  const body = raw ? JSON.parse(raw) as Record<string, unknown> : {};
  const headers = new Headers(req.headers as Record<string, string>);
  const path = req.url ?? "";
  const send = (status: number, value: unknown) => {
    res.writeHead(status, { "content-type": "application/json" });
    res.end(JSON.stringify(value));
  };
  if (path === "/internal/acp/tool-ingress-observe") {
    assert.equal(headers.get("authorization"), `Bearer ${proof}`);
    const receipt = { schema_version: "byq-acp-tool-ingress-receipt.v1",
      mcp_request_id: body.mcp_request_id, root_run_id: body.root_run_id,
      runtime_boot_id: body.runtime_boot_id, native_root_session_id: body.native_root_session_id,
      native_agent_session_id: body.native_agent_session_id,
      native_parent_session_id: body.native_parent_session_id, origin: body.origin, depth: body.depth,
      tool_name: body.tool_name, agent_run_id: "agent_run_" + "c".repeat(32),
      sequence: observations.size + 1, event_sha256: "d".repeat(64) };
    observations.set(String(body.mcp_request_id), receipt);
    send(200, receipt);
    return;
  }
  if (path === "/internal/acp/tool-ingress-settle") {
    assert.ok(observations.has(String(body.mcp_request_id)));
    send(200, { schema_version: "byq-acp-tool-ingress-settle-receipt.v1",
      mcp_request_id: body.mcp_request_id, root_run_id: body.root_run_id,
      runtime_boot_id: body.runtime_boot_id, native_agent_session_id: body.native_agent_session_id,
      tool_name: body.tool_name, sequence: body.sequence, event_sha256: body.event_sha256,
      outcome: body.outcome, settlement_sha256: "e".repeat(64) });
    return;
  }
  if (path === "/v1/research/submission-watches") {
    writes.push({ path, headers, body });
    send(201, { schema_version: "research-receipt-watch.v1", entity_type: "research_task",
      watch_id: "researchwatch_" + "5".repeat(32), task_id: null,
      idempotency_key: (body.request as Record<string, unknown>).idempotency_key,
      status: "awaiting_receipt", entity_id: null, attempts: 1, max_attempts: 8, registration_created: true });
    return;
  }
  if (path === "/internal/acp/assigned/v1/research/tasks" || path === "/v1/research/tasks") {
    writes.push({ path, headers, body });
    send(201, { task_id: "task_" + "6".repeat(32), status: "planned" });
    return;
  }
  reads.push({ path, headers });
  // A rejected business read still exercises the complete proof transport.
  send(403, { detail: "synthetic denial" });
});
await new Promise<void>(resolve => backend.listen(0, "127.0.0.1", resolve));
const address = backend.address();
assert.ok(address && typeof address === "object");
const reserve = createServer();
await new Promise<void>(resolve => reserve.listen(0, "127.0.0.1", resolve));
const port = reserve.address();
assert.ok(port && typeof port === "object");
await new Promise<void>(resolve => reserve.close(() => resolve()));
const processMcp = spawn(process.execPath, ["dist/src/server.js"], { env: { ...process.env,
  PORT: String(port.port), BYQ_MCP_TOKEN: legacyToken, BYQ_MCP_ACP_SIGNING_KEY: key,
  BYQ_MCP_BACKEND_PROOF_TOKEN: proof, BYQ_BACKEND_URL: `http://127.0.0.1:${address.port}`,
}, stdio: "ignore" });
const endpoint = `http://127.0.0.1:${port.port}`;
const clients: Client[] = [];
async function connect(token: string, headers: Record<string, string> = {}) {
  const client = new Client({ name: "assigned-read-test", version: "1.0.0" });
  clients.push(client);
  await client.connect(new StreamableHTTPClientTransport(new URL(endpoint + "/mcp/v1"), {
    authProvider: { token: async () => token }, requestInit: { headers },
  }));
  return client;
}
try {
  let ready = false;
  for (let i = 0; i < 80 && !ready; i++) {
    ready = await fetch(endpoint + "/healthz").then(r => r.ok).catch(() => false);
    if (!ready) await delay(50);
  }
  assert.ok(ready);
  const childClient = await connect(bearer(child), { "x-byq-acp-origin": "root",
    "x-byq-acp-observation-id": "f".repeat(32) });
  const rootClient = await connect(bearer(base), { "x-byq-acp-origin": "subagent" });
  const legacyClient = await connect(legacyToken, {
    "x-byq-owner-principal": "alice", "x-byq-workspace-id": "workspace_alice",
    "x-byq-actor-principal": "byq-product-agent-session-root", "x-byq-trace-id": "trace-root",
    "x-byq-session-id": "session-root", "x-byq-dsh-run-id": "generation-root",
    "x-byq-runtime-boot-id": "b".repeat(32),
  });
  const beforeBootstrapReads = reads.length;
  const childContext = await childClient.callTool({ name: "byq_agent_context", arguments: {} });
  assert.equal(childContext.isError, false);
  const childText = childContext.content.find(item => item.type === "text");
  assert.ok(childText && childText.type === "text");
  const identity = JSON.parse(childText.text) as Record<string, unknown>;
  assert.equal((identity.context as Record<string, unknown>).owner_principal, "alice");
  assert.equal(identity.notifications, undefined);
  assert.equal(identity.research_context, undefined);
  assert.equal(reads.length, beforeBootstrapReads, "child bootstrap must not read root inbox or research");

  const createArgs = { owner_principal: "spoofed-owner", trace_id: "spoofed-trace",
    title: "Synthetic task", objective: "Offline test only", idempotency_key: "synthetic-task-key" };
  const created = await rootClient.callTool({ name: "byq_research_task_create", arguments: createArgs });
  assert.equal(created.isError, false);
  assert.equal(writes.length, 2);
  assert.equal(writes[0].path, "/v1/research/submission-watches");
  assert.deepEqual(writes[0].body.request, { ...createArgs, owner_principal: base.owner_principal, trace_id: base.trace_id });
  assert.equal(writes[1].path, "/internal/acp/assigned/v1/research/tasks");
  assert.deepEqual(writes[1].body, createArgs, "business write must preserve exact observed arguments");
  assert.equal(writes[1].headers.get("authorization"), `Bearer ${proof}`);
  assert.equal(writes[1].headers.get("x-byq-acp-native-agent-session-id"), rootId);
  const createObservation = writes[1].headers.get("x-byq-acp-observation-id");
  assert.ok(createObservation && observations.has(createObservation));
  assert.equal(observations.get(createObservation)?.tool_name, "byq_research_task_create");
  const deniedChild = await childClient.callTool({ name: "byq_research_task_create", arguments: createArgs });
  assert.equal(deniedChild.isError, true);
  assert.equal(writes.length, 2, "child cannot create a root task through a legacy path");
  const legacyCreated = await legacyClient.callTool({ name: "byq_research_task_create", arguments: createArgs });
  assert.equal(legacyCreated.isError, false);
  assert.equal(writes.length, 4);
  assert.equal(writes[3].path, "/v1/research/tasks");
  assert.deepEqual(writes[3].body, { ...createArgs, owner_principal: base.owner_principal, trace_id: base.trace_id });
  assert.equal(writes[3].headers.get("authorization"), null);
  const cases = [
    { name: "byq_market_daily", args: { ts_code: "600036.SH" }, path: "/v1/data/research/daily" },
    { name: "byq_factor_job_get", args: { job_id: "factorjob_" + "1".repeat(32) }, path: "/v1/research/factor-jobs/factorjob_" + "1".repeat(32) },
    { name: "byq_optimization_get", args: { job_id: "optimizationjob_" + "2".repeat(32) }, path: "/v1/research/optimization-jobs/optimizationjob_" + "2".repeat(32) },
    { name: "byq_ml_training_get", args: { training_run_id: "mlrun_" + "3".repeat(32) }, path: "/v1/research/ml/training-runs/mlrun_" + "3".repeat(32) },
    { name: "byq_research_get", args: { entity_type: "research_task", entity_id: "task_" + "4".repeat(32) }, path: "/v1/research/tasks/task_" + "4".repeat(32) },
  ];
  for (const item of cases) {
    for (const [client, assigned, native] of [[childClient, true, true], [rootClient, false, false],
      [legacyClient, false, false]] as const) {
      const before = reads.length;
      await client.callTool({ name: item.name, arguments: item.args });
      assert.equal(reads.length, before + 1, item.name + " must forward exactly once");
      const read = reads[before];
      assert.equal(read.path, (assigned ? "/internal/acp/assigned" : "") + item.path);
      assert.equal(read.headers.get("authorization"), assigned ? `Bearer ${proof}` : null);
      if (assigned) {
        assert.equal(read.headers.get("x-byq-acp-native-agent-session-id"), childId);
        assert.equal(read.headers.get("x-byq-acp-native-parent-session-id"), rootId);
        assert.equal(read.headers.get("x-byq-acp-origin"), "subagent");
        const observationId = read.headers.get("x-byq-acp-observation-id");
        assert.ok(observationId && observations.has(observationId));
        assert.equal(observations.get(observationId)?.tool_name, item.name);
      } else if (native) {
        throw new Error("unexpected native mode");
      }
    }
  }
  console.log("ACP assigned reads: five signed subagent paths, root and legacy compatibility PASS");
} finally {
  for (const client of clients) await client.close().catch(() => undefined);
  processMcp.kill("SIGTERM");
  await new Promise<void>(resolve => processMcp.exitCode !== null ? resolve() : processMcp.once("exit", () => resolve()));
  await new Promise<void>(resolve => backend.close(() => resolve()));
}
