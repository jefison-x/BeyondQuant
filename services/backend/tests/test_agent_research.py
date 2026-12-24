from __future__ import annotations

import os

import pytest

from app.agent_research import (
    AgentForbidden,
    AgentResearchStore,
    ROLE_BY_ID,
    role_catalog,
)




pytestmark = pytest.mark.skipif(
    not os.environ.get("BYQ_DATABASE_URL"),
    reason="BYQ_DATABASE_URL is not set",
)

def start(store: AgentResearchStore, **overrides: object) -> dict[str, object]:
    payload = {
        "owner_principal": "alice",
        "actor_principal": "alice",
        "role_id": "quant_orchestrator",
        "trace_id": "trace-agent-1",
        "session_id": "session-agent-1",
        "dsh_run_id": "dsh-run-agent-1",
        "idempotency_key": "agent-run-1",
    }
    payload.update(overrides)
    return store.start_run(payload)


def test_role_catalog_is_versioned_and_has_explicit_least_privilege() -> None:
    roles = role_catalog()
    assert {role["role_id"] for role in roles} == {
        "quant_orchestrator",
        "market_researcher",
        "factor_researcher",
        "strategy_researcher",
        "backtest_analyst",
        "ml_researcher",
    }
    strategy_tools = set(ROLE_BY_ID["strategy_researcher"].allowed_tools)
    assert "byq_strategy_validate" in strategy_tools
    assert "byq_strategy_approve" not in strategy_tools
    assert "byq_backtest_run" not in strategy_tools
    orchestrator = ROLE_BY_ID["quant_orchestrator"]
    assert orchestrator.version == "2.5.0"
    assert "byq_feedback_preview" in orchestrator.allowed_tools
    assert "byq_feedback_submit" in orchestrator.allowed_tools
    assert "byq_feedback_submit" in orchestrator.approval_required_actions
    assert "byq_strategy_approve" in orchestrator.approval_required_actions
    assert "byq_backtest_task_cancel" in orchestrator.approval_required_actions
    assert "ml_researcher" in orchestrator.delegate_to
    orchestrator_tools = set(orchestrator.allowed_tools)
    assert {"byq_pool_list", "byq_pool_get", "byq_pool_create"} <= orchestrator_tools
    index_tools = {"byq_index_pool_catalog", "byq_index_pool_create", "byq_index_pool_status"}
    assert index_tools <= orchestrator_tools
    for role_id, role in ROLE_BY_ID.items():
        if role_id != "quant_orchestrator":
            assert not index_tools.intersection(role.allowed_tools)
    assert {"byq_market_valuation", "byq_market_fundamentals"} <= orchestrator_tools
    assert "byq_market_session_context" in orchestrator_tools
    assert "byq_market_data_capabilities" in orchestrator_tools
    assert {"byq_data_demand_create", "byq_data_demand_get", "byq_data_demand_cancel"} <= orchestrator_tools
    task_tools = {
        "byq_backtest_task_prepare", "byq_backtest_task_create", "byq_backtest_task_get",
        "byq_backtest_task_execute", "byq_backtest_task_cancel",
    }
    assert task_tools <= orchestrator_tools
    assert "byq_backtest_analysis_get" in orchestrator_tools
    optimization_tools = {"byq_optimization_submit", "byq_optimization_get", "byq_optimization_cancel"}
    assert optimization_tools <= orchestrator_tools
    assert "byq_factor_job_cancel" in orchestrator_tools
    assert not {"byq_backtest_submit", "byq_backtest_run", "byq_backtest_cancel"} & orchestrator_tools
    assert not {
        "byq_pool_snapshot_create",
        "byq_pool_lifecycle_update",
        "byq_pool_delete",
    } & orchestrator_tools
    market_tools = set(ROLE_BY_ID["market_researcher"].allowed_tools)
    assert {"byq_market_valuation", "byq_market_fundamentals"} <= market_tools
    assert "byq_market_session_context" in market_tools
    assert "byq_market_data_capabilities" in market_tools
    assert not {"byq_pool_list", "byq_pool_get", "byq_pool_create"} & market_tools
    assert ROLE_BY_ID["market_researcher"].version == "1.4.0"
    assert "byq_web_evidence_create" in orchestrator_tools
    assert "byq_web_evidence_create" in market_tools
    assert all(
        "byq_web_evidence_create" not in ROLE_BY_ID[role].allowed_tools
        for role in ("factor_researcher", "strategy_researcher", "backtest_analyst", "ml_researcher")
    )
    assert ROLE_BY_ID["strategy_researcher"].version == "1.2.0"
    assert ROLE_BY_ID["backtest_analyst"].version == "1.4.0"
    backtest_tools = set(ROLE_BY_ID["backtest_analyst"].allowed_tools)
    assert task_tools <= backtest_tools
    assert optimization_tools <= backtest_tools
    assert all(not optimization_tools.intersection(ROLE_BY_ID[role].allowed_tools)
               for role in ("market_researcher", "factor_researcher", "strategy_researcher", "ml_researcher"))
    assert "byq_backtest_analysis_get" in backtest_tools
    factor_tools = set(ROLE_BY_ID["factor_researcher"].allowed_tools)
    assert {"byq_factor_compute", "byq_factor_job_get", "byq_factor_job_cancel"} <= factor_tools
    assert ROLE_BY_ID["factor_researcher"].version == "1.1.0"
    assert "byq_research_task_create" in strategy_tools
    assert "byq_research_transition" not in strategy_tools
    assert "byq_pool_create" not in strategy_tools
    ml_tools = set(ROLE_BY_ID["ml_researcher"].allowed_tools)
    assert {
        "byq_ml_capabilities", "byq_ml_workspace_get", "byq_ml_strategy_create",
        "byq_ml_training_create", "byq_ml_training_get", "byq_ml_training_cancel",
    } <= ml_tools
    assert not {
        "byq_strategy_approve",
        "byq_backtest_task_prepare", "byq_backtest_task_create", "byq_artifact_create",
    } & ml_tools
    assert "byq_ml_strategy_approve" in ml_tools
    assert ROLE_BY_ID["ml_researcher"].approval_required_actions == (
        "byq_ml_strategy_approve", "byq_ml_training_create", "byq_ml_training_cancel", "byq_ml_prediction_create",
        "byq_backtest_task_cancel",
    )
    assert {"byq_agent_approval_get", "byq_agent_approval_request"} <= ml_tools
    assert "byq_agent_approval_decide" not in ml_tools
    assert ROLE_BY_ID["ml_researcher"].version == "1.5.0"
    assert {
        "byq_ml_prediction_create", "byq_ml_prediction_get", "byq_backtest_task_get",
        "byq_backtest_task_execute", "byq_backtest_task_cancel",
    } <= ml_tools


