"""Verify approved training completed without a second model run."""
import json
import os
import sys

from app.db import connect, create_db_engine, fetch_one

assert os.environ["BYQ_DATABASE_URL"] == "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
cases, results = map(json.loads, sys.argv[1:3])
case = next(c for c in cases if c["id"] == "ml")
assert len(results) == 1 and results[0]["id"] == "ml"
result = results[0]
assert result["submitted"] and result["persisted"] and not result["failure"]
assert result["approvalStatus"] == "submitted"
engine = create_db_engine()
try:
    with connect(engine) as conn:
        params = {"task": case["task"], "cid": case["conversation"], "approval": result["approvalId"],
                  "key": case["args"]["idempotency_key"],
                  "strategy": case["args"]["ml_strategy_artifact_id"],
                  "pool": case["args"]["stock_pool_snapshot_id"]}
        row = fetch_one(conn, """SELECT count(*) AS n FROM ml_training_runs j
            JOIN ml_training_receipt_watches w ON w.training_run_id=j.training_run_id
              AND w.workspace_id=j.workspace_id AND w.owner_principal=j.owner_principal
              AND w.state='confirmed' AND w.idempotency_key=:key
              AND w.identity_json->>'task_id'=j.task_id
            JOIN agent_approvals a ON a.resource_id=w.watch_id AND a.approval_id=:approval
              AND a.owner_principal=j.owner_principal AND a.status='approved'
              AND a.action='byq_ml_training_create' AND a.resource_type='ml_training_submission'
              AND a.continuation_status='submitted' AND a.execution_outcome='authorized'
            JOIN agent_runs r ON r.run_id=a.run_id AND r.workspace_id=j.workspace_id
            JOIN agent_acp_ml_approval_sources s ON s.watch_id=w.watch_id AND s.root_run_id=r.root_run_id
            JOIN research_tasks t ON t.task_id=j.task_id AND t.workspace_id=j.workspace_id
              AND t.owner_principal=j.owner_principal
            JOIN product_conversations c ON c.conversation_id=t.conversation_id AND c.conversation_id=:cid
              AND c.workspace_id=j.workspace_id AND c.owner_principal=j.owner_principal
            JOIN artifacts f ON f.artifact_id=j.feature_artifact_id AND f.task_id=j.task_id
              AND f.owner_principal=j.owner_principal AND f.workspace_id=j.workspace_id
              AND f.kind='ml_feature_snapshot' AND f.status='validated'
            JOIN artifacts m ON m.artifact_id=j.model_artifact_id AND m.task_id=j.task_id
              AND m.owner_principal=j.owner_principal AND m.workspace_id=j.workspace_id
              AND m.status='validated' AND m.kind IN ('ml_model','ml_model_bundle')
            WHERE j.task_id=:task AND j.status='completed'
              AND j.ml_strategy_artifact_id=:strategy AND j.stock_pool_snapshot_id=:pool
              AND a.continuation_root_id IS NULL""", params)
        count = fetch_one(conn, "SELECT count(*) AS n FROM ml_training_runs WHERE task_id=:task", params)
        assert row["n"] == count["n"] == 1, (row, count)
        print("PASS original conversation, exact approval, one completed training and validated artifacts")
finally:
    engine.dispose()
