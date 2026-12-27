from __future__ import annotations

import json
import hashlib
import base64
import hmac
import logging
import os
import asyncio
import threading
import time
import uuid
import re
from datetime import datetime, timedelta, timezone
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from contextlib import asynccontextmanager, contextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from packages.contracts.conversation_rehydration import (
    MAX_REHYDRATION_MESSAGE_CHARS,
    MAX_REHYDRATION_MESSAGES,
    MAX_REHYDRATION_TOTAL_CHARS,
    ConversationContextMessage,
)
from packages.operations.admission import AdmissionClosed, chat_admission
from packages.contracts.prompt_rejection import matches_credential_rejection
from packages.contracts.continuation_request import (
    RESERVATION_SCHEMA_VERSION, RESERVATION_SCHEMA_VERSION_V3,
    validate_profile_binding, validate_limits, validate_request_usage, validate_request_usage_v2,
    validate_reservation_v3,
)

from .auth import AuthenticationUnavailable, Principal, authenticate_bearer
from .auth_api import router as auth_router
from .product_api import (
    ProductError, _backend_request, _trusted_agent_headers, router as product_router,
)
from .pooled_http import pooled_http as httpx
from .user_session import SESSION_COOKIE, ProductAuthError, resolve_principal, resolve_user
from .trace_store import TraceConflict, TraceStore
from .session_containment import (
    _owned as containment_owned,
    containment_match,
    preservation_projection,
    project_containment,
)
from .workflow_projection import project_workflow_event
from .agent_lifecycle_delivery import LifecycleDelivery
from .task_continuation import CancelModeConflict, TaskContinuationDelivery
from packages.contracts.agent_run_lifecycle import lifecycle_receipt, project_lifecycle_event
from packages.contracts.domain_call_admission import call_evidence_receipt
from packages.contracts.acp_operator_process_fence import (
    OperatorProcessFenceContractError, digest as _operator_fence_digest,
    validate_operator_observation_record,
    validate_process_fence_handoff, validate_process_fence_handoff_observation,
    validate_process_fence_handoff_confirmation, validate_process_fence_handoff_request,
    validate_fence_close_receipt,
)
from packages.contracts.acp_operator_process_fence import (
    OperatorProcessFenceContractError,
    validate_local_validation_final_receipt,
    validate_local_validation_handoff,
    validate_local_validation_handoff_observation,
    LOCAL_VALIDATION_HANDOFF_OBSERVATION_SCHEMA,
    validate_local_validation_release_observation,
    validate_local_validation_backend_confirmation,
)


SERVICE = "byq-gateway"
VERSION = "0.1.0"
logger = logging.getLogger('uvicorn.error')
TRACE_LIFECYCLE_SEND_ATTEMPTS = 3
TRACE_RETRY_DELAY_SECONDS = 0.05
TRACE_RETRY_MAX_DELAY_SECONDS = 5.0
# The Adapter waits up to 60 seconds for ACP `session/close` to drain and
# respond, then confirms process exit before returning the exact receipt.
# Keep this internal request alive through the Adapter's bounded attempt.
TRACE_TERMINAL_ACK_TIMEOUT_SECONDS = 75.0
_OPERATOR_SUPERSEDED_LIFECYCLE = object()


@asynccontextmanager
async def lifespan(app):
    try:
        _sync_runtime_authority()
    except Exception:
        _set_runtime_authority_state(ready=False)
    answer_delivery.start()
    domain_call_delivery.start()
    task_continuation_delivery.start()
    try:
        yield
    finally:
        task_continuation_delivery.close()
        answer_delivery.close()
        domain_call_delivery.close()


app = FastAPI(title="BeyondQuant Gateway", version=VERSION, lifespan=lifespan)
app.include_router(product_router)
app.include_router(auth_router)
RUNTIME_ADAPTER_URL = os.environ.get("BYQ_RUNTIME_ADAPTER_URL", "http://runtime-adapter:8400")
RUNTIME_SESSION_IDLE_SECONDS = max(5.0, float(os.environ.get("BYQ_RUNTIME_SESSION_IDLE_SECONDS", "30")))
BACKEND_URL = os.environ.get("BYQ_BACKEND_URL", "http://backend:8000")
PRODUCT_TOKEN = os.environ.get("BYQ_PRODUCT_TOKEN")
PRODUCT_PRINCIPAL = os.environ.get("BYQ_PRODUCT_PRINCIPAL", "product-user")
trace_store = TraceStore(os.environ.get("BYQ_WORKFLOW_TRACE_ROOT", "/tmp/byq-workflow-traces"))

RUNTIME_ADAPTER_AUTHORITY_PATH = "/internal/runtime/authority"
RUNTIME_AUTHORITY_BOOT_SCHEMA = "byq-runtime-authority-boot.v1"
RUNTIME_AUTHORITY_RECEIPT_SCHEMA = "byq-runtime-authority-receipt.v1"
RUNTIME_AUTHORITY_CURRENT_SCHEMA = "byq-runtime-authority-current.v1"
RUNTIME_ROOT_TRANSFER_SCHEMA = "byq-runtime-root-authority-transfer.v1"
RUNTIME_ROOT_TRANSFER_RECEIPT_SCHEMA = "byq-runtime-root-authority-transfer-receipt.v1"
RUNTIME_RECOVERY_BINDING_SCHEMA = "byq-runtime-recovery-binding.v1"
RUNTIME_TERMINAL_EVIDENCE_SCHEMA = "byq-runtime-terminal-evidence.v1"
RUNTIME_ROOT_CLOSE_SCHEMA = "byq-runtime-root-close.v1"
WORKSPACE_RUNTIME_RESET_BEGIN_SCHEMA = "workspace-runtime-reset-begin.v1"
WORKSPACE_RUNTIME_RESET_FINALIZE_SCHEMA = "workspace-runtime-reset-finalize.v1"
WORKSPACE_RESET_BEGIN_SCHEMA = "workspace-reset-begin.v1"
WORKSPACE_RESET_FINALIZE_SCHEMA = "workspace-reset-finalize.v1"
_runtime_authority_lock = threading.RLock()
_runtime_authority_sync_lock = threading.Lock()
_runtime_authority_state: dict[str, object] = {
    "ready": False,
    "boot_id": None,
    "authority_epoch": None,
}


def _valid_runtime_boot_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def _set_runtime_authority_state(*, ready: bool, boot_id: str | None = None,
                                 authority_epoch: int | None = None) -> None:
    with _runtime_authority_lock:
        _runtime_authority_state.update({
            "ready": ready,
            "boot_id": boot_id if ready else None,
            "authority_epoch": authority_epoch if ready else None,
        })


def _runtime_authority_snapshot() -> dict[str, object]:
    with _runtime_authority_lock:
        return dict(_runtime_authority_state)


def require_runtime_authority() -> None:
    try:
        _sync_runtime_authority()
        if _runtime_authority_snapshot().get("ready") is not True:
            raise RuntimeError("runtime authority was not established")
    except Exception as exc:
        _set_runtime_authority_state(ready=False)
        raise HTTPException(status_code=503, detail="Agent runtime authority is not ready") from exc


def _adapter_authority() -> dict[str, object]:
    try:
        response = httpx.get(f"{RUNTIME_ADAPTER_URL}{RUNTIME_ADAPTER_AUTHORITY_PATH}", timeout=3.0)
        response.raise_for_status()
        body = response.json()
    except httpx.HTTPError as exc:
        raise RuntimeError("runtime adapter authority is unavailable") from exc
    except ValueError as exc:
        raise RuntimeError("runtime adapter authority returned invalid JSON") from exc
    if (not isinstance(body, dict) or set(body) != {"schema_version", "boot_id", "status"}
            or body.get("schema_version") != "byq-runtime-adapter-authority.v1"
            or not _valid_runtime_boot_id(body.get("boot_id")) or body.get("status") != "ready"):
        raise RuntimeError("runtime adapter authority receipt is invalid")
    return body


class _UnresolvedToolIngress(RuntimeError):
    """Backend cannot close this root until an outstanding tool outcome is known."""


def _backend_runtime_authority_request(method: str, path: str,
                                      payload: dict[str, object] | None = None,
                                      scope: ProductSession | None = None) -> dict[str, object]:
    headers: dict[str, str] = {}
    if path != "/internal/runtime-authority/current":
        token = os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN", "")
        if not token:
            raise RuntimeError("Gateway runtime authority credential is missing")
        headers["Authorization"] = f"Bearer {token}"
    if scope is not None:
        headers.update({"x-byq-owner-principal": scope.principal.subject,
                        "x-byq-workspace-id": scope.workspace_id,
                        "x-byq-trace-id": scope.trace_id})
    try:
        response = httpx.request(
            method,
            f"{BACKEND_URL}{path}",
            json=payload,
            headers=headers,
            timeout=5.0,
        )
        if (method == "POST" and path.startswith("/internal/runtime-authority/roots/")
                and path.endswith("/close") and response.status_code == 409
                and response.json() == {"detail": "unknown ACP tool ingress prevents root close"}):
            raise _UnresolvedToolIngress("root close awaiting tool outcome")
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise RuntimeError("Backend runtime authority request failed") from exc
    if not isinstance(body, dict):
        raise RuntimeError("Backend runtime authority response is invalid")
    return body


def _workspace_runtime_reset_backend_request(
    method: str,
    path: str,
    payload: dict[str, object],
    principal: Principal,
    workspace_id: str,
) -> dict[str, object]:
    """Call the private, owner-scoped Backend workspace runtime-reset contract."""
    token = os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN", "")
    if not token:
        raise HTTPException(status_code=503, detail="Workspace runtime reset is unavailable")
    headers = {
        "Authorization": f"Bearer {token}",
        "x-byq-owner-principal": principal.subject,
        "x-byq-workspace-id": workspace_id,
    }
    try:
        response = httpx.request(
            method,
            f"{BACKEND_URL}{path}",
            json=payload,
            headers=headers,
            timeout=8.0,
        )
        response.raise_for_status()
        body = response.json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if 400 <= status < 500:
            raise HTTPException(status_code=status, detail="Workspace runtime reset was rejected") from exc
        raise HTTPException(status_code=503, detail="Workspace runtime reset is unavailable") from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Workspace runtime reset is unavailable") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=502, detail="Backend workspace reset receipt is invalid")
    return body


def _workspace_reset_identifier(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 256 and value.strip() == value
            and re.fullmatch(r"[A-Za-z0-9_-]+", value) is not None)


def _validate_workspace_runtime_reset_begin(
    body: object, *, workspace_id: str,
) -> tuple[str, list[dict[str, str]]]:
    if (not isinstance(body, dict)
            or set(body) != {"schema_version", "workspace_id", "reset_id", "sessions"}
            or body.get("schema_version") != WORKSPACE_RUNTIME_RESET_BEGIN_SCHEMA
            or body.get("workspace_id") != workspace_id
            or not isinstance(body.get("reset_id"), str)
            or re.fullmatch(r"[0-9a-f]{32}", body["reset_id"]) is None
            or not isinstance(body.get("sessions"), list)
            or len(body["sessions"]) > 1000):
        raise HTTPException(status_code=502, detail="Backend workspace reset receipt is invalid")

    sessions: list[dict[str, str]] = []
    conversation_ids: list[str] = []
    seen_session_ids: set[str] = set()
    seen_trace_ids: set[str] = set()
    for row in body["sessions"]:
        if (not isinstance(row, dict)
                or set(row) != {"conversation_id", "session_id", "trace_id"}
                or any(not _workspace_reset_identifier(row.get(key))
                       for key in ("conversation_id", "session_id", "trace_id"))):
            raise HTTPException(status_code=502, detail="Backend workspace reset receipt is invalid")
        conversation_id = row["conversation_id"]
        session_id = row["session_id"]
        trace_id = row["trace_id"]
        try:
            # Session IDs become local trace and delivery filenames below.
            trace_store._path(session_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=502, detail="Backend workspace reset receipt is invalid") from None
        if (conversation_id in conversation_ids or session_id in seen_session_ids
                or trace_id in seen_trace_ids):
            raise HTTPException(status_code=502, detail="Backend workspace reset receipt is invalid")
        conversation_ids.append(conversation_id)
        seen_session_ids.add(session_id)
        seen_trace_ids.add(trace_id)
        sessions.append({"conversation_id": conversation_id, "session_id": session_id, "trace_id": trace_id})
    if conversation_ids != sorted(conversation_ids):
        raise HTTPException(status_code=502, detail="Backend workspace reset receipt is invalid")
    return body["reset_id"], sessions


def _validate_workspace_runtime_reset_finalize(
    body: object, *, workspace_id: str, reset_id: str, expected_conversation_ids: list[str],
) -> None:
    if (not isinstance(body, dict)
            or set(body) != {"schema_version", "workspace_id", "reset_id", "status", "archived_conversation_ids"}
            or body.get("schema_version") != WORKSPACE_RUNTIME_RESET_FINALIZE_SCHEMA
            or body.get("workspace_id") != workspace_id
            or body.get("reset_id") != reset_id
            or body.get("status") != "finalized"
            or body.get("archived_conversation_ids") != expected_conversation_ids):
        raise HTTPException(status_code=502, detail="Backend workspace reset receipt is invalid")


def _validate_workspace_reset_receipt(
    body: object, *, workspace_id: str, allow_blocked: bool = False,
) -> dict[str, object]:
    if (allow_blocked and isinstance(body, dict) and set(body) == {"status", "workspace_id", "reason"}
            and body.get("status") == "blocked" and body.get("workspace_id") == workspace_id
            and isinstance(body.get("reason"), str) and body["reason"]):
        return body
    if (not isinstance(body, dict) or set(body) != {
        "status", "workspace_id", "deleted", "already_empty", "archive",
    } or body.get("status") != "reset" or body.get("workspace_id") != workspace_id
            or type(body.get("already_empty")) is not bool or not isinstance(body.get("deleted"), dict)
            or any(not isinstance(table, str) or type(count) is not int or count < 0
                   for table, count in body["deleted"].items())):
        raise HTTPException(status_code=502, detail="Backend workspace reset receipt is invalid")
    archive = body.get('archive')
    if (not isinstance(archive,dict) or set(archive)!={'reset_id','created_at','expires_at','retention_days','row_count','payload_sha256'}
        or not isinstance(archive.get('reset_id'),str) or re.fullmatch(r'[0-9a-f]{32}',archive['reset_id']) is None
        or archive.get('retention_days')!=7
        or type(archive.get('row_count')) is not int or archive['row_count']!=sum(body['deleted'].values())
        or not isinstance(archive.get('payload_sha256'),str)
        or re.fullmatch(r'[0-9a-f]{64}',archive['payload_sha256']) is None):
        raise HTTPException(status_code=502,detail='Backend workspace reset archive receipt is invalid')
    try:
        created=datetime.fromisoformat(archive['created_at']); expires=datetime.fromisoformat(archive['expires_at'])
        if created.tzinfo is None or expires.tzinfo is None or expires-created!=timedelta(days=7): raise ValueError()
    except (ValueError,TypeError,KeyError):
        raise HTTPException(status_code=502,detail='Backend workspace reset archive expiry is invalid') from None
    return body


def _validate_workspace_reset_begin(
    body: object, *, workspace_id: str,
) -> tuple[str | None, list[dict[str, str]], dict[str, object] | None]:
    if (not isinstance(body, dict) or body.get("schema_version") != WORKSPACE_RESET_BEGIN_SCHEMA
            or body.get("workspace_id") != workspace_id):
        raise HTTPException(status_code=502, detail="Backend workspace reset receipt is invalid")
    if body.get("status") == "completed" and set(body) == {
        "schema_version", "workspace_id", "status", "receipt",
    }:
        return None, [], _validate_workspace_reset_receipt(body["receipt"], workspace_id=workspace_id,
                                                          allow_blocked=True)
    if body.get("status") != "pending" or set(body) != {
        "schema_version", "workspace_id", "reset_id", "status", "sessions",
    }:
        raise HTTPException(status_code=502, detail="Backend workspace reset receipt is invalid")
    runtime_shape = {
        "schema_version": WORKSPACE_RUNTIME_RESET_BEGIN_SCHEMA,
        "workspace_id": workspace_id,
        "reset_id": body["reset_id"],
        "sessions": body["sessions"],
    }
    reset_id, sessions = _validate_workspace_runtime_reset_begin(runtime_shape, workspace_id=workspace_id)
    return reset_id, sessions, None


def _validate_workspace_reset_finalize(
    body: object, *, workspace_id: str, reset_id: str,
) -> dict[str, object]:
    if (not isinstance(body, dict) or body.get("schema_version") != WORKSPACE_RESET_FINALIZE_SCHEMA
            or body.get("workspace_id") != workspace_id or body.get("reset_id") != reset_id):
        raise HTTPException(status_code=502, detail="Backend workspace reset receipt is invalid")
    receipt = _validate_workspace_reset_receipt(
        {key: value for key, value in body.items() if key not in {"schema_version", "reset_id"}},
        workspace_id=workspace_id, allow_blocked=True,
    )
    if receipt['status']=='reset' and receipt['archive']['reset_id']!=reset_id:
        raise HTTPException(status_code=502,detail='Backend workspace reset archive identity is invalid')
    return receipt


def _workspace_runtime_reset_adapter_session(session_id: str, trace_id: str) -> None:
    """Cancel a live prompt, then release the exact Backend-fenced Adapter session."""
    try:
        cancelled = _adapter_post(
            f"/internal/runtime/sessions/{session_id}/cancel?mode=hard", timeout=5.0,
        )
    except HTTPException as exc:
        if exc.status_code == 404:
            # Backend begin already fenced the workspace; an absent ephemeral
            # Adapter record cannot still have an active prompt.
            pass
        elif (exc.status_code == 409
              and getattr(exc, "adapter_conflict_detail", None) == f"session {session_id} has no active prompt"):
            pass
        else:
            raise
    else:
        if (cancelled.get("session_id") != session_id or cancelled.get("trace_id") != trace_id
                or cancelled.get("active_prompt") is not False or cancelled.get("status") != "interrupted"):
            raise HTTPException(status_code=503, detail="Runtime session cancellation is unconfirmed")

    try:
        released = _adapter_post(f"/internal/runtime/sessions/{session_id}/release", timeout=5.0)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
    else:
        if (released.get("session_id") != session_id or released.get("trace_id") != trace_id
                or released.get("active_prompt") is not False or released.get("status") != "closed"):
            raise HTTPException(status_code=503, detail="Runtime session release is unconfirmed")


def _delete_workspace_runtime_sidecars(session_id: str) -> None:
    """Delete only files keyed by the exact, Backend-fenced runtime session."""
    import fcntl
    from pathlib import Path

    trace_store.delete(session_id)
    paths: list[tuple[Path, Path]] = []
    for delivery in (answer_delivery, domain_call_delivery):
        sidecar = Path(delivery.root) / f"{session_id}.{delivery.suffix}.json"
        paths.append((sidecar, sidecar.with_suffix(".lock")))
    continuation_root = Path(task_continuation_delivery.root)
    continuation = continuation_root / f"{session_id}.continuation.json"
    paths.append((continuation, continuation_root / f"{session_id}.continuation.lock"))
    paths.append((continuation.with_suffix(".receipt-backoff.json"), continuation_root / f"{session_id}.continuation.lock"))
    paths.append((continuation_root / f"{session_id}.continuation-cancel.json",
                  continuation_root / f"{session_id}.continuation.lock"))

    for sidecar, lock_path in paths:
        if not sidecar.exists():
            continue
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                sidecar.unlink(missing_ok=True)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def _reset_workspace_runtime_sessions(
    sessions: list[dict[str, str]], principal: Principal, workspace_id: str,
) -> None:
    for item in sessions:
        live = product_sessions.find_owned(item["conversation_id"], principal)
        if live is not None and (
                live.workspace_id != workspace_id or live.session_id != item["session_id"]
                or live.trace_id != item["trace_id"]):
            raise HTTPException(status_code=502, detail="Gateway session binding does not match Backend reset receipt")
        _workspace_runtime_reset_adapter_session(item["session_id"], item["trace_id"])
        # Both registry eviction and local projection cleanup happen only after
        # the Adapter confirms release (or confirms the already-fenced session is absent).
        product_sessions.remove_owned(item["conversation_id"], principal)
        _delete_workspace_runtime_sidecars(item["session_id"])


def _validate_runtime_authority_receipt(body: object, boot_id: str) -> int:
    if not isinstance(body, dict) or set(body) != {"receipt"}:
        raise RuntimeError("Backend runtime authority receipt is invalid")
    receipt = body["receipt"]
    if (not isinstance(receipt, dict)
            or set(receipt) != {"schema_version", "boot_id", "authority_epoch", "revoked_root_count",
                               "revoked_agent_run_count", "status"}
            or receipt.get("schema_version") != RUNTIME_AUTHORITY_RECEIPT_SCHEMA
            or receipt.get("boot_id") != boot_id or receipt.get("status") != "current"
            or type(receipt.get("authority_epoch")) is not int or receipt["authority_epoch"] < 1
            or type(receipt.get("revoked_root_count")) is not int or receipt["revoked_root_count"] < 0
            or type(receipt.get("revoked_agent_run_count")) is not int
            or receipt["revoked_agent_run_count"] < 0):
        raise RuntimeError("Backend runtime authority receipt is invalid")
    return receipt["authority_epoch"]


def _validate_runtime_authority_current(body: object, boot_id: str, authority_epoch: int) -> None:
    if (not isinstance(body, dict)
            or set(body) != {"schema_version", "boot_id", "authority_epoch", "status"}
            or body.get("schema_version") != RUNTIME_AUTHORITY_CURRENT_SCHEMA
            or body.get("boot_id") != boot_id or body.get("authority_epoch") != authority_epoch
            or body.get("status") != "current"):
        raise RuntimeError("Backend runtime authority does not match the Adapter boot")


def _sync_runtime_authority() -> dict[str, object]:
    """Fence the Adapter process boot in Backend before Agent mutations are admitted."""
    with _runtime_authority_sync_lock:
        try:
            adapter = _adapter_authority()
            boot_id = adapter["boot_id"]
            previous = _runtime_authority_snapshot()
            if previous.get("ready") is True and previous.get("boot_id") == boot_id:
                current = _backend_runtime_authority_request("GET", "/internal/runtime-authority/current")
                _validate_runtime_authority_current(
                    current, boot_id, previous["authority_epoch"],
                )
                return {"boot_id": boot_id, "authority_epoch": previous["authority_epoch"]}
            response = _backend_runtime_authority_request("POST", "/internal/runtime-authority/boot", {
                "schema_version": RUNTIME_AUTHORITY_BOOT_SCHEMA,
                "boot_id": boot_id,
            })
            authority_epoch = _validate_runtime_authority_receipt(response, boot_id)
            current = _backend_runtime_authority_request("GET", "/internal/runtime-authority/current")
            _validate_runtime_authority_current(current, boot_id, authority_epoch)
        except Exception:
            _set_runtime_authority_state(ready=False)
            raise
        _set_runtime_authority_state(ready=True, boot_id=boot_id, authority_epoch=authority_epoch)
        return {"boot_id": boot_id, "authority_epoch": authority_epoch}


def _require_session_runtime_authority(session: ProductSession) -> str:
    snapshot = _runtime_authority_snapshot()
    if (snapshot.get("ready") is not True or not _valid_runtime_boot_id(session.boot_id)
            or session.boot_id != snapshot.get("boot_id")):
        raise HTTPException(status_code=503, detail="Agent session authority is not current")
    return session.boot_id


def _continuation_adapter_get(path: str, params=None) -> dict:
    response = httpx.get(f'{RUNTIME_ADAPTER_URL}{path}', params=params, timeout=5.0)
    response.raise_for_status()
    value = response.json()
    if not isinstance(value, dict):
        raise ValueError('invalid continuation adapter receipt')
    return value


def _adapter_containment(runtime_session_id: str) -> dict | None:
    """Adapter process loss has no durable containment evidence to fetch."""

    return None


def _session_containment_projection(
    request: Request,
    *,
    conversation_id: str,
    runtime_session_id: str,
    trace_id: str,
    principal_subject: str,
    workspace_id: str,
    conversation: object,
    events: object,
    fetch_adapter: bool = True,
) -> dict:
    """Read-only containment projection with independently verified authority.

    No prompt is submitted and no attempt is created. When the authority cannot
    be verified the projection pauses and, unless ``fetch_adapter`` is set, does
    not even read the adapter.
    """

    authority = _recovery_authority(
        request, principal_subject=principal_subject, workspace_id=workspace_id,
        conversation=conversation)
    preservation = preservation_projection(
        conversation_known=isinstance(conversation, dict) and bool(conversation.get("conversation_id")),
        trace_known=isinstance(events, list), authority=authority)
    return project_containment(
        events, session_id=runtime_session_id, trace_id=trace_id,
        conversation_id=conversation_id,
        adapter_containment=_adapter_containment(runtime_session_id) if fetch_adapter else None,
        authority=authority, preservation=preservation,
    )


def _recovery_authority(
    request: Request, *, principal_subject: str, workspace_id: str, conversation: object,
) -> dict:
    """Verify recovery authority from existing authoritative components.

    Each item is tri-state: ``True`` verified, ``False`` authoritatively denied,
    ``None`` unknown/unavailable. Missing or ambiguous authority is never
    treated as allowed. No new authority is introduced: owner/workspace come from
    the owner-scoped Product catalog and the durable Backend auth session.
    """

    result: dict[str, object] = {
        "owner_matches": None, "workspace_matches": None,
        "authorization_current": None, "budget_available": None,
        "source": "unavailable",
    }
    owner = conversation.get("owner_principal") if isinstance(conversation, dict) else None
    if isinstance(owner, str):
        result["owner_matches"] = owner == principal_subject
    if "byq_session" in request.cookies:
        try:
            user = resolve_user(request)
        except ProductAuthError:
            result["authorization_current"] = False
            result["workspace_matches"] = False
            result["source"] = "backend-auth-session"
        else:
            workspace = user.get("_workspace")
            current_workspace = workspace.get("workspace_id") if isinstance(workspace, dict) else None
            result["authorization_current"] = user.get("status") == "active"
            result["workspace_matches"] = (
                isinstance(current_workspace, str) and current_workspace == workspace_id)
            result["source"] = "backend-auth-session"
    # An arbitrary unanswered turn has no authoritative task/budget binding, so
    # budget availability is unknown and must never be defaulted to allowed.
    result["budget_available"] = None
    return result


def _consume_task_continuation(context):
    try:
        require_runtime_authority()
    except HTTPException:
        return True
    with chat_admission():
        return _consume_admitted_task_continuation(context, allow_legacy=True)


def _consume_default_task_continuation(context, *, allow_dispatch=True):
    """Process only default v3 task-ready intents, including receipt-only recovery."""
    try:
        require_runtime_authority()
    except HTTPException:
        return
    with chat_admission():
        _consume_admitted_task_continuation(
            context, allow_legacy=False, allow_dispatch=allow_dispatch)


def _attach_continuation_observer(context):
    principal = Principal(subject=context['owner'])
    try:
        return product_sessions.get_owned(context['conversation_id'], principal)
    except HTTPException:
        pass
    # Observe an existing original Runtime after a Gateway restart. Do not
    # create a replacement process merely to reconcile an uncertain receipt.
    state = _continuation_adapter_get(
        f"/internal/runtime/sessions/{context['session_id']}/continuation-qualification")
    if state.get('reason') == 'session_missing':
        return None
    product_sessions.remove_owned(context['conversation_id'], principal)
    return _restore_product_session(context['conversation_id'], principal, context['workspace_id'])


def _has_v3_continuation_intent(intent: object) -> bool:
    if not isinstance(intent, dict):
        return False
    if intent.get('reservation_schema_version') == RESERVATION_SCHEMA_VERSION_V3:
        return True
    reservation = intent.get('reservation')
    receipt = intent.get('receipt')
    if isinstance(reservation, dict) and reservation.get('schema_version') == RESERVATION_SCHEMA_VERSION_V3:
        return True
    return (isinstance(receipt, dict)
        and isinstance(receipt.get('reservation'), dict)
        and receipt['reservation'].get('schema_version') == RESERVATION_SCHEMA_VERSION_V3)


def _validate_v3_continuation_intent(intent: object, context: dict) -> tuple[dict, dict, str, str]:
    if not isinstance(intent, dict) or intent.get('status') not in {'intent', 'waiting'}:
        raise ValueError('invalid v3 continuation intent status')
    if (intent.get('conversation_id'), intent.get('session_id'), intent.get('trace_id')) != (
            context['conversation_id'], context['session_id'], context['trace_id']):
        raise ValueError('v3 continuation original session identity mismatch')
    task_id = intent.get('task_id')
    if not isinstance(task_id, str) or re.fullmatch(r'task_[0-9a-f]{32}', task_id) is None:
        raise ValueError('v3 continuation task identity is invalid')
    receipt, carrier = intent.get('receipt'), intent.get('reservation')
    if not isinstance(receipt, dict):
        raise ValueError('v3 continuation receipt is missing')
    carrier = validate_reservation_v3(carrier)
    if (carrier.get('owner_principal'), carrier.get('workspace_id'), carrier.get('conversation_id'),
            carrier.get('task_id')) != (
            context['owner'], context['workspace_id'], context['conversation_id'], task_id):
        raise ValueError('v3 continuation carrier identity mismatch')
    reservation_id = receipt.get('reservation_id')
    if not isinstance(reservation_id, str) or re.fullmatch(r'continuation_[0-9a-f]{32}', reservation_id) is None:
        raise ValueError('v3 continuation receipt reservation identity is invalid')
    if (receipt.get('schema_version') != 'task-continuation-ledger-entry.v1'
            or receipt.get('reservation') != carrier
            or receipt.get('event_key') != carrier.get('event_key')
            or receipt.get('signal_job_id') != carrier.get('signal_job_id')):
        raise ValueError('v3 continuation ledger receipt does not match its carrier')
    event_match = re.fullmatch(r'task-ready-event:([0-9a-f]{64})', carrier['idempotency_key'])
    if event_match is None:
        raise ValueError('v3 continuation event digest is invalid')
    event_digest = event_match.group(1)
    if (carrier.get('event_key') != 'ready-v1:' + event_digest
            or receipt.get('event_key') != 'ready-v1:' + event_digest
            or reservation_id != 'continuation_' + event_digest[:32]):
        raise ValueError('v3 continuation event and reservation identities conflict')
    status = receipt.get('status')
    if status not in {'reserved', 'outcome_unknown', 'accepted', 'settled', 'rejected', 'cancelled'}:
        raise ValueError('v3 continuation ledger status is invalid')
    instruction = intent.get('instruction')
    if not isinstance(instruction, str) or not instruction.strip() or len(instruction) > 32768:
        raise ValueError('v3 continuation instruction is invalid')
    return receipt, carrier, reservation_id, instruction


def _v3_backend_receipt(backend, task: str, reservation_id: str, idempotency_key: str,
        status: str, *, runtime_boot_id: str | None = None, **fields):
    payload = {
        'reservation_id': reservation_id,
        'idempotency_key': idempotency_key,
        'status': status,
        **fields,
    }
    return backend('receipt', payload, task=task, runtime_boot_id=runtime_boot_id)


def _ensure_v3_cancel_marker(context: dict, reservation_id: str) -> str:
    """Persist one exact Backend stop intent without replacing another cancel."""
    pending = task_continuation_delivery.pending_cancel(context)
    if pending is None:
        task_continuation_delivery.request_cancel(context, reservation_id, 'soft')
        mode = 'soft'
    else:
        if pending[0] != reservation_id:
            raise ValueError('another exact continuation cancellation is pending')
        mode = pending[1]
    session = product_sessions.find_owned(
        context['conversation_id'], Principal(subject=context['owner']),
    )
    if session is not None:
        _validate_v3_product_session(session, context)
        if session.continuation_reservation != reservation_id:
            if not product_sessions.hold_v3_continuation(session, reservation_id):
                raise ValueError('Backend cancellation conflicts with the current session hold')
        is_v3, held_id = product_sessions.begin_v3_cancel(session)
        if not is_v3 or held_id != reservation_id:
            raise ValueError('Backend cancellation no longer matches the held reservation')
    return mode


