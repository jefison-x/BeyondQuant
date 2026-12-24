"""Disposable database test of approved backtest execution and worker recovery."""
import ast
import os
import subprocess
import sys
from pathlib import Path
import time

from app.backtest import BACKTEST_CLAIM_LEASE_SECONDS
from app.signal_producer import SignalProducerCoordinator, promote_waiting_signal_jobs
from app.backtest_task import task_id_from_signal_job
from workers.signal.worker import HttpSandboxExecutor
from tests import test_signal_producer as fixture_module

def frozen_strategy_script():
    tree = ast.parse(Path("/seed/complex_seed.py").read_text())
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Subscript)
            and isinstance(node.targets[0].value, ast.Name)
            and node.targets[0].value.id == "strategy"
            and isinstance(node.targets[0].slice, ast.Constant)
            and node.targets[0].slice.value == "script"
            and isinstance(node.value, ast.Constant)):
            return node.value.value
    raise AssertionError("frozen backtest strategy script not found")



def test_backtest_approval_and_restart(monkeypatch, tmp_path):
    assert os.environ["BYQ_DATABASE_URL"] == "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
    original = fixture_module._strategy
    monkeypatch.setattr(fixture_module, "_strategy", lambda: {**original(), "script": frozen_strategy_script()})
    f = fixture_module._seed_ready_signal_fixture(monkeypatch, tmp_path)
    # The frozen two-day moving average needs a third session for the next-open fill.
    f.market.import_bars([fixture_module._bar("20260107", 12.0)])
    f.automation._execute("""INSERT INTO market_trading_sessions
        (trade_date,exchange,is_open,data_source,request_fingerprint,retrieved_at,content_sha256,updated_at)
        VALUES ('20260107','SSE',TRUE,'tushare','cal',now(),'cal3',now())""")
    f.readiness._execute("""INSERT INTO market_daily_status
        (symbol,trade_date,is_suspended,pre_close,up_limit,down_limit,data_source,
         provenance_json,content_sha256,updated_at)
        VALUES (:symbol,'20260107',FALSE,11,13.2,10.8,'tushare','{}','status-3',now())""",
        {"symbol": fixture_module.SYMBOL})
    f.readiness._execute("""INSERT INTO market_adjustment_factors
        (symbol,trade_date,adj_factor,data_source,provenance_json,content_sha256,updated_at)
        VALUES (:symbol,'20260107',1,'tushare','{}','factor-3',now())""",
        {"symbol": fixture_module.SYMBOL})
    f.readiness._execute("""INSERT INTO market_session_supplement_completeness
        (trade_date,adjustment_complete,corporate_actions_complete,factor_row_count,
         corporate_action_row_count,content_sha256,provenance_json,verified_at)
        VALUES ('20260107',TRUE,TRUE,1,0,'supplement-3','{}',now())""")
    client = f.client
    request = {
        "task_id": f.task["task_id"],
        "strategy_version_artifact_id": f.version["artifact"]["artifact_id"],
        "stock_pool_snapshot_id": f.pool["snapshot"]["snapshot_id"],
        "start_date": "2026-01-05", "end_date": "2026-01-07",
        "parameters": {"lookback": 2}, "execution": {"lot_size": 100, "max_runtime_seconds": 5},
        "order_quantity": 100, "idempotency_key": "backtest-probe-create",
    }
    prepared = client.post("/v1/research/backtest-tasks/prepare",
        json={k: v for k, v in request.items() if k not in {"trace_id", "idempotency_key"}})
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["task"]["blockers"][0]["code"] == "approval_required"
    rejected = client.post("/v1/research/backtest-tasks", json=request)
    assert rejected.status_code == 422, rejected.text
    assert f.jobs.list_jobs(trusted_owner="signal-owner")["total"] == 0
    approval = client.post("/v1/research/strategies/approvals", json={
        "task_id": f.task["task_id"], "strategy_version_artifact_id": f.version["artifact"]["artifact_id"],
        "reviewer_principal": "signal-owner", "decision": "approved",
        "trace_id": "signal-trace", "idempotency_key": "backtest-probe-approval",
    })
    assert approval.status_code == 201, approval.text
    created = client.post("/v1/research/backtest-tasks", json=request)
    assert created.status_code == 202, created.text
    created_task = created.json()["task"]
    signal_id = created_task["references"]["signal_producer_job_id"]
    assert promote_waiting_signal_jobs(f.jobs, f.readiness, f.automation) == 1
    produced = SignalProducerCoordinator(f.jobs, f.research, HttpSandboxExecutor("http://127.0.0.1:8500")).run_next()
    assert produced and produced["status"] == "completed", produced
    task_id = task_id_from_signal_job(signal_id)
    ready = client.get(f"/v1/research/backtest-tasks/{task_id}")
    assert ready.status_code == 200 and ready.json()["task"]["phase"] == "ready_to_execute", ready.text
    assert f.backtests.next_queued_id() is None
    executed = client.post(f"/v1/research/backtest-tasks/{task_id}/execute")
    assert executed.status_code == 200, executed.text
    job = executed.json()["task"]["references"]["backtest_job_id"]
    retry = client.post(f"/v1/research/backtest-tasks/{task_id}/execute")
    assert retry.status_code == 200 and retry.json()["task"]["references"]["backtest_job_id"] == job, retry.text

    # A separate process claims the job, then is killed before writing a result.
    child = subprocess.Popen([sys.executable, "-c",
        "from app.backtest import BacktestJobStore; import sys,time; "
        "s=BacktestJobStore(); j=s.claim(sys.argv[1]); print(j['status'], flush=True); time.sleep(60)", job],
        stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "running"
    finally:
        child.kill()
        child.wait(timeout=5)
    # Advance the isolated lease only. The production worker performs requeue itself.
    f.backtests._execute("UPDATE backtest_jobs SET updated_at='2000-01-01T00:00:00+00:00' WHERE job_id=:id", {"id": job})
    worker = subprocess.Popen([sys.executable, "-m", "workers.backtest.worker"],
        env={**os.environ, "BYQ_BACKTEST_OBJECT_ROOT": str(tmp_path / "backtest-objects"),
             "BYQ_BACKTEST_POLL_SECONDS": "0.1"}, stdout=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            row = f.backtests.get(job)
            if row["status"] in {"completed", "failed", "cancelled"}:
                break
            time.sleep(0.1)
        assert row["status"] == "completed", row
        assert row["attempts"] == 2 and row["result_artifact_id"], row
        result = client.get(f"/v1/research/backtests/{job}/result")
        assert result.status_code == 200, result.text
        assert result.json()["result"]["trade_count"] >= 1, result.text
        completed = client.get(f"/v1/research/backtest-tasks/{task_id}")
        assert completed.json()["task"]["phase"] == "completed", completed.text
        assert completed.json()["task"]["references"]["result_artifact_id"] == row["result_artifact_id"]
        again = client.post(f"/v1/research/backtest-tasks/{task_id}/execute")
        assert again.status_code == 200 and again.json()["task"]["references"]["backtest_job_id"] == job, again.text
        assert f.backtests.next_queued_id() is None
        print(f"PASS approval_required, real sandbox, explicit execute, idempotent execute, killed claim, "
              f"native worker recovery, attempts={row['attempts']}, trades={result.json()['result']['trade_count']}")
    finally:
        worker.terminate()
        worker.wait(timeout=5)
