"""Verify Worker output without submitting a training request from this test."""
import json
import os
import sys
import time
from app import main
from app.db import connect, create_db_engine, execute, fetch_one

assert os.environ["BYQ_DATABASE_URL"] == "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
fixture = json.loads(sys.argv[1])
agent = fixture["agent"]
payload = fixture["payload"]
approval = main.agent_store.get_approval(fixture["approval"], trusted_owner="ml-contract-owner")
assert approval["status"] == "approved" and approval["continuation_status"] == "submitted"
assert approval["resource_id"] == fixture["watch"]
watch = main.ml_training_store.get_receipt_watch(payload["idempotency_key"],
    trusted_workspace=agent["x-byq-workspace-id"], trusted_owner="ml-contract-owner")
run_id = watch["training_run_id"]
assert run_id and watch["state"] == "confirmed"

# Reconstruct the crash point between the committed business receipt and
# the outer approval transaction. This is a synthetic DB fixture, not a kill.
scope = dict(approval_id=fixture["approval"], owner_principal="ml-contract-owner",
             workspace_id=agent["x-byq-workspace-id"], conversation_id=fixture["conversation"],
             session_id=fixture["session"], trace_id=fixture["trace"])
with main.agent_store._transaction() as conn:
    execute(conn, """UPDATE agent_approvals SET continuation_status='queued'
        WHERE approval_id=:approval_id AND continuation_attempt=0 AND continuation_root_id IS NULL""", scope)
claims = main.agent_store.pending_training_receipts(fixture["conversation"], trusted_context=scope)
assert claims == [{"approval_id": fixture["approval"], "continuation_attempt": 0}]

def never_submit(*_):
    raise AssertionError("confirmed receipt must not submit a second training")

assert main.agent_store.dispatch_approved_training(scope, never_submit, main.user_policy_store) == {
    "state": "submitted", "training_run_id": run_id}
assert not main.agent_store.pending_training_receipts(fixture["conversation"], trusted_context=scope)
print("PASS confirmed business receipt repairs uncommitted approval status without re-execution")
deadline = time.monotonic() + 150
while time.monotonic() < deadline:
    run = main.ml_training_store.get(run_id, trusted_workspace=agent["x-byq-workspace-id"],
                                    trusted_owner="ml-contract-owner")
    if run["status"] in ("completed", "failed", "cancelled"):
        break
    time.sleep(1)
assert run["status"] == "completed", (run["status"], run.get("error_code"))
model = main.research_store.get_artifact(run["model_artifact_id"])
assert model["kind"] == "ml_model" and model["status"] == "validated"
engine = create_db_engine()
with connect(engine) as conn:
    count = fetch_one(conn, "SELECT count(*) AS n FROM ml_training_runs WHERE task_id=:task",
                      {"task": payload["task_id"]})["n"]
assert count == 1
engine.dispose()
print("PASS automatic domain contract probe: one training run, confirmed watch, validated model")
