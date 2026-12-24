"""Process-level durability and admission fences for approval continuations."""
import hashlib
import json
import multiprocessing
import os

import pytest

from app.approval_prompt_receipts import ApprovalPromptReceipts
from app.runtime import RuntimeAdapter, SessionConflict
from .test_business_recovery import _root_scoped_adapter
from .test_process_cleanup import FakeHarness

KEY = "approval-continuation-agent_approval_" + "a" * 32
SCOPE = ("alice", "workspace_alice", "trace")
CONTENT = "Synthetic approval continuation"
DIGEST = hashlib.sha256(CONTENT.encode()).hexdigest()


def _accept_once(root, run_id, result):
    store = ApprovalPromptReceipts(root)
    try:
        store.accept("session", KEY, DIGEST, SCOPE, run_id)
        result.put("accepted")
    except ValueError:
        result.put("conflict")


def _prepare_then_exit(root):
    ApprovalPromptReceipts(root).prepare("session", KEY, DIGEST, SCOPE)
    os._exit(0)


def test_prepared_and_accepted_survive_process_exit_and_competing_writers(tmp_path):
    ctx = multiprocessing.get_context("fork")
    root = tmp_path / "receipts"
    p = ctx.Process(target=_prepare_then_exit, args=(root,))
    p.start()
    p.join(10)
    assert p.exitcode == 0
    store = ApprovalPromptReceipts(root)
    assert store.inspect("session", KEY, DIGEST)["state"] == "prepared"
    assert store.inspect("other", KEY, DIGEST)["state"] == "outcome_unknown"
    queue = ctx.Queue()
    children = [ctx.Process(target=_accept_once, args=(root, ch * 32, queue)) for ch in ("b", "c")]
    for child in children:
        child.start()
    for child in children:
        child.join(10)
        assert child.exitcode == 0
    assert sorted(queue.get(timeout=2) for _ in children) == ["accepted", "conflict"]
    receipt = ApprovalPromptReceipts(root).inspect("session", KEY, DIGEST)
    assert receipt["state"] == "accepted" and receipt["run_id"] in ("b" * 32, "c" * 32)
    assert store.prepare("session", KEY, DIGEST, SCOPE) == receipt
    with pytest.raises(ValueError):
        store.prepare("session", KEY, DIGEST, ("bob", *SCOPE[1:]))
    with pytest.raises(ValueError):
        store.inspect("session", KEY, "0" * 64)
    with pytest.raises(ValueError):
        store.inspect("session", KEY, DIGEST, ("bob", *SCOPE[1:]))


