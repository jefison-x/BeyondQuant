import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { apply, createJudgmentGuard } from './byq-judgment-tool-guard.js';

function config(limit = null, path = '/tmp/guard.jsonl') {
  const value = {
    schema_version: 'byq-judgment-tool-guard.v1',
    root_run_id: 'b'.repeat(32), call_identity: 'byq-judgment-' + 'a'.repeat(32),
    options_revision: 1, max_tool_calls: limit,
    allowed_tools: ['byq_agent_context'], journal_path: path,
  };
  const canonical = JSON.stringify(value, Object.keys(value).sort());
  value.profile_sha256 = createHash('sha256').update(canonical).digest('hex');
  return value;
}

test('unbounded by default and explicit tool limit is enforced before dispatch', () => {
  const rows = [];
  const guard = createJudgmentGuard(config(), row => rows.push(row));
  for (let i = 1; i <= 30; i++) {
    assert.deepEqual(guard.beforeExecute({ name: 'mcp__byq__byq_agent_context' }), { kind: 'allow', call: i });
  }
  const limited = createJudgmentGuard(config(1), row => rows.push(row));
  assert.equal(limited.beforeExecute({ name: 'mcp__byq__byq_agent_context' }).kind, 'allow');
  assert.equal(limited.beforeExecute({ name: 'mcp__byq__byq_agent_context' }).reason, 'BYQ_JUDGMENT_TOOL_LIMIT');
  assert.equal(limited.beforeExecute({ name: 'mcp__byq__byq_agent_context' }).kind, 'deny');
});

test('tampering, unknown tools and storage failure fail closed', () => {
  assert.throws(() => createJudgmentGuard({ ...config(), max_tool_calls: 99 }, () => {}));
  const unknown = createJudgmentGuard(config(), () => {});
  assert.equal(unknown.beforeExecute({ name: 'bash' }).reason, 'BYQ_JUDGMENT_TOOL_UNQUALIFIED');
  for (const name of ['byq_agent_context', 'mcp__other__byq_agent_context',
    'mcp__byq__byq_research_get', 'mcp__byq__byq_agent_context_extra']) {
    assert.equal(createJudgmentGuard(config(), () => {}).beforeExecute({ name }).kind, 'deny');
  }
  const failed = createJudgmentGuard(config(), () => { throw new Error('disk'); });
  assert.equal(failed.beforeExecute({ name: 'mcp__byq__byq_agent_context' }).reason, 'BYQ_JUDGMENT_TOOL_STORAGE_FAILED');
});

test('plugin journals readiness and intent before passing execution onward', async () => {
  const directory = mkdtempSync(join(tmpdir(), 'byq-judgment-guard-'));
  try {
    const path = join(directory, 'guard.jsonl');
    let hook, dispose;
    apply({ on: (_event, handler) => { hook = handler; },
      effect: callback => { dispose = callback(); } }, config(1, path));
    await hook({ name: 'mcp__byq__byq_agent_context' }, () => {
      const rows = readFileSync(path, 'utf8').trim().split('\n').map(JSON.parse);
      assert.equal(rows[0].phase, 'ready');
      assert.equal(rows[1].phase, 'tool');
    });
    const result = await hook({ name: 'mcp__byq__byq_agent_context' }, () => assert.fail('must not dispatch'));
    assert.equal(result.kind, 'deny');
    dispose();
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});
