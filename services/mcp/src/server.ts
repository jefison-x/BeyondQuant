import { authorizeResearch, managedResearch, metadataRead } from "./managed-research.js";
import { dataDemandIdempotencyKey, demandInput, indexSnapshotSymbol, indexHistoryScope, industryComparisonFields, fundSymbol, indexValuationFields } from "./research-preparation.js";
import { withToolGuidance } from "./tool-guidance.js";
import { finance, flow, fundResearch, matchesSeriesRead, marketSeriesRead, type MarketSeriesRequest } from "./market-series.js";
import { qualifiedFundWindow, qualifiedScopes } from "./qualified-scopes.js";
import { randomBytes } from "node:crypto";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { resolve as resolvePath } from "node:path";
import { pathToFileURL } from "node:url";

import { toNodeHandler } from "@modelcontextprotocol/node";
import { createMcpHandler, McpServer } from "@modelcontextprotocol/server";
import { z } from "zod";
import { localCatalogArguments, type LocalCatalogRequest } from "./local-catalog.js";
import { continuationAdmission } from './continuation-admission.js';
import { domainValidationSchemas } from "./domain-validation-schema.js";
import { admittedLegacyEvidenceRoot, evidenceBoundedFetcher, safeDomainAdmission } from "./domain-admission.js";
import { boundedBody, observeDomainSchemaFailures } from "./domain-schema-observation.js";
import { fetchResearchContext } from "./research-context.js";
import {
  areAcpCredentialsSeparated,
  classifyMcpBearer,
  classifyAcpJudgmentBearer,
  isAcpJudgmentSigningKeyDistinct,
  isValidAcpSigningKey,
  type AcpAgentClaims,
  type McpBearerIdentity,
} from "./acp-auth.js";
import {
  acpAgentRunRegistrationFetcher,
  addAcpObservationHeader,
  acpAuditValidationRefusalMatches,
  abortAcpToolIngressBeforeDispatch,
  bindAcpAgentRun,
  fetchAcpAgentAuthorize,
  getAcpAgentBindingStatus,
  observeAcpDomainCall,
  observeAcpToolIngress,
  recordAcpMarketReadAudit,
  settleAcpToolIngress,
  type AcpAuthorizationDenialReceipt,
  type AcpAuditValidationRefusalReceipt,
  type AcpToolIngressOutcome,
} from "./acp-bridge.js";

import { fetchByqHealth } from "./backend-health.js";
import {
  fetchByqBacktestAnalysis,
  fetchByqBacktestLookup,
  type BacktestLookup,
  fetchByqBacktestTaskCancel,
  fetchByqBacktestTaskCreate,
  fetchByqBacktestTaskExecute,
  fetchByqBacktestTaskLookup,
  type BacktestTaskLookup,
  fetchByqBacktestTaskPrepare,
  fetchByqSignalSnapshotGet,
  type BacktestRequest,
} from "./backtest.js";
import { fetchByqFactorCompute, fetchByqFactorJobGet, fetchByqFactorJobCancel, type FactorComputeRequest, type FactorJobLookup } from "./factor-research.js";
import {
  fetchByqOptimizationCancel,
  fetchByqOptimizationGet,
  fetchByqOptimizationSubmit,
  type OptimizationLookup,
  type OptimizationRequest,
} from "./optimization-research.js";
import {
  fetchByqAgentApprovalDecide,
  fetchByqAgentApprovalGet,
  fetchByqAgentApprovalRequest,
  fetchByqAgentAudit,
  fetchByqAgentAuditGet,
  fetchByqAgentAuthorize,
  acpAgentAuthorizationDenied,
  acpAgentAuthorizationSuccess,
  fetchByqAgentRoles,
  fetchByqAgentRunStart,
  isValidRuntimeBootId,
  takeAcpAuditValidationRefusal,
  type AgentResult,
  type AgentContext,
} from "./agent.js";
import {
  fetchByqExperimentCompare,
  fetchByqLearningIterationList,
  fetchByqLearningIterationRecord,
  fetchByqLearningRunGet, fetchByqLearningReceipt,
  fetchByqLearningRunReview,
  fetchByqLearningRunStart,
  fetchByqLearningSignalCreate,
  fetchByqLearningSignalGet,
  fetchByqLessonGet,
  fetchByqLessonPropose,
  fetchByqLessonReview,
  type LearningContext,
} from "./learning.js";
import {
  fetchByqStrategyApprove,
  fetchByqStrategyDraftDelete,
  fetchByqStrategyDraftSave,
  fetchByqStrategyExport,
  fetchByqStrategyValidate,
  fetchByqStrategyVersionCreate,
  type StrategyRequest,
} from "./strategy.js";
import {
  fetchByqMarketDaily,
  fetchByqMarketIndexDaily,
  fetchByqMarketFundamentals,
  fetchByqMarketSessionContext,
  fetchByqMarketDataCapabilities,
  fetchByqMarketLocalCatalog,
  fetchByqMarketIndustryComparison,
  fetchByqMarketSeries,
  fetchByqMarketMacroReleases,
  type MarketMacroRequest,
  fetchByqMarketFundResearch,
  MARKET_FUND_RESEARCH_KINDS,
  fetchByqMarketValuation,
  type MarketDailyRequest,
  type MarketIndexDailyRequest,
  type MarketIndustryComparisonRequest,
  type MarketFundResearchRequest,
  type MarketFundamentalsRequest,
  type MarketValuationRequest,
} from "./market-data.js";
import {
  fetchByqPoolCreate,
  fetchByqPoolGet,
  fetchByqPoolHistory,
  fetchByqPoolLifecycle,
  fetchByqPoolList,
  fetchByqPoolCreationReconcile,
  fetchByqIndexPoolCatalog, fetchByqIndexPoolCreate, fetchByqIndexPoolStatus, fetchByqIndexPoolReconcile,
  fetchByqPoolSnapshotReplace,
  type PoolContext,
} from "./stock-pool.js";
import {
  fetchByqPaperAccount, fetchByqPaperReceipt,
  fetchByqPaperAccounts,
  fetchByqPaperOrder,
  fetchByqPaperSnapshots,
} from "./paper-trading.js";
import {
  fetchByqArtifactCreate,
  fetchByqExperimentCreate,
  fetchByqResearchLookup,
  type ResearchLookup,
  fetchByqResearchTaskCreate,
  fetchByqResearchTransition,
  fetchByqWebEvidenceCreate,
  type ArtifactCreateRequest,
  type ExperimentCreateRequest,
  type ResearchEntityType,
  type ResearchTaskCreateRequest,
  type ResearchTransitionRequest,
  type WebEvidenceCreateRequest,
} from "./research.js";
import { proposeWorkflowCard, workflowCardProposalSchema } from "./workflow-card.js";
import { productHelpInputSchema, queryProductHelp } from "./product-help.js";
import {
  fetchByqMlCapabilities,
  fetchByqMlPredictionCreate,
  fetchByqMlPredictionGet,
  fetchByqMlStudies,
  fetchByqMlStudy,
  fetchByqMlStrategyApprove,
  fetchByqMlStrategyCreate,
  fetchByqMlTrainingCancel,
  fetchByqMlTrainingCreate,
  fetchByqMlTrainingGet,
  fetchByqMlWorkspace,
  type MlRequest,
} from "./ml-research.js";
import {
  fetchByqDataDemandCancel,
  fetchByqDataDemandCreate,
  fetchByqDataDemandGet,
  fetchByqDataDemandNotifications,
  type DataDemandRequest,
  type DataDemandLookup,
  unknownDemand,
} from "./data-demand.js";
import { fetchByqResearchStageInput } from "./research-judgment.js";
import {
  fetchByqFeedbackCreate, fetchByqFeedbackGet, fetchByqFeedbackReceipt, fetchByqFeedbackList, fetchByqFeedbackOptions,
  fetchByqFeedbackPreview, fetchByqFeedbackSubmit, fetchByqFeedbackUpdate,
} from "./feedback.js";

const SERVICE = "beyondquant-mcp";
const VERSION = "0.1.0";
const MCP_PATH = "/mcp/v1";
const BACKEND_URL = process.env.BYQ_BACKEND_URL ?? "http://backend:8000";
const ACP_DISCOVERY_TOKEN = process.env.BYQ_MCP_ACP_DISCOVERY_TOKEN;
const ACP_SIGNING_KEY = process.env.BYQ_MCP_ACP_SIGNING_KEY;
const ACP_JUDGMENT_SIGNING_KEY = process.env.BYQ_MCP_ACP_JUDGMENT_SIGNING_KEY;
const BACKEND_PROOF_TOKEN = process.env.BYQ_MCP_BACKEND_PROOF_TOKEN;
const JUDGMENT_BACKEND_PROOF_TOKEN = process.env.BYQ_MCP_ACP_JUDGMENT_PROOF_TOKEN;

// ADR-0085 P4: the bounded research-judgment composition must not be able to
// discover any write/approval/execute/routing/identity/job tool. When
// BYQ_MCP_READ_ONLY_SUBSET=1 the server registers ONLY these five bounded read
// tools and refuses to start unless it was given its own dedicated port and
// token, so it can never silently share the Product MCP endpoint or credential.
// The default (unset) surface is byte-for-byte unchanged.
const READ_ONLY_JUDGMENT_TOOLS = [
  "byq_agent_context",
  "byq_research_get",
  "byq_research_stage_input_get",
  "byq_backtest_task_get",
  "byq_backtest_analysis_get",
] as const;
const READ_ONLY_JUDGMENT_TOOL_SET: ReadonlySet<string> = new Set(READ_ONLY_JUDGMENT_TOOLS);
// Explicitly reviewed callbacks that only issue reads. Error responses from
// this set cannot leave an unresolved domain write behind. Do not infer this
// property from a tool name suffix; add a tool only after auditing its handler.
const ACP_READ_ONLY_TOOL_NAMES: ReadonlySet<string> = new Set([
  ...READ_ONLY_JUDGMENT_TOOLS,
  "byq_health",
  "byq_agent_roles",
  "byq_market_daily",
  "byq_market_index_daily",
  "byq_market_session_context",
  "byq_market_data_capabilities",
  "byq_market_fund_research",
  "byq_market_industry_comparison",
  "byq_market_series",
  "byq_market_macro_releases",
  "byq_market_valuation",
  "byq_market_fundamentals",
  "byq_factor_job_get",
  "byq_optimization_get",
  "byq_ml_training_get",
]);
const READ_ONLY_SUBSET = process.env.BYQ_MCP_READ_ONLY_SUBSET === "1";
const ACP_JUDGMENT_SUBSET = process.env.BYQ_MCP_ACP_JUDGMENT_SUBSET === "1";
const ACP_JUDGMENT_ADMISSION_ENABLED = process.env.BYQ_MCP_ACP_JUDGMENT_ADMISSION_ENABLED === "1";
const PORT = ACP_JUDGMENT_SUBSET
  ? Number(process.env.BYQ_MCP_ACP_JUDGMENT_PORT ?? "")
  : READ_ONLY_SUBSET
    ? Number(process.env.BYQ_MCP_READ_ONLY_PORT ?? "")
    : Number(process.env.PORT ?? "8300");
const MCP_TOKEN = READ_ONLY_SUBSET
  ? (ACP_JUDGMENT_SUBSET ? undefined : process.env.BYQ_MCP_READ_ONLY_TOKEN)
  : (ACP_JUDGMENT_SUBSET ? undefined : process.env.BYQ_MCP_TOKEN);
const ACP_DOMAIN_CALL_ACTIONS = new Set([
  "byq_strategy_validate", "byq_ml_strategy_create", "byq_factor_compute", "byq_strategy_version_create",
]);
const ACP_LOCAL_ONLY_TOOLS = new Set(["byq_product_help_query", "byq_workflow_card_propose"]);

const webEvidenceContentSchema = z.object({
  schema_version: z.literal("web-research-evidence.v1"),
  research_as_of: z.string(),
  market_context: z.object({
    as_of_date: z.string(),
    trading_session: z.string().nullable(),
    persisted_data_cutoff: z.string().nullable(),
    calendar_verified: z.boolean(),
  }).strict(),
  search: z.object({
    queries: z.array(z.object({
      text: z.string(),
      language: z.enum(["zh", "en", "mixed"]),
      purpose: z.string(),
    }).strict()).min(1).max(4),
    stopped_reason: z.enum([
      "EVIDENCE_SUFFICIENT", "NO_RESULTS", "BUDGET_EXHAUSTED",
      "CONFLICT_UNRESOLVED", "PROVIDER_ERROR",
    ]),
  }).strict(),
  sources: z.array(z.object({
    url: z.string(),
    title: z.string(),
    publisher: z.string(),
    source_tier: z.enum(["PRIMARY", "SECONDARY", "AUXILIARY", "UNKNOWN"]),
    published_at: z.string().nullable(),
    retrieved_at: z.string(),
    temporal_status: z.enum(["WITHIN_AS_OF", "AFTER_AS_OF", "PUBLISHED_AT_UNKNOWN"]),
    query_indexes: z.array(z.number().int().nonnegative()).min(1).max(4),
    summary: z.string(),
  }).strict()).max(32),
  claims: z.array(z.object({
    statement: z.string(),
    claim_type: z.enum(["FACT", "CAUSAL", "CANDIDATE"]),
    state: z.enum(["SUPPORTED", "CONFLICTED", "UNESTABLISHED"]).describe(
      "SUPPORTED requires a cited PRIMARY or SECONDARY source WITHIN_AS_OF; "
      + "SUPPORTED CAUSAL additionally requires PRIMARY. Sources with "
      + "PUBLISHED_AT_UNKNOWN or AFTER_AS_OF cannot establish support. "
      + "When no eligible source supports a claim, use UNESTABLISHED, keep "
      + "the actual citations and explain the evidence gap in limitations. "
      + "CONFLICTED requires at least two cited sources.",
    ),
    source_indexes: z.array(z.number().int().nonnegative()).max(32),
  }).strict()).max(32),
  limitations: z.array(z.string()).max(16),
  usage_policy: z.object({
    research_only: z.literal(true),
    deterministic_input: z.literal(false),
    authoritative_market_data: z.literal(false),
  }).strict(),
}).strict();

function healthPayload(): Record<string, string> {
  return { service: SERVICE, status: "ok", version: VERSION };
}

function writeJson(response: ServerResponse, statusCode: number, payload: unknown): void {
  const body = JSON.stringify(payload);
  response.writeHead(statusCode, {
    "content-type": "application/json; charset=utf-8",
    "content-length": Buffer.byteLength(body),
  });
  response.end(body);
}

function authorized(request: IncomingMessage): boolean {
  return bearerIdentity({ request: { headers: request.headers } }) !== undefined;
}

async function byqHealth() {
  return fetchByqHealth(BACKEND_URL);
}

function headerValue(headers: unknown, name: string): string | undefined {
  if (headers && typeof (headers as { get?: unknown }).get === "function") {
    const value = (headers as { get: (key: string) => string | null }).get(name);
    return value || undefined;
  }
  if (headers && typeof headers === "object") {
    const value = (headers as Record<string, unknown>)[name] ?? (headers as Record<string, unknown>)[name.toLowerCase()];
    return typeof value === "string" && value ? value : undefined;
  }
  return undefined;
}

const privateRoot = Symbol("BYQ trusted root header");
const privateAuth = Symbol("BYQ verified MCP carrier");
const privateObservationId = Symbol("BYQ durable ACP observation receipt");

type FactoryContext = { request?: { headers?: unknown }; requestInfo?: { headers?: unknown } } | undefined;

function requestHeaders(extra: unknown): unknown {
  const request = extra as FactoryContext;
  return request?.request?.headers ?? request?.requestInfo?.headers;
}

function bearerIdentity(extra: unknown): McpBearerIdentity | undefined {
  const authorization = headerValue(requestHeaders(extra), "authorization");
  if (ACP_JUDGMENT_SUBSET) {
    // Tool callbacks receive the server-verified identity through a private
    // symbol; their context does not carry the original HTTP request header.
    if (extra && typeof extra === "object" && Object.hasOwn(extra, privateAuth)) {
      const trusted = (extra as { [privateAuth]?: McpBearerIdentity })[privateAuth];
      return trusted?.kind === "acp-judgment-root" ? trusted : undefined;
    }
    return classifyAcpJudgmentBearer(authorization, ACP_JUDGMENT_SIGNING_KEY);
  }
  if (extra && typeof extra === "object" && Object.hasOwn(extra, privateAuth)) {
    return (extra as { [privateAuth]?: McpBearerIdentity })[privateAuth];
  }
  return classifyMcpBearer(authorization, {
    legacyToken: MCP_TOKEN,
    discoveryToken: ACP_DISCOVERY_TOKEN,
    signingKey: ACP_SIGNING_KEY,
  });
}

function rootHeader(extra: unknown): string | undefined {
  if (!extra || typeof extra !== "object") return undefined;
  const auth = (extra as { [privateAuth]?: McpBearerIdentity })[privateAuth];
  if (auth?.kind === "acp-agent") return auth.claims.root_run_id;
  if (auth?.kind === "acp-judgment-root") return auth.claims.root_run_id;
  return (extra as { [privateRoot]?: string })[privateRoot];
}

