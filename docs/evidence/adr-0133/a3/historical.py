"""Read an intact, stopped v1 source and the existing Gateway public trace only."""
from copy import copy
import hashlib
import re
import json
import os
import httpx
from pathlib import Path
from types import SimpleNamespace

from packages.contracts.agent_run_lifecycle import lifecycle_receipt, project_lifecycle_event
from actual_gateway.app.trace_store import TraceStore
from actual_gateway.app.workflow_projection import project_workflow_event


def store():
    return TraceStore(Path(os.environ["BYQ_WORKFLOW_TRACE_ROOT"]))


def persist(events):
    trace = store()
    for event in events:
        trace.append(project_workflow_event(event, backend_get=lambda path: None,
            revision_for=lambda card_id: trace.next_card_revision(event["session_id"], card_id)))


def receipt_from_trace(events, session, trace, expected):
    if (len(events) < 3 or any(e["session_id"] != session or e["trace_id"] != trace
            or e["sequence"] != i for i, e in enumerate(events, 1))
            or events[-1]["kind"] != "session.closed"
            or events[-1]["payload"] != {"reason": "released"}
            or events[-2]["kind"] not in {"session.result", "session.failed"}
            or any(e["source"] != "runtime-adapter" for e in events[-2:])):
        raise ValueError("incomplete original terminal/release trace")
    receipt = lifecycle_receipt(project_lifecycle_event(events[-2], session, trace))
    if receipt != expected:
        raise ValueError("terminal outcome differs from original binding")
    return receipt


def inventory(directory):
    entries = set(directory.iterdir())
    ids = {p.stem for p in entries if p.suffix == ".json"}
    if (not ids or any(not re.fullmatch(r"[a-zA-Z0-9_-]+", item) for item in ids)
            or entries != {directory / (item + suffix) for item in ids for suffix in (".json", ".lock")}
            or any(p.is_symlink() or not p.is_file() for p in entries)):
        raise ValueError("unexpected or incomplete original binding set")
    return ids


