"""Focused, keyless construction of the ADR-0097 judgment runner START."""

from __future__ import annotations

import base64
import json
import secrets
import threading
import time
from types import SimpleNamespace
from pathlib import Path

import pytest

import app.research_judgment_acp_turn as turn

from app.research_judgment import ResearchJudgmentError
from app.research_judgment_acp_identity_key import derive_judgment_root_signing_key
from app.research_judgment_acp_provider_profile import AcpJudgmentProviderProfile
from app.research_judgment_acp_runner_client import (
    _validate_environment,
    scope_digest,
)
from app.research_judgment_acp_turn import (
    DEFAULT_JUDGMENT_SESSION_ROOT,
    build_judgment_root_prompt,
    build_judgment_runner_start,
    judgment_expected_cwd,
    judgment_proxy_token_env,
    judgment_runner_environment,
    judgment_runner_overlay_b64,
    judgment_runner_scope,
)
from app.research_judgment_boundary import derive_call_identity

TASK = "task_" + "a" * 32
ATTEMPT = "1:strategy_draft:1"
CALL = derive_call_identity(TASK, ATTEMPT)
MASTER = "m" * 48
SESSION_ID = "byqjdg-" + "1" * 32
ACTOR = "byq-product-agent-" + SESSION_ID
PROXY_TOKEN = "byq-acp-proxy-" + secrets.token_urlsafe(32)
PROXY_BASE = "http://127.0.0.1:43117/anthropic"

BEGIN = {
    "schema_version": "byq-research-judgment-acp-root-receipt.v1",
    "status": "admitted", "task_id": TASK, "call_identity": CALL,
    "attempt_binding": ATTEMPT,
    "stage_input": {"allowed_tools": ["byq_agent_context", "byq_research_get"]},
    "root": {
        "root_run_id": "b" * 32, "runtime_boot_id": "c" * 32,
        "authority_epoch": 7, "dsh_run_id": "byqjudg-" + "2" * 32,
        "owner_principal": "user_synthetic", "workspace_id": "workspace_synthetic",
        "actor_principal": ACTOR, "session_id": SESSION_ID, "trace_id": "trace_synthetic",
    },
}


def _profile(*, limits=None):
    public = {"provider_route": "deepseek-official", "model": "deepseek-v4-flash",
              "limits": limits or {"deadline_at_ms": 4_000_000_000_000,
                                   "max_output_tokens": 8192}}
    return AcpJudgmentProviderProfile(
        json.dumps(public, sort_keys=True).encode(), "upstream-secret")


def test_root_prompt_names_only_the_stage_allowed_tools():
    begin = {**BEGIN, "stage_input": {
        "allowed_tools": ["byq_agent_context", "byq_research_get"]}}
    prompt = build_judgment_root_prompt(begin)
    assert "byq_agent_context" not in prompt and "`byq_research_get`" in prompt
    assert begin["stage_input"]["allowed_tools"] == ["byq_agent_context", "byq_research_get"]
    assert "Do not create any subagent" in prompt
    assert '"durable_evidence": {"kind": "none"}' in prompt
    with pytest.raises(ResearchJudgmentError, match="allowed tools"):
        build_judgment_root_prompt({k: v for k, v in BEGIN.items() if k != "stage_input"})


@pytest.mark.parametrize("tools", [[], ["byq_agent_context"], [None], ["byq_research_get"] * 2])
def test_judgment_rejects_empty_or_invalid_runtime_tool_scope(tools):
    with pytest.raises(ResearchJudgmentError, match="allowed tools"):
        build_judgment_root_prompt({**BEGIN, "stage_input": {"allowed_tools": tools}})


def test_scope_is_exactly_the_six_runner_fields_and_digests():
    scope = judgment_runner_scope(BEGIN)
    assert set(scope) == {"task_id", "call_identity", "attempt_binding",
                          "root_run_id", "runtime_boot_id", "authority_epoch"}
    assert scope["root_run_id"] == BEGIN["root"]["root_run_id"]
    assert len(scope_digest(scope)) == 64


