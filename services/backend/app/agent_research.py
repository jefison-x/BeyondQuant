"""BYQ-owned contracts for Phase 13 quant research agents.

DSH supplies generic role composition and subagent lifecycle. This module owns
the business-facing role catalogue, authorization, human approval, and audit
records. It deliberately stores bounded summaries rather than DSH event or
session schemas.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import uuid
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError

from packages.contracts.agent_run_lifecycle import (
    registration_fingerprint,
    validate_lifecycle_event,
    lifecycle_receipt,
    project_lifecycle_event,
)
from packages.contracts.acp_product_slot import (
    PRODUCT_SCOPE_KEYS,
    ProductSlotContractError,
    validate_product_scope,
    verify_product_cleanup_receipt,
)
from packages.contracts.acp_product_prebind import (
    ACTIVATE_ACTION,
    ACTIVATE_IDEMPOTENCY_PREFIX,
    ACTIVATE_REQUEST_FIELDS,
    ACTIVATE_REQUEST_SCHEMA,
    BACKEND_ACTIVE_FIELDS,
    BACKEND_ACTIVE_SCHEMA,
    BIRTH_FIELDS,
    BIRTH_SCHEMA,
    ENGINEERING_OBSERVATION_FIELDS,
    INSTANCE_FIELDS,
    INSTALL_FIELDS,
    INSTALL_SCHEMA,
    NATIVE_FACT_FIELDS,
    PREPARE_ACTION,
    PREPARE_FIELDS,
    PREPARE_IDEMPOTENCY_PREFIX,
    PREPARE_SCHEMA,
    RUNNER_READBACK_FIELDS,
    START_BINDING_FIELDS,
    START_BINDING_SCHEMA,
    PrebindContractError,
    canonical_json as prebind_canonical_json,
    digest as prebind_digest,
    validate_backend_active_receipt,
    validate_prepared_receipt,
    validate_start_binding,
)
from packages.contracts.acp_operator_process_fence import (
    ACK_ACTION as _R2_ACK_ACTION,
    ACK_IDEMPOTENCY_PREFIX as _R2_ACK_PREFIX,
    ACK_REQUEST_SCHEMA as _R2_ACK_REQUEST_SCHEMA,
    ACK_SCHEMA as _R2_ACK_SCHEMA,
    HANDOFF_ACTION as _R2_HANDOFF_ACTION,
    HANDOFF_IDEMPOTENCY_PREFIX as _R2_HANDOFF_PREFIX,
    HANDOFF_ACK_ACTION as _R2_HANDOFF_ACK_ACTION,
    HANDOFF_ACK_IDEMPOTENCY_PREFIX as _R2_HANDOFF_ACK_PREFIX,
    PROCESS_FENCE_HANDOFF_CONFIRMATION_SCHEMA as _R2_HANDOFF_CONFIRMATION_SCHEMA,
    FENCE_CLOSE_RECEIPT_SCHEMA as _R2_CLOSE_RECEIPT_SCHEMA,
    PROCESS_FENCE_ACTION as _R2_FENCE_ACTION,
    PROCESS_FENCE_IDEMPOTENCY_PREFIX as _R2_FENCE_PREFIX,
    PROCESS_FENCE_SCHEMA as _R2_FENCE_SCHEMA,
    LOCAL_VALIDATION_FINAL_SCHEMA as _LOCAL_VALIDATION_FINAL_SCHEMA,
    LOCAL_VALIDATION_BACKEND_CONFIRMATION_SCHEMA as _LOCAL_VALIDATION_CONFIRMATION_SCHEMA,
    LOCAL_VALIDATION_HANDOFF_SCHEMA as _LOCAL_VALIDATION_HANDOFF_SCHEMA,
    LOCAL_VALIDATION_HANDOFF_CONFIRMATION_SCHEMA as _LOCAL_VALIDATION_HANDOFF_CONFIRMATION_SCHEMA,
    LOCAL_VALIDATION_HANDOFF_INPUT_SCHEMA as _LOCAL_VALIDATION_HANDOFF_INPUT_SCHEMA,
    validate_local_validation_final_receipt,
    validate_local_validation_release_observation,
    validate_local_validation_handoff,
    validate_local_validation_handoff_input,
    validate_local_validation_stop_evidence,
    validate_local_validation_handoff_observation,
    validate_local_validation_backend_confirmation,
    PREIMAGE_SCHEMA as _R2_PREIMAGE_SCHEMA,
    OperatorProcessFenceContractError,
    canonical_json as _r2_canonical_json,
    digest as _r2_digest,
    parsed_runtime_binding_observation as _r2_runtime_binding,
    validate_ack_receipt as _r2_validate_ack_receipt,
    validate_ack_request as _r2_validate_ack_request,
    validate_fence_close_receipt as _r2_validate_close_receipt,
    validate_operator_observation as _r2_validate_operator_observation,
    validate_process_fence_proof as _r2_validate_proof,
    validate_process_fence_request as _r2_validate_request,
    validate_completed_cleanup_fact as _r2_validate_completed_cleanup_fact,
    validate_process_fence_handoff as _r2_validate_handoff,
    validate_process_fence_handoff_observation as _r2_validate_handoff_observation,
    validate_process_fence_handoff_confirmation as _r2_validate_handoff_confirmation,
    COMPLETED_CLEANUP_REQUEST_SCHEMA as _R2_COMPLETED_CLEANUP_REQUEST_SCHEMA,
    validate_completed_cleanup_request as _r2_validate_completed_cleanup_request,
)
from packages.contracts.research_plan_approval import (
    AGENT_APPROVAL_PLAN_ACTION,
    PLAN_APPROVAL_ACTION,
    approval_plan_binding,
    plan_command_digest,
    plan_command_idempotency_key,
)
from packages.contracts.approval_policy import approval_level_for_tool

from .db import PgStoreMixin, execute, fetch_one, transaction
from .domain_call_admission import (
    DomainCallEvidenceMixin, DOMAIN_CALL_DDL, _acp_binding_fields, _canonical_acp_arguments,
    acp_binding_sha256,
)
from .research_task_actions import (
    approval_decision_digest,
    approval_source_digest,
    insert_pending_approval_action,
    project_research_task_action,
)


APPROVAL_RESOURCE_TYPES = {
    "byq_strategy_approve": "strategy_version",
    "byq_ml_strategy_approve": "ml_strategy_version",
    "byq_ml_training_create": "ml_training_submission",
    "byq_feedback_submit": "product_feedback",
    "byq_backtest_task_cancel": "backtest_task",
    "byq_ml_training_cancel": "training_run",
}

MAX_DETAIL_BYTES = 16 * 1024
_ID_PATTERN = re.compile(r"^(?:agent_run|agent_approval|agent_audit)_[0-9a-f]{32}$")
_TRACE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_RUNTIME_BOOT_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_PRINCIPAL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,127}$")
_SECRET_KEY_FRAGMENTS = (
    "token",
    "password",
    "secret",
    "apikey",
    "accesskey",
    "privatekey",
    "credential",
    "authorization",
)
_AUDIT_AUTHORIZATION_DECISIONS = frozenset({"allowed", "denied", "approval_required"})
_HISTORICAL_AUDIT_ROOT_ID = "753727634c8641a0add1597d6a304bae"
_HISTORICAL_AUDIT_OWNER = "admin"
_HISTORICAL_AUDIT_ROOT_RUN_ID = "agent_run_83faa0ce544849908304e195320487ab"
_HISTORICAL_AUDIT_CHILD_RUN_ID = "agent_run_fd7f6b8b34c045aca846a5aefb2f44bb"
_HISTORICAL_AUDIT_ROOT_ROLE = "quant_orchestrator"
_HISTORICAL_AUDIT_CHILD_ROLE = "backtest_analyst"
_HISTORICAL_AUDIT_CONVERSATION_ID = "conversation_d1970f74cbcb4703b8c182523db4c4f1"
_HISTORICAL_AUDIT_PARENT_REGISTRATION_FINGERPRINT = (
    "ad51bf768a73df13dddfe836c1f5d0940c912dbde758594f25307b5f5a18aee3"
)
_HISTORICAL_AUDIT_CHILD_REGISTRATION_FINGERPRINT = (
    "7aa8c8287b6212e3a2a9dcafbc6bd213ecd11cda29dfe931ce0b055c660ec0c0"
)
_HISTORICAL_AUDIT_NATIVE_ROOT_ID = "a4b2c390-5972-433c-84d4-1f3cab4baa1c"
_HISTORICAL_AUDIT_NATIVE_CHILD_ID = "4f96f0a0-6dc6-4c3e-a178-f82d41c84cdd"
_HISTORICAL_AUDIT_BOOT_ID = "488d00f535f263b1390318772c82469e"
_HISTORICAL_AUDIT_SESSION_ID = "byq-session-734f644d7a8f4cc7b39fb253c5cebe02"
_HISTORICAL_AUDIT_TRACE_ID = "byq-trace-7e2a8af177614ea4b575199770a41825"
_HISTORICAL_AUDIT_WORKSPACE_ID = "workspace_4c5b803209d549019b7804976f6930c6"
_HISTORICAL_AUDIT_UNKNOWN = {
    "5e8e9f1701b9843fbce73ab218fa748a": (
        5,
        "c90e56c441d87dcde50c474fbb99fdb0614b10e5202a50ca8da564876796e6e5",
        "129a8de53b2a4c505428692d8fe3e436fdc4a638c08885cbfa740a6f3545b65b",
    ),
    "854f82571071842756c622ab4c532659": (
        6,
        "308bb45270a3951fa55a7921942b73cd2a310ee8741ae79310ca93508a26ce36",
        "67fd4f8c1011f0b23c000673e50a8c2012a3522bd98e2b567a362d2951cfc46b",
    ),
}
_HISTORICAL_AUDIT_INGRESS = (
    (1, "47501ca4f200f70549f06f055ed57dea", "byq_agent_authorize", "06154af14f889fcb6f59b1d7a4cc62a804976de77b05f9e03b9ba38ec5f4c02f"),
    (2, "58684f8e09ee68a0e394a1bea6b38324", "byq_agent_authorize", "85da487764c2c0ecccb2e26bd56f74280c751789110685f24fac6cc9016f0421"),
    (3, "9c6a023ec4befdeb9802376004f754ec", "byq_research_get", "156eb616eb96823895540afef0e49436aa8c1a708c544d96bfaa9f1879b45ef6"),
    (4, "2baafc550f0d67126a1c26b58a645e37", "byq_backtest_task_get", "060991e4537679f895d848c19e2cc8fa543fcc815fa1e76bb0a9699c9d64a2eb"),
    (5, "5e8e9f1701b9843fbce73ab218fa748a", "byq_agent_audit", "c90e56c441d87dcde50c474fbb99fdb0614b10e5202a50ca8da564876796e6e5"),
    (6, "854f82571071842756c622ab4c532659", "byq_agent_audit", "308bb45270a3951fa55a7921942b73cd2a310ee8741ae79310ca93508a26ce36"),
    (7, "f37a5f926a2f319f3f23a48309e23f4d", "byq_agent_audit", "ec80732efb332247dbc9a625373fda432fffc88e4756c05d9932be91cc5433fd"),
    (8, "6fb84c71939175f80e225f8e3e99d2e4", "byq_agent_audit", "ae0ef0e591c41dd0dbc836167fa30c6a1d6c7e3b74c41cc053381b6a246c467c"),
)
_HISTORICAL_RECONCILIATION_SCHEMA = "byq-acp-historical-audit-reconciliation.v1"
_HISTORICAL_RECONCILIATION_ACTION = "historical_audit_unknown_reconciliation"
_HISTORICAL_RECONCILIATION_OUTCOME = "audit_append_outcome_unknown_acknowledged"
_LOCAL_VALIDATION_CALLBACK_EXIT_SCHEMA = "byq-local-strategy-validation-callback-exit.v1"
_LOCAL_VALIDATION_CALLBACK_EXIT_ACTION = "local_strategy_validation_callback_exit"
_LOCAL_VALIDATION_CALLBACK_EXIT_OUTCOME = "callback_exited"
_LOCAL_VALIDATION_RECONCILIATION_SCHEMA = "byq-local-validation-reconciliation-reservation.v1"
_LOCAL_VALIDATION_RECONCILIATION_ACTION = "local_validation_reconciliation_reservation"
_LOCAL_VALIDATION_RECONCILIATION_OUTCOME = "reserved_fenced"
_LOCAL_VALIDATION_DISPOSITION_SCHEMA = "byq-local-validation-disposition.v1"
_LOCAL_VALIDATION_FINAL_ACTION = "local_validation_final_terminal"
_LOCAL_VALIDATION_DISPOSITION_ACTION = "local_validation_disposition"
_LOCAL_VALIDATION_CONFIRMATION_ACTION = "local_validation_backend_confirmation"
_LOCAL_VALIDATION_HANDOFF_ACTION = "local_validation_confirmation_handoff"
_LOCAL_VALIDATION_FINAL_OUTCOME = "unknown_covered_terminal"
_HISTORICAL_BACKEND_SCOPE_SCHEMA = "byq-acp-product-cleanup-scope.v1"
_HISTORICAL_BACKEND_SNAPSHOT_SCHEMA = "byq-acp-historical-audit-backend-snapshot.v1"
_HISTORICAL_CONTROL_KEY_SHA_ENV = "BYQ_ACP_PRODUCT_CONTROL_KEY_SHA256"

_QUALIFIED_ADMISSION_RUNNER_IDENTITY_FIELDS = frozenset({
    "runner_instance_id", "runner_boot_id", "state_generation",
    "signed_instance_sha256",
})


def _strict_query_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("qualified admission JSON contains duplicate fields")
        value[key] = item
    return value


def _reject_query_constant(value: str) -> None:
    raise ValueError(f"qualified admission JSON contains non-finite value: {value}")


def _is_bounded_utf8_text(value: object, max_bytes: int) -> bool:
    if not isinstance(value, str) or not value or "\x00" in value:
        return False
    try:
        return len(value.encode("utf-8")) <= max_bytes
    except UnicodeError:
        return False


def _parse_qualified_admission_json(
    raw: object, *, field: str, expected_fields: frozenset[str], max_bytes: int,
) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"{field} must be bounded JSON")
    try:
        encoded = raw.encode("utf-8")
    except UnicodeError as exc:
        raise ValueError(f"{field} is not valid UTF-8") from exc
    if len(encoded) > max_bytes:
        raise ValueError(f"{field} exceeds its size limit")
    try:
        value = json.loads(
            raw,
            object_pairs_hook=_strict_query_object,
            parse_constant=_reject_query_constant,
        )
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError(f"{field} JSON is invalid") from exc
    if (not isinstance(value, dict) or set(value) != expected_fields
            or any(not isinstance(key, str) or not isinstance(item, str)
                   for key, item in value.items())):
        raise ValueError(f"{field} fields or values are invalid")
    return value
_HISTORICAL_AUTHORITY_EPOCH = 10
_HISTORICAL_AUDIT_ACTIONS = {
    "5e8e9f1701b9843fbce73ab218fa748a": ("byq_research_get", "research_task"),
    "854f82571071842756c622ab4c532659": ("byq_backtest_task_get", "backtest_task"),
}
_HISTORICAL_TERMINAL_SOURCE_EVENT = {
    "kind": "session.result",
    "payload": {
        "finish_reason": "completed",
        "run_id": _HISTORICAL_AUDIT_ROOT_ID,
    },
    "sequence": 167,
    "session_id": _HISTORICAL_AUDIT_SESSION_ID,
    "source": "runtime-adapter",
    "timestamp": "2026-10-16T00:40:52.456601+00:00",
    "trace_id": _HISTORICAL_AUDIT_TRACE_ID,
}
_HISTORICAL_SNAPSHOT_MUTABLE_ROOT_FIELDS = frozenset({
    "status", "authority_status", "updated_at", "terminal_sequence",
    "terminal_event_sha256", "terminal_acp_ingress_sequence",
    "terminal_acp_ingress_sha256", "terminal_unknown_claim_count",
    "terminal_unknown_claims_sha256",
})
_HISTORICAL_SNAPSHOT_MUTABLE_RUN_FIELDS = frozenset({
    "status", "authority_status", "updated_at", "version",
})
_HISTORICAL_RUNTIME_RESULT_FIELDS = frozenset({
    "status", "root_run_id", "backend_snapshot_sha256", "native_root_session_id",
    "scope", "binding_sha256_before", "binding_sha256_after",
    "product_cleanup_receipt_sha256", "product_cleanup_scope_digest",
    "product_cleanup_receipt_raw_b64",
})
_HISTORICAL_RECEIPT_FIELDS = frozenset({
    "schema_version", "root_run_id", "scope", "native_root_session_id",
    "authority_epoch", "agent_run_ids", "native_registrations_sha256",
    "original_ingress_rows_sha256", "unknown_count", "unknown_disposition",
    "unknown_ingresses", "domain_claim_count", "terminal_unknown_claims_sha256",
    "backend_snapshot_sha256", "product_cleanup_receipt_sha256",
    "product_cleanup_scope_digest", "runner_instance_id", "cleanup_reason",
    "cleanup_code", "cleanup_signal", "binding_sha256_before",
    "binding_sha256_after", "terminal_event_receipt", "operator_uid",
    "operator_name", "receipt_sha256",
})
_PLAN_BINDING_FIELDS = (
    "plan_task_id", "plan_workspace_id", "plan_version", "plan_task_version",
    "plan_action", "plan_resource_kind", "plan_resource_id", "plan_params_digest",
    "plan_idempotency_key",
)


class AgentResearchError(RuntimeError):
    """Safe base class for Phase 13 domain failures."""


class AgentNotFound(AgentResearchError):
    pass


class AgentUnauthorized(AgentResearchError):
    pass


class AgentForbidden(AgentResearchError):
    pass


class AgentConflict(AgentResearchError):
    pass


class AgentPersistenceError(AgentResearchError):
    pass


def historical_audit_reconciliation_id(root_run_id: str) -> str:
    """Return the one reserved audit key for the fixed historical Root."""
    if root_run_id != _HISTORICAL_AUDIT_ROOT_ID:
        raise ValueError("historical reconciliation is limited to its exact Root")
    digest = hashlib.sha256(
        b"byq-acp-historical-audit-reconciliation.v1\0" + root_run_id.encode("ascii")
    ).hexdigest()
    return "agent_audit_" + digest[:32]


def _historical_ingress_rows_sha256(rows: list[dict[str, Any]]) -> str:
    return acp_binding_sha256({
        "schema_version": "byq-acp-historical-original-ingress-rows.v1",
        "root_run_id": _HISTORICAL_AUDIT_ROOT_ID,
        "rows": rows,
    })


def _historical_receipt_from_audit_row(row: dict[str, Any] | None,
                                       root_run_id: str) -> dict[str, Any] | None:
    """Validate the reserved private row's deterministic ID and closed detail."""
    if row is None:
        return None
    detail = row.get("detail_json")
    receipt = detail.get("acp_control") if isinstance(detail, dict) else None
    if (row.get("audit_id") != historical_audit_reconciliation_id(root_run_id)
            or row.get("audit_root_run_id") != root_run_id
            or row.get("run_id") != _HISTORICAL_AUDIT_ROOT_RUN_ID
            or row.get("owner_principal") != row.get("audit_owner_principal")
            or row.get("actor_principal") != row.get("audit_actor_principal")
            or row.get("action") != _HISTORICAL_RECONCILIATION_ACTION
            or row.get("outcome") != _HISTORICAL_RECONCILIATION_OUTCOME
            or row.get("resource_type") != "runtime_root"
            or row.get("resource_id") != root_run_id
            or row.get("detail_json") != {"acp_control": receipt}
            or not isinstance(receipt, dict)):
        raise AgentConflict("historical reconciliation proof is not the exact reserved audit row")
    proof_scope = receipt.get("scope")
    if (not isinstance(proof_scope, dict)
            or row.get("owner_principal") != proof_scope.get("owner_principal")
            or row.get("actor_principal") != f"byq-product-agent-{proof_scope.get('session_id')}"
            or row.get("audit_workspace_id") != proof_scope.get("workspace_id")):
        raise AgentConflict("historical reconciliation proof audit identity differs from its scope")
    try:
        checked_scope = validate_product_scope(proof_scope)
    except (TypeError, ValueError) as exc:
        raise AgentConflict("historical reconciliation proof scope is invalid") from exc
    fields = {
        "schema_version", "root_run_id", "scope", "native_root_session_id",
        "authority_epoch", "agent_run_ids", "native_registrations_sha256",
        "original_ingress_rows_sha256", "unknown_count", "unknown_disposition",
        "unknown_ingresses", "domain_claim_count", "terminal_unknown_claims_sha256",
        "backend_snapshot_sha256", "product_cleanup_receipt_sha256",
        "product_cleanup_scope_digest", "runner_instance_id", "cleanup_reason",
        "cleanup_code", "cleanup_signal", "binding_sha256_before",
        "binding_sha256_after", "terminal_event_receipt", "operator_uid",
        "operator_name", "receipt_sha256",
    }
    if set(receipt) != fields or receipt.get("schema_version") != _HISTORICAL_RECONCILIATION_SCHEMA:
        raise AgentConflict("historical reconciliation proof has an invalid schema")
    base = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
    digest = receipt.get("receipt_sha256")
    if not isinstance(digest, str) or not hmac.compare_digest(acp_binding_sha256(base), digest):
        raise AgentConflict("historical reconciliation proof digest is invalid")
    if (receipt.get("root_run_id") != root_run_id
            or not isinstance(receipt.get("scope"), dict)
            or set(receipt["scope"]) != PRODUCT_SCOPE_KEYS
            or any(not isinstance(key, str) or not isinstance(value, str)
                   for key, value in receipt["scope"].items())
            or receipt.get("native_root_session_id") != _HISTORICAL_AUDIT_NATIVE_ROOT_ID
            or receipt.get("authority_epoch") != _HISTORICAL_AUTHORITY_EPOCH
            or checked_scope.get("root_run_id") != root_run_id
            or checked_scope.get("owner_principal") != row.get("owner_principal")
            or checked_scope.get("workspace_id") != _HISTORICAL_AUDIT_WORKSPACE_ID
            or checked_scope.get("session_id") != _HISTORICAL_AUDIT_SESSION_ID
            or checked_scope.get("trace_id") != _HISTORICAL_AUDIT_TRACE_ID
            or checked_scope.get("runtime_boot_id") != _HISTORICAL_AUDIT_BOOT_ID
            or receipt.get("agent_run_ids") != [
                _HISTORICAL_AUDIT_ROOT_RUN_ID, _HISTORICAL_AUDIT_CHILD_RUN_ID,
            ]
            or receipt.get("unknown_count") != 2
            or receipt.get("unknown_disposition") != _HISTORICAL_RECONCILIATION_OUTCOME
            or receipt.get("domain_claim_count") != 0
            or not isinstance(receipt.get("unknown_ingresses"), list)
            or len(receipt["unknown_ingresses"]) != 2):
        raise AgentConflict("historical reconciliation proof does not cover its exact uncertainty")
    return receipt


def _historical_reconciliation_row(connection: Any, root_run_id: str) -> dict[str, Any] | None:
    if root_run_id != _HISTORICAL_AUDIT_ROOT_ID:
        return None
    row = fetch_one(connection, """SELECT a.*, r.root_run_id AS audit_root_run_id,
            r.owner_principal AS audit_owner_principal,
            r.actor_principal AS audit_actor_principal,
            t.workspace_id AS audit_workspace_id
        FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
        JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
        WHERE a.audit_id=:audit_id""",
        {"audit_id": historical_audit_reconciliation_id(root_run_id)})
    if row is not None:
        if row.get("audit_root_run_id") != root_run_id:
            raise AgentConflict("historical reconciliation audit is attached to another AgentRun")
        _historical_receipt_from_audit_row(row, root_run_id)
    return row


def local_validation_callback_exit_audit_id(claim_id: str) -> str:
    if not isinstance(claim_id, str) or re.fullmatch(r"[0-9a-f]{32}", claim_id) is None:
        raise ValueError("local validation claim id is invalid")
    digest = hashlib.sha256(
        b"byq-local-strategy-validation-callback-exit.v1\0" + claim_id.encode("ascii")
    ).hexdigest()
    return "agent_audit_" + digest[:32]


def local_validation_reconciliation_audit_id(root_run_id: str) -> str:
    if not isinstance(root_run_id, str) or re.fullmatch(r"[0-9a-f]{32}", root_run_id) is None:
        raise ValueError("local validation Root id is invalid")
    digest = hashlib.sha256(
        b"byq-local-validation-reconciliation-reservation.v1\0" + root_run_id.encode("ascii")
    ).hexdigest()
    return "agent_audit_" + digest[:32]


def _local_validation_final_audit_id(root_run_id: str, suffix: str) -> str:
    digest = hashlib.sha256(("byq-local-validation-final." + suffix + ".v1\0" + root_run_id).encode()).hexdigest()
    return "agent_audit_" + digest[:32]


def _local_validation_final_from_audit_row(row: dict[str, Any] | None, root_run_id: str) -> dict[str, Any] | None:
    if row is None:
        return None
    receipt = row.get("detail_json", {}).get("acp_control") if isinstance(row.get("detail_json"), dict) else None
    if (row.get("audit_id") != _local_validation_final_audit_id(root_run_id, "terminal")
            or row.get("audit_root_run_id") != root_run_id
            or row.get("action") != _LOCAL_VALIDATION_FINAL_ACTION
            or row.get("outcome") != _LOCAL_VALIDATION_FINAL_OUTCOME
            or row.get("resource_type") != "runtime_root" or row.get("resource_id") != root_run_id
            or not isinstance(receipt, dict) or row.get("detail_json") != {"acp_control": receipt}):
        raise AgentConflict("local validation terminal receipt row is malformed")
    try:
        checked = validate_local_validation_final_receipt(receipt)
    except (TypeError, ValueError) as exc:
        raise AgentConflict("local validation terminal receipt fields are invalid") from exc
    if checked["root_run_id"] != root_run_id:
        raise AgentConflict("local validation terminal receipt Root changed")
    return checked


def _local_validation_unknown_ingress_digest(rows: list[dict[str, Any]]) -> str:
    covered = [{"mcp_request_id": row["mcp_request_id"], "sequence": row["sequence"],
        "event_sha256": row["event_sha256"], "status": row["status"],
        "settlement_json": row.get("settlement_json")} for row in rows]
    return acp_binding_sha256(covered)


def _local_validation_reservation_from_audit_row(row: dict[str, Any] | None,
                                                  root_run_id: str) -> dict[str, Any] | None:
    if row is None:
        return None
    receipt = row.get("detail_json", {}).get("acp_control") if isinstance(row.get("detail_json"), dict) else None
    if (row.get("audit_id") != local_validation_reconciliation_audit_id(root_run_id)
            or row.get("audit_root_run_id") != root_run_id
            or row.get("action") != _LOCAL_VALIDATION_RECONCILIATION_ACTION
            or row.get("outcome") != _LOCAL_VALIDATION_RECONCILIATION_OUTCOME
            or row.get("resource_type") != "runtime_root"
            or row.get("resource_id") != root_run_id
            or row.get("detail_json") != {"acp_control": receipt}
            or not isinstance(receipt, dict)):
        raise AgentConflict("local validation reservation is not the exact reserved audit row")
    fields = {"schema_version", "root_run_id", "scope", "authority_boot_id", "claim_id", "task_id",
              "idempotency_key", "original_key_submission_sha256",
              "mcp_request_id", "request_sha256", "input_sha256", "event_sha256", "settlement_sha256",
              "claim_sha256", "registration_sha256", "evidence_sha256",
              "observation_sha256", "callback_exit_sha256", "snapshot_sha256", "reservation_sha256"}
    if set(receipt) != fields or receipt.get("schema_version") != _LOCAL_VALIDATION_RECONCILIATION_SCHEMA:
        raise AgentConflict("local validation reservation has an invalid schema")
    base = {key: value for key, value in receipt.items() if key != "reservation_sha256"}
    if (receipt.get("root_run_id") != root_run_id
            or not isinstance(receipt.get("reservation_sha256"), str)
            or not hmac.compare_digest(acp_binding_sha256(base), receipt["reservation_sha256"])):
        raise AgentConflict("local validation reservation digest or Root identity is invalid")
    if (not isinstance(receipt.get("scope"), dict)
            or set(receipt["scope"]) != {"owner_principal", "workspace_id", "actor_principal",
                                          "session_id", "trace_id", "generation"}
            or any(not isinstance(value, str) or not value for value in receipt["scope"].values())
            or receipt["scope"]["actor_principal"] != "byq-product-agent-" + receipt["scope"]["session_id"]
            or not isinstance(receipt.get("claim_id"), str)
            or re.fullmatch(r"[0-9a-f]{32}", receipt["claim_id"]) is None
            or not isinstance(receipt.get("mcp_request_id"), str)
            or re.fullmatch(r"[0-9a-f]{32}", receipt["mcp_request_id"]) is None
            or not isinstance(receipt.get("task_id"), str) or not receipt["task_id"]
            or not isinstance(receipt.get("idempotency_key"), str) or not receipt["idempotency_key"]
            or any(not isinstance(receipt.get(key), str)
                   or re.fullmatch(r"[0-9a-f]{64}", receipt[key]) is None
                   for key in ("request_sha256", "input_sha256", "evidence_sha256",
                               "event_sha256", "settlement_sha256", "claim_sha256", "registration_sha256",
                               "observation_sha256", "callback_exit_sha256", "snapshot_sha256",
                               "original_key_submission_sha256"))):
        raise AgentConflict("local validation reservation scope or hashes are invalid")
    return dict(receipt)


def _require_local_validation_root_unfenced(connection: Any, root_run_id: str) -> None:
    if fetch_one(connection, "SELECT 1 FROM agent_session_isolations WHERE root_run_id=:id",
                 {"id": root_run_id}):
        raise AgentConflict("session isolated after verified interruption")
    row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
        FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id""",
        {"id": local_validation_reconciliation_audit_id(root_run_id)})
    if row is not None:
        _local_validation_reservation_from_audit_row(row, root_run_id)
        raise AgentConflict("local validation Root is reserved and fenced")


def _local_validation_callback_exit_from_audit_row(row: dict[str, Any] | None,
                                                    claim_id: str) -> dict[str, Any] | None:
    if row is None:
        return None
    receipt = row.get("detail_json", {}).get("acp_control") if isinstance(row.get("detail_json"), dict) else None
    if (row.get("audit_id") != local_validation_callback_exit_audit_id(claim_id)
            or row.get("action") != _LOCAL_VALIDATION_CALLBACK_EXIT_ACTION
            or row.get("outcome") != _LOCAL_VALIDATION_CALLBACK_EXIT_OUTCOME
            or row.get("resource_type") != "domain_call_claim"
            or row.get("resource_id") != claim_id
            or row.get("detail_json") != {"acp_control": receipt}
            or not isinstance(receipt, dict)):
        raise AgentConflict("local validation callback-exit row is not the exact reserved audit")
    fields = {"schema_version", "claim_id", "root_run_id", "mcp_request_id", "scope",
              "authority_boot_id", "evidence_sequence", "agent_run_id", "task_id",
              "action", "idempotency_key", "request_sha256", "input_sha256",
              "evidence_sha256", "observation_sha256", "callback_disposition",
              "receipt_sha256"}
    if set(receipt) != fields or receipt.get("schema_version") != _LOCAL_VALIDATION_CALLBACK_EXIT_SCHEMA:
        raise AgentConflict("local validation callback-exit receipt has an invalid schema")
    base = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
    if (receipt.get("claim_id") != claim_id
            or receipt.get("callback_disposition") != _LOCAL_VALIDATION_CALLBACK_EXIT_OUTCOME
            or not isinstance(receipt.get("receipt_sha256"), str)
            or not hmac.compare_digest(acp_binding_sha256(base), receipt["receipt_sha256"])):
        raise AgentConflict("local validation callback-exit receipt digest or identity is invalid")
    if (not isinstance(receipt.get("scope"), dict)
            or set(receipt["scope"]) != {"owner_principal", "workspace_id", "actor_principal", "session_id", "trace_id", "generation"}
            or any(not isinstance(value, str) or not value for value in receipt["scope"].values())
            or receipt.get("action") != "byq_strategy_validate"
            or receipt.get("root_run_id") is None
            or receipt.get("mcp_request_id") is None
            or any(not isinstance(receipt.get(field), str) or re.fullmatch(r"[0-9a-f]{64}", receipt[field]) is None
                   for field in ("request_sha256", "input_sha256", "evidence_sha256", "observation_sha256"))):
        raise AgentConflict("local validation callback-exit receipt scope or hashes are invalid")
    scope = receipt["scope"]
    if (row.get("audit_root_run_id") != receipt["root_run_id"]
            or row.get("run_id") != receipt["agent_run_id"]
            or row.get("owner_principal") != scope["owner_principal"]
            or row.get("audit_owner_principal") != scope["owner_principal"]
            or row.get("actor_principal") != scope["actor_principal"]
            or row.get("audit_actor_principal") != scope["actor_principal"]
            or scope["actor_principal"] != "byq-product-agent-" + scope["session_id"]
            or row.get("audit_workspace_id") != scope["workspace_id"]):
        raise AgentConflict("local validation callback-exit audit scope differs from its receipt")
    return dict(receipt)


@dataclass(frozen=True, slots=True)
class AgentRole:
    role_id: str
    version: str
    description: str
    allowed_tools: tuple[str, ...]
    delegate_to: tuple[str, ...]
    approval_required_actions: tuple[str, ...]
    evidence_kinds: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return asdict(self) | {
            "allowed_tools": list(self.allowed_tools),
            "delegate_to": list(self.delegate_to),
            "approval_required_actions": list(self.approval_required_actions),
            "evidence_kinds": list(self.evidence_kinds),
        }


ROLE_CATALOG: tuple[AgentRole, ...] = (
    AgentRole(
        role_id="quant_orchestrator",
        version="2.5.0",
        description="Coordinates bounded research hand-offs and explicit owner-scoped domain actions.",
        allowed_tools=(
            "byq_product_help_query",
            "byq_agent_context",
            "byq_agent_run_start",
            "byq_agent_authorize",
            "byq_agent_audit",
            "byq_agent_approval_request",
            "byq_agent_approval_get",
            "byq_agent_approval_decide",
            "byq_agent_roles",
            "byq_market_session_context",
            "byq_market_data_capabilities",
            "byq_market_industry_comparison",
            "byq_market_macro_releases",
            "byq_market_series",
            "byq_market_fund_research",
            "byq_market_daily",
            "byq_market_index_daily",
            "byq_market_valuation",
            "byq_market_fundamentals",
            "byq_data_demand_create",
            "byq_data_demand_get",
            "byq_data_demand_cancel",
            "byq_feedback_options",
            "byq_feedback_list",
            "byq_feedback_get",
            "byq_feedback_create_draft",
            "byq_feedback_update_draft",
            "byq_feedback_preview",
            "byq_feedback_submit",
            "byq_pool_list",
            "byq_pool_get",
            "byq_pool_create",
            "byq_index_pool_catalog",
            "byq_index_pool_create",
            "byq_index_pool_status",
            "byq_factor_compute",
            "byq_factor_job_get",
            "byq_factor_job_cancel",
            "byq_optimization_submit",
            "byq_optimization_get",
            "byq_optimization_cancel",
            "byq_research_task_create",
            "byq_research_get",
            "byq_research_transition",
            "byq_experiment_create",
            "byq_artifact_create",
            "byq_web_evidence_create",
            "byq_strategy_validate",
            "byq_strategy_version_create",
            "byq_strategy_approve",
            "byq_strategy_export",
            "byq_backtest_task_prepare",
            "byq_backtest_task_create",
            "byq_backtest_task_get",
            "byq_backtest_analysis_get",
            "byq_backtest_task_execute",
            "byq_backtest_task_cancel",
            "byq_learning_run_start",
            "byq_learning_run_get",
            "byq_learning_iteration_record",
            "byq_learning_iteration_list",
            "byq_learning_run_review",
            "byq_evaluation_signal_create",
            "byq_evaluation_signal_get",
            "byq_experiment_compare",
            "byq_lesson_propose",
            "byq_lesson_get",
            "byq_lesson_review",
        ),
        delegate_to=(
            "market_researcher",
            "factor_researcher",
            "strategy_researcher",
            "backtest_analyst",
            "ml_researcher",
        ),
        approval_required_actions=(
            "byq_feedback_submit",
            "byq_strategy_approve",
            "byq_backtest_task_cancel",
        ),
        evidence_kinds=("research_evidence", "web_research_evidence", "stock_pool", "factor_result", "strategy_version", "backtest_result"),
    ),
    AgentRole(
        role_id="market_researcher",
        version="1.4.0",
        description="Collects normalized market evidence and records bounded research artifacts.",
        allowed_tools=(
            "byq_agent_context",
            "byq_agent_run_start",
            "byq_agent_authorize",
            "byq_agent_audit",
            "byq_agent_roles",
            "byq_market_session_context",
            "byq_market_data_capabilities",
            "byq_market_daily",
            "byq_market_index_daily",
            "byq_market_valuation",
            "byq_market_fundamentals",
            "byq_research_task_create",
            "byq_research_get",
            "byq_experiment_create",
            "byq_artifact_create",
            "byq_web_evidence_create",
        ),
        delegate_to=(),
        approval_required_actions=(),
        evidence_kinds=("research_evidence", "web_research_evidence"),
    ),
    AgentRole(
        role_id="factor_researcher",
        version="1.1.0",
        description="Computes reproducible BYQ factors and records their input lineage.",
        allowed_tools=(
            "byq_agent_context",
            "byq_agent_run_start",
            "byq_agent_authorize",
            "byq_agent_audit",
            "byq_agent_roles",
            "byq_market_daily",
            "byq_factor_compute",
            "byq_factor_job_get",
            "byq_factor_job_cancel",
            "byq_research_get",
            "byq_experiment_create",
            "byq_artifact_create",
            "byq_evaluation_signal_create",
            "byq_experiment_compare",
        ),
        delegate_to=(),
        approval_required_actions=(),
        evidence_kinds=("factor_result",),
    ),
    AgentRole(
        role_id="strategy_researcher",
        version="1.2.0",
        description="Designs and validates strategy artifacts without approving or executing them.",
        allowed_tools=(
            "byq_agent_context",
            "byq_agent_run_start",
            "byq_agent_authorize",
            "byq_agent_audit",
            "byq_agent_roles",
            "byq_research_task_create",
            "byq_research_get",
            "byq_experiment_create",
            "byq_artifact_create",
            "byq_strategy_validate",
            "byq_strategy_version_create",
            "byq_strategy_export",
        ),
        delegate_to=(),
        approval_required_actions=(),
        evidence_kinds=("strategy_draft", "strategy_version"),
    ),
    AgentRole(
        role_id="backtest_analyst",
        version="1.4.0",
        description="Reviews authorized deterministic backtest jobs and result artifacts.",
        allowed_tools=(
            "byq_agent_context",
            "byq_agent_run_start",
            "byq_agent_authorize",
            "byq_agent_audit",
            "byq_agent_roles",
            "byq_research_get",
            "byq_backtest_task_prepare",
            "byq_backtest_task_create",
            "byq_backtest_task_get",
            "byq_backtest_analysis_get",
            "byq_backtest_task_execute",
            "byq_backtest_task_cancel",
            "byq_optimization_submit",
            "byq_optimization_get",
            "byq_optimization_cancel",
            "byq_evaluation_signal_create",
            "byq_experiment_compare",
        ),
        delegate_to=(),
        approval_required_actions=(
            "byq_backtest_task_cancel",
        ),
        evidence_kinds=("backtest_result",),
    ),
    AgentRole(
        role_id="ml_researcher",
        version="1.5.0",
        description="Creates closed-profile ML research, materializes exact human-authorized approvals, manages trusted training/prediction, and executes derived backtest tasks without accessing model objects.",
        allowed_tools=(
            "byq_agent_context",
            "byq_agent_run_start",
            "byq_agent_authorize",
            "byq_agent_audit",
            "byq_agent_roles",
            "byq_research_task_create",
            "byq_research_get",
            "byq_agent_approval_request",
            "byq_agent_approval_get",
            "byq_ml_capabilities",
            "byq_ml_workspace_get",
            "byq_ml_strategy_create",
            "byq_ml_strategy_approve",
            "byq_ml_training_create",
            "byq_ml_training_get",
            "byq_ml_training_cancel",
            "byq_ml_prediction_create",
            "byq_ml_prediction_get",
            "byq_backtest_task_get",
            "byq_backtest_task_execute",
            "byq_backtest_task_cancel",
        ),
        delegate_to=(),
        approval_required_actions=(
            "byq_ml_strategy_approve", "byq_ml_training_create", "byq_ml_training_cancel",
            "byq_ml_prediction_create", "byq_backtest_task_cancel",
        ),
        evidence_kinds=(
            "ml_strategy_version", "ml_training_run", "ml_model_metadata",
            "ml_prediction_snapshot", "signal_snapshot", "backtest_result",
        ),
    ),
)

# This role is deliberately absent from ROLE_CATALOG: only the trusted
# research-judgment registration route may create it. Its static capability
# ceiling is the union of the five bounded reads; ingress narrows it further to
# the persisted stage's STAGE_ALLOWED_TOOLS.
RESEARCH_JUDGMENT_ROLE_ID = "research_judgment_readonly"
from packages.contracts.research_judgment import STAGE_ALLOWED_TOOLS as _JUDGMENT_STAGE_TOOLS

RESEARCH_JUDGMENT_ROLE = AgentRole(
    role_id=RESEARCH_JUDGMENT_ROLE_ID,
    version="1.0.0",
    description="Private least-privilege role for one trusted research-judgment stage.",
    allowed_tools=tuple(sorted(set().union(*_JUDGMENT_STAGE_TOOLS.values()))),
    delegate_to=(),
    approval_required_actions=(),
    evidence_kinds=("research_evidence", "backtest_result"),
)
ROLE_BY_ID = {role.role_id: role for role in ROLE_CATALOG}
_INTERNAL_ROLE_BY_ID = {RESEARCH_JUDGMENT_ROLE_ID: RESEARCH_JUDGMENT_ROLE}
_ALL_ROLE_BY_ID = ROLE_BY_ID | _INTERNAL_ROLE_BY_ID


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: object, *, field: str, max_length: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field} must not be empty")
    if len(normalized) > max_length:
        raise ValueError(f"{field} exceeds {max_length} characters")
    return normalized


def _principal(value: object, *, field: str) -> str:
    normalized = _text(value, field=field, max_length=128)
    if _PRINCIPAL_PATTERN.fullmatch(normalized) is None:
        raise ValueError(f"{field} is not a valid BYQ principal")
    return normalized


def _trace(value: object, *, field: str = "trace_id") -> str:
    normalized = _text(value, field=field, max_length=64)
    if _TRACE_PATTERN.fullmatch(normalized) is None:
        raise ValueError(f"{field} is not a valid BYQ identifier")
    return normalized


def _runtime_boot_id(value: object) -> str:
    if not isinstance(value, str) or _RUNTIME_BOOT_PATTERN.fullmatch(value) is None:
        raise ValueError("runtime boot id must be 32 lowercase hexadecimal characters")
    return value


def _idempotency(value: object) -> str:
    return _text(value, field="idempotency_key", max_length=128)


def _entity_id(value: object, *, field: str, prefix: str) -> str:
    normalized = _text(value, field=field, max_length=64)
    if normalized.startswith(f"{prefix}_") and re.fullmatch(rf"{prefix}_[0-9a-f]{{32}}", normalized):
        return normalized
    raise ValueError(f"{field} is not a valid BYQ identifier")


def _json_object(value: object, *, field: str) -> tuple[dict[str, object], str]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    _reject_secret_keys(value)
    return _encode_json_object(value, field=field)


def _audit_detail_object(value: object, *, field: str = "detail") -> tuple[dict[str, object], str]:
    """Validate audit detail while allowing one bounded policy metadata field."""
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    if "authorization_decision" in value:
        decision = value["authorization_decision"]
        if type(decision) is not str or decision not in _AUDIT_AUTHORIZATION_DECISIONS:
            raise ValueError("detail.authorization_decision must be an approved decision value")
        _reject_secret_keys({key: nested for key, nested in value.items() if key != "authorization_decision"})
    else:
        _reject_secret_keys(value)
    return _encode_json_object(value, field=field)


def _encode_json_object(value: dict[str, object], *, field: str) -> tuple[dict[str, object], str]:
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be JSON-serializable") from exc
    if len(encoded.encode("utf-8")) > MAX_DETAIL_BYTES:
        raise ValueError(f"{field} exceeds {MAX_DETAIL_BYTES} bytes")
    return value, encoded


def _reject_secret_keys(value: object) -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            normalized = "".join(character for character in str(key).lower() if character.isalnum())
            if any(fragment in normalized for fragment in _SECRET_KEY_FRAGMENTS):
                raise ValueError("agent audit detail must not contain credential fields")
            _reject_secret_keys(nested)
    elif isinstance(value, list):
        for nested in value:
            _reject_secret_keys(nested)


def _reject_reserved_acp_control(value: object) -> None:
    """Keep durable ACP proof metadata writable only by trusted private paths."""
    if isinstance(value, dict):
        for key, nested in value.items():
            normalized = "".join(character for character in str(key).lower() if character.isalnum())
            if normalized in {"acpcontrol", "acpverifiedread"}:
                raise ValueError("agent audit detail contains reserved ACP control evidence")
            _reject_reserved_acp_control(nested)
    elif isinstance(value, list):
        for nested in value:
            _reject_reserved_acp_control(nested)


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _loads(value: str, *, field: str) -> object:
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise AgentPersistenceError(f"stored {field} is invalid") from exc


def role_catalog() -> list[dict[str, object]]:
    return [role.as_dict() for role in ROLE_CATALOG]


class AgentResearchStore(DomainCallEvidenceMixin, PgStoreMixin):
    """Durable BYQ store for agent runs, approvals, and bounded audit events (ADR-0016 PG)."""

    SCHEMA_DDL: list[str] = [
        """CREATE TABLE IF NOT EXISTS agent_session_isolations (
            root_run_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL,
            session_id TEXT NOT NULL UNIQUE, operation_id TEXT NOT NULL UNIQUE,
            snapshot_sha256 TEXT NOT NULL, ack_sha256 TEXT,
            status TEXT NOT NULL CHECK(status IN ('prepared','isolated')),
            prepared_at TIMESTAMPTZ NOT NULL DEFAULT now(), closed_at TIMESTAMPTZ,
            CHECK ((status='prepared' AND ack_sha256 IS NULL AND closed_at IS NULL)
                OR (status='isolated' AND ack_sha256 IS NOT NULL AND closed_at IS NOT NULL))
        )""",
        """
        CREATE TABLE IF NOT EXISTS agent_runs (
            run_id TEXT PRIMARY KEY,
            owner_principal TEXT NOT NULL,
            actor_principal TEXT NOT NULL,
            role_id TEXT NOT NULL,
            role_version TEXT NOT NULL,
            trace_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            dsh_run_id TEXT NOT NULL,
            parent_run_id TEXT,
            status TEXT NOT NULL,
            authority_status TEXT NOT NULL DEFAULT 'active'
                CHECK (authority_status IN ('active','authority_revoked_unconfirmed','closed')),
            authority_boot_id TEXT,
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            version INTEGER NOT NULL
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS agent_runs_idempotency
            ON agent_runs(owner_principal, idempotency_key)
        """,
        """CREATE TABLE IF NOT EXISTS agent_runtime_turns (
            root_run_id TEXT PRIMARY KEY, owner_principal TEXT NOT NULL, workspace_id TEXT NOT NULL,
            session_id TEXT NOT NULL, trace_id TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('active','completed','failed','cancelled','interrupted')),
            authority_status TEXT NOT NULL DEFAULT 'active'
                CHECK (authority_status IN ('active','authority_revoked_unconfirmed','closed')),
            authority_boot_id TEXT,
            previous_authority_boot_id TEXT, previous_authority_epoch BIGINT,
            terminal_sequence BIGINT, terminal_event_sha256 TEXT,
            terminal_acp_ingress_sequence BIGINT, terminal_acp_ingress_sha256 TEXT,
            terminal_unknown_claim_count BIGINT, terminal_unknown_claims_sha256 TEXT,
            created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
        )""",
        "ALTER TABLE agent_runtime_turns ADD COLUMN IF NOT EXISTS previous_authority_boot_id TEXT",
        "ALTER TABLE agent_runtime_turns ADD COLUMN IF NOT EXISTS previous_authority_epoch BIGINT",
        "ALTER TABLE agent_runtime_turns ADD COLUMN IF NOT EXISTS terminal_acp_ingress_sequence BIGINT",
        "ALTER TABLE agent_runtime_turns ADD COLUMN IF NOT EXISTS terminal_acp_ingress_sha256 TEXT",
        "ALTER TABLE agent_runtime_turns ADD COLUMN IF NOT EXISTS terminal_unknown_claim_count BIGINT",
        "ALTER TABLE agent_runtime_turns ADD COLUMN IF NOT EXISTS terminal_unknown_claims_sha256 TEXT",
        """CREATE TABLE IF NOT EXISTS agent_runtime_authority_current (
            authority_key TEXT PRIMARY KEY CHECK (authority_key = 'current'),
            boot_id TEXT NOT NULL,
            epoch BIGINT NOT NULL CHECK (epoch > 0),
            receipt_json JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS agent_runtime_authority_boot_receipts (
            boot_id TEXT PRIMARY KEY,
            epoch BIGINT NOT NULL UNIQUE,
            receipt_json JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS agent_runtime_registrations (
            registration_fingerprint TEXT PRIMARY KEY,
            root_run_id TEXT NOT NULL REFERENCES agent_runtime_turns(root_run_id)
        )""",
        "CREATE INDEX IF NOT EXISTS agent_runtime_registrations_root ON agent_runtime_registrations(root_run_id)",
        """CREATE TABLE IF NOT EXISTS agent_runtime_receipts (
            owner_principal TEXT NOT NULL, workspace_id TEXT NOT NULL, session_id TEXT NOT NULL,
            trace_id TEXT NOT NULL, sequence BIGINT NOT NULL, receipt_json JSONB NOT NULL,
            PRIMARY KEY (owner_principal, workspace_id, session_id, sequence)
        )""",
        "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS root_run_id TEXT REFERENCES agent_runtime_turns(root_run_id)",
        "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS runtime_registration_fingerprint TEXT",
        "CREATE INDEX IF NOT EXISTS agent_runs_runtime_registration ON agent_runs(runtime_registration_fingerprint)",
        "CREATE INDEX IF NOT EXISTS agent_runs_root ON agent_runs(root_run_id)",
        """
        CREATE TABLE IF NOT EXISTS agent_audit (
            audit_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES agent_runs(run_id),
            owner_principal TEXT NOT NULL,
            actor_principal TEXT NOT NULL,
            action TEXT NOT NULL,
            outcome TEXT NOT NULL,
            resource_type TEXT,
            resource_id TEXT,
            detail_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS agent_audit_run ON agent_audit(run_id, created_at, audit_id)
        """,
        """
        CREATE TABLE IF NOT EXISTS agent_approvals (
            approval_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES agent_runs(run_id),
            owner_principal TEXT NOT NULL,
            actor_principal TEXT NOT NULL,
            action TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL,
            decision_by TEXT,
            decision_reason TEXT,
            execution_outcome TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS agent_approvals_idempotency
            ON agent_approvals(run_id, idempotency_key)
        """,
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS resource_type TEXT",
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS resource_id TEXT",
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS continuation_status TEXT NOT NULL DEFAULT 'not_requested'",
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS continuation_root_id TEXT",
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS continuation_attempt INTEGER NOT NULL DEFAULT 0",
        # ADR-0085 §3/P2: a plan-bound human approval durably binds the EXACT plan
        # command at request time (plan/task version, action, resource, parameter
        # digest and BYQ idempotency key). A compat approval leaves these NULL.
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS plan_task_id TEXT",
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS plan_workspace_id TEXT",
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS plan_version INTEGER",
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS plan_task_version INTEGER",
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS plan_action TEXT",
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS plan_resource_kind TEXT",
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS plan_resource_id TEXT",
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS plan_params_digest TEXT",
        "ALTER TABLE agent_approvals ADD COLUMN IF NOT EXISTS plan_idempotency_key TEXT",
        """
        CREATE INDEX IF NOT EXISTS agent_approvals_owner_pending
            ON agent_approvals(owner_principal, status, created_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS agent_approvals_plan_task
            ON agent_approvals(plan_task_id) WHERE plan_task_id IS NOT NULL
        """,
    ]

    from .session_replacement import SCHEMA_DDL as SESSION_REPLACEMENT_DDL
    from .acp_task_access import SCHEMA_DDL as TASK_ACCESS_DDL
    SCHEMA_DDL = SCHEMA_DDL + DOMAIN_CALL_DDL + SESSION_REPLACEMENT_DDL + TASK_ACCESS_DDL

    def __init__(self, database_url: str | None = None) -> None:
        try:
            super().__init__(database_url)
            self.runtime_authority_guard_engine = create_engine(
                self.database_url,
                pool_size=8,
                max_overflow=0,
                pool_timeout=0.25,
                pool_pre_ping=True,
                future=True,
            )
        except SQLAlchemyError as exc:
            raise AgentPersistenceError("agent research storage is unavailable") from exc

    def close(self) -> None:
        guard_engine = getattr(self, "runtime_authority_guard_engine", None)
        if guard_engine is not None:
            guard_engine.dispose()
        super().close()

    @staticmethod
    def _historical_audit_arguments(arguments_by_request: object) -> dict[str, str]:
        """Validate both exact old public audit requests without retaining them."""
        from .domain_call_admission import _canonical_acp_arguments

        if (not isinstance(arguments_by_request, dict)
                or set(arguments_by_request) != set(_HISTORICAL_AUDIT_UNKNOWN)):
            raise AgentConflict("historical audit argument map is incomplete")
        hashes: dict[str, str] = {}
        public_fields = {"run_id", "action", "outcome", "resource_type", "resource_id", "detail"}
        for request_id, arguments in arguments_by_request.items():
            expected = _HISTORICAL_AUDIT_UNKNOWN[request_id]
            if not isinstance(arguments, dict) or set(arguments) != public_fields:
                raise AgentConflict("historical audit arguments do not match the public audit shape")
            if (arguments.get("run_id") != _HISTORICAL_AUDIT_CHILD_RUN_ID
                    or arguments.get("action") != _HISTORICAL_AUDIT_ACTIONS[request_id][0]
                    or arguments.get("resource_type") != _HISTORICAL_AUDIT_ACTIONS[request_id][1]
                    or not isinstance(arguments.get("outcome"), str)):
                raise AgentConflict("historical audit arguments target another run or action")
            try:
                _entity_id(arguments["run_id"], field="run_id", prefix="agent_run")
                _text(arguments["action"], field="action", max_length=128)
                _text(arguments["outcome"], field="outcome", max_length=64)
                _text(arguments["resource_type"], field="resource_type", max_length=64)
                _text(arguments["resource_id"], field="resource_id", max_length=128)
                digest, _ = _canonical_acp_arguments(arguments)
                detail, _ = _audit_detail_object(arguments["detail"], field="detail")
                _reject_reserved_acp_control(detail)
            except (TypeError, ValueError, RecursionError) as exc:
                raise AgentConflict("historical audit arguments fail ordinary audit validation") from exc
            if not hmac.compare_digest(digest, expected[2]):
                raise AgentConflict("historical audit arguments differ from the extracted original")
            hashes[request_id] = digest
        return hashes

    @staticmethod
    def _historical_terminal_event() -> tuple[dict[str, Any], dict[str, Any]]:
        """Project the saved native terminal event through the shared lifecycle contract."""
        try:
            event = project_lifecycle_event(
                _HISTORICAL_TERMINAL_SOURCE_EVENT,
                _HISTORICAL_AUDIT_SESSION_ID,
                _HISTORICAL_AUDIT_TRACE_ID,
            )
            if (event is None or event.get("root_run_id") != _HISTORICAL_AUDIT_ROOT_ID
                    or event.get("sequence") != 167 or event.get("outcome") != "completed"):
                raise ValueError("the fixed terminal event did not project to its recorded Root")
            return event, lifecycle_receipt(event)
        except (TypeError, ValueError, KeyError) as exc:
            raise AgentConflict("the saved historical terminal event is not a valid lifecycle receipt") from exc

    def _historical_audit_snapshot(
        self,
        connection: Any,
        *,
        arguments_by_request: object,
        allow_closed: bool = False,
        lock_claims: bool = False,
    ) -> dict[str, Any]:
        """Read and validate the frozen DB preimage used by both prepare and finalize."""
        from .domain_call_admission import (
            DomainCallEvidenceMixin,
            _acp_binding_fields,
            _canonical_acp_arguments,
            acp_binding_sha256,
        )

        argument_hashes = self._historical_audit_arguments(arguments_by_request)
        root_id = _HISTORICAL_AUDIT_ROOT_ID
        root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root",
                         {"root": root_id})
        if root is None:
            raise AgentNotFound("fixed historical runtime Root is absent")
        expected_root_identity = {
            "root_run_id": root_id,
            "owner_principal": _HISTORICAL_AUDIT_OWNER,
            "workspace_id": _HISTORICAL_AUDIT_WORKSPACE_ID,
            "session_id": _HISTORICAL_AUDIT_SESSION_ID,
            "trace_id": _HISTORICAL_AUDIT_TRACE_ID,
            "authority_boot_id": _HISTORICAL_AUDIT_BOOT_ID,
        }
        if any(root.get(key) != value for key, value in expected_root_identity.items()):
            raise AgentConflict("fixed historical Root identity changed")
        if allow_closed:
            if (root.get("status") != "completed" or root.get("authority_status") != "closed"
                    or root.get("terminal_sequence") != 167):
                raise AgentConflict("historical Root is not closed by the exact completed event")
        elif (root.get("status") != "active" or root.get("authority_status") != "active"
              or root.get("terminal_sequence") is not None):
            raise AgentConflict("historical Root is no longer active and unclosed")

        workspace_identity = fetch_one(connection, """SELECT
                u.user_id,u.username,u.status AS user_status,
                w.workspace_id,w.owner_user_id,w.kind,w.status AS workspace_status,w.reset_id,
                m.role AS membership_role,m.status AS membership_status
            FROM workspaces w
            JOIN users u ON u.user_id=w.owner_user_id
            JOIN workspace_memberships m ON m.workspace_id=w.workspace_id AND m.user_id=u.user_id
            WHERE w.workspace_id=:workspace AND u.username=:owner""",
            {"workspace": root["workspace_id"], "owner": root["owner_principal"]})
        if (workspace_identity is None
                or workspace_identity.get("kind") != "personal"
                or workspace_identity.get("user_status") != "active"
                or workspace_identity.get("workspace_status") != "active"
                or workspace_identity.get("membership_role") != "owner"
                or workspace_identity.get("membership_status") != "active"
                or workspace_identity.get("reset_id") is not None
                or workspace_identity.get("username") != root["owner_principal"]
                or workspace_identity.get("owner_user_id") != workspace_identity.get("user_id")):
            raise AgentConflict("active personal workspace ownership is not exact")

        conversation_sql = """SELECT conversation_id,owner_principal,runtime_session_id,trace_id,status
            FROM product_conversations WHERE conversation_id=:conversation"""
        if lock_claims:
            # Prepare remains read-only; during finalize, hold the public row stable
            # while the terminal proof and Root close commit.
            conversation_sql += " FOR SHARE"
        conversation = fetch_one(
            connection,
            conversation_sql,
            {"conversation": _HISTORICAL_AUDIT_CONVERSATION_ID},
        )
        if (conversation is None
                or conversation.get("conversation_id") != _HISTORICAL_AUDIT_CONVERSATION_ID
                or conversation.get("owner_principal") != root["owner_principal"]
                or conversation.get("runtime_session_id") != root["session_id"]
                or conversation.get("trace_id") != root["trace_id"]
                or conversation.get("status") != "active"):
            raise AgentConflict("historical public conversation identity or status changed")

        runs = execute(connection, """SELECT * FROM agent_runs
            WHERE root_run_id=:root ORDER BY run_id""", {"root": root_id})
        if ({row.get("run_id") for row in runs} != {
                _HISTORICAL_AUDIT_ROOT_RUN_ID, _HISTORICAL_AUDIT_CHILD_RUN_ID}
                or len(runs) != 2):
            raise AgentConflict("historical AgentRun set changed")
        runs_by_id = {row["run_id"]: row for row in runs}
        parent_run = runs_by_id[_HISTORICAL_AUDIT_ROOT_RUN_ID]
        child_run = runs_by_id[_HISTORICAL_AUDIT_CHILD_RUN_ID]
        generation = parent_run.get("dsh_run_id")
        actor = parent_run.get("actor_principal")
        expected_actor = f"byq-product-agent-{_HISTORICAL_AUDIT_SESSION_ID}"
        if (not isinstance(generation, str)
                or re.fullmatch(r"generation-[0-9a-f]{32}", generation) is None
                or actor != expected_actor
                or any(row.get("owner_principal") != root["owner_principal"]
                       or row.get("actor_principal") != actor
                       or row.get("trace_id") != _HISTORICAL_AUDIT_TRACE_ID
                       or row.get("session_id") != _HISTORICAL_AUDIT_SESSION_ID
                       or row.get("dsh_run_id") != generation
                       or row.get("authority_boot_id") != _HISTORICAL_AUDIT_BOOT_ID
                       or row.get("root_run_id") != root_id for row in runs)
                or parent_run.get("parent_run_id") is not None
                or child_run.get("parent_run_id") != parent_run["run_id"]
                or parent_run.get("role_id") != _HISTORICAL_AUDIT_ROOT_ROLE
                or child_run.get("role_id") != _HISTORICAL_AUDIT_CHILD_ROLE
                or parent_run.get("runtime_registration_fingerprint")
                != _HISTORICAL_AUDIT_PARENT_REGISTRATION_FINGERPRINT
                or child_run.get("runtime_registration_fingerprint")
                != _HISTORICAL_AUDIT_CHILD_REGISTRATION_FINGERPRINT):
            raise AgentConflict("historical AgentRun scope or parentage changed")
        if allow_closed:
            if any(row.get("status") != "completed" or row.get("authority_status") != "closed"
                   for row in runs):
                raise AgentConflict("historical AgentRuns are not closed by the exact completed event")
        elif any(row.get("status") != "active" or row.get("authority_status") != "active"
                 for row in runs):
            raise AgentConflict("historical AgentRun authority is no longer active")

        scope = {
            "workspace_id": root["workspace_id"],
            "owner_principal": root["owner_principal"],
            "session_id": root["session_id"],
            "trace_id": root["trace_id"],
            "root_run_id": root_id,
            "runtime_boot_id": _HISTORICAL_AUDIT_BOOT_ID,
            "generation_id": generation,
        }
        native_rows = execute(connection, """SELECT * FROM agent_acp_native_agent_registrations
            WHERE root_run_id=:root ORDER BY origin,native_agent_session_id""", {"root": root_id})
        if len(native_rows) != 2:
            raise AgentConflict("historical native registration set changed")
        native_root_id = None
        native_by_agent: dict[str, dict[str, Any]] = {}
        for row in native_rows:
            if (row.get("owner_principal") != scope["owner_principal"]
                    or row.get("workspace_id") != scope["workspace_id"]
                    or row.get("actor_principal") != actor
                    or row.get("session_id") != scope["session_id"]
                    or row.get("trace_id") != scope["trace_id"]
                    or row.get("dsh_run_id") != generation
                    or row.get("runtime_boot_id") != scope["runtime_boot_id"]
                    or row.get("status") != "bound"
                    or row.get("native_root_session_id") != _HISTORICAL_AUDIT_NATIVE_ROOT_ID):
                raise AgentConflict("historical native registration scope changed")
            identity = {
                "root_run_id": row["root_run_id"],
                "runtime_boot_id": row["runtime_boot_id"],
                "native_root_session_id": row["native_root_session_id"],
                "native_agent_session_id": row["native_agent_session_id"],
                "native_parent_session_id": row["native_parent_session_id"],
                "origin": row["origin"],
                "depth": row["depth"],
            }
            native_scope = {"owner": scope["owner_principal"], "workspace": scope["workspace_id"],
                            "actor": actor, "session": scope["session_id"],
                            "trace": scope["trace_id"], "generation": generation}
            expected_binding = {
                "schema_version": "byq-acp-agent-bind-receipt.v1",
                "root_run_id": identity["root_run_id"],
                "runtime_boot_id": identity["runtime_boot_id"],
                "native_agent_session_id": identity["native_agent_session_id"],
                "native_parent_session_id": identity["native_parent_session_id"],
                "agent_run_id": row["agent_run_id"],
                "parent_run_id": row["parent_run_id"],
                "origin": identity["origin"], "depth": identity["depth"], "status": "bound",
                "binding_sha256": acp_binding_sha256(_acp_binding_fields(
                    identity, native_scope, agent_run_id=row["agent_run_id"],
                    parent_run_id=row["parent_run_id"],
                )),
            }
            if row.get("receipt_json") != expected_binding:
                raise AgentConflict("historical native registration receipt is invalid")
            if row["origin"] == "root":
                if (row["depth"] != 0
                        or row["native_agent_session_id"] != _HISTORICAL_AUDIT_NATIVE_ROOT_ID
                        or row["parent_run_id"] is not None
                        or row["agent_run_id"] != parent_run["run_id"]):
                    raise AgentConflict("historical native root binding changed")
                native_root_id = row["native_agent_session_id"]
            elif row["origin"] == "subagent":
                if (row["depth"] != 1
                        or row["native_agent_session_id"] != _HISTORICAL_AUDIT_NATIVE_CHILD_ID
                        or row["native_parent_session_id"] != _HISTORICAL_AUDIT_NATIVE_ROOT_ID
                        or row["parent_run_id"] != parent_run["run_id"]
                        or row["agent_run_id"] != child_run["run_id"]):
                    raise AgentConflict("historical native child binding changed")
            else:
                raise AgentConflict("historical native registration origin is invalid")
            native_by_agent[row["native_agent_session_id"]] = row
        if native_root_id != _HISTORICAL_AUDIT_NATIVE_ROOT_ID:
            raise AgentConflict("historical native root session is absent")

        authority_receipt = fetch_one(connection, """SELECT boot_id,epoch,receipt_json
            FROM agent_runtime_authority_boot_receipts WHERE boot_id=:boot""",
            {"boot": _HISTORICAL_AUDIT_BOOT_ID})
        authority_receipt_body = (authority_receipt.get("receipt_json")
                                  if authority_receipt is not None else None)
        if (authority_receipt is None or authority_receipt.get("epoch") != _HISTORICAL_AUTHORITY_EPOCH
                or not isinstance(authority_receipt_body, dict)
                or authority_receipt_body.get("boot_id") != _HISTORICAL_AUDIT_BOOT_ID
                or authority_receipt_body.get("authority_epoch") != _HISTORICAL_AUTHORITY_EPOCH):
            raise AgentConflict("historical runtime authority receipt changed")
        if not allow_closed:
            current_authority = self._current_authority_row(connection)
            if (current_authority is None
                    or current_authority.get("boot_id") != _HISTORICAL_AUDIT_BOOT_ID
                    or current_authority.get("epoch") != _HISTORICAL_AUTHORITY_EPOCH
                    or current_authority.get("receipt_json", {}).get("status") != "current"):
                raise AgentConflict("historical runtime boot is no longer current")

        from .domain_call_admission import _historical_audit_unknown_coverage

        ingress_rows = execute(connection, """SELECT * FROM agent_acp_tool_ingress_observations
            WHERE root_run_id=:root ORDER BY sequence""", {"root": root_id})
        if len(ingress_rows) != len(_HISTORICAL_AUDIT_INGRESS):
            raise AgentConflict("historical ingress set changed")
        unknown_rows: list[dict[str, Any]] = []
        for row, (sequence, request_id, tool_name, event_sha256) in zip(
                ingress_rows, _HISTORICAL_AUDIT_INGRESS, strict=True):
            event, expected_receipt = DomainCallEvidenceMixin._acp_audit_ingress_event_and_receipt(row)
            registration = native_by_agent.get(row.get("native_agent_session_id"))
            if (row.get("sequence") != sequence or row.get("mcp_request_id") != request_id
                    or row.get("tool_name") != tool_name or row.get("event_sha256") != event_sha256
                    or row.get("receipt_json") != expected_receipt
                    or acp_binding_sha256(event) != event_sha256
                    or row.get("owner_principal") != scope["owner_principal"]
                    or row.get("workspace_id") != scope["workspace_id"]
                    or row.get("actor_principal") != actor
                    or row.get("session_id") != scope["session_id"]
                    or row.get("trace_id") != scope["trace_id"]
                    or row.get("dsh_run_id") != generation
                    or row.get("runtime_boot_id") != scope["runtime_boot_id"]
                    or row.get("native_root_session_id") != native_root_id
                    or row.get("root_run_id") != root_id
                    or registration is None
                    or row.get("origin") != registration.get("origin")
                    or row.get("depth") != registration.get("depth")
                    or row.get("native_parent_session_id") != registration.get("native_parent_session_id")
                    or row.get("agent_run_id") != registration.get("agent_run_id")):
                raise AgentConflict("historical ingress identity or event hash changed")
            if request_id in _HISTORICAL_AUDIT_UNKNOWN:
                if (row.get("status") != "unknown" or not isinstance(row.get("settlement_json"), dict)
                        or row.get("arguments_sha256") != argument_hashes.get(request_id)
                        or row.get("arguments_sha256") != _HISTORICAL_AUDIT_UNKNOWN[request_id][2]):
                    raise AgentConflict("selected historical audit ingress is not the exact unknown")
                arguments = arguments_by_request[request_id]
                if arguments.get("run_id") != row.get("agent_run_id"):
                    raise AgentConflict("selected audit argument targets a different AgentRun")
                unknown_rows.append(row)
            elif row.get("status") != "settled" or not isinstance(row.get("settlement_json"), dict):
                raise AgentConflict("another pending or unknown ingress prevents reconciliation")
        if len(unknown_rows) != 2:
            raise AgentConflict("historical audit unknown count changed")

        ingress_digest = _historical_ingress_rows_sha256(ingress_rows)
        receipts = execute(connection, """SELECT * FROM agent_runtime_registrations
            WHERE root_run_id=:root ORDER BY registration_fingerprint""", {"root": root_id})
        # The ACP child has its own pinned AgentRun fingerprint, but its native
        # registration binds it to the existing Root and creates no second row here.
        if (len(receipts) != 1
                or receipts[0].get("registration_fingerprint")
                != _HISTORICAL_AUDIT_PARENT_REGISTRATION_FINGERPRINT
                or receipts[0].get("root_run_id") != root_id):
            raise AgentConflict("historical runtime registration set changed")

        claims_sql = "SELECT * FROM agent_domain_call_claims WHERE root_run_id=:root ORDER BY claim_id"
        if lock_claims:
            claims_sql += " FOR UPDATE"
        claims = execute(connection, claims_sql, {"root": root_id})
        if claims:
            raise AgentConflict("historical Root has business domain claims")
        domain_observations = execute(connection, """SELECT * FROM agent_acp_domain_call_observations
            WHERE root_run_id=:root ORDER BY sequence""", {"root": root_id})
        domain_evidence = execute(connection, """SELECT * FROM agent_domain_call_evidence
            WHERE root_run_id=:root ORDER BY sequence""", {"root": root_id})
        correction_buckets = execute(connection, """SELECT * FROM agent_domain_correction_buckets
            WHERE root_run_id=:root ORDER BY task_id,action""", {"root": root_id})
        if domain_observations or domain_evidence or correction_buckets:
            raise AgentConflict("historical Root has unclassified business domain-call evidence")

        approvals = execute(connection, """SELECT * FROM agent_approvals
            WHERE run_id IN (:parent,:child) ORDER BY run_id,approval_id""",
            {"parent": parent_run["run_id"], "child": child_run["run_id"]})
        audit_rows = execute(connection, """SELECT * FROM agent_audit
            WHERE run_id IN (:parent,:child) ORDER BY run_id,created_at,audit_id""",
            {"parent": parent_run["run_id"], "child": child_run["run_id"]})
        proof_id = historical_audit_reconciliation_id(root_id)
        if any(row.get("audit_id") == proof_id for row in audit_rows):
            _historical_reconciliation_row(connection, root_id)
            if not allow_closed:
                raise AgentConflict("reserved reconciliation proof exists before Root closure")
        filtered_audit_rows = []
        terminal_binding_audits = []
        for row in audit_rows:
            if row.get("audit_id") == proof_id:
                continue
            terminal_binding_audit = (
                row.get("action") == "runtime_turn_binding"
                and row.get("outcome") == "completed"
                and row.get("resource_type") == "runtime_turn"
                and row.get("resource_id") == root_id
                and row.get("detail_json") == {"root_run_id": root_id, "terminal_sequence": 167}
            )
            if terminal_binding_audit:
                if not allow_closed:
                    raise AgentConflict("historical terminal audit already exists before reconciliation")
                terminal_binding_audits.append(row)
                continue
            filtered_audit_rows.append(row)
        if allow_closed and (
                len(terminal_binding_audits) != 2
                or {row.get("run_id") for row in terminal_binding_audits}
                != {_HISTORICAL_AUDIT_ROOT_RUN_ID, _HISTORICAL_AUDIT_CHILD_RUN_ID}):
            raise AgentConflict("historical close audit evidence is incomplete or changed")

        runtime_receipts = execute(connection, """SELECT * FROM agent_runtime_receipts
            WHERE owner_principal=:owner AND workspace_id=:workspace
              AND session_id=:session ORDER BY sequence""",
            {"owner": scope["owner_principal"], "workspace": scope["workspace_id"],
             "session": scope["session_id"]})
        terminal_event, terminal_receipt = self._historical_terminal_event()
        stable_runtime_receipts = []
        terminal_runtime_receipts = []
        for row in runtime_receipts:
            if row.get("trace_id") != scope["trace_id"]:
                raise AgentConflict("historical session contains a receipt from another trace")
            if row.get("sequence") == terminal_receipt["sequence"]:
                if row.get("receipt_json") != terminal_receipt:
                    raise AgentConflict("historical terminal receipt sequence is already occupied")
                if not allow_closed:
                    raise AgentConflict("historical terminal receipt exists before reconciliation")
                terminal_runtime_receipts.append(row)
                continue
            stable_runtime_receipts.append(row)

        if allow_closed:
            if (len(terminal_runtime_receipts) != 1
                    or root.get("terminal_event_sha256") != terminal_receipt["event_sha256"]
                    or root.get("terminal_acp_ingress_sequence") != len(ingress_rows)
                    or root.get("terminal_unknown_claim_count") != 0
                    or root.get("terminal_unknown_claims_sha256") != acp_binding_sha256({
                        "schema_version": "byq-acp-unknown-claims.v1",
                        "root_run_id": root_id,
                        "claims": [],
                    })):
                raise AgentConflict("closed historical Root terminal evidence changed")
            terminal_evidence = self._acp_terminal_evidence_snapshot(connection, root_id)
            if any(root.get(key) != value for key, value in terminal_evidence.items()):
                raise AgentConflict("closed historical Root ingress or claim preimage changed")
        else:
            terminal_evidence = None

        snapshot_root = {key: value for key, value in root.items()
                         if key not in _HISTORICAL_SNAPSHOT_MUTABLE_ROOT_FIELDS}
        snapshot_runs = [{key: value for key, value in row.items()
                          if key not in _HISTORICAL_SNAPSHOT_MUTABLE_RUN_FIELDS}
                         for row in runs]
        snapshot = {
            "schema_version": _HISTORICAL_BACKEND_SNAPSHOT_SCHEMA,
            "scope": scope,
            "native_root_session_id": native_root_id,
            "workspace_identity": workspace_identity,
            "conversation": conversation,
            "runtime_authority_boot_receipt": authority_receipt,
            "root": snapshot_root,
            "agent_runs": snapshot_runs,
            "native_registrations": native_rows,
            "runtime_registrations": receipts,
            "original_ingress_rows": ingress_rows,
            "domain_call_observations": domain_observations,
            "domain_call_evidence": domain_evidence,
            "domain_correction_buckets": correction_buckets,
            "domain_claims": claims,
            "approvals": approvals,
            "audit_rows": filtered_audit_rows,
            "runtime_lifecycle_receipts": stable_runtime_receipts,
            "arguments_sha256": argument_hashes,
            "terminal_event_receipt": terminal_receipt,
        }
        return {
            "scope": scope,
            "native_root_session_id": native_root_id,
            "snapshot_sha256": acp_binding_sha256(snapshot),
            "snapshot": snapshot,
            "root": root,
            "runs": runs,
            "native_registrations": native_rows,
            "ingress_rows": ingress_rows,
            "unknown_rows": unknown_rows,
            "terminal_event": terminal_event,
            "terminal_receipt": terminal_receipt,
        }

    def prepare_historical_audit_reconciliation(
        self,
        *,
        arguments_by_request: object,
    ) -> dict[str, object]:
        """Return the fixed seven-field Backend scope and its repeatable snapshot hash."""
        with self._transaction() as connection:
            connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            frozen = self._historical_audit_snapshot(
                connection,
                arguments_by_request=arguments_by_request,
            )
        return {
            "schema_version": _HISTORICAL_BACKEND_SCOPE_SCHEMA,
            "scope": frozen["scope"],
            "native_root_session_id": frozen["native_root_session_id"],
            "backend_snapshot_sha256": frozen["snapshot_sha256"],
        }

    @staticmethod
    def _local_validation_frozen_snapshot(connection: Any, root_run_id: str,
                                          task_id: str, idempotency_key: str) -> dict[str, Any]:
        """Hash the complete Root-local admission and settlement preimage."""
        tables = (
            ("agent_runtime_turns", "root_run_id", "root_run_id"),
            ("agent_runs", "root_run_id", "run_id"),
            ("agent_runtime_registrations", "root_run_id", "registration_fingerprint"),
            ("agent_acp_native_agent_registrations", "root_run_id", "native_agent_session_id"),
            ("agent_acp_tool_ingress_observations", "root_run_id", "mcp_request_id"),
            ("agent_acp_domain_call_observations", "root_run_id", "mcp_request_id"),
            ("agent_domain_call_evidence", "root_run_id", "owner_principal,workspace_id,session_id,sequence"),
            ("agent_domain_call_claims", "root_run_id", "claim_id"),
        )
        snapshot: dict[str, Any] = {"schema_version": "byq-local-validation-backend-snapshot.v1",
                                    "root_run_id": root_run_id}
        for table, column, order in tables:
            rows = execute(connection, f"SELECT * FROM {table} WHERE {column}=:root ORDER BY {order}",
                           {"root": root_run_id})
            snapshot[table] = [{key: (value.isoformat() if isinstance(value, datetime) else value)
                                for key, value in row.items()} for row in rows]
        audit_rows = execute(connection, """SELECT a.* FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
            WHERE r.root_run_id=:root AND a.audit_id<>:reservation_id ORDER BY a.audit_id""",
            {"root": root_run_id, "reservation_id": local_validation_reconciliation_audit_id(root_run_id)})
        snapshot["agent_audit"] = [{key: (value.isoformat() if isinstance(value, datetime) else value)
                                    for key, value in row.items()} for row in audit_rows]
        task = fetch_one(connection, "SELECT * FROM research_tasks WHERE task_id=:task",
                         {"task": task_id})
        artifact = fetch_one(connection, """SELECT * FROM artifacts
            WHERE task_id=:task AND idempotency_key=:key""", {"task": task_id, "key": idempotency_key})
        submission = fetch_one(connection, """SELECT * FROM artifact_submission_receipts
            WHERE task_id=:task AND idempotency_key=:key""", {"task": task_id, "key": idempotency_key})
        submitted_artifact = (fetch_one(connection, "SELECT * FROM artifacts WHERE artifact_id=:id",
                                        {"id": submission["artifact_id"]}) if submission is not None else None)
        snapshot["local_validation_business_facts"] = {
            "task": task,
            "artifact_by_key": artifact,
            "submission_receipt_by_key": submission,
            "receipt_artifact": submitted_artifact,
        }
        for key, value in snapshot["local_validation_business_facts"].items():
            if isinstance(value, dict):
                snapshot["local_validation_business_facts"][key] = {
                    name: (item.isoformat() if isinstance(item, datetime) else item)
                    for name, item in value.items()
                }
        return snapshot

    def prepare_local_validation_reconciliation(self, root_run_id: object) -> dict[str, object]:
        """Persist an immutable exact-Root fence for one fully proved validation unknown."""
        if not isinstance(root_run_id, str) or re.fullmatch(r"[0-9a-f]{32}", root_run_id) is None:
            raise AgentConflict("local validation Root id is invalid")
        audit_id = local_validation_reconciliation_audit_id(root_run_id)
        gate_engine = getattr(self, "runtime_authority_guard_engine", None)
        if gate_engine is None:
            raise AgentPersistenceError("local validation writer gate is unavailable")
        with transaction(gate_engine) as gate_connection:
            gate_connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
            self._lifecycle_lock(gate_connection, "runtime-authority:agent-writers")
            with self._transaction() as connection:
                connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
                self._lifecycle_lock(connection, "runtime-authority:current")
                root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root",
                                 {"root": root_run_id})
                if root is None:
                    raise AgentNotFound("local validation Root is absent")
                self._lifecycle_lock(connection, "workspace-reset|" + root["workspace_id"])
                self._require_lifecycle_workspace(connection, root["owner_principal"], root["workspace_id"])
                ingress = execute(connection, """SELECT * FROM agent_acp_tool_ingress_observations
                    WHERE root_run_id=:root ORDER BY mcp_request_id""", {"root": root_run_id})
                requests = sorted(row["mcp_request_id"] for row in ingress)
                for request_id in requests:
                    self._lifecycle_lock(connection, "acp-mcp-request:" + request_id)
                if requests:
                    execute(connection, """SELECT mcp_request_id FROM agent_acp_tool_ingress_observations
                        WHERE root_run_id=:root ORDER BY mcp_request_id FOR UPDATE""",
                        {"root": root_run_id})
                self._lifecycle_lock(connection, "root:" + root_run_id)
                root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root FOR UPDATE",
                                 {"root": root_run_id})
                locked_ingress = execute(connection, """SELECT * FROM agent_acp_tool_ingress_observations
                    WHERE root_run_id=:root ORDER BY mcp_request_id FOR UPDATE""", {"root": root_run_id})
                locked_requests = [row["mcp_request_id"] for row in locked_ingress]
                if locked_requests != requests:
                    raise AgentConflict("local validation ingress set changed while acquiring Root locks")
                ingress = locked_ingress
                runs = execute(connection, """SELECT run_id FROM agent_runs WHERE root_run_id=:root
                    ORDER BY run_id FOR UPDATE""", {"root": root_run_id})
                registrations = execute(connection, """SELECT registration_fingerprint
                    FROM agent_runtime_registrations WHERE root_run_id=:root ORDER BY registration_fingerprint""",
                    {"root": root_run_id})
                for registration in registrations:
                    self._lifecycle_lock(connection, "registration:" + registration["registration_fingerprint"])
                execute(connection, """SELECT native_agent_session_id FROM agent_acp_native_agent_registrations
                    WHERE root_run_id=:root ORDER BY native_agent_session_id FOR UPDATE""",
                    {"root": root_run_id})
                existing = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id""",
                    {"id": audit_id})
                if existing is not None:
                    prior = _local_validation_reservation_from_audit_row(existing, root_run_id)
                    if prior is None:
                        raise AgentConflict("local validation reservation is malformed")
                    final_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id,
                            r.owner_principal AS audit_owner_principal,r.session_id AS audit_session_id,
                            r.trace_id AS audit_trace_id,t.workspace_id AS audit_workspace_id,
                            t.session_id AS turn_session_id,t.trace_id AS turn_trace_id
                        FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                        JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                        WHERE a.audit_id=:id""", {"id": _local_validation_final_audit_id(root_run_id, "terminal")})
                    if final_row is not None:
                        final = _local_validation_final_from_audit_row(final_row, root_run_id)
                        if (final is None or root.get("authority_status") != "closed"
                                or root.get("status") not in {"completed", "failed", "cancelled", "interrupted"}
                                or final["reservation_sha256"] != prior["reservation_sha256"]
                                or final["claim_id"] != prior["claim_id"]
                                or final["task_id"] != prior["task_id"]
                                or final["scope"]["runtime_boot_id"] != prior["authority_boot_id"]
                                or final["scope"]["owner_principal"] != prior["scope"]["owner_principal"]
                                or final["scope"]["workspace_id"] != prior["scope"]["workspace_id"]
                                or final["scope"]["session_id"] != prior["scope"]["session_id"]
                                or final["scope"]["trace_id"] != prior["scope"]["trace_id"]
                                or final["scope"]["generation_id"] != prior["scope"]["generation"]
                                or final_row.get("audit_root_run_id") != root_run_id
                                or final_row.get("audit_owner_principal") != prior["scope"]["owner_principal"]
                                or final_row.get("audit_session_id") != prior["scope"]["session_id"]
                                or final_row.get("audit_trace_id") != prior["scope"]["trace_id"]
                                or final_row.get("audit_workspace_id") != prior["scope"]["workspace_id"]
                                or final_row.get("turn_session_id") != prior["scope"]["session_id"]
                                or final_row.get("turn_trace_id") != prior["scope"]["trace_id"]):
                            raise AgentConflict("local validation finalized retry differs from its reservation")
                        return prior
                    execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))", {
                        "scope": f"research-artifact|{prior['task_id']}|{prior['idempotency_key']}"})
                    fetch_one(connection, "SELECT task_id FROM research_tasks WHERE task_id=:task FOR UPDATE",
                              {"task": prior["task_id"]})
                    fetch_one(connection, """SELECT artifact_id FROM artifacts
                        WHERE task_id=:task AND idempotency_key=:key FOR UPDATE""", {
                        "task": prior["task_id"], "key": prior["idempotency_key"]})
                    submission = fetch_one(connection, """SELECT artifact_id FROM artifact_submission_receipts
                        WHERE task_id=:task AND idempotency_key=:key FOR UPDATE""", {
                        "task": prior["task_id"], "key": prior["idempotency_key"]})
                    if submission is not None:
                        fetch_one(connection, "SELECT artifact_id FROM artifacts WHERE artifact_id=:id FOR UPDATE",
                                  {"id": submission["artifact_id"]})
                    current_snapshot = self._local_validation_frozen_snapshot(
                        connection, root_run_id, prior["task_id"], prior["idempotency_key"])
                    if prior["snapshot_sha256"] != acp_binding_sha256(current_snapshot):
                        raise AgentConflict("local validation reservation snapshot changed after fencing")
                    return prior
                authority = self._current_authority_row(connection)
                if (root.get("status") != "active" or root.get("authority_status") != "active"
                        or authority is None or root.get("authority_boot_id") != authority.get("boot_id")):
                    raise AgentConflict("local validation Root is not active under current authority")
                unknown_ingress = [row for row in ingress if row["status"] == "unknown"]
                if len(unknown_ingress) != 1 or any(row["status"] not in {"settled", "unknown"}
                                                    for row in ingress):
                    raise AgentConflict("local validation reconciliation requires one unknown and no other pending ingress")
                selected = unknown_ingress[0]
                if selected["tool_name"] != "byq_strategy_validate" or not isinstance(selected.get("settlement_json"), dict):
                    raise AgentConflict("unknown ingress is not the exact local strategy validation action")
                obs = fetch_one(connection, """SELECT * FROM agent_acp_domain_call_observations
                    WHERE mcp_request_id=:request AND root_run_id=:root FOR UPDATE""",
                    {"request": selected["mcp_request_id"], "root": root_run_id})
                if obs is None:
                    raise AgentConflict("local validation unknown lacks one exact domain observation and claim")
                claims = execute(connection, """SELECT * FROM agent_domain_call_claims
                    WHERE root_run_id=:root AND task_id=:task AND action=:action
                      AND idempotency_key=:key AND request_sha256=:request_sha
                      AND input_sha256=:input_sha AND evidence_sequence=:sequence
                      AND agent_run_id=:agent_run ORDER BY claim_id FOR UPDATE""", {
                    "root": root_run_id, "task": obs["task_id"], "action": obs["action"],
                    "key": obs["idempotency_key"], "request_sha": obs["request_sha256"],
                    "input_sha": obs["input_sha256"], "sequence": obs["evidence_sequence"],
                    "agent_run": obs["agent_run_id"]})
                if len(claims) != 1 or claims[0]["status"] == "claimed":
                    raise AgentConflict("local validation unknown lacks one callback-entered exact claim")
                claim = claims[0]
                unresolved_claims = execute(connection, """SELECT claim_id FROM agent_domain_call_claims
                    WHERE root_run_id=:root AND status IN ('claimed','executing')
                    ORDER BY claim_id FOR UPDATE""", {"root": root_run_id})
                if any(row["claim_id"] != claim["claim_id"] for row in unresolved_claims):
                    raise AgentConflict("another unknown domain claim prevents local validation reconciliation")
                evidence_row = fetch_one(connection, """SELECT * FROM agent_domain_call_evidence
                    WHERE owner_principal=:owner AND workspace_id=:workspace AND session_id=:session
                      AND trace_id=:trace AND sequence=:sequence AND root_run_id=:root
                      AND agent_run_id=:agent_run AND task_id=:task AND action=:action
                      AND idempotency_key=:key AND request_sha256=:request_sha
                      AND input_sha256=:input_sha AND generation=:generation FOR SHARE""", {
                    "owner": obs["owner_principal"], "workspace": obs["workspace_id"],
                    "session": obs["session_id"], "trace": obs["trace_id"],
                    "sequence": obs["evidence_sequence"], "root": root_run_id,
                    "agent_run": obs["agent_run_id"], "task": obs["task_id"],
                    "action": obs["action"], "key": obs["idempotency_key"],
                    "request_sha": obs["request_sha256"], "input_sha": obs["input_sha256"],
                    "generation": obs["dsh_run_id"]})
                if evidence_row is None:
                    raise AgentConflict("local validation unknown lacks its exact evidence row")
                callback_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id,
                        r.owner_principal AS audit_owner_principal,r.actor_principal AS audit_actor_principal,
                        t.workspace_id AS audit_workspace_id FROM agent_audit a
                    JOIN agent_runs r ON r.run_id=a.run_id
                    JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id WHERE a.audit_id=:id FOR SHARE""",
                    {"id": local_validation_callback_exit_audit_id(claim["claim_id"])})
                callback = _local_validation_callback_exit_from_audit_row(callback_row, claim["claim_id"])
                run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:id FOR SHARE",
                                {"id": claim["agent_run_id"]})
                registration = fetch_one(connection, """SELECT * FROM agent_acp_native_agent_registrations
                    WHERE root_run_id=:root AND native_agent_session_id=:native_agent FOR UPDATE""",
                    {"root": root_run_id, "native_agent": obs["native_agent_session_id"]})
                observation_identity = ({key: obs[key] for key in (
                    "mcp_request_id", "owner_principal", "workspace_id", "actor_principal", "session_id",
                    "trace_id", "dsh_run_id", "runtime_boot_id", "root_run_id", "native_agent_session_id",
                    "sequence", "evidence_sequence", "agent_run_id", "task_id", "action",
                    "idempotency_key", "request_sha256", "input_sha256", "event_sha256", "receipt_json")}
                    if obs is not None else {})
                if (callback is None or claim["action"] != "byq_strategy_validate"
                        or callback["root_run_id"] != root_run_id
                        or callback["authority_boot_id"] != root.get("authority_boot_id")
                        or callback["scope"].get("owner_principal") != root.get("owner_principal")
                        or callback["scope"].get("workspace_id") != root.get("workspace_id")
                        or callback["scope"].get("session_id") != root.get("session_id")
                        or callback["scope"].get("trace_id") != root.get("trace_id")
                        or callback["scope"].get("actor_principal") != "byq-product-agent-" + root.get("session_id", "")
                        or callback["scope"].get("generation") != obs["dsh_run_id"]
                        or callback["mcp_request_id"] != selected["mcp_request_id"]
                        or callback["request_sha256"] != claim["request_sha256"]
                        or callback["input_sha256"] != claim["input_sha256"]
                        or evidence_row["sequence"] != claim["evidence_sequence"]
                        or evidence_row["receipt_json"] is None
                        or callback["evidence_sha256"] != acp_binding_sha256(evidence_row["evidence_json"])
                        or callback["observation_sha256"] != acp_binding_sha256(observation_identity)
                        or obs["agent_run_id"] != callback["agent_run_id"]
                        or obs["task_id"] != callback["task_id"]
                        or obs["action"] != callback["action"]
                        or obs["idempotency_key"] != callback["idempotency_key"]
                        or obs["request_sha256"] != callback["request_sha256"]
                        or obs["input_sha256"] != callback["input_sha256"]
                        or selected["runtime_boot_id"] != callback["authority_boot_id"]
                        or selected["owner_principal"] != callback["scope"]["owner_principal"]
                        or selected["workspace_id"] != callback["scope"]["workspace_id"]
                        or selected["session_id"] != callback["scope"]["session_id"]
                        or selected["trace_id"] != callback["scope"]["trace_id"]
                        or selected["dsh_run_id"] != callback["scope"]["generation"]
                        or selected["native_agent_session_id"] != obs["native_agent_session_id"]
                        or run is None or any(run.get(key) != value for key, value in {
                            "run_id": claim["agent_run_id"], "root_run_id": root_run_id,
                            "owner_principal": callback["scope"]["owner_principal"],
                            "workspace_id": callback["scope"]["workspace_id"],
                            "actor_principal": callback["scope"]["actor_principal"],
                            "session_id": callback["scope"]["session_id"],
                            "trace_id": callback["scope"]["trace_id"],
                            "dsh_run_id": callback["scope"]["generation"],
                            "authority_boot_id": callback["authority_boot_id"],
                        }.items())
                        or registration is None or registration.get("status") != "bound"
                        or any(registration.get(key) != value for key, value in {
                            "root_run_id": root_run_id,
                            "native_agent_session_id": obs["native_agent_session_id"],
                            "owner_principal": callback["scope"]["owner_principal"],
                            "workspace_id": callback["scope"]["workspace_id"],
                            "actor_principal": callback["scope"]["actor_principal"],
                            "session_id": callback["scope"]["session_id"],
                            "trace_id": callback["scope"]["trace_id"],
                            "dsh_run_id": callback["scope"]["generation"],
                            "runtime_boot_id": callback["authority_boot_id"],
                            "agent_run_id": claim["agent_run_id"],
                            "origin": selected["origin"], "depth": selected["depth"],
                            "native_root_session_id": selected["native_root_session_id"],
                            "native_parent_session_id": selected["native_parent_session_id"],
                        }.items())):
                    raise AgentConflict("callback-exit proof does not cover this exact unknown claim")
                if claim["status"] == "executing" and claim.get("result_json") is not None:
                    raise AgentConflict("executing local validation claim unexpectedly has a result")
                key_lock = f"research-artifact|{claim['task_id']}|{claim['idempotency_key']}"
                execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))", {"scope": key_lock})
                task = fetch_one(connection, "SELECT * FROM research_tasks WHERE task_id=:task FOR UPDATE",
                                 {"task": claim["task_id"]})
                if (task is None or task.get("owner_principal") != callback["scope"]["owner_principal"]
                        or task.get("workspace_id") != callback["scope"]["workspace_id"]
                        or task.get("trace_id") != callback["scope"]["trace_id"]):
                    raise AgentConflict("local validation ResearchTask differs from the exact claim scope")
                artifact = fetch_one(connection, """SELECT * FROM artifacts
                    WHERE task_id=:task AND idempotency_key=:key FOR UPDATE""",
                    {"task": claim["task_id"], "key": claim["idempotency_key"]})
                submission = fetch_one(connection, """SELECT * FROM artifact_submission_receipts
                    WHERE task_id=:task AND idempotency_key=:key FOR UPDATE""",
                    {"task": claim["task_id"], "key": claim["idempotency_key"]})
                receipt_artifact = (fetch_one(connection, "SELECT * FROM artifacts WHERE artifact_id=:id FOR UPDATE",
                    {"id": submission["artifact_id"]}) if submission is not None else None)
                if claim["status"] == "succeeded":
                    result = claim.get("result_json")
                    result_artifact = result.get("result", {}).get("artifact") if isinstance(result, dict) else None
                    if (artifact is None or submission is not None or not isinstance(result_artifact, dict)
                            or result_artifact.get("artifact_id") != artifact.get("artifact_id")
                            or artifact.get("status") != "validated"
                            or artifact.get("owner_principal") != callback["scope"]["owner_principal"]
                            or artifact.get("workspace_id") != callback["scope"]["workspace_id"]):
                        raise AgentConflict("committed validation claim lacks its exact validated Artifact result")
                elif claim["status"] == "correctable_failure":
                    result = claim.get("result_json")
                    if (artifact is not None or submission is not None or not isinstance(result, dict)
                            or result.get("state") != "correctable_failure"
                            or result.get("reason") != "domain_validation_failed"):
                        raise AgentConflict("validation rejection does not prove an empty original-key submission")
                elif claim["status"] == "executing":
                    if artifact is not None or submission is not None:
                        raise AgentConflict("uncommitted validation claim has an original-key Artifact side effect")
                else:
                    raise AgentConflict("local validation callback claim state is unsupported")
                snapshot = self._local_validation_frozen_snapshot(
                    connection, root_run_id, claim["task_id"], claim["idempotency_key"])
                snapshot_sha = acp_binding_sha256(snapshot)
                original_key_fact = {"task_id": claim["task_id"], "idempotency_key": claim["idempotency_key"],
                    "claim_status": claim["status"], "claim_result": claim.get("result_json"),
                    "business_facts": snapshot["local_validation_business_facts"]}
                original_key_sha = acp_binding_sha256(original_key_fact)
                claim_snapshot = next(row for row in snapshot["agent_domain_call_claims"]
                                      if row["claim_id"] == claim["claim_id"])
                registration_snapshot = next(row for row in snapshot["agent_acp_native_agent_registrations"]
                    if row["native_agent_session_id"] == obs["native_agent_session_id"])
                scope = callback["scope"]
                base = {"schema_version": _LOCAL_VALIDATION_RECONCILIATION_SCHEMA,
                    "root_run_id": root_run_id, "scope": scope,
                    "authority_boot_id": callback["authority_boot_id"], "claim_id": claim["claim_id"],
                    "task_id": claim["task_id"], "idempotency_key": claim["idempotency_key"],
                    "original_key_submission_sha256": original_key_sha,
                    "mcp_request_id": selected["mcp_request_id"],
                    "request_sha256": callback["request_sha256"], "input_sha256": callback["input_sha256"],
                    "event_sha256": selected["event_sha256"],
                    "settlement_sha256": acp_binding_sha256(selected["settlement_json"]),
                    "claim_sha256": acp_binding_sha256(claim_snapshot),
                    "registration_sha256": acp_binding_sha256(registration_snapshot),
                    "evidence_sha256": callback["evidence_sha256"],
                    "observation_sha256": callback["observation_sha256"],
                    "callback_exit_sha256": callback["receipt_sha256"], "snapshot_sha256": snapshot_sha}
                receipt = {**base, "reservation_sha256": acp_binding_sha256(base)}
                self._record_audit_row(run, action=_LOCAL_VALIDATION_RECONCILIATION_ACTION,
                    outcome=_LOCAL_VALIDATION_RECONCILIATION_OUTCOME, resource_type="runtime_root",
                    resource_id=root_run_id, detail={"acp_control": receipt}, connection=connection,
                    audit_id=audit_id)
                return receipt

    def finalize_local_validation_reconciliation(self, *, request: object, runtime_projection: object,
            product_control_key: bytes, operator_uid: int, operator_name: str) -> dict[str, Any]:
        """Atomically bind exact Runtime terminal evidence and signed cleanup to the fenced Root."""
        from packages.contracts.acp_operator_process_fence import validate_local_validation_projection
        if not isinstance(request, dict):
            raise AgentConflict("local validation close request is invalid")
        try:
            projection = validate_local_validation_projection(runtime_projection, request=request)
            operator_name = _principal(operator_name, field="operator_name")
        except (TypeError, ValueError) as exc:
            raise AgentConflict("local validation close evidence is malformed") from exc
        if type(operator_uid) is not int or not 0 <= operator_uid <= 2**31 - 1:
            raise AgentConflict("Engineering operator uid is invalid")
        raw_b64 = request["cleanup_receipt_raw_b64"]
        try:
            cleanup_raw = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        except (UnicodeError, ValueError, binascii.Error) as exc:
            raise AgentConflict("signed Product cleanup receipt is invalid") from exc
        if not cleanup_raw or base64.b64encode(cleanup_raw).decode("ascii") != raw_b64:
            raise AgentConflict("signed Product cleanup receipt is not canonical base64")
        cleanup_sha = hashlib.sha256(cleanup_raw).hexdigest()
        configured_hash = os.environ.get(_HISTORICAL_CONTROL_KEY_SHA_ENV)
        if (not isinstance(product_control_key, bytes) or not 32 <= len(product_control_key) <= 512
                or not isinstance(configured_hash, str) or _SHA256_PATTERN.fullmatch(configured_hash) is None
                or not hmac.compare_digest(hashlib.sha256(product_control_key).hexdigest(), configured_hash)):
            raise AgentConflict("Product control key does not match the Backend trust anchor")
        try:
            product_receipt = verify_product_cleanup_receipt(
                cleanup_raw, control_key=product_control_key, expected_scope=projection["scope"])
        except (TypeError, ValueError) as exc:
            raise AgentConflict("signed Product cleanup receipt failed exact-scope verification") from exc
        if product_receipt.get("cleanup") != "proven":
            raise AgentConflict("signed Product cleanup does not prove runner cleanup")
        root_id = request["root_run_id"]
        terminal = projection["terminal"]
        terminal_receipt = terminal["receipt"]
        gate_engine = getattr(self, "runtime_authority_guard_engine", None)
        if gate_engine is None:
            raise AgentPersistenceError("local validation writer gate is unavailable")
        with transaction(gate_engine) as gate_connection:
            gate_connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
            self._lifecycle_lock(gate_connection, "runtime-authority:agent-writers")
            with self._transaction() as connection:
                connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
                self._lifecycle_lock(connection, "runtime-authority:current")
                root_ref = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root",
                                     {"root": root_id})
                if root_ref is None:
                    raise AgentNotFound("local validation Root is absent")
                self._require_lifecycle_workspace(connection, root_ref["owner_principal"], root_ref["workspace_id"])
                ingress = execute(connection, """SELECT * FROM agent_acp_tool_ingress_observations
                    WHERE root_run_id=:root ORDER BY mcp_request_id""", {"root": root_id})
                request_ids = sorted(row["mcp_request_id"] for row in ingress)
                for request_id in request_ids:
                    self._lifecycle_lock(connection, "acp-mcp-request:" + request_id)
                if request_ids:
                    execute(connection, """SELECT mcp_request_id FROM agent_acp_tool_ingress_observations
                        WHERE root_run_id=:root ORDER BY mcp_request_id FOR UPDATE""", {"root": root_id})
                self._lifecycle_lock(connection, "root:" + root_id)
                root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root FOR UPDATE",
                                 {"root": root_id})
                final_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a LEFT JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id""",
                    {"id": _local_validation_final_audit_id(root_id, "terminal")})
                if final_row is not None:
                    prior = _local_validation_final_from_audit_row(final_row, root_id)
                    if (prior["terminal_event_receipt"] != terminal_receipt
                            or prior["runtime_projection_sha256"] != acp_binding_sha256(projection)
                            or prior["cleanup_receipt_sha256"] != cleanup_sha
                            or prior["operator_uid"] != operator_uid or prior["operator_name"] != operator_name):
                        raise AgentConflict("local validation terminal retry changed its exact proof")
                    retry_reservation_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                        FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id FOR SHARE""",
                        {"id": local_validation_reconciliation_audit_id(root_id)})
                    retry_reservation = _local_validation_reservation_from_audit_row(
                        retry_reservation_row, root_id)
                    disposition_row = fetch_one(connection, """SELECT action,outcome,resource_type,resource_id,detail_json
                        FROM agent_audit WHERE audit_id=:id FOR SHARE""",
                        {"id": _local_validation_final_audit_id(root_id, "disposition")})
                    disposition_receipt = (disposition_row.get("detail_json", {}).get("acp_control")
                        if disposition_row and isinstance(disposition_row.get("detail_json"), dict) else None)
                    disposition_fields = {"schema_version", "root_run_id", "reservation_sha256", "claim_id",
                        "task_id", "idempotency_key_sha256", "disposition", "source_rows_sha256", "receipt_sha256"}
                    disposition_base = ({key: value for key, value in disposition_receipt.items()
                        if key != "receipt_sha256"} if isinstance(disposition_receipt, dict) else {})
                    if (retry_reservation is None
                            or retry_reservation["reservation_sha256"] != prior["reservation_sha256"]
                            or disposition_row is None or disposition_row["action"] != _LOCAL_VALIDATION_DISPOSITION_ACTION
                            or disposition_row["resource_type"] != "runtime_root"
                            or disposition_row["resource_id"] != root_id
                            or not isinstance(disposition_receipt, dict)
                            or set(disposition_receipt) != disposition_fields
                            or disposition_receipt.get("schema_version") != _LOCAL_VALIDATION_DISPOSITION_SCHEMA
                            or not hmac.compare_digest(acp_binding_sha256(disposition_base),
                                                       str(disposition_receipt.get("receipt_sha256")))
                            or disposition_receipt.get("receipt_sha256") != prior["disposition_sha256"]
                            or disposition_receipt.get("root_run_id") != root_id
                            or disposition_receipt.get("claim_id") != prior["claim_id"]
                            or disposition_receipt.get("task_id") != prior["task_id"]
                            or disposition_receipt.get("reservation_sha256") != prior["reservation_sha256"]
                            or disposition_receipt.get("source_rows_sha256") != prior["source_rows_sha256"]
                            or disposition_receipt.get("disposition") != prior["disposition"]
                            or disposition_row["outcome"] != prior["disposition"]):
                        raise AgentConflict("local validation terminal retry lost its reservation or disposition")
                    retry_claim = fetch_one(connection, "SELECT * FROM agent_domain_call_claims WHERE claim_id=:id FOR UPDATE",
                                            {"id": prior["claim_id"]})
                    if retry_claim is None:
                        raise AgentConflict("local validation terminal retry lost its claim")
                    execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))", {
                        "scope": f"research-artifact|{prior['task_id']}|{retry_claim['idempotency_key']}"})
                    fetch_one(connection, "SELECT task_id FROM research_tasks WHERE task_id=:id FOR UPDATE",
                              {"id": prior["task_id"]})
                    fetch_one(connection, """SELECT artifact_id FROM artifacts WHERE task_id=:task
                        AND idempotency_key=:key FOR UPDATE""", {
                        "task": prior["task_id"], "key": retry_claim["idempotency_key"]})
                    fetch_one(connection, """SELECT artifact_id FROM artifact_submission_receipts
                        WHERE task_id=:task AND idempotency_key=:key FOR UPDATE""", {
                        "task": prior["task_id"], "key": retry_claim["idempotency_key"]})
                    retry_snapshot = self._local_validation_frozen_snapshot(
                        connection, root_id, prior["task_id"], retry_claim["idempotency_key"])
                    retry_claim_fact = next(row for row in retry_snapshot["agent_domain_call_claims"]
                                             if row["claim_id"] == retry_claim["claim_id"])
                    retry_callback = next(row for row in retry_snapshot["agent_audit"]
                        if row["audit_id"] == local_validation_callback_exit_audit_id(retry_claim["claim_id"]))
                    retry_source_sha = acp_binding_sha256({"claim": retry_claim_fact,
                        "business_facts": retry_snapshot["local_validation_business_facts"],
                        "callback_exit": retry_callback})
                    if retry_source_sha != prior["source_rows_sha256"]:
                        raise AgentConflict("local validation terminal retry business facts changed")
                    return prior
                if root is None or root.get("status") != "active" or root.get("authority_status") != "active":
                    raise AgentConflict("local validation Root is not active")
                authority = self._require_current_runtime_boot(connection, terminal["boot_id"], required=True)
                reservation_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id FOR SHARE""",
                    {"id": local_validation_reconciliation_audit_id(root_id)})
                reservation = _local_validation_reservation_from_audit_row(reservation_row, root_id)
                full_scope = projection["scope"]
                known = reservation["scope"]
                if (any(full_scope[k] != known[v] for k, v in {
                        "owner_principal":"owner_principal", "workspace_id":"workspace_id",
                        "session_id":"session_id", "trace_id":"trace_id", "generation_id":"generation"}.items())
                        or full_scope["runtime_boot_id"] != reservation["authority_boot_id"]
                        or root.get("authority_boot_id") != authority.get("boot_id")
                        or terminal["outcome"] not in {"completed", "failed", "cancelled", "interrupted"}):
                    raise AgentConflict("Runtime Product scope or terminal differs from the frozen Root")
                locked_ingress = execute(connection, """SELECT * FROM agent_acp_tool_ingress_observations
                    WHERE root_run_id=:root ORDER BY mcp_request_id FOR UPDATE""", {"root": root_id})
                if [row["mcp_request_id"] for row in locked_ingress] != request_ids:
                    raise AgentConflict("local validation ingress set changed during close")
                unknown = [row for row in locked_ingress if row["status"] == "unknown"]
                if (len(unknown) != 1 or unknown[0]["mcp_request_id"] != reservation["mcp_request_id"]
                        or any(row["status"] not in {"settled", "unknown"} for row in locked_ingress)):
                    raise AgentConflict("local validation close requires exactly its one unknown ingress")
                claim = fetch_one(connection, "SELECT * FROM agent_domain_call_claims WHERE claim_id=:id FOR UPDATE",
                                  {"id": reservation["claim_id"]})
                if (claim is None or claim["root_run_id"] != root_id or claim["task_id"] != reservation["task_id"]
                        or claim["action"] != "byq_strategy_validate"
                        or claim["idempotency_key"] != reservation["idempotency_key"]
                        or claim["request_sha256"] != reservation["request_sha256"]
                        or claim["input_sha256"] != reservation["input_sha256"]):
                    raise AgentConflict("local validation claim differs from its reservation")
                others = execute(connection, """SELECT claim_id FROM agent_domain_call_claims
                    WHERE root_run_id=:root AND status IN ('claimed','executing') AND claim_id<>:claim
                    ORDER BY claim_id FOR UPDATE""", {"root": root_id, "claim": claim["claim_id"]})
                if others:
                    raise AgentConflict("another unresolved claim prevents local validation close")
                key_lock = f"research-artifact|{claim['task_id']}|{claim['idempotency_key']}"
                execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))", {"scope": key_lock})
                task = fetch_one(connection, "SELECT * FROM research_tasks WHERE task_id=:id FOR UPDATE",
                                 {"id": claim["task_id"]})
                if (task is None or task.get("owner_principal") != known["owner_principal"]
                        or task.get("workspace_id") != known["workspace_id"] or task.get("trace_id") != known["trace_id"]):
                    raise AgentConflict("ResearchTask differs from the exact frozen scope")
                artifact = fetch_one(connection, """SELECT * FROM artifacts WHERE task_id=:task
                    AND idempotency_key=:key FOR UPDATE""", {"task": claim["task_id"], "key": claim["idempotency_key"]})
                submission = fetch_one(connection, """SELECT * FROM artifact_submission_receipts WHERE task_id=:task
                    AND idempotency_key=:key FOR UPDATE""", {"task": claim["task_id"], "key": claim["idempotency_key"]})
                if submission is not None:
                    fetch_one(connection, "SELECT artifact_id FROM artifacts WHERE artifact_id=:id FOR UPDATE",
                              {"id": submission["artifact_id"]})
                if claim["status"] == "executing":
                    disposition = "uncommitted"
                    if claim.get("result_json") is not None or artifact is not None or submission is not None:
                        raise AgentConflict("uncommitted claim has a committed original-key business effect")
                elif claim["status"] == "succeeded":
                    disposition = "committed"
                    result_artifact = (claim.get("result_json", {}).get("result", {}).get("artifact")
                                       if isinstance(claim.get("result_json"), dict) else None)
                    if (artifact is None or artifact.get("status") != "validated" or submission is not None
                            or not isinstance(result_artifact, dict)
                            or result_artifact.get("artifact_id") != artifact.get("artifact_id")
                            or artifact.get("owner_principal") != known["owner_principal"]
                            or artifact.get("workspace_id") != known["workspace_id"]):
                        raise AgentConflict("committed claim lacks its exact original-key validated Artifact result")
                elif claim["status"] == "correctable_failure":
                    disposition = "uncommitted"
                    result = claim.get("result_json")
                    if (artifact is not None or submission is not None or not isinstance(result, dict)
                            or result.get("state") != "correctable_failure"
                            or result.get("reason") != "domain_validation_failed"):
                        raise AgentConflict("validation failure lacks an exact empty original-key result")
                else:
                    raise AgentConflict("local validation claim is not terminally decidable")
                callback_row = fetch_one(connection, """SELECT a.*,
                        r.root_run_id AS audit_root_run_id,
                        r.owner_principal AS audit_owner_principal,
                        r.actor_principal AS audit_actor_principal,
                        t.workspace_id AS audit_workspace_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                    JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                    WHERE a.audit_id=:id FOR SHARE""",
                    {"id": local_validation_callback_exit_audit_id(claim["claim_id"])})
                callback = _local_validation_callback_exit_from_audit_row(callback_row, claim["claim_id"])
                if callback is None or callback["mcp_request_id"] != reservation["mcp_request_id"]:
                    raise AgentConflict("local validation callback-exit proof is missing")
                snapshot = self._local_validation_frozen_snapshot(connection, root_id,
                    claim["task_id"], claim["idempotency_key"])
                if acp_binding_sha256(snapshot) != reservation["snapshot_sha256"]:
                    raise AgentConflict("local validation business snapshot changed after reservation")
                unknown_sha = _local_validation_unknown_ingress_digest(unknown)
                claim_fact = next(row for row in snapshot["agent_domain_call_claims"]
                                  if row["claim_id"] == claim["claim_id"])
                callback_fact = next(row for row in snapshot["agent_audit"]
                    if row["audit_id"] == local_validation_callback_exit_audit_id(claim["claim_id"]))
                source_sha = acp_binding_sha256({"claim": claim_fact,
                    "business_facts": snapshot["local_validation_business_facts"],
                    "callback_exit": callback_fact})
                disposition_base = {"schema_version": _LOCAL_VALIDATION_DISPOSITION_SCHEMA,
                    "root_run_id": root_id, "reservation_sha256": reservation["reservation_sha256"],
                    "claim_id": claim["claim_id"], "task_id": claim["task_id"],
                    "idempotency_key_sha256": hashlib.sha256(claim["idempotency_key"].encode()).hexdigest(),
                    "disposition": disposition, "source_rows_sha256": source_sha}
                disposition_receipt = disposition_base | {"receipt_sha256": acp_binding_sha256(disposition_base)}
                current_terminal = self._acp_terminal_evidence_snapshot(connection, root_id)
                base = {"schema_version": _LOCAL_VALIDATION_FINAL_SCHEMA, "root_run_id": root_id,
                    "scope": full_scope, "claim_id": claim["claim_id"], "task_id": claim["task_id"],
                    "claim_status": claim["status"],
                    "idempotency_key_sha256": disposition_base["idempotency_key_sha256"],
                    "reservation_sha256": reservation["reservation_sha256"], "disposition": disposition,
                    "disposition_sha256": disposition_receipt["receipt_sha256"], "source_rows_sha256": source_sha,
                    "terminal_event_receipt": terminal_receipt,
                    "runtime_binding_sha256": projection["binding_sha256"],
                    "runtime_projection_sha256": acp_binding_sha256(projection),
                    "cleanup_receipt_sha256": cleanup_sha, "unknown_ingress_count": 1,
                    "unknown_ingress_sha256": unknown_sha,
                    "terminal_acp_ingress_sequence": current_terminal["terminal_acp_ingress_sequence"],
                    "terminal_acp_ingress_sha256": current_terminal["terminal_acp_ingress_sha256"],
                    "terminal_unknown_claim_count": current_terminal["terminal_unknown_claim_count"],
                    "terminal_unknown_claims_sha256": current_terminal["terminal_unknown_claims_sha256"],
                    "operator_uid": operator_uid, "operator_name": operator_name}
                final_receipt = base | {"receipt_sha256": acp_binding_sha256(base)}
                run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:id FOR UPDATE",
                                {"id": claim["agent_run_id"]})
                if run is None or run["root_run_id"] != root_id:
                    raise AgentConflict("local validation AgentRun is not exact")
                self._record_audit_row(run, action=_LOCAL_VALIDATION_DISPOSITION_ACTION,
                    outcome=disposition, resource_type="runtime_root", resource_id=root_id,
                    detail={"acp_control": disposition_receipt}, connection=connection,
                    audit_id=_local_validation_final_audit_id(root_id, "disposition"))
                self._record_audit_row(run, action=_LOCAL_VALIDATION_FINAL_ACTION,
                    outcome=_LOCAL_VALIDATION_FINAL_OUTCOME, resource_type="runtime_root", resource_id=root_id,
                    detail={"acp_control": final_receipt}, connection=connection,
                    audit_id=_local_validation_final_audit_id(root_id, "terminal"))
                now = _now()
                execute(connection, """UPDATE agent_runtime_turns SET status=:outcome,authority_status='closed',
                    terminal_sequence=:sequence,terminal_event_sha256=:event_sha,
                    terminal_acp_ingress_sequence=:ingress_sequence,terminal_acp_ingress_sha256=:ingress_sha,
                    terminal_unknown_claim_count=:unknown_count,terminal_unknown_claims_sha256=:unknown_sha,
                    updated_at=:now WHERE root_run_id=:root AND status='active'""", {
                    "outcome": terminal["outcome"], "sequence": terminal["sequence"],
                    "event_sha": terminal_receipt["event_sha256"],
                    "ingress_sequence": current_terminal["terminal_acp_ingress_sequence"],
                    "ingress_sha": current_terminal["terminal_acp_ingress_sha256"],
                    "unknown_count": current_terminal["terminal_unknown_claim_count"],
                    "unknown_sha": current_terminal["terminal_unknown_claims_sha256"],
                    "now": now, "root": root_id})
                execute(connection, """UPDATE agent_runs SET status=:outcome,authority_status='closed',
                    updated_at=:now,version=version+1 WHERE root_run_id=:root
                    AND status IN ('active','pending_binding')""", {
                    "outcome": terminal["outcome"], "now": now, "root": root_id})
                return final_receipt

    def prepare_local_validation_confirmation_handoff(self, *, final_receipt: object,
            stopped_runtime_evidence: object, confirmation_baseline: object,
            predecessor_runtime_stopped_evidence: object | None = None,
            operator_uid: int, operator_name: str) -> dict[str, Any]:
        """Persist a closed c530-only handoff after the original Runtime has stopped."""
        try:
            handoff_input = validate_local_validation_handoff_input({
                "schema_version": _LOCAL_VALIDATION_HANDOFF_INPUT_SCHEMA,
                "final_receipt": final_receipt, "stopped_runtime_evidence": stopped_runtime_evidence,
                "confirmation_baseline": confirmation_baseline,
                **({"predecessor_runtime_stopped_evidence": predecessor_runtime_stopped_evidence}
                   if predecessor_runtime_stopped_evidence is not None else {})})
            final = handoff_input["final_receipt"]
            stop = handoff_input["stopped_runtime_evidence"]
            baseline = handoff_input["confirmation_baseline"]
            successor = "predecessor_runtime_stopped_evidence" in handoff_input
            operator_name = _principal(operator_name, field="operator_name")
        except (TypeError, ValueError) as exc:
            raise AgentConflict("local validation stopped-runtime evidence is malformed") from exc
        if (type(operator_uid) is not int or not 0 <= operator_uid <= 2**31 - 1
                or final["root_run_id"] != "c530d89d59d84c91906954dfe994b540"
                or final["scope"]["runtime_boot_id"] != "a0942b63e3a4c3f7fa260ce58a1d93b1"):
            raise AgentConflict("confirmation handoff is outside the exact stopped Root")
        root_id, scope = final["root_run_id"], final["scope"]
        gate_engine = getattr(self, "runtime_authority_guard_engine", None)
        if gate_engine is None:
            raise AgentPersistenceError("local validation handoff writer gate is unavailable")
        with transaction(gate_engine) as gate_connection:
            gate_connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
            self._lifecycle_lock(gate_connection, "runtime-authority:agent-writers")
            with self._transaction() as connection:
                connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
                self._lifecycle_lock(connection, "runtime-authority:current")
                authority = self._current_authority_row(connection, for_update=True)
                if authority is None or authority["boot_id"] == scope["runtime_boot_id"]:
                    raise AgentConflict("confirmation handoff requires the exact successor Runtime authority")
                old = fetch_one(connection, "SELECT epoch,receipt_json FROM agent_runtime_authority_boot_receipts WHERE boot_id=:boot FOR SHARE",
                                {"boot": scope["runtime_boot_id"]})
                new_receipt = authority.get("receipt_json")
                if (old is None or type(old.get("epoch")) is not int
                        or not isinstance(old.get("receipt_json"), dict)
                        or not isinstance(new_receipt, dict)
                        or new_receipt.get("boot_id") != authority["boot_id"]
                        or new_receipt.get("authority_epoch") != authority["epoch"]
                        or type(authority.get("epoch")) is not int
                        or authority["epoch"] <= old["epoch"]):
                    raise AgentConflict("Runtime authority receipt chain does not prove the successor")
                self._lifecycle_lock(connection, "workspace-reset|" + scope["workspace_id"])
                self._require_lifecycle_workspace(connection, scope["owner_principal"],
                                                  scope["workspace_id"], terminal_cleanup=True)
                self._lifecycle_lock(connection, "root:" + root_id)
                root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root FOR UPDATE",
                                 {"root": root_id})
                final_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id FOR SHARE""",
                    {"id": _local_validation_final_audit_id(root_id, "terminal")})
                stored_final = _local_validation_final_from_audit_row(final_row, root_id)
                if (root is None or root.get("status") != "completed" or root.get("authority_status") != "closed"
                        or stored_final != final or root.get("owner_principal") != scope["owner_principal"]
                        or root.get("workspace_id") != scope["workspace_id"]
                        or root.get("session_id") != scope["session_id"] or root.get("trace_id") != scope["trace_id"]
                        or root.get("terminal_sequence") != final["terminal_event_receipt"]["sequence"]
                        or root.get("terminal_event_sha256") != final["terminal_event_receipt"]["event_sha256"]
                        or root.get("terminal_unknown_claim_count") != final["terminal_unknown_claim_count"]
                        or root.get("terminal_unknown_claims_sha256") != final["terminal_unknown_claims_sha256"]):
                    raise AgentConflict("closed local validation Root changed before confirmation handoff")
                reservation_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id FOR SHARE""",
                    {"id": local_validation_reconciliation_audit_id(root_id)})
                reservation = _local_validation_reservation_from_audit_row(reservation_row, root_id)
                expected_reservation_scope = {
                    "owner_principal": scope["owner_principal"],
                    "actor_principal": "byq-product-agent-" + scope["session_id"],
                    "workspace_id": scope["workspace_id"],
                    "session_id": scope["session_id"],
                    "trace_id": scope["trace_id"],
                    "generation": scope["generation_id"],
                }
                if (reservation is None or reservation["reservation_sha256"] != final["reservation_sha256"]
                        or reservation["scope"] != expected_reservation_scope
                        or reservation["authority_boot_id"] != scope["runtime_boot_id"]):
                    raise AgentConflict("local validation reservation differs from the final")
                confirm_id = _local_validation_final_audit_id(root_id, "confirmation")
                confirm_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                    WHERE a.audit_id=:id AND r.root_run_id=:root FOR SHARE""",
                    {"id": confirm_id, "root": root_id})
                prior_confirmation = None
                if confirm_row is not None:
                    stored = (confirm_row.get("detail_json", {}).get("acp_control")
                              if isinstance(confirm_row.get("detail_json"), dict) else None)
                    try:
                        prior_confirmation = validate_local_validation_backend_confirmation(stored)
                    except (TypeError, ValueError) as exc:
                        raise AgentConflict("local validation confirmation audit is malformed") from exc
                    prior_handoff = prior_confirmation.get("handoff")
                    if (confirm_row.get("action") != _LOCAL_VALIDATION_CONFIRMATION_ACTION
                            or confirm_row.get("outcome") != "confirmed"
                            or prior_confirmation.get("final_receipt_sha256") != final["receipt_sha256"]
                            or prior_confirmation.get("operator_uid") != operator_uid
                            or prior_confirmation.get("operator_name") != operator_name
                            or not isinstance(prior_handoff, dict)
                            or prior_handoff.get("stopped_runtime_evidence") != stop):
                        raise AgentConflict("local validation handoff retry changed after confirmation")
                key_lock = f"research-artifact|{reservation['task_id']}|{reservation['idempotency_key']}"
                execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))", {"scope": key_lock})
                fetch_one(connection, "SELECT task_id FROM research_tasks WHERE task_id=:id FOR UPDATE",
                          {"id": reservation["task_id"]})
                fetch_one(connection, "SELECT artifact_id FROM artifacts WHERE task_id=:task AND idempotency_key=:key FOR UPDATE",
                          {"task": reservation["task_id"], "key": reservation["idempotency_key"]})
                fetch_one(connection, "SELECT artifact_id FROM artifact_submission_receipts WHERE task_id=:task AND idempotency_key=:key FOR UPDATE",
                          {"task": reservation["task_id"], "key": reservation["idempotency_key"]})
                snapshot = self._local_validation_frozen_snapshot(
                    connection, root_id, reservation["task_id"], reservation["idempotency_key"])
                claim = next(row for row in snapshot["agent_domain_call_claims"]
                             if row["claim_id"] == reservation["claim_id"])
                callback = next(row for row in snapshot["agent_audit"]
                                if row["audit_id"] == local_validation_callback_exit_audit_id(reservation["claim_id"]))
                callback_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id,
                        r.owner_principal AS audit_owner_principal,
                        r.actor_principal AS audit_actor_principal,
                        t.workspace_id AS audit_workspace_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                    JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                    WHERE a.audit_id=:id AND r.root_run_id=:root FOR SHARE""",
                    {"id": local_validation_callback_exit_audit_id(reservation["claim_id"]), "root": root_id})
                callback_receipt = _local_validation_callback_exit_from_audit_row(
                    callback_row, reservation["claim_id"])
                domain_observation = next((row for row in snapshot["agent_acp_domain_call_observations"]
                    if row["mcp_request_id"] == reservation["mcp_request_id"]), None)
                ingress_row = next((row for row in snapshot["agent_acp_tool_ingress_observations"]
                    if row["mcp_request_id"] == reservation["mcp_request_id"]), None)
                registration = (next((row for row in snapshot["agent_acp_native_agent_registrations"]
                    if row["native_agent_session_id"] == domain_observation["native_agent_session_id"]), None)
                    if domain_observation is not None else None)
                observation_identity = ({key: domain_observation[key] for key in (
                    "mcp_request_id", "owner_principal", "workspace_id", "actor_principal", "session_id",
                    "trace_id", "dsh_run_id", "runtime_boot_id", "root_run_id", "native_agent_session_id",
                    "sequence", "evidence_sequence", "agent_run_id", "task_id", "action",
                    "idempotency_key", "request_sha256", "input_sha256", "event_sha256", "receipt_json")}
                    if domain_observation is not None else {})
                source_sha = acp_binding_sha256({"claim": claim,
                    "business_facts": snapshot["local_validation_business_facts"], "callback_exit": callback})
                if (source_sha != final["source_rows_sha256"]
                        or acp_binding_sha256(claim) != reservation["claim_sha256"]
                        or acp_binding_sha256(registration) != reservation["registration_sha256"]
                        or domain_observation is None
                        or acp_binding_sha256(observation_identity) != reservation["observation_sha256"]
                        or ingress_row is None or ingress_row["status"] != "unknown"
                        or ingress_row["tool_name"] != "byq_strategy_validate"
                        or ingress_row["event_sha256"] != reservation["event_sha256"]
                        or acp_binding_sha256(ingress_row["settlement_json"]) != reservation["settlement_sha256"]
                        or callback_receipt is None
                        or callback_receipt["receipt_sha256"] != reservation["callback_exit_sha256"]
                        or callback_receipt["request_sha256"] != reservation["request_sha256"]
                        or callback_receipt["input_sha256"] != reservation["input_sha256"]
                        or callback_receipt["evidence_sha256"] != reservation["evidence_sha256"]
                        or callback_receipt["observation_sha256"] != reservation["observation_sha256"]):
                    raise AgentConflict("local validation original business facts changed before handoff")
                predecessor_id = _local_validation_final_audit_id(root_id, "confirmation_handoff")
                predecessor_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a LEFT JOIN agent_runs r ON r.run_id=a.run_id
                    WHERE a.audit_id=:id FOR UPDATE OF a""", {"id": predecessor_id}) if successor else None
                predecessor_detail = (predecessor_row.get("detail_json")
                    if predecessor_row is not None else None)
                predecessor_handoff = (predecessor_detail.get("acp_control")
                    if isinstance(predecessor_detail, dict) else None)
                if successor:
                    try:
                        checked_predecessor = validate_local_validation_handoff(
                            predecessor_handoff, final_receipt=final)
                    except (TypeError, ValueError) as exc:
                        raise AgentConflict("protected predecessor handoff is malformed") from exc
                    if (predecessor_row.get("audit_root_run_id") != root_id
                            or predecessor_row.get("run_id") != final_row["run_id"]
                            or predecessor_row.get("action") != _LOCAL_VALIDATION_HANDOFF_ACTION
                            or predecessor_row.get("outcome") != "confirmation_handoff_prepared"
                            or predecessor_row.get("resource_type") != "runtime_root"
                            or predecessor_row.get("resource_id") != root_id
                            or predecessor_detail != {"acp_control": checked_predecessor,
                                "confirmation_baseline": baseline}
                            or checked_predecessor["handoff_sha256"] != "ff4b4c2b703fc96ea1aa0b07b1f9e7dfb2c3a815eb7b96688e08f0ff406f788a"
                            or checked_predecessor["new_authority"]["boot_id"]
                               != "a06bfa20edec5f49110a39705bd629b7"
                            or checked_predecessor["new_authority"]["epoch"] != 33
                            or checked_predecessor["stopped_runtime_evidence"] != stop):
                        raise AgentConflict("predecessor handoff identity or baseline changed")
                operation_id = hashlib.sha256(("byq-local-validation-confirmation-handoff:" + root_id
                    + ":" + final["receipt_sha256"]
                    + (":" + authority["boot_id"] if successor else "")).encode("ascii")).hexdigest()[:32]
                base = {"schema_version": _LOCAL_VALIDATION_HANDOFF_SCHEMA,
                    "operation_id": operation_id, "root_run_id": root_id,
                    "final_receipt_sha256": final["receipt_sha256"],
                    "reservation_sha256": reservation["reservation_sha256"], "scope": scope,
                    "original_binding_sha256": final["runtime_binding_sha256"],
                    "cleanup_receipt_sha256": final["cleanup_receipt_sha256"],
                    "old_authority": {"boot_id": scope["runtime_boot_id"], "epoch": old["epoch"]},
                    "new_authority": {"boot_id": authority["boot_id"], "epoch": authority["epoch"],
                        "boot_receipt_sha256": acp_binding_sha256(new_receipt)},
                    "stopped_runtime_evidence": stop, "operator_uid": operator_uid,
                    "operator_name": operator_name,
                    "confirmation_baseline_basis": "accepted-independent-postfinal-2026-10-27",
                    "confirmation_baseline_sha256": acp_binding_sha256(baseline),
                    **({"predecessor_handoff_sha256": checked_predecessor["handoff_sha256"],
                        "predecessor_runtime_stopped_evidence":
                            handoff_input["predecessor_runtime_stopped_evidence"]} if successor else {})}
                handoff = validate_local_validation_handoff(
                    base | {"handoff_sha256": acp_binding_sha256(base)}, final_receipt=final)
                if prior_confirmation is not None and prior_confirmation["handoff"] != handoff:
                    raise AgentConflict("local validation confirmed handoff differs from accepted baseline")
                handoff_id = _local_validation_final_audit_id(root_id,
                    "confirmation_handoff_successor" if successor else "confirmation_handoff")
                prior_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a LEFT JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id FOR UPDATE OF a""",
                    {"id": handoff_id})
                excluded_audit_ids: set[str] = set()
                expected_audits = [
                        (handoff_id, prior_row, _LOCAL_VALIDATION_HANDOFF_ACTION,
                         "confirmation_handoff_prepared",
                         {"acp_control": handoff, "confirmation_baseline": baseline}),
                        (confirm_id, confirm_row, _LOCAL_VALIDATION_CONFIRMATION_ACTION,
                         "confirmed", {"acp_control": prior_confirmation})]
                if successor:
                    expected_audits.append((predecessor_id, predecessor_row,
                        _LOCAL_VALIDATION_HANDOFF_ACTION, "confirmation_handoff_prepared",
                        {"acp_control": checked_predecessor, "confirmation_baseline": baseline}))
                for audit_id, audit_row, expected_action, expected_outcome, expected_detail in expected_audits:
                    if audit_row is None:
                        continue
                    matching = [row for row in snapshot["agent_audit"] if row["audit_id"] == audit_id]
                    if (len(matching) != 1 or audit_row.get("audit_id") != audit_id
                            or audit_row.get("run_id") != final_row["run_id"]
                            or audit_row.get("action") != expected_action
                            or audit_row.get("outcome") != expected_outcome
                            or audit_row.get("resource_type") != "runtime_root"
                            or audit_row.get("resource_id") != root_id
                            or audit_row.get("detail_json") != expected_detail
                            or audit_row.get("audit_root_run_id") != root_id
                            or set(matching[0]) != set(baseline["agent_audit"][0])
                            or matching[0].get("run_id") != final_row["run_id"]
                            or matching[0].get("owner_principal") != scope["owner_principal"]
                            or matching[0].get("actor_principal") != "byq-product-agent-" + scope["session_id"]
                            or matching[0].get("workspace_id") != scope["workspace_id"]
                            or matching[0].get("detail_json") != expected_detail):
                        raise AgentConflict("local validation new audit delta is not exact")
                    excluded_audit_ids.add(audit_id)
                stable_snapshot = dict(snapshot)
                stable_snapshot["agent_audit"] = [row for row in snapshot["agent_audit"]
                    if row["audit_id"] not in excluded_audit_ids]
                if stable_snapshot != baseline:
                    raise AgentConflict("local validation complete post-finalization baseline changed")
                if prior_confirmation is not None and prior_row is None:
                    raise AgentConflict("confirmed local validation handoff audit is missing")
                if prior_row is not None:
                    if (prior_row.get("audit_root_run_id") != root_id or prior_row.get("action") != _LOCAL_VALIDATION_HANDOFF_ACTION
                            or prior_row.get("detail_json") != {"acp_control": handoff,
                                "confirmation_baseline": baseline}):
                        raise AgentConflict("local validation handoff retry changed")
                    return handoff
                run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:id FOR UPDATE",
                                {"id": final_row["run_id"]})
                if run is None or run.get("root_run_id") != root_id:
                    raise AgentConflict("local validation handoff AgentRun is missing")
                self._record_audit_row(run, action=_LOCAL_VALIDATION_HANDOFF_ACTION,
                    outcome="confirmation_handoff_prepared", resource_type="runtime_root", resource_id=root_id,
                    detail={"acp_control": handoff, "confirmation_baseline": baseline},
                    connection=connection, audit_id=handoff_id)
                return handoff

    def confirm_local_validation_handoff(self, *, final_receipt: object, handoff: object,
            runtime_observation: object, operator_uid: int, operator_name: str) -> dict[str, Any]:
        """Append one immutable confirmation for a new current-process lease."""
        try:
            final = validate_local_validation_final_receipt(final_receipt)
            checked_handoff = validate_local_validation_handoff(handoff, final_receipt=final)
            observation = validate_local_validation_handoff_observation(runtime_observation)
            operator_name = _principal(operator_name, field="operator_name")
        except (TypeError, ValueError) as exc:
            raise AgentConflict("local validation handoff confirmation evidence is malformed") from exc
        if (observation["ack_intent"]["final_receipt"] != final
                or observation["ack_intent"]["handoff"] != checked_handoff
                or type(operator_uid) is not int or not 0 <= operator_uid <= 2**31 - 1
                or checked_handoff["operator_uid"] != operator_uid or checked_handoff["operator_name"] != operator_name):
            raise AgentConflict("local validation handoff confirmation differs from its protected intent")
        root_id, scope = final["root_run_id"], final["scope"]
        successor = "predecessor_handoff_sha256" in checked_handoff
        base = {"schema_version": _LOCAL_VALIDATION_HANDOFF_CONFIRMATION_SCHEMA,
            "root_run_id": root_id, "final_receipt_sha256": final["receipt_sha256"],
            "handoff": checked_handoff, "runtime_observation": observation,
            "operator_uid": operator_uid, "operator_name": operator_name}
        confirmation = base | {"receipt_sha256": acp_binding_sha256(base)}
        confirmation = validate_local_validation_backend_confirmation(confirmation)
        gate_engine = getattr(self, "runtime_authority_guard_engine", None)
        if gate_engine is None:
            raise AgentPersistenceError("local validation confirmation writer gate is unavailable")
        with transaction(gate_engine) as gate_connection:
            gate_connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
            self._lifecycle_lock(gate_connection, "runtime-authority:agent-writers")
            with self._transaction() as connection:
                connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
                self._lifecycle_lock(connection, "runtime-authority:current")
                self._lifecycle_lock(connection, "workspace-reset|" + scope["workspace_id"])
                self._lifecycle_lock(connection, "root:" + root_id)
                authority = self._require_current_runtime_boot(
                    connection, checked_handoff["new_authority"]["boot_id"], required=True)
                if (authority.get("epoch") != checked_handoff["new_authority"]["epoch"]
                        or acp_binding_sha256(authority.get("receipt_json"))
                           != checked_handoff["new_authority"]["boot_receipt_sha256"]):
                    raise AgentConflict("handoff successor authority changed before confirmation")
                self._require_lifecycle_workspace(connection, scope["owner_principal"],
                                                  scope["workspace_id"], terminal_cleanup=True)
                root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root FOR UPDATE",
                                 {"root": root_id})
                final_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id FOR SHARE""",
                    {"id": _local_validation_final_audit_id(root_id, "terminal")})
                stored_final = _local_validation_final_from_audit_row(final_row, root_id)
                reservation_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id FOR SHARE""",
                    {"id": local_validation_reconciliation_audit_id(root_id)})
                reservation = _local_validation_reservation_from_audit_row(reservation_row, root_id)
                handoff_id = _local_validation_final_audit_id(root_id,
                    "confirmation_handoff_successor" if successor else "confirmation_handoff")
                handoff_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id FOR SHARE""",
                    {"id": handoff_id})
                predecessor_id = _local_validation_final_audit_id(root_id, "confirmation_handoff")
                predecessor_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a LEFT JOIN agent_runs r ON r.run_id=a.run_id
                    WHERE a.audit_id=:id FOR SHARE OF a""", {"id": predecessor_id}) if successor else None
                successor_row = fetch_one(connection, """SELECT a.audit_id FROM agent_audit a
                    WHERE a.audit_id=:id FOR SHARE OF a""", {"id": _local_validation_final_audit_id(
                        root_id, "confirmation_handoff_successor")}) if not successor else None
                if successor_row is not None:
                    raise AgentConflict("superseded local validation handoff is stale")
                predecessor_detail = (predecessor_row.get("detail_json")
                    if predecessor_row is not None else None)
                predecessor_handoff = (predecessor_detail.get("acp_control")
                    if isinstance(predecessor_detail, dict) else None)
                if successor:
                    try:
                        checked_predecessor = validate_local_validation_handoff(
                            predecessor_handoff, final_receipt=final)
                    except (TypeError, ValueError) as exc:
                        raise AgentConflict("protected predecessor handoff is malformed") from exc
                    if (predecessor_row.get("audit_root_run_id") != root_id
                            or predecessor_row.get("run_id") != final_row["run_id"]
                            or predecessor_row.get("action") != _LOCAL_VALIDATION_HANDOFF_ACTION
                            or predecessor_row.get("outcome") != "confirmation_handoff_prepared"
                            or predecessor_row.get("resource_type") != "runtime_root"
                            or predecessor_row.get("resource_id") != root_id
                            or predecessor_detail != {"acp_control": checked_predecessor,
                                "confirmation_baseline": predecessor_detail.get("confirmation_baseline")}
                            or checked_predecessor["handoff_sha256"] != checked_handoff["predecessor_handoff_sha256"]
                            or checked_predecessor["new_authority"]["boot_id"]
                               != "a06bfa20edec5f49110a39705bd629b7"
                            or checked_predecessor["new_authority"]["epoch"] != 33
                            or predecessor_detail["confirmation_baseline"]
                               != handoff_row.get("detail_json", {}).get("confirmation_baseline")):
                        raise AgentConflict("protected predecessor handoff differs from successor")
                stored_handoff = (handoff_row.get("detail_json", {}).get("acp_control")
                    if handoff_row and isinstance(handoff_row.get("detail_json"), dict) else None)
                baseline = (handoff_row.get("detail_json", {}).get("confirmation_baseline")
                    if handoff_row and isinstance(handoff_row.get("detail_json"), dict) else None)
                try:
                    checked_baseline = validate_local_validation_handoff_input({
                        "schema_version": _LOCAL_VALIDATION_HANDOFF_INPUT_SCHEMA,
                        "final_receipt": final,
                        "stopped_runtime_evidence": checked_handoff["stopped_runtime_evidence"],
                        "confirmation_baseline": baseline,
                        **({"predecessor_runtime_stopped_evidence":
                            checked_handoff["predecessor_runtime_stopped_evidence"]} if successor else {})
                        })["confirmation_baseline"]
                except (TypeError, ValueError) as exc:
                    raise AgentConflict("protected confirmation baseline is malformed") from exc
                if (root is None or stored_final != final or stored_handoff != checked_handoff
                        or handoff_row.get("detail_json") != {"acp_control": checked_handoff,
                            "confirmation_baseline": checked_baseline}
                        or acp_binding_sha256(checked_baseline) != checked_handoff["confirmation_baseline_sha256"]
                        or reservation is None
                        or reservation["reservation_sha256"] != checked_handoff["reservation_sha256"]
                        or handoff_row is None or handoff_row.get("action") != _LOCAL_VALIDATION_HANDOFF_ACTION
                        or handoff_row.get("outcome") != "confirmation_handoff_prepared"
                        or handoff_row.get("resource_id") != root_id
                        or root.get("authority_status") != "closed" or root.get("status") != "completed"
                        or root.get("terminal_sequence") != final["terminal_event_receipt"]["sequence"]
                        or root.get("terminal_event_sha256") != final["terminal_event_receipt"]["event_sha256"]
                        or root.get("terminal_unknown_claim_count") != final["terminal_unknown_claim_count"]
                        or root.get("terminal_unknown_claims_sha256") != final["terminal_unknown_claims_sha256"]):
                    raise AgentConflict("protected local validation handoff differs from the closed Root")
                key_lock = f"research-artifact|{reservation['task_id']}|{reservation['idempotency_key']}"
                execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))", {"scope": key_lock})
                fetch_one(connection, "SELECT task_id FROM research_tasks WHERE task_id=:id FOR UPDATE",
                          {"id": reservation["task_id"]})
                fetch_one(connection, "SELECT artifact_id FROM artifacts WHERE task_id=:task AND idempotency_key=:key FOR UPDATE",
                          {"task": reservation["task_id"], "key": reservation["idempotency_key"]})
                fetch_one(connection, "SELECT artifact_id FROM artifact_submission_receipts WHERE task_id=:task AND idempotency_key=:key FOR UPDATE",
                          {"task": reservation["task_id"], "key": reservation["idempotency_key"]})
                snapshot = self._local_validation_frozen_snapshot(
                    connection, root_id, reservation["task_id"], reservation["idempotency_key"])
                claim = next((row for row in snapshot["agent_domain_call_claims"]
                              if row["claim_id"] == reservation["claim_id"]), None)
                callback = next((row for row in snapshot["agent_audit"]
                                 if row["audit_id"] == local_validation_callback_exit_audit_id(
                                     reservation["claim_id"])), None)
                callback_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id,
                        r.owner_principal AS audit_owner_principal,
                        r.actor_principal AS audit_actor_principal,
                        t.workspace_id AS audit_workspace_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                    JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                    WHERE a.audit_id=:id AND r.root_run_id=:root FOR SHARE""",
                    {"id": local_validation_callback_exit_audit_id(reservation["claim_id"]), "root": root_id})
                callback_receipt = _local_validation_callback_exit_from_audit_row(
                    callback_row, reservation["claim_id"])
                domain_observation = next((row for row in snapshot["agent_acp_domain_call_observations"]
                    if row["mcp_request_id"] == reservation["mcp_request_id"]), None)
                ingress_row = next((row for row in snapshot["agent_acp_tool_ingress_observations"]
                    if row["mcp_request_id"] == reservation["mcp_request_id"]), None)
                registration = (next((row for row in snapshot["agent_acp_native_agent_registrations"]
                    if row["native_agent_session_id"] == domain_observation["native_agent_session_id"]), None)
                    if domain_observation is not None else None)
                observation_identity = ({key: domain_observation[key] for key in (
                    "mcp_request_id", "owner_principal", "workspace_id", "actor_principal", "session_id",
                    "trace_id", "dsh_run_id", "runtime_boot_id", "root_run_id", "native_agent_session_id",
                    "sequence", "evidence_sequence", "agent_run_id", "task_id", "action",
                    "idempotency_key", "request_sha256", "input_sha256", "event_sha256", "receipt_json")}
                    if domain_observation is not None else {})
                if (claim is None or callback is None
                        or domain_observation is None or ingress_row is None or registration is None
                        or acp_binding_sha256({"claim": claim,
                            "business_facts": snapshot["local_validation_business_facts"],
                            "callback_exit": callback}) != final["source_rows_sha256"]
                        or acp_binding_sha256(claim) != reservation["claim_sha256"]
                        or acp_binding_sha256(registration) != reservation["registration_sha256"]
                        or acp_binding_sha256(observation_identity) != reservation["observation_sha256"]
                        or ingress_row["status"] != "unknown"
                        or ingress_row["tool_name"] != "byq_strategy_validate"
                        or ingress_row["event_sha256"] != reservation["event_sha256"]
                        or acp_binding_sha256(ingress_row["settlement_json"]) != reservation["settlement_sha256"]
                        or callback_receipt is None
                        or callback_receipt["receipt_sha256"] != reservation["callback_exit_sha256"]
                        or callback_receipt["request_sha256"] != reservation["request_sha256"]
                        or callback_receipt["input_sha256"] != reservation["input_sha256"]
                        or callback_receipt["evidence_sha256"] != reservation["evidence_sha256"]
                        or callback_receipt["observation_sha256"] != reservation["observation_sha256"]):
                    raise AgentConflict("local validation original key result changed before handoff ACK")
                confirm_id = _local_validation_final_audit_id(root_id, "confirmation")
                prior_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a LEFT JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id FOR UPDATE OF a""",
                    {"id": confirm_id})
                excluded_audit_ids: set[str] = set()
                expected_audits = [
                        (handoff_id,
                         handoff_row, _LOCAL_VALIDATION_HANDOFF_ACTION,
                         "confirmation_handoff_prepared",
                         {"acp_control": checked_handoff, "confirmation_baseline": checked_baseline}),
                        (confirm_id, prior_row, _LOCAL_VALIDATION_CONFIRMATION_ACTION,
                         "confirmed", {"acp_control": confirmation})]
                if successor:
                    expected_audits.append((predecessor_id, predecessor_row,
                        _LOCAL_VALIDATION_HANDOFF_ACTION, "confirmation_handoff_prepared",
                        {"acp_control": checked_predecessor, "confirmation_baseline": checked_baseline}))
                for audit_id, audit_row, expected_action, expected_outcome, expected_detail in expected_audits:
                    if audit_row is None:
                        continue
                    matching = [row for row in snapshot["agent_audit"] if row["audit_id"] == audit_id]
                    if (len(matching) != 1 or audit_row.get("audit_id") != audit_id
                            or audit_row.get("run_id") != final_row["run_id"]
                            or audit_row.get("action") != expected_action
                            or audit_row.get("outcome") != expected_outcome
                            or audit_row.get("resource_type") != "runtime_root"
                            or audit_row.get("resource_id") != root_id
                            or audit_row.get("detail_json") != expected_detail
                            or audit_row.get("audit_root_run_id") != root_id
                            or set(matching[0]) != set(checked_baseline["agent_audit"][0])
                            or matching[0].get("run_id") != final_row["run_id"]
                            or matching[0].get("owner_principal") != scope["owner_principal"]
                            or matching[0].get("actor_principal") != "byq-product-agent-" + scope["session_id"]
                            or matching[0].get("workspace_id") != scope["workspace_id"]
                            or matching[0].get("detail_json") != expected_detail):
                        raise AgentConflict("local validation confirmation audit delta is not exact")
                    excluded_audit_ids.add(audit_id)
                stable_snapshot = dict(snapshot)
                stable_snapshot["agent_audit"] = [row for row in snapshot["agent_audit"]
                    if row["audit_id"] not in excluded_audit_ids]
                if stable_snapshot != checked_baseline:
                    raise AgentConflict("local validation complete post-finalization baseline changed before ACK")
                if prior_row is not None:
                    prior = prior_row.get("detail_json", {}).get("acp_control") if isinstance(prior_row.get("detail_json"), dict) else None
                    if prior != confirmation or prior_row.get("audit_root_run_id") != root_id:
                        raise AgentConflict("local validation handoff confirmation retry changed")
                    return validate_local_validation_backend_confirmation(prior)
                run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:id FOR UPDATE",
                                {"id": final_row["run_id"]})
                if run is None or run.get("root_run_id") != root_id:
                    raise AgentConflict("local validation handoff AgentRun is missing")
                self._record_audit_row(run, action=_LOCAL_VALIDATION_CONFIRMATION_ACTION,
                    outcome="confirmed", resource_type="runtime_root", resource_id=root_id,
                    detail={"acp_control": confirmation}, connection=connection, audit_id=confirm_id)
                return confirmation

    def confirm_local_validation_ack(self, *, final_receipt: object, runtime_observation: object,
                                     operator_uid: int, operator_name: str) -> dict[str, Any]:
        """Append one immutable Backend confirmation for the exact Runtime release proof."""
        try:
            final = validate_local_validation_final_receipt(final_receipt)
            observation = validate_local_validation_release_observation(runtime_observation)
            operator_name = _principal(operator_name, field="operator_name")
        except (TypeError, ValueError) as exc:
            raise AgentConflict("local validation confirmation evidence is malformed") from exc
        if (type(operator_uid) is not int or not 0 <= operator_uid <= 2**31 - 1
                or observation["ack_intent"]["final_receipt"] != final):
            raise AgentConflict("local validation Runtime observation differs from its final receipt")
        root_id = final["root_run_id"]
        scope = final["scope"]
        intent = observation["ack_intent"]
        confirmation_base = {
            "schema_version": _LOCAL_VALIDATION_CONFIRMATION_SCHEMA,
            "root_run_id": root_id,
            "final_receipt_sha256": final["receipt_sha256"],
            "runtime_observation": observation,
            "operator_uid": operator_uid,
            "operator_name": operator_name,
        }
        confirmation = confirmation_base | {"receipt_sha256": acp_binding_sha256(confirmation_base)}
        try:
            confirmation = validate_local_validation_backend_confirmation(confirmation)
        except (TypeError, ValueError) as exc:
            raise AgentConflict("constructed local validation confirmation is invalid") from exc
        confirm_audit_id = _local_validation_final_audit_id(root_id, "confirmation")
        gate_engine = getattr(self, "runtime_authority_guard_engine", None)
        if gate_engine is None:
            raise AgentPersistenceError("local validation confirmation writer gate is unavailable")
        with transaction(gate_engine) as gate_connection:
            gate_connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
            self._lifecycle_lock(gate_connection, "runtime-authority:agent-writers")
            with self._transaction() as connection:
                connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
                self._lifecycle_lock(connection, "runtime-authority:current")
                self._lifecycle_lock(connection, "workspace-reset|" + scope["workspace_id"])
                self._lifecycle_lock(connection, "root:" + root_id)
                authority = self._require_current_runtime_boot(
                    connection, scope["runtime_boot_id"], required=True)
                if authority.get("epoch") != intent["runtime_authority_epoch"]:
                    raise AgentConflict("local validation Runtime authority epoch changed")
                self._require_lifecycle_workspace(
                    connection, scope["owner_principal"], scope["workspace_id"], terminal_cleanup=True)
                root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root FOR UPDATE",
                                 {"root": root_id})
                final_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id,
                        r.owner_principal AS audit_owner_principal,r.actor_principal AS audit_actor_principal,
                        r.session_id AS audit_session_id,r.trace_id AS audit_trace_id,
                        r.dsh_run_id AS audit_generation_id,t.workspace_id AS audit_workspace_id,
                        t.session_id AS turn_session_id,t.trace_id AS turn_trace_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                    JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                    WHERE a.audit_id=:id FOR SHARE""",
                    {"id": _local_validation_final_audit_id(root_id, "terminal")})
                stored_final = _local_validation_final_from_audit_row(final_row, root_id)
                if (root is None or stored_final != final
                        or root.get("owner_principal") != scope["owner_principal"]
                        or root.get("workspace_id") != scope["workspace_id"]
                        or root.get("session_id") != scope["session_id"]
                        or root.get("trace_id") != scope["trace_id"]
                        or root.get("authority_status") != "closed"
                        or root.get("status") not in {"completed", "failed", "cancelled", "interrupted"}
                        or root.get("terminal_sequence") != final["terminal_event_receipt"]["sequence"]
                        or root.get("terminal_event_sha256") != final["terminal_event_receipt"]["event_sha256"]
                        or root.get("terminal_acp_ingress_sequence") != final["terminal_acp_ingress_sequence"]
                        or root.get("terminal_acp_ingress_sha256") != final["terminal_acp_ingress_sha256"]
                        or root.get("terminal_unknown_claim_count") != final["terminal_unknown_claim_count"]
                        or root.get("terminal_unknown_claims_sha256") != final["terminal_unknown_claims_sha256"]
                        or final_row.get("audit_owner_principal") != scope["owner_principal"]
                        or final_row.get("audit_actor_principal") != f"byq-product-agent-{scope['session_id']}"
                        or final_row.get("audit_generation_id") != scope["generation_id"]
                        or final_row.get("audit_workspace_id") != scope["workspace_id"]
                        or final_row.get("audit_session_id") != scope["session_id"]
                        or final_row.get("audit_trace_id") != scope["trace_id"]
                        or final_row.get("turn_session_id") != scope["session_id"]
                        or final_row.get("turn_trace_id") != scope["trace_id"]):
                    raise AgentConflict("local validation final no longer matches its closed Root")
                reservation_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                    WHERE a.audit_id=:id FOR SHARE""",
                    {"id": local_validation_reconciliation_audit_id(root_id)})
                reservation = _local_validation_reservation_from_audit_row(reservation_row, root_id)
                if reservation is None:
                    raise AgentConflict("local validation confirmation has no exact reservation")
                known_scope = reservation["scope"]
                if (reservation["claim_id"] != final["claim_id"]
                        or reservation["task_id"] != final["task_id"]
                        or final["reservation_sha256"] != reservation["reservation_sha256"]
                        or reservation["authority_boot_id"] != scope["runtime_boot_id"]
                        or any(scope[key] != known_scope[field] for key, field in {
                            "owner_principal": "owner_principal", "workspace_id": "workspace_id",
                            "session_id": "session_id", "trace_id": "trace_id",
                            "generation_id": "generation"}.items())):
                    raise AgentConflict("local validation reservation differs from its final scope")
                disposition_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                    WHERE a.audit_id=:id FOR SHARE""",
                    {"id": _local_validation_final_audit_id(root_id, "disposition")})
                disposition = (disposition_row.get("detail_json", {}).get("acp_control")
                    if disposition_row and isinstance(disposition_row.get("detail_json"), dict) else None)
                disposition_base = ({key: value for key, value in disposition.items()
                                    if key != "receipt_sha256"} if isinstance(disposition, dict) else {})
                if (not isinstance(disposition, dict)
                        or set(disposition) != {"schema_version", "root_run_id", "reservation_sha256",
                            "claim_id", "task_id", "idempotency_key_sha256", "disposition",
                            "source_rows_sha256", "receipt_sha256"}
                        or disposition_row.get("audit_root_run_id") != root_id
                        or disposition_row.get("action") != _LOCAL_VALIDATION_DISPOSITION_ACTION
                        or disposition_row.get("outcome") != final["disposition"]
                        or disposition_row.get("resource_type") != "runtime_root"
                        or disposition_row.get("resource_id") != root_id
                        or disposition_row.get("detail_json") != {"acp_control": disposition}
                        or disposition.get("schema_version") != _LOCAL_VALIDATION_DISPOSITION_SCHEMA
                        or disposition.get("root_run_id") != root_id
                        or disposition.get("reservation_sha256") != reservation["reservation_sha256"]
                        or disposition.get("claim_id") != final["claim_id"]
                        or disposition.get("task_id") != final["task_id"]
                        or disposition.get("disposition") != final["disposition"]
                        or disposition.get("source_rows_sha256") != final["source_rows_sha256"]
                        or not hmac.compare_digest(acp_binding_sha256(disposition_base),
                                                   disposition.get("receipt_sha256", ""))
                        or disposition.get("receipt_sha256") != final["disposition_sha256"]):
                    raise AgentConflict("local validation disposition audit is inconsistent")
                locked_ingress = execute(connection, """SELECT * FROM agent_acp_tool_ingress_observations
                    WHERE root_run_id=:root ORDER BY mcp_request_id FOR UPDATE""", {"root": root_id})
                unknown = [item for item in locked_ingress if item.get("status") == "unknown"]
                if (len(unknown) != 1 or len(unknown) != final["unknown_ingress_count"]
                        or unknown[0].get("mcp_request_id") != reservation["mcp_request_id"]
                        or _local_validation_unknown_ingress_digest(unknown)
                           != final["unknown_ingress_sha256"]):
                    raise AgentConflict("local validation raw unknown ingress facts changed")
                terminal_snapshot = self._acp_terminal_evidence_snapshot(connection, root_id)
                if any(terminal_snapshot[field] != final[field] for field in (
                        "terminal_acp_ingress_sequence", "terminal_acp_ingress_sha256",
                        "terminal_unknown_claim_count", "terminal_unknown_claims_sha256")):
                    raise AgentConflict("local validation terminal raw facts changed")
                claim = fetch_one(connection, "SELECT * FROM agent_domain_call_claims WHERE claim_id=:id FOR UPDATE",
                                  {"id": final["claim_id"]})
                if (claim is None or claim.get("root_run_id") != root_id
                        or claim.get("task_id") != final["task_id"]
                        or claim.get("status") != final["claim_status"]
                        or claim.get("action") != "byq_strategy_validate"
                        or claim.get("idempotency_key") != reservation["idempotency_key"]
                        or claim.get("request_sha256") != reservation["request_sha256"]
                        or claim.get("input_sha256") != reservation["input_sha256"]
                        or hashlib.sha256(claim.get("idempotency_key", "").encode("utf-8")).hexdigest()
                           != final["idempotency_key_sha256"]):
                    raise AgentConflict("local validation original claim changed")
                # Serialize the original-key business preimage through confirmation,
                # using the same lock order as local validation prepare/close.
                key_lock = f"research-artifact|{claim['task_id']}|{claim['idempotency_key']}"
                execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))", {"scope": key_lock})
                fetch_one(connection, "SELECT task_id FROM research_tasks WHERE task_id=:id FOR UPDATE",
                          {"id": claim["task_id"]})
                fetch_one(connection, """SELECT artifact_id FROM artifacts WHERE task_id=:task
                    AND idempotency_key=:key FOR UPDATE""", {
                    "task": claim["task_id"], "key": claim["idempotency_key"]})
                fetch_one(connection, """SELECT artifact_id FROM artifact_submission_receipts
                    WHERE task_id=:task AND idempotency_key=:key FOR UPDATE""", {
                    "task": claim["task_id"], "key": claim["idempotency_key"]})
                snapshot = self._local_validation_frozen_snapshot(
                    connection, root_id, final["task_id"], claim["idempotency_key"])
                claim_fact = next(item for item in snapshot["agent_domain_call_claims"]
                                  if item["claim_id"] == final["claim_id"])
                callback_fact = next((item for item in snapshot["agent_audit"]
                    if item["audit_id"] == local_validation_callback_exit_audit_id(final["claim_id"])), None)
                if callback_fact is None:
                    raise AgentConflict("local validation callback exit audit is unavailable")
                callback_row = fetch_one(connection, """SELECT a.*,
                        r.root_run_id AS audit_root_run_id,
                        r.owner_principal AS audit_owner_principal,
                        r.actor_principal AS audit_actor_principal,
                        t.workspace_id AS audit_workspace_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                    JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                    WHERE a.audit_id=:id AND r.root_run_id=:root FOR SHARE""",
                    {"id": local_validation_callback_exit_audit_id(final["claim_id"]), "root": root_id})
                callback = _local_validation_callback_exit_from_audit_row(callback_row, final["claim_id"])
                if callback is None or callback["mcp_request_id"] != reservation["mcp_request_id"]:
                    raise AgentConflict("local validation callback exit differs from its reserved ingress")
                source_sha = acp_binding_sha256({"claim": claim_fact,
                    "business_facts": snapshot["local_validation_business_facts"],
                    "callback_exit": callback_fact})
                if source_sha != final["source_rows_sha256"]:
                    raise AgentConflict("local validation source rows changed after close")
                prior = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                    WHERE a.audit_id=:id FOR UPDATE""", {"id": confirm_audit_id})
                if prior is not None:
                    stored = prior.get("detail_json", {}).get("acp_control") \
                        if isinstance(prior.get("detail_json"), dict) else None
                    if (prior.get("audit_root_run_id") != root_id
                            or prior.get("run_id") != final_row.get("run_id")
                            or prior.get("owner_principal") != final_row.get("owner_principal")
                            or prior.get("actor_principal") != final_row.get("actor_principal")
                            or prior.get("action") != _LOCAL_VALIDATION_CONFIRMATION_ACTION
                            or prior.get("outcome") != "confirmed"
                            or prior.get("resource_type") != "runtime_root"
                            or prior.get("resource_id") != root_id
                            or prior.get("detail_json") != {"acp_control": stored}
                            or stored != confirmation):
                        raise AgentConflict("local validation confirmation retry changed")
                    return stored
                run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:id FOR UPDATE",
                                {"id": final_row["run_id"]})
                if run is None or run.get("root_run_id") != root_id:
                    raise AgentConflict("local validation AgentRun is unavailable for confirmation")
                self._record_audit_row(run, action=_LOCAL_VALIDATION_CONFIRMATION_ACTION,
                    outcome="confirmed", resource_type="runtime_root", resource_id=root_id,
                    detail={"acp_control": confirmation}, connection=connection, audit_id=confirm_audit_id)
                return confirmation

    @staticmethod
    def _historical_validate_runtime_result(
        runtime_result: object,
        *,
        frozen: dict[str, Any],
        product_control_key: bytes,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Independently verify the helper result and original signed Product receipt."""
        from .domain_call_admission import acp_binding_sha256

        if (not isinstance(runtime_result, dict)
                or set(runtime_result) != _HISTORICAL_RUNTIME_RESULT_FIELDS
                or runtime_result.get("status") != "supplemented"
                or runtime_result.get("root_run_id") != _HISTORICAL_AUDIT_ROOT_ID
                or runtime_result.get("native_root_session_id") != frozen["native_root_session_id"]
                or runtime_result.get("backend_snapshot_sha256") != frozen["snapshot_sha256"]):
            raise AgentConflict("Runtime cleanup result does not match the frozen Backend snapshot")
        if not isinstance(product_control_key, bytes) or not 32 <= len(product_control_key) <= 512:
            raise AgentConflict("Product control key size is invalid")
        configured_hash = os.environ.get(_HISTORICAL_CONTROL_KEY_SHA_ENV)
        if (not isinstance(configured_hash, str)
                or _SHA256_PATTERN.fullmatch(configured_hash) is None
                or not hmac.compare_digest(hashlib.sha256(product_control_key).hexdigest(), configured_hash)):
            raise AgentConflict("Product control key does not match the Backend trust anchor")

        full_scope = runtime_result.get("scope")
        if (not isinstance(full_scope, dict) or set(full_scope) != PRODUCT_SCOPE_KEYS
                or any(not isinstance(key, str) or not isinstance(value, str)
                       for key, value in full_scope.items())
                or any(full_scope.get(key) != value for key, value in frozen["scope"].items())):
            raise AgentConflict("Runtime cleanup scope differs from the locked Backend Root")
        digest_fields = (
            "backend_snapshot_sha256", "binding_sha256_before", "binding_sha256_after",
            "product_cleanup_receipt_sha256", "product_cleanup_scope_digest",
        )
        if any(not isinstance(runtime_result.get(field), str)
               or _SHA256_PATTERN.fullmatch(runtime_result[field]) is None
               for field in digest_fields):
            raise AgentConflict("Runtime cleanup result contains an invalid digest")
        if runtime_result["binding_sha256_before"] == runtime_result["binding_sha256_after"]:
            raise AgentConflict("Runtime binding did not record the process-exit confirmation")

        raw_b64 = runtime_result.get("product_cleanup_receipt_raw_b64")
        if not isinstance(raw_b64, str) or len(raw_b64) > 8192:
            raise AgentConflict("Runtime cleanup receipt encoding is invalid")
        try:
            raw = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        except (UnicodeError, binascii.Error, ValueError) as exc:
            raise AgentConflict("Runtime cleanup receipt is not canonical base64") from exc
        if not raw or base64.b64encode(raw).decode("ascii") != raw_b64:
            raise AgentConflict("Runtime cleanup receipt is not canonical base64")
        raw_digest = hashlib.sha256(raw).hexdigest()
        if not hmac.compare_digest(raw_digest, runtime_result["product_cleanup_receipt_sha256"]):
            raise AgentConflict("Runtime cleanup receipt bytes differ from their reported digest")
        try:
            verified = verify_product_cleanup_receipt(
                raw,
                control_key=product_control_key,
                expected_scope=full_scope,
            )
        except (TypeError, ValueError) as exc:
            raise AgentConflict("signed Product cleanup receipt failed independent verification") from exc
        verified_scope = {key: verified[key] for key in PRODUCT_SCOPE_KEYS}
        if (verified_scope != full_scope
                or verified.get("scope_digest") != runtime_result["product_cleanup_scope_digest"]
                or verified.get("cleanup") != "proven"):
            raise AgentConflict("signed Product cleanup receipt differs from the Runtime result")
        # Keep this explicit equality check next to the shared MAC verifier: the
        # Runtime helper's booleans are not authority for this Backend write.
        if acp_binding_sha256(verified_scope) != acp_binding_sha256(full_scope):
            raise AgentConflict("signed Product cleanup receipt scope changed")
        return dict(full_scope), verified

    @staticmethod
    def _historical_reconciliation_receipt(
        frozen: dict[str, Any],
        *,
        full_scope: dict[str, str],
        runtime_result: dict[str, Any],
        product_receipt: dict[str, Any],
        operator_uid: int,
        operator_name: str,
    ) -> dict[str, Any]:
        from .domain_call_admission import acp_binding_sha256

        unknown_ingresses = [{
            "mcp_request_id": row["mcp_request_id"],
            "sequence": row["sequence"],
            "event_sha256": row["event_sha256"],
            "arguments_sha256": row["arguments_sha256"],
            "settlement_sha256": acp_binding_sha256(row["settlement_json"]),
            "status": "unknown",
        } for row in frozen["unknown_rows"]]
        empty_claims_sha256 = acp_binding_sha256({
            "schema_version": "byq-acp-unknown-claims.v1",
            "root_run_id": _HISTORICAL_AUDIT_ROOT_ID,
            "claims": [],
        })
        base = {
            "schema_version": _HISTORICAL_RECONCILIATION_SCHEMA,
            "root_run_id": _HISTORICAL_AUDIT_ROOT_ID,
            "scope": full_scope,
            "native_root_session_id": frozen["native_root_session_id"],
            "authority_epoch": _HISTORICAL_AUTHORITY_EPOCH,
            "agent_run_ids": [
                _HISTORICAL_AUDIT_ROOT_RUN_ID,
                _HISTORICAL_AUDIT_CHILD_RUN_ID,
            ],
            "native_registrations_sha256": acp_binding_sha256(frozen["native_registrations"]),
            "original_ingress_rows_sha256": _historical_ingress_rows_sha256(
                frozen["ingress_rows"]),
            "unknown_count": 2,
            "unknown_disposition": _HISTORICAL_RECONCILIATION_OUTCOME,
            "unknown_ingresses": unknown_ingresses,
            "domain_claim_count": 0,
            "terminal_unknown_claims_sha256": empty_claims_sha256,
            "backend_snapshot_sha256": frozen["snapshot_sha256"],
            "product_cleanup_receipt_sha256": runtime_result["product_cleanup_receipt_sha256"],
            "product_cleanup_scope_digest": runtime_result["product_cleanup_scope_digest"],
            "runner_instance_id": product_receipt["runner_instance_id"],
            "cleanup_reason": product_receipt["reason"],
            "cleanup_code": product_receipt["code"],
            "cleanup_signal": product_receipt["signal"],
            "binding_sha256_before": runtime_result["binding_sha256_before"],
            "binding_sha256_after": runtime_result["binding_sha256_after"],
            "terminal_event_receipt": frozen["terminal_receipt"],
            "operator_uid": operator_uid,
            "operator_name": operator_name,
        }
        return base | {"receipt_sha256": acp_binding_sha256(base)}

    def finalize_historical_audit_reconciliation(
        self,
        *,
        runtime_result: object,
        arguments_by_request: object,
        product_control_key: bytes,
        operator_uid: int,
        operator_name: str,
    ) -> dict[str, Any]:
        """Verify signed cleanup, persist one proof, and close the existing completed Root."""
        from .domain_call_admission import acp_binding_sha256

        if type(operator_uid) is not int or operator_uid < 0 or operator_uid > 2**31 - 1:
            raise AgentConflict("Engineering operator uid is invalid")
        try:
            operator_name = _principal(operator_name, field="operator_name")
        except (TypeError, ValueError) as exc:
            raise AgentConflict("Engineering operator name is invalid") from exc

        with self._transaction() as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            for request_id in sorted(_HISTORICAL_AUDIT_UNKNOWN):
                self._lifecycle_lock(connection, "acp-mcp-request:" + request_id)
            self._lifecycle_lock(connection, "root:" + _HISTORICAL_AUDIT_ROOT_ID)
            self._lifecycle_lock(connection, "domain-call-session:" + _HISTORICAL_AUDIT_SESSION_ID)
            root_identity = fetch_one(connection, "SELECT owner_principal FROM agent_runtime_turns "
                                      "WHERE root_run_id=:root",
                                      {"root": _HISTORICAL_AUDIT_ROOT_ID})
            if root_identity is None:
                raise AgentNotFound("fixed historical runtime Root is absent")
            reserved_row = _historical_reconciliation_row(
                connection, _HISTORICAL_AUDIT_ROOT_ID)
            if reserved_row is None:
                self._require_current_runtime_boot(connection, _HISTORICAL_AUDIT_BOOT_ID, required=True)
            self._require_lifecycle_workspace(
                connection,
                _principal(root_identity.get("owner_principal"), field="owner_principal"),
                _HISTORICAL_AUDIT_WORKSPACE_ID,
            )

            # Match the existing root->registration lock order used by terminal
            # close, and take row locks over every evidence family we recheck.
            runtime_registrations = execute(connection, """SELECT registration_fingerprint
                FROM agent_runtime_registrations WHERE root_run_id=:root
                ORDER BY registration_fingerprint""", {"root": _HISTORICAL_AUDIT_ROOT_ID})
            for registration in runtime_registrations:
                self._lifecycle_lock(connection, "registration:" + registration["registration_fingerprint"])
            execute(connection, """SELECT root_run_id FROM agent_runtime_turns
                WHERE root_run_id=:root FOR UPDATE""", {"root": _HISTORICAL_AUDIT_ROOT_ID})
            execute(connection, """SELECT run_id FROM agent_runs
                WHERE root_run_id=:root ORDER BY run_id FOR UPDATE""",
                {"root": _HISTORICAL_AUDIT_ROOT_ID})
            execute(connection, """SELECT native_agent_session_id FROM agent_acp_native_agent_registrations
                WHERE root_run_id=:root ORDER BY native_agent_session_id FOR UPDATE""",
                {"root": _HISTORICAL_AUDIT_ROOT_ID})
            execute(connection, """SELECT mcp_request_id FROM agent_acp_tool_ingress_observations
                WHERE root_run_id=:root ORDER BY sequence FOR UPDATE""",
                {"root": _HISTORICAL_AUDIT_ROOT_ID})
            execute(connection, """SELECT claim_id FROM agent_domain_call_claims
                WHERE root_run_id=:root ORDER BY claim_id FOR UPDATE""",
                {"root": _HISTORICAL_AUDIT_ROOT_ID})

            allow_closed = reserved_row is not None
            frozen = self._historical_audit_snapshot(
                connection,
                arguments_by_request=arguments_by_request,
                allow_closed=allow_closed,
                lock_claims=True,
            )
            full_scope, verified_product_receipt = self._historical_validate_runtime_result(
                runtime_result,
                frozen=frozen,
                product_control_key=product_control_key,
            )
            expected_proof = self._historical_reconciliation_receipt(
                frozen,
                full_scope=full_scope,
                runtime_result=runtime_result,
                product_receipt=verified_product_receipt,
                operator_uid=operator_uid,
                operator_name=operator_name,
            )

            if reserved_row is not None:
                existing_proof = _historical_receipt_from_audit_row(
                    reserved_row, _HISTORICAL_AUDIT_ROOT_ID)
                if existing_proof != expected_proof:
                    raise AgentConflict("historical reconciliation retry differs from its immutable proof")
                terminal_receipt = frozen["terminal_receipt"]
                return {
                    "schema_version": _HISTORICAL_RECONCILIATION_SCHEMA,
                    "status": "reconciled",
                    "receipt": existing_proof,
                    "runtime_lifecycle_receipt": terminal_receipt,
                }

            if allow_closed:
                raise AgentConflict("closed historical Root has no reconciliation proof")
            run = next(row for row in frozen["runs"]
                       if row["run_id"] == _HISTORICAL_AUDIT_ROOT_RUN_ID)
            self._record_audit_row(
                run,
                action=_HISTORICAL_RECONCILIATION_ACTION,
                outcome=_HISTORICAL_RECONCILIATION_OUTCOME,
                resource_type="runtime_root",
                resource_id=_HISTORICAL_AUDIT_ROOT_ID,
                detail={"acp_control": expected_proof},
                connection=connection,
                audit_id=historical_audit_reconciliation_id(_HISTORICAL_AUDIT_ROOT_ID),
            )
            event = frozen["terminal_event"]
            runtime_lifecycle_receipt = self.consume_runtime_lifecycle_event(
                event,
                _connection=connection,
                trusted_owner=frozen["scope"]["owner_principal"],
                trusted_workspace=frozen["scope"]["workspace_id"],
                trusted_session_id=frozen["scope"]["session_id"],
                trusted_trace_id=frozen["scope"]["trace_id"],
                trusted_boot_id=frozen["scope"]["runtime_boot_id"],
            )
            if runtime_lifecycle_receipt != frozen["terminal_receipt"]:
                raise AgentConflict("existing historical terminal receipt changed during close")
            return {
                "schema_version": _HISTORICAL_RECONCILIATION_SCHEMA,
                "status": "reconciled",
                "receipt": expected_proof,
                "runtime_lifecycle_receipt": runtime_lifecycle_receipt,
            }

    @classmethod
    def from_env(cls) -> "AgentResearchStore":
        return cls()

    def start_run(self, payload: object, *, trusted_owner: str | None = None, trusted_actor: str | None = None,
                  trusted_workspace: str | None = None, trusted_boot_id: str | None = None,
                  trusted_root_run_id: str | None = None, trusted_acp_registration: dict | None = None,
                  require_runtime_binding: bool = False, trusted_judgment_registration: bool = False,
                  _connection=None) -> dict[str, object]:
        if not isinstance(payload, dict):
            raise ValueError("agent run request must be an object")
        allowed = {"owner_principal", "actor_principal", "role_id", "trace_id", "session_id", "dsh_run_id", "parent_run_id", "idempotency_key"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"agent run request has unknown fields: {', '.join(unknown)}")
        owner = _principal(trusted_owner or payload.get("owner_principal"), field="owner_principal")
        actor = _principal(trusted_actor or payload.get("actor_principal") or owner, field="actor_principal")
        if trusted_owner and payload.get("owner_principal") not in {None, trusted_owner}:
            raise AgentUnauthorized("agent owner does not match trusted product context")
        if trusted_actor and payload.get("actor_principal") not in {None, trusted_actor}:
            raise AgentUnauthorized("agent actor does not match trusted product context")
        role_id = _text(payload.get("role_id"), field="role_id", max_length=64)
        role = _ALL_ROLE_BY_ID.get(role_id)
        if role is None:
            raise ValueError("unknown agent role")
        if role_id in _INTERNAL_ROLE_BY_ID and not trusted_judgment_registration:
            raise AgentForbidden("private research-judgment role requires trusted Backend registration")
        trace_id = _trace(payload.get("trace_id"), field="trace_id")
        session_id = _trace(payload.get("session_id"), field="session_id")
        dsh_run_id = _trace(payload.get("dsh_run_id") or session_id, field="dsh_run_id")
        parent_run_id = payload.get("parent_run_id")
        if parent_run_id is not None:
            parent_run_id = _entity_id(parent_run_id, field="parent_run_id", prefix="agent_run")
        provided_parent_run_id = parent_run_id
        acp_identity = (self._normalize_acp_agent_identity(trusted_acp_registration)
                        if trusted_acp_registration is not None else None)
        if acp_identity is not None:
            if trusted_root_run_id != acp_identity["root_run_id"]:
                raise AgentUnauthorized("ACP root identity must come from trusted runtime headers")
            trusted_boot_id = _runtime_boot_id(trusted_boot_id)
            if trusted_boot_id != acp_identity["runtime_boot_id"]:
                raise AgentUnauthorized("ACP runtime boot does not match trusted runtime headers")
        key = _idempotency(payload.get("idempotency_key"))
        if require_runtime_binding and not trusted_workspace:
            raise AgentUnauthorized("runtime binding requires a trusted workspace")
        if trusted_boot_id is not None:
            trusted_boot_id = _runtime_boot_id(trusted_boot_id)
        fingerprint = (registration_fingerprint(owner, trusted_workspace, actor, trace_id, session_id, dsh_run_id, key)
                       if trusted_workspace else None)
        request = {
            "owner_principal": owner,
            "actor_principal": actor,
            "role_id": role_id,
            "role_version": role.version,
            "trace_id": trace_id,
            "session_id": session_id,
            "dsh_run_id": dsh_run_id,
            "parent_run_id": parent_run_id,
            "idempotency_key": key,
        }
        with (nullcontext(_connection) if _connection is not None else self._transaction()) as connection:
            authority = None
            if require_runtime_binding or trusted_boot_id is not None or acp_identity is not None:
                self._lifecycle_lock(connection, "runtime-authority:current")
                authority = self._require_current_runtime_boot(
                    connection, trusted_boot_id, required=require_runtime_binding or acp_identity is not None)
            if trusted_workspace:
                self._require_lifecycle_workspace(connection, owner, trusted_workspace)
            acp_scope = {"owner": owner, "workspace": trusted_workspace, "actor": actor,
                         "session": session_id, "trace": trace_id, "generation": dsh_run_id}
            binding = None
            if acp_identity is not None:
                self._lifecycle_lock(connection, "root:" + acp_identity["root_run_id"])
                _require_local_validation_root_unfenced(connection, acp_identity["root_run_id"])
                root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root",
                                 {"root": acp_identity["root_run_id"]})
                if root is None:
                    raise AgentConflict("ACP root is not yet registered by Backend")
                if (root["owner_principal"], root["workspace_id"], root["session_id"], root["trace_id"],
                        root["status"], root["authority_status"], root["authority_boot_id"]) != (
                        owner, trusted_workspace, session_id, trace_id, "active", "active", authority["boot_id"]):
                    raise AgentConflict("ACP root is not active under the exact current Backend scope")
                # ACP's verified native root/boot headers bind direct children
                # to the already durable root. Child AgentRuns do not invent a
                # second runtime registration fingerprint for the same root.
                binding = root
                expected_parent = self._derive_acp_parent_run(connection, acp_identity,
                    owner=owner, workspace=trusted_workspace, actor=actor, session=session_id,
                    trace=trace_id, generation=dsh_run_id, root_run_id=acp_identity["root_run_id"])
                if provided_parent_run_id is not None and provided_parent_run_id != expected_parent:
                    raise AgentConflict("ACP parent AgentRun must come from its exact native parent binding")
                parent_run_id = expected_parent
                request["parent_run_id"] = parent_run_id
                request["acp_native_registration"] = acp_identity
            request_hash = _hash(request)
            # Serialize a registration receipt with its independently observed
            # binding. No root row lock here: root consumers lock root then key.
            if fingerprint:
                self._lifecycle_lock(connection, "registration:" + fingerprint)
            self._lifecycle_lock(connection, "agent-key:" + _hash([owner, key]))
            existing = fetch_one(
                connection,
                "SELECT * FROM agent_runs WHERE owner_principal = :owner AND idempotency_key = :key",
                {"owner": owner, "key": key},
            )
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise AgentConflict("agent run idempotency key was reused")
                if authority is not None and existing.get("authority_boot_id") != authority["boot_id"]:
                    raise AgentConflict("agent run belongs to a superseded runtime boot")
                if acp_identity is not None:
                    prior = fetch_one(connection, """SELECT * FROM agent_acp_native_agent_registrations
                        WHERE root_run_id=:root AND native_agent_session_id=:native_agent""",
                        {"root": acp_identity["root_run_id"],
                         "native_agent": acp_identity["native_agent_session_id"]})
                    if (prior is None or not self._acp_registration_matches(prior, acp_identity,
                            scope=acp_scope, agent_run_id=existing["run_id"], parent_run_id=parent_run_id)
                            or prior["status"] not in {"pending", "bound"}):
                        raise AgentConflict("ACP exact AgentRun retry has no matching durable native registration")
                return self._run_row(existing)
            binding = binding or fetch_one(connection, """SELECT t.* FROM agent_runtime_registrations r
                JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                WHERE r.registration_fingerprint=:fingerprint""", {"fingerprint": fingerprint}) if fingerprint else None
            if binding and (binding["owner_principal"], binding["workspace_id"], binding["session_id"], binding["trace_id"]) != (owner, trusted_workspace, session_id, trace_id):
                raise AgentUnauthorized("runtime registration does not match trusted context")
            root_run_id = binding["root_run_id"] if binding else None
            status = binding["status"] if binding else ("pending_binding" if require_runtime_binding else "active")
            if binding and authority is not None and (
                    binding["authority_status"] == "authority_revoked_unconfirmed"
                    or binding["authority_boot_id"] != authority["boot_id"]):
                raise AgentConflict("runtime registration belongs to a superseded boot")
            if parent_run_id:
                parent = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id = :parent_run_id", {"parent_run_id": parent_run_id})
                if parent is None or parent["owner_principal"] != owner:
                    raise AgentForbidden("parent agent run is not owned by this principal")
                if (parent["status"] != "active" or parent.get("authority_status", "active") != "active"
                        or (authority is not None and parent.get("authority_boot_id") != authority["boot_id"])
                        or parent["actor_principal"] != actor
                        or parent["session_id"] != session_id or parent["dsh_run_id"] != dsh_run_id
                        or (root_run_id is not None and parent.get("root_run_id") != root_run_id)
                        or (not require_runtime_binding and parent.get("root_run_id") != root_run_id)):
                    raise AgentForbidden("parent agent run does not belong to this active runtime context")
                parent_role = _ALL_ROLE_BY_ID[parent["role_id"]]
                if role_id not in parent_role.delegate_to:
                    raise AgentForbidden("parent role is not authorized to delegate to this role")
            now = _now()
            run_id = _new_id("agent_run")
            execute(
                connection,
                """INSERT INTO agent_runs
                (run_id, owner_principal, actor_principal, role_id, role_version,
                 trace_id, session_id, dsh_run_id, parent_run_id, status, authority_status, authority_boot_id,
                 idempotency_key, request_hash, created_at, updated_at, version,
                 root_run_id, runtime_registration_fingerprint)
                VALUES (:run_id, :owner, :actor, :role_id, :role_version,
                        :trace_id, :session_id, :dsh_run_id, :parent_run_id, :status, :authority_status, :authority_boot_id,
                        :key, :request_hash, :created_at, :updated_at, 1, :root_run_id, :fingerprint)""",
                {"run_id": run_id, "owner": owner, "actor": actor, "role_id": role_id, "role_version": role.version,
                 "trace_id": trace_id, "session_id": session_id, "dsh_run_id": dsh_run_id, "parent_run_id": parent_run_id,
                 "authority_status": binding["authority_status"] if binding else "active",
                 "authority_boot_id": authority["boot_id"] if authority is not None else None,
                 "key": key, "request_hash": request_hash, "created_at": now, "updated_at": now,
                 "status": status, "root_run_id": root_run_id, "fingerprint": fingerprint},
            )
            row = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id = :run_id", {"run_id": run_id})
            if binding and row:
                self._record_runtime_binding_audit(connection, row, binding)
            if acp_identity is not None:
                self._insert_acp_pending_registration(connection, acp_identity, scope=acp_scope,
                    agent_run_id=run_id, parent_run_id=parent_run_id)
        assert row is not None
        return self._run_row(row)

    @staticmethod
    def _lifecycle_lock(connection: Any, key: str) -> None:
        execute(connection, "SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))", {"key": key})

    def current_runtime_authority(self) -> dict[str, object] | None:
        """Return only the non-secret current boot identity for readiness checks."""
        row = self._fetch_one("""SELECT boot_id, epoch FROM agent_runtime_authority_current
            WHERE authority_key='current'""")
        if row is None:
            return None
        return {"schema_version": "byq-runtime-authority-current.v1",
                "boot_id": row["boot_id"], "authority_epoch": row["epoch"], "status": "current"}

    def runtime_roots_for_scope(self, *, owner_principal: object, workspace_id: object,
                                session_id: object, trace_id: object) -> dict[str, object]:
        """Return an exact read-only projection of roots in one session scope."""
        owner = _principal(owner_principal, field="owner_principal")
        workspace = _trace(workspace_id, field="workspace_id")
        session = _trace(session_id, field="session_id")
        trace = _trace(trace_id, field="trace_id")
        sql = """SELECT root_run_id, status, authority_status,
                terminal_sequence, terminal_event_sha256,
                terminal_acp_ingress_sequence, terminal_acp_ingress_sha256,
                terminal_unknown_claim_count, terminal_unknown_claims_sha256
            FROM agent_runtime_turns
            WHERE owner_principal=:owner AND workspace_id=:workspace
              AND session_id=:session AND trace_id=:trace
            ORDER BY created_at, root_run_id"""
        params = {"owner": owner, "workspace": workspace, "session": session, "trace": trace}
        rows = self._execute(sql, params)
        operator_rows: dict[str, dict[str, object]] = {}
        local_rows: dict[str, dict[str, object]] = {}
        local_pre_ack_rows: dict[str, dict[str, object]] = {}
        for root in rows:
            root_id = root["root_run_id"]
            final_row = self._fetch_one("""SELECT a.*, r.root_run_id AS audit_root_run_id,
                    r.owner_principal AS audit_owner_principal,
                    r.actor_principal AS audit_actor_principal,
                    r.session_id AS audit_session_id, r.trace_id AS audit_trace_id,
                    r.dsh_run_id AS audit_generation_id,
                    t.workspace_id AS audit_workspace_id, t.session_id AS turn_session_id,
                    t.trace_id AS turn_trace_id
                FROM agent_audit a
                LEFT JOIN agent_runs r ON r.run_id=a.run_id
                LEFT JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                WHERE a.audit_id=:audit_id""",
                {"audit_id": _local_validation_final_audit_id(root_id, "terminal")})
            final = _local_validation_final_from_audit_row(final_row, root_id)
            if final is None:
                reservation_row = self._fetch_one("""SELECT a.*,r.root_run_id AS audit_root_run_id,
                        r.owner_principal AS audit_owner_principal,r.actor_principal AS audit_actor_principal,
                        t.workspace_id AS audit_workspace_id,t.session_id AS turn_session_id,
                        t.trace_id AS turn_trace_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                    JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                    WHERE a.audit_id=:id""", {"id": local_validation_reconciliation_audit_id(root_id)})
                if reservation_row is not None:
                    reservation = _local_validation_reservation_from_audit_row(reservation_row, root_id)
                    scope = reservation["scope"]
                    if (reservation_row.get("action") != _LOCAL_VALIDATION_RECONCILIATION_ACTION
                            or reservation_row.get("outcome") != _LOCAL_VALIDATION_RECONCILIATION_OUTCOME
                            or reservation_row.get("resource_type") != "runtime_root"
                            or reservation_row.get("resource_id") != root_id
                            or reservation_row.get("audit_owner_principal") != owner
                            or reservation_row.get("audit_workspace_id") != workspace
                            or reservation_row.get("turn_session_id") != session
                            or reservation_row.get("turn_trace_id") != trace
                            or scope["owner_principal"] != owner or scope["workspace_id"] != workspace
                            or scope["session_id"] != session or scope["trace_id"] != trace
                            or root.get("status") != "active" or root.get("authority_status") != "active"):
                        raise AgentConflict("local validation reservation projection differs from active Root")
                    callback_row = self._fetch_one("""SELECT a.*,r.root_run_id AS audit_root_run_id,
                            r.owner_principal AS audit_owner_principal,r.actor_principal AS audit_actor_principal,
                            t.workspace_id AS audit_workspace_id
                        FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                        JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                        WHERE a.audit_id=:id AND r.root_run_id=:root""", {
                        "id": local_validation_callback_exit_audit_id(reservation["claim_id"]),
                        "root": root_id})
                    callback = _local_validation_callback_exit_from_audit_row(callback_row, reservation["claim_id"])
                    if (callback is None or callback["root_run_id"] != root_id
                            or callback["receipt_sha256"] != reservation["callback_exit_sha256"]
                            or callback["mcp_request_id"] != reservation["mcp_request_id"]
                            or callback["scope"] != scope):
                        raise AgentConflict("local validation callback-exit projection differs from reservation")
                    local_pre_ack_rows[root_id] = {
                        "schema_version": "byq-local-validation-pre-ack-evidence.v1",
                        "reservation": reservation, "callback_exit": callback,
                    }
                continue
            scope = final["scope"]
            terminal = final["terminal_event_receipt"]
            if (root.get("authority_status") != "closed"
                    or root.get("status") not in {"completed", "failed", "cancelled", "interrupted"}
                    or terminal != lifecycle_receipt({"schema_version": "agent-run-lifecycle.v1",
                        "root_run_id": root_id, "sequence": terminal["sequence"],
                        "outcome": root.get("status")})
                    or terminal["sequence"] != root.get("terminal_sequence")
                    or terminal["event_sha256"] != root.get("terminal_event_sha256")
                    or final["terminal_acp_ingress_sequence"] != root.get("terminal_acp_ingress_sequence")
                    or final["terminal_acp_ingress_sha256"] != root.get("terminal_acp_ingress_sha256")
                    or final["terminal_unknown_claim_count"] != root.get("terminal_unknown_claim_count")
                    or final["terminal_unknown_claims_sha256"] != root.get("terminal_unknown_claims_sha256")
                    or scope["owner_principal"] != owner or scope["workspace_id"] != workspace
                    or scope["session_id"] != session or scope["trace_id"] != trace
                    or scope["root_run_id"] != root_id
                    or final_row.get("audit_root_run_id") != root_id
                    or final_row.get("audit_owner_principal") != owner
                    or final_row.get("audit_actor_principal") != f"byq-product-agent-{session}"
                    or final_row.get("audit_generation_id") != scope["generation_id"]
                    or final_row.get("audit_workspace_id") != workspace
                    or final_row.get("audit_session_id") != session
                    or final_row.get("audit_trace_id") != trace
                    or final_row.get("turn_session_id") != session
                    or final_row.get("turn_trace_id") != trace):
                raise AgentConflict("local validation terminal projection differs from its closed Root")
            confirmation_row = self._fetch_one("""SELECT a.*,r.root_run_id AS audit_root_run_id,
                    r.owner_principal AS audit_owner_principal,r.actor_principal AS audit_actor_principal,
                    t.workspace_id AS audit_workspace_id,t.session_id AS turn_session_id,
                    t.trace_id AS turn_trace_id
                FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                WHERE a.audit_id=:id""", {"id": _local_validation_final_audit_id(root_id, "confirmation")})
            successor_handoff_row = self._fetch_one("""SELECT a.*,r.root_run_id AS audit_root_run_id,
                    r.owner_principal AS audit_owner_principal,r.actor_principal AS audit_actor_principal,
                    t.workspace_id AS audit_workspace_id,t.session_id AS turn_session_id,
                    t.trace_id AS turn_trace_id
                FROM agent_audit a LEFT JOIN agent_runs r ON r.run_id=a.run_id
                LEFT JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                WHERE a.audit_id=:id""", {
                "id": _local_validation_final_audit_id(root_id, "confirmation_handoff_successor")})
            if successor_handoff_row is not None:
                predecessor_handoff_row = self._fetch_one("""SELECT a.*,r.root_run_id AS audit_root_run_id,
                        r.owner_principal AS audit_owner_principal,r.actor_principal AS audit_actor_principal,
                        t.workspace_id AS audit_workspace_id,t.session_id AS turn_session_id,
                        t.trace_id AS turn_trace_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                    JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                    WHERE a.audit_id=:id""", {
                    "id": _local_validation_final_audit_id(root_id, "confirmation_handoff")})
                prior_detail = (predecessor_handoff_row.get("detail_json")
                    if predecessor_handoff_row is not None else None)
                successor_detail = successor_handoff_row.get("detail_json")
                try:
                    prior_handoff = validate_local_validation_handoff(
                        prior_detail["acp_control"], final_receipt=final)
                    successor_handoff = validate_local_validation_handoff(
                        successor_detail["acp_control"], final_receipt=final)
                    prior_baseline = validate_local_validation_handoff_input({
                        "schema_version": _LOCAL_VALIDATION_HANDOFF_INPUT_SCHEMA,
                        "final_receipt": final,
                        "stopped_runtime_evidence": prior_handoff["stopped_runtime_evidence"],
                        "confirmation_baseline": prior_detail["confirmation_baseline"]})["confirmation_baseline"]
                except (KeyError, TypeError, ValueError) as exc:
                    raise AgentConflict("protected predecessor handoff projection is malformed") from exc
                if (predecessor_handoff_row.get("audit_root_run_id") != root_id
                        or predecessor_handoff_row.get("run_id") != final_row.get("run_id")
                        or predecessor_handoff_row.get("owner_principal") != owner
                        or predecessor_handoff_row.get("audit_owner_principal") != owner
                        or predecessor_handoff_row.get("actor_principal") != final_row.get("actor_principal")
                        or predecessor_handoff_row.get("audit_actor_principal") != final_row.get("actor_principal")
                        or predecessor_handoff_row.get("action") != _LOCAL_VALIDATION_HANDOFF_ACTION
                        or predecessor_handoff_row.get("outcome") != "confirmation_handoff_prepared"
                        or predecessor_handoff_row.get("resource_type") != "runtime_root"
                        or predecessor_handoff_row.get("resource_id") != root_id
                        or predecessor_handoff_row.get("audit_workspace_id") != workspace
                        or predecessor_handoff_row.get("turn_session_id") != session
                        or predecessor_handoff_row.get("turn_trace_id") != trace
                        or prior_detail != {"acp_control": prior_handoff,
                            "confirmation_baseline": prior_baseline}
                        or successor_detail.get("confirmation_baseline") != prior_baseline
                        or successor_handoff.get("predecessor_handoff_sha256") != prior_handoff["handoff_sha256"]
                        or prior_handoff["new_authority"]["boot_id"]
                           != "a06bfa20edec5f49110a39705bd629b7"
                        or prior_handoff["new_authority"]["epoch"] != 33):
                    raise AgentConflict("protected predecessor handoff projection changed")
            active_handoff_suffix = ("confirmation_handoff_successor" if successor_handoff_row is not None
                else "confirmation_handoff")
            observation = None
            confirmation = None
            if confirmation_row is not None:
                raw_confirmation = (confirmation_row.get("detail_json", {}).get("acp_control")
                    if isinstance(confirmation_row.get("detail_json"), dict) else None)
                try:
                    confirmation = validate_local_validation_backend_confirmation(raw_confirmation)
                except (TypeError, ValueError) as exc:
                    raise AgentConflict("local validation confirmation audit is malformed") from exc
                if (confirmation_row.get("audit_root_run_id") != root_id
                        or confirmation_row.get("run_id") != final_row.get("run_id")
                        or confirmation_row.get("owner_principal") != owner
                        or confirmation_row.get("audit_owner_principal") != owner
                        or confirmation_row.get("actor_principal") != final_row.get("actor_principal")
                        or confirmation_row.get("audit_actor_principal") != final_row.get("actor_principal")
                        or confirmation_row.get("action") != _LOCAL_VALIDATION_CONFIRMATION_ACTION
                        or confirmation_row.get("outcome") != "confirmed"
                        or confirmation_row.get("resource_type") != "runtime_root"
                        or confirmation_row.get("resource_id") != root_id
                        or confirmation_row.get("detail_json") != {"acp_control": raw_confirmation}
                        or confirmation["root_run_id"] != root_id
                        or confirmation["final_receipt_sha256"] != final["receipt_sha256"]
                        or confirmation_row.get("audit_workspace_id") != workspace
                        or confirmation_row.get("turn_session_id") != session
                        or confirmation_row.get("turn_trace_id") != trace):
                    raise AgentConflict("local validation confirmation audit differs from its exact Root")
                if confirmation.get("handoff") is not None:
                    handoff_row = self._fetch_one("""SELECT a.*,r.root_run_id AS audit_root_run_id,
                            r.owner_principal AS audit_owner_principal,r.actor_principal AS audit_actor_principal,
                            t.workspace_id AS audit_workspace_id,t.session_id AS turn_session_id,
                            t.trace_id AS turn_trace_id
                        FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                        JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                        WHERE a.audit_id=:id""", {
                        "id": _local_validation_final_audit_id(root_id, active_handoff_suffix)})
                    raw_handoff = (handoff_row.get("detail_json", {}).get("acp_control")
                        if handoff_row and isinstance(handoff_row.get("detail_json"), dict) else None)
                    raw_baseline = (handoff_row.get("detail_json", {}).get("confirmation_baseline")
                        if handoff_row and isinstance(handoff_row.get("detail_json"), dict) else None)
                    try:
                        checked_baseline = validate_local_validation_handoff_input({
                            "schema_version": _LOCAL_VALIDATION_HANDOFF_INPUT_SCHEMA,
                            "final_receipt": final,
                            "stopped_runtime_evidence": confirmation["handoff"]["stopped_runtime_evidence"],
                            "confirmation_baseline": raw_baseline,
                            **({"predecessor_runtime_stopped_evidence":
                                confirmation["handoff"]["predecessor_runtime_stopped_evidence"]}
                                if successor_handoff_row is not None else {})})["confirmation_baseline"]
                    except (KeyError, TypeError, ValueError) as exc:
                        raise AgentConflict("protected local handoff baseline is malformed") from exc
                    if (handoff_row is None or raw_handoff != confirmation["handoff"]
                            or handoff_row.get("detail_json") != {"acp_control": raw_handoff,
                                "confirmation_baseline": checked_baseline}
                            or acp_binding_sha256(checked_baseline)
                               != confirmation["handoff"]["confirmation_baseline_sha256"]
                            or handoff_row.get("audit_root_run_id") != root_id
                            or handoff_row.get("run_id") != final_row.get("run_id")
                            or handoff_row.get("owner_principal") != owner
                            or handoff_row.get("audit_owner_principal") != owner
                            or handoff_row.get("actor_principal") != final_row.get("actor_principal")
                            or handoff_row.get("audit_actor_principal") != final_row.get("actor_principal")
                            or handoff_row.get("action") != _LOCAL_VALIDATION_HANDOFF_ACTION
                            or handoff_row.get("outcome") != "confirmation_handoff_prepared"
                            or handoff_row.get("resource_type") != "runtime_root"
                            or handoff_row.get("resource_id") != root_id
                            or handoff_row.get("audit_workspace_id") != workspace
                            or handoff_row.get("turn_session_id") != session
                            or handoff_row.get("turn_trace_id") != trace):
                        raise AgentConflict("protected local handoff audit differs from its confirmation")
                observation = confirmation["runtime_observation"]
            handoff_receipt = confirmation.get("handoff") if confirmation is not None else None
            if handoff_receipt is None:
                handoff_row = self._fetch_one("""SELECT a.*,r.root_run_id AS audit_root_run_id,
                        r.owner_principal AS audit_owner_principal,r.actor_principal AS audit_actor_principal,
                        t.workspace_id AS audit_workspace_id,t.session_id AS turn_session_id,
                        t.trace_id AS turn_trace_id
                    FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                    JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                    WHERE a.audit_id=:id""", {
                    "id": _local_validation_final_audit_id(root_id, active_handoff_suffix)})
                if handoff_row is not None:
                    raw_handoff = (handoff_row.get("detail_json", {}).get("acp_control")
                        if isinstance(handoff_row.get("detail_json"), dict) else None)
                    try:
                        handoff_receipt = validate_local_validation_handoff(raw_handoff, final_receipt=final)
                        raw_baseline = handoff_row["detail_json"]["confirmation_baseline"]
                        checked_baseline = validate_local_validation_handoff_input({
                            "schema_version": _LOCAL_VALIDATION_HANDOFF_INPUT_SCHEMA,
                            "final_receipt": final,
                            "stopped_runtime_evidence": handoff_receipt["stopped_runtime_evidence"],
                            "confirmation_baseline": raw_baseline,
                            **({"predecessor_runtime_stopped_evidence":
                                handoff_receipt["predecessor_runtime_stopped_evidence"]}
                                if successor_handoff_row is not None else {})})["confirmation_baseline"]
                    except (KeyError, TypeError, ValueError) as exc:
                        raise AgentConflict("local validation handoff audit is malformed") from exc
                    if (handoff_row.get("audit_root_run_id") != root_id
                            or handoff_row.get("run_id") != final_row.get("run_id")
                            or handoff_row.get("owner_principal") != owner
                            or handoff_row.get("audit_owner_principal") != owner
                            or handoff_row.get("actor_principal") != final_row.get("actor_principal")
                            or handoff_row.get("audit_actor_principal") != final_row.get("actor_principal")
                            or handoff_row.get("action") != _LOCAL_VALIDATION_HANDOFF_ACTION
                            or handoff_row.get("outcome") != "confirmation_handoff_prepared"
                            or handoff_row.get("resource_type") != "runtime_root"
                            or handoff_row.get("resource_id") != root_id
                            or handoff_row.get("detail_json") != {"acp_control": handoff_receipt,
                                "confirmation_baseline": checked_baseline}
                            or acp_binding_sha256(checked_baseline)
                               != handoff_receipt["confirmation_baseline_sha256"]
                            or handoff_row.get("audit_workspace_id") != workspace
                            or handoff_row.get("turn_session_id") != session
                            or handoff_row.get("turn_trace_id") != trace):
                        raise AgentConflict("protected local handoff audit differs from its Root")
            if handoff_receipt is not None:
                successor_receipt = self._fetch_one("""SELECT epoch,receipt_json
                    FROM agent_runtime_authority_boot_receipts WHERE boot_id=:boot FOR SHARE""", {
                    "boot": handoff_receipt["new_authority"]["boot_id"]})
                if (successor_receipt is None
                        or successor_receipt.get("epoch") != handoff_receipt["new_authority"]["epoch"]
                        or not isinstance(successor_receipt.get("receipt_json"), dict)
                        or acp_binding_sha256(successor_receipt["receipt_json"])
                           != handoff_receipt["new_authority"]["boot_receipt_sha256"]):
                    raise AgentConflict("protected local handoff successor receipt changed")
            local_rows[root_id] = {
                "final_receipt": final,
                "runtime_observation": observation,
                "confirmation_receipt": confirmation,
                "handoff_receipt": handoff_receipt,
            }
        if any(row.get("authority_status") == "closed" and (
               (row.get("status") == "failed" and row["root_run_id"] not in local_rows)
               or (row.get("status") == "interrupted" and row.get("terminal_sequence") is None
                   and row.get("terminal_event_sha256") is None and row["root_run_id"] not in local_rows)
               or row.get("status") == "completed") for row in rows):
            from .operator_process_fence import (
                ACK_ACTION, ACK_IDEMPOTENCY_PREFIX, PROCESS_FENCE_ACTION,
                PROCESS_FENCE_IDEMPOTENCY_PREFIX, HANDOFF_ACTION, HANDOFF_IDEMPOTENCY_PREFIX,
                HANDOFF_ACK_ACTION, HANDOFF_ACK_IDEMPOTENCY_PREFIX, OperatorProcessFenceHold,
                _validate_reserved_ack_row, _validate_reserved_proof_row,
                _validate_reserved_handoff_row, _validate_reserved_handoff_ack_row,
                require_workspace_process_fence_ack,
            )

            try:
                with self._transaction() as connection:
                    rows = execute(connection, sql, params)
                    require_workspace_process_fence_ack(connection, workspace)
                    audit_rows = execute(connection, """SELECT audit_id,actor_principal,action,
                            resource_type,resource_id,outcome,idempotency_key,request_sha256,
                            detail_json,response_json,created_at
                        FROM operations_audit WHERE resource_id=:workspace
                          AND (action IN (:proof_action,:ack_action,:handoff_action,:handoff_ack_action)
                               OR idempotency_key LIKE :proof_prefix
                               OR idempotency_key LIKE :ack_prefix
                               OR idempotency_key LIKE :handoff_prefix
                               OR idempotency_key LIKE :handoff_ack_prefix)
                        ORDER BY created_at,audit_id""", {
                            "workspace": workspace, "proof_action": PROCESS_FENCE_ACTION,
                            "ack_action": ACK_ACTION, "handoff_action": HANDOFF_ACTION,
                            "handoff_ack_action": HANDOFF_ACK_ACTION,
                            "proof_prefix": PROCESS_FENCE_IDEMPOTENCY_PREFIX + "%",
                            "ack_prefix": ACK_IDEMPOTENCY_PREFIX + "%",
                            "handoff_prefix": HANDOFF_IDEMPOTENCY_PREFIX + "%",
                            "handoff_ack_prefix": HANDOFF_ACK_IDEMPOTENCY_PREFIX + "%",
                        })
                    proofs: dict[str, dict[str, Any]] = {}
                    proof_rows: dict[str, dict[str, Any]] = {}
                    acknowledgements: dict[str, dict[str, Any]] = {}
                    handoffs: dict[str, dict[str, Any]] = {}
                    handoff_acks: dict[str, dict[str, Any]] = {}
                    for audit_row in audit_rows:
                        action = audit_row.get("action")
                        key = audit_row.get("idempotency_key")
                        if (action == HANDOFF_ACTION or isinstance(key, str)
                                and key.startswith(HANDOFF_IDEMPOTENCY_PREFIX)):
                            handoff = _validate_reserved_handoff_row(audit_row)
                            handoffs[handoff["operation_id"]] = handoff
                        elif (action == HANDOFF_ACK_ACTION or isinstance(key, str)
                              and key.startswith(HANDOFF_ACK_IDEMPOTENCY_PREFIX)):
                            ack = _validate_reserved_handoff_ack_row(audit_row)
                            handoff_acks[ack["operation_id"]] = ack
                        elif (action == PROCESS_FENCE_ACTION or isinstance(key, str)
                                and key.startswith(PROCESS_FENCE_IDEMPOTENCY_PREFIX)):
                            proof = _validate_reserved_proof_row(audit_row)
                            if proof["operation_id"] in proofs:
                                raise OperatorProcessFenceHold("duplicate process-fence proof for Workspace")
                            proofs[proof["operation_id"]] = proof
                            proof_rows[proof["operation_id"]] = audit_row
                        elif (action == ACK_ACTION or isinstance(key, str)
                              and key.startswith(ACK_IDEMPOTENCY_PREFIX)):
                            ack = _validate_reserved_ack_row(audit_row)
                            if ack["operation_id"] in acknowledgements:
                                raise OperatorProcessFenceHold("duplicate process-fence ACK for Workspace")
                            acknowledgements[ack["operation_id"]] = ack
                    roots_by_id = {row["root_run_id"]: row for row in rows}
                    for operation_id, proof in proofs.items():
                        root_id = proof["scope"]["root_run_id"]
                        root_row = roots_by_id.get(root_id)
                        if root_row is None:
                            continue
                        ack = acknowledgements.get(operation_id)
                        handoff_ack = handoff_acks.get(operation_id)
                        handoff = handoffs.get(operation_id)
                        if ((handoff is None) != (handoff_ack is None)
                                or (handoff is not None and (ack is not None
                                    or handoff.get("proof_receipt_sha256") != proof.get("receipt_sha256")
                                    or handoff.get("close_receipt_sha256") != _r2_digest(
                                        proof_rows[operation_id].get("response_json"))))):
                            raise OperatorProcessFenceHold("handoff differs from exact completed-cleanup proof")
                        failed_fact = proof.get("operator_failed_terminal")
                        completed_fact = proof.get("operator_completed_cleanup")
                        if ((ack is None and handoff_ack is None) or root_row.get("authority_status") != "closed"
                                or (failed_fact is None and completed_fact is None and (root_row.get("status") != "interrupted"
                                    or root_row.get("terminal_sequence") is not None
                                    or root_row.get("terminal_event_sha256") is not None))
                                or (failed_fact is not None and (root_row.get("status") != "failed"
                                    or root_row.get("terminal_sequence") != failed_fact["sequence"]
                                    or root_row.get("terminal_event_sha256") != failed_fact["event_sha256"]))
                                or (completed_fact is not None and (root_row.get("status") != "completed"
                                    or root_row.get("terminal_acp_ingress_sequence") != completed_fact["terminal_acp_ingress_sequence"]
                                    or root_row.get("terminal_acp_ingress_sha256") != completed_fact["terminal_acp_ingress_sha256"]
                                    or root_row.get("terminal_unknown_claim_count") != 0
                                    or root_row.get("terminal_unknown_claims_sha256") != completed_fact["terminal_unknown_claims_sha256"]))):
                            raise OperatorProcessFenceHold("operator fence proof does not match closed Root")
                        if root_id in operator_rows:
                            raise OperatorProcessFenceHold("multiple operator fence proofs target the same Root")
                        operator_projection = {
                            "schema_version": "byq-business-root-operator-process-fence.v1",
                            "operation_id": operation_id,
                            "outcome": "failed" if failed_fact is not None else "completed" if completed_fact is not None else "interrupted",
                            "ack_status": "confirmed",
                            "slot_release_status": "released",
                            "process_fence_receipt_sha256": proof["process_fence_receipt_sha256"],
                            ("operator_failed_terminal_receipt_sha256" if failed_fact is not None else
                             "operator_completed_cleanup_receipt_sha256" if completed_fact is not None
                             else "operator_interruption_receipt_sha256"):
                                (failed_fact or completed_fact or proof.get("operator_interruption"))["receipt_sha256"],
                            "close_receipt_sha256": (ack["terminal_ack_sha256"] if ack is not None
                                else handoff_ack["close_receipt_sha256"]),
                            "runtime_ack_sha256": (ack["runtime_ack_sha256"] if ack is not None
                                else _r2_digest(handoff_ack["runtime_observation"])),
                            "proof_receipt_sha256": proof["receipt_sha256"],
                            "ack_receipt_sha256": (ack["receipt_sha256"] if ack is not None
                                else handoff_ack["receipt_sha256"]),
                            "superseded_terminal": ack["superseded_terminal"] if ack is not None else None,
                            **({"original_terminal_receipt_sha256": completed_fact[
                                "original_terminal_receipt_sha256"], "scope": proof["scope"],
                                "terminal_acp_ingress_sequence": completed_fact["terminal_acp_ingress_sequence"],
                                "terminal_acp_ingress_sha256": completed_fact["terminal_acp_ingress_sha256"],
                                "terminal_unknown_claim_count": completed_fact["terminal_unknown_claim_count"],
                                "terminal_unknown_claims_sha256": completed_fact["terminal_unknown_claims_sha256"]}
                               if completed_fact is not None else {}),
                        }
                        if handoff_ack is not None:
                            operator_projection["handoff_receipt_sha256"] = handoff["handoff_sha256"]
                            operator_projection["handoff"] = handoff
                            operator_projection["close_receipt"] = proof_rows[operation_id]["response_json"]
                            operator_projection["runtime_observation"] = handoff_ack["runtime_observation"]
                            operator_projection["handoff_confirmation"] = handoff_ack
                        operator_rows[root_id] = operator_projection
            except (OperatorProcessFenceHold, OperatorProcessFenceContractError) as exc:
                raise AgentConflict("operator process-fence root projection is not fully confirmed") from exc
        return {
            "schema_version": "byq-business-root-status.v1",
            "roots": [{
                "root_run_id": row["root_run_id"],
                "status": row["status"],
                "authority_status": row["authority_status"],
                "terminal_sequence": row["terminal_sequence"],
                "terminal_event_sha256": row["terminal_event_sha256"],
                "terminal_acp_ingress_sequence": row["terminal_acp_ingress_sequence"],
                "terminal_acp_ingress_sha256": row["terminal_acp_ingress_sha256"],
                "terminal_unknown_claim_count": row["terminal_unknown_claim_count"],
                "terminal_unknown_claims_sha256": row["terminal_unknown_claims_sha256"],
                "operator_process_fence": operator_rows.get(row["root_run_id"]),
            } | ({"local_validation": local_rows[row["root_run_id"]]}
                 if row["root_run_id"] in local_rows else {})
              | ({"local_validation_pre_ack": local_pre_ack_rows[row["root_run_id"]]}
                 if row["root_run_id"] in local_pre_ack_rows else {}) for row in rows],
        }

    @staticmethod
    def _current_authority_row(connection, *, for_update: bool = False):
        suffix = " FOR UPDATE" if for_update else ""
        return fetch_one(connection, """SELECT boot_id, epoch, receipt_json
            FROM agent_runtime_authority_current WHERE authority_key='current'""" + suffix)

    @staticmethod
    def _workspace_roots_allow_start(connection, workspace: str, root_run_id: str) -> bool:
        """Both versions first verify candidate identity under the authority lock.

        Revocation alone is not closure. The Runner separately enforces capacity.
        """
        blocked = fetch_one(connection, """SELECT EXISTS (
            SELECT 1 FROM agent_runtime_turns
            WHERE workspace_id=:workspace AND root_run_id<>:root
              AND (status='active' OR authority_status<>'closed')
        ) AS blocked""", {"workspace": workspace, "root": root_run_id})
        return not bool(blocked["blocked"])

    def workspace_agent_admission(self, *, owner_principal: object, workspace_id: object,
                                  root_run_id: object, session_id: object,
                                  boot_id: object) -> dict[str, object]:
        """Read business-root closure before a singleton Adapter uses a slot.

        This is not a capacity lease. The static runner/Adapter supplies that
        fence; Backend preserves unresolved business roots across process loss.
        """
        owner = _principal(owner_principal, field="owner_principal")
        workspace = _trace(workspace_id, field="workspace_id")
        session = _trace(session_id, field="session_id")
        boot = _runtime_boot_id(boot_id)
        if not isinstance(root_run_id, str) or re.fullmatch(r"[0-9a-f]{32}", root_run_id) is None:
            raise ValueError("invalid exact root run identity")
        with self._transaction() as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            self._require_current_runtime_boot(connection, boot, required=True)
            self._require_lifecycle_workspace(connection, owner, workspace, terminal_cleanup=False)
            current = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root",
                                {"root": root_run_id})
            if current is not None and (
                    (current["owner_principal"], current["workspace_id"], current["session_id"])
                    != (owner, workspace, session)
                    or current["authority_boot_id"] != boot
                    or current["status"] != "active" or current["authority_status"] != "active"):
                raise AgentConflict("candidate root has no current workspace authority")
            if fetch_one(connection, "SELECT 1 FROM agent_session_isolations WHERE session_id=:session",
                         {"session": session}):
                raise AgentConflict("session isolated after verified interruption")
            can_start = self._workspace_roots_allow_start(connection, workspace, root_run_id)
        return {"schema_version": "byq-workspace-agent-admission.v1", "workspace_id": workspace,
                "boot_id": boot, "root_run_id": root_run_id,
                "can_start": can_start}

    @staticmethod
    def _qualified_admission_operator(actor_principal: object) -> dict[str, object]:
        prefix = "engineering:"
        if not isinstance(actor_principal, str) or not actor_principal.startswith(prefix):
            raise AgentConflict("qualified admission activation actor is invalid")
        name, separator, uid_text = actor_principal[len(prefix):].rpartition(":")
        if (not separator or not _is_bounded_utf8_text(name, 256)
                or not uid_text.isascii() or not uid_text.isdecimal()
                or len(uid_text) > 20 or (len(uid_text) > 1 and uid_text[0] == "0")):
            raise AgentConflict("qualified admission activation actor is invalid")
        uid = int(uid_text)
        if not 0 <= uid <= 2**32 - 1:
            raise AgentConflict("qualified admission activation actor is invalid")
        return {"uid": uid, "name": name}

    def _qualified_admission_start_binding(
        self, connection: Any, *, workspace_id: str, runner_identity: dict[str, str],
    ) -> dict[str, object]:
        """Verify the one private stored prepare/install/native activation chain.

        Keyed Runner records were checked by the private activation command
        before these reserved rows were written. This reader checks their
        persisted closed shapes and digest chain without loading a Product key.
        """
        identity = runner_identity
        instance_id = identity["runner_instance_id"]
        activation_rows = execute(connection, """SELECT audit_id,actor_principal,action,
                resource_type,resource_id,outcome,idempotency_key,request_sha256,
                detail_json,response_json FROM operations_audit
            WHERE action=:action AND resource_id=:instance
            ORDER BY created_at,audit_id FOR SHARE""",
            {"action": ACTIVATE_ACTION, "instance": instance_id})
        prepared_rows = execute(connection, """SELECT audit_id,actor_principal,action,
                resource_type,resource_id,outcome,idempotency_key,request_sha256,
                detail_json,response_json FROM operations_audit
            WHERE action=:action AND resource_id=:instance
            ORDER BY created_at,audit_id FOR SHARE""",
            {"action": PREPARE_ACTION, "instance": instance_id})
        if len(activation_rows) != 1 or len(prepared_rows) != 1:
            raise AgentConflict("qualified admission has no unique active runner anchor")

        activation_row = activation_rows[0]
        if (activation_row["outcome"] != "active"
                or not isinstance(activation_row["detail_json"], dict)
                or set(activation_row["detail_json"])
                != {"active", "native_facts", "engineering_observation", "install_record"}
                or not isinstance(activation_row["response_json"], dict)):
            raise AgentConflict("qualified admission active runner anchor is malformed")
        detail = activation_row["detail_json"]
        active = detail["active"]
        native_facts = detail["native_facts"]
        engineering_observation = detail["engineering_observation"]
        install_record = detail["install_record"]
        if (not isinstance(active, dict) or set(active) != BACKEND_ACTIVE_FIELDS
                or active.get("schema_version") != BACKEND_ACTIVE_SCHEMA
                or activation_row["response_json"] != active
                or not isinstance(native_facts, dict)
                or set(native_facts) != NATIVE_FACT_FIELDS
                or not isinstance(engineering_observation, dict)
                or set(engineering_observation) != ENGINEERING_OBSERVATION_FIELDS
                or not isinstance(install_record, dict)
                or set(install_record) != INSTALL_FIELDS | {"mac"}
                or install_record.get("schema_version") != INSTALL_SCHEMA):
            raise AgentConflict("qualified admission active runner anchor is malformed")

        runner_readback = native_facts.get("runner_readback")
        if (not isinstance(runner_readback, dict)
                or set(runner_readback) != RUNNER_READBACK_FIELDS
                or runner_readback.get("started_marker_absent") is not True):
            raise AgentConflict("qualified admission runner readback is invalid")
        instance = runner_readback.get("instance")
        birth_mode = runner_readback.get("birth_mode")
        if (not isinstance(instance, dict) or set(instance) != INSTANCE_FIELDS
                or not isinstance(birth_mode, dict)
                or set(birth_mode) != BIRTH_FIELDS | {"mac"}
                or birth_mode.get("schema_version") != BIRTH_SCHEMA
                or birth_mode.get("require_prebind") is not True
                or birth_mode.get("workspace_id") != workspace_id
                or birth_mode.get("runner_instance_id") != identity["runner_instance_id"]
                or birth_mode.get("runner_boot_id") != identity["runner_boot_id"]
                or birth_mode.get("state_generation") != identity["state_generation"]
                or birth_mode.get("instance_sha256") != prebind_digest(instance)
                or not isinstance(birth_mode.get("mac"), str)
                or _SHA256_PATTERN.fullmatch(birth_mode["mac"]) is None):
            raise AgentConflict("qualified admission runner birth binding is invalid")

        try:
            prepared = validate_prepared_receipt(
                install_record.get("prepared_receipt"), instance=instance,
            )
        except (PrebindContractError, TypeError, KeyError) as exc:
            raise AgentConflict("qualified admission prepared runner receipt is invalid") from exc
        expected_identity = {
            "runner_instance_id": instance.get("runner_instance_id"),
            "runner_boot_id": instance.get("runner_boot_id"),
            "state_generation": instance.get("state_generation"),
            "signed_instance_sha256": prebind_digest(instance),
        }
        if (any(identity.get(field) != value for field, value in expected_identity.items())
                or prepared.get("workspace_id") != workspace_id
                or prepared.get("runner_instance_id") != identity["runner_instance_id"]
                or prepared.get("runner_boot_id") != identity["runner_boot_id"]
                or prepared.get("state_generation") != identity["state_generation"]
                or prepared.get("signed_instance_sha256") != identity["signed_instance_sha256"]):
            raise AgentConflict("qualified admission runner identity differs from its active anchor")

        expected_install = {
            "status": "installed_nonactive",
            "authorizes_start": False,
            "workspace_id": workspace_id,
            "runner_instance_id": identity["runner_instance_id"],
            "runner_boot_id": identity["runner_boot_id"],
            "state_generation": identity["state_generation"],
            "signed_instance_sha256": prebind_digest(instance),
            "birth_mode_sha256": prebind_digest(birth_mode),
            "prepared_receipt_sha256": prepared["receipt_sha256"],
            "backend_binding_nonce": prepared["backend_binding_nonce"],
            "prepared_receipt": prepared,
            "readback_sha256": prebind_digest({
                "instance_sha256": prebind_digest(instance),
                "birth_mode_sha256": prebind_digest(birth_mode),
                "prepared_receipt_sha256": prepared["receipt_sha256"],
                "backend_binding_nonce": prepared["backend_binding_nonce"],
            }),
        }
        if (any(install_record.get(field) != value for field, value in expected_install.items())
                or not isinstance(install_record.get("mac"), str)
                or _SHA256_PATTERN.fullmatch(install_record["mac"]) is None
                or not isinstance(install_record.get("installed_at"), str)
                or not install_record["installed_at"]):
            raise AgentConflict("qualified admission install record differs from its prepared anchor")
        if (runner_readback.get("install_record") != install_record
                or native_facts.get("deployment") != prepared.get("deployment")
                or native_facts.get("state_volume") != prepared.get("state_volume")
                or engineering_observation.get("runner_readback_sha256")
                != prebind_digest(runner_readback)):
            raise AgentConflict("qualified admission native facts differ from the prepared anchor")

        prepared_row = prepared_rows[0]
        prepare_key = PREPARE_IDEMPOTENCY_PREFIX + prepared["operation_id"]
        prepare_request = {
            "schema_version": PREPARE_SCHEMA,
            "operation_id": prepared["operation_id"],
            "workspace_id": workspace_id,
            "instance": instance,
            "deployment": prepared["deployment"],
            "state_volume": prepared["state_volume"],
        }
        if set(prepare_request) != PREPARE_FIELDS:
            raise AgentConflict("qualified admission prepare request fields are invalid")
        prepared_request_sha256 = hashlib.sha256(prebind_canonical_json({
            "request": prepare_request, "operator": prepared["operator"],
        })).hexdigest()
        expected_prepare_audit_id = "ops_acp_prebind_" + hashlib.sha256(
            prepare_key.encode("ascii")
        ).hexdigest()
        if (prepared_row["audit_id"] != expected_prepare_audit_id
                or prepared_row["action"] != PREPARE_ACTION
                or prepared_row["resource_type"] != "acp_runner_instance"
                or prepared_row["resource_id"] != identity["runner_instance_id"]
                or prepared_row["outcome"] != "prepared"
                or prepared_row["idempotency_key"] != prepare_key
                or prepared_row["request_sha256"] != prepared_request_sha256
                or prepared.get("request_sha256") != prepared_request_sha256
                or prepared_row["response_json"] != prepared
                or prepared_row["detail_json"] != {"prepared": prepared}
                or prepared_row["actor_principal"]
                != f"engineering:{prepared['operator']['name']}:{prepared['operator']['uid']}"):
            raise AgentConflict("qualified admission prepared audit anchor is inconsistent")

        try:
            validated_active = validate_backend_active_receipt(
                active, prepared_receipt=prepared, install_record=install_record,
            )
        except (PrebindContractError, TypeError, KeyError) as exc:
            raise AgentConflict("qualified admission Backend activation receipt is invalid") from exc
        if (native_facts.get("deployment") != prepared["deployment"]
                or native_facts.get("state_volume") != prepared["state_volume"]
                or validated_active.get("native_binding_sha256") != prebind_digest({
                    "native_facts": native_facts,
                    "engineering_observation": engineering_observation,
                })):
            raise AgentConflict("qualified admission native evidence digest is inconsistent")

        activation_key = ACTIVATE_IDEMPOTENCY_PREFIX + validated_active["activation_id"]
        activation_operator = self._qualified_admission_operator(
            activation_row["actor_principal"],
        )
        activation_request = {
            "schema_version": ACTIVATE_REQUEST_SCHEMA,
            "activation_id": validated_active["activation_id"],
            "prepared_receipt_sha256": prepared["receipt_sha256"],
            "instance": instance,
            "birth_mode": birth_mode,
            "install_record": install_record,
            "native_facts": native_facts,
            "engineering_observation": engineering_observation,
        }
        if (set(activation_request) != ACTIVATE_REQUEST_FIELDS
                or activation_row["audit_id"] != "ops_acp_activate_" + hashlib.sha256(
                    activation_key.encode("ascii")
                ).hexdigest()
                or activation_row["action"] != ACTIVATE_ACTION
                or activation_row["resource_type"] != "acp_runner_instance"
                or activation_row["resource_id"] != identity["runner_instance_id"]
                or activation_row["outcome"] != "active"
                or activation_row["idempotency_key"] != activation_key
                or activation_row["request_sha256"] != hashlib.sha256(
                    prebind_canonical_json({
                        "request": activation_request,
                        "operator": activation_operator,
                    })
                ).hexdigest()
                or not isinstance(activation_row["request_sha256"], str)
                or _SHA256_PATTERN.fullmatch(activation_row["request_sha256"]) is None):
            raise AgentConflict("qualified admission activation audit anchor is inconsistent")

        activation_record = {
            "runner_instance_id": validated_active["runner_instance_id"],
            "runner_boot_id": validated_active["runner_boot_id"],
            "state_generation": validated_active["state_generation"],
            "signed_instance_sha256": validated_active["signed_instance_sha256"],
            "prepared_receipt_sha256": validated_active["prepared_receipt_sha256"],
            "backend_binding_nonce": validated_active["backend_binding_nonce"],
            "install_receipt_sha256": validated_active["install_receipt_sha256"],
            "backend_receipt": validated_active,
        }
        start_binding = {
            "schema_version": START_BINDING_SCHEMA,
            "runner_instance_id": identity["runner_instance_id"],
            "runner_boot_id": identity["runner_boot_id"],
            "state_generation": identity["state_generation"],
            "signed_instance_sha256": identity["signed_instance_sha256"],
            "prepared_receipt_sha256": validated_active["prepared_receipt_sha256"],
            "backend_binding_nonce": validated_active["backend_binding_nonce"],
            "install_receipt_sha256": validated_active["install_receipt_sha256"],
            "backend_activation_id": validated_active["activation_id"],
            "backend_activation_receipt_sha256": validated_active["receipt_sha256"],
        }
        if set(start_binding) != START_BINDING_FIELDS:
            raise AgentConflict("qualified admission START binding fields are invalid")
        try:
            return validate_start_binding(
                start_binding, activation_record=activation_record,
            )
        except (PrebindContractError, TypeError, KeyError) as exc:
            raise AgentConflict("qualified admission START binding is invalid") from exc

    def workspace_agent_admission_qualified(
        self, *, owner_principal: object, workspace_id: object,
        root_run_id: object, session_id: object, trace_id: object,
        boot_id: object, runner_identity_json: object, operator_scope_json: object,
    ) -> dict[str, object]:
        """Return a v2 admission only for one private, exact active runner anchor."""
        owner = _principal(owner_principal, field="owner_principal")
        workspace = _trace(workspace_id, field="workspace_id")
        session = _trace(session_id, field="session_id")
        trace = _trace(trace_id, field="trace_id")
        boot = _runtime_boot_id(boot_id)
        if not isinstance(root_run_id, str) or re.fullmatch(r"[0-9a-f]{32}", root_run_id) is None:
            raise ValueError("invalid exact root run identity")
        identity = _parse_qualified_admission_json(
            runner_identity_json, field="runner_identity",
            expected_fields=_QUALIFIED_ADMISSION_RUNNER_IDENTITY_FIELDS,
            max_bytes=1024,
        )
        for field, pattern in (
            ("runner_instance_id", r"[0-9a-f]{64}"),
            ("runner_boot_id", r"[0-9a-f]{32}"),
            ("state_generation", r"[0-9a-f]{64}"),
            ("signed_instance_sha256", r"[0-9a-f]{64}"),
        ):
            if re.fullmatch(pattern, identity[field]) is None:
                raise ValueError(f"runner_identity.{field} is invalid")
        raw_scope = _parse_qualified_admission_json(
            operator_scope_json, field="operator_scope",
            expected_fields=PRODUCT_SCOPE_KEYS,
            max_bytes=4096,
        )
        try:
            scope = validate_product_scope(raw_scope)
        except ProductSlotContractError as exc:
            raise ValueError("operator_scope is invalid") from exc
        if (scope["owner_principal"] != owner or scope["workspace_id"] != workspace
                or scope["session_id"] != session or scope["trace_id"] != trace
                or scope["root_run_id"] != root_run_id
                or scope["runtime_boot_id"] != boot):
            raise AgentConflict("qualified admission scope differs from trusted runtime context")

        with self._transaction() as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            self._require_current_runtime_boot(connection, boot, required=True)
            authority = self._current_authority_row(connection, for_update=True)
            if authority is None or authority["boot_id"] != boot:
                raise AgentConflict("qualified admission runtime authority changed")
            authority_receipt = authority.get("receipt_json")
            if (not isinstance(authority_receipt, dict)
                    or set(authority_receipt) != {
                        "schema_version", "boot_id", "authority_epoch",
                        "revoked_root_count", "revoked_agent_run_count", "status",
                    }
                    or authority_receipt.get("schema_version") != "byq-runtime-authority-receipt.v1"
                    or authority_receipt.get("boot_id") != boot
                    or authority_receipt.get("authority_epoch") != authority["epoch"]
                    or type(authority_receipt.get("authority_epoch")) is not int
                    or authority_receipt["authority_epoch"] < 1
                    or authority_receipt.get("status") != "current"
                    or type(authority_receipt.get("revoked_root_count")) is not int
                    or authority_receipt["revoked_root_count"] < 0
                    or type(authority_receipt.get("revoked_agent_run_count")) is not int
                    or authority_receipt["revoked_agent_run_count"] < 0):
                raise AgentConflict("qualified admission current authority receipt is invalid")
            boot_receipt = fetch_one(connection, """SELECT epoch,receipt_json
                FROM agent_runtime_authority_boot_receipts WHERE boot_id=:boot FOR SHARE""",
                {"boot": boot})
            if (boot_receipt is None or boot_receipt["epoch"] != authority["epoch"]
                    or boot_receipt["receipt_json"] != authority_receipt):
                raise AgentConflict("qualified admission authority receipt chain is inconsistent")

            self._require_lifecycle_workspace(connection, owner, workspace, terminal_cleanup=False)
            self._lifecycle_lock(connection, "root:" + root_run_id)
            _require_local_validation_root_unfenced(connection, root_run_id)
            self._lifecycle_lock(
                connection,
                f"acp-prebind:v1:{workspace}:{identity['runner_instance_id']}",
            )
            current_root = fetch_one(connection, """SELECT * FROM agent_runtime_turns
                WHERE root_run_id=:root FOR SHARE""", {"root": root_run_id})
            if current_root is not None and (
                    current_root["owner_principal"] != owner
                    or current_root["workspace_id"] != workspace
                    or current_root["session_id"] != session
                    or current_root["trace_id"] != trace
                    or current_root["authority_boot_id"] != boot
                    or current_root["status"] != "active"
                    or current_root["authority_status"] != "active"):
                raise AgentConflict("qualified admission candidate root is not active in this scope")

            operator_binding = self._qualified_admission_start_binding(
                connection, workspace_id=workspace, runner_identity=identity,
            )
            if fetch_one(connection, "SELECT 1 FROM agent_session_isolations WHERE session_id=:session",
                         {"session": session}):
                raise AgentConflict("session isolated after verified interruption")
            can_start = self._workspace_roots_allow_start(connection, workspace, root_run_id)
            authority_epoch = authority["epoch"]

        return {
            "schema_version": "byq-workspace-agent-admission.v2",
            "workspace_id": workspace,
            "boot_id": boot,
            "authority_epoch": authority_epoch,
            "root_run_id": root_run_id,
            "can_start": can_start,
            "operator_scope": scope,
            "operator_binding": operator_binding,
        }

    def _require_current_runtime_boot(self, connection, trusted_boot_id: str | None,
                                      *, required: bool = False):
        """Fence a runtime mutation to the current Backend-issued boot receipt.

        Callers take the runtime-authority advisory lock before calling this and
        retain it until the transaction commits, serializing authority changes
        with the write they admit.
        """
        if trusted_boot_id is not None:
            trusted_boot_id = _runtime_boot_id(trusted_boot_id)
        authority = self._current_authority_row(connection)
        if authority is None:
            if required or trusted_boot_id is not None:
                raise AgentConflict("runtime authority is not initialized")
            return None
        if trusted_boot_id is None or trusted_boot_id != authority["boot_id"]:
            raise AgentUnauthorized("runtime boot does not match current Backend authority")
        return authority

    def rotate_runtime_authority(self, boot_id: object) -> dict[str, object]:
        """Atomically publish one new boot and revoke the previous boot's roots.

        Runtime status and unresolved domain-call claims are deliberately left
        intact: revocation is a business-authority fact, not evidence that an
        external action completed or failed.
        """
        boot_id = _runtime_boot_id(boot_id)
        # Take the exclusive request gate before _transaction() acquires the
        # store's process lock. Product Agent requests take the shared gate
        # before any handler reaches a store lock; this prevents lock inversion
        # while rotation drains in-flight requests.
        with transaction(self.runtime_authority_guard_engine) as gate_connection:
            self._lifecycle_lock(gate_connection, "runtime-authority:agent-writers")
            return self._rotate_runtime_authority_under_gate(boot_id)

    def _rotate_runtime_authority_under_gate(self, boot_id: str) -> dict[str, object]:
        with self._transaction() as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            current = self._current_authority_row(connection, for_update=True)
            prior = fetch_one(connection, """SELECT receipt_json FROM agent_runtime_authority_boot_receipts
                WHERE boot_id=:boot_id""", {"boot_id": boot_id})
            if current is not None and current["boot_id"] == boot_id:
                return current["receipt_json"]
            if prior is not None:
                raise AgentConflict("runtime boot id was already superseded")

            roots = execute(connection, """SELECT root_run_id FROM agent_runtime_turns
                WHERE status='active' AND authority_status='active' ORDER BY root_run_id""")
            for selected_root in roots:
                root_run_id = selected_root["root_run_id"]
                self._lifecycle_lock(connection, "root:" + root_run_id)
                root = fetch_one(connection, """SELECT root_run_id,owner_principal,workspace_id,
                        session_id,trace_id,status,authority_status,authority_boot_id
                    FROM agent_runtime_turns WHERE root_run_id=:root FOR UPDATE""",
                    {"root": root_run_id})
                if (root is None or root["status"] != "active"
                        or root["authority_status"] != "active"):
                    raise AgentConflict("runtime Root changed while rotating authority")
                reservation_row = fetch_one(connection, """SELECT a.*,
                        r.root_run_id AS audit_root_run_id,
                        r.owner_principal AS audit_owner_principal,
                        r.actor_principal AS audit_actor_principal,
                        r.session_id AS audit_session_id,r.trace_id AS audit_trace_id,
                        r.dsh_run_id AS audit_generation_id,
                        t.root_run_id AS turn_root_run_id,
                        t.owner_principal AS turn_owner_principal,
                        t.workspace_id AS audit_workspace_id,t.workspace_id AS turn_workspace_id,
                        t.session_id AS turn_session_id,
                        t.trace_id AS turn_trace_id,t.authority_boot_id AS turn_authority_boot_id
                    FROM agent_audit a
                    LEFT JOIN agent_runs r ON r.run_id=a.run_id
                    LEFT JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id
                    WHERE a.audit_id=:id""",
                    {"id": local_validation_reconciliation_audit_id(root_run_id)})
                reservation = _local_validation_reservation_from_audit_row(
                    reservation_row, root_run_id)
                if reservation is not None:
                    scope = reservation["scope"]
                    if (current is None
                            or root["authority_boot_id"] != current["boot_id"]
                            or reservation["root_run_id"] != root_run_id
                            or reservation["authority_boot_id"] != root["authority_boot_id"]
                            or reservation["authority_boot_id"] != current["boot_id"]
                            or scope["owner_principal"] != root["owner_principal"]
                            or scope["workspace_id"] != root["workspace_id"]
                            or scope["session_id"] != root["session_id"]
                            or scope["trace_id"] != root["trace_id"]
                            or scope["actor_principal"] != "byq-product-agent-" + root["session_id"]
                            or reservation_row["audit_root_run_id"] != root_run_id
                            or reservation_row["audit_owner_principal"] != scope["owner_principal"]
                            or reservation_row["audit_actor_principal"] != scope["actor_principal"]
                            or reservation_row["audit_workspace_id"] != scope["workspace_id"]
                            or reservation_row["audit_session_id"] != scope["session_id"]
                            or reservation_row["audit_trace_id"] != scope["trace_id"]
                            or reservation_row["audit_generation_id"] != scope["generation"]
                            or reservation_row["turn_root_run_id"] != root_run_id
                            or reservation_row["turn_owner_principal"] != root["owner_principal"]
                            or reservation_row["turn_workspace_id"] != root["workspace_id"]
                            or reservation_row["turn_session_id"] != root["session_id"]
                            or reservation_row["turn_trace_id"] != root["trace_id"]
                            or reservation_row["turn_authority_boot_id"] != current["boot_id"]):
                        raise AgentConflict("local validation reservation differs from its current Root authority")
                registrations = execute(connection, """SELECT registration_fingerprint
                    FROM agent_runtime_registrations WHERE root_run_id=:root
                    ORDER BY registration_fingerprint""", {"root": root_run_id})
                for registration in registrations:
                    self._lifecycle_lock(connection, "registration:" + registration["registration_fingerprint"])
            pending = execute(connection, """SELECT DISTINCT runtime_registration_fingerprint AS fingerprint
                FROM agent_runs WHERE status='pending_binding'
                  AND authority_status='active' AND runtime_registration_fingerprint IS NOT NULL
                ORDER BY runtime_registration_fingerprint""")
            for registration in pending:
                self._lifecycle_lock(connection, "registration:" + registration["fingerprint"])

            now = _now()
            revoked_roots = execute(connection, """UPDATE agent_runtime_turns
                SET authority_status='authority_revoked_unconfirmed',updated_at=:now
                WHERE status='active' AND authority_status='active' RETURNING root_run_id""", {"now": now})
            revoked_runs = execute(connection, """UPDATE agent_runs r
                SET authority_status='authority_revoked_unconfirmed',updated_at=:now,version=version+1
                WHERE r.authority_status='active' AND r.status IN ('active','pending_binding')
                  AND (r.status='pending_binding' OR r.root_run_id IN (SELECT root_run_id FROM agent_runtime_turns
                        WHERE authority_status='authority_revoked_unconfirmed')
                  )
                RETURNING r.run_id""", {"now": now})
            epoch = 1 if current is None else current["epoch"] + 1
            receipt = {"schema_version": "byq-runtime-authority-receipt.v1",
                       "boot_id": boot_id, "authority_epoch": epoch,
                       "revoked_root_count": len(revoked_roots),
                       "revoked_agent_run_count": len(revoked_runs), "status": "current"}
            encoded = json.dumps(receipt, sort_keys=True, separators=(",", ":"))
            execute(connection, """INSERT INTO agent_runtime_authority_boot_receipts
                (boot_id,epoch,receipt_json,created_at)
                VALUES (:boot_id,:epoch,CAST(:receipt AS jsonb),:now)""",
                {"boot_id": boot_id, "epoch": epoch, "receipt": encoded, "now": now})
            execute(connection, """INSERT INTO agent_runtime_authority_current
                (authority_key,boot_id,epoch,receipt_json,updated_at)
                VALUES ('current',:boot_id,:epoch,CAST(:receipt AS jsonb),:now)
                ON CONFLICT (authority_key) DO UPDATE SET boot_id=EXCLUDED.boot_id,
                    epoch=EXCLUDED.epoch,receipt_json=EXCLUDED.receipt_json,updated_at=EXCLUDED.updated_at""",
                {"boot_id": boot_id, "epoch": epoch, "receipt": encoded, "now": now})
        return receipt

    def transfer_runtime_root_authority(self, root_run_id: object, *, previous_boot_id: object,
                                        previous_authority_epoch: object, boot_id: object,
                                        authority_epoch: object, owner_principal: object,
                                        workspace_id: object, session_id: object,
                                        trace_id: object) -> dict[str, object]:
        """Reattach one revoked active root to the current runtime boot.

        Rotation has already drained in-flight Product Agent requests and
        fenced the old boot. This operation requires the exact recorded old
        and current boot epochs, the root's original scope, and a root that is
        still active and revoked under that old boot. Durable call evidence and
        claims are intentionally untouched: unresolved claims stay unknown and
        are never replayed here.
        """
        if not isinstance(root_run_id, str) or re.fullmatch(r"[0-9a-f]{32}", root_run_id) is None:
            raise ValueError("invalid exact root run identity")
        previous_boot_id = _runtime_boot_id(previous_boot_id)
        boot_id = _runtime_boot_id(boot_id)
        if previous_boot_id == boot_id:
            raise ValueError("root authority transfer requires two distinct boots")
        if type(previous_authority_epoch) is not int or not 1 <= previous_authority_epoch <= 2**63 - 1:
            raise ValueError("invalid previous runtime authority epoch")
        if type(authority_epoch) is not int or not 1 <= authority_epoch <= 2**63 - 1:
            raise ValueError("invalid current runtime authority epoch")
        owner = _principal(owner_principal, field="owner_principal")
        workspace = _trace(workspace_id, field="workspace_id")
        session = _trace(session_id, field="session_id")
        trace = _trace(trace_id, field="trace_id")

        # Drain current-boot Product Agent requests before moving this root.
        # This follows rotation's lock order and closes the gap between the
        # old-boot fence and the new root authority grant.
        with transaction(self.runtime_authority_guard_engine) as gate_connection:
            self._lifecycle_lock(gate_connection, "runtime-authority:agent-writers")
            with self._transaction() as connection:
                self._lifecycle_lock(connection, "runtime-authority:current")
                current = self._current_authority_row(connection, for_update=True)
                if (current is None or current["boot_id"] != boot_id
                        or current["epoch"] != authority_epoch
                        or current["receipt_json"].get("boot_id") != boot_id
                        or current["receipt_json"].get("authority_epoch") != authority_epoch
                        or current["receipt_json"].get("status") != "current"):
                    raise AgentConflict("current runtime boot receipt does not match transfer proof")

                previous = fetch_one(connection, """SELECT epoch,receipt_json
                    FROM agent_runtime_authority_boot_receipts
                    WHERE boot_id=:boot_id""", {"boot_id": previous_boot_id})
                if (previous is None or previous["epoch"] != previous_authority_epoch
                        or previous["receipt_json"].get("schema_version") != "byq-runtime-authority-receipt.v1"
                        or previous["receipt_json"].get("boot_id") != previous_boot_id
                        or previous["receipt_json"].get("authority_epoch") != previous_authority_epoch):
                    raise AgentConflict("previous runtime boot receipt does not match transfer proof")

                self._require_lifecycle_workspace(connection, owner, workspace)
                self._lifecycle_lock(connection, "root:" + root_run_id)
                _require_local_validation_root_unfenced(connection, root_run_id)
                root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:id",
                                 {"id": root_run_id})
                if root is None:
                    raise AgentNotFound("runtime root not found")
                if (root["owner_principal"], root["workspace_id"], root["session_id"], root["trace_id"]) != (
                        owner, workspace, session, trace):
                    raise AgentUnauthorized("runtime root does not match transfer scope")

                receipt = {
                    "schema_version": "byq-runtime-root-authority-transfer-receipt.v1",
                    "root_run_id": root_run_id,
                    "previous_boot_id": previous_boot_id,
                    "previous_authority_epoch": previous_authority_epoch,
                    "boot_id": boot_id,
                    "authority_epoch": authority_epoch,
                    "status": "transferred",
                }
                # Exact retry after commit returns the same proof. These two
                # fields are written with the authority change, so a root
                # created directly under this boot cannot claim a transfer.
                if (root["status"] in {"active", "completed", "failed", "cancelled", "interrupted"}
                        and root["authority_status"] in {"active", "closed"}
                        and root["authority_boot_id"] == boot_id
                        and root.get("previous_authority_boot_id") == previous_boot_id
                        and root.get("previous_authority_epoch") == previous_authority_epoch):
                    return receipt

                self._require_current_runtime_boot(connection, boot_id, required=True)
                if (root["status"] != "active"
                        or root["authority_status"] != "authority_revoked_unconfirmed"
                        or root["authority_boot_id"] != previous_boot_id):
                    raise AgentConflict("runtime root is not revoked under the exact previous boot")

                # An unbound registration has no durable proof tying it to this
                # root. Do not guess from a shared session or revive it.
                unbound = fetch_one(connection, """SELECT run_id FROM agent_runs
                    WHERE owner_principal=:owner AND workspace_id=:workspace
                      AND session_id=:session AND trace_id=:trace
                      AND root_run_id IS NULL AND runtime_registration_fingerprint IS NOT NULL
                      AND status IN ('active','pending_binding')
                      AND authority_status='authority_revoked_unconfirmed'
                      AND authority_boot_id=:previous_boot LIMIT 1""",
                    {"owner": owner, "workspace": workspace, "session": session,
                     "trace": trace, "previous_boot": previous_boot_id})
                if unbound is not None:
                    raise AgentConflict("unbound AgentRun registration prevents root authority transfer")

                acp_registrations = execute(connection, """SELECT * FROM agent_acp_native_agent_registrations
                    WHERE root_run_id=:root ORDER BY native_agent_session_id FOR UPDATE""",
                    {"root": root_run_id})
                if any(row["status"] != "bound" or row["runtime_boot_id"] != previous_boot_id
                       for row in acp_registrations):
                    raise AgentConflict("pending or mismatched ACP native registration prevents root authority transfer")

                pending_ingress = fetch_one(connection, """SELECT count(*) AS count
                    FROM agent_acp_tool_ingress_observations
                    WHERE root_run_id=:root AND status IN ('pending','unknown')""",
                    {"root": root_run_id})
                if pending_ingress["count"]:
                    raise AgentConflict("pending or unknown ACP tool ingress prevents root authority transfer")

                bindings = execute(connection, """SELECT registration_fingerprint
                    FROM agent_runtime_registrations WHERE root_run_id=:root
                    ORDER BY registration_fingerprint""", {"root": root_run_id})
                for binding in bindings:
                    self._lifecycle_lock(connection, "registration:" + binding["registration_fingerprint"])

                active_runs = execute(connection, """SELECT run_id,authority_status,authority_boot_id
                    FROM agent_runs WHERE root_run_id=:root AND status IN ('active','pending_binding')
                    ORDER BY run_id""", {"root": root_run_id})
                for run in active_runs:
                    if (run["authority_status"] != "authority_revoked_unconfirmed"
                            or run["authority_boot_id"] != previous_boot_id):
                        raise AgentConflict("bound AgentRun does not match the previous root authority")

                now = _now()
                updated_root = execute(connection, """UPDATE agent_runtime_turns
                    SET authority_status='active',authority_boot_id=:boot_id,
                        previous_authority_boot_id=:previous_boot,
                        previous_authority_epoch=:previous_epoch,updated_at=:now
                    WHERE root_run_id=:root AND status='active'
                      AND authority_status='authority_revoked_unconfirmed'
                      AND authority_boot_id=:previous_boot RETURNING root_run_id""",
                    {"boot_id": boot_id, "previous_boot": previous_boot_id,
                     "previous_epoch": previous_authority_epoch, "now": now,
                     "root": root_run_id})
                if len(updated_root) != 1:
                    raise AgentConflict("runtime root changed during authority transfer")
                rebound_runs = execute(connection, """UPDATE agent_runs
                    SET authority_status='active',authority_boot_id=:boot_id,
                        updated_at=:now,version=version+1
                    WHERE root_run_id=:root AND status IN ('active','pending_binding')
                      AND authority_status='authority_revoked_unconfirmed'
                      AND authority_boot_id=:previous_boot RETURNING run_id""",
                    {"boot_id": boot_id, "previous_boot": previous_boot_id,
                     "now": now, "root": root_run_id})
                if len(rebound_runs) != len(active_runs):
                    raise AgentConflict("bound AgentRun set changed during authority transfer")
                for registration in acp_registrations:
                    identity = {
                        "root_run_id": root_run_id, "runtime_boot_id": boot_id,
                        "native_root_session_id": registration["native_root_session_id"],
                        "native_agent_session_id": registration["native_agent_session_id"],
                        "native_parent_session_id": registration["native_parent_session_id"],
                        "origin": registration["origin"], "depth": registration["depth"],
                    }
                    scope = {"owner": registration["owner_principal"],
                        "workspace": registration["workspace_id"],
                        "actor": registration["actor_principal"], "session": registration["session_id"],
                        "trace": registration["trace_id"], "generation": registration["dsh_run_id"]}
                    binding_fields = _acp_binding_fields(identity, scope,
                        agent_run_id=registration["agent_run_id"],
                        parent_run_id=registration["parent_run_id"])
                    bind_receipt = {"schema_version": "byq-acp-agent-bind-receipt.v1",
                        "root_run_id": root_run_id, "runtime_boot_id": boot_id,
                        "native_agent_session_id": registration["native_agent_session_id"],
                        "native_parent_session_id": registration["native_parent_session_id"],
                        "agent_run_id": registration["agent_run_id"],
                        "parent_run_id": registration["parent_run_id"],
                        "origin": registration["origin"], "depth": registration["depth"],
                        "status": "bound", "binding_sha256": acp_binding_sha256(binding_fields)}
                    execute(connection, """UPDATE agent_acp_native_agent_registrations
                        SET runtime_boot_id=:boot,receipt_json=CAST(:receipt AS jsonb),updated_at=:now
                        WHERE root_run_id=:root AND native_agent_session_id=:native_agent AND status='bound'
                          AND runtime_boot_id=:previous_boot""",
                        {"boot": boot_id, "receipt": json.dumps(bind_receipt, allow_nan=False), "now": now,
                         "root": root_run_id, "native_agent": registration["native_agent_session_id"],
                         "previous_boot": previous_boot_id})
                return receipt

    @staticmethod
    def _operator_process_fence_audit_id(prefix: str, idempotency_key: str) -> str:
        return prefix + hashlib.sha256(idempotency_key.encode("ascii")).hexdigest()

    def _operator_process_fence_snapshot(
        self, connection: Any, request: dict[str, Any], *, lock_rows: bool,
        allow_closed: bool = False, completed_cleanup: dict[str, Any] | None = None,
        handoff_authority_delta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Lock and validate the complete business/native preimage for one Root."""
        scope = request["scope"]
        root_id = scope["root_run_id"]
        workspace_id = scope["workspace_id"]
        owner = scope["owner_principal"]
        session_id = scope["session_id"]
        trace_id = scope["trace_id"]
        lock = " FOR UPDATE" if lock_rows else " FOR SHARE"
        rows: list[dict[str, Any]] = []

        def add(table: str, key: dict[str, Any], row: dict[str, Any]) -> None:
            rows.append({"table": table, "key": key, "row": dict(row)})

        def select(table: str, sql: str, params: dict[str, Any], key_fields: tuple[str, ...]):
            selected = execute(connection, sql + lock, params)
            for selected_row in selected:
                add(table, {field: selected_row[field] for field in key_fields}, selected_row)
            return selected

        identity = fetch_one(connection, """SELECT w.workspace_id,w.kind,w.owner_user_id,w.status,w.reset_id,
                u.user_id,u.username,u.status AS user_status,u.role,
                m.membership_id,m.role AS membership_role,m.status AS membership_status
            FROM workspaces w JOIN users u ON u.user_id=w.owner_user_id
            JOIN workspace_memberships m ON m.workspace_id=w.workspace_id AND m.user_id=u.user_id
            WHERE w.workspace_id=:workspace AND u.username=:owner
            FOR UPDATE OF w,u,m""", {"workspace": workspace_id, "owner": owner})
        if (identity is None or identity["kind"] != "personal" or identity["owner_user_id"] != identity["user_id"]
                or identity["username"] != owner or identity["user_status"] != "active"
                or identity["status"] != "active" or identity["membership_role"] != "owner"
                or identity["membership_status"] != "active" or identity["reset_id"] is not None):
            raise AgentConflict("active personal workspace identity is not exact")
        add("workspaces", {"workspace_id": workspace_id}, {
            "workspace_id": identity["workspace_id"], "kind": identity["kind"],
            "owner_user_id": identity["owner_user_id"], "status": identity["status"],
            "reset_id": identity["reset_id"],
        })
        add("users", {"user_id": identity["user_id"]}, {
            "user_id": identity["user_id"], "username": identity["username"],
            "status": identity["user_status"], "role": identity["role"],
        })
        add("workspace_memberships", {"membership_id": identity["membership_id"]}, {
            "membership_id": identity["membership_id"], "workspace_id": workspace_id,
            "user_id": identity["user_id"], "role": identity["membership_role"],
            "status": identity["membership_status"],
        })
        conversation_rows = select("product_conversations", """SELECT conversation_id,owner_principal,
                runtime_session_id,trace_id,status FROM product_conversations
            WHERE runtime_session_id=:session AND owner_principal=:owner AND trace_id=:trace
            ORDER BY conversation_id""", {"session": session_id, "owner": owner, "trace": trace_id},
            ("conversation_id",))
        if (len(conversation_rows) != 1 or conversation_rows[0]["status"] != "active"
                or conversation_rows[0]["runtime_session_id"] != session_id):
            raise AgentConflict("public conversation identity or status is not exact")

        self._lifecycle_lock(connection, "root:" + root_id)
        root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root" + lock,
                         {"root": root_id})
        if (root is None or root.get("root_run_id") != root_id
                or root.get("owner_principal") != owner or root.get("workspace_id") != workspace_id
                or root.get("session_id") != session_id or root.get("trace_id") != trace_id):
            raise AgentConflict("runtime Root identity or terminal state changed")
        failed_terminal = root.get("status") == "failed" and root.get("authority_status") == "closed"
        completed_terminal = (completed_cleanup is not None and root.get("status") == "completed"
                              and root.get("authority_status") == "closed")
        if failed_terminal:
            if (type(root.get("terminal_sequence")) is not int
                    or root["terminal_sequence"] < 1
                    or not isinstance(root.get("terminal_event_sha256"), str)
                    or len(root["terminal_event_sha256"]) != 64):
                raise AgentConflict("failed Root has no exact terminal event")
        elif not completed_terminal and (root.get("terminal_sequence") is not None or root.get("terminal_event_sha256") is not None):
            raise AgentConflict("operator process fence cannot replace a terminal event")
        add("agent_runtime_turns", {"root_run_id": root_id}, root)
        if completed_terminal:
            expected = {"schema_version": "agent-run-lifecycle-receipt.v1", "root_run_id": root_id,
                        "sequence": root.get("terminal_sequence"), "event_sha256": root.get("terminal_event_sha256")}
            from packages.contracts.agent_run_lifecycle import lifecycle_receipt
            original_terminal = completed_cleanup.get("original_terminal_receipt")
            if (type(expected["sequence"]) is not int or expected["sequence"] < 1
                    or not isinstance(expected["event_sha256"], str)
                    or _r2_runtime_binding(request["runtime_binding_observation"]).get("settlement_receipt") != expected
                    or original_terminal != expected):
                raise AgentConflict("completed cleanup is not bound to the original settled terminal")
        if not allow_closed and not failed_terminal and not completed_terminal and (root.get("status") != "active"
                                 or root.get("authority_status") not in {"active", "authority_revoked_unconfirmed"}):
            raise AgentConflict("runtime Root is not an unresolved active Root")
        if allow_closed and not failed_terminal and not completed_terminal and (root.get("status") != "interrupted" or root.get("authority_status") != "closed"):
            raise AgentConflict("runtime Root is not closed by the exact operator fence")

        current = self._current_authority_row(connection, for_update=lock_rows)
        if handoff_authority_delta is not None:
            old_authority = handoff_authority_delta.get("old_authority")
            new_authority = handoff_authority_delta.get("new_authority")
            if (not isinstance(old_authority, dict) or not isinstance(new_authority, dict)
                    or old_authority != {"boot_id": request["authority"]["current_boot_id"],
                                         "epoch": request["authority"]["current_epoch"]}
                    or current is None or current.get("boot_id") != new_authority.get("boot_id")
                    or current.get("epoch") != new_authority.get("epoch")
                    or not isinstance(current.get("receipt_json"), dict)
                    or current["receipt_json"].get("status") != "current"
                    or current["receipt_json"].get("boot_id") != current["boot_id"]
                    or current["receipt_json"].get("authority_epoch") != current["epoch"]):
                raise AgentConflict("handoff does not provide one exact current authority delta")
            new_receipt = fetch_one(connection, """SELECT boot_id,epoch,receipt_json
                FROM agent_runtime_authority_boot_receipts WHERE boot_id=:boot""" + lock,
                {"boot": new_authority["boot_id"]})
            old_current_receipt = fetch_one(connection, """SELECT boot_id,epoch,receipt_json
                FROM agent_runtime_authority_boot_receipts WHERE boot_id=:boot""" + lock,
                {"boot": old_authority["boot_id"]})
            if (new_receipt is None or new_receipt.get("epoch") != new_authority["epoch"]
                    or new_receipt.get("receipt_json") != current.get("receipt_json")
                    or _r2_digest(new_receipt.get("receipt_json"))
                       != handoff_authority_delta.get("new_authority_receipt_sha256")
                    or old_current_receipt is None
                    or old_current_receipt.get("epoch") != old_authority["epoch"]
                    or not isinstance(old_current_receipt.get("receipt_json"), dict)
                    or old_current_receipt["receipt_json"].get("boot_id") != old_authority["boot_id"]
                    or old_current_receipt["receipt_json"].get("authority_epoch") != old_authority["epoch"]):
                raise AgentConflict("handoff current or predecessor boot receipt is missing or changed")
            current = {"boot_id": old_current_receipt["boot_id"],
                       "epoch": old_current_receipt["epoch"],
                       "receipt_json": old_current_receipt["receipt_json"]}
        if (current is None or current.get("boot_id") != request["authority"]["current_boot_id"]
                or current.get("epoch") != request["authority"]["current_epoch"]
                or not isinstance(current.get("receipt_json"), dict)
                or current["receipt_json"].get("status") != "current"
                or current["receipt_json"].get("boot_id") != current["boot_id"]
                or current["receipt_json"].get("authority_epoch") != current["epoch"]):
            raise AgentConflict("current runtime authority differs from the fence request")
        prev = fetch_one(connection, """SELECT boot_id,epoch,receipt_json
            FROM agent_runtime_authority_boot_receipts WHERE boot_id=:boot""" + lock,
            {"boot": request["authority"]["previous_boot_id"]})
        if (prev is None or prev.get("epoch") != request["authority"]["previous_epoch"]
                or not isinstance(prev.get("receipt_json"), dict)
                or prev["receipt_json"].get("boot_id") != prev["boot_id"]
                or prev["receipt_json"].get("authority_epoch") != prev["epoch"]):
            raise AgentConflict("historical runtime authority receipt differs from the fence request")
        runtime_binding = _r2_runtime_binding(request["runtime_binding_observation"])
        frozen_settlement = runtime_binding.get("settlement_receipt")
        if failed_terminal:
            expected_terminal_receipt = {
                "schema_version": "agent-run-lifecycle-receipt.v1",
                "root_run_id": root_id, "sequence": root["terminal_sequence"],
                "event_sha256": root["terminal_event_sha256"],
            }
            if frozen_settlement is not None and frozen_settlement != expected_terminal_receipt:
                raise AgentConflict("frozen Runtime settlement differs from failed Root terminal")
        elif frozen_settlement is not None and not completed_terminal:
            raise AgentConflict("active operator fence cannot replace a settled terminal")
        if (request["authority"]["previous_boot_id"] != scope["runtime_boot_id"]
                or request["authority"]["previous_epoch"] != runtime_binding["previous_authority_epoch"]
                or current["boot_id"] != runtime_binding["previous_boot_id"]
                    and current["epoch"] <= request["authority"]["previous_epoch"]
                or root.get("authority_boot_id") not in {
                    request["authority"]["previous_boot_id"], request["authority"]["current_boot_id"]
                }
                or root.get("previous_authority_boot_id") not in {
                    None, request["authority"]["previous_boot_id"]
                }
                or (root.get("previous_authority_boot_id") == request["authority"]["previous_boot_id"]
                    and root.get("previous_authority_epoch") != request["authority"]["previous_epoch"])):
            raise AgentConflict("Root authority chain differs from the frozen V2 binding")
        add("agent_runtime_authority_current", {"authority_key": "current"},
            {**current, "authority_key": "current"})
        add("agent_runtime_authority_boot_receipts", {"boot_id": prev["boot_id"]}, prev)
        if current["boot_id"] != prev["boot_id"]:
            current_receipt = fetch_one(connection, """SELECT boot_id,epoch,receipt_json
                FROM agent_runtime_authority_boot_receipts WHERE boot_id=:boot""" + lock,
                {"boot": current["boot_id"]})
            if (current_receipt is None or current_receipt.get("epoch") != current["epoch"]
                    or current_receipt.get("receipt_json") != current["receipt_json"]):
                raise AgentConflict("current authority boot receipt is missing or changed")
            add("agent_runtime_authority_boot_receipts", {"boot_id": current_receipt["boot_id"]}, current_receipt)
        others = execute(connection, """SELECT root_run_id,status,authority_status,authority_boot_id
            FROM agent_runtime_turns WHERE workspace_id=:workspace AND root_run_id<>:root
              AND (status='active' OR authority_status<>'closed') ORDER BY root_run_id""" + lock,
            {"workspace": workspace_id, "root": root_id})
        if others:
            raise AgentConflict("another active Root occupies this Workspace")
        if failed_terminal:
            newer = execute(connection, """SELECT root_run_id FROM agent_runtime_turns
                WHERE workspace_id=:workspace AND root_run_id<>:root
                  AND created_at>=:created ORDER BY created_at,root_run_id""" + lock,
                {"workspace": workspace_id, "root": root_id, "created": root["created_at"]})
            if newer:
                raise AgentConflict("another Root followed the failed terminal")

        agent_runs = select("agent_runs", """SELECT * FROM agent_runs WHERE root_run_id=:root
            ORDER BY run_id""", {"root": root_id}, ("run_id",))
        if not agent_runs:
            # A plain failed turn can have an exact Root terminal before any
            # AgentRun or native registration was ever created.
            registrations = select("agent_acp_native_agent_registrations", """SELECT *
                FROM agent_acp_native_agent_registrations WHERE root_run_id=:root
                ORDER BY origin,native_agent_session_id""", {"root": root_id},
                ("root_run_id", "native_agent_session_id"))
            runtime_registrations = select("agent_runtime_registrations", """SELECT *
                FROM agent_runtime_registrations WHERE root_run_id=:root
                ORDER BY registration_fingerprint""", {"root": root_id}, ("registration_fingerprint",))
            if not failed_terminal and not completed_terminal or registrations or runtime_registrations:
                raise AgentConflict("failed Root has an incomplete AgentRun graph")
            parent = None
            by_run = {}
        else:
            active_runs = [run for run in agent_runs if run.get("status") == "active"
                           and run.get("authority_status") in {"active", "authority_revoked_unconfirmed"}]
            if (failed_terminal or completed_terminal) and active_runs:
                raise AgentConflict("failed Root still has an active AgentRun")
            terminal_runs = [run for run in agent_runs if run not in active_runs]
            if ((not allow_closed and not failed_terminal and not completed_terminal and not active_runs)
                    or (allow_closed and not failed_terminal and not completed_terminal and active_runs)
                    or any(run.get("status") not in {"completed", "failed", "cancelled", "interrupted"}
                           or run.get("authority_status") != "closed" for run in terminal_runs)):
                raise AgentConflict("bound AgentRun set has no active root or contains an unresolved terminal child")
            by_run = {run["run_id"]: run for run in agent_runs}
            root_runs = [run for run in agent_runs if run.get("parent_run_id") is None]
            if len(root_runs) != 1:
                raise AgentConflict("bound AgentRun parentage is ambiguous")
            parent = root_runs[0]
            if (parent not in active_runs and not allow_closed and not failed_terminal and not completed_terminal
                    or allow_closed and (parent.get("status") != "interrupted"
                                         or parent.get("authority_status") != "closed") and not failed_terminal and not completed_terminal
                    or failed_terminal and (parent.get("status") != "failed"
                                            or parent.get("authority_status") != "closed")
                    or completed_terminal and (parent.get("status") != "completed"
                                               or parent.get("authority_status") != "closed")):
                raise AgentConflict("bound AgentRun Root parent is not the exact active Root")
            generation = parent.get("dsh_run_id")
            actor = parent.get("actor_principal")
            if (not isinstance(generation, str) or not generation.startswith("generation-")
                    or generation != scope["generation_id"]
                    or any(run.get("owner_principal") != owner or run.get("workspace_id") != workspace_id
                           or run.get("session_id") != session_id or run.get("trace_id") != trace_id
                           or run.get("dsh_run_id") != generation or run.get("actor_principal") != actor
                           or run.get("authority_boot_id") not in {
                               request["authority"]["previous_boot_id"], request["authority"]["current_boot_id"]
                           } for run in agent_runs)):
                raise AgentConflict("AgentRun identity or generation changed")
            registrations = select("agent_acp_native_agent_registrations", """SELECT *
                FROM agent_acp_native_agent_registrations WHERE root_run_id=:root
                ORDER BY origin,native_agent_session_id""", {"root": root_id},
                ("root_run_id", "native_agent_session_id"))
            if (not registrations or len(registrations) != len(agent_runs)
                    or {row.get("agent_run_id") for row in registrations} != set(by_run)):
                raise AgentConflict("native registration set does not exactly bind all AgentRuns")
            native_roots = [row for row in registrations if row.get("origin") == "root"]
            if len(native_roots) != 1:
                raise AgentConflict("native root registration is ambiguous")
            native_root_id = native_roots[0].get("native_agent_session_id")
            native_scope = {"owner": owner, "workspace": workspace_id, "actor": actor,
                            "session": session_id, "trace": trace_id, "generation": generation}
            for native in registrations:
                run = by_run[native["agent_run_id"]]
                identity_fields = {"root_run_id": root_id, "runtime_boot_id": scope["runtime_boot_id"],
                    "native_root_session_id": native_root_id,
                    "native_agent_session_id": native.get("native_agent_session_id"),
                    "native_parent_session_id": native.get("native_parent_session_id"),
                    "origin": native.get("origin"), "depth": native.get("depth")}
                expected_receipt = {"schema_version": "byq-acp-agent-bind-receipt.v1",
                    "root_run_id": root_id, "runtime_boot_id": scope["runtime_boot_id"],
                    "native_agent_session_id": native.get("native_agent_session_id"),
                    "native_parent_session_id": native.get("native_parent_session_id"),
                    "agent_run_id": native.get("agent_run_id"), "parent_run_id": native.get("parent_run_id"),
                    "origin": native.get("origin"), "depth": native.get("depth"), "status": "bound",
                    "binding_sha256": acp_binding_sha256(_acp_binding_fields(
                        identity_fields, native_scope, agent_run_id=native["agent_run_id"],
                        parent_run_id=native.get("parent_run_id"))) }
                if (native.get("status") != "bound" or native.get("runtime_boot_id") != scope["runtime_boot_id"]
                        or native.get("owner_principal") != owner or native.get("workspace_id") != workspace_id
                        or native.get("actor_principal") != actor or native.get("session_id") != session_id
                        or native.get("trace_id") != trace_id or native.get("dsh_run_id") != generation
                        or native.get("root_run_id") != root_id
                        or native.get("native_root_session_id") != native_root_id
                        or native.get("receipt_json") != expected_receipt
                        or (native.get("origin") == "root" and (native.get("depth") != 0
                            or native.get("native_parent_session_id") is not None
                            or native.get("parent_run_id") is not None
                            or run.get("parent_run_id") is not None))
                        or (native.get("origin") == "subagent" and (native.get("depth") != 1
                            or native.get("native_root_session_id") != native_root_id
                            or native.get("native_parent_session_id") != native_root_id
                            or native.get("parent_run_id") != parent["run_id"]
                            or run.get("parent_run_id") != parent["run_id"]))):
                    raise AgentConflict("native registration identity or binding receipt changed")
            runtime_registrations = select("agent_runtime_registrations", """SELECT *
                FROM agent_runtime_registrations WHERE root_run_id=:root
                ORDER BY registration_fingerprint""", {"root": root_id}, ("registration_fingerprint",))
            if (len(runtime_registrations) != 1
                    or runtime_registrations[0].get("registration_fingerprint")
                        != parent.get("runtime_registration_fingerprint")
                    or runtime_registrations[0].get("root_run_id") != root_id):
                raise AgentConflict("runtime registration is not the exact parent Root registration")
            for registration in runtime_registrations:
                self._lifecycle_lock(connection, "registration:" + registration["registration_fingerprint"])

        ingress = select("agent_acp_tool_ingress_observations", """SELECT *
            FROM agent_acp_tool_ingress_observations WHERE root_run_id=:root ORDER BY sequence""",
            {"root": root_id}, ("mcp_request_id",))
        domain_observations = select("agent_acp_domain_call_observations", """SELECT *
            FROM agent_acp_domain_call_observations WHERE root_run_id=:root ORDER BY sequence""",
            {"root": root_id}, ("mcp_request_id",))
        domain_evidence = select("agent_domain_call_evidence", """SELECT *
            FROM agent_domain_call_evidence WHERE root_run_id=:root ORDER BY sequence""",
            {"root": root_id}, ("owner_principal", "workspace_id", "session_id", "sequence"))
        correction_buckets = select("agent_domain_correction_buckets", """SELECT *
            FROM agent_domain_correction_buckets WHERE root_run_id=:root ORDER BY task_id,action""",
            {"root": root_id}, ("root_run_id", "task_id", "action"))
        claims = select("agent_domain_call_claims", """SELECT * FROM agent_domain_call_claims
            WHERE root_run_id=:root ORDER BY claim_id""", {"root": root_id}, ("claim_id",))
        if parent is None and any((ingress, domain_observations, domain_evidence,
                                   correction_buckets, claims)):
            raise AgentConflict("failed plain Root has late ingress or domain evidence")
        self._require_acp_root_terminal_safe(connection, root_id)
        terminal = self._acp_terminal_evidence_snapshot(connection, root_id)
        if terminal["terminal_unknown_claim_count"] != 0:
            raise AgentConflict("unresolved business domain claims prevent operator close")
        self._require_judgment_root_result_before_close(connection, root_id, "interrupted")
        judgment = fetch_one(connection, "SELECT root_run_id FROM research_judgment_acp_roots WHERE root_run_id=:root" + lock,
                             {"root": root_id})
        if judgment is not None:
            raise AgentConflict("judgment Root is outside the ordinary Product process-fence scope")
        approvals = [] if parent is None else select("agent_approvals", """SELECT * FROM agent_approvals
            WHERE run_id IN (:parent,:root_agent) ORDER BY run_id,approval_id""",
            {"parent": parent["run_id"], "root_agent": parent["run_id"]}, ("approval_id",))
        # There may be child approvals; include them with an explicit bound query.
        if len(agent_runs) > 1:
            child_ids = sorted(set(by_run) - {parent["run_id"]})
            for child_id in child_ids:
                approvals.extend(select("agent_approvals", """SELECT * FROM agent_approvals
                    WHERE run_id=:run ORDER BY approval_id""", {"run": child_id}, ("approval_id",)))
        audit_rows = []
        for run_id in sorted(by_run):
            audit_rows.extend(select("agent_audit", """SELECT * FROM agent_audit
                WHERE run_id=:run ORDER BY created_at,audit_id""", {"run": run_id}, ("audit_id",)))
        runtime_receipts = select("agent_runtime_receipts", """SELECT * FROM agent_runtime_receipts
            WHERE owner_principal=:owner AND workspace_id=:workspace AND session_id=:session
            ORDER BY sequence""", {"owner": owner, "workspace": workspace_id, "session": session_id},
            ("owner_principal", "workspace_id", "session_id", "sequence"))
        if failed_terminal:
            terminal_receipts = [row for row in runtime_receipts
                                 if row.get("sequence") == root["terminal_sequence"]]
            expected_receipt = {
                "schema_version": "agent-run-lifecycle-receipt.v1",
                "root_run_id": root_id, "sequence": root["terminal_sequence"],
                "event_sha256": root["terminal_event_sha256"],
            }
            if (len(terminal_receipts) > 1
                    or not terminal_receipts and frozen_settlement != expected_receipt
                    or terminal_receipts and (
                        terminal_receipts[0].get("trace_id") != trace_id
                        or terminal_receipts[0].get("receipt_json") != expected_receipt)):
                raise AgentConflict("failed Root terminal receipt is not exact")
        elif completed_terminal:
            terminal_receipts = [row for row in runtime_receipts
                                 if row.get("sequence") == root["terminal_sequence"]]
            expected_receipt = {
                "schema_version": "agent-run-lifecycle-receipt.v1",
                "root_run_id": root_id, "sequence": root["terminal_sequence"],
                "event_sha256": root["terminal_event_sha256"],
            }
            if (len(terminal_receipts) > 1
                    or (terminal_receipts and (
                        terminal_receipts[0].get("trace_id") != trace_id
                        or terminal_receipts[0].get("receipt_json") != expected_receipt))
                    or frozen_settlement != expected_receipt):
                raise AgentConflict("completed Root terminal receipt is not exact")

        old = request["old_runner"]
        successor = request["successor"]
        runner_bindings: dict[str, dict[str, Any]] = {}
        prepared_receipts: dict[str, dict[str, Any]] = {}
        for descriptor in (old, successor):
            runner_id = descriptor["runner_instance_id"]
            self._lifecycle_lock(connection, f"acp-prebind:v1:{workspace_id}:{runner_id}")
            runner_identity = {field: descriptor[field] for field in (
                "runner_instance_id", "runner_boot_id", "state_generation", "signed_instance_sha256")}
            binding = self._qualified_admission_start_binding(
                connection, workspace_id=workspace_id, runner_identity=runner_identity)
            if (binding.get("runner_boot_id") != descriptor["runner_boot_id"]
                    or binding.get("state_generation") != descriptor["state_generation"]
                    or binding.get("signed_instance_sha256") != descriptor["signed_instance_sha256"]):
                raise AgentConflict("runner START binding differs from the fence request")
            prepare_rows = execute(connection, """SELECT audit_id,actor_principal,action,resource_type,
                    resource_id,outcome,idempotency_key,request_sha256,detail_json,response_json,created_at
                FROM operations_audit WHERE action=:action AND resource_id=:runner
                ORDER BY created_at,audit_id""" + lock,
                {"action": PREPARE_ACTION, "runner": runner_id})
            if len(prepare_rows) != 1 or not isinstance(prepare_rows[0].get("response_json"), dict):
                raise AgentConflict("runner prepare anchor is not unique")
            prepared = prepare_rows[0]["response_json"]
            if prepared.get("workspace_id") != workspace_id:
                raise AgentConflict("runner prepare anchor belongs to another Workspace")
            runner_bindings[runner_id] = binding
            prepared_receipts[runner_id] = prepared
            for anchor in execute(connection, """SELECT audit_id,actor_principal,action,resource_type,
                    resource_id,outcome,idempotency_key,request_sha256,detail_json,response_json,created_at
                FROM operations_audit WHERE action IN (:prepare,:activate) AND resource_id=:runner
                ORDER BY action,audit_id""" + lock,
                {"prepare": PREPARE_ACTION, "activate": ACTIVATE_ACTION, "runner": runner_id}):
                add("operations_audit", {"audit_id": anchor["audit_id"]}, anchor)
        old_binding = runner_bindings[old["runner_instance_id"]]
        if (old_binding != request["prestart_binding"]
                or _r2_digest(old_binding) != old["prestart_binding_sha256"]
                or prepared_receipts[old["runner_instance_id"]].get("deployment") != old["deployment"]
                or prepared_receipts[old["runner_instance_id"]].get("state_volume") != old["state_volume"]):
            raise AgentConflict("old runner identity or deployment differs from its stored prebind")
        successor_binding = runner_bindings[successor["runner_instance_id"]]
        if (successor_binding.get("backend_activation_receipt_sha256")
                != successor["active_binding_receipt_sha256"]
                or successor.get("state_generation") != old.get("state_generation")
                or prepared_receipts[successor["runner_instance_id"]].get("state_volume") != old["state_volume"]):
            raise AgentConflict("successor does not hold the exact old authoritative volume")
        if not allow_closed:
            if root.get("authority_status") == "active" and root.get("authority_boot_id") != current["boot_id"]:
                raise AgentConflict("active Root does not belong to current authority")
            if root.get("authority_status") == "authority_revoked_unconfirmed" and root.get("authority_boot_id") != scope["runtime_boot_id"]:
                raise AgentConflict("revoked Root is not bound to the recorded execution boot")

        rows.sort(key=lambda row: (row["table"], _r2_canonical_json(row["key"])))
        if len(rows) > 100_000:
            raise AgentConflict("Backend process-fence preimage exceeds its row bound")
        preimage = {"schema_version": _R2_PREIMAGE_SCHEMA, "rows": rows}
        preimage["sha256"] = _r2_digest({"schema_version": _R2_PREIMAGE_SCHEMA, "rows": rows})
        if len(_r2_canonical_json(preimage)) > 2 * 1024 * 1024:
            raise AgentConflict("Backend process-fence preimage exceeds its byte bound")
        return {"root": root, "agent_runs": agent_runs, "terminal": terminal,
                "failed_terminal": failed_terminal, "completed_terminal": completed_terminal,
                "authority_current": current, "authority_previous": prev,
                "preimage": preimage, "rows": rows}

    def close_runtime_root_by_operator_process_fence(
        self, *, request: object, operator_uid: int, operator_name: str,
        completed_cleanup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically persist one trusted process-fence proof and close its Root."""
        if completed_cleanup is not None:
            try:
                completed_cleanup = _r2_validate_completed_cleanup_request(completed_cleanup)
            except OperatorProcessFenceContractError as exc:
                raise AgentConflict("completed cleanup request is malformed") from exc
            if (not isinstance(request, dict)
                    or completed_cleanup["process_fence_request"] != request):
                raise AgentConflict("completed cleanup request differs from its process-fence request")
            validated = completed_cleanup["process_fence_request"]
        else:
            try:
                validated = _r2_validate_request(request)
            except OperatorProcessFenceContractError as exc:
                raise AgentConflict("operator process-fence request is malformed") from exc
        if type(operator_uid) is not int or not 0 <= operator_uid <= 2**32 - 1 or not _is_bounded_utf8_text(operator_name, 256):
            raise AgentUnauthorized("Engineering operator identity is invalid")
        request_sha = _r2_digest(validated)
        operation_id = validated["operation_id"]
        workspace_id = validated["scope"]["workspace_id"]
        root_id = validated["scope"]["root_run_id"]
        key = _R2_FENCE_PREFIX + operation_id
        audit_id = self._operator_process_fence_audit_id("ops_acp_process_fence_", key)
        guard_engine = getattr(self, "runtime_authority_guard_engine", None)
        if guard_engine is None:
            raise AgentPersistenceError("runtime authority writer gate is unavailable")
        with transaction(guard_engine) as gate_connection:
            self._lifecycle_lock(gate_connection, "runtime-authority:agent-writers")
            with self._transaction() as connection:
                self._lifecycle_lock(connection, "runtime-authority:current")
                self._lifecycle_lock(connection, "workspace-reset|" + workspace_id)
                existing_rows = execute(connection, """SELECT audit_id,actor_principal,action,resource_type,
                        resource_id,outcome,idempotency_key,request_sha256,detail_json,response_json,created_at
                    FROM operations_audit WHERE audit_id=:id OR idempotency_key=:key FOR UPDATE""",
                    {"id": audit_id, "key": key})
                if len(existing_rows) > 1:
                    raise AgentConflict("process-fence operation identity is ambiguous")
                existing = existing_rows[0] if existing_rows else None
                if existing is not None:
                    if (existing.get("audit_id") != audit_id or existing.get("request_sha256") != request_sha
                            or existing.get("idempotency_key") != key):
                        raise AgentConflict("process-fence operation ID was reused with changed content")
                    from .operator_process_fence import _validate_reserved_proof_row
                    proof = _validate_reserved_proof_row(existing)
                    if proof["request_sha256"] != request_sha:
                        raise AgentConflict("stored process-fence proof differs from the exact retry")
                    stored_cleanup = proof.get("operator_completed_cleanup")
                    if ((stored_cleanup is not None) != (completed_cleanup is not None)
                            or (stored_cleanup is not None and _r2_digest(
                                completed_cleanup["original_terminal_receipt"])
                                != stored_cleanup["original_terminal_receipt_sha256"])):
                        raise AgentConflict("process-fence retry changed the completed cleanup terminal")
                    current = self._operator_process_fence_snapshot(connection, validated, lock_rows=True,
                        allow_closed=True, completed_cleanup=completed_cleanup)
                    if current["preimage"]["sha256"] != proof["expected_poststate_sha256"]:
                        raise AgentConflict("closed Backend snapshot changed after process-fence proof")
                    return _r2_validate_close_receipt(existing["response_json"])

                snapshot = self._operator_process_fence_snapshot(connection, validated, lock_rows=True,
                    completed_cleanup=completed_cleanup)
                now = _now()
                failed_terminal = snapshot["failed_terminal"]
                completed_terminal = snapshot["completed_terminal"]
                if completed_terminal != (completed_cleanup is not None):
                    raise AgentConflict("completed cleanup discriminator does not match the exact Root state")
                if completed_terminal and snapshot["root"].get("status") != "completed":
                    raise AgentConflict("cleanup-only proof requires the exact completed Root")
                delta = {
                    "close_at": now,
                    "root": {"id": root_id,
                        "before": {field: snapshot["root"].get(field) for field in (
                            "status", "authority_status", "updated_at", "terminal_acp_ingress_sequence",
                            "terminal_acp_ingress_sha256", "terminal_unknown_claim_count",
                            "terminal_unknown_claims_sha256")},
                        "after": ({field: snapshot["root"].get(field) for field in (
                            "status", "authority_status", "updated_at", "terminal_acp_ingress_sequence",
                            "terminal_acp_ingress_sha256", "terminal_unknown_claim_count",
                            "terminal_unknown_claims_sha256")}
                            if failed_terminal or completed_terminal else {"status": "interrupted", "authority_status": "closed",
                                "updated_at": now, **snapshot["terminal"]})},
                    "agent_runs": [{"id": run["run_id"],
                        "before": {field: run.get(field) for field in ("status", "authority_status", "updated_at", "version")},
                        "after": {"status": "interrupted", "authority_status": "closed",
                                  "updated_at": now, "version": run["version"] + 1}}
                        for run in snapshot["agent_runs"] if not completed_terminal
                        if run.get("status") == "active" and run.get("authority_status") in {
                            "active", "authority_revoked_unconfirmed"}],
                    "inserted_proof_operations_audit_id": audit_id,
                }
                delta["sha256"] = _r2_digest(delta)
                post_rows = []
                root_mutable = delta["root"]["after"]
                run_mutable = {item["id"]: item["after"] for item in delta["agent_runs"]}
                for row in snapshot["rows"]:
                    copied = {**row, "row": dict(row["row"])}
                    if copied["table"] == "agent_runtime_turns" and copied["row"].get("root_run_id") == root_id:
                        copied["row"].update(root_mutable)
                    elif copied["table"] == "agent_runs" and copied["row"].get("run_id") in run_mutable:
                        copied["row"].update(run_mutable[copied["row"]["run_id"]])
                    post_rows.append(copied)
                expected_poststate = _r2_digest({"schema_version": _R2_PREIMAGE_SCHEMA, "rows": post_rows})
                runtime_observation = validated["runtime_binding_observation"]
                runtime_binding_sha = runtime_observation["raw_sha256"]
                evidence_sha = _r2_digest({
                    "schema_version": "byq-acp-operator-engineering-evidence.v1",
                    "native_fence": validated["native_fence"],
                    "runtime_binding_sha256": runtime_binding_sha,
                    "runtime_binding_evidence_sha256": runtime_observation["evidence_sha256"],
                })
                process = {
                    "schema_version": _R2_FENCE_SCHEMA, "operation_id": operation_id,
                    "request_sha256": request_sha, "scope": validated["scope"],
                    "authority": validated["authority"], "old_runner": validated["old_runner"],
                    "native_fence": validated["native_fence"], "successor": validated["successor"],
                    "prestart_binding": validated["prestart_binding"],
                    "runtime_binding_observation": validated["runtime_binding_observation"],
                    "backend_preimage": snapshot["preimage"], "allowed_poststate_delta": delta,
                    "expected_poststate_sha256": expected_poststate,
                    "backend_snapshot_sha256": snapshot["preimage"]["sha256"],
                    "runtime_binding_sha256": runtime_binding_sha,
                    "engineering_evidence_sha256": evidence_sha,
                    **snapshot["terminal"],
                    "operator": {"uid": operator_uid, "name": operator_name},
                    "disposition": "operator_process_fence_confirmed",
                }
                if failed_terminal:
                    process["disposition"] = "operator_failed_terminal_fence_confirmed"
                if completed_terminal:
                    process["disposition"] = "operator_completed_cleanup_confirmed"
                process_sha = _r2_digest(process)
                fact_key = ("operator_failed_terminal" if failed_terminal else
                            "operator_completed_cleanup" if completed_terminal else "operator_interruption")
                terminal_fact = {"schema_version": (
                        "byq-agent-root-operator-failed-terminal-fence.v1" if failed_terminal else
                        "byq-agent-root-operator-completed-cleanup-proof.v1" if completed_terminal
                        else "byq-agent-root-operator-interruption.v1"),
                    "operation_id": operation_id, "root_run_id": root_id,
                    "outcome": "failed" if failed_terminal else "completed" if completed_terminal else "interrupted",
                    "process_fence_receipt_sha256": process_sha, **snapshot["terminal"]}
                if completed_terminal:
                    terminal_fact["original_terminal_receipt_sha256"] = _r2_digest(
                        completed_cleanup["original_terminal_receipt"])
                if failed_terminal:
                    terminal_fact.update({"sequence": snapshot["root"]["terminal_sequence"],
                                          "event_sha256": snapshot["root"]["terminal_event_sha256"]})
                terminal_fact["receipt_sha256"] = _r2_digest(terminal_fact)
                proof = {**process, fact_key: terminal_fact,
                         "process_fence_receipt_sha256": process_sha}
                proof["receipt_sha256"] = _r2_digest(proof)
                try:
                    proof = _r2_validate_proof(proof)
                except OperatorProcessFenceContractError as exc:
                    raise AgentConflict("constructed process-fence proof is invalid") from exc
                close_receipt = {
                    "schema_version": _R2_CLOSE_RECEIPT_SCHEMA, "operation_id": operation_id,
                    "workspace_id": workspace_id, "root_run_id": root_id,
                    "process_fence_receipt_sha256": proof["process_fence_receipt_sha256"],
                    fact_key: terminal_fact, "scope": validated["scope"],
                    "authority": validated["authority"],
                    "runner": {"old_runner_instance_id": validated["old_runner"]["runner_instance_id"],
                        "successor_runner_instance_id": validated["successor"]["runner_instance_id"],
                        "tombstone_sha256": validated["successor"]["tombstone_sha256"]},
                    "engineering_evidence_sha256": evidence_sha,
                    "runtime_binding_sha256": runtime_binding_sha,
                }
                try:
                    _r2_validate_close_receipt(close_receipt)
                except OperatorProcessFenceContractError as exc:
                    raise AgentConflict("constructed process-fence close receipt is invalid") from exc
                # Terminal lifecycle sequence/hash stay NULL: this is a distinct
                # operator interruption fact, not a fabricated Adapter event.
                if failed_terminal or completed_terminal:
                    updated_roots = [{"root_run_id": root_id}]
                else:
                    updated_roots = execute(connection, """UPDATE agent_runtime_turns SET status='interrupted',authority_status='closed',
                    updated_at=:now,terminal_acp_ingress_sequence=:ingress_sequence,
                    terminal_acp_ingress_sha256=:ingress_sha,terminal_unknown_claim_count=:unknown_count,
                    terminal_unknown_claims_sha256=:unknown_sha WHERE root_run_id=:root
                    AND status='active' AND authority_status IN ('active','authority_revoked_unconfirmed')
                    RETURNING root_run_id""",
                    {"now": now, "ingress_sequence": snapshot["terminal"]["terminal_acp_ingress_sequence"],
                     "ingress_sha": snapshot["terminal"]["terminal_acp_ingress_sha256"],
                     "unknown_count": snapshot["terminal"]["terminal_unknown_claim_count"],
                     "unknown_sha": snapshot["terminal"]["terminal_unknown_claims_sha256"], "root": root_id})
                if len(updated_roots) != 1:
                    raise AgentConflict("Root changed before the atomic operator close")
                for run_delta in delta["agent_runs"]:
                    updated_runs = execute(connection, """UPDATE agent_runs SET status='interrupted',authority_status='closed',
                        updated_at=:now,version=version+1 WHERE run_id=:run AND root_run_id=:root
                        AND status='active' AND authority_status IN ('active','authority_revoked_unconfirmed')
                        RETURNING run_id""",
                        {"now": now, "run": run_delta["id"], "root": root_id})
                    if len(updated_runs) != 1:
                        raise AgentConflict("AgentRun changed before the atomic operator close")
                execute(connection, """INSERT INTO operations_audit
                    (audit_id,actor_principal,action,resource_type,resource_id,outcome,idempotency_key,
                     request_sha256,detail_json,response_json,created_at)
                    VALUES (:id,:actor,:action,'workspace',:workspace,'closed',:key,:request_sha,
                        CAST(:detail AS jsonb),CAST(:response AS jsonb),:now)""",
                    {"id": audit_id, "actor": f"engineering:{operator_name}:{operator_uid}",
                     "action": _R2_FENCE_ACTION, "workspace": workspace_id, "key": key,
                     "request_sha": request_sha, "detail": json.dumps({"proof": proof}, separators=(",", ":")),
                     "response": json.dumps(close_receipt, separators=(",", ":")), "now": now})
                return close_receipt

    def persist_operator_process_fence_handoff(
        self, *, close_receipt: object, handoff: object, operator_uid: int, operator_name: str,
    ) -> dict[str, Any]:
        """Persist one exact cleanup-confirmation authority handoff before Runtime I/O."""
        try:
            close = _r2_validate_close_receipt(close_receipt)
            value = _r2_validate_handoff(handoff, close_receipt=close)
        except OperatorProcessFenceContractError as exc:
            raise AgentConflict("operator handoff is malformed") from exc
        if (type(operator_uid) is not int or not 0 <= operator_uid <= 2**32 - 1
                or not _is_bounded_utf8_text(operator_name, 256)
                or value["operator"] != {"uid": operator_uid, "name": operator_name}):
            raise AgentUnauthorized("Engineering handoff identity is invalid")
        operation_id = value["operation_id"]
        root_id = value["root_run_id"]
        workspace_id = value["scope"]["workspace_id"]
        proof_key = _R2_FENCE_PREFIX + operation_id
        handoff_key = _R2_HANDOFF_PREFIX + operation_id  # gitleaks:allow
        audit_id = self._operator_process_fence_audit_id("ops_acp_process_fence_handoff_", handoff_key)
        guard_engine = getattr(self, "runtime_authority_guard_engine", None)
        if guard_engine is None:
            raise AgentPersistenceError("runtime authority writer gate is unavailable")
        with transaction(guard_engine) as gate_connection:
            self._lifecycle_lock(gate_connection, "runtime-authority:agent-writers")
            with self._transaction() as connection:
                self._lifecycle_lock(connection, "runtime-authority:current")
                self._lifecycle_lock(connection, "workspace-reset|" + workspace_id)
                self._lifecycle_lock(connection, "root:" + root_id)
                authority = self._current_authority_row(connection, for_update=True)
                if (authority is None or authority.get("boot_id") != value["new_authority"]["boot_id"]
                        or authority.get("epoch") != value["new_authority"]["epoch"]):
                    raise AgentConflict("handoff does not name the exact current Runtime authority")
                proof_row = fetch_one(connection, """SELECT audit_id,actor_principal,action,resource_type,
                        resource_id,outcome,idempotency_key,request_sha256,detail_json,response_json,created_at
                    FROM operations_audit WHERE idempotency_key=:key FOR UPDATE""", {"key": proof_key})
                if proof_row is None:
                    raise AgentConflict("original process-fence proof is missing")
                from .operator_process_fence import _validate_reserved_proof_row
                proof = _validate_reserved_proof_row(proof_row)
                if (proof.get("receipt_sha256") != value["proof_receipt_sha256"]
                        or proof.get("request_sha256") != value["original_request_sha256"]
                        or proof_row.get("response_json") != close
                        or proof.get("runtime_binding_sha256") != value["runtime_binding_sha256"]
                        or proof.get("operation_id") != operation_id
                        or proof.get("scope") != value["scope"]
                        or "operator_completed_cleanup" not in proof):
                    raise AgentConflict("handoff differs from the immutable completed-cleanup proof")
                snapshot = self._operator_process_fence_snapshot(connection, {
                    "scope": proof["scope"], "authority": proof["authority"],
                    "old_runner": proof["old_runner"], "successor": proof["successor"],
                    "prestart_binding": proof["prestart_binding"],
                    "runtime_binding_observation": proof["runtime_binding_observation"],
                }, lock_rows=True, allow_closed=True,
                    completed_cleanup={"original_terminal_receipt": _r2_runtime_binding(
                        proof["runtime_binding_observation"]).get("settlement_receipt")},
                    handoff_authority_delta={"old_authority": value["old_authority"],
                                             "new_authority": value["new_authority"],
                                             "new_authority_receipt_sha256":
                                                 value["preflight"]["new_authority_receipt_sha256"]})
                if snapshot["preimage"]["sha256"] != proof["expected_poststate_sha256"]:
                    raise AgentConflict("Backend post-image changed before Runtime replacement handoff")
                root = fetch_one(connection, """SELECT status,authority_status,terminal_sequence,
                        terminal_event_sha256 FROM agent_runtime_turns WHERE root_run_id=:root FOR UPDATE""",
                    {"root": root_id})
                terminal = _r2_runtime_binding(proof["runtime_binding_observation"]).get("settlement_receipt")
                if (root is None or root["status"] != "completed" or root["authority_status"] != "closed"
                        or root["terminal_sequence"] != 344
                        or root["terminal_event_sha256"] != "0763e967f42dc958edbf3fb832b1dc5f84b4dfc2455cc4a774debc763fe45e1e"
                        or not isinstance(terminal, dict) or terminal.get("sequence") != 344
                        or terminal.get("event_sha256") != root["terminal_event_sha256"]):
                    raise AgentConflict("A-only completed terminal post-image changed")
                old_ack = fetch_one(connection, "SELECT audit_id FROM operations_audit WHERE idempotency_key=:key FOR UPDATE",
                    {"key": _R2_ACK_PREFIX + operation_id})
                if old_ack is not None:
                    raise AgentConflict("original ACK already exists; handoff is not pending")
                retry_rows = execute(connection, """SELECT audit_id,actor_principal,action,resource_type,
                        resource_id,outcome,idempotency_key,request_sha256,detail_json,response_json
                    FROM operations_audit WHERE audit_id=:id OR idempotency_key=:key FOR UPDATE""",
                    {"id": audit_id, "key": handoff_key})
                if len(retry_rows) > 1:
                    raise AgentConflict("handoff audit identity is ambiguous")
                if retry_rows:
                    row = retry_rows[0]
                    from .operator_process_fence import _validate_reserved_handoff_row
                    saved = _validate_reserved_handoff_row(row)
                    if row.get("detail_json") != {"close_receipt": close, "handoff": value} or saved != value:
                        raise AgentConflict("handoff retry changed its immutable input")
                    return saved
                now = _now()
                execute(connection, """INSERT INTO operations_audit
                    (audit_id,actor_principal,action,resource_type,resource_id,outcome,idempotency_key,
                     request_sha256,detail_json,response_json,created_at)
                    VALUES (:id,:actor,:action,'workspace',:workspace,'pending',:key,:request_sha,
                        CAST(:detail AS jsonb),CAST(:response AS jsonb),:now)""",
                    {"id": audit_id, "actor": f"engineering:{operator_name}:{operator_uid}",
                     "action": _R2_HANDOFF_ACTION, "workspace": workspace_id, "key": handoff_key,
                     "request_sha": _r2_digest({"close_receipt": close, "handoff": value}),
                     "detail": json.dumps({"close_receipt": close, "handoff": value}, separators=(",", ":")),
                     "response": json.dumps(value, separators=(",", ":")), "now": now})
                return value

    def confirm_operator_process_fence_handoff(
        self, *, close_receipt: object, handoff: object, runtime_observation: object,
        operator_uid: int, operator_name: str,
    ) -> dict[str, Any]:
        """Persist the exact new-Runtime observation after the separate handoff audit."""
        try:
            close = _r2_validate_close_receipt(close_receipt)
            value = _r2_validate_handoff(handoff, close_receipt=close)
            observation = _r2_validate_handoff_observation(runtime_observation, handoff=value)
        except OperatorProcessFenceContractError as exc:
            raise AgentConflict("Runtime handoff observation is malformed") from exc
        if type(operator_uid) is not int or not _is_bounded_utf8_text(operator_name, 256):
            raise AgentUnauthorized("Engineering handoff identity is invalid")
        operation_id, root_id = value["operation_id"], value["root_run_id"]
        workspace_id = value["scope"]["workspace_id"]
        handoff_key = _R2_HANDOFF_PREFIX + operation_id  # gitleaks:allow
        ack_key = _R2_HANDOFF_ACK_PREFIX + operation_id  # gitleaks:allow
        ack_id = self._operator_process_fence_audit_id("ops_acp_process_fence_handoff_ack_", ack_key)
        guard_engine = getattr(self, "runtime_authority_guard_engine", None)
        if guard_engine is None:
            raise AgentPersistenceError("runtime authority writer gate is unavailable")
        with transaction(guard_engine) as gate_connection:
            self._lifecycle_lock(gate_connection, "runtime-authority:agent-writers")
            with self._transaction() as connection:
                self._lifecycle_lock(connection, "runtime-authority:current")
                self._lifecycle_lock(connection, "workspace-reset|" + workspace_id)
                self._lifecycle_lock(connection, "root:" + root_id)
                authority = self._current_authority_row(connection, for_update=True)
                if (authority is None or authority.get("boot_id") != value["new_authority"]["boot_id"]
                        or authority.get("epoch") != value["new_authority"]["epoch"]):
                    raise AgentConflict("Runtime handoff observation lost current authority")
                from .operator_process_fence import _validate_reserved_handoff_row, _validate_reserved_handoff_ack_row
                handoff_row = fetch_one(connection, """SELECT audit_id,actor_principal,action,resource_type,
                        resource_id,outcome,idempotency_key,request_sha256,detail_json,response_json,created_at
                    FROM operations_audit WHERE idempotency_key=:key FOR UPDATE""", {"key": handoff_key})
                if handoff_row is None or _validate_reserved_handoff_row(handoff_row) != value:
                    raise AgentConflict("protected Runtime handoff record is missing or changed")
                proof_row = fetch_one(connection, """SELECT audit_id,actor_principal,action,resource_type,
                        resource_id,outcome,idempotency_key,request_sha256,detail_json,response_json,created_at
                    FROM operations_audit WHERE idempotency_key=:key FOR UPDATE""",
                    {"key": _R2_FENCE_PREFIX + operation_id})
                if proof_row is None:
                    raise AgentConflict("original process-fence proof disappeared")
                from .operator_process_fence import _validate_reserved_proof_row
                proof = _validate_reserved_proof_row(proof_row)
                if (proof.get("receipt_sha256") != value["proof_receipt_sha256"]
                        or proof_row.get("response_json") != close):
                    raise AgentConflict("handoff no longer matches original close proof")
                original_binding = _r2_runtime_binding(proof["runtime_binding_observation"])
                snapshot = self._operator_process_fence_snapshot(connection, {
                    "scope": proof["scope"], "authority": proof["authority"],
                    "old_runner": proof["old_runner"], "successor": proof["successor"],
                    "prestart_binding": proof["prestart_binding"],
                    "runtime_binding_observation": proof["runtime_binding_observation"],
                }, lock_rows=True, allow_closed=True,
                    completed_cleanup={"original_terminal_receipt": original_binding.get("settlement_receipt")},
                    handoff_authority_delta={"old_authority": value["old_authority"],
                                             "new_authority": value["new_authority"],
                                             "new_authority_receipt_sha256":
                                                 value["preflight"]["new_authority_receipt_sha256"]})
                if snapshot["preimage"]["sha256"] != proof["expected_poststate_sha256"]:
                    raise AgentConflict("Backend post-image changed before handoff confirmation")
                retry_rows = execute(connection, """SELECT audit_id,actor_principal,action,resource_type,
                        resource_id,outcome,idempotency_key,request_sha256,detail_json,response_json
                    FROM operations_audit WHERE audit_id=:id OR idempotency_key=:key FOR UPDATE""",
                    {"id": ack_id, "key": ack_key})
                if len(retry_rows) > 1:
                    raise AgentConflict("handoff ACK identity is ambiguous")
                confirmation = {"schema_version": _R2_HANDOFF_CONFIRMATION_SCHEMA,
                    "operation_id": operation_id, "handoff_sha256": value["handoff_sha256"],
                    "proof_receipt_sha256": value["proof_receipt_sha256"],
                    "close_receipt_sha256": value["close_receipt_sha256"],
                    "runtime_observation": observation,
                    "operator": {"uid": operator_uid, "name": operator_name}, "confirmed_at": _now()}
                confirmation["receipt_sha256"] = _r2_digest(confirmation)
                confirmation = _r2_validate_handoff_confirmation(confirmation, handoff=value)
                if retry_rows:
                    row = retry_rows[0]
                    saved = _validate_reserved_handoff_ack_row(row)
                    if row.get("detail_json") != {"handoff": value, "runtime_observation": observation}:
                        raise AgentConflict("handoff ACK retry changed its exact observation")
                    return saved
                now = _now()
                execute(connection, """INSERT INTO operations_audit
                    (audit_id,actor_principal,action,resource_type,resource_id,outcome,idempotency_key,
                     request_sha256,detail_json,response_json,created_at)
                    VALUES (:id,:actor,:action,'workspace',:workspace,'confirmed',:key,:request_sha,
                        CAST(:detail AS jsonb),CAST(:response AS jsonb),:now)""",
                    {"id": ack_id, "actor": f"engineering:{operator_name}:{operator_uid}",
                     "action": _R2_HANDOFF_ACK_ACTION, "workspace": workspace_id, "key": ack_key,
                     "request_sha": _r2_digest({"handoff": value, "runtime_observation": observation}),
                     "detail": json.dumps({"handoff": value, "runtime_observation": observation}, separators=(",", ":")),
                     "response": json.dumps(confirmation, separators=(",", ":")), "now": now})
                return confirmation

    def confirm_operator_process_fence_ack(
        self, *, close_receipt: object, runtime_observation: object,
        operator_uid: int, operator_name: str,
    ) -> dict[str, Any]:
        """Persist confirmation of the exact Runtime-produced observation; never release a slot."""
        try:
            close = _r2_validate_close_receipt(close_receipt)
            observation = _r2_validate_operator_observation(runtime_observation, close_receipt=close)
        except OperatorProcessFenceContractError as exc:
            raise AgentConflict("Runtime operator observation is malformed or mismatched") from exc
        if type(operator_uid) is not int or not 0 <= operator_uid <= 2**32 - 1 or not _is_bounded_utf8_text(operator_name, 256):
            raise AgentUnauthorized("Engineering operator identity is invalid")
        operation_id = close["operation_id"]
        workspace_id = close["workspace_id"]
        root_id = close["root_run_id"]
        proof_key = _R2_FENCE_PREFIX + operation_id
        ack_key = _R2_ACK_PREFIX + operation_id
        ack_id = self._operator_process_fence_audit_id("ops_acp_process_fence_ack_", ack_key)
        guard_engine = getattr(self, "runtime_authority_guard_engine", None)
        if guard_engine is None:
            raise AgentPersistenceError("runtime authority writer gate is unavailable")
        with transaction(guard_engine) as gate_connection:
            self._lifecycle_lock(gate_connection, "runtime-authority:agent-writers")
            with self._transaction() as connection:
                self._lifecycle_lock(connection, "runtime-authority:current")
                self._lifecycle_lock(connection, "workspace-reset|" + workspace_id)
                self._lifecycle_lock(connection, "root:" + root_id)
                _require_local_validation_root_unfenced(connection, root_id)
                proof_row = fetch_one(connection, """SELECT audit_id,actor_principal,action,resource_type,
                        resource_id,outcome,idempotency_key,request_sha256,detail_json,response_json,created_at
                    FROM operations_audit WHERE idempotency_key=:key FOR UPDATE""", {"key": proof_key})
                if proof_row is None:
                    raise AgentConflict("operator process-fence proof is missing")
                from .operator_process_fence import _validate_reserved_proof_row
                proof = _validate_reserved_proof_row(proof_row)
                fact_key = ("operator_failed_terminal" if "operator_failed_terminal" in proof else
                            "operator_completed_cleanup" if "operator_completed_cleanup" in proof
                            else "operator_interruption")
                fact_digest_key = ("operator_failed_terminal_receipt_sha256" if fact_key == "operator_failed_terminal"
                                   else "operator_completed_cleanup_receipt_sha256" if fact_key == "operator_completed_cleanup"
                                   else "operator_interruption_receipt_sha256")
                if proof_row.get("response_json") != close or proof["operation_id"] != operation_id:
                    raise AgentConflict("Runtime observation references another process-fence proof")
                if observation["close_receipt_sha256"] != _r2_digest(close):
                    raise AgentConflict("Runtime observation close digest differs from the stored proof")
                retry_rows = execute(connection, """SELECT audit_id,actor_principal,action,resource_type,
                        resource_id,outcome,idempotency_key,request_sha256,detail_json,response_json,created_at
                    FROM operations_audit WHERE audit_id=:id OR idempotency_key=:key FOR UPDATE""",
                    {"id": ack_id, "key": ack_key})
                if len(retry_rows) > 1:
                    raise AgentConflict("operator ACK identity is ambiguous")
                retry = retry_rows[0] if retry_rows else None
                ack_request = {
                    "schema_version": _R2_ACK_REQUEST_SCHEMA, "operation_id": operation_id,
                    "proof_receipt_sha256": proof["receipt_sha256"],
                    "runtime_ack": observation["runtime_ack"],
                    "domain_call_drain": observation["domain_call_drain"],
                    "slot_release": observation["slot_release"],
                    "engineering_evidence_sha256": proof["engineering_evidence_sha256"],
                    "confirmed_at": observation["observed_at"], "scope": proof["scope"],
                    "authority": proof["authority"], "runner": close["runner"],
                    "superseded_terminal": observation["superseded_terminal"],
                }
                try:
                    ack_request = _r2_validate_ack_request(ack_request)
                except OperatorProcessFenceContractError as exc:
                    raise AgentConflict("Runtime observation does not form the exact ACK request") from exc
                cleanup_retry = ({"original_terminal_receipt": _r2_runtime_binding(
                    proof["runtime_binding_observation"]).get("settlement_receipt")}
                    if fact_key == "operator_completed_cleanup" else None)
                snapshot = self._operator_process_fence_snapshot(connection, {
                    "scope": proof["scope"], "authority": proof["authority"],
                    "old_runner": proof["old_runner"], "successor": proof["successor"],
                    "prestart_binding": proof["prestart_binding"],
                    "runtime_binding_observation": proof["runtime_binding_observation"],
                }, lock_rows=True, allow_closed=True, completed_cleanup=cleanup_retry)
                if snapshot["preimage"]["sha256"] != proof["expected_poststate_sha256"]:
                    raise AgentConflict("Backend snapshot changed before operator ACK confirmation")
                if retry is not None:
                    from .operator_process_fence import _validate_reserved_ack_row
                    ack = _validate_reserved_ack_row(retry)
                    if (retry.get("detail_json") != {"ack_request": ack_request}
                            or ack.get("proof_audit_id") != proof_row.get("audit_id")
                            or ack.get("proof_receipt_sha256") != proof.get("receipt_sha256")
                            or ack.get("terminal_ack_sha256") != _r2_digest(close)):
                        raise AgentConflict("Runtime ACK retry changed its exact observation")
                    return ack
                now = _now()
                runner = close["runner"]
                response = {
                    "schema_version": _R2_ACK_SCHEMA, "operation_id": operation_id,
                    "proof_audit_id": proof_row["audit_id"],
                    "proof_receipt_sha256": proof["receipt_sha256"],
                    fact_digest_key: proof[fact_key]["receipt_sha256"],
                    "scope": proof["scope"], "authority": proof["authority"], "runner": runner,
                    "runtime_ack_sha256": _r2_digest(observation["runtime_ack"]),
                    "root_binding_sha256": close["runtime_binding_sha256"],
                    "terminal_ack_sha256": _r2_digest(close),
                    "last_domain_sequence": observation["domain_call_drain"]["last_domain_sequence"],
                    "drained_sequence": observation["domain_call_drain"]["drained_sequence"],
                    "drain_receipt_sha256": observation["domain_call_drain"]["drain_receipt_sha256"],
                    "slot_release_sha256": observation["slot_release"]["release_receipt_sha256"],
                    "confirmed_at": observation["observed_at"],
                    "operator": {"uid": operator_uid, "name": operator_name},
                    "engineering_evidence_sha256": proof["engineering_evidence_sha256"],
                    "superseded_terminal": observation["superseded_terminal"],
                }
                response["receipt_sha256"] = _r2_digest(response)
                try:
                    response = _r2_validate_ack_receipt(response)
                except OperatorProcessFenceContractError as exc:
                    raise AgentConflict("constructed operator ACK receipt is invalid") from exc
                execute(connection, """INSERT INTO operations_audit
                    (audit_id,actor_principal,action,resource_type,resource_id,outcome,idempotency_key,
                     request_sha256,detail_json,response_json,created_at)
                    VALUES (:id,:actor,:action,'workspace',:workspace,'confirmed',:key,:request_sha,
                        CAST(:detail AS jsonb),CAST(:response AS jsonb),:now)""",
                    {"id": ack_id, "actor": f"engineering:{operator_name}:{operator_uid}",
                     "action": _R2_ACK_ACTION, "workspace": workspace_id, "key": ack_key,
                     "request_sha": _r2_digest(ack_request),
                     "detail": json.dumps({"ack_request": ack_request}, separators=(",", ":")),
                     "response": json.dumps(response, separators=(",", ":")), "now": now})
                return response

    def close_runtime_root(self, root_run_id: object, *, boot_id: object, sequence: object,
                           outcome: object, event_sha256: object) -> dict[str, object]:
        """Close exactly the root and terminal event proven by Adapter evidence."""
        if not isinstance(root_run_id, str) or re.fullmatch(r"[0-9a-f]{32}", root_run_id) is None:
            raise ValueError("invalid exact root run identity")
        boot_id = _runtime_boot_id(boot_id)
        if type(sequence) is not int or not 1 <= sequence <= 2**63 - 1:
            raise ValueError("invalid runtime lifecycle sequence")
        if outcome not in {"completed", "failed", "cancelled", "interrupted"}:
            raise ValueError("invalid runtime lifecycle outcome")
        if not isinstance(event_sha256, str) or _SHA256_PATTERN.fullmatch(event_sha256) is None:
            raise ValueError("event_sha256 must be 64 lowercase hexadecimal characters")
        receipt = {"schema_version": "agent-run-lifecycle-receipt.v1", "sequence": sequence,
                   "root_run_id": root_run_id, "event_sha256": event_sha256}
        with self._transaction() as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            self._lifecycle_lock(connection, "root:" + root_run_id)
            _require_local_validation_root_unfenced(connection, root_run_id)
            root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:id",
                             {"id": root_run_id})
            if root is None:
                raise AgentNotFound("runtime root not found")
            if root["status"] != "active":
                if (root["status"], root["terminal_sequence"], root["terminal_event_sha256"]) == (
                        outcome, sequence, event_sha256):
                    return receipt
                raise AgentConflict("runtime root already has different terminal evidence")
            authority = self._require_current_runtime_boot(connection, boot_id, required=True)
            if (root["authority_status"] != "active" or root["authority_boot_id"] != authority["boot_id"]):
                raise AgentConflict("runtime root no longer has current business authority")
            self._require_judgment_root_result_before_close(connection, root_run_id, outcome)
            self._require_acp_root_terminal_safe(connection, root_run_id)
            terminal_evidence = self._acp_terminal_evidence_snapshot(connection, root_run_id)
            registrations = execute(connection, """SELECT registration_fingerprint
                FROM agent_runtime_registrations WHERE root_run_id=:root
                ORDER BY registration_fingerprint""", {"root": root_run_id})
            for registration in registrations:
                self._lifecycle_lock(connection, "registration:" + registration["registration_fingerprint"])
            now = _now()
            execute(connection, """UPDATE agent_runtime_turns SET status=:outcome,authority_status='closed',
                terminal_sequence=:sequence,terminal_event_sha256=:digest,
                terminal_acp_ingress_sequence=:ingress_sequence,
                terminal_acp_ingress_sha256=:ingress_digest,
                terminal_unknown_claim_count=:unknown_claim_count,
                terminal_unknown_claims_sha256=:unknown_claims_digest,updated_at=:now
                WHERE root_run_id=:root AND status='active' AND authority_status='active'""",
                {"outcome": outcome, "sequence": sequence, "digest": event_sha256,
                 "ingress_sequence": terminal_evidence["terminal_acp_ingress_sequence"],
                 "ingress_digest": terminal_evidence["terminal_acp_ingress_sha256"],
                 "unknown_claim_count": terminal_evidence["terminal_unknown_claim_count"],
                 "unknown_claims_digest": terminal_evidence["terminal_unknown_claims_sha256"],
                 "now": now, "root": root_run_id})
            execute(connection, """UPDATE agent_runs SET status=:outcome,authority_status='closed',
                updated_at=:now,version=version+1 WHERE root_run_id=:root
                AND status IN ('active','pending_binding') AND authority_status='active'""",
                {"outcome": outcome, "now": now, "root": root_run_id})
        return receipt

    @staticmethod
    def _require_lifecycle_workspace(connection: Any, owner: str, workspace: str,
                                     *, terminal_cleanup: bool = False) -> bool:
        match = fetch_one(connection, """SELECT w.workspace_id,
                (w.status='active' AND m.status='active' AND u.status='active') AS active
            FROM workspaces w
            JOIN workspace_memberships m ON m.workspace_id=w.workspace_id
            JOIN users u ON u.user_id=m.user_id
            WHERE w.workspace_id=:workspace AND u.username=:owner
              AND w.owner_user_id=u.user_id AND w.kind='personal' AND m.role='owner'
            FOR SHARE OF w, m, u""",
            {"workspace": workspace, "owner": owner})
        if match is None or (not match["active"] and not terminal_cleanup):
            raise AgentUnauthorized("runtime lifecycle workspace does not match its owner")
        return bool(match["active"])

    def _record_runtime_binding_audit(self, connection: Any, run: dict, root: dict) -> None:
        self._record_audit_row(run, action="runtime_turn_binding", outcome=run["status"],
            resource_type="runtime_turn", resource_id=root["root_run_id"],
            detail={"root_run_id": root["root_run_id"], "terminal_sequence": root["terminal_sequence"]},
            connection=connection)

    def consume_runtime_lifecycle_event(self, event: object, *, _connection=None,
                                        **context: str) -> dict:
        event = validate_lifecycle_event(event)
        receipt = lifecycle_receipt(event)
        trusted_boot_id = context.get("trusted_boot_id")
        params = {"owner": context["trusted_owner"], "workspace": context["trusted_workspace"],
                  "session": context["trusted_session_id"], "trace": context["trusted_trace_id"],
                  "sequence": receipt["sequence"]}
        with (nullcontext(_connection) if _connection is not None else self._transaction()) as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            self._require_lifecycle_workspace(connection, params["owner"], params["workspace"],
                                              terminal_cleanup=event["outcome"] != "active")
            self._lifecycle_lock(connection, "receipt:" + json.dumps(params, sort_keys=True))
            existing = fetch_one(connection, """SELECT * FROM agent_runtime_receipts WHERE
                owner_principal=:owner AND workspace_id=:workspace AND session_id=:session AND sequence=:sequence""", params)
            if existing:
                if existing["trace_id"] != params["trace"] or existing["receipt_json"] != receipt:
                    raise AgentConflict("runtime sequence conflicts with its durable receipt")
                return receipt
            self._require_current_runtime_boot(connection, trusted_boot_id)
            self.apply_runtime_lifecycle_event(event, **context, _connection=connection)
            execute(connection, """INSERT INTO agent_runtime_receipts
                (owner_principal,workspace_id,session_id,trace_id,sequence,receipt_json)
                VALUES (:owner,:workspace,:session,:trace,:sequence,CAST(:receipt AS jsonb))""",
                {**params, "receipt": json.dumps(receipt)})
        return receipt

    def registration_receipt(self, key: str, **context: str) -> dict:
        key = _idempotency(key)
        row = self._fetch_one("SELECT * FROM agent_runs WHERE owner_principal=:owner AND idempotency_key=:key",
                              {"owner": context["owner_principal"], "key": key})
        if row is None or any(row[field] != context[field] for field in (
                "workspace_id", "actor_principal", "session_id", "trace_id", "dsh_run_id")):
            raise AgentNotFound("exact agent registration not found")
        return self._run_row(row)

    def apply_runtime_lifecycle_event(self, event: object, *, trusted_owner: str, trusted_workspace: str,
                                     trusted_session_id: str, trusted_trace_id: str,
                                     trusted_boot_id: str | None = None, _connection=None) -> dict[str, object]:
        """Consume only a trusted BYQ projection; not a Product/model command.

        Terminal receipt, bindings, AgentRun updates and audits share one
        transaction. A delayed registration can never reopen a terminal root.
        """
        event = validate_lifecycle_event(event)
        owner = _principal(trusted_owner, field="owner_principal")
        workspace = _trace(trusted_workspace, field="workspace_id")
        session = _trace(trusted_session_id, field="session_id")
        trace = _trace(trusted_trace_id, field="trace_id")
        if trusted_boot_id is not None:
            trusted_boot_id = _runtime_boot_id(trusted_boot_id)
        root_id, outcome = event["root_run_id"], event["outcome"]
        fingerprint = event.get("registration_fingerprint")
        with (nullcontext(_connection) if _connection is not None else self._transaction()) as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            authority = self._require_current_runtime_boot(connection, trusted_boot_id)
            active_identity = self._require_lifecycle_workspace(connection, owner, workspace,
                                                               terminal_cleanup=outcome != "active")
            self._lifecycle_lock(connection, "root:" + root_id)
            _require_local_validation_root_unfenced(connection, root_id)
            root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:id", {"id": root_id})
            if root and (root["owner_principal"], root["workspace_id"], root["session_id"], root["trace_id"]) != (owner, workspace, session, trace):
                raise AgentUnauthorized("runtime root does not match trusted context")
            if root and authority is not None:
                if root["authority_status"] == "authority_revoked_unconfirmed" or root["authority_boot_id"] != authority["boot_id"]:
                    raise AgentConflict("runtime root belongs to a superseded boot")
                # An exact same-boot terminal replay is checked against its
                # original receipt below. Closing business authority must not
                # make that idempotent acknowledgement impossible.
            if root is None:
                if not active_identity:
                    raise AgentUnauthorized("disabled identity cannot create a runtime root")
                execute(connection, """INSERT INTO agent_runtime_turns
                    (root_run_id, owner_principal, workspace_id, session_id, trace_id, status,
                     authority_status,authority_boot_id,created_at,updated_at)
                    VALUES (:id,:owner,:workspace,:session,:trace,'active','active',:boot_id,:now,:now)""",
                    {"id": root_id, "owner": owner, "workspace": workspace, "session": session,
                     "trace": trace, "boot_id": authority["boot_id"] if authority is not None else None,
                     "now": _now()})
                root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:id", {"id": root_id})
            assert root is not None
            if outcome == "active" and fingerprint is None:
                # A plain Agent turn opens its exact root before any domain
                # AgentRun registration. It grants no AgentRun business call.
                if root["status"] != "active" or root["authority_status"] != "active":
                    raise AgentConflict("runtime root is no longer active")
                return dict(root)
            if fingerprint:
                self._lifecycle_lock(connection, "registration:" + fingerprint)
                previous = fetch_one(connection, "SELECT * FROM agent_runtime_registrations WHERE registration_fingerprint=:fp", {"fp": fingerprint})
                if previous and previous["root_run_id"] != root_id:
                    raise AgentConflict("runtime registration cannot move to another root")
                execute(connection, """INSERT INTO agent_runtime_registrations (registration_fingerprint,root_run_id)
                    VALUES (:fp,:id) ON CONFLICT (registration_fingerprint) DO NOTHING""", {"fp": fingerprint, "id": root_id})
                changed = execute(connection, """UPDATE agent_runs r SET root_run_id=:id,
                        status=CASE WHEN r.parent_run_id IS NOT NULL AND NOT EXISTS (
                            SELECT 1 FROM agent_runs p WHERE p.run_id=r.parent_run_id AND p.root_run_id=:id
                        ) THEN 'failed' ELSE :status END,
                        authority_status=CASE WHEN :authority_status='closed' THEN 'closed' ELSE r.authority_status END,
                        authority_boot_id=COALESCE(:boot_id,r.authority_boot_id),
                        updated_at=:now,version=version+1
                    WHERE runtime_registration_fingerprint=:fp AND owner_principal=:owner AND workspace_id=:workspace
                      AND session_id=:session AND trace_id=:trace AND root_run_id IS NULL
                      AND authority_status='active' AND status IN ('pending_binding','active') RETURNING *""",
                    {"id": root_id, "status": root["status"], "authority_status": root["authority_status"],
                     "now": _now(), "fp": fingerprint,
                     "boot_id": authority["boot_id"] if authority is not None else None,
                     "owner": owner, "workspace": workspace, "session": session, "trace": trace})
            else:
                if root["status"] != "active":
                    if (root["status"] != outcome or root["terminal_sequence"] != event["sequence"]
                            or (root.get("terminal_event_sha256") is not None
                                and root["terminal_event_sha256"] != lifecycle_receipt(event)["event_sha256"])):
                        raise AgentConflict("runtime terminal evidence conflicts with its original receipt")
                    return dict(root)
                # Freeze registrations against concurrent start_run inserts.
                self._require_judgment_root_result_before_close(connection, root_id, outcome)
                self._require_acp_root_terminal_safe(connection, root_id)
                terminal_evidence = self._acp_terminal_evidence_snapshot(connection, root_id)
                bindings = execute(connection, """SELECT registration_fingerprint FROM agent_runtime_registrations
                    WHERE root_run_id=:id ORDER BY registration_fingerprint""", {"id": root_id})
                for binding in bindings:
                    self._lifecycle_lock(connection, "registration:" + binding["registration_fingerprint"])
                execute(connection, """UPDATE agent_runtime_turns SET status=:status,authority_status='closed',
                    terminal_sequence=:sequence,terminal_event_sha256=:digest,
                    terminal_acp_ingress_sequence=:ingress_sequence,
                    terminal_acp_ingress_sha256=:ingress_digest,
                    terminal_unknown_claim_count=:unknown_claim_count,
                    terminal_unknown_claims_sha256=:unknown_claims_digest,updated_at=:now
                    WHERE root_run_id=:id""",
                    {"status": outcome, "sequence": event["sequence"], "digest": lifecycle_receipt(event)["event_sha256"],
                     "ingress_sequence": terminal_evidence["terminal_acp_ingress_sequence"],
                     "ingress_digest": terminal_evidence["terminal_acp_ingress_sha256"],
                     "unknown_claim_count": terminal_evidence["terminal_unknown_claim_count"],
                     "unknown_claims_digest": terminal_evidence["terminal_unknown_claims_sha256"],
                     "now": _now(), "id": root_id})
                root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:id", {"id": root_id})
                changed = execute(connection, """UPDATE agent_runs SET status=:status,authority_status='closed',
                    updated_at=:now,version=version+1
                    WHERE root_run_id=:id AND authority_status='active' AND status IN ('active','pending_binding') RETURNING *""",
                    {"status": outcome, "now": _now(), "id": root_id})
            for run in changed:
                self._record_runtime_binding_audit(connection, run, root)
        return dict(root)

    def _check_agent_run_authority(self, connection, row: dict[str, Any], authority,
                                   trusted_boot_id: str | None) -> None:
        if row.get("authority_status", "active") != "active":
            raise AgentForbidden("agent run business authority is no longer active")
        if authority is None:
            return
        if row.get("authority_boot_id") != authority["boot_id"]:
            raise AgentForbidden("agent run belongs to a superseded runtime boot")
        root_id = row.get("root_run_id")
        if root_id is not None:
            root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:id",
                             {"id": root_id})
            if (root is None or root["status"] != "active" or root["authority_status"] != "active"
                    or root["authority_boot_id"] != authority["boot_id"]):
                raise AgentForbidden("agent run root no longer has current business authority")

    def _authorize_agent_action_in_transaction(self, connection: Any, payload: object, *,
            trusted_owner: str | None, trusted_actor: str | None, trusted_session_id: str | None,
            trusted_dsh_run_id: str | None, trusted_boot_id: str | None
    ) -> tuple[dict[str, object], dict[str, Any], bool]:
        if not isinstance(payload, dict):
            raise ValueError("agent authorization request must be an object")
        allowed = {"run_id", "action", "resource_type", "resource_id"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"agent authorization request has unknown fields: {', '.join(unknown)}")
        run_id = _entity_id(payload.get("run_id"), field="run_id", prefix="agent_run")
        action = _text(payload.get("action"), field="action", max_length=128)
        resource_type = payload.get("resource_type")
        resource_id = payload.get("resource_id")
        if trusted_boot_id is not None:
            trusted_boot_id = _runtime_boot_id(trusted_boot_id)
        self._lifecycle_lock(connection, "runtime-authority:current")
        authority = self._require_current_runtime_boot(connection, trusted_boot_id)
        row = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id = :run_id FOR SHARE", {"run_id": run_id})
        if row is None:
            raise AgentNotFound("agent run not found")
        self._check_run_access(row, trusted_owner=trusted_owner, trusted_actor=trusted_actor)
        self._check_agent_run_authority(connection, row, authority, trusted_boot_id)
        self._check_runtime_context(row, trusted_session_id, trusted_dsh_run_id)
        role = _ALL_ROLE_BY_ID[row["role_id"]]
        index_action = action in {
            "byq_index_pool_catalog", "byq_index_pool_create", "byq_index_pool_status",
        }
        factor_job_action = action == "byq_factor_job_cancel"
        data_demand_action = action == "byq_data_demand_cancel"
        optimization_action = action in {
            "byq_optimization_submit", "byq_optimization_get", "byq_optimization_cancel",
        }
        backtest_auto_action = action in {
            "byq_backtest_task_create", "byq_backtest_task_execute",
        }
        orchestrator_analysis_action = (
            row["role_id"] == "quant_orchestrator"
            and action == "byq_backtest_analysis_get"
        )
        ml_training_create_action = action == "byq_ml_training_create"
        if (action not in role.allowed_tools
                or (index_action and row["role_version"] not in {"2.1.0", "2.2.0", "2.3.0", "2.4.0", "2.5.0"})
                or (factor_job_action and row["role_version"] != role.version)
                or (data_demand_action and row["role_version"] != role.version)
                or (optimization_action and row["role_version"] != role.version)
                or (backtest_auto_action and row["role_version"] != role.version)
                or (orchestrator_analysis_action and row["role_version"] != role.version)
                or (ml_training_create_action and row["role_version"] != role.version)):
            return ({"authorized": False, "decision": "denied", "run_id": run_id,
                "role_id": row["role_id"], "action": action},
                {"run": row, "action": action, "resource_type": resource_type,
                 "resource_id": resource_id}, True)
        policy_level = approval_level_for_tool(action, known_tools=role.allowed_tools)
        requires_approval = action in role.approval_required_actions
        result = {
            "authorized": not requires_approval,
            "decision": "approval_required" if requires_approval else "allowed",
            "approval_level": policy_level,
            "run_id": run_id,
            "role_id": row["role_id"],
            "action": action,
        }
        return result, {"run": row, "action": action, "resource_type": resource_type,
            "resource_id": resource_id}, False

    def authorize(self, payload: object, *, trusted_owner: str | None = None, trusted_actor: str | None = None,
                  trusted_session_id: str | None = None, trusted_dsh_run_id: str | None = None,
                  trusted_boot_id: str | None = None) -> dict[str, object]:
        with self._transaction() as connection:
            result, context, denied = self._authorize_agent_action_in_transaction(connection, payload,
                trusted_owner=trusted_owner, trusted_actor=trusted_actor,
                trusted_session_id=trusted_session_id, trusted_dsh_run_id=trusted_dsh_run_id,
                trusted_boot_id=trusted_boot_id)
            root_id = context["run"].get("root_run_id")
            if root_id:
                self._lifecycle_lock(connection, "root:" + root_id)
                _require_local_validation_root_unfenced(connection, root_id)
            self._record_audit_row(context["run"], action=context["action"],
                outcome=("denied" if denied else
                    ("approval_required" if result["decision"] == "approval_required" else "authorized")),
                resource_type=context["resource_type"], resource_id=context["resource_id"],
                detail={"reason": "role_tool_not_allowed"} if denied else result,
                connection=connection)
            if denied:
                raise AgentForbidden("agent role is not authorized for this domain action")
        return result

    def authorize_acp_agent_tool(self, payload: object, *, trusted_scope: dict,
                                 trusted_identity: dict) -> dict[str, object]:
        """Authorize one observed ACP ingress and persist an exact role-denial receipt."""
        from .domain_call_admission import _canonical_acp_arguments, acp_binding_sha256

        fields = {"schema_version", "mcp_request_id", "arguments"}
        if (not isinstance(payload, dict) or set(payload) != fields
                or payload.get("schema_version") != "byq-acp-agent-authorize.v1"):
            raise ValueError("exact ACP Agent authorization request required")
        request_id = payload["mcp_request_id"]
        if not isinstance(request_id, str) or re.fullmatch(r"[0-9a-f]{32}", request_id) is None:
            raise ValueError("mcp_request_id must be 32 lowercase hexadecimal characters")
        arguments = payload["arguments"]
        arguments_sha256, _ = _canonical_acp_arguments(arguments)
        identity = self._normalize_acp_agent_identity(trusted_identity)
        if (identity["root_run_id"] != trusted_scope["root"]
                or identity["runtime_boot_id"] != trusted_scope["boot_id"]):
            raise AgentUnauthorized("ACP authorization identity does not match trusted runtime scope")
        scope = {"owner": trusted_scope["owner"], "workspace": trusted_scope["workspace"],
            "actor": trusted_scope["actor"], "session": trusted_scope["session"],
            "trace": trusted_scope["trace"], "generation": trusted_scope["generation"]}

        with self._transaction() as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            self._require_lifecycle_workspace(connection, scope["owner"], scope["workspace"])
            self._require_current_acp_boot(connection, identity["runtime_boot_id"])
            self._lifecycle_lock(connection, "acp-mcp-request:" + request_id)
            self._lifecycle_lock(connection, "root:" + identity["root_run_id"])
            _require_local_validation_root_unfenced(connection, identity["root_run_id"])
            root = fetch_one(connection, """SELECT * FROM agent_runtime_turns
                WHERE root_run_id=:root FOR UPDATE""", {"root": identity["root_run_id"]})
            if root is None or any(root.get(key) != value for key, value in {
                    "owner_principal": scope["owner"], "workspace_id": scope["workspace"],
                    "session_id": scope["session"], "trace_id": scope["trace"]}.items()):
                raise AgentNotFound("ACP authorization root not found")
            if (root["status"] != "active" or root.get("authority_status", "active") != "active"
                    or root.get("authority_boot_id") != identity["runtime_boot_id"]):
                raise AgentConflict("ACP authorization root is not active under current Backend authority")
            self._require_judgment_tool_scope(connection, identity, trusted_scope,
                "byq_agent_authorize", arguments, new_dispatch=False)
            ingress = fetch_one(connection, """SELECT * FROM agent_acp_tool_ingress_observations
                WHERE mcp_request_id=:id FOR UPDATE""", {"id": request_id})
            if ingress is None:
                raise AgentNotFound("ACP tool ingress receipt not found")
            if ingress["status"] == "unknown":
                raise AgentConflict("unknown ACP tool ingress cannot receive authorization proof")
            expected = {"owner_principal": scope["owner"], "workspace_id": scope["workspace"],
                "actor_principal": scope["actor"], "session_id": scope["session"],
                "trace_id": scope["trace"], "dsh_run_id": scope["generation"],
                "root_run_id": identity["root_run_id"], "runtime_boot_id": identity["runtime_boot_id"],
                "native_root_session_id": identity["native_root_session_id"],
                "native_agent_session_id": identity["native_agent_session_id"],
                "native_parent_session_id": identity["native_parent_session_id"],
                "origin": identity["origin"], "depth": identity["depth"],
                "tool_name": "byq_agent_authorize", "arguments_sha256": arguments_sha256}
            if any(ingress.get(key) != value for key, value in expected.items()):
                raise AgentConflict("ACP authorization does not match the exact observed request identity or input")
            agent_run_id = self._acp_tool_ingress_agent_run(connection, identity, scope,
                "byq_agent_authorize", bootstrap=False)
            if not agent_run_id or ingress.get("agent_run_id") != agent_run_id:
                raise AgentConflict("ACP authorization ingress does not match its bound native AgentRun")
            if arguments.get("run_id") != agent_run_id:
                raise AgentConflict("ACP authorization run_id does not match native AgentRun")

            prior = fetch_one(connection, """SELECT audit_id,run_id,owner_principal,actor_principal,
                    action,outcome,detail_json FROM agent_audit
                WHERE run_id=:run AND detail_json->'acp_control'->>'mcp_request_id'=:request
                ORDER BY created_at DESC LIMIT 1 FOR SHARE""",
                {"run": agent_run_id, "request": request_id})
            if prior is not None:
                detail = prior.get("detail_json") or {}
                binding = detail.get("acp_control") if isinstance(detail, dict) else None
                expected_binding = {"mcp_request_id": request_id, "root_run_id": identity["root_run_id"],
                    "runtime_boot_id": identity["runtime_boot_id"],
                    "native_root_session_id": identity["native_root_session_id"],
                    "native_agent_session_id": identity["native_agent_session_id"],
                    "native_parent_session_id": identity["native_parent_session_id"],
                    "origin": identity["origin"], "depth": identity["depth"],
                    "agent_run_id": agent_run_id, "tool_name": "byq_agent_authorize",
                    "arguments_sha256": arguments_sha256, "event_sha256": ingress["event_sha256"]}
                if (not isinstance(binding, dict) or any(binding.get(key) != value
                        for key, value in expected_binding.items())
                        or prior["owner_principal"] != scope["owner"]
                        or prior["actor_principal"] != scope["actor"]
                        or prior["action"] != arguments.get("action")):
                    raise AgentConflict("stored ACP authorization result does not match the exact request")
                result = binding.get("result")
                if prior["outcome"] == "denied" and detail.get("reason") == "role_tool_not_allowed":
                    refusal = binding.get("refusal_receipt")
                    self._verify_acp_authorization_denial_receipt(connection, refusal, ingress)
                    return {"status": "denied", "authorization": result, "refusal_receipt": refusal}
                if prior["outcome"] in {"authorized", "approval_required"} and isinstance(result, dict):
                    if ingress["status"] == "settled" and (ingress.get("settlement_json") or {}).get("outcome") != "settled":
                        raise AgentConflict("ACP authorization result conflicts with settled ingress outcome")
                    return {"status": "ok", "authorization": result}
                raise AgentConflict("stored ACP authorization audit is not an exact role result")
            if ingress["status"] != "pending":
                raise AgentConflict("ACP authorization ingress is already settled without its exact audit result")

            if identity["origin"] == "subagent":
                from .acp_task_access import require_task
                require_task(connection, agent_run_id, identity["runtime_boot_id"], "byq_agent_authorize", arguments)
            result, context, denied = self._authorize_agent_action_in_transaction(connection, arguments,
                trusted_owner=scope["owner"], trusted_actor=scope["actor"],
                trusted_session_id=scope["session"], trusted_dsh_run_id=scope["generation"],
                trusted_boot_id=identity["runtime_boot_id"])
            binding = {"mcp_request_id": request_id, "root_run_id": identity["root_run_id"],
                "runtime_boot_id": identity["runtime_boot_id"],
                "native_root_session_id": identity["native_root_session_id"],
                "native_agent_session_id": identity["native_agent_session_id"],
                "native_parent_session_id": identity["native_parent_session_id"],
                "origin": identity["origin"], "depth": identity["depth"],
                "agent_run_id": agent_run_id, "tool_name": "byq_agent_authorize",
                "arguments_sha256": arguments_sha256, "event_sha256": ingress["event_sha256"],
                "result": result}
            if denied:
                audit_id = _new_id("agent_audit")
                refusal_base = {"schema_version": "byq-acp-authorization-denial-receipt.v1",
                    "mcp_request_id": request_id, "root_run_id": identity["root_run_id"],
                    "runtime_boot_id": identity["runtime_boot_id"],
                    "native_agent_session_id": identity["native_agent_session_id"],
                    "agent_run_id": agent_run_id, "tool_name": "byq_agent_authorize",
                    "arguments_sha256": arguments_sha256, "event_sha256": ingress["event_sha256"],
                    "reason": "role_tool_not_allowed", "outcome": "denied", "audit_id": audit_id}
                refusal = {**refusal_base, "receipt_sha256": acp_binding_sha256(refusal_base)}
                binding["refusal_receipt"] = refusal
                self._record_audit_row(context["run"], action=context["action"], outcome="denied",
                    resource_type=context["resource_type"], resource_id=context["resource_id"],
                    detail={"reason": "role_tool_not_allowed", "acp_control": binding},
                    connection=connection, audit_id=audit_id)
                return {"status": "denied", "authorization": result, "refusal_receipt": refusal}
            self._record_audit_row(context["run"], action=context["action"],
                outcome=("approval_required" if result["decision"] == "approval_required" else "authorized"),
                resource_type=context["resource_type"],
                resource_id=context["resource_id"], detail={"acp_control": binding},
                connection=connection)
            return {"status": "ok", "authorization": result}

    @staticmethod
    def _managed_research_resource_id(tool_name: str, arguments: dict) -> str:
        if tool_name in {"byq_market_fund_research", "byq_market_series"}:
            symbol = arguments.get("symbol")
            if isinstance(symbol, str) and symbol:
                return symbol
        elif tool_name == "byq_market_industry_comparison":
            return "SW2021"
        elif tool_name == "byq_market_macro_releases":
            return "CN_MACRO"
        elif tool_name in {"byq_market_index_daily", "byq_data_demand_create"}:
            if tool_name == "byq_data_demand_create" and (
                    arguments.get("purpose") != "research" or arguments.get("scope_kind") != "capability"):
                raise AgentForbidden("managed ACP data demand requires research capability scope")
            symbols = arguments.get("symbols")
            if isinstance(symbols, list) and symbols and all(isinstance(symbol, str) and symbol for symbol in symbols):
                return ",".join(sorted(symbols) if tool_name == "byq_market_index_daily" else symbols)
        raise AgentForbidden("unsupported managed ACP research action or resource")

    def _require_acp_market_read_authorization(self, connection, *, mcp_request_id: str,
            trusted_scope: dict, trusted_identity: dict, tool_name: str, fund_symbol: str | None = None,
            managed_arguments: dict | None = None, authorization_request_id: str | None = None) -> dict[str, Any]:
        """Bind one market read to its immediately preceding durable authorization."""
        from .domain_call_admission import acp_binding_sha256

        managed = authorization_request_id is not None
        if managed:
            arguments_sha256, _ = _canonical_acp_arguments(managed_arguments)
            resource_id = self._managed_research_resource_id(tool_name, managed_arguments)
        elif tool_name in {"byq_market_fund_research", "byq_market_series"}:
            if not isinstance(fund_symbol, str) or not fund_symbol:
                raise AgentForbidden("missing market authorization target")
        elif tool_name not in {"byq_market_session_context", "byq_market_data_capabilities"}:
            raise ValueError("unsupported ACP market metadata read")
        if not isinstance(mcp_request_id, str) or re.fullmatch(r"[0-9a-f]{32}", mcp_request_id) is None:
            raise AgentUnauthorized("exact ACP market read ingress is required")
        identity = self._normalize_acp_agent_identity(trusted_identity)
        scope = {"owner": trusted_scope["owner"], "workspace": trusted_scope["workspace"],
            "actor": trusted_scope["actor"], "session": trusted_scope["session"],
            "trace": trusted_scope["trace"], "generation": trusted_scope["generation"]}
        if (identity["root_run_id"] != trusted_scope["root"]
                or identity["runtime_boot_id"] != trusted_scope["boot_id"]):
            raise AgentUnauthorized("ACP market read identity does not match trusted runtime scope")

        self._lifecycle_lock(connection, "runtime-authority:current")
        self._require_lifecycle_workspace(connection, scope["owner"], scope["workspace"])
        authority = self._require_current_acp_boot(connection, identity["runtime_boot_id"])
        self._lifecycle_lock(connection, "acp-mcp-request:" + mcp_request_id)
        self._lifecycle_lock(connection, "root:" + identity["root_run_id"])
        _require_local_validation_root_unfenced(connection, identity["root_run_id"])
        root = fetch_one(connection, """SELECT * FROM agent_runtime_turns
            WHERE root_run_id=:root FOR UPDATE""", {"root": identity["root_run_id"]})
        if root is None:
            raise AgentNotFound("ACP market read root not found")
        if any(root.get(key) != value for key, value in {
                "owner_principal": scope["owner"], "workspace_id": scope["workspace"],
                "session_id": scope["session"], "trace_id": scope["trace"]}.items()):
            raise AgentUnauthorized("ACP market read does not match the exact Backend root scope")
        if (root["status"] != "active" or root.get("authority_status", "active") != "active"
                or root.get("authority_boot_id") != authority["boot_id"]):
            raise AgentConflict("ACP market read root is not active under current Backend authority")

        read = fetch_one(connection, """SELECT * FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:id FOR UPDATE""", {"id": mcp_request_id})
        if read is None:
            raise AgentNotFound("ACP market read ingress was not observed")
        expected = {"root_run_id": identity["root_run_id"], "runtime_boot_id": identity["runtime_boot_id"],
            "owner_principal": scope["owner"], "workspace_id": scope["workspace"],
            "actor_principal": scope["actor"], "session_id": scope["session"],
            "trace_id": scope["trace"], "dsh_run_id": scope["generation"],
            "native_root_session_id": identity["native_root_session_id"],
            "native_agent_session_id": identity["native_agent_session_id"],
            "native_parent_session_id": identity["native_parent_session_id"],
            "origin": identity["origin"], "depth": identity["depth"], "tool_name": tool_name}
        if any(read.get(key) != value for key, value in expected.items()):
            raise AgentConflict("ACP market read does not match its exact observed ingress")
        if read["status"] != "pending":
            raise AgentConflict("ACP market read ingress has already been dispatched")
        if managed and read["arguments_sha256"] != arguments_sha256:
            raise AgentForbidden("managed ACP research arguments do not match observed ingress")
        run_id = read.get("agent_run_id")
        if not isinstance(run_id, str):
            raise AgentForbidden("ACP market read requires a bound AgentRun")
        bound_run_id = self._acp_tool_ingress_agent_run(connection, identity, scope,
            tool_name, bootstrap=False)
        if bound_run_id != run_id:
            raise AgentConflict("ACP market read ingress changed its bound AgentRun")

        read_event = {"sequence": read["sequence"], "owner_principal": scope["owner"],
            "workspace_id": scope["workspace"], "actor_principal": scope["actor"],
            "session_id": scope["session"], "trace_id": scope["trace"],
            "dsh_run_id": scope["generation"], "agent_run_id": run_id,
            "root_run_id": identity["root_run_id"], "runtime_boot_id": identity["runtime_boot_id"],
            "native_root_session_id": identity["native_root_session_id"],
            "native_agent_session_id": identity["native_agent_session_id"],
            "native_parent_session_id": identity["native_parent_session_id"],
            "origin": identity["origin"], "depth": identity["depth"],
            "tool_name": tool_name, "arguments_sha256": read["arguments_sha256"]}
        read_receipt = {"schema_version": "byq-acp-tool-ingress-receipt.v1",
            "mcp_request_id": mcp_request_id, "root_run_id": identity["root_run_id"],
            "runtime_boot_id": identity["runtime_boot_id"],
            "native_root_session_id": identity["native_root_session_id"],
            "native_agent_session_id": identity["native_agent_session_id"],
            "native_parent_session_id": identity["native_parent_session_id"],
            "origin": identity["origin"], "depth": identity["depth"],
            "tool_name": tool_name, "agent_run_id": run_id,
            "sequence": read["sequence"], "event_sha256": acp_binding_sha256(read_event)}
        if read.get("event_sha256") != read_receipt["event_sha256"] or read.get("receipt_json") != read_receipt:
            raise AgentConflict("ACP market read receipt is inconsistent with its durable event")

        previous = fetch_one(connection, """SELECT * FROM agent_acp_tool_ingress_observations
            WHERE root_run_id=:root AND sequence=:sequence FOR SHARE""",
            {"root": identity["root_run_id"], "sequence": read["sequence"] - 1})
        if (previous is None or previous["tool_name"] != "byq_agent_authorize"
                or previous["agent_run_id"] != run_id or previous["status"] != "settled"
                or (previous.get("settlement_json") or {}).get("outcome") != "settled"
                or any(previous.get(key) != value for key, value in expected.items()
                    if key not in {"tool_name"})):
            raise AgentForbidden("ACP market read requires its immediately preceding exact authorization")

        if managed:
            expected_authorization_digest, _ = _canonical_acp_arguments({
                "run_id": run_id, "action": tool_name, "resource_type": "market_data", "resource_id": resource_id})
            if (previous["mcp_request_id"] != authorization_request_id
                    or previous["arguments_sha256"] != expected_authorization_digest):
                raise AgentForbidden("managed ACP research requires its exact authorization request and resource")
            event, receipt = self._acp_audit_ingress_event_and_receipt(previous)
            settlement = {key: receipt[key] for key in (
                "mcp_request_id", "root_run_id", "runtime_boot_id", "native_agent_session_id", "tool_name",
                "sequence", "event_sha256")}
            settlement["outcome"] = "settled"
            expected_settlement = {"schema_version": "byq-acp-tool-ingress-settle-receipt.v1", **settlement,
                "settlement_sha256": acp_binding_sha256(settlement)}
            if (previous["event_sha256"] != acp_binding_sha256(event) or previous["receipt_json"] != receipt
                    or previous["settlement_json"] != expected_settlement):
                raise AgentConflict("managed ACP research authorization receipts are inconsistent")

        authorization = fetch_one(connection, """SELECT * FROM agent_audit
            WHERE run_id=:run AND detail_json->'acp_control'->>'mcp_request_id'=:request
            FOR SHARE""", {"run": run_id, "request": previous["mcp_request_id"]})
        detail = authorization.get("detail_json") if authorization else None
        control = detail.get("acp_control") if isinstance(detail, dict) else None
        grant = control.get("result") if isinstance(control, dict) else None
        if (authorization is None or authorization["owner_principal"] != scope["owner"]
                or authorization["actor_principal"] != scope["actor"]
                or authorization["action"] != tool_name or authorization["outcome"] != "authorized"
                or not isinstance(control, dict) or not isinstance(grant, dict)
                or control.get("mcp_request_id") != previous["mcp_request_id"]
                or control.get("root_run_id") != identity["root_run_id"]
                or control.get("runtime_boot_id") != identity["runtime_boot_id"]
                or control.get("agent_run_id") != run_id
                or control.get("tool_name") != "byq_agent_authorize"
                or control.get("event_sha256") != previous["event_sha256"]
                or control.get("arguments_sha256") != previous["arguments_sha256"]
                or grant.get("run_id") != run_id or grant.get("action") != tool_name
                or grant.get("authorized") is not True or grant.get("decision") != "allowed"):
            raise AgentForbidden("ACP market read has no exact durable authorization audit")
        if managed:
            if (authorization.get("resource_type") != "market_data" or authorization.get("resource_id") != resource_id
                    or any(control.get(key) != identity[key] for key in (
                        "native_root_session_id", "native_agent_session_id", "native_parent_session_id", "origin", "depth"))):
                raise AgentForbidden("managed ACP research authorization resource or native binding mismatch")
        elif tool_name == "byq_market_fund_research" and authorization.get("resource_id") != fund_symbol:
            raise AgentForbidden("fund authorization target mismatch")
        elif tool_name == "byq_market_series" and (
            authorization.get("resource_type") != "market_data" or authorization.get("resource_id") != fund_symbol
        ):
            raise AgentForbidden("series authorization target mismatch")
        return {"root": root, "read": read, "run_id": run_id, "authorization": authorization}

    def require_acp_market_read_authorization(self, *, mcp_request_id: str,
            trusted_scope: dict, trusted_identity: dict, tool_name: str, fund_symbol: str | None = None,
            catalog_arguments: dict | None = None) -> dict[str, object]:
        """Fail closed before returning ACP-only market information."""
        with self._transaction() as connection:
            verified = self._require_acp_market_read_authorization(connection,
                mcp_request_id=mcp_request_id, trusted_scope=trusted_scope,
                trusted_identity=trusted_identity, tool_name=tool_name, fund_symbol=fund_symbol)
            if catalog_arguments is not None:
                grant = verified["authorization"]
                if (tool_name != "byq_market_data_capabilities" or grant.get("resource_type") != "market_data"
                        or grant.get("resource_id") != "catalog" or trusted_identity["origin"] != "root"
                        or trusted_identity["depth"] != 0):
                    raise AgentForbidden("exact root catalog authorization required")
                continuation = fetch_one(connection, """SELECT status FROM research_data_continuations
                    WHERE dispatch_root_id=:root FOR SHARE""", {"root": trusted_scope["root"]})
                if continuation is not None and continuation["status"] != "bound":
                    raise AgentForbidden("inactive catalog continuation")
            if (tool_name == "byq_market_data_capabilities"
                    and verified["read"]["arguments_sha256"] != _canonical_acp_arguments(catalog_arguments or {})[0]):
                raise AgentForbidden("catalog arguments do not match observed ingress")
            return {"status": "ok", "action": tool_name,
                "agent_run_id": verified["run_id"], "sequence": verified["read"]["sequence"]}

    def record_acp_market_read_audit(self, payload: object, *, trusted_scope: dict,
            trusted_identity: dict) -> dict[str, object]:
        """Persist an outcome derived by the MCP handler for one exact read ingress."""
        fields = {"schema_version", "mcp_request_id", "outcome"}
        schema = payload.get("schema_version") if isinstance(payload, dict) else None
        managed = schema == "byq-acp-managed-research-audit.v1"
        if managed:
            fields.update({"arguments", "authorization_request_id"})
        if (schema not in ("byq-acp-market-read-audit.v1", "byq-acp-managed-research-audit.v1")
                or set(payload) != fields or payload.get("outcome") not in ("success", "failed", "unknown")):
            raise ValueError("exact ACP market read audit request required")
        mcp_request_id = payload["mcp_request_id"]
        identity = self._normalize_acp_agent_identity(trusted_identity)
        if (identity["root_run_id"] != trusted_scope["root"]
                or identity["runtime_boot_id"] != trusted_scope["boot_id"]):
            raise AgentUnauthorized("ACP market read audit identity does not match trusted runtime scope")
        authorization_request_id = payload.get("authorization_request_id")
        if managed:
            if not isinstance(mcp_request_id, str) or re.fullmatch(r"[0-9a-f]{32}", mcp_request_id) is None:
                raise AgentUnauthorized("exact managed ACP research ingress is required")
            if (not isinstance(authorization_request_id, str)
                    or re.fullmatch(r"[0-9a-f]{32}", authorization_request_id) is None):
                raise ValueError("exact managed ACP research authorization request ID required")
            if identity["origin"] != "root" or identity["depth"] != 0:
                raise AgentForbidden("managed ACP research requires an ordinary root AgentRun")
        with self._transaction() as connection:
            observed_read = fetch_one(connection, """SELECT tool_name FROM agent_acp_tool_ingress_observations
                WHERE mcp_request_id=:id""", {"id": mcp_request_id})
            if observed_read is None:
                raise AgentNotFound("ACP market read ingress was not observed")
            verified = self._require_acp_market_read_authorization(connection,
                mcp_request_id=mcp_request_id, trusted_scope=trusted_scope,
                trusted_identity=identity, tool_name=observed_read["tool_name"],
                managed_arguments=payload.get("arguments"), authorization_request_id=authorization_request_id)
            read = verified["read"]
            run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:run FOR UPDATE",
                {"run": verified["run_id"]})
            if run is None or run["root_run_id"] != identity["root_run_id"]:
                raise AgentConflict("ACP market read audit AgentRun changed")
            if managed and run["role_id"] == RESEARCH_JUDGMENT_ROLE_ID:
                raise AgentForbidden("managed ACP research requires an ordinary root AgentRun")
            resource_type = verified["authorization"].get("resource_type")
            resource_id = verified["authorization"].get("resource_id")
            marker = {"mcp_request_id": mcp_request_id, "event_sha256": read["event_sha256"],
                "sequence": read["sequence"], "root_run_id": identity["root_run_id"],
                "runtime_boot_id": identity["runtime_boot_id"], "agent_run_id": verified["run_id"]}
            settlement = read.get("settlement_json")
            if managed:
                marker.update(authorize_request_id=authorization_request_id,
                    arguments_sha256=read["arguments_sha256"])
                if read.get("settled_at") is not None:
                    raise AgentConflict("managed ACP research audit must precede ingress settlement")
                if settlement is not None:
                    from .fund_demand_refusal import _MARKER, _validate_marker

                    if not isinstance(settlement, dict) or set(settlement) != {_MARKER}:
                        raise AgentConflict("managed ACP research audit must precede ingress settlement")
                    # The durable no-job proof is attached while the demand ingress is pending.
                    _validate_marker(read, settlement[_MARKER])
                    if payload["outcome"] == "success":
                        raise AgentConflict("managed ACP research outcome conflicts with the durable demand refusal")
            prior = fetch_one(connection, """SELECT * FROM agent_audit
                WHERE run_id=:run AND detail_json->'acp_verified_read'->>'mcp_request_id'=:request
                FOR SHARE""", {"run": verified["run_id"], "request": mcp_request_id})
            if prior is not None:
                stored_marker = (prior.get("detail_json") or {}).get("acp_verified_read")
                if (prior["action"] != read["tool_name"] or prior["outcome"] != payload["outcome"]
                        or not isinstance(stored_marker, dict)
                        or stored_marker.get("event_sha256") != read["event_sha256"]):
                    raise AgentConflict("stored ACP market read audit conflicts with exact outcome")
                if managed and (stored_marker != marker or prior["owner_principal"] != trusted_scope["owner"]
                        or prior["actor_principal"] != trusted_scope["actor"]
                        or prior["resource_type"] != resource_type or prior["resource_id"] != resource_id):
                    raise AgentConflict("stored managed ACP research audit conflicts with exact request")
                return {"status": "ok", "action": prior["action"],
                    "mcp_request_id": mcp_request_id, "audit_id": prior["audit_id"]}
            if not managed and settlement is not None:
                raise AgentConflict("ACP market read audit must precede ingress settlement")
            audit = self._record_audit_row(run, action=read["tool_name"], outcome=payload["outcome"],
                resource_type=resource_type, resource_id=resource_id,
                detail={"acp_verified_read": marker}, connection=connection)
            return {"status": "ok", "action": read["tool_name"],
                "mcp_request_id": mcp_request_id, "audit_id": audit["audit_id"]}

    def record_acp_agent_audit(self, payload: object, *, trusted_scope: dict,
                               trusted_identity: dict, mcp_request_id: object) -> dict[str, object]:
        """Record one audit only after the exact ACP ingress and bound run are locked."""
        from .domain_call_admission import _ACP_AUDIT_MARKER_SCHEMA

        if not isinstance(mcp_request_id, str) or re.fullmatch(r"[0-9a-f]{32}", mcp_request_id) is None:
            raise AgentUnauthorized("exact ACP audit observation is required")
        identity = self._normalize_acp_agent_identity(trusted_identity)
        if (identity["root_run_id"] != trusted_scope.get("root")
                or identity["runtime_boot_id"] != trusted_scope.get("boot_id")):
            raise AgentUnauthorized("ACP audit identity does not match the trusted runtime")
        arguments_sha256, _ = _canonical_acp_arguments(payload)
        scope = {"owner": trusted_scope["owner"], "workspace": trusted_scope["workspace"],
            "actor": trusted_scope["actor"], "session": trusted_scope["session"],
            "trace": trusted_scope["trace"], "generation": trusted_scope["generation"]}

        with self._transaction() as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            self._require_lifecycle_workspace(connection, scope["owner"], scope["workspace"])
            authority = self._require_current_acp_boot(connection, identity["runtime_boot_id"])
            self._lifecycle_lock(connection, "acp-mcp-request:" + mcp_request_id)
            self._lifecycle_lock(connection, "root:" + identity["root_run_id"])
            _require_local_validation_root_unfenced(connection, identity["root_run_id"])
            root = fetch_one(connection, """SELECT * FROM agent_runtime_turns
                WHERE root_run_id=:root FOR SHARE""", {"root": identity["root_run_id"]})
            if root is None:
                raise AgentNotFound("ACP Backend root not found")
            if (root["owner_principal"], root["workspace_id"], root["session_id"], root["trace_id"]
                    ) != (scope["owner"], scope["workspace"], scope["session"], scope["trace"]):
                raise AgentUnauthorized("ACP audit does not match the exact Backend root scope")
            if (root["status"] != "active" or root.get("authority_status", "active") != "active"
                    or root.get("authority_boot_id") != authority["boot_id"]):
                raise AgentConflict("ACP audit root is not active under current Backend authority")
            self._require_judgment_tool_scope(
                connection, identity, trusted_scope, "byq_agent_audit", payload, new_dispatch=False)
            agent_run_id = self._acp_tool_ingress_agent_run(
                connection, identity, scope, "byq_agent_audit", bootstrap=False)
            if identity["origin"] == "subagent":
                from .acp_task_access import require_task
                require_task(connection, agent_run_id, identity["runtime_boot_id"], "byq_agent_audit", payload)
            ingress = fetch_one(connection, """SELECT * FROM agent_acp_tool_ingress_observations
                WHERE mcp_request_id=:id FOR UPDATE""", {"id": mcp_request_id})
            if ingress is None:
                raise AgentNotFound("ACP audit ingress not found")
            exact_ingress = {"mcp_request_id": mcp_request_id, "owner_principal": scope["owner"],
                "workspace_id": scope["workspace"], "actor_principal": scope["actor"],
                "session_id": scope["session"], "trace_id": scope["trace"],
                "dsh_run_id": scope["generation"], "runtime_boot_id": identity["runtime_boot_id"],
                "root_run_id": identity["root_run_id"],
                "native_root_session_id": identity["native_root_session_id"],
                "native_agent_session_id": identity["native_agent_session_id"],
                "native_parent_session_id": identity["native_parent_session_id"],
                "origin": identity["origin"], "depth": identity["depth"],
                "agent_run_id": agent_run_id, "tool_name": "byq_agent_audit",
                "arguments_sha256": arguments_sha256, "status": "pending",
                "settlement_json": None, "settled_at": None}
            if any(ingress.get(key) != value for key, value in exact_ingress.items()):
                raise AgentConflict("ACP audit ingress is not the exact pending request")
            event, observed_receipt = self._acp_audit_ingress_event_and_receipt(ingress)
            if (acp_binding_sha256(event) != ingress["event_sha256"]
                    or ingress.get("receipt_json") != observed_receipt):
                raise AgentConflict("ACP audit ingress proof is internally inconsistent")

            run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:run FOR SHARE",
                            {"run": agent_run_id})
            if (run is None or run["root_run_id"] != identity["root_run_id"]
                    or run["owner_principal"] != scope["owner"]
                    or run["actor_principal"] != scope["actor"]
                    or run["session_id"] != scope["session"]
                    or run["trace_id"] != scope["trace"]
                    or run["dsh_run_id"] != scope["generation"]
                    or run.get("authority_boot_id") != identity["runtime_boot_id"]
                    or run["status"] != "active"
                    or run.get("authority_status", "active") != "active"):
                raise AgentConflict("ACP audit AgentRun is not active in the exact ingress scope")

            refusal_reason: str | None = None
            if not isinstance(payload, dict):
                refusal_reason = "invalid_audit_payload"
                values: dict[str, object] = {}
            else:
                try:
                    allowed = {"run_id", "action", "outcome", "resource_type", "resource_id", "detail"}
                    if set(payload) - allowed:
                        raise ValueError("unknown audit request fields")
                    run_id = _entity_id(payload.get("run_id"), field="run_id", prefix="agent_run")
                    if run_id != agent_run_id:
                        raise AgentForbidden("ACP audit must target its exact bound AgentRun")
                    action = _text(payload.get("action"), field="action", max_length=128)
                    outcome = _text(payload.get("outcome"), field="outcome", max_length=64)
                    resource_type = (_text(payload.get("resource_type"), field="resource_type", max_length=64)
                        if payload.get("resource_type") is not None else None)
                    resource_id = (_text(payload.get("resource_id"), field="resource_id", max_length=128)
                        if payload.get("resource_id") is not None else None)
                    values = {"run_id": run_id, "action": action, "outcome": outcome,
                        "resource_type": resource_type, "resource_id": resource_id}
                except ValueError:
                    refusal_reason = "invalid_audit_payload"
                    values = {}
                if refusal_reason is None:
                    try:
                        detail, _ = _audit_detail_object(payload.get("detail", {}), field="detail")
                        _reject_reserved_acp_control(detail)
                        values["detail"] = detail
                    except ValueError:
                        refusal_reason = "invalid_audit_detail"
            if refusal_reason is None:
                if values["action"] in {"byq_market_session_context", "byq_market_data_capabilities"}:
                    prior_read = fetch_one(connection, """SELECT * FROM agent_acp_tool_ingress_observations
                        WHERE root_run_id=:root AND sequence=:sequence FOR SHARE""",
                        {"root": identity["root_run_id"], "sequence": ingress["sequence"] - 1})
                    if (prior_read is not None and prior_read["tool_name"] == values["action"]
                            and prior_read["agent_run_id"] == agent_run_id
                            and prior_read["status"] == "settled"
                            and (prior_read.get("settlement_json") or {}).get("outcome") == "settled"):
                        stored = fetch_one(connection, """SELECT * FROM agent_audit
                            WHERE run_id=:run
                              AND detail_json->'acp_verified_read'->>'mcp_request_id'=:request
                            FOR SHARE""", {"run": agent_run_id,
                                "request": prior_read["mcp_request_id"]})
                        if stored is not None:
                            marker = (stored.get("detail_json") or {}).get("acp_verified_read")
                            if (not isinstance(marker, dict)
                                    or marker.get("event_sha256") != prior_read["event_sha256"]
                                    or stored["action"] != values["action"]
                                    or stored["outcome"] != values["outcome"]
                                    or stored.get("resource_type") != values["resource_type"]
                                    or stored.get("resource_id") != values["resource_id"]):
                                raise AgentConflict("ACP market read audit conflicts with its verified outcome")
                            return {"status": "ok", "audit": stored}
                    raise AgentForbidden("metadata-read outcomes are audited from their exact MCP callback")
                # Revalidate through the same insertion helper before its only side effect.
                audit = self._record_audit_row(run, action=values["action"], outcome=values["outcome"],
                    resource_type=values["resource_type"], resource_id=values["resource_id"],
                    detail=values["detail"], connection=connection)
                return {"status": "ok", "audit": audit}

            refusal_base = {"schema_version": "byq-acp-audit-validation-refusal.v1",
                "mcp_request_id": ingress["mcp_request_id"],
                "owner_principal": ingress["owner_principal"], "workspace_id": ingress["workspace_id"],
                "actor_principal": ingress["actor_principal"], "session_id": ingress["session_id"],
                "trace_id": ingress["trace_id"], "dsh_run_id": ingress["dsh_run_id"],
                "root_run_id": ingress["root_run_id"], "runtime_boot_id": ingress["runtime_boot_id"],
                "native_root_session_id": ingress["native_root_session_id"],
                "native_agent_session_id": ingress["native_agent_session_id"],
                "native_parent_session_id": ingress["native_parent_session_id"],
                "origin": ingress["origin"], "depth": ingress["depth"],
                "agent_run_id": ingress["agent_run_id"], "tool_name": ingress["tool_name"],
                "arguments_sha256": ingress["arguments_sha256"], "sequence": ingress["sequence"],
                "event_sha256": ingress["event_sha256"], "reason": refusal_reason, "outcome": "denied"}
            refusal = {**refusal_base, "receipt_sha256": acp_binding_sha256(refusal_base)}
            marker_base = {"schema_version": _ACP_AUDIT_MARKER_SCHEMA, "refusal_receipt": refusal}
            marker = {**marker_base, "marker_sha256": acp_binding_sha256(marker_base)}
            updated = execute(connection, """UPDATE agent_acp_tool_ingress_observations
                SET settlement_json=CAST(:marker AS jsonb)
                WHERE mcp_request_id=:id AND status='pending' AND settlement_json IS NULL
                  AND settled_at IS NULL RETURNING mcp_request_id""",
                {"marker": json.dumps(marker, allow_nan=False), "id": mcp_request_id})
            if len(updated) != 1:
                raise AgentConflict("ACP audit refusal marker lost its pending ingress race")
            return {"status": "validation_refused", "refusal_receipt": refusal}

    def record_audit(self, payload: object, *, trusted_owner: str | None = None, trusted_actor: str | None = None) -> dict[str, object]:
        if not isinstance(payload, dict):
            raise ValueError("agent audit request must be an object")
        allowed = {"run_id", "action", "outcome", "resource_type", "resource_id", "detail"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"agent audit request has unknown fields: {', '.join(unknown)}")
        run_id = _entity_id(payload.get("run_id"), field="run_id", prefix="agent_run")
        action = _text(payload.get("action"), field="action", max_length=128)
        outcome = _text(payload.get("outcome"), field="outcome", max_length=64)
        detail, _ = _audit_detail_object(payload.get("detail", {}), field="detail")
        _reject_reserved_acp_control(detail)
        row = self._fetch_one("SELECT * FROM agent_runs WHERE run_id = :run_id", {"run_id": run_id})
        if row is None:
            raise AgentNotFound("agent run not found")
        self._check_run_access(row, trusted_owner=trusted_owner, trusted_actor=trusted_actor)
        if row.get("root_run_id") == _HISTORICAL_AUDIT_ROOT_ID:
            # The public audit path historically appended outside the Root
            # lifecycle lock. Serialize only this fixed reconciliation Root so
            # a delayed ordinary audit cannot land after its frozen proof.
            with self._transaction() as connection:
                self._lifecycle_lock(connection, "root:" + _HISTORICAL_AUDIT_ROOT_ID)
                current = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:run_id FOR UPDATE",
                                    {"run_id": run_id})
                if current is None:
                    raise AgentNotFound("agent run not found")
                self._check_run_access(current, trusted_owner=trusted_owner, trusted_actor=trusted_actor)
                root = fetch_one(connection, """SELECT status,authority_status
                    FROM agent_runtime_turns WHERE root_run_id=:root FOR SHARE""",
                    {"root": _HISTORICAL_AUDIT_ROOT_ID})
                if (root is None or root.get("status") != "active"
                        or root.get("authority_status") != "active"):
                    raise AgentForbidden("agent run root is no longer active")
                return self._record_audit_row(
                    current,
                    action=action,
                    outcome=outcome,
                    resource_type=payload.get("resource_type"),
                    resource_id=payload.get("resource_id"),
                    detail=detail,
                    connection=connection,
                )
        if row.get("root_run_id"):
            root_id = row["root_run_id"]
            with self._transaction() as connection:
                self._lifecycle_lock(connection, "root:" + root_id)
                _require_local_validation_root_unfenced(connection, root_id)
                current = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:run_id FOR UPDATE",
                                    {"run_id": run_id})
                if current is None:
                    raise AgentNotFound("agent run not found")
                self._check_run_access(current, trusted_owner=trusted_owner, trusted_actor=trusted_actor)
                return self._record_audit_row(current, action=action, outcome=outcome,
                    resource_type=payload.get("resource_type"), resource_id=payload.get("resource_id"),
                    detail=detail, connection=connection)
        return self._record_audit_row(row, action=action, outcome=outcome,
            resource_type=payload.get("resource_type"), resource_id=payload.get("resource_id"), detail=detail)

    def list_audit(self, run_id: object, *, trusted_owner: str | None = None) -> dict[str, object]:
        run_id = _entity_id(run_id, field="run_id", prefix="agent_run")
        run = self._fetch_one("SELECT * FROM agent_runs WHERE run_id = :run_id", {"run_id": run_id})
        if run is None:
            raise AgentNotFound("agent run not found")
        if trusted_owner and run["owner_principal"] != trusted_owner:
            raise AgentUnauthorized("agent run is not owned by this principal")
        rows = self._execute(
            "SELECT * FROM agent_audit WHERE run_id = :run_id ORDER BY created_at ASC, audit_id ASC",
            {"run_id": run_id},
        )
        return {"run": self._run_row(run), "events": [self._audit_row(row) for row in rows]}

    def create_approval(self, payload: object, *, trusted_owner: str | None = None, trusted_actor: str | None = None,
                        trusted_session_id: str | None = None, trusted_dsh_run_id: str | None = None,
                        trusted_boot_id: str | None = None) -> dict[str, object]:
        if not isinstance(payload, dict):
            raise ValueError("agent approval request must be an object")
        allowed = {"run_id", "action", "reason", "resource_type", "resource_id", "idempotency_key"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"agent approval request has unknown fields: {', '.join(unknown)}")
        run_id = _entity_id(payload.get("run_id"), field="run_id", prefix="agent_run")
        action = _text(payload.get("action"), field="action", max_length=128)
        reason = _text(payload.get("reason"), field="reason", max_length=2000)
        resource_type = (
            _text(payload.get("resource_type"), field="resource_type", max_length=64)
            if payload.get("resource_type") is not None else None
        )
        resource_id = (
            _text(payload.get("resource_id"), field="resource_id", max_length=128)
            if payload.get("resource_id") is not None else None
        )
        if (resource_type is None) != (resource_id is None):
            raise ValueError("resource_type and resource_id must be provided together")
        # Approval and execution must agree before asking a human to approve.
        # Never reinterpret existing approvals or weaken execution-time binding.
        expected_resource = APPROVAL_RESOURCE_TYPES.get(action)
        if expected_resource and (resource_type != expected_resource or resource_id is None):
            raise ValueError(f"{action} requires resource_type={expected_resource} and resource_id")
        key = _idempotency(payload.get("idempotency_key"))
        if trusted_boot_id is not None:
            trusted_boot_id = _runtime_boot_id(trusted_boot_id)
        with self._transaction() as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            authority = self._require_current_runtime_boot(connection, trusted_boot_id)
            run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id = :run_id", {"run_id": run_id})
            if run is None:
                raise AgentNotFound("agent run not found")
            self._check_run_access(run, trusted_owner=trusted_owner, trusted_actor=trusted_actor)
            self._check_agent_run_authority(connection, run, authority, trusted_boot_id)
            self._check_runtime_context(run, trusted_session_id, trusted_dsh_run_id)
            role = _ALL_ROLE_BY_ID[run["role_id"]]
            if action not in role.approval_required_actions:
                raise AgentForbidden("agent action does not require or support this approval boundary")
            if action == "byq_ml_training_create" and run["role_version"] != role.version:
                raise AgentForbidden("old Agent role cannot request an ML training action grant")
            request = {
                "run_id": run_id, "action": action, "reason": reason,
                "resource_type": resource_type, "resource_id": resource_id,
                "idempotency_key": key,
            }
            request_hash = _hash(request)
            existing = fetch_one(
                connection,
                """SELECT approvals.*, runs.session_id AS source_session_id
                   FROM agent_approvals approvals JOIN agent_runs runs ON runs.run_id=approvals.run_id
                   WHERE approvals.run_id = :run_id AND approvals.idempotency_key = :key""",
                {"run_id": run_id, "key": key},
            )
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise AgentConflict("agent approval idempotency key was reused")
                return self._approval_row(existing)
            now = _now()
            approval_id = _new_id("agent_approval")
            execute(
                connection,
                """INSERT INTO agent_approvals
                (approval_id, run_id, owner_principal, actor_principal, action, reason,
                 resource_type, resource_id,
                 status, decision_by, decision_reason, execution_outcome,
                 continuation_status, idempotency_key, request_hash, created_at, updated_at)
                VALUES (:approval_id, :run_id, :owner_principal, :actor_principal, :action, :reason,
                        :resource_type, :resource_id,
                        'pending', NULL, NULL, 'not_started', 'not_requested',
                        :key, :request_hash, :created_at, :updated_at)""",
                {"approval_id": approval_id, "run_id": run_id, "owner_principal": run["owner_principal"],
                 "actor_principal": run["actor_principal"], "action": action, "reason": reason,
                 "resource_type": resource_type, "resource_id": resource_id,
                 "key": key, "request_hash": request_hash, "created_at": now, "updated_at": now},
            )
            row = fetch_one(
                connection,
                """SELECT approvals.*, runs.session_id AS source_session_id
                   FROM agent_approvals approvals JOIN agent_runs runs ON runs.run_id=approvals.run_id
                   WHERE approvals.approval_id=:approval_id FOR UPDATE OF approvals""",
                {"approval_id": approval_id},
            )
            assert row is not None
            # ADR-0085 §3: mint the exact plan-command binding SERVER-SIDE, now, if
            # this approval is the current gate of an existing plan. The binding
            # is never supplied by the caller and is frozen at request time, so an
            # unused older approval can never authorize a later changed plan.
            binding = self._mint_plan_command_binding(connection, row)
            if binding is not None:
                execute(connection, """UPDATE agent_approvals SET
                    plan_task_id=:task, plan_workspace_id=:workspace, plan_version=:plan_version,
                    plan_task_version=:task_version, plan_action=:action,
                    plan_resource_kind=:resource_kind, plan_resource_id=:resource_id,
                    plan_params_digest=:digest, plan_idempotency_key=:key
                    WHERE approval_id=:approval_id""", {**binding, "approval_id": approval_id})
                row = fetch_one(
                    connection,
                    """SELECT approvals.*, runs.session_id AS source_session_id
                       FROM agent_approvals approvals JOIN agent_runs runs ON runs.run_id=approvals.run_id
                       WHERE approvals.approval_id=:approval_id""",
                    {"approval_id": approval_id},
                )
                assert row is not None
            self._record_audit_row(run, action="approval.request", outcome="pending", resource_type="agent_approval", resource_id=approval_id, detail={"action": action}, connection=connection)
        return self._approval_row(row)

    def decide_approval(self, payload: object, *, trusted_owner: str | None = None,
                        trusted_actor: str | None = None,
                        trusted_workspace: str | None = None) -> dict[str, object]:
        if not isinstance(payload, dict):
            raise ValueError("agent approval decision must be an object")
        allowed = {"approval_id", "decision", "rationale"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"agent approval decision has unknown fields: {', '.join(unknown)}")
        approval_id = _entity_id(payload.get("approval_id"), field="approval_id", prefix="agent_approval")
        decision = _text(payload.get("decision"), field="decision", max_length=16)
        if decision not in {"approved", "rejected"}:
            raise ValueError("decision must be approved or rejected")
        rationale = _text(payload.get("rationale") or "", field="rationale", max_length=2000) if payload.get("rationale") else ""
        reviewer = _principal(trusted_actor, field="reviewer_principal") if trusted_actor else None
        if reviewer is None:
            raise AgentUnauthorized("human approval requires a trusted reviewer principal")

        # Binding presence is checked before decision eligibility. A stale or
        # partial frozen plan binding is never allowed to fall through to the
        # generic approval continuation path.
        pre_row = self._fetch_one(
            """SELECT approvals.*, runs.session_id AS source_session_id,
                      runs.owner_principal AS run_owner,
                      to_jsonb(approvals)->>'workspace_id' AS approval_workspace,
                      to_jsonb(runs)->>'workspace_id' AS run_workspace
               FROM agent_approvals approvals JOIN agent_runs runs ON runs.run_id=approvals.run_id
               WHERE approvals.approval_id=:approval_id""", {"approval_id": approval_id})
        if pre_row is None:
            raise AgentNotFound("agent approval not found")
        if trusted_owner and pre_row["owner_principal"] != trusted_owner:
            raise AgentUnauthorized("agent approval is not owned by this principal")
        is_plan_bound = any(pre_row.get(field) is not None for field in _PLAN_BINDING_FIELDS)
        if is_plan_bound:
            frozen = approval_plan_binding(pre_row)
            if frozen is None:
                raise AgentConflict("frozen plan approval binding is incomplete")
            if (pre_row.get("approval_workspace") != frozen["workspace"]
                    or pre_row.get("run_workspace") != frozen["workspace"]
                    or (trusted_workspace and trusted_workspace != frozen["workspace"])):
                raise AgentUnauthorized("agent approval is not bound to this workspace")
            if not self._research_task_actions_available():
                raise AgentConflict("frozen plan approval business-action storage is unavailable")
            return self._decide_plan_bound_approval(
                approval_id, decision, rationale, reviewer, trusted_owner,
                trusted_workspace, pre_row, frozen)
        if trusted_workspace and any(
            workspace is not None and workspace != trusted_workspace
            for workspace in (pre_row.get("approval_workspace"), pre_row.get("run_workspace"))
        ):
            raise AgentUnauthorized("agent approval is not in this workspace")

        with self._transaction() as connection:
            row = fetch_one(
                connection,
                """SELECT approvals.*, runs.session_id AS source_session_id,
                          runs.owner_principal AS run_owner,
                          to_jsonb(approvals)->>'workspace_id' AS approval_workspace,
                          to_jsonb(runs)->>'workspace_id' AS run_workspace
                   FROM agent_approvals approvals JOIN agent_runs runs ON runs.run_id=approvals.run_id
                   WHERE approvals.approval_id=:approval_id FOR UPDATE OF approvals""",
                {"approval_id": approval_id},
            )
            if row is None:
                raise AgentNotFound("agent approval not found")
            if trusted_owner and row["owner_principal"] != trusted_owner:
                raise AgentUnauthorized("agent approval is not owned by this principal")
            if any(row.get(field) is not None for field in _PLAN_BINDING_FIELDS):
                raise AgentConflict("approval acquired a frozen plan binding while locking")
            if trusted_workspace and any(
                workspace is not None and workspace != trusted_workspace
                for workspace in (row.get("approval_workspace"), row.get("run_workspace"))
            ):
                raise AgentUnauthorized("agent approval is not in this workspace")
            if reviewer == row["actor_principal"]:
                raise AgentForbidden("agent actor cannot self-approve a consequential action")
            if row["status"] != "pending":
                if row["status"] != decision or (row.get("decision_reason") or "") != rationale:
                    raise AgentConflict("approval decision replay conflicts with the recorded decision")
                return self._approval_row(row)
            now = _now()
            status = "approved" if decision == "approved" else "rejected"
            outcome = "authorized" if status == "approved" else "not_authorized"
            execute(
                connection,
                "UPDATE agent_approvals SET status = :status, decision_by = :decision_by, decision_reason = :decision_reason, execution_outcome = :execution_outcome, continuation_status = 'queued', updated_at = :updated_at WHERE approval_id = :approval_id",
                {"status": status, "decision_by": reviewer, "decision_reason": rationale, "execution_outcome": outcome, "updated_at": now, "approval_id": approval_id},
            )
            updated = fetch_one(
                connection,
                """SELECT approvals.*, runs.session_id AS source_session_id
                   FROM agent_approvals approvals JOIN agent_runs runs ON runs.run_id=approvals.run_id
                   WHERE approvals.approval_id=:approval_id""",
                {"approval_id": approval_id},
            )
            assert updated is not None
            run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id = :run_id", {"run_id": row["run_id"]})
            assert run is not None
            self._record_audit_row(run, action="approval.decision", outcome=status, resource_type="agent_approval", resource_id=approval_id, detail={"reviewer": reviewer, "decision": decision}, connection=connection)
        return self._approval_row(updated)

    def _decide_plan_bound_approval(
        self, approval_id: str, decision: str, rationale: str, reviewer: str,
        trusted_owner: str | None, trusted_workspace: str | None,
        pre_row: dict, frozen: dict,
    ) -> dict[str, object]:
        with self._transaction() as connection:
            task = fetch_one(connection, """SELECT * FROM research_tasks
                WHERE task_id = :task AND owner_principal = :owner
                  AND workspace_id = :workspace FOR UPDATE""",
                {"task": frozen["task_id"], "owner": pre_row["owner_principal"],
                 "workspace": frozen["workspace"]})
            if task is None:
                raise AgentConflict("frozen plan approval task no longer exists")
            plan_row = fetch_one(connection, """SELECT * FROM research_execution_plans
                WHERE task_id = :task FOR UPDATE""", {"task": frozen["task_id"]})
            row = fetch_one(connection, """SELECT approvals.*, runs.session_id AS source_session_id,
                      runs.owner_principal AS run_owner,
                      to_jsonb(approvals)->>'workspace_id' AS approval_workspace,
                      to_jsonb(runs)->>'workspace_id' AS run_workspace
                FROM agent_approvals approvals JOIN agent_runs runs ON runs.run_id=approvals.run_id
                WHERE approvals.approval_id=:approval_id FOR UPDATE OF approvals""",
                {"approval_id": approval_id})
            if row is None:
                raise AgentNotFound("agent approval not found")
            if (row["owner_principal"] != pre_row["owner_principal"]
                    or row["run_owner"] != row["owner_principal"]
                    or row.get("approval_workspace") != frozen["workspace"]
                    or row.get("run_workspace") != frozen["workspace"]
                    or (trusted_workspace and frozen["workspace"] != trusted_workspace)
                    or (trusted_owner and row["owner_principal"] != trusted_owner)):
                raise AgentUnauthorized("agent approval is not owned by this principal")
            if any(row.get(field) != pre_row.get(field) for field in _PLAN_BINDING_FIELDS):
                raise AgentConflict("frozen plan approval binding changed while acquiring locks")
            locked_binding = approval_plan_binding(row)
            if locked_binding is None or locked_binding != frozen:
                raise AgentConflict("frozen plan approval binding is incomplete or changed")
            existing = fetch_one(connection, """SELECT * FROM research_task_actions
                WHERE source_approval_id = :approval FOR UPDATE""", {"approval": approval_id})
            if reviewer == row["actor_principal"]:
                raise AgentForbidden("agent actor cannot self-approve a consequential action")

            if row["status"] != "pending":
                if row["status"] != decision or (row.get("decision_reason") or "") != rationale:
                    raise AgentConflict("approval decision replay conflicts with the recorded decision")
                if row["status"] not in {"approved", "rejected"} or existing is None:
                    raise AgentConflict("decided plan approval has no exact business action")
                if (existing["source_digest"] != approval_source_digest(row)
                        or existing["request_digest"] != approval_decision_digest(
                            approval_id, decision, rationale)
                        or existing["decision"] != decision):
                    raise AgentConflict("approval source or canonical request digest changed")
                return self._approval_with_action(row, existing)

            if existing is not None:
                raise AgentConflict("pending plan approval already has a business action")
            if not self._validate_plan_approval_binding(connection, row, task, plan_row, locked_binding):
                raise AgentConflict("frozen plan approval binding is stale or does not match its gate")

            now = _now()
            status = "approved" if decision == "approved" else "rejected"
            outcome = "authorized" if status == "approved" else "not_authorized"
            execute(connection, """UPDATE agent_approvals SET status = :status,
                decision_by = :decision_by, decision_reason = :decision_reason,
                execution_outcome = :execution_outcome, continuation_status = 'blocked',
                updated_at = :updated_at WHERE approval_id = :approval_id""", {
                "status": status, "decision_by": reviewer, "decision_reason": rationale,
                "execution_outcome": outcome, "updated_at": now, "approval_id": approval_id,
            })
            updated = fetch_one(connection, """SELECT approvals.*, runs.session_id AS source_session_id,
                      runs.owner_principal AS run_owner,
                      runs.workspace_id AS run_workspace
                FROM agent_approvals approvals JOIN agent_runs runs ON runs.run_id=approvals.run_id
                WHERE approvals.approval_id=:approval_id""", {"approval_id": approval_id})
            assert updated is not None
            action = insert_pending_approval_action(
                connection, updated, binding=locked_binding, decision=status,
                rationale=rationale, now=now)
            run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id = :run_id",
                            {"run_id": row["run_id"]})
            assert run is not None
            self._record_audit_row(run, action="approval.decision", outcome=status,
                resource_type="agent_approval", resource_id=approval_id,
                detail={"reviewer": reviewer, "decision": decision,
                        "business_action_id": action["action_id"]}, connection=connection)
            return self._approval_with_action(updated, action)

    @staticmethod
    def _validate_plan_approval_binding(connection, approval, task, plan_row, binding) -> bool:
        if plan_row is None or approval["run_owner"] != task["owner_principal"]:
            return False
        if (task["workspace_id"] != binding["workspace"]
                or approval["owner_principal"] != task["owner_principal"]
                or plan_row["owner_principal"] != task["owner_principal"]
                or plan_row["workspace_id"] != task["workspace_id"]):
            return False
        from packages.contracts.research_execution_plan import validate_plan
        plan = validate_plan(plan_row["plan"])
        if (plan["task_id"] != task["task_id"] or plan["owner_principal"] != task["owner_principal"]
                or plan["workspace_id"] != task["workspace_id"]
                or int(plan["task_version"]) != int(task["version"])
                or int(plan_row["plan_version"]) != int(plan["plan_version"])
                or int(plan_row["task_version"]) != int(plan["task_version"])
                or plan_row["stage"] != plan["stage"]
                or (binding["plan_version"], binding["task_version"])
                    != (plan["plan_version"], plan["task_version"])):
            return False
        pending = plan.get("approval")
        if (not isinstance(pending, dict)
                or (binding["action"], binding["resource_kind"], binding["resource_id"])
                   != (pending.get("action"), pending.get("resource_kind"), pending.get("resource_id"))
                or approval.get("action") != PLAN_APPROVAL_ACTION.get(binding["action"])
                or approval.get("resource_type") != binding["resource_kind"]
                or approval.get("resource_id") != binding["resource_id"]):
            return False
        reference = (plan.get("references") or {}).get(binding["resource_kind"])
        if not isinstance(reference, dict) or reference.get(binding["resource_kind"]) != binding["resource_id"]:
            return False
        if binding["resource_kind"] in {"strategy_version", "strategy_approval"}:
            artifact = fetch_one(connection, """SELECT artifact_id FROM artifacts
                WHERE artifact_id = :id AND task_id = :task AND owner_principal = :owner
                  AND workspace_id = :workspace""", {
                "id": binding["resource_id"], "task": task["task_id"],
                "owner": task["owner_principal"], "workspace": task["workspace_id"],
            })
            if artifact is None:
                return False
        try:
            digest = plan_command_digest(plan, action=binding["action"],
                resource_kind=binding["resource_kind"], resource_id=binding["resource_id"])
            key = plan_command_idempotency_key(plan, action=binding["action"],
                resource_kind=binding["resource_kind"], resource_id=binding["resource_id"])
        except ValueError:
            return False
        return binding["params_digest"] == digest and binding["idempotency_key"] == key

    def get_approval(self, approval_id: object, *, trusted_owner: str | None = None) -> dict[str, object]:
        approval_id = _entity_id(approval_id, field="approval_id", prefix="agent_approval")
        row = self._fetch_one(
            """SELECT approvals.*, runs.session_id AS source_session_id,
                      runs.owner_principal AS run_owner,
                      to_jsonb(approvals)->>'workspace_id' AS approval_workspace,
                      to_jsonb(runs)->>'workspace_id' AS run_workspace
               FROM agent_approvals approvals
               JOIN agent_runs runs ON runs.run_id = approvals.run_id
               WHERE approvals.approval_id = :approval_id""",
            {"approval_id": approval_id},
        )
        if row is None:
            raise AgentNotFound("agent approval not found")
        if trusted_owner and row["owner_principal"] != trusted_owner:
            raise AgentUnauthorized("agent approval is not owned by this principal")
        return self._approval_with_action(row, self._read_approval_business_action(row))

    def _research_task_actions_available(self) -> bool:
        relation = self._fetch_one(
            "SELECT to_regclass('research_task_actions') IS NOT NULL AS available")
        return bool(relation and relation.get("available"))

    def _read_approval_business_action(self, approval: dict[str, Any]) -> dict | None:
        """Read an action only for a complete, frozen plan-bound approval."""

        has_frozen_binding = any(
            approval.get(field) is not None for field in _PLAN_BINDING_FIELDS)
        if not has_frozen_binding:
            return None
        binding = approval_plan_binding(approval)
        if binding is None:
            raise AgentConflict("frozen plan approval binding is incomplete")
        if (approval.get("approval_workspace") != binding["workspace"]
                or approval.get("run_workspace") != binding["workspace"]
                or approval.get("run_owner") != approval.get("owner_principal")):
            raise AgentConflict("frozen plan approval owner or workspace binding is inconsistent")
        if not self._research_task_actions_available():
            raise AgentPersistenceError(
                "frozen plan approval business-action storage is unavailable")
        action = self._fetch_one("""SELECT * FROM research_task_actions
            WHERE source_approval_id = :approval AND owner_principal = :owner""",
            {"approval": approval["approval_id"], "owner": approval["owner_principal"]})
        if action is None:
            if approval.get("status") != "pending":
                raise AgentConflict("decided plan approval has no exact business action")
            return None
        expected = {
            "task_id": binding["task_id"], "workspace_id": binding["workspace"],
            "plan_version": binding["plan_version"], "task_version": binding["task_version"],
            "action": binding["action"], "resource_kind": binding["resource_kind"],
            "resource_id": binding["resource_id"], "params_digest": binding["params_digest"],
            "idempotency_key": binding["idempotency_key"],
            "source_digest": approval_source_digest(approval),
        }
        if any(action.get(field) != value for field, value in expected.items()):
            raise AgentConflict("business action does not match its frozen approval")
        if (approval.get("status") not in {"approved", "rejected"}
                or action.get("decision") != approval.get("status")
                or action.get("request_digest") != approval_decision_digest(
                    approval["approval_id"], approval["status"],
                    approval.get("decision_reason") or "")):
            raise AgentConflict("business action does not match the recorded approval decision")
        return action

    def list_approvals(
        self, *, trusted_owner: str | None = None, status: str | None = None,
        limit: int = 50, offset: int = 0,
    ) -> dict[str, object]:
        if status not in {None, "pending", "approved", "rejected"}:
            raise ValueError("approval status is invalid")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("approval limit must be between 1 and 100")
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 10_000:
            raise ValueError("approval offset must be between 0 and 10000")
        clauses: list[str] = []
        params: dict[str, object] = {"limit": limit, "offset": offset}
        if trusted_owner:
            clauses.append("approvals.owner_principal = :owner_principal")
            params["owner_principal"] = trusted_owner
        if status:
            clauses.append("approvals.status = :status")
            params["status"] = status
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._execute(
            f"""SELECT approvals.*, runs.session_id AS source_session_id,
                       runs.owner_principal AS run_owner,
                       to_jsonb(approvals)->>'workspace_id' AS approval_workspace,
                       to_jsonb(runs)->>'workspace_id' AS run_workspace
                FROM agent_approvals approvals
                JOIN agent_runs runs ON runs.run_id = approvals.run_id
                {where}
                ORDER BY approvals.created_at DESC, approvals.approval_id DESC
                LIMIT :limit OFFSET :offset""",
            params,
        )
        total_row = self._fetch_one(
            f"SELECT COUNT(*) AS total FROM agent_approvals approvals {where}", params,
        )
        pending_clauses = [clause for clause in clauses if "approvals.status" not in clause]
        pending_clauses.append("approvals.status = 'pending'")
        pending_where = f"WHERE {' AND '.join(pending_clauses)}"
        pending_row = self._fetch_one(
            f"SELECT COUNT(*) AS total FROM agent_approvals approvals {pending_where}", params,
        )
        return {
            "approvals": [self._approval_with_action(
                row, self._read_approval_business_action(row)) for row in rows],
            "total": int((total_row or {}).get("total", 0)),
            "pending_count": int((pending_row or {}).get("total", 0)),
            "limit": limit,
            "offset": offset,
        }

    def dispatch_approved_training(self, scope, create_training, policy):
        """Serialize approval dispatch. A prior uncertain model turn is never replayed."""
        approval_id = _entity_id(scope.get("approval_id"), field="approval_id", prefix="agent_approval")
        params = {"approval": approval_id, "owner": scope.get("owner_principal"),
                  "conversation": scope.get("conversation_id"),
                  "workspace": scope.get("workspace_id"), "session": scope.get("session_id"),
                  "trace": scope.get("trace_id"), "version": ROLE_BY_ID["ml_researcher"].version}
        with self._transaction() as connection:
            row = fetch_one(connection, """
                SELECT a.*, r.root_run_id, r.session_id, r.trace_id, r.workspace_id,
                       r.actor_principal AS source_actor, r.dsh_run_id,
                       w.identity_json, w.identity_json->>'task_id' AS task_id, w.idempotency_key AS training_key,
                       w.state AS watch_state, w.training_run_id
                FROM agent_approvals a
                JOIN agent_runs r ON r.run_id=a.run_id
                JOIN agent_acp_ml_approval_sources s ON s.watch_id=a.resource_id
                    AND s.root_run_id=r.root_run_id AND s.approval_key=a.idempotency_key
                JOIN agent_acp_tool_ingress_observations o ON o.mcp_request_id=s.observation_id
                    AND o.root_run_id=r.root_run_id AND o.agent_run_id=r.run_id
                    AND o.owner_principal=r.owner_principal AND o.workspace_id=r.workspace_id
                    AND o.session_id=r.session_id AND o.trace_id=r.trace_id
                    AND o.origin='root' AND o.tool_name='byq_ml_training_create'
                    AND o.status='settled' AND o.settlement_json->>'outcome'='settled'
                JOIN ml_training_receipt_watches w ON w.watch_id=s.watch_id
                    AND w.owner_principal=r.owner_principal AND w.workspace_id=r.workspace_id
                JOIN research_tasks t ON t.task_id=w.identity_json->>'task_id'
                    AND t.owner_principal=r.owner_principal AND t.workspace_id=r.workspace_id
                JOIN product_conversations c ON c.conversation_id=t.conversation_id
                    AND c.owner_principal=r.owner_principal AND c.workspace_id=r.workspace_id
                JOIN users u ON u.username=t.owner_principal AND u.status='active'
                JOIN workspaces ws ON ws.workspace_id=t.workspace_id AND ws.owner_user_id=u.user_id
                    AND ws.status='active' AND ws.kind='personal'
                JOIN workspace_memberships m ON m.workspace_id=ws.workspace_id AND m.user_id=u.user_id
                    AND m.status='active' AND m.role='owner'
                WHERE a.approval_id=:approval AND a.owner_principal=:owner
                  AND r.owner_principal=:owner AND c.conversation_id=:conversation
                  AND a.workspace_id=r.workspace_id AND r.workspace_id=:workspace
                  AND r.session_id=:session AND r.trace_id=:trace
                  AND a.action='byq_ml_training_create' AND a.resource_type='ml_training_submission'
                  AND a.status='approved' AND a.execution_outcome='authorized' AND a.decision_by=a.owner_principal
                  AND a.decision_by NOT LIKE 'byq-product-agent-%'
                  AND a.actor_principal=r.actor_principal AND r.role_id='ml_researcher'
                  AND r.role_version=:version AND r.parent_run_id IS NULL
                  AND ((r.status='completed' AND r.authority_status='closed')
                       OR (r.status='active' AND r.authority_status='active'))
                  AND c.runtime_session_id=r.session_id AND c.trace_id=r.trace_id AND t.trace_id=r.trace_id
                  AND c.status='active' AND c.execution_state IS NULL
                  AND t.status NOT IN ('cancelled','failed','completed')
                FOR UPDATE OF a FOR SHARE OF r,u,ws,m,t,c
                """, params)
            if not row:
                raise AgentForbidden("approved training scope is unavailable")
            if "byq_ml_training_create" not in ROLE_BY_ID["ml_researcher"].allowed_tools:
                raise AgentForbidden("training role permission was withdrawn")
            assignment = fetch_one(connection, """SELECT * FROM agent_acp_task_assignments
                WHERE run_id=:run FOR SHARE""", {"run": row["run_id"]})
            if assignment and (
                    assignment["withdrawn_at"] is not None
                    or assignment["owner_principal"] != row["owner_principal"]
                    or assignment["workspace_id"] != row["workspace_id"]
                    or assignment["task_id"] != row["task_id"]
                    or assignment["role_id"] != "ml_researcher"
                    or assignment["role_version"] != ROLE_BY_ID["ml_researcher"].version):
                raise AgentForbidden("training task assignment was withdrawn or changed")
            role = ROLE_BY_ID["ml_researcher"]
            base = {"authorized": False, "decision": "approval_required",
                    "approval_level": approval_level_for_tool("byq_ml_training_create", known_tools=role.allowed_tools),
                    "run_id": row["run_id"], "role_id": role.role_id, "action": "byq_ml_training_create"}
            effective, _ = policy.evaluate_authorization_in_transaction(connection, row["owner_principal"], base)
            if effective.get("decision") != "approval_required":
                raise AgentForbidden("current owner policy denies training")
            state = row["continuation_status"]
            if state == "submitted" and row["watch_state"] == "confirmed":
                return {"state": "submitted", "training_run_id": row["training_run_id"]}
            # A confirmed business receipt is authoritative even if the process
            # stopped after the business commit and before the approval update.
            if row["watch_state"] == "confirmed" and row["training_run_id"]:
                run_id = row["training_run_id"]
            elif (state == "queued" and row["continuation_attempt"] == 0
                  and row["watch_state"] == "prepared"):
                context = {"owner_principal": row["owner_principal"], "workspace_id": row["workspace_id"],
                           "actor_principal": row["source_actor"], "session_id": row["session_id"],
                           "trace_id": row["trace_id"], "dsh_run_id": row["dsh_run_id"]}
                payload = {**{k: row["identity_json"][k] for k in (
                    "task_id", "ml_strategy_artifact_id", "stock_pool_snapshot_id")},
                    "experiment_id": row["identity_json"].get("experiment_id"),
                    "trace_id": row["trace_id"], "idempotency_key": row["training_key"],
                    "agent_approval_id": approval_id}
                result = create_training(payload, context)
                run_id = result["training_run"]["training_run_id"]
            else:
                return {"state": "uncertain" if state in ("submitting", "outcome_unknown") else "blocked"}
            execute(connection, """UPDATE agent_approvals SET continuation_status='submitted',
                continuation_root_id=NULL, updated_at=now() WHERE approval_id=:approval""", params)
            return {"state": "submitted", "training_run_id": run_id}

    def pending_training_receipts(self, conversation_id, *, trusted_context, approval_id=None):
        """Return only authorized queued or claimed ML turns for this registered delivery context."""
        with self._transaction() as connection:
            return execute(connection, """
                WITH claims AS (
                SELECT a.approval_id, a.continuation_attempt, s.root_run_id
                FROM agent_approvals a
                JOIN agent_runs r ON r.run_id=a.run_id
                JOIN agent_acp_ml_approval_sources s ON s.watch_id=a.resource_id
                    AND s.root_run_id=r.root_run_id AND s.approval_key=a.idempotency_key
                JOIN ml_training_receipt_watches w ON w.watch_id=s.watch_id
                    AND w.owner_principal=r.owner_principal AND w.workspace_id=r.workspace_id
                JOIN research_tasks t ON t.task_id=w.identity_json->>'task_id'
                    AND t.owner_principal=r.owner_principal AND t.workspace_id=r.workspace_id
                JOIN product_conversations c ON c.conversation_id=t.conversation_id
                    AND c.owner_principal=r.owner_principal AND c.workspace_id=r.workspace_id
                JOIN users u ON u.username=t.owner_principal AND u.status='active'
                JOIN workspaces ws ON ws.workspace_id=t.workspace_id AND ws.owner_user_id=u.user_id
                    AND ws.status='active'
                JOIN workspace_memberships m ON m.workspace_id=ws.workspace_id AND m.user_id=u.user_id
                    AND m.status='active' AND m.role='owner'
                WHERE a.action='byq_ml_training_create' AND a.resource_type='ml_training_submission'
                    AND a.status='approved' AND a.execution_outcome='authorized'
                    AND (CAST(:approval AS text) IS NULL OR a.approval_id=:approval)
                    AND ((a.continuation_status='queued' AND a.continuation_attempt=0)
                         OR (a.continuation_status IN ('submitting','outcome_unknown')
                             AND a.continuation_attempt>0))
                    AND a.continuation_root_id IS NULL AND w.state IN ('prepared','confirmed')
                    AND a.owner_principal=:owner AND r.owner_principal=:owner
                    AND r.workspace_id=:workspace AND r.session_id=:session AND r.trace_id=:trace
                    AND r.role_id='ml_researcher' AND r.parent_run_id IS NULL AND r.role_version=:role_version
                    AND ((r.status='completed' AND r.authority_status='closed')
                         OR (r.status='active' AND r.authority_status='active'))
                    AND c.runtime_session_id=:session AND c.trace_id=:trace AND t.trace_id=:trace
                    AND c.conversation_id=:conversation AND c.status='active'
                    AND c.execution_state IS NULL AND t.status NOT IN ('cancelled','failed','completed')
                ORDER BY s.receipt_checked_at NULLS FIRST, a.approval_id
                LIMIT 8 FOR UPDATE OF s SKIP LOCKED)
                UPDATE agent_acp_ml_approval_sources source SET receipt_checked_at=clock_timestamp()
                FROM claims WHERE source.root_run_id=claims.root_run_id
                RETURNING claims.approval_id, claims.continuation_attempt""", {
                    "approval": approval_id, "role_version": ROLE_BY_ID["ml_researcher"].version,
                    "conversation": conversation_id, "owner": trusted_context["owner_principal"],
                    "workspace": trusted_context["workspace_id"], "session": trusted_context["session_id"],
                    "trace": trusted_context["trace_id"],
                })

    def set_continuation_status(
        self, approval_id: object, status: object, *, trusted_owner: str, expected_attempt: int | None = None,
        continuation_root_id: str | None = None,
    ) -> dict[str, object]:
        approval_id = _entity_id(approval_id, field="approval_id", prefix="agent_approval")
        next_status = _text(status, field="continuation_status", max_length=32)
        if next_status not in {"submitting", "submitted", "failed", "outcome_unknown"}:
            raise ValueError("continuation status is invalid")
        if next_status != "submitting" and (type(expected_attempt) is not int or expected_attempt < 1):
            raise ValueError("continuation completion requires its claimed attempt")
        with self._transaction() as connection:
            row = fetch_one(
                connection,
                "SELECT * FROM agent_approvals WHERE approval_id = :approval_id FOR UPDATE",
                {"approval_id": approval_id},
            )
            if row is None:
                raise AgentNotFound("agent approval not found")
            if row["owner_principal"] != trusted_owner:
                raise AgentUnauthorized("agent approval is not owned by this principal")
            if continuation_root_id is not None and (
                    next_status != "submitted" or row["action"] != "byq_ml_training_create"
                    or not isinstance(continuation_root_id, str) or not 1 <= len(continuation_root_id) <= 128
                    or continuation_root_id.strip() != continuation_root_id):
                raise ValueError("invalid training continuation receipt")
            current = str(row.get("continuation_status") or "not_requested")
            updated_at = row.get("updated_at")
            stale_submission = False
            if current == "submitting" and next_status == "submitting":
                if isinstance(updated_at, str):
                    try:
                        updated_at = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
                    except ValueError:
                        updated_at = None
                if isinstance(updated_at, datetime):
                    if updated_at.tzinfo is None:
                        updated_at = updated_at.replace(tzinfo=timezone.utc)
                    stale_submission = (
                        datetime.now(timezone.utc) - updated_at.astimezone(timezone.utc)
                    ).total_seconds() >= 30
            allowed = {
                "submitting": {"queued", "failed"},
                "submitted": {"submitting", "outcome_unknown"},
                "failed": {"submitting"},
                "outcome_unknown": {"submitting"},
            }
            # Expiry proves the caller disappeared, not that the prompt was
            # never accepted. Do not reclaim and potentially execute twice.
            blocked_state = None
            if stale_submission:
                blocked_state = "outcome_unknown"
            elif next_status == "submitting" and current in {"queued", "failed"} and int(row.get("continuation_attempt") or 0) >= 8:
                blocked_state = "needs_attention"
            expected_resource = APPROVAL_RESOURCE_TYPES.get(row['action'])
            invalid_binding = (next_status == 'submitting' and current in {'queued', 'failed'}
                and row['status'] == 'approved' and expected_resource is not None
                and (row.get('resource_type') != expected_resource or not row.get('resource_id')))
            if invalid_binding:
                blocked_state = 'needs_attention'
                self._record_approval_binding_blocker(connection, row, expected_resource)
            if blocked_state:
                execute(connection, "UPDATE agent_approvals SET continuation_status=:status,updated_at=:now WHERE approval_id=:id",
                        {"status": blocked_state, "now": _now(), "id": approval_id})
            changed = current in allowed[next_status] and blocked_state is None
            if next_status != "submitting" and expected_attempt != int(row.get("continuation_attempt") or 0):
                changed = False
            if changed:
                attempt = int(row.get("continuation_attempt") or 0) + (1 if next_status == "submitting" else 0)
                execute(
                    connection,
                    "UPDATE agent_approvals SET continuation_status=:status, continuation_attempt=:attempt, continuation_root_id=:root, updated_at=:updated_at WHERE approval_id=:approval_id",
                    {"status": next_status, "attempt": attempt, "root":continuation_root_id, "updated_at": _now(), "approval_id": approval_id},
                )
            updated = fetch_one(
                connection,
                """SELECT approvals.*, runs.session_id AS source_session_id
                   FROM agent_approvals approvals JOIN agent_runs runs ON runs.run_id=approvals.run_id
                   WHERE approvals.approval_id=:approval_id""",
                {"approval_id": approval_id},
            )
            assert updated is not None
        return {**self._approval_row(updated), "continuation_changed": changed}

    @staticmethod
    def _mint_plan_command_binding(connection, approval):
        """Mint the exact plan-command binding for a plan-gate approval.

        ADR-0085 §3/P2: a plan-bound human approval must bind the EXACT plan
        command at request time. This resolves the SINGLE current plan whose
        approval requirement exactly matches the approval's action/resource and
        returns a version-, parameter- and idempotency-bound record. An approval
        that does not match exactly one current plan requirement is a compat
        approval and gets no binding. The binding is never caller-supplied.
        """

        plan_action = AGENT_APPROVAL_PLAN_ACTION.get(approval.get("action"))
        resource_type = approval.get("resource_type")
        resource_id = approval.get("resource_id")
        if plan_action is None or not isinstance(resource_type, str) or not isinstance(resource_id, str):
            return None
        rows = execute(connection, """SELECT p.task_id, p.workspace_id, p.plan
            FROM research_execution_plans p
            JOIN research_tasks t ON t.task_id = p.task_id
            WHERE p.owner_principal = :owner AND t.owner_principal = :owner
              AND p.plan -> 'approval' ->> 'action' = :plan_action
              AND p.plan -> 'approval' ->> 'resource_kind' = :resource_type
              AND p.plan -> 'approval' ->> 'resource_id' = :resource_id
              AND p.plan -> 'references' -> CAST(:resource_type AS text)
                    ->> CAST(:resource_type AS text) = :resource_id
            LIMIT 2""",
            {"owner": approval["owner_principal"], "plan_action": plan_action,
             "resource_type": resource_type, "resource_id": resource_id})
        if not rows or len(rows) != 1:
            return None
        plan = rows[0]["plan"]
        try:
            digest = plan_command_digest(
                plan, action=plan_action, resource_kind=resource_type, resource_id=resource_id)
            key = plan_command_idempotency_key(
                plan, action=plan_action, resource_kind=resource_type, resource_id=resource_id)
        except ValueError:
            return None
        return {
            "task": rows[0]["task_id"], "workspace": rows[0]["workspace_id"],
            "plan_version": plan["plan_version"], "task_version": plan["task_version"],
            "action": plan_action, "resource_kind": resource_type, "resource_id": resource_id,
            "digest": digest, "key": key,
        }

    def _record_approval_binding_blocker(self, connection, approval, expected_resource):
        # Only the explicitly linked task waiting on this same resource is
        # affected. Never choose a task by recency or rewrite a domain status.
        if expected_resource not in {'strategy_version', 'ml_strategy_version'}:
            return
        execute(connection, """UPDATE research_tasks t
            SET progress = t.progress || CAST(:checkpoint AS jsonb), updated_at=:now, version=t.version+1
            FROM artifacts a, agent_runs r, product_conversations c
            WHERE a.artifact_id=:resource AND a.kind=:kind AND a.task_id=t.task_id
              AND a.owner_principal=t.owner_principal AND a.workspace_id=t.workspace_id
              AND r.run_id=:run AND r.owner_principal=t.owner_principal AND r.workspace_id=t.workspace_id
              AND t.owner_principal=:owner AND t.conversation_id=c.conversation_id
              AND c.owner_principal=t.owner_principal AND c.workspace_id=t.workspace_id
              AND c.runtime_session_id=r.session_id AND c.trace_id=r.trace_id
              AND t.status IN ('planned','running') AND t.progress->>'stage'='approval'
              AND t.progress->'linked_objects' @> CAST(:linked AS jsonb)""",
            {'resource': approval.get('resource_id'), 'kind': expected_resource,
             'run': approval['run_id'], 'owner': approval['owner_principal'], 'now': _now(),
             'linked': json.dumps([{'kind': 'artifact', 'id': approval.get('resource_id')}]),
             'checkpoint': json.dumps({'stage': 'blocked',
                 'blocked_reason': '审批资源类型与执行动作不匹配，尚未执行策略审批。',
                 'next_action': '按准确的策略版本重新申请审批；旧审批不能作为执行授权。'})})
        run = fetch_one(connection, 'SELECT * FROM agent_runs WHERE run_id=:id', {'id': approval['run_id']})
        self._record_audit_row(run, action='approval.continuation', outcome='blocked',
            resource_type='agent_approval', resource_id=approval['approval_id'],
            detail={'reason': 'approval_resource_mismatch'}, connection=connection)

    @staticmethod
    def _check_runtime_context(row: dict[str, Any], session_id: str | None, generation_id: str | None) -> None:
        if ((session_id is not None and row["session_id"] != session_id)
                or (generation_id is not None and row["dsh_run_id"] != generation_id)):
            raise AgentForbidden("agent run does not belong to this runtime context")

    def _check_run_access(self, row: dict[str, Any], *, trusted_owner: str | None, trusted_actor: str | None) -> None:
        if trusted_owner and row["owner_principal"] != trusted_owner:
            raise AgentUnauthorized("agent run is not owned by this principal")
        if trusted_actor and row["actor_principal"] != trusted_actor:
            raise AgentUnauthorized("agent actor does not match the active run")
        if row["status"] != "active" or row.get("authority_status", "active") != "active":
            raise AgentForbidden("agent run is not active")

    def _record_audit_row(self, run: dict[str, Any], *, action: object, outcome: object, resource_type: object, resource_id: object, detail: object, connection: Any = None, audit_id: str | None = None) -> dict[str, object]:
        action_text = _text(action, field="action", max_length=128)
        outcome_text = _text(outcome, field="outcome", max_length=64)
        resource_type_text = _text(resource_type, field="resource_type", max_length=64) if resource_type is not None else None
        resource_id_text = _text(resource_id, field="resource_id", max_length=128) if resource_id is not None else None
        if action_text == _LOCAL_VALIDATION_HANDOFF_ACTION:
            if (not isinstance(detail, dict)
                    or set(detail) != {"acp_control", "confirmation_baseline"}
                    or not isinstance(detail["confirmation_baseline"], dict)
                    or acp_binding_sha256(detail["confirmation_baseline"])
                       != "923e0702c1495e0c8ddeab6ff4fcb4367492ad0241a716b5fa1c9d4579f86e6a"
                    or validate_local_validation_handoff(detail["acp_control"])["confirmation_baseline_sha256"]
                       != acp_binding_sha256(detail["confirmation_baseline"])):
                raise ValueError("local validation handoff audit baseline is invalid")
            _reject_secret_keys(detail)
            if len(_r2_canonical_json(detail)) > 64 * 1024:
                raise ValueError("local validation handoff audit detail exceeds 65536 bytes")
            detail_value = detail
        else:
            detail_value, _ = _audit_detail_object(detail, field="detail")
        audit_id = audit_id or _new_id("agent_audit")
        created_at = _now()
        params = {
            "audit_id": audit_id,
            "run_id": run["run_id"],
            "owner_principal": run["owner_principal"],
            "actor_principal": run["actor_principal"],
            "action": action_text,
            "outcome": outcome_text,
            "resource_type": resource_type_text,
            "resource_id": resource_id_text,
            "detail_json": detail_value,
            "created_at": created_at,
        }
        sql = """INSERT INTO agent_audit
            (audit_id, run_id, owner_principal, actor_principal, action, outcome,
             resource_type, resource_id, detail_json, created_at)
            VALUES (:audit_id, :run_id, :owner_principal, :actor_principal, :action, :outcome,
                    :resource_type, :resource_id, :detail_json, :created_at)"""
        if connection is None:
            with self._transaction() as tx_connection:
                execute(tx_connection, sql, params)
        else:
            execute(connection, sql, params)
        return {
            "audit_id": audit_id,
            "run_id": run["run_id"],
            "owner_principal": run["owner_principal"],
            "actor_principal": run["actor_principal"],
            "action": action_text,
            "outcome": outcome_text,
            "resource_type": resource_type_text,
            "resource_id": resource_id_text,
            "detail": detail_value,
            "created_at": created_at,
        }

    def _record_local_validation_callback_exit(self, claim_id: str,
                                                mcp_request_id: str) -> dict[str, Any]:
        """Persist the exact exit of one ACP local StrategyDraft validation callback."""
        if (not isinstance(claim_id, str) or re.fullmatch(r"[0-9a-f]{32}", claim_id) is None
                or not isinstance(mcp_request_id, str)
                or re.fullmatch(r"[0-9a-f]{32}", mcp_request_id) is None):
            raise AgentConflict("local validation callback claim identity is invalid")
        audit_id = local_validation_callback_exit_audit_id(claim_id)
        with self._transaction() as connection:
            claim_ref = fetch_one(connection, "SELECT root_run_id FROM agent_domain_call_claims WHERE claim_id=:id",
                                  {"id": claim_id})
            if claim_ref is None:
                raise AgentConflict("local validation callback claim is missing")
            root = claim_ref["root_run_id"]
            self._lifecycle_lock(connection, "root:" + root)
            row = fetch_one(connection, """SELECT c.*,e.owner_principal,e.workspace_id,e.session_id,e.trace_id,
                    e.generation,e.evidence_json,e.receipt_json,e.sequence,e.action AS evidence_action,
                    e.agent_run_id AS evidence_agent_run_id,e.task_id AS evidence_task_id,
                    e.idempotency_key AS evidence_idempotency_key,e.request_sha256 AS evidence_request_sha256,
                    e.input_sha256 AS evidence_input_sha256
                FROM agent_domain_call_claims c JOIN agent_domain_call_evidence e
                  ON e.root_run_id=c.root_run_id AND e.task_id=c.task_id AND e.action=c.action
                 AND e.idempotency_key=c.idempotency_key AND e.request_sha256=c.request_sha256
                 AND e.input_sha256=c.input_sha256 AND e.sequence=c.evidence_sequence
                 AND e.agent_run_id=c.agent_run_id
                WHERE c.claim_id=:id FOR UPDATE OF c""", {"id": claim_id})
            if row is None or row["action"] != "byq_strategy_validate":
                raise AgentConflict("callback-exit proof is limited to an exact strategy validation claim")
            if row["evidence_action"] != "byq_strategy_validate":
                raise AgentConflict("callback-exit evidence action differs from its claim")
            evidence = row["evidence_json"]
            if (not isinstance(evidence, dict) or evidence.get("action") != "byq_strategy_validate"
                    or evidence.get("root_run_id") != root
                    or evidence.get("sequence") != row["evidence_sequence"]
                    or evidence.get("agent_run_id") != row["agent_run_id"]
                    or evidence.get("task_id") != row["task_id"]
                    or evidence.get("idempotency_key") != row["idempotency_key"]
                    or evidence.get("request_sha256") != row["request_sha256"]
                    or evidence.get("input_sha256") != row["input_sha256"]):
                raise AgentConflict("callback-exit evidence does not match the exact claim")
            observations = execute(connection, """SELECT * FROM agent_acp_domain_call_observations
                WHERE root_run_id=:root AND evidence_sequence=:sequence AND action='byq_strategy_validate'
                  AND agent_run_id=:run AND task_id=:task AND idempotency_key=:key
                  AND request_sha256=:request AND input_sha256=:input
                ORDER BY mcp_request_id""", {"root": root, "sequence": row["evidence_sequence"],
                    "run": row["agent_run_id"], "task": row["task_id"], "key": row["idempotency_key"],
                    "request": row["request_sha256"], "input": row["input_sha256"]})
            if len(observations) != 1:
                raise AgentConflict("callback-exit proof requires one exact ACP observation")
            observation = observations[0]
            if observation["mcp_request_id"] != mcp_request_id:
                raise AgentConflict("callback-exit proof differs from the verified ACP observation")
            expected_observation = {
                "owner_principal": row["owner_principal"], "workspace_id": row["workspace_id"],
                "session_id": row["session_id"], "trace_id": row["trace_id"],
                "dsh_run_id": row["generation"], "root_run_id": root,
                "evidence_sequence": row["evidence_sequence"], "agent_run_id": row["agent_run_id"],
                "task_id": row["task_id"], "action": row["action"],
                "idempotency_key": row["idempotency_key"], "request_sha256": row["request_sha256"],
                "input_sha256": row["input_sha256"],
            }
            if any(observation.get(key) != value for key, value in expected_observation.items()):
                raise AgentConflict("callback-exit observation differs from the original claim scope")
            binding = fetch_one(connection, """SELECT status,runtime_boot_id,agent_run_id FROM
                agent_acp_native_agent_registrations WHERE root_run_id=:root
                  AND native_agent_session_id=:native""",
                {"root": root, "native": observation["native_agent_session_id"]})
            if (binding is None or binding["status"] != "bound"
                    or binding["runtime_boot_id"] != observation["runtime_boot_id"]
                    or binding["agent_run_id"] != row["agent_run_id"]):
                raise AgentConflict("callback-exit observation lacks its exact bound native identity")
            run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:id AND owner_principal=:owner",
                            {"id": row["agent_run_id"], "owner": row["owner_principal"]})
            if (run is None or run.get("root_run_id") != root
                    or run.get("actor_principal") != observation["actor_principal"]
                    or observation["actor_principal"] != "byq-product-agent-" + row["session_id"]):
                raise AgentConflict("callback-exit AgentRun is missing")
            scope = {"owner_principal": row["owner_principal"], "workspace_id": row["workspace_id"],
                "actor_principal": observation["actor_principal"], "session_id": row["session_id"],
                "trace_id": row["trace_id"], "generation": row["generation"]}
            observation_identity = {key: observation[key] for key in (
                "mcp_request_id", "owner_principal", "workspace_id", "actor_principal", "session_id",
                "trace_id", "dsh_run_id", "runtime_boot_id", "root_run_id", "native_agent_session_id",
                "sequence", "evidence_sequence", "agent_run_id", "task_id", "action",
                "idempotency_key", "request_sha256", "input_sha256", "event_sha256", "receipt_json")}
            base = {"schema_version": _LOCAL_VALIDATION_CALLBACK_EXIT_SCHEMA, "claim_id": claim_id,
                "root_run_id": root, "mcp_request_id": observation["mcp_request_id"], "scope": scope,
                "authority_boot_id": observation["runtime_boot_id"],
                "evidence_sequence": row["evidence_sequence"], "agent_run_id": row["agent_run_id"],
                "task_id": row["task_id"], "action": row["action"],
                "idempotency_key": row["idempotency_key"], "request_sha256": row["request_sha256"],
                "input_sha256": row["input_sha256"], "evidence_sha256": acp_binding_sha256(evidence),
                "observation_sha256": acp_binding_sha256(observation_identity),
                "callback_disposition": _LOCAL_VALIDATION_CALLBACK_EXIT_OUTCOME}
            receipt = {**base, "receipt_sha256": acp_binding_sha256(base)}
            existing = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id,
                    r.owner_principal AS audit_owner_principal,r.actor_principal AS audit_actor_principal,
                    t.workspace_id AS audit_workspace_id
                FROM agent_audit a JOIN agent_runs r ON r.run_id=a.run_id
                JOIN agent_runtime_turns t ON t.root_run_id=r.root_run_id WHERE a.audit_id=:id""",
                {"id": audit_id})
            if existing is not None:
                prior = _local_validation_callback_exit_from_audit_row(existing, claim_id)
                if prior != receipt or existing["audit_root_run_id"] != root:
                    raise AgentConflict("callback-exit retry differs from its immutable receipt")
                return prior
            self._record_audit_row(run, action=_LOCAL_VALIDATION_CALLBACK_EXIT_ACTION,
                outcome=_LOCAL_VALIDATION_CALLBACK_EXIT_OUTCOME, resource_type="domain_call_claim",
                resource_id=claim_id, detail={"acp_control": receipt}, connection=connection, audit_id=audit_id)
            return receipt

    @staticmethod
    def _run_row(row: dict[str, Any]) -> dict[str, object]:
        result = dict(row)
        result.pop("idempotency_key", None)
        result.pop("request_hash", None)
        result.pop("runtime_registration_fingerprint", None)
        return result

    @staticmethod
    def _audit_row(row: dict[str, Any]) -> dict[str, object]:
        result = dict(row)
        result["detail"] = result.pop("detail_json") or {}
        return result

    @staticmethod
    def _approval_row(row: dict[str, Any]) -> dict[str, object]:
        result = dict(row)
        result.pop("idempotency_key", None)
        result.pop("request_hash", None)
        result.pop("run_owner", None)
        result.pop("business_action_task_id", None)
        result.pop("business_action_id", None)
        result.pop("business_action_status", None)
        # The plan-command binding is internal execution authority; it is never
        # projected to the agent/Product surface (ADR-0085 §3/P2).
        for field in ("plan_task_id", "plan_workspace_id", "plan_version", "plan_task_version",
                      "plan_action", "plan_resource_kind", "plan_resource_id",
                      "plan_params_digest", "plan_idempotency_key"):
            result.pop(field, None)
        return result

    @staticmethod
    def _approval_with_action(row: dict[str, Any], action: dict | None = None) -> dict[str, object]:
        if action is None and row.get("business_action_id") is not None:
            action = {
                "task_id": row.get("business_action_task_id"),
                "action_id": row.get("business_action_id"),
                "status": row.get("business_action_status"),
            }
        result = AgentResearchStore._approval_row(row)
        result["business_action"] = (
            project_research_task_action(action) if isinstance(action, dict) else None
        )
        return result
