// Isolated rc4 Product candidate. Selection is by trusted per-root metadata.
// MCP and Backend remain responsible for business authority and resource scope.
import {apply as base} from '../probe-policy.mjs';
export {name,inject} from '../probe-policy.mjs';

const lifecycle = ['agent_run_start','agent_authorize','agent_audit'];
const tools = (...operations) => [...lifecycle,...operations].map(name=>'mcp__byq__byq_'+name);

export function select(options, env) {
  const data = env.BYQ_RESEARCH_DATA_CONTINUATION_ID;
  const task = env.BYQ_CONTINUATION_RESERVATION_ID;
  if (data !== undefined && task !== undefined) throw new Error('conflicting continuation scopes');
  if (data !== undefined) {
    if (!/^rdcontinuation_[0-9a-f]{32}$/.test(data)) throw new Error('invalid data continuation');
    return {permissions:{}, rootTools:tools('market_daily')};
  }
  if (task !== undefined) {
    if (!/^continuation_[0-9a-f]{32}$/.test(task)) throw new Error('invalid task reservation');
    return {permissions:{}, rootTools:tools('research_get')};
  }
  // Ordinary roots still need a signed AgentRun, a matching Backend role
  // and any exact business approval. Never expand either recovery catalog.
  return {...options,rootTools:[...options.rootTools,...tools(
    'market_daily','data_demand_create','research_get','research_task_create',
    'agent_context','agent_roles','agent_approval_request','agent_approval_get',
    'factor_compute','factor_job_get','strategy_validate',
    'backtest_task_prepare','backtest_task_create','backtest_task_get','backtest_task_execute',
    'ml_training_create','ml_training_get'
  )]};
}

export function apply(ctx, options) {
  return base(ctx,select(options,process.env));
}
