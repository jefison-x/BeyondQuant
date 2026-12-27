"""ADR-0146: private controls cannot hijack a shared repair or commit a stale generation."""
import pytest
from app.conversation_catalog import ConversationCatalogStore
from app.data_demand import DataDemandConflict, DataDemandNotFound, DataDemandStore
from app.market_automation import MarketAutomationStore, RepairLeaseLost
from app.market_series import series_scope
from app.research_data_continuation import ResearchDataContinuationStore
from app.research_progress import control, track_repair, checkpoint
from tests.test_data_demand import _context


def test_private_pause_resume_and_cancel(byq_test_engine):
    catalog, demands, automation = ConversationCatalogStore(), DataDemandStore(), MarketAutomationStore()
    continuations = ResearchDataContinuationStore()
    scope, req = series_scope(dict(symbols=["场内医药ETF"], fields=["fund_screen"],
                                   start_date="20251201", end_date="20251230"))
    def submit(name):
        ctx = _context("user", name)
        ctx.update(session_id="session-" + name, trace_id="trace-" + name)
        catalog.create(name, ctx["session_id"], ctx["trace_id"])
        row, created = demands.submit_conversation_preparation(context=ctx, scope=scope, requirement=req,
            automation_store=automation, idempotency_key="screen-" + name)
        assert created
        return row["demand_id"], ctx

    try:
        first, ctx = submit("alice")
        claim = automation.claim_data_repair()
        rid = claim["request_id"]
        with track_repair(automation, claim):
            checkpoint(1, 3, "sessions")
            assert automation.get_data_repair(rid)["research_progress"]["done"] == 1
            control(demands, first, ctx, "pause", 0)
            with pytest.raises(RepairLeaseLost):
                checkpoint(2, 3, "sessions")
        assert automation.claim_data_repair() is None
        with pytest.raises(DataDemandConflict):
            control(demands, first, ctx, "resume", 0)
        control(demands, first, ctx, "resume", 1)
        new = automation.claim_data_repair()
        assert new["request_id"] == rid and new["repair_generation"] > claim["repair_generation"]
        assert not automation.renew_repair_lease(claim)
        other, peer = submit("bob")
        with pytest.raises(DataDemandNotFound):
            control(demands, first, peer, "cancel", 2)
        control(demands, first, ctx, "cancel", 2)
        assert automation.renew_repair_lease(new)
        assert automation.retry_transient_research(new)
        assert automation.claim_data_repair() is None
        control(demands, other, peer, "pause", 0)
        conversation = catalog._fetch_one("SELECT conversation_id FROM product_conversations WHERE owner_principal='bob'")
        catalog.delete("bob", conversation["conversation_id"])
        assert demands.list_conversation_preparations(peer)[0]["status"] == "cancelled"
        assert automation.get_data_repair(rid)["status"] == "failed"
        assert demands.list_conversation_preparations(ctx)[0]["status"] == "cancelled"
    finally:
        for store in (catalog, demands, automation, continuations):
            store.close()
