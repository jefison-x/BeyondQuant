"""Signed, explicit backtest intent survives approval and worker restarts."""
import os
import subprocess
import sys
import time

import pytest

from app import main
from app.backtest_auto import advance_backtest_intents
from app.user_policy import UserPolicyStore
from tests import test_acp_backtest_task_submission as acp
from tests.test_backtest_auto import _signed_pending
from tests import test_signal_producer as signal

def test_signed_approval_wakes_real_workers(monkeypatch, tmp_path):
    assert os.environ["BYQ_DATABASE_URL"] == "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
    # Seed the isolated market data and real sandbox script.
    from tests.test_signal_producer import _seed_ready_signal_fixture
    from pathlib import Path
    import ast
    tree = ast.parse(Path("/seed/complex_seed.py").read_text())
    script = next(node.value.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
        and len(node.targets) == 1 and isinstance(node.targets[0], ast.Subscript)
        and isinstance(node.targets[0].value, ast.Name) and node.targets[0].value.id == "strategy"
        and isinstance(node.targets[0].slice, ast.Constant) and node.targets[0].slice.value == "script"
        and isinstance(node.value, ast.Constant))
    original = signal._strategy
    monkeypatch.setattr(signal, "_strategy", lambda: {**original(), "script": script})
    seed = _seed_ready_signal_fixture(monkeypatch, tmp_path)
    seed.market.import_bars([signal._bar("20260107", 12.0)])
    seed.automation._execute("""INSERT INTO market_trading_sessions
        (trade_date,exchange,is_open,data_source,request_fingerprint,retrieved_at,content_sha256,updated_at)
        VALUES ('20260107','SSE',TRUE,'tushare','cal',now(),'cal3',now())""")
    seed.readiness._execute("""INSERT INTO market_daily_status
        (symbol,trade_date,is_suspended,pre_close,up_limit,down_limit,data_source,
         provenance_json,content_sha256,updated_at)
        VALUES (:symbol,'20260107',FALSE,11,13.2,10.8,'tushare','{}','status-3',now())""", {"symbol": signal.SYMBOL})
    seed.readiness._execute("""INSERT INTO market_adjustment_factors
        (symbol,trade_date,adj_factor,data_source,provenance_json,content_sha256,updated_at)
        VALUES (:symbol,'20260107',1,'tushare','{}','factor-3',now())""", {"symbol": signal.SYMBOL})
    seed.readiness._execute("""INSERT INTO market_session_supplement_completeness
        (trade_date,adjustment_complete,corporate_actions_complete,factor_row_count,
         corporate_action_row_count,content_sha256,provenance_json,verified_at)
        VALUES ('20260107',TRUE,TRUE,1,0,'supplement-3','{}',now())""")
    fixture = _signed_pending(monkeypatch, tmp_path)
    policy = UserPolicyStore()
    processes = []
    try:
        created = acp._post_create(fixture)
        assert created.status_code == 202, created.text
        task = created.json()["task"]
        assert task["phase"] == "waiting_for_approval", task
        signal_id = task["references"]["signal_producer_job_id"]
        replay = acp._post_create(fixture)
        assert replay.status_code == 202 and replay.json()["task"]["backtest_task_id"] == task["backtest_task_id"]
        forged = acp._post_create(fixture, payload={**fixture["arguments"], "execute_after_approval": False})
        assert forged.status_code in {403, 409}, forged.text
        assert advance_backtest_intents(fixture["jobs"], policy, lambda *_: pytest.fail("premature execution")) == 0
        env = {**os.environ, "BYQ_BACKTEST_OBJECT_ROOT": str(tmp_path / "objects"),
               "BYQ_SIGNAL_POLL_SECONDS": "0.2", "BYQ_BACKTEST_POLL_SECONDS": "0.2"}
        logs = []
        def start_worker(path):
            log = (tmp_path / (path + "-" + str(len(processes)) + ".log")).open("w")
            logs.append(log)
            process = subprocess.Popen([sys.executable, "/app/workers/" + path + "/worker.py"],
                env=env, stdout=log, stderr=subprocess.STDOUT)
            processes.append(process)
            return process
        signal_worker = start_worker("signal")
        # The pending intent is durable across a worker restart before approval.
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            checked = fixture["jobs"]._fetch_one(
                "SELECT auto_execution_checked_at FROM signal_producer_jobs WHERE job_id=:id", {"id": signal_id})
            if checked["auto_execution_checked_at"] is not None:
                break
            assert signal_worker.poll() is None, [p.read_text() for p in tmp_path.glob("*.log")]
            time.sleep(.2)
        assert checked["auto_execution_checked_at"] is not None
        signal_worker.terminate()
        signal_worker.wait(timeout=10)
        approval = fixture["client"].post("/v1/research/strategies/approvals", json={
            "task_id": fixture["task"]["task_id"],
            "strategy_version_artifact_id": fixture["arguments"]["strategy_version_artifact_id"],
            "reviewer_principal": "product-user", "decision": "approved",
            "trace_id": "byq-trace-approval", "idempotency_key": "auto-approval",
        }, headers=fixture["human_context"])
        assert approval.status_code == 201, approval.text
        signal_worker = start_worker("signal")
        deadline = time.monotonic() + 50
        while time.monotonic() < deadline:
            row = fixture["jobs"].get(signal_id, trusted_owner="product-user")
            if row["status"] == "completed":
                break
            assert signal_worker.poll() is None, [p.read_text() for p in tmp_path.glob("*.log")]
            time.sleep(.2)
        assert row["status"] == "completed", row
        # Restart after signal completion. A previously dispatched backtest is reused.
        signal_worker.terminate()
        signal_worker.wait(timeout=10)
        signal_worker = start_worker("signal")
        start_worker("backtest")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            current = fixture["client"].get("/v1/research/backtest-tasks/" + task["backtest_task_id"],
                                            headers=fixture["human_context"]).json()["task"]
            if current["phase"] == "completed":
                break
            time.sleep(.2)
        assert current["phase"] == "completed", (current, [p.read_text() for p in tmp_path.glob("*.log")])
        advance_backtest_intents(fixture["jobs"], policy, lambda *_: pytest.fail("duplicate execution"))
        assert fixture["backtests"]._fetch_one("SELECT count(*) AS n FROM backtest_jobs WHERE task_id=:task",
            {"task": fixture["task"]["task_id"]})["n"] == 1
        print("PASS signed explicit intent, approval wake, real signal and backtest workers, restart, one job")
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
        for log in locals().get("logs", []):
            log.close()
        policy.close()
        acp._close_setup(fixture)
