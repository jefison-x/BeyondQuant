import assert from 'node:assert/strict';
import {select} from './policy.mjs';
const options = {permissions:{child:['read']},rootTools:['delegate']};
const data = {BYQ_RESEARCH_DATA_CONTINUATION_ID:'rdcontinuation_'+'a'.repeat(32)};
const task = {BYQ_CONTINUATION_RESERVATION_ID:'continuation_'+'b'.repeat(32)};
for (const [scope,operation] of [[data,'market_daily'],[task,'research_get']]) {
  assert.deepEqual(select(options,scope),{permissions:{},rootTools:
    ['agent_run_start','agent_authorize','agent_audit',operation].map(n=>'mcp__byq__byq_'+n)});
  for (const bad of ['', 'bad', 'a'.repeat(32)]) {
    assert.throws(()=>select(options,{[Object.keys(scope)[0]]:bad}));
  }
}
assert.throws(()=>select(options,{...data,...task}));
assert.ok(select(options,{}).rootTools.includes('mcp__byq__byq_data_demand_create'));
assert.deepEqual(options.rootTools,['delegate']);
console.log('PASS isolated coordinator, data and task catalogs; conflicting or invalid selectors denied');

import {apply} from './policy.mjs';
function root(env) {
  delete process.env.BYQ_RESEARCH_DATA_CONTINUATION_ID;
  delete process.env.BYQ_CONTINUATION_RESERVATION_ID;
  Object.assign(process.env,env);
  const events={};
  let guard;
  const agent={id:'root',session:{header:{id:'root'}},ctx:{}};
  apply({tools:{guard(fn){guard=fn;}},on(key,fn){events[key]=fn;},
    agentPresets:{composedPreset(){return 'byq-root';}}},options);
  events['agent/created']({agent,source:'startup'});
  return {can:name=>!guard({agent,name:'mcp__byq__byq_'+name}),
    dispose:()=>events['agent/disposed']({agent})};
}
const ordinary=root({});
assert.ok(ordinary.can('data_demand_create'));
const read=root(data);
assert.ok(read.can('market_daily'));
for (const forbidden of ['data_demand_create','research_get','agent_approval_decide','factor_compute']) {
  assert.equal(read.can(forbidden),false);
}
read.dispose();
assert.equal(read.can('market_daily'),false);
const reserved=root(task);
assert.ok(reserved.can('research_get'));
assert.equal(reserved.can('market_daily'),false);
assert.ok(root({}).can('data_demand_create'));
assert.equal(reserved.can('data_demand_create'),false);
console.log('PASS execution guard denies second demand, approval and compute; grants are per root');
for (const name of ['factor_compute','factor_job_get','strategy_validate','backtest_task_create',
  'backtest_task_get','backtest_task_execute','ml_training_create','ml_training_get',
  'agent_approval_request','agent_approval_get']) {
  assert.ok(ordinary.can(name), name);
  assert.equal(reserved.can(name),false,name);
  assert.equal(root(data).can(name),false,name);
}
for (const name of ['agent_approval_decide','strategy_approve','ml_strategy_approve',
  'factor_job_cancel','backtest_task_cancel','ml_training_cancel','strategy_export']) {
  assert.equal(ordinary.can(name),false,name);
}
console.log('PASS ordinary research writes, no cancellation or self-approval');