def test_environment_is_allowlisted_and_identity_matches_scope():
    env = judgment_runner_environment(
        BEGIN, mcp_url="http://mcp:8000", mcp_product_url="http://mcp-product:8000",
        signing_master=MASTER)
    assert env["BYQ_MCP_ACP_IDENTITY_MODE"] == "research-judgment-root-v1"
    assert env["BYQ_MCP_ACP_JUDGMENT_TASK_ID"] == TASK
    assert env["BYQ_MCP_ACP_JUDGMENT_CALL_IDENTITY"] == CALL
    assert env["BYQ_ROOT_RUN_ID"] == BEGIN["root"]["root_run_id"]
    assert env["BYQ_RUNTIME_BOOT_ID"] == BEGIN["root"]["runtime_boot_id"]
    assert env["BYQ_ACTOR_PRINCIPAL"] == ACTOR
    expected_key = derive_judgment_root_signing_key(MASTER, {
        **judgment_runner_scope(BEGIN),
        "owner_principal": BEGIN["root"]["owner_principal"],
        "workspace_id": BEGIN["root"]["workspace_id"],
        "session_id": SESSION_ID, "trace_id": "trace_synthetic",
        "dsh_run_id": BEGIN["root"]["dsh_run_id"],
    })
    assert env["BYQ_MCP_ACP_JUDGMENT_SIGNING_KEY"] == expected_key
    # The runner client accepts exactly this environment for the same scope/token.
    _validate_environment(env, judgment_runner_scope(BEGIN), "DEEPSEEK_API_KEY",
                          PROXY_TOKEN)


def test_environment_rejects_a_non_admitted_or_deranged_root():
    with pytest.raises(ResearchJudgmentError, match="admitted"):
        judgment_runner_environment({**BEGIN, "status": "agent_bound"},
                                    mcp_url="http://mcp", mcp_product_url="http://p",
                                    signing_master=MASTER)
    with pytest.raises(ResearchJudgmentError, match="differs from its attempt"):
        judgment_runner_environment(
            {**BEGIN, "call_identity": "byq-judgment-" + "0" * 32},
            mcp_url="http://mcp", mcp_product_url="http://p", signing_master=MASTER)


def test_proxy_token_env_is_single_provider_credential():
    assert judgment_proxy_token_env("deepseek-official") == "DEEPSEEK_API_KEY"
    assert judgment_proxy_token_env("opencode-go-chat") == "OPENCODE_API_KEY"
    assert judgment_proxy_token_env("opencode-zen-messages") == "OPENCODE_API_KEY"
    with pytest.raises(ResearchJudgmentError, match="unknown"):
        judgment_proxy_token_env("openai-direct")


def test_entry_provider_resolution_selects_the_selected_route_credential():
    from app.research_judgment_entry import judgment_provider_resolution

    assert judgment_provider_resolution({
        "BYQ_DSH_PROVIDER": "opencode-go-chat", "BYQ_DSH_MODEL": "deepseek-v4.1-flash",
        "OPENCODE_API_KEY": "open-k",
    }) == ("opencode-go-chat", "deepseek-v4.1-flash", "open-k")
    assert judgment_provider_resolution({
        "BYQ_DSH_PROVIDER": "deepseek-official", "DEEPSEEK_API_KEY": "ds-k",
    })[2] == "ds-k"
    # The selected OpenCode route must never accept the DeepSeek credential.
    with pytest.raises(ValueError, match="credential"):
        judgment_provider_resolution({
            "BYQ_DSH_PROVIDER": "opencode-go-chat", "DEEPSEEK_API_KEY": "ds-k",
        })


def test_overlay_is_the_single_selected_route_bound_to_the_proxy():
    encoded = judgment_runner_overlay_b64(
        _profile(), proxy_base_url=PROXY_BASE,
        provider_session_id="11111111-2222-4333-8444-555555555555")
    overlay = json.loads(base64.b64decode(encoded))
    assert isinstance(overlay, list) and overlay
    deepseek = next(item for item in overlay if item["id"] == "llm-deepseek")
    assert deepseek["config"]["baseURL"] == PROXY_BASE
    assert deepseek["config"]["retryPolicy"] == {"mode": "normal", "maxRetries": 0}
    assert deepseek["config"]["apiKeyEnv"] == "DEEPSEEK_API_KEY"
    assert {"id": "llm-pi-ai", "disabled": True} in overlay


