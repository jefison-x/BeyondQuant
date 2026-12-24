"""Native ML worker recovery on synthetic data in a disposable database."""
from datetime import date, timedelta
import os
import selectors
import subprocess
import sys
import tempfile
import time

from app.backtest import LocalObjectStore
from app.ml_strategy import normalize_ml_strategy
from app.ml_training import MLTrainingRunStore, build_feature_snapshot
from app.research import ResearchStore
from tests.workspace_helpers import trusted_agent_context


def main():
    assert "byq_domain_test" in os.environ["BYQ_DATABASE_URL"]
    context = trusted_agent_context("native-ml-owner", session_id="native-ml-original")
    dates = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(80)]
    strategy = normalize_ml_strategy({
        "schema_version": "ml-strategy-version.v1", "name": "Synthetic CPU",
        "learner": {"kind": "lightgbm_regression", "profile": "byq-lightgbm-cpu-v1"},
        "feature_set": {"id": "price-volume-basic-v1"},
        "target": {"kind": "forward_return", "horizon_sessions": 5},
        "split": {"train": {"start": dates[0], "end": dates[39]},
                  "validation": {"start": dates[40], "end": dates[59]},
                  "prediction": {"start": dates[60], "end": dates[79]}},
        "learner_parameters": {"num_leaves": 15, "learning_rate": 0.03},
        "signal_policy": {"kind": "top_n_equal_weight", "top_n": 20, "rebalance": "weekly"},
    })
    universe = {"membership_mode": "point_in_time", "stock_pool_id": "stock_pool_test",
        "stock_pool_snapshot_id": "snapshot_test", "membership_fingerprint": "membership-test",
        "symbols": ["000001.SZ", "000002.SZ"], "index_symbol": "000300.SH"}
    ready = {"research_view_sha256": "a" * 64, "research_bars": [
        {"symbol": symbol, "trade_date": day, "close": 10.0 + offset + i * .05 + (i % 3) * .01,
         "volume": 1000.0 + i * 10 + offset, "is_universe_member": not (offset == 1 and i == 45)}
        for offset, symbol in enumerate(universe["symbols"]) for i, day in enumerate(dates)]}
    research, runs = ResearchStore(), MLTrainingRunStore()
    claim_process = worker = None
    with tempfile.TemporaryDirectory(prefix="byq-ml-native-") as directory:
        try:
            task = research.create_task({"owner_principal": "native-ml-owner", "title": "Native CPU",
                "objective": "Synthetic worker recovery", "trace_id": "native-ml-trace",
                "idempotency_key": "native-ml-task"})
            artifact = research.create_artifact({"task_id": task["task_id"], "kind": "ml_strategy_version",
                "content": strategy, "lineage": [], "trace_id": "native-ml-trace",
                "idempotency_key": "native-ml-strategy"})
            artifact = research.transition("artifact", artifact["artifact_id"], "validated", "native-ml-valid")
            feature = build_feature_snapshot(strategy=strategy, universe=universe, ready_input=ready,
                readiness={"ready_input_sha256": "b" * 64})
            request = dict(workspace_id=context["x-byq-workspace-id"], owner_principal="native-ml-owner",
                task_id=task["task_id"], experiment_id=None, ml_strategy_artifact_id=artifact["artifact_id"],
                stock_pool_snapshot_id="snapshot_test", preparation={"strategy": strategy, "universe": universe},
                requirement={"requirement_sha256": "c" * 64}, readiness={"state": "ready"},
                trace_id="native-ml-trace", idempotency_key="native-ml-training")
            run = runs.create_waiting(**request)
            assert runs.create_waiting(**request)["training_run_id"] == run["training_run_id"]
            run_id = str(run["training_run_id"])
            runs.promote_ready(run_id, feature)
            # Claim in a separate process and kill it before work can finish.
            claim_code = ("from app.ml_training import MLTrainingRunStore; import time; "
                          "s=MLTrainingRunStore(); r=s.claim_next('killed-process'); "
                          "print(r['training_run_id'],flush=True); time.sleep(300)")
            claim_process = subprocess.Popen([sys.executable, "-c", claim_code],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            selector = selectors.DefaultSelector()
            selector.register(claim_process.stdout, selectors.EVENT_READ)
            assert selector.select(30), "claim process timed out"
            assert claim_process.stdout.readline().strip() == run_id
            selector.close()
            claim_process.kill()
            claim_process.communicate(timeout=10)
            assert claim_process.returncode != 0
            runs._execute("UPDATE ml_training_runs SET lease_expires_at=now()-interval '1 second' WHERE training_run_id=:id",
                          {"id": run_id})
            env = {**os.environ, "BYQ_ML_OBJECT_ROOT": directory, "BYQ_ML_POLL_SECONDS": "0.2",
                   "BYQ_ML_WORKER_ID": "recovered-native-worker", "OMP_NUM_THREADS": "1",
                   "OPENBLAS_NUM_THREADS": "1"}
            with tempfile.TemporaryFile(mode="w+") as log:
                worker = subprocess.Popen([sys.executable, "/app/workers/ml/worker.py"], env=env,
                                          stdout=log, stderr=log, text=True)
                deadline = time.monotonic() + 120
                while time.monotonic() < deadline:
                    current = runs.get(run_id, trusted_workspace=context["x-byq-workspace-id"],
                                       trusted_owner="native-ml-owner")
                    if current["status"] in ("completed", "failed"):
                        break
                    if worker.poll() is not None:
                        log.seek(0)
                        raise RuntimeError("native worker exited: " + log.read()[-4000:])
                    time.sleep(.2)
                if current["status"] != "completed":
                    log.seek(0)
                    raise RuntimeError(f"native training {current['status']}: {current}; {log.read()[-4000:]}")
                worker.terminate()
                worker.wait(timeout=15)
                assert worker.returncode == 0
            assert current["attempt_count"] == 2 and current["worker_id"] == "recovered-native-worker"
            model = research.get_artifact(current["model_artifact_id"])
            assert model["kind"] == "ml_model" and model["status"] == "validated"
            payload = LocalObjectStore(directory).get(model["content"]["object_reference"])
            assert b"tree" in payload[:200] and len(payload) > 100
            assert runs.create_waiting(**request)["training_run_id"] == run_id
            fresh = trusted_agent_context("native-ml-owner", session_id="native-ml-new")
            assert runs.get(run_id, trusted_workspace=fresh["x-byq-workspace-id"],
                            trusted_owner="native-ml-owner")["model_artifact_id"] == model["artifact_id"]
            print(f"PASS native LightGBM worker recovery: attempts=2 model=validated bytes={len(payload)} "
                  "idempotent replay and new-session read verified", flush=True)
        finally:
            for process in (claim_process, worker):
                if process is not None and process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
            runs.close()
            research.close()


if __name__ == "__main__":
    main()
