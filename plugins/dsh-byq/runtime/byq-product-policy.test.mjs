import { createHash } from 'node:crypto';
import test from 'node:test';
import assert from 'node:assert/strict';
import { select, apply } from './byq-product-policy.mjs';

test('ordinary roots and recovery roots use distinct tool catalogs', () => {
  const options = { roleIds: { 'delegate-market-research': 'market_researcher' },
    permissions: { 'delegate-market-research': ['mcp__byq__byq_agent_run_start', 'mcp__byq__byq_market_daily'] },
    rootTools: ['byq_delegate_market_research'] };
  const ordinary = select(options, {});
  assert.ok(ordinary.rootTools.includes('mcp__byq__byq_ml_training_create'));
  assert.ok(ordinary.rootTools.includes('mcp__byq__byq_backtest_task_execute'));
  assert.ok(!ordinary.rootTools.includes('mcp__byq__byq_agent_approval_decide'));
  assert.deepEqual(select(options, { BYQ_RESEARCH_DATA_CONTINUATION_ID: 'rdcontinuation_' + 'a'.repeat(32) }),
    { permissions: {}, rootTools: ['mcp__byq__byq_agent_run_start', 'mcp__byq__byq_agent_authorize',
      'mcp__byq__byq_agent_audit', 'mcp__byq__byq_market_daily',
      'mcp__byq__byq_market_fund_research', 'mcp__byq__byq_market_index_daily',
      'mcp__byq__byq_market_valuation', 'mcp__byq__byq_market_fundamentals',
      'mcp__byq__byq_market_industry_comparison', 'mcp__byq__byq_market_macro_releases'] });
  for (const suffix of ['fund_research', 'index_daily', 'valuation', 'fundamentals',
                        'industry_comparison', 'macro_releases', 'session_context', 'data_capabilities']) {
    assert.ok(ordinary.rootTools.includes('mcp__byq__byq_market_' + suffix));
  }
  const task = select(options, { BYQ_CONTINUATION_RESERVATION_ID: 'continuation_' + 'a'.repeat(32) });
  assert.deepEqual(task.permissions, {});
  assert.deepEqual(task.rootTools, ['agent_run_start', 'agent_authorize', 'agent_audit',
    'research_get', 'backtest_task_get'].map(name => 'mcp__byq__byq_' + name));
  assert.ok(ordinary.rootTools.includes('mcp__byq__byq_strategy_version_create'));
  assert.ok(!task.rootTools.includes('mcp__byq__byq_strategy_version_create'));
  assert.ok(!task.rootTools.includes('mcp__byq__byq_ml_training_create'));
  for (const tool of ['web_search', 'pdf_read']) {
    assert.ok(ordinary.rootTools.includes(tool));
    assert.ok(!task.rootTools.includes(tool));
  }
  assert.throws(() => select(options, { BYQ_RESEARCH_DATA_CONTINUATION_ID: '' }));
  assert.throws(() => select(options, { BYQ_CONTINUATION_RESERVATION_ID: '',
    BYQ_RESEARCH_DATA_CONTINUATION_ID: '' }));
});

test('child tool guard confines direct registrations to the selected preset', () => {
  const hooks = new Map();
  let guard;
  let guidance;
  const ctx = { systemPrompt: { context: entry => { guidance = entry.text(); } },
    tools: { guard: fn => { guard = fn; } }, on: (name, fn) => hooks.set(name, fn),
    agentPresets: { composedPreset: ctx => ctx.preset } };
  apply(ctx, { rootTools: ['byq_delegate_market_research'],
    roleIds: { 'delegate-market-research': 'market_researcher' },
    permissions: { 'delegate-market-research': ['mcp__byq__byq_agent_run_start', 'mcp__byq__byq_market_daily'] } });
  // Keep the F6 synthetic provider pinned to this exact session context.
  assert.equal(createHash('sha256').update(guidance).digest('hex'),
    '1fda8cb5afe2001a38c2c117b02b4c30d6d9b3e25e39f63209cf3bb5e8b46bcf');
  assert.match(guidance, /官方接口页.*独立权限表/);
  assert.match(guidance, /专项份额与规模.*实时行情/);
  assert.match(guidance, /fund_share.*etf_share_size/);
  assert.match(guidance, /当前正文.*未核实/);
  assert.match(guidance, /未证实项/);
  assert.match(guidance, /仅问供应商公开套餐.*web_search.*无需启动内部业务研究/);
  assert.match(guidance, /单独调用 byq_agent_run_start.*不与业务工具并发/);
  for (const [api, doc] of [['fund_daily', 127], ['etf_basic', 385], ['etf_share_size', 408]]) {
    assert.ok(guidance.includes(api + ' https://tushare.pro/document/2?doc_id=' + doc));
  }
  assert.match(guidance, /2026-12-24.*不代表用户权限.*优先新条款/);
  assert.match(guidance, /etf_basic .*doc_id=385 最低 5000 积分.*8000 是提高频次/);
  assert.match(guidance, /fund_daily .*doc_id=127 最低 5000 积分/);
  assert.match(guidance, /etf_share_size .*doc_id=408 最低 8000 积分/);
  assert.match(guidance, /最低积分.*该接口页.*单次行数.*频次升级档.*省略猜测数字/);
  assert.match(guidance, /byq_agent_authorize.*byq_agent_audit.*各需单独授权后立即读取.*系统自动审计.*不再自行补报/);
  assert.match(guidance, /etf_price_share_research.*不要另查.*不为已有对照数据申请补数/);
  const root = { id: 'root', ctx: {}, session: { header: { id: 'root' } } };
  hooks.get('agent/created')({ agent: root, source: 'startup' });
  assert.equal(guard({ agent: root, name: 'web_fetch' }), 'BYQ_ROLE_DENIED');
  let restricted;
  const child = { id: 'child', ctx: { preset: 'delegate-market-research', tools: { restrict: value => { restricted = value; } } },
    session: { header: { id: 'child', origin: 'subagent', parentSession: 'root', delegationDepth: 1 } } };
  hooks.get('agent/created')({ agent: child, source: 'startup' });
  assert.deepEqual(restricted, { allow: [] });
  assert.equal(guard({ agent: child, name: 'mcp__byq__byq_market_daily' }), undefined);
  assert.equal(guard({ agent: child, name: 'mcp__byq__byq_ml_training_create' }), 'BYQ_ROLE_DENIED');
  const start = args => guard({ agent: child, name: 'mcp__byq__byq_agent_run_start', arguments: args });
  assert.equal(start({role_id: 'market_researcher'}), undefined);
  assert.equal(start({role_id: 'quant_orchestrator'}), 'BYQ_ROLE_DENIED');
  assert.equal(start({role_id: 'market_researcher', parent_run_id: 'fake'}), 'BYQ_ROLE_DENIED');
  hooks.get('agent/disposed')({ agent: child });
  assert.equal(guard({ agent: child, name: 'mcp__byq__byq_market_daily' }), 'BYQ_ROLE_DENIED');
});
