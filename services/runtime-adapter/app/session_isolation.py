"""Private, authenticated Runtime side of ADR-0130.

An eligibility record is created before START. A separate durable ACK permanently
fences the old public session. Neither file contains the isolation key.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from pathlib import Path

from packages.contracts.acp_product_slot import canonical_product_json, validate_product_scope

_HEX64 = re.compile(r"[0-9a-f]{64}\Z")


def key() -> bytes | None:
    value = os.environ.get("BYQ_SESSION_ISOLATION_KEY")
    if value is None or value == "":
        return None
    if not _HEX64.fullmatch(value):
        raise ValueError("session isolation key is invalid")
    return bytes.fromhex(value)


def digest(value: object) -> str:
    return hashlib.sha256(canonical_product_json(value)).hexdigest()


def signed(value: dict, secret: bytes) -> dict:
    return {"payload": value, "mac": hmac.new(secret, canonical_product_json(value), hashlib.sha256).hexdigest()}


def verified(value: object, secret: bytes) -> dict:
    if (not isinstance(value, dict) or set(value) != {"payload", "mac"}
            or not isinstance(value["payload"], dict) or not isinstance(value["mac"], str)
            or not _HEX64.fullmatch(value["mac"])
            or not hmac.compare_digest(signed(value["payload"], secret)["mac"], value["mac"])):
        raise ValueError("session isolation proof is invalid")
    return value["payload"]


def scope_from_binding(binding: dict) -> dict:
    return validate_product_scope({
        "workspace_id": binding["workspace_id"], "owner_principal": binding["owner_principal"],
        "session_id": binding["session_id"], "trace_id": binding["trace_id"],
        "root_run_id": binding["root_run_id"], "runtime_boot_id": binding["previous_boot_id"],
        "generation_id": binding["runtime_generation"], "cwd_leaf": Path(binding["cwd"]).name,
    })


def eligible(binding: dict, scope: dict, epoch: int) -> dict:
    if (binding.get("schema_version") != "byq-acp-root-binding.v1"
            or binding.get("previous_authority_epoch") != epoch or type(epoch) is not int or epoch < 1
            or scope_from_binding(binding) != scope):
        raise ValueError("session isolation eligibility differs from binding")
    return {"schema_version": "byq-session-isolation-eligibility.v1", "scope": scope,
            "previous_authority_epoch": epoch}


def validate_response(value: object, *, final: bool = False) -> dict:
    if (not isinstance(value, dict) or set(value) != {"operation_id", "snapshot_sha256", "status"}
            or any(not isinstance(value[k], str) or not _HEX64.fullmatch(value[k])
                   for k in ("operation_id", "snapshot_sha256"))
            or value["status"] not in ({"isolated"} if final else {"prepared", "isolated"})):
        raise ValueError("session isolation response is invalid")
    return value


def _path(adapter, session_id: str, workspace_id: str, suffix: str) -> Path:
    return adapter._acp_binding_path(session_id, workspace_id).with_suffix(suffix)


def _read(adapter, path: Path) -> object:
    raw = adapter._read_locked_acp_binding_payload(path)
    def pairs(items):
        result = {}
        for k, v in items:
            if k in result:
                raise ValueError("duplicate isolation proof field")
            result[k] = v
        return result
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
                       parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid JSON")))
    if raw != canonical_product_json(value):
        raise ValueError("noncanonical isolation proof")
    return value


def _lock(path: Path) -> int:
    import fcntl
    import stat
    fd = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_gid != os.getgid() or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600):
        os.close(fd)
        raise ValueError("unsafe isolation lock")
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _unlock(fd: int) -> None:
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def assert_not_isolated(adapter, session_id: str, workspace_id: str) -> None:
    # Existence alone fences execution even if the key was removed or rotated.
    path = _path(adapter, session_id, workspace_id, ".isolation-ack")
    if os.path.lexists(path):
        from .runtime import SessionConflict
        raise SessionConflict("session isolated after verified interruption")


def mark_before_start(adapter, record, *, generation: str | None = None) -> None:
    secret = key()
    if secret is None or not adapter._acp_product_slots:
        return
    path = _path(adapter, record.session_id, record.workspace_id, ".isolation-eligible")
    fd = _lock(path)
    try:
        assert_not_isolated(adapter, record.session_id, record.workspace_id)
        epoch = adapter.require_current_backend_authority()
        binding = adapter._read_acp_binding(record.session_id)
        scope = scope_from_binding(binding)
        if (binding.get("root_run_id") != record.process_root_id
                or binding.get("previous_boot_id") != adapter.boot_id
                or binding.get("previous_authority_epoch") != epoch
                or binding.get("runtime_generation") != (generation or record.runtime_generation)
                or binding.get("owner_principal") != record.owner_principal
                or binding.get("trace_id") != record.trace_id
                or binding.get("workspace_id") != record.workspace_id
                or binding.get("session_id") != record.session_id):
            raise ValueError("isolation eligibility scope changed")
        value = signed(eligible(binding, scope, epoch), secret)
        raw = canonical_product_json(value)
        adapter._replace_acp_binding_payload(path, raw)
        if adapter._read_locked_acp_binding_payload(path) != raw or adapter.require_current_backend_authority() != epoch:
            raise ValueError("isolation eligibility persistence is uncertain")
    finally:
        _unlock(fd)


def _request(adapter, workspace: str, body: dict, secret: bytes) -> dict:
    import httpx
    token = os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN", "")
    if not token:
        raise ValueError("runtime authority unavailable")
    scope = body["scope"] if body["stage"] == "prepare" else body["proof"]["scope"]
    response = httpx.post(
        f"{adapter._backend_url.rstrip('/')}/internal/runtime-authority/workspaces/{workspace}/session-isolation/{body['stage']}",
        headers={"Authorization": f"Bearer {token}", "X-BYQ-Owner-Principal": scope["owner_principal"],
                 "X-BYQ-Runtime-Boot-ID": adapter.boot_id},
        json=signed(body, secret), timeout=5.0,
    )
    response.raise_for_status()
    if len(response.content) > 4096:
        raise ValueError("isolation response is oversized")
    return validate_response(response.json(), final=body["stage"] == "finalize")


def isolate_previous(adapter, candidate) -> None:
    """Attempt only authenticated prior-boot V1 roots. All failures leave normal gates in force."""
    import httpx
    from .runtime import SessionConflict, RuntimeAuthorityUnavailable
    secret = key()
    if secret is None or not adapter._acp_product_slots or not candidate.workspace_id:
        return
    directory = adapter._acp_binding_path(candidate.session_id, candidate.workspace_id).parent
    if not directory.exists():
        return
    for marker in sorted(directory.glob("*.isolation-eligible")):
        session_id = marker.name.removesuffix(".isolation-eligible")
        if session_id == candidate.session_id:
            continue
        with adapter._lock:
            if session_id in adapter._sessions:
                continue
        fd = None
        try:
            binding_path = adapter._acp_binding_path(session_id, candidate.workspace_id)
            fd = _lock(binding_path)
            mark = verified(_read(adapter, marker), secret)
            binding = adapter._read_acp_binding(session_id, validate_recovery_boundary=False)
            scope = scope_from_binding(binding)
            epoch = mark.get("previous_authority_epoch")
            if (mark != eligible(binding, scope, epoch)
                    or scope["workspace_id"] != candidate.workspace_id
                    or scope["owner_principal"] != candidate.owner_principal
                    or scope["session_id"] != session_id
                    or scope["runtime_boot_id"] == adapter.boot_id
                    or binding.get("domain_call_sequence") != binding.get("domain_call_drained_sequence")
                    or binding.get("settlement_receipt") is not None
                    or binding.get("closed") is not False
                    or type(binding.get("process_exit_confirmed")) is not bool):
                continue
            binding_sha = hashlib.sha256(adapter._read_locked_acp_binding_payload(binding_path)).hexdigest()
            done_path = _path(adapter, session_id, candidate.workspace_id, ".isolation-done")
            if os.path.lexists(done_path):
                done = verified(_read(adapter, done_path), secret)
                ack_path = _path(adapter, session_id, candidate.workspace_id, ".isolation-ack")
                ack = verified(_read(adapter, ack_path), secret)
                if (done.get("ack") == ack and done.get("boot_id") == adapter.boot_id
                        and done.get("authority_epoch") == adapter.require_current_backend_authority()
                        and ack.get("binding_sha256") == binding_sha):
                    continue
            receipt, cleanup_sha = adapter._compatibility.product_slots.verify_local_validation_cleanup(scope)
            if receipt.get("cleanup") != "proven":
                continue
            native = binding.get("native_session_id")
            if not isinstance(native, str) or not native:
                continue
            body = {"stage": "prepare", "scope": scope, "previous_authority_epoch": epoch,
                    "boot_id": adapter.boot_id, "session_id": candidate.session_id,
                    "binding_sha256": binding_sha, "cleanup_sha256": cleanup_sha,
                    "runner_instance_id": receipt["runner_instance_id"], "native_session_id": native}
            stable = {k: v for k, v in body.items() if k not in {"boot_id", "session_id"}}
            result = _request(adapter, candidate.workspace_id, body, secret)
            if not hmac.compare_digest(result["operation_id"], digest(stable)):
                raise ValueError("isolation operation changed")
            ack = {"operation_id": result["operation_id"], "snapshot_sha256": result["snapshot_sha256"],
                   "binding_sha256": binding_sha, "cleanup_sha256": cleanup_sha}
            ack_path = _path(adapter, session_id, candidate.workspace_id, ".isolation-ack")
            if os.path.lexists(ack_path):
                if verified(_read(adapter, ack_path), secret) != ack:
                    raise ValueError("isolation ACK changed")
            else:
                payload = canonical_product_json(signed(ack, secret))
                adapter._replace_acp_binding_payload(ack_path, payload)
                if adapter._read_locked_acp_binding_payload(ack_path) != payload:
                    raise ValueError("isolation ACK persistence is uncertain")
            if hashlib.sha256(adapter._read_locked_acp_binding_payload(binding_path)).hexdigest() != binding_sha:
                raise ValueError("isolation binding changed")
            final = _request(adapter, candidate.workspace_id, {
                "stage": "finalize", "proof": body, "operation_id": result["operation_id"],
                "snapshot_sha256": result["snapshot_sha256"], "ack_sha256": digest(ack),
            }, secret)
            if final["operation_id"] != result["operation_id"] or final["snapshot_sha256"] != result["snapshot_sha256"]:
                raise ValueError("isolation final receipt changed")
            done = {"ack": ack, "boot_id": adapter.boot_id,
                    "authority_epoch": adapter.require_current_backend_authority()}
            payload = canonical_product_json(signed(done, secret))
            adapter._replace_acp_binding_payload(done_path, payload)
            if adapter._read_locked_acp_binding_payload(done_path) != payload:
                raise ValueError("isolation completion persistence is uncertain")
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, SessionConflict,
                RuntimeAuthorityUnavailable, httpx.HTTPError):
            # A failed proof cannot grant admission. Existing Backend and Runner
            # checks remain authoritative. A durable ACK is never removed.
            continue
        finally:
            if fd is not None:
                _unlock(fd)