def test_old_run_does_not_gain_versioned_tools_after_role_upgrade() -> None:
    store = AgentResearchStore()
    try:
        run = start(store)
        assert store.authorize({"run_id": run["run_id"], "action": "byq_backtest_analysis_get"})["authorized"]
        store._execute("UPDATE agent_runs SET role_version='2.4.0' WHERE run_id=:id", {"id": run["run_id"]})
        with pytest.raises(AgentForbidden):
            store.authorize({"run_id": run["run_id"], "action": "byq_backtest_analysis_get"})
        assert store.authorize({"run_id": run["run_id"], "action": "byq_index_pool_create"})["authorized"]
        store._execute("UPDATE agent_runs SET role_version='2.1.0' WHERE run_id=:id", {"id": run["run_id"]})
        assert store.authorize({"run_id": run["run_id"], "action": "byq_index_pool_create"})["authorized"]
        for tool in ("byq_optimization_submit", "byq_optimization_get", "byq_optimization_cancel"):
            with pytest.raises(AgentForbidden):
                store.authorize({"run_id": run["run_id"], "action": tool})
        store._execute("UPDATE agent_runs SET role_version='2.0.0' WHERE run_id=:id", {"id": run["run_id"]})
        with pytest.raises(AgentForbidden):
            store.authorize({"run_id": run["run_id"], "action": "byq_index_pool_create"})
        with pytest.raises(AgentForbidden):
            store.authorize({"run_id": run["run_id"], "action": "byq_factor_job_cancel"})
        with pytest.raises(AgentForbidden):
            store.authorize({"run_id": run["run_id"], "action": "byq_data_demand_cancel"})
        analyst = start(store, role_id="backtest_analyst", idempotency_key="agent-run-analyst")
        assert store.authorize({"run_id": analyst["run_id"], "action": "byq_optimization_get"})["authorized"]
        store._execute("UPDATE agent_runs SET role_version='1.2.0' WHERE run_id=:id", {"id": analyst["run_id"]})
        with pytest.raises(AgentForbidden):
            store.authorize({"run_id": analyst["run_id"], "action": "byq_optimization_get"})
        ml = start(store, role_id="ml_researcher", idempotency_key="agent-run-ml-training")
        assert store.authorize({"run_id": ml["run_id"], "action": "byq_ml_training_create"})["decision"] == "approval_required"
        store._execute("UPDATE agent_runs SET role_version='1.3.0' WHERE run_id=:id", {"id": ml["run_id"]})
        with pytest.raises(AgentForbidden):
            store.authorize({"run_id": ml["run_id"], "action": "byq_ml_training_create"})
        with pytest.raises(AgentForbidden):
            store.create_approval({
                "run_id": ml["run_id"], "action": "byq_ml_training_create",
                "reason": "old role must not request a new grant",
                "resource_type": "ml_training_submission", "resource_id": "mlwatch_" + "a" * 32,
                "idempotency_key": "old-ml-training-grant",
            })
    finally:
        store.close()