function agentContext(extra: unknown): AgentContext {
  const auth = bearerIdentity(extra);
  if (auth?.kind === "acp-agent") {
    return {
      workspace_id: auth.claims.workspace_id,
      owner_principal: auth.claims.owner_principal,
      actor_principal: auth.claims.actor_principal,
      trace_id: auth.claims.trace_id,
      session_id: auth.claims.session_id,
      dsh_run_id: auth.claims.dsh_run_id,
      runtime_boot_id: auth.claims.runtime_boot_id,
    };
  }
  if (auth?.kind === "acp-judgment-root") {
    return {
      workspace_id: auth.claims.workspace_id,
      owner_principal: auth.claims.owner_principal,
      actor_principal: auth.claims.actor_principal,
      trace_id: auth.claims.trace_id,
      session_id: auth.claims.session_id,
      dsh_run_id: auth.claims.dsh_run_id,
      runtime_boot_id: auth.claims.runtime_boot_id,
    };
  }
  if (auth?.kind === "discovery") return {};
  if (extra && typeof extra === "object" && "owner_principal" in extra) {
    const value = extra as AgentContext;
    return {
      workspace_id: value.workspace_id,
      owner_principal: value.owner_principal,
      actor_principal: value.actor_principal,
      trace_id: value.trace_id,
      session_id: value.session_id,
      dsh_run_id: value.dsh_run_id,
      runtime_boot_id: isValidRuntimeBootId(value.runtime_boot_id) ? value.runtime_boot_id : undefined,
    };
  }
  const headers = requestHeaders(extra);
  const runtimeBootId = headerValue(headers, "x-byq-runtime-boot-id");
  return {
    workspace_id: headerValue(headers, "x-byq-workspace-id"),
    owner_principal: headerValue(headers, "x-byq-owner-principal"),
    actor_principal: headerValue(headers, "x-byq-actor-principal"),
    trace_id: headerValue(headers, "x-byq-trace-id"),
    session_id: headerValue(headers, "x-byq-session-id"),
    dsh_run_id: headerValue(headers, "x-byq-dsh-run-id"),
    runtime_boot_id: isValidRuntimeBootId(runtimeBootId) ? runtimeBootId : undefined,
  };
}

function agentContextUnavailable(): AgentResult {
  return {
    content: [{ type: "text" as const, text: JSON.stringify({ service: SERVICE, status: "error", backend: { status: "agent_context_unavailable" } }) }],
    isError: true,
  };
}

type CompleteAgentContext = Required<Omit<AgentContext, "runtime_boot_id">> & Pick<AgentContext, "runtime_boot_id"> & {
  [privateAuth]?: McpBearerIdentity;
  [privateRoot]?: string;
  [privateObservationId]?: string;
};

function completeAgentContext(extra: unknown): CompleteAgentContext | undefined {
  const context = agentContext(extra);
  if (!context.workspace_id || !context.owner_principal || !context.actor_principal || !context.trace_id || !context.session_id || !context.dsh_run_id) {
    return undefined;
  }
  if (!READ_ONLY_SUBSET && context.actor_principal !== `byq-product-agent-${context.session_id}`) return undefined;
  // The dedicated read-only MCP subset has no mutating tools. Product MCP
  // requires the exact process boot identity on every Agent-context request.
  if (!READ_ONLY_SUBSET && !isValidRuntimeBootId(context.runtime_boot_id)) return undefined;
  return Object.assign(context, {
    [privateAuth]: bearerIdentity(extra),
    [privateRoot]: rootHeader(extra),
    [privateObservationId]: extra && typeof extra === "object"
      ? (extra as { [privateObservationId]?: string })[privateObservationId] : undefined,
  }) as CompleteAgentContext;
}

function completeLearningContext(extra: unknown): LearningContext | undefined {
  const context = completeAgentContext(extra);
  if (!context || !isValidRuntimeBootId(context.runtime_boot_id)) return undefined;
  return { ...context, runtime_boot_id: context.runtime_boot_id };
}

function trustedBackendFetcher(context: CompleteAgentContext): typeof fetch {
  return (input, init) => {
    const headers = new Headers(init?.headers);
    headers.set("x-byq-workspace-id", context.workspace_id);
    headers.set("x-byq-owner-principal", context.owner_principal);
    headers.set("x-byq-actor-principal", context.actor_principal);
    headers.set("x-byq-trace-id", context.trace_id);
    headers.set("x-byq-session-id", context.session_id);
    headers.set("x-byq-dsh-run-id", context.dsh_run_id);
    if (isValidRuntimeBootId(context.runtime_boot_id)) {
      headers.set("x-byq-runtime-boot-id", context.runtime_boot_id);
    } else {
      headers.delete("x-byq-runtime-boot-id");
    }
    const auth = context[privateAuth];
    const markedInit = init as (RequestInit & { [admittedLegacyEvidenceRoot]?: string }) | undefined;
    if (auth?.kind === "acp-agent" || auth?.kind === "acp-judgment-root") {
      headers.set("x-byq-root-run-id", auth.claims.root_run_id);
    } else if (markedInit?.[admittedLegacyEvidenceRoot]
      && /^[a-f0-9]{32}$/.test(markedInit[admittedLegacyEvidenceRoot])) {
      // Only evidenceBoundedFetcher can attach this process-local marker.
      // Preserve its admitted legacy root while ignoring ordinary caller
      // headers. ACP always replaces it with the signed claim above.
      headers.set("x-byq-root-run-id", markedInit[admittedLegacyEvidenceRoot]);
    } else {
      headers.delete("x-byq-root-run-id");
    }
    addAcpObservationHeader(headers, context[privateObservationId]);
    const safeInit = { ...init, headers } as RequestInit & { [admittedLegacyEvidenceRoot]?: string };
    delete safeInit[admittedLegacyEvidenceRoot];
    return fetch(input, safeInit);
  };
}

function backtestTaskCreateFetcher(context: CompleteAgentContext): typeof fetch | undefined {
  const auth = context[privateAuth];
  if (auth?.kind !== "acp-agent") return trustedBackendFetcher(context);

  const observationId = context[privateObservationId];
  if (!BACKEND_PROOF_TOKEN || !/^[0-9a-f]{32}$/.test(observationId ?? "")) return undefined;

  const trustedFetch = trustedBackendFetcher(context);
  return (input, init) => {
    const headers = new Headers(init?.headers);
    headers.set("authorization", `Bearer ${BACKEND_PROOF_TOKEN}`);
    headers.set("x-byq-acp-native-agent-session-id", auth.claims.native_agent_session_id);
    headers.set("x-byq-acp-native-root-session-id", auth.claims.native_root_session_id);
    headers.set("x-byq-acp-native-parent-session-id", auth.claims.native_parent_session_id ?? "");
    headers.set("x-byq-acp-origin", auth.claims.origin);
    headers.set("x-byq-acp-depth", String(auth.claims.depth));
    return trustedFetch(input, { ...init, headers });
  };
}

function preparationRoot(context?: CompleteAgentContext) {
  const identity = context?.[privateAuth];
  return identity?.kind === "acp-agent" && identity.claims.origin === "root"
    ? identity.claims.root_run_id : undefined;
}

function acpBackendProofFetcher(context: CompleteAgentContext): typeof fetch | undefined {
  const auth = context[privateAuth];
  const observationId = context[privateObservationId];
  if (auth?.kind !== "acp-agent" || !BACKEND_PROOF_TOKEN
    || !/^[0-9a-f]{32}$/.test(observationId ?? "")) return undefined;

  const trustedFetch = trustedBackendFetcher(context);
  return (input, init) => {
    const headers = new Headers(init?.headers);
    headers.set("authorization", `Bearer ${BACKEND_PROOF_TOKEN}`);
    headers.set("x-byq-acp-native-agent-session-id", auth.claims.native_agent_session_id);
    headers.set("x-byq-acp-native-root-session-id", auth.claims.native_root_session_id);
    headers.set("x-byq-acp-native-parent-session-id", auth.claims.native_parent_session_id ?? "");
    headers.set("x-byq-acp-origin", auth.claims.origin);
    headers.set("x-byq-acp-depth", String(auth.claims.depth));
    return trustedFetch(input, { ...init, headers });
  };
}

// Only verified native subagents use the task-assigned read surface. The
// Backend checks the ingress receipt and current assignment on every read.
function assignedRead(context: CompleteAgentContext) {
  const auth = context[privateAuth];
  if (auth?.kind !== "acp-agent" || auth.claims.origin !== "subagent") {
    return { url: BACKEND_URL, fetcher: trustedBackendFetcher(context) };
  }
  return { url: `${BACKEND_URL}/internal/acp/assigned`, fetcher: acpBackendProofFetcher(context) };
}

async function byqAgentContext(_args: Record<string, never>, extra: unknown) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  const auth = context[privateAuth];
  if (auth?.kind === "acp-agent" && auth.claims.origin === "subagent") {
    // Subagent bootstrap must not disclose the root conversation's inbox or
    // research candidates. Task reads require the separately assigned scope.
    return { content: [{ type: "text" as const, text: JSON.stringify({ service: SERVICE, status: "ok", context }) }],
      isError: false };
  }
  const [inbox, researchContext] = await Promise.all([
    fetchByqDataDemandNotifications(BACKEND_URL, trustedBackendFetcher(context)),
    fetchResearchContext(BACKEND_URL, trustedBackendFetcher(context)),
  ]);
  let notifications: unknown[] = [];
  if (!inbox.isError) {
    try {
      const parsed = JSON.parse(inbox.content[0]?.text ?? "{}") as { notifications?: unknown[] };
      notifications = Array.isArray(parsed.notifications) ? parsed.notifications : [];
    } catch { notifications = []; }
  }
  return {
    content: [{ type: "text" as const, text: JSON.stringify({ service: SERVICE, status: "ok", context, notifications,
      research_context: researchContext }) }],
    isError: false,
  };
}

async function byqDataDemandCreate(args: DataDemandRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  const needsProof = args.scope_kind === "conversation_index_history" || args.scope_kind === "conversation_index_valuation" ||
    args.scope_kind === "capability" ||
    (args.scope_kind === "conversation_research" && context[privateAuth]?.kind === "acp-agent");
  const fetcher = needsProof
    ? acpBackendProofFetcher(context)
    : trustedBackendFetcher(context);
  return fetcher ? fetchByqDataDemandCreate(BACKEND_URL, args, fetcher) : agentContextUnavailable();
}

async function byqDataDemandGet(args: DataDemandLookup, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqDataDemandGet(
    BACKEND_URL, args, trustedBackendFetcher(context),
  ) : agentContextUnavailable();
}

async function byqDataDemandCancel(args: { job_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqDataDemandCancel(
    BACKEND_URL, args.job_id, trustedBackendFetcher(context),
  ) : agentContextUnavailable();
}

function feedbackFetcher(extra: unknown): typeof fetch | undefined {
  const context = completeAgentContext(extra);
  return context ? trustedBackendFetcher(context) : undefined;
}

const feedbackContentShape = {
  schema_version: z.literal("product-feedback.v1"),
  category: z.enum(["bug", "feature", "performance", "usability", "other"]),
  component: z.enum(["xiaoba", "stock_pool", "strategy", "model_research", "backtest", "data_center", "system_settings", "auth", "runtime", "other"]),
  title: z.string().min(4).max(160), description: z.string().min(1).max(8000),
  reproduction_steps: z.array(z.string().min(1).max(500)).max(12),
  expected_behavior: z.string().max(2000), actual_behavior: z.string().max(2000),
  severity: z.enum(["low", "normal", "high"]),
  diagnostics: z.object({
    include_product_version: z.boolean().optional(), include_deployment_kind: z.boolean().optional(),
    include_browser_family: z.boolean().optional(), include_os_family: z.boolean().optional(),
    include_performance_summary: z.boolean().optional(),
  }).strict(),
};

async function byqAgentRoles() {
  return fetchByqAgentRoles(BACKEND_URL);
}

async function byqAgentRunStart(args: Record<string, unknown>, extra: unknown) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  const auth = context[privateAuth];
  if (auth?.kind !== "acp-agent") return fetchByqAgentRunStart(BACKEND_URL, args, context);
  if (!BACKEND_PROOF_TOKEN) return acpBridgeUnavailable("acp_backend_proof_unavailable");

  const claims = auth.claims;
  const register = acpAgentRunRegistrationFetcher(claims, BACKEND_PROOF_TOKEN, trustedBackendFetcher(context));
  const result = await fetchByqAgentRunStart(BACKEND_URL, args, context, register);
  if (result.isError) return result;

  let payload: Record<string, unknown>;
  try {
    payload = JSON.parse(result.content[0]?.text ?? "null") as Record<string, unknown>;
  } catch {
    return acpBridgeUnavailable("acp_registration_receipt_invalid");
  }
  const run = payload?.run;
  if (!run || typeof run !== "object" || Array.isArray(run)) {
    return acpBridgeUnavailable("acp_registration_receipt_invalid");
  }
  const registeredRun = run as Record<string, unknown>;
  if (registeredRun.status !== "active" || typeof registeredRun.run_id !== "string"
    || !/^agent_run_[0-9a-f]{32}$/.test(registeredRun.run_id)) {
    return acpBridgeUnavailable(registeredRun.status === "pending_binding"
      ? "acp_registration_pending" : "acp_registration_receipt_invalid");
  }
  const parentRunId = registeredRun.parent_run_id === undefined || registeredRun.parent_run_id === null
    ? null : registeredRun.parent_run_id;
  if ((claims.origin === "root" && parentRunId !== null)
    || (claims.origin === "subagent" && (typeof parentRunId !== "string"
      || !/^agent_run_[0-9a-f]{32}$/.test(parentRunId)))) {
    return acpBridgeUnavailable("acp_registration_lineage_invalid");
  }

  if (args.receipt_only === true) {
    const binding = await getAcpAgentBindingStatus(BACKEND_URL, BACKEND_PROOF_TOKEN, claims);
    if (!binding || binding.status !== "bound"
      || binding.receipt.agent_run_id !== registeredRun.run_id
      || binding.receipt.parent_run_id !== parentRunId) {
      return acpBridgeUnavailable(binding?.status === "pending"
        ? "acp_binding_outcome_unknown" : "acp_binding_reconciliation_unavailable");
    }
    return result;
  }

  const receipt = await bindAcpAgentRun(BACKEND_URL, BACKEND_PROOF_TOKEN, claims,
    registeredRun.run_id, parentRunId as string | null);
  if (!receipt) return acpBridgeUnavailable("acp_binding_outcome_unknown");
  return result;
}

function acpBridgeUnavailable(status: string): AgentResult {
  return {
    content: [{ type: "text", text: JSON.stringify({ service: SERVICE, status: "error",
      backend: { status } }) }],
    isError: true,
  };
}

function marketDataVersionReceived(value: unknown, requested: unknown, rowsKey = "rows", seriesRequest?: MarketSeriesRequest): string | undefined {
  const reply = value as Partial<AgentResult> | null;
  if (reply?.isError !== false || !Array.isArray(reply.content)) return undefined;
  try {
    const data = JSON.parse(reply.content[0]?.text ?? "null");
    const version = data?.data_version;
    if (data?.state === "ready" && Array.isArray(data[rowsKey]) && (data[rowsKey].length > 0 ||
        (seriesRequest && data.total_rows === 0 && matchesSeriesRead(seriesRequest, data)))
        && typeof version === "string" && /^[0-9a-f]{64}$/.test(version)
        && (requested === undefined || requested === version)) return version;
  } catch { /* Invalid or unavailable data adds no verification evidence. */ }
  return undefined;
}

function classifyAcpToolCompletion(toolName: string, value: unknown): AcpToolIngressOutcome {
  if (!value || typeof value !== "object" || Array.isArray(value)) return "unknown";
  const result = value as { isError?: unknown; content?: unknown };
  if (typeof result.isError !== "boolean" || !Array.isArray(result.content)) return "unknown";
  const text = result.content.find((item): item is { type: "text"; text: string } =>
    Boolean(item && typeof item === "object" && (item as { type?: unknown }).type === "text"
      && typeof (item as { text?: unknown }).text === "string"));
  if (!text) return "unknown";
  let payload: Record<string, unknown>;
  try {
    const parsed = JSON.parse(text.text) as unknown;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return "unknown";
    payload = parsed as Record<string, unknown>;
  } catch { return "unknown"; }

  if (payload.status === "outcome_unknown" || payload.status === "unknown") return "unknown";
  if (result.isError === false) {
    if (payload.status === "error") return "unknown";
    // Some successful read projections are the bounded resource itself and
    // have no wrapper status field (for example research stage input).
    if (ACP_READ_ONLY_TOOL_NAMES.has(toolName)) return "settled";
    return typeof payload.status === "string" && payload.status !== "error" ? "settled" : "unknown";
  }
  const backend = payload.backend;
  if (!backend || typeof backend !== "object" || Array.isArray(backend)) return "unknown";
  const response = backend as Record<string, unknown>;
  if (response.http_status === 425 && response.admission && typeof response.admission === "object"
    && !Array.isArray(response.admission)) {
    const admission = response.admission as Record<string, unknown>;
    if (Object.keys(admission).sort().join(",") === "reason,schema_version,state,stop"
      && admission.schema_version === "domain-call-admission.v1"
      && admission.state === "blocked" && admission.reason === "call_evidence_pending" && admission.stop === true) {
      return "settled";
    }
  }
  if (ACP_READ_ONLY_TOOL_NAMES.has(toolName)) return "settled";

  // These four endpoints share Backend's atomic domain-validation operation:
  // a precise correctable_failure is returned only after the artifact/job
  // transaction rolls back and the bounded terminal result is persisted.
  // Other 4xx responses, including mutable 409 conflicts, are not proof that
  // an arbitrary handler had no effect and therefore remain unknown.
  if (ACP_DOMAIN_CALL_ACTIONS.has(toolName) && response.http_status === 422
    && response.admission && typeof response.admission === "object" && !Array.isArray(response.admission)) {
    const admission = response.admission as Record<string, unknown>;
    const reasonIsBounded = (admission.reason === "domain_validation_failed" && admission.stop === false)
      || (admission.reason === "correction_failed" && admission.stop === true);
    if (Object.keys(admission).sort().join(",") === "reason,schema_version,state,stop"
      && admission.schema_version === "domain-call-admission.v1"
      && admission.state === "correctable_failure" && reasonIsBounded) return "settled";
  }
  return "unknown";
}

