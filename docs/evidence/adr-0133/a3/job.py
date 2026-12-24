"""Synthetic Backend only. Run in a separate process from the serving API."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import pytest

from app.research import ResearchStore
from tests.test_continuation_budget_ledger import close_fixture
from tests.test_data_ready_continuation import setup_ready

path = Path("/ledger/job.json")
if sys.argv[1] == "seed":
    with pytest.MonkeyPatch.context() as patch, TemporaryDirectory() as tmp:
        f = setup_ready(patch, Path(tmp))
        try:
            context = f["context"]
            data = {key: context[key] for key in ("session_id", "workspace_id", "trace_id", "owner_principal")}
            data.update(task=f["payload"]["task_id"], job=f["job_id"], artifact=f["artifact_id"],
                        conversation=f["conversation"])
            f["jobs"]._execute("UPDATE signal_producer_jobs SET status='running', result_artifact_id=NULL "
                               "WHERE job_id=:job", {"job": data["job"]})
            assert f["store"].get_task_handoff(data["task"], trusted_context=context)["state"] == "waiting_job"
            path.write_text(json.dumps(data))
            print(data["workspace_id"])
        finally:
            close_fixture(f)
elif sys.argv[1] == "isolate":
    # Seed a pre-existing catalog quarantine only in the disposable fixture.
    data = json.loads(path.read_bytes())
    store = ResearchStore()
    try:
        store._execute("UPDATE product_conversations SET execution_state='isolated' "
                       "WHERE workspace_id=:workspace AND owner_principal=:owner "
                       "AND runtime_session_id='byq-session-sibling' AND trace_id='trace-sibling'",
                       {"workspace": data["workspace_id"], "owner": data["owner_principal"]})
    finally:
        store.close()
elif sys.argv[1] == "complete":
    data = json.loads(path.read_bytes())
    store = ResearchStore()
    try:
        store._execute("UPDATE signal_producer_jobs SET status='completed', result_artifact_id=:artifact, "
                       "updated_at=now() WHERE job_id=:job AND status='running'",
                       {"artifact": data["artifact"], "job": data["job"]})
    finally:
        store.close()
else:
    raise ValueError()
