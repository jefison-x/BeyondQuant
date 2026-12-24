import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import test from 'node:test';
import { mkdtempSync, readFileSync, rmSync, unlinkSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  ALLOWED_TOOL_NAMES,
  PROFILE_LIMITS,
  PRODUCT_TURN_LIMITS,
  createToolGuard,
  inject,
  apply,
} from './byq-continuation-budget.js';

const reservationId = `continuation_${'a'.repeat(32)}`;
const config = {
  reservationId,
  deadlineEpochMs: Date.now() + PROFILE_LIMITS.deadline_ms,
  journalPath: '/private/request/continuation-tool-guard.jsonl',
  executionProfile: {
    profile_id: 'task-ready-read.v1',
    profile_version: 1,
    profile_sha256: 'a'.repeat(64),
  },
  requestLimits: { ...PROFILE_LIMITS },
};
const allowedTool = ALLOWED_TOOL_NAMES[0];

test('profile limits and DSH plugin dependencies are closed request scope', () => {
  assert.deepEqual(PROFILE_LIMITS, {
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
  assert.deepEqual(inject, ['tools', 'agents']);
  assert.deepEqual(ALLOWED_TOOL_NAMES, [
    'mcp__byq__byq_research_get',
    'mcp__byq__byq_backtest_task_get',
    'mcp__byq__byq_agent_run_start',
    'mcp__byq__byq_agent_authorize',
    'mcp__byq__byq_agent_audit',
  ]);
});

test('seventeenth tool dispatch is denied before dispatch, with exact journal facts', () => {
  const rows = [];
  const cancellations = [];
  const guard = createToolGuard(config, row => rows.push(row), agents => cancellations.push([...agents]));
  const agents = Array.from({ length: 17 }, () => ({ cancel: () => {} }));
  for (let index = 0; index < 16; index += 1) {
    assert.equal(guard.beforeExecute({ name: allowedTool, agent: agents[index] }).kind, 'allow');
  }
  const seventeenth = guard.beforeExecute({ name: allowedTool, agent: agents[16] });
  assert.deepEqual(seventeenth, { kind: 'deny', reason: 'BYQ_CONTINUATION_TOOL_LIMIT' });
  assert.equal(guard.calls, 16);
  assert.equal(rows.filter(row => row.phase === 'tool').length, 16);
  assert.deepEqual(rows.at(-1), {
    phase: 'blocked', reservation_id: reservationId,
    blocked_reason: 'BYQ_CONTINUATION_TOOL_LIMIT', tool_name: allowedTool,
  });
  assert.equal(cancellations.length, 1);
  assert.equal(cancellations[0].length, 17);
  assert.deepEqual(guard.beforeExecute({ name: allowedTool }), seventeenth);
});

test('unknown tools are denied before admission and stop the owned agent drivers', () => {
  const rows = [];
  const cancelled = [];
  const agent = { cancel: detail => cancelled.push(detail) };
  const guard = createToolGuard(config, row => rows.push(row));
  const decision = guard.beforeExecute({ name: 'mcp__byq__byq_artifact_create', agent });
  assert.deepEqual(decision, { kind: 'deny', reason: 'BYQ_CONTINUATION_TOOL_UNQUALIFIED' });
  assert.equal(guard.calls, 0);
  assert.equal(rows.filter(row => row.phase === 'tool').length, 0);
  assert.equal(rows.at(-1).phase, 'blocked');
  assert.equal(cancelled.length, 1);
});

test('pre-cancelled DSH execution never reaches allow and poisons this request', () => {
  const rows = [];
  const guard = createToolGuard(config, row => rows.push(row));
  assert.deepEqual(guard.beforeExecute({ name: allowedTool, signal: { aborted: true } }), {
    kind: 'deny', reason: 'BYQ_CONTINUATION_CANCELLED',
  });
  assert.equal(guard.calls, 0);
  assert.equal(rows.at(-1).blocked_reason, 'BYQ_CONTINUATION_CANCELLED');
});

test('expired request deadline denies tool dispatch before journal admission', () => {
  const rows = [];
  const cancelled = [];
  const expired = { ...config, deadlineEpochMs: 5000 };
  const agent = { cancel: detail => cancelled.push(detail) };
  const guard = createToolGuard(expired, row => rows.push(row), undefined, () => 5000);
  assert.deepEqual(guard.beforeExecute({ name: allowedTool, agent }), {
    kind: 'deny', reason: 'BYQ_CONTINUATION_DEADLINE_EXCEEDED',
  });
  assert.equal(guard.calls, 0);
  assert.equal(rows.some(row => row.phase === 'tool'), false);
  assert.equal(rows.at(-1).blocked_reason, 'BYQ_CONTINUATION_DEADLINE_EXCEEDED');
  assert.equal(cancelled.length, 1);
});

test('journal failure denies and cancels rather than dispatching or replaying', () => {
  let calls = 0;
  const guard = createToolGuard(config, () => { calls += 1; throw new Error('synthetic storage failure'); });
  const agent = { cancel: () => { calls += 10; } };
  assert.deepEqual(guard.beforeExecute({ name: allowedTool, agent }), {
    kind: 'deny', reason: 'BYQ_CONTINUATION_TOOL_STORAGE_FAILED',
  });
  assert.equal(guard.calls, 0);
  assert.equal(calls, 12); // attempted admission append + agent cancellation
});


test('ADR-0085: Agent-scoped MCP tools fall back to an empty global restriction', () => {
  const hooks = new Map();
  const ctx = {
    effect: () => {},
    on: (event, hook) => hooks.set(event, hook),
  };
  const runtimeConfig = { ...config, journalPath: `/tmp/byq-continuation-fallback-${process.pid}.jsonl` };
  apply(ctx, runtimeConfig);
  const calls = [];
  const agent = { name: 'acp-root', cancel() {} };
  agent.ctx = { tools: { restrict: filter => {
    calls.push(filter);
    if (filter.allow !== undefined && filter.allow.length > 0) {
      throw new Error('tools.restrict() names unknown global tool "mcp__byq__byq_research_get"; known global tools: byq_delegate_market_research');
    }
    return () => {};
  } } };
  assert.equal(hooks.get('agent/created')({ agent }), undefined);
  assert.deepEqual(calls, [{ allow: [...ALLOWED_TOOL_NAMES] }, { allow: [] }]);
});


test('production plugin restricts each published Agent scope and keeps one shared dispatch cap', async () => {
  const hooks = new Map();
  const effects = [];
  const ctx = {
    effect: effect => effects.push(effect),
    on: (event, hook) => hooks.set(event, hook),
  };
  const runtimeConfig = { ...config, journalPath: `/tmp/byq-continuation-${process.pid}.jsonl` };
  apply(ctx, runtimeConfig);
  assert.deepEqual([...hooks.keys()], ['agent/created', 'agent/disposed', 'tools/pre-execute']);
  const header = JSON.parse(readFileSync(runtimeConfig.journalPath, 'utf8').trim().split(/\r?\n/)[0]);
  assert.equal(header.ready, true);
  assert.equal(header.reservation_id, reservationId);
  assert.throws(() => hooks.get('agent/created')({ agent: {} }), /TOOL_RESTRICTION_UNQUALIFIED/);

  const releases = [];
  const scopeReleases = new Map();
  const makeAgent = name => {
    const calls = [];
    const agent = { name, cancel() {} };
    agent.ctx = { tools: { restrict: filter => {
      calls.push(filter);
      const release = () => releases.push(name);
      scopeReleases.set(agent, release);
      return release;
    } } };
    assert.equal(hooks.get('agent/created')({ agent }), undefined);
    assert.deepEqual(calls, [{ allow: [...ALLOWED_TOOL_NAMES] }]);
    return agent;
  };
  const rootAgent = makeAgent('root');
  const childAgent = makeAgent('child');

  const preExecute = hooks.get('tools/pre-execute');
  for (let index = 0; index < 16; index += 1) {
    const agent = index % 2 === 0 ? rootAgent : childAgent;
    assert.deepEqual(await preExecute({ name: allowedTool, agent }, async () => ({ kind: 'allow' })), {
      kind: 'allow',
    });
  }
  assert.deepEqual(await preExecute({ name: allowedTool, agent: childAgent }, async () => ({ kind: 'allow' })), {
    kind: 'deny', reason: 'BYQ_CONTINUATION_TOOL_LIMIT',
  });
  const journal = readFileSync(runtimeConfig.journalPath, 'utf8').trim().split('\n').map(JSON.parse);
  assert.equal(journal.filter(row => row.phase === 'tool').length, 16);
  assert.equal(journal.filter(row => row.phase === 'blocked').length, 1);

  // DSH unwinds an Agent's scope before publishing agent/disposed. Model that
  // scope-owned disposer, then verify process cleanup releases the live root.
  scopeReleases.get(childAgent)();
  hooks.get('agent/disposed')({ agent: childAgent });
  effects[0]()();
  assert.deepEqual(releases, ['child', 'root']);
  unlinkSync(runtimeConfig.journalPath);
});

test('v1 money grants and widened or malformed profile carriers fail closed', () => {
  for (const invalid of [
    { ...config, tokenLimit: 16000000 },
    { ...config, requestLimits: { ...config.requestLimits, max_tool_calls: 17 } },
    { ...config, executionProfile: { ...config.executionProfile, profile_id: 'other.v1' } },
    { ...config, executionProfile: { ...config.executionProfile, profile_sha256: 'bad' } },
    { ...config, reservationId: 'not-a-v2-id' },
  ]) {
    assert.throws(() => createToolGuard(invalid, () => {}), /GUARD_INVALID/);
  }
});

const countOnlyConfig = {
  guardMode: 'count-only',
  deadlineEpochMs: Date.now() + PRODUCT_TURN_LIMITS.deadline_ms,
  journalPath: '/private/request/product-turn-tool-guard.jsonl',
  executionProfile: {
    profile_id: 'product-turn.v1',
    profile_version: 1,
    profile_sha256: 'b'.repeat(64),
  },
  requestLimits: { ...PRODUCT_TURN_LIMITS },
};

const executionOptions = {
  auto_continue: true,
  max_provider_calls: null,
  max_provider_attempts: null,
  max_tool_calls: null,
  max_concurrent_provider_calls: null,
  max_input_bytes_per_call: null,
  max_input_bytes_total: null,
  max_output_tokens_per_call: null,
  max_output_tokens_total: null,
  max_tool_payload_bytes_per_call: null,
  max_tool_payload_bytes_total: null,
  max_continuations: null,
  max_runtime_seconds: null,
  max_no_progress_seconds: null,
  max_child_runtime_seconds: null,
  max_child_no_progress_seconds: null,
};
const productExecutionConfig = {
  guardMode: 'ordinary-options',
  journalPath: '/private/request/product-turn-v2-tool-guard.jsonl',
  executionProfile: {
    profile_id: 'product-turn.v2',
    profile_version: 2,
    composition_source_sha256: '10396c708651b24e3012df51e13cbb0e1eaf8178cda9547c91d682c189eacd45',
    options_schema_version: 'agent-execution-options.v1',
    options_revision: 7,
    options: { ...executionOptions },
    provider: 'opencode-go-chat',
    model: 'deepseek-v4.1-flash',
    upstream_base_url: 'https://opencode.ai/zen/go/v1',
    upstream_request_target: '/chat/completions',
    profile_sha256: 'c'.repeat(64),
  },
  requestLimits: {
    max_provider_calls: null,
    max_attempts: null,
    max_concurrent: null,
    max_input_bytes: null,
    max_total_input_bytes: null,
    max_output_tokens: null,
    max_total_output_tokens: null,
    max_tool_payload_bytes: null,
    max_total_tool_payload_bytes: null,
    max_tool_calls: null,
    max_runtime_seconds: null,
  },
};

test('ordinary product options v2 leaves tool count and time unbounded when unset', () => {
  const rows = [];
  let elapsed = 0;
  const guard = createToolGuard(productExecutionConfig, row => rows.push(row), undefined,
    () => elapsed);
  for (let index = 0; index < 24; index += 1) {
    elapsed += 200;
    assert.equal(guard.beforeExecute({ name: 'generic_tool' }).kind, 'allow');
  }
  assert.ok(elapsed > 3600, 'synthetic execution exceeded the legacy one-hour cap');
  assert.equal(guard.calls, 24);
  assert.equal(rows[0].options_revision, 7);
  assert.equal(rows[0].profile_sha256, 'c'.repeat(64));
  assert.equal(rows.some(row => row.phase === 'blocked'), false);
});

test('ordinary product options v2 enforces only an explicit tool-call limit', () => {
  const rows = [];
  const bounded = {
    ...productExecutionConfig,
    executionProfile: {
      ...productExecutionConfig.executionProfile,
      options: { ...executionOptions, max_tool_calls: 2 },
    },
    requestLimits: { ...productExecutionConfig.requestLimits, max_tool_calls: 2 },
  };
  const guard = createToolGuard(bounded, row => rows.push(row), undefined,
    () => Number.MAX_SAFE_INTEGER);
  assert.equal(guard.beforeExecute({ name: 'generic_tool' }).kind, 'allow');
  assert.equal(guard.beforeExecute({ name: 'generic_tool' }).kind, 'allow');
  assert.deepEqual(guard.beforeExecute({ name: 'generic_tool' }), {
    kind: 'deny', reason: 'BYQ_PRODUCT_TOOL_LIMIT',
  });
  assert.equal(rows.filter(row => row.phase === 'tool').length, 2);
  assert.equal(rows.at(-1).options_revision, 7);
});

test('ordinary product options v2 rejects unknown or mismatched parameter bindings', () => {
  assert.throws(() => createToolGuard({
    ...productExecutionConfig,
    executionProfile: { ...productExecutionConfig.executionProfile,
      options: { ...executionOptions, hidden_max: 8 } },
  }, () => {}), /PRODUCT_EXECUTION_GUARD_INVALID/);
  assert.throws(() => createToolGuard({
    ...productExecutionConfig,
    requestLimits: { ...productExecutionConfig.requestLimits, max_tool_calls: 1 },
  }, () => {}), /PRODUCT_EXECUTION_GUARD_INVALID/);
});

test('ADR-0106 count-only counts every tool (generic included) and blocks the seventeenth', () => {
  const rows = [];
  const guard = createToolGuard(countOnlyConfig, row => rows.push(row));
  for (let index = 0; index < 16; index += 1) {
    assert.equal(guard.beforeExecute({ name: 'generic_tool', agent: { cancel: () => {} } }).kind, 'allow');
  }
  assert.deepEqual(guard.beforeExecute({ name: 'generic_tool' }),
    { kind: 'deny', reason: 'BYQ_CONTINUATION_TOOL_LIMIT' });
  assert.equal(guard.calls, 16);
  // Count-only rows carry no continuation reservation identity.
  assert.ok(rows.every(row => !('reservation_id' in row)));
  assert.deepEqual(rows.at(-1), {
    phase: 'blocked', blocked_reason: 'BYQ_CONTINUATION_TOOL_LIMIT', tool_name: 'generic_tool',
  });
});

test('count-only requires an explicit product-turn.v1 identity and never downgrades', () => {
  // A missing reservationId without guardMode stays the strict continuation guard.
  assert.throws(() => createToolGuard({ ...config, reservationId: undefined }, () => {}), /GUARD_INVALID/);
  const { reservationId: _dropped, ...noReservation } = config;
  assert.throws(() => createToolGuard(noReservation, () => {}), /GUARD_INVALID/);
  for (const invalid of [
    { ...countOnlyConfig, reservationId },
    { ...countOnlyConfig, requestLimits: { ...countOnlyConfig.requestLimits, max_tool_calls: 17 } },
    { ...countOnlyConfig, executionProfile: { ...countOnlyConfig.executionProfile, profile_id: 'other.v1' } },
    { ...countOnlyConfig, executionProfile: { ...countOnlyConfig.executionProfile, profile_version: 2 } },
    { ...countOnlyConfig, executionProfile: { ...countOnlyConfig.executionProfile, profile_sha256: 'bad' } },
  ]) {
    assert.throws(() => createToolGuard(invalid, () => {}), /PRODUCT_TURN_GUARD_INVALID/);
  }
});

const taskReadyDomainTools = ['byq_backtest_task_get', 'byq_research_get'];
const taskReadyHarnessTools = ['byq_agent_audit', 'byq_agent_authorize', 'byq_agent_run_start'];

function canonicalJson(value) {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  if (value !== null && typeof value === 'object') {
    return `{${Object.keys(value).sort().map(key =>
      `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(',')}}`;
  }
  return JSON.stringify(value);
}

function taskReadyProfile(options = executionOptions, revision = 7) {
  const binding = {
    profile_id: 'task-ready-read.v2',
    profile_version: 2,
    options_schema_version: 'agent-execution-options.v1',
    options_revision: revision,
    options: { ...options },
    provider: 'opencode-go-chat',
    model: 'deepseek-v4.1-flash',
    upstream_base_url: 'https://opencode.ai/zen/go/v1',
    upstream_request_target: '/chat/completions',
    allowed_domain_tools: [...taskReadyDomainTools],
    allowed_harness_tools: [...taskReadyHarnessTools],
  };
  const profile_sha256 = createHash('sha256').update(canonicalJson(binding), 'utf8').digest('hex');
  return { ...binding, profile_sha256 };
}

function taskReadyLimits(options = executionOptions) {
  return {
    max_provider_calls: options.max_provider_calls,
    max_attempts: options.max_provider_attempts,
    max_concurrent: options.max_concurrent_provider_calls,
    max_input_bytes: options.max_input_bytes_per_call,
    max_total_input_bytes: options.max_input_bytes_total,
    max_output_tokens: options.max_output_tokens_per_call,
    max_total_output_tokens: options.max_output_tokens_total,
    max_tool_payload_bytes: options.max_tool_payload_bytes_per_call,
    max_total_tool_payload_bytes: options.max_tool_payload_bytes_total,
    max_tool_calls: options.max_tool_calls,
    max_runtime_seconds: options.max_runtime_seconds,
  };
}

function taskReadyConfig(options = executionOptions, journalPath = '/private/request/task-ready-tool-guard.jsonl') {
  return {
    guardMode: 'task-ready-options',
    journalPath,
    executionProfile: taskReadyProfile(options),
    requestLimits: taskReadyLimits(options),
    rootRunId: 'd'.repeat(32),
    idempotencyKey: `task-ready-event:${'e'.repeat(64)}`,
    sourceFactSha256: 'f'.repeat(64),
  };
}

function rehashTaskReadyProfile(profile) {
  const binding = { ...profile };
  delete binding.profile_sha256;
  return { ...binding, profile_sha256: createHash('sha256')
    .update(canonicalJson(binding), 'utf8').digest('hex') };
}

test('official task-ready guard binds its finite Messages profile and preserves tool restrictions', () => {
  const config = taskReadyConfig();
  config.executionProfile = rehashTaskReadyProfile({
    ...config.executionProfile,
    profile_id: 'task-ready-read.official-deepseek.v1', profile_version: 1,
    provider: 'deepseek-official', model: 'deepseek-flash',
    upstream_base_url: 'https://api.deepseek.com/anthropic',
    upstream_request_target: '/v1/messages',
  });
  const rows = [];
  const guard = createToolGuard(config, row => rows.push(row));
  for (let call = 0; call < 20; call += 1) {
    assert.equal(guard.beforeExecute({ name: ALLOWED_TOOL_NAMES[call % ALLOWED_TOOL_NAMES.length] }).kind, 'allow');
  }
  assert.equal(rows.filter(row => row.phase === 'tool').length, 20);
  assert.equal(rows[0].profile_sha256, config.executionProfile.profile_sha256);
  assert.equal(rows[0].root_run_id, config.rootRunId);
  assert.deepEqual(guard.beforeExecute({ name: 'mcp__byq__byq_artifact_create' }), {
    kind: 'deny', reason: 'BYQ_CONTINUATION_TOOL_UNQUALIFIED',
  });
  for (const changes of [
    { model: 'deepseek-v4.1-flash' }, { provider: 'opencode-go-chat' },
    { upstream_request_target: '/chat/completions' },
    { upstream_base_url: 'https://api.deepseek.com' }, { profile_version: 2 },
    { allowed_domain_tools: ['byq_artifact_create', 'byq_research_get'] },
  ]) {
    const invalid = { ...config, executionProfile: rehashTaskReadyProfile({ ...config.executionProfile, ...changes }) };
    assert.throws(() => createToolGuard(invalid, () => {}), /TASK_READY_GUARD_INVALID/);
  }
});

test('task-ready-options v2 keeps the restricted F6 tools and leaves null limits unbounded', async () => {
  const directory = mkdtempSync(join(tmpdir(), 'byq-task-ready-'));
  const journalPath = join(directory, 'guard.jsonl');
  const effects = [];
  try {
    const runtimeConfig = taskReadyConfig(executionOptions, journalPath);
    const hooks = new Map();
    const ctx = {
      effect: effect => effects.push(effect),
      on: (event, hook) => hooks.set(event, hook),
    };
    apply(ctx, runtimeConfig);
    assert.deepEqual([...hooks.keys()], ['agent/created', 'agent/disposed', 'tools/pre-execute']);
    const makeAgent = name => {
      const filters = [];
      const agent = { name, cancel() {} };
      agent.ctx = { tools: { restrict: filter => {
        filters.push(filter);
        return () => {};
      } } };
      hooks.get('agent/created')({ agent });
      assert.deepEqual(filters, [{ allow: [...ALLOWED_TOOL_NAMES] }]);
      return agent;
    };
    const root = makeAgent('root');
    const child = makeAgent('child');
    const preExecute = hooks.get('tools/pre-execute');
    for (let index = 0; index < 20; index += 1) {
      const agent = index % 2 === 0 ? root : child;
      const toolName = ALLOWED_TOOL_NAMES[index % ALLOWED_TOOL_NAMES.length];
      const result = await preExecute({ name: toolName, agent }, async () => ({ kind: 'dispatched' }));
      assert.deepEqual(result, { kind: 'dispatched' });
    }
    const rows = readFileSync(journalPath, 'utf8').trim().split('\n').map(JSON.parse);
    assert.deepEqual(rows[0], {
      schema_version: 'task-ready-tool-guard.v2',
      root_run_id: runtimeConfig.rootRunId,
      idempotency_key: runtimeConfig.idempotencyKey,
      source_fact_sha256: runtimeConfig.sourceFactSha256,
      execution_profile: runtimeConfig.executionProfile,
      request_limits: runtimeConfig.requestLimits,
      ready: true,
    });
    assert.equal(rows.filter(row => row.phase === 'tool').length, 20);
    assert.deepEqual(rows[1], {
      phase: 'tool', root_run_id: runtimeConfig.rootRunId,
      idempotency_key: runtimeConfig.idempotencyKey,
      source_fact_sha256: runtimeConfig.sourceFactSha256,
      profile_sha256: runtimeConfig.executionProfile.profile_sha256,
      options_revision: runtimeConfig.executionProfile.options_revision,
      call: 1, tool_name: ALLOWED_TOOL_NAMES[0],
    });
    const forbidden = createToolGuard(runtimeConfig, () => {}, undefined,
      () => { throw new Error('task-ready guard must not synthesize a runtime deadline'); });
    assert.deepEqual(forbidden.beforeExecute({ name: 'mcp__byq__byq_artifact_create' }), {
      kind: 'deny', reason: 'BYQ_CONTINUATION_TOOL_UNQUALIFIED',
    });
  } finally {
    for (const effect of effects) {
      try { effect()(); } catch { /* cleanup after an assertion failure */ }
    }
    rmSync(directory, { recursive: true, force: true });
  }
});

test('task-ready-options v2 enforces explicit tool count and fails closed on cancel or storage errors', () => {
  const options = { ...executionOptions, max_tool_calls: 2 };
  const config = taskReadyConfig(options);
  const rows = [];
  const guard = createToolGuard(config, row => rows.push(row));
  assert.equal(guard.beforeExecute({ name: ALLOWED_TOOL_NAMES[0] }).kind, 'allow');
  assert.equal(guard.beforeExecute({ name: ALLOWED_TOOL_NAMES[1] }).kind, 'allow');
  assert.deepEqual(guard.beforeExecute({ name: ALLOWED_TOOL_NAMES[2] }), {
    kind: 'deny', reason: 'BYQ_CONTINUATION_TOOL_LIMIT',
  });
  assert.equal(rows.filter(row => row.phase === 'tool').length, 2);
  assert.equal(rows.at(-1).root_run_id, config.rootRunId);
  assert.equal(rows.at(-1).blocked_reason, 'BYQ_CONTINUATION_TOOL_LIMIT');

  const cancelledRows = [];
  const cancelled = createToolGuard(taskReadyConfig(), row => cancelledRows.push(row));
  assert.deepEqual(cancelled.beforeExecute({ name: ALLOWED_TOOL_NAMES[0], signal: { aborted: true } }), {
    kind: 'deny', reason: 'BYQ_CONTINUATION_CANCELLED',
  });
  assert.equal(cancelledRows.at(-1).idempotency_key, taskReadyConfig().idempotencyKey);

  const failed = createToolGuard(taskReadyConfig(), () => { throw new Error('journal unavailable'); });
  assert.deepEqual(failed.beforeExecute({ name: ALLOWED_TOOL_NAMES[0] }), {
    kind: 'deny', reason: 'BYQ_CONTINUATION_TOOL_STORAGE_FAILED',
  });
});

test('task-ready-options v2 rejects profile, route, tool, option, limit, and identity tampering', () => {
  const base = taskReadyConfig();
  const wrongRoute = structuredClone(base);
  wrongRoute.executionProfile.upstream_base_url = 'https://api.deepseek.com';
  wrongRoute.executionProfile = rehashTaskReadyProfile(wrongRoute.executionProfile);
  const wrongTools = structuredClone(base);
  wrongTools.executionProfile.allowed_domain_tools = ['byq_artifact_create', 'byq_research_get'];
  wrongTools.executionProfile = rehashTaskReadyProfile(wrongTools.executionProfile);
  const hiddenOption = structuredClone(base);
  hiddenOption.executionProfile.options.hidden_max = 1;
  hiddenOption.executionProfile = rehashTaskReadyProfile(hiddenOption.executionProfile);
  const boolRevision = structuredClone(base);
  boolRevision.executionProfile.options_revision = true;
  boolRevision.executionProfile = rehashTaskReadyProfile(boolRevision.executionProfile);
  const boolOption = structuredClone(base);
  boolOption.executionProfile.options.max_tool_calls = true;
  boolOption.executionProfile = rehashTaskReadyProfile(boolOption.executionProfile);
  const nonBoolAutoContinue = structuredClone(base);
  nonBoolAutoContinue.executionProfile.options.auto_continue = 1;
  nonBoolAutoContinue.executionProfile = rehashTaskReadyProfile(nonBoolAutoContinue.executionProfile);
  const tamperedDigest = structuredClone(base);
  tamperedDigest.executionProfile.profile_sha256 = '0'.repeat(64);
  for (const invalid of [
    wrongRoute,
    wrongTools,
    hiddenOption,
    boolRevision,
    boolOption,
    nonBoolAutoContinue,
    tamperedDigest,
    { ...base, requestLimits: { ...base.requestLimits, max_tool_calls: 1 } },
    { ...base, rootRunId: 'not-a-root-run' },
    { ...base, rootRunId: `${base.rootRunId}\n` },
    { ...base, idempotencyKey: `other-event:${'0'.repeat(64)}` },
    { ...base, idempotencyKey: `${base.idempotencyKey}\n` },
    { ...base, sourceFactSha256: 'not-a-digest' },
    { ...base, sourceFactSha256: `${base.sourceFactSha256}\n` },
    { ...base, reservationId: `continuation_${'a'.repeat(32)}` },
  ]) {
    assert.throws(() => createToolGuard(invalid, () => {}), /TASK_READY_GUARD_INVALID/);
  }
});

test('ordinary official recovery shares three retries across steps, never replays a write', async () => {
  const { createRecoveryGuard } = await import('./byq-continuation-budget.js');
  const agent = { session: { header: {} } };
  const error = {
    agent, provider: 'deepseek-official', failure: { code: 'INVALID_TOOL_ARGUMENTS' },
    retryPolicy: { mode: 'normal', maxRetries: 3, retryableCodes: ['INVALID_TOOL_ARGUMENTS'] },
    signal: new AbortController().signal,
  };
  const retry = async () => ({ kind: 'retry' });
  const control = 'mcp__byq__byq_agent_authorize';
  for (const [id, result, decision] of [
    ['different', {isError: false}, {kind: 'accept'}],
    ['auth', {isError: true}, {kind: 'accept'}],
    ['auth', {isError: false}, {kind: 'block'}],
  ]) {
    const pending = createRecoveryGuard();
    pending.beforeTool(control, 'auth');
    assert.equal(await pending.recover(error, retry), undefined);
    pending.afterTool(control, id, result, decision);
    assert.equal(await pending.recover(error, retry), undefined);
  }
  const guard = createRecoveryGuard();
  guard.beforeTool(control, 'auth');
  guard.afterTool(control, 'auth', {isError: false}, {kind: 'accept'});
  guard.beforeTool('web_search');
  for (const read of ['fund_research', 'index_daily', 'valuation', 'fundamentals',
                      'industry_comparison', 'macro_releases', 'session_context', 'data_capabilities']) {
    guard.beforeTool('mcp__byq__byq_market_' + read);
  }
  for (const step of [1, 2, 2]) {
    assert.deepEqual(await guard.recover({ ...error, step }, retry), { kind: 'retry' });
    guard.beforeTool('mcp__byq__byq_market_daily');
  }
  assert.equal(await guard.recover({ ...error, step: 3 }, retry), undefined);
  for (const name of ['mcp__byq__byq_strategy_version_create', 'mcp__byq__byq_backtest_task_execute', 'mcp__byq__byq_ml_training_create',
                      'mcp__byq__byq_data_demand_create', 'byq_delegate_market_research', 'unknown']) {
    const fresh = createRecoveryGuard();
    fresh.beforeTool(name);
    assert.equal(await fresh.recover(error, retry), undefined);
  }
  for (const invalid of [{signal: AbortSignal.abort()}, {retryPolicy: {maxRetries: 0}},
                         {provider: 'other'}, {agent: {session: {header: {parentSession: 'root'}}}}]) {
    assert.equal(await createRecoveryGuard().recover({...error, ...invalid}, retry), undefined);
  }
});