def source(runtime, session, cid, scope):
    OLD = Path("/var/lib/byq/dsh-sessions/dsh-v0.2.0-rc.2-acp") / scope["workspace_id"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", scope["workspace_id"]):
        raise ValueError("invalid workspace")
    if not os.statvfs(OLD).f_flag & os.ST_RDONLY:
        raise ValueError("live source")
    reader = copy(runtime)
    reader._session_root = OLD.parent
    path = reader._acp_binding_path(session, scope["workspace_id"])
    if path != OLD / "byq-acp-bindings" / (session+".json") or path.resolve(strict=True) != path:
        raise ValueError("wrong legacy binding")
    if session not in inventory(path.parent):
        raise ValueError("missing original binding")
    raw = reader._read_locked_acp_binding_payload(path)
    binding = reader._read_acp_binding(session)
    if json.dumps(binding, sort_keys=True, separators=(",", ":")).encode() != raw:
        raise ValueError("noncanonical primary binding")
    cwd = Path(binding["cwd"])
    if (cwd.parent != OLD or cwd.resolve(strict=True) != cwd
            or not re.fullmatch(r"session-[0-9a-f]{32}", cwd.name)):
        raise ValueError("legacy workspace changed")
    runtime._compatibility._verify_root_binding(SimpleNamespace(session_root=cwd),
                                               binding["native_session_id"], str(cwd))
    events = store().read(session)
    receipt = receipt_from_trace(events, session, scope["trace_id"], binding["settlement_receipt"])
    if binding["sequence"] != events[-1]["sequence"]:
        raise ValueError("Gateway and primary binding disagree")
    from app import session_replacement
    if (binding["schema_version"] != "byq-acp-root-binding.v1"
            or binding["session_id"] != session or not session_replacement._eligible(binding)
            or any(binding[k] != scope[k] for k in ("workspace_id", "owner_principal", "trace_id"))):
        raise ValueError("not a settled v1 session in this scope")
    return dict(session=session, cid=cid, events=[], receipt=receipt, binding=binding, raw=raw,
                sequence=events[-1]["sequence"], native=binding["native_session_id"],
                boot=binding["previous_boot_id"], **scope)

def install(runtime, session, cid, scope):
    """Candidate cold-start migration. Never synthesize a replacement checkpoint."""
    workspace = scope["workspace_id"]
    old = Path("/var/lib/byq/dsh-sessions/dsh-v0.2.0-rc.2-acp") / workspace
    ids = inventory(old / "byq-acp-bindings")
    if session not in ids:
        raise ValueError("missing requested conversation")
    headers = {"X-BYQ-Workspace-ID": workspace, "X-BYQ-Owner-Principal": scope["owner_principal"],
               "X-BYQ-Actor-Principal": scope["owner_principal"]}
    batch = []
    for item in sorted(ids):
        reply = httpx.get(runtime._backend_url.rstrip("/") + "/v1/product/conversations/by-runtime/" + item,
                          headers=headers, timeout=5)
        conversation = reply.raise_for_status().json()["conversation"]
        if (conversation["runtime_session_id"] != item or conversation["status"] != "active"
                or conversation["workspace_id"] != workspace
                or conversation["owner_principal"] != scope["owner_principal"]
                or (item == session and (conversation["conversation_id"] != cid
                                       or conversation["trace_id"] != scope["trace_id"]))):
            raise ValueError("inactive or mismatched catalog identity")
        execution = conversation.get("execution_state")
        if execution == "isolated" and item != session:
            # Leave quarantined history in place. Never authorize an existing
            # destination for it, even on a repeated cold start.
            continue
        if execution is not None:
            raise ValueError("non-executable catalog identity")
        item_scope = dict(scope, trace_id=conversation["trace_id"])
        batch.append(source(runtime, item, conversation["conversation_id"], item_scope))
    for key in ("cwd", "native_session_id", "root_run_id"):
        if len({entry["binding"][key] for entry in batch}) != len(batch):
            raise ValueError("ambiguous original sessions")
    # No request is admitted before every session has been independently confirmed.
    active = {entry["session"] for entry in batch}
    for entry in batch:
        _install_one(runtime, entry, active)


def _install_one(runtime, state, ids):
    from app import session_isolation, session_replacement
    session, scope = state["session"], state
    binding = state["binding"]
    root = Path("/var/lib/byq/dsh-sessions/dsh-v0.3.0-rc.4-acp") / scope["workspace_id"]
    path = runtime._acp_binding_path(session, scope["workspace_id"])
    if (not runtime._acp_product_slots or not runtime._root_scoped
            or runtime._compatibility.family != root.parent.name
            or path != root / "byq-acp-bindings" / (session + ".json")
            or path.resolve() != path or session in runtime._sessions):
        raise ValueError("not an idle rc4 destination")
    mapped = dict(binding, cwd=str(root / Path(binding["cwd"]).name))
    encoded = json.dumps(mapped, sort_keys=True, separators=(",", ":")).encode()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd = session_isolation._lock(path)
    try:
        exists = os.path.lexists(path)
        allowed = {path.parent / (item + suffix) for item in ids for suffix in (".json", ".lock")}
        if (set(path.parent.iterdir()) - allowed
                or os.path.lexists(mapped["cwd"])
                or (exists and runtime._read_locked_acp_binding_payload(path) != encoded)):
            raise ValueError("destination is occupied or recovery has already started")
        epoch = runtime.require_current_backend_authority()
        if binding["previous_boot_id"] == runtime.boot_id or not 0 < binding["previous_authority_epoch"] < epoch:
            raise ValueError("source authority not retired")
        # This is the existing Backend operation ID, computed now from the
        # validated original primary, never a digest supplied by the old app.
        session_replacement._confirm(runtime, binding, hashlib.sha256(state["raw"]).hexdigest(),
                                     epoch, os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"])
        if not exists:
            runtime._write_binding_file(path, encoded)
        if runtime._read_acp_binding(session) != mapped:
            raise ValueError("mapped primary changed")
    finally:
        session_isolation._unlock(fd)