def _consume_v3_task_continuation(
    context: dict, intent: dict, *, backend, allow_dispatch: bool = True,
) -> None:
    """Consume or reconcile one exact default task-ready reservation."""
    if intent.get('status') == 'eligible':
        if (intent.get('reservation_schema_version') != RESERVATION_SCHEMA_VERSION_V3
                or (intent.get('conversation_id'), intent.get('session_id'), intent.get('trace_id')) != (
                    context['conversation_id'], context['session_id'], context['trace_id'])
                or not isinstance(intent.get('task_id'), str)
                or re.fullmatch(r'task_[0-9a-f]{32}', intent['task_id']) is None
                or not isinstance(intent.get('signal_job_id'), str)
                or re.fullmatch(r'signaljob_[0-9a-f]{32}', intent['signal_job_id']) is None):
            raise ValueError('v3 continuation candidate identity is invalid')
        if not allow_dispatch:
            return
        session = _attach_continuation_observer(context)
        if session is None:
            return
        _validate_v3_product_session(session, context)
        boot_id = _require_session_runtime_authority(session)
        qualification = _continuation_adapter_get(
            f'/internal/runtime/sessions/{session.session_id}/continuation-qualification')
        if qualification.get('task_ready_qualified') is not True:
            return
        intent = backend('claim', {
            'reservation_schema_version': RESERVATION_SCHEMA_VERSION_V3,
            'signal_job_id': intent['signal_job_id'],
        }, runtime_boot_id=boot_id)
    else:
        boot_id = None
        session = None

    if not _has_v3_continuation_intent(intent):
        raise ValueError('v3 continuation response lost its version discriminator')
    receipt, carrier, reservation_id, instruction = _validate_v3_continuation_intent(intent, context)
    cancellation_pending = (receipt.get('cancel_requested_at') is not None
        and receipt.get('status') in {'reserved', 'outcome_unknown', 'accepted'})
    if cancellation_pending:
        _ensure_v3_cancel_marker(context, reservation_id)
    task_id = intent['task_id']
    if session is None:
        session = _attach_continuation_observer(context)
    if session is not None:
        _validate_v3_product_session(session, context)
        boot_id = _require_session_runtime_authority(session)
        if not product_sessions.hold_v3_continuation(session, reservation_id):
            return

    if (session is not None and receipt.get('status') == 'cancelled'
            and type(receipt.get('dispatch_attempts')) is int
            and receipt.get('dispatch_attempts') == 0
            and _v3_never_dispatched_cancel_proof(context, reservation_id) == 'cancelled'):
        if task_continuation_delivery.pending_cancel(context) is None:
            product_sessions.finish_continuation(session, reservation_id)
            generation = product_sessions.idle_release_generation(session)
            if generation is not None:
                _schedule_idle_release(session, generation)
        return

    def mark(status, **fields):
        return _v3_backend_receipt(backend, task_id, reservation_id, carrier['idempotency_key'],
            status, runtime_boot_id=boot_id, **fields)

    # Runtime's exact durable receipt is authoritative about whether this key
    # was accepted or settled. A missing budget record is outcome_unknown and
    # intentionally has no event idempotency key to echo.
    adapter_receipt = _continuation_adapter_get(
        f'/internal/runtime/sessions/{context["session_id"]}/continuation-receipt/{reservation_id}')
    adapter_status = adapter_receipt.get('status')
    if adapter_receipt.get('reservation_id') != reservation_id:
        raise ValueError('v3 Adapter receipt reservation identity mismatch')
    if (adapter_status == 'outcome_unknown'
            and set(adapter_receipt) == {'reservation_id', 'status'}):
        # This is the Adapter's explicit missing-record shape. It proves
        # neither absence of a prior process write nor settlement.
        if session is None:
            return
        identity_content = json.dumps(
            {'content': instruction, 'reservation': carrier}, sort_keys=True, separators=(',', ':'))
        reconciled = _continuation_adapter_get(
            f'/internal/runtime/sessions/{session.session_id}/prompts/reconcile',
            params={
                'idempotency_key': reservation_id,
                'content_sha256': hashlib.sha256(identity_content.encode()).hexdigest(),
            })
        if reconciled.get('state') == 'accepted':
            run_id = reconciled.get('run_id')
            if not _valid_prompt_run_id(run_id):
                raise ValueError('v3 reconciled prompt run identity is invalid')
            mark('accepted', run_id=run_id)
            return
        if reconciled.get('state') != 'outcome_unknown':
            return
        if receipt.get('status') == 'settled':
            # The Adapter no longer has a per-reservation receipt, but the
            # Backend has an immutable, fully settled ledger entry. That is
            # sufficient to retire this exact Gateway retention lease; it is
            # never permission to replay the old prompt.
            if reconciled != {
                    'schema_version': 'prompt-receipt.v1', 'state': 'outcome_unknown'}:
                return
            _validate_v3_backend_settled_receipt(receipt, carrier, reservation_id)
            if receipt.get('cancel_requested_at') is not None:
                return
            if product_sessions.finish_v3_settled_missing_runtime(session, reservation_id):
                generation = product_sessions.idle_release_generation(session)
                if generation is not None:
                    _schedule_idle_release(session, generation)
            return
        if (not allow_dispatch or cancellation_pending
                or receipt.get('status') != 'reserved' or intent.get('may_dispatch') is not True):
            return
        qualification = _continuation_adapter_get(
            f'/internal/runtime/sessions/{session.session_id}/continuation-qualification')
        if qualification.get('task_ready_qualified') is not True:
            return
        if (session is not None
                and product_sessions.v3_cancel_blocks_dispatch(session, reservation_id)):
            return
        payload = {
            'content': instruction,
            'require_model_key': True,
            'idempotency_key': reservation_id,
            'continuation_budget': carrier,
            **_runtime_conversation_payload(session),
        }
        dispatch = backend('dispatch', {'reservation_id': reservation_id}, task=task_id,
            runtime_boot_id=boot_id)
        if dispatch.get('dispatch') is not True or session is None:
            return
        require_runtime_authority()
        _require_session_runtime_authority(session)
        try:
            accepted = _adapter_post(
                f'/internal/runtime/sessions/{session.session_id}/prompt', payload=payload, timeout=5.0)
        except Exception:
            # Backend already recorded the one-shot uncertainty before the
            # process boundary. Never retry or clear the exact Gateway lease.
            return
        if accepted.get('accepted') is not True or not _valid_prompt_run_id(accepted.get('run_id')):
            return
        mark('accepted', run_id=accepted['run_id'])
        return

    if adapter_status not in {'outcome_unknown', 'accepted', 'settled'}:
        raise ValueError('v3 Adapter receipt status is invalid')
    if adapter_status in {'accepted', 'settled'}:
        if adapter_receipt.get('idempotency_key') != carrier['idempotency_key']:
            raise ValueError('v3 Adapter receipt event identity mismatch')
        run_id = adapter_receipt.get('run_id')
        if not _valid_prompt_run_id(run_id):
            raise ValueError('v3 Adapter receipt run identity is invalid')
        if receipt.get('status') in {'cancelled', 'rejected'}:
            raise ValueError('terminal Backend v3 cancellation conflicts with Adapter acceptance')
        if receipt.get('status') not in {'accepted', 'settled'} or receipt.get('run_id') != run_id:
            marked = mark('accepted', run_id=run_id)
            if (not isinstance(marked, dict) or marked.get('reservation_id') != reservation_id
                    or marked.get('idempotency_key') != carrier['idempotency_key']
                    or marked.get('status') not in {'accepted', 'settled'}
                    or marked.get('run_id') != run_id):
                raise ValueError('Backend v3 acceptance receipt was not confirmed')
            receipt = marked
    elif ('idempotency_key' in adapter_receipt
            and adapter_receipt.get('idempotency_key') != carrier['idempotency_key']):
        raise ValueError('v3 unknown Adapter receipt event identity mismatch')
    elif (adapter_status == 'outcome_unknown' and 'idempotency_key' in adapter_receipt
            and receipt.get('status') == 'reserved'):
        # A known Runtime guard with an unresolved outcome proves the process
        # boundary may have been crossed. Persist that fact before returning;
        # it can never be converted back into dispatch permission.
        marked = mark('outcome_unknown')
        if (not isinstance(marked, dict) or marked.get('reservation_id') != reservation_id
                or marked.get('idempotency_key') != carrier['idempotency_key']
                or marked.get('status') != 'outcome_unknown'):
            raise ValueError('Backend v3 unknown receipt was not confirmed')
    if adapter_status != 'settled':
        return
    usage = adapter_receipt.get('request_usage')
    outcome = adapter_receipt.get('outcome')
    settlement_sha256 = adapter_receipt.get('settlement_sha256')
    if (not isinstance(usage, dict) or outcome not in {'completed', 'needs_attention'}
            or not isinstance(settlement_sha256, str)
            or re.fullmatch(r'[0-9a-f]{64}', settlement_sha256) is None):
        raise ValueError('v3 Adapter terminal receipt is incomplete')
    if receipt.get('status') != 'settled':
        settled = mark('settled', request_usage=usage, outcome=outcome,
            settlement_sha256=settlement_sha256)
        if (not isinstance(settled, dict) or settled.get('reservation_id') != reservation_id
                or settled.get('idempotency_key') != carrier['idempotency_key']
                or settled.get('status') != 'settled'
                or settled.get('run_id') != adapter_receipt['run_id']
                or settled.get('outcome') != outcome
                or settled.get('settlement_sha256') != settlement_sha256):
            raise ValueError('Backend v3 settlement receipt was not confirmed')
        receipt = settled
    elif (receipt.get('run_id') != adapter_receipt.get('run_id')
            or receipt.get('outcome') != outcome
            or receipt.get('settlement_sha256') != settlement_sha256):
        raise ValueError('Backend and Adapter v3 settlement receipts conflict')
    pending_cancel = task_continuation_delivery.pending_cancel(context)
    cancel_hold_pending = (pending_cancel is not None and pending_cancel[0] == reservation_id)
    if session is not None and not cancellation_pending and not cancel_hold_pending:
        product_sessions.finish_continuation(session, reservation_id)
        generation = product_sessions.idle_release_generation(session)
        if generation is not None:
            _schedule_idle_release(session, generation)


def _validate_v3_product_session(session: ProductSession, context: dict) -> None:
    if (session.conversation_id != context['conversation_id']
            or session.session_id != context['session_id']
            or session.trace_id != context['trace_id']
            or session.workspace_id != context['workspace_id']
            or session.principal.subject != context['owner']):
        raise ValueError('v3 continuation Gateway session binding changed')