@pytest.mark.parametrize(("role_id", "old_version", "actions"), [
    ("quant_orchestrator", "2.3.0", ("byq_backtest_task_create", "byq_backtest_task_execute")),
    ("backtest_analyst", "1.3.0", ("byq_backtest_task_create", "byq_backtest_task_execute")),
    ("ml_researcher", "1.2.0", ("byq_backtest_task_execute",)),
])
def test_backtest_auto_requires_current_role_version(role_id, old_version, actions) -> None:
    store = AgentResearchStore()
    try:
        run = start(store, role_id=role_id, idempotency_key=f"backtest-auto-{role_id}")
        assert run["role_version"] == ROLE_BY_ID[role_id].version
        for action in actions:
            current = store.authorize({"run_id": run["run_id"], "action": action})
            assert current["authorized"] is True
            assert current["approval_level"] == "AUTO"
        store._execute("UPDATE agent_runs SET role_version=:old WHERE run_id=:id",
                       {"old": old_version, "id": run["run_id"]})
        for action in actions:
            with pytest.raises(AgentForbidden, match="not authorized"):
                store.authorize({"run_id": run["run_id"], "action": action})
    finally:
        store.close()


def test_factor_job_cancel_is_available_only_to_current_factor_role_versions() -> None:
    store = AgentResearchStore()
    try:
        orchestrator = start(store, idempotency_key="factor-cancel-orchestrator")
        assert store.authorize({"run_id": orchestrator["run_id"],
            "action": "byq_factor_job_cancel"})["authorized"]
        assert store.authorize({"run_id": orchestrator["run_id"],
            "action": "byq_data_demand_cancel"})["authorized"]
        store._execute("UPDATE agent_runs SET role_version='2.2.0' WHERE run_id=:id",
            {"id": orchestrator["run_id"]})
        with pytest.raises(AgentForbidden):
            store.authorize({"run_id": orchestrator["run_id"],
                "action": "byq_factor_job_cancel"})
        with pytest.raises(AgentForbidden):
            store.authorize({"run_id": orchestrator["run_id"],
                "action": "byq_data_demand_cancel"})

        factor = start(store, role_id="factor_researcher", parent_run_id=orchestrator["run_id"],
            idempotency_key="factor-cancel-specialist")
        assert store.authorize({"run_id": factor["run_id"],
            "action": "byq_factor_job_cancel"})["authorized"]
        store._execute("UPDATE agent_runs SET role_version='1.0.0' WHERE run_id=:id",
            {"id": factor["run_id"]})
        with pytest.raises(AgentForbidden):
            store.authorize({"run_id": factor["run_id"],
                "action": "byq_factor_job_cancel"})
    finally:
        store.close()