def test_receipt_fsync_failure_never_dispatches_model(tmp_path, monkeypatch):
    FakeHarness.reset()
    monkeypatch.setenv("BYQ_APPROVAL_RECEIPT_ROOT", str(tmp_path / "receipts"))
    adapter = _root_scoped_adapter(tmp_path, monkeypatch)
    called = []
    monkeypatch.setattr(adapter._compatibility, "run_prepared_prompt", lambda *a: called.append(a))
    monkeypatch.setattr(ApprovalPromptReceipts, "accept", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    try:
        adapter.create_session("session", "trace", "alice", "workspace_alice")
        with pytest.raises(OSError):
            adapter.submit_prompt("session", CONTENT, idempotency_key=KEY, require_model_key=True,
                                  conversation_context=[])
        assert not called
        assert adapter.reconcile_prompt("session", KEY, DIGEST)["state"] == "prepared"
    finally:
        adapter.close()
        FakeHarness.allow_run.set()


def test_live_session_cannot_read_another_owner_receipt(tmp_path, monkeypatch):
    FakeHarness.reset()
    monkeypatch.setenv("BYQ_APPROVAL_RECEIPT_ROOT", str(tmp_path / "receipts"))
    adapter = _root_scoped_adapter(tmp_path, monkeypatch)
    try:
        ApprovalPromptReceipts(tmp_path / "receipts").prepare("session", KEY, DIGEST, SCOPE)
        adapter.create_session("session", "trace", "bob", "workspace_alice")
        with pytest.raises(SessionConflict):
            adapter.reconcile_prompt("session", KEY, DIGEST)
        with pytest.raises(SessionConflict):
            adapter.prepare_approval_prompt("session", KEY, DIGEST)
    finally:
        adapter.close()
        FakeHarness.allow_run.set()


def test_missing_store_configuration_fails_closed(tmp_path, monkeypatch):
    FakeHarness.reset()
    monkeypatch.delenv("BYQ_APPROVAL_RECEIPT_ROOT", raising=False)
    adapter = _root_scoped_adapter(tmp_path, monkeypatch)
    try:
        adapter.create_session("session", "trace", "alice", "workspace_alice")
        assert adapter.reconcile_prompt("session", KEY, DIGEST)["state"] == "outcome_unknown"
        with pytest.raises(SessionConflict):
            adapter.prepare_approval_prompt("session", KEY, DIGEST)
        with pytest.raises(SessionConflict):
            adapter.submit_prompt("session", CONTENT, idempotency_key=KEY, require_model_key=True)
    finally:
        adapter.close()
        FakeHarness.allow_run.set()


def _exit_before_accept(root, marker):
    from unittest.mock import patch
    from _pytest.monkeypatch import MonkeyPatch
    patcher = MonkeyPatch()
    patcher.setenv("BYQ_APPROVAL_RECEIPT_ROOT", str(root / "receipts"))
    FakeHarness.reset()
    adapter = _root_scoped_adapter(root, patcher)
    def dispatch(*args):
        marker.write_text("unexpected")
    adapter._compatibility.run_prepared_prompt = dispatch
    adapter.create_session("session", "trace", "alice", "workspace_alice")
    with patch.object(ApprovalPromptReceipts, "accept", lambda *args: os._exit(12)):
        adapter.submit_prompt("session", CONTENT, idempotency_key=KEY, require_model_key=True,
                              conversation_context=[])
    os._exit(13)


def test_crash_before_durable_acceptance_can_be_safely_submitted(tmp_path, monkeypatch):
    import threading
    ctx = multiprocessing.get_context("fork")
    marker = tmp_path / "dispatch"
    child = ctx.Process(target=_exit_before_accept, args=(tmp_path, marker))
    child.start()
    child.join(10)
    assert child.exitcode == 12
    assert not marker.exists()
    root = tmp_path / "receipts"
    assert ApprovalPromptReceipts(root).inspect("session", KEY, DIGEST)["state"] == "prepared"
    monkeypatch.setenv("BYQ_APPROVAL_RECEIPT_ROOT", str(root))
    FakeHarness.reset()
    adapter = _root_scoped_adapter(tmp_path, monkeypatch)
    done = threading.Event()
    def dispatch(*args):
        marker.write_text("once")
        done.set()
    monkeypatch.setattr(adapter._compatibility, "run_prepared_prompt", dispatch)
    try:
        adapter.create_session("session", "trace", "alice", "workspace_alice")
        run_id = adapter.submit_prompt("session", CONTENT, idempotency_key=KEY,
                                        require_model_key=True, conversation_context=[])
        assert done.wait(5)
        assert marker.read_text() == "once"
        assert adapter.reconcile_prompt("session", KEY, DIGEST)["run_id"] == run_id
        assert adapter.submit_prompt("session", CONTENT, idempotency_key=KEY,
                                     require_model_key=True, conversation_context=[]) == run_id
    finally:
        adapter.close()
        FakeHarness.allow_run.set()


def test_submit_waits_for_worker_preparation_and_durable_acceptance(tmp_path, monkeypatch):
    import threading
    FakeHarness.reset()
    root = tmp_path / "receipts"
    monkeypatch.setenv("BYQ_APPROVAL_RECEIPT_ROOT", str(root))
    adapter = _root_scoped_adapter(tmp_path, monkeypatch)
    preparing, release, finished, dispatched = (threading.Event() for _ in range(4))
    original_prepare = adapter._compatibility.prepare_prompt
    result = []

    def prepare(*args):
        preparing.set()
        assert release.wait(5)
        return original_prepare(*args)

    def dispatch(*args):
        assert ApprovalPromptReceipts(root).inspect("session", KEY, DIGEST)["state"] == "accepted"
        dispatched.set()
        return "completed"

    monkeypatch.setattr(adapter._compatibility, "prepare_prompt", prepare)
    monkeypatch.setattr(adapter._compatibility, "run_prepared_prompt", dispatch)
    try:
        adapter.create_session("session", "trace", "alice", "workspace_alice")

        def submit():
            result.append(adapter.submit_prompt("session", CONTENT, idempotency_key=KEY,
                                                require_model_key=True, conversation_context=[]))
            finished.set()

        submitter = threading.Thread(target=submit)
        submitter.start()
        assert preparing.wait(5)
        assert not finished.is_set()
        assert ApprovalPromptReceipts(root).inspect("session", KEY, DIGEST)["state"] == "prepared"
        release.set()
        assert finished.wait(5) and dispatched.wait(5)
        submitter.join(5)
        assert ApprovalPromptReceipts(root).inspect("session", KEY, DIGEST)["run_id"] == result[0]
    finally:
        release.set()
        adapter.close()
        FakeHarness.allow_run.set()


def _exit_at_provider_boundary(root):
    import threading
    from _pytest.monkeypatch import MonkeyPatch
    patcher = MonkeyPatch()
    patcher.setenv("BYQ_APPROVAL_RECEIPT_ROOT", str(root / "receipts"))
    FakeHarness.reset()
    adapter = _root_scoped_adapter(root, patcher)
    # The provider may have received the request when a process disappears
    # here. The durable admission must prevent any automatic second call.
    adapter._compatibility.run_prepared_prompt = lambda *args: os._exit(14)
    adapter.create_session("session", "trace", "alice", "workspace_alice")
    adapter.submit_prompt("session", CONTENT, idempotency_key=KEY,
                          require_model_key=True, conversation_context=[])
    threading.Event().wait(10)
    os._exit(15)


def test_crash_at_provider_boundary_never_replays_accepted_prompt(tmp_path, monkeypatch):
    ctx = multiprocessing.get_context("fork")
    child = ctx.Process(target=_exit_at_provider_boundary, args=(tmp_path,))
    child.start()
    child.join(10)
    assert child.exitcode == 14
    root = tmp_path / "receipts"
    receipt = ApprovalPromptReceipts(root).inspect("session", KEY, DIGEST)
    assert receipt["state"] == "accepted"
    monkeypatch.setenv("BYQ_APPROVAL_RECEIPT_ROOT", str(root))
    FakeHarness.reset()
    adapter = _root_scoped_adapter(tmp_path, monkeypatch)
    monkeypatch.setattr(adapter._compatibility, "run_prepared_prompt",
                        lambda *args: pytest.fail("provider prompt was replayed"))
    try:
        adapter.create_session("session", "trace", "alice", "workspace_alice")
        assert adapter.submit_prompt("session", CONTENT, idempotency_key=KEY,
                                     require_model_key=True, conversation_context=[]) == receipt["run_id"]
        assert adapter._get("session").active_run is None
    finally:
        adapter.close()
        FakeHarness.allow_run.set()
