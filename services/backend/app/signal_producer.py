"""Durable BYQ signal-production jobs and trusted coordinator (ADR-0023)."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any, Protocol

from sqlalchemy.exc import SQLAlchemyError

from packages.contracts.bars_frame import (
    encode_bars_frame, encode_research_frame, frame_raw_rows, frame_research_rows, frame_row_count,
    is_bars_frame,
)

from .backtest import normalize_signal_snapshot, signal_snapshot_content_sha256
from .db import PgStoreMixin, execute, fetch_one
from .market_plan import aggregate_market_readiness
from .market_readiness import MarketReadinessVersionChanged
from .research import ResearchStore


SIGNAL_JOB_SCHEMA_VERSION = "signal-producer-job-v1"
EXECUTION_PROFILE = "byq-signal-python-v1"
RUNTIME_LOCK = "python-3.13/pandas-2.3.3/numpy-2.3.3"
MAX_JOB_BYTES = 32 * 1024 * 1024
_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{2,127}$")
_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
_SUBMISSION_ORIGIN_SCHEMA = "signal-job-submission-origin.v1"
_AGENT_SUBMISSION_ORIGIN_SCHEMA = "signal-job-submission-origin.v2"
_SUBMISSION_ORIGIN_FIELDS = frozenset({
    "schema_version", "kind", "user_id", "owner_principal", "workspace_id",
    "task_id", "conversation_id",
})
_AGENT_SUBMISSION_ORIGIN_FIELDS = frozenset({
    "schema_version", "kind", "action", "authorization_decision", "user_id",
    "owner_principal", "workspace_id", "task_id", "conversation_id", "actor_principal",
    "session_id", "trace_id", "dsh_run_id", "root_run_id", "runtime_boot_id",
    "native_root_session_id", "native_agent_session_id", "native_parent_session_id",
    "origin", "depth", "agent_run_id", "role_id", "mcp_request_id", "idempotency_key",
    "arguments_sha256", "event_sha256", "policy_snapshot_sha256",
})
_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_UUID4 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_AGENT_RUN_ID = re.compile(r"^agent_run_[0-9a-f]{32}$")
_SECRET_FRAGMENTS = (
    "token", "password", "secret", "apikey", "accesskey", "privatekey",
    "credential", "authorization",
)

logger = logging.getLogger(__name__)


class SignalProducerError(RuntimeError):
    pass


class SignalProducerNotFound(SignalProducerError):
    pass


class SignalProducerConflict(SignalProducerError):
    pass


class SignalProducerPersistenceError(SignalProducerError):
    pass


class SignalExecutionFailure(SignalProducerError):
    def __init__(self, error_code: str, detail: str) -> None:
        super().__init__(detail)
        self.error_code = error_code


class SandboxExecutor(Protocol):
    def execute(self, payload: dict[str, object], *, timeout_seconds: float) -> dict[str, object]: ...


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(value: object) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise ValueError("signal producer input must be finite JSON") from error


def _reject_secrets(value: object) -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            compact = "".join(character for character in str(key).lower() if character.isalnum())
            if any(fragment in compact for fragment in _SECRET_FRAGMENTS):
                raise ValueError("signal producer input must not contain credential fields")
            _reject_secrets(nested)
    elif isinstance(value, list):
        for nested in value:
            _reject_secrets(nested)


def _identifier(value: object, field: str) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value.strip()) is None:
        raise ValueError(f"{field} has invalid format")
    return value.strip()


def _text(value: object, field: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ValueError(f"{field} must be a non-empty string of at most {maximum} characters")
    return value.strip()


def _submission_origin(
    value: object, *, owner: str, task: str, workspace: str | None = None,
    allow_authorized_agent: bool = False,
) -> dict[str, object] | None:
    """Validate a closed, non-secret admission fact stored on a Job."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("signal submission origin has invalid fields")
    if (set(value) == _SUBMISSION_ORIGIN_FIELDS
            and value.get("schema_version") == _SUBMISSION_ORIGIN_SCHEMA
            and value.get("kind") == "authenticated_human"):
        normalized: dict[str, object] = {
            "schema_version": _SUBMISSION_ORIGIN_SCHEMA,
            "kind": "authenticated_human",
            "user_id": _identifier(value.get("user_id"), "origin.user_id"),
            "owner_principal": _text(value.get("owner_principal"), "origin.owner_principal", 128),
            "workspace_id": _identifier(value.get("workspace_id"), "origin.workspace_id"),
            "task_id": _identifier(value.get("task_id"), "origin.task_id"),
            "conversation_id": _identifier(value.get("conversation_id"), "origin.conversation_id"),
        }
    elif (allow_authorized_agent and set(value) == _AGENT_SUBMISSION_ORIGIN_FIELDS
          and value.get("schema_version") == _AGENT_SUBMISSION_ORIGIN_SCHEMA
          and value.get("kind") == "authorized_agent"):
        string_fields = {
            "action": "byq_backtest_task_create",
            "authorization_decision": "allowed",
        }
        normalized = {"schema_version": _AGENT_SUBMISSION_ORIGIN_SCHEMA, "kind": "authorized_agent"}
        for field, expected in string_fields.items():
            if value.get(field) != expected:
                raise ValueError("authorized Agent submission origin is unsupported")
            normalized[field] = expected
        for field in ("user_id", "workspace_id", "task_id", "conversation_id"):
            normalized[field] = _identifier(value.get(field), f"origin.{field}")
        for field in ("owner_principal", "actor_principal", "session_id", "trace_id", "dsh_run_id", "role_id"):
            normalized[field] = _text(value.get(field), f"origin.{field}", 128)
        normalized["idempotency_key"] = _text(value.get("idempotency_key"), "origin.idempotency_key", 128)
        for field in ("root_run_id", "runtime_boot_id", "mcp_request_id"):
            item = value.get(field)
            if not isinstance(item, str) or _HEX32.fullmatch(item) is None:
                raise ValueError(f"origin.{field} must be 32 lowercase hexadecimal characters")
            normalized[field] = item
        for field in ("arguments_sha256", "event_sha256", "policy_snapshot_sha256"):
            item = value.get(field)
            if not isinstance(item, str) or _SHA256.fullmatch(item) is None:
                raise ValueError(f"origin.{field} must be 64 lowercase hexadecimal characters")
            normalized[field] = item
        for field in ("native_root_session_id", "native_agent_session_id"):
            item = value.get(field)
            if not isinstance(item, str) or _UUID4.fullmatch(item) is None:
                raise ValueError(f"origin.{field} must be a lowercase UUIDv4 session id")
            normalized[field] = item
        parent = value.get("native_parent_session_id")
        if parent is not None and (not isinstance(parent, str) or _UUID4.fullmatch(parent) is None):
            raise ValueError("origin.native_parent_session_id must be null or a lowercase UUIDv4 session id")
        normalized["native_parent_session_id"] = parent
        if value.get("origin") not in {"root", "subagent"}:
            raise ValueError("origin.origin is invalid")
        depth = value.get("depth")
        if type(depth) is not int or (value["origin"] == "root" and depth != 0) or (
                value["origin"] == "subagent" and depth != 1):
            raise ValueError("origin.depth does not match its native Agent lineage")
        if (value["origin"] == "root" and (parent is not None
                or value["native_agent_session_id"] != value["native_root_session_id"])
                or value["origin"] == "subagent" and parent is None):
            raise ValueError("authorized Agent submission origin has invalid native lineage")
        agent_run_id = value.get("agent_run_id")
        if not isinstance(agent_run_id, str) or _AGENT_RUN_ID.fullmatch(agent_run_id) is None:
            raise ValueError("origin.agent_run_id has invalid format")
        normalized["origin"] = value["origin"]
        normalized["depth"] = depth
        normalized["agent_run_id"] = agent_run_id
    else:
        raise ValueError("signal submission origin is unsupported")
    if (normalized["owner_principal"] != owner or normalized["task_id"] != task
            or (workspace is not None and normalized["workspace_id"] != workspace)):
        raise ValueError("signal submission origin does not match the trusted Job scope")
    return normalized


