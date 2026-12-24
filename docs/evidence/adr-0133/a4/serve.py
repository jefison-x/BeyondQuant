"""Observe the real Adapter and supply an isolated final model hop for each root."""
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import uvicorn
from packages.contracts.agent_run_lifecycle import lifecycle_receipt, project_lifecycle_event


def serve(main):
    runtime = main.adapter
    submit = runtime.submit_prompt
    roots = []
    deny = bool(os.environ.get("A4_DENY"))
    finished = threading.Event()
    # Observe the final Runner input without changing the environment or grants.
    from app.compat.acp_slot_transport import ProductRunnerClient
    start = ProductRunnerClient.start
    selectors = {}

    def observe_start(self, **kwargs):
        env = kwargs["env"]
        assert "BYQ_CONTINUATION_RESERVATION_ID" not in env
        selectors[kwargs["scope"]["root_run_id"]] = env.get("BYQ_RESEARCH_DATA_CONTINUATION_ID")
        return start(self, **kwargs)

    ProductRunnerClient.start = observe_start

    def verify(session, root, service, turn):
        service.stdin.write(b"R")
        service.stdin.flush()
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            record = runtime._get(session)
            if root in record.terminal_receipts and not record.pending_terminal_receipts:
                receipt = record.terminal_receipts[root]
                event, = [e for e in record.history if e["sequence"] == receipt["sequence"]]
                terminal = project_lifecycle_event(event, session, record.trace_id)
                assert terminal["outcome"] == "completed" and terminal["root_run_id"] == root
                assert lifecycle_receipt(terminal) == receipt
                service.stdin.write(b"1")
                service.stdin.flush()
                assert json.loads(service.stdout.readline())["requests"] == (1 if turn == 3 else 5 + int(deny and turn == 2))
                assert service.wait(timeout=10) == 0
                Path("/ledger/" + ("first", "settled", "followed")[turn-1]).touch()
                finished.set()
                return
            time.sleep(.2)
        raise AssertionError("terminal ACK missing")

    def observed(session_id, content, **kwargs):
        turn = len(roots) + 1
        assert turn <= 3
        if turn > 1:
            assert session_id == roots[0][0] and finished.wait(15)
        finished.clear()
        if turn == 2:
            assert kwargs["research_data_continuation_id"] == kwargs["idempotency_key"]
            assert "600036.SH" in content
        else:
            assert not kwargs.get("research_data_continuation_id")
        service = subprocess.Popen(["node", "/probe/a3/services.mjs", str(turn)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            env={"PATH":os.environ["PATH"], "HOME":"/tmp", "REAL_MCP":"1", "A3_PENDING":"1", "A4_NATIVE":"1",
                 "A4_DENY":"1" if deny and turn == 2 else "",
                 "A3_TASK":"follow" if turn == 3 else "repair", "A3_INSTRUCTION":content})
        assert json.loads(service.stdout.readline())[0] == content
        root = submit(session_id, content, **kwargs)
        expected = kwargs.get("research_data_continuation_id") if os.environ["A4"] == "--a4-rc4" else None
        assert selectors[root] == expected
        os.write(1, b"SLOT data-read\n" if expected else b"SLOT default\n")
        assert root not in {item[1] for item in roots}
        roots.append((session_id, root))
        threading.Thread(target=verify, args=(session_id, root, service, turn), daemon=True).start()
        return root

    runtime.submit_prompt = observed
    uvicorn.run(main.app, uds="/rt/adapter.sock")
