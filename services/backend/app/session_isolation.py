"""Private, authenticated handoff of a retired, side-effect-free Product root."""
from __future__ import annotations

import hashlib
import hmac
import os
import re

from packages.contracts.acp_product_slot import canonical_product_json, validate_product_scope
from packages.contracts.agent_run_lifecycle import registration_fingerprint

from .agent_research import AgentConflict, AgentUnauthorized, _require_local_validation_root_unfenced
from .db import execute, fetch_one, transaction
from .domain_call_admission import _acp_binding_fields, acp_binding_sha256


def _require(ok):
    if not ok:
        raise AgentConflict("session isolation requires reconciliation")


def _digest(value):
    return hashlib.sha256(canonical_product_json(value)).hexdigest()


def _hex(value):
    return isinstance(value, str) and bool(re.fullmatch("[a-f0-9]{64}", value))


def _authenticate(envelope, stage, workspace, owner, boot):
    key = os.environ.get("BYQ_SESSION_ISOLATION_KEY")
    if not _hex(key) or not isinstance(envelope, dict) or set(envelope) != {"payload", "mac"}:
        raise AgentUnauthorized("session isolation attestation required")
    body = envelope["payload"]
    raw = canonical_product_json(body)
    if (not isinstance(body, dict) or len(raw) > 8192 or not _hex(envelope["mac"])
            or not hmac.compare_digest(hmac.new(bytes.fromhex(key), raw, "sha256").hexdigest(),
                                       envelope["mac"])):
        raise AgentUnauthorized("invalid session isolation attestation")
    _require(stage in ("prepare", "finalize") and body.get("stage") == stage)
    if stage == "finalize":
        _require(set(body) == {"stage", "proof", "operation_id", "snapshot_sha256", "ack_sha256"})
    proof = body if stage == "prepare" else body["proof"]
    _require(isinstance(proof, dict) and set(proof) == {
        "stage", "scope", "previous_authority_epoch", "boot_id", "session_id",
        "binding_sha256", "cleanup_sha256", "runner_instance_id", "native_session_id"})
    scope = validate_product_scope(proof["scope"])
    _require(proof["stage"] == "prepare" and scope["workspace_id"] == workspace
             and scope["owner_principal"] == owner and boot == proof["boot_id"]
             and boot != scope["runtime_boot_id"]
             and type(proof["previous_authority_epoch"]) is int and proof["previous_authority_epoch"] > 0
             and isinstance(proof["session_id"], str) and proof["session_id"]
             and proof["session_id"] != scope["session_id"]
             and all(_hex(proof[k]) for k in ("binding_sha256", "cleanup_sha256", "runner_instance_id")))
    return proof, body