def test_live_overlay_binds_tool_guard_to_frozen_settings():
    public = {"schema_version": "byq-acp-judgment-provider-profile.v2",
              "provider_route": "deepseek-official", "model": "deepseek-v4-flash",
              "limits": {"deadline_at_ms": None, "max_output_tokens": None},
              "root_run_id": "b" * 32, "call_identity": CALL,
              "execution_settings": {"revision": 5, "options": {"max_tool_calls": 2}}}
    profile = AcpJudgmentProviderProfile(json.dumps(public).encode(), "upstream-secret")
    start = build_judgment_runner_start(
        BEGIN, profile, mcp_url="http://mcp:8000",
        mcp_product_url="http://mcp-product:8000", signing_master=MASTER,
        proxy_base_url=PROXY_BASE, proxy_token=PROXY_TOKEN)
    overlay = json.loads(base64.b64decode(start.overlay_b64))
    guard = overlay[-1]["insert"][0]["config"]
    assert guard["journal_path"] == start.expected_cwd + "/judgment-tool-guard.jsonl"
    assert guard["max_tool_calls"] == 2 and guard["options_revision"] == 5
    assert guard["allowed_tools"] == ["byq_research_get"]
    assert BEGIN["stage_input"]["allowed_tools"] == ["byq_agent_context", "byq_research_get"]
    with pytest.raises(ResearchJudgmentError, match="allowed tools"):
        judgment_runner_overlay_b64(profile, proxy_base_url=PROXY_BASE,
            provider_session_id="11111111-2222-4333-8444-555555555555",
            guard_path=start.expected_cwd + "/judgment-tool-guard.jsonl",
            allowed_tools=["byq_agent_context"])
    digest = guard.pop("profile_sha256")
    import hashlib
    assert digest == hashlib.sha256(json.dumps(
        guard, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_settings_get_requires_exact_authority_scope(monkeypatch):
    root = BEGIN["root"]
    headers = {"authorization": "Bearer synthetic-authority",
               "x-byq-owner-principal": root["owner_principal"],
               "x-byq-workspace-id": root["workspace_id"],
               "x-byq-runtime-boot-id": root["runtime_boot_id"]}
    projection = {"schema_version": "agent-execution-options.v1", "scope": "user",
                  "owner_principal": root["owner_principal"], "revision": 4,
                  "options": {}, "updated_at": None}
    calls = []
    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return projection
    monkeypatch.setattr(turn.httpx, "get", lambda url, **kw: calls.append((url, kw)) or Response())
    result = turn._load_judgment_execution_settings("http://backend", headers, BEGIN, 8)
    assert result["revision"] == 4
    assert calls[0][0] == "http://backend/v1/users/agent-execution-options"
    assert calls[0][1]["headers"]["Authorization"] == headers["authorization"]
    assert calls[0][1]["follow_redirects"] is False
    with pytest.raises(ResearchJudgmentError):
        turn._load_judgment_execution_settings("http://backend",
            {**headers, "x-byq-workspace-id": "wrong"}, BEGIN, 8)
    assert len(calls) == 1


@pytest.mark.parametrize("timeout,cancel", [(None, True), (1, False)])
def test_silent_prompt_is_cancelled_by_owner_or_explicit_no_progress(timeout, cancel):
    cancelled = threading.Event()
    owner_cancel = threading.Event()
    class Transport:
        cwd = "/tmp"
        environment = {}
        _start = SimpleNamespace(no_progress_seconds=timeout)
        def begin_activity_tracking(self, native):
            self.last_activity_at = time.monotonic()
        def cancel_active_turn(self):
            cancelled.set()
    class Compatibility:
        def prepare_prompt(self, *args):
            return object()
        def run_prepared_prompt(self, *args):
            assert cancelled.wait(3), "silent ACP prompt was not cancelled"
            return "completed"
    transport = Transport()
    driver = turn.IsolatedJudgmentAcpDriver(
        runner_client=None, compatibility=Compatibility(), provider="deepseek-official",
        model="deepseek-flash")
    timer = threading.Timer(0.05, owner_cancel.set) if cancel else None
    if timer:
        timer.start()
    try:
        with pytest.raises(ResearchJudgmentError, match="cancelled|no-progress"):
            driver.prompt(transport, "native", "fixture",
                          cancel_event=owner_cancel if cancel else None)
    finally:
        if timer:
            timer.join()


def test_activity_tracking_ignores_foreign_and_nonprogress_updates(monkeypatch):
    from app.research_judgment_acp_transport import JudgmentRunnerProcess
    transport = JudgmentRunnerProcess((), Path("/tmp"), {}, runner_client=None, start=None)
    transport.begin_activity_tracking("native")
    previous = transport.last_activity_at
    transport._handle_notification("session/update", {"sessionId": "foreign", "update": {
        "sessionUpdate": "agent_thought_chunk"}})
    transport._handle_notification("session/update", {"sessionId": "native", "update": {
        "sessionUpdate": "available_commands_update"}})
    assert transport.last_activity_at == previous
    transport._handle_notification("session/update", {"sessionId": "native", "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "working"}}})
    assert transport.last_activity_at > previous


def test_open_start_failure_is_wrapped_with_the_proven_fence(monkeypatch):
    import types

    import app.research_judgment_acp_transport as transport_mod

    closed = {"n": 0}

    class FakeTransport:
        def __init__(self, *args, **kwargs):
            self._cleanup_exit = types.SimpleNamespace(
                cleanup="proven", code=0, signal=None, reason="cancelled")

        def start(self):
            raise RuntimeError("synthetic ACP initialize failure")

        def close(self):
            closed["n"] += 1

    monkeypatch.setattr(transport_mod, "JudgmentRunnerProcess", FakeTransport)
    driver = turn.IsolatedJudgmentAcpDriver(
        runner_client=None, compatibility=object(),
        provider="opencode-go-chat", model="deepseek-v4.1-flash")
    start = types.SimpleNamespace(expected_cwd="/tmp/judgment-root", environment={})
    with pytest.raises(turn.JudgmentRootOpenFailed) as excinfo:
        driver.open(start)
    assert excinfo.value.fence is not None
    assert closed["n"] == 1


def test_expected_cwd_is_the_scope_digest_leaf():
    scope = judgment_runner_scope(BEGIN)
    assert judgment_expected_cwd(scope) == \
        f"{DEFAULT_JUDGMENT_SESSION_ROOT}/{scope_digest(scope)}"


def test_build_start_assembles_all_inputs_and_rejects_bad_token():
    start = build_judgment_runner_start(
        BEGIN, _profile(), mcp_url="http://mcp:8000",
        mcp_product_url="http://mcp-product:8000", signing_master=MASTER,
        proxy_base_url=PROXY_BASE, proxy_token=PROXY_TOKEN)
    assert start.proxy_token_env == "DEEPSEEK_API_KEY"
    assert start.deadline_at_ms == 4_000_000_000_000
    assert start.expected_cwd == judgment_expected_cwd(start.scope)
    assert start.environment["BYQ_MCP_ACP_JUDGMENT_CALL_IDENTITY"] == CALL
    with pytest.raises(ResearchJudgmentError, match="local ACP provider token"):
        build_judgment_runner_start(
            BEGIN, _profile(), mcp_url="http://mcp", mcp_product_url="http://p",
            signing_master=MASTER, proxy_base_url=PROXY_BASE, proxy_token="not-a-token")


NATIVE = "00000000-0000-4000-8000-000000000001"
BINDING = {"schema_version": "byq-acp-agent-bind-receipt.v1", "status": "bound",
           "root_run_id": "b" * 32, "runtime_boot_id": "c" * 32,
           "native_agent_session_id": NATIVE, "native_parent_session_id": None,
           "origin": "root", "depth": 0, "agent_run_id": "agent_run_" + "e" * 32}
PROFILE_PUBLIC = {"provider_route": "deepseek-official", "model": "deepseek-v4-flash",
                  "limits": {"deadline_at_ms": 4_000_000_000_000}}


class _FakeJournal:
    def __init__(self, path):
        self.path = path
        self.calls = []
        self.phase = None
        self.binding = None
        self.begin = None
        self.turn_diagnostics = []

    def record_request_start(self, ms):
        self.calls.append("request_start")

    def record_begin(self, begin):
        self.calls.append("begin")
        self.phase = "begun"
        self.begin = begin

    def record_provider_profile(self, profile):
        self.calls.append("provider_profile")

    def record_binding(self, binding):
        self.calls.append("binding")
        self.phase = "bound"
        self.binding = binding

    def mark_prompt_may_dispatch(self):
        self.calls.append("mark")
        self.phase = "prompt_may_have_dispatched"

    def record_turn_outcome(self, *, finish, error, result_failure, dsh_stop_reason=None):
        # Recorded separately so the exact ordered ``calls`` assertion is unchanged.
        self.turn_diagnostics.append({"finish": finish, "error": error,
                                      "result_failure": result_failure,
                                      "dsh_stop_reason": dsh_stop_reason})
        return {"phase": self.phase, "turn_diagnostic": self.turn_diagnostics[-1]}

    def record_result_request(self, request):
        self.calls.append("result_request")
        self.phase = "result_prepared"

    def record_result_receipt(self, receipt):
        self.calls.append("result_receipt")

    def record_terminal_receipt(self, receipt):
        self.calls.append("terminal_receipt")
        self.phase = "terminal_closed"

    def snapshot(self):
        return {"phase": self.phase, "binding": self.binding, "begin": self.begin}


class _FakeProxy:
    base_url = PROXY_BASE
    local_credential = PROXY_TOKEN

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _FakeOutput:
    def __init__(self, result):
        self._result = result

    def result(self, finish_reason):
        if self._result is None:
            raise ResearchJudgmentError("no result")
        return self._result


class _FakeAcp:
    def __init__(self, *, finish="completed", result=None, fail_open=False,
                 fail_open_fence=None, fail_prompt=False, fail_close=False):
        self.finish = finish
        self._result = result
        self.fail_open = fail_open
        self.fail_open_fence = fail_open_fence
        self.fail_prompt = fail_prompt
        self.fail_close = fail_close
        self.closed = False

    def open(self, start):
        if self.fail_open_fence is not None:
            # A post-start failure (e.g. session/new) that still proved cleanup.
            raise turn.JudgmentRootOpenFailed(
                "synthetic post-start open failure", fence=self.fail_open_fence)
        if self.fail_open:
            raise RuntimeError("synthetic open failure")
        return NATIVE, "transport"

    def prompt(self, transport, native, prompt, *, cancel_event=None):
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("synthetic cancellation")
        if self.fail_prompt:
            raise RuntimeError("synthetic prompt failure")
        return self.finish, _FakeOutput(self._result)

    def close(self, transport):
        self.closed = True
        return None if self.fail_close else "sha256:" + "f" * 64


def _run(tmp_path, monkeypatch, *, acp, fail_register=False, journal=None,
         cancel_intent_receipt=None, captured=None, cancel_event=None):
    if journal is None:
        journal = _FakeJournal(tmp_path / "journal.json")
    journal.path.write_text("{}")
    monkeypatch.setattr(turn, "_load_judgment_execution_settings", lambda *a: {})
    monkeypatch.setattr(turn, "build_provider_profile", lambda *a, **k: _profile())
    monkeypatch.setattr(turn._control, "begin_root_once",
                        lambda **k: {**BEGIN, "created": True})
    if fail_register:
        def _boom(**k):
            raise RuntimeError("synthetic register failure")
        monkeypatch.setattr(turn._control, "register_root_agent_once", _boom)
    else:
        monkeypatch.setattr(turn._control, "register_root_agent_once", lambda **k: BINDING)
    monkeypatch.setattr(turn._control, "result_request",
                        lambda *a, **k: {"sentinel": "result-request"})
    monkeypatch.setattr(turn._control, "submit_result_once",
                        lambda **k: {"schema_version": "research-judgment-result-receipt.v1"})
    monkeypatch.setattr(turn._control, "close_result_root_once",
                        lambda **k: {"schema_version": "agent-run-lifecycle-receipt.v1"})
    if captured is not None:
        def _settlement_request(*a, **k):
            captured.append(k)
            return {"sentinel": "settlement-request"}
        monkeypatch.setattr(turn._control, "settlement_request", _settlement_request)
    else:
        monkeypatch.setattr(turn._control, "settlement_request",
                            lambda *a, **k: {"sentinel": "settlement-request"})
    monkeypatch.setattr(turn._control, "submit_settlement_once",
                        lambda **k: {"schema_version": "byq-research-judgment-acp-settlement-receipt.v1"})
    monkeypatch.setattr(turn._control, "close_settled_root_once",
                        lambda **k: {"schema_version": "agent-run-lifecycle-receipt.v1"})
    return turn.run_judgment_acp_root(
        task_id=TASK, call_identity=CALL, attempt=ATTEMPT, journal=journal,
        resolution={"source": "environment", "model": "deepseek-v4-flash", "api_key": "k"},
        backend_url="http://backend", trusted_headers={}, proxy_factory=lambda *_: _FakeProxy(),
        acp=acp, mcp_url="http://mcp", mcp_product_url="http://mp",
        signing_master=MASTER, now_ms=1_000, timeout=1.0,
        cancel_intent_receipt=cancel_intent_receipt, cancel_event=cancel_event), journal


def test_orchestrator_commits_completed_result_in_exact_order(tmp_path, monkeypatch):
    outcome, journal = _run(tmp_path, monkeypatch, acp=_FakeAcp(
        finish="completed", result={"proposal": None, "durable_evidence": {"kind": "none"}}))
    assert outcome["status"] == "completed"
    assert journal.calls == ["request_start", "begin", "provider_profile", "binding",
                             "mark", "result_request", "result_receipt", "terminal_receipt"]
    assert journal.phase == "terminal_closed"


def test_orchestrator_settles_never_dispatched_when_registration_fails(tmp_path, monkeypatch):
    journal = _FakeJournal(tmp_path / "journal.json")
    with pytest.raises(RuntimeError, match="register failure"):
        _run(tmp_path, monkeypatch, acp=_FakeAcp(), fail_register=True, journal=journal)
    # registration failed before the prompt fence; the journal never advanced to mark
    assert "mark" not in journal.calls
    assert journal.phase == "begun"


def test_orchestrator_settles_never_dispatched_with_proven_fence_after_open_failure(tmp_path, monkeypatch):
    # ADR-0098: a post-start open failure (e.g. session/new) must not mask the
    # original error; the root settles never_dispatched with the proven runner
    # fence instead of failing the no-dispatch evidence check.
    captured = []
    journal = _FakeJournal(tmp_path / "journal.json")
    fence = "sha256:" + "f" * 64
    with pytest.raises(turn.JudgmentRootOpenFailed):
        _run(tmp_path, monkeypatch, acp=_FakeAcp(fail_open_fence=fence),
             journal=journal, captured=captured)
    assert journal.phase == "begun"
    assert captured, "settlement evidence was not built"
    evidence = captured[-1]["durably_recorded_evidence"]
    assert evidence["prompt_dispatch"] == "not_dispatched"
    assert evidence["provider_attempt"] == "not_started"
    assert evidence["process_fence"] == "stopped"
    assert evidence["process_fence_sha256"] == fence


def test_orchestrator_settles_outcome_unknown_when_prompt_fails_after_mark(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="prompt failure"):
        _run(tmp_path, monkeypatch, acp=_FakeAcp(fail_prompt=True))


def test_orchestrator_settles_cancelled_after_dispatch_with_owner_receipt(tmp_path, monkeypatch):
    captured = []
    with pytest.raises(RuntimeError, match="prompt failure"):
        _run(tmp_path, monkeypatch, acp=_FakeAcp(fail_prompt=True),
             cancel_intent_receipt={"intent_id": "byqcancel-" + "a" * 32},
             captured=captured)
    assert captured and captured[0]["settlement_kind"] == "cancelled_after_dispatch"
    assert captured[0]["terminal_outcome"] == "cancelled"


def test_orchestrator_reads_the_owner_cancel_receipt_from_status(tmp_path, monkeypatch):
    captured = []
    receipt = {"schema_version": "byq-research-judgment-acp-cancel-intent-receipt.v1",
               "intent_id": "byqcancel-" + "a" * 32}
    monkeypatch.setattr(turn._control, "exact_status",
                        lambda **k: {"cancellation_intent_receipt": receipt})
    with pytest.raises(RuntimeError, match="prompt failure"):
        _run(tmp_path, monkeypatch, acp=_FakeAcp(fail_prompt=True), captured=captured)
    assert captured and captured[0]["settlement_kind"] == "cancelled_after_dispatch"


def test_orchestrator_refuses_cancel_without_a_proven_process_fence(tmp_path, monkeypatch):
    captured = []
    with pytest.raises(turn.AcpJudgmentOutcomeUnknown, match="proven process fence"):
        _run(tmp_path, monkeypatch, acp=_FakeAcp(fail_prompt=True, fail_close=True),
             cancel_intent_receipt={"intent_id": "byqcancel-" + "a" * 32},
             captured=captured)
    assert captured == []


def test_cancel_event_aborts_the_live_turn_and_settles_unknown(tmp_path, monkeypatch):
    event = threading.Event()
    event.set()
    captured = []
    with pytest.raises(RuntimeError, match="synthetic cancellation"):
        _run(tmp_path, monkeypatch, acp=_FakeAcp(), cancel_event=event, captured=captured)
    assert captured and captured[0]["settlement_kind"] == "outcome_unknown"


def _recovery_journal(tmp_path, phase, begin=None):
    journal = _FakeJournal(tmp_path / "journal.json")
    journal.path.write_text("{}")
    journal.phase = phase
    journal.begin = begin
    return journal


def test_recover_settles_outcome_unknown_without_replay(tmp_path, monkeypatch):
    journal = _recovery_journal(tmp_path, "prompt_may_have_dispatched", BEGIN)
    captured = []
    monkeypatch.setattr(turn._control, "exact_status", lambda **k: {})
    monkeypatch.setattr(turn._control, "settlement_request",
                        lambda *a, **k: captured.append(k) or {"sentinel": "settlement"})
    monkeypatch.setattr(turn._control, "submit_settlement_once", lambda **k: {"sentinel": "sub"})
    monkeypatch.setattr(turn._control, "close_settled_root_once", lambda **k: {"sentinel": "close"})
    out = turn.recover_judgment_acp_root(
        journal=journal, backend_url="http://backend", task_id=TASK, trusted_headers={})
    # Restart cannot prove the original process fence, so it settles durably and
    # leaves the root for reconciliation rather than claiming a terminal ACK.
    assert out["status"] == "settled_needs_attention"
    assert out["settlement_kind"] == "outcome_unknown" and out["terminal"] is None
    assert captured[0]["settlement_kind"] == "outcome_unknown"
    assert "mark" not in journal.calls  # never re-dispatches a prompt


def test_recover_is_a_noop_for_an_absent_journal(tmp_path):
    journal = _recovery_journal(tmp_path, None)
    journal.snapshot = lambda: None
    assert turn.recover_judgment_acp_root(
        journal=journal, backend_url="http://backend", task_id=TASK,
        trusted_headers={})["status"] == "none"


def test_recover_is_a_noop_for_an_unprepared_journal(tmp_path):
    journal = _recovery_journal(tmp_path, "prepared", BEGIN)
    assert turn.recover_judgment_acp_root(
        journal=journal, backend_url="http://backend", task_id=TASK,
        trusted_headers={})["status"] == "not_dispatched"


def test_recover_refuses_a_result_prepared_root(tmp_path):
    journal = _recovery_journal(tmp_path, "result_prepared", BEGIN)
    with pytest.raises(turn.AcpJudgmentOutcomeUnknown, match="exact Backend reconciliation"):
        turn.recover_judgment_acp_root(
            journal=journal, backend_url="http://backend", task_id=TASK, trusted_headers={})


def test_orchestrator_records_a_completed_valid_result_diagnostic(tmp_path, monkeypatch):
    outcome, journal = _run(tmp_path, monkeypatch, acp=_FakeAcp(
        finish="completed", result={"proposal": None, "durable_evidence": {"kind": "none"}}))
    assert outcome["status"] == "completed"
    assert journal.turn_diagnostics[-1] == {
        "finish": "completed", "error": None, "result_failure": "none",
        "dsh_stop_reason": None}


def test_orchestrator_records_a_completed_invalid_result_diagnostic(tmp_path, monkeypatch):
    # finish=completed but the result fails validation -> no commit, category recorded.
    outcome, journal = _run(tmp_path, monkeypatch,
                            acp=_FakeAcp(finish="completed", result=None))
    assert outcome["status"] == "settled"
    assert journal.turn_diagnostics[-1] == {
        "finish": "completed", "error": None, "result_failure": "validation_rejected",
        "dsh_stop_reason": None}


def test_orchestrator_records_a_cancelled_finish_diagnostic(tmp_path, monkeypatch):
    _, journal = _run(tmp_path, monkeypatch, acp=_FakeAcp(finish="cancelled", result=None))
    assert journal.turn_diagnostics[-1]["finish"] == "cancelled"
    assert journal.turn_diagnostics[-1]["result_failure"] == "unavailable"


def test_orchestrator_records_a_prompt_exception_diagnostic(tmp_path, monkeypatch):
    journal = _FakeJournal(tmp_path / "journal.json")
    with pytest.raises(RuntimeError, match="prompt failure"):
        _run(tmp_path, monkeypatch, acp=_FakeAcp(fail_prompt=True), journal=journal)
    diagnostic = journal.turn_diagnostics[-1]
    assert diagnostic["finish"] is None
    assert type(diagnostic["error"]).__name__ == "RuntimeError"
    assert diagnostic["result_failure"] == "unavailable"
    assert diagnostic["dsh_stop_reason"] is None


class _DiskFailureJournal(_FakeJournal):
    def record_turn_outcome(self, **kwargs):
        raise OSError("synthetic optional diagnostic disk failure")


def test_diagnostic_write_failure_does_not_block_the_result_commit(tmp_path, monkeypatch):
    journal = _DiskFailureJournal(tmp_path / "journal.json")
    outcome, _ = _run(
        tmp_path, monkeypatch, journal=journal,
        acp=_FakeAcp(finish="completed",
                     result={"proposal": None, "durable_evidence": {"kind": "none"}}))
    assert outcome["status"] == "completed"
    assert "result_receipt" in journal.calls and "terminal_receipt" in journal.calls


def test_diagnostic_write_failure_does_not_block_the_settlement(tmp_path, monkeypatch):
    journal = _DiskFailureJournal(tmp_path / "journal.json")
    captured = []
    with pytest.raises(RuntimeError, match="prompt failure"):
        _run(tmp_path, monkeypatch, journal=journal,
             acp=_FakeAcp(fail_prompt=True), captured=captured)
    assert captured and captured[-1]["settlement_kind"] == "outcome_unknown"


def test_settlement_usage_never_converts_partial_dispatch_to_a_known_total():
    row = dict(phase="completed", index=1, actual_input_tokens=12, actual_output_tokens=3,
               actual_cache_read_tokens=4, actual_cache_write_tokens=2)
    assert turn._settlement_usage([row, dict(row, index=2)]) == dict(
        status="known", input_tokens=36, output_tokens=6, total_tokens=42)
    for changed in (dict(index=1), dict(index=2, phase="may_have_dispatched"),
                    dict(index=2, actual_input_tokens="unknown"), dict(index=2, actual_output_tokens=False)):
        assert turn._settlement_usage([row, dict(row, **changed)]) == {"status": "unknown"}
