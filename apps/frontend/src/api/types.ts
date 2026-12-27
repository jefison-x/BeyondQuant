export interface ProductError {
  error: {
    code: string;
    message: string;
    request_id: string;
  };
}

export interface PersonalWorkspace {
  contract: "personal-workspace.v1";
  workspace_id: string;
  kind: "personal";
  display_name: string;
  role: "owner";
}

export interface ProductHealth {
  status: string;
  service: string;
}

export interface ProductDashboard {
  status: string;
  resources: {
    backend: string;
    data: string;
    migration: string;
    counts?: {
      tasks?: number | string;
      experiments?: number | string;
      artifacts?: number | string;
      backtests?: number | string;
    };
  };
}

export interface ProductDataStatus {
  status: string;
  provider: string;
  migration: string;
  backend: string;
}

export interface AgentSession {
  execution_state?: "isolated";
  session_id: string;
  trace_id: string;
  status?: string;
  title?: string;
  pinned?: boolean;
  message_count?: number;
  last_message_preview?: string;
  created_at?: string;
  updated_at?: string;
}

export interface AgentReplayMessage {
  message_id: string;
  sequence: number;
  role: "user" | "assistant";
  content: string;
  workflow_sequence?: number | null;
  reply_to_message_id?: string | null;
  created_at: string;
}

export interface AgentSessionReplay {
  conversation: AgentSession;
  messages: AgentReplayMessage[];
  events: WorkflowTraceEvent[];
}

export interface WorkflowTraceEvent {
  trace_id: string;
  session_id: string;
  sequence: number;
  timestamp: string;
  kind: string;
  source: "dsh" | "runtime-adapter" | "byq-domain";
  payload: Record<string, unknown>;
}

export type WorkflowCardKind =
  | "agent.card.strategy_draft"
  | "agent.card.stock_candidates"
  | "agent.card.optimization"
  | "agent.card.backtest_context"
  | "agent.card.approval";

export interface WorkflowCardCommon {
  [key: string]: unknown;
  schema_version: "workflow-card.v1";
  card_id: string;
  revision: number;
  authority: "proposal" | "domain";
  title: string;
  summary?: string;
  truncated: boolean;
}

export interface StrategyDraftCard extends WorkflowCardCommon {
  name: string;
  artifact_id?: string;
  strategy_id?: string;
  validation_status?: "unknown" | "draft" | "valid" | "invalid" | "superseded";
}

export interface StockCandidatesCard extends WorkflowCardCommon {
  items: Array<{ symbol: string; name?: string; reason?: string }>;
  as_of?: string;
  pool_id?: string;
}

export interface OptimizationCard extends WorkflowCardCommon {
  objective: string;
  changes: Array<{ area: string; before?: string; after: string; reason: string }>;
  strategy_artifact_id?: string;
  baseline_job_id?: string;
  metrics?: Record<string, number>;
}

export interface BacktestContextCard extends WorkflowCardCommon {
  authority: "domain";
  job_id: string;
  status: "queued" | "running" | "completed" | "failed" | "cancelled";
  metrics?: Record<string, number>;
  strategy_artifact_id?: string;
  result_artifact_id?: string;
}

export interface ApprovalCard extends WorkflowCardCommon {
  authority: "domain";
  approval_id: string;
  action: string;
  status: "pending" | "approved" | "rejected";
  execution_outcome: "not_started" | "authorized" | "not_authorized";
  risk_level?: "low" | "medium" | "high" | "critical";
  decided_by_display?: string;
}

export type WorkflowCardPayload =
  | StrategyDraftCard
  | StockCandidatesCard
  | OptimizationCard
  | BacktestContextCard
  | ApprovalCard;

type WorkflowCardEnvelope = Omit<WorkflowTraceEvent, "kind" | "payload">;
export type WorkflowCardEvent =
  | (WorkflowCardEnvelope & { kind: "agent.card.strategy_draft"; payload: StrategyDraftCard })
  | (WorkflowCardEnvelope & { kind: "agent.card.stock_candidates"; payload: StockCandidatesCard })
  | (WorkflowCardEnvelope & { kind: "agent.card.optimization"; payload: OptimizationCard })
  | (WorkflowCardEnvelope & { kind: "agent.card.backtest_context"; payload: BacktestContextCard })
  | (WorkflowCardEnvelope & { kind: "agent.card.approval"; payload: ApprovalCard });