function toolPayload(value: unknown): Record<string, unknown> | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const content = (value as { content?: unknown }).content;
  if (!Array.isArray(content)) return undefined;
  const text = content.find((item): item is { type: "text"; text: string } =>
    Boolean(item && typeof item === "object" && (item as { type?: unknown }).type === "text"
      && typeof (item as { text?: unknown }).text === "string"));
  if (!text) return undefined;
  try {
    const payload = JSON.parse(text.text) as unknown;
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) return undefined;
    return payload as Record<string, unknown>;
  } catch { return undefined; }
}

function backendHttpStatusFromToolResult(value: unknown): number | undefined {
  try {
    const backend = toolPayload(value)?.backend;
    if (!backend || typeof backend !== "object" || Array.isArray(backend)) return undefined;
    const status = (backend as Record<string, unknown>).http_status;
    return typeof status === "number" && Number.isInteger(status) ? status : undefined;
  } catch {
    return undefined;
  }
}

async function byqAgentAuthorize(args: Record<string, unknown>, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqAgentAuthorize(BACKEND_URL, args, context) : agentContextUnavailable();
}

async function byqAgentAudit(args: Record<string, unknown>, extra: unknown) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  const isAcpAgent = context[privateAuth]?.kind === "acp-agent";
  if (!isAcpAgent) return fetchByqAgentAudit(BACKEND_URL, args, context);
  const fetcher = acpBackendProofFetcher(context);
  if (!fetcher) return acpBridgeUnavailable("acp_audit_backend_proof_unavailable");
  return fetchByqAgentAudit(BACKEND_URL, args, context, fetcher, true);
}

