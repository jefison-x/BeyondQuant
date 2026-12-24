from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main


def test_runtime_offline_before_message_write(monkeypatch):
    def offline():
        raise RuntimeError("offline")

    monkeypatch.setattr(main, "_sync_runtime_authority", offline)
    monkeypatch.setattr(main, "_product_session", lambda *args: pytest.fail("session touched"))
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: pytest.fail("history touched"))
    response = TestClient(main.app).post("/v1/agent/sessions/synthetic/turns",
                                         json={"content": "unsaved draft"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "prompt_not_saved"
    assert "未发送" in response.json()["error"]["message"]


@pytest.mark.parametrize("settles", [True, False])
def test_follow_up_waits_only_for_public_answer_before_writing(monkeypatch, settles):
    reads = []
    sleeps = []
    session = object()

    def project(active, *, current_message):
        assert active is session and current_message == "follow-up"
        reads.append(active)
        if not settles or len(reads) == 1:
            raise main.PublicAnswerPending()
        return {"conversation_context": "updated"}

    monkeypatch.setattr(main, "_require_session_runtime_authority", lambda active: None)
    monkeypatch.setattr(main, "_runtime_conversation_payload", project)
    monkeypatch.setattr(main.time, "sleep", sleeps.append)
    monkeypatch.setattr(main, "_product_session", lambda *args: session)
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: pytest.fail("unexpected write"))
    monkeypatch.setattr(main, "_adapter_post", lambda *a, **k: pytest.fail("unexpected dispatch"))
    if settles:
        assert main._manual_turn_context(session, "follow-up") == {"conversation_context": "updated"}
        assert len(reads) == 2 and len(sleeps) == 1
    else:
        response = TestClient(main.app).post("/v1/agent/sessions/synthetic/turns",
                                             json={"content": "follow-up"})
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "prompt_not_saved"
        assert len(reads) == 5 and sum(sleeps) <= 2


def test_authority_changes_while_waiting_for_previous_answer(monkeypatch):
    from types import SimpleNamespace

    session = SimpleNamespace(boot_id="a" * 32)
    reads = []

    def pending(*args, **kwargs):
        reads.append(True)
        raise main.PublicAnswerPending()

    monkeypatch.setattr(main, "_product_session", lambda *args: session)
    monkeypatch.setattr(main, "_runtime_conversation_payload", pending)
    monkeypatch.setattr(main.time, "sleep", lambda _: main._set_runtime_authority_state(ready=False))
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: pytest.fail("unexpected write"))
    response = TestClient(main.app).post("/v1/agent/sessions/synthetic/turns",
                                         json={"content": "follow-up"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "prompt_not_saved"
    assert len(reads) == 1


def test_session_model_unavailable_before_message_write(monkeypatch):
    def unavailable(*args):
        raise main.HTTPException(status_code=503, detail="product model is unavailable")

    monkeypatch.setattr(main, "_product_session", unavailable)
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: pytest.fail("history touched"))
    response = TestClient(main.app).post("/v1/agent/sessions/synthetic/turns",
                                         json={"content": "unsaved draft"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "prompt_not_saved"
    assert "未发送" in response.json()["error"]["message"]


def test_maintenance_rejects_before_user_history_or_runtime_writes(monkeypatch, tmp_path: Path):
    gate = tmp_path / "admission.state"
    gate.write_text("closed\n")
    monkeypatch.setenv("BYQ_CHAT_ADMISSION_FILE", str(gate))
    monkeypatch.setattr(main, "_product_session", lambda *_: (_ for _ in ()).throw(AssertionError("session touched")))
    monkeypatch.setattr(main, "_adapter_post", lambda *_, **__: (_ for _ in ()).throw(AssertionError("runtime touched")))
    client = TestClient(main.app)
    for path, body in (
        ("/v1/agent/sessions", {}),
        ("/v1/agent/sessions/synthetic/turns", {"content": "synthetic retained input"}),
        ("/v1/agent/sessions/synthetic/resume", {}),
    ):
        response = client.post(path, json=body)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "chat_maintenance"
        assert str(gate) not in response.text
    assert client.get("/healthz").status_code == 200


def test_maintenance_preserves_queued_approval_without_claiming(monkeypatch, tmp_path: Path):
    gate = tmp_path / "admission.state"
    gate.write_text("closed\n")
    monkeypatch.setenv("BYQ_CHAT_ADMISSION_FILE", str(gate))
    monkeypatch.setattr(main, "_backend_request", lambda *_, **__: (_ for _ in ()).throw(AssertionError("claimed")))
    assert main.continue_approval_conversation(None, "conversation", "approval", "approved", "action") == {"status": "queued"}


def test_approval_continuation_fails_without_reposting_after_adapter_restart(monkeypatch):
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: {"messages": []})
    monkeypatch.delenv("BYQ_CHAT_ADMISSION_FILE", raising=False)
    old = main.ProductSession("conversation", "old-runtime", "trace", main.Principal(subject="synthetic"),
                              boot_id="a" * 32)
    monkeypatch.setattr(main, "_trusted_agent_headers", lambda _: {})
    monkeypatch.setattr(main, "_product_session", lambda *_: old)
    prompts, states = [], []

    def backend(method, path, payload, **kwargs):
        states.append(payload["status"])
        if payload["status"] != "submitting":
            assert payload["expected_attempt"] == 3
        return {"approval": {"continuation_changed": True, "continuation_status": payload["status"], "continuation_attempt": 3}}

    def adapter(path, **kwargs):
        prompts.append((path, kwargs["payload"]))
        raise main.HTTPException(status_code=404, detail="missing")

    monkeypatch.setattr(main, "_backend_request", backend)
    monkeypatch.setattr(main, "_adapter_post", adapter)
    result = main.continue_approval_conversation(None, "conversation", "approval", "approved", "action")
    assert result == {"status": "failed"}
    assert states == ["submitting", "failed"]
    assert len(prompts) == 1
    assert prompts[0][0].endswith("old-runtime/prompt")
    assert prompts[0][1]["idempotency_key"] == "approval-continuation-approval"


@pytest.mark.parametrize(
    "error_factory",
    [
        pytest.param(
            lambda: main.ProductError(409, "agent_session_interrupted", "runtime session was interrupted"),
            id="product-error",
        ),
        pytest.param(
            lambda: main.HTTPException(status_code=409, detail="runtime session was interrupted"),
            id="http-exception",
        ),
    ],
)
def test_approval_continuation_marks_pre_prompt_session_failure(monkeypatch, error_factory):
    monkeypatch.delenv("BYQ_CHAT_ADMISSION_FILE", raising=False)
    monkeypatch.setattr(main, "_trusted_agent_headers", lambda _: {})
    monkeypatch.setattr(
        main,
        "_product_session",
        lambda *_: (_ for _ in ()).throw(error_factory()),
    )
    states, prompts = [], []

    def backend(method, path, payload, **kwargs):
        states.append(payload["status"])
        if payload["status"] != "submitting":
            assert payload["expected_attempt"] == 1
        return {"approval": {"continuation_changed": True, "continuation_status": payload["status"],
                             "continuation_attempt": 1}}

    monkeypatch.setattr(main, "_backend_request", backend)
    monkeypatch.setattr(main, "_adapter_post", lambda *args, **kwargs: prompts.append(args))

    result = main.continue_approval_conversation(None, "conversation", "approval", "approved", "action")

    assert result == {"status": "failed"}
    assert states == ["submitting", "failed"]
    assert prompts == []


def test_approval_continuation_retries_transient_new_root_conflict(monkeypatch):
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: {"messages": []})
    monkeypatch.delenv("BYQ_CHAT_ADMISSION_FILE", raising=False)
    session = main.ProductSession("conversation", "runtime", "trace", main.Principal(subject="synthetic"),
                                  boot_id="a" * 32)
    monkeypatch.setattr(main, "_trusted_agent_headers", lambda _: {})
    monkeypatch.setattr(main, "_product_session", lambda *_: session)
    monkeypatch.setattr(main.time, "sleep", lambda _delay: None)
    states, calls = [], []

    def backend(method, path, payload, **kwargs):
        states.append(payload["status"])
        return {"approval": {"continuation_changed": True, "continuation_status": payload["status"],
                             "continuation_attempt": 1}}

    def adapter(*args, **kwargs):
        calls.append(1)
        if len(calls) < 3:
            conflict = main.HTTPException(status_code=409, detail="runtime session is not available for this operation")
            conflict.adapter_conflict_detail = "previous runtime process cleanup is not complete"
            raise conflict
        return {"accepted": True, "run_id": "one-run"}

    monkeypatch.setattr(main, "_backend_request", backend)
    monkeypatch.setattr(main, "_adapter_post", adapter)
    assert main.continue_approval_conversation(None, "conversation", "approval", "approved", "action") == {"status": "submitted"}
    assert states == ["submitting", "submitted"] and len(calls) == 3


def test_approval_continuation_preserves_unknown_receipts_without_resubmission(monkeypatch):
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: {"messages": []})
    monkeypatch.delenv("BYQ_CHAT_ADMISSION_FILE", raising=False)
    session = main.ProductSession("conversation", "runtime", "trace", main.Principal(subject="synthetic"),
                                  boot_id="a" * 32)
    monkeypatch.setattr(main, "_trusted_agent_headers", lambda _: {})
    monkeypatch.setattr(main, "_product_session", lambda *_: session)
    monkeypatch.setattr(main, "_adapter_prompt_receipt", lambda *args: None)
    for mode in ("timeout", "malformed", "rejected", "credential-rejected"):
        states, calls = [], []
        def backend(method, path, payload, **kwargs):
            states.append(payload["status"])
            return {"approval": {"continuation_changed": True, "continuation_status": payload["status"], "continuation_attempt": 1}}
        def adapter(*args, **kwargs):
            calls.append(1)
            if mode == "malformed":
                return {"accepted": True}
            if mode == "credential-rejected":
                raise main.PromptAdmissionRejected(status_code=503, detail="product model is unavailable")
            raise main.HTTPException(status_code=503 if mode == "timeout" else 409, detail="synthetic")
        monkeypatch.setattr(main, "_backend_request", backend)
        monkeypatch.setattr(main, "_adapter_post", adapter)
        expected = "failed" if mode in {"rejected", "credential-rejected"} else "outcome_unknown"
        assert main.continue_approval_conversation(None, "conversation", "approval", "approved", "action") == {"status": expected}
        assert states == ["submitting", expected] and len(calls) == 1


