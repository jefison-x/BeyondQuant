"""A real Runtime HTTP server. Only start the offline provider for the actual HTTP prompt."""
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import uvicorn
from packages.contracts.agent_run_lifecycle import lifecycle_receipt, project_lifecycle_event


def serve(main, job, client, headers):
    repair = bool(os.getenv("A3_REPAIR"))
    runtime = main.adapter
    original = runtime.submit_prompt
    launched = []
    settled = threading.Event()
    done = Path("/ledger/settled")

    def verify(session, key, root, service, follow=False):
        # Exercise the normal Gateway collector; do not send lifecycle or ACK here.
        service.stdin.write(b"R")
        service.stdin.flush()
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            if repair or follow:
                record = runtime._get(session)
                if root in record.terminal_receipts and not record.pending_terminal_receipts:
                    receipt = record.terminal_receipts[root]
                    event, = [e for e in record.history if e["sequence"] == receipt["sequence"]]
                    terminal = project_lifecycle_event(event, session, "trace-sibling" if follow and not repair else job["trace_id"])
                    assert terminal["outcome"] == "completed" and terminal["root_run_id"] == root
                    assert lifecycle_receipt(terminal) == receipt
                    service.stdin.write(b"1")
                    service.stdin.flush()
                    assert json.loads(service.stdout.readline())["requests"] == (1 if follow else 5)
                    assert service.wait(timeout=10) == 0
                    (done.with_name("followed") if follow else done).touch()
                    settled.set()
                    return
                time.sleep(0.5)
                continue
            reply = client.get(f"/internal/task-continuation/{job['conversation']}/reservations/{key}",
                               headers=headers).raise_for_status().json()
            row = reply["receipt"]
            if row["status"] == "settled":
                assert row["outcome"] == "completed" and row["run_id"] == root
                assert row["dispatch_attempts"] == 1 and not reply["may_dispatch"]
                service.stdin.write(b"1")
                service.stdin.flush()
                assert json.loads(service.stdout.readline())["requests"] == 5
                assert service.wait(timeout=10) == 0
                done.touch()
                settled.set()
                return
            time.sleep(1)
        raise AssertionError("missing Gateway settlement")

    def submit(session_id, content, **kwargs):
        follow = bool(launched)
        sibling = follow and not repair
        assert session_id == ("byq-session-sibling" if sibling else job["session_id"])
        if sibling:
            assert len(launched) == 1 and content == "请记录新的研究标的 AB-907。"
            assert not kwargs.get("continuation_budget") and not kwargs.get("conversation_context")
            assert settled.wait(timeout=30) and done.exists()
        elif follow:
            assert os.getenv("A3_FOLLOW") and repair and len(launched) == 1
            assert not kwargs.get("research_data_continuation_id")
            assert content == "刚才是哪只股票，哪一天？"
            assert settled.wait(timeout=10) and done.exists()
        elif repair:
            from historical import store
            boundary = runtime._get(session_id).recovery_boundary
            assert boundary["state"] == "acknowledged"
            events = store().read(session_id)
            assert [e["kind"] for e in events[-2:]] == ["session.closed", "session.reattached"]
            assert events[-1]["sequence"] == boundary["next_sequence"] == events[-2]["sequence"] + 1
            print("PASS durable reattachment and ACK before automatic read", flush=True)
            assert kwargs["research_data_continuation_id"] == kwargs["idempotency_key"]
            assert "600036.SH" in content
        else:
            carrier = kwargs["continuation_budget"]
            assert carrier["task_id"] == job["task"] and carrier["conversation_id"] == job["conversation"]
        service = subprocess.Popen(["node", "/probe/a3/services.mjs", "3" if follow else "2"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, env={"PATH":os.environ["PATH"], "HOME":"/tmp", "REAL_MCP":"1",
                "A3_TASK":"after-failure" if sibling else "follow" if follow else "repair" if repair else job["task"], "A3_PENDING":"1", "A3_INSTRUCTION":content})
        launched.append(service)
        assert json.loads(service.stdout.readline())[0] == content
        root = original(session_id, content, **kwargs)
        threading.Thread(target=verify, args=(session_id, kwargs.get("idempotency_key"), root, service, follow),
                         daemon=True).start()
        return root

    runtime.submit_prompt = submit
    uvicorn.run(main.app, uds="/rt/adapter.sock", access_log=True)
