"""Disposable PostgreSQL checks for the Runtime-only replacement operation."""
from concurrent.futures import ThreadPoolExecutor
import os
from uuid import uuid4

import pytest

from app.agent_research import AgentConflict, AgentResearchStore, AgentUnauthorized
from app.conversation_catalog import ConversationCatalogStore
from app.session_replacement import authorize_session_replacement
from packages.contracts.agent_run_lifecycle import lifecycle_receipt
from tests.workspace_helpers import trusted_product_agent_context
from tests.test_acp_domain_call_proof import _bind, _open_root, _observe_tool

pytestmark = pytest.mark.skipif(not os.getenv("BYQ_DATABASE_URL"), reason="requires isolated PostgreSQL")


@pytest.fixture
def case():
    ctx = trusted_product_agent_context("replacement-owner", actor="byq-product-agent-session-replacement",
        session_id="session-replacement", trace_id="trace-replacement", dsh_run_id="generation-" + uuid4().hex)
    store, catalog = AgentResearchStore(), ConversationCatalogStore()
    owner, workspace, session, trace, old = (ctx["x-byq-" + k] for k in
        ("owner-principal", "workspace-id", "session-id", "trace-id", "runtime-boot-id"))
    conversation = catalog.create(owner, session, trace)
    try:
        yield store, catalog, ctx, (owner, workspace, session, trace, old), conversation
    finally:
        store.close()
        catalog.close()


def _terminal(store, scope, root, outcome="completed", sequence=2):
    owner, workspace, session, trace, boot = scope
    event = dict(schema_version="agent-run-lifecycle.v1", root_run_id=root, sequence=sequence, outcome=outcome)
    return store.consume_runtime_lifecycle_event(event, trusted_owner=owner, trusted_workspace=workspace,
        trusted_session_id=session, trusted_trace_id=trace, trusted_boot_id=boot)


def _request(store, scope, body):
    owner, workspace, session, trace, _ = scope
    return authorize_session_replacement(store, session, owner_principal=owner, workspace_id=workspace,
                                         trace_id=trace, payload=body)


def _body(store, ctx, scope, *, native=False):
    owner, workspace, session, trace, old = scope
    if native:
        root, identity = _open_root(store, ctx, "replacement-native", str(uuid4()))
        _bind(store, ctx, identity)
    else:
        root = uuid4().hex
        store.consume_runtime_lifecycle_event(dict(schema_version="agent-run-lifecycle.v1", root_run_id=root,
            sequence=1, outcome="active"), trusted_owner=owner, trusted_workspace=workspace,
            trusted_session_id=session, trusted_trace_id=trace, trusted_boot_id=old)
    receipt = _terminal(store, scope, root)
    current = store.rotate_runtime_authority(uuid4().hex)
    return dict(schema_version="byq-session-replacement.v1", boot_id=current["boot_id"],
        authority_epoch=current["authority_epoch"], previous_boot_id=old,
        previous_authority_epoch=current["authority_epoch"] - 1, root_run_id=root,
        runtime_generation=ctx["x-byq-dsh-run-id"], sequence=receipt["sequence"],
        event_sha256=receipt["event_sha256"], binding_sha256="a" * 64)


@pytest.mark.parametrize("native", [False, True])
def test_exact_idempotency_and_boot_reconfirmation(case, native):
    store, catalog, ctx, scope, conversation = case
    body = _body(store, ctx, scope, native=native)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: _request(store, scope, body), range(2)))
    assert responses[0] == responses[1] == dict(operation_id="a" * 64, boot_id=body["boot_id"],
                                               authority_epoch=body["authority_epoch"])
    for change in (dict(binding_sha256="b" * 64), dict(sequence=3), dict(event_sha256="b" * 64),
                   dict(previous_authority_epoch=1, runtime_generation="generation-" + uuid4().hex)):
        with pytest.raises((AgentConflict, ValueError)):
            _request(store, scope, {**body, **change})
    new = store.rotate_runtime_authority(uuid4().hex)
    with pytest.raises(AgentConflict):
        _request(store, scope, body)
    reconfirm = {**body, "boot_id": new["boot_id"], "authority_epoch": new["authority_epoch"]}
    assert _request(store, scope, reconfirm)["operation_id"] == body["binding_sha256"]
    row = store._fetch_one("SELECT * FROM agent_session_replacements WHERE root_run_id=:root",
                           {"root": body["root_run_id"]})
    assert row["history_json"] == [{"request": body, "response": responses[0]}]
    assert _request(store, scope, reconfirm)["boot_id"] == new["boot_id"]


