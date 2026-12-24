"""Single-session qualification only. Input is a frozen disposable rc2 workspace."""
import hashlib
import json
import os
from pathlib import Path
import re

from app import session_isolation, session_replacement
from app.runtime import SessionConflict

OLD = Path("/var/lib/byq/dsh-sessions/dsh-v0.2.0-rc.2-acp") / os.environ["A3_WORKSPACE"]
NEW = OLD.parent.parent / "dsh-v0.3.0-rc.4-acp" / OLD.name


def checked(raw, proof, state, token):
    if os.getenv("A3_HISTORICAL"):
        # Explicit source selection only. Never downgrade on missing/invalid proof.
        if proof is not None:
            raise ValueError("unexpected checkpoint for historical source")
        return settled(json.loads(raw), raw, state)
    if proof is None:
        raise ValueError("signed source required")
    checkpoint = json.loads(proof)
    if json.dumps(checkpoint, sort_keys=True, separators=(",", ":")).encode() != proof:
        raise ValueError("noncanonical checkpoint")
    envelope = session_isolation.verified(checkpoint, session_replacement._key(token))
    if envelope["schema_version"] != session_replacement._SCHEMA:
        raise ValueError("unexpected checkpoint")
    return settled(envelope["binding"], raw, state)


def settled(binding, raw, state):
    if (json.dumps(binding, sort_keys=True, separators=(",", ":")).encode() != raw
            or binding["schema_version"] != "byq-acp-root-binding.v1"
            or not session_replacement._eligible(binding)
            or binding["session_id"] != state["session"] or binding["workspace_id"] != OLD.name
            or any(binding[key] != state[key] for key in ("owner_principal", "workspace_id", "trace_id", "sequence"))
            or binding["previous_boot_id"] != state["boot"]
            or binding["settlement_receipt"] != state["receipt"]
            or binding["native_session_id"] != state["native"]):
        raise ValueError("unproven predecessor")
    cwd = Path(binding["cwd"])
    if (cwd.parent != OLD or cwd.resolve(strict=True) != cwd
            or not re.fullmatch(r"session-[0-9a-f]{32}", cwd.name)):
        raise ValueError("invalid predecessor directory")
    return binding


def relocate(runtime, path, state):
    src = OLD / "byq-acp-bindings" / (state["session"] + ".json")
    assert path == NEW / "byq-acp-bindings" / src.name
    assert src.resolve(strict=True) == src and path.resolve() == path
    assert os.statvfs(OLD).f_flag & os.ST_RDONLY
    assert not os.path.lexists(path.parent)
    read = runtime._read_locked_acp_binding_payload
    raw = read(src)
    historical = bool(os.getenv("A3_HISTORICAL"))
    expected = {src, src.with_suffix(".lock")}
    if not historical:
        expected.add(src.with_suffix(".replacement"))
    if not historical:
        assert set(src.parent.iterdir()) == expected
    proof = None if historical else read(src.with_suffix(".replacement"))
    token = os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"]
    binding = checked(raw, proof, state, token)
    cases = [(raw, proof, dict(state, **{k: None}), token) for k in
             ("owner_principal", "workspace_id", "session", "trace_id", "sequence", "receipt", "native", "boot")]
    cases.append((raw+b" ", proof, state, token))
    if historical:
        cases.extend([(raw, b"{}", state, token), (raw, proof, dict(state, receipt={}), token)])
    else:
        cases.extend([(raw, proof+b" ", state, token), (raw, proof, state, token+"x")])
    # Even a correctly signed but unsettled predecessor cannot be promoted.
    for field, value in (("closed", True), ("cleanup_unconfirmed", True),
                         ("process_exit_confirmed", False), ("recovery_boundary", {})):
        invalid = dict(binding, **{field: value})
        if historical:
            altered = json.dumps(invalid, sort_keys=True, separators=(",", ":")).encode()
            cases.append((altered, None, state, token))
            continue
        signed = session_isolation.signed(dict(schema_version=session_replacement._SCHEMA, binding=invalid),
                                          session_replacement._key(token))
        cases.append((json.dumps(invalid, sort_keys=True, separators=(",", ":")).encode(),
                      json.dumps(signed, sort_keys=True, separators=(",", ":")).encode(), state, token))
    for case in cases:
        try:
            checked(*case)
        except ValueError:
            continue
        raise AssertionError("unverified predecessor accepted")
    print("PASS rejected predecessor mismatches", len(cases))
    if historical:
        from historical import install, receipt_from_trace, store
        events = store().read(state["session"])
        for malformed in (events[:-1], events[1:], events+[events[-1]],
                          events[:-1]+[dict(events[-1], payload={"reason": "ended"})],
                          events[:-2]+[dict(events[-2], kind="session.failed"), events[-1]]):
            try:
                receipt_from_trace(malformed, state["session"], state["trace_id"], state["receipt"])
            except ValueError:
                continue
            raise AssertionError("unsafe public trace accepted")
        print("PASS rejected incomplete, shifted, duplicate, ended and forged terminal traces")
        scope = {k: state[k] for k in ("owner_principal", "workspace_id", "trace_id")}
        install(runtime, state["session"], state["cid"], scope)
        assert read(src) == raw
        return
    epoch = runtime.require_current_backend_authority()
    assert binding["previous_boot_id"] != runtime.boot_id and 0 < binding["previous_authority_epoch"] < epoch
    session_replacement._confirm(runtime, binding, hashlib.sha256(raw).hexdigest(), epoch, token)
    path.parent.mkdir(mode=0o700)
    # Negative control on a fresh, private test volume, before admitting any requests.
    runtime._write_binding_file(path, raw)
    try:
        runtime._read_acp_binding(path.stem)
    except SessionConflict as exc:
        assert "working directory" in str(exc)
        print("PASS unchanged old cwd rejected")
    else:
        raise AssertionError("old path was accepted")
    path.unlink()
    mapped = dict(binding, cwd=str(NEW / Path(binding["cwd"]).name))
    assert not os.path.lexists(mapped["cwd"])
    runtime._write_binding_file(path, json.dumps(mapped, sort_keys=True, separators=(",", ":")).encode())
    assert runtime._read_acp_binding(path.stem) == mapped
    assert read(src) == raw and set(src.parent.iterdir()) == expected
    if not historical:
        assert read(src.with_suffix(".replacement")) == proof