def test_approval_continuation_reconciles_the_original_accepted_prompt(monkeypatch):
    action = "action"
    from app import product_api
    monkeypatch.setattr(product_api, "GATEWAY_SERVICE_TOKEN", "test-" + "a" * 40)
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: {"messages": []})
    monkeypatch.delenv("BYQ_CHAT_ADMISSION_FILE", raising=False)
    session = main.ProductSession("conversation", "runtime", "trace", main.Principal(subject="synthetic"),
                                  boot_id="a" * 32)
    monkeypatch.setattr(main, "_trusted_agent_headers", lambda _: {})
    monkeypatch.setattr(main, "_product_session", lambda *_: session)
    states, writes, reads = [], [], []
    def backend(method, path, payload, **kwargs):
        assert "continuation_root_id" not in payload
        states.append(payload["status"])
        return {"approval": {"continuation_changed": True, "continuation_status": payload["status"], "continuation_attempt": 1}}
    def submit(*args, **kwargs):
        writes.append(kwargs["payload"])
        raise main.HTTPException(status_code=503, detail="lost response")
    def lookup(session_id, key, content):
        reads.append((session_id, key, content))
        return {"schema_version": "prompt-receipt.v1", "state": "accepted", "run_id": "original-run"}
    monkeypatch.setattr(main, "_backend_request", backend)
    monkeypatch.setattr(main, "_adapter_post", submit)
    monkeypatch.setattr(main, "_adapter_prompt_receipt", lookup)
    monkeypatch.setattr(main, "_training_dispatch_state", lambda *a, **kw: {"state": "prepared"})
    assert main.continue_approval_conversation(None, "conversation", "approval", "approved", action) == {"status": "submitted"}
    assert states == ["submitting", "submitted"] and len(writes) == len(reads) == 1
    assert reads[0] == ("runtime", writes[0]["idempotency_key"], writes[0]["content"])


