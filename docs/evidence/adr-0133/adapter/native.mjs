// Real DSH ACP and signed MCP, with only model transport redirected to loopback.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {readFileSync, writeFileSync, existsSync, mkdirSync} from 'node:fs';
import {createServer} from 'node:http';
import {createInterface} from 'node:readline';
import {setTimeout as delay} from 'node:timers/promises';
const {role,ctx,root,key,resource:[tool,args]} = JSON.parse(readFileSync(0,'utf8'));
const patch = readFileSync('/opt/byq/profiles/byq-product.patch.yml','utf8');
const config = JSON.parse(patch.split("    - id: byq-product-policy")[1].split("      config: ")[1].split("\n")[0]);
const delegate = 'byq_'+Object.keys(config.roleIds).find(k=>config.roleIds[k]===role).replaceAll('-','_');
const cwd='/tmp/native-sessions/new';
mkdirSync(cwd,{recursive:true});
writeFileSync('/tmp/native.yml',patch.replaceAll('https://opencode.ai/zen/go/v1','http://127.0.0.1:18774/v1'));
const env = {PATH:process.env.PATH,HOME:'/tmp',DSH_HOME:cwd,DSH_SESSION_ROOT:'/tmp/native-sessions',
  DSH_TELEMETRY_DISABLED:'1',DSH_PERMISSION_MODE:'read-only',BYQ_DSH_RUNTIME_ROOT:'/opt/dsh-runtime',
  BYQ_MCP_URL:'http://127.0.0.1:8300/mcp/v1',BYQ_ROOT_RUN_ID:root,BYQ_PROVIDER_SESSION_ID:'fixture',
  BYQ_MCP_ACP_SIGNING_KEY:'isolated-signing-key-2026-research-only',
  BYQ_MCP_ACP_DISCOVERY_TOKEN:'isolated-discovery-token-2026-research-only',
  OPENCODE_API_KEY:'fixture',NARB_DISABLE_NATIVE_CACHE:'1'};
