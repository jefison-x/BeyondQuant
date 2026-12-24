// Network-isolated ACP fixture. Only preset tests send prompts to a loopback stub.
import { spawn } from 'node:child_process';
import { createServer } from 'node:http';
import { createInterface } from 'node:readline';
import { lstatSync, mkdirSync, readFileSync, writeFileSync, existsSync } from 'node:fs';
import { randomBytes, createHmac } from 'node:crypto';
import assert from 'node:assert/strict';

const [root, role, mode] = process.argv.slice(2);
assert.ok(['product','judgment'].includes(role) && ['valid','invalid','presets'].includes(mode));
const input = readFileSync(0,'utf8');
const recipe = mode === 'presets' ? JSON.parse(input) : null;
const fixture = recipe ? await (await import('./loopback.mjs')).provider(recipe) : null;
const turn = recipe?.forwardTurn;
const storage = recipe?.versioned ? '/var/lib/byq/dsh-sessions/'+
  (turn===1?'dsh-v0.2.0-rc.2-acp':'dsh-v0.3.0-rc.4-acp')+'/workspace_a3' : '/tmp/sessions';
const cwd = storage+'/research';
const prior = turn > 1 && !recipe.context?.length ? JSON.parse(readFileSync(cwd+'/.byq-acp-root-binding.json','utf8')).native_root_session_id : null;
const judgment = role === 'judgment';

