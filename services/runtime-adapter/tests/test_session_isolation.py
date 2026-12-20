from pathlib import Path
from types import SimpleNamespace
import hashlib
import json
import threading

import pytest

from app import session_isolation as isolation
from app.runtime import RuntimeAdapter, SessionConflict
import sys
sys.path.insert(0, str(Path(__file__).parent))
from test_acp_product_slot_runtime import slot_runtime, _create, _run_to_idle


def test_eligibility_is_written_before_start_and_rotated_for_next_root(slot_runtime, monkeypatch):
    runtime, compatibility, _ = slot_runtime
    monkeypatch.setenv("BYQ_SESSION_ISOLATION_KEY", "ab" * 32)  # gitleaks:allow
    _create(runtime, "eligible-session", "workspace_slot_a")
    record = runtime._get("eligible-session")
    marker = isolation._path(runtime, record.session_id, record.workspace_id, ".isolation-eligible")
    assert not marker.exists()
    root, receipt = _run_to_idle(runtime, record.session_id, "first")
    value = isolation.verified(isolation._read(runtime, marker), bytes.fromhex("ab" * 32))
    assert value["scope"]["root_run_id"] == root
    runtime.acknowledge_terminal(record.session_id, receipt)
    next_root, next_receipt = _run_to_idle(runtime, record.session_id, "second")
    value = isolation.verified(isolation._read(runtime, marker), bytes.fromhex("ab" * 32))
    assert value["scope"]["root_run_id"] == next_root != root
    runtime.acknowledge_terminal(record.session_id, next_receipt)


def test_marker_write_failure_never_starts(slot_runtime, monkeypatch):
    runtime, compatibility, _ = slot_runtime
    monkeypatch.setenv("BYQ_SESSION_ISOLATION_KEY", "invalid")
    _create(runtime, "invalid-key-session", "workspace_slot_a")
    with pytest.raises((ValueError, SessionConflict)):
        runtime.submit_prompt("invalid-key-session", "hello", conversation_context=[])
    assert compatibility.start_attempts == []
    assert not runtime._get("invalid-key-session").cleanup_unconfirmed


def test_signed_envelope_rejects_mutation():
    secret = bytes.fromhex("ab" * 32)
    envelope = isolation.signed({"scope": "first"}, secret)
    assert isolation.verified(envelope, secret) == {"scope": "first"}
    envelope["payload"]["scope"] = "second"
    with pytest.raises(ValueError):
        isolation.verified(envelope, secret)


class FakeAdapter:
    _read_locked_acp_binding_payload = staticmethod(RuntimeAdapter._read_locked_acp_binding_payload)
    _replace_acp_binding_payload = staticmethod(RuntimeAdapter._replace_acp_binding_payload)
    _acp_product_slots = True
    boot_id = "b" * 32

    def __init__(self, path):
        self.path = path
        self._lock = threading.RLock()
        self._sessions = {}
        self._compatibility = SimpleNamespace(product_slots=SimpleNamespace(
            verify_local_validation_cleanup=lambda scope: ({"cleanup": "proven",
                "runner_instance_id": "f" * 64}, "e" * 64)))

    def _acp_binding_path(self, session, workspace):
        return self.path / (session + ".json")

    def _read_acp_binding(self, session, **kwargs):
        return json.loads((self.path / (session + ".json")).read_bytes())

    def require_current_backend_authority(self):
        return 2


def setup_old(tmp_path, monkeypatch):
    monkeypatch.setenv("BYQ_SESSION_ISOLATION_KEY", "ab" * 32)  # gitleaks:allow
    adapter = FakeAdapter(tmp_path)
    binding = {"schema_version": "byq-acp-root-binding.v1", "workspace_id": "workspace_a",
        "owner_principal": "alice", "session_id": "old", "trace_id": "trace-old",
        "root_run_id": "a" * 32, "previous_boot_id": "c" * 32, "previous_authority_epoch": 1,
        "runtime_generation": "generation-" + "d" * 32, "cwd": str(tmp_path / ("root-" + "a" * 32)),
        "native_session_id": "native", "domain_call_sequence": 0, "domain_call_drained_sequence": 0,
        "settlement_receipt": None, "closed": False, "process_exit_confirmed": False}
    path = adapter._acp_binding_path("old", "workspace_a")
    adapter._replace_acp_binding_payload(path, isolation.canonical_product_json(binding))
    mark = isolation.eligible(binding, isolation.scope_from_binding(binding), 1)
    adapter._replace_acp_binding_payload(path.with_suffix(".isolation-eligible"),
        isolation.canonical_product_json(isolation.signed(mark, bytes.fromhex("ab" * 32))))
    candidate = SimpleNamespace(session_id="new", workspace_id="workspace_a", owner_principal="alice")
    return adapter, candidate, path


