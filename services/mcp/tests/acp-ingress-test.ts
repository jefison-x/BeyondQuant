import assert from "node:assert/strict";
import { createHash, createHmac } from "node:crypto";
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { setTimeout as delay } from "node:timers/promises";
import { Client, StreamableHTTPClientTransport } from "@modelcontextprotocol/client";

const signingKey = "integration-acp-signing-key-with-at-least-32-bytes"; // gitleaks:allow — fixed synthetic test key
const legacyToken = "synthetic-legacy-mcp-token";
const discoveryToken = "synthetic-acp-discovery-token";
const backendProof = "synthetic-backend-proof-token";
const claims = {
  v: 1,
  aud: "byq-product-mcp",
  root_run_id: "a".repeat(32),
  runtime_boot_id: "b".repeat(32),
  owner_principal: "alice",
  workspace_id: "workspace_alice",
  actor_principal: "byq-product-agent-session-root",
  trace_id: "trace-root",
  session_id: "session-root",
  dsh_run_id: "generation-root",
  native_root_session_id: "00000000-0000-4000-8000-000000000001",
  native_agent_session_id: "00000000-0000-4000-8000-000000000001",
  native_parent_session_id: null,
  origin: "root",
  depth: 0,
  expires_at: Date.now() + 10 * 60_000,
};

function acpBearer(): string {
  const sorted: Record<string, unknown> = {};
  for (const key of Object.keys(claims).sort()) sorted[key] = (claims as Record<string, unknown>)[key];
  const payload = Buffer.from(JSON.stringify(sorted), "utf8");
  const signature = createHmac("sha256", Buffer.from(signingKey, "utf8")).update(payload).digest();
  return `byq-acp-v1.${payload.toString("base64url")}.${signature.toString("base64url")}`;
}

