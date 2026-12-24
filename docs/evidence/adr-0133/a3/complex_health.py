"""Read-only health and queue checks for the disposable complex benchmark."""
import json
import os
from pathlib import Path
import sys
import time

from app.db import connect, create_db_engine, fetch_one

assert os.environ["BYQ_DATABASE_URL"] == "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
if sys.argv[1] == "heartbeat":
    stamp = Path("/ledger/complex-worker-heartbeat").stat().st_mtime_ns
    if time.time_ns() - stamp > 5_000_000_000:
        raise RuntimeError("complex worker heartbeat is stale")
    print(stamp)
elif sys.argv[1] == "active":
    cases = json.loads(sys.argv[2])
    assert [c["id"] for c in cases] == ["factor", "strategy", "backtest", "ml"]
    tasks = [c["task"] for c in cases]
    engine = create_db_engine()
    try:
        with connect(engine) as conn:
            count = 0
            for table, states in (
                ("factor_jobs", "'queued','running'"),
                ("signal_producer_jobs", "'waiting_for_data','queued','running'"),
                ("backtest_jobs", "'queued','running'"),
                ("ml_training_runs", "'waiting_for_data','queued','running'"),
            ):
                row = fetch_one(conn, f"SELECT count(*) AS n FROM {table} "
                    f"WHERE task_id IN (:t0,:t1,:t2,:t3) AND status IN ({states})", {f"t{i}": t for i,t in enumerate(tasks)})
                count += row["n"]
            row = fetch_one(conn, """SELECT count(*) AS n FROM agent_approvals a
                JOIN agent_runs r ON r.run_id=a.run_id
                JOIN product_conversations c ON c.runtime_session_id=r.session_id
                  AND c.owner_principal=r.owner_principal AND c.workspace_id=r.workspace_id
                  AND c.trace_id=r.trace_id
                WHERE c.conversation_id IN (:c0,:c1,:c2,:c3) AND a.status='pending'""",
                {f"c{i}": c["conversation"] for i,c in enumerate(cases)})
            print(count + row["n"])
    finally:
        engine.dispose()
else:
    raise ValueError("unknown health check")
