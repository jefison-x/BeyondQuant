"""Seed terminal synthetic resources in the disposable qualification database only.

No worker or provider is invoked. These minimal read fixtures exercise the real
Backend/MCP read and ownership paths. They do not prove job creation or execution.
"""
import os
from uuid import uuid4

from app.db import execute, fetch_one
from app.factor_job import FactorJobStore
from app.ml_training import MLTrainingRunStore
from app.optimization_job import OptimizationJobStore


def seed(role, ctx, task):
    assert __debug__ and os.environ["BYQ_DATABASE_URL"] == (
        "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
    )
    if role == "market_researcher":
        from app.market_data import MarketDataStore
        from tests.test_market_data import _row
        daily = MarketDataStore()
        try:
            daily.import_bars([_row(symbol="600036.SH", trade_date="20241118")])
        finally:
            daily.close()
        return "byq_market_daily", {"ts_code": "600036.SH", "trade_date": "20241118"}
    if role == "strategy_researcher":
        return "byq_research_get", {"entity_type": "research_task", "entity_id": task}

    owner = ctx["x-byq-owner-principal"]
    workspace = ctx["x-byq-workspace-id"]
    trace = ctx["x-byq-trace-id"]
    suffix = uuid4().hex
    if role == "factor_researcher":
        store = FactorJobStore()
        identity = "factorjob_" + suffix
        tool, args = "byq_factor_job_get", {"job_id": identity}
    elif role == "backtest_analyst":
        store = OptimizationJobStore()
        identity = "optimizationjob_" + suffix
        tool, args = "byq_optimization_get", {"job_id": identity}
    elif role == "ml_researcher":
        store = MLTrainingRunStore()
        identity = "mlrun_" + suffix
        tool, args = "byq_ml_training_get", {"training_run_id": identity}
    else:
        raise ValueError("unsupported qualification role")

    try:
        with store._transaction() as conn:
            row = fetch_one(conn, """SELECT task_id FROM research_tasks
                WHERE task_id=:task AND owner_principal=:owner
                  AND workspace_id=:workspace AND trace_id=:trace FOR SHARE""",
                {"task": task, "owner": owner, "workspace": workspace, "trace": trace})
            assert row is not None
            params = {"id": identity, "task": task, "owner": owner, "workspace": workspace,
                      "trace": trace, "key": "qualification-" + suffix, "hash": "0" * 64}
            # Terminal rows cannot be picked up by a worker. These deliberately
            # omit executable input and are used exclusively for read qualification.
            if role == "factor_researcher":
                execute(conn, """INSERT INTO factor_jobs
                    (job_id,task_id,workspace_id,owner_principal,trace_id,idempotency_key,
                     request_hash,input_manifest_id,request_json,status,created_at,updated_at)
                    VALUES (:id,:task,:workspace,:owner,:trace,:key,:hash,'fixture',
                            CAST('{}' AS jsonb),'cancelled',now(),now())""", params)
            elif role == "backtest_analyst":
                execute(conn, """INSERT INTO optimization_jobs
                    (job_id,task_id,workspace_id,owner_principal,trace_id,idempotency_key,
                     request_hash,request_json,status,created_at,updated_at)
                    VALUES (:id,:task,:workspace,:owner,:trace,:key,:hash,
                            CAST('{"objective":"total_return","candidates":[{"id":"fixture-a"},{"id":"fixture-b"}]}' AS jsonb),
                            'cancelled',now(),now())""", params)
            else:
                execute(conn, """INSERT INTO ml_training_runs
                    (training_run_id,task_id,workspace_id,owner_principal,trace_id,idempotency_key,
                     request_hash,ml_strategy_artifact_id,stock_pool_snapshot_id,preparation_json,
                     requirement_json,readiness_json,status,created_at,updated_at)
                    VALUES (:id,:task,:workspace,:owner,:trace,:key,:hash,'fixture','fixture',
                            CAST('{}' AS jsonb),CAST('{}' AS jsonb),CAST('{}' AS jsonb),
                            'cancelled',now(),now())""", params)
    finally:
        store.close()
    return tool, args