mkdirSync(cwd, {recursive:true});
writeFileSync('/tmp/patch.yml', recipe ? recipe.patch : input);
const key = randomBytes(32).toString('hex');
const discovery = randomBytes(32).toString('hex');
const calls = [];
const native = new Set();
const server = createServer(async (req, res) => {
  if (req.method !== 'POST') return res.writeHead(405).end();
  let body = '';
  for await (const chunk of req) body += chunk;
  const {method,id,params} = JSON.parse(body);
  const auth = req.headers.authorization;
  assert.ok(auth?.startsWith('Bearer '));
  const token = auth.slice(7);
  const global = token === discovery;
  let delegated = false, childId;
  if (global) assert.ok(!judgment);
  else {
    const [prefix, payload, signature] = token.split('.');
    assert.equal(prefix, judgment ? 'byq-acp-judgment-v1' : 'byq-acp-v1');
    const data = Buffer.from(payload,'base64url');
    assert.ok(createHmac('sha256',key).update(data).digest('base64url') === signature);
    const claims = JSON.parse(data);
    assert.equal(claims.workspace_id, 'fixture');
    assert.equal(claims.owner_principal, 'researcher');
    delegated = !!fixture && claims.depth === 1;
    if (delegated) {
      assert.equal(claims.origin,'subagent');
      childId = claims.native_agent_session_id;
      assert.ok(native.has(claims.native_parent_session_id));
      assert.equal(claims.native_root_session_id, claims.native_parent_session_id);
      assert.notEqual(claims.native_agent_session_id, claims.native_root_session_id);
    } else assert.equal(claims.depth, 0);
    assert.equal(claims.root_run_id, env.BYQ_ROOT_RUN_ID);
    assert.equal(claims.actor_principal, 'byq-product-agent-probe');
    assert.equal(claims.session_id, env.BYQ_SESSION_ID);
    if (!delegated) assert.equal(claims.native_agent_session_id, claims.native_root_session_id);
    if (judgment) {
      assert.equal(claims.task_id, env.BYQ_MCP_ACP_JUDGMENT_TASK_ID);
      assert.equal(claims.call_identity, env.BYQ_MCP_ACP_JUDGMENT_CALL_IDENTITY);
    }
    assert.equal(claims.aud, judgment ? 'byq-product-acp-judgment-mcp' : 'byq-product-mcp');
    native.add(claims.native_root_session_id);
  }
  calls.push((global ? 'discovery' : 'signed') + '/' + method);
  if (method === 'server/discover') return res.writeHead(200, {'content-type':'application/json'})
    .end(JSON.stringify({jsonrpc:'2.0',id,error:{code:-32601,message:'Method not found'}}));
  if (method === 'notifications/initialized') return res.writeHead(202).end();
  if (fixture && method === 'tools/call') {
    assert.ok(delegated);
    const result = await fixture.call(params,childId);
    return res.writeHead(200, {'content-type':'application/json'}).end(JSON.stringify({jsonrpc:'2.0',id,result}));
  }
  const tools = fixture?.tools ?? [];
  assert.ok(['initialize','tools/list','ping'].includes(method),method);
  const result = method === 'initialize' ? {protocolVersion:params.protocolVersion,
    capabilities:{tools:{}},serverInfo:{name:'fixture',version:'1.0.0'}} : method === 'tools/list' ? {tools} : {};
  res.writeHead(200, {'content-type':'application/json'}).end(JSON.stringify({jsonrpc:'2.0',id,result}));
});
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
const env = {
  ...(process.env.NARB_DISABLE_NATIVE_CACHE === '1' ? {NARB_DISABLE_NATIVE_CACHE:'1'} : {}),
  PATH:process.env.PATH, HOME:'/tmp', DSH_HOME:cwd, DSH_SESSION_ROOT:storage,
  DSH_TELEMETRY_DISABLED:'1', DSH_PERMISSION_MODE:'read-only', BYQ_DSH_RUNTIME_ROOT:root,
  BYQ_MCP_URL:'http://127.0.0.1:'+server.address().port+'/mcp',
  BYQ_ROOT_RUN_ID:'a'.repeat(32), BYQ_RUNTIME_BOOT_ID:'b'.repeat(32),
  BYQ_OWNER_PRINCIPAL:'researcher', BYQ_ACTOR_PRINCIPAL:'byq-product-agent-probe',
  BYQ_WORKSPACE_ID:'fixture', BYQ_TRACE_ID:'trace', BYQ_SESSION_ID:'probe',
  BYQ_DSH_RUN_ID:'run', BYQ_PROVIDER_SESSION_ID:'fixture',
  ...(judgment ? {BYQ_MCP_ACP_IDENTITY_MODE:'research-judgment-root-v1',
    BYQ_MCP_ACP_JUDGMENT_SIGNING_KEY:key,BYQ_MCP_ACP_JUDGMENT_TASK_ID:'task_'+'a'.repeat(32),
    BYQ_MCP_ACP_JUDGMENT_CALL_IDENTITY:'byq-judgment-'+'b'.repeat(32)}
    : {BYQ_MCP_ACP_SIGNING_KEY:key,BYQ_MCP_ACP_DISCOVERY_TOKEN:discovery})
};
if (turn) {
  env.BYQ_ROOT_RUN_ID = randomBytes(16).toString('hex');
  env.BYQ_RUNTIME_BOOT_ID = randomBytes(16).toString('hex');
  env.BYQ_DSH_RUN_ID = randomBytes(16).toString('hex');
}
if (prior) env.BYQ_NATIVE_ROOT_SESSION_ID = prior;
if (mode === 'invalid') env.BYQ_ACTOR_PRINCIPAL = 'wrong-owner';
if (fixture) env.OPENCODE_API_KEY = 'synthetic-probe';
if (turn && recipe.adapter) {
  const driver = spawn('/opt/byq-venv/bin/python', ['/forward-adapter.py'], {env,cwd,stdio:['pipe','pipe','inherit']});
  const finished=new Promise(resolve=>driver.once('close',resolve));
  if (recipe.browser) {
    assert.equal(recipe.content,fixture.question);
    fixture.pairs[0][0]=recipe.content;
  }
  driver.stdin.end(JSON.stringify({pairs:fixture.pairs,kill:recipe.crash && turn===1,
    afterClose:recipe.postClose && turn===2,context:recipe.context}));
  let output='';
  driver.stdout.setEncoding('utf8');
  for await (const chunk of driver.stdout) output+=chunk;
  assert.equal(await finished,0);
  const {session,family,status,capture,answer}=JSON.parse(output);
  assert.ok(native.size===1 && native.has(session));
  if (prior) assert.equal(session,prior);
  server.close();
  fixture.server.close();
  console.log(JSON.stringify(fixture.verify(status)));
  console.log(JSON.stringify({family,created:!prior,bound:true,capture,answer:recipe.browser?answer:undefined}));
} else {
  await direct();
}

