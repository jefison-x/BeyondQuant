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
      'mcp__byq__byq_market_industry_comparison', 'mcp__byq__byq_market_macro_releases', 'mcp__byq__byq_market_series',
      'mcp__byq__byq_market_data_capabilities'] });
  for (const suffix of ['fund_research', 'index_daily', 'valuation', 'fundamentals',
                        'industry_comparison', 'macro_releases', 'series', 'session_context', 'data_capabilities']) {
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
    '96bd7ec85288e9c5615f09bd0cd0008199305d940b32fd7d497bd0ef0a0ed115');
  assert.match(guidance, /disclosure_date.*forecast.*express.*fina_audit.*fina_mainbz.*不支持 ALL/);
  assert.match(guidance, /financial_tables.*基期.*杜邦.*income.*balancesheet.*compare_version.*报告期交集/);
  assert.match(guidance, /macro_local.*catalog=.*macro.*fields.*metric/);
  assert.match(guidance, /compare_metric.*左减右.*include_baseline.*auxiliary.*贷款余额/);
  assert.match(guidance, /historical_provider_code.*未提供逐股贡献和权重/);
  assert.match(guidance, /eligible_on=.*不传当前 status/);
  assert.match(guidance, /raw_base_members.*ineligible_at_base.*两端有效名单差集/);
  assert.match(guidance, /读取汇总广度.*offset.*limit/);
  assert.match(guidance, /历史分区为空.*完整性未核实/);
  assert.match(guidance, /官方接口页.*独立权限表/);
  assert.match(guidance, /专项份额与规模.*实时行情/);
  assert.match(guidance, /fund_share.*etf_share_size/);
  assert.match(guidance, /当前正文.*未核实/);
  assert.match(guidance, /未证实项/);
  assert.match(guidance, /仅问供应商公开套餐.*web_search.*无需启动内部业务研究/);
  assert.match(guidance, /单独调用 byq_agent_run_start.*不与业务工具并发/);
  const managedReads = guidance.split('\n').find(line => line.includes('以下工具可用时直接调用'));
  for (const name of ['data_capabilities', 'session_context', 'series', 'index_daily',
                      'fund_research', 'macro_releases', 'industry_comparison']) {
    assert.match(managedReads, new RegExp('byq_market_' + name + '\\b'));
  }
  assert.match(managedReads, /MCP 逐次授权和审计，不调用 byq_agent_authorize 或 byq_agent_audit/);
  assert.doesNotMatch(guidance, /最低\s*\d+\s*积分|\d{6}\.(?:SH|OF)|20\d{2}-\d{2}-\d{2}/);
  assert.match(guidance, /answer_guidance.*未配置.*不承诺/);
  assert.match(guidance, /追问.*重新.*byq_market_data_capabilities/);
  assert.match(guidance, /asset_status.*stock_basic.*日线/);
  assert.match(guidance, /连接测试.*入库/);
  assert.match(guidance, /刚才做过测试.*不推断存在更新的测试/);
  assert.match(guidance, /连接测试只支持.*日线请求.*不支持逐个测试其他接口/);
  assert.match(guidance, /symbol.*不得替换/);
  assert.match(guidance, /byq_market_series.*not_prepared.*byq_data_demand_create.*market_series/);
  assert.match(guidance, /场内场外基金选基.*业绩、经理分析或推荐.*endpoint=fund_screen/);
  assert.match(guidance, /已存历史范围.*byq_market_data_capabilities.*catalog.*total 和 counts.*场内用 market=E.*ETF、LOF/);
  assert.match(guidance, /只读已发布的共享库存.*不申请补数.*不调用 fund_screen/);
  assert.match(guidance, /名称含.*name_contains.*仅匹配名称/);
  assert.match(guidance, /明确查清单.*首屏代码和名称.*limit=10.*列完本页再按需翻页/);
  assert.match(guidance, /更换目录或任何过滤条件.*offset=0.*省略 version.*同一查询.*复用原 version.*版本变更.*省略 version/);
  assert.match(guidance, /场内全部.*场外全部.*场内ETF#全部.*场内全部#深度.*后台分批.*global_ranking.*excluded_count/);
  assert.match(guidance, /多年申万一级.*完整起止日期.*后台自动分段.*coverage.*comparison_metrics/);
  assert.match(guidance, /每批最多 40 只.*实际筛选区间、排序依据、候选池规模和缺口/);
  assert.match(guidance, /ETF、LOF、QDII、股票型、混合型、债券型或货币型.*主题后缀.*symbol 和补数 symbols 项完全相同/);
  assert.match(guidance, /当前目录不能证明历史时点基金池.*不断言现任或共同管理/);
  assert.match(guidance, /完整起止日期.*后台自动分段.*自行拆单/);
  assert.match(guidance, /全区间 analysis.*不需翻页.*integrity.status.*missing_count/);
  assert.match(guidance, /基准对比.*dates_sha256/);
  assert.doesNotMatch(guidance, /证券最多60天|宏观最多366天/);
  assert.match(guidance, /因子变化认定拆分.*报告期末当作发布日期/);
  assert.match(guidance, /核验日期.*摘要.*未核实/);
  assert.match(guidance, /最低积分.*该接口页.*单次行数.*频次升级档.*省略猜测数字/);
  assert.match(guidance, /仅在 purpose=research 且 scope_kind=capability 时直接调用 byq_data_demand_create.*逐次授权和审计/);
  assert.match(guidance, /其余 BYQ 领域工具仍逐项完成显式授权、调用和审计/);
  assert.doesNotMatch(guidance, /重新授权|授权 resource_id|market_data\/catalog/);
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

test('data continuation admits catalog reads but refuses the unfiltered capability call', (t) => {
  const before = process.env.BYQ_RESEARCH_DATA_CONTINUATION_ID;
  process.env.BYQ_RESEARCH_DATA_CONTINUATION_ID = 'rdcontinuation_' + 'a'.repeat(32);
  t.after(() => {
    if (before === undefined) delete process.env.BYQ_RESEARCH_DATA_CONTINUATION_ID;
    else process.env.BYQ_RESEARCH_DATA_CONTINUATION_ID = before;
  });
  const hooks = new Map();
  let guard;
  let guidance;
  const ctx = { systemPrompt: { context: entry => { guidance = entry.text(); } },
    tools: { guard: fn => { guard = fn; } }, on: (name, fn) => hooks.set(name, fn),
    agentPresets: { composedPreset: () => undefined } };
  apply(ctx, { rootTools: [], permissions: {} });
  const agent = { id: 'root', ctx: {}, session: { header: { id: 'root' } } };
  hooks.get('agent/created')({ agent, source: 'startup' });
  const name = 'mcp__byq__byq_market_data_capabilities';
  assert.equal(guard({ agent, name, arguments: {} }), 'BYQ_ROLE_DENIED');
  assert.equal(guard({ agent, name, arguments: { catalog: { dataset: 'history' } } }), undefined);
  assert.equal(guard({ agent, name: 'mcp__byq__byq_data_demand_create' }), 'BYQ_ROLE_DENIED');
  assert.match(guidance, /直接读取 byq_market_data_capabilities，必须传 catalog.*不触发补数/);
  assert.match(guidance, /MCP 逐次授权和审计，不调用 byq_agent_authorize 或 byq_agent_audit/);
  assert.doesNotMatch(guidance, /market_data\/catalog|byq_data_demand_create/);
});
