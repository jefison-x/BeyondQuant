"""Disposable three-session fixture. The real store computes both snapshots."""
import os
from tests.test_fund_research import (
    FundResearchStore, IndustryMarketDataStore, MarketAutomationStore,
    FUND_NAV_KIND, ETF_PRICE_SHARE_KIND, fund_preparation_requirement, _prepare,
)

assert os.environ["BYQ_DATABASE_URL"] == "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
stores = FundResearchStore(), IndustryMarketDataStore(), MarketAutomationStore()
try:
    for kind in (FUND_NAV_KIND, ETF_PRICE_SHARE_KIND):
        requirement = fund_preparation_requirement({
            "scope_kind": kind, "start_date": "20261201", "end_date": "20261203",
        })
        _prepare(stores, requirement)
        assert stores[0].assess_conversation(requirement, calendar=stores[1])["state"] == "ready"
finally:
    for store in stores:
        store.close()
