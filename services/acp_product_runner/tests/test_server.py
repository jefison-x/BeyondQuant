"""Keyless qualification for the single-workspace Product ACP slot."""

from __future__ import annotations

import hmac
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from types import SimpleNamespace
from pathlib import Path

import pytest

from packages.contracts.acp_product_slot import product_scope_digest, validate_product_scope
from services.acp_product_runner import server as slot


SECRET = bytes(range(32))
WORKSPACE = "workspace-team-a"
ECHO_CODE = (
    "import os,sys,time; "
    "sys.stdout.write('home='+os.environ['DSH_HOME']+'\\n'); sys.stdout.flush(); "
    "line=sys.stdin.buffer.readline(); sys.stdout.buffer.write(b'echo:'+line); "
    "sys.stdout.flush(); time.sleep(60)"
)


def _scope(*, workspace_id: str = WORKSPACE, root: str = "a", generation: str = "b",
           cwd_leaf: str = "root-c") -> dict[str, str]:
    kind = cwd_leaf.partition("-")[0]
    suffix = "e" if cwd_leaf.endswith("-c") else "f"
    return {
        "workspace_id": workspace_id,
        "owner_principal": "user:alice",
        "session_id": "session_123",
        "trace_id": "trace_123",
        "root_run_id": root * 32,
        "runtime_boot_id": "d" * 32,
        "generation_id": f"generation-{generation * 32}",
        "cwd_leaf": f"{kind}-{suffix * 32}",
    }


def _environment(scope: dict[str, str]) -> dict[str, str]:
    env = {
        "BYQ_MCP_URL": "http://mcp:8300/mcp/v1",
        "BYQ_MCP_ACP_DISCOVERY_TOKEN": "d" * 40,
        "BYQ_MCP_ACP_SIGNING_KEY": "s" * 40,
        "BYQ_RUNTIME_BOOT_ID": scope["runtime_boot_id"],
        "BYQ_OWNER_PRINCIPAL": scope["owner_principal"],
        "BYQ_WORKSPACE_ID": scope["workspace_id"],
        "BYQ_ACTOR_PRINCIPAL": f"byq-product-agent-{scope['session_id']}",
        "BYQ_TRACE_ID": scope["trace_id"],
        "BYQ_SESSION_ID": scope["session_id"],
        "BYQ_PROVIDER_SESSION_ID": str(uuid.uuid5(
            uuid.NAMESPACE_URL, "byq-test:" + scope["session_id"],
        )),
        "BYQ_DSH_RUN_ID": scope["generation_id"],
        "BYQ_ROOT_RUN_ID": scope["root_run_id"],
        "DEEPSEEK_API_KEY": "provider-key-qualification-only",
    }
    return env


def _task_ready_environment(scope: dict[str, str], *, official: bool = False) -> dict[str, str]:
    env = _environment(scope)
    if not official:
        env.pop("DEEPSEEK_API_KEY")
        env["OPENCODE_API_KEY"] = "opencode-key-qualification-only"
    return env


