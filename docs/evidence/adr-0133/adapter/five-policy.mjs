// Installed beside the continuation guard. The model cannot select a different
// Backend role during native child registration or supply a parent identity.
import {apply as base} from './continuation-policy.mjs';
export {name,inject} from './continuation-policy.mjs';

export function apply(ctx, options) {
  const roles = new WeakMap();
  ctx.on('agent/created', ({agent}) => {
    const preset = ctx.agentPresets.composedPreset(agent.ctx);
    if (agent.session.header.origin === 'subagent' && Object.hasOwn(options.roleIds,preset)) {
      roles.set(agent, options.roleIds[preset]);
    }
  }, {global:true});
  ctx.on('agent/disposed', ({agent}) => roles.delete(agent), {global:true});
  ctx.tools.guard(exec => {
    if (exec.name !== 'mcp__byq__byq_agent_run_start') return;
    const role = roles.get(exec.agent);
    if (!role) {
      if (exec.agent?.session.header.origin === 'subagent') return 'BYQ_ROLE_DENIED';
      return;
    }
    const args = exec.arguments;
    if (args?.role_id !== role || Object.hasOwn(args, 'parent_run_id')) return 'BYQ_ROLE_DENIED';
  });
  base(ctx,options);
}
