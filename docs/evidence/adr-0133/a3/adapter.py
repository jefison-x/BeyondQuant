"""Offline A3 lifecycle, real RuntimeAdapter and Product slot. Backend via private Unix socket."""
from contextlib import ExitStack
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import time

import httpx
from app.runtime import RuntimeAdapter, SessionStatus, SessionConflict
from packages.contracts.agent_run_lifecycle import project_lifecycle_event

turn = int(sys.argv[1])
session, trace, owner, workspace = "slot-a3", "trace-a3", "slot-owner", os.environ["A3_WORKSPACE"]
repair = bool(os.getenv("A3_REPAIR"))
job_path = Path("/ledger/job.json")
if Path("/ledger/browser-job.json").exists():
    job_path = Path("/ledger/browser-job.json")
job = json.loads(job_path.read_bytes()) if job_path.exists() else None
if os.getenv("A3_BROWSER") and turn == 2 and not os.getenv("A4"):
    # Startup discovers the identity from the ordinary Gateway registration.
    from actual_gateway.app.task_continuation import TaskContinuationDelivery
    delivery = TaskContinuationDelivery(Path(os.environ["BYQ_WORKFLOW_TRACE_ROOT"]), None)
    contexts = [delivery._read_context(path) for path in delivery.root.glob("*.continuation.json")]
    registered_context, = [c for c in contexts if c["conversation_id"] == job["conversation"]]
    assert registered_context["workspace_id"] == workspace
    session, trace, owner = (registered_context[k] for k in ("session_id", "trace_id", "owner"))
elif job:
    session, trace, owner = job["session_id"], job["trace_id"], job["owner_principal"]
    assert workspace == job["workspace_id"]
if os.getenv("A3_SIBLING"):
    assert turn == 1 and job
    session, trace, job = "byq-session-sibling", "trace-sibling", None
failed = os.getenv("A3_SIBLING") == "--failed" or (
    bool(os.getenv("A3_SIBLING")) and os.getenv("A3_ISOLATED") == "--failed-isolated")
scope = dict(owner_principal=owner, workspace_id=workspace, trace_id=trace)
ledger = Path("/ledger/state.json")
if os.getenv("A3_BROWSER") and (turn == 2 or os.getenv("A4")):
    from app import main
    runtime = main.adapter
else:
    runtime = RuntimeAdapter()
assert runtime._acp_product_slots and runtime._root_scoped and __debug__
assert runtime._session_root.name == runtime._compatibility.family
assert runtime._compatibility.family == ("dsh-v0.2.0-rc.2-acp" if turn == 1 or os.getenv("A4") == "--a4-rc2" else "dsh-v0.3.0-rc.4-acp")