export interface WorkflowActivityPayload {
  schema_version: "workflow-activity.v1";
  activity_id: string;
  phase: "understand" | "select" | "strategy" | "backtest" | "review" | "tool";
  state: "started" | "progress" | "completed" | "failed" | "waiting_approval" | "unknown" | "cancelled" | "waiting";
  label: string;
  capability?: string;
  agent_label?: string;
  plugin_label?: string;
  skill_label?: string;
}

export interface BacktestJob {
  job_id?: string;
  name?: string;
  status?: string;
  summary?: Record<string, unknown>;
  input_manifest?: Record<string, unknown>;
  attempts?: number;
  max_attempts?: number;
  error_code?: string;
  error_message?: string;
  strategy_version_artifact_id?: string;
  approval_artifact_id?: string;
  result_artifact_id?: string;
}

export interface BacktestEquityPoint {
  trade_date: string;
  equity: number;
  cash: number;
  positions_count: number;
}

export interface BacktestResult {
  schema_version?: string;
  engine?: string;
  final_value?: number;
  total_return?: number;
  benchmark_symbol?: string | null;
  benchmark_return?: number | null;
  excess_return?: number | null;
  benchmark_curve?: Array<{ trade_date: string; value: number; close: number }>;
  max_drawdown?: number;
  trade_count?: number;
  blocked_trade_count?: number;
  trades?: Array<Record<string, unknown>>;
  blocked_trades?: Array<Record<string, unknown>>;
  corporate_action_events?: Array<Record<string, unknown>>;
  equity_curve?: BacktestEquityPoint[];
  daily_positions?: Array<Record<string, unknown>>;
  daily_returns?: Array<Record<string, unknown>>;
  logs?: Array<Record<string, unknown>>;
  log_truncated?: boolean;
  strategy_version_artifact_id?: string;
  approval_artifact_id?: string;
  reproducibility?: string;
}

export interface SettingsStatus {
  profile: { configured: boolean };
  model_provider: { configured: boolean };
  data_provider: { provider: string; migration: string };
  storage: { status: string };
  approval_inbox: { pending: number };
}

export interface UserProfile {
  subject: string;
  display_name: string;
  preferences: string;
  default_prompt: string;
  role: string;
  status: string;
}

export type ColorMode = "system" | "light" | "dark";
export type AccentTheme = "emerald" | "ocean" | "indigo" | "amber" | "graphite";

export interface UiPreferences {
  schema_version: "ui-preferences.v1";
  color_mode: ColorMode;
  accent_theme: AccentTheme;
  version: number;
  updated_at: string | null;
}

export interface ModelSettings {
  system_model?: { status: "configured"; model: string } | { status: "missing" | "unavailable" };
  provider: string;
  providers: ModelProvider[];
  configured: boolean;
  models: Array<{ provider: string; model: string; display_name: string; reasoning_supported: boolean }>;
  agents: Array<{ agent_id: string; name: string }>;
  credential_items: ModelCredential[];
  search_credential: SearchCredentialSettings;
  profiles: ModelProfile[];
  bindings: ModelBinding[];
  encryption: { configured: boolean; status: string; envelope_version?: string };
  credentials: { masked: boolean; write_only: boolean };
}

export interface SearchCredentialSettings {
  configured: boolean;
  status: "active" | "disabled" | "missing";
  masked: string | null;
  version: number | null;
  credential_id: string | null;
  provider: "deepseek";
}

export type CredentialPurpose = "model_api_key" | "web_search_api_key" | "tushare_token";

export interface ModelProvider {
  provider: string;
  display_name: string;
  credential_label: string;
}

export interface ModelCredential {
  credential_id: string;
  purpose: CredentialPurpose;
  provider: string;
  label: string;
  status: "active" | "disabled" | "revoked";
  configured: boolean;
  masked: string;
  version: number;
  updated_at: string;
}

export interface ModelProfile {
  profile_id: string;
  credential_id: string;
  key_name: string;
  display_name: string;
  provider: string;
  model: string;
  temperature: number;
  reasoning_enabled: boolean;
  status: string;
  available: boolean;
  version: number;
}

export interface ModelBinding {
  agent_id: string;
  agent_name: string;
  profile_id: string | null;
  profile_name?: string | null;
  model?: string | null;
  effective_source: "personal" | "system_default";
  available: boolean;
  version: number;
}

