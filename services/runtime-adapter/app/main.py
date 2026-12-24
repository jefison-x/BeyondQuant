from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import queue
import threading
import traceback
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from packages.contracts.conversation_rehydration import ConversationContextMessage
from packages.operations.admission import AdmissionClosed, chat_admission
from packages.contracts.prompt_rejection import credential_rejection
from packages.contracts.acp_operator_process_fence import PROCESS_FENCE_HANDOFF_REQUEST_SCHEMA
from packages.contracts.acp_operator_process_fence import (
    FENCE_CLOSE_RECEIPT_SCHEMA,
    LOCAL_VALIDATION_ACK_REQUEST_SCHEMA, LOCAL_VALIDATION_HANDOFF_REQUEST_SCHEMA,
    LOCAL_VALIDATION_PRE_ACK_SCHEMA,
)

from .runtime import (
    ModelCredentialUnavailable,
    RuntimeAdapter,
    RuntimeAuthorityUnavailable,
    SessionConflict,
)
from .research_judgment_restart import restart_reconciliation
from .research_judgment_api import router as research_judgment_router
from .process_secrecy import guard_candidate_adapter_process


class CreateSessionRequest(BaseModel):
    session_id: str
    trace_id: str
    workspace_id: str = Field(min_length=1)
    owner_principal: str = Field(min_length=1)
    initial_sequence: int = 0
    attach_live_only: bool = False
    conversation_context: list[ConversationContextMessage] = Field(default_factory=list)


class ResumeSessionRequest(BaseModel):
    conversation_context: list[ConversationContextMessage] = Field(default_factory=list)


class RecoverAcpRequest(BaseModel):
    receipt: dict[str, object]
    initial_sequence: int = Field(ge=0)
    trace_tail: int = Field(ge=0)
    boundary_ack_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class PromptRequest(BaseModel):
    content: str
    require_model_key: bool = False
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)
    conversation_context: list[ConversationContextMessage] | None = None
    continuation_budget: dict[str, object] | None = None
    research_data_continuation_id: str | None = Field(
        default=None, strict=True, pattern=r"^rdcontinuation_[0-9a-f]{32}$",
    )


guard_candidate_adapter_process()
adapter = RuntimeAdapter()


@asynccontextmanager
async def lifespan(app):
    try:
        with restart_reconciliation(adapter):
            yield
    finally:
        adapter.close()


app = FastAPI(lifespan=lifespan, title="BeyondQuant DSH Runtime Adapter", version="0.1.0")
# ADR-0085 P4: the INTERNAL bounded research-judgment entry. It is not part of
# the Product API and never exposes a generic write route.
app.include_router(research_judgment_router)


def require_chat_admission():
    with chat_admission():
        try:
            adapter.require_current_backend_authority()
        except RuntimeAuthorityUnavailable as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "runtime_authority_unavailable"},
            ) from exc
        yield


@app.exception_handler(AdmissionClosed)
async def admission_closed_handler(request, exc: AdmissionClosed):
    return JSONResponse(status_code=503, content={"detail": "chat maintenance; retry later"})


class _AsyncSubscriberBridge:
    """Forward a blocking runtime subscriber without using the shared executor."""

    def __init__(self, subscriber: queue.Queue[dict[str, object] | None]) -> None:
        self._subscriber = subscriber
        self._loop = asyncio.get_running_loop()
        self._items: asyncio.Queue[dict[str, object] | None] = asyncio.Queue()
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._pump, name="byq-runtime-sse", daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        while not self._stopped.is_set():
            try:
                item = self._subscriber.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                self._loop.call_soon_threadsafe(self._items.put_nowait, item)
            except RuntimeError:
                return
            if item is None:
                return

    async def get(self) -> dict[str, object] | None:
        return await asyncio.wait_for(self._items.get(), timeout=15.0)

    def close(self) -> None:
        self._stopped.set()


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"service": "byq-dsh-runtime-adapter", "status": "ok", "version": "0.1.0"}


@app.get("/readyz")
def readyz() -> dict[str, object]:
    return {"service": "byq-dsh-runtime-adapter", "status": "ok", **adapter.readiness()}


@app.get("/internal/runtime/authority")
def runtime_authority() -> dict[str, str]:
    return adapter.authority_identity()


