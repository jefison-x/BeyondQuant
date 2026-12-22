from __future__ import annotations

import threading
import json
import hashlib
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.runtime as runtime_module
from app.compat.types import RuntimeObservation
from app.identifiers import MAX_IDENTIFIER_LENGTH
from app.runtime import (
    ModelCredentialUnavailable, RuntimeAdapter, SESSION_FAILED_DETAIL,
    SESSION_LOST_DETAIL, SessionConflict, SessionStatus,
)
from .runtime_test_support import (
    FakeCompatibility, NotificationDTO as Notification, installed_sdk_version,
)


class FakeHarness:
    instances: list["FakeHarness"] = []
    run_started = threading.Event()
    allow_run = threading.Event()
    finish_reason = "completed"

    def __init__(self, config: object) -> None:
        self.config = config
        self.started = False
        self.closed = False
        self.run_count = 0
        self.session_id = ""
        self.last_content = ""
        self.__class__.instances.append(self)

    @classmethod
    def reset(cls) -> None:
        cls.instances.clear()
        cls.run_started.clear()
        cls.allow_run.clear()
        cls.finish_reason = "completed"

    def start(self) -> None:
        self.started = True

    def start_session(self, session_id: str) -> "FakeHarness":
        self.session_id = session_id
        return self

    def run(self, content: str, *, on_notification: object) -> SimpleNamespace:
        self.run_count += 1
        self.last_content = content
        self.__class__.run_started.set()
        self.__class__.allow_run.wait(timeout=2.0)
        return SimpleNamespace(finish_reason=self.__class__.finish_reason)

    def close(self) -> None:
        self.closed = True
        self.__class__.allow_run.set()


def test_release_rejects_inflight_process_initialization(adapter, monkeypatch):
    entered, proceed = threading.Event(), threading.Event()
    errors = []
    original = FakeHarness.start

    def blocked_start(harness):
        entered.set()
        assert proceed.wait(3)
        original(harness)

    def initialize():
        try:
            adapter.create_session("starting-race", "race-trace")
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(FakeHarness, "start", blocked_start)
    worker = threading.Thread(target=initialize)
    worker.start()
    try:
        assert entered.wait(2)
        with pytest.raises(SessionConflict):
            adapter.release_session("starting-race")
        proceed.set()
        worker.join(3)
        assert not worker.is_alive()
        assert not errors
        assert adapter._get("starting-race").status == SessionStatus.READY
    finally:
        proceed.set()
        worker.join(3)
        adapter.close()
        for harness in FakeHarness.instances:
            harness.close()


def test_shutdown_cannot_publish_a_late_initialized_process(adapter, monkeypatch):
    entered, proceed = threading.Event(), threading.Event()
    errors = []
    original = FakeHarness.start

    def blocked_start(harness):
        entered.set()
        assert proceed.wait(3)
        original(harness)

    def initialize():
        try:
            adapter.create_session("shutdown-race", "race-trace")
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(FakeHarness, "start", blocked_start)
    worker = threading.Thread(target=initialize)
    worker.start()
    try:
        assert entered.wait(2)
        record = adapter._get("shutdown-race")
        adapter.close()
        proceed.set()
        worker.join(3)
        assert not worker.is_alive()
        assert record.status == SessionStatus.CLOSED
        assert all(harness.closed for harness in FakeHarness.instances)
        assert errors and isinstance(errors[0], SessionConflict)
    finally:
        proceed.set()
        worker.join(3)
        adapter.close()
        for harness in FakeHarness.instances:
            harness.close()


@pytest.mark.parametrize("lost_state", ["failed", "interrupted", "absent-harness"])
def test_lost_resume_does_not_start_or_mutate_session(adapter, lost_state):
    adapter.create_session("failed-init", "failed-init-trace")
    record = adapter._get("failed-init")
    original_harness = record.harness
    if lost_state == "failed":
        record.status = SessionStatus.FAILED
        expected_detail = SESSION_FAILED_DETAIL
    elif lost_state == "interrupted":
        adapter.submit_prompt("failed-init", "synthetic request")
        assert FakeHarness.run_started.wait(1)
        adapter.cancel_session("failed-init", "hard")
        expected_detail = SESSION_LOST_DETAIL
    else:
        assert record.current_generation is not None
        record.current_generation.harness = None
        expected_detail = SESSION_LOST_DETAIL

    state_before = (
        record.status, list(record.history), record.sequence, record.continuity,
        record.current_generation, record.interrupted_run_id,
    )
    try:
        with pytest.raises(SessionConflict) as exc:
            adapter.resume_session("failed-init")
        assert str(exc.value) == expected_detail
        assert len(FakeHarness.instances) == 1
        assert (
            record.status, list(record.history), record.sequence, record.continuity,
            record.current_generation, record.interrupted_run_id,
        ) == state_before
        if lost_state == "absent-harness":
            assert record.harness is None
            assert original_harness is not None
    finally:
        adapter.close()
        for harness in FakeHarness.instances:
            harness.close()


