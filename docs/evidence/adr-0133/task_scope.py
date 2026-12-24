"""A2 only. Add a read-only child grant check to an ephemeral Backend copy."""
from pathlib import Path
import os
import shutil


READ_ROLES = ("market_researcher", "factor_researcher", "strategy_researcher",
              "backtest_analyst", "ml_researcher")


RESOURCE_READS = {
    "market_researcher": ("byq_market_daily", None, None),
    "factor_researcher": ("byq_factor_job_get", "factor_jobs", "job_id"),
    "backtest_analyst": ("byq_optimization_get", "optimization_jobs", "job_id"),
    "ml_researcher": ("byq_ml_training_get", "ml_training_runs", "training_run_id"),
}


def require_task(connection, run, boot, tool, args):
    from app.agent_research import AgentUnauthorized, ROLE_BY_ID
    from app.db import fetch_one

    if not isinstance(args, dict):
        raise AgentUnauthorized("outside read-only task grant")
    adapter = os.environ.get("PROBE_ADAPTER") == "1"
    role = "strategy_researcher"
    if adapter:
        active = fetch_one(connection, """SELECT task_id,role_id,resource FROM probe_assignments
            WHERE run_id=:run AND NOT withdrawn FOR SHARE""", {"run": run})
        if not active:
            raise AgentUnauthorized("missing or withdrawn assignment")
        role = active["role_id"]
        if role not in READ_ROLES:
            raise AgentUnauthorized("unreviewed research role")
    pinned = "AND g.role_id=r.role_id AND g.role_version=r.role_version AND g.resource=CAST(:resource AS jsonb)" if adapter else ""
    import json
    grant = fetch_one(connection, f"""
        SELECT g.task_id,r.owner_principal,r.workspace_id FROM probe_grants g
        JOIN agent_runs r ON r.run_id=g.run_id
        JOIN research_tasks t ON t.task_id=g.task_id AND t.owner_principal=r.owner_principal
            AND t.workspace_id=r.workspace_id AND t.trace_id=r.trace_id AND t.status <> 'cancelled'
        JOIN product_conversations c ON c.conversation_id=t.conversation_id
            AND c.runtime_session_id=r.session_id AND c.owner_principal=r.owner_principal
            AND c.trace_id=r.trace_id
        WHERE g.run_id=:run AND g.boot=:boot AND NOT g.revoked
            AND c.workspace_id=r.workspace_id AND c.status='active' AND c.execution_state IS NULL
            AND r.role_id=:role AND r.role_version=:version {pinned}
        FOR SHARE OF g, r, t, c""",
        {"run": run, "boot": boot, "role": role, "resource": json.dumps(active["resource"]) if adapter else None, "version": ROLE_BY_ID[role].version})
    if not grant:
        raise AgentUnauthorized("missing research task grant")
    if adapter and tool in ("byq_agent_authorize", "byq_agent_audit"):
        action = args.get("action")
        if action == "byq_research_get":
            resource_type, resource_id = "research_task", grant["task_id"]
            lookup = {"entity_type": resource_type, "entity_id": resource_id}
        elif role in RESOURCE_READS and action == RESOURCE_READS[role][0]:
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
    if tool == "byq_research_get" and args == {"entity_type":"research_task","entity_id":grant["task_id"]}:
        return
    if (not adapter or role not in RESOURCE_READS or tool != RESOURCE_READS[role][0]
            or active["resource"] != [tool, args]):
        raise AgentUnauthorized("outside assigned role or resource")
    _, table, column = RESOURCE_READS[role]
    if not table:
        import re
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


if __name__ == "__main__":
    # Keep normal binding, role, authority, settlement and abort checks intact.
    target = Path("/tmp/candidate/app")
    shutil.copytree("/app/app", target, ignore=shutil.ignore_patterns("__pycache__"))
    path = target / "domain_call_admission.py"
    source = path.read_text()
    marker = '            research_continuation = fetch_one(connection, """SELECT owner_principal,workspace_id,session_id,'
    section = source[source.index("    def observe_acp_tool_ingress("):source.index("    def abort_acp_tool_ingress_before_dispatch(")]
    if section.count(marker) != 1:
        raise RuntimeError("review Backend ingress contract")
    offset = source.index(marker, source.index(section))
    path.write_text(source[:offset] + '''            if identity["origin"] == "subagent":
                from .task_scope import require_task
                run = self._acp_tool_ingress_agent_run(
                    connection, identity, scope, tool_name, bootstrap=False)
                require_task(connection, run, identity["runtime_boot_id"], tool_name, payload["arguments"])

''' + source[offset:])
    shutil.copyfile(__file__, target / "task_scope.py")
    entry = "app.main:app"
    if os.environ.get("PROBE_ADAPTER") == "1":
        shutil.copyfile(Path(os.environ.get("PROBE_DIR", "/probe")) / "backend_entry.py", target / "backend_entry.py")
        entry = "app.backend_entry:app"
    if os.environ.get("PROBE_A3") == "1":
        import sys
        sys.path.insert(0, "/tmp/candidate")
        from app import backend_entry
        from app import main
        import uvicorn
        from packages.contracts.continuation_request import ALLOWED_MODEL, ALLOWED_PROVIDER
        main.research_store.task_ready_model_route_resolver = lambda owner: dict(provider=ALLOWED_PROVIDER, model=ALLOWED_MODEL)
        uvicorn.run(backend_entry.app, uds="/api/backend.sock", access_log=True)
        sys.exit(0)
    os.execvp("uvicorn", ["uvicorn", "--app-dir", "/tmp/candidate", entry,
                           "--host", "127.0.0.1", "--port", "8000"])