def test_pool_creation_is_orchestrator_only_and_not_approval_gated() -> None:
    store = AgentResearchStore()
    orchestrator = start(store)
    allowed = store.authorize(
        {"run_id": orchestrator["run_id"], "action": "byq_pool_create"}
    )
    assert allowed["decision"] == "allowed"

    market = start(
        store,
        role_id="market_researcher",
        parent_run_id=orchestrator["run_id"],
        idempotency_key="agent-run-market-pool-boundary",
    )
    with pytest.raises(AgentForbidden, match="not authorized"):
        store.authorize({"run_id": market["run_id"], "action": "byq_pool_create"})
    store.close()


def test_web_evidence_promotion_is_market_only_and_not_inherited() -> None:
    store = AgentResearchStore()
    orchestrator = start(store, idempotency_key="agent-run-web-root")
    market = start(
        store,
        role_id="market_researcher",
        parent_run_id=orchestrator["run_id"],
        idempotency_key="agent-run-web-market",
    )
    allowed = store.authorize(
        {"run_id": market["run_id"], "action": "byq_web_evidence_create"}
    )
    assert allowed["decision"] == "allowed"

    for role_id in ("factor_researcher", "strategy_researcher", "backtest_analyst", "ml_researcher"):
        child = start(
            store,
            role_id=role_id,
            parent_run_id=orchestrator["run_id"],
            idempotency_key=f"agent-run-web-{role_id}",
        )
        with pytest.raises(AgentForbidden, match="not authorized"):
            store.authorize(
                {"run_id": child["run_id"], "action": "byq_web_evidence_create"}
            )
    store.close()


def test_runs_are_owner_scoped_idempotent_and_delegation_is_allowlisted(tmp_path) -> None:
    store = AgentResearchStore()
    parent = start(store)
    same = start(store)
    assert same["run_id"] == parent["run_id"]

    child = start(
        store,
        role_id="market_researcher",
        parent_run_id=parent["run_id"],
        idempotency_key="agent-run-child-1",
    )
    assert child["role_id"] == "market_researcher"

    with pytest.raises(AgentForbidden):
        start(
            store,
            role_id="backtest_analyst",
            parent_run_id=child["run_id"],
            idempotency_key="agent-run-child-2",
        )
    store.close()


def test_delegation_rejects_another_session_generation_actor_or_terminal_parent() -> None:
    store = AgentResearchStore()
    try:
        parent = start(store)
        for index, override in enumerate(({"session_id": "session-other"},
                                          {"dsh_run_id": "generation-other"},
                                          {"actor_principal": "another-actor"})):
            with pytest.raises(AgentForbidden, match="runtime context"):
                start(store, role_id="market_researcher", parent_run_id=parent["run_id"],
                      idempotency_key=f"stale-child-{index}", **override)
        store._execute("UPDATE agent_runs SET status='cancelled' WHERE run_id=:id", {"id": parent["run_id"]})
        with pytest.raises(AgentForbidden, match="runtime context"):
            start(store, role_id="market_researcher", parent_run_id=parent["run_id"], idempotency_key="terminal-child")
    finally:
        store.close()