export interface AssetSummary {
  workspace?: PersonalWorkspace;
  strategies: Array<Record<string, unknown>>;
  backtests: Array<Record<string, unknown>>;
  pools: Array<Record<string, unknown>>;
  paper_accounts: Array<Record<string, unknown>>;
  summary: {
    strategies: number;
    backtests: number;
    pools: number;
    paper_accounts: number;
  };
}

export interface AgentPolicyStatus {
  platform_policy: {
    automation_enabled: boolean;
    paused: boolean;
    default_decision_mode: string;
    max_auto_executions_per_hour: number;
    max_auto_failures_per_hour: number;
  };
  personal_policy: {
    owner_principal?: string;
    automation_enabled: boolean;
    paused: boolean;
    default_decision_mode: string;
    max_auto_executions_per_hour: number;
    max_auto_failures_per_hour: number;
  };
  rules: AgentPolicyRule[];
  presets: AgentPolicyPreset[];
  audit: Array<Record<string, unknown>>;
  approval_inbox: { pending: number };
}

export interface AgentPolicyRule {
  rule_id: string;
  name: string;
  description: string;
  action: string;
  agent_id: string;
  decision_mode: string;
  risk_level: string;
  priority: number;
  enabled: boolean;
  version: number;
}

export interface AgentPolicyPreset {
  preset_id: string;
  name: string;
  description: string;
  rules: Array<Record<string, unknown>>;
}

export interface AssetImportReport {
  imported: { strategies: number; backtests: number; pools: number; paper_accounts: number };
  source_owner_reused: false;
  identity_policy: string;
  errors: Array<{ kind: string; message: string }>;
  destination_workspace?: PersonalWorkspace;
}

export interface PaperAccount {
  account_id?: string;
  name?: string;
  cash?: number;
  initial_cash?: number;
  equity?: number;
  realized_pnl?: number;
  currency?: string;
  status?: string;
  version?: number;
  last_settlement_date?: string | null;
  bound_pool_id?: string | null;
  bound_snapshot_id?: string | null;
}

export interface StockPool {
  pool_id?: string;
  name?: string;
  pool_type?: string;
  description?: string;
  symbols?: string[];
  weights?: Record<string, number>;
  version?: string;
  status?: "active" | "inactive" | "deleted";
  current_snapshot_id?: string;
  metadata_version?: number;
  member_count?: number;
  snapshot?: StockPoolSnapshot;
  provenance?: Record<string, unknown>;
  created_at?: string;
  updated_at?: string;
}

export interface IndexPoolCatalogItem {
  index_symbol: string;
  name: string;
  family: string;
  latest_snapshot_date: string | null;
  member_count: number;
  source: "tushare";
  dataset_contract: string;
  completeness_hash: string | null;
  verified_at: string | null;
  readiness: "current" | "stale" | "waiting_for_data" | "failed";
  selectable: boolean;
}

export interface StockPoolMaterializationRun {
  run_id: string;
  pool_id: string;
  requested_as_of: string;
  effective_trade_date?: string | null;
  status: "queued" | "running" | "succeeded" | "waiting_for_data" | "failed" | "cancelled";
  attempt_count: number;
  producer_id: string;
  producer_version: string;
  member_count?: number | null;
  error_code?: string | null;
  error_message?: string | null;
  snapshot_id?: string | null;
  created_at: string;
  started_at?: string | null;
  finished_at?: string | null;
  input_manifest?: Record<string, unknown>;
}

export interface StockPoolReadiness {
  schema_version: "stock-pool-readiness.v1";
  pool_id: string;
  state: "current" | "stale" | "waiting_for_data" | "failed" | "paused";
  current_snapshot_id?: string | null;
  latest_run_id?: string | null;
  latest_run_status?: string | null;
  message?: string | null;
  source_snapshot_date?: string | null;
  current_snapshot_date?: string | null;
  updated_at?: string | null;
}

export interface StockPoolSnapshotDiff {
  schema_version: "stock-pool-snapshot-diff.v1";
  pool_id: string;
  from_snapshot_id: string;
  to_snapshot_id: string;
  added: Array<{ symbol: string; weight?: string | null }>;
  removed: Array<{ symbol: string; weight?: string | null }>;
  weight_changed: Array<{ symbol: string; from_weight?: string | null; to_weight?: string | null }>;
  retained_count: number;
}

