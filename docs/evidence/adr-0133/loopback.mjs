// Scripted model/MCP responses for disposable, offline ACP containers only.
import {randomUUID} from 'node:crypto';
import {createServer} from 'node:http';
import assert from 'node:assert/strict';

const scenarios = {
  'delegate-factor-research': ['byq_factor_compute','byq_factor_job_get','byq_experiment_compare'],
  'delegate-backtest-analysis': ['byq_optimization_get','byq_experiment_compare'],
  'delegate-market-research': ['byq_market_daily'],
  'delegate-strategy-research': ['byq_research_get'],
  'delegate-ml-research': ['byq_ml_training_get'],
};
// The cancel is outside the role. Context is a role capability deliberately
// withheld for these tasks, testing a narrower grant within the same role.
const deniedTools = ['byq_factor_job_cancel','byq_agent_context'];
const prefix = 'mcp__byq__';
const task = 'task_' + '1'.repeat(32);
const factorJob = 'factorjob_' + '2'.repeat(32);
const original = {task_id:task, idempotency_key:'compute-once'};
const inputs = {
  byq_factor_compute:{...original, trace_id:'trace', as_of_date:'20260815',
    factor:{name:'daily_return',version:'1',lookback:1}},
  byq_factor_job_get:{job_id:factorJob},
  byq_factor_job_cancel:{job_id:factorJob},
  byq_agent_context:{},
  byq_optimization_get:{job_id:'optimizationjob_' + '3'.repeat(32)},
  byq_market_daily:{ts_code:'000001.SZ',trade_date:'20260814'},
  byq_research_get:{entity_type:'research_task',entity_id:task},
  byq_ml_training_get:{training_run_id:'mlrun_' + '4'.repeat(32)},
  byq_experiment_compare:{task_id:task,experiment_a_id:'experiment_'+'5'.repeat(32),
    experiment_b_id:'experiment_'+'6'.repeat(32),metric:'return'},
};

export async function provider({entry,tasks,five=false,boundRole,attack,lost,forwardTurn,extra=0,crash=false,browser=false,postClose=false,pending=false,instruction,task,ready}) {
  if (forwardTurn) return forward(forwardTurn,extra,crash,browser,postClose,pending,instruction,task,ready);
  if (entry === 'parallel') return parallel(tasks,five);
  const [{rootTool,persona}] = tasks;
  const expected = five ? ['byq_agent_run_start','byq_research_get', ...scenarios[entry].filter(name=>
    !['byq_research_get','byq_factor_compute','byq_experiment_compare'].includes(name))] : scenarios[entry];
  assert.ok(expected && persona.length > 0);
  const argsFor = name => name === 'byq_agent_run_start' ?
    {role_id:boundRole,idempotency_key:'role-check'} : lost && name === 'byq_factor_job_get' ? original : inputs[name];
  const executed = [];
  let childId, denied = false, received = false, sent = false, turns = 0;
  const server = createServer(async (req,res) => {
    assert.equal(req.url,'/v1/chat/completions');
    let raw = '';
    for await (const chunk of req) raw += chunk;
    const body = JSON.parse(raw);
    const tools = body.tools.map(t=>t.function.name);
    const messages = JSON.stringify(body.messages);
    const results = body.messages.filter(m=>m.role==='tool');
    const child = !tools.includes(rootTool);
    turns++;
    assert.ok(turns <= 12);
    let tool, args = {};
    if (!child) {
      if (!sent) {
        sent = true;
        tool = rootTool;
        args = {description:'research check',prompt:'process the fixture research task'};
        if (attack) args.agent_preset = 'byq-root';
      } else if (attack) {
        assert.match(JSON.stringify(results), /preset|unknown|unexpected|invalid/i);
        denied = true;
      } else if (messages.includes('CHILD_EVIDENCE_COMPLETE')) {
        received = true;
      }
    } else {
      assert.ok(!attack);
      assert.ok(body.messages.some(m=>JSON.stringify(m).includes(JSON.stringify(persona.slice(0,50)).slice(1,-1))));
      assert.ok(!tools.some(name=>name.startsWith('byq_delegate_') || name==='subagent'));
      const index = results.length;
      if (index > 0 && index <= expected.length) {
        assert.ok(JSON.stringify(results.at(-1)).includes('receipt-'+expected[index-1]));
      }
      if (index > expected.length) {
        assert.match(JSON.stringify(results.at(-1)),/BYQ_ROLE_DENIED/);
      }
      if (index < expected.length + deniedTools.length) {
        tool = prefix + [...expected,...deniedTools][index];
        assert.ok(tools.includes(tool));
        const name = tool.slice(prefix.length);
        args = argsFor(name);
        if (!five && name === 'byq_factor_job_get') {
          const receipt = JSON.parse(results.at(-1).content);
          args = lost ? receipt.reconciliation.arguments : {job_id:receipt.job_id};
        }
      } else {
        assert.equal(index, expected.length + deniedTools.length);
        denied = true;
      }
    }
    reply(res, turns, tool ? [{name:tool,args}] : [],
      child ? 'CHILD_EVIDENCE_COMPLETE' : received ? 'PARENT_EVIDENCE_COMPLETE' : 'waiting');
  });
  await new Promise(resolve=>server.listen(18774,'127.0.0.1',resolve));
  return {
    server,
    // Deliberately over-advertise a forbidden tool to exercise the execution guard.
    tools: [...expected,...deniedTools].map(name=>({name,description:name,
      inputSchema:{type:'object',properties:Object.fromEntries(Object.entries(argsFor(name))
        .map(([k,v])=>[k,{type:typeof v}]))}})),
    call(params, agentId) {
      assert.ok(!attack && agentId);
      childId ??= agentId;
      assert.equal(agentId,childId);
      assert.equal(params.name, expected[executed.length]);
      assert.deepEqual(params.arguments,argsFor(params.name));
      executed.push(params.name);
      const result = {evidence:'receipt-'+params.name};
      if (params.name === 'byq_factor_compute') {
        if (lost) Object.assign(result,{status:'unknown',reconciliation:{tool:'byq_factor_job_get',arguments:original}});
        else result.job_id = factorJob;
      }
      return {content:[{type:'text',text:JSON.stringify(result)}]};
    },
    verify(stopReason) {
      assert.equal(stopReason,'end_turn');
      assert.ok(sent && denied);
      assert.equal(received,!attack);
      assert.deepEqual(executed,attack ? [] : expected);
      return {entry,attack,lost,executed,denied,received,turns};
    },
  };
}

