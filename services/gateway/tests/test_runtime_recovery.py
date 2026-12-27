from __future__ import annotations

import base64
import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app import main
from app.trace_store import TraceStore


PRINCIPAL = main.Principal(subject="alice")
SESSION_ID = "runtime-private"
TRACE_ID = "trace-one"
CONVERSATION_ID = "conversation-one"
WORKSPACE_ID = "workspace-one"
ROOT_ID = "c" * 32
OLD_BOOT_ID = "b" * 32
NEW_BOOT_ID = "a" * 32


def _binding(state: str = "transfer_required") -> dict[str, object]:
    value: dict[str, object] = {
        "schema_version": "byq-runtime-recovery-binding.v1",
        "state": state,
        "session_id": SESSION_ID,
        "trace_id": TRACE_ID,
        "owner_principal": PRINCIPAL.subject,
        "workspace_id": WORKSPACE_ID,
        "root_run_id": ROOT_ID,
        "previous_boot_id": OLD_BOOT_ID,
        "previous_authority_epoch": 7,
        "sequence": 4,
    }
    if state == "settled":
        value["settlement_receipt"] = {
            "schema_version": "agent-run-lifecycle-receipt.v1",
            "sequence": 9,
            "root_run_id": ROOT_ID,
            "event_sha256": "d" * 64,
        }
    return value


def _conversation_catalog(*_args, **_kwargs):
    return {"conversation": {
        "conversation_id": CONVERSATION_ID,
        "runtime_session_id": SESSION_ID,
        "trace_id": TRACE_ID,
        "status": "active",
    }}


def _lost_attach(*_args, **kwargs):
    if kwargs.get("payload", {}).get("attach_live_only") is True:
        raise main.HTTPException(status_code=404, detail="runtime session not found")
    return {
        "session_id": SESSION_ID,
        "trace_id": TRACE_ID,
        "boot_id": NEW_BOOT_ID,
        "status": "idle",
        "active_prompt": False,
        "continuity": "reattached",
        "resumed_from_run_id": ROOT_ID,
    }


def _trace_event(sequence: int) -> dict[str, object]:
    return {
        "session_id": SESSION_ID,
        "trace_id": TRACE_ID,
        "sequence": sequence,
        "timestamp": "2026-10-04T00:00:00+00:00",
        "source": "runtime-adapter",
        "kind": "session.progress",
        "payload": {},
    }