def test_approval_continuation_refuses_a_claim_without_fence(monkeypatch):
    monkeypatch.delenv("BYQ_CHAT_ADMISSION_FILE", raising=False)
    monkeypatch.setattr(main, "_trusted_agent_headers", lambda _: {})
    monkeypatch.setattr(main, "_backend_request", lambda *args, **kwargs: {
        "approval": {"continuation_changed": True, "continuation_status": "submitting"},
    })
    monkeypatch.setattr(main, "_product_session", lambda *_: (_ for _ in ()).throw(AssertionError("unfenced prompt")))
    assert main.continue_approval_conversation(None, "conversation", "approval", "approved", "action") == {"status": "failed"}


def test_prompt_receipt_lookup_is_exact_and_never_sends_prompt_text(monkeypatch):
    calls = []
    def lookup(url, **kwargs):
        calls.append((url, kwargs))
        return main.httpx.Response(200, request=main.httpx.Request("GET", url), json={
            "schema_version": "prompt-receipt.v1", "state": "accepted", "run_id": "original-run"})
    monkeypatch.setattr(main.httpx, "get", lookup)
    assert main._adapter_prompt_receipt("original-session", "original-key", "synthetic private instruction")["run_id"] == "original-run"
    assert calls[0][0].endswith("/original-session/prompts/reconcile")
    assert calls[0][1]["params"]["idempotency_key"] == "original-key"
    assert len(calls[0][1]["params"]["content_sha256"]) == 64
    assert "synthetic private instruction" not in str(calls)