def test_drift_scope_isolation_and_terminal_are_rejected(case):
    store, catalog, ctx, scope, conversation = case
    body = _body(store, ctx, scope)
    with pytest.raises(AgentUnauthorized):
        authorize_session_replacement(store, scope[2], owner_principal="other-owner",
            workspace_id=scope[1], trace_id=scope[3], payload=body)
    with pytest.raises(ValueError):
        _request(store, scope, {**body, "authority_epoch": True})
    with pytest.raises(ValueError):
        _request(store, scope, {**body, "extra": 1})
    _request(store, scope, body)
    with store._transaction() as c:
        from app.db import execute
        execute(c, "UPDATE product_conversations SET execution_state='isolated' WHERE conversation_id=:id",
                {"id": conversation["conversation_id"]})
    with pytest.raises(AgentUnauthorized):
        _request(store, scope, body)


def test_newer_root_and_unsettled_tool_fail_closed(case):
    store, catalog, ctx, scope, conversation = case
    body = _body(store, ctx, scope)
    owner, workspace, session, trace, old = scope
    current_scope = owner, workspace, session, trace, body["boot_id"]
    root = uuid4().hex
    store.consume_runtime_lifecycle_event(dict(schema_version="agent-run-lifecycle.v1", root_run_id=root,
        sequence=3, outcome="active"), trusted_owner=owner, trusted_workspace=workspace,
        trusted_session_id=session, trusted_trace_id=trace, trusted_boot_id=body["boot_id"])
    with pytest.raises(AgentConflict):
        _request(store, scope, body)


def test_pending_tool_ingress_is_rejected(case):
    store, catalog, ctx, scope, conversation = case
    root, identity = _open_root(store, ctx, "pending-tool", str(uuid4()))
    _bind(store, ctx, identity)
    _observe_tool(store, ctx, identity, "byq_agent_authorize", {"run_id": identity["agent_run_id"]})
    old = scope[-1]
    current = store.rotate_runtime_authority(uuid4().hex)
    body = dict(schema_version="byq-session-replacement.v1", boot_id=current["boot_id"],
        authority_epoch=current["authority_epoch"], previous_boot_id=old,
        previous_authority_epoch=current["authority_epoch"] - 1, root_run_id=root,
        runtime_generation=ctx["x-byq-dsh-run-id"], sequence=2,
        event_sha256=lifecycle_receipt(dict(schema_version="agent-run-lifecycle.v1", root_run_id=root,
                                            sequence=2, outcome="completed"))["event_sha256"],
        binding_sha256="a" * 64)
    with pytest.raises(AgentConflict):
        _request(store, scope, body)


def test_settled_tool_receipt_and_generation_are_verified(case):
    from tests.test_acp_domain_call_proof import _settle_tool
    from app.db import execute
    store, catalog, ctx, scope, conversation = case
    root, identity = _open_root(store, ctx, "settled-tool", str(uuid4()))
    _bind(store, ctx, identity)
    ingress = _observe_tool(store, ctx, identity, "byq_agent_authorize", {"run_id": identity["agent_run_id"]})
    _settle_tool(store, ctx, identity, ingress)
    receipt = _terminal(store, scope, root)
    current = store.rotate_runtime_authority(uuid4().hex)
    body = dict(schema_version="byq-session-replacement.v1", boot_id=current["boot_id"],
        authority_epoch=current["authority_epoch"], previous_boot_id=scope[-1],
        previous_authority_epoch=current["authority_epoch"] - 1, root_run_id=root,
        runtime_generation=ctx["x-byq-dsh-run-id"], sequence=receipt["sequence"],
        event_sha256=receipt["event_sha256"], binding_sha256="a" * 64)
    with pytest.raises(AgentConflict):
        _request(store, scope, {**body, "runtime_generation": "generation-" + uuid4().hex})
    _request(store, scope, body)
    with store._transaction() as c:
        execute(c, """UPDATE agent_acp_tool_ingress_observations SET status='unknown'
            WHERE mcp_request_id=:id""", {"id": ingress["mcp_request_id"]})
    with pytest.raises(AgentConflict):
        _request(store, scope, body)


