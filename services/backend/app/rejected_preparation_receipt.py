"""ADR-0141. Verify an already closed, operator-reconciled historical turn.

No writer or reconciliation operation exists here. The one accepted receipt
commits to the original tool rows, rejection evidence and normal terminal.
"""
from hashlib import sha256

from .db import execute, fetch_one
from .domain_call_admission import acp_binding_sha256 as digest

SCHEMA = "byq-adr0141-rejected-demand.v1"
ACTION = "research_preparation_denial_reconciliation"
OUTCOME = "rejected_no_demand_or_repair_written"
_ACCEPTED_RECEIPT = "8b6efde4f4fe4bf700eaea36734fc10373f6589fb77047ff65087fe28da9a099"


def _matches(item, rows):
    detail = item.get("detail_json")
    if not isinstance(detail, dict) or set(detail) != {"acp_control"}:
        return False
    receipt = detail["acp_control"]
    if not isinstance(receipt, dict) or receipt.get("receipt_sha256") != _ACCEPTED_RECEIPT:
        return False
    body = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
    if digest(body) != _ACCEPTED_RECEIPT or digest({"rows": rows}) != body["original_ingress_rows_sha256"]:
        return False
    unknown = [row for row in rows if row["status"] != "settled"]
    if len(unknown) != 1:
        return False
    row = unknown[0]
    return (
        item["status"] == "completed" and item["authority_status"] == "closed"
        and item["terminal_unknown_claim_count"] == 0
        and all(item[key] == val for key, val in body["terminal_evidence"].items())
        and item["terminal_sequence"] == body["terminal_sequence"]
        and item["terminal_event_sha256"] == body["terminal_event_sha256"]
        and item["authority_boot_id"] == row["runtime_boot_id"] == body["runtime_boot_id"]
        and item["run_id"] == row["agent_run_id"] == body["agent_run_id"]
        and item["action"] == ACTION and item["resource_type"] == "runtime_root"
        and item["outcome"] == body["disposition"] == OUTCOME
        and item["resource_id"] == item["root_run_id"] == body["root_run_id"]
        and all(item[key] == row[key] for key in (
            "root_run_id", "workspace_id", "owner_principal", "session_id", "trace_id", "actor_principal"))
        and row["status"] == "unknown" and row["tool_name"] == "byq_data_demand_create"
        and row["mcp_request_id"] == body["mcp_request_id"] and row["sequence"] == body["sequence"]
        and row["arguments_sha256"] == body["arguments_sha256"]
        and row["settlement_json"]["settlement_sha256"] == body["settlement_sha256"]
    )


def verified_closed_rejection(connection, root_id, rows=None):
    audit_id = "agent_audit_" + sha256((SCHEMA + root_id).encode("ascii")).hexdigest()[:32]
    item = fetch_one(connection, """SELECT t.*,a.detail_json,a.run_id,a.actor_principal,a.action,
                a.outcome,a.resource_type,a.resource_id
            FROM agent_runtime_turns t JOIN agent_audit a ON a.resource_id=t.root_run_id
                AND a.owner_principal=t.owner_principal AND a.workspace_id=t.workspace_id
            WHERE t.root_run_id=:root AND t.status='completed' AND t.authority_status='closed'
                AND a.audit_id=:id
                AND NOT EXISTS (SELECT 1 FROM agent_domain_call_claims WHERE root_run_id=:root)
                AND NOT EXISTS (SELECT 1 FROM agent_acp_domain_call_observations WHERE root_run_id=:root)
                AND NOT EXISTS (SELECT 1 FROM agent_domain_call_evidence WHERE root_run_id=:root)
            FOR SHARE OF t,a""", {"root": root_id, "id": audit_id})
    if item is None:
        return False
    if rows is None:
        rows = execute(connection, """SELECT * FROM agent_acp_tool_ingress_observations
            WHERE root_run_id=:root ORDER BY sequence FOR SHARE""", {"root": root_id})
    return _matches(item, rows)
