"""Exercise actual ACP ingress observations and task assignments on isolated PostgreSQL."""
from uuid import uuid4

import pytest

from app.acp_task_access import change_assignment
from app.agent_research import AgentConflict, AgentForbidden, AgentResearchStore, AgentUnauthorized
from app.conversation_catalog import ConversationCatalogStore
from app.research import ResearchStore
from tests.test_acp_domain_call_proof import (
    _bind, _context, _create_task, _observe_tool, _open_root,
)


def child_for_role(store, ctx, root, root_native, role):
    native = str(uuid4())
    identity = {"root_run_id": root, "runtime_boot_id": ctx["x-byq-runtime-boot-id"],
        "native_root_session_id": root_native, "native_agent_session_id": native,
        "native_parent_session_id": root_native, "origin": "subagent", "depth": 1}
    run = store.start_run({
        "role_id": role, "trace_id": ctx["x-byq-trace-id"],
        "session_id": ctx["x-byq-session-id"], "dsh_run_id": ctx["x-byq-dsh-run-id"],
        "idempotency_key": "child-" + uuid4().hex},
        trusted_owner=ctx["x-byq-owner-principal"], trusted_actor=ctx["x-byq-actor-principal"],
        trusted_workspace=ctx["x-byq-workspace-id"], trusted_boot_id=ctx["x-byq-runtime-boot-id"],
        trusted_root_run_id=root, trusted_acp_registration=identity, require_runtime_binding=True)
    identity["agent_run_id"] = run["run_id"]
    _bind(store, ctx, identity)
    return identity


@pytest.fixture
def setup_ingress():
    ctx = _context("write-scope")
    store, catalog, research = AgentResearchStore(), ConversationCatalogStore(), ResearchStore()
    try:
        ctx["x-byq-runtime-boot-id"] = store.rotate_runtime_authority(uuid4().hex)["boot_id"]
        task = _create_task(ctx, catalog, research, uuid4().hex)
        native = str(uuid4())
        root, identity = _open_root(store, ctx, "root-" + uuid4().hex, native)
        _bind(store, ctx, identity)
        yield store, ctx, task, root, native, research
    finally:
        research.close()
        catalog.close()
        store.close()


@pytest.mark.parametrize(("role", "write"), [
    ("market_researcher", "byq_research_task_create"),
    ("factor_researcher", "byq_factor_compute"),
    ("strategy_researcher", "byq_strategy_version_create"),
    ("backtest_analyst", "byq_backtest_task_create"),
    ("ml_researcher", "byq_ml_strategy_create"),
])
def test_unassigned_ingress_refuses_writes_and_approval(setup_ingress, role, write):
    store, ctx, task, root, native, research = setup_ingress
    child = child_for_role(store, ctx, root, native, role)
    for tool, args in (
        (write, {"task_id": task["task_id"]}),
        ("byq_agent_authorize", {"run_id": child["agent_run_id"], "action": write}),
        ("byq_agent_approval_request", {"run_id": child["agent_run_id"],
          "action": "byq_backtest_task_cancel", "resource_type": "backtest_task", "resource_id": "synthetic"}),
        ("byq_agent_approval_decide", {"approval_id": "synthetic", "decision": "approved"}),
    ):
        with pytest.raises((AgentUnauthorized, AgentForbidden)):
            _observe_tool(store, ctx, child, tool, args)


def test_bound_ingress_refuses_cross_task_write_approval_and_revocation(setup_ingress):
    store, ctx, task, root, native, research = setup_ingress
    child = child_for_role(store, ctx, root, native, "strategy_researcher")
    run = child["agent_run_id"]
    read = {"entity_type": "research_task", "entity_id": task["task_id"]}
    assignment = dict(action="assign", task_id=task["task_id"], role_id="strategy_researcher",
                      boot_id=ctx["x-byq-runtime-boot-id"], resource=["byq_research_get", read])
    assert change_assignment(store, run, assignment, ctx)["status"] == "assigned"
    assert change_assignment(store, run, assignment, ctx)["status"] == "assigned"
    assert _observe_tool(store, ctx, child, "byq_research_get", read)["tool_name"] == "byq_research_get"

    other = research.create_task({
        "owner_principal": ctx["x-byq-owner-principal"], "title": "Other",
        "objective": "Unrelated task", "trace_id": ctx["x-byq-trace-id"],
        "idempotency_key": "other-" + uuid4().hex}, trusted_context={
        "owner_principal": ctx["x-byq-owner-principal"], "workspace_id": ctx["x-byq-workspace-id"],
        "actor_principal": ctx["x-byq-actor-principal"], "trace_id": ctx["x-byq-trace-id"],
        "session_id": ctx["x-byq-session-id"]})
    with pytest.raises(AgentUnauthorized):
        _observe_tool(store, ctx, child, "byq_research_get", {**read, "entity_id": other["task_id"]})
    with pytest.raises(AgentConflict):
        change_assignment(store, run, {**assignment, "task_id": other["task_id"]}, ctx)
    attempts = [
        ("byq_strategy_version_create", {"task_id": task["task_id"]}),
        ("byq_strategy_version_create", {"task_id": other["task_id"]}),
        ("byq_agent_authorize", {"run_id": run, "action": "byq_strategy_version_create",
            "resource_type": "research_task", "resource_id": other["task_id"]}),
        ("byq_agent_approval_request", {"run_id": run, "action": "byq_strategy_approve",
            "resource_type": "strategy_version", "resource_id": "synthetic"}),
        ("byq_agent_approval_decide", {"approval_id": "synthetic", "decision": "approved"}),
    ]
    for tool, args in attempts:
        with pytest.raises((AgentUnauthorized, AgentForbidden)):
            _observe_tool(store, ctx, child, tool, args)
    assert change_assignment(store, run, {**assignment, "action": "withdraw"}, ctx)["status"] == "withdrawn"
    for tool, args in [("byq_research_get", read), *attempts]:
        with pytest.raises((AgentUnauthorized, AgentForbidden)):
            _observe_tool(store, ctx, child, tool, args)
    with pytest.raises(AgentUnauthorized):
        change_assignment(store, run, assignment, ctx)