export interface StockPoolProducerDefinition {
  definition_id: string;
  pool_id: string;
  producer_kind: "index" | "dynamic";
  schema_version: string;
  version: number;
  status: "draft" | "active" | "paused";
  definition: Record<string, unknown>;
  schedule: Record<string, unknown>;
  definition_fingerprint: string;
}

export interface DynamicStockPoolRule {
  schema_version: "dynamic-stock-pool-rule.v1";
  base_universe: { kind: "security_master" } | { kind: "stock_pool_snapshot"; snapshot_id: string };
  filters: Array<{ field: string; operator: "eq" | "ne" | "in" | "not_in" | "gt" | "gte" | "lt" | "lte"; value: string | number | boolean | Array<string | number | boolean> }>;
  ranking: { field: string; direction: "asc" | "desc" } | null;
  top_n: number;
  missing_policy: "exclude";
  weight_mode: "unweighted" | "equal_weight";
  cadence: "manual" | "daily" | "weekly" | "monthly";
}

export interface DynamicStockPoolPreview {
  schema_version: "dynamic-stock-pool-preview.v1";
  authoritative: false;
  requested_as_of: string;
  effective_trade_date: string;
  members: Array<{ symbol: string; weight?: string | null }>;
  member_count: number;
  rule_fingerprint: string;
  input_manifest: Record<string, unknown>;
}

export interface StockPoolSnapshot {
  snapshot_id: string;
  pool_id: string;
  version_number: number;
  membership_fingerprint: string;
  snapshot_fingerprint: string;
  definition: Record<string, unknown>;
  provenance: Record<string, unknown>;
  effective_trade_date?: string | null;
  weight_mode: "weighted" | "unweighted";
  weight_sum?: string | null;
  member_count: number;
  members?: StockPoolMember[];
  created_at: string;
}

export interface StockPoolMember {
  symbol: string;
  name?: string | null;
  weight: string | null;
}

export interface PaperOrder {
  order_id?: string;
  symbol?: string;
  side?: "buy" | "sell";
  quantity?: number;
  price?: number;
  status?: "filled" | "blocked";
  blocked_reason?: string;
  trade_date?: string;
  fees?: number;
  tax?: number;
  cash_delta?: number;
  pool_id?: string;
  stock_pool_snapshot_id?: string;
  risk_evaluation_json?: Record<string, unknown>;
  decision_provenance_json?: Record<string, unknown>;
  events_json?: Array<Record<string, unknown>>;
  fill?: Record<string, unknown> | null;
}

export interface PaperLedgerEntry {
  entry_id?: string;
  entry_type?: string;
  fill_id?: string;
  trade_date?: string;
  symbol?: string;
  side?: "buy" | "sell";
  quantity?: number;
  price?: number;
  amount?: number;
  fees?: number;
  cash_delta?: number;
  realized_pnl?: number;
  created_at?: string;
}

export interface PaperSnapshot {
  snapshot_id: string;
  trade_date: string;
  cash: number;
  market_value: number;
  equity: number;
  realized_pnl: number;
  unrealized_pnl: number;
  daily_pnl: number;
  daily_return?: number | null;
  positions_json: Array<Record<string, unknown>>;
  snapshot_fingerprint: string;
}

export interface PaperControls {
  kill_switch_engaged: boolean;
  kill_switch_reason?: string | null;
  max_order_notional?: number | null;
  version: number;
  updated_at?: string;
}

