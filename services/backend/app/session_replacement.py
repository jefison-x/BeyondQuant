"""Runtime-authority-only authorization for one replacement of a retired binding.

The Runtime verifies its independent signed binding and cleanup evidence before
calling this operation. Backend checks its own durable business facts. No message
or execution is dispatched here.
"""
from __future__ import annotations

import hashlib
import json
import re

from .db import execute, fetch_one
from packages.contracts.agent_run_lifecycle import lifecycle_receipt, registration_fingerprint

SCHEMA_DDL = [
    """CREATE TABLE IF NOT EXISTS agent_session_replacements (
        root_run_id TEXT PRIMARY KEY REFERENCES agent_runtime_turns(root_run_id),
        operation_id TEXT NOT NULL UNIQUE CHECK (operation_id ~ '^[0-9a-f]{64}$'),
        owner_principal TEXT NOT NULL, workspace_id TEXT NOT NULL,
        session_id TEXT NOT NULL, trace_id TEXT NOT NULL,
        request_json JSONB NOT NULL, snapshot_sha256 TEXT NOT NULL,
        response_json JSONB NOT NULL, history_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (session_id, root_run_id)
    )"""
]
_FIELDS = frozenset({"schema_version", "boot_id", "authority_epoch", "previous_boot_id",
                     "previous_authority_epoch", "root_run_id", "runtime_generation",
                     "sequence", "event_sha256", "binding_sha256"})
