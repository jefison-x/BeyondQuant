from __future__ import annotations

import asyncio
from pathlib import Path
import hashlib
import threading
from types import SimpleNamespace
import pytest
from starlette.requests import Request

from fastapi.testclient import TestClient

from app import main
from app.trace_store import TraceStore


TOKEN = "phase7-product-token"
TEST_BOOT_ID = "a" * 32


@pytest.mark.parametrize("case", [
    "safe", "preconnect", "durable_after_release", "wrong_durable_message", "tool_ingress", "unknown_claim", "active",
    "wrong_event", "newer_turn", "missing_prompt_receipt", "wrong_prompt_root", "short_followup",
    "message_history_changed",
])
def test_product_retry_draft_requires_exact_settled_no_tool_prompt(monkeypatch, tmp_path, case):
    root_id = "a" * 32
    message_id = "message_" + "b" * 32
    content = "继续。" if case == "short_followup" else "请比较这两只股票。"
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "trace_store", store)
    body = {"conversation": {"status": "active", "runtime_session_id": "runtime_1", "trace_id": "trace_1",
                             "message_count": 2 if case == "message_history_changed" else 1},
            "messages": [{"message_id": message_id, "sequence": 1, "role": "user", "content": content}]}

    def catalog(method, path, *_args, **_kwargs):
        assert (method, path) == ("GET", "/v1/product/conversations/conversation_1")
        assert _kwargs["params"] == {"latest_message_only": "true"}
        return body

    def append(sequence, kind, payload):
        event = {"session_id": "runtime_1", "trace_id": "trace_1", "sequence": sequence,
                 "timestamp": "2026-11-23T00:00:00Z", "source": "runtime-adapter",
                 "kind": kind, "payload": payload}
        store.append(event)
        return event

    append(1, "session.started", {"run_id": root_id})
    durable = case in {"durable_after_release", "wrong_durable_message"}
    if durable:
        append(2, "session.prompt.accepted", {
            "run_id": root_id,
            "message_id": message_id if case == "durable_after_release" else "message_" + "e" * 32,
            "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
        })
    terminal_sequence = 3 if durable else 2
    failure = append(terminal_sequence, "session.failed", {
        "run_id": root_id, "retryable": False, "code": "model-initial-connection-failed" if case == "preconnect" else "model-service-unavailable",
    })
    if case == "newer_turn":
        append(terminal_sequence + 1, "session.started", {"run_id": "c" * 32})
    if durable:
        append(terminal_sequence + 1, "session.closed", {"reason": "released"})
    projected = main.project_lifecycle_event(failure, "runtime_1", "trace_1")
    row = {
        "root_run_id": root_id, "status": "failed",
        "authority_status": "active" if case == "active" else "closed",
        "terminal_sequence": terminal_sequence,
        "terminal_event_sha256": ("c" * 64 if case == "wrong_event"
                                  else main.lifecycle_receipt(projected)["event_sha256"]),
        "terminal_acp_ingress_sequence": int(case == "tool_ingress"),
        "terminal_unknown_claim_count": int(case == "unknown_claim"),
    }

    def read_prompt(session, key, exact_content):
        assert not durable
        assert (session, key, exact_content) == ("runtime_1", message_id, content)
        if case == "missing_prompt_receipt":
            return None
        return {"run_id": "d" * 32 if case == "wrong_prompt_root" else root_id}

    monkeypatch.setattr(main, "_catalog_request", catalog)
    monkeypatch.setattr(main, "_runtime_root_rows", lambda _session: [row])
    monkeypatch.setattr(main, "_adapter_prompt_receipt", read_prompt)
    client = TestClient(main.app)
    response = client.get("/v1/agent/sessions/conversation_1/retry-draft",
                          params={"terminal_sequence": terminal_sequence},
                          headers={"Authorization": f"Bearer {TOKEN}"})
    if case in {"safe", "preconnect", "durable_after_release"}:
        assert response.status_code == 200 and response.json() == {
            "terminal_sequence": terminal_sequence, "content": content}
        assert response.headers["Cache-Control"] == "private, no-store"
    else:
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "agent_retry_draft_unavailable"


def test_active_catalog_status_requires_a_current_live_adapter_binding(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "trace_store", TraceStore(tmp_path))
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "_adapter_containment", lambda _session_id: None)
    monkeypatch.setattr(main, "_runtime_authority_snapshot", lambda: {
        "ready": True, "boot_id": "b" * 32, "authority_epoch": 7,
    })
    monkeypatch.setattr(main, "_adapter_authority", lambda: {"boot_id": "b" * 32})
    monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda *_args, **_kwargs: {
        "schema_version": main.RUNTIME_AUTHORITY_CURRENT_SCHEMA,
        "boot_id": "b" * 32, "authority_epoch": 7, "status": "current",
    })
    conversation = {
        "conversation_id": "conversation_1", "runtime_session_id": "runtime_1",
        "trace_id": "trace_1", "title": "研究", "status": "active",
    }
    monkeypatch.setattr(main, "_catalog_request", lambda *_args, **_kwargs: {
        "conversation": conversation, "messages": [],
    })
    client = TestClient(main.app)

    def status():
        response = client.get("/v1/agent/sessions/conversation_1",
                              headers={"Authorization": f"Bearer {TOKEN}"})
        assert response.status_code == 200
        return response.json()

    # After Gateway restart there is no live binding to prove the old catalog
    # status; after Adapter boot rotation a retained old binding is stale.
    assert status()["conversation"]["status"] == "unknown"
    assert status()["containment"]["status"] == "unknown"
    session = main.ProductSession("conversation_1", "runtime_1", "trace_1",
                                  main.Principal(subject=main.PRODUCT_PRINCIPAL))
    session.boot_id = TEST_BOOT_ID
    main.product_sessions.add(session)
    assert status()["conversation"]["status"] == "interrupted"
    assert status()["containment"]["status"] == "interrupted"
    session.boot_id = "b" * 32
    assert status()["conversation"]["status"] == "active"
    monkeypatch.setattr(main, "_backend_runtime_authority_request",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("down")))
    assert status()["conversation"]["status"] == "unknown"
    monkeypatch.setattr(main, "_adapter_authority", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert status()["conversation"]["status"] == "unknown"


def test_hard_end_event_overrides_active_binding_but_normal_release_does_not(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "_adapter_containment", lambda _session_id: None)
    monkeypatch.setattr(main, "_runtime_authority_snapshot", lambda: {
        "ready": True, "boot_id": "b" * 32, "authority_epoch": 7,
    })
    monkeypatch.setattr(main, "_adapter_authority", lambda: {"boot_id": "b" * 32})
    monkeypatch.setattr(main, "_backend_runtime_authority_request", lambda *_a, **_k: {
        "schema_version": main.RUNTIME_AUTHORITY_CURRENT_SCHEMA,
        "boot_id": "b" * 32, "authority_epoch": 7, "status": "current",
    })
    conversation = {
        "conversation_id": "conversation_1", "runtime_session_id": "runtime_1",
        "trace_id": "trace_1", "title": "研究", "status": "active",
    }
    monkeypatch.setattr(main, "_catalog_request", lambda *_a, **_k: {
        "conversation": conversation, "messages": [],
    })
    client = TestClient(main.app)
    session = main.ProductSession("conversation_1", "runtime_1", "trace_1",
                                  main.Principal(subject=main.PRODUCT_PRINCIPAL))
    session.boot_id = "b" * 32
    main.product_sessions.add(session)

    def append(sequence, kind, payload):
        store.append({"session_id": "runtime_1", "trace_id": "trace_1", "sequence": sequence,
                      "timestamp": "2026-10-07T00:00:00Z", "source": "runtime-adapter",
                      "kind": kind, "payload": payload})

    def status():
        response = client.get("/v1/agent/sessions/conversation_1",
                              headers={"Authorization": f"Bearer {TOKEN}"})
        assert response.status_code == 200
        return response.json()["conversation"]["status"]

    assert status() == "active"
    # A normal result and a soft cancel do not end the conversation.
    append(1, "session.result", {})
    append(2, "session.cancelled", {"mode": "soft"})
    assert status() == "active"
    # Adapter idle release follows an acknowledged root but does not end the
    # durable BYQ conversation or its normal next-turn contract.
    append(3, "session.closed", {"reason": "released"})
    assert status() == "active"
    # Adapter shutdown after a fault is also not a user-visible conversation end.
    append(4, "session.closed", {"reason": "adapter-shutdown"})
    assert status() == "active"
    # A hard cancel still overrides the still-matching live binding.
    append(5, "session.cancelled", {"mode": "hard"})
    assert status() == "cancelled"
    replay = client.get("/v1/agent/sessions/conversation_1",
                        headers={"Authorization": f"Bearer {TOKEN}"})
    assert replay.status_code == 200
    assert replay.json()["conversation"]["status"] == "cancelled"
    assert replay.json()["events"][-1]["kind"] == "session.cancelled"
    monkeypatch.setattr(main, "_schedule_idle_release", lambda *_a, **_k: None)
    store.close("runtime_1")
    stream = client.get("/v1/workflows/conversation_1/events",
                        headers={"Authorization": f"Bearer {TOKEN}"})
    assert stream.status_code == 200
    assert "session.closed" not in stream.text
    assert stream.text.count("session.cancelled") == 2  # soft and exact-owned hard cancel


@pytest.mark.parametrize("conversation_status", ["active", "archived"])
def test_runtime_close_and_untrusted_terminal_events_are_hidden_from_history_and_live_stream(
    monkeypatch, tmp_path, conversation_status,
):
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "_recovery_authority", lambda *_a, **_k: {})
    monkeypatch.setattr(main, "_verified_public_runtime_boot", lambda: None)
    conversation = {
        "conversation_id": "conversation_1", "runtime_session_id": "runtime_1",
        "trace_id": "trace_1", "title": "研究", "status": conversation_status,
    }
    monkeypatch.setattr(main, "_catalog_request", lambda *_a, **_k: {
        "conversation": conversation, "messages": [],
    })
    store.append({"session_id": "runtime_1", "trace_id": "trace_1", "sequence": 1,
                  "timestamp": "2026-10-07T00:00:00Z", "source": "runtime-adapter",
                  "kind": "session.result", "payload": {"run_id": "a" * 32}})
    released = {"session_id": "runtime_1", "trace_id": "trace_1", "sequence": 2,
                "timestamp": "2026-10-07T00:00:01Z", "source": "runtime-adapter",
                "kind": "session.closed", "payload": {"reason": "released"}}
    store.append(released)
    store.append({**released, "sequence": 3, "payload": {"reason": "adapter-shutdown"}})
    store.append({**released, "sequence": 4, "trace_id": "another_trace"})
    store.append({**released, "sequence": 5, "source": "dsh"})
    store.append({"session_id": "runtime_1", "trace_id": "another_trace", "sequence": 6,
                  "timestamp": "2026-10-07T00:00:02Z", "source": "runtime-adapter",
                  "kind": "session.cancelled", "payload": {"mode": "hard"}})
    store.append({"session_id": "runtime_1", "trace_id": "trace_1", "sequence": 7,
                  "timestamp": "2026-10-07T00:00:03Z", "source": "dsh",
                  "kind": "session.cancelled", "payload": {"mode": "hard"}})

    client = TestClient(main.app)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    replay = client.get("/v1/agent/sessions/conversation_1", headers=headers)
    assert replay.status_code == 200
    replay_body = replay.json()
    assert replay_body["conversation"]["status"] == (
        "unknown" if conversation_status == "active" else "archived"
    )
    assert [event["kind"] for event in replay_body["events"]] == ["session.result"]
    assert replay_body["containment"]["status"] == "completed"

    session = main.ProductSession(
        "conversation_1", "runtime_1", "trace_1", main.Principal(subject=main.PRODUCT_PRINCIPAL),
    )
    monkeypatch.setattr(main, "_product_session", lambda *_a, **_k: session)
    monkeypatch.setattr(main, "_schedule_idle_release", lambda *_a, **_k: None)

    checked = threading.Event()

    def catalog(*args, **kwargs):
        # Synchronous catalog I/O must leave the SSE event loop responsive.
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        checked.set()
        return {"conversation": conversation}

    monkeypatch.setattr(main, "_catalog_request", catalog)
    store.close("runtime_1")
    stream = client.get("/v1/workflows/conversation_1/events", headers=headers)
    assert checked.is_set()
    assert stream.status_code == 200
    assert "session.result" in stream.text
    assert "session.closed" not in stream.text
    assert "session.cancelled" not in stream.text