@app.get("/internal/runtime/operations")
def runtime_operations() -> dict[str, object]:
    return adapter.operations_snapshot()


@app.post("/internal/runtime/sessions", status_code=201, dependencies=[Depends(require_chat_admission)])
def create_session(request: CreateSessionRequest) -> dict[str, object]:
    try:
        if request.attach_live_only:
            return adapter.attach_live_session(
                request.session_id, request.trace_id, request.owner_principal,
                request.workspace_id,
            )
        return adapter.create_session(
            request.session_id, request.trace_id, request.owner_principal, request.workspace_id,
            request.initial_sequence, request.conversation_context,
        )
    except SessionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail="DSH runtime failed to initialize") from exc


@app.post("/internal/runtime/sessions/{session_id}/prompt", status_code=202, dependencies=[Depends(require_chat_admission)])
def submit_prompt(session_id: str, request: PromptRequest) -> dict[str, object]:
    try:
        run_id = adapter.submit_prompt(
            session_id,
            request.content,
            require_model_key=request.require_model_key,
            idempotency_key=request.idempotency_key,
            conversation_context=request.conversation_context,
            continuation_budget=request.continuation_budget,
            research_data_continuation_id=request.research_data_continuation_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        frames = [(os.path.basename(frame.filename), frame.name, frame.lineno)
                  for frame in traceback.extract_tb(exc.__traceback__)]
        logging.getLogger("uvicorn.error").warning(
            "runtime prompt ValueError class=%s frames=%s", type(exc).__name__, frames
        )
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ModelCredentialUnavailable as exc:
        if request.idempotency_key is not None:
            try:
                rejection = credential_rejection(session_id, request.idempotency_key, request.content)
            except ValueError:
                rejection = None
            if rejection is not None:
                raise HTTPException(status_code=503, detail=rejection) from exc
        raise HTTPException(status_code=503, detail="configured model provider is unavailable") from exc
    except RuntimeAuthorityUnavailable as exc:
        raise HTTPException(status_code=503, detail="workspace Agent authority is unavailable") from exc
    return {"accepted": True, "session_id": session_id, "run_id": run_id}


@app.post("/internal/runtime/sessions/{session_id}/resume", dependencies=[Depends(require_chat_admission)])
def resume_session(session_id: str, request: ResumeSessionRequest | None = None) -> dict[str, object]:
    try:
        return adapter.resume_session(
            session_id,
            conversation_context=[] if request is None else request.conversation_context,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail="DSH runtime failed to resume") from exc


@app.get("/internal/runtime/sessions/{session_id}/recovery-binding",
         dependencies=[Depends(require_chat_admission)])
def recovery_binding(session_id: str) -> dict[str, object]:
    try:
        return adapter.recovery_binding(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="ACP recovery binding unavailable") from exc
    except (ValueError, SessionConflict, OSError) as exc:
        raise HTTPException(status_code=409, detail="ACP recovery binding is unproven") from exc


@app.post("/internal/runtime/sessions/{session_id}/replacement-binding",
          dependencies=[Depends(require_chat_admission)])
def replace_missing_binding(session_id: str, payload: dict,
                            authorization: str | None = Header(default=None)) -> dict:
    expected = os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN")
    if not expected or not authorization or not hmac.compare_digest(
            authorization.encode(), f"Bearer {expected}".encode()):
        raise HTTPException(status_code=401, detail="replacement authority required")
    try:
        from . import session_replacement
        workspace_id = payload.get("workspace_id") if isinstance(payload, dict) else None
        binding_path = adapter._acp_binding_path(session_id, workspace_id) if isinstance(workspace_id, str) else None
        if binding_path is not None and not session_replacement.has_proof(binding_path):
            from .session_rc4_migration import has_legacy_binding, migrate
            if (not os.path.lexists(binding_path)
                    or has_legacy_binding(session_id, workspace_id)):
                return migrate(adapter, session_id, payload)
        return adapter.replace_missing_binding(session_id, payload)
    except (KeyError, ValueError, TypeError, SessionConflict, OSError) as exc:
        raise HTTPException(status_code=409, detail="session replacement is unproven") from exc
    except RuntimeAuthorityUnavailable as exc:
        raise HTTPException(status_code=503, detail="runtime authority unavailable") from exc


@app.post("/internal/runtime/sessions/{session_id}/recover",
          dependencies=[Depends(require_chat_admission)])
def recover_acp_session(session_id: str, request: RecoverAcpRequest) -> dict[str, object]:
    try:
        return adapter.recover_acp_session(
            session_id, request.receipt, request.initial_sequence,
            trace_tail=request.trace_tail,
            boundary_ack_sha256=request.boundary_ack_sha256,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="ACP recovery binding unavailable") from exc
    except (ValueError, SessionConflict, OSError) as exc:
        raise HTTPException(status_code=409, detail="ACP recovery is unproven") from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail="ACP runtime failed to resume") from exc


