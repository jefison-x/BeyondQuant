from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import session_rc4_migration as migration
from app import main as runtime_main
from app import session_replacement
from app.runtime import SessionConflict


class FakeReader:
    def __init__(self, source_root, binding):
        self._session_root = source_root
        self.binding = binding
        self._compatibility = SimpleNamespace(
            session_storage_root=lambda base, workspace: base / workspace,
            _verify_root_binding=lambda harness, native, cwd: None,
        )

    def _acp_binding_path(self, session, workspace):
        return self._session_root / workspace / "byq-acp-bindings" / (session + ".json")

    def _read_locked_acp_binding_payload(self, path):
        return path.read_bytes()

    def _read_acp_binding(self, session):
        return dict(self.binding)


class FakeAdapter:
    _acp_product_slots = True
    _root_scoped = True
    _acp = True
    boot_id = "b" * 32

    def __init__(self, target_root, binding):
        self._session_root = target_root
        self.binding = binding
        self._sessions = {}
        self._lock = __import__("threading").RLock()
        self.reader = None
        self.written = 0
        self._compatibility = SimpleNamespace(
            family="dsh-v0.3.0-rc.4-acp",
            session_storage_root=lambda base, workspace: base / workspace,
        )

    def _acp_binding_path(self, session, workspace):
        return self._session_root / workspace / "byq-acp-bindings" / (session + ".json")

    def _read_locked_acp_binding_payload(self, path):
        return path.read_bytes()

    def _read_acp_binding(self, session):
        return dict(self.binding, cwd=str(self._session_root / self.binding["workspace_id"] /
                                          Path(self.binding["cwd"]).name))

    def _write_binding_file(self, path, data):
        self.written += 1
        path.write_bytes(data)
        path.chmod(0o600)

    def require_current_backend_authority(self):
        return 2

    def recovery_binding(self, session):
        return {"state": "settled", "session_id": session, "root_run_id": self.binding["root_run_id"]}