def _recovery_boundary(
    binding_sequence: int, receipt: dict[str, object], *, state: str = "pending",
    runtime_boot_id: str = NEW_BOOT_ID, authority_epoch: int = 1,
) -> tuple[dict[str, object], dict[str, object]]:
    event = {
        **_trace_event(binding_sequence + 1),
        "kind": "session.reattached",
        "payload": {
            "schema_version": "runtime-recovery-boundary-event.v1",
            "root_run_id": ROOT_ID,
            "settlement_receipt_sha256": hashlib.sha256(json.dumps(
                receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "prior_sequence": binding_sequence,
            "runtime_boot_id": runtime_boot_id,
            "authority_epoch": authority_epoch,
        },
    }
    event_raw = json.dumps(event, sort_keys=True, separators=(",", ":")).encode()
    boundary = {
        "schema_version": "byq-acp-recovery-boundary.v1",
        "binding_sequence": binding_sequence,
        "previous_boot_id": OLD_BOOT_ID,
        "previous_authority_epoch": 7,
        "runtime_boot_id": runtime_boot_id,
        "runtime_authority_epoch": authority_epoch,
        "next_sequence": binding_sequence + 1,
        "event_json_b64": base64.b64encode(event_raw).decode("ascii"),
        "event_sha256": hashlib.sha256(event_raw).hexdigest(),
        "state": state,
    }
    return boundary, event


def test_restore_transfers_exact_backend_proof_before_adapter_recovery(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    store = TraceStore(tmp_path)
    store.append(_trace_event(7))
    monkeypatch.setattr(main, "trace_store", store)
    monkeypatch.setattr(main, "_catalog_request", _conversation_catalog)
    binding = _binding()
    binding["sequence"] = 7
    order: list[str] = []

    def adapter_get(path, **_kwargs):
        assert path == f"/internal/runtime/sessions/{SESSION_ID}/recovery-binding"
        order.append("binding")
        return binding

    monkeypatch.setattr(main, "_adapter_get", adapter_get)
    monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda *_args, **_kwargs: (
        order.append("roots") or {"schema_version": "byq-business-root-status.v1", "roots": [{
            "root_run_id": ROOT_ID, "status": "active", "authority_status": "authority_revoked_unconfirmed",
            "terminal_sequence": None, "terminal_event_sha256": None,
            "terminal_acp_ingress_sequence": None, "terminal_acp_ingress_sha256": None,
            "terminal_unknown_claim_count": None, "terminal_unknown_claims_sha256": None,
        }]}
    ))
    transfer_receipt = {
        "schema_version": "byq-runtime-root-authority-transfer-receipt.v1",
        "root_run_id": ROOT_ID,
        "previous_boot_id": OLD_BOOT_ID,
        "previous_authority_epoch": 7,
        "boot_id": NEW_BOOT_ID,
        "authority_epoch": 1,
        "status": "transferred",
    }
    transfer_calls = []

    def transfer(url, *, json, headers, timeout):
        order.append("transfer")
        transfer_calls.append((url, json, headers, timeout))
        return main.httpx.Response(
            200, request=main.httpx.Request("POST", url), json={"receipt": transfer_receipt},
        )

    monkeypatch.setattr(main.httpx, "post", transfer)
    adapter_calls: list[tuple[str, dict[str, object] | None]] = []

    def adapter_post(path, *, payload=None, timeout=20.0):
        adapter_calls.append((path, payload))
        if payload and payload.get("attach_live_only") is True:
            order.append("attach")
            raise main.HTTPException(status_code=404, detail="runtime session not found")
        order.append("recover")
        return {
            "session_id": SESSION_ID,
            "trace_id": TRACE_ID,
            "boot_id": NEW_BOOT_ID,
            "status": "idle",
            "active_prompt": False,
            "continuity": "reattached",
            "resumed_from_run_id": ROOT_ID,
        }

    monkeypatch.setattr(main, "_adapter_post", adapter_post)
    monkeypatch.setattr(main, "_start_trace_collector", lambda _session: None)

    restored = main._restore_product_session(CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID)

    assert restored.boot_id == NEW_BOOT_ID
    assert order == ["attach", "binding", "roots", "transfer", "recover"]
    assert transfer_calls == [(
        f"{main.BACKEND_URL}/internal/runtime-authority/roots/{ROOT_ID}/transfer",
        {
            "schema_version": "byq-runtime-root-authority-transfer.v1",
            "previous_boot_id": OLD_BOOT_ID,
            "previous_authority_epoch": 7,
            "boot_id": NEW_BOOT_ID,
            "authority_epoch": 1,
        },
        {
            "Authorization": "Bearer test-runtime-authority-token",
            "x-byq-owner-principal": PRINCIPAL.subject,
            "x-byq-workspace-id": WORKSPACE_ID,
            "x-byq-session-id": SESSION_ID,
            "x-byq-trace-id": TRACE_ID,
        },
        5.0,
    )]
    assert adapter_calls[-1] == (
        f"/internal/runtime/sessions/{SESSION_ID}/recover",
        {"receipt": transfer_receipt, "initial_sequence": 7, "trace_tail": 7},
    )
    assert not any(path.endswith("/prompt") for path, _payload in adapter_calls)


def test_settled_recovery_requires_backend_terminal_ack_match(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    store = TraceStore(tmp_path)
    terminal = {**_trace_event(9), "kind": "session.failed",
                "payload": {"run_id": ROOT_ID, "code": "runtime-interrupted"}}
    store.append(terminal)
    monkeypatch.setattr(main, "trace_store", store)
    monkeypatch.setattr(main, "_catalog_request", _conversation_catalog)
    binding = _binding("settled")
    binding["sequence"] = 9
    receipt = main.lifecycle_receipt(main.project_lifecycle_event(terminal, SESSION_ID, TRACE_ID))
    binding["settlement_receipt"] = receipt
    monkeypatch.setattr(main, "_adapter_get", lambda *_a, **_k: binding)
    roots_calls = []
    monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda method, path, **kwargs: (
        roots_calls.append((method, path, kwargs)) or {
            "schema_version": "byq-business-root-status.v1",
            "roots": [{
                "root_run_id": ROOT_ID,
                "status": "failed",
                "authority_status": "closed",
                "terminal_sequence": 9,
                "terminal_event_sha256": receipt["event_sha256"],
                "terminal_acp_ingress_sequence": 0,
                "terminal_acp_ingress_sha256": "a" * 64,
                "terminal_unknown_claim_count": 0,
                "terminal_unknown_claims_sha256": "e" * 64,
            }],
        }
    ))
    calls: list[tuple[str, dict[str, object] | None]] = []

    def adapter_post(path, *, payload=None, timeout=20.0):
        calls.append((path, payload))
        if payload and payload.get("attach_live_only") is True:
            raise main.HTTPException(status_code=404, detail="runtime session not found")
        return {
            "session_id": SESSION_ID,
            "trace_id": TRACE_ID,
            "boot_id": NEW_BOOT_ID,
            "status": "idle",
            "active_prompt": False,
            "continuity": "reattached",
            "resumed_from_run_id": None,
        }

    monkeypatch.setattr(main, "_adapter_post", adapter_post)
    monkeypatch.setattr(main, "_start_trace_collector", lambda _session: None)

    restored = main._restore_product_session(CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID)

    assert restored.boot_id == NEW_BOOT_ID
    assert len(roots_calls) == 1
    assert roots_calls[0][0:2] == (
        "GET", f"/internal/runtime-authority/sessions/{SESSION_ID}/roots",
    )
    assert calls[-1] == (
        f"/internal/runtime/sessions/{SESSION_ID}/recover",
        {"receipt": binding["settlement_receipt"], "initial_sequence": 9, "trace_tail": 9},
    )


@pytest.mark.parametrize("same_original_boot", [False, True])
def test_finish_persisted_boundary_from_previous_boot(monkeypatch, tmp_path: Path, same_original_boot) -> None:
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    binding = _binding("settled")
    receipt = binding["settlement_receipt"]
    binding["sequence"] = 9
    boundary, event = _recovery_boundary(
        9, receipt, runtime_boot_id=OLD_BOOT_ID if same_original_boot else "d" * 32,
        authority_epoch=7 if same_original_boot else 8,
    )
    binding["recovery_boundary"] = boundary
    session = main.ProductSession(CONVERSATION_ID, SESSION_ID, TRACE_ID, PRINCIPAL, WORKSPACE_ID)
    authority = {"ready": True, "boot_id": NEW_BOOT_ID, "authority_epoch": 9}
    monkeypatch.setattr(main, "_runtime_authority_snapshot", lambda: authority)
    reply = {"session_id": SESSION_ID, "trace_id": TRACE_ID, "boot_id": NEW_BOOT_ID,
             "sequence": 10, "recovery_boundary": boundary}
    store.append(_trace_event(9))
    with pytest.raises(main.HTTPException, match="boundary is invalid"):
        main._append_and_ack_recovery_boundary(session, {**reply, "boot_id": "f" * 32}, receipt, binding)
    with pytest.raises(main.HTTPException, match="boundary is invalid"):
        main._append_and_ack_recovery_boundary(session, reply, receipt, {**binding, "recovery_boundary": None})
    inconsistent, _event = _recovery_boundary(
        9, receipt, runtime_boot_id=boundary["runtime_boot_id"],
        authority_epoch=8 if same_original_boot else 7,
    )
    with pytest.raises(main.HTTPException, match="boundary is invalid"):
        main._append_and_ack_recovery_boundary(
            session, {**reply, "recovery_boundary": inconsistent}, receipt,
            {**binding, "recovery_boundary": inconsistent},
        )
    assert store.read(SESSION_ID) == [_trace_event(9)]

    acknowledged = {**reply, "recovery_boundary": {**boundary, "state": "acknowledged"}}

    def adapter_ack(path, *, payload, timeout):
        assert path == f"/internal/runtime/sessions/{SESSION_ID}/recover"
        assert payload == {"receipt": receipt, "initial_sequence": 10, "trace_tail": 10,
                           "boundary_ack_sha256": boundary["event_sha256"]}
        assert store.read(SESSION_ID)[-1] == event
        return acknowledged

    monkeypatch.setattr(main, "_adapter_post", adapter_ack)
    assert main._append_and_ack_recovery_boundary(session, reply, receipt, binding) == acknowledged


def test_restore_replaces_acked_boundary_after_exact_release_tail(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "_catalog_request", _conversation_catalog)
    store = TraceStore(tmp_path)
    terminal = {**_trace_event(7), "kind": "session.result", "payload": {"run_id": ROOT_ID}}
    receipt = main.lifecycle_receipt(main.project_lifecycle_event(terminal, SESSION_ID, TRACE_ID))
    old_boundary, old_boundary_event = _recovery_boundary(8, receipt, state="acknowledged")
    binding = _binding("settled")
    binding["settlement_receipt"] = receipt
    binding["sequence"] = 9
    binding["recovery_boundary"] = old_boundary
    session = main.ProductSession(CONVERSATION_ID, SESSION_ID, TRACE_ID, PRINCIPAL, WORKSPACE_ID)

    # ACK advances the binding to next_sequence; the following real release
    # advances it once more while the ACKed event remains immutable.
    assert main._validate_recovery_binding(binding, session) == binding
    binding["sequence"] = 10
    assert main._validate_recovery_binding(binding, session) == binding
    with pytest.raises(main.HTTPException):
        main._validate_recovery_binding({**binding, "sequence": 11}, session)
    with pytest.raises(main.HTTPException):
        main._validate_recovery_binding({**binding, "owner_principal": "mallory"}, session)

    new_boundary, new_boundary_event = _recovery_boundary(10, receipt)
    latest_binding = {**binding, "recovery_boundary": new_boundary}
    for event in (
        terminal,
        {**_trace_event(8), "kind": "session.closed", "payload": {"reason": "released"}},
        old_boundary_event,
        {**_trace_event(10), "kind": "session.closed", "payload": {"reason": "released"}},
    ):
        store.append(event)
    monkeypatch.setattr(main, "trace_store", store)
    monkeypatch.setattr(main, "_runtime_root_rows", lambda _session: [{
        "root_run_id": ROOT_ID,
        "status": "completed",
        "authority_status": "closed",
        "terminal_sequence": receipt["sequence"],
        "terminal_event_sha256": receipt["event_sha256"],
        "terminal_acp_ingress_sequence": 0,
        "terminal_acp_ingress_sha256": "a" * 64,
        "terminal_unknown_claim_count": 0,
        "terminal_unknown_claims_sha256": "e" * 64,
    }])
    monkeypatch.setattr(main, "_start_trace_collector", lambda _session: None)

    binding_reads: list[dict[str, object]] = []

    def adapter_get(path, **_kwargs):
        assert path == f"/internal/runtime/sessions/{SESSION_ID}/recovery-binding"
        value = binding if not binding_reads else latest_binding
        binding_reads.append(value)
        return value

    monkeypatch.setattr(main, "_adapter_get", adapter_get)
    calls: list[tuple[str, dict[str, object] | None]] = []
    acknowledged = {**new_boundary, "state": "acknowledged"}

    def adapter_post(path, *, payload=None, timeout=20.0):
        calls.append((path, payload))
        if payload and payload.get("attach_live_only") is True:
            raise main.HTTPException(status_code=404, detail="runtime session not found")
        if payload and payload.get("boundary_ack_sha256") is not None:
            return {
                "session_id": SESSION_ID,
                "trace_id": TRACE_ID,
                "boot_id": NEW_BOOT_ID,
                "sequence": new_boundary["next_sequence"],
                "recovery_boundary": acknowledged,
            }
        if payload is not None:
            assert payload == {"receipt": receipt, "initial_sequence": 10, "trace_tail": 10}
        return {
            "session_id": SESSION_ID,
            "trace_id": TRACE_ID,
            "boot_id": NEW_BOOT_ID,
            "sequence": new_boundary["next_sequence"],
            "status": "idle",
            "active_prompt": False,
            "continuity": "reattached",
            "resumed_from_run_id": None,
            "recovery_boundary": new_boundary,
        }

    monkeypatch.setattr(main, "_adapter_post", adapter_post)
    restored = main._restore_product_session(CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID)

    assert restored.boot_id == NEW_BOOT_ID
    assert len(binding_reads) == 2
    assert binding_reads == [binding, latest_binding]
    assert latest_binding["sequence"] == new_boundary["binding_sequence"] == 10
    assert new_boundary["next_sequence"] == 11
    assert new_boundary["previous_boot_id"] == OLD_BOOT_ID
    assert new_boundary["previous_authority_epoch"] == 7
    assert latest_binding["root_run_id"] == ROOT_ID
    assert latest_binding["settlement_receipt"] == receipt
    assert store.read(SESSION_ID)[-1] == new_boundary_event
    assert [path for path, _payload in calls] == [
        "/internal/runtime/sessions",
        f"/internal/runtime/sessions/{SESSION_ID}/recover",
        f"/internal/runtime/sessions/{SESSION_ID}/recover",
    ]
    assert calls[-1] == (
        f"/internal/runtime/sessions/{SESSION_ID}/recover",
        {"receipt": receipt, "initial_sequence": 11, "trace_tail": 11,
         "boundary_ack_sha256": new_boundary["event_sha256"]},
    )
    assert not any(path.endswith("/prompt") for path, _payload in calls)

    with pytest.raises(main.HTTPException, match="runtime recovery boundary is invalid"):
        main._append_and_ack_recovery_boundary(
            main.ProductSession(CONVERSATION_ID, SESSION_ID, TRACE_ID, PRINCIPAL, WORKSPACE_ID),
            {"boot_id": "f" * 32, "recovery_boundary": new_boundary}, receipt, latest_binding,
        )
    bad_digest = {**latest_binding, "recovery_boundary": {
        **new_boundary, "event_sha256": "0" * 64,
    }}
    with pytest.raises(main.HTTPException):
        main._validate_recovery_binding(bad_digest, session)


def test_settled_acp_recovery_requires_frozen_backend_cursor_and_no_unknown_claim(monkeypatch) -> None:
    session = main.ProductSession(CONVERSATION_ID, SESSION_ID, TRACE_ID, PRINCIPAL, WORKSPACE_ID)
    binding = _binding("settled")
    row = {"root_run_id": ROOT_ID, "status": "failed", "authority_status": "closed",
           "terminal_sequence": 9, "terminal_event_sha256": "d" * 64,
           "terminal_acp_ingress_sequence": 4097, "terminal_acp_ingress_sha256": "a" * 64,
           "terminal_unknown_claim_count": 0, "terminal_unknown_claims_sha256": "e" * 64}
    monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda *_args, **_kwargs: {
        "schema_version": "byq-business-root-status.v1", "roots": [row],
    })
    assert main._runtime_root_rows(session) == [row]
    monkeypatch.setattr(main, "_runtime_root_rows", lambda _session: [row])
    assert main._verify_settled_recovery_binding(binding, session) == binding["settlement_receipt"]
    for altered in ({**row, "terminal_acp_ingress_sequence": None},
                    {**row, "terminal_unknown_claim_count": 1},
                    {**row, "terminal_unknown_claim_count": 4098}):
        monkeypatch.setattr(main, "_runtime_root_rows", lambda _session, value=altered: [value])
        with pytest.raises(main.ProductError):
            main._verify_settled_recovery_binding(binding, session)


def test_backend_closed_before_adapter_ack_recovers_without_transfer_or_prompt(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    store = TraceStore(tmp_path)
    terminal = {**_trace_event(9), "kind": "session.failed",
                "payload": {"run_id": ROOT_ID, "code": "runtime-interrupted"}}
    store.append(terminal)
    monkeypatch.setattr(main, "trace_store", store)
    monkeypatch.setattr(main, "_catalog_request", _conversation_catalog)
    monkeypatch.setattr(main, "_adapter_get", lambda *_args, **_kwargs: _binding("transfer_required"))
    receipt = main.lifecycle_receipt(main.project_lifecycle_event(terminal, SESSION_ID, TRACE_ID))
    row = {"root_run_id": ROOT_ID, "status": "failed", "authority_status": "closed",
           "terminal_sequence": receipt["sequence"], "terminal_event_sha256": receipt["event_sha256"],
           "terminal_acp_ingress_sequence": 1, "terminal_acp_ingress_sha256": "a" * 64,
           "terminal_unknown_claim_count": 0, "terminal_unknown_claims_sha256": "e" * 64}
    monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda *_args, **_kwargs: {
        "schema_version": "byq-business-root-status.v1", "roots": [row]})
    calls: list[tuple[str, object]] = []
    def adapter_post(path, *, payload=None, timeout=20.0):
        calls.append((path, payload))
        if payload and payload.get("attach_live_only") is True:
            raise main.HTTPException(status_code=404, detail="runtime session not found")
        return {"session_id": SESSION_ID, "trace_id": TRACE_ID, "boot_id": NEW_BOOT_ID,
                "status": "idle", "active_prompt": False, "continuity": "reattached",
                "resumed_from_run_id": None}
    monkeypatch.setattr(main, "_adapter_post", adapter_post)
    monkeypatch.setattr(main.httpx, "post", lambda *_args, **_kwargs: pytest.fail("closed root must not transfer"))
    monkeypatch.setattr(main, "_start_trace_collector", lambda _session: None)
    assert main._restore_product_session(CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID).boot_id == NEW_BOOT_ID
    assert calls[-1] == (f"/internal/runtime/sessions/{SESSION_ID}/recover",
                          {"receipt": receipt, "initial_sequence": 9, "trace_tail": 9})
    recovery_calls = list(calls)
    session = main.ProductSession(CONVERSATION_ID, SESSION_ID, TRACE_ID, PRINCIPAL, WORKSPACE_ID)
    for unknown_count in (1, 4098):
        unknown_row = {**row, "terminal_unknown_claim_count": unknown_count}
        monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda *_args, **_kwargs: {
            "schema_version": "byq-business-root-status.v1", "roots": [unknown_row]})
        with pytest.raises(main.ProductError):
            main._closed_before_adapter_ack_receipt(_binding("transfer_required"), session)
    assert calls == recovery_calls