@app.post("/internal/runtime/sessions/{session_id}/terminal-receipt")
def acknowledge_terminal(
    session_id: str, payload: dict, authorization: str | None = Header(default=None),
) -> dict:
    reservation = set(payload) == {"reserve_request"}
    if not reservation and set(payload) != {"receipt"}:
        raise HTTPException(status_code=422, detail="exact terminal receipt required")
    receipt = payload.get("receipt")
    if (reservation or isinstance(receipt, dict)
            and receipt.get("schema_version") in {
                FENCE_CLOSE_RECEIPT_SCHEMA, LOCAL_VALIDATION_ACK_REQUEST_SCHEMA,
                LOCAL_VALIDATION_HANDOFF_REQUEST_SCHEMA,
                LOCAL_VALIDATION_PRE_ACK_SCHEMA, PROCESS_FENCE_HANDOFF_REQUEST_SCHEMA,
            }):
        expected_token = os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN", "")
        if not expected_token:
            raise HTTPException(status_code=503, detail="Runtime operator authority is unavailable")
        if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="operator process-fence receipt is unauthorized")
        supplied_token = authorization[len("Bearer "):]
        try:
            token_matches = hmac.compare_digest(
                supplied_token.encode("utf-8"), expected_token.encode("utf-8"))
        except UnicodeEncodeError:
            token_matches = False
        if not token_matches:
            raise HTTPException(status_code=401, detail="operator process-fence receipt is unauthorized")
    try:
        if reservation:
            return adapter.reserve_operator_process_fence(session_id, payload["reserve_request"])
        return adapter.acknowledge_terminal(session_id, receipt)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="runtime session not found") from exc
    except SessionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="terminal evidence is unconfirmed") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail="terminal acknowledgement failed") from exc


@app.get(
    "/internal/runtime/sessions/{session_id}/research-data-continuation-readiness",
    dependencies=[Depends(require_chat_admission)],
)
def research_data_continuation_readiness(
    session_id: str,
    source_root_id: str = Query(..., min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$"),
) -> dict[str, bool]:
    return adapter.research_data_continuation_readiness(session_id, source_root_id)


@app.get("/internal/runtime/sessions/{session_id}/terminal-evidence")
def terminal_evidence(
    session_id: str,
    root_run_id: str = Query(min_length=32, max_length=32),
    boot_id: str = Query(min_length=32, max_length=32),
    projection: str | None = Query(default=None),
) -> dict:
    try:
        if projection not in (None, "local-validation-v1"):
            raise HTTPException(status_code=422, detail="unsupported terminal evidence projection")
        return adapter.terminal_evidence(session_id, root_run_id, boot_id,
                                        local_validation=projection == "local-validation-v1")
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="terminal evidence unavailable") from exc
    except SessionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/internal/runtime/sessions/{session_id}/domain-call-evidence")
def domain_call_evidence(session_id: str, payload: dict) -> dict:
    if set(payload) != {"trace_id", "owner", "workspace_id", "after_sequence"}:
        raise HTTPException(status_code=422, detail="exact private evidence context required")
    try:
        return adapter.domain_call_evidence({"session_id": session_id,
            **{key: payload[key] for key in ("trace_id", "owner", "workspace_id")}}, payload["after_sequence"])
    except (ValueError, OSError, TypeError, KeyError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail="private evidence is unavailable or unproven") from exc


