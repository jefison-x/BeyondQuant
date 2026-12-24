"""Run a real Product Adapter and Product slot against an isolated Messages stub."""
import json
import os
from pathlib import Path
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from app import runtime as runtime_module
from app import research_request_gate as gate
from app.runtime import RuntimeAdapter, SessionStatus
from packages.contracts.agent_run_lifecycle import project_lifecycle_event

case=sys.argv[1]
release=os.getenv("RELEASE_CHECK")=="1"
assert case in ("default-invalid","recover","exhaust","missing-usage","calls","tool-limit")
owner, trace, session, workspace="slot-owner","trace-"+case,"slot-"+case,os.environ["A3_WORKSPACE"]
token=os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"]
client=httpx.Client(transport=httpx.HTTPTransport(uds="/api/backend.sock"),base_url="http://backend:8000")
def post(url,*,headers,json,timeout):
    if url.endswith("/internal/credentials/model-resolution"):
        return httpx.Response(200,json={"resolution":dict(provider="deepseek-official",model="deepseek-flash",
            api_key="offline-test-credential",profile_id="test-profile",profile_version=1,
            credential_id="test-credential",credential_version=1,binding_version=1)},
            request=httpx.Request("POST",url))
    if url.endswith("/internal/credentials/search-resolution"):
        return httpx.Response(404,json={"detail":{"code":"search_credential_not_configured"}},request=httpx.Request("POST",url))
    if url.startswith("http://backend:8000/"):
        return client.post(url,headers=headers,json=json,timeout=timeout)
    raise AssertionError(url)
httpx.get,httpx.post=client.get,post

original_overlay=runtime_module.create_acp_product_execution_overlay
def candidate_overlay(**kwargs):
    data=json.loads(original_overlay(**kwargs))
    assert kwargs["provider"]=="deepseek-official"
    assert data[0]["config"]["retryPolicy"]==dict(mode="normal",maxRetries=0)
    data[0]["config"]["retryPolicy"]=dict(mode="normal",maxRetries=3,retryableCodes=["INVALID_TOOL_ARGUMENTS"])
    return json.dumps(data,separators=(",",":")).encode()
if not release:
    runtime_module.create_acp_product_execution_overlay=candidate_overlay

registered=gate._registered_upstream_opener
def offline(proxy):
    opener,connections=registered(proxy)
    original=opener.open
    def send(request,timeout):
        assert request.full_url=="https://api.deepseek.com/anthropic/v1/messages"
        request.full_url="http://127.0.0.1:18774/v1/messages"
        return original(request,timeout=timeout)
    opener.open=send
    return opener,connections
gate._registered_upstream_opener=offline

class Stub(BaseHTTPRequestHandler):
    requests=[]
    calls=[]
    def log_message(self,*args):
        pass
    def do_POST(self):
        data=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path=="/mcp/v1":
            method=data["method"]
            if method=="notifications/initialized":
                self.send_response(202); self.end_headers(); return
            if method=="server/discover":
                result=dict(jsonrpc="2.0",id=data["id"],error=dict(code=-32601,message="not found"))
            elif method=="tools/call":
                self.calls.append(data["params"]["name"])
                result=dict(jsonrpc="2.0",id=data["id"],result={"content":[{"type":"text","text":"READ_OK"}]})
            else:
                assert method in ("initialize","tools/list","ping"),method
                value=dict(protocolVersion=data.get("params",{}).get("protocolVersion"),
                           capabilities={"tools":{}},serverInfo=dict(name="fixture",version="1")) if method=="initialize" else (
                    {"tools":[dict(name="byq_market_daily", description="offline read",
                         inputSchema={"type":"object","properties":{"ts_code":{"type":"string"}}})]} if method=="tools/list" else {})
                result=dict(jsonrpc="2.0",id=data["id"],result=value)
            body=json.dumps(result).encode(); mime="application/json"
        else:
            assert self.path=="/v1/messages"
            self.requests.append(data)
            n=len(self.requests)
            events=[]
            def emit(kind,**fields):
                events.append(f"event: {kind}\ndata: "+json.dumps(dict(type=kind,**fields))+"\n\n")
            emit("message_start",message=dict(id=f"msg{n}",role="assistant",type="message",content=[],
                model="deepseek-flash",usage=dict(input_tokens=10+n,cache_read_input_tokens=2,cache_creation_input_tokens=1,output_tokens=0)))
            bad=case=="exhaust" or n==1
            if case=="tool-limit" or (release and case=="calls"):
                assert n<=2, n
                bad=True
                emit("content_block_start",index=0,content_block=dict(type="tool_use",name="mcp__byq__byq_market_daily",
                                                                      id=f"read{n}",input={}))
                emit("content_block_delta",index=0,delta=dict(type="input_json_delta",partial_json='{"ts_code":"600036.SH"}'))
            elif bad:
                emit("content_block_start",index=0,content_block=dict(type="tool_use",name="byq_delegate_market_research",
                                                                      id=f"bad{n}",input={}))
                for part in ('{"q":','"sample",}'):
                    emit("content_block_delta",index=0,delta=dict(type="input_json_delta",partial_json=part))
            else:
                emit("content_block_start",index=0,content_block=dict(type="text",text=""))
                emit("content_block_delta",index=0,delta=dict(type="text_delta",text="RECOVERED"))
            emit("content_block_stop",index=0)
            emit("message_delta",delta=dict(stop_reason="tool_use" if bad else "end_turn"),
                 usage={} if case=="missing-usage" else dict(output_tokens=3+n))
            emit("message_stop")
            body="".join(events).encode(); mime="text/event-stream"
        self.send_response(200); self.send_header("Content-Type",mime)
        self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)

