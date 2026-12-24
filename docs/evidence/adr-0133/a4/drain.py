"""Close the settled rc2 root with the original Gateway collector still connected."""
import json
import time
from pathlib import Path

import httpx
from actual_gateway.app.task_continuation import TaskContinuationDelivery
from actual_gateway.app.trace_store import TraceStore

root = Path("/traces")
delivery = TaskContinuationDelivery(root, None)
registration, = root.glob("*.continuation.json")
ctx = delivery._read_context(registration)
session = ctx["session_id"]
job = Path("/ledger/job.json")
data = json.loads(job.read_text())
assert ctx["owner"] == data["owner_principal"] and ctx["workspace_id"] == data["workspace_id"]
assert Path("/ledger/first").exists()
store = TraceStore(root)
assert store.read(session)[-1]["kind"] == "session.result"
with httpx.Client(transport=httpx.HTTPTransport(uds="/rt/adapter.sock")) as client:
    client.post(f"http://adapter/internal/runtime/sessions/{session}/release",
                params={"preserve_conversation": "true"}).raise_for_status()
for _ in range(100):
    if store.read(session)[-1]["kind"] == "session.closed":
        break
    time.sleep(.1)
else:
    raise AssertionError("Gateway has not collected the release event")
data.update(conversation=ctx["conversation_id"], session_id=session, trace_id=ctx["trace_id"])
job.with_name("browser-job.json").write_text(json.dumps(data))
print("PASS Gateway collected actual rc2 release and retained original registration")