def _validate_v3_backend_settled_receipt(receipt: dict, carrier: dict, reservation_id: str) -> None:
    """Validate exact durable settlement facts before releasing a missing Runtime lease."""
    if (receipt.get('reservation_id') != reservation_id
            or receipt.get('idempotency_key') != carrier.get('idempotency_key')
            or receipt.get('status') != 'settled'
            or type(receipt.get('dispatch_attempts')) is not int
            or receipt.get('dispatch_attempts') != 1
            or not _valid_prompt_run_id(receipt.get('run_id'))):
        raise ValueError('Backend settled v3 receipt identity is invalid')
    usage = validate_request_usage_v2(receipt.get('request_usage'))
    if (usage.get('execution_profile') != carrier.get('execution_profile')
            or usage.get('request_limits') != carrier.get('request_limits')):
        raise ValueError('Backend settled v3 receipt profile does not match its carrier')
    outcome = receipt.get('outcome')
    settlement_sha256 = receipt.get('settlement_sha256')
    if (outcome not in {'completed', 'needs_attention'}
            or not isinstance(settlement_sha256, str)
            or re.fullmatch(r'[0-9a-f]{64}', settlement_sha256) is None):
        raise ValueError('Backend settled v3 receipt is incomplete')
    settled_facts = {
        'reservation_id': reservation_id,
        'idempotency_key': carrier['idempotency_key'],
        'status': 'settled',
        'run_id': receipt['run_id'],
        'outcome': outcome,
        'request_usage': usage,
    }
    expected_settlement_sha256 = hashlib.sha256(json.dumps(
        settled_facts, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if settlement_sha256 != expected_settlement_sha256:
        raise ValueError('Backend settled v3 receipt digest does not match')


def _research_data_continuation_request(context, action, **fields):
    conversation = context["conversation_id"]
    if not re.fullmatch(r"conversation_[0-9a-f]{32}", conversation):
        raise ValueError("invalid research continuation conversation")
    return _backend_runtime_authority_request(
        "POST", f"/internal/research-data-continuation/{conversation}/{action}",
        payload={
            "owner_principal": context["owner"], "workspace_id": context["workspace_id"],
            "session_id": context["session_id"], "trace_id": context["trace_id"], **fields,
        },
    )


def _validated_research_data_continuation(value, context):
    if not isinstance(value, dict):
        raise ValueError("invalid research data continuation")
    scope = (
        value.get("conversation_id"), value.get("owner_principal"), value.get("workspace_id"),
        value.get("session_id"), value.get("trace_id"),
    )
    if scope != (
        context["conversation_id"], context["owner"], context["workspace_id"],
        context["session_id"], context["trace_id"],
    ):
        raise ValueError("research data continuation identity mismatch")
    continuation_id = value.get("continuation_id")
    if not isinstance(continuation_id, str) or not re.fullmatch(r"rdcontinuation_[0-9a-f]{32}", continuation_id):
        raise ValueError("invalid research continuation ID")
    if not _valid_prompt_run_id(value.get("source_root_id")):
        raise ValueError("invalid originating research root")
    if "predecessor_root_id" in value:
        previous = value["predecessor_root_id"]
        if (not isinstance(previous, str) or not re.fullmatch(r"[a-f0-9]{32}", previous)
                or previous == value["source_root_id"]):
            raise ValueError("invalid research continuation predecessor")
    return continuation_id


def _has_research_continuation_source(session: ProductSession, candidate: dict) -> bool:
    events = _runtime_events(trace_store.read(session.session_id), session.session_id, session.trace_id)
    root = candidate["source_root_id"]
    source = {
        "run_id": root, "message_id": candidate.get("source_message_id"),
        "content_sha256": candidate.get("source_message_sha256"),
    }
    bindings = [event["payload"] for event in events
                if event["kind"] == "session.prompt.accepted" and event["payload"].get("run_id") == root]
    if bindings != [source]:
        return False
    # The Backend seals each read separately. A later read still belongs to
    # the same user message, but Runtime must acknowledge the preceding read.
    previous = candidate.get("predecessor_root_id")
    if previous is None:
        return True
    terminals = [event["payload"].get("run_id") for event in events
                 if event["kind"] in {"session.result", "session.failed", "session.cancelled"}
                 and isinstance(event.get("payload"), dict)]
    return (root in terminals and terminals[-1] == previous
            and not any(event["kind"] == "session.prompt.accepted"
                        and event["payload"].get("run_id") == previous for event in events))


def _consume_research_data_continuation(context):
    offer = _research_data_continuation_request(context, "peek")
    candidate = offer.get("continuation")
    if candidate is None:
        boot = offer.get("observe_boot")
        if _valid_runtime_boot_id(boot) and boot == _runtime_authority_snapshot().get("boot_id"):
            principal = Principal(subject=context["owner"])
            try:
                current = product_sessions.get_owned(context["conversation_id"], principal)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
                # Reconnect the existing SSE collector only. Never create a
                # shell, replace a binding, submit a prompt or replay a write.
                _restore_product_session(context["conversation_id"], principal, context["workspace_id"],
                                         observe_live=(context["session_id"], context["trace_id"], boot))
            else:
                if (current.session_id, current.trace_id, current.boot_id) != (
                        context["session_id"], context["trace_id"], boot):
                    raise ValueError("research observer identity mismatch")
        return
    continuation_id = _validated_research_data_continuation(candidate, context)
    principal = Principal(subject=context["owner"])
    session = _attach_continuation_observer(context)
    if session is None or session.boot_id != _runtime_authority_snapshot().get("boot_id"):
        product_sessions.remove_owned(context["conversation_id"], principal)
        session = _restore_product_session(
            context["conversation_id"], principal, context["workspace_id"],
            force_recovery=session is not None, required_recovery_state="settled",
            ready_research=candidate,
        )
    if (session.session_id != context["session_id"] or session.trace_id != context["trace_id"]):
        raise ValueError("research continuation session identity mismatch")
    _require_session_runtime_authority(session)
    if not product_sessions.begin_research_data_dispatch(session):
        return
    try:
        _dispatch_ready_research_continuation(context, session, candidate, continuation_id)
    finally:
        product_sessions.end_research_data_dispatch(session)
        generation = product_sessions.idle_release_generation(session)
        if generation is not None:
            _schedule_idle_release(session, generation)


def _dispatch_ready_research_continuation(context, session, candidate, continuation_id):
    readiness = _continuation_adapter_get(
        f"/internal/runtime/sessions/{session.session_id}/research-data-continuation-readiness",
        params={"source_root_id": candidate.get("predecessor_root_id", candidate["source_root_id"])},
    )
    if readiness != {"ready": True} or not _has_research_continuation_source(session, candidate):
        return
    transcript = _runtime_conversation_payload(session, research_source=candidate)
    if task_continuation_delivery.pending_cancel(context) is not None:
        return
    claim = _research_data_continuation_request(
        context, "claim", continuation_id=continuation_id, boot_id=session.boot_id,
    ).get("continuation")
    if claim is None:
        return
    if (_validated_research_data_continuation(claim, context) != continuation_id
            or any(claim.get(key) != candidate.get(key) for key in (
                "source_root_id", "predecessor_root_id", "source_message_id", "source_message_sha256",
            ))):
        raise ValueError("research continuation claim identity mismatch")
    instruction = claim.get("instruction")
    if (not isinstance(instruction, str) or not instruction or len(instruction) > 4096
            or hashlib.sha256(instruction.encode("utf-8")).hexdigest() != claim.get("content_sha256")):
        raise ValueError("invalid research continuation instruction")
    try:
        _require_session_runtime_authority(session)
        body = _adapter_post(
            f"/internal/runtime/sessions/{session.session_id}/prompt",
            payload={
                "content": instruction, "require_model_key": True,
                "idempotency_key": continuation_id, "research_data_continuation_id": continuation_id,
                **transcript,
            },
            timeout=5.0,
        )
        if body.get("accepted") is not True or not _valid_prompt_run_id(body.get("run_id")):
            raise ValueError("research continuation prompt acceptance unconfirmed")
    except (HTTPException, RuntimeError, ValueError) as exc:
        # Only exact Runtime refusals before prompt acceptance may retire an
        # unbound dispatch. Everything else remains a one-shot liability.
        conflict = getattr(exc, "adapter_conflict_detail", None)
        if isinstance(exc, HTTPException) and exc.status_code == 409 and conflict in {
            "research data continuation requires the acknowledged original root",
            "workspace Agent execution slot is busy",
            "previous turn domain cleanup is not yet acknowledged",
            "previous runtime process cleanup is not complete",
        }:
            _research_data_continuation_request(
                context, "reject", continuation_id=continuation_id, boot_id=session.boot_id,
            )
            return
        identity = json.dumps({"content": instruction, "research_data_continuation_id": continuation_id},
                              sort_keys=True, separators=(",", ":"))
        try:
            original = _continuation_adapter_get(
                f"/internal/runtime/sessions/{session.session_id}/prompts/reconcile",
                params={"idempotency_key": continuation_id,
                        "content_sha256": hashlib.sha256(identity.encode()).hexdigest()},
            )
            if (original.get("schema_version") == "prompt-receipt.v1" and original.get("state") == "accepted"
                    and _valid_prompt_run_id(original.get("run_id"))):
                return
        except (httpx.HTTPError, ValueError):
            pass
        logger.warning("research data continuation dispatch requires readback: id=%s error=%s",
                       continuation_id, type(exc).__name__)


def _consume_admitted_task_continuation(context, *, allow_legacy=True, allow_dispatch=True):
    principal = Principal(subject=context['owner'])
    conversation = context['conversation_id']
    workspace = context['workspace_id']
    def backend(suffix, payload=None, task=None, runtime_boot_id=None):
        kwargs = {'payload': payload}
        if runtime_boot_id is not None:
            kwargs['runtime_boot_id'] = runtime_boot_id
        return _catalog_request('POST', f'/internal/task-continuation/{task or conversation}/{suffix}',
            principal, workspace, **kwargs)
    intent = backend('peek')
    if (intent.get('reservation_schema_version') == 'task-continuation-reservation.v3'
            or _has_v3_continuation_intent(intent)):
        _consume_v3_task_continuation(
            context, intent, backend=backend, allow_dispatch=allow_dispatch)
        if (allow_dispatch and intent.get("research_data_waiting") is True
                and isinstance(intent.get("receipt"), dict)
                and intent["receipt"].get("status") in {"settled", "rejected", "cancelled"}):
            _consume_research_data_continuation(context)
        return intent.get("background_pending") is not False
    if intent.get("status") == "waiting":
        if allow_dispatch and intent.get("research_data_waiting") is True:
            _consume_research_data_continuation(context)
        return intent.get("background_pending") is not False
    # The default ordinary Product consumer has no authority to enter any
    # historical F6 flow. Keep legacy liabilities reconcilable only through
    # the explicitly enabled legacy consumer above.
    if not allow_legacy:
        return
    if intent.get('status') == 'eligible':
        try:
            session = product_sessions.get_owned(conversation, principal)
        except HTTPException:
            product_sessions.remove_owned(conversation, principal)
            session = _restore_product_session(conversation, principal, workspace)
        if session.session_id != context['session_id']:
            raise ValueError('continuation original session identity mismatch')
        qualification = _continuation_adapter_get(
            f'/internal/runtime/sessions/{session.session_id}/continuation-qualification')
        # A lost original Runtime is unqualified. Live-only Gateway attachment
        # may observe an existing process; it never grants a replacement turn.
        if qualification.get('qualified') is not True:
            backend('block', {'reason': 'model_or_executor_unqualified'}, task=intent['task_id'])
            return
        intent = backend('claim')
    if intent.get('status') != 'intent':
        return
    if (intent.get('conversation_id'), intent.get('session_id'), intent.get('trace_id')) != (
            conversation, context['session_id'], context['trace_id']):
        raise ValueError('continuation conversation identity changed')
    reservation, receipt = intent['reservation'], intent['receipt']
    if not isinstance(reservation, dict):
        raise ValueError('invalid continuation reservation')
    identity = reservation['reservation_id']
    task = intent['task_id']
    if (receipt.get('reservation_id') != identity or reservation.get('task_id') != task
            or reservation.get('owner') != context['owner']
            or reservation.get('workspace_id') != workspace):
        raise ValueError('continuation reservation identity mismatch')
    observer = _attach_continuation_observer(context)
    if observer is not None:
        if observer.session_id != intent['session_id']:
            raise ValueError('continuation original session identity mismatch')
        _require_session_runtime_authority(observer)
    if observer is not None:
        if not product_sessions.hold_continuation(observer, identity, reservation['expires_at']):
            return
        generation = product_sessions.idle_release_generation(observer)
        if generation is not None:
            _schedule_idle_release(observer, generation)
    def mark(status, **fields):
        return backend('receipt', {'reservation_id': identity, 'status': status, **fields}, task=task)
    settled = _continuation_adapter_get(
        f"/internal/runtime/sessions/{intent['session_id']}/continuation-receipt/{identity}")
    if settled.get('reservation_id') != identity:
        raise ValueError('continuation settlement identity mismatch')
    if settled.get('status') == 'settled':
        if not _valid_prompt_run_id(settled.get('run_id')):
            raise ValueError('invalid continuation settlement run identity')
        if reservation.get('schema_version') == RESERVATION_SCHEMA_VERSION:
            usage = validate_request_usage(settled.get('request_usage'))
            validate_profile_binding(reservation.get('execution_profile'))
            validate_limits(reservation.get('request_limits'))
            if usage['execution_profile'] != reservation['execution_profile']:
                raise ValueError('continuation settlement profile mismatch')
            fields = {'request_usage': usage}
        else:
            # Historical liabilities remain reconcilable, never dispatchable.
            fields = {'charged_tokens': settled['charged_tokens']}
        mark('accepted', run_id=settled['run_id'])
        mark('settled', **fields, settlement_sha256=settled['settlement_sha256'],
            outcome=settled['outcome'])
        if observer is not None:
            product_sessions.finish_continuation(observer, identity)
            generation = product_sessions.idle_release_generation(observer)
            if generation is not None:
                _schedule_idle_release(observer, generation)
        return
    if (reservation.get('schema_version') != RESERVATION_SCHEMA_VERSION
            and settled.get('status') == 'accepted' and type(settled.get('charged_tokens')) is int
            and receipt.get('status') != 'settled' and receipt.get('run_id')):
        # Bind the Adapter's exact durable guard charge for the lost original
        # attempt before any recovery decision; an unreadable guard stays unknown.
        mark('accepted', run_id=receipt['run_id'], charged_tokens=settled['charged_tokens'])
    instruction = receipt['instruction']
    identity_content = json.dumps({'content': instruction, 'reservation': reservation}, sort_keys=True, separators=(',', ':'))
    original = _continuation_adapter_get(f"/internal/runtime/sessions/{intent['session_id']}/prompts/reconcile",
        params={'idempotency_key': identity, 'content_sha256': hashlib.sha256(identity_content.encode()).hexdigest()})
    if original.get('state') == 'accepted':
        mark('accepted', run_id=original['run_id'])
        return
    # Interrupted accepted turns stay unresolved after exact reconciliation.
    # A stale carrier from an earlier Gateway recovery path is not prompt authority.
    if reservation.get('schema_version') != RESERVATION_SCHEMA_VERSION or 'recovery_attempt' in reservation:
        return
    if receipt['status'] != 'reserved' or intent.get('may_dispatch') is not True:
        return
    validate_profile_binding(reservation.get('execution_profile'))
    validate_limits(reservation.get('request_limits'))
    try:
        session = product_sessions.get_owned(conversation, principal)
    except HTTPException:
        product_sessions.remove_owned(conversation, principal)
        session = _restore_product_session(conversation, principal, workspace)
    if session.session_id != intent['session_id']:
        raise ValueError('continuation original session identity mismatch')
    _require_session_runtime_authority(session)
    if observer is not session:
        if not product_sessions.hold_continuation(session, identity, reservation['expires_at']):
            return
        observer = session
        generation = product_sessions.idle_release_generation(observer)
        if generation is not None:
            _schedule_idle_release(observer, generation)
    payload = {'content': instruction, 'require_model_key': True, 'idempotency_key': identity,
        'continuation_budget': reservation, **_runtime_conversation_payload(session)}
    if backend('dispatch', {'reservation_id': identity}, task=task).get('dispatch') is not True:
        return
    require_runtime_authority()
    _require_session_runtime_authority(session)
    try:
        accepted = _adapter_post(f'/internal/runtime/sessions/{session.session_id}/prompt', payload=payload, timeout=5.0)
    except HTTPException as exc:
        # Original identity is checked before Runtime's admission conflicts.
        # A definite pre-accept conflict is recorded. Backend's one-shot request
        # never reopens this dispatched identity for another prompt.
        # Ambiguous transport failures remain unknown and are only reconciled.
        if exc.status_code == 409:
            detail = getattr(exc, 'adapter_conflict_detail', '')
            category = ('domain_cleanup' if detail == 'previous turn domain cleanup is not yet acknowledged'
                else 'process_cleanup' if detail == 'previous runtime process cleanup is not complete'
                else 'running' if detail == f'session {session.session_id} cannot accept a prompt in state running'
                else 'other')
            logger.warning('task continuation prompt rejected: category=%s', category)
            # Unknown categories include reused identity conflicts: a prior
            # run may already exist. Preserve liability and only reconcile.
            if category == 'other':
                return
            mark('rejected')
            if observer is not None:
                product_sessions.finish_continuation(observer, identity)
                generation = product_sessions.idle_release_generation(observer)
                if generation is not None:
                    _schedule_idle_release(observer, generation)
        return
    if accepted.get('accepted') is not True or not _valid_prompt_run_id(accepted.get('run_id')):
        return
    mark('accepted', run_id=accepted['run_id'])


def _send_agent_lifecycle(context, event, *, expected_boot_id=None):
    require_runtime_authority()
    snapshot = _runtime_authority_snapshot()
    if (expected_boot_id is not None
            and (not _valid_runtime_boot_id(expected_boot_id)
                 or snapshot.get("boot_id") != expected_boot_id)):
        raise RuntimeError("lifecycle event belongs to a superseded Adapter boot")
    if event["outcome"] == "active":
        # Active registration still uses the existing Backend business path;
        # it opens the exact root for domain-call admission. A durable old
        # event has no authority to re-open a root after its Adapter boot was
        # fenced, so require the original in-process session boot binding.
        session = product_sessions.find_owned(
            context["conversation_id"], Principal(subject=context["owner"]),
        )
        if (session is None or not _valid_runtime_boot_id(session.boot_id)
                or session.boot_id != snapshot.get("boot_id")):
            raise RuntimeError("active lifecycle event has no current Adapter boot binding")
        if session is not None and _operator_fence_for_root(session, event["root_run_id"]) is not None:
            raise HTTPException(status_code=503, detail="business root recovery is unavailable")
        reply = _catalog_request("POST", f"/internal/agent-lifecycle/{context['conversation_id']}",
            Principal(subject=context["owner"]), context["workspace_id"], payload={
                "session_id": context["session_id"], "trace_id": context["trace_id"],
                "event": event}, runtime_boot_id=session.boot_id)
        if reply != {"receipt": lifecycle_receipt(event)}:
            raise ValueError("lifecycle receipt mismatch")
        return reply

    session = product_sessions.find_owned(
        context["conversation_id"], Principal(subject=context["owner"]),
    )
    if event["outcome"] != "active":
        if session is None:
            raise HTTPException(status_code=503, detail="business root recovery is unavailable")
        operator_fence = _operator_fence_for_root(session, event["root_run_id"])
        if operator_fence is not None:
            superseded = operator_fence["superseded_terminal"]
            expected_receipt = lifecycle_receipt(event)
            if operator_fence["outcome"] == "failed":
                rows = [row for row in _runtime_root_rows(session)
                        if row["root_run_id"] == event["root_run_id"]]
                if (len(rows) != 1 or event["outcome"] != "failed"
                        or rows[0]["status"] != "failed"
                        or rows[0]["terminal_sequence"] != expected_receipt["sequence"]
                        or rows[0]["terminal_event_sha256"] != expected_receipt["event_sha256"]):
                    raise HTTPException(status_code=503, detail="business root recovery is unavailable")
                return _OPERATOR_SUPERSEDED_LIFECYCLE
            receipt_sha256 = hashlib.sha256(json.dumps(
                expected_receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if (event["outcome"] != "failed" or superseded is None
                    or superseded["root_run_id"] != event["root_run_id"]
                    or superseded["sequence"] != event["sequence"]
                    or superseded["event_sha256"] != expected_receipt["event_sha256"]
                    or superseded["receipt_sha256"] != receipt_sha256):
                raise HTTPException(status_code=503, detail="business root recovery is unavailable")
            # Keep the historical trace event untouched, but do not replay its
            # ordinary Backend close or Runtime terminal ACK after operator ACK.
            return _OPERATOR_SUPERSEDED_LIFECYCLE
    boot_id = expected_boot_id or (session.boot_id if session is not None else snapshot.get("boot_id"))
    if snapshot.get("ready") is not True or not _valid_runtime_boot_id(boot_id):
        raise RuntimeError("runtime authority is unavailable for terminal close")
    if session is not None and session.boot_id != snapshot.get("boot_id"):
        raise RuntimeError("terminal belongs to a superseded Adapter boot")

    evidence = _adapter_get(
        f"/internal/runtime/sessions/{context['session_id']}/terminal-evidence",
        params={"root_run_id": event["root_run_id"], "boot_id": boot_id},
        timeout=5.0,
    )
    receipt = evidence.get("receipt") if isinstance(evidence, dict) else None
    if (not isinstance(evidence, dict)
            or set(evidence) != {"schema_version", "session_id", "boot_id", "root_run_id", "sequence",
                                 "outcome", "receipt"}
            or evidence.get("schema_version") != RUNTIME_TERMINAL_EVIDENCE_SCHEMA
            or evidence.get("session_id") != context["session_id"]
            or evidence.get("boot_id") != boot_id
            or evidence.get("root_run_id") != event["root_run_id"]
            or evidence.get("sequence") != event["sequence"]
            or evidence.get("outcome") != event["outcome"]
            or receipt != lifecycle_receipt(event)):
        raise ValueError("Adapter terminal evidence does not match the exact lifecycle event")

    closed = _backend_runtime_authority_request(
        "POST",
        f"/internal/runtime-authority/roots/{event['root_run_id']}/close",
        {
            "schema_version": RUNTIME_ROOT_CLOSE_SCHEMA,
            "boot_id": boot_id,
            "sequence": event["sequence"],
            "outcome": event["outcome"],
            "event_sha256": receipt["event_sha256"],
        },
    )
    if closed != {"receipt": receipt}:
        raise ValueError("Backend root close receipt does not match Adapter terminal evidence")

    # The Adapter barrier is released only after Backend has confirmed the
    # exact event digest. Retry this exact receipt in place: replaying the
    # whole close after a lost ACK response may outlive Adapter's live record.
    for attempt in range(TRACE_LIFECYCLE_SEND_ATTEMPTS):
        try:
            authority = _adapter_authority()
        except RuntimeError:
            if attempt + 1 >= TRACE_LIFECYCLE_SEND_ATTEMPTS:
                raise
        else:
            if authority["boot_id"] != boot_id:
                raise RuntimeError("terminal belongs to a superseded Adapter boot")
            try:
                acknowledged = _adapter_post(
                    f"/internal/runtime/sessions/{context['session_id']}/terminal-receipt",
                    payload=closed, timeout=TRACE_TERMINAL_ACK_TIMEOUT_SECONDS)
            except HTTPException as exc:
                if exc.status_code == 409:
                    detail = getattr(exc, "adapter_conflict_detail", None)
                    reason = ({
                        "terminal receipt does not match this runtime turn": "receipt_mismatch",
                        "terminal receipt was superseded by an operator process-fence ACK": "receipt_superseded",
                        "ACP root binding changed before terminal close": "root_binding_changed",
                        "ACP terminal settlement receipt changed before close": "settlement_receipt_changed",
                        "prior ACP process exit is not confirmed": "prior_process_exit_unconfirmed",
                        "ACP root close is still in progress": "root_close_in_progress",
                        "ACP root process is unavailable for close": "root_process_unavailable",
                        "ACP generation changed before prior process exit was confirmed": "generation_changed",
                        "ACP root process exit could not be confirmed": "root_process_exit_unconfirmed",
                    }.get(detail, "unknown") if isinstance(detail, str) else "unknown")
                    try:
                        logger.warning("terminal_ack_rejected %s", json.dumps({
                            "schema_version": "byq-gateway-terminal-ack-rejected.v1",
                            "event": "terminal_ack_rejected",
                            "root_run_id": event["root_run_id"],
                            "session_id": context["session_id"],
                            "boot_id": boot_id,
                            "status": exc.status_code,
                            "reason": reason,
                        }, sort_keys=True, separators=(",", ":")))
                    except Exception:
                        # Diagnostics must never alter terminal ACK retry/raise behavior.
                        pass
                retryable = exc.status_code in {408, 429} or exc.status_code >= 500
                if not retryable or attempt + 1 >= TRACE_LIFECYCLE_SEND_ATTEMPTS:
                    raise
            except httpx.HTTPError:
                if attempt + 1 >= TRACE_LIFECYCLE_SEND_ATTEMPTS:
                    raise
            else:
                if acknowledged != closed:
                    raise ValueError("runtime terminal acknowledgement mismatch")
                try:
                    logger.info("terminal_ack_observed %s", json.dumps({
                        "schema_version": "byq-gateway-terminal-ack-observed.v1",
                        "event": "terminal_ack_observed",
                        "root_run_id": event["root_run_id"],
                        "session_id": context["session_id"],
                        "boot_id": boot_id,
                        "trace_id": context["trace_id"],
                        "sequence": event["sequence"],
                        "event_sha256": receipt["event_sha256"],
                        "outcome": event["outcome"],
                    }, sort_keys=True, separators=(",", ":")))
                except Exception:
                    # This is an observation only; logging must not change ACK delivery.
                    pass
                return closed
        if attempt + 1 < TRACE_LIFECYCLE_SEND_ATTEMPTS:
            time.sleep(TRACE_RETRY_DELAY_SECONDS * (attempt + 1))
    raise RuntimeError("runtime terminal acknowledgement remains unconfirmed")


def _request_v3_continuation_cancel_fence(context: dict, reservation_id: str) -> dict:
    """Ask Backend to fence only the exact held v3 reservation."""
    body = _catalog_request(
        "POST",
        f"/internal/task-continuation/{context['conversation_id']}/cancel",
        Principal(subject=context['owner']),
        context['workspace_id'],
        payload={'reservation_id': reservation_id},
    )
    if (set(body) != {'reservation_id', 'cancel_requested', 'status'}
            or body.get('reservation_id') != reservation_id
            or body.get('cancel_requested') is not True
            or body.get('status') not in {
                'cancelled', 'outcome_unknown', 'accepted', 'settled', 'rejected',
            }):
        raise ValueError('Backend v3 cancellation fence was not confirmed')
    return body


def _read_exact_v3_continuation_intent(context: dict, reservation_id: str):
    intent = _catalog_request(
        'GET',
        f"/internal/task-continuation/{context['conversation_id']}/reservations/{reservation_id}",
        Principal(subject=context['owner']), context['workspace_id'])
    if not _has_v3_continuation_intent(intent):
        raise ValueError('exact Backend v3 continuation receipt is unavailable')
    receipt, carrier, exact_id, instruction = _validate_v3_continuation_intent(intent, context)
    if exact_id != reservation_id:
        raise ValueError('Backend returned a different exact v3 continuation receipt')
    return intent, receipt, carrier, instruction


def _v3_never_dispatched_cancel_proof(
    context: dict, reservation_id: str, *, allow_reserved: bool = False,
) -> str | None:
    """Use Backend's exact zero-attempt cancellation plus no Runtime contradiction."""
    _intent, receipt, carrier, instruction = _read_exact_v3_continuation_intent(
        context, reservation_id)
    backend_status = receipt.get('status')
    if (backend_status not in ({'cancelled', 'reserved'} if allow_reserved else {'cancelled'})
            or type(receipt.get('dispatch_attempts')) is not int
            or receipt.get('dispatch_attempts') != 0):
        return None
    adapter_receipt = _continuation_adapter_get(
        f"/internal/runtime/sessions/{context['session_id']}/continuation-receipt/{reservation_id}")
    if adapter_receipt != {'reservation_id': reservation_id, 'status': 'outcome_unknown'}:
        return None
    identity_content = json.dumps(
        {'content': instruction, 'reservation': carrier}, sort_keys=True, separators=(',', ':'))
    reconciled = _continuation_adapter_get(
        f"/internal/runtime/sessions/{context['session_id']}/prompts/reconcile",
        params={
            'idempotency_key': reservation_id,
            'content_sha256': hashlib.sha256(identity_content.encode()).hexdigest(),
        })
    if reconciled == {'schema_version': 'prompt-receipt.v1', 'state': 'outcome_unknown'}:
        return backend_status
    return None


class _V3CancelReceiptConflict(ValueError):
    """Backend and Runtime disagree about the held v3 execution identity."""


def _v3_cancel_target(
    context: dict, reservation_id: str, session: ProductSession, mode: str,
) -> tuple[str, str] | None:
    """Read-only bind a held reservation to its exact active or closed Runtime root."""
    _intent, receipt, carrier, instruction = _read_exact_v3_continuation_intent(
        context, reservation_id)

    adapter_receipt = _continuation_adapter_get(
        f"/internal/runtime/sessions/{context['session_id']}/continuation-receipt/{reservation_id}")
    if not isinstance(adapter_receipt, dict) or adapter_receipt.get('reservation_id') != reservation_id:
        raise ValueError('v3 Runtime cancellation receipt identity mismatch')
    backend_status = receipt.get('status')
    adapter_status = adapter_receipt.get('status')

    run_id = adapter_receipt.get('run_id')
    known_event_key = adapter_receipt.get('idempotency_key')
    runtime_settled = False
    runtime_request_usage = None
    runtime_outcome = None
    runtime_settlement_sha256 = None
    if adapter_receipt.get('status') in {'accepted', 'settled'}:
        if (known_event_key != carrier['idempotency_key'] or not _valid_prompt_run_id(run_id)):
            raise ValueError('v3 Runtime cancellation receipt does not bind the carrier')
        if adapter_receipt.get('status') == 'settled':
            request_usage = validate_request_usage_v2(adapter_receipt.get('request_usage'))
            outcome = adapter_receipt.get('outcome')
            settlement_sha256 = adapter_receipt.get('settlement_sha256')
            if (request_usage['execution_profile'] != carrier['execution_profile']
                    or request_usage['request_limits'] != carrier['request_limits']
                    or outcome not in {'completed', 'needs_attention'}
                    or not isinstance(settlement_sha256, str)
                    or re.fullmatch(r'[0-9a-f]{64}', settlement_sha256) is None):
                raise ValueError('v3 settled Runtime receipt facts are invalid')
            settled_facts = {
                'reservation_id': reservation_id,
                'idempotency_key': carrier['idempotency_key'],
                'status': 'settled',
                'run_id': run_id,
                'outcome': outcome,
                'request_usage': request_usage,
            }
            expected_settlement_sha256 = hashlib.sha256(json.dumps(
                settled_facts, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            if settlement_sha256 != expected_settlement_sha256:
                raise ValueError('v3 settled Runtime receipt digest does not match')
            runtime_settled = True
            runtime_request_usage = request_usage
            runtime_outcome = outcome
            runtime_settlement_sha256 = settlement_sha256
    elif adapter_receipt.get('status') == 'outcome_unknown':
        if known_event_key is not None and known_event_key != carrier['idempotency_key']:
            raise ValueError('v3 unknown Runtime cancellation receipt event mismatch')
        identity_content = json.dumps(
            {'content': instruction, 'reservation': carrier}, sort_keys=True, separators=(',', ':'))
        reconciled = _continuation_adapter_get(
            f"/internal/runtime/sessions/{context['session_id']}/prompts/reconcile",
            params={
                'idempotency_key': reservation_id,
                'content_sha256': hashlib.sha256(identity_content.encode()).hexdigest(),
            })
        if (not isinstance(reconciled, dict) or reconciled.get('state') != 'accepted'
                or not _valid_prompt_run_id(reconciled.get('run_id'))):
            return None
        run_id = reconciled['run_id']
    else:
        raise ValueError('v3 Runtime cancellation receipt status is invalid')

    # All accepted roots, including one recovered through prompt reconciliation,
    # pass the same Backend/Runtime ledger-state check before lifecycle data can
    # prove an active target or a closed-root substitute.
    if backend_status not in {'outcome_unknown', 'accepted', 'settled'}:
        raise _V3CancelReceiptConflict(
            'Backend ledger state conflicts with an accepted Runtime root')
    if backend_status in {'accepted', 'settled'}:
        backend_run_id = receipt.get('run_id')
        if (not _valid_prompt_run_id(backend_run_id) or backend_run_id != run_id):
            raise _V3CancelReceiptConflict(
                'Backend and Runtime cancellation receipts bind different roots')
    if backend_status == 'settled':
        try:
            backend_request_usage = validate_request_usage_v2(receipt.get('request_usage'))
        except (TypeError, ValueError) as exc:
            raise _V3CancelReceiptConflict(
                'Backend settled receipt has invalid typed usage') from exc
        if (adapter_status != 'settled' or not runtime_settled
                or backend_request_usage != runtime_request_usage
                or receipt.get('outcome') != runtime_outcome
                or receipt.get('settlement_sha256') != runtime_settlement_sha256):
            raise _V3CancelReceiptConflict(
                'Backend and Runtime settled receipt facts do not match')

    events = _runtime_events(trace_store.read(context['session_id']),
        context['session_id'], context['trace_id'])
    starts = []
    terminals = []
    for event in events:
        if event.get('kind') not in {'session.started', 'session.result', 'session.failed',
                'session.cancelled', 'session.closed'}:
            continue
        lifecycle = project_lifecycle_event(event, context['session_id'], context['trace_id'])
        if lifecycle is None or lifecycle['root_run_id'] != run_id:
            continue
        (starts if lifecycle['outcome'] == 'active' else terminals).append((event, lifecycle))
    if len(starts) != 1:
        return None

    roots = _runtime_root_rows(session)
    matches = [row for row in roots if row.get('root_run_id') == run_id]
    if len(matches) != 1:
        return None
    root = matches[0]
    if (root.get('status') == 'active' and root.get('authority_status') == 'active'
            and root.get('terminal_sequence') is None and root.get('terminal_event_sha256') is None
            and not terminals):
        active = [row for row in roots if row.get('status') == 'active'
            and row.get('authority_status') == 'active']
        if len(active) == 1:
            return 'active', run_id
        return None
    if (backend_status == 'settled'
            and root.get('status') in {'completed', 'failed', 'cancelled', 'interrupted'}
            and root.get('authority_status') == 'closed' and len(terminals) == 1
            and runtime_settled):
        terminal_event, lifecycle = terminals[0]
        if (terminal_event.get('kind') == 'session.cancelled'
                and (not isinstance(terminal_event.get('payload'), dict)
                     or terminal_event['payload'].get('mode') != mode)):
            return None
        proof = lifecycle_receipt(lifecycle)
        if (proof['sequence'] == root.get('terminal_sequence')
                and proof['event_sha256'] == root.get('terminal_event_sha256')):
            return 'closed', run_id
    if len(terminals) == 1:
        terminal_event, lifecycle = terminals[0]
        if (terminal_event.get('kind') == 'session.cancelled'
                and (not isinstance(terminal_event.get('payload'), dict)
                     or terminal_event['payload'].get('mode') != mode)):
            return None
        proof = lifecycle_receipt(lifecycle)
        pending_close = (root.get('status') == 'active'
            and root.get('authority_status') == 'active'
            and root.get('terminal_sequence') is None
            and root.get('terminal_event_sha256') is None)
        recorded_terminal = (root.get('status') == lifecycle['outcome']
            and root.get('authority_status') in {'active', 'authority_revoked_unconfirmed', 'closed'}
            and proof['sequence'] == root.get('terminal_sequence')
            and proof['event_sha256'] == root.get('terminal_event_sha256'))
        if pending_close or recorded_terminal:
            # A precise terminal event may be ready for the existing lifecycle
            # close/ACK path before task-ready settlement can be produced.
            return 'terminal', run_id
    return None


def _ack_v3_cancel_terminal(context: dict, session: ProductSession, run_id: str, mode: str) -> bool:
    """Close and ACK one exact terminal event; control-cancel ACK is insufficient."""
    events = _runtime_events(trace_store.read(context['session_id']),
        context['session_id'], context['trace_id'])
    starts = []
    terminals = []
    for event in events:
        if event.get('kind') not in {'session.started', 'session.result', 'session.failed',
                'session.cancelled', 'session.closed'}:
            continue
        lifecycle = project_lifecycle_event(event, context['session_id'], context['trace_id'])
        if lifecycle is None or lifecycle['root_run_id'] != run_id:
            continue
        (starts if lifecycle['outcome'] == 'active' else terminals).append((event, lifecycle))
    if len(starts) != 1 or len(terminals) != 1:
        return False
    terminal_event, lifecycle = terminals[0]
    if (terminal_event.get('kind') == 'session.cancelled'
            and (not isinstance(terminal_event.get('payload'), dict)
                 or terminal_event['payload'].get('mode') != mode)):
        return False
    delivered = _send_agent_lifecycle(context, lifecycle, expected_boot_id=session.boot_id)
    if delivered is _OPERATOR_SUPERSEDED_LIFECYCLE:
        return False
    return True


def _request_v3_runtime_cancel(
    context: dict, run_id: str, session: ProductSession, mode: str,
) -> dict:
    if not isinstance(mode, str) or mode not in {'soft', 'hard'}:
        raise ValueError('invalid v3 cancellation mode')
    path = (f"/internal/runtime/sessions/{context['session_id']}/cancel"
        f"?mode={mode}&expected_root_run_id={run_id}")
    body = _adapter_post(path, payload=None, timeout=5.0)
    if (not isinstance(body, dict)
            or body.get('session_id') != context['session_id']
            or body.get('trace_id') != context['trace_id']
            or body.get('boot_id') != session.boot_id
            or body.get('cancelled_root_run_id') != run_id
            or not isinstance(body.get('status'), str)
            or type(body.get('active_prompt')) is not bool):
        raise ValueError('Runtime exact-root cancellation acknowledgement did not match its session')
    return body


def _retry_v3_continuation_cancel(context: dict, reservation_id: str, mode: str) -> bool:
    try:
        _ensure_v3_cancel_marker(context, reservation_id)
    except Exception as exc:
        logger.warning('v3 continuation cancel marker remains unresolved: error=%s',
            type(exc).__name__)
        return False

    session = product_sessions.find_owned(
        context['conversation_id'], Principal(subject=context['owner']),
    )
    if session is None:
        try:
            session = _attach_continuation_observer(context)
        except Exception as exc:
            logger.warning('v3 continuation original Runtime is unavailable for cancel reconciliation: error=%s',
                type(exc).__name__)
            session = None
    if session is None:
        # A missing Gateway session/process is not itself proof. Require the
        # exact zero-attempt Backend receipt and no contrary Runtime evidence.
        try:
            proof = _v3_never_dispatched_cancel_proof(
                context, reservation_id, allow_reserved=True)
            if proof == 'cancelled':
                return True
            if proof == 'reserved':
                fenced = _request_v3_continuation_cancel_fence(context, reservation_id)
                return (fenced.get('status') == 'cancelled'
                    and _v3_never_dispatched_cancel_proof(context, reservation_id) == 'cancelled')
            _intent, receipt, _carrier, _instruction = _read_exact_v3_continuation_intent(
                context, reservation_id)
            if receipt.get('status') in {'outcome_unknown', 'accepted'}:
                _request_v3_continuation_cancel_fence(context, reservation_id)
            return False
        except Exception as exc:
            logger.warning('v3 no-dispatch cancellation proof remains unresolved: error=%s',
                type(exc).__name__)
            return False

    try:
        no_start = _v3_never_dispatched_cancel_proof(
            context, reservation_id, allow_reserved=True)
    except Exception as exc:
        logger.warning('v3 no-dispatch cancellation proof remains unresolved: error=%s',
            type(exc).__name__)
        no_start = None
    if no_start in {'reserved', 'cancelled'}:
        try:
            fenced = ({'status': 'cancelled'} if no_start == 'cancelled'
                else _request_v3_continuation_cancel_fence(context, reservation_id))
            if (fenced.get('status') == 'cancelled'
                    and _v3_never_dispatched_cancel_proof(context, reservation_id) == 'cancelled'):
                if not product_sessions.record_v3_cancel_backend_status(
                        session, reservation_id, 'cancelled'):
                    raise ValueError('v3 no-dispatch proof no longer matches the held reservation')
                product_sessions.finish_continuation(session, reservation_id)
                generation = product_sessions.idle_release_generation(session)
                if generation is not None:
                    _schedule_idle_release(session, generation)
                return True
        except Exception as exc:
            logger.warning('v3 no-dispatch cancellation remains unresolved: error=%s',
                type(exc).__name__)

    try:
        _validate_v3_product_session(session, context)
        _require_session_runtime_authority(session)
        target = _v3_cancel_target(context, reservation_id, session, mode)
    except _V3CancelReceiptConflict as exc:
        logger.warning('v3 continuation receipts conflict; cancellation remains held: error=%s',
            type(exc).__name__)
        return False
    except Exception as exc:
        logger.warning('v3 continuation exact Runtime cancel target remains unconfirmed: error=%s',
            type(exc).__name__)
        return False

    backend_body = None
    try:
        backend_body = _request_v3_continuation_cancel_fence(context, reservation_id)
    except Exception as exc:
        logger.warning('v3 continuation Backend cancel fence remains unconfirmed: error=%s',
            type(exc).__name__)
    if session is not None:
        _validate_v3_product_session(session, context)
        if session.continuation_reservation != reservation_id:
            if not product_sessions.hold_v3_continuation(session, reservation_id):
                raise ValueError('pending cancellation conflicts with the current session hold')
        is_v3, held_id = product_sessions.begin_v3_cancel(session)
        if not is_v3 or held_id != reservation_id:
            raise ValueError('pending cancellation no longer matches the held reservation')
        if backend_body is not None and not product_sessions.record_v3_cancel_backend_status(
                session, reservation_id, backend_body['status']):
            raise ValueError('v3 Backend cancellation no longer matches the held reservation')

    if (backend_body is not None and backend_body.get('status') == 'cancelled'
            and _v3_never_dispatched_cancel_proof(context, reservation_id) == 'cancelled'):
        product_sessions.finish_continuation(session, reservation_id)
        generation = product_sessions.idle_release_generation(session)
        if generation is not None:
            _schedule_idle_release(session, generation)
        return True

    if target is not None and target[0] == 'active':
        try:
            # This is only a control acknowledgement. Keep the sidecar until
            # exact terminal delivery and Runtime cleanup are acknowledged.
            _request_v3_runtime_cancel(context, target[1], session, mode)
            target = _v3_cancel_target(context, reservation_id, session, mode)
        except Exception as exc:
            logger.warning('v3 continuation Runtime exact-root cancel remains unconfirmed: error=%s',
                type(exc).__name__)
            return False

    if target is not None and target[0] == 'terminal':
        try:
            # Runtime task-ready settlement waits for this exact terminal
            # lifecycle close/ACK; acknowledge it before settlement reconcile.
            if not _ack_v3_cancel_terminal(context, session, target[1], mode):
                return False
            _consume_default_task_continuation(context, allow_dispatch=False)
            target = _v3_cancel_target(context, reservation_id, session, mode)
        except Exception as exc:
            logger.warning('v3 continuation terminal settlement remains unconfirmed after ACK: error=%s',
                type(exc).__name__)
            return False

    if target is None or target[0] != 'closed':
        return False
    try:
        confirmed = _v3_cancel_target(context, reservation_id, session, mode)
    except Exception as exc:
        logger.warning('v3 continuation terminal ACK or cleanup remains unconfirmed: error=%s',
            type(exc).__name__)
        return False
    if confirmed != ('closed', target[1]):
        return False
    if not product_sessions.record_v3_cancel_runtime_ack(session, reservation_id):
        raise ValueError('v3 terminal ACK no longer matches the held reservation')
    product_sessions.finish_continuation(session, reservation_id)
    generation = product_sessions.idle_release_generation(session)
    if generation is not None:
        _schedule_idle_release(session, generation)
    return True


def _reconcile_research_receipts(context):
    result = _catalog_request('POST', f"/internal/research-receipts/{context['conversation_id']}/reconcile",
        Principal(subject=context['owner']), context['workspace_id'],
        payload={'session_id':context['session_id'],'trace_id':context['trace_id']})
    claims = result.get("training_receipts", [])
    failure = None
    for claim in claims:
        try:
            _recover_training_approval(context, claim)
        except (ProductError, HTTPException) as exc:
            # A revoked or unavailable task must not starve other approvals
            # in this conversation. Keep the timer's normal error backoff.
            failure = exc
    if failure is not None:
        raise failure
    return bool(claims) or result.get("pending") is not False


task_continuation_delivery = TaskContinuationDelivery(
    os.environ.get("BYQ_WORKFLOW_TRACE_ROOT", "/tmp/byq-workflow-traces"), _consume_task_continuation,
    reconcile=_reconcile_research_receipts,
    cancel_pending=_retry_v3_continuation_cancel)


def _send_owned_answer(context, event):
    session = ProductSession(conversation_id=context["conversation_id"], session_id=context["session_id"],
        trace_id=context["trace_id"], principal=Principal(subject=context["owner"]), workspace_id=context["workspace_id"])
    if not _persist_projected_answer(session, {"kind": "agent.output.delta", "sequence": event["sequence"],
                                              "payload": {"delta": event["content"]}}):
        raise ValueError("public answer persistence remains unconfirmed")
    return {"receipt": answer_delivery.receipt(event)}


answer_delivery = LifecycleDelivery(
    os.environ.get("BYQ_WORKFLOW_TRACE_ROOT", "/tmp/byq-workflow-traces"), trace_store, _send_owned_answer, answers=True)


def _read_domain_calls(context, cursor):
    return _adapter_post(f"/internal/runtime/sessions/{context['session_id']}/domain-call-evidence", payload={
        "trace_id": context["trace_id"], "owner": context["owner"], "workspace_id": context["workspace_id"],
        "after_sequence": cursor}, timeout=5.0)


def _send_domain_call(context, event):
    require_runtime_authority()
    session = product_sessions.find_owned(
        context["conversation_id"], Principal(subject=context["owner"]),
    )
    if session is None:
        raise RuntimeError("domain call evidence has no current Adapter session")
    boot_id = _require_session_runtime_authority(session)
    reply = _catalog_request("POST", f"/internal/domain-call-evidence/{context['conversation_id']}",
        Principal(subject=context["owner"]), context["workspace_id"], payload={
            "session_id": context["session_id"], "trace_id": context["trace_id"], "event": event},
        runtime_boot_id=boot_id)
    expected = {"receipt": call_evidence_receipt(event)}
    if reply != expected:
        raise ValueError("Backend private evidence receipt mismatch")
    acknowledged = _adapter_post(
        f"/internal/runtime/sessions/{context['session_id']}/domain-call-receipt",
        payload={"trace_id": context["trace_id"], "owner": context["owner"],
                 "workspace_id": context["workspace_id"], "receipt": reply["receipt"]},
        timeout=5.0)
    if acknowledged != expected:
        raise ValueError("Adapter private evidence acknowledgement mismatch")
    return reply


domain_call_delivery = LifecycleDelivery(
    os.environ.get("BYQ_WORKFLOW_TRACE_ROOT", "/tmp/byq-workflow-traces"), trace_store,
    _send_domain_call, private_source=_read_domain_calls)


def require_chat_admission():
    with chat_admission():
        yield


@app.exception_handler(AdmissionClosed)
async def admission_closed_handler(request: Request, exc: AdmissionClosed) -> JSONResponse:
    return JSONResponse(status_code=503, headers={"Retry-After": "30"}, content={"error": {
        "code": "chat_maintenance", "message": "小巴正在维护，输入已保留，请稍后重试。",
        "request_id": uuid.uuid4().hex,
    }})


@app.exception_handler(ProductError)
async def product_error_handler(request: Request, exc: ProductError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                "request_id": exc.request_id,
            }
        },
    )


@app.exception_handler(ProductAuthError)
async def product_auth_error_handler(request: Request, exc: ProductAuthError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                "request_id": uuid.uuid4().hex,
            }
        },
    )


class ProductPromptRequest(BaseModel):
    retry_terminal_sequence: int | None = Field(default=None, ge=1, strict=True)
    content: str = Field(min_length=1, max_length=12_000)


class ProductCancelRequest(BaseModel):
    mode: str = Field(default="hard", pattern="^(soft|hard)$")


class ProductSessionUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=80)
    pinned: bool | None = None
    status: str | None = Field(default=None, pattern="^(active|archived)$")


@dataclass(slots=True)
class ProductSession:
    conversation_id: str
    session_id: str
    trace_id: str
    principal: Principal
    workspace_id: str = "workspace_bootstrap_unresolved"
    boot_id: str | None = None
    released: bool = False
    public_streams: int = 0
    release_generation: int = 0
    release_timer: threading.Timer | None = None
    continuation_reservation: str | None = None
    continuation_deadline: float | None = 0
    continuation_cancel_requested: str | None = None
    continuation_cancel_backend_status: str | None = None
    continuation_cancel_runtime_ack: bool = False
    dispatching_research_data: bool = False


@dataclass(slots=True)
class _ProductSessionRestoreGate:
    lock: threading.Lock
    users: int = 0


class ProductSessionRegistry:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, ProductSession] = {}
        self._restore_gates: dict[tuple[str, str, str], _ProductSessionRestoreGate] = {}

    @contextmanager
    def restore_gate(self, owner: str, workspace_id: str, conversation_id: str) -> Iterator[None]:
        key = (owner, workspace_id, conversation_id)
        with self._lock:
            gate = self._restore_gates.get(key)
            if gate is None:
                gate = _ProductSessionRestoreGate(threading.Lock())
                self._restore_gates[key] = gate
            gate.users += 1
        acquired = False
        try:
            gate.lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                gate.lock.release()
            with self._lock:
                gate.users -= 1
                if gate.users == 0 and self._restore_gates.get(key) is gate:
                    del self._restore_gates[key]

    def add(self, session: ProductSession) -> None:
        with self._lock:
            if session.conversation_id in self._sessions:
                raise RuntimeError("generated session identifier collision")
            self._sessions[session.conversation_id] = session

    def get_owned(self, conversation_id: str, principal: Principal) -> ProductSession:
        with self._lock:
            session = self._sessions.get(conversation_id)
        # Do not reveal whether another principal owns a session.
        if session is None or session.principal.subject != principal.subject:
            raise HTTPException(status_code=404, detail="product session not found")
        if session.released:
            raise HTTPException(status_code=409, detail="product session is closed")
        return session

    def begin_stream(self, session: ProductSession) -> None:
        with self._lock:
            session.release_generation += 1
            session.public_streams += 1
            if session.release_timer is not None:
                session.release_timer.cancel()
                session.release_timer = None

    def end_stream(self, session: ProductSession) -> int | None:
        with self._lock:
            session.public_streams = max(0, session.public_streams - 1)
            if session.released or session.public_streams:
                return None
            session.release_generation += 1
            return session.release_generation

    def idle_release_generation(self, session: ProductSession) -> int | None:
        """Background completion does not decrement a browser stream lease."""
        with self._lock:
            if session.released or session.public_streams:
                return None
            if session.release_timer is not None:
                session.release_timer.cancel()
                session.release_timer = None
            session.release_generation += 1
            return session.release_generation

    def begin_research_data_dispatch(self, session: ProductSession) -> bool:
        with self._lock:
            if session.released or session.continuation_reservation is not None or session.dispatching_research_data:
                return False
            session.dispatching_research_data = True
            session.release_generation += 1
            if session.release_timer is not None:
                session.release_timer.cancel()
                session.release_timer = None
            return True

    def end_research_data_dispatch(self, session: ProductSession) -> None:
        with self._lock:
            session.dispatching_research_data = False

    def hold_continuation(self, session: ProductSession, reservation_id: str, expires_at: str) -> bool:
        """Keep the original session through its fixed admitted turn deadline.

        This is only an idle-release lease, not spend or execution authority.
        Receipt polling cannot extend a reservation's monotonic lease.
        """
        expiry = datetime.fromisoformat(expires_at)
        if expiry.tzinfo is None:
            raise ValueError('continuation expiry requires a timezone')
        remaining = max(0, min(86400, (expiry - datetime.now(timezone.utc)).total_seconds()))
        with self._lock:
            if session.released:
                return False
            if session.continuation_reservation != reservation_id:
                session.continuation_reservation = reservation_id
                session.continuation_deadline = time.monotonic() + remaining + 5
            session.release_generation += 1
            if session.release_timer is not None:
                session.release_timer.cancel()
                session.release_timer = None
            return True

    def hold_v3_continuation(self, session: ProductSession, reservation_id: str) -> bool:
        """Hold an exact v3 reservation until its durable outcome is resolved.

        The v3 carrier intentionally has no expiry. This is a Gateway session
        retention lease only; it does not grant dispatch or extend any business
        authority. A different unresolved reservation cannot replace it.
        """
        if not isinstance(reservation_id, str) or re.fullmatch(r"continuation_[0-9a-f]{32}", reservation_id) is None:
            raise ValueError("exact v3 continuation reservation required")
        with self._lock:
            if session.released:
                return False
            if session.continuation_reservation not in {None, reservation_id}:
                return False
            session.continuation_reservation = reservation_id
            session.continuation_deadline = None
            session.release_generation += 1
            if session.release_timer is not None:
                session.release_timer.cancel()
                session.release_timer = None
            return True

    def begin_v3_cancel(self, session: ProductSession) -> tuple[bool, str | None]:
        """Mark the exact held v3 reservation as locally fail-closed for dispatch."""
        with self._lock:
            if session.continuation_reservation is None or session.continuation_deadline is not None:
                return False, None
            reservation_id = session.continuation_reservation
            if (session.released
                    or not isinstance(reservation_id, str)
                    or re.fullmatch(r"continuation_[0-9a-f]{32}", reservation_id) is None
                    or session.continuation_cancel_requested not in {None, reservation_id}):
                return True, None
            session.continuation_cancel_requested = reservation_id
            return True, reservation_id

    def v3_cancel_blocks_dispatch(self, session: ProductSession, reservation_id: str) -> bool:
        with self._lock:
            return (session.continuation_reservation == reservation_id
                    and session.continuation_deadline is None
                    and session.continuation_cancel_requested is not None)

    def mark_v3_cancel_requested(self, session: ProductSession, reservation_id: str) -> bool:
        with self._lock:
            if (session.released or session.continuation_reservation != reservation_id
                    or session.continuation_deadline is not None):
                return False
            if session.continuation_cancel_requested not in {None, reservation_id}:
                return False
            session.continuation_cancel_requested = reservation_id
            return True

    def record_v3_cancel_backend_status(
        self, session: ProductSession, reservation_id: str, status: str,
    ) -> bool:
        with self._lock:
            if (session.continuation_reservation != reservation_id
                    or session.continuation_cancel_requested != reservation_id):
                return False
            session.continuation_cancel_backend_status = status
            return True

    def record_v3_cancel_runtime_ack(self, session: ProductSession, reservation_id: str) -> bool:
        with self._lock:
            if (session.continuation_reservation != reservation_id
                    or session.continuation_cancel_requested != reservation_id):
                return False
            session.continuation_cancel_runtime_ack = True
            return True

    def v3_cancel_state(self, session: ProductSession, reservation_id: str) -> tuple[bool, str | None, bool]:
        with self._lock:
            if (session.continuation_reservation != reservation_id
                    or session.continuation_cancel_requested != reservation_id):
                return False, None, False
            return True, session.continuation_cancel_backend_status, session.continuation_cancel_runtime_ack

    def finish_continuation(self, session: ProductSession, reservation_id: str) -> None:
        with self._lock:
            if session.continuation_reservation == reservation_id:
                session.continuation_reservation = None
                session.continuation_deadline = 0
                session.continuation_cancel_requested = None
                session.continuation_cancel_backend_status = None
                session.continuation_cancel_runtime_ack = False

    def finish_v3_settled_missing_runtime(
        self, session: ProductSession, reservation_id: str,
    ) -> bool:
        """Release only the exact uncancelled v3 lease with verified settlement."""
        with self._lock:
            if (session.released
                    or session.continuation_reservation != reservation_id
                    or session.continuation_deadline is not None
                    or session.continuation_cancel_requested is not None
                    or session.continuation_cancel_backend_status is not None
                    or session.continuation_cancel_runtime_ack):
                return False
            session.continuation_reservation = None
            session.continuation_deadline = 0
            return True

    def idle_release_delay(self, session: ProductSession) -> float | None:
        with self._lock:
            if session.continuation_reservation is not None:
                if session.continuation_deadline is None:
                    return None
                return max(0, session.continuation_deadline + RUNTIME_SESSION_IDLE_SECONDS - time.monotonic())
            return RUNTIME_SESSION_IDLE_SECONDS

    def attach_release_timer(self, session: ProductSession, generation: int, timer: threading.Timer) -> bool:
        with self._lock:
            if session.released or session.public_streams or session.release_generation != generation:
                return False
            session.release_timer = timer
            return True

    def claim_idle_release(self, session: ProductSession, generation: int) -> bool:
        with self._lock:
            if (session.released or session.public_streams or session.release_generation != generation
                    or session.dispatching_research_data or (session.continuation_reservation is not None
                        and (session.continuation_deadline is None
                             or session.continuation_deadline > time.monotonic()))):
                return False
            session.released = True
            session.release_timer = None
            return True

    def restore_failed_release(self, session: ProductSession) -> int | None:
        with self._lock:
            session.released = False
            if session.public_streams:
                return None
            session.release_generation += 1
            return session.release_generation

    def mark_released(self, conversation_id: str, principal: Principal) -> ProductSession:
        session = self.get_owned(conversation_id, principal)
        with self._lock:
            session.released = True
        return session

    def find_owned(self, conversation_id: str, principal: Principal) -> ProductSession | None:
        with self._lock:
            session = self._sessions.get(conversation_id)
        if session is None or session.principal.subject != principal.subject:
            return None
        return session

    def remove_owned(self, conversation_id: str, principal: Principal) -> None:
        with self._lock:
            session = self._sessions.get(conversation_id)
            if session is None or session.principal.subject != principal.subject:
                return
            session.released = True
            if session.release_timer is not None:
                session.release_timer.cancel()
            del self._sessions[conversation_id]

    def list_owned(self, principal: Principal) -> list[ProductSession]:
        with self._lock:
            return [
                session
                for session in self._sessions.values()
                if session.principal.subject == principal.subject and not session.released
            ]


