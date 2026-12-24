import {createServer} from 'node:http';
import net from 'node:net';
import assert from 'node:assert/strict';
import {provider} from '../loopback.mjs';
const turn=Number(process.argv[2]);
const task=process.env.A3_TASK;
const ready=task?new Promise(resolve=>process.stdin.once('data',data=>{
  assert.equal(data.toString(),'R'); resolve();
})):null;
const fixture=await provider({forwardTurn:turn,task,ready,pending:process.env.A3_PENDING,instruction:process.env.A3_INSTRUCTION,crash:!process.env.A4_NATIVE,postClose:true});
let failures=0;
if(process.env.A3_FAILED){
  assert.equal(turn,1);
  fixture.server.removeAllListeners('request');
  fixture.server.on('request',(req,res)=>{
    assert.equal(req.url,'/v1/chat/completions');
    req.resume();
    failures++;
    res.writeHead(400,{'content-type':'application/json'}).end(JSON.stringify({error:{message:'fixture rejected'}}));
  });
}
const mcp=process.env.REAL_MCP?net.createServer(client=>{
  const peer=net.connect('/relay/mcp.sock');
  peer.on('error',()=>client.destroy());
  client.on('error',()=>peer.destroy());
  peer.pipe(client).pipe(peer);
}):createServer(async(req,res)=>{
  if(req.method!=='POST')return res.writeHead(405).end();
  req.setEncoding('utf8');
  let raw='';
  for await(const chunk of req) raw+=chunk;
  const {id,method,params}=JSON.parse(raw);
  assert.ok(req.headers.authorization?.startsWith('Bearer '));
  if(method==='notifications/initialized') return res.writeHead(202).end();
  assert.ok(['initialize','server/discover','tools/list','ping'].includes(method));
  const result=method==='initialize'?{protocolVersion:params.protocolVersion,capabilities:{tools:{}},
    serverInfo:{name:'offline',version:'1'}}:{tools:[]};
  res.writeHead(200,{'Content-Type':'application/json'}).end(JSON.stringify({jsonrpc:'2.0',id,
    ...(method==='server/discover'?{error:{code:-32601,message:'Method not found'}}:{result})}));
});
await new Promise(resolve=>mcp.listen(18775,'127.0.0.1',resolve));
console.log(JSON.stringify(fixture.pairs[0]));
await ready;
process.stdin.once('data',()=>{
  console.log(JSON.stringify(process.env.A3_FAILED?{failures}:fixture.verify('completed')));
  mcp.close();fixture.server.close();process.stdin.destroy();
});