def test_backend_root_status_rejects_partial_or_unknown_terminal_snapshot(monkeypatch) -> None:
    session = main.ProductSession(CONVERSATION_ID, SESSION_ID, TRACE_ID, PRINCIPAL, WORKSPACE_ID)
    row = {"root_run_id": ROOT_ID, "status": "completed", "authority_status": "closed",
           "terminal_sequence": 3, "terminal_event_sha256": "d" * 64,
           "terminal_acp_ingress_sequence": 2, "terminal_acp_ingress_sha256": "a" * 64,
           "terminal_unknown_claim_count": 0, "terminal_unknown_claims_sha256": "e" * 64}
    def project(value):
        monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda *_args, **_kwargs: {
            "schema_version": "byq-business-root-status.v1", "roots": [value]})
        return main._runtime_root_rows(session)
    assert project(row) == [row]
    legacy = {**row, "terminal_acp_ingress_sequence": None,
              "terminal_acp_ingress_sha256": None,
              "terminal_unknown_claim_count": None,
              "terminal_unknown_claims_sha256": None}
    assert project(legacy) == [legacy]
    with pytest.raises(main.HTTPException):
        project({**row, "terminal_acp_ingress_sha256": None})
    for cursor in (-1, True, "4097", 1.5):
        with pytest.raises(main.HTTPException):
            project({**row, "terminal_acp_ingress_sequence": cursor})
    with pytest.raises(main.HTTPException):
        project({**row, "terminal_acp_ingress_sha256": "not-a-digest"})
    for unknown_count in (-1, True, "4098", 1.5):
        with pytest.raises(main.HTTPException):
            project({**row, "terminal_unknown_claim_count": unknown_count})
    large_unknown = {**row, "terminal_unknown_claim_count": 4098}
    assert project(large_unknown) == [large_unknown]


