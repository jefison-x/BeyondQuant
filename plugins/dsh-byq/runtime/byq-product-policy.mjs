// DSH tool restrictions do not confer MCP or Backend authority.
export const name = 'byq-product-policy';
export const inject = ['agentPresets', 'tools'];
function applyGuard(ctx, {permissions, rootTools, roleIds}) {
  // rc4 native web_fetch explicitly permits intranet and loopback requests.
  // Never let profile grants or future role expansions bypass this boundary.
  const grants = new WeakMap();
  const childRoles = new WeakMap();
  let root;
  ctx.tools.guard(exec => {
    if (exec.name === 'web_fetch') return 'BYQ_ROLE_DENIED';
    const allowed = grants.get(exec.agent);
    if (!allowed?.has(exec.name)) return 'BYQ_ROLE_DENIED';
    if (exec.name === 'mcp__byq__byq_agent_run_start' && exec.agent.id !== root) {
      const role = childRoles.get(exec.agent);
      if (!role || exec.arguments?.role_id !== role || Object.hasOwn(exec.arguments, 'parent_run_id')) {
        return 'BYQ_ROLE_DENIED';
      }
    }
  });
  ctx.on('agent/created', ({agent, source}) => {
    const id = ctx.agentPresets.composedPreset(agent.ctx);
    const header = agent.session.header;
    const restoring = source === 'resume' && !root && !header.parentSession && !header.origin
      && (header.delegationDepth ?? 0) === 0 && agent.id === process.env.BYQ_NATIVE_ROOT_SESSION_ID;
    if ((!restoring && source !== 'startup') || header.id !== agent.id) throw new Error('unexpected agent');
    if (!root && !header.parentSession && !header.origin && (id === undefined || id === 'byq-root')) {
      root = agent.id;
      grants.set(agent, new Set(rootTools));
      return;
    }
    if (header.origin !== 'subagent' || header.parentSession !== root || header.delegationDepth !== 1
        || !Object.hasOwn(permissions, id)) throw new Error('unexpected child or preset');
    // Inherited tools and direct registrations are different in rc4. Drop all
    // inherited tools, then guard the signed client's own registrations too.
    agent.ctx.tools.restrict({allow: []});
    grants.set(agent, new Set(permissions[id]));
    childRoles.set(agent, roleIds?.[id]);
  }, {global:true});
  ctx.on('agent/disposed', ({agent}) => { grants.delete(agent); childRoles.delete(agent); }, {global:true});
}

// Product ACP policy. Selection is by trusted per-root metadata.
// MCP and Backend remain responsible for business authority and resource scope.

// Match the existing Backend continuation read families. Backend checks
// the exact frozen scope, version and arguments for each admitted call.
const marketReads = ['market_daily', 'market_fund_research', 'market_index_daily',
  'market_valuation', 'market_fundamentals', 'market_industry_comparison', 'market_macro_releases'];
const lifecycle = ['agent_run_start','agent_authorize','agent_audit'];
const tools = (...operations) => [...lifecycle,...operations].map(name=>'mcp__byq__byq_'+name);

export function select(options, env) {
  const data = env.BYQ_RESEARCH_DATA_CONTINUATION_ID;
  const task = env.BYQ_CONTINUATION_RESERVATION_ID;
  if (data !== undefined && task !== undefined) throw new Error('conflicting continuation scopes');
  if (data !== undefined) {
    if (!/^rdcontinuation_[0-9a-f]{32}$/.test(data)) throw new Error('invalid data continuation');
    return {permissions:{}, rootTools:tools(...marketReads)};
  }
  if (task !== undefined) {
    if (!/^continuation_[0-9a-f]{32}$/.test(task)) throw new Error('invalid task reservation');
    return {permissions:{}, rootTools:tools('research_get','backtest_task_get')};
  }
  // Ordinary roots still need a signed AgentRun, a matching Backend role
  // and any exact business approval. Keep writes outside both recovery catalogs.
  return {...options,rootTools:[...options.rootTools,
    'web_search', 'pdf_read', ...tools(
    ...marketReads,'market_session_context','market_data_capabilities',
    'data_demand_create','research_get','research_task_create',
    'agent_context','agent_roles','agent_approval_request','agent_approval_get',
    'factor_compute','factor_job_get','strategy_validate','strategy_version_create',
    'backtest_task_prepare','backtest_task_create','backtest_task_get','backtest_task_execute',
    'ml_training_create','ml_training_get'
  )]};
}

export function apply(ctx, options) {
  return applyGuard(ctx,select(options,process.env));
}