for (const [k,v] of Object.entries(ctx)) env[k.slice(2).replaceAll('-','_').toUpperCase()] = v;
async function wait(marker) {
  for(let i=0;i<200;i++) {
    if(existsSync('/tmp/'+marker)) return;
    await delay(100);
  }
  throw Error(marker);
}
let steps=0, verified=false, scope;
const prefix='mcp__byq__';
const server=createServer(async(req,res)=>{
  assert.equal(req.url,'/v1/chat/completions');
  let raw='';
  for await(const c of req) raw+=c;
  const body=JSON.parse(raw);
  const names=body.tools.map(t=>t.function.name);
  const results=body.messages.filter(m=>m.role==='tool');
  const parent=names.includes(delegate);
  const last=results.at(-1)?.content ?? '';
  const n=results.length;
  assert.ok(++steps<=15);
  let name,params,answer;
  console.log('step',steps,parent?'root':'child',n);
  if(!n){
    name=prefix+'byq_agent_run_start';
    params={role_id:'quant_orchestrator',idempotency_key:parent?key:'invalid-child-role'};
  } else if(parent) {
    const publicTools = role==='market_researcher';
    if (n===1) assert.ok(last.includes('agent_run_'),last.slice(0,180));
    if(publicTools && n===1) {
      name='pdf_read';params={url:'http://127.0.0.1/private.pdf',pages:[1]};
    } else if(publicTools && n===2) {
      assert.doesNotMatch(last,/BYQ_ROLE_DENIED/);
      assert.match(last,/blocked|public|private|not allowed|forbidden/i);
      name='web_fetch';params={url:'http://127.0.0.1/private'};
    } else if(n===(publicTools?3:1)) {
      if(publicTools) {
        assert.match(last,/BYQ_ROLE_DENIED/);
        console.log('PASS pinned PDF refused private target and native HTTP was denied');
      }
      name=delegate;params={description:'read assigned resource',prompt:'read assigned resource'};
    } else if(JSON.stringify(body.messages).includes('CHILD_VERIFIED')) answer='PARENT_VERIFIED';
    else answer='waiting';
  } else if(n===1) {
    assert.match(last,/BYQ_ROLE_DENIED/);
    name=prefix+'byq_agent_run_start';
    params={role_id:role,idempotency_key:'native-child'};
  } else if(n===2) {
    assert.ok(last.includes('agent_run_'),last.slice(0,180));
    await wait('assigned');
    const run=JSON.parse(last).run;
    assert.equal(run.role_id,role);
    assert.equal(run.status,'active');
    const resource_type = {market_researcher:'market_data',factor_researcher:'factor_job',
      strategy_researcher:'research_task',backtest_analyst:'optimization_job',ml_researcher:'ml_training_run'}[role];
    scope={run_id:run.run_id,action:tool,resource_type,
      resource_id:args.job_id ?? args.training_run_id ?? args.entity_id ?? args.ts_code};
    name=prefix+'byq_agent_authorize';params=scope;
  } else if(n===3) {
    const decision=JSON.parse(last).authorization;
    assert.ok(decision?.authorized && decision.action===tool && decision.run_id===scope.run_id,last.slice(0,180));
    name=prefix+tool;params=args;
  } else if(n===4) {
    const id=args.job_id ?? args.training_run_id ?? args.entity_id ?? args.ts_code;
    assert.ok(last.includes(id) && !last.includes('acp_ingress_observation_unavailable'),last.slice(0,180));
    if (tool === 'byq_market_daily') assert.ok(last.includes('10.5') && last.includes('live_provider_called'));
    else if (tool !== 'byq_research_get') assert.match(last,/"status":"(?:cancelled|CANCELLED)"/);
    else assert.ok(last.includes('ACP proof test'));
    name=prefix+'byq_agent_audit';params={...scope,outcome:'success'};
  } else if(n===5) {
    assert.equal(JSON.parse(last).status,'ok');
    await wait('withdrawn');
    name=prefix+tool;params=args;
  } else {
    assert.ok(last.includes('acp_ingress_observation_unavailable'),last.slice(0,180));
    verified=true;
    answer='CHILD_VERIFIED';
  }
  if(name) assert.ok(names.includes(name),name);
  const delta=name?{tool_calls:[{index:0,id:'call-'+steps,type:'function',function:{name,arguments:JSON.stringify(params)}}]}:{content:answer};
  res.writeHead(200,{'Content-Type':'text/event-stream'});
  for(const [chunk,reason] of [[{role:'assistant'},null],[delta,null],[{},name?'tool_calls':'stop']])
    res.write('data: '+JSON.stringify({id:'r'+steps,object:'chat.completion.chunk',created:1,model:'deepseek-v4.1-flash',choices:[{index:0,delta:chunk,finish_reason:reason}]})+'\n\n');
  res.end('data: [DONE]\n\n');
});
await new Promise(r=>server.listen(18774,'127.0.0.1',r));
const child=spawn(process.execPath,['/opt/dsh-runtime/apps/cli/lib/bin.js','--profile','acp','--patch','/tmp/native.yml'],{env,cwd});
child.stderr.resume();
const send=(id,method,params)=>child.stdin.write(JSON.stringify({jsonrpc:'2.0',id,method,params})+'\n');
let text='', done=false;
const limit=setTimeout(()=>child.kill('SIGKILL'),55000);
send(1,'initialize',{protocolVersion:1,clientCapabilities:{},clientInfo:{name:'beyondquant-runtime-adapter',version:'0.10'}});
for await(const line of createInterface({input:child.stdout})) {
  const msg=JSON.parse(line);
  assert.equal(msg.error?.code,undefined);
  if(msg.id===1) send(2,'session/new',{cwd,mcpServers:[]});
  if(msg.id===2) send(3,'session/prompt',{sessionId:msg.result.sessionId,prompt:[{type:'text',text:'read assigned resource'}]});
  if(msg.params?.update?.sessionUpdate==='agent_message_chunk') text+=msg.params.update.content.text;
  if(msg.id===3){done=msg.result.stopReason==='end_turn';break;}
}
clearTimeout(limit);
child.stdin.end();
server.close();
assert.ok(done && verified && text.includes('PARENT_VERIFIED'));
console.log('PASS native ACP signed MCP assigned read and withdrawal',role);
