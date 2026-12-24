// The session headers are fixture inputs. The BYQ plugin owns claim creation and signing.
import assert from 'node:assert/strict';
import {readFileSync, mkdirSync} from 'node:fs';
const {installProductAcpIdentity} = await import(process.env.PROBE_REQUIRE_RC4
  ? '/opt/byq/runtime/byq-acp-mcp-identity.js' : '/identity/byq-acp-mcp-identity.js');

const [context, child, task, peer, , , foreign, , extra, role] = JSON.parse(readFileSync(0, 'utf8'));
const authority = await fetch('http://127.0.0.1:8400/internal/runtime/authority').then(r => r.json());
const resumed = process.argv[2] === 'second';
assert.equal(authority.status, 'ready');
assert.equal(authority.boot_id !== child.runtime_boot_id, resumed);
const root = child.native_root_session_id;
const cwd = '/tmp/sessions/task';
mkdirSync(cwd, {recursive:true});
process.chdir(cwd);
const env = {
  DSH_SESSION_ROOT:'/tmp/sessions', DSH_HOME:cwd,
  BYQ_MCP_URL:'http://127.0.0.1:8300/mcp/v1',
  BYQ_MCP_ACP_SIGNING_KEY:'isolated-signing-key-2026-research-only',
  BYQ_MCP_ACP_DISCOVERY_TOKEN:'isolated-discovery-token-2026-research-only',
  BYQ_RUNTIME_BOOT_ID:authority.boot_id, BYQ_ROOT_RUN_ID:child.root_run_id,
  BYQ_OWNER_PRINCIPAL:context['x-byq-owner-principal'],
  BYQ_WORKSPACE_ID:context['x-byq-workspace-id'],
  BYQ_SESSION_ID:context['x-byq-session-id'], BYQ_TRACE_ID:context['x-byq-trace-id'],
  BYQ_DSH_RUN_ID:context['x-byq-dsh-run-id'], BYQ_ACTOR_PRINCIPAL:context['x-byq-actor-principal'],
};
if (resumed) env.BYQ_NATIVE_ROOT_SESSION_ID = root;
const handlers = new Map();
const header = {id:root, cwd};
const ctx = {on:(name, fn)=>handlers.set(name,fn), sessions:{get:id=>id===root?{header}:undefined}};
await installProductAcpIdentity(ctx, {maxDepth:1}, {env, McpClient:{apply(){}}});
async function created(header) {
  let config;
  const agent = {id:header.id, session:{header}, ctx:{plugin:async (_, value)=>{config=value;}}};
  await handlers.get('agent/created')({agent,source:resumed && header.id===root ? 'resume' : 'startup'});
  assert.ok(config.headers.Authorization.startsWith('Bearer byq-acp-v1.'));
  return config;
}
await created(header);
for (const who of [child,peer]) {
  const config = await created({id:who.native_agent_session_id, cwd,
    parentSession:root, origin:'subagent', delegationDepth:1});
  for (const id of [task,foreign,extra]) {
    const response = await fetch(config.url, {method:'POST', signal:AbortSignal.timeout(8000),
      headers:{...config.headers, 'Content-Type':'application/json', Accept:'application/json, text/event-stream'},
      body:JSON.stringify({jsonrpc:'2.0',id:crypto.randomUUID(),method:'tools/call',
        params:{name:'byq_research_get', arguments:{entity_type:'research_task', entity_id:id}}})});
    assert.equal(response.status,200);
    const text = await response.text();
    const {result} = JSON.parse(text.startsWith('event:') ? text.split('\n').find(s=>s.startsWith('data:')).slice(5) : text);
    const data = JSON.parse(result.content[0].text);
    if (who === child && id === task) {
      assert.equal(!!result.isError,false);
      assert.equal(data.task_id,task);
      assert.equal(data.owner_principal,env.BYQ_OWNER_PRINCIPAL);
    } else {
      assert.equal(result.isError,true);
      assert.deepEqual(data,{service:'beyondquant-mcp',status:'error',backend:{status:'acp_ingress_observation_unavailable'}});
    }
  }
}
console.log('PASS BYQ identity plugin issued child tokens, allowed only assigned read', role, process.argv[2]);