_HEX32 = re.compile(r"[0-9a-f]{32}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_GENERATION = re.compile(r"generation-[0-9a-f]{32}")


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                         allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _validate(payload):
    if not isinstance(payload, dict) or set(payload) != _FIELDS or payload.get("schema_version") != "byq-session-replacement.v1":
        raise ValueError("exact session replacement fields required")
    for key in ("boot_id", "previous_boot_id", "root_run_id"):
        if not isinstance(payload[key], str) or not _HEX32.fullmatch(payload[key]):
            raise ValueError("invalid " + key)
    for key in ("event_sha256", "binding_sha256"):
        if not isinstance(payload[key], str) or not _HEX64.fullmatch(payload[key]):
            raise ValueError("invalid " + key)
    for key in ("authority_epoch", "previous_authority_epoch", "sequence"):
        if type(payload[key]) is not int or not 1 <= payload[key] <= 2**63 - 1:
            raise ValueError("invalid " + key)
    if not isinstance(payload["runtime_generation"], str) or not _GENERATION.fullmatch(payload["runtime_generation"]):
        raise ValueError("invalid runtime_generation")
    if payload["boot_id"] == payload["previous_boot_id"] or payload["authority_epoch"] <= payload["previous_authority_epoch"]:
        raise ValueError("replacement requires a newer authority")
    return dict(payload)


def _require_idle_data_continuation(connection, rows, demands, conversation, params, value, readiness_store):
    """Reconcile persisted answers and freeze one same-question batch before hashing it."""
    from .agent_research import AgentConflict
    from .data_demand import DataDemandNotFound
    from .research_data_continuation import ResearchDataContinuationStore as Continuations, _message_sha256

    for row in rows:
        if row["status"] == "bound":
            row.update(Continuations._bound_outcome(connection, row))
    pending = [r for r in rows if r["status"] in {"waiting", "dispatching", "bound"}]
    if not pending:
        return
    if (readiness_store is None or len(pending) > 8 or any(r["status"] != "waiting" for r in pending)
            or not any(r["reason"] == "verified_data_ready" for r in pending)):
        raise AgentConflict("unresolved data continuation prevents replacement")
    row = pending[0]
    same_question = ("conversation_id", "trace_id", "source_root_id", "source_boot_id",
                     "source_message_id", "source_message_sequence", "source_message_sha256")
    group = [r for r in rows if all(r[key] == row[key] for key in same_question)]
    if (len(group) > 8 or any(r not in group for r in pending)
            or len({r["source_observation_id"] for r in group}) != len(group)):
        raise AgentConflict("replacement needs one bounded group of distinct source observations")
    # The idle shell is either the original intake or the last successful sibling.
    original = (row["source_root_id"], row["source_boot_id"])
    retired = (value["root_run_id"], value["previous_boot_id"])
    if original != retired:
        prior = [r for r in group if (r["dispatch_root_id"], r["dispatch_boot_id"]) == retired
                 and r["status"] == "succeeded" and r["reason"] == "verified_answer_persisted"]
        if len(prior) != 1:
            raise AgentConflict("data continuation lacks a settled sibling on the retired root")
    if row["conversation_id"] != conversation["conversation_id"] or row["trace_id"] != params["trace"]:
        raise AgentConflict("data continuation belongs to a different conversation")
    context = dict(owner_principal=params["owner"], workspace_id=params["workspace"],
                   session_id=params["session"], trace_id=params["trace"])
    try:
        Continuations._require_active_conversation(connection, conversation["conversation_id"], context)
    except DataDemandNotFound as exc:
        raise AgentConflict("research continuation access changed") from exc
    if (not Continuations._auto_continue_enabled(connection, params["owner"])
            or Continuations._newer_user_message(connection, row)):
        raise AgentConflict("data continuation is disabled or superseded")
    message = fetch_one(connection, """SELECT message_id,sequence,content FROM product_conversation_messages
        WHERE message_id=:id AND conversation_id=:conversation AND owner_principal=:owner AND role='user'""",
        {"id": row["source_message_id"], "conversation": conversation["conversation_id"], "owner": params["owner"]})
    if (message is None or message["sequence"] != row["source_message_sequence"]
            or _message_sha256(message["content"]) != row["source_message_sha256"]):
        raise AgentConflict("data continuation source changed")
    by_id = {d["demand_id"]: d for d in demands}
    for member in pending:
        _verify_waiting_member(connection, member, by_id.get(member["demand_id"]), params, readiness_store)


def _verify_waiting_member(connection, row, demand, params, readiness_store):
    from .agent_research import AgentConflict
    from .research_data_continuation import ResearchDataContinuationStore as Continuations

    if any(row[key] is not None for key in ("dispatch_boot_id", "dispatch_content_sha256",
                                             "dispatch_root_id", "claimed_at", "bound_at")):
        raise AgentConflict("data continuation was already claimed")
    ingress = fetch_one(connection, """SELECT sequence,status,settlement_json,arguments_sha256
                   FROM agent_acp_tool_ingress_observations
                   WHERE mcp_request_id=:id AND owner_principal=:owner AND workspace_id=:workspace
                     AND session_id=:session AND trace_id=:trace AND root_run_id=:root
                     AND runtime_boot_id=:boot AND actor_principal=:actor AND origin='root' AND depth=0
                     AND tool_name='byq_data_demand_create' FOR SHARE""",
                {**params, "id": row["source_observation_id"], "root": row["source_root_id"],
                 "boot": row["source_boot_id"], "actor": "byq-product-agent-" + params["session"]})
    if (ingress is None or ingress["arguments_sha256"] != row["source_arguments_sha256"]
            or not Continuations._source_root_is_settled(connection, {
                **row, "observation_sequence": ingress["sequence"], "observation_status": ingress["status"],
                "observation_settlement": ingress["settlement_json"]})):
        raise AgentConflict("data continuation source evidence changed")
    if (demand is None or demand["trace_id"] != params["trace"]
            or demand["scope_json"] != row["scope_json"] or demand["requirements_json"] != row["requirements_json"]):
        raise AgentConflict("data continuation demand changed")
    # peek nominates one ready event. Other untouched siblings must be verified
    # under the same locks. Never replace a previously pinned input version.
    untouched = row["reason"] == "awaiting_verified_data" and row["ready_input_sha256"] is None
    if untouched and demand["status"] in {"failed", "partial", "cancelled"}:
        row.update(Continuations._finish(connection, row, "failed", "data_preparation_not_ready"))
        return
    if demand["status"] != "ready":
        raise AgentConflict("data continuation demand is not ready")
    version = Continuations._assess_ready(row, readiness_store, connection=connection,
        series_version=(demand.get("progress_json") or {}).get("series_data_version"))
    # A transient miss rotates a sibling to the back of the peek queue.
    # Recheck it here so a recovered snapshot cannot starve behind the head.
    retry_snapshot = row["reason"] == "awaiting_verified_snapshot"
    if version is None or row["ready_input_sha256"] not in (None, version):
        raise AgentConflict("data continuation readiness changed")
    if untouched or retry_snapshot:
        row.update(Continuations._pin_ready(connection, row, version))
    elif row["reason"] != "verified_data_ready" or row["ready_input_sha256"] != version:
        raise AgentConflict("data continuation has no exact ready receipt")


def authorize_session_replacement(store, session_id, *, owner_principal, workspace_id, trace_id, payload,
                                  readiness_store=None):
    from .agent_research import AgentPersistenceError
    from .db import transaction
    from sqlalchemy.exc import SQLAlchemyError
    guard = getattr(store, "runtime_authority_guard_engine", None)
    if guard is None:
        raise AgentPersistenceError("runtime authority writer gate is unavailable")
    try:
        with transaction(guard) as connection:
            execute(connection, "SET LOCAL lock_timeout = '2s'")
            store._lifecycle_lock(connection, "runtime-authority:agent-writers")
            return _authorize_under_gate(store, session_id, owner_principal=owner_principal,
                workspace_id=workspace_id, trace_id=trace_id, payload=payload, readiness_store=readiness_store)
    except SQLAlchemyError as exc:
        raise AgentPersistenceError("runtime authority writer gate is unavailable") from exc


def _authorize_under_gate(store, session_id, *, owner_principal, workspace_id, trace_id, payload, readiness_store):
    from .agent_research import AgentConflict, AgentUnauthorized, _principal, _trace
    from sqlalchemy.exc import SQLAlchemyError
    value = _validate(payload)
    owner = _principal(owner_principal, field="owner_principal")
    workspace = _trace(workspace_id, field="workspace_id")
    session = _trace(session_id, field="session_id")
    trace = _trace(trace_id, field="trace_id")
    params = dict(owner=owner, workspace=workspace, session=session, trace=trace)
    try:
        # Same gate and lock order as authority rotation. The conversation row
        # serializes against data continuation admission and catalog changes.
        with store._transaction() as connection:
            execute(connection, "SET LOCAL lock_timeout = '2s'")
            store._lifecycle_lock(connection, "runtime-authority:current")
            current = store._current_authority_row(connection, for_update=True)
            if current is None or (current["boot_id"], current["epoch"]) != (value["boot_id"], value["authority_epoch"]):
                raise AgentConflict("current runtime authority changed")
            for boot, epoch in ((value["boot_id"], value["authority_epoch"]),
                                (value["previous_boot_id"], value["previous_authority_epoch"])):
                receipt = fetch_one(connection, """SELECT * FROM agent_runtime_authority_boot_receipts
                    WHERE boot_id=:boot FOR SHARE""", {"boot": boot})
                if (receipt is None or receipt["epoch"] != epoch
                        or not isinstance(receipt["receipt_json"], dict)
                        or receipt["receipt_json"].get("boot_id") != boot
                        or receipt["receipt_json"].get("authority_epoch") != epoch
                        or receipt["receipt_json"].get("status") != "current"
                        or boot == value["boot_id"] and receipt["receipt_json"] != current["receipt_json"]):
                    raise AgentConflict("runtime authority receipt changed")
            store._require_lifecycle_workspace(connection, owner, workspace)
            store._lifecycle_lock(connection, "workspace-reset|" + workspace)
            conversation = fetch_one(connection, """SELECT * FROM product_conversations
                WHERE runtime_session_id=:session FOR UPDATE""", params)
            if (conversation is None or conversation["owner_principal"] != owner
                    or conversation["workspace_id"] != workspace or conversation["trace_id"] != trace
                    or conversation["status"] != "active" or conversation["execution_state"] is not None):
                raise AgentUnauthorized("active non-isolated conversation required")
            if fetch_one(connection, """SELECT 1 FROM agent_session_isolations
                WHERE session_id=:session""", params):
                raise AgentConflict("isolated conversation cannot be replaced")
            if fetch_one(connection, """SELECT 1 FROM agent_runs WHERE owner_principal=:owner
                AND workspace_id=:workspace AND session_id=:session AND trace_id=:trace
                AND (root_run_id IS NULL OR status IN ('active','pending_binding')
                    OR authority_status<>'closed') LIMIT 1""", params):
                raise AgentConflict("unbound or active AgentRun prevents replacement")
            roots = execute(connection, """SELECT * FROM agent_runtime_turns
                WHERE session_id=:session ORDER BY created_at,root_run_id FOR UPDATE""", params)
            if not roots or roots[-1]["root_run_id"] != value["root_run_id"]:
                raise AgentConflict("replacement must refer to the latest business root")
            if len(roots) > 1 and roots[-1]["created_at"] == roots[-2]["created_at"]:
                raise AgentConflict("latest business root is ambiguous")
            if not store._workspace_roots_allow_start(connection, workspace, value["root_run_id"]):
                raise AgentConflict("another business root occupies this workspace")
            evidence = []
            for root in roots:
                root_id = root["root_run_id"]
                store._lifecycle_lock(connection, "root:" + root_id)
                if ((root["owner_principal"], root["workspace_id"], root["trace_id"]) != (owner, workspace, trace)
                        or root["status"] not in {"completed", "failed"}
                        or root["authority_status"] != "closed"
                        or type(root["terminal_sequence"]) is not int or root["terminal_sequence"] < 1
                        or not isinstance(root["terminal_event_sha256"], str)
                        or not _HEX64.fullmatch(root["terminal_event_sha256"])):
                    raise AgentConflict("business root lacks exact closed terminal authority")
                terminal = lifecycle_receipt({"schema_version": "agent-run-lifecycle.v1",
                    "root_run_id": root_id, "sequence": root["terminal_sequence"], "outcome": root["status"]})
                if terminal["event_sha256"] != root["terminal_event_sha256"]:
                    raise AgentConflict("business root terminal digest differs")
                if root_id == value["root_run_id"] and (
                        root["authority_boot_id"] != value["previous_boot_id"]
                        or root["terminal_sequence"] != value["sequence"]
                        or root["terminal_event_sha256"] != value["event_sha256"]):
                    raise AgentConflict("replacement terminal or predecessor boot changed")
                runs = execute(connection, """SELECT * FROM agent_runs WHERE root_run_id=:root
                    ORDER BY run_id FOR UPDATE""", {"root": root_id})
                for run in runs:
                    if ((run["owner_principal"], run["workspace_id"], run["session_id"], run["trace_id"],
                         run["authority_boot_id"]) != (owner, workspace, session, trace, root["authority_boot_id"])
                            or run["status"] not in {"completed", "failed", "cancelled", "interrupted"}
                            or run["authority_status"] != "closed"
                            or root_id == value["root_run_id"] and run["dsh_run_id"] != value["runtime_generation"]):
                        raise AgentConflict("AgentRun is open or differs from the retired binding")
                registrations = execute(connection, """SELECT * FROM agent_runtime_registrations
                    WHERE root_run_id=:root ORDER BY registration_fingerprint FOR UPDATE""", {"root": root_id})
                parent_runs = [run for run in runs if run["parent_run_id"] is None]
                if runs:
                    if len(parent_runs) != 1 or len(registrations) != 1:
                        raise AgentConflict("business root registration is ambiguous")
                    parent = parent_runs[0]
                    expected = registration_fingerprint(owner, workspace, parent["actor_principal"],
                        trace, session, parent["dsh_run_id"], parent["idempotency_key"])
                    if (registrations[0]["registration_fingerprint"] != expected
                            or parent["runtime_registration_fingerprint"] != expected
                            or any(run["dsh_run_id"] != parent["dsh_run_id"]
                                   or run["actor_principal"] != parent["actor_principal"]
                                   or run["parent_run_id"] not in {None, parent["run_id"]} for run in runs)):
                        raise AgentConflict("business generation or registration changed")
                elif registrations:
                    raise AgentConflict("plain root has an orphaned registration")
                native = execute(connection, """SELECT * FROM agent_acp_native_agent_registrations
                    WHERE root_run_id=:root ORDER BY native_agent_session_id FOR UPDATE""", {"root": root_id})
                if any(n["status"] != "bound" or n["runtime_boot_id"] != root["authority_boot_id"]
                       or n["owner_principal"] != owner or n["workspace_id"] != workspace
                       or n["session_id"] != session or n["trace_id"] != trace
                       or root_id == value["root_run_id"] and n["dsh_run_id"] != value["runtime_generation"]
                       for n in native):
                    raise AgentConflict("native registration differs from retired binding")
                if native:
                    from .domain_call_admission import _acp_binding_fields, acp_binding_sha256
                    by_run = {run["run_id"]: run for run in runs}
                    native_roots = [n for n in native if n["origin"] == "root"]
                    if len(native_roots) != 1 or {n["agent_run_id"] for n in native} != set(by_run):
                        raise AgentConflict("native registration graph is incomplete")
                    native_root = native_roots[0]["native_root_session_id"]
                    for n in native:
                        run = by_run[n["agent_run_id"]]
                        identity = {key: n[key] for key in ("root_run_id", "runtime_boot_id",
                            "native_root_session_id", "native_agent_session_id", "native_parent_session_id",
                            "origin", "depth")}
                        scope = dict(owner=owner, workspace=workspace, actor=run["actor_principal"],
                                     session=session, trace=trace, generation=run["dsh_run_id"])
                        receipt = {"schema_version": "byq-acp-agent-bind-receipt.v1", **{
                            key: n[key] for key in ("root_run_id", "runtime_boot_id", "native_agent_session_id",
                                "native_parent_session_id", "agent_run_id", "parent_run_id", "origin", "depth")},
                            "status": "bound", "binding_sha256": acp_binding_sha256(_acp_binding_fields(
                                identity, scope, agent_run_id=n["agent_run_id"], parent_run_id=n["parent_run_id"]))}
                        if (n["native_root_session_id"] != native_root or n["actor_principal"] != run["actor_principal"]
                                or n["dsh_run_id"] != run["dsh_run_id"] or n["parent_run_id"] != run["parent_run_id"]
                                or n["receipt_json"] != receipt
                                or n["origin"] == "root" and (n["native_agent_session_id"] != native_root
                                    or n["native_parent_session_id"] is not None or n["depth"] != 0
                                    or run["parent_run_id"] is not None)
                                or n["origin"] == "subagent" and (n["native_parent_session_id"] != native_root
                                    or n["depth"] != 1 or run["parent_run_id"] != parent_runs[0]["run_id"])):
                            raise AgentConflict("native binding receipt changed")
                ingress = execute(connection, """SELECT * FROM agent_acp_tool_ingress_observations
                    WHERE root_run_id=:root ORDER BY sequence FOR UPDATE""", {"root": root_id})
                from .rejected_preparation_receipt import verified_closed_rejection
                if (any(i["status"] != "settled" or i["settlement_json"] is None for i in ingress)
                        and not verified_closed_rejection(connection, root_id, ingress)):
                    raise AgentConflict("unsettled tool ingress prevents replacement")
                claims = execute(connection, """SELECT * FROM agent_domain_call_claims
                    WHERE root_run_id=:root ORDER BY claim_id FOR UPDATE""", {"root": root_id})
                if any(c["status"] not in {"succeeded", "correctable_failure"} or c["result_json"] is None for c in claims):
                    raise AgentConflict("unresolved domain operation prevents replacement")
                store._require_acp_root_terminal_safe(connection, root_id)
                snapshot = store._acp_terminal_evidence_snapshot(connection, root_id)
                if (snapshot["terminal_unknown_claim_count"] != 0
                        or any(root.get(k) != v for k, v in snapshot.items())):
                    raise AgentConflict("terminal tool evidence changed")
                store._require_judgment_root_result_before_close(connection, root_id, root["status"])
                judgment = fetch_one(connection, """SELECT * FROM research_judgment_acp_roots
                    WHERE root_run_id=:root FOR SHARE""", {"root": root_id})
                if judgment is not None and (judgment["owner_principal"] != owner
                        or judgment["workspace_id"] != workspace or judgment["session_id"] != session
                        or judgment["trace_id"] != trace or judgment["runtime_boot_id"] != root["authority_boot_id"]
                        or judgment["cancel_intent_id"] is not None or judgment["settlement_kind"] == "outcome_unknown"
                        or root_id == value["root_run_id"] and judgment["dsh_run_id"] != value["runtime_generation"]):
                    raise AgentConflict("judgment result or cancellation is unresolved")
                if not runs and (native or ingress or claims or snapshot["terminal_acp_ingress_sequence"] != 0):
                    raise AgentConflict("plain root has unexpected business evidence")
                approvals = execute(connection, """SELECT a.* FROM agent_approvals a
                    JOIN agent_runs r ON r.run_id=a.run_id WHERE r.root_run_id=:root
                    ORDER BY a.approval_id FOR UPDATE OF a""", {"root": root_id})
                if any(a["status"] != "rejected" or a["execution_outcome"] != "not_authorized"
                       or a["continuation_status"] not in {"not_requested", "blocked"} for a in approvals):
                    raise AgentConflict("unresolved approval or continuation prevents replacement")
                evidence.append(dict(root=root, runs=runs, registrations=registrations, native=native, ingress=ingress, claims=claims,
                                     judgment=judgment,
                                     approvals=approvals, terminal=snapshot))
            # Lock the conversation's task rows before reading approval and
            # continuation ledgers. Admission locks the same task/conversation.
            tasks = execute(connection, """SELECT * FROM research_tasks
                WHERE conversation_id=:conversation AND owner_principal=:owner AND workspace_id=:workspace
                ORDER BY task_id FOR UPDATE""", {**params, "conversation": conversation["conversation_id"]})
            for task in tasks:
                ledger = task["continuation_budget"]
                if ledger is not None and (not isinstance(ledger, list) or any(
                        not isinstance(row, dict) or row.get("status") != "settled" for row in ledger)):
                    raise AgentConflict("unsettled task continuation prevents replacement")
            product_approvals = execute(connection, """SELECT a.* FROM product_approval_requests a
                JOIN research_tasks t ON t.task_id=a.task_id
                WHERE t.conversation_id=:conversation AND t.owner_principal=:owner AND t.workspace_id=:workspace
                ORDER BY a.request_id FOR UPDATE OF a""", {**params, "conversation": conversation["conversation_id"]})
            if any(a["status"] != "rejected" and not (
                    a["status"] == "approved" and a["request_type"] != "continuation_consent"
                    and a["domain_artifact_id"] is not None) for a in product_approvals):
                raise AgentConflict("unresolved product approval prevents replacement")
            continuations = execute(connection, """SELECT * FROM research_data_continuations
                WHERE session_id=:session AND owner_principal=:owner AND workspace_id=:workspace
                ORDER BY continuation_id FOR UPDATE""", params)
            demands = execute(connection, """SELECT * FROM data_demands
                WHERE session_id=:session AND owner_principal=:owner AND workspace_id=:workspace
                ORDER BY demand_id FOR UPDATE""", params)
            if any(d["status"] not in {"ready", "partial", "failed", "cancelled"} for d in demands):
                raise AgentConflict("unresolved data preparation prevents replacement")
            _require_idle_data_continuation(connection, continuations, demands, conversation, params,
                                            value, readiness_store)
            # The pre-0141 snapshot did not include the nullable group owner.
            for demand in demands:
                if demand.get("preparation_root") is None:
                    demand.pop("preparation_root", None)
            digest = _digest(dict(conversation_id=conversation["conversation_id"], roots=evidence,
                tasks=tasks, product_approvals=product_approvals, continuations=continuations, demands=demands))
            response = dict(operation_id=value["binding_sha256"], boot_id=value["boot_id"],
                            authority_epoch=value["authority_epoch"])
            previous = fetch_one(connection, """SELECT * FROM agent_session_replacements
                WHERE root_run_id=:root OR operation_id=:operation FOR UPDATE""",
                {"root": value["root_run_id"], "operation": value["binding_sha256"]})
            if previous is not None:
                if ((previous["root_run_id"], previous["operation_id"], previous["owner_principal"],
                     previous["workspace_id"], previous["session_id"], previous["trace_id"]) !=
                    (value["root_run_id"], value["binding_sha256"], owner, workspace, session, trace)
                        or previous["snapshot_sha256"] != digest):
                    raise AgentConflict("replacement retry changed its immutable binding or business evidence")
                saved = previous["request_json"]
                if not isinstance(saved, dict) or set(saved) != _FIELDS:
                    raise AgentConflict("stored replacement binding is invalid")
                if saved == value:
                    if previous["response_json"] != response:
                        raise AgentConflict("stored replacement response changed")
                    return response
                # The old acknowledgement may have been lost across a Runtime
                # restart. Only the current authority can reconfirm the exact
                # original operation after the earlier authority was retired.
                immutable = _FIELDS - {"boot_id", "authority_epoch"}
                old_receipt = fetch_one(connection, """SELECT * FROM agent_runtime_authority_boot_receipts
                    WHERE boot_id=:boot FOR SHARE""", {"boot": saved["boot_id"]})
                if (any(saved[k] != value[k] for k in immutable)
                        or type(saved["authority_epoch"]) is not int
                        or saved["authority_epoch"] >= value["authority_epoch"]
                        or saved["boot_id"] == value["boot_id"] or old_receipt is None
                        or old_receipt["epoch"] != saved["authority_epoch"]
                        or not isinstance(old_receipt["receipt_json"], dict)
                        or old_receipt["receipt_json"].get("boot_id") != saved["boot_id"]
                        or old_receipt["receipt_json"].get("authority_epoch") != saved["authority_epoch"]
                        or previous["response_json"] != {"operation_id": saved["binding_sha256"],
                            "boot_id": saved["boot_id"], "authority_epoch": saved["authority_epoch"]}
                        or not isinstance(previous["history_json"], list)):
                    raise AgentConflict("replacement reconfirmation changed its binding or authority chain")
                history = [*previous["history_json"], {"request": saved, "response": previous["response_json"]}]
                execute(connection, """UPDATE agent_session_replacements
                    SET request_json=:request,response_json=:response,history_json=:history
                    WHERE root_run_id=:root""", {"request": value, "response": response,
                    "history": history, "root": value["root_run_id"]})
                return response
            execute(connection, """INSERT INTO agent_session_replacements
                (root_run_id,operation_id,owner_principal,workspace_id,session_id,trace_id,
                 request_json,snapshot_sha256,response_json)
                VALUES (:root,:operation,:owner,:workspace,:session,:trace,:request,:snapshot,:response)""",
                {**params, "root": value["root_run_id"], "operation": value["binding_sha256"],
                 "request": value, "snapshot": digest, "response": response})
            return response
    except SQLAlchemyError as exc:
        raise AgentConflict("replacement evidence could not be locked or persisted") from exc
