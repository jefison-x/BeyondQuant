import pytest

from app.db import execute
from app.market_automation import (
    CONVERSATION_REPAIR_ACTOR, MarketAutomationConflict, MarketAutomationStore,
    ResearchSyncAdmissionBlocked,
)
from app.user_auth import UserAuthStore, UserConflict, UserForbidden


def test_group_migration_and_independent_assignments_are_audited(byq_test_engine):
    auth = UserAuthStore()
    admin = auth.create_user({"username": "syncadmin", "role": "admin", "display_name": "Admin",
                              "password": "fixture-test-password"}, actor_role="admin")
    person = auth.create_user({"username": "syncoperator", "display_name": "Operator",
                               "password": "fixture-test-password"}, actor_role="admin")
    assert admin["research_sync_groups"] == ["research", "operations"]
    assert person["research_sync_groups"] == ["research"]

    with byq_test_engine.begin() as connection:
        execute(connection, "UPDATE users SET research_sync_groups=NULL WHERE user_id=:id", {"id": person["user_id"]})
    auth.bootstrap_schema()
    assert auth.get_user(person["user_id"])["research_sync_groups"] == ["research"]

    payload = {"groups": ["operations"], "expected_groups": ["research"], "reason": "运维组验收"}
    with pytest.raises(UserForbidden):
        auth.set_research_sync_groups(person["user_id"], payload, actor_user_id=person["user_id"])
    updated = auth.set_research_sync_groups(person["user_id"], payload, actor_user_id=admin["user_id"])
    assert updated["research_sync_groups"] == ["operations"] and updated["role"] == "user"
    auth.bootstrap_schema()
    assert auth.get_user(person["user_id"])["research_sync_groups"] == ["operations"]
    with pytest.raises(UserConflict):
        auth.set_research_sync_groups(person["user_id"], payload, actor_user_id=admin["user_id"])
    audit, = auth._execute("SELECT * FROM research_sync_group_audit")
    assert audit["actor_user_id"] == admin["user_id"]
    assert audit["previous_groups"] == ["research"] and audit["next_groups"] == ["operations"]


def test_policy_pauses_new_admissions_and_capacity_keeps_existing_shared_repair(byq_test_engine):
    store = MarketAutomationStore()

    def submit(digest, kind="index_history"):
        return store.request_data_repair(requested_by=CONVERSATION_REPAIR_ACTOR, retry_terminal=False,
            requirement={"kind": kind, "requirement_sha256": digest * 64,
                         "start_date": "20261103", "end_date": "20261105"})

    def set_policy(paused, maximum, revision):
        return store.set_research_sync_control("index_daily",
            {"paused": paused, "max_active": maximum, "revision": revision, "reason": "容量验收"},
            actor="syncoperator")

    assert set_policy(False, 1, 0)["revision"] == 1
    first = submit("a")
    assert submit("a")["request_id"] == first["request_id"]
    with pytest.raises(ResearchSyncAdmissionBlocked) as capacity:
        submit("b")
    assert capacity.value.code == "research_sync_capacity_reached"
    with pytest.raises(MarketAutomationConflict):
        set_policy(True, None, 0)
    assert set_policy(True, 1, 1)["revision"] == 2
    with pytest.raises(ResearchSyncAdmissionBlocked) as paused:
        submit("a")
    assert paused.value.code == "research_sync_paused"
    assert store.get_data_repair(first["request_id"])["status"] == "queued"
    assert submit("c", "index_valuation")["status"] == "queued"
    claimed = store.claim_data_repair()
    store.complete_data_repair(first["request_id"], expected_generation=claimed["repair_generation"])
    assert set_policy(False, 1, 2)["revision"] == 3
    assert submit("b")["status"] == "queued"
    with pytest.raises(ResearchSyncAdmissionBlocked) as requeue:
        store.request_data_repair(requested_by=CONVERSATION_REPAIR_ACTOR,
                                  requirement=first["requirement_json"])
    assert requeue.value.code == "research_sync_capacity_reached"
    row, = [row for row in store.research_sync_controls()["controls"] if row["capability_id"] == "index_daily"]
    assert row["active"] == 1 and row["last_change"]["actor"] == "syncoperator"
    assert len(store._execute("SELECT * FROM market_research_sync_control_audit")) == 3
