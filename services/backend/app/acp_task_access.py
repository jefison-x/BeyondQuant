"""Task-scoped ACP child permissions from trusted business events and Gateway commands."""
import json
import re

from .db import execute, fetch_one

SCHEMA_DDL = [
    """CREATE TABLE IF NOT EXISTS agent_acp_ml_approval_sources(
        root_run_id TEXT PRIMARY KEY REFERENCES agent_runtime_turns(root_run_id),
        watch_id TEXT NOT NULL UNIQUE, observation_id TEXT NOT NULL UNIQUE
            REFERENCES agent_acp_tool_ingress_observations(mcp_request_id))""",
    """ALTER TABLE agent_acp_ml_approval_sources ADD COLUMN IF NOT EXISTS approval_key TEXT""",
    """ALTER TABLE agent_acp_ml_approval_sources ADD COLUMN IF NOT EXISTS receipt_checked_at TIMESTAMPTZ""",
    """ALTER TABLE agent_domain_call_claims ADD COLUMN IF NOT EXISTS
        fresh_resource BOOLEAN NOT NULL DEFAULT FALSE""",
    """CREATE TABLE IF NOT EXISTS agent_acp_task_assignments(
    owner_principal TEXT NOT NULL, workspace_id TEXT NOT NULL,
    run_id TEXT PRIMARY KEY REFERENCES agent_runs(run_id),
    task_id TEXT NOT NULL, role_id TEXT NOT NULL, role_version TEXT NOT NULL,
    resource JSONB NOT NULL, assigned_boot TEXT NOT NULL,
    assigned_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    withdrawn_at TIMESTAMPTZ)""",
    """ALTER TABLE agent_acp_task_assignments ADD COLUMN IF NOT EXISTS
        auto_job BOOLEAN NOT NULL DEFAULT FALSE""",
    """CREATE TABLE IF NOT EXISTS agent_acp_created_tasks(
        owner_principal TEXT NOT NULL, workspace_id TEXT NOT NULL,
        observation_id TEXT PRIMARY KEY REFERENCES agent_acp_tool_ingress_observations(mcp_request_id),
        task_id TEXT NOT NULL UNIQUE)"""]


READ_ROLES = ("market_researcher", "factor_researcher", "strategy_researcher",
              "backtest_analyst", "ml_researcher")


RESOURCE_READS = {
    "market_researcher": ("byq_market_daily", None, None),
    "factor_researcher": ("byq_factor_job_get", "factor_jobs", "job_id"),
    "backtest_analyst": ("byq_optimization_get", "optimization_jobs", "job_id"),
    "ml_researcher": ("byq_ml_training_get", "ml_training_runs", "training_run_id"),
}


_RECEIPTS = {
    "factor_researcher": ("byq_factor_compute", "factor_jobs", "job", "job_id"),
    "strategy_researcher": ("byq_strategy_validate", "artifacts", "artifact", "artifact_id"),
}


def new_resource_candidate(connection, claim):
    """Check before the write, under the same task/key lock used by both stores."""
    for action, table, _, _ in _RECEIPTS.values():
        if claim["action"] == action:
            execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))",
                    {"scope": f"research-artifact|{claim['task_id']}|{claim['idempotency_key']}"})
            return not fetch_one(connection, f"""SELECT 1 FROM {table}
                WHERE task_id=:task AND idempotency_key=:key""",
                {"task": claim["task_id"], "key": claim["idempotency_key"]})
    return False


