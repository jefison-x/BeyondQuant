"""Durable, exact proof for a fund preparation rejected before submission."""
from __future__ import annotations

import json

from .db import execute, fetch_one
from .domain_call_admission import acp_binding_sha256
from .data_demand import _IDEMPOTENCY
from .fund_research import (
    FUND_RESEARCH_SYMBOLS, MAX_FUND_SESSIONS, fund_preparation_requirement,
)

_SCHEMA = "byq-fund-demand-pre-submit-refusal.v1"
_MARKER = "fund_demand_refusal_marker"
_FIELDS = (
    "mcp_request_id", "owner_principal", "workspace_id", "actor_principal", "session_id",
    "trace_id", "dsh_run_id", "root_run_id", "runtime_boot_id", "native_root_session_id",
    "native_agent_session_id", "native_parent_session_id", "origin", "depth", "agent_run_id",
    "tool_name", "arguments_sha256", "sequence", "event_sha256",
)


def _conflict(message):
    from .agent_research import AgentConflict
    raise AgentConflict(message)


def _base(row, requirement, verified_sessions, payload):
    return {
        "schema_version": _SCHEMA,
        **{key: row[key] for key in _FIELDS},
        "request": payload,
        "requirement_sha256": requirement["requirement_sha256"],
        "verified_sessions": verified_sessions,
        "max_sessions": MAX_FUND_SESSIONS,
        "reason": "fund_too_many_sessions",
        "outcome": "rejected_before_submit",
    }


def _validate_marker(row, marker):
    if not isinstance(marker, dict):
        _conflict("fund preparation refusal marker is missing")
    required = {*_FIELDS, "schema_version", "requirement_sha256", "verified_sessions",
                "max_sessions", "reason", "outcome", "receipt_sha256", "request"}
    if (set(marker) != required or marker["schema_version"] != _SCHEMA
            or row["tool_name"] != "byq_data_demand_create" or row["origin"] != "root"
            or row["depth"] != 0 or row["native_parent_session_id"] is not None
            or row["native_root_session_id"] != row["native_agent_session_id"]
            or not row["agent_run_id"] or any(marker[k] != row[k] for k in _FIELDS)
            or type(marker["verified_sessions"]) is not int
            or not MAX_FUND_SESSIONS < marker["verified_sessions"] <= 60
            or marker["max_sessions"] != MAX_FUND_SESSIONS
            or marker["reason"] != "fund_too_many_sessions"
            or marker["outcome"] != "rejected_before_submit"
            or not isinstance(marker["requirement_sha256"], str)
            or len(marker["requirement_sha256"]) != 64
            or marker["receipt_sha256"] != acp_binding_sha256(
                {k: v for k, v in marker.items() if k != "receipt_sha256"})):
        _conflict("fund preparation refusal marker does not match ingress")
    from .agent_research import _canonical_acp_arguments
    request = marker["request"]
    if (not isinstance(request, dict) or set(request) != {
            "scope_kind", "capability_id", "purpose", "idempotency_key", "symbols", "start_date", "end_date"}
            or not isinstance(request.get("idempotency_key"), str)
            or _IDEMPOTENCY.fullmatch(request["idempotency_key"]) is None
            or request.get("scope_kind") != "capability" or request.get("purpose") != "research"
            or request.get("capability_id") not in FUND_RESEARCH_SYMBOLS
            or request.get("symbols") != [FUND_RESEARCH_SYMBOLS[request["capability_id"]]]
            or _canonical_acp_arguments(request)[0] != row["arguments_sha256"]):
        _conflict("fund preparation request evidence changed")
    requirement = fund_preparation_requirement({
        "scope_kind": request["capability_id"], "start_date": request["start_date"],
        "end_date": request["end_date"]})
    if requirement["requirement_sha256"] != marker["requirement_sha256"]:
        _conflict("fund preparation requirement changed")
    event, receipt = _event_and_receipt(row)
    if acp_binding_sha256(event) != row["event_sha256"] or receipt != row["receipt_json"]:
        _conflict("fund preparation ingress evidence changed")
    return marker


