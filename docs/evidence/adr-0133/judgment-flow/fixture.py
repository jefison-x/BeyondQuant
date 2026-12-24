"""Isolated PostgreSQL fixture for the rc4 judgment qualification probe.

Run inside the disposable Backend container. create writes a fresh synthetic
task and plan. Other commands read its JSON descriptor from stdin and use the
real Backend HTTP routes over the private Unix socket.
"""
import json
import os
import sys
from urllib.parse import urlparse
from uuid import uuid4


def create():
    from app.agent_research import AgentResearchStore
    from app.conversation_catalog import ConversationCatalogStore
    from app.research import ResearchStore
    from packages.contracts.research_execution_plan import plan_at_stage
    from packages.contracts.research_judgment import attempt_binding
    from tests.workspace_helpers import trusted_agent_context
    import hashlib

    suffix = uuid4().hex[:12]
    owner = "judgment-probe-" + suffix
    session = "session-judgment-probe-" + suffix
    trace = "trace-judgment-probe-" + suffix
    headers = trusted_agent_context(
        owner, actor="byq-product-agent-" + session, session_id=session,
        trace_id=trace, dsh_run_id="generation-judgment-probe-" + suffix)
    context = {"owner_principal": owner, "workspace_id": headers["x-byq-workspace-id"],
               "actor_principal": headers["x-byq-actor-principal"],
               "session_id": session, "trace_id": trace}
    catalog, research, agents = ConversationCatalogStore(), ResearchStore(), AgentResearchStore()
    try:
        boot = agents.current_runtime_authority()
        if not boot:
            raise RuntimeError("Start the isolated Adapter and register its boot first")
        catalog.create(owner, session, trace)
        task = research.create_task({
            "owner_principal": owner, "title": "Synthetic judgment qualification",
            "objective": "Qualify isolated judgment execution",
            "trace_id": trace, "idempotency_key": "judgment-probe-" + suffix,
        }, trusted_context=context)["task_id"]
        row = research._fetch_one("SELECT * FROM research_tasks WHERE task_id=:task", {"task": task})
        plan = plan_at_stage(
            task_id=task, owner_principal=owner, workspace_id=row["workspace_id"],
            conversation_id=row["conversation_id"], task_version=row["version"],
            stage="strategy_draft", references={"strategy_version":{"strategy_version":"artifact_" + uuid4().hex}},
            idempotency_key="judgment-plan-" + suffix, iteration=1)
        research._execute("""INSERT INTO research_execution_plans
            (task_id,owner_principal,workspace_id,conversation_id,plan_version,task_version,
             stage,iteration,status,next_action,plan,idempotency_key,request_hash,created_at,updated_at)
            VALUES (:task,:owner,:workspace,:conversation,:plan_version,:task_version,
             :stage,:iteration,:status,:next_action,:plan,:key,'test',now(),now())""",
            {"task": task, "owner": owner, "workspace": row["workspace_id"],
             "conversation": row["conversation_id"], "plan_version": plan["plan_version"],
             "task_version": plan["task_version"], "stage": plan["stage"],
             "iteration": plan["iteration"], "status": plan["status"],
             "next_action": plan["next_action"], "plan": plan, "key": plan["idempotency_key"]})
        binding = attempt_binding(plan["plan_version"], plan["stage"], plan["iteration"])
        identity = "byq-judgment-" + hashlib.sha256(f"{task}:{binding}".encode()).hexdigest()[:32]
        proposal = {"schema_version": "research-proposal.v1", "task_id": task,
                    "plan_version": plan["plan_version"], "task_version": plan["task_version"],
                    "stage": plan["stage"], "iteration": plan["iteration"],
                    "proposal_kind": "strategy_draft", "evidence_sufficient": True,
                    "escalate": False, "summary": "Synthetic strategy draft for qualification."}
        headers["x-byq-runtime-boot-id"] = boot["boot_id"]
        return {"task_id": task, "attempt": binding, "call_identity": identity,
                "headers": headers, "proposal": proposal,
                "answer": {"proposal": proposal, "durable_evidence": {"kind": "none"}}}
    finally:
        for store in (catalog, research, agents):
            store.close()


def request(command, fixture):
    import httpx
    headers = dict(fixture["headers"])
    if command == "revoke":
        from app.research import ResearchStore
        store = ResearchStore()
        try:
            task = store.get_task(fixture["task_id"])
            if (not task["owner_principal"].startswith("judgment-probe-")
                    or task["owner_principal"] != headers["x-byq-owner-principal"]
                    or task["workspace_id"] != headers["x-byq-workspace-id"]):
                raise ValueError("Only the synthetic fixture task can be revoked")
            return store.transition("research_task", fixture["task_id"], "cancelled",
                                    "revoke-" + fixture["task_id"])
        finally:
            store.close()
    if command == "cancel":
        token = os.environ["BYQ_GATEWAY_SERVICE_TOKEN"]
        headers["x-byq-actor-principal"] = headers["x-byq-owner-principal"]
        payload = {"schema_version": "byq-research-judgment-acp-cancel-intent-request.v1",
                   "idempotency_key": "cancel-" + uuid4().hex}
        route = "cancel-intent"
    else:
        token = os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"]
        payload = {"schema_version": "byq-research-judgment-acp-status.v1",
                   "call_identity": fixture["call_identity"], "attempt_binding": fixture["attempt"]}
        route = "status"
    headers["authorization"] = "Bearer " + token
    transport = httpx.HTTPTransport(uds="/api/backend.sock")
    with httpx.Client(transport=transport, base_url="http://backend", timeout=10) as client:
        response = client.post(f"/internal/research-judgment/{fixture['task_id']}/acp-root/{route}",
                               headers=headers, json=payload)
        response.raise_for_status()
        result = response.json()
    if command == "verify":
        assert result["stage_call_status"] == "completed", result
        assert result["result_receipt"] is not None, result
    return result


if __name__ == "__main__":
    url = urlparse(os.environ.get("BYQ_DATABASE_URL", ""))
    if url.hostname not in {"127.0.0.1", "localhost"} or url.path != "/byq_domain_test":
        raise SystemExit("This fixture requires the isolated local byq_domain_test database")
    command = sys.argv[1] if len(sys.argv) > 1 else "create"
    if command == "create":
        output = create()
    elif command in {"status", "cancel", "verify", "revoke"}:
        output = request(command, json.load(sys.stdin))
    else:
        raise SystemExit("Expected create, status, cancel, revoke or verify")
    print(json.dumps(output, ensure_ascii=False))