export interface OperationsStatus {
  schema_version: "operations.v1";
  usage?: OperationsReceiptUsage;
  services: Record<string, string>;
  database: {
    engine: "postgresql";
    status: string;
    name: string;
    server_version: string;
    size_bytes: number;
    table_count: number;
    estimated_rows: number;
    domain_counts: Array<{ resource: string; count: number }>;
    migration: { single_domain_store: string; legacy_sqlite_runtime: boolean };
  };
  cache: {
    kind: "postgresql_market_data";
    status: string;
    row_count: number;
    redis: "not_used";
    groups: Array<Record<string, string | number | null>>;
  };
  sources: {
    provider: "tushare";
    credential_metadata: Array<Record<string, string | number>>;
    configuration_scope: "phase_39";
    legacy_providers: [];
    secrets_exposed: false;
  };
  models: {
    credential_metadata: Array<Record<string, string | number>>;
    profiles: number;
    bindings: number;
    secrets_exposed: false;
  };
  agents: {
    session_isolation?: { awaiting_ack: number; isolated: number; unverified: number };
    status_groups: Array<Record<string, string | number>>;
    recent_runs: OperationsRun[];
  };
  graphs: {
    projection: "normalized_agent_runs";
    recent_runs: OperationsRun[];
    raw_dsh_events: false;
  };
  access: {
    principal_groups: Array<Record<string, string | number>>;
    agent_audit: OperationsAudit[];
    operations_audit: OperationsAudit[];
  };
  budget: OperationsBudget;
  runtime: {
    schema_version: "runtime-operations.v1";
    runtime: Record<string, string>;
    sessions: {
      active: number;
      active_prompts: number;
      status_counts: Record<string, number>;
    };
    usage: OperationsUsage;
    raw_dsh_events: false;
  };
  observability: { workflow_trace: string; audit: string; raw_dsh_events: false };
}

export interface OperationsRun {
  run_id: string;
  role_id: string;
  role_version: string;
  status: string;
  trace_id: string;
  session_id: string;
  parent_run_id?: string | null;
  created_at: string;
  updated_at: string;
}

export interface OperationsAudit {
  audit_id: string;
  actor_principal: string;
  action: string;
  outcome: string;
  resource_type?: string | null;
  resource_id?: string | null;
  detail_json?: Record<string, unknown>;
  created_at: string;
}

export interface OperationsReceiptUsage {
  schema_version: "operations-usage.v1";
  scope: "persisted_continuation_requests";
  source: "backend_validated_request_receipts";
  completeness: "partial";
  request_count: number;
  known_requests: number;
  unknown_requests: number;
  invalid_requests: number;
  known_totals: {
    input_tokens: number;
    cache_read_tokens: number;
    output_tokens: number;
    provider_attempts: number;
    total_tokens: number;
  };
  uncovered_sources: string[];
  truncated: boolean;
}

export interface OperationsUsage {
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  reasoning_tokens: number;
  model_calls: number;
  total_tokens: number;
  scope: "adapter_process_lifetime";
  source: string;
}

export interface OperationsBudget {
  policy_id: "product-agent";
  enabled: boolean;
  alert_total_tokens: number;
  alert_requests: number;
  version: number;
  updated_by: string;
  updated_at: string;
}

export interface OperationsBudgetUpdate {
  enabled: boolean;
  alert_total_tokens: number;
  alert_requests: number;
  expected_version: number;
  idempotency_key: string;
}

export interface PluginCatalogItem {
  id: string;
  display_name: string;
  description: string;
  publisher: string;
  packages: Array<{ name: string; version: string }>;
  qualified_version?: string | null;
  upstream_latest_observed?: string | null;
  qualification_state: "AVAILABLE" | "QUALIFIED" | "BLOCKED" | "REJECTED" | "DEPRECATED";
  qualification_reason: string;
  qualification_checks: Record<string, boolean | string>;
  evidence_refs: string[];
  compatibility: Record<string, string>;
  risk: { level: "LOW" | "MEDIUM" | "HIGH" | "PROHIBITED"; reasons: string[] };
  capabilities: string[];
  tools: string[];
  allowed_agents: string[];
  denied_agents: string[];
  desired_agents: string[];
  desired_enabled: boolean;
  active: boolean;
  credential_required: boolean;
  credential_configured: boolean;
}

export interface PluginChangeRequest {
  request_id: string;
  request_kind: string;
  plugin_id: string;
  requested_version?: string | null;
  status: string;
  deployment_state: string;
  actor_principal: string;
  reason: string;
  old_policy_version: number;
  new_policy_version: number;
  desired_policy_hash: string;
  target_composition_hash?: string | null;
  bounded_result?: string | null;
  created_at: string;
  updated_at: string;
}

export interface PluginCenter {
  schema_version: "plugin-center.v1";
  runtime_baseline: Record<string, string>;
  policy: { version: number; enabled_plugin_ids: string[]; agent_assignments: Record<string, string[]>; updated_by: string; updated_at: string };
  counts: Record<string, number>;
  plugins: PluginCatalogItem[];
  requests: PluginChangeRequest[];
  audit: Array<Record<string, unknown>>;
  boundaries: { online_install: false; runtime_mutation: false; secrets_exposed: false };
  runtime: { status: string; release_id?: string | null; sdk?: string; runtime_bin?: string; active_profile?: string; active_composition_hash?: string; active_plugin_ids: string[]; desired_matches_active_plugins: boolean };
  projection_status: "ready" | "partial";
}