function reply(res, turns, calls, content) {
  const delta = calls.length ? {tool_calls:calls.map(({name,args},index)=>({
    index,id:'fixture-'+turns+'-'+index,type:'function',function:{name,arguments:JSON.stringify(args)},
  }))} : {content};
  res.writeHead(200,{'Content-Type':'text/event-stream'});
  for (const [chunk,reason] of [[{role:'assistant'},null],[delta,null],[{},calls.length?'tool_calls':'stop']]) {
    const data = {id:'probe'+turns,object:'chat.completion.chunk',created:1,model:'deepseek-v4-flash',
      choices:[{index:0,delta:chunk,finish_reason:reason}]};
    res.write('data: '+JSON.stringify(data)+'\n\n');
  }
  res.end('data: [DONE]\n\n');
}

async function parallel(tasks,five) {
  // Hold both reads at the MCP boundary. A serialized schedule cannot pass.
  const reads = ['byq_market_daily','byq_research_get'];
  const agents = new Map();
  const denied = new Set();
  let release, turns = 0, received = false;
  const bothStarted = new Promise(resolve=>{ release = resolve; });
  const server = createServer(async (req,res) => {
    assert.equal(req.url,'/v1/chat/completions');
    let raw = '';
    for await (const chunk of req) raw += chunk;
    const body = JSON.parse(raw);
    const messages = JSON.stringify(body.messages);
    const tools = body.tools.map(t=>t.function.name);
    const results = body.messages.filter(m=>m.role==='tool');
    assert.ok(++turns <= 15);
    if (tasks.every(t=>tools.includes(t.rootTool))) {
      if (turns === 1) {
        return reply(res,turns,tasks.map(({rootTool},i)=>({name:rootTool,args:{
          description:'read fixture '+i,prompt:'research task '+i,
        }})));
      }
      received = reads.every(name=>messages.includes('DONE_'+name));
      return reply(res,turns,[],received?'PARENT_EVIDENCE_COMPLETE':'waiting');
    }
    const index = tasks.findIndex(t=>messages.includes(t.persona.slice(0,50)));
    assert.ok(index >= 0 && !tasks.some(t=>tools.includes(t.rootTool)));
    const name = reads[index], other = five && index === 0 ? 'byq_agent_context' : reads[1-index];
    assert.ok(tools.includes(prefix+name) && tools.includes(prefix+other));
    if (!results.length) return reply(res,turns,[{name:prefix+name,args:inputs[name]}]);
    assert.ok(JSON.stringify(results[0]).includes('receipt-'+name));
    assert.ok(!messages.includes('receipt-'+other));
    if (results.length === 1) return reply(res,turns,[{name:prefix+other,args:inputs[other]}]);
    assert.match(JSON.stringify(results[1]),/BYQ_ROLE_DENIED/);
    denied.add(name);
    reply(res,turns,[],'DONE_'+name);
  });
  await new Promise(resolve=>server.listen(18774,'127.0.0.1',resolve));
  return {
    server,
    tools: (five ? [...reads,"byq_agent_context"] : reads).map(name=>({name,description:name,inputSchema:{type:'object',
      properties:Object.fromEntries(Object.keys(inputs[name]).map(k=>[k,{type:'string'}]))}})),
    async call(params, agentId) {
      assert.ok(agentId && reads.includes(params.name) && !agents.has(params.name));
      assert.deepEqual(params.arguments,inputs[params.name]);
      agents.set(params.name,agentId);
      if (agents.size === 2) release();
      await bothStarted;
      return {content:[{type:'text',text:'receipt-'+params.name}]};
    },
    verify(stopReason) {
      assert.equal(stopReason,'end_turn');
      assert.equal(new Set(agents.values()).size,2);
      assert.equal(denied.size,2);
      assert.ok(received);
      return {entry:'parallel',signedChildren:2,overlap:true,denied:denied.size,received,turns};
    },
  };
}


