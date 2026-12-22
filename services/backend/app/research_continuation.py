"""BYQ task-scoped continuation ledgers; the v3 producer does not dispatch."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

from .db import execute, fetch_one
from .research_handoff_events import handoff_ready
from .backtest_task import project_backtest_task, task_id_from_signal_job
from packages.contracts.research_executable_action import derive_executable_action
from packages.contracts.continuation_request import (
    PERMISSION_SCHEMA_VERSION,
    RESERVATION_SCHEMA_VERSION,
    RESERVATION_SCHEMA_VERSION_V3,
    continuation_reservation_identity_v3,
    continuation_reservation_v3,
    exceeded_request_limits,
    exceeded_request_limits_v2,
    profile_binding,
    request_limits,
    validate_limits,
    validate_profile_binding,
    validate_reservation_v3,
    validate_request_usage,
    validate_request_usage_v2,
)

logger = logging.getLogger("byq.research.continuation")

# The legacy claim path advances grantless data-ready events only through a
# deterministic zero-token notification. An explicit human grant uses the
# ordinary task-bound reservation path. The v3 producer is separate and does
# not connect to that path. Legacy model reservations remain historical facts.
DATA_READY_EVENT_PREFIX = "ready-v1:"
DATA_READY_MAX_TURNS = 8
# A deliberate task-wide needs_attention block (``block_continuation``) records
# this sentinel. A concrete ``ready-v1:``/other key scopes the block to that one
# event; a NULL key is a legacy pre-scoping row whose event is recovered from
# the settled ledger.
TASK_WIDE_BLOCK_EVENT_KEY = '*'
_V3_LEDGER_ENTRY_SCHEMA_VERSION = 'task-continuation-ledger-entry.v1'
_V3_LEDGER_ENTRY_FIELDS = frozenset({
    'schema_version', 'reservation_id', 'event_key', 'signal_job_id',
    'status', 'created_at', 'reservation',
})
_V3_LEDGER_TRANSITION_FIELDS = frozenset({
    'dispatch_attempts', 'run_id', 'request_usage', 'settlement_sha256',
    'outcome', 'cancel_requested_at',
})
_V3_IDEMPOTENCY_PREFIX = 'task-ready-event:'


def _event_key(event: dict) -> str:
    """Deterministic at-most-once identity for a domain continuation event."""
    digest = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
    if event.get('data_ready'):
        return DATA_READY_EVENT_PREFIX + digest
    if event.get('kind') in {'permission_handoff', 'approval_handoff'}:
        return 'handoff-v1:' + digest
    return digest


def _positive(value: object, name: str, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"invalid {name}")
    return value


def _request_v2(payload: object) -> dict:
    """Validate the closed one-request profile grant payload."""
    from packages.contracts.continuation_request import PROFILE_ID

    required = {"idempotency_key", "confirmed_artifact_ids"}
    optional = {"execution_profile_id", "max_turns", "valid_seconds", "turn_timeout_seconds"}
    if not isinstance(payload, dict) or not required <= payload.keys() or payload.keys() - required - optional:
        raise ValueError("invalid continuation permission fields")
    key = payload["idempotency_key"]
    if not isinstance(key, str) or not key.strip() or len(key) > 128:
        raise ValueError("invalid continuation idempotency key")
    artifacts = payload["confirmed_artifact_ids"]
    if (not isinstance(artifacts, list) or not 1 <= len(artifacts) <= 16
            or any(not isinstance(item, str) or len(item) > 64 for item in artifacts)
            or len(set(artifacts)) != len(artifacts)):
        raise ValueError("explicit artifact confirmation required")
    profile_id = payload.get("execution_profile_id", PROFILE_ID)
    if profile_id != PROFILE_ID:
        raise ValueError("unqualified continuation execution profile")
    max_turns = payload.get("max_turns", 1)
    if type(max_turns) is not int or max_turns != 1:
        raise ValueError("continuation permission supports exactly one request")
    valid_seconds = _positive(payload.get("valid_seconds", 86400), "validity", 86400)
    turn_timeout_seconds = _positive(payload.get("turn_timeout_seconds", valid_seconds), "turn timeout", 86400)
    return {
        "idempotency_key": key,
        "confirmed_artifact_ids": sorted(artifacts),
        "max_turns": 1,
        "valid_seconds": valid_seconds,
        "turn_timeout_seconds": turn_timeout_seconds,
        "execution_profile": validate_profile_binding(profile_binding()),
        "request_limits": validate_limits(request_limits()),
    }


def _is_v2_permission(value: object) -> bool:
    return isinstance(value, dict) and value.get("schema_version") == PERMISSION_SCHEMA_VERSION


def _is_v2_reservation(value: object) -> bool:
    return isinstance(value, dict) and value.get("schema_version") == RESERVATION_SCHEMA_VERSION


def _is_v3_ledger_entry(value: object) -> bool:
    return isinstance(value, dict) and value.get('schema_version') == _V3_LEDGER_ENTRY_SCHEMA_VERSION


def _validate_v3_ledger_entry(value: object) -> dict:
    """Validate the closed Backend storage envelope without widening the carrier."""
    if (not _is_v3_ledger_entry(value) or not _V3_LEDGER_ENTRY_FIELDS <= set(value)
            or set(value) - _V3_LEDGER_ENTRY_FIELDS - _V3_LEDGER_TRANSITION_FIELDS):
        raise ValueError('continuation ledger entry v3 is invalid')
    reservation = validate_reservation_v3(value.get('reservation'))
    if reservation.get('schema_version') != RESERVATION_SCHEMA_VERSION_V3:
        raise ValueError('continuation ledger carrier version is invalid')
    idempotency_key = reservation.get('idempotency_key')
    if not isinstance(idempotency_key, str) or not idempotency_key.startswith(_V3_IDEMPOTENCY_PREFIX):
        raise ValueError('continuation ledger idempotency identity is invalid')
    digest = idempotency_key.removeprefix(_V3_IDEMPOTENCY_PREFIX)
    if (re.fullmatch(r'[0-9a-f]{64}', digest) is None
            or value.get('reservation_id') != 'continuation_' + digest[:32]
            or value.get('event_key') != DATA_READY_EVENT_PREFIX + digest
            or value.get('signal_job_id') != reservation.get('signal_job_id')
            or value.get('event_key') != reservation.get('event_key')):
        raise ValueError('continuation ledger identity or status is invalid')
    status = value.get('status')
    if status not in {'reserved', 'outcome_unknown', 'accepted', 'settled', 'rejected', 'cancelled'}:
        raise ValueError('continuation ledger status is invalid')
    attempts = value.get('dispatch_attempts', 0)
    if type(attempts) is not int or attempts not in {0, 1}:
        raise ValueError('continuation dispatch count is invalid')
    run_id = value.get('run_id')
    usage = value.get('request_usage')
    settlement = value.get('settlement_sha256')
    outcome = value.get('outcome')
    if run_id is not None and (not isinstance(run_id, str) or re.fullmatch(r'[0-9a-f]{32}', run_id) is None):
        raise ValueError('continuation runtime identity is invalid')
    if settlement is not None and (not isinstance(settlement, str) or re.fullmatch(r'[0-9a-f]{64}', settlement) is None):
        raise ValueError('continuation settlement identity is invalid')
    if outcome not in {None, 'completed', 'needs_attention'}:
        raise ValueError('continuation outcome is invalid')
    if status == 'reserved':
        if attempts != 0 or any(item is not None for item in (run_id, usage, settlement, outcome)):
            raise ValueError('reserved continuation has transition facts')
    elif status == 'outcome_unknown':
        if attempts != 1 or any(item is not None for item in (run_id, usage, settlement, outcome)):
            raise ValueError('unknown continuation has conflicting transition facts')
    elif status == 'accepted':
        if attempts != 1 or run_id is None or any(item is not None for item in (usage, settlement, outcome)):
            raise ValueError('accepted continuation facts are invalid')
    elif status == 'settled':
        if attempts != 1 or run_id is None or usage is None or settlement is None or outcome is None:
            raise ValueError('settled continuation facts are incomplete')
        value = {**value, 'request_usage': validate_request_usage_v2(usage)}
    elif status == 'rejected':
        if attempts != 1 or any(item is not None for item in (run_id, usage, settlement, outcome)):
            raise ValueError('rejected continuation facts are invalid')
    elif status == 'cancelled':
        if attempts != 0 or any(item is not None for item in (run_id, usage, settlement, outcome)):
            raise ValueError('cancelled continuation facts are invalid')
    cancel_requested_at = value.get('cancel_requested_at')
    if cancel_requested_at is not None:
        if not isinstance(cancel_requested_at, str):
            raise ValueError('continuation cancellation time is invalid')
        try:
            cancelled = datetime.fromisoformat(cancel_requested_at)
        except ValueError as exc:
            raise ValueError('continuation cancellation time is invalid') from exc
        if cancelled.tzinfo is None:
            raise ValueError('continuation cancellation time is invalid')
    created_at = value.get('created_at')
    if not isinstance(created_at, str):
        raise ValueError('continuation ledger timestamp is invalid')
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError as exc:
        raise ValueError('continuation ledger timestamp is invalid') from exc
    if created.tzinfo is None:
        raise ValueError('continuation ledger timestamp is invalid')
    return {**value, 'reservation': reservation}


def _approved_execution_artifact(connection, *, owner: str, workspace: str, task_id: str,
                                 strategy_version_artifact_id: object) -> str | None:
    """Backend-authoritative execution approval for a strategy version."""

    if not isinstance(strategy_version_artifact_id, str):
        return None
    row = fetch_one(connection, """SELECT artifact_id FROM artifacts
        WHERE task_id=:task AND owner_principal=:owner AND workspace_id=:workspace
          AND kind='strategy_approval' AND status='validated'
          AND content->>'strategy_version_artifact_id'=:strategy
          AND content->>'decision'='approved'
          AND content->>'execution_authorized'='true'
        ORDER BY created_at, artifact_id LIMIT 1""",
        {'task': task_id, 'owner': owner, 'workspace': workspace, 'strategy': strategy_version_artifact_id})
    return row['artifact_id'] if row is not None else None


def _backtest_job_for_snapshot(connection, *, owner: str, signal_snapshot_artifact_id: object) -> dict | None:
    if not isinstance(signal_snapshot_artifact_id, str):
        return None
    row = fetch_one(connection, """SELECT job_id, name, status, attempts, max_attempts,
            summary_json, error_code, error_message, result_artifact_id FROM backtest_jobs
        WHERE owner_principal=:owner AND request_json->>'signal_snapshot_artifact_id'=:snapshot
        ORDER BY created_at DESC, job_id DESC LIMIT 1""",
        {'owner': owner, 'snapshot': signal_snapshot_artifact_id})
    if row is None:
        return None
    return {'job_id': row['job_id'], 'name': row['name'], 'status': row['status'],
            'attempts': row['attempts'], 'max_attempts': row['max_attempts'],
            'summary': row['summary_json'], 'error_code': row['error_code'],
            'error_message': row['error_message'], 'result_artifact_id': row['result_artifact_id']}


def _data_ready_executable(connection, task: dict, job: dict) -> dict:
    """Backend-derived exact next action for a completed signal job.

    Reuses the authoritative ``project_backtest_task`` projection (ADR-0044) so
    the model never rebuilds create parameters or guesses the task identity.
    """

    approval_id = _approved_execution_artifact(connection, owner=task['owner_principal'],
        workspace=task['workspace_id'], task_id=task['task_id'],
        strategy_version_artifact_id=job.get('strategy_version_artifact_id'))
    readiness = job.get('readiness_json')
    signal_projection = {
        'job_id': job.get('job_id'), 'status': 'completed',
        'attempt_count': job.get('attempt_count'),
        'result_artifact_id': job.get('result_artifact_id'),
        'error_code': job.get('error_code'), 'error_detail': job.get('error_detail'),
    }
    projection = project_backtest_task(
        research_task_id=task['task_id'],
        strategy_version_artifact_id=str(job.get('strategy_version_artifact_id')),
        approval_artifact_id=approval_id,
        stock_pool_snapshot_id=str(job.get('stock_pool_snapshot_id')),
        readiness=readiness if isinstance(readiness, dict) else None,
        signal_job=signal_projection,
        backtest_job=_backtest_job_for_snapshot(connection, owner=task['owner_principal'],
            signal_snapshot_artifact_id=job.get('result_artifact_id')),
    )
    return derive_executable_action(projection)


def _deterministic_progress(task: dict, executable: dict) -> dict:
    """Structured ResearchTask progress advanced without a model turn."""

    existing = task.get('progress') if isinstance(task.get('progress'), dict) else {}
    linked = existing.get('linked_objects') if isinstance(existing.get('linked_objects'), list) else []
    stage = {'execute': 'backtest', 'wait': 'data_preparation',
             'review_result': 'comparison', 'review_failure': 'blocked',
             'create': 'strategy', 'resolve_blockers': 'blocked'}.get(
        executable.get('next_action'), 'backtest')
    blocked_reason = None
    if stage == 'blocked':
        blocked_reason = 'backtest_action_requires_review'
    return {
        'schema_version': 'research-progress.v1',
        'stage': stage,
        'next_action': executable.get('next_action'),
        'blocked_reason': blocked_reason,
        'linked_objects': linked,
        'completion_evidence': existing.get('completion_evidence')
            if isinstance(existing.get('completion_evidence'), list) else [],
    }


def _needs_attention_progress(task: dict, event_key: str) -> dict:
    """Structured ResearchTask progress for a budget/guard needs_attention stop."""

    existing = task.get('progress') if isinstance(task.get('progress'), dict) else {}
    linked = existing.get('linked_objects') if isinstance(existing.get('linked_objects'), list) else []
    evidence = existing.get('completion_evidence') if isinstance(existing.get('completion_evidence'), list) else []
    reason = 'continuation_needs_attention:' + str(event_key)[:96]
    return {
        'schema_version': 'research-progress.v1',
        'stage': 'blocked',
        'next_action': 'needs_attention',
        'blocked_reason': reason[:160],
        'linked_objects': linked,
        'completion_evidence': evidence,
    }


def _notification_receipt(event_key: str, executable: dict, now) -> dict:
    """Durable at-most-once notification marker; it never reserves a model turn."""

    encoded = json.dumps(executable, sort_keys=True, separators=(',', ':')).encode()
    return {
        'reservation_id': 'notification_' + uuid.uuid4().hex,
        'grant_kind': 'data_ready_notification', 'grant_version': None,
        'event_key': event_key, 'input_sha256': hashlib.sha256(encoded).hexdigest(),
        'token_limit': 0, 'status': 'settled', 'run_id': None, 'charged_tokens': 0,
        'settlement_sha256': hashlib.sha256(('notified:' + event_key).encode()).hexdigest(),
        'created_at': now.isoformat(), 'instruction': None, 'outcome': 'notified',
        'executable': executable,
    }


def _v3_receipt_projection(entry: dict) -> dict:
    """Return the closed wire receipt, not the internal ledger envelope."""
    carrier = entry['reservation']
    result = {
        'reservation_id': entry['reservation_id'],
        'idempotency_key': carrier['idempotency_key'],
        'status': entry['status'],
    }
    for field in ('run_id', 'request_usage', 'settlement_sha256', 'outcome'):
        if field in entry:
            result[field] = entry[field]
    return result


def _v3_instruction(carrier: dict) -> str:
    backtest_task_id = task_id_from_signal_job(carrier['signal_job_id'])
    return (
        'Continue the original research task using only the exact read-only Product tools. '
        'Read the original ResearchTask with byq_research_get, then read the exact derived '
        'BacktestTask with byq_backtest_task_get. Do not create or update domain objects, '
        'request approval, execute jobs, delegate, browse the web, or access another task. '
        'Summarize only facts returned by those reads. Exact ResearchTask ID: '
        + carrier['task_id'] + '. Exact BacktestTask ID: ' + backtest_task_id
        + '. Exact SignalJob ID: ' + carrier['signal_job_id']
        + '. Exact validated SignalSnapshot ID: ' + carrier['result_artifact_id']
        + '. Reservation facts: '
        + json.dumps(carrier, sort_keys=True, separators=(',', ':'))
    )


class _ContinuationLimitReached(ValueError):
    """Only this task's new events are ineligible at the current revision."""


