from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from .db import bounded_metadata_transaction, PgStoreMixin, ensure_column, execute, fetch_one
from .db import schema_bootstrap_lock
from .web_research import normalize_web_research_evidence, validate_web_research_evidence
from .research_continuation import ResearchContinuationMixin
from .research_execution_plan import (
    ResearchExecutionPlanMixin,
    SCHEMA_DDL as EXECUTION_PLAN_SCHEMA_DDL,
)
from .research_task_actions import ResearchTaskActionMixin, SCHEMA_DDL as TASK_ACTION_SCHEMA_DDL
from .research_handoff import ResearchHandoffMixin
from .research_judgment import (
    ResearchJudgmentMixin,
    SCHEMA_DDL as JUDGMENT_SCHEMA_DDL,
)
from .research_plan_continuation import ResearchPlanContinuationMixin
from .research_receipts import ResearchReceiptMixin, SCHEMA_DDL as RECEIPT_SCHEMA_DDL
from .product_approval_requests import ProductApprovalRequestMixin, SCHEMA_DDL as PRODUCT_APPROVAL_REQUEST_DDL


MAX_JSON_BYTES = 64 * 1024
MAX_ARTIFACT_JSON_BYTES = 32 * 1024 * 1024
MAX_SOURCES = 64
MAX_LINEAGE = 64
MAX_AGENT_TASK_CANDIDATES = 20
MAX_AGENT_OBJECTIVE_EXCERPT = 400
# These kinds carry domain validation/approval/execution authority. Only the
# typed BYQ producer may create or transition them, never the generic API.
PRODUCER_OWNED_ARTIFACT_KINDS = frozenset({
    "strategy_draft", "strategy_version", "strategy_approval", "factor_result", "web_research_evidence",
    "ml_strategy_version", "ml_strategy_approval", "ml_feature_snapshot", "ml_model", "ml_model_bundle",
    "ml_regime_snapshot", "ml_prediction_snapshot", "signal_snapshot", "backtest_result",
    "optimization_comparison", "data_readiness",
})
_ID_PATTERN = re.compile(r"^(?:task|experiment|artifact)_[0-9a-f]{32}$")
_TRACE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

TASK_TRANSITIONS = {
    "planned": {"planned", "running", "cancelled"},
    "running": {"running", "completed", "failed", "cancelled"},
    "completed": {"completed"},
    "failed": {"failed"},
    "cancelled": {"cancelled"},
}
EXPERIMENT_TRANSITIONS = TASK_TRANSITIONS
ARTIFACT_TRANSITIONS = {
    "draft": {"draft", "validated", "superseded"},
    "validated": {"validated", "superseded"},
    "superseded": {"superseded"},
}

PROGRESS_STAGES = frozenset({"planning", "data_preparation", "research", "strategy", "approval",
                            "training", "prediction", "backtest", "comparison", "blocked", "completed"})


def _progress_payload(value: object) -> dict[str, Any]:
    fields = {"schema_version", "stage", "next_action", "blocked_reason", "linked_objects", "completion_evidence"}
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("research progress has invalid fields")
    if (value["schema_version"] != "research-progress.v1" or not isinstance(value["stage"], str)
            or value["stage"] not in PROGRESS_STAGES):
        raise ValueError("research progress schema or stage is invalid")
    result = dict(value)
    for field in ("next_action", "blocked_reason"):
        if result[field] is not None:
            result[field] = _text(result[field], field=f"progress.{field}", max_length=160)
    references, _ = _lineage(value["linked_objects"])
    if len(references) > 16 or any(ref["kind"] not in {"artifact", "experiment"} for ref in references):
        raise ValueError("research progress references are invalid")
    evidence = value["completion_evidence"]
    if not isinstance(evidence, list) or len(evidence) > 16:
        raise ValueError("research completion evidence is invalid")
    result["linked_objects"] = references
    result["completion_evidence"] = [_identifier(item, field="completion_evidence") for item in evidence]
    if result["stage"] == "blocked" and result["blocked_reason"] is None:
        raise ValueError("blocked research progress requires a reason")
    return result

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


class ResearchError(RuntimeError):
    """Safe base class for BYQ research-domain failures."""


class ResearchNotFound(ResearchError):
    pass


class IdempotencyConflict(ResearchError):
    pass


class InvalidTransition(ResearchError):
    pass


class ResearchPersistenceError(ResearchError):
    pass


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


def _identifier(value: object, *, field: str) -> str:
    normalized = _text(value, field=field, max_length=64)
    if _ID_PATTERN.fullmatch(normalized) is None:
        raise ValueError(f"{field} is not a valid BYQ entity identifier")
    return normalized


def _trace_id(value: object) -> str:
    normalized = _text(value, field="trace_id", max_length=64)
    if _TRACE_PATTERN.fullmatch(normalized) is None:
        raise ValueError("trace_id is not a valid BYQ identifier")
    return normalized


def _idempotency_key(value: object) -> str:
    return _text(value, field="idempotency_key", max_length=128)


def _reject_unknown(payload: dict[str, object], allowed: set[str]) -> None:
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ValueError(f"unknown fields: {', '.join(unknown)}")


def _reject_secret_keys(value: object) -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            normalized = "".join(character for character in str(key).lower() if character.isalnum())
            if any(fragment in normalized for fragment in _SECRET_KEY_FRAGMENTS):
                raise ValueError("research payload must not contain credential fields")
            _reject_secret_keys(nested)
    elif isinstance(value, list):
        for nested in value:
            _reject_secret_keys(nested)


def _canonical_json(
    value: object, *, field: str, max_bytes: int = MAX_JSON_BYTES
) -> tuple[object, str]:
    _reject_secret_keys(value)
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise ValueError(f"{field} must be JSON-serializable") from error
    if len(encoded) > max_bytes:
        raise ValueError(f"{field} exceeds {max_bytes} bytes")
    return value, encoded.decode("utf-8")


