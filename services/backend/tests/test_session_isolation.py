"""Only disposable PostgreSQL. The signing fixture stands in for the trusted Adapter."""
import hashlib
import hmac
import os
from uuid import uuid4

import pytest

from app.agent_research import AgentConflict, AgentResearchStore, AgentUnauthorized
from app.conversation_catalog import ConversationCatalogStore, ConversationConflict
from app.session_isolation import isolate
from packages.contracts.acp_product_slot import canonical_product_json
from tests.test_acp_domain_call_proof import _bind, _context, _open_root, _observe_tool

pytestmark = pytest.mark.skipif(not os.getenv("BYQ_DATABASE_URL"), reason="requires isolated PostgreSQL")


def digest(value):
    return hashlib.sha256(canonical_product_json(value)).hexdigest()


@pytest.fixture
def case(monkeypatch):
    store, catalog = AgentResearchStore(), ConversationCatalogStore()
    secret = os.urandom(32)
    monkeypatch.setenv("BYQ_SESSION_ISOLATION_KEY", secret.hex())
    ctx = _context("retired")
    ctx["x-byq-dsh-run-id"] = "generation-" + uuid4().hex
    owner = ctx["x-byq-owner-principal"]
    session = ctx["x-byq-session-id"]
    conv = catalog.create(owner, session, ctx["x-byq-trace-id"])
    catalog.append_user_message(owner, conv["conversation_id"], "preserve")
    native = str(uuid4())
    root, identity = _open_root(store, ctx, "retired-registration", native)
    _bind(store, ctx, identity)
    old = store.current_runtime_authority()
    scope = dict(workspace_id=ctx["x-byq-workspace-id"], owner_principal=owner, session_id=session,
                 trace_id=ctx["x-byq-trace-id"], generation_id=ctx["x-byq-dsh-run-id"],
                 runtime_boot_id=old["boot_id"], root_run_id=root, cwd_leaf="root-" + root)
    proof = dict(stage="prepare", scope=scope, previous_authority_epoch=old["authority_epoch"],
                 session_id="unrelated", boot_id=uuid4().hex, binding_sha256="a"*64,
                 cleanup_sha256="b"*64, runner_instance_id="c"*64, native_session_id=native)

    def request(body, *, bad_mac=False):
        mac = hmac.new(secret, canonical_product_json(body), "sha256").hexdigest()
        return isolate(store, workspace=scope["workspace_id"], owner=owner, boot=proof["boot_id"],
                       stage=body["stage"], envelope={"payload": body, "mac": "0"*64 if bad_mac else mac})
    try:
        yield store, catalog, ctx, identity, proof, request, conv["conversation_id"]
    finally:
        store.close()
        catalog.close()


def finalize(proof, response):
    ids = {k: response[k] for k in ("operation_id", "snapshot_sha256")}
    return dict(stage="finalize", proof=proof, **ids, ack_sha256=digest(dict(
        **ids, binding_sha256=proof["binding_sha256"], cleanup_sha256=proof["cleanup_sha256"])))


def test_ack_required_before_releasing_other_sessions(case):
    store, catalog, ctx, identity, proof, request, cid = case
    scope = proof["scope"]
    owner = scope["owner_principal"]
    def admit(session="unrelated"):
        return store.workspace_agent_admission(owner_principal=owner, workspace_id=scope["workspace_id"],
            root_run_id=uuid4().hex, session_id=session, boot_id=proof["boot_id"])["can_start"]

    store.rotate_runtime_authority(proof["boot_id"])
    assert not admit()
    with pytest.raises(AgentUnauthorized):
        request(proof, bad_mac=True)
    for change in ({"native_session_id": str(uuid4())}, {"previous_authority_epoch": 0},
                   {"session_id": scope["session_id"]}):
        with pytest.raises(AgentConflict):
            request({**proof, **change})
    prepared = request(proof)
    assert prepared["status"] == "prepared" and request(proof) == prepared
    assert not admit()
    assert catalog.get(owner, cid)["execution_state"] == "isolated"
    with pytest.raises(ConversationConflict):
        catalog.append_user_message(owner, cid, "must not append")
    final = finalize(proof, prepared)
    with pytest.raises(AgentConflict):
        request({**final, "ack_sha256": "0"*64})
    assert not admit()
    closed = request(final)
    assert closed["status"] == "isolated" and request(final) == request(proof) == closed
    assert admit()
    with pytest.raises(AgentConflict):
        admit(scope["session_id"])
    assert catalog.get(owner, cid)["message_count"] == 1
    assert store._fetch_one("SELECT status,authority_status,terminal_sequence FROM agent_runtime_turns WHERE root_run_id=:id",
                            {"id": scope["root_run_id"]}) == dict(status="interrupted", authority_status="closed",
                                                                  terminal_sequence=None)


