"""Owner-scoped durable product conversations (ADR-0024)."""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .db import PgStoreMixin


_PRINCIPAL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,127}$")
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_STATUSES = {"active", "archived"}


class ConversationError(RuntimeError):
    pass


class ConversationNotFound(ConversationError):
    pass


class ConversationConflict(ConversationError):
    pass


class ConversationPersistenceError(ConversationError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: object, *, field: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    normalized = " ".join(value.split())
    if not normalized:
        raise ValueError(f"{field} must not be empty")
    if len(normalized) > maximum:
        raise ValueError(f"{field} exceeds {maximum} characters")
    return normalized


def _owner(value: object) -> str:
    normalized = _text(value, field="owner_principal", maximum=128)
    if _PRINCIPAL.fullmatch(normalized) is None:
        raise ValueError("owner_principal is invalid")
    return normalized


def _identifier(value: object, field: str) -> str:
    normalized = _text(value, field=field, maximum=128)
    if _IDENTIFIER.fullmatch(normalized) is None:
        raise ValueError(f"{field} is invalid")
    return normalized


def deterministic_title(content: object) -> str:
    """Return a stable, bounded title without invoking a model."""

    normalized = _text(content, field="content", maximum=12_000)
    return normalized if len(normalized) <= 48 else f"{normalized[:47]}…"


class ConversationCatalogStore(PgStoreMixin):
    SCHEMA_DDL = [
        """
        CREATE TABLE IF NOT EXISTS product_conversations (
            conversation_id TEXT PRIMARY KEY,
            owner_principal TEXT NOT NULL,
            runtime_session_id TEXT NOT NULL UNIQUE,
            trace_id TEXT NOT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL,
            pinned BOOLEAN NOT NULL DEFAULT FALSE,
            message_count INTEGER NOT NULL DEFAULT 0,
            last_message_preview TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        ALTER TABLE product_conversations ADD COLUMN IF NOT EXISTS execution_state TEXT
            CHECK (execution_state IS NULL OR execution_state='isolated')
        """,
        """
        CREATE INDEX IF NOT EXISTS product_conversations_owner_catalog
            ON product_conversations(owner_principal, status, pinned DESC, updated_at DESC, conversation_id)
        """,
        """
        CREATE TABLE IF NOT EXISTS product_conversation_messages (
            message_id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL REFERENCES product_conversations(conversation_id),
            owner_principal TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            workflow_sequence INTEGER,
            created_at TIMESTAMPTZ NOT NULL,
            UNIQUE(conversation_id, sequence)
        )
        """,
        "ALTER TABLE product_conversation_messages ADD COLUMN IF NOT EXISTS workflow_sequence INTEGER",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS product_conversation_messages_workflow_sequence
            ON product_conversation_messages(conversation_id, workflow_sequence)
            WHERE workflow_sequence IS NOT NULL
        """,
        """
        CREATE INDEX IF NOT EXISTS product_conversation_messages_replay
            ON product_conversation_messages(owner_principal, conversation_id, sequence)
        """,
        """
        CREATE TABLE IF NOT EXISTS product_conversation_execution_options (
            conversation_id TEXT PRIMARY KEY REFERENCES product_conversations(conversation_id) ON DELETE CASCADE,
            owner_principal TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            revision BIGINT NOT NULL CHECK (revision > 0),
            options_json JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS product_conversation_execution_options_scope
            ON product_conversation_execution_options(owner_principal, workspace_id, conversation_id)
        """,
    ]

    def __init__(self, database_url: str | None = None) -> None:
        try:
            super().__init__(database_url)
        except SQLAlchemyError as exc:
            raise ConversationPersistenceError("conversation catalog is unavailable") from exc

    def create(self, owner: object, runtime_session_id: object, trace_id: object) -> dict[str, object]:
        owner = _owner(owner)
        runtime_session_id = _identifier(runtime_session_id, "runtime_session_id")
        trace_id = _identifier(trace_id, "trace_id")
        conversation_id = f"conversation_{uuid.uuid4().hex}"
        now = _now()
        try:
            with self._lock, self.engine.begin() as connection:
                binding = connection.execute(text("""SELECT w.workspace_id
                    FROM users u JOIN workspaces w ON w.owner_user_id=u.user_id
                    JOIN workspace_memberships m ON m.workspace_id=w.workspace_id AND m.user_id=u.user_id
                    WHERE u.username=:owner AND w.kind='personal' AND m.role='owner'
                    ORDER BY w.workspace_id LIMIT 1"""), {"owner": owner}).mappings().first()
                if binding is None:
                    raise ConversationConflict("active personal Workspace is required")
                workspace_id = str(binding["workspace_id"])
                # Serialize conversation admission with Workspace reset begin.
                connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                                   {"scope": f"workspace-reset|{workspace_id}"})
                available = connection.execute(text("""SELECT w.workspace_id
                    FROM workspaces w JOIN users u ON u.user_id=w.owner_user_id
                    JOIN workspace_memberships m ON m.workspace_id=w.workspace_id AND m.user_id=u.user_id
                    WHERE w.workspace_id=:workspace AND u.username=:owner AND u.status='active'
                      AND w.status='active' AND m.status='active' AND m.role='owner'
                    FOR SHARE OF w"""),
                    {"workspace": workspace_id, "owner": owner}).first()
                if available is None:
                    raise ConversationConflict("personal Workspace is currently unavailable")
                row = connection.execute(text("""INSERT INTO product_conversations
                    (conversation_id, owner_principal, runtime_session_id, trace_id, title, status,
                     pinned, message_count, last_message_preview, created_at, updated_at)
                    VALUES (:conversation_id, :owner, :runtime_session_id, :trace_id, '新投研对话',
                            'active', FALSE, 0, '', :now, :now)
                    RETURNING *"""),
                    {"conversation_id": conversation_id, "owner": owner,
                     "runtime_session_id": runtime_session_id, "trace_id": trace_id,
                     "now": now}).mappings().first()
                row = None if row is None else dict(row)
        except SQLAlchemyError as exc:
            raise ConversationPersistenceError("conversation could not be created") from exc
        assert row is not None
        return self._public(row)

    @staticmethod
    def workspace_reset_sessions(connection, *, owner: str, workspace: str,
                                  limit: int) -> list[dict[str, str]]:
        """Return every durable conversation session in one exact Workspace."""
        rows = connection.execute(text("""SELECT conversation_id, runtime_session_id AS session_id,
                trace_id FROM product_conversations
            WHERE owner_principal=:owner AND workspace_id=:workspace
            ORDER BY conversation_id LIMIT :limit"""),
            {"owner": owner, "workspace": workspace, "limit": limit}).mappings().all()
        return [{"conversation_id": str(row["conversation_id"]),
                 "session_id": str(row["session_id"]), "trace_id": str(row["trace_id"])}
                for row in rows]

    @staticmethod
    def archive_workspace_reset_sessions(connection, *, owner: str, workspace: str,
                                         sessions: list[dict[str, str]], now) -> list[str]:
        """Archive exactly the conversations whose runtime sessions were released."""
        conversation_ids = [row["conversation_id"] for row in sessions]
        if not conversation_ids:
            return []
        params: dict[str, object] = {"owner": owner, "workspace": workspace, "now": now}
        names: list[str] = []
        for index, conversation_id in enumerate(conversation_ids):
            name = f"conversation_{index}"
            names.append(f":{name}")
            params[name] = conversation_id
        id_list = ", ".join(names)
        connection.execute(text(f"""UPDATE product_conversations
            SET status='archived', updated_at=:now
            WHERE owner_principal=:owner AND workspace_id=:workspace
              AND status='active' AND conversation_id IN ({id_list})"""), params)
        rows = connection.execute(text(f"""SELECT conversation_id, status
            FROM product_conversations
            WHERE owner_principal=:owner AND workspace_id=:workspace
              AND conversation_id IN ({id_list})
            ORDER BY conversation_id"""), params).mappings().all()
        if len(rows) != len(conversation_ids) or any(row["status"] != "archived" for row in rows):
            return []
        return [str(row["conversation_id"]) for row in rows]

    def get(self, owner: object, conversation_id: object) -> dict[str, object]:
        owner = _owner(owner)
        conversation_id = _identifier(conversation_id, "conversation_id")
        row = self._fetch_one(
            "SELECT * FROM product_conversations WHERE owner_principal = :owner AND conversation_id = :id",
            {"owner": owner, "id": conversation_id},
        )
        if row is None:
            raise ConversationNotFound("conversation not found")
        return self._public(row)

    def get_by_runtime_session(self, owner: object, session_id: object) -> dict[str, object]:
        owner = _owner(owner)
        session_id = _identifier(session_id, "session_id")
        row = self._fetch_one(
            "SELECT * FROM product_conversations WHERE owner_principal = :owner AND runtime_session_id = :id",
            {"owner": owner, "id": session_id},
        )
        if row is None:
            raise ConversationNotFound("conversation not found")
        return self._public(row)

    def list(self, owner: object, *, status: object = "active", search: object = "", limit: object = 20, offset: object = 0) -> dict[str, object]:
        owner = _owner(owner)
        if status not in _STATUSES:
            raise ValueError("status must be active or archived")
        if not isinstance(search, str):
            raise ValueError("search must be a string")
        search = " ".join(search.split())[:120]
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0 or offset > 10_000:
            raise ValueError("offset must be between 0 and 10000")
        params = {"owner": owner, "status": status, "search": f"%{search}%", "limit": limit, "offset": offset}
        where = "owner_principal = :owner AND status = :status AND (:search = '%%' OR title ILIKE :search OR last_message_preview ILIKE :search)"
        rows = self._execute(
            f"SELECT * FROM product_conversations WHERE {where} ORDER BY pinned DESC, updated_at DESC, conversation_id LIMIT :limit OFFSET :offset",
            params,
        )
        total = self._fetch_one(f"SELECT COUNT(*) AS total FROM product_conversations WHERE {where}", params)
        return {"conversations": [self._public(row) for row in rows], "total": int((total or {}).get("total", 0)), "limit": limit, "offset": offset}

    def append_user_message(self, owner: object, conversation_id: object, content: object,
                            *, expected_previous_sequence: int | None = None) -> dict[str, object]:
        owner = _owner(owner)
        conversation_id = _identifier(conversation_id, "conversation_id")
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        content = content.strip()
        if not content:
            raise ValueError("content must not be empty")
        if len(content) > 12_000:
            raise ValueError("content exceeds 12000 characters")
        now = _now()
        with self._transaction() as connection:
            row = connection.execute(
                text("SELECT * FROM product_conversations WHERE owner_principal = :owner AND conversation_id = :id FOR UPDATE"),
                {"owner": owner, "id": conversation_id},
            ).mappings().first()
            if row is None:
                raise ConversationNotFound("conversation not found")
            if row["status"] != "active":
                raise ConversationConflict("archived conversation cannot receive messages")
            if row.get("execution_state") == "isolated":
                raise ConversationConflict("session isolated after verified interruption")
            # Compare under the same row lock as the append: two tabs can
            # verify one failed prompt, but only one may enqueue its retry.
            if expected_previous_sequence is not None and (
                    type(expected_previous_sequence) is not int or expected_previous_sequence < 1
                    or expected_previous_sequence != int(row["message_count"])):
                raise ConversationConflict("retry target is no longer the latest message")
            sequence = int(row["message_count"]) + 1
            title = deterministic_title(content) if sequence == 1 else str(row["title"])
            preview_content = _text(content, field="content", maximum=12_000)
            preview = preview_content if len(preview_content) <= 120 else f"{preview_content[:119]}…"
            message_id = f"message_{uuid.uuid4().hex}"
            connection.execute(
                text(
                    """INSERT INTO product_conversation_messages
                    (message_id, conversation_id, owner_principal, sequence, role, content, created_at)
                    VALUES (:message_id, :conversation_id, :owner, :sequence, 'user', :content, :now)"""
                ),
                {"message_id": message_id, "conversation_id": conversation_id, "owner": owner,
                 "sequence": sequence, "content": content, "now": now},
            )
            connection.execute(
                text(
                    """UPDATE product_conversations SET title = :title, message_count = :sequence,
                    last_message_preview = :preview, updated_at = :now WHERE conversation_id = :conversation_id"""
                ),
                {"title": title, "sequence": sequence, "preview": preview,
                 "now": now, "conversation_id": conversation_id},
            )
        return {"message_id": message_id, "sequence": sequence, "role": "user", "content": content, "created_at": now}

    @staticmethod
    def _research_reply_ranges(connection, owner, conversation_id):
        # Use the same open sequence interval as ADR-0119 answer settlement.
        # A delayed catalog write has a new row sequence, but its workflow
        # sequence still belongs to the original dispatch.
        rows = connection.execute(text("""
            SELECT r.source_message_id, r.source_message_sequence, r.source_message_sha256,
                   m.content, t.terminal_sequence, first_receipt.start_sequence
            FROM research_data_continuations r
            JOIN product_conversations c ON c.conversation_id=r.conversation_id
              AND c.owner_principal=r.owner_principal AND c.workspace_id=r.workspace_id
              AND c.runtime_session_id=r.session_id AND c.trace_id=r.trace_id
            JOIN product_conversation_messages m ON m.message_id=r.source_message_id
              AND m.conversation_id=c.conversation_id AND m.owner_principal=c.owner_principal
              AND m.workspace_id=c.workspace_id AND m.role='user' AND m.sequence=r.source_message_sequence
            JOIN agent_runtime_turns t ON t.root_run_id=r.dispatch_root_id
              AND t.owner_principal=r.owner_principal AND t.workspace_id=r.workspace_id
              AND t.session_id=r.session_id AND t.trace_id=r.trace_id
              AND t.authority_boot_id=r.dispatch_boot_id
            CROSS JOIN LATERAL (
                SELECT min(a.sequence) AS start_sequence FROM agent_runtime_receipts a
                WHERE a.owner_principal=r.owner_principal AND a.workspace_id=r.workspace_id
                  AND a.session_id=r.session_id AND a.trace_id=r.trace_id
                  AND a.receipt_json->>'root_run_id'=r.dispatch_root_id
            ) first_receipt
            WHERE r.owner_principal=:owner AND r.conversation_id=:id
              AND first_receipt.start_sequence IS NOT NULL
              AND (t.terminal_sequence IS NOT NULL OR (t.status='active' AND t.authority_status='active'))
        """), {"owner": owner, "id": conversation_id}).mappings()
        return [row for row in rows if hashlib.sha256(row["content"].encode()).hexdigest()
                == row["source_message_sha256"]]

    @staticmethod
    def _research_reply_source(ranges, workflow_sequence):
        matches = [row for row in ranges if row["start_sequence"] < workflow_sequence
                   and (row["terminal_sequence"] is None or workflow_sequence < row["terminal_sequence"])]
        return matches[0] if len(matches) == 1 else None

    def append_assistant_message(
        self,
        owner: object,
        conversation_id: object,
        content: object,
        workflow_sequence: object,
    ) -> dict[str, object]:
        """Persist one already-projected answer fragment idempotently."""

        owner = _owner(owner)
        conversation_id = _identifier(conversation_id, "conversation_id")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must not be empty")
        content = content.strip()
        if len(content.encode("utf-8")) > 65_536:
            raise ValueError("content exceeds 65536 bytes")
        if isinstance(workflow_sequence, bool) or not isinstance(workflow_sequence, int) or workflow_sequence < 1:
            raise ValueError("workflow_sequence must be a positive integer")
        now = _now()
        with self._transaction() as connection:
            row = connection.execute(
                text(
                    "SELECT * FROM product_conversations "
                    "WHERE owner_principal = :owner AND conversation_id = :id FOR UPDATE"
                ),
                {"owner": owner, "id": conversation_id},
            ).mappings().first()
            if row is None:
                raise ConversationNotFound("conversation not found")
            existing = connection.execute(
                text(
                    """SELECT message_id, sequence, role, content, workflow_sequence, created_at
                    FROM product_conversation_messages
                    WHERE owner_principal = :owner AND conversation_id = :id
                    AND workflow_sequence = :workflow_sequence"""
                ),
                {"owner": owner, "id": conversation_id, "workflow_sequence": workflow_sequence},
            ).mappings().first()
            if existing is not None:
                if existing["role"] != "assistant" or existing["content"] != content:
                    raise ConversationConflict("workflow sequence already contains different content")
                replayed = dict(existing)
                created_at = replayed.get("created_at")
                if isinstance(created_at, datetime):
                    replayed["created_at"] = created_at.isoformat()
                return replayed
            if row.get("execution_state") == "isolated":
                raise ConversationConflict("session isolated after verified interruption")
            source = self._research_reply_source(
                self._research_reply_ranges(connection, owner, conversation_id), workflow_sequence)
            # Serialize with user appends under the conversation lock. Keep
            # late output auditable without moving the preview backwards.
            late = connection.execute(text("""SELECT EXISTS (
                SELECT 1 FROM product_conversation_messages
                WHERE owner_principal=:owner AND conversation_id=:id AND
                  ((role='assistant' AND workflow_sequence>:workflow)
                   OR (role='user' AND sequence>:origin))
            )"""), {"owner": owner, "id": conversation_id, "workflow": workflow_sequence,
                    "origin": source["source_message_sequence"] if source else row["message_count"]}).scalar_one()
            sequence = int(row["message_count"]) + 1
            preview = content if len(content) <= 120 else f"{content[:119]}…"
            message_id = f"message_{uuid.uuid4().hex}"
            connection.execute(
                text(
                    """INSERT INTO product_conversation_messages
                    (message_id, conversation_id, owner_principal, sequence, role, content,
                     workflow_sequence, created_at)
                    VALUES (:message_id, :conversation_id, :owner, :sequence, 'assistant', :content,
                            :workflow_sequence, :now)"""
                ),
                {"message_id": message_id, "conversation_id": conversation_id, "owner": owner,
                 "sequence": sequence, "content": content, "workflow_sequence": workflow_sequence,
                 "now": now},
            )
            connection.execute(
                text(
                    """UPDATE product_conversations SET message_count = :sequence,
                    last_message_preview = CASE WHEN :late THEN last_message_preview ELSE :preview END,
                    updated_at = CASE WHEN :late THEN updated_at ELSE :now END
                    WHERE conversation_id = :conversation_id"""
                ),
                {"sequence": sequence, "preview": preview, "now": now, "late": late,
                 "conversation_id": conversation_id},
            )
        return {
            "message_id": message_id,
            "sequence": sequence,
            "role": "assistant",
            "content": content,
            "workflow_sequence": workflow_sequence,
            "created_at": now,
        }

    def messages(self, owner: object, conversation_id: object, *, limit: object = 200,
                 newest_first: bool = False) -> list[dict[str, object]]:
        self.get(owner, conversation_id)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        order = "DESC" if newest_first else "ASC"
        messages = self._execute(
            f"""SELECT message_id, sequence, role, content, workflow_sequence, created_at
            FROM product_conversation_messages WHERE owner_principal = :owner AND conversation_id = :id
            ORDER BY sequence {order} LIMIT :limit""",
            {"owner": _owner(owner), "id": conversation_id, "limit": limit},
        )
        answers = [m for m in messages if m["role"] == "assistant" and m["workflow_sequence"] is not None]
        if answers:
            with self._transaction() as connection:
                ranges = self._research_reply_ranges(connection, _owner(owner), conversation_id)
            for answer in answers:
                source = self._research_reply_source(ranges, answer["workflow_sequence"])
                if source:
                    answer["reply_to_message_id"] = source["source_message_id"]
        return messages

    def update(self, owner: object, conversation_id: object, payload: object) -> dict[str, object]:
        current = self.get(owner, conversation_id)
        if not isinstance(payload, dict):
            raise ValueError("conversation update must be an object")
        if set(payload) - {"title", "pinned", "status"} or not payload:
            raise ValueError("conversation update has unsupported or empty fields")
        title = current["title"] if "title" not in payload else _text(payload["title"], field="title", maximum=80)
        pinned = current["pinned"] if "pinned" not in payload else payload["pinned"]
        status = current["status"] if "status" not in payload else payload["status"]
        if not isinstance(pinned, bool):
            raise ValueError("pinned must be boolean")
        if status not in _STATUSES:
            raise ValueError("status must be active or archived")
        row = self._fetch_one(
            """UPDATE product_conversations SET title = :title, pinned = :pinned, status = :status,
            updated_at = :now WHERE owner_principal = :owner AND conversation_id = :id RETURNING *""",
            {"title": title, "pinned": pinned, "status": status, "now": _now(),
             "owner": _owner(owner), "id": conversation_id},
        )
        if row is None:
            raise ConversationNotFound("conversation not found")
        return self._public(row)

    def delete(self, owner: object, conversation_id: object) -> dict[str, object]:
        owner = _owner(owner)
        conversation_id = _identifier(conversation_id, "conversation_id")
        with self._transaction() as connection:
            row = connection.execute(
                text(
                    "SELECT * FROM product_conversations "
                    "WHERE owner_principal = :owner AND conversation_id = :id FOR UPDATE"
                ),
                {"owner": owner, "id": conversation_id},
            ).mappings().first()
            if row is None:
                raise ConversationNotFound("conversation not found")
            from .research_progress import cancel_paused_on_delete
            cancel_paused_on_delete(connection, row)
            connection.execute(
                text(
                    "DELETE FROM product_conversation_messages "
                    "WHERE owner_principal = :owner AND conversation_id = :id"
                ),
                {"owner": owner, "id": conversation_id},
            )
            connection.execute(
                text(
                    "DELETE FROM product_conversations "
                    "WHERE owner_principal = :owner AND conversation_id = :id"
                ),
                {"owner": owner, "id": conversation_id},
            )
        return {"conversation_id": conversation_id, "deleted": True}

    @staticmethod
    def _public(row: dict[str, object]) -> dict[str, object]:
        result = dict(row)
        if result.get("execution_state") is None:
            result.pop("execution_state", None)
        result["pinned"] = bool(result["pinned"])
        return result