def test_501_backend_roots_keep_tail_terminal_delivery_and_recovery_attested(monkeypatch) -> None:
    session = main.ProductSession(CONVERSATION_ID, SESSION_ID, TRACE_ID, PRINCIPAL, WORKSPACE_ID)
    terminal = {
        "session_id": SESSION_ID,
        "trace_id": TRACE_ID,
        "sequence": 1009,
        "timestamp": "2026-10-04T00:00:00+00:00",
        "source": "runtime-adapter",
        "kind": "session.result",
        "payload": {"run_id": ROOT_ID},
    }
    receipt = main.lifecycle_receipt(main.project_lifecycle_event(terminal, SESSION_ID, TRACE_ID))
    rows = [{
        "root_run_id": f"{index + 1:032x}",
        "status": "completed",
        "authority_status": "closed",
        "terminal_sequence": 2 * (index + 1),
        "terminal_event_sha256": f"{2 * (index + 1):064x}",
        "terminal_acp_ingress_sequence": None,
        "terminal_acp_ingress_sha256": None,
        "terminal_unknown_claim_count": None,
        "terminal_unknown_claims_sha256": None,
    } for index in range(500)]
    rows.append({
        "root_run_id": ROOT_ID,
        "status": "completed",
        "authority_status": "closed",
        "terminal_sequence": receipt["sequence"],
        "terminal_event_sha256": receipt["event_sha256"],
        "terminal_acp_ingress_sequence": 1,
        "terminal_acp_ingress_sha256": "a" * 64,
        "terminal_unknown_claim_count": 0,
        "terminal_unknown_claims_sha256": "e" * 64,
    })

    monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda *_args, **_kwargs: {
        "schema_version": "byq-business-root-status.v1", "roots": rows,
    })
    assert len(main._runtime_root_rows(session)) == 501
    assert main._attested_runtime_events([terminal], session) == [terminal]

    binding = _binding("settled")
    binding["settlement_receipt"] = receipt
    assert main._verify_settled_recovery_binding(binding, session) == receipt

    duplicate_rows = [*rows]
    duplicate_rows[-1] = dict(duplicate_rows[0])
    monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda *_args, **_kwargs: {
        "schema_version": "byq-business-root-status.v1", "roots": duplicate_rows,
    })
    with pytest.raises(main.HTTPException):
        main._runtime_root_rows(session)

    unknown_terminal = {**terminal, "payload": {"run_id": "f" * 32}}
    monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda *_args, **_kwargs: {
        "schema_version": "byq-business-root-status.v1", "roots": rows,
    })
    with pytest.raises(main.HTTPException):
        main._attested_runtime_events([unknown_terminal], session)