export interface PluginDetail {
  schema_version: "plugin-center-detail.v1";
  plugin: PluginCatalogItem;
  plugins: PluginCatalogItem[];
  recent_requests: PluginChangeRequest[];
  runtime: PluginCenter["runtime"];
  projection_status: "ready" | "partial";
}

export interface MarketInterfaceEvidence {
  status: "observed" | "empty" | "passed" | "denied" | "rate_limited" | "unavailable" | "unknown";
  checked_at: string | null;
  source: "connection_test" | "sync" | "access_log" | null;
}

export interface MarketAssetStatus {
  schema_version: "market-assets.v1";
  checked_at: string;
  stock_basic: {
    total: number;
    listed: number;
    paused: number;
    delisted: number;
    quarantined: number;
    last_sync_at: string | null;
  };
  fund_basic?: {
    total: number;
    listed: number;
    otc: number;
    etf: number;
    lof: number;
    issuing: number;
    delisted: number;
    last_sync_at: string | null;
  };
  historical_probe?: {
    endpoint: "daily";
    status: "passed";
    checked_at: string;
    source: "access_log";
    row_count: null;
    credential_binding: "unverified" | "historical";
  } | null;
  interfaces: Array<MarketInterfaceEvidence & {
    endpoint: string;
    row_count: number | null;
    credential_binding: "current" | "historical" | "unverified";
  }>;
  recent_syncs: Array<{
    kind: "stock_basic" | "fund_basic" | "daily" | "market_session";
    status: string;
    updated_at: string;
    received: number;
    imported: number;
    quarantined: number;
    error_code: string | null;
  }>;
}

export interface MarketDataCapabilities {
  asset_status?: MarketAssetStatus;
  schema_version: "market-data-capabilities.v1";
  answer_guidance?: string;
  index_uses?: Array<{ purpose: string; symbols: string[] }>;
  provider: "tushare";
  provider_access_checked: false;
  coverage_completeness_claimed: false;
  datasets: Array<{
    id: string;
    capability_id: string;
    asset_type: "stock" | "index" | "fund" | "industry" | "macro" | "series";
    label: string;
    endpoint: string;
    market: string;
    modes: Array<"trade_date" | "series" | "as_of" | "breadth">;
    source_kind?: "tushare" | "embedded_official";
    scope_type?: "qualified_sample" | "bounded" | "general";
    scope_version?: string;
    qualification_window?: { start_date: string; end_date: string };
    qualification_periods?: Record<string, string[]>;
    max_calendar_days?: number;
    max_verified_sessions?: number;
    preparation_symbols?: string[];
    symbols?: string[];
    fields: string[];
    units: Record<string, string>;
    read_tool: string;
    backtest_use: "bars" | "declared_fields" | "benchmark" | "not_eligible";
    observed_coverage: {
      date_field: "trade_date" | "announcement_date" | "nav_date" | "report_period" | "request_range";
      cached_series?: Array<{ endpoint: string; snapshot_count: number }>;
      windows: Array<{ symbol?: string; start_date: string; end_date: string }>;
    };
    research_contract?: {
      date_range: "inclusive_trade_dates";
      pagination: { default_limit: number; max_limit: number; max_offset: number };
      version: {
        parameter: "data_version";
        format: "sha256";
        required_after_first_page: true;
        scope: string[];
        on_mismatch: "version_changed";
      };
      publication: {
        applies_to: Array<"preparation" | "unsealed_read">;
        timezone: "Asia/Shanghai";
        earliest_scheduled_time: string;
        wait_for_configured_schedule: true;
        allow_verified_closed_session: boolean;
      };
    };
    availability: {
      credential?: { status: "missing" | "configured" | "unavailable" | "not_required" };
      provider_access: MarketInterfaceEvidence | { status: "not_required"; checked_at: null; source: null };
      persisted_coverage: {
        status: "bounds_observed" | "snapshots_observed" | "no_rows_observed";
        checked_at: string;
        source: "byq_database_snapshot";
      };
      generic_preparation: {
        status: "bounded_scope_registered" | "not_registered";
        checked_at: string;
        source: "byq_capability_registry";
      };
      backtest_eligibility: {
        status: "requires_approved_strategy" | "not_eligible";
        checked_at: null;
        source: null;
      };
    };
  }>;
}