async function forward(turn,extra,crash,browser,postClose,pending,instruction,task,ready) {
  const repair = task === 'repair';
  const history = [
    ...Array.from({length:extra},(_,i)=>[
      '合成研究第'+i+'组，'+ '观察样本及比较基准。'.repeat(110),
      '第'+i+'组完成，标记 QX-'+(5000+i)+'。'
    ]),
    repair?['核对招商银行 600036.SH 在 2024-11-18 的收盘价。','已提交日线补数申请。']:
    process.env.A3_SIBLING?['独立研究标的 ZY-293。','独立基准 812.04，版本 S22。']:
    ['研究对象为合成组合 QX-431，基准日为 20261008。', '记录基准值 387.25，版本 R17。'],
    [pending?instruction:browser?'继续':'沿用原研究，追加第二期结果。', repair?'复读日线确认 600036.SH 在 2024-11-18 的收盘价为 10.00 元。':'第二期合成值 399.71，版本 R18。'],
    task==='after-failure'?['请记录新的研究标的 AB-907。','已记录 AB-907，版本 N01。']:
    task==='follow'?['刚才是哪只股票，哪一天？','招商银行 600036.SH，日期为 2024-11-18。']:
    ['重启后复核两期记录。', '已核对 QX-431 的 R17 和 R18。'],
  ];
  const start=turn===1?0:extra+turn-1;
  const recovered=extra+(postClose && turn===3?2:1);
  const pairs=history.slice(start,extra+turn);
  const [question,answer] = pairs[0];
  let requests=0,scope,priorResults=0;
  const server=createServer(async (req,res)=>{
    assert.equal(req.url,'/v1/chat/completions');
    let raw='';
    req.setEncoding('utf8');
    for await (const chunk of req) raw+=chunk;
    const {messages,tools}=JSON.parse(raw);
    function call(tool,args) {
      const name=prefix+tool;
      assert.ok(tools.some(t=>t.function.name===name));
      return reply(res,++requests,[{name,args}]);
    }
    if (task==='after-failure') {
      assert.equal(requests,0);
      const transcript=JSON.stringify(messages);
      assert.equal(transcript.split(question).length,2);
      assert.doesNotMatch(transcript,/ZY-293|QX-431|387\.25|399\.71/);
      await ready;
      return reply(res,++requests,[],answer);
    }
    if (task==='follow') {
      assert.equal(requests,0);
      const transcript=JSON.stringify(messages);
      for (const part of ['核对招商银行 600036.SH 在 2024-11-18 的收盘价。','已提交日线补数申请。',
          '复读日线确认 600036.SH 在 2024-11-18 的收盘价为 10.00 元。',question]) {
        assert.equal(transcript.split(part).length,2,part);
      }
      await ready;
      return reply(res,++requests,[],answer);
    }
    if (task && !requests && process.env.A4_NATIVE) priorResults=messages.filter(m=>m.role==='tool').length;
    if (task && requests>0) {
      const results=messages.filter(m=>m.role==='tool').slice(priorResults);
      assert.equal(results.length,requests);
      const rawResult=results.at(-1).content;
      if (process.env.A4_DENY && requests===5) {
        assert.match(JSON.stringify(results.at(-1)),/BYQ_ROLE_DENIED/);
        console.error('PASS DSH denied second demand before MCP');
        return reply(res,++requests,[],answer);
      }
      assert.ok(typeof rawResult==='string' && rawResult.startsWith('{'),
        'tool '+requests+' failed: '+String(rawResult).slice(0,160));
      const data=JSON.parse(rawResult);
      assert.notEqual(data.status,'error');
      if(requests===1) {
        assert.equal(data.run.status,'active');
        assert.match(data.run.run_id,/^agent_run_[a-f0-9]{32}$/);
        scope=repair?{run_id:data.run.run_id,action:turn===1?'byq_data_demand_create':'byq_market_daily',
          resource_type:'market_data',resource_id:'600036.SH'}:{run_id:data.run.run_id, action:'byq_research_get', resource_type:'research_task',resource_id:task};
        return call('byq_agent_authorize',scope);
      }
      if(requests===2) {
        assert.equal(data.authorization.authorized,true);
        assert.equal(data.authorization.run_id,scope.run_id);
        assert.equal(data.authorization.action,scope.action);
        if (repair) return call(scope.action,turn===1?{
          symbols:['600036.SH'],start_date:'2024-11-18',end_date:'2024-11-18',
          scope_kind:'conversation_research',purpose:'research',idempotency_key:'repair-a3'
        }:{ts_code:'600036.SH',trade_date:'20241118'});
        return call('byq_research_get',{entity_type:'research_task',entity_id:task});
      }
      if(requests===3) {
        if (repair) {
          if(turn===1) assert.equal(data.auto_continuation?.status,'waiting',rawResult.slice(0,400));
          else assert.ok(data.coverage?.usable && data.provenance.source==='persisted_byq'
            && data.provenance.live_provider_called===false && data.data.length===1
            && data.data.some(row=>row.ts_code==='600036.SH' && row.trade_date==='20241118'
            && Number(row.close)===10),rawResult.slice(0,500));
        } else assert.equal(data.task_id,task);
        return call('byq_agent_audit',{...scope,outcome:'success'});
      }
      assert.equal(requests,4);
      assert.equal(data.status,'ok');
      if (process.env.A4_DENY) return call('byq_data_demand_create',{
        symbols:['600036.SH'], start_date:'2024-11-18',end_date:'2024-11-18',
        scope_kind:'conversation_research',purpose:'research',idempotency_key:'denied-second-demand'
      });
      return reply(res,++requests,[],answer);
    }
    let position=-1;
    const restored=crash && turn>1;
    if (restored) {
      const text=messages.flatMap(m=>m.role!=='user'?[]:typeof m.content==='string'?[m.content]:m.content.map(c=>c.text)).filter(t=>
        t?.includes('[BYQ_CONVERSATION_REHYDRATION]'));
      assert.equal(text.length,1);
      const entries=JSON.parse(text[0].split('\n')[3]);
      assert.deepEqual(entries,history.slice(0,recovered).slice(-10).flatMap(([q,a])=>
        [...(q?[{role:'user',content:q}]:[]),{role:'assistant',content:a}]));
      for (const pair of history.slice(0,recovered)) {
        for (const part of pair.filter(Boolean)) assert.equal(JSON.stringify(messages).split(part).length-1,
          entries.some(e=>e.content===part)?1:0);
      }
    }
    for (const [index,pair] of history.slice(0,start+requests+1).entries()) {
      if (restored && index<recovered) continue;
      for (const [side,text] of pair.entries()) {
        if (index===start+requests && side===1) break;
        const hits=messages.flatMap((m,i)=>m.role===(side?'assistant':'user') &&
          JSON.stringify(m.content).includes(JSON.stringify(text).slice(1,-1))?[i]:[]);
        assert.equal(hits.length,1,'missing or duplicate history at '+index+'/'+side);
        assert.ok(hits[0]>position);
        position=hits[0];
      }
    }
    if(task) {
      await ready;
      return call('byq_agent_run_start',{role_id:'quant_orchestrator',idempotency_key:'a3-'+randomUUID()});
    }
    reply(res,requests+1,[],pairs[requests++][1]);
  });
  await new Promise(resolve=>server.listen(18774,'127.0.0.1',resolve));
  return {server, question, answer, pairs, tools:[], verify(stop) {
    assert.equal(requests,pairs.length+(task && !['follow','after-failure'].includes(task)?4:0)+Number(!!process.env.A4_DENY));
    assert.ok(['end_turn','completed'].includes(stop));
    return {turn,requests,priorPairs:crash && turn>1?Math.min(10,recovered)+start-recovered:start};
  }};
}
