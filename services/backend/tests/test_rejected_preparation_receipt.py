"""ADR-0141 permits re-reading one closed terminal, never closing an active root."""
import os
from copy import deepcopy

import pytest

from app import rejected_preparation_receipt as proof
from app.domain_call_admission import acp_binding_sha256 as digest


@pytest.fixture
def sample(monkeypatch):
    rows = [dict(root_run_id="root", runtime_boot_id="boot", workspace_id="w", owner_principal="owner",
                 session_id="session", trace_id="trace", actor_principal="agent", agent_run_id="run",
                 mcp_request_id="request", sequence=1, status="unknown", tool_name="byq_data_demand_create",
                 arguments_sha256="a"*64, settlement_json=dict(outcome="unknown", settlement_sha256="b"*64))]
    terminal = dict(terminal_acp_ingress_sequence=1, terminal_acp_ingress_sha256="c"*64,
                    terminal_unknown_claim_count=0, terminal_unknown_claims_sha256="d"*64)
    body = dict(schema_version=proof.SCHEMA, root_run_id="root", workspace_id="w", runtime_boot_id="boot",
                agent_run_id="run", disposition=proof.OUTCOME, tool_name="byq_data_demand_create",
                original_ingress_rows_sha256=digest({"rows": rows}), terminal_evidence=terminal,
                terminal_sequence=8, terminal_event_sha256="e"*64, raw_unknown_count=1, sequence=1,
                arguments_sha256="a"*64, settlement_sha256="b"*64, mcp_request_id="request")
    pin = digest(body)
    item = dict(root_run_id="root", status="completed", authority_status="closed", authority_boot_id="boot",
                workspace_id="w", session_id="session", trace_id="trace", owner_principal="owner",
                terminal_sequence=8, terminal_event_sha256="e"*64, **terminal,
                detail_json={"acp_control": dict(body, receipt_sha256=pin)}, run_id="run",
                actor_principal="agent", outcome=proof.OUTCOME, action=proof.ACTION,
                resource_type="runtime_root", resource_id="root")
    assert not proof._matches(item, rows)
    monkeypatch.setattr(proof, "_ACCEPTED_RECEIPT", pin)
    assert proof._matches(item, rows)
    return item, rows


@pytest.mark.parametrize("change", [
    dict(status="active"), dict(authority_status="active"), dict(terminal_unknown_claim_count=1),
    dict(terminal_sequence=9), dict(terminal_acp_ingress_sha256="f"*64), dict(root_run_id="other"),
    dict(workspace_id="other"), dict(session_id="other"), dict(trace_id="other"), dict(authority_boot_id="other"),
    dict(run_id="other"), dict(owner_principal="other"), dict(detail_json={}), dict(outcome="settled"),
])
def test_rejected_receipt_cannot_authorize_active_or_changed_scope(sample, change):
    item, rows = sample
    assert not proof._matches(dict(item, **change), rows)


def test_original_ingress_and_audit_must_match_exactly(sample):
    item, rows = sample
    assert not proof._matches(item, rows + deepcopy(rows))
    for change in (dict(status="pending"), dict(arguments_sha256="f"*64), dict(tool_name="other")):
        assert not proof._matches(item, [dict(rows[0], **change)])
    item["detail_json"]["acp_control"]["sequence"] = 2
    assert not proof._matches(item, rows)


