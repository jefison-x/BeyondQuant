import os

import pytest
from fastapi.testclient import TestClient

from app import main
from app.conversation_catalog import (
    ConversationCatalogStore,
    ConversationConflict,
    ConversationNotFound,
    deterministic_title,
)
from tests.workspace_helpers import trusted_agent_context


pytestmark = pytest.mark.skipif(
    not os.environ.get("BYQ_DATABASE_URL"), reason="BYQ_DATABASE_URL is not set"
)


@pytest.fixture
def alice_workspace() -> None:
    trusted_agent_context("alice")


def test_deterministic_title_is_stable_and_bounded() -> None:
    assert deterministic_title("  分析   贵州茅台  ") == "分析 贵州茅台"
    assert deterministic_title("研" * 60) == "研" * 47 + "…"


def test_catalog_is_owner_scoped_and_replays_messages(alice_workspace: None) -> None:
    store = ConversationCatalogStore.from_env()
    conversation = store.create("alice", "session-a", "trace-a")
    message = store.append_user_message("alice", conversation["conversation_id"], "比较两种动量策略")

    assert message["sequence"] == 1
    detail = store.get("alice", conversation["conversation_id"])
    assert detail["title"] == "比较两种动量策略"
    assert store.messages("alice", conversation["conversation_id"])[0]["content"] == "比较两种动量策略"
    latest = store.append_user_message("alice", conversation["conversation_id"], "补充比较标准")
    assert [item["message_id"] for item in store.messages(
        "alice", conversation["conversation_id"], limit=1, newest_first=True,
    )] == [latest["message_id"]]
    assert store.messages("alice", conversation["conversation_id"], limit=1)[0]["message_id"] == message["message_id"]
    try:
        store.get("bob", conversation["conversation_id"])
    except ConversationNotFound:
        pass
    else:
        raise AssertionError("another owner must not see the conversation")


def test_catalog_persists_projected_assistant_output_idempotently(alice_workspace: None) -> None:
    store = ConversationCatalogStore.from_env()
    conversation = store.create("alice", "session-answer", "trace-answer")
    store.append_user_message("alice", conversation["conversation_id"], "能否查询行情？")

    first = store.append_assistant_message(
        "alice", conversation["conversation_id"], "可以查询已同步的行情。", 17,
    )
    replayed = store.append_assistant_message(
        "alice", conversation["conversation_id"], "可以查询已同步的行情。", 17,
    )

    assert replayed == first
    assert store.get("alice", conversation["conversation_id"])["message_count"] == 2
    messages = store.messages("alice", conversation["conversation_id"])
    assert [message["role"] for message in messages] == ["user", "assistant"]
    assert messages[1]["workflow_sequence"] == 17

    with pytest.raises(ConversationConflict, match="different content"):
        store.append_assistant_message(
            "alice", conversation["conversation_id"], "冲突回答", 17,
        )


def test_catalog_survives_store_recreation(alice_workspace: None) -> None:
    first = ConversationCatalogStore.from_env()
    conversation = first.create("alice", "session-restart", "trace-restart")
    first.append_user_message("alice", conversation["conversation_id"], "重启后继续研究")
    first.close()

    reopened = ConversationCatalogStore.from_env()
    assert reopened.get("alice", conversation["conversation_id"])["title"] == "重启后继续研究"
    assert reopened.messages("alice", conversation["conversation_id"])[0]["content"] == "重启后继续研究"


def test_catalog_supports_pin_archive_search_and_pagination(alice_workspace: None) -> None:
    store = ConversationCatalogStore.from_env()
    first = store.create("alice", "session-a", "trace-a")
    second = store.create("alice", "session-b", "trace-b")
    store.update("alice", first["conversation_id"], {"title": "动量研究", "pinned": True})
    store.update("alice", second["conversation_id"], {"title": "价值研究"})

    page = store.list("alice", search="研究", limit=1, offset=0)
    assert page["total"] == 2
    assert page["conversations"][0]["conversation_id"] == first["conversation_id"]
    store.update("alice", first["conversation_id"], {"status": "archived"})
    assert store.list("alice", status="active")["total"] == 1
    assert store.list("alice", status="archived")["total"] == 1


def test_catalog_delete_removes_messages_and_remains_owner_scoped(alice_workspace: None) -> None:
    store = ConversationCatalogStore.from_env()
    conversation = store.create("alice", "session-delete", "trace-delete")
    store.append_user_message("alice", conversation["conversation_id"], "删除这段历史")

    try:
        store.delete("bob", conversation["conversation_id"])
    except ConversationNotFound:
        pass
    else:
        raise AssertionError("another owner must not delete the conversation")

    result = store.delete("alice", conversation["conversation_id"])

    assert result == {"conversation_id": conversation["conversation_id"], "deleted": True}
    assert store.list("alice")["total"] == 0
    try:
        store.get("alice", conversation["conversation_id"])
    except ConversationNotFound:
        pass
    else:
        raise AssertionError("deleted conversation must not remain readable")


def test_conversation_api_exposes_owner_scoped_permanent_delete(monkeypatch) -> None:
    store = ConversationCatalogStore.from_env()
    monkeypatch.setattr(main, "conversation_store", store)
    client = TestClient(main.app)
    client.headers.update(trusted_agent_context("conversation-owner"))
    created = client.post(
        "/v1/product/conversations",
        json={"runtime_session_id": "runtime-delete", "trace_id": "trace-delete"},
    )
    assert created.status_code == 201
    conversation_id = created.json()["conversation"]["conversation_id"]
    assert client.post(
        f"/v1/product/conversations/{conversation_id}/messages",
        json={"content": "需要彻底删除的会话"},
    ).status_code == 201

    deleted = client.delete(f"/v1/product/conversations/{conversation_id}")

    assert deleted.status_code == 200
    assert deleted.json() == {"conversation_id": conversation_id, "deleted": True}
    assert client.get(f"/v1/product/conversations/{conversation_id}").status_code == 404


def test_conversation_api_accepts_trusted_projected_assistant_output(monkeypatch) -> None:
    store = ConversationCatalogStore.from_env()
    monkeypatch.setattr(main, "conversation_store", store)
    client = TestClient(main.app)
    client.headers.update(trusted_agent_context("answer-owner"))
    created = client.post(
        "/v1/product/conversations",
        json={"runtime_session_id": "runtime-answer-api", "trace_id": "trace-answer-api"},
    )
    conversation_id = created.json()["conversation"]["conversation_id"]

    response = client.post(
        f"/v1/product/conversations/{conversation_id}/messages",
        json={"role": "assistant", "content": "安全公开回答", "workflow_sequence": 9},
    )

    assert response.status_code == 201
    assert response.json()["message"]["role"] == "assistant"
    detail = client.get(f"/v1/product/conversations/{conversation_id}").json()
    assert detail["messages"][0]["workflow_sequence"] == 9


def test_concurrent_confirmations_only_append_once(alice_workspace: None) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    store = ConversationCatalogStore.from_env()
    cid = store.create("alice", "session-retry", "trace-retry")["conversation_id"]
    store.append_user_message("alice", cid, "请查询行业")
    start = Barrier(2)

    def confirm():
        start.wait(timeout=5)
        try:
            return store.append_user_message("alice", cid, "请查询行业", expected_previous_sequence=1)["sequence"]
        except ConversationConflict:
            return 0

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(confirm) for _ in range(2)]
        assert sorted(f.result() for f in results) == [0, 2]
    assert store.get("alice", cid)["message_count"] == 2