def test_missing_recovery_binding_needs_zero_backend_roots_before_fresh_shell(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "trace_store", TraceStore(tmp_path))
    monkeypatch.setattr(main, "_catalog_request", _conversation_catalog)
    monkeypatch.setattr(main, "_adapter_get", lambda *_a, **_k: (_ for _ in ()).throw(
        main.HTTPException(status_code=404, detail="not found")))
    monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda *_a, **_k: {
        "schema_version": "byq-business-root-status.v1", "roots": [],
    })
    calls: list[tuple[str, dict[str, object] | None]] = []

    def adapter_post(path, *, payload=None, timeout=20.0):
        calls.append((path, payload))
        if payload and payload.get("attach_live_only") is True:
            raise main.HTTPException(status_code=404, detail="runtime session not found")
        return {"session_id": SESSION_ID, "trace_id": TRACE_ID, "boot_id": NEW_BOOT_ID}

    monkeypatch.setattr(main, "_adapter_post", adapter_post)
    monkeypatch.setattr(main, "_start_trace_collector", lambda _session: None)

    main._restore_product_session(CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID)

    assert calls[-1] == (
        "/internal/runtime/sessions",
        {
            "session_id": SESSION_ID,
            "trace_id": TRACE_ID,
            "workspace_id": WORKSPACE_ID,
            "owner_principal": PRINCIPAL.subject,
            "initial_sequence": 0,
        },
    )


def test_missing_binding_with_backend_root_fails_closed(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "trace_store", TraceStore(tmp_path))
    monkeypatch.setattr(main, "_catalog_request", _conversation_catalog)
    monkeypatch.setattr(main, "_adapter_get", lambda *_a, **_k: (_ for _ in ()).throw(
        main.HTTPException(status_code=404, detail="not found")))
    monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda *_a, **_k: {
        "schema_version": "byq-business-root-status.v1",
        "roots": [{
            "root_run_id": ROOT_ID,
            "status": "active",
            "authority_status": "authority_revoked_unconfirmed",
            "terminal_sequence": None,
            "terminal_event_sha256": None,
        }],
    })
    calls = []

    def adapter_post(path, *, payload=None, timeout=20.0):
        calls.append(path)
        raise main.HTTPException(status_code=404, detail="runtime session not found")

    monkeypatch.setattr(main, "_adapter_post", adapter_post)

    with pytest.raises(main.ProductError) as raised:
        main._restore_product_session(CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID)

    assert raised.value.code == "agent_session_interrupted"
    assert calls == ["/internal/runtime/sessions"]


_ORIGINAL_RESEARCH = "复查 015915 的净值回撤"
_ORIGINAL_HASH = hashlib.sha256(_ORIGINAL_RESEARCH.encode()).hexdigest()


def _replacement_history(monkeypatch, tmp_path, *, automatic=False):
    store = TraceStore(tmp_path)
    other_root = "e" * 32
    events = [
        {**_trace_event(1), "kind": "session.started", "payload": {"run_id": other_root}},
        {**_trace_event(2), "kind": "session.result", "payload": {"run_id": other_root}},
        {**_trace_event(3), "kind": "session.closed", "payload": {"reason": "released"}},
        {**_trace_event(4), "kind": "session.started", "payload": {"run_id": ROOT_ID}},
        {**_trace_event(5), "kind": "session.result", "payload": {"run_id": ROOT_ID}},
        {**_trace_event(6), "kind": "session.closed", "payload": {"reason": "released"}},
    ]
    if automatic == "grouped":
        events[1] = {**_trace_event(2), "kind": "session.prompt.accepted", "payload": {
            "run_id": other_root, "message_id": "message_" + "a" * 32, "content_sha256": _ORIGINAL_HASH}}
        events[2] = {**_trace_event(3), "kind": "session.result", "payload": {"run_id": other_root}}
    elif automatic:
        events[2] = {**_trace_event(3), "kind": "session.started", "payload": {"run_id": ROOT_ID}}
        events[3] = {**_trace_event(4), "kind": "session.prompt.accepted", "payload": {
            "run_id": ROOT_ID, "message_id": "message_" + "a" * 32, "content_sha256": _ORIGINAL_HASH}}
    for event in events:
        store.append(event)
    roots = []
    for event in (events[2 if automatic == "grouped" else 1], events[4]):
        receipt = main.lifecycle_receipt(main.project_lifecycle_event(event, SESSION_ID, TRACE_ID))
        roots.append({
            "root_run_id": receipt["root_run_id"], "status": "completed", "authority_status": "closed",
            "terminal_sequence": receipt["sequence"], "terminal_event_sha256": receipt["event_sha256"],
            "terminal_acp_ingress_sequence": 1, "terminal_acp_ingress_sha256": "a" * 64,
            "terminal_unknown_claim_count": 0, "terminal_unknown_claims_sha256": "e" * 64,
            "operator_process_fence": None,
        })
    monkeypatch.setattr(main, "trace_store", store)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "_catalog_request", _conversation_catalog)
    monkeypatch.setattr(main, "_start_trace_collector", lambda _session: None)
    monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda *_a, **_k: {
        "schema_version": "byq-business-root-status.v1", "roots": roots})
    monkeypatch.setattr(main, "_adapter_get", lambda *_a, **_k: (_ for _ in ()).throw(
        main.HTTPException(status_code=404, detail="not found")))
    return store, roots


