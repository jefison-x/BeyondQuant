"""Real factor worker process, durable replay and fresh-session read."""
import os
import subprocess
import sys
import time

from fastapi.testclient import TestClient
from app import main
from app.factor_job import FactorJobStore
from tests.test_factor_job import factor_job_case
from tests.workspace_helpers import trusted_agent_context


def test_factor_worker_process_and_replay(factor_job_case, monkeypatch):
    jobs, research, context, payload = factor_job_case
    monkeypatch.setattr(main, "factor_job_store", jobs)
    monkeypatch.setattr(main, "research_store", research)
    api = TestClient(main.app)
    headers = {"x-byq-" + k.replace("_", "-"): v for k, v in context.items()}
    first = api.post("/v1/research/factors/compute", json=payload, headers=headers)
    assert first.status_code == 201, first.text
    job_id = first.json()["job"]["job_id"]
    worker = subprocess.Popen([sys.executable, "/app/workers/factor/worker.py"],
        env={**os.environ, "BYQ_FACTOR_POLL_SECONDS": "0.1"},
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        until = time.monotonic() + 30
        while time.monotonic() < until:
            job = jobs.get(job_id=job_id, trusted_owner=context["owner_principal"],
                           trusted_workspace=context["workspace_id"])
            if job["status"] != "QUEUED" and job["status"] != "RUNNING":
                break
            assert worker.poll() is None
            time.sleep(0.1)
        assert job["status"] == "SUCCEEDED", job
    finally:
        worker.terminate()
        _, stderr = worker.communicate(timeout=10)
    assert worker.returncode == 0, stderr
    replay = api.post("/v1/research/factors/compute", json=payload, headers=headers)
    assert replay.status_code == 201 and replay.json()["job"]["job_id"] == job_id
    artifact = research.get_artifact(job["result_ref"])
    assert artifact["kind"] == "factor_result" and artifact["status"] == "validated"
    fresh = trusted_agent_context(context["owner_principal"], session_id="new-factor-session")
    read = api.get(f"/v1/research/factor-jobs/{job_id}", headers=fresh)
    assert read.status_code == 200 and read.json()["job"]["result_ref"] == artifact["artifact_id"]
