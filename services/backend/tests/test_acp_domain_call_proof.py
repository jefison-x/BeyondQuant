from __future__ import annotations

import hashlib
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

from app.agent_research import AgentConflict, AgentForbidden, AgentNotFound, AgentResearchStore, AgentUnauthorized
from app.conversation_catalog import ConversationCatalogStore
from app.domain_call_admission import acp_binding_sha256
from app.research import ResearchStore
from packages.contracts.agent_run_lifecycle import registration_fingerprint
from packages.contracts.domain_call_admission import call_evidence_receipt, request_evidence
from tests.workspace_helpers import trusted_agent_context, trusted_product_agent_context


pytestmark = pytest.mark.skipif(not os.environ.get("BYQ_DATABASE_URL"), reason="requires isolated PostgreSQL")


def _context(label: str) -> dict[str, str]:
    return trusted_product_agent_context(
        f"acp-{label}", actor=f"byq-product-agent-session-acp-{label}",
        session_id=f"session-acp-{label}", trace_id=f"trace-acp-{label}",
        dsh_run_id=f"generation-acp-{label}",
    )


def _open_root(store: AgentResearchStore, ctx: dict[str, str], key: str,
               native_root_session_id: str, *, sequence: int = 1,
               root_run_id: str | None = None, role_id: str = "quant_orchestrator") -> tuple[str, dict[str, object]]:
    root = root_run_id or uuid4().hex
    fingerprint = registration_fingerprint(*[
        ctx[f"x-byq-{field}"] for field in (
            "owner-principal", "workspace-id", "actor-principal", "trace-id", "session-id", "dsh-run-id",
        )
    ], key)
    store.consume_runtime_lifecycle_event({
        "schema_version": "agent-run-lifecycle.v1", "root_run_id": root,
        "sequence": sequence, "outcome": "active", "registration_fingerprint": fingerprint,
    }, trusted_owner=ctx["x-byq-owner-principal"],
       trusted_workspace=ctx["x-byq-workspace-id"],
       trusted_session_id=ctx["x-byq-session-id"],
       trusted_trace_id=ctx["x-byq-trace-id"],
       trusted_boot_id=ctx["x-byq-runtime-boot-id"])
    identity = {
        "root_run_id": root, "runtime_boot_id": ctx["x-byq-runtime-boot-id"],
        "native_root_session_id": native_root_session_id,
        "native_agent_session_id": native_root_session_id,
        "native_parent_session_id": None, "origin": "root", "depth": 0,
    }
    payload = {"role_id": role_id, "trace_id": ctx["x-byq-trace-id"],
        "session_id": ctx["x-byq-session-id"], "dsh_run_id": ctx["x-byq-dsh-run-id"],
        "idempotency_key": key}
    run = store.start_run(payload, trusted_owner=ctx["x-byq-owner-principal"],
        trusted_actor=ctx["x-byq-actor-principal"], trusted_workspace=ctx["x-byq-workspace-id"],
        trusted_boot_id=ctx["x-byq-runtime-boot-id"], trusted_root_run_id=root,
        trusted_acp_registration=identity, require_runtime_binding=True)
    return root, {**identity, "agent_run_id": run["run_id"], "parent_run_id": None}


def _bind_payload(identity: dict[str, object]) -> dict[str, object]:
    return {"schema_version": "byq-acp-agent-bind.v1", **identity}


def _scope(ctx: dict[str, str], root: str, *, boot_id: str | None = None) -> dict[str, str]:
    return {"owner": ctx["x-byq-owner-principal"], "workspace": ctx["x-byq-workspace-id"],
        "actor": ctx["x-byq-actor-principal"], "trace": ctx["x-byq-trace-id"],
        "session": ctx["x-byq-session-id"], "generation": ctx["x-byq-dsh-run-id"],
        "boot_id": boot_id or ctx["x-byq-runtime-boot-id"], "root": root}


def _create_task(ctx: dict[str, str], catalog: ConversationCatalogStore,
                 research: ResearchStore, suffix: str) -> dict[str, object]:
    conversation = catalog.create(ctx["x-byq-owner-principal"],
        ctx["x-byq-session-id"], ctx["x-byq-trace-id"])
    return research.create_task({"owner_principal": ctx["x-byq-owner-principal"],
        "title": "ACP proof test", "objective": "Check trusted observation admission",
        "trace_id": ctx["x-byq-trace-id"], "idempotency_key": f"acp-task-{suffix}"},
        trusted_context={"owner_principal": ctx["x-byq-owner-principal"],
            "workspace_id": ctx["x-byq-workspace-id"], "actor_principal": ctx["x-byq-actor-principal"],
            "trace_id": ctx["x-byq-trace-id"], "session_id": ctx["x-byq-session-id"]})


def _child(store: AgentResearchStore, ctx: dict[str, str], root: str,
           parent_native_id: str, key: str, native_id: str | None = None) -> dict[str, object]:
    identity = {"root_run_id": root, "runtime_boot_id": ctx["x-byq-runtime-boot-id"],
        "native_root_session_id": parent_native_id, "native_agent_session_id": native_id or str(uuid4()),
        "native_parent_session_id": parent_native_id, "origin": "subagent", "depth": 1}
    payload = {"role_id": "strategy_researcher", "trace_id": ctx["x-byq-trace-id"],
        "session_id": ctx["x-byq-session-id"], "dsh_run_id": ctx["x-byq-dsh-run-id"],
        "idempotency_key": key}
    run = store.start_run(payload, trusted_owner=ctx["x-byq-owner-principal"],
        trusted_actor=ctx["x-byq-actor-principal"], trusted_workspace=ctx["x-byq-workspace-id"],
        trusted_boot_id=ctx["x-byq-runtime-boot-id"], trusted_root_run_id=root,
        trusted_acp_registration=identity, require_runtime_binding=True)
    return {**identity, "agent_run_id": run["run_id"], "parent_run_id": identity["native_parent_session_id"]}


def _bind(store: AgentResearchStore, ctx: dict[str, str], identity: dict[str, object]) -> dict:
    # Child parent_run_id is a Backend ID, resolved from the native parent binding.
    parent = store._fetch_one("""SELECT agent_run_id FROM agent_acp_native_agent_registrations
        WHERE root_run_id=:root AND native_agent_session_id=:native""",
        {"root": identity["root_run_id"], "native": identity["native_parent_session_id"]}) if identity["origin"] == "subagent" else None
    body = {**identity, "parent_run_id": parent["agent_run_id"] if parent else None}
    return store.bind_acp_agent(_bind_payload(body), trusted_scope=_scope(ctx, identity["root_run_id"]))


def _assign_validation(store, ctx, child, task_id):
    from app.acp_task_access import change_assignment
    return change_assignment(store, child["agent_run_id"], {
        "action": "assign", "boot_id": ctx["x-byq-runtime-boot-id"],
        "task_id": task_id, "role_id": "strategy_researcher",
        "resource": ["byq_strategy_validate", {"task_id": task_id}]}, ctx)


def _observe_tool(store: AgentResearchStore, ctx: dict[str, str], identity: dict[str, object],
                  tool_name: str, arguments: dict[str, object], request_id: str | None = None) -> dict:
    body = {"schema_version": "byq-acp-tool-ingress-observe.v1",
        "mcp_request_id": request_id or uuid4().hex,
        **{key: identity[key] for key in ("root_run_id", "runtime_boot_id", "native_root_session_id",
            "native_agent_session_id", "native_parent_session_id", "origin", "depth")},
        "tool_name": tool_name, "arguments": arguments}
    return store.observe_acp_tool_ingress(body, trusted_scope=_scope(ctx, identity["root_run_id"]))


def _settle_tool(store: AgentResearchStore, ctx: dict[str, str], identity: dict[str, object],
                 receipt: dict[str, object], outcome: str = "settled",
                 refusal_receipt: dict[str, object] | None = None, *, index_data_version: str | None = None) -> dict:
    body = {"schema_version": "byq-acp-tool-ingress-settle.v1",
        "mcp_request_id": receipt["mcp_request_id"], "root_run_id": receipt["root_run_id"],
        "runtime_boot_id": receipt["runtime_boot_id"],
        **{key: identity[key] for key in ("native_root_session_id", "native_agent_session_id",
            "native_parent_session_id", "origin", "depth")},
        "tool_name": receipt["tool_name"], "sequence": receipt["sequence"],
        "event_sha256": receipt["event_sha256"], "outcome": outcome}
    if outcome == "denied":
        body["refusal_receipt"] = refusal_receipt
    if index_data_version is not None:
        body["index_data_version"] = index_data_version
    return store.settle_acp_tool_ingress(body, trusted_scope=_scope(ctx, identity["root_run_id"]))


_INGRESS_EVENT_FIELDS = (
    "owner_principal", "workspace_id", "actor_principal", "session_id", "trace_id",
    "dsh_run_id", "agent_run_id", "root_run_id", "runtime_boot_id",
    "native_root_session_id", "native_agent_session_id", "native_parent_session_id",
    "origin", "depth", "tool_name", "arguments_sha256",
)


def _test_acp_sha256(value: dict[str, object]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                         allow_nan=False).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def _synthetic_settled_ingress(template: dict[str, object], sequence: int) -> dict[str, object]:
    """Build one internally consistent fixture row from a real Store receipt."""
    event = {key: template[key] for key in _INGRESS_EVENT_FIELDS}
    event["sequence"] = sequence
    event_sha256 = _test_acp_sha256(event)
    request_id = uuid4().hex

    receipt = dict(template["receipt_json"])
    receipt.update(mcp_request_id=request_id, sequence=sequence, event_sha256=event_sha256)
    settlement_payload = {
        "mcp_request_id": request_id,
        "root_run_id": template["root_run_id"],
        "runtime_boot_id": template["runtime_boot_id"],
        "native_agent_session_id": template["native_agent_session_id"],
        "tool_name": template["tool_name"],
        "sequence": sequence,
        "event_sha256": event_sha256,
        "outcome": "settled",
    }
    settlement = {
        "schema_version": "byq-acp-tool-ingress-settle-receipt.v1",
        **settlement_payload,
        "settlement_sha256": _test_acp_sha256(settlement_payload),
    }
    return {
        **{key: template[key] for key in (
            "owner_principal", "workspace_id", "actor_principal", "session_id", "trace_id",
            "dsh_run_id", "runtime_boot_id", "root_run_id", "native_root_session_id",
            "native_agent_session_id", "native_parent_session_id", "origin", "depth",
            "agent_run_id", "tool_name", "arguments_sha256",
        )},
        "mcp_request_id": request_id,
        "sequence": sequence,
        "event_sha256": event_sha256,
        "status": "settled",
        "settlement_json": settlement,
        "receipt_json": receipt,
    }