def test_handoff_ack_is_durable_and_idempotent(tmp_path, monkeypatch):
    adapter, candidate, path = setup_old(tmp_path, monkeypatch)
    original = path.read_bytes()
    requests = []
    def request(_adapter, workspace, body, secret):
        requests.append(body)
        stable = body if body["stage"] == "prepare" else body["proof"]
        op = isolation.digest({k: v for k, v in stable.items() if k not in {"boot_id", "session_id"}})
        if body["stage"] == "finalize":
            ack = {"operation_id": op, "snapshot_sha256": "1" * 64,
                   "binding_sha256": hashlib.sha256(original).hexdigest(), "cleanup_sha256": "e" * 64}
            assert body["ack_sha256"] == isolation.digest(ack)
            assert isolation.verified(isolation._read(adapter, path.with_suffix(".isolation-ack")), secret) == ack
        return {"operation_id": op, "snapshot_sha256": "1" * 64,
                "status": "prepared" if body["stage"] == "prepare" else "isolated"}
    monkeypatch.setattr(isolation, "_request", request)
    isolation.isolate_previous(adapter, candidate)
    assert [r["stage"] for r in requests] == ["prepare", "finalize"]
    assert path.read_bytes() == original
    with pytest.raises(SessionConflict, match="session isolated"):
        isolation.assert_not_isolated(adapter, "old", "workspace_a")
    isolation.isolate_previous(adapter, candidate)
    assert len(requests) == 2


def test_failed_finalize_keeps_ack_and_retries(tmp_path, monkeypatch):
    adapter, candidate, path = setup_old(tmp_path, monkeypatch)
    calls = []
    def request(_adapter, workspace, body, secret):
        calls.append(body["stage"])
        proof = body if body["stage"] == "prepare" else body["proof"]
        op = isolation.digest({k: v for k, v in proof.items() if k not in {"boot_id", "session_id"}})
        if body["stage"] == "finalize" and calls.count("finalize") == 1:
            raise ValueError("lost response")
        return {"operation_id": op, "snapshot_sha256": "1" * 64,
                "status": "prepared" if body["stage"] == "prepare" else "isolated"}
    monkeypatch.setattr(isolation, "_request", request)
    isolation.isolate_previous(adapter, candidate)
    assert path.with_suffix(".isolation-ack").exists()
    assert not path.with_suffix(".isolation-done").exists()
    isolation.isolate_previous(adapter, candidate)
    assert calls == ["prepare", "finalize", "prepare", "finalize"]
    assert path.with_suffix(".isolation-done").exists()


@pytest.mark.parametrize("case", ["same-session", "live", "bad-marker", "undrained", "foreign", "no-cleanup"])
def test_unproven_roots_never_handoff(tmp_path, monkeypatch, case):
    adapter, candidate, path = setup_old(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(isolation, "_request", lambda *args: calls.append(args))
    if case == "same-session":
        candidate.session_id = "old"
    elif case == "live":
        adapter._sessions["old"] = object()
    elif case == "bad-marker":
        path.with_suffix(".isolation-eligible").write_bytes(b"{}")
    elif case == "undrained":
        value = json.loads(path.read_bytes())
        value["domain_call_sequence"] = 1
        adapter._replace_acp_binding_payload(path, isolation.canonical_product_json(value))
    elif case == "foreign":
        candidate.owner_principal = "bob"
    else:
        def fail(_scope):
            raise RuntimeError("no signed cleanup")
        adapter._compatibility.product_slots.verify_local_validation_cleanup = fail
    isolation.isolate_previous(adapter, candidate)
    assert not calls
    assert not path.with_suffix(".isolation-ack").exists()


def test_cleanup_signature_required_before_backend_contact(tmp_path, monkeypatch):
    import hmac
    import os
    from app.acp_product_slot_client import read_product_cleanup_receipt_with_sha256
    from packages.contracts.acp_product_slot import (
        PRODUCT_CLEANUP_RECEIPT_DIRECTORY, PRODUCT_CLEANUP_RECEIPT_SCHEMA,
        PRODUCT_RUNNER_REPLY_HMAC_PREFIX, product_scope_digest,
    )

    adapter, candidate, path = setup_old(tmp_path, monkeypatch)
    scope = isolation.scope_from_binding(json.loads(path.read_bytes()))
    directory = tmp_path / PRODUCT_CLEANUP_RECEIPT_DIRECTORY
    directory.mkdir()
    target = directory / (product_scope_digest(scope) + ".json")
    control = os.urandom(32)
    receipt = dict(scope, schema_version=PRODUCT_CLEANUP_RECEIPT_SCHEMA,
                   scope_digest=product_scope_digest(scope), runner_instance_id="a"*64,
                   cleanup="proven", reason="process_exit", code=0, signal=None)
    mac = hmac.new(control, PRODUCT_RUNNER_REPLY_HMAC_PREFIX + isolation.canonical_product_json(receipt),
                   "sha256").hexdigest()
    adapter._compatibility.product_slots.verify_local_validation_cleanup = (
        lambda expected: read_product_cleanup_receipt_with_sha256(tmp_path, control, expected))
    seen = []
    def reject_at_prepare(adapter, workspace, body, secret):
        seen.append(body["stage"])
        raise ValueError("stop after verification")
    monkeypatch.setattr(isolation, "_request", reject_at_prepare)
    target.write_bytes(isolation.canonical_product_json(dict(receipt, mac="0"*64)))
    isolation.isolate_previous(adapter, candidate)
    assert not seen
    target.write_bytes(isolation.canonical_product_json(dict(receipt, mac=mac)))
    isolation.isolate_previous(adapter, candidate)
    assert seen == ["prepare"]
    assert not path.with_suffix(".isolation-ack").exists()
    monkeypatch.delenv("BYQ_SESSION_ISOLATION_KEY")
    isolation.isolate_previous(adapter, candidate)
    assert seen == ["prepare"]