export interface DataCenterStatus {
  schema_version: "data-center.v3";
  migration: string;
  provider: "tushare";
  provider_budget: {
    schema_version: "provider-budget.v1";
    profile: string;
    official_calls_per_minute: number;
    configured_points?: number;
    official_calls_per_api_per_day: number | null;
    official_calls_per_day?: number | null;
    calls_today?: Record<string, number>;
    telemetry_unavailable?: boolean;
    interfaces?: Array<MarketInterfaceEvidence & { endpoint: string; row_count: number | null }>;
    daily_rows_per_call: number;
    configured_request_interval_seconds: number;
    actual_credential_tier_detected: false;
  };
  legacy_providers: [];
  quality: string;
  source: {
    configured: boolean;
    effective_source: "credential_store" | "environment" | "ambiguous" | "none";
    credentials: DataSourceCredential[];
    encryption: { configured: boolean; status: string; envelope_version?: string };
    secrets_exposed: false;
    can_manage: boolean;
  };
  jobs: DataSyncJob[];
  data_demands: DataDemand[];
  data_tasks: DataTask[];
  security_master_jobs: SecurityMasterSyncJob[];
  security_master: SecurityMasterStatus;
  coverage: DataCoverageAudit;
  automation: MarketSyncAutomation;
  index_catalog: {
    schema_version: "index-catalogue.v1";
    indices: IndexPoolCatalogItem[];
    total: number;
    available_total: number;
  };
}

export interface DataTask {
  schema_version: "data-task.v1";
  task_id: string;
  kind: "data_demand" | "manual_sync" | "security_master" | "ml_preparation";
  purpose: string;
  title: string;
  status: string;
  stage: string;
  progress: { completed: number; total: number; percent: number; unit: string };
  rows: number;
  safe_error?: string | null;
  reference: { kind: string; id: string };
  created_at: string;
  updated_at: string;
}

export interface DataDemand {
  schema_version: "data-demand.v1";
  demand_id: string;
  purpose: "research" | "backtest" | "machine_learning";
  status: "queued" | "syncing" | "ready" | "partial" | "failed";
  scope: {
    kind?: "index_snapshot";
    index_symbol?: string;
    requested_as_of?: string;
    historical_series?: false;
    stock_pool_snapshot_id?: string;
    pool_id?: string;
    symbol_count?: number;
    start_date: string;
    end_date: string;
    partition_count?: number;
    datasets: string[];
  };
  progress: {
    partition_count: number;
    ready_partitions: number;
    missing_items?: number;
    session_jobs?: Record<string, number>;
    completed_units?: number;
    total_units?: number;
    percent?: number;
    unit?: string;
    stage?: string;
  };
  requested_by: string;
  notification: string;
  created_at: string;
  updated_at: string;
  completed_at?: string | null;
}

export interface MarketSyncAutomationConfig {
  enabled: boolean;
  schedule_time: string;
  timezone: "Asia/Shanghai";
  catchup_days: number;
  security_master_enabled: boolean;
  datasets: Array<
    "trade_calendar" | "stock_daily" | "trading_status" | "price_limits"
    | "adjustment_factors" | "corporate_actions" | "daily_basic"
    | "index_daily" | "index_weights" | "declared_financial_indicators"
  >;
  version: number;
  updated_by: string;
  updated_at: string;
}

export interface MarketSessionSyncJob {
  job_id: string;
  trade_date: string;
  status: "queued" | "running" | "completed" | "failed";
  attempts: number;
  max_attempts: number;
  rows_received: number;
  rows_inserted: number;
  rows_kept: number;
  error_code?: string | null;
  error_message?: string | null;
  scheduled_by: string;
  created_at: string;
  completed_at?: string | null;
}

export interface MarketSyncAutomation {
  schema_version: "market-sync-automation.v1";
  config: MarketSyncAutomationConfig;
  worker: {
    healthy: boolean;
    heartbeat_at?: string | null;
    last_scheduler_check_at?: string | null;
    last_calendar_refresh_at?: string | null;
    last_job_id?: string | null;
    last_scheduled_date?: string | null;
    last_error?: string | null;
  };
  latest_calendar_open_date?: string | null;
  latest_complete_session?: {
    trade_date: string;
    row_count: number;
    dataset_sha256: string;
    verified_at: string;
  } | null;
  next_run_at: string;
  jobs: MarketSessionSyncJob[];
  run_requests: Array<Record<string, unknown>>;
  index_catalog_sync_runs: Array<Record<string, unknown>>;
}