def release_compatibility(tmp_path: Path) -> object:
    executable = tmp_path / "candidate-dsh"
    executable.write_text("candidate", encoding="utf-8")
    return FakeCompatibility(executable)


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> RuntimeAdapter:
    FakeHarness.reset()
    monkeypatch.delenv("BYQ_CREDENTIAL_RESOLVER_TOKEN", raising=False)
    # These shared unit fixtures exercise session-scoped behavior. Root-turn
    # process ownership has its own fixture that supplies a verified profile.
    monkeypatch.setenv("BYQ_DSH_PROCESS_OWNERSHIP", "session")
    monkeypatch.setenv("BYQ_DSH_RUNTIME_ROOT", str(tmp_path / "runtime"))
    composition = tmp_path / "composition.yml"
    composition.write_text("[]\n", encoding="utf-8")
    monkeypatch.setenv("BYQ_DSH_COMPOSITION", str(composition))
    monkeypatch.setenv("DSH_SESSION_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setenv("BYQ_DSH_RUN_TIMEOUT_SECONDS", "3600")
    monkeypatch.setenv("BYQ_DSH_SUBAGENT_TIMEOUT_SECONDS", "3600")
    monkeypatch.setenv("BYQ_DSH_NO_PROGRESS_TIMEOUT_SECONDS", "3600")
    return RuntimeAdapter(release_compatibility(tmp_path))


def wait_for_status(adapter: RuntimeAdapter, session_id: str, status: str) -> None:
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        record = adapter._get(session_id)
        if adapter.describe_session(record)["status"] == status:
            return
        time.sleep(0.01)
    raise AssertionError(f"session did not reach {status}")


@pytest.mark.parametrize("finish_reason", ["max-tokens", "aborted", "future-unknown"])
def test_incomplete_model_finish_is_never_a_success_result(adapter: RuntimeAdapter, finish_reason: str) -> None:
    FakeHarness.finish_reason = finish_reason
    try:
        adapter.create_session("incomplete", "incomplete-trace")
        receipt = adapter.submit_prompt("incomplete", "synthetic incomplete outcome")
        FakeHarness.allow_run.set()
        deadline = time.monotonic() + 2.0
        record = adapter._get("incomplete")
        while record.active_run is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert record.status == SessionStatus.FAILED
        terminal = [item for item in record.history if item["kind"] in {"session.result", "session.failed"}]
        assert len(terminal) == 1
        assert terminal[0]["kind"] == "session.failed"
        assert terminal[0]["payload"]["run_id"] == receipt
    finally:
        adapter.close()


@pytest.mark.parametrize("fresh", [[], [{"role": "user", "content": "沪深300近三年周调仓"}]])
def test_prompt_can_atomically_replace_prepared_public_context(adapter, fresh):
    try:
        adapter.create_session("fresh-context", "fresh-trace",
                               conversation_context=[{"role": "user", "content": "旧研究对象"}])
        root = adapter.submit_prompt("fresh-context", "继续研究", idempotency_key="fresh-prompt-key",
                                    conversation_context=fresh)
        assert FakeHarness.run_started.wait(1)
        content = FakeHarness.instances[0].last_content
        assert "旧研究对象" not in content
        assert ("沪深300近三年周调仓" in content) == bool(fresh)
        # A retry must preserve the original root without consuming another
        # projection or executing again, even if a caller supplies bad context.
        assert adapter.submit_prompt("fresh-context", "继续研究", idempotency_key="fresh-prompt-key",
                                     conversation_context={"invalid": True}) == root
        assert FakeHarness.instances[0].run_count == 1
    finally:
        adapter.close()


def test_prompt_rejects_invalid_context_before_claiming_root(adapter):
    try:
        adapter.create_session("invalid-context", "invalid-trace")
        with pytest.raises(ValueError):
            adapter.submit_prompt("invalid-context", "继续", idempotency_key="invalid-context-key",
                                  conversation_context=[{"role": "system", "content": "not public"}])
        record = adapter._get("invalid-context")
        assert record.status == SessionStatus.READY
        assert record.active_run is None
        assert not record.prompt_idempotency
        assert FakeHarness.instances[0].run_count == 0
    finally:
        adapter.close()


def test_registration_observation_uses_captured_turn_without_exposing_arguments(adapter: RuntimeAdapter):
    from packages.contracts.agent_run_lifecycle import registration_fingerprint

    try:
        adapter.create_session("binding", "binding-trace", "alice", "workspace_alice")
        root_id = adapter.submit_prompt("binding", "synthetic registration")
        record = adapter._get("binding")
        run = record.active_run
        notice = RuntimeObservation(kind="tool.call", session_id=record.runtime_session_id,
            root_session=True, runtime_activity=True, event_sequence=1, call_id="register",
            tool_name="mcp__byq__byq_agent_run_start", registration_key="private-registration-key")
        for _ in range(2):
            adapter._on_notification(record, notice, source_run=run, source_runtime_session_id=record.runtime_session_id)
        bindings = [item for item in record.history if item["kind"] == "agent.run.registration"]
        assert len(bindings) == 1
        assert bindings[0]["payload"] == {
            "schema_version": "agent-run-registration-observed.v1", "run_id": root_id,
            "registration_fingerprint": registration_fingerprint(
                "alice", "workspace_alice", "byq-product-agent-binding", "binding-trace", "binding",
                FakeHarness.instances[0].config.env["BYQ_DSH_RUN_ID"], "private-registration-key"),
        }
        serialized = json.dumps(record.history)
        assert "private-registration-key" not in serialized
        assert record.runtime_generation not in serialized
        adapter.cancel_session("binding", "hard")
        adapter._on_notification(record, notice, source_run=run, source_runtime_session_id=record.runtime_session_id)
        assert len([item for item in record.history if item["kind"] == "agent.run.registration"]) == 1
    finally:
        adapter.close()


def test_product_process_cannot_start_next_turn_until_exact_terminal_ack(adapter):
    from packages.contracts.agent_run_lifecycle import lifecycle_receipt, project_lifecycle_event
    try:
        adapter.create_session("ack-barrier", "ack-trace", "alice", "workspace_alice")
        first = adapter.submit_prompt("ack-barrier", "first", idempotency_key="original-prompt")
        FakeHarness.allow_run.set()
        wait_for_status(adapter, "ack-barrier", SessionStatus.IDLE)
        record = adapter._get("ack-barrier")
        terminal = next(item for item in record.history if item["kind"] == "session.result")
        receipt = lifecycle_receipt(project_lifecycle_event(terminal, "ack-barrier", "ack-trace"))
        with pytest.raises(SessionConflict, match="cleanup"):
            adapter.submit_prompt("ack-barrier", "second")
        assert adapter.submit_prompt("ack-barrier", "first", idempotency_key="original-prompt") == first
        assert FakeHarness.instances[0].run_count == 1
        for invalid in ({**receipt, "event_sha256": "0" * 64}, {**receipt, "sequence": receipt["sequence"] + 1},
                        {**receipt, "root_run_id": "f" * 32}, {**receipt, "extra": True},
                        {**receipt, "sequence": float(receipt["sequence"])}):
            with pytest.raises(SessionConflict):
                adapter.acknowledge_terminal("ack-barrier", invalid)
        assert adapter.acknowledge_terminal("ack-barrier", receipt) == {"receipt": receipt}
        assert adapter.acknowledge_terminal("ack-barrier", receipt) == {"receipt": receipt}
        second = adapter.submit_prompt("ack-barrier", "second")
        assert second != first
        wait_for_status(adapter, "ack-barrier", SessionStatus.IDLE)
        adapter.acknowledge_terminal("ack-barrier", receipt)
        with pytest.raises(SessionConflict, match="cleanup"):
            adapter.submit_prompt("ack-barrier", "third")
    finally:
        adapter.close()


@pytest.mark.parametrize("ack_while_released", [False, True])
def test_terminal_ack_lost_response_retries_after_reap_only_in_same_adapter_boot(
    adapter, ack_while_released, monkeypatch,
):
    try:
        adapter.create_session("durable-ack", "durable-trace", "alice", "workspace_alice")
        original_native_session = adapter._get("durable-ack").runtime_session_id
        root = adapter.submit_prompt("durable-ack", "synthetic first")
        FakeHarness.allow_run.set()
        wait_for_status(adapter, "durable-ack", SessionStatus.IDLE)
        receipt = adapter._get("durable-ack").terminal_receipts[root]
        evidence = adapter.terminal_evidence("durable-ack", root, adapter.boot_id)
        adapter.release_session("durable-ack")
        if ack_while_released:
            count = len(FakeHarness.instances)
            assert adapter.acknowledge_terminal("durable-ack", receipt) == {"receipt": receipt}
            assert len(FakeHarness.instances) == count  # evidence only, no process
        if not ack_while_released:
            assert adapter.acknowledge_terminal("durable-ack", receipt) == {"receipt": receipt}
        with pytest.raises(KeyError):
            adapter._get("durable-ack")
        # The backend may have committed before its ACK response was lost.
        # The exact same-boot receipt remains retryable after the session is reaped.
        assert adapter.acknowledge_terminal("durable-ack", receipt) == {"receipt": receipt}
        assert adapter.terminal_evidence("durable-ack", root, adapter.boot_id) == evidence
        with pytest.raises(KeyError):
            adapter.terminal_evidence("durable-ack", "f" * 32, adapter.boot_id)
        with pytest.raises(SessionConflict):
            adapter.acknowledge_terminal("other-session", receipt)
        with pytest.raises(SessionConflict, match="another session"):
            adapter.terminal_evidence("other-session", root, adapter.boot_id)

        new_boot = RuntimeAdapter(adapter._compatibility)
        monkeypatch.setattr(new_boot, "boot_id", "f" * 32)
        try:
            with pytest.raises(SessionConflict):
                new_boot.acknowledge_terminal("durable-ack", receipt)
            with pytest.raises(SessionConflict, match="another Adapter boot"):
                new_boot.terminal_evidence("durable-ack", root, adapter.boot_id)
        finally:
            new_boot.close()

        # Reusing the public ID starts a fresh native DSH session with no old
        # prompt receipt; the old DSH session identity is never reopened.
        adapter.create_session("durable-ack", "durable-trace", "alice", "workspace_alice")
        assert adapter._get("durable-ack").runtime_session_id != original_native_session
        digest = hashlib.sha256(b"synthetic first").hexdigest()
        assert adapter.reconcile_prompt("durable-ack", root, digest)["state"] == "outcome_unknown"
    finally:
        adapter.close()


def test_hard_cancel_resume_rejection_preserves_old_ack_barrier(adapter):
    try:
        adapter.create_session("new-generation", "generation-trace", "alice", "workspace_alice")
        adapter.submit_prompt("new-generation", "first")
        assert FakeHarness.run_started.wait(1)
        record = adapter._get("new-generation")
        previous = record.runtime_generation
        adapter.cancel_session("new-generation", "hard")
        assert record.pending_terminal_receipts
        history_after_cancel = list(record.history)
        with pytest.raises(SessionConflict) as exc:
            adapter.resume_session("new-generation")
        assert str(exc.value) == SESSION_LOST_DETAIL
        assert record.runtime_generation == previous
        assert record.history == history_after_cancel
        assert record.pending_terminal_receipts
        assert len(FakeHarness.instances) == 1
        with pytest.raises(SessionConflict, match="cleanup"):
            adapter.submit_prompt("new-generation", "new generation")
        receipt = next(iter(record.terminal_receipts.values()))
        adapter.acknowledge_terminal("new-generation", receipt)
        assert not record.pending_terminal_receipts
        assert record.status == SessionStatus.INTERRUPTED
        with pytest.raises(SessionConflict):
            adapter.submit_prompt("new-generation", "new generation")
    finally:
        adapter.close()


@pytest.mark.parametrize("cleanup", ["cancel", "watchdog"])
def test_lost_resume_waits_for_old_process_cleanup(adapter, monkeypatch, cleanup):
    entered, release = threading.Event(), threading.Event()
    original_close = FakeHarness.close
    errors = []

    def slow_close(harness):
        entered.set()
        assert release.wait(2)
        original_close(harness)

    def terminate():
        try:
            if cleanup == "cancel":
                adapter.cancel_session("closing-root", "hard")
            else:
                record = adapter._get("closing-root")
                run = record.active_run
                adapter._enforce_run_guards(record, run, now=run.started_at + 7200)
        except BaseException as error:
            errors.append(error)

    thread = None
    try:
        adapter.create_session("closing-root", "closing-trace")
        adapter.submit_prompt("closing-root", "synthetic request")
        assert FakeHarness.run_started.wait(1)
        monkeypatch.setattr(FakeHarness, "close", slow_close)
        thread = threading.Thread(target=terminate)
        thread.start()
        assert entered.wait(1)
        with pytest.raises(SessionConflict, match="cleanup"):
            adapter.resume_session("closing-root")
        assert len(FakeHarness.instances) == 1
        release.set()
        thread.join(2)
        assert not thread.is_alive()
        assert not errors
        with pytest.raises(SessionConflict) as exc:
            adapter.resume_session("closing-root")
        assert str(exc.value) == SESSION_LOST_DETAIL
        assert adapter._get("closing-root").interrupted_run_id is not None
        assert FakeHarness.instances[0].closed
        assert len(FakeHarness.instances) == 1
    finally:
        release.set()
        if thread:
            thread.join(2)
        adapter.close()


def test_delayed_prompt_worker_cannot_succeed_after_lost_resume(adapter, monkeypatch):
    workers = []

    class DeferredThread:
        def __init__(self, *, target, args, name, daemon):
            if name.startswith("byq-dsh-session-"):
                workers.append((target, args))

        def start(self):
            pass

    monkeypatch.setattr(runtime_module.threading, "Thread", DeferredThread)
    try:
        adapter.create_session("delayed-worker", "delayed-trace")
        adapter.submit_prompt("delayed-worker", "old synthetic request")
        old_harness = FakeHarness.instances[0]
        adapter.cancel_session("delayed-worker", "hard")
        record = adapter._get("delayed-worker")
        history_after_cancel = list(record.history)
        with pytest.raises(SessionConflict) as exc:
            adapter.resume_session("delayed-worker")
        assert str(exc.value) == SESSION_LOST_DETAIL
        target, args = workers[0]
        target(*args)
        assert old_harness.run_count == 0
        assert len(FakeHarness.instances) == 1
        assert record.status == SessionStatus.INTERRUPTED
        assert record.history == history_after_cancel
    finally:
        adapter.close()


def test_terminal_receipt_http_is_closed_and_exact_session_scoped(adapter, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setattr(main, "adapter", adapter)
    client = TestClient(main.app)
    try:
        adapter.create_session("receipt-http", "receipt-trace", "alice", "workspace_alice")
        adapter.create_session("other-http", "other-trace", "bob", "workspace_bob")
        adapter.submit_prompt("receipt-http", "first")
        FakeHarness.allow_run.set()
        wait_for_status(adapter, "receipt-http", SessionStatus.IDLE)
        receipt = next(iter(adapter._get("receipt-http").terminal_receipts.values()))
        path = "/internal/runtime/sessions/receipt-http/terminal-receipt"
        assert client.post(path, json={"receipt": receipt, "bypass": True}).status_code == 422
        assert client.post(path, json={"receipt": {}}).status_code == 409
        assert client.post("/internal/runtime/sessions/other-http/terminal-receipt",
                           json={"receipt": receipt}).status_code == 409
        assert client.post("/internal/runtime/sessions/missing/terminal-receipt",
                           json={"receipt": receipt}).status_code == 409
        assert client.post(path, json={"receipt": receipt}).json() == {"receipt": receipt}
    finally:
        adapter.close()


def test_missing_session_prompt_reconcile_is_unknown_and_recovery_route_is_gone(adapter, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    monkeypatch.setattr(main, "adapter", adapter)
    client = TestClient(main.app)
    digest = hashlib.sha256(b"old prompt").hexdigest()
    assert adapter.reconcile_prompt("orphan", "original-prompt", digest) == {
        "schema_version": "prompt-receipt.v1", "state": "outcome_unknown",
    }
    assert client.post("/internal/runtime/sessions/orphan/recover-evidence", json={
        "trace_id": "orphan-trace", "owner": "alice", "workspace_id": "workspace_alice",
        "after_sequence": 0,
    }).status_code == 404
    with pytest.raises(SessionConflict, match="interrupted"):
        adapter.create_session("orphan", "orphan-trace", "alice", "workspace_alice", initial_sequence=4)
    assert FakeHarness.instances == []


def test_fresh_session_keeps_history_and_receipts_in_memory(adapter):
    adapter.create_session("memory-only", "memory-trace", "alice", "workspace_alice", initial_sequence=0)
    record = adapter._get("memory-only")
    assert record.sequence == 1  # `session.ready` is the first live event.
    assert record.history[0]["kind"] == "session.ready"
    assert not (adapter._session_root / "byq-lifecycle-evidence").exists()
    adapter.close()


def test_default_long_research_uses_checkpoints_instead_of_wall_clock_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BYQ_DSH_RUN_TIMEOUT_SECONDS", raising=False)

    guards = RuntimeAdapter().readiness()["run_guards"]
    assert guards["run_timeout_seconds"] == 0.0
    assert guards["subagent_hard_cap_seconds"] == 0.0
    assert guards["progress_check_interval_seconds"] == 900.0


def test_lifecycle_has_single_active_prompt_and_duplicate_create_is_explicit(adapter: RuntimeAdapter) -> None:
    created = adapter.create_session("s-1", "t-1")
    assert created["status"] == SessionStatus.READY
    assert FakeHarness.instances[0].started is True

    first_run = adapter.submit_prompt("s-1", "first")
    assert first_run
    assert FakeHarness.run_started.wait(timeout=1.0)
    with pytest.raises(SessionConflict):
        adapter.submit_prompt("s-1", "concurrent")
    with pytest.raises(SessionConflict):
        adapter.create_session("s-1", "t-duplicate")

    FakeHarness.allow_run.set()
    wait_for_status(adapter, "s-1", SessionStatus.IDLE)
    released = adapter.release_session("s-1")
    assert released["status"] == SessionStatus.CLOSED
    assert FakeHarness.instances[0].closed is True

    recreated = adapter.create_session("s-1", "t-2")
    assert recreated["status"] == SessionStatus.READY
    adapter.release_session("s-1")


def test_prompt_idempotency_returns_the_original_run_without_reexecution(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-idempotent", "t-idempotent")
    first_run = adapter.submit_prompt(
        "s-idempotent", "continue approval", idempotency_key="approval-continuation-1",  # gitleaks:allow -- fixed synthetic business idempotency fixture
    )
    assert FakeHarness.run_started.wait(timeout=1.0)
    assert adapter.submit_prompt(
        "s-idempotent", "continue approval", idempotency_key="approval-continuation-1",  # gitleaks:allow -- fixed synthetic business idempotency fixture
    ) == first_run
    digest = hashlib.sha256(b"continue approval").hexdigest()
    receipt = adapter.reconcile_prompt("s-idempotent", "approval-continuation-1", digest)
    assert receipt == {"schema_version": "prompt-receipt.v1", "state": "accepted", "run_id": first_run}
    assert "continue approval" not in str(receipt)
    assert adapter.reconcile_prompt("s-idempotent", "missing-key", digest)["state"] == "outcome_unknown"
    with pytest.raises(SessionConflict):
        adapter.reconcile_prompt("s-idempotent", "approval-continuation-1", "0" * 64)
    with pytest.raises(SessionConflict, match="reused"):
        adapter.submit_prompt(
            "s-idempotent", "different continuation", idempotency_key="approval-continuation-1",  # gitleaks:allow -- fixed synthetic business idempotency fixture
        )

    FakeHarness.allow_run.set()
    wait_for_status(adapter, "s-idempotent", SessionStatus.IDLE)
    assert adapter.submit_prompt(
        "s-idempotent", "continue approval", idempotency_key="approval-continuation-1",  # gitleaks:allow -- fixed synthetic business idempotency fixture
    ) == first_run
    adapter.release_session("s-idempotent")
    adapter.create_session("s-idempotent", "t-recreated")
    assert adapter.reconcile_prompt("s-idempotent", "approval-continuation-1", digest)["state"] == "outcome_unknown"
    adapter.release_session("s-idempotent")


def test_hard_cancel_closes_runtime_and_rejects_later_prompt(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-1", "t-1")
    adapter.submit_prompt("s-1", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)

    cancelled = adapter.cancel_session("s-1", "hard")
    assert cancelled["status"] == SessionStatus.INTERRUPTED
    assert cancelled["active_prompt"] is False
    assert FakeHarness.instances[0].closed is True
    with pytest.raises(SessionConflict):
        adapter.submit_prompt("s-1", "must-not-run")

    released = adapter.release_session("s-1")
    assert released["status"] == SessionStatus.CLOSED


@pytest.mark.parametrize("outcome", ["completed", "error", "hard_cancel", "soft_cancel", "timeout", "shutdown"])
def test_terminal_events_identify_the_exact_submitted_root_run(adapter: RuntimeAdapter, outcome: str) -> None:
    adapter.create_session("s-terminal", "t-terminal")
    run_id = adapter.submit_prompt("s-terminal", "synthetic lifecycle")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-terminal")
    try:
        if outcome in {"completed", "error"}:
            FakeHarness.finish_reason = outcome
            FakeHarness.allow_run.set()
            wait_for_status(adapter, "s-terminal", SessionStatus.IDLE if outcome == "completed" else SessionStatus.FAILED)
        elif outcome in {"hard_cancel", "soft_cancel"}:
            adapter.cancel_session("s-terminal", "hard" if outcome == "hard_cancel" else "soft")
            cancelled = next(event for event in record.history if event["kind"] == "session.cancelled")
            assert cancelled["payload"]["resume"] == (
                "new-agent-session-after-interrupted" if outcome == "hard_cancel"
                else "same-session-after-soft-cancel"
            )
            if outcome == "soft_cancel":
                FakeHarness.allow_run.set()
                wait_for_status(adapter, "s-terminal", SessionStatus.IDLE)
                discarded = [event for event in record.history if event["kind"] == "session.result.discarded"]
                assert discarded[0]["payload"]["run_id"] == run_id
        elif outcome == "timeout":
            run = record.active_run
            assert run is not None
            assert adapter._enforce_run_guards(record, run, now=run.started_at + 3601)
        else:
            adapter.close()
        terminals = [event for event in record.history if event["kind"] in
                     {"session.result", "session.failed", "session.cancelled", "session.closed"}]
        assert len(terminals) == 1
        assert terminals[0]["payload"].get("run_id") == run_id
        started = next(event for event in record.history if event["kind"] == "session.started")
        assert started["payload"]["run_id"] == run_id
        assert run_id != record.session_id
    finally:
        adapter.close()


def test_two_turns_in_one_process_keep_distinct_terminal_identities(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-two-turns", "t-two-turns")
    FakeHarness.allow_run.set()
    try:
        first = adapter.submit_prompt("s-two-turns", "first synthetic question")
        wait_for_status(adapter, "s-two-turns", SessionStatus.IDLE)
        second = adapter.submit_prompt("s-two-turns", "second synthetic question")
        wait_for_status(adapter, "s-two-turns", SessionStatus.IDLE)
        assert first != second
        results = [event["payload"]["run_id"] for event in adapter._get("s-two-turns").history
                   if event["kind"] == "session.result"]
        assert results == [first, second]
        assert len(FakeHarness.instances) == 1
    finally:
        adapter.close()


def test_no_progress_watchdog_fails_and_closes_only_the_stuck_runtime(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-stuck", "t-stuck")
    adapter.submit_prompt("s-stuck", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-stuck")
    run = record.active_run
    assert run is not None

    run.last_runtime_activity_at = 10.0
    assert adapter._enforce_run_guards(record, run, now=3611.0) is True

    wait_for_status(adapter, "s-stuck", SessionStatus.FAILED)
    assert FakeHarness.instances[0].closed is True
    assert record.active_run is None
    assert record.history[-1]["kind"] == "session.failed"
    assert record.history[-1]["payload"] == {
        "code": "runtime-no-progress-timeout",
        "retryable": True,
        "run_id": run.run_id,
    }
    history_length = len(record.history)
    adapter._on_notification(record, Notification(
        method="session.status",
        payload={"sessionId": record.runtime_session_id, "status": "idle"},
    ))
    assert len(record.history) == history_length


def test_ordinary_options_without_time_limits_do_not_expire_on_adapter_watchdog(
    adapter: RuntimeAdapter,
) -> None:
    from packages.contracts.agent_execution_options import default_agent_execution_options

    adapter.create_session("s-ordinary-unbounded", "t-ordinary-unbounded")
    adapter.submit_prompt("s-ordinary-unbounded", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-ordinary-unbounded")
    run = record.active_run
    assert run is not None
    run.ordinary_execution_options = default_agent_execution_options()

    assert adapter._enforce_run_guards(record, run, now=run.started_at + 7200) is False
    adapter.cancel_session("s-ordinary-unbounded", "hard")


def test_answer_text_chunks_refresh_liveness_without_crossing_public_boundary(
    adapter: RuntimeAdapter, monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter.create_session("s-answer-stream", "t-answer-stream")
    adapter.submit_prompt("s-answer-stream", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-answer-stream")
    run = record.active_run
    assert run is not None
    run.last_runtime_activity_at = 10.0
    history_length = len(record.history)
    monkeypatch.setattr(runtime_module.time, "monotonic", lambda: 42.0)

    adapter._on_notification(record, Notification(
        method="session.event",
        payload={
            "sessionId": record.runtime_session_id,
            "event": {"type": "assistant/chunk", "data": {
                "turn": 1, "step": 5,
                "chunk": {"type": "text-delta", "index": 1, "text": "结论"},
            }},
        },
    ))

    assert run.last_runtime_activity_at == 42.0
    assert len(record.history) == history_length
    adapter.cancel_session("s-answer-stream", "hard")


def test_reasoning_chunks_refresh_internal_liveness_without_crossing_public_boundary(
    adapter: RuntimeAdapter, monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter.create_session("s-reasoning-stream", "t-reasoning-stream")
    adapter.submit_prompt("s-reasoning-stream", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-reasoning-stream")
    run = record.active_run
    assert run is not None
    run.last_runtime_activity_at = 10.0
    history_length = len(record.history)
    monkeypatch.setattr(runtime_module.time, "monotonic", lambda: 42.0)

    adapter._on_notification(record, Notification(
        method="session.event",
        payload={
            "sessionId": record.runtime_session_id,
            "event": {"type": "assistant/chunk", "data": {
                "turn": 1, "step": 5,
                "chunk": {"type": "reasoning-delta", "index": 0, "text": "private"},
            }},
        },
    ))

    assert run.last_runtime_activity_at == 42.0
    assert len(record.history) == history_length
    assert "private" not in str(record.history)
    adapter.cancel_session("s-reasoning-stream", "hard")


@pytest.mark.parametrize("late_event", [
    {"type": "assistant/chunk", "data": {"chunk": {"type": "reasoning-delta", "text": "late-private"}}},
    {"type": "assistant/message", "data": {"message": {
        "id": "old-answer", "content": [{"type": "text", "text": "late public answer"}],
    }}},
])
def test_late_notification_from_previous_run_cannot_extend_next_run(
    adapter: RuntimeAdapter, late_event: dict,
) -> None:
    adapter.create_session("s-late", "t-late")
    adapter.submit_prompt("s-late", "first")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-late")
    first_run = record.active_run
    assert first_run is not None

    FakeHarness.allow_run.set()
    wait_for_status(adapter, "s-late", SessionStatus.IDLE)
    FakeHarness.run_started.clear()
    FakeHarness.allow_run.clear()
    adapter.submit_prompt("s-late", "second")
    assert FakeHarness.run_started.wait(timeout=1.0)
    second_run = record.active_run
    assert second_run is not None
    second_run.last_runtime_activity_at = 10.0
    history_length = len(record.history)

    adapter._on_notification(
        record,
        Notification(
            method="session.event",
            payload={
                "sessionId": record.runtime_session_id,
                "event": late_event,
            },
        ),
        source_run=first_run,
        source_runtime_session_id=record.runtime_session_id,
    )

    assert second_run.last_runtime_activity_at == 10.0
    assert len(record.history) == history_length
    adapter.cancel_session("s-late", "hard")


@pytest.mark.parametrize("event_type", ["step/start", "step/end"])
def test_step_boundaries_refresh_internal_liveness_without_public_projection(
    adapter: RuntimeAdapter,
    monkeypatch: pytest.MonkeyPatch,
    event_type: str,
) -> None:
    adapter.create_session("s-step", "t-step")
    adapter.submit_prompt("s-step", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-step")
    run = record.active_run
    assert run is not None
    run.last_runtime_activity_at = 10.0
    history_length = len(record.history)
    monkeypatch.setattr(runtime_module.time, "monotonic", lambda: 42.0)

    adapter._on_notification(record, Notification(
        method="session.event",
        payload={
            "sessionId": record.runtime_session_id,
            "event": {"type": event_type, "data": {"turn": 1, "step": 2}},
        },
    ))

    assert run.last_runtime_activity_at == 42.0
    assert len(record.history) == history_length
    adapter.cancel_session("s-step", "hard")


def test_unassociated_descendant_cannot_refresh_owned_run(
    adapter: RuntimeAdapter, monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter.create_session("s-child-live", "t-child-live")
    adapter.submit_prompt("s-child-live", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-child-live")
    run = record.active_run
    assert run is not None
    run.last_runtime_activity_at = 10.0
    history_length = len(record.history)
    monkeypatch.setattr(runtime_module.time, "monotonic", lambda: 42.0)

    adapter._on_notification(record, Notification(
        method="session.event",
        payload={
            "sessionId": "private-descendant-session",
            "event": {"type": "assistant/chunk", "data": {
                "turn": 1, "step": 1,
                "chunk": {"type": "reasoning-delta", "index": 0, "text": "child-private"},
            }},
        },
    ))

    assert run.last_runtime_activity_at == 10.0
    assert len(record.history) == history_length
    assert "private-descendant-session" not in str(record.history)
    assert "child-private" not in str(record.history)
    adapter.cancel_session("s-child-live", "hard")


def test_unknown_or_malformed_events_do_not_refresh_runtime_liveness(
    adapter: RuntimeAdapter, monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter.create_session("s-invalid-live", "t-invalid-live")
    adapter.submit_prompt("s-invalid-live", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-invalid-live")
    run = record.active_run
    assert run is not None
    run.last_runtime_activity_at = 10.0
    monkeypatch.setattr(runtime_module.time, "monotonic", lambda: 42.0)

    for raw_event in (
        {"type": "heartbeat", "data": {}},
        {"type": "assistant/chunk", "data": {
            "chunk": {"type": "reasoning-delta", "text": ""},
        }},
        {"type": "tool/call", "data": {"callId": "", "name": ""}},
    ):
        adapter._on_notification(record, Notification(
            method="session.event",
            payload={"sessionId": record.runtime_session_id, "event": raw_event},
        ))

    assert run.last_runtime_activity_at == 10.0
    adapter.cancel_session("s-invalid-live", "hard")


def test_subagent_wall_clock_timeout_wins_even_when_public_progress_continues(
    adapter: RuntimeAdapter,
) -> None:
    adapter.create_session("s-child", "t-child")
    adapter.submit_prompt("s-child", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-child")
    run = record.active_run
    assert run is not None
    run.last_runtime_activity_at = 3600.0
    run.active_subagent_calls["delegate-call"] = 10.0

    assert adapter._enforce_run_guards(record, run, now=3611.0) is True

    wait_for_status(adapter, "s-child", SessionStatus.FAILED)
    assert record.history[-1]["payload"] == {
        "code": "runtime-subagent-timeout",
        "retryable": True,
        "run_id": run.run_id,
    }


def test_active_subagent_uses_its_dedicated_timeout_before_no_activity_guard(
    adapter: RuntimeAdapter,
) -> None:
    adapter.create_session("s-child-deadline", "t-child-deadline")
    adapter.submit_prompt("s-child-deadline", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-child-deadline")
    run = record.active_run
    assert run is not None
    adapter._run_timeout_seconds = 300.0
    adapter._subagent_timeout_seconds = 180.0
    adapter._no_progress_timeout_seconds = 120.0
    run.started_at = 0.0
    run.last_runtime_activity_at = 10.0
    run.active_subagent_calls["delegate-call"] = 50.0

    assert adapter._enforce_run_guards(record, run, now=171.0) is False
    assert record.status == SessionStatus.RUNNING
    assert adapter._enforce_run_guards(record, run, now=231.0) is True

    wait_for_status(adapter, "s-child-deadline", SessionStatus.FAILED)
    assert record.history[-1]["payload"] == {
        "code": "runtime-subagent-timeout",
        "retryable": True,
        "run_id": run.run_id,
    }


def test_wait_notices_are_bounded_do_not_renew_and_stop_with_run(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-wait", "t-wait")
    adapter.submit_prompt("s-wait", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-wait")
    run = record.active_run
    run.started_at = 0
    run.last_runtime_activity_at = 10
    adapter._emit_wait_notice(record, run, now=59)
    assert not any(e["kind"] == "session.waiting" for e in record.history)
    adapter._emit_wait_notice(record, run, now=60)
    adapter._emit_wait_notice(record, run, now=61)
    notices = [e for e in record.history if e["kind"] == "session.waiting"]
    assert len(notices) == 1
    assert notices[0]["payload"] == {"run_id": run.run_id, "elapsed_seconds": 60, "last_activity_seconds": 50}
    assert run.last_runtime_activity_at == 10
    adapter.cancel_session("s-wait", "hard")
    adapter._emit_wait_notice(record, run, now=120)
    assert len([e for e in record.history if e["kind"] == "session.waiting"]) == 1


def test_total_run_wall_clock_is_a_final_ceiling(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-run-limit", "t-run-limit")
    adapter.submit_prompt("s-run-limit", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-run-limit")
    run = record.active_run
    assert run is not None
    run.started_at = 10.0
    run.last_runtime_activity_at = 3_610.0
    run.active_subagent_calls["delegate-call"] = 3_610.0

    assert adapter._enforce_run_guards(record, run, now=3_611.0) is True

    wait_for_status(adapter, "s-run-limit", SessionStatus.FAILED)
    assert record.history[-1]["payload"] == {
        "code": "runtime-run-timeout",
        "retryable": True,
        "run_id": run.run_id,
    }


def test_delegate_notifications_track_subagent_lifetime_without_exposing_raw_names(
    adapter: RuntimeAdapter, monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter.create_session("s-child-events", "t-child-events")
    adapter.submit_prompt("s-child-events", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-child-events")
    run = record.active_run
    assert run is not None
    run.last_runtime_activity_at = 10.0
    monkeypatch.setattr(runtime_module.time, "monotonic", lambda: 42.0)

    adapter._on_notification(record, Notification(
        method="session.event",
        payload={
            "sessionId": record.runtime_session_id,
            "event": {"type": "tool/call", "data": {
                "callId": "delegate-1", "name": "byq_delegate_backtest_analysis",
            }},
        },
    ))
    assert set(run.active_subagent_calls) == {"delegate-1"}
    assert run.active_subagent_calls["delegate-1"] == 42.0
    assert run.last_runtime_activity_at == 42.0

    monkeypatch.setattr(runtime_module.time, "monotonic", lambda: 43.0)
    adapter._on_notification(record, Notification(
        method="session.event",
        payload={
            "sessionId": record.runtime_session_id,
            "event": {"type": "tool/result", "data": {"message": {"content": [{
                "type": "tool-result", "toolCallId": "delegate-1", "content": [],
            }]}}},
        },
    ))
    assert run.active_subagent_calls == {}
    assert run.last_runtime_activity_at == 43.0
    assert "byq_delegate_backtest_analysis" not in str(record.history)
    adapter.cancel_session("s-child-events", "hard")


def test_session_creation_accepts_only_a_fresh_zero_sequence(adapter: RuntimeAdapter) -> None:
    with pytest.raises(SessionConflict, match="interrupted"):
        adapter.create_session("s-sequence-old", "t-sequence-old", initial_sequence=41)
    assert FakeHarness.instances == []

    created = adapter.create_session("s-sequence", "t-sequence", initial_sequence=0)
    record = adapter._get("s-sequence")
    assert created["status"] == SessionStatus.READY
    assert record.history[0]["sequence"] == 1
    assert record.sequence == 1
    assert record.runtime_session_id.startswith("session-")
    adapter.release_session("s-sequence")


def test_fresh_runtime_uses_private_dsh_session_and_bounded_public_context(
    adapter: RuntimeAdapter,
) -> None:
    FakeHarness.allow_run.set()
    adapter.create_session(
        "s-durable",
        "t-durable",
        initial_sequence=0,
        conversation_context=[
            {"role": "user", "content": "第一轮问题"},
            {"role": "assistant", "content": "第一轮回答"},
        ],
    )

    record = adapter._get("s-durable")
    assert record.runtime_session_id.startswith("session-")
    assert record.runtime_session_id != record.session_id
    adapter.submit_prompt("s-durable", "第二轮追问")
    wait_for_status(adapter, "s-durable", SessionStatus.IDLE)

    harness = FakeHarness.instances[0]
    assert harness.session_id == record.runtime_session_id
    assert '"role":"user","content":"第一轮问题"' in harness.last_content
    assert '"role":"assistant","content":"第一轮回答"' in harness.last_content
    assert "[CURRENT_USER_MESSAGE]\n第二轮追问" in harness.last_content
    assert "[BYQ_TASK_RECOVERY]" not in harness.last_content
    assert "conversation_recovery" not in harness.last_content
    assert record.pending_conversation_context == []
    adapter.release_session("s-durable")


def test_public_transcript_reaches_fresh_runtime_without_failure_evidence(adapter: RuntimeAdapter) -> None:
    FakeHarness.allow_run.set()
    adapter.create_session("s-transcript", "t-transcript", initial_sequence=0,
        conversation_context=[
            {"role": "user", "content": "沪深300周频动量研究"},
            {"role": "assistant", "content": "上一轮公开回答"},
        ])
    adapter.submit_prompt("s-transcript", "请补充风险分析")
    wait_for_status(adapter, "s-transcript", SessionStatus.IDLE)
    prompt = FakeHarness.instances[0].last_content
    assert '"role":"user","content":"沪深300周频动量研究"' in prompt
    assert '"role":"assistant","content":"上一轮公开回答"' in prompt
    assert "[CURRENT_USER_MESSAGE]\n请补充风险分析" in prompt
    assert "conversation_recovery" not in prompt
    assert "runtime-subagent-timeout" not in prompt
    assert adapter._get("s-transcript").pending_conversation_context == []
    adapter.release_session("s-transcript")


def test_conversation_context_rejects_private_or_unbounded_shapes(adapter: RuntimeAdapter) -> None:
    with pytest.raises(ValueError, match="field set"):
        adapter.create_session(
            "s-private", "t-private", initial_sequence=0,
            conversation_context=[{"role": "user", "content": "问题", "raw_dsh": "no"}],
        )
    with pytest.raises(ValueError, match="character limit"):
        adapter.create_session(
            "s-large", "t-large", initial_sequence=0,
            conversation_context=[{"role": "assistant", "content": "x" * 6_001}],
        )


def test_resume_is_idempotent_for_a_live_adapter_session(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-ready", "t-ready")

    resumed = adapter.resume_session("s-ready")

    assert resumed["status"] == SessionStatus.READY
    assert resumed["resumed_from_run_id"] is None
    assert len(FakeHarness.instances) == 1
    adapter.release_session("s-ready")


def test_hard_cancel_resume_reports_lost_session_without_rebuilding(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-1", "t-1")
    adapter.submit_prompt("s-1", "running")
    assert FakeHarness.run_started.wait(timeout=1.0)

    adapter.cancel_session("s-1", "hard")
    record = adapter._get("s-1")
    history_after_cancel = list(record.history)
    with pytest.raises(SessionConflict) as exc:
        adapter.resume_session("s-1")

    assert str(exc.value) == SESSION_LOST_DETAIL
    assert record.status == SessionStatus.INTERRUPTED
    assert record.history == history_after_cancel
    assert record.history[-1]["kind"] == "session.cancelled"
    assert record.history[-1]["payload"]["resume"] == "new-agent-session-after-interrupted"
    assert len(FakeHarness.instances) == 1
    assert FakeHarness.instances[0].closed is True
    assert record.runtime_session_id != "s-1"
    adapter.release_session("s-1")


def test_maximum_public_id_still_reports_lost_resume(adapter: RuntimeAdapter) -> None:
    public_session_id = "s" * MAX_IDENTIFIER_LENGTH
    adapter.create_session(public_session_id, "t-1")
    adapter.submit_prompt(public_session_id, "running")
    assert FakeHarness.run_started.wait(timeout=1.0)

    adapter.cancel_session(public_session_id, "hard")
    record = adapter._get(public_session_id)
    with pytest.raises(SessionConflict) as exc:
        adapter.resume_session(public_session_id)
    assert str(exc.value) == SESSION_LOST_DETAIL
    assert record.status == SessionStatus.INTERRUPTED
    assert len(FakeHarness.instances) == 1
    assert len(record.runtime_session_id) <= MAX_IDENTIFIER_LENGTH
    assert record.runtime_session_id != public_session_id
    adapter.release_session(public_session_id)


def test_error_finish_reason_stays_failed_and_cannot_rebuild_runtime(adapter: RuntimeAdapter) -> None:
    FakeHarness.finish_reason = "error"
    FakeHarness.allow_run.set()
    adapter.create_session("s-1", "t-1")
    run_id = adapter.submit_prompt("s-1", "fails")
    wait_for_status(adapter, "s-1", SessionStatus.FAILED)

    record = adapter._get("s-1")
    assert record.history[-1]["kind"] == "session.failed"
    assert record.history[-1]["payload"] == {
        "code": "model-run-failed",
        "retryable": True,
        "run_id": run_id,
    }
    assert "error" not in str(record.history[-1]["payload"]).lower()

    previous_runtime_session_id = record.runtime_session_id
    history_after_failure = list(record.history)
    with pytest.raises(SessionConflict) as exc:
        adapter.resume_session("s-1")
    assert str(exc.value) == SESSION_FAILED_DETAIL
    assert record.status == SessionStatus.FAILED
    assert record.history == history_after_failure
    assert record.runtime_session_id == previous_runtime_session_id
    assert len(FakeHarness.instances) == 1
    adapter.release_session("s-1")


def test_product_turn_requires_a_model_credential_without_exposing_it(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-1", "t-1")
    with pytest.raises(ModelCredentialUnavailable):
        adapter.submit_prompt("s-1", "product turn", require_model_key=True)
    assert "DEEPSEEK_API_KEY" not in str(adapter.readiness())
    assert "DEEPSEEK_API_KEY" not in str(adapter.describe_session(adapter._get("s-1")))
    adapter.release_session("s-1")


def test_existing_prompt_receipt_precedes_missing_credential_rejection(adapter: RuntimeAdapter):
    adapter.create_session("s-1", "t-1")
    record = adapter._get("s-1")
    record.prompt_idempotency["message_original"] = ("synthetic original", "original-run")
    assert adapter.submit_prompt("s-1", "synthetic original", require_model_key=True,
                                 idempotency_key="message_original") == "original-run"
    with pytest.raises(SessionConflict):
        adapter.submit_prompt("s-1", "different content", require_model_key=True,
                              idempotency_key="message_original")
    adapter.release_session("s-1")


def test_operations_snapshot_normalizes_and_deduplicates_dsh_usage(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-1", "t-1")
    record = adapter._get("s-1")
    notification = RuntimeObservation(
        kind="assistant.message", session_id=record.runtime_session_id, root_session=True,
        message_id="message-usage-1", usage={
            "input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 30,
            "cache_write_tokens": 5, "reasoning_tokens": 10,
        },
    )
    adapter._on_notification(record, notification)
    adapter._on_notification(record, notification)

    snapshot = adapter.operations_snapshot()
    assert snapshot["usage"] == {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_tokens": 30,
        "cache_write_tokens": 5,
        "reasoning_tokens": 10,
        "model_calls": 1,
        "total_tokens": 155,
        "scope": "adapter_process_lifetime",
        "source": "normalized_dsh_token_usage",
    }
    assert snapshot["raw_dsh_events"] is False
    assert "message-usage-1" not in str(snapshot)
    adapter.release_session("s-1")


def test_invalid_usage_is_dropped_atomically(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-1", "t-1")
    record = adapter._get("s-1")
    adapter._on_notification(record, Notification(
        method="session.event",
        payload={
            "sessionId": record.runtime_session_id,
            "event": {
                "type": "assistant/message",
                "data": {
                    "message": {"id": "message-usage-invalid", "content": []},
                    "usage": {"inputTokens": -1, "outputTokens": 2},
                },
            },
        },
    ))
    assert adapter.operations_snapshot()["usage"]["model_calls"] == 0
    adapter.release_session("s-1")


def test_configured_model_credential_is_scoped_to_the_owned_sdk_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    FakeHarness.reset()
    monkeypatch.setenv("BYQ_DSH_PROCESS_OWNERSHIP", "session")
    monkeypatch.setenv("BYQ_DSH_RUNTIME_ROOT", str(tmp_path / "runtime"))
    composition = tmp_path / "composition.yml"
    composition.write_text("[]\n", encoding="utf-8")
    monkeypatch.setenv("BYQ_DSH_COMPOSITION", str(composition))
    monkeypatch.setenv("DSH_SESSION_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-provider-secret")

    adapter = RuntimeAdapter(release_compatibility(tmp_path))
    adapter.create_session("s-1", "t-1")
    sdk_environment = FakeHarness.instances[0].config.env
    assert sdk_environment["DEEPSEEK_API_KEY"] == "test-provider-secret"
    assert "test-provider-secret" not in str(adapter.readiness())
    assert "test-provider-secret" not in str(adapter.describe_session(adapter._get("s-1")))
    adapter.release_session("s-1")


def test_personal_model_binding_is_resolved_directly_without_public_exposure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    FakeHarness.reset()
    monkeypatch.setenv("BYQ_DSH_PROCESS_OWNERSHIP", "session")
    monkeypatch.setenv("BYQ_DSH_RUNTIME_ROOT", str(tmp_path / "runtime"))
    composition = tmp_path / "composition.yml"
    composition.write_text("[]\n", encoding="utf-8")
    monkeypatch.setenv("BYQ_DSH_COMPOSITION", str(composition))
    monkeypatch.setenv("DSH_SESSION_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setenv("BYQ_BACKEND_URL", "http://backend.test")
    monkeypatch.setenv("BYQ_CREDENTIAL_RESOLVER_TOKEN", "resolver-test-only")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "system-fallback-must-not-win")
    captured: dict[str, object] = {}

    class Response:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "resolution": {
                    "source": "user_binding",
                    "provider": "deepseek-official",
                    "model": "deepseek-reasoner",
                    "api_key": "personal-provider-secret",
                    "profile_id": "profile_1",
                    "profile_version": 2,
                    "credential_id": "credential_1",
                    "credential_version": 3,
                    "binding_version": 4,
                }
            }

    def post(url: str, **kwargs: object) -> Response:
        captured["url"] = url
        captured.update(kwargs)
        return Response()

    monkeypatch.setattr(runtime_module.httpx, "post", post)
    adapter = RuntimeAdapter(release_compatibility(tmp_path))
    adapter.create_session("s-1", "t-1", "alice")

    assert captured["url"] == "http://backend.test/internal/credentials/model-resolution"
    assert captured["headers"] == {"x-byq-credential-resolver-token": "resolver-test-only"}
    assert captured["json"]["owner_principal"] == "alice"
    config = FakeHarness.instances[0].config
    assert config.provider == "deepseek-official"
    assert config.model == "deepseek-reasoner"
    assert config.env["DEEPSEEK_API_KEY"] == "personal-provider-secret"
    assert {key: adapter._get("s-1").model_resolution[key] for key in (
        "profile_id", "profile_version", "credential_id",
        "credential_version", "binding_version")} == {
            "profile_id": "profile_1", "profile_version": 2,
            "credential_id": "credential_1", "credential_version": 3,
            "binding_version": 4,
        }
    assert "personal-provider-secret" not in str(adapter.readiness())
    assert "personal-provider-secret" not in str(adapter.describe_session(adapter._get("s-1")))
    adapter.release_session("s-1")


@pytest.mark.parametrize("provider", [
    "opencode-go-responses",
    "opencode-go-chat",
    "opencode-go-messages",
    "opencode-zen-responses",
    "opencode-zen-chat",
    "opencode-zen-messages",
])
def test_opencode_personal_key_is_scoped_to_each_reviewed_runtime_route(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    provider: str,
) -> None:
    FakeHarness.reset()
    monkeypatch.setenv("BYQ_DSH_PROCESS_OWNERSHIP", "session")
    monkeypatch.setenv("BYQ_DSH_RUNTIME_ROOT", str(tmp_path / "runtime"))
    composition = tmp_path / "composition.yml"
    composition.write_text("[]\n", encoding="utf-8")
    monkeypatch.setenv("BYQ_DSH_COMPOSITION", str(composition))
    monkeypatch.setenv("DSH_SESSION_ROOT", str(tmp_path / "sessions"))
    adapter = RuntimeAdapter(release_compatibility(tmp_path))
    harness = adapter._build_harness(
        "s-1",
        tmp_path / "sessions" / "s-1",
        trace_id="t-1",
        owner_principal="alice",
        workspace_id="workspace_alice",
        runtime_generation="generation-provider-test",
        model_resolution={
            "provider": provider,
            "model": "catalog-model",
            "api_key": "opencode-personal-secret",
        },
    )

    assert harness.config.provider == provider
    assert harness.config.env["OPENCODE_API_KEY"] == "opencode-personal-secret"
    routing_id = harness.config.env["BYQ_PROVIDER_SESSION_ID"]
    assert len(routing_id) == 36
    assert "alice" not in routing_id and "s-1" not in routing_id
    for session, generation, same in (("s-1", "generation-next-root", True), ("s-2", "generation-other", False)):
        other = adapter._build_harness(session, tmp_path / "sessions" / session,
            trace_id="t-other", owner_principal="alice", workspace_id="workspace_alice",
            runtime_generation=generation,
            model_resolution={"provider": provider, "model": "catalog-model", "api_key": "synthetic"})
        assert (other.config.env["BYQ_PROVIDER_SESSION_ID"] == routing_id) is same
    assert "DEEPSEEK_API_KEY" not in harness.config.env
    assert "opencode-personal-secret" not in str(adapter.readiness())


def test_unreviewed_runtime_provider_cannot_receive_a_personal_key(
    adapter: RuntimeAdapter,
    tmp_path: Path,
) -> None:
    with pytest.raises(ModelCredentialUnavailable, match="provider is unavailable"):
        adapter._build_harness(
            "s-1",
            tmp_path / "sessions" / "s-1",
            trace_id="t-1",
            owner_principal="alice",
            workspace_id="workspace_alice",
            runtime_generation="generation-provider-test",
            model_resolution={
                "provider": "browser-controlled-provider",
                "model": "arbitrary-model",
                "api_key": "must-not-enter-child-env",
            },
        )


def test_broken_personal_resolution_never_falls_back_to_system_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    FakeHarness.reset()
    monkeypatch.setenv("BYQ_DSH_PROCESS_OWNERSHIP", "session")
    monkeypatch.setenv("BYQ_DSH_RUNTIME_ROOT", str(tmp_path / "runtime"))
    composition = tmp_path / "composition.yml"
    composition.write_text("[]\n", encoding="utf-8")
    monkeypatch.setenv("BYQ_DSH_COMPOSITION", str(composition))
    monkeypatch.setenv("DSH_SESSION_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setenv("BYQ_CREDENTIAL_RESOLVER_TOKEN", "resolver-test-only")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "system-fallback-must-not-win")

    class Response:
        status_code = 409

        def raise_for_status(self) -> None:
            raise runtime_module.httpx.HTTPStatusError(
                "conflict",
                request=runtime_module.httpx.Request("POST", "http://backend"),
                response=runtime_module.httpx.Response(409),
            )

    monkeypatch.setattr(runtime_module.httpx, "post", lambda *args, **kwargs: Response())
    adapter = RuntimeAdapter(release_compatibility(tmp_path))
    with pytest.raises(ModelCredentialUnavailable):
        adapter.create_session("s-1", "t-1", "alice")
    assert FakeHarness.instances == []


def test_product_context_is_scoped_to_the_owned_sdk_environment(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-1", "t-1", "alice", "workspace_alice")
    sdk_environment = FakeHarness.instances[0].config.env
    assert sdk_environment["BYQ_WORKSPACE_ID"] == "workspace_alice"
    assert sdk_environment["BYQ_OWNER_PRINCIPAL"] == "alice"
    assert sdk_environment["BYQ_ACTOR_PRINCIPAL"] == "byq-product-agent-s-1"
    assert sdk_environment["BYQ_TRACE_ID"] == "t-1"
    assert sdk_environment["BYQ_SESSION_ID"] == "s-1"
    assert sdk_environment["BYQ_DSH_RUN_ID"].startswith("generation-")
    assert sdk_environment["BYQ_DSH_RUN_ID"] not in str(adapter.describe_session(adapter._get("s-1")))
    adapter.release_session("s-1")


def test_soft_cancel_is_scoped_to_current_run_and_returns_to_idle(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-1", "t-1")
    adapter.submit_prompt("s-1", "first")
    assert FakeHarness.run_started.wait(timeout=1.0)
    assert adapter.cancel_session("s-1", "soft")["status"] == SessionStatus.CANCELLING
    with pytest.raises(SessionConflict):
        adapter.submit_prompt("s-1", "while-cancelling")

    FakeHarness.allow_run.set()
    wait_for_status(adapter, "s-1", SessionStatus.IDLE)
    FakeHarness.run_started.clear()
    FakeHarness.allow_run.clear()
    second_run = adapter.submit_prompt("s-1", "second")
    assert second_run
    assert FakeHarness.run_started.wait(timeout=1.0)
    assert FakeHarness.instances[0].run_count == 2
    FakeHarness.allow_run.set()
    wait_for_status(adapter, "s-1", SessionStatus.IDLE)
    adapter.release_session("s-1")


def test_soft_cancel_fails_closed_the_request_gate(adapter: RuntimeAdapter) -> None:
    from app.research_request_gate import ResearchRequestGate
    from packages.contracts.product_turn_request import product_turn_limits, product_turn_profile

    adapter.create_session("s-gate", "t-gate")
    adapter.submit_prompt("s-gate", "first")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-gate")
    gate = ResearchRequestGate(
        product_turn_limits(), execution_profile=product_turn_profile(),
        request_id="product-turn-test")
    record.current_generation.continuation_request_gate = gate
    assert gate.cancelled is False
    assert adapter.cancel_session("s-gate", "soft")["status"] == SessionStatus.CANCELLING
    # A soft cancel must fail-closed the provider gate so a request already
    # serialized on the single upstream slot cannot dispatch after the cancel.
    assert gate.cancelled is True
    FakeHarness.allow_run.set()
    wait_for_status(adapter, "s-gate", SessionStatus.IDLE)
    adapter.release_session("s-gate")


def test_soft_cancel_commits_gate_cancel_in_same_lock_as_cancelling(adapter: RuntimeAdapter) -> None:
    """Controlled interleaving: A completes exactly at the soft-cancel boundary.

    The queued B must still be refused, proving CANCELLING and gate.cancel take
    effect in one record.lock critical section (no window where a freed slot is
    dispatched after the cancel is committed).
    """

    from app.research_request_gate import ResearchRequestGate, RequestGateBlocked
    from packages.contracts.product_turn_request import product_turn_limits, product_turn_profile

    adapter.create_session("s-gate", "t-gate")
    adapter.submit_prompt("s-gate", "first")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-gate")
    gate = ResearchRequestGate(
        product_turn_limits(), execution_profile=product_turn_profile(),
        request_id="product-turn-test")
    record.current_generation.continuation_request_gate = gate
    body = json.dumps({"model": "deepseek-v4.1-flash", "max_tokens": 8,
                       "messages": [{"role": "user", "content": "synthetic"}]},
                      separators=(",", ":")).encode()
    receipt_a = gate.before_request(body)  # A owns the single slot
    assert receipt_a["admitted"] is True
    outcome: dict = {}

    def wait_b() -> None:
        try:
            gate.before_request(body)
            outcome["b"] = "admitted"
        except RequestGateBlocked as error:
            outcome["b"] = error.reason

    waiter = threading.Thread(target=wait_b, daemon=True)
    waiter.start()
    deadline = time.monotonic() + 3
    while gate.waiting == 0 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert gate.waiting == 1  # B is queued at the gate

    real_lock = record.lock
    fired = {"once": False}

    class _BoundaryLock:
        """RLock-compatible wrapper; fires once when the outermost holder exits."""

        def __init__(self, real_lock: object) -> None:
            self._real = real_lock
            self._depth = 0

        def __enter__(self) -> "_BoundaryLock":
            self._real.acquire()
            self._depth += 1
            return self

        def __exit__(self, *exc: object) -> bool:
            self._depth -= 1
            if self._depth == 0 and not fired["once"]:
                fired["once"] = True
                # A completes exactly at the cancel boundary, freeing the slot
                # and waking B. The commit must already be in effect.
                gate.complete(receipt_a, status=200,
                              body=b'{"usage":{"prompt_tokens":1,"completion_tokens":1}}')
                boundary = time.monotonic() + 3
                while outcome.get("b") is None and time.monotonic() < boundary:
                    time.sleep(0.005)
            self._real.release()
            return False

    record.lock = _BoundaryLock(real_lock)
    try:
        assert adapter.cancel_session("s-gate", "soft")["status"] == SessionStatus.CANCELLING
    finally:
        record.lock = real_lock
    waiter.join(5)
    assert not waiter.is_alive()
    assert outcome["b"] == "cancelled"
    admitted = [row for row in gate.receipts() if row.get("phase") == "admitted"]
    assert len(admitted) == 1  # only A was ever admitted -> zero new upstream POST
    FakeHarness.allow_run.set()
    wait_for_status(adapter, "s-gate", SessionStatus.IDLE)
    adapter.release_session("s-gate")


def test_hard_cancel_commits_gate_cancel_in_same_lock_as_interrupted(adapter: RuntimeAdapter) -> None:
    """Controlled interleaving: A completes exactly at the hard-cancel boundary.

    The queued B must still be refused, proving INTERRUPTED and gate.cancel take
    effect in one record.lock critical section (no window where a freed slot is
    dispatched before the proxy/process close).
    """

    from app.research_request_gate import ResearchRequestGate, RequestGateBlocked
    from packages.contracts.product_turn_request import product_turn_limits, product_turn_profile

    adapter.create_session("s-hard", "t-hard")
    adapter.submit_prompt("s-hard", "first")
    assert FakeHarness.run_started.wait(timeout=1.0)
    record = adapter._get("s-hard")
    gate = ResearchRequestGate(
        product_turn_limits(), execution_profile=product_turn_profile(),
        request_id="product-turn-test")
    record.current_generation.continuation_request_gate = gate
    body = json.dumps({"model": "deepseek-v4.1-flash", "max_tokens": 8,
                       "messages": [{"role": "user", "content": "synthetic"}]},
                      separators=(",", ":")).encode()
    receipt_a = gate.before_request(body)  # A owns the single slot
    assert receipt_a["admitted"] is True
    outcome: dict = {}

    def wait_b() -> None:
        try:
            gate.before_request(body)
            outcome["b"] = "admitted"
        except RequestGateBlocked as error:
            outcome["b"] = error.reason

    waiter = threading.Thread(target=wait_b, daemon=True)
    waiter.start()
    deadline = time.monotonic() + 3
    while gate.waiting == 0 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert gate.waiting == 1  # B is queued at the gate

    real_lock = record.lock
    fired = {"once": False}

    class _BoundaryLock:
        def __init__(self, real_lock: object) -> None:
            self._real = real_lock
            self._depth = 0

        def __enter__(self) -> "_BoundaryLock":
            self._real.acquire()
            self._depth += 1
            return self

        def __exit__(self, *exc: object) -> bool:
            self._depth -= 1
            if self._depth == 0 and not fired["once"]:
                fired["once"] = True
                # A completes exactly at the cancel boundary, freeing the slot
                # and waking B. The hard-cancel commit must already be in effect.
                gate.complete(receipt_a, status=200,
                              body=b'{"usage":{"prompt_tokens":1,"completion_tokens":1}}')
                boundary = time.monotonic() + 3
                while outcome.get("b") is None and time.monotonic() < boundary:
                    time.sleep(0.005)
            self._real.release()
            return False

    record.lock = _BoundaryLock(real_lock)
    try:
        status = adapter.cancel_session("s-hard", "hard")["status"]
    finally:
        record.lock = real_lock
    assert status == SessionStatus.INTERRUPTED
    assert gate.cancelled is True
    waiter.join(5)
    assert not waiter.is_alive()
    assert outcome["b"] == "cancelled"
    admitted = [row for row in gate.receipts() if row.get("phase") == "admitted"]
    assert len(admitted) == 1  # only A was ever admitted -> zero new upstream POST
    adapter.close()


@pytest.mark.parametrize(
    "value",
    ["../escape", "/absolute", "", "a" * (MAX_IDENTIFIER_LENGTH + 1), "has space", "ümlaut"],
)
def test_session_and_trace_identifiers_are_controlled(adapter: RuntimeAdapter, value: str) -> None:
    with pytest.raises(ValueError):
        adapter.create_session(value, "trace-ok")
    with pytest.raises(ValueError):
        adapter.create_session("session-ok", value)


def test_workflow_trace_sequence_and_publish_order_are_atomic(adapter: RuntimeAdapter) -> None:
    adapter.create_session("s-1", "t-1")
    record = adapter._get("s-1")
    subscriber = adapter.subscribe("s-1")
    assert record.sequence == 1

    barrier = threading.Barrier(33)

    def emit(index: int) -> None:
        barrier.wait()
        if index % 2:
            adapter._on_notification(
                record,
                Notification(
                    method="session.status",
                    payload={"sessionId": record.runtime_session_id, "status": "idle"},
                ),
            )
        else:
            adapter._emit(record, "session.result", "runtime-adapter", {"index": index})

    workers = [threading.Thread(target=emit, args=(index,)) for index in range(32)]
    for worker in workers:
        worker.start()
    barrier.wait()
    for worker in workers:
        worker.join(timeout=1.0)

    events = [subscriber.get(timeout=1.0) for _ in workers]
    sequences = [event["sequence"] for event in events]
    assert sequences == list(range(2, 34))
    assert len(set(sequences)) == len(sequences)
    adapter.release_session("s-1")


@pytest.mark.parametrize('elapsed', [901.0, 3601.0, 10801.0])
def test_long_active_research_checkpoint_does_not_cancel_or_renew_activity(adapter, elapsed):
    adapter._run_timeout_seconds = 0
    adapter.create_session('long-research', 'long-trace')
    adapter.submit_prompt('long-research', 'research')
    assert FakeHarness.run_started.wait(timeout=1)
    record = adapter._get('long-research')
    with record.lock:
        run = record.active_run
        run.started_at = 10.0
        run.last_runtime_activity_at = elapsed + 9.0
        assert adapter._enforce_run_guards(record, run, now=elapsed + 10.0) is False
        assert record.status == SessionStatus.RUNNING
        assert run.last_progress_check_at == elapsed + 10.0
        assert run.last_runtime_activity_at == elapsed + 9.0
        assert FakeHarness.instances[0].run_count == 1
        assert not any(e['kind'] == 'session.failed' for e in record.history)
        adapter.cancel_session('long-research', 'hard')
        assert record.status == SessionStatus.INTERRUPTED


def test_long_research_still_honors_reserved_deadline(adapter):
    adapter._run_timeout_seconds = 0
    adapter.create_session('reserved-deadline', 'deadline-trace')
    adapter.submit_prompt('reserved-deadline', 'research')
    assert FakeHarness.run_started.wait(timeout=1)
    record = adapter._get('reserved-deadline')
    with record.lock:
        run = record.active_run
        run.started_at = 10
        run.last_runtime_activity_at = 999
        run.continuation_deadline = 1000
        assert adapter._enforce_run_guards(record, run, now=1000)
        assert record.status == SessionStatus.FAILED
        assert record.history[-1]['payload']['code'] == 'runtime-run-timeout'