def _assert_submission_origin_binding(connection, origin: dict[str, object] | None) -> None:
    """Bind the immutable origin snapshot to the existing task/conversation graph."""
    if origin is None:
        return
    agent_origin = origin["kind"] == "authorized_agent"
    row = fetch_one(connection, """SELECT t.task_id, t.owner_principal, t.workspace_id,
            t.conversation_id, u.user_id, c.runtime_session_id, c.trace_id
        FROM research_tasks t
        JOIN users u ON u.username=t.owner_principal
        JOIN workspaces w ON w.workspace_id=t.workspace_id AND w.owner_user_id=u.user_id
        JOIN product_conversations c ON c.conversation_id=t.conversation_id
          AND c.owner_principal=t.owner_principal AND c.workspace_id=t.workspace_id
        WHERE t.task_id=:task AND t.owner_principal=:owner AND t.workspace_id=:workspace
          AND t.conversation_id=:conversation AND u.user_id=:user
          AND (NOT :agent_origin OR (c.runtime_session_id=:session AND c.trace_id=:trace))
        FOR SHARE OF t, u, w, c""",
        {"task": origin["task_id"], "owner": origin["owner_principal"],
         "workspace": origin["workspace_id"], "conversation": origin["conversation_id"],
         "user": origin["user_id"], "agent_origin": agent_origin,
         "session": origin.get("session_id"), "trace": origin.get("trace_id")})
    if row is None:
        raise ValueError("signal submission origin is not bound to the exact Product task")