def test_approval_continuation_claim_fences_late_ack_across_restart() -> None:
    store = AgentResearchStore()
    run = start(store)
    approval = store.create_approval({"run_id": run["run_id"], "action": "byq_backtest_task_cancel",
        "reason": "Synthetic", "resource_type": "backtest_task", "resource_id": "backtesttask_1", "idempotency_key": "fenced-approval"})
    store.decide_approval({"approval_id": approval["approval_id"], "decision": "approved"},
                          trusted_owner="alice", trusted_actor="human-reviewer")
    first = store.set_continuation_status(approval["approval_id"], "submitting", trusted_owner="alice")
    assert first["continuation_attempt"] == 1
    store.set_continuation_status(approval["approval_id"], "failed", trusted_owner="alice", expected_attempt=1)
    store.close()
    restarted = AgentResearchStore()
    try:
        second = restarted.set_continuation_status(approval["approval_id"], "submitting", trusted_owner="alice")
        assert second["continuation_attempt"] == 2 and second["continuation_changed"]
        restarted._execute("UPDATE agent_approvals SET updated_at=now()-interval '31 seconds' WHERE approval_id=:id", {"id": approval["approval_id"]})
        expired = restarted.set_continuation_status(approval["approval_id"], "submitting", trusted_owner="alice")
        assert not expired["continuation_changed"] and expired["continuation_attempt"] == 2
        assert expired["continuation_status"] == "outcome_unknown"
        for status in ("submitted", "failed"):
            late = restarted.set_continuation_status(approval["approval_id"], status, trusted_owner="alice", expected_attempt=1)
            assert not late["continuation_changed"] and late["continuation_status"] == "outcome_unknown"
        with pytest.raises(ValueError):
            restarted.set_continuation_status(approval["approval_id"], "submitted", trusted_owner="alice")
        confirmed = restarted.set_continuation_status(approval["approval_id"], "submitted", trusted_owner="alice", expected_attempt=2)
        assert confirmed["continuation_changed"] and confirmed["continuation_status"] == "submitted"
        assert confirmed["execution_outcome"] == "authorized"  # transport ack is not business success
    finally:
        restarted.close()


def test_known_unaccepted_continuations_have_a_persistent_retry_limit() -> None:
    store = AgentResearchStore()
    try:
        run = start(store)
        approval = store.create_approval({"run_id": run["run_id"], "action": "byq_backtest_task_cancel",
            "reason": "Synthetic", "resource_type": "backtest_task", "resource_id": "backtesttask_1", "idempotency_key": "limited-approval"})
        store.decide_approval({"approval_id": approval["approval_id"], "decision": "approved"},
                              trusted_owner="alice", trusted_actor="human-reviewer")
        for attempt in range(1, 9):
            claim = store.set_continuation_status(approval["approval_id"], "submitting", trusted_owner="alice")
            assert claim["continuation_attempt"] == attempt and claim["continuation_changed"]
            store.set_continuation_status(approval["approval_id"], "failed", trusted_owner="alice", expected_attempt=attempt)
        store.close()
        store = AgentResearchStore()
        exhausted = store.set_continuation_status(approval["approval_id"], "submitting", trusted_owner="alice")
        assert exhausted["continuation_status"] == "needs_attention"
        assert not exhausted["continuation_changed"] and exhausted["continuation_attempt"] == 8
    finally:
        store.close()


