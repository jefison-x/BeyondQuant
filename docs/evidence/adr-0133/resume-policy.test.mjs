import assert from 'node:assert/strict';
import {test} from 'node:test';
import {randomUUID} from 'node:crypto';
import {apply} from './probe-policy.mjs';

test('resume only the pinned root and do not inherit earlier grants', () => {
  const id=randomUUID();
  const events={};
  let check;
  apply({
    tools:{guard(fn){check=fn;}},
    on(name,fn){events[name]=fn;},
    agentPresets:{composedPreset(ctx){return ctx.preset;}},
  }, {permissions:{}, rootTools:['selected_read']});
  const resume=(header,preset='byq-root')=>{
    const agent={id:header.id, session:{header},ctx:{preset}};
    events['agent/created']({agent,source:'resume'});
    return agent;
  };
  delete process.env.BYQ_NATIVE_ROOT_SESSION_ID;
  assert.throws(()=>resume({id}));
  process.env.BYQ_NATIVE_ROOT_SESSION_ID=id;
  assert.throws(()=>resume({id:randomUUID()}));
  assert.throws(()=>resume({id,delegationDepth:1}));
  assert.throws(()=>resume({id,parentSession:randomUUID(),origin:'subagent'}));
  assert.throws(()=>resume({id},'delegate-strategy-research'));
  const agent=resume({id});
  assert.equal(check({agent,name:'selected_read'}),undefined);
  assert.equal(check({agent,name:'previous_write'}),'BYQ_ROLE_DENIED');
  assert.throws(()=>resume({id}));
  events['agent/disposed']({agent});
  assert.equal(check({agent,name:'selected_read'}),'BYQ_ROLE_DENIED');
});