@app.post("/internal/runtime/sessions/{session_id}/domain-call-receipt")
def acknowledge_domain_call_receipt(session_id: str, payload: dict) -> dict:
    if set(payload) != {"trace_id", "owner", "workspace_id", "receipt"}:
        raise HTTPException(status_code=422, detail="exact private evidence receipt context required")
    try:
        return adapter.acknowledge_domain_call_evidence({
            "session_id": session_id,
            **{key: payload[key] for key in ("trace_id", "owner", "workspace_id")},
        }, payload["receipt"])
    except (ValueError, OSError, TypeError, KeyError, SessionConflict) as exc:
        raise HTTPException(status_code=409, detail="private evidence receipt is unavailable or mismatched") from exc


@app.post("/internal/runtime/sessions/{session_id}/prompts/reconcile", dependencies=[Depends(require_chat_admission)])
def prepare_approval_prompt_receipt(
    session_id: str, idempotency_key: str = Query(min_length=8, max_length=128),
    content_sha256: str = Query(pattern="^[0-9a-f]{64}$"),
) -> dict[str, object]:
    try:
        return adapter.prepare_approval_prompt(session_id, idempotency_key, content_sha256)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="runtime session is unavailable") from exc
    except (ValueError, SessionConflict) as exc:
        raise HTTPException(status_code=409, detail="approval receipt identity conflicts") from exc


@app.get("/internal/runtime/sessions/{session_id}/prompts/reconcile")
def reconcile_prompt_receipt(
    session_id: str, idempotency_key: str = Query(min_length=8, max_length=128),
    content_sha256: str = Query(pattern="^[0-9a-f]{64}$"),
) -> dict[str, object]:
    try:
        return adapter.reconcile_prompt(session_id, idempotency_key, content_sha256)
    except KeyError:
        return {"schema_version": "prompt-receipt.v1", "state": "outcome_unknown"}
    except SessionConflict as exc:
        raise HTTPException(status_code=409, detail="prompt receipt identity conflicts") from exc


@app.get('/internal/runtime/sessions/{session_id}/continuation-receipt/{reservation_id}')
def continuation_budget_receipt(session_id: str, reservation_id: str) -> dict:
    try:
        return adapter.continuation_receipt(session_id, reservation_id)
    except KeyError:
        return {'reservation_id': reservation_id, 'status': 'outcome_unknown'}


@app.get('/internal/runtime/sessions/{session_id}/continuation-qualification')
def continuation_qualification(session_id: str) -> dict:
    try:
        record = adapter._get(session_id)
    except KeyError:
        return {
            'qualified': False,
            'task_ready_qualified': False,
            'reason': 'session_missing',
        }
    with record.lock:
        qualified = adapter.continuation_qualified(record)
        task_ready_qualified = adapter.task_ready_qualified(record)
        return {
            'qualified': qualified,
            'task_ready_qualified': task_ready_qualified,
            'reason': 'qualified' if qualified else 'model_or_executor_unqualified',
        }


@app.post("/internal/runtime/sessions/{session_id}/cancel")
def cancel_session(
    session_id: str,
    mode: str = Query("hard"),
    expected_root_run_id: str | None = Query(
        default=None, min_length=32, max_length=32, pattern="^[0-9a-f]{32}$",
    ),
) -> dict[str, object]:
    try:
        return adapter.cancel_session(
            session_id, mode, expected_root_run_id=expected_root_run_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/internal/runtime/sessions/{session_id}/release")
def release_session(session_id: str, preserve_conversation: bool = Query(False)) -> dict[str, object]:
    try:
        return adapter.release_session(session_id, preserve_conversation=preserve_conversation)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/internal/runtime/sessions/{session_id}/events")
async def events(session_id: str, replay: bool = False) -> StreamingResponse:
    try:
        subscriber = adapter.subscribe(session_id, replay=replay)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    bridge = _AsyncSubscriberBridge(subscriber)

    async def stream() -> AsyncIterator[bytes]:
        try:
            while True:
                try:
                    item = await bridge.get()
                except TimeoutError:
                    yield b": heartbeat\n\n"
                    continue
                if item is None:
                    return
                yield f"event: workflow-trace\ndata: {json.dumps(item, separators=(',', ':'))}\n\n".encode()
        finally:
            bridge.close()
            adapter.unsubscribe(session_id, subscriber)

    return StreamingResponse(stream(), media_type="text/event-stream")