product_sessions = ProductSessionRegistry()


class _AsyncTraceBridge:
    """Forward the blocking TraceStore iterator without consuming an AnyIO worker token."""

    def __init__(self, events: Iterator[dict[str, object] | None]) -> None:
        self._events = events
        self._loop = asyncio.get_running_loop()
        self._end = object()
        self._items: asyncio.Queue[object] = asyncio.Queue()
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._pump, name="byq-public-sse", daemon=True)
        self._thread.start()

    def _put(self, item: object) -> None:
        try:
            self._loop.call_soon_threadsafe(self._items.put_nowait, item)
        except RuntimeError:
            return

    def _pump(self) -> None:
        try:
            for item in self._events:
                if self._stopped.is_set():
                    return
                self._put(item)
        except BaseException as exc:
            self._put(exc)
        finally:
            self._put(self._end)

    async def get(self) -> tuple[bool, dict[str, object] | None]:
        item = await self._items.get()
        if item is self._end:
            return False, None
        if isinstance(item, BaseException):
            raise item
        return True, item if isinstance(item, dict) else None

    def close(self) -> None:
        self._stopped.set()


def _schedule_idle_release(session: ProductSession, generation: int | None = None) -> None:
    if generation is None:
        generation = product_sessions.end_stream(session)
    if generation is None:
        return

    def release() -> None:
        if not product_sessions.claim_idle_release(session, generation):
            return
        try:
            release_path = f"/internal/runtime/sessions/{session.session_id}/release"
            hard_terminal = _conversation_hard_terminal(
                trace_store.read(session.session_id), session.session_id, session.trace_id,
            )
            if hard_terminal is None:
                release_path += "?preserve_conversation=true"
            _adapter_post(release_path, timeout=5.0)
        except HTTPException as exc:
            if exc.status_code == 404:
                product_sessions.remove_owned(session.conversation_id, session.principal)
                trace_store.close(session.session_id)
                return
            retry_generation = product_sessions.restore_failed_release(session)
            if retry_generation is not None:
                _schedule_idle_release(session, retry_generation)
            return
        product_sessions.remove_owned(session.conversation_id, session.principal)

    delay = product_sessions.idle_release_delay(session)
    if delay is None:
        return
    timer = threading.Timer(delay, release)
    timer.daemon = True
    if product_sessions.attach_release_timer(session, generation, timer):
        timer.start()


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {
        "service": SERVICE,
        "status": "ok",
        "version": VERSION,
    }


@app.get("/readyz")
def readyz() -> dict[str, str]:
    return {
        "service": SERVICE,
        "status": "ok",
        "version": VERSION,
        "dsh_runtime_integration": "runtime-adapter",
        "product_authentication": "configured" if PRODUCT_TOKEN else "missing",
    }


@app.get("/agent-readyz")
def agent_readyz() -> dict[str, str]:
    require_runtime_authority()
    return {"service": SERVICE, "status": "ready"}


def _authenticate(authorization: str | None) -> Principal:
    try:
        return authenticate_bearer(
            authorization,
            configured_token=PRODUCT_TOKEN,
            subject=PRODUCT_PRINCIPAL,
        )
    except AuthenticationUnavailable as exc:
        raise HTTPException(status_code=503, detail="product authentication is unavailable") from exc
    except PermissionError as exc:
        raise HTTPException(
            status_code=401,
            detail="product authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


def _authenticate_request(request: Request) -> Principal:
    if "byq_session" in request.cookies:
        try:
            return resolve_principal(request)
        except ProductAuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return _authenticate(request.headers.get("authorization"))


def _trusted_request_identity(request: Request) -> tuple[Principal, str]:
    if "byq_session" in request.cookies:
        try:
            user = resolve_user(request)
        except ProductAuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        workspace = user.get("_workspace")
        if not isinstance(workspace, dict) or not isinstance(workspace.get("workspace_id"), str):
            raise HTTPException(status_code=401, detail="personal workspace context required")
        principal = Principal(subject=str(user.get("username") or user.get("user_id")))
        return principal, workspace["workspace_id"]
    return _authenticate_request(request), os.environ.get(
        "BYQ_PRODUCT_WORKSPACE_ID", "workspace_bootstrap_unresolved"
    )


class PromptAdmissionRejected(HTTPException):
    """Only constructed after checking an exact Runtime pre-admission receipt."""


def _adapter_post(path: str, *, payload: dict[str, object] | None = None, timeout: float = 20.0) -> dict[str, object]:
    try:
        response = httpx.post(
            f"{RUNTIME_ADAPTER_URL}{path}",
            json=payload,
            timeout=timeout,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        detail = "runtime adapter rejected the request"
        if status == 409:
            detail = "runtime session is not available for this operation"
            # Keep the private adapter reason off the product response, but
            # retain it so a transient new-root race can be retried instead of
            # being reported as a terminal continuation failure.
            try:
                rejected_conflict = exc.response.json()
            except ValueError:
                rejected_conflict = None
            if isinstance(rejected_conflict, dict) and isinstance(rejected_conflict.get("detail"), str):
                error = HTTPException(status_code=status, detail=detail)
                error.adapter_conflict_detail = rejected_conflict["detail"]
                raise error from exc
        elif (status == 422 and path.startswith("/internal/runtime/sessions/")
              and path.endswith("/prompt")):
            try:
                rejected = exc.response.json()
            except ValueError:
                rejected = None
            if isinstance(rejected, dict):
                rejected_detail = rejected.get("detail")
                if isinstance(rejected_detail, list):
                    safe_errors = []
                    allowed_fields = {
                        "body", "content", "require_model_key", "idempotency_key",
                        "conversation_context", "role", "continuation_budget",
                    }
                    for item in rejected_detail:
                        if not isinstance(item, dict) or not isinstance(item.get("loc"), list):
                            continue
                        error_type = item.get("type")
                        if not isinstance(error_type, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", error_type):
                            continue
                        location = [
                            part for part in item["loc"]
                            if (isinstance(part, str) and part in allowed_fields)
                            or (type(part) is int and part >= 0)
                        ]
                        safe_errors.append({"loc": location, "type": error_type})
                    logger.warning("runtime prompt 422 validation errors=%s", safe_errors)
                elif isinstance(rejected_detail, str):
                    logger.warning("runtime prompt 422 reason=runtime-value-error")
        elif status == 503:
            detail = "product model is unavailable"
            prefix = "/internal/runtime/sessions/"
            if (path.startswith(prefix) and path.endswith("/prompt") and isinstance(payload, dict)
                    and payload.get("require_model_key") is True):
                try:
                    rejected = exc.response.json()
                except ValueError:
                    rejected = None
                if (isinstance(rejected, dict) and set(rejected) == {"detail"}
                        and matches_credential_rejection(rejected["detail"], path[len(prefix):-len("/prompt")],
                            payload.get("idempotency_key"), payload.get("content"))):
                    raise PromptAdmissionRejected(status_code=503, detail=detail) from exc
        raise HTTPException(status_code=status, detail=detail) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="runtime adapter unavailable") from exc
    try:
        body = response.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="runtime adapter returned an invalid response") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=502, detail="runtime adapter returned an invalid response")
    return body


def _adapter_get(path: str, *, params: dict[str, object] | None = None,
                 timeout: float = 20.0) -> dict[str, object]:
    try:
        response = httpx.get(f"{RUNTIME_ADAPTER_URL}{path}", params=params, timeout=timeout)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=exc.response.status_code,
                            detail="runtime adapter evidence is unavailable") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="runtime adapter unavailable") from exc
    try:
        body = response.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="runtime adapter returned an invalid response") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=502, detail="runtime adapter returned an invalid response")
    return body


def _valid_prompt_run_id(value: object) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 128 and value.strip() == value and bool(value.strip())


def _adapter_prompt_receipt(session_id: str, key: str, content: str) -> dict[str, object] | None:
    """One exact read; missing ephemeral state is unknown, never resubmit permission."""
    try:
        response = httpx.get(f"{RUNTIME_ADAPTER_URL}/internal/runtime/sessions/{session_id}/prompts/reconcile",
            params={"idempotency_key": key, "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()},
            timeout=2.0)
        response.raise_for_status()
        body = response.json()
        if (isinstance(body, dict) and body.get("schema_version") == "prompt-receipt.v1"
                and body.get("state") == "accepted" and _valid_prompt_run_id(body.get("run_id"))):
            return body
    except (httpx.HTTPError, ValueError):
        pass
    return None


def _start_trace_collector(session: ProductSession) -> None:
    task_continuation_delivery.register(session)
    domain_call_delivery.register(session)
    _register_answer_delivery(session)
    thread = threading.Thread(
        target=_collect_trace,
        args=(session,),
        name=f"byq-workflow-trace-{session.session_id}",
        daemon=True,
    )
    thread.start()


def _collect_trace(session: ProductSession) -> None:
    """Persist only the adapter's BYQ event envelopes for this product session."""

    persisted = trace_store.read(session.session_id)
    cursor = max((event["sequence"] for event in persisted), default=0)
    lifecycle_context = {
        "session_id": session.session_id, "trace_id": session.trace_id,
        "conversation_id": session.conversation_id,
        "workspace_id": session.workspace_id, "owner": session.principal.subject,
    }
    # A rebind after an idle release or restart must be able to append the
    # Runtime's continuation at exactly persisted+1. Reopen the durable trace
    # so a prior close cannot suppress the rehydrated stream.
    trace_store.reopen(session.session_id)
    # Delivery to the conversation catalog is independent of SSE ingestion.
    # Retry the durable BYQ projection even if the adapter has lost this session
    # or no longer replays its old events. Backend deduplicates workflow_sequence.
    _register_answer_delivery(session)
    try:
        _collect_trace_events(session, lifecycle_context, cursor)
    finally:
        if session.released:
            trace_store.close(session.session_id)


def _collect_trace_events(session: ProductSession, lifecycle_context: dict[str, str], cursor: int) -> None:
    endpoint = f"{RUNTIME_ADAPTER_URL}/internal/runtime/sessions/{session.session_id}/events"
    reconnect = 0
    blocked_attempts = 0
    last_sent_lifecycle_sequence = 0
    while not session.released:
        reconnect_required = False
        try:
            if session.released:
                return
            authority = _adapter_authority()
            if (not _valid_runtime_boot_id(session.boot_id)
                    or authority["boot_id"] != session.boot_id):
                return
            with httpx.stream(
                "GET", endpoint, params={"replay": "true"}, timeout=None,
            ) as response:
                if response.status_code != 200:
                    if response.status_code in {408, 429} or response.status_code >= 500:
                        reconnect_required = True
                    else:
                        return
                else:
                    for line in response.iter_lines():
                        if isinstance(line, bytes):
                            line = line.decode("utf-8")
                        if not line.startswith("data: "):
                            continue
                        try:
                            event = json.loads(line[6:])
                            if (not isinstance(event, dict) or event.get("session_id") != session.session_id
                                    or event.get("trace_id") != session.trace_id):
                                continue
                            sequence = event.get("sequence")
                            if type(sequence) is not int:
                                continue
                            if sequence > cursor:
                                projected = project_workflow_event(
                                    event,
                                    backend_get=lambda path: _domain_get(path, session),
                                    revision_for=lambda card_id: trace_store.next_card_revision(
                                        session.session_id,
                                        card_id,
                                    ),
                                )
                                try:
                                    trace_store.append(projected)
                                except TraceConflict:
                                    return
                                cursor = sequence
                            # Lifecycle send is tied to this live Adapter stream,
                            # even when a Gateway restart already persisted the trace.
                            lifecycle = project_lifecycle_event(event, session.session_id, session.trace_id)
                        except (ValueError, TypeError, json.JSONDecodeError):
                            # Invalid Adapter data is neither persisted nor reflected to clients.
                            continue
                        if lifecycle is None:
                            continue
                        if sequence <= last_sent_lifecycle_sequence:
                            continue
                        sent = False
                        for attempt in range(TRACE_LIFECYCLE_SEND_ATTEMPTS):
                            try:
                                _send_agent_lifecycle(
                                    lifecycle_context, lifecycle, expected_boot_id=session.boot_id,
                                )
                                task_continuation_delivery.wake(session.session_id)
                                sent = True
                                last_sent_lifecycle_sequence = sequence
                                blocked_attempts = 0
                                break
                            except _UnresolvedToolIngress:
                                # Never ACK or advance this sequence without a close receipt.
                                if not blocked_attempts:
                                    logger.warning("Root close awaiting unknown tool outcome root_hash=%s sequence=%d",
                                                   hashlib.sha256(lifecycle["root_run_id"].encode()).hexdigest()[:12],
                                                   sequence)
                                blocked_attempts += 1
                                break
                            except (HTTPException, ValueError, RuntimeError, httpx.HTTPError):
                                if session.released:
                                    return
                                if attempt + 1 < TRACE_LIFECYCLE_SEND_ATTEMPTS:
                                    time.sleep(TRACE_RETRY_DELAY_SECONDS * (attempt + 1))
                        if not sent:
                            # Replay only from the still-live Adapter stream. The
                            # authority check in the sender fences a replaced boot.
                            reconnect_required = True
                            break
                    if not session.released:
                        # A live event stream should remain open for the next
                        # root. Reopen a prematurely ended subscription within
                        # this same Adapter boot.
                        reconnect_required = True
        except (HTTPException, RuntimeError, httpx.HTTPError, OSError):
            reconnect_required = True
        if session.released or not reconnect_required:
            return
        delay = min(TRACE_RETRY_MAX_DELAY_SECONDS,
                    TRACE_RETRY_DELAY_SECONDS * (2 ** min(reconnect, 16)))
        if blocked_attempts:
            delay = min(60.0, TRACE_RETRY_MAX_DELAY_SECONDS * 2 ** min(blocked_attempts - 1, 4))
        time.sleep(delay)
        reconnect += 1


def _register_answer_delivery(session: ProductSession) -> None:
    try:
        answer_delivery.register(session)
    except (OSError, ValueError, KeyError, TypeError):
        # Keep collecting durable projections. Never reset a damaged ledger or
        # turn storage failure into an uncharged direct catalog retry.
        pass


def _persist_projected_answer(session: ProductSession, event: dict[str, object]) -> bool:
    if event.get("kind") != "agent.output.delta":
        return True
    payload = event.get("payload")
    sequence = event.get("sequence")
    if not isinstance(payload, dict) or not isinstance(payload.get("delta"), str):
        return True
    if isinstance(sequence, bool) or not isinstance(sequence, int):
        return True
    try:
        reply = _catalog_request(
            "POST",
            f"/v1/product/conversations/{session.conversation_id}/messages",
            session.principal,
            session.workspace_id,
            payload={
                "role": "assistant",
                "content": payload["delta"],
                "workflow_sequence": sequence,
            },
        )
        message = reply.get("message")
        if (not isinstance(message, dict)
                or type(message.get("workflow_sequence")) is not int
                or message["workflow_sequence"] != sequence
                or message.get("role") != "assistant"
                or message.get("content") != payload["delta"].strip()
                or not isinstance(message.get("message_id"), str) or not message["message_id"].strip()
                or type(message.get("sequence")) is not int or message["sequence"] < 1):
            raise ValueError("projected answer receipt does not match")
    except (HTTPException, ValueError):
        # WorkflowTrace remains the replay source when the durable catalog is
        # temporarily unavailable, including a malformed/lost catalog response.
        # A collector restart retries from this projection, not raw adapter data.
        return False
    return True


def _domain_get(path: str, session: ProductSession) -> dict[str, object]:
    headers = {
        "x-byq-workspace-id": session.workspace_id,
        "x-byq-owner-principal": session.principal.subject,
        "x-byq-actor-principal": session.principal.subject,
        "x-byq-trace-id": session.trace_id,
        "x-byq-session-id": session.session_id,
        "x-byq-dsh-run-id": session.session_id,
    }
    try:
        response = httpx.get(f"{BACKEND_URL}{path}", headers=headers, timeout=5.0)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {408, 429} or exc.response.status_code >= 500:
            raise HTTPException(status_code=503, detail="owner-scoped card hydration is unavailable") from exc
        raise RuntimeError("owner-scoped card hydration failed") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="owner-scoped card hydration is unavailable") from exc
    try:
        body = response.json()
    except json.JSONDecodeError as exc:
        raise RuntimeError("owner-scoped card hydration returned invalid JSON") from exc
    if not isinstance(body, dict):
        raise RuntimeError("owner-scoped card hydration returned an invalid response")
    return body


def _catalog_request(
    method: str,
    path: str,
    principal: Principal,
    workspace_id: str,
    *,
    payload: dict[str, object] | None = None,
    params: dict[str, object] | None = None,
    runtime_boot_id: str | None = None,
) -> dict[str, object]:
    headers = {
        "x-byq-workspace-id": workspace_id,
        "x-byq-owner-principal": principal.subject,
        "x-byq-actor-principal": principal.subject,
    }
    if runtime_boot_id is not None:
        if not _valid_runtime_boot_id(runtime_boot_id):
            raise HTTPException(status_code=503, detail="runtime boot identity is invalid")
        headers["x-byq-runtime-boot-id"] = runtime_boot_id
    try:
        response = httpx.request(
            method, f"{BACKEND_URL}{path}", json=payload, params=params, headers=headers, timeout=8.0
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in {400, 404, 409, 422}:
            raise HTTPException(status_code=status, detail="conversation request was rejected") from exc
        raise HTTPException(status_code=503, detail="conversation catalog unavailable") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="conversation catalog unavailable") from exc
    body = response.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=502, detail="conversation catalog returned an invalid response")
    return body


def _validate_operator_process_fence_projection(
    value: object, *, root_run_id: str, row: dict[str, object],
) -> dict[str, object] | None:
    if value is None:
        return None
    expected = {
        "schema_version", "operation_id", "outcome", "ack_status", "slot_release_status",
        "process_fence_receipt_sha256", "close_receipt_sha256", "runtime_ack_sha256",
        ("operator_failed_terminal_receipt_sha256" if isinstance(value, dict)
         and value.get("outcome") == "failed" else
         "operator_completed_cleanup_receipt_sha256" if isinstance(value, dict)
         and value.get("outcome") == "completed" else "operator_interruption_receipt_sha256"),
        "proof_receipt_sha256", "ack_receipt_sha256",
        "superseded_terminal",
    }
    if isinstance(value, dict) and value.get("outcome") == "completed":
        expected |= {"original_terminal_receipt_sha256", "scope", "terminal_acp_ingress_sequence",
                     "terminal_acp_ingress_sha256", "terminal_unknown_claim_count",
                     "terminal_unknown_claims_sha256"}
        if "handoff_receipt_sha256" in value:
            expected |= {"handoff_receipt_sha256", "handoff", "close_receipt",
                         "runtime_observation", "handoff_confirmation"}
    if (not isinstance(value, dict) or set(value) != expected
            or value.get("schema_version") != "byq-business-root-operator-process-fence.v1"
            or not isinstance(value.get("operation_id"), str)
            or re.fullmatch(r"[0-9a-f]{32}", value["operation_id"]) is None
            or value.get("outcome") not in {"interrupted", "failed", "completed"}
            or value.get("ack_status") != "confirmed"
            or value.get("slot_release_status") != "released"
            or row.get("status") != value.get("outcome") or row.get("authority_status") != "closed"
            or (value.get("outcome") == "interrupted" and
                (row.get("terminal_sequence") is not None or row.get("terminal_event_sha256") is not None))
            or (value.get("outcome") == "failed" and
                (type(row.get("terminal_sequence")) is not int
                 or row["terminal_sequence"] < 1
                 or not isinstance(row.get("terminal_event_sha256"), str)
                 or re.fullmatch(r"[0-9a-f]{64}", row["terminal_event_sha256"]) is None))
            or (value.get("outcome") == "completed" and (
                type(row.get("terminal_sequence")) is not int or row["terminal_sequence"] < 1
                or not isinstance(row.get("terminal_event_sha256"), str)
                or re.fullmatch(r"[0-9a-f]{64}", row["terminal_event_sha256"]) is None
                or row.get("terminal_unknown_claim_count") != 0
                or type(row.get("terminal_acp_ingress_sequence")) is not int
                or not isinstance(row.get("terminal_acp_ingress_sha256"), str)
                or not isinstance(row.get("terminal_unknown_claims_sha256"), str)))):
        raise HTTPException(status_code=503, detail="business root recovery is unavailable")
    for field in (
        "process_fence_receipt_sha256", "close_receipt_sha256", "runtime_ack_sha256",
        ("operator_failed_terminal_receipt_sha256" if value.get("outcome") == "failed"
         else "operator_completed_cleanup_receipt_sha256" if value.get("outcome") == "completed"
         else "operator_interruption_receipt_sha256"), "proof_receipt_sha256", "ack_receipt_sha256",
    ):
        digest = value.get(field)
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise HTTPException(status_code=503, detail="business root recovery is unavailable")
    if value.get("outcome") == "completed":
        scope = value.get("scope")
        if (not isinstance(scope, dict)
                or set(scope) != {"workspace_id", "owner_principal", "session_id", "trace_id",
                                  "root_run_id", "runtime_boot_id", "generation_id", "cwd_leaf"}
                or scope.get("root_run_id") != root_run_id
                or not _valid_runtime_boot_id(scope.get("runtime_boot_id"))
                or not isinstance(scope.get("generation_id"), str)
                or not isinstance(scope.get("cwd_leaf"), str)
                or value.get("terminal_acp_ingress_sequence") != row.get("terminal_acp_ingress_sequence")
                or value.get("terminal_acp_ingress_sha256") != row.get("terminal_acp_ingress_sha256")
                or value.get("terminal_unknown_claim_count") != 0
                or value.get("terminal_unknown_claim_count") != row.get("terminal_unknown_claim_count")
                or value.get("terminal_unknown_claims_sha256") != row.get("terminal_unknown_claims_sha256")):
            raise HTTPException(status_code=503, detail="business root recovery is unavailable")
        completed_expected = {
                "schema_version", "operation_id", "outcome", "ack_status", "slot_release_status",
                "process_fence_receipt_sha256", "close_receipt_sha256", "runtime_ack_sha256",
                "operator_completed_cleanup_receipt_sha256", "original_terminal_receipt_sha256", "scope",
                "terminal_acp_ingress_sequence", "terminal_acp_ingress_sha256",
                "terminal_unknown_claim_count", "terminal_unknown_claims_sha256",
                "proof_receipt_sha256", "ack_receipt_sha256", "superseded_terminal"}
        if "handoff_receipt_sha256" in value:
            completed_expected |= {"handoff_receipt_sha256", "handoff", "close_receipt",
                                   "runtime_observation", "handoff_confirmation"}
        if (set(value) != completed_expected
                or not isinstance(value.get("original_terminal_receipt_sha256"), str)
                or re.fullmatch(r"[0-9a-f]{64}", value["original_terminal_receipt_sha256"]) is None
                or value.get("superseded_terminal") is not None):
            raise HTTPException(status_code=503, detail="business root recovery is unavailable")
        if "handoff_receipt_sha256" in value:
            try:
                close = validate_fence_close_receipt(value["close_receipt"])
                handoff = validate_process_fence_handoff(value["handoff"], close_receipt=close)
                observation = validate_process_fence_handoff_observation(
                    value["runtime_observation"], handoff=handoff)
                confirmation = validate_process_fence_handoff_confirmation(
                    value["handoff_confirmation"], handoff=handoff)
            except (OperatorProcessFenceContractError, TypeError, ValueError) as exc:
                raise HTTPException(status_code=503, detail="business root recovery is unavailable") from exc
            if (handoff["handoff_sha256"] != value["handoff_receipt_sha256"]
                    or handoff["operation_id"] != value["operation_id"]
                    or handoff["proof_receipt_sha256"] != value["proof_receipt_sha256"]
                    or handoff["process_fence_receipt_sha256"] != value["process_fence_receipt_sha256"]
                    or handoff["close_receipt_sha256"] != value["close_receipt_sha256"]
                    or confirmation["runtime_observation"] != observation
                    or confirmation["receipt_sha256"] != value["ack_receipt_sha256"]
                    or _operator_fence_digest(observation) != value["runtime_ack_sha256"]
                    or handoff["scope"] != value["scope"]
                    or handoff["terminal_receipt_sha256"] != value["original_terminal_receipt_sha256"]
                    or value["terminal_acp_ingress_sequence"]
                       != close["operator_completed_cleanup"]["terminal_acp_ingress_sequence"]
                    or value["terminal_acp_ingress_sha256"]
                       != close["operator_completed_cleanup"]["terminal_acp_ingress_sha256"]
                    or value["terminal_unknown_claim_count"]
                       != close["operator_completed_cleanup"]["terminal_unknown_claim_count"]
                    or value["terminal_unknown_claims_sha256"]
                       != close["operator_completed_cleanup"]["terminal_unknown_claims_sha256"]):
                raise HTTPException(status_code=503, detail="business root recovery is unavailable")
    superseded = value.get("superseded_terminal")
    if superseded is not None:
        if (not isinstance(superseded, dict)
                or set(superseded) != {"schema_version", "root_run_id", "sequence",
                                       "event_sha256", "receipt_sha256"}
                or superseded.get("schema_version") != "byq-runtime-superseded-terminal.v1"
                or superseded.get("root_run_id") != root_run_id
                or type(superseded.get("sequence")) is not int or superseded["sequence"] < 1
                or any(not isinstance(superseded.get(field), str)
                       or re.fullmatch(r"[0-9a-f]{64}", superseded[field]) is None
                       for field in ("event_sha256", "receipt_sha256"))):
            raise HTTPException(status_code=503, detail="business root recovery is unavailable")
    return value


