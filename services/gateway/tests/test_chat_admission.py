from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main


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
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k: {"messages": []})
    monkeypatch.delenv("BYQ_CHAT_ADMISSION_FILE", raising=False)
    session = main.ProductSession("conversation", "runtime", "trace", main.Principal(subject="synthetic"),
                                  boot_id="a" * 32)
    monkeypatch.setattr(main, "_trusted_agent_headers", lambda _: {})
    monkeypatch.setattr(main, "_product_session", lambda *_: session)
    states, writes, reads = [], [], []
    def backend(method, path, payload, **kwargs):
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
    assert main.continue_approval_conversation(None, "conversation", "approval", "approved", "action") == {"status": "submitted"}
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
