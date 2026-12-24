"""Resume explicitly authorized backtests after strategy approval and signal completion."""
from __future__ import annotations

import logging
from typing import Any

from .backtest_request import validated_backtest_request
from .db import execute, fetch_one

logger = logging.getLogger(__name__)


def _current_authority(connection, row, policy):
    origin = row.get("submission_origin")
    authorization = row.get("auto_execution_authorization")
    if (not isinstance(origin, dict) or origin.get("kind") != "authorized_agent"
            or not isinstance(authorization, dict)
            or origin.get("task_id") != row["task_id"]
            or origin.get("owner_principal") != row["owner_principal"]
            or origin.get("workspace_id") != row["workspace_id"]
            or origin.get("idempotency_key") != row["idempotency_key"]):
        return False
    from .agent_research import ROLE_BY_ID
    run = fetch_one(connection, """SELECT role_id,role_version,status,authority_status FROM agent_runs
        WHERE run_id=:run AND owner_principal=:owner AND workspace_id=:workspace
          AND actor_principal=:actor AND session_id=:session AND trace_id=:trace
          AND dsh_run_id=:generation FOR SHARE""", {
            "run": origin["agent_run_id"], "owner": row["owner_principal"], "workspace": row["workspace_id"],
            "actor": origin["actor_principal"], "session": origin["session_id"], "trace": origin["trace_id"],
            "generation": origin["dsh_run_id"]})
    role = ROLE_BY_ID.get(origin["role_id"])
    if (run is None or role is None or run["role_id"] != role.role_id or run["role_version"] != role.version
            or run["status"] not in {"active", "completed"}
            or run["authority_status"] == "authority_revoked_unconfirmed"
            or not {"byq_backtest_task_create", "byq_backtest_task_execute"}.issubset(role.allowed_tools)):
        return False
    task = fetch_one(connection, """SELECT t.status,c.execution_state FROM research_tasks t
        JOIN product_conversations c ON c.conversation_id=t.conversation_id
          AND c.owner_principal=t.owner_principal AND c.workspace_id=t.workspace_id
        JOIN users u ON u.username=t.owner_principal
        JOIN workspaces w ON w.workspace_id=t.workspace_id AND w.owner_user_id=u.user_id
        JOIN workspace_memberships m ON m.workspace_id=w.workspace_id AND m.user_id=u.user_id AND m.role='owner'
        WHERE t.task_id=:task AND t.owner_principal=:owner AND t.workspace_id=:workspace
          AND t.conversation_id=:conversation AND c.runtime_session_id=:session AND c.trace_id=:trace
          AND c.status='active' AND u.status='active' AND w.status='active' AND m.status='active'
          FOR SHARE OF t,c,u,w,m""",
        {"task": row["task_id"], "owner": row["owner_principal"], "workspace": row["workspace_id"],
         "conversation": origin["conversation_id"], "session": origin["session_id"], "trace": origin["trace_id"]})
    if task is None or task["status"] in {"cancelled", "failed", "completed"}:
        return False
    if task["execution_state"] is not None:
        return None
    for name, action in (("create", "byq_backtest_task_create"), ("execute", "byq_backtest_task_execute")):
        grant = authorization.get(name)
        if (not isinstance(grant, dict) or grant.get("authorized") is not True
                or grant.get("action") != action or grant.get("run_id") != origin.get("agent_run_id")
                or grant.get("role_id") != origin.get("role_id")):
            return False
        effective, _ = policy.evaluate_authorization_in_transaction(connection, row["owner_principal"], grant)
        if effective.get("authorized") is not True or effective.get("decision") != "allowed":
            return False
    return True


def _approval(connection, row):
    return fetch_one(connection, """SELECT a.artifact_id,a.content FROM artifacts a
        JOIN research_tasks t ON t.task_id=a.task_id AND t.owner_principal=a.owner_principal
        WHERE a.task_id=:task AND a.owner_principal=:owner AND t.workspace_id=:workspace
          AND a.kind='strategy_approval' AND a.status='validated'
          AND a.content->>'strategy_version_artifact_id'=:version
        ORDER BY a.created_at DESC,a.artifact_id DESC LIMIT 1""",
        {"task": row["task_id"], "owner": row["owner_principal"], "workspace": row["workspace_id"],
         "version": row["strategy_version_artifact_id"]})