def _fake_popen_for_current_uid(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    real_popen = subprocess.Popen
    calls: list[dict[str, object]] = []

    def popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        observed = dict(kwargs)
        kwargs.pop("user")
        kwargs.pop("group")
        kwargs.pop("extra_groups")
        calls.append(observed)
        process = real_popen(*args, **kwargs)  # type: ignore[arg-type]
        observed["pid"] = process.pid
        return process

    monkeypatch.setattr(slot.subprocess, "Popen", popen)
    return calls


def _server(tmp_path: Path, code: str) -> tuple[slot.ProductSlotServer, threading.Thread]:
    previous_subreaper = slot._helpers._prctl_child_subreaper()
    assert slot._helpers._prctl_child_subreaper(enabled=True)
    assert slot._helpers._prctl_child_subreaper()
    assert slot._helpers._read_no_new_privs(os.getpid()) is True
    uid, gid = os.geteuid(), os.getegid()
    control_dir = tmp_path / "control"
    base = tmp_path / "dsh-sessions" / "dsh-v0.3.0-rc.4-acp"
    slot._prepare_root_directory(base, uid=uid, gid=gid, mode=0o710)
    try:
        server = slot.ProductSlotServer(
            secret=SECRET,
            workspace_id=WORKSPACE,
            socket_path=control_dir / "control.sock",
            control_directory=control_dir,
            session_base=base,
            state_dir=tmp_path / "state",
            ready_file=control_dir / "ready",
            launcher=(sys.executable, "-u", "-c", code),
            child_uid=uid,
            child_gid=gid,
            runner_uid=uid,
            control_gid=gid,
            state_gid=gid,
        )
    except BaseException:
        if slot._helpers._prctl_child_subreaper() != previous_subreaper:
            assert slot._helpers._prctl_child_subreaper(enabled=previous_subreaper)
        raise
    def serve() -> None:
        try:
            server.serve_forever(poll_interval=0.01)
        except slot.RetireSlot:
            return

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    server._test_previous_subreaper = previous_subreaper
    return server, thread


def _close_server(server: slot.ProductSlotServer, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=3)
    assert not thread.is_alive()
    previous = server._test_previous_subreaper
    if slot._helpers._prctl_child_subreaper() != previous:
        assert slot._helpers._prctl_child_subreaper(enabled=previous)
    assert slot._helpers._prctl_child_subreaper() == previous


def _connect(path: Path) -> tuple[socket.socket, str]:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(4)
    connection.connect(str(path))
    challenge = slot._helpers._read_json_frame(connection, slot.CHALLENGE)
    assert set(challenge) == {"v", "challenge", "mac"}
    signature = challenge.pop("mac")
    assert isinstance(signature, str)
    assert hmac.compare_digest(signature, slot._reply_mac(challenge, SECRET))
    return connection, str(challenge["challenge"])


def _start(connection: socket.socket, challenge: str, scope: dict[str, str],
           env: dict[str, str] | None = None, *, no_deadline: bool = False,
           guard_b64: str | None = None) -> tuple[str, str]:
    nonce = os.urandom(32).hex()
    request = {
        "v": slot.PROTOCOL_VERSION,
        "challenge": challenge,
        "nonce": nonce,
        "scope": scope,
        "env": _environment(scope) if env is None else env,
        "deadline_at_ms": (None if no_deadline
                            else int(time.time() * 1000) + 15_000),
    }
    if guard_b64 is not None:
        request["guard_b64"] = guard_b64
    request["mac"] = slot._helpers.sign_start_message(request, SECRET)
    slot._helpers._send_json(connection, slot.START, request)
    return nonce, product_scope_digest(scope)


def _verified_reply(connection: socket.socket, frame_type: int,
                    expected: set[str]) -> dict[str, object]:
    reply = slot._helpers._read_json_frame(connection, frame_type)
    assert set(reply) == expected
    signature = reply.pop("mac")
    assert isinstance(signature, str)
    assert hmac.compare_digest(signature, slot._reply_mac(reply, SECRET))
    return reply


def _adapter_prepare_cwd(cwd: Path) -> None:
    """Model the trusted Adapter preparing a private home and temp leaf."""
    cwd.mkdir(mode=0o700, parents=True)
    (cwd / "tmp").mkdir(mode=0o700)
    assert stat.S_IMODE(os.stat(cwd).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(cwd / "tmp").st_mode) == 0o700


def _receive_reject(connection: socket.socket, challenge: str, nonce: str,
                    digest: str) -> str:
    reply = _verified_reply(
        connection, slot.REJECT,
        {"v", "challenge", "nonce", "scope_digest", "code", "mac"},
    )
    assert reply["challenge"] == challenge
    assert reply["nonce"] == nonce
    assert reply["scope_digest"] == digest
    return str(reply["code"])


def _cancel_root(path: Path, scope: dict[str, str], expected_cwd: Path,
                 env: dict[str, str] | None = None,
                 expected_cleanup: str = "proven") -> dict[str, object]:
    connection, challenge = _connect(path)
    nonce, digest = _start(connection, challenge, scope, env)
    ready = _verified_reply(
        connection, slot.READY,
        {"v", "challenge", "nonce", "scope_digest", "cwd", "mac"},
    )
    assert ready["challenge"] == challenge
    assert ready["nonce"] == nonce
    assert ready["scope_digest"] == digest
    assert ready["cwd"] == str(expected_cwd)
    output = bytearray()
    while b"home=" not in output:
        frame_type, payload = slot._helpers.read_frame(connection)
        assert frame_type == slot.STDOUT
        output.extend(payload)
    assert f"home={expected_cwd}\n".encode() in output
    connection.sendall(slot._helpers.encode_frame(slot.STDIN, b"hello\n"))
    while b"echo:hello\n" not in output:
        frame_type, payload = slot._helpers.read_frame(connection)
        assert frame_type == slot.STDOUT
        output.extend(payload)
    connection.sendall(slot._helpers.encode_frame(slot.CANCEL, b""))
    exit_reply = _verified_reply(
        connection, slot.EXIT,
        {"v", "challenge", "nonce", "scope_digest", "code", "signal",
         "reason", "cleanup", "mac"},
    )
    assert exit_reply["challenge"] == challenge
    assert exit_reply["nonce"] == nonce
    assert exit_reply["scope_digest"] == digest
    assert exit_reply["cleanup"] == expected_cleanup
    assert exit_reply["reason"] in {"cancelled", "process_exit"}
    connection.close()
    return ready


def test_scope_and_environment_contract_are_closed() -> None:
    scope = _scope()
    assert validate_product_scope(scope) == scope
    assert len(product_scope_digest(scope)) == 64
    env = _environment(scope)
    assert slot.validate_product_environment(env, scope) == env
    with pytest.raises(slot.ProductSlotContractError):
        validate_product_scope({**scope, "cwd_leaf": "../outside"})
    with pytest.raises(slot.ProductSlotContractError):
        slot.validate_product_environment(
            {**env, "BYQ_RUNTIME_AUTHORITY_TOKEN": "forbidden"}, scope,
        )


def test_search_credential_is_optional_with_only_official_model_value_reuse() -> None:
    scope = _scope()
    env = _environment(scope)
    search_key = "synthetic-search-secret"
    env["DEEPSEEK_SEARCH_API_KEY"] = search_key
    assert slot.validate_product_environment(env, scope)["DEEPSEEK_SEARCH_API_KEY"] == search_key
    same_official = {**env, "DEEPSEEK_SEARCH_API_KEY": env["DEEPSEEK_API_KEY"]}
    assert slot.validate_product_environment(same_official, scope) == same_official
    for internal in ("BYQ_MCP_ACP_DISCOVERY_TOKEN", "BYQ_MCP_ACP_SIGNING_KEY"):
        with pytest.raises(slot.ProductSlotContractError, match="distinct"):
            slot.validate_product_environment(
                {**env, "DEEPSEEK_SEARCH_API_KEY": env[internal]}, scope,
            )
    go_model = {key: value for key, value in env.items() if key != "DEEPSEEK_API_KEY"}
    go_model["OPENCODE_API_KEY"] = "go-model-key"
    with pytest.raises(slot.ProductSlotContractError, match="distinct"):
        slot.validate_product_environment(
            {**go_model, "DEEPSEEK_SEARCH_API_KEY": "go-model-key"}, scope,
        )

    for bad_value in ("", object()):
        invalid = {**env, "DEEPSEEK_SEARCH_API_KEY": bad_value}
        with pytest.raises(slot.ProductSlotContractError) as error:
            slot.validate_product_environment(invalid, scope)
        assert search_key not in str(error.value)
        assert "provider-key-qualification-only" not in str(error.value)

    without_search = {key: value for key, value in env.items()
                      if key != "DEEPSEEK_SEARCH_API_KEY"}
    assert slot.validate_product_environment(without_search, scope) == without_search

    two_model_keys = {**without_search, "OPENCODE_API_KEY": "another-model-key"}
    with pytest.raises(slot.ProductSlotContractError, match="exactly one") as error:
        slot.validate_product_environment(two_model_keys, scope)
    assert "another-model-key" not in str(error.value)


def _private_state_snapshot(state_dir: Path) -> dict[Path, bytes | None]:
    return {
        path.relative_to(state_dir): path.read_bytes() if path.is_file() else None
        for path in state_dir.rglob("*")
    }


def test_workspace_mismatch_is_signed_and_never_creates_a_cwd(tmp_path: Path,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_popen_for_current_uid(monkeypatch)
    server, thread = _server(tmp_path, "import sys,time; time.sleep(60)")
    path = tmp_path / "control" / "control.sock"
    try:
        before = _private_state_snapshot(server.state_dir)
        scope = _scope(workspace_id="another-workspace")
        connection, challenge = _connect(path)
        nonce, digest = _start(connection, challenge, scope)
        assert _receive_reject(connection, challenge, nonce, digest) == "workspace_mismatch"
        assert not (server.session_base / "another-workspace").exists()
        assert _private_state_snapshot(server.state_dir) == before
        assert calls == []
        connection.close()
    finally:
        _close_server(server, thread)


def test_forbidden_authority_environment_is_rejected_before_consumption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_popen_for_current_uid(monkeypatch)
    server, thread = _server(tmp_path, "import sys,time; time.sleep(60)")
    path = tmp_path / "control" / "control.sock"
    try:
        before = _private_state_snapshot(server.state_dir)
        scope = _scope()
        env = {**_environment(scope), "BYQ_RUNTIME_AUTHORITY_TOKEN": "forbidden"}
        connection, challenge = _connect(path)
        nonce, digest = _start(connection, challenge, scope, env)
        assert _receive_reject(connection, challenge, nonce, digest) == "environment_rejected"
        assert not (server.session_root / scope["cwd_leaf"]).exists()
        assert _private_state_snapshot(server.state_dir) == before
        assert calls == []
        connection.close()
    finally:
        _close_server(server, thread)


def test_deadline_after_scope_consumption_is_reported_as_consumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_popen_for_current_uid(monkeypatch)
    server, thread = _server(tmp_path, "import sys,time; time.sleep(60)")
    original_clock = slot.time
    monotonic_values = iter((100.0, 10_000.0, 20_000.0))
    monkeypatch.setattr(slot, "time", SimpleNamespace(
        time=original_clock.time,
        monotonic=lambda: next(monotonic_values),
    ))
    path = tmp_path / "control" / "control.sock"
    try:
        scope = _scope()
        connection, challenge = _connect(path)
        nonce, digest = _start(connection, challenge, scope)
        assert _receive_reject(connection, challenge, nonce, digest) == "scope_consumed"
        connection.close()
        assert len(list(server.state_dir.glob("*.used"))) == 1
        assert not (server.session_root / scope["cwd_leaf"]).exists()
        assert calls == []

        # A caller's retry with that same prelaunch scope must see the durable
        # tombstone, never be told it is available after the deadline race.
        retry, retry_challenge = _connect(path)
        retry_nonce, retry_digest = _start(retry, retry_challenge, scope)
        assert _receive_reject(retry, retry_challenge, retry_nonce, retry_digest) == "scope_consumed"
        retry.close()
    finally:
        _close_server(server, thread)


def test_signed_cleanup_allows_serial_reuse_and_replay_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_popen_for_current_uid(monkeypatch)
    server, thread = _server(tmp_path, ECHO_CODE)
    path = tmp_path / "control" / "control.sock"
    try:
        scope_one = _scope(root="a", generation="b")
        expected_cwd = server.session_root / scope_one["cwd_leaf"]
        _adapter_prepare_cwd(expected_cwd)
        first = _cancel_root(path, scope_one, expected_cwd)
        assert first["cwd"] == str(expected_cwd)

        # A later root resumes the same native working directory after the
        # caller has settled the previous root; it gets a fresh root scope.
        scope_two = {**scope_one, "root_run_id": "f" * 32,
                     "generation_id": "generation-" + "1" * 32}
        env_two = _environment(scope_two)
        env_two["BYQ_NATIVE_ROOT_SESSION_ID"] = "123e4567-e89b-42d3-a456-426614174000"
        _cancel_root(path, scope_two, expected_cwd, env_two)

        replay, challenge = _connect(path)
        nonce, digest = _start(replay, challenge, scope_two, env_two)
        assert _receive_reject(replay, challenge, nonce, digest) == "scope_consumed"
        replay.close()

        assert len(calls) == 2
        assert all(call["user"] == os.geteuid() and call["group"] == os.getegid()
                   and call["extra_groups"] == () for call in calls)
        assert all(call["cwd"] == "/" for call in calls)
        assert server.retire_requested is False
    finally:
        _close_server(server, thread)


def test_workspace_cwd_is_canonical_and_group_specific(tmp_path: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_popen_for_current_uid(monkeypatch)
    server, thread = _server(tmp_path, ECHO_CODE)
    try:
        assert (tmp_path / "control" / "ready").read_text(encoding="ascii") == WORKSPACE + "\n"
        scope = _scope(cwd_leaf="session-c")
        expected = tmp_path / "dsh-sessions" / "dsh-v0.3.0-rc.4-acp" / WORKSPACE / scope["cwd_leaf"]
        root_info = os.stat(server.session_root)
        assert root_info.st_gid == os.getegid()
        assert stat.S_IMODE(root_info.st_mode) == 0o770
        assert os.access(server.session_root, os.W_OK | os.X_OK)
        _adapter_prepare_cwd(expected)
        ready = _cancel_root(tmp_path / "control" / "control.sock", scope, expected)
        assert Path(str(ready["cwd"])).parent == server.session_root
        assert server.session_root.name == scope["workspace_id"]
        assert server.session_root.parent == server.session_base
    finally:
        _close_server(server, thread)


def test_product_scope_cleanup_receipt_is_persisted_atomically_and_signed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_popen_for_current_uid(monkeypatch)
    server, thread = _server(tmp_path, ECHO_CODE)
    try:
        scope = _scope()
        cwd = server.session_root / scope["cwd_leaf"]
        _adapter_prepare_cwd(cwd)
        _cancel_root(tmp_path / "control" / "control.sock", scope, cwd)
        digest = product_scope_digest(scope)
        directory = tmp_path / "control" / "cleanup-receipts"
        path = directory / f"{digest}.json"
        assert path.is_file()
        assert not list(directory.glob("*.tmp"))
        raw = json.loads(path.read_text())
        mac = raw.pop("mac")
        assert slot._helpers.sign_runner_reply(raw, SECRET) == mac
        # Closed key set: the Product receipt binds only its own scope contract
        # and never forges judgment fields (task_id/call_identity/authority_epoch).
        assert set(raw) == {
            "schema_version", "scope_digest", "workspace_id", "owner_principal",
            "session_id", "trace_id", "root_run_id", "runtime_boot_id",
            "generation_id", "cwd_leaf", "runner_instance_id", "code", "signal",
            "reason", "cleanup",
        }
        assert raw["schema_version"] == slot._PRODUCT_CLEANUP_RECEIPT_SCHEMA
        assert raw["scope_digest"] == digest
        assert raw["cleanup"] == "proven"
        assert raw["workspace_id"] == scope["workspace_id"]
        assert raw["owner_principal"] == scope["owner_principal"]
        assert raw["session_id"] == scope["session_id"]
        assert raw["trace_id"] == scope["trace_id"]
        assert raw["root_run_id"] == scope["root_run_id"]
        assert raw["runtime_boot_id"] == scope["runtime_boot_id"]
        assert raw["generation_id"] == scope["generation_id"]
        assert raw["cwd_leaf"] == scope["cwd_leaf"]
        assert raw["runner_instance_id"] == server.instance_id
        assert raw["code"] is None or type(raw["code"]) is int
        assert raw["signal"] is None or type(raw["signal"]) is int
        assert raw["reason"] in {"cancelled", "process_exit"}
    finally:
        _close_server(server, thread)


def test_ordinary_v2_no_deadline_start_relays_normal_exit_and_persists_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_popen_for_current_uid(monkeypatch)
    server, thread = _server(tmp_path, "import sys; print('normal-exit', flush=True)")
    connection = None
    try:
        scope = _scope()
        cwd = server.session_root / scope["cwd_leaf"]
        _adapter_prepare_cwd(cwd)
        ordinary_b64, _overlay = _ordinary_options_overlay()
        connection, challenge = _connect(tmp_path / "control" / "control.sock")
        nonce, digest = _start(
            connection, challenge, scope, no_deadline=True, guard_b64=ordinary_b64)

        ready = _verified_reply(
            connection, slot.READY,
            {"v", "challenge", "nonce", "scope_digest", "cwd", "mac"},
        )
        assert ready["challenge"] == challenge
        assert ready["nonce"] == nonce
        assert ready["scope_digest"] == digest
        assert ready["cwd"] == str(cwd)
        frames = bytearray()
        while b"normal-exit\n" not in frames:
            frame_type, payload = slot._helpers.read_frame(connection)
            assert frame_type == slot.STDOUT
            frames.extend(payload)
        exit_reply = _verified_reply(
            connection, slot.EXIT,
            {"v", "challenge", "nonce", "scope_digest", "code", "signal",
             "reason", "cleanup", "mac"},
        )
        assert exit_reply["challenge"] == challenge
        assert exit_reply["nonce"] == nonce
        assert exit_reply["scope_digest"] == digest
        assert exit_reply["reason"] == "process_exit"
        assert exit_reply["cleanup"] == "proven"

        receipt_path = (tmp_path / "control" / "cleanup-receipts"
                        / f"{digest}.json")
        raw = json.loads(receipt_path.read_text(encoding="utf-8"))
        mac = raw.pop("mac")
        assert slot._helpers.sign_runner_reply(raw, SECRET) == mac
        assert raw["reason"] == "process_exit"
        assert raw["cleanup"] == "proven"
    finally:
        if connection is not None:
            connection.close()
        _close_server(server, thread)


def test_cleanup_receipt_write_failure_keeps_cleanup_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_popen_for_current_uid(monkeypatch)

    def fail_write(*args: object, **kwargs: object) -> None:
        raise OSError("synthetic cleanup receipt write failure")

    monkeypatch.setattr(slot, "_persist_product_cleanup_receipt", fail_write)
    server, thread = _server(tmp_path, ECHO_CODE)
    try:
        scope = _scope()
        cwd = server.session_root / scope["cwd_leaf"]
        _adapter_prepare_cwd(cwd)
        _cancel_root(tmp_path / "control" / "control.sock", scope, cwd,
                     expected_cleanup="unknown")
        assert server.retire_requested is True
        # A failed write must leave no proven receipt behind.
        directory = tmp_path / "control" / "cleanup-receipts"
        assert not directory.exists() or not list(directory.glob("*.json"))
        thread.join(timeout=3)
        assert not thread.is_alive()
    finally:
        _close_server(server, thread)


def test_relay_unknown_exit_retires_the_only_workspace_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_popen_for_current_uid(monkeypatch)
    real_cleanup = slot._helpers._terminate_and_reap

    def cleanup_but_report_unknown(process: subprocess.Popen[bytes], *, child_uid: int):
        code, child_signal, _cleanup = real_cleanup(process, child_uid=child_uid)
        return code, child_signal, "unknown"

    monkeypatch.setattr(slot._helpers, "_terminate_and_reap", cleanup_but_report_unknown)
    server, thread = _server(tmp_path, ECHO_CODE)
    try:
        scope = _scope()
        cwd = server.session_root / scope["cwd_leaf"]
        _adapter_prepare_cwd(cwd)
        _cancel_root(
            tmp_path / "control" / "control.sock", scope, cwd,
            expected_cleanup="unknown",
        )
        assert server.retire_requested is True
        thread.join(timeout=3)
        assert not thread.is_alive()
    finally:
        _close_server(server, thread)


def test_unproven_startup_cleanup_retires_the_only_workspace_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_popen_for_current_uid(monkeypatch)
    real_cleanup = slot._helpers._terminate_and_reap
    real_nnp = slot._helpers._read_no_new_privs

    def cleanup_but_report_unknown(process: subprocess.Popen[bytes], *, child_uid: int):
        code, child_signal, _cleanup = real_cleanup(process, child_uid=child_uid)
        return code, child_signal, "unknown"

    def child_nnp_unverified(pid: int) -> bool | None:
        return False if pid != os.getpid() else real_nnp(pid)

    monkeypatch.setattr(slot._helpers, "_terminate_and_reap", cleanup_but_report_unknown)
    monkeypatch.setattr(slot._helpers, "_read_no_new_privs", child_nnp_unverified)
    server, thread = _server(tmp_path, "import sys,time; time.sleep(60)")
    try:
        scope = _scope()
        _adapter_prepare_cwd(server.session_root / scope["cwd_leaf"])
        connection, challenge = _connect(tmp_path / "control" / "control.sock")
        nonce, digest = _start(connection, challenge, scope)
        assert _receive_reject(connection, challenge, nonce, digest) == "launch_failed"
        connection.close()
        assert server.retire_requested is True
        thread.join(timeout=3)
        assert not thread.is_alive()
    finally:
        _close_server(server, thread)


def test_child_environment_forces_runner_runtime_root_and_drops_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_SEARCH_API_KEY", "ambient-runner-search-must-not-leak")
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "BYQ_DSH_RUNTIME_ROOT": "/evil-attacker-root",
        "NARB_DISABLE_NATIVE_CACHE": "0",
        "BYQ_RUNTIME_AUTHORITY_TOKEN": "authority",
        "DEEPSEEK_API_KEY_UPSTREAM": "search",
        "BYQ_WORKSPACE_ID": "workspace-team-a",
        "HTTP_PROXY": "http://proxy.invalid:8080",
        "HTTPS_PROXY": "http://proxy.invalid:8080",
        "ALL_PROXY": "http://proxy.invalid:8080",
        "http_proxy": "http://proxy.invalid:8080",
        "https_proxy": "http://proxy.invalid:8080",
        "all_proxy": "http://proxy.invalid:8080",
        "NO_PROXY": "example.invalid",
        "no_proxy": "example.invalid",
    }
    child = slot._minimal_child_environment(
        env, home, tmp_path / "sessions", Path("/opt/dsh-runtime"))
    assert child["BYQ_DSH_RUNTIME_ROOT"] == "/opt/dsh-runtime"
    assert child["NARB_DISABLE_NATIVE_CACHE"] == "1"
    assert "BYQ_RUNTIME_AUTHORITY_TOKEN" not in child
    assert "DEEPSEEK_API_KEY_UPSTREAM" not in child
    assert "DEEPSEEK_SEARCH_API_KEY" not in child
    assert child["BYQ_WORKSPACE_ID"] == "workspace-team-a"
    assert not ({
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
        "all_proxy", "NO_PROXY", "no_proxy",
    } & child.keys())

    validated = {**env, "DEEPSEEK_SEARCH_API_KEY": "validated-search-secret"}
    child = slot._minimal_child_environment(
        validated, home, tmp_path / "sessions", Path("/opt/dsh-runtime"))
    assert child["DEEPSEEK_SEARCH_API_KEY"] == "validated-search-secret"


def _guard_overlay_b64(*, headers):
    import base64
    from packages.contracts.continuation_request import profile_binding, request_limits
    chat = {
        "api": "openai-completions",
        "apiKeyEnv": "OPENCODE_API_KEY",
        "baseURL": "http://172.31.7.9:41337",
        "retryPolicy": {"mode": "normal", "maxRetries": 0},
        "models": [{"id": "deepseek-v4.1-flash", "maxTokens": 8192}],
    }
    if headers is not None:
        chat["headers"] = headers
    overlay = [
        {"id": "web-search-deepseek", "disabled": True},
        {"id": "tool-web", "disabled": True},
        {"id": "llm-deepseek", "config": {"maxTokens": 8192}},
        {"id": "llm-pi-ai", "config": {"providers": {"opencode-go-chat": chat}}},
        {"insert": [{"id": "byq-continuation-budget",
                     "name": "file:///opt/byq/runtime/byq-continuation-budget.js",
                     "config": {"deadlineEpochMs": int(time.time() * 1000) + 60_000,
                                "reservationId": "continuation_" + "a" * 32,
                                "executionProfile": profile_binding(),
                                "requestLimits": request_limits()}}]},
    ]
    return base64.b64encode(json.dumps(
        overlay, sort_keys=True, separators=(",", ":")).encode()).decode()


def test_validate_guard_requires_the_exact_route_session_header():
    # The trusted runner must accept the exact generated shape, including the
    # x-opencode-session route header (ADR-0105), and reject a missing or altered
    # header, so the OpenCode Go route can never be dispatched without its
    # session identity or with an arbitrary header.
    accepted = slot._validate_guard(_guard_overlay_b64(
        headers={"x-opencode-session": "123e4567-e89b-42d3-a456-426614174000"}))
    assert isinstance(accepted, list) and len(accepted) == 5
    with pytest.raises(slot.ProductSlotError):
        slot._validate_guard(_guard_overlay_b64(headers=None))
    with pytest.raises(slot.ProductSlotError):
        slot._validate_guard(_guard_overlay_b64(headers={"x-other": "value"}))
    with pytest.raises(slot.ProductSlotError):
        slot._validate_guard(_guard_overlay_b64(headers={"x-opencode-session": "not-a-uuid"}))


def test_validate_guard_accepts_the_ordinary_count_only_product_turn_overlay():
    import base64

    from packages.contracts.product_turn_request import (
        PRODUCT_TURN_LIMITS, PRODUCT_TURN_PROFILE_ID, PRODUCT_TURN_PROFILE_SHA256,
        PRODUCT_TURN_PROFILE_VERSION)

    def encode(value):
        return base64.b64encode(json.dumps(
            value, sort_keys=True, separators=(",", ":")).encode()).decode()

    chat = {
        "api": "openai-completions",
        "apiKeyEnv": "OPENCODE_API_KEY",
        "baseURL": "http://172.31.7.9:41337",
        "retryPolicy": {"mode": "normal", "maxRetries": 0},
        "headers": {"x-opencode-session": "123e4567-e89b-42d3-a456-426614174000"},
        "models": [{"id": "deepseek-v4.1-flash", "maxTokens": 8192}],
    }
    guard_config = {
        "guardMode": "count-only",
        "deadlineEpochMs": int(time.time() * 1000) + 60_000,
        "executionProfile": {"profile_id": PRODUCT_TURN_PROFILE_ID,
                             "profile_version": PRODUCT_TURN_PROFILE_VERSION,
                             "profile_sha256": PRODUCT_TURN_PROFILE_SHA256},
        "requestLimits": dict(PRODUCT_TURN_LIMITS),
    }
    # This is the exact PRE-injection overlay that
    # `app.continuation_budget.create_acp_product_budget_overlay` sends in the
    # START frame: closed identity + limits, and NO journalPath. The trusted
    # Adapter injects journalPath into the on-disk patch from the
    # workspace-bound session home after the frame is validated.
    overlay = [
        {"id": "llm-pi-ai", "config": {"providers": {"opencode-go-chat": chat}}},
        {"insert": [{"id": "byq-continuation-budget",
                     "name": "file:///opt/byq/runtime/byq-continuation-budget.js",
                     "config": guard_config}]},
    ]
    accepted = slot._validate_guard(encode(overlay))
    assert isinstance(accepted, list) and len(accepted) == 2
    # A frame-supplied journalPath (arbitrary absolute path), a continuation
    # reservation, a widened limit, or a foreign profile is refused.
    for mutate in (
        lambda value: value[1]["insert"][0]["config"].update(
            {"journalPath": "/tmp/product-turn-tool-guard.jsonl"}),
        lambda value: value[1]["insert"][0]["config"].update({"reservationId": "continuation_" + "a" * 32}),
        lambda value: value[1]["insert"][0]["config"]["requestLimits"].update({"max_tool_calls": 17}),
        lambda value: value[1]["insert"][0]["config"]["executionProfile"].update({"profile_id": "task-ready-read.v1"}),
    ):
        bad = json.loads(json.dumps(overlay))
        mutate(bad)
        with pytest.raises(slot.ProductSlotError):
            slot._validate_guard(encode(bad))


def _ordinary_options_overlay(options=None, *, revision=4):
    import base64

    from packages.contracts.agent_execution_options import default_agent_execution_options
    from packages.contracts.product_turn_request import (
        product_turn_execution_limits, product_turn_execution_output_cap,
        product_turn_execution_profile,
    )

    values = default_agent_execution_options() if options is None else options
    profile = product_turn_execution_profile(values, revision=revision)
    output_limit = product_turn_execution_output_cap(values)
    model = {"id": "deepseek-v4.1-flash"}
    if output_limit is not None:
        model["maxTokens"] = output_limit
    overlay = [
        {"id": "llm-pi-ai", "config": {"providers": {"opencode-go-chat": {
            "api": "openai-completions",
            "apiKeyEnv": "OPENCODE_API_KEY",
            "baseURL": "http://172.31.7.9:41337",
            "retryPolicy": {"mode": "normal", "maxRetries": 0},
            "headers": {"x-opencode-session": "123e4567-e89b-42d3-a456-426614174000"},
            "models": [model],
        }}}},
        {"insert": [{"id": "byq-continuation-budget",
                     "name": "file:///opt/byq/runtime/byq-continuation-budget.js",
                     "config": {"guardMode": "ordinary-options",
                                "executionProfile": profile,
                                "requestLimits": product_turn_execution_limits(values)}}]},
    ]
    return base64.b64encode(json.dumps(
        overlay, sort_keys=True, separators=(",", ":")).encode()).decode(), overlay


def _task_ready_options_overlay(options=None, *, revision=4, root="a" * 32,
                                provider=None, model=None):
    import base64

    from packages.contracts.agent_execution_options import default_agent_execution_options
    from packages.contracts.continuation_request import (
        ALLOWED_MODEL, ALLOWED_PROVIDER, OFFICIAL_MODEL, OFFICIAL_PROVIDER,
        continuation_reservation_v3,
    )
    from packages.contracts.product_turn_request import product_turn_execution_limits

    values = default_agent_execution_options() if options is None else options
    carrier = continuation_reservation_v3(
        owner_principal="owner-a", workspace_id="workspace-a",
        conversation_id="conversation-a", task_id="task_" + "1" * 32,
        event_key="ready-v1:" + "2" * 64,
        signal_job_id="signaljob_" + "3" * 32,
        result_artifact_id="artifact_" + "4" * 32,
        result_artifact_content_sha256="5" * 64,
        options=values, options_revision=revision,
        provider=provider or ALLOWED_PROVIDER, model=model or ALLOWED_MODEL,
    )
    profile = carrier["execution_profile"]
    limits = product_turn_execution_limits(values)
    output_values = [values[field] for field in (
        "max_output_tokens_per_call", "max_output_tokens_total",
    ) if values[field] is not None]
    output_cap = min(output_values) if output_values else None
    route_provider = provider or ALLOWED_PROVIDER
    route_model = model or ALLOWED_MODEL
    model_config = {"id": route_model}
    if output_cap is not None:
        model_config["maxTokens"] = output_cap
    if (route_provider, route_model) == (OFFICIAL_PROVIDER, OFFICIAL_MODEL):
        default_config = {
            "apiKeyEnv": "DEEPSEEK_API_KEY",
            "baseURL": "http://172.31.7.9:41337",
            "retryPolicy": {"mode": "normal", "maxRetries": 0},
            "models": [model_config],
        }
        provider_route = {"id": "llm-pi-ai", "disabled": True}
        route_selection = {"id": "acp", "config": {
            "provider": OFFICIAL_PROVIDER, "model": OFFICIAL_MODEL}}
    else:
        default_config = {} if output_cap is None else {"maxTokens": output_cap}
        provider_route = {"id": "llm-pi-ai", "config": {"providers": {"opencode-go-chat": {
            "api": "openai-completions",
            "apiKeyEnv": "OPENCODE_API_KEY",
            "baseURL": "http://172.31.7.9:41337",
            "retryPolicy": {"mode": "normal", "maxRetries": 0},
            "headers": {"x-opencode-session": "123e4567-e89b-42d3-a456-426614174000"},
            "models": [model_config],
        }}}}
        route_selection = None
    overlay = [
        {"id": "web-search-deepseek", "disabled": True},
        {"id": "tool-web", "disabled": True},
        {"id": "llm-deepseek", "config": default_config},
        provider_route,
    ]
    if route_selection is not None:
        overlay.append(route_selection)
    overlay.append({"insert": [{"id": "byq-continuation-budget",
                     "name": "file:///opt/byq/runtime/byq-continuation-budget.js",
                     "config": {
                         "guardMode": "task-ready-options",
                         "rootRunId": root,
                         "idempotencyKey": carrier["idempotency_key"],
                         "sourceFactSha256": carrier["source_fact_sha256"],
                         "executionProfile": profile,
                         "requestLimits": limits,
                     }}]},
    )
    return base64.b64encode(json.dumps(
        overlay, sort_keys=True, separators=(",", ":")).encode()).decode(), overlay


def _signed_start(*, deadline_at_ms, guard_b64, env=None):
    scope = _scope()
    challenge = "a" * 64
    request = {
        "v": slot.PROTOCOL_VERSION,
        "challenge": challenge,
        "nonce": "b" * 64,
        "scope": scope,
        "env": _environment(scope) if env is None else env,
        "deadline_at_ms": deadline_at_ms,
        "guard_b64": guard_b64,
    }
    request["mac"] = slot._helpers.sign_start_message(request, SECRET)
    return request, challenge


def test_ordinary_v2_profile_omits_implicit_output_cap_and_keeps_total_only_declaration():
    from packages.contracts.agent_execution_options import default_agent_execution_options

    ordinary_b64, ordinary_overlay = _ordinary_options_overlay()
    validated = slot._validate_guard(ordinary_b64)
    chat = validated[0]["config"]["providers"]["opencode-go-chat"]
    assert chat["models"] == [{"id": "deepseek-v4.1-flash"}]
    assert "maxTokens" not in chat["models"][0]

    total_only = default_agent_execution_options()
    total_only["max_output_tokens_per_call"] = 200
    total_only["max_output_tokens_total"] = 96
    total_b64, total_overlay = _ordinary_options_overlay(total_only)
    validated_total = slot._validate_guard(total_b64)
    total_chat = validated_total[0]["config"]["providers"]["opencode-go-chat"]
    assert total_chat["models"] == [{"id": "deepseek-v4.1-flash", "maxTokens": 96}]
    assert total_overlay[1]["insert"][0]["config"]["executionProfile"]["options_revision"] == 4

    bad = json.loads(json.dumps(ordinary_overlay))
    bad[0]["config"]["providers"]["opencode-go-chat"]["models"][0]["maxTokens"] = 4096
    import base64
    bad_b64 = base64.b64encode(json.dumps(
        bad, sort_keys=True, separators=(",", ":")).encode()).decode()
    with pytest.raises(slot.ProductSlotError, match="ordinary output parameter"):
        slot._validate_guard(bad_b64)


def test_official_ordinary_guard_selects_route_before_session_new():
    import base64
    from packages.contracts.agent_execution_options import default_agent_execution_options
    from packages.contracts.product_turn_request import (
        OFFICIAL_PRODUCT_TURN_MODEL, OFFICIAL_PRODUCT_TURN_PROVIDER,
        official_product_turn_execution_profile,
        product_turn_execution_limits, product_turn_execution_output_cap,
    )

    scope = _scope()
    profile = official_product_turn_execution_profile(
        default_agent_execution_options(), revision=4,
        owner_principal=scope["owner_principal"], session_id=scope["session_id"],
        trace_id=scope["trace_id"], root_run_id=scope["root_run_id"],
        runtime_boot_id=scope["runtime_boot_id"], runtime_generation=scope["generation_id"],
    )
    model = {"id": OFFICIAL_PRODUCT_TURN_MODEL}
    output_cap = product_turn_execution_output_cap(profile["options"])
    if output_cap is not None:
        model["maxTokens"] = output_cap
    overlay = [
        {"id": "llm-deepseek", "config": {
            "apiKeyEnv": "DEEPSEEK_API_KEY", "baseURL": "http://172.31.7.9:41337",
            "retryPolicy": {"mode": "normal", "maxRetries": 3,
                            "retryableCodes": ["INVALID_TOOL_ARGUMENTS"]}, "models": [model]}},
        {"id": "llm-pi-ai", "disabled": True},
        {"id": "acp", "config": {
            "provider": OFFICIAL_PRODUCT_TURN_PROVIDER,
            "model": OFFICIAL_PRODUCT_TURN_MODEL}},
        {"insert": [{"id": "byq-continuation-budget",
                     "name": "file:///opt/byq/runtime/byq-continuation-budget.js",
                     "config": {"guardMode": "ordinary-options",
                                "executionProfile": profile,
                                "requestLimits": product_turn_execution_limits(profile["options"])}}]},
    ]
    assert overlay[2] == {"id": "acp", "config": {
        "provider": OFFICIAL_PRODUCT_TURN_PROVIDER,
        "model": OFFICIAL_PRODUCT_TURN_MODEL,
    }}
    encoded = base64.b64encode(json.dumps(
        overlay, sort_keys=True, separators=(",", ":")).encode()).decode()
    for mode in ("enabled", "disabled", True, "off", None, []):
        changed = json.loads(json.dumps(overlay))
        changed[0]["config"]["thinking"] = mode
        raw = base64.b64encode(json.dumps(changed, sort_keys=True, separators=(",", ":")).encode()).decode()
        if mode in ("enabled", "disabled"):
            assert slot._validate_guard(raw)[0]["config"]["thinking"] == mode
        else:
            with pytest.raises(slot.ProductSlotError):
                slot._validate_guard(raw)
    assert slot._validate_guard(encoded)[2] == overlay[2]
    request, challenge = _signed_start(deadline_at_ms=None, guard_b64=encoded, env=_environment(scope))
    _scope_result, _env, deadline, _nonce, _guard, _binding = (
        slot._ProductRequestHandler._validate_start(request, challenge, SECRET))
    assert deadline is None

    for key, prefix in (("BYQ_RESEARCH_DATA_CONTINUATION_ID", "rdcontinuation_"),
                        ("BYQ_CONTINUATION_RESERVATION_ID", "continuation_")):
        request, challenge = _signed_start(
            deadline_at_ms=None, guard_b64=encoded,
            env={**_environment(scope), key: prefix + "b" * 32})
        with pytest.raises(slot.ProductSlotError, match="background execution"):
            slot._ProductRequestHandler._validate_start(request, challenge, SECRET)

    for change in ({"maxRetries": 3.0}, {"maxRetries": 4}, {"mode": "always"},
                   {"retryableCodes": ["INVALID_TOOL_ARGUMENTS", "TRANSPORT"]},
                   {"retryableCodes": ["EMPTY_RESPONSE"]}, {"backoff": {}}):
        altered = json.loads(json.dumps(overlay))
        altered[0]["config"]["retryPolicy"].update(change)
        with pytest.raises(slot.ProductSlotError):
            slot._validate_guard(base64.b64encode(json.dumps(
                altered, sort_keys=True, separators=(",", ":")).encode()).decode())

    overlay[2]["config"]["provider"] = "opencode-go-chat"
    malformed = base64.b64encode(json.dumps(
        overlay, sort_keys=True, separators=(",", ":")).encode()).decode()
    with pytest.raises(slot.ProductSlotError, match="provider selection"):
        slot._validate_guard(malformed)


def test_ordinary_runner_start_has_no_default_deadline_and_honors_only_user_runtime(monkeypatch):
    ordinary_b64, _ = _ordinary_options_overlay()
    request, challenge = _signed_start(deadline_at_ms=None, guard_b64=ordinary_b64)
    _scope_result, _env, deadline, _nonce, _guard, _binding = slot._ProductRequestHandler._validate_start(
        request, challenge, SECRET)
    assert deadline is None

    from packages.contracts.agent_execution_options import default_agent_execution_options
    from types import SimpleNamespace

    options = default_agent_execution_options()
    options["max_runtime_seconds"] = 7200
    finite_b64, _ = _ordinary_options_overlay(options)
    fixed_epoch = 1_700_000_000.0
    fixed_monotonic = 25_000.0
    requested_deadline = int(fixed_epoch * 1000) + 7200_000
    finite_request, finite_challenge = _signed_start(
        deadline_at_ms=requested_deadline, guard_b64=finite_b64)
    fixed_clock = SimpleNamespace(
        time=lambda: fixed_epoch,
        monotonic=lambda: fixed_monotonic,
    )
    with monkeypatch.context() as clock_patch:
        clock_patch.setattr(slot, "time", fixed_clock)
        _scope_result, _env, finite_deadline, _nonce, _guard, _binding = (
            slot._ProductRequestHandler._validate_start(
                finite_request, finite_challenge, SECRET))
    assert finite_deadline is not None
    assert finite_deadline == fixed_monotonic + 7200.0
    assert finite_deadline > fixed_monotonic + 3600.0

    with pytest.raises(slot.ProductSlotError, match="no user limit"):
        wrong_request, wrong_challenge = _signed_start(
            deadline_at_ms=int(time.time() * 1000) + 60_000,
            guard_b64=ordinary_b64)
        slot._ProductRequestHandler._validate_start(
            wrong_request, wrong_challenge, SECRET)


def test_task_ready_guard_binds_exact_profile_limits_and_signed_root():
    import base64

    guard_b64, overlay = _task_ready_options_overlay()
    validated = slot._validate_guard(guard_b64)
    assert validated[2] == {"id": "llm-deepseek", "config": {}}
    config = validated[4]["insert"][0]["config"]
    assert config["guardMode"] == "task-ready-options"
    assert "journalPath" not in config
    task_ready_env = _task_ready_environment(_scope())
    request, challenge = _signed_start(
        deadline_at_ms=None, guard_b64=guard_b64, env=task_ready_env)
    _scope_result, _env, deadline, _nonce, _guard, _binding = (
        slot._ProductRequestHandler._validate_start(request, challenge, SECRET))
    assert deadline is None

    unexpected_provider_env = _environment(_scope())
    credential_request, credential_challenge = _signed_start(
        deadline_at_ms=None, guard_b64=guard_b64, env=unexpected_provider_env)
    with pytest.raises(slot.ProductSlotError, match="credential does not match"):
        slot._ProductRequestHandler._validate_start(
            credential_request, credential_challenge, SECRET)

    extra_route_config = json.loads(json.dumps(overlay))
    extra_route_config[3]["config"]["globalConfig"] = {"provider": "synthetic"}
    extra_route_b64 = base64.b64encode(json.dumps(
        extra_route_config, sort_keys=True, separators=(",", ":")).encode()).decode()
    with pytest.raises(slot.ProductSlotError, match="route overlay is invalid"):
        slot._validate_guard(extra_route_b64)

    bool_retry = json.loads(json.dumps(overlay))
    bool_retry[3]["config"]["providers"]["opencode-go-chat"][
        "retryPolicy"]["maxRetries"] = False
    bool_retry_b64 = base64.b64encode(json.dumps(
        bool_retry, sort_keys=True, separators=(",", ":")).encode()).decode()
    with pytest.raises(slot.ProductSlotError, match="route overlay is invalid"):
        slot._validate_guard(bool_retry_b64)

    wrong_root = json.loads(json.dumps(overlay))
    wrong_root[4]["insert"][0]["config"]["rootRunId"] = "b" * 32
    wrong_root_b64 = base64.b64encode(json.dumps(
        wrong_root, sort_keys=True, separators=(",", ":")).encode()).decode()
    wrong_request, wrong_challenge = _signed_start(
        deadline_at_ms=None, guard_b64=wrong_root_b64, env=task_ready_env)
    with pytest.raises(slot.ProductSlotError, match="root differs"):
        slot._ProductRequestHandler._validate_start(
            wrong_request, wrong_challenge, SECRET)

    bad_cap = json.loads(json.dumps(overlay))
    bad_cap[2]["config"]["maxTokens"] = 8192
    bad_cap_b64 = base64.b64encode(json.dumps(
        bad_cap, sort_keys=True, separators=(",", ":")).encode()).decode()
    with pytest.raises(slot.ProductSlotError, match="registered provider output cap"):
        slot._validate_guard(bad_cap_b64)


def test_task_ready_official_guard_binds_messages_route_options_and_exact_key():
    import base64
    from packages.contracts.agent_execution_options import default_agent_execution_options
    from packages.contracts.continuation_request import (
        OFFICIAL_MODEL, OFFICIAL_PROFILE_ID, OFFICIAL_PROVIDER,
    )

    guard_b64, overlay = _task_ready_options_overlay(
        provider=OFFICIAL_PROVIDER, model=OFFICIAL_MODEL)
    validated = slot._validate_guard(guard_b64)
    assert validated[2]["config"] == {
        "apiKeyEnv": "DEEPSEEK_API_KEY",
        "baseURL": "http://172.31.7.9:41337",
        "retryPolicy": {"mode": "normal", "maxRetries": 0},
        "models": [{"id": OFFICIAL_MODEL}],
    }
    assert validated[3] == {"id": "llm-pi-ai", "disabled": True}
    assert validated[4] == {"id": "acp", "config": {
        "provider": OFFICIAL_PROVIDER, "model": OFFICIAL_MODEL}}
    profile = validated[5]["insert"][0]["config"]["executionProfile"]
    assert (profile["profile_id"], profile["provider"], profile["model"]) == (
        OFFICIAL_PROFILE_ID, OFFICIAL_PROVIDER, OFFICIAL_MODEL)

    task_ready_env = _task_ready_environment(_scope(), official=True)
    request, challenge = _signed_start(
        deadline_at_ms=None, guard_b64=guard_b64, env=task_ready_env)
    _scope_result, _env, deadline, _nonce, _guard, _binding = (
        slot._ProductRequestHandler._validate_start(request, challenge, SECRET))
    assert deadline is None

    for bad_overlay in (
        (lambda value: value[2]["config"].update({"apiKeyEnv": "OPENCODE_API_KEY"})),
        (lambda value: value[3].update({"disabled": False})),
        (lambda value: value[3].update({"disabled": 1})),
        (lambda value: value[4]["config"].update({"provider": "opencode-go-chat"})),
        (lambda value: value[2]["config"]["models"][0].update({"id": "deepseek-chat"})),
        (lambda value: value[2]["config"].update({"upstream": "https://api.deepseek.com"})),
    ):
        changed = json.loads(json.dumps(overlay))
        bad_overlay(changed)
        encoded = base64.b64encode(json.dumps(
            changed, sort_keys=True, separators=(",", ":")).encode()).decode()
        with pytest.raises(slot.ProductSlotError):
            slot._validate_guard(encoded)

    wrong_key = _task_ready_environment(_scope())
    wrong_request, wrong_challenge = _signed_start(
        deadline_at_ms=None, guard_b64=guard_b64, env=wrong_key)
    with pytest.raises(slot.ProductSlotError, match="credential does not match"):
        slot._ProductRequestHandler._validate_start(
            wrong_request, wrong_challenge, SECRET)
    both_keys = dict(task_ready_env, OPENCODE_API_KEY="unselected-key")
    both_request, both_challenge = _signed_start(
        deadline_at_ms=None, guard_b64=guard_b64, env=both_keys)
    with pytest.raises(slot.ProductSlotError, match="credential does not match"):
        slot._ProductRequestHandler._validate_start(
            both_request, both_challenge, SECRET)

    capped_options = {**default_agent_execution_options(), "max_output_tokens_per_call": 31}
    capped_b64, capped_overlay = _task_ready_options_overlay(
        capped_options, provider=OFFICIAL_PROVIDER, model=OFFICIAL_MODEL)
    assert slot._validate_guard(capped_b64)[2]["config"]["models"] == [
        {"id": OFFICIAL_MODEL, "maxTokens": 31}]
    assert "maxTokens" not in capped_overlay[2]["config"]


def test_task_ready_start_honors_only_explicit_user_runtime(monkeypatch):
    from packages.contracts.agent_execution_options import default_agent_execution_options
    import base64
    from types import SimpleNamespace

    guard_b64, _ = _task_ready_options_overlay()
    task_ready_env = _task_ready_environment(_scope())
    request, challenge = _signed_start(
        deadline_at_ms=None, guard_b64=guard_b64, env=task_ready_env)
    _scope_result, _env, deadline, _nonce, _guard, _binding = (
        slot._ProductRequestHandler._validate_start(request, challenge, SECRET))
    assert deadline is None
    unexpected_deadline, unexpected_challenge = _signed_start(
        deadline_at_ms=int(time.time() * 1000) + 60_000,
        guard_b64=guard_b64, env=task_ready_env)
    with pytest.raises(slot.ProductSlotError, match="no user limit"):
        slot._ProductRequestHandler._validate_start(
            unexpected_deadline, unexpected_challenge, SECRET)

    options = default_agent_execution_options()
    options["max_runtime_seconds"] = 37
    finite_b64, _ = _task_ready_options_overlay(options)
    fixed_epoch = 1_700_000_000.0
    fixed_monotonic = 25_000.0
    requested_deadline = int(fixed_epoch * 1000) + 7200_000
    finite_request, finite_challenge = _signed_start(
        deadline_at_ms=requested_deadline, guard_b64=finite_b64, env=task_ready_env)
    fixed_clock = SimpleNamespace(
        time=lambda: fixed_epoch,
        monotonic=lambda: fixed_monotonic,
    )
    with monkeypatch.context() as clock_patch:
        clock_patch.setattr(slot, "time", fixed_clock)
        _scope_result, _env, finite_deadline, _nonce, _guard, _binding = (
            slot._ProductRequestHandler._validate_start(
                finite_request, finite_challenge, SECRET))
    assert finite_deadline is not None
    assert finite_deadline == fixed_monotonic + 37.0

    missing_deadline, missing_challenge = _signed_start(
        deadline_at_ms=None, guard_b64=finite_b64, env=task_ready_env)
    with pytest.raises(slot.ProductSlotError, match="deadline is missing"):
        slot._ProductRequestHandler._validate_start(
            missing_deadline, missing_challenge, SECRET)


def test_product_data_continuation_selector_is_exact_and_exclusive() -> None:
    scope = _scope()
    env = {**_environment(scope), "BYQ_RESEARCH_DATA_CONTINUATION_ID": "rdcontinuation_" + "a" * 32}
    assert slot.validate_product_environment(env, scope) == env
    for extra in (
        {"BYQ_RESEARCH_DATA_CONTINUATION_ID": "continuation_" + "a" * 32},
        {"BYQ_RESEARCH_DATA_CONTINUATION_ID": "rdcontinuation_" + "a" * 31},
        {"BYQ_CONTINUATION_RESERVATION_ID": "continuation_" + "b" * 32},
    ):
        with pytest.raises(slot.ProductSlotContractError):
            slot.validate_product_environment({**env, **extra}, scope)
