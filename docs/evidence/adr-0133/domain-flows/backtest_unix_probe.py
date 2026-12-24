"""Reproduce the complete frozen seed through the actual Unix-socket coordinator."""
import json
import os
import subprocess
import sys
import time

import pytest
from fastapi.testclient import TestClient

from app import main
from app.conversation_catalog import ConversationCatalogStore
from app.db import connect, create_db_engine, fetch_one
from app.signal_producer import SignalJobStore
from tests.workspace_helpers import trusted_agent_context


@pytest.mark.parametrize("broken", [True, False], ids=["old-prev-close", "fixed-seed"])
def test_backtest_frozen_seed_unix(tmp_path, broken):
    assert os.environ["BYQ_DATABASE_URL"] == "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
    base = trusted_agent_context("live-research")
    conversations = ConversationCatalogStore()
    sessions = []
    for case in ("factor", "strategy", "backtest", "ml"):
        conversation = conversations.create("live-research", f"session-{case}", f"trace-{case}")
        sessions.append({"id": case, "conversation": conversation["conversation_id"]})
    conversations.close()
    seed = subprocess.run([sys.executable, "/seed/complex_seed.py", json.dumps(sessions)],
                          check=True, capture_output=True, text=True, timeout=90)
    cases = json.loads(seed.stdout.strip().splitlines()[-1])
    case = cases[2]
    engine = create_db_engine()
    if broken:
        with engine.begin() as conn:
            from sqlalchemy import text
            conn.execute(text("""UPDATE market_daily_status s SET pre_close=b.close-0.02
                FROM market_daily_bars b WHERE s.symbol=b.symbol AND s.trade_date=b.trade_date"""))
    headers = {**base, "x-byq-session-id": "session-backtest", "x-byq-trace-id": case["trace"],
               "x-byq-dsh-run-id": "fixture-backtest"}
    client = TestClient(main.app)
    created = client.post("/v1/research/backtest-tasks", headers=headers, json=case["args"])
    assert created.status_code == 202, created.text
    task_id = created.json()["task"]["backtest_task_id"]
    signal_id = created.json()["task"]["references"]["signal_producer_job_id"]
    log = tmp_path / "coordinator.log"
    with log.open("w") as output:
        worker = subprocess.Popen([sys.executable, "/seed/complex_worker.py", json.dumps(cases)],
                                  stdout=output, stderr=subprocess.STDOUT)
        try:
            store = SignalJobStore()
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                signal = store.get(signal_id, trusted_owner="live-research")
                if signal["status"] in {"completed", "failed"}:
                    break
                assert worker.poll() is None, log.read_text()
                time.sleep(.2)
            if broken:
                assert signal["status"] == "failed", signal
                assert signal["error_code"] == "signal_execution_failed", signal
                # The coordinator logs the original validation error in its traceback.
                for _ in range(20):
                    if "prev_close is inconsistent" in log.read_text():
                        break
                    time.sleep(.1)
                assert "prev_close is inconsistent" in log.read_text(), log.read_text()
                print("PASS original synthetic previous-close defect reproduced through Unix sandbox")
            else:
                assert signal["status"] == "completed", (signal, log.read_text())
                ready = client.get(f"/v1/research/backtest-tasks/{task_id}", headers=headers)
                assert ready.json()["task"]["phase"] == "ready_to_execute", ready.text
                executed = client.post(f"/v1/research/backtest-tasks/{task_id}/execute", headers=headers)
                assert executed.status_code == 200, executed.text
                job = executed.json()["task"]["references"]["backtest_job_id"]
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    result = client.get(f"/v1/research/backtests/{job}/result", headers=headers)
                    if result.status_code == 200:
                        break
                    time.sleep(.2)
                assert result.status_code == 200, (result.text, log.read_text())
                assert result.json()["result"]["trade_count"] > 0, result.text
                print("PASS fixed complete seed through Unix sandbox and actual coordinator, "
                      f"trades={result.json()['result']['trade_count']}")
            store.close()
        finally:
            worker.terminate()
            worker.wait(timeout=5)
            engine.dispose()