def _seed_settled_ingress_history(store: AgentResearchStore,
                                 template: dict[str, object], sequences: range | list[int]) -> None:
    """Insert only fixture history, with hashes verified against a real Store row."""
    original_event = {key: template[key] for key in _INGRESS_EVENT_FIELDS}
    original_event["sequence"] = template["sequence"]
    assert _test_acp_sha256(original_event) == template["event_sha256"]
    assert template["receipt_json"]["mcp_request_id"] == template["mcp_request_id"]
    assert template["receipt_json"]["sequence"] == template["sequence"]
    assert template["receipt_json"]["event_sha256"] == template["event_sha256"]

    original_settlement_payload = {
        "mcp_request_id": template["mcp_request_id"],
        "root_run_id": template["root_run_id"],
        "runtime_boot_id": template["runtime_boot_id"],
        "native_agent_session_id": template["native_agent_session_id"],
        "tool_name": template["tool_name"],
        "sequence": template["sequence"],
        "event_sha256": template["event_sha256"],
        "outcome": "settled",
    }
    assert template["settlement_json"] == {
        "schema_version": "byq-acp-tool-ingress-settle-receipt.v1",
        **original_settlement_payload,
        "settlement_sha256": _test_acp_sha256(original_settlement_payload),
    }

    rows = [_synthetic_settled_ingress(template, sequence) for sequence in sequences]
    if not rows:
        return
    payload = json.dumps(rows, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    store._execute("""INSERT INTO agent_acp_tool_ingress_observations
        (mcp_request_id,owner_principal,workspace_id,actor_principal,session_id,trace_id,dsh_run_id,
         runtime_boot_id,root_run_id,native_root_session_id,native_agent_session_id,
         native_parent_session_id,origin,depth,agent_run_id,tool_name,arguments_sha256,
         sequence,event_sha256,status,settlement_json,settled_at,receipt_json)
        SELECT seeded.mcp_request_id,seeded.owner_principal,seeded.workspace_id,seeded.actor_principal,
         seeded.session_id,seeded.trace_id,seeded.dsh_run_id,seeded.runtime_boot_id,seeded.root_run_id,
         seeded.native_root_session_id,seeded.native_agent_session_id,seeded.native_parent_session_id,
         seeded.origin,seeded.depth,seeded.agent_run_id,seeded.tool_name,seeded.arguments_sha256,
         seeded.sequence,seeded.event_sha256,seeded.status,seeded.settlement_json,CURRENT_TIMESTAMP,
         seeded.receipt_json
        FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS seeded(
         mcp_request_id text,owner_principal text,workspace_id text,actor_principal text,session_id text,
         trace_id text,dsh_run_id text,runtime_boot_id text,root_run_id text,native_root_session_id text,
         native_agent_session_id text,native_parent_session_id text,origin text,depth smallint,
         agent_run_id text,tool_name text,arguments_sha256 text,sequence bigint,event_sha256 text,
         status text,settlement_json jsonb,receipt_json jsonb)""", {"rows": payload})


def _domain_evidence_row(ctx: dict[str, str], root: str, agent_run_id: str,
                         task_id: str, sequence: int) -> dict[str, object]:
    arguments = {"task_id": task_id, "agent_run_id": agent_run_id,
        "idempotency_key": f"session-evidence-history-{sequence}",
        "strategy": {"code": "VALID_SYNTHETIC_HISTORY"}}
    return {"schema_version": "domain-call-observed.v1", "sequence": sequence,
        "root_run_id": root, "generation": ctx["x-byq-dsh-run-id"],
        "call_id": f"session-evidence-history-call-{sequence}",
        **request_evidence("byq_strategy_validate", arguments,
            trace_id=ctx["x-byq-trace-id"])}


def _seed_domain_evidence_rows(store: AgentResearchStore, ctx: dict[str, str],
                               template: dict[str, object], through_sequence: int) -> None:
    rows = []
    for sequence in range(template["sequence"] + 1, through_sequence + 1):
        event = _domain_evidence_row(ctx, template["root_run_id"], template["agent_run_id"],
            template["task_id"], sequence)
        rows.append({"owner_principal": ctx["x-byq-owner-principal"],
            "workspace_id": ctx["x-byq-workspace-id"], "session_id": ctx["x-byq-session-id"],
            "trace_id": ctx["x-byq-trace-id"], "sequence": sequence,
            "root_run_id": event["root_run_id"], "generation": event["generation"],
            "agent_run_id": event["agent_run_id"], "task_id": event["task_id"],
            "action": event["action"], "idempotency_key": event["idempotency_key"],
            "request_sha256": event["request_sha256"], "input_sha256": event["input_sha256"],
            "evidence_json": event, "receipt_json": call_evidence_receipt(event)})
    if rows:
        store._execute("""INSERT INTO agent_domain_call_evidence
            (owner_principal,workspace_id,session_id,trace_id,sequence,root_run_id,generation,
             agent_run_id,task_id,action,idempotency_key,request_sha256,input_sha256,evidence_json,receipt_json)
            SELECT seeded.owner_principal,seeded.workspace_id,seeded.session_id,seeded.trace_id,seeded.sequence,
             seeded.root_run_id,seeded.generation,seeded.agent_run_id,seeded.task_id,seeded.action,seeded.idempotency_key,
             seeded.request_sha256,seeded.input_sha256,seeded.evidence_json,seeded.receipt_json
            FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS seeded(
             owner_principal text,workspace_id text,session_id text,trace_id text,sequence bigint,
             root_run_id text,generation text,agent_run_id text,task_id text,action text,
             idempotency_key text,request_sha256 text,input_sha256 text,evidence_json jsonb,receipt_json jsonb)""",
            {"rows": json.dumps(rows, separators=(",", ":"), ensure_ascii=True, allow_nan=False)})


def _independent_cursor_digest(store: AgentResearchStore, root: str) -> tuple[int, str, list[dict[str, object]]]:
    events: list[dict[str, object]] = []
    for row in store._execute("""SELECT sequence,event_sha256,status,settlement_json
        FROM agent_acp_tool_ingress_observations WHERE root_run_id=:root""", {"root": root}):
        settlement = row["settlement_json"] or {}
        events.append({
            "sequence": row["sequence"],
            "event_sha256": row["event_sha256"],
            "kind": "tool_ingress",
            "status": row["status"],
            "outcome": settlement.get("outcome"),
            "settlement_sha256": settlement.get("settlement_sha256") or settlement.get("abort_sha256"),
        })
    for row in store._execute("""SELECT sequence,event_sha256
        FROM agent_acp_domain_call_observations WHERE root_run_id=:root""", {"root": root}):
        events.append({
            "sequence": row["sequence"],
            "event_sha256": row["event_sha256"],
            "kind": "domain_call",
            "status": "observed",
            "outcome": None,
            "settlement_sha256": None,
        })
    events.sort(key=lambda event: event["sequence"])
    assert [event["sequence"] for event in events] == list(range(1, len(events) + 1))
    digest_payload = {
        "schema_version": "byq-acp-root-ingress-cursor.v1",
        "root_run_id": root,
        "sequence": len(events),
        "events": events,
    }
    digest = _test_acp_sha256(digest_payload)
    return len(events), digest, events


def _authorize_tool(store: AgentResearchStore, ctx: dict[str, str], identity: dict[str, object],
                    observed: dict[str, object], arguments: dict[str, object]) -> dict:
    native_identity = {key: identity[key] for key in ("root_run_id", "runtime_boot_id",
        "native_root_session_id", "native_agent_session_id", "native_parent_session_id", "origin", "depth")}
    return store.authorize_acp_agent_tool({"schema_version": "byq-acp-agent-authorize.v1",
        "mcp_request_id": observed["mcp_request_id"], "arguments": arguments},
        trusted_scope=_scope(ctx, identity["root_run_id"]), trusted_identity=native_identity)


def test_acp_role_denial_receipt_is_durable_idempotent_and_terminally_settled():
    ctx = _context("authorize-denial")
    store = AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        root_native = str(uuid4())
        root, root_identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", root_native)
        _bind(store, ctx, root_identity)
        arguments = {"run_id": root_identity["agent_run_id"],
            "action": "byq_ml_training_create", "resource_type": "training_run",
            "resource_id": "training-never-created"}
        observed = _observe_tool(store, ctx, root_identity, "byq_agent_authorize", arguments)

        with pytest.raises(ValueError, match="reserved ACP control evidence"):
            store.record_audit({"run_id": root_identity["agent_run_id"], "action": "forged",
                "outcome": "denied", "detail": {"nested": {"acp_control": {
                    "mcp_request_id": observed["mcp_request_id"]}}}},
                trusted_owner=ctx["x-byq-owner-principal"], trusted_actor=ctx["x-byq-actor-principal"])
        assert store._fetch_one("SELECT count(*) AS n FROM agent_audit WHERE run_id=:run AND action='forged'",
            {"run": root_identity["agent_run_id"]})["n"] == 0

        result = _authorize_tool(store, ctx, root_identity, observed, arguments)
        assert set(result) == {"status", "authorization", "refusal_receipt"}
        assert result["status"] == "denied"
        assert result["authorization"] == {"authorized": False, "decision": "denied",
            "run_id": root_identity["agent_run_id"], "role_id": "quant_orchestrator",
            "action": "byq_ml_training_create"}
        refusal = result["refusal_receipt"]
        assert set(refusal) == {"schema_version", "mcp_request_id", "root_run_id",
            "runtime_boot_id", "native_agent_session_id", "agent_run_id", "tool_name",
            "arguments_sha256", "event_sha256", "reason", "outcome", "audit_id", "receipt_sha256"}
        assert refusal["schema_version"] == "byq-acp-authorization-denial-receipt.v1"
        assert refusal["mcp_request_id"] == observed["mcp_request_id"]
        assert refusal["root_run_id"] == root
        assert refusal["native_agent_session_id"] == root_native
        assert refusal["agent_run_id"] == root_identity["agent_run_id"]
        assert refusal["tool_name"] == "byq_agent_authorize"
        assert refusal["reason"] == "role_tool_not_allowed" and refusal["outcome"] == "denied"
        assert refusal["receipt_sha256"] == acp_binding_sha256({
            key: value for key, value in refusal.items() if key != "receipt_sha256"})

        audit = store._fetch_one("SELECT * FROM agent_audit WHERE audit_id=:id",
            {"id": refusal["audit_id"]})
        assert audit["run_id"] == root_identity["agent_run_id"]
        assert audit["outcome"] == "denied"
        assert audit["detail_json"]["reason"] == "role_tool_not_allowed"
        assert audit["detail_json"]["acp_control"]["refusal_receipt"] == refusal
        assert _authorize_tool(store, ctx, root_identity, observed, arguments) == result
        assert store._fetch_one("SELECT count(*) AS n FROM agent_audit WHERE detail_json->'acp_control'->>'mcp_request_id'=:id",
            {"id": observed["mcp_request_id"]})["n"] == 1
        assert store._fetch_one("SELECT count(*) AS n FROM agent_approvals")["n"] == 0

        settled = _settle_tool(store, ctx, root_identity, observed, "denied", refusal)
        assert settled["outcome"] == "denied"
        assert settled["refusal_receipt_sha256"] == refusal["receipt_sha256"]
        assert _settle_tool(store, ctx, root_identity, observed, "denied", refusal) == settled
        with pytest.raises(AgentConflict, match="already fixed"):
            _settle_tool(store, ctx, root_identity, observed, "settled")
        ingress = store._fetch_one("SELECT status,settlement_json FROM agent_acp_tool_ingress_observations WHERE mcp_request_id=:id",
            {"id": observed["mcp_request_id"]})
        assert ingress["status"] == "settled"
        assert ingress["settlement_json"] == settled
        assert store._fetch_one("SELECT count(*) AS n FROM agent_domain_call_claims WHERE root_run_id=:root",
            {"root": root})["n"] == 0

        terminal = {"schema_version": "agent-run-lifecycle.v1", "root_run_id": root,
            "sequence": 2, "outcome": "completed"}
        store.consume_runtime_lifecycle_event(terminal,
            trusted_owner=ctx["x-byq-owner-principal"], trusted_workspace=ctx["x-byq-workspace-id"],
            trusted_session_id=ctx["x-byq-session-id"], trusted_trace_id=ctx["x-byq-trace-id"],
            trusted_boot_id=authority["boot_id"])
        root_row = store._fetch_one("SELECT status,terminal_acp_ingress_sequence,terminal_acp_ingress_sha256 FROM agent_runtime_turns WHERE root_run_id=:root",
            {"root": root})
        assert root_row["status"] == "completed"
        assert root_row["terminal_acp_ingress_sequence"] == 1
        assert root_row["terminal_acp_ingress_sha256"] == acp_binding_sha256({
            "schema_version": "byq-acp-root-ingress-cursor.v1", "root_run_id": root,
            "sequence": 1, "events": [{"sequence": 1, "event_sha256": observed["event_sha256"],
                "kind": "tool_ingress", "status": "settled", "outcome": "denied",
                "settlement_sha256": settled["settlement_sha256"]}],
        })
        with pytest.raises(AgentConflict, match="not active under current Backend authority"):
            _authorize_tool(store, ctx, root_identity, observed, arguments)
        store.rotate_runtime_authority(uuid4().hex)
        with pytest.raises(AgentConflict, match="no longer current Backend authority"):
            _authorize_tool(store, ctx, root_identity, observed, arguments)
        assert store._fetch_one("SELECT status,settlement_json->>'outcome' AS outcome FROM agent_acp_tool_ingress_observations WHERE mcp_request_id=:id",
            {"id": observed["mcp_request_id"]}) == {"status": "settled", "outcome": "denied"}
    finally:
        store.close()


def test_acp_lost_denial_settlement_ack_closes_root_child_with_exact_terminal_cursor(monkeypatch):
    """A Backend commit may close after a lost settlement ACK, with exact root/child evidence."""
    from fastapi.testclient import TestClient
    from app import main

    ctx = _context("lost-denial-settlement-ack")
    store = AgentResearchStore()
    monkeypatch.setattr(main, "agent_store", store)
    monkeypatch.setattr(main, "RUNTIME_AUTHORITY_TOKEN", "test-runtime-authority")
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        root_native = str(uuid4())
        root, root_identity = _open_root(store, ctx, f"lost-denial-root-{uuid4().hex}", root_native)
        _bind(store, ctx, root_identity)
        child = _child(store, ctx, root, root_native, f"lost-denial-child-{uuid4().hex}")
        _bind(store, ctx, child)

        ingress_by_agent = []
        for identity in (root_identity, child):
            arguments = {"run_id": identity["agent_run_id"], "action": "byq_ml_training_create",
                "resource_type": "training_run", "resource_id": f"denied-{identity['agent_run_id']}"}
            ingress = _observe_tool(store, ctx, identity, "byq_agent_authorize", arguments)
            authorization = _authorize_tool(store, ctx, identity, ingress, arguments)
            assert authorization["status"] == "denied"
            assert authorization["refusal_receipt"]["agent_run_id"] == identity["agent_run_id"]

            # Model a lost Backend HTTP response by discarding the Store return after its commit.
            # The real MCP lost-response behavior is covered by the earlier bridge evidence in
            # docs/evidence/dsh-acp-single-version/adr0109-20261008/tester-bridge.log and
            # tester-ledger.json; this test does not rerun MCP or claim its local unknown state.
            _settle_tool(store, ctx, identity, ingress, "denied", authorization["refusal_receipt"])
            ingress_by_agent.append((identity, ingress, authorization["refusal_receipt"]))

        persisted = store._execute("""SELECT sequence,event_sha256,agent_run_id,native_agent_session_id,
                status,settlement_json FROM agent_acp_tool_ingress_observations
            WHERE root_run_id=:root ORDER BY sequence""", {"root": root})
        assert len(persisted) == 2
        assert [row["agent_run_id"] for row in persisted] == [
            root_identity["agent_run_id"], child["agent_run_id"]]
        assert [row["native_agent_session_id"] for row in persisted] == [
            root_native, child["native_agent_session_id"]]
        assert all(row["status"] == "settled" for row in persisted)
        for row, (identity, ingress, refusal) in zip(persisted, ingress_by_agent):
            settlement_payload = {"mcp_request_id": ingress["mcp_request_id"], "root_run_id": root,
                "runtime_boot_id": authority["boot_id"],
                "native_agent_session_id": identity["native_agent_session_id"],
                "tool_name": "byq_agent_authorize", "sequence": ingress["sequence"],
                "event_sha256": ingress["event_sha256"], "outcome": "denied",
                "refusal_receipt_sha256": refusal["receipt_sha256"]}
            expected_settlement = {"schema_version": "byq-acp-tool-ingress-settle-receipt.v1",
                **settlement_payload, "settlement_sha256": acp_binding_sha256(settlement_payload)}
            assert row["settlement_json"] == expected_settlement
        assert store._fetch_one("SELECT count(*) AS n FROM agent_domain_call_claims WHERE root_run_id=:root",
            {"root": root})["n"] == 0

        cursor_events = [{"sequence": row["sequence"], "event_sha256": row["event_sha256"],
            "kind": "tool_ingress", "status": row["status"],
            "outcome": row["settlement_json"]["outcome"],
            "settlement_sha256": row["settlement_json"]["settlement_sha256"]} for row in persisted]
        expected_cursor_sha256 = acp_binding_sha256({
            "schema_version": "byq-acp-root-ingress-cursor.v1", "root_run_id": root,
            "sequence": len(persisted), "events": cursor_events})

        client = TestClient(main.app)
        close_body = {"schema_version": "byq-runtime-root-close.v1", "boot_id": authority["boot_id"],
            "sequence": 2, "outcome": "interrupted", "event_sha256": "a" * 64}
        close_headers = {"Authorization": "Bearer test-runtime-authority"}
        close_response = client.post(f"/internal/runtime-authority/roots/{root}/close",
            headers=close_headers, json=close_body)
        assert close_response.status_code == 200, close_response.text
        close_receipt = {"schema_version": "agent-run-lifecycle-receipt.v1", "sequence": 2,
            "root_run_id": root, "event_sha256": "a" * 64}
        assert close_response.json() == {"receipt": close_receipt}
        # Exact terminal retry must return the same ACK, and Backend readback must expose
        # the cursor containing both durable denied settlements.
        assert client.post(f"/internal/runtime-authority/roots/{root}/close",
            headers=close_headers, json=close_body).json() == {"receipt": close_receipt}
        root_row = store._fetch_one("""SELECT status,authority_status,terminal_sequence,
                terminal_event_sha256,terminal_acp_ingress_sequence,terminal_acp_ingress_sha256,
                terminal_unknown_claim_count FROM agent_runtime_turns WHERE root_run_id=:root""",
            {"root": root})
        assert root_row == {"status": "interrupted", "authority_status": "closed",
            "terminal_sequence": 2, "terminal_event_sha256": "a" * 64,
            "terminal_acp_ingress_sequence": 2,
            "terminal_acp_ingress_sha256": expected_cursor_sha256,
            "terminal_unknown_claim_count": 0}
        readback = client.get(f"/internal/runtime-authority/sessions/{ctx['x-byq-session-id']}/roots",
            headers={**close_headers, "x-byq-owner-principal": ctx["x-byq-owner-principal"],
                "x-byq-workspace-id": ctx["x-byq-workspace-id"],
                "x-byq-trace-id": ctx["x-byq-trace-id"]})
        assert readback.status_code == 200, readback.text
        projected = next(item for item in readback.json()["roots"] if item["root_run_id"] == root)
        assert projected["status"] == "interrupted"
        assert projected["terminal_acp_ingress_sequence"] == 2
        assert projected["terminal_acp_ingress_sha256"] == expected_cursor_sha256
        # This is Backend terminal evidence only; adapter process-cleanup proof remains a separate gate.
    finally:
        store.close()


def test_acp_lost_authorization_response_unknown_still_fences_close_and_new_root(monkeypatch):
    """An unknown authorization response stays immutable and blocks the Workspace slot."""
    from fastapi.testclient import TestClient
    from app import main

    ctx = _context("lost-denial-authorization-response")
    store = AgentResearchStore()
    main_token = "test-runtime-authority-unknown"
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        root_native = str(uuid4())
        root, identity = _open_root(store, ctx, f"lost-auth-root-{uuid4().hex}", root_native)
        _bind(store, ctx, identity)
        arguments = {"run_id": identity["agent_run_id"], "action": "byq_ml_training_create",
            "resource_type": "training_run", "resource_id": "lost-authorization-response"}
        ingress = _observe_tool(store, ctx, identity, "byq_agent_authorize", arguments)

        # Model the previously observed bridge case: Backend commits the denial audit,
        # but the authorization HTTP response is lost before MCP can settle it as denied.
        # See tester-bridge.log; this Store-only test does not rerun MCP.
        _authorize_tool(store, ctx, identity, ingress, arguments)
        unknown = _settle_tool(store, ctx, identity, ingress, "unknown")
        assert unknown["outcome"] == "unknown"
        stored_before = store._fetch_one("""SELECT status,settlement_json FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:id""", {"id": ingress["mcp_request_id"]})
        assert stored_before == {"status": "unknown", "settlement_json": unknown}
        with pytest.raises(AgentConflict, match="unknown ACP tool ingress cannot receive authorization proof"):
            _authorize_tool(store, ctx, identity, ingress, arguments)
        with pytest.raises(AgentConflict, match="unknown ACP tool ingress cannot be rewritten"):
            _settle_tool(store, ctx, identity, ingress, "denied", {})

        monkeypatch.setattr(main, "agent_store", store)
        monkeypatch.setattr(main, "RUNTIME_AUTHORITY_TOKEN", main_token)
        close_response = TestClient(main.app).post(
            f"/internal/runtime-authority/roots/{root}/close",
            headers={"Authorization": f"Bearer {main_token}"},
            json={"schema_version": "byq-runtime-root-close.v1", "boot_id": authority["boot_id"],
                "sequence": 2, "outcome": "interrupted", "event_sha256": "b" * 64})
        assert close_response.status_code == 409
        assert close_response.json() == {"detail": "unknown ACP tool ingress prevents root close"}
        admission = store.workspace_agent_admission(
            owner_principal=ctx["x-byq-owner-principal"], workspace_id=ctx["x-byq-workspace-id"],
            root_run_id=uuid4().hex, session_id=ctx["x-byq-session-id"], boot_id=authority["boot_id"])
        assert admission["can_start"] is False
        stored_after = store._fetch_one("""SELECT status,settlement_json FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:id""", {"id": ingress["mcp_request_id"]})
        assert stored_after == stored_before
        assert store._fetch_one("SELECT status FROM agent_runtime_turns WHERE root_run_id=:root",
            {"root": root})["status"] == "active"
    finally:
        store.close()


def test_acp_authorization_refuses_sibling_changed_input_and_unknown_ingress():
    ctx = _context("authorize-isolation")
    store = AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        root_native = str(uuid4())
        root, root_identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", root_native)
        _bind(store, ctx, root_identity)
        child_a = _child(store, ctx, root, root_native, f"acp-child-{uuid4().hex}")
        _bind(store, ctx, child_a)
        child_b = _child(store, ctx, root, root_native, f"acp-child-{uuid4().hex}")
        _bind(store, ctx, child_b)
        arguments = {"run_id": child_a["agent_run_id"], "action": "byq_strategy_approve",
            "resource_type": "strategy_version", "resource_id": "strategy-never-approved"}
        observed = _observe_tool(store, ctx, child_a, "byq_agent_authorize", arguments)

        with pytest.raises(AgentConflict, match="exact observed request identity or input"):
            _authorize_tool(store, ctx, child_b, observed, arguments)
        changed = {**arguments, "resource_id": "changed-input"}
        with pytest.raises(AgentConflict, match="exact observed request identity or input"):
            _authorize_tool(store, ctx, child_a, observed, changed)
        mismatched_run_arguments = {**arguments, "run_id": child_b["agent_run_id"]}
        mismatched_run = _observe_tool(store, ctx, child_a,
            "byq_agent_authorize", mismatched_run_arguments)
        with pytest.raises(AgentConflict, match="run_id does not match native AgentRun"):
            _authorize_tool(store, ctx, child_a, mismatched_run, mismatched_run_arguments)
        assert store._fetch_one("SELECT count(*) AS n FROM agent_audit WHERE detail_json->'acp_control'->>'mcp_request_id'=:id",
            {"id": observed["mcp_request_id"]})["n"] == 0
        assert store._fetch_one("SELECT count(*) AS n FROM agent_audit WHERE detail_json->'acp_control'->>'mcp_request_id'=:id",
            {"id": mismatched_run["mcp_request_id"]})["n"] == 0

        unknown_arguments = {"run_id": root_identity["agent_run_id"],
            "action": "byq_ml_training_create", "resource_type": "training_run",
            "resource_id": "unknown-result"}
        unknown = _observe_tool(store, ctx, root_identity, "byq_agent_authorize", unknown_arguments)
        _settle_tool(store, ctx, root_identity, unknown, "unknown")
        with pytest.raises(AgentConflict, match="unknown ACP tool ingress cannot receive authorization proof"):
            _authorize_tool(store, ctx, root_identity, unknown, unknown_arguments)
        with pytest.raises(AgentConflict, match="unknown ACP tool ingress cannot be rewritten"):
            _settle_tool(store, ctx, root_identity, unknown, "denied", {})
        assert store._fetch_one("SELECT status,settlement_json->>'outcome' AS outcome FROM agent_acp_tool_ingress_observations WHERE mcp_request_id=:id",
            {"id": unknown["mcp_request_id"]}) == {"status": "unknown", "outcome": "unknown"}
        assert store._fetch_one("SELECT count(*) AS n FROM agent_audit WHERE detail_json->'acp_control'->>'mcp_request_id'=:id",
            {"id": unknown["mcp_request_id"]})["n"] == 0
    finally:
        store.close()


def test_acp_authorize_private_endpoint_requires_trusted_native_identity(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    monkeypatch.setattr(main, "MCP_BACKEND_PROOF_TOKEN", "test-acp-backend-proof")
    store = main.agent_store
    ctx = _context("authorize-private-api")
    authority = store.rotate_runtime_authority(uuid4().hex)
    ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
    root_native = str(uuid4())
    root, identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", root_native)
    _bind(store, ctx, identity)
    arguments = {"run_id": identity["agent_run_id"], "action": "byq_ml_training_create",
        "resource_type": "training_run", "resource_id": "endpoint-denial"}
    observed = _observe_tool(store, ctx, identity, "byq_agent_authorize", arguments)
    payload = {"schema_version": "byq-acp-agent-authorize.v1",
        "mcp_request_id": observed["mcp_request_id"], "arguments": arguments}
    headers = {**ctx, "Authorization": "Bearer test-acp-backend-proof",
        "x-byq-root-run-id": root,
        "x-byq-acp-native-root-session-id": root_native,
        "x-byq-acp-native-agent-session-id": root_native,
        "x-byq-acp-native-parent-session-id": "",
        "x-byq-acp-origin": "root", "x-byq-acp-depth": "0"}
    client = TestClient(main.app)
    missing = dict(headers)
    missing.pop("x-byq-acp-depth")
    assert client.post("/internal/acp/agent-authorize", headers=missing, json=payload).status_code == 401
    response = client.post("/internal/acp/agent-authorize", headers=headers, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "denied"
    assert response.json()["refusal_receipt"]["root_run_id"] == root
    assert response.json()["refusal_receipt"]["native_agent_session_id"] == root_native

    policy_arguments = {"run_id": identity["agent_run_id"], "action": "byq_factor_compute",
        "resource_type": "factor", "resource_id": "policy-denied-factor"}
    policy_ingress = _observe_tool(store, ctx, identity, "byq_agent_authorize", policy_arguments)
    policy_payload = {"schema_version": "byq-acp-agent-authorize.v1",
        "mcp_request_id": policy_ingress["mcp_request_id"], "arguments": policy_arguments}
    monkeypatch.setattr(main.user_policy_store, "evaluate_authorization", lambda _owner, authorization: {
        **authorization, "authorized": False, "decision": "policy_denied", "policy_rule_id": "test-rule"})
    policy_response = client.post("/internal/acp/agent-authorize", headers=headers, json=policy_payload)
    assert policy_response.status_code == 403
    assert policy_response.json() == {"detail": "authorization denied by user policy"}
    ingress_row = store._fetch_one("SELECT status,settlement_json FROM agent_acp_tool_ingress_observations WHERE mcp_request_id=:id",
        {"id": policy_ingress["mcp_request_id"]})
    assert ingress_row == {"status": "pending", "settlement_json": None}
    policy_audit = store._fetch_one("SELECT outcome,detail_json FROM agent_audit WHERE run_id=:run AND action='policy.enforce' ORDER BY created_at DESC LIMIT 1",
        {"run": identity["agent_run_id"]})
    assert policy_audit == {"outcome": "denied", "detail_json": {
        "domain_action": "byq_factor_compute", "policy_rule_id": "test-rule"}}
    # The public Product endpoint retains its existing 403 contract and has no ACP receipt.
    public = client.post("/v1/agents/authorize", headers=ctx, json=arguments)
    assert public.status_code == 403


def _abort_tool(store: AgentResearchStore, ctx: dict[str, str], identity: dict[str, object],
                tool_name: str, arguments: dict[str, object], request_id: str | None = None,
                *, scope: dict[str, str] | None = None) -> dict:
    body = {"schema_version": "byq-acp-tool-ingress-abort.v1",
        "mcp_request_id": request_id or uuid4().hex,
        **{key: identity[key] for key in ("root_run_id", "runtime_boot_id", "native_root_session_id",
            "native_agent_session_id", "native_parent_session_id", "origin", "depth")},
        "tool_name": tool_name, "arguments": arguments}
    return store.abort_acp_tool_ingress_before_dispatch(body,
        trusted_scope=scope or _scope(ctx, identity["root_run_id"]))


def test_acp_native_binding_requires_exact_observation_before_unknown_safe_claim():
    ctx = _context("proof")
    catalog, research, store = ConversationCatalogStore(), ResearchStore(), AgentResearchStore()
    try:
        boot = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = boot["boot_id"]
        root_native = str(uuid4())
        root, root_identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", root_native)
        prebind_bootstrap = _observe_tool(store, ctx, root_identity,
            "byq_agent_context", {"bootstrap_secret": "DO_NOT_PERSIST_GENERIC_ARGS"})
        assert prebind_bootstrap["agent_run_id"] is None
        root_receipt = _bind(store, ctx, root_identity)
        assert set(root_receipt) == {"schema_version", "root_run_id", "runtime_boot_id",
            "native_agent_session_id", "native_parent_session_id", "agent_run_id", "parent_run_id",
            "origin", "depth", "status", "binding_sha256"}
        assert root_receipt["native_agent_session_id"] == root_native
        assert re.fullmatch(r"[0-9a-f]{64}", root_receipt["binding_sha256"])
        assert _bind(store, ctx, root_identity) == root_receipt

        bootstrap = _observe_tool(store, ctx, root_identity, "byq_agent_context", {"query": "bootstrap"})
        assert bootstrap["agent_run_id"] == root_identity["agent_run_id"]
        assert bootstrap["native_root_session_id"] == root_native
        assert bootstrap["sequence"] == 2

        child = _child(store, ctx, root, root_native, f"acp-child-{uuid4().hex}")
        wrong_parent = _bind_payload({**child, "native_parent_session_id": str(uuid4()),
            "parent_run_id": root_identity["agent_run_id"]})
        with pytest.raises(AgentConflict):
            store.bind_acp_agent(wrong_parent, trusted_scope=_scope(ctx, root))
        child_receipt = _bind(store, ctx, child)
        assert child_receipt["parent_run_id"] == root_identity["agent_run_id"]
        task = _create_task(ctx, catalog, research, "proof")
        _assign_validation(store, ctx, child, task["task_id"])
        child_ingress = _observe_tool(store, ctx, child, "byq_strategy_validate",
            {"agent_run_id": child["agent_run_id"], "task_id": task["task_id"], "strategy": {}})
        assert child_ingress["agent_run_id"] == child["agent_run_id"]
        assert child_ingress["sequence"] == 3
        assert _observe_tool(store, ctx, child, "byq_strategy_validate",
            {"agent_run_id": child["agent_run_id"], "task_id": task["task_id"], "strategy": {}},
            child_ingress["mcp_request_id"]) == child_ingress
        with pytest.raises(AgentConflict, match="request id was reused"):
            _observe_tool(store, ctx, child, "byq_strategy_validate",
                {"agent_run_id": child["agent_run_id"], "task_id": task["task_id"], "strategy": {"changed": True}},
                child_ingress["mcp_request_id"])
        with pytest.raises(AgentForbidden, match="role is not authorized"):
            _observe_tool(store, ctx, child, "byq_ml_training_create", {"payload": "not persisted"})
        for identity, observed in ((root_identity, prebind_bootstrap), (root_identity, bootstrap),
                                   (child, child_ingress)):
            settled = _settle_tool(store, ctx, identity, observed)
            assert settled["outcome"] == "settled"
            assert _settle_tool(store, ctx, identity, observed) == settled
            with pytest.raises(AgentConflict, match="outcome is already fixed"):
                _settle_tool(store, ctx, identity, observed, "unknown")
        status = store.get_acp_agent_binding(root_run_id=root,
            native_agent_session_id=child["native_agent_session_id"], trusted_scope=_scope(ctx, root))
        assert status == {"schema_version": "byq-acp-agent-binding-status.v1", "root_run_id": root,
            "runtime_boot_id": ctx["x-byq-runtime-boot-id"],
            "native_agent_session_id": child["native_agent_session_id"],
            "status": "bound", "receipt": child_receipt}

        args = {"task_id": task["task_id"], "agent_run_id": child["agent_run_id"],
            "idempotency_key": "acp-domain-call-proof", "strategy": {"code": "DO_NOT_PERSIST_RAW_ARGS"}}
        observation = {"schema_version": "byq-acp-domain-call-observe.v1",
            "mcp_request_id": uuid4().hex, "root_run_id": root,
            "runtime_boot_id": ctx["x-byq-runtime-boot-id"],
            "native_agent_session_id": child["native_agent_session_id"],
            "action": "byq_strategy_validate", "arguments": args}
        with pytest.raises(AgentConflict, match="requires its exact Backend observation"):
            store.claim_domain_call("byq_strategy_validate", args,
                trusted_owner=ctx["x-byq-owner-principal"], trusted_workspace=ctx["x-byq-workspace-id"],
                trusted_session_id=ctx["x-byq-session-id"], trusted_trace_id=ctx["x-byq-trace-id"],
                trusted_generation=ctx["x-byq-dsh-run-id"], trusted_root=root,
                trusted_boot_id=ctx["x-byq-runtime-boot-id"])

        receipt = store.observe_acp_domain_call(observation, trusted_scope=_scope(ctx, root))
        assert set(receipt) == {"schema_version", "mcp_request_id", "root_run_id", "sequence", "event_sha256"}
        assert receipt["schema_version"] == "byq-acp-domain-call-observation-receipt.v1"
        assert receipt["sequence"] == 4 and re.fullmatch(r"[0-9a-f]{64}", receipt["event_sha256"])
        assert store.observe_acp_domain_call(observation, trusted_scope=_scope(ctx, root)) == receipt
        with pytest.raises(AgentConflict, match="request id was reused"):
            store.observe_acp_domain_call({**observation, "arguments": {**args,
                "strategy": {"code": "CHANGED_INPUT"}}}, trusted_scope=_scope(ctx, root))

        claim_kwargs = {"trusted_owner": ctx["x-byq-owner-principal"],
            "trusted_workspace": ctx["x-byq-workspace-id"], "trusted_session_id": ctx["x-byq-session-id"],
            "trusted_trace_id": ctx["x-byq-trace-id"], "trusted_generation": ctx["x-byq-dsh-run-id"],
            "trusted_root": root, "trusted_boot_id": ctx["x-byq-runtime-boot-id"]}
        claim = store.claim_domain_call("byq_strategy_validate", args, **claim_kwargs,
                                        trusted_acp_observation_id=receipt["mcp_request_id"])
        assert claim["state"] == "claimed"
        with store._transaction() as connection:
            from app.db import execute
            execute(connection, "UPDATE agent_domain_call_claims SET status='executing' WHERE claim_id=:id",
                    {"id": claim["claim_id"]})
        assert store.claim_domain_call("byq_strategy_validate", args, **claim_kwargs,
            trusted_acp_observation_id=receipt["mcp_request_id"]) == {"state": "unknown"}
        evidence = store._fetch_one("""SELECT evidence_json::text AS evidence_json
            FROM agent_domain_call_evidence WHERE root_run_id=:root""", {"root": root})
        assert "DO_NOT_PERSIST_RAW_ARGS" not in evidence["evidence_json"]
        stored_ingress = store._fetch_one("""SELECT arguments_sha256,receipt_json::text AS receipt_json
            FROM agent_acp_tool_ingress_observations WHERE root_run_id=:root
              AND mcp_request_id=:request_id""", {"root": root,
            "request_id": prebind_bootstrap["mcp_request_id"]})
        assert re.fullmatch(r"[0-9a-f]{64}", stored_ingress["arguments_sha256"])
        assert "DO_NOT_PERSIST_GENERIC_ARGS" not in stored_ingress["receipt_json"]

        foreign = trusted_agent_context("acp-foreign")
        with pytest.raises(AgentNotFound):
            store.get_acp_domain_call_observation(mcp_request_id=receipt["mcp_request_id"],
                trusted_scope={**_scope(ctx, root), "owner": foreign["x-byq-owner-principal"],
                    "workspace": foreign["x-byq-workspace-id"]})
        with pytest.raises(AgentConflict, match="unresolved ACP domain call claim"):
            store.close_runtime_root(root, boot_id=ctx["x-byq-runtime-boot-id"], sequence=2,
                outcome="interrupted", event_sha256="a" * 64)
    finally:
        store.close()
        catalog.close()
        research.close()


def test_acp_domain_claims_allow_1025th_call_after_settled_root_history(caplog):
    ctx = _context("claim-history-1025")
    catalog, research, store = ConversationCatalogStore(), ResearchStore(), AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        root_native = str(uuid4())
        root, root_identity = _open_root(store, ctx, f"root-{uuid4().hex}", root_native)
        _bind(store, ctx, root_identity)
        child = _child(store, ctx, root, root_native, f"child-{uuid4().hex}")
        _bind(store, ctx, child)
        task = _create_task(ctx, catalog, research, f"claim-history-{uuid4().hex}")
        _assign_validation(store, ctx, child, task["task_id"])
        conversation_id = store._fetch_one(
            "SELECT conversation_id FROM research_tasks WHERE task_id=:task",
            {"task": task["task_id"]},
        )["conversation_id"]
        history_scope = {
            "trusted_owner": ctx["x-byq-owner-principal"],
            "trusted_workspace": ctx["x-byq-workspace-id"],
            "trusted_session_id": ctx["x-byq-session-id"],
            "trusted_trace_id": ctx["x-byq-trace-id"],
            "trusted_boot_id": ctx["x-byq-runtime-boot-id"],
            "conversation_id": conversation_id,
        }
        history = _domain_evidence_row(
            ctx, root, child["agent_run_id"], task["task_id"], 1,
        )
        assert store.consume_domain_call_evidence(history, **history_scope) == call_evidence_receipt(history)
        _seed_domain_evidence_rows(store, ctx, history, 1024)

        # Seed settled historical ledger facts that obey the real root/task/action
        # bucket FK and reference the matching owner-scoped evidence sequences.
        store._execute("""INSERT INTO agent_domain_correction_buckets
            (root_run_id,task_id,action,owner_principal,workspace_id)
            VALUES (:root,:task,:action,:owner,:workspace)""", {
                "root": root, "task": task["task_id"], "action": "byq_strategy_validate",
                "owner": ctx["x-byq-owner-principal"], "workspace": ctx["x-byq-workspace-id"],
            })
        settled_claims = []
        for sequence in range(1, 1025):
            event = _domain_evidence_row(
                ctx, root, child["agent_run_id"], task["task_id"], sequence,
            )
            settled_claims.append({
                "claim_id": uuid4().hex,
                "root_run_id": root,
                "task_id": event["task_id"],
                "action": event["action"],
                "idempotency_key": event["idempotency_key"],
                "request_sha256": event["request_sha256"],
                "input_sha256": event["input_sha256"],
                "evidence_sequence": sequence,
                "agent_run_id": event["agent_run_id"],
                "status": "succeeded",
                "result_json": {"state": "succeeded", "result": {"fixture": "settled-history"}},
            })
        store._execute("""INSERT INTO agent_domain_call_claims
            (claim_id,root_run_id,task_id,action,idempotency_key,request_sha256,input_sha256,
             evidence_sequence,agent_run_id,status,result_json)
            SELECT seeded.claim_id,seeded.root_run_id,seeded.task_id,seeded.action,
             seeded.idempotency_key,seeded.request_sha256,seeded.input_sha256,
             seeded.evidence_sequence,seeded.agent_run_id,seeded.status,seeded.result_json
            FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS seeded(
             claim_id text,root_run_id text,task_id text,action text,idempotency_key text,
             request_sha256 text,input_sha256 text,evidence_sequence bigint,agent_run_id text,
             status text,result_json jsonb)""", {
                "rows": json.dumps(settled_claims, separators=(",", ":"), allow_nan=False),
            })
        assert store._fetch_one("""SELECT count(*) AS count,
                count(DISTINCT evidence_sequence) AS evidence_count,
                count(*) FILTER (WHERE status='succeeded') AS settled_count
            FROM agent_domain_call_claims WHERE root_run_id=:root""", {"root": root}) == {
                "count": 1024, "evidence_count": 1024, "settled_count": 1024,
            }
        assert store._fetch_one("""SELECT count(*) AS count
            FROM agent_domain_call_claims claim
            JOIN agent_domain_call_evidence evidence
              ON evidence.root_run_id=claim.root_run_id
             AND evidence.task_id=claim.task_id AND evidence.action=claim.action
             AND evidence.idempotency_key=claim.idempotency_key
             AND evidence.request_sha256=claim.request_sha256
             AND evidence.input_sha256=claim.input_sha256
             AND evidence.sequence=claim.evidence_sequence
             AND evidence.agent_run_id=claim.agent_run_id
            WHERE claim.root_run_id=:root AND claim.status='succeeded'""", {"root": root}) == {
                "count": 1024,
            }

        arguments = {"task_id": task["task_id"], "agent_run_id": child["agent_run_id"],
            "idempotency_key": f"after-claim-history-{uuid4().hex}",
            "strategy": {"code": "VALID_1025TH_SYNTHETIC"}}
        observation = {"schema_version": "byq-acp-domain-call-observe.v1",
            "mcp_request_id": uuid4().hex, "root_run_id": root,
            "runtime_boot_id": authority["boot_id"],
            "native_agent_session_id": child["native_agent_session_id"],
            "action": "byq_strategy_validate", "arguments": arguments}
        receipt = store.observe_acp_domain_call(observation, trusted_scope=_scope(ctx, root))
        observed = store._fetch_one("""SELECT evidence_sequence FROM agent_acp_domain_call_observations
            WHERE mcp_request_id=:request""", {"request": receipt["mcp_request_id"]})
        assert observed == {"evidence_sequence": 1025}

        claim_kwargs = {"trusted_owner": ctx["x-byq-owner-principal"],
            "trusted_workspace": ctx["x-byq-workspace-id"],
            "trusted_session_id": ctx["x-byq-session-id"],
            "trusted_trace_id": ctx["x-byq-trace-id"],
            "trusted_generation": ctx["x-byq-dsh-run-id"], "trusted_root": root,
            "trusted_boot_id": authority["boot_id"],
            "trusted_acp_observation_id": receipt["mcp_request_id"]}
        claim = store.claim_domain_call("byq_strategy_validate", arguments, **claim_kwargs)
        assert claim["state"] == "claimed"
        settled = store.execute_domain_call(claim, lambda _connection: {"fixture": "new-settlement"})
        assert settled == {"state": "succeeded", "result": {"fixture": "new-settlement"}}
        from app.agent_research import local_validation_callback_exit_audit_id
        callback_audit_id = local_validation_callback_exit_audit_id(claim["claim_id"])
        callback_audit = store._fetch_one("SELECT * FROM agent_audit WHERE audit_id=:id",
            {"id": callback_audit_id})
        callback_receipt = callback_audit["detail_json"]["acp_control"]
        evidence = store._fetch_one("""SELECT evidence_json FROM agent_domain_call_evidence
            WHERE root_run_id=:root AND sequence=1025""", {"root": root})["evidence_json"]
        assert callback_audit["action"] == "local_strategy_validation_callback_exit"
        assert callback_receipt["callback_disposition"] == "callback_exited"
        assert callback_receipt["claim_id"] == claim["claim_id"]
        assert callback_receipt["mcp_request_id"] == receipt["mcp_request_id"]
        assert callback_receipt["request_sha256"] == evidence["request_sha256"]
        assert callback_receipt["input_sha256"] == evidence["input_sha256"]
        from app.agent_research import _local_validation_callback_exit_from_audit_row
        with pytest.raises(AgentConflict, match="digest or identity"):
            _local_validation_callback_exit_from_audit_row({**callback_audit,
                "detail_json": {"acp_control": {**callback_receipt, "receipt_sha256": "0" * 64}}},
                claim["claim_id"])
        with pytest.raises(AgentConflict, match="exact reserved audit"):
            _local_validation_callback_exit_from_audit_row({**callback_audit,
                "audit_id": "agent_audit_wrong"}, claim["claim_id"])
        assert store.execute_domain_call(claim, lambda _connection: pytest.fail("retry executed callback")) == settled
        assert store._fetch_one("SELECT count(*) AS count FROM agent_audit WHERE audit_id=:id",
            {"id": callback_audit_id})["count"] == 1
        assert store.claim_domain_call("byq_strategy_validate", arguments, **claim_kwargs) == settled
        assert store._fetch_one("SELECT count(*) AS count FROM agent_domain_call_claims WHERE root_run_id=:root",
            {"root": root})["count"] == 1025

        rejected_arguments = {**arguments, "idempotency_key": f"rejected-{uuid4().hex}",
            "strategy": {"code": "INVALID_REJECTED_SYNTHETIC"}}
        rejected_observation = {**observation, "mcp_request_id": uuid4().hex,
            "arguments": rejected_arguments}
        rejected_receipt = store.observe_acp_domain_call(rejected_observation, trusted_scope=_scope(ctx, root))
        rejected_claim = store.claim_domain_call("byq_strategy_validate", rejected_arguments, **{
            **claim_kwargs, "trusted_acp_observation_id": rejected_receipt["mcp_request_id"]})
        from app.domain_call_admission import DomainValidationRejected
        def reject_validation(_connection):
            raise DomainValidationRejected("synthetic validation rejection")
        rejected_result = store.execute_domain_call(rejected_claim, reject_validation)
        assert rejected_result["state"] == "correctable_failure"
        rejected_audit_id = local_validation_callback_exit_audit_id(rejected_claim["claim_id"])
        assert store._fetch_one("SELECT count(*) AS count FROM agent_audit WHERE audit_id=:id",
            {"id": rejected_audit_id})["count"] == 1

        hold_arguments = {**arguments, "idempotency_key": f"proof-hold-{uuid4().hex}",
            "strategy": {"code": "VALID_PROOF_HOLD_SYNTHETIC"}}
        hold_observation = {**observation, "mcp_request_id": uuid4().hex,
            "arguments": hold_arguments}
        hold_receipt = store.observe_acp_domain_call(hold_observation, trusted_scope=_scope(ctx, root))
        hold_claim = store.claim_domain_call("byq_strategy_validate", hold_arguments, **{
            **claim_kwargs, "trusted_acp_observation_id": hold_receipt["mcp_request_id"]})
        def fail_proof(_claim_id, _observation_id):
            raise AgentConflict("private proof persistence detail")
        original_record_proof = store._record_local_validation_callback_exit
        store._record_local_validation_callback_exit = fail_proof
        held_result = store.execute_domain_call(hold_claim,
            lambda _connection: {"persisted": "real-result"})
        assert held_result == {"state": "succeeded", "result": {"persisted": "real-result"}}
        diagnostic = next(record for record in caplog.records
            if getattr(record, "claim_id", None) == hold_claim["claim_id"])
        assert diagnostic.root_run_id == root
        assert diagnostic.reason == "local_validation_callback_exit_proof_missing"
        assert "private proof persistence detail" not in diagnostic.getMessage()
        hold_audit_id = local_validation_callback_exit_audit_id(hold_claim["claim_id"])
        assert store._fetch_one("SELECT count(*) AS count FROM agent_audit WHERE audit_id=:id",
            {"id": hold_audit_id})["count"] == 0
        held_claim = store._fetch_one("SELECT status,result_json FROM agent_domain_call_claims WHERE claim_id=:id",
            {"id": hold_claim["claim_id"]})
        assert held_claim == {"status": "succeeded", "result_json": held_result}
        store._record_local_validation_callback_exit = original_record_proof

        changed = {**arguments, "strategy": {"code": "CHANGED_1025TH_INPUT"}}
        with pytest.raises(AgentConflict):
            store.claim_domain_call("byq_strategy_validate", changed, **claim_kwargs)
        assert store._fetch_one("SELECT count(*) AS count FROM agent_domain_call_claims WHERE root_run_id=:root",
            {"root": root})["count"] == 1027

        # An unexpected callback leaves an unknown claim and must be the last
        # new claim on this Root; later claims are correctly fenced.
        error_arguments = {**arguments, "idempotency_key": f"unexpected-{uuid4().hex}",
            "strategy": {"code": "VALID_UNEXPECTED_SYNTHETIC"}}
        error_observation = {**observation, "mcp_request_id": uuid4().hex,
            "arguments": error_arguments}
        error_receipt = store.observe_acp_domain_call(error_observation, trusted_scope=_scope(ctx, root))
        error_claim = store.claim_domain_call("byq_strategy_validate", error_arguments, **{
            **claim_kwargs, "trusted_acp_observation_id": error_receipt["mcp_request_id"]})
        with pytest.raises(RuntimeError, match="synthetic callback error"):
            store.execute_domain_call(error_claim,
                lambda _connection: (_ for _ in ()).throw(RuntimeError("synthetic callback error")))
        error_audit_id = local_validation_callback_exit_audit_id(error_claim["claim_id"])
        assert store._fetch_one("SELECT count(*) AS count FROM agent_audit WHERE audit_id=:id",
            {"id": error_audit_id})["count"] == 1
    finally:
        store.close()
        catalog.close()
        research.close()


def test_acp_terminal_unknown_claim_projection_includes_all_4098_claims_and_blocks_close():
    """Project every unresolved claim from a synthetic isolated-DB fixture.

    Only the first observation/claim uses the live Store path; the remaining
    rows are contract-shaped test data. No model, domain action, or worker runs.
    Each task/action bucket has exactly one still-claimed (unresolved) entry.
    """
    ctx = _context("unknown-claim-projection-4098")
    catalog, research, store = ConversationCatalogStore(), ResearchStore(), AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]

        # Keep task ownership and conversation binding on the real ResearchStore path.
        first_task = _create_task(ctx, catalog, research, "unknown-claim-projection-1")
        tasks = [first_task]
        trusted_context = {
            "owner_principal": ctx["x-byq-owner-principal"],
            "workspace_id": ctx["x-byq-workspace-id"],
            "actor_principal": ctx["x-byq-actor-principal"],
            "trace_id": ctx["x-byq-trace-id"],
            "session_id": ctx["x-byq-session-id"],
        }
        # Use the real task Store for unique, owner/workspace/conversation-bound
        # fixtures; each call commits its task and reads its durable projection.
        for sequence in range(2, 4099):
            task = research.create_task({
                "owner_principal": ctx["x-byq-owner-principal"],
                "title": "ACP unknown claim projection fixture",
                "objective": "Create one exact task bucket for one unresolved claim",
                "trace_id": ctx["x-byq-trace-id"],
                "idempotency_key": f"unknown-claim-projection-{sequence}",
            }, trusted_context=trusted_context)
            assert task["conversation_id"] == first_task["conversation_id"]
            tasks.append(task)
        assert len(tasks) == 4098
        task_ids = [task["task_id"] for task in tasks]
        assert len(set(task_ids)) == 4098

        root_native = str(uuid4())
        root, root_identity = _open_root(
            store, ctx, f"unknown-claim-projection-root-{uuid4().hex}", root_native,
        )
        _bind(store, ctx, root_identity)
        child = _child(store, ctx, root, root_native, f"unknown-claim-projection-child-{uuid4().hex}")
        _bind(store, ctx, child)
        scope = _scope(ctx, root)

        def arguments_for(task_id: str, sequence: int) -> dict[str, object]:
            return {
                "task_id": task_id,
                "agent_run_id": child["agent_run_id"],
                "idempotency_key": f"unknown-claim-projection-call-{sequence}",
                "strategy": {"code": "SYNTHETIC_UNRESOLVED_PROJECTION"},
            }

        _assign_validation(store, ctx, child, task_ids[0])
        first_arguments = arguments_for(task_ids[0], 1)
        first_observation = {
            "schema_version": "byq-acp-domain-call-observe.v1",
            "mcp_request_id": uuid4().hex,
            "root_run_id": root,
            "runtime_boot_id": authority["boot_id"],
            "native_agent_session_id": child["native_agent_session_id"],
            "action": "byq_strategy_validate",
            "arguments": first_arguments,
        }
        first_receipt = store.observe_acp_domain_call(first_observation, trusted_scope=scope)
        claim_kwargs = {
            "trusted_owner": ctx["x-byq-owner-principal"],
            "trusted_workspace": ctx["x-byq-workspace-id"],
            "trusted_session_id": ctx["x-byq-session-id"],
            "trusted_trace_id": ctx["x-byq-trace-id"],
            "trusted_generation": ctx["x-byq-dsh-run-id"],
            "trusted_root": root,
            "trusted_boot_id": authority["boot_id"],
            "trusted_acp_observation_id": first_receipt["mcp_request_id"],
        }
        assert store.claim_domain_call(
            "byq_strategy_validate", first_arguments, **claim_kwargs,
        )["state"] == "claimed"

        evidence_rows = []
        observation_rows = []
        bucket_rows = []
        claim_rows = []
        # The first sequence above was written by observe_acp_domain_call. Seed
        # its contract-equivalent suffix in one set-based fixture insert so the
        # test never performs thousands of simulated tool/model calls.
        for sequence, task_id in enumerate(task_ids[1:], start=2):
            arguments = arguments_for(task_id, sequence)
            evidence = request_evidence(
                "byq_strategy_validate", arguments, trace_id=ctx["x-byq-trace-id"],
            )
            request_id = uuid4().hex
            replay_identity = {
                "mcp_request_id": request_id,
                "owner_principal": ctx["x-byq-owner-principal"],
                "workspace_id": ctx["x-byq-workspace-id"],
                "actor_principal": ctx["x-byq-actor-principal"],
                "session_id": ctx["x-byq-session-id"],
                "trace_id": ctx["x-byq-trace-id"],
                "dsh_run_id": ctx["x-byq-dsh-run-id"],
                "runtime_boot_id": authority["boot_id"],
                "root_run_id": root,
                "native_agent_session_id": child["native_agent_session_id"],
                "agent_run_id": evidence["agent_run_id"],
                "task_id": evidence["task_id"],
                "action": evidence["action"],
                "idempotency_key": evidence["idempotency_key"],
                "request_sha256": evidence["request_sha256"],
                "input_sha256": evidence["input_sha256"],
            }
            event_sha256 = acp_binding_sha256({
                **replay_identity, "sequence": sequence, "evidence_sequence": sequence,
            })
            stored_evidence = {
                "schema_version": "domain-call-observed.v1",
                "sequence": sequence,
                "root_run_id": root,
                "generation": ctx["x-byq-dsh-run-id"],
                "call_id": "acp-" + request_id,
                **evidence,
            }
            evidence_rows.append({
                "owner_principal": ctx["x-byq-owner-principal"],
                "workspace_id": ctx["x-byq-workspace-id"],
                "session_id": ctx["x-byq-session-id"],
                "trace_id": ctx["x-byq-trace-id"],
                "sequence": sequence,
                "root_run_id": root,
                "generation": ctx["x-byq-dsh-run-id"],
                "agent_run_id": evidence["agent_run_id"],
                "task_id": evidence["task_id"],
                "action": evidence["action"],
                "idempotency_key": evidence["idempotency_key"],
                "request_sha256": evidence["request_sha256"],
                "input_sha256": evidence["input_sha256"],
                "evidence_json": stored_evidence,
                "receipt_json": call_evidence_receipt(stored_evidence),
            })
            observation_rows.append({
                **replay_identity,
                "sequence": sequence,
                "evidence_sequence": sequence,
                "event_sha256": event_sha256,
                "receipt_json": {
                    "schema_version": "byq-acp-domain-call-observation-receipt.v1",
                    "mcp_request_id": request_id,
                    "root_run_id": root,
                    "sequence": sequence,
                    "event_sha256": event_sha256,
                },
            })
            bucket_rows.append({
                "root_run_id": root,
                "task_id": task_id,
                "action": "byq_strategy_validate",
                "owner_principal": ctx["x-byq-owner-principal"],
                "workspace_id": ctx["x-byq-workspace-id"],
            })
            claim_rows.append({
                "claim_id": uuid4().hex,
                "root_run_id": root,
                "task_id": task_id,
                "action": evidence["action"],
                "idempotency_key": evidence["idempotency_key"],
                "request_sha256": evidence["request_sha256"],
                "input_sha256": evidence["input_sha256"],
                "evidence_sequence": sequence,
                "agent_run_id": evidence["agent_run_id"],
                "status": "claimed",
                "result_json": None,
            })

        def encoded_rows(rows: list[dict[str, object]]) -> str:
            return json.dumps(rows, separators=(",", ":"), ensure_ascii=True, allow_nan=False)

        store._execute("""INSERT INTO agent_domain_call_evidence
            (owner_principal,workspace_id,session_id,trace_id,sequence,root_run_id,generation,
             agent_run_id,task_id,action,idempotency_key,request_sha256,input_sha256,evidence_json,receipt_json)
            SELECT seeded.owner_principal,seeded.workspace_id,seeded.session_id,seeded.trace_id,
             seeded.sequence,seeded.root_run_id,seeded.generation,seeded.agent_run_id,seeded.task_id,
             seeded.action,seeded.idempotency_key,seeded.request_sha256,seeded.input_sha256,
             seeded.evidence_json,seeded.receipt_json
            FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS seeded(
             owner_principal text,workspace_id text,session_id text,trace_id text,sequence bigint,
             root_run_id text,generation text,agent_run_id text,task_id text,action text,
             idempotency_key text,request_sha256 text,input_sha256 text,evidence_json jsonb,receipt_json jsonb)""",
            {"rows": encoded_rows(evidence_rows)})
        store._execute("""INSERT INTO agent_acp_domain_call_observations
            (mcp_request_id,owner_principal,workspace_id,actor_principal,session_id,trace_id,dsh_run_id,
             runtime_boot_id,root_run_id,native_agent_session_id,sequence,evidence_sequence,agent_run_id,
             task_id,action,idempotency_key,request_sha256,input_sha256,event_sha256,receipt_json)
            SELECT seeded.mcp_request_id,seeded.owner_principal,seeded.workspace_id,seeded.actor_principal,
             seeded.session_id,seeded.trace_id,seeded.dsh_run_id,seeded.runtime_boot_id,seeded.root_run_id,
             seeded.native_agent_session_id,seeded.sequence,seeded.evidence_sequence,seeded.agent_run_id,
             seeded.task_id,seeded.action,seeded.idempotency_key,seeded.request_sha256,seeded.input_sha256,
             seeded.event_sha256,seeded.receipt_json
            FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS seeded(
             mcp_request_id text,owner_principal text,workspace_id text,actor_principal text,session_id text,
             trace_id text,dsh_run_id text,runtime_boot_id text,root_run_id text,native_agent_session_id text,
             sequence bigint,evidence_sequence bigint,agent_run_id text,task_id text,action text,
             idempotency_key text,request_sha256 text,input_sha256 text,event_sha256 text,receipt_json jsonb)""",
            {"rows": encoded_rows(observation_rows)})
        store._execute("""INSERT INTO agent_domain_correction_buckets
            (root_run_id,task_id,action,owner_principal,workspace_id)
            SELECT seeded.root_run_id,seeded.task_id,seeded.action,seeded.owner_principal,seeded.workspace_id
            FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS seeded(
             root_run_id text,task_id text,action text,owner_principal text,workspace_id text)""",
            {"rows": encoded_rows(bucket_rows)})
        store._execute("""INSERT INTO agent_domain_call_claims
            (claim_id,root_run_id,task_id,action,idempotency_key,request_sha256,input_sha256,
             evidence_sequence,agent_run_id,status,result_json)
            SELECT seeded.claim_id,seeded.root_run_id,seeded.task_id,seeded.action,seeded.idempotency_key,
             seeded.request_sha256,seeded.input_sha256,seeded.evidence_sequence,seeded.agent_run_id,
             seeded.status,seeded.result_json
            FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS seeded(
             claim_id text,root_run_id text,task_id text,action text,idempotency_key text,
             request_sha256 text,input_sha256 text,evidence_sequence bigint,agent_run_id text,
             status text,result_json jsonb)""",
            {"rows": encoded_rows(claim_rows)})

        joined = store._fetch_one("""SELECT count(*) AS row_count,
                count(DISTINCT claim.task_id) AS tasks,
                count(DISTINCT (claim.task_id,claim.action)) AS buckets,
                count(*) FILTER (WHERE claim.status='claimed') AS unresolved
            FROM agent_domain_call_claims claim
            JOIN research_tasks task ON task.task_id=claim.task_id
                AND task.owner_principal=:owner AND task.workspace_id=:workspace
                AND task.conversation_id=:conversation
            JOIN agent_domain_call_evidence evidence
                ON evidence.owner_principal=:owner AND evidence.workspace_id=:workspace
                AND evidence.session_id=:session AND evidence.trace_id=:trace
                AND evidence.generation=:generation AND evidence.root_run_id=claim.root_run_id
                AND evidence.sequence=claim.evidence_sequence AND evidence.task_id=claim.task_id
                AND evidence.action=claim.action AND evidence.agent_run_id=claim.agent_run_id
                AND evidence.idempotency_key=claim.idempotency_key
                AND evidence.request_sha256=claim.request_sha256 AND evidence.input_sha256=claim.input_sha256
            JOIN agent_acp_domain_call_observations observation
                ON observation.owner_principal=:owner AND observation.workspace_id=:workspace
                AND observation.actor_principal=:actor
                AND observation.session_id=:session AND observation.trace_id=:trace
                AND observation.dsh_run_id=:generation AND observation.runtime_boot_id=:boot
                AND observation.native_agent_session_id=:native_agent
                AND observation.root_run_id=claim.root_run_id
                AND observation.evidence_sequence=claim.evidence_sequence
                AND observation.task_id=claim.task_id AND observation.action=claim.action
                AND observation.agent_run_id=claim.agent_run_id
                AND observation.idempotency_key=claim.idempotency_key
                AND observation.request_sha256=claim.request_sha256
                AND observation.input_sha256=claim.input_sha256
            JOIN agent_domain_correction_buckets bucket
                ON bucket.root_run_id=claim.root_run_id AND bucket.task_id=claim.task_id
                AND bucket.action=claim.action AND bucket.owner_principal=:owner
                AND bucket.workspace_id=:workspace
            WHERE claim.root_run_id=:root AND claim.status IN ('claimed','executing')""", {
                "owner": ctx["x-byq-owner-principal"],
                "workspace": ctx["x-byq-workspace-id"],
                "actor": ctx["x-byq-actor-principal"],
                "conversation": first_task["conversation_id"],
                "session": ctx["x-byq-session-id"],
                "trace": ctx["x-byq-trace-id"],
                "generation": ctx["x-byq-dsh-run-id"],
                "boot": authority["boot_id"],
                "native_agent": child["native_agent_session_id"],
                "root": root,
            })
        assert joined == {"row_count": 4098, "tasks": 4098, "buckets": 4098, "unresolved": 4098}

        with store._transaction() as connection:
            store._lifecycle_lock(connection, "runtime-authority:current")
            store._lifecycle_lock(connection, "root:" + root)
            snapshot = store._acp_terminal_evidence_snapshot(connection, root)
        # Read every unresolved row independently; the expected summary does not call
        # _acp_terminal_evidence_snapshot and therefore detects a missing tail row.
        claim_facts = store._execute("""SELECT claim_id,task_id,action,idempotency_key,
                request_sha256,input_sha256,agent_run_id,evidence_sequence,status
            FROM agent_domain_call_claims WHERE root_run_id=:root AND status IN ('claimed','executing')
            ORDER BY claim_id""", {"root": root})
        assert len(claim_facts) == 4098
        assert [row["claim_id"] for row in claim_facts] == sorted(row["claim_id"] for row in claim_facts)
        assert any(row["task_id"] == task_ids[-1] for row in claim_facts)
        expected_claims = [{
            "claim_id": row["claim_id"],
            "task_id": row["task_id"],
            "action": row["action"],
            "idempotency_key_sha256": hashlib.sha256(row["idempotency_key"].encode("utf-8")).hexdigest(),
            "request_sha256": row["request_sha256"],
            "input_sha256": row["input_sha256"],
            "agent_run_id": row["agent_run_id"],
            "evidence_sequence": row["evidence_sequence"],
            "status": row["status"],
        } for row in claim_facts]
        expected_unknown_sha256 = _test_acp_sha256({
            "schema_version": "byq-acp-unknown-claims.v1",
            "root_run_id": root,
            "claims": expected_claims,
        })
        missing_sorted_tail_sha256 = _test_acp_sha256({
            "schema_version": "byq-acp-unknown-claims.v1",
            "root_run_id": root,
            "claims": expected_claims[:-1],
        })
        assert snapshot["terminal_unknown_claim_count"] == 4098
        assert snapshot["terminal_unknown_claims_sha256"] == expected_unknown_sha256
        assert expected_unknown_sha256 != missing_sorted_tail_sha256
        assert snapshot["terminal_acp_ingress_sequence"] == 4098

        with pytest.raises(AgentConflict, match="unresolved ACP domain call claim prevents root close"):
            store.close_runtime_root(root, boot_id=authority["boot_id"], sequence=2,
                outcome="interrupted", event_sha256="a" * 64)
        root_row = store._fetch_one("""SELECT status,authority_status,terminal_sequence,
                terminal_event_sha256,terminal_unknown_claim_count
            FROM agent_runtime_turns WHERE root_run_id=:root""", {"root": root})
        assert root_row == {
            "status": "active", "authority_status": "active", "terminal_sequence": None,
            "terminal_event_sha256": None, "terminal_unknown_claim_count": None,
        }
    finally:
        store.close()
        catalog.close()
        research.close()


def test_acp_pending_registration_marker_is_atomic_under_competing_child_start_and_blocks_transfer():
    ctx = _context("race")
    first, second = AgentResearchStore(), AgentResearchStore()
    try:
        boot = first.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = boot["boot_id"]
        root_native = str(uuid4())
        root, root_identity = _open_root(first, ctx, f"acp-root-{uuid4().hex}", root_native)
        _bind(first, ctx, root_identity)
        child_ids = [str(uuid4()), str(uuid4())]
        barrier = Barrier(2)

        def register(store: AgentResearchStore, native_id: str):
            barrier.wait()
            return _child(store, ctx, root, root_native, "same-child-idempotency", native_id)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(register, first, child_ids[0]), pool.submit(register, second, child_ids[1])]
            outcomes = []
            for future in futures:
                try:
                    outcomes.append(future.result())
                except AgentConflict:
                    outcomes.append(None)
        winners = [value for value in outcomes if value is not None]
        assert len(winners) == 1
        pending = first._fetch_one("""SELECT status,agent_run_id FROM agent_acp_native_agent_registrations
            WHERE root_run_id=:root AND origin='subagent'""", {"root": root})
        assert pending["status"] == "pending" and pending["agent_run_id"] == winners[0]["agent_run_id"]
        with pytest.raises(AgentConflict, match="pending ACP native registration"):
            first.close_runtime_root(root, boot_id=ctx["x-byq-runtime-boot-id"], sequence=2,
                outcome="interrupted", event_sha256="c" * 64)
        with pytest.raises(AgentConflict, match="requires its exact Backend observation"):
            first.claim_domain_call("byq_strategy_validate", {"task_id": "researchtask_" + "1" * 32,
                "agent_run_id": winners[0]["agent_run_id"], "idempotency_key": "pending-call",
                "strategy": {"code": "x"}}, trusted_owner=ctx["x-byq-owner-principal"],
                trusted_workspace=ctx["x-byq-workspace-id"], trusted_session_id=ctx["x-byq-session-id"],
                trusted_trace_id=ctx["x-byq-trace-id"], trusted_generation=ctx["x-byq-dsh-run-id"],
                trusted_root=root, trusted_boot_id=ctx["x-byq-runtime-boot-id"])
        new_authority = first.rotate_runtime_authority(uuid4().hex)
        with pytest.raises(AgentConflict, match="pending or mismatched ACP native registration"):
            first.transfer_runtime_root_authority(root,
                previous_boot_id=boot["boot_id"], previous_authority_epoch=boot["authority_epoch"],
                boot_id=new_authority["boot_id"], authority_epoch=new_authority["authority_epoch"],
                owner_principal=ctx["x-byq-owner-principal"], workspace_id=ctx["x-byq-workspace-id"],
                session_id=ctx["x-byq-session-id"], trace_id=ctx["x-byq-trace-id"])
    finally:
        second.close()
        first.close()


def test_acp_same_root_transfer_rebinds_native_identity_but_preserves_unknown_claim():
    ctx = _context("transfer")
    catalog, research, store = ConversationCatalogStore(), ResearchStore(), AgentResearchStore()
    try:
        old_authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = old_authority["boot_id"]
        root_native = str(uuid4())
        root, root_identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", root_native)
        _bind(store, ctx, root_identity)
        child = _child(store, ctx, root, root_native, f"acp-child-{uuid4().hex}")
        old_binding_receipt = _bind(store, ctx, child)
        task = _create_task(ctx, catalog, research, "transfer")
        _assign_validation(store, ctx, child, task["task_id"])
        args = {"task_id": task["task_id"], "agent_run_id": child["agent_run_id"],
            "idempotency_key": "transfer-call", "strategy": {"code": "UNKNOWN_BUSINESS_RESULT"}}
        old_observation = {"schema_version": "byq-acp-domain-call-observe.v1",
            "mcp_request_id": uuid4().hex, "root_run_id": root,
            "runtime_boot_id": old_authority["boot_id"],
            "native_agent_session_id": child["native_agent_session_id"],
            "action": "byq_strategy_validate", "arguments": args}
        old_receipt = store.observe_acp_domain_call(old_observation, trusted_scope=_scope(ctx, root))
        claim_kwargs = {"trusted_owner": ctx["x-byq-owner-principal"],
            "trusted_workspace": ctx["x-byq-workspace-id"], "trusted_session_id": ctx["x-byq-session-id"],
            "trusted_trace_id": ctx["x-byq-trace-id"], "trusted_generation": ctx["x-byq-dsh-run-id"],
            "trusted_root": root, "trusted_boot_id": old_authority["boot_id"]}
        claim = store.claim_domain_call("byq_strategy_validate", args, **claim_kwargs,
            trusted_acp_observation_id=old_receipt["mcp_request_id"])
        assert claim["state"] == "claimed"
        with store._transaction() as connection:
            from app.db import execute
            execute(connection, "UPDATE agent_domain_call_claims SET status='executing' WHERE claim_id=:id",
                    {"id": claim["claim_id"]})

        new_authority = store.rotate_runtime_authority(uuid4().hex)
        transfer = store.transfer_runtime_root_authority(root,
            previous_boot_id=old_authority["boot_id"],
            previous_authority_epoch=old_authority["authority_epoch"],
            boot_id=new_authority["boot_id"], authority_epoch=new_authority["authority_epoch"],
            owner_principal=ctx["x-byq-owner-principal"], workspace_id=ctx["x-byq-workspace-id"],
            session_id=ctx["x-byq-session-id"], trace_id=ctx["x-byq-trace-id"])
        assert transfer["status"] == "transferred"
        ctx["x-byq-runtime-boot-id"] = new_authority["boot_id"]
        new_scope = _scope(ctx, root)
        new_binding = store.get_acp_agent_binding(root_run_id=root,
            native_agent_session_id=child["native_agent_session_id"], trusted_scope=new_scope)
        assert new_binding["status"] == "bound"
        assert new_binding["receipt"]["runtime_boot_id"] == new_authority["boot_id"]
        assert new_binding["receipt"]["binding_sha256"] != old_binding_receipt["binding_sha256"]
        assert new_binding["receipt"] == _bind(store, ctx,
            {**child, "runtime_boot_id": new_authority["boot_id"],
             "parent_run_id": root_identity["agent_run_id"]})

        with pytest.raises(AgentConflict, match="no longer current Backend authority"):
            store.observe_acp_domain_call(old_observation,
                trusted_scope=_scope(ctx, root, boot_id=old_authority["boot_id"]))
        new_identity = {**root_identity, "runtime_boot_id": new_authority["boot_id"]}
        new_ingress = _observe_tool(store, ctx, new_identity, "byq_agent_context", {"recovery": True})
        assert new_ingress["agent_run_id"] == root_identity["agent_run_id"]
        assert new_ingress["runtime_boot_id"] == new_authority["boot_id"]

        new_observation = {**old_observation, "mcp_request_id": uuid4().hex,
            "runtime_boot_id": new_authority["boot_id"]}
        new_receipt = store.observe_acp_domain_call(new_observation, trusted_scope=new_scope)
        new_claim_kwargs = {**claim_kwargs, "trusted_boot_id": new_authority["boot_id"]}
        assert store.claim_domain_call("byq_strategy_validate", args, **new_claim_kwargs,
            trusted_acp_observation_id=new_receipt["mcp_request_id"]) == {"state": "unknown"}
        unknown_count = store._fetch_one("""SELECT count(*) AS count FROM agent_domain_call_claims
            WHERE root_run_id=:root AND task_id=:task AND action='byq_strategy_validate'
              AND idempotency_key='transfer-call' AND status='executing'""",
            {"root": root, "task": task["task_id"]})
        assert unknown_count["count"] == 1
    except AgentConflict as error:
        # The transfer path itself returns a persisted receipt; this catch is
        # intentionally not used for expected safety outcomes in this test.
        raise AssertionError(f"unexpected ACP transfer conflict: {error}") from error
    finally:
        store.close()
        catalog.close()
        research.close()


def test_acp_transfer_rejects_pending_or_unknown_tool_dispatch():
    ctx = _context("transfer-ingress-fence")
    unknown_ctx = _context("transfer-ingress-fence-unknown")
    store = AgentResearchStore()
    try:
        previous = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = previous["boot_id"]
        root_native = str(uuid4())
        root, identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", root_native)
        _bind(store, ctx, identity)
        observed = _observe_tool(store, ctx, identity, "byq_feedback_create_draft", {"title": "held write"})
        unknown_ctx["x-byq-runtime-boot-id"] = previous["boot_id"]
        unknown_native = str(uuid4())
        unknown_root, unknown_identity = _open_root(store, unknown_ctx, f"acp-root-{uuid4().hex}", unknown_native)
        _bind(store, unknown_ctx, unknown_identity)
        unknown = _observe_tool(store, unknown_ctx, unknown_identity, "byq_feedback_create_draft",
            {"title": "unknown write"})
        assert _settle_tool(store, unknown_ctx, unknown_identity, unknown, "unknown")["outcome"] == "unknown"
        with pytest.raises(AgentConflict, match="already settled or unknown"):
            _abort_tool(store, unknown_ctx, unknown_identity, "byq_feedback_create_draft",
                {"title": "unknown write"}, unknown["mcp_request_id"])
        current = store.rotate_runtime_authority(uuid4().hex)
        with pytest.raises(AgentConflict, match="pending or unknown ACP tool ingress"):
            store.transfer_runtime_root_authority(root,
                previous_boot_id=previous["boot_id"], previous_authority_epoch=previous["authority_epoch"],
                boot_id=current["boot_id"], authority_epoch=current["authority_epoch"],
                owner_principal=ctx["x-byq-owner-principal"], workspace_id=ctx["x-byq-workspace-id"],
                session_id=ctx["x-byq-session-id"], trace_id=ctx["x-byq-trace-id"])
        with pytest.raises(AgentConflict, match="pending or unknown ACP tool ingress"):
            store.transfer_runtime_root_authority(unknown_root,
                previous_boot_id=previous["boot_id"], previous_authority_epoch=previous["authority_epoch"],
                boot_id=current["boot_id"], authority_epoch=current["authority_epoch"],
                owner_principal=unknown_ctx["x-byq-owner-principal"], workspace_id=unknown_ctx["x-byq-workspace-id"],
                session_id=unknown_ctx["x-byq-session-id"], trace_id=unknown_ctx["x-byq-trace-id"])
        with pytest.raises(AgentConflict, match="no longer current Backend authority"):
            _observe_tool(store, ctx, identity, "byq_feedback_create_draft", {"title": "late new dispatch"})
        status = store._fetch_one("""SELECT status,authority_status,authority_boot_id
            FROM agent_runtime_turns WHERE root_run_id=:root""", {"root": root})
        assert status == {"status": "active", "authority_status": "authority_revoked_unconfirmed",
            "authority_boot_id": previous["boot_id"]}
        assert store._fetch_one("""SELECT status FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:id""", {"id": observed["mcp_request_id"]})["status"] == "pending"
    finally:
        store.close()


def test_acp_close_fences_pending_and_unknown_ingress_then_freezes_settled_cursor():
    ctx = _context("close-fence")
    store = AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        root_native = str(uuid4())
        root, identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", root_native)
        _bind(store, ctx, identity)
        ingress = _observe_tool(store, ctx, identity, "byq_feedback_create_draft", {"title": "held write"})

        with pytest.raises(AgentConflict, match="pending ACP tool ingress"):
            store.close_runtime_root(root, boot_id=authority["boot_id"], sequence=2,
                outcome="interrupted", event_sha256="b" * 64)
        event = {"schema_version": "agent-run-lifecycle.v1", "root_run_id": root,
            "sequence": 2, "outcome": "interrupted"}
        with pytest.raises(AgentConflict, match="pending ACP tool ingress"):
            store.consume_runtime_lifecycle_event(event,
                trusted_owner=ctx["x-byq-owner-principal"],
                trusted_workspace=ctx["x-byq-workspace-id"],
                trusted_session_id=ctx["x-byq-session-id"],
                trusted_trace_id=ctx["x-byq-trace-id"],
                trusted_boot_id=authority["boot_id"])
        assert store._fetch_one("SELECT status FROM agent_runtime_turns WHERE root_run_id=:root",
            {"root": root})["status"] == "active"

        unknown = _settle_tool(store, ctx, identity, ingress, "unknown")
        assert unknown["outcome"] == "unknown"
        with pytest.raises(AgentConflict, match="unknown ACP tool ingress"):
            store.close_runtime_root(root, boot_id=authority["boot_id"], sequence=2,
                outcome="interrupted", event_sha256="b" * 64)
        with pytest.raises(AgentConflict, match="unknown ACP tool ingress"):
            store.consume_runtime_lifecycle_event(event,
                trusted_owner=ctx["x-byq-owner-principal"],
                trusted_workspace=ctx["x-byq-workspace-id"],
                trusted_session_id=ctx["x-byq-session-id"],
                trusted_trace_id=ctx["x-byq-trace-id"],
                trusted_boot_id=authority["boot_id"])

    finally:
        store.close()


def test_acp_close_projection_freezes_zero_cursor_for_new_root_and_lifecycle_terminal_path():
    ctx = _context("terminal-projection")
    store = AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        root_native = str(uuid4())
        root, identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", root_native)
        _bind(store, ctx, identity)
        event = {"schema_version": "agent-run-lifecycle.v1", "root_run_id": root,
            "sequence": 2, "outcome": "interrupted"}
        store.consume_runtime_lifecycle_event(event,
            trusted_owner=ctx["x-byq-owner-principal"],
            trusted_workspace=ctx["x-byq-workspace-id"],
            trusted_session_id=ctx["x-byq-session-id"],
            trusted_trace_id=ctx["x-byq-trace-id"],
            trusted_boot_id=authority["boot_id"])
        projection = store.runtime_roots_for_scope(owner_principal=ctx["x-byq-owner-principal"],
            workspace_id=ctx["x-byq-workspace-id"], session_id=ctx["x-byq-session-id"],
            trace_id=ctx["x-byq-trace-id"])
        row = next(row for row in projection["roots"] if row["root_run_id"] == root)
        assert row["terminal_acp_ingress_sequence"] == 0
        assert re.fullmatch(r"[0-9a-f]{64}", row["terminal_acp_ingress_sha256"])
        assert row["terminal_unknown_claim_count"] == 0
        assert re.fullmatch(r"[0-9a-f]{64}", row["terminal_unknown_claims_sha256"])
        assert row["terminal_sequence"] == 2
        with pytest.raises(AgentConflict, match="not active under current Backend authority"):
            _observe_tool(store, ctx, identity, "byq_feedback_create_draft", {"title": "after terminal"})
    finally:
        store.close()


def test_completed_roots_rebind_one_native_session_without_admitting_late_old_calls():
    """The native ID may persist; business and child identities remain root-scoped."""
    first = _context("native-reuse")
    store = AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        first["x-byq-runtime-boot-id"] = authority["boot_id"]
        native = str(uuid4())
        old_root, old_agent = _open_root(store, first, f"reuse-old-{uuid4().hex}", native)
        _bind(store, first, old_agent)
        old_child = _child(store, first, old_root, native, f"reuse-child-old-{uuid4().hex}")
        _bind(store, first, old_child)
        old_call = _observe_tool(store, first, old_child, "byq_agent_context", {})
        _settle_tool(store, first, old_child, old_call)
        closed = store.consume_runtime_lifecycle_event({
            "schema_version": "agent-run-lifecycle.v1", "root_run_id": old_root,
            "sequence": 2, "outcome": "completed",
        }, trusted_owner=first["x-byq-owner-principal"],
           trusted_workspace=first["x-byq-workspace-id"],
           trusted_session_id=first["x-byq-session-id"],
           trusted_trace_id=first["x-byq-trace-id"],
           trusted_boot_id=authority["boot_id"])
        assert closed["root_run_id"] == old_root

        second = {**first, "x-byq-dsh-run-id": f"generation-acp-native-reuse-{uuid4().hex}"}
        new_root, new_agent = _open_root(store, second, f"reuse-new-{uuid4().hex}", native,
            sequence=3)
        _bind(store, second, new_agent)
        assert new_root != old_root
        assert new_agent["agent_run_id"] != old_agent["agent_run_id"]
        assert new_agent["native_agent_session_id"] == old_agent["native_agent_session_id"] == native
        new_child = _child(store, second, new_root, native, f"reuse-child-new-{uuid4().hex}")
        child_receipt = _bind(store, second, new_child)
        assert child_receipt["parent_run_id"] == new_agent["agent_run_id"]
        new_call = _observe_tool(store, second, new_child, "byq_agent_context", {})
        assert new_call["root_run_id"] == new_root
        assert new_call["agent_run_id"] == new_child["agent_run_id"]
        _settle_tool(store, second, new_child, new_call)

        with pytest.raises(AgentConflict, match="not active under current Backend authority"):
            _observe_tool(store, first, old_child, "byq_strategy_validate",
                {"agent_run_id": old_child["agent_run_id"], "task_id": "late-old-task", "strategy": {}})
    finally:
        store.close()


def test_acp_settled_dispatch_is_included_in_terminal_cursor_digest():
    ctx = _context("settled-cursor")
    store = AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        root_native = str(uuid4())
        root, identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", root_native)
        _bind(store, ctx, identity)
        ingress = _observe_tool(store, ctx, identity, "byq_feedback_create_draft", {"title": "settled"})
        settle_receipt = _settle_tool(store, ctx, identity, ingress)
        assert settle_receipt["outcome"] == "settled"
        with pytest.raises(AgentConflict, match="already settled or unknown"):
            _abort_tool(store, ctx, identity, "byq_feedback_create_draft", {"title": "settled"},
                ingress["mcp_request_id"])

        close_receipt = store.close_runtime_root(root, boot_id=authority["boot_id"], sequence=2,
            outcome="completed", event_sha256="d" * 64)
        assert close_receipt["root_run_id"] == root
        row = store._fetch_one("""SELECT terminal_acp_ingress_sequence,terminal_acp_ingress_sha256,
                terminal_unknown_claim_count,terminal_unknown_claims_sha256,status
            FROM agent_runtime_turns WHERE root_run_id=:root""", {"root": root})
        assert row["status"] == "completed"
        assert row["terminal_acp_ingress_sequence"] == 1
        expected_cursor = acp_binding_sha256({
            "schema_version": "byq-acp-root-ingress-cursor.v1", "root_run_id": root,
            "sequence": 1, "events": [{"sequence": 1, "event_sha256": ingress["event_sha256"],
                "kind": "tool_ingress", "status": "settled", "outcome": "settled",
                "settlement_sha256": settle_receipt["settlement_sha256"]}],
        })
        assert row["terminal_acp_ingress_sha256"] == expected_cursor
        assert row["terminal_unknown_claim_count"] == 0
        assert row["terminal_unknown_claims_sha256"] == acp_binding_sha256({
            "schema_version": "byq-acp-unknown-claims.v1", "root_run_id": root, "claims": []})
    finally:
        store.close()


@pytest.mark.parametrize("producer", ("tool-observe", "tool-abort", "domain-observe"))
def test_acp_root_ingress_producers_continue_past_4096_and_freeze_complete_cursor(producer: str):
    ctx = _context(f"large-cursor-{producer}")
    catalog = research = None
    store = AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        root_native = str(uuid4())
        root, root_identity = _open_root(store, ctx, f"large-cursor-{uuid4().hex}", root_native)
        _bind(store, ctx, root_identity)

        dispatch_identity = root_identity
        if producer == "domain-observe":
            catalog, research = ConversationCatalogStore(), ResearchStore()
            task = _create_task(ctx, catalog, research, f"large-cursor-{uuid4().hex}")
            dispatch_identity = _child(store, ctx, root, root_native, f"large-child-{uuid4().hex}")
            _bind(store, ctx, dispatch_identity)
            _assign_validation(store, ctx, dispatch_identity, task["task_id"])

        template_receipt = _observe_tool(store, ctx, root_identity, "byq_agent_context",
            {"fixture": "real-template"})
        _settle_tool(store, ctx, root_identity, template_receipt)
        template = store._fetch_one("""SELECT * FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:request""", {"request": template_receipt["mcp_request_id"]})
        assert template is not None
        _seed_settled_ingress_history(store, template, range(2, 4097))
        assert store._fetch_one("""SELECT count(*) AS count FROM agent_acp_tool_ingress_observations
            WHERE root_run_id=:root""", {"root": root})["count"] == 4096

        if producer == "tool-observe":
            tail_receipt = _observe_tool(store, ctx, dispatch_identity, "byq_agent_context",
                {"fixture": "after-former-bound"})
            assert tail_receipt["sequence"] == 4097
            _settle_tool(store, ctx, dispatch_identity, tail_receipt)
            tail_kind = "tool_ingress"
        elif producer == "tool-abort":
            tail_receipt = _abort_tool(store, ctx, dispatch_identity, "byq_agent_context",
                {"fixture": "aborted-after-former-bound"})
            assert tail_receipt["sequence"] == 4097
            assert tail_receipt["outcome"] == "aborted_before_dispatch"
            tail_kind = "tool_ingress"
        else:
            arguments = {"task_id": task["task_id"],
                "agent_run_id": dispatch_identity["agent_run_id"],
                "idempotency_key": f"large-cursor-{uuid4().hex}",
                "strategy": {"code": "VALIDATED_FIXTURE_ONLY"}}
            observation = {"schema_version": "byq-acp-domain-call-observe.v1",
                "mcp_request_id": uuid4().hex, "root_run_id": root,
                "runtime_boot_id": authority["boot_id"],
                "native_agent_session_id": dispatch_identity["native_agent_session_id"],
                "action": "byq_strategy_validate", "arguments": arguments}
            tail_receipt = store.observe_acp_domain_call(observation, trusted_scope=_scope(ctx, root))
            assert tail_receipt["sequence"] == 4097
            tail_kind = "domain_call"

        store.close_runtime_root(root, boot_id=authority["boot_id"], sequence=2,
            outcome="completed", event_sha256="f" * 64)
        sequence, expected_digest, events = _independent_cursor_digest(store, root)
        assert sequence == 4097
        assert events[-1]["kind"] == tail_kind
        assert events[-1]["event_sha256"] == tail_receipt["event_sha256"]
        terminal = store._fetch_one("""SELECT status,terminal_acp_ingress_sequence,
                terminal_acp_ingress_sha256,terminal_unknown_claim_count
            FROM agent_runtime_turns WHERE root_run_id=:root""", {"root": root})
        assert terminal == {"status": "completed", "terminal_acp_ingress_sequence": 4097,
            "terminal_acp_ingress_sha256": expected_digest, "terminal_unknown_claim_count": 0}
    finally:
        store.close()
        if catalog is not None:
            catalog.close()
        if research is not None:
            research.close()


def test_acp_terminal_cursor_still_rejects_sequence_gaps_after_4096_gate_removal():
    ctx = _context("cursor-gap")
    store = AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        root_native = str(uuid4())
        root, identity = _open_root(store, ctx, f"cursor-gap-{uuid4().hex}", root_native)
        _bind(store, ctx, identity)
        ingress = _observe_tool(store, ctx, identity, "byq_agent_context", {"fixture": "gap-template"})
        _settle_tool(store, ctx, identity, ingress)
        template = store._fetch_one("""SELECT * FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:request""", {"request": ingress["mcp_request_id"]})
        assert template is not None
        # The second valid row claims sequence 3, leaving sequence 2 absent.
        # The fixture inserts an internally consistent row; only the shared cursor has a gap.
        _seed_settled_ingress_history(store, template, [3])

        with pytest.raises(AgentConflict, match="not contiguous"):
            store.close_runtime_root(root, boot_id=authority["boot_id"], sequence=2,
                outcome="completed", event_sha256="a" * 64)
        root_state = store._fetch_one("""SELECT status,terminal_acp_ingress_sequence,
                terminal_acp_ingress_sha256 FROM agent_runtime_turns WHERE root_run_id=:root""",
            {"root": root})
        assert root_state == {"status": "active", "terminal_acp_ingress_sequence": None,
            "terminal_acp_ingress_sha256": None}
    finally:
        store.close()


def test_acp_observation_uses_session_evidence_sequence_after_closed_root_history():
    ctx = _context(f"session-evidence-{uuid4().hex}")
    catalog, research, store = ConversationCatalogStore(), ResearchStore(), AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        conversation = catalog.create(ctx["x-byq-owner-principal"],
            ctx["x-byq-session-id"], ctx["x-byq-trace-id"])
        task = research.create_task({"owner_principal": ctx["x-byq-owner-principal"],
            "title": "ACP session evidence history", "objective": "Synthetic retained evidence",
            "trace_id": ctx["x-byq-trace-id"], "idempotency_key": f"task-{uuid4().hex}"},
            trusted_context={"owner_principal": ctx["x-byq-owner-principal"],
                "workspace_id": ctx["x-byq-workspace-id"], "actor_principal": ctx["x-byq-actor-principal"],
                "trace_id": ctx["x-byq-trace-id"], "session_id": ctx["x-byq-session-id"]})

        old_root, old_identity = _open_root(store, ctx, f"old-{uuid4().hex}", str(uuid4()))
        _bind(store, ctx, old_identity)
        legacy_scope = {"trusted_owner": ctx["x-byq-owner-principal"],
            "trusted_workspace": ctx["x-byq-workspace-id"],
            "trusted_session_id": ctx["x-byq-session-id"],
            "trusted_trace_id": ctx["x-byq-trace-id"],
            "trusted_boot_id": ctx["x-byq-runtime-boot-id"],
            "conversation_id": conversation["conversation_id"]}
        history = _domain_evidence_row(ctx, old_root, old_identity["agent_run_id"], task["task_id"], 1)
        history_receipt = store.consume_domain_call_evidence(history, **legacy_scope)
        assert history_receipt == call_evidence_receipt(history)
        _seed_domain_evidence_rows(store, ctx, history, 1024)
        assert store._fetch_one("""SELECT count(*) AS count, max(sequence) AS max_sequence
            FROM agent_domain_call_evidence WHERE owner_principal=:owner AND workspace_id=:workspace
              AND session_id=:session""", {"owner": ctx["x-byq-owner-principal"],
            "workspace": ctx["x-byq-workspace-id"], "session": ctx["x-byq-session-id"]}) == {
                "count": 1024, "max_sequence": 1024}

        store.consume_runtime_lifecycle_event({
            "schema_version": "agent-run-lifecycle.v1", "root_run_id": old_root,
            "sequence": 2, "outcome": "completed",
        }, trusted_owner=ctx["x-byq-owner-principal"],
            trusted_workspace=ctx["x-byq-workspace-id"],
            trusted_session_id=ctx["x-byq-session-id"],
            trusted_trace_id=ctx["x-byq-trace-id"], trusted_boot_id=authority["boot_id"])
        assert store._fetch_one("SELECT status FROM agent_runtime_turns WHERE root_run_id=:root",
            {"root": old_root})["status"] == "completed"

        next_ctx = {**ctx, "x-byq-dsh-run-id": f"generation-{uuid4().hex}"}
        new_root, root_identity = _open_root(store, next_ctx, f"new-{uuid4().hex}", str(uuid4()), sequence=3)
        _bind(store, next_ctx, root_identity)
        child = _child(store, next_ctx, new_root, root_identity["native_root_session_id"],
            f"child-{uuid4().hex}")
        _bind(store, next_ctx, child)
        _assign_validation(store, next_ctx, child, task["task_id"])
        arguments = {"task_id": task["task_id"], "agent_run_id": child["agent_run_id"],
            "idempotency_key": f"new-root-{uuid4().hex}", "strategy": {"code": "VALID_NEW_ROOT"}}
        observation = {"schema_version": "byq-acp-domain-call-observe.v1",
            "mcp_request_id": uuid4().hex, "root_run_id": new_root,
            "runtime_boot_id": authority["boot_id"],
            "native_agent_session_id": child["native_agent_session_id"],
            "action": "byq_strategy_validate", "arguments": arguments}
        new_scope = _scope(next_ctx, new_root)
        receipt = store.observe_acp_domain_call(observation, trusted_scope=new_scope)
        assert receipt["sequence"] == 1  # Root ingress cursor starts independently.
        assert store.observe_acp_domain_call(observation, trusted_scope=new_scope) == receipt
        evidence_row = store._fetch_one("""SELECT sequence,root_run_id FROM agent_domain_call_evidence
            WHERE owner_principal=:owner AND workspace_id=:workspace AND session_id=:session
              AND sequence=1025""", {"owner": ctx["x-byq-owner-principal"],
            "workspace": ctx["x-byq-workspace-id"], "session": ctx["x-byq-session-id"]})
        observation_row = store._fetch_one("""SELECT evidence_sequence,sequence FROM
            agent_acp_domain_call_observations WHERE mcp_request_id=:request""",
            {"request": observation["mcp_request_id"]})
        assert evidence_row == {"sequence": 1025, "root_run_id": new_root}
        assert observation_row == {"evidence_sequence": 1025, "sequence": 1}
        with pytest.raises(AgentConflict, match="request id was reused"):
            store.observe_acp_domain_call({**observation, "arguments": {
                **arguments, "strategy": {"code": "CHANGED_INPUT"}}}, trusted_scope=new_scope)
        with pytest.raises(AgentUnauthorized):
            store.observe_acp_domain_call(observation,
                trusted_scope={**new_scope, "root": "f" * 32})
        assert store._fetch_one("""SELECT count(*) AS count FROM agent_domain_call_evidence
            WHERE owner_principal=:owner AND workspace_id=:workspace AND session_id=:session""",
            {"owner": ctx["x-byq-owner-principal"], "workspace": ctx["x-byq-workspace-id"],
             "session": ctx["x-byq-session-id"]})["count"] == 1025
        store.consume_runtime_lifecycle_event({
            "schema_version": "agent-run-lifecycle.v1", "root_run_id": new_root,
            "sequence": 4, "outcome": "completed",
        }, trusted_owner=next_ctx["x-byq-owner-principal"],
            trusted_workspace=next_ctx["x-byq-workspace-id"],
            trusted_session_id=next_ctx["x-byq-session-id"],
            trusted_trace_id=next_ctx["x-byq-trace-id"], trusted_boot_id=authority["boot_id"])
    finally:
        store.close()
        research.close()
        catalog.close()


def test_acp_abort_existing_pending_observation_is_exact_idempotent_and_scope_bound():
    ctx = _context("abort-pending")
    store = AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        native_root = str(uuid4())
        root, identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", native_root)
        _bind(store, ctx, identity)
        request_id = uuid4().hex
        tool_name = "byq_feedback_create_draft"
        arguments = {"title": "NO_RAW_ABORT_ARGUMENT"}
        observed = _observe_tool(store, ctx, identity, tool_name, arguments, request_id)

        foreign_scope = {**_scope(ctx, root), "owner": "foreign-owner"}
        with pytest.raises(AgentUnauthorized):
            _abort_tool(store, ctx, identity, tool_name, arguments, request_id, scope=foreign_scope)

        aborted = _abort_tool(store, ctx, identity, tool_name, arguments, request_id)
        assert set(aborted) == {"schema_version", "mcp_request_id", "root_run_id", "runtime_boot_id",
            "native_root_session_id", "native_agent_session_id", "native_parent_session_id",
            "origin", "depth", "tool_name", "arguments_sha256", "sequence", "event_sha256",
            "outcome", "abort_sha256"}
        assert aborted["schema_version"] == "byq-acp-tool-ingress-abort-receipt.v1"
        assert aborted["outcome"] == "aborted_before_dispatch"
        assert aborted["sequence"] == observed["sequence"]
        assert aborted["event_sha256"] == observed["event_sha256"]
        assert _abort_tool(store, ctx, identity, tool_name, arguments, request_id) == aborted
        with pytest.raises(AgentConflict, match="outcome is already fixed"):
            _settle_tool(store, ctx, identity, observed, "settled")
        with pytest.raises(AgentConflict, match="aborted before dispatch"):
            _observe_tool(store, ctx, identity, tool_name, arguments, request_id)
        persisted = store._fetch_one("""SELECT status,arguments_sha256,settlement_json::text AS settlement,
                receipt_json::text AS receipt
            FROM agent_acp_tool_ingress_observations WHERE mcp_request_id=:id""", {"id": request_id})
        assert persisted["status"] == "settled"
        assert "NO_RAW_ABORT_ARGUMENT" not in persisted["settlement"] + persisted["receipt"]
        assert re.fullmatch(r"[0-9a-f]{64}", persisted["arguments_sha256"])
    finally:
        store.close()


def test_acp_abort_before_observe_leaves_tombstone_and_fences_late_observe():
    ctx = _context("abort-before-observe")
    first, second = AgentResearchStore(), AgentResearchStore()
    try:
        authority = first.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        native_root = str(uuid4())
        root, identity = _open_root(first, ctx, f"acp-root-{uuid4().hex}", native_root)
        _bind(first, ctx, identity)
        request_id = uuid4().hex
        tool_name = "byq_feedback_create_draft"
        arguments = {"title": "ABORT_TOMBSTONE_SECRET"}
        observed_body = {"schema_version": "byq-acp-tool-ingress-observe.v1",
            "mcp_request_id": request_id,
            **{key: identity[key] for key in ("root_run_id", "runtime_boot_id", "native_root_session_id",
                "native_agent_session_id", "native_parent_session_id", "origin", "depth")},
            "tool_name": tool_name, "arguments": arguments}
        barrier = Barrier(2)

        def observe():
            barrier.wait()
            try:
                return first.observe_acp_tool_ingress(observed_body,
                    trusted_scope=_scope(ctx, root))
            except AgentConflict as error:
                return error

        def abort():
            barrier.wait()
            return _abort_tool(second, ctx, identity, tool_name, arguments, request_id)

        with ThreadPoolExecutor(max_workers=2) as pool:
            observed_future = pool.submit(observe)
            aborted_future = pool.submit(abort)
            observed_result = observed_future.result()
            aborted = aborted_future.result()
        assert aborted["outcome"] == "aborted_before_dispatch"
        assert isinstance(observed_result, AgentConflict) or observed_result["event_sha256"] == aborted["event_sha256"]
        assert _abort_tool(first, ctx, identity, tool_name, arguments, request_id) == aborted
        with pytest.raises(AgentConflict, match="aborted before dispatch"):
            _observe_tool(first, ctx, identity, tool_name, arguments, request_id)

        closed = first.close_runtime_root(root, boot_id=authority["boot_id"], sequence=2,
            outcome="interrupted", event_sha256="e" * 64)
        assert closed["root_run_id"] == root
        projection = first.runtime_roots_for_scope(owner_principal=ctx["x-byq-owner-principal"],
            workspace_id=ctx["x-byq-workspace-id"], session_id=ctx["x-byq-session-id"],
            trace_id=ctx["x-byq-trace-id"])
        row = next(item for item in projection["roots"] if item["root_run_id"] == root)
        assert row["terminal_acp_ingress_sequence"] == 1
        assert _abort_tool(first, ctx, identity, tool_name, arguments, request_id) == aborted
        persisted = first._fetch_one("""SELECT status,settlement_json::text AS settlement,
                receipt_json::text AS receipt FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:id""", {"id": request_id})
        assert persisted["status"] == "settled"
        assert "ABORT_TOMBSTONE_SECRET" not in persisted["settlement"] + persisted["receipt"]
    finally:
        second.close()
        first.close()


def test_acp_abort_commit_first_rejects_late_observe_and_exact_retry_survives_close():
    ctx = _context("abort-first")
    store = AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        native_root = str(uuid4())
        root, identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", native_root)
        _bind(store, ctx, identity)
        request_id = uuid4().hex
        tool_name = "byq_feedback_create_draft"
        arguments = {"title": "LATE_OBSERVE_SECRET"}
        aborted = _abort_tool(store, ctx, identity, tool_name, arguments, request_id)
        assert _abort_tool(store, ctx, identity, tool_name, arguments, request_id) == aborted
        with pytest.raises(AgentConflict, match="aborted before dispatch"):
            _observe_tool(store, ctx, identity, tool_name, arguments, request_id)
        store.close_runtime_root(root, boot_id=authority["boot_id"], sequence=2,
            outcome="interrupted", event_sha256="f" * 64)
        assert _abort_tool(store, ctx, identity, tool_name, arguments, request_id) == aborted
    finally:
        store.close()



def test_research_data_continuation_limits_tools_to_the_verified_scope():
    from app.agent_research import AgentUnauthorized
    from app.domain_call_admission import _require_research_continuation_arguments

    scope = {
        "symbols": ["600036.SH"], "start_date": "20261118", "end_date": "20261120",
        "data_requirements": {"daily_basic": ["pe_ttm"], "fundamentals": ["roe"]},
    }
    check = _require_research_continuation_arguments
    check(scope, "byq_market_daily", {"ts_code": "600036.SH", "trade_date": "20261119"})
    check(scope, "byq_market_valuation", {
        "symbols": ["600036.SH"], "trade_date": "20261119", "fields": ["pe_ttm"],
    })
    check(scope, "byq_market_fundamentals", {
        "symbols": ["600036.SH"], "as_of_date": "20261120", "fields": ["roe"],
    })
    daily_authorization = {"run_id": "agent_run_" + "a" * 32, "action": "byq_market_daily",
                           "resource_type": "market_daily", "resource_id": "600036.SH"}
    check(scope, "byq_agent_authorize", daily_authorization)
    check(scope, "byq_agent_audit", {**daily_authorization, "outcome": "succeeded"})
    for tool, args in (
        ("byq_market_daily", {"ts_code": "600036.SH", "trade_date": "20261121"}),
        ("byq_market_daily", {"ts_code": "000001.SZ", "trade_date": "20261119"}),
        ("byq_market_valuation", {"symbols": ["600036.SH"], "trade_date": "20261119", "fields": ["pb"]}),
        ("byq_data_demand_create", {}),
        ("byq_agent_authorize", {"run_id": "agent_run_" + "a" * 32, "action": "byq_backtest_task_create"}),
        ("byq_agent_authorize", {**daily_authorization, "resource_type": "market_valuation"}),
        ("byq_agent_audit", {**daily_authorization, "resource_id": "000001.SZ", "outcome": "succeeded"}),
    ):
        with pytest.raises(AgentUnauthorized):
            check(scope, tool, args)


def test_fund_continuation_pins_unit_nav_dates_and_data_version():
    from app.agent_research import AgentUnauthorized
    from app.domain_call_admission import _require_research_continuation_arguments as check

    scope = {
        "asset_type": "fund", "symbols": ["015915.OF"], "start_date": "20261102",
        "end_date": "20261203", "as_of_date": "20261203", "nav_basis": "unit_nav",
    }
    version = "a" * 64
    arguments = {
        "scope_kind": "fund_nav_research", "symbol": "015915.OF", "start_date": "2026-11-02", "end_date": "2026-12-03",
        "as_of_date": "2026-12-03", "nav_basis": "unit_nav", "data_version": version,
    }
    tool = "byq_market_fund_research"
    check(scope, tool, arguments, data_version=version)
    for bad in (dict(arguments, symbol="512480.SH"), {k: v for k, v in arguments.items() if k != "symbol"}):
        with pytest.raises(AgentUnauthorized):
            check(scope, tool, bad, data_version=version)
    authorization = {"run_id": "agent_run_" + "1" * 32, "action": tool,
                     "resource_type": "fund_nav_research", "resource_id": "015915.OF"}
    check(scope, "byq_agent_authorize", authorization, data_version=version)
    with pytest.raises(AgentUnauthorized):
        check(scope, "byq_agent_authorize", {**authorization, "resource_id": "512480.SH"}, data_version=version)
    with pytest.raises(AgentUnauthorized):
        check(scope, "byq_agent_authorize", {**authorization, "resource_type": "etf_price_share_research"}, data_version=version)
    for extra in (
        {"as_of_date": "2026-12-02"}, {"start_date": "2026-11-01"}, {"nav_basis": "adj_nav"},
        {"scope_kind": "etf_price_share_research"}, {"data_version": "b" * 64}, {"symbols": ["015915.OF"]},
    ):
        with pytest.raises(AgentUnauthorized):
            check(scope, tool, {**arguments, **extra}, data_version=version)
    with pytest.raises(AgentUnauthorized):
        check(scope, "byq_data_demand_create", {}, data_version=version)


def test_etf_continuation_pins_three_series_in_the_original_window():
    from app.agent_research import AgentUnauthorized
    from app.domain_call_admission import _require_research_continuation_arguments as check
    from app.research_data_continuation import ResearchDataContinuationStore

    kind, tool, symbol = "etf_price_share_research", "byq_market_fund_research", "512480.SH"
    scope = {
        "kind": "conversation_research", "asset_type": "fund", "symbols": [symbol],
        "start_date": "20261127", "end_date": "20261203",
    }
    version = "a" * 64
    arguments = {
        "scope_kind": kind, "symbol": symbol, "start_date": "2026-11-27", "end_date": "2026-12-03", "data_version": version,
    }
    check(scope, tool, arguments, data_version=version)
    auth = {"run_id": "agent_run_" + "1" * 32, "action": tool, "resource_type": kind, "resource_id": symbol}
    check(scope, "byq_agent_authorize", auth, data_version=version)
    for extra in ({"resource_type": "fund_nav_research"}, {"resource_id": "015915.OF"}):
        with pytest.raises(AgentUnauthorized):
            check(scope, "byq_agent_authorize", {**auth, **extra}, data_version=version)
    for extra in (
        {"start_date": "2026-11-26"}, {"data_version": "b" * 64},
        {"as_of_date": "2026-12-03"}, {"nav_basis": "unit_nav"}, {"scope_kind": "etf_split_research"},
    ):
        with pytest.raises(AgentUnauthorized):
            check(scope, tool, {**arguments, **extra}, data_version=version)
    with pytest.raises(AgentUnauthorized):
        check(scope, "byq_data_demand_create", {}, data_version=version)
    instruction = ResearchDataContinuationStore._instruction(scope, version, continuation_id="rdcontinuation_" + "1" * 32)
    assert json.dumps(arguments, sort_keys=True, separators=(",", ":")) in instruction
    assert symbol in instruction and "沪深300" in instruction and "万份" in instruction

    class Ready:
        def assess(self, _requirement):
            return {"state": "ready", "ready_input_sha256": version}

    requirement = {"kind": kind, "start_date": scope["start_date"], "end_date": scope["end_date"]}
    row = {"scope_json": scope, "requirements_json": [requirement]}
    ready = ResearchDataContinuationStore._assess_ready
    assert ready(row, Ready()) == version
    assert ready({**row, "scope_json": {**scope, "nav_basis": "unit_nav"}}, Ready()) is None
    assert ready({**row, "requirements_json": [{**requirement, "kind": "etf_split_research"}]}, Ready()) is None


def test_index_continuation_allows_only_its_verified_scope_version_and_pages():
    from app.agent_research import AgentUnauthorized
    from app.domain_call_admission import _require_research_continuation_arguments as check
    from app.research_data_continuation import ResearchDataContinuationStore

    scope = {
        "asset_type": "index", "symbols": ["000300.SH", "000905.SH"],
        "start_date": "20161125", "end_date": "20261124", "data_requirements": {},
    }
    version = "a" * 64
    arguments = {
        "symbols": scope["symbols"], "start_date": "2016-11-25", "end_date": "2026-11-24",
        "data_version": version, "offset": 200, "limit": 100,
    }
    tool = "byq_market_index_daily"
    check(scope, tool, arguments, data_version=version)
    check(scope, tool, {**arguments, "symbols": list(reversed(arguments["symbols"]))}, data_version=version)
    authorization = {"run_id": "agent_run_" + "b" * 32, "action": tool}
    check(scope, "byq_agent_authorize", authorization)
    for action in ("byq_agent_authorize", "byq_agent_audit"):
        payload = {**authorization, "resource_type": "market_data"}
        if action == "byq_agent_audit":
            payload["outcome"] = "success"
        check(scope, action, {**payload, "resource_id": "000300.SH,000905.SH"}, data_version=version)
        check(scope, action, {**payload, "resource_id": "000300.SH"}, data_version=version)
        for resource_id in ("000905.SH,000300.SH", "000300.SH,000001.SH", "000300.SH,000905.SH,000001.SH"):
            with pytest.raises(AgentUnauthorized):
                check(scope, action, {**payload, "resource_id": resource_id}, data_version=version)
        with pytest.raises(AgentUnauthorized):
            check({**scope, "asset_type": "stock"}, action,
                {**payload, "resource_id": "000300.SH,000905.SH"}, data_version=version)
    continuation_id = "rdcontinuation_" + "c" * 32
    instruction = ResearchDataContinuationStore._instruction(
        scope, version, continuation_id=continuation_id,
    )
    assert instruction.index("byq_agent_run_start") < instruction.index(tool)
    assert "MCP 逐次授权和审计" in instruction
    assert "byq_agent_authorize" not in instruction and "byq_agent_audit" not in instruction
    assert json.dumps({
        "role_id": "quant_orchestrator", "idempotency_key": continuation_id,
    }, separators=(",", ":")) in instruction
    assert tool in instruction and version in instruction and arguments["start_date"] in instruction
    assert "原样展示 verified_summary_markdown" in instruction
    assert "盘中极值使用 lowest_intraday_price 和 highest_intraday_price" in instruction
    assert "收盘极值使用 lowest_close 和 highest_close" in instruction
    for changes in ({"symbols": ["000300.SH"]}, {"start_date": "2016-11-26"}, {"data_version": "b" * 64}):
        with pytest.raises(AgentUnauthorized):
            check(scope, tool, {**arguments, **changes}, data_version=version)
    for other_tool in ("byq_market_daily", "byq_data_demand_create"):
        with pytest.raises(AgentUnauthorized):
            check(scope, other_tool, {}, data_version=version)
    with pytest.raises(AgentUnauthorized):
        check({**scope, "asset_type": None}, tool, arguments, data_version=version)


def test_index_valuation_continuation_binds_the_exact_fields_as_well_as_the_version():
    from app.agent_research import AgentUnauthorized
    from app.domain_call_admission import _require_research_continuation_arguments as check
    from app.research_data_continuation import ResearchDataContinuationStore

    scope = {
        "asset_type": "index", "symbols": ["000905.SH"],
        "start_date": "20211129", "end_date": "20261124",
        "data_requirements": {"index_valuation": ["pb", "pe_ttm"]},
    }
    version = "a" * 64
    tool = "byq_market_index_daily"
    arguments = {
        "symbols": ["000905.SH"], "start_date": "2021-11-29", "end_date": "2026-11-24",
        "data_version": version, "fields": ["pe_ttm", "pb"],
    }
    check(scope, tool, arguments, data_version=version)
    instruction = ResearchDataContinuationStore._instruction(
        scope, version, continuation_id="rdcontinuation_" + "c" * 32,
    )
    assert "原样展示 verified_summary_markdown，包括指标口径、来源、分位与样本计数" in instruction
    assert "仅在用户需要且有已核验证据时补充解读" in instruction
    assert "不要根据这次只读工具调用断言整个研究没有访问供应商" in instruction
    for changes in ({"fields": ["pe_ttm"]}, {"fields": ["pb", "pe", "pe_ttm"]}, {"fields": None},
                    {"fields": ["pb", "pb"]}, {"symbols": ["000300.SH"]},
                    {"end_date": "2026-11-23"}, {"data_version": "b" * 64}):
        with pytest.raises(AgentUnauthorized):
            check(scope, tool, {**arguments, **changes}, data_version=version)
    with pytest.raises(AgentUnauthorized):
        check({**scope, "data_requirements": {}}, tool, arguments, data_version=version)


@pytest.mark.parametrize(("kind", "selection", "args", "changes"), [
    ("sw2021_comparison", {"fields": ["close", "pb"]}, {"fields": ["pb", "close"]},
     [{"fields": ["close"]}, {"fields": ["close", "pe"]}, {"industry_code": "801010.SI"}]),
    ("sw2021_breadth", {"industry_code": "801010.SI"},
     {"mode": "breadth", "industry_code": "801010.SI", "offset": 10, "limit": 20},
     [{"mode": "comparison"}, {"industry_code": "801020.SI"}, {"fields": ["close"]}]),
    ("sw2021_breadth", {}, {"mode": "breadth"}, [{"industry_code": "801010.SI"}, {"offset": 10}]),
])
def test_industry_continuation_pins_mode_fields_code_window_and_version(kind, selection, args, changes):
    from app.agent_research import AgentUnauthorized
    from app.domain_call_admission import _require_research_continuation_arguments as check

    tool = "byq_market_industry_comparison"
    version = "e" * 64
    scope = {"asset_type": "industry", "capability_id": kind, "symbols": ["SW2021"],
             "start_date": "20261127", "end_date": "20261202", **selection}
    arguments = {"start_date": "2026-11-27", "end_date": "2026-12-02", "data_version": version, **args}
    check(scope, tool, arguments, data_version=version)
    auth = {"run_id": "agent_run_" + "1" * 32, "action": tool, "resource_type": kind, "resource_id": "SW2021"}
    check(scope, "byq_agent_authorize", auth, data_version=version)
    for delta in ({"start_date": "2026-11-26"}, {"data_version": "b" * 64}, *changes):
        with pytest.raises(AgentUnauthorized):
            check(scope, tool, {**arguments, **delta}, data_version=version)
    for other in ("byq_market_index_daily", "byq_data_demand_create"):
        with pytest.raises(AgentUnauthorized):
            check(scope, other, {}, data_version=version)
    with pytest.raises(AgentUnauthorized):
        check(scope, "byq_agent_authorize", {**auth, "resource_id": "801020.SI"}, data_version=version)


def test_assignment_revocation_between_observation_and_business_dispatch(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    from app.acp_task_access import change_assignment

    store = main.agent_store
    monkeypatch.setattr(main, "MCP_BACKEND_PROOF_TOKEN", "test-private-acp-proof")
    ctx = _context("assignment-withdraw")
    boot = store.rotate_runtime_authority(uuid4().hex)["boot_id"]
    ctx["x-byq-runtime-boot-id"] = boot
    native = str(uuid4())
    root, parent = _open_root(store, ctx, uuid4().hex, native)
    _bind(store, ctx, parent)
    child = _child(store, ctx, root, native, uuid4().hex)
    _bind(store, ctx, child)
    catalog = ConversationCatalogStore()
    try:
        task = _create_task(ctx, catalog, main.research_store, uuid4().hex)["task_id"]
    finally:
        catalog.close()
    run = child["agent_run_id"]
    args = {"agent_run_id": run, "task_id": task, "strategy": {}, "idempotency_key": uuid4().hex}
    proof = {"schema_version": "byq-acp-domain-call-observe.v1", "mcp_request_id": uuid4().hex,
             "root_run_id": root, "runtime_boot_id": boot, "action": "byq_strategy_validate",
             "native_agent_session_id": child["native_agent_session_id"], "arguments": args}
    with pytest.raises(AgentUnauthorized):
        store.observe_acp_domain_call(proof, trusted_scope=_scope(ctx, root))
    _assign_validation(store, ctx, child, task)
    receipt = store.observe_acp_domain_call(proof, trusted_scope=_scope(ctx, root))
    claim = store.claim_domain_call("byq_strategy_validate", args,
        trusted_owner=ctx["x-byq-owner-principal"], trusted_workspace=ctx["x-byq-workspace-id"],
        trusted_session_id=ctx["x-byq-session-id"], trusted_trace_id=ctx["x-byq-trace-id"],
        trusted_generation=ctx["x-byq-dsh-run-id"], trusted_root=root, trusted_boot_id=boot,
        trusted_acp_observation_id=receipt["mcp_request_id"])
    assert claim["state"] == "claimed"
    read = _observe_tool(store, ctx, child, "byq_research_get", {"entity_type": "research_task", "entity_id": task})
    headers = {**ctx, "authorization": "Bearer test-private-acp-proof", "x-byq-root-run-id": root,
               "x-byq-acp-native-root-session-id": native, "x-byq-acp-native-parent-session-id": native,
               "x-byq-acp-native-agent-session-id": child["native_agent_session_id"],
               "x-byq-acp-origin": "subagent", "x-byq-acp-depth": "1",
               "x-byq-acp-observation-id": read["mcp_request_id"]}
    client = TestClient(main.app)
    url = "/internal/acp/assigned/v1/research/tasks/" + task
    assert client.get(url, headers=headers).status_code == 200
    authorization = {"run_id": run, "action": "byq_research_get",
                     "resource_type": "research_task", "resource_id": task}
    pending = _observe_tool(store, ctx, child, "byq_agent_authorize", authorization)
    change_assignment(store, run, {"action": "withdraw", "boot_id": boot, "task_id": task,
        "role_id": "strategy_researcher", "resource": ["byq_strategy_validate", {"task_id": task}]}, ctx)
    assert client.get(url, headers=headers).status_code == 403
    with pytest.raises(AgentUnauthorized):
        _authorize_tool(store, ctx, child, pending, authorization)
    with pytest.raises(AgentUnauthorized):
        store.execute_domain_call(claim, lambda _: pytest.fail("withdrawn write executed"))


@pytest.mark.parametrize("replay", [False, True])
def test_historical_strategy_receipt_requires_fresh_parent_write(replay):
    from app import main
    from app.acp_task_access import require_task
    from tests.test_strategy_artifact import strategy_payload

    store = main.agent_store
    ctx = _context("receipt-" + uuid4().hex[:8])
    boot = store.rotate_runtime_authority(uuid4().hex)["boot_id"]
    ctx["x-byq-runtime-boot-id"] = boot
    catalog = ConversationCatalogStore()
    try:
        task = _create_task(ctx, catalog, main.research_store, uuid4().hex)["task_id"]
    finally:
        catalog.close()
    native = str(uuid4())
    root, parent = _open_root(store, ctx, uuid4().hex, native)
    _bind(store, ctx, parent)
    key = uuid4().hex
    args = {"agent_run_id": parent["agent_run_id"], "task_id": task,
            "strategy": strategy_payload(), "idempotency_key": key}

    def write(connection):
        draft = main.research_store.create_artifact({
            "task_id": task, "kind": "strategy_draft", "trace_id": ctx["x-byq-trace-id"],
            "content": main.strategy_draft_content(main.prepare_strategy(args["strategy"])),
            "lineage": [], "idempotency_key": key,
        }, _connection=connection)
        if draft["status"] == "draft":
            draft = main.research_store.transition("artifact", draft["artifact_id"], "validated",
                "validate-" + key, _connection=connection)
        return {"artifact": draft, "validation": {"success": True}}

    if replay:
        write(None)
    proof = {"schema_version": "byq-acp-domain-call-observe.v1", "mcp_request_id": uuid4().hex,
             "root_run_id": root, "runtime_boot_id": boot, "action": "byq_strategy_validate",
             "native_agent_session_id": native, "arguments": args}
    receipt = store.observe_acp_domain_call(proof, trusted_scope=_scope(ctx, root))
    claim = store.claim_domain_call("byq_strategy_validate", args,
        trusted_owner=ctx["x-byq-owner-principal"], trusted_workspace=ctx["x-byq-workspace-id"],
        trusted_session_id=ctx["x-byq-session-id"], trusted_trace_id=ctx["x-byq-trace-id"],
        trusted_generation=ctx["x-byq-dsh-run-id"], trusted_root=root, trusted_boot_id=boot,
        trusted_acp_observation_id=receipt["mcp_request_id"])
    assert store.execute_domain_call(claim, write)["state"] == "succeeded"
    child = _child(store, ctx, root, native, uuid4().hex)
    _bind(store, ctx, child)
    with store._transaction() as connection:
        read = (connection, child["agent_run_id"], boot, "byq_research_get",
                {"entity_type": "research_task", "entity_id": task})
        if replay:
            with pytest.raises(AgentUnauthorized):
                require_task(*read)
        else:
            require_task(*read)
        with pytest.raises(AgentUnauthorized):
            require_task(connection, child["agent_run_id"], boot, "byq_strategy_validate",
                         {**args, "agent_run_id": child["agent_run_id"]})


def test_ml_native_root_can_only_request_exact_conversation_training_approval():
    from app import main
    from app.db import execute

    store = main.agent_store
    ctx = _context("ml-grant-" + uuid4().hex[:8])
    boot = store.rotate_runtime_authority(uuid4().hex)["boot_id"]
    ctx["x-byq-runtime-boot-id"] = boot
    catalog = ConversationCatalogStore()
    try:
        task = _create_task(ctx, catalog, main.research_store, uuid4().hex)["task_id"]
    finally:
        catalog.close()
    root, parent = _open_root(store, ctx, uuid4().hex, str(uuid4()), role_id="ml_researcher")
    _bind(store, ctx, parent)
    watch = "mlwatch_" + uuid4().hex
    args = {"run_id": parent["agent_run_id"], "action": "byq_ml_training_create",
            "resource_type": "ml_training_submission", "resource_id": watch,
            "reason": "Exact synthetic submission", "idempotency_key": uuid4().hex}
    request = "byq_agent_approval_request"
    with pytest.raises(AgentForbidden):
        _observe_tool(store, ctx, parent, request, args)
    prepared = {"task_id":task, "ml_strategy_artifact_id":"artifact_"+uuid4().hex,
                "stock_pool_snapshot_id":"snapshot_"+uuid4().hex}
    def prepare(watch_id, key, identity):
        ingress = _observe_tool(store, ctx, parent, "byq_ml_training_create",
            {**identity, "prepare_only":True, "idempotency_key":key})
        with store._transaction() as connection:
            execute(connection, """INSERT INTO ml_training_receipt_watches
                (watch_id,workspace_id,owner_principal,idempotency_key,request_hash,identity_json,state)
                VALUES (:watch,:workspace,:owner,:key,:hash,CAST(:identity AS jsonb),'prepared')""",
                {"watch":watch_id, "workspace":ctx["x-byq-workspace-id"], "owner":ctx["x-byq-owner-principal"],
                 "key":key, "hash":"1"*64, "identity":json.dumps(identity)})
        _settle_tool(store,ctx,parent,ingress)
    training_key = uuid4().hex
    prepare(watch,training_key,prepared)
    for change in ({"action":"byq_ml_training_cancel"}, {"run_id":root},
                   {"resource_type":"artifact"}, {"resource_id":"mlwatch_"+uuid4().hex}):
        with pytest.raises(AgentForbidden):
            _observe_tool(store, ctx, parent, request, {**args, **change})
    with pytest.raises(AgentForbidden):
        _observe_tool(store, ctx, parent, "byq_agent_approval_decide", {})
    assert _observe_tool(store, ctx, parent, request, args)["mcp_request_id"]
    with pytest.raises(AgentForbidden):
        _observe_tool(store, ctx, parent, request, {**args, "idempotency_key":uuid4().hex})
    assert _observe_tool(store, ctx, parent, request, args)["mcp_request_id"]
    approval = store.create_approval(args, trusted_owner=ctx["x-byq-owner-principal"],
        trusted_actor=ctx["x-byq-actor-principal"], trusted_session_id=ctx["x-byq-session-id"],
        trusted_dsh_run_id=ctx["x-byq-dsh-run-id"], trusted_boot_id=boot)
    assert approval["status"] == "pending"
    assert _observe_tool(store, ctx, parent, "byq_agent_approval_get",
                         {"approval_id":approval["approval_id"]})["mcp_request_id"]

    other = "mlwatch_"+uuid4().hex
    sibling = main.research_store.create_task({"owner_principal":ctx["x-byq-owner-principal"],
        "title":"Unrelated task","objective":"Scope test","trace_id":ctx["x-byq-trace-id"],
        "idempotency_key":uuid4().hex},trusted_context={k[6:].replace("-","_"):v for k,v in ctx.items()})
    prepare(other, uuid4().hex, {**prepared,"task_id":sibling["task_id"]})
    with pytest.raises(AgentForbidden):
        _observe_tool(store,ctx,parent,request,{**args,"resource_id":other})

    from app.acp_task_access import require_training_approval_scope
    from app.db import fetch_one
    with store._transaction() as connection:
        run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:id", {"id": parent["agent_run_id"]})
        other_run = {**run, "root_run_id":uuid4().hex, "run_id":"agent_run_"+uuid4().hex}
        query = {"approval_id":approval["approval_id"]}
        execute_args = {**prepared,"agent_approval_id":approval["approval_id"],"idempotency_key":training_key}
        with pytest.raises(AgentForbidden):
            require_training_approval_scope(connection, other_run, "byq_agent_approval_get", query)
        with pytest.raises(AgentForbidden):
            require_training_approval_scope(connection, run, "byq_ml_training_create", execute_args)
        cid = fetch_one(connection, "SELECT conversation_id FROM research_tasks WHERE task_id=:id",
                        {"id": task})["conversation_id"]
        execute(connection, """UPDATE agent_approvals SET status='approved',execution_outcome='authorized',
            continuation_status='queued',continuation_attempt=0 WHERE approval_id=:id""",
            {"id":approval["approval_id"]})
    context = {k[6:].replace("-", "_"):v for k,v in ctx.items()}
    def pending(**overrides):
        return store.pending_training_receipts(cid, trusted_context={**context, **overrides})
    assert pending() == [{"approval_id": approval["approval_id"], "continuation_attempt": 0}]
    assert not store.pending_training_receipts(cid, trusted_context=context,
                                               approval_id="agent_approval_" + uuid4().hex)
    scope = {**context, "conversation_id": cid, "approval_id": approval["approval_id"]}
    def forbidden_submit(*_):
        pytest.fail("unexpected training submission")

    with pytest.raises(AgentForbidden):
        store.dispatch_approved_training(scope, forbidden_submit, main.user_policy_store)
    # Simulate an existing task assignment and test the ordering with a
    # separate connection attempting withdrawal during business acceptance.
    from sqlalchemy.exc import OperationalError
    from app.db import create_db_engine
    params = {"id": approval["approval_id"], "run": parent["agent_run_id"], "task": task, "boot": boot}
    with store._transaction() as connection:
        execute(connection, "UPDATE agent_approvals SET decision_by=owner_principal WHERE approval_id=:id", params)
        execute(connection, """INSERT INTO agent_acp_task_assignments
            (owner_principal,workspace_id,run_id,task_id,role_id,role_version,resource,assigned_boot)
            SELECT owner_principal,workspace_id,run_id,:task,role_id,role_version,'[]',:boot
            FROM agent_runs WHERE run_id=:run""", params)

    engine = create_db_engine()
    class StopBeforeCommit(Exception):
        pass

    def inspect_locks(payload, trusted):
        assert payload["idempotency_key"] == training_key and payload["task_id"] == task
        with pytest.raises(OperationalError) as error, engine.begin() as second:
            execute(second, "SELECT run_id FROM agent_acp_task_assignments WHERE run_id=:run FOR UPDATE NOWAIT", params)
        assert error.value.orig.sqlstate == "55P03"
        raise StopBeforeCommit()

    try:
        with pytest.raises(StopBeforeCommit):
            store.dispatch_approved_training(scope, inspect_locks, main.user_policy_store)
    finally:
        engine.dispose()
    with store._transaction() as connection:
        execute(connection, "UPDATE agent_acp_task_assignments SET withdrawn_at=now() WHERE run_id=:run", params)
    with pytest.raises(AgentForbidden):
        store.dispatch_approved_training(scope, forbidden_submit, main.user_policy_store)
    with store._transaction() as connection:
        execute(connection, "DELETE FROM agent_acp_task_assignments WHERE run_id=:run", params)
    claim = store.set_continuation_status(approval["approval_id"],"submitting",
                                          trusted_owner=context["owner_principal"])
    assert claim["continuation_changed"] and claim["continuation_attempt"] == 1
    assert pending() == [{"approval_id": approval["approval_id"], "continuation_attempt": 1}]
    for field in ("workspace_id", "owner_principal", "trace_id", "session_id"):
        assert not pending(**{field:uuid4().hex})
    def mark(status, attempt, root=None):
        return store.set_continuation_status(approval["approval_id"],status,
            trusted_owner=context["owner_principal"],expected_attempt=attempt,continuation_root_id=root)
    assert mark("outcome_unknown",1)["continuation_changed"]
    assert store.dispatch_approved_training(scope, forbidden_submit, main.user_policy_store) == {"state": "uncertain"}
    assert pending()
    assert not mark("submitted",2,uuid4().hex)["continuation_changed"]
    assert mark("submitted",1,other_run["root_run_id"])["continuation_changed"]
    assert not pending()
    assert not mark("submitted",1,uuid4().hex)["continuation_changed"]
    with store._transaction() as connection:
        require_training_approval_scope(connection, other_run, "byq_agent_approval_get", query)
        require_training_approval_scope(connection, other_run, "byq_ml_training_create", execute_args)
        with pytest.raises(AgentForbidden):
            require_training_approval_scope(connection, run, "byq_ml_training_create", execute_args)
        with pytest.raises(AgentForbidden):
            require_training_approval_scope(connection, other_run, "byq_ml_training_create",
                                            {**execute_args,"task_id":sibling["task_id"]})


@pytest.mark.parametrize("tool_name,query", [
    ("byq_market_data_capabilities", None), ("byq_market_session_context", None),
    ("byq_market_data_capabilities", {"catalog": {"dataset": "funds"}}),
])
@pytest.mark.parametrize("outcome", ["success", "failed"])
def test_acp_market_metadata_requires_one_exact_prior_authorization_and_callback_audit(tool_name, query, outcome):
    ctx = _context(f"market-read-{tool_name.removeprefix('byq_market_')}")
    store = AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        native = str(uuid4())
        root, identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", native)
        _bind(store, ctx, identity)
        trusted_scope = _scope(ctx, root)
        trusted_identity = {key: identity[key] for key in (
            "root_run_id", "runtime_boot_id", "native_root_session_id",
            "native_agent_session_id", "native_parent_session_id", "origin", "depth")}

        denied_read = _observe_tool(store, ctx, identity, tool_name, {})
        with pytest.raises(AgentForbidden, match="immediately preceding exact authorization"):
            store.require_acp_market_read_authorization(mcp_request_id=denied_read["mcp_request_id"],
                trusted_scope=trusted_scope, trusted_identity=trusted_identity, tool_name=tool_name)
        with pytest.raises(AgentForbidden):
            store.record_acp_market_read_audit({"schema_version": "byq-acp-market-read-audit.v1",
                "mcp_request_id": denied_read["mcp_request_id"], "outcome": "success"},
                trusted_scope=trusted_scope, trusted_identity=trusted_identity)
        _settle_tool(store, ctx, identity, denied_read)

        authorization_args = {"run_id": identity["agent_run_id"], "action": tool_name,
            "resource_type": "market_data", "resource_id": "catalog"}
        authorization_ingress = _observe_tool(store, ctx, identity, "byq_agent_authorize", authorization_args)
        result = _authorize_tool(store, ctx, identity, authorization_ingress, authorization_args)
        assert result["authorization"]["decision"] == "allowed"
        _settle_tool(store, ctx, identity, authorization_ingress)

        read = _observe_tool(store, ctx, identity, tool_name, query or {})
        if query:
            for substitute in (None, {"catalog": {"dataset": "stocks"}}):
                with pytest.raises(AgentForbidden, match="catalog arguments"):
                    store.require_acp_market_read_authorization(mcp_request_id=read["mcp_request_id"],
                        trusted_scope=trusted_scope, trusted_identity=trusted_identity,
                        tool_name=tool_name, catalog_arguments=substitute)
        accepted = store.require_acp_market_read_authorization(mcp_request_id=read["mcp_request_id"],
            trusted_scope=trusted_scope, trusted_identity=trusted_identity, tool_name=tool_name,
            catalog_arguments=query)
        assert accepted["agent_run_id"] == identity["agent_run_id"]
        audit_payload = {"schema_version": "byq-acp-market-read-audit.v1",
            "mcp_request_id": read["mcp_request_id"], "outcome": outcome}
        recorded = store.record_acp_market_read_audit(audit_payload,
            trusted_scope=trusted_scope, trusted_identity=trusted_identity)
        repeated = store.record_acp_market_read_audit(audit_payload,
            trusted_scope=trusted_scope, trusted_identity=trusted_identity)
        assert repeated == recorded
        audit_row = store._fetch_one("SELECT * FROM agent_audit WHERE audit_id=:id",
            {"id": recorded["audit_id"]})
        assert audit_row["action"] == tool_name and audit_row["outcome"] == outcome
        assert audit_row["resource_type"] == "market_data" and audit_row["resource_id"] == "catalog"
        assert audit_row["detail_json"]["acp_verified_read"]["mcp_request_id"] == read["mcp_request_id"]
        _settle_tool(store, ctx, identity, read)

        model_audit_args = {"run_id": identity["agent_run_id"], "action": tool_name,
            "outcome": outcome, "resource_type": "market_data", "resource_id": "catalog"}
        model_audit_ingress = _observe_tool(store, ctx, identity, "byq_agent_audit", model_audit_args)
        model_audit = store.record_acp_agent_audit(model_audit_args, trusted_scope=trusted_scope,
            trusted_identity=trusted_identity, mcp_request_id=model_audit_ingress["mcp_request_id"])
        assert model_audit["status"] == "ok"
        assert model_audit["audit"]["audit_id"] == recorded["audit_id"]
        _settle_tool(store, ctx, identity, model_audit_ingress)

        replay = _observe_tool(store, ctx, identity, tool_name, {})
        with pytest.raises(AgentForbidden, match="immediately preceding exact authorization"):
            store.require_acp_market_read_authorization(mcp_request_id=replay["mcp_request_id"],
                trusted_scope=trusted_scope, trusted_identity=trusted_identity, tool_name=tool_name)
        _settle_tool(store, ctx, identity, replay)

        forged_args = {"run_id": identity["agent_run_id"], "action": tool_name,
            "outcome": "success", "resource_type": "market_data", "resource_id": "catalog"}
        forged_ingress = _observe_tool(store, ctx, identity, "byq_agent_audit", forged_args)
        with pytest.raises(AgentForbidden, match="exact MCP callback"):
            store.record_acp_agent_audit(forged_args, trusted_scope=trusted_scope,
                trusted_identity=trusted_identity, mcp_request_id=forged_ingress["mcp_request_id"])
        assert store._fetch_one("""SELECT count(*) AS n FROM agent_audit
            WHERE run_id=:run AND action=:action AND outcome='authorized'""",
            {"run": identity["agent_run_id"], "action": tool_name})["n"] == 1
        assert store._fetch_one("""SELECT count(*) AS n FROM agent_audit
            WHERE run_id=:run AND action=:action AND outcome IN ('success','failed','unknown')""",
            {"run": identity["agent_run_id"], "action": tool_name})["n"] == 1
        _settle_tool(store, ctx, identity, forged_ingress, "settled")
    finally:
        store.close()


def test_fund_exact_authorization_target():
    tool_name = "byq_market_fund_research"
    ctx = _context(f"market-read-{tool_name.removeprefix('byq_market_')}")
    store = AgentResearchStore()
    try:
        authority = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = authority["boot_id"]
        native = str(uuid4())
        root, identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", native)
        _bind(store, ctx, identity)
        trusted_scope = _scope(ctx, root)
        trusted_identity = {key: identity[key] for key in (
            "root_run_id", "runtime_boot_id", "native_root_session_id",
            "native_agent_session_id", "native_parent_session_id", "origin", "depth")}

        authorization_args = {"run_id": identity["agent_run_id"], "action": tool_name,
            "resource_type": "market_data", "resource_id": "512480.SH"}
        authorization_ingress = _observe_tool(store, ctx, identity, "byq_agent_authorize", authorization_args)
        result = _authorize_tool(store, ctx, identity, authorization_ingress, authorization_args)
        assert result["authorization"]["decision"] == "allowed"
        _settle_tool(store, ctx, identity, authorization_ingress)

        read = _observe_tool(store, ctx, identity, tool_name, {"symbol": "512480.SH"})
        for symbol in (None, "015915.OF", "512480.SZ"):
            with pytest.raises(AgentForbidden):
                store.require_acp_market_read_authorization(mcp_request_id=read["mcp_request_id"],
                    trusted_scope=trusted_scope, trusted_identity=trusted_identity, tool_name=tool_name, fund_symbol=symbol)
        accepted = store.require_acp_market_read_authorization(mcp_request_id=read["mcp_request_id"],
            trusted_scope=trusted_scope, trusted_identity=trusted_identity, tool_name=tool_name, fund_symbol="512480.SH")
        assert accepted["agent_run_id"] == identity["agent_run_id"]
    finally:
        store.close()


@pytest.mark.parametrize("tool_name,arguments,resource_id,outcome", [
    ("byq_market_series", {"symbol": "000300.SH", "endpoint": "index_daily"}, "000300.SH", "success"),
    ("byq_market_index_daily", {"symbols": ["000905.SH", "000300.SH"]}, "000300.SH,000905.SH", "success"),
    ("byq_market_fund_research", {"symbol": "512480.SH"}, "512480.SH", "failed"),
    ("byq_market_macro_releases", {"as_of_date": "2025-02-14"}, "CN_MACRO", "success"),
    ("byq_market_industry_comparison", {"start_date": "2024-01-02"}, "SW2021", "failed"),
    ("byq_data_demand_create", {"purpose": "research", "scope_kind": "capability",
        "symbols": ["场内股票型"], "idempotency_key": "private-precise-source-id"}, "场内股票型", "unknown"),
    ("byq_data_demand_create", {"purpose": "research", "scope_kind": "capability", "capability_id": "fund_nav_research",
        "symbols": ["015915.OF"], "start_date": "2025-01-02", "end_date": "2025-02-28",
        "idempotency_key": "private-refused-demand-key"}, "015915.OF", "failed"),
])
def test_managed_acp_research_audits_exact_original_ingress_only(tool_name, arguments, resource_id, outcome):
    ctx = _context("managed-research-audit")
    store = AgentResearchStore()
    try:
        ctx["x-byq-runtime-boot-id"] = store.rotate_runtime_authority(uuid4().hex)["boot_id"]
        root, binding = _open_root(store, ctx, uuid4().hex, str(uuid4()))
        _bind(store, ctx, binding)
        scope = _scope(ctx, root)
        identity = {key: value for key, value in binding.items() if key not in {"agent_run_id", "parent_run_id"}}
        authorization_args = {"run_id": binding["agent_run_id"], "action": tool_name,
            "resource_type": "market_data", "resource_id": resource_id}
        authorization = _observe_tool(store, ctx, binding, "byq_agent_authorize", authorization_args)
        assert _authorize_tool(store, ctx, binding, authorization, authorization_args)["authorization"]["decision"] == "allowed"
        _settle_tool(store, ctx, binding, authorization)
        read = _observe_tool(store, ctx, binding, tool_name, arguments)
        if arguments.get("capability_id") == "fund_nav_research":
            from app.fund_demand_refusal import record_fund_demand_refusal

            refusal = record_fund_demand_refusal(store, payload=arguments, trusted_scope=scope,
                trusted_identity=identity, observation_id=read["mcp_request_id"],
                assessment={"state": "fund_too_many_sessions", "max_sessions": 40, "verified_sessions": 41})
            assert refusal["outcome"] == "rejected_before_submit"
        payload = {"schema_version": "byq-acp-managed-research-audit.v1", "mcp_request_id": read["mcp_request_id"],
            "outcome": outcome, "arguments": arguments, "authorization_request_id": authorization["mcp_request_id"]}

        def audit(data=payload, trusted_scope=scope, trusted_identity=identity):
            return store.record_acp_market_read_audit(data, trusted_scope=trusted_scope, trusted_identity=trusted_identity)

        with pytest.raises(AgentForbidden, match="exact authorization request and resource"):
            audit({**payload, "authorization_request_id": uuid4().hex})
        with pytest.raises(AgentForbidden, match="arguments do not match observed ingress"):
            audit({**payload, "arguments": {**arguments, "extra": "substitute"}})
        with pytest.raises(AgentUnauthorized, match="exact Backend root scope"):
            audit(trusted_scope={**scope, "session": uuid4().hex})
        with pytest.raises(AgentForbidden, match="ordinary root AgentRun"):
            audit(trusted_identity={**identity, "origin": "subagent", "depth": 1,
                "native_agent_session_id": str(uuid4()), "native_parent_session_id": identity["native_root_session_id"]})
        with pytest.raises(ValueError, match="exact ACP market read audit request"):
            audit({**payload, "resource_id": resource_id})
        with pytest.raises((AgentForbidden, ValueError)):
            audit({"schema_version": "byq-acp-market-read-audit.v1",
                "mcp_request_id": read["mcp_request_id"], "outcome": outcome})
        if arguments.get("capability_id") == "fund_nav_research":
            with pytest.raises(AgentConflict, match="durable demand refusal"):
                audit({**payload, "outcome": "success"})

        recorded = audit()
        assert recorded == {"status": "ok", "action": tool_name, "mcp_request_id": read["mcp_request_id"],
            "audit_id": recorded["audit_id"]}
        assert audit() == recorded
        changed_outcome = "unknown" if outcome == "failed" else "failed"
        with pytest.raises(AgentConflict, match="conflicts with exact outcome"):
            audit({**payload, "outcome": changed_outcome})
        stored = store._fetch_one("SELECT * FROM agent_audit WHERE audit_id=:audit", {"audit": recorded["audit_id"]})
        assert stored["outcome"] == outcome
        assert (stored["resource_type"], stored["resource_id"]) == ("market_data", resource_id)
        assert stored["detail_json"] == {"acp_verified_read": {"mcp_request_id": read["mcp_request_id"],
            "event_sha256": read["event_sha256"], "sequence": read["sequence"], "root_run_id": root,
            "runtime_boot_id": identity["runtime_boot_id"], "agent_run_id": binding["agent_run_id"],
            "authorize_request_id": authorization["mcp_request_id"], "arguments_sha256": _test_acp_sha256(arguments)}}
        _settle_tool(store, ctx, binding, read, "unknown" if outcome == "unknown" else "settled")
        with pytest.raises(AgentConflict, match="already been dispatched"):
            audit()
        if tool_name == "byq_data_demand_create":
            fence = "unresolved ACP data demand" if outcome == "unknown" else "already consumed this key"
            with pytest.raises(AgentConflict, match=fence):
                _observe_tool(store, ctx, binding, tool_name, arguments)
        else:
            second_read = _observe_tool(store, ctx, binding, tool_name, arguments)
            with pytest.raises(AgentForbidden, match="immediately preceding exact authorization"):
                audit({**payload, "mcp_request_id": second_read["mcp_request_id"]})
    finally:
        store.close()


@pytest.mark.parametrize("tool_name,arguments,error", [
    ("byq_market_daily", {"symbols": ["600000.SH"]}, "unsupported managed ACP research"),
    ("byq_market_session_context", {}, "unsupported managed ACP research"),
    ("byq_data_demand_create", {"purpose": "research", "scope_kind": "conversation_research", "symbols": ["600000.SH"]},
        "requires research capability scope"),
])
def test_managed_acp_research_audit_rejects_other_actions_and_demand_scopes(tool_name, arguments, error):
    ctx = _context("managed-research-scope")
    store = AgentResearchStore()
    try:
        ctx["x-byq-runtime-boot-id"] = store.rotate_runtime_authority(uuid4().hex)["boot_id"]
        root, binding = _open_root(store, ctx, uuid4().hex, str(uuid4()))
        _bind(store, ctx, binding)
        identity = {key: value for key, value in binding.items() if key not in {"agent_run_id", "parent_run_id"}}
        read = _observe_tool(store, ctx, binding, tool_name, arguments)
        with pytest.raises(AgentForbidden, match=error):
            store.record_acp_market_read_audit({"schema_version": "byq-acp-managed-research-audit.v1",
                "mcp_request_id": read["mcp_request_id"], "outcome": "success", "arguments": arguments,
                "authorization_request_id": uuid4().hex}, trusted_scope=_scope(ctx, root), trusted_identity=identity)
    finally:
        store.close()


def test_managed_acp_demand_fences_new_requests_while_same_root_demand_is_unresolved():
    ctx = _context("managed-demand-fence")
    store = AgentResearchStore()
    try:
        ctx["x-byq-runtime-boot-id"] = store.rotate_runtime_authority(uuid4().hex)["boot_id"]
        _, binding = _open_root(store, ctx, uuid4().hex, str(uuid4()))
        _bind(store, ctx, binding)
        tool = "byq_data_demand_create"
        args = {"purpose": "research", "scope_kind": "capability", "capability_id": "index_daily",
            "symbols": ["000300.SH"], "start_date": "2025-01-02", "end_date": "2025-01-03",
            "idempotency_key": "first-scope"}
        new_scope = {**args, "symbols": ["000905.SH"], "idempotency_key": "separate-scope"}
        aborted = _abort_tool(store, ctx, binding, tool, args)
        assert aborted["outcome"] == "aborted_before_dispatch"
        first = _observe_tool(store, ctx, binding, tool, args)
        observed = store._fetch_one("""SELECT research_demand_key_sha256 FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:id""", {"id": first["mcp_request_id"]})
        assert observed["research_demand_key_sha256"] == _test_acp_sha256({"idempotency_key": args["idempotency_key"]})
        assert _observe_tool(store, ctx, binding, tool, args, request_id=first["mcp_request_id"]) == first
        for new_args in (args, new_scope):
            with pytest.raises(AgentConflict, match="unresolved ACP data demand"):
                _observe_tool(store, ctx, binding, tool, new_args)
        _settle_tool(store, ctx, binding, first)
        for reused_key in (args, {**new_scope, "idempotency_key": args["idempotency_key"]}):
            with pytest.raises(AgentConflict, match="already consumed this key"):
                _observe_tool(store, ctx, binding, tool, reused_key)
        second = _observe_tool(store, ctx, binding, tool, new_scope)
        _settle_tool(store, ctx, binding, second, "unknown")
        for new_args in (new_scope, args):
            with pytest.raises(AgentConflict, match="unresolved ACP data demand"):
                _observe_tool(store, ctx, binding, tool, new_args)

        other_ctx = _context("managed-demand-other-root")
        other_ctx["x-byq-runtime-boot-id"] = ctx["x-byq-runtime-boot-id"]
        _, other_binding = _open_root(store, other_ctx, uuid4().hex, str(uuid4()))
        _bind(store, other_ctx, other_binding)
        independent = _observe_tool(store, other_ctx, other_binding, tool, args)
        assert independent["sequence"] == 1
        _settle_tool(store, other_ctx, other_binding, independent)
    finally:
        store.close()