export interface SecurityMasterSnapshot {
  snapshot_id: string;
  provider: "tushare";
  endpoint: "stock_basic";
  dataset_id: string;
  request_fingerprint: string;
  statuses: Array<"L" | "P" | "D">;
  row_count: number;
  quarantined_count: number;
  retrieved_at: string;
  created_at: string;
}

export interface SecurityMasterStatus {
  schema_version: "security-master.v1";
  quality: "empty" | "ready";
  latest_snapshot: SecurityMasterSnapshot | null;
  total: number;
  status_counts: Record<"L" | "P" | "D", number>;
  exchange_counts: Record<"SSE" | "SZSE" | "BSE", number>;
}

export interface SecurityMasterSyncJob {
  job_id: string;
  provider: "tushare";
  statuses: Array<"L" | "P" | "D">;
  status: "queued" | "running" | "completed" | "failed";
  progress: number;
  records_received: number;
  records_imported: number;
  records_quarantined: number;
  snapshot_id?: string | null;
  dataset_id?: string | null;
  error_code?: string | null;
  error_message?: string | null;
  requested_by: string;
  created_at: string;
  started_at?: string | null;
  completed_at?: string | null;
  updated_at: string;
}

export interface SecurityRecord {
  symbol: string;
  local_symbol: string;
  name: string;
  area?: string | null;
  industry?: string | null;
  market?: string | null;
  exchange: "SSE" | "SZSE" | "BSE";
  list_status: "L" | "P" | "D";
  list_date: string;
  delist_date?: string | null;
  is_hs?: string | null;
  asset_type: "stock";
}

export interface SecurityCataloguePage {
  securities: SecurityRecord[];
  total: number;
  limit: number;
  offset: number;
  snapshot: SecurityMasterSnapshot | null;
}

export interface DataSourceCredential extends ModelCredential {
  purpose: "tushare_token";
  scope: "system";
}

export interface DataSyncSymbolResult {
  symbol: string;
  status: "completed" | "failed";
  rows_received?: number;
  rows_inserted?: number;
  rows_kept?: number;
  date_min?: string | null;
  date_max?: string | null;
  error_code?: string;
  message?: string;
}

export interface DataSyncJob {
  job_id: string;
  provider: "tushare";
  mode: "range" | "incremental";
  symbols: string[];
  symbol_count: number;
  symbols_truncated: boolean;
  selection: Record<string, unknown>;
  start_date: string;
  end_date: string;
  status: "queued" | "running" | "completed" | "partial" | "failed";
  progress: number;
  rows_received: number;
  rows_inserted: number;
  rows_kept: number;
  symbol_results: DataSyncSymbolResult[];
  result_count: number;
  results_truncated: boolean;
  error_code?: string | null;
  error_message?: string | null;
  requested_by: string;
  created_at: string;
  started_at?: string | null;
  completed_at?: string | null;
  updated_at: string;
}

export interface DataCoverageAudit {
  checked_at: string;
  provider: "tushare";
  scope: "persisted_observations";
  quality: "empty" | "observed" | "issues";
  completeness_claimed: false;
  row_count: number;
  symbol_count: number;
  date_min?: string | null;
  date_max?: string | null;
  source_issues: number;
  ohlc_issues: number;
  groups: Array<Record<string, string | number | null>>;
  symbols: Array<{ symbol: string; row_count: number; date_min: string; date_max: string }>;
}

export interface DataReadinessResult {
  schema_version: "data-readiness-product.v1";
  verdict: "usable" | "limited" | "unavailable";
  scope: { symbol_count: number; symbols: string[]; start_date: string; end_date: string; use_case: "research" | "backtest" };
  summary: { required_sessions: number; ready_items: number; missing_items: number; calendar_complete: boolean };
  datasets: Array<{ label: string; state: "missing"; missing_count: number }>;
  issues: Array<{ symbol?: string; trade_date?: string; label: string; impact: string; recommended_action: string }>;
  issues_truncated: boolean;
  checked_against: "persisted_byq";
}
