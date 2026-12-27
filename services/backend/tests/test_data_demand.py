from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event

import pytest
from fastapi.testclient import TestClient

from app import main
from app.conversation_catalog import ConversationCatalogStore
from app.data_demand import DataDemandConflict, DataDemandNotFound, DataDemandStore
from app.market_automation import MarketAutomationStore
from app.market_plan import partition_market_requirements
from app.paper_trading import PaperTradingStore
from app.research import InvalidTransition, ResearchStore
from app.user_auth import UserAuthStore
from app.workspace_tenancy import WorkspaceTenancyStore
from workers.data.worker import process_one_data_import_job


pytestmark = pytest.mark.skipif(
    not os.environ.get("BYQ_DATABASE_URL"), reason="BYQ_DATABASE_URL is not set",
)


class FakeReadiness:
    def __init__(self, states: list[str]) -> None:
        self.states = states

    def assess(self, requirement: dict[str, object]) -> dict[str, object]:
        index = int(requirement["partition"])
        state = self.states[index]
        return {
            "state": state,
            "required_cell_count": 10,
            "missing_count": 0 if state == "ready" else 10,
            "missing_trade_dates": [] if state == "ready" else [f"20260{index + 1}02"],
        }


class FakeAutomation:
    def __init__(self, repair_status: str = "completed", failed_jobs: int = 0) -> None:
        self.repair_status = repair_status
        self.failed_jobs = failed_jobs

    def get_data_repairs(self, request_ids: list[str]) -> list[dict[str, object]]:
        return [{"request_id": value, "status": self.repair_status} for value in request_ids]

    def session_job_counts(self, trade_dates: list[str]) -> dict[str, int]:
        return {"queued": 0, "running": 0, "completed": 0, "failed": self.failed_jobs}


class FakeDemandAutomation(FakeAutomation):
    def __init__(self) -> None:
        super().__init__()
        self.requests: list[dict[str, object]] = []

    def request_data_repair(self, *, requirement: dict[str, object], requested_by: str, _connection=None) -> dict[str, object]:
        self.requests.append(requirement)
        return {"request_id": f"repair_{len(self.requests)}", "status": "completed"}


class FakeDemandReadiness:
    def requirement(self, **values: object) -> dict[str, object]:
        return {**values, "datasets": ["stock_daily"], "partition": 0}

    def assess(self, requirement: dict[str, object]) -> dict[str, object]:
        return {"state": "ready", "required_cell_count": 1, "missing_count": 0, "missing_trade_dates": []}


class FakePendingDemandReadiness(FakeDemandReadiness):
    def assess(self, requirement: dict[str, object]) -> dict[str, object]:
        return {"state": "missing", "required_cell_count": 1, "missing_count": 1,
                "missing_trade_dates": ["20260105"]}


class FakeSecurityMaster:
    def latest_snapshot(self) -> dict[str, str]:
        return {"snapshot_id": "security_snapshot_test"}


def _context(role="admin", username="alice") -> dict[str, str]:
    users = UserAuthStore()
    user = users.create_user({
        "username": username, "password": "password-123", "display_name": username.title(), "role": role,
    }, actor_role="admin")
    tenancy = WorkspaceTenancyStore()
    workspace = tenancy.public_workspace(str(user["user_id"]))
    context = {
        "owner_principal": username, "actor_principal": f"byq-agent-{username}",
        "workspace_id": workspace["workspace_id"], "trace_id": "trace-demand-1",
        "session_id": "session-demand-1", "dsh_run_id": "dsh-demand-1",
    }
    tenancy.close()
    users.close()
    return context


@pytest.mark.parametrize("phase", ["queued", "running", "waiting_for_sessions"])
def test_research_sync_views_keep_personal_requests_separate_from_shared_operations(monkeypatch, phase):
    alice = _context("user")
    bob = {**_context("user", "bob"), "session_id": "session-demand-bob"}
    operator = _context("admin", "operator")
    conversations = ConversationCatalogStore()
    store = DataDemandStore()
    automation = MarketAutomationStore()
    requirement = {
        "requirement_sha256": "a" * 64, "start_date": "20261201", "end_date": "20261203",
    }
    scope = {"symbols": ["000905.SH"], "start_date": "20261201", "end_date": "20261203", "asset_type": "index"}
    expected = {}
    try:
        for context in (alice, bob):
            conversation = conversations.create(context["owner_principal"], context["session_id"], context["trace_id"])
            demand, created = store.submit_conversation_preparation(
                context=context, scope=scope, requirement=requirement, automation_store=automation,
            )
            assert created
            expected[context["owner_principal"]] = (demand["demand_id"], conversation["conversation_id"])
        token = "research-sync-test-gateway-token-" + "1" * 32
        monkeypatch.setattr(main, "GATEWAY_SERVICE_TOKEN", token)
        client = TestClient(main.app)
        path = "/v1/data-center/research-sync-requests"

        def headers(context):
            return {"authorization": f"Bearer {token}", **{
                f"x-byq-{key.replace('_', '-')}": value for key, value in context.items()
            }}

        assert client.get(path).status_code == 401
        assert client.get(path, params={"view": "operations"}, headers=headers(alice)).status_code == 403
        for context in (alice, bob):
            response = client.get(path, headers=headers(context))
            assert response.status_code == 200
            row, = response.json()["requests"]
            assert (row["request_id"], row["conversation_id"]) == expected[context["owner_principal"]]
            assert row["status"] == "queued"
            assert "requested_by" not in row and "sync_id" not in row

        response = client.get(path, params={"view": "operations"}, headers=headers(operator))
        assert response.status_code == 200
        rows = response.json()["requests"]
        assert {row["requested_by"] for row in rows} == {"alice", "bob"}
        assert len({row["sync_id"] for row in rows}) == 1
        assert all(row["sync_id"] and row["sync_status"] == "queued" for row in rows)
        assert all("conversation_id" not in row for row in rows)
        sync_id = rows[0]["sync_id"]
        stop = f"{path}/{sync_id}/stop"
        payload = {"attempt": rows[0]["stop_attempt"], "reason": "容量不足"}
        assert client.post(stop, headers=headers(alice), json=payload).status_code == 403
        assert client.post(stop, headers=headers(operator), json={**payload, "attempt": 2}).status_code == 409
        if phase != "queued":
            claim = automation.claim_data_repair()
            assert claim["request_id"] == sync_id
        if phase == "waiting_for_sessions":
            automation.defer_data_repair(sync_id, expected_generation=claim["repair_generation"])
        for _ in range(2):
            result = client.post(stop, headers=headers(operator), json=payload)
            assert result.status_code == 200, result.json()
            assert result.json()["status"] == ("stopping" if phase == "running" else "stopped")
        if phase == "running":
            assert automation.stop_at_checkpoint(sync_id, payload["attempt"], claim["repair_generation"])
        automation.complete_data_repair(sync_id)
        assert automation.get_data_repair(sync_id)["error_message"] == "research_sync_stopped"
        assert automation.claim_data_repair() is None
        audit, = automation._execute("SELECT * FROM market_research_sync_stops")
        assert audit["affected"] == 2 and audit["actor"] == "operator" and audit["stopped_at"]
        assert audit["previous_status"] == phase
        for context in (alice, bob):
            item, = client.get(path, headers=headers(context)).json()["requests"]
            assert item["status"] == "cancelled" and "stop_audit" not in item
            receipt = store.refresh(item["request_id"], trusted_owner=context["owner_principal"],
                trusted_workspace=context["workspace_id"], trusted_session=context["session_id"],
                readiness_store=None, automation_store=automation)
            assert receipt["status"] == "cancelled"
        original, created = store.submit_conversation_preparation(
            context=alice, scope=scope, requirement=requirement, automation_store=automation,
        )
        assert not created and original["status"] == "cancelled"
        new, created = store.submit_conversation_preparation(
            context=alice, scope=scope, requirement=requirement, automation_store=automation,
            idempotency_key="fresh-after-operator-stop",
        )
        assert created and new["demand_id"] != original["demand_id"]
        restarted = automation.get_data_repair(sync_id)
        assert restarted["attempt"] == 2 and restarted["status"] == "queued"
        rows = client.get(path, params={"view": "operations"}, headers=headers(operator)).json()["requests"]
        prior, = [item for item in rows if item["request_id"] == original["demand_id"]]
        assert prior["sync_status"] == "stopped" and prior["stop_audit"]["reason"] == "容量不足"
        assert client.post(stop, headers=headers(operator), json=payload).status_code == 409
    finally:
        conversations.close()
        store.close()
        automation.close()


def _payload() -> dict[str, object]:
    return {
        "purpose": "machine_learning", "stock_pool_snapshot_id": "snapshot_1",
        "start_date": "2023-01-01", "end_date": "2023-10-01",
        "data_requirements": {}, "idempotency_key": "demand-1",
    }