function canonical(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value && typeof value === "object") {
    const record = value as Record<string, unknown>;
    return `{${Object.keys(record).sort().map((key) => `${JSON.stringify(key)}:${canonical(record[key])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

function sha256(value: unknown): string {
  return createHash("sha256").update(canonical(value), "ascii").digest("hex");
}

const runId = "agent_run_" + "c".repeat(32);
const analysisJobId = "backtest_" + "f".repeat(32);
const bindReceipt = {
  schema_version: "byq-acp-agent-bind-receipt.v1",
  root_run_id: claims.root_run_id,
  runtime_boot_id: claims.runtime_boot_id,
  native_agent_session_id: claims.native_agent_session_id,
  native_parent_session_id: null,
  agent_run_id: runId,
  parent_run_id: null,
  origin: "root",
  depth: 0,
  status: "bound",
  binding_sha256: "d".repeat(64),
};
const requests: Array<{ path: string; headers: Headers; body?: Record<string, unknown> }> = [];
let observationMode: "valid" | "invalid" = "valid";
let ingressMode: "valid" | "invalid" = "valid";
let bindingStatus: "pending" | "bound" = "bound";
let domainMode: "success" | "reject422" | "conflict409" | "timeout" = "success";
let settlementMode: "valid" | "invalid" | "lost-demand" = "valid";
let authorizationDenialMode: "valid" | "missing" | "ok" = "valid";
let backtestAnalysisMode: "success" | "not_found" = "success";
let marketReadMode: "error" | "outcome_unknown" = "error";
let metadataHttpStatus = 422;
let metadataAuditHttpStatus = 200;
let rootBound = false;
let ingressSequence = 0;
const settlements: Array<Record<string, unknown>> = [];
const observedIngress = new Map<string, { receipt: Record<string, unknown>; arguments: Record<string, unknown> }>();
const backend = createServer(async (req, res) => {
  const chunks: Buffer[] = [];
  for await (const chunk of req) chunks.push(Buffer.from(chunk));
  const raw = Buffer.concat(chunks).toString("utf8");
  const body = raw ? JSON.parse(raw) as Record<string, unknown> : undefined;
  const entry = { path: req.url ?? "", headers: new Headers(req.headers as Record<string, string>), body };
  requests.push(entry);
  const send = (status: number, value: unknown) => {
    res.writeHead(status, { "content-type": "application/json" });
    res.end(JSON.stringify(value));
  };

  if (req.url === "/internal/acp/tool-ingress-observe") {
    assert.equal(req.method, "POST");
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    assert.equal(entry.headers.get("x-byq-owner-principal"), claims.owner_principal);
    assert.equal(entry.headers.get("x-byq-workspace-id"), claims.workspace_id);
    assert.equal(entry.headers.get("x-byq-actor-principal"), claims.actor_principal);
    assert.equal(entry.headers.get("x-byq-trace-id"), claims.trace_id);
    assert.equal(entry.headers.get("x-byq-session-id"), claims.session_id);
    assert.equal(entry.headers.get("x-byq-dsh-run-id"), claims.dsh_run_id);
    assert.equal(entry.headers.get("x-byq-runtime-boot-id"), claims.runtime_boot_id);
    assert.equal(entry.headers.get("x-byq-root-run-id"), claims.root_run_id);
    assert.equal(body?.schema_version, "byq-acp-tool-ingress-observe.v1");
    assert.equal(body?.root_run_id, claims.root_run_id);
    assert.equal(body?.runtime_boot_id, claims.runtime_boot_id);
    assert.equal(body?.native_root_session_id, claims.native_root_session_id);
    assert.equal(body?.native_agent_session_id, claims.native_agent_session_id);
    assert.equal(body?.native_parent_session_id, null);
    assert.equal(body?.origin, "root");
    assert.equal(body?.depth, 0);
    assert.match(String(body?.mcp_request_id), /^[0-9a-f]{32}$/);
    assert.equal(typeof body?.tool_name, "string");
    assert.ok(body?.arguments && typeof body.arguments === "object");
    const bootstrap = ["byq_health", "byq_agent_roles", "byq_agent_context"].includes(String(body?.tool_name));
    const receipt = { schema_version: "byq-acp-tool-ingress-receipt.v1",
      mcp_request_id: ingressMode === "invalid" ? "f".repeat(32) : body?.mcp_request_id,
      root_run_id: claims.root_run_id, runtime_boot_id: claims.runtime_boot_id,
      native_root_session_id: claims.native_root_session_id,
      native_agent_session_id: claims.native_agent_session_id, native_parent_session_id: null,
      origin: "root", depth: 0, tool_name: body?.tool_name,
      agent_run_id: rootBound ? runId : (bootstrap ? null : runId),
      sequence: ++ingressSequence, event_sha256: "a".repeat(64) };
    observedIngress.set(String(body?.mcp_request_id), {
      receipt, arguments: body?.arguments as Record<string, unknown>,
    });
    send(200, receipt);
    return;
  }

  if (req.url === "/internal/acp/agent-authorize") {
    assert.equal(req.method, "POST");
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    assert.equal(entry.headers.get("x-byq-owner-principal"), claims.owner_principal);
    assert.equal(entry.headers.get("x-byq-root-run-id"), claims.root_run_id);
    assert.equal(entry.headers.get("x-byq-runtime-boot-id"), claims.runtime_boot_id);
    assert.equal(entry.headers.get("x-byq-acp-native-agent-session-id"), claims.native_agent_session_id);
    assert.equal(entry.headers.get("x-byq-acp-native-root-session-id"), claims.native_root_session_id);
    assert.equal(entry.headers.get("x-byq-acp-origin"), "root");
    assert.equal(entry.headers.get("x-byq-acp-depth"), "0");
    assert.deepEqual(body && Object.keys(body).sort(), ["arguments", "mcp_request_id", "schema_version"]);
    assert.equal(body?.schema_version, "byq-acp-agent-authorize.v1");
    const observed = observedIngress.get(String(body?.mcp_request_id));
    assert.ok(observed, "private authorization must refer to a previously persisted ingress");
    assert.equal(observed.receipt.tool_name, "byq_agent_authorize");
    assert.equal(observed.receipt.agent_run_id,
      (body?.arguments as Record<string, unknown>).run_id,
      "the authorization AgentRun must be the AgentRun bound to this native Agent ingress");
    assert.deepEqual(body?.arguments, observed.arguments,
      "Backend authorization input must match the exact observed arguments");
    const authorization = { authorized: authorizationDenialMode === "ok",
      decision: authorizationDenialMode === "ok" ? "allowed" : "denied",
      run_id: runId, role_id: "market_researcher",
      action: (body?.arguments as Record<string, unknown>).action };
    if (authorizationDenialMode === "missing") {
      send(200, { status: "denied", authorization });
      return;
    }
    if (authorizationDenialMode === "ok") {
      send(200, { status: "ok", authorization });
      return;
    }
    const refusalBase = { schema_version: "byq-acp-authorization-denial-receipt.v1",
      mcp_request_id: body?.mcp_request_id, root_run_id: observed.receipt.root_run_id,
      runtime_boot_id: observed.receipt.runtime_boot_id,
      native_agent_session_id: observed.receipt.native_agent_session_id,
      agent_run_id: observed.receipt.agent_run_id, tool_name: "byq_agent_authorize",
      arguments_sha256: sha256(observed.arguments), event_sha256: observed.receipt.event_sha256,
      reason: "role_tool_not_allowed", outcome: "denied", audit_id: "agent_audit_" + "8".repeat(32) };
    const refusalReceipt = { ...refusalBase, receipt_sha256: sha256(refusalBase) };
    send(200, { status: "denied", authorization, refusal_receipt: refusalReceipt });
    return;
  }

  if (req.url === "/internal/acp/tool-ingress-abort") {
    assert.equal(req.method, "POST");
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    assert.equal(body?.schema_version, "byq-acp-tool-ingress-abort.v1");
    assert.equal(body?.root_run_id, claims.root_run_id);
    assert.equal(body?.runtime_boot_id, claims.runtime_boot_id);
    assert.equal(body?.native_agent_session_id, claims.native_agent_session_id);
    assert.match(String(body?.mcp_request_id), /^[0-9a-f]{32}$/);
    send(200, { schema_version: "byq-acp-tool-ingress-abort-receipt.v1",
      mcp_request_id: body?.mcp_request_id, root_run_id: claims.root_run_id,
      runtime_boot_id: claims.runtime_boot_id,
      native_root_session_id: claims.native_root_session_id,
      native_agent_session_id: claims.native_agent_session_id,
      native_parent_session_id: null, origin: "root", depth: 0,
      tool_name: body?.tool_name, arguments_sha256: "a".repeat(64),
      sequence: ++ingressSequence, event_sha256: "b".repeat(64),
      outcome: "aborted_before_dispatch", abort_sha256: "c".repeat(64) });
    return;
  }

  if (req.url === "/internal/acp/tool-ingress-settle") {
    assert.equal(req.method, "POST");
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    assert.equal(body?.schema_version, "byq-acp-tool-ingress-settle.v1");
    assert.equal(body?.root_run_id, claims.root_run_id);
    assert.equal(body?.runtime_boot_id, claims.runtime_boot_id);
    assert.equal(body?.native_root_session_id, claims.native_root_session_id);
    assert.equal(body?.native_agent_session_id, claims.native_agent_session_id);
    assert.equal(body?.native_parent_session_id, null);
    assert.equal(body?.origin, "root");
    assert.equal(body?.depth, 0);
    assert.match(String(body?.mcp_request_id), /^[0-9a-f]{32}$/);
    assert.ok(Number.isSafeInteger(body?.sequence) && Number(body?.sequence) > 0);
    assert.match(String(body?.event_sha256), /^[0-9a-f]{64}$/);
    assert.ok(["settled", "unknown", "denied"].includes(String(body?.outcome)));
    if (body?.outcome === "denied") {
      assert.ok(body.refusal_receipt && typeof body.refusal_receipt === "object",
        "denied settlement requires the private exact Backend refusal receipt");
      const refusalReceipt = body.refusal_receipt as Record<string, unknown>;
      assert.equal(refusalReceipt.mcp_request_id, body.mcp_request_id);
      assert.equal(refusalReceipt.event_sha256, body.event_sha256);
    } else {
      assert.equal(body?.refusal_receipt, undefined,
        "existing settled and unknown requests retain their previous closed shape");
    }
    settlements.push(body!);
    const commonReceipt = { schema_version: "byq-acp-tool-ingress-settle-receipt.v1",
      mcp_request_id: body?.mcp_request_id, root_run_id: claims.root_run_id,
      runtime_boot_id: claims.runtime_boot_id, native_agent_session_id: claims.native_agent_session_id,
      tool_name: body?.tool_name, sequence: body?.sequence,
      event_sha256: settlementMode === "invalid" || (settlementMode === "lost-demand"
        && body?.tool_name === "byq_data_demand_create") ? "f".repeat(64) : body?.event_sha256,
      outcome: body?.outcome };
    if (body?.outcome === "denied") {
      const refusalReceipt = body.refusal_receipt as Record<string, unknown>;
      const refusalReceiptSha = String(refusalReceipt.receipt_sha256);
      const settlementFields = { mcp_request_id: body.mcp_request_id, root_run_id: body.root_run_id,
        runtime_boot_id: body.runtime_boot_id, native_agent_session_id: body.native_agent_session_id,
        tool_name: body.tool_name, sequence: body.sequence, event_sha256: body.event_sha256,
        outcome: "denied", refusal_receipt_sha256: refusalReceiptSha };
      send(200, { ...commonReceipt, refusal_receipt_sha256: refusalReceiptSha,
        settlement_sha256: sha256(settlementFields) });
    } else {
      send(200, { ...commonReceipt, settlement_sha256: "9".repeat(64),
        ...(body?.index_data_version ? { index_data_version: body.index_data_version } : {}),
        ...(body?.fund_data_version ? { fund_data_version: body.fund_data_version } : {}),
        ...(body?.industry_data_version ? { industry_data_version: body.industry_data_version } : {}),
        ...(body?.series_data_version ? { series_data_version: body.series_data_version } : {}),
        ...(body?.macro_data_version ? { macro_data_version: body.macro_data_version } : {}) });
    }
    return;
  }

  if (req.url === "/internal/acp/market-read-audit") {
    assert.equal(req.method, "POST");
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    assert.equal(entry.headers.get("x-byq-acp-native-agent-session-id"), claims.native_agent_session_id);
    assert.equal(entry.headers.get("x-byq-acp-native-root-session-id"), claims.native_root_session_id);
    assert.equal(entry.headers.get("x-byq-acp-origin"), claims.origin);
    assert.equal(entry.headers.get("x-byq-acp-depth"), "0");
    assert.equal(entry.headers.get("x-byq-acp-observation-id"), body?.mcp_request_id,
      "Backend audit is bound to the exact observed read and native context");

    assert.ok(["success", "failed", "unknown"].includes(String(body?.outcome)));
    const observed = observedIngress.get(String(body?.mcp_request_id));
    assert.ok(observed);
    if (["byq_market_session_context", "byq_market_data_capabilities"].includes(String(observed.receipt.tool_name))) {
      assert.equal(body?.schema_version, "byq-acp-market-read-audit.v1");
    } else {
      assert.equal(body?.schema_version, "byq-acp-managed-research-audit.v1");
      assert.deepEqual(body?.arguments, observed.arguments);
      const auth = observedIngress.get(String(body?.authorization_request_id));
      assert.equal(auth?.receipt.tool_name, "byq_agent_authorize");
      assert.equal(auth?.arguments.action, observed.receipt.tool_name);
      assert.equal(Number(auth?.receipt.sequence) + 1, observed.receipt.sequence);
    }
    if (metadataAuditHttpStatus !== 200) {
      send(metadataAuditHttpStatus, { detail: "synthetic metadata audit denial" });
      return;
    }
    send(200, { status: "ok", action: observed.receipt.tool_name,
      mcp_request_id: body?.mcp_request_id, audit_id: "agent_audit_" + "e".repeat(32) });
    return;
  }

  if (req.url === "/internal/acp/domain-call-observe") {
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    assert.equal(entry.headers.get("x-byq-owner-principal"), claims.owner_principal);
    assert.equal(entry.headers.get("x-byq-workspace-id"), claims.workspace_id);
    assert.equal(entry.headers.get("x-byq-actor-principal"), claims.actor_principal);
    assert.equal(entry.headers.get("x-byq-trace-id"), claims.trace_id);
    assert.equal(entry.headers.get("x-byq-session-id"), claims.session_id);
    assert.equal(entry.headers.get("x-byq-dsh-run-id"), claims.dsh_run_id);
    assert.equal(entry.headers.get("x-byq-runtime-boot-id"), claims.runtime_boot_id);
    assert.equal(entry.headers.get("x-byq-root-run-id"), claims.root_run_id);
    assert.equal(body?.schema_version, "byq-acp-domain-call-observe.v1");
    assert.equal(body?.native_agent_session_id, claims.native_agent_session_id);
    if (observationMode === "invalid") {
      send(200, { schema_version: "byq-acp-domain-call-observation-receipt.v1",
        mcp_request_id: "f".repeat(32), root_run_id: claims.root_run_id,
        sequence: 1, event_sha256: "e".repeat(64) });
      return;
    }
    send(200, { schema_version: "byq-acp-domain-call-observation-receipt.v1",
      mcp_request_id: body?.mcp_request_id, root_run_id: claims.root_run_id,
      sequence: 1, event_sha256: "e".repeat(64) });
    return;
  }

  if (req.url === "/v1/agents/runs" && req.method === "POST") {
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    assert.equal(entry.headers.get("x-byq-acp-native-agent-session-id"), claims.native_agent_session_id);
    assert.equal(entry.headers.get("x-byq-acp-native-root-session-id"), claims.native_root_session_id);
    assert.equal(entry.headers.get("x-byq-acp-native-parent-session-id"), "");
    assert.equal(entry.headers.get("x-byq-acp-origin"), "root");
    assert.equal(entry.headers.get("x-byq-acp-depth"), "0");
    assert.equal(entry.headers.get("x-byq-owner-principal"), claims.owner_principal,
      "signed claims replace all spoofed caller headers");
    assert.equal(entry.headers.get("x-byq-root-run-id"), claims.root_run_id);
    assert.equal(body?.parent_run_id, undefined);
    send(201, { run: { run_id: runId, parent_run_id: null, status: "active" } });
    return;
  }
  if (req.url?.startsWith("/v1/agents/runs/registration-receipt?")) {
    assert.equal(req.method, "GET");
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    send(200, { run: { run_id: runId, parent_run_id: null, status: "active" } });
    return;
  }
  if (req.url === "/v1/data-center/capabilities/catalog") {
    assert.equal(req.method, "POST");
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    const observed = observedIngress.get(entry.headers.get("x-byq-acp-observation-id") ?? "");
    assert.ok(observed);
    assert.deepEqual(body, observed.arguments, "the wire body matches the catalog ingress exactly");
    send(200, { schema_version: "local-catalog.v1", dataset: "funds", version: "a".repeat(64),
      offset: 0, limit: 20, total: 0, next_offset: null, items: [],
      counts: { market: {}, status: {}, category: {}, exchange: {} },
      provenance: { source: "tushare", endpoint: "fund_basic", source_version: null, observed_at: null },
      coverage: { status: "no_rows_observed", scope: "shared", inventory_total: 0 } });
    return;
  }
  if (req.url === "/v1/data/research/daily"
    || req.url === "/v1/data/research/session-context"
    || req.url === "/v1/data-center/capabilities"
    || req.url === "/v1/data/research/valuation"
    || req.url === "/v1/data/research/fundamentals") {
    if (req.url === "/v1/data/research/daily") {
      assert.equal(req.method, "POST");
      assert.deepEqual(body, { ts_code: "600036.SH" },
        "the regression reproduces the exact one-argument daily query that received Backend 422");
    } else if (req.url === "/v1/data/research/session-context"
      || req.url === "/v1/data-center/capabilities") {
      assert.equal(req.method, "GET");
    } else {
      assert.equal(req.method, "POST");
    }
    if (req.url === "/v1/data/research/daily" && marketReadMode === "outcome_unknown") {
      send(200, { status: "outcome_unknown" });
      return;
    }
    if (req.url === "/v1/data/research/session-context" || req.url === "/v1/data-center/capabilities") {
      send(metadataHttpStatus, { detail: "synthetic persisted-market metadata read error" });
      return;
    }
    send(422, { detail: "synthetic persisted-market read error" });
    return;
  }
  if (req.url === "/internal/acp/agent-bind") {
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    assert.deepEqual(body, { schema_version: "byq-acp-agent-bind.v1", root_run_id: claims.root_run_id,
      runtime_boot_id: claims.runtime_boot_id, native_root_session_id: claims.native_root_session_id,
      native_agent_session_id: claims.native_agent_session_id, native_parent_session_id: null,
      origin: "root", depth: 0, agent_run_id: runId, parent_run_id: null });
    rootBound = true;
    send(200, bindReceipt);
    return;
  }
  if (req.url?.startsWith("/internal/acp/agent-binding?")) {
    assert.equal(req.method, "GET");
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    send(200, { schema_version: "byq-acp-agent-binding-status.v1", root_run_id: claims.root_run_id,
      runtime_boot_id: claims.runtime_boot_id, native_agent_session_id: claims.native_agent_session_id,
      status: bindingStatus, ...(bindingStatus === "bound" ? { receipt: bindReceipt } : {}) });
    return;
  }
  if (req.method === "GET" && req.url === "/v1/agent/data-demand-notifications") {
    assert.equal(entry.headers.get("x-byq-root-run-id"), claims.root_run_id);
    send(200, { notifications: [] });
    return;
  }
  if (req.method === "GET" && req.url === "/v1/agent/research-context") {
    assert.equal(entry.headers.get("x-byq-root-run-id"), claims.root_run_id);
    send(200, { schema_version: "research-task-context.v1", status: "available", has_more: false, tasks: [] });
    return;
  }
  const analysisUrl = new URL(req.url ?? "/", "http://backend");
  const analysisJob = analysisUrl.pathname.match(/^\/v1\/research\/backtests\/(backtest_[0-9a-f]{32})\/analysis$/);
  if (req.method === "GET" && analysisJob) {
    assert.equal(analysisJob[1], analysisJobId, "the requested immutable Job ID is preserved");
    assert.equal(entry.headers.get("authorization"), null, "the MCP bearer is not forwarded to the read endpoint");
    assert.equal(entry.headers.get("x-byq-owner-principal"), claims.owner_principal);
    assert.equal(entry.headers.get("x-byq-workspace-id"), claims.workspace_id);
    assert.equal(entry.headers.get("x-byq-actor-principal"), claims.actor_principal);
    assert.equal(entry.headers.get("x-byq-trace-id"), claims.trace_id);
    assert.equal(entry.headers.get("x-byq-session-id"), claims.session_id);
    assert.equal(entry.headers.get("x-byq-dsh-run-id"), claims.dsh_run_id);
    assert.equal(entry.headers.get("x-byq-runtime-boot-id"), claims.runtime_boot_id);
    assert.equal(entry.headers.get("x-byq-root-run-id"), claims.root_run_id);
    assert.equal(entry.headers.get("x-byq-acp-observation-id"), null,
      "read-only analysis uses trusted signed scope; generic ingress IDs stay private to MCP");
    const section = analysisUrl.searchParams.get("section");
    const limit = Number(analysisUrl.searchParams.get("limit"));
    const offset = Number(analysisUrl.searchParams.get("offset"));
    assert.ok(["summary", "trades", "blocked_trades", "logs"].includes(String(section)));
    assert.ok(Number.isInteger(limit) && limit >= 1 && limit <= 20);
    assert.equal(offset, 0, "the existing one-page request schema remains unchanged");
    if (backtestAnalysisMode === "not_found") {
      send(404, { detail: "not found" });
      return;
    }
    send(200, { job_id: analysisJobId, analysis: {
      schema_version: "backtest-analysis.v1",
      section,
      summary: { total_return: 0.12 },
      ...(section === "summary" ? {} : {
        page: { items: [{ sample: section }], total: 9, limit, offset, has_more: true },
      }),
    } });
    return;
  }
  if (req.url === "/v1/research/strategies/validate") {
    if (domainMode === "reject422") {
      send(422, { detail: { schema_version: "domain-call-admission.v1", state: "correctable_failure",
        reason: "domain_validation_failed", validation: { schema_version: "strategy-validation-problem.v1",
          field: "strategy.script", code: "invalid_strategy", repair_limit: 999 } } });
      return;
    }
    if (domainMode === "conflict409") {
      send(409, { detail: "request conflicts with an existing mutable result" });
      return;
    }
    if (domainMode === "timeout") {
      await delay(8_500);
      send(200, { artifact: { artifact_id: "artifact_" + "f".repeat(32), status: "validated" } });
      return;
    }
    send(200, { artifact: { artifact_id: "artifact_" + "e".repeat(32), status: "validated" } });
    return;
  }
  if (req.url === "/v1/agent/data-demands" && req.method === "POST") {
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    assert.equal(entry.headers.get("x-byq-acp-origin"), "root");
    assert.equal(entry.headers.get("x-byq-root-run-id"), claims.root_run_id);
    assert.equal(entry.headers.get("x-byq-runtime-boot-id"), claims.runtime_boot_id);
    const observed = observedIngress.get(String(entry.headers.get("x-byq-acp-observation-id")));
    assert.ok(observed);
    assert.equal(observed.receipt.tool_name, "byq_data_demand_create");
    if (body?.idempotency_key === "paused-test") {
      send(409, {detail: {code: "research_sync_paused"}});
      return;
    }
    assert.deepEqual(body, observed.arguments);
    if (body?.idempotency_key === "oversized-nav") {
      send(202, { preparation: { request_id: null, status: "fund_too_many_sessions", scope: {
        asset_type: "fund", symbols: ["015915.OF"], use_case: "research", nav_basis: "unit_nav",
        start_date: "20261016", end_date: "20261214", as_of_date: "20261214",
      } } });
      return;
    }
    if (body?.idempotency_key === "unproven-nav") {
      send(422, { detail: "fund_too_many_sessions" });
      return;
    }
    send(202, {
      demand: { schema_version: "data-demand.v1", demand_id: "datademand_" + "e".repeat(32), status: "queued" },
      auto_continuation: { status: "waiting" },
    });
    return;
  }
  if (req.url === "/v1/data/research/index-daily" && req.method === "POST") {
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    assert.equal(entry.headers.get("x-byq-root-run-id"), claims.root_run_id);
    assert.equal(entry.headers.get("x-byq-runtime-boot-id"), claims.runtime_boot_id);
    const observed = observedIngress.get(String(entry.headers.get("x-byq-acp-observation-id")));
    assert.ok(observed);
    assert.equal(observed.receipt.tool_name, "byq_market_index_daily");
    assert.deepEqual(body, observed.arguments);
    send(200, { state: "ready", data_version: body?.data_version, rows: [{ symbol: "000300.SH" }] });
    return;
  }
  if (req.url === "/v1/data/research/series" && req.method === "POST") {
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    assert.equal(entry.headers.get("x-byq-root-run-id"), claims.root_run_id);
    const observed = observedIngress.get(String(entry.headers.get("x-byq-acp-observation-id")));
    assert.equal(observed?.receipt.tool_name, "byq_market_series");
    assert.deepEqual(body, observed?.arguments);
    if (body?.endpoint === "fina_indicator") {
      send(200, { ...body, state: "not_prepared", rows: [], data_version: null });
      return;
    }
    if (body?.endpoint === "fund_screen" && body?.end_date === "20250104") {
      send(422, { detail: { code: "historical_date_required", field: "end_date",
        latest_allowed_date: "20250103", private: "private-provider-token" } });
      return;
    }
    const listedScreen = body?.endpoint === "fund_screen" && String(body?.symbol).startsWith("场内");
    if (listedScreen && body?.symbol === "场内全部") {
      send(200, { ...body, state: "ready", offset: 0, next_offset: null, total_rows: 1,
        integrity: { status: "observed_only", segment_count: 1, missing_count: null,
          market: "E", category: null, catalog_source: "local", catalog_version: "ab".repeat(16),
          detail_count: 1, matching_classes: 1, distinct_products: 1, full_scan: true, deep_scan: false,
          selection_order: "global_return", ranking_version: "b".repeat(64),
          batch: { explicit: true, requested_start: 1, requested_end: 1, screened_start: 1, screened_end: 1,
            next_selector: null, shortfall_reason: null } },
        analysis: { count: 1, basis: "price", eligible_count: 0, excluded_count: 1, global_ranking: [] },
        rows: [{ fund_code: "160119.SZ", gaps: ["价格不足"] }] });
      return;
    }
    if (listedScreen && body?.data_version === "a".repeat(64)) {
      send(200, { ...body, state: "ready", offset: 0, next_offset: null, total_rows: 0,
        integrity: { status: "observed_only", segment_count: 1, missing_count: null,
          market: "E", category: "混合型", catalog_source: "local", catalog_version: "ab".repeat(16),
          detail_count: 0, matching_classes: 0, distinct_products: 0 },
        analysis: { count: 0 }, rows: [] });
      return;
    }
    send(200, { ...body, state: "ready", offset: 0, next_offset: null, total_rows: 1,
      integrity: { status: "observed_only", segment_count: 31, missing_count: null, dates_sha256: "f".repeat(64),
        ...(listedScreen ? { market: "E", category: "混合型", catalog_source: "local", catalog_version: "a".repeat(64) } : {}) },
      analysis: { count: 1 }, rows: body?.endpoint === "fund_screen"
        ? [{fund_code: listedScreen ? "160119.SZ" : "123456.OF", name: "示例行业基金"}]
        : [{ ts_code: body?.symbol, close: 2 }] });
    return;
  }
  if (req.url === "/v1/data/research/macro-releases" && req.method === "POST") {
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    const observed = observedIngress.get(String(entry.headers.get("x-byq-acp-observation-id")));
    assert.equal(observed?.receipt.tool_name, "byq_market_macro_releases");
    assert.deepEqual(body, observed?.arguments);
    send(200, { state: "ready", data_version: body?.data_version, rows: [{ series: "gdp_annual" }] });
    return;
  }
  if (req.url === "/v1/data/research/industry-comparison" && req.method === "POST") {
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    const observed = observedIngress.get(String(entry.headers.get("x-byq-acp-observation-id")));
    assert.ok(observed);
    assert.equal(observed.receipt.tool_name, "byq_market_industry_comparison");
    assert.deepEqual(body, observed.arguments);
    if (body?.data_version === "c".repeat(64)) {
      const projection = body.mode === "breadth"
        ? { industries: [{ index_code: "801010.SI", participants: 25 }] }
        : { industry_rows: [["20261202", "801010.SI", 100]] };
      send(200, { state: "ready", data_version: body.data_version, ...projection });
    } else {
      send(200, { state: "partial", missing_industry_dates: ["20261203"] });
    }
    return;
  }
  if (req.url === "/v1/data/research/fund" && req.method === "POST") {
    assert.equal(entry.headers.get("authorization"), `Bearer ${backendProof}`);
    const observed = observedIngress.get(String(entry.headers.get("x-byq-acp-observation-id")));
    assert.ok(observed);
    assert.equal(observed.receipt.tool_name, "byq_market_fund_research");
    assert.deepEqual(body, observed.arguments);
    const rows = body?.scope_kind === "etf_price_share_research"
      ? [{ trade_date: "20261203", etf_close: 0.841, benchmark_close: 5035, share_ten_thousand: 2034600.72 }]
      : [{ nav_date: "20261203", ann_date: "20261203", unit_nav: 1.58 }];
    const projection = body?.scope_kind === "fund_holdings_research" ? { report_period: "20241231", report_announcement_date: "20250122", positions: [{ symbol: "688981.SH" }] }
      : body?.scope_kind === "fund_dividend_research" ? { events: [{ ts_code: "510880.SH", ann_date: "20260116", div_cash: 0.143 }] } : body?.scope_kind === "etf_split_research" ? { rows: [{trade_date:"20260701"}] } : { rows };
    send(200, { ...body, state: "ready", data_version: "d".repeat(64), ...projection,
      ...(body?.scope_kind === "etf_price_share_research" ? { benchmark_symbol: "000300.SH" } : {}),
      start_date: String(body?.start_date).replaceAll("-", ""),
      end_date: String(body?.end_date).replaceAll("-", ""),
      as_of_date: body?.as_of_date ? String(body.as_of_date).replaceAll("-", "") : undefined,
    });
    return;
  }
  if (req.url === "/v1/research/backtest-tasks" && req.method === "POST") {
    const authorization = entry.headers.get("authorization");
    if (authorization === `Bearer ${backendProof}`) {
      const observationId = entry.headers.get("x-byq-acp-observation-id");
      assert.equal(entry.headers.get("x-byq-acp-native-agent-session-id"), claims.native_agent_session_id);
      assert.equal(entry.headers.get("x-byq-acp-native-root-session-id"), claims.native_root_session_id);
      assert.equal(entry.headers.get("x-byq-acp-native-parent-session-id"), "");
      assert.equal(entry.headers.get("x-byq-acp-origin"), "root");
      assert.equal(entry.headers.get("x-byq-acp-depth"), "0");
      assert.equal(entry.headers.get("x-byq-root-run-id"), claims.root_run_id);
      assert.equal(entry.headers.get("x-byq-runtime-boot-id"), claims.runtime_boot_id);
      assert.match(String(observationId), /^[0-9a-f]{32}$/);
      const observed = observedIngress.get(String(observationId));
      assert.ok(observed, "backtest admission must use the exact observed generic ingress ID");
      assert.equal(observed.receipt.mcp_request_id, observationId);
      assert.equal(observed.receipt.tool_name, "byq_backtest_task_create");
      assert.deepEqual(body, observed.arguments,
        "the final Backend body must exactly match the Zod-normalized observed arguments");
    } else {
      assert.equal(authorization, null, "legacy backtest create must not receive the Backend proof bearer");
      assert.equal(entry.headers.get("x-byq-acp-native-agent-session-id"), null);
      assert.equal(entry.headers.get("x-byq-acp-native-root-session-id"), null);
      assert.equal(entry.headers.get("x-byq-acp-native-parent-session-id"), null);
      assert.equal(entry.headers.get("x-byq-acp-origin"), null);
      assert.equal(entry.headers.get("x-byq-acp-depth"), null);
      assert.equal(entry.headers.get("x-byq-acp-observation-id"), null);
    }
    send(201, { task: { task_id: body?.task_id, status: "prepared" } });
    return;
  }
  send(404, { detail: "not found" });
});
await new Promise<void>(resolve => backend.listen(0, "127.0.0.1", resolve));
const backendAddress = backend.address();
assert.ok(backendAddress && typeof backendAddress === "object");
const portReserve = createServer();
await new Promise<void>(resolve => portReserve.listen(0, "127.0.0.1", resolve));
const serviceAddress = portReserve.address();
assert.ok(serviceAddress && typeof serviceAddress === "object");
await new Promise<void>(resolve => portReserve.close(() => resolve()));
const mcp = spawn(process.execPath, ["dist/src/server.js"], { env: { ...process.env,
  PORT: String(serviceAddress.port),
  BYQ_MCP_TOKEN: legacyToken,
  BYQ_MCP_ACP_DISCOVERY_TOKEN: discoveryToken,
  BYQ_MCP_ACP_SIGNING_KEY: signingKey,
  BYQ_MCP_BACKEND_PROOF_TOKEN: backendProof,
  BYQ_BACKEND_URL: `http://127.0.0.1:${backendAddress.port}`,
}, stdio: "ignore" });
const endpoint = `http://127.0.0.1:${serviceAddress.port}/mcp/v1`;
const auth = (token: string) => ({ token: async () => token });
const client = (token: string, headers: Record<string, string> = {}) => {
  const value = new Client({ name: "acp-ingress-test", version: "1.0.0" });
  return { value, connect: () => value.connect(new StreamableHTTPClientTransport(new URL(endpoint), {
    authProvider: auth(token), requestInit: { headers },
  })) };
};
const discovery = client(discoveryToken, {
  "x-byq-continuation-reservation": "continuation_" + "f".repeat(32),
  "x-byq-root-run-id": "f".repeat(32),
});
const acp = client(acpBearer(), {
  "x-byq-owner-principal": "mallory", "x-byq-workspace-id": "workspace_attacker",
  "x-byq-actor-principal": "mallory", "x-byq-trace-id": "fake-trace",
  "x-byq-session-id": "fake-session", "x-byq-dsh-run-id": "fake-generation",
  "x-byq-runtime-boot-id": "f".repeat(32), "x-byq-root-run-id": "f".repeat(32),
  "x-byq-acp-observation-id": "f".repeat(32),
});
const clients = [discovery.value, acp.value];
try {
  let ready = false;
  for (let attempt = 0; attempt < 50; attempt += 1) {
    ready = await fetch(`http://127.0.0.1:${serviceAddress.port}/healthz`).then(response => response.ok).catch(() => false);
    if (ready) break;
    await delay(50);
  }
  assert.ok(ready, "MCP service must be ready with isolated discovery and signed Agent credentials");

  await discovery.connect();
  const listed = await discovery.value.listTools();
  assert.ok(listed.tools.some(tool => tool.name === "byq_strategy_validate"));
  const beforeDiscoveryCall = requests.length;
  await discovery.value.callTool({ name: "byq_strategy_validate", arguments: {
    task_id: "task-wire", agent_run_id: "run-wire", idempotency_key: "discovery-denied",
    trace_id: "trace-wire", strategy: { strategy_id: "synthetic", name: "Synthetic", category: "custom", script: "pass" },
  } }).catch(() => undefined);
  assert.equal(requests.length, beforeDiscoveryCall,
    "discovery bearer must be rejected before any continuation or protected tool handler");

  await acp.connect();
  const acpTools = await acp.value.listTools();
  assert.ok(acpTools.tools.some(tool => tool.name === "byq_agent_run_start"));
  const backtestAnalysisTool = acpTools.tools.find(tool => tool.name === "byq_backtest_analysis_get");
  assert.ok(backtestAnalysisTool);
  assert.doesNotMatch(backtestAnalysisTool.description ?? "", /remaining calls|analysis_page_budget|exhaustion/i);
  const strategyValidationTool = acpTools.tools.find(tool => tool.name === "byq_strategy_validate");
  assert.ok(strategyValidationTool);
  assert.match(strategyValidationTool.description ?? "", /authoritative strategy contract/);
  assert.doesNotMatch(strategyValidationTool.description ?? "", /at most one repair|correct_once|repair_limit/i);
  const beforeBootstrap = requests.length;
  const bootstrap = await acp.value.callTool({ name: "byq_agent_context", arguments: {} });
  assert.equal(bootstrap.isError, false);
  const bootstrapIngress = requests.find(request => request.path === "/internal/acp/tool-ingress-observe"
    && request.body?.tool_name === "byq_agent_context");
  const bootstrapForward = requests.find(request => request.path === "/v1/agent/data-demand-notifications");
  assert.ok(bootstrapIngress && bootstrapForward);
  assert.ok(requests.indexOf(bootstrapIngress) >= beforeBootstrap
    && requests.indexOf(bootstrapIngress) < requests.indexOf(bootstrapForward),
    "pre-bind bootstrap calls require durable null-AgentRun ingress before Backend forwarding");
  assert.equal(bootstrapIngress.body?.tool_name, "byq_agent_context");
  assert.equal(settlements.find(entry => entry.mcp_request_id === bootstrapIngress.body?.mcp_request_id)?.outcome,
    "settled");
  const started = await acp.value.callTool({ name: "byq_agent_run_start", arguments: {
    role_id: "quant_orchestrator", idempotency_key: "acp-root-registration",
  } });
  assert.equal(started.isError, false);
  const registrationIndex = requests.findIndex(request => request.path === "/v1/agents/runs");
  const bindIndex = requests.findIndex(request => request.path === "/internal/acp/agent-bind");
  assert.ok(registrationIndex >= 0 && bindIndex > registrationIndex,
    "native binding follows the existing Backend registration receipt and precedes success to the caller");
  assert.equal(requests.filter(request => request.path === "/internal/acp/tool-ingress-observe"
    && request.body?.tool_name === "byq_agent_run_start").length, 0,
  "AgentRun start uses pending-to-bound registration instead of generic tool ingress");

  const deniedAuthorizationArgs = { run_id: runId, action: "byq_ml_training_create" };
  const deniedAuthorization = await acp.value.callTool({ name: "byq_agent_authorize",
    arguments: deniedAuthorizationArgs });
  assert.equal(deniedAuthorization.isError, true,
    "a proved role refusal remains a model-visible authorization error");
  const deniedAuthorizationText = deniedAuthorization.content.find(item => item.type === "text");
  assert.ok(deniedAuthorizationText && deniedAuthorizationText.type === "text");
  const deniedAuthorizationPayload = JSON.parse(deniedAuthorizationText.text) as Record<string, unknown>;
  assert.deepEqual(deniedAuthorizationPayload.backend,
    { status: "agent_forbidden", http_status: 403 },
    "the existing public tool error shape is preserved");
  assert.equal(JSON.stringify(deniedAuthorizationPayload).includes("refusal_receipt"), false,
    "the private proof is never exposed to the model");
  const deniedPrivateRequest = requests.slice().reverse().find(request =>
    request.path === "/internal/acp/agent-authorize");
  assert.ok(deniedPrivateRequest?.body);
  const deniedRequestId = String(deniedPrivateRequest.body.mcp_request_id);
  const deniedIngressIndex = requests.findIndex(request => request.path === "/internal/acp/tool-ingress-observe"
    && request.body?.mcp_request_id === deniedRequestId);
  const deniedPrivateIndex = requests.findIndex(request => request.path === "/internal/acp/agent-authorize"
    && request.body?.mcp_request_id === deniedRequestId);
  assert.ok(deniedIngressIndex >= 0 && deniedPrivateIndex > deniedIngressIndex,
    "the trusted authorization endpoint runs only after the exact ingress was observed");
  assert.equal(requests.filter(request => request.path === "/v1/agents/authorize").length, 0,
    "ordinary ACP authorization never falls back to the public endpoint");
  assert.equal(settlements.find(entry => entry.mcp_request_id === deniedRequestId)?.outcome, "denied",
    "a valid receipt is followed by the exact negative Backend settlement ACK");

  authorizationDenialMode = "ok";
  const allowedAuthorizationArgs = { run_id: runId, action: "byq_research_get" };
  const allowedAuthorization = await acp.value.callTool({ name: "byq_agent_authorize",
    arguments: allowedAuthorizationArgs });
  assert.equal(allowedAuthorization.isError, false,
    "a normal authorization query remains a successful MCP result");
  const allowedAuthorizationText = allowedAuthorization.content.find(item => item.type === "text");
  assert.ok(allowedAuthorizationText && allowedAuthorizationText.type === "text");
  const allowedAuthorizationPayload = JSON.parse(allowedAuthorizationText.text) as Record<string, unknown>;
  assert.equal(allowedAuthorizationPayload.status, "ok");
  assert.deepEqual(allowedAuthorizationPayload.authorization, { authorized: true,
    decision: "allowed", run_id: runId, role_id: "market_researcher", action: "byq_research_get" });
  const allowedIngress = requests.slice().reverse().find(request =>
    request.path === "/internal/acp/tool-ingress-observe"
      && (request.body?.arguments as Record<string, unknown> | undefined)?.action === "byq_research_get");
  assert.ok(allowedIngress?.body);
  assert.equal(settlements.find(entry => entry.mcp_request_id === allowedIngress.body?.mcp_request_id)?.outcome,
    "settled", "the existing successful authorization query keeps its normal settled state");

  authorizationDenialMode = "missing";
  const unprovedAuthorization = await acp.value.callTool({ name: "byq_agent_authorize",
    arguments: { ...deniedAuthorizationArgs, action: "byq_backtest_task_execute" } });
  assert.equal(unprovedAuthorization.isError, true);
  const unprovedText = unprovedAuthorization.content.find(item => item.type === "text");
  assert.ok(unprovedText && unprovedText.type === "text");
  assert.equal((JSON.parse(unprovedText.text) as { backend?: { status?: unknown } }).backend?.status,
    "acp_authorization_outcome_unknown",
    "a 200 denial without its exact durable refusal receipt remains unknown");
  const unprovedIngress = requests.slice().reverse().find(request =>
    request.path === "/internal/acp/tool-ingress-observe"
      && (request.body?.arguments as Record<string, unknown> | undefined)?.action === "byq_backtest_task_execute");
  assert.ok(unprovedIngress?.body);
  assert.equal(settlements.find(entry => entry.mcp_request_id === unprovedIngress.body?.mcp_request_id)?.outcome,
    "unknown", "missing refusal evidence cannot be promoted to a known denial");
  authorizationDenialMode = "valid";

  const genericCountBeforeLocalCall = requests.filter(request => request.path === "/internal/acp/tool-ingress-observe").length;
  const localCard = await acp.value.callTool({ name: "byq_workflow_card_propose", arguments: {
    kind: "strategy_draft", title: "草稿", summary: "本地投影", name: "momentum", validation_status: "draft",
  } });
  assert.equal(localCard.isError, false, "local-only Product tools remain available to signed ACP Agents");
  assert.equal(requests.filter(request => request.path === "/internal/acp/tool-ingress-observe").length,
    genericCountBeforeLocalCall, "local-only callbacks do not create Backend ingress records");

  const readOnlyRejection = await acp.value.callTool({ name: "byq_agent_roles", arguments: {} });
  assert.equal(readOnlyRejection.isError, true, "the synthetic Backend returns a definite read-only 404");
  const readOnlyIngress = requests.slice().reverse().find(request => request.path === "/internal/acp/tool-ingress-observe"
    && request.body?.tool_name === "byq_agent_roles");
  assert.ok(readOnlyIngress);
  assert.equal(settlements.find(entry => entry.mcp_request_id === readOnlyIngress.body?.mcp_request_id)?.outcome,
    "settled", "only the explicit read-only allowlist settles a completed read error");

  function managedTrace(start: number) {
    const calls = requests.slice(start);
    assert.match(calls[0].path, /^\/internal\/acp\/agent-binding\?/);
    assert.deepEqual(calls.slice(1, 4).map(c => c.path), [
      "/internal/acp/tool-ingress-observe", "/internal/acp/agent-authorize", "/internal/acp/tool-ingress-settle",
    ]);
    assert.equal(calls[3].body?.outcome, "settled");
    assert.equal(calls[3].body?.mcp_request_id, calls[1].body?.mcp_request_id);
    assert.equal(calls[6].path, "/internal/acp/market-read-audit");
    assert.equal(calls[6].body?.mcp_request_id, calls[4].body?.mcp_request_id);
    assert.equal(calls[6].body?.outcome, "success");
    assert.equal(calls.length, 8);
    return [calls[4], calls[5], calls[7]];
  }
  const autoArgs = { purpose: "research", scope_kind: "capability", capability_id: "market_series",
    fields: ["daily"], symbols: ["000001.SZ"], start_date: "20211231", end_date: "20211231",
    idempotency_key: "auto-test" };
  for (const mode of ["missing", "valid"] as const) {
    authorizationDenialMode = mode;
    const start = requests.length;
    const denied = await acp.value.callTool({name: "byq_data_demand_create", arguments: autoArgs});
    assert.equal(denied.isError, true);
    assert.equal(requests.slice(start).some(r => r.path === "/v1/agent/data-demands"), false);
    assert.equal(requests.at(-1)?.body?.outcome, mode === "missing" ? "unknown" : "denied");
  }
  authorizationDenialMode = "ok";
  metadataAuditHttpStatus = 503;
  const failedAuditStart = requests.length;
  const unverified = await acp.value.callTool({name: "byq_data_demand_create", arguments: autoArgs});
  assert.equal(unverified.isError, true);
  assert.equal(requests.slice(failedAuditStart).filter(r => r.path === "/v1/agent/data-demands").length, 1);
  assert.equal(requests.at(-1)?.body?.outcome, "unknown");
  assert.doesNotMatch(JSON.stringify(unverified.content), /datademand_/);
  metadataAuditHttpStatus = 200;
  settlementMode = "lost-demand";
  const lostStart = requests.length;
  const lost = await acp.value.callTool({name: "byq_data_demand_create", arguments: autoArgs});
  settlementMode = "valid";
  assert.equal(requests.slice(lostStart).filter(r => r.path === "/v1/agent/data-demands").length, 1);
  for (const uncertain of [unverified, lost]) {
    assert.equal(uncertain.isError, true);
    const block = uncertain.content[0];
    assert.ok(block.type === "text");
    const result = JSON.parse(block.text);
    assert.equal(result.status, "outcome_unknown");
    assert.equal(result.retryable, false);
    assert.deepEqual(result.reconciliation.arguments, {idempotency_key: autoArgs.idempotency_key});
  }
  const paused = await acp.value.callTool({name: "byq_data_demand_create",
    arguments: {...autoArgs, idempotency_key: "paused-test"}});
  assert.equal(paused.isError, false);
  assert.equal(requests.at(-2)?.body?.outcome, "failed");
  assert.equal(requests.at(-1)?.body?.outcome, "settled");
  const beforePreparation = requests.length;
  const preparation = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
    purpose: "research", scope_kind: "conversation_research", symbols: ["600036.SH"],
    start_date: "2026-03-30", end_date: "2026-03-30", idempotency_key: "conversation-prep-wire",
  } });
  assert.equal(preparation.isError, false);
  assert.deepEqual(requests.slice(beforePreparation).map(request => request.path), [
    "/internal/acp/tool-ingress-observe", "/v1/agent/data-demands", "/internal/acp/tool-ingress-settle",
  ]);
  assert.equal(requests.at(-1)?.body?.outcome, "settled");
  assert.equal(requests.at(-1)?.body?.mcp_request_id, requests[beforePreparation].body?.mcp_request_id);

  const indexPreparation = {
    purpose: "research", scope_kind: "conversation_index_history", symbols: ["000300.SH", "000905.SH"],
    start_date: "2016-11-25", end_date: "2026-11-24",
  };
  const beforeIndexPreparation = requests.length;
  const correctedKey = "index_history:000300.SH-000905.SH:2016-11-25:2026-11-24";
  for (const invalidKey of ["index history/2016-2026", "-index", `${correctedKey}\n`, "a".repeat(129)]) {
    const invalid = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
      ...indexPreparation, idempotency_key: invalidKey,
    } });
    assert.equal(invalid.isError, true);
    assert.equal(requests.length, beforeIndexPreparation, "invalid arguments must not open a durable ingress");
  }
  const corrected = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
    ...indexPreparation, idempotency_key: correctedKey,
  } });
  assert.equal(corrected.isError, false);
  assert.deepEqual(requests.slice(beforeIndexPreparation).map(request => request.path), [
    "/internal/acp/tool-ingress-observe", "/v1/agent/data-demands", "/internal/acp/tool-ingress-settle",
  ]);
  assert.equal(requests.at(-1)?.body?.outcome, "settled");
  assert.equal(requests.at(-1)?.body?.mcp_request_id, requests[beforeIndexPreparation].body?.mcp_request_id);

  for (const [capabilityId, scope, key] of [
    ["index_daily", indexPreparation, "capability-daily-proof"],
    ["index_valuation", {
      purpose: "research", symbols: ["000905.SH"],
      start_date: "2021-11-29", end_date: "2026-11-24", fields: ["pe_ttm", "pb", "pe"],
    }, "capability-valuation-proof"],
  ] as const) {
    const beforeCapability = requests.length;
    const capability = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
      ...scope, scope_kind: "capability", capability_id: capabilityId, idempotency_key: key,
    } });
    assert.equal(capability.isError, false, `${capabilityId} must carry the existing ACP Backend proof`);
    assert.deepEqual(managedTrace(beforeCapability).map(request => request.path), [
      "/internal/acp/tool-ingress-observe", "/v1/agent/data-demands", "/internal/acp/tool-ingress-settle",
    ]);
  }

  const indexValuationPreparation = {
    purpose: "research", scope_kind: "conversation_index_valuation", symbols: ["000905.SH"],
    start_date: "2021-11-29", end_date: "2026-11-24", fields: ["pe_ttm", "pb", "pe"],
  };
  const beforeIndexValuationPreparation = requests.length;
  const indexValuationKey = "index-valuation:000905.SH:2021-11-29:2026-11-24";
  for (const invalid of [
    { ...indexValuationPreparation, symbols: ["000300.SH"] },
    { ...indexValuationPreparation, fields: ["pe", "pe"] },
    { ...indexValuationPreparation, fields: ["close"] },
  ]) {
    const rejected = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
      ...invalid, idempotency_key: indexValuationKey,
    } });
    assert.equal(rejected.isError, true);
    assert.equal(requests.length, beforeIndexValuationPreparation,
      "invalid index valuation scopes must not open a durable ingress");
  }
  const indexValuationCreated = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
    ...indexValuationPreparation, idempotency_key: indexValuationKey,
  } });
  assert.equal(indexValuationCreated.isError, false);
  assert.deepEqual(requests.slice(beforeIndexValuationPreparation).map(request => request.path), [
    "/internal/acp/tool-ingress-observe", "/v1/agent/data-demands", "/internal/acp/tool-ingress-settle",
  ]);
  assert.equal(requests.at(-1)?.body?.outcome, "settled");

  const beforeIndexRead = requests.length;
  const indexRead = await acp.value.callTool({ name: "byq_market_index_daily", arguments: {
    symbols: ["000300.SH"], start_date: "2016-11-25", end_date: "2026-11-24", data_version: "f".repeat(64),
  } });
  assert.equal(indexRead.isError, false);
  assert.deepEqual(managedTrace(beforeIndexRead).map(request => request.path), [
    "/internal/acp/tool-ingress-observe", "/v1/data/research/index-daily", "/internal/acp/tool-ingress-settle",
  ]);
  assert.equal(requests.at(-1)?.body?.outcome, "settled");
  assert.equal(requests.at(-1)?.body?.mcp_request_id, requests[beforeIndexRead + 4].body?.mcp_request_id);
  assert.equal(requests.at(-1)?.body?.index_data_version, "f".repeat(64));

  const series = { endpoint: "fund_daily", symbol: "510300.SH", start_date: "20200102", end_date: "20250103" };
  const seriesRead = await acp.value.callTool({ name: "byq_market_series",
    arguments: { ...series, data_version: "d".repeat(64) } });
  assert.equal(seriesRead.isError, false);
  assert.equal(requests.at(-1)?.body?.series_data_version, "d".repeat(64));
  // Real SDK, observation, callback and settlement, including the historical
  // ALL hand-off. The screen belongs to the read and never changes job scope.
  const report = await acp.value.callTool({ name: "byq_market_series", arguments: {
    endpoint: "fina_indicator", symbol: "ALL", start_date: "2021-12-31", end_date: "20211231",
    screen: { field: "roe", ascending: false, limit: 3 },
  } });
  assert.equal(report.isError, false);
  const block = report.content[0];
  assert.ok(block.type === "text");
  const draft = JSON.parse(block.text).preparation_args;
  assert.match(draft.idempotency_key, /^research-[a-f0-9]{32}$/);
  assert.deepEqual(draft, { idempotency_key: draft.idempotency_key, purpose: "research", scope_kind: "capability", capability_id: "market_series",
    symbols: ["ALL"], fields: ["fina_indicator"], start_date: "20211231", end_date: "20211231" });
  const beforeFiscal = requests.length;
  const fiscalDemand = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
    ...draft, start_date: "2021-12-31", end_date: "2021-12-31",
  } });
  assert.equal(fiscalDemand.isError, false);
  assert.equal(requests.length, beforeFiscal + 8);
  assert.deepEqual(managedTrace(beforeFiscal)[1].body, draft);
  assert.equal(requests.at(-1)?.body?.outcome, "settled");
  const seriesDemand = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
    purpose: "research", scope_kind: "capability", capability_id: "market_series",
    symbols: [series.symbol], fields: [series.endpoint], start_date: series.start_date,
    end_date: series.end_date, idempotency_key: "series-test",
  } });
  assert.equal(seriesDemand.isError, false);
  const offExchange = { ...series, endpoint: "fund_screen", symbol: "医疗健康" };
  const invalidCutoff = await acp.value.callTool({ name: "byq_market_series",
    arguments: { ...offExchange, end_date: "20250104" } });
  assert.equal(invalidCutoff.isError, true);
  assert.match(JSON.stringify(invalidCutoff.content), /historical_date_required/);
  assert.doesNotMatch(JSON.stringify(invalidCutoff.content), /private-provider-token/);
  assert.equal(requests.at(-1)?.body?.outcome, "settled");
  assert.equal(requests.at(-1)?.body?.series_data_version, undefined);
  const screenDemand = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
    purpose: "research", scope_kind: "capability", capability_id: "market_series",
    symbols: [offExchange.symbol], fields: [offExchange.endpoint], start_date: offExchange.start_date,
    end_date: offExchange.end_date, idempotency_key: "screen-test",
  } });
  assert.equal(screenDemand.isError, false);
  const screenRead = await acp.value.callTool({ name: "byq_market_series",
    arguments: { ...offExchange, data_version: "e".repeat(64) } });
  assert.equal(screenRead.isError, false);
  assert.match(JSON.stringify(screenRead.content), /示例行业基金/);
  assert.equal(requests.at(-1)?.body?.series_data_version, "e".repeat(64));
  const allListed = { ...offExchange, symbol: "场内全部" };
  const allDemand = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
    purpose: "research", scope_kind: "capability", capability_id: "market_series",
    symbols: [allListed.symbol], fields: [allListed.endpoint], start_date: allListed.start_date,
    end_date: allListed.end_date, idempotency_key: "screen-entire-market-test",
  } });
  assert.equal(allDemand.isError, false);
  const allRead = await acp.value.callTool({ name: "byq_market_series",
    arguments: { ...allListed, data_version: "d".repeat(64) } });
  assert.equal(allRead.isError, false);
  assert.equal(requests.at(-1)?.body?.series_data_version, "d".repeat(64));
  const listedScreen = { ...offExchange, symbol: "场内消费混合型" };
  const listedAuthorizationArgs = { run_id: runId, action: "byq_market_series",
    resource_type: "market_data", resource_id: listedScreen.symbol };
  authorizationDenialMode = "ok";
  const listedAuthorization = await acp.value.callTool({ name: "byq_agent_authorize",
    arguments: listedAuthorizationArgs });
  assert.equal(listedAuthorization.isError, false);
  assert.deepEqual([...requests].reverse().find(request => request.path === "/internal/acp/agent-authorize")
    ?.body?.arguments, listedAuthorizationArgs);
  const listedRead = await acp.value.callTool({ name: "byq_market_series",
    arguments: { ...listedScreen, data_version: "f".repeat(64) } });
  assert.equal(listedRead.isError, false);
  assert.match(JSON.stringify(listedRead.content), /160119\.SZ/);
  assert.equal([...requests].reverse().find(request => request.path === "/v1/data/research/series")?.body?.symbol,
    listedScreen.symbol);
  assert.equal(requests.at(-1)?.body?.series_data_version, "f".repeat(64));
  const emptyRead = await acp.value.callTool({ name: "byq_market_series",
    arguments: { ...listedScreen, data_version: "a".repeat(64) } });
  assert.equal(emptyRead.isError, false);
  assert.equal(requests.at(-1)?.body?.series_data_version, "a".repeat(64));
  const listedDemandArgs = { purpose: "research", scope_kind: "capability", capability_id: "market_series",
    symbols: [listedScreen.symbol], fields: [listedScreen.endpoint], start_date: listedScreen.start_date,
    end_date: listedScreen.end_date, idempotency_key: "listed-screen-test" };
  const listedDemand = await acp.value.callTool({ name: "byq_data_demand_create", arguments: listedDemandArgs });
  assert.equal(listedDemand.isError, false);
  assert.deepEqual([...requests].reverse().find(request => request.path === "/v1/agent/data-demands")?.body, listedDemandArgs);
  const macroCutoff = "2025-12-25";
  const macroRead = await acp.value.callTool({ name: "byq_market_macro_releases", arguments: {
    as_of_date: macroCutoff, data_version: "c".repeat(64),
  } });
  assert.equal(macroRead.isError, false);
  assert.equal(requests.at(-1)?.body?.macro_data_version, "c".repeat(64));
  const macroDemand = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
    purpose: "research", scope_kind: "capability", capability_id: "cn_macro_release_research",
    symbols: ["CN_MACRO"], as_of_date: macroCutoff, idempotency_key: "macro-test",
  } });
  assert.equal(macroDemand.isError, false);

  const beforeComparison = requests.length;
  const comparison = await acp.value.callTool({ name: "byq_market_industry_comparison", arguments: {
    start_date: "2026-12-03", end_date: "2026-12-03", fields: ["close", "pb"],
  } });
  assert.equal(comparison.isError, false);
  assert.deepEqual(managedTrace(beforeComparison).map(request => request.path), [
    "/internal/acp/tool-ingress-observe", "/v1/data/research/industry-comparison", "/internal/acp/tool-ingress-settle",
  ]);
  assert.equal(requests.at(-1)?.body?.outcome, "settled");

  const swWindow = { start_date: "2021-12-03", end_date: "2026-12-02" };
  for (const selection of [{ fields: ["close"] }, { mode: "breadth", industry_code: "801010.SI" }]) {
    const pinnedIndustry = await acp.value.callTool({ name: "byq_market_industry_comparison", arguments: {
      ...swWindow, ...selection, data_version: "c".repeat(64),
    } });
    assert.equal(pinnedIndustry.isError, false);
    assert.equal(requests.at(-1)?.body?.industry_data_version, "c".repeat(64));
  }
  const swRequest = {
    purpose: "research", scope_kind: "capability", capability_id: "sw2021_breadth",
    symbols: ["SW2021"], ...swWindow, industry_code: "801010.SI", idempotency_key: "industry-breadth-test",
  };
  const beforeWrongIndustryDemand = requests.length;
  const wrongIndustryDemand = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
    ...swRequest, fields: ["close"],
  } });
  assert.equal(wrongIndustryDemand.isError, true);
  assert.equal(requests.length, beforeWrongIndustryDemand);
  const { industry_code, ...noSelection } = swRequest;
  const unselected = await acp.value.callTool({ name: "byq_data_demand_create", arguments: noSelection });
  assert.equal(unselected.isError, true);
  assert.equal(requests.length, beforeWrongIndustryDemand);
  for (const selection of ["aggregate", null]) {
    const aggregate = await acp.value.callTool({ name: "byq_data_demand_create",
      arguments: { ...swRequest, industry_code: selection } });
    assert.equal(aggregate.isError, false);
    assert.equal(requests.at(-1)?.body?.outcome, "settled");
  }
  const industryDemand = await acp.value.callTool({ name: "byq_data_demand_create", arguments: swRequest });
  assert.equal(industryDemand.isError, false);
  assert.equal(requests.at(-1)?.body?.outcome, "settled");

  const beforeFundRead = requests.length;
  const fundRead = await acp.value.callTool({ name: "byq_market_fund_research", arguments: {
    scope_kind: "fund_nav_research", symbol: "015915.OF", start_date: "2026-11-02", end_date: "2026-12-03",
    as_of_date: "2026-12-03", nav_basis: "unit_nav",
  } });
  assert.equal(fundRead.isError, false);
  assert.deepEqual(managedTrace(beforeFundRead).map(request => request.path), [
    "/internal/acp/tool-ingress-observe", "/v1/data/research/fund", "/internal/acp/tool-ingress-settle",
  ]);
  assert.equal(requests.at(-1)?.body?.outcome, "settled");

  const pinnedFundRead = await acp.value.callTool({ name: "byq_market_fund_research", arguments: {
    scope_kind: "fund_nav_research", symbol: "015915.OF", start_date: "2026-11-02", end_date: "2026-12-03",
    as_of_date: "2026-12-03", nav_basis: "unit_nav", data_version: "d".repeat(64),
  } });
  assert.equal(pinnedFundRead.isError, false);
  assert.equal(requests.at(-1)?.body?.fund_data_version, "d".repeat(64));

  const navWindow = {
    purpose: "research", scope_kind: "capability", capability_id: "fund_nav_research",
    symbols: ["015915.OF"], start_date: "2026-10-16", end_date: "2026-12-14",
  };
  for (const [key, outcome] of [["oversized-nav", "settled"], ["unproven-nav", "unknown"]]) {
    const reply = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
      ...navWindow, idempotency_key: key,
    } });
    assert.equal(requests.at(-1)?.body?.outcome, outcome);
    assert.equal(reply.isError, key === "unproven-nav");
  }

  const etfWindow = { start_date: "2026-11-27", end_date: "2026-12-03" };
  const etfPreparation = {
    purpose: "research", scope_kind: "capability", capability_id: "etf_price_share_research",
    symbols: ["512480.SH"], ...etfWindow, idempotency_key: "etf-research-test",
  };
  const beforeEtf = requests.length;
  const wrongEtf = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
    ...etfPreparation, symbols: ["510880.SH"],
  } });
  assert.equal(wrongEtf.isError, true);
  assert.equal(requests.length, beforeEtf);
  const etfCreated = await acp.value.callTool({ name: "byq_data_demand_create", arguments: etfPreparation });
  assert.equal(etfCreated.isError, false);
  assert.equal(requests.at(-1)?.body?.outcome, "settled");
  const etfRead = await acp.value.callTool({ name: "byq_market_fund_research", arguments: {
    scope_kind: "etf_price_share_research", symbol: "512480.SH", ...etfWindow, data_version: "d".repeat(64),
  } });
  assert.equal(etfRead.isError, false);
  assert.equal(requests.at(-1)?.body?.fund_data_version, "d".repeat(64));

  const fundEventScopes = [
    { scope_kind: "fund_holdings_research", symbol: "512480.SH", start_date: "2024-12-31", end_date: "2024-12-31", as_of_date: "2025-01-22" },
    { scope_kind: "fund_dividend_research", symbol: "510880.SH", start_date: "2026-01-16", end_date: "2026-01-16", as_of_date: "2026-01-16" },
    { scope_kind: "etf_split_research", symbol: "512480.SH", start_date: "2026-06-29", end_date: "2026-07-08" },
  ];
  for (const scope of fundEventScopes) {
    const before = requests.length;
    const result = await acp.value.callTool({ name: "byq_market_fund_research", arguments: scope });
    assert.equal(result.isError, false);
    assert.deepEqual(managedTrace(before).map(request => request.path), [
      "/internal/acp/tool-ingress-observe", "/v1/data/research/fund", "/internal/acp/tool-ingress-settle",
    ]);
    assert.deepEqual(requests[before + 5]?.body, scope);
    assert.equal(requests.at(-1)?.body?.fund_data_version, undefined);
    const verified = await acp.value.callTool({ name: "byq_market_fund_research", arguments: {
      ...scope, data_version: "d".repeat(64),
    } });
    assert.equal(verified.isError, false);
    assert.equal(requests.at(-1)?.body?.fund_data_version, "d".repeat(64));
    const { scope_kind: capability_id, symbol, ...dates } = scope;
    const queued = await acp.value.callTool({ name: "byq_data_demand_create", arguments: {
      ...dates, capability_id, scope_kind: "capability", purpose: "research",
      symbols: [symbol],
      idempotency_key: capability_id + "-event-test",
    } });
    assert.equal(queued.isError, false);
  }
  const beforeInvalid = requests.length;
  const { symbol: omitted, ...missingSymbol } = fundEventScopes[0];
  for (const args of [missingSymbol, {...fundEventScopes[0], symbol:"510880.SH"},
                      {...fundEventScopes[0], start_date:"2024-12-30"}]) {
    const rejected = await acp.value.callTool({name: "byq_market_fund_research", arguments: args});
    assert.equal(rejected.isError, true);
    assert.equal(requests.length, beforeInvalid);
  }
  const invalidFundEvent = await acp.value.callTool({ name: "byq_market_fund_research", arguments: {
    ...fundEventScopes[0], nav_basis: "unit_nav",
  } });
  assert.equal(invalidFundEvent.isError, true);
  assert.equal(requests.length, beforeInvalid);

  const beforeIndexValuationRead = requests.length;
  const indexValuationRead = await acp.value.callTool({ name: "byq_market_index_daily", arguments: {
    symbols: ["000905.SH"], start_date: "2021-11-29", end_date: "2026-11-24",
    fields: ["pe_ttm", "pb", "pe"], data_version: "f".repeat(64), offset: 100, limit: 50,
  } });
  assert.equal(indexValuationRead.isError, false);
  assert.deepEqual(managedTrace(beforeIndexValuationRead).map(request => request.path), [
    "/internal/acp/tool-ingress-observe", "/v1/data/research/index-daily", "/internal/acp/tool-ingress-settle",
  ]);
  assert.deepEqual(requests[beforeIndexValuationRead + 5]?.body?.fields, ["pe_ttm", "pb", "pe"]);
  assert.equal(requests[beforeIndexValuationRead + 5]?.body?.offset, 100);
  assert.equal(requests.at(-1)?.body?.outcome, "settled");
  assert.equal(requests.at(-1)?.body?.index_data_version, "f".repeat(64));

  const backtestArgs = {
    task_id: "task-wire",
    strategy_version_artifact_id: "artifact_" + "c".repeat(32),
    stock_pool_snapshot_id: "snapshot_" + "d".repeat(32),
    start_date: "2024-01-01",
    end_date: "2024-01-31",
    idempotency_key: "acp-backtest-origin-wire",
  };
  const beforeBacktestCall = requests.length;
  const beforeBacktestIngress = requests.filter(request => request.path === "/internal/acp/tool-ingress-observe").length;
  const beforeBacktestDomainObservation = requests.filter(request => request.path === "/internal/acp/domain-call-observe").length;
  const backtestResult = await acp.value.callTool({ name: "byq_backtest_task_create", arguments: backtestArgs });
  assert.equal(backtestResult.isError, false);
  const backtestRequests = requests.slice(beforeBacktestCall);
  const backtestIngresses = backtestRequests.filter(request => request.path === "/internal/acp/tool-ingress-observe");
  const backtestClaim = backtestRequests.find(request => request.path === "/v1/research/backtest-tasks");
  assert.equal(requests.filter(request => request.path === "/internal/acp/tool-ingress-observe").length,
    beforeBacktestIngress + 1, "backtest create uses one generic ingress observation");
  assert.equal(requests.filter(request => request.path === "/internal/acp/domain-call-observe").length,
    beforeBacktestDomainObservation, "backtest create does not use strategy domain-call observation");
  assert.equal(backtestIngresses.length, 1);
  assert.ok(backtestIngresses[0].body && backtestClaim?.body);
  assert.equal(backtestClaim!.headers.get("authorization"), `Bearer ${backendProof}`);
  assert.equal(backtestClaim!.headers.get("x-byq-acp-native-agent-session-id"), claims.native_agent_session_id);
  assert.equal(backtestClaim!.headers.get("x-byq-acp-native-root-session-id"), claims.native_root_session_id);
  assert.equal(backtestClaim!.headers.get("x-byq-acp-native-parent-session-id"), "");
  assert.equal(backtestClaim!.headers.get("x-byq-acp-origin"), "root");
  assert.equal(backtestClaim!.headers.get("x-byq-acp-depth"), "0");
  assert.equal(backtestClaim!.headers.get("x-byq-root-run-id"), claims.root_run_id);
  assert.equal(backtestClaim!.headers.get("x-byq-runtime-boot-id"), claims.runtime_boot_id);
  assert.equal(backtestClaim!.headers.get("x-byq-acp-observation-id"),
    String(backtestIngresses[0].body!.mcp_request_id));
  assert.equal(backtestClaim!.headers.get("x-byq-owner-principal"), claims.owner_principal);
  assert.equal(backtestClaim!.headers.get("x-byq-workspace-id"), claims.workspace_id);
  assert.equal(backtestClaim!.headers.get("x-byq-actor-principal"), claims.actor_principal);
  assert.equal(backtestClaim!.headers.get("x-byq-session-id"), claims.session_id);
  assert.equal(backtestClaim!.headers.get("x-byq-trace-id"), claims.trace_id);
  assert.equal(backtestClaim!.headers.get("x-byq-dsh-run-id"), claims.dsh_run_id);
  const backtestObservedArgs = backtestIngresses[0].body!.arguments as Record<string, unknown>;
  assert.equal(backtestObservedArgs.order_quantity, 100, "Zod's default order quantity is part of the observed arguments");
  assert.deepEqual(backtestClaim.body, backtestObservedArgs);
  assert.deepEqual(Object.keys(backtestObservedArgs).sort(), [
    "end_date", "idempotency_key", "order_quantity", "start_date", "stock_pool_snapshot_id",
    "strategy_version_artifact_id", "task_id",
  ].sort(), "private admission IDs and credentials are not tool arguments");
  assert.equal(JSON.stringify(backtestObservedArgs).includes(backendProof), false);
  const backtestObservationId = backtestIngresses[0].body!.mcp_request_id;
  const beforeAutomaticBacktest = requests.length;
  const automaticBacktest = await acp.value.callTool({ name: "byq_backtest_task_create",
    arguments: { ...backtestArgs, idempotency_key: "acp-backtest-auto-wire", execute_after_approval: true } });
  assert.equal(automaticBacktest.isError, false);
  const automaticRequests = requests.slice(beforeAutomaticBacktest);
  const automaticIngress = automaticRequests.find(request => request.path === "/internal/acp/tool-ingress-observe");
  const automaticClaim = automaticRequests.find(request => request.path === "/v1/research/backtest-tasks");
  assert.ok(automaticIngress?.body && automaticClaim?.body);
  assert.equal((automaticIngress.body.arguments as Record<string, unknown>).execute_after_approval, true);
  assert.deepEqual(automaticClaim.body, automaticIngress.body.arguments,
    "explicit automatic execution intent must be covered by the exact signed ingress");
  assert.equal(automaticClaim.headers.get("x-byq-acp-observation-id"), automaticIngress.body.mcp_request_id);
  assert.equal(automaticClaim.headers.get("authorization"), `Bearer ${backendProof}`);
  const analysisReads = [
    ["summary", 1], ["trades", 2], ["blocked_trades", 3], ["logs", 4],
    ["summary", 5], ["trades", 6], ["blocked_trades", 7], ["logs", 8],
  ] as const;
  const beforeAnalysisReads = requests.length;
  for (const [section, limit] of analysisReads) {
    const analysisResult = await acp.value.callTool({ name: "byq_backtest_analysis_get", arguments: {
      job_id: analysisJobId, section, limit, offset: 0,
    } });
    assert.equal(analysisResult.isError, false);
    const analysisText = analysisResult.content.find(item => item.type === "text");
    assert.ok(analysisText && analysisText.type === "text");
    const analysisPayload = JSON.parse(analysisText.text) as Record<string, unknown>;
    assert.equal(analysisPayload.service, "beyondquant-mcp");
    assert.equal(analysisPayload.status, "ok");
    assert.equal(analysisPayload.job_id, analysisJobId);
    const analysis = analysisPayload.analysis as Record<string, unknown>;
    assert.equal(analysis.schema_version, "backtest-analysis.v1");
    assert.equal(analysis.section, section);
    if (section === "summary") {
      assert.deepEqual(analysis.summary, { total_return: 0.12 });
    } else {
      assert.deepEqual(analysis.page, {
        items: [{ sample: section }], total: 9, limit, offset: 0, has_more: true,
      });
    }
  }
  const analysisTrace = requests.slice(beforeAnalysisReads);
  const analysisIngresses = analysisTrace.filter(request => request.path === "/internal/acp/tool-ingress-observe"
    && request.body?.tool_name === "byq_backtest_analysis_get");
  const analysisRequests = analysisTrace.filter(request =>
    request.path.startsWith(`/v1/research/backtests/${analysisJobId}/analysis?`));
  const analysisSettlements = analysisTrace.filter(request => request.path === "/internal/acp/tool-ingress-settle"
    && request.body?.tool_name === "byq_backtest_analysis_get");
  const expectedAnalysisArguments = analysisReads.map(([section, limit]) => ({
    job_id: analysisJobId, section, limit, offset: 0,
  }));
  assert.equal(analysisIngresses.length, analysisReads.length,
    "each ACP analysis read has its own generic durable tool ingress");
  assert.equal(analysisRequests.length, analysisReads.length);
  assert.equal(analysisSettlements.length, analysisReads.length,
    "each ACP analysis read settles its exact generic ingress");
  assert.ok(analysisRequests.length > 6, "all eight actual MCP handler calls must reach the fake Backend");
  assert.deepEqual(analysisIngresses.map(request => request.body?.arguments), expectedAnalysisArguments,
    "the generic ingress records the exact normalized read arguments");
  assert.deepEqual(analysisRequests.map(request => {
    const url = new URL(request.path, "http://backend");
    return [url.searchParams.get("section"), Number(url.searchParams.get("limit")), Number(url.searchParams.get("offset"))];
  }), analysisReads.map(([section, limit]) => [section, limit, 0]));
  assert.equal(analysisTrace.filter(request => request.path === "/internal/acp/domain-call-observe").length, 0,
    "read-only analysis does not use the specialized domain-mutation observation protocol");
  for (const [index, ingressRequest] of analysisIngresses.entries()) {
    const mcpRequestId = String(ingressRequest.body?.mcp_request_id);
    assert.match(mcpRequestId, /^[0-9a-f]{32}$/);
    assert.equal(ingressRequest.body?.root_run_id, claims.root_run_id);
    assert.equal(ingressRequest.body?.runtime_boot_id, claims.runtime_boot_id);
    const observed = observedIngress.get(mcpRequestId);
    assert.ok(observed, "the generic observation receipt is retained in the MCP audit path");
    assert.equal(observed.receipt.tool_name, "byq_backtest_analysis_get");
    assert.equal(observed.receipt.root_run_id, claims.root_run_id);
    assert.equal(observed.receipt.runtime_boot_id, claims.runtime_boot_id);
    assert.deepEqual(observed.arguments, expectedAnalysisArguments[index]);
    const exactSettlements = analysisSettlements.filter(request => request.body?.mcp_request_id === mcpRequestId);
    assert.equal(exactSettlements.length, 1, "the matching ingress is settled exactly once");
    const settlementRequest = exactSettlements[0];
    assert.equal(settlementRequest.body?.outcome, "settled");
    assert.equal(settlementRequest.body?.root_run_id, claims.root_run_id);
    assert.equal(settlementRequest.body?.runtime_boot_id, claims.runtime_boot_id);
    assert.equal(settlementRequest.body?.sequence, observed.receipt.sequence);
    assert.equal(settlementRequest.body?.event_sha256, observed.receipt.event_sha256);
    assert.ok(analysisTrace.indexOf(ingressRequest) < analysisTrace.indexOf(analysisRequests[index])
      && analysisTrace.indexOf(analysisRequests[index]) < analysisTrace.indexOf(settlementRequest),
    "each generic ingress precedes its read and exact settlement follows it");
  }
  assert.ok(analysisRequests.every(request => request.headers.get("x-byq-acp-observation-id") === null),
    "the specialized observation header is not injected into read-only Backend requests");
  assert.equal(analysisRequests[3].headers.get("x-byq-root-run-id"), claims.root_run_id);
  assert.equal(analysisRequests[3].headers.get("x-byq-owner-principal"), claims.owner_principal);
  assert.equal(analysisRequests[3].headers.get("x-byq-workspace-id"), claims.workspace_id);
  assert.equal(analysisRequests[3].headers.get("x-byq-actor-principal"), claims.actor_principal);
  assert.equal(analysisRequests[3].headers.get("x-byq-trace-id"), claims.trace_id);
  assert.equal(analysisRequests[3].headers.get("x-byq-session-id"), claims.session_id);
  assert.equal(analysisRequests[3].headers.get("x-byq-dsh-run-id"), claims.dsh_run_id);
  assert.equal(analysisRequests[3].headers.get("x-byq-runtime-boot-id"), claims.runtime_boot_id);
  const beforeAnalysisError = requests.length;
  backtestAnalysisMode = "not_found";
  const missingAnalysis = await acp.value.callTool({ name: "byq_backtest_analysis_get", arguments: {
    job_id: analysisJobId, section: "logs", limit: 20, offset: 0,
  } });
  assert.equal(missingAnalysis.isError, true, "Backend read failures retain their MCP error classification");
  const missingAnalysisText = missingAnalysis.content.find(item => item.type === "text");
  assert.ok(missingAnalysisText && missingAnalysisText.type === "text");
  assert.deepEqual(JSON.parse(missingAnalysisText.text), {
    service: "beyondquant-mcp", status: "error",
    backend: { status: "backtest_not_found", http_status: 404 },
  });
  const missingAnalysisTrace = requests.slice(beforeAnalysisError);
  const missingAnalysisIngresses = missingAnalysisTrace.filter(request =>
    request.path === "/internal/acp/tool-ingress-observe"
      && request.body?.tool_name === "byq_backtest_analysis_get");
  const missingAnalysisRequests = missingAnalysisTrace.filter(request =>
    request.path.startsWith(`/v1/research/backtests/${analysisJobId}/analysis?`));
  assert.equal(missingAnalysisRequests.length, 1);
  assert.equal(missingAnalysisIngresses.length, 1);
  assert.equal(missingAnalysisTrace.filter(request => request.path === "/internal/acp/domain-call-observe").length, 0,
    "the read-only 404 does not enter the specialized domain-mutation protocol");
  const missingAnalysisIngress = missingAnalysisIngresses[0];
  const missingAnalysisId = String(missingAnalysisIngress.body?.mcp_request_id);
  assert.match(missingAnalysisId, /^[0-9a-f]{32}$/);
  assert.equal(missingAnalysisIngress.body?.root_run_id, claims.root_run_id);
  assert.equal(missingAnalysisIngress.body?.runtime_boot_id, claims.runtime_boot_id);
  const missingAnalysisObserved = observedIngress.get(missingAnalysisId);
  assert.ok(missingAnalysisObserved);
  assert.equal(missingAnalysisObserved.receipt.tool_name, "byq_backtest_analysis_get");
  assert.equal(missingAnalysisObserved.receipt.root_run_id, claims.root_run_id);
  assert.equal(missingAnalysisObserved.receipt.runtime_boot_id, claims.runtime_boot_id);
  assert.deepEqual(missingAnalysisObserved.arguments, {
    job_id: analysisJobId, section: "logs", limit: 20, offset: 0,
  });
  const missingAnalysisSettlements = missingAnalysisTrace.filter(request =>
    request.path === "/internal/acp/tool-ingress-settle"
      && request.body?.tool_name === "byq_backtest_analysis_get"
      && request.body?.mcp_request_id === missingAnalysisId);
  assert.equal(missingAnalysisSettlements.length, 1);
  assert.equal(missingAnalysisSettlements[0].body?.outcome, "settled",
    "the explicitly allowlisted read's definite 404 settles its generic ingress");
  assert.equal(missingAnalysisSettlements[0].body?.root_run_id, claims.root_run_id);
  assert.equal(missingAnalysisSettlements[0].body?.runtime_boot_id, claims.runtime_boot_id);
  assert.equal(missingAnalysisSettlements[0].body?.sequence, missingAnalysisObserved.receipt.sequence);
  assert.equal(missingAnalysisSettlements[0].body?.event_sha256, missingAnalysisObserved.receipt.event_sha256);
  assert.ok(missingAnalysisTrace.indexOf(missingAnalysisIngress)
    < missingAnalysisTrace.indexOf(missingAnalysisRequests[0])
    && missingAnalysisTrace.indexOf(missingAnalysisRequests[0])
      < missingAnalysisTrace.indexOf(missingAnalysisSettlements[0]));
  backtestAnalysisMode = "success";
  const invalidAnalysisArguments = [
    { job_id: analysisJobId, section: "overview", limit: 20, offset: 0 },
    { job_id: analysisJobId, section: "daily_returns", limit: 20, offset: 0 },
    { job_id: analysisJobId, section: "trades", limit: 21, offset: 0 },
    { job_id: analysisJobId, section: "logs", limit: 20, offset: 1 },
  ];
  const beforeInvalidAnalysis = requests.length;
  for (const arguments_ of invalidAnalysisArguments) {
    const rejectedAnalysis = await acp.value.callTool({
      name: "byq_backtest_analysis_get",
      arguments: arguments_,
    }).catch(() => ({ isError: true }));
    assert.equal(rejectedAnalysis.isError, true, "invalid analysis page arguments remain rejected");
  }
  assert.equal(requests.length, beforeInvalidAnalysis,
    "invalid analysis sections, raw-series requests, limits, and offsets never reach Backend");
  const backtestResultText = JSON.stringify(backtestResult);
  assert.equal(backtestResultText.includes(backendProof), false, "Backend proof credentials never reach the model result");
  assert.equal(backtestResultText.includes(String(backtestObservationId)), false,
    "the private observation ID never reaches the model result");
  assert.equal(JSON.stringify(backtestArgs).includes(String(backtestObservationId)), false,
    "the private observation ID is not supplied as a model argument");

  const actionArgs = { task_id: "task-wire", agent_run_id: "model-supplied-run",
    idempotency_key: "acp-strategy-validation", trace_id: "untrusted-trace",
    strategy: { strategy_id: "synthetic", name: "Synthetic", category: "custom", script: "pass" } };
  const beforeInvalidArgs = requests.filter(request => request.path === "/internal/acp/domain-call-observe").length;
  const beforeInvalidGenericArgs = requests.filter(request => request.path === "/internal/acp/tool-ingress-observe").length;
  const invalidArgs = await acp.value.callTool({ name: "byq_strategy_validate", arguments: { task_id: "invalid" } }).catch(() => ({ isError: true }));
  assert.equal(invalidArgs.isError, true);
  assert.equal(requests.filter(request => request.path === "/internal/acp/domain-call-observe").length, beforeInvalidArgs,
    "schema-invalid arguments never reach actual handler ingress observation");
  assert.equal(requests.filter(request => request.path === "/internal/acp/tool-ingress-observe").length, beforeInvalidGenericArgs,
    "schema-invalid arguments never reach generic Backend ingress observation");
  const action = await acp.value.callTool({ name: "byq_strategy_validate", arguments: actionArgs });
  assert.equal(action.isError, false);
  const actionIngress = requests.find(request => request.path === "/internal/acp/tool-ingress-observe"
    && request.body?.tool_name === "byq_strategy_validate");
  const observation = requests.find(request => request.path === "/internal/acp/domain-call-observe");
  const claim = requests.find(request => request.path === "/v1/research/strategies/validate");
  assert.ok(actionIngress?.body && observation?.body);
  assert.ok(claim?.body);
  assert.equal(observation.body?.action, "byq_strategy_validate");
  assert.deepEqual(observation.body?.arguments, actionArgs,
    "the observation is made from the SDK-validated call arguments before the domain handler");
  assert.equal(claim.headers.get("x-byq-acp-observation-id"), observation.body?.mcp_request_id,
    "the exact durable observation receipt ID must accompany the Backend claim request");
  assert.equal(claim.headers.get("x-byq-owner-principal"), claims.owner_principal);
  assert.equal(claim.headers.get("x-byq-workspace-id"), claims.workspace_id);
  assert.equal(claim.headers.get("x-byq-root-run-id"), claims.root_run_id);
  assert.equal(claim.headers.get("x-byq-runtime-boot-id"), claims.runtime_boot_id);
  assert.equal(claim.headers.get("x-byq-acp-observation-id") === "f".repeat(32), false,
    "caller-supplied observation identity must be replaced by the receipt");
  const backendCallIndex = requests.indexOf(claim);
  const observationIndex = requests.indexOf(observation);
  const settlementIndex = requests.findIndex(request => request.path === "/internal/acp/tool-ingress-settle"
    && request.body?.mcp_request_id === actionIngress?.body?.mcp_request_id);
  assert.ok(requests.indexOf(actionIngress) < observationIndex && observationIndex < backendCallIndex,
    "generic ingress and specialized observation must precede the domain claim");
  assert.ok(backendCallIndex < settlementIndex,
    "the callback result is returned only after the exact generic ingress is durably settled");
  assert.equal(settlements.find(entry => entry.mcp_request_id === actionIngress?.body?.mcp_request_id)?.outcome,
    "settled");
  assert.equal(claim.body?.trace_id, claims.trace_id, "signed trace identity overrides model input");
  assert.equal(claim.body?.agent_run_id, actionArgs.agent_run_id,
    "MCP preserves the model field for Backend validation without treating it as identity");

  domainMode = "reject422";
  const beforeValidationReject = requests.filter(request => request.path === "/v1/research/strategies/validate").length;
  const rejectedValidation = await acp.value.callTool({ name: "byq_strategy_validate", arguments: {
    ...actionArgs, idempotency_key: "definite-validation-rejection",
  } });
  assert.equal(rejectedValidation.isError, true);
  const validationErrorContent = rejectedValidation.content[0];
  assert.ok(validationErrorContent);
  if (validationErrorContent.type !== "text") {
    assert.fail("expected a text validation error response");
  }
  assert.doesNotMatch(validationErrorContent.text, /repair_limit|correct_once|at most one repair/i);
  const validationClaim = requests.slice().reverse().find(request => request.path === "/v1/research/strategies/validate");
  assert.ok(validationClaim);
  assert.equal(requests.filter(request => request.path === "/v1/research/strategies/validate").length,
    beforeValidationReject + 1);
  const validationIngress = requests.slice().reverse().find(request => request.path === "/internal/acp/tool-ingress-observe"
    && request.body?.tool_name === "byq_strategy_validate");
  assert.ok(validationIngress);
  const validationSettlement = settlements.find(entry => entry.mcp_request_id === validationIngress.body?.mcp_request_id);
  assert.equal(validationSettlement?.outcome, "settled",
    "the exact persisted correctable-failure 422 is a known terminal validation outcome");
  domainMode = "success";

  domainMode = "conflict409";
  const beforeConflictClaim = requests.filter(request => request.path === "/v1/research/strategies/validate").length;
  const conflictResult = await acp.value.callTool({ name: "byq_strategy_validate", arguments: {
    ...actionArgs, idempotency_key: "mutable-conflict-remains-unknown",
  } });
  assert.equal(conflictResult.isError, true);
  const conflictClaimCount = requests.filter(request => request.path === "/v1/research/strategies/validate").length;
  assert.equal(conflictClaimCount, beforeConflictClaim + 1);
  const conflictIngress = requests.slice().reverse().find(request => request.path === "/internal/acp/tool-ingress-observe"
    && request.body?.tool_name === "byq_strategy_validate"
    && (request.body?.arguments as Record<string, unknown>)?.idempotency_key === "mutable-conflict-remains-unknown");
  assert.ok(conflictIngress);
  assert.equal(settlements.find(entry => entry.mcp_request_id === conflictIngress.body?.mcp_request_id)?.outcome,
    "unknown", "a mutating 409 without the exact bounded validation receipt stays unknown");
  domainMode = "success";

  domainMode = "timeout";
  const beforeTimeoutClaim = requests.filter(request => request.path === "/v1/research/strategies/validate").length;
  const timeoutResult = await acp.value.callTool({ name: "byq_strategy_validate", arguments: {
    ...actionArgs, idempotency_key: "transport-timeout-unknown",
  } });
  assert.equal(timeoutResult.isError, false,
    "the existing write helper preserves its explicit outcome_unknown result contract");
  const timeoutContent = timeoutResult.content.find(item => item.type === "text");
  assert.ok(timeoutContent && timeoutContent.type === "text");
  assert.equal((JSON.parse(timeoutContent.text) as { status?: unknown }).status, "outcome_unknown");
  const timeoutClaimCount = requests.filter(request => request.path === "/v1/research/strategies/validate").length;
  assert.equal(timeoutClaimCount, beforeTimeoutClaim + 1,
    "a timed out business request is never replayed by the MCP wrapper");
  const timeoutIngress = requests.slice().reverse().find(request => request.path === "/internal/acp/tool-ingress-observe"
    && request.body?.tool_name === "byq_strategy_validate");
  assert.ok(timeoutIngress);
  const timeoutSettlement = settlements.find(entry => entry.mcp_request_id === timeoutIngress.body?.mcp_request_id);
  assert.equal(timeoutSettlement?.outcome, "unknown",
    "transport timeout after a domain write stays unknown and cannot be treated as no effect");
  domainMode = "success";

  settlementMode = "invalid";
  const beforeBadSettlementClaim = requests.filter(request => request.path === "/v1/research/strategies/validate").length;
  const badSettlement = await acp.value.callTool({ name: "byq_strategy_validate", arguments: {
    ...actionArgs, idempotency_key: "malformed-settlement-receipt",
  } });
  assert.equal(badSettlement.isError, true, "malformed settlement receipt fails closed to the caller");
  assert.equal(requests.filter(request => request.path === "/v1/research/strategies/validate").length,
    beforeBadSettlementClaim + 1, "settlement mismatch never causes handler replay");
  assert.match(JSON.stringify(badSettlement), /acp_ingress_settlement_unknown/);
  settlementMode = "valid";

  const bindCount = requests.filter(request => request.path === "/internal/acp/agent-bind").length;
  const receiptOnly = await acp.value.callTool({ name: "byq_agent_run_start", arguments: {
    role_id: "quant_orchestrator", idempotency_key: "acp-root-registration", receipt_only: true,
  } });
  assert.equal(receiptOnly.isError, false);
  assert.equal(requests.filter(request => request.path === "/internal/acp/agent-bind").length, bindCount,
    "receipt-only outcome reconciliation never repeats or finalizes a bind");

  observationMode = "invalid";
  const beforeInvalidObservationClaim = requests.filter(request => request.path === "/v1/research/strategies/validate").length;
  const rejectedObservation = await acp.value.callTool({ name: "byq_strategy_validate", arguments: {
    ...actionArgs, idempotency_key: "invalid-observation-receipt",
  } });
  assert.equal(rejectedObservation.isError, true);
  assert.equal(requests.filter(request => request.path === "/v1/research/strategies/validate").length,
    beforeInvalidObservationClaim, "malformed or mismatched receipt blocks the domain handler");

  ingressMode = "invalid";
  const beforeGenericFailure = requests.filter(request => request.path === "/v1/data/research/daily").length;
  const rejectedGenericReceipt = await acp.value.callTool({ name: "byq_market_daily", arguments: {} });
  assert.equal(rejectedGenericReceipt.isError, true);
  assert.equal(requests.filter(request => request.path === "/v1/data/research/daily").length, beforeGenericFailure,
    "malformed generic receipt blocks an ordinary Backend-facing tool before its handler");
  const badIngress = requests.slice().reverse().find(request => request.path === "/internal/acp/tool-ingress-observe"
    && request.body?.tool_name === "byq_market_daily");
  const abort = requests.slice().reverse().find(request => request.path === "/internal/acp/tool-ingress-abort"
    && request.body?.tool_name === "byq_market_daily");
  assert.ok(badIngress && abort);
  assert.equal(abort.body?.mcp_request_id, badIngress.body?.mcp_request_id,
    "lost or invalid observe receipt is aborted using the exact original request ID before handler entry");
  assert.deepEqual(abort.body?.arguments, badIngress.body?.arguments);
  ingressMode = "valid";

  const marketReadCases = [
    { name: "byq_market_daily", args: { ts_code: "600036.SH" }, path: "/v1/data/research/daily" },
    { name: "byq_market_session_context", args: {}, path: "/v1/data/research/session-context" },
    { name: "byq_market_data_capabilities", args: {}, path: "/v1/data-center/capabilities" },
    { name: "byq_market_valuation", args: {
      symbols: ["600036.SH"], trade_date: "20261106", fields: ["pe_ttm"],
    }, path: "/v1/data/research/valuation" },
    { name: "byq_market_fundamentals", args: {
      symbols: ["600036.SH"], as_of_date: "20261106", fields: ["eps"],
    }, path: "/v1/data/research/fundamentals" },
  ] as const;
  for (const marketRead of marketReadCases) {
    const before = requests.length;
    if (marketRead.name === "byq_market_session_context" || marketRead.name === "byq_market_data_capabilities") {
      authorizationDenialMode = "ok";
      const authorized = await acp.value.callTool({ name: "byq_agent_authorize", arguments: {
        run_id: runId, action: marketRead.name, resource_type: "market_data", resource_id: "catalog",
      } });
      assert.equal(authorized.isError, false, `${marketRead.name} must have a successful prior authorization`);
    }
    const readResult = await acp.value.callTool({ name: marketRead.name, arguments: marketRead.args });
    assert.equal(readResult.isError, true, `${marketRead.name} preserves its public read error`);
    const text = readResult.content.find(item => item.type === "text");
    assert.ok(text && text.type === "text");
    const readPayload = JSON.parse(text.text) as { backend?: { http_status?: unknown } };
    assert.equal(readPayload.backend?.http_status, 422);
    assert.equal(requests.slice(before).filter(request => request.path === marketRead.path).length, 1,
      `${marketRead.name} dispatches exactly once`);
    const ingress = requests.slice(before).find(request => request.path === "/internal/acp/tool-ingress-observe"
      && request.body?.tool_name === marketRead.name);
    assert.ok(ingress?.body, `${marketRead.name} records its exact ingress before dispatch`);
    const marketRequest = requests.slice(before).find(request => request.path === marketRead.path);
    assert.ok(marketRequest, `${marketRead.name} reaches its audited read endpoint`);
    assert.equal(settlements.find(entry => entry.mcp_request_id === ingress.body?.mcp_request_id)?.outcome,
      "settled", `${marketRead.name} read errors settle as known no-write outcomes`);
    if (marketRead.name === "byq_market_session_context" || marketRead.name === "byq_market_data_capabilities") {
      const audit = requests.slice(before).find(request => request.path === "/internal/acp/market-read-audit");
      assert.equal(audit?.body?.mcp_request_id, ingress.body?.mcp_request_id);
      assert.equal(audit?.body?.outcome, "failed",
        "an authorized read's actual handler failure is durably audited by MCP");
      assert.equal(audit?.headers.get("x-byq-acp-observation-id"), ingress.body?.mcp_request_id);
    }
  }

  const authorizeMetadataRead = async (toolName: "byq_market_session_context" | "byq_market_data_capabilities") => {
    authorizationDenialMode = "ok";
    const authorization = await acp.value.callTool({ name: "byq_agent_authorize", arguments: {
      run_id: runId, action: toolName, resource_type: "market_data", resource_id: "catalog",
    } });
    assert.equal(authorization.isError, false,
      `${toolName} failure case is preceded by exact allowed authorization`);
  };

  await authorizeMetadataRead("byq_market_data_capabilities");
  const beforeLocalCatalog = requests.length;
  const catalogArgs = { catalog: { dataset: "funds", market: "E", q: " 医药 ", name_contains: " 先锋 " } };
  const localCatalog = await acp.value.callTool({
    name: "byq_market_data_capabilities", arguments: catalogArgs,
  });
  assert.equal(localCatalog.isError, false);
  const localRequests = requests.slice(beforeLocalCatalog + 4);
  const catalogIngress = localRequests.find(request => request.path === "/internal/acp/tool-ingress-observe");
  const catalogRead = localRequests.filter(request => request.path === "/v1/data-center/capabilities/catalog");
  assert.equal(catalogRead.length, 1);
  assert.deepEqual(catalogRead[0].body, catalogArgs, "no defaulting or trimming changes the admitted arguments");
  const catalogAudit = localRequests.filter(request => request.path === "/internal/acp/market-read-audit");
  assert.equal(catalogAudit.length, 1);
  assert.equal(catalogAudit[0].body?.mcp_request_id, catalogIngress?.body?.mcp_request_id);
  assert.equal(catalogAudit[0].body?.outcome, "success");

  metadataHttpStatus = 503;
  metadataAuditHttpStatus = 403;
  await authorizeMetadataRead("byq_market_data_capabilities");
  const beforeAudit403On503 = requests.length;
  await acp.value.callTool({ name: "byq_market_data_capabilities", arguments: {} });
  const ingress403On503 = requests.slice(beforeAudit403On503).find(request =>
    request.path === "/internal/acp/tool-ingress-observe"
      && request.body?.tool_name === "byq_market_data_capabilities");
  assert.ok(ingress403On503?.body);
  assert.equal(settlements.find(entry => entry.mcp_request_id === ingress403On503.body?.mcp_request_id)?.outcome,
    "unknown", "an audit 403 cannot turn an unrelated 503 handler failure into a known denial");

  metadataHttpStatus = 403;
  await authorizeMetadataRead("byq_market_data_capabilities");
  const beforeExplicitDeny = requests.length;
  await acp.value.callTool({ name: "byq_market_data_capabilities", arguments: {} });
  const explicitDenyIngress = requests.slice(beforeExplicitDeny).find(request =>
    request.path === "/internal/acp/tool-ingress-observe"
      && request.body?.tool_name === "byq_market_data_capabilities");
  assert.ok(explicitDenyIngress?.body);
  assert.equal(settlements.find(entry => entry.mcp_request_id === explicitDenyIngress.body?.mcp_request_id)?.outcome,
    "settled", "only a matching metadata GET 403 and audit 403 settle as a known denied read");
  metadataHttpStatus = 422;
  metadataAuditHttpStatus = 200;

  marketReadMode = "outcome_unknown";
  const beforeUnknownRead = requests.length;
  const unknownRead = await acp.value.callTool({ name: "byq_market_daily", arguments: { ts_code: "600036.SH" } });
  assert.equal(unknownRead.isError, false, "the read wrapper retains an explicit unknown payload");
  const unknownText = unknownRead.content.find(item => item.type === "text");
  assert.ok(unknownText && unknownText.type === "text");
  assert.equal((JSON.parse(unknownText.text) as { status?: unknown }).status, "outcome_unknown");
  const unknownIngress = requests.slice(beforeUnknownRead).find(request => request.path === "/internal/acp/tool-ingress-observe"
    && request.body?.tool_name === "byq_market_daily");
  assert.ok(unknownIngress?.body);
  assert.equal(requests.slice(beforeUnknownRead).filter(request => request.path === "/v1/data/research/daily").length, 1,
    "an explicit unknown read result does not trigger a replay");
  assert.equal(settlements.find(entry => entry.mcp_request_id === unknownIngress.body?.mcp_request_id)?.outcome,
    "unknown", "an explicit outcome_unknown stays unknown even for an audited read tool");
  marketReadMode = "error";

  bindingStatus = "pending";
  const pendingReconcile = await acp.value.callTool({ name: "byq_agent_run_start", arguments: {
    role_id: "quant_orchestrator", idempotency_key: "acp-root-registration", receipt_only: true,
  } });
  assert.equal(pendingReconcile.isError, true, "pending bind outcome remains fail-closed");
  assert.equal(requests.filter(request => request.path === "/internal/acp/agent-bind").length, bindCount,
    "pending receipt-only reconciliation does not auto-bind");

  const invalid = client("byq-acp-v1.not-a-valid-signed-identity");
  const beforeInvalidIdentity = requests.length;
  let invalidRejected = false;
  try { await invalid.connect(); } catch { invalidRejected = true; }
  assert.ok(invalidRejected, "invalid per-Agent identity must fail at ingress before tool dispatch");
  assert.equal(requests.length, beforeInvalidIdentity, "invalid Agent identity must not reach Backend");
  await invalid.value.close().catch(() => undefined);

  const legacy = client(legacyToken, {
    "x-byq-owner-principal": "alice", "x-byq-workspace-id": "workspace_alice",
    "x-byq-actor-principal": "byq-product-agent-session-root", "x-byq-trace-id": "trace-root",
    "x-byq-session-id": "session-root", "x-byq-dsh-run-id": "generation-root",
    "x-byq-runtime-boot-id": claims.runtime_boot_id, "x-byq-root-run-id": claims.root_run_id,
  });
  await legacy.connect();
  clients.push(legacy.value);
  const beforeLegacy = requests.length;
  const legacyResult = await legacy.value.callTool({ name: "byq_strategy_validate", arguments: {
    ...actionArgs, idempotency_key: "legacy-rollback-path",
  } });
  assert.equal(legacyResult.isError, false, "legacy carrier remains available for exact rollback compatibility");
  const legacyClaim = requests.slice(beforeLegacy).find(request => request.path === "/v1/research/strategies/validate");
  assert.ok(legacyClaim);
  assert.equal(legacyClaim.headers.get("x-byq-acp-observation-id"), null,
    "legacy carrier remains distinct and does not borrow ACP global fallback identity");
  const legacyBacktestResult = await legacy.value.callTool({ name: "byq_backtest_task_create", arguments: backtestArgs });
  assert.equal(legacyBacktestResult.isError, false);
  const legacyBacktestClaim = requests.slice().reverse().find(request => request.path === "/v1/research/backtest-tasks");
  assert.ok(legacyBacktestClaim);
  assert.equal(legacyBacktestClaim.headers.get("authorization"), null,
    "legacy backtest create keeps its existing unauthenticated compatibility request");
  assert.equal(legacyBacktestClaim.headers.get("x-byq-acp-native-agent-session-id"), null);
  assert.equal(legacyBacktestClaim.headers.get("x-byq-acp-native-root-session-id"), null);
  assert.equal(legacyBacktestClaim.headers.get("x-byq-acp-native-parent-session-id"), null);
  assert.equal(legacyBacktestClaim.headers.get("x-byq-acp-origin"), null);
  assert.equal(legacyBacktestClaim.headers.get("x-byq-acp-depth"), null);
  assert.equal(legacyBacktestClaim.headers.get("x-byq-acp-observation-id"), null);
  const beforeLegacyAutomatic = requests.filter(request => request.path === "/v1/research/backtest-tasks").length;
  const legacyAutomatic = await legacy.value.callTool({ name: "byq_backtest_task_create",
    arguments: { ...backtestArgs, execute_after_approval: true } });
  assert.equal(legacyAutomatic.isError, true);
  assert.equal(requests.filter(request => request.path === "/v1/research/backtest-tasks").length,
    beforeLegacyAutomatic, "legacy credentials cannot request automatic execution");

  console.log("ACP MCP ingress: discovery-only, signed Agent context, generic and specialized durable observation, two-phase settlement and exact bind reconciliation PASS");
} finally {
  for (const client of clients) await client.close().catch(() => undefined);
  mcp.kill("SIGTERM");
  await new Promise<void>(resolve => {
    if (mcp.exitCode !== null) resolve();
    else mcp.once("exit", () => resolve());
  });
  await new Promise<void>(resolve => backend.close(() => resolve()));
}