def _object(value: object, *, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    normalized, _ = _canonical_json(value, field=field)
    return normalized  # type: ignore[return-value]


def _snapshot(value: object) -> tuple[dict[str, object], str]:
    snapshot = _object(value, field="input_snapshot")
    sources = snapshot.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("input_snapshot.sources must be a non-empty list")
    if len(sources) > MAX_SOURCES:
        raise ValueError(f"input_snapshot.sources exceeds {MAX_SOURCES} entries")
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError("input_snapshot.sources entries must be objects")
        for field in ("provider", "endpoint", "request_fingerprint"):
            _text(source.get(field), field=f"source.{field}", max_length=256)
    _, encoded = _canonical_json(snapshot, field="input_snapshot")
    return snapshot, encoded


def _lineage(value: object) -> tuple[list[dict[str, str]], str]:
    if not isinstance(value, list) or len(value) > MAX_LINEAGE:
        raise ValueError(f"lineage must be a list of at most {MAX_LINEAGE} entries")
    result: list[dict[str, str]] = []
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != {"kind", "id"}:
            raise ValueError("lineage entries must contain exactly kind and id")
        result.append(
            {
                "kind": _text(entry["kind"], field="lineage.kind", max_length=64),
                "id": _text(entry["id"], field="lineage.id", max_length=128),
            }
        )
    _, encoded = _canonical_json(result, field="lineage")
    return result, encoded


def _hash_request(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _loads(value: str, *, field: str) -> object:
    try:
        return json.loads(value)
    except json.JSONDecodeError as error:
        raise ResearchPersistenceError(f"stored {field} is invalid") from error


def _result_json(value: dict[str, object]) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as error:
        raise ResearchPersistenceError("research result is not JSON-serializable") from error


def _row_dict(row: dict[str, Any]) -> dict[str, object]:
    return dict(row)


class ResearchStore(
    ProductApprovalRequestMixin, ResearchHandoffMixin, ResearchReceiptMixin, ResearchContinuationMixin,
    ResearchExecutionPlanMixin, ResearchTaskActionMixin, ResearchJudgmentMixin,
    ResearchPlanContinuationMixin, PgStoreMixin,
):
    """Backend-owned durable repository for Phase 9 business entities (ADR-0016 PG)."""

    SCHEMA_DDL: list[str] = [
        *RECEIPT_SCHEMA_DDL,
        """
        CREATE TABLE IF NOT EXISTS research_tasks (
            task_id TEXT PRIMARY KEY,
            owner_principal TEXT NOT NULL,
            title TEXT NOT NULL,
            objective TEXT NOT NULL,
            status TEXT NOT NULL,
            trace_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            version INTEGER NOT NULL
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS research_tasks_idempotency
            ON research_tasks(owner_principal, idempotency_key)
        """,
        "ALTER TABLE research_tasks ADD COLUMN IF NOT EXISTS progress JSONB",
        "ALTER TABLE research_tasks ADD COLUMN IF NOT EXISTS conversation_id TEXT",
        "ALTER TABLE research_tasks ADD COLUMN IF NOT EXISTS continuation_permission JSONB",
        "ALTER TABLE research_tasks ADD COLUMN IF NOT EXISTS continuation_budget JSONB",
        "ALTER TABLE research_tasks ADD COLUMN IF NOT EXISTS continuation_checked_at TIMESTAMPTZ",
        "ALTER TABLE research_tasks ADD COLUMN IF NOT EXISTS continuation_blocked_reason TEXT",
        "ALTER TABLE research_tasks ADD COLUMN IF NOT EXISTS continuation_blocked_event_key TEXT",
        """CREATE INDEX IF NOT EXISTS research_continuation_scan ON research_tasks
            (conversation_id, owner_principal, continuation_checked_at, task_id)
            WHERE continuation_permission IS NOT NULL""",
        """CREATE INDEX IF NOT EXISTS research_continuation_receipts ON research_tasks
            USING GIN (continuation_budget jsonb_path_ops) WHERE continuation_budget IS NOT NULL""",
        """CREATE INDEX IF NOT EXISTS research_tasks_conversation_context
            ON research_tasks(conversation_id,owner_principal,created_at,task_id)""",
        """
        CREATE TABLE IF NOT EXISTS experiments (
            experiment_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES research_tasks(task_id),
            owner_principal TEXT NOT NULL,
            name TEXT NOT NULL,
            status TEXT NOT NULL,
            input_snapshot JSONB NOT NULL,
            trace_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            version INTEGER NOT NULL
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS experiments_idempotency
            ON experiments(task_id, idempotency_key)
        """,
        """
        CREATE TABLE IF NOT EXISTS artifacts (
            artifact_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES research_tasks(task_id),
            experiment_id TEXT REFERENCES experiments(experiment_id),
            owner_principal TEXT NOT NULL,
            kind TEXT NOT NULL,
            status TEXT NOT NULL,
            content JSONB NOT NULL,
            content_sha256 TEXT NOT NULL,
            lineage JSONB NOT NULL,
            trace_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            version INTEGER NOT NULL
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS artifacts_idempotency
            ON artifacts(task_id, idempotency_key)
        """,
        """
        CREATE INDEX IF NOT EXISTS artifacts_kind ON artifacts(kind)
        """,
        *PRODUCT_APPROVAL_REQUEST_DDL,
        """
        CREATE TABLE IF NOT EXISTS strategy_approval_fact_archive (
            source_artifact_id TEXT PRIMARY KEY,
            approval_kind TEXT NOT NULL CHECK (
                approval_kind IN ('strategy_approval', 'ml_strategy_approval')
            ),
            owner_principal TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            research_task_id TEXT NOT NULL,
            approval_created_at TIMESTAMPTZ NOT NULL,
            approval_content_sha256 TEXT NOT NULL CHECK (approval_content_sha256 ~ '^[0-9a-f]{64}$'),
            strategy_version_artifact_id TEXT NOT NULL,
            strategy_version_created_at TIMESTAMPTZ NOT NULL,
            strategy_version_content_sha256 TEXT NOT NULL CHECK (strategy_version_content_sha256 ~ '^[0-9a-f]{64}$'),
            approval_snapshot JSONB NOT NULL CHECK (jsonb_typeof(approval_snapshot) = 'object'),
            strategy_version_snapshot JSONB NOT NULL CHECK (jsonb_typeof(strategy_version_snapshot) = 'object'),
            reset_at TIMESTAMPTZ NOT NULL,
            CHECK (approval_snapshot->>'artifact_id' = source_artifact_id),
            CHECK (approval_snapshot->>'kind' = approval_kind),
            CHECK (approval_snapshot->>'owner_principal' = owner_principal),
            CHECK (approval_snapshot->>'workspace_id' = workspace_id),
            CHECK (approval_snapshot->>'task_id' = research_task_id),
            CHECK (approval_snapshot->>'content_sha256' = approval_content_sha256),
            CHECK ((approval_snapshot->>'created_at') IS NOT NULL
                   AND (approval_snapshot->>'created_at')::timestamptz = approval_created_at),
            CHECK (approval_snapshot->>'status' = 'validated'),
            CHECK (strategy_version_snapshot->>'artifact_id' = strategy_version_artifact_id),
            CHECK (strategy_version_snapshot->>'owner_principal' = owner_principal),
            CHECK (strategy_version_snapshot->>'workspace_id' = workspace_id),
            CHECK (strategy_version_snapshot->>'task_id' = research_task_id),
            CHECK (strategy_version_snapshot->>'content_sha256' = strategy_version_content_sha256),
            CHECK ((strategy_version_snapshot->>'created_at') IS NOT NULL
                   AND (strategy_version_snapshot->>'created_at')::timestamptz = strategy_version_created_at),
            CHECK (strategy_version_snapshot->>'status' = 'validated'),
            CHECK ((approval_kind = 'strategy_approval' AND strategy_version_snapshot->>'kind' = 'strategy_version')
                OR (approval_kind = 'ml_strategy_approval' AND strategy_version_snapshot->>'kind' = 'ml_strategy_version'))
        )
        """,
        "COMMENT ON TABLE strategy_approval_fact_archive IS 'Internal immutable Workspace-reset archive for validated strategy approval facts; no Product API projection.'",
        """
        CREATE OR REPLACE FUNCTION byq_strategy_approval_fact_archive_immutable()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP='DELETE' AND OLD.reset_at + interval '7 days' <= clock_timestamp() THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'strategy approval fact archive is immutable until seven-day expiry';
        END $$
        """,
        "DROP TRIGGER IF EXISTS strategy_approval_fact_archive_immutable ON strategy_approval_fact_archive",
        """
        CREATE TRIGGER strategy_approval_fact_archive_immutable
        BEFORE UPDATE OR DELETE ON strategy_approval_fact_archive
        FOR EACH ROW EXECUTE FUNCTION byq_strategy_approval_fact_archive_immutable()
        """,
        """CREATE OR REPLACE FUNCTION byq_strategy_archive_reject_truncate()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'strategy archive truncation is forbidden'; END $$""",
        "DROP TRIGGER IF EXISTS strategy_approval_archive_no_truncate ON strategy_approval_fact_archive",
        """CREATE TRIGGER strategy_approval_archive_no_truncate BEFORE TRUNCATE ON strategy_approval_fact_archive
           FOR EACH STATEMENT EXECUTE FUNCTION byq_strategy_archive_reject_truncate()""",
        "REVOKE ALL ON TABLE strategy_approval_fact_archive FROM PUBLIC",
        """CREATE TABLE IF NOT EXISTS artifact_submission_receipts (
            task_id TEXT NOT NULL REFERENCES research_tasks(task_id),
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            artifact_id TEXT NOT NULL REFERENCES artifacts(artifact_id),
            PRIMARY KEY(task_id, idempotency_key)
        )""",
        """
        CREATE TABLE IF NOT EXISTS research_transitions (
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            target_status TEXT NOT NULL,
            result_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            PRIMARY KEY(entity_type, entity_id, idempotency_key)
        )
        """,
        # ADR-0085 P1 plan tables reference research_tasks, so they are created
        # only after it (and after every table they depend on).
        *EXECUTION_PLAN_SCHEMA_DDL,
        # ResearchTask owns current business-action state. Approval decisions
        # insert the exact action atomically, but the schema belongs here.
        *TASK_ACTION_SCHEMA_DDL,
        # ADR-0085 P3 durable research-judgment model-call admission.
        *JUDGMENT_SCHEMA_DDL,
    ]

    def __init__(self, database_url: str | None = None) -> None:
        try:
            super().__init__(database_url)
        except SQLAlchemyError as error:
            raise ResearchPersistenceError("research storage is unavailable") from error

    def _transaction(self):
        return bounded_metadata_transaction(self.engine, self._lock,
            error_type=ResearchPersistenceError, error_message="research storage is unavailable")

    def _execute(self, sql, params=None):
        with self._transaction() as connection:
            return execute(connection, sql, params)

    def _fetch_one(self, sql, params=None):
        with self._transaction() as connection:
            return fetch_one(connection, sql, params)

    @staticmethod
    def _trusted_conversation_id(
        connection, *, owner_principal: str, trace_id: str,
        trusted_context: dict[str, str] | None,
    ) -> str | None:
        if trusted_context is None:
            return None
        if trusted_context["owner_principal"] != owner_principal:
            raise ValueError("research owner does not match trusted context")
        conversation = fetch_one(connection, """SELECT * FROM product_conversations
            WHERE runtime_session_id = :session_id FOR SHARE""",
            {"session_id": trusted_context["session_id"]})
        product_actor = trusted_context["actor_principal"] == f"byq-product-agent-{trusted_context['session_id']}"
        if conversation is None:
            if product_actor:
                raise ValueError("research requires its original conversation")
            return None
        if (conversation["owner_principal"] != owner_principal
                or conversation["workspace_id"] != trusted_context["workspace_id"]
                or conversation["trace_id"] != trusted_context["trace_id"]
                or conversation["trace_id"] != trace_id
                or conversation["status"] != "active"):
            raise ValueError("research conversation identity is invalid")
        return str(conversation["conversation_id"])

    def bootstrap_schema(self) -> None:
        super().bootstrap_schema()
        # Column back-migration parity with the former SQLite schema.
        with self.engine.begin() as connection:
            schema_bootstrap_lock(connection)
            ensure_column(connection, "research_transitions", "result_json", "JSONB")

    @classmethod
    def from_env(cls) -> "ResearchStore":
        return cls()

    def create_task(self, payload: object, *, trusted_context: dict[str, str] | None = None,
                    _acp_creation=None) -> dict[str, object]:
        data = self._task_payload(payload)
        request_hash = _hash_request(data)
        with (nullcontext(_acp_creation[0]) if _acp_creation else self._transaction()) as connection:
            conversation_id = self._trusted_conversation_id(
                connection, owner_principal=str(data["owner_principal"]),
                trace_id=str(data["trace_id"]), trusted_context=trusted_context,
            )
            execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))", {
                "scope": f"research-task|{data['owner_principal']}|{data['idempotency_key']}",
            })
            existing = fetch_one(
                connection,
                "SELECT * FROM research_tasks WHERE owner_principal = :owner_principal AND idempotency_key = :idempotency_key",
                {"owner_principal": data["owner_principal"], "idempotency_key": data["idempotency_key"]},
            )
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise IdempotencyConflict("research task idempotency key was reused")
                if existing.get("conversation_id") != conversation_id:
                    raise IdempotencyConflict("research task conversation cannot be rebound")
                return self._task_row(existing)
            now = _now()
            task_id = _new_id("task")
            execute(
                connection,
                """INSERT INTO research_tasks
                (task_id, owner_principal, title, objective, status, trace_id,
                 idempotency_key, request_hash, created_at, updated_at, version, conversation_id)
                VALUES (:task_id, :owner_principal, :title, :objective, 'planned', :trace_id,
                        :idempotency_key, :request_hash, :created_at, :updated_at, 1, :conversation_id)""",
                {"task_id": task_id, "owner_principal": data["owner_principal"], "title": data["title"],
                 "objective": data["objective"], "trace_id": data["trace_id"],
                 "idempotency_key": data["idempotency_key"], "request_hash": request_hash,
                 "created_at": now, "updated_at": now, "conversation_id": conversation_id},
            )
            if _acp_creation:
                execute(connection, """INSERT INTO agent_acp_created_tasks
                    (observation_id,task_id,owner_principal,workspace_id)
                    VALUES(:observation,:task,:owner,:workspace)""",
                    {"observation": _acp_creation[1], "task": task_id, "owner": data["owner_principal"],
                     "workspace": trusted_context["workspace_id"]})
                return self._task_row(fetch_one(connection, "SELECT * FROM research_tasks WHERE task_id=:task",
                                                {"task": task_id}))
        return self.get_task(task_id)

    def create_web_evidence_record(
        self, payload: object, *, trusted_context: dict[str, str] | None = None,
    ) -> dict[str, object]:
        """Atomically create the task and its normalized web-evidence Artifact."""

        if not isinstance(payload, dict):
            raise ValueError("web evidence record request must be an object")
        _reject_unknown(payload, {"owner_principal", "task", "content", "lineage", "trace_id", "idempotency_key"})
        task_input = _object(payload.get("task"), field="task")
        _reject_unknown(task_input, {"title", "objective"})
        owner = _text(payload.get("owner_principal"), field="owner_principal", max_length=128)
        trace_id = _trace_id(payload.get("trace_id"))
        record_key = _idempotency_key(payload.get("idempotency_key"))
        key_digest = hashlib.sha256(record_key.encode("utf-8")).hexdigest()[:32]
        content = normalize_web_research_evidence(payload.get("content"))
        lineage, _ = _lineage(payload.get("lineage", []))
        task_data = self._task_payload(
            {
                "owner_principal": owner,
                "title": task_input.get("title"),
                "objective": task_input.get("objective"),
                "trace_id": trace_id,
                "idempotency_key": f"web-record-task:{key_digest}",
            }
        )
        task_hash = _hash_request(task_data)

        with self._transaction() as connection:
            conversation_id = self._trusted_conversation_id(
                connection, owner_principal=owner, trace_id=trace_id,
                trusted_context=trusted_context,
            )
            execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))", {
                "scope": f"research-task|{owner}|{task_data['idempotency_key']}",
            })
            task_row = fetch_one(
                connection,
                "SELECT * FROM research_tasks WHERE owner_principal = :owner_principal AND idempotency_key = :idempotency_key",
                {"owner_principal": owner, "idempotency_key": task_data["idempotency_key"]},
            )
            if task_row is None:
                now = _now()
                task_id = _new_id("task")
                execute(
                    connection,
                    """INSERT INTO research_tasks
                    (task_id, owner_principal, title, objective, status, trace_id,
                     idempotency_key, request_hash, created_at, updated_at, version, conversation_id)
                    VALUES (:task_id, :owner_principal, :title, :objective, 'planned', :trace_id,
                            :idempotency_key, :request_hash, :created_at, :updated_at, 1, :conversation_id)""",
                    {
                        **task_data,
                        "task_id": task_id,
                        "request_hash": task_hash,
                        "created_at": now,
                        "updated_at": now,
                        "conversation_id": conversation_id,
                    },
                )
                task_row = fetch_one(
                    connection, "SELECT * FROM research_tasks WHERE task_id = :task_id", {"task_id": task_id}
                )
            elif task_row["request_hash"] != task_hash:
                raise IdempotencyConflict("web evidence record idempotency key was reused")
            elif task_row.get("conversation_id") != conversation_id:
                raise IdempotencyConflict("web evidence record conversation cannot be rebound")
            assert task_row is not None

            artifact_data = self._artifact_payload(
                {
                    "task_id": task_row["task_id"],
                    "kind": "web_research_evidence",
                    "content": content,
                    "lineage": lineage,
                    "trace_id": trace_id,
                    "idempotency_key": f"web-record-artifact:{key_digest}",
                }
            )
            artifact_lineage, _ = _lineage(
                [{"kind": "research_task", "id": str(task_row["task_id"])}] + artifact_data["lineage"]  # type: ignore[operator]
            )
            artifact_data["lineage"] = artifact_lineage
            artifact_hash = _hash_request(artifact_data)
            execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))", {
                "scope": f"research-artifact|{task_row['task_id']}|{artifact_data['idempotency_key']}",
            })
            artifact_row = fetch_one(
                connection,
                "SELECT * FROM artifacts WHERE task_id = :task_id AND idempotency_key = :idempotency_key",
                {"task_id": task_row["task_id"], "idempotency_key": artifact_data["idempotency_key"]},
            )
            if artifact_row is None:
                now = _now()
                artifact_id = _new_id("artifact")
                execute(
                    connection,
                    """INSERT INTO artifacts
                    (artifact_id, task_id, experiment_id, owner_principal, kind,
                     status, content, content_sha256, lineage, trace_id,
                     idempotency_key, request_hash, created_at, updated_at, version)
                    VALUES (:artifact_id, :task_id, NULL, :owner_principal, :kind,
                            'draft', :content, :content_sha256, :lineage, :trace_id,
                            :idempotency_key, :request_hash, :created_at, :updated_at, 1)""",
                    {
                        **artifact_data,
                        "artifact_id": artifact_id,
                        "owner_principal": owner,
                        "request_hash": artifact_hash,
                        "created_at": now,
                        "updated_at": now,
                    },
                )
                artifact_row = fetch_one(
                    connection, "SELECT * FROM artifacts WHERE artifact_id = :artifact_id", {"artifact_id": artifact_id}
                )
            elif artifact_row["request_hash"] != artifact_hash:
                raise IdempotencyConflict("web evidence record idempotency key was reused")
            assert artifact_row is not None
            return {
                "record_status": "saved",
                "idempotency_key": record_key,
                "source_count": len(content["sources"]),  # type: ignore[arg-type]
                "task": self._task_row(task_row),
                "artifact": self._artifact_row(artifact_row),
            }

    def get_task(self, task_id: object) -> dict[str, object]:
        task_id = _identifier(task_id, field="task_id")
        row = self._fetch_one("SELECT * FROM research_tasks WHERE task_id = :task_id", {"task_id": task_id})
        if row is None:
            raise ResearchNotFound("research task not found")
        return self._task_row(row)

    def reconcile_submission(
        self, entity_type: str, key: object, *, trusted_owner: str,
        trusted_workspace: str, task_id: object = None,
    ) -> dict[str, object]:
        """Read an exact durable creation identity; a missing row remains unknown."""
        sources = {"research_task": ("research_tasks", self._task_row),
                   "experiment": ("experiments", self._experiment_row),
                   "artifact": ("artifacts", self._artifact_row)}
        if entity_type not in sources:
            raise ValueError("unsupported research entity type")
        key = _idempotency_key(key)
        parameters = {"key": key, "owner": trusted_owner, "workspace": trusted_workspace}
        if entity_type == "research_task":
            if task_id is not None:
                raise ValueError("task lookup does not accept a parent task")
            parent_filter = ""
        else:
            task_id = _identifier(task_id, field="task_id")
            parent = self.get_task(task_id)
            if parent["owner_principal"] != trusted_owner or parent["workspace_id"] != trusted_workspace:
                raise ResearchNotFound("research task not found")
            parameters["task_id"] = task_id
            parent_filter = " AND task_id=:task_id"
        table, projection = sources[entity_type]
        row = self._fetch_one(
            f"SELECT * FROM {table} WHERE owner_principal=:owner AND workspace_id=:workspace"
            f" AND idempotency_key=:key{parent_filter}", parameters,
        )
        if row is None and entity_type == "artifact":
            row = self._fetch_one("""SELECT a.* FROM artifact_submission_receipts r
                JOIN artifacts a ON a.artifact_id=r.artifact_id AND a.task_id=r.task_id
                WHERE r.task_id=:task_id AND r.idempotency_key=:key
                  AND a.owner_principal=:owner AND a.workspace_id=:workspace""", parameters)
        result = {"schema_version": "research-submission-reconciliation.v1",
                  "entity_type": entity_type, "idempotency_key": key,
                  "status": "confirmed" if row is not None else "outcome_unknown"}
        if row is not None:
            result["entity"] = projection(row)
        return result

    def list_tasks(self, *, owner_principal: str | None = None) -> dict[str, object]:
        if owner_principal:
            rows = self._execute(
                "SELECT * FROM research_tasks WHERE owner_principal = :owner_principal ORDER BY created_at DESC, task_id DESC LIMIT 200",
                {"owner_principal": owner_principal},
            )
        else:
            rows = self._execute("SELECT * FROM research_tasks ORDER BY created_at DESC, task_id DESC LIMIT 200")
        return {"tasks": [self._task_row(row) for row in rows]}

    def get_agent_task_context(self, *, trusted_context: dict[str, str]) -> dict[str, object]:
        """Read original-conversation candidates, never choose or resume a task."""
        required = ("owner_principal", "workspace_id", "session_id", "trace_id", "actor_principal")
        if any(not isinstance(trusted_context.get(key), str) or not trusted_context[key].strip() for key in required):
            raise ResearchNotFound("original research context is unavailable")
        if trusted_context["actor_principal"] != "byq-product-agent-" + trusted_context["session_id"]:
            raise ResearchNotFound("original research context is unavailable")
        params = {"owner": trusted_context["owner_principal"], "workspace": trusted_context["workspace_id"],
                  "session": trusted_context["session_id"], "trace": trusted_context["trace_id"]}
        with self._transaction() as connection:
            conversation = fetch_one(connection, """SELECT c.conversation_id FROM product_conversations c
                JOIN workspaces w ON w.workspace_id=c.workspace_id
                JOIN users u ON u.user_id=w.owner_user_id
                JOIN workspace_memberships m ON m.workspace_id=w.workspace_id AND m.user_id=u.user_id
                WHERE c.runtime_session_id=:session AND c.trace_id=:trace AND c.owner_principal=:owner
                  AND c.workspace_id=:workspace AND c.status='active' AND w.status='active'
                  AND w.kind='personal' AND u.username=:owner AND u.status='active'
                  AND m.status='active' AND m.role='owner' FOR SHARE OF c,w,u,m""", params)
            if conversation is None:
                raise ResearchNotFound("original research context is unavailable")
            rows = execute(connection, """SELECT task_id,title,objective,status,version,progress FROM research_tasks
                WHERE conversation_id=:conversation AND owner_principal=:owner AND workspace_id=:workspace
                  AND trace_id=:trace ORDER BY created_at,task_id LIMIT :limit""",
                {**params, "conversation": conversation["conversation_id"], "limit": MAX_AGENT_TASK_CANDIDATES + 1})
        tasks = []
        for row in rows[:MAX_AGENT_TASK_CANDIDATES]:
            progress = _progress_payload(row["progress"]) if row["progress"] is not None else {}
            tasks.append({"task_id": row["task_id"], "title": row["title"],
                "objective_excerpt": row["objective"][:MAX_AGENT_OBJECTIVE_EXCERPT],
                "objective_truncated": len(row["objective"]) > MAX_AGENT_OBJECTIVE_EXCERPT,
                "status": row["status"], "version": row["version"],
                "stage": progress.get("stage"), "next_action": progress.get("next_action"),
                "blocked_reason": progress.get("blocked_reason")})
        return {"schema_version": "research-task-context.v1", "status": "available" if tasks else "none_bound",
                "tasks": tasks, "has_more": len(rows) > MAX_AGENT_TASK_CANDIDATES}

    def create_experiment(self, payload: object) -> dict[str, object]:
        data = self._experiment_payload(payload)
        request_hash = _hash_request(data)
        with self._transaction() as connection:
            task = fetch_one(connection, "SELECT * FROM research_tasks WHERE task_id = :task_id", {"task_id": data["task_id"]})
            if task is None:
                raise ResearchNotFound("research task not found")
            existing = fetch_one(
                connection,
                "SELECT * FROM experiments WHERE task_id = :task_id AND idempotency_key = :idempotency_key",
                {"task_id": data["task_id"], "idempotency_key": data["idempotency_key"]},
            )
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise IdempotencyConflict("experiment idempotency key was reused")
                return self._experiment_row(existing)
            now = _now()
            experiment_id = _new_id("experiment")
            execute(
                connection,
                """INSERT INTO experiments
                (experiment_id, task_id, owner_principal, name, status,
                 input_snapshot, trace_id, idempotency_key, request_hash,
                 created_at, updated_at, version)
                VALUES (:experiment_id, :task_id, :owner_principal, :name, 'planned',
                        :input_snapshot, :trace_id, :idempotency_key, :request_hash,
                        :created_at, :updated_at, 1)""",
                {"experiment_id": experiment_id, "task_id": data["task_id"], "owner_principal": task["owner_principal"],
                 "name": data["name"], "input_snapshot": data["input_snapshot"], "trace_id": data["trace_id"],
                 "idempotency_key": data["idempotency_key"], "request_hash": request_hash,
                 "created_at": now, "updated_at": now},
            )
        return self.get_experiment(experiment_id)

    def get_experiment(self, experiment_id: object) -> dict[str, object]:
        experiment_id = _identifier(experiment_id, field="experiment_id")
        row = self._fetch_one("SELECT * FROM experiments WHERE experiment_id = :experiment_id", {"experiment_id": experiment_id})
        if row is None:
            raise ResearchNotFound("experiment not found")
        return self._experiment_row(row)

    def list_experiments(self, *, owner_principal: str | None = None) -> dict[str, object]:
        if owner_principal:
            rows = self._execute(
                "SELECT * FROM experiments WHERE owner_principal = :owner_principal ORDER BY created_at DESC, experiment_id DESC LIMIT 200",
                {"owner_principal": owner_principal},
            )
        else:
            rows = self._execute("SELECT * FROM experiments ORDER BY created_at DESC, experiment_id DESC LIMIT 200")
        return {"experiments": [self._experiment_row(row) for row in rows]}

    def create_artifact(
        self, payload: object, *, trusted_owner: str | None = None,
        trusted_workspace: str | None = None, _connection=None,
    ) -> dict[str, object]:
        data = self._artifact_payload(payload)
        request_hash = _hash_request(data)
        with (nullcontext(_connection) if _connection is not None else self._transaction()) as connection:
            execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))",
                    {"scope": f"research-artifact|{data['task_id']}|{data['idempotency_key']}"})
            task = fetch_one(connection, "SELECT * FROM research_tasks WHERE task_id = :task_id", {"task_id": data["task_id"]})
            if task is None:
                raise ResearchNotFound("research task not found")
            if trusted_owner is not None and (
                task["owner_principal"] != trusted_owner or task.get("workspace_id") != trusted_workspace
            ):
                raise ResearchNotFound("research task not found")
            experiment_id = data["experiment_id"]
            if experiment_id is not None:
                experiment = fetch_one(connection, "SELECT * FROM experiments WHERE experiment_id = :experiment_id", {"experiment_id": experiment_id})
                if experiment is None or experiment["task_id"] != data["task_id"]:
                    raise ResearchNotFound("experiment does not belong to research task")
            lineage = [{"kind": "research_task", "id": data["task_id"]}]
            if experiment_id is not None:
                lineage.append({"kind": "experiment", "id": experiment_id})
            lineage.extend(data["lineage"])
            lineage, _ = _lineage(lineage)
            data["lineage"] = lineage
            request_hash = _hash_request(data)
            existing = fetch_one(
                connection,
                "SELECT * FROM artifacts WHERE task_id = :task_id AND idempotency_key = :idempotency_key",
                {"task_id": data["task_id"], "idempotency_key": data["idempotency_key"]},
            )
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise IdempotencyConflict("artifact idempotency key was reused")
                return self._artifact_row(existing)
            alias = fetch_one(connection, """SELECT artifact_id FROM artifact_submission_receipts
                WHERE task_id=:task AND idempotency_key=:key""",
                {"task":data["task_id"], "key":data["idempotency_key"]})
            if alias is not None:
                raise IdempotencyConflict("artifact key belongs to a content-addressed submission")
            if trusted_owner is not None:
                # Only closed domain reference kinds confer a verified association.
                tables = {"research_task": ("research_tasks", "task_id"),
                          "experiment": ("experiments", "experiment_id"),
                          "artifact": ("artifacts", "artifact_id")}
                for reference in lineage:
                    target = tables.get(reference["kind"])
                    if target is None:
                        continue
                    table, column = target
                    linked = fetch_one(connection,
                        f"SELECT owner_principal, workspace_id FROM {table} WHERE {column}=:identity",
                        {"identity": reference["id"]})
                    if linked is None or linked["owner_principal"] != trusted_owner or linked["workspace_id"] != trusted_workspace:
                        raise ResearchNotFound("research lineage reference not found")
            now = _now()
            artifact_id = _new_id("artifact")
            if trusted_owner is not None:
                from .paper_trading import PaperTradingStore, PaperTradingNotFound, PaperTradingConflict
                for snapshot in sorted({ref["id"] for ref in lineage if ref["kind"] == "stock_pool_snapshot"}):
                    scoped = fetch_one(connection,
                        "SELECT snapshot_id FROM stock_pool_snapshots WHERE snapshot_id=:snapshot AND workspace_id=:workspace",
                        {"snapshot": snapshot, "workspace": trusted_workspace})
                    if scoped is None:
                        raise ResearchNotFound("research lineage reference not found")
                    # One artifact can cite multiple frozen pools. Deterministic, bounded
                    # identities preserve every reference without last-reference overwrite.
                    reference_id = artifact_id + ":" + hashlib.sha256(snapshot.encode()).hexdigest()
                    try:
                        PaperTradingStore.record_pool_reference_in_transaction(
                            connection, snapshot, domain="research", reference_id=reference_id,
                            trusted_owner=trusted_owner,
                        )
                    except PaperTradingNotFound as error:
                        raise ResearchNotFound("research lineage reference not found") from error
                    except PaperTradingConflict as error:
                        raise InvalidTransition("research stock pool reference is unavailable") from error
            execute(
                connection,
                """INSERT INTO artifacts
                (artifact_id, task_id, experiment_id, owner_principal, kind,
                 status, content, content_sha256, lineage, trace_id,
                 idempotency_key, request_hash, created_at, updated_at, version)
                VALUES (:artifact_id, :task_id, :experiment_id, :owner_principal, :kind,
                        'draft', :content, :content_sha256, :lineage, :trace_id,
                        :idempotency_key, :request_hash, :created_at, :updated_at, 1)""",
                {"artifact_id": artifact_id, "task_id": data["task_id"], "experiment_id": experiment_id,
                 "owner_principal": task["owner_principal"], "kind": data["kind"], "content": data["content"],
                 "content_sha256": data["content_sha256"], "lineage": lineage, "trace_id": data["trace_id"],
                 "idempotency_key": data["idempotency_key"], "request_hash": request_hash,
                 "created_at": now, "updated_at": now},
            )
            if _connection is not None:
                return self._artifact_row(fetch_one(connection,
                    "SELECT * FROM artifacts WHERE artifact_id=:id", {"id": artifact_id}))
        return self.get_artifact(artifact_id)

    def create_content_addressed_artifact(self, payload, *, trusted_owner, trusted_workspace, _connection=None):
        """Keep a receipt for every key even when immutable version content is reused."""
        data = self._artifact_payload(payload)
        if data["kind"] not in {"strategy_version", "ml_strategy_version", "signal_snapshot"}:
            raise ValueError("closed content-addressed Artifact producer required")
        request_hash = _hash_request(data)
        params = {"task":data["task_id"], "key":data["idempotency_key"]}
        with (nullcontext(_connection) if _connection is not None else self._transaction()) as connection:
            execute(connection, "SET LOCAL lock_timeout = '2s'")
            execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))",
                {"scope":f"research-artifact|{params['task']}|{params['key']}"})
            task = fetch_one(connection, "SELECT * FROM research_tasks WHERE task_id=:task", params)
            if task is None or task["owner_principal"] != trusted_owner or task["workspace_id"] != trusted_workspace:
                raise ResearchNotFound("research task not found")
            existing = fetch_one(connection, "SELECT * FROM artifacts WHERE task_id=:task AND idempotency_key=:key", params)
            if existing is not None:
                return self.create_artifact(payload, trusted_owner=trusted_owner,
                    trusted_workspace=trusted_workspace, _connection=connection)
            receipt = fetch_one(connection, "SELECT * FROM artifact_submission_receipts WHERE task_id=:task AND idempotency_key=:key", params)
            if receipt is not None:
                if receipt["request_hash"] != request_hash:
                    raise IdempotencyConflict("content-addressed artifact idempotency key was reused")
                return self._artifact_row(fetch_one(connection,
                    "SELECT * FROM artifacts WHERE artifact_id=:id AND task_id=:task",
                    {"id":receipt["artifact_id"], "task":params["task"]}))
            execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:scope))",
                {"scope":f"artifact-content|{params['task']}|{data['kind']}|{data['content_sha256']}"})
            original = fetch_one(connection, """SELECT * FROM artifacts WHERE task_id=:task
                AND kind=:kind AND content_sha256=:hash ORDER BY created_at,artifact_id LIMIT 1""",
                {"task":params["task"], "kind":data["kind"], "hash":data["content_sha256"]})
            if original is None:
                return self.create_artifact(payload, trusted_owner=trusted_owner,
                    trusted_workspace=trusted_workspace, _connection=connection)
            if original["experiment_id"] != data["experiment_id"]:
                raise IdempotencyConflict("content-addressed artifact belongs to a different experiment")
            execute(connection, """INSERT INTO artifact_submission_receipts
                (task_id,idempotency_key,request_hash,artifact_id) VALUES (:task,:key,:hash,:id)""",
                {**params, "hash":request_hash, "id":original["artifact_id"]})
            return self._artifact_row(original)

    def get_artifact(self, artifact_id: object) -> dict[str, object]:
        artifact_id = _identifier(artifact_id, field="artifact_id")
        row = self._fetch_one("SELECT * FROM artifacts WHERE artifact_id = :artifact_id", {"artifact_id": artifact_id})
        if row is None:
            raise ResearchNotFound("artifact not found")
        return self._artifact_row(row)

    def find_artifact_by_content(
        self,
        task_id: object,
        kind: object,
        content_sha256: object,
    ) -> dict[str, object] | None:
        """Resolve one immutable content-addressed artifact within a task."""
        task_id = _identifier(task_id, field="task_id")
        kind = _text(kind, field="kind", max_length=64)
        fingerprint = _text(content_sha256, field="content_sha256", max_length=64)
        if re.fullmatch(r"[a-f0-9]{64}", fingerprint) is None:
            raise ValueError("content_sha256 is not a valid SHA-256 fingerprint")
        row = self._fetch_one(
            """SELECT * FROM artifacts
            WHERE task_id = :task_id AND kind = :kind AND content_sha256 = :content_sha256
            ORDER BY created_at ASC, artifact_id ASC LIMIT 1""",
            {"task_id": task_id, "kind": kind, "content_sha256": fingerprint},
        )
        return None if row is None else self._artifact_row(row)

    def list_artifacts(
        self, *, owner_principal: str | None = None, workspace_id: str | None = None,
    ) -> dict[str, object]:
        if workspace_id is not None:
            if owner_principal is None:
                raise ValueError("workspace-scoped Artifact list requires owner_principal")
            rows = self._execute(
                """SELECT * FROM artifacts WHERE owner_principal = :owner_principal
                   AND workspace_id = :workspace_id
                   ORDER BY created_at DESC, artifact_id DESC LIMIT 200""",
                {"owner_principal": owner_principal, "workspace_id": workspace_id},
            )
        elif owner_principal:
            rows = self._execute(
                "SELECT * FROM artifacts WHERE owner_principal = :owner_principal ORDER BY created_at DESC, artifact_id DESC LIMIT 200",
                {"owner_principal": owner_principal},
            )
        else:
            rows = self._execute("SELECT * FROM artifacts ORDER BY created_at DESC, artifact_id DESC LIMIT 200")
        return {"artifacts": [self._artifact_row(row) for row in rows]}

    def list_ml_workspace_artifacts(
        self, *, owner_principal: str, workspace_id: str, limit: int = 200
    ) -> list[dict[str, object]]:
        """Return ML workspace metadata without materialising large row payloads."""
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 200:
            raise ValueError("limit must be between 1 and 200")
        rows = self._execute(
            """SELECT artifact_id, task_id, experiment_id, owner_principal, workspace_id,
                      kind, status,
                      content - ARRAY['rows', 'signals', 'bars', 'universe']::text[] AS content,
                      content_sha256, lineage, trace_id, created_at, updated_at, version
               FROM artifacts
               WHERE owner_principal = :owner AND workspace_id = :workspace
                 AND kind IN ('ml_strategy_version', 'ml_strategy_approval', 'ml_model',
                              'ml_model_bundle', 'ml_regime_snapshot',
                              'ml_prediction_snapshot', 'signal_snapshot')
               ORDER BY created_at DESC, artifact_id DESC LIMIT :limit""",
            {"owner": owner_principal, "workspace": workspace_id, "limit": limit},
        )
        return [self._artifact_row(row) for row in rows]

    def list_ml_strategy_catalog(
        self, *, owner_principal: str, workspace_id: str, query: str = "",
        status: str = "all", limit: int = 20, offset: int = 0,
    ) -> dict[str, object]:
        """Page lightweight ML studies without materialising immutable artifacts."""
        owner = _text(owner_principal, field="owner_principal", max_length=128)
        # Workspace identities are durable UUIDs owned by the tenancy boundary,
        # not Research domain entity IDs (task_*/artifact_*).
        workspace = _text(workspace_id, field="workspace_id", max_length=64)
        needle = str(query or "").strip()
        if len(needle) > 100:
            raise ValueError("query must not exceed 100 characters")
        if status not in {"all", "active", "completed", "failed", "archived"}:
            raise ValueError("status must be all, active, completed, failed, or archived")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be non-negative")
        params: dict[str, object] = {
            "owner": owner, "workspace": workspace, "query": f"%{needle}%",
            "limit": limit, "offset": offset,
        }
        status_clause = {
            "all": "TRUE",
            "active": "stage NOT IN ('completed', 'failed')",
            "completed": "stage = 'completed'",
            "failed": "stage = 'failed'",
            "archived": "TRUE",
        }[status]
        lifecycle_clause = "a.status = 'archived'" if status == "archived" else "a.status NOT IN ('superseded', 'archived')"
        catalogue = """
            WITH base AS (
                SELECT a.artifact_id, a.task_id, a.status, a.created_at,
                       CASE WHEN a.status='archived' THEN 'archived' ELSE 'active' END AS lifecycle_status,
                       t.title AS task_title,
                       a.content ->> 'schema_version' AS schema_version,
                       a.content ->> 'name' AS name,
                       a.content -> 'learner' ->> 'profile' AS learner_profile,
                       COALESCE((a.content -> 'regime' ->> 'enabled')::boolean, FALSE) AS regime_enabled,
                       COALESCE(a.content -> 'target' -> 'parameters' ->> 'horizon_sessions',
                                a.content -> 'target' ->> 'horizon_sessions') AS horizon_sessions,
                       (SELECT r.status FROM ml_training_runs r
                        WHERE r.workspace_id=:workspace AND r.owner_principal=:owner
                          AND r.ml_strategy_artifact_id=a.artifact_id
                        ORDER BY r.created_at DESC, r.training_run_id DESC LIMIT 1) AS training_status,
                       (SELECT r.status FROM ml_prediction_runs r
                        WHERE r.workspace_id=:workspace AND r.owner_principal=:owner
                          AND r.ml_strategy_artifact_id=a.artifact_id
                        ORDER BY r.created_at DESC, r.prediction_run_id DESC LIMIT 1) AS prediction_status,
                       (SELECT r.status FROM backtest_jobs r
                        WHERE r.workspace_id=:workspace AND r.owner_principal=:owner
                          AND r.strategy_version_artifact_id=a.artifact_id
                        ORDER BY r.created_at DESC, r.job_id DESC LIMIT 1) AS backtest_status
                FROM artifacts a
                JOIN research_tasks t ON t.task_id=a.task_id
                WHERE a.owner_principal=:owner AND a.workspace_id=:workspace
                  AND a.kind='ml_strategy_version'
                  AND {lifecycle_clause}
                  AND (:query='%%' OR a.artifact_id ILIKE :query
                       OR a.content ->> 'name' ILIKE :query OR t.title ILIKE :query)
            ), staged AS (
                SELECT *, CASE
                    WHEN backtest_status='completed' THEN 'completed'
                    WHEN backtest_status IN ('failed','cancelled')
                      OR prediction_status IN ('failed','cancelled')
                      OR training_status IN ('failed','cancelled') THEN 'failed'
                    WHEN backtest_status IS NOT NULL THEN 'backtest'
                    WHEN prediction_status='completed' THEN 'signal'
                    WHEN prediction_status IS NOT NULL THEN 'prediction'
                    WHEN training_status='completed' THEN 'model'
                    WHEN training_status IS NOT NULL THEN 'training'
                    ELSE 'definition' END AS stage
                FROM base
            )
        """.format(lifecycle_clause=lifecycle_clause)
        rows = self._execute(
            catalogue + f"""SELECT * FROM staged WHERE {status_clause}
                ORDER BY created_at DESC, artifact_id DESC LIMIT :limit OFFSET :offset""",
            params,
        )
        total_row = self._fetch_one(
            catalogue + f"SELECT COUNT(*) AS total FROM staged WHERE {status_clause}", params,
        )
        return {
            "studies": [_row_dict(row) for row in rows],
            "total": int(total_row["total"] if total_row else 0),
            "limit": limit, "offset": offset,
            "has_more": offset + limit < int(total_row["total"] if total_row else 0),
        }

    def get_ml_study_management(
        self, artifact_id: object, *, owner_principal: str, workspace_id: str,
    ) -> dict[str, object]:
        """Return authoritative lifecycle actions for one visible ML study."""
        identity = _identifier(artifact_id, field="artifact_id")
        owner = _text(owner_principal, field="owner_principal", max_length=128)
        workspace = _text(workspace_id, field="workspace_id", max_length=64)
        with self._transaction() as connection:
            study = fetch_one(
                connection,
                """SELECT status FROM artifacts WHERE artifact_id=:artifact_id
                   AND owner_principal=:owner AND workspace_id=:workspace
                   AND kind='ml_strategy_version'""",
                {"artifact_id": identity, "owner": owner, "workspace": workspace},
            )
            if study is None or study["status"] == "superseded":
                raise ResearchNotFound("ML study not found")
            return self._ml_study_management_in_transaction(
                connection, identity=identity, owner=owner, workspace=workspace,
                study_status=str(study["status"]),
            )

    def set_ml_study_lifecycle(
        self, artifact_id: object, payload: object, *, owner_principal: str,
        workspace_id: str,
    ) -> dict[str, object]:
        """Archive or restore an executed study without rewriting its evidence."""
        if not isinstance(payload, dict):
            raise ValueError("ML study lifecycle request must be an object")
        if set(payload) != {"status", "idempotency_key"}:
            raise ValueError("ML study lifecycle request has invalid fields")
        identity = _identifier(artifact_id, field="artifact_id")
        owner = _text(owner_principal, field="owner_principal", max_length=128)
        workspace = _text(workspace_id, field="workspace_id", max_length=64)
        requested = _text(payload.get("status"), field="status", max_length=16)
        if requested not in {"active", "archived"}:
            raise ValueError("status must be active or archived")
        key = _idempotency_key(payload.get("idempotency_key"))
        target = "archived" if requested == "archived" else "validated"
        request_hash = _hash_request({
            "entity_type": "ml_study_lifecycle", "entity_id": identity,
            "target_status": target,
        })
        with self._transaction() as connection:
            execute(
                connection,
                "SELECT pg_advisory_xact_lock(hashtext(:study_lock))",
                {"study_lock": f"ml-study|{workspace}|{owner}|{identity}"},
            )
            study = fetch_one(
                connection,
                """SELECT * FROM artifacts WHERE artifact_id=:artifact_id
                   AND owner_principal=:owner AND workspace_id=:workspace
                   AND kind='ml_strategy_version' FOR UPDATE""",
                {"artifact_id": identity, "owner": owner, "workspace": workspace},
            )
            if study is None or study["status"] == "superseded":
                raise ResearchNotFound("ML study not found")
            existing = fetch_one(
                connection,
                """SELECT * FROM research_transitions WHERE entity_type='artifact'
                   AND entity_id=:entity_id AND idempotency_key=:key""",
                {"entity_id": identity, "key": key},
            )
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise IdempotencyConflict("ML study lifecycle idempotency key was reused")
                result = existing["result_json"]
                if not isinstance(result, dict):
                    raise ResearchPersistenceError("stored ML study lifecycle result is invalid")
                return result

            current = str(study["status"])
            if requested == "archived":
                if current not in {"validated", "archived"}:
                    raise InvalidTransition(f"cannot archive ML study from {current}")
                management = self._ml_study_management_in_transaction(
                    connection, identity=identity, owner=owner, workspace=workspace,
                    study_status=current,
                )
                if current != "archived" and not management["can_archive"]:
                    raise InvalidTransition(str(management["reason"]))
            elif current not in {"validated", "archived"}:
                raise InvalidTransition(f"cannot restore ML study from {current}")

            if current != target:
                execute(
                    connection,
                    """UPDATE artifacts SET status=:status, updated_at=:updated_at,
                       version=version+1 WHERE artifact_id=:artifact_id""",
                    {"status": target, "updated_at": _now(), "artifact_id": identity},
                )
                study = fetch_one(
                    connection, "SELECT * FROM artifacts WHERE artifact_id=:artifact_id",
                    {"artifact_id": identity},
                )
                assert study is not None
            management = self._ml_study_management_in_transaction(
                connection, identity=identity, owner=owner, workspace=workspace,
                study_status=str(study["status"]),
            )
            result = {"study": self._artifact_row(study), "management": management}
            execute(
                connection,
                """INSERT INTO research_transitions
                   (entity_type,entity_id,idempotency_key,request_hash,target_status,result_json)
                   VALUES ('artifact',:entity_id,:key,:request_hash,:target_status,:result_json)""",
                {"entity_id": identity, "key": key, "request_hash": request_hash,
                 "target_status": target, "result_json": result},
            )
            return result

    @staticmethod
    def _ml_study_management_in_transaction(
        connection: Any, *, identity: str, owner: str, workspace: str,
        study_status: str,
    ) -> dict[str, object]:
        counts = fetch_one(
            connection,
            """SELECT
               (SELECT COUNT(*) FROM ml_training_runs WHERE workspace_id=:workspace
                 AND owner_principal=:owner AND ml_strategy_artifact_id=:artifact_id) AS training_count,
               (SELECT COUNT(*) FROM ml_prediction_runs WHERE workspace_id=:workspace
                 AND owner_principal=:owner AND ml_strategy_artifact_id=:artifact_id) AS prediction_count,
               (SELECT COUNT(*) FROM backtest_jobs WHERE workspace_id=:workspace
                 AND owner_principal=:owner AND strategy_version_artifact_id=:artifact_id) AS backtest_count,
               (SELECT COUNT(*) FROM ml_training_runs WHERE workspace_id=:workspace
                 AND owner_principal=:owner AND ml_strategy_artifact_id=:artifact_id
                 AND status NOT IN ('completed','failed','cancelled')) AS active_training_count,
               (SELECT COUNT(*) FROM ml_prediction_runs WHERE workspace_id=:workspace
                 AND owner_principal=:owner AND ml_strategy_artifact_id=:artifact_id
                 AND status NOT IN ('completed','failed','cancelled')) AS active_prediction_count,
               (SELECT COUNT(*) FROM backtest_jobs WHERE workspace_id=:workspace
                 AND owner_principal=:owner AND strategy_version_artifact_id=:artifact_id
                 AND status NOT IN ('completed','failed','cancelled')) AS active_backtest_count""",
            {"artifact_id": identity, "owner": owner, "workspace": workspace},
        )
        assert counts is not None
        history_count = sum(int(counts[field]) for field in (
            "training_count", "prediction_count", "backtest_count",
        ))
        active_count = sum(int(counts[field]) for field in (
            "active_training_count", "active_prediction_count", "active_backtest_count",
        ))
        archived = study_status == "archived"
        if archived:
            reason = "研究已归档；全部运行与制品仍可审计，可恢复后继续使用"
        elif history_count == 0:
            reason = "尚未执行，可删除研究定义；删除不会物理移除审计记录"
        elif active_count:
            reason = "仍有训练、预测或回测任务进行中，结束后才可归档"
        else:
            reason = "已产生运行证据，只能归档；模型、预测、信号与回测结果会保留"
        return {
            "lifecycle_status": "archived" if archived else "active",
            "can_delete": not archived and history_count == 0,
            "can_archive": not archived and history_count > 0 and active_count == 0,
            "can_restore": archived,
            "history_count": history_count,
            "active_run_count": active_count,
            "reason": reason,
        }

    def supersede_unexecuted_ml_study(
        self, artifact_id: object, *, owner_principal: str, workspace_id: str,
    ) -> dict[str, object]:
        """Hide one never-executed ML study while preserving its audit history.

        Training, prediction and Backtest rows are immutable execution evidence.
        Once any such row exists, the study cannot be deleted.  A safe delete is
        therefore an atomic status transition for the strategy and every approval
        that authorized it, never a physical row deletion.
        """
        identity = _identifier(artifact_id, field="artifact_id")
        owner = _text(owner_principal, field="owner_principal", max_length=128)
        workspace = _text(workspace_id, field="workspace_id", max_length=64)
        with self._transaction() as connection:
            execute(
                connection,
                "SELECT pg_advisory_xact_lock(hashtext(:study_lock))",
                {"study_lock": f"ml-study|{workspace}|{owner}|{identity}"},
            )
            study = fetch_one(
                connection,
                """SELECT * FROM artifacts WHERE artifact_id=:artifact_id
                   AND owner_principal=:owner AND workspace_id=:workspace
                   AND kind='ml_strategy_version' FOR UPDATE""",
                {"artifact_id": identity, "owner": owner, "workspace": workspace},
            )
            if study is None:
                raise ResearchNotFound("ML study not found")

            approvals = execute(
                connection,
                """SELECT * FROM artifacts WHERE owner_principal=:owner
                   AND workspace_id=:workspace AND kind='ml_strategy_approval'
                   AND content ->> 'ml_strategy_artifact_id'=:artifact_id
                   ORDER BY created_at,artifact_id FOR UPDATE""",
                {"artifact_id": identity, "owner": owner, "workspace": workspace},
            )
            if study["status"] != "superseded":
                dependencies = fetch_one(
                    connection,
                    """SELECT
                       (SELECT COUNT(*) FROM ml_training_runs WHERE workspace_id=:workspace
                         AND owner_principal=:owner AND ml_strategy_artifact_id=:artifact_id) AS training_count,
                       (SELECT COUNT(*) FROM ml_prediction_runs WHERE workspace_id=:workspace
                         AND owner_principal=:owner AND ml_strategy_artifact_id=:artifact_id) AS prediction_count,
                       (SELECT COUNT(*) FROM backtest_jobs WHERE workspace_id=:workspace
                         AND owner_principal=:owner AND strategy_version_artifact_id=:artifact_id) AS backtest_count""",
                    {"artifact_id": identity, "owner": owner, "workspace": workspace},
                )
                assert dependencies is not None
                if any(int(dependencies[field]) > 0 for field in (
                    "training_count", "prediction_count", "backtest_count",
                )):
                    raise InvalidTransition(
                        "ML study with training, prediction, or backtest history cannot be deleted"
                    )

                targets = [study, *[row for row in approvals if row["status"] != "superseded"]]
                for row in targets:
                    current = str(row["status"])
                    if "superseded" not in ARTIFACT_TRANSITIONS.get(current, set()):
                        raise InvalidTransition(
                            f"cannot delete ML study artifact from {current}"
                        )
                now = _now()
                for row in targets:
                    target_id = str(row["artifact_id"])
                    execute(
                        connection,
                        """UPDATE artifacts SET status='superseded', updated_at=:updated_at,
                           version=version+1 WHERE artifact_id=:artifact_id""",
                        {"artifact_id": target_id, "updated_at": now},
                    )
                    updated = fetch_one(
                        connection, "SELECT * FROM artifacts WHERE artifact_id=:artifact_id",
                        {"artifact_id": target_id},
                    )
                    assert updated is not None
                    result = self._artifact_row(updated)
                    transition_key = f"ml-study-delete-{identity}-{target_id}"
                    request_hash = _hash_request({
                        "entity_type": "artifact", "entity_id": target_id,
                        "target_status": "superseded",
                    })
                    execute(
                        connection,
                        """INSERT INTO research_transitions
                           (entity_type,entity_id,idempotency_key,request_hash,target_status,result_json)
                           VALUES ('artifact',:entity_id,:idempotency_key,:request_hash,'superseded',:result_json)""",
                        {"entity_id": target_id, "idempotency_key": transition_key,
                         "request_hash": request_hash, "result_json": result},
                    )
                study = fetch_one(
                    connection, "SELECT * FROM artifacts WHERE artifact_id=:artifact_id",
                    {"artifact_id": identity},
                )
                assert study is not None

            return {
                "study": self._artifact_row(study),
                "invalidated_approval_ids": [str(row["artifact_id"]) for row in approvals],
            }

    def get_ml_artifact_metadata(
        self, artifact_id: object, *, owner_principal: str, workspace_id: str,
    ) -> dict[str, object]:
        """Read one ML artifact after stripping every potentially large row array in SQL."""
        identity = _identifier(artifact_id, field="artifact_id")
        row = self._fetch_one(
            """SELECT artifact_id, task_id, experiment_id, owner_principal, workspace_id,
                      kind, status,
                      content - ARRAY['rows', 'signals', 'bars', 'universe']::text[] AS content,
                      content_sha256, lineage, trace_id, created_at, updated_at, version
               FROM artifacts WHERE artifact_id=:artifact_id AND owner_principal=:owner
                 AND workspace_id=:workspace
                 AND kind IN ('ml_strategy_version', 'ml_strategy_approval', 'ml_model',
                              'ml_model_bundle', 'ml_regime_snapshot',
                              'ml_prediction_snapshot', 'signal_snapshot')""",
            {"artifact_id": identity, "owner": owner_principal, "workspace": workspace_id},
        )
        if row is None:
            raise ResearchNotFound("ML artifact not found")
        return self._artifact_row(row)

    def get_strategy_approval(
        self, *, owner_principal: str, workspace_id: str, strategy_version_artifact_id: str
    ) -> dict[str, object] | None:
        row = self._fetch_one(
            """SELECT * FROM artifacts
               WHERE owner_principal = :owner AND workspace_id = :workspace AND kind = 'strategy_approval'
                 AND content ->> 'strategy_version_artifact_id' = :version_id
               ORDER BY created_at DESC, artifact_id DESC LIMIT 1""",
            {"owner": owner_principal, "workspace": workspace_id, "version_id": strategy_version_artifact_id},
        )
        return None if row is None else self._artifact_row(row)

    def get_ml_strategy_approval(
        self, *, owner_principal: str, workspace_id: str, ml_strategy_artifact_id: str
    ) -> dict[str, object] | None:
        row = self._fetch_one(
            """SELECT * FROM artifacts
               WHERE owner_principal = :owner AND workspace_id = :workspace
                 AND kind = 'ml_strategy_approval' AND status = 'validated'
                 AND content ->> 'ml_strategy_artifact_id' = :strategy_id
                 AND content ->> 'decision' = 'approved'
                 AND content ->> 'execution_authorized' = 'true'
               ORDER BY created_at DESC, artifact_id DESC LIMIT 1""",
            {"owner": owner_principal, "workspace": workspace_id, "strategy_id": ml_strategy_artifact_id},
        )
        return None if row is None else self._artifact_row(row)

    def list_ml_prediction_rows(
        self, *, artifact_id: str, owner_principal: str, workspace_id: str,
        query: str, limit: int, offset: int,
    ) -> dict[str, object]:
        """Filter and page a prediction JSON array inside PostgreSQL."""
        artifact = self._fetch_one(
            """SELECT artifact_id, jsonb_typeof(content -> 'rows') AS rows_type
               FROM artifacts WHERE artifact_id = :artifact_id AND owner_principal = :owner
                 AND workspace_id = :workspace AND kind = 'ml_prediction_snapshot'""",
            {"artifact_id": artifact_id, "owner": owner_principal, "workspace": workspace_id},
        )
        if artifact is None:
            raise ResearchNotFound("prediction artifact not found")
        if artifact.get("rows_type") != "array":
            raise ValueError("prediction artifact rows are invalid")
        escaped = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        needle = f"%{escaped}%"
        rows = self._execute(
            """WITH matching AS (
                   SELECT value, ordinality
                   FROM artifacts a,
                        jsonb_array_elements(a.content -> 'rows') WITH ORDINALITY AS item(value, ordinality)
                   WHERE a.artifact_id = :artifact_id
                     AND (:query = '' OR concat_ws(' ', value ->> 'symbol', value ->> 'session',
                                                    value ->> 'rank') ILIKE :needle ESCAPE '\\')
               ), paged AS (
                   SELECT jsonb_strip_nulls(jsonb_build_object(
                       'session', value -> 'session', 'rank', value -> 'rank',
                       'symbol', value -> 'symbol', 'score', value -> 'score',
                       'regime', value -> 'regime', 'expert_key', value -> 'expert_key',
                       'model_artifact_id', value -> 'model_artifact_id'
                   )) AS row
                   FROM matching ORDER BY ordinality LIMIT :limit OFFSET :offset
               ), total AS (SELECT COUNT(*)::bigint AS count FROM matching)
               SELECT paged.row, total.count FROM total LEFT JOIN paged ON TRUE""",
            {
                "artifact_id": artifact_id, "query": query.strip(), "needle": needle,
                "limit": limit, "offset": offset,
            },
        )
        total = int(rows[0]["count"] if rows else 0)
        return {"rows": [row["row"] for row in rows if row.get("row") is not None], "total": total}

    def list_task_options(
        self, *, owner_principal: str, limit: int = 50
    ) -> list[dict[str, object]]:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        rows = self._execute(
            """SELECT task_id, title, status, created_at, updated_at
               FROM research_tasks WHERE owner_principal = :owner
               ORDER BY created_at DESC, task_id DESC LIMIT :limit""",
            {"owner": owner_principal, "limit": limit},
        )
        return [_row_dict(row) for row in rows]

    def list_strategy_artifacts(
        self,
        *,
        owner_principal: str,
        lifecycle: str = "active",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        """Direct paginated strategy query; never truncates via generic artifact lists."""
        if lifecycle not in {"active", "superseded", "all"}:
            raise ValueError("lifecycle must be active, superseded, or all")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError("offset must be non-negative")
        status_sql = "AND status <> 'superseded'" if lifecycle == "active" else (
            "AND status = 'superseded'" if lifecycle == "superseded" else ""
        )
        params = {"owner": owner_principal, "limit": limit, "offset": offset}
        rows = self._execute(
            f"""SELECT * FROM artifacts WHERE owner_principal = :owner
                 AND kind IN ('strategy_draft', 'strategy_version') {status_sql}
                 ORDER BY created_at DESC, artifact_id DESC LIMIT :limit OFFSET :offset""",
            params,
        )
        total = self._fetch_one(
            f"""SELECT COUNT(*) AS total FROM artifacts WHERE owner_principal = :owner
                 AND kind IN ('strategy_draft', 'strategy_version') {status_sql}""",
            {"owner": owner_principal},
        )
        return {
            "strategies": [self._artifact_row(row) for row in rows],
            "total": int(total["total"] if total else 0),
            "limit": limit,
            "offset": offset,
            "lifecycle": lifecycle,
        }

    def list_strategy_versions(
        self, *, owner_principal: str, strategy_id: str, limit: int = 1_000
    ) -> list[dict[str, object]]:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 10_000:
            raise ValueError("limit must be between 1 and 10000")
        rows = self._execute(
            """SELECT * FROM artifacts WHERE owner_principal = :owner
                 AND kind = 'strategy_version' AND content ->> 'strategy_id' = :strategy_id
                 ORDER BY created_at DESC, artifact_id DESC LIMIT :limit""",
            {"owner": owner_principal, "strategy_id": strategy_id, "limit": limit},
        )
        return [self._artifact_row(row) for row in rows]

    def strategy_version_page(self, *, owner_principal: str, strategy_id: str,
                              limit: int = 1000, offset: int = 0) -> dict[str, object]:
        if (isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000
                or isinstance(offset, bool) or not isinstance(offset, int) or offset < 0):
            raise ValueError("invalid strategy version pagination")
        row = self._fetch_one(
            """WITH versions AS (
                SELECT artifact_id, status, content->>'version_id' AS version_id,
                       content->>'source_fingerprint' AS source_fingerprint, created_at
                FROM artifacts WHERE owner_principal=:owner AND kind='strategy_version'
                  AND content->>'strategy_id'=:strategy
            ), page AS (SELECT * FROM versions ORDER BY created_at DESC, artifact_id DESC
                        LIMIT :limit OFFSET :offset)
            SELECT (SELECT COUNT(*) FROM versions) AS total,
                   COALESCE((SELECT jsonb_agg(to_jsonb(page) ORDER BY created_at DESC, artifact_id DESC)
                             FROM page), '[]'::jsonb) AS versions""",
            {"owner": owner_principal, "strategy": strategy_id, "limit": limit, "offset": offset})
        return {**row, "limit": limit, "offset": offset}

    def list_strategy_approvals(
        self, *, owner_principal: str, limit: int = 10_000
    ) -> list[dict[str, object]]:
        rows = self._execute(
            """SELECT * FROM artifacts WHERE owner_principal = :owner
                 AND kind = 'strategy_approval' ORDER BY created_at DESC, artifact_id DESC
                 LIMIT :limit""",
            {"owner": owner_principal, "limit": limit},
        )
        return [self._artifact_row(row) for row in rows]

    def list_validated_strategy_versions(
        self, *, owner_principal: str, limit: int = 10_000
    ) -> list[dict[str, object]]:
        rows = self._execute(
            """SELECT * FROM artifacts WHERE owner_principal = :owner
                 AND kind = 'strategy_version' AND status = 'validated'
                 ORDER BY created_at DESC, artifact_id DESC LIMIT :limit""",
            {"owner": owner_principal, "limit": limit},
        )
        return [self._artifact_row(row) for row in rows]

    def transition(
        self,
        entity_type: object,
        entity_id: object,
        target_status: object,
        idempotency_key: object,
        *, progress: object = None, require_completion_evidence: bool = False, _connection=None,
    ) -> dict[str, object]:
        entity_type = _text(entity_type, field="entity_type", max_length=32)
        entity_id = _identifier(entity_id, field="entity_id")
        target_status = _text(target_status, field="target_status", max_length=32)
        idempotency_key = _idempotency_key(idempotency_key)
        config = {
            "research_task": ("research_tasks", TASK_TRANSITIONS, self._task_row),
            "experiment": ("experiments", EXPERIMENT_TRANSITIONS, self._experiment_row),
            "artifact": ("artifacts", ARTIFACT_TRANSITIONS, self._artifact_row),
        }.get(entity_type)
        if config is None:
            raise ValueError("entity_type must be research_task, experiment, or artifact")
        table, transitions, row_mapper = config
        if progress is not None and entity_type != "research_task":
            raise ValueError("progress is only supported for research tasks")
        checkpoint = _progress_payload(progress) if progress is not None else None
        request_data = {
                "entity_type": entity_type,
                "entity_id": entity_id,
                "target_status": target_status,
            }
        if checkpoint is not None:
            request_data["progress"] = checkpoint
        request_hash = _hash_request(request_data)
        with (nullcontext(_connection) if _connection is not None else self._transaction()) as connection:
            row = fetch_one(
                connection,
                f"SELECT * FROM {table} WHERE {self._id_column(entity_type)} = :entity_id FOR UPDATE",
                {"entity_id": entity_id},
            )
            if row is None:
                raise ResearchNotFound(f"{entity_type} not found")
            existing = fetch_one(
                connection,
                """SELECT * FROM research_transitions
                WHERE entity_type = :entity_type AND entity_id = :entity_id AND idempotency_key = :idempotency_key""",
                {"entity_type": entity_type, "entity_id": entity_id, "idempotency_key": idempotency_key},
            )
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise IdempotencyConflict("transition idempotency key was reused")
                result = existing["result_json"]
                if not isinstance(result, dict):
                    raise ResearchPersistenceError("stored transition result is invalid")
                return result
            current = row["status"]
            if checkpoint is not None and current in {"completed", "failed", "cancelled"}:
                raise InvalidTransition("terminal research checkpoint cannot be changed")
            if checkpoint is not None:
                references = checkpoint["linked_objects"] + [
                    {"kind": "artifact", "id": identity} for identity in checkpoint["completion_evidence"]]
                for reference in references:
                    ref_table, column = {"artifact": ("artifacts", "artifact_id"),
                                         "experiment": ("experiments", "experiment_id")}[reference["kind"]]
                    linked = fetch_one(connection, f"SELECT * FROM {ref_table} WHERE {column}=:identity",
                                       {"identity": reference["id"]})
                    if (linked is None or linked["task_id"] != entity_id
                            or linked["owner_principal"] != row["owner_principal"]
                            or linked.get("workspace_id") != row.get("workspace_id")):
                        raise ResearchNotFound("research checkpoint reference not found")
                    if reference["id"] in checkpoint["completion_evidence"] and (
                        linked["status"] != "validated" or linked.get("kind") not in
                        (PRODUCER_OWNED_ARTIFACT_KINDS - {"strategy_draft", "strategy_approval", "ml_strategy_approval", "data_readiness"}
                         | {"research_report", "evidence"})
                    ):
                        raise InvalidTransition("research completion evidence is not validated")
                if checkpoint["stage"] == "completed" and target_status != "completed":
                    raise InvalidTransition("completed checkpoint requires completed task status")
            if entity_type == "research_task" and target_status == "completed" and require_completion_evidence:
                proof = checkpoint or row.get("progress")
                if (not proof or proof["stage"] != "completed" or not proof["completion_evidence"]
                        or proof["next_action"] is not None or proof["blocked_reason"] is not None):
                    raise InvalidTransition("research completion requires an explicit validated evidence checkpoint")
                for job_table in ("experiments", "ml_training_runs", "ml_prediction_runs", "backtest_jobs", "factor_jobs", "optimization_jobs"):
                    active = fetch_one(connection,
                        f"SELECT COUNT(*) AS count FROM {job_table} WHERE task_id=:task AND status NOT IN ('completed','failed','cancelled')",
                        {"task": entity_id})
                    if active and active["count"]:
                        raise InvalidTransition("research still has unfinished domain work")
                demand_table = fetch_one(connection, "SELECT to_regclass('data_demands') AS relation")
                if demand_table is not None and demand_table.get("relation") is not None:
                    active_demand = fetch_one(connection, """SELECT COUNT(*) AS count FROM data_demands
                        WHERE task_id=:task AND status NOT IN ('ready','partial','failed','cancelled')""",
                        {"task": entity_id})
                    if active_demand and active_demand["count"]:
                        raise InvalidTransition("research still has unfinished domain work")
            if target_status not in transitions[current]:
                raise InvalidTransition(
                    f"cannot transition {entity_type} from {current} to {target_status}"
                )
            if target_status == current and checkpoint is None:
                result = row_mapper(row)
                execute(
                    connection,
                    """INSERT INTO research_transitions
                    (entity_type, entity_id, idempotency_key, request_hash, target_status, result_json)
                    VALUES (:entity_type, :entity_id, :idempotency_key, :request_hash, :target_status, :result_json)""",
                    {"entity_type": entity_type, "entity_id": entity_id, "idempotency_key": idempotency_key,
                     "request_hash": request_hash, "target_status": target_status, "result_json": result},
                )
                return result
            now = _now()
            if checkpoint is not None:
                execute(connection, "UPDATE research_tasks SET progress=:progress WHERE task_id=:task",
                        {"progress": checkpoint, "task": entity_id})
            execute(
                connection,
                f"UPDATE {table} SET status = :status, updated_at = :updated_at, version = version + 1 WHERE {self._id_column(entity_type)} = :entity_id",
                {"status": target_status, "updated_at": now, "entity_id": entity_id},
            )
            updated = fetch_one(
                connection,
                f"SELECT * FROM {table} WHERE {self._id_column(entity_type)} = :entity_id",
                {"entity_id": entity_id},
            )
            assert updated is not None
            result = row_mapper(updated)
            execute(
                connection,
                """INSERT INTO research_transitions
                (entity_type, entity_id, idempotency_key, request_hash, target_status, result_json)
                VALUES (:entity_type, :entity_id, :idempotency_key, :request_hash, :target_status, :result_json)""",
                {"entity_type": entity_type, "entity_id": entity_id, "idempotency_key": idempotency_key,
                 "request_hash": request_hash, "target_status": target_status, "result_json": result},
            )
            return result

    @staticmethod
    def _id_column(entity_type: str) -> str:
        return {
            "research_task": "task_id",
            "experiment": "experiment_id",
            "artifact": "artifact_id",
        }[entity_type]

    @staticmethod
    def _task_payload(payload: object) -> dict[str, str]:
        if not isinstance(payload, dict):
            raise ValueError("research task request must be an object")
        _reject_unknown(payload, {"owner_principal", "title", "objective", "trace_id", "idempotency_key"})
        return {
            "owner_principal": _text(payload.get("owner_principal"), field="owner_principal", max_length=128),
            "title": _text(payload.get("title"), field="title", max_length=200),
            "objective": _text(payload.get("objective"), field="objective", max_length=4000),
            "trace_id": _trace_id(payload.get("trace_id")),
            "idempotency_key": _idempotency_key(payload.get("idempotency_key")),
        }

    @staticmethod
    def _experiment_payload(payload: object) -> dict[str, object]:
        if not isinstance(payload, dict):
            raise ValueError("experiment request must be an object")
        _reject_unknown(payload, {"task_id", "name", "input_snapshot", "trace_id", "idempotency_key"})
        snapshot, _ = _snapshot(payload.get("input_snapshot"))
        return {
            "task_id": _identifier(payload.get("task_id"), field="task_id"),
            "name": _text(payload.get("name"), field="name", max_length=200),
            "input_snapshot": snapshot,
            "trace_id": _trace_id(payload.get("trace_id")),
            "idempotency_key": _idempotency_key(payload.get("idempotency_key")),
        }

    @staticmethod
    def _artifact_payload(payload: object) -> dict[str, object]:
        if not isinstance(payload, dict):
            raise ValueError("artifact request must be an object")
        _reject_unknown(
            payload,
            {"task_id", "experiment_id", "kind", "content", "lineage", "trace_id", "idempotency_key"},
        )
        kind = _text(payload.get("kind"), field="kind", max_length=64)
        raw_content = payload.get("content")
        if not isinstance(raw_content, dict):
            raise ValueError("content must be an object")
        if kind == "web_research_evidence":
            raw_content = validate_web_research_evidence(raw_content)
        content, content_json = _canonical_json(
            raw_content, field="content", max_bytes=MAX_ARTIFACT_JSON_BYTES
        )
        lineage, _ = _lineage(payload.get("lineage", []))
        return {
            "task_id": _identifier(payload.get("task_id"), field="task_id"),
            "experiment_id": (
                _identifier(payload["experiment_id"], field="experiment_id")
                if payload.get("experiment_id") is not None
                else None
            ),
            "kind": kind,
            "content": content,
            "content_sha256": hashlib.sha256(content_json.encode("utf-8")).hexdigest(),
            "lineage": lineage,
            "trace_id": _trace_id(payload.get("trace_id")),
            "idempotency_key": _idempotency_key(payload.get("idempotency_key")),
        }

    @staticmethod
    def _task_row(row: dict[str, Any]) -> dict[str, object]:
        result = _row_dict(row)
        result.pop("continuation_permission", None)
        result.pop("continuation_budget", None)
        result.pop("continuation_checked_at", None)
        result.pop("continuation_blocked_reason", None)
        result.pop("continuation_blocked_event_key", None)
        result.pop("idempotency_key", None)
        result.pop("request_hash", None)
        return result

    @staticmethod
    def _experiment_row(row: dict[str, Any]) -> dict[str, object]:
        result = _row_dict(row)
        result.pop("idempotency_key", None)
        result.pop("request_hash", None)
        result["input_snapshot"] = result.pop("input_snapshot") or {}
        return result

    @staticmethod
    def _artifact_row(row: dict[str, Any]) -> dict[str, object]:
        result = _row_dict(row)
        result.pop("idempotency_key", None)
        result.pop("request_hash", None)
        result["content"] = result.pop("content") or {}
        result["lineage"] = result.pop("lineage") or []
        return result