def _snapshot(store, c, proof):
    s = proof["scope"]
    root = s["root_run_id"]
    args = {"root": root, "workspace": s["workspace_id"], "session": s["session_id"]}
    turn = fetch_one(c, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root FOR UPDATE", args)
    conv = fetch_one(c, """SELECT * FROM product_conversations
        WHERE runtime_session_id=:session FOR UPDATE""", args)
    runs = execute(c, "SELECT * FROM agent_runs WHERE root_run_id=:root FOR UPDATE", args)
    regs = execute(c, "SELECT * FROM agent_runtime_registrations WHERE root_run_id=:root FOR UPDATE", args)
    native = execute(c, """SELECT * FROM agent_acp_native_agent_registrations
        WHERE root_run_id=:root FOR UPDATE""", args)
    _require(turn and conv and len(runs) == len(regs) == len(native) == 1)
    run, bound = runs[0], native[0]
    for row in (turn, run, bound):
        _require(all(row[k] == s[k] for k in (
            "root_run_id", "workspace_id", "session_id", "owner_principal", "trace_id")))
    for row in (turn, run):
        _require(row["authority_status"] == "authority_revoked_unconfirmed" and row["status"] == "active"
                 and row["authority_boot_id"] == s["runtime_boot_id"])
    _require(turn["terminal_sequence"] is None and turn["terminal_event_sha256"] is None
             and turn["previous_authority_boot_id"] is None and run["parent_run_id"] is None
             and run["dsh_run_id"] == s["generation_id"] and run["role_id"] == "quant_orchestrator"
             and conv["status"] == "active" and conv["trace_id"] == s["trace_id"]
             and conv["workspace_id"] == s["workspace_id"] and conv["owner_principal"] == s["owner_principal"])
    fingerprint = registration_fingerprint(s["owner_principal"], s["workspace_id"], run["actor_principal"],
                                           s["trace_id"], s["session_id"], s["generation_id"], run["idempotency_key"])
    _require(regs[0]["registration_fingerprint"] == run["runtime_registration_fingerprint"] == fingerprint)
    store._lifecycle_lock(c, "registration:" + fingerprint)
    identity = dict(root_run_id=root, runtime_boot_id=s["runtime_boot_id"],
                    native_agent_session_id=proof["native_session_id"], native_root_session_id=proof["native_session_id"],
                    native_parent_session_id=None, origin="root", depth=0)
    context = dict(owner=s["owner_principal"], workspace=s["workspace_id"], actor=run["actor_principal"],
                   session=s["session_id"], trace=s["trace_id"], generation=s["generation_id"])
    expected = _acp_binding_fields(identity, context, agent_run_id=run["run_id"], parent_run_id=None)
    _require(all(bound[k] == v for k, v in identity.items()) and bound["agent_run_id"] == run["run_id"]
             and bound["parent_run_id"] is None and bound["dsh_run_id"] == s["generation_id"]
             and bound["actor_principal"] == run["actor_principal"] and bound["status"] == "bound"
             and bound["receipt_json"] == {
                 "schema_version": "byq-acp-agent-bind-receipt.v1", "root_run_id": root,
                 "runtime_boot_id": s["runtime_boot_id"], "native_agent_session_id": proof["native_session_id"],
                 "native_parent_session_id": None, "agent_run_id": run["run_id"], "parent_run_id": None,
                 "origin": "root", "depth": 0, "status": "bound", "binding_sha256": acp_binding_sha256(expected)})
    # No general business write or implicit repair is safe in this first slice.
    for table in ("agent_acp_domain_call_observations", "agent_domain_call_evidence",
                  "agent_domain_call_claims", "agent_domain_correction_buckets", "research_judgment_acp_roots"):
        _require(not fetch_one(c, f"SELECT 1 FROM {table} WHERE root_run_id=:root LIMIT 1 FOR UPDATE", args))
    _require(not fetch_one(c, """SELECT 1 FROM research_data_continuations
        WHERE source_root_id=:root OR dispatch_root_id=:root OR
          (workspace_id=:workspace AND session_id=:session AND status IN ('waiting','dispatching','bound'))
        LIMIT 1 FOR UPDATE""", args))
    _require(not fetch_one(c, """SELECT 1 FROM data_demands WHERE workspace_id=:workspace
        AND session_id=:session LIMIT 1 FOR UPDATE""", args))
    tools = execute(c, """SELECT * FROM agent_acp_tool_ingress_observations
        WHERE root_run_id=:root ORDER BY sequence FOR UPDATE""", args)
    refusals = {}
    if tools:
        _require(all(t["tool_name"] == "byq_data_demand_create"
                     and all(t[k] == v for k, v in identity.items())
                     and t["agent_run_id"] == run["run_id"]
                     and t["actor_principal"] == run["actor_principal"]
                     and t["dsh_run_id"] == s["generation_id"]
                     and all(t[k] == s[k] for k in ("workspace_id", "session_id", "owner_principal", "trace_id"))
                     for t in tools))
        from .fund_demand_refusal import verify_fund_demand_refusals
        refusals = verify_fund_demand_refusals(c, root)
        _require(refusals["count"] == len(tools))
    terminal = store._acp_terminal_evidence_snapshot(c, root)
    _require(terminal["terminal_unknown_claim_count"] == 0)
    # The isolated flag changes at prepare; no other conversation field may drift.
    conv.pop("execution_state", None)
    messages = execute(c, """SELECT * FROM product_conversation_messages
        WHERE conversation_id=:id ORDER BY sequence FOR SHARE""", {"id": conv["conversation_id"]})
    return _digest([turn, run, regs, native, tools, refusals, terminal, conv, messages]), terminal, conv["conversation_id"]


def isolate(store, *, workspace, owner, boot, stage, envelope):
    proof, body = _authenticate(envelope, stage, workspace, owner, boot)
    scope = proof["scope"]
    root = scope["root_run_id"]
    operation = _digest({k: v for k, v in proof.items() if k not in ("boot_id", "session_id")})
    with transaction(store.runtime_authority_guard_engine) as gate:
        store._lifecycle_lock(gate, "runtime-authority:agent-writers")
        with store._transaction() as c:
            store._lifecycle_lock(c, "runtime-authority:current")
            store._require_current_runtime_boot(c, boot, required=True)
            store._require_lifecycle_workspace(c, owner, workspace)
            store._lifecycle_lock(c, "root:" + root)
            prior = fetch_one(c, """SELECT epoch,receipt_json FROM agent_runtime_authority_boot_receipts
                WHERE boot_id=:old FOR SHARE""", {"old": scope["runtime_boot_id"]})
            _require(prior and prior["epoch"] == proof["previous_authority_epoch"]
                     and prior["receipt_json"]["boot_id"] == scope["runtime_boot_id"]
                     and prior["receipt_json"]["authority_epoch"] == prior["epoch"]
                     and prior["epoch"] < store._current_authority_row(c)["epoch"])
            saved = fetch_one(c, """SELECT * FROM agent_session_isolations
                WHERE root_run_id=:root FOR UPDATE""", {"root": root})
            if saved:
                _require(saved["operation_id"] == operation)
                if stage == "finalize":
                    _require(body["operation_id"] == operation and body["snapshot_sha256"] == saved["snapshot_sha256"])
                    ack = _digest(dict(operation_id=operation, snapshot_sha256=saved["snapshot_sha256"],
                                       binding_sha256=proof["binding_sha256"], cleanup_sha256=proof["cleanup_sha256"]))
                    _require(ack == body["ack_sha256"])
                if saved["status"] == "isolated":
                    _require(stage == "prepare" or saved["ack_sha256"] == ack)
                    return {k: saved[k] for k in ("operation_id", "snapshot_sha256", "status")}
            else:
                _require(stage == "prepare")
                _require_local_validation_root_unfenced(c, root)
            _require(store._workspace_roots_allow_start(c, workspace, root))
            snapshot, terminal, conversation = _snapshot(store, c, proof)
            values = dict(root=root, op=operation, snapshot=snapshot, workspace=workspace,
                          session=scope["session_id"], conversation=conversation)
            if not saved:
                execute(c, """INSERT INTO agent_session_isolations
                    (root_run_id,workspace_id,session_id,operation_id,snapshot_sha256,status)
                    VALUES (:root,:workspace,:session,:op,:snapshot,'prepared')""", values)
                _require(fetch_one(c, """UPDATE product_conversations SET execution_state='isolated'
                    WHERE conversation_id=:conversation AND execution_state IS NULL RETURNING conversation_id""", values))
            else:
                _require(saved["snapshot_sha256"] == snapshot and saved["status"] == "prepared")
                _require(fetch_one(c, """SELECT 1 FROM product_conversations WHERE conversation_id=:conversation
                    AND execution_state='isolated'""", values))
            if stage == "finalize":
                values.update(terminal, ack=ack)
                _require(fetch_one(c, """UPDATE agent_runtime_turns SET status='interrupted',
                    authority_status='closed',updated_at=now(),
                    terminal_acp_ingress_sequence=:terminal_acp_ingress_sequence,
                    terminal_acp_ingress_sha256=:terminal_acp_ingress_sha256,
                    terminal_unknown_claim_count=:terminal_unknown_claim_count,
                    terminal_unknown_claims_sha256=:terminal_unknown_claims_sha256
                    WHERE root_run_id=:root AND authority_status='authority_revoked_unconfirmed'
                    AND status='active' RETURNING root_run_id""", values))
                _require(len(execute(c, """UPDATE agent_runs SET status='interrupted',authority_status='closed',
                    version=version+1,updated_at=now() WHERE root_run_id=:root AND status='active'
                    AND authority_status='authority_revoked_unconfirmed' RETURNING run_id""", values)) == 1)
                _require(fetch_one(c, """UPDATE agent_session_isolations SET status='isolated',
                    ack_sha256=:ack,closed_at=now() WHERE root_run_id=:root AND status='prepared'
                    RETURNING root_run_id""", values))
            return dict(operation_id=operation, snapshot_sha256=snapshot,
                        status="isolated" if stage == "finalize" else "prepared")