def parent_receipt(connection, run, boot):
    """Only a fresh, successful, role-specific parent operation proves intent."""
    if run["role_id"] not in _RECEIPTS:
        return None
    action, table, field, key = _RECEIPTS[run["role_id"]]
    return fetch_one(connection, f"""
        SELECT count(DISTINCT c.task_id) AS tasks, min(c.task_id) AS task_id,
               CASE WHEN count(*)=1 THEN min(j.{key}) END AS resource_id
        FROM agent_domain_call_claims c
        JOIN agent_acp_domain_call_observations o USING
            (agent_run_id,root_run_id,task_id,action,idempotency_key,
             evidence_sequence,request_sha256,input_sha256)
        JOIN agent_acp_native_agent_registrations b
            ON b.agent_run_id=o.agent_run_id AND b.root_run_id=o.root_run_id
            AND b.native_agent_session_id=o.native_agent_session_id
            AND b.origin='root' AND b.status='bound' AND b.runtime_boot_id=:boot
        JOIN {table} j ON j.task_id=c.task_id AND j.idempotency_key=c.idempotency_key
            AND j.{key}=c.result_json->'result'->'{field}'->>'{key}'
            AND j.owner_principal=o.owner_principal AND j.workspace_id=o.workspace_id
            AND j.trace_id=o.trace_id
        WHERE o.agent_run_id=:parent AND o.root_run_id=:root AND o.runtime_boot_id=:boot
            AND o.owner_principal=:owner AND o.workspace_id=:workspace AND o.session_id=:session
            AND o.trace_id=:trace AND o.dsh_run_id=:generation AND c.action=:action
            AND c.status='succeeded' AND c.fresh_resource
            AND (c.action <> 'byq_strategy_validate' OR (
                c.result_json->'result'->'artifact'->>'status'='validated'
                AND c.result_json->'result'->'validation'->'success'='true'::jsonb))
        HAVING count(*)>0""",
        {"parent": run["parent_run_id"], "root": run["root_run_id"], "owner": run["owner_principal"],
         "workspace": run["workspace_id"], "session": run["session_id"], "trace": run["trace_id"],
         "generation": run["dsh_run_id"], "boot": boot, "action": action})


def assign_created_task(connection, run, boot, *, receipt_only=False):
    """Pin a unique parent receipt or, at bind only, the sole new task."""
    from .agent_research import ROLE_BY_ID

    role = run["role_id"]
    if role not in READ_ROLES or run["role_version"] != ROLE_BY_ID[role].version:
        return
    receipt = parent_receipt(connection, run, boot)
    if (receipt and receipt["tasks"] != 1) or (receipt_only and not receipt):
        return
    source = receipt or fetch_one(connection, """SELECT min(c.task_id) AS task_id
        FROM agent_acp_created_tasks c JOIN agent_acp_tool_ingress_observations i
            ON c.observation_id=i.mcp_request_id
        WHERE i.agent_run_id=:parent AND i.root_run_id=:root AND i.origin='root'
            AND i.tool_name='byq_research_task_create' AND i.owner_principal=:owner
            AND i.workspace_id=:workspace AND i.session_id=:session AND i.trace_id=:trace
            AND i.dsh_run_id=:generation
        HAVING count(*)=1 AND bool_and(i.status='settled' AND i.settlement_json->>'outcome'='settled')""",
        {"parent": run["parent_run_id"], "root": run["root_run_id"], "owner": run["owner_principal"],
         "workspace": run["workspace_id"], "session": run["session_id"], "trace": run["trace_id"],
         "generation": run["dsh_run_id"]})
    if not source:
        return
    task = source["task_id"]
    resource = ["byq_research_get", {"entity_type": "research_task", "entity_id": task}]
    # A single task-owned job is unambiguous. Never pick the most recent
    # job or accept a model-supplied resource as the source of authority.
    if receipt and role == "factor_researcher":
        if receipt["resource_id"]:
            resource = ["byq_factor_job_get", {"job_id": receipt["resource_id"]}]
    elif role in RESOURCE_READS:
        resource = unique_job(connection, role, task, run) or resource
    auto_job = (not receipt and role in RESOURCE_READS
                and resource[0] == "byq_research_get")
    execute(connection, """INSERT INTO agent_acp_task_assignments
        (owner_principal,workspace_id,run_id,task_id,role_id,role_version,resource,assigned_boot,auto_job)
        VALUES(:owner,:workspace,:run,:task,:role,:version,CAST(:resource AS jsonb),:boot,:auto_job)
        ON CONFLICT (run_id) DO NOTHING""",
        {"owner": run["owner_principal"], "workspace": run["workspace_id"],
         "run": run["run_id"], "task": task, "role": role, "version": run["role_version"],
         "resource": json.dumps(resource), "boot": boot, "auto_job": auto_job})