def test_approval_handoff_keeps_the_mission_without_expanding_authority(monkeypatch):
    """Exercise actual dispatch: approval and rejection get different authority instructions."""
    monkeypatch.delenv("BYQ_CHAT_ADMISSION_FILE", raising=False)
    monkeypatch.setattr(main, "_trusted_agent_headers", lambda _: {})
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: {"messages": []})
    session = main.ProductSession("conversation", "runtime", "trace", main.Principal(subject="synthetic"),
                                  boot_id="a" * 32)
    monkeypatch.setattr(main, "_product_session", lambda *_: session)
    monkeypatch.setattr(main, "_backend_request", lambda method, path, payload, **kwargs: {
        "approval": {"continuation_changed": True, "continuation_attempt": 1,
                     "continuation_status": payload["status"]},
    })
    prompts = []
    def submit(path, **kwargs):
        prompts.append(kwargs["payload"])
        return {"accepted": True, "run_id": "accepted-run"}
    monkeypatch.setattr(main, "_adapter_post", submit)
    for decision in ("approved", "rejected"):
        assert main.continue_approval_conversation(
            None, "conversation", "approval", decision, "byq_strategy_approve",
        ) == {"status": "submitted"}
    approved, rejected = [prompt["content"] for prompt in prompts]
    assert "First execute the already approved action byq_strategy_approve" in approved
    assert "exact task/artifact lineage" in approved
    assert "one approved action does not complete the mission" in approved
    assert "no authority for other consequential actions or extra background turns" in approved
    assert "reconcile the exact original operation before any retry" in approved
    assert "confirmed queued delivery and valid task continuation permission" in approved
    assert "Do not execute the rejected action" in rejected
    assert "First execute" not in rejected
    assert all(prompt["idempotency_key"] == "approval-continuation-approval" for prompt in prompts)


def test_approval_receipt_after_gateway_restart_never_reposts(monkeypatch):
    from app import product_api
    monkeypatch.setattr(product_api, "GATEWAY_SERVICE_TOKEN", "test-" + "a" * 40)
    context = dict(conversation_id="conversation", session_id="runtime", trace_id="trace",
                   owner="synthetic", workspace_id="workspace")
    approval_id = "agent_approval_" + "a" * 32
    claims = [{"approval_id": approval_id, "continuation_attempt": 3}]
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: {"pending": False, "training_receipts": claims})
    monkeypatch.setattr(main, "_adapter_post", lambda *a, **k: pytest.fail("duplicate model turn"))
    reads, writes = [], []

    def lookup(session, key, instruction):
        reads.append((session, key, instruction))
        if len(reads) == 2:
            return {"state": "accepted", "run_id": "original-root"}

    def backend(method, path, body, *, headers):
        assert headers["authorization"] == "Bearer " + product_api.GATEWAY_SERVICE_TOKEN
        assert headers["x-byq-owner-principal"] == "synthetic"
        assert headers["x-byq-workspace-id"] == "workspace"
        writes.append((method, path, body))

    monkeypatch.setattr(main, "_training_dispatch_state", lookup)
    monkeypatch.setattr(main, "_backend_request", backend)
    main._reconcile_research_receipts(context)
    assert not writes
    main._reconcile_research_receipts(context)
    assert reads == [("runtime", approval_id,
                      main._approval_instruction(approval_id, "approved", "byq_ml_training_create"))] * 2
    assert writes == [("POST", f"/v1/agents/approvals/{approval_id}/continuation",
                       {"status": "submitted", "expected_attempt": 3, "continuation_root_id": "original-root"})]