def setup(tmp_path, monkeypatch, *, owner="user:alice"):
    source_root = tmp_path / "old"
    workspace = "workspace_123"
    old_workspace = source_root / workspace
    cwd = old_workspace / ("session-" + "c" * 32)
    cwd.mkdir(parents=True)
    marker = cwd / ".byq-acp-root-binding.json"
    marker.write_text(json.dumps({"schema_version":"byq-acp-root-binding.v1",
        "native_root_session_id":"native-123", "cwd":str(cwd)}), encoding="utf-8")
    marker.chmod(0o600)
    session = "session_" + "a" * 32
    receipt = {"schema_version":"agent-run-lifecycle-receipt.v1", "root_run_id":"d"*32,
               "sequence":8, "event_sha256":"e"*64}
    binding = {
        "schema_version":"byq-acp-root-binding.v1", "session_id":session, "trace_id":"trace_123",
        "owner_principal":owner, "workspace_id":workspace, "root_run_id":"d"*32,
        "native_session_id":"native-123", "runtime_generation":"generation-"+"f"*32,
        "model_provider":"deepseek-official", "model_id":"deepseek-flash", "cwd":str(cwd),
        "previous_boot_id":"1"*32, "previous_authority_epoch":1, "sequence":10,
        "settlement_receipt":receipt, "domain_call_sequence":0, "domain_call_drained_sequence":0,
        "native_session_close_confirmed":True, "process_exit_confirmed":True,
        "cleanup_unconfirmed":False, "closed":False,
    }
    binding_path = old_workspace / "byq-acp-bindings" / (session + ".json")
    binding_path.parent.mkdir(mode=0o700)
    binding_path.write_text(json.dumps(binding, sort_keys=True, separators=(",", ":")))
    binding_path.chmod(0o600)
    lock = binding_path.with_suffix(".lock")
    lock.touch(mode=0o600)
    source_root.chmod(0o555)
    old_workspace.chmod(0o555)
    monkeypatch.setattr(migration, "LEGACY_ROOT", source_root)
    monkeypatch.setattr(migration.os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    monkeypatch.setenv("BYQ_RUNTIME_AUTHORITY_TOKEN", "secret-" + "s" * 40)
    (tmp_path / "new" / workspace).mkdir(parents=True)
    adapter = FakeAdapter(tmp_path / "new", binding)
    adapter.reader = FakeReader(source_root, binding)
    monkeypatch.setattr(migration, "copy", lambda _: adapter.reader)
    calls = []
    monkeypatch.setattr(migration.session_replacement, "_confirm",
                        lambda *args: calls.append(args))
    request = {"owner_principal":owner, "workspace_id":workspace, "trace_id":"trace_123",
        "root_run_id":"d"*32, "sequence":8, "event_sha256":"e"*64, "trace_tail":10}
    return adapter, session, request, binding_path, calls


def test_rc2_v1_binding_is_copied_to_isolated_rc4_volume_and_backend_confirmed(tmp_path, monkeypatch):
    adapter, session, request, source, calls = setup(tmp_path, monkeypatch)
    original = source.read_bytes()
    result = migration.migrate(adapter, session, request)
    target = adapter._acp_binding_path(session, request["workspace_id"])
    copied = json.loads(target.read_text())
    assert result["state"] == "settled"
    assert copied["root_run_id"] == request["root_run_id"]
    assert copied["cwd"] == str(target.parent.parent / Path(json.loads(original)["cwd"]).name)
    assert source.read_bytes() == original and adapter.written == 1 and len(calls) == 1
    assert not Path(copied["cwd"]).exists()


@pytest.mark.parametrize("change", [
    {"owner_principal":"user:bob"}, {"workspace_id":"workspace_other"},
    {"trace_id":"trace_other"}, {"root_run_id":"0"*32},
    {"sequence":7}, {"event_sha256":"0"*64}, {"trace_tail":9},
])
def test_rc2_binding_scope_or_receipt_mismatch_never_writes_rc4(tmp_path, monkeypatch, change):
    adapter, session, request, source, calls = setup(tmp_path, monkeypatch)
    with pytest.raises(SessionConflict):
        migration.migrate(adapter, session, {**request, **change})
    assert adapter.written == 0 and not adapter._acp_binding_path(session, request["workspace_id"]).exists()
    assert source.exists() and not calls


def test_rc2_mount_must_be_read_only_and_source_remains_untouched(tmp_path, monkeypatch):
    adapter, session, request, source, calls = setup(tmp_path, monkeypatch)
    old = source.read_bytes()
    monkeypatch.setattr(migration.os, "statvfs", lambda _: SimpleNamespace(f_flag=0))
    with pytest.raises(SessionConflict, match="read-only"):
        migration.migrate(adapter, session, request)
    assert source.read_bytes() == old and not calls


def test_replacement_endpoint_uses_migration_when_rc4_checkpoint_is_missing(tmp_path, monkeypatch):
    workspace = "workspace_123"
    (tmp_path / "new" / workspace).mkdir(parents=True)
    adapter = FakeAdapter(tmp_path / "new", {})
    session = "session_" + "a" * 32
    request = {
        "owner_principal": "user:alice", "workspace_id": workspace,
        "trace_id": "trace_123", "root_run_id": "d" * 32,
        "sequence": 8, "event_sha256": "e" * 64, "trace_tail": 10,
    }
    token = "secret-" + "s" * 40
    calls = []
    monkeypatch.setattr(runtime_main, "adapter", adapter)
    monkeypatch.setenv("BYQ_RUNTIME_AUTHORITY_TOKEN", token)
    monkeypatch.setattr(session_replacement, "has_proof", lambda _path: False)
    monkeypatch.setattr(
        migration, "migrate",
        lambda selected_adapter, selected_session, payload: calls.append(
            (selected_adapter, selected_session, payload)) or {"state": "settled"},
    )

    result = runtime_main.replace_missing_binding(
        session, request, authorization=f"Bearer {token}")

    assert result == {"state": "settled"}
    assert calls == [(adapter, session, request)]


def test_duplicate_replacement_post_returns_migrated_binding_without_reconfirming(tmp_path, monkeypatch):
    adapter, session, request, source, calls = setup(tmp_path, monkeypatch)
    monkeypatch.setattr(runtime_main, "adapter", adapter)
    token = os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"]

    first = runtime_main.replace_missing_binding(
        session, request, authorization=f"Bearer {token}")
    second = runtime_main.replace_missing_binding(
        session, request, authorization=f"Bearer {token}")

    target = adapter._acp_binding_path(session, request["workspace_id"])
    assert first == second == adapter.recovery_binding(session)
    assert target.is_file() and source.is_file()
    assert len(calls) == 1


def test_existing_current_binding_without_rc2_source_still_uses_normal_replacement_guard(
    tmp_path, monkeypatch,
):
    adapter, session, request, _source, _calls = setup(tmp_path, monkeypatch)
    target = adapter._acp_binding_path(session, request["workspace_id"])
    target.parent.mkdir(mode=0o700)
    existing = b"current-rc4-binding-is-never-overwritten"
    target.write_bytes(existing)
    token = os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"]
    invoked = []

    def reject_current_binding(selected_session, payload):
        invoked.append((selected_session, payload))
        raise SessionConflict("current ACP binding cannot be replaced")

    adapter.replace_missing_binding = reject_current_binding
    monkeypatch.setattr(runtime_main, "adapter", adapter)
    monkeypatch.setattr(migration, "has_legacy_binding", lambda *_args: False)

    with pytest.raises(runtime_main.HTTPException) as raised:
        runtime_main.replace_missing_binding(
            session, request, authorization=f"Bearer {token}")

    assert raised.value.status_code == 409
    assert invoked == [(session, request)]
    assert target.read_bytes() == existing