def unique_job(connection, role, task, scope):
    tool, table, key = RESOURCE_READS[role]
    if table:
        job = fetch_one(connection, f"""SELECT min({key}) AS resource_id FROM {table}
            WHERE task_id=:task AND owner_principal=:owner AND workspace_id=:workspace
            HAVING count(*)=1""", {"task": task, "owner": scope["owner_principal"],
                                   "workspace": scope["workspace_id"]})
        if job:
            return [tool, {key: job["resource_id"]}]
    return None


def market_cell(connection, grant):
    """Backend-frozen pool requirements, never the child's requested date or symbol."""
    rows = execute(connection, """SELECT scope_json,requirements_json,status,stock_pool_snapshot_id
        FROM data_demands WHERE owner_principal=:owner AND workspace_id=:workspace
        AND session_id=:session AND trace_id=:trace AND task_id=:task LIMIT 2 FOR SHARE""",
        {"owner": grant["owner_principal"], "workspace": grant["workspace_id"],
         "session": grant["session_id"], "trace": grant["trace_id"], "task": grant["task_id"]})
    if len(rows) != 1 or rows[0]["status"] not in ("queued", "running", "ready", "partial"):
        return None
    scope, requirements = rows[0]["scope_json"], rows[0]["requirements_json"]
    snapshot = rows[0]["stock_pool_snapshot_id"]
    if (not snapshot or scope.get("stock_pool_snapshot_id") != snapshot
            or len(requirements) != 1 or scope.get("symbol_count") != 1):
        return None
    requirement = requirements[0]
    symbols, day = requirement.get("symbols"), scope.get("start_date")
    if (not isinstance(symbols, list) or len(symbols) != 1 or not isinstance(symbols[0], str)
            or "stock_daily" not in requirement.get("datasets", [])
            or not isinstance(day, str) or day != scope.get("end_date")
            or day != requirement.get("start_date") or day != requirement.get("end_date")):
        return None
    return ["byq_market_daily", {"ts_code": symbols[0], "trade_date": day}]


def change_assignment(store, run, body, headers):
    from .agent_research import AgentUnauthorized, AgentConflict, ROLE_BY_ID

    if (set(body) != {"action", "task_id", "role_id", "boot_id", "resource"}
            or any(not isinstance(body[k], str) or not body[k] for k in body if k != "resource")
            or body["role_id"] not in READ_ROLES or body["action"] not in ("assign", "specialize", "withdraw")):
        raise AgentUnauthorized("invalid task assignment")
    role = body["role_id"]
    resource = body["resource"]
    validation = role == "strategy_researcher" and resource == [
        "byq_strategy_validate", {"task_id": body["task_id"]}]
    task_read = resource == ["byq_research_get", {"entity_type": "research_task", "entity_id": body["task_id"]}]
    if not validation and not task_read and (not isinstance(resource, list) or len(resource) != 2
            or resource[0] != RESOURCE_READS.get(role, ("byq_research_get",))[0]
            or not isinstance(resource[1], dict)
            or not all(isinstance(v, str) and v for v in resource[1].values())):
        raise AgentUnauthorized("invalid task resource")
    params = {"run": run, "task": body["task_id"], "boot": body["boot_id"],
              "role": role, "version": ROLE_BY_ID[role].version, "resource": json.dumps(resource),
              "owner": headers.get("x-byq-owner-principal"), "workspace": headers.get("x-byq-workspace-id"),
              "session": headers.get("x-byq-session-id"), "trace": headers.get("x-byq-trace-id")}
    with store._transaction() as conn:
        store._lifecycle_lock(conn, "runtime-authority:current")
        store._require_current_acp_boot(conn, params["boot"])
        if not fetch_one(conn, """SELECT run_id FROM agent_runs WHERE run_id=:run
                AND role_id=:role AND role_version=:version AND owner_principal=:owner
                AND workspace_id=:workspace AND session_id=:session AND trace_id=:trace
                AND parent_run_id IS NOT NULL FOR SHARE""", params):
            raise AgentUnauthorized("invalid assignment scope")
        if body["action"] == "assign":
            execute(conn, """INSERT INTO agent_acp_task_assignments
                (owner_principal,workspace_id,run_id,task_id,role_id,role_version,resource,assigned_boot)
                VALUES(:owner,:workspace,:run,:task,:role,:version,CAST(:resource AS jsonb),:boot)
                ON CONFLICT (run_id) DO NOTHING""", params)
        elif body["action"] == "specialize":
            # Explicit trusted command only. A task-only assignment may be
            # narrowed to one concrete job or receive a validation mandate.
            # Never change task, role or an existing specialist resource.
            execute(conn, """UPDATE agent_acp_task_assignments SET resource=CAST(:resource AS jsonb)
                WHERE run_id=:run AND task_id=:task AND role_id=:role AND role_version=:version
                    AND withdrawn_at IS NULL AND resource->>0='byq_research_get'""", params)
        if not fetch_one(conn, """SELECT run_id FROM agent_acp_task_assignments
                WHERE run_id=:run AND task_id=:task AND
                    (resource=CAST(:resource AS jsonb) OR :withdraw_task)
                AND role_id=:role AND role_version=:version FOR UPDATE""",
                {**params, "withdraw_task": body["action"] == "withdraw" and task_read}):
            raise AgentConflict("task assignment mismatch")
        # Even an explicit task-only reassertion freezes the exact Gateway scope.
        if body["action"] != "withdraw":
            execute(conn, "UPDATE agent_acp_task_assignments SET auto_job=FALSE WHERE run_id=:run", params)
        if body["action"] == "withdraw":
            execute(conn, """UPDATE agent_acp_task_assignments SET withdrawn_at=CURRENT_TIMESTAMP
                WHERE run_id=:run AND withdrawn_at IS NULL""", params)
        else:
            if validation:
                require_task(conn, run, params["boot"], "byq_strategy_validate",
                             {"agent_run_id": run, "task_id": params["task"]})
            else:
                require_task(conn, run, params["boot"], *resource)
        return {"run_id": run, "status": "assigned" if body["action"] != "withdraw" else "withdrawn"}


