// Test-only DSH plugin. These restrictions do not confer MCP or Backend authority.
export const name = 'byq-probe-policy';
export const inject = ['agentPresets', 'tools'];
export function apply(ctx, {permissions, rootTools}) {
  const grants = new WeakMap();
  let root;
  ctx.tools.guard(exec => {
    const allowed = grants.get(exec.agent);
    if (!allowed?.has(exec.name)) return 'BYQ_ROLE_DENIED';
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
  }, {global:true});
  ctx.on('agent/disposed', ({agent}) => { grants.delete(agent); }, {global:true});
}