@pytest.mark.parametrize("automatic", [False, True, "grouped"])
def test_missing_runtime_replaces_exact_latest_settled_root_and_acks_boundary(monkeypatch, tmp_path, automatic):
    store, roots = _replacement_history(monkeypatch, tmp_path, automatic=automatic)
    receipt = {"schema_version": "agent-run-lifecycle-receipt.v1", "root_run_id": ROOT_ID,
               "sequence": 5, "event_sha256": roots[-1]["terminal_event_sha256"]}
    binding = {**_binding("settled"), "sequence": 6, "settlement_receipt": receipt}
    boundary, boundary_event = _recovery_boundary(6, receipt)
    calls = []

    def replacement(url, *, json, headers, timeout):
        calls.append(("replacement", json))
        assert url == f"{main.RUNTIME_ADAPTER_URL}/internal/runtime/sessions/{SESSION_ID}/replacement-binding"
        assert headers == {"Authorization": "Bearer test-runtime-authority-token"}
        assert timeout == 5.0
        assert json == {"owner_principal": PRINCIPAL.subject, "workspace_id": WORKSPACE_ID,
                        "trace_id": TRACE_ID, "root_run_id": ROOT_ID, "sequence": 5,
                        "event_sha256": receipt["event_sha256"], "trace_tail": 6}
        return main.httpx.Response(200, request=main.httpx.Request("POST", url), json=binding)

    def adapter_post(path, *, payload=None, timeout=20.0):
        calls.append((path, payload))
        if payload and payload.get("attach_live_only"):
            raise main.HTTPException(status_code=404, detail="not found")
        assert path == f"/internal/runtime/sessions/{SESSION_ID}/recover"
        if "boundary_ack_sha256" in payload:
            assert payload == {"receipt": receipt, "initial_sequence": 7, "trace_tail": 7,
                               "boundary_ack_sha256": boundary["event_sha256"]}
            assert store.read(SESSION_ID)[-1] == boundary_event
            return {"session_id": SESSION_ID, "trace_id": TRACE_ID, "boot_id": NEW_BOOT_ID,
                    "sequence": 7, "recovery_boundary": {**boundary, "state": "acknowledged"}}
        assert payload == {"receipt": receipt, "initial_sequence": 6, "trace_tail": 6}
        return {"session_id": SESSION_ID, "trace_id": TRACE_ID, "boot_id": NEW_BOOT_ID,
                "sequence": 7, "status": "idle", "active_prompt": False,
                "continuity": "reattached", "resumed_from_run_id": None, "recovery_boundary": boundary}

    monkeypatch.setattr(main.httpx, "post", replacement)
    monkeypatch.setattr(main, "_adapter_post", adapter_post)
    if automatic:
        candidate = dict(status="waiting", reason="verified_data_ready", ready_input_sha256="b" * 64,
                         owner_principal=PRINCIPAL.subject, workspace_id=WORKSPACE_ID, trace_id=TRACE_ID,
                         session_id=SESSION_ID, conversation_id=CONVERSATION_ID,
                         continuation_id="rdcontinuation_" + "e" * 32, source_root_id=ROOT_ID,
                         source_message_id="message_" + "a" * 32, source_message_sha256=_ORIGINAL_HASH)
        if automatic == "grouped":
            candidate.update(source_root_id="e" * 32, predecessor_root_id=ROOT_ID)
        for change in ({"status": "dispatching"}, {"source_root_id": "6" * 32},
                       {"predecessor_root_id": "7" * 32},
                       {"source_message_sha256": "f" * 64}, {"ready_input_sha256": None}):
            with pytest.raises(main.ProductError):
                main._restore_product_session(CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID,
                    force_recovery=True, required_recovery_state="settled", ready_research={**candidate, **change})
        assert not calls
        claimed = []
        prompts = []
        instruction = "只读复查已核验范围"
        context = dict(owner=PRINCIPAL.subject, workspace_id=WORKSPACE_ID, trace_id=TRACE_ID,
                       session_id=SESSION_ID, conversation_id=CONVERSATION_ID)

        def backend(scope, action, **kwargs):
            assert scope == context
            if action == "peek":
                return {"continuation": None if claimed else candidate}
            assert action == "claim" and not claimed
            assert store.read(SESSION_ID)[-1] == boundary_event
            assert kwargs == dict(continuation_id=candidate["continuation_id"], boot_id=NEW_BOOT_ID)
            claimed.append(kwargs)
            return {"continuation": dict(candidate, instruction=instruction, status="dispatching",
                                         content_sha256=hashlib.sha256(instruction.encode()).hexdigest())}

        def dispatch(path, **kwargs):
            if not path.endswith("/prompt"):
                return adapter_post(path, **kwargs)
            prompts.append(kwargs["payload"])
            return {"accepted": True, "run_id": "d" * 32}

        monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: dict(_conversation_catalog(), messages=[
            dict(message_id=candidate["source_message_id"], role="user", sequence=1, content=_ORIGINAL_RESEARCH)]))
        monkeypatch.setattr(main, "_research_data_continuation_request", backend)
        monkeypatch.setattr(main, "_attach_continuation_observer", lambda _: None)
        monkeypatch.setattr(main, "_continuation_adapter_get", lambda path, params: {
            "ready": params == {"source_root_id": ROOT_ID}})
        monkeypatch.setattr(main, "_adapter_post", dispatch)
        monkeypatch.setattr(main, "_schedule_idle_release", lambda *a: None)
        monkeypatch.setattr(main.task_continuation_delivery, "pending_cancel", lambda _: None)
        main._consume_research_data_continuation(context)
        main._consume_research_data_continuation(context)
        assert len(claimed) == 1
        assert prompts == [dict(content=instruction, require_model_key=True,
                               idempotency_key=candidate["continuation_id"],
                               research_data_continuation_id=candidate["continuation_id"],
                               conversation_context=[dict(role="user", content=_ORIGINAL_RESEARCH)])]
        restored = main.product_sessions.get_owned(CONVERSATION_ID, PRINCIPAL)
    else:
        restored = main._restore_product_session(CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID)
    assert restored.boot_id == NEW_BOOT_ID
    assert [name for name, _ in calls] == ["/internal/runtime/sessions", "replacement",
                                          f"/internal/runtime/sessions/{SESSION_ID}/recover",
                                          f"/internal/runtime/sessions/{SESSION_ID}/recover"]
    assert not any(name.endswith("/prompt") for name, _ in calls)


@pytest.mark.parametrize("change", ["unknown", "active", "special", "legacy", "digest", "cancel",
                                    "orphan", "missing_terminal", "gap"])
def test_replacement_rejects_unproven_history(monkeypatch, tmp_path, change):
    store, roots = _replacement_history(monkeypatch, tmp_path)
    if change == "unknown":
        roots[0]["terminal_unknown_claim_count"] = 1
    elif change == "active":
        roots[0]["authority_status"] = "authority_revoked_unconfirmed"
    elif change == "special":
        roots[0]["local_validation"] = {}
    elif change == "legacy":
        roots[0]["terminal_unknown_claim_count"] = None
        roots[0]["terminal_unknown_claims_sha256"] = None
        roots[0]["terminal_acp_ingress_sequence"] = None
        roots[0]["terminal_acp_ingress_sha256"] = None
    elif change == "digest":
        roots[0]["terminal_event_sha256"] = "f" * 64
    elif change == "cancel":
        store.append({**_trace_event(7), "kind": "session.cancelled",
                      "payload": {"run_id": ROOT_ID, "mode": "hard"}})
    elif change == "orphan":
        roots.pop(0)
    elif change == "missing_terminal":
        roots.append({**roots[0], "root_run_id": "f" * 32})
    elif change == "gap":
        monkeypatch.setattr(store, "read", lambda *_a, **_k: [_trace_event(1), _trace_event(3)])
    monkeypatch.setattr(main.httpx, "post", lambda *_a, **_k: pytest.fail("replacement attempted"))
    monkeypatch.setattr(main, "_adapter_post", _lost_attach)
    with pytest.raises((main.ProductError, main.HTTPException)):
        main._restore_product_session(CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID)


