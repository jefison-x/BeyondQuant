"""Signed, explicit backtest intent survives approval and worker restarts."""
import os

import pytest

from app import main
from app.backtest_auto import advance_backtest_intents
from app.user_policy import UserPolicyStore
from tests import test_acp_backtest_task_submission as acp
from tests import test_backtest_task_reconciliation as reconciliation

pytestmark = pytest.mark.skipif(not os.environ.get("BYQ_DATABASE_URL"), reason="isolated PostgreSQL required")


def _unapproved_chain(client, *, key, owner="product-user"):
    from tests.test_signal_producer import _strategy
    task = client.post("/v1/research/tasks", json={
        "owner_principal": owner, "title": "Pending backtest", "objective": "Verify exact approved execution",
        "trace_id": "byq-trace-" + key, "idempotency_key": "task-" + key,
    })
    assert task.status_code == 201, task.text
    task = task.json()
    draft = client.post("/v1/research/strategies/validate", json={
        "task_id": task["task_id"], "strategy": _strategy(), "trace_id": "byq-trace-" + key,
        "idempotency_key": "draft-" + key,
    }).json()
    version = client.post("/v1/research/strategies/versions", json={
        "task_id": task["task_id"], "draft_artifact_id": draft["artifact"]["artifact_id"],
        "trace_id": "byq-trace-" + key, "idempotency_key": "version-" + key,
    }).json()
    return {"task": task, "draft": draft, "version": version}


def _signed_pending(monkeypatch, tmp_path):
    monkeypatch.setattr(reconciliation, "_create_strategy_chain", _unapproved_chain)
    original = acp._observe_tool
    def observe(store, context, identity, tool, arguments):
        return original(store, context, identity, tool, {**arguments, "execute_after_approval": True})
    monkeypatch.setattr(acp, "_observe_tool", observe)
    fixture = acp._setup_acp_task(monkeypatch, tmp_path, "auto")
    fixture["arguments"]["execute_after_approval"] = True
    return fixture


def test_execution_permission_is_required_and_rechecked(monkeypatch, tmp_path):
    fixture = _signed_pending(monkeypatch, tmp_path)
    policy = UserPolicyStore()
    original = fixture["agent_store"]._authorize_agent_action_in_transaction
    def deny_execute(connection, payload, **kwargs):
        result, details, denied = original(connection, payload, **kwargs)
        if payload["action"] == "byq_backtest_task_execute":
            return {**result, "authorized": False, "decision": "denied"}, details, True
        return result, details, denied
    try:
        monkeypatch.setattr(fixture["agent_store"], "_authorize_agent_action_in_transaction", deny_execute)
        denied = acp._post_create(fixture)
        assert denied.status_code == 403, denied.text
        acp._assert_no_job(fixture)
        monkeypatch.setattr(fixture["agent_store"], "_authorize_agent_action_in_transaction", original)
        created = acp._post_create(fixture)
        assert created.status_code == 202, created.text
        signal_id = created.json()["task"]["references"]["signal_producer_job_id"]
        evaluate = policy.evaluate_authorization_in_transaction
        def revoked(connection, owner, grant):
            result, digest = evaluate(connection, owner, grant)
            if grant["action"] == "byq_backtest_task_execute":
                return {**result, "authorized": False, "decision": "policy_denied"}, digest
            return result, digest
        monkeypatch.setattr(policy, "evaluate_authorization_in_transaction", revoked)
        advance_backtest_intents(fixture["jobs"], policy, lambda *_: pytest.fail("revoked execution"))
        row = fixture["jobs"].get(signal_id, trusted_owner="product-user")
        assert row["status"] == "cancelled" and row["error_code"] == "authorization_revoked"
        print("PASS create allowed, execute denied and later revoked, no backtest")
    finally:
        policy.close()
        acp._close_setup(fixture)


@pytest.mark.parametrize("decision", ["rejected", "cancelled", "cancelled_after_signal"])
def test_rejection_or_cancellation_never_executes(monkeypatch, tmp_path, decision):
    fixture = _signed_pending(monkeypatch, tmp_path)
    policy = UserPolicyStore()
    try:
        created = acp._post_create(fixture)
        assert created.status_code == 202, created.text
        signal_id = created.json()["task"]["references"]["signal_producer_job_id"]
        if decision in {"cancelled", "cancelled_after_signal"}:
            if decision == "cancelled_after_signal":
                fixture["jobs"]._execute("UPDATE signal_producer_jobs SET status='completed' WHERE job_id=:id",
                                        {"id": signal_id})
            fixture["jobs"].cancel(signal_id, trusted_owner="product-user")
        else:
            response = fixture["client"].post("/v1/research/strategies/approvals", json={
                "task_id": fixture["task"]["task_id"],
                "strategy_version_artifact_id": fixture["arguments"]["strategy_version_artifact_id"],
                "reviewer_principal": "product-user", "decision": "rejected",
                "trace_id": "byq-trace-reject", "idempotency_key": "auto-reject",
            }, headers=fixture["human_context"])
            assert response.status_code == 201, response.text
        advance_backtest_intents(fixture["jobs"], policy, lambda *_: pytest.fail("unauthorized execution"))
        assert fixture["jobs"].get(signal_id, trusted_owner="product-user")["status"] == "cancelled"
    finally:
        policy.close()
        acp._close_setup(fixture)
