from types import SimpleNamespace

import pytest
from fastapi import Request

from app import main


@pytest.mark.parametrize(("detail", "code"), [
    ("workspace has an unsettled Agent turn", "agent_workspace_busy"),
    ("workspace Agent execution slot is busy", "agent_workspace_busy"),
    ("workspace Agent execution requires reconciliation", "agent_workspace_reconciliation_required"),
    ("ACP recovery is blocked until prior process exit is confirmed", "agent_session_recovery_blocked"),
    ("session isolated after verified interruption", "agent_session_recovery_blocked"),
])
def test_exact_conflict_projection_and_saved_message(monkeypatch, detail, code):
    session = SimpleNamespace(conversation_id="conversation-1", session_id="runtime-1",
                              trace_id="trace-1", principal=None, workspace_id="workspace-1")
    monkeypatch.setattr(main, "_product_session", lambda *_: session)
    monkeypatch.setattr(main, "_require_session_runtime_authority", lambda *_: None)
    monkeypatch.setattr(main, "_runtime_conversation_payload", lambda *a, **k: {})
    writes = []
    monkeypatch.setattr(main, "_catalog_request", lambda *a, **k:
                        writes.append(a) or {"message": {"message_id": "message_original"}})
    calls = []

    def reject(*args, **kwargs):
        calls.append(args)
        error = main.HTTPException(409, "private")
        error.adapter_conflict_detail = detail
        raise error

    monkeypatch.setattr(main, "_adapter_post", reject)
    with pytest.raises(main.ProductError) as raised:
        main.submit_product_turn("conversation-1", main.ProductPromptRequest(content="test"), Request({"type": "http"}))
    assert raised.value.code == code
    assert "消息已保存" in raised.value.message
    assert detail not in raised.value.message
    assert len(writes) == len(calls) == 1


def test_unknown_conflict_is_not_classified():
    error = main.HTTPException(409, "private")
    error.adapter_conflict_detail = "workspace has an unsettled Agent turn: foreign"
    assert main._product_session_conflict(error, message_saved=True) is None


def test_isolated_conversation_is_interrupted_even_if_runtime_is_live():
    assert main._public_conversation_status({"status": "active", "execution_state": "isolated"},
                                            main.Principal(subject="test"), "a" * 32) == "interrupted"