@pytest.mark.parametrize("field,value", [
    ("owner_principal", "other"), ("workspace_id", "other"), ("trace_id", "other"),
    ("root_run_id", "f" * 32), ("sequence", 5), ("state", "transfer_required"),
])
def test_replacement_rejects_changed_runtime_binding(monkeypatch, tmp_path, field, value):
    _store, roots = _replacement_history(monkeypatch, tmp_path)
    receipt = {"schema_version": "agent-run-lifecycle-receipt.v1", "root_run_id": ROOT_ID,
               "sequence": 5, "event_sha256": roots[-1]["terminal_event_sha256"]}
    binding = {**_binding("settled"), "sequence": 6, "settlement_receipt": receipt, field: value}
    monkeypatch.setattr(main.httpx, "post", lambda url, **_k: main.httpx.Response(
        200, request=main.httpx.Request("POST", url), json=binding))
    monkeypatch.setattr(main, "_adapter_post", _lost_attach)
    with pytest.raises((main.HTTPException, main.ProductError)):
        main._restore_product_session(CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID)


def test_required_recovery_and_isolation_never_use_replacement(monkeypatch, tmp_path):
    _replacement_history(monkeypatch, tmp_path)
    monkeypatch.setattr(main, "_adapter_post", _lost_attach)
    monkeypatch.setattr(main.httpx, "post", lambda *_a, **_k: pytest.fail("replacement attempted"))
    with pytest.raises(main.HTTPException, match="business root recovery is unavailable"):
        main._restore_product_session(CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID, required_recovery_state="settled")
    monkeypatch.setattr(main, "_catalog_request", lambda *_a, **_k: {"conversation": {
        **_conversation_catalog()["conversation"], "execution_state": "isolated"}})
    with pytest.raises(main.ProductError):
        main._restore_product_session(CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID)


def test_orphan_trace_cannot_create_empty_shell(monkeypatch, tmp_path):
    store, roots = _replacement_history(monkeypatch, tmp_path)
    roots.clear()
    monkeypatch.setattr(main, "_adapter_post", _lost_attach)
    monkeypatch.setattr(main.httpx, "post", lambda *_a, **_k: pytest.fail("replacement attempted"))
    with pytest.raises(main.ProductError):
        main._restore_product_session(CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID)


def test_cached_product_session_from_old_boot_forces_recovery(monkeypatch) -> None:
    registry = main.ProductSessionRegistry()
    registry.add(main.ProductSession(
        CONVERSATION_ID, SESSION_ID, TRACE_ID, PRINCIPAL,
        workspace_id=WORKSPACE_ID, boot_id=OLD_BOOT_ID,
    ))
    monkeypatch.setattr(main, "product_sessions", registry)
    monkeypatch.setattr(main, "_trusted_request_identity", lambda _request: (PRINCIPAL, WORKSPACE_ID))
    calls = []
    replacement = main.ProductSession(
        CONVERSATION_ID, SESSION_ID, TRACE_ID, PRINCIPAL,
        workspace_id=WORKSPACE_ID, boot_id=NEW_BOOT_ID,
    )

    def restore(*args, **kwargs):
        calls.append((args, kwargs))
        return replacement

    monkeypatch.setattr(main, "_restore_product_session", restore)

    assert main._product_session(None, CONVERSATION_ID) is replacement
    assert calls == [((CONVERSATION_ID, PRINCIPAL, WORKSPACE_ID), {"force_recovery": True})]
    assert registry.find_owned(CONVERSATION_ID, PRINCIPAL) is None


def test_concurrent_product_session_miss_restores_once(monkeypatch) -> None:
    registry = main.ProductSessionRegistry()
    monkeypatch.setattr(main, "product_sessions", registry)
    identity_calls = 0
    identity_lock = threading.Lock()
    second_identity_ready = threading.Event()
    restore_started = threading.Event()
    second_restore_started = threading.Event()
    release_restore = threading.Event()
    restore_count = 0

    def identity(_request):
        nonlocal identity_calls
        with identity_lock:
            identity_calls += 1
            if identity_calls == 2:
                second_identity_ready.set()
        return PRINCIPAL, WORKSPACE_ID

    def restore(conversation_id, principal, workspace_id, **_kwargs):
        nonlocal restore_count
        restore_count += 1
        if restore_count == 2:
            second_restore_started.set()
        if restore_count == 1:
            restore_started.set()
            assert release_restore.wait(2)
        session = main.ProductSession(
            conversation_id, SESSION_ID, TRACE_ID, principal,
            workspace_id=workspace_id, boot_id=NEW_BOOT_ID,
        )
        try:
            registry.add(session)
        except RuntimeError:
            return registry.get_owned(conversation_id, principal)
        return session

    monkeypatch.setattr(main, "_trusted_request_identity", identity)
    monkeypatch.setattr(main, "_runtime_authority_snapshot", lambda: {"ready": True, "boot_id": NEW_BOOT_ID})
    monkeypatch.setattr(main, "_restore_product_session", restore)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(main._product_session, None, CONVERSATION_ID)
        assert restore_started.wait(1)
        second = pool.submit(main._product_session, None, CONVERSATION_ID)
        assert second_identity_ready.wait(1)
        try:
            assert not second_restore_started.wait(0.1)
        finally:
            release_restore.set()
        first_session = first.result(timeout=2)
        second_session = second.result(timeout=2)

    assert restore_count == 1
    assert first_session is second_session is registry.find_owned(CONVERSATION_ID, PRINCIPAL)
    assert registry._restore_gates == {}


