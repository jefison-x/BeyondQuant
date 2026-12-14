"""BYQ-owned durable user identity and authentication contracts (ADR-0016 PG)."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from .db import PgStoreMixin, ensure_column, execute, fetch_one
from .workspace_tenancy import IDENTITY_SCHEMA_DDL, provision_personal_workspace


_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@-]{2,63}$")
_ID_PATTERN = re.compile(r"^user_[0-9a-f]{32}$")
_SESSION_ID_PATTERN = re.compile(r"^session_[0-9a-f]{32}$")
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_PASSWORD_CHANGE_FAILURE_LIMIT = 5
_PASSWORD_CHANGE_WINDOW = timedelta(minutes=15)
_PASSWORD_CHANGE_LOCKOUT = timedelta(minutes=15)
_UI_PREFERENCES_SCHEMA = "ui-preferences.v1"
_AGENT_EXECUTION_OPTIONS_SCHEMA = "agent-execution-options.v1"
_COLOR_MODES = {"system", "light", "dark"}
_ACCENT_THEMES = {"emerald", "ocean", "indigo", "amber", "graphite"}


class UserAuthError(RuntimeError):
    pass


class UserNotFound(UserAuthError):
    pass


class UserConflict(UserAuthError):
    pass


class UserForbidden(UserAuthError):
    pass


class UserRateLimited(UserAuthError):
    pass


class UserAuthPersistenceError(UserAuthError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _text(value: object, *, field: str, max_length: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field} must not be empty")
    if len(normalized) > max_length:
        raise ValueError(f"{field} exceeds {max_length} characters")
    return normalized


def _optional_text(value: object, *, field: str, max_length: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string or null")
    normalized = value.strip()
    if len(normalized) > max_length:
        raise ValueError(f"{field} exceeds {max_length} characters")
    return normalized


def _password(value: object, *, field: str = "password") -> str:
    """Apply the same password contract at creation, login, and change time.

    Outer whitespace has historically been stripped by ``_text``. Keep that
    behavior stable and make the 8-256 character bounds explicit everywhere.
    """
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field} must not be empty")
    if len(normalized) < 8:
        raise ValueError(f"{field} must be at least 8 characters")
    if len(normalized) > 256:
        raise ValueError(f"{field} exceeds 256 characters")
    return normalized


def _username(value: object) -> str:
    normalized = _text(value, field="username", max_length=64)
    if _USERNAME_PATTERN.fullmatch(normalized) is None:
        raise ValueError("username is not valid")
    return normalized


def _user_id(value: object) -> str:
    normalized = _text(value, field="user_id", max_length=64)
    if _ID_PATTERN.fullmatch(normalized) is None:
        raise ValueError("user_id is not valid")
    return normalized


def _password_hash(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def _verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, digest_hex = encoded.split("$")
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=int(n), r=int(r), p=int(p))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _utc_timestamp(value: object) -> datetime:
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise UserAuthPersistenceError("user storage is unavailable") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _agent_execution_options_projection(
    owner_principal: str, row: dict[str, Any] | None,
) -> dict[str, object]:
    from packages.contracts.agent_execution_options import (
        default_agent_execution_options,
        validate_agent_execution_options,
    )

    if row is None:
        revision = 0
        options = default_agent_execution_options()
        updated_at = None
    else:
        revision = row.get("revision")
        if type(revision) is not int or revision < 1:
            raise UserAuthPersistenceError("stored agent execution options revision is invalid")
        try:
            options = validate_agent_execution_options(row.get("options_json"))
        except (TypeError, ValueError) as exc:
            raise UserAuthPersistenceError("stored agent execution options are invalid") from exc
        updated_at = row.get("updated_at")
    return {
        "schema_version": _AGENT_EXECUTION_OPTIONS_SCHEMA,
        "scope": "user",
        "owner_principal": owner_principal,
        "revision": revision,
        "options": options,
        "updated_at": updated_at,
    }


RESEARCH_SYNC_GROUPS = ("research", "operations")


def research_sync_groups(row: dict) -> list[str]:
    stored = row.get("research_sync_groups")
    if stored is None:
        return list(RESEARCH_SYNC_GROUPS if row.get("role") == "admin" else ("research",))
    if not isinstance(stored, list) or any(group not in RESEARCH_SYNC_GROUPS for group in stored):
        return []
    return [group for group in RESEARCH_SYNC_GROUPS if group in stored]


def _normalize_sync_groups(groups: object) -> list[str]:
    if (not isinstance(groups, list) or any(group not in RESEARCH_SYNC_GROUPS for group in groups)
            or len(set(groups)) != len(groups)):
        raise ValueError("research_sync_groups must contain unique research or operations groups")
    return [group for group in RESEARCH_SYNC_GROUPS if group in groups]


class UserAuthStore(PgStoreMixin):
    SCHEMA_DDL: list[str] = [
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            username TEXT NOT NULL UNIQUE,
            email TEXT,
            display_name TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            status TEXT NOT NULL,
            role TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            last_login_at TIMESTAMPTZ,
            password_changed_at TIMESTAMPTZ,
            preferences TEXT,
            default_prompt TEXT,
            preferences_version INTEGER NOT NULL DEFAULT 1
        )
        """,
        """ALTER TABLE users ADD COLUMN IF NOT EXISTS research_sync_groups JSONB""",
        """UPDATE users SET research_sync_groups=CASE WHEN role='admin'
            THEN '["research","operations"]'::jsonb ELSE '["research"]'::jsonb END
            WHERE research_sync_groups IS NULL""",
        """CREATE TABLE IF NOT EXISTS research_sync_group_audit (
            audit_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(user_id),
            actor_user_id TEXT NOT NULL REFERENCES users(user_id),
            previous_groups JSONB NOT NULL, next_groups JSONB NOT NULL,
            reason TEXT NOT NULL, changed_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""",
        *IDENTITY_SCHEMA_DDL,
        """
        CREATE TABLE IF NOT EXISTS auth_sessions (
            session_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(user_id),
            created_at TIMESTAMPTZ NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS auth_sessions_user
            ON auth_sessions(user_id, expires_at)
        """,
        """
        CREATE TABLE IF NOT EXISTS user_password_change_attempts (
            user_id TEXT PRIMARY KEY REFERENCES users(user_id),
            window_started_at TIMESTAMPTZ NOT NULL,
            failed_attempts INTEGER NOT NULL CHECK (failed_attempts > 0),
            blocked_until TIMESTAMPTZ
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS user_ui_preferences (
            user_id TEXT PRIMARY KEY REFERENCES users(user_id),
            schema_version TEXT NOT NULL CHECK (schema_version = 'ui-preferences.v1'),
            color_mode TEXT NOT NULL CHECK (color_mode IN ('system', 'light', 'dark')),
            accent_theme TEXT NOT NULL CHECK (accent_theme IN ('emerald', 'ocean', 'indigo', 'amber', 'graphite')),
            version INTEGER NOT NULL CHECK (version > 0),
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS user_agent_execution_options (
            user_id TEXT PRIMARY KEY REFERENCES users(user_id),
            schema_version TEXT NOT NULL CHECK (schema_version = 'agent-execution-options.v1'),
            revision BIGINT NOT NULL CHECK (revision > 0),
            options_json JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
    ]

    def __init__(self, database_url: str | None = None) -> None:
        try:
            super().__init__(database_url)
        except SQLAlchemyError as exc:
            raise UserAuthPersistenceError("user storage is unavailable") from exc

    def bootstrap_schema(self) -> None:
        from .db import schema_bootstrap_lock
        super().bootstrap_schema()
        # Column back-migration parity with the former SQLite schema.
        with self.engine.begin() as connection:
            schema_bootstrap_lock(connection)
            ensure_column(connection, "users", "preferences", "TEXT")
            ensure_column(connection, "users", "default_prompt", "TEXT")
            users = execute(connection, "SELECT user_id, display_name FROM users ORDER BY user_id")
            for user in users:
                provision_personal_workspace(connection, user)

    @classmethod
    def from_env(cls) -> "UserAuthStore":
        return cls()

    def create_user(self, payload: object, *, actor_role: str | None = None) -> dict[str, object]:
        if actor_role not in {"admin"}:
            raise UserForbidden("only admin may create users")
        if not isinstance(payload, dict):
            raise ValueError("user request must be an object")
        username = _username(payload.get("username"))
        email = _text(payload["email"], field="email", max_length=254) if payload.get("email") else None
        display_name = _text(payload.get("display_name"), field="display_name", max_length=128)
        password = _password(payload.get("password"))
        role = _text(payload.get("role", "user"), field="role", max_length=16)
        if role not in {"admin", "user"}:
            raise ValueError("role must be admin or user")
        groups = (_normalize_sync_groups(payload["research_sync_groups"])
                  if "research_sync_groups" in payload else research_sync_groups({"role": role}))
        now = _now().isoformat()
        user_id = _new_id("user")
        with self._transaction() as connection:
            execute(connection, """INSERT INTO users
            (user_id, username, email, display_name, password_hash, status, role,
             created_at, updated_at, last_login_at, password_changed_at, preferences_version, research_sync_groups)
            VALUES (:user_id, :username, :email, :display_name, :password_hash, 'active',
                    :role, :created_at, :updated_at, NULL, :password_changed_at, 1, :groups)""",
            {
                "user_id": user_id,
                "username": username,
                "email": email,
                "display_name": display_name,
                "password_hash": _password_hash(password),
                "role": role,
                "groups": groups,
                "created_at": now,
                "updated_at": now,
                "password_changed_at": now,
            })
            provision_personal_workspace(connection, {"user_id": user_id, "display_name": display_name})
        return self.get_user(user_id)

    def ensure_bootstrap_admin(self, username: str, password: str) -> dict[str, object]:
        existing = self._fetch_one("SELECT user_id FROM users LIMIT 1")
        if existing is not None:
            return self.get_user(existing["user_id"])
        return self.create_user(
            {"username": username, "password": password, "display_name": "Bootstrap Admin", "role": "admin"},
            actor_role="admin",
        )

    def get_user(self, user_id: object) -> dict[str, object]:
        user_id = _user_id(user_id)
        row = self._fetch_one("SELECT * FROM users WHERE user_id = :user_id", {"user_id": user_id})
        if row is None:
            raise UserNotFound("user not found")
        return self._user_row(row)

    def update_profile(self, user_id: object, payload: object) -> dict[str, object]:
        user_id = _user_id(user_id)
        if not isinstance(payload, dict):
            raise ValueError("profile request must be an object")
        allowed = {"display_name", "preferences", "default_prompt"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"profile request has unknown fields: {', '.join(unknown)}")

        updates: list[str] = []
        params: dict[str, object] = {}
        if "display_name" in payload:
            updates.append("display_name = :display_name")
            params["display_name"] = _text(payload.get("display_name"), field="display_name", max_length=128)
        if "preferences" in payload:
            updates.append("preferences = :preferences")
            params["preferences"] = _optional_text(payload.get("preferences"), field="preferences", max_length=2000)
        if "default_prompt" in payload:
            updates.append("default_prompt = :default_prompt")
            params["default_prompt"] = _optional_text(payload.get("default_prompt"), field="default_prompt", max_length=2000)

        if not updates:
            return self.get_user(user_id)

        updates.append("updated_at = :updated_at")
        params["updated_at"] = _now().isoformat()
        params["user_id"] = user_id
        with self._transaction() as connection:
            row = fetch_one(connection, "SELECT * FROM users WHERE user_id = :user_id", {"user_id": user_id})
            if row is None:
                raise UserNotFound("user not found")
            execute(connection, f"UPDATE users SET {', '.join(updates)} WHERE user_id = :user_id", params)
            updated = fetch_one(connection, "SELECT * FROM users WHERE user_id = :user_id", {"user_id": user_id})
        assert updated is not None
        return self._user_row(updated)

    def get_ui_preferences(self, user_id: object) -> dict[str, object]:
        user_id = _user_id(user_id)
        if self._fetch_one("SELECT user_id FROM users WHERE user_id = :user_id", {"user_id": user_id}) is None:
            raise UserNotFound("user not found")
        row = self._fetch_one(
            "SELECT * FROM user_ui_preferences WHERE user_id = :user_id",
            {"user_id": user_id},
        )
        if row is None:
            return {
                "schema_version": _UI_PREFERENCES_SCHEMA,
                "color_mode": "system",
                "accent_theme": "emerald",
                "version": 0,
                "updated_at": None,
            }
        return self._ui_preferences_row(row)

    def update_ui_preferences(self, user_id: object, payload: object) -> dict[str, object]:
        user_id = _user_id(user_id)
        if not isinstance(payload, dict):
            raise ValueError("UI preferences request must be an object")
        allowed = {"schema_version", "color_mode", "accent_theme", "expected_version"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"UI preferences request has unknown fields: {', '.join(unknown)}")
        if payload.get("schema_version") != _UI_PREFERENCES_SCHEMA:
            raise ValueError(f"schema_version must be {_UI_PREFERENCES_SCHEMA}")
        color_mode = _text(payload.get("color_mode"), field="color_mode", max_length=16)
        if color_mode not in _COLOR_MODES:
            raise ValueError("color_mode must be system, light, or dark")
        accent_theme = _text(payload.get("accent_theme"), field="accent_theme", max_length=16)
        if accent_theme not in _ACCENT_THEMES:
            raise ValueError("accent_theme is not supported")
        expected_version = payload.get("expected_version")
        if not isinstance(expected_version, int) or isinstance(expected_version, bool) or expected_version < 0:
            raise ValueError("expected_version must be a non-negative integer")

        now = _now().isoformat()
        with self._transaction() as connection:
            user = fetch_one(connection, "SELECT user_id FROM users WHERE user_id = :user_id", {"user_id": user_id})
            if user is None:
                raise UserNotFound("user not found")
            current = fetch_one(
                connection,
                "SELECT * FROM user_ui_preferences WHERE user_id = :user_id FOR UPDATE",
                {"user_id": user_id},
            )
            current_version = int(current["version"]) if current is not None else 0
            if expected_version != current_version:
                raise UserConflict("UI preferences version is stale")
            next_version = current_version + 1
            if current is None:
                execute(
                    connection,
                    """INSERT INTO user_ui_preferences
                    (user_id, schema_version, color_mode, accent_theme, version, updated_at)
                    VALUES (:user_id, :schema_version, :color_mode, :accent_theme, :version, :updated_at)""",
                    {
                        "user_id": user_id,
                        "schema_version": _UI_PREFERENCES_SCHEMA,
                        "color_mode": color_mode,
                        "accent_theme": accent_theme,
                        "version": next_version,
                        "updated_at": now,
                    },
                )
            else:
                execute(
                    connection,
                    """UPDATE user_ui_preferences
                    SET color_mode = :color_mode, accent_theme = :accent_theme,
                        version = :version, updated_at = :updated_at
                    WHERE user_id = :user_id""",
                    {
                        "user_id": user_id,
                        "color_mode": color_mode,
                        "accent_theme": accent_theme,
                        "version": next_version,
                        "updated_at": now,
                    },
                )
            updated = fetch_one(
                connection,
                "SELECT * FROM user_ui_preferences WHERE user_id = :user_id",
                {"user_id": user_id},
            )
        assert updated is not None
        return self._ui_preferences_row(updated)

    def get_agent_execution_options(self, user_id: object) -> dict[str, object]:
        user_id = _user_id(user_id)
        user = self._fetch_one(
            "SELECT username, status FROM users WHERE user_id = :user_id",
            {"user_id": user_id},
        )
        if user is None:
            raise UserNotFound("user not found")
        if user["status"] != "active":
            raise UserForbidden("active user required")
        row = self._fetch_one(
            "SELECT revision, options_json, updated_at FROM user_agent_execution_options "
            "WHERE user_id = :user_id",
            {"user_id": user_id},
        )
        return _agent_execution_options_projection(str(user["username"]), row)

    def update_agent_execution_options(self, user_id: object, payload: object) -> dict[str, object]:
        from packages.contracts.agent_execution_options import validate_execution_options_update

        user_id = _user_id(user_id)
        expected_revision, options = validate_execution_options_update(payload)
        now = _now().isoformat()
        try:
            with self._transaction() as connection:
                user = fetch_one(
                    connection,
                    "SELECT username, status FROM users WHERE user_id = :user_id FOR UPDATE",
                    {"user_id": user_id},
                )
                if user is None:
                    raise UserNotFound("user not found")
                if user["status"] != "active":
                    raise UserForbidden("active user required")
                current = fetch_one(
                    connection,
                    "SELECT revision FROM user_agent_execution_options WHERE user_id = :user_id FOR UPDATE",
                    {"user_id": user_id},
                )
                revision = 0 if current is None else current["revision"]
                if type(revision) is not int or revision < 0:
                    raise UserAuthPersistenceError("stored agent execution options revision is invalid")
                if revision != expected_revision:
                    raise UserConflict("agent execution options revision is stale")
                next_revision = revision + 1
                if current is None:
                    execute(connection, """INSERT INTO user_agent_execution_options
                        (user_id, schema_version, revision, options_json, updated_at)
                        VALUES (:user_id, :schema_version, :revision, :options, :updated_at)""",
                        {"user_id": user_id, "schema_version": _AGENT_EXECUTION_OPTIONS_SCHEMA,
                         "revision": next_revision, "options": options, "updated_at": now})
                else:
                    updated = execute(connection, """UPDATE user_agent_execution_options
                        SET revision=:next_revision, options_json=:options, updated_at=:updated_at
                        WHERE user_id=:user_id AND revision=:expected_revision
                        RETURNING revision""",
                        {"user_id": user_id, "next_revision": next_revision,
                         "options": options, "updated_at": now,
                         "expected_revision": expected_revision})
                    if not updated:
                        raise UserConflict("agent execution options revision is stale")
                row = fetch_one(connection, """SELECT revision, options_json, updated_at
                    FROM user_agent_execution_options WHERE user_id=:user_id""",
                    {"user_id": user_id})
            return _agent_execution_options_projection(str(user["username"]), row)
        except SQLAlchemyError as exc:
            raise UserAuthPersistenceError("agent execution options could not be updated") from exc

    def list_users(self, *, actor_role: str | None = None) -> dict[str, object]:
        if actor_role not in {"admin"}:
            raise UserForbidden("only admin may list users")
        rows = self._execute("SELECT * FROM users ORDER BY created_at ASC")
        return {"users": [self._user_row(row) for row in rows]}

    def set_research_sync_groups(self, user_id: object, payload: dict, *, actor_user_id: str) -> dict[str, object]:
        user_id = _user_id(user_id)
        if set(payload) != {"groups", "expected_groups", "reason"}:
            raise ValueError("expected groups and an audit reason are required")
        previous = _normalize_sync_groups(payload["expected_groups"])
        groups = _normalize_sync_groups(payload["groups"])
        reason = _text(payload["reason"], field="reason", max_length=240)
        with self._transaction() as connection:
            locked = {item["user_id"]: item for item in execute(connection, """SELECT * FROM users
                WHERE user_id IN (:id,:actor) ORDER BY user_id FOR UPDATE""",
                {"id": user_id, "actor": actor_user_id})}
            actor = locked.get(actor_user_id)
            if not actor or actor["role"] != "admin" or actor["status"] != "active":
                raise UserForbidden("only an authenticated administrator may assign research sync groups")
            row = locked.get(user_id)
            if not row:
                raise UserNotFound("user not found")
            current = research_sync_groups(row)
            if previous != current:
                raise UserConflict("research sync groups changed, refresh before updating")
            if groups == current:
                return self._user_row(row)
            execute(connection, """UPDATE users SET research_sync_groups=:groups,updated_at=now()
                WHERE user_id=:id""", {"id": user_id, "groups": groups})
            execute(connection, """INSERT INTO research_sync_group_audit
                (user_id,actor_user_id,previous_groups,next_groups,reason)
                VALUES (:id,:actor,:previous,:groups,:reason)""",
                {"id": user_id, "actor": actor_user_id, "previous": current, "groups": groups, "reason": reason})
            updated = fetch_one(connection, "SELECT * FROM users WHERE user_id=:id", {"id": user_id})
            return self._user_row(updated)

    def disable_user(self, user_id: object, *, actor_role: str | None = None) -> dict[str, object]:
        if actor_role not in {"admin"}:
            raise UserForbidden("only admin may disable users")
        user_id = _user_id(user_id)
        with self._transaction() as connection:
            row = fetch_one(connection, "SELECT * FROM users WHERE user_id = :user_id", {"user_id": user_id})
            if row is None:
                raise UserNotFound("user not found")
            execute(
                connection,
                "UPDATE users SET status = 'disabled', updated_at = :updated_at WHERE user_id = :user_id",
                {"updated_at": _now().isoformat(), "user_id": user_id},
            )
            execute(connection, "DELETE FROM auth_sessions WHERE user_id = :user_id", {"user_id": user_id})
            updated = fetch_one(connection, "SELECT * FROM users WHERE user_id = :user_id", {"user_id": user_id})
        assert updated is not None
        return self._user_row(updated)

    def change_password(self, session_id: object, payload: object) -> dict[str, object]:
        """Change the authenticated user's password and revoke all their sessions.

        Login and password change both lock the user row before checking a
        password. This serializes the check with session creation so an old
        password cannot create a session after the revocation transaction.
        """
        session_id = self._session_id(session_id)
        if not isinstance(payload, dict):
            raise ValueError("password change request must be an object")
        allowed = {"current_password", "new_password"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"password change request has unknown fields: {', '.join(unknown)}")
        current_password = _password(payload.get("current_password"), field="current_password")
        new_password = _password(payload.get("new_password"), field="new_password")
        outcome: UserAuthError | None = None

        try:
            with self._transaction() as connection:
                # Read the owner first without a lock, then lock in a stable
                # user-before-session order shared with account administration.
                reference = fetch_one(
                    connection,
                    "SELECT user_id FROM auth_sessions WHERE session_id = :session_id",
                    {"session_id": session_id},
                )
                if reference is None:
                    raise UserForbidden("session is not valid")
                now = _now()
                user = fetch_one(
                    connection,
                    "SELECT * FROM users WHERE user_id = :user_id FOR UPDATE",
                    {"user_id": reference["user_id"]},
                )
                session = fetch_one(
                    connection,
                    """SELECT session_id, user_id, expires_at FROM auth_sessions
                    WHERE session_id = :session_id AND user_id = :user_id FOR UPDATE""",
                    {"session_id": session_id, "user_id": reference["user_id"]},
                )
                if (user is None or session is None
                        or session["expires_at"] < now.isoformat()
                        or user["status"] != "active"):
                    raise UserForbidden("session is not valid")

                attempts = fetch_one(
                    connection,
                    """SELECT window_started_at, failed_attempts, blocked_until
                    FROM user_password_change_attempts WHERE user_id = :user_id FOR UPDATE""",
                    {"user_id": user["user_id"]},
                )
                window_started: datetime | None = None
                failed_attempts = 0
                if attempts is not None:
                    window_started = _utc_timestamp(attempts["window_started_at"])
                    blocked_until = (
                        _utc_timestamp(attempts["blocked_until"])
                        if attempts["blocked_until"] is not None else None
                    )
                    if blocked_until is not None and now < blocked_until:
                        outcome = UserRateLimited("password change rate limit reached; try again later")
                    elif now >= window_started + _PASSWORD_CHANGE_WINDOW:
                        execute(
                            connection,
                            "DELETE FROM user_password_change_attempts WHERE user_id = :user_id",
                            {"user_id": user["user_id"]},
                        )
                    else:
                        failed_attempts = int(attempts["failed_attempts"])
                        if failed_attempts >= _PASSWORD_CHANGE_FAILURE_LIMIT:
                            if blocked_until is None:
                                blocked_until = now + _PASSWORD_CHANGE_LOCKOUT
                                execute(
                                    connection,
                                    """UPDATE user_password_change_attempts SET blocked_until = :blocked_until
                                    WHERE user_id = :user_id""",
                                    {"blocked_until": blocked_until.isoformat(), "user_id": user["user_id"]},
                                )
                            outcome = UserRateLimited("password change rate limit reached; try again later")

                if outcome is None and not _verify_password(current_password, user["password_hash"]):
                    if failed_attempts == 0:
                        window_started = now
                    next_count = failed_attempts + 1
                    blocked_until = (
                        now + _PASSWORD_CHANGE_LOCKOUT
                        if next_count >= _PASSWORD_CHANGE_FAILURE_LIMIT else None
                    )
                    execute(
                        connection,
                        """INSERT INTO user_password_change_attempts
                        (user_id, window_started_at, failed_attempts, blocked_until)
                        VALUES (:user_id, :window_started_at, :failed_attempts, :blocked_until)
                        ON CONFLICT (user_id) DO UPDATE SET
                            window_started_at = EXCLUDED.window_started_at,
                            failed_attempts = EXCLUDED.failed_attempts,
                            blocked_until = EXCLUDED.blocked_until""",
                        {"user_id": user["user_id"], "window_started_at": window_started.isoformat(),
                         "failed_attempts": next_count,
                         "blocked_until": blocked_until.isoformat() if blocked_until is not None else None},
                    )
                    if next_count >= _PASSWORD_CHANGE_FAILURE_LIMIT:
                        outcome = UserRateLimited("password change rate limit reached; try again later")
                    else:
                        outcome = UserForbidden("current password is incorrect")

                if outcome is None:
                    new_password_hash = _password_hash(new_password)
                    timestamp = now.isoformat()
                    execute(
                        connection,
                        "DELETE FROM user_password_change_attempts WHERE user_id = :user_id",
                        {"user_id": user["user_id"]},
                    )
                    execute(
                        connection,
                        """UPDATE users SET password_hash = :password_hash,
                        password_changed_at = :password_changed_at, updated_at = :updated_at
                        WHERE user_id = :user_id""",
                        {"password_hash": new_password_hash, "password_changed_at": timestamp,
                         "updated_at": timestamp, "user_id": user["user_id"]},
                    )
                    execute(connection, "DELETE FROM auth_sessions WHERE user_id = :user_id",
                            {"user_id": user["user_id"]})
        except SQLAlchemyError as exc:
            raise UserAuthPersistenceError("user storage is unavailable") from exc
        if outcome is not None:
            raise outcome
        return {"status": "ok"}

    def login(self, username: object, password: object) -> dict[str, object]:
        username = _username(username)
        password = _password(password)
        with self._transaction() as connection:
            row = fetch_one(connection, "SELECT * FROM users WHERE username = :username FOR UPDATE", {"username": username})
            if row is None or not _verify_password(password, row["password_hash"]):
                raise UserForbidden("invalid username or password")
            if row["status"] != "active":
                raise UserForbidden("user account is disabled")
            now = _now()
            session_id = _new_id("session")
            expires_at = (now + timedelta(hours=12)).isoformat()
            execute(
                connection,
                "INSERT INTO auth_sessions (session_id, user_id, created_at, expires_at) VALUES (:session_id, :user_id, :created_at, :expires_at)",
                {"session_id": session_id, "user_id": row["user_id"], "created_at": now.isoformat(), "expires_at": expires_at},
            )
            execute(
                connection,
                "UPDATE users SET last_login_at = :last_login_at WHERE user_id = :user_id",
                {"last_login_at": now.isoformat(), "user_id": row["user_id"]},
            )
        return {"user": self._user_row(row), "session_id": session_id}

    def logout(self, session_id: object) -> None:
        session_id = self._session_id(session_id)
        self._execute("DELETE FROM auth_sessions WHERE session_id = :session_id", {"session_id": session_id})

    def get_session_user(self, session_id: object) -> dict[str, object]:
        session_id = self._session_id(session_id)
        row = self._fetch_one(
            """SELECT u.*, s.expires_at AS session_expires_at
            FROM auth_sessions s JOIN users u ON u.user_id = s.user_id
            WHERE s.session_id = :session_id""",
            {"session_id": session_id},
        )
        if row is None or row["session_expires_at"] < _now().isoformat() or row["status"] != "active":
            raise UserForbidden("session is not valid")
        return self._user_row(row)

    @staticmethod
    def _session_id(value: object) -> str:
        normalized = _text(value, field="session_id", max_length=64)
        if _SESSION_ID_PATTERN.fullmatch(normalized) is None:
            raise ValueError("session_id is not valid")
        return normalized

    @staticmethod
    def _user_row(row: dict[str, Any]) -> dict[str, object]:
        result = dict(row)
        result.pop("password_hash", None)
        result["research_sync_groups"] = research_sync_groups(row)
        return result

    @staticmethod
    def _ui_preferences_row(row: dict[str, Any]) -> dict[str, object]:
        return {
            "schema_version": row["schema_version"],
            "color_mode": row["color_mode"],
            "accent_theme": row["accent_theme"],
            "version": int(row["version"]),
            "updated_at": row["updated_at"],
        }
