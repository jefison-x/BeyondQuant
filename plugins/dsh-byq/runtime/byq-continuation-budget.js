// ADR-0090: one fresh task-ready background request. Durable business
// permission and settlement stay in Backend; this hook fences DSH tool
// dispatch only. Provider HTTP requests are bounded by Runtime Adapter's
// request-scoped proxy, not by a persisted token balance.
import { closeSync, fsyncSync, mkdirSync, openSync, writeSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { dirname } from 'node:path';

export const PROFILE_LIMITS = Object.freeze({
  max_provider_calls: 16,
  max_attempts: 16,
  max_concurrent: 1,
  max_input_bytes: 262144,
  max_total_input_bytes: 4194304,
  max_output_tokens: 8192,
  max_total_output_tokens: 131072,
  max_tool_payload_bytes: 131072,
  max_total_tool_payload_bytes: 1048576,
  max_tool_calls: 16,
  deadline_ms: 180000,
});

export const ALLOWED_TOOL_NAMES = Object.freeze([
  'mcp__byq__byq_research_get',
  'mcp__byq__byq_backtest_task_get',
  'mcp__byq__byq_agent_run_start',
  'mcp__byq__byq_agent_authorize',
  'mcp__byq__byq_agent_audit',
]);

const PROFILE_ID = 'task-ready-read.v1';
const PROFILE_VERSION = 1;
const JOURNAL_SCHEMA = 'continuation-tool-guard.v1';
const TOOL_LIMIT = PROFILE_LIMITS.max_tool_calls;
const MAX_JOURNAL_BYTES = 128 * 1024;
const ALLOWED = new Set(ALLOWED_TOOL_NAMES);

// ADR-0106 ordinary Product count-only guard. This is an explicit, closed
// profile: a missing continuation reservationId never relaxes the strict
// continuation guard above; count-only is selected only by `guardMode`.
export const PRODUCT_TURN_LIMITS = Object.freeze({
  max_provider_calls: 16,
  max_attempts: 16,
  max_concurrent: 1,
  max_input_bytes: 262144,
  max_total_input_bytes: 4194304,
  max_output_tokens: 8192,
  max_total_output_tokens: 131072,
  max_tool_payload_bytes: 131072,
  max_total_tool_payload_bytes: 1048576,
  max_tool_calls: 16,
  deadline_ms: 180000,
});
const PRODUCT_TURN_PROFILE_ID = 'product-turn.v1';
const PRODUCT_TURN_PROFILE_VERSION = 1;
const COUNT_ONLY_SCHEMA = 'product-turn-tool-guard.v1';
const COUNT_ONLY = 'count-only';
const PRODUCT_OPTIONS_SCHEMA = 'agent-execution-options.v1';
const PRODUCT_EXECUTION_PROFILE_ID = 'product-turn.v2';
const PRODUCT_EXECUTION_PROFILE_VERSION = 2;
const PRODUCT_EXECUTION_COMPOSITION_SHA256 =
  '10396c708651b24e3012df51e13cbb0e1eaf8178cda9547c91d682c189eacd45';
const PRODUCT_EXECUTION_GUARD_SCHEMA = 'product-turn-tool-guard.v2';
const PRODUCT_EXECUTION_GUARD = 'ordinary-options';
const TASK_READY_EXECUTION_PROFILE_ID = 'task-ready-read.v2';
const TASK_READY_EXECUTION_PROFILE_VERSION = 2;
const TASK_READY_OPTIONS_SCHEMA = 'agent-execution-options.v1';
const TASK_READY_UPSTREAM_BASE_URL = 'https://opencode.ai/zen/go/v1';
const TASK_READY_UPSTREAM_REQUEST_TARGET = '/chat/completions';
const OFFICIAL_TASK_READY_PROFILE_ID = 'task-ready-read.official-deepseek.v1';
// Domain tools are read-only; the three harness lifecycle tools preserve the
// existing F6 flow and do not grant additional domain actions.
const TASK_READY_DOMAIN_TOOLS = Object.freeze([
  'byq_backtest_task_get', 'byq_research_get',
]);
const TASK_READY_HARNESS_TOOLS = Object.freeze([
  'byq_agent_audit', 'byq_agent_authorize', 'byq_agent_run_start',
]);
const TASK_READY_GUARD = 'task-ready-options';
const TASK_READY_GUARD_SCHEMA = 'task-ready-tool-guard.v2';
const TASK_READY_OPTION_NUMERIC_FIELDS = Object.freeze([
  'max_provider_calls', 'max_provider_attempts', 'max_tool_calls',
  'max_concurrent_provider_calls', 'max_input_bytes_per_call', 'max_input_bytes_total',
  'max_output_tokens_per_call', 'max_output_tokens_total',
  'max_tool_payload_bytes_per_call', 'max_tool_payload_bytes_total',
  'max_continuations', 'max_runtime_seconds', 'max_no_progress_seconds',
  'max_child_runtime_seconds', 'max_child_no_progress_seconds',
]);
const PRODUCT_OPTION_NUMERIC_FIELDS = Object.freeze([
  'max_provider_calls', 'max_provider_attempts', 'max_tool_calls',
  'max_concurrent_provider_calls', 'max_input_bytes_per_call', 'max_input_bytes_total',
  'max_output_tokens_per_call', 'max_output_tokens_total',
  'max_tool_payload_bytes_per_call', 'max_tool_payload_bytes_total',
  'max_continuations', 'max_runtime_seconds', 'max_no_progress_seconds',
  'max_child_runtime_seconds', 'max_child_no_progress_seconds',
]);
const PRODUCT_EXECUTION_LIMIT_MAP = Object.freeze({
  max_provider_calls: 'max_provider_calls',
  max_provider_attempts: 'max_attempts',
  max_concurrent_provider_calls: 'max_concurrent',
  max_input_bytes_per_call: 'max_input_bytes',
  max_input_bytes_total: 'max_total_input_bytes',
  max_output_tokens_per_call: 'max_output_tokens',
  max_output_tokens_total: 'max_total_output_tokens',
  max_tool_payload_bytes_per_call: 'max_tool_payload_bytes',
  max_tool_payload_bytes_total: 'max_total_tool_payload_bytes',
  max_tool_calls: 'max_tool_calls',
  max_runtime_seconds: 'max_runtime_seconds',
});

function isRecord(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function canonicalJson(value) {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  if (isRecord(value)) {
    return `{${Object.keys(value).sort().map(key =>
      `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(',')}}`;
  }
  return JSON.stringify(value);
}

function canonicalSha256(value) {
  return createHash('sha256').update(canonicalJson(value), 'utf8').digest('hex');
}

function validTaskReadyProfile(profile) {
  const profileFields = [
    'allowed_domain_tools', 'allowed_harness_tools', 'model', 'options',
    'options_revision', 'options_schema_version', 'profile_id', 'profile_sha256',
    'profile_version', 'provider', 'upstream_base_url', 'upstream_request_target',
  ].sort().join(',');
  if (!isRecord(profile)) return false;
  const official = profile.profile_id === OFFICIAL_TASK_READY_PROFILE_ID;
  const routeValid = official
    ? profile.profile_version === 1
      && profile.provider === 'deepseek-official' && profile.model === 'deepseek-flash'
      && profile.upstream_base_url === 'https://api.deepseek.com/anthropic'
      && profile.upstream_request_target === '/v1/messages'
    : profile.profile_id === TASK_READY_EXECUTION_PROFILE_ID
      && profile.profile_version === TASK_READY_EXECUTION_PROFILE_VERSION
      && profile.provider === 'opencode-go-chat' && profile.model === 'deepseek-v4.1-flash'
      && profile.upstream_base_url === TASK_READY_UPSTREAM_BASE_URL
      && profile.upstream_request_target === TASK_READY_UPSTREAM_REQUEST_TARGET;
  if (Object.keys(profile).sort().join(',') !== profileFields || !routeValid
      || profile.options_schema_version !== TASK_READY_OPTIONS_SCHEMA
      || !Number.isSafeInteger(profile.options_revision) || profile.options_revision < 0
      || !Array.isArray(profile.allowed_domain_tools)
      || JSON.stringify(profile.allowed_domain_tools) !== JSON.stringify(TASK_READY_DOMAIN_TOOLS)
      || !Array.isArray(profile.allowed_harness_tools)
      || JSON.stringify(profile.allowed_harness_tools) !== JSON.stringify(TASK_READY_HARNESS_TOOLS)
      || typeof profile.profile_sha256 !== 'string'
      || !/^[a-f0-9]{64}$/.test(profile.profile_sha256)
      || !isRecord(profile.options)) return false;
  const expectedOptions = [...TASK_READY_OPTION_NUMERIC_FIELDS, 'auto_continue'].sort().join(',');
  if (Object.keys(profile.options).sort().join(',') !== expectedOptions
      || typeof profile.options.auto_continue !== 'boolean'
      || TASK_READY_OPTION_NUMERIC_FIELDS.some(name => {
        const value = profile.options[name];
        return value !== null && (!Number.isSafeInteger(value) || value < 1);
      })) return false;
  const binding = { ...profile };
  delete binding.profile_sha256;
  return profile.profile_sha256 === canonicalSha256(binding);
}

function validTaskReadyLimits(value, options) {
  const expected = productOptionsLimits(options);
  return isRecord(value)
    && Object.keys(value).sort().join(',') === Object.keys(expected).sort().join(',')
    && Object.entries(expected).every(([name, limit]) => value[name] === limit
      && (limit === null || (Number.isSafeInteger(value[name]) && value[name] > 0)));
}

function validTaskReadyConfig(config) {
  return Object.keys(config).sort().join(',')
      === 'executionProfile,guardMode,idempotencyKey,journalPath,requestLimits,rootRunId,sourceFactSha256'
    && config.guardMode === TASK_READY_GUARD
    && typeof config.journalPath === 'string' && config.journalPath.startsWith('/')
    && typeof config.rootRunId === 'string' && config.rootRunId.length === 32
    && /^[a-f0-9]{32}$/.test(config.rootRunId)
    && typeof config.idempotencyKey === 'string'
    && config.idempotencyKey.length === 'task-ready-event:'.length + 64
    && /^task-ready-event:[a-f0-9]{64}$/.test(config.idempotencyKey)
    && typeof config.sourceFactSha256 === 'string'
    && config.sourceFactSha256.length === 64
    && /^[a-f0-9]{64}$/.test(config.sourceFactSha256)
    && validTaskReadyProfile(config.executionProfile)
    && validTaskReadyLimits(config.requestLimits, config.executionProfile.options);
}

function sameClosedLimits(value, expected = PROFILE_LIMITS) {
  if (!isRecord(value) || Object.keys(value).length !== Object.keys(expected).length) return false;
  return Object.entries(expected).every(([name, limit]) =>
    Number.isSafeInteger(value[name]) && value[name] === limit);
}

function productOptionsLimits(options) {
  const limits = {
    max_provider_calls: null, max_attempts: null, max_concurrent: null,
    max_input_bytes: null, max_total_input_bytes: null, max_output_tokens: null,
    max_total_output_tokens: null, max_tool_payload_bytes: null,
    max_total_tool_payload_bytes: null, max_tool_calls: null, max_runtime_seconds: null,
  };
  for (const [option, limit] of Object.entries(PRODUCT_EXECUTION_LIMIT_MAP)) {
    limits[limit] = options[option];
  }
  return limits;
}

function validProductExecutionProfile(profile) {
  const official = isRecord(profile)
    && profile.profile_id === 'product-turn.deepseek-official.v1';
  const fields = [
    'composition_source_sha256', 'model', 'options', 'options_revision',
    'options_schema_version', 'profile_id', 'profile_sha256', 'profile_version',
    'provider', 'upstream_base_url', 'upstream_request_target',
    ...(official ? [
      'options_sha256', 'owner_principal', 'session_id', 'trace_id',
      'root_run_id', 'runtime_boot_id', 'runtime_generation',
    ] : []),
  ].sort().join(',');
  if (!isRecord(profile)
      || Object.keys(profile).sort().join(',') !== fields
      || (!official && profile.profile_id !== PRODUCT_EXECUTION_PROFILE_ID)
      || profile.profile_version !== (official ? 1 : PRODUCT_EXECUTION_PROFILE_VERSION)
      || profile.composition_source_sha256 !== PRODUCT_EXECUTION_COMPOSITION_SHA256
      || profile.options_schema_version !== PRODUCT_OPTIONS_SCHEMA
      || !isRecord(profile.options)
      || !Number.isSafeInteger(profile.options_revision) || profile.options_revision < 0
      || !/^[a-f0-9]{64}$/.test(profile.profile_sha256)
      || (official
        ? (profile.provider !== 'deepseek-official'
          || profile.model !== 'deepseek-flash'
          || profile.upstream_base_url !== 'https://api.deepseek.com/anthropic'
          || profile.upstream_request_target !== '/v1/messages'
          || !/^[a-f0-9]{64}$/.test(profile.options_sha256)
          || profile.options_sha256 !== canonicalSha256(profile.options)
          || typeof profile.owner_principal !== 'string' || !profile.owner_principal.trim()
          || Array.from(profile.owner_principal).length > 256
          || /[\u0000-\u001f\u007f-\u009f]/u.test(profile.owner_principal)
          || Array.from(profile.owner_principal).some(char => {
            const point = char.codePointAt(0);
            return point >= 0xd800 && point <= 0xdfff;
          })
          || typeof profile.session_id !== 'string'
          || !/^[A-Za-z0-9_.:-]{1,128}$/.test(profile.session_id)
          || typeof profile.trace_id !== 'string'
          || !/^[A-Za-z0-9_.:-]{1,128}$/.test(profile.trace_id)
          || typeof profile.root_run_id !== 'string'
          || !/^[a-f0-9]{32}$/.test(profile.root_run_id)
          || typeof profile.runtime_boot_id !== 'string'
          || !/^[a-f0-9]{32}$/.test(profile.runtime_boot_id)
          || typeof profile.runtime_generation !== 'string'
          || !/^generation-[a-f0-9]{32}$/.test(profile.runtime_generation))
        : (profile.provider !== 'opencode-go-chat'
          || profile.model !== 'deepseek-v4.1-flash'
          || profile.upstream_base_url !== 'https://opencode.ai/zen/go/v1'
          || profile.upstream_request_target !== '/chat/completions'))
      ) return false;
  const expectedFields = [...PRODUCT_OPTION_NUMERIC_FIELDS, 'auto_continue'].sort();
  if (Object.keys(profile.options).sort().join(',') !== expectedFields.join(',')
      || typeof profile.options.auto_continue !== 'boolean') return false;
  if (PRODUCT_OPTION_NUMERIC_FIELDS.some(name => {
    const value = profile.options[name];
    return value !== null && (!Number.isSafeInteger(value) || value < 1);
  })) return false;
  if (official) {
    const binding = { ...profile };
    delete binding.profile_sha256;
    if (canonicalSha256(binding) !== profile.profile_sha256) return false;
  }
  return true;
}

function validProductExecutionLimits(value, options) {
  const expected = productOptionsLimits(options);
  return isRecord(value)
    && Object.keys(value).sort().join(',') === Object.keys(expected).sort().join(',')
    && Object.entries(expected).every(([name, limit]) => value[name] === limit);
}

function validateConfig(config) {
  if (!isRecord(config)) throw new Error('BYQ_CONTINUATION_GUARD_INVALID');
  if (config.guardMode === TASK_READY_GUARD) {
    if (!validTaskReadyConfig(config)) throw new Error('BYQ_TASK_READY_GUARD_INVALID');
    return;
  }
  if (config.guardMode === PRODUCT_EXECUTION_GUARD) {
    if (Object.keys(config).sort().join(',') !== 'executionProfile,guardMode,journalPath,requestLimits'
        || typeof config.journalPath !== 'string' || !config.journalPath.startsWith('/')
        || !validProductExecutionProfile(config.executionProfile)
        || !validProductExecutionLimits(config.requestLimits, config.executionProfile.options)) {
      throw new Error('BYQ_PRODUCT_EXECUTION_GUARD_INVALID');
    }
    return;
  }
  if (config.guardMode === COUNT_ONLY) {
    // ADR-0106 count-only: explicit product-turn.v1 identity/limits, no
    // reservationId. A missing reservationId is not a downgrade signal.
    if (Object.keys(config).sort().join(',')
        !== 'deadlineEpochMs,executionProfile,guardMode,journalPath,requestLimits'
        || 'reservationId' in config
        || typeof config.journalPath !== 'string' || !config.journalPath.startsWith('/')
        || !Number.isSafeInteger(config.deadlineEpochMs) || config.deadlineEpochMs <= 0
        || !isRecord(config.executionProfile)
        || Object.keys(config.executionProfile).sort().join(',') !== 'profile_id,profile_sha256,profile_version'
        || config.executionProfile.profile_id !== PRODUCT_TURN_PROFILE_ID
        || config.executionProfile.profile_version !== PRODUCT_TURN_PROFILE_VERSION
        || typeof config.executionProfile.profile_sha256 !== 'string'
        || !/^[a-f0-9]{64}$/.test(config.executionProfile.profile_sha256)
        || !sameClosedLimits(config.requestLimits, PRODUCT_TURN_LIMITS)) {
      throw new Error('BYQ_PRODUCT_TURN_GUARD_INVALID');
    }
    return;
  }
  if ('guardMode' in config
      || Object.keys(config).sort().join(',') !== 'deadlineEpochMs,executionProfile,journalPath,requestLimits,reservationId'
      || typeof config.journalPath !== 'string' || !config.journalPath.startsWith('/')
      || typeof config.reservationId !== 'string'
      || !/^continuation_[a-f0-9]{32}$/.test(config.reservationId)
      || !Number.isSafeInteger(config.deadlineEpochMs) || config.deadlineEpochMs <= 0
      || !isRecord(config.executionProfile)
      || Object.keys(config.executionProfile).sort().join(',') !== 'profile_id,profile_sha256,profile_version'
      || config.executionProfile.profile_id !== PROFILE_ID
      || config.executionProfile.profile_version !== PROFILE_VERSION
      || typeof config.executionProfile.profile_sha256 !== 'string'
      || !/^[a-f0-9]{64}$/.test(config.executionProfile.profile_sha256)
      || !sameClosedLimits(config.requestLimits)) {
    throw new Error('BYQ_CONTINUATION_GUARD_INVALID');
  }
}

function isCountOnly(config) {
  return config.guardMode === COUNT_ONLY;
}

function isProductExecution(config) {
  return config.guardMode === PRODUCT_EXECUTION_GUARD;
}

function isTaskReadyOptions(config) {
  return config.guardMode === TASK_READY_GUARD;
}

/** Pure pre-dispatch guard shared with focused offline tests. */
export function createToolGuard(config, append, cancelAgents = () => {}, now = () => Date.now()) {
  validateConfig(config);
  if (typeof append !== 'function' || typeof cancelAgents !== 'function' || typeof now !== 'function') {
    throw new Error('BYQ_CONTINUATION_GUARD_INVALID');
  }
  let calls = 0;
  let stopped = false;
  let blockedReason = null;
  const agents = new Set();
  const countOnly = isCountOnly(config);
  const productExecution = isProductExecution(config);
  const taskReadyOptions = isTaskReadyOptions(config);
  const identity = () => (taskReadyOptions
    ? { root_run_id: config.rootRunId, idempotency_key: config.idempotencyKey,
      source_fact_sha256: config.sourceFactSha256,
      profile_sha256: config.executionProfile.profile_sha256,
      options_revision: config.executionProfile.options_revision }
    : productExecution
    ? { options_revision: config.executionProfile.options_revision,
      profile_sha256: config.executionProfile.profile_sha256 }
    : countOnly ? {} : { reservation_id: config.reservationId });
  const toolLimit = taskReadyOptions ? config.requestLimits.max_tool_calls
    : productExecution ? config.executionProfile.options.max_tool_calls
    : countOnly ? config.requestLimits.max_tool_calls : TOOL_LIMIT;

  const cancel = () => {
    for (const agent of agents) {
      try { agent.cancel({ kind: 'hook', reason: 'byq-continuation-guard' }); } catch { /* already disposed */ }
    }
    try { cancelAgents(agents); } catch { /* caller cancellation is best effort */ }
  };
  const block = (reason, toolName) => {
    if (!stopped) {
      stopped = true;
      blockedReason = reason;
      try {
        append({ phase: 'blocked', ...identity(),
          blocked_reason: reason, tool_name: toolName });
      } catch { /* original block remains fail-closed */ }
      cancel();
    }
    return { kind: 'deny', reason: blockedReason };
  };

  return {
    beforeExecute(exec) {
      const toolName = typeof exec?.name === 'string' ? exec.name.slice(0, 192) : '';
      if (exec?.agent && typeof exec.agent.cancel === 'function') agents.add(exec.agent);
      if (stopped) return { kind: 'deny', reason: blockedReason };
      if (exec?.signal?.aborted) return block('BYQ_CONTINUATION_CANCELLED', toolName);
      // task-ready-options binds a nullable runtime option but does not create
      // a plugin deadline; Runtime/Runner enforcement is outside this slice.
      if (!productExecution && !taskReadyOptions && now() >= config.deadlineEpochMs) {
        return block('BYQ_CONTINUATION_DEADLINE_EXCEEDED', toolName);
      }
      if (!countOnly && !productExecution && !ALLOWED.has(toolName)) {
        return block('BYQ_CONTINUATION_TOOL_UNQUALIFIED', toolName);
      }
      if (toolLimit !== null && calls >= toolLimit) {
        return block(productExecution ? 'BYQ_PRODUCT_TOOL_LIMIT' : 'BYQ_CONTINUATION_TOOL_LIMIT', toolName);
      }
      const ordinal = calls + 1;
      try {
        // Durable intent precedes DSH dispatch. The plugin is inserted at the
        // root composition (untagged/global listener), so one in-memory count
        // covers root and child agents in this single owned process.
        append({ phase: 'tool', ...identity(),
          call: ordinal, tool_name: toolName });
      } catch {
        return block('BYQ_CONTINUATION_TOOL_STORAGE_FAILED', toolName);
      }
      calls = ordinal;
      return { kind: 'allow', call: ordinal };
    },
    get calls() { return calls; },
    get blockedReason() { return blockedReason; },
  };
}

function writeAll(fd, data) {
  let offset = 0;
  while (offset < data.length) {
    const written = writeSync(fd, data, offset, data.length - offset);
    if (written <= 0) throw new Error('short continuation tool journal write');
    offset += written;
  }
  fsyncSync(fd);
}

function appendJsonl(fd, row) {
  const line = Buffer.from(`${JSON.stringify(row)}\n`);
  if (line.length > MAX_JOURNAL_BYTES) throw new Error('continuation tool journal row is oversized');
  writeAll(fd, line);
}

export const name = 'byq-continuation-budget';
// ADR-0131. One guard is installed per signed root process. DSH owns the
// step policy, backoff, cancellation and retry. This hook may only veto it.
const RECOVERY_READS = new Set([
  'web_search', 'pdf_read',
  ...['market_daily', 'market_fund_research', 'market_index_daily', 'market_valuation',
      'market_fundamentals', 'market_industry_comparison', 'market_macro_releases', 'market_series',
      'market_session_context', 'market_data_capabilities', 'research_get', 'agent_context', 'agent_roles',
      'agent_approval_get', 'factor_job_get', 'backtest_task_get', 'ml_training_get']
    .map(name => 'mcp__byq__byq_' + name),
]);

// Control records are not business writes, but their completion must be
// confirmed before retrying a later model step. No control call is replayed.
const RECOVERY_CONTROL = new Set(['agent_run_start', 'agent_authorize', 'agent_audit']
  .map(name => 'mcp__byq__byq_' + name));

export function createRecoveryGuard() {
  const pending = new Map();
  let remaining = 3;
  return {
    beforeTool(name, callId) {
      if (RECOVERY_CONTROL.has(name)) {
        if (!callId || pending.has(callId)) remaining = 0;
        else pending.set(callId, name);
        return;
      }
      // A dispatch intent can precede a lost receipt. Once a write, delegation
      // or unclassified tool is possible, no later failure can reopen recovery.
      if (!RECOVERY_READS.has(name)) remaining = 0;
    },
    afterTool(name, callId, result, decision) {
      if (!RECOVERY_CONTROL.has(name)) return;
      if (pending.get(callId) !== name || result?.isError !== false
          || decision?.kind !== 'accept') remaining = 0;
      pending.delete(callId);
    },
    async recover({agent, provider, failure, retryPolicy, signal}, next) {
      if (failure.code !== 'INVALID_TOOL_ARGUMENTS') return next();
      const header = agent?.session?.header;
      if (!header || header.parentSession || header.origin || (header.delegationDepth ?? 0) !== 0
          || provider !== 'deepseek-official' || signal.aborted || pending.size || remaining === 0
          || retryPolicy?.mode !== 'normal' || retryPolicy.maxRetries !== 3
          || retryPolicy.retryableCodes?.length !== 1
          || retryPolicy.retryableCodes[0] !== 'INVALID_TOOL_ARGUMENTS') return;
      // Reserve before yielding. A cancellation cannot refund a scheduled retry.
      remaining--;
      return next();
    },
  };
}

export const inject = ['tools', 'agents'];

export function apply(ctx, config) {
  validateConfig(config);
  mkdirSync(dirname(config.journalPath), { recursive: true, mode: 0o700 });
  const fd = openSync(config.journalPath, 'wx', 0o600);
  let closed = false;
  const agentRestrictionReleases = new Map();
  const close = () => { if (!closed) { closed = true; closeSync(fd); } };
  const releaseAllAgentRestrictions = () => {
    for (const release of agentRestrictionReleases.values()) {
      try { release(); } catch { /* agent scope may already have unwound */ }
    }
    agentRestrictionReleases.clear();
  };
  const releaseAgentRestriction = (agent) => {
    const release = agentRestrictionReleases.get(agent);
    if (release === void 0) return;
    agentRestrictionReleases.delete(agent);
    try { release(); } catch { /* the Agent scope owns normal teardown */ }
  };
  try {
    const append = row => appendJsonl(fd, row);
    const header = isTaskReadyOptions(config) ? {
      schema_version: TASK_READY_GUARD_SCHEMA,
      root_run_id: config.rootRunId,
      idempotency_key: config.idempotencyKey,
      source_fact_sha256: config.sourceFactSha256,
      execution_profile: config.executionProfile,
      request_limits: config.requestLimits,
      ready: true,
    } : isCountOnly(config)
      ? {
          schema_version: COUNT_ONLY_SCHEMA,
          execution_profile: config.executionProfile,
          request_limits: config.requestLimits,
          ready: true,
        }
      : isProductExecution(config) ? {
          schema_version: PRODUCT_EXECUTION_GUARD_SCHEMA,
          execution_profile: config.executionProfile,
          request_limits: config.requestLimits,
          ready: true,
        } : {
          schema_version: JOURNAL_SCHEMA,
          reservation_id: config.reservationId,
          execution_profile: config.executionProfile,
          request_limits: config.requestLimits,
          ready: true,
        };
    const restrictAgentCatalog = ({ agent }) => {
      const agentTools = agent?.ctx?.tools;
      if (!agent || !agentTools || typeof agentTools.restrict !== 'function'
          || agentRestrictionReleases.has(agent)) {
        throw new Error('BYQ_CONTINUATION_TOOL_RESTRICTION_UNQUALIFIED');
      }
      // `tools.restrict` is scoped by DSH to the calling Agent context. A
      // process-global restriction is rejected by the pinned runtime and would
      // affect unrelated Agents, so install it synchronously for every fully
      // configured Agent before `agent/session-start` starts the driver.
      let release;
      try {
        // Preferred: keep only the exact allowed tool set. This is exact when
        // the BYQ MCP tools are registered in the global catalog (SDK/non-ACP
        // product root).
        release = agentTools.restrict({ allow: [...ALLOWED_TOOL_NAMES] });
      } catch (error) {
        if (!/^tools\.restrict\(\) names unknown (?:inherited tools?|global tool) "/.test(String(error?.message ?? ''))) throw error;
        // ADR-0085: the pinned DSH restrict() can only name global tools, and a
        // restriction filters only what a scope INHERITS (never its own layer).
        // Under the ACP product slot the BYQ MCP tools are Agent-scoped, so
        // restrict the inherited global catalog to nothing. The Agent-scoped
        // MCP tools stay visible but every call is still denied unless the
        // mandatory tools/pre-execute guard admits it and Backend authorizes it.
        release = agentTools.restrict({ allow: [] });
      }
      if (typeof release !== 'function') {
        throw new Error('BYQ_CONTINUATION_TOOL_RESTRICTION_UNQUALIFIED');
      }
      agentRestrictionReleases.set(agent, release);
    };
    if (!isCountOnly(config) && !isProductExecution(config)) {
      ctx.on('agent/created', restrictAgentCatalog);
      ctx.on('agent/disposed', ({ agent }) => {
        // DSH unwinds that Agent's scoped registrations before this event.
        // Drop our reference; the returned disposer remains available for
        // process-level cleanup if the Agent is still live when the plugin ends.
        agentRestrictionReleases.delete(agent);
      });
    }
    const guard = createToolGuard(config, append);
    const recovery = isProductExecution(config)
      && config.executionProfile.profile_id === 'product-turn.deepseek-official.v1'
      ? createRecoveryGuard() : null;
    if (recovery) {
      ctx.on('tools/post-execute', async (exec, result, next) => {
        const decision = await next();
        recovery.afterTool(exec.name, exec.callId, result, decision);
        return decision;
      }, { prepend: true, global: true });
      ctx.on('agent/request-error', recovery.recover, { prepend: true, global: true });
    }
    ctx.effect(() => () => {
      close();
      releaseAllAgentRestrictions();
    });
    // Pinned DSH exposes tools/pre-execute as a public waterfall before
    // dispatch. This untagged root-composition listener shares one request-wide
    // in-memory cap across root and child Agents.
    ctx.on('tools/pre-execute', async (exec, next) => {
      recovery?.beforeTool(exec.name, exec.callId);
      const decision = guard.beforeExecute(exec);
      if (decision.kind === 'deny') return decision;
      return next();
    });
    // This readiness row proves plugin setup and its mandatory lifecycle and
    // pre-dispatch listeners are installed. Runtime checks it before Session.run;
    // every Agent's tool catalog is still restricted synchronously at its own
    // agent/created event, before that Agent's driver or provider call starts.
    append(header);
    const directory = openSync(dirname(config.journalPath), 'r');
    try { fsyncSync(directory); } finally { closeSync(directory); }
  } catch (error) {
    close();
    releaseAllAgentRestrictions();
    throw error;
  }
}