def test_api_requires_runtime_service_bearer(case, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    store, catalog, ctx, scope, conversation = case
    body = _body(store, ctx, scope)
    monkeypatch.setattr(main, "RUNTIME_AUTHORITY_TOKEN", "synthetic-runtime-authority")
    monkeypatch.setattr(main, "agent_store", store)
    owner, workspace, session, trace, _ = scope
    headers = {"x-byq-owner-principal": owner, "x-byq-workspace-id": workspace, "x-byq-trace-id": trace}
    with TestClient(main.app) as client:
        path = f"/internal/runtime-authority/sessions/{session}/replacement"
        assert client.post(path, headers=headers, json=body).status_code == 401
        response = client.post(path, headers={**headers, "authorization": "Bearer synthetic-runtime-authority"}, json=body)
        assert response.status_code == 200
        assert response.json()["operation_id"] == body["binding_sha256"]
        assert client.post(path, headers={"authorization": "Bearer synthetic-runtime-authority"},
                           json=body).status_code in (401, 422)


def test_other_session_occupying_workspace_blocks_replacement(case):
    store, catalog, ctx, scope, conversation = case
    body = _body(store, ctx, scope)
    owner, workspace, _, _, _ = scope
    catalog.create(owner, "session-other", "trace-other")
    store.consume_runtime_lifecycle_event(dict(schema_version="agent-run-lifecycle.v1",
        root_run_id=uuid4().hex, sequence=1, outcome="active"), trusted_owner=owner,
        trusted_workspace=workspace, trusted_session_id="session-other", trusted_trace_id="trace-other",
        trusted_boot_id=body["boot_id"])
    with pytest.raises(AgentConflict, match="occupies this workspace"):
        _request(store, scope, body)


@pytest.mark.parametrize("change", ["none", "not-ready", "changed-version", "superseded", "disabled",
                                    "sibling", "unrelated-sibling", "two-waiting", "eight", "nine",
                                    "other-message", "other-version", "incomplete", "partial", "transient", "last-bound",
                                    "lost-dispatching", "lost-bound",
                                    "dispatching", "bound", "source", "scope", "unverified"])
def test_verified_unclaimed_data_continuation_can_follow_replacement(case, change):
    from app.db import execute
    from app.research_data_continuation import ResearchDataContinuationStore
    from tests.test_acp_domain_call_proof import _settle_tool

    class Readiness:
        version = "c" * 64
        state = "ready"
        other_version = "e" * 64

        def assess(self, requirement):
            version = self.other_version if requirement["symbols"] == ["000002.SZ"] else self.version
            return dict(state=self.state, ready_input_sha256=version,
                        required_session_count=1, required_cell_count=1)

    store, catalog, ctx, scope, conversation = case
    owner, workspace, session, trace, old = scope
    message = catalog.append_user_message(owner, conversation["conversation_id"], "Original research")
    root, identity = _open_root(store, ctx, "data-research", str(uuid4()))
    _bind(store, ctx, identity)

    grouped = change in {"sibling", "unrelated-sibling", "two-waiting", "eight", "nine",
                         "other-message", "other-version", "incomplete", "partial", "transient"}

    def submit(symbol):
        ingress = _observe_tool(store, ctx, identity, "byq_data_demand_create", {"synthetic": symbol})
        observation = store._fetch_one("""SELECT arguments_sha256 FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:id""", {"id": ingress["mcp_request_id"]})
        demand = "demand-" + uuid4().hex
        frozen = dict(kind="conversation_research", asset_type="stock", symbols=[symbol],
                      start_date="2026-01-01", end_date="2026-01-02", data_requirements={})
        if grouped or change in {"last-bound", "lost-bound", "lost-dispatching"}:
            frozen.update(start_date="20260101", end_date="20260102")
        requirements = [dict(kind="daily", symbols=[symbol], start_date="20260101",
                             end_date="20260102", declared={})]
        with store._transaction() as connection:
            execute(connection, """INSERT INTO data_demands
                (demand_id,owner_principal,workspace_id,actor_principal,trace_id,session_id,purpose,
                 scope_json,requirements_json,repair_request_ids_json,status,idempotency_key,
                 request_sha256,created_at,updated_at)
                VALUES (:id,:owner,:workspace,:actor,:trace,:session,'research',:scope,:requirements,
                        :repairs,'ready',:id,:hash,now(),now())""", dict(id=demand, owner=owner,
                workspace=workspace, actor=ctx["x-byq-actor-principal"], trace=trace, session=session,
                scope=frozen, requirements=requirements, repairs=[], hash="a" * 64))
            continuation = ResearchDataContinuationStore().watch(connection, demand, dict(
                owner=owner, workspace=workspace, actor=ctx["x-byq-actor-principal"],
                session=session, trace=trace, root=root, boot_id=old), ingress["mcp_request_id"],
                observation["arguments_sha256"])
        _settle_tool(store, ctx, identity, ingress)
        return continuation

    continuation = submit("000001.SZ")
    if grouped:
        second = submit("000002.SZ")
        if change in {"eight", "nine"}:
            for index in range(3, 9 if change == "eight" else 10):
                submit(f"{index:06d}.SZ")
    receipt = _terminal(store, scope, root)
    if change in {"lost-dispatching", "lost-bound"}:
        context = dict(owner_principal=owner, workspace_id=workspace, session_id=session, trace_id=trace)
        prep = ResearchDataContinuationStore()
        try:
            conversation_id = conversation["conversation_id"]
            first = prep.peek(conversation_id, context, Readiness())
            cid = first["continuation_id"]
            claim = prep.claim(conversation_id, cid, context, Readiness(), boot_id=old)
            state = change.removeprefix("lost-")
            if state == "bound":
                prep.bind(cid, {**context, "root_run_id": uuid4().hex, "boot_id": old,
                                "content_sha256": claim["content_sha256"]})
            store._execute("""UPDATE research_data_continuations
                SET claimed_at=claimed_at-interval '3 minutes',bound_at=bound_at-interval '3 minutes'
                WHERE continuation_id=:id""", {"id": cid})
            assert prep.status_for_demand(first["demand_id"], context) == {
                "status": state, "wait_reason": "continuation_delayed"}
            current = store.rotate_runtime_authority(uuid4().hex)
            for _ in range(2):
                assert prep.status_for_demand(first["demand_id"], context) == {
                    "status": state, "wait_reason": "dispatch_unconfirmed"}
                assert prep.peek(conversation_id, context, Readiness()) is None
                assert prep.claim(conversation_id, cid, context, Readiness(), boot_id=current["boot_id"]) is None
        finally:
            prep.close()
        return
    if change in {"sibling", "unrelated-sibling", "last-bound"}:
        context = dict(owner_principal=owner, workspace_id=workspace, session_id=session, trace_id=trace)
        prep = ResearchDataContinuationStore()
        first = prep.peek(conversation["conversation_id"], context, Readiness())
        claim = prep.claim(conversation["conversation_id"], first["continuation_id"], context, Readiness(), boot_id=old)
        root = uuid4().hex
        prep.bind(first["continuation_id"], {**context, "root_run_id": root,
                  "boot_id": old, "content_sha256": claim["content_sha256"]})
        _, bound = _open_root(store, ctx, "continuation", str(uuid4()), sequence=3, root_run_id=root)
        _bind(store, ctx, bound)
        read = _observe_tool(store, ctx, bound, "byq_market_daily",
                             {"ts_code": "000001.SZ", "trade_date": "20260102"})
        _settle_tool(store, ctx, bound, read)
        receipt = _terminal(store, scope, root, sequence=5)
        catalog.append_assistant_message(owner, conversation["conversation_id"], "First answer", 4)
        if change == "last-bound":
            assert prep.has_waiting(conversation["conversation_id"], owner=owner, workspace=workspace)
            assert prep.peek(conversation["conversation_id"], context, Readiness()) is None
            assert not prep.has_waiting(conversation["conversation_id"], owner=owner, workspace=workspace)
            assert prep.status_for_demand(first["demand_id"], context) == {"status": "succeeded"}
            prep.close()
            return
        continuation = second
        prep.close()
    current = store.rotate_runtime_authority(uuid4().hex)
    body = dict(schema_version="byq-session-replacement.v1", boot_id=current["boot_id"],
        authority_epoch=current["authority_epoch"], previous_boot_id=old,
        previous_authority_epoch=current["authority_epoch"] - 1, root_run_id=root,
        runtime_generation=ctx["x-byq-dsh-run-id"], sequence=receipt["sequence"],
        event_sha256=receipt["event_sha256"], binding_sha256="a" * 64)
    readiness = Readiness()
    readiness_store = ResearchDataContinuationStore()
    context = dict(owner_principal=owner, workspace_id=workspace, session_id=session, trace_id=trace)
    try:
        if change == "transient":
            readiness.state = "pending"
            assert readiness_store.peek(conversation["conversation_id"], context, readiness) is None
            readiness.state = "ready"
            original = continuation
            continuation = second
        candidate = readiness_store.peek(conversation["conversation_id"], context, readiness)
        assert candidate["continuation_id"] == continuation["continuation_id"]
        assert readiness_store.status_for_demand(candidate["demand_id"], context) == {
            "status": "waiting", "wait_reason": "recovery_pending"}
        if change in {"other-message", "other-version"}:
            field = ("source_message_sha256" if change == "other-message" else
                     "reason='awaiting_verified_snapshot',ready_input_sha256")
            store._execute("UPDATE research_data_continuations SET " + field +
                           "=repeat('0',64) WHERE continuation_id=:id", {"id": second["continuation_id"]})
        if change in {"partial", "incomplete"}:
            store._execute("""UPDATE data_demands SET status=:status WHERE demand_id=(
                SELECT demand_id FROM research_data_continuations WHERE continuation_id=:id)""",
                {"id": second["continuation_id"], "status": "partial" if change == "partial" else "syncing"})
        if change == "unrelated-sibling":
            store._execute("""UPDATE research_data_continuations SET source_message_sha256=repeat('0',64)
                WHERE dispatch_root_id=:root""", {"root": root})
        if change == "not-ready":
            readiness.state = "pending"
        elif change == "changed-version":
            readiness.version = "d" * 64
        elif change == "superseded":
            catalog.append_user_message(owner, conversation["conversation_id"], "New question")
        elif change == "disabled":
            from app.user_auth import UserAuthStore
            users = UserAuthStore()
            try:
                user = users._fetch_one("SELECT user_id FROM users WHERE username=:owner", {"owner": owner})
                users.update_agent_execution_options(user["user_id"], {
                    "schema_version": "agent-execution-options.v1", "expected_revision": 0,
                    "options": {"auto_continue": False}})
            finally:
                users.close()
        elif change in {"dispatching", "bound", "source", "scope", "unverified"}:
            sql = {
                "dispatching": "status='dispatching'",
                "bound": "status='bound'",
                "source": "source_message_sha256=repeat('0',64)",
                "scope": "scope_json='{}'::jsonb",
                "unverified": "ready_input_sha256=NULL",
            }[change]
            with store._transaction() as connection:
                execute(connection, "UPDATE research_data_continuations SET " + sql +
                        " WHERE continuation_id=:id", {"id": continuation["continuation_id"]})
        def authorize():
            return authorize_session_replacement(store, session, owner_principal=owner,
                workspace_id=workspace, trace_id=trace, payload=body, readiness_store=readiness)
        if change in {"none", "sibling", "two-waiting", "eight", "partial", "transient"}:
            assert authorize() == authorize()
            if change == "transient":
                recovered = store._fetch_one("""SELECT reason,ready_input_sha256 FROM research_data_continuations
                    WHERE continuation_id=:id""", {"id": original["continuation_id"]})
                assert recovered == {"reason": "verified_data_ready", "ready_input_sha256": readiness.version}
            if change in {"two-waiting", "eight", "partial"}:
                sibling = store._fetch_one("SELECT * FROM research_data_continuations WHERE continuation_id=:id",
                                          {"id": second["continuation_id"]})
                if change == "partial":
                    assert sibling["status"] == "failed"
                else:
                    assert sibling["status"] == "waiting" and sibling["ready_input_sha256"] == readiness.other_version
                    assert sibling["claimed_at"] is None
                    readiness.other_version = "f" * 64
                    with pytest.raises(AgentConflict):
                        authorize()
                    assert readiness_store.claim(conversation["conversation_id"], second["continuation_id"],
                                                 context, readiness, boot_id=current["boot_id"]) is None
                    readiness.other_version = "e" * 64
                    if change == "eight":
                        newer = store.rotate_runtime_authority(uuid4().hex)
                        body.update(boot_id=newer["boot_id"], authority_epoch=newer["authority_epoch"])
                        current = newer
                        assert authorize() == authorize()
            row = store._fetch_one("SELECT * FROM research_data_continuations WHERE continuation_id=:id",
                                   {"id": continuation["continuation_id"]})
            assert row["status"] == "waiting" and row["dispatch_root_id"] is None
            claim = readiness_store.claim(conversation["conversation_id"], continuation["continuation_id"],
                                          context, readiness, boot_id=current["boot_id"])
            assert claim is not None
            if change == "two-waiting":
                from app.data_demand import DataDemandConflict

                readiness.version = "9" * 64
                with pytest.raises(DataDemandConflict):
                    readiness_store.bind(continuation["continuation_id"], {
                        **context, "root_run_id": uuid4().hex, "boot_id": current["boot_id"],
                        "content_sha256": claim["content_sha256"]}, readiness_store=readiness)
                readiness.version = "c" * 64
                assert readiness_store.claim(conversation["conversation_id"], second["continuation_id"],
                                             context, readiness, boot_id=current["boot_id"]) is None
            with pytest.raises(AgentConflict):
                authorize()
        else:
            with pytest.raises(AgentConflict):
                authorize()
    finally:
        readiness_store.close()