def _event_and_receipt(row):
    from .domain_call_admission import DomainCallEvidenceMixin
    return DomainCallEvidenceMixin._acp_audit_ingress_event_and_receipt(row)


def record_fund_demand_refusal(store, *, payload, assessment, trusted_scope, trusted_identity, observation_id):
    """Called only on the Backend's pre-submit assessment rejection branch."""
    from .agent_research import AgentConflict, AgentUnauthorized, _canonical_acp_arguments
    if (not isinstance(observation_id, str) or len(observation_id) != 32
            or not all(c in "0123456789abcdef" for c in observation_id)):
        raise AgentUnauthorized("exact ACP observation required")
    identity = store._normalize_acp_agent_identity(trusted_identity)
    if (identity["root_run_id"] != trusted_scope["root"]
            or identity["runtime_boot_id"] != trusted_scope["boot_id"]
            or identity["origin"] != "root" or identity["depth"] != 0
            or identity["native_parent_session_id"] is not None
            or identity["native_agent_session_id"] != identity["native_root_session_id"]):
        raise AgentUnauthorized("exact root ACP identity required")
    kind = payload.get("capability_id") if payload.get("scope_kind") == "capability" else None
    if (kind not in FUND_RESEARCH_SYMBOLS or payload.get("symbols") != [FUND_RESEARCH_SYMBOLS[kind]]
            or set(payload) != {"scope_kind", "capability_id", "purpose", "idempotency_key",
                                 "symbols", "start_date", "end_date"}
            or payload["purpose"] != "research" or assessment.get("state") != "fund_too_many_sessions"
            or assessment.get("max_sessions") != MAX_FUND_SESSIONS
            or type(assessment.get("verified_sessions")) is not int
            or assessment["verified_sessions"] <= MAX_FUND_SESSIONS):
        raise AgentConflict("exact fund pre-submit rejection required")
    requirement = fund_preparation_requirement({"scope_kind": kind, "start_date": payload["start_date"],
                                                "end_date": payload["end_date"]})
    arguments_sha256, _ = _canonical_acp_arguments(payload)
    scope = trusted_scope
    with store._transaction() as connection:
        store._lifecycle_lock(connection, "runtime-authority:current")
        store._require_lifecycle_workspace(connection, scope["owner"], scope["workspace"])
        store._require_current_acp_boot(connection, identity["runtime_boot_id"])
        store._lifecycle_lock(connection, "acp-mcp-request:" + observation_id)
        store._lifecycle_lock(connection, "root:" + identity["root_run_id"])
        from .agent_research import _require_local_validation_root_unfenced
        _require_local_validation_root_unfenced(connection, identity["root_run_id"])
        store._require_judgment_tool_scope(connection, identity, scope, "byq_data_demand_create",
                                           payload, new_dispatch=False)
        root = fetch_one(connection, """SELECT * FROM agent_runtime_turns
            WHERE root_run_id=:root FOR SHARE""", {"root": identity["root_run_id"]})
        if (root is None or (root["owner_principal"], root["workspace_id"], root["session_id"],
                             root["trace_id"], root["authority_boot_id"], root["status"],
                             root["authority_status"]) !=
                (scope["owner"], scope["workspace"], scope["session"], scope["trace"],
                 identity["runtime_boot_id"], "active", "active")):
            raise AgentConflict("fund preparation root authority changed")
        run_id = store._acp_tool_ingress_agent_run(connection, identity, scope,
                                                   "byq_data_demand_create", bootstrap=False)
        row = fetch_one(connection, """SELECT * FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:id FOR UPDATE""", {"id": observation_id})
        expected = {
            "owner_principal": scope["owner"], "workspace_id": scope["workspace"],
            "actor_principal": scope["actor"], "session_id": scope["session"],
            "trace_id": scope["trace"], "dsh_run_id": scope["generation"],
            "root_run_id": identity["root_run_id"], "runtime_boot_id": identity["runtime_boot_id"],
            **{k: identity[k] for k in ("native_root_session_id", "native_agent_session_id",
                                      "native_parent_session_id", "origin", "depth")},
            "agent_run_id": run_id, "tool_name": "byq_data_demand_create",
            "arguments_sha256": arguments_sha256, "status": "pending", "settled_at": None,
        }
        if row is None or any(row.get(k) != v for k, v in expected.items()):
            raise AgentConflict("fund preparation ingress does not match exact request")
        # A reused key or alias may already identify a committed demand.
        # Such a request cannot be certified as a no-write rejection.
        _require_no_existing_demand(connection, scope["workspace"], payload["idempotency_key"])
        marker = row["settlement_json"]
        base = _base(row, requirement, assessment["verified_sessions"], payload)
        proof = {**base, "receipt_sha256": acp_binding_sha256(base)}
        _validate_marker(row, proof)
        if marker is not None:
            if marker != {_MARKER: proof}:
                raise AgentConflict("fund preparation refusal marker changed")
            return proof
        execute(connection, """UPDATE agent_acp_tool_ingress_observations
            SET settlement_json=CAST(:marker AS jsonb)
            WHERE mcp_request_id=:id AND status='pending' AND settlement_json IS NULL
              AND settled_at IS NULL""", {"id": observation_id, "marker": json.dumps({_MARKER: proof})})
        return proof


