"""Run isolated business coordinators without submitting or approving work."""
import json
import os
from pathlib import Path
import select
import socket
import socketserver
import sys
import threading
import time

from app.backtest import BacktestJobStore, BacktestWorker, LocalObjectStore, BACKTEST_CLAIM_LEASE_SECONDS
from app.db import connect, create_db_engine, fetch_one
from app.factor_job import FactorJobStore
from app.market_automation import MarketAutomationStore
from app.market_readiness import MarketReadinessStore
from app.research import ResearchStore
from app.signal_producer import SignalJobStore, SignalProducerCoordinator, promote_waiting_signal_jobs
from workers.factor.worker import FactorWorker
from workers.signal.worker import HttpSandboxExecutor

assert os.environ["BYQ_DATABASE_URL"] == "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
cases = json.loads(sys.argv[1])
assert [c["id"] for c in cases] == ["factor", "strategy", "backtest", "ml"]
assert len({c["task"] for c in cases}) == len({c["conversation"] for c in cases}) == 4
tasks = {c["task"] for c in cases}


class Bridge(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as upstream:
            upstream.settimeout(360)
            upstream.connect("/bridge/sandbox.sock")
            peers = (self.request, upstream)
            while True:
                readable, _, _ = select.select(peers, [], [], 360)
                if not readable:
                    return
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    (upstream if source is self.request else self.request).sendall(data)


class BridgeServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


bridge = BridgeServer(("127.0.0.1", 0), Bridge)
threading.Thread(target=bridge.serve_forever, daemon=True).start()
sandbox_url = f"http://127.0.0.1:{bridge.server_address[1]}"
# The only destination is the isolated Unix socket above.
os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ["no_proxy"] = "127.0.0.1,localhost"

engine = create_db_engine()
factor_jobs = FactorJobStore()
signal_jobs = SignalJobStore()
backtests = BacktestJobStore()
research = ResearchStore()
readiness = MarketReadinessStore()
automation = MarketAutomationStore()
factor = FactorWorker(factor_jobs, research, worker_id="isolated-complex-factor")
signal = SignalProducerCoordinator(signal_jobs, research, HttpSandboxExecutor(sandbox_url))
backtest = BacktestWorker(backtests, research, LocalObjectStore.from_env())
heartbeat = Path("/ledger/complex-worker-heartbeat")


def require_synthetic_queue():
    # The disposable database must contain no active work outside the four frozen cases.
    with connect(engine) as conn:
        for table, states in (
            ("factor_jobs", "'queued','running'"),
            ("signal_producer_jobs", "'waiting_for_data','queued','running'"),
            ("backtest_jobs", "'queued','running'"),
        ):
            params = {f"task{i}": task for i, task in enumerate(sorted(tasks))}
            placeholders = ",".join(":" + key for key in params)
            row = fetch_one(conn, f"SELECT count(*) AS n FROM {table} WHERE status IN ({states}) "
                            f"AND task_id NOT IN ({placeholders})", params)
            if row["n"]:
                raise RuntimeError(f"unexpected active work in {table}")


try:
    while True:
        heartbeat.touch()
        require_synthetic_queue()
        factor.run_once()
        promote_waiting_signal_jobs(signal_jobs, readiness, automation)
        signal_result = signal.run_next()
        if signal_result and signal_result["status"] == "failed":
            # Synthetic benchmark only. Preserve the reason for qualification diagnostics.
            print(json.dumps({"stage": "signal", "job_id": signal_result["job_id"],
                              "error_code": signal_result.get("error_code"),
                              "error_detail": signal_result.get("error_detail")}), flush=True)
        backtests.requeue_stale(older_than_seconds=BACKTEST_CLAIM_LEASE_SECONDS)
        job_id = backtests.next_queued_id()
        if job_id:
            backtest.run_once(job_id)
        time.sleep(1)
finally:
    bridge.shutdown()
    bridge.server_close()
    factor_jobs.close()
    signal_jobs.close()
    backtests.close()
    research.close()
    readiness.close()
    automation.close()
    engine.dispose()