def test_data_demand_is_owner_scoped_idempotent_and_readiness_derived() -> None:
    store = DataDemandStore()
    context = _context()
    requirements = [{"partition": 0}, {"partition": 1}]
    scope = {
        "stock_pool_snapshot_id": "snapshot_1", "pool_id": "pool_1", "symbol_count": 300,
        "start_date": "20230101", "end_date": "20231001", "partition_count": 2,
        "datasets": ["stock_daily"],
    }
    demand, created = store.create(
        _payload(), context=context, scope=scope, requirements=requirements,
        repair_request_ids=["datarepair_1", "datarepair_2"],
    )
    same, created_again = store.create(
        _payload(), context=context, scope=scope, requirements=requirements,
        repair_request_ids=["datarepair_1", "datarepair_2"],
    )
    assert created is True and created_again is False
    assert same["demand_id"] == demand["demand_id"]

    syncing = store.refresh(
        demand["demand_id"], trusted_owner="alice", readiness_store=FakeReadiness(["ready", "missing"]),
        automation_store=FakeAutomation(repair_status="running"),
    )
    assert syncing["status"] == "syncing"
    assert syncing["progress"]["ready_partitions"] == 1

    waiting_for_sessions = store.refresh(
        demand["demand_id"], trusted_owner="alice",
        readiness_store=FakeReadiness(["ready", "missing"]),
        automation_store=FakeAutomation(repair_status="waiting_for_sessions"),
    )
    assert waiting_for_sessions["status"] == "syncing"

    ready = store.refresh(
        demand["demand_id"], trusted_owner="alice", readiness_store=FakeReadiness(["ready", "ready"]),
        automation_store=FakeAutomation(),
    )
    assert ready["status"] == "ready"
    assert ready["notification"] == "数据已准备妥当，可以继续研究"
    assert store.list_for_session(trusted_owner="alice", session_id="session-demand-1")[0]["status"] == "ready"
    with pytest.raises(DataDemandNotFound):
        store.get(demand["demand_id"], trusted_owner="bob")
    store.close()


def test_five_year_300_symbol_scope_is_partitioned_below_atomic_cell_bound(monkeypatch) -> None:
    class PartitionReadiness:
        def requirement(self, **values):
            start = datetime.strptime(values["start_date"], "%Y%m%d")
            end = datetime.strptime(values["end_date"], "%Y%m%d")
            weekdays = sum(
                (start + timedelta(days=offset)).weekday() < 5
                for offset in range((end - start).days + 1)
            )
            return {**values, "projected_cells": weekdays * len(values["symbols"])}

    monkeypatch.setattr(main, "market_readiness_store", PartitionReadiness())
    partitions = partition_market_requirements(
        main.market_readiness_store,
        symbols=[f"{index:06d}.SZ" for index in range(1, 301)],
        start=datetime(2022, 1, 1), end=datetime(2026, 12, 31),
        membership_fingerprint_value="membership-test",
        security_master_snapshot_id="security-test", declared={},
    )

    assert 1 < len(partitions) <= 32
    assert all(int(item["projected_cells"]) <= 50_000 for item in partitions)
    assert partitions[0]["start_date"] == "20220101"
    assert partitions[-1]["end_date"] == "20261231"
    for previous, current in zip(partitions, partitions[1:]):
        assert datetime.strptime(current["start_date"], "%Y%m%d") == datetime.strptime(
            previous["end_date"], "%Y%m%d"
        ) + timedelta(days=1)


def test_data_demand_rejects_same_key_for_different_scope() -> None:
    store = DataDemandStore()
    context = _context()
    requirements = [{"partition": 0}]
    scope = {"stock_pool_snapshot_id": "snapshot_1", "symbol_count": 1}
    store.create(_payload(), context=context, scope=scope, requirements=requirements, repair_request_ids=["repair_1"])
    changed = {**_payload(), "end_date": "2024-01-01"}
    with pytest.raises(DataDemandConflict, match="reused"):
        store.find_idempotent(changed, context=context, scope=scope, requirements=requirements)
    store.close()


def test_data_demand_preflight_rejects_invalid_request_before_repairs() -> None:
    store = DataDemandStore()
    context = _context()
    with pytest.raises(ValueError, match="purpose"):
        store.find_idempotent(
            {**_payload(), "purpose": "provider_sync"}, context=context,
            scope={"stock_pool_snapshot_id": "snapshot_1"}, requirements=[{"partition": 0}],
        )
    with pytest.raises(ValueError, match="unknown fields"):
        store.find_idempotent(
            {**_payload(), "provider_token": "forbidden"}, context=context,
            scope={"stock_pool_snapshot_id": "snapshot_1"}, requirements=[{"partition": 0}],
        )
    store.close()


def test_agent_data_demand_route_freezes_scope_is_idempotent_and_notifies(monkeypatch) -> None:
    context = _context()
    paper = PaperTradingStore()
    pool = paper.create_pool(
        {"name": "Demand pool", "symbols": ["000001.SZ", "600000.SH"]}, trusted_owner="alice",
    )
    demands = DataDemandStore()
    automation = FakeDemandAutomation()
    monkeypatch.setattr(main, "paper_store", paper)
    monkeypatch.setattr(main, "data_demand_store", demands)
    monkeypatch.setattr(main, "market_automation_store", automation)
    monkeypatch.setattr(main, "market_readiness_store", FakeDemandReadiness())
    monkeypatch.setattr(main, "security_master_store", FakeSecurityMaster())
    client = TestClient(main.app)
    client.headers.update({
        "x-byq-owner-principal": context["owner_principal"],
        "x-byq-actor-principal": context["actor_principal"],
        "x-byq-workspace-id": context["workspace_id"],
        "x-byq-trace-id": context["trace_id"],
        "x-byq-session-id": context["session_id"],
        "x-byq-dsh-run-id": context["dsh_run_id"],
    })
    payload = {
        **_payload(), "stock_pool_snapshot_id": pool["current_snapshot_id"],
        "start_date": "2026-01-01", "end_date": "2026-01-31",
    }

    created = client.post("/v1/agent/data-demands", json=payload)
    repeated = client.post("/v1/agent/data-demands", json=payload)
    notifications = client.get("/v1/agent/data-demand-notifications")

    assert created.status_code == 202, created.text
    assert created.json()["created"] is True
    assert created.json()["demand"]["status"] == "ready"
    assert created.json()["demand"]["scope"]["symbol_count"] == 2
    assert repeated.status_code == 202 and repeated.json()["created"] is False
    assert len(automation.requests) == 1
    assert notifications.status_code == 200
    assert notifications.json()["notifications"][0]["notification"] == "数据已准备妥当，可以继续研究"
    demands.close()
    paper.close()