def test_authorization_approval_and_audit_keep_execution_separate(tmp_path) -> None:
    store = AgentResearchStore()
    run = start(store)

    allowed = store.authorize({"run_id": run["run_id"], "action": "byq_factor_compute"})
    assert allowed["decision"] == "allowed"
    for tool in ("byq_optimization_submit", "byq_optimization_get", "byq_optimization_cancel"):
        assert store.authorize({"run_id": run["run_id"], "action": tool})["decision"] == "allowed"
    assert store.authorize({"run_id": run["run_id"], "action": "byq_index_pool_catalog"})["decision"] == "allowed"
    for role in ("quant_orchestrator", "backtest_analyst", "ml_researcher"):
        for action in ("byq_backtest_task_create", "byq_backtest_task_execute"):
            if action not in ROLE_BY_ID[role].allowed_tools:
                continue
            assert action not in ROLE_BY_ID[role].approval_required_actions
    for action in ("byq_backtest_task_create", "byq_backtest_task_execute"):
        decision = store.authorize({"run_id": run["run_id"], "action": action})
        assert decision["authorized"] is True
        assert decision["decision"] == "allowed"
        assert decision["approval_level"] == "AUTO"
        with pytest.raises(AgentForbidden, match="does not require or support"):
            store.create_approval({"run_id": run["run_id"], "action": action,
                "reason": "No duplicate approval", "resource_type": "backtest_task",
                "resource_id": "backtesttask_1", "idempotency_key": f"auto-{action}"})
    pending = store.create_approval(
        {
            "run_id": run["run_id"],
            "action": "byq_backtest_task_cancel",
            "reason": "Cancel the exact backtest task.",
            "resource_type": "backtest_task",
            "resource_id": "backtesttask_1",
            "idempotency_key": "approval-1",
        }
    )
    assert pending["status"] == "pending"

    with pytest.raises(AgentForbidden, match="self-approve"):
        store.decide_approval(
            {"approval_id": pending["approval_id"], "decision": "approved"},
            trusted_actor="alice",
        )
    approved = store.decide_approval(
        {
            "approval_id": pending["approval_id"],
            "decision": "approved",
            "rationale": "Human review completed.",
        },
        trusted_owner="alice",
        trusted_actor="human-reviewer",
    )
    assert approved["status"] == "approved"
    assert approved["execution_outcome"] == "authorized"
    assert approved["continuation_status"] == "queued"
    assert approved["source_session_id"] == "session-agent-1"
    fetched = store.get_approval(pending["approval_id"], trusted_owner="alice")
    assert fetched["status"] == "approved"
    assert fetched["business_action"] is None
    listed = store.list_approvals(trusted_owner="alice", status="approved", limit=10)
    assert listed["total"] == 1
    assert listed["pending_count"] == 0
    assert listed["approvals"][0]["resource_id"] == "backtesttask_1"
    claimed = store.set_continuation_status(
        pending["approval_id"], "submitting", trusted_owner="alice",
    )
    assert claimed["continuation_changed"] is True
    submitted = store.set_continuation_status(
        pending["approval_id"], "submitted", trusted_owner="alice",
        expected_attempt=claimed["continuation_attempt"],
    )
    assert submitted["continuation_status"] == "submitted"
    duplicate = store.set_continuation_status(
        pending["approval_id"], "submitting", trusted_owner="alice",
    )
    assert duplicate["continuation_changed"] is False

    audit = store.record_audit(
        {
            "run_id": run["run_id"],
            "action": "byq_backtest_task_execute",
            "outcome": "completed",
            "resource_type": "backtest_job",
            "resource_id": "job-1",
            "detail": {"result_ref": "artifact-result-1"},
        },
        trusted_owner="alice",
        trusted_actor="alice",
    )
    assert audit["outcome"] == "completed"
    with pytest.raises(ValueError, match="credential"):
        store.record_audit(
            {
                "run_id": run["run_id"],
                "action": "byq_backtest_task_execute",
                "outcome": "failed",
                "detail": {"nested": [{"api-key": "must-not-be-recorded"}]},
            },
            trusted_owner="alice",
            trusted_actor="alice",
        )
    listed = store.list_audit(run["run_id"], trusted_owner="alice")
    assert [event["outcome"] for event in listed["events"]][-1] == "completed"
    store.close()


