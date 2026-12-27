"""ADR-0142. Expiry supersedes a worker, never a user's repair attempt."""

import pytest

from app import series_provider
from app.market_automation import CONVERSATION_REPAIR_ACTOR, MarketAutomationStore, RepairLeaseLost
from app.market_series import MarketSeriesStore
from tests.test_series_history import request


def expire(store, claim):
    store._execute("""UPDATE market_data_repair_requests SET repair_lease_until=now()-interval '1 second'
                      WHERE request_id=:id""", {"id": claim["request_id"]})


def test_only_expired_claim_recovered_and_late_result_fenced(byq_test_engine, monkeypatch):
    first, second, series = MarketAutomationStore(), MarketAutomationStore(), MarketSeriesStore()
    req = request(start="20250101", end="20250501")
    try:
        first.request_data_repair(requirement=req, requested_by=CONVERSATION_REPAIR_ACTOR)
        old = first.claim_data_repair()
        identity = old["request_id"]
        assert first.renew_repair_lease(old)
        assert second.recover_stale_jobs() == 0
        assert second.claim_data_repair() is None
        calls = []

        def fetch(client, endpoint, symbol, start_date, end_date):
            calls.append((start_date, end_date))
            if len(calls) == 2:
                expire(first, old)
                assert not first.renew_repair_lease(old)
                first.complete_data_repair(identity, expected_generation=old["repair_generation"])
                assert second.recover_stale_jobs() == 1
                new = second.claim_data_repair()
                assert new["request_id"] == identity and new["attempt"] == old["attempt"]
                assert new["repair_generation"] == old["repair_generation"] + 1
                first.complete_data_repair(identity, expected_generation=old["repair_generation"])
                assert not first.renew_repair_lease(old)
                assert first.stop_at_checkpoint(identity, old["attempt"], old["repair_generation"])
                assert series.prepare(req, object, guard=lambda conn: second.guard_repair(conn, new)) is None
                second.complete_data_repair(identity, expected_generation=new["repair_generation"])
            return [dict(ts_code=symbol, trade_date=end_date, close=len(calls))]

        monkeypatch.setattr(series_provider, "fetch_series", fetch)
        with pytest.raises(RepairLeaseLost):
            series.prepare(req, object, guard=lambda conn: first.guard_repair(conn, old))
        assert len(calls) == 4 and calls[1] == calls[2] and calls.count(calls[0]) == 1
        assert series.read(req)["total_rows"] == 3
        first.complete_data_repair(identity, error="late", expected_generation=old["repair_generation"])
        assert first.get_data_repair(identity)["status"] == "completed"
    finally:
        for store in (first, second, series):
            store.close()


def test_stopping_expired_repair_never_requeued(byq_test_engine):
    store = MarketAutomationStore()
    try:
        store.request_data_repair(requirement=request(), requested_by=CONVERSATION_REPAIR_ACTOR)
        claim = store.claim_data_repair()
        store._execute("UPDATE market_data_repair_requests SET stop_requested=true WHERE request_id=:id",
                       {"id": claim["request_id"]})
        expire(store, claim)
        assert store.recover_stale_jobs() == 1
        assert store.claim_data_repair() is None
        assert store.get_data_repair(claim["request_id"])["error_message"] == "research_sync_stopped"
    finally:
        store.close()


def test_expiry_after_last_segment_prevents_snapshot_and_resume_refetch(byq_test_engine, monkeypatch):
    automation, series = MarketAutomationStore(), MarketSeriesStore()
    req = request(start="20250101", end="20250105")
    try:
        automation.request_data_repair(requirement=req, requested_by=CONVERSATION_REPAIR_ACTOR)
        first = automation.claim_data_repair()
        monkeypatch.setattr(series_provider, "fetch_series", lambda *_args, **_kwargs: [
            dict(ts_code="159915.SZ", trade_date="20250102", close=1.2)
        ])

        def guard(conn):
            if series._fetch_one("SELECT 1 FROM market_series_segments"):
                expire(automation, first)
            automation.guard_repair(conn, first)

        with pytest.raises(RepairLeaseLost):
            series.prepare(req, object, guard=guard)
        assert series.read(req)["state"] == "not_prepared"
        assert automation.recover_expired_repairs() == 1
        new = automation.claim_data_repair()
        assert series.prepare(req, lambda: pytest.fail("segment already verified"),
                              guard=lambda conn: automation.guard_repair(conn, new)) is None
        assert series.read(req)["state"] == "ready"
    finally:
        automation.close()
        series.close()
