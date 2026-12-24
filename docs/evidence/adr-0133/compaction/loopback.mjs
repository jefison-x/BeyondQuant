import {createServer} from 'node:http';
import assert from 'node:assert/strict';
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


export async function provider({forwardTurn:turn}) {
  const questions=Array.from({length:12},(_,i)=>'合成研究第'+i+'组，'+('观察样本及比较基准。'.repeat(450))+' 编号 QX-'+i);
  const answers=questions.map((_,i)=>'已记录第'+i+'组，基准 QX-'+i+'。');
  const pairs=turn===1?questions.map((q,i)=>[q,answers[i]]):
    turn===2?[
      ...Array.from({length:12},(_,i)=>['追加研究第'+i+'组，'+('核对补充样本及基准。'.repeat(450))+' 编号 RX-'+i,
        '已记录追加第'+i+'组，RX-'+i+'。']),
      ['沿用原研究，追加第二期结果。','第二期合成值 399.71，版本 R18。']
    ]:
    [['重启后复核两期记录。','已核对 QX-11 和 R18。']];
  let requests=0, summaries=0, ordinary=0;
  const server=createServer(async(req,res)=>{
    req.setEncoding('utf8'); let raw=''; for await(const chunk of req) raw+=chunk;
    const {messages}=JSON.parse(raw);
    const content=JSON.stringify(messages);
    requests++;
    const lastUser=JSON.stringify(messages.filter(m=>m.role==='user').at(-1)?.content ?? '');
    if(lastUser.includes('Do not copy it forward verbatim') || lastUser.includes('CONTEXT CHECKPOINT COMPACTION')){
      summaries++;
      const markers=[...new Set(content.match(/(?:QX|RX)-[0-9]+/g) ?? [])];
      return reply(res,requests,[],'已完成研究，保留基准 '+markers.join('，')+
        (content.includes('399.71')?'，第二期 399.71，版本 R18。':'。'));
    }
    const [q,a]=pairs[ordinary++];
    if(turn>1){
      assert.ok(content.includes('QX-11'), 'lost final baseline in resumed model input');
      assert.ok(content.includes('<compacted-summary>'), 'no native checkpoint in resumed input');
      const summary=content.split('<compacted-summary>')[1].split('</compacted-summary>')[0];
      assert.match(summary, /QX-0(?![0-9])/);
      assert.ok(!content.includes(questions[0]));
      if(turn===3) {
        assert.match(summary, /RX-0(?![0-9])/);
        assert.ok(content.includes('399.71'), 'lost rc4 answer');
      }
    }
    assert.ok(content.includes(q.slice(-12)), 'missing current question marker');
    reply(res,requests,[],a);
  });
  await new Promise(resolve=>server.listen(18774,'127.0.0.1',resolve));
  return {server,pairs,question:pairs[0][0],answer:pairs[0][1],tools:[],
    verify(stop){
      assert.equal(stop,'completed'); assert.equal(ordinary,pairs.length);
      if(turn<=2) assert.ok(summaries>0,'native compaction not triggered');
      return {turn,requests,summaries,ordinary};
    }};
}
