"""Exercise the real Backend role policy against a disposable PostgreSQL database."""
import pytest

from app.agent_research import AgentConflict, AgentForbidden, AgentResearchStore, AgentUnauthorized
from tests.test_agent_research import start


@pytest.mark.parametrize(("role", "allowed", "denied", "gated", "resource"), [
    ("market_researcher", "byq_research_task_create", "byq_pool_create", None, None),
    ("factor_researcher", "byq_factor_compute", "byq_strategy_approve", None, None),
    ("strategy_researcher", "byq_strategy_version_create", "byq_strategy_approve", None, None),
    ("backtest_analyst", "byq_backtest_task_execute", "byq_strategy_approve",
     "byq_backtest_task_cancel", "backtest_task"),
    ("ml_researcher", "byq_ml_strategy_create", "byq_strategy_approve",
     "byq_ml_training_cancel", "training_run"),
    ("quant_orchestrator", "byq_pool_create", "byq_backtest_run",
     "byq_strategy_approve", "strategy_version"),
])
def test_role_write_policy_and_approval_replays(role, allowed, denied, gated, resource):
    store = AgentResearchStore()
    try:
        parent = start(store)
        run = parent if role == "quant_orchestrator" else start(
            store, role_id=role, parent_run_id=parent["run_id"], idempotency_key="matrix-" + role)
        scope = dict(trusted_owner="alice", trusted_actor="alice",
                     trusted_session_id="session-agent-1", trusted_dsh_run_id="dsh-run-agent-1")
        call = dict(run_id=run["run_id"], action=allowed)
        assert store.authorize(call, **scope)["decision"] == "allowed"
        with pytest.raises(AgentForbidden):
            store.authorize({**call, "action": denied}, **scope)
        for wrong in ({"trusted_owner": "bob"}, {"trusted_actor": "other"},
                      {"trusted_session_id": "other-session"}, {"trusted_dsh_run_id": "other-generation"}):
            with pytest.raises((AgentForbidden, AgentUnauthorized)):
                store.authorize(call, **{**scope, **wrong})
        if gated:
            assert store.authorize({**call, "action": gated}, **scope)["decision"] == "approval_required"
            request = dict(run_id=run["run_id"], action=gated, reason="Synthetic review",
                           resource_type=resource, resource_id="synthetic_1", idempotency_key="matrix-approval")
            approval = store.create_approval(request, **scope)
            assert store.create_approval(request, **scope)["approval_id"] == approval["approval_id"]
            with pytest.raises(AgentConflict):
                store.create_approval({**request, "resource_id": "synthetic_2"}, **scope)
            decision = dict(approval_id=approval["approval_id"], decision="rejected", rationale="Synthetic rejection")
            with pytest.raises(AgentForbidden):
                store.decide_approval(decision, trusted_owner="alice", trusted_actor="alice")
            rejected = store.decide_approval(decision, trusted_owner="alice", trusted_actor="human-reviewer")
            assert rejected["status"] == "rejected" and rejected["execution_outcome"] == "not_authorized"
            assert store.decide_approval(decision, trusted_owner="alice", trusted_actor="human-reviewer")["status"] == "rejected"
            with pytest.raises(AgentConflict):
                store.decide_approval({**decision, "decision": "approved"}, trusted_owner="alice", trusted_actor="human-reviewer")
    finally:
        store.close()
