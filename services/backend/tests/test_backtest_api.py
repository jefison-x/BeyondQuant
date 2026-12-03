from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from threading import Event

import os

import pytest

from fastapi.testclient import TestClient

from app import main
from app import backtest as backtest_module
from app.backtest import (
    BacktestJobStore,
    BacktestWorker,
    LocalObjectStore,
    ObjectIntegrityError,
    membership_fingerprint,
)
from app.research import ResearchStore
from tests.workspace_helpers import trusted_agent_context


pytestmark = pytest.mark.skipif(
    not os.environ.get("BYQ_DATABASE_URL"),
    reason="BYQ_DATABASE_URL is not set",
)


SYMBOL = "000001.SZ"


def _strategy() -> dict[str, object]:
    return {
        "strategy_id": "MomentumStrategy",
        "name": "Momentum",
        "category": "momentum",
        "description": "A bounded strategy fixture.",
        "parameters": {"lookback": 20},
        "parameter_schema": {"lookback": {"type": "integer", "minimum": 1}},
        "source_type": "python_script",
        "script": "class CustomStrategy:\n    def generate_signals(self, data, parameters=None):\n        return {}",
    }


def test_backtest_submit_worker_and_get_flow(monkeypatch, tmp_path) -> None:
    store = ResearchStore()
    jobs = BacktestJobStore()
    monkeypatch.setattr(main, "research_store", store)
    monkeypatch.setattr(main, "backtest_store", jobs)
    monkeypatch.setattr(main, "backtest_objects", LocalObjectStore(tmp_path / "objects"))
    client = TestClient(main.app)
    client.headers.update(_owner_headers("product-user"))

    task = client.post(
        "/v1/research/tasks",
        json={
            "owner_principal": "product-user", "title": "Backtest API", "objective": "Run native fixture",
            "trace_id": "byq-trace-backtest-api", "idempotency_key": "task-backtest-api",
        },
    ).json()
    draft = client.post(
        "/v1/research/strategies/validate",
        json={"task_id": task["task_id"], "strategy": _strategy(), "trace_id": task["trace_id"], "idempotency_key": "draft-backtest-api"},
    ).json()
    version = client.post(
        "/v1/research/strategies/versions",
        json={"task_id": task["task_id"], "draft_artifact_id": draft["artifact"]["artifact_id"], "trace_id": task["trace_id"], "idempotency_key": "version-backtest-api"},
    ).json()
    approval = client.post(
        "/v1/research/strategies/approvals",
        json={
            "task_id": task["task_id"], "strategy_version_artifact_id": version["artifact"]["artifact_id"],
            "reviewer_principal": "product-user", "decision": "approved", "trace_id": task["trace_id"],
            "idempotency_key": "approval-backtest-api",
        },
    ).json()
    universe = {
        "universe_id": "fixture", "version_id": "fixture-v1",
        "membership_fingerprint": membership_fingerprint([SYMBOL]), "symbols": [SYMBOL],
    }
    bars = [
        {"symbol": SYMBOL, "trade_date": "2026-01-05", "open": 10, "high": 10, "low": 10, "close": 10},
        {"symbol": SYMBOL, "trade_date": "2026-01-06", "open": 10, "high": 10, "low": 10, "close": 10},
    ]
    submit = client.post(
        "/v1/research/backtests",
        json={
            "name": "沪深300动量验证",
            "task_id": task["task_id"], "strategy_version_artifact_id": version["artifact"]["artifact_id"],
            "approval_artifact_id": approval["artifact"]["artifact_id"], "trace_id": task["trace_id"],
            "idempotency_key": "backtest-api-1", "universe": universe, "bars": bars,
            "signals": [{"symbol": SYMBOL, "trade_date": "2026-01-05", "side": "buy", "quantity": 100}],
            "execution": {"initial_capital": 2_000, "commission_rate": 0, "stamp_tax_rate": 0, "lot_size": 100},
        },
    )
    assert submit.status_code == 202, submit.text
    job = submit.json()["job"]
    assert job["status"] == "queued"
    assert job["name"] == "沪深300动量验证"
    assert jobs.list_backtests(owner_principal="product-user", workspace_id="workspace_foreign")["backtests"] == []
    original_get = jobs.get
    original_summary = jobs.get_backtest_summary
    original_analysis = jobs.analysis_context
    with monkeypatch.context() as foreign_workspace:
        foreign_workspace.setattr(jobs, "get", lambda identity: {
            **original_get(identity), "workspace_id": "workspace_foreign",
        })
        foreign_workspace.setattr(jobs, "get_backtest_summary", lambda identity: {
            **original_summary(identity), "workspace_id": "workspace_foreign",
        })
        foreign_workspace.setattr(jobs, "analysis_context", lambda identity: {
            **original_analysis(identity), "workspace_id": "workspace_foreign",
        })
        for suffix in ("", "/summary", "/manifest", "/result", "/analysis"):
            assert client.get(f"/v1/research/backtests/{job['job_id']}{suffix}").status_code == 404
        for method in ("run", "cancel"):
            assert client.post(f"/v1/research/backtests/{job['job_id']}/{method}").status_code == 404
        assert client.delete(f"/v1/research/backtests/{job['job_id']}").status_code == 404
    assert original_get(job["job_id"])["status"] == "queued"
    assert client.get(
        f"/v1/research/backtests/{job['job_id']}",
        headers=_owner_headers("other-user"),
    ).status_code == 404
    assert client.post(
        f"/v1/research/backtests/{job['job_id']}/run",
        headers=_owner_headers("other-user"),
    ).status_code == 404
    assert client.post(
        f"/v1/research/backtests/{job['job_id']}/cancel",
        headers=_owner_headers("other-user"),
    ).status_code == 404
    # `/run` is a read/acknowledge command. It must leave the durable Job
    # queued; only the separately started Worker may claim and complete it.
    monkeypatch.setattr(main, "BacktestWorker", lambda *args: pytest.fail("Backend request must not execute backtest"), raising=False)
    run_response = client.post(
        f"/v1/research/backtests/{job['job_id']}/run",
        params={"projection": "summary"},
    )
    assert run_response.status_code == 200, run_response.text
    assert run_response.json()["job"]["status"] == "queued"
    assert "input_manifest" not in run_response.json()["job"]
    assert jobs.get(job["job_id"])["status"] == "queued"

    worker_environment = {
        **os.environ,
        "BYQ_BACKTEST_OBJECT_ROOT": str(tmp_path / "objects"),
        "BYQ_BACKTEST_POLL_SECONDS": "0.1",
    }
    worker_environment.pop("BYQ_BACKTEST_JOB_ID", None)
    backend_root = Path(__file__).resolve().parents[1]
    worker_environment["PYTHONPATH"] = os.pathsep.join(filter(None, [
        str(backend_root), worker_environment.get("PYTHONPATH"),
    ]))
    worker_relative_path = Path("workers/backtest/worker.py")
    worker_script = next(
        (
            parent / worker_relative_path
            for parent in Path(__file__).resolve().parents
            if (parent / worker_relative_path).is_file()
        ),
        Path("/app") / worker_relative_path,
    )
    assert worker_script.is_file(), f"backtest worker entrypoint not found: {worker_script}"
    worker_process = subprocess.Popen(
        [sys.executable, str(worker_script)], env=worker_environment,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 30
        durable_job = jobs.get(job["job_id"])
        while time.monotonic() < deadline and durable_job["status"] in {"queued", "running"}:
            assert worker_process.poll() is None, "polling backtest worker exited before claiming the job"
            time.sleep(0.1)
            durable_job = jobs.get(job["job_id"])
        assert durable_job["status"] == "completed", durable_job
        assert durable_job["result_artifact_id"]
        result_artifact = store.get_artifact(durable_job["result_artifact_id"])
        assert result_artifact["status"] == "validated"
        assert result_artifact["content"]["job_id"] == job["job_id"]
    finally:
        worker_process.terminate()
        _, worker_stderr = worker_process.communicate(timeout=10)
    assert worker_process.returncode == 0, worker_stderr
    completed_run_response = client.post(
        f"/v1/research/backtests/{job['job_id']}/run",
        params={"projection": "summary"},
    )
    assert completed_run_response.json()["job"]["status"] == "completed"
    assert "input_manifest" not in completed_run_response.json()["job"]
    fetched = client.get(f"/v1/research/backtests/{job['job_id']}")
    assert fetched.status_code == 200
    assert fetched.json()["job"]["result_artifact_id"].startswith("artifact_")
    new_agent_session = trusted_agent_context(
        "product-user", session_id="new-agent-session", dsh_run_id="new-agent-root",
    )
    relinked = client.get(f"/v1/research/backtests/{job['job_id']}", headers=new_agent_session)
    assert relinked.status_code == 200
    assert relinked.json()["business_job"]["job_id"] == job["job_id"]
    assert relinked.json()["business_job"]["result_ref"] == fetched.json()["job"]["result_artifact_id"]
    assert fetched.json()["business_job"] == {
        "job_id": job["job_id"], "workspace_id": task["workspace_id"],
        "type": "BACKTEST", "status": "SUCCEEDED", "progress": 100,
        "input_ref": job["input_manifest_id"],
        "result_ref": fetched.json()["job"]["result_artifact_id"],
        "error": None, "created_at": fetched.json()["job"]["created_at"],
        "started_at": None, "finished_at": fetched.json()["job"]["finished_at"],
    }
    result = client.get(
        f"/v1/research/backtests/{job['job_id']}/result",
        headers=_owner_headers("product-user"),
    )
    assert result.status_code == 200
    result_body = result.json()
    assert result_body["job_id"] == job["job_id"]
    assert result_body["result"]["total_return"] == 0.0
    assert result_body["result"]["trade_count"] == 1
    assert result_body["result"]["equity_curve"][-1]["trade_date"] == "2026-01-06"
    assert result_body["result"]["daily_positions"][-1]["trade_date"] == "2026-01-06"
    assert result_body["result"]["daily_returns"][-1]["trade_date"] == "2026-01-06"
    assert result_body["result"]["logs"]
    assert result_body["result"]["strategy_version_artifact_id"] == version["artifact"]["artifact_id"]
    assert result_body["result"]["approval_artifact_id"] == approval["artifact"]["artifact_id"]

    analysis = client.get(f"/v1/research/backtests/{job['job_id']}/analysis")
    assert analysis.status_code == 200, analysis.text
    analysis_body = analysis.json()["analysis"]
    assert analysis_body["schema_version"] == "backtest-analysis.v1"
    assert analysis_body["section"] == "summary"
    assert analysis_body["summary"]["benchmark_status"] == "not_frozen"
    assert analysis_body["summary"]["transaction_cost_total"] == 0
    assert analysis_body["summary"]["drawdown_diagnostics"]["status"] in {
        "no_drawdown", "recovered", "not_recovered",
    }
    assert analysis_body["summary"]["daily_return_diagnostics"]["observation_count"] > 0
    assert "closed_trade_count" in analysis_body["summary"]["realized_trade_diagnostics"]
    assert analysis_body["summary"]["causal_attribution"]["status"] == "aggregate_only"
    assert "result_reference" not in analysis.text and "object_id" not in analysis.text
    trade_page = client.get(
        f"/v1/research/backtests/{job['job_id']}/analysis",
        params={"section": "trades", "limit": 1, "offset": 0},
    ).json()["analysis"]["page"]
    assert trade_page["total"] == 1
    assert len(trade_page["items"]) == 1
    chart = client.get(
        f"/v1/research/backtests/{job['job_id']}/analysis",
        params={"section": "chart", "limit": 1},
    ).json()["analysis"]
    assert chart["series"]["equity_curve"][-1]["trade_date"] == "2026-01-06"
    daily_page = client.get(
        f"/v1/research/backtests/{job['job_id']}/analysis",
        params={"section": "daily_positions", "query": "2026-01-06", "limit": 1},
    ).json()["analysis"]["page"]
    assert daily_page["total"] == 1
    assert "daily_return" in daily_page["items"][0]

    denied = client.get(
        f"/v1/research/backtests/{job['job_id']}/result",
        headers=_owner_headers("other-user"),
    )
    assert denied.status_code == 404
    assert client.get(
        f"/v1/research/backtests/{job['job_id']}/analysis",
        headers=_owner_headers("other-user"),
    ).status_code == 404
    listed = client.get(
        "/v1/research/backtests",
        headers=_owner_headers("product-user"),
    )
    assert listed.status_code == 200
    assert listed.json()["backtests"][0]["job_id"] == job["job_id"]
    jobs._execute(
        """UPDATE backtest_jobs
           SET input_manifest_json = input_manifest_json || jsonb_build_object('browser_payload_probe', CAST(:payload AS TEXT))
           WHERE job_id = :job_id""",
        {"job_id": job["job_id"], "payload": "x" * 1_000_000},
    )
    catalog = client.get(
        "/v1/research/backtests/catalog",
        params={"query": "动量验证", "status": "completed", "limit": 20, "offset": 0},
    )
    assert catalog.status_code == 200, catalog.text
    assert catalog.json()["total"] == 1
    catalog_row = catalog.json()["backtests"][0]
    assert catalog_row["job_id"] == job["job_id"]
    assert catalog_row["name"] == "沪深300动量验证"
    assert "input_manifest" not in catalog_row and "result_reference" not in catalog_row
    assert len(catalog.content) < 16_000
    id_catalog = client.get(
        "/v1/research/backtests/catalog",
        params={"query": job["job_id"][-8:], "limit": 20, "offset": 0},
    )
    assert id_catalog.status_code == 200
    assert id_catalog.json()["backtests"][0]["job_id"] == job["job_id"]
    summary_job = client.get(f"/v1/research/backtests/{job['job_id']}/summary")
    assert summary_job.status_code == 200
    assert summary_job.json()["job"]["execution"]["initial_capital"] == 2000
    assert "input_manifest" not in summary_job.json()["job"] and "result_reference" not in summary_job.json()["job"]
    manifest = client.get(f"/v1/research/backtests/{job['job_id']}/manifest")
    assert manifest.status_code == 200
    assert len(manifest.content) > 1_000_000
    assert len(manifest.json()["input_manifest"]["bars"]) == len(bars)
    assert manifest.json()["input_manifest"]["bars"][0]["symbol"] == SYMBOL
    assert client.get(
        f"/v1/research/backtests/{job['job_id']}/manifest",
        headers=_owner_headers("other-user"),
    ).status_code == 404
    retry = client.post(
        "/v1/research/backtests",
        params={"projection": "summary"},
        json={
            "name": "不得覆盖首次创建名称",
            "task_id": task["task_id"], "strategy_version_artifact_id": version["artifact"]["artifact_id"],
            "approval_artifact_id": approval["artifact"]["artifact_id"], "trace_id": task["trace_id"],
            "idempotency_key": "backtest-api-1", "universe": universe, "bars": bars,
            "signals": [{"symbol": SYMBOL, "trade_date": "2026-01-05", "side": "buy", "quantity": 100}],
            "execution": {"initial_capital": 2_000, "commission_rate": 0, "stamp_tax_rate": 0, "lot_size": 100},
        },
    )
    assert retry.status_code == 202
    assert retry.json()["job"]["job_id"] == job["job_id"]
    assert retry.json()["job"]["name"] == "沪深300动量验证"
    assert "input_manifest" not in retry.json()["job"]
    assert len(retry.content) < 16_000
    denied_delete = client.delete(
        f"/v1/research/backtests/{job['job_id']}",
        headers=_owner_headers("other-user"),
    )
    assert denied_delete.status_code == 404
    deleted = client.delete(
        f"/v1/research/backtests/{job['job_id']}",
        params={"projection": "summary"},
        headers=_owner_headers("product-user"),
    )
    assert deleted.status_code == 200
    assert "input_manifest" not in deleted.json()["job"]
    assert client.get(f"/v1/research/backtests/{job['job_id']}").status_code == 404

    store.close()
    jobs.close()


def _owner_headers(principal: str) -> dict[str, str]:
    return trusted_agent_context(
        principal, trace_id=f"byq-trace-{principal}", session_id=f"byq-session-{principal}",
        dsh_run_id=f"byq-run-{principal}",
    )


def test_backtest_feature_diagnostics_follow_safe_ml_lineage(monkeypatch) -> None:
    artifacts = {
        "artifact_signal": {
            "owner_principal": "product-user", "workspace_id": "workspace-test", "kind": "signal_snapshot",
            "content": {"source": {"ml_lineage": {
                "feature_snapshot_artifact_id": "artifact_feature",
            }}},
        },
        "artifact_feature": {
            "owner_principal": "product-user", "workspace_id": "workspace-test", "kind": "ml_feature_snapshot",
            "content": {
                "coverage": {"usable_rows": 80, "candidate_rows": 100, "usable_ratio": 0.8},
                "excluded": {"warmup_or_missing": 18, "label_outside_split": 2, "non_finite": 0},
                "object_reference": {"must": "not leak"},
            },
        },
    }

    class Research:
        def get_artifact(self, artifact_id):
            return artifacts[artifact_id]

    monkeypatch.setattr(main, "research_store", Research())
    diagnostics = main._backtest_feature_diagnostics(
        owner_principal="product-user", workspace_id="workspace-test", signal_snapshot_artifact_id="artifact_signal",
    )
    assert diagnostics is not None
    assert diagnostics["coverage"]["usable_ratio"] == 0.8
    assert diagnostics["excluded"]["label_outside_split"] == 2
    assert "object_reference" not in str(diagnostics)
    assert main._backtest_feature_diagnostics(
        owner_principal="other-user", workspace_id="workspace-test", signal_snapshot_artifact_id="artifact_signal",
    ) is None


def _create_completed_backtest(client: TestClient, *, key: str) -> dict[str, object]:
    task = client.post(
        "/v1/research/tasks",
        json={
            "owner_principal": "product-user", "title": f"Backtest GC {key}",
            "objective": "Run native fixture", "trace_id": f"byq-trace-{key}",
            "idempotency_key": f"task-{key}",
        },
    ).json()
    draft = client.post(
        "/v1/research/strategies/validate",
        json={
            "task_id": task["task_id"], "strategy": _strategy(), "trace_id": f"byq-trace-{key}",
            "idempotency_key": f"draft-{key}",
        },
    ).json()
    version = client.post(
        "/v1/research/strategies/versions",
        json={
            "task_id": task["task_id"], "draft_artifact_id": draft["artifact"]["artifact_id"],
            "trace_id": f"byq-trace-{key}", "idempotency_key": f"version-{key}",
        },
    ).json()
    approval = client.post(
        "/v1/research/strategies/approvals",
        json={
            "task_id": task["task_id"], "strategy_version_artifact_id": version["artifact"]["artifact_id"],
            "reviewer_principal": "product-user", "decision": "approved", "trace_id": f"byq-trace-{key}",
            "idempotency_key": f"approval-{key}",
        },
    ).json()
    universe = {
        "universe_id": "fixture", "version_id": "fixture-v1",
        "membership_fingerprint": membership_fingerprint([SYMBOL]), "symbols": [SYMBOL],
    }
    bars = [
        {"symbol": SYMBOL, "trade_date": "2026-01-05", "open": 10, "high": 10, "low": 10, "close": 10},
        {"symbol": SYMBOL, "trade_date": "2026-01-06", "open": 10, "high": 10, "low": 10, "close": 10},
    ]
    submit = client.post(
        "/v1/research/backtests",
        json={
            "task_id": task["task_id"], "strategy_version_artifact_id": version["artifact"]["artifact_id"],
            "approval_artifact_id": approval["artifact"]["artifact_id"], "trace_id": f"byq-trace-{key}",
            "idempotency_key": f"backtest-{key}", "universe": universe, "bars": bars,
            "signals": [{"symbol": SYMBOL, "trade_date": "2026-01-05", "side": "buy", "quantity": 100}],
            "execution": {"initial_capital": 2_000, "commission_rate": 0, "stamp_tax_rate": 0, "lot_size": 100},
        },
    )
    assert submit.status_code == 202, submit.text
    job = submit.json()["job"]
    assert client.post(f"/v1/research/backtests/{job['job_id']}/run").json()["job"]["status"] == "queued"
    assert BacktestWorker(main.backtest_store, main.research_store, main.backtest_objects).run_once(job["job_id"])["status"] == "completed"
    return client.get(f"/v1/research/backtests/{job['job_id']}").json()["job"]


def test_backtest_delete_garbage_collects_orphan_result_object(monkeypatch, tmp_path) -> None:
    store = ResearchStore()
    jobs = BacktestJobStore()
    objects = LocalObjectStore(tmp_path / "objects")
    monkeypatch.setattr(main, "research_store", store)
    monkeypatch.setattr(main, "backtest_store", jobs)
    monkeypatch.setattr(main, "backtest_objects", objects)
    client = TestClient(main.app)
    client.headers.update(_owner_headers("product-user"))

    job = _create_completed_backtest(client, key="gc-orphan")
    reference = job["result_reference"]
    assert objects.exists(reference)
    deleted = client.delete(f"/v1/research/backtests/{job['job_id']}", headers=_owner_headers("product-user"))
    assert deleted.status_code == 200
    assert not objects.exists(reference), "orphan result object must be garbage collected"
    store.close()
    jobs.close()


def test_backtest_delete_keeps_shared_result_object(monkeypatch, tmp_path) -> None:
    store = ResearchStore()
    jobs = BacktestJobStore()
    objects = LocalObjectStore(tmp_path / "objects")
    monkeypatch.setattr(main, "research_store", store)
    monkeypatch.setattr(main, "backtest_store", jobs)
    monkeypatch.setattr(main, "backtest_objects", objects)
    client = TestClient(main.app)
    client.headers.update(_owner_headers("product-user"))

    job_a = _create_completed_backtest(client, key="gc-shared-a")
    job_b = _create_completed_backtest(client, key="gc-shared-b")
    reference = job_a["result_reference"]
    # Simulate content-addressed sharing: job B references the same result object.
    jobs._execute(
        "UPDATE backtest_jobs SET result_reference_json = :reference WHERE job_id = :job_id",
        {"reference": reference, "job_id": job_b["job_id"]},
    )
    assert objects.exists(reference)
    deleted_a = client.delete(f"/v1/research/backtests/{job_a['job_id']}", headers=_owner_headers("product-user"))
    assert deleted_a.status_code == 200
    assert objects.exists(reference), "shared result object must survive the first deletion"
    deleted_b = client.delete(f"/v1/research/backtests/{job_b['job_id']}", headers=_owner_headers("product-user"))
    assert deleted_b.status_code == 200
    assert not objects.exists(reference), "orphaned shared result object must be garbage collected"
    store.close()
    jobs.close()


def test_backtest_delete_survives_result_gc_failure(monkeypatch, tmp_path) -> None:
    store = ResearchStore()
    jobs = BacktestJobStore()
    objects = LocalObjectStore(tmp_path / "objects")
    monkeypatch.setattr(main, "research_store", store)
    monkeypatch.setattr(main, "backtest_store", jobs)
    monkeypatch.setattr(main, "backtest_objects", objects)
    client = TestClient(main.app)
    client.headers.update(_owner_headers("product-user"))

    job = _create_completed_backtest(client, key="gc-failure")

    def _boom(*args: object, **kwargs: object) -> None:
        raise ObjectIntegrityError("simulated GC failure")

    monkeypatch.setattr(objects, "delete_if_unreferenced", _boom)
    deleted = client.delete(f"/v1/research/backtests/{job['job_id']}", headers=_owner_headers("product-user"))
    assert deleted.status_code == 200, "best-effort GC must never fail the DELETE request"
    assert client.get(f"/v1/research/backtests/{job['job_id']}").status_code == 404
    store.close()
    jobs.close()


def _create_strategy_chain(
    client: TestClient, *, key: str, owner: str = "product-user", strategy: dict[str, object] | None = None,
) -> dict[str, object]:
    task = client.post(
        "/v1/research/tasks",
        json={
            "owner_principal": owner, "title": f"Snapshot {key}",
            "objective": "Create validated strategy chain", "trace_id": f"byq-trace-{key}",
            "idempotency_key": f"task-{key}",
        },
    ).json()
    draft = client.post(
        "/v1/research/strategies/validate",
        json={
            "task_id": task["task_id"], "strategy": strategy if strategy is not None else _strategy(),
            "trace_id": f"byq-trace-{key}",
            "idempotency_key": f"draft-{key}",
        },
    ).json()
    version = client.post(
        "/v1/research/strategies/versions",
        json={
            "task_id": task["task_id"], "draft_artifact_id": draft["artifact"]["artifact_id"],
            "trace_id": f"byq-trace-{key}", "idempotency_key": f"version-{key}",
        },
    ).json()
    approval = client.post(
        "/v1/research/strategies/approvals",
        json={
            "task_id": task["task_id"], "strategy_version_artifact_id": version["artifact"]["artifact_id"],
            "reviewer_principal": owner, "decision": "approved", "trace_id": f"byq-trace-{key}",
            "idempotency_key": f"approval-{key}",
        },
    ).json()
    return {"task": task, "draft": draft, "version": version, "approval": approval}


def _snapshot_input() -> dict[str, object]:
    return {
        "universe": {
            "universe_id": "fixture", "version_id": "fixture-v1",
            "membership_fingerprint": membership_fingerprint([SYMBOL]), "symbols": [SYMBOL],
        },
        "bars": [
            {"symbol": SYMBOL, "trade_date": "2026-01-05", "open": 10, "high": 10, "low": 10, "close": 10},
            {"symbol": SYMBOL, "trade_date": "2026-01-06", "open": 10, "high": 10, "low": 10, "close": 10},
        ],
        "signals": [{"symbol": SYMBOL, "trade_date": "2026-01-05", "side": "buy", "quantity": 100}],
        "execution": {"initial_capital": 2_000, "commission_rate": 0, "stamp_tax_rate": 0, "lot_size": 100},
    }


def _fresh_harness(monkeypatch, tmp_path, *, owner: str = "product-user") -> tuple[ResearchStore, BacktestJobStore, LocalObjectStore, TestClient]:
    store = ResearchStore()
    jobs = BacktestJobStore()
    objects = LocalObjectStore(tmp_path / "objects")
    monkeypatch.setattr(main, "research_store", store)
    monkeypatch.setattr(main, "backtest_store", jobs)
    monkeypatch.setattr(main, "backtest_objects", objects)
    client = TestClient(main.app)
    client.headers.update(_owner_headers(owner))
    return store, jobs, objects, client


def _submit_fixture_backtest(client: TestClient, chain: dict[str, object], *, key: str) -> dict[str, object]:
    task = chain["task"]
    version = chain["version"]
    approval = chain["approval"]
    assert isinstance(task, dict) and isinstance(version, dict) and isinstance(approval, dict)
    response = client.post("/v1/research/backtests", json={
        "task_id": task["task_id"],
        "strategy_version_artifact_id": version["artifact"]["artifact_id"],
        "approval_artifact_id": approval["artifact"]["artifact_id"],
        "trace_id": "byq-trace-backtest-atomic",
        "idempotency_key": f"backtest-{key}",
        **_snapshot_input(),
    })
    assert response.status_code == 202, response.text
    return response.json()["job"]


def test_backtest_finalization_fences_cancel_and_expired_claim(monkeypatch, tmp_path) -> None:
    store, jobs, objects, client = _fresh_harness(monkeypatch, tmp_path)
    chain = _create_strategy_chain(client, key="atomic-finalization")
    worker = BacktestWorker(jobs, store, objects)
    task_id = chain["task"]["task_id"]

    # Cancellation that commits before finalization wins and creates no result Artifact.
    cancelled_job = _submit_fixture_backtest(client, chain, key="cancel-first")
    original_run = backtest_module.run_native_backtest
    execution_finished, release_execution = Event(), Event()

    def pause_after_execution(manifest):
        result = original_run(manifest)
        execution_finished.set()
        assert release_execution.wait(5)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(backtest_module, "run_native_backtest", pause_after_execution)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(worker.run_once, cancelled_job["job_id"])
            try:
                assert execution_finished.wait(5)
                assert jobs.cancel(cancelled_job["job_id"])["status"] == "cancelled"
            finally:
                release_execution.set()
            assert pending.result(timeout=10)["status"] == "cancelled"
    cancelled_artifacts = store._fetch_one(
        "SELECT COUNT(*) AS n FROM artifacts WHERE task_id=:task AND idempotency_key=:key",
        {"task": task_id, "key": f"backtest-result-{cancelled_job['job_id']}"},
    )
    assert cancelled_artifacts["n"] == 0
    assert jobs.get(cancelled_job["job_id"])["result_artifact_id"] is None

    # If finalization locks the Job first, owner cancellation waits and then sees
    # the committed success. The Artifact and Job cannot split across outcomes.
    completing_job = _submit_fixture_backtest(client, chain, key="complete-first")
    artifact_started, release_artifact = Event(), Event()
    create_artifact = store.create_artifact

    def pause_result_artifact(payload, *args, **kwargs):
        if payload.get("kind") == "backtest_result":
            artifact_started.set()
            assert release_artifact.wait(5)
        return create_artifact(payload, *args, **kwargs)

    canceller = BacktestJobStore()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(store, "create_artifact", pause_result_artifact)
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = pool.submit(worker.run_once, completing_job["job_id"])
                assert artifact_started.wait(5)
                cancellation_started = Event()

                def cancel_from_separate_store():
                    cancellation_started.set()
                    return canceller.cancel(completing_job["job_id"])

                cancellation = pool.submit(cancel_from_separate_store)
                try:
                    assert cancellation_started.wait(5)
                    with pytest.raises(FutureTimeoutError):
                        cancellation.result(timeout=0.2)
                finally:
                    release_artifact.set()
                completed = pending.result(timeout=10)
                after_cancel = cancellation.result(timeout=10)
        assert completed["status"] == after_cancel["status"] == "completed"
        artifact = store.get_artifact(completed["result_artifact_id"])
        assert artifact["status"] == "validated"
        assert artifact["content"]["job_id"] == completing_job["job_id"]
        assert artifact["content"]["input_manifest_id"] == completing_job["input_manifest_id"]
        assert artifact["content"]["result_reference"] == completed["result_reference"]
    finally:
        release_artifact.set()
        canceller.close()

    # A claim past the worker's recovery lease also fails before Artifact writes.
    expired_job = _submit_fixture_backtest(client, chain, key="expired-claim")

    def expire_claim_after_execution(manifest):
        result = original_run(manifest)
        jobs._execute(
            "UPDATE backtest_jobs SET updated_at=now() - interval '1 hour' WHERE job_id=:job_id",
            {"job_id": expired_job["job_id"]},
        )
        return result

    with monkeypatch.context() as patch:
        patch.setattr(backtest_module, "run_native_backtest", expire_claim_after_execution)
        assert worker.run_once(expired_job["job_id"])["status"] == "queued"
    expired_artifacts = store._fetch_one(
        "SELECT COUNT(*) AS n FROM artifacts WHERE task_id=:task AND idempotency_key=:key",
        {"task": task_id, "key": f"backtest-result-{expired_job['job_id']}"},
    )
    assert expired_artifacts["n"] == 0
    assert jobs.get(expired_job["job_id"])["result_artifact_id"] is None
    store.close()
    jobs.close()


def test_signal_snapshot_create_and_backtest_submit(monkeypatch, tmp_path) -> None:
    store, jobs, objects, client = _fresh_harness(monkeypatch, tmp_path)
    chain = _create_strategy_chain(client, key="snapshot-e2e")
    version_artifact_id = chain["version"]["artifact"]["artifact_id"]
    approval_artifact_id = chain["approval"]["artifact"]["artifact_id"]

    created = client.post(
        "/v1/research/signal-snapshots",
        json={
            "task_id": chain["task"]["task_id"], "strategy_version_artifact_id": version_artifact_id,
            "trace_id": "byq-trace-snapshot-e2e", "idempotency_key": "snapshot-e2e",
            "source": {"producer": "test-fixture"}, **_snapshot_input(),
        },
    )
    assert created.status_code == 201, created.text
    snapshot = created.json()
    assert snapshot["artifact"]["kind"] == "signal_snapshot"
    duplicate = client.post("/v1/research/signal-snapshots", json={
        "task_id":chain["task"]["task_id"], "strategy_version_artifact_id":version_artifact_id,
        "trace_id":"byq-trace-snapshot-e2e", "idempotency_key":"snapshot-alias",
        "source":{"producer":"test-fixture"}, **_snapshot_input(),
    })
    assert duplicate.status_code == 201
    assert duplicate.json()["artifact"]["artifact_id"] == snapshot["artifact"]["artifact_id"]
    receipt = client.get("/v1/research/submissions/reconcile", params={
        "entity_type":"artifact", "task_id":chain["task"]["task_id"], "idempotency_key":"snapshot-alias",
    })
    assert receipt.json()["entity"]["artifact_id"] == snapshot["artifact"]["artifact_id"]
    assert snapshot["artifact"]["status"] == "validated"
    assert snapshot["snapshot"]["strategy"]["strategy_version_artifact_id"] == version_artifact_id
    assert snapshot["snapshot"]["source"]["producer"] == "test-fixture"
    assert snapshot["snapshot"]["source"]["content_sha256"]
    snapshot_artifact_id = snapshot["artifact"]["artifact_id"]

    submit = client.post(
        "/v1/research/backtests",
        json={
            "task_id": chain["task"]["task_id"], "strategy_version_artifact_id": version_artifact_id,
            "approval_artifact_id": approval_artifact_id, "trace_id": "byq-trace-snapshot-e2e",
            "idempotency_key": "backtest-snapshot-e2e",
            "signal_snapshot_artifact_id": snapshot_artifact_id,
        },
    )
    assert submit.status_code == 202, submit.text
    job = submit.json()["job"]
    assert client.post(f"/v1/research/backtests/{job['job_id']}/run").json()["job"]["status"] == "queued"
    assert BacktestWorker(main.backtest_store, main.research_store, main.backtest_objects).run_once(job["job_id"])["status"] == "completed"
    result = client.get(
        f"/v1/research/backtests/{job['job_id']}/result", headers=_owner_headers("product-user")
    ).json()["result"]
    assert result["trade_count"] == 1
    assert result["total_return"] == 0.0
    assert result["equity_curve"][-1]["trade_date"] == "2026-01-06"
    store.close()
    jobs.close()


def test_index_valuation_backtest_rejects_imported_signals(monkeypatch, tmp_path) -> None:
    store, jobs, _, client = _fresh_harness(monkeypatch, tmp_path)
    strategy = {
        **_strategy(),
        "data_requirements": {"index_valuation": {"index_symbol": "000905.SH", "fields": ["pe_ttm"]}},
    }
    key = "valuation-imported-signals"
    chain = _create_strategy_chain(client, key=key, strategy=strategy)
    request = {
        "task_id": chain["task"]["task_id"],
        "strategy_version_artifact_id": chain["version"]["artifact"]["artifact_id"],
        "trace_id": f"byq-trace-{key}",
    }
    snapshot = client.post("/v1/research/signal-snapshots", json={
        **request, "idempotency_key": f"signal-{key}", **_snapshot_input(),
    })
    assert snapshot.status_code == 201, snapshot.text
    rejected = client.post("/v1/research/backtests", json={
        **request, "idempotency_key": f"backtest-{key}",
        "approval_artifact_id": chain["approval"]["artifact"]["artifact_id"],
        "signal_snapshot_artifact_id": snapshot.json()["artifact"]["artifact_id"],
    })
    assert rejected.status_code == 422, rejected.text
    assert "指数估值凭证" in rejected.json()["detail"]
    store.close()
    jobs.close()


def test_signal_snapshot_mismatch_rejected(monkeypatch, tmp_path) -> None:
    store, jobs, objects, client = _fresh_harness(monkeypatch, tmp_path)
    chain = _create_strategy_chain(client, key="snapshot-mismatch")
    task_id = chain["task"]["task_id"]
    version_a_id = chain["version"]["artifact"]["artifact_id"]
    # Second validated version in the SAME task with a different strategy.
    strategy_v2 = {**_strategy(), "strategy_id": "MomentumStrategyV2", "parameters": {"lookback": 10}}
    draft_b = client.post(
        "/v1/research/strategies/validate",
        json={
            "task_id": task_id, "strategy": strategy_v2, "trace_id": "byq-trace-snapshot-mismatch",
            "idempotency_key": "draft-mismatch-b",
        },
    ).json()
    version_b = client.post(
        "/v1/research/strategies/versions",
        json={
            "task_id": task_id, "draft_artifact_id": draft_b["artifact"]["artifact_id"],
            "trace_id": "byq-trace-snapshot-mismatch", "idempotency_key": "version-mismatch-b",
        },
    ).json()
    approval_b = client.post(
        "/v1/research/strategies/approvals",
        json={
            "task_id": task_id, "strategy_version_artifact_id": version_b["artifact"]["artifact_id"],
            "reviewer_principal": "product-user", "decision": "approved",
            "trace_id": "byq-trace-snapshot-mismatch", "idempotency_key": "approval-mismatch-b",
        },
    ).json()
    created = client.post(
        "/v1/research/signal-snapshots",
        json={
            "task_id": task_id, "strategy_version_artifact_id": version_a_id,
            "trace_id": "byq-trace-snapshot-mismatch", "idempotency_key": "snapshot-mismatch",
            **_snapshot_input(),
        },
    )
    assert created.status_code == 201
    snapshot_artifact_id = created.json()["artifact"]["artifact_id"]
    # Submit referencing a DIFFERENT strategy version (same task) -> mismatch.
    submit = client.post(
        "/v1/research/backtests",
        json={
            "task_id": task_id, "strategy_version_artifact_id": version_b["artifact"]["artifact_id"],
            "approval_artifact_id": approval_b["artifact"]["artifact_id"],
            "trace_id": "byq-trace-snapshot-mismatch", "idempotency_key": "backtest-snapshot-mismatch",
            "signal_snapshot_artifact_id": snapshot_artifact_id,
        },
    )
    assert submit.status_code == 422, submit.text
    assert "does not match" in submit.text
    store.close()
    jobs.close()