@pytest.mark.skipif(not os.getenv("BYQ_DATABASE_URL"), reason="requires isolated PostgreSQL")
def test_replacement_after_restart_never_settles_an_active_unknown(monkeypatch):
    """Recreate the already-closed historical row only in an isolated test schema."""
    from hashlib import sha256
    from uuid import uuid4

    from app.agent_research import AgentConflict, AgentResearchStore
    from app.conversation_catalog import ConversationCatalogStore
    from app.db import execute
    from packages.contracts.agent_run_lifecycle import lifecycle_receipt
    from tests.test_acp_domain_call_proof import _bind, _observe_tool, _open_root, _settle_tool
    from tests.test_session_replacement import _request, _terminal
    from tests.workspace_helpers import trusted_product_agent_context

    ctx = trusted_product_agent_context("proof-owner", actor="byq-product-agent-proof-session",
        session_id="proof-session", trace_id="proof-trace", dsh_run_id="generation-" + uuid4().hex)
    scope = tuple(ctx["x-byq-" + k] for k in (
        "owner-principal", "workspace-id", "session-id", "trace-id", "runtime-boot-id"))
    owner, workspace, session, _, boot = scope
    store, catalog = AgentResearchStore(), ConversationCatalogStore()
    try:
        catalog.create(owner, session, "proof-trace")
        root, identity = _open_root(store, ctx, "historical-rejection", str(uuid4()))
        _bind(store, ctx, identity)
        ingress = _observe_tool(store, ctx, identity, "byq_data_demand_create", {"synthetic": True})
        _settle_tool(store, ctx, identity, ingress, outcome="unknown")
        event = lifecycle_receipt(dict(schema_version="agent-run-lifecycle.v1", root_run_id=root,
                                       sequence=2, outcome="completed"))
        audit_id = "agent_audit_" + sha256((proof.SCHEMA + root).encode("ascii")).hexdigest()[:32]
        with store._transaction() as c:
            rows = execute(c, """SELECT * FROM agent_acp_tool_ingress_observations
                                 WHERE root_run_id=:root ORDER BY sequence""", {"root": root})
            terminal = store._acp_terminal_evidence_snapshot(c, root)
            item = rows[0]
            body = dict(schema_version=proof.SCHEMA, root_run_id=root, workspace_id=workspace,
                        runtime_boot_id=boot, agent_run_id=item["agent_run_id"], disposition=proof.OUTCOME,
                        tool_name=item["tool_name"], sequence=item["sequence"], raw_unknown_count=1,
                        arguments_sha256=item["arguments_sha256"], mcp_request_id=item["mcp_request_id"],
                        settlement_sha256=item["settlement_json"]["settlement_sha256"],
                        original_ingress_rows_sha256=digest({"rows": rows}), terminal_evidence=terminal,
                        terminal_sequence=2, terminal_event_sha256=event["event_sha256"])
            pin = digest(body)
            run = execute(c, "SELECT * FROM agent_runs WHERE root_run_id=:root", {"root": root})[0]
            store._record_audit_row(run, action=proof.ACTION, outcome=proof.OUTCOME, resource_type="runtime_root",
                resource_id=root, detail={"acp_control": dict(body, receipt_sha256=pin)}, connection=c,
                audit_id=audit_id)
        monkeypatch.setattr(proof, "_ACCEPTED_RECEIPT", pin)
        with pytest.raises(AgentConflict):
            _terminal(store, scope, root)
        with store._transaction() as c:
            execute(c, """UPDATE agent_runtime_turns SET status='completed', authority_status='closed',
                terminal_sequence=2, terminal_event_sha256=:event,
                terminal_acp_ingress_sequence=:terminal_acp_ingress_sequence,
                terminal_acp_ingress_sha256=:terminal_acp_ingress_sha256,
                terminal_unknown_claim_count=:terminal_unknown_claim_count,
                terminal_unknown_claims_sha256=:terminal_unknown_claims_sha256
                WHERE root_run_id=:root""", dict(terminal, root=root, event=event["event_sha256"]))
            execute(c, """UPDATE agent_runs SET status='completed',authority_status='closed'
                WHERE root_run_id=:root""", {"root": root})
        current = store.rotate_runtime_authority(uuid4().hex)
        req = dict(schema_version="byq-session-replacement.v1", boot_id=current["boot_id"],
                   authority_epoch=current["authority_epoch"], previous_boot_id=boot,
                   previous_authority_epoch=current["authority_epoch"] - 1, root_run_id=root,
                   runtime_generation=ctx["x-byq-dsh-run-id"], sequence=2,
                   event_sha256=event["event_sha256"], binding_sha256="a"*64)
        assert _request(store, scope, req) == _request(store, scope, req)
        with store._transaction() as c:
            execute(c, "UPDATE agent_audit SET outcome='changed' WHERE audit_id=:id", {"id": audit_id})
        with pytest.raises(AgentConflict):
            _request(store, scope, req)
    finally:
        store.close()
        catalog.close()