client = httpx.Client(transport=httpx.HTTPTransport(uds="/api/backend.sock"), base_url="http://backend:8000")
auth = {"Authorization": "Bearer "+os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"]}
headers = {"X-BYQ-Workspace-ID": workspace, "X-BYQ-Owner-Principal": owner,
           "X-BYQ-Actor-Principal": owner, "X-BYQ-Runtime-Boot-ID": runtime.boot_id}
client.post("/internal/runtime-authority/boot", headers=auth,
            json=dict(schema_version="byq-runtime-authority-boot.v1", boot_id=runtime.boot_id)).raise_for_status()
catalog = "/v1/product/conversations"
if os.getenv("A4"):
    cid = None
elif turn == 1 and not job:
    conv = client.post(catalog, headers=headers, json=dict(runtime_session_id=session, trace_id=trace))
else:
    conv = client.get(catalog+"/by-runtime/"+session, headers=headers)
if not os.getenv("A4"):
    cid = conv.raise_for_status().json()["conversation"]["conversation_id"]
url = catalog+"/"+(cid or "")


def messages():
    rows = client.get(url, headers=headers).raise_for_status().json()["messages"]
    return [dict(role=m["role"], content=m["content"]) for m in rows]


def post(url, *, headers, json, timeout):
    if re.fullmatch(re.escape(runtime._backend_url.rstrip("/")) +
                    r"/internal/runtime-authority/sessions/[A-Za-z0-9_-]+/replacement", url):
        return client.post(url, headers=headers, json=json, timeout=timeout)
    if repair and re.fullmatch(re.escape(runtime._backend_url.rstrip("/")) +
            r"/internal/research-data-continuation/rdcontinuation_[a-f0-9]{32}/bind", url):
        return client.post(url, headers=headers, json=json, timeout=timeout)
    if url.endswith("/model-resolution"):
        return httpx.Response(200, json={"resolution":dict(provider="opencode-go-chat",
            model="deepseek-v4.1-flash", api_key="offline-probe-model-key-"+"x"*32)}, request=httpx.Request("POST",url))
    assert url.endswith("/search-resolution"), url
    return httpx.Response(404, json={"detail":{"code":"search_credential_not_configured"}},
                          request=httpx.Request("POST",url))


httpx.get, httpx.post = client.get, post

# Redirect only the last outbound provider hop inside the disconnected test.
from app import research_request_gate as gate
registered = gate._registered_upstream_opener


def offline(proxy):
    opener, connections = registered(proxy)
    original = opener.open
    def send(request, timeout):
        assert request.full_url == "https://opencode.ai/zen/go/v1/chat/completions"
        request.full_url = "http://127.0.0.1:18774/v1/chat/completions"
        return original(request, timeout=timeout)
    opener.open = send
    return opener, connections


gate._registered_upstream_opener = offline
if os.getenv("A4"):
    from probe.a4.serve import serve
    serve(main)
    sys.exit(0)

if turn == 2 and os.getenv("BYQ_TEST_RELEASE_IMAGE") and os.getenv("A3_BROWSER"):
    # No historical/install or relocation helper. Gateway must prove the
    # registered conversation and Adapter must read the retired volume itself.
    assert not runtime._acp_binding_path(session, workspace).exists()
    from auto.serve import serve
    serve(main, job, client, headers)
    sys.exit(0)

path = runtime._acp_binding_path(session, workspace)
if turn == 1:
    runtime.create_session(session, trace, owner, workspace)
    context = []
else:
    if turn == 2 and os.getenv("A3_HISTORICAL"):
        from historical import source
        assert not ledger.exists()
        state = source(runtime, session, cid, scope)
        print("PASS existing primary, marker and public trace without handoff file")
    else:
        state = json.loads(ledger.read_bytes())
    context = messages()
    assert len(context) == (turn-1)*2 - int(bool(job and turn == 3))
    assert state["cid"] == cid and state["session"] == session
    if turn == 2 and os.getenv("A3_BROWSER"):
        assert registered_context["conversation_id"] == cid
    if turn == 2:
        if repair:
            # Recheck persisted coverage before requesting replacement. No claim here.
            offer = client.post(f"/internal/research-data-continuation/{cid}/peek", headers=auth,
                json=dict(session_id=session, **scope)).raise_for_status().json()["continuation"]
            assert offer and offer["reason"] == "verified_data_ready", offer
            assert offer["source_root_id"] == state["receipt"]["root_run_id"]
            print("PASS Backend verified original ready event before migration", flush=True)
        from relocate import relocate
        if path.exists() and os.getenv("A3_HISTORICAL"):
            from historical import install
            install(runtime, session, cid, scope)
            print("PASS fresh Adapter boot reconfirmed staged binding", flush=True)
        else:
            relocate(runtime, path, state)
        if os.getenv("A3_HISTORICAL"):
            from historical import install
            original = path.stat()
            install(runtime, session, cid, scope)
            assert path.stat().st_ino == original.st_ino
            print("PASS repeated migration did not rewrite the binding", flush=True)
    binding = runtime._read_acp_binding(session)
    assert all(binding[k] == v for k, v in scope.items())
    assert binding["previous_boot_id"] != runtime.boot_id
    if os.getenv("A3_ISOLATED"):
        sibling = "byq-session-sibling"
        row = client.get(catalog+"/by-runtime/"+sibling, headers=headers).raise_for_status().json()["conversation"]
        assert row["execution_state"] == "isolated" and row["trace_id"] == "trace-sibling"
        assert not runtime._acp_binding_path(sibling, workspace).exists()
        history = client.get(catalog+"/"+row["conversation_id"], headers=headers).raise_for_status().json()["messages"]
        assert history[0]["content"] == "独立研究标的 ZY-293。"
        if os.getenv("A3_ISOLATED") == "--failed-isolated":
            from historical import store
            assert len(history) == 1 and store().read(sibling)[-2]["kind"] == "session.failed"
        else:
            assert len(history) == 2 and "S22" in history[1]["content"]
        if turn == 2:
            from historical import install
            try:
                install(runtime, sibling, row["conversation_id"], dict(scope, trace_id=row["trace_id"]))
            except ValueError as exc:
                assert str(exc) == "non-executable catalog identity"
            else:
                raise AssertionError("isolated sibling admitted")
        print("PASS quarantined sibling remains isolated without rc4 binding", flush=True)
    if os.getenv("A3_STAGE_ONLY"):
        assert not runtime._sessions
        print("PASS stopping staged Adapter before recovery ACK", flush=True)
        sys.exit(0)
    if os.getenv("A3_BROWSER"):
        # No direct recover or ACK. The separate Gateway process owns recovery.
        from auto.serve import serve
        serve(main, job, client, headers)
        sys.exit(0)
    tail = state["sequence"]
    recovered = runtime.recover_acp_session(session, state["receipt"], tail)
    assert recovered["resumed_from_run_id"] is None
    try:
        runtime.submit_prompt(session, "before boundary ACK")
    except SessionConflict as exc:
        assert "boundary" in str(exc)
    else:
        raise AssertionError("admitted before boundary ACK")
    from gateway.driver import consume, acknowledge
    gateway_context = dict(owner=owner, workspace_id=workspace, conversation_id=cid,
                           session_id=session, trace_id=trace)
    acknowledge(runtime, gateway_context, state, recovered)
    context = consume(runtime, gateway_context, client, context, project_only=True)
    assert not runtime._get(session).reuse_native_session_ready

def task_request(target, action, **data):
    response = client.post(f"/internal/task-continuation/{target}/{action}", headers=headers, json=data)
    return response.raise_for_status().json()


automatic = job and turn == 2
if job and not repair:
    assert cid == job["conversation"]
    task = job["task"]
    candidate = task_request(cid, "peek")
    if turn == 1:
        assert candidate["status"] == "waiting"
    elif automatic:
        assert candidate["status"] == "eligible"
        assert (candidate["session_id"], candidate["trace_id"], candidate["task_id"],
                candidate["signal_job_id"]) == (session, trace, task, job["job"])
    else:
        assert consume(runtime, gateway_context, client, context) == {}
        assert candidate["status"] != "eligible"
        exact = client.get(f"/internal/task-continuation/{cid}/reservations/{state['reservation']}",
                           headers=headers).raise_for_status().json()
        assert exact["may_dispatch"] is False and exact["task_id"] == task
        saved = exact["receipt"]
        assert saved["status"] == "settled" and saved["dispatch_attempts"] == 1
        assert saved["run_id"] == state["receipt"]["root_run_id"] and saved["outcome"] == "completed"
        assert task_request(task, "dispatch", reservation_id=state["reservation"]) == {"dispatch": False}
        print("PASS no second dispatch after restart")

with ExitStack() as stack:
    use_mcp = Path("/relay/mcp.sock").is_socket()
    assert use_mcp == bool(os.getenv("A3_MCP"))

    def start_model(instruction=""):
        global service, question, answer
        service = stack.enter_context(subprocess.Popen(
            ["node", "/probe/a3/services.mjs", str(turn)], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, env={"PATH": os.environ["PATH"], "HOME": "/tmp",
                "A3_FAILED":"1" if failed else "", "A3_SIBLING":os.getenv("A3_SIBLING",""),
                "REAL_MCP": "1" if use_mcp else "", "A3_TASK": "repair" if repair else task if use_mcp and automatic else "",
                "A3_PENDING": "1" if job else "", "A3_INSTRUCTION": instruction}))
        stack.callback(service.terminate)
        question, answer = json.loads(service.stdout.readline())
        if automatic:
            assert instruction and question == instruction

    if automatic:
        result = consume(runtime, gateway_context, client, context, before_submit=start_model)
        assert result, "Gateway did not submit"
        key, root = result["reservation_id"], result["run_id"]
        print("PASS Gateway v3 dispatch")
    else:
        start_model()
        message = client.post(url+"/messages", headers=headers, json=dict(role="user",content=question))
        key = message.raise_for_status().json()["message"]["message_id"]
        root = runtime.submit_prompt(session, question, conversation_context=context,
                                     idempotency_key=key, require_model_key=True)
    record = runtime._get(session)
    deadline = time.monotonic() + 45
    while not any(e["kind"] == "session.started" for e in record.history) and time.monotonic() < deadline:
        time.sleep(0.02)
    start = next(e for e in record.history if e["kind"] == "session.started")
    active = project_lifecycle_event(start, session, trace)
    client.post("/internal/agent-lifecycle/"+cid, headers=headers, json=dict(
        session_id=session, trace_id=trace, event=active)).raise_for_status()
    if use_mcp and (automatic or repair):
        service.stdin.write(b"R")
        service.stdin.flush()
    registrations = set()
    while record.status not in (SessionStatus.IDLE, SessionStatus.FAILED) and time.monotonic() < deadline:
        for event in list(record.history):
            if event["kind"] != "agent.run.registration" or event["sequence"] in registrations:
                continue
            client.post("/internal/agent-lifecycle/"+cid, headers=headers, json=dict(
                session_id=session, trace_id=trace, event=project_lifecycle_event(event, session, trace)
            )).raise_for_status()
            registrations.add(event["sequence"])
        time.sleep(0.02)
    assert record.status == (SessionStatus.FAILED if failed else SessionStatus.IDLE), [(e["kind"],e.get("payload",{}).get("code")) for e in record.history]
    answers = [e["payload"]["delta"] for e in record.history if e["kind"]=="agent.output.delta"]
    assert answers == ([] if failed else [answer]), answers
    receipt = record.terminal_receipts[root]
    outcome = "failed" if failed else "completed"
    terminal = next(e for e in record.history if e["sequence"] == receipt["sequence"])
    assert project_lifecycle_event(terminal, session, trace)["outcome"] == outcome
    closed = client.post("/internal/runtime-authority/roots/"+root+"/close", headers=auth,
        json=dict(schema_version="byq-runtime-root-close.v1", boot_id=runtime.boot_id,
                  sequence=receipt["sequence"], outcome=outcome, event_sha256=receipt["event_sha256"]))
    assert closed.raise_for_status().json() == {"receipt":receipt}
    if not failed:
        seq = next(e["sequence"] for e in record.history if e["kind"] == "agent.output.delta")
        client.post(url+"/messages", headers=headers, json=dict(role="assistant",content=answers[0],
                    workflow_sequence=seq)).raise_for_status()
    assert runtime.acknowledge_terminal(session,receipt) == {"receipt":receipt}
    if automatic:
        usage = runtime.continuation_receipt(session, key)
        assert usage["status"] == "settled" and usage["outcome"] == "completed"
        assert consume(runtime, gateway_context, client, context) == {}
        exact = client.get(f"/internal/task-continuation/{cid}/reservations/{key}",
                           headers=headers).raise_for_status().json()
        assert exact["receipt"]["status"] == "settled"
        print("PASS Gateway v3 task settled once")
    service.stdin.write(b"1")
    service.stdin.flush()
    stats = json.loads(service.stdout.readline())
    if failed:
        assert stats == {"failures": 1}
    print("model", stats)
runtime.release_session(session, preserve_conversation=True)
events = list(record.history)
assert events[-1]["kind"] == "session.closed"
binding = runtime._read_acp_binding(session)
assert binding["settlement_receipt"] == receipt and binding["process_exit_confirmed"]
if turn == 1 and os.getenv("A3_HISTORICAL"):
    assert not path.with_suffix(".replacement").exists()
    from historical import persist
    persist(events)
    if os.getenv("A3_BROWSER"):
        from actual_gateway.app.task_continuation import TaskContinuationDelivery
        from types import SimpleNamespace
        TaskContinuationDelivery(Path(os.environ["BYQ_WORKFLOW_TRACE_ROOT"]), None).register(
            SimpleNamespace(session_id=session, trace_id=trace, workspace_id=workspace,
                            conversation_id=cid, principal=SimpleNamespace(subject=owner)))
    print("PASS original rc2 binding without signed checkpoint")
else:
    assert path.with_suffix(".replacement").is_file()
assert binding["root_run_id"] == root and Path(binding["cwd"]).parent == runtime._session_root / workspace
if turn > 1:
    assert state["native"] != binding["native_session_id"] and state["receipt"]["root_run_id"] != root
if not automatic:
    context.append(dict(role="user", content=question))
if not failed:
    context.append(dict(role="assistant", content=answers[0]))
assert messages() == context
if not (turn == 1 and os.getenv("A3_HISTORICAL")):
    ledger.write_text(json.dumps(dict(session=session, events=events,
                                      reservation=key if automatic else None, receipt=receipt,
                                      sequence=binding["sequence"], cid=cid,
                                      native=binding["native_session_id"], boot=runtime.boot_id, **scope)))
print("PASS", turn, runtime._compatibility.family, binding["schema_version"], "messages", len(context))
runtime.close()
