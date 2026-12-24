"""Synthetic trusted assignment producer. The DSH process has no DB access."""
import json
import os
import sys
import time
from pathlib import Path
from uuid import uuid4

from app.agent_research import AgentResearchStore
from app.conversation_catalog import ConversationCatalogStore
from app.research import ResearchStore
from tests.test_acp_domain_call_proof import _context, _create_task, registration_fingerprint
from resources import seed
from flow import await_adapter, control

assert __debug__ and os.environ["BYQ_DATABASE_URL"] == "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
store = AgentResearchStore()
state = Path("/tmp/native.json")
if sys.argv[1] == "seed":
    boot = await_adapter()
    control("8000/internal/runtime-authority/boot",
            {"schema_version":"byq-runtime-authority-boot.v1", "boot_id":boot},
            {"Authorization":"Bearer "+os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"]})
    role = os.environ["PROBE_ROLE"]
    ctx = _context("native")
    assert ctx["x-byq-runtime-boot-id"] == boot
    task = _create_task(ctx, ConversationCatalogStore(), ResearchStore(), "native")["task_id"]
    resource = seed(role, ctx, task)
    root, key = uuid4().hex, uuid4().hex
    fingerprint = registration_fingerprint(*[ctx["x-byq-"+field] for field in (
        "owner-principal","workspace-id","actor-principal","trace-id","session-id","dsh-run-id")], key)
    store.consume_runtime_lifecycle_event({
        "schema_version":"agent-run-lifecycle.v1","root_run_id":root,"sequence":1,
        "outcome":"active","registration_fingerprint":fingerprint},
        trusted_owner=ctx["x-byq-owner-principal"],trusted_workspace=ctx["x-byq-workspace-id"],
        trusted_session_id=ctx["x-byq-session-id"],trusted_trace_id=ctx["x-byq-trace-id"],
        trusted_boot_id=boot)
    state.write_text(json.dumps(dict(role=role, task=task, root=root, key=key, ctx=ctx, resource=resource)))
    print(state.read_text())
else:
    data = json.loads(state.read_text())
    params = dict(root=data["root"], role=data["role"], task=data["task"],
                  resource=json.dumps(data["resource"]), boot=data["ctx"]["x-byq-runtime-boot-id"])
    def wait(sql):
        for _ in range(250):
            row = store._fetch_one(sql, params)
            if row:
                return row
            time.sleep(.1)
        raise TimeoutError("missing native evidence")
    if sys.argv[1] == "assign":
        row = wait("""SELECT r.run_id FROM agent_runs r JOIN agent_acp_native_agent_registrations b
                    ON r.run_id=b.agent_run_id AND b.root_run_id=r.root_run_id
                    WHERE r.root_run_id=:root AND r.role_id=:role AND b.origin='subagent'
                      AND b.depth=1 AND b.status='bound' AND b.runtime_boot_id=:boot""")
        params["run"] = row["run_id"]
        from flow import assignment
        assignment(data["ctx"], params["run"], data["task"], data["role"], data["resource"])
    elif sys.argv[1] == "withdraw":
        params["tool"] = "byq_agent_audit"
        row = wait("""SELECT o.agent_run_id FROM agent_acp_tool_ingress_observations o
                    JOIN agent_acp_task_assignments g ON g.run_id=o.agent_run_id
                    WHERE o.root_run_id=:root AND o.tool_name=:tool AND o.status='settled'""")
        params["run"] = row["agent_run_id"]
        from flow import assignment
        assignment(data["ctx"], params["run"], data["task"], data["role"], data["resource"], "withdraw")
    else:
        raise ValueError()
store.close()