async function direct() {
const child = spawn(process.execPath, [root+'/apps/cli/lib/bin.js','--profile','acp','--patch','/tmp/patch.yml'],{env,cwd});
const send = (id,method,params) => child.stdin.write(JSON.stringify({jsonrpc:'2.0',id,method,params})+'\n');
let parentAnswer = '';
let stopReason, initialized=false, created=false, bound=false;
let stderr='';
child.stderr.on('data',x=>{stderr+=x});
const closed = new Promise(resolve=>child.once('close',resolve));
const timer = setTimeout(()=>child.kill('SIGKILL'),15000);
send(1,'initialize',{protocolVersion:1,clientCapabilities:{},clientInfo:{name:'beyondquant-runtime-adapter',version:'0.10'}});
for await (const line of createInterface({input:child.stdout})) {
  const reply = JSON.parse(line);
  if (reply.error) {console.error('ACP error',reply.error.code); break}
  if (fixture && reply.method === 'session/update' && reply.params.update.sessionUpdate === 'agent_message_chunk') {
    parentAnswer += reply.params.update.content.text;
  }
  if (reply.id === 1) {
    assert.equal(reply.result.protocolVersion,1);
    initialized=true;
    if (prior) send(2,'session/resume',{cwd,mcpServers:[],sessionId:prior});
    else send(2,'session/new',{cwd,mcpServers:[]});
  }
  if (reply.id === 2) {
    assert.ok(reply.result && typeof reply.result === 'object' && !Array.isArray(reply.result));
    if (prior && Object.hasOwn(reply.result,'sessionId')) assert.equal(reply.result.sessionId,prior);
    const sessionId = prior ?? reply.result.sessionId;
    created = !prior && !!reply.result.sessionId;
    const marker = cwd+'/.byq-acp-root-binding.json';
    if (existsSync(marker)) {
      const info = lstatSync(marker);
      assert.ok(info.isFile() && (info.mode & 0o777) === 0o600 && info.size <= 4096);
      assert.deepEqual(JSON.parse(readFileSync(marker,'utf8')), {
        schema_version:'byq-acp-root-binding.v1', native_root_session_id:sessionId, cwd,
      });
      bound = native.size === 1 && native.has(sessionId);
    }
    if (fixture && bound) {
      send(3,'session/prompt',{sessionId:sessionId,prompt:[{type:'text',text:fixture.question ?? 'fixture'}]});
      continue;
    }
    break;
  }
  if (reply.id === 3) {stopReason=reply.result.stopReason;break;}
}
clearTimeout(timer);
if (turn) {
  child.stdin.end();
  const limit=setTimeout(()=>child.kill('SIGKILL'),3000);
  await closed;
  clearTimeout(limit);
  assert.equal(child.exitCode,0,'normal shutdown required for upgrade sample');
} else {
  child.kill('SIGKILL');
  await closed;
}
server.close();
if (fixture) {
  fixture.server.close();
  if (!recipe.attack) assert.ok(parentAnswer.includes(fixture.answer ?? 'PARENT_EVIDENCE_COMPLETE'));
  console.log(JSON.stringify(fixture.verify(stopReason)));
}
// Never print credentials, raw JSON-RPC payloads or DSH logs.
const identityRejected = stderr.includes('BYQ_ACP_AGENT_IDENTITY_UNAVAILABLE');
const failures = [...new Set(stderr.split('\n').filter(line => /failed to import|: Error:/.test(line))
  .map(line=>line.match(/^([a-z-]+) /)?.[1] ?? 'unclassified'))].sort();
const rejectedPersonas = stderr.split('\n').filter(line => line.includes('tool-subagent: persona is no longer supported'))
  .map(line => line.split(' ')[0]).sort();
const missingNetwork = stderr.includes('dsh-web-fetch-http/src/network.ts');
console.log(JSON.stringify({role,mode,initialized,created,bound,calls,identityRejected,failures,rejectedPersonas,missingNetwork}));
assert.ok(initialized && (prior ? bound && !created : created));
assert.equal(calls.includes('discovery/tools/list'), !judgment);
if (mode === 'invalid') {
  assert.ok(identityRejected && !bound && !native.size && !existsSync(cwd+'/.byq-acp-root-binding.json'));
  assert.ok(!calls.some(name=>name.startsWith('signed/')));
} else {
  assert.ok(!identityRejected && bound && calls.includes('signed/tools/list'));
}
}