def test_task_bound_data_import_is_worker_owned_atomic_and_readable_by_new_session(monkeypatch) -> None:
    context = _context()
    research = ResearchStore()
    task = research.create_task({
        "owner_principal": context["owner_principal"], "title": "Data import task",
        "objective": "Prepare verified market data.", "trace_id": context["trace_id"],
        "idempotency_key": "data-import-task-1",
    }, trusted_context=context)
    paper = PaperTradingStore()
    pool = paper.create_pool(
        {"name": "Data import pool", "symbols": ["000001.SZ", "600000.SH"]},
        trusted_owner=context["owner_principal"],
    )
    demands = DataDemandStore()
    automation = FakeDemandAutomation()
    readiness = FakeDemandReadiness()
    monkeypatch.setattr(main, "paper_store", paper)
    monkeypatch.setattr(main, "data_demand_store", demands)
    monkeypatch.setattr(main, "market_automation_store", automation)
    monkeypatch.setattr(main, "market_readiness_store", readiness)
    monkeypatch.setattr(main, "security_master_store", FakeSecurityMaster())
    client = TestClient(main.app)
    headers = {
        "x-byq-owner-principal": context["owner_principal"],
        "x-byq-actor-principal": context["actor_principal"],
        "x-byq-workspace-id": context["workspace_id"],
        "x-byq-trace-id": context["trace_id"],
        "x-byq-session-id": context["session_id"],
        "x-byq-dsh-run-id": context["dsh_run_id"],
    }
    client.headers.update(headers)
    payload = {
        **_payload(), "task_id": task["task_id"],
        "stock_pool_snapshot_id": pool["current_snapshot_id"],
        "start_date": "2026-01-01", "end_date": "2026-01-31",
    }

    submitted = client.post("/v1/agent/data-demands", json=payload)
    assert submitted.status_code == 202, submitted.text
    demand = submitted.json()["demand"]
    job_id = demand["job"]["job_id"]
    assert demand["status"] == "queued"
    assert demand["job"]["type"] == "DATA_IMPORT"
    assert demand["job"]["status"] == "QUEUED"
    assert demand["job"]["input_ref"]
    assert submitted.json()["business_job"] == demand["job"]

    # A routine Agent read cannot finalize readiness, even if it could observe
    # ready market data. Only the Worker cycle below creates the Artifact.
    observed = client.get(f"/v1/agent/data-demands/{job_id}")
    assert observed.status_code == 200
    assert observed.json()["demand"]["job"]["status"] == "QUEUED"
    assert research._fetch_one("SELECT COUNT(*) AS n FROM artifacts")["n"] == 0

    syncing = process_one_data_import_job(
        demands, research, FakePendingDemandReadiness(), FakeAutomation(repair_status="running"),
    )
    assert syncing is not None
    assert syncing["status"] == "syncing"
    assert syncing["job"]["status"] == "RUNNING"

    report = research.create_artifact({
        "task_id": task["task_id"], "kind": "research_report", "content": {"summary": "ready"},
        "lineage": [], "trace_id": context["trace_id"], "idempotency_key": "data-import-guard-proof",
    }, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"])
    research.transition("artifact", report["artifact_id"], "validated", "data-import-guard-proof-valid")
    research.transition("research_task", task["task_id"], "running", "data-import-task-start")
    completion = {
        "schema_version": "research-progress.v1", "stage": "completed",
        "next_action": None, "blocked_reason": None, "linked_objects": [],
        "completion_evidence": [report["artifact_id"]],
    }
    with pytest.raises(InvalidTransition, match="unfinished domain work"):
        research.transition("research_task", task["task_id"], "completed", "data-import-guard-active",
            progress=completion, require_completion_evidence=True)

    original_create_artifact = research.create_artifact
    def fail_artifact(*args, **kwargs):
        raise RuntimeError("synthetic Artifact write interruption")
    research.create_artifact = fail_artifact
    with pytest.raises(RuntimeError, match="interruption"):
        process_one_data_import_job(demands, research, readiness, automation)
    research.create_artifact = original_create_artifact
    rolled_back = demands.get(job_id, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"])
    assert rolled_back["job"]["status"] == "RUNNING"
    assert rolled_back.get("result_artifact_id") is None
    assert research._fetch_one("SELECT COUNT(*) AS n FROM artifacts WHERE kind='data_readiness'")["n"] == 0

    finalized = process_one_data_import_job(demands, research, readiness, automation)
    assert finalized is not None
    assert finalized["job"]["job_id"] == job_id
    assert finalized["job"]["status"] == "SUCCEEDED"
    artifact_id = finalized["job"]["result_ref"]
    artifact = research.get_artifact(artifact_id)
    assert artifact["status"] == "validated"
    assert artifact["kind"] == "data_readiness"
    assert artifact["task_id"] == task["task_id"]
    assert artifact["owner_principal"] == context["owner_principal"]
    assert artifact["workspace_id"] == context["workspace_id"]
    assert artifact["content"]["demand_id"] == job_id
    assert artifact["content"]["coverage"][0]["ready_identity"] is None
    assert artifact["content"]["provenance"]["store"] == "BYQ Data Plane"
    assert {"kind": "stock_pool_snapshot", "id": pool["current_snapshot_id"]} in artifact["lineage"]

    # The same ID is readable from a fresh Agent session and submission replay
    # resolves to the same Job/Artifact without creating another repair.
    client.headers.update({
        "x-byq-session-id": "session-demand-new-agent",
        "x-byq-dsh-run-id": "dsh-demand-new-agent",
    })
    new_session = client.get(f"/v1/agent/data-demands/{job_id}")
    assert new_session.status_code == 200
    assert new_session.json()["demand"]["job"]["job_id"] == job_id
    assert new_session.json()["demand"]["job"]["result_ref"] == artifact_id
    assert new_session.json()["business_job"] == new_session.json()["demand"]["job"]
    replay = client.post("/v1/agent/data-demands", json=payload)
    assert replay.status_code == 202, replay.text
    assert replay.json()["created"] is False
    assert replay.json()["demand"]["job"]["job_id"] == job_id
    assert replay.json()["demand"]["job"]["result_ref"] == artifact_id
    assert replay.json()["business_job"] == replay.json()["demand"]["job"]
    assert len(automation.requests) == 1
    with pytest.raises(DataDemandNotFound):
        demands.get(job_id, trusted_owner=context["owner_principal"], trusted_workspace="workspace_other")
    with pytest.raises(DataDemandNotFound):
        demands.get(job_id, trusted_owner=context["owner_principal"])
    foreign_context = {**context, "workspace_id": "workspace_other"}
    with pytest.raises(DataDemandNotFound):
        demands.submit(
            {**payload, "idempotency_key": "foreign-workspace-demand"},
            context=foreign_context,
            planner=lambda *_args: (_ for _ in ()).throw(AssertionError("foreign task reached planner")),
            automation_store=automation,
        )
    assert len(automation.requests) == 1

    completed = research.transition("research_task", task["task_id"], "completed", "data-import-guard-active",
        progress=completion, require_completion_evidence=True)
    assert completed["status"] == "completed"
    demands.close()
    paper.close()
    research.close()


def test_task_bound_data_import_partial_and_failed_states_have_no_success_artifact() -> None:
    context = _context()
    research = ResearchStore()
    task = research.create_task({
        "owner_principal": context["owner_principal"], "title": "Partial data task",
        "objective": "Exercise bounded data failure.", "trace_id": context["trace_id"],
        "idempotency_key": "data-import-failure-task-1",
    }, trusted_context=context)
    demands = DataDemandStore()
    scope = {"stock_pool_snapshot_id": "snapshot-test", "symbol_count": 1}
    for key, status, readiness in (
        ("data-import-partial", "partial", FakeReadiness(["ready", "missing"])),
        ("data-import-failed", "failed", FakeReadiness(["missing"])),
    ):
        payload = {**_payload(), "task_id": task["task_id"], "idempotency_key": key}
        requirements = [{"partition": index} for index in range(len(readiness.states))]
        demand, created = demands.create(
            payload, context=context, scope=scope, requirements=requirements,
            repair_request_ids=[f"repair-{key}-{index}" for index in range(len(requirements))],
        )
        assert created is True
        result = demands.process_task_bound(
            demand["demand_id"], readiness_store=readiness,
            automation_store=FakeAutomation(repair_status="failed"), research_store=research,
        )
        assert result is not None
        assert result["status"] == status
        assert result["job"]["status"] == "FAILED"
        assert result["job"]["result_ref"] is None
        assert result["job"]["error"]["code"] == f"data_preparation_{status}"
    assert research._fetch_one("SELECT COUNT(*) AS n FROM artifacts WHERE kind='data_readiness'")["n"] == 0
    demands.close()
    research.close()


def test_task_bound_data_import_fails_when_frozen_pool_no_longer_accepts_reference() -> None:
    context = _context()
    research = ResearchStore()
    paper = PaperTradingStore()
    demands = DataDemandStore()
    task = research.create_task({
        "owner_principal": context["owner_principal"], "title": "Inactive source task",
        "objective": "Check unavailable frozen input.", "trace_id": context["trace_id"],
        "idempotency_key": "data-import-inactive-task",
    }, trusted_context=context)
    pool = paper.create_pool(
        {"name": "Inactive source pool", "symbols": ["000001.SZ"]},
        trusted_owner=context["owner_principal"],
    )
    snapshot_id = pool["current_snapshot_id"]
    demand, _ = demands.create(
        {**_payload(), "task_id": task["task_id"], "stock_pool_snapshot_id": snapshot_id,
         "idempotency_key": "data-import-inactive-pool"},
        context=context, scope={"stock_pool_snapshot_id": snapshot_id},
        requirements=[{"partition": 0}], repair_request_ids=["repair-inactive-pool"],
    )
    paper.set_pool_lifecycle(
        pool["pool_id"],
        {"status": "inactive", "reason": "source removed after submission",
         "idempotency_key": "data-import-inactive-pool-state"},
        trusted_owner=context["owner_principal"],
    )
    result = demands.process_task_bound(
        demand["demand_id"], readiness_store=FakeReadiness(["ready"]),
        automation_store=FakeAutomation(), research_store=research,
    )
    assert result is not None
    assert result["job"]["status"] == "FAILED"
    assert result["job"]["error"]["code"] == "data_source_unavailable"
    assert result["job"]["result_ref"] is None
    assert demand["demand_id"] not in demands.list_pending_task_bound()
    assert research._fetch_one("SELECT COUNT(*) AS n FROM artifacts WHERE kind='data_readiness'")["n"] == 0
    demands.close()
    paper.close()
    research.close()


def test_task_bound_data_import_cancel_is_scoped_idempotent_and_fences_worker(monkeypatch) -> None:
    context = _context()
    research = ResearchStore()
    demands = DataDemandStore()
    task = research.create_task({
        "owner_principal": context["owner_principal"], "title": "Cancel data import",
        "objective": "Cancel the waiting demand.", "trace_id": context["trace_id"],
        "idempotency_key": "data-import-cancel-task",
    }, trusted_context=context)
    demand, _ = demands.create(
        {**_payload(), "task_id": task["task_id"], "idempotency_key": "data-import-cancel"},
        context=context, scope={"stock_pool_snapshot_id": "snapshot-test"},
        requirements=[{"partition": 0}], repair_request_ids=["repair-cancel"],
    )
    job_id = demand["demand_id"]
    with pytest.raises(DataDemandNotFound):
        demands.cancel(job_id, trusted_owner=context["owner_principal"], trusted_workspace="other-workspace")
    monkeypatch.setattr(main, "data_demand_store", demands)
    client = TestClient(main.app)
    client.headers.update({
        "x-byq-owner-principal": context["owner_principal"],
        "x-byq-actor-principal": context["actor_principal"],
        "x-byq-workspace-id": context["workspace_id"],
        "x-byq-trace-id": context["trace_id"],
        "x-byq-session-id": context["session_id"],
        "x-byq-dsh-run-id": context["dsh_run_id"],
    })
    response = client.post(f"/v1/agent/data-demands/{job_id}/cancel")
    assert response.status_code == 200, response.text
    cancelled = response.json()["demand"]
    assert response.json()["business_job"] == cancelled["job"]
    assert cancelled["job"]["status"] == "CANCELLED"
    assert cancelled["job"]["result_ref"] is None
    assert demands.cancel(
        job_id, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
    )["job"] == cancelled["job"]
    assert job_id not in demands.list_pending_task_bound()
    assert demands.process_task_bound(
        job_id, readiness_store=FakeReadiness(["ready"]),
        automation_store=FakeAutomation(), research_store=research,
    )["job"]["status"] == "CANCELLED"
    assert research._fetch_one("SELECT COUNT(*) AS n FROM artifacts WHERE kind='data_readiness'")["n"] == 0
    demands.close()
    research.close()


def test_data_import_worker_completion_wins_over_concurrent_cancel() -> None:
    context = _context()
    research = ResearchStore()
    paper = PaperTradingStore()
    demands = DataDemandStore()
    task = research.create_task({
        "owner_principal": context["owner_principal"], "title": "Data import race",
        "objective": "Confirm one terminal result.", "trace_id": context["trace_id"],
        "idempotency_key": "data-import-race-task",
    }, trusted_context=context)
    pool = paper.create_pool(
        {"name": "Data import race pool", "symbols": ["000001.SZ"]},
        trusted_owner=context["owner_principal"],
    )
    snapshot_id = pool["current_snapshot_id"]
    demand, _ = demands.create(
        {**_payload(), "task_id": task["task_id"], "stock_pool_snapshot_id": snapshot_id,
         "idempotency_key": "data-import-race"},
        context=context, scope={"stock_pool_snapshot_id": snapshot_id},
        requirements=[{"partition": 0}], repair_request_ids=["repair-race"],
    )
    started, release = Event(), Event()

    class BlockingReady(FakeReadiness):
        def assess(self, requirement):
            started.set()
            assert release.wait(5)
            return super().assess(requirement)

    with ThreadPoolExecutor(max_workers=2) as executor:
        worker = executor.submit(
            demands.process_task_bound, demand["demand_id"], readiness_store=BlockingReady(["ready"]),
            automation_store=FakeAutomation(), research_store=research,
        )
        try:
            assert started.wait(5)
            cancellation = executor.submit(
                demands.cancel, demand["demand_id"], trusted_owner=context["owner_principal"],
                trusted_workspace=context["workspace_id"],
            )
            assert not cancellation.done()
        finally:
            release.set()
        completed = worker.result(timeout=10)
        after_cancel = cancellation.result(timeout=10)
    assert completed["job"]["status"] == "SUCCEEDED"
    assert after_cancel["job"]["status"] == "SUCCEEDED"
    assert completed["job"]["result_ref"] == after_cancel["job"]["result_ref"]
    assert research._fetch_one("SELECT COUNT(*) AS n FROM artifacts WHERE kind='data_readiness'")["n"] == 1
    demands.close()
    paper.close()
    research.close()


class ConversationPreparationReadiness:
    state = "missing"
    bulk_dates = ["20241118"]

    def requirement(self, **values):
        return {
            **values, "requirement_sha256": f"{values['start_date']}-{values['end_date']}",
            "declared": {},
        }

    def assess(self, _requirement):
        return {
            "state": self.state, "calendar_complete": True,
            "required_session_count": 1, "required_cell_count": 1,
            "missing_count": int(self.state != "ready"),
            "repair_plan": {"full_sessions": self.bulk_dates},
        }


def test_conversation_preparation_shares_repair_and_recovers_in_original_session(monkeypatch):
    readiness = ConversationPreparationReadiness()
    monkeypatch.setattr(main, "market_readiness_store", readiness)
    monkeypatch.setattr(main, "security_master_store", FakeSecurityMaster())
    context = _context("user")
    catalog = ConversationCatalogStore()
    first = catalog.create("alice", context["session_id"], context["trace_id"])
    second = catalog.create("alice", "session-demand-2", "trace-demand-2")
    headers = {f"x-byq-{key.replace('_', '-')}": value for key, value in context.items()}
    path = f"/v1/data-center/conversations/{first['conversation_id']}/research-preparations"
    other = f"/v1/data-center/conversations/{second['conversation_id']}/research-preparations"
    payload = {"symbols": ["600036.SH"], "start_date": "20241118", "end_date": "20241118"}
    client = TestClient(main.app)
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda _: client.post(path, json=payload, headers=headers), range(2)))
    assert all(response.status_code == 200 for response in responses)
    receipt = responses[0].json()
    assert receipt == responses[1].json()
    assert receipt["status"] == "queued"
    demand_id = receipt["request_id"]
    assert client.get(path, headers=headers).json()["preparations"] == [receipt]
    assert client.get(f"{other}/{demand_id}", headers=headers).status_code == 404
    assert client.get(f"{other}/{demand_id}", headers={**headers, "x-byq-owner-principal": "bob"}).status_code == 401
    assert client.post(other, json={**payload, "start_date": "20241117"}, headers=headers).status_code == 409

    agent_path = "/v1/agent/data-demands"
    agent_command = {**payload, "start_date": "2024-11-18", "end_date": "2024-11-18", "scope_kind": "conversation_research", "purpose": "research",
                     "idempotency_key": "known-agent-command"}
    agent = client.post(agent_path, json=agent_command, headers=headers)
    assert agent.status_code == 202
    assert agent.json()["demand"]["demand_id"] == demand_id
    reconcile_path = f"{agent_path}/by-key/known-agent-command"
    assert client.get(reconcile_path, headers=headers).json()["state"] == "confirmed"
    other_headers = {**headers, "x-byq-session-id": "session-demand-2"}
    assert client.get(reconcile_path, headers=other_headers).json()["state"] == "not_found"
    assert client.get(f"{agent_path}/{demand_id}", headers=other_headers).status_code == 404

    automation = main.market_automation_store
    job = automation.claim_data_repair()
    automation.complete_data_repair(job["request_id"], error="ProviderUnavailable", expected_generation=job["repair_generation"])
    failed = client.get(f"{path}/{demand_id}", headers=headers).json()
    assert failed["status"] == "failed"
    assert "retry_token" not in failed
    automation._execute("""UPDATE market_data_repair_requests SET completed_at=now()-interval '6 minutes'
        WHERE request_id=:id""", {"id": job["request_id"]})
    failed = client.get(f"{path}/{demand_id}", headers=headers).json()
    assert "数据源暂时不可用" in failed["error"]
    retry_path = f"{path}/{demand_id}/retry"
    retry = {"retry_token": failed["retry_token"]}
    assert client.post(retry_path, json=retry, headers=headers).json()["status"] == "queued"
    assert client.post(retry_path, json=retry, headers=headers).status_code == 409
    record = automation.get_data_repair(job["request_id"])
    assert record["self_service_retry_evidence"]["error"] == "ProviderUnavailable"
    readiness.state = "ready"
    job = automation.claim_data_repair()
    automation.complete_data_repair(job["request_id"], expected_generation=job["repair_generation"])
    main.data_demand_store.settle_conversation_preparations(
        readiness_store=readiness, automation_store=automation,
    )
    assert main.data_demand_store.get(
        demand_id, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
        trusted_session=context["session_id"],
    )["status"] == "ready"
    assert client.get(f"{path}/{demand_id}", headers=headers).json()["status"] == "completed"