class ResearchContinuationMixin:
    """Stored on the original task row, serialized with task transitions.

    One immutable grant per task; enforcement must qualify before dispatch.
    Grants cannot be renewed or replenished, including after unknown outcomes.
    """

    @staticmethod
    def _continuation_task(connection, task_id: str, context: dict, *, human: bool):
        owner, workspace = context.get("owner_principal"), context.get("workspace_id")
        if not owner or not workspace or (human and context.get("actor_principal") != owner):
            raise ValueError("continuation requires its authenticated human owner")
        identity = fetch_one(connection, """SELECT u.user_id FROM users u
            JOIN workspaces w ON w.owner_user_id = u.user_id
            JOIN workspace_memberships m ON m.workspace_id = w.workspace_id AND m.user_id = u.user_id
            WHERE u.username = :owner AND w.workspace_id = :workspace
              AND u.status = 'active' AND w.status = 'active' AND m.status = 'active' AND m.role = 'owner'
            FOR SHARE OF u, w, m""", {"owner": owner, "workspace": workspace})
        if identity is None:
            raise ValueError("continuation owner is unavailable")
        # Lock conversation before task, matching research task creation.
        conversation = fetch_one(connection, """SELECT c.* FROM product_conversations c
            JOIN research_tasks t ON t.conversation_id = c.conversation_id
            WHERE t.task_id = :task AND t.owner_principal = :owner AND t.workspace_id = :workspace
              AND c.owner_principal = :owner AND c.workspace_id = :workspace
            FOR SHARE OF c""", {"task": task_id, "owner": owner, "workspace": workspace})
        if conversation is None:
            raise ValueError("continuation requires the original bound conversation")
        task = fetch_one(connection, """SELECT * FROM research_tasks WHERE task_id = :task
            AND owner_principal = :owner AND workspace_id = :workspace FOR UPDATE""",
            {"task": task_id, "owner": owner, "workspace": workspace})
        if task is None or task["conversation_id"] != conversation["conversation_id"]:
            raise ValueError("continuation task binding changed")
        return task, conversation

    @staticmethod
    def _continuation_permission_revoked(task: dict) -> bool:
        permission = task.get('continuation_permission')
        if permission is None:
            return False
        if not isinstance(permission, dict) or 'revoked_at' not in permission:
            raise ValueError('legacy continuation permission is ambiguous')
        return permission.get('revoked_at') is not None

    @staticmethod
    def _continuation_revocation_timestamp(task: dict) -> str | None:
        """Return only an existing, valid revocation time; never invent history."""
        if not ResearchContinuationMixin._continuation_permission_revoked(task):
            return None
        value = task['continuation_permission'].get('revoked_at')
        try:
            parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
        except ValueError:
            parsed = None
        if parsed is None or parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc).isoformat()

    @staticmethod
    def _cancel_v3_ledger_entry(entry: dict, requested_at: str) -> dict:
        entry = _validate_v3_ledger_entry(entry)
        if entry['status'] == 'reserved':
            if entry.get('dispatch_attempts', 0) != 0:
                raise ValueError('reserved v3 continuation has an invalid dispatch count')
            entry['status'] = 'cancelled'
            entry['cancel_requested_at'] = entry.get('cancel_requested_at') or requested_at
        elif entry['status'] in {'outcome_unknown', 'accepted'}:
            entry['cancel_requested_at'] = entry.get('cancel_requested_at') or requested_at
        return _validate_v3_ledger_entry(entry)

    @staticmethod
    def _fence_revoked_v3_rows(task: dict, conversation: dict, requested_at: str) -> tuple[list, bool]:
        """Fence only valid v3 rows bound to this exact task; preserve damaged rows."""
        raw_rows = task.get('continuation_budget')
        if not isinstance(raw_rows, list):
            return raw_rows, False
        rows = list(raw_rows)
        changed = False
        expected_scope = (task['owner_principal'], task['workspace_id'],
            conversation['conversation_id'], task['task_id'])
        for index, stored in enumerate(raw_rows):
            if not _is_v3_ledger_entry(stored):
                continue
            try:
                entry = _validate_v3_ledger_entry(stored)
                carrier = entry['reservation']
                scope = (carrier.get('owner_principal'), carrier.get('workspace_id'),
                    carrier.get('conversation_id'), carrier.get('task_id'))
                if scope != expected_scope:
                    continue
                updated = ResearchContinuationMixin._cancel_v3_ledger_entry(
                    entry, requested_at)
            except (KeyError, TypeError, ValueError):
                continue
            if updated != stored:
                rows[index] = updated
                changed = True
        return rows, changed

    @staticmethod
    def _permission_blocked_reason(task, conversation):
        ledger = task.get("continuation_permission")
        if ledger is None:
            return 'permission_missing'
        if _is_v2_permission(ledger):
            try:
                validate_profile_binding(ledger.get('execution_profile'))
                validate_limits(ledger.get('request_limits'))
            except ValueError:
                return 'continuation_permission_invalid'
            if ledger.get('schema_version') != PERMISSION_SCHEMA_VERSION or ledger.get('max_turns') != 1:
                return 'continuation_permission_invalid'
        if ledger['revoked_at'] is not None:
            return 'permission_revoked'
        if task['status'] in {'completed', 'cancelled', 'failed'}:
            return 'task_terminal'
        if conversation['status'] != 'active':
            return 'conversation_inactive'
        if datetime.fromisoformat(ledger['expires_at']) <= datetime.now(timezone.utc):
            return 'permission_expired'
        return None

    @staticmethod
    def _data_ready_blocked_reason(task, conversation):
        """Data-ready turns are bounded by task/conversation lifecycle only.

        They never authorize a domain action; every next action still needs its
        own approval, and the reservation carries no inferred user token grant.
        """
        if task['status'] in {'completed', 'cancelled', 'failed'}:
            return 'task_terminal'
        if conversation['status'] != 'active':
            return 'conversation_inactive'
        return None

    @staticmethod
    def _assert_v3_job_origin(connection, task, conversation, job):
        """Validate the exact human or historically authorized Agent Job origin."""
        from .signal_producer import _assert_submission_origin_binding, _submission_origin

        raw_origin = job.get('submission_origin')
        origin = _submission_origin(raw_origin, owner=task['owner_principal'],
            task=task['task_id'], workspace=task['workspace_id'], allow_authorized_agent=True)
        if origin is None or origin != raw_origin:
            raise ValueError('SignalJob origin is unknown or outside the exact Product scope')
        _assert_submission_origin_binding(connection, origin)

        if origin['kind'] == 'authenticated_human':
            expected = {
                'schema_version': 'signal-job-submission-origin.v1',
                'kind': 'authenticated_human',
                'user_id': str(job.get('owner_user_id') or ''),
                'owner_principal': task['owner_principal'],
                'workspace_id': task['workspace_id'],
                'task_id': task['task_id'],
                'conversation_id': conversation['conversation_id'],
            }
            if not expected['user_id'] or origin != expected:
                raise ValueError('SignalJob origin is unknown or outside the exact human Product scope')
            return

        ResearchContinuationMixin._assert_v3_authorized_agent_origin(
            connection, task, conversation, job, origin)

    @staticmethod
    def _assert_v3_authorized_agent_origin(connection, task, conversation, job, origin):
        """Recheck frozen admission, root, native binding, ingress, and Job facts."""
        from .agent_research import AgentConflict
        from .domain_call_admission import DomainCallEvidenceMixin, _acp_binding_fields, acp_binding_sha256

        if (origin['conversation_id'] != conversation['conversation_id']
                or origin['session_id'] != conversation.get('runtime_session_id')
                or origin['trace_id'] != conversation.get('trace_id')
                or job.get('trace_id') != origin['trace_id']
                or job.get('idempotency_key') != origin['idempotency_key']):
            raise ValueError('authorized Agent origin does not match the exact Product conversation and Job')

        # Hash preimages are not persisted: request fields cross JSONB storage
        # and the original submitted command is discarded. Check digest shape
        # only, then validate the exact linked business facts below.
        for field in ('request_hash', 'submission_hash'):
            if not isinstance(job.get(field), str) or re.fullmatch(r'[0-9a-f]{64}', job[field]) is None:
                raise ValueError(f'authorized Agent Job {field} is unavailable or malformed')

        root = fetch_one(connection, '''SELECT root_run_id, owner_principal, workspace_id,
                session_id, trace_id, authority_boot_id, status, authority_status,
                terminal_sequence, terminal_event_sha256, terminal_acp_ingress_sequence,
                terminal_acp_ingress_sha256, terminal_unknown_claim_count,
                terminal_unknown_claims_sha256
            FROM agent_runtime_turns WHERE root_run_id=:root''', {'root': origin['root_run_id']})
        if (root is None
                or (root['root_run_id'], root['owner_principal'], root['workspace_id'],
                    root['session_id'], root['trace_id'], root['authority_boot_id']) != (
                    origin['root_run_id'], origin['owner_principal'], origin['workspace_id'],
                    origin['session_id'], origin['trace_id'], origin['runtime_boot_id'])
                or root['status'] != 'completed' or root['authority_status'] != 'closed'
                or type(root['terminal_sequence']) is not int or root['terminal_sequence'] < 1
                or not isinstance(root['terminal_event_sha256'], str)
                or re.fullmatch(r'[0-9a-f]{64}', root['terminal_event_sha256']) is None
                or type(root['terminal_acp_ingress_sequence']) is not int
                or root['terminal_acp_ingress_sequence'] < 0
                or not isinstance(root['terminal_acp_ingress_sha256'], str)
                or re.fullmatch(r'[0-9a-f]{64}', root['terminal_acp_ingress_sha256']) is None
                or type(root['terminal_unknown_claim_count']) is not int
                or root['terminal_unknown_claim_count'] != 0
                or not isinstance(root['terminal_unknown_claims_sha256'], str)
                or re.fullmatch(r'[0-9a-f]{64}', root['terminal_unknown_claims_sha256']) is None):
            raise ValueError('authorized Agent source root is not the exact normally completed root')

        closure = DomainCallEvidenceMixin()
        try:
            closure._require_acp_root_terminal_safe(connection, origin['root_run_id'])
            current_evidence = closure._acp_terminal_evidence_snapshot(connection, origin['root_run_id'])
        except AgentConflict as error:
            raise ValueError('authorized Agent source root still has unresolved ACP liabilities') from error
        frozen_evidence = {
            'terminal_acp_ingress_sequence': root['terminal_acp_ingress_sequence'],
            'terminal_acp_ingress_sha256': root['terminal_acp_ingress_sha256'],
            'terminal_unknown_claim_count': root['terminal_unknown_claim_count'],
            'terminal_unknown_claims_sha256': root['terminal_unknown_claims_sha256'],
        }
        if current_evidence != frozen_evidence:
            raise ValueError('authorized Agent source root terminal evidence changed')

        scope = {
            'owner': origin['owner_principal'], 'workspace': origin['workspace_id'],
            'actor': origin['actor_principal'], 'session': origin['session_id'],
            'trace': origin['trace_id'], 'generation': origin['dsh_run_id'],
        }

        def bound_run(native_agent_session_id, native_parent_session_id, origin_kind, depth,
                      expected_run_id, expected_parent_run_id):
            identity = {
                'root_run_id': origin['root_run_id'],
                'runtime_boot_id': origin['runtime_boot_id'],
                'native_root_session_id': origin['native_root_session_id'],
                'native_agent_session_id': native_agent_session_id,
                'native_parent_session_id': native_parent_session_id,
                'origin': origin_kind, 'depth': depth,
            }
            registration = fetch_one(connection, '''SELECT * FROM agent_acp_native_agent_registrations
                WHERE root_run_id=:root AND native_agent_session_id=:native''',
                {'root': origin['root_run_id'], 'native': native_agent_session_id})
            expected_registration = {
                'root_run_id': origin['root_run_id'],
                'native_agent_session_id': native_agent_session_id,
                'native_root_session_id': origin['native_root_session_id'],
                'native_parent_session_id': native_parent_session_id,
                'owner_principal': origin['owner_principal'],
                'workspace_id': origin['workspace_id'],
                'actor_principal': origin['actor_principal'],
                'session_id': origin['session_id'], 'trace_id': origin['trace_id'],
                'dsh_run_id': origin['dsh_run_id'], 'runtime_boot_id': origin['runtime_boot_id'],
                'origin': origin_kind, 'depth': depth, 'agent_run_id': expected_run_id,
                'parent_run_id': expected_parent_run_id, 'status': 'bound',
            }
            if registration is None or any(registration.get(key) != value
                    for key, value in expected_registration.items()):
                raise ValueError('authorized Agent native registration does not match its exact AgentRun')
            binding_fields = _acp_binding_fields(identity, scope,
                agent_run_id=expected_run_id, parent_run_id=expected_parent_run_id)
            expected_receipt = {
                'schema_version': 'byq-acp-agent-bind-receipt.v1',
                'root_run_id': origin['root_run_id'],
                'runtime_boot_id': origin['runtime_boot_id'],
                'native_agent_session_id': native_agent_session_id,
                'native_parent_session_id': native_parent_session_id,
                'agent_run_id': expected_run_id, 'parent_run_id': expected_parent_run_id,
                'origin': origin_kind, 'depth': depth, 'status': 'bound',
                'binding_sha256': acp_binding_sha256(binding_fields),
            }
            if registration.get('receipt_json') != expected_receipt:
                raise ValueError('authorized Agent native bind receipt does not match its exact registration')
            run = fetch_one(connection, 'SELECT * FROM agent_runs WHERE run_id=:run',
                {'run': expected_run_id})
            expected_run = {
                'run_id': expected_run_id, 'root_run_id': origin['root_run_id'],
                'parent_run_id': expected_parent_run_id,
                'owner_principal': origin['owner_principal'],
                'workspace_id': origin['workspace_id'], 'actor_principal': origin['actor_principal'],
                'session_id': origin['session_id'], 'trace_id': origin['trace_id'],
                'dsh_run_id': origin['dsh_run_id'], 'authority_boot_id': origin['runtime_boot_id'],
                'authority_status': 'closed',
            }
            if expected_run_id == origin['agent_run_id']:
                expected_run['role_id'] = origin['role_id']
            if run is None or any(run.get(key) != value for key, value in expected_run.items()):
                raise ValueError('authorized Agent origin does not match its historically closed AgentRun')
            return run

        if origin['origin'] == 'root':
            if (origin['depth'] != 0 or origin['native_agent_session_id'] != origin['native_root_session_id']
                    or origin['native_parent_session_id'] is not None):
                raise ValueError('authorized Agent root origin has invalid native lineage')
            bound_run(origin['native_agent_session_id'], None, 'root', 0,
                origin['agent_run_id'], None)
        else:
            if (origin['depth'] != 1 or origin['native_parent_session_id'] != origin['native_root_session_id']):
                raise ValueError('authorized Agent child origin has invalid native lineage')
            # The child binding carries the Backend parent AgentRun ID. Resolve
            # it from the already verified root native registration.
            root_registration = fetch_one(connection, '''SELECT agent_run_id FROM agent_acp_native_agent_registrations
                WHERE root_run_id=:root AND native_agent_session_id=:native''',
                {'root': origin['root_run_id'], 'native': origin['native_root_session_id']})
            if root_registration is None:
                raise ValueError('authorized Agent child lacks its exact native root registration')
            bound_run(origin['native_root_session_id'], None, 'root', 0,
                root_registration['agent_run_id'], None)
            bound_run(origin['native_agent_session_id'], origin['native_parent_session_id'],
                'subagent', 1, origin['agent_run_id'], root_registration['agent_run_id'])

        ingress = fetch_one(connection, '''SELECT * FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:request''', {'request': origin['mcp_request_id']})
        expected_ingress = {
            'mcp_request_id': origin['mcp_request_id'],
            'owner_principal': origin['owner_principal'], 'workspace_id': origin['workspace_id'],
            'actor_principal': origin['actor_principal'], 'session_id': origin['session_id'],
            'trace_id': origin['trace_id'], 'dsh_run_id': origin['dsh_run_id'],
            'runtime_boot_id': origin['runtime_boot_id'], 'root_run_id': origin['root_run_id'],
            'native_root_session_id': origin['native_root_session_id'],
            'native_agent_session_id': origin['native_agent_session_id'],
            'native_parent_session_id': origin['native_parent_session_id'],
            'origin': origin['origin'], 'depth': origin['depth'],
            'agent_run_id': origin['agent_run_id'], 'tool_name': origin['action'],
            'arguments_sha256': origin['arguments_sha256'],
        }
        if ingress is None or any(ingress.get(key) != value for key, value in expected_ingress.items()):
            raise ValueError('authorized Agent origin does not match the exact persisted tool ingress')
        if ingress.get('status') != 'settled' or ingress.get('settled_at') is None:
            raise ValueError('authorized Agent source ingress is not known settled')
        event = {
            'sequence': ingress['sequence'], 'owner_principal': origin['owner_principal'],
            'workspace_id': origin['workspace_id'], 'actor_principal': origin['actor_principal'],
            'session_id': origin['session_id'], 'trace_id': origin['trace_id'],
            'dsh_run_id': origin['dsh_run_id'], 'agent_run_id': origin['agent_run_id'],
            'root_run_id': origin['root_run_id'], 'runtime_boot_id': origin['runtime_boot_id'],
            'native_root_session_id': origin['native_root_session_id'],
            'native_agent_session_id': origin['native_agent_session_id'],
            'native_parent_session_id': origin['native_parent_session_id'],
            'origin': origin['origin'], 'depth': origin['depth'], 'tool_name': origin['action'],
            'arguments_sha256': origin['arguments_sha256'],
        }
        event_sha256 = acp_binding_sha256(event)
        expected_receipt = {
            'schema_version': 'byq-acp-tool-ingress-receipt.v1',
            'mcp_request_id': origin['mcp_request_id'], 'root_run_id': origin['root_run_id'],
            'runtime_boot_id': origin['runtime_boot_id'],
            'native_root_session_id': origin['native_root_session_id'],
            'native_agent_session_id': origin['native_agent_session_id'],
            'native_parent_session_id': origin['native_parent_session_id'],
            'origin': origin['origin'], 'depth': origin['depth'], 'tool_name': origin['action'],
            'agent_run_id': origin['agent_run_id'], 'sequence': ingress['sequence'],
            'event_sha256': event_sha256,
        }
        if (event_sha256 != origin['event_sha256'] or ingress.get('event_sha256') != event_sha256
                or ingress.get('receipt_json') != expected_receipt):
            raise ValueError('authorized Agent ingress event or receipt digest changed')

        settlement_payload = {
            'mcp_request_id': origin['mcp_request_id'], 'root_run_id': origin['root_run_id'],
            'runtime_boot_id': origin['runtime_boot_id'],
            'native_agent_session_id': origin['native_agent_session_id'],
            'tool_name': origin['action'], 'sequence': ingress['sequence'],
            'event_sha256': event_sha256, 'outcome': 'settled',
        }
        settlement_sha256 = acp_binding_sha256(settlement_payload)
        expected_settlement = {
            'schema_version': 'byq-acp-tool-ingress-settle-receipt.v1',
            **settlement_payload, 'settlement_sha256': settlement_sha256,
        }
        if ingress.get('settlement_json') != expected_settlement:
            raise ValueError('authorized Agent ingress settlement is not the exact settled transport receipt')

    @staticmethod
    def _assert_v3_source_binding(connection, task, conversation, job, carrier):
        """Recheck the exact human-or-Agent Job and validated snapshot behind a carrier."""
        ResearchContinuationMixin._assert_v3_job_origin(connection, task, conversation, job)
        if (job.get('job_id') != carrier.get('signal_job_id')
                or job.get('task_id') != task.get('task_id')
                or job.get('owner_principal') != task.get('owner_principal')
                or job.get('workspace_id') != task.get('workspace_id')
                or job.get('status') != 'completed'
                or job.get('result_artifact_id') != carrier.get('result_artifact_id')):
            raise ValueError('exact SignalJob result changed after reservation')
        artifact = fetch_one(connection, '''SELECT artifact_id, content_sha256, kind, status
            FROM artifacts WHERE artifact_id=:artifact AND task_id=:task AND owner_principal=:owner
              AND workspace_id=:workspace FOR SHARE''',
            {'artifact': carrier['result_artifact_id'], 'task': task['task_id'],
             'owner': task['owner_principal'], 'workspace': task['workspace_id']})
        if artifact is None or artifact['kind'] != 'signal_snapshot' or artifact['status'] != 'validated':
            raise ValueError('exact SignalSnapshot is no longer validated')
        profile = carrier['execution_profile']
        current = continuation_reservation_v3(
            owner_principal=task['owner_principal'], workspace_id=task['workspace_id'],
            conversation_id=conversation['conversation_id'], task_id=task['task_id'],
            event_key=carrier['event_key'], signal_job_id=job['job_id'],
            result_artifact_id=artifact['artifact_id'],
            result_artifact_content_sha256=artifact['content_sha256'],
            options=profile['options'], options_revision=profile['options_revision'],
            provider=profile['provider'], model=profile['model'])
        if current != carrier:
            raise ValueError('exact SignalJob source facts changed after reservation')

    @staticmethod
    def _recheck_v3_source_binding(connection, task, conversation, carrier):
        """Lock and revalidate the immutable source facts for a v3 receipt."""
        job = fetch_one(connection, '''SELECT j.job_id, j.task_id, j.owner_principal, j.workspace_id,
                j.status, j.result_artifact_id, j.submission_origin, u.user_id AS owner_user_id,
                j.trace_id, j.request_hash, j.submission_hash, j.idempotency_key
            FROM signal_producer_jobs j JOIN users u ON u.username=j.owner_principal
            WHERE j.job_id=:job AND j.task_id=:task AND j.owner_principal=:owner
              AND j.workspace_id=:workspace FOR SHARE OF j, u''',
            {'job': carrier['signal_job_id'], 'task': task['task_id'],
             'owner': task['owner_principal'], 'workspace': task['workspace_id']})
        if job is None:
            raise ValueError('exact SignalJob source facts are unavailable for receipt')
        ResearchContinuationMixin._assert_v3_source_binding(
            connection, task, conversation, job, carrier)

    @staticmethod
    def _assert_v3_runtime_settlement(connection, *, conversation, row, usage,
                                      outcome, settlement_sha256):
        """Accept settlement only for the exact durably closed Runtime root."""
        from .agent_research import AgentConflict
        from .domain_call_admission import DomainCallEvidenceMixin

        carrier = row['reservation']
        run_id = row.get('run_id')
        if not isinstance(run_id, str) or re.fullmatch(r'[0-9a-f]{32}', run_id) is None:
            raise ValueError('v3 settlement lacks its exact accepted Runtime root')

        runtime_receipt = {
            'reservation_id': row['reservation_id'],
            'idempotency_key': carrier['idempotency_key'],
            'status': 'settled',
            'run_id': run_id,
            'outcome': outcome,
            'request_usage': usage,
        }
        expected_sha256 = hashlib.sha256(json.dumps(
            runtime_receipt, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if settlement_sha256 != expected_sha256:
            raise ValueError('v3 settlement digest does not match the exact Runtime receipt')

        root = fetch_one(connection, '''SELECT root_run_id, owner_principal, workspace_id,
                session_id, trace_id, status, authority_status, terminal_sequence,
                terminal_event_sha256, terminal_acp_ingress_sequence,
                terminal_acp_ingress_sha256, terminal_unknown_claim_count,
                terminal_unknown_claims_sha256
            FROM agent_runtime_turns WHERE root_run_id=:root''', {'root': run_id})
        if (root is None
                or (root['root_run_id'], root['owner_principal'], root['workspace_id'],
                    root['session_id'], root['trace_id']) != (
                    run_id, carrier['owner_principal'], carrier['workspace_id'],
                    conversation['runtime_session_id'], conversation['trace_id'])
                or root['authority_status'] != 'closed'
                or root['status'] not in {'completed', 'failed', 'cancelled', 'interrupted'}
                or (outcome == 'completed' and root['status'] != 'completed')
                or type(root['terminal_sequence']) is not int or root['terminal_sequence'] < 1
                or not isinstance(root['terminal_event_sha256'], str)
                or re.fullmatch(r'[0-9a-f]{64}', root['terminal_event_sha256']) is None
                or type(root['terminal_acp_ingress_sequence']) is not int
                or root['terminal_acp_ingress_sequence'] < 0
                or not isinstance(root['terminal_acp_ingress_sha256'], str)
                or re.fullmatch(r'[0-9a-f]{64}', root['terminal_acp_ingress_sha256']) is None
                or root['terminal_unknown_claim_count'] != 0
                or not isinstance(root['terminal_unknown_claims_sha256'], str)
                or re.fullmatch(r'[0-9a-f]{64}', root['terminal_unknown_claims_sha256']) is None):
            raise ValueError('v3 settlement lacks the exact closed Runtime root evidence')

        closure = DomainCallEvidenceMixin()
        try:
            closure._require_acp_root_terminal_safe(connection, run_id)
            current_evidence = closure._acp_terminal_evidence_snapshot(connection, run_id)
        except AgentConflict as error:
            raise ValueError('v3 settlement Runtime root still has unresolved liabilities') from error
        frozen_evidence = {
            'terminal_acp_ingress_sequence': root['terminal_acp_ingress_sequence'],
            'terminal_acp_ingress_sha256': root['terminal_acp_ingress_sha256'],
            'terminal_unknown_claim_count': root['terminal_unknown_claim_count'],
            'terminal_unknown_claims_sha256': root['terminal_unknown_claims_sha256'],
        }
        if current_evidence != frozen_evidence:
            raise ValueError('v3 settlement Runtime root terminal evidence changed')

    @staticmethod
    def _event_blocked_by_needs_attention(task, event_key: str) -> bool:
        """Whether a settled needs_attention block still governs this event.

        The block is event-scoped: a task with a recorded blocked event only
        withholds that exact event, so a new distinct data-ready event re-arms
        automatic continuation. An explicit task-wide block
        (``TASK_WIDE_BLOCK_EVENT_KEY``) governs every event. A NULL key is a
        legacy row written before the block was event-scoped, so the offending
        event is recovered from the most recent settled ``needs_attention``
        reservation; without such durable evidence the block stays task-wide.
        At-most-once is separately guaranteed by the settled ledger row, so an
        absent blocked event never permits a duplicate of the same event.
        """
        if task.get('continuation_blocked_reason') != 'continuation_needs_attention':
            return False
        blocked = task.get('continuation_blocked_event_key')
        if blocked == TASK_WIDE_BLOCK_EVENT_KEY:
            return True
        if blocked is None:
            settled = [row for row in (task.get('continuation_budget') or [])
                if row.get('status') == 'settled' and row.get('outcome') == 'needs_attention']
            if settled:
                blocked = settled[-1]['event_key']
        return blocked is None or blocked == event_key

    @staticmethod
    def _continuation_blocked_reason(task, conversation, receipt=None):
        """Single admission gate for current grants and persisted receipts."""
        if _is_v3_ledger_entry(receipt):
            return 'legacy_continuation_read_only'
        if receipt is not None and receipt.get('grant_kind') == 'data_ready':
            # This legacy subtype represented an inferred model grant. It is
            # retained only so its exact liability can be reconciled; a later
            # human grant must not make the old reservation dispatchable.
            return 'unsupported_model_grant'
        if receipt is not None and not _is_v2_reservation(receipt):
            return 'legacy_continuation_read_only'
        if receipt is not None:
            try:
                validate_profile_binding(receipt.get('execution_profile'))
                validate_limits(receipt.get('request_limits'))
            except ValueError:
                return 'continuation_request_invalid'
            permission = task.get('continuation_permission') or {}
            if (not _is_v2_permission(permission)
                    or receipt.get('execution_profile') != permission.get('execution_profile')
                    or receipt.get('request_limits') != permission.get('request_limits')):
                return 'continuation_request_profile_mismatch'
        return ResearchContinuationMixin._permission_blocked_reason(task, conversation)

    @staticmethod
    def _automatic_request_view(task):
        """Project the latest validated v3 request without legacy accounting."""
        rows = task.get('continuation_budget') or []
        if not isinstance(rows, list):
            return None
        latest = next((row for row in reversed(rows)
            if _is_v3_ledger_entry(row)
            or (isinstance(row, dict) and isinstance(row.get('reservation'), dict)
                and row['reservation'].get('schema_version') == RESERVATION_SCHEMA_VERSION_V3)), None)
        if latest is None:
            return None
        entry = _validate_v3_ledger_entry(latest)
        reservation = entry['reservation']
        return {
            'schema_version': 'task-ready-request-view.v1',
            'reservation_id': entry['reservation_id'],
            'task_id': reservation['task_id'],
            'signal_job_id': entry['signal_job_id'],
            'result_artifact_id': reservation['result_artifact_id'],
            'status': entry['status'],
            'dispatch_attempts': entry.get('dispatch_attempts', 0),
            'run_id': entry.get('run_id'),
            'outcome': entry.get('outcome'),
            'execution_profile': reservation['execution_profile'],
            'request_usage': entry.get('request_usage'),
            'settlement_sha256': entry.get('settlement_sha256'),
        }

    @staticmethod
    def _continuation_view(task, conversation):
        automatic_request = ResearchContinuationMixin._automatic_request_view(task)
        ledger = task.get("continuation_permission")
        if ledger is None:
            view = {
                'schema_version': PERMISSION_SCHEMA_VERSION,
                'task_id': task['task_id'],
                'permission': None,
                'available_profile': {'execution_profile': profile_binding(), 'request_limits': request_limits()},
                'request_state': {'requests_reserved': 0, 'requests_remaining': 1,
                    'unconfirmed_requests': 0, 'request_usage': None,
                    'request_identity': None},
                'can_start': False,
                'blocked_reason': 'permission_missing',
            }
            if automatic_request is not None:
                view['automatic_request'] = automatic_request
            return view
        public = {key: value for key, value in ledger.items() if key not in {"idempotency_key", "request_sha256", "handoff_version"}}
        rows = task.get('continuation_budget') or []
        if _is_v2_permission(ledger):
            # This user-supplied confirmation nonce lets the browser reconcile
            # an ambiguous grant POST without exposing it as a bearer secret.
            public['confirmation_id'] = ledger.get('idempotency_key')
            requests = [row for row in rows if _is_v2_reservation(row)]
            latest = requests[-1] if requests else None
            request_identity = ({key: latest.get(key) for key in (
                'reservation_id', 'status', 'run_id', 'event_key', 'input_sha256',
                'grant_version', 'outcome', 'settlement_sha256', 'dispatch_attempts')}
                if latest is not None else None)
            request_state = {
                'requests_reserved': len(requests),
                'requests_remaining': max(0, ledger['max_turns'] - len(requests)),
                'unconfirmed_requests': sum(row.get('status') not in {'settled', 'rejected'} for row in requests),
                'request_usage': latest.get('request_usage') if latest is not None else None,
                'request_identity': request_identity,
            }
            reason = ResearchContinuationMixin._permission_blocked_reason(task, conversation)
            if reason is None:
                if request_state['unconfirmed_requests']:
                    reason = 'continuation_result_unconfirmed'
                elif latest is not None and latest.get('status') == 'settled':
                    usage = latest.get('request_usage')
                    try:
                        if not isinstance(usage, dict):
                            reason = 'continuation_usage_unconfirmed'
                        elif exceeded_request_limits(usage):
                            reason = 'continuation_request_limit_exceeded'
                    except ValueError:
                        reason = 'continuation_usage_unconfirmed'
                if reason is None and not request_state['requests_remaining']:
                    reason = 'continuation_request_exhausted'
                elif reason is None:
                    reason = task.get('continuation_blocked_reason') or 'waiting_for_event'
            view = {
                'schema_version': PERMISSION_SCHEMA_VERSION,
                'task_id': task['task_id'],
                'permission': public,
                'available_profile': {'execution_profile': profile_binding(), 'request_limits': request_limits()},
                'request_state': request_state,
                'can_start': False,
                'blocked_reason': reason,
                'blocked_event_key': task.get('continuation_blocked_event_key'),
                'blocked_reason_detail': task.get('continuation_blocked_reason'),
            }
            if automatic_request is not None:
                view['automatic_request'] = automatic_request
            return view
        # A v3 event carrier is not a v1 token-budget receipt. Keep historical
        # legacy projections from interpreting its shape or accounting fields.
        legacy_rows = [row for row in rows if not _is_v3_ledger_entry(row)]
        reserved = sum(row['token_limit'] for row in legacy_rows if row['status'] != 'settled')
        charged = sum(row['charged_tokens'] for row in legacy_rows if row['status'] == 'settled')
        budget = {'token_limit': ledger['token_limit'], 'reserved_tokens': reserved,
            'charged_tokens': charged, 'available_tokens': ledger['token_limit'] - reserved - charged,
            'turns_reserved': len(legacy_rows), 'turns_remaining': ledger['max_turns'] - len(legacy_rows),
            'unconfirmed_reservations': sum(row['status'] != 'settled' for row in legacy_rows),
            # ADR-0085 P0/§8: the conservative per-call reservation ceiling is
            # NOT model usage. Provider-provable actual input/cache/output usage
            # is only available from the Runtime Adapter's normalized DSH usage
            # projection, so it is explicitly unknown here rather than faked
            # from the reservation (never report 8,454,144 as actual usage).
            'reserved_token_ceiling': reserved + charged,
            'actual_usage': {
                'input_tokens': None, 'cache_read_tokens': None, 'output_tokens': None,
                'model_call_count': None, 'tool_payload_bytes': None,
                'provenance': 'runtime_adapter_normalized_dsh_usage',
            }}
        reason = ResearchContinuationMixin._permission_blocked_reason(task, conversation)
        if reason is None:
            if budget['unconfirmed_reservations']:
                reason = 'continuation_result_unconfirmed'
            elif budget['turns_remaining'] == 0 or budget['available_tokens'] < 1048576 + 8192:
                reason = 'budget_exhausted'
            else:
                reason = task.get('continuation_blocked_reason') or 'waiting_for_event'
        if not _is_v2_permission(ledger):
            reason = 'legacy_continuation_read_only'
        view = {"schema_version": "task-continuation-permission.v1", "task_id": task["task_id"],
                "permission": public, "budget": budget, "can_start": False, "blocked_reason": reason,
                "blocked_event_key": task.get("continuation_blocked_event_key"),
                "blocked_reason_detail": task.get("continuation_blocked_reason")}
        if automatic_request is not None:
            view['automatic_request'] = automatic_request
        return view

    def create_continuation_permission(self, task_id: str, payload: object, *, trusted_context: dict,
                                       expected_frozen_request: dict | None = None) -> dict:
        from .research import IdempotencyConflict

        request = _request_v2(payload)
        digest = hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with self._transaction() as connection:
            task, conversation = self._continuation_task(connection, task_id, trusted_context, human=True)
            existing = task.get("continuation_permission")
            if existing is not None:
                if not _is_v2_permission(existing):
                    raise ValueError("legacy continuation permission is read-only")
                if existing["idempotency_key"] != request["idempotency_key"] or existing["request_sha256"] != digest:
                    raise IdempotencyConflict("continuation permission cannot be replaced or replenished")
                view = self._continuation_view(task, conversation)
            else:
                if task["status"] not in {"planned", "running"} or conversation["status"] != "active":
                    raise ValueError("continuation task or conversation is inactive")
                if any(row.get('status') != 'settled' for row in (task.get('continuation_budget') or [])):
                    raise ValueError("an unresolved legacy continuation liability prevents a new grant")
                confirmed_artifacts = []
                for artifact_id in request["confirmed_artifact_ids"]:
                    artifact = fetch_one(connection, """SELECT artifact_id, content_sha256, kind FROM artifacts
                        WHERE artifact_id = :artifact AND task_id = :task AND owner_principal = :owner
                          AND workspace_id = :workspace AND status = 'validated' FOR SHARE""",
                        {"artifact": artifact_id, "task": task_id, "owner": task["owner_principal"],
                         "workspace": task["workspace_id"]})
                    if artifact is None:
                        raise ValueError("confirmed artifact must be validated and belong to the exact task")
                    if artifact['kind'] not in {'strategy_version', 'ml_strategy_version'}:
                        raise ValueError("continuation grant must bind a validated strategy version")
                    confirmed_artifacts.append(artifact)
                if expected_frozen_request is not None:
                    expected_fields = {
                        "idempotency_key", "task_id", "owner_principal", "workspace_id", "conversation_id",
                        "execution_profile", "request_limits", "confirmed_artifact_ids", "confirmed_artifacts",
                        "max_turns", "valid_seconds", "turn_timeout_seconds",
                    }
                    if not isinstance(expected_frozen_request, dict) or set(expected_frozen_request) != expected_fields:
                        raise ValueError("frozen continuation request fields are invalid")
                    actual_frozen_request = {
                        "idempotency_key": request["idempotency_key"], "task_id": task_id,
                        "owner_principal": task["owner_principal"], "workspace_id": task["workspace_id"],
                        "conversation_id": task["conversation_id"],
                        "execution_profile": request["execution_profile"],
                        "request_limits": request["request_limits"],
                        "confirmed_artifact_ids": request["confirmed_artifact_ids"],
                        "confirmed_artifacts": confirmed_artifacts,
                        "max_turns": request["max_turns"], "valid_seconds": request["valid_seconds"],
                        "turn_timeout_seconds": request["turn_timeout_seconds"],
                    }
                    if actual_frozen_request != expected_frozen_request:
                        raise ValueError("continuation grant no longer matches its frozen approval request")
                now = datetime.now(timezone.utc)
                ledger = {**request, "schema_version": PERMISSION_SCHEMA_VERSION,
                          "request_sha256": digest, "grant_version": 1,
                          "confirmed_artifacts": confirmed_artifacts,
                          "owner_principal": task["owner_principal"], "workspace_id": task["workspace_id"],
                          "conversation_id": task["conversation_id"], "confirmed_by": trusted_context["actor_principal"],
                          "created_at": now.isoformat(), "expires_at": (now + timedelta(seconds=request["valid_seconds"])).isoformat(),
                          "revoked_at": None, "revoked_by": None}
                execute(connection, """UPDATE research_tasks SET continuation_permission = :ledger
                    WHERE task_id = :task""", {"ledger": ledger, "task": task_id})
                task["continuation_permission"] = ledger
                view = self._continuation_view(task, conversation)
        return view

    def get_continuation_permission(self, task_id: str, *, trusted_context: dict) -> dict:
        with self._transaction() as connection:
            task, conversation = self._continuation_task(connection, task_id, trusted_context, human=True)
            return self._continuation_view(task, conversation)

    def get_continuation_permission_snapshot_readonly(self, task_id: str, *, trusted_context: dict) -> dict:
        """Read exact continuation fact without taking task/conversation row locks."""
        owner, workspace = trusted_context.get("owner_principal"), trusted_context.get("workspace_id")
        if not owner or not workspace or trusted_context.get("actor_principal") != owner:
            raise ValueError("continuation requires its authenticated human owner")
        with self._transaction() as connection:
            task = fetch_one(connection, """SELECT * FROM research_tasks WHERE task_id=:task
                AND owner_principal=:owner AND workspace_id=:workspace""",
                {"task": task_id, "owner": owner, "workspace": workspace})
            if task is None or not task.get("conversation_id"):
                raise ValueError("continuation task binding not found")
            conversation = fetch_one(connection, """SELECT * FROM product_conversations
                WHERE conversation_id=:conversation AND owner_principal=:owner AND workspace_id=:workspace""",
                {"conversation": task["conversation_id"], "owner": owner, "workspace": workspace})
            if conversation is None:
                raise ValueError("continuation conversation binding not found")
            ledger = task.get("continuation_permission")
            return {"ledger": dict(ledger) if isinstance(ledger, dict) else None,
                    "view": self._continuation_view(task, conversation)}

    def revoke_continuation_permission(self, task_id: str, *, grant_version: int, trusted_context: dict) -> dict:
        _positive(grant_version, "grant version", 2**53 - 1)
        with self._transaction() as connection:
            task, conversation = self._continuation_task(connection, task_id, trusted_context, human=True)
            ledger = task.get("continuation_permission")
            if ledger is None or ledger["grant_version"] != grant_version:
                raise ValueError("exact continuation grant version required")
            if ledger["revoked_at"] is None:
                revoked_at = datetime.now(timezone.utc).isoformat()
                ledger = {**ledger, "revoked_at": revoked_at,
                          "revoked_by": trusted_context["actor_principal"]}
                execute(connection, "UPDATE research_tasks SET continuation_permission = :ledger WHERE task_id = :task",
                        {"ledger": ledger, "task": task_id})
                task["continuation_permission"] = ledger
            revoked_at = self._continuation_revocation_timestamp(task)
            if revoked_at is not None:
                rows, changed = self._fence_revoked_v3_rows(task, conversation, revoked_at)
                if changed:
                    execute(connection, 'UPDATE research_tasks SET continuation_budget=:budget WHERE task_id=:task',
                        {'budget': rows, 'task': task_id})
                    task['continuation_budget'] = rows
        # Build the view after commit. Damaged historical budget JSON may make
        # its legacy projection fail, but it must not roll back the stop intent.
        return self._continuation_view(task, conversation)

    def reserve_continuation_budget(self, task_id: str, *, trusted_context: dict,
            grant_version: int, event_key: str, input_sha256: str, token_limit: int,
            instruction: str | None = None, _connection=None) -> dict:
        """Legacy cumulative-token reservations remain read-only liabilities."""
        raise ValueError('legacy continuation budget reservations are read-only')

    def reserve_continuation_request(self, task_id: str, *, trusted_context: dict,
            event: dict, instruction: str, _connection=None) -> dict:
        """Atomically reserve one exact ready-signal read under the v2 profile."""
        from .research import IdempotencyConflict

        if (not isinstance(event, dict) or event.get('kind') != 'signal_producer_jobs'
                or event.get('data_ready') is not True or event.get('status') != 'completed'
                or not isinstance(event.get('identity'), str)
                or re.fullmatch(r'signaljob_[0-9a-f]{32}', event['identity']) is None
                or not isinstance(instruction, str) or not instruction
                or len(instruction.encode()) > 65536):
            raise ValueError('only an exact ready signal result can reserve this request profile')
        event_key = _event_key(event)
        if re.fullmatch(r'ready-v1:[0-9a-f]{64}', event_key) is None:
            raise ValueError('invalid ready signal event identity')
        input_sha256 = hashlib.sha256(instruction.encode()).hexdigest()
        with self._transaction() if _connection is None else nullcontext(_connection) as connection:
            task, conversation = self._continuation_task(connection, task_id, trusted_context, human=False)
            permission = task.get('continuation_permission')
            if permission is None or not _is_v2_permission(permission) or permission['grant_version'] != 1:
                raise ValueError('exact v2 continuation permission required')
            rows = task.get('continuation_budget') or []
            profiled_rows = [row for row in rows if _is_v2_reservation(row)]
            for row in profiled_rows:
                if row.get('event_key') == event_key:
                    if (row.get('input_sha256'), row.get('grant_version'), row.get('execution_profile'), row.get('request_limits')) != (
                            input_sha256, permission['grant_version'], permission['execution_profile'], permission['request_limits']):
                        raise IdempotencyConflict('continuation request input conflicts')
                    return row
            if self._permission_blocked_reason(task, conversation) is not None:
                raise ValueError('continuation permission is inactive')
            if profiled_rows:
                raise ValueError('continuation request limit exhausted')
            if any(row.get('status') != 'settled' for row in rows):
                raise ValueError('legacy continuation liability is unconfirmed')
            for confirmed in permission['confirmed_artifacts']:
                artifact = fetch_one(connection, '''SELECT artifact_id FROM artifacts
                    WHERE artifact_id=:artifact AND task_id=:task AND owner_principal=:owner
                      AND workspace_id=:workspace AND status='validated' AND content_sha256=:digest
                    FOR SHARE''', {'artifact': confirmed['artifact_id'], 'task': task_id,
                    'owner': task['owner_principal'], 'workspace': task['workspace_id'],
                    'digest': confirmed['content_sha256']})
                if artifact is None:
                    raise ValueError('confirmed continuation artifact is unavailable')
            job = fetch_one(connection, '''SELECT job_id, status, result_artifact_id, strategy_version_artifact_id
                FROM signal_producer_jobs WHERE job_id=:job AND task_id=:task
                  AND owner_principal=:owner AND workspace_id=:workspace FOR SHARE''',
                {'job': event['identity'], 'task': task_id, 'owner': task['owner_principal'],
                 'workspace': task['workspace_id']})
            if (job is None or job['status'] != 'completed'
                    or job['result_artifact_id'] != event.get('result_artifact_id')
                    or job['strategy_version_artifact_id'] not in permission['confirmed_artifact_ids']):
                raise ValueError('ready signal is not bound to the confirmed strategy version')
            snapshot = fetch_one(connection, '''SELECT artifact_id FROM artifacts
                WHERE artifact_id=:artifact AND task_id=:task AND owner_principal=:owner
                  AND workspace_id=:workspace AND kind='signal_snapshot' AND status='validated'
                FOR SHARE''', {'artifact': job['result_artifact_id'], 'task': task_id,
                'owner': task['owner_principal'], 'workspace': task['workspace_id']})
            if snapshot is None:
                raise ValueError('ready signal snapshot is not validated')
            now = datetime.now(timezone.utc)
            receipt = {
                'schema_version': RESERVATION_SCHEMA_VERSION,
                'reservation_id': 'continuation_' + uuid.uuid4().hex,
                'grant_version': permission['grant_version'],
                'event_key': event_key,
                'input_sha256': input_sha256,
                'instruction': instruction,
                'backtest_task_id': task_id_from_signal_job(event['identity']),
                'execution_profile': permission['execution_profile'],
                'request_limits': permission['request_limits'],
                'status': 'reserved',
                'run_id': None,
                'request_usage': None,
                'settlement_sha256': None,
                'outcome': None,
                'created_at': now.isoformat(),
                'dispatch_attempts': 0,
                'next_attempt_at': now.isoformat(),
                'expires_at': min(datetime.fromisoformat(permission['expires_at']),
                    now + timedelta(seconds=permission['turn_timeout_seconds'])).isoformat(),
            }
            execute(connection, 'UPDATE research_tasks SET continuation_budget=:budget, '
                'continuation_blocked_reason=NULL, continuation_blocked_event_key=NULL WHERE task_id=:task',
                {'budget': [*rows, receipt], 'task': task_id})
            return receipt

    def reserve_default_continuation_v3(self, conversation_id: str, *,
            signal_job_id: str, trusted_context: dict, _preview: bool = False) -> dict:
        """Persist one default signal-ready carrier from locked BYQ facts.

        This Backend producer is intentionally not wired to the legacy Gateway
        claim path or to dispatch/settlement. Its event identity and reservation
        identity come from the contract's stable owner/workspace/conversation/
        task/Job idempotency key, never the mutable Job updated_at timestamp.
        """
        from .research import IdempotencyConflict
        from packages.contracts.agent_execution_options import (
            default_agent_execution_options,
            validate_agent_execution_options,
        )

        if not isinstance(signal_job_id, str) or re.fullmatch(r'signaljob_[0-9a-f]{32}', signal_job_id) is None:
            raise ValueError('exact signal producer Job identity required')
        owner, workspace = trusted_context.get('owner_principal'), trusted_context.get('workspace_id')
        if not owner or not workspace:
            raise ValueError('continuation requires its authenticated human owner')

        with self._transaction() as connection:
            # Resolve the task selector without locking a Job first. The shared
            # task helper then locks conversation before task, matching existing
            # transition and execution-options update order.
            candidate = fetch_one(connection, '''SELECT task_id FROM signal_producer_jobs
                WHERE job_id=:job AND owner_principal=:owner AND workspace_id=:workspace''',
                {'job': signal_job_id, 'owner': owner, 'workspace': workspace})
            if candidate is None:
                raise ValueError('signal producer Job is unavailable in this owner workspace')
            task, conversation = self._continuation_task(
                connection, candidate['task_id'], trusted_context, human=False)
            if conversation['conversation_id'] != conversation_id:
                raise ValueError('continuation requires the original bound conversation')
            if self._data_ready_blocked_reason(task, conversation) is not None:
                raise ValueError('continuation task or conversation is inactive')

            # The row locks are acquired only after the exact conversation and
            # task locks above. updated_at is intentionally not read into the
            # stable event identity or source-fact digest.
            job = fetch_one(connection, '''SELECT j.job_id, j.task_id, j.owner_principal, j.workspace_id,
                    j.status, j.result_artifact_id, j.submission_origin, u.user_id AS owner_user_id,
                    j.strategy_version_artifact_id, j.stock_pool_snapshot_id, j.readiness_json,
                    j.trace_id, j.request_hash, j.submission_hash, j.idempotency_key,
                    j.attempt_count, j.error_code, j.error_detail
                FROM signal_producer_jobs j JOIN users u ON u.username=j.owner_principal
                WHERE j.job_id=:job AND j.task_id=:task AND j.owner_principal=:owner
                  AND j.workspace_id=:workspace FOR SHARE OF j, u''',
                {'job': signal_job_id, 'task': task['task_id'], 'owner': task['owner_principal'],
                 'workspace': task['workspace_id']})
            if job is not None:
                self._assert_v3_job_origin(connection, task, conversation, job)
            if job is None or job['status'] != 'completed' or not isinstance(job['result_artifact_id'], str):
                raise ValueError('signal producer Job is not an exact completed task result')
            artifact = fetch_one(connection, '''SELECT artifact_id, content_sha256, kind, status
                FROM artifacts WHERE artifact_id=:artifact AND task_id=:task AND owner_principal=:owner
                  AND workspace_id=:workspace FOR SHARE''',
                {'artifact': job['result_artifact_id'], 'task': task['task_id'],
                 'owner': task['owner_principal'], 'workspace': task['workspace_id']})
            if (artifact is None or artifact['kind'] != 'signal_snapshot'
                    or artifact['status'] != 'validated'):
                raise ValueError('signal snapshot is not validated for the exact task')

            # Stable source identity is independent of the user's current
            # options and model route. Resolve it before reading either so an
            # existing reservation remains tied to its original snapshot.
            identity = continuation_reservation_identity_v3(
                owner_principal=task['owner_principal'],
                workspace_id=task['workspace_id'],
                conversation_id=conversation['conversation_id'],
                task_id=task['task_id'],
                signal_job_id=job['job_id'],
                result_artifact_id=artifact['artifact_id'],
                result_artifact_content_sha256=artifact['content_sha256'],
            )
            idempotency_key = identity['idempotency_key']
            if not idempotency_key.startswith(_V3_IDEMPOTENCY_PREFIX):
                raise ValueError('continuation event idempotency identity is invalid')
            identity_digest = idempotency_key.removeprefix(_V3_IDEMPOTENCY_PREFIX)
            if re.fullmatch(r'[0-9a-f]{64}', identity_digest) is None:
                raise ValueError('continuation event idempotency identity is invalid')
            event_key = identity['event_key']
            if event_key != DATA_READY_EVENT_PREFIX + identity_digest:
                raise ValueError('continuation event identity changed during validation')
            reservation_id = 'continuation_' + identity_digest[:32]

            ledger = task.get('continuation_budget') or []
            permission = task.get('continuation_permission')
            revoked = self._continuation_permission_revoked(task)
            revoked_at = self._continuation_revocation_timestamp(task) if revoked else None
            if revoked_at is not None and not _preview:
                fenced_rows, changed = self._fence_revoked_v3_rows(task, conversation, revoked_at)
                if changed:
                    execute(connection, 'UPDATE research_tasks SET continuation_budget=:budget '
                        'WHERE task_id=:task', {'budget': fenced_rows, 'task': task['task_id']})
                    task['continuation_budget'] = fenced_rows
            for row_index, stored in enumerate(ledger):
                if not _is_v3_ledger_entry(stored):
                    continue
                existing = _validate_v3_ledger_entry(stored)
                prior = existing['reservation']
                if prior['idempotency_key'] != identity['idempotency_key']:
                    continue
                if prior['source_fact_sha256'] != identity['source_fact_sha256']:
                    raise IdempotencyConflict('signal Job source facts conflict with its existing reservation')
                if revoked:
                    current_rows = task.get('continuation_budget') or []
                    if row_index < len(current_rows) and _is_v3_ledger_entry(current_rows[row_index]):
                        existing = _validate_v3_ledger_entry(current_rows[row_index])
                return existing

            if permission is not None:
                if permission.get('revoked_at') is not None:
                    raise ValueError('explicitly revoked continuation permission blocks a new reservation')

            charged_events = set()
            for stored in ledger:
                if _is_v3_ledger_entry(stored):
                    entry = _validate_v3_ledger_entry(stored)
                    prior = entry['reservation']
                    if any(prior[key] != task[key] for key in (
                            'owner_principal', 'workspace_id', 'conversation_id', 'task_id')):
                        raise ValueError('continuation ledger task binding is invalid')
                    if entry['status'] in {'outcome_unknown', 'accepted'}:
                        raise ValueError('unresolved v3 dispatch blocks a new reservation')
                    # Validation proves cancelled rows have zero dispatch attempts.
                    if entry['status'] != 'cancelled':
                        charged_events.add((prior['execution_profile']['options_revision'], prior['event_key']))
                    continue
                if stored.get('status') not in {'settled', 'rejected'}:
                    raise ValueError('unresolved legacy continuation liability blocks a new reservation')
                # Only the exact legacy notification envelope can be resolved
                # against structured Job/Artifact references below. Any other
                # terminal v1/v2 row lacks a trusted Job identity, regardless
                # of its grant label, event prefix, instruction, or terminal
                # status; preserve it until business reconciliation.
                if stored.get('grant_kind') != 'data_ready_notification':
                    raise ValueError('legacy continuation receipt identity requires reconciliation')
                if (stored.get('status') != 'settled' or stored.get('outcome') != 'notified'
                        or stored.get('instruction') is not None or stored.get('run_id') is not None
                        or stored.get('grant_version') is not None or type(stored.get('token_limit')) is not int
                        or stored.get('token_limit') != 0 or type(stored.get('charged_tokens')) is not int
                        or stored.get('charged_tokens') != 0
                        or re.fullmatch(r'notification_[0-9a-f]{32}', str(stored.get('reservation_id'))) is None
                        or re.fullmatch(r'ready-v1:[0-9a-f]{64}', str(stored.get('event_key'))) is None
                        or re.fullmatch(r'[0-9a-f]{64}', str(stored.get('input_sha256'))) is None
                        or re.fullmatch(r'[0-9a-f]{64}', str(stored.get('settlement_sha256'))) is None):
                    raise ValueError('legacy data-ready notification envelope is ambiguous')
                executable = stored.get('executable')
                references = executable.get('references') if isinstance(executable, dict) else None
                if not isinstance(references, dict):
                    raise ValueError('legacy data-ready notification lineage is ambiguous')
                referenced_job_id = references.get('signal_producer_job_id')
                referenced_artifact_id = references.get('signal_snapshot_artifact_id')
                if referenced_job_id is not None:
                    if (not isinstance(referenced_job_id, str)
                            or re.fullmatch(r'signaljob_[0-9a-f]{32}', referenced_job_id) is None):
                        raise ValueError('legacy data-ready notification lineage is ambiguous')
                    referenced_job = fetch_one(connection, '''SELECT job_id, result_artifact_id
                        FROM signal_producer_jobs WHERE job_id=:job AND task_id=:task
                          AND owner_principal=:owner AND workspace_id=:workspace FOR SHARE''',
                        {'job': referenced_job_id, 'task': task['task_id'],
                         'owner': task['owner_principal'], 'workspace': task['workspace_id']})
                    if (referenced_job is None or (referenced_artifact_id is not None
                            and referenced_artifact_id != referenced_job['result_artifact_id'])):
                        raise ValueError('legacy data-ready notification lineage is ambiguous')
                    if referenced_job_id == signal_job_id:
                        raise ValueError('signal Job was already consumed by a legacy notification')
                    continue
                if (not isinstance(referenced_artifact_id, str)
                        or re.fullmatch(r'artifact_[0-9a-f]{32}', referenced_artifact_id) is None):
                    raise ValueError('legacy data-ready notification lineage is ambiguous')
                lineage = execute(connection, '''SELECT j.job_id FROM signal_producer_jobs j
                    JOIN artifacts a ON a.artifact_id=j.result_artifact_id
                    WHERE j.result_artifact_id=:artifact AND j.task_id=:task
                      AND j.owner_principal=:owner AND j.workspace_id=:workspace
                      AND j.status='completed' AND a.task_id=j.task_id
                      AND a.owner_principal=j.owner_principal AND a.workspace_id=j.workspace_id
                      AND a.kind='signal_snapshot' AND a.status='validated'
                    ORDER BY j.job_id LIMIT 2 FOR SHARE OF j, a''',
                    {'artifact': referenced_artifact_id, 'task': task['task_id'],
                     'owner': task['owner_principal'], 'workspace': task['workspace_id']})
                if len(lineage) != 1:
                    raise ValueError('legacy data-ready notification lineage is ambiguous')
                if lineage[0]['job_id'] == signal_job_id:
                    raise ValueError('signal Job was already consumed by a legacy notification')

            options_row = fetch_one(connection, '''SELECT o.revision, o.options_json
                FROM users u LEFT JOIN user_agent_execution_options o ON o.user_id=u.user_id
                WHERE u.username=:owner AND u.status='active' FOR SHARE OF u''',
                {'owner': task['owner_principal']})
            if options_row is None:
                raise ValueError('active user settings owner is unavailable')
            if options_row['revision'] is None:
                options, options_revision = default_agent_execution_options(), 0
            else:
                options_revision = options_row['revision']
                if type(options_revision) is not int or options_revision < 1:
                    raise ValueError('stored execution options revision is invalid')
                options = validate_agent_execution_options(options_row['options_json'])

            limit = options['max_continuations']
            if limit is not None and sum(revision == options_revision for revision, _ in charged_events) >= limit:
                raise _ContinuationLimitReached('max_continuations reached for this task and settings revision')

            resolver = getattr(self, 'task_ready_model_route_resolver', None)
            if not callable(resolver):
                raise ValueError('trusted selected model route is unavailable')
            route = resolver(task['owner_principal'])
            if (not isinstance(route, dict) or set(route) != {'provider', 'model'}
                    or not isinstance(route.get('provider'), str)
                    or not isinstance(route.get('model'), str)):
                raise ValueError('trusted selected model route is unavailable')
            reservation = continuation_reservation_v3(
                owner_principal=task['owner_principal'],
                workspace_id=task['workspace_id'],
                conversation_id=conversation['conversation_id'],
                task_id=task['task_id'], event_key=event_key,
                signal_job_id=job['job_id'],
                result_artifact_id=artifact['artifact_id'],
                result_artifact_content_sha256=artifact['content_sha256'],
                options=options, options_revision=options_revision,
                provider=route['provider'], model=route['model'],
            )
            if (reservation['idempotency_key'] != identity['idempotency_key']
                    or reservation['source_fact_sha256'] != identity['source_fact_sha256']):
                raise ValueError('continuation event identity changed during validation')

            if self._event_blocked_by_needs_attention(task, event_key):
                raise ValueError('signal event is blocked by continuation needs_attention')
            if not options['auto_continue']:
                raise ValueError('automatic continuation is disabled for this conversation')
            created_at = datetime.now(timezone.utc).isoformat()
            entry = {
                'schema_version': _V3_LEDGER_ENTRY_SCHEMA_VERSION,
                'reservation_id': reservation_id,
                'event_key': event_key,
                'signal_job_id': signal_job_id,
                'status': 'reserved',
                'created_at': created_at,
                'reservation': reservation,
                'dispatch_attempts': 0,
            }
            entry = _validate_v3_ledger_entry(entry)
            if _preview:
                return entry
            execute(connection, '''UPDATE research_tasks SET continuation_budget=:budget
                WHERE task_id=:task''', {'budget': [*ledger, entry], 'task': task['task_id']})
            return entry

    def has_inflight_continuation_work(self, conversation_id: str, *, trusted_context: dict) -> bool:
        return self._fetch_one("""SELECT 1 AS pending FROM product_conversations c
            WHERE c.conversation_id=:conversation AND c.owner_principal=:owner
              AND c.workspace_id=:workspace AND c.status='active'
              AND (EXISTS (
                SELECT 1 FROM agent_runtime_turns r JOIN agent_runtime_authority_current a
                  ON a.authority_key='current' AND a.boot_id=r.authority_boot_id
                WHERE r.owner_principal=c.owner_principal AND r.workspace_id=c.workspace_id
                  AND r.session_id=c.runtime_session_id AND r.trace_id=c.trace_id
                  AND r.status='active' AND r.authority_status='active'
              ) OR EXISTS (
                SELECT 1 FROM research_tasks t JOIN signal_producer_jobs j ON j.task_id=t.task_id
                  AND j.owner_principal=t.owner_principal AND j.workspace_id=t.workspace_id
                WHERE t.conversation_id=c.conversation_id AND t.owner_principal=c.owner_principal
                  AND t.workspace_id=c.workspace_id AND j.status IN ('waiting_for_data','queued','running')
              ))""", {
            "conversation": conversation_id, "owner": trusted_context["owner_principal"],
            "workspace": trusted_context["workspace_id"],
        }) is not None

    def peek_default_continuation_v3(self, conversation_id: str, *, trusted_context: dict) -> dict | None:
        """Read-only candidate projection for the ordinary default consumer."""
        from .research import IdempotencyConflict

        owner, workspace = trusted_context.get('owner_principal'), trusted_context.get('workspace_id')
        if not owner or not workspace:
            return None
        terminal_v3_intent = None
        reserved_intent = None
        with self._transaction() as connection:
            tasks = execute(connection, '''SELECT t.*, c.runtime_session_id, c.trace_id AS conversation_trace_id,
                    c.status AS conversation_status
                FROM research_tasks t JOIN product_conversations c
                  ON c.conversation_id=t.conversation_id AND c.owner_principal=t.owner_principal
                 AND c.workspace_id=t.workspace_id
                WHERE t.conversation_id=:conversation AND t.owner_principal=:owner
                  AND t.workspace_id=:workspace
                ORDER BY t.continuation_checked_at NULLS FIRST, t.created_at, t.task_id''',
                {'conversation': conversation_id, 'owner': owner, 'workspace': workspace})
            # An existing v3 reservation always owns reconciliation for its
            # exact event. Never reinterpret it through a legacy grant/claim.
            for task in tasks:
                for stored in task.get('continuation_budget') or []:
                    if not _is_v3_ledger_entry(stored):
                        continue
                    entry = _validate_v3_ledger_entry(stored)
                    carrier = entry['reservation']
                    if (carrier['conversation_id'] != conversation_id
                            or carrier['task_id'] != task['task_id']
                            or carrier['owner_principal'] != owner
                            or carrier['workspace_id'] != workspace):
                        return {'status': 'waiting'}
                    job = fetch_one(connection, '''SELECT j.job_id, j.task_id, j.owner_principal,
                            j.workspace_id, j.status, j.result_artifact_id, j.submission_origin,
                            u.user_id AS owner_user_id, j.trace_id, j.request_hash,
                            j.submission_hash, j.idempotency_key
                        FROM signal_producer_jobs j JOIN users u ON u.username=j.owner_principal
                        WHERE j.job_id=:job AND j.task_id=:task AND j.owner_principal=:owner
                          AND j.workspace_id=:workspace''',
                        {'job': carrier['signal_job_id'], 'task': task['task_id'],
                         'owner': owner, 'workspace': workspace})
                    try:
                        if job is None:
                            return {'status': 'waiting'}
                        self._assert_v3_source_binding(connection, task, {
                            'conversation_id': conversation_id,
                            'runtime_session_id': task['runtime_session_id'],
                            'trace_id': task['conversation_trace_id'],
                        }, job, carrier)
                    except ValueError:
                        return {'status': 'waiting'}
                    if entry['status'] in {'settled', 'rejected', 'cancelled'}:
                        if terminal_v3_intent is None:
                            terminal_v3_intent = self._v3_intent(task, {
                                'conversation_id': conversation_id,
                                'runtime_session_id': task['runtime_session_id'],
                                'trace_id': task['conversation_trace_id'],
                                'status': task['conversation_status'],
                            }, entry)
                        continue
                    intent = self._v3_intent(task, {
                        'conversation_id': conversation_id,
                        'runtime_session_id': task['runtime_session_id'],
                        'trace_id': task['conversation_trace_id'],
                        'status': task['conversation_status'],
                    }, entry)
                    # Reconcile a prior dispatch before offering queued work,
                    # even when reservations were dispatched out of order.
                    if entry['status'] != 'reserved':
                        return intent
                    if reserved_intent is None:
                        reserved_intent = intent

            if reserved_intent is not None:
                return reserved_intent

            candidates = execute(connection, '''SELECT j.job_id, t.task_id, c.runtime_session_id,
                    c.trace_id, c.status AS conversation_status
                FROM signal_producer_jobs j JOIN research_tasks t ON t.task_id=j.task_id
                  AND t.owner_principal=j.owner_principal AND t.workspace_id=j.workspace_id
                JOIN product_conversations c ON c.conversation_id=t.conversation_id
                  AND c.owner_principal=t.owner_principal AND c.workspace_id=t.workspace_id
                WHERE c.conversation_id=:conversation AND j.owner_principal=:owner
                  AND j.workspace_id=:workspace AND j.status='completed'
                  AND j.result_artifact_id IS NOT NULL
                  AND EXISTS (SELECT 1 FROM artifacts a WHERE a.artifact_id=j.result_artifact_id
                    AND a.task_id=j.task_id AND a.owner_principal=j.owner_principal
                    AND a.workspace_id=j.workspace_id AND a.kind='signal_snapshot' AND a.status='validated')
                ORDER BY j.finished_at NULLS LAST, j.job_id''',
                {'conversation': conversation_id, 'owner': owner, 'workspace': workspace})
        for candidate in candidates:
            try:
                entry = self.reserve_default_continuation_v3(conversation_id,
                    signal_job_id=candidate['job_id'], trusted_context=trusted_context, _preview=True)
            except _ContinuationLimitReached:
                continue
            except (ValueError, IdempotencyConflict):
                # A completed, validated SignalJob that fails v3 origin,
                # options, cancellation, blocker, or liability checks is a
                # closed default-path decision. Do not let an F6 legacy grant
                # reinterpret the same business event as an old-limits root.
                return {'status': 'waiting'}
            with self._transaction() as connection:
                task = fetch_one(connection, '''SELECT * FROM research_tasks WHERE task_id=:task
                    AND owner_principal=:owner AND workspace_id=:workspace''',
                    {'task': candidate['task_id'], 'owner': owner, 'workspace': workspace})
                if task is None:
                    return {'status': 'waiting'}
                if entry['status'] in {'settled', 'rejected', 'cancelled'}:
                    if terminal_v3_intent is None:
                        terminal_v3_intent = self._v3_intent(task, {
                            'conversation_id': conversation_id,
                            'runtime_session_id': candidate['runtime_session_id'],
                            'trace_id': candidate['trace_id'],
                            'status': candidate['conversation_status'],
                        }, entry)
                    continue
                return {
                    'status': 'eligible',
                    'reservation_schema_version': RESERVATION_SCHEMA_VERSION_V3,
                    'signal_job_id': candidate['job_id'], 'task_id': candidate['task_id'],
                    'conversation_id': conversation_id,
                    'session_id': candidate['runtime_session_id'],
                    'trace_id': candidate['trace_id'],
                }
        return terminal_v3_intent

    def get_default_continuation_v3_exact(self, conversation_id: str, reservation_id: str,
            *, trusted_context: dict) -> dict:
        """Read one exact v3 ledger entry for cancellation reconciliation only."""
        owner, workspace = trusted_context.get('owner_principal'), trusted_context.get('workspace_id')
        if (not isinstance(conversation_id, str) or not conversation_id
                or not isinstance(owner, str) or not owner
                or not isinstance(workspace, str) or not workspace
                or not isinstance(reservation_id, str)
                or re.fullmatch(r'continuation_[0-9a-f]{32}', reservation_id) is None):
            raise ValueError('exact v3 continuation identity is required')

        with self._transaction() as connection:
            matches = execute(connection, '''SELECT t.*, c.runtime_session_id,
                    c.trace_id AS conversation_trace_id, c.status AS conversation_status
                FROM research_tasks t JOIN product_conversations c
                  ON c.conversation_id=t.conversation_id AND c.owner_principal=t.owner_principal
                 AND c.workspace_id=t.workspace_id
                WHERE t.conversation_id=:conversation AND t.owner_principal=:owner
                  AND t.workspace_id=:workspace
                  AND t.continuation_budget @> CAST(:receipt AS JSONB)''',
                {'conversation': conversation_id, 'owner': owner, 'workspace': workspace,
                 'receipt': [{'reservation_id': reservation_id}]})
            if len(matches) != 1:
                raise ValueError('exact v3 continuation reservation is unavailable or ambiguous')

            task = matches[0]
            ledger = task.get('continuation_budget')
            if not isinstance(ledger, list) or any(not isinstance(row, dict) for row in ledger):
                raise ValueError('exact v3 continuation ledger is malformed')
            matching_rows = [row for row in ledger if row.get('reservation_id') == reservation_id]
            if len(matching_rows) != 1 or not _is_v3_ledger_entry(matching_rows[0]):
                raise ValueError('exact v3 continuation ledger entry is unavailable or ambiguous')
            entry = _validate_v3_ledger_entry(matching_rows[0])
            carrier = entry['reservation']
            if (task.get('task_id') != carrier.get('task_id')
                    or task.get('conversation_id') != conversation_id
                    or task.get('owner_principal') != owner
                    or task.get('workspace_id') != workspace
                    or carrier.get('conversation_id') != conversation_id
                    or carrier.get('owner_principal') != owner
                    or carrier.get('workspace_id') != workspace):
                raise ValueError('exact v3 continuation scope changed')
            conversation = {
                'conversation_id': conversation_id,
                'runtime_session_id': task.get('runtime_session_id'),
                'trace_id': task.get('conversation_trace_id'),
                'status': task.get('conversation_status'),
            }
            if (not isinstance(conversation['runtime_session_id'], str)
                    or not isinstance(conversation['trace_id'], str)):
                raise ValueError('exact v3 continuation conversation binding is unavailable')
            self._recheck_v3_source_binding(connection, task, conversation, carrier)
            return self._v3_intent(task, conversation, entry)

    def claim_default_continuation_v3(self, conversation_id: str, *, signal_job_id: str,
            trusted_context: dict) -> dict:
        """Claim exactly the Job returned by the preceding v3 peek."""
        entry = self.reserve_default_continuation_v3(conversation_id,
            signal_job_id=signal_job_id, trusted_context=trusted_context)
        owner, workspace = trusted_context.get('owner_principal'), trusted_context.get('workspace_id')
        with self._transaction() as connection:
            task, conversation = self._continuation_task(
                connection, entry['reservation']['task_id'], trusted_context, human=False)
            rows = task.get('continuation_budget') or []
            stored_index = next((index for index, row in enumerate(rows)
                if _is_v3_ledger_entry(row) and row.get('reservation_id') == entry['reservation_id']), None)
            if stored_index is None:
                raise ValueError('exact v3 continuation reservation was not persisted')
            stored = rows[stored_index]
            stored = _validate_v3_ledger_entry(stored)
            if (stored['reservation']['idempotency_key'] != entry['reservation']['idempotency_key']
                    or task['conversation_id'] != conversation_id
                    or task['owner_principal'] != owner or task['workspace_id'] != workspace):
                raise ValueError('exact v3 continuation reservation binding changed')
            if self._continuation_permission_revoked(task):
                revoked_at = self._continuation_revocation_timestamp(task)
                if revoked_at is not None:
                    rows, changed = self._fence_revoked_v3_rows(task, conversation, revoked_at)
                    if changed:
                        execute(connection, 'UPDATE research_tasks SET continuation_budget=:budget '
                            'WHERE task_id=:task', {'budget': rows, 'task': task['task_id']})
                        task['continuation_budget'] = rows
                    current_rows = task.get('continuation_budget') or []
                    if stored_index < len(current_rows) and _is_v3_ledger_entry(current_rows[stored_index]):
                        stored = _validate_v3_ledger_entry(current_rows[stored_index])
            job = fetch_one(connection, '''SELECT j.job_id, j.task_id, j.owner_principal,
                    j.workspace_id, j.status, j.result_artifact_id, j.submission_origin,
                    u.user_id AS owner_user_id, j.trace_id, j.request_hash,
                    j.submission_hash, j.idempotency_key
                FROM signal_producer_jobs j JOIN users u ON u.username=j.owner_principal
                WHERE j.job_id=:job AND j.task_id=:task AND j.owner_principal=:owner
                  AND j.workspace_id=:workspace FOR SHARE OF j, u''',
                {'job': signal_job_id, 'task': task['task_id'], 'owner': owner, 'workspace': workspace})
            if job is None:
                raise ValueError('exact SignalJob is unavailable')
            self._assert_v3_source_binding(connection, task, conversation, job,
                stored['reservation'])
            if (job['status'] != 'completed'
                    or job['result_artifact_id'] != stored['reservation']['result_artifact_id']):
                raise ValueError('exact SignalJob result changed before claim')
            if stored['status'] in {'settled', 'rejected', 'cancelled'}:
                return {'status': 'waiting'}
            return self._v3_intent(task, conversation, stored)

    @staticmethod
    def _v3_intent(task: dict, conversation: dict, entry: dict) -> dict:
        carrier = entry['reservation']
        terminal = entry['status'] in {'settled', 'rejected', 'cancelled'}
        receipt = {**entry, 'idempotency_key': carrier['idempotency_key']}
        revoked = ResearchContinuationMixin._continuation_permission_revoked(task)
        if (revoked and not terminal and receipt.get('cancel_requested_at') is None):
            revoked_at = ResearchContinuationMixin._continuation_revocation_timestamp(task)
            if revoked_at is not None:
                receipt['cancel_requested_at'] = revoked_at
        return {
            'status': 'waiting' if terminal else 'intent',
            'task_id': task['task_id'],
            'conversation_id': task['conversation_id'],
            'session_id': conversation['runtime_session_id'],
            'trace_id': conversation['trace_id'],
            'reservation_schema_version': RESERVATION_SCHEMA_VERSION_V3,
            'may_dispatch': not terminal and entry['status'] == 'reserved'
                and not revoked
                and entry.get('cancel_requested_at') is None
                and not ResearchContinuationMixin._event_blocked_by_needs_attention(task, entry['event_key'])
                and task['status'] in {'planned', 'running'}
                and conversation['status'] == 'active',
            'receipt': receipt,
            'reservation': carrier,
            'instruction': _v3_instruction(carrier),
        }

    def claim_conversation_continuation(self, conversation_id: str, *, trusted_context: dict, admit: bool = True) -> dict:
        """Project durable terminal domain rows into one original-task intent.

        Only this closed domain scan supplies the executor consumer; it never
        uses workspace-wide newest objects or default page absence as proof.
        """
        owner, workspace = trusted_context.get('owner_principal'), trusted_context.get('workspace_id')
        with self._transaction() as connection:
            tasks = execute(connection, '''SELECT t.task_id FROM research_tasks t
                WHERE t.conversation_id=:conversation AND t.owner_principal=:owner AND t.workspace_id=:workspace
                  AND (t.continuation_permission IS NOT NULL OR EXISTS (
                        SELECT 1 FROM signal_producer_jobs j JOIN artifacts a ON a.artifact_id=j.result_artifact_id
                        WHERE j.task_id=t.task_id AND j.owner_principal=:owner AND j.workspace_id=:workspace
                          AND j.status='completed' AND a.task_id=j.task_id
                          AND a.owner_principal=j.owner_principal AND a.workspace_id=j.workspace_id
                          AND a.kind='signal_snapshot' AND a.status='validated'))
                ORDER BY EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(t.continuation_budget, '[]'::jsonb)) r WHERE r->>'status' != 'settled') DESC, t.continuation_checked_at NULLS FIRST,t.task_id LIMIT 64''',
                {'conversation': conversation_id, 'owner': owner, 'workspace': workspace})
            for selected in tasks:
                task, conversation = self._continuation_task(connection, selected['task_id'], trusted_context, human=False)
                # A v3 envelope is not a missing v1/v2 instruction. Stop before
                # checked-at, reconciliation, notification, or history writes.
                if any(_is_v3_ledger_entry(row) for row in (task.get('continuation_budget') or [])):
                    return {'status': 'waiting'}
                execute(connection, 'UPDATE research_tasks SET continuation_checked_at=now() WHERE task_id=:task',
                    {'task': task['task_id']})
                permission = task.get('continuation_permission')
                ledger = task.get('continuation_budget') or []
                pending = next((r for r in ledger if r['status'] not in {'settled', 'rejected'}
                    and r.get('instruction')), None)
                if pending is not None:
                    if (pending['status'] == 'reserved' and pending['event_key'].startswith('handoff-v1:')
                            and not handoff_ready(connection, task, conversation)):
                        # No model submission to reconcile while this handoff
                        # waits for a domain/foreground prerequisite.
                        continue
                    now = datetime.now(timezone.utc)
                    # Receipt watches are bounded independently from dispatch.
                    # Historical v1 charges remain factual and are not refunded;
                    # v2 unknown usage stays unresolved rather than becoming a charge or zero.
                    permission_expired = (permission is not None
                        and now >= datetime.fromisoformat(permission['expires_at']))
                    if permission_expired or pending.get('reconcile_attempts', 0) >= 256:
                        continue
                    if now < datetime.fromisoformat(pending.get('next_reconcile_at', pending['created_at'])):
                        return {'status': 'waiting'}
                    pending['reconcile_attempts'] = pending.get('reconcile_attempts', 0) + 1
                    pending['next_reconcile_at'] = (now + timedelta(seconds=
                        min(300, 2 ** min(9, pending['reconcile_attempts'])))).isoformat()
                    execute(connection, 'UPDATE research_tasks SET continuation_budget=:budget WHERE task_id=:task',
                        {'budget': ledger, 'task': task['task_id']})
                    return self._continuation_intent(task, conversation, pending)
                profiled = _is_v2_permission(permission)
                budgeted = False
                if profiled:
                    if self._permission_blocked_reason(task, conversation) is not None:
                        continue
                    if any(_is_v2_reservation(row) for row in ledger):
                        continue
                    params = {'task': task['task_id'], 'owner': owner, 'workspace': workspace,
                        'since': permission['created_at'], 'artifacts': permission['confirmed_artifact_ids']}
                else:
                    if self._data_ready_blocked_reason(task, conversation) is not None:
                        continue
                    if len(ledger) >= DATA_READY_MAX_TURNS:
                        continue
                    params = {'task': task['task_id'], 'owner': owner, 'workspace': workspace,
                        'since': None, 'artifacts': []}
                params['profiled'] = profiled
                events = []
                # ADR-0090 profile is only eligible for the original task's
                # validated ready-signal result. Historical permission events
                # remain readable/settleable but cannot create a new request.
                # Data-ready signal jobs are the one terminal-ready outcome that
                # wakes the conversation: the job completed AND its produced
                # signal_snapshot artifact is validated. Failures never wake.
                ready_rows = execute(connection, '''SELECT j.job_id AS identity, 'completed' AS status,
                        j.updated_at, j.result_artifact_id
                    FROM signal_producer_jobs j JOIN artifacts a ON a.artifact_id=j.result_artifact_id
                    WHERE j.task_id=:task AND j.owner_principal=:owner AND j.workspace_id=:workspace
                      AND j.status='completed' AND a.task_id=j.task_id
                      AND a.owner_principal=j.owner_principal AND a.workspace_id=j.workspace_id
                      AND a.kind='signal_snapshot' AND a.status='validated'
                      AND (NOT CAST(:profiled AS BOOLEAN) OR j.strategy_version_artifact_id IN
                        (SELECT jsonb_array_elements_text(CAST(:artifacts AS JSONB))))
                      AND (CAST(:since AS TIMESTAMPTZ) IS NULL OR j.updated_at >= CAST(:since AS TIMESTAMPTZ))
                    ORDER BY j.updated_at, j.job_id LIMIT 64''', params)
                events.extend({'kind': 'signal_producer_jobs', 'data_ready': True, **row} for row in ready_rows)
                unseen = [event for event in events if not any(
                    row['event_key'] == _event_key(event) for row in ledger)]
                for event in sorted(events, key=lambda e: (e['updated_at'], e['kind'], e['identity'])):
                    event_key = _event_key(event)
                    if any(r['event_key'] == event_key for r in ledger):
                        if event.get('data_ready'):
                            logger.debug("data-ready continuation already reserved: task=%s event=%s",
                                task['task_id'], event_key)
                        continue
                    if self._event_blocked_by_needs_attention(task, event_key):
                        logger.info("continuation withheld by needs_attention block: task=%s reason=%s blocked_event=%s event=%s",
                            task['task_id'], task.get('continuation_blocked_reason'),
                            task.get('continuation_blocked_event_key'), event_key)
                        continue
                    if task.get('continuation_blocked_reason') == 'continuation_needs_attention':
                        logger.info("continuation re-arming for distinct event: task=%s reason=%s blocked_event=%s new_event=%s",
                            task['task_id'], task.get('continuation_blocked_reason'),
                            task.get('continuation_blocked_event_key'), event_key)
                    if not admit:
                        return {'status': 'eligible', 'task_id': task['task_id']}
                    if profiled:
                        instruction = (
                            'BYQ trusted read-only task-ready follow-up for exact task ' + task['task_id'] + '. '
                            'First call byq_agent_run_start with role_id "quant_orchestrator" and idempotency key "task-ready-run-' + event['identity'] + '" to bind this turn. '
                            'Then follow the existing role contract: call byq_agent_authorize with action exactly "byq_research_get" before byq_research_get and with action exactly "byq_backtest_task_get" before byq_backtest_task_get, and byq_agent_audit with the same exact action and bounded outcome after each read. '
                            'Use byq_research_get to read this exact ResearchTask and byq_backtest_task_get '
                            'to read the exact BacktestTask linked to the completed ready signal below. '
                            'Exact BacktestTask ID: ' + task_id_from_signal_job(event['identity']) + '. '
                            'Do not create or update domain objects, request approvals, execute jobs, browse the web, '
                            'delegate, or access another task. Summarize only facts returned by these exact read tools. '
                            'Ready signal: ' + json.dumps(event, sort_keys=True, separators=(',', ':'))
                        )
                        receipt = self.reserve_continuation_request(task['task_id'],
                            trusted_context=trusted_context, event=event, instruction=instruction,
                            _connection=connection)
                        return self._continuation_intent(task, conversation, receipt)
                    if event.get('data_ready'):
                        # ADR-0085 P0: with NO explicit task/plan grant only a
                        # DETERMINISTIC reducer advances and notifies the user.
                        # It never starts a generic full model turn and never
                        # promises automatic research completion. The exact
                        # Backend-derived next action is persisted atomically
                        # with the durable at-most-once notification marker.
                        job = fetch_one(connection, 'SELECT * FROM signal_producer_jobs WHERE job_id=:job',
                            {'job': event['identity']})
                        if job is None:
                            continue
                        executable = _data_ready_executable(connection, task, job)
                        now = datetime.now(timezone.utc)
                        receipt = _notification_receipt(event_key, executable, now)
                        progress = _deterministic_progress(task, executable)
                        execute(connection, 'UPDATE research_tasks SET continuation_budget=:budget, '
                            'progress=:progress, continuation_blocked_reason=NULL, '
                            'continuation_blocked_event_key=NULL WHERE task_id=:task',
                            {'budget': [*ledger, receipt], 'progress': progress, 'task': task['task_id']})
                        logger.info('data-ready deterministic notification: task=%s event=%s action=%s '
                            'backtest_task=%s approval_required=%s', task['task_id'], event_key,
                            executable['next_action'], executable['backtest_task_id'],
                            executable['approval_required'])
                        return {'status': 'notified', 'task_id': task['task_id'],
                            'conversation_id': task['conversation_id'], 'event_key': event_key,
                            'executable': executable, 'receipt': receipt}
            return {'status': 'waiting'}

    def block_continuation(self, task_id: str, reason: str, *, trusted_context: dict) -> dict:
        if reason not in {'model_or_executor_unqualified', 'continuation_needs_attention'}:
            raise ValueError('invalid continuation blocker')
        with self._transaction() as connection:
            self._continuation_task(connection, task_id, trusted_context, human=False)
            event_key = TASK_WIDE_BLOCK_EVENT_KEY if reason == 'continuation_needs_attention' else None
            execute(connection, 'UPDATE research_tasks SET continuation_blocked_reason=:reason, continuation_blocked_event_key=:event WHERE task_id=:task',
                {'reason': reason, 'event': event_key, 'task': task_id})
            logger.info("continuation blocked: task=%s reason=%s event=%s", task_id, reason, event_key)
            return {'blocked_reason': reason}

    def cancel_default_continuation_v3(self, conversation_id: str, reservation_id: str, *,
            trusted_context: dict) -> dict:
        """Fence one exact v3 continuation without erasing uncertain liability."""
        owner, workspace = trusted_context.get('owner_principal'), trusted_context.get('workspace_id')
        with self._transaction() as connection:
            matches = execute(connection, '''SELECT task_id FROM research_tasks
                WHERE conversation_id=:conversation AND owner_principal=:owner AND workspace_id=:workspace
                  AND continuation_budget @> CAST(:receipt AS JSONB)''',
                {'conversation': conversation_id, 'owner': owner, 'workspace': workspace,
                 'receipt': [{'reservation_id': reservation_id}]})
            if len(matches) != 1:
                raise ValueError('exact v3 continuation reservation is unavailable')
            task, conversation = self._continuation_task(
                connection, matches[0]['task_id'], trusted_context, human=False)
            if conversation['conversation_id'] != conversation_id:
                raise ValueError('v3 cancellation requires its original conversation')
            rows = task.get('continuation_budget') or []
            row_index = next((index for index, item in enumerate(rows)
                if isinstance(item, dict) and item.get('reservation_id') == reservation_id), None)
            if row_index is None or not _is_v3_ledger_entry(rows[row_index]):
                raise ValueError('exact v3 continuation reservation is unavailable')
            row = _validate_v3_ledger_entry(rows[row_index])
            carrier = row['reservation']
            if (carrier['conversation_id'] != conversation_id
                    or carrier['task_id'] != task['task_id']
                    or carrier['owner_principal'] != task['owner_principal']
                    or carrier['workspace_id'] != task['workspace_id']):
                raise ValueError('v3 cancellation scope changed')
            if row['status'] == 'reserved':
                if row.get('dispatch_attempts', 0) != 0:
                    raise ValueError('reserved v3 continuation has an invalid dispatch count')
                row = self._cancel_v3_ledger_entry(row, datetime.now(timezone.utc).isoformat())
            elif row['status'] in {'outcome_unknown', 'accepted'}:
                row = self._cancel_v3_ledger_entry(row, datetime.now(timezone.utc).isoformat())
            else:
                # Terminal outcomes are retained exactly; this is an idempotent
                # cancel acknowledgement, never a refund or state rewrite.
                pass
            rows[row_index] = row
            execute(connection, 'UPDATE research_tasks SET continuation_budget=:budget WHERE task_id=:task',
                {'budget': rows, 'task': task['task_id']})
            return {'reservation_id': reservation_id, 'cancel_requested': True,
                'status': row['status']}

    def claim_continuation_dispatch(self, task_id: str, reservation_id: str, *, trusted_context: dict) -> dict:
        with self._transaction() as connection:
            task, conversation = self._continuation_task(connection, task_id, trusted_context, human=False)
            rows = task.get('continuation_budget') or []
            row_index = next((index for index, item in enumerate(rows)
                if isinstance(item, dict) and item.get('reservation_id') == reservation_id), None)
            row = rows[row_index] if row_index is not None else None
            now = datetime.now(timezone.utc)
            if row is not None and _is_v3_ledger_entry(row):
                row = _validate_v3_ledger_entry(row)
                carrier = row['reservation']
                if (carrier['task_id'] != task_id
                        or carrier['conversation_id'] != conversation['conversation_id']
                        or carrier['owner_principal'] != task['owner_principal']
                        or carrier['workspace_id'] != task['workspace_id']):
                    raise ValueError('v3 continuation dispatch scope changed')
                if self._continuation_permission_revoked(task):
                    revoked_at = self._continuation_revocation_timestamp(task)
                    if revoked_at is not None:
                        rows, changed = self._fence_revoked_v3_rows(task, conversation, revoked_at)
                        if changed:
                            execute(connection, 'UPDATE research_tasks SET continuation_budget=:budget '
                                'WHERE task_id=:task', {'budget': rows, 'task': task_id})
                    return {'dispatch': False}
                if (row['status'] != 'reserved' or row.get('dispatch_attempts', 0) != 0
                        or row.get('cancel_requested_at') is not None
                        or self._data_ready_blocked_reason(task, conversation) is not None
                        or self._event_blocked_by_needs_attention(task, row['event_key'])):
                    return {'dispatch': False}
                # A stale claim may predate a sibling's durable dispatch fence.
                if any(_is_v3_ledger_entry(other)
                       and _validate_v3_ledger_entry(other)['status'] in {'outcome_unknown', 'accepted'}
                       for other in rows):
                    return {'dispatch': False}
                job = fetch_one(connection, '''SELECT j.job_id, j.task_id, j.owner_principal,
                        j.workspace_id, j.status, j.result_artifact_id, j.submission_origin,
                        u.user_id AS owner_user_id, j.trace_id, j.request_hash,
                        j.submission_hash, j.idempotency_key
                    FROM signal_producer_jobs j JOIN users u ON u.username=j.owner_principal
                    WHERE j.job_id=:job AND j.task_id=:task AND j.owner_principal=:owner
                      AND j.workspace_id=:workspace FOR SHARE OF j, u''',
                    {'job': carrier['signal_job_id'], 'task': task_id,
                     'owner': task['owner_principal'], 'workspace': task['workspace_id']})
                if job is None:
                    raise ValueError('exact SignalJob is unavailable for dispatch')
                self._assert_v3_source_binding(connection, task, conversation, job, carrier)
                # The durable uncertainty is committed before Gateway may cross
                # the Runtime process boundary. No second attempt can dispatch.
                row.update(status='outcome_unknown', dispatch_attempts=1)
                rows[row_index] = row
                execute(connection, 'UPDATE research_tasks SET continuation_budget=:budget WHERE task_id=:task',
                    {'budget': rows, 'task': task_id})
                return {'dispatch': True, 'attempt': 1}
            if row is None or not _is_v2_reservation(row):
                return {'dispatch': False}
            if (self._continuation_blocked_reason(task, conversation, row) is not None
                    or row['status'] != 'reserved'
                    or row.get('run_id') is not None
                    or datetime.fromisoformat(row['expires_at']) <= now
                    or datetime.fromisoformat(row['next_attempt_at']) > now or row['dispatch_attempts'] != 0):
                return {'dispatch': False}
            row['dispatch_attempts'] += 1
            row['next_attempt_at'] = row['expires_at']
            # The uncertainty is durable before crossing the process boundary.
            # A second consumer can only reconcile this original identity.
            row['status'] = 'outcome_unknown'
            execute(connection, 'UPDATE research_tasks SET continuation_budget=:budget WHERE task_id=:task',
                {'budget': rows, 'task': task_id})
            return {'dispatch': True, 'attempt': row['dispatch_attempts']}

    @staticmethod
    def _continuation_intent(task: dict, conversation: dict, receipt: dict,
            executable: dict | None = None) -> dict:
        if _is_v3_ledger_entry(receipt):
            raise ValueError('v3 continuation reservations are not legacy intents')
        if _is_v2_reservation(receipt):
            reservation = {
                'schema_version': RESERVATION_SCHEMA_VERSION,
                'reservation_id': receipt['reservation_id'],
                'task_id': task['task_id'],
                'owner': task['owner_principal'],
                'workspace_id': task['workspace_id'],
                'expires_at': receipt['expires_at'],
                'execution_profile': receipt['execution_profile'],
                'request_limits': receipt['request_limits'],
            }
        else:
            reservation = {'schema_version': 'task-continuation-reservation.v1',
                'reservation_id': receipt['reservation_id'], 'task_id': task['task_id'],
                'owner': task['owner_principal'], 'workspace_id': task['workspace_id'],
                'token_limit': receipt['token_limit'], 'expires_at': receipt['expires_at']}
        if executable is not None:
            # ADR-0085 P0: the event/intent carries the exact Backend-derived
            # next action so no consumer re-derives the task identity.
            reservation['executable'] = executable
        return {'status': 'intent', 'task_id': task['task_id'], 'conversation_id': task['conversation_id'],
            'session_id': conversation['runtime_session_id'], 'trace_id': conversation['trace_id'],
            'may_dispatch': ResearchContinuationMixin._continuation_blocked_reason(task, conversation, receipt) is None
                and receipt.get('status') == 'reserved' and receipt.get('run_id') is None
                and (not _is_v2_reservation(receipt) or receipt.get('dispatch_attempts') == 0)
                and datetime.fromisoformat(receipt['expires_at']) > datetime.now(timezone.utc),
            'receipt': receipt, 'reservation': reservation,
            **({'executable': executable} if executable is not None else {})}

    def record_continuation_receipt(self, task_id: str, *, trusted_context: dict,
            reservation_id: str, status: str, run_id: str | None = None,
            charged_tokens: int | None = None, settlement_sha256: str | None = None,
            outcome: str | None = None, request_usage: dict | None = None,
            idempotency_key: str | None = None) -> dict:
        """Trusted accounting evidence only; never infer zero usage from errors.

        Revocation and expiry do not discard an already reserved liability.
        Disabled identities remain rejected until a bounded trusted cleanup
        path with equivalent ownership checks is separately connected.

        """
        from .research import IdempotencyConflict
        if outcome not in {None, 'completed', 'needs_attention'} or (outcome is not None and status != 'settled'):
            raise ValueError('invalid continuation outcome')
        if status not in {'accepted', 'outcome_unknown', 'settled', 'rejected'}:
            raise ValueError('invalid continuation receipt status')
        if status == 'accepted' and (not isinstance(run_id, str) or re.fullmatch(r'[0-9a-f]{32}', run_id) is None):
            raise ValueError('exact runtime identity required')
        if status != 'accepted' and run_id is not None:
            raise ValueError('run identity belongs to acceptance receipt')
        if status != 'settled' and (settlement_sha256 is not None or outcome is not None or request_usage is not None):
            raise ValueError('settlement fields require a terminal receipt')
        if status not in {'accepted', 'settled'} and charged_tokens is not None:
            raise ValueError('unconfirmed receipt cannot return budget')
        with self._transaction() as connection:
            task, conversation = self._continuation_task(
                connection, task_id, trusted_context, human=False)
            rows = task.get('continuation_budget') or []
            row_index = next((index for index, item in enumerate(rows)
                if item.get('reservation_id') == reservation_id), None)
            row = rows[row_index] if row_index is not None else None
            if row is None:
                raise ValueError('original continuation reservation required')
            if _is_v3_ledger_entry(row):
                from .research import IdempotencyConflict
                row = _validate_v3_ledger_entry(row)
                carrier = row['reservation']
                if (idempotency_key != carrier['idempotency_key']
                        or carrier['task_id'] != task_id
                        or carrier['owner_principal'] != task['owner_principal']
                        or carrier['workspace_id'] != task['workspace_id']
                        or carrier['conversation_id'] != task['conversation_id']):
                    raise ValueError('v3 continuation receipt identity does not match its reservation')
                if charged_tokens is not None:
                    raise ValueError('v3 continuation receipts do not contain cumulative token charges')
                if status in {'accepted', 'settled'}:
                    # Receipt accounting applies to the immutable source that
                    # was reserved. Do not reapply current auto-continue,
                    # options revision, cancellation, or grant expiry here.
                    self._recheck_v3_source_binding(
                        connection, task, conversation, carrier)
                if status == 'settled':
                    if request_usage is None or outcome not in {'completed', 'needs_attention'}:
                        raise ValueError('v3 terminal receipt requires request usage and outcome')
                    usage = validate_request_usage_v2(request_usage)
                    if (usage['execution_profile'] != carrier['execution_profile']
                            or usage['request_limits'] != carrier['request_limits']):
                        raise ValueError('v3 request usage does not match its source snapshot')
                    if (not isinstance(settlement_sha256, str)
                            or re.fullmatch(r'[0-9a-f]{64}', settlement_sha256) is None):
                        raise ValueError('trusted unique v3 settlement required')
                    if row['status'] == 'settled':
                        if (row.get('request_usage'), row.get('settlement_sha256'),
                                row.get('outcome')) != (usage, settlement_sha256, outcome):
                            raise IdempotencyConflict('v3 continuation settlement conflicts')
                        self._assert_v3_runtime_settlement(connection, conversation=conversation,
                            row=row, usage=usage, outcome=outcome,
                            settlement_sha256=settlement_sha256)
                        return _v3_receipt_projection(row)
                    if row['status'] not in {'accepted', 'outcome_unknown'} or row.get('run_id') is None:
                        raise IdempotencyConflict('v3 continuation settlement lacks accepted runtime evidence')
                    self._assert_v3_runtime_settlement(connection, conversation=conversation,
                        row=row, usage=usage, outcome=outcome,
                        settlement_sha256=settlement_sha256)
                    violations = exceeded_request_limits_v2(usage)
                    row.update(status='settled', request_usage=usage,
                        settlement_sha256=settlement_sha256, outcome=outcome)
                    if outcome == 'needs_attention' or violations:
                        progress = _needs_attention_progress(task, row['event_key'])
                        execute(connection, "UPDATE research_tasks SET continuation_blocked_reason='continuation_needs_attention', continuation_blocked_event_key=:event, progress=:progress WHERE task_id=:task",
                            {'event': row['event_key'], 'task': task_id, 'progress': progress})
                elif status == 'accepted':
                    if row['status'] in {'rejected', 'cancelled'}:
                        raise IdempotencyConflict('terminal v3 continuation cannot be accepted')
                    if row['status'] == 'settled':
                        if row.get('run_id') != run_id:
                            raise IdempotencyConflict('settled v3 continuation receipt conflicts')
                        return _v3_receipt_projection(row)
                    if row.get('run_id') not in {None, run_id}:
                        raise IdempotencyConflict('v3 continuation runtime identity conflicts')
                    if row['status'] not in {'outcome_unknown', 'accepted'}:
                        raise IdempotencyConflict('v3 acceptance lacks the durable dispatch fence')
                    row.update(status='accepted', run_id=run_id)
                elif status == 'outcome_unknown':
                    if row['status'] in {'accepted', 'settled'}:
                        return _v3_receipt_projection(row)
                    if row['status'] in {'rejected', 'cancelled'}:
                        raise IdempotencyConflict('terminal v3 continuation cannot become unknown')
                    if row['status'] == 'reserved':
                        row.update(status='outcome_unknown', dispatch_attempts=1)
                    elif row['status'] != 'outcome_unknown':
                        raise IdempotencyConflict('v3 continuation outcome is not reconcilable')
                elif status == 'rejected':
                    if row['status'] == 'rejected':
                        return _v3_receipt_projection(row)
                    # Dispatch is durably fenced before crossing the Runtime
                    # boundary. An absent run_id is not authoritative proof
                    # that no process started, so preserve the liability.
                    raise IdempotencyConflict(
                        'v3 dispatch cannot be rejected without exact no-start evidence')
                rows[row_index] = row
                execute(connection, 'UPDATE research_tasks SET continuation_budget=:budget WHERE task_id=:task',
                    {'budget': rows, 'task': task_id})
                return _v3_receipt_projection(row)
            if idempotency_key is not None:
                raise ValueError('legacy continuation receipts cannot contain v3 idempotency keys')
            if _is_v2_reservation(row):
                if charged_tokens is not None:
                    raise ValueError('v2 continuation receipts do not contain cumulative token charges')
                if status == 'settled':
                    if request_usage is None or outcome not in {'completed', 'needs_attention'}:
                        raise ValueError('v2 terminal receipt requires request usage and outcome')
                    usage = validate_request_usage(request_usage)
                    if (usage['execution_profile'] != row['execution_profile']
                            or usage['request_limits'] != row['request_limits']):
                        raise ValueError('request usage does not match the reserved profile')
                    if not isinstance(settlement_sha256, str) or re.fullmatch(r'[0-9a-f]{64}', settlement_sha256) is None:
                        raise ValueError('trusted unique settlement required')
                    if row['status'] == 'settled':
                        if (row.get('request_usage'), row.get('settlement_sha256'), row.get('outcome')) != (
                                usage, settlement_sha256, outcome):
                            raise IdempotencyConflict('continuation settlement conflicts')
                        return row
                    if row['status'] == 'rejected':
                        raise IdempotencyConflict('rejected continuation cannot be settled')
                    violations = exceeded_request_limits(usage)
                    row.update(status='settled', request_usage=usage,
                        settlement_sha256=settlement_sha256, outcome=outcome,
                        exceeded_limits=violations)
                    if outcome == 'needs_attention' or violations:
                        progress = _needs_attention_progress(task, row['event_key'])
                        execute(connection, "UPDATE research_tasks SET continuation_blocked_reason='continuation_needs_attention', continuation_blocked_event_key=:event, progress=:progress WHERE task_id=:task",
                            {'event': row['event_key'], 'task': task_id, 'progress': progress})
                elif status == 'accepted':
                    if row['status'] == 'rejected':
                        raise IdempotencyConflict('rejected continuation cannot be accepted')
                    if row['run_id'] is not None and row['run_id'] != run_id:
                        raise IdempotencyConflict('continuation runtime identity conflicts')
                    if row['status'] == 'settled':
                        if row['run_id'] != run_id:
                            raise IdempotencyConflict('settled continuation receipt conflicts')
                        return row
                    row.update(status='accepted', run_id=run_id)
                elif status == 'rejected':
                    attempts = row.get('dispatch_attempts', 0)
                    if row['run_id'] is not None or row['status'] in {'accepted', 'settled'}:
                        raise IdempotencyConflict('submitted continuation cannot be rejected')
                    if row['status'] == 'rejected':
                        if attempts not in {0, 1}:
                            raise IdempotencyConflict('rejected continuation dispatch count conflicts')
                        return row
                    if not ((row['status'] == 'reserved' and attempts == 0)
                            or (row['status'] == 'outcome_unknown' and attempts == 1)):
                        raise IdempotencyConflict('submitted continuation cannot be rejected')
                    row['status'] = 'rejected'
                elif row['status'] != 'settled':
                    row['status'] = 'outcome_unknown'
                execute(connection, 'UPDATE research_tasks SET continuation_budget = :budget WHERE task_id = :task',
                    {'budget': rows, 'task': task_id})
                return row

            if request_usage is not None:
                raise ValueError('legacy continuation receipts cannot contain request usage')
            if status == 'settled':
                if type(charged_tokens) is not int or charged_tokens < 0:
                    raise ValueError('exact nonnegative charge required')
                if not isinstance(settlement_sha256, str) or re.fullmatch(r'[0-9a-f]{64}', settlement_sha256) is None:
                    raise ValueError('trusted unique settlement required')
            elif status == 'accepted':
                # Historical charge facts may be bound to the exact attempt;
                # they never reopen or refund a legacy reservation.
                if charged_tokens is not None and (type(charged_tokens) is not int or charged_tokens < 0):
                    raise ValueError('exact nonnegative charge required')
                if settlement_sha256 is not None:
                    raise ValueError('settlement belongs to a settled receipt')
            elif charged_tokens is not None or settlement_sha256 is not None:
                raise ValueError('unconfirmed receipt cannot return budget')
            if status == 'accepted':
                if row['run_id'] is not None and row['run_id'] != run_id:
                    raise IdempotencyConflict('continuation runtime identity conflicts')
                if row['status'] == 'settled':
                    if row['run_id'] != run_id:
                        raise IdempotencyConflict('settled continuation receipt conflicts')
                    return row
                if charged_tokens is not None:
                    if row.get('charged_tokens') is not None and row['charged_tokens'] != charged_tokens:
                        raise IdempotencyConflict('continuation charge conflicts')
                    row['charged_tokens'] = charged_tokens
                row.update(status='accepted', run_id=run_id)
            elif status == 'rejected':
                if row['run_id'] is not None or row['status'] == 'settled':
                    raise IdempotencyConflict('accepted continuation cannot be rejected')
                row['status'] = 'reserved'
            elif status == 'outcome_unknown':
                if row['status'] != 'settled':
                    row['status'] = status
            else:
                if charged_tokens > row['token_limit']:
                    raise ValueError('settlement exceeds original reservation')
                if row['status'] == 'settled':
                    if (row['charged_tokens'], row['settlement_sha256'], row.get('outcome')) != (charged_tokens, settlement_sha256, outcome):
                        raise IdempotencyConflict('continuation settlement conflicts')
                    return row
                row.update(status='settled', charged_tokens=charged_tokens, settlement_sha256=settlement_sha256, outcome=outcome)
                if outcome == 'needs_attention':
                    # ADR-0085 P0: the ResearchTask structured progress/blocker
                    # and its Product projection are updated atomically with the
                    # budget settlement in the SAME transaction. A conversation
                    # may stay active, but the task now carries the exact
                    # blocking reason and event identity.
                    progress = _needs_attention_progress(task, row['event_key'])
                    execute(connection, "UPDATE research_tasks SET continuation_blocked_reason='continuation_needs_attention', continuation_blocked_event_key=:event, progress=:progress WHERE task_id=:task",
                        {'event': row['event_key'], 'task': task_id, 'progress': progress})
                    logger.info("continuation settled needs_attention: task=%s event=%s reservation=%s",
                        task_id, row['event_key'], reservation_id)
            execute(connection, 'UPDATE research_tasks SET continuation_budget = :budget WHERE task_id = :task',
                {'budget': rows, 'task': task_id})
            return row
