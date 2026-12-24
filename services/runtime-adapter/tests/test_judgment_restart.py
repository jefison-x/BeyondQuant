"""The startup pass may reconcile old roots only, never dispatch a prompt."""
import threading
from types import SimpleNamespace

import pytest

from app import research_judgment_restart as restart


def test_failed_candidate_does_not_starve_other_roots(monkeypatch):
    seen = []
    adapter = SimpleNamespace(boot_id="c"*32)
    def recover(adapter, candidate):
        seen.append(candidate["root_run_id"])
        if len(seen) == 1:
            raise ValueError("missing cleanup")
    monkeypatch.setattr(restart, "_recover", recover)
    monkeypatch.setattr(restart, "_page", lambda adapter, after: [
        {"root_run_id": "a"*32}, {"root_run_id": "b"*32}] if not after else [])
    assert not restart.reconcile_previous_boot(adapter, threading.Event())
    assert seen == ["a"*32, "b"*32]


@pytest.mark.parametrize("mutation", [{"runtime_boot_id":"c"*32}, {"workspace_id":"../foreign"},
                                      {"task_id":"../invalid"}, {"call_identity":"other"}])
def test_reject_invalid_inventory_before_journal_access(mutation, monkeypatch):
    monkeypatch.setenv("BYQ_RUNTIME_AUTHORITY_TOKEN", "isolated")
    row = dict(task_id="task_"+"a"*32, call_identity="byq-judgment-"+"a"*32,
               runtime_boot_id="b"*32, root_run_id="a"*32, workspace_id="workspace")
    with pytest.raises(ValueError):
        restart._recover(SimpleNamespace(boot_id="c"*32), {**row, **mutation})


def test_disabled_lifecycle_starts_no_recovery(monkeypatch):
    monkeypatch.delenv("BYQ_JUDGMENT_ACP_LIFECYCLE_ENABLED", raising=False)
    monkeypatch.setattr(restart.threading, "Thread", lambda **kw: pytest.fail("disabled"))
    with restart.restart_reconciliation(None):
        pass


def test_recovery_waits_for_authority_and_retries_partial_scan(monkeypatch):
    attempts = []
    delays = []
    def authority():
        attempts.append(True)
        if len(attempts) == 1:
            raise RuntimeError("boot not registered")
    stop = SimpleNamespace(is_set=lambda: False, wait=delays.append)
    monkeypatch.setattr(restart, "reconcile_previous_boot", lambda adapter, stop: len(attempts) >= 3)
    restart._startup(SimpleNamespace(require_current_backend_authority=authority), stop)
    assert delays == [1, 2]


def test_recovery_rejects_foreign_journal_before_runner_or_transfer(monkeypatch):
    from app import research_judgment_entry as entry
    from app.research_judgment_boundary import derive_call_identity

    task = "task_" + "a"*32
    attempt = "1:strategy_draft:1"
    call = derive_call_identity(task, attempt)
    identity = {key: "local" for key in entry._REQUIRED_IDENTITY}
    begin = {"task_id": task, "call_identity": call, "attempt_binding": attempt,
             "root": {**identity, "workspace_id": "foreign"}}
    journal = SimpleNamespace(snapshot=lambda: {"begin": begin, "phase": "result_committed"})
    monkeypatch.setattr(entry, "_judgment_journal", lambda *args: (journal, "http://backend"))
    with pytest.raises(ValueError, match="does not match Backend admission"):
        entry.recover_acp_judgment_root(
            task_id=task, call_identity=call, identity=identity, trusted_headers={}, environment={},
            expected_binding={**identity, "task_id": task, "call_identity": call})


def test_recovery_pages_past_an_unresolved_root(monkeypatch):
    roots = [f"{n:032x}" for n in range(1, 36)]
    seen = []
    cursors = []

    def page(adapter, after):
        cursors.append(after)
        return [{"root_run_id": root} for root in roots if root > after][:32]

    def recover(adapter, row):
        seen.append(row["root_run_id"])
        if len(seen) == 1:
            raise ValueError("missing cleanup")

    monkeypatch.setattr(restart, "_page", page)
    monkeypatch.setattr(restart, "_recover", recover)
    assert not restart.reconcile_previous_boot(None, threading.Event())
    assert cursors == ["", roots[31], roots[-1]]
    assert seen == roots