def test_conversation_preparation_distinguishes_unpublished_and_unsupported(monkeypatch):
    readiness = ConversationPreparationReadiness()
    monkeypatch.setattr(main, "market_readiness_store", readiness)
    monkeypatch.setattr(main, "security_master_store", FakeSecurityMaster())
    context = _context("user")
    conversation = ConversationCatalogStore().create("alice", context["session_id"], context["trace_id"])
    headers = {f"x-byq-{key.replace('_', '-')}": value for key, value in context.items()}
    path = f"/v1/data-center/conversations/{conversation['conversation_id']}/research-preparations"
    payload = {"symbols": ["600036.SH"], "start_date": "20991118", "end_date": "20991118"}
    client = TestClient(main.app)

    pending = client.post(path, json=payload, headers=headers)
    assert pending.status_code == 200
    assert pending.json()["status"] == "not_published"
    assert pending.json()["request_id"] is None
    assert client.post(path, json={**payload, "symbols": ["AAPL"]}, headers=headers).status_code == 422
    readiness.bulk_dates = [f"202411{value:02d}" for value in range(16, 22)]
    too_wide = client.post(path, json={**payload, "start_date": "20241116", "end_date": "20241121"}, headers=headers)
    assert too_wide.status_code == 422
    assert "5 个" in too_wide.json()["detail"]
    assert client.get(path, headers=headers).json() == {"preparations": []}
    assert main.market_automation_store.claim_data_repair() is None