def test_product_session_restore_gates_do_not_block_other_conversations(monkeypatch) -> None:
    registry = main.ProductSessionRegistry()
    monkeypatch.setattr(main, "product_sessions", registry)
    monkeypatch.setattr(main, "_trusted_request_identity", lambda _request: (PRINCIPAL, WORKSPACE_ID))
    slow_started = threading.Event()
    release_slow = threading.Event()

    def restore(conversation_id, principal, workspace_id, **_kwargs):
        if conversation_id == "conversation-slow":
            slow_started.set()
            assert release_slow.wait(2)
        session = main.ProductSession(
            conversation_id, f"runtime-{conversation_id}", f"trace-{conversation_id}", principal,
            workspace_id=workspace_id, boot_id=NEW_BOOT_ID,
        )
        registry.add(session)
        return session

    monkeypatch.setattr(main, "_restore_product_session", restore)
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(main._product_session, None, "conversation-slow")
        assert slow_started.wait(1)
        fast = pool.submit(main._product_session, None, "conversation-fast")
        try:
            fast_session = fast.result(timeout=1)
        finally:
            release_slow.set()
        slow_session = slow.result(timeout=2)

    assert slow_session.conversation_id == "conversation-slow"
    assert fast_session.conversation_id == "conversation-fast"
    assert registry._restore_gates == {}


def test_product_session_restore_gate_is_removed_after_error_and_allows_retry(monkeypatch) -> None:
    registry = main.ProductSessionRegistry()
    monkeypatch.setattr(main, "product_sessions", registry)
    monkeypatch.setattr(main, "_trusted_request_identity", lambda _request: (PRINCIPAL, WORKSPACE_ID))
    calls = 0

    def restore(conversation_id, principal, workspace_id, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("bounded restore failure")
        session = main.ProductSession(
            conversation_id, SESSION_ID, TRACE_ID, principal,
            workspace_id=workspace_id, boot_id=NEW_BOOT_ID,
        )
        registry.add(session)
        return session

    monkeypatch.setattr(main, "_restore_product_session", restore)
    with pytest.raises(RuntimeError, match="bounded restore failure"):
        main._product_session(None, CONVERSATION_ID)
    assert registry._restore_gates == {}

    restored = main._product_session(None, CONVERSATION_ID)
    assert restored is registry.find_owned(CONVERSATION_ID, PRINCIPAL)
    assert calls == 2
    assert registry._restore_gates == {}


def test_public_resume_does_not_send_byq_history_to_native_acp_resume(monkeypatch) -> None:
    session = main.ProductSession(
        CONVERSATION_ID, SESSION_ID, TRACE_ID, PRINCIPAL,
        workspace_id=WORKSPACE_ID, boot_id=NEW_BOOT_ID,
    )
    monkeypatch.setattr(main, "_product_session", lambda *_a: session)
    monkeypatch.setattr(main, "_require_session_runtime_authority", lambda _session: NEW_BOOT_ID)
    monkeypatch.setattr(main, "_runtime_conversation_payload", lambda *_a, **_k: pytest.fail(
        "native ACP resume must not receive public BYQ history"))
    calls = []
    monkeypatch.setattr(main, "_adapter_post", lambda path, *, payload=None, **_k: (
        calls.append((path, payload)) or {
            "status": "idle", "continuity": "reattached", "resumed_from_run_id": ROOT_ID,
        }
    ))

    result = main.resume_product_session(CONVERSATION_ID, None)

    assert result["continuity"] == "reattached"
    assert calls == [
        (f"/internal/runtime/sessions/{SESSION_ID}/resume", {}),
    ]


@pytest.mark.parametrize("recovery_status", [409, 503])
def test_resume_explains_unproven_cleanup_without_bypassing_recovery(monkeypatch, recovery_status) -> None:
    session = main.ProductSession(
        CONVERSATION_ID, SESSION_ID, TRACE_ID, PRINCIPAL,
        workspace_id=WORKSPACE_ID, boot_id=NEW_BOOT_ID,
    )
    monkeypatch.setattr(main, "_product_session", lambda *_a: session)
    monkeypatch.setattr(main, "_require_session_runtime_authority", lambda _session: NEW_BOOT_ID)
    calls = []

    def failed_resume(path, **_kwargs):
        calls.append(path)
        error = main.HTTPException(409, "runtime session is not available for this operation")
        error.adapter_conflict_detail = main._FAILED_RUNTIME_SESSION_MARKER
        raise error

    def blocked_recovery(*_a, **kwargs):
        assert kwargs["required_recovery_state"] == "settled"
        error = main.HTTPException(recovery_status, "private recovery evidence unavailable")
        error.adapter_conflict_detail = "failed ACP session lacks exact settled recovery proof"
        raise error

    monkeypatch.setattr(main, "_adapter_post", failed_resume)
    monkeypatch.setattr(main, "_restore_product_session", blocked_recovery)
    with pytest.raises(main.ProductError if recovery_status == 409 else main.HTTPException) as raised:
        main.resume_product_session(CONVERSATION_ID, None)
    assert calls == [f"/internal/runtime/sessions/{SESSION_ID}/resume"]
    if recovery_status == 409:
        assert raised.value.code == "agent_session_recovery_blocked"
        assert "核实已提交业务" in raised.value.message
        assert "private" not in raised.value.message
    else:
        assert raised.value.status_code == 503


def test_turn_retries_same_message_until_old_root_ack_barrier_clears(monkeypatch) -> None:
    session = main.ProductSession(
        CONVERSATION_ID, SESSION_ID, TRACE_ID, PRINCIPAL,
        workspace_id=WORKSPACE_ID, boot_id=NEW_BOOT_ID,
    )
    monkeypatch.setattr(main, "_product_session", lambda *_a: session)
    monkeypatch.setattr(main, "_require_session_runtime_authority", lambda _session: NEW_BOOT_ID)
    monkeypatch.setattr(main, "_runtime_conversation_payload", lambda *_a, **_k: {"conversation_context": []})
    monkeypatch.setattr(main, "time", type("Clock", (), {"sleep": staticmethod(lambda _delay: None)})())
    monkeypatch.setattr(main, "_catalog_request", lambda *_a, **_k: {
        "message": {"message_id": "message-stable-123"},
    })
    acknowledged = False
    submitted: list[dict[str, object]] = []

    def adapter_post(path, *, payload=None, timeout=20.0):
        nonlocal acknowledged
        assert path == f"/internal/runtime/sessions/{SESSION_ID}/prompt"
        submitted.append(payload)
        if not acknowledged:
            error = main.HTTPException(status_code=409, detail="runtime session is not available")
            error.adapter_conflict_detail = "previous turn domain cleanup is not yet acknowledged"
            acknowledged = True
            raise error
        return {"accepted": True, "run_id": "new-root-run"}

    monkeypatch.setattr(main, "_adapter_post", adapter_post)

    result = main.submit_product_turn(
        CONVERSATION_ID, main.ProductPromptRequest(content="next question"), None,
    )

    assert result["accepted"] is True
    assert len(submitted) == 2
    assert submitted[0]["idempotency_key"] == submitted[1]["idempotency_key"] == "message-stable-123"
