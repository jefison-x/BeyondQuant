"""Offline judgment lifecycle through real Adapter routes and a signed Runner."""
import os, sys, socket, socketserver, threading, select, json, time
from pathlib import Path
import httpx
from fastapi.testclient import TestClient
from app import main, research_judgment_acp_control as lifecycle
from app import research_judgment_acp_provider_proxy as proxy


class Bridge(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX) as peer:
            peer.connect("/api/backend.sock")
            while True:
                ready, _, _ = select.select([self.request, peer], [], [], 25)
                if not ready:
                    return
                for source in ready:
                    data = source.recv(65536)
                    if not data:
                        return
                    (peer if source is self.request else self.request).sendall(data)


socketserver.ThreadingTCPServer.allow_reuse_address = True
bridge = socketserver.ThreadingTCPServer(("127.0.0.1",8000), Bridge)
threading.Thread(target=bridge.serve_forever, daemon=True).start()
os.environ["BYQ_ACP_JUDGMENT_PROXY_BIND"] = socket.gethostbyname(socket.gethostname())
auth = {"Authorization":"Bearer " + os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"]}
httpx.post("http://127.0.0.1:8000/internal/runtime-authority/boot",headers=auth,
           json=dict(schema_version="byq-runtime-authority-boot.v1", boot_id=main.adapter.boot_id)).raise_for_status()
def control(action, key=None):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(10)
        conn.connect("/control/test.sock")
        conn.sendall(json.dumps([action,key or case]).encode()+b"\n")
        return json.load(conn.makefile("r"))


attempts = []
def synthetic(self, url, headers, body, deadline_monotonic):
    assert url.startswith("https://api.deepseek.com/") and deadline_monotonic is None
    data = json.loads(body)
    attempts.append(data)
    n = len(attempts)
    print("model", n, len(data.get("tools", [])),flush=True)
    assert not any(tool["name"].endswith("byq_agent_context") for tool in data["tools"])
    if n > 1:
        result = data["messages"][-1]["content"][0]
        assert result["type"] == "tool_result" and not result.get("is_error"), str(result)[:200]
        stage = json.loads(result["content"][0]["text"])
        assert stage["task_id"] == desc["task_id"]
        if case in ("cancel","revoke"):
            control(case)
            print("recorded",case)
        if case == "crash":
            Path("/state/restart.json").write_text(json.dumps(desc))
            os._exit(72)
    events = []
    def emit(kind, **fields):
        events.append("event: "+kind+"\ndata: "+json.dumps(dict(type=kind, **fields))+"\n\n")
    emit("message_start", message=dict(id=f"msg{n}",role="assistant",type="message",content=[],
         model="deepseek-flash", usage=dict(input_tokens=10,cache_read_input_tokens=1,
         cache_creation_input_tokens=0,output_tokens=0)))
    if n < expected:
        emit("content_block_start",index=0,content_block=dict(type="tool_use",name="mcp__byq__byq_research_stage_input_get",id=f"read{n}",input={}))
        emit("content_block_delta",index=0,delta=dict(type="input_json_delta",partial_json=json.dumps(dict(task_id=desc["task_id"]))))
    else:
        emit("content_block_start",index=0,content_block=dict(type="text",text=""))
        emit("content_block_delta",index=0,delta=dict(type="text_delta",text=json.dumps(desc["answer"])))
    emit("content_block_stop",index=0)
    emit("message_delta",delta=dict(stop_reason="tool_use" if n < expected else "end_turn"),usage=dict(output_tokens=3))
    emit("message_stop")
    return proxy.ProviderHttpResponse(200,"text/event-stream","".join(events).encode())


proxy._IsolatedHttpsTransport.__call__ = synthetic
client = TestClient(main.app)
for case in sys.argv[1:]:
    attempts.clear()
    expected = 5 if case=="success" else 2
    recovering = case in ("no-proof","after-transfer","after-settle","recover","recover-result")
    desc = json.loads(Path("/state/restart.json").read_text()) if recovering else control("create")
    if case=="after-result":
        Path("/state/restart.json").write_text(json.dumps(desc))
    hooks = {"after-transfer":"_transfer_judgment_root","after-settle":"submit_settlement_once",
             "after-result":"submit_result_once"}
    if case in hooks:
        original = getattr(lifecycle,hooks[case])
        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            print("interrupted",case,flush=True)
            os._exit(72)
        setattr(lifecycle,hooks[case],interrupt)
    headers = {**desc["headers"], "x-byq-judgment-attempt":desc["attempt"],
               "x-byq-runtime-judgment-token":os.environ["BYQ_RUNTIME_JUDGMENT_TOKEN"]}
    route = "/internal/runtime/research-judgment/"+desc["task_id"]+"/acp-root/"
    if case == "no-proof":
        refused = threading.Event()
        original_recovery = lifecycle.recover_authority
        def observe(**kwargs):
            try:
                return original_recovery(**kwargs)
            except lifecycle.AcpJudgmentOutcomeUnknown:
                refused.set()
                raise
        lifecycle.recover_authority = observe
        with TestClient(main.app):
            assert refused.wait(15), "missing automatic signature refusal"
        lifecycle.recover_authority = original_recovery
        print("PASS automatic startup refused invalid cleanup proof")
    automatic = recovering and case != "no-proof"
    if automatic:
        path, = Path("/state").rglob("*"+desc["call_identity"]+".json")
        before = json.loads(path.read_text())
        if case == "recover-result":
            ledger = control("ledger", "after-result")
            assert ledger["status"] == "completed" and ledger["calls"] == 1
            assert ledger["plan_version"] > desc["proposal"]["plan_version"]
        # Trigger only the real application lifespan. No run/recover HTTP request.
        with TestClient(main.app):
            for _ in range(100):
                response = httpx.get("http://127.0.0.1:8000/internal/research-judgment/recovery-candidates",
                    headers={**auth,"x-byq-runtime-boot-id":main.adapter.boot_id})
                response.raise_for_status()
                if not response.json()["roots"]:
                    break
                time.sleep(.2)
            else:
                raise AssertionError("automatic recovery did not close prior root")
            if case == "recover-result":
                for _ in range(50):
                    if json.loads(path.read_text())["phase"] == "terminal_closed":
                        break
                    time.sleep(.1)
                assert ledger == control("ledger", "after-result")
                assert ledger["result_json"] and ledger["stage"] != desc["proposal"]["stage"]
                print("PASS retained next stage", ledger["stage"])
                print("PASS plan advanced before recovery, unchanged result/plan/call index and one admission")
        print("PASS automatic Adapter startup", case)
    else:
        response = client.post(route+("recover" if recovering else "run"),headers=headers)
        print(case, response.status_code, response.json().get("status"),response.json().get("settlement_kind"),response.json().get("detail"))
    path, = Path("/state").rglob("*"+desc["call_identity"]+".json")
    journal = json.loads(path.read_text())
    if automatic:
        assert journal["provider_attempts"] == before["provider_attempts"]
    rows = journal["provider_attempts"]
    assert len(rows)==expected and len(attempts)==(0 if recovering else expected)
    status = lifecycle.exact_status(
        backend_url="http://127.0.0.1:8000", task_id=desc["task_id"],
        call_identity=desc["call_identity"], attempt=desc["attempt"],
        root_run_id=journal["begin"]["root"]["root_run_id"],
        runtime_boot_id=journal["begin"]["root"]["runtime_boot_id"],
        headers={**headers,**auth,"x-byq-runtime-boot-id":main.adapter.boot_id})
    if case=="no-proof":
        assert response.status_code==503 and status["root_authority_status"]=="authority_revoked_unconfirmed"
        assert status["stage_call_status"]=="admitted" and status["terminal_sequence"] is None
        print("PASS no transfer or ACK without signed cleanup")
        continue
    assert response.status_code==200
    assert status["root_authority_status"]=="closed" and status["terminal_unknown_claim_count"]==0
    assert status["terminal_sequence"]==2
    for row in rows[:1 if case=="recover" else expected]:
        assert row["phase"]=="completed"
        assert [row["actual_"+k+"_tokens"] for k in ("input","cache_read","cache_write","output")]==[10,1,0,3]
    if case in ("success","recover-result"):
        assert journal["phase"]=="terminal_closed" and status["stage_call_status"]=="completed"
        assert status["root_status"]=="completed" and status["result_receipt"]
        if not recovering:
            control("verify")
    else:
        assert status["stage_call_status"]=="settled" and status["result_receipt"] is None
        assert status["root_status"]==("cancelled" if case=="cancel" else "interrupted")
        assert status["settlement_kind"]==("cancelled_after_dispatch" if case=="cancel" else "outcome_unknown")
        usage=status["settlement_evidence"]["known_usage"]
        assert usage==({"status":"unknown"} if case=="recover" else
                       dict(status="known",input_tokens=22,output_tokens=6,total_tokens=28))
        if case=="revoke":
            assert status["task_revoked"] and status["settlement_receipt"]["attention"]["task_status"]=="cancelled"
        if case=="recover":
            assert rows[1]["phase"]=="may_have_dispatched"
    replay=client.post(route+"recover",headers=headers)
    assert replay.json()["status"]=="already_terminal" and len(attempts)==(0 if recovering else expected),replay.json()
    print("PASS",case,status["stage_call_status"],status["root_status"],"additional model requests on readback=0")