async function byqAgentAuditGet(args: { run_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqAgentAuditGet(BACKEND_URL, args.run_id, context) : agentContextUnavailable();
}

async function byqAgentApprovalRequest(args: Record<string, unknown>, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqAgentApprovalRequest(BACKEND_URL, args, context) : agentContextUnavailable();
}

async function byqAgentApprovalGet(args: { approval_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqAgentApprovalGet(BACKEND_URL, args.approval_id, context) : agentContextUnavailable();
}

async function byqAgentApprovalDecide(args: { approval_id: string; decision: string; rationale?: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  const { approval_id, ...request } = args;
  return fetchByqAgentApprovalDecide(BACKEND_URL, approval_id, request, context);
}

async function byqLearningRunStart(args: Record<string, unknown>, extra: unknown) {
  const context = completeLearningContext(extra);
  return context ? fetchByqLearningRunStart(BACKEND_URL, args, context) : agentContextUnavailable();
}

async function byqLearningRunGet(args: { run_id: string } | { task_id: string; idempotency_key: string }, extra: unknown) {
  const context = completeLearningContext(extra);
  if (!context) return agentContextUnavailable();
  return "idempotency_key" in args ? fetchByqLearningReceipt(BACKEND_URL, "run", args, context)
    : fetchByqLearningRunGet(BACKEND_URL, args.run_id, context);
}

async function byqLearningIterationRecord(args: { run_id: string } & Record<string, unknown>, extra: unknown) {
  const context = completeLearningContext(extra);
  if (!context) return agentContextUnavailable();
  const { run_id, ...request } = args;
  return fetchByqLearningIterationRecord(BACKEND_URL, run_id, request, context);
}

async function byqLearningIterationList(args: { run_id: string; idempotency_key?: string }, extra: unknown) {
  const context = completeLearningContext(extra);
  if (!context) return agentContextUnavailable();
  return args.idempotency_key ? fetchByqLearningReceipt(BACKEND_URL,"iteration",{run_id:args.run_id,idempotency_key:args.idempotency_key},context)
    : fetchByqLearningIterationList(BACKEND_URL, args.run_id, context);
}

async function byqLearningRunReview(args: { run_id: string; decision: string; rationale?: string }, extra: unknown) {
  const context = completeLearningContext(extra);
  if (!context) return agentContextUnavailable();
  const { run_id, ...request } = args;
  return fetchByqLearningRunReview(BACKEND_URL, run_id, request, context);
}

async function byqLearningSignalCreate(args: Record<string, unknown>, extra: unknown) {
  const context = completeLearningContext(extra);
  return context ? fetchByqLearningSignalCreate(BACKEND_URL, args, context) : agentContextUnavailable();
}

async function byqLearningSignalGet(args: { signal_id: string } | { task_id: string; idempotency_key: string }, extra: unknown) {
  const context = completeLearningContext(extra);
  if (!context) return agentContextUnavailable();
  return "idempotency_key" in args ? fetchByqLearningReceipt(BACKEND_URL, "signal", args, context)
    : fetchByqLearningSignalGet(BACKEND_URL, args.signal_id, context);
}

async function byqExperimentCompare(args: Record<string, unknown>, extra: unknown) {
  const context = completeLearningContext(extra);
  return context ? fetchByqExperimentCompare(BACKEND_URL, args, context) : agentContextUnavailable();
}

async function byqLessonPropose(args: Record<string, unknown>, extra: unknown) {
  const context = completeLearningContext(extra);
  return context ? fetchByqLessonPropose(BACKEND_URL, args, context) : agentContextUnavailable();
}

async function byqLessonGet(args: { lesson_id: string } | { task_id: string; idempotency_key: string }, extra: unknown) {
  const context = completeLearningContext(extra);
  if (!context) return agentContextUnavailable();
  return "idempotency_key" in args ? fetchByqLearningReceipt(BACKEND_URL, "lesson", args, context)
    : fetchByqLessonGet(BACKEND_URL, args.lesson_id, context);
}

async function byqLessonReview(args: { lesson_id: string; decision: string; rationale?: string }, extra: unknown) {
  const context = completeLearningContext(extra);
  if (!context) return agentContextUnavailable();
  const { lesson_id, ...request } = args;
  return fetchByqLessonReview(BACKEND_URL, lesson_id, request, context);
}

async function byqBacktestGet(args: BacktestLookup, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqBacktestLookup(BACKEND_URL, args, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqBacktestAnalysis(
  args: { job_id: string; section: string; limit: number; offset: number }, extra: unknown,
) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  return fetchByqBacktestAnalysis(
    BACKEND_URL, args.job_id, args, trustedBackendFetcher(context),
  );
}

async function byqBacktestTaskPrepare(args: BacktestRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqBacktestTaskPrepare(BACKEND_URL, args, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqBacktestTaskCreate(args: BacktestRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  if (args.execute_after_approval === true && context[privateAuth]?.kind !== "acp-agent") {
    return acpBridgeUnavailable("acp_backtest_task_admission_unavailable");
  }
  const fetcher = backtestTaskCreateFetcher(context);
  return fetcher
    ? fetchByqBacktestTaskCreate(BACKEND_URL, args, fetcher)
    : acpBridgeUnavailable("acp_backtest_task_admission_unavailable");
}

async function byqBacktestTaskGet(args: BacktestTaskLookup, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqBacktestTaskLookup(BACKEND_URL, args, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqBacktestTaskExecute(args: { backtest_task_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqBacktestTaskExecute(BACKEND_URL, args.backtest_task_id, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqBacktestTaskCancel(args: { backtest_task_id: string; agent_approval_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqBacktestTaskCancel(
    BACKEND_URL, args.backtest_task_id, args.agent_approval_id, trustedBackendFetcher(context),
  ) : agentContextUnavailable();
}

async function byqMlCapabilities(_args: Record<string, never>, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqMlCapabilities(BACKEND_URL, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqMlWorkspace(_args: Record<string, never>, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqMlWorkspace(BACKEND_URL, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqMlStudies(
  args: { query?: string; status?: "all" | "active" | "completed" | "failed"; limit?: number; offset?: number },
  extra: unknown,
) {
  const context = completeAgentContext(extra);
  return context ? fetchByqMlStudies(BACKEND_URL, args, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqMlStudyGet(args: { ml_strategy_artifact_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqMlStudy(
    BACKEND_URL, args.ml_strategy_artifact_id, trustedBackendFetcher(context),
  ) : agentContextUnavailable();
}

async function byqMlStrategyCreate(args: MlRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqMlStrategyCreate(
    BACKEND_URL, { ...args, trace_id: context.trace_id }, evidenceBoundedFetcher(trustedBackendFetcher(context), rootHeader(extra)),
  ) : agentContextUnavailable();
}

async function byqMlStrategyApprove(args: MlRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqMlStrategyApprove(
    BACKEND_URL, { ...args, decision: "approved", trace_id: context.trace_id },
    trustedBackendFetcher(context),
  ) : agentContextUnavailable();
}

async function byqMlTrainingCreate(args: MlRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqMlTrainingCreate(
    BACKEND_URL, { ...args, trace_id: context.trace_id }, trustedBackendFetcher(context),
  ) : agentContextUnavailable();
}

async function byqMlTrainingGet(args: { training_run_id?: string; idempotency_key?: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  if (Boolean(args.training_run_id) === Boolean(args.idempotency_key)) {
    return { content: [{ type: "text" as const, text: JSON.stringify({ status: "error", code: "exactly_one_training_identity_required" }) }], isError: true };
  }
  if (!context) return agentContextUnavailable();
  const { url, fetcher } = assignedRead(context);
  return fetcher ? fetchByqMlTrainingGet(
    url, args.training_run_id ?? { idempotency_key: args.idempotency_key! }, fetcher,
  ) : agentContextUnavailable();
}

async function byqMlTrainingCancel(args: { training_run_id: string; agent_approval_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqMlTrainingCancel(
    BACKEND_URL, args.training_run_id, args.agent_approval_id, trustedBackendFetcher(context),
  ) : agentContextUnavailable();
}

async function byqMlPredictionCreate(args: MlRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqMlPredictionCreate(
    BACKEND_URL, { ...args, trace_id: context.trace_id }, trustedBackendFetcher(context),
  ) : agentContextUnavailable();
}

async function byqMlPredictionGet(args: { prediction_run_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqMlPredictionGet(
    BACKEND_URL, args.prediction_run_id, trustedBackendFetcher(context),
  ) : agentContextUnavailable();
}

async function byqMarketDaily(args: MarketDailyRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  const { url, fetcher } = assignedRead(context);
  return fetcher ? fetchByqMarketDaily(url, args ?? {}, fetcher) : agentContextUnavailable();
}

async function byqMarketIndexDaily(args: MarketIndexDailyRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  const fetcher = context && acpBackendProofFetcher(context);
  return fetcher ? fetchByqMarketIndexDaily(BACKEND_URL, args, fetcher, preparationRoot(context)) : agentContextUnavailable();
}

async function byqMarketIndustryComparison(args: MarketIndustryComparisonRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  const fetcher = context && acpBackendProofFetcher(context);
  return fetcher ? fetchByqMarketIndustryComparison(BACKEND_URL, args, fetcher, preparationRoot(context)) : agentContextUnavailable();
}

async function byqMarketFundResearch(args: MarketFundResearchRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  const fetcher = context && acpBackendProofFetcher(context);
  return fetcher ? fetchByqMarketFundResearch(BACKEND_URL, args, fetcher, preparationRoot(context)) : agentContextUnavailable();
}

async function byqMarketSessionContext(_args: Record<string, never>, extra: unknown) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  const fetcher = context[privateAuth]?.kind === "acp-agent"
    ? acpBackendProofFetcher(context) : trustedBackendFetcher(context);
  return fetcher ? fetchByqMarketSessionContext(BACKEND_URL, fetcher) : agentContextUnavailable();
}

async function byqMarketDataCapabilities(args: { catalog?: LocalCatalogRequest }, extra: unknown) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  if (args.catalog) {
    const fetcher = context[privateAuth]?.kind === "acp-agent" && acpBackendProofFetcher(context);
    return fetcher ? fetchByqMarketLocalCatalog(BACKEND_URL, args.catalog, fetcher) : agentContextUnavailable();
  }
  const fetcher = context[privateAuth]?.kind === "acp-agent"
    ? acpBackendProofFetcher(context) : trustedBackendFetcher(context);
  return fetcher ? fetchByqMarketDataCapabilities(BACKEND_URL, fetcher) : agentContextUnavailable();
}

async function byqMarketValuation(args: MarketValuationRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqMarketValuation(BACKEND_URL, args, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqMarketFundamentals(args: MarketFundamentalsRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqMarketFundamentals(BACKEND_URL, args, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqFactorCompute(args: FactorComputeRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqFactorCompute(BACKEND_URL, { ...args, trace_id: context.trace_id },
    evidenceBoundedFetcher(trustedBackendFetcher(context), rootHeader(extra))) : agentContextUnavailable();
}

async function byqFactorJobGet(args: FactorJobLookup, extra: unknown) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  const { url, fetcher } = assignedRead(context);
  return fetcher ? fetchByqFactorJobGet(url, args, fetcher) : agentContextUnavailable();
}

async function byqFactorJobCancel(args: { job_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqFactorJobCancel(BACKEND_URL, args.job_id, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqOptimizationSubmit(args: OptimizationRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqOptimizationSubmit(BACKEND_URL, { ...args, trace_id: context.trace_id },
    trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqOptimizationGet(args: OptimizationLookup, extra: unknown) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  const { url, fetcher } = assignedRead(context);
  return fetcher ? fetchByqOptimizationGet(url, args, fetcher) : agentContextUnavailable();
}

async function byqOptimizationCancel(args: { job_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqOptimizationCancel(BACKEND_URL, args.job_id, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqStrategyDraftSave(args: StrategyRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqStrategyDraftSave(BACKEND_URL, args, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqStrategyDraftDelete(args: { artifact_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqStrategyDraftDelete(BACKEND_URL, args.artifact_id, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqStrategyValidate(args: StrategyRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqStrategyValidate(BACKEND_URL, { ...args, trace_id: context.trace_id },
    evidenceBoundedFetcher(trustedBackendFetcher(context), rootHeader(extra))) : agentContextUnavailable();
}

async function byqStrategyVersionCreate(args: StrategyRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqStrategyVersionCreate(BACKEND_URL, { ...args, trace_id: context.trace_id },
    evidenceBoundedFetcher(trustedBackendFetcher(context), rootHeader(extra))) : agentContextUnavailable();
}

async function byqStrategyApprove(args: StrategyRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqStrategyApprove(BACKEND_URL, args ?? {}, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqStrategyExport(args: { artifact_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqStrategyExport(BACKEND_URL, args.artifact_id, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqResearchTaskCreate(args: ResearchTaskCreateRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  const auth = context[privateAuth];
  if (auth?.kind === "acp-agent") {
    if (auth.claims.origin !== "root") return acpBridgeUnavailable("acp_research_task_create_not_permitted");
    const proofFetch = acpBackendProofFetcher(context);
    if (!proofFetch) return agentContextUnavailable();
    const trustedFetch = trustedBackendFetcher(context);
    const createFetch: typeof fetch = (input, init) => {
      const url = new URL(typeof input === "string" || input instanceof URL ? input : input.url);
      const method = (init?.method ?? "GET").toUpperCase();
      if (method === "POST" && url.pathname === "/v1/research/tasks") {
        // Backend validates the exact ingress arguments before replacing the
        // supplied identity with the signed identity for the domain write.
        return proofFetch(`${BACKEND_URL}/internal/acp/assigned/v1/research/tasks`, init);
      }
      if (method === "POST" && url.pathname === "/v1/research/submission-watches") {
        // The receipt is scoped to the signed identity, as for legacy calls.
        const body = JSON.parse(String(init?.body)) as { entity_type: string; request: ResearchTaskCreateRequest };
        return trustedFetch(input, { ...init, body: JSON.stringify({ ...body, request: {
          ...body.request, owner_principal: context.owner_principal, trace_id: context.trace_id,
        } }) });
      }
      return trustedFetch(input, init);
    };
    return fetchByqResearchTaskCreate(BACKEND_URL, args, createFetch);
  }
  return fetchByqResearchTaskCreate(BACKEND_URL, {
    ...args,
    owner_principal: context.owner_principal,
    trace_id: context.trace_id,
  }, trustedBackendFetcher(context));
}

async function byqResearchGet(args: ResearchLookup, extra: unknown) {
  const context = completeAgentContext(extra);
  if (!context) return agentContextUnavailable();
  const { url, fetcher } = assignedRead(context);
  return fetcher ? fetchByqResearchLookup(url, args, fetcher) : agentContextUnavailable();
}

async function byqResearchStageInput(args: { task_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context
    ? fetchByqResearchStageInput(BACKEND_URL, args.task_id, trustedBackendFetcher(context))
    : agentContextUnavailable();
}

async function byqSignalSnapshotGet(args: { artifact_id: string }, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqSignalSnapshotGet(BACKEND_URL, args.artifact_id, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqResearchTransition(args: ResearchTransitionRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqResearchTransition(BACKEND_URL, args, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqExperimentCreate(args: ExperimentCreateRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqExperimentCreate(BACKEND_URL, args, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqArtifactCreate(args: ArtifactCreateRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqArtifactCreate(BACKEND_URL, args, trustedBackendFetcher(context)) : agentContextUnavailable();
}

async function byqWebEvidenceCreate(args: WebEvidenceCreateRequest, extra: unknown) {
  const context = completeAgentContext(extra);
  return context ? fetchByqWebEvidenceCreate(BACKEND_URL, args, trustedBackendFetcher(context)) : agentContextUnavailable();
}

export function buildServer(factoryContext: unknown = undefined): McpServer {
  const auth = bearerIdentity(factoryContext);
  const trustedContext = { ...agentContext(factoryContext), [privateAuth]: auth,
    [privateRoot]: auth?.kind === "acp-agent" || auth?.kind === "acp-judgment-root"
      ? auth.claims.root_run_id
      : headerValue(requestHeaders(factoryContext), "x-byq-root-run-id") };
  const admittedReadContext = (extra: unknown) => extra && typeof extra === "object"
    && Object.hasOwn(extra, privateObservationId) ? extra : trustedContext;
  // Advertise the empty resource surface so the MCP client does not emit its
  // missing-capability diagnostic on the ACP JSON-RPC stdout stream.
  const server = new McpServer({ name: SERVICE, version: VERSION }, {
    capabilities: { resources: { listChanged: false } },
  });
  // ADR-0085 P4: explicit, type-checked registration gate. In the isolated
  // read-only subset only the five bounded read tools are registered; every
  // other registration is a no-op, so the bounded judgment root/persona cannot
  // discover any write/approval/execute/routing/identity/job tool. This is
  // non-exposure, not permission denial, and the default surface is unchanged.
  const rawRegisterTool = server.registerTool.bind(server) as McpServer["registerTool"];
  const registerTool: McpServer["registerTool"] = ((name: string, ...rest: unknown[]) => {
        // Generic notifications fall outside the admitted judgment stage.
        if (ACP_JUDGMENT_SUBSET && ACP_JUDGMENT_ADMISSION_ENABLED && name === "byq_agent_context") {
          return undefined as never;
        }
        if (!READ_ONLY_JUDGMENT_TOOL_SET.has(name)) {
          if (READ_ONLY_SUBSET || ACP_JUDGMENT_SUBSET) return undefined as never;
        }
        const config = rest[0] as { inputSchema?: z.ZodType | z.ZodRawShape };
        if (managedResearch(name, {})) {
          const description = (config as { description: string }).description;
          Object.assign(config, { description: "Managed root read: after byq_agent_run_start call directly. "
            + "MCP performs fresh authorization and result audit internally. No explicit byq_agent_authorize or byq_agent_audit. "
            + "Subagents retain their original restrictions and explicit controls. " + description });
        }
        if (config.inputSchema) rest[0] = { ...config, inputSchema: withToolGuidance(name, config.inputSchema) };
        const callbackIndex = rest.length - 1;
        const callback = rest[callbackIndex];
        if (typeof callback === "function") {
          rest[callbackIndex] = async (...callArgs: unknown[]) => {
            // The judgment MCP remains closed by default. Its context tool
            // reads generic notifications, outside the admitted frozen stage
            // input, so it remains denied even during bounded read admission.
            if (ACP_JUDGMENT_SUBSET && (!ACP_JUDGMENT_ADMISSION_ENABLED || name === "byq_agent_context")) {
              return acpBridgeUnavailable("acp_judgment_backend_admission_unavailable");
            }
            if (!auth || auth.kind === "discovery") return agentContextUnavailable();
            const toolArgs = callArgs[0];
            const judgmentCall = ACP_JUDGMENT_SUBSET && auth.kind === "acp-judgment-root";
            const ingressProof = judgmentCall ? JUDGMENT_BACKEND_PROOF_TOKEN : BACKEND_PROOF_TOKEN;
            if ((judgmentCall || auth.kind === "acp-agent")
              && name !== "byq_agent_run_start" && !ACP_LOCAL_ONLY_TOOLS.has(name)) {
              if (!ingressProof || !toolArgs || typeof toolArgs !== "object" || Array.isArray(toolArgs)) {
                return acpBridgeUnavailable("acp_ingress_observation_unavailable");
              }
              const ingressRequestId = randomBytes(16).toString("hex");
              const ingressArgs = toolArgs as Record<string, unknown>;
              const grant = auth.kind === "acp-agent" && auth.claims.origin === "root"
                && managedResearch(name, ingressArgs)
                ? await authorizeResearch(BACKEND_URL, ingressProof, auth.claims, name, ingressArgs) : undefined;
              if (grant?.status === "denied") return acpAgentAuthorizationDenied();
              if (grant && grant.status !== "allowed") return acpBridgeUnavailable("acp_authorization_outcome_unknown");
              const ingress = await observeAcpToolIngress(BACKEND_URL, ingressProof,
                auth.claims, name, ingressArgs, fetch, ingressRequestId);
              if (!ingress) {
                // The handler has not entered. A lost observe response may have
                // left a pending Backend row; an exact abort either settles it
                // or writes a tombstone that excludes a delayed observe.
                // If abort itself is unknown, Backend's pending fence remains.
                await abortAcpToolIngressBeforeDispatch(BACKEND_URL, ingressProof,
                  auth.claims, name, ingressArgs, ingressRequestId);
                return acpBridgeUnavailable("acp_ingress_observation_unavailable");
              }
              if (grant && (ingress.sequence !== grant.receipt.sequence + 1
                || ingress.agent_run_id !== grant.receipt.agent_run_id)) {
                await abortAcpToolIngressBeforeDispatch(BACKEND_URL, ingressProof, auth.claims,
                  name, ingressArgs, ingressRequestId);
                return acpBridgeUnavailable("acp_authorization_not_adjacent");
              }
              let handlerResult: unknown;
              let refusalReceipt: AcpAuthorizationDenialReceipt | AcpAuditValidationRefusalReceipt | undefined;
              let marketReadAuditUnknown = false;
              let marketReadDenied = false;
              try {
                if (judgmentCall) {
                  const callContext = { ...trustedContext, [privateObservationId]: ingress.mcp_request_id };
                  handlerResult = await (callback as (...args: unknown[]) => unknown)(
                    toolArgs, callContext, ...callArgs.slice(2));
                } else if (auth.kind === "acp-agent" && ACP_DOMAIN_CALL_ACTIONS.has(name)) {
                  const receipt = await observeAcpDomainCall(BACKEND_URL, ingressProof,
                    auth.claims, name, toolArgs as Record<string, unknown>, fetch, ingress.mcp_request_id);
                  if (!receipt) {
                    handlerResult = acpBridgeUnavailable("acp_observation_unavailable");
                  } else {
                    const callContext = { ...trustedContext, [privateObservationId]: receipt.mcp_request_id };
                    handlerResult = await (callback as (...args: unknown[]) => unknown)(
                      toolArgs, callContext, ...callArgs.slice(2));
                  }
                } else if (auth.kind === "acp-agent"
                  && (name === "byq_market_session_context" || name === "byq_market_data_capabilities")) {
                  // Backend requires the same durable observation ID that MCP
                  // recorded before it will return either metadata read.
                  const callContext = { ...trustedContext, [privateObservationId]: ingress.mcp_request_id };
                  handlerResult = await (callback as (...args: unknown[]) => unknown)(
                    toolArgs, callContext, ...callArgs.slice(2));
                } else if (auth.kind === "acp-agent" && ((auth.claims.origin === "subagent"
                    && ["byq_research_get", "byq_factor_job_get", "byq_optimization_get",
                      "byq_market_daily", "byq_ml_training_get"].includes(name))
                    || name === "byq_backtest_task_create" || name === "byq_research_task_create"
                    || name === "byq_data_demand_create" || name === "byq_market_index_daily"
                    || name === "byq_market_industry_comparison" || name === "byq_market_macro_releases"
                    || name === "byq_market_series" || name === "byq_market_fund_research")) {
                  // These callbacks bind the Backend operation to its exact tool ingress.
                  const callContext = { ...trustedContext, [privateObservationId]: ingress.mcp_request_id };
                  handlerResult = await (callback as (...args: unknown[]) => unknown)(
                    toolArgs, callContext, ...callArgs.slice(2));
                } else if (auth.kind === "acp-agent" && name === "byq_agent_authorize") {
                  const authorization = await fetchAcpAgentAuthorize(BACKEND_URL, ingressProof,
                    auth.claims, ingress, ingressArgs);
                  if (!authorization) {
                    handlerResult = acpBridgeUnavailable("acp_authorization_outcome_unknown");
                  } else if (authorization.status === "denied") {
                    // Keep the Backend receipt private; it is used only for the
                    // exact negative settlement below, never returned to DSH.
                    refusalReceipt = authorization.refusal_receipt;
                    handlerResult = acpAgentAuthorizationDenied();
                  } else {
                    handlerResult = acpAgentAuthorizationSuccess(authorization.authorization);
                  }
                } else if (auth.kind === "acp-agent" && name === "byq_agent_audit") {
                  const callContext = { ...trustedContext, [privateObservationId]: ingress.mcp_request_id };
                  handlerResult = await (callback as (...args: unknown[]) => unknown)(
                    toolArgs, callContext, ...callArgs.slice(2));
                  const candidate = takeAcpAuditValidationRefusal(handlerResult);
                  if (acpAuditValidationRefusalMatches(candidate, auth.claims, ingress, ingressArgs)) {
                    refusalReceipt = candidate;
                    // The proof remains private. The model receives the same
                    // bounded public validation error as an ordinary 422.
                    handlerResult = acpBridgeUnavailable("agent_request_invalid");
                  }
                } else {
                  handlerResult = await (callback as (...args: unknown[]) => unknown)(...callArgs);
                }
              } catch {
                handlerResult = acpBridgeUnavailable("acp_handler_outcome_unknown");
              }
              if (auth.kind === "acp-agent" && (grant || metadataRead(name))) {
                const isError = (handlerResult as { isError?: unknown } | null)?.isError;
                const known = classifyAcpToolCompletion(name, handlerResult) === "settled";
                const payload = toolPayload(handlerResult);
                const prep = payload?.preparation as Record<string, unknown> | undefined;
                // Admission refusal is a valid MCP response but no request was accepted.
                const refused = name === "byq_data_demand_create" && prep?.request_id === null
                  && typeof prep.status === "string" && (prep.status.startsWith("research_") || prep.status === "fund_too_many_sessions");
                const backend = payload?.backend as Record<string, unknown> | undefined;
                const uncertain = isError && ["invalid_response", "unreachable"].includes(String(backend?.status));
                const readOutcome = !known || uncertain ? "unknown" : isError === false && !refused ? "success" : "failed";
                const managed = grant && !metadataRead(name)
                  ? { arguments: ingressArgs, authorization_request_id: grant.receipt.mcp_request_id } : undefined;
                const persisted = await recordAcpMarketReadAudit(BACKEND_URL, ingressProof, auth.claims,
                  ingress, readOutcome, fetch, managed);
                if (!managed && persisted === "denied" && isError
                  && backendHttpStatusFromToolResult(handlerResult) === 403) {
                  marketReadDenied = true;
                } else if (persisted !== "recorded") {
                  marketReadAuditUnknown = true;
                  handlerResult = acpBridgeUnavailable("acp_market_read_audit_unknown");
                }
              }
              const outcome: AcpToolIngressOutcome = marketReadAuditUnknown ? "unknown" : refusalReceipt
                ? "denied" : marketReadDenied ? "settled" : classifyAcpToolCompletion(name, handlerResult);
              const pinnedMarketRead = name === "byq_market_index_daily"
                || (name === "byq_market_series" && typeof ingressArgs.endpoint === "string" &&
                    (finance.has(ingressArgs.endpoint) || flow.has(ingressArgs.endpoint) || fundResearch.has(ingressArgs.endpoint)))
                || ((name === "byq_market_macro_releases" || name === "byq_market_series") && typeof ingressArgs.data_version === "string")
                || (name === "byq_market_fund_research" && typeof ingressArgs.data_version === "string"
                    && (ingressArgs.scope_kind !== "fund_nav_research" || ingressArgs.nav_basis === "unit_nav"));
              const pinnedIndustryRead = name === "byq_market_industry_comparison"
                && typeof ingressArgs.data_version === "string";
              const rowsKey = pinnedIndustryRead
                ? (ingressArgs.mode === "breadth" ? "industries" : "industry_rows")
                : name === "byq_market_fund_research" && ingressArgs.scope_kind === "fund_holdings_research" ? "positions"
                : name === "byq_market_fund_research" && ingressArgs.scope_kind === "fund_dividend_research" ? "events"
                : "rows";
              const marketDataVersion = (pinnedMarketRead || pinnedIndustryRead) && outcome === "settled"
                ? marketDataVersionReceived(handlerResult, ingressArgs.data_version, rowsKey,
                    name === "byq_market_series"
                      ? marketSeriesRead.safeParse(ingressArgs).data : undefined) : undefined;
              const settlement = await settleAcpToolIngress(
                BACKEND_URL, ingressProof, auth.claims, ingress, outcome, fetch, refusalReceipt, marketDataVersion);
              if (grant && name === "byq_data_demand_create" && (!settlement || outcome === "unknown")) {
                // A write may already have committed. Preserve the caller's key for
                // reconciliation and never expose a premature success or queue ID.
                return { ...unknownDemand({ body: JSON.stringify(ingressArgs) }, "/v1/agent/data-demands"), isError: true };
              }
              if (!settlement) return acpBridgeUnavailable("acp_ingress_settlement_unknown");
              return handlerResult;
            }
            if (name === "byq_agent_run_start" || ACP_DOMAIN_CALL_ACTIONS.has(name)) {
              return (callback as (...args: unknown[]) => unknown)(toolArgs, trustedContext, ...callArgs.slice(2));
            }
            return (callback as (...args: unknown[]) => unknown)(...callArgs);
          };
        }
        return (rawRegisterTool as unknown as (n: string, ...r: unknown[]) => unknown)(name, ...rest) as never;
      }) as unknown as McpServer["registerTool"];
  registerTool(
    "byq_health",
    {
      description: "Return BeyondQuant MCP and Backend health status.",
      inputSchema: {},
    },
    byqHealth,
  );
  registerTool(
    "byq_product_help_query",
    {
      description: "Search the versioned BYQ product guide and return bounded fixed Product routes. Read-only; this never grants access or mutates Domain state.",
      inputSchema: productHelpInputSchema.shape,
    },
    (args) => queryProductHelp(args),
  );
  registerTool(
    "byq_feedback_options",
    { description: "Read privacy rules and bounded choices for owner feedback. No GitHub account is required.", inputSchema: {} },
    () => { const fetcher = feedbackFetcher(trustedContext); return fetcher ? fetchByqFeedbackOptions(BACKEND_URL, fetcher) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_feedback_list",
    { description: "List a bounded page of feedback owned by the current trusted workspace.", inputSchema: {
      status: z.enum(["all", "draft", "submitted", "triaged", "accepted", "rejected", "duplicate", "withdrawn"]).optional(),
      category: z.enum(["all", "bug", "feature", "performance", "usability", "other"]).optional(),
      query: z.string().max(80).optional(), limit: z.number().int().min(1).max(20).optional(), offset: z.number().int().min(0).optional(),
    } },
    (args) => { const fetcher = feedbackFetcher(trustedContext); return fetcher ? fetchByqFeedbackList(BACKEND_URL, args, fetcher) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_feedback_get",
    { description: "Read one feedback item owned by the current trusted workspace.", inputSchema: z.union([
      z.object({feedback_id:z.string().regex(/^feedback_[0-9a-f]{32}$/)}).strict(),
      z.object({operation:z.literal('create'),idempotency_key:z.string().min(1).max(128)}).strict(),
      z.object({operation:z.enum(['update','submit','withdraw']),idempotency_key:z.string().min(1).max(128),feedback_id:z.string().regex(/^feedback_[0-9a-f]{32}$/)}).strict(),
    ]) },
    (args) => { const fetcher = feedbackFetcher(trustedContext); return fetcher ? ('operation' in args ? fetchByqFeedbackReceipt(BACKEND_URL,args,fetcher) : fetchByqFeedbackGet(BACKEND_URL, args.feedback_id, fetcher)) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_feedback_create_draft",
    { description: "Create a private owner-scoped feedback draft. This does not submit or publish it.", inputSchema: { ...feedbackContentShape, idempotency_key: z.string().min(1).max(128) } },
    (args) => { const fetcher = feedbackFetcher(trustedContext); return fetcher ? fetchByqFeedbackCreate(BACKEND_URL, args, fetcher) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_feedback_update_draft",
    { description: "Update a private owner-scoped feedback draft. This does not submit or publish it.", inputSchema: {
      feedback_id: z.string().regex(/^feedback_[0-9a-f]{32}$/), expected_version: z.number().int().positive(), idempotency_key: z.string().min(1).max(128), content: z.object(feedbackContentShape).strict(),
    } },
    (args) => { const fetcher = feedbackFetcher(trustedContext); const { feedback_id, ...payload } = args; return fetcher ? fetchByqFeedbackUpdate(BACKEND_URL, feedback_id, payload, fetcher) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_feedback_preview",
    { description: "Generate the exact privacy-safe public candidate snapshot for a draft. Show it to the user before any submit call.", inputSchema: { feedback_id: z.string().regex(/^feedback_[0-9a-f]{32}$/), expected_version: z.number().int().positive() } },
    (args) => { const fetcher = feedbackFetcher(trustedContext); return fetcher ? fetchByqFeedbackPreview(BACKEND_URL, args.feedback_id, args.expected_version, fetcher) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_feedback_submit",
    { description: "Submit an exact preview after its product_feedback approval is approved in the global approval center. This resumes the original conversation without another confirmation.", inputSchema: {
      feedback_id: z.string().regex(/^feedback_[0-9a-f]{32}$/), expected_version: z.number().int().positive(), preview_hash: z.string().regex(/^[0-9a-f]{64}$/),
      disclosure_confirmed: z.literal(true), agent_approval_id: z.string().regex(/^agent_approval_[0-9a-f]{32}$/), idempotency_key: z.string().min(1).max(128),
    } },
    (args) => { const fetcher = feedbackFetcher(trustedContext); const { feedback_id, ...payload } = args; return fetcher ? fetchByqFeedbackSubmit(BACKEND_URL, feedback_id, payload, fetcher) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_workflow_card_propose",
    {
      description: "Propose one bounded BYQ strategy, stock-candidate, or optimization presentation card. This never mutates Domain state or grants approval.",
      inputSchema: workflowCardProposalSchema,
    },
    proposeWorkflowCard,
  );
  const poolContext = (): PoolContext | undefined => {
    const context = completeAgentContext(trustedContext);
    if (!context || !isValidRuntimeBootId(context.runtime_boot_id)) return undefined;
    return { ...context, runtime_boot_id: context.runtime_boot_id };
  };
  registerTool(
    "byq_index_pool_catalog",
    { description: "Read the closed six-index catalogue and verified constituent readiness at or before an explicit research date. This never downloads provider data.", inputSchema: {
      requested_as_of: z.string().regex(/^\d{8}$/),
    } },
    (args) => { const context = poolContext(); return context ? fetchByqIndexPoolCatalog(BACKEND_URL, args.requested_as_of, context) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_index_pool_create",
    { description: "Create an explicitly requested owner-scoped index pool from verified canonical weights. Choose historical_snapshot for a one-time past-date pool; follow_index tracks new constituents. One snapshot is not a multi-year membership series. Returns an accepted materialization job, not completed members. Freeze original date, mode and idempotency key.", inputSchema: {
      index_symbol: indexSnapshotSymbol,
      requested_as_of: z.string().regex(/^\d{8}$/), name: z.string().min(1).max(128).optional(),
      description: z.string().max(2000).optional(), idempotency_key: z.string().min(1).max(128),
      tracking_mode: z.enum(["follow_index", "historical_snapshot"]).optional(),
    } },
    (args) => { const context = poolContext(); return context ? fetchByqIndexPoolCreate(BACKEND_URL, args, context) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_index_pool_status",
    { description: "Supply exactly one identity: pool_id reads the last ten materializations; the original idempotency_key precisely reconciles an unknown creation. An unconfirmed receipt is unknown, not absent. A pool is usable only after materialization succeeds and an immutable snapshot exists.", inputSchema: {
      pool_id: z.string().regex(/^stock_pool_[0-9a-f]{32}$/).optional(),
      idempotency_key: z.string().min(1).max(128).optional(),
    } },
    (args) => {
      const context = poolContext();
      if (!context) return agentContextUnavailable();
      if (Boolean(args.pool_id) === Boolean(args.idempotency_key)) return {
        content: [{ type: "text" as const, text: JSON.stringify({ status: "error", code: "exactly_one_pool_identity_required" }) }], isError: true,
      };
      return args.pool_id ? fetchByqIndexPoolStatus(BACKEND_URL, args.pool_id, context)
        : fetchByqIndexPoolReconcile(BACKEND_URL, args.idempotency_key!, context);
    },
  );
  registerTool(
    "byq_pool_list",
    { description: "List owner-scoped BYQ Stock Pools.", inputSchema: {} },
    () => { const context = poolContext(); return context ? fetchByqPoolList(BACKEND_URL, context) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_pool_get",
    { description: "Read one exact Stock Pool or reconcile its original creation key without replaying a write.", inputSchema: z.union([
      z.object({ pool_id:z.string() }).strict(),
      z.object({ creation_kind:z.enum(["custom","index","dynamic"]), idempotency_key:z.string().min(1).max(128) }).strict(),
    ]) },
    (args) => { const context = poolContext(); return context ? ("pool_id" in args
      ? fetchByqPoolGet(BACKEND_URL, args.pool_id, context)
      : fetchByqPoolCreationReconcile(BACKEND_URL, args.creation_kind, args.idempotency_key, context)) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_pool_create",
    { description: "Create an owner-scoped custom Stock Pool and first immutable snapshot.", inputSchema: {
      idempotency_key: z.string().min(1).max(128),
      name: z.string(), description: z.string().optional(), symbols: z.array(z.string()).min(1),
      weights: z.record(z.string(), z.union([z.string(), z.number()])).optional(),
      definition: z.record(z.string(), z.unknown()).optional(),
    } },
    (args) => { const context = poolContext(); return context ? fetchByqPoolCreate(BACKEND_URL, { ...args, pool_type: "custom" }, context) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_pool_snapshot_replace",
    { description: "Append or idempotently reuse a complete custom-pool membership snapshot.", inputSchema: {
      pool_id: z.string(), expected_current_snapshot_id: z.string(), idempotency_key: z.string(),
      symbols: z.array(z.string()).min(1), weights: z.record(z.string(), z.union([z.string(), z.number()])).optional(),
      definition: z.record(z.string(), z.unknown()).optional(),
    } },
    (args) => { const context = poolContext(); const { pool_id, ...body } = args; return context ? fetchByqPoolSnapshotReplace(BACKEND_URL, pool_id, body, context) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_pool_history",
    { description: "List immutable snapshot history for one owner-scoped Stock Pool.", inputSchema: { pool_id: z.string() } },
    (args) => { const context = poolContext(); return context ? fetchByqPoolHistory(BACKEND_URL, args.pool_id, context) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_pool_lifecycle",
    { description: "Activate, deactivate, or tombstone-delete an owner-scoped Stock Pool.", inputSchema: {
      pool_id: z.string(), status: z.enum(["active", "inactive", "deleted"]), reason: z.string(), idempotency_key: z.string(),
    } },
    (args) => { const context = poolContext(); const { pool_id, ...body } = args; return context ? fetchByqPoolLifecycle(BACKEND_URL, pool_id, body, context) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_paper_account_list",
    { description: "List owner-scoped BYQ simulation-only Paper Trading accounts.", inputSchema: {} },
    () => { const context = poolContext(); return context ? fetchByqPaperAccounts(BACKEND_URL, context) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_paper_account_get",
    { description: "Read one owner-scoped Paper Trading account projection.", inputSchema: z.union([
      z.object({account_id:z.string()}).strict(),
      z.object({operation:z.enum(['create','import']),idempotency_key:z.string().min(1).max(128)}).strict(),
      z.object({operation:z.enum(['order','settlement','controls','rebind','delete']),account_id:z.string(),idempotency_key:z.string().min(1).max(128)}).strict(),
    ]) },
    (args) => { const context = poolContext(); return context ? ('operation' in args ? fetchByqPaperReceipt(BACKEND_URL,args,context) : fetchByqPaperAccount(BACKEND_URL, args.account_id, context)) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_paper_order_get",
    { description: "Read one persisted owner-scoped paper order audit projection.", inputSchema: { account_id: z.string(), order_id: z.string() } },
    (args) => { const context = poolContext(); return context ? fetchByqPaperOrder(BACKEND_URL, args.account_id, args.order_id, context) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_paper_snapshot_list",
    { description: "List immutable settlement snapshots for one owner-scoped paper account.", inputSchema: { account_id: z.string() } },
    (args) => { const context = poolContext(); return context ? fetchByqPaperSnapshots(BACKEND_URL, args.account_id, context) : agentContextUnavailable(); },
  );
  registerTool(
    "byq_agent_context",
    {
      description: "Return trusted BYQ identity, bounded data/ML notifications and original-conversation research task candidates. Candidates are not automatic task selection; read the exact task before continuing and ask when ambiguous. Unavailable or none_bound is not proof that no previous task exists.",
      inputSchema: {},
    },
    () => byqAgentContext({}, trustedContext),
  );
  registerTool(
    "byq_agent_roles",
    {
      description: "List the versioned BYQ quant research role catalogue and capability policy.",
      inputSchema: {},
    },
    byqAgentRoles,
  );
  registerTool(
    "byq_agent_run_start",
    {
      description: "Register an owner-scoped AgentRun. parent_run_id is only for delegation from an active parent in this current root/session/generation; never reuse a completed run from an earlier turn. pending_binding cannot authorize actions. For pending or unknown outcomes query the ORIGINAL idempotency_key with receipt_only=true; never mint a replacement key or assume success.",
      inputSchema: {
        role_id: z.enum(["quant_orchestrator", "market_researcher", "factor_researcher", "strategy_researcher", "backtest_analyst", "ml_researcher"]),
        parent_run_id: z.string().regex(/^agent_run_[0-9a-f]{32}$/).optional(),
        idempotency_key: z.string(),
        receipt_only: z.boolean().optional(),
      },
    },
    (args, extra) => byqAgentRunStart(args, extra),
  );
  registerTool(
    "byq_agent_authorize",
    {
      description: "For explicit-control tools only. Skip this tool and byq_agent_audit for root reads marked managed and research/capability demands. Ask BYQ whether the active role may invoke a domain action; approval-required actions never auto-authorize. One authorization covers exactly one immediately following call. For multiple reads, even of the same tool on different symbols, repeat authorize → read → audit separately, never in parallel. After each explicitly authorized domain call, call byq_agent_audit once with the same run_id, action, resource_type, and resource_id and that call's actual bounded outcome. For byq_market_session_context and byq_market_data_capabilities, Backend writes the verified read outcome audit from the exact MCP callback; do not submit a duplicate audit for either metadata read. For a verified successful call, use outcome='success' (not 'ok' or 'allowed'). Authorization alone is not a successful domain result.",
      inputSchema: {
        run_id: z.string().regex(/^agent_run_[0-9a-f]{32}$/),
        action: z.string(),
        resource_type: z.string().optional(),
        resource_id: z.string().optional(),
      },
    },
    (args) => byqAgentAuthorize(args, trustedContext),
  );
  registerTool(
    "byq_agent_audit",
    {
      description: "Do not duplicate audits for managed root reads or research/capability demands. Append a bounded, owner-scoped audit outcome for one BYQ domain action. Optional detail is a JSON object of at most 16 KiB; omit credential values and keys whose case/punctuation-normalized names contain token, password, secret, apikey, accesskey, privatekey, credential, or authorization at any depth. The reserved key acp_control and its case/punctuation variants are also forbidden. The sole authorization-key exception is top-level authorization_decision with value allowed, denied, or approval_required. Example detail: {\"summary\":\"ResearchTask read succeeded\"}.",
      inputSchema: {
        run_id: z.string().regex(/^agent_run_[0-9a-f]{32}$/),
        action: z.string(),
        outcome: z.string(),
        resource_type: z.string().optional(),
        resource_id: z.string().optional(),
        detail: z.record(z.string(), z.unknown()).optional(),
      },
    },
    (args, extra) => byqAgentAudit(args, auth?.kind === "acp-agent" ? extra : trustedContext),
  );
  registerTool(
    "byq_agent_audit_get",
    {
      description: "Read the owner-scoped audit view for one BYQ agent_run_* identifier; a byq-session-* runtime ID is invalid.",
      inputSchema: { run_id: z.string().regex(/^agent_run_[0-9a-f]{32}$/) },
    },
    (args) => byqAgentAuditGet(args, trustedContext),
  );
  registerTool(
    "byq_agent_approval_request",
    {
      description: "Create a pending BYQ human approval for a consequential agent action. Strategy approval requires resource_type=strategy_version; ML strategy approval requires ml_strategy_version; feedback submission requires product_feedback. Use the exact resource ID, never generic artifact.",
      inputSchema: {
        run_id: z.string().regex(/^agent_run_[0-9a-f]{32}$/),
        action: z.string(),
        reason: z.string(),
        resource_type: z.string().max(64).optional(),
        resource_id: z.string().max(128).optional(),
        idempotency_key: z.string(),
      },
    },
    (args) => byqAgentApprovalRequest(args, trustedContext),
  );
  registerTool(
    "byq_agent_approval_get",
    {
      description: "Read one owner-scoped BYQ agent approval and its separate execution outcome.",
      inputSchema: { approval_id: z.string() },
    },
    (args) => byqAgentApprovalGet(args, trustedContext),
  );
  registerTool(
    "byq_agent_approval_decide",
    {
      description: "Record a trusted human approval decision; the initiating agent cannot self-approve.",
      inputSchema: {
        approval_id: z.string(),
        decision: z.enum(["approved", "rejected"]),
        rationale: z.string().optional(),
      },
    },
    (args) => byqAgentApprovalDecide(args, trustedContext),
  );
  registerTool(
    "byq_market_session_context",
    {
      description: "Requires a registered AgentRun. MCP performs byq_agent_authorize for byq_market_session_context on root calls. The read must immediately follow its exact successful authorization. Backend records the read outcome audit from this MCP callback; do not submit a second byq_agent_audit for this read. Read the verified SSE trading calendar and latest complete persisted BYQ market-data session. current_session.state describes the calendar date: open means a scheduled trading date. Use current_session.pre_open for the scheduled pre-open period and evaluated_at for its clock. This never calls a live provider.",
      inputSchema: {},
    },
    (args, extra) => byqMarketSessionContext(args, admittedReadContext(extra)),
  );
  registerTool(
    "byq_market_data_capabilities",
    {
      description: "Requires a registered AgentRun. MCP performs byq_agent_authorize for byq_market_data_capabilities on root calls. The read must immediately follow its exact successful authorization. Backend records the read outcome audit; do not submit a second byq_agent_audit. For local listings, filtered counts and persisted history inventory pass catalog={dataset, q?, name_contains?, market?, status?, category?, exchange?, eligible_on?, limit?, offset?, version?}. Datasets are funds, stocks, indices, industries, macro and history. For registered macro indicators use catalog={dataset:\"macro\",q:\"keyword\"} and copy symbol and fields keys of macro_local entries, checking quality_tier. Defaults: limit 20 (max 100), offset 0. Counts cover the filtered result; items are the current page. Use name_contains for a literal substring in the name only. On a new dataset or changed filters, omit version and start at offset 0. Reuse version only with the same query and next_offset. If the version changes, restart at offset 0 without a version. This reads shared persisted metadata only. Fund market E covers listed funds; filter ETF or LOF by category. For historical eligibility set eligible_on=YYYYMMDD (past Shanghai day) and omit status. stocks use listing, funds use exchange listing or OTC inception, indices require a verified close on that date. Inspect coverage.lifecycle exclusions. This reconstructs from current metadata and does not prove historical inventory, publication, weights or trading eligibility. For a current fund list use status=L unless asking for all statuses. Fund status I means 发行中, D means 到期或终止. Use status_labels. Chinese fund categories such as 混合型 are accepted. Do not search suppliers, prepare data or screen fund performance for catalog requests. Without catalog, read capability and sync evidence as before, including asset_status, recent_syncs and answer_guidance. Never infer complete coverage or current provider permission from either read.",
      inputSchema: localCatalogArguments,
    },
    (args, extra) => byqMarketDataCapabilities(args, admittedReadContext(extra)),
  );
  registerTool(
    "byq_data_demand_create",
    {
      description: "For market_series, fields is REQUIRED. Copy the entire preparation_args object from the previous read as the tool arguments. Check fields=[the exact endpoint], symbols, both dates and idempotency_key before submitting. Never infer missing fields or send symbols alone. Only root purpose=research with scope_kind=capability is managed: call directly after run start, MCP performs authorization and audit. Other demands require explicit controls. When the read returns preparation_args, use them verbatim, including idempotency_key. Never put Chinese text in keys. If no key is supplied use one stable ASCII key. Never submit a new demand on a pinned read. Discover capabilities first. For byq_market_series not_prepared, use scope_kind=capability, purpose=research, capability_id=market_series, symbols=[symbol], fields=[endpoint], the full identical YYYYMMDD range even for multiple years and one stable idempotency_key. For fund_screen keep the exact symbol, including any 场内 prefix or category suffix, in symbols with fields=[fund_screen]. BYQ schedules every provider segment within this one demand. The following legacy qualified capabilities have separate contracts. Only request fund_nav_research for unit NAV with the period end as the announcement cutoff. Do not request provider work without configured credentials. Use exact necessary dates. For NAV and ETF price/share requests, fund_too_many_sessions means no job was created (maximum 40 verified sessions within 60 calendar days). Do not retry the same range or silently change explicit user dates. For SW2021 pass the full original YYYY-MM-DD range in one demand per scope, including multi-year windows. Use sw2021_comparison with the exact fields or sw2021_breadth with the exact requested member industry_code, or the literal string aggregate for aggregate breadth; both use symbols [SW2021]. Verified fund disclosure or split samples can use the registered exact fund_holdings_research, fund_dividend_research and etf_split_research windows. Holdings and dividends require the original historical as_of_date. Queue each distinct missing scope for this question once with its own stable key (up to eight). Report research_group_full, research_preparation_busy, research_sync_stopping, research_sync_paused or research_sync_capacity_reached as a no-job outcome and stop the submission. The Data Worker accesses the provider.",
      inputSchema: demandInput,
    },
    (args, extra) => byqDataDemandCreate(args, auth?.kind === "acp-agent" ? extra : trustedContext),
  );
  registerTool(
    "byq_data_demand_get",
    {
      description: "Read verified preparation progress for one owner-scoped data-demand.v1 request. Supply exactly one of demand_id, job_id or idempotency_key.",
      inputSchema: z.union([
        z.object({ demand_id: z.string().regex(/^datademand_[0-9a-f]{32}$/) }).strict(),
        z.object({ job_id: z.string().regex(/^datademand_[0-9a-f]{32}$/) }).strict(),
        z.object({ idempotency_key: dataDemandIdempotencyKey }).strict(),
      ]),
    },
    (args) => byqDataDemandGet(args, trustedContext),
  );
  registerTool(
    "byq_data_demand_cancel",
    {
      description: "Cancel one active workspace DATA_IMPORT Job. Shared market-data repairs may continue; use byq_data_demand_get with the same job_id to reconcile an uncertain response.",
      inputSchema: z.object({ job_id: z.string().regex(/^datademand_[0-9a-f]{32}$/) }).strict(),
    },
    (args) => byqDataDemandCancel(args, trustedContext),
  );
  registerTool(
    "byq_market_daily",
    {
      description: "Read BYQ-synchronized durable A-share daily bars with explicit cutoff and completeness; never calls a live provider. Report Shanghai/Shenzhen A-share closes and price differences in yuan. For a close-price question, return only the requested fields; do not add open, high, low or unrelated figures, and never label the close as the low.",
      inputSchema: {
        ts_code: z.string().optional().describe("One A-share code with its exchange suffix, as identified by the user or the stock catalogue."),
        trade_date: z.string().optional().describe("Exact YYYYMMDD trade date."),
        start_date: z.string().optional().describe("Inclusive YYYYMMDD start date."),
        end_date: z.string().optional().describe("Inclusive YYYYMMDD end date."),
      },
    },
    (args, extra) => byqMarketDaily(args, admittedReadContext(extra)),
  );
  registerTool(
    "byq_market_index_daily",
    {
      description: [
        "Read persisted BYQ-verified daily history for registered index_daily symbols over an inclusive range of up to ten years.",
        "For index valuation use one qualified symbol and unique fields from pe, pe_ttm and pb within the rolling five-year limit. For price history omit fields. Positive offset requires the original data_version.",
        "If an active personal research conversation needs valuation data and the result reports missing coverage, request conversation_index_valuation with the same range and fields.",
        "When ready, present verified_summary_markdown unchanged. For valuations it includes documented field definitions, exact percentile counts and the source.",
        "Add only requested, evidence-based valuation interpretation. Do not invent an index calculation formula or infer future returns or provider activity from this cached read.",
        "When state is not_published, report the returned request dates and no rows or version for that request. A ready read for another window does not replace it.",
        "Keep the same symbols, dates, fields and data_version when paging or resuming.",
      ].join(" "),
      inputSchema: z.object({
        ...indexHistoryScope,
        fields: indexValuationFields.optional(),
        data_version: z.string().regex(/^[0-9a-f]{64}$/).optional(),
        offset: z.number().int().nonnegative().optional(),
        limit: z.number().int().min(1).max(200).optional(),
      }).strict().refine((args) => args.fields === undefined
        || args.symbols.length === 1 && qualifiedScopes.index_valuation.includes(args.symbols[0]))
        .refine(args => !args.offset || !!args.data_version),
    },
    (args, extra) => byqMarketIndexDaily(args, extra),
  );
  registerTool(
    "byq_market_series",
    {
      description: [
        "Default read for domestic individual stock history, fund/ETF, index history/valuation and registered macro data. MCP binds market_data authorization and audit to the exact symbol.",
        "For fund_peer use a single 6-digit .SH/.SZ/.OF fund code. Retrieve same-index ETFs or comparable OTC funds, tracking error, excess returns, ranking, management and manager coverage using backend analysis.financial_tables. For fund_benchmark use one fund code for its benchmark or ALL for the current benchmark catalog. For fund_filing use ALL or a keyword of 2–12 Chinese characters in company, fund name or type. Use the filing submission date range. Filings do not establish issuance or listing. All three require start_date and end_date. Omit compare_version, metric and screen. Current mappings do not establish historical membership.",
        "For general screening of domestic funds, use endpoint=fund_screen. For OTC use a 2–12 Han character theme or a single six-digit .OF code. For listed funds prefix the theme with 场内 or use a single six-digit .SH/.SZ code. In either market append ETF, LOF, QDII, 股票型, 混合型, 债券型 or 货币型 to the theme to preserve a requested category, or use the category alone (prefix with 场内 for listed). Use the same exact symbol as the authorization resource_id and omit screen.",
        "For all listed funds use 场内全部, for all OTC funds 场外全部. To rank all matches of a category or topic append #全部, for example 场内ETF#全部. For full scans requiring additional manager, NAV or holdings evidence use #深度 instead (e.g. 场内全部#深度). One exact demand covers all internal batches. Use analysis.global_ranking and eligible/excluded counts, not a page. Listed basis is unadjusted price, OTC basis is adjusted NAV.",
        "Only when the user specifies candidate positions (not a top-N ranking), append an inclusive one-based #start-end range to a theme or category only, at most 40 positions per batch. Use the same exact symbol for authorization and preparation. Report ranking order, actual screened positions, shortfalls and next selector from integrity.",
        "Report the catalog source and candidate coverage. A catalog snapshot cannot establish a historical universe. Keep recorded manager tenure and its gaps separate from present-day management claims. Distinguish adjusted NAV, holdings disclosures and any listed unadjusted closing-price evidence.",
        "For .OF funds use fund_nav, fund_div or fund_portfolio (include a quarter end). fund_daily, fund_share and fund_adj require listed funds.",
        "All series end strictly before today in Shanghai even after the close. For an implicit end use yesterday. Never silently change explicit dates. On 422 follow validation guidance, never retry unchanged or shorten blindly.",
        "Stocks: daily includes adjustment factors, daily_basic valuations, adj_factor, fina_indicator, income, balancesheet, cashflow. For one stock only: disclosure_date (planned/actual releases), forecast (guidance), express (preliminary earnings), fina_audit (audit), fina_mainbz (segments). Financial dates select reporting periods. Use analysis.financial_tables for BYQ calculations. For stock data use ALL only for one financial quarter of fina_indicator, income, balancesheet or cashflow. Optional screen for ALL ranks one numeric field with inclusive min/max, ascending and limit (1-20).",
        "For one A-share stock: moneyflow, margin_detail, block_trade, top_list, top_inst, hk_hold, stk_holdernumber, top10_holders, pledge_stat, pledge_detail, share_float, stk_holdertrade, repurchase. For market totals use margin with symbol SSE, SZSE or BSE, or moneyflow_hsgt with HSGT. For these endpoints omit compare_version, metric and screen. Read analysis.financial_tables and notes. Empty event snapshots do not prove absence.",
        "Use period end for top10_holders, stk_holdernumber and pledge_stat, unlock date for share_float, announcement date for pledge_detail, repurchase and stk_holdertrade, and trade date for other flow endpoints. No row here proves point-in-time visibility.",
        "For official single-quarter GDP use endpoint=macro_local with symbol=NBS_GDP and optional as_of_date. For synced data use macro_local. Discover symbol and optional metric via byq_market_data_capabilities catalog={dataset: \"macro\",q:keyword} and use field keys. For requested left-minus-right comparisons read right metric first, then read left metric with compare_metric set to the right field key and compare_version to its data_version. Auxiliary events never prove official values or historical visibility. No demand for macro_local. For comparisons read one series, then use its exact data_version as compare_version on the second series with identical dates. Only use analysis.comparison, never calculate from text.",
        "One endpoint and exact symbol per request. Use the full inclusive completed YYYYMMDD range, including multi-year periods. Backend segments automatically. Never split the request yourself. For cn_gdp use GDP, cn_cpi CPI, cn_ppi PPI, cn_pmi PMI. Include the period end.",
        "Read persisted observations only. Never omit fields=[endpoint] when copying preparation_args into a demand. On not_prepared, for an explicit data request with configured credentials, submit one matching market_series demand using the exact returned preparation_args including the ASCII key. Empty rows do not imply zero or no permission.",
        "Use analysis for the full time series and integrity for gaps and segment_count. Only complete proves expected-date coverage. Never compute full-period metrics from the rows page. For requested raw detail only, follow next_offset with the identical request and returned data_version.",
        "Use the pinned data_version for exact continuation. Do not infer publication at period end or a split from an adjustment factor.",
      ].join(" "),
      inputSchema: marketSeriesRead,
    },
    (args: MarketSeriesRequest, extra) => {
      const context = completeAgentContext(extra);
      const fetcher = context && acpBackendProofFetcher(context);
      return fetcher ? fetchByqMarketSeries(BACKEND_URL, args, fetcher, preparationRoot(context)) : agentContextUnavailable();
    },
  );
  registerTool(
    "byq_market_macro_releases",
    {
      description: "Read qualified dated China NBS releases as of a completed historical Shanghai date. Historical embedded evidence only. Check qualification_periods in the catalog; never infer current data or full series coverage. For not_prepared, request cn_macro_release_research with symbols [CN_MACRO] and the same as_of_date. Preserve first release and revision stages.",
      inputSchema: z.object({
        as_of_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
        data_version: z.string().regex(/^[0-9a-f]{64}$/).optional(),
      }).strict(),
    },
    (args: MarketMacroRequest, extra) => {
      const context = completeAgentContext(extra);
      const fetcher = context && acpBackendProofFetcher(context);
      return fetcher ? fetchByqMarketMacroReleases(BACKEND_URL, args, fetcher, preparationRoot(context)) : agentContextUnavailable();
    },
  );
  registerTool(
    "byq_market_industry_comparison",
    {
      description: [
        "Read verified SW2021 level-one industry fields and CSI 300/500/1000 closes on common dates. Use the entire requested YYYY-MM-DD interval in one read, including multi-year research. Backend segments automatically.",
        "For long windows session_dates and rows may only show endpoints. Use coverage and full-window comparison_metrics for returns, drawdown and volatility. Do not use endpoint rows to infer intermediate dates or risk.",
        "In the comparison request, amount is in ten thousand CNY. Adding a field needs a fresh unpinned projection and its returned data_version.",
        "For prepared historical membership and breadth, send mode=breadth without fields for the same dates.",
        "Breadth reports base membership, gainers/losers/flat, median adjusted return and excluded counts; ratios use participants as denominator.",
        "For aggregate breadth omit industry_code, limit and offset. The literal aggregate is only for demand creation. For member details start a separate read with one .SI industry_code without the aggregate version. Only then page with that industry, dates and its own returned data_version.",
        "Report historical_partition=empty as zero observed historical rows. This neither confirms missing records nor proves there were no changes. Even observed partitions cannot establish exhaustive history. Do not request re-preparation solely for unverified membership on a ready read.",
        "Separate confirmed_missing_inputs from exclusions, membership_checks and provider failures. For specific lifecycle conflicts check member in_date/out_date against list_date/delist_date and report observed dates. Never substitute index performance for member breadth.",
        "Keep industry index performance separate from member statistics. If state is not_published, report the returned request dates without rows or version. On partial, calendar_incomplete, catalogue_changed or not_prepared, preserve full dates and requested fields and use the corresponding registered capability in byq_data_demand_create.",
      ].join(" "),
      inputSchema: z.object({
        start_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
        end_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
        fields: industryComparisonFields.optional(),
        mode: z.literal("breadth").optional(),
        industry_code: z.string().regex(/^\d{6}\.SI$/).optional().describe("Only for one industry member page. Omit for aggregate breadth."),
        offset: z.number().int().min(0).max(10000).optional().describe("Only with industry_code. Positive offset requires data_version."),
        limit: z.number().int().min(1).max(200).optional().describe("Only with industry_code. Omit for aggregate breadth."),
        data_version: z.string().regex(/^[0-9a-f]{64}$/).optional(),
      }).strict().refine(args => args.mode === "breadth"
        ? args.fields === undefined && (Boolean(args.industry_code) || args.offset === undefined && args.limit === undefined)
        : args.fields !== undefined && args.industry_code === undefined && args.offset === undefined && args.limit === undefined)
        .refine(args => !args.offset || !!args.data_version),
    },
    (args, extra) => byqMarketIndustryComparison(args, extra),
  );
  registerTool(
    "byq_market_fund_research",
    {
      description: [
        "Read a verified fund research window of up to 60 calendar days and 40 trading sessions.",
        "Do not duplicate the managed root audit with byq_agent_audit.",
        "Answer only the requested metrics. Check narrative against the dated rows. The drawdown peak precedes the trough and need not be the window high. Use comparison_note when available. Report the signed drawdown ratio as a percentage and its magnitude. Omit unrequested commentary about subsequent highs or recovery.",
        "For ETF comparisons use the same endpoints for both series. Do not invent a first-day change without a prior close. Only describe daily direction when asked, comparing the signs of both changes. Report the ETF minus benchmark spread in percentage points.",
        "For fund_too_many_sessions do not submit that window for preparation. Preserve explicit user dates or choose a shorter window if the dates were discretionary.",
        "Check scope_kind, symbol and qualification_window in the catalog. The authorization resource_id must equal the requested symbol. Never substitute a registered example. For fund_nav_research use an explicit as_of_date strictly before today in Shanghai and optional unit_nav or adj_nav basis.",
        "Omit nav_basis outside NAV. Omit as_of_date for ETF price/share or split. Report the NAV visibility_note. Announcement dates alone cannot establish availability at market close or an unrevised first release.",
        "etf_price_share_research returns unadjusted close, benchmark comparison and ten-thousand-share changes. Keep share changes in 万份 exactly as reported, without converting units or inferring cash flows.",
        "fund_holdings_research and fund_dividend_research require the exact qualified event window and an explicit end-of-day as_of_date.",
        "etf_split_research requires the entire qualified event window. Distinguish raw closes, split-adjusted returns and raw share units.",
        "Report unavailable observations and exact data version. The exact registered fund scopes may use byq_data_demand_create on a verified gap. A not_disclosed result requires no preparation. This tool does not call a provider.",
      ].join(" "),
      inputSchema: z.object({
        scope_kind: z.enum(MARKET_FUND_RESEARCH_KINDS),
        symbol: fundSymbol,
        start_date: z.iso.date(),
        end_date: z.iso.date(),
        as_of_date: z.iso.date().optional(),
        nav_basis: z.enum(["unit_nav", "adj_nav"]).optional(),
        data_version: z.string().regex(/^[0-9a-f]{64}$/).optional(),
      }).strict().refine(args => {
        if (!qualifiedFundWindow(args.scope_kind, args.symbol, args.start_date, args.end_date)) return false;
        const needsCutoff = ["fund_nav_research", "fund_holdings_research", "fund_dividend_research"]
          .includes(args.scope_kind);
        return (args.as_of_date !== undefined) === needsCutoff
          && (args.nav_basis === undefined || args.scope_kind === "fund_nav_research");
      }),
    },
    (args, extra) => byqMarketFundResearch(args, extra),
  );
  registerTool(
    "byq_market_valuation",
    {
      description: "Read exact-session BYQ valuation fields from durable data with explicit completeness evidence. This tool never calls a provider or fills missing values.",
      inputSchema: {
        symbols: z.array(z.string().regex(/^(?:[03]\d{5}\.SZ|6\d{5}\.SH)$/)).min(1).max(20),
        trade_date: z.string().regex(/^\d{8}$/).describe("Exact YYYYMMDD trade date."),
        fields: z.array(z.enum([
          "turnover_rate", "turnover_rate_f", "volume_ratio", "pe", "pe_ttm", "pb",
          "ps", "ps_ttm", "dv_ratio", "dv_ttm", "total_share", "float_share",
          "free_share", "total_mv", "circ_mv",
        ])).min(1).max(12),
      },
    },
    (args) => byqMarketValuation(args, trustedContext),
  );
  registerTool(
    "byq_market_fundamentals",
    {
      description: "Read the latest BYQ financial report visible after its conservative next-day announcement boundary. This tool never calls a provider or fills missing values.",
      inputSchema: {
        symbols: z.array(z.string().regex(/^(?:[03]\d{5}\.SZ|6\d{5}\.SH)$/)).min(1).max(20),
        as_of_date: z.string().regex(/^\d{8}$/).describe("Point-in-time YYYYMMDD research date."),
        fields: z.array(z.enum([
          "eps", "roe", "roa", "grossprofit_margin", "debt_to_assets", "or_yoy", "netprofit_yoy",
        ])).min(1).max(12),
      },
    },
    (args) => byqMarketFundamentals(args, trustedContext),
  );
  registerTool(
    "byq_backtest_task_prepare",
    {
      description: "Read-only preflight for a user-level backtest task. Resolves BYQ strategy, approval, frozen pool and market readiness without creating domain state.",
      inputSchema: {
        task_id: z.string(),
        experiment_id: z.string().optional(),
        strategy_version_artifact_id: z.string(),
        stock_pool_snapshot_id: z.string(),
        start_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
        end_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
        parameters: z.record(z.string(), z.unknown()).optional(),
        execution: z.record(z.string(), z.unknown()).optional(),
        order_quantity: z.number().int().positive().default(100),
      },
    },
    (args) => byqBacktestTaskPrepare(args, trustedContext),
  );
  registerTool(
    "byq_backtest_task_create",
    {
      description: "Create a backtest task using BYQ-owned signal preparation; never accepts raw bars or signals. Set execute_after_approval only to explicitly request execution once the exact strategy is approved. BYQ rechecks authorization before execution. Unknown outcomes require reconciliation with the original key.",
      inputSchema: {
        task_id: z.string(),
        experiment_id: z.string().optional(),
        strategy_version_artifact_id: z.string(),
        stock_pool_snapshot_id: z.string(),
        start_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
        end_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
        parameters: z.record(z.string(), z.unknown()).optional(),
        execution: z.record(z.string(), z.unknown()).optional(),
        order_quantity: z.number().int().positive().default(100),
        execute_after_approval: z.boolean().optional(),
        idempotency_key: z.string().min(1).max(128),
      },
    },
    (args, extra) => byqBacktestTaskCreate(args, admittedReadContext(extra)),
  );
  registerTool(
    "byq_backtest_task_get",
    {
      description: "Read derived task state by backtest_task_id OR recover a signal-backed creation receipt using the original task_id and idempotency_key. Choose exactly one identity. This lookup only recovers an execution whose response was not observed. Unknown never permits duplicate resubmission; a confirmed receipt provides the ID for a subsequent state read. A successful task-ID read reports business readiness only and grants no execution permission.",
      inputSchema: { backtest_task_id: z.string().regex(/^backtesttask_(?:ml_)?[0-9a-f]{32}$/).optional(),
        task_id: z.string().min(1).optional(), idempotency_key: z.string().trim().min(1).max(128).optional() },
    },
    (args, extra) => byqBacktestTaskGet(args, admittedReadContext(extra)),
  );
  registerTool(
    "byq_backtest_task_execute",
    {
      description: "Execute an approved task only after trusted signal production created an immutable frozen snapshot.",
      inputSchema: { backtest_task_id: z.string().regex(/^backtesttask_(?:ml_)?[0-9a-f]{32}$/) },
    },
    (args) => byqBacktestTaskExecute(args, trustedContext),
  );
  registerTool(
    "byq_backtest_task_cancel",
    {
      description: "Cancel the exact signal-preparation or backtest task only with its approved durable Agent grant.",
      inputSchema: {
        backtest_task_id: z.string().regex(/^backtesttask_(?:ml_)?[0-9a-f]{32}$/),
        agent_approval_id: z.string().regex(/^agent_approval_[0-9a-f]{32}$/),
      },
    },
    (args) => byqBacktestTaskCancel(args, trustedContext),
  );
  registerTool(
    "byq_backtest_get",
    {
      description: "Read a BYQ backtest summary by job_id OR reconcile a lost submission receipt using the original task_id and idempotency_key. Choose exactly one identity. An unknown receipt never authorizes resubmission.",
      inputSchema: { job_id: z.string().min(1).optional(), task_id: z.string().min(1).optional(),
        idempotency_key: z.string().trim().min(1).max(128).optional() },
    },
    (args) => byqBacktestGet(args, trustedContext),
  );
  registerTool(
    "byq_backtest_analysis_get",
    {
      description: "Read one bounded, owner-scoped evidence page from an immutable completed BYQ backtest. The summary already contains deterministic return, drawdown-window, daily-risk, realized-trade, cost, benchmark and blocked-order diagnostics and is sufficient for a normal review. Detail sections provide a page of evidence; raw daily/equity series and object-store results are intentionally unavailable to the Agent. Select only sections needed to answer the user and do not walk has_more mechanically.",
      inputSchema: {
        job_id: z.string().regex(/^backtest_[0-9a-f]{32}$/),
        section: z.enum(["summary", "trades", "blocked_trades", "logs"]).default("summary"),
        limit: z.number().int().min(1).max(20).default(20),
        offset: z.literal(0).default(0),
      },
    },
    (args, extra) => byqBacktestAnalysis(args, admittedReadContext(extra)),
  );
  registerTool(
    "byq_ml_capabilities",
    { description: "Read the closed BYQ machine-learning capability catalogue and bounded parameter limits.", inputSchema: {} },
    (args) => byqMlCapabilities(args, trustedContext),
  );
  registerTool(
    "byq_ml_workspace_get",
    { description: "Locate owner-scoped ML tasks, frozen pools, safe artifacts and training runs without model objects or raw feature rows.", inputSchema: {} },
    (args) => byqMlWorkspace(args, trustedContext),
  );
  registerTool(
    "byq_ml_studies",
    { description: "Search and page the owner-scoped ML research catalogue without loading study details or result rows.", inputSchema: {
      query: z.string().max(100).default(""),
      status: z.enum(["all", "active", "completed", "failed"]).default("all"),
      limit: z.number().int().min(1).max(20).default(20),
      offset: z.number().int().min(0).max(10_000).default(0),
    } },
    (args) => byqMlStudies(args, trustedContext),
  );
  registerTool(
    "byq_ml_study_get",
    { description: "Read one selected ML study with bounded safe run and artifact metadata; large prediction rows remain separate and unavailable to the Agent.", inputSchema: {
      ml_strategy_artifact_id: z.string().regex(/^artifact_[0-9a-f]{32}$/),
    } },
    (args) => byqMlStudyGet(args, trustedContext),
  );
  registerTool(
    "byq_ml_strategy_create",
    { description: "Create a validated closed-profile ML strategy: v1 LightGBM compatibility, v2 purged walk-forward with a qualified learner, or an explicit HS300 regime-expert plan. Human approval remains a separate Product action.", inputSchema: domainValidationSchemas.byq_ml_strategy_create },
    (args, extra) => byqMlStrategyCreate(args, extra),
  );
  registerTool(
    "byq_ml_strategy_approve",
    { description: "Materialize an exact ML strategy approval after the matching human Agent approval has been granted in the Product approval center.", inputSchema: {
      task_id: z.string(), experiment_id: z.string().optional(),
      ml_strategy_artifact_id: z.string().regex(/^artifact_[0-9a-f]{32}$/),
      agent_approval_id: z.string().regex(/^agent_approval_[0-9a-f]{32}$/),
      rationale: z.string().max(2000).optional(),
      idempotency_key: z.string().min(1).max(128),
    } },
    (args) => byqMlStrategyApprove(args, trustedContext),
  );
  registerTool(
    "byq_ml_training_create",
    { description: "Set prepare_only=true to freeze one exact ML submission and receive its receipt watch ID for Agent approval; after approval, submit that same identity once with agent_approval_id. Unknown outcomes require read reconciliation.", inputSchema: {
      task_id: z.string(), experiment_id: z.string().optional(), ml_strategy_artifact_id: z.string(),
      stock_pool_snapshot_id: z.string(),
      prepare_only: z.boolean().optional(),
      agent_approval_id: z.string().regex(/^agent_approval_[0-9a-f]{32}$/).optional(),
      idempotency_key: z.string().min(1).max(128),
    } },
    (args) => byqMlTrainingCreate(args, trustedContext),
  );
  registerTool(
    "byq_ml_training_get",
    { description: "Read one owner-scoped training run, or reconcile an unknown submission by its exact original idempotency key. Supply exactly one identity. An unconfirmed receipt is unknown, not proof of absence.", inputSchema: {
      training_run_id: z.string().regex(/^mlrun_[0-9a-f]{32}$/).optional(),
      idempotency_key: z.string().min(1).max(128).optional(),
    } },
    (args, extra) => byqMlTrainingGet(args, admittedReadContext(extra)),
  );
  registerTool(
    "byq_ml_training_cancel",
    { description: "Cancel the exact ML training run only with its approved durable Agent grant.", inputSchema: {
      training_run_id: z.string().regex(/^mlrun_[0-9a-f]{32}$/),
      agent_approval_id: z.string().regex(/^agent_approval_[0-9a-f]{32}$/),
    } },
    (args) => byqMlTrainingCancel(args, trustedContext),
  );
  registerTool(
    "byq_ml_prediction_create",
    { description: "Create an approval-gated prediction run that freezes out-of-sample ranking, standard signals, and a derived backtest-task.v1 reference.", inputSchema: {
      task_id: z.string(), experiment_id: z.string().optional(), model_artifact_id: z.string(),
      approval_artifact_id: z.string(),
      execution: z.object({
        initial_capital: z.number().positive(), lot_size: z.number().int().positive(),
        commission_rate: z.number().min(0).max(1).optional(),
        stamp_tax_rate: z.number().min(0).max(1).optional(),
        slippage_rate: z.number().min(0).max(1).optional(),
      }).strict(),
      idempotency_key: z.string().min(1).max(128),
    } },
    (args) => byqMlPredictionCreate(args, trustedContext),
  );
  registerTool(
    "byq_ml_prediction_get",
    { description: "Read safe prediction, frozen-signal, and derived backtest-task status without model objects or raw feature rows.", inputSchema: {
      prediction_run_id: z.string().regex(/^mlpred_[0-9a-f]{32}$/),
    } },
    (args) => byqMlPredictionGet(args, trustedContext),
  );
  registerTool(
    "byq_signal_snapshot_get",
    {
      description: "Read a bounded (<= 64 KiB) safe summary of an immutable, validated BYQ signal_snapshot artifact: identity/hash/status/lineage, date range, universe/benchmark identifiers and counts, signal/action/bar counts, execution parameters, readiness/integrity and a few diagnostic samples. It never returns the raw bars frame, benchmark rows, per-symbol indexes, complete signals or corporate-action rows. Read-only.",
      inputSchema: { artifact_id: z.string() },
    },
    (args) => byqSignalSnapshotGet(args, trustedContext),
  );
  registerTool(
    "byq_factor_compute",
    {
      description: "Validate point-in-time factor input and queue an independent BYQ Factor Job. Read status with byq_factor_job_get, cancel active work with byq_factor_job_cancel, and fetch the result Artifact by ID when complete.",
      inputSchema: domainValidationSchemas.byq_factor_compute,
    },
    (args, extra) => byqFactorCompute(args, extra),
  );
  registerTool(
    "byq_factor_job_get",
    {
      description: "Read one Factor Job by job_id, or reconcile a lost submission response using the exact original task_id and idempotency_key. A missing receipt does not authorize changing the key.",
      inputSchema: { job_id: z.string().regex(/^factorjob_[0-9a-f]{32}$/).optional(),
        task_id: z.string().regex(/^task_[0-9a-f]{32}$/).optional(),
        idempotency_key: z.string().trim().min(1).max(128).optional() },
    },
    (args, extra) => byqFactorJobGet(args, admittedReadContext(extra)),
  );
  registerTool(
    "byq_factor_job_cancel",
    {
      description: "Cancel an active Factor Job by ID. If the response is lost, reconcile its outcome with byq_factor_job_get using that same ID.",
      inputSchema: { job_id: z.string().regex(/^factorjob_[0-9a-f]{32}$/) },
    },
    (args) => byqFactorJobCancel(args, trustedContext),
  );
  registerTool(
    "byq_optimization_submit",
    {
      description: "Rank 2 to 20 already completed, comparable BacktestJobs using explicit parameter sets that must match their validated strategy versions. This queues a deterministic completed-candidate comparison; it never reruns backtests. Read or reconcile it with byq_optimization_get, and cancel with byq_optimization_cancel.",
      inputSchema: {
        task_id: z.string().regex(/^task_[0-9a-f]{32}$/),
        experiment_id: z.string().regex(/^experiment_[0-9a-f]{32}$/).optional(),
        idempotency_key: z.string().trim().min(1).max(128),
        objective: z.enum(["total_return", "sharpe_ratio", "max_drawdown"]),
        candidates: z.array(z.object({
          backtest_job_id: z.string().regex(/^backtest_[0-9a-f]{32}$/),
          parameters: z.record(z.string(), z.unknown()),
        }).strict()).min(2).max(20),
      },
    },
    (args) => byqOptimizationSubmit(args, trustedContext),
  );
  registerTool(
    "byq_optimization_get",
    {
      description: "Read one OptimizationJob by job_id, or reconcile a lost submission response using the exact original task_id and idempotency_key. Supply one identity form only; a missing receipt does not authorize a new key.",
      inputSchema: {
        job_id: z.string().regex(/^optimizationjob_[0-9a-f]{32}$/).optional(),
        task_id: z.string().regex(/^task_[0-9a-f]{32}$/).optional(),
        idempotency_key: z.string().trim().min(1).max(128).optional(),
      },
    },
    (args, extra) => byqOptimizationGet(args, admittedReadContext(extra)),
  );
  registerTool(
    "byq_optimization_cancel",
    {
      description: "Cancel an active completed-candidate parameter search by its OptimizationJob ID.",
      inputSchema: { job_id: z.string().regex(/^optimizationjob_[0-9a-f]{32}$/) },
    },
    (args) => byqOptimizationCancel(args, trustedContext),
  );
  registerTool(
    "byq_strategy_draft_save",
    {
      description: "Durably save a strategy draft (Phase 33); tolerates intermediate edits that do not yet pass static validation.",
      inputSchema: {
        task_id: z.string(),
        experiment_id: z.string().optional(),
        trace_id: z.string(),
        idempotency_key: z.string(),
        strategy: z.record(z.string(), z.unknown()),
      },
    },
    (args) => byqStrategyDraftSave(args, trustedContext),
  );
  registerTool(
    "byq_strategy_draft_delete",
    {
      description: "Delete (soft-supersede) an owner-scoped strategy draft (Phase 33).",
      inputSchema: { artifact_id: z.string() },
    },
    (args) => byqStrategyDraftDelete(args, trustedContext),
  );
  registerTool(
    "byq_strategy_validate",
    {
      description: "Validate and persist a StrategyDraft. script must define class CustomStrategy with exactly one synchronous generate_signals(self, data, parameters) or generate_target_weights(self, data, portfolio_state, parameters). A planned research task is valid. On 422, use the safe validation message and correct supported inputs using the authoritative strategy contract; do not guess or resubmit an unchanged payload.",
      inputSchema: domainValidationSchemas.byq_strategy_validate,
    },
    (args, extra) => byqStrategyValidate(args, extra),
  );
  registerTool(
    "byq_strategy_version_create",
    {
      description: "Materialize an immutable content-addressed StrategyVersion from a validated draft.",
      inputSchema: domainValidationSchemas.byq_strategy_version_create,
    },
    (args, extra) => byqStrategyVersionCreate(args, extra),
  );
  registerTool(
    "byq_strategy_approve",
    {
      description: "Record an auditable approval decision using the exact approved durable agent grant.",
      inputSchema: {
        task_id: z.string(),
        experiment_id: z.string().optional(),
        strategy_version_artifact_id: z.string(),
        reviewer_principal: z.string().optional(),
        agent_approval_id: z.string().regex(/^agent_approval_[0-9a-f]{32}$/),
        decision: z.enum(["approved", "rejected"]),
        rationale: z.string().optional(),
        trace_id: z.string(),
        idempotency_key: z.string(),
      },
    },
    (args) => byqStrategyApprove(args, trustedContext),
  );
  registerTool(
    "byq_strategy_export",
    {
      description: "Return a deterministic, secret-free StrategyVersion export.",
      inputSchema: { artifact_id: z.string() },
    },
    (args) => byqStrategyExport(args, trustedContext),
  );
  registerTool(
    "byq_research_task_create",
    {
      description: "Create a durable BYQ ResearchTask with idempotency and trace provenance.",
      inputSchema: {
        owner_principal: z.string(),
        title: z.string(),
        objective: z.string(),
        trace_id: z.string(),
        idempotency_key: z.string(),
      },
    },
    (args, extra) => byqResearchTaskCreate(args, admittedReadContext(extra)),
  );
  registerTool(
    "byq_research_get",
    {
      description: "Read one BYQ research entity by entity_id, inspect its durable submission watch by watch_id, OR reconcile a lost creation receipt with its original idempotency_key. Experiment/Artifact key lookup requires the original task_id. Choose exactly one identity. For entity_id or watch_id omit task_id; task_id is only for Experiment/Artifact idempotency_key lookup. Missing receipt is outcome_unknown, never permission to create again.",
      inputSchema: {
        entity_type: z.enum(["research_task", "experiment", "artifact"]),
        entity_id: z.string().min(1).optional(),
        watch_id: z.string().regex(/^researchwatch_[0-9a-f]{32}$/).optional(),
        idempotency_key: z.string().min(1).max(128).optional(),
        task_id: z.string().min(1).optional(),
      },
    },
    (args, extra) => byqResearchGet(args, admittedReadContext(extra)),
  );
  registerTool(
    "byq_research_stage_input_get",
    {
      description: "Read the bounded, read-only research-judgment stage input for one exact research task: bounded plan projection, bounded evidence descriptors and the minimal read-only tool set. It never returns raw bars/frames/index lists or a full signal snapshot and never advances workflow state. A deterministic stage returns an error because it uses zero model calls.",
      inputSchema: { task_id: z.string().regex(/^task_[0-9a-f]{32}$/) },
    },
    (args, extra) => byqResearchStageInput(args, admittedReadContext(extra)),
  );
  registerTool(
    "byq_research_transition",
    {
      description: "Persist an owner-scoped research transition and optional task checkpoint. Task/Experiment statuses are planned, running, completed, failed, cancelled; blocked belongs to progress.stage, not target_status. Keep exact task, stage, linked objects, next action and blocker across model turns. Task completion requires validated same-task evidence and no unfinished domain jobs. Typed domain artifacts require their dedicated producer, not generic validation.",
      inputSchema: {
        entity_type: z.enum(["research_task", "experiment", "artifact"]),
        entity_id: z.string(),
        target_status: z.string(),
        idempotency_key: z.string(),
        progress: z.object({
          schema_version: z.literal("research-progress.v1"),
          stage: z.enum(["planning", "data_preparation", "research", "strategy", "approval", "training", "prediction", "backtest", "comparison", "blocked", "completed"]),
          next_action: z.string().min(1).max(160).nullable(),
          blocked_reason: z.string().min(1).max(160).nullable(),
          linked_objects: z.array(z.object({ kind: z.enum(["artifact", "experiment"]), id: z.string() }).strict()).max(16),
          completion_evidence: z.array(z.string()).max(16),
        }).strict().optional(),
      },
    },
    (args) => byqResearchTransition(args, trustedContext),
  );
  registerTool(
    "byq_experiment_create",
    {
      description: "Create a durable Experiment. input_snapshot.sources must be a non-empty array of objects with provider, endpoint and request_fingerprint from real data provenance; do not fabricate sources.",
      inputSchema: {
        task_id: z.string(),
        name: z.string(),
        input_snapshot: z.record(z.string(), z.unknown()),
        trace_id: z.string(),
        idempotency_key: z.string(),
      },
    },
    (args) => byqExperimentCreate(args, trustedContext),
  );
  registerTool(
    "byq_artifact_create",
    {
      description: "Create a bounded, hashed, lineage-bearing BYQ Artifact.",
      inputSchema: {
        task_id: z.string(),
        experiment_id: z.string().optional(),
        kind: z.string(),
        content: z.record(z.string(), z.unknown()),
        lineage: z.array(z.object({ kind: z.string(), id: z.string() })),
        trace_id: z.string(),
        idempotency_key: z.string(),
      },
    },
    (args) => byqArtifactCreate(args, trustedContext),
  );
  registerTool(
    "byq_web_evidence_create",
    {
      description: "Promote qualified search-only web results into a versioned, research-only BYQ Artifact with strict source and time provenance.",
      inputSchema: {
        task: z.object({
          title: z.string(),
          objective: z.string(),
        }).strict(),
        content: webEvidenceContentSchema,
        lineage: z.array(z.object({ kind: z.string(), id: z.string() })),
        idempotency_key: z.string(),
      },
    },
    (args) => byqWebEvidenceCreate(args, trustedContext),
  );
  registerTool(
    "byq_learning_run_start",
    {
      description: "Start a bounded, owner-scoped BYQ learning run with explicit budgets and stopping rules.",
      inputSchema: {
        task_id: z.string(),
        budget: z.object({
          max_iterations: z.number().int().min(1).max(100),
          max_repairs: z.number().int().min(0).max(10),
        }),
        stopping_rules: z.object({
          target_metric: z.string(),
          target_value: z.number(),
          operator: z.enum(["gte", "lte"]),
        }).optional(),
        lineage: z.array(z.object({ kind: z.string(), id: z.string() })).optional(),
        idempotency_key: z.string(),
      },
    },
    (args) => byqLearningRunStart(args, trustedContext),
  );
  registerTool(
    "byq_learning_run_get",
    {
      description: "Read one owner-scoped BYQ learning run and its bounded state.",
      inputSchema: z.union([z.object({ run_id: z.string() }).strict(), z.object({ task_id:z.string(), idempotency_key:z.string() }).strict()]),
    },
    (args) => byqLearningRunGet(args, trustedContext),
  );
  registerTool(
    "byq_learning_iteration_record",
    {
      description: "Append one ordered, idempotent learning iteration to an active bounded run.",
      inputSchema: {
        run_id: z.string(),
        iteration_index: z.number().int().positive(),
        attempt: z.number().int().positive(),
        outcome: z.enum(["produced", "no_change", "failed"]),
        feedback: z.record(z.string(), z.unknown()).optional(),
        source_refs: z.array(z.object({ kind: z.string(), id: z.string() })).optional(),
        result_refs: z.array(z.object({ kind: z.string(), id: z.string() })).optional(),
        idempotency_key: z.string(),
      },
    },
    (args) => byqLearningIterationRecord(args, trustedContext),
  );
  registerTool(
    "byq_learning_iteration_list",
    {
      description: "Read the ordered, replayable iteration history of one BYQ learning run.",
      inputSchema: { run_id: z.string(), idempotency_key:z.string().optional() },
    },
    (args) => byqLearningIterationList(args, trustedContext),
  );
  registerTool(
    "byq_learning_run_review",
    {
      description: "Record a trusted human review that approves or rejects an awaiting learning run.",
      inputSchema: {
        run_id: z.string(),
        decision: z.enum(["approved", "rejected"]),
        rationale: z.string().optional(),
      },
    },
    (args) => byqLearningRunReview(args, trustedContext),
  );
  registerTool(
    "byq_evaluation_signal_create",
    {
      description: "Create a finite, artifact-backed BYQ evaluation signal for a metric.",
      inputSchema: {
        task_id: z.string(),
        experiment_id: z.string().optional(),
        source_artifact_id: z.string(),
        metric: z.string(),
        value: z.number(),
        unit: z.string().optional(),
        lineage: z.array(z.object({ kind: z.string(), id: z.string() })).optional(),
        idempotency_key: z.string(),
      },
    },
    (args) => byqLearningSignalCreate(args, trustedContext),
  );
  registerTool(
    "byq_evaluation_signal_get",
    {
      description: "Read one owner-scoped BYQ evaluation signal.",
      inputSchema: z.union([z.object({ signal_id: z.string() }).strict(), z.object({ task_id:z.string(), idempotency_key:z.string() }).strict()]),
    },
    (args) => byqLearningSignalGet(args, trustedContext),
  );
  registerTool(
    "byq_experiment_compare",
    {
      description: "Compare two experiments' deterministic evaluation signals for one metric.",
      inputSchema: {
        task_id: z.string(),
        experiment_a_id: z.string(),
        experiment_b_id: z.string(),
        metric: z.string(),
      },
    },
    (args) => byqExperimentCompare(args, trustedContext),
  );
  registerTool(
    "byq_lesson_propose",
    {
      description: "Propose a bounded BYQ lesson from validated artifact or evaluation-signal evidence.",
      inputSchema: {
        task_id: z.string(),
        content: z.record(z.string(), z.unknown()),
        evidence: z.array(z.object({ kind: z.enum(["artifact", "evaluation_signal"]), id: z.string() })).min(1),
        validation: z.record(z.string(), z.unknown()).optional(),
        idempotency_key: z.string(),
      },
    },
    (args) => byqLessonPropose(args, trustedContext),
  );
  registerTool(
    "byq_lesson_get",
    {
      description: "Read one owner-scoped BYQ lesson and its promotion history.",
      inputSchema: z.union([z.object({ lesson_id: z.string() }).strict(), z.object({ task_id:z.string(), idempotency_key:z.string() }).strict()]),
    },
    (args) => byqLessonGet(args, trustedContext),
  );
  registerTool(
    "byq_lesson_review",
    {
      description: "Record a trusted human promotion decision for a proposed lesson.",
      inputSchema: {
        lesson_id: z.string(),
        decision: z.enum(["approved", "rejected", "superseded"]),
        rationale: z.string().optional(),
      },
    },
    (args) => byqLessonReview(args, trustedContext),
  );
  return server;
}

const observedHandler = observeDomainSchemaFailures(createMcpHandler(buildServer), async (failure, request) => {
  const identity = bearerIdentity({ request });
  if (identity?.kind === "acp-agent" || identity?.kind === "acp-judgment-root") return;
  const context = completeAgentContext({ request });
  if (!context) return;
  const send = evidenceBoundedFetcher(trustedBackendFetcher(context), request.headers.get("x-byq-root-run-id") ?? undefined);
  try {
    const response = await send(`${BACKEND_URL}/internal/domain-validation/schema-rejection`, {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify(failure), signal: AbortSignal.timeout(8000),
    });
    return safeDomainAdmission(await response.json());
  } catch {
    // No automatic replay of a possibly debited request. The original schema
    // error still reaches the model; the root additionally stops as unknown.
    return safeDomainAdmission({ detail: { schema_version: "domain-call-admission.v1", state: "unknown" } });
  }
});
type ParsedFetchHandler = { fetch(request: Request, options?: { parsedBody?: unknown }): Promise<Response> };
const discoveryOnlyHandler: ParsedFetchHandler = {
  async fetch(request, options) {
    const identity = classifyMcpBearer(request.headers.get("authorization") ?? undefined, {
      legacyToken: MCP_TOKEN,
      discoveryToken: ACP_DISCOVERY_TOKEN,
      signingKey: ACP_SIGNING_KEY,
    });
    if (identity?.kind !== "discovery") return observedHandler.fetch(request, options);
    if (request.method !== "POST") {
      return Response.json({ service: SERVICE, status: "discovery_only" }, { status: 403 });
    }
    const body = options?.parsedBody ?? await boundedBody(request);
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return new Response("Invalid MCP discovery envelope", { status: 400 });
    }
    const envelope = body as Record<string, unknown>;
    const method = envelope.method;
    // `server/discover` is the MCP 2.0 era-negotiation probe. It returns only
    // protocol capabilities, so the discovery credential must be able to
    // negotiate before it can list tools. It grants no business tool access.
    if (!["initialize", "notifications/initialized", "server/discover", "tools/list"].includes(String(method))) {
      return Response.json({ jsonrpc: "2.0", id: envelope.id ?? null,
        error: { code: -32003, message: "ACP discovery credential only permits protocol discovery and tool listing" } }, { status: 403 });
    }
    return observedHandler.fetch(request, { ...options, parsedBody: body });
  },
};
const continuationHandler = continuationAdmission(observedHandler, async (reservation, call, request) => {
  const context = completeAgentContext({ request });
  if (!context) return false;
  const response = await trustedBackendFetcher(context)(`${BACKEND_URL}/internal/task-continuation/${reservation}/authorize-tool`, {
    method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(call),
    signal: AbortSignal.timeout(8000),
  });
  if (!response.ok) { await response.body?.cancel(); return false; }
  const value = await response.json() as Record<string, unknown>;
  return value.schema_version === 'continuation-action-admission.v1' && value.admitted === true
    && value.reservation_id === reservation;
}, (request) => {
  // The ACP bearer is authoritative for the root run: the DSH MCP client mounts
  // its signed per-Agent identity as the Authorization header and never sends a
  // trusted x-byq-root-run-id header, so reading only the header would send an
  // empty root_run_id and the Backend would reject every admission. Fall back to
  // the header only for the non-ACP caller that still presents it.
  const identity = bearerIdentity({ request });
  if (identity !== undefined && (identity.kind === 'acp-agent' || identity.kind === 'acp-judgment-root')) {
    return identity.claims.root_run_id;
  }
  return request.headers.get('x-byq-root-run-id') ?? '';
});
const requestGateHandler: ParsedFetchHandler = {
  fetch(request, options) {
    const identity = bearerIdentity({ request });
    if (identity?.kind === "acp-judgment-root") {
      // This branch avoids Product ACP, discovery and continuation middleware.
      // The isolated judgment tool callbacks then fail closed before dispatch.
      return observedHandler.fetch(request, options);
    }
    const productIdentity = classifyMcpBearer(request.headers.get("authorization") ?? undefined, {
      legacyToken: MCP_TOKEN,
      discoveryToken: ACP_DISCOVERY_TOKEN,
      signingKey: ACP_SIGNING_KEY,
    });
    return productIdentity?.kind === "discovery"
      ? discoveryOnlyHandler.fetch(request, options)
      : continuationHandler.fetch(request, options);
  },
};
const handler = toNodeHandler(requestGateHandler);

const httpServer = createServer(async (request, response) => {
  let url: URL;
  try {
    // Routing needs only the request target; an untrusted Host is not a URL base.
    url = new URL(request.url ?? "/", "http://localhost");
  } catch {
    writeJson(response, 400, { service: SERVICE, status: "invalid_request" });
    return;
  }

  if (request.method === "GET" && url.pathname === "/healthz") {
    writeJson(response, 200, healthPayload());
    return;
  }

  if (url.pathname !== MCP_PATH) {
    writeJson(response, 404, { service: SERVICE, status: "not_found" });
    return;
  }

  if (!authorized(request)) {
    response.setHeader("WWW-Authenticate", "Bearer");
    writeJson(response, 401, { service: SERVICE, status: "unauthorized" });
    return;
  }

  try {
    await handler(request, response);
  } catch {
    // A failed transport can follow a committed domain write. Never claim rejection
    // or retry it here, and never let an async listener rejection kill all sessions.
    if (response.headersSent || response.writableEnded || response.destroyed) {
      response.destroy();
    } else {
      writeJson(response, 503, { service: SERVICE, status: "outcome_unknown" });
    }
  }
});

const isMain = process.argv[1] !== undefined
  && pathToFileURL(resolvePath(process.argv[1])).href === import.meta.url;

if (isMain && !MCP_TOKEN && !ACP_JUDGMENT_SUBSET) {
  throw new Error(READ_ONLY_SUBSET
    ? "BYQ_MCP_READ_ONLY_TOKEN is required to start the read-only MCP service"
    : "BYQ_MCP_TOKEN is required to start the MCP service");
}
const ACP_JUDGMENT_FORBIDDEN_CREDENTIALS = [
  "BYQ_MCP_TOKEN", "BYQ_MCP_READ_ONLY_TOKEN", "BYQ_MCP_ACP_DISCOVERY_TOKEN",
  "BYQ_MCP_ACP_SIGNING_KEY", "BYQ_MCP_BACKEND_PROOF_TOKEN",
] as const;
if (isMain && ACP_JUDGMENT_SUBSET && READ_ONLY_SUBSET) {
  throw new Error("ACP judgment MCP mode cannot be combined with the legacy read-only subset");
}
if (isMain && ACP_JUDGMENT_SUBSET && ACP_JUDGMENT_FORBIDDEN_CREDENTIALS.some(name =>
  typeof process.env[name] === "string" && process.env[name]!.length > 0)) {
  throw new Error("ACP judgment MCP mode must not receive Product, legacy read-only, discovery, or Backend proof credentials");
}
if (isMain && ACP_JUDGMENT_SUBSET && !isValidAcpSigningKey(ACP_JUDGMENT_SIGNING_KEY)) {
  throw new Error("BYQ_MCP_ACP_JUDGMENT_SIGNING_KEY must be at least 32 UTF-8 bytes");
}
if (isMain && ACP_JUDGMENT_SUBSET && ACP_JUDGMENT_ADMISSION_ENABLED
  && (!JUDGMENT_BACKEND_PROOF_TOKEN || JUDGMENT_BACKEND_PROOF_TOKEN.length < 32)) {
  throw new Error("dedicated ACP judgment Backend proof credential is required for admission");
}
if (isMain && ACP_JUDGMENT_SUBSET
  && !isAcpJudgmentSigningKeyDistinct(ACP_JUDGMENT_SIGNING_KEY, [
    MCP_TOKEN, process.env.BYQ_MCP_TOKEN, process.env.BYQ_MCP_READ_ONLY_TOKEN,
    ACP_DISCOVERY_TOKEN, ACP_SIGNING_KEY, BACKEND_PROOF_TOKEN, JUDGMENT_BACKEND_PROOF_TOKEN,
  ])) {
  throw new Error("ACP judgment signing key must be dedicated and distinct from every other configured credential");
}
if (isMain && ACP_JUDGMENT_SUBSET && ACP_JUDGMENT_ADMISSION_ENABLED
  && !isAcpJudgmentSigningKeyDistinct(JUDGMENT_BACKEND_PROOF_TOKEN, [
    MCP_TOKEN, process.env.BYQ_MCP_TOKEN, process.env.BYQ_MCP_READ_ONLY_TOKEN,
    ACP_DISCOVERY_TOKEN, ACP_SIGNING_KEY, BACKEND_PROOF_TOKEN, ACP_JUDGMENT_SIGNING_KEY,
  ])) {
  throw new Error("ACP judgment Backend proof credential must be dedicated and distinct");
}
if (isMain && ACP_DISCOVERY_TOKEN && !isValidAcpSigningKey(ACP_SIGNING_KEY)) {
  throw new Error("BYQ_MCP_ACP_SIGNING_KEY must be at least 32 UTF-8 bytes when ACP discovery is enabled");
}
if (isMain && ACP_DISCOVERY_TOKEN && !BACKEND_PROOF_TOKEN) {
  throw new Error("BYQ_MCP_BACKEND_PROOF_TOKEN is required when ACP discovery is enabled");
}
if (isMain && ACP_DISCOVERY_TOKEN
  && !areAcpCredentialsSeparated(MCP_TOKEN, ACP_DISCOVERY_TOKEN, BACKEND_PROOF_TOKEN, ACP_SIGNING_KEY)) {
  throw new Error("ACP, legacy, and Backend proof credentials must be present and distinct; the signing key must not reuse any bearer");
}
if (isMain && READ_ONLY_SUBSET && !(Number.isInteger(PORT) && PORT > 0 && PORT <= 65535)) {
  throw new Error("BYQ_MCP_READ_ONLY_PORT must be a valid TCP port to start the read-only MCP service");
}
if (isMain && ACP_JUDGMENT_SUBSET && !(Number.isInteger(PORT) && PORT > 0 && PORT <= 65535)) {
  throw new Error("BYQ_MCP_ACP_JUDGMENT_PORT must be a valid TCP port to start the ACP judgment MCP service");
}
if (isMain && ACP_JUDGMENT_SUBSET && (PORT === Number(process.env.PORT ?? "8300")
  || (Number.isInteger(Number(process.env.BYQ_MCP_READ_ONLY_PORT))
    && PORT === Number(process.env.BYQ_MCP_READ_ONLY_PORT)))) {
  throw new Error("ACP judgment MCP port must be distinct from Product and legacy read-only MCP ports");
}

if (isMain) {
  httpServer.listen(PORT, "0.0.0.0", () => {
    console.log(`${SERVICE} listening on ${MCP_PATH}`);
  });
}

async function shutdown(): Promise<void> {
  await new Promise<void>((resolve, reject) => {
    httpServer.close((error) => (error ? reject(error) : resolve()));
  });
}

if (isMain) {
  process.once("SIGTERM", () => void shutdown().then(() => process.exit(0)));
  process.once("SIGINT", () => void shutdown().then(() => process.exit(0)));
}