def require_task(connection, run, boot, tool, args):
    from .agent_research import AgentUnauthorized, ROLE_BY_ID

    if not isinstance(args, dict):
        raise AgentUnauthorized("invalid task arguments")
    # Preserve durable *refusal* receipts even without an assignment. A role
    # incapable of this action cannot receive a successful authorization.
    if tool == "byq_agent_authorize" and isinstance(args.get("action"), str):
        subject = fetch_one(connection, "SELECT role_id FROM agent_runs WHERE run_id=:run", {"run": run})
        if (subject and subject["role_id"] in READ_ROLES
                and args["action"] not in ROLE_BY_ID[subject["role_id"]].allowed_tools):
            return
    active = fetch_one(connection, """SELECT * FROM agent_acp_task_assignments
        WHERE run_id=:run FOR UPDATE""", {"run": run})
    if not active:
        subject = fetch_one(connection, """SELECT r.* FROM agent_runs r
            JOIN agent_acp_native_agent_registrations b ON b.agent_run_id=r.run_id
                AND b.root_run_id=r.root_run_id AND b.parent_run_id=r.parent_run_id
            WHERE r.run_id=:run AND b.origin='subagent'
                AND b.status='bound' AND b.runtime_boot_id=:boot""", {"run": run, "boot": boot})
        if subject and subject.get("workspace_id"):
            assign_created_task(connection, subject, boot, receipt_only=True)
            active = fetch_one(connection, """SELECT * FROM agent_acp_task_assignments
                WHERE run_id=:run FOR SHARE""", {"run": run})
        if not active:
            raise AgentUnauthorized("missing task assignment")
    role = active["role_id"]
    if active["withdrawn_at"] or role not in READ_ROLES or active["role_version"] != ROLE_BY_ID[role].version:
        raise AgentUnauthorized("inactive task assignment")
    grant = fetch_one(connection, """
        SELECT q.task_id,r.owner_principal,r.workspace_id,r.session_id,r.trace_id FROM agent_runs r
        JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
        JOIN agent_acp_native_agent_registrations b ON b.agent_run_id=r.run_id
            AND b.root_run_id=t.root_run_id AND b.runtime_boot_id=:boot
            AND b.origin='subagent' AND b.depth=1 AND b.status='bound'
        JOIN agent_runs p ON p.run_id=r.parent_run_id AND p.root_run_id=t.root_run_id AND p.parent_run_id IS NULL AND b.parent_run_id=p.run_id
            AND p.authority_boot_id=:boot AND p.authority_status='active' AND p.status='active'
        JOIN product_conversations c ON c.runtime_session_id=t.session_id
            AND c.owner_principal=t.owner_principal AND c.trace_id=t.trace_id
            AND c.workspace_id=t.workspace_id AND c.status='active' AND c.execution_state IS NULL
        JOIN research_tasks q ON q.conversation_id=c.conversation_id
            AND q.owner_principal=t.owner_principal AND q.trace_id=t.trace_id
            AND q.workspace_id=t.workspace_id AND q.status <> 'cancelled'
        WHERE r.workspace_id=:workspace AND r.owner_principal=:owner
            AND q.task_id=:task AND r.run_id=:run AND r.role_id=:role AND r.role_version=:version
            AND t.status='active' AND t.authority_status='active' AND t.authority_boot_id=:boot
            AND r.status='active' AND r.authority_status='active' AND r.authority_boot_id=:boot
            AND r.workspace_id=t.workspace_id AND r.owner_principal=t.owner_principal
            AND r.session_id=t.session_id AND r.trace_id=t.trace_id FOR SHARE""",
        {"owner": active["owner_principal"], "workspace": active["workspace_id"],
         "run": run, "task": active["task_id"], "role": role, "version": active["role_version"], "boot": boot})
    if not grant:
        raise AgentUnauthorized("missing research task grant")
    action = args.get("action") if tool in ("byq_agent_authorize", "byq_agent_audit") else tool
    if active["auto_job"] and role == "market_researcher" and action == "byq_market_daily":
        cell = market_cell(connection, grant)
        if not cell or (active["resource"][0] != "byq_research_get" and active["resource"] != cell):
            raise AgentUnauthorized("missing unique market demand")
        if active["resource"] != cell:
            execute(connection, """UPDATE agent_acp_task_assignments
                SET resource=CAST(:cell AS jsonb) WHERE run_id=:run""",
                {"run": run, "cell": json.dumps(cell)})
            active["resource"] = cell
    elif (active["auto_job"] and role in RESOURCE_READS and action == RESOURCE_READS[role][0]
            and active["resource"][0] == "byq_research_get"):
        job = unique_job(connection, role, grant["task_id"], grant)
        if job:
            execute(connection, """UPDATE agent_acp_task_assignments
                SET resource=CAST(:job AS jsonb),auto_job=FALSE WHERE run_id=:run""",
                {"run": run, "job": json.dumps(job)})
            active["resource"] = job
    validation = role == "strategy_researcher" and active["resource"] == [
        "byq_strategy_validate", {"task_id": grant["task_id"]}]
    if tool in ("byq_agent_authorize", "byq_agent_audit"):
        action = args.get("action")
        if action == "byq_research_get":
            resource_type, resource_id = "research_task", grant["task_id"]
            lookup = {"entity_type": resource_type, "entity_id": resource_id}
        elif action == "byq_strategy_validate" and validation:
            resource_type, resource_id = "research_task", grant["task_id"]
            lookup = {"agent_run_id": run, "task_id": resource_id}
        elif role in RESOURCE_READS and action == RESOURCE_READS[role][0] == active["resource"][0]:
            lookup = active["resource"][1]
            resource_type, key = {
                "byq_market_daily": ("market_data", "ts_code"),
                "byq_factor_job_get": ("factor_job", "job_id"),
                "byq_optimization_get": ("optimization_job", "job_id"),
                "byq_ml_training_get": ("ml_training_run", "training_run_id"),
            }[action]
            resource_id = lookup.get(key)
        else:
            raise AgentUnauthorized("unassigned action")
        expected = dict(run_id=run, action=action, resource_type=resource_type, resource_id=resource_id)
        if tool == "byq_agent_audit":
            expected["outcome"] = args.get("outcome")
        if not resource_id or args != expected:
            raise AgentUnauthorized("authorization outside assigned resource")
        # Apply the same task and resource checks. The existing handler still
        # performs role authorization or appends the actual audit record.
        tool, args = action, lookup
    if (validation and tool == "byq_strategy_validate" and args.get("agent_run_id") == run
            and args.get("task_id") == grant["task_id"]):
        return
    if tool == "byq_research_get" and args == {"entity_type":"research_task","entity_id":grant["task_id"]}:
        return
    if (role not in RESOURCE_READS or tool != RESOURCE_READS[role][0]
            or active["resource"] != [tool, args]):
        raise AgentUnauthorized("outside assigned role or resource")
    _, table, column = RESOURCE_READS[role]
    if not table:
        if (set(args) != {"ts_code", "trade_date"}
                or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", args["ts_code"])
                or not re.fullmatch(r"[0-9]{8}", args["trade_date"])):
            raise AgentUnauthorized("single symbol and day required")
        return
    # Only identifiers from the closed server-side catalog enter the SQL text.
    if set(args) != {column} or not fetch_one(connection, f"""
            SELECT task_id FROM {table} WHERE {column}=:id AND task_id=:task
                AND owner_principal=:owner AND workspace_id=:workspace FOR SHARE""",
            {"id":args[column], "task":grant["task_id"], "owner":grant["owner_principal"],
             "workspace":grant["workspace_id"]}):
        raise AgentUnauthorized("resource outside assigned task")


