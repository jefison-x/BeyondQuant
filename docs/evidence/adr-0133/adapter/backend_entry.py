"""Isolated Backend extension. No API to choose principals, resources or roles."""
import hmac
import os
import re

from fastapi import HTTPException, Request
from app.main import app, agent_store
from app.agent_research import ROLE_BY_ID
from app.db import execute, schema_bootstrap_lock

from app.task_scope import READ_ROLES

# Only the trusted task producer can create/cancel assignments. The Adapter
# can request reconciliation, but cannot specify any subject or resource.
with agent_store._transaction() as conn:
    execute(conn, """CREATE TABLE IF NOT EXISTS probe_assignments(
        run_id TEXT PRIMARY KEY REFERENCES agent_runs(run_id),
        task_id TEXT NOT NULL REFERENCES research_tasks(task_id),
        resource JSONB NOT NULL, role_id TEXT NOT NULL, withdrawn BOOLEAN NOT NULL DEFAULT FALSE, UNIQUE(run_id,task_id))""")
    execute(conn, """CREATE TABLE IF NOT EXISTS probe_grants(
        run_id TEXT NOT NULL, task_id TEXT NOT NULL, boot TEXT NOT NULL,
        resource JSONB NOT NULL, role_id TEXT NOT NULL, role_version TEXT NOT NULL, epoch BIGINT NOT NULL, revoked BOOLEAN NOT NULL DEFAULT FALSE,
        PRIMARY KEY(run_id,boot), FOREIGN KEY(run_id,task_id)
            REFERENCES probe_assignments(run_id,task_id))""")


@app.post("/internal/qualification/task-grants")
def reconcile(request: Request, body: dict):
    token = os.environ["PROBE_SYNC_TOKEN"]
    if not token or not hmac.compare_digest(request.headers.get("authorization", ""), "Bearer " + token):
        raise HTTPException(401)
    if (set(body) != {"boot_id", "authority_epoch"}
            or type(body["authority_epoch"]) is not int or body["authority_epoch"] < 1
            or not isinstance(body["boot_id"], str) or not re.fullmatch("[0-9a-f]{32}", body["boot_id"])):
        raise HTTPException(422)
    with agent_store._transaction() as conn:
        # Test helper processes construct stores and run their bootstrap DDL
        # between phases. Do not interleave that DDL with the multi-table scan.
        schema_bootstrap_lock(conn)
        agent_store._lifecycle_lock(conn, "runtime-authority:current")
        authority = agent_store._current_authority_row(conn)
        if not authority or (authority["boot_id"], authority["epoch"]) != (
                body["boot_id"], body["authority_epoch"]):
            raise HTTPException(409)
        execute(conn, """UPDATE probe_grants g SET revoked=TRUE
            FROM probe_assignments a JOIN research_tasks t ON t.task_id=a.task_id
            WHERE a.run_id=g.run_id AND (t.status='cancelled' OR a.withdrawn OR a.role_id<>g.role_id OR a.resource<>g.resource) AND NOT g.revoked""")
        import json
        versions = {role: ROLE_BY_ID[role].version for role in READ_ROLES}
        execute(conn, """INSERT INTO probe_grants(run_id,task_id,boot,epoch,role_id,role_version,resource)
            SELECT a.run_id,a.task_id,:boot,:epoch,r.role_id,r.role_version,a.resource
            FROM probe_assignments a JOIN agent_runs r ON r.run_id=a.run_id
            JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
            JOIN agent_acp_native_agent_registrations b ON b.agent_run_id=r.run_id
                AND b.root_run_id=t.root_run_id AND b.runtime_boot_id=:boot
                AND b.origin='subagent' AND b.depth=1 AND b.status='bound'
            JOIN agent_runs p ON p.run_id=r.parent_run_id AND p.root_run_id=t.root_run_id
                AND p.authority_boot_id=:boot AND p.authority_status='active' AND p.status='active'
            JOIN product_conversations c ON c.runtime_session_id=t.session_id
                AND c.owner_principal=t.owner_principal AND c.trace_id=t.trace_id
                AND c.workspace_id=t.workspace_id AND c.status='active' AND c.execution_state IS NULL
            JOIN research_tasks q ON q.conversation_id=c.conversation_id
                AND q.owner_principal=t.owner_principal AND q.trace_id=t.trace_id
                AND q.workspace_id=t.workspace_id AND q.status <> 'cancelled'
            WHERE a.task_id=q.task_id AND NOT a.withdrawn
                AND NOT EXISTS (SELECT 1 FROM probe_grants g WHERE g.run_id=a.run_id
                    AND (g.revoked OR g.boot=:boot))
                AND t.status='active' AND t.authority_status='active' AND t.authority_boot_id=:boot
                AND r.status='active' AND r.authority_status='active' AND r.authority_boot_id=:boot
                AND r.workspace_id=t.workspace_id AND r.owner_principal=t.owner_principal
                AND r.session_id=t.session_id AND r.trace_id=t.trace_id
                AND r.role_id=a.role_id AND r.role_version=(CAST(:versions AS jsonb) ->> r.role_id)
            FOR SHARE OF a,q ON CONFLICT (run_id,boot) DO NOTHING""",
                {"boot": body["boot_id"], "epoch": body["authority_epoch"], "versions": json.dumps(versions)})
    return {**body, "status": "synchronized"}