def prepare_signal_job_input(
    *,
    strategy_version_artifact_id: str,
    strategy_version_id: str,
    source_fingerprint: str,
    script: str,
    stock_pool_snapshot_id: str,
    stock_pool_id: str,
    membership_fingerprint: str,
    symbols: list[str],
    bars: list[dict[str, object]],
    parameters: dict[str, object],
    execution: dict[str, object],
    order_quantity: int,
    data_readiness: dict[str, object] | None = None,
    research_bars: list[dict[str, object]] | None = None,
    research_multipliers: list[float] | None = None,
    corporate_actions: list[dict[str, object]] | None = None,
    benchmark: list[dict[str, object]] | None = None,
    declared: dict[str, object] | None = None,
    index_valuation_proof: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build the secret-free immutable document handed to the coordinator.

    The frozen bar panel is stored once as a deterministic ``bars_frame.v1``
    columnar encoding (ADR-0023 bounded input): the raw execution panel plus the
    per-row adjustment multiplier from which the adjusted research view is
    reconstructed. This replaces the redundant ``bars``/``research_bars`` row
    lists that overflowed the 32 MiB envelope.
    """
    research = research_bars if research_bars is not None else bars
    document: dict[str, object] = {
        "schema_version": SIGNAL_JOB_SCHEMA_VERSION,
        "profile": EXECUTION_PROFILE,
        "runtime_lock": RUNTIME_LOCK,
        "strategy": {
            "strategy_version_artifact_id": strategy_version_artifact_id,
            "strategy_version_id": strategy_version_id,
            "source_fingerprint": source_fingerprint,
            "script": script,
        },
        "universe": {
            "universe_id": stock_pool_id,
            "version_id": stock_pool_snapshot_id,
            "membership_fingerprint": membership_fingerprint,
            "symbols": sorted(symbols),
        },
        "bars_frame": encode_bars_frame(
            bars=list(bars), research_bars=list(research), multipliers=research_multipliers,
        ),
        "corporate_actions": corporate_actions or [],
        "benchmark": benchmark or [],
        "declared": declared or {},
        "parameters": parameters,
        "execution": execution,
        "order_quantity": order_quantity,
    }
    if data_readiness is not None:
        document["data_readiness"] = data_readiness
    if index_valuation_proof is not None:
        document["index_valuation_proof"] = index_valuation_proof
    _reject_secrets(document)
    encoded = _canonical(document)
    if len(encoded) > MAX_JOB_BYTES:
        raise ValueError("signal producer input exceeds 32 MiB")
    document["input_sha256"] = hashlib.sha256(encoded).hexdigest()
    return document


class SignalJobStore(PgStoreMixin):
    SCHEMA_DDL: list[str] = [
        """
        CREATE TABLE IF NOT EXISTS signal_producer_jobs (
            job_id TEXT PRIMARY KEY,
            owner_principal TEXT NOT NULL,
            task_id TEXT NOT NULL REFERENCES research_tasks(task_id),
            experiment_id TEXT REFERENCES experiments(experiment_id),
            strategy_version_artifact_id TEXT NOT NULL REFERENCES artifacts(artifact_id),
            stock_pool_snapshot_id TEXT NOT NULL REFERENCES stock_pool_snapshots(snapshot_id),
            status TEXT NOT NULL,
            input_json JSONB NOT NULL,
            input_sha256 TEXT NOT NULL,
            trace_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            result_artifact_id TEXT REFERENCES artifacts(artifact_id),
            error_code TEXT,
            error_detail TEXT,
            created_at TIMESTAMPTZ NOT NULL,
            started_at TIMESTAMPTZ,
            finished_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS signal_producer_jobs_idempotency
            ON signal_producer_jobs(owner_principal, idempotency_key)
        """,
        """
        CREATE INDEX IF NOT EXISTS signal_producer_jobs_queue
            ON signal_producer_jobs(status, created_at)
        """,
        """ALTER TABLE signal_producer_jobs ALTER COLUMN input_json DROP NOT NULL""",
        """ALTER TABLE signal_producer_jobs ALTER COLUMN input_sha256 DROP NOT NULL""",
        """ALTER TABLE signal_producer_jobs ADD COLUMN IF NOT EXISTS preparation_json JSONB""",
        """ALTER TABLE signal_producer_jobs ADD COLUMN IF NOT EXISTS requirement_json JSONB""",
        """ALTER TABLE signal_producer_jobs ADD COLUMN IF NOT EXISTS requirement_plan_json JSONB""",
        """ALTER TABLE signal_producer_jobs ADD COLUMN IF NOT EXISTS readiness_json JSONB""",
        """ALTER TABLE signal_producer_jobs ADD COLUMN IF NOT EXISTS ready_input_sha256 TEXT""",
        """ALTER TABLE signal_producer_jobs ADD COLUMN IF NOT EXISTS submission_hash TEXT""",
        """ALTER TABLE signal_producer_jobs ADD COLUMN IF NOT EXISTS submission_origin JSONB""",
        """ALTER TABLE signal_producer_jobs ADD COLUMN IF NOT EXISTS auto_execution_authorization JSONB""",
        """ALTER TABLE signal_producer_jobs ADD COLUMN IF NOT EXISTS auto_execution_finished BOOLEAN NOT NULL DEFAULT FALSE""",
        """ALTER TABLE signal_producer_jobs ADD COLUMN IF NOT EXISTS auto_execution_checked_at TIMESTAMPTZ""",
        """CREATE UNIQUE INDEX IF NOT EXISTS signal_producer_jobs_agent_request
            ON signal_producer_jobs ((submission_origin->>'mcp_request_id'))
            WHERE submission_origin->>'kind'='authorized_agent'""",
    ]

    def __init__(self, database_url: str | None = None) -> None:
        try:
            super().__init__(database_url)
        except SQLAlchemyError as error:
            raise SignalProducerPersistenceError("signal producer storage is unavailable") from error

    @classmethod
    def from_env(cls) -> "SignalJobStore":
        return cls()

    def create(
        self,
        *,
        owner_principal: object,
        task_id: object,
        experiment_id: object | None,
        strategy_version_artifact_id: object,
        stock_pool_snapshot_id: object,
        input_document: dict[str, object],
        trace_id: object,
        idempotency_key: object,
        submission_origin: object | None = None,
    ) -> dict[str, object]:
        owner = _text(owner_principal, "owner_principal", 128)
        task = _identifier(task_id, "task_id")
        experiment = None if experiment_id is None else _identifier(experiment_id, "experiment_id")
        strategy = _identifier(strategy_version_artifact_id, "strategy_version_artifact_id")
        snapshot = _identifier(stock_pool_snapshot_id, "stock_pool_snapshot_id")
        trace = _text(trace_id, "trace_id", 128)
        idempotency = _text(idempotency_key, "idempotency_key", 128)
        origin = _submission_origin(submission_origin, owner=owner, task=task)
        if input_document.get("schema_version") != SIGNAL_JOB_SCHEMA_VERSION:
            raise ValueError("unsupported signal producer input schema")
        _reject_secrets(input_document)
        encoded = _canonical(input_document)
        if len(encoded) > MAX_JOB_BYTES:
            raise ValueError("signal producer input exceeds 32 MiB")
        input_sha256 = str(input_document.get("input_sha256", ""))
        without_identity = dict(input_document)
        without_identity.pop("input_sha256", None)
        if input_sha256 != hashlib.sha256(_canonical(without_identity)).hexdigest():
            raise ValueError("signal producer input identity does not match content")
        request = {
            "owner_principal": owner,
            "task_id": task,
            "experiment_id": experiment,
            "strategy_version_artifact_id": strategy,
            "stock_pool_snapshot_id": snapshot,
            "input_sha256": input_sha256,
            "trace_id": trace,
        }
        request_hash = hashlib.sha256(_canonical(request)).hexdigest()
        with self._transaction() as connection:
            existing = fetch_one(
                connection,
                """SELECT * FROM signal_producer_jobs
                   WHERE owner_principal = :owner AND idempotency_key = :idempotency_key""",
                {"owner": owner, "idempotency_key": idempotency},
            )
            if existing is not None:
                if (existing["request_hash"] != request_hash
                        or existing.get("submission_origin") != origin):
                    raise SignalProducerConflict("signal job idempotency key was reused")
                return self._public_row(existing)
            _assert_submission_origin_binding(connection, origin)
            now = _now()
            job_id = f"signaljob_{uuid.uuid4().hex}"
            execute(
                connection,
                """INSERT INTO signal_producer_jobs
                   (job_id, owner_principal, task_id, experiment_id,
                    strategy_version_artifact_id, stock_pool_snapshot_id, status,
                    input_json, input_sha256, trace_id, idempotency_key, request_hash,
                    created_at, updated_at, submission_origin)
                   VALUES (:job_id, :owner, :task_id, :experiment_id, :strategy,
                           :snapshot, 'queued', :input_json, :input_sha256, :trace_id,
                           :idempotency_key, :request_hash, :created_at, :updated_at, :submission_origin)""",
                {
                    "job_id": job_id, "owner": owner, "task_id": task,
                    "experiment_id": experiment, "strategy": strategy, "snapshot": snapshot,
                    "input_json": input_document, "input_sha256": input_sha256,
                    "trace_id": trace, "idempotency_key": idempotency,
                    "request_hash": request_hash, "created_at": now, "updated_at": now,
                    "submission_origin": origin,
                },
            )
        return self.get(job_id, trusted_owner=owner)

    def submit_waiting(
        self, *, command: dict[str, object], purpose: str, trusted_owner: str, trusted_workspace: str,
        trace_id: str, idempotency_key: object, prepare: Callable[[], dict[str, object]],
        record_reference: Callable[..., object], submission_origin: object | None = None,
        submission_origin_factory: Callable[[Any, dict[str, object] | None, dict[str, Any] | None], object] | None = None,
        auto_execution_authorization: Callable[[], dict] | None = None,
    ) -> dict[str, object]:
        """Serialize one original command; accept job and reference atomically."""
        owner = _text(trusted_owner, "owner_principal", 128)
        workspace = _identifier(trusted_workspace, "workspace_id")
        key = _text(idempotency_key, "idempotency_key", 128)
        if purpose not in {"signal_producer", "backtest_task"}:
            raise ValueError("signal submission purpose is invalid")
        if submission_origin is not None and submission_origin_factory is not None:
            raise ValueError("signal submission must use one trusted origin source")
        task_id = _identifier(command.get("task_id"), "task_id")
        origin = None if submission_origin_factory is not None else _submission_origin(
            submission_origin, owner=owner, task=task_id, workspace=workspace)
        _reject_secrets(command)
        encoded = _canonical({"version": 1, "owner": owner, "workspace": workspace,
                              "purpose": purpose, "command": command})
        if len(encoded) > MAX_JOB_BYTES:
            raise ValueError("signal submission exceeds maximum size")
        submission_hash = hashlib.sha256(encoded).hexdigest()
        with self._transaction() as connection:
            execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))",
                    {"scope": f"signal-submission|{owner}|{key}"})
            existing = fetch_one(connection, """SELECT * FROM signal_producer_jobs
                WHERE owner_principal=:owner AND idempotency_key=:key""", {"owner": owner, "key": key})
            if existing is not None:
                if submission_origin_factory is not None:
                    origin = _submission_origin(submission_origin_factory(connection, None, existing),
                        owner=owner, task=task_id, workspace=workspace, allow_authorized_agent=True)
                if (existing.get("workspace_id") != workspace
                        or existing.get("submission_hash") != submission_hash
                        or existing.get("submission_origin") != origin):
                    raise SignalProducerConflict("signal submission identity conflicts; use original receipt lookup")
                return self._public_row(existing)
            if submission_origin_factory is not None:
                # Authorization and origin proof are checked before potentially
                # expensive Product preparation, under the same acceptance Tx.
                origin = _submission_origin(submission_origin_factory(connection, None, None),
                    owner=owner, task=task_id, workspace=workspace, allow_authorized_agent=True)
                if origin is None:
                    raise ValueError("authorized Agent submission origin is required")
            prepared = prepare()
            prepared_task = prepared.get("task")
            if (not isinstance(prepared_task, dict)
                    or prepared_task.get("task_id") != command.get("task_id")
                    or (origin is not None
                        and prepared_task.get("conversation_id") != origin["conversation_id"])):
                raise ValueError("signal submission origin does not match the prepared Product task")
            if submission_origin_factory is not None:
                if prepared_task.get("conversation_id") != origin["conversation_id"]:
                    raise ValueError("authorized Agent origin does not match the prepared Product task")
            job = self.create_waiting(
                owner_principal=owner, task_id=prepared["task"]["task_id"],
                experiment_id=command.get("experiment_id"),
                strategy_version_artifact_id=prepared["version"]["artifact_id"],
                stock_pool_snapshot_id=prepared["pool_snapshot"]["snapshot_id"],
                preparation=prepared["preparation"], requirement=prepared["requirement"],
                requirement_plan=prepared.get("requirement_plan"),
                readiness=prepared["readiness"], trace_id=trace_id, idempotency_key=key, connection=connection,
                submission_origin=origin, _allow_authorized_agent_origin=submission_origin_factory is not None,
            )
            record_reference(connection, prepared["pool_snapshot"]["snapshot_id"], domain="signal_producer",
                             reference_id=job["job_id"], trusted_owner=owner)
            if auto_execution_authorization is not None:
                authorization = auto_execution_authorization()
                if not origin or origin.get("kind") != "authorized_agent" or not authorization:
                    raise ValueError("explicit backtest execution requires signed Agent authorization")
                execute(connection, """UPDATE signal_producer_jobs SET submission_hash=:hash,
                    status='waiting_for_approval', auto_execution_authorization=CAST(:authorization AS JSONB)
                    WHERE job_id=:id""", {"hash": submission_hash, "id": job["job_id"],
                    "authorization": json.dumps(authorization)})
                job["status"] = "waiting_for_approval"
            else:
                execute(connection, "UPDATE signal_producer_jobs SET submission_hash=:hash WHERE job_id=:id",
                        {"hash": submission_hash, "id": job["job_id"]})
            return job

    def create_waiting(
        self, *, owner_principal: object, task_id: object, experiment_id: object | None,
        strategy_version_artifact_id: object, stock_pool_snapshot_id: object,
        preparation: dict[str, object], requirement: dict[str, object],
        readiness: dict[str, object], trace_id: object, idempotency_key: object,
        requirement_plan: dict[str, object] | None = None,
        connection=None, submission_origin: object | None = None,
        _allow_authorized_agent_origin: bool = False,
    ) -> dict[str, object]:
        owner = _text(owner_principal, "owner_principal", 128)
        task = _identifier(task_id, "task_id")
        experiment = None if experiment_id is None else _identifier(experiment_id, "experiment_id")
        strategy = _identifier(strategy_version_artifact_id, "strategy_version_artifact_id")
        snapshot = _identifier(stock_pool_snapshot_id, "stock_pool_snapshot_id")
        trace = _text(trace_id, "trace_id", 128)
        idempotency = _text(idempotency_key, "idempotency_key", 128)
        origin = _submission_origin(submission_origin, owner=owner, task=task,
            allow_authorized_agent=_allow_authorized_agent_origin)
        if requirement_plan is not None and not isinstance(requirement_plan, dict):
            raise ValueError("signal requirement plan must be an object")
        _reject_secrets(preparation)
        request_document: dict[str, object] = {
            "owner_principal": owner, "task_id": task, "experiment_id": experiment,
            "strategy_version_artifact_id": strategy, "stock_pool_snapshot_id": snapshot,
            "preparation": preparation, "requirement": requirement, "trace_id": trace,
        }
        if requirement_plan is not None:
            request_document["requirement_plan"] = requirement_plan
        request_hash = hashlib.sha256(_canonical(request_document)).hexdigest()
        with (self._transaction() if connection is None else nullcontext(connection)) as connection:
            existing = fetch_one(connection, """SELECT * FROM signal_producer_jobs
                WHERE owner_principal=:owner AND idempotency_key=:key""",
                {"owner": owner, "key": idempotency})
            if existing is not None:
                if (existing["request_hash"] != request_hash
                        or existing.get("submission_origin") != origin):
                    raise SignalProducerConflict("signal job idempotency key was reused")
                return self._public_row(existing)
            _assert_submission_origin_binding(connection, origin)
            now, job_id = _now(), f"signaljob_{uuid.uuid4().hex}"
            execute(connection, """INSERT INTO signal_producer_jobs
                (job_id, owner_principal, task_id, experiment_id,
                 strategy_version_artifact_id, stock_pool_snapshot_id, status,
                 preparation_json, requirement_json, requirement_plan_json, readiness_json, trace_id,
                 idempotency_key, request_hash, created_at, updated_at, submission_origin)
                VALUES (:job_id,:owner,:task,:experiment,:strategy,:snapshot,'waiting_for_data',
                        :preparation,:requirement,:requirement_plan,:readiness,:trace,:key,:request_hash,:now,:now,:submission_origin)""",
                {"job_id": job_id, "owner": owner, "task": task, "experiment": experiment,
                 "strategy": strategy, "snapshot": snapshot, "preparation": preparation,
                 "requirement": requirement, "requirement_plan": requirement_plan,
                 "readiness": readiness, "trace": trace,
                 "key": idempotency, "request_hash": request_hash, "now": now,
                 "submission_origin": origin})
            return self._public_row(fetch_one(connection, "SELECT * FROM signal_producer_jobs WHERE job_id=:id", {"id": job_id}))

    def list_waiting(self, *, limit: int = 20) -> list[dict[str, object]]:
        rows = self._execute("""SELECT j.* FROM signal_producer_jobs j
            WHERE j.status='waiting_for_data' AND EXISTS (
                SELECT 1 FROM workspaces w JOIN workspace_memberships m ON m.workspace_id=w.workspace_id
                JOIN users u ON u.user_id=m.user_id
                WHERE w.workspace_id=j.workspace_id AND u.username=j.owner_principal
                  AND w.status='active' AND w.kind='personal'
                  AND m.status='active' AND u.status='active' AND m.role='owner')
            ORDER BY j.created_at, j.job_id LIMIT :limit""", {"limit": limit})
        return [dict(row) for row in rows]

    def update_readiness(self, job_id: str, readiness: dict[str, object]) -> None:
        self._execute("""UPDATE signal_producer_jobs SET readiness_json=:readiness, updated_at=:now
            WHERE job_id=:job_id AND status='waiting_for_data'""",
            {"job_id": job_id, "readiness": readiness, "now": _now()})

    def promote_ready(self, job_id: str, input_document: dict[str, object], ready_input_sha256: str) -> dict[str, object]:
        input_sha256 = str(input_document.get("input_sha256") or "")
        without_identity = dict(input_document)
        without_identity.pop("input_sha256", None)
        if input_sha256 != hashlib.sha256(_canonical(without_identity)).hexdigest():
            raise ValueError("signal producer input identity does not match content")
        with self._transaction() as connection:
            row = fetch_one(connection, "SELECT status FROM signal_producer_jobs WHERE job_id=:job_id FOR UPDATE",
                            {"job_id": job_id})
            if row is None:
                raise SignalProducerNotFound("signal producer job not found")
            if row["status"] != "waiting_for_data":
                return self.get(job_id)
            execute(connection, """UPDATE signal_producer_jobs SET status='queued', input_json=:input,
                input_sha256=:input_sha, ready_input_sha256=:ready_sha, updated_at=:now
                WHERE job_id=:job_id""",
                {"job_id": job_id, "input": input_document, "input_sha": input_sha256,
                 "ready_sha": ready_input_sha256, "now": _now()})
        return self.get(job_id)

    def find_submission(
        self, task_id: object, idempotency_key: object, *, trusted_owner: str, trusted_workspace: str,
    ) -> dict[str, object] | None:
        """Exact shared signal identity without loading preparation or input data."""
        task = _identifier(task_id, "task_id")
        key = _text(idempotency_key, "idempotency_key", 128)
        row = self._fetch_one(
            """SELECT job_id,status FROM signal_producer_jobs
               WHERE owner_principal=:owner AND workspace_id=:workspace
                 AND task_id=:task AND idempotency_key=:key""",
            {"owner": trusted_owner, "workspace": trusted_workspace, "task": task, "key": key},
        )
        return dict(row) if row is not None else None

    def get(self, job_id: object, *, trusted_owner: str | None = None) -> dict[str, object]:
        identity = _identifier(job_id, "job_id")
        row = self._fetch_one(
            "SELECT * FROM signal_producer_jobs WHERE job_id = :job_id", {"job_id": identity}
        )
        if row is None or (trusted_owner is not None and row["owner_principal"] != trusted_owner):
            raise SignalProducerNotFound("signal producer job not found")
        return self._public_row(row)

    def find_completed_result_artifact(
        self,
        result_artifact_id: object,
        *,
        trusted_owner: str,
        trusted_workspace: str,
        task_id: object,
        strategy_version_artifact_id: object,
    ) -> dict[str, object] | None:
        """Prove an immutable signal snapshot came from this exact completed job."""
        artifact_id = _text(result_artifact_id, "result_artifact_id", 128)
        task = _identifier(task_id, "task_id")
        strategy_version = _identifier(strategy_version_artifact_id, "strategy_version_artifact_id")
        row = self._fetch_one(
            """SELECT job_id,status,result_artifact_id FROM signal_producer_jobs
               WHERE result_artifact_id=:artifact AND owner_principal=:owner
                 AND workspace_id=:workspace AND task_id=:task
                 AND strategy_version_artifact_id=:strategy AND status='completed'""",
            {"artifact": artifact_id, "owner": trusted_owner, "workspace": trusted_workspace,
             "task": task, "strategy": strategy_version},
        )
        return dict(row) if row is not None else None

    def list_jobs(self, *, trusted_owner: str, limit: int = 50, offset: int = 0) -> dict[str, object]:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError("offset must be non-negative")
        rows = self._execute(
            """SELECT * FROM signal_producer_jobs WHERE owner_principal = :owner
               ORDER BY created_at DESC, job_id DESC LIMIT :limit OFFSET :offset""",
            {"owner": trusted_owner, "limit": limit, "offset": offset},
        )
        total = self._fetch_one(
            "SELECT COUNT(*) AS total FROM signal_producer_jobs WHERE owner_principal = :owner",
            {"owner": trusted_owner},
        )
        return {
            "jobs": [self._public_row(row) for row in rows],
            "total": int(total["total"] if total else 0),
            "limit": limit,
            "offset": offset,
        }

    def claim_next(self) -> dict[str, object] | None:
        with self._transaction() as connection:
            row = fetch_one(
                connection,
                """SELECT * FROM signal_producer_jobs WHERE status = 'queued'
                   ORDER BY created_at, job_id FOR UPDATE SKIP LOCKED LIMIT 1""",
            )
            if row is None:
                return None
            now = _now()
            execute(
                connection,
                """UPDATE signal_producer_jobs SET status = 'running', attempt_count = attempt_count + 1,
                          started_at = COALESCE(started_at, :now), updated_at = :now
                   WHERE job_id = :job_id""",
                {"job_id": row["job_id"], "now": now},
            )
            row["status"] = "running"
            row["attempt_count"] = int(row["attempt_count"]) + 1
            row["started_at"] = row.get("started_at") or now
            row["updated_at"] = now
            return self._internal_row(row)

    def complete(self, job_id: str, result_artifact_id: str) -> dict[str, object]:
        with self._transaction() as connection:
            row = fetch_one(
                connection,
                "SELECT * FROM signal_producer_jobs WHERE job_id = :job_id FOR UPDATE",
                {"job_id": job_id},
            )
            if row is None:
                raise SignalProducerNotFound("signal producer job not found")
            if row["status"] == "completed":
                if row["result_artifact_id"] != result_artifact_id:
                    raise SignalProducerConflict("signal job result identity changed")
                return self._public_row(row)
            if row["status"] != "running":
                raise SignalProducerConflict("signal job is not running")
            now = _now()
            execute(
                connection,
                """UPDATE signal_producer_jobs SET status = 'completed', result_artifact_id = :artifact_id,
                          error_code = NULL, error_detail = NULL, finished_at = :now, updated_at = :now
                   WHERE job_id = :job_id""",
                {"job_id": job_id, "artifact_id": result_artifact_id, "now": now},
            )
        return self.get(job_id)

    def fail(self, job_id: str, error_code: str, error_detail: str) -> dict[str, object]:
        if _ERROR_CODE.fullmatch(error_code) is None:
            raise ValueError("error_code has invalid format")
        detail = str(error_detail).strip()[:500] or "signal execution failed"
        with self._transaction() as connection:
            row = fetch_one(
                connection,
                "SELECT status FROM signal_producer_jobs WHERE job_id = :job_id FOR UPDATE",
                {"job_id": job_id},
            )
            if row is None:
                raise SignalProducerNotFound("signal producer job not found")
            if row["status"] not in {"running", "queued"}:
                raise SignalProducerConflict("signal job is already terminal")
            now = _now()
            execute(
                connection,
                """UPDATE signal_producer_jobs SET status = 'failed', error_code = :error_code,
                          error_detail = :error_detail, finished_at = :now, updated_at = :now
                   WHERE job_id = :job_id""",
                {"job_id": job_id, "error_code": error_code, "error_detail": detail, "now": now},
            )
        return self.get(job_id)

    def fail_waiting(self, job_id: str, error_code: str, error_detail: str) -> None:
        """Terminalize a waiting job whose frozen requirement can never be prepared."""
        if _ERROR_CODE.fullmatch(error_code) is None:
            raise ValueError("error_code has invalid format")
        detail = str(error_detail).strip()[:500] or "signal preparation failed"
        self._execute(
            """UPDATE signal_producer_jobs SET status = 'failed', error_code = :error_code,
                      error_detail = :error_detail, finished_at = :now, updated_at = :now
               WHERE job_id = :job_id AND status = 'waiting_for_data'""",
            {"job_id": job_id, "error_code": error_code, "error_detail": detail, "now": _now()},
        )

    def cancel(self, job_id: object, *, trusted_owner: str) -> dict[str, object]:
        """Cancel preparation before trusted signal execution has started."""
        identity = _identifier(job_id, "job_id")
        with self._transaction() as connection:
            row = fetch_one(
                connection,
                """SELECT owner_principal, status, auto_execution_authorization, auto_execution_finished
                   FROM signal_producer_jobs WHERE job_id = :job_id FOR UPDATE""",
                {"job_id": identity},
            )
            if row is None or row["owner_principal"] != trusted_owner:
                raise SignalProducerNotFound("signal producer job not found")
            pending_execution = row["auto_execution_authorization"] is not None and not row["auto_execution_finished"]
            if row["status"] in {"waiting_for_approval", "waiting_for_data", "queued"} or (
                    row["status"] == "completed" and pending_execution):
                now = _now()
                execute(
                    connection,
                    """UPDATE signal_producer_jobs
                       SET status='cancelled', error_code='cancelled',
                           error_detail='cancelled by owner', finished_at=:now, updated_at=:now,
                           auto_execution_finished=TRUE
                       WHERE job_id=:job_id""",
                    {"job_id": identity, "now": now},
                )
            elif row["status"] == "running":
                raise SignalProducerConflict("running signal job cannot be cancelled safely")
            elif row["status"] == "completed" and row["auto_execution_authorization"] is not None:
                raise SignalProducerConflict("backtest was already dispatched; cancel the backtest job")
        return self.get(identity, trusted_owner=trusted_owner)

    @staticmethod
    def _public_row(row: dict[str, Any]) -> dict[str, object]:
        value = dict(row)
        input_document = value.pop("input_json", None) or {}
        universe = input_document.get("universe", {}) if isinstance(input_document, dict) else {}
        bars_frame = input_document.get("bars_frame") if isinstance(input_document, dict) else None
        if is_bars_frame(bars_frame):
            bar_count = frame_row_count(bars_frame)
        else:
            bars = input_document.get("bars", []) if isinstance(input_document, dict) else []
            bar_count = len(bars) if isinstance(bars, list) else 0
        value.pop("request_hash", None)
        value.pop("submission_hash", None)
        value.pop("auto_execution_authorization", None)
        value.pop("auto_execution_finished", None)
        value.pop("auto_execution_checked_at", None)
        # A newer schema may retain this private provenance after rollback.
        value.pop("submission_origin", None)
        value.pop("preparation_json", None)
        value["requirement"] = value.pop("requirement_json", None)
        value["requirement_plan"] = value.pop("requirement_plan_json", None)
        value["readiness"] = value.pop("readiness_json", None)
        value["input"] = {
            "schema_version": input_document.get("schema_version") if isinstance(input_document, dict) else None,
            "profile": input_document.get("profile") if isinstance(input_document, dict) else None,
            "runtime_lock": input_document.get("runtime_lock") if isinstance(input_document, dict) else None,
            "symbol_count": len(universe.get("symbols", [])) if isinstance(universe, dict) else 0,
            "bar_count": bar_count,
        }
        return value

    @staticmethod
    def _internal_row(row: dict[str, Any]) -> dict[str, object]:
        value = dict(row)
        value.pop("request_hash", None)
        value.pop("submission_hash", None)
        value.pop("auto_execution_authorization", None)
        value.pop("auto_execution_finished", None)
        value.pop("auto_execution_checked_at", None)
        value.pop("submission_origin", None)
        value["input"] = value.pop("input_json")
        return value


def _job_requirements(
    requirement: object, plan: object,
) -> list[dict[str, object]] | None:
    """Resolve a job's frozen readiness units without inventing a second engine."""
    if isinstance(plan, dict):
        raw = plan.get("requirements")
        if isinstance(raw, list) and raw and all(isinstance(item, dict) for item in raw):
            return [dict(item) for item in raw]
        return None
    if isinstance(requirement, dict):
        return [requirement]
    return None


def promote_waiting_signal_jobs(jobs: SignalJobStore, readiness_store: object, automation_store: object | None = None) -> int:
    """Provider-free coordinator gate: only complete durable inputs become runnable.

    Jobs created with an ADR-0047 partition plan assess every partition and
    promote only when all are ready. Jobs without a plan keep the historical
    single-requirement behaviour exactly.
    """
    promoted = 0
    for row in jobs.list_waiting():
        requirement = row.get("requirement_json")
        plan = row.get("requirement_plan_json")
        preparation = row.get("preparation_json")
        if not isinstance(preparation, dict):
            continue
        requirements = _job_requirements(requirement, plan)
        if requirements is None:
            logger.debug("signal job %s skipped: no frozen readiness requirement", row["job_id"])
            continue
        try:
            assessments = [readiness_store.assess(item) for item in requirements]
        except ValueError as error:
            if "symbol-session cells" not in str(error):
                raise
            logger.warning(
                "signal job %s failed preparation: requirement exceeds the partition bound: %s",
                row["job_id"], error,
            )
            jobs.fail_waiting(
                str(row["job_id"]), "market_requirement_exceeded", str(error),
            )
            continue
        assessment = (
            assessments[0] if len(assessments) == 1
            else aggregate_market_readiness(assessments)
        )
        jobs.update_readiness(str(row["job_id"]), assessment)
        if assessment.get("state") != "ready":
            logger.info(
                "signal job %s stays waiting_for_data: state=%s ready_partitions=%s/%s",
                row["job_id"], assessment.get("state"),
                assessment.get("ready_partitions"), len(requirements),
            )
            if automation_store is not None:
                for item, partition_assessment in zip(requirements, assessments):
                    if partition_assessment.get("state") == "ready":
                        continue
                    automation_store.request_data_repair(
                        requirement=item, requested_by=f"signal:{row['owner_principal']}",
                        retry_terminal=False,
                    )
            continue
        valuation_checks = {}
        if "index_valuation_requirement_sha256" in assessments[0]:
            if not assessment["required_session_count"]:
                jobs.fail_waiting(str(row["job_id"]), "market_data_no_sessions", "所选回测区间没有开市日。")
                continue
            valuation_checks = {"valuation_requirements": requirements, "readiness_assessments": assessments}
        try:
            ready_input = (
                readiness_store.build_partitioned_ready_input(requirements, **valuation_checks)
                if len(requirements) > 1 else readiness_store.build_ready_input(requirements[0], **valuation_checks)
            )
        except MarketReadinessVersionChanged:
            logger.info("signal job %s stays waiting_for_data: valuation version changed during preparation", row["job_id"])
            continue
        bars = list(ready_input["bars"])
        aggregate_requirement = requirement if isinstance(requirement, dict) else requirements[0]
        data_readiness = {
            "requirement_sha256": aggregate_requirement["requirement_sha256"],
            "ready_input_sha256": assessment["ready_input_sha256"],
            "research_view_sha256": ready_input["research_view_sha256"],
        }
        if len(requirements) > 1 and isinstance(plan, dict):
            data_readiness["requirement_plan_sha256"] = str(plan["requirement_plan_sha256"])
        document = prepare_signal_job_input(
            strategy_version_artifact_id=str(preparation["strategy_version_artifact_id"]),
            strategy_version_id=str(preparation["strategy_version_id"]),
            source_fingerprint=str(preparation["source_fingerprint"]),
            script=str(preparation["script"]),
            stock_pool_snapshot_id=str(preparation["stock_pool_snapshot_id"]),
            stock_pool_id=str(preparation["stock_pool_id"]),
            membership_fingerprint=str(preparation["membership_fingerprint"]),
            symbols=list(preparation["symbols"]), bars=bars,
            parameters=dict(preparation["parameters"]), execution=dict(preparation["execution"]),
            order_quantity=int(preparation["order_quantity"]),
            data_readiness=data_readiness,
            research_bars=list(ready_input["research_bars"]),
            research_multipliers=list(ready_input["research_multipliers"]),
            corporate_actions=list(ready_input["corporate_actions"]),
            benchmark=list(ready_input.get("benchmark", [])),
            declared=dict(ready_input.get("declared", {})),
            index_valuation_proof=(
                dict(ready_input["index_valuation_proof"])
                if isinstance(ready_input.get("index_valuation_proof"), dict) else None
            ),
        )
        jobs.promote_ready(str(row["job_id"]), document, str(assessment["ready_input_sha256"]))
        logger.info(
            "signal job %s promoted to queued: partitions=%s bars=%s",
            row["job_id"], len(requirements), len(bars),
        )
        promoted += 1
    return promoted


class SignalProducerCoordinator:
    """Trusted tier: normalize sandbox output and persist the immutable Artifact."""

    def __init__(self, jobs: SignalJobStore, research: ResearchStore, executor: SandboxExecutor) -> None:
        self.jobs = jobs
        self.research = research
        self.executor = executor

    def run_next(self) -> dict[str, object] | None:
        job = self.jobs.claim_next()
        if job is None:
            return None
        job_id = str(job["job_id"])
        try:
            document = self._produce(job)
            fingerprint = signal_snapshot_content_sha256(document)
            artifact = self.research.find_artifact_by_content(job["task_id"], "signal_snapshot", fingerprint)
            if artifact is None:
                artifact = self.research.create_artifact(
                    {
                        "task_id": job["task_id"],
                        "experiment_id": job.get("experiment_id"),
                        "kind": "signal_snapshot",
                        "content": document,
                        "lineage": [
                            {"kind": "artifact", "id": job["strategy_version_artifact_id"]},
                            {"kind": "stock_pool_snapshot", "id": job["stock_pool_snapshot_id"]},
                            {"kind": "signal_producer_job", "id": job_id},
                        ],
                        "trace_id": job["trace_id"],
                        "idempotency_key": f"signal-producer-{fingerprint}",
                    }
                )
            if artifact["status"] == "draft":
                artifact = self.research.transition(
                    "artifact", artifact["artifact_id"], "validated", f"signal-producer-validate-{fingerprint[:24]}"
                )
            return self.jobs.complete(job_id, str(artifact["artifact_id"]))
        except Exception as error:
            code = getattr(error, "error_code", "signal_execution_failed")
            if not isinstance(code, str) or _ERROR_CODE.fullmatch(code) is None:
                code = "signal_execution_failed"
            detail = (
                str(error) if hasattr(error, "error_code")
                else f"signal production failed ({type(error).__name__})"
            )
            logger.error(
                "signal job %s production failed: error_type=%s error_code=%s message=%s",
                job_id, type(error).__name__, code, error,
                exc_info=True,
            )
            return self.jobs.fail(job_id, code, detail)

    def _produce(self, job: dict[str, object]) -> dict[str, object]:
        input_document = job.get("input")
        if not isinstance(input_document, dict):
            raise ValueError("signal job input is unavailable")
        if input_document.get("profile") != EXECUTION_PROFILE:
            raise SignalExecutionFailure(
                "execution_profile_unsupported", "execution profile is unsupported"
            )
        execution = input_document.get("execution")
        timeout = float(execution.get("max_runtime_seconds", 10.0)) if isinstance(execution, dict) else 10.0
        bars_frame = input_document.get("bars_frame")
        if is_bars_frame(bars_frame):
            raw_bars = frame_raw_rows(bars_frame)
            sandbox_bars = encode_research_frame(frame_research_rows(bars_frame))
        else:
            raw_bars = input_document.get("bars")
            if not isinstance(raw_bars, list):
                raise ValueError("signal job input bars are unavailable")
            sandbox_bars = input_document.get("research_bars", raw_bars)
        sandbox_payload = {
            "schema_version": "byq-signal-sandbox-request-v1",
            "profile": input_document["profile"],
            "runtime_lock": input_document["runtime_lock"],
            "strategy": input_document["strategy"],
            "bars": sandbox_bars,
            "declared": input_document.get("declared", {}),
            "parameters": input_document["parameters"],
        }
        response = self.executor.execute(sandbox_payload, timeout_seconds=timeout)
        if response.get("schema_version") != "byq-signal-sandbox-response-v1":
            raise ValueError("sandbox returned an unsupported response")
        raw_signals = response.get("signals")
        if not isinstance(raw_signals, list):
            raise ValueError("sandbox signals must be a list")
        quantity = input_document.get("order_quantity")
        signals: list[dict[str, object]] = []
        for row in raw_signals:
            if not isinstance(row, dict):
                raise ValueError("sandbox signal row must be an object")
            direction = row.get("signal")
            if direction == 0:
                continue
            signals.append(
                {
                    "symbol": row.get("symbol"),
                    "trade_date": row.get("trade_date"),
                    "side": "buy" if direction == 1 else "sell" if direction == -1 else direction,
                    "quantity": quantity,
                }
            )
        strategy = input_document["strategy"]
        return normalize_signal_snapshot(
            {
                "universe": input_document["universe"],
                "bars": raw_bars,
                "signals": signals,
                "execution": input_document["execution"],
                "corporate_actions": input_document.get("corporate_actions", []),
                "benchmark": input_document.get("benchmark", []),
                "source": {
                    "producer": EXECUTION_PROFILE,
                    "data_readiness": input_document.get("data_readiness", {}),
                    **({"index_valuation_proof": input_document["index_valuation_proof"]}
                       if isinstance(input_document.get("index_valuation_proof"), dict) else {}),
                },
            },
            strategy_version_artifact_id=strategy["strategy_version_artifact_id"],
            strategy_version_id=strategy["strategy_version_id"],
        )


class CallableSandboxExecutor:
    """Small test seam; production uses the HTTP-only sandbox client."""

    def __init__(self, call: Callable[[dict[str, object], float], dict[str, object]]) -> None:
        self.call = call

    def execute(self, payload: dict[str, object], *, timeout_seconds: float) -> dict[str, object]:
        return self.call(payload, timeout_seconds)