def test_backtest_task_prepare_surfaces_partitioned_readiness(monkeypatch, tmp_path) -> None:
    from tests.test_signal_producer import (
        _create_symbol_pool,
        _seed_ready_signal_fixture,
        _signal_request,
    )

    fixture = _seed_ready_signal_fixture(monkeypatch, tmp_path)
    try:
        snapshot_id = _create_symbol_pool(
            fixture, symbols=["600100.SH", "600101.SH"], key="facade-partition-pool",
        )
        request = _signal_request(
            fixture, snapshot_id=snapshot_id,
            start="2026-01-01", end="2026-09-30", key="facade-partition-job",
        )
        response = fixture.client.post("/v1/research/backtest-tasks/prepare", json={
            key: value for key, value in request.items()
            if key not in {"trace_id", "idempotency_key"}
        })
        assert response.status_code == 200, response.text
        readiness = response.json()["task"]["market_readiness"]
        assert readiness["partition_count"] == 2
        assert readiness["ready_partitions"] == 0
        assert readiness["state"] != "ready"
        assert "requirements" not in response.text
    finally:
        fixture.jobs.close()
        fixture.market.close()
        fixture.paper.close()
        fixture.research.close()
        fixture.backtests.close()


@pytest.mark.parametrize('linked', [True, False])
def test_legacy_mismatched_approval_cannot_launch_continuation(linked):
    from tests.workspace_helpers import trusted_agent_context
    from app.research import ResearchStore
    from app.conversation_catalog import ConversationCatalogStore
    headers = trusted_agent_context('alice', session_id='session-agent-1', trace_id='trace-agent-1')
    context = {key.removeprefix('x-byq-').replace('-', '_'): value for key, value in headers.items()}
    conversations = ConversationCatalogStore()
    conversations.create('alice', 'session-agent-1', 'trace-agent-1')
    research = ResearchStore()
    task = research.create_task(dict(owner_principal='alice', title='test', objective='test',
        trace_id='trace-agent-1', idempotency_key='task'), trusted_context=context)
    artifact = research.create_artifact(dict(task_id=task['task_id'], kind='strategy_version', content={},
        lineage=[], trace_id='trace-agent-1', idempotency_key='version'))
    progress = dict(schema_version='research-progress.v1', stage='approval', next_action='wait',
        blocked_reason=None, linked_objects=[dict(kind='artifact', id=artifact['artifact_id'])] if linked else [],
        completion_evidence=[])
    research.transition('research_task', task['task_id'], 'planned', 'checkpoint', progress=progress)
    store = AgentResearchStore()
    try:
        run = start(store)
        approval = store.create_approval(dict(run_id=run['run_id'], action='byq_strategy_approve',
            resource_type='strategy_version', resource_id=artifact['artifact_id'],
            reason='review', idempotency_key='legacy-approval'))
        # Simulate a record created before request-time resource validation.
        store._execute("UPDATE agent_approvals SET resource_type='artifact' WHERE approval_id=:id",
            {'id': approval['approval_id']})
        store.decide_approval(dict(approval_id=approval['approval_id'], decision='approved'), trusted_owner='alice', trusted_actor='human-reviewer')
        result = store.set_continuation_status(approval['approval_id'], 'submitting', trusted_owner='alice')
        assert result['continuation_changed'] is False
        assert result['continuation_status'] == 'needs_attention'
        assert result['continuation_attempt'] == 0
        assert result['status'] == 'approved' and result['resource_type'] == 'artifact'
        again = store.set_continuation_status(approval['approval_id'], 'submitting', trusted_owner='alice')
        assert again['continuation_changed'] is False
        updated = research.get_task(task['task_id'])
        assert updated['status'] == 'planned'
        assert updated['progress']['stage'] == ('blocked' if linked else 'approval')
        assert updated['progress']['linked_objects'] == progress['linked_objects']
    finally:
        store.close()
        research.close()
        conversations.close()