def _require_no_existing_demand(connection, workspace, key):
    existing = fetch_one(connection, """SELECT demand_id FROM data_demands
        WHERE workspace_id=:workspace AND (idempotency_key=:key
          OR jsonb_exists(conversation_submission_keys,:key)) LIMIT 1 FOR SHARE""",
        {"workspace": workspace, "key": key})
    if existing is not None:
        _conflict("fund preparation key already identifies a demand")


def require_no_fund_refusal(connection, observation_id):
    """Run in the submission transaction after the exact ingress has been locked."""
    row = fetch_one(connection, """SELECT settlement_json FROM agent_acp_tool_ingress_observations
        WHERE mcp_request_id=:id FOR SHARE""", {"id": observation_id})
    if row is None or (isinstance(row["settlement_json"], dict) and _MARKER in row["settlement_json"]):
        from .data_demand import DataDemandConflict
        raise DataDemandConflict("fund preparation ingress was already rejected before submit")


def verify_fund_demand_refusals(connection, root_run_id: str) -> dict:
    """Verify all fund demand calls on a locked root. Historical unknowns fail closed."""
    rows = execute(connection, """SELECT * FROM agent_acp_tool_ingress_observations
        WHERE root_run_id=:root AND tool_name='byq_data_demand_create'
        ORDER BY sequence,mcp_request_id FOR SHARE""", {"root": root_run_id})
    proofs = []
    for row in rows:
        settlement = row.get("settlement_json")
        if not isinstance(settlement, dict) or row["status"] not in {"settled", "unknown"}:
            _conflict("fund preparation outcome is unresolved")
        marker = settlement.get(_MARKER)
        proof = _validate_marker(row, marker)
        outcome = settlement.get("outcome")
        fields = {"mcp_request_id", "root_run_id", "runtime_boot_id", "native_agent_session_id",
                  "tool_name", "sequence", "event_sha256", "outcome"}
        base = {key: row[key] for key in fields - {"outcome"}}
        base["outcome"] = outcome
        expected = {"schema_version": "byq-acp-tool-ingress-settle-receipt.v1", **base,
                    "settlement_sha256": acp_binding_sha256(base), _MARKER: proof}
        if outcome != row["status"] or not row.get("settled_at") or settlement != expected:
            _conflict("fund preparation settlement is not durable")
        _require_no_existing_demand(connection, row["workspace_id"], proof["request"]["idempotency_key"])
        proofs.append(proof)
    return {"count": len(proofs), "receipts_sha256": acp_binding_sha256(proofs)}