def _runtime_root_rows(session: ProductSession) -> list[dict[str, object]]:
    """Read Backend's owner-scoped root ledger without inferring business outcomes."""
    try:
        body = _backend_runtime_authority_request(
            "GET", f"/internal/runtime-authority/sessions/{session.session_id}/roots", scope=session,
        )
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="business root recovery is unavailable") from exc
    if (not isinstance(body, dict) or set(body) != {"schema_version", "roots"}
            or body.get("schema_version") != "byq-business-root-status.v1"):
        raise HTTPException(status_code=503, detail="business root recovery is unavailable")
    roots = body.get("roots")
    if not isinstance(roots, list):
        raise HTTPException(status_code=503, detail="business root recovery is unavailable")
    validated: list[dict[str, object]] = []
    seen: set[str] = set()
    base_keys = {"root_run_id", "status", "authority_status", "terminal_sequence",
                 "terminal_event_sha256"}
    acp_keys = {"terminal_acp_ingress_sequence", "terminal_acp_ingress_sha256",
                "terminal_unknown_claim_count", "terminal_unknown_claims_sha256"}
    operator_key = "operator_process_fence"
    local_key = "local_validation"
    for row in roots:
        status = row.get("status") if isinstance(row, dict) else None
        authority_status = row.get("authority_status") if isinstance(row, dict) else None
        terminal_sequence = row.get("terminal_sequence") if isinstance(row, dict) else None
        terminal_digest = row.get("terminal_event_sha256") if isinstance(row, dict) else None
        root_id = row.get("root_run_id") if isinstance(row, dict) else None
        keys = set(row) if isinstance(row, dict) else set()
        has_operator_projection = operator_key in keys
        has_local_projection = local_key in keys
        projection_keys = keys - {operator_key, local_key}
        has_acp_snapshot = projection_keys == base_keys | acp_keys
        allowed_key_sets = [base_keys, base_keys | acp_keys]
        for candidate in (base_keys, base_keys | acp_keys):
            if has_operator_projection:
                allowed_key_sets.append(candidate | {operator_key})
            if has_local_projection:
                allowed_key_sets.append(candidate | {local_key})
            if has_operator_projection and has_local_projection:
                allowed_key_sets.append(candidate | {operator_key, local_key})
        if (not isinstance(row, dict)
                or keys not in allowed_key_sets
                or not isinstance(root_id, str) or re.fullmatch(r"[0-9a-f]{32}", root_id) is None
                or root_id in seen
                or not isinstance(status, str)
                or status not in {"active", "completed", "failed", "cancelled", "interrupted"}
                or not isinstance(authority_status, str)
                or authority_status not in {"active", "authority_revoked_unconfirmed", "closed"}
                or (terminal_sequence is not None
                    and (type(terminal_sequence) is not int or terminal_sequence < 1))
                or (terminal_digest is not None
                    and (not isinstance(terminal_digest, str)
                         or re.fullmatch(r"[0-9a-f]{64}", terminal_digest) is None))):
            raise HTTPException(status_code=503, detail="business root recovery is unavailable")
        if has_acp_snapshot:
            cursor = row["terminal_acp_ingress_sequence"]
            cursor_digest = row["terminal_acp_ingress_sha256"]
            unknown_count = row["terminal_unknown_claim_count"]
            unknown_digest = row["terminal_unknown_claims_sha256"]
            values = (cursor, cursor_digest, unknown_count, unknown_digest)
            if any(value is not None for value in values) and (
                type(cursor) is not int or cursor < 0
                or not isinstance(cursor_digest, str) or re.fullmatch(r"[0-9a-f]{64}", cursor_digest) is None
                or type(unknown_count) is not int or unknown_count < 0
                or not isinstance(unknown_digest, str) or re.fullmatch(r"[0-9a-f]{64}", unknown_digest) is None
            ):
                raise HTTPException(status_code=503, detail="business root recovery is unavailable")
            # Historical SDK roots predate the ACP cursor and legitimately
            # carry four nulls. ACP recovery explicitly requires all four
            # non-null fields before accepting a settled binding.
        if has_operator_projection:
            operator_fence = _validate_operator_process_fence_projection(
                row[operator_key], root_run_id=root_id, row=row)
        else:
            operator_fence = None
        if has_local_projection:
            local = row[local_key]
            try:
                if (not isinstance(local, dict)
                        or set(local) != {"final_receipt", "runtime_observation", "confirmation_receipt", "handoff_receipt"}):
                    raise ValueError("local validation projection shape is invalid")
                final = validate_local_validation_final_receipt(local["final_receipt"])
                if local["handoff_receipt"] is not None:
                    handoff_receipt = validate_local_validation_handoff(
                        local["handoff_receipt"], final_receipt=final)
                    if handoff_receipt != local["handoff_receipt"]:
                        raise ValueError("local validation handoff projection changed")
                raw_observation = local["runtime_observation"]
                if raw_observation is None:
                    observation = None
                elif (isinstance(raw_observation, dict)
                        and raw_observation.get("schema_version") == LOCAL_VALIDATION_HANDOFF_OBSERVATION_SCHEMA):
                    observation = validate_local_validation_handoff_observation(raw_observation)
                else:
                    observation = validate_local_validation_release_observation(raw_observation)
                confirmation = (None if local["confirmation_receipt"] is None else
                    validate_local_validation_backend_confirmation(local["confirmation_receipt"]))
            except (OperatorProcessFenceContractError, TypeError, ValueError):
                raise HTTPException(status_code=503, detail="business root recovery is unavailable") from None
            scope = final["scope"]
            if (operator_fence is not None
                    or final["root_run_id"] != root_id
                    or scope["owner_principal"] != session.principal.subject
                    or scope["workspace_id"] != session.workspace_id
                    or scope["session_id"] != session.session_id
                    or scope["trace_id"] != session.trace_id
                    or row.get("authority_status") != "closed"
                    or row.get("status") not in {"completed", "failed", "cancelled", "interrupted"}
                    or final["terminal_event_receipt"]["sequence"] != terminal_sequence
                    or final["terminal_event_receipt"]["event_sha256"] != terminal_digest
                    or (has_acp_snapshot and (
                        row.get("terminal_acp_ingress_sequence") != final["terminal_acp_ingress_sequence"]
                        or row.get("terminal_acp_ingress_sha256") != final["terminal_acp_ingress_sha256"]
                        or row.get("terminal_unknown_claim_count") != final["terminal_unknown_claim_count"]
                        or row.get("terminal_unknown_claims_sha256") != final["terminal_unknown_claims_sha256"]))
                    or (observation is None and confirmation is not None)
                    or (observation is not None
                        and observation.get("schema_version") == LOCAL_VALIDATION_HANDOFF_OBSERVATION_SCHEMA
                        and (local["handoff_receipt"] is None
                             or observation["ack_intent"]["handoff"] != local["handoff_receipt"]))
                    or (observation is not None
                        and observation["ack_intent"]["final_receipt"] != final)
                    or (confirmation is not None and (
                        confirmation["root_run_id"] != root_id
                        or confirmation["final_receipt_sha256"] != final["receipt_sha256"]
                        or (confirmation.get("handoff") is not None
                            and confirmation.get("handoff") != local["handoff_receipt"])
                        or confirmation["runtime_observation"] != observation))):
                raise HTTPException(status_code=503, detail="business root recovery is unavailable")
        if (status == "interrupted" and authority_status == "closed"
                and terminal_sequence is None and terminal_digest is None
                and operator_fence is None):
            # This closed-without-an-ordinary-terminal shape is reserved for
            # operator interruption. A missing/null proof+ACK projection must
            # not fall through to ordinary terminal handling.
            raise HTTPException(status_code=503, detail="business root recovery is unavailable")
        seen.add(root_id)
        validated.append(row)
    return validated


def _operator_fence_for_root(session: ProductSession, root_run_id: str) -> dict[str, object] | None:
    rows = _runtime_root_rows(session)
    matches = [row for row in rows if row["root_run_id"] == root_run_id]
    if len(matches) > 1:
        raise HTTPException(status_code=503, detail="business root recovery is unavailable")
    if not matches:
        return None
    value = matches[0].get("operator_process_fence")
    return value if isinstance(value, dict) else None