def test_durable_conversation_close_keeps_runtime_close_events_terminal(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "_recovery_authority", lambda *_a, **_k: {})
    monkeypatch.setattr(main, "_verified_public_runtime_boot", lambda: None)
    conversation = {
        "conversation_id": "conversation_1", "runtime_session_id": "runtime_1",
        "trace_id": "trace_1", "title": "研究", "status": "closed",
    }
    monkeypatch.setattr(main, "_catalog_request", lambda *_a, **_k: {
        "conversation": conversation, "messages": [],
    })
    store.append({"session_id": "runtime_1", "trace_id": "trace_1", "sequence": 1,
                  "timestamp": "2026-10-07T00:00:00Z", "source": "runtime-adapter",
                  "kind": "session.closed", "payload": {"reason": "released"}})
    store.append({"session_id": "runtime_1", "trace_id": "trace_1", "sequence": 2,
                  "timestamp": "2026-10-07T00:00:01Z", "source": "runtime-adapter",
                  "kind": "session.closed", "payload": {"reason": "adapter-shutdown"}})
    store.append({"session_id": "runtime_1", "trace_id": "another_trace", "sequence": 3,
                  "timestamp": "2026-10-07T00:00:02Z", "source": "dsh",
                  "kind": "session.closed", "payload": {"reason": "released"}})

    response = TestClient(main.app).get(
        "/v1/agent/sessions/conversation_1", headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["conversation"]["status"] == "closed"
    assert [event["kind"] for event in body["events"]] == ["session.closed", "session.closed"]

    session = main.ProductSession(
        "conversation_1", "runtime_1", "trace_1", main.Principal(subject=main.PRODUCT_PRINCIPAL),
    )
    monkeypatch.setattr(main, "_product_session", lambda *_a, **_k: session)
    monkeypatch.setattr(main, "_schedule_idle_release", lambda *_a, **_k: None)
    store.close("runtime_1")
    stream = TestClient(main.app).get(
        "/v1/workflows/conversation_1/events", headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert stream.status_code == 200
    assert stream.text.count("session.closed") == 2


@pytest.mark.parametrize("close_reason", ["released", "adapter-shutdown"])
def test_runtime_close_does_not_bypass_old_root_ack_before_next_turn(monkeypatch, tmp_path, close_reason):
    principal = main.Principal(subject="alice")
    released_store = TraceStore(tmp_path)
    released_store.append({"session_id": "runtime_1", "trace_id": "trace_1", "sequence": 1,
                           "timestamp": "2026-10-07T00:00:00Z", "source": "runtime-adapter",
                           "kind": "session.result", "payload": {"run_id": "a" * 32}})
    released_store.append({"session_id": "runtime_1", "trace_id": "trace_1", "sequence": 2,
                           "timestamp": "2026-10-07T00:00:01Z", "source": "runtime-adapter",
                           "kind": "session.closed", "payload": {"reason": close_reason}})
    monkeypatch.setattr(main, "trace_store", released_store)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    restored = main.ProductSession("conversation_1", "runtime_1", "trace_1", principal,
                                   workspace_id="workspace_1", boot_id=TEST_BOOT_ID)
    restore_calls = []
    monkeypatch.setattr(main, "_trusted_request_identity", lambda _request: (principal, "workspace_1"))
    monkeypatch.setattr(main, "_restore_product_session",
                        lambda *args, **kwargs: restore_calls.append((args, kwargs)) or restored)
    monkeypatch.setattr(main, "_require_session_runtime_authority", lambda _session: TEST_BOOT_ID)
    monkeypatch.setattr(main, "_runtime_conversation_payload", lambda *_a, **_k: {"conversation_context": []})
    monkeypatch.setattr(main, "_catalog_request", lambda *_a, **_k: {
        "message": {"message_id": "message-stable-123"},
    })
    monkeypatch.setattr(main, "time", type("Clock", (), {"sleep": staticmethod(lambda _delay: None)})())

    attempts = []
    acknowledged = False

    def adapter_post(path, *, payload=None, **_kwargs):
        nonlocal acknowledged
        assert path == "/internal/runtime/sessions/runtime_1/prompt"
        attempts.append(payload)
        if not acknowledged:
            error = main.HTTPException(status_code=409, detail="runtime session is not available")
            error.adapter_conflict_detail = "previous turn domain cleanup is not yet acknowledged"
            acknowledged = True
            raise error
        return {"accepted": True, "run_id": "new-root-run"}

    monkeypatch.setattr(main, "_adapter_post", adapter_post)
    result = main.submit_product_turn(
        "conversation_1", main.ProductPromptRequest(content="next question"), Request({"type": "http"}),
    )

    assert len(restore_calls) == 1
    assert result["accepted"] is True
    assert [attempt["idempotency_key"] for attempt in attempts] == [
        "message-stable-123", "message-stable-123",
    ]


def test_hard_terminal_helper_rejects_untrusted_and_missing_identity():
    # A raw model event, a non-dict payload and a missing trace identity are not evidence.
    events = [
        {"session_id": "runtime_1", "trace_id": "trace_1", "sequence": 1, "source": "model",
         "kind": "session.closed", "payload": {}},
        {"session_id": "runtime_1", "trace_id": "trace_1", "sequence": 2, "source": "runtime-adapter",
         "kind": "session.cancelled", "payload": "hard"},
        {"session_id": "runtime_1", "sequence": 3, "source": "runtime-adapter",
         "kind": "session.closed", "payload": {}},
    ]
    assert main._conversation_hard_terminal(events, "runtime_1", "trace_1") is None
    # A missing trace identity is not evidence even with a trusted source.
    assert main._conversation_hard_terminal(events, "runtime_1", "") is None
    # Exact identity + trusted source + a hard cancel is a terminal.
    assert main._conversation_hard_terminal(
        [{"session_id": "runtime_1", "trace_id": "trace_1", "sequence": 1,
          "source": "runtime-adapter", "kind": "session.cancelled", "payload": {"mode": "hard"}}],
        "runtime_1", "trace_1") == "cancelled"
    assert main._conversation_hard_terminal(
        [{"session_id": "runtime_1", "trace_id": "trace_1", "sequence": 1,
          "source": "runtime-adapter", "kind": "session.closed", "payload": {"reason": "released"}}],
        "runtime_1", "trace_1") is None
    assert main._conversation_hard_terminal(
        [{"session_id": "runtime_1", "trace_id": "trace_1", "sequence": 1,
          "source": "runtime-adapter", "kind": "session.closed", "payload": {"reason": "adapter-shutdown"}}],
        "runtime_1", "trace_1") is None
    assert main._conversation_hard_terminal(
        [{"session_id": "runtime_1", "trace_id": "trace_1", "sequence": 1,
          "source": "runtime-adapter", "kind": "session.closed", "payload": {"reason": "adapter-shutdown"}}],
        "runtime_1", "trace_1", "closed") == "closed"


def authorize_runtime_session(monkeypatch, session):
    session.boot_id = TEST_BOOT_ID
    monkeypatch.setattr(main, "_runtime_authority_snapshot", lambda: {
        "ready": True, "boot_id": TEST_BOOT_ID,
    })


@pytest.mark.parametrize("terminal_kind", ["session.failed", "session.cancelled"])
def test_ambiguous_continue_after_failed_or_cancelled_turn_requires_explicit_instruction(
    monkeypatch, tmp_path, terminal_kind,
):
    monkeypatch.setattr(main, "_attested_runtime_events", lambda events, _session: events)
    session = main.ProductSession("conversation", "runtime", "trace", main.Principal(subject="alice"))
    authorize_runtime_session(monkeypatch, session)
    monkeypatch.setattr(main, "_product_session", lambda *_: session)
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    terminal_payload = {"run_id": "a" * 32}
    if terminal_kind == "session.failed":
        terminal_payload["code"] = "runtime-subagent-timeout"
    for sequence, kind, payload in [(1, "session.started", {"run_id": "a" * 32}),
                                    (2, terminal_kind, terminal_payload)]:
        store.append({"session_id": "runtime", "trace_id": "trace", "sequence": sequence,
            "timestamp": "2026-09-08T01:01:00Z", "source": "runtime-adapter", "kind": kind, "payload": payload})
    calls = []
    def catalog(method, *args, **kwargs):
        calls.append(method)
        return {"messages": [{"sequence": 1, "role": "user",
            "content": "沪深300近三年每周调仓，先研究凯利仓位",
            "created_at": "2026-09-08T01:00:00Z"}]}
    monkeypatch.setattr(main, "_catalog_request", catalog)
    monkeypatch.setattr(main, "_adapter_post", lambda *args, **kwargs: pytest.fail("ambiguous continuation was dispatched"))
    with pytest.raises(main.ProductError) as raised:
        main.submit_product_turn("conversation", main.ProductPromptRequest(content="继续"), Request({"type": "http"}))
    assert raised.value.status_code == 409
    assert raised.value.code == "agent_instruction_required"
    assert "明确重述" in raised.value.message
    assert calls == ["GET"]


def test_explicit_instruction_after_failure_uses_completed_public_transcript_only(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_attested_runtime_events", lambda events, _session: events)
    session = main.ProductSession("conversation", "runtime", "trace", main.Principal(subject="alice"))
    authorize_runtime_session(monkeypatch, session)
    monkeypatch.setattr(main, "_product_session", lambda *_: session)
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    trace = [
        (1, "session.started", {"run_id": "completed-run"}, "2026-09-08T00:00:01Z"),
        (2, "agent.output.delta", {"schema_version": "workflow-answer.v1", "channel": "answer",
            "delta": "第一轮回答", "truncated": False}, "2026-09-08T00:00:02Z"),
        (3, "session.result", {"run_id": "completed-run"}, "2026-09-08T00:00:03Z"),
        (4, "session.started", {"run_id": "failed-run"}, "2026-09-08T01:00:01Z"),
        (5, "tool.completed", {"private_result": "不要暴露的工具输出"}, "2026-09-08T01:00:02Z"),
        (6, "agent.output.delta", {"schema_version": "workflow-answer.v1", "channel": "answer",
            "delta": "不应进入上下文的部分答案", "truncated": False}, "2026-09-08T01:00:03Z"),
        (7, "session.failed", {"run_id": "failed-run", "code": "runtime-subagent-timeout"},
            "2026-09-08T01:00:03Z"),
    ]
    for sequence, kind, payload, timestamp in trace:
        store.append({"session_id": "runtime", "trace_id": "trace", "sequence": sequence,
            "timestamp": timestamp, "source": "runtime-adapter", "kind": kind, "payload": payload})
    catalog_calls = []
    messages = [
        {"message_id": "user-1", "sequence": 1, "role": "user", "content": "第一轮问题",
         "created_at": "2026-09-08T00:00:00Z"},
        {"message_id": "assistant-1", "sequence": 2, "role": "assistant", "content": "第一轮回答",
         "workflow_sequence": 2, "created_at": "2026-09-08T00:00:04Z"},
        {"message_id": "user-failed", "sequence": 3, "role": "user", "content": "失败的旧需求",
         "created_at": "2026-09-08T01:00:00Z"},
        {"message_id": "assistant-partial", "sequence": 4, "role": "assistant",
         "content": "不应进入上下文的部分答案", "workflow_sequence": 6,
         "created_at": "2026-09-08T01:00:02Z"},
    ]

    def catalog(method, *args, **kwargs):
        catalog_calls.append(method)
        if method == "GET":
            return {"messages": messages}
        return {"message": {"message_id": "new-message"}}

    submitted = []
    def adapter(path, **kwargs):
        payload = kwargs["payload"]
        submitted.append(payload)
        return {"accepted": True, "run_id": "new-run"}

    monkeypatch.setattr(main, "_catalog_request", catalog)
    monkeypatch.setattr(main, "_adapter_post", adapter)
    main.submit_product_turn(
        "conversation",
        main.ProductPromptRequest(content="请研究上证50近两年月频动量策略"),
        Request({"type": "http"}),
    )

    assert catalog_calls == ["GET", "POST"]
    assert len(submitted) == 1
    payload = submitted[0]
    assert payload["content"] == "请研究上证50近两年月频动量策略"
    assert payload["conversation_context"] == [
        {"role": "user", "content": "第一轮问题"},
        {"role": "assistant", "content": "第一轮回答"},
    ]
    assert "conversation_recovery" not in payload
    assert "runtime-subagent-timeout" not in str(payload)
    assert "不要暴露的工具输出" not in str(payload)
    assert "失败的旧需求" not in str(payload)
    assert "部分答案" not in str(payload)


def test_new_root_waits_for_previous_public_answer_to_be_durable(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_attested_runtime_events", lambda events, _session: events)
    session = main.ProductSession("conversation", "runtime", "trace", main.Principal(subject="alice"))
    authorize_runtime_session(monkeypatch, session)
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    for sequence, kind, payload in [(1, "session.started", {"run_id": "a" * 32}),
        (2, "agent.output.delta", {"schema_version": "workflow-answer.v1", "channel": "answer", "delta": "凯利仓位研究方案", "truncated": False}),
        (3, "session.result", {"run_id": "a" * 32})]:
        store.append({"session_id": "runtime", "trace_id": "trace", "sequence": sequence,
            "timestamp": "2026-09-08T01:01:00Z", "source": "runtime-adapter", "kind": kind, "payload": payload})
    messages = [{"sequence": 1, "role": "user", "content": "研究凯利仓位",
                 "created_at": "2026-09-08T01:00:00Z"}]
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: {"messages": messages})
    with pytest.raises(main.HTTPException) as raised:
        main._runtime_conversation_payload(session)
    assert raised.value.status_code == 503
    messages.append({"sequence": 2, "role": "assistant", "content": "凯利仓位研究方案",
                     "workflow_sequence": 2, "created_at": "2026-09-08T01:02:00Z"})
    transcript = main._runtime_conversation_payload(session)
    assert transcript == {"conversation_context": [
        {"role": "user", "content": "研究凯利仓位"},
        {"role": "assistant", "content": "凯利仓位研究方案"},
    ]}
    assert "conversation_recovery" not in transcript


def test_public_terminal_requires_matching_backend_business_root(monkeypatch):
    session = main.ProductSession("conversation", "runtime", "trace", main.Principal(subject="alice"))
    terminal = {"session_id": "runtime", "trace_id": "trace", "source": "runtime-adapter",
                "sequence": 3, "kind": "session.result", "payload": {"run_id": "a" * 32}}
    lifecycle = main.project_lifecycle_event(terminal, "runtime", "trace")
    receipt = main.lifecycle_receipt(lifecycle)
    row = {"root_run_id": "a" * 32, "status": "completed", "authority_status": "closed",
           "terminal_sequence": 3, "terminal_event_sha256": receipt["event_sha256"]}
    calls = []
    def backend(method, path, payload=None, scope=None):
        calls.append((method, path, scope))
        return {"schema_version": "byq-business-root-status.v1", "roots": [row]}
    monkeypatch.setattr(main, "_backend_runtime_authority_request", backend)
    assert main._attested_runtime_events([terminal], session) == [terminal]
    assert calls == [("GET", "/internal/runtime-authority/sessions/runtime/roots", session)]
    row["status"] = "failed"
    with pytest.raises(main.HTTPException) as raised:
        main._attested_runtime_events([terminal], session)
    assert raised.value.status_code == 503
    row["status"] = "completed"
    row["authority_status"] = "active"
    with pytest.raises(main.HTTPException) as raised:
        main._attested_runtime_events([terminal], session)
    assert raised.value.status_code == 503
    row["authority_status"] = "closed"
    row["terminal_event_sha256"] = "0" * 64
    with pytest.raises(main.HTTPException) as raised:
        main._attested_runtime_events([terminal], session)
    assert raised.value.status_code == 503


@pytest.mark.parametrize("mutation", [None, {"session_id": "other-session"},
    {"idempotency_key": "other-message"}, {"content_sha256": "0" * 64},
    {"accepted": True}, {"accepted": 0}, {"extra": "untrusted"}, {"code": "some-server-error"}])
def test_only_exact_pre_admission_rejection_is_known_not_accepted(monkeypatch, mutation):
    import hashlib
    import httpx

    session = SimpleNamespace(conversation_id="conversation-1", session_id="runtime-1", trace_id="trace-1",
                              principal=None, workspace_id="workspace-1")
    authorize_runtime_session(monkeypatch, session)
    monkeypatch.setattr(main, "_product_session", lambda *_: session)
    monkeypatch.setattr(main, "_catalog_request", lambda *_, **__: {"messages": [], "message": {"message_id": "message_original"}})
    detail = {"schema_version": "prompt-rejection.v1", "code": "model_credentials_unavailable",
              "accepted": False, "session_id": "runtime-1", "idempotency_key": "message_original",
              "content_sha256": hashlib.sha256(b"synthetic original").hexdigest()}
    detail.update(mutation or {})
    monkeypatch.setattr(main.httpx, "post", lambda url, **_: httpx.Response(
        503, json={"detail": detail}, request=httpx.Request("POST", url)))
    reads = []
    monkeypatch.setattr(main, "_adapter_prompt_receipt", lambda *args: reads.append(args))
    if mutation is None:
        with pytest.raises(main.HTTPException) as raised:
            main.submit_product_turn("conversation-1", main.ProductPromptRequest(content="synthetic original"), Request({"type": "http"}))
        assert raised.value.status_code == 503
        # Same Adapter error after the catalog write: never promise the
        # browser that the user's message was not saved.
        assert isinstance(raised.value, main.PromptAdmissionRejected)
        assert raised.value.detail == "product model is unavailable"
        assert reads == []
    else:
        with pytest.raises(main.ProductError) as raised:
            main.submit_product_turn("conversation-1", main.ProductPromptRequest(content="synthetic original"), Request({"type": "http"}))
        assert raised.value.code == "prompt_outcome_unknown"
        assert len(reads) == 1


@pytest.mark.parametrize("receipt", [{}, {"accepted": False, "run_id": "run-1"},
                                     {"accepted": True}, {"accepted": True, "run_id": " "}])
def test_normal_turn_never_claims_acceptance_from_an_invalid_receipt(monkeypatch, receipt) -> None:
    session = SimpleNamespace(conversation_id="conversation-1", session_id="runtime-1", trace_id="trace-1",
                              principal=None, workspace_id="workspace-1")
    authorize_runtime_session(monkeypatch, session)
    monkeypatch.setattr(main, "_product_session", lambda *_: session)
    monkeypatch.setattr(main, "_catalog_request", lambda *_, **__: {"messages": [], "message": {"message_id": "message_original"}})
    calls = []
    monkeypatch.setattr(main, "_adapter_post", lambda *args, **kwargs: calls.append((args, kwargs)) or receipt)
    monkeypatch.setattr(main, "_adapter_prompt_receipt", lambda *_: None)
    with pytest.raises(main.ProductError) as raised:
        main.submit_product_turn("conversation-1", main.ProductPromptRequest(content="synthetic original"), Request({"type": "http"}))
    assert raised.value.status_code == 502
    assert raised.value.code == "prompt_outcome_unknown"
    assert len(calls) == 1


def test_normal_turn_reconciles_original_receipt_without_repeating_prompt(monkeypatch) -> None:
    session = SimpleNamespace(conversation_id="conversation-1", session_id="runtime-1", trace_id="trace-1",
                              principal=None, workspace_id="workspace-1")
    authorize_runtime_session(monkeypatch, session)
    monkeypatch.setattr(main, "_product_session", lambda *_: session)
    monkeypatch.setattr(main, "_catalog_request", lambda *_, **__: {"messages": [], "message": {"message_id": "message_original"}})
    writes = []
    def lost_ack(*args, **kwargs):
        writes.append((args, kwargs))
        raise main.HTTPException(status_code=504, detail="synthetic lost ack")
    def reconcile(session_id, key, content):
        assert (session_id, key, content) == ("runtime-1", "message_original", "synthetic original")
        return {"schema_version": "prompt-receipt.v1", "state": "accepted", "run_id": "run-original"}
    monkeypatch.setattr(main, "_adapter_post", lost_ack)
    monkeypatch.setattr(main, "_adapter_prompt_receipt", reconcile)
    result = main.submit_product_turn("conversation-1", main.ProductPromptRequest(content="synthetic original"), Request({"type": "http"}))
    assert result["accepted"] is True
    assert result["run_id"] == "run-original"
    assert len(writes) == 1


def test_turn_requires_a_durable_message_identity_before_runtime_submission(monkeypatch) -> None:
    session = SimpleNamespace(conversation_id="conversation-1", session_id="runtime-1", trace_id="trace-1",
                              principal=None, workspace_id="workspace-1")
    authorize_runtime_session(monkeypatch, session)
    monkeypatch.setattr(main, "_product_session", lambda *_: session)
    monkeypatch.setattr(main, "_catalog_request", lambda *_, **__: {"messages": [], "message": {"sequence": 1}})
    writes = []
    monkeypatch.setattr(main, "_adapter_post", lambda *args, **kwargs: writes.append(args) or {"accepted": True, "run_id": "run-1"})
    with pytest.raises(main.ProductError) as raised:
        main.submit_product_turn("conversation-1", main.ProductPromptRequest(content="synthetic original"), Request({"type": "http"}))
    assert raised.value.code == "prompt_outcome_unknown"
    assert writes == []


@pytest.mark.parametrize("persisted_count", [1, 2, 3])
def test_collector_reconnect_preserves_history_and_accepts_only_its_session(monkeypatch, tmp_path, persisted_count):
    import json
    from contextlib import contextmanager

    store = TraceStore(tmp_path)
    first = {"trace_id": "trace-reconnect", "session_id": "session-reconnect", "sequence": 1,
             "timestamp": "2026-09-07T00:00:00+00:00", "kind": "session.ready",
             "source": "runtime-adapter", "payload": {"status": "ready"}}
    second = {**first, "sequence": 2, "kind": "session.started", "payload": {"run_id": "a" * 32}}
    third = {**second, "sequence": 3, "kind": "session.result"}
    session = main.ProductSession("conversation-reconnect", "session-reconnect", "trace-reconnect",
                                  main.Principal(subject="owner-reconnect"), "workspace-reconnect",
                                  boot_id=TEST_BOOT_ID)
    store.append(first)
    if persisted_count >= 2:
        store.append(second)
    if persisted_count == 3:
        store.append(third)

    def stream_lines():
        yield "data: " + json.dumps(first)
        yield "data: " + json.dumps(second)
        yield "data: " + json.dumps({**third, "session_id": "another-session"})
        yield "data: " + json.dumps(third)
        session.released = True

    @contextmanager
    def stream(*args, **kwargs):
        yield SimpleNamespace(status_code=200, iter_lines=stream_lines)

    monkeypatch.setattr(main, "trace_store", store)
    monkeypatch.setattr(main.httpx, "stream", stream)
    monkeypatch.setattr(main, "_adapter_authority", lambda: {"boot_id": TEST_BOOT_ID})
    monkeypatch.setattr(main, "_persist_projected_answer", lambda *_: None)
    monkeypatch.setattr(main, "answer_delivery", SimpleNamespace(register=lambda *_: None))
    lifecycle = []
    monkeypatch.setattr(main, "_send_agent_lifecycle", lambda context, event, **kwargs: lifecycle.append(event))
    main._collect_trace(session)
    assert store.read("session-reconnect") == [first, second, third]
    assert store.read("another-session") == []
    assert lifecycle == [
        {"schema_version": "agent-run-lifecycle.v1", "root_run_id": "a" * 32,
         "sequence": 2, "outcome": "active"},
        {"schema_version": "agent-run-lifecycle.v1", "root_run_id": "a" * 32,
         "sequence": 3, "outcome": "completed"},
    ]


def test_collector_stops_when_exact_terminal_close_is_unconfirmed(monkeypatch, tmp_path):
    import json
    from contextlib import contextmanager

    event = {"trace_id": "trace-close", "session_id": "session-close", "sequence": 1,
             "timestamp": "2026-09-07T00:00:00+00:00", "kind": "session.result",
             "source": "runtime-adapter", "payload": {"run_id": "a" * 32}}
    store = TraceStore(tmp_path)
    later = {**event, "sequence": 2, "kind": "session.ready", "payload": {"status": "ready"}}

    @contextmanager
    def stream(*args, **kwargs):
        yield SimpleNamespace(status_code=200, iter_lines=lambda: iter([
            "data: " + json.dumps(event), "data: " + json.dumps(later)]))

    monkeypatch.setattr(main, "trace_store", store)
    monkeypatch.setattr(main.httpx, "stream", stream)
    monkeypatch.setattr(main, "_adapter_authority", lambda: {"boot_id": TEST_BOOT_ID})
    monkeypatch.setattr(main.time, "sleep", lambda _: None)
    monkeypatch.setattr(main, "answer_delivery", SimpleNamespace(register=lambda *_: None))
    session = main.ProductSession("conversation-close", "session-close", "trace-close",
                                  main.Principal(subject="owner-close"), "workspace-close",
                                  boot_id=TEST_BOOT_ID)
    def fail_and_release(*_, **__):
        session.released = True
        raise ValueError("unconfirmed")
    monkeypatch.setattr(main, "_send_agent_lifecycle", fail_and_release)
    main._collect_trace(session)
    assert store.read(session.session_id) == [event]


def test_product_api_requires_bearer_auth(monkeypatch) -> None:
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    response = TestClient(main.app).post("/v1/agent/sessions")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert TOKEN not in response.text


@pytest.mark.parametrize("catalog_failure", [False, True])
def test_collector_retries_durable_answers_without_runtime_history(monkeypatch, tmp_path, catalog_failure):
    from contextlib import contextmanager

    store = TraceStore(tmp_path)
    first = {"trace_id": "trace-reconnect", "session_id": "session-reconnect", "sequence": 1,
             "timestamp": "2026-09-07T00:00:00+00:00", "kind": "agent.output.delta",
             "source": "runtime-adapter", "payload": {
                 "schema_version": "workflow-answer.v1", "channel": "answer",
                 "delta": "original durable answer", "truncated": False}}
    store.append(first)
    store.append({**first, "sequence": 2, "trace_id": "foreign-trace"})
    store.append({**first, "sequence": 3})
    calls = []

    def catalog(method, path, principal, workspace, *, payload):
        assert (method, path, principal.subject, workspace) == (
            "POST", "/v1/product/conversations/conversation-reconnect/messages", "owner-1", "workspace-1")
        calls.append(payload)
        if catalog_failure:
            raise main.HTTPException(status_code=503)
        return {"message": {"workflow_sequence": payload["workflow_sequence"], "role": "assistant",
                            "content": payload["content"], "message_id": "synthetic-message", "sequence": 1}}

    @contextmanager
    def missing_runtime(*args, **kwargs):
        yield SimpleNamespace(status_code=404)

    monkeypatch.setattr(main, "trace_store", TraceStore(tmp_path))  # process restart
    monkeypatch.setattr(main, "_catalog_request", catalog)
    monkeypatch.setattr(main.httpx, "stream", missing_runtime)
    monkeypatch.setattr(main, "_adapter_authority", lambda: {"boot_id": TEST_BOOT_ID})
    from app.agent_lifecycle_delivery import LifecycleDelivery
    monkeypatch.setattr(main, "answer_delivery", LifecycleDelivery(tmp_path, main.trace_store, main._send_owned_answer, answers=True))
    session = main.ProductSession(
        conversation_id="conversation-reconnect", session_id="session-reconnect", trace_id="trace-reconnect",
        principal=main.Principal(subject="owner-1"), workspace_id="workspace-1", boot_id=TEST_BOOT_ID)
    main._collect_trace(session)
    assert calls == []  # Catalog I/O cannot delay or stop SSE collection.
    main.answer_delivery.run_once()
    assert [call["workflow_sequence"] for call in calls] == ([1] if catalog_failure else [1, 3])
    assert all(call["content"] == "original durable answer" for call in calls)
    assert store.read(session.session_id) == main.trace_store.read(session.session_id)


def test_product_turn_passes_only_prompt_semantics_to_runtime(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "trace_store", TraceStore(tmp_path))
    monkeypatch.setattr(main, "_start_trace_collector", lambda _session: None)
    messages: list[str] = []

    def fake_catalog(method, path, principal, workspace_id, *, payload=None, params=None):
        assert workspace_id == "workspace_bootstrap_unresolved"
        if method == "POST" and path == "/v1/product/conversations":
            return {"conversation": {"conversation_id": "conversation_1", "title": "新投研对话", "status": "active"}}
        if method == "GET" and path == "/v1/product/conversations/conversation_1":
            return {"messages": []}
        if path.endswith("/messages"):
            messages.append(str(payload["content"]))
            return {"message": {"sequence": 1, "message_id": "message_original"}}
        raise AssertionError((method, path, params))

    monkeypatch.setattr(main, "_catalog_request", fake_catalog)
    calls: list[tuple[str, dict[str, object] | None]] = []

    class FakeResponse:
        status_code = 201

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return ({"status": "ready", "boot_id": "a" * 32} if len(calls) == 1
                    else {"accepted": True, "run_id": "run-1"})

    def fake_post(url: str, *, json: dict[str, object] | None, timeout: float) -> FakeResponse:
        calls.append((url, json))
        return FakeResponse()

    monkeypatch.setattr(main.httpx, "post", fake_post)
    client = TestClient(main.app)
    headers = {"Authorization": f"Bearer {TOKEN}"}

    created = client.post("/v1/agent/sessions", headers=headers)
    assert created.status_code == 201
    session_id = created.json()["session_id"]
    response = client.post(
        f"/v1/agent/sessions/{session_id}/turns",
        headers=headers,
        json={"content": "summarize the health contract"},
    )

    assert response.status_code == 202
    assert calls[1][1] == {
        "content": "summarize the health contract",
        "require_model_key": True,
        "idempotency_key": "message_original",
        "conversation_context": [],
    }
    assert calls[0][1]["owner_principal"] == main.PRODUCT_PRINCIPAL
    assert messages == ["summarize the health contract"]
    assert TOKEN not in str(calls)

    # No stale confirmation or mutated text can create another provider call.
    def verified(session_id, _request, sequence, *, same_session):
        assert sequence == 15 and same_session.conversation_id == session_id
        return messages[0], 1

    monkeypatch.setattr(main, "_verified_retry_input", verified)
    turns = f"/v1/agent/sessions/{session_id}/turns"
    changed = client.post(turns, headers=headers, json={"content": "different", "retry_terminal_sequence": 15})
    assert changed.status_code == 409

    def raced(method, path, *args, **kwargs):
        if path.endswith("/messages"):
            assert kwargs["payload"] == {"content": messages[0], "expected_previous_sequence": 1}
            raise main.HTTPException(status_code=409, detail="stale")
        return fake_catalog(method, path, *args, **kwargs)

    monkeypatch.setattr(main, "_catalog_request", raced)
    stale = client.post(turns, headers=headers, json={"content": messages[0], "retry_terminal_sequence": 15})
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "agent_retry_draft_unavailable"
    assert len(messages) == 1 and len(calls) == 2


def test_failed_catalog_create_releases_ephemeral_runtime(monkeypatch) -> None:
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    calls: list[str] = []
    monkeypatch.setattr(
        main,
        "_adapter_post",
        lambda path, **_kwargs: calls.append(path) or {"status": "ready", "boot_id": "a" * 32},
    )
    monkeypatch.setattr(
        main,
        "_catalog_request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(main.HTTPException(status_code=503)),
    )

    response = TestClient(main.app).post(
        "/v1/agent/sessions", headers={"Authorization": f"Bearer {TOKEN}"},
    )

    assert response.status_code == 503
    assert calls[0] == "/internal/runtime/sessions"
    assert calls[1].endswith("/release")


def test_delete_product_session_releases_runtime_and_deletes_catalog_and_trace(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    session = main.ProductSession(
        conversation_id="conversation_1",
        session_id="runtime-private",
        trace_id="trace-1",
        principal=main.Principal(subject=main.PRODUCT_PRINCIPAL),
    )
    main.product_sessions.add(session)
    store.append({
        "trace_id": "trace-1", "session_id": "runtime-private", "sequence": 1,
        "timestamp": "2026-08-28T00:00:00+00:00", "kind": "session.ready",
        "source": "runtime-adapter", "payload": {"status": "ready"},
    })
    catalog_calls: list[tuple[str, str]] = []

    def fake_catalog(method, path, *_args, **_kwargs):
        catalog_calls.append((method, path))
        if method == "GET":
            return {"conversation": {
                "conversation_id": "conversation_1", "runtime_session_id": "runtime-private",
                "trace_id": "trace-1", "status": "archived",
            }}
        return {"conversation_id": "conversation_1", "deleted": True}

    adapter_calls: list[str] = []
    monkeypatch.setattr(main, "_catalog_request", fake_catalog)
    monkeypatch.setattr(
        main, "_adapter_post",
        lambda path, **_kwargs: adapter_calls.append(path) or {"status": "closed"},
    )

    response = TestClient(main.app).delete(
        "/v1/agent/sessions/conversation_1",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "deleted"
    assert adapter_calls == ["/internal/runtime/sessions/runtime-private/release"]
    assert catalog_calls == [
        ("GET", "/v1/product/conversations/conversation_1"),
        ("DELETE", "/v1/product/conversations/conversation_1"),
    ]
    assert main.product_sessions.find_owned(
        "conversation_1", main.Principal(subject=main.PRODUCT_PRINCIPAL)
    ) is None
    assert store.read("runtime-private") == []


def test_product_trace_stream_replays_ordered_byq_events(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    session = main.ProductSession(
        conversation_id="conversation_1",
        session_id="session-1",
        trace_id="trace-1",
        principal=main.Principal(subject=main.PRODUCT_PRINCIPAL),
    )
    session.boot_id = TEST_BOOT_ID
    main.product_sessions.add(session)
    monkeypatch.setattr(main, "_runtime_authority_snapshot", lambda: {
        "ready": True, "boot_id": TEST_BOOT_ID, "authority_epoch": 1,
    })
    store.append(
        {
            "trace_id": "trace-1",
            "session_id": "session-1",
            "sequence": 1,
            "timestamp": "2026-08-15T00:00:00+00:00",
            "kind": "session.ready",
            "source": "runtime-adapter",
            "payload": {"status": "ready"},
        }
    )
    store.close("session-1")

    response = TestClient(main.app).get(
        "/v1/workflows/conversation_1/events",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache, no-store"
    assert response.headers["x-accel-buffering"] == "no"
    assert "id: 1" in response.text
    assert '"kind":"session.ready"' in response.text
    assert ("session." + "event") not in response.text
    assert '"session_id":"conversation_1"' in response.text


def test_durable_replay_hides_runtime_session_and_is_owner_scoped(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    store.append({
        "trace_id": "trace-1", "session_id": "runtime-private", "sequence": 1,
        "timestamp": "2026-08-24T00:00:00+00:00", "kind": "agent.output.delta",
        "source": "runtime-adapter", "payload": {
            "schema_version": "workflow-answer.v1", "channel": "answer",
            "delta": "公开回答", "truncated": False,
        },
    })

    def fake_catalog(method, path, principal, workspace_id, *, payload=None, params=None):
        assert principal.subject == main.PRODUCT_PRINCIPAL
        assert workspace_id == "workspace_bootstrap_unresolved"
        return {
            "conversation": {
                "conversation_id": "conversation_1", "runtime_session_id": "runtime-private",
                "trace_id": "trace-1", "title": "研究", "status": "active",
            },
            "messages": [{"sequence": 1, "role": "user", "content": "问题"}],
        }

    monkeypatch.setattr(main, "_catalog_request", fake_catalog)
    response = TestClient(main.app).get(
        "/v1/agent/sessions/conversation_1", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert response.status_code == 200
    assert "runtime-private" not in response.text
    assert response.json()["events"][0]["session_id"] == "conversation_1"


def test_projected_answer_is_persisted_and_filtered_from_durable_replay(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    event = {
        "trace_id": "trace-1", "session_id": "runtime-private", "sequence": 8,
        "timestamp": "2026-08-28T00:00:08+00:00", "kind": "agent.output.delta",
        "source": "runtime-adapter", "payload": {
            "schema_version": "workflow-answer.v1", "channel": "answer",
            "delta": "持久化回答", "truncated": False,
        },
    }
    store.append(event)
    calls: list[tuple[str, str, dict[str, object] | None]] = []

    def fake_catalog(method, path, _principal, _workspace_id, *, payload=None, params=None):
        calls.append((method, path, payload))
        if method == "POST":
            return {"message": {"workflow_sequence": 8, "role": "assistant", "content": "持久化回答",
                                "message_id": "message-1", "sequence": 1}}
        return {
            "conversation": {
                "conversation_id": "conversation_1", "runtime_session_id": "runtime-private",
                "trace_id": "trace-1", "title": "研究", "status": "active",
            },
            "messages": [{
                "message_id": "message-1", "sequence": 1, "role": "assistant",
                "content": "持久化回答", "workflow_sequence": 8,
                "created_at": "2026-08-28T00:00:08+00:00",
            }],
        }

    monkeypatch.setattr(main, "_catalog_request", fake_catalog)
    session = main.ProductSession(
        conversation_id="conversation_1", session_id="runtime-private", trace_id="trace-1",
        principal=main.Principal(subject=main.PRODUCT_PRINCIPAL),
    )
    main._persist_projected_answer(session, event)
    response = TestClient(main.app).get(
        "/v1/agent/sessions/conversation_1", headers={"Authorization": f"Bearer {TOKEN}"},
    )

    assert calls[0] == (
        "POST", "/v1/product/conversations/conversation_1/messages",
        {"role": "assistant", "content": "持久化回答", "workflow_sequence": 8},
    )
    assert response.status_code == 200
    assert response.json()["messages"][0]["role"] == "assistant"
    assert response.json()["events"] == []


@pytest.mark.parametrize("failure", [main.HTTPException(status_code=503), ValueError("invalid JSON")])
def test_answer_trace_remains_available_when_catalog_persistence_is_temporarily_unavailable(
    monkeypatch, tmp_path: Path, failure,
) -> None:
    monkeypatch.setattr(
        main, "_catalog_request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(failure),
    )
    session = main.ProductSession(
        conversation_id="conversation_1", session_id="runtime-private", trace_id="trace-1",
        principal=main.Principal(subject=main.PRODUCT_PRINCIPAL),
    )
    event = {
        "kind": "agent.output.delta", "sequence": 8,
        "payload": {"delta": "仍由执行记录回放"},
    }

    assert main._persist_projected_answer(session, event) is False


@pytest.mark.parametrize("change", [{"workflow_sequence": True}, {"workflow_sequence": 9},
    {"role": "user"}, {"content": "different answer"}, {"message_id": ""}, {"sequence": False},
    {"sequence": 0}])
def test_answer_receipt_must_match_exact_durable_fragment(monkeypatch, change):
    message = {"message_id": "synthetic-message", "sequence": 1, "role": "assistant",
               "content": "synthetic answer", "workflow_sequence": 8, **change}
    monkeypatch.setattr(main, "_catalog_request", lambda *args, **kwargs: {"message": message})
    session = main.ProductSession(conversation_id="synthetic-conversation", session_id="synthetic-session",
                                  trace_id="synthetic-trace", principal=main.Principal(subject="synthetic-user"))
    assert main._persist_projected_answer(session, {"kind": "agent.output.delta", "sequence": 8,
        "payload": {"delta": "synthetic answer"}}) is False


def test_restore_attaches_surviving_runtime_and_continues_sequence(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "_runtime_authority_snapshot", lambda: {
        "ready": True, "boot_id": "a" * 32,
    })
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    # Completed history requires evidence from its original turn, not merely
    # an assistant row that may have arrived after another user message.
    for sequence, kind, payload in [
        (4, "session.started", {"run_id": "old-run"}),
        (5, "agent.output.delta", {"schema_version": "workflow-answer.v1", "channel": "answer",
                                    "delta": "第一轮回答", "truncated": False}),
        (6, "session.result", {"run_id": "old-run"}),
        (7, "session.started", {"run_id": "failed-run"}),
        (8, "session.failed", {"run_id": "failed-run", "code": "model-run-failed", "retryable": True}),
    ]:
        timestamp = ("2026-08-24T00:00:00+00:00" if sequence == 7 else
                     "2026-08-24T00:00:01+00:00" if sequence == 8 else
                     f"2026-08-23T00:00:0{sequence}+00:00")
        store.append({"trace_id": "trace-1", "session_id": "runtime-private", "sequence": sequence,
                      "timestamp": timestamp, "kind": kind,
                      "source": "runtime-adapter", "payload": payload})
    monkeypatch.setattr(main, "_catalog_request", lambda *_args, **_kwargs: {"conversation": {
        "conversation_id": "conversation_1", "runtime_session_id": "runtime-private",
        "trace_id": "trace-1", "status": "active",
    }, "messages": [
        {"message_id": "user-old", "sequence": 1, "role": "user", "content": "第一轮问题",
         "created_at": "2026-08-23T00:00:00+00:00"},
        {"message_id": "answer-old", "sequence": 2, "role": "assistant", "content": "第一轮回答",
         "workflow_sequence": 5, "created_at": "2026-08-23T00:00:07+00:00"},
        {"message_id": "user-failed", "sequence": 3, "role": "user", "content": "失败后待重试的问题",
         "created_at": "2026-08-24T00:00:00+00:00"},
    ]})
    adapter_calls: list[tuple[str, dict[str, object] | None]] = []
    monkeypatch.setattr(
        main,
        "_adapter_post",
        lambda path, *, payload=None, timeout=20.0: adapter_calls.append((path, payload)) or {
            "status": "ready", "boot_id": "a" * 32, "sequence": 8},
    )
    collectors: list[str] = []
    monkeypatch.setattr(main, "_start_trace_collector", lambda session: collectors.append(session.session_id))

    restored = main._restore_product_session(
        "conversation_1", main.Principal(subject=main.PRODUCT_PRINCIPAL), "workspace_bootstrap_unresolved"
    )

    assert restored.session_id == "runtime-private"
    assert adapter_calls == [("/internal/runtime/sessions", {
        "session_id": "runtime-private", "trace_id": "trace-1",
        "workspace_id": "workspace_bootstrap_unresolved", "owner_principal": main.PRODUCT_PRINCIPAL,
        "initial_sequence": 8, "attach_live_only": True,
    })]
    assert collectors == ["runtime-private"]
    assert "runtime-private" not in store._closed


def test_conversation_context_keeps_only_supported_public_roles() -> None:
    messages = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "answer"},
        {"role": "internal", "content": "must not pass"},
    ]

    assert main._conversation_context(messages) == [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "answer"},
    ]


def test_disconnected_public_stream_releases_idle_runtime(monkeypatch) -> None:
    registry = main.ProductSessionRegistry()
    monkeypatch.setattr(main, "product_sessions", registry)
    monkeypatch.setattr(main, "RUNTIME_SESSION_IDLE_SECONDS", 0.01)
    released = threading.Event()
    release_paths: list[str] = []

    def release(path, **_kwargs):
        release_paths.append(path)
        released.set()
        return {"status": "closed"}

    monkeypatch.setattr(main, "_adapter_post", release)
    session = main.ProductSession(
        conversation_id="conversation_idle", session_id="runtime-idle", trace_id="trace-idle",
        principal=main.Principal(subject=main.PRODUCT_PRINCIPAL),
    )
    registry.add(session)
    registry.begin_stream(session)

    main._schedule_idle_release(session)

    assert released.wait(timeout=1.0)
    assert release_paths == [
        "/internal/runtime/sessions/runtime-idle/release?preserve_conversation=true",
    ]
    assert registry.find_owned(session.conversation_id, session.principal) is None


@pytest.mark.parametrize(
    ("kind", "event_trace_id", "source", "payload", "expected_release_path"),
    [
        ("session.cancelled", "trace-idle", "runtime-adapter", {"mode": "hard"},
         "/internal/runtime/sessions/runtime-idle/release"),
        ("session.cancelled", "other-trace", "runtime-adapter", {"mode": "hard"},
         "/internal/runtime/sessions/runtime-idle/release?preserve_conversation=true"),
        ("session.cancelled", "trace-idle", "dsh", {"mode": "hard"},
         "/internal/runtime/sessions/runtime-idle/release?preserve_conversation=true"),
        ("session.closed", "trace-idle", "runtime-adapter", {"reason": "released"},
         "/internal/runtime/sessions/runtime-idle/release?preserve_conversation=true"),
        ("session.closed", "other-trace", "runtime-adapter", {"reason": "adapter-shutdown"},
         "/internal/runtime/sessions/runtime-idle/release?preserve_conversation=true"),
    ],
)
def test_idle_release_uses_bare_cleanup_only_for_exact_owned_hard_cancel(
    monkeypatch, tmp_path: Path, kind: str, event_trace_id: str, source: str, payload: dict,
    expected_release_path: str,
) -> None:
    registry = main.ProductSessionRegistry()
    monkeypatch.setattr(main, "product_sessions", registry)
    monkeypatch.setattr(main, "RUNTIME_SESSION_IDLE_SECONDS", 0.01)
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    store.append({
        "session_id": "runtime-idle", "trace_id": event_trace_id, "sequence": 1,
        "timestamp": "2026-10-09T00:00:00Z", "source": source,
        "kind": kind, "payload": payload,
    })
    released = threading.Event()
    release_paths: list[str] = []

    def release(path, **_kwargs):
        release_paths.append(path)
        released.set()
        return {"status": "closed"}

    monkeypatch.setattr(main, "_adapter_post", release)
    session = main.ProductSession(
        conversation_id="conversation_idle", session_id="runtime-idle", trace_id="trace-idle",
        principal=main.Principal(subject=main.PRODUCT_PRINCIPAL),
    )
    registry.add(session)
    registry.begin_stream(session)

    main._schedule_idle_release(session)

    assert released.wait(timeout=1.0)
    assert release_paths == [expected_release_path]


def test_restore_accepts_an_adapter_session_that_survived_gateway_restart(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "trace_store", TraceStore(tmp_path))
    monkeypatch.setattr(main, "_catalog_request", lambda *_args, **_kwargs: {"conversation": {
        "conversation_id": "conversation_1", "runtime_session_id": "runtime-private",
        "trace_id": "trace-1", "status": "active",
    }})

    def live_attach(*_args, **kwargs):
        assert kwargs["payload"]["attach_live_only"] is True
        return {"session_id": "runtime-private", "trace_id": "trace-1", "status": "ready",
                "boot_id": "a" * 32, "sequence": 0}

    monkeypatch.setattr(main, "_adapter_post", live_attach)
    collectors: list[str] = []
    monkeypatch.setattr(main, "_start_trace_collector", lambda session: collectors.append(session.session_id))

    restored = main._restore_product_session(
        "conversation_1", main.Principal(subject=main.PRODUCT_PRINCIPAL), "workspace_bootstrap_unresolved"
    )

    assert restored.session_id == "runtime-private"
    assert collectors == ["runtime-private"]


def test_restore_surfaces_an_interrupted_adapter_session(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "trace_store", TraceStore(tmp_path))
    monkeypatch.setattr(main, "_catalog_request", lambda *_args, **_kwargs: {"conversation": {
        "conversation_id": "conversation_1", "runtime_session_id": "runtime-private",
        "trace_id": "trace-1", "status": "active",
    }})

    def interrupted(*_args, **_kwargs):
        error = main.HTTPException(status_code=409, detail="runtime adapter rejected the request")
        error.adapter_conflict_detail = "BYQ runtime session was interrupted; start a new Agent session"
        raise error

    monkeypatch.setattr(main, "_adapter_post", interrupted)
    # A lost-session conflict now consults the Adapter recovery binding; a
    # missing binding plus an existing business root proves interruption.
    monkeypatch.setattr(main, "_adapter_get",
        lambda *_a, **_k: (_ for _ in ()).throw(main.HTTPException(status_code=404, detail="no binding")))
    monkeypatch.setattr(main, "_runtime_root_rows", lambda _session: [{"root_run_id": "a" * 32}])
    with pytest.raises(main.ProductError) as raised:
        main._restore_product_session(
            "conversation_1", main.Principal(subject=main.PRODUCT_PRINCIPAL), "workspace_bootstrap_unresolved"
        )

    assert raised.value.code == "agent_session_interrupted"


def test_resume_reports_interruption_when_runtime_adapter_lost_the_session(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "trace_store", TraceStore(tmp_path))
    principal = main.Principal(subject=main.PRODUCT_PRINCIPAL)
    session = main.ProductSession(
        conversation_id="conversation_1", session_id="runtime-private", trace_id="trace-1",
        principal=principal, workspace_id="workspace_bootstrap_unresolved", boot_id="a" * 32,
    )
    main.product_sessions.add(session)
    monkeypatch.setattr(main, "_catalog_request", lambda *_args, **_kwargs: {
        "conversation": {
            "conversation_id": "conversation_1", "runtime_session_id": "runtime-private",
            "trace_id": "trace-1", "status": "active",
        },
        "messages": [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "answer"},
        ],
    })
    calls: list[str] = []

    def adapter(path, **_kwargs):
        calls.append(path)
        raise main.HTTPException(status_code=404, detail="unknown BYQ session")

    monkeypatch.setattr(main, "_adapter_post", adapter)
    monkeypatch.setattr(main, "_start_trace_collector", lambda _session: None)
    response = TestClient(main.app).post(
        "/v1/agent/sessions/conversation_1/resume",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "agent_session_interrupted"
    assert calls == ["/internal/runtime/sessions/runtime-private/resume"]


def test_resume_interrupted_adapter_generation_requires_a_new_agent_session(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "trace_store", TraceStore(tmp_path))
    principal = main.Principal(subject=main.PRODUCT_PRINCIPAL)
    main.product_sessions.add(main.ProductSession(
        conversation_id="conversation_1", session_id="runtime-private", trace_id="trace-1",
        principal=principal, workspace_id="workspace_bootstrap_unresolved", boot_id="a" * 32,
    ))
    monkeypatch.setattr(main, "_catalog_request", lambda *_a, **_k: {
        "conversation": {"conversation_id": "conversation_1", "runtime_session_id": "runtime-private",
                         "trace_id": "trace-1", "status": "active"}, "messages": [],
    })
    calls = []

    def interrupted(path, **_kwargs):
        calls.append(path)
        error = main.HTTPException(status_code=409, detail="runtime session unavailable")
        error.adapter_conflict_detail = "BYQ runtime session was interrupted; start a new Agent session"
        raise error

    monkeypatch.setattr(main, "_adapter_post", interrupted)
    response = TestClient(main.app).post(
        "/v1/agent/sessions/conversation_1/resume",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "agent_session_interrupted"
    assert "job_id" in response.json()["error"]["message"]
    assert calls == ["/internal/runtime/sessions/runtime-private/resume"]


def test_resume_failed_adapter_generation_without_recovery_proof_remains_unavailable(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "trace_store", TraceStore(tmp_path))
    principal = main.Principal(subject=main.PRODUCT_PRINCIPAL)
    main.product_sessions.add(main.ProductSession(
        conversation_id="conversation_1", session_id="runtime-private", trace_id="trace-1",
        principal=principal, workspace_id="workspace_bootstrap_unresolved", boot_id="a" * 32,
    ))
    monkeypatch.setattr(main, "_catalog_request", lambda *_a, **_k: {
        "conversation": {"conversation_id": "conversation_1", "runtime_session_id": "runtime-private",
                         "trace_id": "trace-1", "status": "active"}, "messages": [],
    })

    def failed(_path, **_kwargs):
        error = main.HTTPException(status_code=409, detail="runtime session unavailable")
        error.adapter_conflict_detail = "BYQ runtime session failed; start a new Agent session"
        raise error

    monkeypatch.setattr(main, "_adapter_post", failed)
    monkeypatch.setattr(main, "_adapter_get", lambda *_a, **_k: (_ for _ in ()).throw(
        main.HTTPException(status_code=503, detail="recovery binding unavailable")))
    response = TestClient(main.app).post(
        "/v1/agent/sessions/conversation_1/resume",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code == 503
    assert response.json()["detail"] == "recovery binding unavailable"
    assert "agent_session_failed" not in response.text
    assert "agent_session_interrupted" not in response.text


def test_create_product_session_projects_fresh_continuity(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "trace_store", TraceStore(tmp_path))
    monkeypatch.setattr(main, "_start_trace_collector", lambda _session: None)
    monkeypatch.setattr(main, "_adapter_post", lambda *_a, **_k: {
        "status": "ready", "boot_id": "a" * 32, "continuity": "fresh"})
    monkeypatch.setattr(main, "_catalog_request", lambda *_a, **_k: {"conversation": {
        "conversation_id": "conversation_new", "runtime_session_id": "runtime-new",
        "trace_id": "trace-new", "status": "active",
    }})

    response = TestClient(main.app).post(
        "/v1/agent/sessions", headers={"Authorization": f"Bearer {TOKEN}"}
    )

    assert response.status_code == 201
    assert response.json()["continuity"] == "fresh"


def test_resume_product_session_projects_continuity_without_dsh_identity(
    monkeypatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "trace_store", TraceStore(tmp_path))
    principal = main.Principal(subject=main.PRODUCT_PRINCIPAL)
    main.product_sessions.add(main.ProductSession(
        conversation_id="conversation_1", session_id="runtime-private", trace_id="trace-1",
        principal=principal, workspace_id="workspace_bootstrap_unresolved", boot_id="a" * 32,
    ))
    monkeypatch.setattr(main, "_catalog_request", lambda *_a, **_k: {
        "conversation": {
            "conversation_id": "conversation_1", "runtime_session_id": "runtime-private",
            "trace_id": "trace-1", "status": "active",
        },
        "messages": [],
    })
    monkeypatch.setattr(main, "_adapter_post", lambda *_a, **_k: {
        "status": "ready", "boot_id": "a" * 32,
        "resumed_from_run_id": None, "continuity": "reattached",
    })

    response = TestClient(main.app).post(
        "/v1/agent/sessions/conversation_1/resume",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["continuity"] == "reattached"
    # Framework-neutral only: no runtime/DSH private session or generation id.
    assert "runtime-private" not in str(body)
    assert "generation-" not in str(body)


def test_turn_reports_runtime_loss_without_reposting_the_persisted_user_message(
    monkeypatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(main, "PRODUCT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "product_sessions", main.ProductSessionRegistry())
    monkeypatch.setattr(main, "trace_store", TraceStore(tmp_path))
    principal = main.Principal(subject=main.PRODUCT_PRINCIPAL)
    main.product_sessions.add(main.ProductSession(
        conversation_id="conversation_1", session_id="runtime-private", trace_id="trace-1",
        principal=principal, workspace_id="workspace_bootstrap_unresolved", boot_id="a" * 32,
    ))
    catalog_writes: list[dict[str, object]] = []

    def catalog(method, _path, _principal, _workspace_id, *, payload=None, params=None):
        if method == "POST":
            catalog_writes.append(payload)
        return {
            "conversation": {
                "conversation_id": "conversation_1", "runtime_session_id": "runtime-private",
                "trace_id": "trace-1", "status": "active",
            },
            "messages": [{"role": "user", "content": "follow-up"}],
            "message": {"message_id": "message_stable_retry"},
        }

    monkeypatch.setattr(main, "_catalog_request", catalog)
    calls: list[str] = []

    def adapter(path, **_kwargs):
        calls.append(path)
        if path.endswith("/prompt"):
            assert _kwargs["payload"]["idempotency_key"] == "message_stable_retry"
        raise main.HTTPException(status_code=404, detail="unknown BYQ session")

    monkeypatch.setattr(main, "_adapter_post", adapter)
    monkeypatch.setattr(main, "_start_trace_collector", lambda _session: None)
    response = TestClient(main.app).post(
        "/v1/agent/sessions/conversation_1/turns",
        headers={"Authorization": f"Bearer {TOKEN}"},
        json={"content": "follow-up"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "agent_session_interrupted"
    assert catalog_writes == [{"content": "follow-up"}]
    assert calls == ["/internal/runtime/sessions/runtime-private/prompt"]


@pytest.mark.parametrize("change", ["exact", "tampered", "duplicate"])
def test_rehydration_uses_exact_historical_input_and_preserves_automatic_answer(monkeypatch, tmp_path, change):
    session = main.ProductSession("conversation", "runtime", "trace", main.Principal(subject="alice"))
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    root, auto = "a" * 32, "b" * 32
    question = "截至 2026-05-20，比较 512480 与沪深300"
    answer = "已生成报告 v3"
    update = "已按原范围复查份额变化"
    message_id = "message_" + "a" * 32
    rows = []

    def emit(kind, payload, sequence):
        event = {"session_id": "runtime", "trace_id": "trace", "sequence": sequence,
                 "timestamp": "2026-05-21T01:00:00Z", "source": "runtime-adapter",
                 "kind": kind, "payload": payload}
        store.append(event)
        if kind == "session.result":
            receipt = main.lifecycle_receipt(main.project_lifecycle_event(event, "runtime", "trace"))
            rows.append(dict(root_run_id=payload["run_id"], status="completed", authority_status="closed",
                             terminal_sequence=sequence, terminal_event_sha256=receipt["event_sha256"]))

    emit("session.started", {"run_id": root}, 1)
    intake = dict(run_id=root, message_id=message_id, content_sha256=hashlib.sha256(question.encode()).hexdigest())
    emit("session.prompt.accepted", intake, 2)
    if change == "duplicate":
        emit("session.prompt.accepted", intake, 3)
    else:
        emit("session.progress", {}, 3)
    for offset, text, run in [(4, answer, root), (7, update, auto)]:
        if run == auto:
            emit("session.started", {"run_id": auto}, 6)
        emit("agent.output.delta", {"schema_version": "workflow-answer.v1", "channel": "answer",
                                   "delta": text, "truncated": False}, offset)
        emit("session.result", {"run_id": run}, offset + 1)
    messages = [
        dict(sequence=1, role="user", message_id=message_id, content="篡改" if change == "tampered" else question,
             created_at="2026-05-21T01:00:01Z"),
        dict(sequence=2, role="user", message_id="unsent", content="错误标的，不应重放",
             created_at="2026-05-21T00:59:59Z"),
        dict(sequence=3, role="assistant", content=answer, workflow_sequence=4),
        dict(sequence=4, role="assistant", content=update, workflow_sequence=7),
    ]
    monkeypatch.setattr(main, "_runtime_root_rows", lambda _: rows)
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **kw: {"messages": messages})
    context = main._runtime_conversation_payload(session, current_message="沿用该版本")["conversation_context"]
    expected = [{"role": "user", "content": question}, {"role": "assistant", "content": answer}]
    assert context == (expected if change == "exact" else []) + [{"role": "assistant", "content": update}]


@pytest.mark.parametrize("change", ["exact", "changed", "new-question", "failed", "wrong-root"])
def test_verified_data_resume_without_prior_answer_requires_original_question(monkeypatch, tmp_path, change):
    session = main.ProductSession("conversation", "runtime", "trace", main.Principal(subject="alice"))
    store = TraceStore(tmp_path)
    monkeypatch.setattr(main, "trace_store", store)
    root = "b" * 32
    question = "复查 015915 在 2026-05-20 的净值回撤，沿用报告 v3"
    source = dict(source_root_id=root, source_message_id="message_" + "e" * 32,
                  source_message_sha256=hashlib.sha256(question.encode()).hexdigest())
    events = [
        ("session.started", {"run_id": root}),
        ("session.prompt.accepted", {"run_id": root, "message_id": source["source_message_id"],
                                     "content_sha256": source["source_message_sha256"]}),
        ("session.failed" if change == "failed" else "session.result", {"run_id": root}),
    ]
    for seq, (kind, payload) in enumerate(events, 1):
        event = dict(session_id="runtime", trace_id="trace", sequence=seq, kind=kind, payload=payload,
                     source="runtime-adapter", timestamp="2026-05-21T01:00:00Z")
        store.append(event)
    lifecycle = main.project_lifecycle_event(event, "runtime", "trace")
    monkeypatch.setattr(main, "_runtime_root_rows", lambda _: [dict(
        root_run_id=root, status=lifecycle["outcome"], authority_status="closed", terminal_sequence=3,
        terminal_event_sha256=main.lifecycle_receipt(lifecycle)["event_sha256"])])
    messages = [dict(sequence=1, role="user", message_id=source["source_message_id"],
                     content="changed" if change == "changed" else question)]
    if change == "new-question":
        messages.append(dict(sequence=2, role="user", message_id="new", content="新问题"))
    if change == "wrong-root":
        source["source_root_id"] = "f" * 32
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **kw: {"messages": messages})
    if change != "exact":
        with pytest.raises(main.ProductError):
            main._runtime_conversation_payload(session, research_source=source)
        return
    assert main._runtime_conversation_payload(session, research_source=source) == {
        "conversation_context": [{"role": "user", "content": question}]}
    assert main._runtime_conversation_payload(session, current_message="沿用报告版本") == {
        "conversation_context": [{"role": "user", "content": question}]}
    for size in (50, 6000):
        history = messages + [dict(role="assistant", content=str(i).zfill(size)) for i in range(25)]
        context = main._conversation_context(history, required=messages[0])
        assert context[0] == {"role": "user", "content": question}
        assert context[-1]["content"] == "24".zfill(size)
        assert len(context) <= 20 and sum(len(m["content"]) for m in context) <= 24000


def test_long_original_question_keeps_final_constraints_within_rehydration_contract():
    from packages.contracts.conversation_rehydration import normalize_conversation_context

    original = {"role": "user", "content": "甲" * 11994 + "禁止扩大范围"}
    history = [original] + [dict(role="assistant", content=str(i).zfill(6000)) for i in range(5)]
    context = normalize_conversation_context(main._conversation_context(history, required=original))
    assert [row["role"] for row in context] == ["user", "user", "assistant", "assistant"]
    assert context[0]["content"] + context[1]["content"] == original["content"]
    assert context[-1]["content"] == history[-1]["content"]


@pytest.mark.parametrize("anchor", ["original", "missing"])
def test_late_data_answer_stays_with_its_original_question_in_fresh_context(anchor):
    events, messages = [], []

    def emit(kind, **payload):
        seq = len(events) + 1
        events.append(dict(session_id="runtime", trace_id="trace", sequence=seq,
                           kind=kind, payload=payload, source="runtime-adapter",
                           timestamp="2026-05-01T00:00:00Z"))
        return seq

    def question(root, message_id, content):
        messages.append(dict(sequence=len(messages) + 1, message_id=message_id, role="user", content=content))
        emit("session.started", run_id=root)
        emit("session.prompt.accepted", run_id=root, message_id=message_id,
             content_sha256=hashlib.sha256(content.encode()).hexdigest())

    def answer(root, text):
        sequence = emit("agent.output.delta", schema_version="workflow-answer.v1", channel="answer",
                        delta=text, truncated=False)
        emit("session.result", run_id=root)
        return dict(role="assistant", content=text, workflow_sequence=sequence)

    question("a" * 32, "original", "研究招商银行日线")
    emit("session.result", run_id="a" * 32)
    emit("session.started", run_id="b" * 32)
    delayed = answer("b" * 32, "原问题续研结果")
    question("c" * 32, "newer", "改查 512480")
    messages.append(dict(answer("c" * 32, "新问题研究结果"), sequence=3))
    messages.append(dict(delayed, sequence=4, reply_to_message_id=anchor))
    selected = main._completed_public_messages(messages, events, "runtime", "trace")
    assert [row["content"] for row in selected] == [
        "研究招商银行日线", *(["原问题续研结果"] if anchor == "original" else []), "改查 512480", "新问题研究结果",
    ]