def test_unresolved_tool_cannot_be_ignored(case):
    store, catalog, ctx, identity, proof, request, cid = case
    _observe_tool(store, ctx, identity, "byq_agent_authorize", {"run_id": identity["agent_run_id"]})
    store.rotate_runtime_authority(proof["boot_id"])
    with pytest.raises(AgentConflict):
        request(proof)
    assert "execution_state" not in catalog.get(ctx["x-byq-owner-principal"], cid)


def test_exact_pre_submit_refusal_preserves_unknown(case, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    from tests.test_acp_domain_call_proof import _settle_tool
    from tests.test_fund_research import _Provider

    store, catalog, ctx, identity, proof, request, cid = case
    monkeypatch.setattr(main, "MCP_BACKEND_PROOF_TOKEN", "synthetic-fund-proof")
    main.market_automation_store.refresh_calendar(
        _Provider(), start_date="20261016", end_date="20261214", only_missing=True)
    args = dict(scope_kind="capability", purpose="research", capability_id="fund_nav_research",
                symbols=["015915.OF"], start_date="2026-10-16", end_date="2026-12-14",
                idempotency_key="refusal-isolation")
    ingress = _observe_tool(store, ctx, identity, "byq_data_demand_create", args)
    response = TestClient(main.app).post("/v1/agent/data-demands", json=args, headers={
        **ctx, "authorization": "Bearer synthetic-fund-proof", "x-byq-root-run-id": identity["root_run_id"],
        "x-byq-acp-origin": "root", "x-byq-acp-depth": "0",
        "x-byq-acp-native-root-session-id": identity["native_root_session_id"],
        "x-byq-acp-native-agent-session-id": identity["native_agent_session_id"],
        "x-byq-acp-native-parent-session-id": "", "x-byq-acp-observation-id": ingress["mcp_request_id"],
    })
    assert response.status_code == 202 and response.json()["preparation"]["status"] == "fund_too_many_sessions"
    _settle_tool(store, ctx, identity, ingress, outcome="unknown")
    store.rotate_runtime_authority(proof["boot_id"])
    prepared = request(proof)
    assert request(finalize(proof, prepared))["status"] == "isolated"
    assert store._fetch_one("SELECT status FROM agent_acp_tool_ingress_observations WHERE mcp_request_id=:id",
                            {"id": ingress["mcp_request_id"]}) == {"status": "unknown"}
    assert main.market_automation_store.claim_data_repair() is None


def test_snapshot_change_during_handoff_keeps_fence(case):
    store, catalog, ctx, identity, proof, request, cid = case
    store.rotate_runtime_authority(proof["boot_id"])
    prepared = request(proof)
    store._execute("UPDATE agent_runs SET version=version+1 WHERE root_run_id=:root",
                   {"root": identity["root_run_id"]})
    with pytest.raises(AgentConflict):
        request(finalize(proof, prepared))
    assert store._fetch_one("SELECT status FROM agent_session_isolations WHERE root_run_id=:root",
                            {"root": identity["root_run_id"]}) == {"status": "prepared"}


def test_concurrent_prepare_and_recovery_after_next_boot(case):
    from concurrent.futures import ThreadPoolExecutor

    store, catalog, ctx, identity, proof, request, cid = case
    store.rotate_runtime_authority(proof["boot_id"])
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(request, (proof, proof))
    assert first == second
    proof["boot_id"] = uuid4().hex
    proof["session_id"] = "different-candidate"
    store.rotate_runtime_authority(proof["boot_id"])
    assert request(proof) == first
    assert request(finalize(proof, first))["status"] == "isolated"
    assert store._fetch_one("SELECT count(*) AS n FROM agent_session_isolations WHERE root_run_id=:id",
                            {"id": identity["root_run_id"]})["n"] == 1