def _validate_recovery_binding(body: object, session: ProductSession) -> dict[str, object]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=502, detail="runtime recovery binding is invalid")
    state = body.get("state")
    expected = {"schema_version", "state", "session_id", "trace_id", "owner_principal", "workspace_id",
                "root_run_id", "previous_boot_id", "previous_authority_epoch", "sequence"}
    if state == "settled":
        expected = {*expected, "settlement_receipt"}
    elif state == "local_validation_ack_released":
        expected = (expected - {"sequence"}) | {
            "final_receipt", "runtime_observation", "confirmation_receipt"}
    elif state == "local_validation_handoff_confirmed":
        expected = {*expected, "final_receipt", "handoff", "runtime_observation", "confirmation_receipt"}
    elif state == "operator_completed_cleanup":
        expected = {*expected, "operator_completed_cleanup", "settlement_receipt", "runtime_observation",
                    "superseded_terminal"}
    elif state == "operator_cleanup_handoff_confirmed":
        expected = {*expected, "operator_completed_cleanup", "settlement_receipt", "superseded_terminal",
                    "handoff_request", "runtime_observation"}
    elif state in {"operator_interrupted", "operator_failed_terminal"}:
        expected = {*expected, ("operator_failed_terminal" if state == "operator_failed_terminal"
                                else "operator_interruption"), "superseded_terminal"}
    if "recovery_boundary" in body:
        expected.add("recovery_boundary")
    expected_schema = ("byq-runtime-local-validation-recovery-binding.v1"
                      if state in {"local_validation_ack_released", "local_validation_handoff_confirmed"}
                      else RUNTIME_RECOVERY_BINDING_SCHEMA)
    if (set(body) != expected or body.get("schema_version") != expected_schema
            or state not in ("transfer_required", "settled", "local_validation_ack_released",
                             "operator_interrupted", "operator_failed_terminal", "operator_completed_cleanup",
                             "operator_cleanup_handoff_confirmed", "local_validation_handoff_confirmed")
            or body.get("session_id") != session.session_id or body.get("trace_id") != session.trace_id
            or body.get("owner_principal") != session.principal.subject
            or body.get("workspace_id") != session.workspace_id
            or not isinstance(body.get("root_run_id"), str)
            or re.fullmatch(r"[0-9a-f]{32}", body["root_run_id"]) is None
            or not _valid_runtime_boot_id(body.get("previous_boot_id"))
            or type(body.get("previous_authority_epoch")) is not int
            or body["previous_authority_epoch"] < 1
            or (state != "local_validation_ack_released"
                and (type(body.get("sequence")) is not int or body["sequence"] < 0))):
        raise HTTPException(status_code=502, detail="runtime recovery binding is invalid")
    if state == "local_validation_ack_released":
        try:
            final = validate_local_validation_final_receipt(body["final_receipt"])
            observation = validate_local_validation_release_observation(body["runtime_observation"])
            confirmation = (None if body["confirmation_receipt"] is None else
                validate_local_validation_backend_confirmation(body["confirmation_receipt"]))
        except (OperatorProcessFenceContractError, TypeError, ValueError):
            raise HTTPException(status_code=502, detail="runtime local validation recovery binding is invalid") from None
        scope = final["scope"]
        if (final["root_run_id"] != body["root_run_id"]
                or scope["session_id"] != body["session_id"]
                or scope["trace_id"] != body["trace_id"]
                or scope["owner_principal"] != body["owner_principal"]
                or scope["workspace_id"] != body["workspace_id"]
                or scope["runtime_boot_id"] != body["previous_boot_id"]
                or observation["ack_intent"]["final_receipt"] != final
                or observation["ack_intent"]["runtime_boot_id"] != body["previous_boot_id"]
                or observation["ack_intent"]["runtime_authority_epoch"]
                   != body["previous_authority_epoch"]
                or (confirmation is not None and (
                    confirmation["root_run_id"] != body["root_run_id"]
                    or confirmation["final_receipt_sha256"] != final["receipt_sha256"]
                    or confirmation["runtime_observation"] != observation))):
            raise HTTPException(status_code=502, detail="runtime local validation recovery binding changed")
    if state == "local_validation_handoff_confirmed":
        try:
            final = validate_local_validation_final_receipt(body["final_receipt"])
            handoff = validate_local_validation_handoff(body["handoff"], final_receipt=final)
            observation = validate_local_validation_handoff_observation(body["runtime_observation"])
            confirmation = validate_local_validation_backend_confirmation(body["confirmation_receipt"])
        except (OperatorProcessFenceContractError, TypeError, ValueError):
            raise HTTPException(status_code=502, detail="runtime local validation handoff binding is invalid") from None
        scope = final["scope"]
        if (final["root_run_id"] != body["root_run_id"]
                or scope["session_id"] != body["session_id"]
                or scope["trace_id"] != body["trace_id"]
                or scope["owner_principal"] != body["owner_principal"]
                or scope["workspace_id"] != body["workspace_id"]
                or scope["runtime_boot_id"] != handoff["old_authority"]["boot_id"]
                or body["previous_boot_id"] != handoff["old_authority"]["boot_id"]
                or body["previous_authority_epoch"] != handoff["old_authority"]["epoch"]
                or body["sequence"] != final["terminal_event_receipt"]["sequence"]
                or observation["ack_intent"]["final_receipt"] != final
                or observation["ack_intent"]["handoff"] != handoff
                or confirmation["handoff"] != handoff
                or confirmation["runtime_observation"] != observation
                or confirmation["final_receipt_sha256"] != final["receipt_sha256"]):
            raise HTTPException(status_code=502, detail="runtime local validation handoff binding changed")
    if state == "settled":
        receipt = body.get("settlement_receipt")
        if (not isinstance(receipt, dict)
                or set(receipt) != {"schema_version", "sequence", "root_run_id", "event_sha256"}
                or receipt.get("schema_version") != "agent-run-lifecycle-receipt.v1"
                or receipt.get("root_run_id") != body["root_run_id"]
                or type(receipt.get("sequence")) is not int or receipt["sequence"] < 1
                or not isinstance(receipt.get("event_sha256"), str)
                or re.fullmatch(r"[0-9a-f]{64}", receipt["event_sha256"]) is None):
            raise HTTPException(status_code=502, detail="runtime recovery binding is invalid")
    if "recovery_boundary" in body:
        boundary = body["recovery_boundary"]
        fields = {"schema_version", "binding_sequence", "previous_boot_id",
                  "previous_authority_epoch", "runtime_boot_id", "runtime_authority_epoch",
                  "next_sequence", "event_json_b64", "event_sha256", "state"}
        try:
            event_raw = base64.b64decode(boundary["event_json_b64"], validate=True)
            event = json.loads(event_raw.decode("utf-8"))
        except (KeyError, TypeError, ValueError, UnicodeError):
            raise HTTPException(status_code=502, detail="runtime recovery boundary is invalid") from None
        receipt = body.get("settlement_receipt")
        receipt_hash = hashlib.sha256(json.dumps(
            receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if (state != "settled" or not isinstance(boundary, dict) or set(boundary) != fields
                or boundary.get("schema_version") != "byq-acp-recovery-boundary.v1"
                or type(boundary.get("binding_sequence")) is not int
                or boundary.get("previous_boot_id") != body.get("previous_boot_id")
                or boundary.get("previous_authority_epoch") != body.get("previous_authority_epoch")
                or type(boundary.get("runtime_authority_epoch")) is not int
                or boundary["runtime_authority_epoch"] < 1
                or not _valid_runtime_boot_id(boundary.get("runtime_boot_id"))
                or type(boundary.get("next_sequence")) is not int
                or boundary["next_sequence"] != boundary["binding_sequence"] + 1
                or boundary.get("state") not in {"pending", "acknowledged"}
                or (boundary["state"] == "pending"
                    and boundary["binding_sequence"] != body.get("sequence"))
                or (boundary["state"] == "acknowledged"
                    and body.get("sequence") not in {
                        boundary["next_sequence"], boundary["next_sequence"] + 1,
                    })
                or not isinstance(boundary.get("event_sha256"), str)
                or re.fullmatch(r"[0-9a-f]{64}", boundary["event_sha256"]) is None
                or not hmac.compare_digest(hashlib.sha256(event_raw).hexdigest(), boundary["event_sha256"])
                or json.dumps(event, sort_keys=True, separators=(",", ":")).encode() != event_raw
                or not isinstance(receipt, dict)
                or event.get("trace_id") != body.get("trace_id")
                or event.get("session_id") != body.get("session_id")
                or event.get("sequence") != boundary["next_sequence"]
                or event.get("kind") != "session.reattached"
                or event.get("source") != "runtime-adapter"
                or event.get("payload") != {
                    "schema_version": "runtime-recovery-boundary-event.v1",
                    "root_run_id": body.get("root_run_id"),
                    "settlement_receipt_sha256": receipt_hash,
                    "prior_sequence": boundary["binding_sequence"],
                    "runtime_boot_id": boundary["runtime_boot_id"],
                    "authority_epoch": boundary["runtime_authority_epoch"],
                }):
            raise HTTPException(status_code=502, detail="runtime recovery boundary changed")
    if state in {"operator_interrupted", "operator_failed_terminal", "operator_completed_cleanup",
                 "operator_cleanup_handoff_confirmed"}:
        operator_interruption = body.get(
            "operator_completed_cleanup" if state in {"operator_completed_cleanup", "operator_cleanup_handoff_confirmed"} else
            "operator_failed_terminal" if state == "operator_failed_terminal" else "operator_interruption")
        expected_fact_fields = {"operation_id", "process_fence_receipt_sha256",
                                "close_receipt_sha256", "runtime_ack_sha256"}
        if state == "operator_failed_terminal":
            expected_fact_fields |= {"sequence", "event_sha256", "failed_terminal_receipt_sha256"}
        if state in {"operator_completed_cleanup", "operator_cleanup_handoff_confirmed"}:
            expected_fact_fields |= {"original_terminal_receipt_sha256", "completed_cleanup_receipt_sha256"}
        if (not isinstance(operator_interruption, dict)
                or set(operator_interruption) != expected_fact_fields
                or not isinstance(operator_interruption.get("operation_id"), str)
                or re.fullmatch(r"[0-9a-f]{32}", operator_interruption["operation_id"]) is None
                or any(not isinstance(operator_interruption.get(field), str)
                       or re.fullmatch(r"[0-9a-f]{64}", operator_interruption[field]) is None
                       for field in ("process_fence_receipt_sha256", "close_receipt_sha256",
                                     "runtime_ack_sha256"))):
            raise HTTPException(status_code=502, detail="runtime recovery binding is invalid")
    if state == "operator_completed_cleanup":
        fact = body.get("operator_completed_cleanup")
        receipt = body.get("settlement_receipt")
        try:
            observation = validate_operator_observation_record(body.get("runtime_observation"))
        except (OperatorProcessFenceContractError, TypeError, ValueError):
            raise HTTPException(status_code=502, detail="runtime completed cleanup observation is invalid") from None
        if (not isinstance(fact, dict)
                or set(fact) != {"operation_id", "process_fence_receipt_sha256", "close_receipt_sha256",
                                "runtime_ack_sha256", "original_terminal_receipt_sha256",
                                "completed_cleanup_receipt_sha256"}
                or not isinstance(receipt, dict)
                or set(receipt) != {"schema_version", "root_run_id", "sequence", "event_sha256"}
                or receipt.get("schema_version") != "agent-run-lifecycle-receipt.v1"
                or receipt.get("root_run_id") != body.get("root_run_id")
                or type(receipt.get("sequence")) is not int or receipt["sequence"] < 1
                or type(body.get("sequence")) is not int
                or body["sequence"] < receipt["sequence"]
                or body["sequence"] >= 2**63
                or not isinstance(receipt.get("event_sha256"), str)
                or re.fullmatch(r"[0-9a-f]{64}", receipt["event_sha256"]) is None
                or hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                   != fact.get("original_terminal_receipt_sha256")
                or any(not isinstance(fact.get(field), str)
                       or re.fullmatch(r"[0-9a-f]{64}", fact[field]) is None
                       for field in ("process_fence_receipt_sha256", "close_receipt_sha256",
                                     "runtime_ack_sha256", "original_terminal_receipt_sha256",
                                     "completed_cleanup_receipt_sha256"))
                or not isinstance(fact.get("operation_id"), str)
                or re.fullmatch(r"[0-9a-f]{32}", fact["operation_id"]) is None
                or observation.get("operation_id") != fact.get("operation_id")
                or observation.get("scope", {}).get("session_id") != body["session_id"]
                or observation.get("scope", {}).get("trace_id") != body["trace_id"]
                or observation.get("scope", {}).get("owner_principal") != body["owner_principal"]
                or observation.get("scope", {}).get("workspace_id") != body["workspace_id"]
                or observation.get("scope", {}).get("root_run_id") != body["root_run_id"]
                or observation.get("scope", {}).get("runtime_boot_id") != body["previous_boot_id"]
                or observation.get("operator_completed_cleanup", {}).get("receipt_sha256")
                    != fact.get("completed_cleanup_receipt_sha256")
                or observation.get("operator_completed_cleanup", {}).get("original_terminal_receipt_sha256")
                    != fact.get("original_terminal_receipt_sha256")
                or observation.get("close_receipt_sha256") != fact.get("close_receipt_sha256")
                or observation.get("process_fence_receipt_sha256")
                    != fact.get("process_fence_receipt_sha256")
                or _operator_fence_digest(observation.get("runtime_ack")) != fact.get("runtime_ack_sha256")
                or body.get("superseded_terminal") is not None):
            raise HTTPException(status_code=502, detail="runtime completed cleanup binding is invalid")
    if state == "operator_cleanup_handoff_confirmed":
        try:
            request = validate_process_fence_handoff_request(body["handoff_request"])
            handoff = request["handoff"]
            observation = validate_process_fence_handoff_observation(
                body["runtime_observation"], handoff=handoff)
        except (OperatorProcessFenceContractError, TypeError, ValueError):
            raise HTTPException(status_code=502, detail="runtime cleanup handoff binding is invalid") from None
        fact = body["operator_completed_cleanup"]
        receipt = body["settlement_receipt"]
        expected_scope = handoff["scope"]
        if (handoff["operation_id"] != fact.get("operation_id")
                or handoff["process_fence_receipt_sha256"] != fact.get("process_fence_receipt_sha256")
                or handoff["close_receipt_sha256"] != fact.get("close_receipt_sha256")
                or handoff["terminal_receipt_sha256"] != fact.get("original_terminal_receipt_sha256")
                or request["close_receipt"]["operator_completed_cleanup"]["receipt_sha256"]
                    != fact.get("completed_cleanup_receipt_sha256")
                or _operator_fence_digest(observation) != fact.get("runtime_ack_sha256")
                or (expected_scope.get("session_id"), expected_scope.get("trace_id"),
                    expected_scope.get("owner_principal"), expected_scope.get("workspace_id"),
                    expected_scope.get("root_run_id"), expected_scope.get("runtime_boot_id"))
                   != (body["session_id"], body["trace_id"], body["owner_principal"],
                       body["workspace_id"], body["root_run_id"], body["previous_boot_id"])
                or body.get("previous_authority_epoch")
                    != request["close_receipt"]["authority"]["previous_epoch"]
                or body.get("sequence") != 344
                or not isinstance(receipt, dict)
                or receipt.get("schema_version") != "agent-run-lifecycle-receipt.v1"
                or receipt.get("root_run_id") != body["root_run_id"]
                or receipt.get("sequence") != 344
                or receipt.get("event_sha256") != "0763e967f42dc958edbf3fb832b1dc5f84b4dfc2455cc4a774debc763fe45e1e"
                or hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                    != handoff["terminal_receipt_sha256"]
                or body.get("superseded_terminal") is not None):
            raise HTTPException(status_code=502, detail="runtime cleanup handoff facts changed")
    if state == "operator_failed_terminal" and (
            type(operator_interruption["sequence"]) is not int
            or operator_interruption["sequence"] < 1
            or any(not isinstance(operator_interruption[field], str)
                   or re.fullmatch(r"[0-9a-f]{64}", operator_interruption[field]) is None
                   for field in ("event_sha256", "failed_terminal_receipt_sha256"))
            or body.get("superseded_terminal") is not None):
        raise HTTPException(status_code=502, detail="runtime failed-terminal recovery is invalid")
    if state in {"operator_interrupted", "operator_failed_terminal"}:
        superseded = body.get("superseded_terminal")
        if superseded is not None and (
                not isinstance(superseded, dict)
                or set(superseded) != {"schema_version", "root_run_id", "sequence",
                                       "event_sha256", "receipt_sha256"}
                or superseded.get("schema_version") != "byq-runtime-superseded-terminal.v1"
                or superseded.get("root_run_id") != body["root_run_id"]
                or type(superseded.get("sequence")) is not int or superseded["sequence"] < 1
                or any(not isinstance(superseded.get(field), str)
                       or re.fullmatch(r"[0-9a-f]{64}", superseded[field]) is None
                       for field in ("event_sha256", "receipt_sha256"))):
            raise HTTPException(status_code=502, detail="runtime recovery binding is invalid")
    return body


def _verify_operator_interrupted_recovery_binding(
    binding: dict[str, object], session: ProductSession,
) -> dict[str, object]:
    roots = _runtime_root_rows(session)
    matched = [row for row in roots if row["root_run_id"] == binding["root_run_id"]]
    if len(matched) != 1:
        _raise_agent_session_interrupted()
    row = matched[0]
    operator_fence = row.get("operator_process_fence")
    completed_cleanup = binding["state"] == "operator_completed_cleanup"
    failed_terminal = binding["state"] == "operator_failed_terminal"
    recovery = binding["operator_completed_cleanup" if completed_cleanup else
                       "operator_failed_terminal" if failed_terminal else "operator_interruption"]
    expected_outcome = "completed" if completed_cleanup else "failed" if failed_terminal else "interrupted"
    settlement = binding.get("settlement_receipt")
    observation = binding.get("runtime_observation") if completed_cleanup else None
    completed_fact = observation.get("operator_completed_cleanup") if isinstance(observation, dict) else None
    if (not isinstance(operator_fence, dict)
            or row.get("status") != expected_outcome
            or row.get("authority_status") != "closed"
            or (completed_cleanup and (
                not isinstance(settlement, dict)
                or settlement.get("schema_version") != "agent-run-lifecycle-receipt.v1"
                or settlement.get("root_run_id") != binding["root_run_id"]
                or settlement.get("sequence") != row.get("terminal_sequence")
                or settlement.get("event_sha256") != row.get("terminal_event_sha256")
                or row.get("terminal_unknown_claim_count") != 0
                or hashlib.sha256(json.dumps(settlement, sort_keys=True,
                    separators=(",", ":")).encode()).hexdigest()
                    != recovery.get("original_terminal_receipt_sha256")
                or operator_fence.get("original_terminal_receipt_sha256")
                    != recovery.get("original_terminal_receipt_sha256")
                or operator_fence.get("operator_completed_cleanup_receipt_sha256")
                    != recovery.get("completed_cleanup_receipt_sha256")))
            or (failed_terminal and (row.get("terminal_sequence") != recovery.get("sequence")
                or row.get("terminal_event_sha256") != recovery.get("event_sha256")
                or operator_fence.get("operator_failed_terminal_receipt_sha256")
                   != recovery.get("failed_terminal_receipt_sha256")))
            or (not failed_terminal and not completed_cleanup and (row.get("terminal_sequence") is not None
                or row.get("terminal_event_sha256") is not None))
            or operator_fence.get("outcome") != expected_outcome
            or operator_fence.get("operation_id") != recovery.get("operation_id")
            or operator_fence.get("process_fence_receipt_sha256")
                != recovery.get("process_fence_receipt_sha256")
            or operator_fence.get("close_receipt_sha256") != recovery.get("close_receipt_sha256")
            or operator_fence.get("runtime_ack_sha256") != recovery.get("runtime_ack_sha256")
            or operator_fence.get("superseded_terminal") != binding.get("superseded_terminal")
            or (completed_cleanup and (
                operator_fence.get("runtime_ack_sha256") != recovery.get("runtime_ack_sha256")
                or operator_fence.get("close_receipt_sha256") != recovery.get("close_receipt_sha256")
                or operator_fence.get("process_fence_receipt_sha256")
                    != recovery.get("process_fence_receipt_sha256")
                or not isinstance(observation, dict)
                or not isinstance(completed_fact, dict)
                or operator_fence.get("scope") != observation.get("scope")
                or observation.get("scope", {}).get("session_id") != session.session_id
                or observation.get("scope", {}).get("trace_id") != session.trace_id
                or observation.get("scope", {}).get("owner_principal") != session.principal.subject
                or observation.get("scope", {}).get("workspace_id") != session.workspace_id
                or observation.get("scope", {}).get("root_run_id") != binding.get("root_run_id")
                or observation.get("scope", {}).get("runtime_boot_id") != binding.get("previous_boot_id")
                or operator_fence.get("terminal_acp_ingress_sequence")
                    != completed_fact.get("terminal_acp_ingress_sequence")
                or operator_fence.get("terminal_acp_ingress_sha256")
                    != completed_fact.get("terminal_acp_ingress_sha256")
                or operator_fence.get("terminal_unknown_claim_count") != 0
                or operator_fence.get("terminal_unknown_claims_sha256")
                    != completed_fact.get("terminal_unknown_claims_sha256")
                or completed_fact.get("terminal_unknown_claim_count") != 0
                or _operator_fence_digest(observation.get("runtime_ack"))
                    != operator_fence.get("runtime_ack_sha256")))):
        _raise_agent_session_interrupted()
    return binding


def _verify_operator_handoff_recovery_binding(
    binding: dict[str, object], session: ProductSession,
) -> dict[str, object]:
    roots = _runtime_root_rows(session)
    matched = [row for row in roots if row["root_run_id"] == binding["root_run_id"]]
    if len(matched) != 1:
        _raise_agent_session_interrupted()
    row = matched[0]
    fence = row.get("operator_process_fence")
    try:
        request = validate_process_fence_handoff_request(binding["handoff_request"])
        handoff = request["handoff"]
        completed = request["close_receipt"]["operator_completed_cleanup"]
        observation = validate_process_fence_handoff_observation(binding["runtime_observation"], handoff=handoff)
        confirmation = validate_process_fence_handoff_confirmation(
            fence["handoff_confirmation"], handoff=handoff) if isinstance(fence, dict) else None
    except (OperatorProcessFenceContractError, KeyError, TypeError, ValueError):
        _raise_agent_session_interrupted()
    receipt = binding["settlement_receipt"]
    fact = binding["operator_completed_cleanup"]
    if (row.get("status") != "completed" or row.get("authority_status") != "closed"
            or row.get("terminal_unknown_claim_count") != 0
            or row.get("terminal_sequence") != receipt.get("sequence")
            or row.get("terminal_event_sha256") != receipt.get("event_sha256")
            or row.get("terminal_acp_ingress_sequence") != completed["terminal_acp_ingress_sequence"]
            or row.get("terminal_acp_ingress_sha256") != completed["terminal_acp_ingress_sha256"]
            or row.get("terminal_unknown_claim_count") != completed["terminal_unknown_claim_count"]
            or row.get("terminal_unknown_claims_sha256") != completed["terminal_unknown_claims_sha256"]
            or not isinstance(fence, dict)
            or not isinstance(confirmation, dict)
            or fence.get("outcome") != "completed"
            or fence.get("operation_id") != handoff["operation_id"]
            or fence.get("scope") != handoff["scope"]
            or fence.get("handoff") != handoff
            or fence.get("close_receipt") != request["close_receipt"]
            or fence.get("runtime_observation") != observation
            or fence.get("handoff_receipt_sha256") != handoff["handoff_sha256"]
            or fence.get("proof_receipt_sha256") != handoff["proof_receipt_sha256"]
            or fence.get("process_fence_receipt_sha256") != handoff["process_fence_receipt_sha256"]
            or fence.get("original_terminal_receipt_sha256") != handoff["terminal_receipt_sha256"]
            or fence.get("operator_completed_cleanup_receipt_sha256") != completed["receipt_sha256"]
            or fence.get("ack_receipt_sha256") != confirmation.get("receipt_sha256")
            or confirmation.get("runtime_observation") != observation
            or fact.get("operation_id") != handoff["operation_id"]
            or fact.get("process_fence_receipt_sha256") != handoff["process_fence_receipt_sha256"]
            or hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                != handoff["terminal_receipt_sha256"]):
        _raise_agent_session_interrupted()
    return binding


def _verify_settled_recovery_binding(
    binding: dict[str, object], session: ProductSession,
) -> dict[str, object]:
    if binding.get("state") == "local_validation_handoff_confirmed":
        roots = _runtime_root_rows(session)
        matched = [row for row in roots if row["root_run_id"] == binding["root_run_id"]]
        local = matched[0].get("local_validation") if len(matched) == 1 else None
        if (not isinstance(local, dict)
                or local.get("final_receipt") != binding.get("final_receipt")
                or local.get("runtime_observation") != binding.get("runtime_observation")
                or local.get("confirmation_receipt") != binding.get("confirmation_receipt")
                or local.get("handoff_receipt") != binding.get("handoff")):
            _raise_agent_session_interrupted()
        try:
            final = validate_local_validation_final_receipt(local["final_receipt"])
            handoff = validate_local_validation_handoff(binding["handoff"], final_receipt=final)
            observation = validate_local_validation_handoff_observation(local["runtime_observation"])
            confirmation = validate_local_validation_backend_confirmation(local["confirmation_receipt"])
        except (OperatorProcessFenceContractError, TypeError, ValueError):
            _raise_agent_session_interrupted()
        row = matched[0]
        terminal = final["terminal_event_receipt"]
        if (handoff != binding.get("handoff")
                or observation["ack_intent"]["handoff"] != handoff
                or confirmation["handoff"] != handoff
                or confirmation["runtime_observation"] != observation
                or row.get("authority_status") != "closed"
                or row.get("status") != "completed"
                or row.get("terminal_sequence") != terminal["sequence"]
                or row.get("terminal_event_sha256") != terminal["event_sha256"]
                or row.get("terminal_acp_ingress_sequence") != final["terminal_acp_ingress_sequence"]
                or row.get("terminal_acp_ingress_sha256") != final["terminal_acp_ingress_sha256"]
                or row.get("terminal_unknown_claim_count") != final["terminal_unknown_claim_count"]
                or row.get("terminal_unknown_claims_sha256") != final["terminal_unknown_claims_sha256"]):
            _raise_agent_session_interrupted()
        return terminal
    if binding.get("state") == "local_validation_ack_released":
        roots = _runtime_root_rows(session)
        matched = [row for row in roots if row["root_run_id"] == binding["root_run_id"]]
        local = matched[0].get("local_validation") if len(matched) == 1 else None
        if (not isinstance(local, dict)
                or local.get("final_receipt") != binding.get("final_receipt")
                or local.get("runtime_observation") != binding.get("runtime_observation")
                or local.get("confirmation_receipt") != binding.get("confirmation_receipt")
                or local.get("handoff_receipt") is not None
                or local.get("runtime_observation") is None
                or local.get("confirmation_receipt") is None):
            _raise_agent_session_interrupted()
        final = validate_local_validation_final_receipt(local["final_receipt"])
        observation = validate_local_validation_release_observation(local["runtime_observation"])
        confirmation = validate_local_validation_backend_confirmation(local["confirmation_receipt"])
        receipt = final["terminal_event_receipt"]
        row = matched[0]
        if (observation["ack_intent"]["final_receipt"] != final
                or confirmation["runtime_observation"] != observation
                or confirmation["final_receipt_sha256"] != final["receipt_sha256"]
                or row.get("authority_status") != "closed"
                or row.get("status") not in {"completed", "failed", "cancelled", "interrupted"}
                or row.get("terminal_sequence") != receipt["sequence"]
                or row.get("terminal_event_sha256") != receipt["event_sha256"]
                or row.get("terminal_acp_ingress_sequence") != final["terminal_acp_ingress_sequence"]
                or row.get("terminal_acp_ingress_sha256") != final["terminal_acp_ingress_sha256"]
                or row.get("terminal_unknown_claim_count") != final["terminal_unknown_claim_count"]
                or row.get("terminal_unknown_claims_sha256") != final["terminal_unknown_claims_sha256"]):
            _raise_agent_session_interrupted()
        return receipt
    receipt = binding["settlement_receipt"]
    roots = _runtime_root_rows(session)
    matched = [row for row in roots if row["root_run_id"] == binding["root_run_id"]]
    snapshot = matched[0] if len(matched) == 1 else {}
    if (len(matched) != 1 or snapshot["authority_status"] != "closed"
            or matched[0]["status"] not in {"completed", "failed", "cancelled", "interrupted"}
            or matched[0]["terminal_sequence"] != receipt["sequence"]
            or matched[0]["terminal_event_sha256"] != receipt["event_sha256"]
            or type(snapshot.get("terminal_acp_ingress_sequence")) is not int
            or not isinstance(snapshot.get("terminal_acp_ingress_sha256"), str)
            or snapshot.get("terminal_unknown_claim_count") != 0
            or not isinstance(snapshot.get("terminal_unknown_claims_sha256"), str)):
        _raise_agent_session_interrupted()
    return receipt


def _closed_before_adapter_ack_receipt(
    binding: dict[str, object], session: ProductSession,
) -> dict[str, object] | None:
    """Recover a Backend-closed ACP root whose Adapter lost its terminal ACK."""
    if binding.get("state") == "local_validation_ack_released":
        return _verify_settled_recovery_binding(binding, session)
    roots = _runtime_root_rows(session)
    matched = [row for row in roots if row["root_run_id"] == binding["root_run_id"]]
    if len(matched) != 1:
        _raise_agent_session_interrupted()
    row = matched[0]
    if row["status"] == "active" and row["authority_status"] != "closed":
        return None
    if (row["authority_status"] != "closed"
            or row["status"] not in {"completed", "failed", "cancelled", "interrupted"}
            or type(row.get("terminal_acp_ingress_sequence")) is not int
            or not isinstance(row.get("terminal_acp_ingress_sha256"), str)
            or row.get("terminal_unknown_claim_count") != 0
            or not isinstance(row.get("terminal_unknown_claims_sha256"), str)):
        _raise_agent_session_interrupted()
    matches: list[dict[str, object]] = []
    for event in _runtime_events(trace_store.read(session.session_id), session.session_id, session.trace_id):
        lifecycle = project_lifecycle_event(event, session.session_id, session.trace_id)
        if (lifecycle is not None and lifecycle["outcome"] != "active"
                and lifecycle["root_run_id"] == binding["root_run_id"]):
            matches.append(lifecycle)
    if len(matches) != 1 or matches[0]["outcome"] != row["status"]:
        _raise_agent_session_interrupted()
    receipt = lifecycle_receipt(matches[0])
    if (receipt["sequence"] != row["terminal_sequence"]
            or receipt["event_sha256"] != row["terminal_event_sha256"]):
        _raise_agent_session_interrupted()
    return receipt


def _transfer_runtime_root_authority(
    session: ProductSession, binding: dict[str, object],
) -> dict[str, object]:
    snapshot = _runtime_authority_snapshot()
    boot_id = snapshot.get("boot_id")
    authority_epoch = snapshot.get("authority_epoch")
    if (snapshot.get("ready") is not True or not _valid_runtime_boot_id(boot_id)
            or type(authority_epoch) is not int or authority_epoch < 1
            or binding.get("previous_boot_id") == boot_id):
        raise HTTPException(status_code=503, detail="runtime recovery authority is unavailable")
    token = os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN", "")
    if not token:
        raise HTTPException(status_code=503, detail="runtime recovery authority is unavailable")
    headers = {
        "Authorization": f"Bearer {token}",
        "x-byq-owner-principal": session.principal.subject,
        "x-byq-workspace-id": session.workspace_id,
        "x-byq-session-id": session.session_id,
        "x-byq-trace-id": session.trace_id,
    }
    payload = {
        "schema_version": RUNTIME_ROOT_TRANSFER_SCHEMA,
        "previous_boot_id": binding["previous_boot_id"],
        "previous_authority_epoch": binding["previous_authority_epoch"],
        "boot_id": boot_id,
        "authority_epoch": authority_epoch,
    }
    try:
        response = httpx.post(
            f"{BACKEND_URL}/internal/runtime-authority/roots/{binding['root_run_id']}/transfer",
            json=payload, headers=headers, timeout=5.0,
        )
        response.raise_for_status()
        body = response.json()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {404, 409}:
            _raise_agent_session_interrupted()
        raise HTTPException(status_code=503, detail="runtime recovery authority is unavailable") from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="runtime recovery authority is unavailable") from exc
    receipt = body.get("receipt") if isinstance(body, dict) else None
    if (not isinstance(body, dict) or set(body) != {"receipt"}
            or not isinstance(receipt, dict)
            or set(receipt) != {"schema_version", "root_run_id", "previous_boot_id",
                                "previous_authority_epoch", "boot_id", "authority_epoch", "status"}
            or receipt.get("schema_version") != RUNTIME_ROOT_TRANSFER_RECEIPT_SCHEMA
            or receipt.get("root_run_id") != binding["root_run_id"]
            or receipt.get("previous_boot_id") != binding["previous_boot_id"]
            or receipt.get("previous_authority_epoch") != binding["previous_authority_epoch"]
            or receipt.get("boot_id") != boot_id or receipt.get("authority_epoch") != authority_epoch
            or receipt.get("status") != "transferred"):
        raise HTTPException(status_code=503, detail="runtime recovery authority is unavailable")
    return receipt


def _initial_runtime_sequence(session_id: str, binding_sequence: int = 0) -> int:
    events = trace_store.read(session_id)
    persisted = max((event["sequence"] for event in events), default=0)
    return max(persisted, binding_sequence)


def _replacement_terminal_proof(
    session: ProductSession, roots: list[dict[str, object]],
) -> dict[str, object]:
    """Correlate the complete ordinary root ledger with the private BYQ trace."""
    def blocked() -> None:
        _raise_agent_session_interrupted()

    if not roots:
        blocked()
    indexed = {row["root_run_id"]: row for row in roots}
    if len(indexed) != len(roots):
        blocked()
    for row in roots:
        # Special proofs have their own handoff paths. A missing ACP snapshot
        # cannot establish that all tool outcomes are known.
        if (row.get("authority_status") != "closed"
                or row.get("status") not in {"completed", "failed"}
                or row.get("operator_process_fence") is not None
                or "local_validation" in row or "local_validation_pre_ack" in row
                or type(row.get("terminal_sequence")) is not int
                or row["terminal_sequence"] < 1
                or not isinstance(row.get("terminal_event_sha256"), str)
                or re.fullmatch(r"[0-9a-f]{64}", row["terminal_event_sha256"]) is None
                or type(row.get("terminal_acp_ingress_sequence")) is not int
                or row["terminal_acp_ingress_sequence"] < 0
                or not isinstance(row.get("terminal_acp_ingress_sha256"), str)
                or re.fullmatch(r"[0-9a-f]{64}", row["terminal_acp_ingress_sha256"]) is None
                or type(row.get("terminal_unknown_claim_count")) is not int
                or row["terminal_unknown_claim_count"] != 0
                or not isinstance(row.get("terminal_unknown_claims_sha256"), str)
                or re.fullmatch(r"[0-9a-f]{64}", row["terminal_unknown_claims_sha256"]) is None):
            blocked()
    events = trace_store.read(session.session_id)
    terminals: dict[str, dict] = {}
    previous = 0
    for event in events:
        sequence = event.get("sequence")
        if (event.get("session_id") != session.session_id or event.get("trace_id") != session.trace_id
                or type(sequence) is not int or sequence != previous + 1):
            blocked()
        previous = sequence
        kind = event.get("kind")
        if kind == "session.reattached":
            payload = event.get("payload")
            root_id = payload.get("root_run_id") if isinstance(payload, dict) else None
            if (event.get("source") != "runtime-adapter" or not isinstance(root_id, str)
                    or root_id not in terminals):
                blocked()
            receipt_hash = hashlib.sha256(json.dumps(
                terminals[root_id], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if (payload.get("settlement_receipt_sha256") != receipt_hash
                    or payload.get("prior_sequence") != sequence - 1):
                blocked()
        if kind == "session.prompt.accepted":
            payload = event.get("payload")
            if (event.get("source") != "runtime-adapter" or not isinstance(payload, dict)
                    or not isinstance(payload.get("run_id"), str)
                    or payload["run_id"] not in indexed or payload["run_id"] in terminals):
                blocked()
        if kind in {"session.result.discarded", "session.cancelled"}:
            blocked()
        try:
            lifecycle = project_lifecycle_event(event, session.session_id, session.trace_id)
        except (TypeError, ValueError):
            blocked()
        if lifecycle is None:
            # An idle Runtime release is not a business terminal.
            if (kind == "session.closed" and event.get("source") == "runtime-adapter"
                    and event.get("payload") in ({"reason": "released"}, {"reason": "adapter-shutdown"})):
                continue
            if kind in {"session.started", "session.result", "session.failed", "session.cancelled",
                        "session.closed", "agent.run.registration"}:
                blocked()
            continue
        root_id = lifecycle["root_run_id"]
        if root_id not in indexed or root_id in terminals:
            blocked()
        if lifecycle["outcome"] == "active":
            continue
        receipt = lifecycle_receipt(lifecycle)
        row = indexed[root_id]
        if (row["status"] != lifecycle["outcome"] or row["terminal_sequence"] != receipt["sequence"]
                or row["terminal_event_sha256"] != receipt["event_sha256"]):
            blocked()
        terminals[root_id] = receipt
    if set(terminals) != set(indexed):
        blocked()
    latest_sequence = max(receipt["sequence"] for receipt in terminals.values())
    latest = [receipt for receipt in terminals.values() if receipt["sequence"] == latest_sequence]
    if len(latest) != 1 or latest_sequence > previous:
        blocked()
    receipt = latest[0]
    return {"owner_principal": session.principal.subject, "workspace_id": session.workspace_id,
            "trace_id": session.trace_id, "root_run_id": receipt["root_run_id"],
            "sequence": receipt["sequence"], "event_sha256": receipt["event_sha256"], "trace_tail": previous}


def _request_replacement_binding(
    session: ProductSession, roots: list[dict[str, object]], *, ready_research: dict | None = None,
) -> dict[str, object]:
    proof = _replacement_terminal_proof(session, roots)
    if ready_research is not None:
        _validated_research_data_continuation(ready_research, {
            "owner": session.principal.subject, "workspace_id": session.workspace_id,
            "conversation_id": session.conversation_id, "session_id": session.session_id,
            "trace_id": session.trace_id,
        })
        if (ready_research.get("status") != "waiting"
                or ready_research.get("reason") != "verified_data_ready"
                or not isinstance(ready_research.get("ready_input_sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", ready_research["ready_input_sha256"])
                or ready_research.get("predecessor_root_id", ready_research["source_root_id"]) != proof["root_run_id"]
                or not _has_research_continuation_source(session, ready_research)):
            _raise_agent_session_interrupted()
    token = os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN", "")
    if not token:
        raise HTTPException(status_code=503, detail="runtime recovery authority is unavailable")
    try:
        response = httpx.post(
            f"{RUNTIME_ADAPTER_URL}/internal/runtime/sessions/{session.session_id}/replacement-binding",
            json=proof, headers={"Authorization": f"Bearer {token}"}, timeout=5.0,
        )
        response.raise_for_status()
        body = response.json()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {404, 409}:
            _raise_agent_session_interrupted()
        raise HTTPException(status_code=503, detail="runtime recovery authority is unavailable") from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="runtime recovery authority is unavailable") from exc
    binding = _validate_recovery_binding(body, session)
    expected_receipt = {"schema_version": "agent-run-lifecycle-receipt.v1",
                        "root_run_id": proof["root_run_id"], "sequence": proof["sequence"],
                        "event_sha256": proof["event_sha256"]}
    if (binding.get("state") != "settled" or binding.get("root_run_id") != proof["root_run_id"]
            or binding.get("sequence") != proof["trace_tail"]
            or binding.get("settlement_receipt") != expected_receipt
            or _replacement_terminal_proof(session, _runtime_root_rows(session)) != proof):
        _raise_agent_session_interrupted()
    return binding


def _append_and_ack_recovery_boundary(
    session: ProductSession, runtime_reply: dict[str, object],
    receipt: dict[str, object] | None, binding: dict[str, object] | None = None,
) -> dict[str, object]:
    boundary = runtime_reply.get("recovery_boundary")
    if boundary is None:
        return runtime_reply
    if binding is None:
        binding = _validate_recovery_binding(_adapter_get(
            f"/internal/runtime/sessions/{session.session_id}/recovery-binding", timeout=5.0), session)
    if (not isinstance(boundary, dict) or binding.get("state") != "settled"
            or not isinstance(binding.get("settlement_receipt"), dict)
            or (receipt is not None and receipt != binding.get("settlement_receipt"))
            or type(runtime_reply.get("sequence")) is not int
            or runtime_reply["sequence"] != boundary.get("next_sequence")):
        raise HTTPException(status_code=502, detail="runtime recovery boundary is invalid")
    prior_boundary = binding.get("recovery_boundary")
    if boundary.get("runtime_boot_id") != runtime_reply.get("boot_id"):
        # The previous Runtime may have persisted the event without finishing
        # its handoff. Append only the exact stored event under current authority.
        authority = _runtime_authority_snapshot()
        event_epoch = boundary.get("runtime_authority_epoch")
        current_epoch = authority.get("authority_epoch")
        previous_epoch = binding.get("previous_authority_epoch")
        same_original_boot = boundary.get("runtime_boot_id") == binding.get("previous_boot_id")
        if (prior_boundary != boundary or authority.get("ready") is not True
                or authority.get("boot_id") != runtime_reply.get("boot_id")
                or not _valid_runtime_boot_id(runtime_reply.get("boot_id"))
                or type(event_epoch) is not int or type(current_epoch) is not int
                or type(previous_epoch) is not int or not previous_epoch <= event_epoch < current_epoch
                or same_original_boot != (event_epoch == previous_epoch)):
            raise HTTPException(status_code=502, detail="runtime recovery boundary is invalid")
        if receipt is None:
            _verify_settled_recovery_binding(_validate_recovery_binding(binding, session), session)
    if prior_boundary is None:
        binding = _validate_recovery_binding({**binding, "recovery_boundary": boundary}, session)
    elif prior_boundary == boundary:
        binding = _validate_recovery_binding(binding, session)
    elif isinstance(prior_boundary, dict) and prior_boundary.get("state") == "acknowledged":
        binding = _validate_recovery_binding(binding, session)
        if (boundary.get("state") != "pending"
                or boundary.get("binding_sequence") != binding.get("sequence")
                or boundary.get("previous_boot_id") != binding.get("previous_boot_id")
                or boundary.get("previous_authority_epoch") != binding.get("previous_authority_epoch")):
            raise HTTPException(status_code=502, detail="runtime recovery boundary changed")
        latest = _validate_recovery_binding(_adapter_get(
            f"/internal/runtime/sessions/{session.session_id}/recovery-binding", timeout=5.0), session)
        stable_fields = (
            "schema_version", "state", "session_id", "trace_id", "owner_principal",
            "workspace_id", "root_run_id", "previous_boot_id", "previous_authority_epoch",
            "settlement_receipt",
        )
        if (any(latest.get(field) != binding.get(field) for field in stable_fields)
                or latest.get("sequence") != boundary.get("binding_sequence")
                or latest.get("recovery_boundary") != boundary):
            raise HTTPException(status_code=502, detail="runtime recovery boundary changed")
        binding = latest
    else:
        raise HTTPException(status_code=502, detail="runtime recovery boundary changed")
    receipt = binding["settlement_receipt"]
    try:
        event_raw = base64.b64decode(boundary["event_json_b64"], validate=True)
        event = json.loads(event_raw.decode("utf-8"))
    except (KeyError, TypeError, ValueError, UnicodeError):
        raise HTTPException(status_code=502, detail="runtime recovery boundary is invalid") from None
    if (hashlib.sha256(event_raw).hexdigest() != boundary.get("event_sha256")
            or json.dumps(event, sort_keys=True, separators=(",", ":")).encode() != event_raw
            or event.get("session_id") != session.session_id
            or event.get("trace_id") != session.trace_id
            or event.get("sequence") != boundary.get("next_sequence")
            or event.get("kind") != "session.reattached"):
        raise HTTPException(status_code=502, detail="runtime recovery boundary changed")
    try:
        trace_store.append(event)
    except (TraceConflict, ValueError):
        raise HTTPException(status_code=503, detail="durable recovery trace boundary conflicts") from None
    acknowledged = _adapter_post(
        f"/internal/runtime/sessions/{session.session_id}/recover",
        payload={"receipt": receipt, "initial_sequence": boundary["next_sequence"],
                 "trace_tail": boundary["next_sequence"],
                 "boundary_ack_sha256": boundary["event_sha256"]},
        timeout=20.0,
    )
    if (acknowledged.get("session_id") != session.session_id
            or acknowledged.get("trace_id") != session.trace_id
            or acknowledged.get("boot_id") != runtime_reply.get("boot_id")
            or acknowledged.get("sequence") != boundary["next_sequence"]
            or acknowledged.get("recovery_boundary") != {**boundary, "state": "acknowledged"}):
        raise HTTPException(status_code=502, detail="runtime recovery boundary ACK is invalid")
    return acknowledged


def _restore_product_session(
    conversation_id: str, principal: Principal, workspace_id: str, *, force_recovery: bool = False,
    required_recovery_state: str | tuple[str, ...] | None = None,
    ready_research: dict | None = None,
    observe_live: tuple[str, str, str] | None = None,
) -> ProductSession:
    body = _catalog_request("GET", f"/v1/product/conversations/{conversation_id}", principal, workspace_id)
    conversation = body.get("conversation")
    if not isinstance(conversation, dict) or conversation.get("status") != "active":
        raise HTTPException(status_code=404, detail="product session not found")
    if conversation.get("execution_state") == "isolated":
        # The public history remains readable, including after a Gateway restart.
        # Its active catalog status does not authorize runtime reattachment.
        _raise_agent_session_interrupted()
    if conversation.get("execution_state") is not None:
        _raise_agent_session_interrupted()
    session = ProductSession(
        conversation_id=str(conversation["conversation_id"]),
        session_id=str(conversation["runtime_session_id"]),
        trace_id=str(conversation["trace_id"]),
        principal=principal,
        workspace_id=workspace_id,
    )
    if observe_live and (session.session_id, session.trace_id) != observe_live[:2]:
        raise ValueError("research observer catalog mismatch")
    trace_events = trace_store.read(session.session_id)
    trace_tail = max((event["sequence"] for event in trace_events), default=0)
    initial_sequence = max(trace_tail, 0)
    try:
        if force_recovery:
            raise HTTPException(status_code=404, detail="cached runtime session belongs to an old Adapter boot")
        attached = _adapter_post(
            "/internal/runtime/sessions",
            payload={
                "session_id": session.session_id,
                "trace_id": session.trace_id,
                "workspace_id": session.workspace_id,
                "owner_principal": session.principal.subject,
                "initial_sequence": initial_sequence,
                "attach_live_only": True,
            },
        )
        if observe_live:
            if attached.get("boot_id") != observe_live[2] or attached.get("recovery_boundary") is not None:
                raise ValueError("research observer is not on the original live boot")
        else:
            attached = _append_and_ack_recovery_boundary(session, attached, None)
        live_tail = max((event["sequence"] for event in trace_store.read(session.session_id)), default=0)
        # Only a verified live observer may catch up via the original replay
        # stream. Other attachment paths still require an exact cursor match.
        if (type(attached.get("sequence")) is not int or attached["sequence"] < live_tail
                or (not observe_live and attached["sequence"] != live_tail)):
            raise HTTPException(status_code=503, detail="live Runtime sequence is not projected")
        session.boot_id = _adopt_runtime_session_boot(attached)
    except HTTPException as exc:
        if observe_live:
            raise
        if _is_lost_runtime_session(exc):
            fresh_shell = False
            try:
                binding_reply = _adapter_get(
                    f"/internal/runtime/sessions/{session.session_id}/recovery-binding", timeout=5.0,
                )
            except HTTPException as binding_error:
                product_error = _product_session_conflict(binding_error, message_saved=False)
                if product_error is not None:
                    raise product_error from None
                if binding_error.status_code != 404:
                    raise
                # Only an unclaimed ADR-0119 event may seek a settled
                # replacement. Reconciliation must never create a fresh shell.
                if required_recovery_state is not None and not (
                        required_recovery_state == "settled" and ready_research is not None):
                    raise HTTPException(status_code=503, detail="business root recovery is unavailable") from binding_error
                roots = _runtime_root_rows(session)
                if roots:
                    binding_reply = _request_replacement_binding(session, roots, ready_research=ready_research)
                elif required_recovery_state is not None:
                    _raise_agent_session_interrupted()
                else:
                    # A ledger/trace disagreement is not an unbound session.
                    if any(event.get("trace_id") != session.trace_id
                           or event.get("session_id") != session.session_id
                           or event.get("kind") in {"session.started", "session.result", "session.failed",
                               "session.cancelled", "session.result.discarded", "agent.run.registration",
                               "session.prompt.accepted", "session.reattached"}
                           or (event.get("kind") == "session.closed"
                               and event.get("payload") not in ({"reason": "released"},
                                                                {"reason": "adapter-shutdown"}))
                           for event in trace_store.read(session.session_id)):
                        _raise_agent_session_interrupted()
                    # An unbound conversation may create an idle shell. A
                    # historical root must use the authenticated replacement path.
                    attached = _adapter_post(
                        "/internal/runtime/sessions",
                        payload={
                            "session_id": session.session_id,
                            "trace_id": session.trace_id,
                            "workspace_id": session.workspace_id,
                            "owner_principal": session.principal.subject,
                            "initial_sequence": initial_sequence,
                        },
                    )
                    session.boot_id = _adopt_runtime_session_boot(attached)
                    fresh_shell = True
            if not fresh_shell:
                binding = _validate_recovery_binding(binding_reply, session)
                expected_recovery_states = (
                    (required_recovery_state,) if isinstance(required_recovery_state, str)
                    else required_recovery_state)
                if (expected_recovery_states is not None
                        and binding["state"] not in expected_recovery_states):
                    raise HTTPException(status_code=503, detail="business root recovery is unavailable")
                if binding["state"] == "local_validation_ack_released":
                    _verify_settled_recovery_binding(binding, session)
                    # This local proof closes the old Root; it is never a
                    # replay receipt for a child lost across Adapter boots.
                    _raise_agent_session_interrupted()
                if binding["state"] == "local_validation_handoff_confirmed":
                    _verify_settled_recovery_binding(binding, session)
                    # The immutable local confirmation authorizes only a fresh
                    # idle Runtime record; it cannot replay the old native run.
                    recovery_receipt = binding
                    initial_sequence = _initial_runtime_sequence(session.session_id, binding["sequence"])
                    trace_tail = max((event["sequence"] for event in trace_store.read(session.session_id)), default=0)
                else:
                    initial_sequence = _initial_runtime_sequence(session.session_id, binding["sequence"])
                    trace_tail = max((event["sequence"] for event in trace_store.read(session.session_id)), default=0)
                if binding["state"] == "local_validation_handoff_confirmed":
                    pass
                elif binding["state"] in {"operator_interrupted", "operator_failed_terminal",
                                         "operator_completed_cleanup", "operator_cleanup_handoff_confirmed"}:
                    # This distinct receipt authorizes only a fresh idle Adapter
                    # session after Backend confirms the exact protected proof/ACK
                    # projection. It is never an ordinary terminal ACK or old-child
                    # resume receipt.
                    recovery_receipt = (_verify_operator_handoff_recovery_binding(binding, session)
                        if binding["state"] == "operator_cleanup_handoff_confirmed"
                        else _verify_operator_interrupted_recovery_binding(binding, session))
                elif binding["state"] == "transfer_required":
                    recovery_receipt = _closed_before_adapter_ack_receipt(binding, session)
                    if recovery_receipt is None:
                        try:
                            recovery_receipt = _transfer_runtime_root_authority(session, binding)
                        except ProductError as transfer_error:
                            if transfer_error.status_code != 409:
                                raise
                            recovery_receipt = _closed_before_adapter_ack_receipt(binding, session)
                            if recovery_receipt is None:
                                raise transfer_error
                else:
                    recovery_receipt = _verify_settled_recovery_binding(binding, session)
                recovered = _adapter_post(
                    f"/internal/runtime/sessions/{session.session_id}/recover",
                    payload={"receipt": recovery_receipt, "initial_sequence": initial_sequence,
                             "trace_tail": trace_tail},
                    timeout=20.0,
                )
                if (recovered.get("session_id") != session.session_id
                        or recovered.get("trace_id") != session.trace_id
                        or recovered.get("status") != "idle"
                        or recovered.get("active_prompt") is not False
                        or recovered.get("continuity") != "reattached"
                        or recovered.get("resumed_from_run_id") != (
                            binding["root_run_id"] if recovery_receipt.get("status") == "transferred" else None)):
                    raise HTTPException(status_code=502, detail="runtime recovery receipt is invalid")
                recovered = _append_and_ack_recovery_boundary(
                    session, recovered, recovery_receipt, binding)
                session.boot_id = _adopt_runtime_session_boot(recovered)
        else:
            raise
    try:
        product_sessions.add(session)
    except RuntimeError:
        existing = product_sessions.get_owned(conversation_id, principal)
        if (existing.workspace_id != workspace_id or existing.session_id != session.session_id
                or existing.trace_id != session.trace_id or existing.boot_id != session.boot_id):
            raise HTTPException(status_code=409, detail="product session binding changed") from None
        return existing
    trace_store.reopen(session.session_id)
    _start_trace_collector(session)
    return session


def _conversation_context(value: object, *, required: dict | None = None) -> list[ConversationContextMessage]:
    """Bound a transcript that already contains only completed public turns."""

    if not isinstance(value, list):
        return []
    # The catalog accepts a 12k question, while each context entry allows
    # 6k. Reserve adjacent fragments of the same original before selecting
    # recent history. No additional user message is submitted or persisted.
    reserved: list[ConversationContextMessage] = []
    if required is not None:
        text = required["content"]
        limit = MAX_REHYDRATION_MESSAGE_CHARS
        reserved = [{"role": "user", "content": text[i:i + limit]} for i in range(0, len(text), limit)]
        if (len(text) > MAX_REHYDRATION_TOTAL_CHARS or len(reserved) > MAX_REHYDRATION_MESSAGES
                or any(not part["content"].strip() for part in reserved)):
            _raise_agent_session_interrupted()
    total = sum(len(part["content"]) for part in reserved)
    selected: list[ConversationContextMessage] = []
    for item in reversed(value):
        if not isinstance(item, dict):
            continue
        if item is required:
            selected.extend(reversed(reserved))
            reserved = []
            continue
        role = item.get("role")
        content = item.get("content")
        if role not in {"user", "assistant"} or not isinstance(content, str) or not content.strip():
            continue
        bounded = content[:MAX_REHYDRATION_MESSAGE_CHARS]
        if (len(selected) + len(reserved) >= MAX_REHYDRATION_MESSAGES
                or total + len(bounded) > MAX_REHYDRATION_TOTAL_CHARS):
            selected.extend(reversed(reserved))
            break
        selected.append({"role": role, "content": bounded})
        total += len(bounded)
    return list(reversed(selected))


_FAILED_OR_CANCELLED_TERMINALS = {
    "session.failed", "session.cancelled", "session.closed",
}
_SHORT_CONTINUATIONS = frozenset({
    "继续", "继续吧", "请继续", "继续处理", "接着做", "接着研究", "重试", "再试一次",
    "continue", "continue please", "please continue", "go on", "retry", "try again",
})
_CONTINUATION_PUNCTUATION = "。！!？?.,，；;"


def _event_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _runtime_events(events: object, session_id: str, trace_id: str) -> list[dict[str, object]]:
    if not isinstance(events, list):
        return []
    return sorted((event for event in events if isinstance(event, dict)
                   and event.get("session_id") == session_id
                   and event.get("trace_id") == trace_id
                   and event.get("source") == "runtime-adapter"
                   and type(event.get("sequence")) is int),
                  key=lambda event: event["sequence"])


def _attested_runtime_events(events: list[dict[str, object]], session: ProductSession) -> list[dict[str, object]]:
    """Use trace only to correlate public output; Backend DB owns terminal truth."""
    terminals = {"session.result", "session.failed", "session.cancelled", "session.closed"}
    if not any(event.get("kind") in terminals for event in events):
        return events
    try:
        indexed: dict[str, dict[str, object]] = {}
        for row in _runtime_root_rows(session):
            if row["root_run_id"] in indexed:
                raise ValueError("invalid business root status row")
            indexed[row["root_run_id"]] = row
        attested: list[dict[str, object]] = []
        for event in events:
            if event.get("kind") not in terminals:
                attested.append(event)
                continue
            lifecycle = project_lifecycle_event(event, session.session_id, session.trace_id)
            if lifecycle is None:
                continue
            receipt = lifecycle_receipt(lifecycle)
            row = indexed.get(lifecycle["root_run_id"])
            operator_fence = row.get("operator_process_fence") if row is not None else None
            if operator_fence is not None:
                superseded = operator_fence["superseded_terminal"]
                if (operator_fence["outcome"] == "failed"
                        and event.get("kind") == "session.failed"
                        and row["terminal_sequence"] == receipt["sequence"]
                        and row["terminal_event_sha256"] == receipt["event_sha256"]):
                    # Keep the genuine failed event in public history; exclude
                    # the old failed prompt from fresh native model context.
                    continue
                receipt_sha256 = hashlib.sha256(json.dumps(
                    receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                if (event.get("kind") == "session.failed"
                        and isinstance(superseded, dict)
                        and superseded.get("root_run_id") == lifecycle["root_run_id"]
                        and superseded.get("sequence") == receipt["sequence"]
                        and superseded.get("event_sha256") == receipt["event_sha256"]
                        and superseded.get("receipt_sha256") == receipt_sha256):
                    # The original failed event remains in TraceStore/public history.
                    # It is omitted only from trusted completed-turn context.
                    continue
                if (event.get("kind") == "session.result"
                        and lifecycle.get("outcome") == "completed"
                        and row is not None
                        and row.get("root_run_id") == lifecycle.get("root_run_id")
                        and row.get("status") == "completed"
                        and row.get("authority_status") == "closed"
                        and row.get("terminal_unknown_claim_count") == 0
                        and row.get("terminal_sequence") == receipt.get("sequence")
                        and row.get("terminal_event_sha256") == receipt.get("event_sha256")
                        and operator_fence.get("outcome") == "completed"
                        and operator_fence.get("ack_status") == "confirmed"
                        and operator_fence.get("slot_release_status") == "released"
                        and operator_fence.get("superseded_terminal") is None
                        and receipt_sha256 == operator_fence.get("original_terminal_receipt_sha256")):
                    attested.append(event)
                    continue
                raise ValueError("operator interruption does not supersede this terminal event")
            if (row is None or row["status"] != lifecycle["outcome"]
                    or row["authority_status"] != "closed"
                    or row["terminal_sequence"] != receipt["sequence"]
                    or row["terminal_event_sha256"] != receipt["event_sha256"]):
                raise ValueError("business root terminal is not confirmed")
            attested.append(event)
    except (RuntimeError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="business root completion is unavailable") from exc
    return attested


def _successful_public_answers(
    events: list[dict[str, object]], session_id: str, trace_id: str,
) -> list[tuple[dict[str, object], dict[str, object]]]:
    """Pair public answer events with their completed root start events."""
    context = {"session_id": session_id, "trace_id": trace_id}
    successful: list[tuple[dict[str, object], dict[str, object]]] = []
    current_start: dict[str, object] | None = None
    current_answers: list[dict[str, object]] = []
    for event in events:
        kind = event.get("kind")
        if kind == "session.started":
            current_start = event
            current_answers = []
        elif kind == "agent.output.delta":
            answer = answer_delivery._project(event, context)
            if answer is not None and current_start is not None:
                current_answers.append(answer)
        elif kind in {
            "session.result", "session.failed", "session.cancelled", "session.result.discarded",
        }:
            start_payload = current_start.get("payload") if current_start is not None else None
            terminal_payload = event.get("payload")
            run_id = start_payload.get("run_id") if isinstance(start_payload, dict) else None
            if (kind == "session.result" and isinstance(start_payload, dict)
                    and isinstance(terminal_payload, dict)
                    and isinstance(run_id, str) and run_id
                    and run_id == terminal_payload.get("run_id")):
                successful.extend((current_start, answer) for answer in current_answers)
            current_start = None
            current_answers = []
    return successful


def _completed_public_messages(
    messages: object, events: object, session_id: str, trace_id: str,
) -> list[dict[str, object]]:
    """Select completed public rows without inventing a user for automatic roots."""
    if not isinstance(messages, list):
        return []
    owned = _runtime_events(events, session_id, trace_id)
    completed_answers = _successful_public_answers(owned, session_id, trace_id)
    by_workflow_sequence = {
        answer.get("sequence"): (start, answer)
        for start, answer in completed_answers
    }
    public = [message for message in messages if isinstance(message, dict)
              and message.get("role") in {"user", "assistant"}
              and isinstance(message.get("content"), str)
              and type(message.get("sequence")) is int]
    accepted: dict[str, list[dict]] = {}
    first_acceptance = None
    for event in owned:
        if event.get("kind") != "session.prompt.accepted":
            continue
        if first_acceptance is None:
            first_acceptance = event["sequence"]
        payload = event.get("payload")
        if isinstance(payload, dict) and isinstance(payload.get("run_id"), str):
            accepted.setdefault(payload["run_id"], []).append(event)
    # A completed preparation can have no assistant output until a later
    # automatic root. Retain its exact question across both roots.
    starts = {}
    completions = {}
    for event in owned:
        payload = event.get("payload")
        if not isinstance(payload, dict) or not isinstance(payload.get("run_id"), str):
            continue
        root = payload["run_id"]
        if event["kind"] == "session.started":
            starts.setdefault(root, []).append(event["sequence"])
        elif event["kind"] == "session.result":
            completions.setdefault(root, []).append(event["sequence"])
    originals = {}
    for root, bindings in accepted.items():
        if (len(bindings) != 1 or len(starts.get(root, [])) != 1 or len(completions.get(root, [])) != 1
                or not starts[root][0] < bindings[0]["sequence"] < completions[root][0]):
            continue
        intake = bindings[0]["payload"]
        matches = [row for row in public if row["role"] == "user"
                   and row.get("message_id") == intake.get("message_id")
                   and isinstance(row.get("message_id"), str)
                   and hashlib.sha256(row["content"].encode()).hexdigest() == intake.get("content_sha256")]
        if len(matches) == 1:
            originals[root] = matches[0]
    selected = {row["sequence"]: row for row in originals.values()}
    # Receipt order, not the time of an HTTP retry, determines which
    # question a completed answer belongs to.
    input_sequences = {row["message_id"]: row["sequence"] for row in originals.values()}
    reply_order = {}
    for message in public:
        if message.get("role") != "assistant":
            continue
        workflow_sequence = message.get("workflow_sequence")
        if type(workflow_sequence) is not int:
            continue
        run = by_workflow_sequence.get(workflow_sequence)
        if run is None:
            continue
        start, answer = run
        if message.get("content", "").strip() != answer.get("content"):
            continue
        # Prefer the durable intake receipt over wall-clock ordering. Once
        # intake receipts exist, a root without one may be an automatic update.
        root = start["payload"]["run_id"]
        if root in accepted:
            if (root in originals and originals[root]["sequence"] < message["sequence"]
                    and accepted[root][0]["sequence"] < workflow_sequence):
                selected[message["sequence"]] = message
                reply_order[message["sequence"]] = (originals[root]["sequence"], workflow_sequence)
            continue
        if message.get("reply_to_message_id") is not None:
            anchor = message["reply_to_message_id"]
            if not isinstance(anchor, str) or anchor not in input_sequences:
                continue
            reply_order[message["sequence"]] = (input_sequences[anchor], workflow_sequence)
            selected[message["sequence"]] = message
            continue
        if first_acceptance is not None and start["sequence"] > first_acceptance:
            selected[message["sequence"]] = message
            continue
        start_time = _event_time(start.get("timestamp"))
        if start_time is None:
            continue
        previous_terminals = [event for event in owned
                              if event["sequence"] < start["sequence"] and event.get("kind") in {
                                  "session.result", "session.failed", "session.cancelled",
                                  "session.closed", "session.result.discarded",
                              }]
        previous_time = (_event_time(previous_terminals[-1].get("timestamp"))
                         if previous_terminals else None)
        if previous_terminals and (previous_time is None or previous_time > start_time):
            continue  # An invalid interval cannot authorize inferred user history.
        user_messages = [candidate for candidate in public if candidate.get("role") == "user"
                         and candidate["sequence"] < message["sequence"]
                         and (created := _event_time(candidate.get("created_at"))) is not None
                         and created <= start_time
                         and (previous_time is None or created > previous_time)]
        if user_messages:
            user = max(user_messages, key=lambda candidate: candidate["sequence"])
            selected[user["sequence"]] = user
        # A completed automatic update remains an assistant message. The caller
        # attests exact root completion in Backend and matches this durable row
        # to its normalized answer; this selection grants no business authority.
        selected[message["sequence"]] = message
    return [selected[sequence] for sequence in sorted(
        selected, key=lambda sequence: reply_order.get(sequence, (sequence, 0)))]


def _reject_ambiguous_continuation_after_failure(
    events: list[dict[str, object]], session_id: str, trace_id: str, content: str,
) -> None:
    normalized = content.strip().rstrip(_CONTINUATION_PUNCTUATION).casefold()
    if normalized not in _SHORT_CONTINUATIONS:
        return
    terminals = [event for event in _runtime_events(events, session_id, trace_id) if event.get("kind") in {
        "session.result", *_FAILED_OR_CANCELLED_TERMINALS,
    }]
    if terminals and terminals[-1].get("kind") in _FAILED_OR_CANCELLED_TERMINALS:
        raise ProductError(
            409,
            "agent_instruction_required",
            "请明确重述本次要执行的具体指令；上一次 Agent 回合失败或已取消，系统没有自动重试。",
        )


def _product_session(request: Request, session_id: str) -> ProductSession:
    principal, workspace_id = _trusted_request_identity(request)
    return _owned_product_session(principal, workspace_id, session_id)


def _owned_product_session(principal: Principal, workspace_id: str, session_id: str) -> ProductSession:
    # This gate covers ordinary Product cache lookup/restoration only. Direct
    # continuation observers and force+required-state recovery retain their
    # explicit proof paths and do not reuse this cache shortcut.
    with product_sessions.restore_gate(principal.subject, workspace_id, session_id):
        try:
            session = product_sessions.get_owned(session_id, principal)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            session = _restore_product_session(session_id, principal, workspace_id)
        else:
            snapshot = _runtime_authority_snapshot()
            if snapshot.get("ready") is not True or not _valid_runtime_boot_id(snapshot.get("boot_id")):
                raise HTTPException(status_code=503, detail="Agent runtime authority is not ready")
            if session.boot_id == snapshot["boot_id"] and session.workspace_id == workspace_id:
                return session
            # A cached Gateway binding belongs to a superseded Adapter boot (or a
            # different active Workspace context). Remove only the local binding; the
            # owner-scoped restore path must obtain exact Backend proof before it can
            # adopt the new Adapter boot.
            previous_boot_id = session.boot_id
            product_sessions.remove_owned(session_id, principal)
            session = _restore_product_session(
                session_id, principal, workspace_id,
                force_recovery=previous_boot_id != snapshot["boot_id"],
            )
        if session.principal.subject != principal.subject or session.workspace_id != workspace_id:
            raise HTTPException(status_code=404, detail="product session not found")
        return session


def _adopt_runtime_session_boot(reply: object) -> str:
    boot_id = reply.get("boot_id") if isinstance(reply, dict) else None
    snapshot = _runtime_authority_snapshot()
    if (not _valid_runtime_boot_id(boot_id) or snapshot.get("ready") is not True
            or boot_id != snapshot.get("boot_id")):
        _set_runtime_authority_state(ready=False)
        raise HTTPException(status_code=503, detail="runtime session boot does not match Backend authority")
    return boot_id


_LOST_RUNTIME_SESSION_MARKER = "BYQ runtime session was interrupted"
_FAILED_RUNTIME_SESSION_MARKER = "BYQ runtime session failed; start a new Agent session"


def _is_lost_runtime_session(error: HTTPException) -> bool:
    detail = getattr(error, "adapter_conflict_detail", "")
    return error.status_code == 404 or (
        error.status_code == 409 and isinstance(detail, str)
        and _LOST_RUNTIME_SESSION_MARKER in detail
    )


def _product_session_conflict(error: HTTPException, *, message_saved: bool) -> ProductError | None:
    """Expose only exact, known Runtime conflicts without private binding details."""
    if error.status_code != 409:
        return None
    detail = getattr(error, "adapter_conflict_detail", None)
    if not isinstance(detail, str):
        return None
    saved = "消息已保存。" if message_saved else "本次输入尚未提交。"
    if detail in {"workspace has an unsettled Agent turn", "workspace Agent execution slot is busy"}:
        return ProductError(409, "agent_workspace_busy",
                            saved + "工作区有轮次正在执行或等待结算，请稍后手动操作。")
    if detail == "workspace Agent execution requires reconciliation":
        return ProductError(409, "agent_workspace_reconciliation_required",
                            saved + "工作区运行状态尚待核验，请稍后查看状态，勿重复发送。")
    if detail in {"ACP recovery is blocked by unconfirmed process cleanup",
                  "ACP recovery is blocked until prior process exit is confirmed",
                  "session isolated after verified interruption"}:
        return ProductError(409, "agent_session_recovery_blocked",
                            saved + "当前会话无法安全接续，历史仍可查看。核实业务状态后可新建会话。")
    return None


def _raise_agent_session_interrupted() -> None:
    raise ProductError(
        409,
        "agent_session_interrupted",
        "This Agent session was interrupted when its runtime process ended. Start a new Agent session and query durable BYQ Jobs by job_id to continue.",
    )


def _raise_agent_session_failed() -> None:
    raise ProductError(
        409,
        "agent_session_failed",
        "This Agent session failed. Start a new Agent session and query durable BYQ Jobs by job_id to continue.",
    )


class PublicAnswerPending(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=503, detail="previous public answer persistence is pending")


def _runtime_conversation_payload(
    session: ProductSession, *, current_message: str | None = None, research_source: dict | None = None,
) -> dict[str, object]:
    """Fresh, bounded completed Product transcript for one newly admitted root."""
    catalog = _catalog_request("GET", f"/v1/product/conversations/{session.conversation_id}",
                               session.principal, session.workspace_id)
    if not isinstance(catalog.get("messages"), list):
        raise HTTPException(status_code=502, detail="conversation history projection is unavailable")
    events = trace_store.read(session.session_id)
    owned = _attested_runtime_events(
        _runtime_events(events, session.session_id, session.trace_id), session,
    )
    if current_message is not None:
        _reject_ambiguous_continuation_after_failure(
            owned, session.session_id, session.trace_id, current_message,
        )
    messages = catalog["messages"]
    for _start, answer in _successful_public_answers(owned, session.session_id, session.trace_id):
        if not any(isinstance(message, dict) and message.get("role") == "assistant"
                   and message.get("workflow_sequence") == answer.get("sequence")
                   and isinstance(message.get("content"), str)
                   and message["content"].strip() == answer.get("content")
                   for message in messages):
            raise PublicAnswerPending()
    public_messages = _completed_public_messages(
        messages, owned, session.session_id, session.trace_id,
    )
    if research_source is not None:
        # A successful preparation can finish without an assistant answer.
        # Rehydrate its actual accepted question before claiming the one-shot
        # event, even if the ordinary transcript window would omit it.
        root = research_source["source_root_id"]
        source = [row for row in public_messages if row["role"] == "user"
                  and row.get("message_id") == research_source["source_message_id"]
                  and hashlib.sha256(row["content"].encode()).hexdigest() == research_source["source_message_sha256"]]
        if (len(source) != 1 or not source[0]["content"].strip()
                or not any(e["kind"] == "session.prompt.accepted" and e["payload"].get("run_id") == root
                           and e["payload"].get("message_id") == research_source["source_message_id"]
                           and e["payload"].get("content_sha256") == research_source["source_message_sha256"]
                           for e in owned)):
            _raise_agent_session_interrupted()
        original = source[0]
        # The original user must be the last user, including after concurrent
        # catalog changes. Backend claim repeats this check transactionally.
        if any(isinstance(row, dict) and row.get("role") == "user"
               and (type(row.get("sequence")) is not int or row["sequence"] > original["sequence"])
               for row in messages):
            _raise_agent_session_interrupted()
        return {"conversation_context": _conversation_context(public_messages, required=original)}
    return {"conversation_context": _conversation_context(public_messages)}


TRANSIENT_ROOT_CONFLICTS = (
    "previous runtime process cleanup is not complete",
    "previous turn domain cleanup is not yet acknowledged",
    "new root requires a fresh public conversation projection",
    "session closed during initialization",
    "is still initializing",
    "cannot accept a prompt in state running",
)


def _transient_root_conflict(error: HTTPException) -> bool:
    detail = getattr(error, "adapter_conflict_detail", None)
    return isinstance(detail, str) and any(marker in detail for marker in TRANSIENT_ROOT_CONFLICTS)


def continue_approval_conversation(
    request: Request, conversation_id: str, approval_id: str, decision: str, action: str,
) -> dict[str, str]:
    try:
        with chat_admission():
            if action == "byq_ml_training_create" and decision == "approved":
                try:
                    headers = _trusted_agent_headers(request)
                    owner = headers["x-byq-owner-principal"]
                    workspace = headers["x-byq-workspace-id"]
                    body = _catalog_request("GET", f"/v1/product/conversations/{conversation_id}",
                                            Principal(subject=owner), workspace)
                    conversation = body.get("conversation")
                    if not isinstance(conversation, dict) or conversation.get("conversation_id") != conversation_id:
                        return {"status": "queued"}
                    context = dict(owner=owner, workspace_id=workspace, conversation_id=conversation_id,
                                   session_id=conversation.get("runtime_session_id"), trace_id=conversation.get("trace_id"))
                    return _dispatch_approved_training(context, approval_id)
                except (ProductError, HTTPException, ValueError, OSError):
                    # The decision is durable. Only the registered timer may
                    # reconcile it, never fall back to a model prompt.
                    return {"status": "queued"}
            try:
                require_runtime_authority()
            except HTTPException:
                return {"status": "queued"}
            return _continue_approval_conversation(request, conversation_id, approval_id, decision, action)
    except AdmissionClosed:
        # The decision endpoint already durably queued the continuation. Do not
        # claim it, erase the decision, or manufacture a submitted model turn.
        return {"status": "queued"}


def _approval_instruction(approval_id, decision, action):
    return (
        "BYQ trusted approval continuation. "
        f"The human decision for {approval_id} is {decision}. "
        + ("Register this new root as ml_researcher. Read byq_agent_approval_get for the exact "
           "approval and use only its frozen training submission preview. "
           if action == "byq_ml_training_create" else "")
        + "Re-read this exact approval through BeyondQuant MCP and re-check current domain state. "
        + (
            f"First execute the already approved action {action}; use its exact bound resource, "
            "do not request approval for the same action again, avoid duplicate writes, and report "
            "the authoritative domain outcome before proceeding. "
            "If approval was requested before the action was ever submitted, the action is not yet "
            "executed: submit it now with its original idempotency key. The original-key lookup "
            "recovers an execution whose response was not observed; an absent receipt is not proof "
            "that an unexecuted approved action was already performed. "
            "Then re-read the original research task through BeyondQuant MCP, using only the "
            "exact task/artifact lineage of this approval and the original conversation goal. "
            "Never substitute the latest task or infer missing bindings. Review the full objective, "
            "completed evidence and remaining steps; one approved action does not complete the mission. "
            "This approval grants no authority for other consequential actions or extra background turns. "
            "Request a separate approval when the next action requires it. If an outcome is unknown, "
            "reconcile the exact original operation before any retry. "
            "Before ending, persist task progress through the existing MCP contract when the task "
            "binding is confirmed, and report completed work, the next action and any blocker. "
            "Do not claim a job is running without its authoritative job identity, or promise automatic "
            "continuation without a confirmed queued delivery and valid task continuation permission. "
            "If no task binding or execution permission is available, explain what is missing; "
            "do not manufacture completion or start another turn."
            if decision == "approved"
            else "Do not execute the rejected action; explain the rejection briefly and offer a safe next step."
        )
    )


def _training_service_headers(headers):
    from .product_api import GATEWAY_SERVICE_TOKEN, PRODUCT_TOKEN
    if (not GATEWAY_SERVICE_TOKEN or len(GATEWAY_SERVICE_TOKEN.encode()) < 32
            or GATEWAY_SERVICE_TOKEN in {PRODUCT_TOKEN, os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN")}):
        raise ProductError(503, "product_service_unavailable", "训练续接身份不可用。")
    return {**headers, "authorization": f"Bearer {GATEWAY_SERVICE_TOKEN}"}


def _confirm_training_receipt(headers, approval_id, attempt, receipt):
    body = {"status": "submitted", "expected_attempt": attempt, "continuation_root_id": receipt["run_id"]}
    trusted_headers = _training_service_headers(headers)
    return _backend_request(
        "POST", f"/v1/agents/approvals/{approval_id}/continuation", body, headers=trusted_headers,
    )


def _training_dispatch_state(session_id, approval_id, instruction):
    """Read an existing legacy claim without ever preparing a new model turn."""
    key = f"approval-continuation-{approval_id}"
    try:
        response = httpx.request("GET",
            f"{RUNTIME_ADAPTER_URL}/internal/runtime/sessions/{session_id}/prompts/reconcile",
            params={"idempotency_key": key, "content_sha256": hashlib.sha256(instruction.encode()).hexdigest()},
            timeout=3.0)
        response.raise_for_status()
        body = response.json()
        if isinstance(body, dict) and body.get("schema_version") == "prompt-receipt.v1":
            if body.get("state") == "prepared" and "run_id" not in body:
                return body
            if body.get("state") == "accepted" and _valid_prompt_run_id(body.get("run_id")):
                return body
    except (httpx.HTTPError, ValueError):
        pass
    return None


def _dispatch_approved_training(context, approval_id):
    if task_continuation_delivery.pending_cancel(context) is not None:
        return {"status": "queued"}
    result = _backend_request("POST", "/internal/acp/approved-training/dispatch", {
        "approval_id": approval_id, "conversation_id": context["conversation_id"],
        "owner_principal": context["owner"], "workspace_id": context["workspace_id"],
        "session_id": context["session_id"], "trace_id": context["trace_id"],
    }, headers=_training_service_headers({}))
    state = result.get("state")
    run = result.get("training_run_id")
    if state == "submitted" and isinstance(run, str) and run.strip():
        return {"status": "submitted"}
    if state == "blocked":
        return {"status": "blocked"}
    return {"status": "queued" if state == "pending" else "outcome_unknown"}


def _recover_training_approval(context, claim):
    approval_id = claim["approval_id"]
    attempt = claim["continuation_attempt"]
    if (type(attempt) is not int or attempt < 0 or not isinstance(approval_id, str)
            or not re.fullmatch(r"agent_approval_[0-9a-f]{32}", approval_id)):
        return
    if not attempt:
        with chat_admission():
            return _dispatch_approved_training(context, approval_id)
    # A pre-upgrade model dispatch might have reached the provider. Only
    # reconcile its original ACK. Never turn it into a new business command.
    headers = _training_service_headers({
        "x-byq-workspace-id": context["workspace_id"], "x-byq-owner-principal": context["owner"],
        "x-byq-actor-principal": context["owner"], "x-byq-session-id": context["session_id"],
        "x-byq-trace-id": context["trace_id"], "x-byq-dsh-run-id": "browser",
    })
    instruction = _approval_instruction(approval_id, "approved", "byq_ml_training_create")
    receipt = _training_dispatch_state(context["session_id"], approval_id, instruction)
    if receipt is not None and receipt["state"] == "accepted":
        _confirm_training_receipt(headers, approval_id, attempt, receipt)


def _continue_approval_conversation(
    request: Request, conversation_id: str, approval_id: str, decision: str, action: str,
) -> dict[str, str]:
    """Submit one server-owned continuation turn for a durable approval decision."""
    headers = _trusted_agent_headers(request)
    claim_attempt: int | None = None

    def mark(status: str, receipt=None) -> dict[str, object]:
        body = {"status": status, **({"expected_attempt": claim_attempt} if status != "submitting" else {})}
        return _backend_request(
            "POST", f"/v1/agents/approvals/{approval_id}/continuation", body, headers=headers,
        )

    instruction = _approval_instruction(approval_id, decision, action)
    claim = mark("submitting").get("approval")
    if not isinstance(claim, dict):
        return {"status": "failed"}
    if claim.get("continuation_changed") is not True:
        return {"status": str(claim.get("continuation_status") or "failed")}
    claim_attempt = claim.get("continuation_attempt")
    if type(claim_attempt) is not int or claim_attempt < 1:
        # An old or malformed Backend cannot provide a trustworthy claim.
        # Fail closed before submitting a model turn.
        return {"status": "failed"}

    prompt_attempted = False
    try:
        session = _product_session(request, conversation_id)
    except (ProductError, HTTPException):
        # The runtime session may have disappeared while this approval waited
        # for a human decision. No prompt was attempted, so close this claimed
        # continuation attempt without trying to recreate the Product session.
        mark("failed")
        return {"status": "failed"}

    try:
        _require_session_runtime_authority(session)
        require_runtime_authority()
        _require_session_runtime_authority(session)

        def continuation_payload() -> dict[str, object]:
            return {"content": instruction, "require_model_key": True,
                    "idempotency_key": f"approval-continuation-{approval_id}",
                    **_runtime_conversation_payload(session)}

        payload = continuation_payload()
        receipt = None
        conflict: HTTPException | None = None
        # A new DSH root can briefly reject its first prompt while the previous
        # root's process is still being released. The same original idempotency
        # key is reused, so a bounded retry cannot execute the turn twice.
        for delay in (0.0, 0.5, 1.0, 2.0, 3.0, 4.0, 5.0):
            if delay:
                time.sleep(delay)
            try:
                prompt_attempted = True
                receipt = _adapter_post(
                    f"/internal/runtime/sessions/{session.session_id}/prompt", payload=payload, timeout=5.0)
                break
            except HTTPException as exc:
                if _is_lost_runtime_session(exc):
                    mark("failed")
                    return {"status": "failed"}
                if exc.status_code == 409 and _transient_root_conflict(exc):
                    conflict = exc
                    continue
                raise
        if receipt is None:
            if conflict is not None:
                raise conflict
            raise HTTPException(status_code=502, detail="continuation prompt was not accepted")
        if not isinstance(receipt, dict) or receipt.get("accepted") is not True or not _valid_prompt_run_id(receipt.get("run_id")):
            raise HTTPException(status_code=502, detail="continuation receipt is unconfirmed")
    except HTTPException as error:
        state = "outcome_unknown" if (prompt_attempted and error.status_code >= 500
                                      and not isinstance(error, PromptAdmissionRejected)) else "failed"
        if prompt_attempted and state == "outcome_unknown" and (recovered := _adapter_prompt_receipt(
                session.session_id, str(payload["idempotency_key"]), instruction)) is not None:
            confirmed = mark("submitted", recovered).get("approval")
            return {"status": str(confirmed.get("continuation_status") if isinstance(confirmed, dict) else "outcome_unknown")}
        mark(state)
        return {"status": state}
    marked = mark("submitted", receipt).get("approval")
    return {
        "status": str(marked.get("continuation_status") if isinstance(marked, dict) else "submitted")
    }


@app.post("/v1/agent/sessions", status_code=201,
          dependencies=[Depends(require_chat_admission), Depends(require_runtime_authority)])
def create_product_session(request: Request) -> dict[str, object]:
    principal, workspace_id = _trusted_request_identity(request)
    session_id = f"byq-session-{uuid.uuid4().hex}"
    trace_id = f"byq-trace-{uuid.uuid4().hex}"
    body = _adapter_post(
        "/internal/runtime/sessions",
        payload={"session_id": session_id, "trace_id": trace_id,
                 "workspace_id": workspace_id, "owner_principal": principal.subject},
    )
    try:
        boot_id = _adopt_runtime_session_boot(body)
    except HTTPException:
        try:
            _adapter_post(f"/internal/runtime/sessions/{session_id}/release", timeout=5.0)
        except HTTPException:
            pass
        raise
    try:
        catalog = _catalog_request(
            "POST", "/v1/product/conversations", principal, workspace_id,
            payload={"runtime_session_id": session_id, "trace_id": trace_id},
        )
        conversation = catalog.get("conversation")
        if not isinstance(conversation, dict):
            raise HTTPException(status_code=502, detail="conversation catalog returned an invalid response")
    except Exception:
        # Runtime processes are ephemeral and must not leak when the durable
        # Product catalog transaction fails after process creation.
        try:
            _adapter_post(f"/internal/runtime/sessions/{session_id}/release", timeout=5.0)
        except HTTPException:
            pass
        raise
    session = ProductSession(
        conversation_id=str(conversation["conversation_id"]),
        session_id=session_id,
        trace_id=trace_id,
        principal=principal,
        workspace_id=workspace_id,
        boot_id=boot_id,
    )
    product_sessions.add(session)
    _start_trace_collector(session)
    return {
        "session_id": session.conversation_id,
        "trace_id": trace_id,
        "title": conversation.get("title"),
        "status": conversation.get("status", body.get("status", "ready")),
        # ADR-0079 R2: framework-neutral continuity, never a DSH/process schema.
        "continuity": body.get("continuity"),
    }


def _verified_public_runtime_boot() -> str | None:
    """Read current process and Backend authority before claiming Agent liveness."""
    cached = _runtime_authority_snapshot()
    if cached.get("ready") is not True or not _valid_runtime_boot_id(cached.get("boot_id")):
        return None
    try:
        adapter_boot = _adapter_authority()["boot_id"]
        backend = _backend_runtime_authority_request("GET", "/internal/runtime-authority/current")
        _validate_runtime_authority_current(backend, adapter_boot, cached.get("authority_epoch"))
    except (RuntimeError, KeyError, TypeError, ValueError):
        return None
    return adapter_boot if adapter_boot == cached["boot_id"] else None


def _conversation_hard_terminal(events: object, runtime_session_id: str,
                                trace_id: str, conversation_status: object = None) -> str | None:
    """Project only a durable conversation end or a normalized hard cancel.

    Reuses the ``session_containment`` ownership rules: an event must match the
    exact ``runtime_session_id`` and ``trace_id`` and carry a normalized
    ``runtime-adapter``/``byq-domain`` source. A missing identifier, a raw DSH
    event or a raw model event is never a source. ADR-0093 requires BYQ's durable
    closed state to end a conversation; no ``session.closed`` trace event alone
    proves it. A normal ``session.result`` or a soft cancel does not end a
    conversation; a hard cancel remains terminal.
    """
    if conversation_status == "closed":
        return "closed"
    if not runtime_session_id or not trace_id:
        return None
    terminal: str | None = None
    for event in containment_owned(events, runtime_session_id, trace_id):
        kind = event.get("kind")
        if kind == "session.cancelled":
            payload = event.get("payload")
            if isinstance(payload, dict) and payload.get("mode") == "hard":
                terminal = "cancelled"
    return terminal


def _conversation_public_trace_events(
    events: object, runtime_session_id: str, trace_id: str, conversation_status: object,
) -> list[dict]:
    """Project close events only when the owner-scoped catalog proves an end.

    Runtime teardown events are not BYQ conversation lifecycle evidence. In an
    active or archived conversation, hide every ``session.closed`` event,
    including events with a mismatched identity or raw DSH source, because the
    browser treats this kind as terminal. A durable catalog close may retain
    only a close event bound to this exact runtime session and trace from a
    normalized BYQ source. Hard-cancel events also require that exact ownership
    and source binding because the browser treats them as terminal directly.
    """
    if not isinstance(events, list):
        return []
    if not isinstance(conversation_status, str) or conversation_status not in {"active", "archived", "closed"}:
        raise HTTPException(status_code=502, detail="conversation catalog returned an invalid status")

    def is_public(event: object) -> bool:
        if not isinstance(event, dict):
            return True
        owned = (
            event.get("session_id") == runtime_session_id
            and event.get("trace_id") == trace_id
            and event.get("source") in {"runtime-adapter", "byq-domain"}
        )
        if event.get("kind") == "session.closed":
            return conversation_status == "closed" and owned
        if event.get("kind") == "session.cancelled":
            payload = event.get("payload")
            if isinstance(payload, dict) and payload.get("mode") == "hard":
                return owned
        return True

    return [event for event in events if is_public(event)]


def _conversation_status_for_runtime_session(session: ProductSession) -> object:
    """Read the current owner-scoped BYQ status before projecting a live release event."""
    body = _catalog_request(
        "GET", f"/v1/product/conversations/{session.conversation_id}",
        session.principal, session.workspace_id,
    )
    if not isinstance(body, dict):
        raise HTTPException(status_code=502, detail="conversation catalog returned an invalid response")
    conversation = body.get("conversation")
    if (not isinstance(conversation, dict)
            or conversation.get("conversation_id") != session.conversation_id
            or conversation.get("runtime_session_id") != session.session_id
            or conversation.get("trace_id") != session.trace_id):
        raise HTTPException(status_code=502, detail="conversation catalog returned an invalid response")
    return conversation.get("status")


def _public_conversation_status(conversation: dict, principal: Principal,
                                verified_boot: str | None, hard_terminal: str | None = None) -> str:
    """Only a verified current Adapter binding can support an active claim."""
    if conversation.get("execution_state") == "isolated":
        return "interrupted"
    stored = conversation.get("status")
    if stored != "active":
        return str(stored or "unknown")
    if hard_terminal is not None:
        return hard_terminal
    live = product_sessions.find_owned(str(conversation.get("conversation_id") or ""), principal)
    if (live is not None and not live.released
            and live.session_id == conversation.get("runtime_session_id")
            and live.trace_id == conversation.get("trace_id")
            and _valid_runtime_boot_id(live.boot_id)
            and verified_boot is not None):
        if live.boot_id == verified_boot:
            return "active"
        # The verified Backend boot rotation atomically revoked every active
        # root from the old boot. This classifies the Agent session only; any
        # in-flight external action retains its own unknown business outcome.
        return "interrupted"
    return "unknown"


@app.get("/v1/agent/sessions")
def list_product_sessions(
    request: Request,
    status: str = "active",
    search: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict[str, object]:
    principal, workspace_id = _trusted_request_identity(request)
    catalog = _catalog_request(
        "GET", "/v1/product/conversations", principal, workspace_id,
        params={"status": status, "search": search, "limit": limit, "offset": offset},
    )
    conversations = catalog.get("conversations", [])
    verified_boot = _verified_public_runtime_boot()
    sessions = []
    for item in conversations:
        if not isinstance(item, dict):
            continue
        hard_terminal = None
        if item.get("status") == "active":
            hard_terminal = _conversation_hard_terminal(
                trace_store.read(str(item.get("runtime_session_id") or "")),
                str(item.get("runtime_session_id") or ""), str(item.get("trace_id") or ""),
                item.get("status"))
        sessions.append({
            "session_id": item["conversation_id"],
            **({"execution_state": "isolated"} if item.get("execution_state") == "isolated" else {}),
            "trace_id": item["trace_id"],
            "title": item["title"],
            "status": _public_conversation_status(item, principal, verified_boot, hard_terminal),
            "pinned": item["pinned"],
            "message_count": item["message_count"],
            "last_message_preview": item["last_message_preview"],
            "created_at": item["created_at"],
            "updated_at": item["updated_at"],
        })
    return {"sessions": sessions, "total": catalog.get("total", 0), "limit": catalog.get("limit", limit), "offset": catalog.get("offset", offset)}


@app.get("/v1/agent/sessions/{session_id}")
def get_product_session(session_id: str, request: Request) -> dict[str, object]:
    principal, workspace_id = _trusted_request_identity(request)
    body = _catalog_request("GET", f"/v1/product/conversations/{session_id}", principal, workspace_id)
    conversation = body.get("conversation")
    if not isinstance(conversation, dict):
        raise HTTPException(status_code=502, detail="conversation catalog returned an invalid response")
    verified_boot = _verified_public_runtime_boot() if conversation.get("status") == "active" else None
    runtime_session_id = str(conversation.get("runtime_session_id", ""))
    messages = body.get("messages", [])
    persisted_answer_sequences = {
        item.get("workflow_sequence")
        for item in messages if isinstance(item, dict) and item.get("role") == "assistant"
        and isinstance(item.get("workflow_sequence"), int)
    } if isinstance(messages, list) else set()
    raw_events = trace_store.read(runtime_session_id)
    projected_events = _conversation_public_trace_events(
        raw_events, runtime_session_id, str(conversation.get("trace_id") or ""), conversation.get("status"))
    events = [
        {**event, "session_id": session_id}
        for event in projected_events
        if event["kind"] != "agent.output.delta" or event["sequence"] not in persisted_answer_sequences
    ]
    public = {
        "session_id": session_id,
        **({"execution_state": "isolated"} if conversation.get("execution_state") == "isolated" else {}),
        "trace_id": conversation.get("trace_id"),
        "title": conversation.get("title"),
        "status": _public_conversation_status(
            conversation, principal, verified_boot,
            _conversation_hard_terminal(
                raw_events, runtime_session_id, str(conversation.get("trace_id") or ""),
                conversation.get("status"))),
        "pinned": conversation.get("pinned"),
        "message_count": conversation.get("message_count"),
        "last_message_preview": conversation.get("last_message_preview"),
        "created_at": conversation.get("created_at"),
        "updated_at": conversation.get("updated_at"),
    }
    containment = _session_containment_projection(
        request,
        conversation_id=session_id,
        runtime_session_id=runtime_session_id,
        trace_id=str(conversation.get("trace_id") or ""),
        principal_subject=principal.subject,
        workspace_id=workspace_id,
        conversation=conversation,
        events=projected_events,
    )
    if public["status"] == "unknown" and containment["status"] == "active":
        containment = {**containment, "status": "unknown"}
    elif public["status"] == "interrupted" and containment["status"] == "active":
        containment = {**containment, "status": "interrupted", "loss_cause": "runtime-loss"}
    return {"conversation": public, "messages": messages, "events": events,
            "containment": containment}


@app.get("/v1/agent/sessions/{session_id}/answer-delivery")
def get_answer_delivery(session_id: str, request: Request) -> dict:
    principal, workspace_id = _trusted_request_identity(request)
    body = _catalog_request("GET", f"/v1/product/conversations/{session_id}", principal, workspace_id)
    conversation = body.get("conversation")
    if not isinstance(conversation, dict):
        raise HTTPException(status_code=502, detail="conversation catalog returned an invalid response")
    return answer_delivery.status({"conversation_id": session_id, "session_id": conversation["runtime_session_id"],
        "trace_id": conversation["trace_id"], "workspace_id": workspace_id, "owner": principal.subject})


@app.patch("/v1/agent/sessions/{session_id}")
def update_product_session(
    session_id: str,
    update: ProductSessionUpdateRequest,
    request: Request,
) -> dict[str, object]:
    principal, workspace_id = _trusted_request_identity(request)
    payload = update.model_dump(exclude_none=True)
    body = _catalog_request(
        "PATCH", f"/v1/product/conversations/{session_id}", principal, workspace_id, payload=payload
    )
    conversation = body.get("conversation")
    if not isinstance(conversation, dict):
        raise HTTPException(status_code=502, detail="conversation catalog returned an invalid response")
    return {"session": {
        "session_id": conversation["conversation_id"],
        **{key: value for key, value in conversation.items() if key not in {"conversation_id", "runtime_session_id"}},
    }}


@app.get("/v1/agent/sessions/{session_id}/retry-draft")
def get_product_retry_draft(session_id: str, request: Request, terminal_sequence: int = Query(ge=1)) -> JSONResponse:
    content, _ = _verified_retry_input(session_id, request, terminal_sequence)
    return JSONResponse({"terminal_sequence": terminal_sequence, "content": content},
                        headers={"Cache-Control": "private, no-store"})


def _verified_retry_input(session_id: str, request: Request, terminal_sequence: int,
                          *, same_session: ProductSession | None = None) -> tuple[str, int]:
    """Verify the failed root, latest user input and absence of tool effects."""
    principal, workspace_id = _trusted_request_identity(request)
    body = _catalog_request("GET", f"/v1/product/conversations/{session_id}", principal, workspace_id,
                            params={"latest_message_only": "true"})
    conversation = body.get("conversation")
    messages = body.get("messages")
    if (not isinstance(conversation, dict) or conversation.get("status") != "active"
            or not isinstance(messages, list) or not messages):
        raise _retry_draft_unavailable()
    session = ProductSession(
        conversation_id=session_id, session_id=conversation["runtime_session_id"],
        trace_id=conversation["trace_id"], principal=principal, workspace_id=workspace_id,
    )
    events = _runtime_events(trace_store.read(session.session_id), session.session_id, session.trace_id)
    boundary = [event for event in events if event["kind"] in {
        "session.started", "session.result", "session.failed", "session.cancelled",
        "session.closed", "session.result.discarded",
    }]
    # Closing an idle Runtime after the terminal does not end an active Product conversation.
    while (boundary and boundary[-1]["kind"] == "session.closed"
           and boundary[-1]["payload"] in ({"reason": "released"}, {"reason": "adapter-shutdown"})):
        boundary.pop()
    if len(boundary) < 2:
        raise _retry_draft_unavailable()
    start, failure = boundary[-2:]
    if (start["kind"] != "session.started" or failure["kind"] != "session.failed"
            or failure["sequence"] != terminal_sequence
            or failure["payload"].get("code") not in {
                "model-service-unavailable", "model-service-rate-limited", "model-initial-connection-failed",
            }):
        raise _retry_draft_unavailable()
    if same_session is not None and (
            failure["payload"]["code"] != "model-initial-connection-failed"
            or same_session.session_id != session.session_id or same_session.trace_id != session.trace_id):
        raise _retry_draft_unavailable()
    lifecycle = project_lifecycle_event(failure, session.session_id, session.trace_id)
    if lifecycle is None or lifecycle["root_run_id"] != start["payload"].get("run_id"):
        raise _retry_draft_unavailable()
    receipt = lifecycle_receipt(lifecycle)
    roots = _runtime_root_rows(session)
    root = next((item for item in roots if item["root_run_id"] == receipt["root_run_id"]), {})
    if (any(item["authority_status"] != "closed" for item in roots)
            or root.get("status") != "failed"
            or root.get("terminal_sequence") != terminal_sequence
            or root.get("terminal_event_sha256") != receipt["event_sha256"]
            or root.get("terminal_acp_ingress_sequence") != 0
            or root.get("terminal_unknown_claim_count") != 0
            or root.get("operator_process_fence") is not None
            or root.get("local_validation") is not None):
        raise _retry_draft_unavailable()
    message = messages[-1]
    if (not isinstance(message, dict) or message.get("role") != "user"
            or type(message.get("sequence")) is not int
            or message.get("sequence") != conversation.get("message_count")
            or not isinstance(message.get("message_id"), str)
            or not isinstance(message.get("content"), str) or not message["content"].strip()):
        raise _retry_draft_unavailable()
    content = message["content"]
    if content.strip().rstrip(_CONTINUATION_PUNCTUATION).casefold() in _SHORT_CONTINUATIONS:
        raise _retry_draft_unavailable()
    bindings = [event["payload"] for event in events if event["kind"] == "session.prompt.accepted"
                and start["sequence"] < event["sequence"] < terminal_sequence]
    if bindings:
        expected = {"run_id": receipt["root_run_id"], "message_id": message["message_id"],
                    "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()}
        if bindings != [expected]:
            raise _retry_draft_unavailable()
    else:
        # Older runs can use the existing exact receipt while their Runtime is live.
        prompt = _adapter_prompt_receipt(session.session_id, message["message_id"], content)
        if prompt is None or prompt["run_id"] != receipt["root_run_id"]:
            raise _retry_draft_unavailable()
    return content, message["sequence"]


def _retry_draft_unavailable() -> ProductError:
    return ProductError(409, "agent_retry_draft_unavailable",
                        "无法确认上一轮适合重试。请先查看原会话和已提交任务的状态。")


def _manual_turn_context(session: ProductSession, content: str) -> dict[str, object]:
    # A streamed answer can reach the browser before the collector commits it.
    # Retry only the read-side projection, never a user write or a prompt.
    for delay in (0.05, 0.15, 0.4, 1.0, None):
        _require_session_runtime_authority(session)
        try:
            return _runtime_conversation_payload(session, current_message=content)
        except PublicAnswerPending as exc:
            if delay is None:
                raise ProductError(503, "prompt_not_saved",
                                   "上一条回答正在保存，这条消息未发送。输入已保留，请稍后重试。") from exc
            time.sleep(delay)
    raise AssertionError("unreachable")


@app.post("/v1/agent/sessions/{session_id}/turns", status_code=202,
          dependencies=[Depends(require_chat_admission)])
def submit_product_turn(
    session_id: str,
    request: ProductPromptRequest,
    http_request: Request,
) -> dict[str, object]:
    try:
        require_runtime_authority()
        session = _product_session(http_request, session_id)
        transcript_payload = _manual_turn_context(session, request.content)
    except HTTPException as exc:
        # Authority and restoration both precede the catalog write. A 503
        # from prompt dispatch below cannot establish that nothing was saved.
        if exc.status_code == 503 and exc.detail in (
            "product model is unavailable", "Agent runtime authority is not ready",
            "Agent session authority is not current",
        ):
            raise ProductError(503, "prompt_not_saved",
                               "小巴暂时无法接续，这条消息未发送。输入已保留，请稍后重试。") from exc
        raise
    message_payload: dict[str, object] = {"content": request.content}
    if request.retry_terminal_sequence is not None:
        original, previous = _verified_retry_input(
            session_id, http_request, request.retry_terminal_sequence, same_session=session)
        if request.content != original:
            raise _retry_draft_unavailable()
        message_payload["expected_previous_sequence"] = previous
    try:
        persisted = _catalog_request(
            "POST", f"/v1/product/conversations/{session.conversation_id}/messages",
            session.principal, session.workspace_id, payload=message_payload,
        )
    except HTTPException as exc:
        if request.retry_terminal_sequence is not None and exc.status_code == 409:
            raise _retry_draft_unavailable() from exc
        raise
    prompt_payload = {"content": request.content, "require_model_key": True, **transcript_payload}
    persisted_message = persisted.get("message")
    message_id = persisted_message.get("message_id") if isinstance(persisted_message, dict) else None
    if not isinstance(message_id, str) or not 8 <= len(message_id) <= 128 or message_id.strip() != message_id:
        raise ProductError(502, "prompt_outcome_unknown",
                           "原消息的保存回执尚未确认，本次未启动模型；请先核对原会话。")
    prompt_payload["idempotency_key"] = message_id
    try:
        body = None
        conflict: HTTPException | None = None
        # Recovery can emit the old root's terminal event. The collector must
        # close that exact root in Backend and ACK Adapter before this same
        # persisted message is admitted under a fresh root identity.
        for delay in (0.0, 0.1, 0.25, 0.5, 1.0, 2.0):
            if delay:
                time.sleep(delay)
            try:
                body = _adapter_post(
                    f"/internal/runtime/sessions/{session.session_id}/prompt",
                    payload=prompt_payload, timeout=5.0,
                )
                break
            except HTTPException as exc:
                if _is_lost_runtime_session(exc):
                    _raise_agent_session_interrupted()
                product_error = _product_session_conflict(exc, message_saved=True)
                if product_error is not None:
                    raise product_error from None
                if exc.status_code == 409 and _transient_root_conflict(exc):
                    conflict = exc
                    continue
                raise
        if body is None:
            if conflict is not None:
                raise conflict
            raise HTTPException(status_code=502, detail="prompt was not accepted")
        if not isinstance(body, dict) or body.get("accepted") is not True or not _valid_prompt_run_id(body.get("run_id")):
            raise HTTPException(status_code=502, detail="prompt receipt is unconfirmed")
    except HTTPException as exc:
        if _is_lost_runtime_session(exc):
            _raise_agent_session_interrupted()
        key = prompt_payload.get("idempotency_key")
        if isinstance(exc, PromptAdmissionRejected) or exc.status_code < 500 or not isinstance(key, str):
            raise
        receipt = _adapter_prompt_receipt(session.session_id, key, request.content)
        if receipt is None:
            raise ProductError(502, "prompt_outcome_unknown",
                               "本次消息的接收结果尚未确认；请先核对原会话，勿重复发送。") from exc
        body = receipt
    task_continuation_delivery.wake(session.session_id)
    return {
        "accepted": True,
        "session_id": session.conversation_id,
        "trace_id": session.trace_id,
        "run_id": body.get("run_id"),
    }


@app.post("/v1/agent/sessions/{session_id}/resume",
          dependencies=[Depends(require_chat_admission), Depends(require_runtime_authority)])
def resume_product_session(session_id: str, request: Request) -> dict[str, object]:
    session = _product_session(request, session_id)
    _require_session_runtime_authority(session)
    try:
        body = _adapter_post(
            f"/internal/runtime/sessions/{session.session_id}/resume",
            # ACP resume restores DSH's native history. Supplying BYQ's
            # completed public rows here would duplicate that context; rows
            # are rehydrated only for the next fresh root prompt.
            payload={},
        )
    except HTTPException as exc:
        if _is_lost_runtime_session(exc):
            _raise_agent_session_interrupted()
        failed_terminal = (exc.status_code == 409
                           and getattr(exc, "adapter_conflict_detail", None)
                           == _FAILED_RUNTIME_SESSION_MARKER)
        cannot_resume = (exc.status_code == 409
                         and getattr(exc, "adapter_conflict_detail", None)
                         == f"session {session.session_id} cannot be resumed")
        if not failed_terminal and not cannot_resume:
            raise
        # A settled ordinary failure may continue only after the same-root
        # Backend and durable Runtime proofs pass the normal recovery path.
        # Protected operator failures retain their distinct V3 proof.
        try:
            restored = _restore_product_session(
                session.conversation_id, session.principal, session.workspace_id,
                force_recovery=True,
                required_recovery_state=("settled" if failed_terminal else
                                         ("settled", "operator_failed_terminal")))
        except HTTPException as recovery_error:
            if (recovery_error.status_code == 409
                    and getattr(recovery_error, "adapter_conflict_detail", None)
                    == "failed ACP session lacks exact settled recovery proof"):
                raise ProductError(
                    409, "agent_session_recovery_blocked",
                    "当前会话无法安全接续。历史消息仍可查看；核实已提交业务的状态后，请新建会话继续。",
                ) from None
            raise
        if (restored.session_id != session.session_id
                or restored.trace_id != session.trace_id
                or restored.principal.subject != session.principal.subject
                or restored.workspace_id != session.workspace_id):
            raise HTTPException(status_code=502, detail="runtime recovery identity is invalid")
        body = _adapter_post(
            "/internal/runtime/sessions",
            payload={"session_id": session.session_id, "trace_id": session.trace_id,
                     "owner_principal": session.principal.subject,
                     "workspace_id": session.workspace_id, "attach_live_only": True},
        )
        if (body.get("session_id") != session.session_id
                or body.get("trace_id") != session.trace_id
                or body.get("status") != "idle"
                or body.get("active_prompt") is not False
                or body.get("continuity") != "reattached"):
            raise HTTPException(status_code=502, detail="runtime recovery receipt is invalid")
        attached_boot = _adopt_runtime_session_boot(body)
        if attached_boot != session.boot_id or attached_boot != restored.boot_id:
            raise HTTPException(status_code=502, detail="runtime recovery boot is invalid")
    return {
        "session_id": session.conversation_id,
        "trace_id": session.trace_id,
        "status": body.get("status"),
        "resumed_from_run_id": body.get("resumed_from_run_id"),
        # ADR-0079 R2: framework-neutral continuity status for reattach vs
        # rehydrate vs interrupted; no DSH or process identity is projected.
        "continuity": body.get("continuity"),
    }


@app.post("/v1/agent/sessions/{session_id}/cancel", dependencies=[Depends(require_runtime_authority)])
def cancel_product_session(
    session_id: str,
    request: ProductCancelRequest,
    http_request: Request,
) -> dict[str, object]:
    session = _product_session(http_request, session_id)
    context = {
        'session_id': session.session_id,
        'trace_id': session.trace_id,
        'conversation_id': session.conversation_id,
        'workspace_id': session.workspace_id,
        'owner': session.principal.subject,
    }
    try:
        pending_cancel = task_continuation_delivery.pending_cancel(context)
    except (OSError, ValueError) as exc:
        # A marker written by an older version or with an invalid mode cannot
        # safely be interpreted as either Product cancellation mode.
        raise HTTPException(status_code=409,
            detail='A prior continuation cancellation remains unresolved') from exc
    if pending_cancel is not None and pending_cancel[1] != request.mode:
        raise HTTPException(status_code=409,
            detail='A pending continuation cancellation has a different mode')
    is_v3, reservation_id = product_sessions.begin_v3_cancel(session)
    if not is_v3:
        # A Gateway restart may have lost only the in-memory hold. Reuse an
        # already-fsynced marker for this exact registered context; never peek
        # Backend to invent a new cancellation identity here.
        if pending_cancel is not None:
            pending_reservation_id, _pending_mode = pending_cancel
            if product_sessions.hold_v3_continuation(session, pending_reservation_id):
                is_v3, reservation_id = product_sessions.begin_v3_cancel(session)
        if pending_cancel is not None and not is_v3:
            raise HTTPException(status_code=409,
                detail='A prior continuation cancellation cannot be restored safely')
    if (pending_cancel is not None and is_v3
            and reservation_id != pending_cancel[0]):
        raise HTTPException(status_code=409,
            detail='A pending continuation cancellation targets a different reservation')

    if is_v3:
        marker_persisted = False
        marker_pending = False
        backend_fence = None
        receipt_conflict = False
        if reservation_id is not None:
            try:
                task_continuation_delivery.request_cancel(context, reservation_id, request.mode)
                marker_persisted = True
                marker_pending = True
            except CancelModeConflict as exc:
                raise HTTPException(status_code=409,
                    detail='A pending continuation cancellation has a different mode') from exc
            except ValueError as exc:
                raise HTTPException(status_code=409,
                    detail='A pending continuation cancellation cannot be replaced') from exc
            except Exception as exc:
                # The in-memory cancel flag was set first. Keep this process
                # fail-closed and still attempt both exact external fences.
                logger.warning('v3 continuation cancel marker was not persisted: error=%s',
                    type(exc).__name__)
        target = None
        try:
            _require_session_runtime_authority(session)
            target = _v3_cancel_target(context, reservation_id, session, request.mode)
        except _V3CancelReceiptConflict as exc:
            receipt_conflict = True
            logger.warning('v3 continuation receipts conflict; cancellation remains held: error=%s',
                type(exc).__name__)
        except Exception as exc:
            logger.warning('v3 continuation exact Runtime cancel target remains unconfirmed: error=%s',
                type(exc).__name__)

        if reservation_id is not None and not receipt_conflict:
            try:
                backend_fence = _request_v3_continuation_cancel_fence(context, reservation_id)
                if not product_sessions.record_v3_cancel_backend_status(
                        session, reservation_id, backend_fence['status']):
                    raise ValueError('v3 cancellation no longer matches the held reservation')
            except Exception as exc:
                logger.warning('v3 continuation cancel fence remains unconfirmed: error=%s',
                    type(exc).__name__)

        runtime_attempted = False
        runtime_acknowledged = False
        runtime_body = None
        runtime_target_closed = target is not None and target[0] == 'closed'
        if not receipt_conflict and target is not None and target[0] == 'active':
            try:
                runtime_attempted = True
                # Stop only this exact background root and keep the original
                # Product session available for ordinary user turns.
                runtime_body = _request_v3_runtime_cancel(context, target[1], session, request.mode)
                runtime_acknowledged = True
            except Exception as exc:
                logger.warning('v3 continuation Runtime exact-root cancel is unconfirmed: error=%s',
                    type(exc).__name__)

        # The cancellation endpoint ACK is not terminal proof. The poller keeps
        # the fsynced marker until exact root terminal/Backend close/Runtime ACK
        # and cleanup, or the exact cancelled-zero-attempt proof is established.
        durable_cancel_confirmed = False

        return {
            'session_id': session.conversation_id,
            'trace_id': session.trace_id,
            'status': runtime_body.get('status') if runtime_acknowledged else 'outcome_unknown',
            'active_prompt': runtime_body.get('active_prompt') if runtime_acknowledged else None,
            'continuation_cancel': {
                'reservation_id': reservation_id,
                'backend_fence_confirmed': backend_fence is not None,
                'backend_status': backend_fence.get('status') if backend_fence else None,
                'marker_persisted_before_fence': marker_persisted,
                'marker_pending': marker_pending,
                'runtime_cancel_attempted': runtime_attempted,
                'runtime_cancel_acknowledged': runtime_acknowledged,
                'runtime_target_closed': runtime_target_closed,
                'durable_cancel_confirmed': durable_cancel_confirmed,
                'state': 'confirmed' if durable_cancel_confirmed else 'outcome_unknown',
                'activation_hold': reservation_id is not None and not durable_cancel_confirmed,
                'activation_hold_durable': marker_persisted or backend_fence is not None,
            },
        }

    _require_session_runtime_authority(session)
    path = f"/internal/runtime/sessions/{session.session_id}/cancel"
    if request.mode != "hard":
        path += f"?mode={request.mode}"
    try:
        body = _adapter_post(path, payload=None, timeout=5.0)
    except HTTPException as exc:
        if _is_lost_runtime_session(exc):
            _raise_agent_session_interrupted()
        raise
    return {
        "session_id": session.conversation_id,
        "trace_id": session.trace_id,
        "status": body.get("status"),
        "active_prompt": body.get("active_prompt"),
    }


@app.delete("/v1/agent/sessions/{session_id}")
def delete_product_session(session_id: str, request: Request) -> dict[str, object]:
    principal, workspace_id = _trusted_request_identity(request)
    catalog = _catalog_request(
        "GET", f"/v1/product/conversations/{session_id}", principal, workspace_id,
    )
    conversation = catalog.get("conversation")
    if not isinstance(conversation, dict):
        raise HTTPException(status_code=502, detail="conversation catalog returned an invalid response")
    runtime_session_id = str(conversation.get("runtime_session_id", ""))
    trace_id = str(conversation.get("trace_id", ""))
    if not runtime_session_id:
        raise HTTPException(status_code=502, detail="conversation catalog returned an invalid response")
    try:
        _adapter_post(f"/internal/runtime/sessions/{runtime_session_id}/release", timeout=5.0)
    except HTTPException as exc:
        # Runtime processes are ephemeral. A missing process must not make an
        # otherwise owner-authorized durable conversation impossible to delete.
        if exc.status_code != 404:
            raise
    _catalog_request(
        "DELETE", f"/v1/product/conversations/{session_id}", principal, workspace_id,
    )
    product_sessions.remove_owned(session_id, principal)
    trace_store.delete(runtime_session_id)
    return {
        "session_id": session_id,
        "trace_id": trace_id,
        "status": "deleted",
    }


@app.post("/v1/workspaces/current/runtime-reset")
def reset_current_workspace_runtime(request: Request) -> dict[str, object]:
    # Runtime reset is a destructive workspace operation. The deployment
    # Product Token is only a bootstrap compatibility credential and cannot
    # identify the durable owner/workspace required by the Backend fence.
    if SESSION_COOKIE not in request.cookies:
        raise HTTPException(status_code=401, detail="product authentication required")
    principal, workspace_id = _trusted_request_identity(request)

    begin = _workspace_runtime_reset_backend_request(
        "POST",
        "/internal/workspace-runtime-reset/begin",
        {"schema_version": WORKSPACE_RUNTIME_RESET_BEGIN_SCHEMA},
        principal,
        workspace_id,
    )
    reset_id, sessions = _validate_workspace_runtime_reset_begin(begin, workspace_id=workspace_id)
    _reset_workspace_runtime_sessions(sessions, principal, workspace_id)

    conversation_ids = [item["conversation_id"] for item in sessions]
    finalized = _workspace_runtime_reset_backend_request(
        "POST",
        "/internal/workspace-runtime-reset/finalize",
        {
            "schema_version": WORKSPACE_RUNTIME_RESET_FINALIZE_SCHEMA,
            "reset_id": reset_id,
            "released_sessions": [item["session_id"] for item in sessions],
        },
        principal,
        workspace_id,
    )
    _validate_workspace_runtime_reset_finalize(
        finalized,
        workspace_id=workspace_id,
        reset_id=reset_id,
        expected_conversation_ids=conversation_ids,
    )
    return {
        "status": "reset",
        "workspace_id": workspace_id,
        "archived_conversation_count": len(conversation_ids),
    }


@app.post("/v1/workspaces/current/reset", response_model=None)
def reset_current_workspace(request: Request, idempotency_key: str | None = Header(
    default=None, alias="Idempotency-Key",
)) -> dict[str, object] | JSONResponse:
    # Browser-only, durable owner identity. A Product Token cannot authorize deletion.
    if SESSION_COOKIE not in request.cookies:
        raise HTTPException(status_code=401, detail="product authentication required")
    principal, workspace_id = _trusted_request_identity(request)
    try:
        key = uuid.UUID(idempotency_key or "")
    except (ValueError, AttributeError):
        raise HTTPException(status_code=422, detail="Idempotency-Key must be an RFC 4122 UUID") from None
    if key.variant != uuid.RFC_4122 or str(key) != idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key must be an RFC 4122 UUID")

    begin = _workspace_runtime_reset_backend_request(
        "POST", "/internal/workspace-reset/begin",
        {"schema_version": WORKSPACE_RESET_BEGIN_SCHEMA, "request_key": idempotency_key},
        principal, workspace_id,
    )
    reset_id, sessions, completed = _validate_workspace_reset_begin(begin, workspace_id=workspace_id)
    if completed is not None:
        if completed["status"] == "blocked":
            return JSONResponse(status_code=409, content={
                "detail": completed["reason"], "reset_terminal": True,
            })
        return completed
    assert reset_id is not None
    _reset_workspace_runtime_sessions(sessions, principal, workspace_id)
    finalized = _workspace_runtime_reset_backend_request(
        "POST", "/internal/workspace-reset/finalize",
        {"schema_version": WORKSPACE_RESET_FINALIZE_SCHEMA, "reset_id": reset_id,
         "request_key": idempotency_key,
         "released_sessions": [item["session_id"] for item in sessions]},
        principal, workspace_id,
    )
    receipt = _validate_workspace_reset_finalize(
        finalized, workspace_id=workspace_id, reset_id=reset_id,
    )
    if receipt["status"] == "blocked":
        return JSONResponse(status_code=409, content={
            "detail": receipt["reason"], "reset_terminal": True,
        })
    return receipt


@app.get("/v1/workflows/{session_id}/events")
def product_workflow_events(
    session_id: str,
    request: Request,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    session = _product_session(request, session_id)
    try:
        after_sequence = max(0, int(last_event_id or "0"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Last-Event-ID must be an integer") from exc

    # Claim the consumer before returning the response so an old disconnect
    # timer cannot release the runtime during ASGI response startup.
    product_sessions.begin_stream(session)

    async def stream() -> AsyncIterator[bytes]:
        bridge = _AsyncTraceBridge(trace_store.stream(session.session_id, after_sequence=after_sequence))
        try:
            while True:
                available, event = await bridge.get()
                if not available:
                    return
                if event is None:
                    yield b": heartbeat\n\n"
                    continue
                payload = event.get("payload")
                hard_cancel = (
                    event.get("kind") == "session.cancelled"
                    and isinstance(payload, dict) and payload.get("mode") == "hard"
                )
                if event.get("kind") == "session.closed" or hard_cancel:
                    # Runtime teardown (release or adapter shutdown) is not a
                    # BYQ conversation end. Consult durable status for close;
                    # hard cancels still require exact normalized ownership.
                    conversation_status = (
                        await asyncio.to_thread(_conversation_status_for_runtime_session, session)
                        if event.get("kind") == "session.closed" else "active"
                    )
                    if not _conversation_public_trace_events(
                            [event], session.session_id, session.trace_id, conversation_status):
                        continue
                public_event = {**event, "session_id": session.conversation_id}
                yield (
                    f"id: {public_event['sequence']}\n"
                    f"event: workflow-trace\n"
                    f"data: {json.dumps(public_event, separators=(',', ':'))}\n\n"
                ).encode()
        finally:
            bridge.close()
            _schedule_idle_release(session)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"},
    )