def test_index_valuation_publication_uses_verified_closed_session(monkeypatch):
    from zoneinfo import ZoneInfo

    local = datetime(2026, 11, 29, 14, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(main.market_automation_store, "get_config", lambda: {"schedule_time": "18:30"})
    for state in ("closed", "open", "unknown"):
        monkeypatch.setattr(main.market_automation_store, "market_session_context", lambda *, now: {
            "current_session": {"state": state},
        })
        assert main._index_publication_pending("20261129", local, allow_closed_session=True) == (state != "closed")


def test_index_valuation_preparation_rejects_older_dates_and_does_not_queue_future_data(monkeypatch):
    from zoneinfo import ZoneInfo

    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    future = (today + timedelta(days=1)).isoformat()
    before_five_years = (today - timedelta(days=5 * 366)).isoformat()
    payload = {"symbols": ["000905.SH"], "fields": ["pb"], "start_date": future, "end_date": future}

    def unexpectedly_assessed(_requirement):
        pytest.fail("an inadmissible valuation range reached coverage assessment")

    monkeypatch.setattr(main.market_readiness_store, "assess", unexpectedly_assessed)
    receipt, created = main._submit_conversation_index_preparation(
        payload, {}, idempotency_key="future-index-valuation", on_submit=None, valuation=True,
    )
    assert not created and receipt["status"] == "not_published" and receipt["request_id"] is None
    older = {**payload, "start_date": before_five_years, "end_date": before_five_years}
    with pytest.raises(ValueError, match="最近五个公历年"):
        main._submit_conversation_index_preparation(
            older, {}, idempotency_key="old-index-valuation", on_submit=None, valuation=True,
        )


@pytest.mark.parametrize(("capability_id", "extra", "valuation"), [
    ("index_daily", {}, False),
    ("index_valuation", {"fields": ["pe_ttm", "pb"]}, True),
])
def test_generic_capability_demand_uses_existing_index_preparation(monkeypatch, capability_id, extra, valuation):
    context = {
        "owner_principal": "alice", "actor_principal": "byq-product-agent-session-demand",
        "workspace_id": "workspace-demand", "trace_id": "trace-demand",
        "session_id": "session-demand", "dsh_run_id": "generation-demand",
    }
    monkeypatch.setattr(main, "_required_agent_context", lambda _request, include_workspace: context)
    monkeypatch.setattr(main, "_acp_private_scope", lambda _request: {"root": "a" * 32})
    monkeypatch.setattr(main, "_canonical_acp_arguments", lambda _payload: ("e" * 64, {}))
    monkeypatch.setattr(main.data_demand_store, "conversation_context", lambda actual: actual)
    watched = []
    monkeypatch.setattr(main.research_data_continuation_store, "watch",
                        lambda *args: watched.append(args) or {"status": "waiting"})
    submitted = []

    def submit(scope_payload, scoped, *, idempotency_key, on_submit, valuation=False):
        submitted.append((scope_payload, scoped, idempotency_key, valuation))
        on_submit(None, "datademand_" + "1" * 32)
        return {"demand_id": "datademand_" + "1" * 32, "job": {"job_id": "job-demand"}}, True

    monkeypatch.setattr(main, "_submit_conversation_index_preparation", submit)
    payload = {
        "purpose": "research", "scope_kind": "capability", "capability_id": capability_id,
        "symbols": ["000905.SH"], "start_date": "2026-11-23", "end_date": "2026-11-27",
        "idempotency_key": "demand1", **extra,
    }
    response = TestClient(main.app).post("/v1/agent/data-demands", headers={
        "x-byq-root-run-id": "a" * 32, "x-byq-acp-origin": "root",
        "x-byq-acp-observation-id": "b" * 32,
    }, json=payload)
    assert response.status_code == 202, response.json()
    expected_scope = {key: payload[key] for key in ("symbols", "start_date", "end_date", *extra)}
    assert submitted == [(expected_scope, {**context, "preparation_root": "a" * 32}, "demand1", valuation)]
    assert response.json()["auto_continuation"] == {"status": "waiting"}
    assert watched[0][2:] == ({"root": "a" * 32}, "b" * 32, "e" * 64)


def test_generic_capability_demand_rejects_unregistered_or_extra_scope(monkeypatch):
    context = {"owner_principal": "alice", "workspace_id": "workspace-demand"}
    monkeypatch.setattr(main, "_required_agent_context", lambda _request, include_workspace: context)
    client = TestClient(main.app)
    base = {
        "purpose": "research", "scope_kind": "capability", "capability_id": "index_daily",
        "symbols": ["000300.SH"], "start_date": "2026-11-23", "end_date": "2026-11-27",
        "idempotency_key": "demand2",
    }
    assert client.post("/v1/agent/data-demands", json={**base, "capability_id": "macro_gdp"}).status_code == 422
    assert client.post("/v1/agent/data-demands", json={**base, "fields": ["pe"]}).status_code == 422
    assert client.post("/v1/agent/data-demands", json={**base, "data_requirements": {"benchmark": "000300.SH"}}).status_code == 422


@pytest.mark.parametrize(("kind", "symbol", "other_symbol", "nav_fields"), [
    ("fund_nav_research", "015915.OF", "512480.SH", {"as_of_date": "20261113", "nav_basis": "unit_nav"}),
    ("etf_price_share_research", "512480.SH", "015915.OF", {}),
])
def test_fund_admission_queues_only_the_exact_missing_scope(monkeypatch, kind, symbol, other_symbol, nav_fields):
    context = {"owner_principal": "alice", "workspace_id": "workspace-demand"}
    payload = {"symbols": [symbol], "start_date": "2026-11-05", "end_date": "2026-11-13"}
    record = {}

    def submit(**kwargs):
        record.update(kwargs)
        return {"demand_id": "data-fund"}, True

    monkeypatch.setattr(main.data_demand_store, "submit_conversation_preparation", submit)
    monkeypatch.setattr(main.market_readiness_store, "assess", lambda _requirement: {"state": "not_prepared"})
    result, created = main._submit_conversation_fund_preparation(
        payload, context, kind=kind, idempotency_key="fund-test", on_submit=None,
    )
    assert result == {"demand_id": "data-fund"} and created
    assert record["scope"] == {
        "asset_type": "fund", "symbols": [symbol], "use_case": "research",
        "start_date": "20261105", "end_date": "20261113", **nav_fields,
    }
    assert record["requirement"]["kind"] == kind
    record.clear()
    for state in ("ready", "not_published", "insufficient_sessions"):
        monkeypatch.setattr(main.market_readiness_store, "assess", lambda _requirement: {"state": state})
        result, created = main._submit_conversation_fund_preparation(
            payload, context, kind=kind, idempotency_key="fund-test", on_submit=None,
        )
        assert result["status"] == state and not created and not record
    with pytest.raises(ValueError, match=symbol):
        main._submit_conversation_fund_preparation(
            {**payload, "symbols": [other_symbol]}, context, kind=kind, idempotency_key="fund-test", on_submit=None,
        )


def test_generic_capability_demand_requires_root_ingress_proof(monkeypatch):
    context = {
        "owner_principal": "alice", "actor_principal": "byq-product-agent-session-demand",
        "workspace_id": "workspace-demand", "trace_id": "trace-demand",
        "session_id": "session-demand", "dsh_run_id": "generation-demand",
    }
    monkeypatch.setattr(main, "_required_agent_context", lambda _request, include_workspace: context)
    monkeypatch.setattr(main, "_acp_private_scope", lambda _request: {"root": "a" * 32})
    monkeypatch.setattr(main.data_demand_store, "conversation_context", lambda actual: actual)
    monkeypatch.setattr(main, "_submit_conversation_index_preparation",
                        lambda *args, **kwargs: pytest.fail("request without root proof reached preparation"))
    response = TestClient(main.app).post("/v1/agent/data-demands", json={
        "purpose": "research", "scope_kind": "capability", "capability_id": "index_daily",
        "symbols": ["000300.SH"], "start_date": "2026-11-23", "end_date": "2026-11-27",
        "idempotency_key": "capability-no-root-proof",
    })
    assert response.status_code == 403
    assert "root Agent data preparation proof required" in response.json()["detail"]


@pytest.mark.parametrize("action", [
    "stop", "disable_auto_continue", "resume", "resume_index", "resume_index_stale", "resume_index_delivery_lost",
    "resume_index_valuation", "resume_index_after_pause", "resume_index_operator_stop", "unknown_tool", "multi_scope", "multi_scope_manual", "grouped_resume", "grouped_failure",
    "late_before_peek", "late_before_claim", "late_before_bind", "late_after_bound", "late_after_new_answer", "late_restart_only",
])
def test_conversation_preparation_watches_only_exact_acp_ingress(monkeypatch, action):
    import json
    import re
    from uuid import uuid4
    from zoneinfo import ZoneInfo

    from tests.test_acp_domain_call_proof import (
        _bind, _independent_cursor_digest, _observe_tool, _open_root, _settle_tool,
    )
    from tests.workspace_helpers import trusted_product_agent_context

    index_history = action.startswith("resume_index")
    valuation = action == "resume_index_valuation"
    valuation_day = datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=7)

    class ReadyAfterVerifiedRepair(ConversationPreparationReadiness):
        @property
        def index_indicators(self):
            return self

        def history_query(self, requirement, *, offset, limit, data_version):
            assert requirement["kind"] == "index_valuation"
            assert requirement["declared"] == {"index_valuation": ["pb", "pe_ttm"]}
            assert requirement["symbols"] == ["000905.SH"]
            assert requirement["start_date"] == requirement["end_date"] == valuation_day.strftime("%Y%m%d")
            assert data_version == "d" * 64 and offset == 0 and 1 <= limit <= 200
            return {"state": "ready", "data_version": data_version, "rows": [{"symbol": "000905.SH"}]}

        def assess(self, requirement):
            result = super().assess(requirement)
            return {**result, "ready_input_sha256": "d" * 64 if self.state == "ready" else None}

        def index_history_query(self, requirement, *, offset, limit, data_version):
            assert requirement["kind"] == "index_history"
            assert requirement["symbols"] == ["000300.SH", "000905.SH"]
            assert (requirement["start_date"], requirement["end_date"]) == ("20141118", "20241117")
            assert data_version == "d" * 64 and offset == 0 and 1 <= limit <= 200
            if action == "resume_index_stale":
                return {"state": "version_changed", "data_version": None, "rows": []}
            return {"state": "ready", "data_version": data_version, "rows": [{"symbol": "000300.SH"}]}

    readiness = ReadyAfterVerifiedRepair()
    monkeypatch.setattr(main, "RUNTIME_AUTHORITY_TOKEN", "synthetic-runtime-authority")
    monkeypatch.setattr(main, "market_readiness_store", readiness)
    monkeypatch.setattr(main, "security_master_store", FakeSecurityMaster())
    monkeypatch.setattr(main, "MCP_BACKEND_PROOF_TOKEN", "synthetic-data-preparation-proof")
    session_id = "session-agent-preparation"
    context = trusted_product_agent_context(
        "research-user", actor=f"byq-product-agent-{session_id}", session_id=session_id,
        trace_id="trace-agent-preparation", dsh_run_id="generation-agent-preparation",
    )
    catalog = ConversationCatalogStore()
    conversation = catalog.create("research-user", session_id, context["x-byq-trace-id"])
    catalog.append_user_message("research-user", conversation["conversation_id"], "研究招商银行日线")
    root, identity = _open_root(main.agent_store, context, "research-preparation-run", str(uuid4()))
    delivery_headers = {"x-byq-owner-principal": "research-user", "x-byq-actor-principal": "research-user",
                        "x-byq-workspace-id": context["x-byq-workspace-id"]}
    delivery_path = f"/internal/task-continuation/{conversation['conversation_id']}/peek"
    client = TestClient(main.app)
    assert client.post(delivery_path, headers=delivery_headers).json() == {
        "status": "waiting", "background_pending": True,
    }
    _bind(main.agent_store, context, identity)
    arguments = {
        "symbols": ["600036.SH"], "start_date": "2024-11-18", "end_date": "2024-11-18",
        "purpose": "research", "scope_kind": "conversation_research", "idempotency_key": "research-preparation-acp",
    }
    if valuation:
        arguments.update(symbols=["000905.SH"], start_date=valuation_day.isoformat(),
                         end_date=valuation_day.isoformat(), fields=["pe_ttm", "pb"],
                         scope_kind="conversation_index_valuation")
    elif index_history:
        arguments.update(symbols=["000300.SH", "000905.SH"], start_date="2014-11-18",
                         end_date="2024-11-17", scope_kind="conversation_index_history")
    ingress = _observe_tool(main.agent_store, context, identity, "byq_data_demand_create", arguments)
    headers = {
        **context, "authorization": "Bearer synthetic-data-preparation-proof", "x-byq-root-run-id": root,
        "x-byq-acp-origin": "root", "x-byq-acp-observation-id": ingress["mcp_request_id"],
    }
    changed = client.post("/v1/agent/data-demands", headers=headers,
                          json={**arguments, "end_date": "2024-11-19"})
    assert changed.status_code in {403, 404, 409, 422}
    if action == "resume_index_after_pause":
        automation = main.market_automation_store
        policy = {"max_active": 1, "reason": "隔离验收"}
        automation.set_research_sync_control(
            "index_daily", {**policy, "paused": True, "revision": 0}, actor="fixture-operator",
        )
        blocked = client.post("/v1/agent/data-demands", headers=headers, json=arguments)
        assert blocked.status_code == 409, blocked.json()
        assert blocked.json()["detail"]["code"] == "research_sync_paused"
        assert automation.claim_data_repair() is None
        automation.set_research_sync_control(
            "index_daily", {**policy, "paused": False, "revision": 1}, actor="fixture-operator",
        )
    manual = action == "multi_scope_manual"
    if manual:
        monkeypatch.setattr(main.research_data_continuation_store, "_auto_continue_enabled", lambda *_: False)
    prepared = client.post("/v1/agent/data-demands", headers=headers, json=arguments)
    assert prepared.status_code == 202, prepared.json()
    data = prepared.json()
    assert ("auto_continuation" not in data) if manual else data["auto_continuation"]["status"] == "waiting"
    demand = data["demand"]["demand_id"]
    path = f"/v1/data-center/conversations/{conversation['conversation_id']}/research-preparations/{demand}"
    if not manual:
        assert client.get(path, headers=context).json()["auto_continuation"]["status"] == "waiting"
    if action == "multi_scope" or manual:
        _settle_tool(main.agent_store, context, identity, ingress)
        for i in range(2, 10):
            other = dict(arguments, start_date=f"2024-11-{19-i:02}", idempotency_key=f"scope-{i}")
            obs = _observe_tool(main.agent_store, context, identity, "byq_data_demand_create", other)
            scoped_headers = {**headers, "x-byq-acp-observation-id": obs["mcp_request_id"]}
            response = client.post("/v1/agent/data-demands", headers=scoped_headers, json=other)
            if i <= 8:
                assert response.status_code == 202, response.json()
                assert response.json()["demand"]["demand_id"] != demand
                assert ("auto_continuation" in response.json()) is not manual
            else:
                assert response.status_code == 409
                assert response.json()["detail"]["code"] == "research_group_full"
            _settle_tool(main.agent_store, context, identity, obs)
        for key in [arguments["idempotency_key"], "another-key-same-scope"]:
            retry = dict(arguments, idempotency_key=key)
            obs = _observe_tool(main.agent_store, context, identity, "byq_data_demand_create", retry)
            replay = client.post("/v1/agent/data-demands", json=retry,
                headers={**headers, "x-byq-acp-observation-id": obs["mcp_request_id"]})
            assert replay.status_code == 202 and replay.json()["demand"]["demand_id"] == demand
            _settle_tool(main.agent_store, context, identity, obs)
        return
    if action == "resume_index_after_pause":
        peer_session = "session-peer-preparation"
        peer = trusted_product_agent_context(
            "research-peer", actor=f"byq-product-agent-{peer_session}", session_id=peer_session,
            trace_id="trace-peer-preparation", dsh_run_id="generation-peer-preparation",
        )
        peer_chat = catalog.create("research-peer", peer_session, peer["x-byq-trace-id"])
        catalog.append_user_message("research-peer", peer_chat["conversation_id"], "研究同一指数范围")
        peer_root, peer_identity = _open_root(main.agent_store, peer, "peer-preparation-run", str(uuid4()))
        _bind(main.agent_store, peer, peer_identity)
        peer_tool = _observe_tool(main.agent_store, peer, peer_identity, "byq_data_demand_create", arguments)
        peer_headers = {
            **peer, "authorization": headers["authorization"], "x-byq-root-run-id": peer_root,
            "x-byq-acp-origin": "root", "x-byq-acp-observation-id": peer_tool["mcp_request_id"],
        }
        shared = client.post("/v1/agent/data-demands", headers=peer_headers, json=arguments)
        assert shared.status_code == 202, shared.json()
        peer_demand = shared.json()["demand"]["demand_id"]
        assert peer_demand != demand
        _settle_tool(main.agent_store, peer, peer_identity, peer_tool)
        peer_path = f"/v1/data-center/conversations/{peer_chat['conversation_id']}/research-preparations/{peer_demand}"
        assert client.post(f"{path}/stop-continuation", headers=peer).status_code in {403, 404}
        cancelled = client.post(f"{peer_path}/stop-continuation", headers=peer)
        assert cancelled.json()["auto_continuation"]["status"] == "cancelled"
        assert client.get(path, headers=context).json()["auto_continuation"]["status"] == "waiting"
    if action == "resume_index_operator_stop":
        auto = main.market_automation_store
        repair = auto.claim_data_repair()
        assert auto.stop_research_sync(repair["request_id"], {"attempt": repair["attempt"], "reason": "容量限制"},
                                       actor="operator") == {"status": "stopping"}
        auto.complete_data_repair(repair["request_id"], expected_generation=repair["repair_generation"])
        readiness.state = "ready"
        stopped = client.get(path, headers=context).json()
        assert stopped["auto_continuation"]["status"] == "cancelled"
        assert "运维已停止" in stopped["error"] and "retry_token" not in stopped
        return
    if action == "stop":
        stopped = client.post(f"{path}/stop-continuation", headers=context)
        assert stopped.status_code == 200
        assert stopped.json()["auto_continuation"]["status"] == "cancelled"
        main.agent_store._execute("""UPDATE agent_runtime_turns SET authority_status='authority_revoked_unconfirmed'
            WHERE root_run_id=:root""", {"root": root})
        assert client.post(delivery_path, headers=delivery_headers).json() == {
            "status": "waiting", "background_pending": False,
        }
        return

    boot = context["x-byq-runtime-boot-id"]
    trusted = {"owner_principal": "research-user", "workspace_id": context["x-byq-workspace-id"],
               "session_id": session_id, "trace_id": context["x-byq-trace-id"]}
    private = {"authorization": "Bearer synthetic-runtime-authority"}
    base = f"/internal/research-data-continuation/{conversation['conversation_id']}"
    assert client.post(f"{base}/peek", headers=private, json=trusted).json() == {"continuation": None}
    _settle_tool(main.agent_store, context, identity, ingress)
    if action.startswith("grouped_"):
        sibling_args = dict(arguments, start_date="2024-11-17", idempotency_key="sibling-range")
        sibling = _observe_tool(main.agent_store, context, identity, "byq_data_demand_create", sibling_args)
        response = client.post("/v1/agent/data-demands", json=sibling_args, headers={
            **headers, "x-byq-acp-observation-id": sibling["mcp_request_id"],
        })
        assert response.status_code == 202, response.json()
        second_id = response.json()["demand"]["demand_id"]
        _settle_tool(main.agent_store, context, identity, sibling)
    if action == "unknown_tool":
        other = _observe_tool(main.agent_store, context, identity, "byq_data_demand_create",
                              {**arguments, "idempotency_key": "unresolved-request"})
        _settle_tool(main.agent_store, context, identity, other, outcome="unknown")
        assert client.get(path, headers=context).json()["auto_continuation"] == {"status": "waiting"}
        auto = main.market_automation_store
        repair = auto.claim_data_repair()
        readiness.state = "ready"
        auto.complete_data_repair(repair["request_id"], expected_generation=repair["repair_generation"])
        main.data_demand_store.settle_conversation_preparations(readiness_store=readiness, automation_store=auto)
        assert client.get(path, headers=context).json()["auto_continuation"] == {
            "status": "waiting", "wait_reason": "tool_outcome_unknown",
        }
        assert client.post(f"{base}/peek", headers=private, json=trusted).json() == {"continuation": None}
        stopped = client.post(f"{path}/stop-continuation", headers=context)
        assert stopped.json()["auto_continuation"] == {"status": "cancelled"}
        return
    cursor, cursor_sha256, _ = _independent_cursor_digest(main.agent_store, root)
    main.agent_store._execute(
        """UPDATE agent_runtime_turns SET status='completed',authority_status='closed',terminal_sequence=8,
            terminal_event_sha256=:sha,terminal_unknown_claim_count=0,terminal_acp_ingress_sequence=:sequence,
            terminal_acp_ingress_sha256=:cursor_sha256 WHERE root_run_id=:root""",
        {"root": root, "sha": "1" * 64, "sequence": cursor, "cursor_sha256": cursor_sha256},
    )
    assert client.post(f"{base}/peek", headers=private, json=trusted).json() == {"continuation": None}
    auto = main.market_automation_store
    repair = auto.claim_data_repair()
    assert repair is not None
    readiness.state = "ready"
    auto.complete_data_repair(repair["request_id"], expected_generation=repair["repair_generation"])
    main.data_demand_store.settle_conversation_preparations(readiness_store=readiness, automation_store=auto)
    if action.startswith("grouped_"):
        # The second demand finishes first. Do not block it on the earlier one.
        main.agent_store._execute("""UPDATE data_demands SET status=:status WHERE demand_id=:id""",
                                  {"status": "syncing" if action == "grouped_resume" else "failed", "id": demand})
        main.agent_store._execute("""UPDATE data_demands SET status='ready',completed_at=now()-interval '3 minutes'
            WHERE demand_id=:id""", {"id": second_id})
        store = main.research_data_continuation_store
        assert store.status_for_demand(second_id, trusted) == {
            "status": "waiting", "wait_reason": "continuation_delayed"}
    if action == "disable_auto_continue":
        from packages.contracts.agent_execution_options import default_agent_execution_options

        user = main.user_store._fetch_one("SELECT user_id FROM users WHERE username='research-user'")
        main.user_store.update_agent_execution_options(user["user_id"], {
            "schema_version": "agent-execution-options.v1",
            "expected_revision": 0,
            "options": {**default_agent_execution_options(), "auto_continue": False},
        })
        assert client.post(f"{base}/peek", headers=private, json=trusted).json() == {"continuation": None}
        assert client.get(path, headers=context).json()["auto_continuation"]["status"] == "cancelled"
        return

    # Simulate a long-lived durable conversation, then reopen its stores under
    # a new authority. The historical root is already closed and remains so.
    if action.startswith("late_"):
        from app.research_data_continuation import ResearchDataContinuationStore

        main.agent_store._execute("""UPDATE product_conversation_messages
            SET created_at=now()-interval '180 days' WHERE conversation_id=:id""",
            {"id": conversation["conversation_id"]})
        main.agent_store._execute("""UPDATE research_data_continuations
            SET created_at=now()-interval '179 days' WHERE conversation_id=:id""",
            {"id": conversation["conversation_id"]})
        boot = main.agent_store.rotate_runtime_authority(uuid4().hex)["boot_id"]
        context["x-byq-runtime-boot-id"] = boot
        reopened = ResearchDataContinuationStore()
        reopened_catalog = ConversationCatalogStore()
        try:
            assert reopened_catalog.messages("research-user", conversation["conversation_id"])[0]["content"] == "研究招商银行日线"
            if action == "late_before_peek":
                reopened_catalog.append_user_message("research-user", conversation["conversation_id"], "改查另一只股票")
            for _ in range(2):
                candidate = reopened.peek(conversation["conversation_id"], trusted, readiness)
                if action == "late_before_peek":
                    assert candidate is None
                else:
                    assert candidate["source_root_id"] == root
            if action == "late_before_peek":
                result = client.get(path, headers=context)
                assert result.status_code == 200 and result.json().get("auto_continuation", {}).get("status") == "cancelled", result.json()
                return
            if action == "late_before_claim":
                reopened_catalog.append_user_message("research-user", conversation["conversation_id"], "改查另一只股票")
                for _ in range(2):
                    assert reopened.claim(conversation["conversation_id"], candidate["continuation_id"],
                                          trusted, readiness, boot_id=boot) is None
                result = client.get(path, headers=context)
                assert result.status_code == 200 and result.json().get("auto_continuation", {}).get("status") == "cancelled", result.json()
                return
        finally:
            reopened.close()
            reopened_catalog.close()

    ready = client.post(f"{base}/peek", headers=private, json=trusted)
    assert ready.status_code == 200, ready.json()
    offer = ready.json()["continuation"]
    assert offer["ready_input_sha256"] == "d" * 64
    continuation = offer["continuation_id"]
    payload = {**trusted, "continuation_id": continuation, "boot_id": boot}
    if action == "resume":
        # A second foreground conversation must not burn a one-shot claim.
        other = uuid4().hex
        main.agent_store._execute("""INSERT INTO agent_runtime_turns
            (root_run_id,owner_principal,workspace_id,session_id,trace_id,status,authority_status,authority_boot_id,created_at,updated_at)
            SELECT :other,owner_principal,workspace_id,'other-session','other-trace','active','active',:boot,now(),now()
            FROM agent_runtime_turns WHERE root_run_id=:root""", {"other": other, "boot": boot, "root": root})
        assert client.post(f"{base}/claim", headers=private, json=payload).json() == {"continuation": None}
        main.agent_store._execute("DELETE FROM agent_runtime_turns WHERE root_run_id=:other", {"other": other})
    claimed = client.post(f"{base}/claim", headers=private, json=payload).json()["continuation"]
    assert claimed["continuation_id"] == continuation
    if action.startswith("grouped_"):
        assert claimed["demand_id"] == second_id
        assert "同一问题共2组" in claimed["instruction"]
        assert ("待复核1组" if action == "grouped_resume" else "不可用1组") in claimed["instruction"]
        assert "predecessor_root_id" not in claimed
        if action == "grouped_resume":
            main.agent_store._execute("UPDATE data_demands SET status='ready' WHERE demand_id=:id", {"id": demand})
        assert store.peek(conversation["conversation_id"], trusted, readiness) is None
    argument_blocks = re.findall(r"\{[^{}]+\}", claimed["instruction"])
    assert json.loads(argument_blocks[0]) == {
        "role_id": "quant_orchestrator", "idempotency_key": continuation,
    }
    assert client.post(f"{base}/claim", headers=private, json=payload).json() == {"continuation": None}

    new_root = uuid4().hex
    binding = {**trusted, "root_run_id": new_root, "boot_id": boot,
               "content_sha256": claimed["content_sha256"]}
    bind_path = f"/internal/research-data-continuation/{continuation}/bind"
    if action == "late_before_bind":
        catalog.append_user_message("research-user", conversation["conversation_id"], "改查另一只股票")
        for _ in range(2):
            denied = client.post(bind_path, headers=private, json=binding)
            assert denied.status_code == 409, denied.json()
        assert client.get(path, headers=context).json()["auto_continuation"]["status"] == "cancelled"
        assert main.agent_store._fetch_one("SELECT root_run_id FROM agent_runtime_turns WHERE root_run_id=:root",
                                          {"root": new_root}) is None
        assert client.post(f"{base}/claim", headers=private, json=payload).json() == {"continuation": None}
        return
    bound = client.post(bind_path, headers=private, json=binding)
    assert bound.status_code == 200, bound.json()
    assert bound.json() == {"continuation_id": continuation, "root_run_id": new_root}
    if action.startswith("late_"):
        # Missing root registration after Gateway loss permits observing only
        # the live boot. Once closed, answer delivery owns late persistence.
        assert client.post(f"{base}/peek", headers=private, json=trusted).json() == {
            "continuation": None, "observe_boot": boot}
    assert main.agent_store._fetch_one("SELECT root_run_id FROM agent_runtime_turns WHERE root_run_id=:root",
                                      {"root": new_root}) is None

    from app.agent_research import AgentUnauthorized
    _, new_identity = _open_root(main.agent_store, context, "research-continuation-run", str(uuid4()),
                                 sequence=10, root_run_id=new_root)
    _bind(main.agent_store, context, new_identity)
    with pytest.raises(AgentUnauthorized):
        _observe_tool(main.agent_store, context, new_identity, "byq_data_demand_create", arguments)
    if index_history:
        _, read_block = argument_blocks
        read_args = json.loads(read_block)
        if valuation:
            assert read_args["fields"] == ["pb", "pe_ttm"]
            assert "分位" in claimed["instruction"]
            with pytest.raises(AgentUnauthorized):
                _observe_tool(main.agent_store, context, new_identity, "byq_market_index_daily",
                              {**read_args, "fields": ["pe"]})
            with pytest.raises(AgentUnauthorized):
                _observe_tool(main.agent_store, context, new_identity, "byq_market_index_daily",
                              {key: value for key, value in read_args.items() if key != "fields"})
            def rolled_window(*_args):
                raise ValueError("the original start date has passed the foreground window")

            monkeypatch.setattr(main, "_require_recent_index_valuation", rolled_window)
        read = _observe_tool(main.agent_store, context, new_identity, "byq_market_index_daily", read_args)
        read_headers = {**headers, "x-byq-root-run-id": new_root, "x-byq-acp-observation-id": read["mcp_request_id"]}
        mismatched = client.post("/v1/data/research/index-daily", headers=read_headers,
                                 json={**read_args, "data_version": "a" * 64})
        assert mismatched.status_code == 409
        response = client.post("/v1/data/research/index-daily", headers=read_headers, json=read_args)
        assert response.status_code == 200, response.json()
        assert response.json()["state"] == ("version_changed" if action == "resume_index_stale" else "ready")
    else:
        read = _observe_tool(main.agent_store, context, new_identity, "byq_market_daily",
                             {"ts_code": "600036.SH", "trade_date": "20241118"})
    version_read = "d" * 64 if index_history and action not in {"resume_index_stale", "resume_index_delivery_lost"} else None
    _settle_tool(main.agent_store, context, new_identity, read, index_data_version=version_read)
    main.agent_store._execute(
        """UPDATE agent_runtime_turns SET status='completed',authority_status='closed',terminal_sequence=14,
            terminal_event_sha256=:sha,terminal_unknown_claim_count=0,terminal_acp_ingress_sequence=:sequence
            WHERE root_run_id=:root""",
        {"root": new_root, "sha": "2" * 64, "sequence": read["sequence"]},
    )
    if action in {"resume_index_stale", "resume_index_delivery_lost"}:
        catalog.append_assistant_message("research-user", conversation["conversation_id"], "指数数据待复核。", 12)
        assert client.get(path, headers=context).json()["auto_continuation"]["status"] == "failed"
        return
    if action.startswith("late_"):
        assert client.get(path, headers=context).json()["auto_continuation"]["status"] == "bound"
        if action in {"late_after_bound", "late_after_new_answer"}:
            newer = catalog.append_user_message("research-user", conversation["conversation_id"], "改查另一只股票")
            # The old bound root may finish, but its receipt remains attached to
            # that root. A second notification cannot dispatch another root.
            assert newer["sequence"] == 2
        assert client.post(f"{base}/claim", headers=private, json=payload).json() == {"continuation": None}
        assert client.post(f"{base}/peek", headers=private, json=trusted).json() == {"continuation": None}
    if action.startswith("grouped_"):
        assert store.peek(conversation["conversation_id"], trusted, readiness) is None
        catalog.append_assistant_message("research-user", conversation["conversation_id"], "已复查首组。", 12)
        next_offer = store.peek(conversation["conversation_id"], trusted, readiness)
        if action == "grouped_failure":
            assert next_offer is None
            return
        assert next_offer["source_root_id"] == root and next_offer["predecessor_root_id"] == new_root
        assert next_offer["demand_id"] == demand
        with monkeypatch.context() as changed:
            changed.setattr(store, "_assess_ready", lambda *args, **kwargs: "c" * 64)
            assert store.claim(conversation["conversation_id"], next_offer["continuation_id"], trusted,
                               readiness, boot_id=boot) is None
            assert store.peek(conversation["conversation_id"], trusted, readiness) is None
        assert store.peek(conversation["conversation_id"], trusted, readiness) == next_offer
        second = store.claim(conversation["conversation_id"], next_offer["continuation_id"], trusted,
                             readiness, boot_id=boot)
        assert second["predecessor_root_id"] == new_root
        assert "已核验回答1组" in second["instruction"] and "综合" in second["instruction"]
        assert store.claim(conversation["conversation_id"], next_offer["continuation_id"], trusted,
                           readiness, boot_id=boot) is None
        return
    assert client.get(path, headers=context).json()["auto_continuation"]["status"] == "bound"
    if action == "late_after_new_answer":
        newer_root, newer_identity = _open_root(main.agent_store, context, "new-user-question", str(uuid4()),
                                                sequence=20)
        _bind(main.agent_store, context, newer_identity)
        main.agent_store._execute("""UPDATE agent_runtime_turns SET status='completed',authority_status='closed',
            terminal_sequence=25,terminal_event_sha256=:sha,terminal_unknown_claim_count=0
            WHERE root_run_id=:root""", {"root": newer_root, "sha": "3" * 64})
        catalog.append_assistant_message("research-user", conversation["conversation_id"], "新问题的回答。", 22)
    catalog.append_assistant_message("research-user", conversation["conversation_id"], "已复查行情。", 12)
    assert client.get(path, headers=context).json()["auto_continuation"]["status"] == "succeeded"
    if action.startswith("late_"):
        for _ in range(2):
            assert client.get(path, headers=context).json()["auto_continuation"]["status"] == "succeeded"
            assert client.post(f"{base}/claim", headers=private, json=payload).json() == {"continuation": None}
        messages = catalog.messages("research-user", conversation["conversation_id"])
        if action in {"late_after_bound", "late_after_new_answer"}:
            assert messages[-1]["reply_to_message_id"] == messages[0]["message_id"]
            assert catalog.get("research-user", conversation["conversation_id"])["last_message_preview"] == (
                "新问题的回答。" if action == "late_after_new_answer" else "改查另一只股票")
        expected = ["研究招商银行日线"]
        if action in {"late_after_bound", "late_after_new_answer"}:
            expected.append("改查另一只股票")
        if action == "late_after_new_answer":
            expected.append("新问题的回答。")
        expected.append("已复查行情。")
        assert [m["content"] for m in messages] == expected
        row = main.agent_store._fetch_one("""SELECT dispatch_root_id,dispatch_boot_id,status
            FROM research_data_continuations WHERE continuation_id=:id""", {"id": continuation})
        assert row == {"dispatch_root_id": new_root, "dispatch_boot_id": boot, "status": "succeeded"}
    if action == "resume_index_after_pause":
        assert client.get(peer_path, headers=peer).json()["auto_continuation"]["status"] == "cancelled"
        assert auto.claim_data_repair() is None