@pytest.mark.parametrize("route", ["decision", "timer"])
@pytest.mark.parametrize("state,expected", [
    ("submitted", "submitted"), ("blocked", "blocked"), ("uncertain", "outcome_unknown"),
    ("pending", "queued"), ("incomplete", "outcome_unknown"), ("cancelled", "queued"),
])
def test_training_dispatch_never_requires_a_model(monkeypatch, route, state, expected):
    from app import product_api
    monkeypatch.setattr(product_api, "GATEWAY_SERVICE_TOKEN", "test-" + "a" * 40)
    monkeypatch.delenv("BYQ_CHAT_ADMISSION_FILE", raising=False)
    context = dict(conversation_id="conversation", session_id="runtime", trace_id="trace",
                   owner="synthetic", workspace_id="workspace")
    approval = "agent_approval_" + "a" * 32
    monkeypatch.setattr(main, "_trusted_agent_headers", lambda _: {
        "x-byq-owner-principal": "synthetic", "x-byq-workspace-id": "workspace"})
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: {"conversation": {
        "conversation_id": "conversation", "runtime_session_id": "runtime", "trace_id": "trace"}})
    for name in ("_adapter_post", "_product_session", "require_runtime_authority", "_training_dispatch_state"):
        monkeypatch.setattr(main, name, lambda *a, **k: pytest.fail("runtime access"))
    monkeypatch.setattr(main.task_continuation_delivery, "pending_cancel",
                        lambda *_: ("reservation", "hard") if state == "cancelled" else None)
    calls = []

    def backend(method, path, body, *, headers):
        assert method == "POST" and path == "/internal/acp/approved-training/dispatch"
        assert headers == {"authorization": "Bearer " + product_api.GATEWAY_SERVICE_TOKEN}
        assert body == {"conversation_id": "conversation", "session_id": "runtime", "trace_id": "trace",
                        "owner_principal": "synthetic", "workspace_id": "workspace", "approval_id": approval}
        calls.append(body)
        return {"state": "submitted"} if state == "incomplete" else {"state": state, "training_run_id": "training"}

    monkeypatch.setattr(main, "_backend_request", backend)
    if route == "decision":
        result = main.continue_approval_conversation(None, "conversation", approval, "approved", "byq_ml_training_create")
    else:
        result = main._recover_training_approval(context, {"approval_id": approval, "continuation_attempt": 0})
    assert result == {"status": expected}
    assert len(calls) == int(state != "cancelled")


def test_withdrawn_approval_does_not_starve_another_task(monkeypatch):
    context = dict(conversation_id="conversation", session_id="runtime", trace_id="trace",
                   owner="synthetic", workspace_id="workspace")
    claims = [{"approval_id": "agent_approval_" + letter * 32, "continuation_attempt": 0} for letter in "ab"]
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: {"training_receipts": claims})
    monkeypatch.delenv("BYQ_CHAT_ADMISSION_FILE", raising=False)
    calls = []

    def dispatch(actual, approval):
        assert actual == context
        calls.append(approval)
        if len(calls) == 1:
            raise main.ProductError(403, "product_domain_rejected", "withdrawn")

    monkeypatch.setattr(main, "_dispatch_approved_training", dispatch)
    with pytest.raises(main.ProductError):
        main._reconcile_research_receipts(context)
    assert calls == [item["approval_id"] for item in claims]
