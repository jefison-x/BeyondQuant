"""Encrypted credentials, model profiles and Agent bindings (ADR-0019)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from .db import bounded_metadata_transaction, PgStoreMixin, execute, fetch_one


ENVELOPE_VERSION = "credential-envelope.v1"
MODEL_PROVIDERS: tuple[dict[str, str], ...] = (
    {
        "provider": "deepseek",
        "display_name": "DeepSeek",
        "credential_label": "DeepSeek API Key",
    },
    {
        "provider": "opencode-go",
        "display_name": "OpenCode Go",
        "credential_label": "OpenCode Go API Key",
    },
    {
        "provider": "opencode-zen",
        "display_name": "OpenCode Zen",
        "credential_label": "OpenCode Zen API Key",
    },
)
_MODEL_PROVIDER_IDS = {item["provider"] for item in MODEL_PROVIDERS}
# OpenAI-compatible model-list endpoints per credential provider. Only these
# closed providers may be queried; discovery never leaves the BYQ boundary.
_MODEL_PROVIDER_BASE_URLS = {
    "deepseek": "https://api.deepseek.com",
    "opencode-go": "https://opencode.ai/zen/go/v1",
    "opencode-zen": "https://opencode.ai/zen/v1",
}
_MODEL_DISCOVERY_TIMEOUT_SECONDS = 8.0
MAX_DISCOVERED_MODELS = 200
# Discovered models carry no transport family, so BYQ maps known model families
# to the closed DSH runtime providers. Unmapped models stay unsupported.
_MODEL_RUNTIME_PREFIXES: dict[str, tuple[tuple[str, str], ...]] = {
    "deepseek": (("", "deepseek-official"),),
    "opencode-go": (
        ("gpt-", "opencode-go-responses"), ("grok-", "opencode-go-responses"),
        ("deepseek-", "opencode-go-chat"), ("glm-", "opencode-go-chat"),
        ("kimi-", "opencode-go-chat"), ("minimax-", "opencode-go-messages"),
        ("qwen", "opencode-go-messages"),
    ),
    "opencode-zen": (
        ("gpt-", "opencode-zen-responses"), ("grok-", "opencode-zen-responses"),
        ("claude-", "opencode-zen-messages"), ("qwen", "opencode-zen-messages"),
        ("deepseek-", "opencode-zen-chat"), ("minimax-", "opencode-zen-messages"),
    ),
}


def _runtime_provider_for(provider: str, model: str) -> str | None:
    for prefix, runtime in _MODEL_RUNTIME_PREFIXES.get(provider, ()):
        if prefix == "" or model.startswith(prefix):
            return runtime
    return None


# Some providers sit behind bot protection that rejects the default urllib
# signature, so discovery sends an explicit bounded client identity.
_MODEL_DISCOVERY_HEADERS = {
    "user-agent": "beyondquant-model-discovery/1.0",
    "accept": "application/json",
}


def _default_model_list_fetch(url: str, token: str, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(
        url, headers={"authorization": f"Bearer {token}", **_MODEL_DISCOVERY_HEADERS}, method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise CredentialUnavailable("model provider is unavailable") from error
MODEL_CATALOG: tuple[dict[str, object], ...] = (
    {
        "provider": "deepseek",
        "runtime_provider": "deepseek-official",
        "model": "deepseek-flash",
        "display_name": "DeepSeek V4.1 Flash (Official)",
        "reasoning_supported": True,
    },
    {
        "provider": "deepseek",
        "runtime_provider": "deepseek-official",
        "model": "deepseek-v4-flash",
        "display_name": "DeepSeek V4 Flash",
        "reasoning_supported": False,
    },
    {
        "provider": "deepseek",
        "runtime_provider": "deepseek-official",
        "model": "deepseek-chat",
        "display_name": "DeepSeek Chat",
        "reasoning_supported": False,
    },
    {
        "provider": "deepseek",
        "runtime_provider": "deepseek-official",
        "model": "deepseek-reasoner",
        "display_name": "DeepSeek Reasoner",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-go",
        "runtime_provider": "opencode-go-responses",
        "model": "gpt-5.6-luna",
        "display_name": "GPT 5.6 Luna",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-go",
        "runtime_provider": "opencode-go-responses",
        "model": "grok-4.6",
        "display_name": "Grok 4.6",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-go",
        "runtime_provider": "opencode-go-chat",
        "model": "deepseek-v4-flash",
        "display_name": "DeepSeek V4 Flash",
        "reasoning_supported": False,
    },
    {
        "provider": "opencode-go",
        "runtime_provider": "opencode-go-chat",
        "model": "deepseek-v4-pro",
        "display_name": "DeepSeek V4 Pro",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-go",
        "runtime_provider": "opencode-go-chat",
        "model": "glm-5.3",
        "display_name": "GLM-5.3",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-go",
        "runtime_provider": "opencode-go-chat",
        "model": "kimi-k3",
        "display_name": "Kimi K3",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-go",
        "runtime_provider": "opencode-go-messages",
        "model": "minimax-m3",
        "display_name": "MiniMax M3",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-go",
        "runtime_provider": "opencode-go-messages",
        "model": "qwen3.8-max",
        "display_name": "Qwen3.8 Max",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-zen",
        "runtime_provider": "opencode-zen-responses",
        "model": "gpt-5.6-sol",
        "display_name": "GPT 5.6 Sol",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-zen",
        "runtime_provider": "opencode-zen-responses",
        "model": "gpt-5.6-terra",
        "display_name": "GPT 5.6 Terra",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-zen",
        "runtime_provider": "opencode-zen-responses",
        "model": "grok-4.6",
        "display_name": "Grok 4.6",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-zen",
        "runtime_provider": "opencode-zen-messages",
        "model": "claude-opus-5",
        "display_name": "Claude Opus 5",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-zen",
        "runtime_provider": "opencode-zen-messages",
        "model": "claude-sonnet-5",
        "display_name": "Claude Sonnet 5",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-zen",
        "runtime_provider": "opencode-zen-messages",
        "model": "qwen3.7-max",
        "display_name": "Qwen3.7 Max",
        "reasoning_supported": True,
    },
    {
        "provider": "opencode-zen",
        "runtime_provider": "opencode-zen-chat",
        "model": "deepseek-v4-flash",
        "display_name": "DeepSeek V4 Flash",
        "reasoning_supported": False,
    },
    {
        "provider": "opencode-zen",
        "runtime_provider": "opencode-zen-chat",
        "model": "minimax-m3",
        "display_name": "MiniMax M3",
        "reasoning_supported": True,
    },
)
_CATALOG = {(str(item["provider"]), str(item["model"])): item for item in MODEL_CATALOG}
# Authoritative per-runtime-provider model allowlist (ADR-0076). The DSH pi-ai
# runtime only accepts the explicit per-provider model lists in
# plugins/dsh-byq/compositions/byq-product-sdk.cordis.yml (and the versioned
# profile under plugins/dsh-byq/profiles/). BYQ discovery and profile creation
# fail closed against this table so a provider prefix heuristic can never offer
# a model the runtime would reject. ``deepseek-official`` has no explicit
# composition model list; its allowlist is the static catalogue for the
# ``deepseek`` credential provider. The drift test in
# tests/test_credentials.py asserts this equals the composition lists.
RUNTIME_MODEL_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "deepseek-official": tuple(
        str(item["model"]) for item in MODEL_CATALOG if item["provider"] == "deepseek"
    ),
    "opencode-go-responses": ("gpt-5.6-luna", "grok-4.6"),
    "opencode-go-chat": ("deepseek-v4-flash", "deepseek-v4.1-flash", "deepseek-v4-pro", "glm-5.3", "kimi-k3"),
    "opencode-go-messages": ("minimax-m3", "qwen3.8-max"),
    "opencode-zen-responses": ("gpt-5.6-sol", "gpt-5.6-terra", "grok-4.6"),
    "opencode-zen-chat": ("deepseek-v4-flash", "minimax-m3"),
    "opencode-zen-messages": ("claude-opus-5", "claude-sonnet-5", "qwen3.7-max"),
}
_PROFILE_STATUS_OPERATIONS = {
    "disable_profile": "disabled",
    "enable_profile": "active",
}


def _runtime_model_supported(runtime_provider: str | None, model: str) -> bool:
    """True only when the runtime provider accepts the exact model id."""
    return runtime_provider is not None and model in RUNTIME_MODEL_ALLOWLIST.get(
        runtime_provider, ()
    )


_PRINCIPAL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,127}$")
_ID = re.compile(r"^(?:cred|profile)_[0-9a-f]{32}$")
_KEY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_AGENT_IDS = {"byq-product"}
_PURPOSES = {"model_api_key", "web_search_api_key", "tushare_token"}
_SCOPES = {"user", "system"}
_STATUSES = {"active", "disabled", "revoked"}


class CredentialError(RuntimeError):
    pass


class CredentialNotFound(CredentialError):
    pass


class CredentialConflict(CredentialError):
    pass


class CredentialForbidden(CredentialError):
    pass


class CredentialUnavailable(CredentialError):
    pass


class CredentialPersistenceError(CredentialError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _text(value: object, *, field: str, maximum: int, minimum: int = 1) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    normalized = value.strip()
    if len(normalized) < minimum or len(normalized) > maximum:
        raise ValueError(f"{field} must contain between {minimum} and {maximum} characters")
    return normalized


def _principal(value: object, *, field: str = "owner_principal") -> str:
    normalized = _text(value, field=field, maximum=128)
    if _PRINCIPAL.fullmatch(normalized) is None:
        raise ValueError(f"{field} is not a valid BYQ principal")
    return normalized


def _identifier(value: object, *, field: str, prefix: str) -> str:
    normalized = _text(value, field=field, maximum=64)
    if not normalized.startswith(f"{prefix}_") or _ID.fullmatch(normalized) is None:
        raise ValueError(f"{field} is not valid")
    return normalized


def _optional_bool(value: object, *, field: str, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be boolean")
    return value


def _expected_version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("expected_version must be a positive integer")
    return value


def _request_hash(value: dict[str, object]) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _secret_digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _mask(secret: str) -> str:
    if len(secret) < 8:
        return "configured"
    prefix = "sk-" if secret.startswith("sk-") else ""
    return f"{prefix}…{secret[-4:]}"


def _aad(
    credential_id: str,
    purpose: str,
    provider: str,
    scope: str,
    owner_principal: str | None,
) -> bytes:
    return "\n".join(
        (ENVELOPE_VERSION, credential_id, purpose, provider, scope, owner_principal or "system")
    ).encode()


def _decode_key(value: object, *, key_id: str) -> bytes:
    if not isinstance(value, str):
        raise CredentialUnavailable(f"credential key {key_id!r} is invalid")
    try:
        padded = value + "=" * (-len(value) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode())
    except (ValueError, TypeError) as exc:
        raise CredentialUnavailable(f"credential key {key_id!r} is invalid") from exc
    if len(decoded) != 32:
        raise CredentialUnavailable(f"credential key {key_id!r} must contain 32 bytes")
    return decoded


class CredentialCipher:
    def __init__(self, keyring: dict[str, bytes] | None, active_key_id: str | None) -> None:
        self._keyring = dict(keyring or {})
        self.active_key_id = active_key_id
        if active_key_id is not None:
            if _KEY_ID.fullmatch(active_key_id) is None or active_key_id not in self._keyring:
                raise CredentialUnavailable("active credential key is not present in the key ring")
        for key_id, key in self._keyring.items():
            if _KEY_ID.fullmatch(key_id) is None or len(key) != 32:
                raise CredentialUnavailable("credential key ring is invalid")

    @classmethod
    def from_env(cls) -> "CredentialCipher":
        raw = os.environ.get("BYQ_CREDENTIAL_KEYRING", "").strip()
        active = os.environ.get("BYQ_CREDENTIAL_ACTIVE_KEY_ID", "").strip() or None
        if not raw:
            return cls(None, None)
        try:
            pairs = json.loads(raw, object_pairs_hook=lambda values: values)
        except json.JSONDecodeError as exc:
            raise CredentialUnavailable("credential key ring is invalid") from exc
        if not isinstance(pairs, list):
            raise CredentialUnavailable("credential key ring must be a JSON object")
        keyring: dict[str, bytes] = {}
        for item in pairs:
            if not isinstance(item, tuple) or len(item) != 2:
                raise CredentialUnavailable("credential key ring is invalid")
            key_id, encoded = item
            if not isinstance(key_id, str) or key_id in keyring or _KEY_ID.fullmatch(key_id) is None:
                raise CredentialUnavailable("credential key ring contains an invalid or duplicate id")
            keyring[key_id] = _decode_key(encoded, key_id=key_id)
        return cls(keyring, active)

    @classmethod
    def for_test(cls, keyring: dict[str, bytes], active_key_id: str) -> "CredentialCipher":
        return cls(keyring, active_key_id)

    @property
    def configured(self) -> bool:
        return self.active_key_id is not None

    def encrypt(self, secret: str, *, aad: bytes) -> dict[str, object]:
        if self.active_key_id is None:
            raise CredentialUnavailable("credential encryption is not configured")
        nonce = os.urandom(12)
        ciphertext = AESGCM(self._keyring[self.active_key_id]).encrypt(nonce, secret.encode(), aad)
        return {
            "envelope_version": ENVELOPE_VERSION,
            "key_id": self.active_key_id,
            "nonce": nonce,
            "ciphertext": ciphertext,
        }

    def decrypt(self, envelope: dict[str, object], *, aad: bytes) -> str:
        if envelope.get("envelope_version") != ENVELOPE_VERSION:
            raise CredentialUnavailable("credential envelope version is unavailable")
        key_id = envelope.get("key_id")
        nonce = envelope.get("nonce")
        ciphertext = envelope.get("ciphertext")
        if not isinstance(key_id, str) or key_id not in self._keyring:
            raise CredentialUnavailable("credential key is unavailable")
        if not isinstance(nonce, bytes) or len(nonce) != 12 or not isinstance(ciphertext, bytes):
            raise CredentialUnavailable("credential envelope is invalid")
        try:
            plaintext = AESGCM(self._keyring[key_id]).decrypt(nonce, ciphertext, aad)
            return plaintext.decode()
        except (InvalidTag, UnicodeDecodeError) as exc:
            raise CredentialUnavailable("credential envelope authentication failed") from exc


class CredentialStore(PgStoreMixin):
    SCHEMA_DDL: list[str] = [
        """
        CREATE TABLE IF NOT EXISTS credentials (
            credential_id TEXT PRIMARY KEY,
            purpose TEXT NOT NULL,
            provider TEXT NOT NULL,
            scope TEXT NOT NULL,
            owner_principal TEXT,
            label TEXT NOT NULL,
            status TEXT NOT NULL,
            masked_descriptor TEXT NOT NULL,
            envelope_version TEXT,
            envelope_key_id TEXT,
            envelope_nonce BYTEA,
            envelope_ciphertext BYTEA,
            version INTEGER NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            created_by TEXT NOT NULL,
            updated_by TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            revoked_at TIMESTAMPTZ,
            UNIQUE(scope, owner_principal, idempotency_key)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS credentials_owner
            ON credentials(scope, owner_principal, created_at DESC)
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS credentials_one_current_search_per_owner
            ON credentials(owner_principal)
            WHERE scope = 'user' AND purpose = 'web_search_api_key'
              AND status <> 'revoked'
        """,
        """
        CREATE TABLE IF NOT EXISTS provider_access_observations (
            observation_id BIGSERIAL PRIMARY KEY,
            endpoint TEXT NOT NULL,
            status TEXT NOT NULL,
            source TEXT NOT NULL,
            checked_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            row_count BIGINT,
            credential_id TEXT,
            credential_version INTEGER,
            CHECK ((credential_id IS NULL) = (credential_version IS NULL)),
            CHECK ((source='access_log' AND endpoint='daily' AND status='passed'
                    AND row_count IS NULL AND credential_id IS NULL)
                OR (source IN ('connection_test','sync') AND (
                    (status='observed' AND row_count IS NOT NULL AND row_count>0)
                    OR (status='empty' AND row_count IS NOT NULL AND row_count=0)
                    OR (status IN ('denied','rate_limited','unavailable') AND row_count IS NULL))))
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS provider_access_historical_unique
            ON provider_access_observations (endpoint, checked_at) WHERE source='access_log'
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS provider_access_bounded_sync
            ON provider_access_observations (endpoint, status, credential_id, credential_version)
            NULLS NOT DISTINCT WHERE source='sync'
        """,
        """
        CREATE INDEX IF NOT EXISTS provider_access_latest
            ON provider_access_observations (endpoint, checked_at DESC, observation_id DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS credential_audit (
            audit_id TEXT PRIMARY KEY,
            credential_id TEXT NOT NULL,
            scope TEXT NOT NULL,
            owner_principal TEXT,
            actor_principal TEXT NOT NULL,
            action TEXT NOT NULL,
            request_id TEXT NOT NULL,
            prior_version INTEGER,
            new_version INTEGER,
            outcome TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS model_profiles (
            profile_id TEXT PRIMARY KEY,
            owner_principal TEXT NOT NULL,
            credential_id TEXT NOT NULL REFERENCES credentials(credential_id),
            key_name TEXT NOT NULL,
            display_name TEXT NOT NULL,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            temperature DOUBLE PRECISION NOT NULL,
            reasoning_enabled BOOLEAN NOT NULL,
            status TEXT NOT NULL,
            version INTEGER NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            UNIQUE(owner_principal, key_name)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS agent_model_bindings (
            owner_principal TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            profile_id TEXT REFERENCES model_profiles(profile_id),
            version INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY(owner_principal, agent_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS credential_discovered_models (
            credential_id TEXT NOT NULL REFERENCES credentials(credential_id),
            model TEXT NOT NULL,
            runtime_provider TEXT NOT NULL,
            discovered_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (credential_id, model)
        )
        """,
        """CREATE TABLE IF NOT EXISTS model_command_receipts (
            owner_principal TEXT NOT NULL,
            operation TEXT NOT NULL CHECK(operation IN ('binding','delete_profile')),
            resource_id TEXT NOT NULL,
            expected_version INTEGER NOT NULL CHECK(expected_version >= 0),
            profile_id TEXT,
            committed_version INTEGER NOT NULL,
            actor_principal TEXT NOT NULL,
            effect_json JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY(owner_principal,operation,resource_id,expected_version)
        )""",
        """CREATE TABLE IF NOT EXISTS model_profile_status_receipts (
            owner_principal TEXT NOT NULL,
            operation TEXT NOT NULL CHECK(operation IN ('disable_profile','enable_profile')),
            resource_id TEXT NOT NULL,
            expected_version INTEGER NOT NULL CHECK(expected_version >= 1),
            committed_version INTEGER NOT NULL,
            actor_principal TEXT NOT NULL,
            effect_json JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY(owner_principal,operation,resource_id,expected_version)
        )""",
    ]

    def __init__(
        self,
        database_url: str | None = None,
        *,
        cipher: CredentialCipher | None = None,
        cipher_error: str | None = None,
    ) -> None:
        self.cipher = cipher or CredentialCipher.from_env()
        self.cipher_error = cipher_error
        try:
            super().__init__(database_url)
        except SQLAlchemyError as exc:
            raise CredentialPersistenceError("credential storage is unavailable") from exc

    def _transaction(self):
        return bounded_metadata_transaction(self.engine, self._lock,
            error_type=CredentialPersistenceError, error_message="credential storage is unavailable", passthrough=(IntegrityError,))

    def _execute(self, sql, params=None):
        with self._transaction() as connection:
            return execute(connection, sql, params)

    def _fetch_one(self, sql, params=None):
        with self._transaction() as connection:
            return fetch_one(connection, sql, params)

    @classmethod
    def from_env(cls) -> "CredentialStore":
        try:
            cipher = CredentialCipher.from_env()
            return cls(cipher=cipher)
        except CredentialUnavailable as exc:
            # Invalid key configuration disables only credential-backed
            # operations; unrelated Product reads remain available.
            return cls(cipher=CredentialCipher(None, None), cipher_error=str(exc))

    def encryption_status(self) -> dict[str, object]:
        return {
            "configured": self.cipher.configured,
            "envelope_version": ENVELOPE_VERSION,
            "status": "ready" if self.cipher.configured else "unavailable",
        }

    def create_credential(
        self,
        owner: object,
        payload: object,
        *,
        actor: object,
        actor_role: str = "user",
    ) -> dict[str, object]:
        owner_principal = _principal(owner)
        actor_principal = _principal(actor, field="actor_principal")
        if not isinstance(payload, dict):
            raise ValueError("credential request must be an object")
        allowed = {"purpose", "provider", "scope", "label", "secret", "idempotency_key"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"credential request has unknown fields: {', '.join(unknown)}")
        purpose = _text(payload.get("purpose", "model_api_key"), field="purpose", maximum=32)
        provider = _text(payload.get("provider", "deepseek"), field="provider", maximum=32)
        scope = _text(payload.get("scope", "user"), field="scope", maximum=16)
        label = _text(payload.get("label"), field="label", maximum=120)
        secret = _text(payload.get("secret"), field="secret", maximum=16384)
        idempotency_key = _text(payload.get("idempotency_key"), field="idempotency_key", maximum=128)
        if purpose not in _PURPOSES or scope not in _SCOPES:
            raise ValueError("credential purpose or scope is not supported")
        if purpose == "tushare_token" and (provider != "tushare" or scope != "system"):
            raise ValueError("Tushare credentials must use the system scope and tushare provider")
        if purpose == "web_search_api_key" and (provider != "deepseek" or scope != "user"):
            raise ValueError("search credentials must use the user scope and deepseek provider")
        if purpose == "model_api_key" and provider not in _MODEL_PROVIDER_IDS:
            raise ValueError("model credential provider is not in the BYQ catalogue")
        if scope == "system" and actor_role != "admin":
            raise CredentialForbidden("system credentials require admin role")
        record_owner = owner_principal if scope == "user" else None
        request_hash = _request_hash(
            {
                "purpose": purpose,
                "provider": provider,
                "scope": scope,
                "owner": record_owner,
                "label": label,
                "secret_sha256": _secret_digest(secret),
            }
        )
        credential_id = _new_id("cred")
        envelope = self.cipher.encrypt(
            secret,
            aad=_aad(credential_id, purpose, provider, scope, record_owner),
        )
        now = _now()
        try:
            with self._transaction() as connection:
                execute(connection,"SET LOCAL lock_timeout = '2s'")
                execute(connection,"SELECT pg_advisory_xact_lock(hashtextextended(:identity,0))",
                        {"identity":json.dumps(["credential-create",scope,record_owner,idempotency_key],separators=(",",":"))})
                existing_rows = execute(
                    connection,
                    """SELECT * FROM credentials
                    WHERE scope = :scope
                      AND owner_principal IS NOT DISTINCT FROM :owner_principal
                      AND idempotency_key = :idempotency_key LIMIT 2""",
                    {
                        "scope": scope,
                        "owner_principal": record_owner,
                        "idempotency_key": idempotency_key,
                    },
                )
                if len(existing_rows) > 1:
                    raise CredentialConflict("credential original identity is ambiguous")
                existing = existing_rows[0] if existing_rows else None
                if existing is not None:
                    if existing["request_hash"] != request_hash:
                        raise CredentialConflict("credential idempotency key was reused")
                    return self._public_credential(existing)
                execute(
                    connection,
                    """INSERT INTO credentials
                    (credential_id, purpose, provider, scope, owner_principal, label,
                     status, masked_descriptor, envelope_version, envelope_key_id,
                     envelope_nonce, envelope_ciphertext, version, idempotency_key,
                     request_hash, created_by, updated_by, created_at, updated_at, revoked_at)
                    VALUES (:credential_id, :purpose, :provider, :scope, :owner_principal,
                            :label, 'active', :masked, :envelope_version, :key_id,
                            :nonce, :ciphertext, 1, :idempotency_key, :request_hash,
                            :actor, :actor, :created_at, :updated_at, NULL)""",
                    {
                        "credential_id": credential_id,
                        "purpose": purpose,
                        "provider": provider,
                        "scope": scope,
                        "owner_principal": record_owner,
                        "label": label,
                        "masked": _mask(secret),
                        **envelope,
                        "idempotency_key": idempotency_key,
                        "request_hash": request_hash,
                        "actor": actor_principal,
                        "created_at": now,
                        "updated_at": now,
                    },
                )
                self._audit(
                    connection,
                    credential_id=credential_id,
                    scope=scope,
                    owner=record_owner,
                    actor=actor_principal,
                    action="created",
                    request_id=idempotency_key,
                    prior_version=None,
                    new_version=1,
                )
        except IntegrityError as exc:
            raise CredentialConflict("credential request conflicts with existing state") from exc
        return self.get_credential(credential_id, owner=owner_principal, actor_role=actor_role)

    def list_credentials(self, owner: object, *, actor_role: str = "user") -> list[dict[str, object]]:
        owner_principal = _principal(owner)
        if actor_role == "admin":
            rows = self._execute(
                """SELECT * FROM credentials
                WHERE (scope = 'user' AND owner_principal = :owner)
                   OR scope = 'system'
                ORDER BY created_at DESC, credential_id DESC""",
                {"owner": owner_principal},
            )
        else:
            rows = self._execute(
                """SELECT * FROM credentials
                WHERE scope = 'user' AND owner_principal = :owner
                ORDER BY created_at DESC, credential_id DESC""",
                {"owner": owner_principal},
            )
        return [self._public_credential(row) for row in rows]

    def get_credential(
        self,
        credential_id: object,
        *,
        owner: object,
        actor_role: str = "user",
    ) -> dict[str, object]:
        credential_id = _identifier(credential_id, field="credential_id", prefix="cred")
        owner_principal = _principal(owner)
        row = self._fetch_one(
            "SELECT * FROM credentials WHERE credential_id = :credential_id",
            {"credential_id": credential_id},
        )
        if row is None or not self._can_access(row, owner_principal, actor_role):
            raise CredentialNotFound("credential not found")
        return self._public_credential(row)

    def discover_models(
        self,
        credential_id: object,
        *,
        owner: object,
        actor_role: str = "user",
        fetch: "Any" = None,
    ) -> dict[str, object]:
        """Refresh the provider's live model list for one active credential.

        The decrypted secret is used only for the bounded outbound call and is
        never returned. Unknown providers and provider errors fail closed.
        """
        credential_id = _identifier(credential_id, field="credential_id", prefix="cred")
        owner_principal = _principal(owner)
        row = self._fetch_one(
            "SELECT * FROM credentials WHERE credential_id = :credential_id",
            {"credential_id": credential_id},
        )
        if row is None or not self._can_access(row, owner_principal, actor_role):
            raise CredentialNotFound("credential not found")
        if row.get("status") != "active" or row.get("purpose") != "model_api_key":
            raise CredentialUnavailable("model credential is unavailable")
        provider = str(row.get("provider"))
        base_url = _MODEL_PROVIDER_BASE_URLS.get(provider)
        if base_url is None:
            raise CredentialUnavailable("model provider is unavailable")
        if not self.cipher.configured:
            raise CredentialUnavailable("credential encryption is unavailable")
        secret = self.cipher.decrypt(
            {
                "envelope_version": row["envelope_version"],
                "key_id": row["envelope_key_id"],
                "nonce": row["envelope_nonce"],
                "ciphertext": row["envelope_ciphertext"],
            },
            aad=_aad(credential_id, str(row.get("purpose")), provider,
                     str(row.get("scope")), owner_principal),
        )
        fetcher = fetch or _default_model_list_fetch
        status, body = fetcher(base_url + "/models", secret, _MODEL_DISCOVERY_TIMEOUT_SECONDS)
        if status != 200:
            raise CredentialUnavailable("model provider is unavailable")
        try:
            payload = json.loads(body)
        except (TypeError, ValueError) as error:
            raise CredentialUnavailable("model provider returned an invalid response") from error
        entries = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            raise CredentialUnavailable("model provider returned an invalid response")
        models: list[dict[str, object]] = []
        seen: set[str] = set()
        for item in entries[:MAX_DISCOVERED_MODELS]:
            if not isinstance(item, dict):
                continue
            model = item.get("id")
            if not isinstance(model, str) or not model.strip():
                continue
            model = model.strip()
            if len(model) > 128 or model in seen:
                continue
            seen.add(model)
            runtime = _runtime_provider_for(provider, model)
            catalog = _CATALOG.get((provider, model))
            models.append({
                "model": model, "display_name": model,
                "reasoning_supported": bool(catalog and catalog["reasoning_supported"]),
                "runtime_provider": runtime,
                "supported": _runtime_model_supported(runtime, model),
            })
        if not models:
            raise CredentialUnavailable("model provider returned no models")
        discovered_at = _now()
        with self._transaction() as connection:
            # Full refresh for this credential: drop every prior row first so
            # stale models that are no longer in the runtime allowlist cannot
            # survive a re-run. Only supported (allowlisted) rows are re-inserted
            # below, so a non-allowlisted discovery result is never selectable.
            execute(
                connection,
                "DELETE FROM credential_discovered_models WHERE credential_id = :credential_id",
                {"credential_id": credential_id},
            )
            for item in models:
                if not item["supported"]:
                    continue
                execute(
                    connection,
                    """INSERT INTO credential_discovered_models
                       (credential_id, model, runtime_provider, discovered_at)
                       VALUES (:credential_id, :model, :runtime_provider, :discovered_at)""",
                    {
                        "credential_id": credential_id,
                        "model": item["model"],
                        "runtime_provider": item["runtime_provider"],
                        "discovered_at": discovered_at,
                    },
                )
        return {"provider": provider, "models": models}

    def _discovered_runtime_provider(self, credential_id: str, model: str) -> str | None:
        row = self._fetch_one(
            """SELECT runtime_provider FROM credential_discovered_models
               WHERE credential_id = :credential_id AND model = :model""",
            {"credential_id": credential_id, "model": model},
        )
        return str(row["runtime_provider"]) if row is not None else None

    def update_credential(
        self,
        credential_id: object,
        owner: object,
        payload: object,
        *,
        actor: object,
        actor_role: str = "user",
    ) -> dict[str, object]:
        credential_id = _identifier(credential_id, field="credential_id", prefix="cred")
        owner_principal = _principal(owner)
        actor_principal = _principal(actor, field="actor_principal")
        if not isinstance(payload, dict):
            raise ValueError("credential update must be an object")
        allowed = {"label", "secret", "status", "expected_version", "request_id"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"credential update has unknown fields: {', '.join(unknown)}")
        expected = _expected_version(payload.get("expected_version"))
        request_id = _text(payload.get("request_id"), field="request_id", maximum=128)
        with self._transaction() as connection:
            row = fetch_one(
                connection,
                "SELECT * FROM credentials WHERE credential_id = :credential_id FOR UPDATE",
                {"credential_id": credential_id},
            )
            if row is None or not self._can_access(row, owner_principal, actor_role):
                raise CredentialNotFound("credential not found")
            if row["status"] == "revoked":
                raise CredentialConflict("revoked credential cannot be updated")
            if row["version"] != expected:
                raise CredentialConflict("credential version conflict")
            label = _text(payload.get("label", row["label"]), field="label", maximum=120)
            status = payload.get("status", row["status"])
            if status not in {"active", "disabled"}:
                raise ValueError("credential status must be active or disabled")
            envelope_version = row["envelope_version"]
            key_id = row["envelope_key_id"]
            nonce = row["envelope_nonce"]
            ciphertext = row["envelope_ciphertext"]
            masked = row["masked_descriptor"]
            action = "updated"
            if "secret" in payload:
                secret = _text(payload.get("secret"), field="secret", maximum=16384)
                envelope = self.cipher.encrypt(
                    secret,
                    aad=_aad(
                        credential_id,
                        str(row["purpose"]),
                        str(row["provider"]),
                        str(row["scope"]),
                        row["owner_principal"],
                    ),
                )
                envelope_version = envelope["envelope_version"]
                key_id = envelope["key_id"]
                nonce = envelope["nonce"]
                ciphertext = envelope["ciphertext"]
                masked = _mask(secret)
                action = "secret_replaced"
            elif status != row["status"]:
                action = "enabled" if status == "active" else "disabled"
            new_version = expected + 1
            execute(
                connection,
                """UPDATE credentials SET label = :label, status = :status,
                   masked_descriptor = :masked, envelope_version = :envelope_version,
                   envelope_key_id = :key_id, envelope_nonce = :nonce,
                   envelope_ciphertext = :ciphertext, version = :version,
                   updated_by = :actor, updated_at = :updated_at
                   WHERE credential_id = :credential_id""",
                {
                    "credential_id": credential_id,
                    "label": label,
                    "status": status,
                    "masked": masked,
                    "envelope_version": envelope_version,
                    "key_id": key_id,
                    "nonce": nonce,
                    "ciphertext": ciphertext,
                    "version": new_version,
                    "actor": actor_principal,
                    "updated_at": _now(),
                },
            )
            self._audit(
                connection,
                credential_id=credential_id,
                scope=str(row["scope"]),
                owner=row["owner_principal"],
                actor=actor_principal,
                action=action,
                request_id=request_id,
                prior_version=expected,
                new_version=new_version,
            )
        return self.get_credential(credential_id, owner=owner_principal, actor_role=actor_role)

    def revoke_credential(
        self,
        credential_id: object,
        owner: object,
        *,
        actor: object,
        expected_version: object,
        request_id: object,
        actor_role: str = "user",
    ) -> dict[str, object]:
        credential_id = _identifier(credential_id, field="credential_id", prefix="cred")
        owner_principal = _principal(owner)
        actor_principal = _principal(actor, field="actor_principal")
        expected = _expected_version(expected_version)
        request_id = _text(request_id, field="request_id", maximum=128)
        with self._transaction() as connection:
            row = fetch_one(
                connection,
                "SELECT * FROM credentials WHERE credential_id = :credential_id FOR UPDATE",
                {"credential_id": credential_id},
            )
            if row is None or not self._can_access(row, owner_principal, actor_role):
                raise CredentialNotFound("credential not found")
            if row["status"] == "revoked":
                prior = fetch_one(connection,"SELECT action FROM credential_audit WHERE credential_id=:identity AND request_id=:key LIMIT 1",
                                  {"identity":credential_id,"key":request_id})
                if prior is not None and prior["action"] not in {"revoked","revoked_noop"}:
                    raise CredentialConflict("credential request identity was reused")
                if prior is None:
                    self._audit(connection,credential_id=credential_id,scope=str(row["scope"]),owner=row["owner_principal"],
                                actor=actor_principal,action="revoked_noop",request_id=request_id,prior_version=row["version"],new_version=row["version"])
                return self._public_credential(row)
            if row["version"] != expected:
                raise CredentialConflict("credential version conflict")
            new_version = expected + 1
            now = _now()
            execute(
                connection,
                """UPDATE credentials SET status = 'revoked',
                   envelope_version = NULL, envelope_key_id = NULL,
                   envelope_nonce = NULL, envelope_ciphertext = NULL,
                   version = :version, updated_by = :actor,
                   updated_at = :updated_at, revoked_at = :updated_at
                   WHERE credential_id = :credential_id""",
                {
                    "credential_id": credential_id,
                    "version": new_version,
                    "actor": actor_principal,
                    "updated_at": now,
                },
            )
            profile_rows = execute(
                connection,
                "SELECT profile_id FROM model_profiles WHERE credential_id = :credential_id AND status <> 'deleted'",
                {"credential_id": credential_id},
            )
            for profile in profile_rows:
                execute(
                    connection,
                    """UPDATE agent_model_bindings SET
                       version = version + 1, updated_at = :updated_at
                       WHERE profile_id = :profile_id""",
                    {"profile_id": profile["profile_id"], "updated_at": now},
                )
            execute(
                connection,
                """UPDATE model_profiles SET status = 'disabled',
                   version = version + 1, updated_at = :updated_at
                   WHERE credential_id = :credential_id AND status <> 'deleted'""",
                {"credential_id": credential_id, "updated_at": now},
            )
            self._audit(
                connection,
                credential_id=credential_id,
                scope=str(row["scope"]),
                owner=row["owner_principal"],
                actor=actor_principal,
                action="revoked",
                request_id=request_id,
                prior_version=expected,
                new_version=new_version,
            )
        return self.get_credential(credential_id, owner=owner_principal, actor_role=actor_role)

    def reconcile_model_write(
        self, operation, request_id, *, owner, credential_id=None,
        purpose="model_api_key",
    ):
        owner = _principal(owner)
        request_id = _text(request_id,field="request_id",maximum=128)
        purpose = _text(purpose, field="purpose", maximum=32)
        if purpose not in {"model_api_key", "web_search_api_key"}:
            raise ValueError("credential receipt purpose is not supported")
        actions = {"create":{"created"},"update":{"updated","secret_replaced","enabled","disabled"},"revoke":{"revoked","revoked_noop"}}
        if operation not in actions:
            raise ValueError("unsupported credential receipt operation")
        identity = None if operation == "create" else _identifier(credential_id,field="credential_id",prefix="cred")
        rows = self._execute("""SELECT a.credential_id,a.action,a.new_version FROM credential_audit a
            JOIN credentials c USING(credential_id)
            WHERE a.owner_principal=:owner AND c.owner_principal=:owner
              AND a.scope='user' AND c.scope='user' AND c.purpose=:purpose
              AND a.request_id=:key AND a.outcome='completed' AND a.action IN (SELECT jsonb_array_elements_text(CAST(:actions AS JSONB)))
              AND (CAST(:identity AS TEXT) IS NULL OR a.credential_id=:identity) LIMIT 2""",
            {"owner":owner,"key":request_id,"identity":identity,
             "purpose":purpose,"actions":sorted(actions[operation])})
        matching = [row for row in rows if row["action"] in actions[operation]]
        if not matching:
            return {"state":"not_found"}
        if len(matching) != 1:
            raise CredentialConflict("credential receipt identity is ambiguous")
        row = matching[0]
        return {"state":"confirmed","operation":operation,"credential_id":row["credential_id"],"committed_version":row["new_version"]}

    def list_audit(self, owner: object, *, limit: int = 100) -> list[dict[str, object]]:
        owner_principal = _principal(owner)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 200:
            raise ValueError("audit limit must be between 1 and 200")
        return self._execute(
            """SELECT audit_id, credential_id, scope, owner_principal,
                      actor_principal, action, request_id, prior_version,
                      (SELECT purpose FROM credentials WHERE credentials.credential_id = credential_audit.credential_id) AS purpose,
                      new_version, outcome, created_at
               FROM credential_audit
               WHERE owner_principal = :owner
               ORDER BY created_at DESC, audit_id DESC LIMIT :limit""",
            {"owner": owner_principal, "limit": limit},
        )

    def create_profile(self, owner: object, payload: object) -> dict[str, object]:
        owner_principal = _principal(owner)
        if not isinstance(payload, dict):
            raise ValueError("model profile request must be an object")
        allowed = {
            "credential_id", "key_name", "display_name", "provider", "model",
            "temperature", "reasoning_enabled",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"model profile request has unknown fields: {', '.join(unknown)}")
        credential_id = _identifier(payload.get("credential_id"), field="credential_id", prefix="cred")
        key_name = _text(payload.get("key_name"), field="key_name", maximum=64)
        display_name = _text(payload.get("display_name"), field="display_name", maximum=120)
        provider = _text(payload.get("provider"), field="provider", maximum=32)
        model = _text(payload.get("model"), field="model", maximum=96)
        credential = self._fetch_one(
            "SELECT * FROM credentials WHERE credential_id = :credential_id",
            {"credential_id": credential_id},
        )
        if (
            credential is None
            or credential["scope"] != "user"
            or credential["owner_principal"] != owner_principal
            or credential["purpose"] != "model_api_key"
            or credential["provider"] != provider
            or credential["status"] != "active"
        ):
            raise CredentialNotFound("active model credential not found")
        catalog = _CATALOG.get((provider, model))
        if catalog is None:
            # ADR-0075: models discovered for this credential are selectable
            # even without a static catalogue entry; ADR-0076 additionally
            # requires the runtime provider to accept that exact model id, so a
            # stale discovery row cannot offer a model the DSH runtime rejects.
            runtime = self._discovered_runtime_provider(credential_id, model)
            if runtime is None:
                raise ValueError("model profile is not in the BYQ catalogue")
            if not _runtime_model_supported(runtime, model):
                raise ValueError("discovered model is not in the runtime allowlist")
            reasoning_supported = False
        else:
            reasoning_supported = bool(catalog["reasoning_supported"])
        temperature = payload.get("temperature", 0.2)
        if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
            raise ValueError("temperature must be numeric")
        temperature = float(temperature)
        if temperature < 0 or temperature > 2:
            raise ValueError("temperature must be between 0 and 2")
        reasoning_enabled = _optional_bool(
            payload.get("reasoning_enabled"),
            field="reasoning_enabled",
            default=False,
        )
        if reasoning_enabled and not reasoning_supported:
            raise ValueError("selected model does not support reasoning mode")
        profile_id = _new_id("profile")
        now = _now()
        try:
            self._execute(
                """INSERT INTO model_profiles
                (profile_id, owner_principal, credential_id, key_name,
                 display_name, provider, model, temperature, reasoning_enabled,
                 status, version, created_at, updated_at)
                VALUES (:profile_id, :owner, :credential_id, :key_name,
                        :display_name, :provider, :model, :temperature,
                        :reasoning_enabled, 'active', 1, :created_at, :updated_at)""",
                {
                    "profile_id": profile_id,
                    "owner": owner_principal,
                    "credential_id": credential_id,
                    "key_name": key_name,
                    "display_name": display_name,
                    "provider": provider,
                    "model": model,
                    "temperature": temperature,
                    "reasoning_enabled": reasoning_enabled,
                    "created_at": now,
                    "updated_at": now,
                },
            )
        except IntegrityError as exc:
            raise CredentialConflict("model profile key already exists") from exc
        return self.get_profile(profile_id, owner=owner_principal)

    def reconcile_profile_creation(self, owner: object, key_name: object) -> dict[str, object]:
        owner = _principal(owner)
        key_name = _text(key_name, field="key_name", maximum=64)
        # These configuration fields are immutable; deletion changes status/version only.
        row = self._fetch_one("""SELECT profile_id,credential_id,key_name,display_name,
            provider,model,temperature,reasoning_enabled FROM model_profiles
            WHERE owner_principal=:owner AND key_name=:key""", {"owner":owner,"key":key_name})
        if row is None:
            return {"state":"not_found"}
        original = {field:row[field] for field in ("credential_id","key_name","display_name","provider","model","temperature","reasoning_enabled")}
        return {"state":"confirmed","profile_id":row["profile_id"],"committed_version":1,"input":original}

    def list_profiles(self, owner: object) -> list[dict[str, object]]:
        owner_principal = _principal(owner)
        rows = self._execute(
            """SELECT p.*, c.status AS credential_status
               FROM model_profiles p JOIN credentials c USING(credential_id)
               WHERE p.owner_principal = :owner
               ORDER BY p.created_at DESC, p.profile_id DESC""",
            {"owner": owner_principal},
        )
        return [self._public_profile(row) for row in rows]

    def get_profile(self, profile_id: object, *, owner: object) -> dict[str, object]:
        profile_id = _identifier(profile_id, field="profile_id", prefix="profile")
        owner_principal = _principal(owner)
        row = self._fetch_one(
            """SELECT p.*, c.status AS credential_status
               FROM model_profiles p JOIN credentials c USING(credential_id)
               WHERE p.profile_id = :profile_id AND p.owner_principal = :owner""",
            {"profile_id": profile_id, "owner": owner_principal},
        )
        if row is None:
            raise CredentialNotFound("model profile not found")
        return self._public_profile(row)

    def _record_model_command(self, connection, *, owner, actor, operation, resource_id, expected_version, profile_id, committed_version, effect):
        execute(connection,"""INSERT INTO model_command_receipts
            (owner_principal,operation,resource_id,expected_version,profile_id,committed_version,actor_principal,effect_json,created_at)
            VALUES (:owner,:operation,:resource,:expected,:profile,:version,:actor,:effect,:created)""",
            {"owner":owner,"operation":operation,"resource":resource_id,"expected":expected_version,
             "profile":profile_id,"version":committed_version,"actor":actor,"effect":effect,"created":_now()})

    def _record_profile_status_receipt(self, connection, *, owner, actor, operation, resource_id, expected_version, committed_version, effect):
        execute(connection,"""INSERT INTO model_profile_status_receipts
            (owner_principal,operation,resource_id,expected_version,committed_version,actor_principal,effect_json,created_at)
            VALUES (:owner,:operation,:resource,:expected,:version,:actor,:effect,:created)""",
            {"owner":owner,"operation":operation,"resource":resource_id,"expected":expected_version,
             "version":committed_version,"actor":actor,"effect":effect,"created":_now()})

    def reconcile_model_command(self, owner, operation, resource_id, expected_version, profile_id=None):
        owner=_principal(owner)
        if isinstance(expected_version,bool) or not isinstance(expected_version,int) or expected_version<0:
            raise ValueError("expected_version must be a non-negative integer")
        if operation in _PROFILE_STATUS_OPERATIONS:
            resource_id=_identifier(resource_id,field="profile_id",prefix="profile")
            if profile_id is not None or expected_version<1:raise ValueError("invalid profile status identity")
            profile_id=resource_id
            row=self._fetch_one("""SELECT committed_version FROM model_profile_status_receipts
                WHERE owner_principal=:owner AND operation=:operation AND resource_id=:resource
                  AND expected_version=:expected""",
                {"owner":owner,"operation":operation,"resource":resource_id,"expected":expected_version})
        elif operation=='binding':
            resource_id=_text(resource_id,field="agent_id",maximum=64)
            if resource_id not in _AGENT_IDS:raise ValueError("agent_id is not bindable")
            profile_id=None if profile_id is None else _identifier(profile_id,field="profile_id",prefix="profile")
            row=self._fetch_one("""SELECT committed_version FROM model_command_receipts
                WHERE owner_principal=:owner AND operation=:operation AND resource_id=:resource
                  AND expected_version=:expected AND profile_id IS NOT DISTINCT FROM CAST(:profile AS TEXT)""",
                {"owner":owner,"operation":operation,"resource":resource_id,"expected":expected_version,"profile":profile_id})
        elif operation=='delete_profile':
            resource_id=_identifier(resource_id,field="profile_id",prefix="profile")
            if profile_id is not None or expected_version<1:raise ValueError("invalid profile deletion identity")
            profile_id=resource_id
            row=self._fetch_one("""SELECT committed_version FROM model_command_receipts
                WHERE owner_principal=:owner AND operation=:operation AND resource_id=:resource
                  AND expected_version=:expected AND profile_id IS NOT DISTINCT FROM CAST(:profile AS TEXT)""",
                {"owner":owner,"operation":operation,"resource":resource_id,"expected":expected_version,"profile":profile_id})
        else:raise ValueError("unsupported model command")
        if row is None:return {"state":"not_found"}
        return {"state":"confirmed","operation":operation,"resource_id":resource_id,"expected_version":expected_version,
                "profile_id":profile_id,"committed_version":row["committed_version"]}

    def delete_profile(
        self,
        profile_id: object,
        owner: object,
        *,
        expected_version: object,
        actor: object | None = None,
    ) -> dict[str, object]:
        profile_id = _identifier(profile_id, field="profile_id", prefix="profile")
        owner_principal = _principal(owner)
        expected = _expected_version(expected_version)
        actor_principal = _principal(owner_principal if actor is None else actor, field="actor_principal")
        with self._transaction() as connection:
            row = fetch_one(
                connection,
                """SELECT * FROM model_profiles
                   WHERE profile_id = :profile_id AND owner_principal = :owner
                   FOR UPDATE""",
                {"profile_id": profile_id, "owner": owner_principal},
            )
            if row is None:
                raise CredentialNotFound("model profile not found")
            if row["version"] != expected:
                raise CredentialConflict("model profile version conflict")
            now = _now()
            unbound = execute(
                connection,
                """UPDATE agent_model_bindings SET profile_id = NULL,
                   version = version + 1, updated_at = :updated_at
                   WHERE owner_principal = :owner AND profile_id = :profile_id RETURNING agent_id, version""",
                {"owner": owner_principal, "profile_id": profile_id, "updated_at": now},
            )
            committed = fetch_one(
                connection,
                """UPDATE model_profiles SET status = 'deleted', version = version + 1,
                   updated_at = :updated_at WHERE profile_id = :profile_id RETURNING *""",
                {"profile_id": profile_id, "updated_at": now},
            )
            self._record_model_command(connection,owner=owner_principal,actor=actor_principal,operation="delete_profile",
                resource_id=profile_id,expected_version=expected,profile_id=profile_id,committed_version=committed["version"],effect={"unbound_agents":unbound})
        committed["credential_status"]=None  # Deleted profiles are unavailable regardless of credential state.
        return self._public_profile(committed)

    def disable_profile(
        self,
        profile_id: object,
        owner: object,
        *,
        expected_version: object,
        actor: object | None = None,
    ) -> dict[str, object]:
        """Move an active profile to ``disabled`` and auto-unbind its agents (ADR-0076)."""
        return self._transition_profile_status(
            "disable_profile", profile_id, owner, expected_version=expected_version, actor=actor,
        )

    def enable_profile(
        self,
        profile_id: object,
        owner: object,
        *,
        expected_version: object,
        actor: object | None = None,
    ) -> dict[str, object]:
        """Move a disabled profile back to ``active`` without rebinding agents (ADR-0076)."""
        return self._transition_profile_status(
            "enable_profile", profile_id, owner, expected_version=expected_version, actor=actor,
        )

    def _transition_profile_status(
        self,
        operation: str,
        profile_id: object,
        owner: object,
        *,
        expected_version: object,
        actor: object | None = None,
    ) -> dict[str, object]:
        if operation not in _PROFILE_STATUS_OPERATIONS:
            raise ValueError("unsupported model profile status operation")
        target_status = _PROFILE_STATUS_OPERATIONS[operation]
        profile_id = _identifier(profile_id, field="profile_id", prefix="profile")
        owner_principal = _principal(owner)
        expected = _expected_version(expected_version)
        actor_principal = _principal(owner_principal if actor is None else actor, field="actor_principal")
        with self._transaction() as connection:
            row = fetch_one(
                connection,
                """SELECT * FROM model_profiles
                   WHERE profile_id = :profile_id AND owner_principal = :owner
                   FOR UPDATE""",
                {"profile_id": profile_id, "owner": owner_principal},
            )
            if row is None:
                raise CredentialNotFound("model profile not found")
            # Idempotent retry: the same operation+expected_version already
            # committed, so return the current row without bumping again.
            receipt = fetch_one(
                connection,
                """SELECT committed_version FROM model_profile_status_receipts
                   WHERE owner_principal = :owner AND operation = :operation
                     AND resource_id = :resource AND expected_version = :expected""",
                {"owner": owner_principal, "operation": operation,
                 "resource": profile_id, "expected": expected},
            )
            if receipt is not None:
                current = fetch_one(
                    connection,
                    """SELECT p.*, c.status AS credential_status
                       FROM model_profiles p JOIN credentials c USING(credential_id)
                       WHERE p.profile_id = :profile_id""",
                    {"profile_id": profile_id},
                )
                return self._public_profile(current)
            if row["status"] == "deleted":
                raise CredentialConflict("deleted model profile is terminal")
            if row["version"] != expected:
                raise CredentialConflict("model profile version conflict")
            if operation == "disable_profile" and row["status"] != "active":
                raise CredentialConflict("model profile is not active")
            if operation == "enable_profile" and row["status"] != "disabled":
                raise CredentialConflict("model profile is not disabled")
            now = _now()
            unbound: list[dict[str, object]] = []
            if operation == "disable_profile":
                unbound = execute(
                    connection,
                    """UPDATE agent_model_bindings SET profile_id = NULL,
                       version = version + 1, updated_at = :updated_at
                       WHERE owner_principal = :owner AND profile_id = :profile_id
                       RETURNING agent_id, version""",
                    {"owner": owner_principal, "profile_id": profile_id, "updated_at": now},
                )
            committed = fetch_one(
                connection,
                """UPDATE model_profiles SET status = :status, version = version + 1,
                   updated_at = :updated_at WHERE profile_id = :profile_id RETURNING *""",
                {"status": target_status, "profile_id": profile_id, "updated_at": now},
            )
            effect = {"unbound_agents": unbound}
            self._record_profile_status_receipt(
                connection, owner=owner_principal, actor=actor_principal, operation=operation,
                resource_id=profile_id, expected_version=expected,
                committed_version=committed["version"], effect=effect,
            )
            self._audit(
                connection,
                credential_id=str(row["credential_id"]),
                scope="user",
                owner=owner_principal,
                actor=actor_principal,
                action=operation,
                request_id=f"{operation}:{profile_id}:{expected}",
                prior_version=expected,
                new_version=committed["version"],
            )
        current = self._fetch_one(
            """SELECT p.*, c.status AS credential_status
               FROM model_profiles p JOIN credentials c USING(credential_id)
               WHERE p.profile_id = :profile_id""",
            {"profile_id": profile_id},
        )
        return self._public_profile(current)

    def list_bindings(self, owner: object) -> list[dict[str, object]]:
        owner_principal = _principal(owner)
        rows = self._execute(
            """SELECT b.owner_principal, b.agent_id, b.profile_id, b.version,
                      b.updated_at, p.display_name, p.model, p.status AS profile_status
               FROM agent_model_bindings b
               LEFT JOIN model_profiles p ON p.profile_id = b.profile_id
               WHERE b.owner_principal = :owner ORDER BY b.agent_id""",
            {"owner": owner_principal},
        )
        by_agent = {str(row["agent_id"]): row for row in rows}
        return [self._public_binding(by_agent.get(agent_id), owner_principal, agent_id) for agent_id in sorted(_AGENT_IDS)]

    def bind(
        self,
        owner: object,
        agent_id: object,
        profile_id: object | None,
        *,
        expected_version: object | None = None,
        actor: object | None = None,
    ) -> dict[str, object]:
        owner_principal = _principal(owner)
        actor_principal = _principal(owner_principal if actor is None else actor, field="actor_principal")
        agent = _text(agent_id, field="agent_id", maximum=64)
        if agent not in _AGENT_IDS:
            raise ValueError("agent_id is not bindable")
        profile: dict[str, object] | None = None
        if profile_id is not None:
            parsed_profile_id = _identifier(profile_id, field="profile_id", prefix="profile")
            profile = self._fetch_one(
                """SELECT p.*, c.status AS credential_status
                   FROM model_profiles p JOIN credentials c USING(credential_id)
                   WHERE p.profile_id = :profile_id AND p.owner_principal = :owner""",
                {"profile_id": parsed_profile_id, "owner": owner_principal},
            )
            if (
                profile is None
                or profile["status"] != "active"
                or profile["credential_status"] != "active"
            ):
                raise CredentialNotFound("active model profile not found")
        current = self._fetch_one(
            """SELECT * FROM agent_model_bindings
               WHERE owner_principal = :owner AND agent_id = :agent_id""",
            {"owner": owner_principal, "agent_id": agent},
        )
        if current is not None:
            expected = _expected_version(expected_version)
            if current["version"] != expected:
                raise CredentialConflict("Agent binding version conflict")
            version = expected + 1
        else:
            if expected_version not in {None, 0}:
                raise CredentialConflict("Agent binding version conflict")
            expected = 0
            version = 1
        now = _now()
        with self._transaction() as connection:
            execute(connection, "SET LOCAL lock_timeout = '2s'")
            committed = fetch_one(connection,
                """INSERT INTO agent_model_bindings
                (owner_principal, agent_id, profile_id, version, updated_at)
                VALUES (:owner, :agent_id, :profile_id, :version, :updated_at)
                ON CONFLICT(owner_principal, agent_id) DO UPDATE SET
                    profile_id = excluded.profile_id,
                    version = excluded.version,
                    updated_at = excluded.updated_at
                WHERE agent_model_bindings.version = :expected
                RETURNING *""",
                {
                    "owner": owner_principal,
                    "agent_id": agent,
                    "profile_id": None if profile is None else profile["profile_id"],
                    "version": version, "expected": expected,
                    "updated_at": now,
                },
            )
            if committed is None:
                raise CredentialConflict("Agent binding version conflict")
            self._record_model_command(connection,owner=owner_principal,actor=actor_principal,operation="binding",
                resource_id=agent,expected_version=expected,profile_id=None if profile is None else profile["profile_id"],
                committed_version=committed["version"],effect={})
        committed.update({"display_name":None if profile is None else profile["display_name"],
                          "model":None if profile is None else profile["model"],
                          "profile_status":None if profile is None else profile["status"]})
        return self._public_binding(committed,owner_principal,agent)

    def _resolve_model_binding(
        self, owner: object, agent_id: object, *, include_envelope: bool,
    ) -> tuple[str, dict[str, object], str] | None:
        owner_principal = _principal(owner)
        agent = _text(agent_id, field="agent_id", maximum=64)
        if agent not in _AGENT_IDS:
            raise CredentialNotFound("Agent binding not found")
        envelope_columns = (
            ", c.envelope_version, c.envelope_key_id, c.envelope_nonce, c.envelope_ciphertext"
            if include_envelope else ""
        )
        row = self._fetch_one(
            """SELECT b.profile_id, b.version AS binding_version,
                      p.version AS profile_version, p.provider, p.model, p.temperature,
                      p.reasoning_enabled, p.status AS profile_status,
                      c.credential_id, c.version AS credential_version,
                      c.purpose, c.scope, c.owner_principal,
                      c.status AS credential_status""" + envelope_columns + """
               FROM agent_model_bindings b
               LEFT JOIN model_profiles p ON p.profile_id = b.profile_id
               LEFT JOIN credentials c ON c.credential_id = p.credential_id
               WHERE b.owner_principal = :owner AND b.agent_id = :agent_id""",
            {"owner": owner_principal, "agent_id": agent},
        )
        if row is None or row["profile_id"] is None:
            return None
        if (
            row["profile_status"] != "active"
            or row["credential_status"] != "active"
            or row["scope"] != "user"
            or row["owner_principal"] != owner_principal
            or row["purpose"] != "model_api_key"
        ):
            raise CredentialUnavailable("selected model binding is unavailable")
        catalog = _CATALOG.get((str(row["provider"]), str(row["model"])))
        if catalog is not None:
            runtime_provider = str(catalog["runtime_provider"])
        else:
            discovered = self._discovered_runtime_provider(
                str(row["credential_id"]), str(row["model"]),
            )
            if discovered is None:
                raise CredentialUnavailable("selected model is unavailable")
            runtime_provider = discovered
        # ADR-0076: resolution is the authoritative fail-closed gate. A static
        # catalogue entry is not automatically trusted, and a stale discovery
        # row may predate the current composition, so both branches must pass
        # the same runtime allowlist the DSH runtime enforces. This keeps a
        # bound profile from reaching DSH session creation with a model the
        # runtime rejects.
        if not _runtime_model_supported(runtime_provider, str(row["model"])):
            raise CredentialUnavailable(
                "selected model is not available for the configured runtime"
            )
        return owner_principal, row, runtime_provider

    def resolve_model_route(self, owner: object, agent_id: object) -> dict[str, object] | None:
        """Resolve the selected runtime route without reading or decrypting its key."""
        selected = self._resolve_model_binding(owner, agent_id, include_envelope=False)
        if selected is None:
            return None
        _owner_principal, row, runtime_provider = selected
        return {"provider": runtime_provider, "model": row["model"]}

    def resolve_model(self, owner: object, agent_id: object) -> dict[str, object] | None:
        selected = self._resolve_model_binding(owner, agent_id, include_envelope=True)
        if selected is None:
            return None
        owner_principal, row, runtime_provider = selected
        secret = self.cipher.decrypt(
            {
                "envelope_version": row["envelope_version"],
                "key_id": row["envelope_key_id"],
                "nonce": row["envelope_nonce"],
                "ciphertext": row["envelope_ciphertext"],
            },
            aad=_aad(
                str(row["credential_id"]),
                str(row["purpose"]),
                str(row["provider"]),
                str(row["scope"]),
                owner_principal,
            ),
        )
        return {
            "source": "user_binding",
            "provider": runtime_provider,
            "model": row["model"],
            "temperature": row["temperature"],
            "reasoning_enabled": bool(row["reasoning_enabled"]),
            "api_key": secret,
            "profile_id": row["profile_id"],
            "profile_version": row["profile_version"],
            "credential_id": row["credential_id"],
            "credential_version": row["credential_version"],
            "binding_version": row["binding_version"],
        }

    def resolve_search(self, owner: object) -> dict[str, object] | None:
        """Resolve only the owner's active DeepSeek search credential."""
        owner_principal = _principal(owner)
        rows = self._execute(
            """SELECT * FROM credentials
               WHERE scope = 'user' AND owner_principal = :owner
                 AND purpose = 'web_search_api_key' AND status <> 'revoked'
               ORDER BY created_at DESC, credential_id DESC LIMIT 2""",
            {"owner": owner_principal},
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise CredentialUnavailable("multiple current search credentials are configured")
        row = rows[0]
        if (row["scope"] != "user" or row["owner_principal"] != owner_principal
                or row["purpose"] != "web_search_api_key" or row["provider"] != "deepseek"):
            raise CredentialUnavailable("search credential is unavailable")
        if row["status"] == "disabled":
            return None
        if row["status"] != "active":
            raise CredentialUnavailable("search credential is unavailable")
        secret = self.cipher.decrypt(
            {
                "envelope_version": row["envelope_version"],
                "key_id": row["envelope_key_id"],
                "nonce": row["envelope_nonce"],
                "ciphertext": row["envelope_ciphertext"],
            },
            aad=_aad(
                str(row["credential_id"]), "web_search_api_key", "deepseek",
                "user", owner_principal,
            ),
        )
        return {
            "source": "credential_store",
            "purpose": "web_search_api_key",
            "provider": "deepseek",
            "scope": "user",
            "owner_principal": owner_principal,
            "credential_id": row["credential_id"],
            "credential_version": row["version"],
            "api_key": secret,
        }

    def resolve_tushare(self) -> dict[str, object] | None:
        """Resolve the one active system Tushare credential inside Backend.

        This method is deliberately not exposed through an HTTP resolver.  It
        is consumed only by the Backend-owned provider adapter (ADR-0019).
        Multiple active credentials fail closed instead of selecting one by
        recency and silently charging an unexpected Tushare account.
        """
        rows = self._execute(
            """SELECT * FROM credentials
               WHERE purpose = 'tushare_token' AND provider = 'tushare'
                 AND scope = 'system' AND status = 'active'
               ORDER BY updated_at DESC, credential_id DESC LIMIT 2"""
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise CredentialUnavailable("multiple active Tushare credentials are configured")
        row = rows[0]
        secret = self.cipher.decrypt(
            {
                "envelope_version": row["envelope_version"],
                "key_id": row["envelope_key_id"],
                "nonce": row["envelope_nonce"],
                "ciphertext": row["envelope_ciphertext"],
            },
            aad=_aad(
                str(row["credential_id"]),
                "tushare_token",
                "tushare",
                "system",
                None,
            ),
        )
        return {
            "source": "credential_store",
            "credential_id": row["credential_id"],
            "version": row["version"],
            "token": secret,
        }

    def assert_tushare_create_allowed(self, idempotency_key: object) -> None:
        """Allow a create replay, but reject a second live system token."""
        key = _text(idempotency_key, field="idempotency_key", maximum=128)
        rows = self._execute(
            """SELECT idempotency_key FROM credentials
               WHERE purpose = 'tushare_token' AND provider = 'tushare'
                 AND scope = 'system' AND status <> 'revoked' LIMIT 2"""
        )
        if any(row["idempotency_key"] != key for row in rows):
            raise CredentialConflict("replace or revoke the existing Tushare credential")

    def rewrap_active(self, *, actor: object, request_id: object) -> dict[str, int]:
        actor_principal = _principal(actor, field="actor_principal")
        request_id = _text(request_id, field="request_id", maximum=128)
        if not self.cipher.configured:
            raise CredentialUnavailable("credential encryption is not configured")
        rows = self._execute(
            """SELECT * FROM credentials
               WHERE status IN ('active', 'disabled')
                 AND envelope_ciphertext IS NOT NULL
               ORDER BY credential_id LIMIT 500"""
        )
        rewrapped = 0
        for row in rows:
            if row["envelope_key_id"] == self.cipher.active_key_id:
                continue
            aad = _aad(
                str(row["credential_id"]),
                str(row["purpose"]),
                str(row["provider"]),
                str(row["scope"]),
                row["owner_principal"],
            )
            secret = self.cipher.decrypt(
                {
                    "envelope_version": row["envelope_version"],
                    "key_id": row["envelope_key_id"],
                    "nonce": row["envelope_nonce"],
                    "ciphertext": row["envelope_ciphertext"],
                },
                aad=aad,
            )
            envelope = self.cipher.encrypt(secret, aad=aad)
            with self._transaction() as connection:
                current = fetch_one(
                    connection,
                    "SELECT * FROM credentials WHERE credential_id = :credential_id FOR UPDATE",
                    {"credential_id": row["credential_id"]},
                )
                if current is None or current["version"] != row["version"]:
                    continue
                new_version = int(row["version"]) + 1
                execute(
                    connection,
                    """UPDATE credentials SET envelope_version = :envelope_version,
                       envelope_key_id = :key_id, envelope_nonce = :nonce,
                       envelope_ciphertext = :ciphertext, version = :version,
                       updated_by = :actor, updated_at = :updated_at
                       WHERE credential_id = :credential_id""",
                    {
                        "credential_id": row["credential_id"],
                        **envelope,
                        "version": new_version,
                        "actor": actor_principal,
                        "updated_at": _now(),
                    },
                )
                self._audit(
                    connection,
                    credential_id=str(row["credential_id"]),
                    scope=str(row["scope"]),
                    owner=row["owner_principal"],
                    actor=actor_principal,
                    action="rewrapped",
                    request_id=request_id,
                    prior_version=int(row["version"]),
                    new_version=new_version,
                )
                rewrapped += 1
        return {"rewrapped": rewrapped, "examined": len(rows)}

    @staticmethod
    def _can_access(row: dict[str, object], owner: str, actor_role: str) -> bool:
        return (
            row["scope"] == "user" and row["owner_principal"] == owner
        ) or (
            row["scope"] == "system" and actor_role == "admin"
        )

    @staticmethod
    def _public_credential(row: dict[str, object]) -> dict[str, object]:
        return {
            "credential_id": row["credential_id"],
            "purpose": row["purpose"],
            "provider": row["provider"],
            "scope": row["scope"],
            "label": row["label"],
            "status": row["status"],
            "configured": row["status"] in {"active", "disabled"} and row["envelope_ciphertext"] is not None,
            "masked": row["masked_descriptor"] if row["status"] != "revoked" else "revoked",
            "version": row["version"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _public_profile(row: dict[str, object]) -> dict[str, object]:
        return {
            "profile_id": row["profile_id"],
            "credential_id": row["credential_id"],
            "key_name": row["key_name"],
            "display_name": row["display_name"],
            "provider": row["provider"],
            "model": row["model"],
            "temperature": row["temperature"],
            "reasoning_enabled": bool(row["reasoning_enabled"]),
            "status": row["status"],
            "available": row["status"] == "active" and row["credential_status"] == "active",
            "version": row["version"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _public_binding(
        row: dict[str, object] | None,
        owner: str,
        agent_id: str,
    ) -> dict[str, object]:
        if row is None:
            return {
                "owner_principal": owner,
                "agent_id": agent_id,
                "agent_name": "小巴 Product Agent",
                "profile_id": None,
                "effective_source": "system_default",
                "available": True,
                "version": 0,
                "updated_at": None,
            }
        available = row["profile_id"] is None or row["profile_status"] == "active"
        return {
            "owner_principal": owner,
            "agent_id": agent_id,
            "agent_name": "小巴 Product Agent",
            "profile_id": row["profile_id"],
            "profile_name": row["display_name"],
            "model": row["model"],
            "effective_source": "personal" if row["profile_id"] else "system_default",
            "available": available,
            "version": row["version"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _audit(
        connection,
        *,
        credential_id: str,
        scope: str,
        owner: str | None,
        actor: str,
        action: str,
        request_id: str,
        prior_version: int | None,
        new_version: int,
    ) -> None:
        execute(
            connection,
            """INSERT INTO credential_audit
            (audit_id, credential_id, scope, owner_principal, actor_principal,
             action, request_id, prior_version, new_version, outcome, created_at)
            VALUES (:audit_id, :credential_id, :scope, :owner_principal,
                    :actor_principal, :action, :request_id, :prior_version,
                    :new_version, 'completed', :created_at)""",
            {
                "audit_id": f"audit_{uuid.uuid4().hex}",
                "credential_id": credential_id,
                "scope": scope,
                "owner_principal": owner,
                "actor_principal": actor,
                "action": action,
                "request_id": request_id,
                "prior_version": prior_version,
                "new_version": new_version,
                "created_at": _now(),
            },
        )


def authorize_resolver(presented: str | None, configured: str | None) -> None:
    if not configured or not presented or not hmac.compare_digest(presented, configured):
        raise CredentialForbidden("credential resolver authentication failed")