def authorized_read(request, tool, arguments, operation):
    """Only the isolated child-read scenario. Serialize withdrawal with this read."""
    from app.main import _acp_private_scope
    from app.agent_research import AgentUnauthorized, AgentConflict
    from app.domain_call_admission import _canonical_acp_arguments
    from app.db import fetch_one
    from app.task_scope import require_task

    scope = _acp_private_scope(request)
    expected = {"root_run_id": scope["root"], "runtime_boot_id": scope["boot_id"],
                "actor_principal": scope["actor"], "owner_principal": scope["owner"],
                "workspace_id": scope["workspace"], "trace_id": scope["trace"],
                "session_id": scope["session"], "dsh_run_id": scope["generation"],
                "native_agent_session_id": request.headers.get("x-byq-acp-native-agent-session-id"),
                "native_root_session_id": request.headers.get("x-byq-acp-native-root-session-id"),
                "native_parent_session_id": request.headers.get("x-byq-acp-native-parent-session-id"),
                "origin": "subagent", "depth": 1, "tool_name": tool,
                "status": "pending", "arguments_sha256": _canonical_acp_arguments(arguments)[0]}
    with agent_store._transaction() as conn:
        # Test barrier permits a deterministic withdrawal after ingress commits.
        agent_store._lifecycle_lock(conn, "probe:before-read")
        agent_store._lifecycle_lock(conn, "runtime-authority:current")
        row = fetch_one(conn, """SELECT * FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:id FOR SHARE""",
            {"id": request.headers.get("x-byq-acp-observation-id")})
        if not row or any(row[k] != v for k, v in expected.items()):
            raise HTTPException(403)
        try:
            agent_store._require_current_acp_boot(conn, scope["boot_id"])
            run = agent_store._acp_tool_ingress_agent_run(conn, row, scope, row["tool_name"], bootstrap=False)
            if run != row["agent_run_id"]:
                raise HTTPException(403)
            require_task(conn, run, scope["boot_id"], row["tool_name"], arguments)
        except (AgentUnauthorized, AgentConflict):
            raise HTTPException(403) from None
        return operation()

# Only signed child requests are routed here. Do not replace existing root,
# task continuation, or non-ACP handlers with a child-only proof check.
from app import main
PREFIX = "/internal/qualification/assigned/v1"


@app.get(PREFIX + "/research/tasks/{task_id}")
def assigned_task(task_id: str, request: Request):
    return authorized_read(request, "byq_research_get", {"entity_type":"research_task", "entity_id":task_id},
                           lambda: main.get_research_task(task_id, request))


@app.get(PREFIX + "/research/factor-jobs/{job_id}")
def assigned_factor(job_id: str, request: Request):
    return authorized_read(request, "byq_factor_job_get", {"job_id": job_id},
                           lambda: main.get_research_factor_job(job_id, request))


@app.get(PREFIX + "/research/optimization-jobs/{job_id}")
def assigned_optimization(job_id: str, request: Request):
    return authorized_read(request, "byq_optimization_get", {"job_id": job_id},
                           lambda: main.get_research_optimization_job(job_id, request))


@app.get(PREFIX + "/research/ml/training-runs/{training_run_id}")
def assigned_training(training_run_id: str, request: Request):
    return authorized_read(request, "byq_ml_training_get", {"training_run_id": training_run_id},
                           lambda: main.get_ml_training_run(training_run_id, request))


@app.post(PREFIX + "/data/research/daily")
def assigned_daily(payload: dict, request: Request):
    return authorized_read(request, "byq_market_daily", payload, lambda: main.research_daily(payload))
