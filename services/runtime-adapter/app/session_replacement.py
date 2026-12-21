"""ADR-0134. Restore evidence for an idle shell, never an old ACP process."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path

import httpx

from . import session_isolation

_SCHEMA = "byq-settled-session-checkpoint.v1"
_SCOPE = ("owner_principal", "workspace_id", "trace_id", "root_run_id")


def _key(token: str) -> bytes:
    # Domain separation from the service bearer and from isolation evidence.
    return hmac.digest(token.encode(), _SCHEMA.encode(), "sha256")


def _eligible(binding: dict) -> bool:
    receipt = binding.get("settlement_receipt")
    return (
        binding.get("schema_version") in {"byq-acp-root-binding.v1", "byq-acp-root-binding.v2"}
        and "recovery_boundary" not in binding
        and binding["closed"] is False and binding["cleanup_unconfirmed"] is False
        and binding["process_exit_confirmed"] is True
        and binding["domain_call_sequence"] == binding["domain_call_drained_sequence"]
        and isinstance(receipt, dict)
        and receipt.get("schema_version") == "agent-run-lifecycle-receipt.v1"
        and receipt.get("root_run_id") == binding["root_run_id"]
        and type(receipt.get("sequence")) is int
        and 0 < receipt["sequence"] <= binding["sequence"]
    )


def checkpoint(adapter, path: Path, binding: dict) -> None:
    """Called under the binding lock after an ordinary terminal ACK and exit."""
    token = os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN")
    if not token or not _eligible(binding) or binding["previous_boot_id"] != adapter.boot_id:
        return
    proof = session_isolation.signed({"schema_version": _SCHEMA, "binding": binding}, _key(token))
    adapter._replace_acp_binding_payload(path.with_suffix(".replacement"),
                                         json.dumps(proof, sort_keys=True, separators=(",", ":")).encode())


def _confirm(adapter, binding: dict, digest: str, epoch: int, token: str) -> None:
    from .runtime import SessionConflict

    receipt = binding["settlement_receipt"]
    payload = {
        "schema_version": "byq-session-replacement.v1",
        "boot_id": adapter.boot_id, "authority_epoch": epoch,
        "previous_boot_id": binding["previous_boot_id"],
        "previous_authority_epoch": binding["previous_authority_epoch"],
        "root_run_id": binding["root_run_id"], "runtime_generation": binding["runtime_generation"],
        "sequence": receipt["sequence"], "event_sha256": receipt["event_sha256"],
        "binding_sha256": digest,
    }
    headers = {
        "Authorization": f"Bearer {token}", "X-BYQ-Owner-Principal": binding["owner_principal"],
        "X-BYQ-Workspace-ID": binding["workspace_id"], "X-BYQ-Trace-ID": binding["trace_id"],
    }
    try:
        response = httpx.post(
            f"{adapter._backend_url.rstrip('/')}/internal/runtime-authority/sessions/"
            f"{binding['session_id']}/replacement", headers=headers, json=payload, timeout=5.0)
        response.raise_for_status()
        ack = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise SessionConflict("replacement authorization unconfirmed") from exc
    if (ack != {"operation_id": digest, "boot_id": adapter.boot_id, "authority_epoch": epoch}
            or type(ack["authority_epoch"]) is not int):
        raise SessionConflict("replacement confirmation differs from binding")


def has_proof(path: Path) -> bool:
    return any(os.path.lexists(path.with_suffix(suffix)) for suffix in (".replacement", ".replacing"))


def restore(adapter, session_id: str, request: dict) -> dict:
    from .runtime import SessionConflict

    token = os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN")
    if (not token or not adapter._acp_product_slots or not adapter._root_scoped
            or set(request) != {*_SCOPE, "sequence", "event_sha256", "trace_tail"}
            or type(request["sequence"]) is not int or type(request["trace_tail"]) is not int
            or any(not isinstance(request[k], str) or not request[k] for k in _SCOPE)):
        raise SessionConflict("invalid replacement scope")
    workspace = request["workspace_id"]
    path = adapter._acp_binding_path(session_id, workspace)
    proof_path = path.with_suffix(".replacement")
    pending = path.with_suffix(".replacing")
    if not has_proof(path):
        raise SessionConflict("settled replacement proof unavailable")
    with adapter._lock:
        if session_id in adapter._sessions:
            raise SessionConflict("live session cannot be replaced")
    fd = session_isolation._lock(path)
    try:
        if os.path.lexists(pending):
            if os.path.lexists(proof_path):
                raise SessionConflict("ambiguous replacement evidence")
            proof_path = pending
        if (os.path.lexists(path) and proof_path != pending) or adapter._acp_binding_path(session_id) != path:
            raise SessionConflict("replacement binding no longer missing")
        session_isolation.assert_not_isolated(adapter, session_id, workspace)
        raw = adapter._read_locked_acp_binding_payload(proof_path)
        try:
            envelope = json.loads(raw)
            if json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode() != raw:
                raise ValueError("noncanonical checkpoint")
            proof = session_isolation.verified(envelope, _key(token))
        except (TypeError, ValueError, RecursionError) as exc:
            raise SessionConflict("invalid replacement evidence") from exc
        binding = proof.get("binding")
        if (proof.get("schema_version") != _SCHEMA or not isinstance(binding, dict)
                or not _eligible(binding) or binding["session_id"] != session_id
                or any(request[k] != binding[k] for k in _SCOPE)
                or binding["sequence"] != request["trace_tail"]
                or binding["settlement_receipt"]["sequence"] != request["sequence"]
                or binding["settlement_receipt"]["event_sha256"] != request["event_sha256"]):
            raise SessionConflict("replacement evidence differs from requested identity")
        epoch = adapter.require_current_backend_authority()
        if adapter.boot_id == binding["previous_boot_id"] or not 0 < binding["previous_authority_epoch"] < epoch:
            raise SessionConflict("prior runtime authority not superseded")
        payload = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()
        _confirm(adapter, binding, hashlib.sha256(payload).hexdigest(), epoch, token)
        session_isolation.assert_not_isolated(adapter, session_id, workspace)
        if (adapter.require_current_backend_authority() != epoch
                or adapter._read_locked_acp_binding_payload(proof_path) != raw):
            raise SessionConflict("replacement evidence changed during confirmation")
        # Keep this binding provisional until recover commits the trace boundary.
        # A lost HTTP reply must not turn a later GET into normal recovery.
        if proof_path != pending:
            os.replace(proof_path, pending)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        if os.path.lexists(path):
            if adapter._read_locked_acp_binding_payload(path) != payload:
                raise SessionConflict("replacement predecessor changed")
        else:
            adapter._write_binding_file(path, payload)
        return adapter.recovery_binding(session_id, replacement_confirmed=True)
    finally:
        session_isolation._unlock(fd)


def recheck(adapter, binding: dict, receipt: object, trace_tail: int) -> None:
    from .runtime import SessionConflict

    if not isinstance(receipt, dict) or receipt != binding.get("settlement_receipt"):
        raise SessionConflict("replacement receipt changed")
    restore(adapter, binding["session_id"], {
        **{key: binding[key] for key in _SCOPE},
        "sequence": receipt["sequence"], "event_sha256": receipt["event_sha256"],
        "trace_tail": trace_tail,
    })
