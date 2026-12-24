#!/usr/bin/env bash
# Use the installed plugin, with the pinned rc4 catalog diagnostic.
set -euo pipefail
image=${1:?candidate sha256 ID}
[[ $image =~ ^sha256:[0-9a-f]{64}$ ]]
sed -e 's/unknown global tool/unknown inherited tool/g' \
    -e 's/known global tools/known inherited tools/g' \
    -e "s|from './byq-continuation-budget.js'|from '/opt/byq/runtime/byq-continuation-budget.js'|" \
    plugins/dsh-byq/runtime/byq-continuation-budget.test.js |
  docker run --rm --pull never --network none --read-only --tmpfs /tmp:rw,mode=1777 \
    --cap-drop ALL -i --entrypoint node "$image" --input-type=module
docker run --rm --pull never --network none --read-only --cap-drop ALL -i --entrypoint node "$image" --input-type=module <<'JS'
import {apply} from '/opt/byq/qualification/continuation-policy.mjs';
import assert from 'node:assert/strict';
const env=process.env;
const opts={rootTools:['delegate'],permissions:{}};
function create() {
  let guard;
  const events={};
  const agent={id:'root',session:{header:{id:'root'}}};
  apply({agentPresets:{composedPreset:()=> 'byq-root'},tools:{guard(fn){guard=fn;}},
    on(event,fn){events[event]=fn;}},opts);
  events['agent/created']({agent,source:'startup'});
  return name=>guard({agent,name});
}
const read='mcp__byq__byq_research_get';
delete env.BYQ_CONTINUATION_RESERVATION_ID;
assert.equal(create()(read),'BYQ_ROLE_DENIED');
env.BYQ_CONTINUATION_RESERVATION_ID='malformed';
assert.throws(create,/invalid (?:task )?reservation/);
env.BYQ_CONTINUATION_RESERVATION_ID='continuation_'+'1'.repeat(32);
const check=create();
assert.equal(check(read),undefined);
for (const name of ['delegate','mcp__byq__byq_research_create','mcp__byq__byq_factor_job_cancel']) {
  assert.equal(check(name),'BYQ_ROLE_DENIED');
}
console.log('PASS reserved root catalog and invalid reservation controls');
JS
