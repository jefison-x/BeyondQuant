"""Copy a verified, settled rc2 binding to the independent rc4 workspace volume.

The old volume must be mounted read-only. No native process or prompt is resumed.
The caller supplies the Gateway's attested terminal receipt, which is checked
against both the original binding and the Backend's current authority.
"""
from __future__ import annotations

from copy import copy
import hashlib
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace

from . import session_isolation, session_replacement

LEGACY_ROOT = Path("/var/lib/byq/dsh-sessions/dsh-v0.2.0-rc.2-acp")


def has_legacy_binding(session_id: str, workspace_id: str) -> bool:
    """Whether this exact session has a source binding in the configured rc2 volume."""
    if (not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", session_id)
            or not isinstance(workspace_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]+", workspace_id)):
        return False
    source = LEGACY_ROOT / workspace_id / "byq-acp-bindings" / f"{session_id}.json"
    return os.path.lexists(source)


def migrate(adapter, session_id: str, request: dict) -> dict:
    from .runtime import SessionConflict

    fields = {"owner_principal", "workspace_id", "trace_id", "root_run_id",
              "sequence", "event_sha256", "trace_tail"}
    if (not adapter._acp_product_slots or not adapter._root_scoped
            or not isinstance(request, dict) or set(request) != fields
            or any(not isinstance(request[k], str) or not request[k] or len(request[k]) > 256
                   for k in ("owner_principal", "workspace_id", "trace_id"))
            or not re.fullmatch(r"[A-Za-z0-9_-]+", request["workspace_id"])
            or type(request["sequence"]) is not int or type(request["trace_tail"]) is not int
            or not re.fullmatch(r"[0-9a-f]{32}", request["root_run_id"])
            or not re.fullmatch(r"[0-9a-f]{64}", request["event_sha256"])):
        raise SessionConflict("invalid rc4 migration scope")
    token = os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN")
    if not token:
        raise SessionConflict("rc4 migration authority unavailable")
    workspace = request["workspace_id"]
    # Resolve only a configured workspace. The legacy path is fixed by the
    # installation, never supplied by the caller.
    target = adapter._acp_binding_path(session_id, workspace)
    old_root = LEGACY_ROOT
    old_workspace = old_root / workspace
    if (old_workspace.resolve() != old_workspace or not old_workspace.is_dir()
            or not os.statvfs(old_workspace).f_flag & os.ST_RDONLY
            or target == old_workspace or target.is_relative_to(old_workspace)
            or os.path.lexists(old_workspace / ".isolated-sessions" / (session_id + ".json"))):
        raise SessionConflict("read-only rc2 workspace is unavailable")
    with adapter._lock:
        if session_id in adapter._sessions:
            raise SessionConflict("live session cannot be migrated")
    # Use the same strict binding validator against the read-only legacy root.
    # The reader cannot modify the original volume.
    reader = copy(adapter)
    reader._session_root = old_root
    source = reader._acp_binding_path(session_id, workspace)
    if (source != old_workspace / "byq-acp-bindings" / (session_id + ".json")
            or source.resolve(strict=True) != source):
        raise SessionConflict("legacy binding path changed")
    import fcntl
    source_lock = os.open(source.with_suffix(".lock"), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(source_lock)
        import stat
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 0
                or info.st_uid != os.getuid() or info.st_gid != os.getgid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise SessionConflict("legacy binding lock is unsafe")
        fcntl.flock(source_lock, fcntl.LOCK_SH)
        raw = reader._read_locked_acp_binding_payload(source)
        binding = reader._read_acp_binding(session_id)
    finally:
        fcntl.flock(source_lock, fcntl.LOCK_UN)
        os.close(source_lock)
    if (binding.get("schema_version") != "byq-acp-root-binding.v1"
            or json.dumps(binding, sort_keys=True, separators=(",", ":")).encode() != raw
            or not session_replacement._eligible(binding)
            or any(binding[k] != request[k] for k in ("owner_principal", "workspace_id", "trace_id"))
            or binding["root_run_id"] != request["root_run_id"]
            or binding["settlement_receipt"] != {
                "schema_version": "agent-run-lifecycle-receipt.v1",
                "root_run_id": request["root_run_id"], "sequence": request["sequence"],
                "event_sha256": request["event_sha256"],
            }
            or binding["sequence"] != request["trace_tail"]):
        raise SessionConflict("legacy binding does not match the settled conversation")
    cwd = Path(binding["cwd"])
    if (cwd.parent != old_workspace or cwd.resolve(strict=True) != cwd
            or not re.fullmatch(r"session-[0-9a-f]{32}", cwd.name)):
        raise SessionConflict("legacy working directory is invalid")
    reader._compatibility._verify_root_binding(
        SimpleNamespace(session_root=cwd), binding["native_session_id"], str(cwd))
    mapped = {**binding, "cwd": str(target.parent.parent / cwd.name)}
    encoded = json.dumps(mapped, sort_keys=True, separators=(",", ":")).encode()
    target.parent.mkdir(mode=0o700, parents=False, exist_ok=True)
    fd = session_isolation._lock(target)
    try:
        if os.path.lexists(target.with_suffix(".isolated")):
            raise SessionConflict("isolated session cannot be migrated")
        existing_destination = os.path.lexists(target)
        if existing_destination:
            if adapter._read_locked_acp_binding_payload(target) != encoded:
                raise SessionConflict("rc4 destination binding already changed")
        elif os.path.lexists(mapped["cwd"]):
            raise SessionConflict("rc4 destination working directory is occupied")
        epoch = adapter.require_current_backend_authority()
        if binding["previous_boot_id"] == adapter.boot_id or not 0 < binding["previous_authority_epoch"] < epoch:
            raise SessionConflict("legacy runtime authority is not retired")
        session_isolation.assert_not_isolated(adapter, session_id, workspace)
        if existing_destination:
            if (adapter.require_current_backend_authority() != epoch
                    or reader._read_locked_acp_binding_payload(source) != raw):
                raise SessionConflict("legacy binding or authority changed")
            # A previous request writes this binding only after Backend accepted
            # the exact replacement operation. Return its standard receipt on a
            # duplicate POST without repeating the Backend mutation.
            return adapter.recovery_binding(session_id)
        session_replacement._confirm(adapter, binding, hashlib.sha256(raw).hexdigest(), epoch, token)
        if (adapter.require_current_backend_authority() != epoch
                or reader._read_locked_acp_binding_payload(source) != raw):
            raise SessionConflict("legacy binding or authority changed")
        if not os.path.lexists(target):
            adapter._write_binding_file(target, encoded)
        if adapter._read_acp_binding(session_id) != mapped:
            raise SessionConflict("migrated binding readback differs")
    finally:
        session_isolation._unlock(fd)
    return adapter.recovery_binding(session_id)