mcp=ThreadingHTTPServer(("127.0.0.1",18775),Stub)
threading.Thread(target=mcp.serve_forever,daemon=True).start()
server=ThreadingHTTPServer(("127.0.0.1",18774),Stub)
threading.Thread(target=server.serve_forever,daemon=True).start()
runtime=RuntimeAdapter()
auth={"Authorization":"Bearer "+token}
headers={"X-BYQ-Workspace-ID":workspace,"X-BYQ-Owner-Principal":owner,
         "X-BYQ-Actor-Principal":owner,"X-BYQ-Runtime-Boot-ID":runtime.boot_id}
client.post("/internal/runtime-authority/boot",headers=auth,json=dict(
    schema_version="byq-runtime-authority-boot.v1",boot_id=runtime.boot_id)).raise_for_status()
runtime.create_session(session,trace,owner,workspace)
cid=client.post("/v1/product/conversations",headers=headers,json=dict(
    runtime_session_id=session,trace_id=trace)).raise_for_status().json()["conversation"]["conversation_id"]
url="/v1/product/conversations/"+cid
message=client.post(url+"/messages",headers=headers,json=dict(role="user",content="fixture")).raise_for_status().json()
try:
    root=runtime.submit_prompt(session,"fixture",conversation_context=[],idempotency_key=message["message"]["message_id"],
                           require_model_key=True)
except Exception as exc:
    raise exc from exc.__context__
record=runtime._get(session)
deadline=time.monotonic()+50
while record.status not in (SessionStatus.IDLE,SessionStatus.FAILED) and time.monotonic()<deadline:
    time.sleep(.03)
assert record.status in (SessionStatus.IDLE,SessionStatus.FAILED),record.status
events=list(record.history)
answers=[e["payload"]["delta"] for e in events if e["kind"]=="agent.output.delta"]
gate_instance=record.continuation_request_gate
assert gate_instance is not None
receipts=gate_instance.receipts()
assert [json.loads(line) for line in gate_instance._journal.read_text().splitlines()] == receipts
completed=[r for r in receipts if r["phase"]=="completed"]
assert len(Stub.requests)==len(completed)==dict(recover=2,exhaust=4,**{"default-invalid":1,"calls":1,"missing-usage":1,"tool-limit":2})[case],receipts
assert all(r["call"]==r["attempt"]==i for i,r in enumerate(completed,1))
snapshot=runtime.operations_snapshot()
print("USAGE",json.dumps(snapshot.get("usage"),sort_keys=True),flush=True)
if case=="recover":
    assert record.status==SessionStatus.IDLE and answers==["RECOVERED"],(record.status,answers)
    usage=snapshot["usage"]
    assert usage["model_calls"]==2 and usage["input_tokens"]==23 and usage["cache_read_tokens"]==4
    assert usage["output_tokens"]==9 and usage["unknown_usage_calls"]==0 and usage["unverified_usage_roots"]==0
else:
    assert record.status==(SessionStatus.IDLE if case=="calls" else SessionStatus.FAILED) and not answers,(record.status,answers)
    usage=snapshot["usage"]
    if case=="tool-limit":
        tools=[json.loads(line) for line in (gate_instance._journal.parent/f"product-turn-tool-guard-{root}.jsonl").read_text().splitlines()]
        assert tools[-1]["blocked_reason"]=="BYQ_PRODUCT_TOOL_LIMIT"
        assert events[-1]["payload"]["code"]=="model-run-failed"
        assert Stub.calls==["byq_market_daily"],Stub.calls
        assert usage["model_calls"]==2 and usage["total_tokens"]==38
    elif case=="calls":
        assert events[-1]["payload"]["code"]=="budget-exhausted"
        assert usage["model_calls"]==1 and usage["total_tokens"]==18
        assert any(r.get("reason")=="product_provider_call_limit" for r in receipts)
    elif case=="default-invalid":
        assert usage["model_calls"]==1 and usage["total_tokens"]==18
    elif case=="exhaust":
        assert usage["model_calls"]==4 and usage["input_tokens"]==50 and usage["output_tokens"]==22
    else:
        assert usage["model_calls"]==1 and usage["unknown_usage_calls"]==1
assert not any(e["kind"]=="session.result" for e in events) or case=="recover"
if case!="missing-usage":
    assert usage["cache_write_tokens"] == len(completed)
    for i, row in enumerate(completed,1):
        assert [row["actual_"+k+"_tokens"] for k in ("input","cache_read","cache_write","output")] == [10+i,2,1,3+i]
receipt=record.terminal_receipts[root]
assert receipt["root_run_id"]==root
assert any(e["kind"]==("session.result" if case=="recover" else "session.failed") for e in events)
for event in events:
    if event["kind"] in ("session.started", "agent.run.registration"):
        client.post("/internal/agent-lifecycle/"+cid, headers=headers, json=dict(
            session_id=session, trace_id=trace, event=project_lifecycle_event(event, session, trace)
        )).raise_for_status()
closed = client.post("/internal/runtime-authority/roots/"+root+"/close", headers=auth,
    json=dict(schema_version="byq-runtime-root-close.v1", boot_id=runtime.boot_id,
              sequence=receipt["sequence"], outcome="completed" if case=="recover" else "failed", event_sha256=receipt["event_sha256"]))
assert closed.raise_for_status().json() == {"receipt":receipt}
runtime.acknowledge_terminal(session,receipt)
runtime.release_session(session,preserve_conversation=True)
runtime.close()
server.shutdown(); server.server_close(); mcp.shutdown(); mcp.server_close()
print("PASS",case,"real adapter/product slot",len(Stub.requests),flush=True)