@pytest.mark.parametrize(("kind", "symbol"), [
    ("fund_nav_research", "015915.OF"), ("etf_price_share_research", "512480.SH"),
])
@pytest.mark.parametrize("refusal_outcome", ["settled", "unknown"])
def test_oversized_fund_window_has_no_job_and_requires_settlement_before_correction(
    monkeypatch, kind, symbol, refusal_outcome,
):
    from uuid import uuid4

    from tests.test_acp_domain_call_proof import _bind, _observe_tool, _open_root, _settle_tool
    from tests.test_fund_research import _Provider
    from tests.workspace_helpers import trusted_product_agent_context

    monkeypatch.setattr(main, "MCP_BACKEND_PROOF_TOKEN", "synthetic-fund-proof")
    context = trusted_product_agent_context(
        "fund-user", actor="byq-product-agent-session-fund", session_id="session-fund",
        trace_id="trace-fund", dsh_run_id="generation-fund",
    )
    catalog = ConversationCatalogStore()
    try:
        conversation = catalog.create("fund-user", "session-fund", "trace-fund")
        catalog.append_user_message("fund-user", conversation["conversation_id"], "研究基金")
    finally:
        catalog.close()
    root, identity = _open_root(main.agent_store, context, "fund-window", str(uuid4()))
    _bind(main.agent_store, context, identity)
    main.market_automation_store.refresh_calendar(
        _Provider(), start_date="20261016", end_date="20261214", only_missing=True,
    )
    client = TestClient(main.app)

    requirement = main.fund_preparation_requirement({
        "scope_kind": kind, "start_date": "20261016", "end_date": "20261214",
    })
    cold = main.fund_research_store.read(
        requirement, calendar=main.industry_market_data_store,
        as_of_date="20261214" if kind == "fund_nav_research" else None,
    )
    assert cold == {"state": "fund_too_many_sessions", "data_version": None,
                    "verified_sessions": 42, "max_sessions": 40}

    def submit(start):
        args = {"purpose": "research", "scope_kind": "capability", "capability_id": kind,
                "symbols": [symbol], "start_date": start, "end_date": "2026-12-14",
                "idempotency_key": "fund-window-" + start}
        ingress = _observe_tool(main.agent_store, context, identity, "byq_data_demand_create", args)
        response = client.post("/v1/agent/data-demands", json=args, headers={
            **context, "authorization": "Bearer synthetic-fund-proof", "x-byq-root-run-id": root,
            "x-byq-acp-origin": "root", "x-byq-acp-depth": "0",
            "x-byq-acp-native-root-session-id": identity["native_root_session_id"],
            "x-byq-acp-native-agent-session-id": identity["native_agent_session_id"],
            "x-byq-acp-native-parent-session-id": "",
            "x-byq-acp-observation-id": ingress["mcp_request_id"],
        })
        assert response.status_code == 202, response.text
        _settle_tool(main.agent_store, context, identity, ingress,
                     outcome=refusal_outcome if start == "2026-10-16" else "settled")
        return response.json()

    rejected = submit("2026-10-16")  # 60 calendar days, 42 verified sessions.
    assert rejected["preparation"]["status"] == "fund_too_many_sessions"
    assert rejected["preparation"]["request_id"] is None
    assert rejected["preparation"]["scope"]["start_date"] == "20261016"
    assert main.market_automation_store.claim_data_repair() is None
    from app.fund_demand_refusal import verify_fund_demand_refusals
    with main.agent_store._transaction() as connection:
        proof = verify_fund_demand_refusals(connection, root)
        assert proof["count"] == 1
        assert len(proof["receipts_sha256"]) == 64
        from app.db import fetch_one
        from app.fund_demand_refusal import _validate_marker, require_no_fund_refusal
        from app.agent_research import AgentConflict
        row = fetch_one(connection, """SELECT * FROM agent_acp_tool_ingress_observations
            WHERE root_run_id=:root AND tool_name='byq_data_demand_create'""", {"root": root})
        marker = row["settlement_json"]["fund_demand_refusal_marker"]
        with pytest.raises(AgentConflict, match="does not match ingress"):
            _validate_marker(row, {**marker, "verified_sessions": 41})
        from app.data_demand import DataDemandConflict
        with pytest.raises(DataDemandConflict, match="already rejected"):
            require_no_fund_refusal(connection, row["mcp_request_id"])
    if refusal_outcome == "unknown":
        # The refusal proves no job was created, but cannot settle the ingress.
        with pytest.raises(AgentConflict, match="unresolved ACP data demand"):
            submit("2026-10-20")
        assert main.market_automation_store.claim_data_repair() is None
        with main.agent_store._transaction() as connection:
            assert verify_fund_demand_refusals(connection, root) == proof
        return
    accepted = submit("2026-10-20")  # Exactly 40 sessions.
    assert accepted["auto_continuation"]["status"] == "waiting"
    assert main.market_automation_store.claim_data_repair() is not None
    with main.agent_store._transaction() as connection:
        with pytest.raises(AgentConflict, match="refusal marker"):
            verify_fund_demand_refusals(connection, root)
    main.agent_store.close_runtime_root(root, boot_id=context["x-byq-runtime-boot-id"],
                                        sequence=8, outcome="completed", event_sha256="1" * 64)
