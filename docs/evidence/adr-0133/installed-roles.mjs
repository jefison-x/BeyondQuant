// Run inside the unified candidate. This checks the installed policy only.
// Passing it does not prove task assignment or downstream business authority.
import {readFileSync} from 'node:fs';
import assert from 'node:assert/strict';


const patch = readFileSync('/opt/byq/profiles/byq-product.patch.yml','utf8');
const rows = patch.split('\n').filter(line=>line.startsWith('    - {"id": '))
  .map(line=>JSON.parse(line.slice(6)));
function config(id) {
  const matches = rows.filter(row=>row.id===id);
  assert.equal(matches.length,1,id);
  return matches[0].config;
}
const options = config('byq-probe-policy');
const events = {};
const path = rows.find(row=>row.id==='byq-probe-policy').name;
assert.ok(['file:///opt/byq/qualification/continuation-policy.mjs',
  'file:///opt/byq/qualification/five-policy.mjs'].includes(path));
const {apply} = await import(path);
const guards = [];
const guard = exec => guards.map(fn=>fn(exec)).find(Boolean);
apply({tools:{guard(fn){guards.push(fn);}}, agentPresets:{composedPreset:ctx=>ctx.id},
  on(event,fn){(events[event] ??= []).push(fn);}},options);
function create(id,parent) {
  const header = parent ? {id,parentSession:parent.id,origin:'subagent',delegationDepth:1} : {id};
  const agent = {id,session:{header},ctx:{id,tools:{restrict(x){assert.deepEqual(x,{allow:[]});}}}};
  for (const fn of events['agent/created']) fn({agent,source:'startup'});
  return agent;
}
const root = create('byq-root');
const required = {
  'delegate-market-research':'byq_market_daily',
  'delegate-factor-research':'byq_factor_job_get',
  'delegate-strategy-research':'byq_research_get',
  'delegate-backtest-analysis':'byq_optimization_get',
  'delegate-ml-research':'byq_ml_training_get',
};
const missing = [];
for (const [id,read] of Object.entries(required)) {
  const name = config(id).toolName;
  assert.equal(name,'byq_'+id.replaceAll('-','_'));
  const denial = guard({agent:root,name});
  if (denial) {
    assert.equal(denial,'BYQ_ROLE_DENIED');
    missing.push(id);
    continue;
  }
  const agent = create(id,root);
  if (options.roleIds) {
    const start = args=>guard({agent,name:'mcp__byq__byq_agent_run_start',arguments:args});
    const role_id = options.roleIds[id];
    assert.equal(start({role_id}),undefined);
    assert.equal(start({role_id:'quant_orchestrator'}),'BYQ_ROLE_DENIED');
    assert.equal(start({role_id,parent_run_id:'agent_run_'+'1'.repeat(32)}),'BYQ_ROLE_DENIED');
    assert.equal(guard({agent,name:'mcp__byq__byq_research_get'}),undefined);
    for (const tool of Object.values(required)) {
      if (![read,'byq_research_get'].includes(tool))
        assert.equal(guard({agent,name:'mcp__byq__'+tool}),'BYQ_ROLE_DENIED');
    }
  }
  if (guard({agent,name:'mcp__byq__'+read})) missing.push(id);
  assert.equal(guard({agent,name:'mcp__byq__byq_factor_job_cancel'}),'BYQ_ROLE_DENIED');
}
console.log(JSON.stringify({required:Object.keys(required).length,missing,
  loopbackModel:patch.includes('http://127.0.0.1:18774/v1')}));
if (missing.length) process.exitCode = 2;

// Optional diagnostic for the paired workload. A blocked root action may
// require a delegated path. Never grant the tool merely to pass this check.
if (process.argv.includes('--complex')) {
  const actions = ['byq_agent_authorize', 'byq_factor_compute', 'byq_strategy_validate',
    'byq_backtest_task_create', 'byq_ml_training_create'];
  for (const action of actions) {
    const name = 'mcp__byq__' + action;
    console.log(JSON.stringify({action,listed:patch.includes(name),
      rootGuard:guard({agent:root,name,arguments:{}}) ?? 'not-denied'}));
  }
}
