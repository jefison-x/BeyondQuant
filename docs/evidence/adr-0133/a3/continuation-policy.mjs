// Qualification only. Narrow the root catalog during a reserved turn.
// Actual scope, task and reservation are verified by MCP and Backend.
import {apply as base} from './probe-policy.mjs';
export {name,inject} from './probe-policy.mjs';

export function apply(ctx, options) {
  const reservation=process.env.BYQ_CONTINUATION_RESERVATION_ID;
  if (reservation===undefined) return base(ctx,options);
  if (!/^continuation_[0-9a-f]{32}$/.test(reservation)) throw new Error('invalid reservation');
  return base(ctx,{permissions:{},rootTools:[
    'mcp__byq__byq_agent_run_start','mcp__byq__byq_agent_authorize',
    'mcp__byq__byq_research_get','mcp__byq__byq_agent_audit',
  ]});
}