def _stop(connection, job_id, code):
    execute(connection, """UPDATE signal_producer_jobs SET status='cancelled', error_code=:code,
        error_detail='Automatic backtest authorization is no longer valid',
        auto_execution_finished=TRUE, updated_at=now(), finished_at=now() WHERE job_id=:id""",
        {"id": job_id, "code": code})


def advance_backtest_intents(jobs, policy, create_backtest):
    """Resume only the frozen signed intent. Row locks serialize workers and cancellation."""
    advanced = 0
    # Persist the scan cursor before processing. A permanently waiting or failing
    # row cannot starve later intents, including after a worker restart.
    with jobs._transaction() as connection:
        selected = execute(connection, """WITH selected AS (
            SELECT job_id FROM signal_producer_jobs
            WHERE auto_execution_authorization IS NOT NULL AND NOT auto_execution_finished
              AND status IN ('waiting_for_approval','waiting_for_data','queued','completed')
            ORDER BY auto_execution_checked_at NULLS FIRST,job_id
            FOR UPDATE SKIP LOCKED LIMIT 32)
            UPDATE signal_producer_jobs j SET auto_execution_checked_at=clock_timestamp()
            FROM selected WHERE j.job_id=selected.job_id RETURNING j.job_id""", {})
    for selected_row in selected:
        try:
            with jobs._transaction() as connection:
                row = fetch_one(connection, """SELECT * FROM signal_producer_jobs
                    WHERE job_id=:id AND NOT auto_execution_finished
                    AND status IN ('waiting_for_approval','waiting_for_data','queued','completed')
                    FOR UPDATE SKIP LOCKED""", {"id": selected_row["job_id"]})
                if row is None:
                    continue
                authority = _current_authority(connection, row, policy)
                if authority is None:
                    continue
                if not authority:
                    _stop(connection, row["job_id"], "authorization_revoked")
                    continue
                approval = _approval(connection, row)
                content = approval and approval["content"]
                if not isinstance(content, dict):
                    continue
                if content.get("decision") != "approved" or content.get("execution_authorized") is not True:
                    _stop(connection, row["job_id"], "strategy_approval_rejected")
                    continue
                if row["status"] == "waiting_for_approval":
                    execute(connection, """UPDATE signal_producer_jobs SET status='waiting_for_data',updated_at=now()
                        WHERE job_id=:id AND status='waiting_for_approval'""", {"id": row["job_id"]})
                    advanced += 1
                elif row["status"] == "completed":
                    # Stable key permits recovery if the process exits after creation.
                    create_backtest(row, approval["artifact_id"])
                    execute(connection, """UPDATE signal_producer_jobs SET auto_execution_finished=TRUE,
                        updated_at=now() WHERE job_id=:id""", {"id": row["job_id"]})
                    advanced += 1
        except Exception:
            logger.exception("Automatic backtest processing failed for %s", selected_row["job_id"])
    return advanced


def create_automatic_backtest(row: dict[str, Any], approval_id: str, *, research_store,
                              signal_job_store, backtest_store, paper_store) -> dict[str, object]:
    """Trusted signal worker only. The caller holds the authorized intent row lock."""
    request = validated_backtest_request({
        "name": "自动回测 " + str(row["job_id"]),
        "task_id": row["task_id"], "experiment_id": row.get("experiment_id"),
        "strategy_version_artifact_id": row["strategy_version_artifact_id"],
        "approval_artifact_id": approval_id,
        "signal_snapshot_artifact_id": row["result_artifact_id"],
        "trace_id": row["trace_id"], "idempotency_key": "backtest-task-" + row["job_id"].removeprefix("signaljob_"),
    }, research_store=research_store, signal_job_store=signal_job_store)
    request["stock_pool_snapshot_id"] = row["stock_pool_snapshot_id"]
    job = backtest_store.create(request, owner_principal=row["owner_principal"])
    paper_store.record_pool_reference(row["stock_pool_snapshot_id"], domain="backtest",
        reference_id=job["job_id"], trusted_owner=row["owner_principal"])
    return job