def require_training_approval_scope(connection, run, tool, arguments):
    """The ML root may request or re-read only its conversation's frozen training grant."""
    from .agent_research import AgentForbidden, ROLE_BY_ID

    if (run["role_version"] != ROLE_BY_ID["ml_researcher"].version
            or run["parent_run_id"] is not None or not isinstance(arguments, dict)):
        raise AgentForbidden("invalid ML approval root")
    scope = {"session": run["session_id"], "owner": run["owner_principal"],
             "workspace": run["workspace_id"], "trace": run["trace_id"]}
    if tool == "byq_ml_training_create" and arguments.get("prepare_only") is True:
        if (not isinstance(arguments.get("task_id"), str) or "agent_approval_id" in arguments
                or not fetch_one(connection, """SELECT t.task_id FROM research_tasks t
                    JOIN product_conversations c ON c.conversation_id=t.conversation_id
                      AND c.owner_principal=t.owner_principal AND c.workspace_id=t.workspace_id
                      AND c.trace_id=t.trace_id
                    WHERE c.owner_principal=:owner AND c.workspace_id=:workspace AND c.trace_id=:trace
                      AND c.runtime_session_id=:session AND c.status='active' AND c.execution_state IS NULL
                      AND t.task_id=:task AND t.status <> 'cancelled' FOR SHARE""",
                    {**scope, "task":arguments["task_id"]})):
            raise AgentForbidden("training preparation outside active conversation")
        return
    if tool == "byq_agent_approval_request":
        if (arguments.get("run_id") != run["run_id"] or arguments.get("action") != "byq_ml_training_create"
                or arguments.get("resource_type") != "ml_training_submission"):
            raise AgentForbidden("invalid ML approval request")
        watch = arguments.get("resource_id")
    elif tool in ("byq_agent_approval_get", "byq_ml_training_create"):
        approval_id = arguments.get("approval_id" if tool == "byq_agent_approval_get" else "agent_approval_id")
        if not isinstance(approval_id, str):
            raise AgentForbidden("missing ML approval identity")
        approval = fetch_one(connection, """SELECT a.resource_id,a.status,a.execution_outcome
            FROM agent_approvals a
            JOIN agent_runs r ON r.run_id=a.run_id
            JOIN agent_acp_ml_approval_sources s ON s.watch_id=a.resource_id
              AND s.root_run_id=r.root_run_id AND s.approval_key=a.idempotency_key
            WHERE a.approval_id=:id AND a.action='byq_ml_training_create'
              AND ((:read AND r.root_run_id=:root) OR
                   (a.continuation_root_id=:root AND a.continuation_status='submitted'
                    AND r.root_run_id<>:root))
              AND a.resource_type='ml_training_submission' AND a.owner_principal=:owner
              AND r.owner_principal=:owner AND r.workspace_id=:workspace
              AND r.session_id=:session AND r.trace_id=:trace AND r.role_id='ml_researcher'
              AND r.parent_run_id IS NULL FOR SHARE""",
            {**scope, "root": run["root_run_id"], "id": approval_id, "read": tool == "byq_agent_approval_get"})
        watch = approval and approval["resource_id"]
    else:
        raise AgentForbidden("invalid ML approval tool")
    if not isinstance(watch, str):
        raise AgentForbidden("missing scoped ML submission")
    frozen = fetch_one(connection, """SELECT w.identity_json,w.idempotency_key,w.created_at
            FROM ml_training_receipt_watches w
            JOIN research_tasks t ON t.task_id=w.identity_json->>'task_id'
              AND t.owner_principal=w.owner_principal AND t.workspace_id=w.workspace_id
            JOIN product_conversations c ON c.conversation_id=t.conversation_id
              AND c.owner_principal=t.owner_principal AND c.workspace_id=t.workspace_id
              AND c.trace_id=t.trace_id
            WHERE w.watch_id=:watch AND w.owner_principal=:owner AND w.workspace_id=:workspace
              AND (NOT :request OR w.state='prepared')
              AND c.runtime_session_id=:session AND c.trace_id=:trace AND c.status='active'
              AND c.execution_state IS NULL AND t.status <> 'cancelled' FOR SHARE""",
            {**scope, "watch": watch, "request": tool == "byq_agent_approval_request"})
    if not frozen:
        raise AgentForbidden("missing scoped ML submission")

    if tool == "byq_agent_approval_get":
        return
    if tool == "byq_ml_training_create":
        if (approval["status"] != "approved" or approval["execution_outcome"] != "authorized"
                or arguments.get("idempotency_key") != frozen["idempotency_key"]
                or any(arguments.get(k) != frozen["identity_json"].get(k) for k in (
                    "task_id", "experiment_id", "stock_pool_snapshot_id", "ml_strategy_artifact_id"))):
            raise AgentForbidden("training requires the exact approved submission")
        return
    # A previously prepared watch, even in this conversation, is not evidence
    # that this root prepared it. Match the exact signed MCP argument digest
    # and require the creation transaction to fall inside its dispatch.
    from .domain_call_admission import _canonical_acp_arguments
    identity = frozen["identity_json"]
    prepared = {k: identity.get(k) for k in ("task_id", "ml_strategy_artifact_id", "stock_pool_snapshot_id")}
    if identity.get("experiment_id") is not None:
        prepared["experiment_id"] = identity["experiment_id"]
    prepared.update(prepare_only=True, idempotency_key=frozen["idempotency_key"])
    digest, _ = _canonical_acp_arguments(prepared)
    proof = fetch_one(connection, """SELECT min(mcp_request_id) AS id
        FROM agent_acp_tool_ingress_observations
        WHERE root_run_id=:root AND agent_run_id=:run AND runtime_boot_id=:boot
          AND session_id=:session AND workspace_id=:workspace AND owner_principal=:owner
          AND trace_id=:trace AND origin='root' AND tool_name='byq_ml_training_create'
          AND arguments_sha256=:digest AND status='settled' AND settlement_json->>'outcome'='settled'
          AND :created BETWEEN created_at AND settled_at HAVING count(*)=1""",
        {**scope, "root":run["root_run_id"], "run":run["run_id"], "boot":run["authority_boot_id"],
         "digest":digest, "created":frozen["created_at"]})
    if not proof:
        raise AgentForbidden("missing fresh training preparation")
    key = arguments.get("idempotency_key")
    if not isinstance(key, str) or not key.strip() or len(key) > 128:
        raise AgentForbidden("invalid ML approval key")
    binding = {"root": run["root_run_id"], "watch": watch, "id": proof["id"], "key": key.strip()}
    execute(connection, """INSERT INTO agent_acp_ml_approval_sources(root_run_id,watch_id,observation_id,approval_key)
        VALUES (:root,:watch,:id,:key) ON CONFLICT DO NOTHING""", binding)
    if not fetch_one(connection, """SELECT watch_id FROM agent_acp_ml_approval_sources
            WHERE root_run_id=:root AND watch_id=:watch AND observation_id=:id
              AND approval_key=:key FOR SHARE""", binding):
        raise AgentForbidden("ML approval root already bound")
